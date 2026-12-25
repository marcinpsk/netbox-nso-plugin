# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""Tests for the signal handlers in signals.py.

Every handler is driven against real Django model rows — a real device + interface +
NSODeviceManagement / NSOInterfaceState — so the handlers' own ORM queries and updates
are exercised for real. Only the adapter_client HTTP functions are patched, since those
are the genuine external boundary. (Earlier revisions called the handlers with MagicMock'd
instances plus a sys.modules-injected fake `models` module, which bypassed exactly those
queries — e.g. the OWNED-states filter — and so could not catch a regression in them.)
"""

import copy
import threading
import unittest
from unittest.mock import patch

from django.db import connections, transaction
from django.test import RequestFactory, TestCase, TransactionTestCase
from django.utils import timezone

from netbox_nso_plugin.ownership_grants import OwnershipGrant

from ._candidate_render_case import ACCEPTED_AT
from ._link_case import mark_link_served
from ._outbox_case import (
    content_bulk_update,
)
from ._ownership_case import acquire_bgp_router, acquire_overlay, save_overlay_fixture
from .mixins import IntentPushDeliveryMixin, IntentPushResetMixin, _CascadeFlushMixin

_MOD = "netbox_nso_plugin.adapter_client"


def _bulk_create_management_without_signals(rows):
    """Insert management rows without signals; a row with an adapter id starts from a served link."""
    from netbox_nso_plugin.intent_state import MutationFootprint, footprint_for_instance, intent_transaction

    rows = tuple(rows)
    for row in rows:
        if row.adapter_device_id is not None:
            row.link_served = row.link_requested
    footprint = MutationFootprint.merge(*(footprint_for_instance(row) for row in rows))
    with intent_transaction(footprint):
        type(rows[0]).objects.bulk_create(rows)


def _invoke_push_intent_on_accept(state):
    from datetime import timedelta

    from netbox_nso_plugin.renderer_writer import (
        RendererMutationPlan,
        planned_save,
        renderer_mirror_writes,
        renderer_writes,
    )

    candidate = copy.copy(state)
    candidate.accepted_at = (candidate.accepted_at or timezone.now()) + timedelta(microseconds=1)
    fields = ("accepted_at",)
    plan = RendererMutationPlan.build(
        grant=OwnershipGrant("create"), saves=(planned_save(candidate, update_fields=fields),)
    )
    mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
    with mutation as writer:
        writer.save(candidate, update_fields=fields)


def _invoke_interface_edit(interface):
    from netbox_nso_plugin.intent_state import footprint_for_instance, intent_transaction
    from netbox_nso_plugin.signals import _push_intent_on_interface_edit

    with intent_transaction(footprint_for_instance(interface)):
        _push_intent_on_interface_edit(None, interface, created=False)


class _SignalDBBase(IntentPushDeliveryMixin, TestCase):
    """Shared real-DB fixture for the signal-handler tests.

    These handlers read and update the real overlay models (NSODeviceManagement /
    NSOInterfaceState), and ``push_intent_on_accept`` queries
    ``NSOInterfaceState.objects.filter(…).select_related(…)``, so they are driven against
    real rows, not a MagicMock'd ORM. Only the adapter_client HTTP functions are patched:
    those are the genuine external boundary.
    """

    @classmethod
    def setUpTestData(cls):
        from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, Site

        from netbox_nso_plugin.models import NSOInstance

        mfg = Manufacturer.objects.create(name="SigMfg", slug="sigmfg")
        dt = DeviceType.objects.create(manufacturer=mfg, model="SigDev", slug="sigdev")
        role = DeviceRole.objects.create(name="SigRole", slug="sigrole")
        site = Site.objects.create(name="SigSite", slug="sigsite")
        cls.device = Device.objects.create(name="core-rtr-01", device_type=dt, role=role, site=site)
        cls.iface = Interface.objects.create(
            device=cls.device, name="GigabitEthernet0/0", type="1000base-t", description="uplink", enabled=True
        )
        cls.nso_instance = NSOInstance.objects.create(name="nso-prod", adapter_instance_id="nso-prod")

    def _make_mgmt(
        self,
        *,
        adapter_device_id=None,
        manage_description=True,
        manage_enabled=False,
        auto_apply=False,
        sync_before_apply=True,
    ):
        """Create a real NSODeviceManagement row without firing its signals, with a served link."""
        from netbox_nso_plugin.models import NSODeviceManagement

        _bulk_create_management_without_signals(
            [
                NSODeviceManagement(
                    device=self.device,
                    nso_instance=self.nso_instance,
                    nso_device_name="core-rtr-01",
                    adapter_device_id=adapter_device_id,
                    manage_description=manage_description,
                    manage_enabled=manage_enabled,
                    auto_apply=auto_apply,
                    sync_before_apply=sync_before_apply,
                    custom_field_data={},
                )
            ]
        )
        return NSODeviceManagement.objects.get(device=self.device)

    def _second_managed_device(self):
        from dcim.models import Device

        from netbox_nso_plugin.models import NSODeviceManagement

        other = Device.objects.create(
            name="core-rtr-02",
            device_type=self.device.device_type,
            role=self.device.role,
            site=self.device.site,
        )
        _bulk_create_management_without_signals(
            [
                NSODeviceManagement(
                    device=other,
                    nso_instance=self.nso_instance,
                    nso_device_name="core-rtr-02",
                    adapter_device_id=43,
                    manage_description=True,
                    manage_enabled=False,
                    auto_apply=False,
                    sync_before_apply=True,
                    custom_field_data={},
                )
            ]
        )
        return other

    def _accepted_state(self, interface, attribute, *, nso_value=""):
        """Create an OWNED (accepted_at-set) NSOInterfaceState without firing the push signal.

        Created as ``imported`` then promoted via a queryset ``update`` (no post_save), so
        the test drives push_intent_on_accept explicitly. The returned in-memory object has
        the accepted markers set to match the row.
        """
        from netbox_nso_plugin.models import NSOInterfaceState

        now = timezone.now()
        state = NSOInterfaceState.objects.create(
            interface=interface, attribute=attribute, status="imported", nso_value=nso_value
        )
        content_bulk_update(state, status="accepted", accepted_at=now)
        state.status = "accepted"
        state.accepted_at = now
        return state


class TestUntrackedNativeDeleteIsNoOp(_SignalDBBase):
    def test_untracked_isis_flex_algo_delete_changes_nothing(self):
        from netbox_routing.models import ISISFlexAlgo, ISISInstance

        from netbox_nso_plugin.models import NSOIntentOutboxEntry, NSOIntentRevision

        instance = ISISInstance.objects.create(device=self.device, process_tag="CORE")
        flex_algo = ISISFlexAlgo.objects.create(instance=instance, algo_id=130)
        self._make_mgmt(adapter_device_id=42)
        revision, _ = NSOIntentRevision.objects.get_or_create(device=self.device, scope="isis_flex_algo")
        before_revision = revision.revision
        before_outbox = list(
            NSOIntentOutboxEntry.objects.filter(device=self.device, scope="isis_flex_algo").values_list("pk", flat=True)
        )

        with (
            patch("netbox_nso_plugin.adapter_client.put_isis_flex_algo_intent") as push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            flex_algo.delete()

        revision.refresh_from_db()
        self.assertEqual(revision.revision, before_revision)
        self.assertEqual(
            list(
                NSOIntentOutboxEntry.objects.filter(device=self.device, scope="isis_flex_algo").values_list(
                    "pk", flat=True
                )
            ),
            before_outbox,
        )
        push.assert_not_called()

    def test_untracked_isis_interface_delete_changes_nothing(self):
        from netbox_routing.models import ISISInstance, ISISInterface

        from netbox_nso_plugin.models import NSOIntentOutboxEntry, NSOIntentRevision

        instance = ISISInstance.objects.create(device=self.device, process_tag="CORE")
        isis_interface = ISISInterface.objects.create(
            interface=self.iface,
            address_family="ipv4",
            instance=instance,
        )
        self._make_mgmt(adapter_device_id=42)
        revision, _ = NSOIntentRevision.objects.get_or_create(device=self.device, scope="isis")
        before_revision = revision.revision
        before_outbox = list(
            NSOIntentOutboxEntry.objects.filter(device=self.device, scope="isis").values_list("pk", flat=True)
        )

        with (
            patch("netbox_nso_plugin.adapter_client.put_isis_interface_intent") as push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            isis_interface.delete()

        revision.refresh_from_db()
        self.assertEqual(revision.revision, before_revision)
        self.assertEqual(
            list(NSOIntentOutboxEntry.objects.filter(device=self.device, scope="isis").values_list("pk", flat=True)),
            before_outbox,
        )
        push.assert_not_called()

    def test_untracked_isis_instance_delete_changes_nothing(self):
        from netbox_routing.models import ISISInstance

        from netbox_nso_plugin.models import NSOIntentOutboxEntry, NSOIntentRevision

        instance = ISISInstance.objects.create(device=self.device, process_tag="CORE")
        self._make_mgmt(adapter_device_id=42)
        revision, _ = NSOIntentRevision.objects.get_or_create(device=self.device, scope="isis")
        before_revision = revision.revision
        before_outbox = list(
            NSOIntentOutboxEntry.objects.filter(device=self.device, scope="isis").values_list("pk", flat=True)
        )

        with (
            patch("netbox_nso_plugin.adapter_client.put_isis_interface_intent") as push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            instance.delete()

        revision.refresh_from_db()
        self.assertEqual(revision.revision, before_revision)
        self.assertEqual(
            list(NSOIntentOutboxEntry.objects.filter(device=self.device, scope="isis").values_list("pk", flat=True)),
            before_outbox,
        )
        push.assert_not_called()

    def test_untracked_vlan_delete_changes_nothing(self):
        from ipam.models import VLAN, VLANGroup

        from netbox_nso_plugin.models import NSOIntentOutboxEntry, NSOIntentRevision

        group = VLANGroup.objects.create(name="Untracked", slug="untracked")
        vlan = VLAN.objects.create(group=group, vid=311, name="untracked-311")
        self._make_mgmt(adapter_device_id=42)
        revision, _ = NSOIntentRevision.objects.get_or_create(device=self.device, scope="vlan")
        before_revision = revision.revision

        with (
            patch("netbox_nso_plugin.adapter_client.put_vlan_intent") as push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            vlan.delete()

        revision.refresh_from_db()
        self.assertEqual(revision.revision, before_revision)
        self.assertFalse(NSOIntentOutboxEntry.objects.filter(device=self.device, scope="vlan").exists())
        push.assert_not_called()

    def test_untracked_ospf_instance_delete_on_an_unmanaged_device_changes_nothing(self):
        from netbox_routing.models import OSPFInstance

        from netbox_nso_plugin.models import NSOIntentOutboxEntry, NSOIntentRevision

        ospf = OSPFInstance.objects.create(device=self.device, process_id=7, router_id="192.0.2.7")

        with (
            patch("netbox_nso_plugin.adapter_client.put_ospf_intent") as push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            ospf.delete()

        self.assertFalse(OSPFInstance.objects.filter(pk=ospf.pk).exists())
        self.assertFalse(NSOIntentRevision.objects.filter(device=self.device).exists())
        self.assertFalse(NSOIntentOutboxEntry.objects.filter(device=self.device).exists())
        push.assert_not_called()

    def test_untracked_device_delete_with_a_bare_isis_instance_changes_nothing(self):
        """A Device root's secondary footprint must not drop the collector's deletion plan."""
        from dcim.models import Device, Interface
        from netbox_routing.models import ISISInstance

        from netbox_nso_plugin.models import NSOIntentOutboxEntry, NSOIntentRevision

        device = Device.objects.create(
            name="unmanaged-rtr-01",
            device_type=self.device.device_type,
            role=self.device.role,
            site=self.device.site,
        )
        Interface.objects.create(device=device, name="GigabitEthernet0/1", type="1000base-t")
        ISISInstance.objects.create(device=device, process_tag="EDGE")
        before_revisions = set(NSOIntentRevision.objects.values_list("device_id", "scope", "revision"))

        with self.captureOnCommitCallbacks(execute=True):
            device.delete()

        self.assertFalse(Device.objects.filter(pk=device.pk).exists())
        self.assertEqual(set(NSOIntentRevision.objects.values_list("device_id", "scope", "revision")), before_revisions)
        self.assertFalse(NSOIntentOutboxEntry.objects.exists())


class TestRekeyedNativeDelete(_SignalDBBase):
    @unittest.skip(
        "#1689: native IS-IS delete orphan handling is a pending L3/L5 design decision; l0a removes the overlay and pushes the reduced snapshot synchronously, this level's exact writers do not"
    )
    def test_deleting_the_interface_cascades_through_the_isis_interface_handler(self):
        """Deleting the parent dcim Interface drives _on_routing_isis_interface_post_delete.

        The overlay left on the OLD interface is linked to the ISISInterface only through the
        SET_NULL isis_interface FK, so the Interface cascade cannot reach it; only the
        handler's pre_delete capture removes it. The collector deletes ISISInterface and
        sends its post_delete before it deletes the referenced Interface, so the handler
        reads a live interface and device.
        """
        from dcim.models import Interface
        from netbox_routing.models import ISISInstance, ISISInterface

        from netbox_nso_plugin.models import NSOISISInterfaceState

        management = self._make_mgmt(adapter_device_id=42)
        instance = ISISInstance.objects.create(device=self.device, process_tag="CORE")
        other_iface = Interface.objects.create(device=self.device, name="GigabitEthernet0/1", type="1000base-t")
        with patch("netbox_nso_plugin.adapter_client.put_isis_interface_intent"):
            with self.captureOnCommitCallbacks(execute=True):
                isis_interface = ISISInterface.objects.create(
                    interface=self.iface,
                    address_family="ipv4",
                    instance=instance,
                )
                isis_interface.interface = other_iface
                isis_interface.save(update_fields=["interface"])
        old_overlay = NSOISISInterfaceState.objects.get(management=management, interface=self.iface)
        self.assertEqual(NSOISISInterfaceState.objects.filter(management=management).count(), 2)

        with patch("netbox_nso_plugin.adapter_client.put_isis_interface_intent") as push:
            with self.captureOnCommitCallbacks(execute=True):
                other_iface.delete()

        self.assertFalse(ISISInterface.objects.filter(pk=isis_interface.pk).exists())
        self.assertFalse(NSOISISInterfaceState.objects.filter(pk=old_overlay.pk).exists())
        self.assertFalse(NSOISISInterfaceState.objects.filter(management=management).exists())
        push.assert_called_once()
        self.assertEqual(push.call_args[0][1], [], "the cascade must push the reduced snapshot")

    @unittest.skip(
        "#1689: native IS-IS delete orphan handling is a pending L3/L5 design decision; l0a removes the overlay and pushes the reduced snapshot synchronously, this level's exact writers do not"
    )
    def test_deleting_the_isis_instance_pushes_the_reduced_flex_algo_snapshot(self):
        """The root's own fragment is absent, but its cascade still removes flex-algo intent.

        The deletion permit therefore has to carry both the collector's tables and the
        child scope the flex-algo handler acquires, and it has to ADVANCE that scope: an
        Apply prepared before the delete would otherwise still select the old snapshot.
        The root's own isis scope loses no owned content, so it stays where it was.
        """
        from netbox_routing.models import ISISFlexAlgo, ISISInstance

        from netbox_nso_plugin.intent_state import footprint_for_instance, intent_transaction
        from netbox_nso_plugin.models import NSOIntentRevision, NSOISISFlexAlgoState
        from netbox_nso_plugin.signals import suppress_intent_push

        # Created before the device is managed, so the accept handler leaves no overlay of its own.
        instance = ISISInstance.objects.create(device=self.device, process_tag="CORE")
        flex_algo = ISISFlexAlgo.objects.create(instance=instance, algo_id=130)
        management = self._make_mgmt(adapter_device_id=42)
        state = NSOISISFlexAlgoState(
            management=management,
            process_tag="CORE",
            algo_id=130,
            isis_flex_algo=flex_algo,
            status="accepted",
            accepted_at=ACCEPTED_AT,
        )
        with suppress_intent_push(), intent_transaction(footprint_for_instance(state)):
            state.save()
        flex_algo_revision, _ = NSOIntentRevision.objects.get_or_create(device=self.device, scope="isis_flex_algo")
        isis_revision, _ = NSOIntentRevision.objects.get_or_create(device=self.device, scope="isis")
        before_flex_algo, before_isis = flex_algo_revision.revision, isis_revision.revision

        with patch("netbox_nso_plugin.adapter_client.put_isis_flex_algo_intent") as push:
            with self.captureOnCommitCallbacks(execute=True):
                instance.delete()

        self.assertFalse(ISISInstance.objects.filter(pk=instance.pk).exists())
        self.assertFalse(ISISFlexAlgo.objects.filter(pk=flex_algo.pk).exists())
        self.assertFalse(NSOISISFlexAlgoState.objects.filter(management=management).exists())
        push.assert_called_once()
        self.assertEqual(push.call_args[0][1], [], "the cascade must push the reduced snapshot")
        flex_algo_revision.refresh_from_db()
        isis_revision.refresh_from_db()
        self.assertGreater(flex_algo_revision.revision, before_flex_algo, "the removed owned intent must invalidate")
        self.assertEqual(isis_revision.revision, before_isis, "the root's own scope removed no owned intent")


class TestLocalPushBlockReasons(unittest.TestCase):
    """Every local snapshot block is one shared reason that the banner reports as unsent."""

    def test_every_local_block_reason_is_an_unsent_public_banner(self):
        from netbox_nso_plugin.signals import LOCAL_PUSH_BLOCK_REASONS
        from netbox_nso_plugin.views import _scope_push_error

        for reason in sorted(LOCAL_PUSH_BLOCK_REASONS):
            with self.subTest(reason=reason):
                error = _scope_push_error({"code": "validation_error", "detail": {"reason": reason}})
                self.assertEqual((error["kind"], error["detail"]), ("unsent", {"reason": reason}))
                self.assertIn("NetBox did not send", error["headline"])

    def test_an_unknown_local_block_reason_fails_fast(self):
        from netbox_nso_plugin.signals import _local_push_block

        with self.assertRaises(ValueError):
            _local_push_block("Snapshot is blocked.", {"reason": "adapter_rejected"})


class TestPushIntentOnAccept(_SignalDBBase):
    """Tests for push_intent_on_accept (real overlay rows; put_intent is the boundary).

    The handler resolves the device's NSODeviceManagement, then schedules
    _push_interface_intent_for_device, which queries every OWNED NSOInterfaceState for
    the device and builds the put_intent payload. Driving it against real rows exercises
    that real filter + select_related + attribute-building — the part a MagicMock'd
    queryset (returning a hand-built [state]) entirely bypassed.
    """

    def test_skips_when_not_owned(self):
        from netbox_nso_plugin.models import NSOInterfaceState

        self._make_mgmt(adapter_device_id=7)
        # status not in OWNED_STATES → not owned.
        state = NSOInterfaceState.objects.create(
            interface=self.iface, attribute="description", status="imported", nso_value="x"
        )

        with patch(f"{_MOD}.put_intent") as mock_put:
            _invoke_push_intent_on_accept(state)

        mock_put.assert_not_called()

    def test_foreign_owned_overlay_save_does_not_schedule_interface_behavior(self):
        """A registered row save is behavior-neutral without its exact writer."""
        self._make_mgmt(adapter_device_id=7)
        state = self._accepted_state(self.iface, "description", nso_value="uplink")

        with (
            patch("netbox_nso_plugin.signals._schedule_intent_push") as mock_schedule,
            self.captureOnCommitCallbacks(execute=True),
        ):
            state.status = "in_sync"
            state.save(update_fields=["status"])

        mock_schedule.assert_not_called()

    def test_skips_when_status_unowned_despite_stale_accepted_at(self):
        # Behavior change: ownership is status-based, NOT accepted_at. An attribute reverted/
        # drifted back to an unowned status keeps a stale accepted_at from a past acceptance
        # (accepted_at is never cleared) — it must NOT be pushed (the device-27 ae2.0 case).
        from django.utils import timezone

        from netbox_nso_plugin.models import NSOInterfaceState

        self._make_mgmt(adapter_device_id=7)
        state = NSOInterfaceState.objects.create(
            interface=self.iface,
            attribute="description",
            status="imported",
            nso_value="",
            accepted_at=timezone.now(),  # stale ownership marker
        )

        with patch(f"{_MOD}.put_intent") as mock_put:
            with self.captureOnCommitCallbacks(execute=True):
                _invoke_push_intent_on_accept(state)

        mock_put.assert_not_called()

    def test_pushes_intent_on_accepted(self):
        self._make_mgmt(adapter_device_id=7)
        state = self._accepted_state(self.iface, "description", nso_value="uplink")

        with patch(f"{_MOD}.put_intent") as mock_put:
            with self.captureOnCommitCallbacks(execute=True):
                _invoke_push_intent_on_accept(state)

        mock_put.assert_called_once()
        adapter_id, attrs = mock_put.call_args[0]
        self.assertEqual(adapter_id, 7)
        self.assertEqual(len(attrs), 1)
        self.assertEqual(attrs[0]["interface"], "GigabitEthernet0/0")
        self.assertEqual(attrs[0]["attribute"], "description")
        self.assertEqual(attrs[0]["intent_value"], "uplink")  # from the real Interface.description

    def test_pushes_enabled_attribute(self):
        from dcim.models import Interface

        self._make_mgmt(adapter_device_id=3, manage_enabled=True)
        iface = Interface.objects.create(device=self.device, name="Loopback0", type="virtual", enabled=False)
        state = self._accepted_state(iface, "enabled", nso_value="true")

        with patch(f"{_MOD}.put_intent") as mock_put:
            with self.captureOnCommitCallbacks(execute=True):
                _invoke_push_intent_on_accept(state)

        attrs = mock_put.call_args[0][1]
        self.assertEqual(attrs[0]["intent_value"], "false")  # str(Interface.enabled).lower()

    def test_snapshot_includes_only_owned_status_rows(self):
        # The device-wide snapshot filters by status (OWNED_STATES), not accepted_at: an
        # owned (accepted) row is pushed; a stale-accepted_at row reverted to an unowned
        # status is NOT — even though accepted_at is set on both (device-27 ae2.0 fix).
        from dcim.models import Interface
        from django.utils import timezone

        from netbox_nso_plugin.delivery import deliver
        from netbox_nso_plugin.models import NSOInterfaceState

        self._make_mgmt(adapter_device_id=42)
        # Owned: accepted status, real NetBox value to push.
        self.iface.description = "uplink to spine"
        self.iface.save(update_fields=["description"])
        self._accepted_state(self.iface, "description", nso_value="")
        # Unowned despite a stale accepted_at: reverted/drifted back to imported.
        other = Interface.objects.create(device=self.device, name="GigabitEthernet0/1", type="1000base-t")
        NSOInterfaceState.objects.create(
            interface=other,
            attribute="description",
            status="imported",
            nso_value="",
            accepted_at=timezone.now(),  # stale
        )

        with patch(f"{_MOD}.put_intent") as mock_put:
            deliver("interface", self.device.id, 42)

        mock_put.assert_called_once()
        attrs = mock_put.call_args[0][1]
        self.assertEqual([(a["interface"], a["attribute"]) for a in attrs], [("GigabitEthernet0/0", "description")])
        self.assertEqual(attrs[0]["intent_value"], "uplink to spine")

    def test_unmanaged_device_does_not_schedule_interface_behavior(self):
        from netbox_nso_plugin.models import NSOIntentOutboxEntry

        # Without management, the plan cannot own an interface delivery key.
        state = self._accepted_state(self.iface, "description", nso_value="uplink")

        _invoke_push_intent_on_accept(state)

        self.assertFalse(NSOIntentOutboxEntry.objects.filter(device=self.device, scope="interface").exists())

    def test_an_unlinked_row_queues_the_work_for_the_link(self):
        """#1930: a row without an adapter device records the work; the drain parks it until the link is ready."""
        from netbox_nso_plugin.models import NSOIntentOutboxEntry

        self._make_mgmt(adapter_device_id=None)
        state = self._accepted_state(self.iface, "description", nso_value="uplink")

        with patch(f"{_MOD}.put_intent") as mock_put, self.captureOnCommitCallbacks(execute=True):
            _invoke_push_intent_on_accept(state)

        self.assertTrue(NSOIntentOutboxEntry.objects.filter(device=self.device, scope="interface").exists())
        mock_put.assert_not_called()

    def test_skips_unknown_attribute(self):
        """An owned row outside the wire schema schedules no interface behavior."""
        from netbox_nso_plugin.signals import interface_intent_item

        self._make_mgmt(adapter_device_id=7)
        state = self._accepted_state(self.iface, "description", nso_value="1500")
        type(state).objects.filter(pk=state.pk).update(attribute="mtu")  # Model foreign identity drift.
        state.refresh_from_db()

        self.assertIsNone(interface_intent_item(state))
        with patch(f"{_MOD}.put_intent") as mock_put:
            with self.captureOnCommitCallbacks(execute=True):
                _invoke_push_intent_on_accept(state)

        mock_put.assert_not_called()

    def test_put_intent_error_is_swallowed(self):
        """put_intent raising AdapterError is caught and logged, not propagated."""
        from netbox_nso_plugin.adapter_client import AdapterError

        self._make_mgmt(adapter_device_id=3)
        state = self._accepted_state(self.iface, "description", nso_value="uplink")

        with patch(f"{_MOD}.put_intent", side_effect=AdapterError("down", code="nso_unreachable")):
            with self.captureOnCommitCallbacks(execute=True):
                # Should not raise — a warning is logged instead.
                _invoke_push_intent_on_accept(state)


class TestSkipOnRenderGuard(_SignalDBBase):
    """An intent push must never fire during a GET render.

    Regression for the device-27 NSO-tab loop: rendering the tab re-saves every
    NSOInterfaceState row, and each save of an 'accepted' row pushed the full intent
    snapshot — O(N) pushes per render, each O(N) — hanging the page and re-minting
    accepts. The @_skip_on_render guard drops the push when current_request is a GET.
    """

    def _fire_with_method(self, method):
        """Drive push_intent_on_accept with current_request set to a real GET/POST/None."""
        import uuid

        from django.contrib.auth import get_user_model
        from netbox.context import current_request

        self._make_mgmt(adapter_device_id=7)
        state = self._accepted_state(self.iface, "description", nso_value="uplink")

        req = None if method is None else getattr(RequestFactory(), method.lower())("/")
        if req is not None:
            req.user = get_user_model().objects.create_user(username=f"render-{method.lower()}", password="x")
            req.id = uuid.uuid4()
        token = current_request.set(req)
        try:
            with patch(f"{_MOD}.put_intent") as mock_put:
                with self.captureOnCommitCallbacks(execute=True):
                    _invoke_push_intent_on_accept(state)
                return mock_put
        finally:
            current_request.reset(token)

    def test_get_render_does_not_push(self):
        """A GET (page render) is suppressed even for an accepted state."""
        self._fire_with_method("GET").assert_not_called()

    def test_post_accept_pushes(self):
        """An operator accept arrives as a POST — push proceeds."""
        self._fire_with_method("POST").assert_called_once()

    def test_no_request_pushes(self):
        """Programmatic / CLI context (no request) still pushes."""
        self._fire_with_method(None).assert_called_once()


class TestExactWriterNativeNotifications(unittest.TestCase):
    def test_flex_algo_save_schedules_the_exact_writer_scope(self):
        from netbox_nso_plugin.signals import _on_routing_isis_flex_algo_save

        with patch("netbox_nso_plugin.signals._schedule_exact_writer_scope") as schedule:
            _on_routing_isis_flex_algo_save(sender=None, instance=None)

        schedule.assert_called_once_with("isis_flex_algo")

    def test_flex_algo_delete_schedules_the_exact_writer_scope(self):
        from netbox_nso_plugin.signals import _on_routing_isis_flex_algo_pre_delete

        with patch("netbox_nso_plugin.signals._schedule_exact_writer_scope") as schedule:
            _on_routing_isis_flex_algo_pre_delete(sender=None, instance=None)

        schedule.assert_called_once_with("isis_flex_algo")


# ---------------------------------------------------------------------------
# TestIPAddressSignals — Django DB integration tests for the IP signal path
# ---------------------------------------------------------------------------

try:
    from django.test import TestCase as DjangoTestCase

    class TestIPAddressSignals(IntentPushDeliveryMixin, DjangoTestCase):
        """Django-DB integration tests for the IPAddress signal → put_ip_intent path."""

        @classmethod
        def setUpTestData(cls):
            from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, Site

            from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

            manufacturer = Manufacturer.objects.create(name="IpSigMfg", slug="ipsigmfg")
            device_type = DeviceType.objects.create(manufacturer=manufacturer, model="IpSigDev", slug="ipsigdev")
            role = DeviceRole.objects.create(name="IpSigRole", slug="ipsigrole")
            site = Site.objects.create(name="IpSigSite", slug="ipsigsite")
            cls.device = Device.objects.create(name="ip-sig-router", device_type=device_type, role=role, site=site)
            cls.iface = Interface.objects.create(device=cls.device, name="GigabitEthernet0/0", type="1000base-t")

            cls.unmanaged_device = Device.objects.create(
                name="ip-sig-unmanaged", device_type=device_type, role=role, site=site
            )
            cls.unmanaged_iface = Interface.objects.create(
                device=cls.unmanaged_device, name="GigabitEthernet0/0", type="1000base-t"
            )

            nso_instance = NSOInstance.objects.create(name="IpSigNSO", adapter_instance_id="nso-ipsig")

            # Bypass the management row signals
            _bulk_create_management_without_signals(
                [
                    NSODeviceManagement(
                        device=cls.device,
                        nso_instance=nso_instance,
                        nso_device_name="ip-sig-router",
                        adapter_device_id=42,
                        custom_field_data={},
                    )
                ]
            )

        def _ct(self):
            from dcim.models import Interface
            from django.contrib.contenttypes.models import ContentType

            return ContentType.objects.get_for_model(Interface)

        @patch("netbox_nso_plugin.adapter_client.put_ip_intent")
        def test_foreign_post_save_does_not_acquire_or_push(self, mock_put):
            """A native IP save event is not persisted ownership evidence."""
            from ipam.models import IPAddress

            from netbox_nso_plugin.models import NSOInterfaceIPState

            with self.captureOnCommitCallbacks(execute=True):
                IPAddress.objects.create(
                    address="10.1.0.1/24", assigned_object_type=self._ct(), assigned_object_id=self.iface.pk
                )

            self.assertFalse(NSOInterfaceIPState.objects.filter(interface=self.iface, address="10.1.0.1/24").exists())
            mock_put.assert_not_called()

        @patch("netbox_nso_plugin.adapter_client.put_ip_intent")
        def test_foreign_greenfield_nokia_ip_does_not_push(self, mock_put):
            """A native IP event is not ownership evidence, including on a Nokia sub-interface."""
            from dcim.models import Interface
            from ipam.models import IPAddress

            from netbox_nso_plugin.models import NSOInterfaceIPState

            lag = Interface.objects.create(device=self.device, name="lag-99", type="lag")
            sub = Interface.objects.create(device=self.device, name="LAG99:99", type="virtual", parent=lag)

            with self.captureOnCommitCallbacks(execute=True):
                IPAddress.objects.create(
                    address="198.18.249.160/31", assigned_object_type=self._ct(), assigned_object_id=sub.pk
                )

            self.assertFalse(NSOInterfaceIPState.objects.filter(interface=sub, address="198.18.249.160/31").exists())
            mock_put.assert_not_called()

        def test_nokia_routed_binding_helper(self):
            """_nokia_routed_binding: only emits for a parented :tag interface."""
            from types import SimpleNamespace

            from netbox_nso_plugin.signals import _nokia_routed_binding

            parent = SimpleNamespace(name="lag-99")
            self.assertEqual(
                _nokia_routed_binding(SimpleNamespace(name="LAG99:99", parent=parent)),
                {"routed": True, "parent_binding": "lag-99", "encap_tag": "99"},
            )
            # no parent → not a sub-interface
            self.assertEqual(_nokia_routed_binding(SimpleNamespace(name="LAG99:99", parent=None)), {})
            # IOS/Junos dotted subif (no ':') → no-op
            self.assertEqual(_nokia_routed_binding(SimpleNamespace(name="Gi0/1.100", parent=parent)), {})
            # non-numeric suffix (e.g. VPRN logical name) → no encap tag to derive
            self.assertEqual(_nokia_routed_binding(SimpleNamespace(name="CRPD-VPN:LO7", parent=parent)), {})

        @patch("netbox_nso_plugin.adapter_client.put_ip_intent")
        def test_conflict_state_blocks_push(self, mock_put):
            """Pre-existing conflict state blocks automatic acceptance and push."""
            from ipam.models import IPAddress

            from netbox_nso_plugin.models import NSOInterfaceIPState

            NSOInterfaceIPState.objects.create(
                interface=self.iface, address="10.1.1.1/24", vrf="", status="conflict", family="ipv4"
            )

            IPAddress.objects.create(
                address="10.1.1.1/24", assigned_object_type=self._ct(), assigned_object_id=self.iface.pk
            )

            state = NSOInterfaceIPState.objects.get(interface=self.iface, address="10.1.1.1/24")
            self.assertEqual(state.status, "conflict")
            mock_put.assert_not_called()

        @patch("netbox_nso_plugin.adapter_client.put_ip_intent")
        def test_suppress_intent_push_silences_ip_handler(self, mock_put):
            """Under suppress_intent_push() the IP handler must neither push intent nor
            force-promote a machine-owned 'imported' row to 'accepted'.

            This is the reconcile/import path (rqworker): suppress_intent_push() — not
            the GET-render guard — is what must keep the IP save from echoing intent back
            to the adapter and from re-minting 'accepted' rows the operator never clicked.
            """
            from ipam.models import IPAddress

            from netbox_nso_plugin.models import NSOInterfaceIPState
            from netbox_nso_plugin.signals import suppress_intent_push

            NSOInterfaceIPState.objects.create(
                interface=self.iface, address="10.2.0.1/24", vrf="", status="imported", family="ipv4"
            )

            address = IPAddress(
                address="10.2.0.1/24", assigned_object_type=self._ct(), assigned_object_id=self.iface.pk
            )
            from netbox_nso_plugin.intent_state import footprint_for_instance, intent_transaction

            with (
                self.captureOnCommitCallbacks(execute=True),
                suppress_intent_push(),
                intent_transaction(footprint_for_instance(address)),
            ):
                address.save()

            state = NSOInterfaceIPState.objects.get(interface=self.iface, address="10.2.0.1/24", vrf="")
            self.assertEqual(state.status, "imported", "suppressed IP save must not force-promote to accepted")
            mock_put.assert_not_called()

        @patch("netbox_nso_plugin.adapter_client.put_ip_intent")
        def test_no_management_record_skips_push(self, mock_put):
            """IPAddress on an unmanaged device → no push."""
            from ipam.models import IPAddress

            IPAddress.objects.create(
                address="192.168.99.1/24", assigned_object_type=self._ct(), assigned_object_id=self.unmanaged_iface.pk
            )

            mock_put.assert_not_called()

        @patch("netbox_nso_plugin.adapter_client.put_ip_intent")
        def test_foreign_post_delete_does_not_push(self, mock_put):
            """A native IP delete event is not ownership evidence."""
            from ipam.models import IPAddress

            with self.captureOnCommitCallbacks(execute=True):
                ip = IPAddress.objects.create(
                    address="10.1.2.1/30", assigned_object_type=self._ct(), assigned_object_id=self.iface.pk
                )
            mock_put.reset_mock()

            with self.captureOnCommitCallbacks(execute=True):
                ip.delete()

            mock_put.assert_not_called()

        @patch("netbox_nso_plugin.adapter_client.put_ip_intent")
        def test_ip_not_assigned_skipped(self, mock_put):
            """IPAddress with no assignment → signal skips push."""
            from ipam.models import IPAddress

            IPAddress.objects.create(address="203.0.113.1/32")
            mock_put.assert_not_called()

        @patch("netbox_nso_plugin.adapter_client.put_ip_intent")
        def test_adapter_error_is_swallowed(self, mock_put):
            """put_ip_intent raising AdapterError is caught and does not propagate."""
            from ipam.models import IPAddress

            from netbox_nso_plugin.adapter_client import AdapterError

            mock_put.side_effect = AdapterError("down", code="nso_unreachable")

            with self.captureOnCommitCallbacks(execute=True):
                IPAddress.objects.create(
                    address="10.1.3.1/28", assigned_object_type=self._ct(), assigned_object_id=self.iface.pk
                )

    class TestGActivatedInterfaceIntentOrigin(IntentPushDeliveryMixin, DjangoTestCase):
        """Decision-G intent signal discriminates operator edits from adapter imports."""

        @classmethod
        def setUpTestData(cls):
            from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, Site

            from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance, NSOInterfaceState

            mfg = Manufacturer.objects.create(name="GsigMfg", slug="gsigmfg")
            dt = DeviceType.objects.create(manufacturer=mfg, model="GsigDev", slug="gsigdev")
            role = DeviceRole.objects.create(name="GsigRole", slug="gsigrole")
            site = Site.objects.create(name="GsigSite", slug="gsigsite")
            cls.device = Device.objects.create(name="gsig-router", device_type=dt, role=role, site=site)
            cls.iface = Interface.objects.create(device=cls.device, name="GigabitEthernet0/0", type="1000base-t")
            inst = NSOInstance.objects.create(name="GsigNSO", adapter_instance_id="nso-gsig")
            _bulk_create_management_without_signals(
                [
                    NSODeviceManagement(
                        device=cls.device,
                        nso_instance=inst,
                        nso_device_name="gsig-router",
                        adapter_device_id=77,
                        manage_description=True,
                        manage_enabled=True,
                        custom_field_data={},
                    )
                ]
            )
            # An imported (not-yet-accepted) state the signal could promote.
            NSOInterfaceState.objects.create(
                interface=cls.iface, attribute="description", status="imported", nso_value="old"
            )

        def _fire(self, header=None):
            """Invoke the G-activated handler with current_request set to a real request.

            A non-None *header* is the adapter-import marker; it rides on a real POST
            (deliberately not a GET, so it is the import header — not the render guard —
            that suppresses the push). header=None models a programmatic write (no request).
            """
            from netbox.context import current_request

            req = RequestFactory().post("/", headers=header) if header is not None else None
            # Simulate the pre_save snapshot: operator changed the description,
            # left enabled untouched.
            self.iface._nso_old_values = {"description": "PREVIOUS-DESC", "enabled": self.iface.enabled}
            token = current_request.set(req)
            try:
                with patch("netbox_nso_plugin.adapter_client.put_intent") as mock_put:
                    with self.captureOnCommitCallbacks(execute=True):
                        _invoke_interface_edit(self.iface)
                    return mock_put
            finally:
                current_request.reset(token)

        def _state(self):
            from netbox_nso_plugin.models import NSOInterfaceState

            return NSOInterfaceState.objects.get(interface=self.iface, attribute="description")

        def test_foreign_native_edit_does_not_acquire_or_push(self):
            """A native save event is not persisted ownership evidence."""
            mock_put = self._fire(header=None)
            self.assertEqual(self._state().status, "imported")
            mock_put.assert_not_called()

        def test_adapter_origin_edit_is_skipped(self):
            """An adapter-origin write (import header) does NOT promote or push."""
            mock_put = self._fire(header={"X-NSO-Adapter-Import": "1"})
            self.assertEqual(self._state().status, "imported")  # unchanged
            mock_put.assert_not_called()

        def test_edit_does_not_own_untouched_attribute(self):
            """Editing description must NOT promote/own the untouched 'enabled' attribute.

            Regression: previously any save promoted every managed attribute, so
            editing the description silently owned enabled (a value never accepted).
            """
            from netbox.context import current_request

            from netbox_nso_plugin.models import NSOInterfaceState

            enabled_state = NSOInterfaceState.objects.create(
                interface=self.iface, attribute="enabled", status="imported", nso_value="True"
            )
            # description changed; enabled untouched.
            self.iface._nso_old_values = {"description": "PREVIOUS-DESC", "enabled": self.iface.enabled}
            token = current_request.set(None)
            try:
                with patch("netbox_nso_plugin.adapter_client.put_intent"):
                    with self.captureOnCommitCallbacks(execute=True):
                        _invoke_interface_edit(self.iface)
            finally:
                current_request.reset(token)

            enabled_state.refresh_from_db()
            self.assertEqual(enabled_state.status, "imported")
            self.assertIsNone(enabled_state.accepted_at)
            self.assertEqual(self._state().status, "imported")

    class TestForeignOspfSignals(IntentPushDeliveryMixin, DjangoTestCase):
        """Foreign native OSPF writes remain outside ownership and delivery."""

        @classmethod
        def setUpTestData(cls):
            from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, Site

            from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

            mfg = Manufacturer.objects.create(name="OspfGfMfg", slug="ospfgfmfg")
            dt = DeviceType.objects.create(manufacturer=mfg, model="OspfGfDev", slug="ospfgfdev")
            role = DeviceRole.objects.create(name="OspfGfRole", slug="ospfgfrole")
            site = Site.objects.create(name="OspfGfSite", slug="ospfgfsite")
            cls.device = Device.objects.create(name="ospf-gf-rtr", device_type=dt, role=role, site=site)
            cls.iface = Interface.objects.create(device=cls.device, name="LAG99:99", type="virtual")
            nso_inst = NSOInstance.objects.create(name="OspfGfNSO", adapter_instance_id="nso-ospfgf")
            _bulk_create_management_without_signals(
                [
                    NSODeviceManagement(
                        device=cls.device,
                        nso_instance=nso_inst,
                        nso_device_name="ospf-gf-rtr",
                        adapter_device_id=77,
                        custom_field_data={},
                    )
                ]
            )

        @patch("netbox_nso_plugin.adapter_client.put_ospf_intent")
        def test_create_ospf_graph_does_not_acquire_or_push(self, mock_put):
            from netbox_routing.models import OSPFArea, OSPFInstance, OSPFInterface

            from netbox_nso_plugin.models import NSOOSPFInstanceState, NSOOSPFInterfaceState

            with self.captureOnCommitCallbacks(execute=True):
                inst = OSPFInstance.objects.create(
                    name="ospf-1", router_id="198.18.250.117", process_id="1", device=self.device
                )
                area = OSPFArea.objects.create(area_id="0", area_type="standard")
                OSPFInterface.objects.create(instance=inst, area=area, interface=self.iface, cost=100)

            self.assertFalse(NSOOSPFInstanceState.objects.exists())
            self.assertFalse(NSOOSPFInterfaceState.objects.exists())
            mock_put.assert_not_called()

except ImportError:
    pass  # Outside devcontainer — Django not available; tests skipped


class TestPushFailoverSettings(TestCase):
    """The NSOFailoverSettings post_save signal pushes the tuning to the adapter."""

    def test_save_pushes_full_config_payload(self):
        from netbox_nso_plugin.models import NSOFailoverSettings

        with patch(f"{_MOD}.put_failover_config") as mock_put:
            NSOFailoverSettings.objects.create(
                primary_probe_interval=20, oob_probe_interval=720, probe_concurrency=12, enabled=False
            )

        mock_put.assert_called_once()
        payload = mock_put.call_args.args[0]
        self.assertEqual(payload["primary_probe_interval"], 20)
        self.assertEqual(payload["oob_probe_interval"], 720)
        self.assertEqual(payload["probe_concurrency"], 12)
        self.assertIs(payload["enabled"], False)
        # The adapter applies a complete config, so all knobs are always sent.
        self.assertEqual(
            set(payload),
            {
                "enabled",
                "primary_probe_interval",
                "oob_probe_interval",
                "failure_threshold",
                "success_threshold",
                "probe_timeout",
                "active_probe_timeout",
                "probe_concurrency",
                "max_flips_per_tick",
                "sync_from_after_switch",
            },
        )

    def test_adapter_error_is_swallowed(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.models import NSOFailoverSettings

        with patch(f"{_MOD}.put_failover_config", side_effect=AdapterError("down", code="nso_unreachable")):
            NSOFailoverSettings.objects.create()  # must not raise
        self.assertEqual(NSOFailoverSettings.objects.count(), 1)


class TestOverlayDeletePushesReducedSnapshot(_SignalDBBase):
    """Deleting an owned overlay row must re-push the REDUCED intent snapshot —
    the WP7-P1 SNMP regression class: with only post_save wired, the adapter keeps
    applying the deleted row until some unrelated sibling is saved. Found live on
    sw01: deleting an applied SVI's overlay never retracted irb.987."""

    def _mgmt(self):
        from netbox_nso_plugin.models import NSODeviceManagement

        management = NSODeviceManagement.objects.create(
            device=self.device,
            nso_instance=self.nso_instance,
            nso_device_name="core-rtr-01",
            adapter_device_id=42,
            manage_description=True,
        )
        return mark_link_served(management, adapter_device_id=42, source_epoch=None)

    def test_svi_delete_pushes_reduced_snapshot(self):
        from ipam.models import VLAN

        from netbox_nso_plugin.models import NSOSVIState

        mgmt = self._mgmt()
        vlan = VLAN.objects.create(vid=987, name="sig-v987")
        with (
            patch("netbox_nso_plugin.adapter_client.put_svi_intent") as mock_put,
            self.captureOnCommitCallbacks(execute=True),
        ):
            row = acquire_overlay(
                NSOSVIState, management=mgmt, interface=self.iface, vlan=vlan, svi_type="irb", status="accepted"
            )
        mock_put = self._delete_pushes(row, "put_svi_intent")
        _dev, interfaces = mock_put.call_args[0]
        self.assertEqual(interfaces, [], "Deleted SVI must not appear in the push snapshot")

    def test_subinterface_delete_pushes_reduced_snapshot(self):
        from dcim.models import Interface

        from netbox_nso_plugin.models import NSOSubinterfaceState

        mgmt = self._mgmt()
        child = Interface.objects.create(
            device=self.device, name="GigabitEthernet0/0.99", type="virtual", parent=self.iface
        )
        with (
            patch("netbox_nso_plugin.adapter_client.put_subinterface_intent"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            row = acquire_overlay(
                NSOSubinterfaceState,
                management=mgmt,
                interface=child,
                parent_interface=self.iface,
                dot1q_vlan=99,
                status="accepted",
            )
        self._delete_pushes(row, "put_subinterface_intent")

    def test_logging_host_delete_pushes_reduced_snapshot(self):
        from netbox_nso_plugin.models import NSOLoggingHostState

        mgmt = self._mgmt()
        with (
            patch("netbox_nso_plugin.adapter_client.put_logging_intent"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            row = acquire_overlay(NSOLoggingHostState, management=mgmt, address="198.51.100.7", status="accepted")
        mock_put = self._delete_pushes(row, "put_logging_intent")
        self.assertEqual(mock_put.call_args[0][1], [])

    def test_interface_mtu_delete_pushes_reduced_snapshot(self):
        from netbox_nso_plugin.models import NSOInterfaceMtuState

        self.iface.mtu = 9000
        self.iface.save(update_fields=("mtu",))
        mgmt = self._mgmt()
        with (
            patch("netbox_nso_plugin.adapter_client.put_interface_mtu_intent"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            row = acquire_overlay(
                NSOInterfaceMtuState, management=mgmt, interface=self.iface, l2_mtu=9000, status="accepted"
            )
        self._delete_pushes(row, "put_interface_mtu_intent")

    # ── #105 sweep: the 13 families that had post_save ONLY (f282e9e class) ──
    # Each red-first test: create an OWNED row (push #1 fires and warms the
    # change-detection cache), then DELETE it — without a post_delete receiver no
    # push fires and the adapter keeps applying the deleted intent forever.

    def _delete_pushes(self, row, patch_target, expect_empty_list=True, *, expected_snapshot=None):
        """Delete *row* and assert the reduced snapshot push fired at the client boundary."""
        from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_delete, renderer_writes

        with (
            patch(f"netbox_nso_plugin.adapter_client.{patch_target}") as mock_put,
            self.captureOnCommitCallbacks(execute=True),
        ):
            plan = RendererMutationPlan.build(grant=OwnershipGrant("create"), deletes=(planned_delete(row),))
            with renderer_writes(plan) as writer:
                writer.delete(row)
        mock_put.assert_called_once()
        if expected_snapshot is not None:
            self.assertEqual(mock_put.call_args[0][1], expected_snapshot)
        elif expect_empty_list:
            self.assertEqual(mock_put.call_args[0][1], [], "Deleted row must not appear in the push snapshot")
        return mock_put

    def test_interface_state_delete_pushes_reduced_snapshot(self):
        """NSOInterfaceState is the one family with single AND bulk overlay delete views, so
        an operator can drop an owned description/enabled intent straight from the UI — but
        only post_save was wired, so the reduced snapshot was never pushed and the adapter
        kept applying the intent NetBox had just deleted."""
        from netbox_nso_plugin.models import NSOInterfaceState

        self._mgmt()  # links the device to the adapter (intent is keyed off the Interface FK)
        self.iface.description = "owned-by-nso"
        self.iface.save()
        with (
            patch("netbox_nso_plugin.adapter_client.put_intent"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            row = acquire_overlay(
                NSOInterfaceState,
                interface=self.iface,
                attribute="description",
                nso_value="owned-by-nso",
                status="accepted",
            )
        self._delete_pushes(row, "put_intent")

    def test_vlan_delete_pushes_reduced_snapshot(self):
        from ipam.models import VLAN

        from netbox_nso_plugin.models import NSOVLANState
        from netbox_nso_plugin.vlan_reconciler import _device_vlan_group

        mgmt = self._mgmt()
        vlan = VLAN.objects.create(group=_device_vlan_group(self.device), vid=105, name="del-v105")
        with patch("netbox_nso_plugin.adapter_client.put_vlan_intent"), self.captureOnCommitCallbacks(execute=True):
            row = acquire_overlay(NSOVLANState, management=mgmt, vlan=vlan, device_name="del-v105", status="accepted")
        self._delete_pushes(row, "put_vlan_intent")

    def test_bfd_delete_pushes_reduced_snapshot(self):
        from netbox_nso_plugin.models import NSOBFDInterfaceState

        mgmt = self._mgmt()
        with patch("netbox_nso_plugin.adapter_client.put_bfd_intent"), self.captureOnCommitCallbacks(execute=True):
            row = acquire_overlay(
                NSOBFDInterfaceState,
                management=mgmt,
                interface=self.iface,
                min_tx=300,
                min_rx=300,
                multiplier=3,
                status="accepted",
            )
        self._delete_pushes(row, "put_bfd_intent")

    def test_static_route_overlay_delete_pushes_reduced_snapshot(self):
        """Direct OVERLAY deletion (the native StaticRoute pre_delete path is separately
        covered) must push the reduced snapshot itself."""
        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.models import NSOStaticRouteState

        mgmt = self._mgmt()
        # Assign the route without the greenfield Accept signal.
        route = StaticRoute.objects.create(prefix="198.18.99.0/24", next_hop="198.18.0.1", name="del-sr", metric=1)
        from ._static_route_case import _assign_without_push

        _assign_without_push(route, self.device)
        with (
            patch("netbox_nso_plugin.adapter_client.put_static_route_intent"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            row = acquire_overlay(
                NSOStaticRouteState, management=mgmt, static_route=route, nso_prefix="198.18.99.0/24", status="accepted"
            )
        self._delete_pushes(row, "put_static_route_intent")

    def test_static_route_overlay_delete_records_per_object_authority(self):
        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.models import NSOIntentOutboxEntry, NSOStaticRouteState
        from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_delete, renderer_writes

        mgmt = self._mgmt()
        route = StaticRoute.objects.create(prefix="198.18.98.0/24", next_hop="198.18.0.1", metric=1)
        from ._static_route_case import _assign_without_push

        _assign_without_push(route, self.device)
        row = acquire_overlay(
            NSOStaticRouteState,
            management=mgmt,
            static_route=route,
            nso_prefix="198.18.98.0/24",
            status="accepted",
        )
        baseline_entries = set(NSOIntentOutboxEntry.objects.values_list("pk", flat=True))
        plan = RendererMutationPlan.build(grant=OwnershipGrant("create"), deletes=(planned_delete(row),))

        with self.captureOnCommitCallbacks(execute=False), renderer_writes(plan) as writer:
            writer.delete(row)

        entry = NSOIntentOutboxEntry.objects.exclude(pk__in=baseline_entries).get(
            device=self.device,
            scope="static_route",
            consumed_by_push_seq__isnull=True,
        )
        self.assertTrue(entry.mark_and)
        self.assertEqual(
            entry.transitions,
            [
                {
                    "op": "delete",
                    "route_id": route.pk,
                    "triples": [{"vrf": "", "prefix": "198.18.98.0/24", "next_hop": "198.18.0.1"}],
                    "unverified": True,
                }
            ],
        )

    def test_static_route_delete_transition_survives_a_missing_native_route(self):
        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.models import NSOStaticRouteState
        from netbox_nso_plugin.signals import _static_route_delete_transition

        mgmt = self._mgmt()
        route = StaticRoute.objects.create(prefix="198.18.97.0/24", next_hop="198.18.0.1")
        state = NSOStaticRouteState.objects.create(
            management=mgmt, static_route=route, nso_prefix="198.18.97.0/24", nso_next_hop="198.18.0.1"
        )
        route_id = route.pk
        route.delete()
        state._state.fields_cache.clear()

        transition = _static_route_delete_transition(state, route_id)

        self.assertEqual(transition["route_id"], route_id)
        self.assertEqual(transition["triples"], [{"vrf": "", "prefix": "198.18.97.0/24", "next_hop": "198.18.0.1"}])

    def test_foreign_l2_sap_delete_does_not_push(self):
        from netbox_nso_plugin.models import NSOL2SapState

        mgmt = self._mgmt()
        with (
            patch("netbox_nso_plugin.adapter_client.put_l2_sap_intent"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            row = acquire_overlay(
                NSOL2SapState,
                management=mgmt,
                service_name="TL",
                service_type="epipe",
                sap_id="lag-60:3999",
                port="lag-60",
                outer_tag=3999,
                status="accepted",
            )
        with (
            patch("netbox_nso_plugin.adapter_client.put_l2_sap_intent") as push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            row.delete()
        push.assert_not_called()

    def test_l2_sap_delete_pushes_reduced_snapshot(self):
        from netbox_nso_plugin.models import NSOL2SapState

        mgmt = self._mgmt()
        with (
            patch("netbox_nso_plugin.adapter_client.put_l2_sap_intent"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            row = acquire_overlay(
                NSOL2SapState,
                management=mgmt,
                service_name="TL",
                service_type="epipe",
                sap_id="lag-60:3999",
                port="lag-60",
                outer_tag=3999,
                status="accepted",
            )
        self._delete_pushes(row, "put_l2_sap_intent")

    def test_isis_flex_algo_delete_pushes_reduced_snapshot(self):
        from netbox_nso_plugin.models import NSOISISFlexAlgoState

        mgmt = self._mgmt()
        with (
            patch("netbox_nso_plugin.adapter_client.put_isis_flex_algo_intent"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            row = acquire_overlay(
                NSOISISFlexAlgoState, management=mgmt, process_tag="CORE", algo_id=130, status="accepted"
            )
        self._delete_pushes(row, "put_isis_flex_algo_intent")

    def test_isis_interface_delete_pushes_reduced_snapshot(self):
        from netbox_nso_plugin.models import NSOISISInterfaceState

        mgmt = self._mgmt()
        with (
            patch("netbox_nso_plugin.adapter_client.put_isis_interface_intent"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            row = acquire_overlay(
                NSOISISInterfaceState, management=mgmt, interface=self.iface, af="ipv4", status="accepted"
            )
        self._delete_pushes(row, "put_isis_interface_intent")

    def test_isis_instance_delete_pushes_reduced_snapshot(self):
        """No native pre_delete exists for ISISInstance — the overlay post_delete is the
        ONLY retraction path for this family."""
        from netbox_nso_plugin.models import NSOISISInstanceState

        mgmt = self._mgmt()
        with (
            patch("netbox_nso_plugin.adapter_client.put_isis_interface_intent"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            row = acquire_overlay(NSOISISInstanceState, management=mgmt, process_tag="CORE", status="accepted")
        mock_put = self._delete_pushes(row, "put_isis_interface_intent")
        self.assertEqual(mock_put.call_args.kwargs.get("processes"), [])

    def test_bgp_peer_delete_pushes_reduced_snapshot(self):
        """An exact overlay deletion pushes the reduced owned snapshot."""
        from dcim.models import Device
        from django.contrib.contenttypes.models import ContentType
        from ipam.models import ASN, RIR, IPAddress
        from netbox_routing.models import BGPPeer, BGPRouter, BGPScope

        from netbox_nso_plugin.models import NSOBGPPeerState

        mgmt = self._mgmt()
        with patch("netbox_nso_plugin.adapter_client.put_bgp_intent"), self.captureOnCommitCallbacks(execute=True):
            rir = RIR.objects.create(name="Signal private ASNs", slug="signal-private-asns", is_private=True)
            local_as = ASN.objects.create(asn=64512, rir=rir)
            remote_as = ASN.objects.create(asn=64513, rir=rir)
            router = BGPRouter.objects.create(
                assigned_object_type=ContentType.objects.get_for_model(Device),
                assigned_object_id=self.device.pk,
                asn=local_as,
                name=str(local_as.asn),
            )
            scope = BGPScope.objects.create(router=router)
            router_state = acquire_bgp_router(mgmt, router)
            peer = BGPPeer.objects.create(
                scope=scope,
                peer=IPAddress.objects.create(address="198.18.0.2/32"),
                remote_as=remote_as,
                enabled=True,
            )
            row = acquire_overlay(
                NSOBGPPeerState,
                management=mgmt,
                bgp_peer=peer,
                asn_str=str(local_as.asn),
                peer_address_str="198.18.0.2",
                status="accepted",
            )
        self._delete_pushes(
            row,
            "put_bgp_intent",
            expected_snapshot=[
                {
                    "asn": "64512",
                    "router_id": None,
                    "accepted_at": router_state.accepted_at.isoformat(),
                    "scopes": [{"vrf": "", "address_families": [], "peers": []}],
                }
            ],
        )

    def test_redistribution_delete_pushes_reduced_snapshot(self):
        """No native pre_delete exists for Redistribution — the overlay post_delete is
        the ONLY retraction path. The push rides the DEST protocol (bgp here)."""
        from django.contrib.contenttypes.models import ContentType
        from ipam.models import ASN, RIR
        from netbox_routing.models import BGPAddressFamily, BGPRouter, BGPScope, Redistribution

        from netbox_nso_plugin.models import NSORedistributionState

        mgmt = self._mgmt()
        with patch("netbox_nso_plugin.adapter_client.put_bgp_intent"), self.captureOnCommitCallbacks(execute=True):
            rir = RIR.objects.create(
                name="Redistribution signal ASNs", slug="redistribution-signal-asns", is_private=True
            )
            local_as = ASN.objects.create(asn=64512, rir=rir)
            router = BGPRouter.objects.create(
                assigned_object_type=ContentType.objects.get_for_model(type(self.device)),
                assigned_object_id=self.device.pk,
                asn=local_as,
                name=str(local_as.asn),
            )
            scope = BGPScope.objects.create(router=router)
            address_family = BGPAddressFamily.objects.create(scope=scope, address_family="ipv4-unicast")
            native = Redistribution.objects.create(
                destination_type=ContentType.objects.get_for_model(BGPAddressFamily),
                destination_id=address_family.pk,
                source_protocol="connected",
            )
            router_state = acquire_bgp_router(mgmt, router)
            row = acquire_overlay(
                NSORedistributionState,
                management=mgmt,
                dest_protocol="bgp",
                dest_ref="64512//ipv4-unicast",
                source_protocol="connected",
                source_ref="",
                redistribution=native,
                status="accepted",
            )
        self._delete_pushes(
            row,
            "put_bgp_intent",
            expected_snapshot=[
                {
                    "asn": "64512",
                    "router_id": None,
                    "accepted_at": router_state.accepted_at.isoformat(),
                    "scopes": [
                        {
                            "vrf": "",
                            "address_families": [{"af": "ipv4-unicast", "redistribution": []}],
                            "peers": [],
                        }
                    ],
                }
            ],
        )

    def test_route_policy_delete_pushes_reduced_snapshot(self):
        from django.contrib.contenttypes.models import ContentType
        from netbox_routing.models import PrefixList

        from netbox_nso_plugin.models import NSORoutePolicyState

        mgmt = self._mgmt()
        pl = PrefixList.objects.create(name="PL-DEL-105")
        with (
            patch("netbox_nso_plugin.adapter_client.put_route_policy_intent"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            row = acquire_overlay(
                NSORoutePolicyState,
                management=mgmt,
                family="prefix_list",
                object_name=pl.name,
                content_type=ContentType.objects.get_for_model(PrefixList),
                object_id=pl.pk,
                status="accepted",
            )
        self._delete_pushes(row, "put_route_policy_intent")

    def test_ospf_instance_delete_pushes_reduced_snapshot(self):
        from netbox_nso_plugin.models import NSOOSPFInstanceState

        mgmt = self._mgmt()
        with patch("netbox_nso_plugin.adapter_client.put_ospf_intent"), self.captureOnCommitCallbacks(execute=True):
            row = acquire_overlay(
                NSOOSPFInstanceState, management=mgmt, process_id="999", ospf_instance=None, status="accepted"
            )
        self._delete_pushes(row, "put_ospf_intent", expect_empty_list=False)

    def test_ospf_interface_delete_pushes_reduced_snapshot(self):
        from netbox_nso_plugin.models import NSOOSPFInterfaceState

        mgmt = self._mgmt()
        with patch("netbox_nso_plugin.adapter_client.put_ospf_intent"), self.captureOnCommitCallbacks(execute=True):
            row = acquire_overlay(
                NSOOSPFInterfaceState,
                management=mgmt,
                interface=self.iface,
                process_id="10",
                area_id="0.0.0.0",
                status="accepted",
            )
        self._delete_pushes(row, "put_ospf_intent", expect_empty_list=False)

    def test_lacp_bundle_delete_pushes_reduced_snapshot(self):
        """A bundle deletion records its root and queues the reduced LAG snapshot."""
        from dcim.models import Interface

        from netbox_nso_plugin.models import NSODeviceManagement, NSOLACPBundleState

        mgmt = NSODeviceManagement.objects.create(
            device=self.device,
            nso_instance=self.nso_instance,
            nso_device_name="core-rtr-01",
            adapter_device_id=42,
            auto_apply=True,
        )
        lag = Interface.objects.create(device=self.device, name="Port-channel10", type="lag")
        row = acquire_overlay(
            NSOLACPBundleState,
            management=mgmt,
            interface=lag,
            lag_id=10,
            min_links=2,
            system_priority=100,
            timer="fast",
            status="accepted",
        )
        self._delete_switching_overlay(row, "lacp", "Port-channel10")

    def test_lacp_member_delete_pushes_reduced_snapshot(self):
        from dcim.models import Interface

        from netbox_nso_plugin.models import NSODeviceManagement, NSOLACPBundleState, NSOLACPMemberState

        mgmt = NSODeviceManagement.objects.create(
            device=self.device,
            nso_instance=self.nso_instance,
            nso_device_name="core-rtr-01",
            adapter_device_id=42,
            auto_apply=True,
        )
        lag = Interface.objects.create(device=self.device, name="Port-channel11", type="lag")
        member_iface = Interface.objects.create(device=self.device, name="Gi9/1", type="1000base-t", lag=lag)
        acquire_overlay(
            NSOLACPBundleState,
            management=mgmt,
            interface=lag,
            lag_id=11,
            min_links=1,
            system_priority=100,
            timer="fast",
            status="accepted",
            observed_members=[member_iface.name],
        )
        member = acquire_overlay(
            NSOLACPMemberState,
            management=mgmt,
            interface=member_iface,
            mode="active",
            port_priority=128,
            status="accepted",
        )
        self._delete_switching_overlay(member, "lacp", None)

    def test_switchport_delete_pushes_reduced_snapshot(self):
        """A switchport deletion records its root and queues the reduced snapshot."""
        from netbox_nso_plugin.models import NSODeviceManagement, NSOSwitchportState

        mgmt = NSODeviceManagement.objects.create(
            device=self.device,
            nso_instance=self.nso_instance,
            nso_device_name="core-rtr-01",
            adapter_device_id=42,
            auto_apply=True,
        )
        self.iface.mode = "tagged"
        self.iface.save(update_fields=("mode",))
        row = acquire_overlay(
            NSOSwitchportState, management=mgmt, interface=self.iface, mode="trunk", status="accepted"
        )
        self._delete_switching_overlay(row, "switchport", self.iface.name)

    def _delete_switching_overlay(self, row, scope, root_name):
        from netbox_nso_plugin import delivery
        from netbox_nso_plugin.models import NSOIntentOutboxEntry, NSOSwitchingRootDeletion
        from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_delete, renderer_writes

        plan = RendererMutationPlan.build(grant=OwnershipGrant("create"), deletes=(planned_delete(row),))
        with renderer_writes(plan) as writer:
            writer.delete(row)
        roots = set(
            NSOSwitchingRootDeletion.objects.filter(management=row.management, scope=scope).values_list(
                "root_name", flat=True
            )
        )
        self.assertEqual(roots, {root_name} if root_name else set())
        self.assertTrue(NSOIntentOutboxEntry.objects.filter(device=self.device, scope=scope).exists())
        snapshot = delivery.render(scope, self.device.pk, row.management.adapter_device_id).payload[
            "bundles" if scope == "lacp" else "interfaces"
        ]
        if scope == "lacp" and root_name is None:
            self.assertEqual(len(snapshot), 1)
            self.assertEqual(snapshot[0]["members"], [])
        else:
            self.assertEqual(snapshot, [])


class TestDeleteOriginMarking(_SignalDBBase):
    """#106/#1503: only proven deletion authority may let the adapter retract.

    Query-mode scopes carry ``?delete_origin=true``. Activated static-route pushes carry
    per-object authority in ``deleted_routes`` and never send that query parameter.
    """

    _CFG = {
        "url": "http://adapter",
        "token": "tok",
        "verify_tls": True,
        "ca_cert_path": None,
        "timeout": 30,
    }

    def _mgmt(self):
        from netbox_nso_plugin.models import NSODeviceManagement

        management = NSODeviceManagement.objects.create(
            device=self.device, nso_instance=self.nso_instance, nso_device_name="core-rtr-01", adapter_device_id=43
        )
        return mark_link_served(management, adapter_device_id=43, source_epoch=None)

    def _recorded_requests(self, act):
        """Run *act* with the adapter HTTP transport recorded."""
        from ._adapter_http import make_response, make_session

        session = make_session(response=make_response(200, json_data={}))
        with (
            patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=self._CFG),
            patch("netbox_nso_plugin.adapter_client.requests.Session", return_value=session),
            self.captureOnCommitCallbacks(execute=True),
        ):
            act()
        return [
            (c.args[0], c.args[1], c.kwargs.get("params") or {}, c.kwargs.get("json"))
            for c in session.request.call_args_list
        ]

    def _recorded_calls(self, act):
        """Run *act* and return its adapter method, URL, and query parameters."""
        return [(method, url, params) for method, url, params, _body in self._recorded_requests(act)]

    def _recorded_params(self, act):
        """Run *act* with the adapter HTTP transport recorded → list of params dicts."""
        return [params for _method, _url, params in self._recorded_calls(act)]

    @staticmethod
    def _arranged():
        """Own the fixture row the way an ALREADY-DRAINED transaction left it.

        The mark survives the fold only when every unconsumed contributor carried it (AND),
        and in production the transaction that owned the row drained and retired its own
        entry long before the deletion under test appends one. A ``TestCase`` cannot drain,
        so an un-suppressed fixture would leave its unmarked entry standing and AND the
        deletion's mark away — a harness artifact, not the behaviour these pins are about.
        """
        from netbox_nso_plugin.signals import suppress_intent_push

        return suppress_intent_push()

    @staticmethod
    def _body_deletes_route(body, route_id):
        return isinstance(body, dict) and any(
            isinstance(record, dict) and record.get("route_id") == route_id for record in body.get("deleted_routes", [])
        )

    def _owned_svi(self, mgmt):
        from dcim.models import Interface
        from ipam.models import VLAN, VLANGroup

        from netbox_nso_plugin.models import NSOSVIState

        group = VLANGroup.objects.create(name="SVI device VLANs", slug=f"nso-{self.device.pk}")
        vlan = VLAN.objects.create(group=group, vid=444, name="do-v444")
        interface = Interface.objects.create(device=self.device, name="irb.7", type="virtual")
        state = NSOSVIState(
            management=mgmt, interface=interface, vlan=vlan, svi_type="irb", status="accepted", accepted_at=ACCEPTED_AT
        )
        from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_save, renderer_writes

        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("create"),
            saves=(planned_save(state, natural_key=("management", "interface", "vlan", "svi_type")),),
        )
        with self._arranged(), renderer_writes(plan) as writer:
            writer.save(state)
        return state

    @staticmethod
    def _delete_with_writer(row):
        from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_delete, renderer_writes

        plan = RendererMutationPlan.build(grant=OwnershipGrant("create"), deletes=(planned_delete(row),))
        with renderer_writes(plan) as writer:
            writer.delete(row)

    @staticmethod
    def _delete_native_and_overlay_with_writer(native, state):
        from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_delete, renderer_writes

        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("create"), deletes=(planned_delete(state), planned_delete(native))
        )
        with renderer_writes(plan) as writer:
            writer.delete(state)
            writer.delete(native)

    @staticmethod
    def _save_with_writer(row, *, natural_key=()):
        from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_save, renderer_writes

        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("create"), saves=(planned_save(row, natural_key=natural_key),)
        )
        with renderer_writes(plan) as writer:
            writer.save(row)

    def test_overlay_delete_push_is_marked_delete_origin(self):
        mgmt = self._mgmt()
        row = self._owned_svi(mgmt)
        params = self._recorded_params(lambda: self._delete_with_writer(row))
        self.assertTrue(params, "the delete must push")
        self.assertTrue(
            any(p.get("delete_origin") == "true" for p in params),
            f"delete push must be marked delete_origin; saw params {params}",
        )

    def test_native_isis_flex_algo_delete_push_is_marked_delete_origin(self):
        from netbox_routing.models import ISISFlexAlgo, ISISInstance

        from netbox_nso_plugin.models import NSOISISFlexAlgoState

        instance = ISISInstance.objects.create(device=self.device, process_tag="CORE")
        native = ISISFlexAlgo.objects.create(instance=instance, algo_id=130)
        mgmt = self._mgmt()
        state = NSOISISFlexAlgoState(
            management=mgmt,
            process_tag="CORE",
            algo_id=130,
            isis_flex_algo=native,
            status="accepted",
            accepted_at=ACCEPTED_AT,
        )
        with self._arranged():
            self._save_with_writer(state, natural_key=("management", "process_tag", "algo_id"))

        params = self._recorded_params(lambda: self._delete_native_and_overlay_with_writer(native, state))
        self.assertTrue(params, "the native delete must push")
        self.assertTrue(
            all(p.get("delete_origin") == "true" for p in params),
            f"the native delete must retract; saw params {params}",
        )

    def test_native_isis_interface_delete_push_is_marked_delete_origin(self):
        from netbox_routing.models import ISISInstance, ISISInterface

        from netbox_nso_plugin.models import NSOISISInterfaceState

        instance = ISISInstance.objects.create(device=self.device, process_tag="CORE")
        native = ISISInterface.objects.create(interface=self.iface, address_family="ipv4", instance=instance)
        mgmt = self._mgmt()
        state = NSOISISInterfaceState(
            management=mgmt,
            interface=self.iface,
            isis_interface=native,
            af="ipv4",
            status="accepted",
            accepted_at=ACCEPTED_AT,
        )
        with self._arranged():
            self._save_with_writer(state, natural_key=("management", "interface", "af"))

        params = self._recorded_params(lambda: self._delete_native_and_overlay_with_writer(native, state))
        self.assertTrue(params, "the native delete must push")
        self.assertTrue(
            all(p.get("delete_origin") == "true" for p in params),
            f"the native delete must retract; saw params {params}",
        )

    def test_unown_save_push_is_unmarked(self):
        mgmt = self._mgmt()
        row = self._owned_svi(mgmt)

        def _unown():
            row.status = "imported"
            self._save_with_writer(row)

        params = self._recorded_params(_unown)
        self.assertTrue(params, "the un-own shrink must push")
        self.assertFalse(
            any("delete_origin" in p for p in params),
            f"an un-own push must stay unmarked (detach-safe); saw params {params}",
        )

    def test_native_static_route_delete_uses_no_query_flag(self):
        """The native pre_delete safety-net path (routing.StaticRoute) is a deletion, so
        its activated push must leave the legacy query flag off."""
        from netbox_routing.models import StaticRoute

        mgmt = self._mgmt()
        route = StaticRoute.objects.create(prefix="198.18.77.0/24", next_hop="198.18.0.1", name="do-sr", metric=1)
        from ._static_route_case import _assign_and_accept, _delete_owned_route

        with self._arranged():
            _assign_and_accept(route, mgmt.device)
        route_id = route.pk
        requests = self._recorded_requests(lambda: _delete_owned_route(route))
        params = [params for _method, _url, params, _body in requests]
        self.assertTrue(params, "the native delete must push")
        self.assertFalse(
            any("delete_origin" in item for item in params),
            f"activated static-route pushes must not use the query flag; saw params {params}",
        )
        bodies = [body for _method, _url, _params, body in requests]
        self.assertTrue(
            any(self._body_deletes_route(body, route_id) for body in bodies),
            f"the deleted route must carry per-object authority; saw bodies {bodies}",
        )

    def test_assigning_a_device_to_a_static_route_is_unmarked(self):
        """m2m_changed is not a deletion-only signal: it also carries post_add. Registering
        the handler under _as_delete_origin stamped the ADD's push ?delete_origin=true —
        authorizing the adapter to retract from the LIVE device any static route the
        full-replace snapshot happens not to carry (e.g. one un-owned earlier).
        """
        from netbox_routing.models import StaticRoute

        mgmt = self._mgmt()
        route = StaticRoute.objects.create(prefix="198.18.88.0/24", next_hop="198.18.0.1", name="do-add", metric=1)

        from ._static_route_case import _assign_and_accept

        def assign():
            _assign_and_accept(route, mgmt.device)

        params = self._recorded_params(assign)
        self.assertTrue(params, "assigning the device must push the (grown) snapshot")
        self.assertFalse(
            any("delete_origin" in p for p in params),
            f"an ADD is not a deletion — its push must stay unmarked; saw params {params}",
        )

    def test_unassigning_a_device_from_a_static_route_uses_no_query_flag(self):
        """post_remove is a deletion, but its activated push uses no legacy query flag."""
        from netbox_routing.models import StaticRoute

        mgmt = self._mgmt()
        route = StaticRoute.objects.create(prefix="198.18.88.0/24", next_hop="198.18.0.1", name="do-rm", metric=1)
        from ._static_route_case import _assign_and_accept, _unassign_and_retire

        with self._arranged():
            _assign_and_accept(route, mgmt.device)

        requests = self._recorded_requests(lambda: _unassign_and_retire(route, mgmt.device))
        params = [params for _method, _url, params, _body in requests]
        self.assertTrue(params, "un-assigning the device must push the reduced snapshot")
        self.assertFalse(
            any("delete_origin" in item for item in params),
            f"activated static-route pushes must not use the query flag; saw params {params}",
        )
        bodies = [body for _method, _url, _params, body in requests]
        self.assertTrue(
            any(self._body_deletes_route(body, route.pk) for body in bodies),
            f"the unassigned route must carry per-object authority; saw bodies {bodies}",
        )

    # ── teardown must never be read as a retraction ───────────────────────────
    #
    # Deleting NSODeviceManagement (unmanage) — or the Device, which CASCADEs into it —
    # tears down every NSO*State overlay row. Each of those post_deletes is
    # _as_delete_origin-wrapped, so an unguarded teardown schedules a push per scope that
    # builds its snapshot from the now-EMPTY overlay and ships it as ?delete_origin=true:
    # the adapter reads an authorized full-replace to nothing and retracts every NSO-owned
    # service from the LIVE device. Unmanaging is a NetBox-side bookkeeping act: since #1930
    # it makes no adapter call and leaves one durable link retirement for the link pass.

    def _assert_teardown_only_retires_the_link(self, calls, device_id):
        from netbox_nso_plugin.models import NSOLinkRetirement

        self.assertEqual(calls, [], f"a teardown makes no adapter call; saw {calls}")
        self.assertEqual(NSOLinkRetirement.objects.filter(netbox_device_id=device_id).count(), 1)

    def test_unmanaging_a_device_pushes_no_intent(self):
        from netbox_nso_plugin.management_lifecycle import delete_management

        mgmt = self._mgmt()
        self._owned_svi(mgmt)
        self._assert_teardown_only_retires_the_link(
            self._recorded_calls(lambda: delete_management(mgmt)), self.device.pk
        )

    def test_deleting_a_device_pushes_no_intent(self):
        from django.db.models.signals import pre_delete

        from netbox_nso_plugin.models import NSOSVIState

        mgmt = self._mgmt()
        self._owned_svi(mgmt)
        origins = []

        def capture_origin(sender, origin, **kwargs):
            origins.append(origin)

        device_id = self.device.pk
        pre_delete.connect(capture_origin, sender=NSOSVIState, weak=False)
        try:
            calls = self._recorded_calls(self.device.delete)
        finally:
            pre_delete.disconnect(capture_origin, sender=NSOSVIState)

        self.assertEqual(origins, [self.device])
        self._assert_teardown_only_retires_the_link(calls, device_id)

    def test_deleting_a_device_with_isis_flex_algos_pushes_no_intent(self):
        """The flex-algo cascade handler appends from its own nested atomic block.

        The teardown mark is taken in the collector's block; an append from a descendant
        scope must still see it, or the row is inserted for a device the collector is
        deleting and the deferred foreign key fails at COMMIT.
        """
        from netbox_routing.models import ISISFlexAlgo, ISISInstance

        from netbox_nso_plugin.intent_state import footprint_for_instance, intent_transaction
        from netbox_nso_plugin.models import NSOIntentOutboxEntry, NSOISISFlexAlgoState

        # Created before the device is managed, so the accept handler leaves no overlay of its own.
        instance = ISISInstance.objects.create(device=self.device, process_tag="CORE")
        flex_algo = ISISFlexAlgo.objects.create(instance=instance, algo_id=130)
        mgmt = self._mgmt()
        state = NSOISISFlexAlgoState(
            management=mgmt,
            process_tag="CORE",
            algo_id=130,
            isis_flex_algo=flex_algo,
            status="accepted",
            accepted_at=ACCEPTED_AT,
        )
        with self._arranged(), intent_transaction(footprint_for_instance(state)):
            save_overlay_fixture(state)
        device_id = self.device.pk

        calls = self._recorded_calls(self.device.delete)

        self._assert_teardown_only_retires_the_link(calls, device_id)
        self.assertFalse(NSOIntentOutboxEntry.objects.filter(device_id=device_id).exists())

    def test_bulk_deleting_a_device_pushes_no_intent(self):
        mgmt = self._mgmt()
        self._owned_svi(mgmt)

        calls = self._recorded_calls(lambda: type(self.device).objects.filter(pk=self.device.pk).delete())

        self._assert_teardown_only_retires_the_link(calls, self.device.pk)


class TestNativeDeviceReassignment(_SignalDBBase):
    """Re-homing a native routing process to another managed device is a valid edit.

    The footprint acquires the device the row leaves as well as the one it joins, so
    source revalidation sees the persisted device inside the expected set.
    """

    def test_an_isis_instance_moves_between_managed_devices(self):
        from netbox_routing.models import ISISInstance

        self._make_mgmt(adapter_device_id=42)
        other = self._second_managed_device()
        instance = ISISInstance.objects.create(device=self.device, process_tag="CORE")

        instance.device = other
        with patch("netbox_nso_plugin.adapter_client.put_isis_interface_intent"):
            instance.save(update_fields=["device"])

        instance.refresh_from_db()
        self.assertEqual(instance.device_id, other.pk)

    @unittest.skip(
        "#1689: native IS-IS delete orphan handling is a pending L3/L5 design decision; l0a removes the overlay and pushes the reduced snapshot synchronously, this level's exact writers do not"
    )
    def test_deleting_a_rehomed_isis_instance_invalidates_the_device_it_left(self):
        """The moved instance leaves its accepted flex-algo overlay on the device it left.

        The deletion plan collects that overlay, so the plan has to carry the overlay's OWN
        device revision key: the cascade removes owned intent there, and the removal push
        refuses a key the transaction never acquired.
        """
        from netbox_routing.models import ISISFlexAlgo, ISISInstance

        from netbox_nso_plugin.intent_state import footprint_for_instance, intent_transaction
        from netbox_nso_plugin.models import NSOIntentRevision, NSOISISFlexAlgoState
        from netbox_nso_plugin.signals import suppress_intent_push

        # Created before the device is managed, so the accept handler leaves no overlay of its own.
        instance = ISISInstance.objects.create(device=self.device, process_tag="CORE")
        flex_algo = ISISFlexAlgo.objects.create(instance=instance, algo_id=132)
        management = self._make_mgmt(adapter_device_id=42)
        other = self._second_managed_device()
        state = NSOISISFlexAlgoState(
            management=management,
            process_tag="CORE",
            algo_id=132,
            isis_flex_algo=flex_algo,
            status="accepted",
            accepted_at=ACCEPTED_AT,
        )
        with suppress_intent_push(), intent_transaction(footprint_for_instance(state)):
            state.save()
        with patch("netbox_nso_plugin.adapter_client.put_isis_interface_intent"):
            instance.device = other
            instance.save(update_fields=["device"])
        left, _ = NSOIntentRevision.objects.get_or_create(device=self.device, scope="isis_flex_algo")
        joined, _ = NSOIntentRevision.objects.get_or_create(device=other, scope="isis_flex_algo")
        before_left, before_joined = left.revision, joined.revision

        with patch("netbox_nso_plugin.adapter_client.put_isis_flex_algo_intent") as push:
            with self.captureOnCommitCallbacks(execute=True):
                instance.delete()

        self.assertFalse(NSOISISFlexAlgoState.objects.filter(pk=state.pk).exists())
        left.refresh_from_db()
        joined.refresh_from_db()
        self.assertGreater(left.revision, before_left, "the device it left lost owned flex-algo intent")
        self.assertEqual(joined.revision, before_joined, "the device it joined owned no flex-algo intent")
        self.assertIn(
            (42, []),
            [(call.args[0], call.args[1]) for call in push.call_args_list],
            "the device it left must receive the reduced snapshot",
        )

    def test_an_ospf_instance_moves_between_managed_devices(self):
        from netbox_routing.models import OSPFInstance

        self._make_mgmt(adapter_device_id=42)
        other = self._second_managed_device()
        with patch("netbox_nso_plugin.adapter_client.put_ospf_intent"):
            instance = OSPFInstance.objects.create(device=self.device, process_id=7, router_id="192.0.2.7")

            instance.device = other
            instance.save(update_fields=["device"])

        instance.refresh_from_db()
        self.assertEqual(instance.device_id, other.pk)


class TestOwnedWriteOutsideThePermitFootprint(_SignalDBBase):
    """A permit authorises the overlay rows it names, but it can only bump what it locked.

    A named row whose own revision key is outside the footprint is an incomplete plan, so the
    write is refused; advancing that key here would take a revision lock out of order.
    """

    def test_an_owned_overlay_write_on_an_unacquired_key_is_refused(self):
        """At this level the writer declares the content keys it advances, and an undeclared key
        outside the locked footprint is refused at acquisition."""
        from netbox_nso_plugin.intent_state import (
            IntentMutationProtocolError,
            MutationFootprint,
            SourceRow,
            _intent_transaction,
            footprint_for_instance,
            intent_transaction,
        )
        from netbox_nso_plugin.models import NSOISISFlexAlgoState
        from netbox_nso_plugin.signals import suppress_intent_push

        management = self._make_mgmt(adapter_device_id=42)
        other = self._second_managed_device()
        state = NSOISISFlexAlgoState(
            management=management, process_tag="CORE", algo_id=133, status="accepted", accepted_at=ACCEPTED_AT
        )
        with suppress_intent_push(), intent_transaction(footprint_for_instance(state)):
            save_overlay_fixture(state)

        footprint = MutationFootprint.for_keys(
            {(other.pk, "isis_flex_algo")},
            overlay_rows=(SourceRow("netbox_nso_plugin.nsoisisflexalgostate", state.pk),),
        )
        with self.assertRaisesRegex(IntentMutationProtocolError, "outside the active mutation footprint"):
            with _intent_transaction(
                footprint,
                bump_keys=frozenset({(management.device_id, "isis_flex_algo")}),
            ):
                state.priority = 7
                state.save(update_fields=["priority"])

    def test_an_owned_overlay_write_under_a_keyless_permit_is_refused(self):
        """A permit holding no revision key can bump nothing, so it cannot carry owned content.

        Suppression skips the outbox receiver, so nothing downstream would notice the missing
        bump: the write would commit and a prepared Apply would stay valid against stale content.

        At this level the writer declares the content keys it advances, and a key no footprint
        locked is refused at acquisition.
        """
        from netbox_nso_plugin.intent_state import (
            IntentMutationProtocolError,
            MutationFootprint,
            SourceRow,
            _intent_transaction,
            footprint_for_instance,
            intent_transaction,
        )
        from netbox_nso_plugin.models import NSOIntentRevision, NSOISISFlexAlgoState
        from netbox_nso_plugin.signals import suppress_intent_push

        management = self._make_mgmt(adapter_device_id=42)
        state = NSOISISFlexAlgoState(
            management=management, process_tag="CORE", algo_id=134, status="accepted", accepted_at=ACCEPTED_AT
        )
        with suppress_intent_push(), intent_transaction(footprint_for_instance(state)):
            save_overlay_fixture(state)
        revision, _ = NSOIntentRevision.objects.get_or_create(device=self.device, scope="isis_flex_algo")
        before = revision.revision

        keyless = MutationFootprint.for_keys(
            (),
            overlay_rows=(SourceRow("netbox_nso_plugin.nsoisisflexalgostate", state.pk),),
        )
        with self.assertRaisesRegex(IntentMutationProtocolError, "outside the active mutation footprint"):
            with (
                _intent_transaction(
                    keyless,
                    bump_keys=frozenset({(management.device_id, "isis_flex_algo")}),
                ),
                suppress_intent_push(),
            ):
                state.priority = 7
                state.save(update_fields=["priority"])

        revision.refresh_from_db()
        state.refresh_from_db()
        self.assertEqual(revision.revision, before, "the refused write advances no revision")
        self.assertIsNone(state.priority, "the refused write leaves no content behind")


class TestOwnedRemovalIsDerivedUnderTheLocks(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    """An accept committed while a delete acquires still invalidates the scope it removes.

    The deletion plan is collected before any lock, so ownership read from it can be stale
    by the time the cascade removes the overlay row.
    """

    def setUp(self):
        super().setUp()
        from netbox_routing.models import ISISFlexAlgo, ISISInstance

        from netbox_nso_plugin.models import NSOISISFlexAlgoState

        from ._outbox_case import content_bulk_update, make_managed, without_commit_drain

        self.device, self.mgmt = make_managed("ownedlock", 8802)
        with without_commit_drain(), transaction.atomic():
            self.instance = ISISInstance.objects.create(device=self.device, process_tag="CORE")
            self.flex_algo = ISISFlexAlgo.objects.create(instance=self.instance, algo_id=130)
        self.state = NSOISISFlexAlgoState.objects.get(isis_flex_algo=self.flex_algo)
        # The overlay starts unowned, so the plan-time ownership query finds nothing to bump.
        content_bulk_update(self.state, status="imported", accepted_at=None)

    @unittest.skip(
        "#1689: native IS-IS delete orphan handling is a pending L3/L5 design decision; l0a removes the overlay and pushes the reduced snapshot synchronously, this level's exact writers do not"
    )
    def test_an_accept_committed_during_acquisition_still_invalidates_the_scope(self):
        from netbox_nso_plugin.models import NSOIntentRevision, NSOISISFlexAlgoState

        from ._outbox_case import without_commit_drain

        held = threading.Event()
        release = threading.Event()
        failures: list[BaseException] = []

        def hold_before_the_deployment_gate(execute, sql, params, many, context):
            # The gate's shared advisory lock is the first statement acquisition issues.
            if held.is_set() or "pg_try_advisory_xact_lock_shared" not in sql:
                return execute(sql, params, many, context)
            held.set()
            assert release.wait(timeout=30), "the delete hold was never released"
            return execute(sql, params, many, context)

        def delete_the_untracked_root():
            try:
                with (
                    without_commit_drain(),
                    connections["default"].execute_wrapper(hold_before_the_deployment_gate),
                ):
                    self.instance.delete()
            except BaseException as exc:  # noqa: BLE001 (re-raised on the caller's thread)
                failures.append(exc)
            finally:
                held.set()
                connections.close_all()

        with patch("netbox_nso_plugin.adapter_client.put_isis_flex_algo_intent"):
            worker = threading.Thread(target=delete_the_untracked_root, name="untracked-delete")
            worker.start()
            self.addCleanup(worker.join, 30)
            self.addCleanup(release.set)
            assert held.wait(timeout=30), failures
            try:
                state = NSOISISFlexAlgoState.objects.get(pk=self.state.pk)
                state.status = "accepted"
                state.accepted_at = timezone.now()
                with without_commit_drain(), transaction.atomic():
                    save_overlay_fixture(state, update_fields=["status", "accepted_at"])
                revision = NSOIntentRevision.objects.get(device=self.device, scope="isis_flex_algo")
                accepted_revision = revision.revision
            finally:
                release.set()
            worker.join(timeout=30)

        assert not worker.is_alive(), "the delete never finished"
        assert not failures, failures
        self.assertFalse(NSOISISFlexAlgoState.objects.filter(pk=self.state.pk).exists())
        self.assertGreater(
            NSOIntentRevision.objects.get(device=self.device, scope="isis_flex_algo").revision,
            accepted_revision,
            "the concurrently accepted overlay was removed without invalidating its scope",
        )


class TestOSPFInstanceIsRegisteredWithoutARenderTrace(unittest.TestCase):
    """netbox_routing.ospfinstance is registered for its permits, not for a render trace."""

    def test_ospfinstance_declares_no_trace_fixture_and_every_other_input_declares_one(self):
        from netbox_nso_plugin.intent_state import renderer_input_specs

        specs = renderer_input_specs()
        spec = specs["netbox_routing.ospfinstance"]
        self.assertEqual(spec.scopes, ("ospf",))
        self.assertEqual(spec.required_trace_fixtures, ())
        self.assertEqual(
            {label for label, other in specs.items() if not other.required_trace_fixtures},
            {"netbox_nso_plugin.nsobgppeertemplatestate", "netbox_routing.ospfinstance"},
        )
