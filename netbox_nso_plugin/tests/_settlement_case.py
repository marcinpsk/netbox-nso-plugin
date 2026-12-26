# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""Shared setup for the #1502 Appendix S settlement suites (S4 cursor, S5 verdicts+wiring).

Defined once, here, so the cursor chunk and the settlement chunk cannot drift on what a
device, an owned overlay or a per-route result looks like. The adapter is the real HTTP
double of :mod:`._settlement_adapter`; nothing here mocks the client.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlparse
from uuid import uuid4

from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Site
from django.db import transaction
from django.test import TransactionTestCase
from django.utils import timezone

from ._ownership_case import acquire_overlay
from ._settlement_adapter import FakeAdapter, LoopbackOnlySession, _Handler
from .mixins import IntentPushResetMixin, _CascadeFlushMixin

PUT = "netbox_nso_plugin.adapter_client.put_static_route_intent"
FINGERPRINT = "fp-a"


def _make_device(tag: str):
    mfg, _ = Manufacturer.objects.get_or_create(name=f"Se{tag}Mfg", slug=f"se{tag}mfg")
    dt, _ = DeviceType.objects.get_or_create(manufacturer=mfg, model=f"Se{tag}Dev", slug=f"se{tag}dev")
    role, _ = DeviceRole.objects.get_or_create(name=f"Se{tag}Role", slug=f"se{tag}role")
    site, _ = Site.objects.get_or_create(name=f"Se{tag}Site", slug=f"se{tag}site")
    return Device.objects.create(name=f"se-{tag}-rtr", device_type=dt, role=role, site=site)


def _make_mgmt(device, tag: str, adapter_device_id: int | None, *, adapter=None):
    from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

    inst, _ = NSOInstance.objects.get_or_create(
        name=f"se-{tag}-inst", defaults={"adapter_instance_id": f"se-{tag}-inst"}
    )
    management = NSODeviceManagement.objects.create(
        device=device,
        nso_instance=inst,
        nso_device_name=f"nso-se-{tag}",
    )
    if adapter_device_id is not None:
        from ._link_case import mark_link_served

        # A listed device carries source epoch 1: serve that epoch, or the link pass sees a diverged link.
        epoch = 1 if adapter is not None else None
        mark_link_served(management, adapter_device_id=adapter_device_id, source_epoch=epoch)
    if adapter is not None and adapter_device_id is not None:
        adapter.store.add_device(
            nso_instance=inst.name,
            nso_device_name=management.nso_device_name,
            netbox_device_id=device.pk,
            device_id=adapter_device_id,
        )
    return management


def _route(prefix, next_hop, *, devices=()):
    from netbox_routing.models import StaticRoute

    from ._static_route_case import _assign_without_push

    sr = StaticRoute.objects.create(prefix=prefix, next_hop=next_hop, metric=1)
    if devices:
        _assign_without_push(sr, *devices)
    return sr


def _own(sr, mgmt, *, generation, expected=True, status="deploying", orphan=False):
    """An owned overlay at *generation*, optionally without its Apply-attempt record."""
    from netbox_nso_plugin.models import NSOApplyAttempt, NSOStaticRouteState

    attempt_id = uuid4() if status == "deploying" else None
    if attempt_id is not None and not orphan:
        selected = {"static_route": generation}
        NSOApplyAttempt.objects.create(
            id=attempt_id,
            management=mgmt,
            adapter_device_id=mgmt.adapter_device_id,
            scope_revisions=selected,
            selected=selected,
            http_status=202,
            response={
                "device_id": mgmt.adapter_device_id,
                "outcome": "promoted",
                "selected": selected,
                "skipped": {},
                "generations": [{"generation_id": generation}],
            },
        )

    from netbox_nso_plugin.signals import suppress_intent_push

    with patch(PUT), transaction.atomic(), suppress_intent_push():
        return acquire_overlay(
            NSOStaticRouteState,
            management=mgmt,
            static_route=sr,
            status=status,
            apply_attempt_id=attempt_id,
            nso_prefix=str(sr.prefix or ""),
            nso_next_hop=str(sr.next_hop or ""),
            accepted_at=timezone.now(),
            intent_generation=generation,
            generation_started_at=timezone.now(),
            expected_generation=generation if expected else None,
            expected_fingerprint=FINGERPRINT if expected else "",
        )


def _stale_clock(state, minutes=90):
    """Age the generation clock past the stuck-deploying grace (default 10 minutes)."""
    from netbox_nso_plugin.models import NSOStaticRouteState

    NSOStaticRouteState.objects.filter(pk=state.pk).update(
        generation_started_at=timezone.now() - timedelta(minutes=minutes)
    )


def _result(route_id, generation, *, outcome="in_sync", fingerprint=FINGERPRINT, error=None):
    """One ``static_route_results`` entry, in the adapter's wire shape."""
    return {
        "route_id": route_id,
        "row_id": 1,
        "key": ["", "10.0.0.0/8", "10.0.0.1"],
        "fingerprint": fingerprint,
        "generation": generation,
        "outcome": outcome,
        "error": error,
    }


def _evidence_generation(generation_id, selected, settled_scopes=()):
    from netbox_nso_plugin import delivery
    from netbox_nso_plugin.refusal_contract import COUNT_KEYS
    from netbox_nso_plugin.refusal_registry import SECTION_COUNTER_KEYS, document_section_for_stream

    settled = bool(settled_scopes)
    sections = sorted({document_section_for_stream(stream) for stream in selected})
    result = (
        None
        if not settled
        else {
            **{key: dict.fromkeys(COUNT_KEYS, 0) for section in sections for key in SECTION_COUNTER_KEYS[section]},
            "row_outcomes": [],
            "refusals": [],
            "settlement_owners": [],
            "commit_acknowledged": True,
        }
    )
    return {
        "generation_id": generation_id,
        "seq": generation_id,
        "status": "settled" if settled else "running",
        "sections": sections,
        "stream_revisions": selected,
        "source_push_seq": {
            stream: None if stream in delivery.direct_streams() else revision for stream, revision in selected.items()
        },
        "carrier_job_id": generation_id,
        "carrier_job_status": "succeeded" if settled else "running",
        "carrier_job_result": result,
        "row_outcomes": [] if settled else None,
        "refusals": [] if settled else None,
        "carrier_job_error": None,
        "updated_at": timezone.now().isoformat(),
    }


def _pending_attempt_evidence(adapter_device_id, requested_ids, settled_scopes=()):
    """Build the adapter's evidence shape for real local attempt records.

    *settled_scopes* names the scopes the carrier proved in sync, turning the running
    generation into the terminal snapshot the Apply settler needs.
    """
    from django.db import connections

    from netbox_nso_plugin.models import NSOApplyAttempt

    try:
        local_attempts = NSOApplyAttempt.objects.in_bulk(requested_ids)
    finally:
        # Only this thread can close its own connection, and the worker outlives the request.
        connections.close_all()
    attempts = []
    unknown = []
    for attempt_id in requested_ids:
        attempt = local_attempts.get(attempt_id)
        if attempt is None or attempt.adapter_device_id != adapter_device_id:
            unknown.append(str(attempt_id))
            continue
        response = attempt.response
        generations = response.get("generations") if isinstance(response, dict) else None
        if not isinstance(generations, list) or not generations:
            unknown.append(str(attempt_id))
            continue
        generation_id = generations[0]["generation_id"]
        attempts.append(
            {
                "apply_attempt_id": str(attempt.pk),
                "admission_state": "admitted",
                "http_status": attempt.http_status,
                "response": response,
                "generations": [_evidence_generation(generation_id, attempt.selected, settled_scopes)],
            }
        )
    return {
        "device_id": adapter_device_id,
        "head": None,
        "blocked": False,
        "write_work_pending": bool(attempts),
        "held_jobs": [],
        "pending_generations": len(attempts),
        "attempts": attempts,
        "unknown_apply_attempt_ids": unknown,
    }


class _AdapterDoubleMixin:
    """Point the plugin at a live adapter double for the duration of one test.

    A mixin rather than a base class because the e2e chunk needs the same wiring under
    ``LiveServerTestCase`` — the adapter has to reach the plugin's own HTTP endpoint there,
    which a plain ``TransactionTestCase`` does not serve.
    """

    #: overridden by a suite whose double needs to answer more than the feed
    adapter_factory = FakeAdapter

    def setUp(self):
        super().setUp()
        from netbox_nso_plugin import adapter_client

        #: delivery scopes the evidence endpoint reports as settled; empty = still running
        self.settled_evidence_scopes = ()
        real_do_post = _Handler.do_POST

        def do_post(handler):
            parsed = urlparse(handler.path)
            if parsed.path.endswith("/deployment-evidence"):
                from uuid import UUID

                body = handler._body()
                requested_ids = [UUID(str(value)) for value in body.get("apply_attempt_ids", [])]
                device_id = handler._device_id_from_path(parsed)
                from ._settlement_wire import deployment_wire

                handler._send(
                    200,
                    deployment_wire(_pending_attempt_evidence(device_id, requested_ids, self.settled_evidence_scopes)),
                )
                return
            real_do_post(handler)

        evidence_endpoint = patch.object(_Handler, "do_POST", do_post)
        evidence_endpoint.start()
        self.addCleanup(evidence_endpoint.stop)

        blocked = patch("netbox_nso_plugin.adapter_client.requests.Session", LoopbackOnlySession)
        blocked.start()
        self.addCleanup(blocked.stop)
        adapter_client.reset_session()
        self.addCleanup(adapter_client.reset_session)

        self.adapter = self.adapter_factory()
        self.addCleanup(self.adapter.stop)
        self.addCleanup(self._reset_adapter_config)
        self._point_at(self.adapter)

    def _point_at(self, adapter):
        from netbox_nso_plugin import adapter_client
        from netbox_nso_plugin.models import AdapterConnection

        conn = AdapterConnection.objects.first()
        if conn is None:
            AdapterConnection.objects.create(url=adapter.url, enabled=True, timeout_seconds=10)
        else:
            AdapterConnection.objects.filter(pk=conn.pk).update(url=adapter.url, enabled=True)
        adapter_client.reset_config_cache()

    def _reset_adapter_config(self):
        from netbox_nso_plugin import adapter_client

        adapter_client.reset_config_cache()

    def _cursor(self, mgmt):
        from netbox_nso_plugin.models import NSODeviceManagement

        return NSODeviceManagement.objects.get(pk=mgmt.pk)

    def _tick(self):
        """Run one real ``RefreshDeviceSyncCacheJob`` — the plugin's per-device maintenance tick."""
        from uuid import uuid4

        from core.models import Job

        from netbox_nso_plugin.jobs import RefreshDeviceSyncCacheJob

        job = Job.objects.create(name=RefreshDeviceSyncCacheJob.name, job_id=uuid4())
        RefreshDeviceSyncCacheJob(job).run()


class _SettlementCase(IntentPushResetMixin, _CascadeFlushMixin, _AdapterDoubleMixin, TransactionTestCase):
    """The settlement suites' base: a live adapter double and a real transaction boundary."""

    serialized_rollback = False


class _CarrierMixin:
    """Drive Step 4 the way production does: notify endpoint → arbiter → queue → RQ worker.

    The queue is a throwaway **async** one on the configured Redis, and the worker is drained
    in burst mode by :meth:`_drain`. An ``is_async=False`` queue is not an option: it runs the
    body inline and, by its own docstring, bypasses the carrier CAS, so it would prove the
    reachability of a path production never takes. Nothing here calls the consumer,
    ``run_device_reconcile`` or the management command.

    Steps 1-3 of the reconcile (the family read) are stubbed. They are a different subsystem
    with a different adapter surface, and the question this harness exists to answer is
    whether **Step 4** is reached at all through the real transport.
    """

    def setUp(self):
        super().setUp()
        from uuid import uuid4

        import django_rq
        from rest_framework.test import APIClient
        from rq import Queue
        from users.constants import TOKEN_PREFIX
        from users.models import Token, User

        self.api = APIClient()
        user = User.objects.create_user(username=f"s5-carrier-{uuid4().hex[:8]}", is_superuser=True)
        token = Token.objects.create(user=user)
        self.header = {"HTTP_AUTHORIZATION": f"Bearer {TOKEN_PREFIX}{token.key}.{token.token}"}

        connection = django_rq.get_queue("default").connection
        self.queue = Queue(f"nso-s5-{uuid4().hex[:8]}", connection=connection)
        assert self.queue.is_async, "an inline queue bypasses the carrier CAS"
        self.addCleanup(self._drop_queue)
        queued = patch("django_rq.get_queue", return_value=self.queue)
        queued.start()
        self.addCleanup(queued.stop)

        read = patch("netbox_nso_plugin.reconcile.reconcile_device", return_value={})
        read.start()
        self.addCleanup(read.stop)

    def _drop_queue(self):
        """Redis outlives the test database, so the carrier pointers must go with the queue."""
        from netbox_nso_plugin.read_gate import carrier_key, marker_key

        for device_id in getattr(self, "_notified", ()):
            self.queue.connection.delete(carrier_key(device_id))
            self.queue.connection.delete(marker_key(device_id))
        self.queue.delete(delete_jobs=True)

    def _notify(self, device_id):
        """The adapter's own callback: ``POST /api/plugins/nso/sync-complete/``, authenticated."""
        self._notified = {*getattr(self, "_notified", set()), device_id}
        return self.api.post(
            "/api/plugins/nso/sync-complete/",
            {"netbox_device_id": device_id},
            format="json",
            **self.header,
        )

    def _drain(self):
        """Run the queued carrier. Asserting straight after the 202 would prove only that
        something was queued — CI starts Redis and no worker, and queued is not run."""
        from rq import SimpleWorker

        worker = SimpleWorker([self.queue], connection=self.queue.connection)
        worker.work(burst=True, with_scheduler=False)
        failed = self.queue.failed_job_registry.get_job_ids()
        assert not failed, f"the carrier job failed: {failed}"


class _CarrierCase(_CarrierMixin, _SettlementCase):
    """A settlement case whose Step 4 is reached through the real queued carrier."""


def _execution_result():
    return {
        "row_outcomes": [],
        "refusals": [],
        "settlement_owners": [],
        "commit_acknowledged": True,
        "static_route_count_by_outcome": {"in_sync": 0, "apply_failed": 0, "not_applied": 0, "unavailable": 0},
    }


def _record_execution(management, store, job, *, state="consumed"):
    import copy

    from netbox_nso_plugin.durable_capture import mapping_epoch
    from netbox_nso_plugin.models import NSOApplyAttempt, NSOApplyExecution

    attempt = NSOApplyAttempt.objects.create(
        management=management,
        adapter_device_id=management.adapter_device_id,
        source_epoch=management.adapter_source_epoch,
        trigger_kind="cadence",
    )
    result = copy.deepcopy(job["result"])
    projection = {
        "generation_id": job["id"],
        "seq": job["id"],
        "status": "settled",
        "sections": ["static_route"],
        "stream_revisions": {"static_route": 7},
        "source_push_seq": {"static_route": 41},
        "carrier_job_id": job["id"],
        "carrier_job_status": job["status"],
        "carrier_job_result": result,
        "carrier_job_error": None,
        "updated_at": job["updated_at"],
        "row_outcomes": result["row_outcomes"],
        "refusals": result["refusals"],
    }
    return NSOApplyExecution.objects.create(
        attempt=attempt,
        management=management,
        mapping_epoch=mapping_epoch(management),
        adapter_device_id=management.adapter_device_id,
        store_incarnation=store.incarnation,
        generation_id=job["id"],
        generation_seq=job["id"],
        carrier_job_id=job["id"],
        terminal_at=timezone.now(),
        terminal_projection=projection,
        consumption_state=state,
        consumed_at=timezone.now(),
    )
