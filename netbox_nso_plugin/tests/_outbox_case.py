# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""#1503 Appendix O (O1): shared fixtures for the claim protocol and the drain pass.

The claim renders inside its own transaction and sends outside it, so its pins cross
transaction boundaries and run as ``TransactionTestCase``. That means no wrapping test
transaction and real commits, which is also what lets :class:`ReceiptAdapter` stand in for
the far side at the transport boundary: it keeps one receipt per endpoint, so a replay of
an already-accepted sequence returns the stored response and applies nothing, exactly as
§4.4's admission table requires.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import hashlib
import json
import re
import threading
import time
from unittest.mock import MagicMock, patch

import requests
from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Site
from django.db import connection, transaction

from netbox_nso_plugin.adapter_client import AdapterError
from netbox_nso_plugin.outbox import CONTRIBUTION_KIND_ORDINARY
from netbox_nso_plugin.ownership_grants import OwnershipGrant

from ._adapter_http import _REAL_SESSION, make_response

PUT_STATIC = "netbox_nso_plugin.adapter_client.put_static_route_intent"
PUT_VLAN = "netbox_nso_plugin.adapter_client.put_vlan_intent"
CFG = {"url": "http://adapter", "token": "tok", "verify_tls": True, "ca_cert_path": None, "timeout": 30}


def make_device(tag: str, index: int = 1):
    """A device with the minimum NetBox scaffolding a management row needs."""
    mfg, _ = Manufacturer.objects.get_or_create(name=f"Cl{tag}Mfg", slug=f"cl{tag}mfg")
    dt, _ = DeviceType.objects.get_or_create(manufacturer=mfg, model=f"Cl{tag}Dev", slug=f"cl{tag}dev")
    role, _ = DeviceRole.objects.get_or_create(name=f"Cl{tag}Role", slug=f"cl{tag}role")
    site, _ = Site.objects.get_or_create(name=f"Cl{tag}Site", slug=f"cl{tag}site")
    return Device.objects.create(name=f"cl-{tag}-rtr-{index}", device_type=dt, role=role, site=site)


def open_provision_attempt(management, *, job_id=None):
    """Create the canonical open provision attempt for one management row."""
    from netbox_nso_plugin.models import NSOProvisionTombstone

    tombstone = NSOProvisionTombstone(
        netbox_device_id=management.device_id,
        nso_instance=management.nso_instance.adapter_instance_id,
        nso_device_name=management.nso_device_name,
        canonical_request={},
        adapter_job_id=management.onboard_job_id if job_id is None else job_id,
    )
    tombstone.canonical_request = {"provision_attempt_id": str(tombstone.provision_attempt_id)}
    tombstone.save(force_insert=True)
    return tombstone


def make_mgmt(device, tag: str, adapter_device_id: int):
    from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

    from ._link_case import mark_link_served

    inst, _ = NSOInstance.objects.get_or_create(
        name=f"cl-{tag}-inst", defaults={"adapter_instance_id": f"cl-{tag}-inst"}
    )
    management = NSODeviceManagement.objects.create(
        device=device,
        nso_instance=inst,
        nso_device_name=f"nso-cl-{tag}-{device.pk}",
    )
    # A served link, as a finished link attempt leaves it: intent delivery waits for one (#1930).
    return mark_link_served(management, adapter_device_id=adapter_device_id, source_epoch=None)


def make_managed(tag: str, adapter_device_id: int, index: int = 1):
    """A managed device, with the fixture's own drain silenced."""
    with without_commit_drain(), transaction.atomic():
        device = make_device(tag, index)
        return device, make_mgmt(device, tag, adapter_device_id)


def mirror_update(instance, **values):
    """Persist lifecycle-only fixture fields through the production mirror permit."""
    from netbox_nso_plugin.intent_state import update_mirror_fields
    from netbox_nso_plugin.status_machine import OWNED_STATES

    if values.get("status") in OWNED_STATES and instance.status not in OWNED_STATES:
        return content_update(instance, **values)
    return update_mirror_fields(instance, **values)


def system_job(job_class):
    """One plugin system job bound to a fresh core Job row, as the worker runs it."""
    from uuid import uuid4

    from core.models import Job

    return job_class(Job.objects.create(name=job_class.name, job_id=uuid4()))


def reset_renderer_audit_rotation(test_case):
    """Reset process-local audit cursors before and after one test case."""
    from netbox_nso_plugin import renderer_audit

    def reset():
        renderer_audit._SCOPE_ROTATION.clear()

    reset()
    test_case.addCleanup(reset)


def trust_scope(device, management, scope):
    """Certify the current render as one scope's verified baseline."""
    from django.utils import timezone

    from netbox_nso_plugin import delivery
    from netbox_nso_plugin.models import NSOIntentRevision

    revision, _created = NSOIntentRevision.objects.get_or_create(device=device, scope=scope)
    revision.verified_revision = revision.revision
    revision.verified_fingerprint = delivery.canonical_fingerprint(
        delivery.render(scope, device.pk, management.adapter_device_id).payload
    )
    revision.verified_at = timezone.now()
    revision.save(update_fields=["verified_revision", "verified_fingerprint", "verified_at", "updated_at"])
    return revision


def direct_test_selection(management, registry):
    """Supply unrelated switching selections to a focused promotion transaction."""
    from netbox_nso_plugin.models import NSOIntentRevision

    direct = (entry for entry in registry.values() if not entry.in_protocol)
    selections = {}
    sources = {}
    for entry in direct:
        revision, _ = NSOIntentRevision.objects.get_or_create(device=management.device, scope=entry.key)
        selections[entry.section] = 1
        sources[entry.key] = revision.revision
    return {"direct_selected": selections, "direct_source_revisions": sources}


def content_update(instance, **values):
    """Persist a fixture change through the production exact writer."""
    from netbox_nso_plugin.renderer_writer import (
        RendererMutationPlan,
        planned_save,
        renderer_mirror_writes,
        renderer_writes,
    )

    current = type(instance).objects.get(pk=instance.pk)
    candidate = copy.copy(current)
    for field_name, value in values.items():
        setattr(candidate, field_name, value)
    from ._ownership_case import stamp_owned_fixture

    fields = set(stamp_owned_fixture(candidate, tuple(values)))
    values.update({field: getattr(candidate, field) for field in fields})
    plan = RendererMutationPlan.build(
        grant=OwnershipGrant("create"), saves=(planned_save(candidate, update_fields=fields),)
    )
    mutation = renderer_writes if plan.changes_content else renderer_mirror_writes
    with without_commit_drain(), mutation(plan) as writer:
        writer.save(candidate, update_fields=fields)
    for field_name, value in values.items():
        setattr(instance, field_name, value)
    return candidate


def content_bulk_update(instance, **values):
    """Persist set-based fixture DML through the production exact writer."""
    from netbox_nso_plugin.renderer_writer import (
        RendererMutationPlan,
        planned_set_update,
        renderer_mirror_writes,
        renderer_writes,
    )

    from ._ownership_case import stamp_owned_fixture

    candidate = type(instance).objects.get(pk=instance.pk)
    for name, value in values.items():
        setattr(candidate, name, value)
    fields = stamp_owned_fixture(candidate, tuple(values))
    values.update({field: getattr(candidate, field) for field in fields})
    model = type(instance)
    plan = RendererMutationPlan.build(
        grant=OwnershipGrant("create"),
        set_updates=(planned_set_update(model.objects.filter(pk=instance.pk), **values),),
    )
    mutation = renderer_writes if plan.changes_content else renderer_mirror_writes
    with without_commit_drain(), mutation(plan) as writer:
        writer.set_update(model, plan.write_set[0], **values)
    for field_name, value in values.items():
        setattr(instance, field_name, value)
    return type(instance).objects.get(pk=instance.pk)


def own_vlan(mgmt, vid: int, tag: str):
    """One owned VLAN overlay, which is what a VLAN render puts on the wire."""
    from ipam.models import VLAN, VLANGroup

    from netbox_nso_plugin.models import NSOVLANState
    from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_save, renderer_writes

    with without_commit_drain(), transaction.atomic():
        group, _ = VLANGroup.objects.get_or_create(
            slug=f"nso-{mgmt.device_id}",
            defaults={"name": f"NSO {mgmt.device.name}"},
        )
        vlan = VLAN.objects.create(group=group, vid=vid, name=f"cl-{tag}-v{vid}")
        from ._ownership_case import stamp_owned_fixture

        state = NSOVLANState(management=mgmt, vlan=vlan, status="accepted")
        stamp_owned_fixture(state)
        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("create"),
            saves=(planned_save(state, force_insert=True, natural_key=("management", "vlan")),),
        )
        with renderer_writes(plan) as writer:
            writer.save(state, force_insert=True)
        return state


def write_vlan_state(state, **values):
    """Persist one owned VLAN-overlay mutation through the converted writer seam."""
    import copy

    from netbox_nso_plugin.renderer_writer import (
        RendererMutationPlan,
        planned_save,
        renderer_mirror_writes,
        renderer_writes,
    )

    candidate = copy.copy(type(state).objects.get(pk=state.pk))
    for field_name, value in values.items():
        setattr(candidate, field_name, value)
    from ._ownership_case import stamp_owned_fixture

    fields = stamp_owned_fixture(candidate, tuple(sorted(values)))
    values.update({field: getattr(candidate, field) for field in fields})
    plan = RendererMutationPlan.build(
        grant=OwnershipGrant("create"), saves=(planned_save(candidate, update_fields=fields),)
    )
    mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
    with mutation as writer:
        writer.save(candidate, update_fields=fields)
    for field_name, value in values.items():
        setattr(state, field_name, value)
    return candidate


def delete_vlan_state(state):
    """Delete one VLAN overlay through the converted writer seam."""
    from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_delete, renderer_writes

    current = type(state).objects.get(pk=state.pk)
    plan = RendererMutationPlan.build(grant=OwnershipGrant("create"), deletes=(planned_delete(current),))
    with renderer_writes(plan) as writer:
        return writer.delete(current)


def rename_vlan(state, name):
    """Persist one native VLAN-name edit through the converted family workflow."""
    from netbox_nso_plugin.vlan_reconciler import save_vlan_content

    vlan = type(state.vlan).objects.get(pk=state.vlan_id)
    vlan.name = name
    saved = save_vlan_content(vlan, update_fields=("name",))
    state.vlan.name = saved.name
    return saved


def own_route(mgmt, prefix: str, next_hop: str, *, device=None):
    """A route assigned to the device and owned by it, as the accept path leaves it."""
    from netbox_routing.models import StaticRoute

    from ._static_route_case import _assign_and_accept

    with without_commit_drain(), transaction.atomic():
        route = StaticRoute.objects.create(prefix=prefix, next_hop=next_hop, metric=1)
        _assign_and_accept(route, device or mgmt.device)
    return route


def entries(device, scope, *, unconsumed=None):
    """The key's outbox rows in entry-id order, optionally only the unconsumed ones."""
    from netbox_nso_plugin.models import NSOIntentOutboxEntry

    rows = NSOIntentOutboxEntry.objects.filter(device=device, scope=scope)
    if unconsumed is True:
        rows = rows.filter(consumed_by_push_seq__isnull=True)
    elif unconsumed is False:
        rows = rows.filter(consumed_by_push_seq__isnull=False)
    return list(rows.order_by("id"))


def state_of(device, scope):
    from netbox_nso_plugin.models import NSOIntentOutboxState

    return NSOIntentOutboxState.objects.filter(device=device, scope=scope).first()


def expire_claim(device, scope) -> bool:
    """Age whatever lease the key holds, and answer whether it held one at all."""
    from datetime import timedelta

    from netbox_nso_plugin import drain
    from netbox_nso_plugin.models import NSOIntentOutboxState

    state = state_of(device, scope)
    if state is None or state.claimed_at is None:
        return False
    NSOIntentOutboxState.objects.filter(pk=state.pk).update(
        claimed_at=state.claimed_at - drain.LEASE - timedelta(seconds=1)
    )
    return True


def enqueue(device, scope, *, transitions=(), delete_origin=False, kind=CONTRIBUTION_KIND_ORDINARY):
    """Append one entry the way an operator transaction does, without a render."""
    from netbox_nso_plugin import outbox
    from netbox_nso_plugin.intent_state import content_mutation

    with content_mutation({(device.pk, scope)}):
        outbox.enqueue(device.pk, scope, transitions=transitions, delete_origin=delete_origin, kind=kind)


def in_thread(work, timeout=30):
    """Run *work* on its own database connection, and re-raise whatever it raised.

    A pin that needs a second committed transaction needs a second connection: the test's
    own connection is the one under test, and a nested ``atomic()`` on it is a savepoint.
    """
    import threading

    from django.db import connection

    errors: list[BaseException] = []

    def _run():
        try:
            work()
        except BaseException as exc:  # noqa: BLE001 (re-raised on the caller's thread)
            errors.append(exc)
        finally:
            connection.close()

    worker = threading.Thread(target=_run)
    worker.start()
    worker.join(timeout=timeout)
    assert not worker.is_alive(), "the worker transaction never finished"
    if errors:
        raise errors[0]


def wait_until_postgres_blocks(
    pid: int,
    description: str,
    timeout: float = 5.0,
    *,
    locktype: str | None = None,
) -> None:
    """Wait until PostgreSQL reports that one test connection is waiting for a lock."""
    from django.db import connection

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            query = "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted"
            params: list = [pid]
            if locktype is not None:
                query += " AND locktype = %s"
                params.append(locktype)
            query += ")"
            cursor.execute(query, params)
            if cursor.fetchone()[0]:
                return
        time.sleep(0.01)
    raise AssertionError(f"{description} never blocked on a database lock")


_commit_drain_patch_lock = threading.Lock()
_commit_drain_patch_depth = 0
_commit_drain_original = None


def _suppressed_commit_drain(*args, **kwargs):
    return None


@contextlib.contextmanager
def without_commit_drain():
    """Leave the key's entries unconsumed by silencing the commit callback.

    Since the O1.19 swap the commit callback IS the drain, so an edit that commits sends
    for real and retires its rows. A pin that has to construct a specific outbox state —
    an unconsumed tail, a stuck claim, a barrier between two operations — cannot let that
    happen mid-fixture. The production trigger has pins of its own
    (``test_intent_outbox_swap``); silencing it here is about arranging the world, never
    about what the drain does with it.
    """
    from netbox_nso_plugin import signals

    global _commit_drain_original, _commit_drain_patch_depth
    with _commit_drain_patch_lock:
        if _commit_drain_patch_depth == 0:
            _commit_drain_original = signals._drain_intent_pushes
            signals._drain_intent_pushes = _suppressed_commit_drain
        _commit_drain_patch_depth += 1
    try:
        yield
    finally:
        with _commit_drain_patch_lock:
            _commit_drain_patch_depth -= 1
            if _commit_drain_patch_depth == 0:
                signals._drain_intent_pushes = _commit_drain_original
                _commit_drain_original = None


def partition(*, executed=(), degraded=(), moot=(), removed=()) -> dict:
    """One adapter answer in §4.4's shape: three id lists plus the rows it removed uncorrelated.

    The three lists must partition the requested set exactly, which is what the plugin
    validates. ``removed`` carries the triples of the ``route_id IS NULL`` rows the request
    removed that no requested id claimed, reported on every request mode.
    """
    return {
        "count": 0,
        "deleted_executed_ids": list(executed),
        "deleted_degraded_ids": list(degraded),
        "deleted_moot_ids": list(moot),
        "removed_uncorrelated": list(removed),
    }


def triple(prefix, next_hop, vrf=""):
    from netbox_nso_plugin.outbox import triple_of

    return triple_of(vrf, prefix, next_hop)


def last_acked(mgmt, route):
    from netbox_nso_plugin.models import NSOStaticRouteState

    row = NSOStaticRouteState.objects.filter(management=mgmt, static_route=route).first()
    return row.last_acked_triple if row else None


@contextlib.contextmanager
def marking_mode(scope, mode):
    """Temporarily set one delivery key's marking mode and restore it afterward."""
    from netbox_nso_plugin import delivery

    registry = delivery.delivery_keys()
    original = registry[scope]
    registry[scope] = dataclasses.replace(original, marking_mode=mode)
    try:
        yield
    finally:
        registry[scope] = original


@contextlib.contextmanager
def as_per_object(scope):
    """Run the block with *scope* in ``per_object`` marking mode, which O3 makes permanent.

    O1.20 records the ids in both modes and gates only emission on the mode, so a pin over
    the per-object acknowledgement can flip the registry entry and change nothing else.
    """
    from netbox_nso_plugin.delivery import MARKING_PER_OBJECT

    with marking_mode(scope, MARKING_PER_OBJECT):
        yield


_DEVICE_IN_URL = re.compile(r"/devices/(\d+)/")
#: What a body entry is called on each scope's wire, so one device model serves both.
_BODY_KEYS = ("route_id", "vlan_id")


def _body_members(body) -> set:
    """The objects a full-replace body claims for the device.

    Every mirrored scope wraps its list under one key of its own (``vlans``, ``routes``),
    so the wrapper is walked rather than named: the pin is about membership, not spelling.
    """
    if isinstance(body, dict):
        entries_ = [
            entry
            for name, value in body.items()
            if name != "deleted_routes" and isinstance(value, list)
            for entry in value
        ]
    else:
        entries_ = list(body or [])
    members = set()
    for entry in entries_:
        if not isinstance(entry, dict):
            continue
        for name in _BODY_KEYS:
            if name in entry:
                members.add((name, entry[name]))
    return members


class ReceiptAdapter:
    """The far side of a push, keeping §4.4's receipt per endpoint.

    Stands in at the transport boundary only (the one place a double is warranted), so the
    sequence header, the query flags and the body all travel through the real client. A
    request whose sequence and digest match the stored receipt is a REPLAY: the stored
    response comes back and nothing is applied a second time, which is what makes a lost
    outcome resolvable.

    It also keeps the DEVICE, because the pins over marking are about what the device ends
    up carrying, not about which request went out: a full-replace push RETRACTS what it
    omits when it is marked and DETACHES it when it is not, which is X9's ratified rule.
    """

    #: What a send can raise past the adapter client, and so all ``fail_with`` may carry: a
    #: builtin injected here would enter the caller through a boundary production never crosses.
    INJECTABLE = (requests.RequestException, AdapterError)

    def __init__(self, respond=None):
        self.receipts: dict[str, dict] = {}
        #: The adapter's link fence maximum, which a restore reads (#1930).
        self.max_link_seq = 0
        self.receipt_reads: list[dict] = []
        self.global_max_route_id: int | None = None
        self.include_global_max_route_id = True
        self.applied: list[tuple[str, object]] = []
        self.requests: list[dict] = []
        self.replays = 0
        self.fail_with: Exception | None = None
        self.drop_response_once = False
        #: Adapter device ids whose every request fails, for the replayably failing key.
        self.fail_devices: set[int] = set()
        #: Per adapter device id: what the device carries, and what it no longer owns.
        self.on_device: dict[int, set] = {}
        self.detached: dict[int, set] = {}
        #: The jobs one full-replace would execute, in request order. Each names the
        #: per-object marking that decides retract versus detach.
        self.jobs: list[dict] = []
        self._owned: dict[int, set] = {}
        self.preparation_revisions: dict[str, int] = {}
        self._respond = respond or self.default_response

    @staticmethod
    def _default_response(body):
        """Answer static routes in the landed adapter shape and other scopes by count."""
        if isinstance(body, dict) and "source_revision" in body:
            return {
                "status": "prepared",
                "stream": "lag" if "bundles" in body else "switchport",
                "selection_revision": max(1, body["source_revision"]),
                "unauthorized_deleted_roots": [],
            }
        if isinstance(body, dict) and "deleted_routes" in body:
            return {
                **partition(executed=[record["route_id"] for record in body["deleted_routes"]]),
                "count": len(body.get("routes") or []),
                "routes": [],
            }
        values = next(iter(body.values()), []) if isinstance(body, dict) else body
        return {"count": len(values or [])}

    def default_response(self, body):
        """Allocate each accepted preparation's exact per-endpoint revision."""
        response = self._default_response(body)
        if response.get("status") == "prepared":
            endpoint = self.requests[-1]["url"]
            revision = self.preparation_revisions.get(endpoint, 0) + 1
            self.preparation_revisions[endpoint] = revision
            return {**response, "selection_revision": revision}
        return response

    @property
    def sequences(self) -> list[int | None]:
        return [request["push_seq"] for request in self.requests]

    def _apply_to_device(self, url, body, params) -> None:
        """Move the device to what this request authorizes, and nothing further."""
        found = _DEVICE_IN_URL.search(url)
        if found is None:
            return
        device_id = int(found.group(1))
        members = _body_members(body)
        on_device = self.on_device.setdefault(device_id, set())
        detached = self.detached.setdefault(device_id, set())
        dropped = self._owned.setdefault(device_id, set()) - members
        if params.get("store_only") == "true":
            self._owned[device_id] = members
            return
        if params.get("backfill_only") == "true":
            return
        deleted_routes = body.get("deleted_routes") if isinstance(body, dict) else None
        if params.get("delete_origin") == "true" and not deleted_routes:
            on_device -= dropped  # authorized retraction: the object leaves the device
        elif deleted_routes is not None:
            marked = {("route_id", int(record["route_id"])) for record in deleted_routes}
            for member in sorted(dropped):
                marking = "delete_origin" if member in marked else "detach"
                self.jobs.append({"device_id": device_id, "member": member, "marking": marking})
                if marking == "delete_origin":
                    on_device.discard(member)
                elif member in on_device:
                    detached.add(member)
        else:
            detached |= dropped & on_device  # an unmarked shrink un-owns, it never removes
        on_device |= members
        detached -= members
        self._owned[device_id] = members

    def session(self):
        """A ``spec=requests.Session`` stand-in whose ``request`` runs the admission.

        It models admission and nothing about the transport. In particular ``close()`` does
        NOT abort a request in flight, because the real one does not either: it empties the
        connection pool and leaves a borrowed connection alone. The deadline's abort is
        pinned against a real socket instead (``test_intent_outbox_deadline``).
        """
        session = MagicMock(spec=_REAL_SESSION)
        session.request.side_effect = self.handle
        return session

    def patches(self):
        """The two patches a send needs: the resolved config and the session factory.

        A NEW stand-in per call, because a deadline-bearing send owns its session and closes
        it: one shared object would make the first close the last request of the test.
        """
        return (
            patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=CFG),
            patch("netbox_nso_plugin.adapter_client.requests.Session", side_effect=self.session),
        )

    def handle(self, method, url, **kwargs):
        """Answer one request as the far side does; a composed double delegates here."""
        if method == "GET" and url.endswith("/api/v1/netbox-devices/link-fence"):
            return make_response(200, {"max_link_seq": self.max_link_seq})
        return self._handle(method, url, **kwargs)

    def _handle(self, method, url, **kwargs):
        if self.fail_with is not None:
            if not isinstance(self.fail_with, self.INJECTABLE):
                raise AssertionError(
                    "ReceiptAdapter.fail_with must be a requests.RequestException or an AdapterError, not "
                    f"{type(self.fail_with).__name__}: the adapter client raises nothing else out of a send, "
                    "so a builtin here would exercise a path production cannot reach"
                )
            raise self.fail_with
        if any(f"/devices/{device_id}/" in url for device_id in self.fail_devices):
            raise requests.exceptions.ConnectionError(f"the far side refuses {url}")
        if method == "GET" and url.endswith("/api/v1/intent-receipts"):
            return self._serve_receipts(kwargs.get("params") or {})
        headers = kwargs.get("headers") or {}
        raw_seq = headers.get("X-Push-Seq")
        seq = int(raw_seq) if raw_seq is not None else None
        if "data" in kwargs:
            wire = kwargs["data"]
            wire = wire.encode() if isinstance(wire, str) else wire
            body = json.loads(wire)
        else:
            body = kwargs.get("json")
            wire = json.dumps(body, allow_nan=False).encode()
        params = kwargs.get("params") or {}
        digest = hashlib.sha256(wire).hexdigest()
        self.requests.append({"url": url, "push_seq": seq, "body": body, "params": params})

        receipt = self.receipts.get(url)
        if receipt is not None and seq is not None and seq <= receipt["push_seq"]:
            if seq < receipt["push_seq"]:
                return make_response(409, {"error": {"code": "stale", "message": "sequence is stale"}})
            if digest != receipt["digest"]:
                return make_response(
                    409, {"error": {"code": "sequence_reuse", "message": "sequence reused with a different body"}}
                )
            self.replays += 1
            return make_response(200, receipt["response"])

        response = self._respond(body)
        if isinstance(response, tuple):
            status, payload = response
            return make_response(status, payload)
        prepared = isinstance(response, dict) and response.get("status") == "prepared"
        if prepared:
            found = _DEVICE_IN_URL.search(url)
            if found is not None:
                response = {"device_id": int(found.group(1)), **response}
        self.applied.append((url, body))
        if not prepared:  # a preparation only stages its snapshot; Apply authorizes it
            self._apply_to_device(url, body, params)
        if seq is not None:
            self.receipts[url] = {
                "push_seq": seq,
                "digest": digest,
                "response": response,
                "params": dict(params),
            }
        if self.drop_response_once:  # the receipt commits with the write, so a retry replays it
            self.drop_response_once = False
            raise requests.exceptions.ConnectionError("the request was stored but its response was lost")
        return make_response(200, response)

    def _serve_receipts(self, params):
        """Serve the adapter's landed receipt JSON, including fleet-wide maxima."""
        rows = []
        for url, receipt in self.receipts.items():
            found = _DEVICE_IN_URL.search(url)
            if found is None:
                continue
            device_id = int(found.group(1))
            if "/static-route-intent" in url:
                section = "static_route"
            elif "/vlan-intent" in url:
                section = "vlan"
            else:
                continue
            row = {
                "device_id": device_id,
                "section": section,
                "push_seq": receipt["push_seq"],
                "request_digest": receipt["digest"],
                "store_only": receipt["params"].get("store_only") == "true",
                "delete_origin": receipt["params"].get("delete_origin") == "true",
                "backfill_only": receipt["params"].get("backfill_only") == "true",
                "status_code": 200,
                "response": receipt["response"],
                "generation_id": None,
                "created_at": "2026-08-12T00:00:00Z",
                "updated_at": "2026-08-12T00:00:00Z",
            }
            if params.get("device_id") is not None and int(params["device_id"]) != device_id:
                continue
            if params.get("section") is not None and params["section"] != section:
                continue
            rows.append(row)
        self.receipt_reads.append(dict(params))
        maximum = max((receipt["push_seq"] for receipt in self.receipts.values()), default=None)
        document = {"receipts": rows, "global_max_push_seq": maximum}
        if self.include_global_max_route_id:
            document["global_max_route_id"] = self.global_max_route_id
        return make_response(200, document)

    def place(self, adapter_device_id: int, *members) -> None:
        """Seed what the device already carries, which a push may only narrow when marked."""
        self.on_device.setdefault(adapter_device_id, set()).update(members)
        self._owned.setdefault(adapter_device_id, set()).update(members)


def end_waiting_holder(holder) -> None:
    """End a holder whose setup timed out: release it and cancel its lock wait until its thread ends."""
    holder.release.set()
    end = time.monotonic() + 20
    while holder.thread.is_alive() and time.monotonic() < end:
        if holder.pid is not None:
            with connection.cursor() as cursor:
                # A release event cannot interrupt a lock wait in PostgreSQL.
                cursor.execute("SELECT pg_cancel_backend(%s)", [holder.pid])
        holder.thread.join(0.5)
    assert not holder.thread.is_alive(), "the holder thread never ended"


class HeldRowLock:
    """Hold FOR UPDATE on one row from a second connection, as an operator edit does."""

    def __init__(self, row):
        self.row = row
        self.release = threading.Event()
        self.held = threading.Event()
        self.pid = None
        self.error = None
        self.thread = threading.Thread(target=self._hold, daemon=True)

    def _hold(self):
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    self.pid = cursor.fetchone()[0]
                list(type(self.row).objects.select_for_update(of=("self",)).filter(pk=self.row.pk).order_by())
                self.held.set()
                self.release.wait(30)
        except Exception as exc:  # noqa: BLE001 (kept for the test that set up this holder)
            self.error = exc
        finally:
            connection.close()

    def __enter__(self):
        self.thread.start()
        if not self.held.wait(10):
            end_waiting_holder(self)
            raise AssertionError("the holder never took the row lock")
        return self

    def __exit__(self, *exc):
        self.release.set()
        self.thread.join(10)


def short_lock_timeout(test_case, timeout="2s"):
    """Make this connection's lock waits end after *timeout*, and give back the session's own value when the test ends."""
    with connection.cursor() as cursor:
        cursor.execute("SHOW lock_timeout")
        original = cursor.fetchone()[0]
        cursor.execute("SELECT set_config('lock_timeout', %s, false)", [timeout])

    def reset():
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('lock_timeout', %s, false)", [original])

    test_case.addCleanup(reset)


def deliver_now(key: str, device_id, adapter_device_id):
    """Render one key and send it at once, for tests of the render and send path.

    Production sends only through the claim drain. This helper skips the outbox claim and its push
    sequence, so it never reaches a real adapter. A direct key goes through switching preparation.
    """
    from netbox_nso_plugin import adapter_client, delivery, drain
    from netbox_nso_plugin.models import LINK_READY, NSODeviceManagement
    from netbox_nso_plugin.renderer_audit import (
        RendererAuditBudgetExceeded,
        RendererAuditRepairFailed,
        audit_renderer_scopes,
    )

    if key in delivery.direct_keys():
        # push_now spends this budget on the switching preparation too, as the drain does.
        deadline_at = drain._send_clock() + drain.SEND_DEADLINE.total_seconds()
        response = drain.push_now(device_id, key, force=True, deadline_at=deadline_at)
        if response is None:
            raise adapter_client.AdapterError("Switching preparation failed.", code="preparation_failed")
        return response
    try:
        audit_renderer_scopes(
            device_id,
            (key,),
            trigger="tests.deliver_now",
            pre_capture=True,
            deadline=time.monotonic() + drain.SEND_DEADLINE.total_seconds(),
        )
    except (RendererAuditBudgetExceeded, RendererAuditRepairFailed) as exc:
        raise adapter_client.AdapterError("Renderer audit failed.", code="renderer_audit_failed") from exc
    control = (
        NSODeviceManagement.objects.filter(LINK_READY, device_id=device_id, adapter_device_id=adapter_device_id)
        .values_list("link_control_seq", flat=True)
        .first()
    )
    if control is None:
        raise adapter_client.AdapterError("The adapter link of this device is not recorded.", code="link_not_ready")
    rendered = delivery.render(key, device_id, adapter_device_id)
    # The send budget starts after the audit and the render, so that a slow preparation cannot use it.
    deadline_at = drain._send_clock() + drain.SEND_DEADLINE.total_seconds()
    return delivery.send(rendered, rendered.payload, link_control_seq=control, deadline_at=deadline_at)
