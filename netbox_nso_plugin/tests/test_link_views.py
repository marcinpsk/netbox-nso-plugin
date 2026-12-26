# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930: the operator surface of the link: Retry (AC8), the request-time fast path, the gates, the tab."""

from __future__ import annotations

import datetime
import time
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.db import DatabaseError, connection
from django.db.models import F
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from users.models import User

from netbox_nso_plugin import drain, link_runner
from netbox_nso_plugin.models import NSODeviceManagement
from netbox_nso_plugin.views import _LINK_NOT_READY_MESSAGE

from ._adapter_http import make_response
from ._link_adapter import LinkAdapter
from ._link_case import Gate, Worker, make_device, make_instance, manage, mark_link_served
from .mixins import _CascadeFlushMixin

#: The ways a served, mapped row comes to owe its link again (interleaving 12).
OWING = {
    "link input edit": {"auto_apply": True},
    "source rename": {"nso_device_name": "views-renamed"},
    "source rekey pending": {"source_rekey_pending": True},
}


class _ListingAdapter(LinkAdapter):
    """The link double, with per-device listing fields such as the last sync status."""

    def inventory(self):
        return [{**row, **self.devices[row["id"]].get("listing", {})} for row in super().inventory()]


class _Answers:
    """Answer the adapter reads and the harvest of these views; *on_request* runs before each answer."""

    def __init__(self):
        self.answers: dict[tuple[str, str], dict] = {}
        self.on_request = None

    def handle(self, method, url, **kwargs):
        path = url.split("http://adapter", 1)[-1]
        if self.on_request is not None:
            self.on_request(method, path)
        for (answer_method, suffix), payload in self.answers.items():
            if method == answer_method and path.endswith(suffix):
                return make_response(200, payload)
        return make_response(404, {"error": {"code": "not_found", "message": path}})


def _messages(response):
    return [str(message) for message in get_messages(response.wsgi_request)]


def _rekey_in_place(management_pk):
    """Change the row's source epoch under the same adapter id, as a same-id rekey records it."""
    NSODeviceManagement.objects.filter(pk=management_pk).update(adapter_source_epoch=F("adapter_source_epoch") + 1)


class _ViewCase(TestCase):
    def setUp(self):
        super().setUp()
        self.adapter = _ListingAdapter().install(self)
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
        return _messages(response)

    def serve(self, row=None, *, name="views-node"):
        """Map the row to an adapter device that it owns, and record its link as served."""
        row = row or self.row
        adapter_device_id = self.adapter.add_device(
            netbox_device_id=row.device_id, nso_instance="inst", nso_device_name=name
        )
        return mark_link_served(row, adapter_device_id=adapter_device_id)

    def owing_row(self, mode, index):
        """Return a fresh row that was served once and then came to owe its link through *mode*."""
        device = make_device("views", index)
        row = self.serve(manage(device, instance=self.instance, name=f"views-node-{index}"), name=f"views-node-{index}")
        NSODeviceManagement.objects.filter(pk=row.pk).update(**OWING[mode])
        row.refresh_from_db()
        self.assertIsNotNone(row.adapter_device_id)
        self.assertFalse(row.link_ready, mode)
        return row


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

    def test_a_failing_outbox_kick_does_not_fail_the_retry(self):
        """F15: the outbox kick after a linked Retry catches a failed scope query.

        Fault injection: ``drain.pending_scopes`` raises ``DatabaseError``, because a real failure of
        that one query in a web request is not practical to produce.
        """
        with (
            patch.object(drain, "pending_scopes", side_effect=DatabaseError("the scope query failed")) as scopes,
            self.assertLogs("netbox_nso_plugin.link_runner", level="ERROR"),
        ):
            self.assertEqual(self.retry(), ["Device linked to the adapter."])
        scopes.assert_called_once_with(self.device.pk)
        self.assertTrue(NSODeviceManagement.objects.get(pk=self.row.pk).link_ready)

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
    """NB11 / interleaving 12: adapter actions wait while a MAPPED row owes its link (an id alone is not enough)."""

    def setUp(self):
        super().setUp()
        from netbox_nso_plugin.models import NSOVaultSettings

        NSOVaultSettings.objects.create(kv_mount="network", base_path="netbox/snmp", enabled=True)

    def test_an_action_waits_for_the_link(self):
        """Interleaving 12: each adapter action refuses a mapped row that owes its link."""
        for index, mode in enumerate(OWING, start=2):
            row = self.owing_row(mode, index)
            for action in ("sync", "detect-drift", "connect", "refresh-nso-state"):
                with self.subTest(mode=mode, action=action):
                    response = self.client.post(
                        reverse("plugins:netbox_nso_plugin:nsodevicemanagement_action", args=[row.pk, action]),
                        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                    )
                    self.assertEqual(response.status_code, 409)
                    self.assertIn("not recorded yet", response.json()["message"])
        self.assertEqual(self.adapter.requests, [])

    def test_force_removal_waits_for_the_link(self):
        """Interleaving 12: the forced removal refuses a mapped row that owes its link."""
        for index, mode in enumerate(OWING, start=2):
            row = self.owing_row(mode, index)
            with self.subTest(mode=mode):
                response = self.client.post(
                    reverse("plugins:netbox_nso_plugin:nsodevicemanagement_force_removal", args=[row.pk]),
                    {"scope": "vlan"},
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                self.assertEqual(response.status_code, 409)
        self.assertEqual(self.adapter.requests, [])

    def test_state_refresh_waits_for_the_link(self):
        """F5: the separately routed state refresh refuses a row whose link is owed, before any adapter read."""
        for index, mode in enumerate(OWING, start=2):
            row = self.owing_row(mode, index)
            with self.subTest(mode=mode):
                response = self.client.post(
                    reverse("plugins:netbox_nso_plugin:nsodevicemanagement_refresh", args=[row.pk])
                )
                self.assertEqual(response.status_code, 302)
                self.assertEqual(set(_messages(response)), {_LINK_NOT_READY_MESSAGE})
                self.assertIsNone(NSODeviceManagement.objects.get(pk=row.pk).state_snapshot)
        self.assertEqual(self.adapter.requests, [])

    def test_community_harvest_waits_for_the_link(self):
        """F5: the community harvest refuses a row whose link is owed, before the adapter call."""
        from netbox_nso_plugin.models import NSOSnmpCommunityState

        from ._ownership_case import acquire_overlay

        for index, mode in enumerate(OWING, start=2):
            row = self.owing_row(mode, index)
            state = acquire_overlay(
                NSOSnmpCommunityState,
                management=row,
                community_hash=f"hash{index:016d}",
                access="RO",
                status="imported",
            )
            with self.subTest(mode=mode):
                response = self.client.post(
                    reverse("plugins:netbox_nso_plugin:snmp_harvest_community_secret", args=[state.pk])
                )
                self.assertEqual(response.status_code, 302)
                self.assertEqual(set(_messages(response)), {_LINK_NOT_READY_MESSAGE})
                state.refresh_from_db()
                self.assertEqual((state.vault_ref, state.vault_secret_hash), ("", ""))
        self.assertEqual(self.adapter.requests, [])


class TestAnswersOfASupersededBinding(_ViewCase):
    """F5: refresh and harvest keep nothing from an answer whose binding changed during the adapter call."""

    COMPLIANCE = {"status": "compliant", "from": "the served binding"}
    OLD_SNAPSHOT = {"compliance": {"status": "old"}, "interfaces": [], "refreshed_at": "2026-12-01T00:00:00+00:00"}

    def setUp(self):
        super().setUp()
        from netbox_nso_plugin.models import NSOSnmpCommunityState, NSOVaultSettings

        from ._ownership_case import acquire_overlay

        self.row = self.serve()
        self.answers = _Answers()
        self.adapter.fallback = self.answers
        device_path = f"/api/v1/devices/{self.row.adapter_device_id}"
        self.answers.answers = {
            ("GET", f"{device_path}/state"): self.COMPLIANCE,
            ("GET", f"{device_path}/interfaces-doc"): {"interfaces": []},
            ("POST", f"{device_path}/secrets/harvest-community"): {
                "vault_ref": "network/netbox/snmp/community/harvested#community",
                "secret_hash": "harvestedhash",
                "version": 4,
            },
        }
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(state_snapshot=self.OLD_SNAPSHOT)
        NSOVaultSettings.objects.create(kv_mount="network", base_path="netbox/snmp", enabled=True)
        self.community = acquire_overlay(
            NSOSnmpCommunityState,
            management=self.row,
            community_hash="oldhash1234567890",
            access="RO",
            status="imported",
            vault_ref="network/netbox/snmp/community/old#community",
            vault_secret_hash="oldsecret",
            vault_secret_version=1,
        )

    def rekey_on(self, method, suffix):
        def hook(request_method, path):
            if request_method == method and path.endswith(suffix):
                _rekey_in_place(self.row.pk)

        self.answers.on_request = hook

    def refresh(self):
        response = self.client.post(
            reverse("plugins:netbox_nso_plugin:nsodevicemanagement_refresh", args=[self.row.pk])
        )
        self.assertEqual(response.status_code, 302)
        return _messages(response), NSODeviceManagement.objects.get(pk=self.row.pk).state_snapshot

    def harvest(self):
        response = self.client.post(
            reverse("plugins:netbox_nso_plugin:snmp_harvest_community_secret", args=[self.community.pk])
        )
        self.assertEqual(response.status_code, 302)
        self.community.refresh_from_db()
        community = self.community
        return _messages(response), (community.vault_ref, community.vault_secret_hash, community.vault_secret_version)

    def test_a_refresh_of_the_served_binding_saves_its_snapshot(self):
        """F5 control: with no binding change, the refresh saves the answer."""
        messages, snapshot = self.refresh()
        self.assertEqual(messages, ["Compliance data refreshed."])
        self.assertEqual(snapshot["compliance"], self.COMPLIANCE)

    def test_a_same_id_rekey_during_the_refresh_keeps_the_old_snapshot(self):
        """F5: a source epoch change during the adapter reads refuses the save on each attempt."""
        self.rekey_on("GET", "/state")
        messages, snapshot = self.refresh()
        self.assertEqual(messages, ["Device state changed during refresh. Try again."])
        self.assertEqual(snapshot, self.OLD_SNAPSHOT)
        reads = [request for request in self.adapter.requests if request["path"].endswith("/state")]
        self.assertEqual(len(reads), 2, "each attempt read under a binding that changed before its save")

    def test_a_harvest_of_the_served_binding_saves_the_vault_fields(self):
        """F5 control: with no binding change, the harvest saves the answer."""
        messages, fields = self.harvest()
        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0].startswith("Community harvested into Vault"), messages)
        self.assertEqual(fields, ("network/netbox/snmp/community/harvested#community", "harvestedhash", 4))

    def test_a_same_id_rekey_during_the_harvest_keeps_the_old_vault_fields(self):
        """F5: a source epoch change during the harvest call refuses the overlay save."""
        self.rekey_on("POST", "/secrets/harvest-community")
        messages, fields = self.harvest()
        self.assertEqual(messages, ["The adapter link changed during the harvest. Harvest again."])
        self.assertEqual(fields, ("network/netbox/snmp/community/old#community", "oldsecret", 1))


class TestRetryRecordFailure(_CascadeFlushMixin, TransactionTestCase):
    """F15 / AC8: Retry reports its own adapter reason when NetBox cannot record the answer."""

    def setUp(self):
        super().setUp()
        self.adapter = LinkAdapter().install(self)
        self.user = User.objects.create_superuser(username="linkrecord", password="x", email="r@example.invalid")
        self.client.force_login(self.user)
        self.device = make_device("viewsrec")
        self.row = manage(self.device, instance=make_instance(), name="viewsrec-node")

    def test_a_refused_attempt_whose_record_fails_shows_the_adapter_reason(self):
        """A real record failure: a second connection holds the management row past the lock timeout."""
        from ._outbox_case import HeldRowLock

        self.adapter.refuse_next.append(
            (409, {"error": {"code": "conflict", "message": "x", "detail": {"reason": "identity_claimed"}}})
        )
        gate = Gate()
        self.adapter.before_apply = gate
        url = reverse("plugins:netbox_nso_plugin:nsodevicemanagement_link_retry", args=[self.row.pk])

        def retry():
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '300ms'")
            response = self.client.post(url)
            return response.status_code, _messages(response)

        worker = Worker(retry).start(self, release=(gate.release,))
        assert gate.entered.wait(10), "the Retry never reached the adapter"
        with HeldRowLock(self.row):
            gate.release.set()
            status, messages = worker.wait_result()
        self.assertEqual(status, 302)
        self.assertEqual(
            messages,
            [
                "Still couldn't link this device to the adapter: "
                f"{link_runner._MESSAGES['identity_claimed']} NetBox could not save this result; the next link run retries."
            ],
        )
        row = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertTrue(row.link_owed)
        self.assertEqual(row.adapter_link_error, "")

    def locked_retry(self, held):
        """POST Retry while a second connection holds *held* past the attempt budget; the session sets no lock timeout."""
        from ._outbox_case import HeldRowLock

        url = reverse("plugins:netbox_nso_plugin:nsodevicemanagement_link_retry", args=[self.row.pk])
        with HeldRowLock(held), patch.object(link_runner, "LINK_ATTEMPT_BUDGET_SECONDS", 1):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        return _messages(response)

    def test_a_held_management_row_requests_no_link(self):
        requested = NSODeviceManagement.objects.get(pk=self.row.pk).link_requested
        self.assertEqual(
            self.locked_retry(self.row),
            [
                "Another change holds the NSO management record of this device, so NetBox requested no link. "
                "Retry the link."
            ],
        )
        self.assertEqual(NSODeviceManagement.objects.get(pk=self.row.pk).link_requested, requested)
        self.assertEqual(self.adapter.link_requests(), [])

    def test_a_held_device_leaves_the_requested_link_to_the_next_run(self):
        requested = NSODeviceManagement.objects.get(pk=self.row.pk).link_requested
        self.assertEqual(
            self.locked_retry(self.device),
            [
                "The link is requested, but another change holds a record it needs, so this attempt did not run. "
                "The next link run tries again."
            ],
        )
        row = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertEqual(row.link_requested, requested + 1)
        self.assertTrue(row.link_owed)
        self.assertEqual(self.adapter.link_requests(), [])

    def test_a_held_waiting_row_does_not_hide_a_recorded_link(self):
        """A rekey frees the old identity: a held waiting row keeps its backoff, the next one retries, Retry reports the link."""
        from ._outbox_case import HeldRowLock

        link_runner.run_link(self.row.pk, deadline=time.monotonic() + 30)
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(nso_device_name="viewsrec-node-b")
        held, free = (
            manage(make_device("viewsrec", index), instance=self.row.nso_instance, name="viewsrec-node")
            for index in (2, 3)
        )
        for waiting in (held, free):
            self.assertEqual(link_runner.run_link(waiting.pk, deadline=time.monotonic() + 30).result.name, "REFUSED")
        self.assertLess(held.pk, free.pk, "the held row must come first in the loop")
        url = reverse("plugins:netbox_nso_plugin:nsodevicemanagement_link_retry", args=[self.row.pk])
        with HeldRowLock(held), patch.object(link_runner, "LINK_ATTEMPT_BUDGET_SECONDS", 1):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(_messages(response), ["Device linked to the adapter."])
        self.assertTrue(NSODeviceManagement.objects.get(pk=self.row.pk).link_ready)
        self.assertIsNotNone(NSODeviceManagement.objects.get(pk=held.pk).link_retry_at)
        self.assertIsNone(NSODeviceManagement.objects.get(pk=free.pk).link_retry_at)

    def test_a_row_deleted_after_the_authorization_runs_no_attempt(self):
        """The deletion leaves a retirement; a held retirement cannot make Retry claim that it requested a link."""
        import contextlib

        from netbox_nso_plugin.models import NSOLinkRetirement

        from ._outbox_case import HeldRowLock

        link_runner.run_link(self.row.pk, deadline=time.monotonic() + 30)
        real_request = link_runner.request_link
        holds = contextlib.ExitStack()
        self.addCleanup(holds.close)

        def delete_then_request(management_pk):
            NSODeviceManagement.objects.get(pk=management_pk).delete()
            holds.enter_context(HeldRowLock(NSOLinkRetirement.objects.get(management_key=management_pk)))
            return real_request(management_pk)

        url = reverse("plugins:netbox_nso_plugin:nsodevicemanagement_link_retry", args=[self.row.pk])
        with (
            patch.object(link_runner, "request_link", side_effect=delete_then_request),
            patch.object(link_runner, "LINK_ATTEMPT_BUDGET_SECONDS", 1),
        ):
            response = self.client.post(url)
        holds.close()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            _messages(response),
            [
                "The NSO management record of this device was deleted during the link attempt, "
                "so NetBox saved no result."
            ],
        )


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

    def test_a_divergent_adapter_device_shows_pending_on_the_first_render(self):
        """F16: the GET that finds the stored adapter device diverged shows the pending link on the same page."""
        row = self.serve()
        response = self.tab()
        self.assertNotContains(response, "Adapter link pending")
        self.adapter.devices[row.adapter_device_id]["source_epoch"] = 2

        response = self.tab()

        self.assertContains(response, "Adapter link pending")
        self.assertTrue(NSODeviceManagement.objects.get(pk=self.row.pk).link_owed)

    def test_a_row_deleted_during_the_adapter_read_still_renders_the_tab(self):
        """A management row deleted while the tab reads a diverged adapter device does not fail the page."""
        from netbox_nso_plugin import adapter_client

        row = self.serve()
        self.adapter.devices[row.adapter_device_id]["source_epoch"] = 2
        real_get_device = adapter_client.get_device

        def deleted_meanwhile(device_id):
            NSODeviceManagement.objects.filter(pk=self.row.pk).delete()
            return real_get_device(device_id)

        with (
            patch("netbox_nso_plugin.adapter_client.get_device", side_effect=deleted_meanwhile),
            patch("netbox_nso_plugin.adapter_client.get_device_read_state", return_value={"families": {}}),
        ):
            response = self.tab()

        self.assertEqual(response.status_code, 200)
        self.assertFalse(NSODeviceManagement.objects.filter(pk=self.row.pk).exists())

    def mover(self):
        """Return a callable that moves the row to another device, as an operator edit during the render does."""
        other = make_device("views-moved", 3)
        return lambda: NSODeviceManagement.objects.filter(pk=self.row.pk).update(
            device_id=other.pk, nso_device_name="moved-node", adapter_link_error="moved-error"
        )

    def assert_tab_shows_its_own_device(self, response):
        self.assertEqual(response.status_code, 200)
        mgmt = response.context["mgmt"]
        self.assertEqual((mgmt.device_id, mgmt.nso_device_name), (self.device.pk, "views-node"))
        self.assertNotEqual(mgmt.adapter_link_error, "moved-error")
        self.assertNotContains(response, "moved-node")
        self.assertNotContains(response, "moved-error")

    def test_a_row_moved_during_a_divergent_read_does_not_reach_the_tab(self):
        """The reload after the link request loads the row only while it belongs to the authorized device."""
        from netbox_nso_plugin import adapter_client

        row = self.serve()
        self.adapter.devices[row.adapter_device_id]["source_epoch"] = 2
        real_get_device = adapter_client.get_device
        move = self.mover()

        def moved_meanwhile(device_id):
            move()
            return real_get_device(device_id)

        with (
            patch("netbox_nso_plugin.adapter_client.get_device", side_effect=moved_meanwhile),
            patch("netbox_nso_plugin.adapter_client.get_device_read_state", return_value={"families": {}}),
        ):
            self.assert_tab_shows_its_own_device(self.tab())

    def test_a_row_moved_during_a_not_found_read_does_not_reach_the_tab(self):
        """The ``not_found`` path reaches the same reload, with the same device scope."""
        from netbox_nso_plugin import adapter_client

        row = self.serve()
        real_get_device = adapter_client.get_device
        move = self.mover()

        def moved_and_gone(device_id):
            move()
            self.adapter.devices.pop(row.adapter_device_id)
            return real_get_device(device_id)

        with patch("netbox_nso_plugin.adapter_client.get_device", side_effect=moved_and_gone):
            self.assert_tab_shows_its_own_device(self.tab())

    def test_a_row_moved_during_the_read_state_fetch_does_not_reach_the_tab(self):
        """The reload after the read-state observation of a served row has the same device scope."""
        self.serve()
        move = self.mover()

        def moved_meanwhile(_device_id):
            move()
            return {"families": {}}

        with patch("netbox_nso_plugin.adapter_client.get_device_read_state", side_effect=moved_meanwhile):
            self.assert_tab_shows_its_own_device(self.tab())

    def test_a_row_moved_between_the_tab_lookups_does_not_reach_the_tab(self):
        """The tab's management lookup reads the row by key and device, so a row moved after the first read is not shown."""
        move = self.mover()
        moved = []
        table = NSODeviceManagement._meta.db_table

        def move_after_the_key_read(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if not moved and sql.startswith(f'SELECT "{table}"."id" AS "pk" FROM "{table}"') and " LIMIT 1" in sql:
                moved.append(True)
                move()
            return result

        with connection.execute_wrapper(move_after_the_key_read):
            response = self.tab()

        self.assertEqual(moved, [True])
        self.assertEqual(response.status_code, 404)

    def test_the_tab_does_not_mirror_an_unowned_same_name_device(self):
        """F16: an adapter device with the row's id and NSO name but no NetBox owner does not serve the row."""
        adapter_device_id = self.adapter.add_device(
            netbox_device_id=None, nso_instance="inst", nso_device_name="views-node"
        )
        self.adapter.devices[adapter_device_id]["listing"] = {"last_sync_status": "success"}
        mark_link_served(self.row, adapter_device_id=adapter_device_id)

        response = self.tab()

        self.assertContains(response, "Adapter link pending")
        row = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertEqual(row.last_sync_status, "")
        self.assertTrue(row.link_owed)

    def test_the_sync_cache_refuses_an_unowned_same_name_device(self):
        """F16: ``refresh_sync_cache`` mirrors only the adapter device that the row's NetBox device owns."""
        from netbox_nso_plugin.sync_cache import refresh_sync_cache

        row = self.serve()
        listed = {
            "id": row.adapter_device_id,
            "netbox_device_id": None,
            "nso_instance": "inst",
            "nso_device_name": "views-node",
            "source_epoch": row.adapter_source_epoch,
            "last_sync_status": "success",
        }
        with self.assertLogs("netbox_nso_plugin.sync_cache", level="WARNING"):
            self.assertEqual(refresh_sync_cache(row, listed), [])
        self.assertEqual(NSODeviceManagement.objects.get(pk=row.pk).last_sync_status, "")

        self.assertEqual(refresh_sync_cache(row, {**listed, "netbox_device_id": self.device.pk}), ["last_sync_status"])
        self.assertEqual(NSODeviceManagement.objects.get(pk=row.pk).last_sync_status, "success")

    def test_the_device_table_shows_pending(self):
        response = self.client.get(reverse("plugins:netbox_nso_plugin:nsodevicemanagement_list"))
        self.assertContains(response, "Adapter link pending")
