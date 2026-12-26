# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930: one link attempt end to end: claim, one fenced adapter request, record under the claim token.

The adapter is doubled at the HTTP boundary only (``_link_adapter.LinkAdapter``); the database,
the triggers, the locks and the plugin code are real.
"""

from __future__ import annotations

import datetime
from unittest.mock import patch

from django.db import DatabaseError, connection
from django.test import TestCase, TransactionTestCase

from netbox_nso_plugin import link_runner
from netbox_nso_plugin.link_runner import LinkResult, run_link
from netbox_nso_plugin.models import NSODeviceManagement, NSOIntentRevision

from ._link_adapter import LinkAdapter
from ._link_case import Gate, Worker, deadline, expire_backoff, make_device, make_instance, manage, mark_link_served
from .mixins import IntentPushResetMixin, _CascadeFlushMixin


def _reload(row):
    return NSODeviceManagement.objects.get(pk=row.pk)


class TestOneAttempt(TestCase):
    """The claim, the request body and the record of one attempt."""

    def setUp(self):
        self.adapter = LinkAdapter().install(self)
        self.instance = make_instance()
        self.device = make_device("one", address="192.0.2.10/32")
        self.row = manage(self.device, instance=self.instance, name="one-node", manage_description=True)

    def test_a_new_row_links_with_one_request_that_carries_identity_and_control(self):
        run = run_link(self.row.pk, deadline=deadline())

        self.assertEqual(run, link_runner.LinkRun(LinkResult.LINKED, True))
        [request] = self.adapter.link_requests()
        self.assertEqual(request["path"], f"/api/v1/netbox-devices/{self.device.pk}/link")
        self.assertEqual(request["timeout"], (5, 40), "acceptance: the link request waits 40 s")
        self.assertEqual(
            request["body"],
            {
                "management_key": self.row.pk,
                "identity": {"nso_instance": "inst", "nso_device_name": "one-node"},
                "expected_device_id": None,
                "control": {
                    "attributes": ["description"],
                    "auto_apply": False,
                    "sync_before_apply": True,
                    "primary_ip": "192.0.2.10",
                    "oob_ip": None,
                },
            },
        )
        row = _reload(self.row)
        [device] = self.adapter.owned(self.device.pk)
        self.assertEqual(row.adapter_device_id, device["id"])
        self.assertEqual((row.adapter_source_epoch, row.source_epoch_aware), (1, True))
        self.assertEqual((row.link_served, row.link_requested), (1, 1))
        self.assertEqual(row.link_control_seq, int(request["headers"]["X-Link-Seq"]))
        self.assertEqual((row.link_claim_token, row.adapter_link_error), ("", ""))
        self.assertTrue(row.link_ready)

    def test_a_served_row_sends_nothing(self):
        run_link(self.row.pk, deadline=deadline())
        self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.NOT_OWED)
        self.assertEqual(len(self.adapter.link_requests()), 1)

    def test_no_request_while_the_row_provisions(self):
        """AC6 / D5: a provisioning row neither links nor pushes control."""
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(onboard_status="provisioning")
        self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.PROVISIONING)
        self.assertEqual(self.adapter.link_requests(), [])

    def test_each_attempt_takes_a_higher_sequence(self):
        run_link(self.row.pk, deadline=deadline())
        link_runner.request_link(self.row.pk)
        run_link(self.row.pk, deadline=deadline())
        first, second = (int(request["headers"]["X-Link-Seq"]) for request in self.adapter.link_requests())
        self.assertLess(first, second)

    def test_a_no_op_link_keeps_the_control_sequence(self):
        """Acceptance 4: a link that changes nothing leaves control_link_seq, so intent is not refused."""
        run_link(self.row.pk, deadline=deadline())
        first = _reload(self.row).link_control_seq
        link_runner.request_link(self.row.pk)
        run_link(self.row.pk, deadline=deadline())
        self.assertEqual(_reload(self.row).link_control_seq, first)

    def test_a_rebound_answer_records_the_new_device_and_blanks_delivery_baselines(self):
        """AC6 / D6: the row records the device the adapter linked and invalidates the old baselines."""
        mark_link_served(self.row, adapter_device_id=999, source_epoch=1)
        link_runner.request_link(self.row.pk)
        NSOIntentRevision.objects.update_or_create(
            device_id=self.device.pk,
            scope="vlan",
            defaults={"revision": 3, "verified_revision": 3, "verified_fingerprint": "f"},
        )
        run_link(self.row.pk, deadline=deadline())
        row = _reload(self.row)
        [device] = self.adapter.owned(self.device.pk)
        self.assertEqual(row.adapter_device_id, device["id"])
        self.assertTrue(self.adapter.link_requests()[0]["body"]["expected_device_id"] == 999)
        revision = NSOIntentRevision.objects.get(device_id=self.device.pk, scope="vlan")
        self.assertIsNone(revision.verified_revision)

    def _swap_addresses_after_discovery(self, times):
        """Change the primary address after the claim computed its footprint, *times* times (D2)."""
        from ipam.models import IPAddress

        from netbox_nso_plugin import management_lifecycle

        original = management_lifecycle._control_footprint
        calls = {"count": 0}

        def footprint(device_id):
            discovered = original(device_id)
            if calls["count"] < times:
                calls["count"] += 1
                self.device.primary_ip4 = IPAddress.objects.create(address=f"192.0.2.{100 + calls['count']}/32")
                self.device.save()
            return discovered

        return patch.object(management_lifecycle, "_control_footprint", side_effect=footprint)

    def test_an_address_change_before_the_lock_recomputes_the_footprint(self):
        """AC4 / D2: the claim never ends without work; it re-reads the footprint and sends the new address."""
        with self._swap_addresses_after_discovery(1):
            run = run_link(self.row.pk, deadline=deadline())
        self.assertEqual(run.result, LinkResult.LINKED)
        self.assertEqual(self.adapter.link_requests()[0]["body"]["control"]["primary_ip"], "192.0.2.101")

    def test_addresses_that_keep_moving_leave_the_work_owed(self):
        with self._swap_addresses_after_discovery(3):
            run = run_link(self.row.pk, deadline=deadline())
        self.assertEqual(run.result, LinkResult.ADDRESSES_CHANGED)
        self.assertEqual(self.adapter.link_requests(), [])
        self.assertTrue(_reload(self.row).link_owed)
        self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.LINKED)

    def test_an_operator_refusal_keeps_the_work_owed_with_a_long_backoff(self):
        """W7: identity_claimed stays owed; it is not marked served."""
        self.adapter.add_device(netbox_device_id=424242, nso_instance="inst", nso_device_name="one-node")
        run = run_link(self.row.pk, deadline=deadline())
        self.assertEqual((run.result, run.recorded), (LinkResult.REFUSED, True))
        row = _reload(self.row)
        self.assertTrue(row.link_owed)
        self.assertIn("another NetBox device", row.adapter_link_error)
        self.assertGreater(row.link_retry_at - row.adapter_link_attempted_at, datetime.timedelta(minutes=29))
        self.assertFalse(row.link_ready)
        self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.BACKOFF)
        expire_backoff(self.row)
        self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.REFUSED)

    def test_transient_answers_keep_the_work_owed_with_a_short_backoff(self):
        for status, reason in ((409, "device_busy"), (409, "retry"), (503, None), (409, "active_oob_conflict")):
            with self.subTest(reason=reason or status):
                payload = (
                    {"error": {"code": "job_admission_exhausted", "message": "x", "detail": {}}}
                    if status == 503
                    else {"error": {"code": "conflict", "message": reason, "detail": {"reason": reason}}}
                )
                self.adapter.refuse_next.append((status, payload))
                expire_backoff(self.row)
                run = run_link(self.row.pk, deadline=deadline())
                self.assertEqual(run.result, LinkResult.FAILED)
                row = _reload(self.row)
                self.assertTrue(row.link_owed)
                self.assertNotEqual(row.adapter_link_error, "")
                self.assertLess(row.link_retry_at - row.adapter_link_attempted_at, datetime.timedelta(minutes=2))

    def test_a_lost_response_is_uncertain_and_the_next_attempt_records_the_replayed_state(self):
        """Scenario 17: a committed link whose response is lost re-sends the desired state."""
        self.adapter.drop_response_once = True
        run = run_link(self.row.pk, deadline=deadline())
        self.assertEqual(run.result, LinkResult.UNCERTAIN)
        self.assertTrue(_reload(self.row).link_owed)
        expire_backoff(self.row)
        run = run_link(self.row.pk, deadline=deadline())
        self.assertEqual(run.result, LinkResult.LINKED)
        row = _reload(self.row)
        self.assertEqual(row.adapter_device_id, self.adapter.owned(self.device.pk)[0]["id"])
        self.assertEqual(len(self.adapter.owned(self.device.pk)), 1)


class TestSourceChange(TestCase):
    """AC5, AC6: a source edit fences reads until a link for the new source is recorded."""

    def setUp(self):
        self.adapter = LinkAdapter().install(self)
        self.instance = make_instance()
        self.device = make_device("src")
        self.row = manage(self.device, instance=self.instance, name="old-name")
        run_link(self.row.pk, deadline=deadline())

    def test_a_rekey_clears_the_fence_only_with_the_new_identity_recorded(self):
        row = _reload(self.row)
        row.nso_device_name = "new-name"
        from netbox_nso_plugin.management_lifecycle import save_management

        save_management(row, update_fields=["nso_device_name"])
        row = _reload(self.row)
        self.assertTrue(row.source_rekey_pending)
        self.assertFalse(row.link_ready)
        self.adapter.refuse_next.append((503, {"error": {"code": "job_admission_exhausted", "message": "x"}}))
        run_link(self.row.pk, deadline=deadline())
        self.assertTrue(_reload(self.row).source_rekey_pending, "D4: a failed rekey stays fenced and owed")

        expire_backoff(self.row)
        run = run_link(self.row.pk, deadline=deadline())

        self.assertEqual(run.result, LinkResult.LINKED)
        row = _reload(self.row)
        self.assertFalse(row.source_rekey_pending)
        self.assertEqual(row.adapter_source_epoch, 2)
        self.assertEqual(row.link_bound, {"nso_instance": "inst", "nso_device_name": "new-name"})
        self.assertTrue(row.link_ready)


class TestRecord(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    """Interleavings between one attempt's request and edits, other attempts and record failures."""

    def setUp(self):
        super().setUp()
        self.adapter = LinkAdapter().install(self)
        self.instance = make_instance()
        self.device = make_device("rec", address="192.0.2.20/32")
        self.row = manage(self.device, instance=self.instance, name="rec-node")

    def _held_attempt(self):
        gate = Gate()
        self.adapter.before_apply = gate
        worker = Worker(lambda: run_link(self.row.pk, deadline=deadline())).start(self, release=(gate.release,))
        assert gate.entered.wait(10), "the attempt never reached the adapter"
        return gate, worker

    def test_a_second_attempt_is_busy_while_the_first_sends(self):
        """AC1: one live claim per row; the second attempt sends nothing."""
        gate, worker = self._held_attempt()
        self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.BUSY)
        gate.release.set()
        self.assertEqual(worker.wait_result().result, LinkResult.LINKED)
        self.assertEqual(len(self.adapter.link_requests()), 1)

    def test_an_expired_lease_lets_a_new_claim_win_and_discards_the_old_answer(self):
        """AC1 restated: the old attempt's late request is stale at the adapter, its record is discarded."""
        gate, worker = self._held_attempt()
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(
            link_claimed_at=datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC)
        )
        second = run_link(self.row.pk, deadline=deadline())
        gate.release.set()
        first = worker.wait_result()

        self.assertEqual(second, link_runner.LinkRun(LinkResult.LINKED, True))
        self.assertFalse(first.recorded)
        first_seq, second_seq = (int(request["headers"]["X-Link-Seq"]) for request in self.adapter.link_requests())
        self.assertLess(first_seq, second_seq)
        self.assertEqual(self.adapter.links[self.device.pk]["seq"], second_seq)
        self.assertEqual(_reload(self.row).adapter_link_error, "")

    def test_an_edit_during_the_request_keeps_the_newer_request_owed(self):
        """AC2, acceptance 1: the outcome serves the request it froze; the edit stays pending."""
        gate, worker = self._held_attempt()
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(auto_apply=True)
        gate.release.set()
        self.assertEqual(worker.wait_result().result, LinkResult.LINKED)
        row = _reload(self.row)
        self.assertEqual((row.link_served, row.link_requested), (1, 2))
        self.assertTrue(row.link_owed)
        self.assertEqual(row.adapter_link_error, "")

        run_link(self.row.pk, deadline=deadline())

        self.assertTrue(self.adapter.link_requests()[-1]["body"]["control"]["auto_apply"])
        row = _reload(self.row)
        self.assertEqual((row.link_served, row.link_requested), (2, 2))

    def test_a_failure_answered_after_newer_demand_records_no_error_and_no_backoff(self):
        """F13: a corrective edit during a failing request stays eligible at once; the old failure shows nothing."""
        self.adapter.refuse_next.append((422, {"error": {"code": "validation_error", "message": "bad address"}}))
        gate, worker = self._held_attempt()
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(auto_apply=True)
        gate.release.set()
        run = worker.wait_result()
        self.assertEqual((run.result, run.recorded), (LinkResult.REFUSED, True))
        row = _reload(self.row)
        self.assertEqual(row.adapter_link_error, "")
        self.assertIsNone(row.link_retry_at)
        self.assertTrue(row.link_owed)
        self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.LINKED)
        self.assertTrue(_reload(self.row).link_ready)

    def test_an_answer_for_another_sequence_keeps_the_work_owed(self):
        """F14: a success document that names another link sequence is invalid; nothing is recorded."""
        answer = {
            "device_id": 77,
            "source_epoch": 1,
            # The claim takes the next sequence value; the answer names the one after it.
            "link_seq": link_runner.issued_link_seq() + 2,
            "control_link_seq": 3,
            "created": True,
            "rebound": False,
            "identity_changed": True,
            "sync_job_id": 5,
        }
        self.adapter.refuse_next.append((200, answer))
        run = run_link(self.row.pk, deadline=deadline())
        self.assertNotEqual(int(self.adapter.link_requests()[-1]["headers"]["X-Link-Seq"]), answer["link_seq"])
        self.assertNotEqual(run.result, LinkResult.LINKED)
        row = _reload(self.row)
        self.assertTrue(row.link_owed)
        self.assertIsNone(row.adapter_device_id)
        self.assertEqual(row.link_served, 0)

    def test_a_replayed_rekey_frees_the_identity_it_left(self):
        """F13: a lost A-to-B rekey answered again as a no-op still frees A for the row that waits for it."""
        run_link(self.row.pk, deadline=deadline())
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(nso_device_name="rec-node-b")
        waiting = manage(make_device("rec", 2), instance=self.instance, name="rec-node")
        self.assertEqual(run_link(waiting.pk, deadline=deadline()).result, LinkResult.REFUSED)
        self.assertIsNotNone(_reload(waiting).link_retry_at)
        self.adapter.drop_response_once = True
        self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.UNCERTAIN)
        expire_backoff(self.row)

        replay = run_link(self.row.pk, deadline=deadline())

        self.assertEqual(replay.result, LinkResult.LINKED)
        self.assertIsNone(_reload(waiting).link_retry_at, "the freed identity kept the waiting row's backoff")
        self.assertEqual(run_link(waiting.pk, deadline=deadline()).result, LinkResult.LINKED)

    def test_a_refusal_recorded_after_the_waiter_read_keeps_its_backoff(self):
        """The freed identity clears only the backoff it read; a newer refusal for another name stays."""
        run_link(self.row.pk, deadline=deadline())
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(nso_device_name="rec-node-b")
        waiting = manage(make_device("rec", 2), instance=self.instance, name="rec-node")
        self.assertEqual(run_link(waiting.pk, deadline=deadline()).result, LinkResult.REFUSED)
        rearmed = datetime.datetime(2030, 1, 1, tzinfo=datetime.UTC)
        real_write = link_runner._write

        def rename_and_refuse_first(management, **values):
            if management.pk == waiting.pk:
                # Between the read and the write: the row moves to another name, then a refusal re-arms its backoff.
                NSODeviceManagement.objects.filter(pk=waiting.pk).update(nso_device_name="rec-node-c")
                NSODeviceManagement.objects.filter(pk=waiting.pk).update(link_retry_at=rearmed)
            return real_write(management, **values)

        with patch.object(link_runner, "_write", side_effect=rename_and_refuse_first):
            self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.LINKED)
        row = _reload(waiting)
        self.assertEqual((row.nso_device_name, row.link_retry_at), ("rec-node-c", rearmed))

    def test_a_binding_change_during_the_request_writes_no_mapping_and_no_banner(self):
        """Acceptance 1: a superseded result records nothing but the claim release."""
        gate, worker = self._held_attempt()
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(nso_device_name="moved-node")
        gate.release.set()
        run = worker.wait_result()
        self.assertEqual(run.result, LinkResult.SUPERSEDED)
        row = _reload(self.row)
        self.assertIsNone(row.adapter_device_id)
        self.assertEqual((row.adapter_link_error, row.link_claim_token, row.link_served), ("", "", 0))
        self.assertIsNone(row.link_retry_at)

    def test_an_address_change_during_the_request_keeps_demand(self):
        """r2 change 15: the settlement compares the effective addresses with the target."""
        from ipam.models import IPAddress

        gate, worker = self._held_attempt()
        self.device.primary_ip4 = IPAddress.objects.create(address="192.0.2.21/32")
        self.device.save()
        gate.release.set()
        self.assertEqual(worker.wait_result().result, LinkResult.LINKED)
        self.assertTrue(_reload(self.row).link_owed)
        run_link(self.row.pk, deadline=deadline())
        self.assertEqual(self.adapter.link_requests()[-1]["body"]["control"]["primary_ip"], "192.0.2.21")

    def test_a_success_whose_record_fails_stays_owed_and_the_next_run_records_it(self):
        """AC3 / D1, interleaving 17: nothing is recorded; no older failure replaces the success later."""
        with patch.object(link_runner, "_record", side_effect=DatabaseError("record lost")):
            run = run_link(self.row.pk, deadline=deadline())
        self.assertEqual(run, link_runner.LinkRun(LinkResult.LINKED, False))
        row = _reload(self.row)
        self.assertTrue(row.link_owed)
        self.assertNotEqual(row.link_claim_token, "")
        self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.BUSY)

        NSODeviceManagement.objects.filter(pk=self.row.pk).update(
            link_claimed_at=datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC)
        )
        self.assertEqual(run_link(self.row.pk, deadline=deadline()), link_runner.LinkRun(LinkResult.LINKED, True))
        row = _reload(self.row)
        self.assertFalse(row.link_owed)
        self.assertEqual(row.adapter_link_error, "")

    def test_a_failure_whose_record_fails_stays_owed_without_a_banner(self):
        """Interleaving 17, the failure half, through a real record-write failure (F15: the reason stays)."""
        from ._outbox_case import HeldRowLock

        self.adapter.refuse_next.append(
            (409, {"error": {"code": "conflict", "message": "x", "detail": {"reason": "identity_claimed"}}})
        )
        gate = Gate()
        self.adapter.before_apply = gate

        def attempt():
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '300ms'")
            return run_link(self.row.pk, deadline=deadline())

        worker = Worker(attempt).start(self, release=(gate.release,))
        assert gate.entered.wait(10), "the attempt never reached the adapter"
        with HeldRowLock(self.row):
            gate.release.set()
            run = worker.wait_result()
        self.assertEqual(run, link_runner.LinkRun(LinkResult.REFUSED, False, link_runner._MESSAGES["identity_claimed"]))
        row = _reload(self.row)
        self.assertTrue(row.link_owed)
        self.assertEqual(row.adapter_link_error, "")
        self.assertIsNone(row.link_retry_at)

    def test_the_record_lock_wait_failing_leaves_the_claim_to_expire(self):
        """D1 through a real lock wait: the record cannot take the row, so nothing is written."""
        from ._outbox_case import HeldRowLock

        gate = Gate()
        self.adapter.before_apply = gate

        def attempt():
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '300ms'")
            return run_link(self.row.pk, deadline=deadline())

        worker = Worker(attempt).start(self, release=(gate.release,))
        assert gate.entered.wait(10), "the attempt never reached the adapter"
        with HeldRowLock(self.row):
            gate.release.set()
            run = worker.wait_result()
        self.assertEqual(run, link_runner.LinkRun(LinkResult.LINKED, False))
        row = _reload(self.row)
        self.assertTrue(row.link_owed)
        self.assertNotEqual(row.link_claim_token, "")
        self.assertIsNone(row.adapter_device_id)
