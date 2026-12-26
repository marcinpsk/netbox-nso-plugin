# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930: a plugin restore puts the link sequence above every adapter fence and fences every row."""

from __future__ import annotations

import io
import time
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TransactionTestCase

from netbox_nso_plugin import deployment, link_runner
from netbox_nso_plugin.jobs import RefreshDeviceSyncCacheJob
from netbox_nso_plugin.link_runner import run_link
from netbox_nso_plugin.models import (
    NSODeviceManagement,
    NSOFamilyReadState,
    NSOIntentDeploymentControl,
    NSOLinkRetirement,
)

from ._link_adapter import LinkAdapter
from ._link_case import deadline, make_device, make_instance, manage
from ._outbox_case import ReceiptAdapter, own_route
from .mixins import IntentPushResetMixin, _CascadeFlushMixin


class TestRestoreFencesTheLink(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.receipts = ReceiptAdapter()
        self.adapter = LinkAdapter()
        self.adapter.fallback = self.receipts
        self.adapter.install(self)
        instance = make_instance()
        self.linked = manage(make_device("rst", 1), instance=instance, name="rst-1")
        run_link(self.linked.pk, deadline=deadline())
        self.unlinked = manage(make_device("rst", 2), instance=instance, name="rst-2")
        NSOFamilyReadState.objects.create(management_id=self.linked.pk, family="interfaces", observed_outcome="ok")

    def restore(self):
        seen = {}
        original = deployment.resume

        def resume(*args, **kwargs):
            # Acceptance 5: what every row holds at the moment the gate opens.
            seen["rows"] = {row.pk: row for row in NSODeviceManagement.objects.all()}
            seen["issued"] = link_runner.issued_link_seq()
            return original(*args, **kwargs)

        with patch("netbox_nso_plugin.management.commands.nso_intent_restore.resume", side_effect=resume):
            call_command("nso_intent_restore", stdout=io.StringIO(), stderr=io.StringIO())
        return seen

    def test_every_row_owes_a_fenced_link_before_the_gate_opens(self):
        """Acceptance 5, interleavings 8 and 15: also a row with several outstanding requests."""
        self.adapter.heads[999] = {"seq": 50_000, "op": None, "answer": None, "key": None}
        link_runner.request_link(self.unlinked.pk)
        before = {row.pk: row.link_requested for row in NSODeviceManagement.objects.all()}
        NSODeviceManagement.objects.filter(pk=self.linked.pk).update(
            link_claim_token="stale", link_retry_at="2030-01-01T00:00:00Z"
        )
        retirement_row = manage(make_device("rst", 3), instance=make_instance(), name="rst-3")
        NSODeviceManagement.objects.get(pk=retirement_row.pk).delete()
        NSOLinkRetirement.objects.update(claim_token="stale", claimed_at="2026-01-01T00:00:00Z")
        publication = NSOFamilyReadState.objects.get(management_id=self.linked.pk).publication_sequence

        seen = self.restore()

        self.assertGreaterEqual(seen["issued"], 50_000)
        linked, unlinked = seen["rows"][self.linked.pk], seen["rows"][self.unlinked.pk]
        self.assertEqual(linked.link_requested, before[self.linked.pk] + 1)
        self.assertEqual(unlinked.link_requested, before[self.unlinked.pk] + 1)
        self.assertTrue(linked.link_owed and unlinked.link_owed)
        self.assertTrue(linked.source_rekey_pending)
        self.assertEqual((linked.link_claim_token, linked.link_retry_at), ("", None))
        self.assertGreater(
            NSOFamilyReadState.objects.get(management_id=self.linked.pk).publication_sequence, publication
        )
        self.assertEqual(set(NSOLinkRetirement.objects.values_list("claim_token", flat=True)), {""})

        RefreshDeviceSyncCacheJob._run(time.monotonic() + 200, {}, {}, {}, {})

        for row in NSODeviceManagement.objects.all():
            self.assertTrue(row.link_ready, row)
        sequences = [int(request["headers"]["X-Link-Seq"]) for request in self.adapter.link_requests()[1:]]
        self.assertTrue(all(sequence > 50_000 for sequence in sequences), sequences)

    def test_a_fence_too_far_ahead_fails_closed(self):
        from netbox_nso_plugin.drain import MAX_RESTORE_GAP

        self.adapter.heads[999] = {"seq": MAX_RESTORE_GAP * 3, "op": None, "answer": None, "key": None}
        with self.assertRaises(CommandError):
            call_command("nso_intent_restore", stdout=io.StringIO(), stderr=io.StringIO())
        self.assertFalse(NSODeviceManagement.objects.get(pk=self.linked.pk).source_rekey_pending)


def _gate(*args, **options):
    """Run the deployment gate command and return its standard output."""
    stdout = io.StringIO()
    call_command("nso_intent_deployment_gate", *args, stdout=stdout, stderr=io.StringIO(), **options)
    return stdout.getvalue()


class _CutoverCase(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    """Rows as migration 0050 leaves them: served once with an adapter id, then owing the link again."""

    def setUp(self):
        super().setUp()
        self.receipts = ReceiptAdapter()
        self.adapter = LinkAdapter()
        self.adapter.fallback = self.receipts
        self.adapter.install(self)
        instance = make_instance()
        self.rows = [manage(make_device("cut", index), instance=instance, name=f"cut-{index}") for index in (1, 2)]
        for row in self.rows:
            self.assertEqual(run_link(row.pk, deadline=deadline()).result, link_runner.LinkResult.LINKED)
            link_runner.request_link(row.pk)
        self.adapter_ids = {row.pk: self.reload(row).adapter_device_id for row in self.rows}

    @staticmethod
    def reload(row):
        return NSODeviceManagement.objects.get(pk=row.pk)

    def assert_owed(self, row):
        current = self.reload(row)
        self.assertTrue(current.link_owed, current)
        self.assertFalse(current.link_ready, current)
        self.assertEqual(current.adapter_device_id, self.adapter_ids[row.pk])

    def assert_bound(self, row):
        current = self.reload(row)
        self.assertTrue(current.link_ready, current)
        [device] = self.adapter.owned(row.device_id)
        self.assertEqual(device["id"], current.adapter_device_id)
        self.assertEqual(self.adapter.links[row.device_id]["key"], {"kind": "management", "management_key": row.pk})
        self.assertEqual(self.adapter.links[row.device_id]["seq"], self.adapter.heads[row.pk]["seq"])


class TestPairedCutoverLinksUnderTheGate(_CutoverCase):
    def setUp(self):
        super().setUp()
        deployment.quiesce(paired_activation=True)

    def assert_paired_gate_holds(self):
        self.assertTrue(deployment.is_quiesced())
        self.assertTrue(deployment.is_paired_activation())

    def test_link_serves_every_owed_row_while_the_gate_stays_quiesced(self):
        """F1: the ordinary runner pauses and store preparation refuses; --link serves every owed row."""
        first, second = self.rows
        sent = len(self.adapter.link_requests())
        self.assertEqual(run_link(first.pk, deadline=deadline()).result, link_runner.LinkResult.PAUSED)
        self.assertEqual(len(self.adapter.link_requests()), sent)
        self.assert_owed(first)

        requests_before = len(self.adapter.requests)
        with self.assertRaisesRegex(CommandError, rf"run --link --device {first.device_id} first"):
            _gate(prepare_store=True, device_id=first.device_id, scope="static_route")
        self.assertEqual(len(self.adapter.requests), requests_before, "a refused preparation reached the adapter")
        self.assertEqual(self.receipts.requests, [])

        output = _gate(link=True)

        for row in self.rows:
            self.assert_bound(row)
            self.assertIn(f"Device {row.device_id}: link linked", output)
        self.assertEqual(len(self.adapter.link_requests()), sent + 2)
        self.assertIn("Every owed adapter link is served", output)
        self.assert_paired_gate_holds()

    def test_link_with_a_device_serves_only_that_device(self):
        """F1: --link --device ID runs the link of the named device and leaves every other row owed."""
        first, second = self.rows

        output = _gate(link=True, device_id=first.device_id)

        self.assert_bound(first)
        self.assert_owed(second)
        self.assertNotIn(f"Device {second.device_id}", output)
        [put] = self.adapter.link_requests()[-1:]
        self.assertEqual(put["path"], f"/api/v1/netbox-devices/{first.device_id}/link")
        self.assert_paired_gate_holds()

    def test_a_refused_link_names_the_device_and_keeps_the_row_owed(self):
        """F1: a link the adapter refuses fails the command, names the device, and keeps the link owed."""
        first, second = self.rows
        self.adapter.refuse_next.append(
            (409, {"error": {"code": "conflict", "message": "x", "detail": {"reason": "identity_claimed"}}})
        )

        with self.assertRaisesRegex(CommandError, rf"Devices \[{first.device_id}\] still owe") as raised:
            _gate(link=True)

        self.assertNotIn(str(second.device_id), str(raised.exception))
        self.assert_owed(first)
        self.assertNotEqual(self.reload(first).adapter_link_error, "")
        self.assert_bound(second)
        self.assert_paired_gate_holds()

    def test_a_rerun_after_a_refusal_runs_the_link_again(self):
        """Round 2, finding 3: --link is an operator retry; the refusal backoff does not block the rerun."""
        first, _second = self.rows
        self.adapter.refuse_next.append(
            (409, {"error": {"code": "conflict", "message": "x", "detail": {"reason": "identity_claimed"}}})
        )
        with self.assertRaises(CommandError):
            _gate(link=True, device_id=first.device_id)
        self.assertIsNotNone(self.reload(first).link_retry_at)

        output = _gate(link=True, device_id=first.device_id)

        self.assert_bound(first)
        self.assertIn(f"Device {first.device_id}: link linked", output)
        self.assert_paired_gate_holds()

    def test_link_names_a_device_that_waits_for_its_provision(self):
        """Round 2, finding 3: a provisioning row is not linked; --link says why and fails."""
        device = make_device("cut", 3)
        with deployment.gate_bypass():
            # A provision that started before the gate closed.
            manage(device, instance=self.rows[0].nso_instance, name="cut-3", onboard_status="provisioning")
        sent = len(self.adapter.requests)

        with self.assertRaisesRegex(CommandError, rf"{device.pk} \(provisioning\)") as raised:
            _gate(link=True, device_id=device.pk)

        self.assertNotIn("Every owed adapter link is served", str(raised.exception))
        self.assertEqual(len(self.adapter.requests), sent)
        self.assert_paired_gate_holds()

    def test_a_fleet_run_names_a_provisioning_row_and_links_the_owed_rows(self):
        """Round 3, finding 1: a provision cannot finish under the gate, so the fleet run reports it and succeeds."""
        first, second = self.rows
        device = make_device("cut", 4)
        with deployment.gate_bypass():
            # A provision that started before the gate closed.
            manage(device, instance=first.nso_instance, name="cut-4", onboard_status="provisioning")

        output = _gate(link=True)

        self.assert_bound(first)
        self.assert_bound(second)
        self.assertIn(f"Device {device.pk}: waiting for its provision (provisioning)", output)
        self.assertIn("Every owed adapter link is served", output)
        self.assert_paired_gate_holds()

    def test_a_row_that_becomes_owed_during_the_run_fails_it(self):
        """Round 4: a row owed during the fleet run is named and fails the run; a rerun links it."""
        first, second = self.rows
        _gate(link=True, device_id=second.device_id)
        self.assert_bound(second)
        armed = {"on": True}

        def demand_during_the_first_link(method, path, body):
            if armed["on"] and path.endswith(f"/netbox-devices/{first.device_id}/link"):
                armed["on"] = False
                # An ungated demand writer (a device address save, a read-gate adoption) runs meanwhile.
                link_runner.request_link(second.pk)

        self.adapter.before_apply = demand_during_the_first_link

        with self.assertRaisesRegex(CommandError, rf"{second.device_id} \(the link is still owed\)") as raised:
            _gate(link=True)

        self.assertIn("run --link again", str(raised.exception))
        self.assert_bound(first)
        self.assertTrue(self.reload(second).link_owed)
        output = _gate(link=True)
        self.assert_bound(second)
        self.assertIn("Every owed adapter link is served", output)

    def test_a_locked_row_ends_its_attempt_at_the_attempt_budget_and_the_run_goes_on(self):
        """A row lock held by another operation bounds the --link attempt, as in Retry; the command names the row."""
        import threading

        from django.db import close_old_connections, connection, transaction

        first, second = self.rows
        locked, release = threading.Event(), threading.Event()

        def hold_the_row():
            close_old_connections()
            try:
                with transaction.atomic():
                    list(NSODeviceManagement.objects.select_for_update(of=("self",)).filter(pk=first.pk))
                    locked.set()
                    release.wait(30)
            finally:
                locked.set()
                connection.close()

        holder = threading.Thread(target=hold_the_row)
        holder.start()
        try:
            self.assertTrue(locked.wait(30), "the holder never locked the row")
            started = time.monotonic()
            with (
                patch.object(link_runner, "LINK_ATTEMPT_BUDGET_SECONDS", 1),
                self.assertRaisesRegex(CommandError, rf"Devices \[{first.device_id}\] still owe"),
            ):
                _gate(link=True)
            elapsed = time.monotonic() - started
        finally:
            release.set()
            holder.join(60)
        self.assertLess(elapsed, 10, "the attempt waited for the row lock past its budget")
        self.assert_owed(first)
        self.assert_bound(second)
        self.assert_paired_gate_holds()

    def test_link_on_a_plain_gate_is_refused(self):
        """F1: --link is a paired-activation maintenance action; a plain gate refuses it and sends nothing."""
        NSOIntentDeploymentControl.objects.filter(pk=1).update(paired_activation=False)
        sent = len(self.adapter.requests)

        with self.assertRaisesRegex(CommandError, "paired-activation gate"):
            _gate(link=True)

        self.assertEqual(len(self.adapter.requests), sent)
        for row in self.rows:
            self.assert_owed(row)


class TestPlainVerifyLinksFirst(_CutoverCase):
    def test_verify_runs_the_owed_link_then_the_static_push_and_resumes(self):
        """F1: plain --verify --device ID serves the owed link under the gate, then pushes and resumes."""
        from netbox_nso_plugin import drain

        row = self.rows[0]
        self.assertEqual(run_link(row.pk, deadline=deadline()).result, link_runner.LinkResult.LINKED)
        own_route(self.reload(row), "198.18.60.0/24", "198.18.0.1")
        self.assertEqual(drain.drain_key(row.device_id, "static_route"), drain.SUCCEEDED)
        link_runner.request_link(row.pk)
        self.assert_owed(row)
        deployment.quiesce()
        mark = len(self.adapter.requests)

        output = _gate(verify=True, device_id=row.device_id)

        self.assert_bound(row)
        sent = [(request["method"], request["path"]) for request in self.adapter.requests[mark:]]
        link_put = ("PUT", f"/api/v1/netbox-devices/{row.device_id}/link")
        static_put = ("PUT", f"/api/v1/devices/{self.adapter_ids[row.pk]}/static-route-intent")
        self.assertIn(link_put, sent)
        self.assertIn(static_put, sent)
        self.assertLess(sent.index(link_put), sent.index(static_put), sent)
        self.assertIn("Deployment verification passed", output)
        self.assertFalse(deployment.is_quiesced())
