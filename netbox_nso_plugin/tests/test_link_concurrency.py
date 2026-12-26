# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930: link interleavings on real PostgreSQL connections, each with an observed lock wait."""

from __future__ import annotations

import threading
import time
import unittest

from django.db import IntegrityError, OperationalError, connection, transaction
from django.test import SimpleTestCase, TransactionTestCase

from netbox_nso_plugin import link_runner
from netbox_nso_plugin.apply_state import lock_device_intent_transaction
from netbox_nso_plugin.link_runner import LinkResult, run_link
from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance, NSOLinkRetirement, NSOProvisionTombstone

from ._link_adapter import LinkAdapter
from ._link_case import Worker, deadline, make_device, make_instance, manage
from ._outbox_case import HeldRowLock, end_waiting_holder, wait_until_postgres_blocks
from .mixins import IntentPushResetMixin, _CascadeFlushMixin


class Holder:
    """Run *work* in a transaction on its own connection, and hold that transaction until released."""

    def __init__(self, work):
        self.work = work
        self.ready = threading.Event()
        self.release = threading.Event()
        self.error = None
        self.pid = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    self.pid = cursor.fetchone()[0]
                self.work()
                self.ready.set()
                self.release.wait(30)
        except BaseException as exc:  # noqa: BLE001 (re-raised by join on the test thread)
            self.error = exc
            self.ready.set()
        finally:
            connection.close()

    def __enter__(self):
        self.thread.start()
        if not self.ready.wait(15):
            end_waiting_holder(self)
            raise AssertionError("the holder never finished its work")
        if self.error is not None:
            raise self.error
        return self

    def __exit__(self, *exc):
        self.release.set()
        self.thread.join(15)
        if self.error is not None and exc[0] is None:
            raise self.error


class PidWorker(Worker):
    """A :class:`Worker` that records its backend pid before it runs *work*."""

    def __init__(self, work):
        super().__init__(work)
        self.pid = None
        self.started = threading.Event()

    def _run(self):
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                self.pid = cursor.fetchone()[0]
            self.started.set()
            self.result = self.work()
        except BaseException as exc:  # noqa: BLE001 (re-raised by join)
            self.error = exc
            self.started.set()
        finally:
            connection.close()

    def start(self, case, *, release=()):
        """Start the thread and wait for its pid. At *case* cleanup, set each *release* event, then join it."""
        super().start(case, release=release)
        assert self.started.wait(10)
        return self


class TestWorkerCleanup(SimpleTestCase):
    def test_a_failed_test_releases_its_worker_then_joins_it(self):
        """A test that fails before it releases its worker still ends the worker before its teardown."""
        release = threading.Event()
        workers = []

        class Failing(unittest.TestCase):
            def runTest(inner):  # noqa: N805 (the outer test case is self)
                workers.append(Worker(lambda: release.wait(60)).start(inner, release=(release,)))
                inner.fail("an assertion fails while the worker waits")

        result = unittest.TestResult()
        started = time.monotonic()
        Failing().run(result)
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(result.errors, [])
        self.assertFalse(workers[0].thread.is_alive(), "the worker outlived its test")
        self.assertLess(time.monotonic() - started, 10, "the cleanup joined the worker before it released it")


class _ConcurrencyCase(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.adapter = LinkAdapter().install(self)
        self.instance = make_instance()


class TestHolderSetupTimeout(_ConcurrencyCase):
    """A holder whose setup times out in a lock wait ends before the teardown."""

    def test_a_row_lock_holder(self):
        row = manage(make_device("hold", 1), instance=self.instance, name="hold-1")
        with HeldRowLock(row):
            blocked = HeldRowLock(NSODeviceManagement.objects.get(pk=row.pk))
            with self.assertRaises(AssertionError):
                blocked.__enter__()
            self.assertFalse(blocked.thread.is_alive(), "the waiting holder outlived its setup")
            self.assertIsInstance(blocked.error, OperationalError)
            self.assertIn("canceling statement due to user request", str(blocked.error))

    def test_a_lock_wait_that_starts_after_the_setup_timeout(self):
        row = manage(make_device("hold", 3), instance=self.instance, name="hold-3")

        def late_lock_wait():
            # The holder's setup gives up after 15 s; this lock wait starts after that.
            time.sleep(16)
            list(NSODeviceManagement.objects.select_for_update().filter(pk=row.pk))

        with HeldRowLock(row):
            blocked = Holder(late_lock_wait)
            with self.assertRaises(AssertionError):
                blocked.__enter__()
            self.assertFalse(blocked.thread.is_alive(), "the late lock wait outlived the setup")
            self.assertIsInstance(blocked.error, OperationalError)
            self.assertIn("canceling statement due to user request", str(blocked.error))

    def test_a_transaction_holder(self):
        row = manage(make_device("hold", 2), instance=self.instance, name="hold-2")
        with HeldRowLock(row):
            blocked = Holder(lambda: list(NSODeviceManagement.objects.select_for_update().filter(pk=row.pk)))
            with self.assertRaises(AssertionError):
                blocked.__enter__()
            self.assertFalse(blocked.thread.is_alive(), "the waiting holder outlived its setup")
            self.assertIsInstance(blocked.error, OperationalError)
            self.assertIn("canceling statement due to user request", str(blocked.error))


class TestClaimWaitsForAnEdit(_ConcurrencyCase):
    def test_a_claim_waits_behind_an_operator_edit_and_freezes_its_values(self):
        """The claim takes the row under the control footprint: an uncommitted edit holds it back."""
        row = manage(make_device("conc", 1), instance=self.instance, name="conc-1")

        def edit():
            NSODeviceManagement.objects.filter(pk=row.pk).update(auto_apply=True)

        with Holder(edit):
            worker = PidWorker(lambda: run_link(row.pk, deadline=deadline())).start(self)
            wait_until_postgres_blocks(worker.pid, "the link claim")
        self.assertEqual(worker.wait_result().result, LinkResult.LINKED)
        [request] = self.adapter.link_requests()
        self.assertTrue(request["body"]["control"]["auto_apply"])
        row.refresh_from_db()
        self.assertEqual(row.link_served, row.link_requested)


class TestInstanceTrigger(_ConcurrencyCase):
    """Interleaving 14 and NB5: the instance-id trigger against a concurrent claim and a concurrent insert."""

    def test_a_claim_holds_the_instance_id_until_it_commits_then_the_change_is_refused(self):
        from unittest.mock import patch

        self.adapter.instances.add("conc-inst")
        instance = make_instance("conc-inst")
        row = manage(make_device("conc", 2), instance=instance, name="conc-2")
        claimed = threading.Event()
        release = threading.Event()
        allocate = link_runner.allocate_link_seq

        def held_allocation():
            claimed.set()
            assert release.wait(15)
            return allocate()

        with patch.object(link_runner, "allocate_link_seq", side_effect=held_allocation):
            claim = PidWorker(lambda: run_link(row.pk, deadline=deadline())).start(self, release=(release,))
            assert claimed.wait(15), "the claim never read the instance"

            def correct():
                with transaction.atomic():
                    NSOInstance.objects.filter(pk=instance.pk).update(adapter_instance_id="corrected")

            update = PidWorker(correct).start(self, release=(release,))
            wait_until_postgres_blocks(update.pid, "the instance id update")
            release.set()
            self.assertEqual(claim.wait_result().result, LinkResult.LINKED)
        with self.assertRaises(IntegrityError):
            update.wait_result()
        self.assertEqual(self.adapter.link_requests()[0]["body"]["identity"]["nso_instance"], "conc-inst")

    def test_an_uncommitted_insert_takes_the_corrected_id_on_its_first_link(self):
        """A deferred foreign key takes no lock at insert: the change commits first and the new row follows it."""
        self.adapter.instances.add("corrected-b")
        instance = make_instance("conc-inst-b")
        device = make_device("conc", 3)
        created = {}

        def insert():
            created["row"] = manage(device, instance=instance, name="conc-3")

        with Holder(insert):
            NSOInstance.objects.filter(pk=instance.pk).update(adapter_instance_id="corrected-b")
        row = created["row"]
        self.assertEqual(run_link(row.pk, deadline=deadline()).result, LinkResult.LINKED)
        self.assertEqual(self.adapter.link_requests()[0]["body"]["identity"]["nso_instance"], "corrected-b")


class TestOrphanRecheck(_ConcurrencyCase):
    def test_the_orphan_pass_rechecks_under_the_device_lock(self):
        """K1: a row being created for N holds L4(N); the orphan pass waits and then sees it."""
        anchor = manage(make_device("conc", 4), instance=self.instance, name="anchor")
        run_link(anchor.pk, deadline=deadline())
        device = make_device("conc", 5)
        self.adapter.add_device(netbox_device_id=device.pk, nso_instance="inst", nso_device_name="arriving")

        def create():
            # The management writer takes L4(N) itself; the test does not take it for it.
            manage(device, instance=self.instance, name="arriving")

        with Holder(create):
            by_owner = link_runner.index_by_owner(self.adapter.inventory())
            worker = PidWorker(lambda: link_runner._write_orphan_retirements(by_owner, deadline=deadline())).start(self)
            wait_until_postgres_blocks(worker.pid, "the orphan re-check", locktype="advisory")
        self.assertEqual(worker.wait_result(), 0)
        self.assertFalse(NSOLinkRetirement.objects.exists())


class TestTombstoneLockOrder(_ConcurrencyCase):
    """Interleaving 22: attempt creation and the sweep both take L4(N) first, so they cannot deadlock."""

    def test_creation_and_the_sweep_queue_on_the_device_lock(self):
        from netbox_nso_plugin.onboarding import onboard_candidate
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        from .test_onboarding import _device

        device = _device("conc-prov", ip="198.51.100.40/32")
        adapter_device = self.adapter.add_device(netbox_device_id=device.pk, nso_instance="inst", nso_device_name="old")
        earlier = NSOProvisionTombstone.objects.create(
            netbox_device_id=device.pk,
            nso_instance="inst",
            nso_device_name="old",
            canonical_request={},
            state="terminal",
            terminal_status="succeeded",
            terminal_evidence={"status": "succeeded", "result": {"ok": True, "device_id": adapter_device}},
            adapter_device_id=adapter_device,
            attempt_sequence=1,
        )

        def hold_device_lock():
            lock_device_intent_transaction(device.pk)

        with Holder(hold_device_lock):
            sweep = PidWorker(lambda: sweep_provision_tombstones(earlier.provision_attempt_id)).start(self)
            create = PidWorker(
                lambda: onboard_candidate(device, self.instance, ned_id="cisco-ios-cli-6.114:cisco-ios-cli-6.114")
            ).start(self)
            wait_until_postgres_blocks(sweep.pid, "the sweep", locktype="advisory")
            wait_until_postgres_blocks(create.pid, "the attempt creation", locktype="advisory")
            time.sleep(0.2)
        self.assertEqual(sweep.wait_result(), (1, 1))
        self.assertTrue(create.wait_result()["ok"])
        earlier.refresh_from_db()
        self.assertEqual(earlier.state, "closed")


class TestOpenAttemptPollLockOrder(_ConcurrencyCase):
    def test_the_open_attempt_poll_takes_the_device_lock_first(self):
        """Rule A, review guard note: the poll of an open attempt queues on L4(N) before the tombstone row."""
        from netbox_nso_plugin.onboarding import onboard_candidate
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        from .test_onboarding import _device

        anchor = manage(make_device("poll", 1), instance=self.instance, name="poll-anchor")
        run_link(anchor.pk, deadline=deadline())
        device = _device("conc-poll", ip="198.51.100.41/32")
        self.adapter.hold_provisions = True
        self.assertTrue(
            onboard_candidate(device, self.instance, ned_id="cisco-ios-cli-6.114:cisco-ios-cli-6.114")["ok"]
        )
        tombstone = NSOProvisionTombstone.objects.get(netbox_device_id=device.pk, state="open")

        with Holder(lambda: lock_device_intent_transaction(device.pk)):
            poll = PidWorker(lambda: sweep_provision_tombstones(tombstone.provision_attempt_id)).start(self)
            wait_until_postgres_blocks(poll.pid, "the open attempt poll", locktype="advisory")
        self.assertEqual(poll.wait_result(), (1, 0))
        self.assertEqual(NSOProvisionTombstone.objects.get(pk=tombstone.pk).state, "open")


class TestClaimsShareTheInstanceRow(_ConcurrencyCase):
    def test_a_claim_does_not_hold_back_another_devices_claim(self):
        """The claim reads the shared instance row under FOR SHARE, which other claims also take."""
        from unittest.mock import patch

        first = manage(make_device("share", 1), instance=self.instance, name="share-1")
        second = manage(make_device("share", 2), instance=self.instance, name="share-2")
        claimed = threading.Event()
        release = threading.Event()
        allocate = link_runner.allocate_link_seq
        calls = {"count": 0}

        def held_once():
            calls["count"] += 1
            if calls["count"] == 1:
                claimed.set()
                assert release.wait(15)
            return allocate()

        with patch.object(link_runner, "allocate_link_seq", side_effect=held_once):
            held = PidWorker(lambda: run_link(first.pk, deadline=deadline())).start(self, release=(release,))
            assert claimed.wait(15), "the first claim never read the instance"
            try:
                self.assertEqual(run_link(second.pk, deadline=deadline()).result, LinkResult.LINKED)
            finally:
                release.set()
            self.assertEqual(held.wait_result().result, LinkResult.LINKED)
