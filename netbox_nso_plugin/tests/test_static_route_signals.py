# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""Tests for: static route intent push signals."""

from unittest.mock import patch

from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Platform, Site
from django.test import TestCase, TransactionTestCase

from netbox_nso_plugin.ownership_grants import OwnershipGrant

from ._candidate_render_case import ACCEPTED_AT
from ._link_case import mark_link_served
from ._outbox_case import trust_scope
from ._ownership_case import acquire_overlay, update_or_acquire_overlay
from ._static_route_case import _assign_without_push
from .mixins import IntentPushDeliveryMixin, IntentPushResetMixin, _CascadeFlushMixin

PUT = "netbox_nso_plugin.adapter_client.put_static_route_intent"


def _invoke_static_route_state_save(state):
    from netbox_nso_plugin.intent_state import footprint_for_instance, intent_transaction
    from netbox_nso_plugin.signals import _on_static_route_state_save

    with intent_transaction(footprint_for_instance(state)):
        _on_static_route_state_save(sender=type(state), instance=state)


class TestPushStaticRouteIntentForDevice(IntentPushResetMixin, TestCase):
    """Unit tests for _push_static_route_intent_for_device."""

    @classmethod
    def setUpTestData(cls):
        mfg = Manufacturer.objects.create(name="SrSigMfg", slug="srsigmfg")
        dt = DeviceType.objects.create(manufacturer=mfg, model="SrSigDev", slug="srssigdev")
        role = DeviceRole.objects.create(name="SrSigRole", slug="srssigrole")
        site = Site.objects.create(name="SrSigSite", slug="srssigsite")
        cls.device = Device.objects.create(name="sr-sig-router", device_type=dt, role=role, site=site)

    def _make_mgmt(self, adapter_device_id=42):
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

        inst, _ = NSOInstance.objects.get_or_create(
            name="sr-sig-inst",
            defaults={"adapter_instance_id": "sr-sig-inst"},
        )
        mgmt, created = NSODeviceManagement.objects.get_or_create(
            device=self.device,
            defaults={
                "nso_instance": inst,
                "nso_device_name": "nso-sr-sig",
                "adapter_device_id": adapter_device_id,
            },
        )
        if created and mgmt.adapter_device_id is not None:
            mark_link_served(mgmt, adapter_device_id=mgmt.adapter_device_id, source_epoch=None)
        return mgmt

    def _make_state(self, mgmt, prefix="10.0.0.0/8", next_hop="192.168.1.1", vrf=None, status="accepted"):
        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.models import NSOStaticRouteState

        sr, _ = StaticRoute.objects.get_or_create(
            prefix=prefix,
            next_hop=next_hop,
            vrf=vrf,
            defaults={"metric": 1},
        )
        # Brownfield setup mirrors reconcile (under suppress) so the greenfield
        # assign-signal doesn't auto-own the route before we set the desired status.
        _assign_without_push(sr, self.device)
        return acquire_overlay(
            NSOStaticRouteState,
            management=mgmt,
            static_route=sr,
            status=status,
            nso_prefix=prefix,
            nso_next_hop=next_hop,
        )

    def test_pushes_accepted_routes(self):
        """Accepted routes are included in the intent push payload."""
        from netbox_nso_plugin.delivery import deliver

        mgmt = self._make_mgmt()
        self._make_state(mgmt, status="accepted")  # create before patch to avoid signal double-call

        with patch(PUT) as mock_push:
            deliver("static_route", self.device.pk, mgmt.adapter_device_id)

            mock_push.assert_called_once()
            args = mock_push.call_args[0]
            assert args[0] == mgmt.adapter_device_id
            routes = args[1]
            assert len(routes) == 1
            assert routes[0]["prefix"] == "10.0.0.0/8"
            assert routes[0]["next_hop"] == "192.168.1.1"
            assert routes[0]["vrf"] == ""

    def test_nokia_default_metric_is_still_sent(self):
        """The plugin always sends ``metric`` — omission means CLEAR, NED-agnostically.

        Suppressing Nokia's ``metric == 5`` made an edit 3 → 5 arrive as an absent field,
        which the adapter reads as a clear: the store ends holding NULL against NetBox's 5
        and a networked retract job is enqueued. Sending 5 costs nothing on the device —
        the SR OS writer takes the identical branch for ``None`` and ``5``
        (``static_route_reconciler/main.py:1493-1498``) and the exporter suppresses the
        default on the way back (``network_state_export/static_route.py:486-488``).
        """
        from netbox_nso_plugin.delivery import deliver
        from netbox_nso_plugin.models import NSOPlatformNedMapping

        platform = Platform.objects.create(name="Static push Nokia", slug="static-push-nokia")
        NSOPlatformNedMapping.objects.create(platform=platform, ned_id="timos-nc-23.10")
        self.device.platform = platform
        self.device.save(update_fields=["platform"])
        mgmt = self._make_mgmt()
        state = self._make_state(mgmt, status="accepted")
        state.static_route.metric = 3
        state.static_route.save(update_fields=["metric"])

        with patch(PUT) as put:
            deliver("static_route", self.device.pk, mgmt.adapter_device_id)
        assert put.call_args.args[1][0]["metric"] == 3

        state.static_route.metric = 5
        state.static_route.save(update_fields=["metric"])

        with patch(PUT) as put:
            deliver("static_route", self.device.pk, mgmt.adapter_device_id)

        route = put.call_args.args[1][0]
        assert route["metric"] == 5

    def test_pushes_apply_failed_routes(self):
        """apply_failed rows stay in the push: intent is still owned (retry-eligible), and
        the adapter PUT is full-replace — skipping them would drop their mirror rows."""
        from netbox_nso_plugin.delivery import deliver

        mgmt = self._make_mgmt()
        self._make_state(mgmt, status="apply_failed")

        with patch(PUT) as mock_push:
            deliver("static_route", self.device.pk, mgmt.adapter_device_id)

            mock_push.assert_called_once()
            routes = mock_push.call_args[0][1]
            assert len(routes) == 1
            assert routes[0]["prefix"] == "10.0.0.0/8"

    def test_excludes_non_accepted_routes(self):
        """Routes with status=imported are excluded from the intent push."""
        from netbox_nso_plugin.delivery import deliver

        mgmt = self._make_mgmt()
        self._make_state(mgmt, prefix="172.16.0.0/12", next_hop="10.0.0.1", status="imported")

        with patch(PUT) as mock_push:
            deliver("static_route", self.device.pk, mgmt.adapter_device_id)

            mock_push.assert_called_once()
            routes = mock_push.call_args[0][1]
            assert routes == []

    def test_excludes_interface_only_next_hop(self):
        """Routes with no IP next-hop (interface-only) are skipped."""
        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.delivery import deliver
        from netbox_nso_plugin.models import NSOStaticRouteState

        mgmt = self._make_mgmt()
        sr, _ = StaticRoute.objects.get_or_create(
            prefix="192.168.50.0/24",
            next_hop="198.18.0.1",
            vrf=None,
            defaults={"metric": 1, "interface_next_hop": "GigabitEthernet0/0"},
        )
        sr.devices.add(self.device)
        acquire_overlay(
            NSOStaticRouteState,
            management=mgmt,
            static_route=sr,
            status="accepted",
            nso_prefix="192.168.50.0/24",
        )

        StaticRoute.objects.filter(pk=sr.pk).update(next_hop=None)  # Model native drift after acquisition.
        with patch(PUT) as mock_push:
            deliver("static_route", self.device.pk, mgmt.adapter_device_id)

            mock_push.assert_called_once()
            routes = mock_push.call_args[0][1]
            assert routes == []

    def test_an_adapter_failure_is_recorded_and_left_for_the_drain_to_isolate(self):
        """The swallow moved to the drain (#1503 Appendix O): the send itself fails fast."""
        from netbox_nso_plugin.delivery import deliver
        from netbox_nso_plugin.models import NSODeviceManagement

        mgmt = self._make_mgmt()
        self._make_state(mgmt, prefix="10.1.0.0/16", next_hop="10.0.0.2", status="accepted")

        with patch(PUT, side_effect=ConnectionError("boom")):
            with self.assertRaises(ConnectionError):
                deliver("static_route", self.device.pk, mgmt.adapter_device_id)

        assert "static_route" in (NSODeviceManagement.objects.get(pk=mgmt.pk).intent_push_errors or {})

    def test_a_typed_adapter_refusal_is_recorded_the_same_way(self):
        """The recorded failure must not depend on which exception the client raises.

        A raw ConnectionError is the transport dying under the client; AdapterError is what
        the client raises for everything it converts, and it is by far the commoner one on
        this path. Both must reach the drain and both must leave the scope recorded.
        """
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.delivery import deliver
        from netbox_nso_plugin.models import NSODeviceManagement

        mgmt = self._make_mgmt()
        self._make_state(mgmt, prefix="10.2.0.0/16", next_hop="10.0.0.3", status="accepted")

        with patch(PUT, side_effect=AdapterError("adapter unreachable", code="nso_unreachable")):
            with self.assertRaises(AdapterError):
                deliver("static_route", self.device.pk, mgmt.adapter_device_id)

        assert "static_route" in (NSODeviceManagement.objects.get(pk=mgmt.pk).intent_push_errors or {})


class TestOnStaticRouteStateSave(IntentPushDeliveryMixin, TestCase):
    """Tests for _on_static_route_state_save signal handler."""

    @classmethod
    def setUpTestData(cls):
        mfg = Manufacturer.objects.create(name="SrSaveMfg", slug="srsavemfg")
        dt = DeviceType.objects.create(manufacturer=mfg, model="SrSaveDev", slug="srsavedev")
        role = DeviceRole.objects.create(name="SrSaveRole", slug="srsaverole")
        site = Site.objects.create(name="SrSaveSite", slug="srsavesite")
        cls.device = Device.objects.create(name="sr-save-router", device_type=dt, role=role, site=site)

    def _make_mgmt(self):
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

        inst, _ = NSOInstance.objects.get_or_create(
            name="sr-save-inst",
            defaults={"adapter_instance_id": "sr-save-inst"},
        )
        mgmt, created = NSODeviceManagement.objects.get_or_create(
            device=self.device,
            defaults={
                "nso_instance": inst,
                "nso_device_name": "nso-sr-save",
                "adapter_device_id": 99,
            },
        )
        if created and mgmt.adapter_device_id is not None:
            mark_link_served(mgmt, adapter_device_id=mgmt.adapter_device_id, source_epoch=None)
        return mgmt

    def _make_route(self, prefix="10.20.0.0/16", next_hop="10.0.0.1"):
        from netbox_routing.models import StaticRoute

        sr, _ = StaticRoute.objects.get_or_create(
            prefix=prefix,
            next_hop=next_hop,
            vrf=None,
            defaults={"metric": 1},
        )
        _assign_without_push(sr, self.device)
        return sr

    def test_foreign_state_save_does_not_trigger_intent_push(self):
        """A save event outside the exact writer is not ownership evidence."""
        from netbox_nso_plugin.models import NSOStaticRouteState

        mgmt = self._make_mgmt()
        sr = self._make_route()

        with patch(PUT) as mock_push:
            state = NSOStaticRouteState(
                management=mgmt,
                static_route=sr,
                status="accepted",
                nso_prefix="10.20.0.0/16",
                nso_next_hop="10.0.0.1",
            )
            with self.captureOnCommitCallbacks(execute=True):
                _invoke_static_route_state_save(state)
            mock_push.assert_not_called()

    def test_an_unlinked_row_queues_the_work_and_sends_nothing(self):
        """#1930: an unlinked row records the work; the drain parks it until the link is ready."""
        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance, NSOIntentOutboxEntry, NSOStaticRouteState
        from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_save, renderer_writes

        inst, _ = NSOInstance.objects.get_or_create(
            name="sr-noid-inst",
            defaults={"adapter_instance_id": "sr-noid-inst"},
        )
        dt = DeviceType.objects.get(slug="srsavedev")
        role = DeviceRole.objects.get(slug="srsaverole")
        site = Site.objects.get(slug="srsavesite")
        extra_dev = Device.objects.create(name="sr-noid-router", device_type=dt, role=role, site=site)
        mgmt = NSODeviceManagement.objects.create(
            device=extra_dev,
            nso_instance=inst,
            nso_device_name="nso-sr-noid",
            adapter_device_id=None,
        )
        sr = StaticRoute.objects.create(prefix="198.18.0.0/24", next_hop="198.18.1.1", metric=1)
        _assign_without_push(sr, extra_dev)
        state = NSOStaticRouteState(management=mgmt, static_route=sr, status="accepted", accepted_at=ACCEPTED_AT)

        with patch(PUT) as mock_push:
            with self.captureOnCommitCallbacks(execute=True):
                with renderer_writes(
                    RendererMutationPlan.build(
                        grant=OwnershipGrant("create"),
                        saves=[planned_save(state, force_insert=True, natural_key=("management", "static_route"))],
                    )
                ) as writer:
                    writer.save(state, force_insert=True)
            self.assertTrue(NSOStaticRouteState.objects.filter(pk=state.pk, management=mgmt, static_route=sr).exists())
            self.assertTrue(NSOIntentOutboxEntry.objects.filter(device=extra_dev, scope="static_route").exists())
            mock_push.assert_not_called()


class TestForeignStaticRouteEvents(IntentPushDeliveryMixin, TestCase):
    """Native route events outside the exact writer do not acquire or retire intent."""

    @classmethod
    def setUpTestData(cls):
        mfg = Manufacturer.objects.create(name="GfMfg", slug="gfmfg")
        dt = DeviceType.objects.create(manufacturer=mfg, model="GfDev", slug="gfdev")
        role = DeviceRole.objects.create(name="GfRole", slug="gfrole")
        site = Site.objects.create(name="GfSite", slug="gfsite")
        cls.device = Device.objects.create(name="gf-router", device_type=dt, role=role, site=site)

    def _mgmt(self):
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

        inst, _ = NSOInstance.objects.get_or_create(name="gf-inst", defaults={"adapter_instance_id": "gf-inst"})
        mgmt, created = NSODeviceManagement.objects.get_or_create(
            device=self.device,
            defaults={"nso_instance": inst, "nso_device_name": "nso-gf", "adapter_device_id": 77},
        )
        if created and mgmt.adapter_device_id is not None:
            mark_link_served(mgmt, adapter_device_id=mgmt.adapter_device_id, source_epoch=None)
        return mgmt

    def test_assign_device_does_not_own_or_push(self):
        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.models import NSOStaticRouteState

        mgmt = self._mgmt()
        sr = StaticRoute.objects.create(prefix="10.9.9.0/24", next_hop="10.0.0.9", metric=1)

        with patch(PUT) as mock_push:
            with self.captureOnCommitCallbacks(execute=True):
                sr.devices.add(self.device)  # operator assignment (not suppressed)
            self.assertFalse(NSOStaticRouteState.objects.filter(management=mgmt, static_route=sr).exists())
            mock_push.assert_not_called()

    def test_unassign_device_does_not_retire_overlay_or_push(self):
        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.models import NSOStaticRouteState

        mgmt = self._mgmt()
        sr = StaticRoute.objects.create(prefix="10.9.10.0/24", next_hop="10.0.0.10", metric=1)
        sr.devices.add(self.device)
        state = acquire_overlay(NSOStaticRouteState, management=mgmt, static_route=sr, status="accepted")

        with patch(PUT) as mock_push:
            with self.captureOnCommitCallbacks(execute=True):
                sr.devices.remove(self.device)
            self.assertTrue(NSOStaticRouteState.objects.filter(pk=state.pk).exists())
            mock_push.assert_not_called()

    def test_clear_devices_does_not_retire_overlay_or_push(self):
        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.models import NSOStaticRouteState

        mgmt = self._mgmt()
        sr = StaticRoute.objects.create(prefix="10.9.12.0/24", next_hop="10.0.0.12", metric=1)
        sr.devices.add(self.device)
        state = acquire_overlay(NSOStaticRouteState, management=mgmt, static_route=sr, status="accepted")

        with patch(PUT) as mock_push:
            with self.captureOnCommitCallbacks(execute=True):
                sr.devices.clear()  # pk_set=None on post_clear
            self.assertTrue(NSOStaticRouteState.objects.filter(pk=state.pk).exists())
            mock_push.assert_not_called()

    def test_clear_devices_inside_the_exact_writer_is_a_protocol_error(self):
        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.intent_state import IntentMutationProtocolError
        from netbox_nso_plugin.models import NSOStaticRouteState
        from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_m2m_set, renderer_writes

        mgmt = self._mgmt()
        sr = StaticRoute.objects.create(prefix="10.9.13.0/24", next_hop="10.0.0.13", metric=1)
        _assign_without_push(sr, self.device)
        acquire_overlay(NSOStaticRouteState, management=mgmt, static_route=sr, status="accepted")
        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("create"), m2m_writes=(planned_m2m_set(sr, "devices", ()),)
        )

        with patch(PUT):
            with self.assertRaisesRegex(IntentMutationProtocolError, "bypassed the active renderer writer"):
                with renderer_writes(plan):
                    sr.devices.clear()

        self.assertTrue(
            StaticRoute.devices.through.objects.filter(staticroute_id=sr.pk, device_id=self.device.pk).exists()
        )

    def test_removing_the_last_device_through_the_writer_schedules_the_shrink(self):
        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.models import NSOIntentOutboxEntry, NSOStaticRouteState
        from netbox_nso_plugin.renderer_writer import RendererMutationPlan, planned_m2m_set, renderer_writes

        mgmt = self._mgmt()
        sr = StaticRoute.objects.create(prefix="10.9.14.0/24", next_hop="10.0.0.14", metric=1)
        _assign_without_push(sr, self.device)
        acquire_overlay(NSOStaticRouteState, management=mgmt, static_route=sr, status="accepted")
        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("create"), m2m_writes=(planned_m2m_set(sr, "devices", ()),)
        )

        self.assertIn((self.device.pk, "static_route"), plan.content_keys)
        baseline_entries = set(NSOIntentOutboxEntry.objects.values_list("pk", flat=True))

        with patch(PUT):
            with self.captureOnCommitCallbacks(execute=True):
                with renderer_writes(plan) as writer:
                    writer.m2m_set(sr, "devices", ())

        self.assertFalse(
            StaticRoute.devices.through.objects.filter(staticroute_id=sr.pk, device_id=self.device.pk).exists()
        )
        self.assertTrue(
            NSOIntentOutboxEntry.objects.filter(device=self.device, scope="static_route")
            .exclude(pk__in=baseline_entries)
            .exists()
        )

    def test_delete_route_only_applies_the_database_cascade(self):
        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.models import NSOStaticRouteState

        mgmt = self._mgmt()
        sr = StaticRoute.objects.create(prefix="10.9.11.0/24", next_hop="10.0.0.11", metric=1)
        with patch(PUT), self.captureOnCommitCallbacks(execute=True):
            sr.devices.add(self.device)

        state = NSOStaticRouteState.objects.create(management=mgmt, static_route=sr, status="imported")
        state_pk = state.pk
        self.assertTrue(NSOStaticRouteState.objects.filter(pk=state_pk).exists())

        with patch(PUT) as mock_push:
            with self.captureOnCommitCallbacks(execute=True):
                sr.delete()
            self.assertFalse(NSOStaticRouteState.objects.filter(pk=state_pk).exists())
            mock_push.assert_not_called()


class _StaticRouteWireCase:
    def setUp(self):
        super().setUp()
        mfg = Manufacturer.objects.create(name="SrGenMfg", slug="srgenmfg")
        self.dt = DeviceType.objects.create(manufacturer=mfg, model="SrGenDev", slug="srgendev")
        self.role = DeviceRole.objects.create(name="SrGenRole", slug="srgenrole")
        self.site = Site.objects.create(name="SrGenSite", slug="srgensite")
        self.device = Device.objects.create(name="sr-gen-router", device_type=self.dt, role=self.role, site=self.site)

    def _mgmt(self):
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

        inst, _ = NSOInstance.objects.get_or_create(name="sr-gen-inst", defaults={"adapter_instance_id": "sr-gen-inst"})
        mgmt, created = NSODeviceManagement.objects.get_or_create(
            device=self.device,
            defaults={"nso_instance": inst, "nso_device_name": "nso-sr-gen", "adapter_device_id": 4242},
        )
        if created and mgmt.adapter_device_id is not None:
            mark_link_served(mgmt, adapter_device_id=mgmt.adapter_device_id, source_epoch=None)
        return mgmt

    def _state(self, mgmt, prefix, next_hop, *, generation=0, next_hop_is_none=False):
        from netbox_routing.models import StaticRoute

        from netbox_nso_plugin.models import NSOStaticRouteState

        sr = StaticRoute.objects.create(
            prefix=prefix,
            next_hop="198.18.0.42" if next_hop_is_none else next_hop,
            metric=1,
            interface_next_hop="GigabitEthernet0/0" if next_hop_is_none else "",
        )
        _assign_without_push(sr, self.device)
        state = acquire_overlay(
            NSOStaticRouteState,
            management=mgmt,
            static_route=sr,
            status="accepted",
            nso_prefix=prefix,
            nso_next_hop="" if next_hop_is_none else next_hop,
            intent_generation=generation,
        )
        if next_hop_is_none:
            StaticRoute.objects.filter(pk=sr.pk).update(next_hop=None)
        trust_scope(self.device, mgmt, "static_route")
        return state


class TestStaticRouteIntentGenerationOnTheWire(_StaticRouteWireCase, IntentPushResetMixin, TestCase):
    """#1396 R3 P1 — ``route_id`` + ``generation`` in the push, and the echoed expectation."""

    def test_push_names_the_netbox_pk_and_the_allocated_generation(self):
        """P1.1 — the pk is what opens the fence; the generation is what a result correlates on."""
        from netbox_nso_plugin.delivery import deliver
        from netbox_nso_plugin.intent_generation import allocate_intent_generation

        mgmt = self._mgmt()
        generation = allocate_intent_generation()
        state = self._state(mgmt, "10.40.0.0/16", "10.0.0.40", generation=generation)

        with patch(PUT) as put:
            deliver("static_route", self.device.pk, mgmt.adapter_device_id)

        route = put.call_args.args[1][0]
        assert route["route_id"] == state.static_route.pk
        assert route["generation"] == generation
        # Keep every route identity field and the explicit acceptance time.
        assert set(route) == {
            "vrf",
            "prefix",
            "next_hop",
            "permanent",
            "tag",
            "metric",
            "route_id",
            "generation",
            "accepted_at",
        }

    def test_the_unallocated_sentinel_goes_on_the_wire_as_null(self):
        """``0`` means "never allocated" — putting it on the wire would let a result correlate
        with a generation that names nothing, which is exactly what the sentinel exists to
        prevent."""
        from netbox_nso_plugin.delivery import deliver

        mgmt = self._mgmt()
        self._state(mgmt, "10.41.0.0/16", "10.0.0.41", generation=0)

        with patch(PUT) as put:
            deliver("static_route", self.device.pk, mgmt.adapter_device_id)

        route = put.call_args.args[1][0]
        assert route["generation"] is None
        assert route["route_id"] is not None

    def test_interface_only_route_is_still_skipped(self):
        """P1.2 — having a pk does not make an unsupported route pushable."""
        from netbox_nso_plugin.delivery import deliver

        mgmt = self._mgmt()
        self._state(mgmt, "10.42.0.0/16", None, next_hop_is_none=True)

        with patch(PUT) as put:
            deliver("static_route", self.device.pk, mgmt.adapter_device_id)

        assert put.call_args.args[1] == []

    def test_the_push_returns_the_adapter_response(self):
        """A push must be able to say *failed* rather than *acknowledged* — the fleet driver
        and every settlement expectation are built on that distinction."""
        from netbox_nso_plugin.delivery import deliver

        mgmt = self._mgmt()
        self._state(mgmt, "10.44.0.0/16", "10.0.0.44")
        response = {"device_id": 4242, "count": 1, "routes": []}

        with patch(PUT, return_value=response):
            assert deliver("static_route", self.device.pk, mgmt.adapter_device_id) == response

        # A failure is an exception now, which is how the claim tells the two apart (§4.2).
        with patch(PUT, side_effect=ConnectionError("boom")), self.assertRaises(ConnectionError):
            deliver("static_route", self.device.pk, mgmt.adapter_device_id)

    def test_the_echo_records_the_expectation_for_the_generation_pushed(self):
        from netbox_nso_plugin.delivery import deliver
        from netbox_nso_plugin.intent_generation import allocate_intent_generation

        mgmt = self._mgmt()
        generation = allocate_intent_generation()
        state = self._state(mgmt, "10.45.0.0/16", "10.0.0.45", generation=generation)
        response = {
            "device_id": 4242,
            "count": 1,
            "routes": [{"route_id": state.static_route.pk, "generation": generation, "fingerprint": "f00d"}],
        }

        with patch(PUT, return_value=response):
            deliver("static_route", self.device.pk, mgmt.adapter_device_id)

        state.refresh_from_db()
        assert state.expected_generation == generation
        assert state.expected_fingerprint == "f00d"

    def test_an_echo_for_an_unallocated_row_records_nothing(self):
        """A row still on the sentinel has no generation to correlate — recording a fingerprint
        for it would create an expectation nothing can legitimately match."""
        from netbox_nso_plugin.delivery import deliver

        mgmt = self._mgmt()
        state = self._state(mgmt, "10.47.0.0/16", "10.0.0.47", generation=0)
        response = {
            "device_id": 4242,
            "count": 1,
            "routes": [{"route_id": state.static_route.pk, "generation": None, "fingerprint": "nope"}],
        }

        with patch(PUT, return_value=response):
            deliver("static_route", self.device.pk, mgmt.adapter_device_id)

        state.refresh_from_db()
        assert state.expected_generation is None
        assert state.expected_fingerprint == ""

    def test_the_echo_only_reaches_the_device_that_was_pushed(self):
        """A ``StaticRoute`` is shared across devices by M2M, so two overlays can carry the same
        ``route_id`` at the same generation. Without the device predicate, A's echo would write
        B's expectation and B could settle green on A's apply result."""
        from netbox_nso_plugin.delivery import deliver
        from netbox_nso_plugin.intent_generation import allocate_intent_generation
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance, NSOStaticRouteState

        mgmt = self._mgmt()
        generation = allocate_intent_generation()
        state = self._state(mgmt, "10.48.0.0/16", "10.0.0.48", generation=generation)

        other = Device.objects.create(name="sr-gen-router-2", device_type=self.dt, role=self.role, site=self.site)
        inst = NSOInstance.objects.get(name="sr-gen-inst")
        other_mgmt = NSODeviceManagement.objects.create(
            device=other, nso_instance=inst, nso_device_name="nso-sr-gen-2", adapter_device_id=4243
        )
        _assign_without_push(state.static_route, other)
        other_state, _ = update_or_acquire_overlay(
            NSOStaticRouteState,
            management=other_mgmt,
            static_route=state.static_route,
            defaults={"status": "accepted", "intent_generation": generation},
        )

        response = {
            "device_id": 4242,
            "count": 1,
            "routes": [{"route_id": state.static_route.pk, "generation": generation, "fingerprint": "f00d"}],
        }
        with patch(PUT, return_value=response):
            deliver("static_route", self.device.pk, mgmt.adapter_device_id)

        state.refresh_from_db()
        other_state.refresh_from_db()
        assert state.expected_generation == generation
        assert state.expected_fingerprint == "f00d"
        assert other_state.expected_generation is None
        assert other_state.expected_fingerprint == ""

    def test_the_armed_field_list_names_every_field_the_arming_helper_writes(self):
        """The accept views persist the armed generation with an explicit field list. A field the
        helper gains that the list does not name is armed in memory and dropped on save, so the
        list has to be derived from one exported constant instead of restated per call site."""
        from netbox_nso_plugin.signals import _STATIC_ROUTE_ARMED_FIELDS, _arm_static_route_generation

        mgmt = self._mgmt()
        state = self._state(mgmt, "10.49.0.0/16", "10.0.0.49", generation=0)
        state.last_apply_error = "boom"
        state.last_result_advisory = "advice"
        before = {field.name: getattr(state, field.name) for field in state._meta.concrete_fields}

        _arm_static_route_generation(state)

        changed = {name for name, value in before.items() if getattr(state, name) != value}
        assert changed == set(_STATIC_ROUTE_ARMED_FIELDS)


class TestStaticRouteIntentGenerationRace(
    _StaticRouteWireCase,
    _CascadeFlushMixin,
    IntentPushResetMixin,
    TransactionTestCase,
):
    def test_a_response_naming_a_superseded_generation_records_nothing(self):
        """P1.9 — the PUT commits before it answers, so an edit can bump the generation between
        the request and the response. Writing the stale echo would make the *next* result settle
        content the operator has already replaced."""
        from netbox_nso_plugin.delivery import deliver
        from netbox_nso_plugin.intent_generation import allocate_intent_generation

        mgmt = self._mgmt()
        pushed = allocate_intent_generation()
        state = self._state(mgmt, "10.46.0.0/16", "10.0.0.46", generation=pushed)
        newer = allocate_intent_generation()

        def _bump_then_answer(*args, **kwargs):
            # The concurrent edit lands while the request is in flight.
            from ._outbox_case import content_bulk_update

            content_bulk_update(state, intent_generation=newer)
            return {
                "device_id": 4242,
                "count": 1,
                "routes": [{"route_id": state.static_route.pk, "generation": pushed, "fingerprint": "stale"}],
            }

        with patch(PUT, side_effect=_bump_then_answer):
            deliver("static_route", self.device.pk, mgmt.adapter_device_id)

        state.refresh_from_db()
        assert state.intent_generation == newer
        assert state.expected_generation is None
        assert state.expected_fingerprint == ""
