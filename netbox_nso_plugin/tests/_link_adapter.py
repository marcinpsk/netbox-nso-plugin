# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930: a transport-boundary double of the adapter's link surface.

It keeps the adapter's link fences as api-contract.md (section Link) states them: one fence per
management row (``LinkHead[M]``) and one per NetBox device (``NetboxLink[N]``), each holding the
highest admitted sequence, the operation that took it, its stored answer and, for N, the key that
holds N. The real adapter's rules are pinned by the joined-pin tests; this double lets the plugin
tests run multi-step interleavings and then assert what the adapter ends up holding.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from unittest.mock import MagicMock, patch

import requests

from ._adapter_http import _REAL_SESSION, make_response

CFG = {"url": "http://adapter", "token": "tok", "verify_tls": True, "ca_cert_path": None, "timeout": 30}
_LINK_URL = re.compile(r"/api/v1/netbox-devices/(\d+)/link$")
_DEVICE_URL = re.compile(r"/api/v1/devices/(\d+)$")
_ATTEMPT_URL = re.compile(r"/api/v1/provision-attempts/([0-9a-f-]+)$")
_INTENT_URL = re.compile(r"/api/v1/devices/(\d+)/[a-z0-9-]*intent$")


def _conflict(reason, **detail):
    return make_response(
        409, {"error": {"code": "conflict", "message": reason, "detail": {"reason": reason, **detail}}}
    )


class LinkAdapter:
    """The far side of the link: fences, resolution cases i-vii, retirements and the inventory."""

    def __init__(self, instances=("inst",)):
        self.instances = set(instances)
        self.devices: dict[int, dict] = {}
        self.heads: dict[int, dict] = {}
        self.links: dict[int, dict] = {}
        self.attempts: dict[str, dict] = {}
        self.requests: list[dict] = []
        self.next_id = 1
        self.next_job = 100
        self.lock = threading.Lock()
        #: Called with (method, path, body) before a link or retirement is applied; may block or raise.
        self.before_apply = None
        #: A queue of (status, payload) answers returned instead of applying the next link request.
        self.refuse_next: list[tuple[int, dict]] = []
        #: Apply the next link request, then lose its response.
        self.drop_response_once = False
        #: A ``ReceiptAdapter`` that answers every other request (an intent PUT after its control check).
        self.fallback = None
        #: Keep provision jobs running until ``complete_provision`` maps them.
        self.hold_provisions = False
        #: Inventory fields to leave out per adapter device id (a malformed listing).
        self.drop_fields: dict[int, set[str]] = {}
        #: NetBox device ids whose retirements answer 409 device_busy.
        self.busy_retirements: set[int] = set()
        #: Apply the next retirement, then lose its response.
        self.drop_retirement_response_once = False

    # ── Seeding ─────────────────────────────────────────────────────────────

    def add_device(self, *, netbox_device_id, nso_instance, nso_device_name, source_epoch=1, key=None, seq=0):
        """Seed one adapter device, optionally owned and keyed, as an earlier operation left it."""
        device_id = self.next_id
        self.next_id += 1
        self.devices[device_id] = {
            "id": device_id,
            "netbox_device_id": netbox_device_id,
            "nso_instance": nso_instance,
            "nso_device_name": nso_device_name,
            "source_epoch": source_epoch,
            "control": None,
            "control_link_seq": 0,
        }
        if netbox_device_id is not None and (key is not None or seq):
            self.links[netbox_device_id] = {"seq": seq, "op": None, "answer": None, "key": key}
        return device_id

    # ── Views ───────────────────────────────────────────────────────────────

    def owned(self, netbox_device_id):
        return [device for device in self.devices.values() if device["netbox_device_id"] == netbox_device_id]

    def link_requests(self, method="PUT"):
        return [request for request in self.requests if request["method"] == method and request["kind"] == "link"]

    def max_seq(self) -> int:
        return max([fence["seq"] for fence in (*self.heads.values(), *self.links.values())], default=0)

    def inventory(self) -> list[dict]:
        rows = []
        for device in sorted(self.devices.values(), key=lambda row: row["id"]):
            link = self.links.get(device["netbox_device_id"]) if device["netbox_device_id"] is not None else None
            rows.append(
                self._without_dropped(
                    device["id"],
                    {
                        "id": device["id"],
                        "nso_instance": device["nso_instance"],
                        "nso_device_name": device["nso_device_name"],
                        "netbox_device_id": device["netbox_device_id"],
                        "source_epoch": device["source_epoch"],
                        "mapping_status": "mapped",
                        "last_sync_at": None,
                        "last_sync_status": "",
                        "degraded_surfaces": None,
                        "link_key": link["key"] if link else None,
                    },
                )
            )
        return rows

    def _without_dropped(self, device_id, row: dict) -> dict:
        """Leave out the fields a test removed from this device's listing (a malformed inventory)."""
        dropped = self.drop_fields.get(device_id, set())
        return {key: value for key, value in row.items() if key not in dropped}

    # ── Transport ───────────────────────────────────────────────────────────

    def session(self):
        session = MagicMock(spec=_REAL_SESSION)
        session.request.side_effect = self._handle
        return session

    def patches(self):
        return (
            patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=CFG),
            patch("netbox_nso_plugin.adapter_client.requests.Session", side_effect=self.session),
        )

    def install(self, test_case):
        for patcher in self.patches():
            patcher.start()
            test_case.addCleanup(patcher.stop)
        from netbox_nso_plugin import adapter_client

        adapter_client.reset_session()
        test_case.addCleanup(adapter_client.reset_session)
        return self

    def _handle(self, method, url, **kwargs):
        path = url.split("http://adapter", 1)[-1]
        body = json.loads(kwargs["data"]) if kwargs.get("data") else kwargs.get("json")
        headers = kwargs.get("headers") or {}
        timeout = kwargs.get("timeout")
        kind = "link" if _LINK_URL.search(path) else "other"
        record = {
            "method": method,
            "path": path,
            "body": body,
            "headers": dict(headers),
            "timeout": timeout,
            "kind": kind,
            "url": url,
            "kwargs": kwargs,
        }
        with self.lock:
            self.requests.append(record)
        if kind == "link" and self.before_apply is not None:
            self.before_apply(method, path, body)
        with self.lock:
            return self._dispatch(method, path, body, headers, record)

    def _dispatch(self, method, path, body, headers, record):
        link = _LINK_URL.search(path)
        if link and method == "PUT":
            return self._bind(int(link.group(1)), int(headers["X-Link-Seq"]), body)
        if link and method == "DELETE":
            return self._retire(int(link.group(1)), int(headers["X-Link-Seq"]), body)
        if method == "GET" and path == "/api/v1/netbox-devices/link-fence":
            return make_response(200, {"max_link_seq": self.max_seq()})
        if method == "GET" and path == "/api/v1/devices":
            return make_response(200, self.inventory())
        if method == "POST" and path == "/api/v1/devices/provision":
            return self._provision(body)
        attempt = _ATTEMPT_URL.search(path)
        if method == "GET" and attempt:
            stored = self.attempts.get(attempt.group(1))
            if stored is None:
                return make_response(404, {"error": {"code": "not_found", "message": "unknown attempt"}})
            return make_response(200, {key: value for key, value in stored.items() if not key.startswith("_")})
        device = _DEVICE_URL.search(path)
        if method == "GET" and device:
            listed = [row for row in self.inventory() if row["id"] == int(device.group(1))]
            if not listed:
                return make_response(404, {"error": {"code": "not_found", "message": "unknown device"}})
            return make_response(200, listed[0])
        if method == "DELETE" and device:
            self.devices.pop(int(device.group(1)), None)
            return make_response(204, None)
        intent = _INTENT_URL.search(path)
        if method == "PUT" and intent:
            target = self.devices.get(int(intent.group(1)))
            control = headers.get("X-Link-Control-Seq")
            if control is None:
                return make_response(422, {"error": {"code": "validation_error", "message": "X-Link-Control-Seq"}})
            if target is not None and int(control) != target["control_link_seq"] and not self._replay_intent(record):
                return make_response(
                    409,
                    {
                        "error": {
                            "code": "link_not_ready",
                            "message": "intent formed under another control state",
                            "detail": {"control_link_seq": target["control_link_seq"]},
                        }
                    },
                )
        if self.fallback is not None:
            return self.fallback.handle(method, record["url"], **record["kwargs"])
        return make_response(404, {"error": {"code": "not_found", "message": path}})

    def _replay_intent(self, record) -> bool:
        """The adapter's replay detection runs before its control check (api-contract.md)."""
        if self.fallback is None:
            return False
        receipt = self.fallback.receipts.get(record["url"])
        raw = record["headers"].get("X-Push-Seq")
        return receipt is not None and raw is not None and int(raw) == receipt["push_seq"]

    # ── Fences ──────────────────────────────────────────────────────────────

    @staticmethod
    def _judge(fence, seq, op):
        """Return 'stale', 'replay' or 'admit' for one consulted fence."""
        if fence is None or seq > fence["seq"]:
            return "admit"
        if seq == fence["seq"] and fence["op"] == op:
            return "replay"
        return "stale"

    def _verdict(self, fences, seq, op):
        verdicts = [self._judge(fence, seq, op) for fence in fences]
        if "stale" in verdicts:
            return "stale", max(fence["seq"] for fence in fences if fence is not None)
        if verdicts and all(verdict == "replay" for verdict in verdicts):
            return "replay", None
        return "admit", None

    @staticmethod
    def _advance(fences: dict, key, seq, op, answer):
        fence = fences.setdefault(key, {"seq": 0, "op": None, "answer": None, "key": None})
        fence.update(seq=seq, op=op, answer=answer)
        return fence

    def _bind(self, netbox_device_id, seq, body):
        management_key = body["management_key"]
        op = ("bind", management_key)
        head, link = self.heads.get(management_key), self.links.get(netbox_device_id)
        verdict, admitted = self._verdict([head, link], seq, op)
        if verdict == "stale":
            return _conflict("link_stale", admitted_link_seq=admitted)
        if verdict == "replay":
            return self._stored(link["answer"])
        if body["identity"]["nso_instance"] not in self.instances:
            return make_response(422, {"error": {"code": "validation_error", "message": "unknown instance"}})
        if self.refuse_next:
            status, payload = self.refuse_next.pop(0)
            return make_response(status, payload)
        answer = self._resolve(netbox_device_id, seq, body)
        self._advance(self.heads, management_key, seq, op, answer)
        fence = self._advance(self.links, netbox_device_id, seq, op, answer)
        if answer[0] == 200:
            fence["key"] = {"kind": "management", "management_key": management_key}
        if self.drop_response_once:
            self.drop_response_once = False
            raise requests.exceptions.ConnectionError("the link committed but its response was lost")
        return self._stored(answer)

    @staticmethod
    def _stored(answer):
        status, payload = answer
        return make_response(status, payload)

    def _resolve(self, netbox_device_id, seq, body):
        identity = (body["identity"]["nso_instance"], body["identity"]["nso_device_name"])
        by_owner = next(iter(self.owned(netbox_device_id)), None)
        by_identity = next(
            (row for row in self.devices.values() if (row["nso_instance"], row["nso_device_name"]) == identity), None
        )
        created = identity_changed = False
        if by_owner is None:
            if by_identity is None:
                device = {
                    "id": self.next_id,
                    "netbox_device_id": netbox_device_id,
                    "nso_instance": identity[0],
                    "nso_device_name": identity[1],
                    "source_epoch": 1,
                    "control": None,
                    "control_link_seq": 0,
                }
                self.devices[self.next_id] = device
                self.next_id += 1
                created = True
            elif by_identity["netbox_device_id"] is None:
                device = by_identity
                device["netbox_device_id"] = netbox_device_id
                created = True
            else:
                return (409, _envelope("identity_claimed"))
        elif by_identity is None or by_identity is by_owner:
            device = by_owner
            if by_identity is None:
                device["nso_instance"], device["nso_device_name"] = identity
                device["source_epoch"] += 1
                identity_changed = True
        elif by_identity["netbox_device_id"] is None:
            return (409, _envelope("identity_leftover"))
        else:
            return (409, _envelope("identity_claimed"))
        control = body["control"]
        if created or identity_changed or device["control"] != control:
            device["control_link_seq"] = seq
        device["control"] = control
        self.next_job += 1
        return (
            200,
            {
                "device_id": device["id"],
                "source_epoch": device["source_epoch"],
                "link_seq": seq,
                "control_link_seq": device["control_link_seq"],
                "created": created,
                "rebound": device["id"] != body["expected_device_id"],
                "identity_changed": identity_changed,
                "sync_job_id": self.next_job,
            },
        )

    def _retire(self, netbox_device_id, seq, body):
        if netbox_device_id in self.busy_retirements:
            return _conflict("device_busy")
        management_key = body["management_key"]
        op = ("retire", body["retirement_id"])
        head = self.heads.get(management_key) if management_key is not None else None
        link = self.links.get(netbox_device_id)
        consulted = [head, link] if management_key is not None else [link]
        verdict, admitted = self._verdict(consulted, seq, op)
        if verdict == "stale":
            return _conflict("link_stale", admitted_link_seq=admitted)
        if verdict == "replay":
            return self._stored((link or head)["answer"])
        current_key = link["key"] if link else None
        if current_key in body["expected_keys"]:
            device = next(iter(self.owned(netbox_device_id)), None)
            if device is not None:
                del self.devices[device["id"]]
            answer = (200, {"outcome": "retired", "device_id": device["id"] if device else None, "link_seq": seq})
            if management_key is not None:
                self._advance(self.heads, management_key, seq, op, answer)
            fence = self._advance(self.links, netbox_device_id, seq, op, answer)
            fence["key"] = None
            if self.drop_retirement_response_once:
                self.drop_retirement_response_once = False
                raise requests.exceptions.ConnectionError("the retirement committed but its response was lost")
            return self._stored(answer)
        answer = (200, {"outcome": "superseded", "device_id": None, "link_seq": seq})
        if management_key is not None:
            self._advance(self.heads, management_key, seq, op, answer)
        return self._stored(answer)

    def _provision(self, body):
        attempt_id = body["provision_attempt_id"]
        stored = self.attempts.get(attempt_id)
        if stored is not None:
            return make_response(
                202, {"job_id": stored["job_id"], "nso_device_name": body["device_name"], "status": "queued"}
            )
        self.next_job += 1
        self.attempts[attempt_id] = {
            "provision_attempt_id": attempt_id,
            "status": "running",
            "job_id": self.next_job,
            "result": None,
            "error": None,
            "_body": body,
        }
        if not self.hold_provisions:
            self._finish_provision(attempt_id)
        return make_response(202, {"job_id": self.next_job, "nso_device_name": body["device_name"], "status": "queued"})

    def complete_provision(self, attempt_id) -> None:
        """Run the held provision job of *attempt_id* to its mapping step and terminal evidence."""
        with self.lock:
            self._finish_provision(str(attempt_id))

    def _finish_provision(self, attempt_id) -> None:
        attempt = self.attempts[attempt_id]
        body = attempt.pop("_body")
        steps = [{"step": "create", "status": "ok"}]
        device_id = None
        netbox_device_id, seq = body.get("netbox_device_id"), body.get("link_seq")
        if netbox_device_id is not None:
            op = ("provision", attempt_id)
            verdict, _admitted = self._verdict([self.links.get(netbox_device_id)], seq, op)
            identity = (body["nso_instance"], body["device_name"])
            existing = next(
                (row for row in self.devices.values() if (row["nso_instance"], row["nso_device_name"]) == identity),
                None,
            )
            if verdict == "stale":
                steps.append({"step": "adapter_mapping", "status": "stale", "reason": "link_stale"})
            elif self.owned(netbox_device_id) or (existing is not None and existing["netbox_device_id"] is not None):
                steps.append({"step": "adapter_mapping", "status": "exists"})
            else:
                if existing is not None:
                    existing["netbox_device_id"] = netbox_device_id
                    device_id = existing["id"]
                else:
                    device_id = self.add_device(
                        netbox_device_id=netbox_device_id, nso_instance=identity[0], nso_device_name=identity[1]
                    )
                fence = self._advance(self.links, netbox_device_id, seq, op, None)
                fence["key"] = {"kind": "provision", "provision_attempt_id": attempt_id}
                steps.append({"step": "adapter_mapping", "status": "ok"})
        attempt.update(status="succeeded", result={"ok": True, "device_id": device_id, "steps": steps})


def _envelope(reason):
    return {"error": {"code": "conflict", "message": reason, "detail": {"reason": reason}}}


def new_attempt_id() -> str:
    return str(uuid.uuid4())
