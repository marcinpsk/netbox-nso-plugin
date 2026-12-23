# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""Every document capture repairs renderer drift before it freezes content."""

import time
from unittest.mock import patch

from django.test import TransactionTestCase

from ._outbox_case import ReceiptAdapter, enqueue, entries, in_thread, make_managed, own_vlan
from .mixins import IntentPushResetMixin, _CascadeFlushMixin


class TestRendererAuditCaptureOrder(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.device, self.management = make_managed("renderer-audit-trigger", 16271)

    def test_public_claim_repairs_before_it_captures_the_revision(self):
        from netbox_nso_plugin import drain
        from netbox_nso_plugin.models import NSOIntentOutboxEntry, NSOIntentRevision

        own_vlan(self.management, 1627, "renderer-audit-claim")
        revision = NSOIntentRevision.objects.get(device=self.device, scope="vlan")
        before_revision = revision.revision
        NSOIntentRevision.objects.filter(pk=revision.pk).update(
            verified_revision=None,
            verified_fingerprint=None,
            verified_at=None,
        )
        NSOIntentOutboxEntry.objects.filter(device=self.device, scope="vlan").delete()

        claimed = drain.claim(self.device.pk, "vlan")

        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.revision, before_revision + 1)

    def test_drain_includes_the_audit_in_the_caller_deadline(self):
        import time

        from netbox_nso_plugin import delivery, drain

        real_clock = time.monotonic
        started_at = real_clock()

        with (
            patch("netbox_nso_plugin.drain._send_clock", return_value=12.5),
            patch("netbox_nso_plugin.renderer_audit.audit_renderer_scopes") as audit,
            patch("netbox_nso_plugin.drain._claim_or_compact", return_value=(None, False)),
        ):
            self.assertIs(time.monotonic, real_clock)
            outcome, answer = drain._drain_once(
                self.device.pk,
                "vlan",
                mode=delivery.MODE_NORMAL,
                force=False,
                _deadline_at=drain._send_clock() + 7,
            )

        self.assertEqual((outcome, answer), (drain.NOTHING, None))
        self.assertGreaterEqual(audit.call_args.kwargs["deadline"], started_at + 7.0)
        self.assertLessEqual(audit.call_args.kwargs["deadline"], real_clock() + 7.0)

    def test_one_drain_call_audits_once_before_its_chained_passes(self):
        """A tail appended during the send reuses the caller's completed audit."""
        from netbox_nso_plugin import drain, renderer_audit

        own_vlan(self.management, 1629, "renderer-audit-chain")
        adapter = ReceiptAdapter()
        real_respond = adapter._respond
        real_audit = renderer_audit.audit_renderer_scopes
        calls = []
        appended = []

        def respond(body):
            # An operator transaction committing during the send, on its own connection:
            # the key gains a tail after this pass proved its baseline, so the drain chains.
            if len(adapter.requests) == 1:
                in_thread(lambda: enqueue(self.device, "vlan"))
                appended.append(len(entries(self.device, "vlan", unconsumed=True)))
            return real_respond(body)

        def audit(device_id, scopes, trigger, **kwargs):
            calls.append((device_id, tuple(scopes), trigger, kwargs, time.monotonic()))
            return real_audit(device_id, scopes, trigger, **kwargs)

        adapter._respond = respond
        config, session = adapter.patches()
        with (
            config,
            session,
            patch("netbox_nso_plugin.renderer_audit.audit_renderer_scopes", side_effect=audit),
        ):
            outcome = drain.drain_key(self.device.pk, "vlan")

        self.assertEqual(outcome, drain.SUCCEEDED)
        self.assertEqual(len(calls), 1)
        self.assertEqual(appended, [1])
        self.assertEqual(entries(self.device, "vlan", unconsumed=True), [])
        self.assertIs(calls[0][3]["pre_capture"], True)
        remaining = calls[0][3]["deadline"] - calls[0][4]
        self.assertGreater(remaining, 0)
        self.assertLessEqual(remaining, drain.SEND_DEADLINE.total_seconds())
        self.assertEqual(calls[0][:3], (self.device.pk, ("vlan",), "drain._drain_once"))

    def test_a_tail_does_not_run_a_second_failing_audit(self):
        from netbox_nso_plugin import drain
        from netbox_nso_plugin.renderer_audit import RendererAuditRepairFailed

        own_vlan(self.management, 1630, "renderer-audit-tail-refusal")
        adapter = ReceiptAdapter()
        real_respond = adapter._respond

        def respond(body):
            if len(adapter.requests) == 1:
                in_thread(lambda: enqueue(self.device, "vlan"))
            return real_respond(body)

        adapter._respond = respond
        config, session = adapter.patches()
        with (
            config,
            session,
            patch(
                "netbox_nso_plugin.renderer_audit.audit_renderer_scopes",
                side_effect=(None, RendererAuditRepairFailed("tail audit failed")),
            ) as audit,
        ):
            outcome = drain.drain_key(self.device.pk, "vlan")

        self.assertEqual(outcome, drain.SUCCEEDED)
        audit.assert_called_once()
        self.assertEqual(entries(self.device, "vlan", unconsumed=True), [])
