# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930: intent delivery waits for a served link and carries the control state it was formed under.

The drain is real and so is the receipt admission double behind the link double: the link
double checks ``X-Link-Control-Seq`` after the receipt double's replay detection, as the
adapter orders the two (api-contract.md, ``X-Link-Control-Seq``).
"""

from __future__ import annotations

from unittest.mock import patch

import requests
from django.db import transaction
from django.test import TransactionTestCase
from django.urls import reverse
from users.models import User

from netbox_nso_plugin import drain, link_runner
from netbox_nso_plugin.link_runner import LinkResult, run_link
from netbox_nso_plugin.models import NSODeviceManagement, NSOIntentOutboxEntry

from ._link_adapter import LinkAdapter
from ._link_case import deadline, make_device, make_instance, manage
from ._outbox_case import ReceiptAdapter, entries, own_route, own_vlan, state_of, without_commit_drain
from .mixins import IntentPushResetMixin, _CascadeFlushMixin


def _vlan_puts(adapter):
    return [request for request in adapter.requests if request["path"].endswith("/vlan-intent")]


def _intent_sends(adapter):
    return [
        request
        for request in adapter.requests
        if request["kind"] != "link" and request["method"] in ("PUT", "POST") and request["path"].endswith("intent")
    ]


class _GateCase(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.receipts = ReceiptAdapter()
        self.adapter = LinkAdapter()
        self.adapter.fallback = self.receipts
        self.adapter.install(self)
        self.instance = make_instance()
        self.device = make_device("gate")
        self.row = manage(self.device, instance=self.instance, name="gate-node")

    def link(self):
        link_runner.request_link(self.row.pk)
        run = run_link(self.row.pk, deadline=deadline())
        self.assertEqual(run.result, LinkResult.LINKED)
        self.row.refresh_from_db()
        return self.row

    def drain(self):
        return drain.drain_key(self.device.pk, "vlan")

    def owe(self, **fields):
        """Make the served, mapped row owe its link again through a link input or a source change."""
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(**fields)
        self.row.refresh_from_db()
        self.assertIsNotNone(self.row.adapter_device_id)
        self.assertFalse(self.row.link_ready)
        return self.row

    def login(self):
        user = User.objects.create_superuser(username="linkgate", password="x", email="g@example.invalid")
        self.client.force_login(user)

    def imported_vlan(self, vid):
        """An un-owned VLAN overlay of the row, with no outbox work left from the fixture."""
        from ipam.models import VLAN

        from netbox_nso_plugin.models import NSOVLANState

        with without_commit_drain(), transaction.atomic():
            vlan = VLAN.objects.create(vid=vid, name=f"gate-v{vid}")
            state = NSOVLANState.objects.create(management=self.row, vlan=vlan, status="imported")
        NSOIntentOutboxEntry.objects.all().delete()
        return state


class TestDeliveryWaitsForTheLink(_GateCase):
    """Interleavings 12 and 13 on MAPPED rows that owe their link, so a check of the adapter id alone fails them."""

    def accept_parks_until_the_link_is_served(self, **owing):
        """U3, interleaving 13: the real Accept keeps its contribution until the owed link is served."""
        self.login()
        self.link()
        self.owe(**owing)
        state = self.imported_vlan(10)

        response = self.client.post(reverse("plugins:netbox_nso_plugin:vlan_accept", kwargs={"pk": state.pk}))

        self.assertEqual(response.status_code, 302)
        state.refresh_from_db()
        self.assertEqual(state.status, "in_sync")
        self.assertEqual(len(entries(self.device, "vlan", unconsumed=True)), 1)
        self.assertEqual(self.drain(), drain.NOTHING)
        self.assertEqual(_vlan_puts(self.adapter), [])

        row = self.link()

        self.assertEqual(self.drain(), drain.SUCCEEDED)
        [put] = _vlan_puts(self.adapter)
        self.assertEqual(put["path"], f"/api/v1/devices/{row.adapter_device_id}/vlan-intent")
        self.assertEqual(int(put["headers"]["X-Link-Control-Seq"]), row.link_control_seq)
        self.assertEqual(entries(self.device, "vlan", unconsumed=True), [])

    def test_an_accept_after_a_link_input_edit_parks_until_the_link_is_served(self):
        """Interleaving 13: the Accept on a row that owes its link after a control edit."""
        self.accept_parks_until_the_link_is_served(manage_description=True)

    def test_an_accept_after_a_source_rename_parks_until_the_link_is_served(self):
        """Interleaving 13: the Accept on a row that owes its link after a source rename."""
        self.accept_parks_until_the_link_is_served(nso_device_name="gate-renamed")

    def test_an_owed_control_change_parks_delivery(self):
        """H2: intent formed after an auto_apply edit waits until the adapter holds that control state."""
        self.link()
        self.owe(auto_apply=True)
        own_vlan(self.row, 11, "owed")
        self.assertEqual(self.drain(), drain.NOTHING)
        self.assertEqual(_vlan_puts(self.adapter), [])
        row = self.link()
        self.assertTrue(self.adapter.devices[row.adapter_device_id]["control"]["auto_apply"])
        self.assertEqual(self.drain(), drain.SUCCEEDED)

    def test_a_fenced_source_parks_delivery(self):
        """Interleaving 12: a pending source rekey alone parks in-protocol delivery."""
        self.link()
        self.owe(source_rekey_pending=True)
        own_vlan(self.row, 12, "fenced")
        self.assertEqual(self.drain(), drain.NOTHING)
        self.assertEqual(_vlan_puts(self.adapter), [])

    def test_switching_preparation_parks_while_the_link_is_owed(self):
        """Interleaving 12, direct delivery."""
        self.link()
        self.owe(auto_apply=True)
        sent = len(self.adapter.requests)
        self.assertEqual(drain.drain_key(self.device.pk, "switchport"), drain.PARKED)
        self.assertEqual(self.adapter.requests[sent:], [])

    def test_a_served_link_kicks_the_parked_delivery_in_a_web_request(self):
        """W4: a link served in a web request drains the work that the owed link parked."""
        self.link()
        self.owe(manage_enabled=True)
        own_vlan(self.row, 13, "kick")
        self.assertEqual(_vlan_puts(self.adapter), [])
        with patch.object(link_runner, "in_web_request", return_value=True):
            run_link(self.row.pk, deadline=deadline())
        self.assertEqual(len(_vlan_puts(self.adapter)), 1)

    def test_the_kick_ends_at_the_link_deadline(self):
        """A slow intent send after a web link ends at the link deadline, and no other parked key starts after it."""
        import threading
        import time
        from types import SimpleNamespace

        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.link()
        self.owe(manage_enabled=True)
        own_vlan(self.row, 14, "kick-slow")
        own_route(self.row, "198.18.40.0/24", "198.18.40.1")
        self.assertEqual(_intent_sends(self.adapter), [])
        with CaptureQueriesContext(connection) as queries:
            link_runner._kick_outbox(self.device.pk, deadline=time.monotonic() - 1)
        self.assertEqual(queries.captured_queries, [], "the kick read the outbox after its deadline")
        release = threading.Event()
        held = []
        # The send deadline ends the wait, not the held sender: release it, then join it before the teardown.
        self.addCleanup(lambda: [sender.join(30) for sender in held])
        self.addCleanup(release.set)

        def hold_the_first_send(method, url, **kwargs):
            if method in ("PUT", "POST") and url.endswith("intent") and not held:
                held.append(threading.current_thread())
                release.wait(30)
            return self.receipts.handle(method, url, **kwargs)

        self.adapter.fallback = SimpleNamespace(handle=hold_the_first_send)
        started = time.monotonic()
        with (
            patch.object(link_runner, "in_web_request", return_value=True),
            patch.object(drain, "drain_key", wraps=drain.drain_key) as drained,
        ):
            run = run_link(self.row.pk, deadline=started + 5)
        self.assertEqual(run.result, LinkResult.LINKED)
        self.assertEqual(drained.call_count, 1, "the kick started a key after the link deadline")
        self.assertLess(time.monotonic() - started, 20, "the kick outlasted the link deadline")
        self.assertEqual(len(_intent_sends(self.adapter)), 1, "a parked key started after the link deadline")


class TestProducersKeepWorkBeforeTheMapping(_GateCase):
    """F6: an intent producer keeps the contribution of a row with no adapter mapping yet; delivery waits for the link."""

    def setUp(self):
        super().setUp()
        self.login()
        self.assertIsNone(self.row.adapter_device_id)

    def assert_parked_then_delivered(self, scope, endpoint):
        self.assertTrue(entries(self.device, scope, unconsumed=True), f"the {scope} contribution was dropped")
        self.assertEqual(_intent_sends(self.adapter), [])

        row = self.link()

        self.assertEqual(drain.drain_key(self.device.pk, scope), drain.SUCCEEDED)
        self.assertEqual(
            [request["path"] for request in _intent_sends(self.adapter)],
            [f"/api/v1/devices/{row.adapter_device_id}/{endpoint}"],
        )
        self.assertEqual(entries(self.device, scope, unconsumed=True), [])

    def test_an_owned_ip_edit(self):
        """The interface IP edit view schedules the ip scope of every affected managed row."""
        from dcim.models import Interface
        from ipam.models import IPAddress

        from netbox_nso_plugin.models import NSOInterfaceIPState

        with without_commit_drain(), transaction.atomic():
            interface = Interface.objects.create(device=self.device, name="Gi0/1", type="1000base-t")
            IPAddress.objects.create(address="198.18.30.0/31", assigned_object=interface)
            state = NSOInterfaceIPState.objects.create(
                interface=interface, address="198.18.30.0/31", family="ipv4", status="imported"
            )
        NSOIntentOutboxEntry.objects.all().delete()

        response = self.client.post(
            reverse("plugins:netbox_nso_plugin:nsointerfaceipstate_edit", kwargs={"pk": state.pk}),
            {"address": "198.18.30.2/31"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(response.status_code, 200, response.content)
        state.refresh_from_db()
        self.assertEqual(state.status, "accepted")
        self.assert_parked_then_delivered("ip", "ip-intent")

    def test_a_shared_route_map_rename(self):
        """The route map rename schedules the route_policy scope of each attached row."""
        from django.contrib.contenttypes.models import ContentType
        from netbox_routing.models import RouteMap

        from netbox_nso_plugin.models import NSORoutePolicyState

        with without_commit_drain(), transaction.atomic():
            route_map = RouteMap.objects.create(name="RM-GATE-OLD")
            state = NSORoutePolicyState.objects.create(
                management=self.row,
                family="route_map",
                object_name=route_map.name,
                content_type=ContentType.objects.get_for_model(RouteMap),
                object_id=route_map.pk,
                status="imported",
            )
        NSOIntentOutboxEntry.objects.all().delete()

        response = self.client.post(
            reverse("plugins:netbox_nso_plugin:overlay_field_edit", kwargs={"key": "route_map_name", "pk": state.pk}),
            {"object_name": "RM-GATE-NEW"},
        )

        self.assertEqual(response.status_code, 200, response.content)
        route_map.refresh_from_db()
        self.assertEqual(route_map.name, "RM-GATE-NEW")
        self.assert_parked_then_delivered("route_policy", "route-policy-intent")

    def test_a_native_vlan_vid_change(self):
        """The VLAN change signal schedules the vlan scope of each row that owns the VLAN."""
        from ipam.models import VLAN

        from netbox_nso_plugin.vlan_reconciler import save_vlan_content

        state = own_vlan(self.row, 30, "vid")
        NSOIntentOutboxEntry.objects.all().delete()
        vlan = VLAN.objects.get(pk=state.vlan_id)
        vlan.vid = 31

        save_vlan_content(vlan, update_fields=("vid",))

        self.assertEqual(VLAN.objects.get(pk=state.vlan_id).vid, 31)
        self.assert_parked_then_delivered("vlan", "vlan-intent")

    def test_a_routing_bulk_accept(self):
        """F6: the routing bulk accept keeps its contribution; the overlay save signal also records it, before and after the fix."""
        from netbox_nso_plugin.models import NSOStaticRouteState

        from ._static_route_case import _fixtures, _own, _route

        with _fixtures():
            route = _route("10.77.0.0/24", "10.0.0.1", devices=[self.device])
            state = _own(route, self.row, status="imported")
        NSOIntentOutboxEntry.objects.all().delete()

        response = self.client.post(
            reverse("plugins:netbox_nso_plugin:routing_bulk_accept_static_routes", kwargs={"device_pk": self.device.pk})
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(NSOStaticRouteState.objects.get(pk=state.pk).status, "in_sync")
        self.assert_parked_then_delivered("static_route", "static-route-intent")


class TestControlSequence(_GateCase):
    """Acceptance 4, interleaving 11."""

    def test_a_no_op_link_then_intent_is_not_refused(self):
        first = self.link().link_control_seq
        self.link()
        self.assertEqual(self.row.link_control_seq, first)
        own_vlan(self.row, 20, "noop")
        self.assertEqual(self.drain(), drain.SUCCEEDED)

    def test_intent_formed_before_a_control_change_is_reformed_never_admitted_under_it(self):
        self.link()
        own_vlan(self.row, 21, "reform")
        self.receipts.fail_with = requests.exceptions.ConnectionError("the far side is down")
        self.assertEqual(self.drain(), drain.FAILED)
        stale = state_of(self.device, "vlan").claim_link_control_seq
        self.receipts.fail_with = None
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(manage_description=True)
        fresh = self.link().link_control_seq
        self.assertNotEqual(stale, fresh)
        self.assertIsNotNone(state_of(self.device, "vlan").push_seq, "the failed claim stays for its takeover")

        outcome = self.drain()

        puts = _vlan_puts(self.adapter)
        self.assertEqual([int(put["headers"]["X-Link-Control-Seq"]) for put in puts], [stale, stale, fresh])
        self.assertEqual(outcome, drain.SUCCEEDED)
        self.assertEqual(len(self.receipts.applied), 1, "only the re-formed delivery was admitted")
        self.assertNotEqual(puts[1]["headers"]["X-Push-Seq"], puts[2]["headers"]["X-Push-Seq"])

    def test_a_committed_delivery_replays_under_its_frozen_header(self):
        """The adapter detects the replay before its control check, so a takeover still settles."""
        self.link()
        own_vlan(self.row, 22, "replay")
        self.receipts.drop_response_once = True
        self.assertEqual(self.drain(), drain.FAILED)
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(manage_description=True)
        self.link()
        self.assertIsNotNone(state_of(self.device, "vlan").push_seq, "the failed claim stays for its takeover")
        self.assertEqual(self.drain(), drain.SUCCEEDED)
        self.assertEqual(self.receipts.replays, 1)

    def test_link_not_ready_makes_the_row_link_again(self):
        """A delivery refused for its control state also re-links the row, so its record converges."""
        row = self.link()
        own_vlan(self.row, 23, "relink")
        self.adapter.devices[row.adapter_device_id]["control_link_seq"] = row.link_control_seq + 1000
        self.drain()
        self.assertTrue(NSODeviceManagement.objects.get(pk=self.row.pk).link_owed)

    def test_a_refusal_older_than_a_link_served_since_keeps_the_row_ready(self):
        """A newer link records its control state before the drain reads the refusal: the re-form uses it, no link."""
        row = self.link()
        own_vlan(self.row, 24, "stale-refusal")
        device = self.adapter.devices[row.adapter_device_id]
        device["control_link_seq"] = row.link_control_seq + 1000
        newer = row.link_control_seq + 2000
        dispatch = self.adapter._dispatch

        def newer_link_served_after_the_refusal(method, path, body, headers, record):
            response = dispatch(method, path, body, headers, record)
            if response.status_code == 409 and device["control_link_seq"] != newer:
                # Another run_link serves the row with a newer control state.
                device["control_link_seq"] = newer
                NSODeviceManagement.objects.filter(pk=row.pk).update(link_control_seq=newer)
            return response

        with patch.object(self.adapter, "_dispatch", side_effect=newer_link_served_after_the_refusal):
            outcome = self.drain()

        self.assertEqual(outcome, drain.SUCCEEDED)
        self.assertFalse(NSODeviceManagement.objects.get(pk=row.pk).link_owed)
        self.assertEqual(
            [int(put["headers"]["X-Link-Control-Seq"]) for put in _vlan_puts(self.adapter)],
            [row.link_control_seq, newer],
        )

    def test_a_refusal_read_after_a_refused_link_keeps_its_backoff(self):
        """Newer demand and a refused link meet the refusal: the row stays owed and keeps the link's backoff."""
        import datetime

        row = self.link()
        own_vlan(self.row, 25, "backoff-refusal")
        device = self.adapter.devices[row.adapter_device_id]
        device["control_link_seq"] = row.link_control_seq + 1000
        backoff = datetime.datetime(2999, 1, 1, tzinfo=datetime.UTC)
        dispatch = self.adapter._dispatch
        refused = []

        def a_refused_link_before_the_refusal_is_read(method, path, body, headers, record):
            response = dispatch(method, path, body, headers, record)
            if response.status_code == 409 and not refused:
                # An edit raises demand, and its link is refused into a backoff with the same control state.
                refused.append(link_runner.request_link(row.pk))
                NSODeviceManagement.objects.filter(pk=row.pk).update(link_retry_at=backoff)
            return response

        with patch.object(self.adapter, "_dispatch", side_effect=a_refused_link_before_the_refusal_is_read):
            self.drain()

        current = NSODeviceManagement.objects.get(pk=row.pk)
        self.assertEqual((current.link_requested, current.link_retry_at), (refused[0], backoff))
