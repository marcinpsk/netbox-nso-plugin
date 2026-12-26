# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930: the database guards of the adapter link (demand, monotone record, retirements, instance id)."""

from __future__ import annotations

import re
import uuid

from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import F
from django.test import TestCase

from netbox_nso_plugin.link_runner import LINK_INPUT_FIELDS, SOURCE_INPUT_FIELDS
from netbox_nso_plugin.models import (
    LINK_OWED,
    LINK_READY,
    NSODeviceManagement,
    NSOInstance,
    NSOLinkRetirement,
)

from ._link_case import make_device, make_instance, manage, mark_link_served


def _trigger_source(name: str) -> str:
    with connection.cursor() as cursor:
        cursor.execute("SELECT prosrc FROM pg_proc WHERE proname = %s", [name])
        return cursor.fetchone()[0]


class TestDemandTrigger(TestCase):
    """A raw update of any link input makes link work owed; nothing else does."""

    def setUp(self):
        self.instance = make_instance()
        self.other_instance = make_instance("inst-b")
        self.device = make_device("dem")
        self.other_device = make_device("dem", 2)
        self.row = mark_link_served(manage(self.device, instance=self.instance), adapter_device_id=7)

    def _bumped_by(self, **values) -> NSODeviceManagement:
        rows = NSODeviceManagement.objects.filter(pk=self.row.pk)
        rows.update(link_retry_at="2030-01-01T00:00:00Z")
        before = rows.values_list("link_requested", flat=True).get()
        rows.update(**values)
        after = rows.get()
        self.assertEqual(after.link_requested, before + 1, values)
        self.assertIsNone(after.link_retry_at, values)
        return after

    def test_every_link_input_bumps_the_request_and_clears_the_backoff(self):
        changes = {
            "device_id": {"device_id": self.other_device.pk},
            "nso_instance_id": {"nso_instance_id": self.other_instance.pk},
            "nso_device_name": {"nso_device_name": "renamed"},
            "manage_description": {"manage_description": True},
            "manage_enabled": {"manage_enabled": True},
            "auto_apply": {"auto_apply": True},
            "sync_before_apply": {"sync_before_apply": False},
            "onboard_status": {"onboard_status": "provisioning"},
        }
        self.assertEqual(set(changes), set(LINK_INPUT_FIELDS))
        for field, values in changes.items():
            with self.subTest(field=field), transaction.atomic():
                after = self._bumped_by(**values)
                self.assertEqual(after.source_rekey_pending, field in SOURCE_INPUT_FIELDS)
                transaction.set_rollback(True)

    def test_a_write_of_another_column_leaves_the_request(self):
        rows = NSODeviceManagement.objects.filter(pk=self.row.pk)
        before = rows.values_list("link_requested", flat=True).get()
        rows.update(
            manage_routing=True,
            last_sync_status="succeeded",
            adapter_link_error="x",
            adapter_device_id=8,
            onboard_error="e",
            state_snapshot={"a": 1},
            link_target={"seq": 1},
        )
        self.assertEqual(rows.values_list("link_requested", flat=True).get(), before)

    def test_the_installed_trigger_compares_exactly_link_input_fields(self):
        source = _trigger_source("nso_link_demand_guard")
        demand = source.split("NEW.link_requested := GREATEST", 1)[0].rsplit("IF (NEW.device_id", 1)[1]
        columns = set(re.findall(r"NEW\.([a-z_]+)", "NEW.device_id" + demand))
        self.assertEqual(columns, set(LINK_INPUT_FIELDS))
        fence = source.split("NEW.source_rekey_pending := TRUE", 1)[0]
        self.assertEqual(set(re.findall(r"NEW\.([a-z_]+)", fence)), set(SOURCE_INPUT_FIELDS))

    def test_a_saved_row_reports_the_demand_that_its_save_raised(self):
        """The saved instance holds the columns that the trigger wrote, so ``link_ready`` agrees with the row."""
        protected = NSODeviceManagement._STALE_SAVE_PROTECTED_FIELDS
        written = set(re.findall(r"NEW\.([a-z_]+) :=", _trigger_source("nso_link_demand_guard")))
        self.assertEqual(written, {"source_rekey_pending", "link_requested", "link_retry_at"})
        self.assertLessEqual(written, set(protected))
        for update_fields in (["nso_device_name"], None):
            with self.subTest(update_fields=update_fields):
                rows = NSODeviceManagement.objects.filter(pk=self.row.pk)
                rows.update(source_rekey_pending=False, link_retry_at="2030-01-01T00:00:00Z")
                row = rows.get()
                row.nso_device_name = f"renamed-{update_fields is None}"
                row.save(update_fields=update_fields)
                stored = NSODeviceManagement.objects.get(pk=self.row.pk)
                self.assertEqual(
                    [getattr(row, field) for field in protected], [getattr(stored, field) for field in protected]
                )
                self.assertTrue(row.source_rekey_pending)
                self.assertIsNone(row.link_retry_at)
                self.assertFalse(row.link_ready)

    def test_a_stale_instance_saved_after_a_newer_link_reports_that_link(self):
        """The reload after a save takes the link state together with the demand, never one counter alone."""
        stale = NSODeviceManagement.objects.get(pk=self.row.pk)
        self.assertTrue(stale.link_ready)
        rows = NSODeviceManagement.objects.filter(pk=self.row.pk)
        # Another worker requests and serves the next link under its claim.
        rows.update(link_claim_token="other-worker", link_requested=F("link_requested") + 1)
        rows.update(link_served=F("link_requested"))
        rows.update(link_claim_token="")
        stored = rows.get()
        self.assertTrue(stored.link_ready)

        stale.save()

        self.assertEqual((stale.link_requested, stale.link_served), (stored.link_requested, stored.link_served))
        self.assertTrue(stale.link_ready)

    def test_a_stale_instance_saved_by_name_after_provisioning_reports_the_owed_link(self):
        """A named save of a stale instance returns every column that ``link_owed`` and ``link_ready`` read."""
        rows = NSODeviceManagement.objects.filter(pk=self.row.pk)
        rows.update(onboard_status="provisioning")
        stale = rows.get()
        # Another worker completes the provision, which makes the link owed.
        rows.update(onboard_status="")

        stale.auto_apply = not stale.auto_apply
        stale.save(update_fields=["auto_apply"])

        stored = rows.get()
        self.assertTrue(stored.link_owed)
        self.assertEqual(
            (stale.onboard_status, stale.link_owed, stale.link_ready),
            (stored.onboard_status, stored.link_owed, stored.link_ready),
        )

    def test_a_stale_instance_saved_by_name_after_a_rebind_reports_the_stored_binding(self):
        """A named save of a stale instance returns the stored row, never its old source with the new link records."""
        rows = NSODeviceManagement.objects.filter(pk=self.row.pk)
        stale = rows.get()
        # Another worker renames the NSO source and relinks the row under its claim.
        rows.update(nso_device_name="renamed-elsewhere")
        rows.update(link_claim_token="other-worker")
        rows.update(link_served=F("link_requested"), adapter_device_id=8, source_rekey_pending=False)
        rows.update(link_claim_token="")

        stale.auto_apply = not stale.auto_apply
        stale.save(update_fields=["auto_apply"])

        stored = rows.get()
        self.assertEqual(
            (stale.nso_device_name, stale.adapter_device_id, stale.link_owed, stale.link_ready),
            (stored.nso_device_name, stored.adapter_device_id, stored.link_owed, stored.link_ready),
        )

    def test_an_instance_built_with_an_existing_key_reports_the_demand_of_its_save(self):
        """A save of an instance built from a stored row's values is an UPDATE, so it reloads too."""
        for update_fields in (["auto_apply"], None):
            with self.subTest(update_fields=update_fields):
                stored = NSODeviceManagement.objects.get(pk=self.row.pk)
                values = {f.attname: getattr(stored, f.attname) for f in stored._meta.concrete_fields}
                built = NSODeviceManagement(**values)
                self.assertTrue(built._state.adding)
                built.auto_apply = not built.auto_apply

                built.save(update_fields=update_fields)

                stored = NSODeviceManagement.objects.get(pk=self.row.pk)
                self.assertTrue(stored.link_owed)
                self.assertEqual((built.link_requested, built.link_owed), (stored.link_requested, stored.link_owed))

    def test_managed_attributes_reads_only_link_inputs(self):
        self.assertLessEqual({"manage_description", "manage_enabled"}, set(LINK_INPUT_FIELDS))


class TestMonotoneGuard(TestCase):
    """Only a claimed attempt advances link_served, and no counter moves backwards."""

    def setUp(self):
        self.row = manage(make_device("mono"), instance=make_instance())

    def _refused(self, **values):
        with self.assertRaises(IntegrityError), transaction.atomic():
            NSODeviceManagement.objects.filter(pk=self.row.pk).update(**values)

    def test_link_requested_never_decreases(self):
        self._refused(link_requested=0)

    def test_link_served_never_passes_link_requested(self):
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(link_claim_token="t")
        self._refused(link_served=5)

    def test_link_served_moves_only_under_a_claim(self):
        self._refused(link_served=1)
        rows = NSODeviceManagement.objects.filter(pk=self.row.pk)
        rows.update(link_claim_token="t")
        rows.update(link_served=1, link_claim_token="")
        self.assertEqual(rows.values_list("link_served", flat=True).get(), 1)
        rows.update(link_claim_token="t2")
        self._refused(link_served=0)

    def test_an_insert_cannot_start_served_above_requested(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            manage(make_device("mono", 2), instance=make_instance(), link_requested=1, link_served=2)

    def test_a_new_row_owes_its_first_link(self):
        self.assertEqual((self.row.link_requested, self.row.link_served), (1, 0))
        self.assertTrue(NSODeviceManagement.objects.filter(LINK_OWED, pk=self.row.pk).exists())
        self.assertTrue(self.row.link_owed)


class TestReadyPredicate(TestCase):
    """The Python and SQL forms of link_owed and link_ready agree."""

    def test_the_properties_and_the_filters_agree(self):
        instance = make_instance()
        cases = [
            {},
            {"adapter_device_id": 3},
            {"adapter_device_id": 3, "served": True},
            {"adapter_device_id": 3, "served": True, "source_rekey_pending": True},
            {"adapter_device_id": 3, "served": True, "onboard_status": "provisioning"},
            {"served": True},
        ]
        for index, case in enumerate(cases):
            with self.subTest(case=case):
                row = manage(make_device("ready", index), instance=instance)
                if case.get("served"):
                    mark_link_served(row)
                values = {key: value for key, value in case.items() if key != "served"}
                if values:
                    NSODeviceManagement.objects.filter(pk=row.pk).update(**values)
                row.refresh_from_db()
                rows = NSODeviceManagement.objects.filter(pk=row.pk)
                self.assertEqual(row.link_ready, rows.filter(LINK_READY).exists())
                self.assertEqual(row.link_owed, rows.filter(LINK_OWED).exists())


class TestRetirementTrigger(TestCase):
    """A delete or a device move writes one durable retirement with a write-time sequence."""

    def setUp(self):
        self.instance = make_instance()
        self.device = make_device("ret")
        self.row = manage(self.device, instance=self.instance, name="ret-node")

    def test_a_deleted_row_leaves_one_retirement_of_its_device(self):
        pk = self.row.pk
        self.row.delete()
        [retirement] = NSOLinkRetirement.objects.all()
        self.assertEqual(retirement.management_key, pk)
        self.assertEqual(retirement.netbox_device_id, self.device.pk)
        self.assertEqual(retirement.expected_keys, [{"kind": "management", "management_key": pk}])
        self.assertEqual((retirement.nso_instance, retirement.nso_device_name), ("inst", "ret-node"))
        with connection.cursor() as cursor:
            cursor.execute("SELECT last_value FROM nso_link_seq")
            self.assertEqual(retirement.link_seq, cursor.fetchone()[0])

    def test_a_provisioned_row_also_expects_its_attempt_key(self):
        attempt = uuid.uuid4()
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(provision_attempt_id=attempt)
        pk = self.row.pk
        NSODeviceManagement.objects.filter(pk=pk).delete()
        [retirement] = NSOLinkRetirement.objects.all()
        self.assertEqual(
            retirement.expected_keys,
            [
                {"kind": "management", "management_key": pk},
                {"kind": "provision", "provision_attempt_id": str(attempt)},
            ],
        )

    def test_a_device_move_retires_the_old_device_only(self):
        other = make_device("ret", 2)
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(nso_device_name="still-the-same-device")
        self.assertFalse(NSOLinkRetirement.objects.exists())
        NSODeviceManagement.objects.filter(pk=self.row.pk).update(device_id=other.pk)
        [retirement] = NSOLinkRetirement.objects.all()
        self.assertEqual(retirement.netbox_device_id, self.device.pk)
        self.assertEqual(retirement.management_key, self.row.pk)

    def test_deleting_the_netbox_device_retires_its_adapter_device(self):
        device_id = self.device.pk
        self.device.delete()
        [retirement] = NSOLinkRetirement.objects.all()
        self.assertEqual(retirement.netbox_device_id, device_id)


class TestInstanceIdFrozen(TestCase):
    """An adapter instance id cannot change while a management row references the instance."""

    def test_the_trigger_refuses_a_referenced_instance(self):
        instance = make_instance("frozen")
        manage(make_device("frz"), instance=instance)
        with self.assertRaises(IntegrityError), transaction.atomic():
            NSOInstance.objects.filter(pk=instance.pk).update(adapter_instance_id="corrected")

    def test_an_unreferenced_instance_may_be_corrected(self):
        instance = make_instance("free")
        NSOInstance.objects.filter(pk=instance.pk).update(adapter_instance_id="corrected")
        self.assertEqual(NSOInstance.objects.get(pk=instance.pk).adapter_instance_id, "corrected")

    def test_model_validation_names_the_refusal(self):
        instance = make_instance("validated")
        manage(make_device("frz", 2), instance=instance)
        instance.adapter_instance_id = "corrected"
        with self.assertRaises(ValidationError) as refused:
            instance.full_clean()
        self.assertIn("adapter_instance_id", refused.exception.message_dict)


class TestProvisioningEdits(TestCase):
    """A device or source edit is refused while a provision owns the row (NB6)."""

    def test_a_provisioning_row_refuses_a_source_edit(self):
        row = manage(make_device("prov"), instance=make_instance(), onboard_status="provisioning")
        row.nso_device_name = "renamed"
        with self.assertRaises(ValidationError):
            row.full_clean()

    def test_a_failed_provision_says_to_provision_again(self):
        row = manage(make_device("prov", 2), instance=make_instance(), onboard_status="provision_failed")
        row.nso_device_name = "renamed"
        with self.assertRaises(ValidationError) as refused:
            row.full_clean()
        self.assertIn("provision the device again", str(refused.exception))

    def test_a_ready_row_may_change_its_source(self):
        row = manage(make_device("prov", 3), instance=make_instance())
        row.nso_device_name = "renamed"
        row.full_clean()

    def test_the_database_refuses_a_source_edit_while_provisioning(self):
        """F4: the provision identity holds also for a writer that skips validation (save, queryset update)."""
        instance = make_instance()
        other = make_instance("other")
        for status in ("provisioning", "provision_failed"):
            row = manage(make_device(f"prov-db-{status}"), instance=instance, onboard_status=status)
            edits = {
                "nso_device_name": "renamed",
                "nso_instance": other,
                "device": make_device(f"prov-db-{status}", 2),
            }
            for field, value in edits.items():
                with self.subTest(status=status, field=field):
                    with self.assertRaises(IntegrityError), transaction.atomic():
                        NSODeviceManagement.objects.filter(pk=row.pk).update(**{field: value})
                    stored = NSODeviceManagement.objects.get(pk=row.pk)
                    setattr(stored, field, value)
                    with self.assertRaises(IntegrityError), transaction.atomic():
                        stored.save(update_fields=[field])
            self.assertEqual(NSODeviceManagement.objects.get(pk=row.pk).nso_device_name, row.nso_device_name)


class TestOpenProvisionFreezesTheInstanceId(TestCase):
    """F3: an open provision attempt keeps the adapter instance id it was submitted with."""

    def test_the_trigger_refuses_an_instance_with_an_open_attempt(self):
        from netbox_nso_plugin.models import NSOProvisionTombstone

        instance = make_instance("attempt")
        NSOProvisionTombstone.objects.create(
            netbox_device_id=make_device("att").pk,
            nso_instance="attempt",
            nso_device_name="att-1",
            canonical_request={},
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            NSOInstance.objects.filter(pk=instance.pk).update(adapter_instance_id="corrected")
        instance.adapter_instance_id = "corrected"
        with self.assertRaises(ValidationError) as refused:
            instance.full_clean()
        self.assertIn("provision is in progress", str(refused.exception))
        NSOProvisionTombstone.objects.update(state="closed")
        NSOInstance.objects.filter(pk=instance.pk).update(adapter_instance_id="corrected")
