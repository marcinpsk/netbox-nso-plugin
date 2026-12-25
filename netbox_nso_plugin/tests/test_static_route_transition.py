# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""#1396 R3 P2 — the static-route content-edit transition.

Every native content edit of an owned route — identity or not — demotes each owning
overlay to ``accepted``, refreshes its ``nso_*`` mirror, allocates a fresh generation,
clears the error and advisory of the generation just superseded, and pushes. Pins P2.1
through P2.12 (P2.7's (b)/(c) provenance arms ship with Appendix O).
"""

from __future__ import annotations

import threading
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from netbox_nso_plugin import adapter_client as _adapter_client
from netbox_nso_plugin.ownership_grants import OwnershipGrant

from ._link_case import mark_link_served
from ._outbox_case import trust_scope
from ._static_route_case import PUT, _fixtures, _make_device, _own, _route
from ._static_route_case import _make_mgmt as _make_unlinked_mgmt
from .mixins import IntentPushDeliveryMixin, IntentPushResetMixin, _CascadeFlushMixin
from .strict_writer import assert_each_operation_consumed_once, strict_writer_harness

#: Captured at import, before any test can patch it — see ``_assert_put_patch_did_not_leak``.
_REAL_PUT = _adapter_client.put_static_route_intent


def _make_mgmt(device, tag: str, adapter_device_id: int):
    """Create a management row whose adapter link is served."""
    management = _make_unlinked_mgmt(device, tag, adapter_device_id)
    return mark_link_served(management, adapter_device_id=adapter_device_id, source_epoch=None)


class TestStaticRouteContentTransition(IntentPushDeliveryMixin, TestCase):
    """P2.1–P2.7(a), P2.10, P2.11 — the transition itself."""

    @classmethod
    def setUpTestData(cls):
        cls.device = _make_device("edit")
        cls.mgmt = _make_mgmt(cls.device, "edit", 8801)

    def test_a_foreign_identity_edit_does_not_mutate_the_overlay_or_push(self):
        with _fixtures():
            sr = _route("10.20.0.0/16", "10.0.0.1", devices=[self.device])
            state = _own(sr, self.mgmt, status="in_sync")
        before = state.intent_generation

        with patch(PUT) as put, self.captureOnCommitCallbacks(execute=True):
            sr.next_hop = "10.0.0.2"
            sr.save()

        state.refresh_from_db()
        self.assertEqual(state.status, "in_sync")
        self.assertEqual(state.nso_next_hop, "10.0.0.1")
        self.assertEqual(state.intent_generation, before)
        self.assertIsNotNone(state.generation_started_at)
        put.assert_not_called()

    def _trust_the_current_baseline(self):
        """Certify what the scope renders right now, as a settled push leaves it."""
        return trust_scope(self.device, self.mgmt, "static_route")

    def test_a_foreign_edit_demotes_a_deploying_row_during_audit(self):
        """An audit prevents an old result from settling foreign-edited intent."""
        from netbox_nso_plugin.renderer_audit import audit_renderer_scopes

        with _fixtures():
            sr = _route("10.21.0.0/16", "10.0.0.1", devices=[self.device])
            state = _own(sr, self.mgmt, status="deploying")
        accepted_at = state.accepted_at
        self._trust_the_current_baseline()

        with patch(PUT), self.captureOnCommitCallbacks(execute=True):
            sr.next_hop = "10.0.0.2"
            sr.save()

        state.refresh_from_db()
        self.assertEqual(state.status, "deploying")

        audit_renderer_scopes(self.device.pk, ("static_route",), trigger="test", pre_capture=True)

        state.refresh_from_db()
        self.assertEqual(state.status, "accepted")
        self.assertEqual(state.accepted_at, accepted_at)

    def test_a_foreign_edit_does_not_refresh_the_route_mirror(self):
        from ipam.models import VRF

        vrf = VRF.objects.create(name="TR-CUST-A")
        with _fixtures():
            sr = _route("10.22.0.0/16", "10.0.0.1", vrf=vrf, devices=[self.device])
            state = _own(sr, self.mgmt, status="in_sync", mirror_vrf="")

        with patch(PUT), self.captureOnCommitCallbacks(execute=True):
            sr.next_hop = "10.0.0.2"
            sr.save()

        state.refresh_from_db()
        self.assertEqual(state.nso_vrf, "")
        self.assertEqual(state.nso_prefix, "10.22.0.0/16")
        self.assertEqual(state.nso_next_hop, "10.0.0.1")

    def test_a_foreign_assignment_does_not_create_an_overlay(self):
        from ipam.models import VRF

        from netbox_nso_plugin.models import NSOStaticRouteState

        vrf = VRF.objects.create(name="TR-CUST-B")
        with _fixtures():
            sr = _route("10.23.0.0/16", "10.0.0.3", vrf=vrf)

        with patch(PUT), self.captureOnCommitCallbacks(execute=True):
            sr.devices.add(self.device)

        self.assertFalse(NSOStaticRouteState.objects.filter(management=self.mgmt, static_route=sr).exists())

    def test_a_foreign_metric_edit_does_not_mutate_the_overlay_or_push(self):
        with _fixtures():
            sr = _route("10.24.0.0/16", "10.0.0.1", devices=[self.device])
            state = _own(sr, self.mgmt, status="in_sync")
        before = state.intent_generation

        with patch(PUT) as put, self.captureOnCommitCallbacks(execute=True):
            sr.metric = 7
            sr.save(update_fields=["metric"])

        state.refresh_from_db()
        self.assertEqual(state.status, "in_sync")
        self.assertEqual(state.intent_generation, before)
        put.assert_not_called()

    def test_suppression_does_not_turn_a_foreign_save_into_an_own_write(self):
        """Foreign writes stay neutral even when the caller uses push suppression.

        The refusal this case carries moved rather than went away. A suppressed content save
        used to raise ``changes rendered content`` at the write; under foreign-writer
        neutrality it commits silently, so the certified baseline is what refuses: the next
        pre-capture audit finds the render moved under it and repairs the scope instead of
        letting an Apply settle on a snapshot the device never got.
        """
        from netbox_nso_plugin.renderer_audit import audit_renderer_scopes
        from netbox_nso_plugin.signals import suppress_intent_push

        with _fixtures():
            sr = _route("10.25.0.0/16", "10.0.0.1", devices=[self.device])
            state = _own(sr, self.mgmt, status="in_sync")
        before = state.intent_generation
        revision = self._trust_the_current_baseline()
        certified = revision.revision

        with patch(PUT) as put, self.captureOnCommitCallbacks(execute=True):
            with suppress_intent_push():
                sr.next_hop = "10.0.0.9"
                sr.save()
        state.refresh_from_db()
        sr.refresh_from_db()
        self.assertEqual(str(sr.next_hop), "10.0.0.9")
        self.assertEqual(state.status, "in_sync")
        self.assertEqual(state.intent_generation, before)
        put.assert_not_called()

        sr.refresh_from_db()
        with patch(PUT) as put, self.captureOnCommitCallbacks(execute=True):
            sr.name = "renamed"  # never reaches the wire
            sr.save()
        state.refresh_from_db()
        self.assertEqual(state.status, "in_sync")
        self.assertEqual(state.intent_generation, before)
        put.assert_not_called()

        result = audit_renderer_scopes(self.device.pk, ("static_route",), trigger="test", pre_capture=True)

        self.assertEqual(result.repaired, ("static_route",))
        state.refresh_from_db()
        revision.refresh_from_db()
        self.assertEqual(state.status, "accepted")
        self.assertGreater(state.intent_generation, before)
        self.assertGreater(revision.revision, certified)
        self.assertEqual(revision.verified_revision, revision.revision)

    def test_a_field_the_save_did_not_persist_is_not_a_content_change(self):
        """``update_fields`` means the database never saw the other attributes. Reading them
        off the instance invents a change, mirrors a value the row does not hold, and bumps a
        generation — while the push builder re-queries the row and sends the old content."""
        with _fixtures():
            sr = _route("10.26.5.0/24", "10.0.0.1", devices=[self.device])
            state = _own(sr, self.mgmt, status="in_sync")
        before = state.intent_generation

        with patch(PUT) as put, self.captureOnCommitCallbacks(execute=True):
            sr.next_hop = "10.0.0.99"  # set in memory, never persisted
            sr.name = "label"
            sr.save(update_fields=["name"])

        state.refresh_from_db()
        self.assertEqual(state.status, "in_sync")
        self.assertEqual(state.intent_generation, before)
        self.assertEqual(state.nso_next_hop, "10.0.0.1")
        put.assert_not_called()

    def test_a_created_route_carries_no_stash(self):
        """A native creation needs no pre-save receiver or temporary content stash."""
        from netbox_routing.models import StaticRoute

        with _fixtures():
            edited = _route("10.26.0.0/16", "10.0.0.1", devices=[self.device])
            _own(edited, self.mgmt, status="in_sync")
            edited.next_hop = "10.0.0.2"
            edited.save()

        with patch(PUT) as put, self.captureOnCommitCallbacks(execute=True):
            fresh = StaticRoute.objects.create(prefix="10.27.0.0/16", next_hop="10.0.0.7", metric=1)

        self.assertFalse(hasattr(fresh, "_nso_static_route_content"))
        put.assert_not_called()

    def test_foreign_a_b_a_edits_do_not_transition_the_overlay(self):
        from netbox_nso_plugin.models import NSOStaticRouteState

        with _fixtures():
            sr = _route("10.28.0.0/16", "10.0.0.1", devices=[self.device])
            state = _own(sr, self.mgmt, status="in_sync")
        before = state.intent_generation

        with patch(PUT) as put, self.captureOnCommitCallbacks(execute=True):
            sr.next_hop = "10.0.0.2"
            sr.save()
            middle = NSOStaticRouteState.objects.get(pk=state.pk).intent_generation
            sr.next_hop = "10.0.0.1"
            sr.save()

        state.refresh_from_db()
        self.assertEqual(middle, before)
        self.assertEqual(state.intent_generation, before)
        self.assertEqual(state.nso_next_hop, "10.0.0.1")
        self.assertEqual(state.status, "in_sync")
        put.assert_not_called()

    def test_a_foreign_edit_preserves_the_overlay_error_and_advisory(self):
        with _fixtures():
            sr = _route("10.29.0.0/16", "10.0.0.1", devices=[self.device])
            state = _own(sr, self.mgmt, status="apply_failed")
            state.last_apply_error = "config-write-failed: no route to host"
            state.last_result_advisory = "unproven: the reader could not be compared"
            state.save(update_fields=["last_apply_error", "last_result_advisory"])

        with patch(PUT), self.captureOnCommitCallbacks(execute=True):
            sr.next_hop = "10.0.0.2"
            sr.save()

        state.refresh_from_db()
        self.assertEqual(state.status, "apply_failed")
        self.assertEqual(state.last_apply_error, "config-write-failed: no route to host")
        self.assertEqual(state.last_result_advisory, "unproven: the reader could not be compared")


class TestStaticRouteReAcceptBumps(IntentPushResetMixin, TestCase):
    """P2.10 — re-accept saves no native object, so it must bump explicitly."""

    @classmethod
    def setUpTestData(cls):
        cls.device = _make_device("acc")
        cls.mgmt = _make_mgmt(cls.device, "acc", 8802)

    def setUp(self):
        super().setUp()
        user = get_user_model().objects.create_superuser(username="tr-acc-admin", password="x", email="a@example.com")
        self.client.force_login(user)

    def test_single_re_accept_bumps_and_preserves_accepted_at(self):
        with _fixtures():
            sr = _route("10.30.0.0/16", "10.0.0.1", devices=[self.device])
            state = _own(sr, self.mgmt, status="apply_failed")
            state.last_apply_error = "config-write-failed"
            state.save(update_fields=["last_apply_error"])
        before, accepted_at = state.intent_generation, state.accepted_at

        with patch(PUT), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("plugins:netbox_nso_plugin:routing_accept_static_route", kwargs={"pk": state.pk})
            )

        self.assertEqual(response.status_code, 302)
        state.refresh_from_db()
        self.assertEqual(state.status, "accepted")
        self.assertGreater(state.intent_generation, before)
        self.assertEqual(state.accepted_at, accepted_at)
        self.assertEqual(state.last_apply_error, "")

    def test_bulk_accept_arms_every_row_it_takes_into_ownership(self):
        with _fixtures():
            sr = _route("10.31.0.0/16", "10.0.0.1", devices=[self.device])
            state = _own(sr, self.mgmt, status="in_sync")
            state.status = "changed"
            state.intent_generation = 0
            state.save(update_fields=["status", "intent_generation"])

        with patch(PUT), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse(
                    "plugins:netbox_nso_plugin:routing_bulk_accept_static_routes",
                    kwargs={"device_pk": self.device.pk},
                )
            )

        self.assertEqual(response.status_code, 302)
        state.refresh_from_db()
        self.assertEqual(state.status, "accepted")
        self.assertGreater(state.intent_generation, 0)
        self.assertIsNotNone(state.generation_started_at)

    def test_bulk_accept_stamps_the_first_accepted_at(self):
        with _fixtures():
            route = _route("198.18.31.0/24", "198.18.0.1", devices=[self.device])
            state = _own(route, self.mgmt, status="imported")
            state.accepted_at = None
            state.save(update_fields=["accepted_at"])

        with patch(PUT), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse(
                    "plugins:netbox_nso_plugin:routing_bulk_accept_static_routes",
                    kwargs={"device_pk": self.device.pk},
                )
            )

        self.assertEqual(response.status_code, 302)
        state.refresh_from_db()
        self.assertEqual(state.status, "in_sync")
        self.assertIsNotNone(state.accepted_at)


class TestStaticRouteBulkAcceptOutsideATransaction(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    """Bulk accept runs in a real request, which NetBox does not wrap in a transaction."""

    def setUp(self):
        super().setUp()
        self.device = _make_device("blk")
        self.mgmt = _make_mgmt(self.device, "blk", 8821)
        user = get_user_model().objects.create_superuser(username="tr-blk-admin", password="x", email="b@example.com")
        self.client.force_login(user)

    def _drifted(self, count):
        states = []
        with _fixtures(), transaction.atomic():
            for index in range(count):
                sr = _route(f"10.39.{index}.0/24", "10.0.0.1", devices=[self.device])
                state = _own(sr, self.mgmt, status="in_sync")
                state.status = "changed"
                state.save(update_fields=["status"])
                states.append(state)
        return states

    def _post(self):
        return self.client.post(
            reverse(
                "plugins:netbox_nso_plugin:routing_bulk_accept_static_routes",
                kwargs={"device_pk": self.device.pk},
            )
        )

    def test_arming_the_accepted_rows_does_not_multiply_the_adapter_calls(self):
        """Without ATOMIC_REQUESTS each overlay save pushes the FULL snapshot immediately, so
        arming N rows one by one turns one bulk accept into N+1 adapter PUTs, each carrying a
        half-armed snapshot."""
        states = self._drifted(3)

        with strict_writer_harness() as records, patch(PUT) as put:
            response = self._post()

        assert_each_operation_consumed_once(records)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(put.call_count, 1)
        for state in states:
            state.refresh_from_db()
            self.assertEqual(state.status, "accepted")
            self.assertGreater(state.intent_generation, 0)
        pushed = put.call_args.args[1]
        self.assertEqual(len(pushed), 3)
        self.assertTrue(all(route["generation"] for route in pushed))

    def test_the_bulk_accept_push_is_claimed_and_sequenced(self):
        """Codex O1 F5 — a bulk accept called the builder directly, so it sent with no claim.

        No sequence, no entry, no durable record: the swallowed failure of a push that
        published ownership left nothing for the tick to carry, which is the one thing the
        outbox exists to prevent.
        """
        from ._outbox_case import ReceiptAdapter, entries, state_of

        self._drifted(2)
        adapter = ReceiptAdapter()
        config, session = adapter.patches()
        with config, session:
            response = self._post()

        assert response.status_code == 302
        mine = [request for request in adapter.requests if "/devices/8821/" in request["url"]]
        assert len(mine) == 1, mine
        assert mine[0]["push_seq"] is not None, "the bulk accept reached the adapter outside the protocol"
        assert state_of(self.device, "static_route").last_success_identity != ""
        assert entries(self.device, "static_route") == []

    def test_no_observer_ever_sees_an_accepted_row_still_on_its_old_generation(self):
        """Committing the status ahead of the generation leaves a window in which a concurrent
        Apply force-pushes the freshly accepted row on the generation the *last* apply named,
        and moves it to deploying — after which the arming pass no longer matches it."""
        from netbox_nso_plugin.models import NSOStaticRouteState

        state = self._drifted(1)[0]
        stale_generation = state.intent_generation
        observed = []

        def _observe_committed_push(_adapter_device_id, _routes):
            alias = "static_route_observer"
            connections[alias] = connection.copy(alias=alias)
            observer = connections[alias]
            try:
                table = observer.ops.quote_name(NSOStaticRouteState._meta.db_table)
                with observer.cursor() as cursor:
                    cursor.execute(  # noqa: S608 - the quoted table name comes from model metadata
                        f"SELECT status, intent_generation FROM {table} WHERE id = %s",
                        [state.pk],
                    )
                    observed.append(cursor.fetchone())
            finally:
                observer.close()
                del connections[alias]
            return {}

        with patch(PUT, side_effect=_observe_committed_push):
            response = self._post()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0][0], "accepted")
        self.assertGreater(observed[0][1], stale_generation)
        state.refresh_from_db()
        self.assertEqual(state.status, "accepted")
        self.assertGreater(state.intent_generation, stale_generation)

    def test_a_row_a_reconcile_moved_on_is_not_clobbered_by_the_captured_pks(self):
        """Selecting by pk alone drops the status predicate the original UPDATE carried, so a
        row a background reconcile has already re-classified is overwritten with `accepted`."""
        import contextlib

        from netbox_nso_plugin import renderer_writer
        from netbox_nso_plugin.tests._outbox_case import mirror_update

        state = self._drifted(1)[0]
        original, injected = renderer_writer.renderer_writes, []

        @contextlib.contextmanager
        def _reclassify_then_lock(plan):
            if not injected:
                injected.append(True)
                mirror_update(state, status="imported")
            with original(plan) as writer:
                yield writer

        with patch(PUT), patch("netbox_nso_plugin.renderer_writer.renderer_writes", _reclassify_then_lock):
            response = self._post()

        self.assertEqual(response.status_code, 302)
        self.assertTrue(injected)
        state.refresh_from_db()
        self.assertNotEqual(state.status, "accepted")


class TestStaticRouteTransitionFanOut(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    """P2.8, P2.9, P2.12 — the arms that only exist across a real transaction boundary."""

    def setUp(self):
        super().setUp()
        self.d1 = _make_device("fan", 1)
        self.d2 = _make_device("fan", 2)
        self.mgmt1 = _make_mgmt(self.d1, "fan", 8811)
        self.mgmt2 = _make_mgmt(self.d2, "fan", 8812)
        user = get_user_model().objects.create_superuser(username="tr-fan-admin", password="x", email="f@example.com")
        self.client.force_login(user)

    def _assert_put_patch_did_not_leak(self):
        """``mock.patch`` is not thread-safe. Two overlapping patches of one target make the
        second record the first's ``MagicMock`` as the original, so the last ``__exit__``
        reinstalls that mock for the rest of the process and a later test silently calls it.
        """
        self.assertIs(_adapter_client.put_static_route_intent, _REAL_PUT)

    def test_an_inline_overlay_edit_fans_out_to_every_owning_device(self):
        """P2.8 — the inline edit saves the SHARED fork object under suppression and then only
        the selected overlay, so D2's content changes with no demotion, bump or push."""
        with _fixtures():
            sr = _route("10.32.0.0/16", "10.0.0.1", devices=[self.d1, self.d2])
            s1 = _own(sr, self.mgmt1, status="in_sync")
            s2 = _own(sr, self.mgmt2, status="in_sync")
        g1, g2 = s1.intent_generation, s2.intent_generation

        with patch(PUT) as put:
            response = self.client.post(
                reverse("plugins:netbox_nso_plugin:overlay_field_edit", kwargs={"key": "static_route", "pk": s1.pk}),
                {"metric": "9"},
            )

        self.assertEqual(response.status_code, 200)
        s1.refresh_from_db()
        s2.refresh_from_db()
        self.assertEqual(s1.status, "accepted")
        self.assertEqual(s2.status, "accepted")
        self.assertGreater(s1.intent_generation, g1)
        self.assertGreater(s2.intent_generation, g2)
        pushed = [call.args[0] for call in put.call_args_list]
        self.assertCountEqual(pushed, [8811, 8812])  # exactly one push per device

    def test_foreign_bulk_edits_do_not_mutate_overlays_or_push(self):
        from netbox_nso_plugin.models import NSOStaticRouteState

        routes = []
        with _fixtures():
            for index in range(3):
                sr = _route(f"10.33.{index}.0/24", "10.0.0.1", devices=[self.d1, self.d2])
                _own(sr, self.mgmt1, status="in_sync")
                _own(sr, self.mgmt2, status="in_sync")
                routes.append(sr)
        before = dict(
            NSOStaticRouteState.objects.filter(static_route__in=routes).values_list("pk", "intent_generation")
        )

        with patch(PUT) as put:
            with transaction.atomic():
                for sr in routes:
                    sr.metric = 11
                    sr.save(update_fields=["metric"])

        pushed = [call.args[0] for call in put.call_args_list]
        self.assertEqual(pushed, [])
        for state in NSOStaticRouteState.objects.filter(static_route__in=routes):
            self.assertEqual(state.status, "in_sync")
            self.assertEqual(state.intent_generation, before[state.pk])

    def test_concurrent_foreign_edits_do_not_allocate_generations(self):
        from netbox_nso_plugin.models import NSOStaticRouteState

        with _fixtures():
            sr = _route("10.34.0.0/16", "10.0.0.1", devices=[self.d1, self.d2])
            s1 = _own(sr, self.mgmt1, status="in_sync")
            s2 = _own(sr, self.mgmt2, status="in_sync")
        highest = max(s1.intent_generation, s2.intent_generation)
        seen: list[int] = []
        errors: list[BaseException] = []
        start = threading.Barrier(2, timeout=30)

        def _edit(metric):
            from netbox_routing.models import StaticRoute

            try:
                start.wait()
                with transaction.atomic():
                    row = StaticRoute.objects.get(pk=sr.pk)
                    row.metric = metric
                    row.save(update_fields=["metric"])
                    seen.extend(
                        NSOStaticRouteState.objects.filter(static_route=sr).values_list("intent_generation", flat=True)
                    )
            except BaseException as exc:  # noqa: BLE001 — reported, not swallowed
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=_edit, args=(m,)) for m in (21, 22)]
        # One patch, taken in the main thread: `mock.patch` is not thread-safe, so entering it
        # per worker leaves a MagicMock installed on the module for the rest of the process.
        with patch(PUT):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)

        self.assertEqual(errors, [])
        self.assertEqual(len(seen), 4)
        self.assertEqual(set(seen), {s1.intent_generation, s2.intent_generation})
        self.assertTrue(all(value <= highest for value in seen))
        self._assert_put_patch_did_not_leak()

    def test_a_foreign_reassignment_does_not_recreate_an_overlay(self):
        from netbox_nso_plugin.models import NSOStaticRouteState

        with _fixtures():
            sr = _route("10.35.0.0/16", "10.0.0.1", devices=[self.d1])
            state = _own(sr, self.mgmt1, status="in_sync")
        with patch(PUT):
            with transaction.atomic():
                sr.metric = 31
                sr.save(update_fields=["metric"])
        with patch(PUT):
            with transaction.atomic():
                NSOStaticRouteState.objects.filter(pk=state.pk).delete()
                sr.devices.remove(self.d1)
                sr.devices.add(self.d1)

        self.assertFalse(NSOStaticRouteState.objects.filter(management=self.mgmt1, static_route=sr).exists())

    def test_foreign_save_and_assignment_do_not_create_or_rearm_overlays(self):
        from netbox_nso_plugin.models import NSOStaticRouteState

        with _fixtures():
            sr = _route("10.36.0.0/16", "10.0.0.1", devices=[self.d1])
            s1 = _own(sr, self.mgmt1, status="in_sync")
        before = s1.intent_generation

        with patch(PUT):
            with transaction.atomic():
                sr.metric = 41
                sr.save(update_fields=["metric"])  # post_save: devices still == [d1]
                sr.devices.set([self.d1, self.d2])  # the form's second step

        s1.refresh_from_db()
        self.assertEqual(s1.status, "in_sync")
        self.assertEqual(s1.intent_generation, before)
        self.assertFalse(NSOStaticRouteState.objects.filter(management=self.mgmt2, static_route=sr).exists())

    def test_an_edit_that_restores_the_value_a_concurrent_edit_replaced_still_transitions(self):
        """The baseline must be read under the same lock as the write. Two edits that both
        load content A cannot both keep A as their baseline: the one that lands second writes
        A back over the first's B, sees "no delta", and pushes nothing — so the adapter is
        left holding B while NetBox reads A."""
        from netbox_routing.models import StaticRoute

        with _fixtures():
            sr = _route("10.38.0.0/16", "10.0.0.1", devices=[self.d1])
            state = _own(sr, self.mgmt1, status="in_sync")

        first_wrote = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def _write(next_hop, before=None, after=None):
            try:
                with transaction.atomic():
                    row = StaticRoute.objects.get(pk=sr.pk)
                    row.next_hop = next_hop
                    row.save(update_fields=["next_hop"])
                    # Release the main thread only now: the row lock pre_save took is held.
                    if before is not None:
                        before.set()
                    if after is not None:
                        after.wait(timeout=30)
            except BaseException as exc:  # noqa: BLE001 — reported, not swallowed
                errors.append(exc)
            finally:
                connection.close()

        # T1 writes B and holds its transaction open; T2 then writes A (the value T1 replaced).
        # One patch, taken in the main thread: `mock.patch` is not thread-safe, so entering it
        # per worker leaves a MagicMock installed on the module for the rest of the process.
        with patch(PUT):
            t1 = threading.Thread(target=_write, args=("10.0.0.2",), kwargs={"before": first_wrote, "after": release})
            t1.start()
            first_wrote.wait(timeout=30)
            t2 = threading.Thread(target=_write, args=("10.0.0.1",))
            t2.start()
            t2.join(timeout=5)  # blocks on T1's row lock until it commits
            release.set()
            t1.join(timeout=60)
            t2.join(timeout=60)

        self.assertEqual(errors, [])
        state.refresh_from_db()
        sr.refresh_from_db()
        self.assertEqual(str(sr.next_hop), "10.0.0.1")
        self.assertEqual(state.nso_next_hop, "10.0.0.1")
        self._assert_put_patch_did_not_leak()

    def test_exact_metric_writer_locks_each_owned_overlay_before_the_native_update(self):
        import copy

        from django.db.utils import OperationalError

        from netbox_nso_plugin.models import NSOStaticRouteState
        from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_save, renderer_writes

        with _fixtures():
            route = _route("10.37.0.0/16", "10.0.0.1", devices=[self.d1, self.d2])
            first = _own(route, self.mgmt1, status="in_sync")
            second = _own(route, self.mgmt2, status="in_sync")
        candidate = copy.copy(route)
        candidate.metric = 51
        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("create"), saves=(planned_save(candidate, update_fields=("metric",)),)
        )
        overlay_label = NSOStaticRouteState._meta.label_lower
        expected_pks = tuple(
            sorted(row.pk for row in plan.lock_footprint.overlay_rows if row.model_label == overlay_label)
        )
        self.assertEqual(set(expected_pks), {first.pk, second.pk})
        statements = []
        probe_results = []

        def observe_sql(execute, sql, params, many, context):
            statements.append((str(sql), tuple(params or ())))
            return execute(sql, params, many, context)

        def probe_overlay_locks():
            try:
                for pk in expected_pks:
                    try:
                        with transaction.atomic():
                            NSOStaticRouteState.objects.select_for_update(nowait=True).get(pk=pk)
                    except OperationalError as exc:
                        probe_results.append((pk, getattr(exc.__cause__, "sqlstate", None)))
                    else:
                        probe_results.append((pk, "unlocked"))
            finally:
                connections.close_all()

        # Keep L4's post-commit drain audit out of the SQL capture.
        with patch(PUT), transaction.atomic(), connection.execute_wrapper(observe_sql):
            with renderer_writes(plan) as writer:
                contender = threading.Thread(target=probe_overlay_locks)
                contender.start()
                contender.join(timeout=30)
                self.assertFalse(contender.is_alive(), "the overlay lock probe did not finish")
                self.assertEqual(probe_results, [(pk, "55P03") for pk in expected_pks])
                writer.save(candidate, update_fields=("metric",))

        overlay_table = NSOStaticRouteState._meta.db_table
        native_table = route._meta.db_table
        overlay_locks = [
            (index, pk)
            for index, (sql, params) in enumerate(statements)
            if f'FROM "{overlay_table}"' in sql and "FOR UPDATE" in sql
            for pk in params
        ]
        native_updates = [index for index, (sql, _params) in enumerate(statements) if f'UPDATE "{native_table}"' in sql]
        self.assertEqual(list(dict.fromkeys(pk for _index, pk in overlay_locks)), list(expected_pks))
        self.assertEqual(len(native_updates), 1)
        locked_before_update = {pk for index, pk in overlay_locks if index < native_updates[0]}
        self.assertEqual(locked_before_update, set(expected_pks))

    def test_a_foreign_fan_out_edit_takes_no_plugin_overlay_locks(self):
        """A foreign save does not lock plugin overlays in its transaction."""
        from django.test.utils import CaptureQueriesContext

        from netbox_nso_plugin.models import NSOStaticRouteState

        with _fixtures():
            sr = _route("10.37.0.0/16", "10.0.0.1", devices=[self.d1, self.d2])
            _own(sr, self.mgmt1, status="in_sync")
            _own(sr, self.mgmt2, status="in_sync")

        with patch(PUT), CaptureQueriesContext(connection) as queries:
            with transaction.atomic():
                sr.metric = 51
                sr.save(update_fields=["metric"])
                type(self.d1).objects.select_for_update().get(pk=self.d1.pk)

        overlay_table = NSOStaticRouteState._meta.db_table
        locking = [
            q["sql"]
            for q in queries.captured_queries
            if f'FROM "{overlay_table}"' in q["sql"] and "FOR UPDATE" in q["sql"]
        ]
        self.assertEqual(locking, [])
