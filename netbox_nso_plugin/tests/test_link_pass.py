# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930: the periodic link pass, page renders and the other demand writers."""

from __future__ import annotations

import datetime
import time
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase, TransactionTestCase

from netbox_nso_plugin import link_runner
from netbox_nso_plugin.jobs import RefreshDeviceSyncCacheJob
from netbox_nso_plugin.link_runner import LinkResult, run_link
from netbox_nso_plugin.models import NSODeviceManagement, NSOFamilyReadState

from ._link_adapter import LinkAdapter
from ._link_case import deadline, expire_backoff, make_device, make_instance, manage, mark_link_served
from .mixins import IntentPushResetMixin, _CascadeFlushMixin


def tick(seconds: float = 200, rotations=None):
    rotations = rotations or ({}, {}, {}, {})
    RefreshDeviceSyncCacheJob._run(time.monotonic() + seconds, *rotations)


class _PassCase(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.adapter = LinkAdapter().install(self)
        self.instance = make_instance()

    def rows(self, count, tag="pass"):
        return [
            manage(make_device(tag, index), instance=self.instance, name=f"{tag}-{index}") for index in range(count)
        ]


class TestOwedRows(_PassCase):
    def test_the_pass_links_owed_rows_least_recently_attempted_first_and_caps_them(self):
        rows = self.rows(link_runner.MAX_LINK_RUNS_PER_RUN + 2)
        tick()
        linked = [row for row in rows if NSODeviceManagement.objects.get(pk=row.pk).link_ready]
        self.assertEqual(len(linked), link_runner.MAX_LINK_RUNS_PER_RUN)
        tick()
        self.assertTrue(all(NSODeviceManagement.objects.get(pk=row.pk).link_ready for row in rows))

    def test_a_failed_rekey_is_resumed_by_the_periodic_job(self):
        """AC5 / D4: no operator action is needed after a failed rekey."""
        [row] = self.rows(1)
        run_link(row.pk, deadline=deadline())
        NSODeviceManagement.objects.filter(pk=row.pk).update(nso_device_name="pass-renamed")
        self.adapter.refuse_next.append(
            (409, {"error": {"code": "conflict", "message": "x", "detail": {"reason": "device_busy"}}})
        )
        run_link(row.pk, deadline=deadline())
        NSODeviceManagement.objects.filter(pk=row.pk).update(
            link_retry_at=datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC)
        )
        tick()
        row.refresh_from_db()
        self.assertFalse(row.source_rekey_pending)
        self.assertEqual(row.adapter_source_epoch, 2)
        self.assertTrue(row.link_ready)

    def test_the_pass_stays_inside_its_deadline(self):
        """AC9: a slow adapter cannot carry the pass past its share; later rows stay owed."""
        rows = self.rows(4)

        def slow(method, path, body):
            time.sleep(0.6)

        self.adapter.before_apply = slow
        started = time.monotonic()
        link_runner.drain_link_requests(None, deadline=time.monotonic() + 1, rotation={})
        self.assertLess(time.monotonic() - started, 4)
        owed = [row for row in rows if NSODeviceManagement.objects.get(pk=row.pk).link_owed]
        self.assertGreaterEqual(len(owed), 2)

    def test_a_proven_outage_skips_the_pass(self):
        [row] = self.rows(1)
        with patch("netbox_nso_plugin.sync_cache._snapshot", return_value=([], None, None)):
            tick()
        self.assertTrue(NSODeviceManagement.objects.get(pk=row.pk).link_owed)
        self.assertEqual(self.adapter.link_requests(), [])

    def test_provision_completion_inside_a_job_runs_no_nested_link(self):
        """Interleaving 16: the completion save makes the link owed; the job's own pass runs it."""
        [row] = self.rows(1)
        NSODeviceManagement.objects.filter(pk=row.pk).update(onboard_status="provisioning")
        from netbox_nso_plugin.management_lifecycle import save_management

        current = NSODeviceManagement.objects.get(pk=row.pk)
        current.onboard_status = ""
        save_management(current, update_fields=["onboard_status"])
        self.assertEqual(self.adapter.link_requests(), [])
        self.assertTrue(NSODeviceManagement.objects.get(pk=row.pk).link_owed)
        tick()
        self.assertTrue(NSODeviceManagement.objects.get(pk=row.pk).link_ready)


class TestDivergence(_PassCase):
    """The one decision table is the adapter's: the plugin only asks for a link on divergence."""

    def setUp(self):
        super().setUp()
        [self.row] = self.rows(1, "div")
        run_link(self.row.pk, deadline=deadline())

    def test_a_current_row_is_not_requested(self):
        tick()
        self.assertEqual(len(self.adapter.link_requests()), 1)

    def test_a_deleted_adapter_device_is_relinked_and_baselines_blanked(self):
        """Scenario 24: the re-created device has a new id; the record invalidates baselines."""
        self.adapter.devices.clear()
        tick()
        self.row.refresh_from_db()
        [device] = self.adapter.owned(self.row.device_id)
        self.assertEqual(self.row.adapter_device_id, device["id"])
        self.assertEqual(len(self.adapter.link_requests()), 2)

    def test_a_stale_render_writes_no_warning_and_requests_once(self):
        """AC7 / D8: renders and the mirror never write the banner; a later success needs no clearing."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        for _render in range(2):
            rows = [NSODeviceManagement.objects.select_related("nso_instance").get(pk=self.row.pk)]
            refresh_sync_caches(rows, snapshot=(rows, {}, {}))
        row = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertEqual(row.adapter_link_error, "")
        self.assertEqual(row.link_requested, row.link_served + 1)
        run_link(self.row.pk, deadline=deadline())
        row.refresh_from_db()
        self.assertEqual((row.adapter_link_error, row.link_owed), ("", False))

    def test_the_first_adopted_incarnation_requests_no_link(self):
        """A row that never adopted a store incarnation has no rebuilt store to re-link against."""
        from netbox_nso_plugin.read_gate import _adopt_incarnation

        row = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertEqual(row.adapter_incarnation, "")
        with transaction.atomic():
            _adopt_incarnation(row, "incarnation-a", datetime.datetime(2030, 1, 1, tzinfo=datetime.UTC))
        self.assertFalse(NSODeviceManagement.objects.get(pk=self.row.pk).link_owed)

    def test_a_new_store_incarnation_requests_a_link(self):
        """Acceptance 5, interleaving 8: the adoption invalidates baselines and re-links the row."""
        from netbox_nso_plugin.read_gate import _adopt_incarnation

        NSODeviceManagement.objects.filter(pk=self.row.pk).update(adapter_incarnation="incarnation-a")
        row = NSODeviceManagement.objects.get(pk=self.row.pk)
        with transaction.atomic():
            _adopt_incarnation(row, "incarnation-b", datetime.datetime(2030, 1, 1, tzinfo=datetime.UTC))
        row = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertTrue(row.link_owed)
        self.assertIsNone(row.adapter_source_epoch)
        tick()
        row.refresh_from_db()
        self.assertTrue(row.link_ready)
        self.assertEqual(row.adapter_source_epoch, 1)


class TestAdapterRestore(_PassCase):
    def test_an_adapter_restore_that_resurrects_a_retired_device(self):
        """Interleaving 8: the resurrected device of a live row is re-bound; one of a deleted row is retired."""
        from netbox_nso_plugin.read_gate import _adopt_incarnation

        live = manage(make_device("res", 1), instance=self.instance, name="res-live")
        gone_device = make_device("res", 2)
        gone = manage(gone_device, instance=self.instance, name="res-gone")
        run_link(live.pk, deadline=deadline())
        run_link(gone.pk, deadline=deadline())
        NSODeviceManagement.objects.get(pk=gone.pk).delete()
        tick()
        self.assertEqual(self.adapter.owned(gone_device.pk), [])
        # The restored store holds older devices and fences: both devices come back under new ids.
        self.adapter.devices.clear()
        self.adapter.heads.clear()
        self.adapter.links.clear()
        resurrected = self.adapter.add_device(
            netbox_device_id=live.device_id,
            nso_instance="inst",
            nso_device_name="res-live",
            key={"kind": "management", "management_key": live.pk},
            seq=1,
        )
        self.adapter.add_device(
            netbox_device_id=gone_device.pk,
            nso_instance="inst",
            nso_device_name="res-gone",
            key={"kind": "management", "management_key": gone.pk},
            seq=1,
        )
        NSODeviceManagement.objects.filter(pk=live.pk).update(adapter_incarnation="before-restore")
        row = NSODeviceManagement.objects.get(pk=live.pk)
        with transaction.atomic():
            _adopt_incarnation(row, "restored", datetime.datetime(2031, 1, 1, tzinfo=datetime.UTC))

        tick()
        tick()

        row.refresh_from_db()
        self.assertTrue(row.link_ready)
        self.assertEqual(row.adapter_device_id, resurrected)
        self.assertEqual(self.adapter.owned(gone_device.pk), [])


class TestAddressDemand(_PassCase):
    def test_a_primary_address_change_requests_a_link(self):
        from ipam.models import IPAddress

        device = make_device("addr", address="192.0.2.50/32")
        row = manage(device, instance=self.instance, name="addr-node")
        run_link(row.pk, deadline=deadline())
        device.primary_ip4 = IPAddress.objects.create(address="192.0.2.51/32")
        device.save()
        self.assertTrue(NSODeviceManagement.objects.get(pk=row.pk).link_owed)
        tick()
        self.assertEqual(self.adapter.link_requests()[-1]["body"]["control"]["primary_ip"], "192.0.2.51")

    def test_the_control_audit_requests_a_link_on_divergence(self):
        """W6: the audit compare requests a link instead of writing control itself."""
        from netbox_nso_plugin.management_lifecycle import reconcile_management_control

        row = manage(make_device("audit"), instance=self.instance, name="audit-node")
        run_link(row.pk, deadline=deadline())
        row.refresh_from_db()
        divergent = {"failover": {"primary_ip": "203.0.113.1", "oob_ip": None}}
        scope = {"attributes": [], "auto_apply": False, "sync_before_apply": True}
        with (
            patch("netbox_nso_plugin.adapter_client.get_device", return_value=divergent),
            patch("netbox_nso_plugin.adapter_client.get_scope", return_value=scope),
        ):
            self.assertTrue(reconcile_management_control(row.device_id))
        self.assertTrue(NSODeviceManagement.objects.get(pk=row.pk).link_owed)
        self.assertEqual(len(self.adapter.link_requests()), 1, "the audit itself writes no control")


class TestLostRekeyResponse(_PassCase):
    def test_a_lost_rekey_response_retargets_the_reset_marker(self):
        """Interleaving 10: the replay confirms the advanced epoch; local state shows the transition."""
        [row] = self.rows(1, "lost")
        run_link(row.pk, deadline=deadline())
        NSOFamilyReadState.objects.create(management_id=row.pk, family="interfaces", observed_outcome="ok")
        NSODeviceManagement.objects.filter(pk=row.pk).update(reset_pending_source_epoch=1, nso_device_name="lost-b")
        self.adapter.drop_response_once = True
        self.assertEqual(run_link(row.pk, deadline=deadline()).result, LinkResult.UNCERTAIN)
        expire_backoff(row)
        self.assertEqual(run_link(row.pk, deadline=deadline()).result, LinkResult.LINKED)
        row.refresh_from_db()
        self.assertEqual((row.adapter_source_epoch, row.reset_pending_source_epoch), (2, 2))
        self.assertFalse(row.source_rekey_pending)


class TestRequestLink(TestCase):
    def test_request_link_bumps_and_clears_the_backoff(self):
        row = mark_link_served(manage(make_device("req"), instance=make_instance()))
        NSODeviceManagement.objects.filter(pk=row.pk).update(
            link_retry_at=datetime.datetime(2030, 1, 1, tzinfo=datetime.UTC)
        )
        self.assertEqual(link_runner.request_link(row.pk), row.link_requested + 1)
        row.refresh_from_db()
        self.assertIsNone(row.link_retry_at)
        self.assertIsNone(link_runner.request_link(10**9))
