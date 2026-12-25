# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""Execute production management-row lifecycle mutations through the exact writer."""

from __future__ import annotations

import time

from .renderer_writer import (
    RendererMutationPlan,
    planned_delete,
    planned_save,
    renderer_mirror_writes,
    renderer_writes,
    renderer_writes_replanning_once,
)

ONBOARD_EVIDENCE_FIELDS = ("onboard_status", "onboard_steps", "onboard_error")
#: The columns that the ``nso_link_demand_guard`` trigger writes when an update changes a link input.
DEMAND_TRIGGER_FIELDS = ("source_rekey_pending", "link_requested", "link_retry_at")


def save_management(instance, *, update_fields=None, force_insert=False):
    """Save one management row with an exact precomputed mutation plan.

    The database trigger ``nso_link_demand_guard`` sets the source fence and the link demand.
    """
    if update_fields is None and instance.pk is not None and not instance._state.adding:
        update_fields = full_save_fields(instance)
    natural_key = ("device",) if instance.pk is None or instance._state.adding else ()
    plan = RendererMutationPlan.build(
        saves=(
            planned_save(
                instance,
                update_fields=update_fields,
                force_insert=force_insert,
                natural_key=natural_key,
            ),
        )
    )
    context = renderer_writes if plan.changes_content else renderer_mirror_writes
    with context(plan) as writer:
        writer.save(instance, update_fields=update_fields, force_insert=force_insert)
        if not natural_key and not force_insert and _changes_a_link_input(instance, update_fields):
            # Under the row lock of this UPDATE: the caller gets the demand that the trigger stored.
            instance.refresh_from_db(fields=DEMAND_TRIGGER_FIELDS)
    return instance


def _changes_a_link_input(instance, update_fields) -> bool:
    """Whether an update of *update_fields* can fire the demand trigger."""
    from .link_runner import LINK_INPUT_FIELDS

    if update_fields is None:
        return True
    return any(instance._meta.get_field(name).attname in LINK_INPUT_FIELDS for name in update_fields)


def full_save_fields(instance) -> tuple[str, ...]:
    """Return full-save fields that exclude primary keys and monotone records."""
    protected = type(instance)._STALE_SAVE_PROTECTED_FIELDS
    return tuple(
        sorted(
            field.name
            for field in instance._meta.concrete_fields
            if not field.primary_key and field.name not in protected
        )
    )


def delete_management(instance):
    """Delete the exact Collector closure and retry one stale plan acquisition."""

    def plan_delete():
        return RendererMutationPlan.build(deletes=(planned_delete(instance),))

    with renderer_writes_replanning_once(plan_delete) as (writer, _plan):
        return writer.delete(instance)


def collect_management_overlays(collector, instance):
    """Add interface-owned overlays to a management row's deletion closure."""
    if instance._meta.label_lower != "netbox_nso_plugin.nsodevicemanagement":
        return
    from .models import NSOInterfaceIPState, NSOInterfaceState

    for model in (NSOInterfaceState, NSOInterfaceIPState):
        collector.collect(model.objects.using(collector.using).filter(interface__device_id=instance.device_id))


def delete_management_overlays(instance, *, origin, using):
    """Remove offboarded interface overlays under the management deletion locks."""
    from django.db.models.deletion import Collector

    from .drain import reset_offboard_state
    from .intent_state import _delete_origin_label

    # Device deletion already collects these rows through their native interfaces.
    if _delete_origin_label(origin) == "dcim.device":
        return
    reset_offboard_state(instance.device_id, using=using)
    collector = Collector(using=using, origin=origin)
    collect_management_overlays(collector, instance)
    collector.delete()


def _control_footprint(device_id):
    """Return the footprint a link claim and the control audit lock: L4, L5, the device and its addresses.

    The device plus its address rows (L6) keep the five control values one snapshot. The
    delivery families are not read here and are never frozen across an adapter round trip.
    """
    from dcim.models import Device
    from ipam.models import IPAddress

    from .intent_state import MutationFootprint, SourceRow, renderer_device_ids

    identity = (
        Device.objects.filter(pk=device_id).values_list("pk", "primary_ip4_id", "primary_ip6_id", "oob_ip_id").first()
    )
    if identity is None:
        return None
    address_ids = {value for value in identity[1:] if value is not None}
    # Another device can render an address too, for example as the peer of its BGP session.
    readers = {
        reader for address in IPAddress.objects.filter(pk__in=address_ids) for reader in renderer_device_ids(address)
    }
    return MutationFootprint(
        device_ids=tuple(sorted({device_id, *readers})),
        source_rows=(
            SourceRow("dcim.device", device_id),
            *(SourceRow("ipam.ipaddress", address_id) for address_id in sorted(address_ids)),
        ),
    )


def reconcile_management_control(device_id: int, *, deadline: float | None = None) -> bool:
    """Request a link when the adapter's control state differs from the row's (the audit compare).

    The link is the only writer of the adapter's control state. Return True when this requested one.
    """
    from . import adapter_client, link_runner
    from .intent_state import mirror_transaction
    from .models import NSODeviceManagement
    from .onboarding import device_mgmt_addresses

    footprint = _control_footprint(int(device_id))
    if footprint is None:
        return False
    with mirror_transaction(footprint):
        management = (
            NSODeviceManagement.objects.select_related(
                "device__primary_ip4",
                "device__primary_ip6",
                "device__oob_ip",
            )
            .filter(device_id=device_id)
            .first()
        )
        if management is None or not management.link_ready:
            return False
        primary_ip, oob_ip = device_mgmt_addresses(management.device)
        desired = adapter_client.AdapterControlState(
            managed_attributes=tuple(management.managed_attributes),
            auto_apply=management.auto_apply,
            sync_before_apply=management.sync_before_apply,
            primary_ip=primary_ip,
            oob_ip=oob_ip,
        )

        def compare(_body):
            return adapter_client.get_control_state(management.adapter_device_id) == desired

        if deadline is None:
            matches = compare(None)
        else:
            from .delivery import SendDeadlineExceeded, _under_deadline

            if deadline - time.monotonic() <= 0:
                raise SendDeadlineExceeded("management reconciliation exhausted the audit budget")
            matches = _under_deadline(compare, deadline)(None)
        if matches:
            return False
        link_runner.request_link(management.pk)
        return True
