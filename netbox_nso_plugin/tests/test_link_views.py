# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930: the operator surface of the link: Retry (AC8), the request-time fast path, the gates, the tab."""

from __future__ import annotations

import datetime

from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse
from users.models import User

from netbox_nso_plugin.models import NSODeviceManagement

from ._link_adapter import LinkAdapter
from ._link_case import make_device, make_instance, manage, mark_link_served


class _ViewCase(TestCase):
    def setUp(self):
        super().setUp()
        self.adapter = LinkAdapter().install(self)
        self.user = User.objects.create_superuser(username="linkviews", password="x", email="l@example.invalid")
        self.client.force_login(self.user)
        self.instance = make_instance()
        self.device = make_device("views")
        self.row = manage(self.device, instance=self.instance, name="views-node")

    def retry(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("plugins:netbox_nso_plugin:nsodevicemanagement_link_retry", args=[self.row.pk])
            )
        self.assertEqual(response.status_code, 302)
        return [str(message) for message in get_messages(response.wsgi_request)]


class TestRetryView(_ViewCase):
    """AC8: Retry runs one attempt in the request and reports that attempt's own outcome."""

    def test_a_linked_attempt(self):
        self.assertEqual(self.retry(), ["Device linked to the adapter."])
        row = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertTrue(row.link_ready)

    def test_a_refused_attempt(self):
        self.adapter.add_device(netbox_device_id=31337, nso_instance="inst", nso_device_name="views-node")
        [message] = self.retry()
        self.assertTrue(message.startswith("Still couldn't link this device to the adapter: "))
        self.assertIn("another NetBox device", message)

    def test_a_failed_attempt(self):
        self.adapter.refuse_next.append((503, {"error": {"code": "job_admission_exhausted", "message": "x"}}))
        [message] = self.retry()
        self.assertIn("could not admit the sync job", message)
        self.assertTrue(NSODeviceManagement.objects.get(pk=self.row.pk).link_owed)

    def test_a_live_claim(self):
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(
            link_claim_token="other", link_claimed_at=datetime.datetime.now(datetime.UTC)
        )
        self.assertEqual(
            self.retry(), ["A link attempt is already running for this device; its result will appear on the tab."]
        )
        self.assertEqual(self.adapter.link_requests(), [])

    def test_retry_ignores_the_backoff(self):
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(
            link_retry_at=datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
        )
        self.assertEqual(self.retry(), ["Device linked to the adapter."])


class TestFastPath(_ViewCase):
    """W4 / H2: a web edit runs the link after its commit, so control reaches the adapter first."""

    def test_an_edit_form_save_links_after_commit(self):
        mark_link_served(
            self.row,
            adapter_device_id=self.adapter.add_device(
                netbox_device_id=self.device.pk, nso_instance="inst", nso_device_name="views-node"
            ),
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("plugins:netbox_nso_plugin:nsodevicemanagement_edit", args=[self.row.pk]),
                {
                    "device": self.device.pk,
                    "nso_instance": self.instance.pk,
                    "nso_device_name": "views-node",
                    "auto_apply": "on",
                    "sync_before_apply": "on",
                },
            )
        self.assertEqual(response.status_code, 302)
        [request] = self.adapter.link_requests()
        self.assertTrue(request["body"]["control"]["auto_apply"])
        self.assertTrue(NSODeviceManagement.objects.get(pk=self.row.pk).link_ready)

    def test_a_save_outside_a_web_request_leaves_the_work_to_the_pass(self):
        """r2 change 12, r3 change 15: no nested link run outside web requests."""
        with self.captureOnCommitCallbacks(execute=True):
            NSODeviceManagement.objects.filter(pk=self.row.pk).update(auto_apply=True)
            row = NSODeviceManagement.objects.get(pk=self.row.pk)
            row.manage_enabled = True
            row.save(update_fields=["manage_enabled"])
        self.assertEqual(self.adapter.link_requests(), [])
        self.assertTrue(NSODeviceManagement.objects.get(pk=self.row.pk).link_owed)


class TestOperatorGates(_ViewCase):
    """NB11 / interleaving 12: adapter actions wait while the link is owed."""

    def test_an_action_waits_for_the_link(self):
        for action in ("sync", "detect-drift", "connect", "refresh-nso-state"):
            with self.subTest(action=action):
                response = self.client.post(
                    reverse("plugins:netbox_nso_plugin:nsodevicemanagement_action", args=[self.row.pk, action]),
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                self.assertEqual(response.status_code, 409)
                self.assertIn("not recorded yet", response.json()["message"])
        self.assertEqual(self.adapter.requests, [])

    def test_force_removal_waits_for_the_link(self):
        response = self.client.post(
            reverse("plugins:netbox_nso_plugin:nsodevicemanagement_force_removal", args=[self.row.pk]),
            {"scope": "vlan"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.adapter.requests, [])


class TestLinkDisplay(_ViewCase):
    """Acceptance 1: the tab and the device table show the pending link until it is recorded."""

    def tab(self):
        return self.client.get(reverse("dcim:device_nso", args=[self.device.pk]))

    def test_an_owed_link_shows_pending(self):
        response = self.tab()
        self.assertContains(response, "Adapter link pending")
        self.assertNotContains(response, "retiring the previous device")

    def test_a_retiring_row_says_so(self):
        other = make_device("views", 2)
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(device_id=other.pk)
        response = self.client.get(reverse("dcim:device_nso", args=[other.pk]))
        self.assertContains(response, "Adapter link pending: retiring the previous device")

    def test_an_error_shows_the_banner_and_a_served_link_shows_nothing(self):
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(adapter_link_error="The adapter refused.")
        self.assertContains(self.tab(), "The adapter refused.")
        self.retry()
        response = self.tab()
        self.assertNotContains(response, "Adapter link pending")
        self.assertNotContains(response, "The adapter refused.")

    def test_the_device_table_shows_pending(self):
        response = self.client.get(reverse("plugins:netbox_nso_plugin:nsodevicemanagement_list"))
        self.assertContains(response, "Adapter link pending")
