# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930: retirements of moved and deleted rows, and the orphan pass, through the periodic job.

Each test asserts what the adapter double ends up holding after real plugin passes. An edit
"during" a request runs in the double's request hook, on the send thread's own connection,
so it commits between the claim and the record exactly as a concurrent operator edit does.
"""

from __future__ import annotations

import threading
import time
from unittest.mock import patch

from django.db import connection, transaction
from django.test import TransactionTestCase

from netbox_nso_plugin import link_runner
from netbox_nso_plugin.jobs import RefreshDeviceSyncCacheJob
from netbox_nso_plugin.link_runner import LinkResult, run_link
from netbox_nso_plugin.models import NSODeviceManagement, NSOLinkRetirement, NSOProvisionTombstone

from ._link_adapter import LinkAdapter
from ._link_case import BehindClock, deadline, make_device, make_instance, manage
from .mixins import IntentPushResetMixin, _CascadeFlushMixin


def tick():
    """Run one periodic maintenance tick through its real entry point."""
    RefreshDeviceSyncCacheJob._run(time.monotonic() + 200, {}, {}, {}, {})


def _reload(row):
    return NSODeviceManagement.objects.get(pk=row.pk)


def _journal(device_id):
    from extras.models import JournalEntry

    return list(JournalEntry.objects.filter(assigned_object_id=device_id).order_by("pk"))


class _LinkPassCase(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.adapter = LinkAdapter().install(self)
        self.instance = make_instance()

    def held_requests(self, action, *, method="PUT"):
        """Run *action* inside the next adapter request of *method*, before the adapter applies it."""
        armed = {"on": True}

        def hook(request_method, path, body):
            if armed["on"] and request_method == method:
                armed["on"] = False
                action()

        self.adapter.before_apply = hook


class TestManagementRetirement(_LinkPassCase):
    def setUp(self):
        super().setUp()
        self.device = make_device("ret", 1)
        self.other = make_device("ret", 2)
        self.row = manage(self.device, instance=self.instance, name="ret-node")
        run_link(self.row.pk, deadline=deadline())

    def test_a_deleted_row_is_offboarded_and_journaled(self):
        from extras.models import JournalEntry

        [device] = self.adapter.owned(self.device.pk)
        NSODeviceManagement.objects.get(pk=self.row.pk).delete()
        tick()
        self.assertEqual(self.adapter.owned(self.device.pk), [])
        self.assertFalse(NSOLinkRetirement.objects.exists())
        [entry] = JournalEntry.objects.filter(assigned_object_id=self.device.pk)
        self.assertEqual(entry.kind, "warning")
        self.assertIn(f"device {device['id']}", entry.comments)

    def test_a_moved_row_retires_its_old_device_before_it_binds_the_new_one(self):
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(device_id=self.other.pk)
        self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.LINKED)
        methods = [request["method"] for request in self.adapter.link_requests("PUT")[1:]]
        retire = self.adapter.link_requests("DELETE")
        self.assertEqual(len(retire), 1)
        self.assertLess(
            self.adapter.requests.index(retire[0]), self.adapter.requests.index(self.adapter.link_requests("PUT")[-1])
        )
        self.assertEqual(methods, ["PUT"])
        self.assertEqual(self.adapter.owned(self.device.pk), [])
        self.assertEqual(len(self.adapter.owned(self.other.pk)), 1)

    def test_a_row_back_on_its_device_drops_the_retirement(self):
        """NB4: a pending (M, N) retirement is dropped when M's device is N again."""
        rows = NSODeviceManagement.objects.filter(pk=self.row.pk)
        rows.update(device_id=self.other.pk)
        rows.update(device_id=self.device.pk)
        self.assertEqual(
            sorted(NSOLinkRetirement.objects.values_list("netbox_device_id", flat=True)),
            sorted([self.device.pk, self.other.pk]),
        )
        self.assertEqual(run_link(self.row.pk, deadline=deadline()).result, LinkResult.LINKED)
        self.assertFalse(NSOLinkRetirement.objects.exists())
        self.assertEqual(len(self.adapter.owned(self.device.pk)), 1, "the device the row binds stays")

    def test_the_pass_does_not_send_a_retirement_of_the_device_the_row_is_back_on(self):
        rows = NSODeviceManagement.objects.filter(pk=self.row.pk)
        rows.update(device_id=self.other.pk)
        rows.update(device_id=self.device.pk)
        [device] = self.adapter.owned(self.device.pk)
        tick()
        self.assertEqual(self.adapter.owned(self.device.pk), [device], "the bound device was never offboarded")
        self.assertFalse(NSOLinkRetirement.objects.exists())
        self.assertTrue(_reload(self.row).link_ready)

    def test_retirements_of_one_row_run_in_sequence_order(self):
        third = make_device("ret", 3)
        rows = NSODeviceManagement.objects.filter(pk=self.row.pk)
        rows.update(device_id=self.other.pk)
        run_link(self.row.pk, deadline=deadline())
        rows.update(device_id=third.pk)
        run_link(self.row.pk, deadline=deadline())
        retired = [int(request["path"].split("/")[-2]) for request in self.adapter.link_requests("DELETE")]
        self.assertEqual(retired, [self.device.pk, self.other.pk])
        self.assertEqual(self.adapter.owned(self.device.pk) + self.adapter.owned(self.other.pk), [])

    def test_a_delayed_create_across_a_move_then_reuse_of_the_old_device(self):
        """Interleaving 1: the delayed bind lands for N1 after the move; N1 is retired, then reused."""
        link_runner.request_link(self.row.pk)
        successor_device = self.device

        def move():
            NSODeviceManagement.objects.filter(pk=self.row.pk).update(device_id=self.other.pk)

        self.held_requests(move)
        delayed = run_link(self.row.pk, deadline=deadline())
        self.assertEqual(delayed.result, LinkResult.SUPERSEDED)
        successor = manage(successor_device, instance=self.instance, name="successor-node")
        tick()
        tick()
        [n1] = self.adapter.owned(successor_device.pk)
        self.assertEqual(
            (n1["nso_device_name"], self.adapter.links[successor_device.pk]["key"]["management_key"]),
            ("successor-node", successor.pk),
        )
        self.assertEqual(len(self.adapter.owned(self.other.pk)), 1)
        self.assertTrue(_reload(successor).link_ready)

    def test_a_delayed_delete_after_the_successor_binds_is_complete(self):
        """Interleaving 2: the retirement meets a newer bind of the successor (link_stale) and deletes nothing."""
        NSODeviceManagement.objects.get(pk=self.row.pk).delete()
        successor = manage(self.device, instance=self.instance, name="ret-node")
        self.assertEqual(run_link(successor.pk, deadline=deadline()).result, LinkResult.LINKED)
        tick()
        self.assertFalse(NSOLinkRetirement.objects.exists())
        [device] = self.adapter.owned(self.device.pk)
        self.assertEqual(
            self.adapter.links[self.device.pk]["key"], {"kind": "management", "management_key": successor.pk}
        )
        [entry] = _journal(self.device.pk)
        self.assertIn("may already have offboarded", entry.comments)

    def test_a_retirement_of_a_never_bound_device_is_superseded(self):
        """Interleaving 2, superseded: the key that holds N is not the row's, so nothing is deleted."""
        late = manage(make_device("ret", 4), instance=self.instance, name="late-node")
        NSODeviceManagement.objects.filter(pk=late.pk).update(device_id=make_device("ret", 5).pk)
        [retirement] = NSOLinkRetirement.objects.filter(management_key=late.pk)
        run = link_runner.run_retirement(retirement.pk, deadline=deadline())
        self.assertEqual((run.complete, run.outcome), (True, "superseded"))
        [entry] = _journal(late.device_id)
        self.assertIn("offboarded nothing", entry.comments)

    def test_a_retired_link_without_a_device_says_nothing_was_offboarded(self):
        """F10: the adapter answers retired with no device id when the owner is already gone."""
        for device in self.adapter.owned(self.device.pk):
            del self.adapter.devices[device["id"]]
        NSODeviceManagement.objects.get(pk=self.row.pk).delete()
        tick()
        self.assertFalse(NSOLinkRetirement.objects.exists())
        [entry] = _journal(self.device.pk)
        self.assertIn("nothing was offboarded", entry.comments)
        self.assertNotIn("None", entry.comments)

    def test_a_non_string_retirement_outcome_is_a_recorded_failure_with_backoff(self):
        """An outcome that is not a string is an invalid answer: the retirement records it and backs off."""
        from ._adapter_http import make_response

        answered = {}

        def malformed(netbox_device_id, seq, body):
            return make_response(200, {"outcome": answered["outcome"], "device_id": None, "link_seq": seq})

        self.adapter._retire = malformed
        NSODeviceManagement.objects.get(pk=self.row.pk).delete()
        [retirement] = NSOLinkRetirement.objects.all()
        for outcome in ([], {"retired": True}):
            with self.subTest(outcome=outcome):
                answered["outcome"] = outcome
                NSOLinkRetirement.objects.filter(pk=retirement.pk).update(retry_at=None, last_error="")
                run = link_runner.run_retirement(retirement.pk, deadline=deadline())
                self.assertEqual((run.complete, run.outcome), (False, "failed"))
                current = NSOLinkRetirement.objects.get(pk=retirement.pk)
                self.assertEqual((current.claim_token, current.claimed_at), ("", None))
                self.assertIsNotNone(current.retry_at)
                self.assertNotEqual(current.last_error, "")

    def _lock_the_head_retirement(self):
        """Retire two rows, hold the row lock of the first retirement until cleanup, and return both."""
        second = manage(self.other, instance=self.instance, name="ret-node-2")
        run_link(second.pk, deadline=deadline())
        NSODeviceManagement.objects.get(pk=self.row.pk).delete()
        NSODeviceManagement.objects.get(pk=second.pk).delete()
        head, other = NSOLinkRetirement.objects.order_by("link_seq")
        self.assertEqual(other.netbox_device_id, self.other.pk)
        locked, release = threading.Event(), threading.Event()

        def hold():
            try:
                with transaction.atomic():
                    list(NSOLinkRetirement.objects.select_for_update().filter(pk=head.pk))
                    locked.set()
                    release.wait(15)
            finally:
                connection.close()

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        self.addCleanup(holder.join, 20)
        self.addCleanup(release.set)
        self.assertTrue(locked.wait(10))
        return head, other

    def test_a_locked_retirement_moves_behind_the_others_in_the_next_pass(self):
        """A retirement whose lock wait timed out does not hold the first place of the next pass."""
        from netbox_nso_plugin.jobs import lock_waits_until

        head, _other = self._lock_the_head_retirement()
        rotation = {}

        def one_pass():
            pass_deadline = time.monotonic() + 1
            with self.assertLogs("netbox_nso_plugin.jobs", "WARNING"), lock_waits_until(pass_deadline):
                link_runner.drain_link_requests(([], None, None), deadline=pass_deadline, rotation=rotation)

        one_pass()
        self.assertEqual(len(self.adapter.owned(self.other.pk)), 1, "the locked retirement was first")
        self.assertEqual(list(rotation["retirement_skipped"]), [str(head.pk)])
        one_pass()
        self.assertEqual(self.adapter.owned(self.other.pk), [], "the other retirement ran first")
        self.assertEqual(list(NSOLinkRetirement.objects.values_list("pk", flat=True)), [head.pk])

    def test_a_pass_of_locked_retirements_reads_the_database_clock_once(self):
        """Skip stamps carry the clock of the pass start, so no skip and no deadline check adds a query."""
        from ._outbox_case import HeldRowLock, short_lock_timeout

        second = manage(self.other, instance=self.instance, name="ret-node-2")
        run_link(second.pk, deadline=deadline())
        NSODeviceManagement.objects.get(pk=self.row.pk).delete()
        NSODeviceManagement.objects.get(pk=second.pk).delete()
        head, other = NSOLinkRetirement.objects.order_by("link_seq")
        short_lock_timeout(self, "1s")
        rotation = {}
        with (
            HeldRowLock(head),
            HeldRowLock(other),
            patch.object(link_runner, "_db_clock", wraps=link_runner._db_clock) as clock,
            self.assertLogs("netbox_nso_plugin.jobs", "WARNING"),
        ):
            link_runner._run_due_retirements(time.monotonic() + 30, link_runner.RetirementBudget(), rotation)
        self.assertEqual(sorted(rotation["retirement_skipped"]), sorted([str(head.pk), str(other.pk)]))
        self.assertEqual(clock.call_count, 1)

    def test_a_lock_skip_sorts_after_an_earlier_attempt_of_the_same_pass(self):
        """A skip carries its own time, so a retirement attempted before it in the pass runs first next time."""
        from ._link_adapter import _LINK_URL
        from ._outbox_case import HeldRowLock, short_lock_timeout

        second = manage(self.other, instance=self.instance, name="ret-node-2")
        run_link(second.pk, deadline=deadline())
        NSODeviceManagement.objects.get(pk=self.row.pk).delete()
        NSODeviceManagement.objects.get(pk=second.pk).delete()
        head, other = NSOLinkRetirement.objects.order_by("link_seq")
        self.adapter.busy_retirements.add(head.netbox_device_id)
        short_lock_timeout(self, "1s")
        rotation = {}
        with (
            # A skew between the hosts must not move the skip before the attempt.
            patch.object(link_runner, "datetime", BehindClock),
            HeldRowLock(other),
            self.assertLogs("netbox_nso_plugin", "WARNING"),
        ):
            link_runner.drain_link_requests(([], None, None), deadline=time.monotonic() + 30, rotation=rotation)
        self.assertEqual(list(rotation["retirement_skipped"]), [str(other.pk)])
        self.adapter.busy_retirements.clear()
        NSOLinkRetirement.objects.filter(pk=head.pk).update(retry_at=None)
        sent = len(self.adapter.requests)
        link_runner.drain_link_requests(([], None, None), deadline=time.monotonic() + 30, rotation=rotation)
        order = [
            int(_LINK_URL.search(request["path"]).group(1))
            for request in self.adapter.requests[sent:]
            if request["kind"] == "link" and request["method"] == "DELETE"
        ]
        self.assertEqual(order, [head.netbox_device_id, other.netbox_device_id], "the skip sorted before the attempt")

    def test_a_lock_skip_stays_in_the_rotation_when_a_later_retirement_overruns(self):
        """The run's timeout recovery records the skip taken before the alarm, and the interrupted retirement."""
        from unittest.mock import patch

        from netbox_nso_plugin.jobs import _RunTimedOut

        from ._outbox_case import short_lock_timeout

        head, other = self._lock_the_head_retirement()
        # The skipped lock wait leaves the pass time for the next retirement.
        short_lock_timeout(self, "1s")
        real_run_retirement = link_runner.run_retirement
        seen = {}

        def run_or_overrun(retirement_id, **kwargs):
            if retirement_id == other.pk:
                seen.update(rotation.get("retirement_skipped", {}))
                # RQ's alarm, as the job's timeout handler raises it.
                raise _RunTimedOut
            return real_run_retirement(retirement_id, **kwargs)

        rotation = {}
        with (
            patch.object(link_runner, "run_retirement", side_effect=run_or_overrun),
            self.assertLogs("netbox_nso_plugin.jobs", "WARNING"),
            self.assertRaises(_RunTimedOut),
        ):
            link_runner.drain_link_requests(([], None, None), deadline=time.monotonic() + 10, rotation=rotation)
        self.assertEqual(list(seen), [str(head.pk)], "the skip was not in the rotation before the next attempt")
        self.assertEqual(sorted(rotation["retirement_skipped"]), sorted([str(head.pk), str(other.pk)]))


class TestOrphanPass(_LinkPassCase):
    """K1 and the mass-offboard valve: an adapter device no row owns is retired within two passes."""

    def setUp(self):
        super().setUp()
        self.anchor = manage(make_device("orph", 1), instance=self.instance, name="anchor")
        run_link(self.anchor.pk, deadline=deadline())

    def test_an_orphan_is_retired_within_two_passes(self):
        """Acceptance 2."""
        orphan_owner = make_device("orph", 2).pk
        self.adapter.add_device(
            netbox_device_id=orphan_owner,
            nso_instance="inst",
            nso_device_name="lost",
            key={"kind": "management", "management_key": 999},
            seq=1,
        )
        tick()
        tick()
        self.assertEqual(self.adapter.owned(orphan_owner), [])
        [retire] = self.adapter.link_requests("DELETE")
        self.assertIsNone(retire["body"]["management_key"])
        self.assertEqual(retire["body"]["expected_keys"], [{"kind": "management", "management_key": 999}])

    def test_a_lost_offboard_answer_stays_journaled_when_the_retry_is_stale(self):
        """F10: the orphan offboard committed but its answer was lost; a newer bind makes the retry stale."""
        owner = make_device("orph", 6)
        self.adapter.add_device(
            netbox_device_id=owner.pk,
            nso_instance="inst",
            nso_device_name="lost-answer",
            key={"kind": "management", "management_key": 998},
            seq=1,
        )
        self.adapter.drop_retirement_response_once = True
        tick()
        self.assertEqual(self.adapter.owned(owner.pk), [], "the first retirement did not offboard")
        self.assertTrue(NSOLinkRetirement.objects.filter(netbox_device_id=owner.pk).exists())
        row = manage(owner, instance=self.instance, name="lost-answer")
        self.assertEqual(run_link(row.pk, deadline=deadline()).result, LinkResult.LINKED)
        NSOLinkRetirement.objects.update(retry_at=None)
        tick()
        self.assertFalse(NSOLinkRetirement.objects.exists())
        [entry] = _journal(owner.pk)
        self.assertIn("may already have offboarded", entry.comments)

    def test_a_pre_v2_device_with_no_key_is_retired(self):
        orphan_owner = 777001
        self.adapter.add_device(netbox_device_id=orphan_owner, nso_instance="inst", nso_device_name="pre-v2")
        tick()
        self.assertEqual(self.adapter.owned(orphan_owner), [])

    def served_rows(self, count, tag):
        rows = [
            manage(make_device(tag, index), instance=self.instance, name=f"{tag}-{index}") for index in range(count)
        ]
        for row in rows:
            run_link(row.pk, deadline=deadline())
        return rows

    def test_the_valve_skips_only_a_populated_instance_without_rows(self):
        """F9: an instance with no management row keeps its devices; other instances still collect."""
        self.adapter.add_device(netbox_device_id=777002, nso_instance="unmanaged-inst", nso_device_name="x")
        self.adapter.add_device(netbox_device_id=777003, nso_instance="inst", nso_device_name="y")
        with self.assertLogs("netbox_nso_plugin.link_runner", level="WARNING") as logs:
            tick()
        self.assertTrue(any("unmanaged-inst" in line and "no management row" in line for line in logs.output))
        self.assertEqual(len(self.adapter.owned(777002)), 1)
        self.assertEqual(self.adapter.owned(777003), [], "the managed instance's orphan was not collected")

    def test_the_valve_retires_at_most_half_of_an_instance_per_pass(self):
        """F9: one surviving row and ten orphans on an instance lose at most half the inventory per pass."""
        owners = [778000 + index for index in range(10)]
        for owner in owners:
            self.adapter.add_device(netbox_device_id=owner, nso_instance="inst", nso_device_name=f"o{owner}")
        with self.assertLogs("netbox_nso_plugin.link_runner", level="WARNING") as logs:
            tick()
        self.assertEqual(len([owner for owner in owners if not self.adapter.owned(owner)]), 5)
        self.assertTrue(any("held back" in line and "'inst'" in line for line in logs.output))
        self.assertFalse(NSOLinkRetirement.objects.exists(), "the pass decided more than it retired")
        for _pass in range(4):
            tick()
        self.assertEqual([owner for owner in owners if self.adapter.owned(owner)], [])

    def test_the_valve_caps_orphan_retirements_per_pass(self):
        """F9: a large instance still retires at most the absolute cap per pass."""
        self.served_rows(9, "cap")
        owners = [779000 + index for index in range(link_runner.MAX_PENDING_ORPHAN_RETIREMENTS + 10)]
        for owner in owners:
            self.adapter.add_device(netbox_device_id=owner, nso_instance="inst", nso_device_name=f"c{owner}")
        tick()
        self.assertEqual(
            len([owner for owner in owners if not self.adapter.owned(owner)]),
            link_runner.MAX_PENDING_ORPHAN_RETIREMENTS,
        )
        self.assertFalse(NSOLinkRetirement.objects.exists(), "the pass decided more than it retired")

    def lagging_orphans(self, count):
        owners = [882000 + index for index in range(count)]
        for owner in owners:
            self.adapter.add_device(netbox_device_id=owner, nso_instance="inst", nso_device_name=f"lag{owner}")
        # The orphan sends lag: every retirement of these devices answers device_busy.
        self.adapter.busy_retirements = set(owners)
        tick()
        tick()
        return NSOLinkRetirement.objects.filter(management_key__isnull=True).count()

    def test_pending_orphan_retirements_count_against_the_absolute_cap(self):
        """Round 2, finding 1: orphans whose sends lag never pass the absolute cap over two passes."""
        self.assertEqual(self.lagging_orphans(20), link_runner.MAX_PENDING_ORPHAN_RETIREMENTS)

    def test_pending_orphan_retirements_count_against_half_the_instance(self):
        """Round 2, finding 1: orphans whose sends lag never pass half of the instance over two passes."""
        self.assertEqual(self.lagging_orphans(6), 3)

    def test_busy_orphans_of_one_instance_do_not_hold_back_another_instance(self):
        """Round 3, finding 2: pending orphan retirements count per instance, never across instances."""
        held_owners = [883000 + index for index in range(20)]
        for owner in held_owners:
            self.adapter.add_device(netbox_device_id=owner, nso_instance="inst", nso_device_name=f"held{owner}")
        self.adapter.busy_retirements = set(held_owners)
        tick()
        self.assertEqual(NSOLinkRetirement.objects.filter(nso_instance="inst").count(), 10)

        other = make_instance("inst-b")
        self.adapter.instances.add("inst-b")
        anchor_b = manage(make_device("orph-b", 1), instance=other, name="anchor-b")
        run_link(anchor_b.pk, deadline=deadline())
        self.adapter.add_device(netbox_device_id=884000, nso_instance="inst-b", nso_device_name="lost-b")
        with self.assertLogs("netbox_nso_plugin.link_runner", level="WARNING") as logs:
            tick()

        self.assertEqual(self.adapter.owned(884000), [], "the other instance's orphan was held back")
        self.assertEqual(NSOLinkRetirement.objects.filter(nso_instance="inst").count(), 10)
        self.assertTrue(any("held back" in line and "'inst'" in line for line in logs.output), logs.output)

    def test_a_malformed_inventory_entry_proves_no_orphan(self):
        """F9: an entry without an NSO instance or a link key fails closed at the boundary."""
        missing_key = self.adapter.add_device(netbox_device_id=777010, nso_instance="inst", nso_device_name="k")
        missing_instance = self.adapter.add_device(netbox_device_id=777011, nso_instance="inst", nso_device_name="i")
        self.adapter.drop_fields = {missing_key: {"link_key"}, missing_instance: {"nso_instance"}}
        with self.assertLogs("netbox_nso_plugin", level="WARNING") as logs:
            tick()
            tick()
        self.assertEqual(len(self.adapter.owned(777010)), 1)
        self.assertEqual(len(self.adapter.owned(777011)), 1)
        self.assertFalse(NSOLinkRetirement.objects.exists())
        self.assertTrue(any("no link key" in line for line in logs.output))
        self.assertTrue(any("no NSO instance" in line for line in logs.output))

    def test_an_open_provision_attempt_shields_its_device(self):
        """Interleaving 21 and rule D: only an open tombstone excludes N."""
        owner = make_device("orph", 3).pk
        tombstone = NSOProvisionTombstone.objects.create(
            netbox_device_id=owner, nso_instance="inst", nso_device_name="prov", canonical_request={}
        )
        key = {"kind": "provision", "provision_attempt_id": str(tombstone.provision_attempt_id)}
        self.adapter.add_device(netbox_device_id=owner, nso_instance="inst", nso_device_name="prov", key=key, seq=1)
        tick()
        self.assertEqual(len(self.adapter.owned(owner)), 1)
        NSOProvisionTombstone.objects.filter(pk=tombstone.pk).update(state="terminal", offboard_error="failed")
        tick()
        self.assertEqual(self.adapter.owned(owner), [])

    def test_an_orphan_retirement_meets_a_row_created_after_it(self):
        """Interleaving 7: a later row's bind, refused or successful, makes the orphan retirement stale."""
        for refused in (False, True):
            with self.subTest(refused=refused):
                device = make_device("orph", 10 + int(refused))
                key = {"kind": "management", "management_key": 555 + int(refused)}
                self.adapter.add_device(
                    netbox_device_id=device.pk, nso_instance="inst", nso_device_name=f"seed-{refused}", key=key, seq=1
                )
                link_runner._write_orphan_retirements(
                    link_runner.index_by_owner(self.adapter.inventory()), deadline=deadline()
                )
                [retirement] = NSOLinkRetirement.objects.filter(netbox_device_id=device.pk)
                row = manage(device, instance=self.instance, name=f"seed-{refused}")
                if refused:
                    self.adapter.add_device(netbox_device_id=999999, nso_instance="inst", nso_device_name="taken")
                    NSODeviceManagement.objects.filter(pk=row.pk).update(nso_device_name="taken")
                run_link(row.pk, deadline=deadline())
                run = link_runner.run_retirement(retirement.pk, deadline=deadline())
                self.assertEqual((run.complete, run.outcome), (True, "link_stale"))
                self.assertEqual(len(self.adapter.owned(device.pk)), 1, "the row's device survives")
