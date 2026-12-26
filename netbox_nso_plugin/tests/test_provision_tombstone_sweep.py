# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""Provision tombstone completion at the real database seam."""

import threading
import time
from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from django.db import DatabaseError, close_old_connections, connection, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ._link_case import mark_link_served
from ._outbox_case import HeldRowLock, make_device, short_lock_timeout, system_job
from .mixins import _CascadeFlushMixin


def _in_second_connection(work) -> bool:
    """Run *work* on its own connection and report whether it completed unblocked."""
    observed = {}

    def probe():
        close_old_connections()
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '5s'")
                work()
            observed["free"] = True
        except DatabaseError:
            observed["free"] = False
        finally:
            close_old_connections()

    prober = threading.Thread(target=probe)
    prober.start()
    prober.join(timeout=30)
    assert not prober.is_alive(), "second-connection probe did not finish within 30 seconds"
    return observed["free"]


def _device_is_editable(device_pk) -> bool:
    """Report whether a foreign NetBox edit of the device row can proceed right now."""
    from dcim.models import Device

    return _in_second_connection(lambda: Device.objects.filter(pk=device_pk).update(description="foreign edit"))


def _device_intent_is_free(device_pk) -> bool:
    """Report whether a second connection can take the device intent lock right now."""
    from netbox_nso_plugin.apply_state import lock_device_intent_transaction

    return _in_second_connection(lambda: lock_device_intent_transaction(device_pk))


def _row_is_lockable(model, **filters) -> bool:
    """Report whether a second connection can take the row lock right now."""
    return _in_second_connection(lambda: list(model.objects.select_for_update().filter(**filters)))


class TestProvisionEvidenceValidation(SimpleTestCase):
    def test_terminal_evidence_rejects_an_unknown_status(self):
        from netbox_nso_plugin.provision_lifecycle import validate_provision_evidence

        with self.assertRaises(ValueError):
            validate_provision_evidence({"status": "suceeded"}, terminal_required=True)

    def test_success_evidence_requires_a_boolean_result(self):
        from netbox_nso_plugin.provision_lifecycle import validate_provision_evidence

        with self.assertRaises(ValueError):
            validate_provision_evidence(
                {"status": "succeeded", "result": {"ok": "false"}},
                terminal_required=True,
            )

    def test_terminal_evidence_rejects_an_invalid_adapter_device_id(self):
        from netbox_nso_plugin.provision_lifecycle import validate_provision_evidence

        for device_id in (True, 0, -1, "701"):
            with self.subTest(device_id=device_id), self.assertRaises(ValueError):
                validate_provision_evidence(
                    {"status": "succeeded", "result": {"ok": True, "device_id": device_id}},
                    terminal_required=True,
                )


class TestProvisionTombstoneSweep(TestCase):
    def test_fleet_sweep_reads_eligible_attempts_in_index_order(self):
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(sweep_provision_tombstones(), (0, 0))
        sweep_queries = [
            query["sql"]
            for query in queries
            if '"netbox_nso_plugin_nsoprovisiontombstone"' in query["sql"] and "ORDER BY" in query["sql"]
        ]
        self.assertEqual(len(sweep_queries), 1)
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL enable_seqscan = off")
            cursor.execute("SET LOCAL enable_bitmapscan = off")
            cursor.execute("EXPLAIN " + sweep_queries[0])
            plan = "\n".join(row[0] for row in cursor.fetchall())
        self.assertNotIn("Sort", plan)

    def _attempt(self, tag, *, with_management, state="terminal", provision_attempt_id=None, attempt_sequence=0):
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance, NSOProvisionTombstone

        device = make_device(tag)
        instance = NSOInstance.objects.create(name=f"{tag}-nso", adapter_instance_id=f"{tag}-nso")
        management = None
        if with_management:
            management = NSODeviceManagement.objects.create(
                device=device,
                nso_instance=instance,
                nso_device_name=f"{tag}-device",
                onboard_status="provisioning",
                onboard_job_id="71",
            )
        if provision_attempt_id is None:
            provision_attempt_id = uuid4()
        evidence = {
            "provision_attempt_id": str(provision_attempt_id),
            "status": "succeeded",
            "job_id": 71,
            "result": {"ok": True, "steps": [{"name": "create", "ok": True}]},
        }
        tombstone = NSOProvisionTombstone.objects.create(
            provision_attempt_id=provision_attempt_id,
            attempt_sequence=attempt_sequence,
            netbox_device_id=device.pk,
            nso_instance=instance.adapter_instance_id,
            nso_device_name=f"{tag}-device",
            canonical_request={"provision_attempt_id": evidence["provision_attempt_id"]},
            adapter_job_id="71",
            adapter_device_id=701,
            state=state,
            terminal_status="succeeded" if state != "open" else "",
            terminal_evidence=evidence if state != "open" else None,
        )
        return device, instance, management, tombstone

    def test_terminal_attempt_with_surviving_management_closes_without_offboarding(self):
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, management, tombstone = self._attempt("provision-survives", with_management=True)
        with patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard:
            checked, closed = sweep_provision_tombstones(tombstone.provision_attempt_id)

        management.refresh_from_db()
        tombstone.refresh_from_db()
        self.assertEqual((checked, closed), (1, 1))
        self.assertEqual(management.onboard_status, "")
        self.assertEqual(management.onboard_steps, [{"name": "create", "ok": True}])
        self.assertEqual(tombstone.state, "closed")
        self.assertIsNotNone(tombstone.closed_at)
        offboard.assert_not_called()

    def test_success_evidence_does_not_save_unrelated_management_fields(self):
        from netbox_nso_plugin.provision_lifecycle import _apply_terminal_evidence

        _device, _instance, management, tombstone = self._attempt(
            "provision-success-fields",
            with_management=True,
        )
        mark_link_served(management)
        requested = management.link_requested
        stored_name = management.nso_device_name
        management.nso_device_name = "stale-in-memory-name"

        _apply_terminal_evidence(management, tombstone)

        management.refresh_from_db()
        self.assertEqual(management.nso_device_name, stored_name)
        # Only the onboard_status change asks for the link.
        self.assertEqual(management.link_requested, requested + 1)
        self.assertTrue(management.link_owed)

    def test_failed_provision_logs_the_attempt_status_and_error_code(self):
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, management, tombstone = self._attempt("provision-failure-log", with_management=True)
        tombstone.terminal_status = "failed"
        tombstone.terminal_evidence = {
            "status": "failed",
            "error": {"code": "invalid_ned", "message": "private adapter detail"},
        }
        tombstone.save(update_fields=["terminal_status", "terminal_evidence"])

        with self.assertLogs("netbox_nso_plugin.provision_lifecycle", level="WARNING") as logs:
            self.assertEqual(sweep_provision_tombstones(tombstone.provision_attempt_id), (1, 1))

        management.refresh_from_db()
        self.assertEqual(management.onboard_status, "provision_failed")
        self.assertIn(str(tombstone.provision_attempt_id), logs.output[0])
        self.assertIn("failed", logs.output[0])
        self.assertIn("invalid_ned", logs.output[0])
        self.assertNotIn("private adapter detail", "\n".join(logs.output))

    def test_terminal_orphan_is_offboarded_and_closed(self):
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, tombstone = self._attempt("provision-orphan", with_management=False)
        with patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard:
            checked, closed = sweep_provision_tombstones(tombstone.provision_attempt_id)

        tombstone.refresh_from_db()
        self.assertEqual((checked, closed), (1, 1))
        self.assertEqual(tombstone.state, "closed")
        self.assertIsNotNone(tombstone.closed_at)
        offboard.assert_called_once_with(701)

    def test_terminal_orphan_preserves_a_newer_open_provision(self):
        from netbox_nso_plugin.models import NSOProvisionTombstone
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, old = self._attempt("provision-reonboard", with_management=False)
        newer = NSOProvisionTombstone.objects.create(
            netbox_device_id=old.netbox_device_id,
            nso_instance=old.nso_instance,
            nso_device_name=old.nso_device_name,
            canonical_request={},
        )

        with patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard:
            self.assertEqual(sweep_provision_tombstones(old.provision_attempt_id), (1, 0))

        old.refresh_from_db()
        newer.refresh_from_db()
        self.assertEqual(old.state, "terminal")
        self.assertTrue(old.offboard_error)
        self.assertEqual(newer.state, "open")
        offboard.assert_not_called()

    def test_newer_terminal_orphan_can_retire_before_older_attempt(self):
        from netbox_nso_plugin.models import NSOProvisionTombstone
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, old = self._attempt(
            "provision-terminal-successor", with_management=False, attempt_sequence=1
        )
        newer = NSOProvisionTombstone.objects.create(
            attempt_sequence=2,
            netbox_device_id=old.netbox_device_id,
            nso_instance=old.nso_instance,
            nso_device_name=old.nso_device_name,
            canonical_request={},
            adapter_device_id=702,
            state="terminal",
            terminal_status="succeeded",
            terminal_evidence={"status": "succeeded", "result": {"ok": True, "device_id": 702}},
        )

        with patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard:
            self.assertEqual(sweep_provision_tombstones(old.provision_attempt_id), (1, 0))
            self.assertEqual(sweep_provision_tombstones(newer.provision_attempt_id), (1, 1))
            self.assertEqual(sweep_provision_tombstones(old.provision_attempt_id), (1, 1))

        old.refresh_from_db()
        newer.refresh_from_db()
        self.assertEqual((old.state, newer.state), ("closed", "closed"))
        self.assertEqual([call.args[0] for call in offboard.call_args_list], [702, 701])

    def test_equal_timestamps_do_not_order_attempts_by_uuid(self):
        from netbox_nso_plugin.models import NSOProvisionTombstone
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, old = self._attempt(
            "provision-equal-timestamp",
            with_management=False,
            provision_attempt_id=UUID(int=2),
            attempt_sequence=1,
        )
        newer = NSOProvisionTombstone.objects.create(
            provision_attempt_id=UUID(int=1),
            attempt_sequence=2,
            netbox_device_id=old.netbox_device_id,
            nso_instance=old.nso_instance,
            nso_device_name=old.nso_device_name,
            canonical_request={},
            adapter_device_id=702,
            state="terminal",
            terminal_status="succeeded",
            terminal_evidence={"status": "succeeded", "result": {"ok": True, "device_id": 702}},
        )
        NSOProvisionTombstone.objects.filter(provision_attempt_id=newer.provision_attempt_id).update(
            created_at=old.created_at
        )

        with patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard:
            self.assertEqual(sweep_provision_tombstones(old.provision_attempt_id), (1, 0))
            self.assertEqual(sweep_provision_tombstones(newer.provision_attempt_id), (1, 1))
            self.assertEqual(sweep_provision_tombstones(old.provision_attempt_id), (1, 1))

        self.assertEqual([call.args[0] for call in offboard.call_args_list], [702, 701])

    def test_migration_orders_existing_attempts_with_distinct_timestamps(self):
        from django.apps import apps

        from netbox_nso_plugin.models import NSOProvisionTombstone
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, old = self._attempt("provision-existing", with_management=False)
        newer = NSOProvisionTombstone.objects.create(
            netbox_device_id=old.netbox_device_id,
            nso_instance=old.nso_instance,
            nso_device_name=old.nso_device_name,
            canonical_request={},
            adapter_device_id=702,
            state="terminal",
            terminal_status="succeeded",
            terminal_evidence={"status": "succeeded", "result": {"ok": True, "device_id": 702}},
        )
        NSOProvisionTombstone.objects.filter(pk=old.pk).update(created_at=old.created_at - timedelta(days=1))

        migration = import_module("netbox_nso_plugin.migrations.0028_nsoprovisiontombstone_attempt_sequence_and_more")
        migration.backfill_attempt_sequences(apps, SimpleNamespace(connection=connection))
        old.refresh_from_db()
        newer.refresh_from_db()
        self.assertEqual((old.attempt_sequence, newer.attempt_sequence), (1, 2))

        with patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard:
            self.assertEqual(sweep_provision_tombstones(old.provision_attempt_id), (1, 0))
            self.assertEqual(sweep_provision_tombstones(newer.provision_attempt_id), (1, 1))
            self.assertEqual(sweep_provision_tombstones(old.provision_attempt_id), (1, 1))
        self.assertEqual([call.args[0] for call in offboard.call_args_list], [702, 701])

    def test_migration_quarantines_attempts_with_ambiguous_timestamps(self):
        from django.apps import apps

        from netbox_nso_plugin.models import NSOProvisionTombstone
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, old = self._attempt("provision-ambiguous", with_management=False)
        tied = [
            NSOProvisionTombstone.objects.create(
                netbox_device_id=old.netbox_device_id,
                nso_instance=old.nso_instance,
                nso_device_name=old.nso_device_name,
                canonical_request={},
                state="terminal",
                terminal_status="failed",
                terminal_evidence={"status": "failed", "error": {"code": "provision_failed"}},
            )
            for _ in range(2)
        ]
        NSOProvisionTombstone.objects.filter(pk=old.pk).update(created_at=old.created_at - timedelta(days=1))
        NSOProvisionTombstone.objects.filter(pk=tied[1].pk).update(created_at=tied[0].created_at)

        migration = import_module("netbox_nso_plugin.migrations.0028_nsoprovisiontombstone_attempt_sequence_and_more")
        migration.backfill_attempt_sequences(apps, SimpleNamespace(connection=connection))
        old.refresh_from_db()
        for attempt in tied:
            attempt.refresh_from_db()
        self.assertEqual((old.attempt_sequence, *[attempt.attempt_sequence for attempt in tied]), (1, 0, 0))

        with patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard:
            self.assertEqual(sweep_provision_tombstones(old.provision_attempt_id), (1, 0))
        offboard.assert_not_called()

    def test_terminal_orphan_recovers_the_device_id_from_logical_identity(self):
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, tombstone = self._attempt(
            "provision-identity-recovery",
            with_management=False,
        )
        tombstone.adapter_device_id = None
        tombstone.save(update_fields=["adapter_device_id"])
        adapter_row = {
            "id": 702,
            "nso_instance": tombstone.nso_instance,
            "nso_device_name": tombstone.nso_device_name,
            "netbox_device_id": None,
        }

        with (
            patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[adapter_row]) as inventory,
            patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard,
        ):
            checked, closed = sweep_provision_tombstones(tombstone.provision_attempt_id)

        tombstone.refresh_from_db()
        self.assertEqual((checked, closed), (1, 1))
        self.assertEqual(tombstone.state, "closed")
        self.assertEqual(tombstone.adapter_device_id, 702)
        inventory.assert_called_once()
        offboard.assert_called_once_with(702)

    def test_fleet_sweep_reads_inventory_once_for_multiple_orphans(self):
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        tombstones = [self._attempt(f"provision-fleet-orphan-{index}", with_management=False)[3] for index in (1, 2)]
        for tombstone in tombstones:
            tombstone.adapter_device_id = None
            tombstone.save(update_fields=["adapter_device_id"])
        inventory_rows = [
            {
                "id": 700 + index,
                "nso_instance": tombstone.nso_instance,
                "nso_device_name": tombstone.nso_device_name,
                "netbox_device_id": tombstone.netbox_device_id,
            }
            for index, tombstone in enumerate(tombstones, start=1)
        ]

        with (
            patch("netbox_nso_plugin.adapter_client.list_devices", return_value=inventory_rows) as inventory,
            patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard,
        ):
            self.assertEqual(sweep_provision_tombstones(), (2, 2))

        inventory.assert_called_once()
        self.assertEqual({call.args[0] for call in offboard.call_args_list}, {701, 702})
        self.assertEqual(offboard.call_count, 2)
        for tombstone in tombstones:
            tombstone.refresh_from_db()
            self.assertEqual(tombstone.state, "closed")

    def test_fleet_sweep_does_not_repeat_a_failed_inventory_read(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        tombstones = [self._attempt(f"provision-inventory-error-{index}", with_management=False)[3] for index in (1, 2)]
        for tombstone in tombstones:
            tombstone.adapter_device_id = None
            tombstone.save(update_fields=["adapter_device_id"])

        with patch(
            "netbox_nso_plugin.adapter_client.list_devices",
            side_effect=AdapterError("inventory unavailable", code="transport_error"),
        ) as inventory:
            self.assertEqual(sweep_provision_tombstones(), (2, 0))

        inventory.assert_called_once()
        for tombstone in tombstones:
            tombstone.refresh_from_db()
            self.assertEqual(tombstone.state, "terminal")

    def test_failed_orphan_with_no_adapter_mapping_closes_as_already_absent(self):
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, tombstone = self._attempt(
            "provision-no-device",
            with_management=False,
        )
        tombstone.adapter_device_id = None
        tombstone.terminal_status = "failed"
        tombstone.terminal_evidence = {"status": "failed", "error": {"code": "connect_failed"}}
        tombstone.save(update_fields=["adapter_device_id", "terminal_status", "terminal_evidence"])

        with (
            patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[]) as inventory,
            patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard,
        ):
            checked, closed = sweep_provision_tombstones(tombstone.provision_attempt_id)

        tombstone.refresh_from_db()
        self.assertEqual((checked, closed), (1, 1))
        self.assertEqual(tombstone.state, "closed")
        inventory.assert_called_once()
        offboard.assert_not_called()

    def test_invalid_adapter_inventory_is_an_adapter_error(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, tombstone = self._attempt(
            "provision-invalid-inventory",
            with_management=False,
        )
        tombstone.adapter_device_id = None
        tombstone.save(update_fields=["adapter_device_id"])

        with (
            patch("netbox_nso_plugin.adapter_client.list_devices", return_value={"unexpected": "object"}),
            self.assertRaises(AdapterError) as caught,
        ):
            sweep_provision_tombstones(tombstone.provision_attempt_id)

        self.assertEqual(caught.exception.code, "invalid_response")

    def test_falsey_invalid_adapter_inventory_is_an_adapter_error(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, tombstone = self._attempt(
            "provision-falsey-inventory",
            with_management=False,
        )
        tombstone.adapter_device_id = None
        tombstone.save(update_fields=["adapter_device_id"])

        with (
            patch("netbox_nso_plugin.adapter_client.list_devices", return_value={}),
            self.assertRaises(AdapterError) as caught,
        ):
            sweep_provision_tombstones(tombstone.provision_attempt_id)

        self.assertEqual(caught.exception.code, "invalid_response")

    def test_invalid_adapter_inventory_entry_is_an_adapter_error(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, tombstone = self._attempt(
            "provision-invalid-inventory-entry",
            with_management=False,
        )
        tombstone.adapter_device_id = None
        tombstone.save(update_fields=["adapter_device_id"])

        with (
            patch("netbox_nso_plugin.adapter_client.list_devices", return_value=[None]),
            self.assertRaises(AdapterError) as caught,
        ):
            sweep_provision_tombstones(tombstone.provision_attempt_id)

        self.assertEqual(caught.exception.code, "invalid_response")

    def test_open_attempt_is_polled_by_attempt_identity_and_completed(self):
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, management, tombstone = self._attempt(
            "provision-open",
            with_management=True,
            state="open",
        )
        evidence = {
            "provision_attempt_id": str(tombstone.provision_attempt_id),
            "status": "succeeded",
            "job_id": 71,
            "result": {"ok": True, "device_id": 701, "steps": [{"name": "sync", "ok": True}]},
        }
        with (
            patch("netbox_nso_plugin.adapter_client.get_provision_attempt", return_value=evidence) as poll,
            patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard,
        ):
            checked, closed = sweep_provision_tombstones(tombstone.provision_attempt_id)

        management.refresh_from_db()
        tombstone.refresh_from_db()
        self.assertEqual((checked, closed), (1, 1))
        self.assertEqual(management.onboard_status, "")
        self.assertEqual(management.onboard_steps, [{"name": "sync", "ok": True}])
        self.assertEqual(tombstone.state, "closed")
        poll.assert_called_once_with(tombstone.provision_attempt_id)
        offboard.assert_not_called()

    def test_open_attempt_accepts_uppercase_uuid_evidence_and_completes(self):
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, management, tombstone = self._attempt(
            "provision-uppercase-attempt",
            with_management=True,
            state="open",
            provision_attempt_id=UUID("abcdefab-1234-4567-89ab-abcdefabcdef"),
        )
        evidence = {
            "provision_attempt_id": str(tombstone.provision_attempt_id).upper(),
            "status": "succeeded",
            "job_id": tombstone.adapter_job_id,
            "result": {"ok": True, "device_id": 701, "steps": [{"name": "sync", "ok": True}]},
        }
        self.assertNotEqual(evidence["provision_attempt_id"], str(tombstone.provision_attempt_id))
        with (
            patch("netbox_nso_plugin.adapter_client._request", return_value=evidence) as request,
            patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard,
        ):
            checked, closed = sweep_provision_tombstones(tombstone.provision_attempt_id)

        management.refresh_from_db()
        tombstone.refresh_from_db()
        self.assertEqual((checked, closed), (1, 1))
        self.assertEqual(management.onboard_status, "")
        self.assertEqual(management.onboard_steps, [{"name": "sync", "ok": True}])
        self.assertEqual(tombstone.state, "closed")
        self.assertEqual(tombstone.terminal_status, "succeeded")
        self.assertEqual(tombstone.terminal_evidence, evidence)
        request.assert_called_once_with(
            "GET",
            f"/api/v1/provision-attempts/{tombstone.provision_attempt_id}",
        )
        offboard.assert_not_called()

    def test_other_attempt_evidence_cannot_complete_the_addressed_tombstone(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, tombstone = self._attempt(
            "provision-mismatched-attempt",
            with_management=True,
            state="open",
        )
        evidence = {
            "provision_attempt_id": str(uuid4()),
            "status": "succeeded",
            "job_id": 71,
            "result": {"ok": True, "device_id": 702},
        }

        with (
            patch("netbox_nso_plugin.adapter_client._request", return_value=evidence),
            self.assertRaises(AdapterError) as caught,
        ):
            sweep_provision_tombstones(tombstone.provision_attempt_id)

        self.assertEqual(caught.exception.code, "invalid_response")
        tombstone.refresh_from_db()
        self.assertEqual(tombstone.state, "open")
        self.assertIsNone(tombstone.terminal_evidence)

    def test_malformed_open_attempt_evidence_is_an_adapter_error(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, tombstone = self._attempt(
            "provision-invalid-attempt",
            with_management=False,
            state="open",
        )

        with (
            patch("netbox_nso_plugin.adapter_client.get_provision_attempt", return_value={"status": []}),
            self.assertRaises(AdapterError) as caught,
        ):
            sweep_provision_tombstones(tombstone.provision_attempt_id)

        self.assertEqual(caught.exception.code, "invalid_response")

    def test_open_attempt_recovers_the_adapter_job_id_from_its_receipt(self):
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, tombstone = self._attempt(
            "provision-job-recovery",
            with_management=False,
            state="open",
        )
        tombstone.adapter_job_id = ""
        tombstone.save(update_fields=["adapter_job_id"])
        evidence = {
            "provision_attempt_id": str(tombstone.provision_attempt_id),
            "status": "running",
            "job_id": 73,
            "result": None,
            "error": None,
        }

        with patch("netbox_nso_plugin.adapter_client.get_provision_attempt", return_value=evidence):
            checked, closed = sweep_provision_tombstones(tombstone.provision_attempt_id)

        tombstone.refresh_from_db()
        self.assertEqual((checked, closed), (1, 0))
        self.assertEqual(tombstone.state, "open")
        self.assertEqual(tombstone.adapter_job_id, "73")

    def test_terminal_evidence_with_a_conflicting_job_id_is_an_adapter_error(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.provision_lifecycle import mark_provision_terminal

        _device, _instance, _management, tombstone = self._attempt(
            "provision-terminal-job-conflict",
            with_management=False,
            state="open",
        )
        evidence = {
            "provision_attempt_id": str(tombstone.provision_attempt_id),
            "status": "failed",
            "job_id": 72,
            "error": {"code": "provision_failed"},
        }

        with self.assertRaises(AdapterError) as caught:
            mark_provision_terminal(tombstone.provision_attempt_id, evidence)

        self.assertEqual(caught.exception.code, "invalid_response")
        tombstone.refresh_from_db()
        self.assertEqual(tombstone.state, "open")

    def test_failed_attempt_marks_surviving_management_failed(self):
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, management, tombstone = self._attempt("provision-failed", with_management=True)
        tombstone.terminal_status = "failed"
        tombstone.terminal_evidence = {
            "status": "failed",
            "error": {"code": "provision_failed"},
        }
        tombstone.save(update_fields=["terminal_status", "terminal_evidence"])

        with patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard:
            checked, closed = sweep_provision_tombstones(tombstone.provision_attempt_id)

        management.refresh_from_db()
        self.assertEqual((checked, closed), (1, 1))
        self.assertEqual(management.onboard_status, "provision_failed")
        self.assertEqual(
            management.onboard_error,
            "Provisioning failed. Delete this NSO management record and provision the device again. "
            "See the server log.",
        )
        self.assertFalse(management.link_owed)
        offboard.assert_not_called()

    def test_offboard_404_is_success(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, tombstone = self._attempt("provision-absent", with_management=False)
        with patch(
            "netbox_nso_plugin.adapter_client.delete_provisioned_device",
            side_effect=AdapterError("not found", code="not_found", status_code=404),
        ) as offboard:
            checked, closed = sweep_provision_tombstones(tombstone.provision_attempt_id)

        tombstone.refresh_from_db()
        self.assertEqual((checked, closed), (1, 1))
        self.assertEqual(tombstone.state, "closed")
        offboard.assert_called_once_with(701)

    def test_offboarded_attempt_recovers_a_lost_close_without_repeating_delete(self):
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, _management, tombstone = self._attempt(
            "provision-offboarded",
            with_management=False,
            state="offboarded",
        )
        with patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard:
            checked, closed = sweep_provision_tombstones(tombstone.provision_attempt_id)

        tombstone.refresh_from_db()
        self.assertEqual((checked, closed), (1, 1))
        self.assertEqual(tombstone.state, "closed")
        offboard.assert_not_called()

    def test_new_management_incarnation_closes_old_attempt_without_device_delete(self):
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, management, tombstone = self._attempt("provision-reonboarded", with_management=True)
        management.onboard_job_id = "72"
        management.save(update_fields=["onboard_job_id"])

        with patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard:
            checked, closed = sweep_provision_tombstones(tombstone.provision_attempt_id)

        management.refresh_from_db()
        tombstone.refresh_from_db()
        self.assertEqual((checked, closed), (1, 1))
        self.assertEqual(management.onboard_status, "provisioning")
        self.assertEqual(tombstone.state, "closed")
        offboard.assert_not_called()

    def test_conflicting_management_identity_keeps_terminal_attempt_retryable(self):
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        for conflict in ("device-name", "instance", "device"):
            with self.subTest(conflict=conflict):
                tag = f"provision-conflict-{conflict}"
                device, instance, _management, tombstone = self._attempt(tag, with_management=False)
                surviving_device = device
                surviving_instance = instance
                surviving_name = tombstone.nso_device_name
                if conflict == "device-name":
                    surviving_name = f"{tag}-replacement"
                elif conflict == "instance":
                    surviving_instance = NSOInstance.objects.create(
                        name=f"{tag}-replacement-nso",
                        adapter_instance_id=f"{tag}-replacement-nso",
                    )
                else:
                    surviving_device = make_device(f"{tag}-adopter")
                management = NSODeviceManagement.objects.create(
                    device=surviving_device,
                    nso_instance=surviving_instance,
                    nso_device_name=surviving_name,
                    onboard_job_id="72",
                    onboard_status="provisioning",
                    adapter_device_id=701,
                )
                onboard_evidence = (
                    management.onboarded_at,
                    management.onboard_steps,
                    management.onboard_error,
                )

                with patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard:
                    checked, closed = sweep_provision_tombstones(tombstone.provision_attempt_id)

                offboard.assert_not_called()
                tombstone.refresh_from_db()
                management.refresh_from_db()
                self.assertEqual((checked, closed), (1, 0))
                self.assertEqual(tombstone.state, "terminal")
                self.assertIsNone(tombstone.closed_at)
                self.assertEqual(
                    tombstone.offboard_error,
                    "Conflicting management identity prevents safe provision offboarding.",
                )
                self.assertEqual(management.device_id, surviving_device.pk)
                self.assertEqual(management.nso_instance_id, surviving_instance.pk)
                self.assertEqual(management.nso_device_name, surviving_name)
                self.assertEqual(management.adapter_device_id, 701)
                self.assertEqual(management.onboard_job_id, "72")
                self.assertEqual(management.onboard_status, "provisioning")
                self.assertEqual(
                    (management.onboarded_at, management.onboard_steps, management.onboard_error),
                    onboard_evidence,
                )

    def test_ui_poll_delegates_completion_to_the_attempt_sweep(self):
        from netbox_nso_plugin.onboarding import advance_provisioning

        _device, _instance, management, tombstone = self._attempt(
            "provision-ui",
            with_management=True,
            state="open",
        )
        with (
            patch("netbox_nso_plugin.provision_lifecycle.sweep_provision_tombstones", return_value=(1, 0)) as sweep,
            patch("netbox_nso_plugin.adapter_client.get_job") as legacy_poll,
        ):
            result = advance_provisioning(management)

        self.assertEqual(result["status"], "provisioning")
        sweep.assert_called_once_with(tombstone.provision_attempt_id)
        legacy_poll.assert_not_called()


class TestProvisionSweepBudget(TestCase):
    """The fleet sweep is bounded, and an attempt the adapter lost cannot strand a row."""

    def _open_tombstone(self, tag, *, netbox_device_id, age, adapter_job_id=""):
        from netbox_nso_plugin.models import NSOProvisionTombstone

        row = NSOProvisionTombstone.objects.create(
            netbox_device_id=netbox_device_id,
            nso_instance=f"{tag}-nso",
            nso_device_name=f"{tag}-device",
            canonical_request={},
            adapter_job_id=adapter_job_id,
        )
        NSOProvisionTombstone.objects.filter(pk=row.pk).update(created_at=timezone.now() - age)
        row.refresh_from_db()
        return row

    def _stranded_attempt(self, tag, *, age):
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

        device = make_device(tag)
        instance = NSOInstance.objects.create(name=f"{tag}-nso", adapter_instance_id=f"{tag}-nso")
        management = NSODeviceManagement.objects.create(
            device=device,
            nso_instance=instance,
            nso_device_name=f"{tag}-device",
            onboard_status="provisioning",
            onboard_job_id="99",
        )
        tombstone = self._open_tombstone(tag, netbox_device_id=device.pk, age=age, adapter_job_id="99")
        return management, tombstone

    def test_a_fleet_sweep_polls_at_most_one_budgeted_page(self):
        from netbox_nso_plugin.provision_lifecycle import _FLEET_SWEEP_LIMIT, sweep_provision_tombstones

        rows = [
            self._open_tombstone(f"budget-{index}", netbox_device_id=index + 1, age=timedelta(seconds=10_000 - index))
            for index in range(_FLEET_SWEEP_LIMIT + 2)
        ]
        polled = []

        def poll(attempt_id):
            polled.append(attempt_id)
            return {"status": "running"}

        with patch("netbox_nso_plugin.adapter_client.get_provision_attempt", side_effect=poll):
            checked, closed = sweep_provision_tombstones()

        self.assertEqual((checked, closed), (_FLEET_SWEEP_LIMIT, 0))
        self.assertEqual(polled, [row.provision_attempt_id for row in rows[:_FLEET_SWEEP_LIMIT]])

    def test_a_fleet_sweep_stops_before_starting_work_past_its_deadline(self):
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        rows = [
            self._open_tombstone(f"deadline-{index}", netbox_device_id=index + 1, age=timedelta(seconds=100 - index))
            for index in range(2)
        ]
        polled = []

        def poll(attempt_id):
            polled.append(attempt_id)
            return {"status": "running"}

        with (
            patch("netbox_nso_plugin.adapter_client.get_provision_attempt", side_effect=poll),
            patch("netbox_nso_plugin.provision_lifecycle._monotonic", side_effect=(0.0, 1.0)),
        ):
            checked, closed = sweep_provision_tombstones(deadline=1.0)

        self.assertEqual((checked, closed), (1, 0))
        self.assertEqual(polled, [rows[0].provision_attempt_id])

    def test_a_later_attempt_reaches_the_next_budgeted_page(self):
        from netbox_nso_plugin.provision_lifecycle import _FLEET_SWEEP_LIMIT, sweep_provision_tombstones

        rows = [
            self._open_tombstone(f"rotation-{index}", netbox_device_id=index + 1, age=timedelta(seconds=10_000 - index))
            for index in range(_FLEET_SWEEP_LIMIT + 1)
        ]
        polled = []

        def poll(attempt_id):
            polled.append(attempt_id)
            return {"status": "running"}

        with patch("netbox_nso_plugin.adapter_client.get_provision_attempt", side_effect=poll):
            sweep_provision_tombstones()
            sweep_provision_tombstones()

        self.assertIn(rows[-1].provision_attempt_id, polled[_FLEET_SWEEP_LIMIT:])

    def test_an_attempt_the_adapter_has_no_record_of_ages_out_to_failed(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.provision_lifecycle import _UNKNOWN_ATTEMPT_MAX_AGE, sweep_provision_tombstones

        management, tombstone = self._stranded_attempt(
            "aged-out",
            age=_UNKNOWN_ATTEMPT_MAX_AGE + timedelta(minutes=1),
        )
        missing = AdapterError("no such provision attempt", code="not_found", status_code=404)

        with (
            patch("netbox_nso_plugin.adapter_client.get_provision_attempt", side_effect=missing),
            patch("netbox_nso_plugin.adapter_client.delete_provisioned_device") as offboard,
        ):
            checked, closed = sweep_provision_tombstones()

        management.refresh_from_db()
        tombstone.refresh_from_db()
        self.assertEqual((checked, closed), (1, 1))
        self.assertEqual(management.onboard_status, "provision_failed")
        self.assertEqual(tombstone.state, "closed")
        self.assertEqual(tombstone.terminal_status, "failed")
        offboard.assert_not_called()

    def test_a_recent_unknown_attempt_waits_without_logging_a_traceback(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        management, tombstone = self._stranded_attempt("still-young", age=timedelta(minutes=1))
        missing = AdapterError("no such provision attempt", code="not_found", status_code=404)

        with patch("netbox_nso_plugin.adapter_client.get_provision_attempt", side_effect=missing):
            with self.assertNoLogs("netbox_nso_plugin.provision_lifecycle", level="ERROR"):
                checked, closed = sweep_provision_tombstones()

        management.refresh_from_db()
        tombstone.refresh_from_db()
        self.assertEqual((checked, closed), (1, 0))
        self.assertEqual(tombstone.state, "open")
        self.assertEqual(management.onboard_status, "provisioning")

    def test_a_single_attempt_sweep_surfaces_its_adapter_failure(self):
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _management, tombstone = self._stranded_attempt("surfaced", age=timedelta(minutes=1))

        with patch(
            "netbox_nso_plugin.adapter_client.get_provision_attempt",
            side_effect=AdapterError("adapter down", code="nso_unreachable"),
        ):
            with self.assertRaises(AdapterError):
                sweep_provision_tombstones(tombstone.provision_attempt_id)


class TestProvisionOffboardFence(_CascadeFlushMixin, TransactionTestCase):
    def test_provision_attempt_is_committed_before_the_adapter_post(self):
        from dcim.models import Interface
        from ipam.models import IPAddress

        from netbox_nso_plugin.models import NSOInstance, NSOProvisionTombstone
        from netbox_nso_plugin.onboarding import onboard_candidate

        device = make_device("provision-durable")
        interface = Interface.objects.create(device=device, name="mgmt0", type="virtual")
        address = IPAddress.objects.create(address="198.18.70.1/24", assigned_object=interface)
        device.primary_ip4 = address
        device.save(update_fields=["primary_ip4"])
        instance = NSOInstance.objects.create(name="provision-durable-nso", adapter_instance_id="durable-nso")
        observed = []

        def read_committed_attempt(attempt_id):
            close_old_connections()
            try:
                observed.append(NSOProvisionTombstone.objects.filter(provision_attempt_id=attempt_id).exists())
            finally:
                close_old_connections()

        def provision(**request):
            reader = threading.Thread(
                target=read_committed_attempt,
                args=(request["provision_attempt_id"],),
            )
            reader.start()
            reader.join(timeout=10)
            self.assertFalse(reader.is_alive())
            return {"job_id": "72", "status": "queued"}

        with patch("netbox_nso_plugin.adapter_client.provision_device", side_effect=provision):
            result = onboard_candidate(device, instance, ned_id="cisco-ios-cli-6.114")

        self.assertTrue(result["ok"])
        self.assertEqual(observed, [True])

    def test_adapter_post_does_not_hold_the_device_row_lock(self):
        from dcim.models import Interface
        from ipam.models import IPAddress

        from netbox_nso_plugin.models import NSOInstance
        from netbox_nso_plugin.onboarding import onboard_candidate

        device = make_device("provision-unlocked-post")
        interface = Interface.objects.create(device=device, name="mgmt0", type="virtual")
        address = IPAddress.objects.create(address="198.18.72.1/24", assigned_object=interface)
        device.primary_ip4 = address
        device.save(update_fields=["primary_ip4"])
        instance = NSOInstance.objects.create(
            name="provision-unlocked-post-nso",
            adapter_instance_id="provision-unlocked-post-nso",
        )
        observed = []

        def provision(**_request):
            observed.append(_device_is_editable(device.pk))
            return {"job_id": "73", "status": "queued"}

        with patch("netbox_nso_plugin.adapter_client.provision_device", side_effect=provision):
            result = onboard_candidate(device, instance, ned_id="cisco-ios-cli-6.114")

        self.assertTrue(result["ok"])
        self.assertEqual(observed, [True])

    def test_reonboard_waits_while_old_attempt_is_offboarding(self):
        from dcim.models import Interface
        from ipam.models import IPAddress

        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance, NSOProvisionTombstone
        from netbox_nso_plugin.onboarding import normalize_nso_device_name, onboard_candidate
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        device = make_device("provision-fence")
        interface = Interface.objects.create(device=device, name="mgmt0", type="virtual")
        address = IPAddress.objects.create(address="198.18.71.1/24", assigned_object=interface)
        device.primary_ip4 = address
        device.save(update_fields=["primary_ip4"])
        instance = NSOInstance.objects.create(name="provision-fence-nso", adapter_instance_id="provision-fence-nso")
        tombstone = NSOProvisionTombstone.objects.create(
            netbox_device_id=device.pk,
            nso_instance=instance.adapter_instance_id,
            nso_device_name=normalize_nso_device_name(device.name),
            canonical_request={"provision_attempt_id": "9b0e2948-8104-4d32-adf3-0f0a8817409b"},
            adapter_job_id="71",
            adapter_device_id=701,
            state="terminal",
            terminal_status="succeeded",
            terminal_evidence={"status": "succeeded", "result": {"ok": True, "device_id": 701}},
        )
        delete_started = threading.Event()
        release_delete = threading.Event()
        provision_started = threading.Event()
        errors = []

        def delete_old(_adapter_device_id):
            delete_started.set()
            if not release_delete.wait(timeout=10):
                raise TimeoutError("test did not release the offboard request")

        def run_sweep():
            close_old_connections()
            try:
                sweep_provision_tombstones(tombstone.provision_attempt_id)
            except Exception as exc:  # pragma: no cover - reported by the parent assertion
                errors.append(exc)
            finally:
                close_old_connections()

        def run_onboard():
            close_old_connections()
            try:
                current_device = type(device).objects.get(pk=device.pk)
                current_instance = NSOInstance.objects.get(pk=instance.pk)
                onboard_candidate(current_device, current_instance, ned_id="cisco-ios-cli-6.114")
            except Exception as exc:  # pragma: no cover - reported by the parent assertion
                errors.append(exc)
            finally:
                close_old_connections()

        def provision_new(**_request):
            provision_started.set()
            return {"job_id": "72", "status": "queued"}

        with (
            patch("netbox_nso_plugin.adapter_client.delete_provisioned_device", side_effect=delete_old),
            patch("netbox_nso_plugin.adapter_client.provision_device", side_effect=provision_new),
        ):
            sweeping = threading.Thread(target=run_sweep)
            sweeping.start()
            self.assertTrue(delete_started.wait(timeout=10))
            onboarding = threading.Thread(target=run_onboard)
            onboarding.start()
            crossed_delete = provision_started.wait(timeout=1)
            release_delete.set()
            sweeping.join(timeout=10)
            onboarding.join(timeout=10)

        self.assertFalse(crossed_delete)
        self.assertFalse(sweeping.is_alive())
        self.assertFalse(onboarding.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(provision_started.is_set())
        self.assertTrue(NSODeviceManagement.objects.filter(device=device, onboard_job_id="72").exists())


class TestProvisionSweepLockWindow(_CascadeFlushMixin, TransactionTestCase):
    """The sweep must not pin foreign NetBox rows while it talks to the adapter."""

    def _terminal_attempt(self, tag, *, with_management):
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance, NSOProvisionTombstone

        device = make_device(tag)
        instance = NSOInstance.objects.create(name=f"{tag}-nso", adapter_instance_id=f"{tag}-nso")
        management = None
        if with_management:
            management = NSODeviceManagement.objects.create(
                device=device,
                nso_instance=instance,
                nso_device_name=f"{tag}-device",
                onboard_status="provisioning",
                onboard_job_id="71",
            )
        evidence = {
            "status": "succeeded",
            "job_id": 71,
            "result": {"ok": True, "device_id": 701, "steps": [{"name": "create", "ok": True}]},
        }
        tombstone = NSOProvisionTombstone.objects.create(
            netbox_device_id=device.pk,
            nso_instance=instance.adapter_instance_id,
            nso_device_name=f"{tag}-device",
            canonical_request={},
            adapter_job_id="71",
            adapter_device_id=701,
            state="terminal",
            terminal_status="succeeded",
            terminal_evidence=evidence,
        )
        return device, instance, management, tombstone

    def test_the_orphan_offboard_holds_no_device_or_instance_lock(self):
        """A foreign device edit must not queue behind the offboard round trip."""
        from netbox_nso_plugin.models import NSOInstance
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        device, instance, _management, tombstone = self._terminal_attempt(
            "provision-unlocked-offboard",
            with_management=False,
        )
        observed = {}

        def offboard(_adapter_device_id):
            observed["device"] = _device_is_editable(device.pk)
            observed["instance"] = _row_is_lockable(NSOInstance, pk=instance.pk)

        with patch("netbox_nso_plugin.adapter_client.delete_provisioned_device", side_effect=offboard):
            checked, closed = sweep_provision_tombstones(tombstone.provision_attempt_id)

        self.assertEqual((checked, closed), (1, 1))
        self.assertEqual(observed, {"device": True, "instance": True})

    def test_the_orphan_offboard_keeps_quick_manage_out_until_the_delete_commits(self):
        """Quick Manage creates the management row under the device intent lock, not the tombstone fence."""
        from netbox_nso_plugin.models import NSODeviceManagement
        from netbox_nso_plugin.onboarding import manage_existing
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        device, instance, _management, tombstone = self._terminal_attempt(
            "provision-offboard-quick-manage",
            with_management=False,
        )
        observed = {}

        def quick_manage():
            observed["managed"] = manage_existing(device, instance, tombstone.nso_device_name)["managed"]

        def offboard(_adapter_device_id):
            observed["intent"] = _device_intent_is_free(device.pk)
            _in_second_connection(quick_manage)

        with patch("netbox_nso_plugin.adapter_client.delete_provisioned_device", side_effect=offboard):
            checked, closed = sweep_provision_tombstones(tombstone.provision_attempt_id)

        self.assertEqual((checked, closed), (1, 1))
        self.assertEqual(observed, {"intent": False, "managed": False})
        self.assertFalse(NSODeviceManagement.objects.filter(device=device).exists())

    def test_the_completion_save_does_not_pin_the_shared_instance_row(self):
        """Every device on the instance shares that row; the completion must not lock it.

        The device row IS locked here, by the writer protocol's own renderer-source lock
        (intent_state._lock_rows), not by the sweep. No adapter call runs under it.
        """
        from django.db.models.signals import post_save

        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        _device, _instance, management, tombstone = self._terminal_attempt(
            "provision-unlocked-save",
            with_management=True,
        )
        observed = {}

        def probe(sender, instance, **kwargs):
            if instance.pk != management.pk or observed:
                return
            observed["instance"] = _row_is_lockable(NSOInstance, pk=instance.nso_instance_id)

        post_save.connect(probe, sender=NSODeviceManagement)
        self.addCleanup(post_save.disconnect, probe, sender=NSODeviceManagement)

        checked, closed = sweep_provision_tombstones(tombstone.provision_attempt_id)

        management.refresh_from_db()
        self.assertEqual((checked, closed), (1, 1))
        self.assertEqual(management.onboard_status, "")
        self.assertEqual(observed, {"instance": True})


class TestAHeldTombstoneDoesNotStopTheFleetSweep(_CascadeFlushMixin, TransactionTestCase):
    """A lock wait that times out on one attempt leaves the sweep free to reach the next one."""

    def _offboarded(self, tag, *, age):
        from netbox_nso_plugin.models import NSOProvisionTombstone

        row = NSOProvisionTombstone.objects.create(
            netbox_device_id=make_device(tag).pk,
            nso_instance=f"{tag}-nso",
            nso_device_name=f"{tag}-device",
            canonical_request={},
            state="offboarded",
        )
        NSOProvisionTombstone.objects.filter(pk=row.pk).update(updated_at=timezone.now() - age)
        return row

    def test_the_sweep_closes_the_attempt_behind_a_held_one(self):
        from netbox_nso_plugin.models import NSOProvisionTombstone
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        held = self._offboarded("provision-held", age=timedelta(hours=2))
        behind = self._offboarded("provision-behind", age=timedelta(hours=1))
        short_lock_timeout(self)
        with HeldRowLock(held), self.assertLogs("netbox_nso_plugin", level="WARNING"):
            checked, closed = sweep_provision_tombstones()

        self.assertEqual((checked, closed), (2, 1))
        self.assertEqual(NSOProvisionTombstone.objects.get(pk=held.pk).state, "offboarded")
        self.assertEqual(NSOProvisionTombstone.objects.get(pk=behind.pk).state, "closed")

    def test_a_held_attempt_goes_last_so_the_attempt_behind_it_gets_its_turn(self):
        from netbox_nso_plugin.models import NSOProvisionTombstone
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones

        held = self._offboarded("provision-held-first", age=timedelta(hours=2))
        behind = self._offboarded("provision-held-second", age=timedelta(hours=1))
        rotation = {}
        states = []
        short_lock_timeout(self)
        with HeldRowLock(held), self.assertLogs("netbox_nso_plugin", level="WARNING"):
            for _pass in range(2):
                # The held attempt's lock wait outlasts the deadline, so each pass reaches one attempt.
                sweep_provision_tombstones(deadline=time.monotonic() + 1, rotation=rotation)
                states.append(NSOProvisionTombstone.objects.get(pk=behind.pk).state)

        self.assertEqual(states, ["offboarded", "closed"])
        self.assertEqual(list(rotation["lock_skipped"]), [str(held.pk)])

    def _two_job_runs(self, job_class, held, behind):
        from netbox_nso_plugin import jobs
        from netbox_nso_plugin.models import NSOProvisionTombstone

        states = []
        with (
            # The held attempt's lock wait outlasts each run's sweep share, so a run reaches one attempt.
            patch.object(jobs, "SYSTEM_JOB_BUDGET_SECONDS", 1.0),
            patch.object(jobs, "SYSTEM_JOB_LOCK_TIMEOUT", "2s"),
            HeldRowLock(held),
            self.assertLogs("netbox_nso_plugin", level="WARNING"),
        ):
            for _run in range(2):
                system_job(job_class).run()
                states.append(NSOProvisionTombstone.objects.get(pk=behind.pk).state)
        return states

    def test_the_hourly_job_carries_the_held_attempt_to_its_next_run(self):
        from netbox_nso_plugin import jobs

        held = self._offboarded("provision-hourly-held", age=timedelta(hours=2))
        behind = self._offboarded("provision-hourly-behind", age=timedelta(hours=1))

        self.assertEqual(self._two_job_runs(jobs.AdvanceStaleOnboardingJob, held, behind), ["offboarded", "closed"])

    def test_the_renderer_audit_job_carries_the_held_attempt_to_its_next_run(self):
        from netbox_nso_plugin import jobs

        held = self._offboarded("provision-audit-held", age=timedelta(hours=2))
        behind = self._offboarded("provision-audit-behind", age=timedelta(hours=1))

        self.assertEqual(self._two_job_runs(jobs.AuditRendererScopesJob, held, behind), ["offboarded", "closed"])
