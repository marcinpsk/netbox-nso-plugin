# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""Tests for: Nokia L2 SAP intent push signals."""

from unittest.mock import patch

from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Site
from django.test import TestCase

from ._link_case import mark_link_served
from ._ownership_case import acquire_overlay, save_overlay_fixture
from .mixins import IntentPushDeliveryMixin, IntentPushResetMixin


class TestPushL2SapIntentForDevice(IntentPushResetMixin, TestCase):
    """Unit tests for _push_l2_sap_intent_for_device."""

    @classmethod
    def setUpTestData(cls):
        mfg = Manufacturer.objects.create(name="L2SigMfg", slug="l2sigmfg")
        dt = DeviceType.objects.create(manufacturer=mfg, model="L2SigDev", slug="l2sigdev")
        role = DeviceRole.objects.create(name="L2SigRole", slug="l2sigrole")
        site = Site.objects.create(name="L2SigSite", slug="l2sigsite")
        cls.device = Device.objects.create(name="l2-sig-router", device_type=dt, role=role, site=site)

    def _make_mgmt(self, adapter_device_id=42):
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

        inst, _ = NSOInstance.objects.get_or_create(
            name="l2-sig-inst",
            defaults={"adapter_instance_id": "l2-sig-inst"},
        )
        management, created = NSODeviceManagement.objects.get_or_create(
            device=self.device,
            defaults={
                "nso_instance": inst,
                "nso_device_name": "nso-l2-sig",
                "adapter_device_id": adapter_device_id,
                "manage_l2": True,
            },
        )
        if created and management.adapter_device_id is not None:
            mark_link_served(management, source_epoch=None)
        return management

    def _make_state(self, mgmt, service_name="TL", sap_id="lag-60:3999", status="accepted"):
        from netbox_nso_plugin.models import NSOL2SapState

        return acquire_overlay(
            NSOL2SapState,
            management=mgmt,
            service_name=service_name,
            service_type="epipe",
            sap_id=sap_id,
            port="lag-60",
            outer_tag=3999,
            status=status,
        )

    def test_pushes_accepted_saps(self):
        """Accepted SAPs are included in the intent push payload."""
        from netbox_nso_plugin.delivery import deliver

        mgmt = self._make_mgmt()
        self._make_state(mgmt, status="accepted")

        with patch("netbox_nso_plugin.adapter_client.put_l2_sap_intent") as mock_push:
            deliver("l2_sap", self.device.pk, mgmt.adapter_device_id)

            mock_push.assert_called_once()
            args = mock_push.call_args[0]
            assert args[0] == mgmt.adapter_device_id
            saps = args[1]
            assert len(saps) == 1
            assert saps[0]["service_name"] == "TL"
            assert saps[0]["service_type"] == "epipe"
            assert saps[0]["sap_id"] == "lag-60:3999"
            assert saps[0]["outer_tag"] == 3999

    def test_excludes_non_accepted_saps(self):
        """SAPs with status=imported are excluded from the intent push."""
        from netbox_nso_plugin.delivery import deliver

        mgmt = self._make_mgmt()
        self._make_state(mgmt, sap_id="lag-60:1", status="imported")

        with patch("netbox_nso_plugin.adapter_client.put_l2_sap_intent") as mock_push:
            deliver("l2_sap", self.device.pk, mgmt.adapter_device_id)

            mock_push.assert_called_once()
            assert mock_push.call_args[0][1] == []

    def test_an_adapter_failure_is_recorded_and_left_for_the_drain_to_isolate(self):
        """The swallow moved to the drain (#1503 Appendix O): the send itself fails fast."""
        from netbox_nso_plugin.delivery import deliver
        from netbox_nso_plugin.models import NSODeviceManagement

        mgmt = self._make_mgmt()
        self._make_state(mgmt, status="accepted")

        with patch("netbox_nso_plugin.adapter_client.put_l2_sap_intent", side_effect=ConnectionError("boom")):
            with self.assertRaises(ConnectionError):
                deliver("l2_sap", self.device.pk, mgmt.adapter_device_id)

        assert "l2_sap" in (NSODeviceManagement.objects.get(pk=mgmt.pk).intent_push_errors or {})

    def test_an_adapter_error_is_recorded_with_its_code_and_propagates(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.delivery import deliver
        from netbox_nso_plugin.models import NSODeviceManagement

        mgmt = self._make_mgmt()
        self._make_state(mgmt, status="accepted")
        error = AdapterError("rejected", code="validation_error")

        with patch("netbox_nso_plugin.adapter_client.put_l2_sap_intent", side_effect=error):
            with self.assertRaises(AdapterError) as raised:
                deliver("l2_sap", self.device.pk, mgmt.adapter_device_id)

        assert raised.exception is error
        errors = NSODeviceManagement.objects.get(pk=mgmt.pk).intent_push_errors or {}
        assert errors["l2_sap"]["code"] == "validation_error"


class TestOnL2SapStateSave(IntentPushDeliveryMixin, TestCase):
    """Tests for _on_l2_sap_state_save signal handler."""

    @classmethod
    def setUpTestData(cls):
        mfg = Manufacturer.objects.create(name="L2SaveMfg", slug="l2savemfg")
        dt = DeviceType.objects.create(manufacturer=mfg, model="L2SaveDev", slug="l2savedev")
        role = DeviceRole.objects.create(name="L2SaveRole", slug="l2saverole")
        site = Site.objects.create(name="L2SaveSite", slug="l2savesite")
        cls.device = Device.objects.create(name="l2-save-router", device_type=dt, role=role, site=site)

    def _make_mgmt(self):
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

        inst, _ = NSOInstance.objects.get_or_create(
            name="l2-save-inst",
            defaults={"adapter_instance_id": "l2-save-inst"},
        )
        management, created = NSODeviceManagement.objects.get_or_create(
            device=self.device,
            defaults={
                "nso_instance": inst,
                "nso_device_name": "nso-l2-save",
                "adapter_device_id": 99,
                "manage_l2": True,
            },
        )
        if created and management.adapter_device_id is not None:
            mark_link_served(management, source_epoch=None)
        return management

    def test_foreign_save_does_not_trigger_intent_push(self):
        """A foreign overlay save is not ownership evidence."""
        from netbox_nso_plugin.models import NSOL2SapState
        from netbox_nso_plugin.signals import suppress_intent_push

        mgmt = self._make_mgmt()

        state = NSOL2SapState(
            management=mgmt,
            service_name="TL",
            service_type="epipe",
            sap_id="lag-60:3999",
            port="lag-60",
            status="accepted",
        )
        with suppress_intent_push():
            save_overlay_fixture(state)
        with patch("netbox_nso_plugin.adapter_client.put_l2_sap_intent") as mock_push:
            with self.captureOnCommitCallbacks(execute=True):
                state.save()
            mock_push.assert_not_called()

    def test_no_push_when_no_adapter_device_id(self):
        """No push when management.adapter_device_id is None."""
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance, NSOL2SapState

        inst, _ = NSOInstance.objects.get_or_create(
            name="l2-noid-inst",
            defaults={"adapter_instance_id": "l2-noid-inst"},
        )
        dt = DeviceType.objects.get(slug="l2savedev")
        role = DeviceRole.objects.get(slug="l2saverole")
        site = Site.objects.get(slug="l2savesite")
        extra_dev = Device.objects.create(name="l2-noid-router", device_type=dt, role=role, site=site)
        mgmt = NSODeviceManagement.objects.create(
            device=extra_dev,
            nso_instance=inst,
            nso_device_name="nso-l2-noid",
            adapter_device_id=None,
        )
        state = NSOL2SapState(management=mgmt, service_name="TL", service_type="epipe", sap_id="x:1", status="accepted")

        with patch("netbox_nso_plugin.adapter_client.put_l2_sap_intent") as mock_push:
            with self.captureOnCommitCallbacks(execute=True):
                save_overlay_fixture(state)
            mock_push.assert_not_called()
