# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930: the periodic link pass, page renders and the other demand writers."""

from __future__ import annotations

import datetime
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase

from netbox_nso_plugin import link_runner
from netbox_nso_plugin.jobs import RefreshDeviceSyncCacheJob
from netbox_nso_plugin.link_runner import LinkResult, run_link
from netbox_nso_plugin.models import NSODeviceManagement, NSOFamilyReadState
from netbox_nso_plugin.sync_cache import _snapshot

from ._link_adapter import LinkAdapter
from ._link_case import (
    BehindClock,
    Gate,
    Worker,
    deadline,
    expire_backoff,
    make_device,
    make_instance,
    manage,
    mark_link_served,
    slow_first_clock_answer,
)
from .mixins import IntentPushResetMixin, _CascadeFlushMixin


def read(row, incarnation, *, source_epoch=1, attempt_id=1, family="bfd"):
    """Publish one read of *family* from the adapter store *incarnation* through the real read gate."""
    from ._scope_observation_case import publish_scope_observation
    from .test_read_gate import _INC_A, _INC_B, _Recorder, _rs

    row = NSODeviceManagement.objects.get(pk=row.pk)
    body = _Recorder()
    uuid, born = {"store-a": _INC_A, "store-b": _INC_B}[incarnation]
    state = _rs(attempt_id=attempt_id, source_epoch=source_epoch, incarnation=uuid, incarnation_born=born)
    result = publish_scope_observation(row, family, state, body, epoch=row.adapter_device_id)
    return result.disposition, body.calls


def tick(seconds: float = 200, rotations=None):
    rotations = rotations or ({}, {}, {}, {})
    RefreshDeviceSyncCacheJob._run(time.monotonic() + seconds, *rotations)


def _backend_pid() -> int:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        return cursor.fetchone()[0]


def _waits_for_a_lock(pid: int, timeout: float = 10) -> bool:
    """Return True once backend *pid* waits for a lock, or False after *timeout* seconds."""
    limit = time.monotonic() + timeout
    while time.monotonic() < limit:
        with connection.cursor() as cursor:
            cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted)", [pid])
            if cursor.fetchone()[0]:
                return True
        time.sleep(0.01)
    return False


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
        """AC9: a request that outlives the pass deadline cannot carry the pass past it; every row stays owed."""
        rows = self.rows(4)
        gate = Gate()
        self.adapter.before_apply = gate
        self.addCleanup(gate.release.set)
        started = time.monotonic()
        link_runner.drain_link_requests(([], None, None), deadline=time.monotonic() + 1, rotation={})
        elapsed = time.monotonic() - started
        self.assertTrue(gate.entered.is_set(), "the pass sent no link request")
        self.assertFalse(gate.release.is_set(), "the held request ended before the pass returned")
        self.assertLess(elapsed, 4)
        owed = [row for row in rows if NSODeviceManagement.objects.get(pk=row.pk).link_owed]
        self.assertEqual(len(owed), len(rows))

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

    def test_a_pass_of_locked_owed_rows_reads_the_database_clock_once(self):
        """Skip stamps carry the clock of the pass start, so no skip and no deadline check adds a query."""
        from ._outbox_case import HeldRowLock, short_lock_timeout

        first, second = self.rows(2, "owed-clock")
        short_lock_timeout(self, "1s")
        rotation = {}
        with (
            HeldRowLock(NSODeviceManagement.objects.get(pk=first.pk)),
            HeldRowLock(NSODeviceManagement.objects.get(pk=second.pk)),
            patch.object(link_runner, "_db_clock", wraps=link_runner._db_clock) as clock,
            self.assertLogs("netbox_nso_plugin", "WARNING"),
        ):
            link_runner._run_owed_links(time.monotonic() + 30, rotation, link_runner.RetirementBudget())
        self.assertEqual(sorted(rotation["lock_skipped"]), sorted([str(first.pk), str(second.pk)]))
        self.assertEqual(clock.call_count, 1)

    def test_a_lock_skip_sorts_after_an_earlier_attempt_of_the_same_pass(self):
        """A skip carries its own time, so a row attempted before it in the pass runs first in the next pass."""
        from ._link_adapter import _LINK_URL
        from ._outbox_case import HeldRowLock, short_lock_timeout

        first, second = self.rows(2, "owed-order")
        self.adapter.refuse_next.append((503, {"error": {"code": "unavailable", "message": "down"}}))
        short_lock_timeout(self, "1s")
        rotation = {}
        with (
            # A skew between the hosts must not move the skip before the attempt.
            patch.object(link_runner, "datetime", BehindClock),
            # A slow answer to the pass start clock read must not move the skip before the attempt.
            patch.object(link_runner, "_db_clock", side_effect=slow_first_clock_answer()),
            HeldRowLock(NSODeviceManagement.objects.get(pk=second.pk)),
            self.assertLogs("netbox_nso_plugin", "WARNING"),
        ):
            link_runner._run_owed_links(time.monotonic() + 30, rotation, link_runner.RetirementBudget())
        self.assertEqual(list(rotation["lock_skipped"]), [str(second.pk)])
        expire_backoff(first)
        sent = len(self.adapter.link_requests())
        link_runner._run_owed_links(time.monotonic() + 30, rotation, link_runner.RetirementBudget())
        order = [int(_LINK_URL.search(request["path"]).group(1)) for request in self.adapter.link_requests()[sent:]]
        self.assertEqual(order, [first.device_id, second.device_id], "the skipped row sorted before the attempt")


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

    def _served_read(self):
        return NSODeviceManagement.objects.select_related("nso_instance").get(pk=self.row.pk)

    def _refused_meanwhile(self):
        """An edit and a refused link that commit after a caller read the served row."""
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(nso_device_name="div-taken")
        self.adapter.refuse_next.append(
            (409, {"error": {"code": "conflict", "message": "x", "detail": {"reason": "identity_claimed"}}})
        )
        self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.REFUSED)
        refused = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertIsNotNone(refused.link_retry_at)
        return refused

    def assert_unchanged(self, refused):
        row = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertEqual((row.link_requested, row.link_retry_at), (refused.link_requested, refused.link_retry_at))

    def test_a_render_shows_the_link_it_requested(self):
        """The dashboard renders the rows it refreshed: a requested link shows as pending at once."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        rows = [self._served_read()]
        refresh_sync_caches(rows, snapshot=(rows, {}, {}))
        self.assertTrue(rows[0].link_owed)
        self.assertEqual(rows[0].link_requested, NSODeviceManagement.objects.get(pk=self.row.pk).link_requested)

    def test_a_stale_render_does_not_clear_a_newer_refusal(self):
        """A render that read the served row before a refusal leaves the refusal's demand and backoff."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches
        from netbox_nso_plugin.views import _serving_adapter_device

        dashboard, tab = [self._served_read()], self._served_read()
        refused = self._refused_meanwhile()
        refresh_sync_caches(dashboard, snapshot=(dashboard, {}, {}))
        self.assertIsNone(_serving_adapter_device(tab, None))
        self.assert_unchanged(refused)

    def test_a_stale_divergence_scan_does_not_clear_a_newer_refusal(self):
        """The periodic scan reads its rows before the inventory; a refusal after that read keeps its backoff."""
        rows = [self._served_read()]
        refused = self._refused_meanwhile()
        link_runner.drain_link_requests((rows, None, {}), deadline=deadline(), rotation={})
        self.assert_unchanged(refused)

    def test_a_link_served_after_the_read_is_not_requested_again(self):
        """A newer link that succeeds after the scan and the renders read the row stays served."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        rows, dashboard = [self._served_read()], [self._served_read()]
        by_owner = link_runner.index_by_owner(self.adapter.inventory())
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(nso_device_name="div-renamed")
        self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.LINKED)
        served = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertFalse(served.link_owed)

        result = link_runner.drain_link_requests((rows, None, by_owner), deadline=deadline(), rotation={})
        # The render reads no adapter device for the row, so only the request number stops its request.
        refresh_sync_caches(dashboard, snapshot=(dashboard, {}, {}))

        self.assertEqual(result.requested, 0)
        row = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertEqual((row.link_requested, row.link_served), (served.link_requested, served.link_served))
        self.assertFalse(dashboard[0].link_owed, "the render shows the row's current, served link")

    def test_a_render_that_loses_the_request_race_shows_the_pending_link(self):
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        first, second = [self._served_read()], [self._served_read()]
        refresh_sync_caches(first, snapshot=(first, {}, {}))
        refresh_sync_caches(second, snapshot=(second, {}, {}))
        row = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertEqual(row.link_requested, row.link_served + 1, "one render requested the link")
        self.assertTrue(first[0].link_owed)
        self.assertTrue(second[0].link_owed)

    def test_a_render_of_a_row_deleted_during_the_adapter_read_does_not_fail(self):
        from netbox_nso_plugin.views import _serving_adapter_device

        mgmt = self._served_read()
        NSODeviceManagement.objects.filter(pk=self.row.pk).delete()
        self.assertIsNone(_serving_adapter_device(mgmt, None))

    def test_a_render_waits_out_a_brief_row_lock(self):
        """A lock held for less than the request's lock wait delays the request; it does not skip it."""
        from netbox_nso_plugin.views import _serving_adapter_device

        locked = threading.Event()

        def hold():
            try:
                with transaction.atomic():
                    NSODeviceManagement.objects.select_for_update().get(pk=self.row.pk)
                    locked.set()
                    time.sleep(0.5)
            finally:
                connection.close()

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        self.addCleanup(holder.join, 10)
        self.assertTrue(locked.wait(10))
        mgmt = self._served_read()
        self.assertIsNone(_serving_adapter_device(mgmt, None))
        self.assertTrue(mgmt.link_owed)
        self.assertTrue(NSODeviceManagement.objects.get(pk=self.row.pk).link_owed)

    def test_a_render_does_not_wait_for_a_lock_on_the_netbox_device(self):
        """The request locks only the management row, not the NetBox device row it orders or joins by."""
        from dcim.models import Device

        from netbox_nso_plugin.views import _serving_adapter_device

        locked, release = threading.Event(), threading.Event()

        def hold():
            try:
                with transaction.atomic():
                    Device.objects.select_for_update().get(pk=self.row.device_id)
                    locked.set()
                    release.wait(15)
            finally:
                connection.close()

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        self.addCleanup(holder.join, 20)
        self.addCleanup(release.set)
        self.assertTrue(locked.wait(10))
        mgmt = self._served_read()
        started = time.monotonic()
        self.assertIsNone(_serving_adapter_device(mgmt, None))
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertTrue(mgmt.link_owed)

    def test_a_render_that_lost_to_a_newer_link_shows_its_new_adapter_device(self):
        """A newer link that moved the row to another adapter device during the render reaches the page."""
        from netbox_nso_plugin.views import _serving_adapter_device

        stale = self._served_read()
        self.adapter.devices.clear()
        link_runner.request_link(self.row.pk)
        self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.LINKED)
        moved = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertNotEqual(moved.adapter_device_id, stale.adapter_device_id)

        self.assertIsNone(_serving_adapter_device(stale, None))
        self.assertEqual(stale.adapter_device_id, moved.adapter_device_id)
        self.assertFalse(stale.link_owed)

    def test_a_table_lock_cannot_hold_a_render_at_the_update(self):
        """A SHARE table lock lets the row lock through and blocks the UPDATE; the request's limit covers both."""
        from netbox_nso_plugin.views import _serving_adapter_device

        locked, release = threading.Event(), threading.Event()

        def hold():
            try:
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute(f"LOCK TABLE {NSODeviceManagement._meta.db_table} IN SHARE MODE")
                    locked.set()
                    release.wait(15)
            finally:
                connection.close()

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        self.addCleanup(holder.join, 20)
        self.addCleanup(release.set)
        self.assertTrue(locked.wait(10))
        mgmt = self._served_read()
        started = time.monotonic()
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = 0")
        self.addCleanup(lambda: connection.cursor().execute("RESET lock_timeout"))
        with self.assertLogs("netbox_nso_plugin.jobs", "WARNING"):
            self.assertIsNone(_serving_adapter_device(mgmt, None))
        self.assertLess(time.monotonic() - started, 5)

    def test_a_dashboard_row_moved_during_the_render_keeps_the_state_it_was_listed_with(self):
        """The reload after a rejected request takes nothing from a row that moved to another device."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        dashboard = [self._served_read()]
        listed = (dashboard[0].device_id, dashboard[0].link_requested, dashboard[0].adapter_link_error)
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(
            device_id=make_device("div", 9).pk, adapter_link_error="moved-error"
        )
        refresh_sync_caches(dashboard, snapshot=(dashboard, {}, {}))
        self.assertEqual((dashboard[0].device_id, dashboard[0].link_requested, dashboard[0].adapter_link_error), listed)
        self.assertFalse(dashboard[0].link_owed)

    def test_a_dashboard_row_rebound_during_the_render_keeps_the_source_it_was_listed_with(self):
        """A row that moved to another NSO instance and name keeps the source the dashboard listed it with."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        dashboard = [self._served_read()]
        listed = (dashboard[0].nso_instance_id, dashboard[0].nso_device_name, dashboard[0].link_requested)
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(
            nso_instance_id=make_instance("div-other").pk, nso_device_name="rebound-node"
        )
        refresh_sync_caches(dashboard, snapshot=(dashboard, {}, {}))
        self.assertEqual(
            (dashboard[0].nso_instance_id, dashboard[0].nso_device_name, dashboard[0].link_requested), listed
        )

    def test_a_dashboard_reload_keeps_the_listed_device_relation(self):
        """The reload fixes the source columns, so a dashboard row keeps its select_related device."""
        dashboard = list(NSODeviceManagement.objects.filter(pk=self.row.pk).select_related("device", "nso_instance"))
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(adapter_link_error="newer-error")
        dashboard[0].refresh_if_same_source()
        with self.assertNumQueries(0):
            self.assertEqual(
                (dashboard[0].device.pk, dashboard[0].nso_instance.pk), (self.row.device_id, self.row.nso_instance_id)
            )
        self.assertEqual(dashboard[0].adapter_link_error, "newer-error")

    def hold_lock(self, statement_or_rows, seconds=15):
        """Hold a lock in another connection until cleanup; *statement_or_rows* is SQL or a queryset."""
        from ._outbox_case import end_waiting_holder

        locked = threading.Event()
        holder = SimpleNamespace(release=threading.Event(), pid=None)

        def hold():
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_backend_pid()")
                        holder.pid = cursor.fetchone()[0]
                        if isinstance(statement_or_rows, str):
                            cursor.execute(statement_or_rows)
                    if not isinstance(statement_or_rows, str):
                        list(statement_or_rows.select_for_update())
                    locked.set()
                    holder.release.wait(seconds)
            except Exception:  # noqa: BLE001 (a cancelled setup; the test fails on the timeout below)
                pass
            finally:
                connection.close()

        holder.thread = threading.Thread(target=hold, daemon=True)
        holder.thread.start()
        self.addCleanup(holder.thread.join, seconds + 5)
        self.addCleanup(holder.release.set)
        if not locked.wait(10):
            end_waiting_holder(holder)
            self.fail("the lock holder never took its lock")
        return holder.release

    def test_a_locked_divergent_row_uses_little_of_the_pass_budget(self):
        """Inside the job's 30 s lock bound, the pass still skips a locked divergent row after a short wait."""
        from netbox_nso_plugin import jobs

        rows = [self._served_read()]
        self.hold_lock(NSODeviceManagement.objects.filter(pk=self.row.pk))
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('lock_timeout', %s, false)", [jobs.SYSTEM_JOB_LOCK_TIMEOUT])
        self.addCleanup(lambda: connection.cursor().execute("RESET lock_timeout"))
        started = time.monotonic()
        with jobs.lock_waits_until(time.monotonic() + 60), self.assertLogs("netbox_nso_plugin.jobs", "WARNING"):
            result = link_runner.drain_link_requests((rows, None, {}), deadline=deadline(), rotation={})
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(result.requested, 0)

    def test_the_divergence_lock_wait_ends_at_the_pass_deadline(self):
        """The 2 s request limit never carries a lock wait past the pass deadline."""
        rows = [self._served_read()]
        self.hold_lock(NSODeviceManagement.objects.filter(pk=self.row.pk))
        started = time.monotonic()
        with self.assertLogs("netbox_nso_plugin.jobs", "WARNING"):
            link_runner.drain_link_requests((rows, None, {}), deadline=time.monotonic() + 0.5, rotation={})
        self.assertLess(time.monotonic() - started, 1.5)

    def test_the_tab_does_not_wait_for_a_held_row_lock_in_its_read_state_observation(self):
        """A full tab GET of a diverged row skips both the link request and the observation of a locked row."""
        from django.urls import reverse
        from users.models import User

        self.client.force_login(User.objects.create_superuser(username="divtab", password="x", email="d@x.invalid"))
        self.adapter.devices[self._served_read().adapter_device_id]["source_epoch"] = 9
        self.hold_lock(NSODeviceManagement.objects.filter(pk=self.row.pk), seconds=60)
        started = time.monotonic()
        with patch("netbox_nso_plugin.adapter_client.get_device_read_state", return_value={"families": {"bgp": None}}):
            response = self.client.get(reverse("dcim:device_nso", args=[self.row.device_id]))
        self.assertEqual(response.status_code, 200)
        # Far below the 60 s hold, so that a slow host cannot fail it: an unbounded wait lasts the whole hold.
        self.assertLess(time.monotonic() - started, 40)

    def test_the_reload_carries_the_reset_marker_a_newer_link_wrote(self):
        """A newer link that armed the source-reset marker reaches the page with that marker."""
        stale = self._served_read()
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(reset_pending_source_epoch=7)
        self.assertTrue(link_runner.request_divergent_link(stale))
        self.assertEqual(stale.reset_pending_source_epoch, 7)

    def test_the_tab_reload_carries_a_store_reset_marker_written_during_the_render(self):
        """A read that armed the incarnation reset marker during the render reaches the page."""
        from netbox_nso_plugin.views import _serving_adapter_device

        stale = self._served_read()
        born = datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC)
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(reset_pending_born=born)
        self.assertIsNone(_serving_adapter_device(stale, None))
        self.assertEqual(stale.reset_pending_born, born)

    def test_a_source_epoch_a_read_adopted_after_the_scan_read_is_not_requested(self):
        """A read moved the served row's source epoch without new demand; the scan's older read requests nothing."""
        rows = [self._served_read()]
        [device] = self.adapter.owned(self.row.device_id)
        device["source_epoch"] = 2
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(adapter_source_epoch=2)
        by_owner = link_runner.index_by_owner(self.adapter.inventory())
        result = link_runner.drain_link_requests((rows, None, by_owner), deadline=deadline(), rotation={})
        self.assertEqual(result.requested, 0)
        self.assertFalse(NSODeviceManagement.objects.get(pk=self.row.pk).link_owed)

    def test_a_pass_past_its_deadline_reads_nothing(self):
        """No stage of the pass starts after the deadline, not even its first plain read."""
        from django.test.utils import CaptureQueriesContext

        rows = [self._served_read()]
        by_owner = link_runner.index_by_owner(self.adapter.inventory())
        with CaptureQueriesContext(connection) as queries:
            result = link_runner.drain_link_requests((rows, None, by_owner), deadline=time.monotonic() - 1, rotation={})
        self.assertEqual([query["sql"] for query in queries.captured_queries], [])
        self.assertEqual((result.requested, result.orphaned, result.retired, result.linked), (0, 0, 0, 0))

    def test_a_locked_divergent_row_moves_behind_the_others_in_the_next_pass(self):
        """A row whose lock wait timed out does not hold the scan's first place on the next pass."""
        [other] = self.rows(1, "div-next")
        run_link(other.pk, deadline=deadline())
        self.assertLess(self.row.pk, other.pk)
        self.hold_lock(NSODeviceManagement.objects.filter(pk=self.row.pk))
        rotation = {}

        def one_pass():
            rows = list(NSODeviceManagement.objects.select_related("nso_instance").order_by("pk"))
            with self.assertLogs("netbox_nso_plugin.jobs", "WARNING"):
                link_runner.drain_link_requests((rows, None, {}), deadline=time.monotonic() + 1, rotation=rotation)

        before = NSODeviceManagement.objects.get(pk=other.pk).link_requested
        one_pass()
        self.assertEqual(
            NSODeviceManagement.objects.get(pk=other.pk).link_requested, before, "the locked row was first"
        )
        self.assertIn(str(self.row.pk), rotation["divergence_skipped"])
        one_pass()
        self.assertGreater(NSODeviceManagement.objects.get(pk=other.pk).link_requested, before)

    def test_a_scan_of_locked_rows_reads_the_database_clock_once(self):
        """Skip stamps carry the clock of the scan start, so no skip and no deadline check adds a query."""
        from ._outbox_case import HeldRowLock, short_lock_timeout

        [other] = self.rows(1, "div-clock")
        run_link(other.pk, deadline=deadline())
        rows = list(NSODeviceManagement.objects.select_related("nso_instance").order_by("pk"))
        short_lock_timeout(self, "1s")
        rotation = {}
        with (
            HeldRowLock(NSODeviceManagement.objects.get(pk=self.row.pk)),
            HeldRowLock(NSODeviceManagement.objects.get(pk=other.pk)),
            patch.object(link_runner, "_db_clock", wraps=link_runner._db_clock) as clock,
            self.assertLogs("netbox_nso_plugin.jobs", "WARNING"),
        ):
            link_runner._request_divergent(rows, {}, deadline=time.monotonic() + 30, rotation=rotation)
        self.assertEqual(sorted(rotation["divergence_skipped"]), sorted([str(self.row.pk), str(other.pk)]))
        self.assertEqual(clock.call_count, 1)

    def test_a_skip_from_a_worker_behind_the_database_does_not_jump_an_older_skip(self):
        """Skips carry the database time, so a worker whose clock runs behind cannot move its skip first."""
        from ._outbox_case import HeldRowLock, short_lock_timeout

        [other] = self.rows(1, "div-skew")
        run_link(other.pk, deadline=deadline())
        self.assertLess(self.row.pk, other.pk)
        # Another worker skipped the other row half an hour ago.
        older = link_runner._db_clock() - datetime.timedelta(minutes=30)
        rotation = {"divergence_skipped": {str(other.pk): older.isoformat()}}
        rows = list(NSODeviceManagement.objects.select_related("nso_instance").order_by("pk"))
        by_owner = link_runner.index_by_owner(self.adapter.inventory())
        by_owner.pop(self.row.device_id)
        short_lock_timeout(self, "1s")
        with (
            patch.object(link_runner, "datetime", BehindClock),
            HeldRowLock(NSODeviceManagement.objects.get(pk=self.row.pk)),
            self.assertLogs("netbox_nso_plugin.jobs", "WARNING"),
        ):
            link_runner._request_divergent(rows, by_owner, deadline=time.monotonic() + 10, rotation=rotation)
        self.assertEqual(sorted(rotation["divergence_skipped"]), sorted([str(self.row.pk), str(other.pk)]))
        with patch.object(link_runner, "request_divergent_link", wraps=link_runner.request_divergent_link) as requested:
            link_runner._request_divergent(rows, {}, deadline=time.monotonic() + 10, rotation=rotation)
        order = [call.args[0].pk for call in requested.call_args_list]
        self.assertEqual(order, [other.pk, self.row.pk], "the newer skip sorted before the older one")

    def test_a_lock_skip_stays_in_the_rotation_when_a_later_row_overruns(self):
        """The run's timeout recovery records the skip taken before the alarm, and the interrupted row."""
        from netbox_nso_plugin.jobs import _RunTimedOut

        from ._outbox_case import short_lock_timeout

        [other] = self.rows(1, "div-overrun")
        run_link(other.pk, deadline=deadline())
        self.assertLess(self.row.pk, other.pk)
        self.hold_lock(NSODeviceManagement.objects.filter(pk=self.row.pk))
        # The skipped lock wait leaves the scan time for the next row.
        short_lock_timeout(self, "1s")
        real_request = link_runner.request_divergent_link
        seen = {}

        def request_or_overrun(row, **kwargs):
            if row.pk == other.pk:
                seen.update(rotation.get("divergence_skipped", {}))
                # RQ's alarm, as the job's timeout handler raises it.
                raise _RunTimedOut
            return real_request(row, **kwargs)

        rotation = {}
        rows = list(NSODeviceManagement.objects.select_related("nso_instance").order_by("pk"))
        with (
            patch.object(link_runner, "request_divergent_link", side_effect=request_or_overrun),
            self.assertLogs("netbox_nso_plugin.jobs", "WARNING"),
            self.assertRaises(_RunTimedOut),
        ):
            link_runner.drain_link_requests((rows, None, {}), deadline=time.monotonic() + 10, rotation=rotation)
        self.assertEqual(list(seen), [str(self.row.pk)], "the skip was not in the rotation before the next row")
        self.assertEqual(sorted(rotation["divergence_skipped"]), sorted([str(self.row.pk), str(other.pk)]))

    def test_locked_divergent_rows_leave_the_pass_time_for_owed_links(self):
        """The divergence scan uses at most its share of the pass, so an owed link still runs."""
        locked = [self.row]
        for index in range(2):
            [row] = self.rows(1, f"div-held-{index}")
            run_link(row.pk, deadline=deadline())
            locked.append(row)
        [owed] = self.rows(1, "div-owed")
        for row in locked:
            self.hold_lock(NSODeviceManagement.objects.filter(pk=row.pk))
        rows = list(NSODeviceManagement.objects.select_related("nso_instance").order_by("pk"))
        with self.assertLogs("netbox_nso_plugin.jobs", "WARNING"):
            result = link_runner.drain_link_requests((rows, None, {}), deadline=time.monotonic() + 3, rotation={})
        self.assertEqual(result.linked, 1)
        self.assertTrue(NSODeviceManagement.objects.get(pk=owed.pk).link_ready)

    def test_a_newer_control_link_after_the_read_is_not_requested_again(self):
        """A control-only link keeps the adapter device and epoch; only the request number shows it is newer."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        dashboard = [self._served_read()]
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(manage_description=True)
        self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.LINKED)
        served = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertEqual(
            (served.adapter_device_id, served.adapter_source_epoch),
            (dashboard[0].adapter_device_id, dashboard[0].adapter_source_epoch),
        )
        refresh_sync_caches(dashboard, snapshot=(dashboard, {}, {}))
        row = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertEqual((row.link_requested, row.link_served), (served.link_requested, served.link_served))

    def test_a_table_lock_queued_behind_the_request_does_not_hold_its_reload(self):
        """An ACCESS EXCLUSIVE lock that queues behind the request's transaction cannot hold the row reload."""
        self._assert_a_queued_table_lock_does_not_hold(
            lambda mgmt: self.assertTrue(link_runner.request_divergent_link(mgmt))
        )

    def test_a_table_lock_queued_behind_the_request_does_not_hold_the_render(self):
        """The page render reloads its row only inside the request's transaction, so a queued table lock cannot hold it."""
        from netbox_nso_plugin.views import _serving_adapter_device

        self._assert_a_queued_table_lock_does_not_hold(
            lambda mgmt: self.assertIsNone(_serving_adapter_device(mgmt, None))
        )

    def _assert_a_queued_table_lock_does_not_hold(self, call):
        queued = threading.Event()
        release = threading.Event()
        table = NSODeviceManagement._meta.db_table

        def take_the_table():
            try:
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
                    release.wait(15)
            finally:
                connection.close()

        holder = threading.Thread(target=take_the_table, daemon=True)
        self.addCleanup(holder.join, 20)
        self.addCleanup(release.set)

        def queue_after_the_update(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if sql.lstrip().upper().startswith("UPDATE") and table in sql and not holder.is_alive():
                holder.start()
                deadline_at = time.monotonic() + 10
                while time.monotonic() < deadline_at and not queued.is_set():
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT 1 FROM pg_locks WHERE NOT granted AND relation = %s::regclass", [table])
                        if cursor.fetchone():
                            queued.set()
                    time.sleep(0.05)
            return result

        mgmt = self._served_read()
        started = time.monotonic()
        with connection.execute_wrapper(queue_after_the_update):
            call(mgmt)
        self.assertTrue(queued.is_set(), "the table lock never queued behind the request")
        self.assertLess(time.monotonic() - started, 8)
        self.assertTrue(mgmt.link_owed)

    def test_a_render_does_not_wait_for_a_held_row_lock(self):
        """A page render skips its link request while another transaction holds the row."""
        from netbox_nso_plugin.views import _serving_adapter_device

        locked, release = threading.Event(), threading.Event()

        def hold():
            try:
                with transaction.atomic():
                    NSODeviceManagement.objects.select_for_update().get(pk=self.row.pk)
                    locked.set()
                    release.wait(15)
            finally:
                connection.close()

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        self.addCleanup(holder.join, 20)
        self.addCleanup(release.set)
        self.assertTrue(locked.wait(10))
        mgmt = self._served_read()
        started = time.monotonic()
        with self.assertLogs("netbox_nso_plugin.jobs", "WARNING"):
            self.assertIsNone(_serving_adapter_device(mgmt, None))
        self.assertLess(time.monotonic() - started, 5)
        release.set()
        holder.join(20)
        self.assertEqual(NSODeviceManagement.objects.get(pk=self.row.pk).link_requested, mgmt.link_requested)

    def test_the_first_adopted_incarnation_requests_no_link(self):
        """A first read at the epoch the link recorded adopts the store and runs; no second link."""
        from netbox_nso_plugin.read_gate import RAN

        self.assertEqual(read(self.row, "store-a"), (RAN, 1))
        row = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertNotEqual(row.adapter_incarnation, "")
        self.assertFalse(row.link_owed)

    def test_a_new_store_incarnation_waits_for_a_link(self):
        """Acceptance 5, interleaving 8, F2: a rebuilt store fences reads until a link confirms the source."""
        from netbox_nso_plugin.read_gate import RAN, SKIPPED_UNAVAILABLE

        self.assertEqual(read(self.row, "store-a"), (RAN, 1))
        self.assertEqual(read(self.row, "store-b", attempt_id=1), (SKIPPED_UNAVAILABLE, 0))
        row = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertTrue(row.link_owed)
        self.assertTrue(row.source_rekey_pending)
        self.assertFalse(row.link_ready)
        self.assertEqual(read(self.row, "store-b", attempt_id=1), (SKIPPED_UNAVAILABLE, 0))
        tick()
        row.refresh_from_db()
        self.assertTrue(row.link_ready)
        self.assertEqual(row.adapter_source_epoch, 1)
        self.assertEqual(read(self.row, "store-b", attempt_id=2), (RAN, 1))


class TestAdapterRestore(_PassCase):
    def test_an_adapter_restore_that_resurrects_a_retired_device(self):
        """Interleaving 8: the resurrected device of a live row is re-bound; one of a deleted row is retired."""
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
        row = NSODeviceManagement.objects.get(pk=live.pk)
        from netbox_nso_plugin.read_gate import RAN

        self.assertEqual(read(row, "store-a")[0], RAN)
        from netbox_nso_plugin.read_gate import SKIPPED_UNAVAILABLE

        self.assertEqual(read(row, "store-b"), (SKIPPED_UNAVAILABLE, 0))

        tick()
        tick()

        row.refresh_from_db()
        self.assertTrue(row.link_ready)
        self.assertEqual(row.adapter_device_id, resurrected)
        self.assertEqual(self.adapter.owned(gone_device.pk), [])


class TestFenceDuringTheRequest(_PassCase):
    def test_a_fence_armed_during_the_request_survives_the_old_answer(self):
        """Round 2, finding 2: a link claimed before a store rebuild cannot clear the fence the rebuild armed."""
        from netbox_nso_plugin.read_gate import RAN, SKIPPED_UNAVAILABLE

        [row] = self.rows(1, "fence")
        run_link(row.pk, deadline=deadline())
        self.assertEqual(read(row, "store-a"), (RAN, 1))
        link_runner.request_link(row.pk)
        gate = Gate()
        self.adapter.before_apply = gate
        worker = Worker(lambda: run_link(row.pk, deadline=deadline())).start(self, release=(gate.release,))
        assert gate.entered.wait(10), "the link never reached the adapter"
        self.assertEqual(read(row, "store-b"), (SKIPPED_UNAVAILABLE, 0))
        gate.release.set()
        self.assertEqual(worker.wait_result().result, LinkResult.LINKED)

        current = NSODeviceManagement.objects.get(pk=row.pk)
        self.assertTrue(current.source_rekey_pending, "the old answer cleared the fence of the rebuilt store")
        self.assertTrue(current.link_owed)
        self.assertEqual(read(row, "store-b", attempt_id=2), (SKIPPED_UNAVAILABLE, 0))
        self.assertEqual(run_link(row.pk, deadline=deadline()).result, LinkResult.LINKED)
        self.assertEqual(read(row, "store-b", attempt_id=3), (RAN, 1))


class TestRetirementBudget(_PassCase):
    """F7, F8: one retirement budget per run, and both queues rotate by their last attempt."""

    def served(self, count, tag):
        rows = self.rows(count, tag)
        for row in rows:
            run_link(row.pk, deadline=deadline())
        return rows

    def test_one_run_sends_at_most_the_retirement_budget(self):
        """F7: due retirements and the retirements a link runs first share one budget."""
        from netbox_nso_plugin.models import NSODeviceManagement as Row

        gone = self.served(link_runner.MAX_RETIREMENTS_PER_RUN, "gone")
        [moved] = self.served(1, "moved")
        for row in gone:
            Row.objects.filter(pk=row.pk).delete()
        Row.objects.filter(pk=moved.pk).update(device_id=make_device("moved", 9).pk)
        tick()
        self.assertEqual(len(self.adapter.link_requests("DELETE")), link_runner.MAX_RETIREMENTS_PER_RUN)

    def test_busy_retirements_rotate_behind_a_waiting_one(self):
        """F8: retirements that answer device_busy move behind one that never ran."""
        from netbox_nso_plugin.models import NSOLinkRetirement

        gone = self.served(link_runner.MAX_RETIREMENTS_PER_RUN + 1, "busy")
        for row in gone:
            NSODeviceManagement.objects.filter(pk=row.pk).delete()
        self.adapter.busy_retirements = {row.device_id for row in gone[:-1]}
        tick()
        self.assertEqual(len(self.adapter.link_requests("DELETE")), link_runner.MAX_RETIREMENTS_PER_RUN)
        self.assertEqual(len(self.adapter.owned(gone[-1].device_id)), 1)
        # Five minutes pass: the one-minute backoff of the busy answers is over.
        NSOLinkRetirement.objects.update(retry_at=None)
        tick()
        self.assertEqual(self.adapter.owned(gone[-1].device_id), [], "the waiting retirement never ran")

    def test_rows_waiting_for_busy_retirements_rotate_behind_an_owed_row(self):
        """F8: a row whose retirements cannot run moves behind an unrelated owed control change."""
        from netbox_nso_plugin.models import NSOLinkRetirement

        moved = self.served(link_runner.MAX_LINK_RUNS_PER_RUN, "mv")
        [other] = self.served(1, "other")
        self.adapter.busy_retirements = {row.device_id for row in moved}
        for index, row in enumerate(moved):
            NSODeviceManagement.objects.filter(pk=row.pk).update(device_id=make_device("mv-new", index).pk)
        NSODeviceManagement.objects.filter(pk=other.pk).update(auto_apply=True)
        tick()
        self.assertTrue(NSODeviceManagement.objects.get(pk=other.pk).link_owed)
        NSOLinkRetirement.objects.update(retry_at=None)
        tick()
        self.assertTrue(NSODeviceManagement.objects.get(pk=other.pk).link_ready, "the owed control change starved")


class TestPassDeadline(_PassCase):
    """F12: discovery and the orphan pass stop at the pass deadline."""

    def test_an_expired_deadline_requests_nothing_and_retires_nothing(self):
        from netbox_nso_plugin.models import NSOLinkRetirement

        rows = self.rows(3, "late")
        for row in rows:
            run_link(row.pk, deadline=deadline())
        for row in rows:
            for device in self.adapter.owned(row.device_id):
                device["source_epoch"] = 9
        for owner in (881001, 881002, 881003, 881004):
            self.adapter.add_device(netbox_device_id=owner, nso_instance="inst", nso_device_name=f"late-o{owner}")
        before = {row.pk: NSODeviceManagement.objects.get(pk=row.pk).link_requested for row in rows}
        result = link_runner.drain_link_requests(
            _snapshot(list(NSODeviceManagement.objects.select_related("nso_instance"))),
            deadline=time.monotonic() - 1,
            rotation={},
        )
        self.assertEqual((result.requested, result.orphaned, result.retired, result.linked), (0, 0, 0, 0))
        after = {row.pk: NSODeviceManagement.objects.get(pk=row.pk).link_requested for row in rows}
        self.assertEqual(after, before)
        self.assertFalse(NSOLinkRetirement.objects.exists())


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

    def test_an_address_save_locks_the_row_before_the_device_as_a_link_claim_does(self):
        """An address save in a transaction locks the row before its device UPDATE, so a claim cannot deadlock it."""
        from dcim.models import Device
        from django.db import close_old_connections
        from ipam.models import IPAddress

        from netbox_nso_plugin.apply_state import lock_device_intent_transaction

        from ._outbox_case import wait_until_postgres_blocks

        device = make_device("addr-lock", address="192.0.2.70/32")
        row = manage(device, instance=self.instance, name="addr-lock-node")
        run_link(row.pk, deadline=deadline())
        address = IPAddress.objects.create(address="192.0.2.71/32")
        requested = NSODeviceManagement.objects.get(pk=row.pk).link_requested
        backend, outcome, connected = {}, {}, threading.Event()

        def save_address():
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    backend["pid"] = cursor.fetchone()[0]
                connected.set()
                # A NetBox edit request: the middleware runs the view in one transaction.
                with transaction.atomic():
                    saved = Device.objects.get(pk=device.pk)
                    saved.primary_ip4 = address
                    saved.save()
            except BaseException as exc:  # noqa: BLE001 (re-raised on the test thread)
                outcome["error"] = exc
            finally:
                connected.set()
                connection.close()

        worker = threading.Thread(target=save_address)
        with transaction.atomic():
            # The link claim's order: the device intent lock, the management row, then the device row.
            lock_device_intent_transaction(device.pk)
            list(NSODeviceManagement.objects.select_for_update(of=("self",)).filter(pk=row.pk))
            worker.start()
            self.addCleanup(worker.join, 60)
            self.assertTrue(connected.wait(30), "the address save never connected")
            wait_until_postgres_blocks(backend["pid"], "the address save", timeout=30)
            list(Device.objects.select_for_update(of=("self",)).filter(pk=device.pk))
        worker.join(60)
        self.assertFalse(worker.is_alive(), "the address save never finished")
        if "error" in outcome:
            raise outcome["error"]
        self.assertEqual(NSODeviceManagement.objects.get(pk=row.pk).link_requested, requested + 1)

    def test_two_address_saves_in_one_transaction_take_no_device_intent_lock(self):
        """Saves of a higher then a lower device id meet a footprint that takes the device locks in id order."""
        from dcim.models import Device
        from django.db import close_old_connections
        from ipam.models import IPAddress

        from netbox_nso_plugin.apply_state import lock_device_intent_transaction

        lower, higher = (make_device("addr-two", index, address=f"192.0.2.{80 + index}/32") for index in (1, 2))
        rows = [manage(device, instance=self.instance, name=f"addr-two-{device.pk}") for device in (lower, higher)]
        for row in rows:
            run_link(row.pk, deadline=deadline())
        addresses = {
            device.pk: IPAddress.objects.create(address=f"192.0.2.{90 + device.pk % 100}/32")
            for device in (lower, higher)
        }
        requested = {row.pk: NSODeviceManagement.objects.get(pk=row.pk).link_requested for row in rows}
        outcome = {}

        def save_both():
            close_old_connections()
            try:
                with transaction.atomic():
                    for device in (higher, lower):
                        saved = Device.objects.get(pk=device.pk)
                        saved.primary_ip4 = addresses[device.pk]
                        saved.save()
            except BaseException as exc:  # noqa: BLE001 (re-raised on the test thread)
                outcome["error"] = exc
            finally:
                connection.close()

        worker = threading.Thread(target=save_both)
        with transaction.atomic():
            # A footprint that names both devices takes their device intent locks in id order.
            lock_device_intent_transaction(lower.pk)
            worker.start()
            self.addCleanup(worker.join, 60)
            worker.join(30)
            self.assertFalse(worker.is_alive(), "the address saves waited for a device intent lock")
            lock_device_intent_transaction(higher.pk)
        worker.join(60)
        self.assertFalse(worker.is_alive(), "the address saves never finished")
        if "error" in outcome:
            raise outcome["error"]
        for row in rows:
            self.assertEqual(NSODeviceManagement.objects.get(pk=row.pk).link_requested, requested[row.pk] + 1)

    def test_a_row_created_after_the_save_locked_none_is_left_to_its_first_link(self):
        """A row committed between the save's row lock and its demand write: the save does not wait for it."""
        from dcim.models import Device
        from django.db import close_old_connections
        from django.db.models.signals import pre_save
        from ipam.models import IPAddress

        device = make_device("addr-new", address="192.0.2.100/32")
        address = IPAddress.objects.create(address="192.0.2.101/32")
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            saver = cursor.fetchone()[0]
        created, saved, outcome = threading.Event(), threading.Event(), {}

        def onboard_then_claim():
            close_old_connections()
            try:
                outcome["pk"] = manage(device, instance=self.instance, name="addr-new-node").pk
                with transaction.atomic():
                    # The new row's link claim: the management row, then the device row.
                    list(NSODeviceManagement.objects.select_for_update(of=("self",)).filter(pk=outcome["pk"]))
                    created.set()
                    limit = time.monotonic() + 30
                    while not saved.is_set() and time.monotonic() < limit:
                        with connection.cursor() as cursor:
                            cursor.execute(
                                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted)", [saver]
                            )
                            if cursor.fetchone()[0]:
                                break
                        time.sleep(0.01)
                    list(Device.objects.select_for_update(of=("self",)).filter(pk=device.pk))
            except BaseException as exc:  # noqa: BLE001 (re-raised on the test thread)
                outcome["error"] = exc
            finally:
                created.set()
                connection.close()

        worker = threading.Thread(target=onboard_then_claim)

        def onboard_during_the_save(sender, instance, **kwargs):
            if not worker.is_alive() and "pk" not in outcome:
                worker.start()
                self.addCleanup(worker.join, 60)
                self.assertTrue(created.wait(30), "the onboarding never committed")

        pre_save.connect(onboard_during_the_save, sender=Device, dispatch_uid="test_onboard_during_the_save")
        try:
            with transaction.atomic():
                saving = Device.objects.get(pk=device.pk)
                saving.primary_ip4 = address
                saving.save()
        finally:
            saved.set()
            pre_save.disconnect(sender=Device, dispatch_uid="test_onboard_during_the_save")
        worker.join(60)
        self.assertFalse(worker.is_alive(), "the claim never finished")
        if "error" in outcome:
            raise outcome["error"]
        self.assertTrue(NSODeviceManagement.objects.get(pk=outcome["pk"]).link_owed)

    def test_a_row_linked_after_the_save_locked_none_still_owes_the_saved_address(self):
        """A row created and linked with the old address before the device UPDATE owes a link for the new one."""
        from dcim.models import Device
        from django.db import close_old_connections
        from django.db.models.signals import pre_save
        from ipam.models import IPAddress

        device = make_device("addr-late", address="192.0.2.110/32")
        address = IPAddress.objects.create(address="192.0.2.111/32")
        outcome = {}

        def onboard_and_link():
            close_old_connections()
            try:
                row = manage(device, instance=self.instance, name="addr-late-node")
                run_link(row.pk, deadline=deadline())
                outcome["row"] = NSODeviceManagement.objects.get(pk=row.pk)
            except BaseException as exc:  # noqa: BLE001 (re-raised on the test thread)
                outcome["error"] = exc
            finally:
                connection.close()

        def onboard_during_the_save(sender, instance, **kwargs):
            if not outcome:
                worker = threading.Thread(target=onboard_and_link)
                worker.start()
                worker.join(60)

        pre_save.connect(onboard_during_the_save, sender=Device, dispatch_uid="test_link_during_the_save")
        try:
            with transaction.atomic():
                saving = Device.objects.get(pk=device.pk)
                saving.primary_ip4 = address
                saving.save()
        finally:
            pre_save.disconnect(sender=Device, dispatch_uid="test_link_during_the_save")
        if "error" in outcome:
            raise outcome["error"]
        self.assertTrue(outcome["row"].link_ready, "the first link served the old address")
        self.assertTrue(NSODeviceManagement.objects.get(pk=outcome["row"].pk).link_owed)

    def test_a_link_recorded_during_an_uncommitted_address_save_reads_the_saved_address(self):
        """The record compares the sent addresses under the device row lock, so it waits for the save."""
        from dcim.models import Device
        from django.db import close_old_connections
        from ipam.models import IPAddress

        device = make_device("addr-rec", address="192.0.2.120/32")
        row = manage(device, instance=self.instance, name="addr-rec-node")
        address = IPAddress.objects.create(address="192.0.2.121/32")
        held, outcome = threading.Event(), {}
        recorder = _backend_pid()

        def save_the_address_slowly():
            close_old_connections()
            try:
                with transaction.atomic():
                    Device.objects.filter(pk=device.pk).update(primary_ip4=address)
                    held.set()
                    outcome["recorder_waited"] = _waits_for_a_lock(recorder)
            except BaseException as exc:  # noqa: BLE001 (re-raised on the test thread)
                outcome["error"] = exc
            finally:
                held.set()
                connection.close()

        saver = threading.Thread(target=save_the_address_slowly)

        def save_during_the_request(method, path, body):
            if not saver.is_alive() and not held.is_set():
                saver.start()
                self.addCleanup(saver.join, 30)
                self.assertTrue(held.wait(30), "the address save never started")

        self.adapter.before_apply = save_during_the_request
        requested = NSODeviceManagement.objects.get(pk=row.pk).link_requested
        self.assertEqual(run_link(row.pk, deadline=deadline()), link_runner.LinkRun(LinkResult.LINKED, True))
        saver.join(30)
        if "error" in outcome:
            raise outcome["error"]
        self.assertTrue(outcome["recorder_waited"], "the record never waited for the address save")
        self.assertEqual(self.adapter.link_requests()[-1]["body"]["control"]["primary_ip"], "192.0.2.120")
        current = NSODeviceManagement.objects.get(pk=row.pk)
        self.assertEqual((current.link_served, current.link_requested), (requested, requested + 1))

    def test_a_link_recorded_during_an_uncommitted_new_oob_address_reads_it(self):
        """An out-of-band address created in the save's own transaction is read after the save commits."""
        from dcim.models import Device
        from django.db import close_old_connections
        from ipam.models import IPAddress

        device = make_device("addr-oob", address="192.0.2.130/32")
        row = manage(device, instance=self.instance, name="addr-oob-node")
        held, outcome = threading.Event(), {}
        recorder = _backend_pid()

        def add_an_oob_address_slowly():
            close_old_connections()
            try:
                with transaction.atomic():
                    oob = IPAddress.objects.create(address="198.51.100.130/32")
                    Device.objects.filter(pk=device.pk).update(oob_ip=oob)
                    held.set()
                    outcome["recorder_waited"] = _waits_for_a_lock(recorder)
            except BaseException as exc:  # noqa: BLE001 (re-raised on the test thread)
                outcome["error"] = exc
            finally:
                held.set()
                connection.close()

        saver = threading.Thread(target=add_an_oob_address_slowly)

        def save_during_the_request(method, path, body):
            if not saver.is_alive() and not held.is_set():
                saver.start()
                self.addCleanup(saver.join, 30)
                self.assertTrue(held.wait(30), "the address save never started")

        self.adapter.before_apply = save_during_the_request
        requested = NSODeviceManagement.objects.get(pk=row.pk).link_requested
        self.assertEqual(run_link(row.pk, deadline=deadline()), link_runner.LinkRun(LinkResult.LINKED, True))
        saver.join(30)
        if "error" in outcome:
            raise outcome["error"]
        self.assertTrue(outcome["recorder_waited"], "the record never waited for the address save")
        self.assertIsNone(self.adapter.link_requests()[-1]["body"]["control"]["oob_ip"])
        current = NSODeviceManagement.objects.get(pk=row.pk)
        self.assertEqual((current.link_served, current.link_requested), (requested, requested + 1))

    def test_a_partial_save_without_an_address_field_raises_no_demand(self):
        """A save that omits the changed address, or names only an unchanged one, raises no demand."""
        from ipam.models import IPAddress

        device = make_device("addr-part", address="192.0.2.140/32")
        row = manage(device, instance=self.instance, name="addr-part-node")
        run_link(row.pk, deadline=deadline())
        requested = NSODeviceManagement.objects.get(pk=row.pk).link_requested
        device.primary_ip4 = IPAddress.objects.create(address="192.0.2.141/32")
        device.name = "lk-addr-part-renamed"
        for fields in (["name"], ["oob_ip"]):
            with self.subTest(update_fields=fields), transaction.atomic():
                device.save(update_fields=fields)
        self.assertEqual(NSODeviceManagement.objects.get(pk=row.pk).link_requested, requested)

    def test_an_address_deleted_after_the_footprint_read_does_not_stop_the_tick(self):
        """The claim reads the footprint again when an address it read is deleted before its lock."""
        from dcim.models import Device
        from ipam.models import IPAddress

        from netbox_nso_plugin import management_lifecycle

        device = make_device("gone", address="192.0.2.60/32")
        row = manage(device, instance=self.instance, name="gone-node")
        real_footprint = management_lifecycle._control_footprint
        reads = []

        def footprint_then_delete(device_id):
            footprint = real_footprint(device_id)
            if not reads:
                # An operator clears and deletes the primary address after the footprint read.
                Device.objects.filter(pk=device_id).update(primary_ip4=None)
                IPAddress.objects.filter(pk=device.primary_ip4_id).delete()
            reads.append(device_id)
            return footprint

        with (
            patch.object(management_lifecycle, "_control_footprint", side_effect=footprint_then_delete),
            patch("netbox_nso_plugin.settlement.sweep_static_route_settlements", return_value=(0, 0)) as sweep,
        ):
            tick()
        sweep.assert_called_once()
        self.assertTrue(NSODeviceManagement.objects.get(pk=row.pk).link_ready)
        self.assertIsNone(self.adapter.link_requests()[-1]["body"]["control"]["primary_ip"])

    def peered_rows(self):
        """Return a row whose primary address another managed device renders as its iBGP peer, and that device's row."""
        from dcim.models import Device
        from django.contrib.contenttypes.models import ContentType
        from ipam.models import ASN, RIR
        from netbox_routing.models import BGPPeer, BGPRouter, BGPScope

        from netbox_nso_plugin.models import NSOBGPPeerState

        from ._ownership_case import acquire_overlay

        device = make_device("ibgp", address="192.0.2.80/32")
        row = manage(device, instance=self.instance, name="ibgp-node")
        neighbor = manage(make_device("ibgp", 2), instance=self.instance, name="ibgp-neighbor")
        rir = RIR.objects.create(name="Link private", slug="link-private")
        local_as = ASN.objects.create(asn=64540, rir=rir)
        router = BGPRouter.objects.create(
            assigned_object_type=ContentType.objects.get_for_model(Device),
            assigned_object_id=neighbor.device_id,
            asn=local_as,
            name="64540",
        )
        peer = BGPPeer.objects.create(
            scope=BGPScope.objects.create(router=router), peer=device.primary_ip4, remote_as=local_as, enabled=True
        )
        acquire_overlay(
            NSOBGPPeerState,
            management=neighbor,
            bgp_peer=peer,
            asn_str="64540",
            vrf_name="",
            peer_address_str="192.0.2.80",
            status="accepted",
        )
        return row, neighbor

    def test_a_management_address_that_another_device_peers_with_links(self):
        row, _neighbor = self.peered_rows()
        self.assertEqual(run_link(row.pk, deadline=deadline()).result, LinkResult.LINKED)
        self.assertEqual(self.adapter.link_requests()[-1]["body"]["control"]["primary_ip"], "192.0.2.80")

    def test_the_fast_path_does_not_wait_past_its_budget_for_a_held_peer_row(self):
        """The fast path runs in a web request, so its lock waits end at the attempt deadline; the pass links later."""
        from ._outbox_case import HeldRowLock

        row, neighbor = self.peered_rows()
        started = time.monotonic()
        with (
            HeldRowLock(neighbor),
            patch.object(link_runner, "LINK_ATTEMPT_BUDGET_SECONDS", 1),
            self.assertLogs("netbox_nso_plugin.link_runner", level="ERROR"),
        ):
            link_runner._fast_path(row.pk)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 10)
        self.assertTrue(NSODeviceManagement.objects.get(pk=row.pk).link_owed)
        tick()
        self.assertTrue(NSODeviceManagement.objects.get(pk=row.pk).link_ready)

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
