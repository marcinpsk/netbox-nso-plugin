# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""Unit tests for the adapter_client public functions and model helpers."""

import unittest
from unittest.mock import patch

from ._adapter_http import make_response, make_session

_RESOLVED_CONFIG = {
    "url": "http://adapter",
    "token": "test-token",
    "verify_tls": True,
    "ca_cert_path": None,
    "timeout": 30,
}


def _mock_response(status_code=200, json_data=None):
    return make_response(status_code, json_data)


_LINKED = {
    "device_id": 5,
    "source_epoch": 2,
    "link_seq": 1312,
    "control_link_seq": 1312,
    "created": False,
    "rebound": False,
    "identity_changed": True,
    "sync_job_id": 99,
}


class TestAdapterClientLink(unittest.TestCase):
    """The #1930 link surface: PUT and DELETE .../link and the link fence read."""

    def _session(self, status, payload):
        session = make_session()
        session.request.return_value = _mock_response(status, payload)
        return session

    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_RESOLVED_CONFIG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_link_device_sends_the_sequence_header_and_waits_40_seconds(self, mock_session_cls, _cfg):
        from netbox_nso_plugin.adapter_client import link_device

        mock_session_cls.return_value = session = self._session(200, _LINKED)
        body = {"management_key": 17}
        self.assertEqual(link_device(42, body, link_seq=1312), _LINKED)
        method, url = session.request.call_args.args
        kwargs = session.request.call_args.kwargs
        self.assertEqual((method, url), ("PUT", "http://adapter/api/v1/netbox-devices/42/link"))
        self.assertEqual(kwargs["headers"]["X-Link-Seq"], "1312")
        self.assertEqual(kwargs["timeout"], (5, 40))
        self.assertEqual(kwargs["json"], body)

    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_RESOLVED_CONFIG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_a_malformed_link_answer_is_refused(self, mock_session_cls, _cfg):
        from netbox_nso_plugin.adapter_client import AdapterError, link_device, reset_session

        for broken in ({**_LINKED, "device_id": None}, {**_LINKED, "created": 1}, {**_LINKED, "control_link_seq": -1}):
            with self.subTest(broken=broken):
                # The client caches its session: a new one per case, so that each case sends its own answer.
                reset_session()
                mock_session_cls.return_value = self._session(200, broken)
                with self.assertRaises(AdapterError) as refused:
                    link_device(42, {}, link_seq=_LINKED["link_seq"])
                self.assertEqual(refused.exception.code, "invalid_response")

    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_RESOLVED_CONFIG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_a_link_refusal_carries_its_reason(self, mock_session_cls, _cfg):
        from netbox_nso_plugin.adapter_client import AdapterError, link_device

        mock_session_cls.return_value = self._session(
            409,
            {"error": {"code": "conflict", "message": "x", "detail": {"reason": "link_stale", "admitted_link_seq": 9}}},
        )
        with self.assertRaises(AdapterError) as refused:
            link_device(42, {}, link_seq=1)
        self.assertEqual((refused.exception.status_code, refused.exception.detail["reason"]), (409, "link_stale"))

    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_RESOLVED_CONFIG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_unlink_device_sends_a_delete_with_its_operation(self, mock_session_cls, _cfg):
        from netbox_nso_plugin.adapter_client import unlink_device

        answer = {"outcome": "retired", "device_id": 5, "link_seq": 1313}
        mock_session_cls.return_value = session = self._session(200, answer)
        body = {"retirement_id": 31, "management_key": 17, "expected_keys": [None]}
        self.assertEqual(unlink_device(42, body, link_seq=1313), answer)
        method, url = session.request.call_args.args
        self.assertEqual((method, url), ("DELETE", "http://adapter/api/v1/netbox-devices/42/link"))
        self.assertEqual(session.request.call_args.kwargs["headers"]["X-Link-Seq"], "1313")

    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_RESOLVED_CONFIG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_a_malformed_retirement_answer_is_refused(self, mock_session_cls, _cfg):
        from netbox_nso_plugin.adapter_client import AdapterError, reset_session, unlink_device

        for outcome in ("gone", [], {}):
            with self.subTest(outcome=outcome):
                reset_session()
                mock_session_cls.return_value = self._session(
                    200, {"outcome": outcome, "device_id": None, "link_seq": 1}
                )
                with self.assertRaises(AdapterError) as refused:
                    unlink_device(42, {}, link_seq=1)
                self.assertEqual(refused.exception.code, "invalid_response")

    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_RESOLVED_CONFIG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_an_answer_for_another_sequence_is_refused(self, mock_session_cls, _cfg):
        """F14: a link or retirement answer must carry the sequence of the request it answers."""
        from netbox_nso_plugin.adapter_client import AdapterError, link_device, reset_session, unlink_device

        mock_session_cls.return_value = self._session(200, {**_LINKED, "link_seq": 1311})
        with self.assertRaises(AdapterError) as refused:
            link_device(42, {}, link_seq=1312)
        self.assertEqual(refused.exception.code, "invalid_response")
        reset_session()
        for answered in (1312, True):
            with self.subTest(answered=answered):
                mock_session_cls.return_value = self._session(
                    200, {"outcome": "retired", "device_id": 5, "link_seq": answered}
                )
                reset_session()
                with self.assertRaises(AdapterError) as refused:
                    unlink_device(42, {}, link_seq=1313 if answered == 1312 else 1)
                self.assertEqual(refused.exception.code, "invalid_response")

    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_RESOLVED_CONFIG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_get_link_fence(self, mock_session_cls, _cfg):
        from netbox_nso_plugin.adapter_client import AdapterError, get_link_fence, reset_session

        mock_session_cls.return_value = self._session(200, {"max_link_seq": 1313})
        self.assertEqual(get_link_fence(), 1313)
        reset_session()
        mock_session_cls.return_value = self._session(200, {"max_link_seq": "1313"})
        with self.assertRaises(AdapterError):
            get_link_fence()

    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_RESOLVED_CONFIG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_an_intent_request_carries_the_link_control_sequence(self, mock_session_cls, _cfg):
        from netbox_nso_plugin import adapter_client

        mock_session_cls.return_value = session = self._session(200, {"count": 0})
        with adapter_client.link_control_seq(1312):
            adapter_client.put_vlan_intent(7, [])
        self.assertEqual(session.request.call_args.kwargs["headers"]["X-Link-Control-Seq"], "1312")
        with self.assertRaises(ValueError):
            adapter_client.link_control_seq(-1).__enter__()


class TestAdapterClientListNSODevices(unittest.TestCase):
    """Tests for adapter_client.list_nso_devices — enriched response shape."""

    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_RESOLVED_CONFIG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_list_nso_devices_returns_list_of_dicts(self, mock_session_cls, _cfg):
        """list_nso_devices returns list of dicts (not strings) after."""
        from netbox_nso_plugin.adapter_client import list_nso_devices

        session = make_session()
        session.request.return_value = _mock_response(
            200,
            [
                {
                    "name": "core-rtr-01",
                    "address": "10.0.0.1",
                    "ned_id": "cisco-ios-cli-6.95",
                    "platform": "ios",
                    "auth_group": "default",
                    "admin_state": "unlocked",
                    "onboarded": True,
                    "onboarded_device_id": 1,
                    "onboarded_netbox_device_id": 42,
                },
                {
                    "name": "edge-rtr-02",
                    "address": None,
                    "ned_id": None,
                    "platform": None,
                    "auth_group": None,
                    "admin_state": None,
                    "onboarded": False,
                    "onboarded_device_id": None,
                    "onboarded_netbox_device_id": None,
                },
            ],
        )
        mock_session_cls.return_value = session

        result = list_nso_devices("nso-dev")
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["name"], "core-rtr-01")
        self.assertEqual(result[0]["address"], "10.0.0.1")
        self.assertEqual(result[0]["platform"], "ios")
        self.assertTrue(result[0]["onboarded"])
        self.assertIsNone(result[1]["ned_id"])

    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_RESOLVED_CONFIG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_list_nso_devices_empty_returns_empty_list(self, mock_session_cls, _cfg):
        """list_nso_devices returns [] on empty adapter response."""
        from netbox_nso_plugin.adapter_client import list_nso_devices

        session = make_session()
        session.request.return_value = _mock_response(200, [])
        mock_session_cls.return_value = session

        self.assertEqual(list_nso_devices("nso-dev"), [])


class TestAdapterClientGetDeviceByNso(unittest.TestCase):
    """Tests for adapter_client.get_device_by_nso."""

    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_RESOLVED_CONFIG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_get_device_by_nso_hit_returns_dict(self, mock_session_cls, _cfg):
        """get_device_by_nso returns device dict on 200."""
        from netbox_nso_plugin.adapter_client import get_device_by_nso

        session = make_session()
        session.request.return_value = _mock_response(200, {"id": 17, "nso_device_name": "core-rtr-01"})
        mock_session_cls.return_value = session

        result = get_device_by_nso("nso-dev", "core-rtr-01")
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], 17)
        # Verify query params were passed
        _, kwargs = session.request.call_args
        self.assertEqual(kwargs["params"], {"instance": "nso-dev", "name": "core-rtr-01"})

    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_RESOLVED_CONFIG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_get_device_by_nso_miss_returns_none(self, mock_session_cls, _cfg):
        """get_device_by_nso returns None on 404 not_found."""
        from netbox_nso_plugin.adapter_client import AdapterError, get_device_by_nso  # noqa: F401

        session = make_session()
        session.request.return_value = _mock_response(
            404, {"error": {"code": "not_found", "message": "no device", "detail": {}}}
        )
        mock_session_cls.return_value = session

        result = get_device_by_nso("nso-dev", "no-such-router")
        self.assertIsNone(result)

    @patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=_RESOLVED_CONFIG)
    @patch("netbox_nso_plugin.adapter_client.requests.Session")
    def test_get_device_by_nso_other_error_raises(self, mock_session_cls, _cfg):
        """get_device_by_nso raises AdapterError on non-404 errors."""
        from netbox_nso_plugin.adapter_client import AdapterError, get_device_by_nso

        session = make_session()
        session.request.return_value = _mock_response(
            502, {"error": {"code": "nso_unreachable", "message": "timeout", "detail": {}}}
        )
        mock_session_cls.return_value = session

        with self.assertRaises(AdapterError) as ctx:
            get_device_by_nso("nso-dev", "core-rtr-01")
        self.assertEqual(ctx.exception.code, "nso_unreachable")


class TestNSODeviceManagementManagedAttributes(unittest.TestCase):
    """Tests for managed_attributes property logic."""

    def _make_mgmt(self, manage_description=False, manage_enabled=False):
        """Create a minimal object with the managed_attributes property without Django ORM."""

        class _FakeMgmt:
            def __init__(self, desc, enabled):
                self.manage_description = desc
                self.manage_enabled = enabled

            @property
            def managed_attributes(self):
                attrs = []
                if self.manage_description:
                    attrs.append("description")
                if self.manage_enabled:
                    attrs.append("enabled")
                return attrs

        return _FakeMgmt(manage_description, manage_enabled)

    def test_no_attributes(self):
        """managed_attributes returns empty list when nothing is managed."""
        mgmt = self._make_mgmt()
        self.assertEqual(mgmt.managed_attributes, [])

    def test_description_only(self):
        """managed_attributes returns ['description'] when manage_description=True."""
        mgmt = self._make_mgmt(manage_description=True)
        self.assertEqual(mgmt.managed_attributes, ["description"])

    def test_both_attributes(self):
        """managed_attributes returns both attributes when both flags are set."""
        mgmt = self._make_mgmt(manage_description=True, manage_enabled=True)
        self.assertEqual(mgmt.managed_attributes, ["description", "enabled"])


class TestNSODeviceManagementManagedScopes(unittest.TestCase):
    """Tests for the real managed_scopes property.

    Uses an unsaved NSODeviceManagement instance — the property only reads
    boolean fields, so no database or FK targets are required.
    """

    def _make_mgmt(self, **flags):
        from netbox_nso_plugin.models import NSODeviceManagement

        return NSODeviceManagement(**flags)

    def test_no_scopes(self):
        """No flags set → empty list."""
        self.assertEqual(self._make_mgmt().managed_scopes, [])

    def test_interfaces_only(self):
        """Only manage_interfaces → ['Interfaces']."""
        mgmt = self._make_mgmt(manage_interfaces=True)
        self.assertEqual(mgmt.managed_scopes, ["Interfaces"])

    def test_routing_with_protocols(self):
        """Routing master + protocols → 'Routing (...)' lists the enabled protocols in order."""
        mgmt = self._make_mgmt(manage_routing=True, manage_isis=True, manage_bgp=True)
        self.assertEqual(mgmt.managed_scopes, ["Routing (IS-IS, BGP)"])

    def test_routing_master_without_protocols(self):
        """Routing master on but no protocol → bare 'Routing'."""
        mgmt = self._make_mgmt(manage_routing=True)
        self.assertEqual(mgmt.managed_scopes, ["Routing"])

    def test_routing_protocol_without_master_is_excluded(self):
        """A protocol flag without the routing master does not surface Routing."""
        mgmt = self._make_mgmt(manage_isis=True)
        self.assertEqual(mgmt.managed_scopes, [])

    def test_snmp_only(self):
        """Only manage_snmp → ['SNMP']."""
        mgmt = self._make_mgmt(manage_snmp=True)
        self.assertEqual(mgmt.managed_scopes, ["SNMP"])

    def test_all_scopes_order(self):
        """All flags → Interfaces, Routing(all protos), SNMP in that top-level order."""
        mgmt = self._make_mgmt(
            manage_interfaces=True,
            manage_routing=True,
            manage_isis=True,
            manage_ospf=True,
            manage_bgp=True,
            manage_static=True,
            manage_route_policy=True,
            manage_redistribution=True,
            manage_snmp=True,
        )
        self.assertEqual(
            mgmt.managed_scopes,
            ["Interfaces", "Routing (IS-IS, OSPF, BGP, Static, Route Policy, Redistribution)", "SNMP"],
        )
