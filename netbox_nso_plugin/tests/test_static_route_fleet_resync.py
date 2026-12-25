# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""#1396 R3 P1 — the fleet driver that backfills ``route_id`` into the adapter's intent.

The adapter keeps its replacement fence shut while any stored row has a NULL ``route_id``,
and it evaluates the fence on the PRE-mutation row set — so the push that fills the last
NULL is still fence-shut and the fence opens only on the *next* one. One pass over the
fleet is what gets every device there.

Pins P1.5 (drift detection must not gate the backfill), P1.6 (a rejected device is reported
failed and the command exits non-zero), P1.7/P1.8 (store-only, so the reduced-or-changed
snapshot writes no tombstone and enqueues no job).

Every case is a ``TransactionTestCase``: the pass now arms in one committed transaction and
then takes a forced claim, which refuses to run inside a caller's block (§4.2). A wrapping
test transaction would make every device report the refusal as a rejection.
"""

from __future__ import annotations

import contextlib
import threading
from io import StringIO
from unittest.mock import patch

import requests
from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Site
from django.core.management import CommandError, call_command
from django.db import connection, transaction
from django.test import TransactionTestCase

from netbox_nso_plugin.ownership_grants import OwnershipGrant

from ._link_case import mark_link_served
from ._outbox_case import ReceiptAdapter, without_commit_drain
from ._ownership_case import acquire_overlay
from .mixins import IntentPushResetMixin, _CascadeFlushMixin

COMMAND = "nso_resync_static_route_intent"


_DEFAULT_RESPONSE = object()


def _apply_attempt(management):
    from netbox_nso_plugin.models import NSOApplyAttempt

    return NSOApplyAttempt.objects.create(management=management).pk


@contextlib.contextmanager
def _route_http(*, respond=None, response=_DEFAULT_RESPONSE, error=None):
    adapter = ReceiptAdapter()
    if respond is not None:

        def at_http(body):
            request = adapter.requests[-1]
            device_id = int(request["url"].split("/devices/", 1)[1].split("/", 1)[0])
            return respond(device_id, body["routes"])

        adapter._respond = at_http
    elif response is not _DEFAULT_RESPONSE:
        adapter._respond = lambda _body: response
    adapter.fail_with = error
    config, session = adapter.patches()
    with config, session:
        yield adapter


@contextlib.contextmanager
def _quiet_fixture():
    """Build a fixture without its own commit callbacks reaching the adapter."""
    with without_commit_drain():
        yield


class TestStaticRouteFleetResync(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        mfg = Manufacturer.objects.create(name="FleetMfg", slug="fleetmfg")
        self.dt = DeviceType.objects.create(manufacturer=mfg, model="FleetDev", slug="fleetdev")
        self.role = DeviceRole.objects.create(name="FleetRole", slug="fleetrole")
        self.site = Site.objects.create(name="FleetSite", slug="fleetsite")

    def _managed_device(self, tag: str, adapter_device_id: int):
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

        with _quiet_fixture():
            device = Device.objects.create(name=f"fleet-{tag}", device_type=self.dt, role=self.role, site=self.site)
            inst, _ = NSOInstance.objects.get_or_create(
                name="fleet-inst", defaults={"adapter_instance_id": "fleet-inst"}
            )
            mgmt = NSODeviceManagement.objects.create(
                device=device,
                nso_instance=inst,
                nso_device_name=f"nso-fleet-{tag}",
                adapter_device_id=adapter_device_id,
            )
            mark_link_served(mgmt, adapter_device_id=adapter_device_id, source_epoch=None)
        return device, mgmt

    def _own_route(self, mgmt, prefix: str, next_hop: str, status: str = "accepted"):
        """A pre-P2 owned overlay: owned, pushed, and still on the generation sentinel."""
        from django.utils import timezone
        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.models import NSOStaticRouteState
        from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_save, renderer_writes

        from ._static_route_case import _assign_without_push

        with _quiet_fixture(), transaction.atomic():
            sr = StaticRoute.objects.create(prefix=prefix, next_hop=next_hop, metric=1)
            _assign_without_push(sr, mgmt.device)
            state = NSOStaticRouteState(
                management=mgmt,
                static_route=sr,
                status=status,
                apply_attempt_id=_apply_attempt(mgmt) if status == "deploying" else None,
                nso_prefix=prefix,
                nso_next_hop=next_hop,
                accepted_at=timezone.now(),
            )
            plan = RendererMutationPlan.build(
                grant=OwnershipGrant("create"),
                saves=(
                    planned_save(
                        state,
                        force_insert=True,
                        natural_key=("management", "static_route"),
                    ),
                ),
            )
            with renderer_writes(plan) as writer:
                writer.save(state, force_insert=True)
            return state

    def test_backfills_a_device_with_no_detected_drift(self):
        """P1.5 — ``resync_intent``'s default ``keys`` re-syncs only scopes that already LOOK
        drifted, and a device whose counts agree looks clean while every stored row still has a
        NULL ``route_id``. The driver must not be gated on drift detection."""
        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet

        _, mgmt = self._managed_device("nodrift", 8001)
        state = self._own_route(mgmt, "10.60.0.0/16", "10.0.0.60")

        with patch("netbox_nso_plugin.intent_drift.compute_intent_drift", return_value=[]) as drift:
            with _route_http(response={"device_id": 8001, "count": 1, "routes": []}) as put:
                results = resync_static_route_intent_fleet()

        drift.assert_not_called()
        assert len(put.requests) == 1
        assert put.requests[0]["body"]["routes"][0]["route_id"] == state.static_route.pk
        assert [r["ok"] for r in results] == [True]

    def test_pushes_store_only_and_carries_every_route_id(self):
        """P1.7/P1.8 — store-only, so the adapter repairs its mirror without writing a tombstone
        or enqueuing a job; a clear detected during the resync parks the row instead of being
        authorized."""
        from netbox_nso_plugin import adapter_client
        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet

        _, mgmt = self._managed_device("storeonly", 8002)
        first = self._own_route(mgmt, "10.61.0.0/16", "10.0.0.61")
        second = self._own_route(mgmt, "10.61.1.0/24", "10.0.0.62")
        seen = {}

        def _record(adapter_device_id, routes):
            seen["store_only"] = adapter_client._store_only_push.get()
            seen["delete_origin"] = adapter_client._delete_origin_push.get()
            seen["routes"] = routes
            return {"device_id": adapter_device_id, "count": len(routes), "routes": []}

        with _route_http(respond=_record):
            resync_static_route_intent_fleet()

        assert seen["store_only"] is True
        assert seen["delete_origin"] is False
        assert {r["route_id"] for r in seen["routes"]} == {
            first.static_route.pk,
            second.static_route.pk,
        }

    def test_a_rejected_device_is_reported_failed(self):
        """P1.6 — the claim records the rejection and answers ``None``; with ``force=True`` that
        ``None`` is unambiguously a failure, and reporting it done would leave the operator
        believing a device is backfilled when its fence is still shut."""
        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet

        _, good = self._managed_device("good", 8003)
        _, bad = self._managed_device("bad", 8004)
        self._own_route(good, "10.62.0.0/16", "10.0.0.63")
        self._own_route(bad, "10.63.0.0/16", "10.0.0.64")

        def _reject_one(adapter_device_id, routes):
            if adapter_device_id == 8004:
                return 422, {"error": {"code": "duplicate_triple", "message": "duplicate route triple"}}
            return {"device_id": adapter_device_id, "count": len(routes), "routes": []}

        with _route_http(respond=_reject_one):
            results = resync_static_route_intent_fleet()

        by_device = {r["device_id"]: r for r in results}
        assert by_device[good.device_id]["ok"] is True
        assert by_device[good.device_id]["count"] == 1
        assert by_device[bad.device_id]["ok"] is False
        assert by_device[bad.device_id]["count"] is None

    def test_command_exits_non_zero_when_a_device_is_rejected(self):
        """P1.6 — a partial fleet pass is a failure the operator has to see."""
        _, good = self._managed_device("cmdgood", 8005)
        _, bad = self._managed_device("cmdbad", 8006)
        self._own_route(good, "10.64.0.0/16", "10.0.0.65")
        self._own_route(bad, "10.65.0.0/16", "10.0.0.66")

        def _reject_one(adapter_device_id, routes):
            if adapter_device_id == 8006:
                return None  # a response the client could not read as a stored count
            return {"device_id": adapter_device_id, "count": len(routes), "routes": []}

        out = StringIO()
        with _route_http(respond=_reject_one):
            with self.assertRaises(CommandError) as raised:
                call_command(COMMAND, stdout=out, stderr=StringIO())

        assert "fleet-cmdbad" in str(raised.exception)
        assert "fleet-cmdbad" in out.getvalue()
        assert "fleet-cmdgood" in out.getvalue()  # the device that did land is still reported stored

    def test_command_reports_success_for_a_clean_fleet(self):
        _, mgmt = self._managed_device("cmdok", 8007)
        self._own_route(mgmt, "10.66.0.0/16", "10.0.0.67")

        out = StringIO()
        with _route_http(
            respond=lambda adapter_device_id, routes: {
                "device_id": adapter_device_id,
                "count": len(routes),
                "routes": [],
            }
        ):
            call_command(COMMAND, stdout=out, stderr=StringIO())

        output = out.getvalue()
        assert "fleet-cmdok" in output
        assert "1 route(s) stored" in output
        assert "Re-synced 1 device(s)" in output

    def test_a_response_hook_failure_does_not_abort_the_rest_of_the_pass(self):
        """An acknowledged send stays successful when its response hook rejects malformed data."""
        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet

        _, first = self._managed_device("raiser", 8008)
        _, second = self._managed_device("after", 8009)
        self._own_route(first, "10.67.0.0/16", "10.0.0.68")
        self._own_route(second, "10.68.0.0/16", "10.0.0.69")

        def _malformed_echo(adapter_device_id, routes):
            if adapter_device_id == 8008:
                return {"device_id": adapter_device_id, "count": len(routes), "routes": 1}  # not a list
            return {"device_id": adapter_device_id, "count": len(routes), "routes": []}

        with (
            _route_http(respond=_malformed_echo),
            self.assertLogs("netbox_nso_plugin.signals", level="ERROR"),
        ):
            results = resync_static_route_intent_fleet()

        by_device = {r["device_id"]: r for r in results}
        assert by_device[first.device_id]["ok"] is True
        assert by_device[first.device_id]["count"] == 1
        assert by_device[second.device_id]["ok"] is True  # the pass carried on

    def test_a_failing_restore_does_not_abort_the_rest_of_the_pass(self):
        """The rollback runs in the handler that keeps one device's failure local.

        A database error inside it escaped the per-device try, because a raise from an
        except block is not caught by the handlers beside it. The very failure the handler
        exists to contain then took every later device with it: unattempted and unreported,
        since the results list never reaches the caller.
        """
        from django.db import connection

        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet

        _, first = self._managed_device("restoreraiser", 8031)
        _, second = self._managed_device("restoreafter", 8032)
        self._own_route(first, "10.73.0.0/16", "10.0.0.74")
        self._own_route(second, "10.74.0.0/16", "10.0.0.75")

        # Armed by the first device's unacknowledged push, so the fault lands on the
        # rollback and not on the arming before it.
        pending = {"fail": False}

        def _unacknowledged(adapter_device_id, routes):
            # No count: the push is not acknowledged, so the handler rolls the arming back.
            pending["fail"] = adapter_device_id == 8031
            return {"device_id": adapter_device_id, "count": None, "routes": []}

        def die_on_the_restore(execute, sql, params, many, context):
            """Fail the rollback's compare-and-set, which is the write that restores the sentinel."""
            statement = sql.lower()
            if pending["fail"] and statement.lstrip().startswith("update") and "intent_generation" in statement:
                pending["fail"] = False
                raise RuntimeError("the restore could not reach the database")
            return execute(sql, params, many, context)

        with (
            _route_http(respond=_unacknowledged),
            connection.execute_wrapper(die_on_the_restore),
            self.assertLogs("netbox_nso_plugin.intent_drift", level="ERROR"),
        ):
            results = resync_static_route_intent_fleet()

        by_device = {r["device_id"]: r for r in results}
        assert by_device[first.device_id]["ok"] is False
        assert by_device[first.device_id]["armed_rolled_back"] == 0
        assert by_device[second.device_id]["ok"] is False, "the second unacknowledged push was reported successful"

    def test_only_a_real_route_count_acknowledges_a_push(self):
        """The count IS the acknowledgement, so an answer that carries no honest one must arm
        nothing: a device reported stored holds a generation the adapter has never seen. ``True``
        is an ``int`` in Python and no push stores a negative number of rows. An honest zero still
        acknowledges — a device with nothing to push really does store zero routes."""
        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet

        _, boolean = self._managed_device("boolcount", 8021)
        _, text = self._managed_device("textcount", 8022)
        _, negative = self._managed_device("negcount", 8023)
        _, no_routes = self._managed_device("zerocount", 8024)  # owns no route, so zero is the truth
        for mgmt, prefix in ((boolean, "10.70.0.0/16"), (text, "10.71.0.0/16"), (negative, "10.72.0.0/16")):
            self._own_route(mgmt, prefix, "10.0.0.71")

        answers = {8021: True, 8022: "1", 8023: -1, 8024: 0}

        def _answer(adapter_device_id, routes):
            return {"device_id": adapter_device_id, "count": answers[adapter_device_id], "routes": []}

        with _route_http(respond=_answer):
            results = resync_static_route_intent_fleet()

        by_device = {r["device_id"]: r for r in results}
        for mgmt in (boolean, text, negative):
            assert by_device[mgmt.device_id]["ok"] is False, by_device[mgmt.device_id]
            assert by_device[mgmt.device_id]["count"] is None
            assert by_device[mgmt.device_id]["armed"] == 0, "a refused push kept its arming"
        assert by_device[no_routes.device_id]["ok"] is True
        assert by_device[no_routes.device_id]["count"] == 0

    def test_command_fails_when_a_requested_device_id_matched_nothing(self):
        """``--device`` filters the queryset, so a mistyped id simply yields no result row —
        and an unrepaired fleet must never print a clean ``Re-synced 0 device(s)``."""
        device, mgmt = self._managed_device("cmdsel", 8010)
        self._own_route(mgmt, "10.69.0.0/16", "10.0.0.70")

        out = StringIO()
        with _route_http(
            respond=lambda adapter_device_id, routes: {
                "device_id": adapter_device_id,
                "count": len(routes),
                "routes": [],
            }
        ):
            with self.assertRaises(CommandError) as raised:
                call_command(COMMAND, "--device", str(device.pk), "--device", "424242", stdout=out, stderr=StringIO())

        assert "424242" in str(raised.exception)
        assert "fleet-cmdsel" in out.getvalue()  # the id that did match was still re-synced

    def test_the_pass_backfills_generations_not_only_route_ids(self):
        """S6.1 (#1502) — a pre-P2 owned row keeps ``intent_generation = 0`` through the pass.

        Zero is the unallocated sentinel: it goes on the wire as null, the adapter adopts
        nothing, and every result the row ever produces is non-settling. A pass that fills
        ``route_id`` and reports success leaves exactly that state behind, fleet-wide.
        """
        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet
        from netbox_nso_plugin.intent_generation import UNALLOCATED

        _, first = self._managed_device("genone", 8101)
        _, second = self._managed_device("gentwo", 8102)
        _, rejected = self._managed_device("genbad", 8103)
        rows = [
            self._own_route(first, "10.70.0.0/16", "10.0.0.71"),
            self._own_route(second, "10.71.0.0/16", "10.0.0.72"),
            self._own_route(rejected, "10.72.0.0/16", "10.0.0.73"),
        ]
        assert {row.intent_generation for row in rows} == {UNALLOCATED}
        sent: dict[int, list] = {}

        def _ack_but_one(adapter_device_id, routes):
            sent[adapter_device_id] = routes
            if adapter_device_id == 8103:
                return None  # the adapter refused this device's intent
            return {"device_id": adapter_device_id, "count": len(routes), "routes": []}

        with _route_http(respond=_ack_but_one):
            results = resync_static_route_intent_fleet()

        by_device = {r["device_id"]: r for r in results}
        for mgmt, row in ((first, rows[0]), (second, rows[1])):
            row.refresh_from_db()
            assert by_device[mgmt.device_id]["armed"] == 1
            assert row.intent_generation > UNALLOCATED, "the row is still on the sentinel: no result can settle it"
            assert row.generation_started_at is not None, "an armed row with no clock cannot be timed out either"
            assert sent[mgmt.adapter_device_id][0]["generation"] == row.intent_generation, (
                "the generation was armed in NetBox but never put on the wire"
            )
        rows[2].refresh_from_db()
        assert by_device[rejected.device_id]["ok"] is False
        assert by_device[rejected.device_id]["armed"] == 0
        # armed == 0 is the rolled-back arming, not "nothing needed arming"; only the second
        # key tells the two apart, and a partial pass has to be visible without a re-run.
        assert by_device[rejected.device_id]["armed_rolled_back"] == 1
        assert by_device[first.device_id]["armed_rolled_back"] == 0
        assert rows[2].intent_generation == UNALLOCATED, (
            "the arming outlived the push the adapter refused: nothing is holding that generation, "
            "and no later pass would find a sentinel row to retry"
        )

        # The operator has to see the partial pass, and a re-run must arm nothing twice.
        out = StringIO()
        with _route_http(respond=_ack_but_one):
            with self.assertRaises(CommandError) as raised:
                call_command(COMMAND, stdout=out, stderr=StringIO())
        assert "fleet-genbad" in str(raised.exception)
        assert "0 generation(s) armed" in out.getvalue()
        assert "1 generation(s) rolled back" in out.getvalue()

        with _route_http(
            respond=lambda adapter_device_id, routes: {
                "device_id": adapter_device_id,
                "count": len(routes),
                "routes": [],
            }
        ):
            second_pass = {r["device_id"]: r for r in resync_static_route_intent_fleet()}

        assert second_pass[first.device_id]["armed"] == 0, "an armed row was re-armed, so its expectation went stale"
        assert second_pass[second.device_id]["armed"] == 0
        assert second_pass[rejected.device_id]["armed"] == 1, "the rejected device was never retried"

    def test_a_route_the_push_cannot_carry_is_never_armed(self):
        """Arm only carried routes and restore them when retraction blocks a store-only push."""
        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.intent_drift import (
            _backfill_static_route_generations,
            _restore_static_route_generations,
            resync_static_route_intent_fleet,
        )
        from netbox_nso_plugin.intent_generation import UNALLOCATED
        from netbox_nso_plugin.models import NSOStaticRouteState

        from ._static_route_case import _assign_without_push

        _, mgmt = self._managed_device("ifacenh", 8105)
        carried = self._own_route(mgmt, "10.77.0.0/16", "10.0.0.78")
        with _quiet_fixture(), transaction.atomic():
            iface_route = StaticRoute.objects.create(
                prefix="10.78.0.0/16", next_hop="198.18.0.78", interface_next_hop="Ethernet1/1", metric=1
            )
            _assign_without_push(iface_route, mgmt.device)
            skipped = acquire_overlay(
                NSOStaticRouteState,
                management=mgmt,
                static_route=iface_route,
                status="accepted",
                nso_prefix="10.78.0.0/16",
            )
        StaticRoute.objects.filter(pk=iface_route.pk).update(next_hop=None)
        with transaction.atomic():
            armed = _backfill_static_route_generations(mgmt)
            self.assertEqual([row["pk"] for row in armed], [carried.pk])
            carried.refresh_from_db()
            skipped.refresh_from_db()
            self.assertGreater(carried.intent_generation, UNALLOCATED)
            self.assertEqual(skipped.intent_generation, UNALLOCATED)
            self.assertEqual(_restore_static_route_generations(armed), 1)

        with _route_http() as put:
            results = resync_static_route_intent_fleet()
        assert put.requests == []

        carried.refresh_from_db()
        skipped.refresh_from_db()
        assert carried.intent_generation == UNALLOCATED
        assert carried.generation_started_at is None
        assert skipped.intent_generation == UNALLOCATED, (
            "a row the push never carries was armed: the adapter has never seen that generation, "
            "so no result can name it and no later pass would re-arm it"
        )
        assert skipped.generation_started_at is None
        assert results[0]["ok"] is False
        assert results[0]["armed"] == 0
        assert results[0]["armed_rolled_back"] == 1

    def test_a_route_that_becomes_unpushable_before_arming_stays_unallocated(self):
        """Retry eligibility when an exact arming plan becomes stale."""
        import copy

        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.intent_drift import _backfill_static_route_generations
        from netbox_nso_plugin.intent_generation import UNALLOCATED
        from netbox_nso_plugin.models import NSOIntentRevision
        from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_save, renderer_writes

        _, mgmt = self._managed_device("arming-race", 8106)
        row = self._own_route(mgmt, "198.18.32.0/24", "198.18.32.1")
        revision, _created = NSOIntentRevision.objects.get_or_create(device=mgmt.device, scope="static_route")
        initial_revision = revision.revision
        revision_before_arming: list[int] = []
        real_renderer_writes = renderer_writes
        raced = False

        @contextlib.contextmanager
        def make_route_unpushable(plan):
            nonlocal raced
            if not raced:
                raced = True
                route = StaticRoute.objects.get(pk=row.static_route_id)
                candidate = copy.copy(route)
                candidate.next_hop = None
                candidate.interface_next_hop = "Ethernet1/1"
                fields = ("next_hop", "interface_next_hop")
                route_plan = RendererMutationPlan.build(
                    grant=OwnershipGrant("create"), saves=(planned_save(candidate, update_fields=fields),)
                )
                with without_commit_drain(), real_renderer_writes(route_plan) as writer:
                    writer.save(candidate, update_fields=fields)
                revision.refresh_from_db()
                revision_before_arming.append(revision.revision)
            with real_renderer_writes(plan) as writer:
                yield writer

        with patch("netbox_nso_plugin.renderer_writer.renderer_writes", new=make_route_unpushable):
            armed = _backfill_static_route_generations(mgmt)

        row.refresh_from_db()
        self.assertEqual(armed, [])
        self.assertEqual(row.intent_generation, UNALLOCATED)
        self.assertIsNone(row.generation_started_at)
        self.assertEqual(len(revision_before_arming), 1)
        self.assertGreater(revision_before_arming[0], initial_revision)
        revision.refresh_from_db()
        self.assertEqual(revision.revision, revision_before_arming[0])

    def test_a_rejected_push_keeps_its_reason_on_the_device(self):
        """Codex S6 P2 — the rollback undoes the arming, and must not undo the diagnosis.

        The push persists the adapter's rejection on the management row, which is what the
        device tab shows and what the operator acts on. The arming is undone by an explicit
        inverse now, so the two are independent, and this is what keeps them so.
        """
        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet

        _, mgmt = self._managed_device("keepreason", 8106)
        row = self._own_route(mgmt, "10.79.0.0/16", "10.0.0.80")

        def _reject(adapter_device_id, routes):
            return 422, {
                "error": {
                    "code": "duplicate_triple",
                    "message": "duplicate route triple",
                    "detail": {"route_ids": [row.static_route_id]},
                }
            }

        with _route_http(respond=_reject):
            results = resync_static_route_intent_fleet()

        mgmt.refresh_from_db()
        row.refresh_from_db()
        assert results[0]["ok"] is False
        assert row.intent_generation == 0, "the arming outlived the push the adapter refused"
        recorded = (mgmt.intent_push_errors or {}).get("static_route") or {}
        assert recorded.get("code") == "duplicate_triple", (
            "the rollback discarded the adapter's rejection: the device tab can only say "
            f"'not acknowledged' — {mgmt.intent_push_errors!r}"
        )
        assert (mgmt.intent_push_attempts or {}).get("static_route") == 1, "the attempt mark was rewound"

    def test_a_stale_unacknowledged_claim_does_not_answer_the_resync(self):
        """Codex O1 F2 (§4.2) — the forced call forms its own claim, with its own body.

        A takeover replays the operation the adapter never answered, at ITS body and ITS
        mode. Answering the resync with that replay reports a device backfilled while the
        generations this pass armed were never on the wire and no result can settle them.
        """
        from django.utils import timezone

        from netbox_nso_plugin import adapter_client, drain
        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet
        from netbox_nso_plugin.intent_generation import UNALLOCATED
        from netbox_nso_plugin.models import NSOIntentOutboxState

        _, mgmt = self._managed_device("staleclaim", 8108)
        row = self._own_route(mgmt, "10.81.0.0/16", "10.0.0.82")
        with _route_http(error=requests.exceptions.ConnectionError("down")):
            assert drain.drain_key(mgmt.device_id, "static_route") == drain.FAILED
        NSOIntentOutboxState.objects.filter(device_id=mgmt.device_id, scope="static_route").update(
            claimed_at=timezone.now() - 2 * drain.LEASE
        )
        sent: list[dict] = []

        def _record(adapter_device_id, routes):
            sent.append({"routes": routes, "store_only": adapter_client._store_only_push.get()})
            return {"device_id": adapter_device_id, "count": len(routes), "routes": []}

        with _route_http(respond=_record):
            results = resync_static_route_intent_fleet()

        row.refresh_from_db()
        assert results[0]["ok"] is True
        assert row.intent_generation > UNALLOCATED
        assert sent[-1]["store_only"] is True, "the resync repairs the mirror, so it may never enqueue a job"
        assert sent[-1]["routes"][0]["generation"] == row.intent_generation, (
            "the resync was answered by the replay of the stale claim, so the armed generation never went out"
        )

    def test_a_concurrent_edit_during_the_push_survives_the_restore(self):
        """Codex O1 F4 — the restore is a compare-and-set on the generation this pass armed.

        An operator re-accepting the row while the resync push is on the wire gives it a new
        generation. An unconditional restore puts the sentinel back over that edit, so intent
        the operator has just stated reads as never-armed and no result can ever settle it.
        """
        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet
        from netbox_nso_plugin.intent_generation import UNALLOCATED
        from netbox_nso_plugin.models import NSOStaticRouteState

        _, mgmt = self._managed_device("concurrent", 8107)
        row = self._own_route(mgmt, "10.80.0.0/16", "10.0.0.81")
        edited: dict = {}

        def _edit_then_refuse(adapter_device_id, routes):
            """Re-accept the row on the sender's own connection, then answer unacknowledged."""
            from netbox_nso_plugin.intent_state import footprint_for_instance, intent_transaction
            from netbox_nso_plugin.signals import (
                _STATIC_ROUTE_ARMED_FIELDS,
                _arm_static_route_generation,
                suppress_intent_push,
            )

            live = NSOStaticRouteState.objects.get(pk=row.pk)
            with suppress_intent_push(), intent_transaction(footprint_for_instance(live)):
                _arm_static_route_generation(live)
                live.save(update_fields=list(_STATIC_ROUTE_ARMED_FIELDS))
            edited["generation"] = live.intent_generation

        with _route_http(respond=_edit_then_refuse):
            results = resync_static_route_intent_fleet()

        row.refresh_from_db()
        assert results[0]["ok"] is False
        assert edited["generation"] > UNALLOCATED
        assert row.intent_generation == edited["generation"], "the restore clobbered a concurrent operator edit"
        assert results[0]["armed_rolled_back"] == 0, "a row that moved is left alone, and reported as left alone"

    def test_a_concurrent_status_change_during_the_push_survives_the_restore(self):
        """A status writer at the armed generation wins over an unacknowledged rollback."""
        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet
        from netbox_nso_plugin.intent_generation import UNALLOCATED
        from netbox_nso_plugin.models import NSOStaticRouteState

        _, mgmt = self._managed_device("concurrent-status", 8109)
        deploying = self._own_route(mgmt, "10.82.0.0/16", "10.0.0.83")
        in_sync = self._own_route(mgmt, "10.83.0.0/16", "10.0.0.84")
        armed_generations: dict[int, int] = {}

        def _change_statuses_then_refuse(adapter_device_id, routes):
            from netbox_nso_plugin.intent_state import mirror_refresh
            from netbox_nso_plugin.signals import suppress_intent_push

            armed_generations.update(
                NSOStaticRouteState.objects.filter(pk__in=(deploying.pk, in_sync.pk)).values_list(
                    "pk", "intent_generation"
                )
            )
            for row, status in ((deploying, "deploying"), (in_sync, "in_sync")):
                current = NSOStaticRouteState.objects.get(pk=row.pk)
                fields = {"status"}
                if status == "deploying":
                    fields.add("apply_attempt_id")
                with transaction.atomic(), suppress_intent_push(), mirror_refresh(current, fields) as locked:
                    locked.status = status
                    if status == "deploying":
                        locked.apply_attempt_id = _apply_attempt(mgmt)
                    locked.save(update_fields=fields)

        with _route_http(respond=_change_statuses_then_refuse):
            results = resync_static_route_intent_fleet()

        for row, status in ((deploying, "deploying"), (in_sync, "in_sync")):
            row.refresh_from_db()
            assert row.status == status
            assert row.intent_generation == armed_generations[row.pk]
            assert row.intent_generation > UNALLOCATED
        assert results[0]["ok"] is False
        assert results[0]["armed_rolled_back"] == 0

    def test_a_concurrent_status_change_before_restore_does_not_advance_revision(self):
        """A restore skipped after acquisition leaves the intent revision unchanged."""
        from netbox_nso_plugin import intent_state
        from netbox_nso_plugin.intent_drift import (
            _backfill_static_route_generations,
            _restore_static_route_generations,
        )
        from netbox_nso_plugin.models import NSOIntentRevision, NSOStaticRouteState

        _, mgmt = self._managed_device("restore-race", 8111)
        row = self._own_route(mgmt, "198.18.33.0/24", "198.18.33.1")
        snapshots = _backfill_static_route_generations(mgmt)
        revision_keys = intent_state.footprint_for_instance(row).revision_keys
        self.assertEqual(revision_keys, ((mgmt.device_id, "static_route"),))
        revision_key = revision_keys[0]
        revision = NSOIntentRevision.objects.get(device_id=revision_key[0], scope=revision_key[1])
        before = revision.revision
        candidate_loaded = threading.Barrier(2, timeout=30)
        row_changed = threading.Barrier(2, timeout=30)
        errors: list[BaseException] = []
        candidate_query_seen = False

        def wait_after_candidate_query(execute, sql, params, many, context):
            nonlocal candidate_query_seen
            result = execute(sql, params, many, context)
            if not candidate_query_seen and NSOStaticRouteState._meta.db_table in sql:
                candidate_query_seen = True
                candidate_loaded.wait()
                row_changed.wait()
            return result

        def settle_row():
            try:
                candidate_loaded.wait()
                current = NSOStaticRouteState.objects.get(pk=row.pk)
                intent_state.update_mirror_fields(current, status="in_sync")
                row_changed.wait()
            except BaseException as exc:  # noqa: BLE001, the main thread reports worker failures
                errors.append(exc)
                row_changed.abort()
            finally:
                connection.close()

        worker = threading.Thread(target=settle_row)
        worker.start()
        with connection.execute_wrapper(wait_after_candidate_query):
            restored = _restore_static_route_generations(snapshots)
        worker.join(timeout=60)

        assert not worker.is_alive(), "concurrent status writer did not finish"
        assert errors == []
        assert candidate_query_seen
        assert restored == 0
        row.refresh_from_db()
        revision.refresh_from_db()
        assert row.status == "in_sync"
        assert row.intent_generation == snapshots[0]["armed_generation"]
        assert revision.revision == before, "a skipped restore committed an intent revision"

    def test_a_concurrent_promotion_before_restore_is_not_demoted_away(self):
        """Acquisition must not manufacture the match the restore is conditional on."""
        from netbox_nso_plugin import intent_state
        from netbox_nso_plugin.intent_drift import (
            _backfill_static_route_generations,
            _restore_static_route_generations,
        )
        from netbox_nso_plugin.models import NSOApplyAttempt, NSOIntentRevision, NSOStaticRouteState

        _, mgmt = self._managed_device("restore-promotion-race", 8113)
        row = self._own_route(mgmt, "198.18.36.0/24", "198.18.36.1")
        attempt = NSOApplyAttempt.objects.create(management=mgmt, adapter_device_id=mgmt.adapter_device_id)
        snapshots = _backfill_static_route_generations(mgmt)
        revision_keys = intent_state.footprint_for_instance(row).revision_keys
        self.assertEqual(revision_keys, ((mgmt.device_id, "static_route"),))
        revision_key = revision_keys[0]
        revision = NSOIntentRevision.objects.get(device_id=revision_key[0], scope=revision_key[1])
        before = revision.revision
        candidate_loaded = threading.Barrier(2, timeout=30)
        row_changed = threading.Barrier(2, timeout=30)
        errors: list[BaseException] = []
        candidate_query_seen = False

        def wait_after_candidate_query(execute, sql, params, many, context):
            nonlocal candidate_query_seen
            result = execute(sql, params, many, context)
            if not candidate_query_seen and NSOStaticRouteState._meta.db_table in sql:
                candidate_query_seen = True
                candidate_loaded.wait()
                row_changed.wait()
            return result

        def promote_row():
            try:
                candidate_loaded.wait()
                current = NSOStaticRouteState.objects.get(pk=row.pk)
                intent_state.update_mirror_fields(current, status="deploying", apply_attempt_id=attempt.pk)
                row_changed.wait()
            except BaseException as exc:  # noqa: BLE001, the main thread reports worker failures
                errors.append(exc)
                row_changed.abort()
            finally:
                connection.close()

        worker = threading.Thread(target=promote_row)
        worker.start()
        with connection.execute_wrapper(wait_after_candidate_query):
            restored = _restore_static_route_generations(snapshots)
        worker.join(timeout=60)

        assert not worker.is_alive(), "concurrent promotion did not finish"
        assert errors == []
        assert candidate_query_seen
        assert restored == 0, "the restore overwrote a concurrent promotion"
        row.refresh_from_db()
        revision.refresh_from_db()
        assert row.status == "deploying", "acquisition demoted the competing promotion"
        assert row.apply_attempt_id == attempt.pk, "acquisition cleared the competing attempt identity"
        assert row.intent_generation == snapshots[0]["armed_generation"]
        assert revision.revision == before, "a skipped restore committed an intent revision"

    def test_a_concurrent_delete_does_not_stop_later_snapshot_restores(self):
        """A deleted candidate is a no-op, so later snapshots still restore."""
        from netbox_nso_plugin.intent_drift import _backfill_static_route_generations, _safe_restore
        from netbox_nso_plugin.intent_generation import UNALLOCATED
        from netbox_nso_plugin.intent_state import footprint_for_instance, intent_transaction
        from netbox_nso_plugin.models import NSOStaticRouteState

        _, mgmt = self._managed_device("restore-delete-race", 8112)
        self._own_route(mgmt, "198.18.34.0/24", "198.18.34.1")
        self._own_route(mgmt, "198.18.35.0/24", "198.18.35.1")
        snapshots = _backfill_static_route_generations(mgmt)
        first_pk = snapshots[0]["pk"]
        second_pk = snapshots[1]["pk"]
        candidate_loaded = threading.Barrier(2, timeout=30)
        row_deleted = threading.Barrier(2, timeout=30)
        errors: list[BaseException] = []
        candidate_query_seen = False

        def wait_after_first_candidate_query(execute, sql, params, many, context):
            nonlocal candidate_query_seen
            result = execute(sql, params, many, context)
            if not candidate_query_seen and NSOStaticRouteState._meta.db_table in sql:
                candidate_query_seen = True
                candidate_loaded.wait()
                row_deleted.wait()
            return result

        def delete_first_row():
            try:
                candidate_loaded.wait()
                current = NSOStaticRouteState.objects.get(pk=first_pk)
                with without_commit_drain(), intent_transaction(footprint_for_instance(current)):
                    current.delete()
                row_deleted.wait()
            except BaseException as exc:  # noqa: BLE001, the main thread reports worker failures
                errors.append(exc)
                row_deleted.abort()
            finally:
                connection.close()

        worker = threading.Thread(target=delete_first_row)
        worker.start()
        with connection.execute_wrapper(wait_after_first_candidate_query):
            restored, unrestored = _safe_restore(snapshots, mgmt.device_id)
        worker.join(timeout=60)

        assert not worker.is_alive(), "concurrent row deletion did not finish"
        assert errors == []
        assert candidate_query_seen
        assert restored == 1
        assert [snapshot["pk"] for snapshot in unrestored] == [first_pk]
        assert not NSOStaticRouteState.objects.filter(pk=first_pk).exists()
        second = NSOStaticRouteState.objects.get(pk=second_pk)
        assert second.intent_generation == UNALLOCATED

    def test_partial_restore_reports_the_row_left_armed(self):
        """A compare-and-set miss stays in the failed result's armed subset."""
        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet
        from netbox_nso_plugin.intent_generation import UNALLOCATED
        from netbox_nso_plugin.models import NSOStaticRouteState

        _, mgmt = self._managed_device("partial-restore", 8110)
        restored = self._own_route(mgmt, "10.84.0.0/16", "10.0.0.85")
        moved = self._own_route(mgmt, "10.85.0.0/16", "10.0.0.86")
        armed_generation: dict[str, int] = {}

        def _move_one_then_refuse(adapter_device_id, routes):
            from netbox_nso_plugin.intent_state import mirror_refresh
            from netbox_nso_plugin.signals import suppress_intent_push

            armed_generation["moved"] = NSOStaticRouteState.objects.values_list("intent_generation", flat=True).get(
                pk=moved.pk
            )
            current = NSOStaticRouteState.objects.get(pk=moved.pk)
            with transaction.atomic(), suppress_intent_push(), mirror_refresh(current, {"status"}) as locked:
                locked.status = "in_sync"
                locked.save(update_fields=["status"])

        with _route_http(respond=_move_one_then_refuse):
            results = resync_static_route_intent_fleet()

        restored.refresh_from_db()
        moved.refresh_from_db()
        assert restored.intent_generation == UNALLOCATED
        assert moved.intent_generation == armed_generation["moved"]
        assert moved.status == "in_sync"
        assert results[0]["ok"] is False
        assert results[0]["armed"] == 1
        assert results[0]["armed_rolled_back"] == 1

    def test_a_stale_restore_plan_logs_the_row_left_armed(self):
        from netbox_nso_plugin.intent_drift import (
            _backfill_static_route_generations,
            _restore_static_route_generations,
        )
        from netbox_nso_plugin.renderer_writer import IntentPlanStaleError

        _, mgmt = self._managed_device("stale-restore-log", 8112)
        state = self._own_route(mgmt, "198.18.84.0/24", "198.18.0.84")
        before = _backfill_static_route_generations(mgmt)

        with (
            patch("netbox_nso_plugin.renderer_writer.renderer_writes", side_effect=IntentPlanStaleError),
            self.assertLogs("netbox_nso_plugin.intent_drift", level="WARNING") as logged,
        ):
            restored = _restore_static_route_generations(before)

        self.assertEqual(restored, 0)
        self.assertTrue(any(str(state.pk) in message and "stale" in message for message in logged.output))

    def test_an_unacknowledged_push_restores_the_demoted_deploying_identity(self):
        """The demotion clears ``apply_attempt_id``, so the rollback has to put it back.

        ``nso_static_deploy_attempt`` refuses ``deploying`` with a NULL attempt, and the raise
        breaks out of ``_safe_restore``, leaving the row armed on a generation the adapter
        never stored. The inverse disables re-pending while it restores the captured Apply identity.
        """
        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet
        from netbox_nso_plugin.intent_generation import UNALLOCATED
        from netbox_nso_plugin.intent_state import mirror_refresh
        from netbox_nso_plugin.models import NSOStaticRouteState
        from netbox_nso_plugin.signals import suppress_intent_push

        _, mgmt = self._managed_device("deploying-rollback", 8111)
        accepted = self._own_route(mgmt, "10.86.0.0/16", "10.0.0.87")
        deploying = self._own_route(mgmt, "10.87.0.0/16", "10.0.0.88")
        attempt_id = _apply_attempt(mgmt)
        current = NSOStaticRouteState.objects.get(pk=deploying.pk)
        fields = {"status", "apply_attempt_id"}
        with transaction.atomic(), suppress_intent_push(), mirror_refresh(current, fields) as locked:
            locked.status = "deploying"
            locked.apply_attempt_id = attempt_id
            locked.save(update_fields=fields)

        with _route_http(response=None):
            results = resync_static_route_intent_fleet()

        accepted.refresh_from_db()
        deploying.refresh_from_db()
        assert results[0]["ok"] is False
        assert results[0]["armed_rolled_back"] == 2
        assert (deploying.status, deploying.apply_attempt_id) == ("deploying", attempt_id)
        assert deploying.intent_generation == UNALLOCATED
        assert accepted.intent_generation == UNALLOCATED

    def test_an_unacknowledged_push_restores_each_deploying_identity(self):
        """A later inverse write must preserve a deploying identity restored earlier."""
        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet
        from netbox_nso_plugin.intent_generation import UNALLOCATED
        from netbox_nso_plugin.intent_state import mirror_refresh
        from netbox_nso_plugin.models import NSOStaticRouteState
        from netbox_nso_plugin.signals import suppress_intent_push

        _, mgmt = self._managed_device("two-deploying-rollback", 8113)
        first = self._own_route(mgmt, "198.18.86.0/24", "198.18.0.86")
        second = self._own_route(mgmt, "198.18.87.0/24", "198.18.0.87")
        first_attempt_id = _apply_attempt(mgmt)
        second_attempt_id = _apply_attempt(mgmt)
        fields = {"status", "apply_attempt_id"}
        for state, attempt_id in ((first, first_attempt_id), (second, second_attempt_id)):
            current = NSOStaticRouteState.objects.get(pk=state.pk)
            with transaction.atomic(), suppress_intent_push(), mirror_refresh(current, fields) as locked:
                locked.status = "deploying"
                locked.apply_attempt_id = attempt_id
                locked.save(update_fields=fields)

        first.refresh_from_db()
        second.refresh_from_db()
        assert (first.status, first.apply_attempt_id) == ("deploying", first_attempt_id)
        assert (second.status, second.apply_attempt_id) == ("deploying", second_attempt_id)

        with _route_http(response=None):
            results = resync_static_route_intent_fleet()

        first.refresh_from_db()
        second.refresh_from_db()
        assert results[0]["ok"] is False
        assert results[0]["armed_rolled_back"] == 2
        assert (first.status, first.apply_attempt_id) == ("deploying", first_attempt_id)
        assert first.intent_generation == UNALLOCATED
        assert (second.status, second.apply_attempt_id) == ("deploying", second_attempt_id)
        assert second.intent_generation == UNALLOCATED

    def test_backfill_demotes_deploying_and_leaves_other_statuses(self):
        """S6.2 — a row already ``deploying`` cannot wait on a generation it has just replaced.

        The deploying row is armed LAST. Every later content write on the scope re-pends a
        deploying row to accepted, so building it first made the demotion assertion pass
        without the pass under test ever running.
        """
        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet
        from netbox_nso_plugin.intent_generation import UNALLOCATED
        from netbox_nso_plugin.models import NSOStaticRouteState

        _, mgmt = self._managed_device("demote", 8104)
        in_sync = self._own_route(mgmt, "10.74.0.0/16", "10.0.0.75", status="in_sync")
        failed = self._own_route(mgmt, "10.75.0.0/16", "10.0.0.76", status="apply_failed")
        accepted = self._own_route(mgmt, "10.76.0.0/16", "10.0.0.77")
        deploying = self._own_route(mgmt, "10.73.0.0/16", "10.0.0.74", status="deploying")
        owned_since = deploying.accepted_at
        assert NSOStaticRouteState.objects.get(pk=deploying.pk).status == "deploying"
        from netbox_nso_plugin.durable_capture import _matches, _static_fences, _watermark, mapping_epoch
        from netbox_nso_plugin.lifecycle_fence import fence_for
        from netbox_nso_plugin.models import NSOApplyAttempt, NSOApplyOverlaySnapshot
        from netbox_nso_plugin.refusal_registry import OVERLAYS
        from netbox_nso_plugin.selection_manifest import current_content_digest

        with transaction.atomic():
            fences = {row.pk: fence_for(row) for row in (deploying, in_sync, failed, accepted)}
            revisions = {pk: fence.bookkeeping_revision for pk, fence in fences.items()}
            owner_revisions = {pk: fence.owner_revision for pk, fence in fences.items()}
            snapshot = NSOApplyOverlaySnapshot.objects.create(
                attempt=NSOApplyAttempt.objects.create(management=mgmt),
                mapping_epoch=mapping_epoch(mgmt),
                model_label=in_sync._meta.label_lower,
                overlay_pk=in_sync.pk,
                prior_status=in_sync.status,
                expected_status=in_sync.status,
                prior_last_apply_at=in_sync.last_apply_at,
                expected_last_apply_at=in_sync.last_apply_at,
                prior_last_apply_error=in_sync.last_apply_error,
                expected_last_apply_error=in_sync.last_apply_error,
                expected_apply_attempt_id=in_sync.apply_attempt_id,
                accepted_at=in_sync.accepted_at,
                content_digest=current_content_digest(in_sync),
                expected_fence_revision=revisions[in_sync.pk],
                expected_owner_revision=owner_revisions[in_sync.pk],
                observation_watermark=_watermark(mgmt, OVERLAYS[in_sync._meta.label_lower]),
                static_route_fences=_static_fences(in_sync),
            )
            self.assertTrue(_matches(snapshot, in_sync, mgmt, {}, "expected", check_revisions=False))

        with _route_http(
            respond=lambda adapter_device_id, routes: {
                "device_id": adapter_device_id,
                "count": len(routes),
                "routes": [],
            }
        ):
            resync_static_route_intent_fleet()

        for row in (deploying, in_sync, failed, accepted):
            row.refresh_from_db()
            assert row.intent_generation > UNALLOCATED
        assert deploying.status == "accepted", (
            "the row is left deploying under a generation no in-flight result can name — "
            "stranded until the backstop calls it failed"
        )
        assert deploying.accepted_at == owned_since, "the demotion re-dated first ownership"
        assert in_sync.status == "in_sync", "a settled row's badge flickered on a pass that changed no content"
        assert failed.status == "apply_failed"
        assert accepted.status == "accepted"
        with transaction.atomic():
            for row in (deploying, in_sync, failed, accepted):
                fence = fence_for(row)
                self.assertGreater(fence.bookkeeping_revision, revisions[row.pk])
                self.assertGreater(fence.owner_revision, owner_revisions[row.pk])
            self.assertNotEqual(current_content_digest(in_sync), snapshot.content_digest)
            self.assertFalse(_matches(snapshot, in_sync, mgmt, {}, "expected", check_revisions=False))

    def test_the_arming_write_records_the_demotion_in_its_rollback_snapshot(self):
        """S6.2 at its own site — the rollback reads ``armed_status`` to decide what to put back.

        The row ends ``accepted`` either way: the writer re-pends a deploying row on any
        content change, and the fleet pass also fronts a repair audit that demotes. Only the
        snapshot this pass returns tells the demotion apart from that, so it is what pins the
        branch.
        """
        from django.db.models.signals import pre_save

        from netbox_nso_plugin.intent_drift import _backfill_static_route_generations
        from netbox_nso_plugin.intent_generation import UNALLOCATED
        from netbox_nso_plugin.intent_state import mirror_refresh
        from netbox_nso_plugin.models import NSOStaticRouteState
        from netbox_nso_plugin.signals import suppress_intent_push

        _, mgmt = self._managed_device("armdemote", 8112)
        route = self._own_route(mgmt, "10.88.0.0/16", "10.0.0.89")
        attempt_id = _apply_attempt(mgmt)
        current = NSOStaticRouteState.objects.get(pk=route.pk)
        fields = {"status", "apply_attempt_id"}
        with transaction.atomic(), suppress_intent_push(), mirror_refresh(current, fields) as locked:
            locked.status = "deploying"
            locked.apply_attempt_id = attempt_id
            locked.save(update_fields=fields)

        arming_statuses = []

        def record_arming_status(sender, instance, update_fields=None, **kwargs):
            if instance.pk == route.pk and update_fields is not None and "intent_generation" in update_fields:
                arming_statuses.append((instance.status, instance.apply_attempt_id))

        pre_save.connect(record_arming_status, sender=NSOStaticRouteState, weak=False)
        try:
            before = _backfill_static_route_generations(mgmt)
        finally:
            pre_save.disconnect(record_arming_status, sender=NSOStaticRouteState)

        armed = NSOStaticRouteState.objects.get(pk=route.pk)
        assert arming_statuses == [("accepted", None)]
        assert (armed.status, armed.apply_attempt_id) == ("accepted", None)
        assert armed.intent_generation > UNALLOCATED
        assert [(row["status"], row["apply_attempt_id"], row["armed_status"]) for row in before] == [
            ("deploying", attempt_id, "accepted")
        ]

    def test_unlinked_devices_are_skipped(self):
        """A management row with no ``adapter_device_id`` has nothing to push to."""
        from netbox_nso_plugin.intent_drift import resync_static_route_intent_fleet
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

        with _quiet_fixture():
            device = Device.objects.create(name="fleet-unlinked", device_type=self.dt, role=self.role, site=self.site)
            inst, _ = NSOInstance.objects.get_or_create(
                name="fleet-inst", defaults={"adapter_instance_id": "fleet-inst"}
            )
            NSODeviceManagement.objects.create(
                device=device, nso_instance=inst, nso_device_name="nso-fleet-unlinked", adapter_device_id=None
            )

        with _route_http() as put:
            results = resync_static_route_intent_fleet()

        assert put.requests == []
        assert results == []
