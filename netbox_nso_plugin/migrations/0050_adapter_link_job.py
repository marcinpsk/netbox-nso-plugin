# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba
"""#1930: one durable, fenced adapter link per management row.

The column lists in the trigger SQL are inlined on purpose: a migration records a fixed
historical change. ``test_link_schema`` proves that the installed trigger reacts to exactly
``link_runner.LINK_INPUT_FIELDS``.
"""

import django.db.models.functions.datetime
from django.db import migrations, models

LINK_SEQUENCE = "nso_link_seq"
MANAGEMENT_TABLE = "netbox_nso_plugin_nsodevicemanagement"
INSTANCE_TABLE = "netbox_nso_plugin_nsoinstance"
RETIREMENT_TABLE = "netbox_nso_plugin_nsolinkretirement"
TOMBSTONE_TABLE = "netbox_nso_plugin_nsoprovisiontombstone"

TRIGGERS_SQL = f"""
CREATE FUNCTION nso_link_demand_guard() RETURNS trigger AS $$
BEGIN
    IF (NEW.device_id, NEW.nso_instance_id, NEW.nso_device_name)
        IS DISTINCT FROM (OLD.device_id, OLD.nso_instance_id, OLD.nso_device_name) THEN
        IF OLD.onboard_status <> '' THEN
            RAISE EXCEPTION 'management row % is provisioning; its device and source may not change', OLD.id
                USING ERRCODE = 'check_violation';
        END IF;
        NEW.source_rekey_pending := TRUE;
    END IF;
    IF (NEW.device_id, NEW.nso_instance_id, NEW.nso_device_name, NEW.manage_description,
        NEW.manage_enabled, NEW.auto_apply, NEW.sync_before_apply, NEW.onboard_status)
        IS DISTINCT FROM (OLD.device_id, OLD.nso_instance_id, OLD.nso_device_name, OLD.manage_description,
        OLD.manage_enabled, OLD.auto_apply, OLD.sync_before_apply, OLD.onboard_status) THEN
        NEW.link_requested := GREATEST(NEW.link_requested, OLD.link_requested + 1);
        NEW.link_retry_at := NULL;
    END IF;
    IF NEW.link_requested < OLD.link_requested THEN
        RAISE EXCEPTION 'link_requested of management row % may not decrease', OLD.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.link_served < OLD.link_served THEN
        RAISE EXCEPTION 'link_served of management row % may not decrease', OLD.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.link_served > NEW.link_requested THEN
        RAISE EXCEPTION 'link_served of management row % may not pass link_requested', OLD.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.link_served <> OLD.link_served AND OLD.link_claim_token = '' THEN
        RAISE EXCEPTION 'link_served of management row % changes only under a link claim', OLD.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql;
CREATE TRIGGER nso_link_demand_guard BEFORE UPDATE ON {MANAGEMENT_TABLE}
    FOR EACH ROW EXECUTE FUNCTION nso_link_demand_guard();

CREATE FUNCTION nso_link_retirement() RETURNS trigger AS $$
DECLARE
    keys jsonb;
    instance_id text;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.device_id IS NOT DISTINCT FROM OLD.device_id THEN
        RETURN NULL;
    END IF;
    keys := jsonb_build_array(jsonb_build_object('kind', 'management', 'management_key', OLD.id));
    IF OLD.provision_attempt_id IS NOT NULL THEN
        keys := keys || jsonb_build_array(
            jsonb_build_object('kind', 'provision', 'provision_attempt_id', OLD.provision_attempt_id::text)
        );
    END IF;
    SELECT adapter_instance_id INTO instance_id FROM {INSTANCE_TABLE} WHERE id = OLD.nso_instance_id;
    INSERT INTO {RETIREMENT_TABLE} (
        management_key, netbox_device_id, expected_keys, link_seq, nso_instance, nso_device_name,
        claim_token, claimed_at, retry_at, attempted_at, last_error, created_at
    ) VALUES (
        OLD.id, OLD.device_id, keys, nextval('{LINK_SEQUENCE}'), COALESCE(instance_id, ''),
        OLD.nso_device_name, '', NULL, NULL, NULL, '', clock_timestamp()
    );
    RETURN NULL;
END
$$ LANGUAGE plpgsql;
CREATE TRIGGER nso_link_retirement AFTER UPDATE OF device_id OR DELETE ON {MANAGEMENT_TABLE}
    FOR EACH ROW EXECUTE FUNCTION nso_link_retirement();

CREATE FUNCTION nso_instance_id_frozen() RETURNS trigger AS $$
BEGIN
    IF NEW.adapter_instance_id IS DISTINCT FROM OLD.adapter_instance_id THEN
        PERFORM 1 FROM {INSTANCE_TABLE} WHERE id = OLD.id FOR UPDATE;
        IF EXISTS (SELECT 1 FROM {MANAGEMENT_TABLE} WHERE nso_instance_id = OLD.id) THEN
            RAISE EXCEPTION 'NSO instance % has management rows; its adapter instance id may not change', OLD.id
                USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (
            SELECT 1 FROM {TOMBSTONE_TABLE} WHERE state = 'open' AND nso_instance = OLD.adapter_instance_id
        ) THEN
            RAISE EXCEPTION 'NSO instance % has an open provision attempt; its adapter instance id may not change',
                OLD.id USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql;
CREATE TRIGGER nso_instance_id_frozen BEFORE UPDATE ON {INSTANCE_TABLE}
    FOR EACH ROW EXECUTE FUNCTION nso_instance_id_frozen();
"""

DROP_TRIGGERS_SQL = f"""
DROP TRIGGER IF EXISTS nso_instance_id_frozen ON {INSTANCE_TABLE};
DROP FUNCTION IF EXISTS nso_instance_id_frozen();
DROP TRIGGER IF EXISTS nso_link_retirement ON {MANAGEMENT_TABLE};
DROP FUNCTION IF EXISTS nso_link_retirement();
DROP TRIGGER IF EXISTS nso_link_demand_guard ON {MANAGEMENT_TABLE};
DROP FUNCTION IF EXISTS nso_link_demand_guard();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("netbox_nso_plugin", "0049_nsodevicemanagement_adapter_link_attempt"),
    ]

    operations = [
        migrations.RunSQL(
            sql=f"CREATE SEQUENCE IF NOT EXISTS {LINK_SEQUENCE} AS bigint START WITH 1 INCREMENT BY 1 NO CYCLE;",
            # A dropped sequence would restart at 1 below the adapter's fences.
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.RemoveField(model_name="nsodevicemanagement", name="adapter_link_attempt"),
        migrations.RemoveField(model_name="nsodevicemanagement", name="adapter_link_outcome_attempt"),
        # Existing rows take link_requested=1 and link_served=0: every row links once.
        migrations.AddField(
            model_name="nsodevicemanagement",
            name="link_requested",
            field=models.BigIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="nsodevicemanagement",
            name="link_served",
            field=models.BigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="nsodevicemanagement",
            name="link_claim_token",
            field=models.CharField(blank=True, default="", max_length=32),
        ),
        migrations.AddField(
            model_name="nsodevicemanagement",
            name="link_claimed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="nsodevicemanagement",
            name="link_target",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="nsodevicemanagement",
            name="link_retry_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="nsodevicemanagement",
            name="link_control_seq",
            field=models.BigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="nsodevicemanagement",
            name="link_bound",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="nsodevicemanagement",
            name="provision_attempt_id",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name="nsodevicemanagement",
            name="adapter_link_error",
            field=models.TextField(
                blank=True,
                default="",
                help_text=(
                    "Set when the last adapter link attempt for this managed device failed or was refused. "
                    "Cleared once a link is recorded. Surfaced on the NSO tab."
                ),
            ),
        ),
        migrations.AddConstraint(
            model_name="nsodevicemanagement",
            constraint=models.CheckConstraint(
                condition=models.Q(link_served__gte=0, link_served__lte=models.F("link_requested")),
                name="nso_link_served_within_requested",
            ),
        ),
        migrations.AddField(
            model_name="nsoprovisiontombstone",
            name="link_seq",
            field=models.BigIntegerField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="nsointentoutboxstate",
            name="claim_link_control_seq",
            field=models.BigIntegerField(blank=True, null=True),
        ),
        # An open claim was formed before any link changed control: the adapter holds 0 for that.
        migrations.RunSQL(
            sql="UPDATE netbox_nso_plugin_nsointentoutboxstate SET claim_link_control_seq = 0 WHERE push_seq IS NOT NULL",
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.CreateModel(
            name="NSOLinkRetirement",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False)),
                ("management_key", models.BigIntegerField(blank=True, db_index=True, null=True)),
                ("netbox_device_id", models.BigIntegerField(db_index=True)),
                ("expected_keys", models.JSONField()),
                ("link_seq", models.BigIntegerField(unique=True)),
                ("nso_instance", models.CharField(blank=True, default="", max_length=255)),
                ("nso_device_name", models.CharField(blank=True, default="", max_length=255)),
                ("claim_token", models.CharField(blank=True, default="", max_length=32)),
                ("claimed_at", models.DateTimeField(blank=True, null=True)),
                ("retry_at", models.DateTimeField(blank=True, null=True)),
                ("attempted_at", models.DateTimeField(blank=True, null=True)),
                ("last_error", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(db_default=django.db.models.functions.datetime.Now())),
            ],
            options={
                "verbose_name": "NSO Link Retirement",
                "verbose_name_plural": "NSO Link Retirements",
                "ordering": ["link_seq"],
            },
        ),
        migrations.RunSQL(sql=TRIGGERS_SQL, reverse_sql=DROP_TRIGGERS_SQL),
    ]
