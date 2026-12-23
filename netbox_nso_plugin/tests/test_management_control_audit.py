# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""The control audit compares the adapter's control state with the row and requests a link (#1930)."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

from dcim.models import Device, Interface
from django.db import OperationalError, close_old_connections, connection, transaction
from django.test import TransactionTestCase
from ipam.models import IPAddress

from ._adapter_http import _REAL_SESSION, make_response
from ._link_case import mark_link_served
from ._outbox_case import CFG, make_managed
from .mixins import IntentPushResetMixin, _CascadeFlushMixin


def _probe_lock(queryset):
    """Try to take *queryset*'s row lock from a second connection; return the outcome.

    ``nowait`` turns "the row is locked" into an immediate error instead of a wait, so the
    probe is a fact about the lock window rather than a race against a timeout. ``of="self"``
    matches how the production footprint locks, and keeps a model whose ``Meta.ordering``
    joins another table from reporting that table's lock as its own.
    """
    outcome = []

    def run():
        close_old_connections()
        try:
            with transaction.atomic():
                list(queryset.select_for_update(of=("self",), nowait=True))
            outcome.append(None)
        except OperationalError as exc:
            outcome.append(exc)
        finally:
            close_old_connections()

    probe = threading.Thread(target=run)
    probe.start()
    probe.join(timeout=10)
    assert not probe.is_alive(), "the nowait probe never returned"
    return outcome[0]


class _ControlAdapter:
    """The far side of the two control reads: one device's failover state and its scope."""

    def __init__(self, **state):
        self.state = {"failover": None, "attributes": [], "auto_apply": False, "sync_before_apply": True, **state}
        self.requests: list[tuple[str, str]] = []
        #: Called inside each request, while the audit holds its locks.
        self.on_request = None

    def handle(self, method, url, **kwargs):
        self.requests.append((method, url))
        if self.on_request is not None:
            self.on_request()
        if method != "GET":
            return make_response(500, {"error": {"code": "unexpected", "message": f"{method} {url}"}})
        if url.endswith("/scope"):
            keys = ("attributes", "auto_apply", "sync_before_apply")
            return make_response(200, {key: self.state[key] for key in keys})
        return make_response(200, {"failover": self.state["failover"]})

    def patches(self):
        def session(*args, **kwargs):
            stand_in = MagicMock(spec=_REAL_SESSION)
            stand_in.request.side_effect = self.handle
            return stand_in

        return (
            patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=CFG),
            patch("netbox_nso_plugin.adapter_client.requests.Session", side_effect=session),
        )

    def reconcile(self, device_id):
        from netbox_nso_plugin.management_lifecycle import reconcile_management_control

        config, transport = self.patches()
        with config, transport:
            return reconcile_management_control(device_id)


class TestManagementControlAudit(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.device, self.management = make_managed("control-audit", 16275)

    def _serve(self, **fields):
        """Change link inputs, then serve the row again: the demand trigger made it owed."""
        from netbox_nso_plugin.models import NSODeviceManagement

        NSODeviceManagement.objects.filter(pk=self.management.pk).update(**fields)
        mark_link_served(self.management)

    def _assert_no_write(self, adapter):
        self.assertEqual({method for method, _url in adapter.requests}, {"GET"})

    def test_matching_adapter_control_state_requests_no_link(self):
        primary_interface = Interface.objects.create(device=self.device, name="Loopback16271", type="virtual")
        oob_interface = Interface.objects.create(device=self.device, name="Management16271", type="1000base-t")
        primary = IPAddress.objects.create(address="198.18.175.11/32", assigned_object=primary_interface)
        oob = IPAddress.objects.create(address="198.18.175.12/32", assigned_object=oob_interface)
        self.device.primary_ip4 = primary
        self.device.oob_ip = oob
        self.device.save(update_fields=["primary_ip4", "oob_ip"])
        self._serve(manage_description=True, auto_apply=True, sync_before_apply=False)
        requested = self.management.link_requested
        adapter = _ControlAdapter(
            failover={"primary_ip": "198.18.175.11", "oob_ip": "198.18.175.12"},
            attributes=["description"],
            auto_apply=True,
            sync_before_apply=False,
        )

        self.assertFalse(adapter.reconcile(self.device.pk))

        self.management.refresh_from_db()
        self.assertEqual(self.management.link_requested, requested)
        self.assertTrue(self.management.link_ready)
        self.assertEqual(len(adapter.requests), 2)
        self._assert_no_write(adapter)

    def test_each_adapter_control_divergence_requests_a_link(self):
        from netbox_nso_plugin.models import NSODeviceManagement

        cases = (
            ("attributes", {"attributes": ["description"]}),
            ("auto_apply", {"auto_apply": True}),
            ("sync_before_apply", {"sync_before_apply": False}),
            ("primary_ip", {"failover": {"primary_ip": "198.18.175.21", "oob_ip": None}}),
            ("oob_ip", {"failover": {"primary_ip": None, "oob_ip": "198.18.175.22"}}),
        )
        for field_name, divergence in cases:
            with self.subTest(field_name=field_name):
                mark_link_served(self.management)
                requested = self.management.link_requested
                adapter = _ControlAdapter(**divergence)

                self.assertTrue(adapter.reconcile(self.device.pk))

                row = NSODeviceManagement.objects.get(pk=self.management.pk)
                self.assertEqual(row.link_requested, requested + 1)
                self.assertTrue(row.link_owed)
                self.assertFalse(row.link_ready)
                self._assert_no_write(adapter)

    def test_a_row_without_a_ready_link_is_not_audited(self):
        from netbox_nso_plugin import link_runner

        link_runner.request_link(self.management.pk)
        adapter = _ControlAdapter(auto_apply=True)

        self.assertFalse(adapter.reconcile(self.device.pk))

        self.assertEqual(adapter.requests, [])

    def test_reads_all_five_control_fields_inside_the_lock_window(self):
        interface = Interface.objects.create(device=self.device, name="Loopback1627", type="virtual")
        primary = IPAddress.objects.create(address="198.18.175.1/32", assigned_object=interface)
        self.device.primary_ip4 = primary
        self.device.oob_ip = None
        self.device.save(update_fields=["primary_ip4", "oob_ip"])
        self._serve(manage_description=True, manage_enabled=True, auto_apply=True, sync_before_apply=False)
        adapter = _ControlAdapter(
            failover={"primary_ip": "198.18.175.1", "oob_ip": None},
            attributes=["enabled", "description"],
            auto_apply=True,
            sync_before_apply=False,
        )
        probes = []

        def assert_source_locks():
            self.assertTrue(connection.in_atomic_block)
            probes.append(_probe_lock(Device.objects.filter(pk=self.device.pk)))
            probes.append(_probe_lock(IPAddress.objects.filter(pk=primary.pk)))

        adapter.on_request = assert_source_locks

        # A match proves that the audit read the five values the row holds.
        self.assertFalse(adapter.reconcile(self.device.pk))

        self.assertEqual(len(probes), 4)
        for outcome in probes:
            self.assertIsInstance(outcome, OperationalError)

    def test_delivery_family_locks_are_free_while_the_control_read_is_in_flight(self):
        """The audit must not hold the family revision locks across the network call."""
        from netbox_nso_plugin.models import NSOIntentRevision

        revision, _created = NSOIntentRevision.objects.get_or_create(
            device=self.device,
            scope="vlan",
            defaults={"revision": 1},
        )
        adapter = _ControlAdapter(attributes=["description"])
        probes = []
        adapter.on_request = lambda: probes.append(_probe_lock(NSOIntentRevision.objects.filter(pk=revision.pk)))

        self.assertTrue(adapter.reconcile(self.device.pk))

        self.assertEqual(probes, [None, None])

    def test_the_address_owners_stay_locked_while_the_control_read_is_in_flight(self):
        """The compared values stay one snapshot: no primary-IP change can interleave."""
        interface = Interface.objects.create(device=self.device, name="Loopback1627", type="virtual")
        primary = IPAddress.objects.create(address="198.18.175.2/32", assigned_object=interface)
        self.device.primary_ip4 = primary
        self.device.save(update_fields=["primary_ip4"])
        mark_link_served(self.management)
        adapter = _ControlAdapter(failover={"primary_ip": "198.18.175.2", "oob_ip": None})
        probes = []

        def probe_source_locks():
            probes.append(_probe_lock(Device.objects.filter(pk=self.device.pk)))
            probes.append(_probe_lock(IPAddress.objects.filter(pk=primary.pk)))

        adapter.on_request = probe_source_locks

        self.assertFalse(adapter.reconcile(self.device.pk))

        self.assertEqual(len(probes), 4)
        for outcome in probes:
            self.assertIsInstance(outcome, OperationalError)

    def test_an_address_move_after_discovery_compares_the_new_address_and_requests_a_link(self):
        from netbox_nso_plugin import management_lifecycle
        from netbox_nso_plugin.models import NSODeviceManagement

        old_interface = Interface.objects.create(device=self.device, name="Loopback1628", type="virtual")
        new_interface = Interface.objects.create(device=self.device, name="Loopback1629", type="virtual")
        old_address = IPAddress.objects.create(address="198.18.175.3/32", assigned_object=old_interface)
        new_address = IPAddress.objects.create(address="198.18.175.4/32", assigned_object=new_interface)
        self.device.primary_ip4 = old_address
        self.device.save(update_fields=["primary_ip4"])
        requested = mark_link_served(self.management).link_requested
        discover = management_lifecycle._control_footprint

        def move_after_discovery(device_id):
            footprint = discover(device_id)
            Device.objects.filter(pk=device_id).update(primary_ip4=new_address)
            return footprint

        # The adapter still holds the old address; the link claim locks the new one.
        adapter = _ControlAdapter(failover={"primary_ip": "198.18.175.3", "oob_ip": None})
        with patch("netbox_nso_plugin.management_lifecycle._control_footprint", side_effect=move_after_discovery):
            self.assertTrue(adapter.reconcile(self.device.pk))

        row = NSODeviceManagement.objects.get(pk=self.management.pk)
        self.assertEqual(row.link_requested, requested + 1)
        self._assert_no_write(adapter)

    def test_expired_cadence_defers_control_requests_and_leaves_rows_unchanged(self):
        from django.test.utils import CaptureQueriesContext

        from netbox_nso_plugin.models import NSODeviceManagement
        from netbox_nso_plugin.renderer_audit import audit_renderer_scopes

        from ._outbox_case import ReceiptAdapter

        interface = Interface.objects.create(device=self.device, name="Loopback1627", type="virtual")
        primary = IPAddress.objects.create(address="198.18.175.5/32", assigned_object=interface)
        Device.objects.filter(pk=self.device.pk).update(primary_ip4=primary)
        rows = (
            NSODeviceManagement.objects.filter(pk=self.management.pk),
            Device.objects.filter(pk=self.device.pk),
            IPAddress.objects.filter(pk=primary.pk),
        )
        before = [row.values().get() for row in rows]
        adapter = ReceiptAdapter(
            respond=lambda body: {
                "failover": None,
                "attributes": [],
                "auto_apply": False,
                "sync_before_apply": True,
            }
        )
        config, transport = adapter.patches()

        with (
            config,
            transport,
            patch("netbox_nso_plugin.renderer_audit._monotonic", return_value=101.0),
            CaptureQueriesContext(connection) as queries,
        ):
            result = audit_renderer_scopes(self.device.pk, ("vlan", "ip"), trigger="cadence", deadline=100.0)

        self.assertEqual(adapter.requests, [])
        self.assertEqual(result.audited, ())
        self.assertCountEqual(result.deferred, ("vlan", "ip"))
        self.assertFalse(any("FOR UPDATE" in query["sql"] for query in queries))
        self.assertEqual([row.values().get() for row in rows], before)
        for row in rows:
            self.assertIsNone(_probe_lock(row))

    def test_cadence_runs_control_reconciliation_before_renderer_comparison(self):
        from netbox_nso_plugin.renderer_audit import audit_renderer_scopes

        order = []

        def control(*args, **kwargs):
            order.append("control")
            return True

        def optimistic(*args, **kwargs):
            order.append("fingerprint")
            return (), ()

        with (
            patch("netbox_nso_plugin.management_lifecycle.reconcile_management_control", side_effect=control),
            patch("netbox_nso_plugin.renderer_audit._optimistic_candidates", side_effect=optimistic),
        ):
            audit_renderer_scopes(self.device.pk, ("vlan",), trigger="cadence")

        self.assertEqual(order, ["control", "fingerprint"])

    def test_a_non_cadence_audit_does_not_reconcile_control_state(self):
        from netbox_nso_plugin.renderer_audit import audit_renderer_scopes

        with (
            patch("netbox_nso_plugin.management_lifecycle.reconcile_management_control") as control,
            patch("netbox_nso_plugin.renderer_audit._optimistic_candidates", return_value=((), ())) as optimistic,
        ):
            audit_renderer_scopes(self.device.pk, ("vlan",), trigger="test", pre_capture=True)

        optimistic.assert_called_once()
        control.assert_not_called()
