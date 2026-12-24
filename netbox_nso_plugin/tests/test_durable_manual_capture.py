# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba
"""Manual admission restores durable bookkeeping across request contexts."""

import contextvars
import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import UUID, uuid4

import requests
from dcim.models import Interface
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.db.models.signals import post_save, pre_save
from django.test import TransactionTestCase
from django.utils import timezone

from netbox_nso_plugin import delivery
from netbox_nso_plugin.intent_state import canonical_fragment
from netbox_nso_plugin.models import (
    NSOApplyAttempt,
    NSOApplyOverlaySnapshot,
    NSODeviceManagement,
    NSOFamilyReadState,
    NSOIntentRevision,
    NSOInterfaceMtuState,
    NSOInterfaceState,
    NSOOverlaySettlementFence,
)
from netbox_nso_plugin.refusal_registry import OVERLAYS

from ._adapter_http import make_evidence_envelope, make_response
from ._link_case import mark_link_served
from ._manual_capture_case import post_apply
from ._outbox_case import (
    ReceiptAdapter,
    content_update,
    in_thread,
    make_managed,
    mirror_update,
    own_vlan,
    without_commit_drain,
)
from ._ownership_case import acquire_overlay
from .mixins import IntentPushResetMixin, _CascadeFlushMixin


class ManualAdmissionAdapter(ReceiptAdapter):
    """Keep real preparation calls and control only the remote admission answer."""

    def __init__(self, answer, *, before_apply=None):
        super().__init__()
        self.answer = answer
        self.before_apply = before_apply
        self.apply_requests = []
        self.rejected = False

    def _handle(self, method, url, **kwargs):
        if method == "POST" and url.endswith("/actions/apply-preflight"):
            from ._adapter_http import make_apply_preflight

            return make_response(200, make_apply_preflight(kwargs["json"]["selected"]))
        if method == "GET" and url.endswith(("/jobs", "/generations")):
            response = make_response(200, [])
            response.headers["X-Store-Incarnation"] = "00000000-0000-4000-8000-000000000010"
            return response
        if method == "POST" and url.endswith("/actions/apply"):
            body = copy.deepcopy(kwargs["json"])
            self.apply_requests.append(body)
            if self.before_apply is not None:
                self.before_apply(body)
            answer = self.answer(body)
            if isinstance(answer, requests.RequestException):
                raise answer
            status, response = answer
            self.rejected = status == 409
            return make_response(status, response)
        if method == "POST" and url.endswith("/deployment-evidence"):
            body = self.apply_requests[0]
            attempt_id = body["apply_attempt_id"]
            device_id = int(url.split("/devices/")[1].split("/")[0])
            attempts = []
            if self.rejected:
                attempts.append(
                    make_evidence_envelope(
                        {
                            "apply_attempt_id": attempt_id,
                            "admission_state": "rejected",
                            "http_status": 409,
                            "response": self.rejection(),
                            "selected": body["selected"],
                            "generation_ids": [],
                        },
                        identity={"device_id": device_id, "apply_attempt_id": attempt_id},
                        generations=[],
                    )
                )
            return make_response(
                200,
                {
                    "device_id": device_id,
                    "head": None,
                    "blocked": False,
                    "write_work_pending": False,
                    "held_jobs": [],
                    "pending_generations": 0,
                    "attempts": attempts,
                    "unknown_apply_attempt_ids": [] if self.rejected else [attempt_id],
                },
            )
        return super()._handle(method, url, **kwargs)

    @staticmethod
    def rejection():
        return {
            "error": {
                "code": "apply_unexecutable",
                "message": "Selected interface intent cannot execute.",
                "detail": {"streams": {"interface": "no_executable_interface"}},
            }
        }


class TestDurableManualCapture(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        user = get_user_model().objects.create_superuser(
            username="durablemanualadmin", password=None, email="manual@test.example"
        )
        self.client.force_login(user)
        self.device, self.management = make_managed("durablemanual", 1767)
        with without_commit_drain(), transaction.atomic():
            self.management.manage_description = True
            self.management.save(update_fields=["manage_description"])
            mark_link_served(self.management)
            interface = Interface.objects.create(
                device=self.device, name="Port-channel17", type="lag", mtu=9000, description="Desired description"
            )
            self.attribute = acquire_overlay(
                NSOInterfaceState,
                interface=interface,
                attribute="description",
                status="accepted",
                nso_value="Prior description",
            )
            self.mtu = acquire_overlay(
                NSOInterfaceMtuState, management=self.management, interface=interface, l2_mtu=9000, status="accepted"
            )
            self.vlan = own_vlan(self.management, 1767, "durablemanual")
        self.prior_attempt = NSOApplyAttempt.objects.create(
            id=uuid4(),
            management=self.management,
            adapter_device_id=self.management.adapter_device_id,
            selected={},
            scope_revisions={},
            http_status=409,
            response=ManualAdmissionAdapter.rejection(),
        )
        self.rows = (("interface", self.attribute), ("interface_mtu", self.mtu), ("vlan", self.vlan))
        self.prior = {}
        for index, (scope, row) in enumerate(self.rows):
            error = (
                {"code": "apply_failed", "message": "Prior description Apply failed.", "detail": {"attempt": 1}}
                if row is self.attribute
                else f"Prior {scope} Apply failed."
            )
            row = content_update(row, accepted_at=timezone.now() - timedelta(days=4))
            row = mirror_update(
                row,
                status="apply_failed",
                last_apply_at=timezone.now() - timedelta(days=2, minutes=index),
                last_apply_error=error,
                apply_attempt_id=self.prior_attempt.pk,
            )
            self.prior[(row._meta.label_lower, row.pk)] = {
                "status": row.status,
                "last_apply_at": row.last_apply_at,
                "last_apply_error": copy.deepcopy(row.last_apply_error),
                "apply_attempt_id": row.apply_attempt_id,
                "accepted_at": row.accepted_at,
                "content_digest": delivery.canonical_fingerprint(canonical_fragment(row)),
            }
        self.read_watermarks = {}
        families = {family for _, row in self.rows for family in OVERLAYS[row._meta.label_lower].read_families}
        for index, family in enumerate(sorted(families), start=1):
            NSOFamilyReadState.objects.create(
                management=self.management,
                family=family,
                applied_attempt_id=index,
                applied_incarnation="00000000-0000-4000-8000-000000000010",
                applied_source_epoch=3,
                applied_payload_revision=index + 10,
                applied_publication_sequence=index + 20,
                observed_attempt_id=index + 100,
                observed_incarnation="newer-observed-store",
                observed_source_epoch=4,
                observed_payload_revision=index + 110,
            )
            self.read_watermarks[family] = {
                "incarnation": "00000000-0000-4000-8000-000000000010",
                "source_epoch": 3,
                "payload_revision": index + 10,
                "digest": None,
            }

    def _apply(self, adapter):
        config, session = adapter.patches()
        with config, session:
            return post_apply(self.client, self.management, HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def _assert_prior_bookkeeping(self, row):
        row.refresh_from_db()
        prior = self.prior[(row._meta.label_lower, row.pk)]
        for name in ("status", "last_apply_at", "last_apply_error", "apply_attempt_id", "accepted_at"):
            self.assertEqual(getattr(row, name), prior[name], f"{row._meta.label_lower}.{name}")
        self.assertIs(type(row.last_apply_error), type(prior["last_apply_error"]))

    def test_manual_prepare_persists_all_prior_bookkeeping_before_promotion(self):
        observed = []
        promotion_observed = []

        def inspect_before_promotion(sender, instance, **kwargs):
            if (
                promotion_observed
                or instance.status != "deploying"
                or (instance._meta.label_lower, instance.pk) not in self.prior
            ):
                return

            def read():
                try:
                    snapshots = list(NSOApplyOverlaySnapshot.objects.filter(attempt_id=instance.apply_attempt_id))
                    rows = {(row._meta.label_lower, row.pk): type(row).objects.get(pk=row.pk) for _, row in self.rows}
                    return snapshots, rows
                finally:
                    connection.close()

            with ThreadPoolExecutor(max_workers=1) as executor:
                promotion_observed.append(executor.submit(read).result(timeout=30))

        for _, row in self.rows:
            pre_save.connect(inspect_before_promotion, sender=type(row), weak=False)
            self.addCleanup(pre_save.disconnect, inspect_before_promotion, sender=type(row))

        def inspect_committed(body):
            def read():
                try:
                    attempt = NSOApplyAttempt.objects.get(pk=body["apply_attempt_id"])
                    snapshots = list(NSOApplyOverlaySnapshot.objects.filter(attempt=attempt))
                    fences = list(NSOOverlaySettlementFence.objects.filter(management_id=self.management.pk))
                    revisions = dict(
                        NSOIntentRevision.objects.filter(device_id=self.device.pk).values_list("scope", "revision")
                    )
                    rows = {(row._meta.label_lower, row.pk): type(row).objects.get(pk=row.pk) for _, row in self.rows}
                    return attempt, snapshots, fences, revisions, rows
                finally:
                    connection.close()

            with ThreadPoolExecutor(max_workers=1) as executor:
                observed.append(executor.submit(read).result(timeout=30))

        def no_op(body):
            return 200, {
                "device_id": self.management.adapter_device_id,
                "outcome": "no_op",
                "job_id": None,
                "selected": body["selected"],
                "skipped": dict.fromkeys(body["selected"], "already_applied"),
                "skipped_detail": None,
                "generations": [],
            }

        adapter = ManualAdmissionAdapter(no_op, before_apply=inspect_committed)
        response = self._apply(adapter)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(promotion_observed), 1)
        committed_snapshots, prior_rows = promotion_observed[0]
        self.assertEqual({(item.model_label, item.overlay_pk) for item in committed_snapshots}, set(self.prior))
        for key, row in prior_rows.items():
            for name in ("status", "last_apply_at", "last_apply_error", "apply_attempt_id"):
                self.assertEqual(getattr(row, name), self.prior[key][name])
        self.assertEqual(len(observed), 1)
        attempt, snapshots, fences, revisions, rows = observed[0]
        snapshot_by_owner = {(item.model_label, item.overlay_pk): item for item in snapshots}
        self.assertEqual(set(snapshot_by_owner), set(self.prior))
        fence_by_owner = {(item.model_label, item.overlay_pk): item for item in fences}
        self.assertEqual(attempt.selected, adapter.apply_requests[0]["selected"])
        for scope, row in self.rows:
            key = (row._meta.label_lower, row.pk)
            prior = self.prior[key]
            snapshot = snapshot_by_owner[key]
            current = rows[key]
            fence = fence_by_owner.get(key)
            self.assertEqual(snapshot.prior_status, prior["status"])
            self.assertEqual(snapshot.prior_last_apply_at, prior["last_apply_at"])
            self.assertEqual(snapshot.prior_last_apply_error, prior["last_apply_error"])
            self.assertIs(type(snapshot.prior_last_apply_error), type(prior["last_apply_error"]))
            self.assertEqual(snapshot.prior_apply_attempt_id, self.prior_attempt.pk)
            self.assertEqual(snapshot.accepted_at, prior["accepted_at"])
            self.assertEqual(snapshot.content_digest, prior["content_digest"])
            self.assertEqual(snapshot.scope_revisions[scope], revisions[scope])
            self.assertEqual(snapshot.scope_revisions[scope], attempt.scope_revisions[scope])
            fence_revision = (
                fence.bookkeeping_revision if fence is not None and fence.mapping_epoch == snapshot.mapping_epoch else 0
            )
            self.assertEqual(snapshot.expected_fence_revision, fence_revision)
            self.assertEqual(
                snapshot.observation_watermark,
                {family: self.read_watermarks[family] for family in OVERLAYS[row._meta.label_lower].read_families},
            )
            self.assertEqual(snapshot.expected_status, "deploying")
            self.assertEqual(current.status, snapshot.expected_status)
            self.assertEqual(snapshot.expected_last_apply_at, current.last_apply_at)
            self.assertEqual(snapshot.expected_last_apply_error, current.last_apply_error)
            self.assertEqual(snapshot.expected_apply_attempt_id, attempt.pk)
            self.assertEqual(current.apply_attempt_id, attempt.pk)
            self.assertIsNotNone(snapshot.selection_id)
            self.assertTrue(snapshot.contributors["rows"])
        self.assertTrue(any(request["params"].get("store_only") == "true" for request in adapter.requests))
        self.assertTrue(any("source_revision" in request["body"] for request in adapter.requests))
        for _, row in self.rows:
            self._assert_prior_bookkeeping(row)

    def test_manual_rejection_restores_snapshot_after_restart(self):
        adapter = ManualAdmissionAdapter(lambda _body: requests.ConnectionError("Apply admission answer was lost."))
        response = self._apply(adapter)
        self.assertEqual(response.status_code, 502)
        original_request = copy.deepcopy(adapter.apply_requests[0])
        attempt_id = UUID(original_request["apply_attempt_id"])
        attempt = NSOApplyAttempt.objects.get(pk=attempt_id)
        self.assertIsNone(attempt.response)
        del attempt
        adapter.answer = lambda _body: (409, adapter.rejection())

        def recover():
            from netbox_nso_plugin.apply_settlement import settle_device_apply_attempts

            management = NSODeviceManagement.objects.get(pk=self.management.pk)
            settle_device_apply_attempts(management)

        config, session = adapter.patches()
        with config, session:
            in_thread(lambda: contextvars.Context().run(recover))

        self.assertEqual(adapter.apply_requests, [original_request, original_request])
        attempt = NSOApplyAttempt.objects.get(pk=attempt_id)
        self.assertEqual(attempt.http_status, 409)
        self.assertEqual(attempt.response, adapter.rejection())
        for _, row in self.rows:
            self._assert_prior_bookkeeping(row)

    def test_rejected_admission_restores_after_its_remote_journal_is_pruned(self):
        from netbox_nso_plugin.apply_settlement import load_deployment_evidence, settle_device_apply_attempts

        adapter = ManualAdmissionAdapter(lambda _body: requests.ConnectionError("Apply admission answer was lost."))
        response = self._apply(adapter)
        self.assertEqual(response.status_code, 502)
        original_request = copy.deepcopy(adapter.apply_requests[0])
        adapter.answer = lambda _body: (409, adapter.rejection())
        config, session = adapter.patches()
        with config, session:
            load_deployment_evidence(NSODeviceManagement.objects.get(pk=self.management.pk))
            attempt = NSOApplyAttempt.objects.get(pk=original_request["apply_attempt_id"])
            self.assertEqual(attempt.send_seq, 2)
            self.assertEqual(attempt.http_status, 409)
            self.assertTrue(attempt.overlay_snapshots.filter(settlement_disposition="unresolved").exists())
            adapter.rejected = False
            in_thread(
                lambda: contextvars.Context().run(
                    settle_device_apply_attempts,
                    NSODeviceManagement.objects.get(pk=self.management.pk),
                )
            )
        self.assertEqual(adapter.apply_requests, [original_request, original_request])
        for _, row in self.rows:
            self._assert_prior_bookkeeping(row)

    def _assert_contradicting_journal_rejection_is_not_recorded(self, change, error):
        from netbox_nso_plugin.apply_settlement import EvidenceInvariantError, load_deployment_evidence

        adapter = ManualAdmissionAdapter(lambda _body: requests.ConnectionError("Apply admission answer was lost."))
        self.assertEqual(self._apply(adapter).status_code, 502)
        attempt_id = adapter.apply_requests[0]["apply_attempt_id"]
        adapter.answer = lambda _body: (409, adapter.rejection())
        original = adapter._handle

        def handle(method, url, **kwargs):
            response = original(method, url, **kwargs)
            if method == "POST" and url.endswith("/deployment-evidence"):
                body = response.json()
                for attempt in body["attempts"]:
                    attempt["projection"].update(change)
                return make_response(200, body)
            return response

        adapter._handle = handle
        config, session = adapter.patches()
        with config, session, self.assertRaisesRegex(EvidenceInvariantError, error):
            load_deployment_evidence(NSODeviceManagement.objects.get(pk=self.management.pk))
        attempt = NSOApplyAttempt.objects.get(pk=attempt_id)
        self.assertIsNone(attempt.http_status)
        self.assertIsNone(attempt.response)

    def test_a_journal_rejection_with_a_promoted_status_is_not_recorded(self):
        self._assert_contradicting_journal_rejection_is_not_recorded({"http_status": 202}, "status contradicts")

    def test_a_journal_rejection_with_a_no_op_status_is_not_recorded(self):
        self._assert_contradicting_journal_rejection_is_not_recorded({"http_status": 200}, "status contradicts")

    def test_a_journal_rejection_for_another_selection_is_not_recorded(self):
        self._assert_contradicting_journal_rejection_is_not_recorded(
            {"selected": {"interface": 999999}}, "changed the Apply selection"
        )

    def test_replay_rejection_without_a_remote_journal_keeps_the_admission_unresolved(self):
        from netbox_nso_plugin.apply_settlement import load_deployment_evidence

        adapter = ManualAdmissionAdapter(lambda _body: requests.ConnectionError("Apply admission answer was lost."))
        self.assertEqual(self._apply(adapter).status_code, 502)
        attempt_id = adapter.apply_requests[0]["apply_attempt_id"]
        adapter.answer = lambda _body: (409, adapter.rejection())
        original = adapter._handle

        def handle(method, url, **kwargs):
            response = original(method, url, **kwargs)
            if method == "POST" and url.endswith("/deployment-evidence"):
                body = response.json()
                body["attempts"] = []
                body["unknown_apply_attempt_ids"] = [attempt_id]
                return make_response(200, body)
            return response

        adapter._handle = handle
        config, session = adapter.patches()
        with config, session:
            load_deployment_evidence(NSODeviceManagement.objects.get(pk=self.management.pk))
        attempt = NSOApplyAttempt.objects.get(pk=attempt_id)
        self.assertEqual(attempt.send_seq, 2)
        self.assertIsNone(attempt.http_status)
        self.assertIsNone(attempt.response)
        self.assertEqual(
            set(attempt.overlay_snapshots.values_list("settlement_disposition", flat=True)), {"unresolved"}
        )
        for _, row in self.rows:
            row.refresh_from_db()
            self.assertEqual(row.status, "deploying")
            self.assertEqual(row.apply_attempt_id, attempt.pk)

    def test_replay_with_an_invalid_stored_preflight_stalls_without_a_send(self):
        from netbox_nso_plugin.apply_settlement import EvidenceInvariantError, load_deployment_evidence

        adapter = ManualAdmissionAdapter(lambda _body: requests.ConnectionError("Apply admission answer was lost."))
        self.assertEqual(self._apply(adapter).status_code, 502)
        attempt_id = adapter.apply_requests[0]["apply_attempt_id"]
        stored = NSOApplyAttempt.objects.get(pk=attempt_id).preflight
        # A stream that the delivery registry no longer knows makes the stored preflight invalid.
        NSOApplyAttempt.objects.filter(pk=attempt_id).update(
            preflight={**stored, "selected": {**stored["selected"], "retired-stream": 1}}
        )
        original = adapter._handle

        def handle(method, url, **kwargs):
            response = original(method, url, **kwargs)
            if method == "POST" and url.endswith("/deployment-evidence"):
                body = response.json()
                body["attempts"] = []
                body["unknown_apply_attempt_ids"] = [attempt_id]
                return make_response(200, body)
            return response

        adapter._handle = handle
        config, session = adapter.patches()
        with (
            config,
            session,
            self.assertRaisesRegex(EvidenceInvariantError, "invalid_apply_replay_preflight") as raised,
        ):
            load_deployment_evidence(NSODeviceManagement.objects.get(pk=self.management.pk))
        self.assertEqual(raised.exception.invalid_job.device_id, self.management.adapter_device_id)
        self.assertEqual(len(adapter.apply_requests), 1)
        attempt = NSOApplyAttempt.objects.get(pk=attempt_id)
        self.assertEqual(attempt.send_seq, 1)
        self.assertEqual(
            set(attempt.overlay_snapshots.values_list("settlement_disposition", flat=True)), {"unresolved"}
        )

    def test_replay_refused_before_http_does_not_claim_a_send(self):
        from netbox_nso_plugin.apply_settlement import EvidenceInvariantError, load_deployment_evidence

        adapter = ManualAdmissionAdapter(lambda _body: requests.ConnectionError("Apply admission answer was lost."))
        self.assertEqual(self._apply(adapter).status_code, 502)
        attempt_id = adapter.apply_requests[0]["apply_attempt_id"]
        NSOApplyAttempt.objects.filter(pk=attempt_id).update(preflight=None)
        before = NSOApplyAttempt.objects.values().get(pk=attempt_id)
        config, session = adapter.patches()
        with config, session, self.assertRaisesRegex(EvidenceInvariantError, "invalid_apply_replay_preflight"):
            load_deployment_evidence(NSODeviceManagement.objects.get(pk=self.management.pk))
        self.assertEqual(NSOApplyAttempt.objects.values().get(pk=attempt_id), before)
        self.assertEqual(len(adapter.apply_requests), 1)

    def test_manual_no_op_restores_after_read_watermark_advances(self):
        self.mtu = mirror_update(self.mtu, status="accepted")
        key = (self.mtu._meta.label_lower, self.mtu.pk)
        self.prior[key]["status"] = "accepted"

        def advance_read_watermark(body):
            self.mtu.refresh_from_db()
            self.assertEqual(self.mtu.status, "deploying")
            families = OVERLAYS[self.mtu._meta.label_lower].read_families
            NSOFamilyReadState.objects.filter(management=self.management, family__in=families).update(
                applied_attempt_id=1000,
                applied_incarnation="00000000-0000-4000-8000-000000000010",
                applied_source_epoch=3,
                applied_payload_revision=1010,
                applied_publication_sequence=1020,
            )

        def no_op(body):
            return 200, {
                "device_id": self.management.adapter_device_id,
                "outcome": "no_op",
                "job_id": None,
                "selected": body["selected"],
                "skipped": dict.fromkeys(body["selected"], "already_applied"),
                "skipped_detail": None,
                "generations": [],
            }

        adapter = ManualAdmissionAdapter(no_op, before_apply=advance_read_watermark)
        response = self._apply(adapter)

        self.assertEqual(response.status_code, 200)
        self._assert_prior_bookkeeping(self.mtu)
        snapshot = NSOApplyOverlaySnapshot.objects.get(
            attempt_id=adapter.apply_requests[0]["apply_attempt_id"], model_label=key[0], overlay_pk=key[1]
        )
        self.assertEqual(snapshot.settlement_disposition, "not_applied")
        for family, watermark in snapshot.observation_watermark.items():
            current = NSOFamilyReadState.objects.get(management=self.management, family=family)
            self.assertNotEqual(current.applied_payload_revision, watermark["payload_revision"])

    def test_manual_rejection_keeps_newer_bookkeeping_superseded(self):
        def change_bookkeeping(body):
            self.mtu.refresh_from_db()
            self.assertEqual(self.mtu.status, "deploying")
            mirror_update(self.mtu, last_apply_error="Newer Apply error.")

        adapter = ManualAdmissionAdapter(
            lambda _body: (409, ManualAdmissionAdapter.rejection()), before_apply=change_bookkeeping
        )
        response = self._apply(adapter)

        self.assertEqual(response.status_code, 409)
        self.mtu.refresh_from_db()
        self.assertEqual(self.mtu.status, "deploying")
        self.assertEqual(self.mtu.last_apply_error, "Newer Apply error.")
        snapshot = NSOApplyOverlaySnapshot.objects.get(
            attempt_id=adapter.apply_requests[0]["apply_attempt_id"],
            model_label=self.mtu._meta.label_lower,
            overlay_pk=self.mtu.pk,
        )
        self.assertEqual(snapshot.settlement_disposition, "superseded")

    def test_manual_rejection_restores_after_an_observation_advances_the_fence(self):
        from netbox_nso_plugin.intent_state import footprint_for_instance, mirror_transaction
        from netbox_nso_plugin.lifecycle_fence import fence_for, publish_observation

        advanced = []

        def publish_read(body):
            self.mtu.refresh_from_db()
            self.assertEqual(self.mtu.status, "deploying")
            footprint = footprint_for_instance(self.mtu)
            family = sorted(OVERLAYS[self.mtu._meta.label_lower].read_families)[0]
            identity = {
                "incarnation": "00000000-0000-4000-8000-000000000010",
                "source_epoch": 3,
                "payload_revision": 1010,
                "digest": "c" * 64,
            }
            with without_commit_drain(), mirror_transaction(footprint):
                before = fence_for(self.mtu).bookkeeping_revision
                publish_observation(footprint, family, identity)
                advanced.append(fence_for(self.mtu).bookkeeping_revision > before)

        adapter = ManualAdmissionAdapter(
            lambda _body: (409, ManualAdmissionAdapter.rejection()), before_apply=publish_read
        )
        response = self._apply(adapter)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(advanced, [True])
        self._assert_prior_bookkeeping(self.mtu)
        snapshot = NSOApplyOverlaySnapshot.objects.get(
            attempt_id=adapter.apply_requests[0]["apply_attempt_id"],
            model_label=self.mtu._meta.label_lower,
            overlay_pk=self.mtu.pk,
        )
        self.assertEqual(snapshot.settlement_disposition, "not_applied")

    def test_settlement_preserves_superseded_rejected_attempt_bookkeeping(self):
        from netbox_nso_plugin.apply_settlement import load_deployment_evidence, settle_apply_attempts

        def change_bookkeeping(body):
            mirror_update(self.mtu, last_apply_error="Newer Apply error.")

        adapter = ManualAdmissionAdapter(
            lambda _body: (409, ManualAdmissionAdapter.rejection()), before_apply=change_bookkeeping
        )
        self.assertEqual(self._apply(adapter).status_code, 409)
        attempt_id = UUID(adapter.apply_requests[0]["apply_attempt_id"])
        self.mtu.refresh_from_db()
        self.assertEqual((self.mtu.status, self.mtu.apply_attempt_id), ("deploying", attempt_id))

        config, session = adapter.patches()
        with config, session:
            evidence = load_deployment_evidence(self.management, attempt_ids=(attempt_id,))
            settle_apply_attempts(self.management, evidence)

        self.mtu.refresh_from_db()
        self.assertEqual(
            (self.mtu.status, self.mtu.apply_attempt_id, self.mtu.last_apply_error),
            ("deploying", attempt_id, "Newer Apply error."),
        )

    def test_manual_skipped_stream_restores_only_its_snapshot(self):
        def promoted(body):
            selected = body["selected"]
            skipped = {stream: "already_applied" for stream in selected if stream != "interface_mtu"}
            return 202, {
                "device_id": self.management.adapter_device_id,
                "outcome": "promoted",
                "job_id": 1768,
                "selected": selected,
                "skipped": skipped,
                "skipped_detail": None,
                "generations": [
                    {
                        "generation_id": 17,
                        "seq": 17,
                        "job_id": 1768,
                        "mode": "networked",
                        "source_push_seq": {"interface_mtu": selected["interface_mtu"]},
                        "stream_revisions": {"interface_mtu": selected["interface_mtu"]},
                        "digest": "a" * 64,
                    }
                ],
            }

        adapter = ManualAdmissionAdapter(promoted)
        response = self._apply(adapter)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
        self._assert_prior_bookkeeping(self.vlan)
        self._assert_prior_bookkeeping(self.attribute)
        self.mtu.refresh_from_db()
        attempt_id = UUID(adapter.apply_requests[0]["apply_attempt_id"])
        self.assertEqual(self.mtu.status, "deploying")
        self.assertEqual(self.mtu.apply_attempt_id, attempt_id)
        self.assertNotEqual(
            self.mtu.last_apply_at, self.prior[(self.mtu._meta.label_lower, self.mtu.pk)]["last_apply_at"]
        )
        self.assertEqual(self.mtu.last_apply_error, "")

    def test_manual_empty_selection_refuses_a_mapping_change_before_promotion(self):
        self.device, self.management = make_managed("manualemptymapping", 1867)
        changed = []

        def change_mapping_after_capture(sender, instance, created, **kwargs):
            if not created or instance.trigger_kind != "manual" or instance.management_id != self.management.pk:
                return

            def commit_mapping():
                def change():
                    from netbox_nso_plugin.intent_state import update_mirror_fields

                    management = NSODeviceManagement.objects.get(pk=self.management.pk)
                    update_mirror_fields(management, adapter_device_id=1868)
                    changed.append(management.adapter_device_id)

                in_thread(lambda: contextvars.Context().run(change))

            transaction.on_commit(commit_mapping)

        post_save.connect(change_mapping_after_capture, sender=NSOApplyAttempt, weak=False)
        self.addCleanup(post_save.disconnect, change_mapping_after_capture, sender=NSOApplyAttempt)

        def no_op(body):
            return 200, {
                "device_id": 1867,
                "outcome": "no_op",
                "job_id": None,
                "selected": body["selected"],
                "skipped": dict.fromkeys(body["selected"], "already_applied"),
                "skipped_detail": None,
                "generations": [],
            }

        adapter = ManualAdmissionAdapter(no_op)
        response = self._apply(adapter)

        self.assertEqual(changed, [1868])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(adapter.apply_requests, [])
        attempt = NSOApplyAttempt.objects.get(management=self.management, trigger_kind="manual")
        self.assertIsNone(attempt.adapter_apply_attempt_id)
        self.assertIsNone(attempt.response)
        self.assertFalse(NSOApplyOverlaySnapshot.objects.filter(attempt=attempt).exists())
