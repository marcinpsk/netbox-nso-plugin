# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930: a plugin restore puts the link sequence above every adapter fence and fences every row."""

from __future__ import annotations

import io
import time
from unittest.mock import patch

from django.core.management import call_command
from django.test import TransactionTestCase

from netbox_nso_plugin import deployment, link_runner
from netbox_nso_plugin.jobs import RefreshDeviceSyncCacheJob
from netbox_nso_plugin.link_runner import run_link
from netbox_nso_plugin.models import NSODeviceManagement, NSOFamilyReadState, NSOLinkRetirement

from ._link_adapter import LinkAdapter
from ._link_case import deadline, make_device, make_instance, manage
from ._outbox_case import ReceiptAdapter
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
        from django.core.management.base import CommandError

        from netbox_nso_plugin.drain import MAX_RESTORE_GAP

        self.adapter.heads[999] = {"seq": MAX_RESTORE_GAP * 3, "op": None, "answer": None, "key": None}
        with self.assertRaises(CommandError):
            call_command("nso_intent_restore", stdout=io.StringIO(), stderr=io.StringIO())
        self.assertFalse(NSODeviceManagement.objects.get(pk=self.linked.pk).source_rekey_pending)
