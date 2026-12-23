# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930: intent delivery waits for a served link and carries the control state it was formed under.

The drain is real and so is the receipt admission double behind the link double: the link
double checks ``X-Link-Control-Seq`` after the receipt double's replay detection, as the
adapter orders the two (api-contract.md, ``X-Link-Control-Seq``).
"""

from __future__ import annotations

import requests
from django.test import TransactionTestCase

from netbox_nso_plugin import drain, link_runner
from netbox_nso_plugin.link_runner import LinkResult, run_link
from netbox_nso_plugin.models import NSODeviceManagement

from ._link_adapter import LinkAdapter
from ._link_case import deadline, make_device, make_instance, manage
from ._outbox_case import ReceiptAdapter, entries, own_vlan, state_of
from .mixins import IntentPushResetMixin, _CascadeFlushMixin


def _vlan_puts(adapter):
    return [request for request in adapter.requests if request["path"].endswith("/vlan-intent")]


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


class TestDeliveryWaitsForTheLink(_GateCase):
    def test_accept_before_the_first_mapping_parks_until_the_link_is_served(self):
        """U3, interleaving 13: the contribution is kept, not dropped, while the row has no adapter id."""
        own_vlan(self.row, 10, "first")
        self.assertEqual(len(entries(self.device, "vlan", unconsumed=True)), 1)
        self.assertEqual(self.drain(), drain.NOTHING)
        self.assertEqual(_vlan_puts(self.adapter), [])

        row = self.link()

        self.assertEqual(self.drain(), drain.SUCCEEDED)
        [put] = _vlan_puts(self.adapter)
        self.assertEqual(put["path"], f"/api/v1/devices/{row.adapter_device_id}/vlan-intent")
        self.assertEqual(int(put["headers"]["X-Link-Control-Seq"]), row.link_control_seq)

    def test_an_owed_control_change_parks_delivery(self):
        """H2: intent formed after an auto_apply edit waits until the adapter holds that control state."""
        self.link()
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(auto_apply=True)
        own_vlan(self.row, 11, "owed")
        self.assertEqual(self.drain(), drain.NOTHING)
        self.assertEqual(_vlan_puts(self.adapter), [])
        row = self.link()
        self.assertTrue(self.adapter.devices[row.adapter_device_id]["control"]["auto_apply"])
        self.assertEqual(self.drain(), drain.SUCCEEDED)

    def test_a_fenced_source_parks_delivery(self):
        self.link()
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(nso_device_name="gate-renamed")
        own_vlan(self.row, 12, "fenced")
        self.assertEqual(self.drain(), drain.NOTHING)

    def test_switching_preparation_parks_while_the_link_is_owed(self):
        """Interleaving 12, direct delivery."""
        self.assertEqual(drain.drain_key(self.device.pk, "switchport"), drain.PARKED)
        self.assertEqual([request for request in self.adapter.requests if request["kind"] != "link"], [])

    def test_a_served_link_kicks_the_parked_delivery_in_a_web_request(self):
        own_vlan(self.row, 13, "kick")
        from unittest.mock import patch

        with patch.object(link_runner, "in_web_request", return_value=True):
            run_link(self.row.pk, deadline=deadline())
        self.assertEqual(len(_vlan_puts(self.adapter)), 1)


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
