# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""Onboarding dashboard computation — the three tiles.

Compares the NSO device inventory (from the adapter) against NetBox to produce:

- **onboarded**  — NSO devices matched to a NetBox device (+ which NED they use).
- **candidates** — NetBox devices NOT in NSO that are onboardable now: status=active
  and a management IP — primary, or OOB when there is no primary yet (NSO needs an
  address). A platform→NED mapping is only the default NED suggestion, not a requirement —
  the operator picks the NED on onboard.
- **orphans**    — NSO devices that cannot be matched to any NetBox device.

Device identity NSO↔NetBox is resolved **plugin-link → name → primary IP** so a
device onboarded outside the plugin is not shown as a false orphan.

Pure-ish: one adapter call + a few NetBox queries; no writes. Shared by the HTML
dashboard view and the CICD-facing candidates API.
"""

from __future__ import annotations

import logging
import re

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from utilities.exceptions import PermissionsViolation

from .deployment import guarded as _deployment_guarded

logger = logging.getLogger(__name__)


def _ip_host(ip) -> str | None:
    """Return the bare host string of a NetBox IPAddress (v4 or v6), or ``None``.

    ``ip.address`` is a netaddr ``IPNetwork`` when DB-loaded (``.ip`` is the host) but can be
    the raw ``"x.x.x.x/yy"`` string on an unsaved/in-memory instance — handle both. Used to
    feed NSO/adapter a plain host string for both the primary and the OOB management address.
    """
    if ip is None:
        return None
    addr = ip.address
    return str(getattr(addr, "ip", None) or str(addr).split("/")[0])


def device_mgmt_addresses(device) -> tuple[str | None, str | None]:
    """Resolve a device's ``(primary, OOB)`` management host strings.

    The **single** source of management-address resolution, shared by onboarding and the
    adapter link's control document (``link_runner``). Keeping both on
    this one helper guarantees the address NSO is provisioned over and the addresses the
    failover loop probes can never diverge — there is no second selection code path. Either
    element may be ``None`` (a freshly-deployed box with no primary yet; a device with no OOB).
    """
    return (
        _ip_host(getattr(device, "primary_ip", None)),
        _ip_host(getattr(device, "oob_ip", None)),
    )


def _index_netbox_devices():
    """Return (all_devices, by_id, by_name, by_primary_ip) for matching."""
    from dcim.models import Device

    devices = list(Device.objects.select_related("platform", "primary_ip4", "primary_ip6", "oob_ip", "site"))
    by_id = {d.id: d for d in devices}
    by_name = {d.name: d for d in devices if d.name}
    by_ip: dict[str, object] = {}
    for d in devices:
        ip = d.primary_ip
        if ip is not None:
            by_ip[str(ip.address.ip)] = d
    return devices, by_id, by_name, by_ip


def _match_netbox_device(nso_dev, by_id, by_name, by_ip):
    """Resolve a NSO device dict to a NetBox device: plugin-link → name → IP."""
    nb_id = nso_dev.get("onboarded_netbox_device_id")
    if nb_id and nb_id in by_id:
        return by_id[nb_id], "link"
    name = nso_dev.get("name")
    if name and name in by_name:
        return by_name[name], "name"
    addr = nso_dev.get("address")
    if addr and addr in by_ip:
        return by_ip[addr], "ip"
    return None, None


def build_onboarding_dashboard(instance, user) -> dict:
    """Build the three-tile structure for *instance* (an NSOInstance) as *user* may see it.

    Returns ``{instance, error, onboarded, candidates, orphans}``. On adapter
    failure ``error`` is set and the lists are empty (the view renders the banner).
    Matching uses every NetBox device; the tiles keep only devices *user* may view.
    """
    from dcim.models import Device

    from . import adapter_client as client
    from .adapter_client import AdapterError, public_error_message
    from .models import NSOPlatformNedMapping

    out: dict = {
        "instance": instance.name,
        "error": None,
        "onboarded": [],
        "candidates": [],
        "orphans": [],
        "neds": [],
        "ned_by_nso_name": {},
    }

    try:
        nso_devices = client.list_instance_devices(instance.adapter_instance_id)
    except AdapterError as exc:
        out["error"] = public_error_message(exc)
        return out
    except Exception as exc:  # defensive — never 500 the dashboard
        logger.exception("build_onboarding_dashboard: listing devices for instance %s failed", instance.pk)
        out["error"] = f"Could not list NSO devices ({type(exc).__name__}); see the server log."
        return out

    _devices, by_id, by_name, by_ip = _index_netbox_devices()
    mappings = {m.platform_id: m.ned_id for m in NSOPlatformNedMapping.objects.all()}

    # Available NEDs on this instance — drives the onboard NED picker. Best-effort:
    # the dashboard still works (free-text/mapping default) if the lookup fails.
    try:
        out["neds"] = [n.get("ned_id") for n in client.get_neds(instance.adapter_instance_id) if n.get("ned_id")]
    except Exception:
        out["neds"] = []

    # NED-in-use per NSO device name — lets the Managed tab show which NED a
    # managed device actually runs on (from the live NSO inventory).
    out["ned_by_nso_name"] = {
        nd.get("name"): nd.get("ned_id") for nd in nso_devices if isinstance(nd, dict) and nd.get("name")
    }

    matched_ids: set[int] = set()
    for nd in nso_devices:
        if not isinstance(nd, dict) or not nd.get("name"):
            continue
        nb, how = _match_netbox_device(nd, by_id, by_name, by_ip)
        entry = {
            "nso_name": nd.get("name"),
            "ned_id": nd.get("ned_id"),
            "platform": nd.get("platform"),
            "address": nd.get("address"),
            "admin_state": nd.get("admin_state"),
            "netbox_device": nb,
            "matched_by": how,
            "plugin_managed": bool(nd.get("onboarded_netbox_device_id")),
        }
        if nb is not None:
            matched_ids.add(nb.id)
            out["onboarded"].append(entry)
        else:
            out["orphans"].append(entry)

    from .models import NSODeviceManagement

    # A managed device also needs its management visible; an unmanaged device needs only the device.
    hidden_managed = NSODeviceManagement.objects.exclude(
        pk__in=NSODeviceManagement.objects.restrict(user, "view").values("pk")
    ).values_list("device_id", flat=True)
    visible = set(Device.objects.restrict(user, "view").values_list("pk", flat=True)) - set(hidden_managed)
    out["onboarded"] = [entry for entry in out["onboarded"] if entry["netbox_device"].pk in visible]
    out["candidates"] = [entry for entry in _candidates(by_id, matched_ids, mappings) if entry["device"].pk in visible]
    out["onboarded"].sort(key=lambda e: e["nso_name"])
    out["orphans"].sort(key=lambda e: e["nso_name"])
    return out


_NSO_NAME_INVALID = re.compile(r"[^A-Za-z0-9._-]+")


def normalize_nso_device_name(name: str) -> str:
    """Normalize a NetBox device name into a valid NSO device name.

    NSO device names are a single token — keep ``[A-Za-z0-9._-]``, replace any run
    of other characters (spaces, slashes, etc.) with a single ``-``, and trim
    leading/trailing separators (a leading/trailing ``.``/``-`` is invalid). Falls
    back to ``device`` if nothing usable remains.
    """
    cleaned = _NSO_NAME_INVALID.sub("-", (name or "").strip())
    cleaned = cleaned.strip("-.")
    return cleaned or "device"


def _default_authgroup() -> str:
    """Resolve the onboarding authgroup from the AdapterConnection setting."""
    try:
        from .models import AdapterConnection

        conn = AdapterConnection.objects.filter(enabled=True).first()
        if conn and conn.onboard_authgroup:
            return conn.onboard_authgroup
    except Exception:
        pass
    return "network"


def _provision_identity(device_id, instance, nso_name, *, lock_device):
    """Lock one tombstone identity and optionally its device row."""
    from dcim.models import Device

    from .models import NSODeviceManagement, NSOProvisionTombstone

    list(
        NSOProvisionTombstone.objects.select_for_update()
        .filter(
            Q(netbox_device_id=device_id)
            | Q(
                nso_instance=instance.adapter_instance_id,
                nso_device_name=nso_name,
            )
        )
        .values_list("provision_attempt_id", flat=True)
    )
    devices = Device.objects.select_for_update() if lock_device else Device.objects
    device = devices.filter(pk=device_id).first()
    if device is None:
        return None, "Device no longer exists."
    if NSODeviceManagement.objects.filter(device=device).exists():
        return None, "Device is already managed by NSO."
    clash = (
        NSODeviceManagement.objects.filter(nso_instance=instance, nso_device_name=nso_name)
        .exclude(device=device)
        .first()
    )
    if clash is not None:
        return None, f"NSO device name '{nso_name}' is already used by {clash.device} on this instance."
    return device, None


def _lock_provision_identity(device_id, instance, nso_name):
    """Lock one provision identity, including its NetBox device row.

    The device intent lock (L4) comes first, before the instance row and any tombstone (#1930 rule A).
    """
    from .apply_state import lock_device_intent_transaction
    from .models import NSOInstance

    lock_device_intent_transaction(device_id)
    # Serialize sequence allocation for claims on the same adapter instance.
    locked = NSOInstance.objects.select_for_update(no_key=True).get(pk=instance.pk)
    if locked.adapter_instance_id != instance.adapter_instance_id:
        return None, "The adapter instance id of this NSO instance changed. Try again."
    return _provision_identity(device_id, instance, nso_name, lock_device=True)


def _lock_provision_tombstone_identity(device_id, instance, nso_name):
    """Lock one in-flight identity without locking its NetBox device row; L4 comes first (#1930 rule A)."""
    from .apply_state import lock_device_intent_transaction

    lock_device_intent_transaction(device_id)
    return _provision_identity(device_id, instance, nso_name, lock_device=False)


def _provision_conflict(result, *, code="conflict", message, detail=None):
    """Return the onboarding result shape for one active provision conflict."""
    result["error"] = {
        "code": str(code or "conflict"),
        "message": message,
        "detail": detail if isinstance(detail, dict) else {},
    }
    result["_http_status"] = 409
    return result


def _provision_attempt_detail(tombstone):
    """Return the active attempt identifiers needed to correlate a conflict."""
    detail = {"provision_attempt_id": str(tombstone.provision_attempt_id)}
    if tombstone.adapter_job_id:
        detail["job_id"] = tombstone.adapter_job_id
    return detail


#: Members of a canonical provision request that the attempt allocates, not the operator.
_ATTEMPT_MEMBERS = ("provision_attempt_id", "link_seq")
RETIREMENT_PENDING_MESSAGE = (
    "The adapter device of an earlier NSO management record of this device is still being retired. "
    "Provision the device again after the retirement ends."
)


def _claim_provision_attempt(locked_device, instance, nso_name, request_body):
    """Reuse one identical open attempt, create one, or return conflict detail.

    A new attempt allocates its link sequence here, under the device intent lock, and is
    refused while a retirement for the NetBox device is pending (#1930).
    """
    from .link_runner import allocate_link_seq
    from .models import NSOLinkRetirement, NSOProvisionTombstone

    tombstone = (
        NSOProvisionTombstone.objects.filter(state="open")
        .filter(
            Q(netbox_device_id=locked_device.pk)
            | Q(nso_instance=instance.adapter_instance_id, nso_device_name=nso_name)
        )
        .order_by("created_at", "provision_attempt_id")
        .first()
    )
    if tombstone is not None:
        canonical_body = {
            key: value for key, value in tombstone.canonical_request.items() if key not in _ATTEMPT_MEMBERS
        }
        exact_identity = (
            tombstone.netbox_device_id == locked_device.pk
            and tombstone.nso_instance == instance.adapter_instance_id
            and tombstone.nso_device_name == nso_name
        )
        if exact_identity and canonical_body == request_body:
            return tombstone, None, False
        return None, _provision_attempt_detail(tombstone), False

    if NSOLinkRetirement.objects.filter(netbox_device_id=locked_device.pk).exists():
        return None, {"reason": "retirement_pending"}, False

    last_sequence = (
        NSOProvisionTombstone.objects.filter(
            nso_instance=instance.adapter_instance_id,
            nso_device_name=nso_name,
            attempt_sequence__gt=0,
        )
        .order_by("-attempt_sequence")
        .values_list("attempt_sequence", flat=True)
        .first()
        or 0
    )
    tombstone = NSOProvisionTombstone(
        attempt_sequence=last_sequence + 1,
        link_seq=allocate_link_seq(),
        netbox_device_id=locked_device.pk,
        nso_instance=instance.adapter_instance_id,
        nso_device_name=nso_name,
        canonical_request={},
    )
    tombstone.canonical_request = {
        **request_body,
        "provision_attempt_id": str(tombstone.provision_attempt_id),
        "link_seq": tombstone.link_seq,
    }
    tombstone.save(force_insert=True)
    return tombstone, None, True


def _provision_failure(result, *, nso_name, job_id, exc):
    """Record one non-conflict provision failure without exposing exception text."""
    if not job_id:
        logger.exception("onboard_candidate: provision request failed for %s", nso_name)
        result["error"] = f"Provisioning request failed ({type(exc).__name__}); see the server log."
        return result
    logger.exception(
        "onboard_candidate: provision job %s started but tracking-row create failed for %s",
        job_id,
        nso_name,
    )
    result.update(
        error=(
            f"Provision job {job_id} started, but the NetBox tracking row could not be created "
            f"({type(exc).__name__}; see the server log). The NSO node may still be provisioning. "
            f"Recover through job {job_id}."
        ),
        job_id=job_id,
    )
    return result


def _adapter_provision_failure(result, *, nso_name, job_id, exc):
    """Preserve a conflicting adapter receipt, or use the generic failure envelope."""
    from . import adapter_client as client

    if not job_id and exc.status_code == 409:
        logger.info("onboard_candidate: adapter conflict for %s", nso_name)
        return _provision_conflict(
            result,
            code=exc.code,
            message=client.public_error_message(exc),
            detail=exc.detail,
        )
    return _provision_failure(result, nso_name=nso_name, job_id=job_id, exc=exc)


def _close_rejected_provision_claim(tombstone):
    """Close an open claim that cannot have reached the adapter queue."""
    from .models import NSOProvisionTombstone

    now = timezone.now()
    NSOProvisionTombstone.objects.filter(
        provision_attempt_id=tombstone.provision_attempt_id,
        state="open",
        adapter_job_id="",
    ).update(state="closed", closed_at=now, updated_at=now)


def _reconcile_rejected_provision_claim(tombstone):
    """Close a claim only when the adapter has no earlier admission."""
    from . import adapter_client as client
    from .models import NSOProvisionTombstone

    try:
        evidence = client.get_provision_attempt(tombstone.provision_attempt_id)
    except client.AdapterError as exc:
        if exc.status_code != 404 and str(exc.code) != "404":
            return
    else:
        job_id = str((evidence or {}).get("job_id") or "")
        if job_id:
            NSOProvisionTombstone.objects.filter(
                provision_attempt_id=tombstone.provision_attempt_id,
                state="open",
                adapter_job_id="",
            ).update(adapter_job_id=job_id, updated_at=timezone.now())
        return

    _close_rejected_provision_claim(tombstone)


def _provision_management(device, instance, nso_name, onboarded_at):
    """Return the management row an onboarding creates, before the adapter's job id is known."""
    from .models import NSODeviceManagement

    return NSODeviceManagement(
        device=device,
        nso_instance=instance,
        nso_device_name=nso_name,
        onboarded_at=onboarded_at,
        onboard_status="provisioning",
    )


def _refused_management_add(device, instance, nso_name, onboarded_at):
    """Return why the operator may not add this onboarding's management row, before the adapter call.

    NetBox checks add constraints against a saved row: save the row the onboarding will create,
    check it, and roll it back.
    """
    from .management_lifecycle import save_management
    from .native_authorization import requesting_user, require_operator_add

    if requesting_user() is None:
        return ""
    try:
        with transaction.atomic():
            probe = save_management(_provision_management(device, instance, nso_name, onboarded_at))
            try:
                require_operator_add(probe)
            except PermissionsViolation as exc:
                return exc.message
            finally:
                transaction.set_rollback(True)
    except IntegrityError:
        # An identity conflict: the claim below reports it without creating a row.
        return ""
    return ""


def _submit_claimed_provision(instance, tombstone, result, *, claim_was_new, onboarded_at):
    """Send a claimed request and record its admission while the identity is locked."""
    from . import adapter_client as client
    from .models import NSOPlatformNedMapping, NSOProvisionTombstone

    device_id = tombstone.netbox_device_id
    nso_name = tombstone.nso_device_name
    job_id = ""
    try:
        with transaction.atomic():
            locked_device, conflict = _lock_provision_tombstone_identity(device_id, instance, nso_name)
            if conflict is not None:
                if claim_was_new:
                    _reconcile_rejected_provision_claim(tombstone)
                result["error"] = conflict
                return result

            tombstone = NSOProvisionTombstone.objects.get(provision_attempt_id=tombstone.provision_attempt_id)
            if tombstone.state != "open":
                result["error"] = "The provision attempt is already completing."
                return result

            from .management_lifecycle import save_management
            from .native_authorization import require_operator_add

            # The POST holds no device row lock: the management row is written after it.
            try:
                prov = client.provision_device(**tombstone.canonical_request)
            except client.AdapterError as exc:
                if not exc.definitely_not_enqueued:
                    raise
                _reconcile_rejected_provision_claim(tombstone)
                return _adapter_provision_failure(result, nso_name=nso_name, job_id="", exc=exc)
            job_id = str((prov or {}).get("job_id") or "")
            if not job_id:
                result["error"] = "Adapter did not return a provision job id."
                return result
            NSOProvisionTombstone.objects.filter(
                provision_attempt_id=tombstone.provision_attempt_id,
                state="open",
                adapter_job_id="",
            ).update(adapter_job_id=job_id)

            # The row owes no link while it provisions. The tombstone sweep records the terminal
            # outcome; a successful completion clears onboard_status, which makes the link owed.
            management = _provision_management(locked_device, instance, nso_name, onboarded_at)
            management.onboard_job_id = job_id
            # Its key can hold the NetBox device in the adapter until the first bind (#1930 rule C).
            management.provision_attempt_id = tombstone.provision_attempt_id
            row_savepoint = transaction.savepoint()
            save_management(management)
            try:
                require_operator_add(management)
            except PermissionsViolation as exc:
                # Only a constraint on adapter evidence (job id) or the row key reaches here; the
                # sweep settles the admitted attempt without a management row (tombstone path).
                transaction.savepoint_rollback(row_savepoint)
                result["permission_denied"] = exc.message
                return result
            transaction.savepoint_commit(row_savepoint)

            # Learn the platform-to-NED mapping from this onboard. The first explicit NED
            # becomes the default for later devices on the same platform.
            if locked_device.platform_id is not None:
                _, created = NSOPlatformNedMapping.objects.get_or_create(
                    platform_id=locked_device.platform_id,
                    defaults={"ned_id": tombstone.canonical_request["ned_id"]},
                )
                result["mapping_created"] = created
    except client.AdapterError as exc:
        return _adapter_provision_failure(result, nso_name=nso_name, job_id=job_id, exc=exc)
    except Exception as exc:
        return _provision_failure(result, nso_name=nso_name, job_id=job_id, exc=exc)

    result["ok"] = True
    result["provisioning"] = True
    result["job_id"] = job_id
    return result


@_deployment_guarded("provisioning")
def onboard_candidate(device, instance, *, ned_id=None, admin_state="unlocked", sync=True) -> dict:
    """Onboard one NetBox device into NSO (the write action).

    Resolves the NED from the explicit *ned_id* if given, else the device's platform
    mapping; resolves the management address via :func:`device_mgmt_addresses` (primary,
    or OOB when there is no primary yet) and passes BOTH to the adapter so its failover
    bootstrap picks the reachable one; **enqueues** the adapter's ``/devices/provision``
    job (create node, fetch host keys, unlock, sync from, and map the NetBox device under the
    attempt's link sequence) and immediately creates the NSODeviceManagement row in
    ``provisioning`` status. The row owes no link in that status, so its first bind waits until
    the tombstone sweep records successful completion.

    Provisioning is async because it can take minutes (probe an unreachable primary,
    bootstrap over OOB, then a full sync-from). This is longer than the plugin's adapter
    read timeout, which previously aborted the onboard mid-flight while NSO kept going.

    The platform-to-NED mapping is only a *default*: passing ``ned_id`` overrides it,
    so an operator can onboard with a different NED (software version / testing) or
    onboard a device whose platform has no mapping at all.

    Returns ``{"ok", "error", "provisioning", "job_id", "managed"}``. ``ok=False`` with a
    populated ``error`` for the pre-flight failures (no NED / no primary IP / already
    managed) or an adapter enqueue failure; ``ok=True, provisioning=True`` once the job is
    queued and the row exists (the device is not yet managed because the job is still running).
    """
    from .models import (
        OPEN_PROVISION_NAME_CONSTRAINT,
        NSOPlatformNedMapping,
        NSOProvisionTombstone,
    )

    result = {"ok": False, "error": None, "provisioning": False, "job_id": None, "managed": False}

    chosen_ned = (ned_id or "").strip()
    if not chosen_ned and device.platform_id is not None:
        mapping = NSOPlatformNedMapping.objects.filter(platform_id=device.platform_id).first()
        if mapping is not None:
            chosen_ned = mapping.ned_id
    if not chosen_ned:
        result["error"] = "No NED selected. Pick a NED or add a Platform to NED mapping for a default."
        return result
    # Default to the primary (in-band) address; fall back to OOB when a freshly-deployed box
    # has no primary yet. Both are resolved by the shared device_mgmt_addresses helper and sent
    # to the adapter, whose failover bootstrap probes the primary and switches to OOB if it is
    # unreachable. The plugin never decides reachability, so onboarding cannot diverge from the
    # failover loop. Require at least one address (no way to reach the device otherwise).
    primary_address, oob_address = device_mgmt_addresses(device)
    address = primary_address or oob_address
    if address is None:
        result["error"] = "Device has no primary or OOB IP. NSO needs an address to reach it."
        return result
    # NSO device names cannot contain spaces, slashes, or similar characters.
    nso_name = normalize_nso_device_name(device.name)

    # OOB rides along as the failover fallback. A fresh device's primary loopback is
    # usually unreachable until NSO configures it, so the adapter onboards over OOB when primary
    # is down (and when there is no primary at all, ``address`` already IS the OOB above).
    request_body = {
        "nso_instance": instance.adapter_instance_id,
        "netbox_device_id": device.pk,
        "device_name": nso_name,
        "address": address,
        "ned_id": chosen_ned,
        "authgroup": _default_authgroup(),
        "admin_state": admin_state,
        "sync": sync,
        "oob_ip": oob_address,
    }
    onboarded_at = timezone.now()
    refused = _refused_management_add(device, instance, nso_name, onboarded_at)
    if refused:
        result["permission_denied"] = refused
        return result
    try:
        with transaction.atomic():
            locked_device, conflict = _lock_provision_identity(device.pk, instance, nso_name)
            if conflict is not None:
                result["error"] = conflict
                return result

            tombstone, active_conflict, claim_was_new = _claim_provision_attempt(
                locked_device,
                instance,
                nso_name,
                request_body,
            )
            if active_conflict is not None and active_conflict.get("reason") == "retirement_pending":
                return _provision_conflict(result, message=RETIREMENT_PENDING_MESSAGE, detail=active_conflict)
            if active_conflict is not None:
                return _provision_conflict(
                    result,
                    message="A different provision attempt is already active for this device or NSO name.",
                    detail=active_conflict,
                )
    except IntegrityError as exc:
        constraint = getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
        if constraint != OPEN_PROVISION_NAME_CONSTRAINT:
            raise
        active = NSOProvisionTombstone.objects.filter(
            state="open",
            nso_instance=instance.adapter_instance_id,
            nso_device_name=nso_name,
        ).first()
        return _provision_conflict(
            result,
            message="A different provision attempt is already active for this device or NSO name.",
            detail=_provision_attempt_detail(active) if active is not None else None,
        )
    return _submit_claimed_provision(
        instance, tombstone, result, claim_was_new=claim_was_new, onboarded_at=onboarded_at
    )


@_deployment_guarded("provisioning")
def advance_provisioning(mgmt) -> dict:
    """Delegate one UI poll to the fenced provision-attempt sweep and report its row.

    Returns ``{"status", "error"}``, the onboard state ("ready"/"provisioning"/
    "provision_failed", or "deleted" when the row is gone), plus ``poll_error`` when the poll
    itself failed, so the dashboard can tell a transient adapter outage from "still running".
    """
    if mgmt.onboard_status != "provisioning":
        return {"status": mgmt.onboard_status or "ready", "error": mgmt.onboard_error}

    from .adapter_client import AdapterError, public_error_message
    from .models import NSODeviceManagement, NSOProvisionTombstone
    from .provision_lifecycle import sweep_provision_tombstones

    # An attempt whose admitted job id was rolled back still tracks this row, so an empty
    # adapter_job_id stays recoverable; no attempt at all can never complete the row.
    attempts = list(
        NSOProvisionTombstone.objects.filter(
            netbox_device_id=mgmt.device_id,
            nso_instance=mgmt.nso_instance.adapter_instance_id,
            nso_device_name=mgmt.nso_device_name,
            adapter_job_id__in=("", mgmt.onboard_job_id),
        )
        .exclude(state="closed")
        .order_by("created_at", "provision_attempt_id")
    )
    tombstone = next(
        (row for row in attempts if row.adapter_job_id == mgmt.onboard_job_id),
        attempts[0] if attempts else None,
    )
    if tombstone is None:
        return _fail_untracked_provisioning(mgmt)

    try:
        sweep_provision_tombstones(tombstone.provision_attempt_id)
    except AdapterError as exc:
        return {"status": "provisioning", "poll_error": public_error_message(exc)}
    try:
        mgmt.refresh_if_same_source()
    except NSODeviceManagement.DoesNotExist:
        return {"status": "deleted", "error": None}
    return {"status": mgmt.onboard_status or "ready", "error": mgmt.onboard_error}


def _fail_untracked_provisioning(mgmt) -> dict:
    """Terminate a provisioning row that no open provision attempt can ever complete."""
    from .apply_state import lock_device_management
    from .management_lifecycle import save_management

    with transaction.atomic():
        current = lock_device_management(mgmt.device_id, pk=mgmt.pk)
        if current is None:
            return {"status": "deleted", "error": None}
        if current.onboard_status != "provisioning":
            return {"status": current.onboard_status or "ready", "error": current.onboard_error}
        logger.warning("advance_provisioning: no open provision attempt tracks management row %s", current.pk)
        current.onboard_status = "provision_failed"
        current.onboard_error = "No provision attempt is tracking this onboard."
        save_management(current, update_fields=["onboard_status", "onboard_error"])
        return {"status": "provision_failed", "error": current.onboard_error}


def advance_stale_onboarding_rows(*, deadline: float, rotation: dict | None = None) -> tuple:
    """Delegate the periodic backstop to the sole provision completion owner."""
    from .provision_lifecycle import sweep_provision_tombstones

    return sweep_provision_tombstones(deadline=deadline, rotation=rotation)


def manage_existing(device, instance, nso_device_name) -> dict:
    """Bring an already-in-NSO device under plugin management (no provisioning).

    For a device that exists in BOTH NSO and NetBox but has no NSODeviceManagement
    record ("external"): just create the management row. A new row owes its adapter
    link, which binds the device, replaces its control state and admits a sync:
    there is nothing to provision because the NSO node already exists.

    Returns ``{"ok", "error", "managed"}``.
    """
    from .models import NSODeviceManagement

    result = {"ok": False, "error": None, "managed": False}

    name = (nso_device_name or "").strip()
    if not name:
        result["error"] = "Missing NSO device name."
        return result
    if NSODeviceManagement.objects.filter(device=device).exists():
        result["error"] = "Device is already managed by NSO."
        return result
    clash = (
        NSODeviceManagement.objects.filter(nso_instance=instance, nso_device_name=name).exclude(device=device).first()
    )
    if clash is not None:
        result["error"] = f"NSO device name '{name}' is already managed for {clash.device} on this instance."
        return result

    try:
        from .management_lifecycle import save_management

        management = save_management(
            NSODeviceManagement(
                device=device,
                nso_instance=instance,
                nso_device_name=name,
            )
        )
    except Exception as exc:
        logger.exception("manage_existing: creating the management row for %s failed", name)
        result["error"] = f"Could not create the management row ({type(exc).__name__}); see the server log."
        return result
    from .native_authorization import require_operator_add

    # NetBox save-then-verify: the operator scope rolls the new row back.
    require_operator_add(management)

    result["ok"] = True
    result["managed"] = True
    return result


def _candidates(by_id, matched_ids, mappings) -> list[dict]:
    """NetBox devices onboardable now: active + a management IP + not in NSO + mappable.

    A management IP is the primary OR the OOB address (a freshly-deployed box may only have
    OOB yet) — resolved by the shared :func:`device_mgmt_addresses`, so candidacy uses the same
    addresses onboarding will provision over. The device's platform must have a platform→NED
    mapping. The mapping filters to devices we plausibly have a NED for (so servers /
    unmanageable platforms are excluded) — it is NOT a hard NED choice: the operator can still
    pick any NED in the picker. ``ned_id`` is the mapped default shown pre-selected there;
    ``oob_only`` flags a device that would onboard over OOB (no primary yet).
    """
    candidates = []
    for d in by_id.values():
        if d.id in matched_ids:
            continue
        if (d.status or "") != "active":
            continue
        primary, oob = device_mgmt_addresses(d)
        mgmt_ip = primary or oob
        if mgmt_ip is None:
            continue
        # Require a platform→NED mapping — filters out platforms we have no NED for
        # (servers, etc.). The picker still lets the operator override the NED.
        if d.platform_id is None or d.platform_id not in mappings:
            continue
        candidates.append(
            {
                "device": d,
                "platform": d.platform,
                "ned_id": mappings.get(d.platform_id, "") if d.platform_id is not None else "",
                "mgmt_ip": mgmt_ip,
                "oob_only": primary is None,
            }
        )
    candidates.sort(key=lambda e: e["device"].name or "")
    return candidates
