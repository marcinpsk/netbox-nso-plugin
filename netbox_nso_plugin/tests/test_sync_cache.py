# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""The cached mirror of the adapter's per-device last-sync state, and link reconciliation.

``NSODeviceManagement.last_sync_at``/``last_sync_status``/``degraded_surfaces`` are a copy of
the adapter's device row. The adapter refreshes its own side on a scheduler, so what these
tests answer is whether NetBox's copy tracks it *without* an operator opening a page — a device
onboarded and never visited showed a blank status forever, and rows last visited days ago
showed a stale "succeeded" for devices the adapter now reports as partial or never-synced.

Every adapter payload here is built by :func:`_adapter_row` FROM the management row it
describes, so logical identity (``nso_instance`` + ``nso_device_name`` + NetBox device) always
matches by construction. Hand-written payloads with a fixed id and someone else's identity are
exactly the mismatch the production code now refuses to trust.
"""

import unittest
from datetime import UTC, datetime
from unittest.mock import patch

from dcim.models import Device
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from netbox_nso_plugin.adapter_client import AdapterError
from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

from ._adapter_http import make_session
from ._outbox_case import in_thread
from .mixins import IntentPushResetMixin, _CascadeFlushMixin
from .test_django_views import ViewTestBase

_BASE_CFG = {
    "url": "http://adapter.local",
    "token": "test-token",
    "verify_tls": True,
    "ca_cert_path": None,
    "timeout": 30,
}

_SYNC_TS = "2026-07-28T15:14:10.002723Z"
_SYNCED_AT = datetime(2026, 7, 28, 15, 14, 10, 2723, tzinfo=UTC)

# A standalone adapter device row, for tests that only need an opaque payload.
_ANY_DEVICE = {
    "id": 619,
    "nso_instance": "nso-dev",
    "nso_device_name": "some-rtr",
    "netbox_device_id": 124,
    "last_sync_at": _SYNC_TS,
    "last_sync_status": "succeeded",
    "degraded_surfaces": None,
}


def _adapter_row(mgmt, **overrides):
    """Build the adapter's ``DeviceOut`` for *mgmt*, as ``GET /api/v1/devices`` serves it."""
    row = {
        "id": mgmt.adapter_device_id,
        "nso_instance": mgmt.nso_instance.adapter_instance_id,
        "nso_device_name": mgmt.nso_device_name,
        "netbox_device_id": mgmt.device_id,
        "last_sync_at": _SYNC_TS,
        "last_sync_status": "succeeded",
        "degraded_surfaces": None,
    }
    row.update(overrides)
    return row


def _stamp_verified_baselines(mgmt):
    """Give *mgmt* a verified delivery baseline on every scope, as a settled audit leaves it."""
    from netbox_nso_plugin import delivery
    from netbox_nso_plugin.models import NSOIntentRevision

    for scope in delivery.delivery_keys():
        NSOIntentRevision.objects.update_or_create(
            device=mgmt.device,
            scope=scope,
            defaults={
                "revision": 4,
                "verified_revision": 4,
                "verified_fingerprint": f"verified-{scope}",
                "verified_at": timezone.now(),
            },
        )


class TestListDevicesClient(unittest.TestCase):
    """adapter_client.list_devices() — the one bulk call the sweep is built on."""

    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_BASE_CFG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_calls_expected_endpoint_and_returns_payload(self, mock_session_cls, _cfg):
        from netbox_nso_plugin.adapter_client import list_devices

        session = make_session(json_data=[_ANY_DEVICE])
        mock_session_cls.return_value = session

        result = list_devices()

        args, _kwargs = session.request.call_args
        self.assertEqual(args[0], "GET")
        self.assertEqual(args[1], "http://adapter.local/api/v1/devices")
        self.assertEqual(result, [_ANY_DEVICE])


class _SyncCacheTestBase(TestCase):
    """Real NSODeviceManagement rows against a faked adapter device list."""

    @classmethod
    def setUpTestData(cls):
        cls.instance = NSOInstance.objects.create(name="cache", adapter_instance_id="cache-nso")

    def _mgmt(self, name, adapter_device_id, **kwargs):
        from .test_onboarding import _device

        return NSODeviceManagement.objects.create(
            device=_device(name),
            nso_instance=self.instance,
            nso_device_name=name,
            adapter_device_id=adapter_device_id,
            **kwargs,
        )


class TestInvalidateDeliveryBaselines(_SyncCacheTestBase):
    def test_a_partially_held_scope_set_locks_only_the_remaining_revisions(self):
        from netbox_nso_plugin import apply_state, delivery
        from netbox_nso_plugin.intent_state import MutationFootprint, mirror_transaction
        from netbox_nso_plugin.sync_cache import invalidate_delivery_baselines

        management = self._mgmt("cache-partial-baseline-lock", 618)
        _stamp_verified_baselines(management)
        scopes = tuple(delivery.delivery_keys())
        self.assertGreater(len(scopes), 1)
        held = min(scopes)
        unlocked = tuple(scope for scope in scopes if scope != held)

        with mirror_transaction(MutationFootprint.for_keys(((management.device_id, held),))):
            with patch(
                "netbox_nso_plugin.apply_state.lock_intent_revisions",
                wraps=apply_state.lock_intent_revisions,
            ) as lock_revisions:
                invalidate_delivery_baselines(management.device_id)

        lock_revisions.assert_called_once_with(management.device_id, unlocked)


class TestRefreshSyncCaches(_SyncCacheTestBase):
    """refresh_sync_caches(): mirror the adapter's last-sync state onto the NetBox rows."""

    def test_fills_a_row_that_was_never_visited(self):
        """A device onboarded but never opened gets its blank last-sync columns filled."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        mgmt = self._mgmt("cache-rtr", 619)
        self.assertIsNone(mgmt.last_sync_at)

        with patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[_adapter_row(mgmt)]):
            checked, updated = refresh_sync_caches(NSODeviceManagement.objects.all())

        self.assertEqual((checked, updated), (1, 1))
        mgmt.refresh_from_db()
        self.assertEqual(mgmt.last_sync_at, _SYNCED_AT)
        self.assertEqual(mgmt.last_sync_status, "succeeded")

    def test_overwrites_a_stale_succeeded_with_the_current_partial(self):
        """A row cached days ago as 'succeeded' tracks the adapter's current 'partial'."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        mgmt = self._mgmt(
            "cache-partial",
            620,
            last_sync_at=datetime(2026, 7, 18, 11, 50, 6, tzinfo=UTC),
            last_sync_status="succeeded",
        )
        payload = _adapter_row(mgmt, last_sync_status="partial", degraded_surfaces=["bgp", "ospf"])

        with patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[payload]):
            refresh_sync_caches(NSODeviceManagement.objects.all())

        mgmt.refresh_from_db()
        self.assertEqual(mgmt.last_sync_status, "partial")
        self.assertEqual(mgmt.degraded_surfaces, ["bgp", "ospf"])
        self.assertEqual(mgmt.last_sync_at, _SYNCED_AT)

    def test_clears_a_stale_timestamp_when_the_adapter_never_synced(self):
        """Adapter reports last_sync_at=None → the cached date is cleared, not kept.

        Keeping it left a device the adapter has never synced reading 'succeeded' with a
        ten-day-old date — a lie in the exact place an operator checks for freshness.
        """
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        mgmt = self._mgmt(
            "cache-never",
            621,
            last_sync_at=datetime(2026, 7, 18, 11, 50, 6, tzinfo=UTC),
            last_sync_status="succeeded",
        )
        payload = _adapter_row(mgmt, last_sync_at=None, last_sync_status=None)

        with patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[payload]):
            refresh_sync_caches(NSODeviceManagement.objects.all())

        mgmt.refresh_from_db()
        self.assertIsNone(mgmt.last_sync_at)
        self.assertEqual(mgmt.last_sync_status, "")

    def test_does_not_clear_a_link_error_on_an_older_successful_sync(self):
        """A fresh scope-push failure survives a refresh that reads an OLDER successful sync.

        The two fields are different axes: ``adapter_link_error`` is a plugin→adapter LINK
        failure, ``last_sync_status`` is the adapter→NSO DEVICE sync outcome, stamped whenever
        the adapter last synced. Retiring the error on a 'succeeded' that predates it erased the
        operator's only signal — and its "Retry adapter link" button — for a scope that never
        landed. The real clears are the successful push (signals) and the retry action.
        """
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        mgmt = self._mgmt("cache-link-err", 619)
        # Stage the error the way production writes it — .update() fires no signals, so the
        # row's own save can't clear it first.
        NSODeviceManagement.objects.filter(pk=mgmt.pk).update(adapter_link_error="Internal Server Error")

        with patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[_adapter_row(mgmt)]):
            refresh_sync_caches(NSODeviceManagement.objects.all())

        mgmt.refresh_from_db()
        self.assertEqual(mgmt.adapter_link_error, "Internal Server Error")
        self.assertEqual(mgmt.last_sync_status, "succeeded")  # the refresh did run

    def test_refuses_to_mirror_a_reused_id(self):
        """An id that now belongs to a DIFFERENT device must not have its status copied over.

        Adapter ids are per-install serials, so a rebuilt/restored adapter DB can hand id 619
        to another device. Trusting the bare number would show that device's sync state here —
        a wrong answer that looks perfectly healthy.
        """
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        mgmt = self._mgmt("cache-ours", 619, last_sync_status="")
        stranger = _adapter_row(mgmt, nso_device_name="somebody-else", netbox_device_id=mgmt.device_id + 999)

        with patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[stranger]):
            checked, updated = refresh_sync_caches(NSODeviceManagement.objects.all())

        self.assertEqual((checked, updated), (1, 0))
        mgmt.refresh_from_db()
        self.assertIsNone(mgmt.last_sync_at)  # nothing copied from the stranger
        self.assertEqual(mgmt.last_sync_status, "")

    def test_does_not_mirror_an_adapter_row_no_netbox_device_owns(self):
        """Only the device owned by the row's NetBox device serves it; a row without an owner asks for a link."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        from ._link_case import mark_link_served

        mgmt = mark_link_served(self._mgmt("cache-unlinked", 622), adapter_device_id=622, source_epoch=None)

        with patch(
            "netbox_nso_plugin.adapter_client.list_devices",
            return_value=[_adapter_row(mgmt, netbox_device_id=None)],
        ):
            checked, updated = refresh_sync_caches(NSODeviceManagement.objects.all())

        self.assertEqual((checked, updated), (1, 0))
        mgmt.refresh_from_db()
        self.assertEqual(mgmt.last_sync_status, "")
        self.assertTrue(mgmt.link_owed)

    def test_a_diverged_render_requests_a_link_and_writes_no_warning(self):
        """A render that proves the adapter device no longer serves the row asks for a link (#1930)."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        from ._link_case import mark_link_served

        mgmt = mark_link_served(
            self._mgmt("cache-flag-broken", 196, last_sync_status="succeeded"), adapter_device_id=196, source_epoch=None
        )

        with patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[]):
            refresh_sync_caches(NSODeviceManagement.objects.all())

        mgmt.refresh_from_db()
        self.assertEqual(mgmt.adapter_link_error, "")
        self.assertTrue(mgmt.link_owed)

    def test_does_not_flag_a_row_mid_rekey(self):
        """A rekey in flight reads as 'reused' by design — it is not a broken mapping."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        mgmt = self._mgmt("cache-rekeying", 196, last_sync_status="succeeded")
        NSODeviceManagement.objects.filter(pk=mgmt.pk).update(source_rekey_pending=True)

        with patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[]):
            refresh_sync_caches(NSODeviceManagement.objects.all())

        mgmt.refresh_from_db()
        self.assertEqual(mgmt.adapter_link_error, "")

    def test_refresh_sync_cache_refuses_a_foreign_payload_directly(self):
        """The per-device helper fails closed too — the device tab calls it with one payload.

        The tab fetches GET /devices/{stored id} and mirrors the result; a reused id would
        otherwise show another device's sync state on this device's page.
        """
        from netbox_nso_plugin.sync_cache import refresh_sync_cache

        mgmt = self._mgmt("cache-tab-foreign", 619)
        stranger = _adapter_row(mgmt, nso_device_name="somebody-else", netbox_device_id=mgmt.device_id + 999)

        changed = refresh_sync_cache(mgmt, stranger)

        self.assertEqual(changed, [])
        mgmt.refresh_from_db()
        self.assertIsNone(mgmt.last_sync_at)

    def test_leaves_a_row_the_adapter_does_not_report(self):
        """A managed row missing from the adapter payload keeps its cached values."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        mgmt = self._mgmt("cache-absent", 999, last_sync_at=_SYNCED_AT, last_sync_status="succeeded")
        other = self._mgmt("cache-other", 619)

        with patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[_adapter_row(other)]):
            checked, updated = refresh_sync_caches(NSODeviceManagement.objects.all())

        self.assertEqual(updated, 1)  # only the reported one
        mgmt.refresh_from_db()
        self.assertEqual(mgmt.last_sync_status, "succeeded")

    def test_skips_unmapped_rows_without_calling_the_adapter(self):
        """A row with no adapter_device_id is not a device the adapter knows — no call."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        self._mgmt("cache-unmapped", None)

        with patch("netbox_nso_plugin.adapter_client.list_devices") as bulk:
            checked, updated = refresh_sync_caches(NSODeviceManagement.objects.all())

        bulk.assert_not_called()
        self.assertEqual((checked, updated), (0, 0))

    def test_adapter_error_leaves_the_cache_untouched(self):
        """A transient adapter outage is swallowed; the mirror keeps its last known values."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        mgmt = self._mgmt("cache-down", 619, last_sync_at=_SYNCED_AT, last_sync_status="succeeded")

        with patch("netbox_nso_plugin.adapter_client.list_devices", side_effect=AdapterError("adapter down")):
            checked, updated = refresh_sync_caches(NSODeviceManagement.objects.all())

        self.assertEqual((checked, updated), (1, 0))
        mgmt.refresh_from_db()
        self.assertEqual(mgmt.last_sync_status, "succeeded")

    def test_one_bulk_call_for_many_rows(self):
        """The sweep is one adapter call regardless of fleet size (not one per device)."""
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        rows = [self._mgmt(f"cache-fleet-{i}", 700 + i) for i in range(5)]
        payload = [_adapter_row(m) for m in rows]

        with patch("netbox_nso_plugin.adapter_client.list_devices", return_value=payload) as bulk:
            checked, updated = refresh_sync_caches(NSODeviceManagement.objects.all())

        self.assertEqual(bulk.call_count, 1)
        self.assertEqual((checked, updated), (5, 5))


class TestRefreshSyncCacheConcurrency(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.instance = NSOInstance.objects.create(
            name="cache-race",
            adapter_instance_id="cache-race",
        )

    def _mgmt(self, name, adapter_device_id):
        from netbox_nso_plugin.intent_state import footprint_for_instance, intent_transaction

        from .test_onboarding import _device

        row = NSODeviceManagement(
            device=_device(name),
            nso_instance=self.instance,
            nso_device_name=name,
            adapter_device_id=adapter_device_id,
            link_served=1,
        )
        with intent_transaction(footprint_for_instance(row)):
            NSODeviceManagement.objects.bulk_create([row])
        return NSODeviceManagement.objects.get(pk=row.pk)

    def test_a_concurrent_edit_during_the_link_request_does_not_abort_the_cache_sweep(self):
        from netbox_nso_plugin import link_runner
        from netbox_nso_plugin.sync_cache import refresh_sync_caches

        first = self._mgmt("cache-race-first", 196)
        second = self._mgmt("cache-race-second", 197)
        real_request = link_runner.request_divergent_link
        edited = []

        def edit_then_request(management, **kwargs):
            if management.pk == first.pk and not edited:
                edited.append(True)
                in_thread(lambda: NSODeviceManagement.objects.filter(pk=first.pk).update(last_sync_status="concurrent"))
            return real_request(management, **kwargs)

        errors = []
        with (
            patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[]),
            patch.object(link_runner, "request_divergent_link", side_effect=edit_then_request),
        ):
            try:
                result = refresh_sync_caches(NSODeviceManagement.objects.order_by("-pk"))
            except Exception as exc:  # noqa: BLE001 (the assertion reports the aborted sweep)
                errors.append(exc)
                result = None

        self.assertEqual(errors, [], f"the cache sweep raised {errors!r}")
        self.assertEqual(result, (2, 0))
        self.assertEqual(edited, [True], "the concurrent edit did not run")
        first.refresh_from_db()
        second.refresh_from_db()
        # The request writes its own fields under the row lock, so the concurrent edit stands beside it.
        self.assertEqual(first.last_sync_status, "concurrent")
        self.assertTrue(first.link_owed)
        self.assertTrue(second.link_owed)

    def test_stale_error_mirror_is_not_reported_as_updated(self):
        from netbox_nso_plugin.renderer_writer import RendererMutationPlan
        from netbox_nso_plugin.sync_cache import refresh_sync_cache, refresh_sync_caches

        mgmt = self._mgmt("cache-race-skipped", 198)
        adapter_device = _adapter_row(mgmt)
        original_build = RendererMutationPlan.build
        concurrent_updates = 0

        def build_then_stale(*args, **kwargs):
            nonlocal concurrent_updates
            plan = original_build(*args, **kwargs)
            concurrent_updates += 1
            in_thread(
                lambda: NSODeviceManagement.objects.filter(pk=mgmt.pk).update(
                    last_sync_status=f"concurrent-{concurrent_updates}"
                )
            )
            return plan

        snapshot = ([mgmt], {mgmt.adapter_device_id: adapter_device}, {mgmt.device_id: [adapter_device]})
        with patch.object(RendererMutationPlan, "build", side_effect=build_then_stale):
            changed = refresh_sync_cache(mgmt, adapter_device)
            self.assertEqual(mgmt.last_sync_status, "concurrent-1")
            mgmt.refresh_from_db()
            sweep_result = refresh_sync_caches([mgmt], snapshot=snapshot)

        self.assertEqual(changed, [])
        self.assertEqual(sweep_result, (1, 0))
        mgmt.refresh_from_db()
        self.assertEqual(mgmt.last_sync_status, "concurrent-2")


class TestRefreshSyncCacheJob(_SyncCacheTestBase):
    """The periodic system job — the refresh that needs nobody looking at a page."""

    def test_registered_as_a_system_job(self):
        """The job is registered so NetBox schedules it without operator action."""
        from netbox.registry import registry

        from netbox_nso_plugin.jobs import SYNC_CACHE_REFRESH_MINUTES, RefreshDeviceSyncCacheJob

        self.assertIn(RefreshDeviceSyncCacheJob, registry["system_jobs"])
        self.assertEqual(registry["system_jobs"][RefreshDeviceSyncCacheJob]["interval"], 5)
        self.assertEqual(SYNC_CACHE_REFRESH_MINUTES, 5)

    def _job(self):
        from uuid import uuid4

        from core.models import Job

        from netbox_nso_plugin.jobs import RefreshDeviceSyncCacheJob

        return RefreshDeviceSyncCacheJob(Job.objects.create(name=RefreshDeviceSyncCacheJob.name, job_id=uuid4()))

    def test_job_run_refreshes_every_managed_row(self):
        """Running the real JobRunner fills the mirror with no page open anywhere."""
        mgmt = self._mgmt("cache-job-rtr", 619)

        with patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[_adapter_row(mgmt)]):
            self._job().run()

        mgmt.refresh_from_db()
        self.assertEqual(mgmt.last_sync_at, _SYNCED_AT)
        self.assertEqual(mgmt.last_sync_status, "succeeded")

    def test_the_summary_reports_how_long_the_settlement_sweep_took(self):
        """The sweep is the one pass whose cost grows with the fleet, so the tick times it."""
        mgmt = self._mgmt("cache-job-timed", 621)

        with (
            patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[_adapter_row(mgmt)]),
            self.assertLogs("netbox_nso_plugin.jobs", level="INFO") as logs,
        ):
            self._job().run()

        summary = [line for line in logs.output if "settlement polled" in line]
        self.assertEqual(len(summary), 1, logs.output)
        self.assertRegex(summary[0], r"settlement sweep \d+\.\d+s")

    def test_job_run_shares_one_snapshot_with_the_link_pass(self):
        """The link pass requests a link for a row whose adapter device diverged, from the mirror's snapshot."""
        from ._link_case import mark_link_served

        mgmt = mark_link_served(self._mgmt("cache-job-dangling", 196), adapter_device_id=196)
        known = mark_link_served(self._mgmt("cache-job-known", 619), adapter_device_id=619)
        self.assertFalse(mgmt.link_owed)

        with (
            patch(
                "netbox_nso_plugin.adapter_client.list_devices", return_value=[_adapter_row(known, source_epoch=1)]
            ) as bulk,
            patch("netbox_nso_plugin.link_runner.run_link") as run_link,
        ):
            self._job().run()

        # Both passes share ONE snapshot — a second call could disagree with the first.
        self.assertEqual(bulk.call_count, 1)
        mgmt.refresh_from_db()
        self.assertTrue(mgmt.link_owed)
        self.assertIn(mgmt.pk, [call.args[0] for call in run_link.call_args_list])


class TestDashboardRefreshesOnRender(ViewTestBase):
    """The onboarding dashboard shows current values, not whatever was last cached."""

    def _mgmt_row(self, **fields):
        from ._link_case import mark_link_served

        NSODeviceManagement.objects.filter(pk=self.mgmt.pk).update(**fields)
        # A served link, so the badge shows the sync status rather than the pending link.
        return mark_link_served(self.mgmt, source_epoch=None)

    def _dashboard(self):
        return self.client.get(reverse("plugins:netbox_nso_plugin:onboarding_dashboard"))

    @patch("netbox_nso_plugin.adapter_client.get_neds", return_value=[])
    @patch("netbox_nso_plugin.adapter_client.list_instance_devices", return_value=[])
    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_BASE_CFG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_render_refreshes_a_never_visited_row(self, mock_session_cls, _cfg, _list, _neds):
        """GET on the dashboard mirrors the adapter's state onto a row nobody has opened.

        Drives the whole path — view → adapter_client → real requests plumbing → model —
        with only the network send faked, so the rendered page and the DB row are both real.
        """
        mgmt = self._mgmt_row(adapter_device_id=619)
        self.assertIsNone(mgmt.last_sync_at)

        mock_session_cls.return_value = make_session(json_data=[_adapter_row(mgmt)])

        response = self._dashboard()

        self.assertEqual(response.status_code, 200)
        mgmt.refresh_from_db()
        self.assertEqual(mgmt.last_sync_at, _SYNCED_AT)
        self.assertEqual(mgmt.last_sync_status, "succeeded")
        self.assertContains(response, "succeeded")

    @patch("netbox_nso_plugin.adapter_client.get_neds", return_value=[])
    @patch("netbox_nso_plugin.adapter_client.list_instance_devices", return_value=[])
    @patch("netbox_nso_plugin.adapter_client.list_devices", side_effect=RuntimeError("boom"))
    def test_render_survives_a_broken_refresh(self, _bulk, _list, _neds):
        """A refresh that blows up must never 500 the dashboard — it is a display nicety."""
        mgmt = self._mgmt_row(adapter_device_id=619, last_sync_status="succeeded")

        response = self._dashboard()

        self.assertEqual(response.status_code, 200)
        mgmt.refresh_from_db()
        self.assertEqual(mgmt.last_sync_status, "succeeded")

    @patch("netbox_nso_plugin.adapter_client.get_neds", return_value=[])
    @patch("netbox_nso_plugin.adapter_client.list_instance_devices", return_value=[])
    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_BASE_CFG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_render_replaces_a_stale_succeeded_badge_with_partial(self, mock_session_cls, _cfg, _list, _neds):
        """The dashboard stops showing a days-old 'succeeded' for a now-degraded device."""
        mgmt = self._mgmt_row(adapter_device_id=619, last_sync_status="succeeded")
        payload = _adapter_row(mgmt, last_sync_status="partial", degraded_surfaces=["bgp", "ospf"])
        mock_session_cls.return_value = make_session(json_data=[payload])

        response = self._dashboard()

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("partial", html)
        self.assertIn("bgp, ospf", html)

    @patch("netbox_nso_plugin.adapter_client.get_neds", return_value=[])
    @patch("netbox_nso_plugin.adapter_client.list_instance_devices", return_value=[])
    @patch("netbox_nso_plugin.adapter_client.list_devices")
    def test_render_skips_the_adapter_when_nothing_is_mapped(self, bulk, _list, _neds):
        """No mapped rows → no bulk call (the fixture row has no adapter_device_id)."""
        response = self._dashboard()

        self.assertEqual(response.status_code, 200)
        bulk.assert_not_called()

    @patch("netbox_nso_plugin.adapter_client.get_neds", return_value=[])
    @patch("netbox_nso_plugin.adapter_client.list_instance_devices", return_value=[])
    @patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[])
    def test_dashboard_shows_an_adapter_link_error(self, _bulk, _list, _neds):
        """A broken link is visible on the dashboard, not only on the device tab.

        Without this the row keeps rendering its last good 'succeeded' — the exact stale-green
        lie this whole change exists to remove — while the only warning sits one page away.
        """
        self._mgmt_row(adapter_device_id=None, last_sync_status="succeeded", adapter_link_error="Device not found")

        response = self._dashboard()

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Device not found", html)
        self.assertNotIn('<span class="badge text-bg-success">succeeded</span>', html)


class TestManagedListRefreshesOnRender(ViewTestBase):
    """The managed-devices list keeps refreshing — now through the same bulk sweep."""

    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_BASE_CFG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_list_render_refreshes_rows(self, mock_session_cls, _cfg):
        NSODeviceManagement.objects.filter(pk=self.mgmt.pk).update(adapter_device_id=619)
        self.mgmt.refresh_from_db()

        mock_session_cls.return_value = make_session(json_data=[_adapter_row(self.mgmt)])

        response = self.client.get(reverse("plugins:netbox_nso_plugin:nsodevicemanagement_list"))

        self.assertEqual(response.status_code, 200)
        self.mgmt.refresh_from_db()
        self.assertEqual(self.mgmt.last_sync_at, _SYNCED_AT)
        self.assertEqual(self.mgmt.last_sync_status, "succeeded")

    @patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[])
    def test_list_shows_an_adapter_link_error(self, _bulk):
        """The managed list surfaces a broken link instead of a stale green badge."""
        NSODeviceManagement.objects.filter(pk=self.mgmt.pk).update(
            adapter_device_id=None, last_sync_status="succeeded", adapter_link_error="Device not found"
        )

        response = self.client.get(reverse("plugins:netbox_nso_plugin:nsodevicemanagement_list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Device not found")


class TestDeviceTabStillRefreshes(ViewTestBase):
    """The device NSO tab keeps its own per-device refresh (it already has the payload)."""

    @patch("netbox_nso_plugin.adapter_client.get_device")
    def test_tab_render_refreshes_the_row(self, get_device):
        NSODeviceManagement.objects.filter(pk=self.mgmt.pk).update(adapter_device_id=619)
        self.mgmt.refresh_from_db()
        get_device.return_value = _adapter_row(self.mgmt)

        device = Device.objects.get(pk=self.device.pk)
        response = self.client.get(f"/dcim/devices/{device.pk}/nso/")

        self.assertEqual(response.status_code, 200)
        self.mgmt.refresh_from_db()
        self.assertEqual(self.mgmt.last_sync_at, _SYNCED_AT)
        self.assertEqual(self.mgmt.last_sync_status, "succeeded")
