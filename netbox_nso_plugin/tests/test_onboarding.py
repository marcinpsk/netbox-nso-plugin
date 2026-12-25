# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""Tests for the onboarding dashboard computation (3 tiles + identity matching)."""

from types import SimpleNamespace
from unittest.mock import patch

from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, Platform, Site
from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone
from ipam.models import IPAddress
from netaddr import IPNetwork

from ._outbox_case import open_provision_attempt
from .mixins import _CascadeFlushMixin


def _device(name, *, status="active", platform=None, ip=None):
    mfg, _ = Manufacturer.objects.get_or_create(name="OnbMfg", slug="onbmfg")
    dt, _ = DeviceType.objects.get_or_create(manufacturer=mfg, model="OnbDev", slug="onbdev")
    role, _ = DeviceRole.objects.get_or_create(name="OnbRole", slug="onbrole")
    site, _ = Site.objects.get_or_create(name="OnbSite", slug="onbsite")
    d = Device.objects.create(name=name, device_type=dt, role=role, site=site, status=status, platform=platform)
    if ip:
        iface = Interface.objects.create(device=d, name="mgmt0", type="virtual")
        addr = IPAddress.objects.create(address=ip, assigned_object=iface)
        d.primary_ip4 = addr
        d.save()
    return d


class _PeerProvisionClaim:
    """Insert a competing open claim after onboarding reads an empty claim set."""

    def __init__(self, *, device_id, instance_id, nso_name):
        self.device_id = device_id
        self.instance_id = instance_id
        self.nso_name = nso_name
        self.fired = False
        self.peer_attempt_id = None

    def __call__(self, execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if self.fired or not sql.lstrip().upper().startswith("SELECT"):
            return result
        if 'FROM "netbox_nso_plugin_nsoprovisiontombstone"' not in sql or '"state"' not in sql:
            return result

        from netbox_nso_plugin.models import NSOProvisionTombstone

        self.fired = True
        alias = "onboarding_claim_peer"
        connections[alias] = connection.copy(alias=alias)
        try:
            peer = NSOProvisionTombstone.objects.using(alias).create(
                netbox_device_id=self.device_id,
                nso_instance=self.instance_id,
                nso_device_name=self.nso_name,
                canonical_request={},
                adapter_job_id="claim-job",
            )
            self.peer_attempt_id = str(peer.provision_attempt_id)
        finally:
            connections[alias].close()
            del connections[alias]
        return result


class _ProvisionAdapterFake:
    """Keep provision admission evidence outside the database transaction."""

    def __init__(self):
        self.attempts = {}
        self.lookup_calls = []
        self.provision_calls = []
        self.lookup_error = None

    def provision_device(self, **request):
        from netbox_nso_plugin.adapter_client import AdapterError

        self.provision_calls.append(request)
        attempt_id = str(request["provision_attempt_id"])
        if attempt_id in self.attempts:
            raise AdapterError("Authentication failed", code="unauthorized", status_code=401)
        evidence = {
            "provision_attempt_id": attempt_id,
            "job_id": "admitted-job",
            "status": "running",
            "error": None,
            "result": None,
        }
        self.attempts[attempt_id] = evidence
        return evidence

    def get_provision_attempt(self, provision_attempt_id):
        from netbox_nso_plugin.adapter_client import AdapterError

        attempt_id = str(provision_attempt_id)
        self.lookup_calls.append(attempt_id)
        if self.lookup_error is not None:
            raise self.lookup_error
        if attempt_id not in self.attempts:
            raise AdapterError("not found", code="not_found", status_code=404)
        return self.attempts[attempt_id]


class TestConcurrentProvisionClaims(_CascadeFlushMixin, TransactionTestCase):
    def test_identity_lock_allows_management_foreign_key_check(self):
        from netbox_nso_plugin.models import NSOInstance
        from netbox_nso_plugin.onboarding import _lock_provision_identity

        instance = NSOInstance.objects.create(name="claim-instance", adapter_instance_id="claim-instance")
        device = _device("claim-device")
        alias = "onboarding_foreign_key_probe"
        connections[alias] = connection.copy(alias=alias)
        try:
            with transaction.atomic():
                locked_device, conflict = _lock_provision_identity(device.pk, instance, "claim-device")
                self.assertEqual(locked_device, device)
                self.assertIsNone(conflict)
                with transaction.atomic(using=alias), connections[alias].cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '1s'")
                    cursor.execute(
                        f'SELECT id FROM "{NSOInstance._meta.db_table}" WHERE id = %s FOR KEY SHARE',
                        [instance.pk],
                    )
                    self.assertEqual(cursor.fetchone(), (instance.pk,))
        finally:
            connections[alias].close()
            del connections[alias]

    def test_competing_name_claim_returns_conflict_before_adapter_send(self):
        from netbox_nso_plugin.models import NSOInstance, NSOProvisionTombstone
        from netbox_nso_plugin.onboarding import onboard_candidate

        instance = NSOInstance.objects.create(name="claim-instance", adapter_instance_id="claim-instance")
        first = _device("claim device", ip="198.18.0.1/32")
        peer = _device("claim-device", ip="198.18.0.2/32")
        seam = _PeerProvisionClaim(
            device_id=peer.pk,
            instance_id=instance.adapter_instance_id,
            nso_name="claim-device",
        )

        with (
            connection.execute_wrapper(seam),
            patch("netbox_nso_plugin.adapter_client.provision_device") as provision,
        ):
            result = onboard_candidate(first, instance, ned_id="test-ned:test-ned")

        self.assertTrue(seam.fired)
        self.assertEqual(result["_http_status"], 409)
        self.assertEqual(result["error"]["code"], "conflict")
        self.assertEqual(
            result["error"]["detail"],
            {"provision_attempt_id": seam.peer_attempt_id, "job_id": "claim-job"},
        )
        provision.assert_not_called()
        self.assertEqual(
            NSOProvisionTombstone.objects.filter(
                nso_instance=instance.adapter_instance_id,
                nso_device_name="claim-device",
                state="open",
            ).count(),
            1,
        )


class TestProvisionClaimReconciliation(_CascadeFlushMixin, TransactionTestCase):
    def setUp(self):
        from netbox_nso_plugin.models import NSOInstance

        self.instance = NSOInstance.objects.create(
            name="claim-reconciliation",
            adapter_instance_id="claim-reconciliation",
        )

    def _commit_new_claim(self, device):
        from netbox_nso_plugin.onboarding import (
            _claim_provision_attempt,
            _lock_provision_identity,
            device_mgmt_addresses,
            normalize_nso_device_name,
        )

        nso_name = normalize_nso_device_name(device.name)
        primary_address, oob_address = device_mgmt_addresses(device)
        request_body = {
            "nso_instance": self.instance.adapter_instance_id,
            "netbox_device_id": device.pk,
            "device_name": nso_name,
            "address": primary_address or oob_address,
            "ned_id": "test-ned:test-ned",
            "authgroup": "network",
            "admin_state": "unlocked",
            "sync": True,
            "oob_ip": oob_address,
        }
        with transaction.atomic():
            locked_device, conflict = _lock_provision_identity(device.pk, self.instance, nso_name)
            self.assertEqual(locked_device, device)
            self.assertIsNone(conflict)
            tombstone, active_conflict, claim_was_new = _claim_provision_attempt(
                locked_device,
                self.instance,
                nso_name,
                request_body,
            )
            self.assertIsNone(active_conflict)
            self.assertTrue(claim_was_new)
        return tombstone

    def _create_management_conflict(self, device):
        from netbox_nso_plugin.models import NSODeviceManagement

        return NSODeviceManagement.objects.create(
            device=device,
            nso_instance=self.instance,
            nso_device_name=device.name,
            onboard_status="provisioning",
            onboard_job_id="conflicting-job",
        )

    @staticmethod
    def _result():
        return {"ok": False, "error": None, "provisioning": False, "job_id": None, "managed": False}

    def _submit_with_adapter(self, tombstone, adapter):
        from netbox_nso_plugin.onboarding import _submit_claimed_provision

        with (
            patch("netbox_nso_plugin.adapter_client.provision_device", adapter.provision_device),
            patch("netbox_nso_plugin.adapter_client.get_provision_attempt", adapter.get_provision_attempt),
        ):
            return _submit_claimed_provision(
                self.instance,
                tombstone,
                self._result(),
                claim_was_new=True,
                onboarded_at=timezone.now(),
            )

    def test_new_claim_is_committed_before_adapter_send(self):
        from netbox_nso_plugin.models import NSOProvisionTombstone
        from netbox_nso_plugin.onboarding import onboard_candidate

        device = _device("durable-new-claim", ip="198.18.0.14/32")
        alias = "onboarding_durability_probe"
        connections[alias] = connection.copy(alias=alias)

        def observe_claim(**request):
            tombstone = NSOProvisionTombstone.objects.using(alias).get(
                provision_attempt_id=request["provision_attempt_id"]
            )
            self.assertEqual(tombstone.state, "open")
            self.assertEqual(str(tombstone.provision_attempt_id), request["provision_attempt_id"])
            self.assertEqual(tombstone.canonical_request, request)
            return {"job_id": "durability-job", "status": "queued"}

        try:
            with patch("netbox_nso_plugin.adapter_client.provision_device", side_effect=observe_claim):
                result = onboard_candidate(device, self.instance, ned_id="test-ned:test-ned")
        finally:
            connections[alias].close()
            del connections[alias]

        self.assertTrue(result["ok"])
        self.assertEqual(result["job_id"], "durability-job")

    def test_new_claim_recovers_an_admission_rolled_back_by_a_reusing_caller(self):
        from netbox_nso_plugin.models import NSODeviceManagement, NSOProvisionTombstone
        from netbox_nso_plugin.onboarding import onboard_candidate

        class RollBackAdmission(Exception):
            pass

        device = _device("rolled-back-admission", ip="198.18.0.10/32")
        tombstone = self._commit_new_claim(device)
        adapter = _ProvisionAdapterFake()

        with (
            patch("netbox_nso_plugin.adapter_client.provision_device", adapter.provision_device),
            patch("netbox_nso_plugin.adapter_client.get_provision_attempt", adapter.get_provision_attempt),
            self.assertRaises(RollBackAdmission),
        ):
            with transaction.atomic():
                caller_b = Device.objects.get(pk=device.pk)
                response = onboard_candidate(caller_b, self.instance, ned_id="test-ned:test-ned")
                self.assertTrue(response["ok"])
                self.assertEqual(response["job_id"], "admitted-job")
                raise RollBackAdmission

        self.assertFalse(NSODeviceManagement.objects.filter(device=device).exists())
        response = self._submit_with_adapter(tombstone, adapter)

        self.assertFalse(response["ok"])
        recovered = NSOProvisionTombstone.objects.get(pk=tombstone.pk)
        self.assertEqual(recovered.state, "open")
        self.assertEqual(recovered.adapter_job_id, "admitted-job")
        self.assertEqual(adapter.lookup_calls, [str(tombstone.provision_attempt_id)])

    def test_identity_conflict_closes_a_new_claim_when_adapter_returns_404(self):
        device = _device("missing-conflict", ip="198.18.0.11/32")
        tombstone = self._commit_new_claim(device)
        self._create_management_conflict(device)
        adapter = _ProvisionAdapterFake()

        response = self._submit_with_adapter(tombstone, adapter)

        self.assertIn("already managed", response["error"].lower())
        tombstone.refresh_from_db()
        self.assertEqual(tombstone.state, "closed")
        self.assertEqual(adapter.lookup_calls, [str(tombstone.provision_attempt_id)])
        self.assertEqual(adapter.provision_calls, [])

    def test_identity_conflict_records_an_admitted_job_on_a_new_claim(self):
        device = _device("admitted-conflict", ip="198.18.0.12/32")
        tombstone = self._commit_new_claim(device)
        self._create_management_conflict(device)
        adapter = _ProvisionAdapterFake()
        adapter.attempts[str(tombstone.provision_attempt_id)] = {"job_id": "conflict-job", "status": "running"}

        response = self._submit_with_adapter(tombstone, adapter)

        self.assertIn("already managed", response["error"].lower())
        tombstone.refresh_from_db()
        self.assertEqual(tombstone.state, "open")
        self.assertEqual(tombstone.adapter_job_id, "conflict-job")
        self.assertEqual(adapter.lookup_calls, [str(tombstone.provision_attempt_id)])
        self.assertEqual(adapter.provision_calls, [])

    def test_identity_conflict_keeps_a_new_claim_open_when_evidence_is_unavailable(self):
        from netbox_nso_plugin.adapter_client import AdapterError

        device = _device("unavailable-conflict", ip="198.18.0.13/32")
        tombstone = self._commit_new_claim(device)
        self._create_management_conflict(device)
        adapter = _ProvisionAdapterFake()
        adapter.lookup_error = AdapterError("adapter unavailable", code="nso_unreachable")

        response = self._submit_with_adapter(tombstone, adapter)

        self.assertIn("already managed", response["error"].lower())
        tombstone.refresh_from_db()
        self.assertEqual(tombstone.state, "open")
        self.assertEqual(tombstone.adapter_job_id, "")
        self.assertEqual(adapter.lookup_calls, [str(tombstone.provision_attempt_id)])
        self.assertEqual(adapter.provision_calls, [])


class TestOnboardingDashboard(TestCase):
    @classmethod
    def setUpTestData(cls):
        from netbox_nso_plugin.models import NSOInstance

        cls.instance = NSOInstance.objects.create(name="onb", adapter_instance_id="onb")
        cls.ios = Platform.objects.create(name="IOS", slug="ios-onb")
        cls.viewer = get_user_model().objects.create_superuser(username="onb-viewer")

    def _build(self, nso_devices, user=None):
        from netbox_nso_plugin.onboarding import build_onboarding_dashboard

        with patch("netbox_nso_plugin.adapter_client.list_instance_devices", return_value=nso_devices):
            return build_onboarding_dashboard(self.instance, user or self.viewer)

    def test_tiles_show_only_devices_the_user_may_view(self):
        """Matching sees every device; the onboarded and candidate tiles keep only visible ones (#1709)."""
        from core.models import ObjectType
        from users.models import ObjectPermission

        from netbox_nso_plugin.models import NSOPlatformNedMapping

        NSOPlatformNedMapping.objects.create(platform=self.ios, ned_id="cisco-ios-cli-6.114")
        visible = _device("vis-cand", platform=self.ios, ip="10.1.2.1/24")
        _device("hid-cand", platform=self.ios, ip="10.1.2.2/24")
        hidden_onboarded = _device("hid-onb")
        user = get_user_model().objects.create_user(username="onb-constrained")
        permission = ObjectPermission.objects.create(
            name="onb-view-one", actions=["view"], constraints={"pk": visible.pk}
        )
        permission.object_types.add(ObjectType.objects.get_for_model(Device))
        permission.users.add(user)

        data = self._build([self._nso("nso-hid", nb_id=hidden_onboarded.id)], user)

        self.assertEqual([c["device"] for c in data["candidates"]], [visible])
        self.assertEqual(data["onboarded"], [])
        self.assertEqual(data["orphans"], [])

    def _nso(self, name, *, ned="cisco-ios-cli-6.114", address=None, nb_id=None, admin="unlocked"):
        return {
            "name": name,
            "ned_id": ned,
            "platform": "ios",
            "address": address,
            "admin_state": admin,
            "onboarded": nb_id is not None,
            "onboarded_netbox_device_id": nb_id,
        }

    def test_match_by_plugin_link(self):
        d = _device("rtr-link")
        data = self._build([self._nso("nso-rtr", nb_id=d.id)])
        self.assertEqual(len(data["onboarded"]), 1)
        self.assertEqual(data["onboarded"][0]["matched_by"], "link")
        self.assertEqual(data["onboarded"][0]["netbox_device"], d)

    def test_match_by_name(self):
        _device("rtr-name")
        data = self._build([self._nso("rtr-name")])
        self.assertEqual(data["onboarded"][0]["matched_by"], "name")

    def test_match_by_primary_ip(self):
        d = _device("rtr-ip", ip="10.9.9.9/32")  # noqa: F841
        data = self._build([self._nso("different-nso-name", address="10.9.9.9")])
        self.assertEqual(len(data["onboarded"]), 1)
        self.assertEqual(data["onboarded"][0]["matched_by"], "ip")

    def test_unmatched_is_orphan(self):
        data = self._build([self._nso("ghost", address="203.0.113.1")])
        self.assertEqual(len(data["orphans"]), 1)
        self.assertEqual(data["orphans"][0]["nso_name"], "ghost")

    def test_candidate_active_ip_mapped(self):
        from netbox_nso_plugin.models import NSOPlatformNedMapping

        _device("cand", platform=self.ios, ip="10.1.1.1/24")
        NSOPlatformNedMapping.objects.create(platform=self.ios, ned_id="cisco-ios-cli-6.114")
        data = self._build([])
        self.assertEqual(len(data["candidates"]), 1)
        c = data["candidates"][0]
        self.assertEqual(c["device"].name, "cand")
        self.assertEqual(c["ned_id"], "cisco-ios-cli-6.114")
        self.assertEqual(c["mgmt_ip"], "10.1.1.1")
        self.assertFalse(c["oob_only"])

    def test_candidate_requires_platform_mapping(self):
        """A device whose platform has NO NED mapping is NOT a candidate.

        The mapping filters to platforms we plausibly have a NED for (excludes
        servers etc.); the operator can still override the NED in the picker, and
        the mapped value is the pre-selected default.
        """
        from netbox_nso_plugin.models import NSOPlatformNedMapping

        _device("nomap", platform=self.ios, ip="10.1.1.2/24")
        # No mapping yet → not listed.
        self.assertEqual(len(self._build([])["candidates"]), 0)
        # Add the mapping → now listed with the mapped NED as the default.
        NSOPlatformNedMapping.objects.create(platform=self.ios, ned_id="cisco-ios-cli-6.114")
        data = self._build([])
        self.assertEqual(len(data["candidates"]), 1)
        self.assertEqual(data["candidates"][0]["ned_id"], "cisco-ios-cli-6.114")

    def test_not_candidate_when_inactive(self):
        from netbox_nso_plugin.models import NSOPlatformNedMapping

        _device("staged", status="staged", platform=self.ios, ip="10.1.1.3/24")
        NSOPlatformNedMapping.objects.create(platform=self.ios, ned_id="x")
        data = self._build([])
        self.assertEqual(len(data["candidates"]), 0)

    def test_not_candidate_when_no_mgmt_ip(self):
        """No primary AND no OOB → not a candidate (NSO needs some address to reach it)."""
        from netbox_nso_plugin.models import NSOPlatformNedMapping

        _device("noip", platform=self.ios)
        NSOPlatformNedMapping.objects.create(platform=self.ios, ned_id="x")
        data = self._build([])
        self.assertEqual(len(data["candidates"]), 0)

    def test_candidate_oob_only(self):
        """A freshly-deployed box with only an OOB IP (no primary yet) IS onboardable —
        it onboards over OOB, the same fallback the failover loop uses."""
        from netbox_nso_plugin.models import NSOPlatformNedMapping

        d = _device("oobonly", platform=self.ios)
        iface = Interface.objects.create(device=d, name="oob0", type="virtual")
        d.oob_ip = IPAddress.objects.create(address="192.0.2.50/24", assigned_object=iface)
        d.save()
        NSOPlatformNedMapping.objects.create(platform=self.ios, ned_id="cisco-ios-cli-6.114")
        data = self._build([])
        self.assertEqual(len(data["candidates"]), 1)
        c = data["candidates"][0]
        self.assertEqual(c["mgmt_ip"], "192.0.2.50")
        self.assertTrue(c["oob_only"])

    def test_onboarded_excluded_from_candidates(self):
        from netbox_nso_plugin.models import NSOPlatformNedMapping

        d = _device("both", platform=self.ios, ip="10.1.1.4/24")
        NSOPlatformNedMapping.objects.create(platform=self.ios, ned_id="x")
        data = self._build([self._nso("both", nb_id=d.id)])
        self.assertEqual(len(data["onboarded"]), 1)
        self.assertEqual(len(data["candidates"]), 0)

    def test_adapter_error_sets_error(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.onboarding import build_onboarding_dashboard

        with patch(
            "netbox_nso_plugin.adapter_client.list_instance_devices",
            side_effect=AdapterError("boom", code="nso_unreachable"),
        ):
            data = build_onboarding_dashboard(self.instance, self.viewer)
        self.assertIsNotNone(data["error"])
        self.assertEqual(data["onboarded"], [])


class TestOnboardCandidate(TestCase):
    """Tests for onboarding.onboard_candidate (the write action)."""

    @classmethod
    def setUpTestData(cls):
        from netbox_nso_plugin.models import NSOInstance

        cls.instance = NSOInstance.objects.create(name="onbX", adapter_instance_id="onbX")
        cls.ios = Platform.objects.create(name="IOS-X", slug="ios-x-onb")

    def _mapped_device(self, name, ip="10.5.5.5/24"):
        from netbox_nso_plugin.models import NSOPlatformNedMapping

        d = _device(name, platform=self.ios, ip=ip)
        NSOPlatformNedMapping.objects.get_or_create(platform=self.ios, defaults={"ned_id": "cisco-ios-cli-6.114"})
        return d

    def test_no_ned_and_no_mapping_errors(self):
        """No explicit NED and no platform mapping → asks the operator to pick a NED."""
        from netbox_nso_plugin.onboarding import onboard_candidate

        d = _device("noplat", ip="10.5.5.1/24")
        res = onboard_candidate(d, self.instance)
        self.assertFalse(res["ok"])
        self.assertIn("No NED selected", res["error"])

    # Onboarding is now async: provision_device ENQUEUES a job and returns {job_id, ...};
    # onboard_candidate creates the management row in 'provisioning' immediately (its
    # adapter-push signal gated) and the dashboard polls the job to completion.
    _QUEUED = {"job_id": "55", "nso_device_name": "x", "status": "queued"}

    def test_persists_provision_attempt_before_post(self):
        """The adapter sees an attempt only after its immutable request is durable."""
        from netbox_nso_plugin.models import NSOProvisionTombstone
        from netbox_nso_plugin.onboarding import onboard_candidate

        device = self._mapped_device("durable-provision")

        def admit(**request):
            tombstone = NSOProvisionTombstone.objects.get(provision_attempt_id=request["provision_attempt_id"])
            self.assertEqual(tombstone.state, "open")
            self.assertEqual(tombstone.netbox_device_id, device.pk)
            self.assertEqual(tombstone.nso_instance, self.instance.adapter_instance_id)
            self.assertEqual(tombstone.nso_device_name, "durable-provision")
            self.assertEqual(tombstone.canonical_request, request)
            self.assertEqual(tombstone.adapter_job_id, "")
            return self._QUEUED

        with patch("netbox_nso_plugin.adapter_client.provision_device", side_effect=admit) as provision:
            result = onboard_candidate(device, self.instance)

        self.assertTrue(result["ok"])
        provision.assert_called_once()
        tombstone = NSOProvisionTombstone.objects.get(netbox_device_id=device.pk)
        self.assertEqual(tombstone.adapter_job_id, "55")

    def test_retries_the_same_request_with_the_same_attempt(self):
        """A lost admission response resubmits the durable request unchanged."""
        from netbox_nso_plugin.models import NSOProvisionTombstone
        from netbox_nso_plugin.onboarding import onboard_candidate

        device = self._mapped_device("retry-provision")
        with patch(
            "netbox_nso_plugin.adapter_client.provision_device",
            side_effect=(RuntimeError("response lost"), self._QUEUED),
        ) as provision:
            first = onboard_candidate(device, self.instance)
            second = onboard_candidate(device, self.instance)

        self.assertFalse(first["ok"])
        self.assertTrue(second["ok"])
        first_request, second_request = (call.kwargs for call in provision.call_args_list)
        self.assertEqual(first_request, second_request)
        self.assertEqual(NSOProvisionTombstone.objects.filter(netbox_device_id=device.pk).count(), 1)

    def test_changed_retry_is_refused_while_the_original_attempt_is_open(self):
        """A changed retry cannot create a second claim for the same device."""
        from netbox_nso_plugin.models import NSOProvisionTombstone
        from netbox_nso_plugin.onboarding import onboard_candidate

        device = self._mapped_device("changed-retry-provision")
        with patch(
            "netbox_nso_plugin.adapter_client.provision_device",
            side_effect=RuntimeError("response lost"),
        ) as provision:
            first = onboard_candidate(device, self.instance)
            second = onboard_candidate(device, self.instance, ned_id="test-ned:test-ned")

        self.assertFalse(first["ok"])
        self.assertFalse(second["ok"])
        self.assertEqual(second["_http_status"], 409)
        self.assertEqual(second["error"]["code"], "conflict")
        provision.assert_called_once()
        self.assertEqual(NSOProvisionTombstone.objects.filter(netbox_device_id=device.pk).count(), 1)

    def test_definite_adapter_rejection_releases_claim_for_corrected_retry(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.models import NSOProvisionTombstone
        from netbox_nso_plugin.onboarding import onboard_candidate

        device = self._mapped_device("rejected-provision-retry")
        rejection = AdapterError("Unsupported NED", code="invalid_ned", status_code=422)
        unknown_attempt = AdapterError("not found", code="not_found", status_code=404)
        with (
            patch(
                "netbox_nso_plugin.adapter_client.provision_device",
                side_effect=(rejection, self._QUEUED),
            ) as provision,
            patch("netbox_nso_plugin.adapter_client.get_provision_attempt", side_effect=unknown_attempt),
        ):
            first = onboard_candidate(device, self.instance, ned_id="invalid-ned")
            second = onboard_candidate(device, self.instance, ned_id="valid-ned")

        self.assertFalse(first["ok"])
        self.assertTrue(second["ok"])
        self.assertEqual(provision.call_count, 2)
        attempts = list(NSOProvisionTombstone.objects.filter(netbox_device_id=device.pk).order_by("created_at"))
        self.assertEqual([attempt.state for attempt in attempts], ["closed", "open"])
        self.assertEqual([attempt.attempt_sequence for attempt in attempts], [1, 2])
        self.assertIsNotNone(attempts[0].closed_at)
        self.assertNotEqual(attempts[0].provision_attempt_id, attempts[1].provision_attempt_id)

    def test_new_auth_rejection_keeps_claim_when_evidence_uses_the_same_bad_credentials(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.models import NSOProvisionTombstone
        from netbox_nso_plugin.onboarding import onboard_candidate

        device = self._mapped_device("auth-rejection-retry")
        rejection = AdapterError("Authentication failed", code="unauthorized", status_code=401)
        with (
            patch(
                "netbox_nso_plugin.adapter_client.provision_device",
                side_effect=(rejection, self._QUEUED),
            ) as provision,
            patch(
                "netbox_nso_plugin.adapter_client.get_provision_attempt",
                side_effect=AdapterError("Authentication failed", code="unauthorized", status_code=401),
            ),
        ):
            first = onboard_candidate(device, self.instance, ned_id="first-ned")
            second = onboard_candidate(device, self.instance, ned_id="corrected-ned")

        self.assertFalse(first["ok"])
        self.assertFalse(second["ok"])
        self.assertEqual(second["_http_status"], 409)
        self.assertEqual(provision.call_count, 1)
        attempts = list(NSOProvisionTombstone.objects.filter(netbox_device_id=device.pk).order_by("created_at"))
        self.assertEqual([attempt.state for attempt in attempts], ["open"])

    def test_later_rejection_preserves_an_attempt_the_adapter_already_admitted(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.models import NSOProvisionTombstone
        from netbox_nso_plugin.onboarding import onboard_candidate

        device = self._mapped_device("admitted-before-rejection")
        response_lost = AdapterError("response lost", code="transport_error")
        rejection = AdapterError("Authentication failed", code="unauthorized", status_code=401)
        admitted = {
            "provision_attempt_id": None,
            "job_id": "77",
            "status": "running",
            "error": None,
            "result": None,
        }

        def lookup(provision_attempt_id):
            return {**admitted, "provision_attempt_id": str(provision_attempt_id)}

        with (
            patch(
                "netbox_nso_plugin.adapter_client.provision_device",
                side_effect=(response_lost, rejection, self._QUEUED),
            ) as provision,
            patch("netbox_nso_plugin.adapter_client.get_provision_attempt", side_effect=lookup),
        ):
            first = onboard_candidate(device, self.instance, ned_id="first-ned")
            second = onboard_candidate(device, self.instance, ned_id="first-ned")
            changed = onboard_candidate(device, self.instance, ned_id="changed-ned")

        self.assertFalse(first["ok"])
        self.assertFalse(second["ok"])
        self.assertFalse(changed["ok"])
        self.assertEqual(changed["_http_status"], 409)
        self.assertEqual(provision.call_count, 2)
        attempt = NSOProvisionTombstone.objects.get(netbox_device_id=device.pk)
        self.assertEqual(attempt.state, "open")

    def test_submit_claimed_provision_closes_a_definitely_rejected_attempt(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.models import NSODeviceManagement, NSOProvisionTombstone
        from netbox_nso_plugin.onboarding import _submit_claimed_provision

        device = self._mapped_device("direct-refusal")
        attempt = NSOProvisionTombstone.objects.create(
            netbox_device_id=device.pk,
            nso_instance=self.instance.adapter_instance_id,
            nso_device_name=device.name,
            canonical_request={},
        )
        attempt.canonical_request = {
            "nso_instance": self.instance.adapter_instance_id,
            "device_name": device.name,
            "address": "198.18.0.1",
            "ned_id": "invalid-ned",
            "authgroup": "network",
            "admin_state": "unlocked",
            "sync": True,
            "oob_ip": None,
            "provision_attempt_id": str(attempt.provision_attempt_id),
        }
        attempt.save(update_fields=["canonical_request"])
        result = {"ok": False, "error": None, "provisioning": False, "job_id": None, "managed": False}
        with (
            patch(
                "netbox_nso_plugin.adapter_client.provision_device",
                side_effect=AdapterError("Unsupported NED", code="invalid_ned", status_code=422),
            ) as provision,
            patch(
                "netbox_nso_plugin.adapter_client.get_provision_attempt",
                side_effect=AdapterError("not found", code="not_found", status_code=404),
            ),
        ):
            response = _submit_claimed_provision(
                self.instance, attempt, result, claim_was_new=True, onboarded_at=timezone.now()
            )

        self.assertFalse(response["ok"])
        self.assertIn("Provisioning request failed", response["error"])
        provision.assert_called_once_with(**attempt.canonical_request)
        attempt.refresh_from_db()
        self.assertEqual(attempt.state, "closed")
        self.assertIsNotNone(attempt.closed_at)
        self.assertFalse(NSODeviceManagement.objects.filter(device=device).exists())

    def test_adapter_conflict_preserves_the_running_job(self):
        """An adapter conflict remains a 409 envelope with its recovery job id."""
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.models import NSOProvisionTombstone
        from netbox_nso_plugin.onboarding import onboard_candidate

        device = self._mapped_device("adapter-conflict-provision")
        conflict = AdapterError(
            "job running",
            code="conflict",
            detail={"job_id": 73},
            status_code=409,
        )
        with (
            patch("netbox_nso_plugin.adapter_client.provision_device", side_effect=conflict),
            patch("netbox_nso_plugin.adapter_client.get_provision_attempt", return_value={"job_id": "73"}),
        ):
            result = onboard_candidate(device, self.instance)

        self.assertFalse(result["ok"])
        self.assertEqual(result["_http_status"], 409)
        self.assertEqual(result["error"]["detail"]["job_id"], 73)
        attempt = NSOProvisionTombstone.objects.get(netbox_device_id=device.pk)
        self.assertEqual(attempt.state, "open")
        self.assertEqual(attempt.adapter_job_id, "73")

    def test_no_mapping_but_explicit_ned_onboards(self):
        """No mapping is fine when an explicit ned_id is given (override / no mapping)."""
        from netbox_nso_plugin.models import NSODeviceManagement, NSOIntentRevision, NSOPlatformNedMapping
        from netbox_nso_plugin.onboarding import onboard_candidate

        d = _device("nomap2", platform=self.ios, ip="10.5.5.2/24")
        NSOPlatformNedMapping.objects.filter(platform=self.ios).delete()
        with patch("netbox_nso_plugin.adapter_client.provision_device", return_value=self._QUEUED) as prov:
            res = onboard_candidate(d, self.instance, ned_id="cisco-iosxr-cli-7.55:cisco-iosxr-cli-7.55")
        self.assertTrue(res["ok"])
        self.assertTrue(res["provisioning"])
        self.assertTrue(NSODeviceManagement.objects.filter(device=d, onboard_status="provisioning").exists())
        self.assertEqual(prov.call_args.kwargs["ned_id"], "cisco-iosxr-cli-7.55:cisco-iosxr-cli-7.55")
        # Onboarding learns the platform→NED mapping (so future same-platform
        # devices become candidates); the chosen NED is recorded.
        self.assertTrue(res.get("mapping_created"))
        m = NSOPlatformNedMapping.objects.get(platform=self.ios)
        self.assertEqual(m.ned_id, "cisco-iosxr-cli-7.55:cisco-iosxr-cli-7.55")
        revision = NSOIntentRevision.objects.get(device=d, scope="interface")
        # The management create is verified first. The subsequent legacy platform-mapping
        # create advances the scope again until that input is converted.
        self.assertIsNotNone(revision.verified_revision)
        self.assertTrue(revision.verified_fingerprint)

    def test_tracking_row_create_failure_reports_job_for_recovery(self):
        """If the tracking-row create fails AFTER the adapter provision job is enqueued, surface
        the ghost-onboard (error names the job id) instead of raising — NSO is already building
        the node, so the operator needs the job id to recover (a bare create would 'ghost' it)."""
        from netbox_nso_plugin.models import NSODeviceManagement
        from netbox_nso_plugin.onboarding import onboard_candidate

        d = self._mapped_device("ghost-rtr")
        with (
            patch("netbox_nso_plugin.adapter_client.provision_device", return_value=self._QUEUED) as prov,
            patch("netbox_nso_plugin.management_lifecycle.save_management", side_effect=Exception("db down")),
        ):
            res = onboard_candidate(d, self.instance)  # must NOT raise
        prov.assert_called_once()  # the provision job WAS enqueued
        self.assertFalse(res["ok"])
        self.assertEqual(res["job_id"], "55")
        self.assertIn("55", res["error"] or "")  # job id surfaced for recovery
        self.assertFalse(NSODeviceManagement.objects.filter(device=d).exists())

    def test_onboard_does_not_override_existing_mapping(self):
        """If a platform mapping already exists, onboarding leaves it (no-op)."""
        from netbox_nso_plugin.models import NSOPlatformNedMapping
        from netbox_nso_plugin.onboarding import onboard_candidate

        d = self._mapped_device("keepmap-rtr")
        existing = NSOPlatformNedMapping.objects.get(platform=self.ios).ned_id
        with patch("netbox_nso_plugin.adapter_client.provision_device", return_value=self._QUEUED):
            res = onboard_candidate(d, self.instance, ned_id="cisco-iosxr-cli-7.55:cisco-iosxr-cli-7.55")
        self.assertTrue(res["ok"])
        self.assertFalse(res.get("mapping_created"))
        self.assertEqual(NSOPlatformNedMapping.objects.get(platform=self.ios).ned_id, existing)

    def test_explicit_ned_overrides_mapping(self):
        """An explicit ned_id wins over the platform mapping default."""
        from netbox_nso_plugin.onboarding import onboard_candidate

        d = self._mapped_device("override-rtr")
        with patch("netbox_nso_plugin.adapter_client.provision_device", return_value=self._QUEUED) as prov:
            res = onboard_candidate(d, self.instance, ned_id="test-ned:test-ned")
        self.assertTrue(res["ok"])
        self.assertEqual(prov.call_args.kwargs["ned_id"], "test-ned:test-ned")

    def test_no_mgmt_ip_errors(self):
        """No primary AND no OOB → cannot onboard (no address to reach the device)."""
        from netbox_nso_plugin.models import NSOPlatformNedMapping
        from netbox_nso_plugin.onboarding import onboard_candidate

        d = _device("noip2", platform=self.ios)
        NSOPlatformNedMapping.objects.get_or_create(platform=self.ios, defaults={"ned_id": "x"})
        res = onboard_candidate(d, self.instance)
        self.assertFalse(res["ok"])
        self.assertIn("OOB", res["error"])

    def test_onboard_oob_only_uses_oob_as_address(self):
        """An OOB-only box onboards over its OOB address (address=OOB) — the same fallback
        the failover loop uses — instead of being blocked for lack of a primary."""
        from netbox_nso_plugin.models import NSOPlatformNedMapping
        from netbox_nso_plugin.onboarding import onboard_candidate

        d = _device("oob-only-rtr", platform=self.ios)
        NSOPlatformNedMapping.objects.get_or_create(platform=self.ios, defaults={"ned_id": "cisco-ios-cli-6.114"})
        iface = Interface.objects.create(device=d, name="oob0", type="virtual")
        d.oob_ip = IPAddress.objects.create(address="192.0.2.7/24", assigned_object=iface)
        d.save()
        with patch("netbox_nso_plugin.adapter_client.provision_device", return_value=self._QUEUED) as prov:
            res = onboard_candidate(d, self.instance)
        self.assertTrue(res["ok"])
        self.assertEqual(prov.call_args.kwargs["address"], "192.0.2.7")  # onboarded over OOB

    def test_onboard_prefers_primary_address_when_present(self):
        """With both, the primary is the provision address and OOB rides as the fallback."""
        from netbox_nso_plugin.onboarding import onboard_candidate

        d = self._mapped_device("both-rtr", ip="10.5.5.30/24")
        iface = Interface.objects.filter(device=d).first()
        d.oob_ip = IPAddress.objects.create(address="192.0.2.8/24", assigned_object=iface)
        d.save()
        with patch("netbox_nso_plugin.adapter_client.provision_device", return_value=self._QUEUED) as prov:
            res = onboard_candidate(d, self.instance)
        self.assertTrue(res["ok"])
        self.assertEqual(prov.call_args.kwargs["address"], "10.5.5.30")  # primary
        self.assertEqual(prov.call_args.kwargs["oob_ip"], "192.0.2.8")  # OOB fallback

    def test_onboard_passes_oob_ip(self):
        """A device with an OOB IP forwards it to provision_device (the failover fallback,
        so a fresh box only reachable on OOB is still onboardable)."""
        from netbox_nso_plugin.onboarding import onboard_candidate

        d = self._mapped_device("oob-rtr", ip="10.5.5.20/24")
        iface = Interface.objects.filter(device=d).first()
        oob = IPAddress.objects.create(address="192.0.2.9/24", assigned_object=iface)
        d.oob_ip = oob
        d.save()
        with patch("netbox_nso_plugin.adapter_client.provision_device", return_value=self._QUEUED) as prov:
            res = onboard_candidate(d, self.instance)
        self.assertTrue(res["ok"])
        self.assertEqual(prov.call_args.kwargs["oob_ip"], "192.0.2.9")  # /24 stripped → host only

    def test_onboard_oob_ip_none_when_unset(self):
        """A device with no OOB IP forwards oob_ip=None (no fallback) — never blocks onboard."""
        from netbox_nso_plugin.onboarding import onboard_candidate

        d = self._mapped_device("nooob-rtr", ip="10.5.5.21/24")
        with patch("netbox_nso_plugin.adapter_client.provision_device", return_value=self._QUEUED) as prov:
            res = onboard_candidate(d, self.instance)
        self.assertTrue(res["ok"])
        self.assertIsNone(prov.call_args.kwargs["oob_ip"])

    def test_success_creates_provisioning_row_that_owes_no_link(self):
        """Enqueue → row created in 'provisioning' with the job id; it owes no link until the job completes."""
        from netbox_nso_plugin.models import NSODeviceManagement, NSOProvisionTombstone
        from netbox_nso_plugin.onboarding import onboard_candidate

        d = self._mapped_device("good-rtr")
        with patch(
            "netbox_nso_plugin.adapter_client.provision_device",
            return_value={"job_id": "77", "nso_device_name": "good-rtr", "status": "queued"},
        ) as prov:
            res = onboard_candidate(d, self.instance)
        self.assertTrue(res["ok"] and res["provisioning"])
        self.assertEqual(res["job_id"], "77")
        mgmt = NSODeviceManagement.objects.get(device=d)
        self.assertEqual(mgmt.onboard_status, "provisioning")
        self.assertEqual(mgmt.onboard_job_id, "77")
        self.assertIsNone(mgmt.adapter_device_id)
        self.assertFalse(mgmt.link_owed)
        self.assertFalse(mgmt.link_ready)
        tombstone = NSOProvisionTombstone.objects.get(netbox_device_id=d.pk)
        self.assertEqual(mgmt.provision_attempt_id, tombstone.provision_attempt_id)
        prov.assert_called_once()
        _, kw = prov.call_args
        self.assertEqual(kw["ned_id"], "cisco-ios-cli-6.114")
        self.assertEqual(kw["authgroup"], "network")
        self.assertEqual(kw["netbox_device_id"], d.pk)
        self.assertEqual(kw["link_seq"], tombstone.link_seq)
        self.assertEqual(tombstone.canonical_request["link_seq"], tombstone.link_seq)
        self.assertEqual(tombstone.canonical_request["netbox_device_id"], d.pk)

    def test_no_job_id_no_management(self):
        """If the adapter returns no job id (enqueue failed) → error and no row created."""
        from netbox_nso_plugin.models import NSODeviceManagement
        from netbox_nso_plugin.onboarding import onboard_candidate

        d = self._mapped_device("bad-rtr")
        with patch("netbox_nso_plugin.adapter_client.provision_device", return_value={"status": "error"}):
            res = onboard_candidate(d, self.instance)
        self.assertFalse(res["ok"])
        self.assertIn("job id", res["error"])
        self.assertFalse(NSODeviceManagement.objects.filter(device=d).exists())

    def test_already_managed_errors(self):
        from netbox_nso_plugin.models import NSODeviceManagement
        from netbox_nso_plugin.onboarding import onboard_candidate

        d = self._mapped_device("dup-rtr")
        NSODeviceManagement.objects.create(device=d, nso_instance=self.instance, nso_device_name=d.name)
        res = onboard_candidate(d, self.instance)
        self.assertFalse(res["ok"])
        self.assertIn("already managed", res["error"].lower())


class TestAdvanceProvisioning(TestCase):
    """The UI poll must reach a verdict, and must say when the poll itself failed."""

    @classmethod
    def setUpTestData(cls):
        from netbox_nso_plugin.models import NSOInstance

        cls.instance = NSOInstance.objects.create(name="advP", adapter_instance_id="advP")

    def _provisioning(self, tag, *, job_id="99", attempt_job_id="99", with_attempt=True):
        from netbox_nso_plugin.models import NSODeviceManagement

        device = _device(tag)
        mgmt = NSODeviceManagement.objects.create(
            device=device,
            nso_instance=self.instance,
            nso_device_name=tag,
            onboard_status="provisioning",
            onboard_job_id=job_id,
        )
        if not with_attempt:
            return mgmt, None
        return mgmt, open_provision_attempt(mgmt, job_id=attempt_job_id)

    def test_a_row_with_no_provision_attempt_is_terminated(self):
        """Nothing can ever complete this row, so it must not report 'provisioning' forever."""
        from netbox_nso_plugin.onboarding import advance_provisioning

        mgmt, _none = self._provisioning("adv-noattempt", with_attempt=False)

        result = advance_provisioning(mgmt)

        self.assertEqual(result["status"], "provision_failed")
        self.assertTrue(result["error"])
        mgmt.refresh_from_db()
        self.assertEqual(mgmt.onboard_status, "provision_failed")

    def test_an_attempt_whose_job_id_was_never_admitted_is_still_swept(self):
        """A rolled-back job-id update must not hide the attempt from its own poll."""
        from netbox_nso_plugin.onboarding import advance_provisioning

        mgmt, tombstone = self._provisioning("adv-nojobid", attempt_job_id="")
        evidence = {
            "status": "succeeded",
            "job_id": 99,
            "result": {"ok": True, "steps": [{"name": "sync", "ok": True}]},
        }

        with patch("netbox_nso_plugin.adapter_client.get_provision_attempt", return_value=evidence) as poll:
            result = advance_provisioning(mgmt)

        poll.assert_called_once_with(tombstone.provision_attempt_id)
        self.assertEqual(result["status"], "ready")
        mgmt.refresh_from_db()
        self.assertEqual(mgmt.onboard_status, "")
        self.assertTrue(mgmt.link_owed)

    def test_a_transient_poll_failure_is_reported_as_a_poll_error(self):
        """The dashboard must tell 'still running' apart from 'the poll itself failed'."""
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.onboarding import advance_provisioning

        mgmt, _tombstone = self._provisioning("adv-blip")

        with patch(
            "netbox_nso_plugin.adapter_client.get_provision_attempt",
            side_effect=AdapterError("adapter down", code="nso_unreachable"),
        ):
            result = advance_provisioning(mgmt)

        self.assertEqual(result["status"], "provisioning")
        self.assertEqual(result["poll_error"], "The NSO adapter request failed. See the server log.")
        mgmt.refresh_from_db()
        self.assertEqual(mgmt.onboard_status, "provisioning")

    def test_a_deleted_management_row_does_not_raise_out_of_the_poll(self):
        """A concurrent delete must not escape from the JSON poll view."""
        from netbox_nso_plugin.models import NSODeviceManagement
        from netbox_nso_plugin.onboarding import advance_provisioning

        mgmt, _tombstone = self._provisioning("adv-deleted")
        NSODeviceManagement.objects.filter(pk=mgmt.pk).delete()

        with patch("netbox_nso_plugin.adapter_client.get_provision_attempt", return_value={"status": "running"}):
            result = advance_provisioning(mgmt)

        self.assertEqual(result["status"], "deleted")


class TestManageExisting(TestCase):
    """Tests for onboarding.manage_existing (quick-manage of an external device)."""

    @classmethod
    def setUpTestData(cls):
        from netbox_nso_plugin.models import NSOInstance

        cls.instance = NSOInstance.objects.create(name="mgX", adapter_instance_id="mgX")

    def test_creates_management_no_provision(self):
        """Creating a management row for an already-in-NSO device does not provision."""
        from netbox_nso_plugin.models import NSODeviceManagement, NSOIntentRevision
        from netbox_nso_plugin.onboarding import manage_existing

        d = _device("ext-rtr", ip="10.7.7.7/24")
        with patch("netbox_nso_plugin.adapter_client.provision_device") as prov:
            res = manage_existing(d, self.instance, "ext-rtr-nso")
        self.assertTrue(res["ok"])
        prov.assert_not_called()
        mgmt = NSODeviceManagement.objects.get(device=d)
        self.assertEqual(mgmt.nso_device_name, "ext-rtr-nso")
        revision = NSOIntentRevision.objects.get(device=d, scope="interface")
        self.assertEqual(revision.verified_revision, revision.revision)
        self.assertTrue(revision.verified_fingerprint)

    def test_already_managed_errors(self):
        from netbox_nso_plugin.models import NSODeviceManagement
        from netbox_nso_plugin.onboarding import manage_existing

        d = _device("ext-dup", ip="10.7.7.8/24")
        NSODeviceManagement.objects.create(device=d, nso_instance=self.instance, nso_device_name="x")
        res = manage_existing(d, self.instance, "x")
        self.assertFalse(res["ok"])
        self.assertIn("already managed", res["error"].lower())

    def test_missing_name_errors(self):
        from netbox_nso_plugin.onboarding import manage_existing

        d = _device("ext-noname", ip="10.7.7.9/24")
        res = manage_existing(d, self.instance, "")
        self.assertFalse(res["ok"])


class TestIpHost(SimpleTestCase):
    """Pure-logic tests for onboarding._ip_host (no DB) — both NetBox IPAddress shapes."""

    def test_none_returns_none(self):
        from netbox_nso_plugin.onboarding import _ip_host

        self.assertIsNone(_ip_host(None))

    def test_db_loaded_ipnetwork_returns_host(self):
        """DB-loaded IPAddress: ``.address`` is a netaddr IPNetwork → host via ``.ip``."""
        from netbox_nso_plugin.onboarding import _ip_host

        self.assertEqual(_ip_host(SimpleNamespace(address=IPNetwork("10.0.0.1/32"))), "10.0.0.1")

    def test_raw_string_address_returns_host(self):
        """In-memory/unsaved IPAddress: ``.address`` is the raw 'x/yy' string → split host."""
        from netbox_nso_plugin.onboarding import _ip_host

        self.assertEqual(_ip_host(SimpleNamespace(address="172.16.0.5/24")), "172.16.0.5")

    def test_ipv6_host(self):
        from netbox_nso_plugin.onboarding import _ip_host

        self.assertEqual(_ip_host(SimpleNamespace(address=IPNetwork("2001:db8::1/64"))), "2001:db8::1")


class TestNormalizeNsoName(TestCase):
    def test_keeps_valid_names(self):
        from netbox_nso_plugin.onboarding import normalize_nso_device_name

        assert normalize_nso_device_name("core-rtr-01") == "core-rtr-01"
        assert normalize_nso_device_name("rtr01.lab.example.net") == "rtr01.lab.example.net"

    def test_replaces_invalid_runs(self):
        from netbox_nso_plugin.onboarding import normalize_nso_device_name

        assert normalize_nso_device_name("core rtr 01") == "core-rtr-01"
        assert normalize_nso_device_name("a/b c:d") == "a-b-c-d"

    def test_trims_separators_and_empty_fallback(self):
        from netbox_nso_plugin.onboarding import normalize_nso_device_name

        assert normalize_nso_device_name("  .rtr.  ") == "rtr"
        assert normalize_nso_device_name("  ///  ") == "device"


class TestOnboardNameNormalization(TestCase):
    @classmethod
    def setUpTestData(cls):
        from netbox_nso_plugin.models import NSOInstance, NSOPlatformNedMapping

        cls.instance = NSOInstance.objects.create(name="onbN", adapter_instance_id="onbN")
        cls.plat = Platform.objects.create(name="IOS-N", slug="ios-n-onb")
        NSOPlatformNedMapping.objects.create(platform=cls.plat, ned_id="cisco-ios-cli-6.114")

    def test_onboard_normalizes_device_name(self):
        from netbox_nso_plugin.models import NSODeviceManagement
        from netbox_nso_plugin.onboarding import onboard_candidate

        d = _device("edge rtr 5", platform=self.plat, ip="10.6.6.6/24")
        with patch(
            "netbox_nso_plugin.adapter_client.provision_device",
            return_value={"job_id": "5", "nso_device_name": "edge-rtr-5", "status": "queued"},
        ) as prov:
            res = onboard_candidate(d, self.instance)
        assert res["ok"]
        _, kw = prov.call_args
        assert kw["device_name"] == "edge-rtr-5"  # spaces normalized
        mgmt = NSODeviceManagement.objects.get(device=d)
        assert mgmt.nso_device_name == "edge-rtr-5"

    def test_onboard_name_collision_blocked(self):
        from netbox_nso_plugin.models import NSODeviceManagement
        from netbox_nso_plugin.onboarding import onboard_candidate

        other = _device("taken", platform=self.plat, ip="10.6.6.1/24")
        NSODeviceManagement.objects.create(device=other, nso_instance=self.instance, nso_device_name="edge-1")
        d = _device("edge 1", platform=self.plat, ip="10.6.6.2/24")  # normalizes to edge-1
        res = onboard_candidate(d, self.instance)
        assert res["ok"] is False
        assert "already used" in res["error"]


class TestDeviceMgmtAddresses(TestCase):
    """device_mgmt_addresses — the single resolver shared by onboarding + the failover
    scope push (signals), so the provision address and the failover-probed addresses can
    never diverge."""

    def test_resolves_primary_and_oob_host_strings(self):
        from netbox_nso_plugin.onboarding import device_mgmt_addresses

        d = _device("res-rtr", ip="10.9.9.9/24")
        iface = Interface.objects.filter(device=d).first()
        d.oob_ip = IPAddress.objects.create(address="192.0.2.99/24", assigned_object=iface)
        d.save()
        self.assertEqual(device_mgmt_addresses(d), ("10.9.9.9", "192.0.2.99"))

    def test_returns_none_when_absent(self):
        from netbox_nso_plugin.onboarding import device_mgmt_addresses

        d = _device("bare-rtr")
        self.assertEqual(device_mgmt_addresses(d), (None, None))

    def test_oob_only_resolves_primary_none(self):
        from netbox_nso_plugin.onboarding import device_mgmt_addresses

        d = _device("oob-res-rtr")
        iface = Interface.objects.create(device=d, name="oob0", type="virtual")
        d.oob_ip = IPAddress.objects.create(address="192.0.2.77/24", assigned_object=iface)
        d.save()
        self.assertEqual(device_mgmt_addresses(d), (None, "192.0.2.77"))
