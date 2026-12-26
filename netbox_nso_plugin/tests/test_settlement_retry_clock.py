# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""#1502 Appendix S (S5) — the independent retry clock, and the fairness it needs.

Pins S5.6, S5.6b and S5.6d. The carrier and this tick share one consumer implementation
and nothing else: this tick runs plugin-to-adapter, so it survives the one failure the
callback channel cannot — an invalid adapter-to-NetBox token answers 401 on every
notification while the plugin's own reads stay healthy. A retry that rides the channel it
retries is not a retry, which is why no test here sends a second callback.

The sweep also depends on the link pass that runs before it (#1930), so two of its properties
are pinned here rather than in the link suites: a device relinked in this tick is settled on
its **new** adapter id in the **same** tick, and the link pass's per-run cap rotates rather
than starving whatever sits behind a permanently failing head.
"""

from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

from ._outbox_case import enqueue, mirror_update, own_vlan, without_commit_drain
from ._settlement_adapter import FakeAdapter, _Handler
from ._settlement_case import (
    _CarrierCase,
    _make_device,
    _make_mgmt,
    _own,
    _pending_attempt_evidence,
    _result,
    _route,
    _SettlementCase,
    _stale_clock,
)
from .test_settlement_e2e import ApplyingAdapter, ApplyingStore


class TestTheScheduledTickIsAnIndependentClock(_CarrierCase):
    """S5.6 — the tick settles a row the dead callback channel can no longer settle."""

    adapter_factory = ApplyingAdapter

    def test_the_scheduled_tick_settles_without_any_callback(self):
        device = _make_device("clock")
        mgmt = _make_mgmt(device, "clock", 10, adapter=self.adapter)
        sr = _route("10.40.0.0/16", "10.40.0.1", devices=[device])
        state = _own(sr, mgmt, generation=201)
        self.adapter.store.add_device(
            nso_instance="se-clock-inst", nso_device_name="nso-se-clock", netbox_device_id=device.pk, device_id=10
        )
        enqueue(device, "static_route")

        # One consumer failure through the real carrier (S5.5(b)).
        self.adapter.store.feed_error_devices.add(10)
        self._notify(device.pk)
        self._drain()
        state.refresh_from_db()
        assert state.status == "deploying", "the failure arm did not leave the row waiting"

        # The channel that would have retried it now answers 401 on every call: no further
        # notification of any kind reaches the plugin.
        self.adapter.store.feed_error_devices.discard(10)
        with patch(
            "netbox_nso_plugin.reconcile.enqueue_device_reconcile",
            side_effect=AssertionError("the pin fired a second callback — the very channel it removes"),
        ):
            self._tick()

        state.refresh_from_db()
        assert state.status == "in_sync", "the row is stranded behind a channel that is never coming back"

    def test_the_sweep_is_bounded_and_isolated(self):
        """A quiet device is never polled, and one device's adapter cannot abort the tick."""
        busy = _make_device("busy")
        quiet = _make_device("quiet")
        broken = _make_device("brokenfeed")
        busy_mgmt = _make_mgmt(busy, "busy", 11, adapter=self.adapter)
        quiet_mgmt = _make_mgmt(quiet, "quiet", 12, adapter=self.adapter)
        broken_mgmt = _make_mgmt(broken, "brokenfeed", 13, adapter=self.adapter)
        for mgmt, device, tag, adapter_id in (
            (busy_mgmt, busy, "busy", 11),
            (quiet_mgmt, quiet, "quiet", 12),
            (broken_mgmt, broken, "brokenfeed", 13),
        ):
            row = self.adapter.store.add_device(
                nso_instance=f"se-{tag}-inst",
                nso_device_name=f"nso-se-{tag}",
                netbox_device_id=device.pk,
                device_id=adapter_id,
            )
            # A status only the mirror pass can put on the management row.
            row["last_sync_status"] = "succeeded"

        busy_route = _route("10.41.0.0/16", "10.41.0.1", devices=[busy])
        busy_state = _own(busy_route, busy_mgmt, generation=202)
        enqueue(busy, "static_route")
        # The quiet device's only overlay is already terminal: nothing is owed.
        quiet_route = _route("10.42.0.0/16", "10.42.0.1", devices=[quiet])
        _own(quiet_route, quiet_mgmt, generation=203, status="in_sync")
        # The broken one is owed a settlement its adapter cannot serve.
        broken_route = _route("10.43.0.0/16", "10.43.0.1", devices=[broken])
        _own(broken_route, broken_mgmt, generation=204)
        self.adapter.store.feed_error_devices.add(13)

        self._tick()

        polled = {request[0] for request in self.adapter.store.feed_requests}
        assert 12 not in polled, "a device with nothing pending was polled anyway"
        assert {11, 13} <= polled
        busy_state.refresh_from_db()
        assert busy_state.status == "in_sync", "one device's adapter error aborted another's sweep"
        # The mirror pass ran for every row, including the one whose settlement failed.
        broken_mgmt.refresh_from_db()
        assert broken_mgmt.last_sync_status == "succeeded", (
            "the mirror never reached the device whose settlement failed, so the tick's first "
            "pass is hostage to its last"
        )

    def test_an_unexpected_settlement_error_does_not_abort_the_sweep(self):
        """A defect on one device is logged and counted; later devices still settle."""
        from netbox_nso_plugin import settlement

        devices = {}
        for tag, adapter_id in (("unexpected", 14), ("healthy", 15)):
            device = _make_device(tag)
            mgmt = _make_mgmt(device, tag, adapter_id, adapter=self.adapter)
            self.adapter.store.add_device(
                nso_instance=f"se-{tag}-inst",
                nso_device_name=f"nso-se-{tag}",
                netbox_device_id=device.pk,
                device_id=adapter_id,
            )
            devices[tag] = (device, mgmt)
        _own(
            _route("10.44.0.0/16", "10.44.0.1", devices=[devices["unexpected"][0]]),
            devices["unexpected"][1],
            generation=207,
        )
        healthy_state = _own(
            _route("10.46.0.0/16", "10.46.0.1", devices=[devices["healthy"][0]]), devices["healthy"][1], generation=205
        )
        enqueue(devices["healthy"][0], "static_route")
        real = settlement.settle_static_routes

        def settle(pk, **kwargs):
            if pk == devices["unexpected"][1].pk:
                raise RuntimeError("unexpected settlement defect")
            return real(pk, **kwargs)

        with (
            patch.object(settlement, "settle_static_routes", side_effect=settle),
            self.assertLogs("netbox_nso_plugin.settlement", "ERROR"),
        ):
            self._tick()

        healthy_state.refresh_from_db()
        assert healthy_state.status == "in_sync", "one device's unexpected error aborted the sweep"


class TestTheSameTickSettlesARepairedDevice(_SettlementCase):
    """S5.6b: a link that rebinds in this tick is settled on its NEW id, in this tick.

    Ordering the sweep after the link pass is not enough on its own: the link pass records the
    new id in the database, so the sweep must read the row again rather than use the tick's
    first snapshot of it.
    """

    adapter_factory = ApplyingAdapter

    def _settle_after_repair(self, tag, octet, stored_id, expected_id, *, seed):
        """Run one tick over a device whose adapter device *seed* has changed, and assert both halves."""
        device = _make_device(tag)
        mgmt = _make_mgmt(device, tag, stored_id)
        sr = _route(f"10.44.{octet}.0/24", f"10.44.{octet}.1", devices=[device])
        state = _own(sr, mgmt, generation=205)
        seed(device)
        # The settlement waits on the id the link will produce, so a sweep that polled the
        # stale one would find nothing at all.
        enqueue(device, "static_route")

        self._tick()

        mgmt.refresh_from_db()
        state.refresh_from_db()
        assert mgmt.adapter_device_id == expected_id, "the link did not run"
        assert self.adapter.store.feed_requests, "the sweep skipped the repaired device entirely"
        # Every request, not just the last: a stale id anywhere in the pass is the defect.
        assert {r[0] for r in self.adapter.store.feed_requests} == {expected_id}, (
            f"the feed was requested with a stale id: {self.adapter.store.feed_requests}"
        )
        assert state.status == "in_sync", "the repaired device waits another five minutes to settle"

    def test_the_same_tick_settles_a_repaired_device_moved(self):
        """The adapter holds our NetBox device under a different id: the link rebinds to it."""

        def seed(device):
            self.adapter.store.add_device(
                nso_instance="se-moved-inst",
                nso_device_name="nso-se-moved",
                netbox_device_id=device.pk,
                device_id=101,
            )

        self._settle_after_repair("moved", 1, 100, 101, seed=seed)

    def test_the_same_tick_settles_a_repaired_device_reused(self):
        """Our stored id belongs to another adapter device: the link creates the next id, 201."""

        def seed(_device):
            self.adapter.store.add_device(
                nso_instance="other-inst", nso_device_name="other-node", netbox_device_id=None, device_id=200
            )

        self._settle_after_repair("reused", 2, 200, 201, seed=seed)

    def test_the_same_tick_settles_a_repaired_device_reonboard(self):
        """`_MISSING` leaves the DEAD id on the caller's object, so a stale sweep would poll it."""

        def seed(_device):
            """Nothing in the adapter at all: the link creates id 1."""

        self._settle_after_repair("reonboard", 3, 300, 1, seed=seed)

    def test_a_drained_result_for_the_old_adapter_id_does_not_settle_attempts(self):
        from netbox_nso_plugin.settlement import ConsumeResult, sweep_static_route_settlements

        device = _make_device("remapped-after-drain")
        mgmt = _make_mgmt(device, "remapped-after-drain", 70, adapter=self.adapter)
        route = _route("198.18.70.0/24", "198.18.0.70", devices=[device])
        _own(route, mgmt, generation=270)
        mirror_update(mgmt, adapter_device_id=71)
        old_epoch = ConsumeResult(
            adapter_device_id=70, consumed=1, stalled=False, epoch_reset=False, cursor=1, drained=True
        )

        with (
            patch("netbox_nso_plugin.settlement.settle_static_routes", return_value=old_epoch),
            patch("netbox_nso_plugin.apply_settlement.settle_device_apply_attempts") as settle_attempts,
        ):
            self.assertEqual(sweep_static_route_settlements(), (1, 0))

        settle_attempts.assert_not_called()


class TestTheLinkCapRotates(_SettlementCase):
    """S5.6d: a bounded loop over a fleet needs a durable least-recently-attempted order.

    The link claim stamps ``adapter_link_attempted_at``, and the link pass runs the owed rows
    least recently attempted first, at most ``MAX_LINK_RUNS_PER_RUN`` per tick.
    """

    adapter_factory = ApplyingAdapter

    def _broken_row(self, index):
        """A served management row whose adapter device does not exist."""
        device = _make_device(f"starve{index}")
        return device, _make_mgmt(device, f"starve{index}", 900 + index)

    def test_incomplete_attempts_have_controlled_unknown_evidence(self):
        from netbox_nso_plugin.adapter_client import get_deployment_evidence
        from netbox_nso_plugin.models import NSOApplyAttempt

        _device, management = self._broken_row(0)
        for response in (None, {}, {"generations": []}):
            with self.subTest(response=response):
                attempt_id = uuid4()
                attempt = NSOApplyAttempt.objects.create(
                    id=attempt_id,
                    adapter_apply_attempt_id=attempt_id,
                    management=management,
                    adapter_device_id=management.adapter_device_id,
                    selected={"static_route": 1},
                    response=response,
                )

                evidence = get_deployment_evidence(management.adapter_device_id, [attempt.pk])

                self.assertEqual(evidence["attempts"], [])
                self.assertEqual(evidence["unknown_apply_attempt_ids"], [str(attempt.pk)])

    def _refuse_links_of(self, device_ids):
        """Make the adapter refuse the link of each NetBox device in *device_ids*."""
        real_do_put = _Handler.do_PUT

        def do_put(handler):
            if handler.path.endswith("/link") and int(handler.path.split("/")[4]) in device_ids:
                handler._drain()
                detail = {"reason": "identity_claimed"}
                handler._send(409, {"error": {"code": "conflict", "message": "claimed", "detail": detail}})
                return
            real_do_put(handler)

        return patch.object(_Handler, "do_PUT", do_put)

    def test_a_failing_head_cannot_starve_a_linkable_tail_row(self):
        from datetime import timedelta

        from django.utils import timezone

        from netbox_nso_plugin.link_runner import MAX_LINK_RUNS_PER_RUN
        from netbox_nso_plugin.models import NSODeviceManagement

        rows = [self._broken_row(i) for i in range(MAX_LINK_RUNS_PER_RUN + 1)]
        tail_device, tail_mgmt = rows[-1]
        sr = _route("10.45.0.0/16", "10.45.0.1", devices=[tail_device])
        state = _own(sr, tail_mgmt, generation=206)
        # The tail's link creates adapter id 1 (nothing else is registered), and its
        # settlement is already waiting there.
        enqueue(tail_device, "static_route")
        doomed = [mgmt.pk for _device, mgmt in rows[:-1]]

        with self._refuse_links_of({device.pk for device, _mgmt in rows[:-1]}):
            self._tick()
            tail_mgmt.refresh_from_db()
            assert tail_mgmt.adapter_link_attempted_at is None, "the setup did not put the tail behind the cap"
            state.refresh_from_db()
            assert state.status in {"accepted", "deploying"}, "an unlinked row received a certificate"
            # The refusal backoff has passed: the order alone must now put the tail first.
            NSODeviceManagement.objects.filter(pk__in=doomed).update(link_retry_at=timezone.now() - timedelta(hours=1))

            self._tick()

        tail_mgmt.refresh_from_db()
        state.refresh_from_db()
        assert tail_mgmt.adapter_link_attempted_at is not None, "a permanently failing head held the cap forever"
        assert tail_mgmt.adapter_device_id == 1
        assert state.status == "in_sync", "the starved row's settlement never used a live id"

    def test_a_link_record_failure_rotates_without_committing_content_changes(self):
        from django.db import connection
        from psycopg import sql

        from netbox_nso_plugin import link_runner
        from netbox_nso_plugin.models import NSOIntentRevision

        head_device, head = self._broken_row(0)
        _tail_device, tail = self._broken_row(1)
        original_adapter_id = head.adapter_device_id
        revisions = NSOIntentRevision.objects.filter(device=head_device).order_by("scope")
        original_revisions = list(revisions.values_list("scope", "revision"))
        table = sql.Identifier(head._meta.db_table)
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL(
                    "CREATE FUNCTION pg_temp.reject_link_record() RETURNS trigger LANGUAGE plpgsql AS $$ "
                    "BEGIN IF NEW.id = {} THEN "
                    "RAISE check_violation USING MESSAGE = 'Link record rejected by the test'; "
                    "END IF; RETURN NEW; END $$"
                ).format(sql.Literal(head.pk))
            )
            cursor.execute(
                sql.SQL(
                    "CREATE TRIGGER reject_link_record BEFORE UPDATE OF adapter_device_id ON {} "
                    "FOR EACH ROW EXECUTE FUNCTION pg_temp.reject_link_record()"
                ).format(table)
            )
        try:
            with (
                patch.object(link_runner, "MAX_LINK_RUNS_PER_RUN", 1),
                self.assertLogs("netbox_nso_plugin.link_runner", "ERROR"),
            ):
                self._tick()
                tail.refresh_from_db()
                self.assertIsNone(tail.adapter_link_attempted_at)
                self._tick()

            head.refresh_from_db()
            tail.refresh_from_db()
            self.assertIsNotNone(head.adapter_link_attempted_at)
            self.assertEqual(head.adapter_device_id, original_adapter_id)
            self.assertTrue(head.link_owed)
            self.assertEqual(list(revisions.values_list("scope", "revision")), original_revisions)
            self.assertIsNotNone(tail.adapter_link_attempted_at)
            # The head's unrecorded link took adapter id 1 in the adapter.
            self.assertEqual(tail.adapter_device_id, 2)
            self.assertTrue(tail.link_ready)
        finally:
            with connection.cursor() as cursor:
                cursor.execute(sql.SQL("DROP TRIGGER reject_link_record ON {}").format(table))
                cursor.execute("DROP FUNCTION pg_temp.reject_link_record()")

    def test_link_convergence_is_ceil_b_over_c_ticks(self):
        """The weaker case, which the fairness fix is NOT needed for — and so cannot prove."""
        from netbox_nso_plugin.link_runner import MAX_LINK_RUNS_PER_RUN

        count = 2 * MAX_LINK_RUNS_PER_RUN + 1
        rows = [self._broken_row(i) for i in range(count)]
        _tail_device, tail_mgmt = rows[-1]

        self._tick()
        tail_mgmt.refresh_from_db()
        assert tail_mgmt.adapter_link_attempted_at is None, "the cap did not bound the first tick"

        self._tick()
        tail_mgmt.refresh_from_db()
        assert tail_mgmt.adapter_link_attempted_at is None, "the cap did not bound the second tick"

        self._tick()
        tail_mgmt.refresh_from_db()
        assert tail_mgmt.adapter_link_attempted_at is not None, "convergence is slower than ceil(B / C) ticks"
        assert tail_mgmt.link_ready


class TestTheClockDoesNotJudgeAnOrphanAttempt(_CarrierCase):
    """An exact feed result cannot replace missing Apply-attempt evidence.

    The tick retains an unresolvable carrier and its cursor. It cannot turn unrelated
    results into a verdict for a UUID that has no local attempt row.
    """

    def test_the_tick_leaves_an_orphan_attempt_non_actionable(self):

        device = _make_device("noresolve")
        mgmt = _make_mgmt(device, "noresolve", 15, adapter=self.adapter)
        self.adapter.store.add_device(
            nso_instance="se-noresolve-inst",
            nso_device_name="nso-se-noresolve",
            netbox_device_id=device.pk,
            device_id=15,
        )
        sr = _route("10.46.0.0/16", "10.46.0.1", devices=[device])
        state = _own(sr, mgmt, generation=207, expected=False, orphan=True)
        _stale_clock(state)
        self.adapter.store.terminal_job(15, results=[_result(sr.pk, 207)])
        self.adapter.store.intent_status = 503  # this result can never be correlated

        # No callback of any kind: the tick is the only clock running.
        with patch(
            "netbox_nso_plugin.reconcile.enqueue_device_reconcile",
            side_effect=AssertionError("the pin fired a callback — the very channel this removes"),
        ):
            for _ in range(5):
                self._tick()
                state.refresh_from_db()
                assert state.status == "deploying", "uncorrelated evidence changed the owner"
                assert self._cursor(mgmt).settle_cursor_seq == 0
                assert self._cursor(mgmt).settle_evidence_error == {}

        state.refresh_from_db()
        assert self._cursor(mgmt).settle_cursor_seq == 0, "invalid evidence advanced the cursor"
        assert state.status == "deploying", "an exact Apply-attempt identity was invented from unrelated evidence"

    def test_the_tick_does_not_escalate_while_an_apply_is_in_flight(self):
        """The clock the carrier had, which the tick must not be missing.

        Apply confirmation promotes an admitted row to ``deploying`` without re-stamping its generation
        clock, so a route staged long before its Apply looks stuck the instant that Apply
        starts. Failing it there is unrecoverable: the apply's own ``in_sync`` cannot lift a
        row back out of ``apply_failed``.
        """
        device = _make_device("inflighttick")
        mgmt = _make_mgmt(device, "inflighttick", 17, adapter=self.adapter)
        self.adapter.store.add_device(
            nso_instance="se-inflighttick-inst",
            nso_device_name="nso-se-inflighttick",
            netbox_device_id=device.pk,
            device_id=17,
        )
        sr = _route("10.48.0.0/16", "10.48.0.1", devices=[device])
        state = _own(sr, mgmt, generation=209)
        _stale_clock(state)
        self.adapter.store.queued_job(17)  # the Apply that just re-marked this row

        self._tick()

        state.refresh_from_db()
        assert state.status == "deploying", "the clock failed a row the running apply is about to settle"


class TestTheSweepStandsDownOnAGlobalOutage(_SettlementCase):
    """Codex S5 P2 — per-device isolation is the wrong tool for a hung adapter.

    The tick's shared snapshot already proves whether the adapter answers at all. When it
    does not, polling every candidate in turn buys nothing and each one waits out the full
    read timeout, so a fleet can hold a five-minute job for the best part of an hour.
    """

    def test_a_failed_snapshot_skips_the_per_device_polling(self):
        device = _make_device("hung")
        mgmt = _make_mgmt(device, "hung", 16, adapter=self.adapter)
        sr = _route("10.47.0.0/16", "10.47.0.1", devices=[device])
        _own(sr, mgmt, generation=208)
        self.adapter.store.terminal_job(16, results=[_result(sr.pk, 208)])
        self.adapter.store.devices_status = 503  # the shared snapshot proves a global outage

        self._tick()

        assert self.adapter.store.feed_requests == [], (
            "the sweep polled every candidate after the adapter had already been proven hung: "
            f"{self.adapter.store.feed_requests}"
        )

    def test_a_snapshot_cut_at_its_time_limit_still_polls(self):
        from netbox_nso_plugin import jobs

        device = _make_device("slowinv")
        mgmt = _make_mgmt(device, "slowinv", 22, adapter=self.adapter)
        sr = _route("10.49.0.0/16", "10.49.0.1", devices=[device])
        _own(sr, mgmt, generation=210)
        self.adapter.store.terminal_job(22, results=[_result(sr.pk, 210)])
        self.adapter.store.devices_stall = 8  # longer than the snapshot's share of the run

        with (
            patch.object(jobs, "SYSTEM_JOB_BUDGET_SECONDS", 6),
            self.assertLogs("netbox_nso_plugin.jobs", level="WARNING") as logs,
        ):
            self._tick()

        assert self.adapter.store.devices_arrivals == 1, "the inventory read never reached the adapter"
        assert any("adapter snapshot reached its time limit" in line for line in logs.output), logs.output
        assert {request[0] for request in self.adapter.store.feed_requests} == {22}, (
            "a slow inventory read stopped the settlement sweep although the adapter answers"
        )

    def test_a_snapshot_with_no_budget_left_still_polls(self):
        from netbox_nso_plugin import jobs

        device = _make_device("nobudget")
        mgmt = _make_mgmt(device, "nobudget", 23, adapter=self.adapter)
        sr = _route("10.50.0.0/16", "10.50.0.1", devices=[device])
        _own(sr, mgmt, generation=211)
        self.adapter.store.terminal_job(23, results=[_result(sr.pk, 211)])

        # The run's budget is gone before the inventory read starts, so the tick proves no outage.
        with patch.object(jobs, "SYSTEM_JOB_BUDGET_SECONDS", 0):
            self._tick()

        assert ("GET", "/api/v1/devices") not in self.adapter.store.requests
        assert {request[0] for request in self.adapter.store.feed_requests} == {23}, (
            "a run with no snapshot budget left stopped the settlement sweep"
        )


class TestADrainErrorCannotStopTheSweep(_SettlementCase):
    """The sweep is the retry clock, so no earlier pass of the tick may abort it.

    ``drain_candidates``/``compaction_candidates`` are evaluated outside the drain's own
    per-key guard, so a repeating error there used to propagate out of the tick and silently
    stop the settlement clock on every five-minute run, with no summary line to show it.
    """

    adapter_factory = ApplyingAdapter

    def test_a_failed_drain_still_sweeps_and_still_summarises(self):
        device = _make_device("drainerr")
        mgmt = _make_mgmt(device, "drainerr", 21, adapter=self.adapter)
        sr = _route("10.48.0.0/16", "10.48.0.1", devices=[device])
        state = _own(sr, mgmt, generation=209)
        self.adapter.store.add_device(
            nso_instance="se-drainerr-inst",
            nso_device_name="nso-se-drainerr",
            netbox_device_id=device.pk,
            device_id=21,
        )
        from netbox_nso_plugin import drain

        enqueue(device, "static_route")
        drain.drain_intent_outbox()

        with (
            patch("netbox_nso_plugin.drain.drain_intent_outbox", side_effect=RuntimeError("candidates exploded")),
            self.assertLogs("netbox_nso_plugin.jobs", level="INFO") as logs,
        ):
            self._tick()

        state.refresh_from_db()
        assert state.status == "in_sync", "a drain error stopped the settlement clock"
        messages = [record.getMessage() for record in logs.records]
        assert any("outbox drained" in message for message in messages), "the tick lost its summary line"
        assert any(
            record.levelname == "ERROR"
            and record.exc_info is not None
            and str(record.exc_info[1]) == "candidates exploded"
            for record in logs.records
        ), "the drain error was never reported"

    def test_a_failed_compaction_still_summarises_the_outage_tick(self):
        with (
            patch("netbox_nso_plugin.sync_cache._snapshot", return_value=([], None, {})),
            patch("netbox_nso_plugin.drain.compact_intent_outbox", side_effect=RuntimeError("compaction exploded")),
            self.assertLogs("netbox_nso_plugin.jobs", level="INFO") as logs,
        ):
            self._tick()

        messages = [record.getMessage() for record in logs.records]
        assert any("outbox drained" in message for message in messages), "the tick lost its summary line"
        assert any(
            record.levelname == "ERROR"
            and record.exc_info is not None
            and str(record.exc_info[1]) == "compaction exploded"
            for record in logs.records
        ), "the compaction error was never reported"


class _VlanClockStore(ApplyingStore):
    settle_vlan = True

    def put_vlan_intent(self, device_id, vlans, push_seq):
        from netbox_nso_plugin.refusal_protocol import row_ref

        generation_id = len(self.jobs) + 1
        outcomes = []
        for vlan in vlans:
            ref = row_ref("vlan", "vlan.vlan", (("vlan", (vlan["vlan_id"],)),))
            carrier = {
                "stream": "vlan",
                "row": {"subject": ref.subject, "key": ref.key},
                "source_push_seq": push_seq,
                "frozen_revision": generation_id,
                "accepted_at": None,
                "generation_id": generation_id,
                "settlement_cohort": generation_id,
            }
            logical = {key: value for key, value in carrier.items() if key != "accepted_at"}
            logical.update(acceptance_identity=None, carrier=carrier, disposition="in_sync", refusals=[])
            outcomes.append(logical)
        if self.settle_vlan:
            job = self.terminal_job(
                device_id,
                extra={
                    "row_outcomes": outcomes,
                    "refusals": [],
                    "commit_acknowledged": True,
                    "settlement_owners": [{**row["carrier"], "disposition": "in_sync"} for row in outcomes],
                    "vlan_count_by_outcome": {
                        "in_sync": len(outcomes),
                        "apply_failed": 0,
                        "not_applied": 0,
                        "unavailable": 0,
                    },
                },
            )
        else:
            job = self.queued_job(device_id)
        self.add_generation(
            device_id,
            generation_id=generation_id,
            seq=generation_id,
            status="settled" if self.settle_vlan else "running",
            job_id=job["id"],
            carrier_job_id=job["id"] if self.settle_vlan else None,
            carrier_job_status=job["status"] if self.settle_vlan else None,
            mode="networked",
            settlement_cohort=generation_id,
            digest="a" * 64,
            stream_revisions={"vlan": generation_id},
            source_push_seq={"vlan": push_seq},
        )
        return {"count": len(vlans)}

    def deployment_evidence(self, device_id, apply_attempt_ids):
        evidence = super().deployment_evidence(device_id, apply_attempt_ids)
        if evidence["head"] is not None:
            evidence["head"]["sections"] = ["vlan"]
        return evidence


class _VlanClockAdapter(FakeAdapter):
    def __init__(self):
        super().__init__(_VlanClockStore())


class TestTheTickSweepsEveryDeployingScope(_SettlementCase):
    """The sweep is the fleet's only plugin-to-adapter clock, so it must reach every scope.

    Its candidate query asked for static-route overlays alone, so a device whose only
    in-flight row was a VLAN, an SVI or an MTU had no tick at all: the adapter could finish
    that Apply and, with the callback channel dead, the row stayed ``deploying`` forever.
    """

    adapter_factory = _VlanClockAdapter

    def setUp(self):
        super().setUp()
        from urllib.parse import urlparse

        from ._settlement_adapter import _Handler

        previous = _Handler.do_PUT

        def put(handler):
            if urlparse(handler.path).path.endswith("/vlan-intent"):
                body = handler._body()
                device_id = handler._device_id_from_path(urlparse(handler.path))
                answer = handler._store.put_vlan_intent(device_id, body["vlans"], int(handler.headers["X-Push-Seq"]))
                handler._send(200, answer)
                return
            previous(handler)

        transport = patch.object(_Handler, "do_PUT", put)
        transport.start()
        self.addCleanup(transport.stop)

    def _deploying_vlan(self, tag, adapter_device_id, vid, generation_id, push_seq):
        """Capture a real rendered VLAN before its HTTP publication can execute."""
        from netbox_nso_plugin import drain
        from netbox_nso_plugin.models import NSOApplyAttempt

        device = _make_device(tag)
        mgmt = _make_mgmt(device, tag, adapter_device_id, adapter=self.adapter)
        prior = NSOApplyAttempt.objects.create(management=mgmt, trigger_kind="push")
        with without_commit_drain():
            state = mirror_update(own_vlan(mgmt, vid, tag), status="deploying", apply_attempt_id=prior.pk)
        drain.drain_key(device.pk, "vlan", force=True)
        return mgmt, state

    def test_the_tick_settles_a_deploying_vlan_with_no_static_route_overlay(self):
        from netbox_nso_plugin.models import NSOStaticRouteState

        mgmt, state = self._deploying_vlan("vlanonly", 60, 601, 310, 501)
        assert not NSOStaticRouteState.objects.filter(management=mgmt).exists(), "the pin grew a static-route candidate"

        # No callback of any kind: the tick is the only clock running.
        with patch(
            "netbox_nso_plugin.reconcile.enqueue_device_reconcile",
            side_effect=AssertionError("the pin fired a callback: the very channel this removes"),
        ):
            self._tick()

        state.refresh_from_db()
        assert state.status == "in_sync", "a device whose only in-flight row is a VLAN is never swept"

    def test_a_still_running_apply_keeps_its_vlan_deploying(self):
        """Control: the widened candidate set judges from evidence, not from being polled."""
        self.adapter.store.settle_vlan = False
        _mgmt, state = self._deploying_vlan("vlanrunning", 61, 611, 311, 502)

        self._tick()

        state.refresh_from_db()
        assert state.status == "deploying", "the sweep settled a VLAN whose Apply is still running"


class TestTheEvidenceEndpointClosesItsWorkerConnection(_SettlementCase):
    """The double's ORM-backed evidence endpoint runs on a keep-alive HTTP worker thread.

    That thread opens its own Django connection and holds it while it waits for the next
    request, so every completed request retains a PostgreSQL slot. Closing connections from
    the test thread cannot close another thread's connection.
    """

    def _worker_backend_pids(self):
        """Collect the backend pid of every connection opened outside the test thread."""
        import threading

        from django.db.backends.signals import connection_created

        pids = []
        test_thread = threading.get_ident()

        def record(sender, connection, **kwargs):
            if threading.get_ident() != test_thread:
                pids.append(connection.connection.info.backend_pid)

        connection_created.connect(record)
        self.addCleanup(connection_created.disconnect, record)
        return pids

    def _wait_until_disconnected(self, pid, timeout=5.0):
        """Poll ``pg_stat_activity`` from the test connection until *pid* has gone."""
        import time

        from django.db import connection

        deadline = time.monotonic() + timeout
        while True:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 FROM pg_stat_activity WHERE pid = %s", [pid])
                if cursor.fetchone() is None:
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _attempt(self, tag, adapter_device_id):
        from netbox_nso_plugin.models import NSOApplyAttempt

        device = _make_device(tag)
        mgmt = _make_mgmt(device, tag, adapter_device_id, adapter=self.adapter)
        selected = {"static_route": 1}
        attempt_id = uuid4()
        return NSOApplyAttempt.objects.create(
            id=attempt_id,
            adapter_apply_attempt_id=attempt_id,
            management=mgmt,
            adapter_device_id=adapter_device_id,
            scope_revisions=selected,
            selected=selected,
            http_status=202,
            response={
                "device_id": adapter_device_id,
                "outcome": "promoted",
                "selected": selected,
                "skipped": {},
                "generations": [{"generation_id": 1}],
            },
        )

    def test_an_answered_evidence_request_leaves_no_worker_backend_connected(self):
        from netbox_nso_plugin.adapter_client import get_deployment_evidence

        attempt = self._attempt("evidenceslot", 80)
        pids = self._worker_backend_pids()

        # Two requests over the client's ONE kept-alive connection, so one worker serves both.
        get_deployment_evidence(80, [attempt.pk])
        after_first = list(pids)
        get_deployment_evidence(80, [attempt.pk])

        assert len(after_first) == 1, f"the endpoint ran no real ORM query on the worker: {after_first}"
        assert self._wait_until_disconnected(after_first[0]), (
            "the worker held its PostgreSQL backend after answering, so every completed "
            "request retains a connection slot for the life of the thread"
        )
        assert len(pids) == 2 and pids[0] != pids[1], f"the second request reused the retained backend: {pids}"

    def test_a_failing_evidence_query_still_closes_the_worker_connection(self):
        """The cleanup is a ``finally``: a query error must not retain the slot either."""
        import threading

        from django.db import connection
        from psycopg import sql

        from netbox_nso_plugin.models import NSOApplyAttempt

        attempt = self._attempt("evidenceerr", 81)
        pids = self._worker_backend_pids()
        answered = threading.Event()
        release = threading.Event()
        failures = []

        def worker():
            try:
                _pending_attempt_evidence(81, [attempt.pk])
            except Exception as exc:  # noqa: BLE001 (the query error is what this pins)
                failures.append(exc)
            answered.set()
            # An HTTP worker outlives one request, so thread exit must not be the cleanup.
            release.wait(30)

        table = sql.Identifier(NSOApplyAttempt._meta.db_table)
        hidden = sql.Identifier(f"{NSOApplyAttempt._meta.db_table}_hidden")
        thread = threading.Thread(target=worker)
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("ALTER TABLE {} RENAME TO {}").format(table, hidden))
        try:
            try:
                # Started inside the restore guard: no flush can undo a renamed table.
                thread.start()
                assert answered.wait(30), "the evidence query never returned"
            finally:
                with connection.cursor() as cursor:
                    cursor.execute(sql.SQL("ALTER TABLE {} RENAME TO {}").format(hidden, table))
            assert failures, "renaming the table away did not make the real query fail"
            assert len(pids) == 1, f"the worker opened no connection of its own: {pids}"
            assert self._wait_until_disconnected(pids[0]), (
                "a failing evidence query retained the worker's PostgreSQL backend"
            )
        finally:
            release.set()
            if thread.ident is not None:
                thread.join(timeout=30)
