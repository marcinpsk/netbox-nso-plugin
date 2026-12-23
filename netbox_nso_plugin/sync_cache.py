# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""NetBox-side mirror of the adapter's per-device last-sync state.

``NSODeviceManagement.last_sync_at``/``last_sync_status``/``degraded_surfaces`` cache what
the adapter reports for the mapped device. The adapter refreshes its own side on a poll
interval; this module is the only writer of the NetBox copy.

A row is mirrored only from the adapter device that serves its link now
(:func:`link_runner.current_adapter_device`): owned by the row's NetBox device, with the id,
NSO identity and source epoch the row recorded. Adapter ids are per-install serials, so a
rebuilt or restored adapter DB can hand an id to a different device. A row whose link
diverged is not mirrored; a page render requests a link for it instead.
"""

import bisect
import contextlib
import logging
import time

from django.utils.dateparse import parse_datetime

from .jobs import skipped_on_lock_timeout
from .models import NSODeviceManagement

logger = logging.getLogger(__name__)


def _mirror_management(mgmt, **values) -> bool:
    """Persist lifecycle-only adapter observations through the exact writer."""
    from .intent_state import RendererTargetsChanged
    from .management_lifecycle import save_management
    from .renderer_writer import IntentPlanStaleError

    fields = frozenset(values)
    current = NSODeviceManagement.objects.filter(pk=mgmt.pk).first()
    if current is None:
        return False
    for field_name, value in values.items():
        setattr(current, field_name, value)
    try:
        save_management(current, update_fields=fields)
    except (IntentPlanStaleError, RendererTargetsChanged) as exc:
        logger.warning(
            "Skipped mirror update for management row %s because its renderer plan changed: %s",
            mgmt.pk,
            exc,
        )
        return False
    for field_name, value in values.items():
        setattr(mgmt, field_name, value)
    return True


def parse_adapter_timestamp(value, field="timestamp"):
    """Parse the adapter's canonical wire timestamp — ``<iso>Z``, optional fraction — to aware UTC.

    Anything else degrades to None rather than raising: every caller is on a page render.
    """
    try:
        parsed = parse_datetime(value)
    except (TypeError, ValueError):  # not a string, or regex-shaped but not a real datetime
        parsed = None
    if parsed is not None and parsed.tzinfo is None:
        # The contract is "<iso>Z"; an offset-less value names no instant we may trust.
        parsed = None
    if parsed is None:
        logger.warning("Adapter %s %r is not a timestamp — treating as absent", field, value)
    return parsed


def refresh_sync_cache(mgmt, adapter_device):
    """Update one row's cached last_sync_* from an adapter device dict.

    Writes only changed fields through the lifecycle writer's exact mutation plan.
    Returns the list of fields actually changed (empty if already current).
    """
    # Fail closed on identity: callers that fetch a single device by the stored id (the device
    # NSO tab) would otherwise copy a reused id's owner status onto this row — the same wrong
    # answer the bulk path refuses, arriving through a different door.
    if not _is_ours(mgmt, adapter_device):
        logger.warning(
            "Adapter device %s is not %s — refusing to mirror its state",
            adapter_device.get("id"),
            mgmt.nso_device_name,
        )
        return []
    update_fields = []
    # Mirror, don't merge: a key the adapter reports as null means "no sync on record", and
    # keeping the previous value there left a never-synced device reading days-old success.
    # A key absent from the payload is a different thing (partial shape) — leave it alone.
    if "last_sync_at" in adapter_device:
        raw_ts = adapter_device["last_sync_at"]
        last_sync_at = parse_adapter_timestamp(raw_ts, "last_sync_at") if raw_ts is not None else None
        if (raw_ts is None or last_sync_at is not None) and mgmt.last_sync_at != last_sync_at:
            mgmt.last_sync_at = last_sync_at
            update_fields.append("last_sync_at")
    last_sync_status = adapter_device.get("last_sync_status") or ""
    if mgmt.last_sync_status != last_sync_status:
        mgmt.last_sync_status = last_sync_status
        update_fields.append("last_sync_status")
    # Which routing surfaces went stale on a "partial" sync (e.g. ["bgp", "ospf"]),
    # normalized to None when nothing degraded so the display branches on truthiness.
    degraded_surfaces = adapter_device.get("degraded_surfaces") or None
    if mgmt.degraded_surfaces != degraded_surfaces:
        mgmt.degraded_surfaces = degraded_surfaces
        update_fields.append("degraded_surfaces")
    # adapter_link_error is not touched here: only the link runner records link outcomes.
    if update_fields:
        persisted = _mirror_management(mgmt, **{field_name: getattr(mgmt, field_name) for field_name in update_fields})
        if not persisted:
            with contextlib.suppress(NSODeviceManagement.DoesNotExist):
                mgmt.refresh_from_db(fields=update_fields)
            return []
    return update_fields


def _row_identity(mgmt) -> tuple:
    """Return the logical identity of the NSO node this management row owns."""
    return (mgmt.nso_instance.adapter_instance_id, mgmt.nso_device_name)


def _is_ours(mgmt, adapter_device) -> bool:
    """Report whether *adapter_device* is the same NSO node AND the same NetBox device.

    An adapter row still unlinked (``netbox_device_id`` null) counts as ours — that is the
    leftover an onboard adopts rather than duplicating.
    """
    if (adapter_device.get("nso_instance"), adapter_device.get("nso_device_name")) != _row_identity(mgmt):
        return False
    netbox_device_id = adapter_device.get("netbox_device_id")
    return netbox_device_id is None or netbox_device_id == mgmt.device_id


def _snapshot(rows):
    """Fetch one adapter device snapshot for *rows*. Returns ``(rows, by_id, by_owner)``.

    ``by_id`` is None when the adapter could not be reached — nothing is provable, so callers
    must do nothing rather than treat an outage as "every link diverged".
    A ``request_limit`` error propagates: a read that the caller's time limit cut proves no outage.
    """
    from . import adapter_client as client
    from .adapter_client import AdapterError
    from .link_runner import index_by_owner

    candidates = list(rows)
    try:
        payload = client.list_devices() or []
    except AdapterError as exc:
        if exc.code == "request_limit":
            raise
        logger.debug("adapter snapshot unavailable: %s", exc)
        return candidates, None, None
    devices = [device for device in payload if isinstance(device, dict) and device.get("id") is not None]
    return candidates, {device["id"]: device for device in devices}, index_by_owner(devices)


def refresh_sync_caches(
    rows,
    snapshot=None,
    *,
    deadline: float | None = None,
    rotation: dict | None = None,
    request_divergent: bool = True,
) -> tuple[int, int]:
    """Refresh the cached last-sync mirror for *rows* from a single bulk adapter call.

    Pass *snapshot* (the ``(rows, by_id, by_owner)`` triple from :func:`_snapshot`) to share one
    adapter call with the link pass. Returns ``(checked, updated)``. A monotonic *deadline* leaves
    the remaining rows to the next refresh. A *rotation* dict that the caller carries between
    refreshes makes the next one start after the last row this one reached. With
    *request_divergent* (a page render), a served row whose link diverged gets a link request;
    the periodic job leaves that to its link pass. An adapter outage leaves the mirror untouched.
    """
    if snapshot is None:
        mapped = [m for m in rows if m.adapter_device_id is not None]
        if not mapped:
            return 0, 0
        candidates, by_id, by_owner = _snapshot(mapped)
    else:
        candidates, by_id, by_owner = snapshot
        mapped = [m for m in candidates if m.adapter_device_id is not None]
    if by_id is None:
        return len(mapped), 0
    updated = 0
    rotation = {} if rotation is None else rotation
    mapped.sort(key=lambda mgmt: mgmt.pk)
    start = bisect.bisect_right([mgmt.pk for mgmt in mapped], rotation.get("after_pk", 0))
    mapped = mapped[start:] + mapped[:start]
    for index, mgmt in enumerate(mapped):
        # Only after the first row, so that every refresh makes progress.
        if index and deadline is not None and time.monotonic() >= deadline:
            logger.info("last-sync refresh deferred %d rows to the next tick", len(mapped) - index)
            break
        rotation["after_pk"] = mgmt.pk
        with skipped_on_lock_timeout(f"last-sync refresh skipped management row {mgmt.pk}"):
            updated += _refresh_row(mgmt, by_owner, request_divergent=request_divergent)
    return len(mapped), updated


def _refresh_row(mgmt, by_owner, *, request_divergent: bool) -> int:
    """Mirror one row from the adapter device that serves it. Return 1 when the mirror changed."""
    from . import link_runner

    adapter_device = link_runner.current_adapter_device(mgmt, by_owner)
    if adapter_device is not None:
        return int(bool(refresh_sync_cache(mgmt, adapter_device)))
    if request_divergent and not mgmt.link_owed and not mgmt.onboard_status and not mgmt.link_claim_token:
        link_runner.request_link(mgmt.pk)
    return 0


def invalidate_delivery_baselines(device_id: int) -> None:
    """Create audit work for every scope after adapter identity recovery.

    The blanking UPDATE takes the same L7 revision rows either way; taking them through
    ``lock_intent_revisions`` first is what puts them in canonical scope order, the order every
    other writer of these rows uses (``renderer_audit._leave_unknown``, ``_acquire``).
    """
    from django.db import transaction

    from . import delivery
    from .apply_state import lock_intent_revisions
    from .intent_state import revision_was_acquired
    from .models import NSOIntentRevision

    scopes = tuple(delivery.delivery_keys())
    with transaction.atomic():
        unlocked_scopes = tuple(scope for scope in scopes if not revision_was_acquired(device_id, scope))
        if unlocked_scopes:
            lock_intent_revisions(device_id, unlocked_scopes)
        NSOIntentRevision.objects.filter(device_id=device_id, scope__in=scopes).update(
            verified_revision=None,
            verified_fingerprint=None,
            verified_at=None,
        )
