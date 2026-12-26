# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""A real HTTP adapter double serving the settlement feed and the intent read-back.

Real socket, real ``requests`` transport, real response headers — so the consumer under
test exercises its own parameter building, header reading and error mapping rather than a
canned return value. It is also the only shape that a **separate process** can talk to,
which the durable-stall pin needs.

The store's incarnation is minted in :class:`SettlementStore`'s constructor and never
mutated. A store rebuild is therefore modelled the way the adapter actually behaves — the
server is stopped and a **new lifespan** is started with a new store — never by patching
an incarnation onto a live one, which would prove a scenario the system does not support.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import requests

from ._settlement_wire import deployment_wire, generation_wire, job_wire

STORE_INCARNATION_HEADER = "X-Store-Incarnation"
GENERATION_RESPONSE_FIELDS = frozenset(
    {
        "generation_id",
        "seq",
        "status",
        "job_id",
        "carrier_job_id",
        "carrier_job_status",
        "mode",
        "settlement_cohort",
        "digest",
        "stream_revisions",
        "source_push_seq",
        "created_at",
        "updated_at",
    }
)


class LoopbackOnlySession(requests.Session):
    """A real transport that reaches the in-test double and nothing else.

    The suite is hermetic by an autouse fixture that fails every adapter request, because
    the devcontainer's configured ``adapter_url`` is the live adapter. These tests need a
    real socket, so they narrow that guard instead of lifting it: loopback is allowed, the
    live adapter is still refused exactly as before.
    """

    def request(self, method, url, *args, **kwargs):
        if not str(url).startswith("http://127.0.0.1:"):
            raise requests.exceptions.ConnectionError("adapter network blocked in tests")
        return super().request(method, url, *args, **kwargs)


class SettlementStore:
    """One adapter store: its incarnation, its jobs and its static-route intent echo."""

    def __init__(self):
        self.incarnation = str(uuid4())
        self.jobs: list[dict] = []
        self.routes: dict[int, list[dict]] = {}
        #: adapter device rows, keyed by adapter device id
        self.devices: dict[int, dict] = {}
        #: status the read-back GET answers with; anything but 200 makes it unresolvable
        self.intent_status = 200
        #: when set, the read-back answers 200 with a body StaticRouteIntentOut cannot produce
        self.intent_malformed = False
        #: status ``GET /api/v1/devices`` answers with — the maintenance tick's shared snapshot
        self.devices_status = 200
        #: seconds ``GET /api/v1/devices`` waits before it answers
        self.devices_stall = 0
        #: how many ``GET /api/v1/devices`` requests reached the server, counted before the stall
        self.devices_arrivals = 0
        #: called (on the server thread) while the read-back is in flight, so a test can
        #: commit a concurrent operator edit inside the consumer's real HTTP window
        self.on_readback = None
        #: adapter device ids whose ASCENDING (settlement) feed answers 503. Scoped to the
        #: ascending page on purpose: the coarse per-scope settle reads the same collection
        #: descending, and a knob that broke both could not tell the two channels apart.
        self.feed_error_devices: set[int] = set()
        #: adapter device ids whose DESCENDING (plain collection) jobs page answers 503.
        #: That page is the apply-activity probe, and it fails independently of the feed:
        #: a walk can drain while the probe times out.
        self.jobs_error_devices: set[int] = set()
        self.generations: dict[int, list[dict]] = {}
        #: ids of jobs the ASCENDING page serves even though they hold no sequence: the
        #: feed contract broken the way only the adapter itself can break it
        self.unsequenced_in_feed: set[int] = set()
        #: every feed request the consumer made, as ``(device_id, after_settle_seq, limit)``
        self.feed_requests: list[tuple[int, int, int]] = []
        self.readback_requests: list[int] = []
        #: every request this store served, as ``(method, path)``
        self.requests: list[tuple[str, str]] = []
        self._next_seq: dict[int, int] = {}
        self._next_id = 0
        self._next_device_id = 0
        #: the highest link sequence a bind or retirement carried (the link fence a restore reads)
        self.max_link_seq = 0

    def deployment_evidence(self, device_id, requested):
        """An empty store has no durable manual admission or automatic head."""
        return {
            "device_id": device_id,
            "head": None,
            "blocked": False,
            "write_work_pending": False,
            "held_jobs": [],
            "pending_generations": 0,
            "attempts": [],
            "unknown_apply_attempt_ids": requested,
        }

    def add_device(self, *, nso_instance: str, nso_device_name: str, netbox_device_id=None, device_id=None) -> dict:
        """Register an adapter device row, minting an id unless one is forced."""
        if device_id is None:
            self._next_device_id += 1
            device_id = self._next_device_id
        else:
            self._next_device_id = max(self._next_device_id, device_id)
        row = {
            "id": device_id,
            "nso_instance": nso_instance,
            "nso_device_name": nso_device_name,
            "netbox_device_id": netbox_device_id,
            "source_epoch": 1,
            "control": None,
            "control_link_seq": 0,
            "link_key": None,
        }
        self.devices[device_id] = row
        return row

    def bind(self, netbox_device_id: int, body: dict, seq: int) -> dict:
        """Bind a NetBox device as the adapter's link does: by owner, else adopt or create by identity."""
        self.requests.append(("PUT", f"/api/v1/netbox-devices/{netbox_device_id}/link"))
        self.max_link_seq = max(self.max_link_seq, seq)
        identity = (body["identity"]["nso_instance"], body["identity"]["nso_device_name"])
        owned = [row for row in self.devices.values() if row["netbox_device_id"] == netbox_device_id]
        named = [row for row in self.devices.values() if (row["nso_instance"], row["nso_device_name"]) == identity]
        created = False
        if owned:
            row = owned[0]
        elif named and named[0]["netbox_device_id"] is None:
            row = named[0]
            row["netbox_device_id"] = netbox_device_id
            created = True
        else:
            row = self.add_device(
                nso_instance=identity[0], nso_device_name=identity[1], netbox_device_id=netbox_device_id
            )
            created = True
        identity_changed = (row["nso_instance"], row["nso_device_name"]) != identity
        if identity_changed:
            row["nso_instance"], row["nso_device_name"] = identity
            row["source_epoch"] += 1
        if created or identity_changed or row.get("control") != body["control"]:
            row["control_link_seq"] = seq
        row["control"] = body["control"]
        row["link_key"] = {"kind": "management", "management_key": body["management_key"]}
        return {
            "device_id": row["id"],
            "source_epoch": row["source_epoch"],
            "link_seq": seq,
            "control_link_seq": row["control_link_seq"],
            "created": created,
            "rebound": row["id"] != body["expected_device_id"],
            "identity_changed": identity_changed,
            "sync_job_id": 1,
        }

    def retire(self, netbox_device_id: int, body: dict, seq: int) -> dict:
        """Retire the device of a NetBox device when the key that holds it is expected."""
        self.requests.append(("DELETE", f"/api/v1/netbox-devices/{netbox_device_id}/link"))
        self.max_link_seq = max(self.max_link_seq, seq)
        owned = [row for row in self.devices.values() if row["netbox_device_id"] == netbox_device_id]
        if owned and owned[0].get("link_key") in body["expected_keys"]:
            del self.devices[owned[0]["id"]]
            return {"outcome": "retired", "device_id": owned[0]["id"], "link_seq": seq}
        return {"outcome": "superseded", "device_id": None, "link_seq": seq}

    def _job(self, device_id: int, *, settle_seq, status, results, job_type, extra=None):
        self._next_id += 1
        result = None if results is None else {"static_route_results": results}
        if extra:
            result = {**(result or {}), **extra}
        return {
            # An integer, like JobOut.id and DeviceGenerationOut.job_id in
            # ../nso-adapter/tests/api/openapi_snapshot.json: the settlers pivot on job-id
            # equality across those two surfaces and render the id into operator text.
            "id": self._next_id,
            "type": job_type,
            "device_id": device_id,
            "status": status,
            "result": result,
            "row_outcomes": result.get("row_outcomes") if result is not None else None,
            "refusals": result.get("refusals") if result is not None else None,
            "error": None,
            "context": None,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
            "started_at": None,
            "heartbeat_at": None,
            "settle_seq": settle_seq,
        }

    def terminal_job(self, device_id: int, *, results=None, status="succeeded", job_type="apply", extra=None) -> dict:
        """Add a terminal job, allocating this device's next settlement sequence.

        *extra* merges into ``result`` — the per-scope ``<scope>_count_by_outcome`` counters
        the coarse settle reads, so one job can carry both channels' evidence.
        """
        seq = self._next_seq.get(device_id, 0) + 1
        self._next_seq[device_id] = seq
        job = self._job(device_id, settle_seq=seq, status=status, results=results, job_type=job_type, extra=extra)
        self.jobs.append(job)
        return job

    def queued_job(self, device_id: int, *, job_type="apply") -> dict:
        """Add a non-terminal job. It holds no sequence, so the feed cannot serve it."""
        job = self._job(device_id, settle_seq=None, status="queued", results=None, job_type=job_type)
        self.jobs.append(job)
        return job

    def add_generation(
        self,
        device_id: int,
        *,
        generation_id: int,
        seq: int,
        status: str,
        job_id: int | None,
        carrier_job_id: int | None,
        carrier_job_status: str | None,
        mode: str,
        settlement_cohort: int | None,
        digest: str,
        stream_revisions: dict[str, int],
        source_push_seq: dict[str, int | None],
    ) -> dict:
        """Add one complete device-generation response row."""
        # Copied from ../nso-adapter/docs/api-contract.md, GET devices/{id}/generations.
        # Required fields match ../nso-adapter/tests/api/openapi_snapshot.json, DeviceGenerationOut.
        row = {
            "generation_id": generation_id,
            "seq": seq,
            "status": status,
            "job_id": job_id,
            "carrier_job_id": carrier_job_id,
            "carrier_job_status": carrier_job_status,
            "mode": mode,
            "settlement_cohort": settlement_cohort,
            "digest": digest,
            "stream_revisions": stream_revisions,
            "source_push_seq": source_push_seq,
            "created_at": "2026-08-12T09:15:00Z",
            "updated_at": "2026-08-12T09:30:00Z",
        }
        assert set(row) == GENERATION_RESPONSE_FIELDS
        self.generations.setdefault(device_id, []).append(row)
        self.generations[device_id].sort(key=lambda generation: generation["seq"])
        return row

    def unsequenced_job(self, device_id: int, *, results=None, job_type="apply") -> dict:
        """Add a TERMINAL job that the ascending feed serves with no sequence.

        The page's predicate is NULL-false by construction, so this is the adapter breaking
        its own feed contract, a state nothing but the server can produce, and the one the
        consumer must skip rather than stall on. Served at the head, where it would block.
        """
        job = self._job(device_id, settle_seq=None, status="succeeded", results=results, job_type=job_type)
        self.jobs.append(job)
        self.unsequenced_in_feed.add(job["id"])
        return job

    def echo(self, device_id: int, route_id: int, generation: int, fingerprint: str) -> None:
        """Record what the last intent PUT for *route_id* would re-serve."""
        self.routes.setdefault(device_id, []).append(
            {"route_id": route_id, "generation": generation, "fingerprint": fingerprint}
        )

    def put_static_route_intent(self, device_id: int, routes: list[dict], *, source_push_seq=None) -> dict:
        """Accept a static-route intent push and echo nothing.

        The settlement suites record their expectations directly, so the default store only
        has to answer 200. A suite that drives the push itself overrides this — it is the
        one seam where the double has to behave like the adapter rather than serve fixtures.
        """
        return {"device_id": device_id, "count": len(routes), "routes": []}

    def recent(self, device_id: int, limit: int) -> list[dict]:
        """The DEFAULT descending page: every job of the device, newest first.

        Unsequenced rows are invisible only to the ascending cursor page — the plain
        collection is what tells a caller an apply is queued or running right now.
        """
        rows = [job for job in self.jobs if job["device_id"] == device_id]
        return list(reversed(rows))[:limit]

    def feed(self, device_id: int, after: int, limit: int) -> list[dict]:
        """The adapter's ascending page: sequenced rows only, in commit order.

        Unless a job was registered through :meth:`unsequenced_job`, which serves it at the
        head with no sequence at all.
        """
        rows = [
            job
            for job in self.jobs
            if job["device_id"] == device_id
            and (job["settle_seq"] > after if job["settle_seq"] is not None else job["id"] in self.unsequenced_in_feed)
        ]
        rows.sort(key=lambda job: (job["settle_seq"] is not None, job["settle_seq"] or 0))
        return rows[:limit]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Send headers and body at once: Nagle plus delayed ACK adds about 40 ms to each keep-alive response.
    disable_nagle_algorithm = True

    def log_message(self, *args):  # noqa: A003 — silence the stdlib access log
        pass

    @property
    def _store(self) -> SettlementStore:
        return self.server.store

    def _send(self, status: int, payload, headers: dict | None = None) -> None:
        self._store.requests.append((self.command, urlparse(self.path).path))
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _drain(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def _body(self) -> dict:
        return json.loads(self._drain() or b"{}")

    def _device_id_from_path(self, parsed) -> int:
        return int(parsed.path.split("/")[4])

    def do_POST(self):  # noqa: N802 — BaseHTTPRequestHandler's dispatch name
        parsed = urlparse(self.path)
        store = self._store

        if parsed.path.endswith("/deployment-evidence"):
            device_id = self._device_id_from_path(parsed)
            requested = self._body()["apply_attempt_ids"]
            self._send(200, deployment_wire(store.deployment_evidence(device_id, requested)))
            return

        # Drain the body so an unexpected POST cannot corrupt the next request on this connection.
        self._drain()
        self._send(404, {"error": {"code": "not_found", "message": f"unexpected request {self.path}"}})

    def do_PUT(self):  # noqa: N802 — BaseHTTPRequestHandler's dispatch name
        parsed = urlparse(self.path)
        store = self._store
        raw = self._drain()

        if parsed.path.startswith("/api/v1/netbox-devices/") and parsed.path.endswith("/link"):
            netbox_device_id = int(parsed.path.split("/")[4])
            self._send(200, store.bind(netbox_device_id, json.loads(raw), int(self.headers["X-Link-Seq"])))
            return

        if parsed.path.endswith("/static-route-intent"):
            device_id = self._device_id_from_path(parsed)
            if device_id not in store.devices:
                self._send(404, {"error": {"code": "not_found", "message": "Device not found"}})
                return
            selector = self.headers.get("X-Push-Seq")
            self._send(
                200,
                store.put_static_route_intent(
                    device_id,
                    json.loads(raw)["routes"],
                    source_push_seq=int(selector) if selector is not None else None,
                ),
            )
            return

        self._send(404, {"error": {"code": "not_found", "message": f"unexpected request {self.path}"}})

    def do_DELETE(self):  # noqa: N802 (the BaseHTTPRequestHandler dispatch name)
        parsed = urlparse(self.path)
        store = self._store
        raw = self._drain()
        if parsed.path.startswith("/api/v1/netbox-devices/") and parsed.path.endswith("/link"):
            netbox_device_id = int(parsed.path.split("/")[4])
            self._send(200, store.retire(netbox_device_id, json.loads(raw), int(self.headers["X-Link-Seq"])))
            return
        self._send(404, {"error": {"code": "not_found", "message": f"unexpected request {self.path}"}})

    def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler's dispatch name
        parsed = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        store = self._store

        if parsed.path == "/api/v1/netbox-devices/link-fence":
            self._send(200, {"max_link_seq": store.max_link_seq})
            return

        if parsed.path == "/api/v1/devices":
            store.devices_arrivals += 1
            time.sleep(store.devices_stall)
            if store.devices_status != 200:
                self._send(store.devices_status, {"error": {"code": "nso_error", "message": "the adapter is hung"}})
                return
            self._send(200, list(store.devices.values()))
            return

        if parsed.path == "/api/v1/jobs":
            device_id = query.get("device_id")
            # Both orders: a missing id raised inside the descending branch and dropped the connection.
            if device_id is None:
                self._send(422, {"error": {"code": "validation_error", "message": "device_id is required"}})
                return
            after = int(query.get("after_settle_seq") or 0)
            limit = int(query.get("limit") or 100)
            if query.get("order") == "asc":
                store.feed_requests.append((int(device_id), after, limit))
                if int(device_id) in store.feed_error_devices:
                    self._send(503, {"error": {"code": "nso_error", "message": "the settlement feed is down"}})
                    return
                rows = store.feed(int(device_id), after, limit)
            else:
                if int(device_id) in store.jobs_error_devices:
                    self._send(503, {"error": {"code": "nso_error", "message": "the jobs list is unavailable"}})
                    return
                rows = store.recent(int(device_id), limit)
            self._send(200, [job_wire(row) for row in rows], headers={STORE_INCARNATION_HEADER: store.incarnation})
            return

        if parsed.path.startswith("/api/v1/devices/") and parsed.path.endswith("/generations"):
            device_id = self._device_id_from_path(parsed)
            if device_id not in store.devices:
                self._send(404, {"error": {"code": "not_found", "message": "Device not found"}})
                return
            # Model the paginated contract: since_seq is exclusive, limit caps the page.
            cursor = int(query.get("since_seq") or 0)
            limit = int(query.get("limit") or 100)
            rows = [row for row in store.generations.get(device_id, []) if row["seq"] > cursor]
            self._send(200, [generation_wire(row, device_id) for row in rows[:limit]])
            return

        if parsed.path.startswith("/api/v1/devices/") and parsed.path.endswith("/static-route-intent"):
            device_id = int(parsed.path.split("/")[4])
            store.readback_requests.append(device_id)
            if store.on_readback is not None:
                store.on_readback()
            if store.intent_status != 200:
                self._send(
                    store.intent_status,
                    {"error": {"code": "nso_error", "message": "the read-back is unavailable"}},
                )
                return
            if store.intent_malformed:
                # A 200 whose body is not StaticRouteIntentOut: no ``routes`` at all.
                self._send(200, {"device_id": device_id})
                return
            self._send(200, {"device_id": device_id, "routes": store.routes.get(device_id, [])})
            return

        self._send(404, {"error": {"code": "not_found", "message": f"unexpected request {self.path}"}})


class FakeAdapter:
    """A running adapter lifespan: one store, served over a real loopback socket."""

    def __init__(self, store: SettlementStore | None = None):
        self.store = store or SettlementStore()
        self._serve()

    def _serve(self) -> None:
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.store = self.store
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def rebuild(self) -> SettlementStore:
        """End this lifespan and start a new one against a rebuilt store.

        The incarnation changes because the store is new, not because anything overwrote
        it — which is the only way the adapter itself can change it.
        """
        self.stop()
        self.store = SettlementStore()
        self._serve()
        return self.store
