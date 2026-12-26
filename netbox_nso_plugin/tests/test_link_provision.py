# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930: provision attempts under the link fences (rules A-E, acceptance 3 and 6).

Provisioning runs through ``onboard_candidate`` and the tombstone sweep, the link through the
periodic job; the adapter is the transport double, which maps the NetBox device under the
attempt's key exactly when its provision job reaches the mapping step.
"""

from __future__ import annotations

import threading
import time
from unittest.mock import patch

from django.db import IntegrityError, transaction
from django.test import TransactionTestCase
from utilities.exceptions import PermissionsViolation

from netbox_nso_plugin import link_runner
from netbox_nso_plugin.jobs import RefreshDeviceSyncCacheJob
from netbox_nso_plugin.link_runner import LinkResult, run_link
from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance, NSOLinkRetirement, NSOProvisionTombstone
from netbox_nso_plugin.onboarding import RETIREMENT_PENDING_MESSAGE, onboard_candidate
from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

from ._link_adapter import LinkAdapter
from ._link_case import Worker, deadline, make_instance, manage
from .mixins import IntentPushResetMixin, _CascadeFlushMixin
from .test_onboarding import _device

NED = "cisco-ios-cli-6.114:cisco-ios-cli-6.114"


def tick():
    RefreshDeviceSyncCacheJob._run(time.monotonic() + 200, {}, {}, {}, {})


class _ProvisionCase(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.adapter = LinkAdapter().install(self)
        self.instance = make_instance()
        self.anchor = manage(_device("prov-anchor"), instance=self.instance, name="prov-anchor")
        run_link(self.anchor.pk, deadline=deadline())
        self.device = _device("prov-node", ip="198.51.100.7/32")

    def provision(self, device=None):
        result = onboard_candidate(device or self.device, self.instance, ned_id=NED)
        self.assertTrue(result["ok"], result)
        return NSOProvisionTombstone.objects.get(netbox_device_id=(device or self.device).pk, state="open")

    def complete(self, tombstone):
        sweep_provision_tombstones(tombstone.provision_attempt_id)

    def provision_requests(self):
        return [request for request in self.adapter.requests if request["path"] == "/api/v1/devices/provision"]


class TestProvisionInstanceIdentity(_ProvisionCase):
    """F3: the adapter instance id stays fixed from attempt creation to the management row."""

    def setUp(self):
        super().setUp()
        self.fresh = make_instance("fresh")
        self.adapter.instances.add("fresh")

    def test_an_instance_id_change_during_the_post_is_refused(self):
        entered, release = threading.Event(), threading.Event()
        real = self.adapter._provision

        def held(body):
            entered.set()
            assert release.wait(30), "the held provision was never released"
            return real(body)

        self.adapter._provision = held
        worker = Worker(lambda: onboard_candidate(self.device, self.fresh, ned_id=NED)).start(self, release=(release,))
        assert entered.wait(15), "the provision never reached the adapter"
        try:
            with self.assertRaises(IntegrityError), transaction.atomic():
                NSOInstance.objects.filter(pk=self.fresh.pk).update(adapter_instance_id="corrected")
        finally:
            release.set()
        self.assertTrue(worker.wait_result()["ok"])
        tombstone = NSOProvisionTombstone.objects.get(netbox_device_id=self.device.pk)
        row = NSODeviceManagement.objects.select_related("nso_instance").get(device=self.device)
        self.assertEqual(row.nso_instance.adapter_instance_id, tombstone.nso_instance)
        self.assertEqual(tombstone.nso_instance, "fresh")

    def test_an_instance_id_changed_before_the_attempt_is_refused(self):
        stale = NSOInstance.objects.get(pk=self.fresh.pk)
        NSOInstance.objects.filter(pk=self.fresh.pk).update(adapter_instance_id="corrected")
        result = onboard_candidate(self.device, stale, ned_id=NED)
        self.assertFalse(result["ok"])
        self.assertIn("instance id", result["error"])
        self.assertFalse(NSOProvisionTombstone.objects.filter(netbox_device_id=self.device.pk).exists())
        self.assertEqual(self.provision_requests(), [])


class TestProvisionFence(_ProvisionCase):
    def test_the_attempt_maps_under_its_own_sequence_and_the_first_bind_takes_the_key(self):
        tombstone = self.provision()
        [request] = self.provision_requests()
        self.assertEqual(request["body"]["netbox_device_id"], self.device.pk)
        self.assertEqual(request["body"]["link_seq"], tombstone.link_seq)
        attempt_key = {"kind": "provision", "provision_attempt_id": str(tombstone.provision_attempt_id)}
        self.assertEqual(self.adapter.links[self.device.pk]["key"], attempt_key)
        row = NSODeviceManagement.objects.get(device=self.device)
        self.assertEqual(row.provision_attempt_id, tombstone.provision_attempt_id)
        self.assertEqual(run_link(row.pk, deadline=deadline()).result, LinkResult.PROVISIONING)

        self.complete(tombstone)
        tick()

        row.refresh_from_db()
        self.assertTrue(row.link_ready)
        self.assertEqual(self.adapter.links[self.device.pk]["key"], {"kind": "management", "management_key": row.pk})
        self.assertEqual(len(self.adapter.owned(self.device.pk)), 1)

    def test_a_retried_attempt_resends_its_sequence(self):
        """Acceptance 3, interleaving 4: a re-queued attempt replays under the same sequence."""
        from netbox_nso_plugin import adapter_client

        tombstone = self.provision()
        adapter_client.provision_device(**tombstone.canonical_request)
        first, second = self.provision_requests()
        self.assertEqual(first["body"]["link_seq"], second["body"]["link_seq"])
        self.complete(tombstone)
        self.assertEqual(NSODeviceManagement.objects.get(device=self.device).onboard_status, "")

    def test_a_provision_waits_for_a_pending_retirement_of_the_device(self):
        """Acceptance 3, interleaving 5: refused with a message, then admitted after the retirement."""
        row = manage(self.device, instance=self.instance, name="prov-node")
        run_link(row.pk, deadline=deadline())
        NSODeviceManagement.objects.get(pk=row.pk).delete()

        refused = onboard_candidate(self.device, self.instance, ned_id=NED)

        self.assertFalse(refused["ok"])
        self.assertEqual(refused["error"]["message"], RETIREMENT_PENDING_MESSAGE)
        self.assertEqual(refused["_http_status"], 409)
        self.assertFalse(NSOProvisionTombstone.objects.filter(netbox_device_id=self.device.pk).exists())
        tick()
        self.assertFalse(NSOLinkRetirement.objects.exists())
        tombstone = self.provision()
        retirement_seq = max(request["headers"]["X-Link-Seq"] for request in self.adapter.link_requests("DELETE"))
        self.assertGreater(tombstone.link_seq, int(retirement_seq))

    def test_a_delayed_bind_of_a_deleted_row_across_provisioning(self):
        """Interleaving 3: the delayed bind lands, its retirement removes it, then the provision maps fresh."""
        row = manage(self.device, instance=self.instance, name="prov-node")

        def delete_during_the_request():
            NSODeviceManagement.objects.filter(pk=row.pk).delete()

        armed = {"on": True}

        def hook(method, path, body):
            if armed["on"] and method == "PUT":
                armed["on"] = False
                delete_during_the_request()

        self.adapter.before_apply = hook
        self.assertEqual(run_link(row.pk, deadline=deadline()).result, LinkResult.LINKED)
        self.assertEqual(len(self.adapter.owned(self.device.pk)), 1, "the delayed bind landed")
        self.assertFalse(onboard_candidate(self.device, self.instance, ned_id=NED)["ok"])
        tick()
        self.assertEqual(self.adapter.owned(self.device.pk), [])
        tombstone = self.provision()
        self.complete(tombstone)
        tick()
        self.assertEqual(len(self.adapter.owned(self.device.pk)), 1)

    def test_a_permission_denial_after_the_post_leaves_no_adapter_device(self):
        """Interleaving 6: no row; the open tombstone shields N; the sweep offboards the attempt's device."""
        with patch(
            "netbox_nso_plugin.native_authorization.require_operator_add", side_effect=PermissionsViolation("no")
        ):
            result = onboard_candidate(self.device, self.instance, ned_id=NED)
        self.assertTrue(result.get("permission_denied"))
        self.assertFalse(NSODeviceManagement.objects.filter(device=self.device).exists())
        tombstone = NSOProvisionTombstone.objects.get(netbox_device_id=self.device.pk)
        self.assertEqual(len(self.adapter.owned(self.device.pk)), 1)
        tick()
        self.assertEqual(len(self.adapter.owned(self.device.pk)), 1, "open: the orphan pass excludes N")
        self.complete(tombstone)
        tick()
        self.assertEqual(self.adapter.owned(self.device.pk), [])
        tombstone.refresh_from_db()
        self.assertEqual(tombstone.state, "closed")


class TestProvisionedDelete(_ProvisionCase):
    """Acceptance 6: deleting a provisioned row leaves no adapter device for N after two passes."""

    def _provisioned_row(self):
        tombstone = self.provision()
        self.complete(tombstone)
        return NSODeviceManagement.objects.get(device=self.device)

    def assertGoneAfterTwoPasses(self):  # noqa: N802
        tick()
        tick()
        self.assertEqual(self.adapter.owned(self.device.pk), [])

    def test_delete_before_the_first_bind(self):
        row = self._provisioned_row()
        NSODeviceManagement.objects.get(pk=row.pk).delete()
        self.assertGoneAfterTwoPasses()

    def test_delete_after_the_first_bind(self):
        row = self._provisioned_row()
        self.assertEqual(run_link(row.pk, deadline=deadline()).result, LinkResult.LINKED)
        NSODeviceManagement.objects.get(pk=row.pk).delete()
        self.assertGoneAfterTwoPasses()

    def test_delete_while_the_first_bind_is_in_flight(self):
        """Interleaving 18."""
        row = self._provisioned_row()
        armed = {"on": True}

        def hook(method, path, body):
            if armed["on"] and method == "PUT":
                armed["on"] = False
                NSODeviceManagement.objects.filter(pk=row.pk).delete()

        self.adapter.before_apply = hook
        run_link(row.pk, deadline=deadline())
        self.assertGoneAfterTwoPasses()

    def test_a_refused_first_bind_then_a_delete_removes_the_provisioned_device(self):
        """Interleaving 19, acceptance 6: the refused bind keeps the attempt key; the retirement expects it."""
        row = self._provisioned_row()
        self.adapter.add_device(netbox_device_id=999123, nso_instance="inst", nso_device_name="claimed-elsewhere")
        NSODeviceManagement.objects.filter(pk=row.pk).update(nso_device_name="claimed-elsewhere")
        self.assertEqual(run_link(row.pk, deadline=deadline()).result, LinkResult.REFUSED)
        self.assertEqual(self.adapter.links[self.device.pk]["key"]["kind"], "provision")
        NSODeviceManagement.objects.get(pk=row.pk).delete()
        self.assertGoneAfterTwoPasses()

    def test_delete_during_provisioning_before_and_after_the_mapping(self):
        """Interleaving 20."""
        for mapped_first in (False, True):
            with self.subTest(mapped_first=mapped_first):
                device = _device(f"prov-del-{mapped_first}", ip=f"198.51.100.{20 + int(mapped_first)}/32")
                self.adapter.hold_provisions = True
                tombstone = self.provision(device)
                if mapped_first:
                    self.adapter.complete_provision(tombstone.provision_attempt_id)
                NSODeviceManagement.objects.get(device=device).delete()
                tick()
                if not mapped_first:
                    self.adapter.complete_provision(tombstone.provision_attempt_id)
                self.complete(tombstone)
                tick()
                tick()
                self.assertEqual(self.adapter.owned(device.pk), [])


class TestFreedIdentity(_ProvisionCase):
    def test_a_collected_orphan_frees_a_waiting_rows_identity(self):
        """Interleaving 23: a terminal tombstone with offboard_error is no shield; the refusal clears."""
        orphan = _device("prov-orphan")
        tombstone = NSOProvisionTombstone.objects.create(
            netbox_device_id=orphan.pk,
            nso_instance="inst",
            nso_device_name="shared-name",
            canonical_request={},
            state="terminal",
            offboard_error="The adapter offboard request failed.",
        )
        key = {"kind": "provision", "provision_attempt_id": str(tombstone.provision_attempt_id)}
        self.adapter.add_device(
            netbox_device_id=orphan.pk, nso_instance="inst", nso_device_name="shared-name", key=key, seq=1
        )
        waiting = manage(self.device, instance=self.instance, name="shared-name")
        self.assertEqual(run_link(waiting.pk, deadline=deadline()).result, LinkResult.REFUSED)
        self.assertIsNotNone(NSODeviceManagement.objects.get(pk=waiting.pk).link_retry_at)

        tick()

        self.assertEqual(self.adapter.owned(orphan.pk), [])
        waiting.refresh_from_db()
        self.assertTrue(waiting.link_ready, "the freed identity let the waiting row link in the same pass")


class TestTombstoneLockOrder(_ProvisionCase):
    """Acceptance 7: no transaction that locks a tombstone takes L4 after it (the conftest runtime check)."""

    def test_creation_submit_and_sweep_take_the_device_lock_first(self):
        tombstone = self.provision()
        self.complete(tombstone)
        tombstone.refresh_from_db()
        self.assertEqual(tombstone.state, "closed")
        with patch.object(link_runner, "MAX_LINK_RUNS_PER_RUN", 0):
            tick()
