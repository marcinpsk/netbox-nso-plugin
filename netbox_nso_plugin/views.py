# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
import contextlib
import copy
import json
import logging
import re
import time
from dataclasses import dataclass
from types import MappingProxyType
from uuid import uuid4

from dcim.models import Device
from django.apps import apps
from django.contrib import messages
from django.core import signing
from django.core.exceptions import BadRequest, ObjectDoesNotExist, PermissionDenied, ValidationError
from django.db import DatabaseError, transaction
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from netbox.object_actions import AddObject, BulkDelete, BulkExport
from netbox.views import generic
from netbox.views.generic.feature_views import ObjectChangeLogView, ObjectJournalView
from utilities.exceptions import PermissionsViolation
from utilities.forms import restrict_form_fields
from utilities.views import ViewTab, register_model_view

from .adapter_client import AdapterError, PreflightStale, public_error_message
from .apply_settlement import apply_stream_partition, promoted_stream_coverage
from .deployment import DeploymentQuiesced
from .filters import (
    NSODerivedIntentTemplateFilterSet,
    NSODeviceManagementFilterSet,
    NSOInstanceFilterSet,
    NSOInterfaceStateFilterSet,
    NSOLinkRoleAssignmentFilterSet,
    NSOLinkRoleFilterSet,
    NSOPlatformNedMappingFilterSet,
)
from .forms import (
    AdapterConnectionForm,
    NSOBgpPeerGreenfieldForm,
    NSODerivedIntentTemplateForm,
    NSODeviceManagementForm,
    NSOFailoverSettingsForm,
    NSOInstanceForm,
    NSOInterfaceMtuStateForm,
    NSOLinkRoleAssignmentForm,
    NSOLinkRoleForm,
    NSOLoggingHostStateForm,
    NSOLoggingLevelStateForm,
    NSOPlatformNedMappingForm,
    NSOSnmpCommunityStateForm,
    NSOSnmpHostStateForm,
    NSOSnmpSystemInfoStateForm,
    NSOSnmpV3UserStateForm,
    NSOSubinterfaceCreateForm,
    NSOSVICreateForm,
    NSOVaultSettingsForm,
)
from .intent_state import IntentTransactionNoOp as _IntentTransactionNoOp
from .models import (
    AdapterConnection,
    NSOBFDInterfaceState,
    NSOBGPPeerState,
    NSOBGPPeerTemplateState,
    NSOBGPRouterState,
    NSODerivedIntentTemplate,
    NSODeviceManagement,
    NSOFailoverSettings,
    NSOInstance,
    NSOInterfaceIPState,
    NSOInterfaceMtuState,
    NSOInterfaceState,
    NSOISISInstanceState,
    NSOISISInterfaceState,
    NSOL2SapState,
    NSOLACPBundleState,
    NSOLinkRole,
    NSOLinkRoleAssignment,
    NSOLoggingHostState,
    NSOLoggingLevelState,
    NSOOSPFInstanceState,
    NSOOSPFInterfaceState,
    NSOPlatformNedMapping,
    NSORedistributionState,
    NSORoutePolicyState,
    NSOSnmpCommunityState,
    NSOSnmpHostState,
    NSOSnmpSystemInfoState,
    NSOSnmpV3UserState,
    NSOStaticRouteState,
    NSOSubinterfaceState,
    NSOSVIState,
    NSOSwitchportState,
    NSOVaultSettings,
    NSOVLANState,
)
from .native_authorization import permissions_violation, shared_operation
from .native_lookup import operator_lookup, require_operator_view
from .ownership_grants import OwnershipGrant
from .ownership_planner import OwnershipNotQualified
from .request_authorization import (
    AuthorizedGenericView,
    AuthorizedView,
    Collection,
    DeviceRead,
    EndpointPolicy,
    Instance,
    Management,
    Onboarding,
    OverlayFamily,
    OverlayRow,
    SettlementIssueAcknowledgement,
    generic_policy,
    may_acknowledge_settlement,
    parse_object_id,
    permitted_instance,
    shared_vlan_rename,
)
from .signals import _STATIC_ROUTE_ARMED_FIELDS, LOCAL_PUSH_BLOCK_REASONS, _schedule_intent_push
from .tables import (
    NSODerivedIntentTemplateTable,
    NSODeviceManagementTable,
    NSOInstanceTable,
    NSOInterfaceStateTable,
    NSOLinkRoleAssignmentTable,
    NSOLinkRoleTable,
    NSOPlatformNedMappingTable,
)

logger = logging.getLogger(__name__)

_PUBLIC_DEPLOYMENT_ERROR = "Intent deployment is temporarily unavailable. See the server log."


def _public_refresh_error(exc) -> str:
    """Return fixed public text for a failed adapter-backed refresh."""
    return public_error_message(exc) if isinstance(exc, AdapterError) else _PUBLIC_DEPLOYMENT_ERROR


def _device_nso_tab_url(device_pk):
    """Return the URL for the NSO tab on a device detail page."""
    return reverse("dcim:device_nso", kwargs={"pk": device_pk})


def _device_capabilities_url(device_pk):
    """Return the URL for a device's route-policy capabilities page."""
    return reverse("plugins:netbox_nso_plugin:route_policy_capabilities", kwargs={"device_pk": device_pk})


def _observe_live_read_state(device, mgmt):
    """READSEM S4 (D8b): fetch + observe the live per-family read-state on tab render.

    Runs beside ``get_device`` on its own SHORT budget (R5-5) with SEPARATE failure
    handling — a hung/absent read-state endpoint (incl. the S3 route-404) leaves the
    sync cache valid while family chips fall back to persisted rows. On success the
    observed states upsert through the R6-3 observe-only protocol (never adopts; a
    newer incarnation only sets the durable reset-pending marker). Returns
    ``(unknown_families, families_version_mismatch)`` for the tab's banners.
    """
    from . import adapter_client as client
    from .adapter_client import AdapterError
    from .families import ALL_FAMILY_KEYS, FAMILIES_VERSION
    from .jobs import lock_waits_until, skipped_on_lock_timeout
    from .link_runner import DIVERGENT_REQUEST_LOCK_SECONDS
    from .read_gate import observe_aggregate

    try:
        rs_doc = client.get_device_read_state(mgmt.adapter_device_id)
    except AdapterError as exc:
        logger.debug("read-state unavailable for device %s: %s", device.pk, exc)
        return [], None
    families = rs_doc.get("families") or {}
    try:
        # A page render waits for the row lock no longer than its link request does.
        with (
            skipped_on_lock_timeout(f"NSO tab skipped the read-state observation of management row {mgmt.pk}"),
            lock_waits_until(time.monotonic() + DIVERGENT_REQUEST_LOCK_SECONDS),
        ):
            observe_aggregate(mgmt, families, epoch=mgmt.adapter_device_id)
    except Exception:  # noqa: BLE001 — the tab must never 500 on read-state bookkeeping
        logger.exception("read-state observation failed for device %s", device.pk)
    try:
        mgmt.refresh_for_its_device()
    except type(mgmt).DoesNotExist:
        # The row was deleted or moved to another device during this render: the page shows the state it read.
        return [], None
    unknown = [{"family": f, "read_state": families[f]} for f in sorted(set(families) - set(ALL_FAMILY_KEYS))]
    mismatch = None
    served_version = rs_doc.get("families_version")
    if served_version is not None and served_version != FAMILIES_VERSION:
        mismatch = {"served": served_version, "expected": FAMILIES_VERSION}
        logger.warning(
            "adapter families_version %s != plugin %s — update the older side", served_version, FAMILIES_VERSION
        )
    return unknown, mismatch


class NSOObjectChangeLogView(AuthorizedGenericView, ObjectChangeLogView):
    """NetBox's change log for a plugin object; it restricts the object by the view action."""

    policy = generic_policy(mutate=())


class NSOObjectJournalView(AuthorizedGenericView, ObjectJournalView):
    """NetBox's journal for a plugin object; it restricts the object by the view action."""

    policy = generic_policy(mutate=())


# ── Device NSO Tab (registered into dcim.Device detail) ──────────────────────


def _serving_adapter_device(mgmt, adapter_device):
    """Return *adapter_device* when it serves the row's link (a page render).

    Otherwise request a link for a served row, reload the row so that the page shows the
    pending link, and return None.
    """
    from . import link_runner
    from .jobs import skipped_on_lock_timeout

    owned = {mgmt.device_id: [adapter_device]} if adapter_device is not None else {}
    current = link_runner.current_adapter_device(mgmt, owned)
    if current is None and not (mgmt.link_owed or mgmt.onboard_status or mgmt.link_claim_token):
        with skipped_on_lock_timeout(f"NSO tab skipped the link request of management row {mgmt.pk}"):
            link_runner.request_divergent_link(mgmt)
        try:
            # The whole row for the page: markers and identity that a concurrent read or link wrote.
            mgmt.refresh_for_its_device()
        except NSODeviceManagement.DoesNotExist:
            logger.info("NSO tab: management row %s was deleted or moved to another device during the render", mgmt.pk)
    return current


@register_model_view(Device, name="nso", path="nso")
class DeviceNSOTabView(AuthorizedGenericView, generic.ObjectView):
    """NSO tab on the Device detail page — shows management status, actions, and compliance."""

    policy = EndpointPolicy(DeviceRead(), "read")
    queryset = Device.objects.all()
    template_name = "netbox_nso_plugin/device_nso_tab.html"
    tab = ViewTab(
        label="NSO",
        weight=551,  # right after Console Ports (550)
    )

    def get_extra_context(self, request, instance):
        """Counts-first, read-only tab render.

        Per-category counts come from persisted NSO*State (cheap aggregates — NO
        adapter calls, NO reconcile writes), so opening the tab is instant even for a
        2000+ interface device. Rows load lazily when a category is expanded
        (:class:`NSOCategoryView`). The persisted cache is refreshed off-render by the
        sync-complete background job. A single cheap ``get_device()`` drives the
        connection / last-sync banner and is the only adapter touch here.
        """
        from .adapter_client import AdapterError
        from .device_intend import acquisition_outcomes
        from .refusal_display import settlement_stall_projection
        from .settlement_display import acknowledgement_history, stall_exit
        from .summary import category_summaries, execution_summaries
        from .template_content import _STATUS_BADGE

        device = instance
        mgmt = self.target.management

        # Give the fenced provision tombstone sweep another completion opportunity. A transient
        # attempt lookup error leaves the row provisioning and never breaks the render.
        if mgmt is not None and mgmt.onboard_status == "provisioning":
            from .onboarding import advance_provisioning

            try:
                advance_provisioning(mgmt)
            except Exception:  # noqa: BLE001 — the tab must never 500 on a self-heal poll
                logger.debug("NSO tab self-heal failed for device %s", device.pk, exc_info=True)

        adapter_error = None
        adapter_error_code = None
        intent_drift = []
        failover = None
        device_capability = None
        read_state_unknown = []
        families_version_mismatch = None
        if mgmt is not None and mgmt.adapter_device_id is not None:
            from . import adapter_client as client
            from .intent_drift import compute_intent_drift
            from .sync_cache import parse_adapter_timestamp, refresh_sync_cache

            try:
                adapter_device = client.get_device(mgmt.adapter_device_id)
                if _serving_adapter_device(mgmt, adapter_device) is not None:
                    refresh_sync_cache(mgmt, adapter_device)
                # Mgmt-IP failover status (active address / last probe / OOB health) — None when
                # the device has no failover row (no primary/OOB IPs pushed yet). Parse the ISO
                # timestamps to datetimes so the template's |date filter can format them.
                failover = adapter_device.get("failover")
                if failover:
                    for key in ("last_probe_at", "last_switch_at", "oob_health_checked_at"):
                        if failover.get(key):
                            failover[key] = parse_adapter_timestamp(failover[key], key)
                # Surface adapter↔NetBox split-brain (orphaned intent) — only renders if any.
                intent_drift = compute_intent_drift(device, mgmt)
            except AdapterError as exc:
                adapter_error = public_error_message(exc)
                adapter_error_code = exc.code
                logger.debug("Adapter unavailable for device %s: %s", device.pk, exc)
                if exc.code == "not_found":
                    _serving_adapter_device(mgmt, None)

            # Capability transparency (I2): the device_capability matrix's unsupported/skipped
            # rows for this device's (ned, sw) — recorded reactively when a prior apply's intent
            # was rejected by the NED. A cheap cache-only read that fails open, so it never breaks
            # the tab; only surfaced when the adapter is reachable and there are real gaps.
            # source='read' rows (H3: per-scope read-support fed by the live read probe) describe
            # mirror completeness, not rejected applies — this banner's wording is apply-specific,
            # so they render on the capabilities page instead (and still warn via apply-preflight).
            if adapter_error is None:
                read_state_unknown, families_version_mismatch = _observe_live_read_state(device, mgmt)

            if adapter_error is None:
                cap = client.get_device_capability(mgmt.adapter_device_id, refresh=False)
                if cap.get("known"):
                    gaps = [
                        e
                        for e in cap.get("elements", [])
                        if e.get("status") in ("unsupported", "skipped") and e.get("source") != "read"
                    ]
                    if gaps:
                        device_capability = {
                            "ned_id": cap.get("ned_id", ""),
                            "sw_version": cap.get("sw_version", ""),
                            "gaps": gaps,
                        }

        from .drain import degraded_deletions

        try:
            deletion_records = degraded_deletions(device.pk)
        except Exception:  # noqa: BLE001 (optional tab data must not break the render)
            logger.debug("Degraded deletion read failed for device %s", device.pk, exc_info=True)
            deletion_records = []

        stall = settlement_stall_projection(mgmt)
        from .link_runner import link_state

        return {
            "mgmt": mgmt,
            "link_status": link_state(mgmt) if mgmt is not None else None,
            "intend_outcomes": acquisition_outcomes(mgmt),
            "nso_categories": category_summaries(device, mgmt),
            "execution_summaries": execution_summaries(mgmt),
            "settlement_stall": stall,
            "settlement_exit": stall_exit(mgmt, stall),
            "settlement_history": acknowledgement_history(mgmt),
            "can_acknowledge_settlement": may_acknowledge_settlement(request.user, mgmt),
            "adapter_error": adapter_error,
            "adapter_error_code": adapter_error_code,
            "intent_drift": intent_drift,
            # §4.3(c): a deletion that left the device configured. Durable, adapter-free and
            # cleared by the acknowledgement command alone, so it renders on every tab load
            # until an operator answers for it.
            "degraded_deletions": deletion_records,
            "failover": failover,
            "device_capability": device_capability,
            # READSEM S4 (D8/D10): honored by EVERY render path — including the
            # adapter-down persisted-rows fallback (R12: durable reset knowledge).
            "read_reset_pending": bool(
                mgmt is not None
                and (
                    mgmt.source_rekey_pending
                    or mgmt.reset_pending_born is not None
                    or mgmt.reset_pending_source_epoch is not None
                )
            ),
            "read_state_unknown": read_state_unknown,
            "families_version_mismatch": families_version_mismatch,
            "status_badge": _STATUS_BADGE,
        }


# ── Lazy category load: rows for one expanded category (HTML fragment) ─────────


def _can_change_bgp_router(user, state):
    from netbox_routing.models import BGPRouter

    return (
        state.bgp_router_id is not None
        and user.has_perm("netbox_nso_plugin.change_nsodevicemanagement")
        and user.has_perm("netbox_routing.change_bgprouter")
        and NSODeviceManagement.objects.restrict(user, "change").filter(pk=state.management_id).exists()
        and BGPRouter.objects.restrict(user, "change").filter(pk=state.bgp_router_id).exists()
    )


_AUTO_DISCOVERED_RIR = "NSO Auto-Discovered"


def _prepare_bgp_edit(user, family, state):
    # The NativeWriter authorizes the peer and every row the edit creates; the router owner rule stays here.
    if family == "bgp_router" and not _can_change_bgp_router(user, state):
        raise PermissionDenied
    if family == "bgp_router":
        state.router_id = str(state.bgp_router.router_id or "")


def _visible_bgp_router_states(user, device=None):
    from django.db.models import Q
    from netbox_routing.models import BGPRouter

    visible = BGPRouter.objects.restrict(user, "view").values("pk")
    states = (
        NSOBGPRouterState.objects.restrict(user, "view")
        .filter(
            Q(bgp_router__isnull=True) | Q(bgp_router_id__in=visible),
        )
        .select_related("management", "bgp_router__asn")
        .order_by("asn_str")
    )
    return states.filter(management__device=device) if device is not None else states


def _bgp_router_display_scopes(state):
    from .bgp_router_content import router_content

    try:
        return router_content(state)["scopes"]
    except ValueError:
        return []


def _bgp_peer_observations(management_id):
    """Index published peer observations by canonical router, VRF, and address."""
    from .bgp_reconciler import canonical_bgp_peer_identity
    from .comparison_values import observed_items
    from .models import NSOFamilyObservation

    document = (
        NSOFamilyObservation.objects.filter(read_state__management_id=management_id, read_state__family="bgp")
        .values_list("document", flat=True)
        .first()
    )
    peers = {}
    for router in observed_items(document or {}, "routers"):
        for scope in observed_items(router, "scope"):
            for peer in observed_items(scope, "peer"):
                try:
                    identity = canonical_bgp_peer_identity(router["asn"], scope.get("vrf") or "", peer["peer_address"])
                except ValueError:
                    continue  # An entry outside the standard notation matches no state.
                if identity not in peers:
                    peers[identity] = dict(peer)
                elif peer.get("enabled") is True:
                    peers[identity]["enabled"] = True
    return peers


def _bgp_peer_display_values(state, observations):
    """Display linked native intent or the matching published observation."""
    from .bgp_reconciler import canonical_bgp_peer_identity

    if state.bgp_peer_id:
        peer = state.bgp_peer
        return {"remote_as": str(peer.remote_as.asn) if peer.remote_as_id else None, "enabled": peer.enabled}
    try:
        identity = canonical_bgp_peer_identity(state.asn_str, state.vrf_name or "", state.peer_address_str)
    except ValueError:
        return {"remote_as": None, "enabled": None}
    peer = observations.get(identity, {})
    return {"remote_as": peer.get("remote_as"), "enabled": peer.get("enabled")}


def _bgp_peer_preview_detail(state, observations_by_management):
    """Show both peer leaves, including unavailable observation values."""
    values = _bgp_peer_grid_values(state, observations_by_management)
    remote = f"AS {values['remote_as']}" if values["remote_as"] is not None else "remote AS unavailable"
    enabled = values["enabled"]
    state = "state unavailable" if enabled is None else "enabled" if enabled else "disabled"
    return f"{remote}, {state}"


def _bgp_peer_grid_values(state, observations_by_management):
    """Reuse one published peer index for each management row in the grid."""
    if not state.bgp_peer_id and state.management_id not in observations_by_management:
        observations_by_management[state.management_id] = _bgp_peer_observations(state.management_id)
    return _bgp_peer_display_values(state, observations_by_management.get(state.management_id))


# "Accept" makes NetBox the source of truth, so it applies to values NetBox does not
# yet own (imported) and to drift (resolve). Already-owned states (in_sync, accepted,
# deploying, apply_failed) offer no Accept — that was the repeatable-no-op bug.
_UNOWNED_STATUSES = ("imported", "changed", "conflict")


def _ctx_has_unowned(ctx) -> bool:
    """Return True if any reconciled routing row in *ctx* is unowned/drifted (gates 'Accept All')."""
    lists = (
        "static_routes",
        "isis_interfaces",
        "isis_processes",
        "bgp_routers",
        "bgp_peers",
        "route_policy_states",
        "redistribution_states",
    )
    for key in lists:
        if any(getattr(r, "status", "") in _UNOWNED_STATUSES for r in ctx.get(key) or []):
            return True
    ospf = ctx.get("ospf_data") or {}
    for key in ("instances", "interfaces"):
        if any(getattr(r, "status", "") in _UNOWNED_STATUSES for r in ospf.get(key) or []):
            return True
    return False


def _persisted_category_context(device, mgmt, key: str) -> dict:
    """Build a reconcile-on-expand category's display context from persisted state only.

    What renders when the reconcile cannot run: the device is unlinked
    (adapter_device_id is None) or the adapter errored. reconcile_category
    returns an empty context in both cases, and a panel keyed off that context
    reads "nothing configured" while NetBox is holding rows for it — an operator
    who unlinks a device watches their accepted config vanish. The grid
    categories already render from persisted state for exactly this reason
    (_grid_payload); these are the remaining server-rendered panels. Every value
    the six templates render is a model column, so the DB can serve all of it.
    """
    from .models import (
        NSOInterfaceIPState,
        NSOInterfaceMtuState,
        NSOLACPBundleState,
        NSOLoggingHostState,
        NSOSnmpCommunityState,
        NSOSnmpHostState,
        NSOSnmpSystemInfoState,
        NSOSnmpV3UserState,
        NSOSwitchportState,
    )

    def by_mgmt(model, *related):
        if mgmt is None:
            return []
        qs = model.objects.filter(management=mgmt)
        return list(qs.select_related(*related) if related else qs)

    if key == "interface_ips":
        # Keyed on interface, not management — the one overlay that survives even
        # a deleted management row.
        return {
            "interface_ips": list(
                NSOInterfaceIPState.objects.filter(interface__device=device).select_related("interface")
            )
        }
    if key == "interface_mtu":
        return {"interface_mtu_states": by_mgmt(NSOInterfaceMtuState, "interface")}
    if key == "lacp":
        bundles = (
            [] if mgmt is None else list(NSOLACPBundleState.objects.filter(management=mgmt).select_related("interface"))
        )
        return {"lacp_bundle_states": bundles}
    if key == "logging":
        return {
            "logging_data": {
                "hosts": by_mgmt(NSOLoggingHostState),
                "local_levels": (
                    NSOLoggingLevelState.objects.filter(management=mgmt).first() if mgmt is not None else None
                ),
            }
        }
    if key == "snmp":
        # snmp_value_compare is device-platform-derived, not payload-derived — without
        # it the Vault/Harvest affordances silently degrade.
        from .template_content import _snmp_value_compare_supported

        return {
            "snmp_data": {
                "communities": by_mgmt(NSOSnmpCommunityState),
                "v3_users": by_mgmt(NSOSnmpV3UserState),
                "hosts": by_mgmt(NSOSnmpHostState),
                "system_info": (
                    NSOSnmpSystemInfoState.objects.filter(management=mgmt).first() if mgmt is not None else None
                ),
                "snmp_value_compare": _snmp_value_compare_supported(device),
            }
        }
    if key == "switchport":
        states = (
            []
            if mgmt is None
            else list(
                NSOSwitchportState.objects.filter(management=mgmt)
                .select_related("interface", "untagged_vlan")
                .prefetch_related("tagged_vlans")
            )
        )
        return {"switchport_states": states}
    return {}


class NSOCategoryCountsView(AuthorizedView):
    """JSON of every category's live counts for the device NSO tab.

    The tab renders the category header badges (total / drift / pending apply / in sync)
    server-side at page load. After a Sync/Detect-Drift/Apply, the rows can clear but the
    headers stay stale until a full reload — so the JS re-fetches these counts and rewrites
    the badges in place. Read-only aggregate over NSO*State (same source as the tab render).

    URL: /plugins/nso/devices/<pk>/category-counts/
    """

    policy = EndpointPolicy(DeviceRead("device_pk"), "read")

    def get(self, request, device_pk):
        """Return {categories: {key: {total, drift, pending, read}}, reset_pending}.

        ``read`` is the D10 per-category read chip (None = healthy/no chip) so the
        dynamic renderBadges path keeps chips honest across the
        ``nso:refresh-categories`` rebuild; ``reset_pending`` is the device-wide
        R11/R12 marker (the JS shows/keeps the reset banner from it).
        """
        from .summary import category_summaries

        device, mgmt = self.target.device, self.target.management
        out = {
            c["key"]: {
                "total": c["counts"].get("total", 0),
                "drift": c["counts"].get("drift", 0),
                "pending": c["counts"].get("pending", 0),
                "read": c.get("read"),
            }
            for c in category_summaries(device, mgmt)
        }
        return JsonResponse(
            {
                "categories": out,
                "reset_pending": bool(
                    mgmt is not None
                    and (
                        mgmt.source_rekey_pending
                        or mgmt.reset_pending_born is not None
                        or mgmt.reset_pending_source_epoch is not None
                    )
                ),
            }
        )


# Each category maps to the independent push scopes shown on its banner.
_CATEGORY_PUSH_SCOPES = {
    "bgp": ("bgp",),
    "static": ("static_route",),
    "subinterface": ("subinterface",),
    "svi": ("svi",),
    "redistribution": ("ospf", "isis", "bgp"),
}
_PUSH_SCOPE_LABELS = {"ospf": "OSPF", "isis": "IS-IS", "bgp": "BGP"}
_PUBLIC_PUSH_REASONS = LOCAL_PUSH_BLOCK_REASONS | frozenset(
    {
        "backfill_carries_deletions",
        "backfill_missing_route_id",
        "backfill_only_unsupported",
        "device_claimed",
        "duplicate_deleted_route_id",
        "duplicate_route_id",
        "duplicate_triple",
        "fence_shut",
    }
)


# How definite a recorded push failure is. Only `configuration_error` is raised before a
# request is ever built, so it is the only code that PROVES nothing was sent.
# `nso_unreachable` does not: the client maps every generic RequestException to it,
# including a socket that drops after the body went out, and `nso_timeout` likewise leaves
# a PUT that may have committed and auto-applied. Both are unknown, not unsent — claiming
# either way would state an outcome nobody observed.
# A `validation_error` with a reason in LOCAL_PUSH_BLOCK_REASONS is raised before any request, so it is unsent too.
_PUSH_UNSENT_CODES = frozenset({"configuration_error"})
_PUSH_UNKNOWN_CODES = frozenset({"nso_unreachable", "nso_timeout", ""})
_PUSH_HEADLINES = {
    "blocked_owned_row": "An owned row fails identity validation, so NetBox did not send the snapshot.",
    "blocked_bgp_router": "Router ownership or membership is incomplete. NetBox did not send the BGP snapshot.",
    "missing_bgp_peer": "An owned BGP peer has no linked native peer. NetBox did not send the BGP snapshot.",
    "rejected": "The adapter rejected the last intent push for this category — NetBox holds the edit, the device does not.",
    "unsent": "The last intent push for this category never reached the adapter — NetBox holds the edit, the device does not.",
    "unknown": "The last intent push for this category did not complete — whether the adapter stored it is unknown.",
}


def _push_error_kind(code, reason):
    """Classify a recorded push failure as rejected / unsent / unknown."""
    if code in _PUSH_UNSENT_CODES or (
        code == "validation_error" and type(reason) is str and reason in LOCAL_PUSH_BLOCK_REASONS
    ):
        return "unsent"
    if code in _PUSH_UNKNOWN_CODES:
        return "unknown"
    return "rejected"


def _category_push_error(key, mgmt):
    """Return all outstanding scope failures as one safe banner object."""
    scopes = _CATEGORY_PUSH_SCOPES.get(key)
    if scopes is None or mgmt is None:
        return None
    errors = [
        (scope, _scope_push_error(entry))
        for scope in scopes
        if isinstance(entry := (mgmt.intent_push_errors or {}).get(scope), dict)
    ]
    if not errors:
        return None
    if len(scopes) == 1:
        return errors[0][1]
    result = {
        field: "; ".join(f"{_PUSH_SCOPE_LABELS[scope]}: {error.get(field, '')}" for scope, error in errors)
        for field in ("code", "headline", "message", "attempt", "at")
    }
    result["detail"] = {}
    result["kind"] = next(
        kind for kind in ("unknown", "unsent", "rejected") if any(error["kind"] == kind for _scope, error in errors)
    )
    return result


def _scope_push_error(entry):
    """Classify one persisted failure and expose only fixed public text."""
    code = entry.get("code") if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", str(entry.get("code") or "")) else ""
    detail = entry.get("detail") if isinstance(entry.get("detail"), dict) else {}
    reason = detail.get("reason")
    kind = _push_error_kind(code, reason)
    headline_key = reason if kind == "unsent" and code == "validation_error" else kind
    public_detail = {"reason": reason} if type(reason) is str and reason in _PUBLIC_PUSH_REASONS else {}
    result = {
        "code": code,
        "message": (
            "Refresh BGP and Accept the router after reviewing its router ID and scope / AF membership. "
            "Relink missing native routers and add required child membership before retrying."
            if headline_key == "blocked_bgp_router"
            else "The server log names the row and the failed check."
            if headline_key in {"blocked_owned_row", "missing_bgp_peer"}
            else public_error_message(AdapterError("", code=code))
        ),
        "detail": public_detail,
        "kind": kind,
        "headline": _PUSH_HEADLINES[headline_key],
    }
    if type(entry.get("attempt")) is int and entry["attempt"] >= 0:
        result["attempt"] = entry["attempt"]
    if isinstance(entry.get("at"), str) and len(entry["at"]) <= 64:
        result["at"] = entry["at"]
    route_ids = entry.get("route_ids")
    if isinstance(route_ids, list) and all(type(route_id) is int for route_id in route_ids):
        result["route_ids"] = route_ids
    return result


def _lacp_member_rows(state):
    """Return one member list per bundle: the grid projects it once, and the members field reads the same rows."""
    from .lacp_topology import member_states

    if not hasattr(state, "_nso_lacp_members"):
        state._nso_lacp_members = list(member_states(state))
    return state._nso_lacp_members


def _isis_grid_sections(sections):
    """Include every registered IS-IS owner in the category grid."""
    from .refusal_registry import document_owner_specs

    result = {}
    for owner in document_owner_specs("isis"):
        section = sections[owner.model._meta.model_name]
        result[section["name"]] = {
            **section,
            "qs": lambda device, owner=owner, section=section: (
                owner.model.objects.filter(**{owner.device_lookup: device.pk})
                .select_related(*section["select_related"])
                .order_by(*section["ordering"])
            ),
        }
    return result


def _merged_iface_projection(iface, attr_states, mtu_states, sw_states, ip_states):
    """Roll up common owner projections across one interface's cells."""
    from .refusal_display import group_projection, row_projection

    projections = [
        row_projection(st, iface)
        for attribute in ("enabled", "description")
        if (st := attr_states.get((iface.id, attribute))) is not None
    ]
    projections.extend(
        row_projection(st)
        for st in (mtu_states.get(iface.id), sw_states.get(iface.id), *ip_states.get(iface.id, []))
        if st is not None
    )
    return group_projection(projections)


def _matching_peer_ip_state(state, candidates):
    """Return the unambiguous far-end address corresponding to *state*.

    A link-role allocation records ``peer_state`` explicitly. Brownfield imports do
    not, so fall back to a single same-family/VRF address, then to the one address in
    the local subnet. Ambiguous multi-address peers deliberately yield ``None``: the
    compact editor must never guess which far-end address an operator meant to change.
    """
    from ipaddress import ip_interface

    eligible = [
        candidate for candidate in candidates if candidate.family == state.family and candidate.vrf == state.vrf
    ]
    if state.peer_state_id:
        direct = next((candidate for candidate in eligible if candidate.pk == state.peer_state_id), None)
        if direct is not None:
            return direct
    if len(eligible) == 1:
        return eligible[0]
    try:
        network = ip_interface(state.address).network
        in_subnet = [candidate for candidate in eligible if ip_interface(candidate.address).ip in network]
    except ValueError:
        return None
    return in_subnet[0] if len(in_subnet) == 1 else None


def _interface_topology_payload(interfaces, ip_states, user):
    """Build cable/peer row metadata and an optional peer state per local IP.

    ``Interface.link_peers`` is NetBox's canonical cable-path traversal API. Only
    cabled interfaces invoke it, and peer Interface/Device plus Cable objects are
    then bulk-loaded for serialization. Far-end IP states are also loaded in one
    query so a peer on another device can participate in the two-ended editor.
    Peers, cables and far-end states load through *user*'s view restrictions.
    """
    from dcim.models import Cable, Interface
    from django.db.models import Q

    from .derived_intent import find_peer
    from .models import NSOInterfaceIPState

    raw_peers = {}
    for iface in interfaces:
        if iface.cable_id is not None:
            peer = find_peer(iface)
            if peer is not None:
                raw_peers[iface.pk] = peer.pk

    visible_devices = Device.objects.restrict(user, "view")
    peers = (
        Interface.objects.restrict(user, "view")
        .filter(pk__in=set(raw_peers.values()), device__in=visible_devices)
        .select_related("device")
        .in_bulk()
    )
    cables = Cable.objects.restrict(user, "view").in_bulk(
        {iface.cable_id for iface in interfaces if iface.cable_id is not None}
    )
    peer_states = {}
    states_by_peer = {}
    for state in (
        NSOInterfaceIPState.objects.filter(
            Q(interface__device__nso_management__isnull=True)
            | Q(interface__device__nso_management__in=NSODeviceManagement.objects.restrict(user, "view")),
            interface_id__in=set(peers),
        )
        .select_related("interface", "interface__device")
        .order_by("address")
    ):
        states_by_peer.setdefault(state.interface_id, []).append(state)

    links = {}
    for iface in interfaces:
        if iface.cable_id is None:
            continue
        cable = cables.get(iface.cable_id)
        peer = peers.get(raw_peers.get(iface.pk))
        links[iface.pk] = {
            "cable": (
                {"label": str(cable), "url": cable.get_absolute_url()}
                if cable is not None
                else {"label": f"Cable {iface.cable_id}", "url": None}
            ),
            "peer": (
                {
                    "id": peer.pk,
                    "name": peer.name,
                    "url": peer.get_absolute_url(),
                    "device": peer.device.name,
                    "device_url": peer.device.get_absolute_url(),
                }
                if peer is not None
                else None
            ),
        }
        if peer is None:
            continue
        candidates = states_by_peer.get(peer.pk, [])
        for state in ip_states.get(iface.pk, []):
            match = _matching_peer_ip_state(state, candidates)
            if match is not None:
                peer_states[state.pk] = match
    return links, peer_states


def _native_ip_by_state(ip_states):
    """Resolve each overlay to the matching native IPAddress, if one exists.

    Prefer an object assigned to the reporting interface, then an unassigned object,
    then any matching object (the conflict case). The latter is linkable for diagnosis
    but is not considered editable by :func:`_editable_native_ip` below.
    """
    from dcim.models import Interface
    from django.contrib.contenttypes.models import ContentType
    from ipam.models import IPAddress

    states = [state for values in ip_states.values() for state in values]
    if not states:
        return {}
    interface_type_id = ContentType.objects.get_for_model(Interface).pk
    candidates = {}
    for ip_obj in IPAddress.objects.filter(address__in={state.address for state in states}).select_related("vrf"):
        key = (str(ip_obj.address), ip_obj.vrf.name if ip_obj.vrf else "")
        candidates.setdefault(key, []).append(ip_obj)

    resolved = {}
    for state in states:
        matches = candidates.get((state.address, state.vrf), [])
        own = next(
            (
                ip_obj
                for ip_obj in matches
                if ip_obj.assigned_object_type_id == interface_type_id
                and ip_obj.assigned_object_id == state.interface_id
            ),
            None,
        )
        unassigned = next((ip_obj for ip_obj in matches if ip_obj.assigned_object_id is None), None)
        linked = own or unassigned or (matches[0] if matches else None)
        if linked is not None:
            resolved[state.pk] = linked
    return resolved


def _difference_value(scope, value):
    """Render one side of a difference row as readable text, never as a raw document."""
    from .device_differences import MISSING

    if value is MISSING:
        return str(value)
    if not isinstance(value, dict):
        return json.dumps(value, default=str)
    if scope == "ip":
        address = value.get("address")
        if not address:
            host = value.get("host")
            if not host:
                address = "invalid address"
            else:
                address = host if value.get("prefix_length") is None else f"{host}/{value['prefix_length']}"
        place = f" on {value['interface']}" if value.get("interface") else ""
        return f"{address}{place}" + (f" (VRF {value['vrf']})" if value.get("vrf") else "")
    names = ("description", "enabled") if scope == "interface" else sorted(value)
    return "; ".join(f"{name}: {json.dumps(value[name], default=str)}" for name in names if name in value)


class NSODeviceDifferencesView(AuthorizedView):
    """Render snapshot differences without an adapter read or a reconcile."""

    policy = EndpointPolicy(Management("view", by="device", device_view=True), "read")

    def get(self, request, pk):
        from django.core.paginator import Paginator

        from .device_differences import (
            KINDS,
            differences,
            identity_label,
            observation_snapshots,
        )
        from .device_intend import acquisition_outcomes, difference_choices, difference_index, intend_choices
        from .device_sync import NOT_SUPPORTED as SYNC_NOT_SUPPORTED
        from .device_sync import SYNC_SCOPES, SYNCABLE_KINDS, row_token
        from .ownership_planner import converted_scope_rules

        device, management = self.target.device, self.target.management
        scope = request.GET.get("scope", "")
        kind = request.GET.get("kind", "")
        snapshots = observation_snapshots(management)
        rows = differences(management, user=request.user, snapshots=snapshots)
        scoped = [row for row in rows if not scope or row.scope == scope]
        counts = {value: sum(row.kind == value for row in scoped) for value in KINDS}
        filtered = [row for row in scoped if not kind or row.kind == kind]
        css = {
            "netbox_only": "text-bg-info",
            "device_only": "text-bg-primary",
            "mismatch": "text-bg-warning text-dark",
            "ambiguous": "text-bg-danger",
            "unavailable": "text-bg-dark",
        }

        can_sync = self.target.allows("change")
        choices = intend_choices(management, request.user) if can_sync else []
        page = Paginator(filtered, 50).get_page(request.GET.get("page"))
        index = difference_index(choices)
        page.object_list = [
            {
                "scope": row.scope,
                "kind": row.kind,
                "css": css[row.kind],
                "identity": identity_label(row),
                "attribute": row.attribute,
                "netbox_value": _difference_value(row.scope, row.netbox_value),
                "device_value": _difference_value(row.scope, row.device_value),
                "reason": row.reason,
                "association_candidate": row.association_candidate,
                "token": row_token(row),
                "syncable": row.scope in SYNC_SCOPES and row.kind in SYNCABLE_KINDS,
                "sync_note": "" if row.scope in SYNC_SCOPES else SYNC_NOT_SUPPORTED,
                "intend_choices": difference_choices(row, index),
            }
            for row in page.object_list
        ]
        compared = sorted(converted_scope_rules())
        return render(
            request,
            "netbox_nso_plugin/categories/differences.html"
            if request.headers.get("X-Requested-With") == "XMLHttpRequest"
            else "netbox_nso_plugin/device_differences.html",
            {
                "device": device,
                "object": device,
                "page_obj": page,
                "scope": scope,
                "kind": kind,
                "scopes": compared,
                "counts": counts,
                "snapshots": [snapshots[family] for family in sorted(snapshots)],
                "can_sync": can_sync,
                "sync_scopes": [value for value in compared if value in SYNC_SCOPES],
                "intend_choices": choices,
                "intend_outcomes": acquisition_outcomes(management),
            },
        )


_SYNC_TARGET = Management("change", by="device", device_view=True)
_MALFORMED_SYNC_SELECTION = "The Sync from NSO selection is malformed."


class NSODeviceIntendPreviewView(AuthorizedView):
    """Preview explicit native intent acquisition."""

    policy = EndpointPolicy(_SYNC_TARGET, "adapter_action")

    def post(self, request, pk):
        from .forms import IntendSelectionForm
        from .intent_acquisition import IntendResult, preview_intend

        device, management = self.target.device, self.target.management
        form = IntendSelectionForm(request.POST, management=management, user=request.user)
        selection = ()
        if form.is_valid():
            selection = form.cleaned_data["selection"]
            result = preview_intend(management, request.user, selection)
        else:
            result = IntendResult("refused", "No acquisition occurred. " + " ".join(form.non_field_errors()))
        response = render(
            request,
            "netbox_nso_plugin/device_intend_preview.html",
            {"object": device, "device": device, "result": result, "requested": selection},
        )
        response["Cache-Control"] = "no-store"
        return response


class NSODeviceIntendConfirmView(AuthorizedView):
    """Confirm the signed acquisition preview."""

    policy = EndpointPolicy(_SYNC_TARGET, "adapter_action")

    def post(self, request, pk):
        from .intent_acquisition import confirm_intend

        device, management = self.target.device, self.target.management
        result = confirm_intend(management, request.user, request.POST.get("confirmation", ""))
        response = render(
            request,
            "netbox_nso_plugin/device_intend_preview.html",
            {"object": device, "device": device, "result": result},
        )
        response["Cache-Control"] = "no-store"
        return response


class NSODeviceSyncPreviewView(AuthorizedView):
    """Read the selected scopes again and show the Sync from NSO plan. NetBox does not change."""

    policy = EndpointPolicy(_SYNC_TARGET, "adapter_action")

    def post(self, request, pk):  # noqa: D102
        from .device_differences import observation_snapshots
        from .device_sync import SyncReadFailed, SyncSelection, SyncSelectionError, preview_sync

        device, management = self.target.device, self.target.management
        try:
            selection = SyncSelection.from_post(request.POST)
        except SyncSelectionError:
            return HttpResponseBadRequest(_MALFORMED_SYNC_SELECTION)
        plan = None
        error = ""
        if not (selection.rows or selection.scopes):
            error = "Select at least one row or scope."
        else:
            try:
                plan = preview_sync(management, request.user, selection)
            except SyncReadFailed as exc:
                error = str(exc)
        chosen = {token for token, *_rest in plan.primary_choices} if plan is not None else set()
        snapshots = observation_snapshots(management)
        return render(
            request,
            "netbox_nso_plugin/device_sync_preview.html",
            {
                "object": device,
                "device": device,
                "plan": plan,
                "error": error,
                "selection_fields": [
                    (name, value)
                    for name, value in selection.fields()
                    if not (name.startswith("primary-") and name.removeprefix("primary-") in chosen)
                ],
                "primary_choices": [
                    {
                        "name": f"primary-{token}",
                        "label": label,
                        "fields": fields,
                        "choice": dict(selection.primary).get(token, ""),
                        "replacements": replacements,
                    }
                    for token, label, fields, replacements in (plan.primary_choices if plan is not None else ())
                ],
                "snapshots": [snapshots[family] for family in sorted(snapshots)],
                "changes": [step for step in plan.steps if step.action != "status"] if plan is not None else [],
                "statuses": [step for step in plan.steps if step.action == "status"] if plan is not None else [],
            },
        )


class NSODeviceSyncConfirmView(AuthorizedView):
    """Execute exactly the previewed Sync from NSO plan, or write nothing."""

    policy = EndpointPolicy(_SYNC_TARGET, "native_mutation")

    def post(self, request, pk):  # noqa: D102
        from .device_sync import SyncRowFailed, SyncSelection, SyncSelectionError, SyncStale, confirm_sync

        device, management = self.target.device, self.target.management
        try:
            selection = SyncSelection.from_post(request.POST)
        except SyncSelectionError:
            return HttpResponseBadRequest(_MALFORMED_SYNC_SELECTION)
        try:
            plan = confirm_sync(management, request.user, selection, request.POST.get("digest", ""))
        except SyncStale:
            messages.error(
                request, "STALE: the plan changed after the preview. Sync from NSO wrote nothing. Preview again."
            )
        except SyncRowFailed as exc:
            messages.error(request, f"Sync from NSO wrote nothing. {exc.label}: {exc.reason}")
        else:
            written = sum(step.action != "status" for step in plan.steps)
            messages.success(
                request,
                f"Sync from NSO wrote {written} NetBox change(s) and scheduled no device delivery."
                if plan.operations
                else "Sync from NSO had nothing to write.",
            )
        return redirect(_device_nso_tab_url(device.pk))


class NSOCategoryView(AuthorizedView):
    """Return one category's rows for the device NSO tab, fetched on expand.

    The tab renders counts-first; when an operator expands a category, the browser
    GETs this view, which does a push-suppressed scoped reconcile of just that
    category and renders its partial. Keeps the page render itself counts-only.

    URL: /plugins/nso/devices/<pk>/category/<key>/
    """

    # interfaces is handled by _render_interfaces_page (paginated); the rest reconcile-on-expand.
    _PARTIALS = {
        "interface_ips": "netbox_nso_plugin/categories/interface_ips.html",
        "lacp": "netbox_nso_plugin/categories/lacp.html",
        "vlan": "netbox_nso_plugin/categories/vlan.html",
        "switchport": "netbox_nso_plugin/categories/switchport.html",
        "svi": "netbox_nso_plugin/categories/svi.html",
        "subinterface": "netbox_nso_plugin/categories/subinterface.html",
        "interface_mtu": "netbox_nso_plugin/categories/interface_mtu.html",
        "static": "netbox_nso_plugin/categories/static.html",
        "isis": "netbox_nso_plugin/categories/isis.html",
        "ospf": "netbox_nso_plugin/categories/ospf.html",
        "bgp": "netbox_nso_plugin/categories/bgp.html",
        "bfd": "netbox_nso_plugin/categories/bfd.html",
        "route_policy": "netbox_nso_plugin/categories/route_policy.html",
        "redistribution": "netbox_nso_plugin/categories/redistribution.html",
        "snmp": "netbox_nso_plugin/categories/snmp.html",
        "logging": "netbox_nso_plugin/categories/logging.html",
        "l2_services": "netbox_nso_plugin/categories/l2_services.html",
    }

    # Rows-per-page for the (potentially huge) interfaces table.
    _INTERFACES_PER_PAGE = 50

    policy = EndpointPolicy(DeviceRead(), "read")

    def _may_reconcile(self, request):
        """Return whether this request refreshes device facts, which needs change authority (system entry)."""
        if request.GET.get("refresh"):
            self.target.require("change")
            return True
        return self.target.allows("change")

    def get(self, request, pk, key):
        """Render one category's rows.

        Interfaces (potentially thousands) are served read-only and **paginated +
        name-filterable** straight from persisted NSOInterfaceState — no reconcile,
        so a page loads in milliseconds. The cache is refreshed off-render by the
        sync-complete job or the Refresh button. Routing categories are small, so
        they keep the on-expand suppressed scoped reconcile.
        """
        device, mgmt = self.target.device, self.target.management
        if key == "interface":
            return self._render_interface_merged(request, device, mgmt)
        if key == "interfaces":
            return self._render_interfaces_page(request, device, mgmt)

        # Client-side grids: all rows at once, filtered/sorted in the browser. Must come
        # before the paginated path — static/redistribution used to render from it.
        if key in self._GRID_CATEGORIES:
            return self._render_grid_category(request, device, mgmt, key)

        # Large single-table categories render paginated from last-synced state
        # (fast); ?refresh=1 (the Refresh icon) forces a live reconcile first.
        paged = self._render_paged_category(request, device, mgmt, key)
        if paged is not None:
            return paged

        # Remaining (small / multi-table) categories keep the on-expand reconcile.
        from .reconcile import reconcile_category
        from .template_content import _STATUS_BADGE

        partial = self._PARTIALS.get(key)
        if partial is None:
            # ``key`` is a raw URL segment reflected into an HTML body: escape it.
            return HttpResponseBadRequest(f"unknown category: {escape(key)}")

        ctx = {"object": device, "mgmt": mgmt, "status_badge": _STATUS_BADGE}
        if mgmt is not None and mgmt.adapter_device_id is not None and self._may_reconcile(request):
            try:
                ctx.update(reconcile_category(device, mgmt, key))
            except (AdapterError, DeploymentQuiesced) as exc:
                ctx["adapter_error"] = _public_refresh_error(exc)
                ctx["adapter_error_code"] = getattr(exc, "code", "deployment_quiesced")
                # The banner explains the failed refresh; the rows must not vanish
                # with it — render last-synced state underneath.
                ctx.update(_persisted_category_context(device, mgmt, key))
            else:
                # READSEM S4 (D9): any skip disposition means the reconciler body
                # never ran — its ctx entries are still empty defaults. Fill THOSE
                # from persisted rows so last-known state stays visible (fresh
                # results from families that DID run are kept as-is).
                gate = ctx.get("_gate") or {}
                if any(str(d).startswith("skipped_") for d in gate.values()):
                    from .reconcile import _empty_context

                    defaults = _empty_context()
                    for pkey, pval in _persisted_category_context(device, mgmt, key).items():
                        if pkey in defaults and ctx.get(pkey) == defaults[pkey]:
                            ctx[pkey] = pval
        else:
            # Unlinked device, or no change authority to refresh: NetBox still holds state.
            ctx.update(_persisted_category_context(device, mgmt, key))
        _annotate_residue_rows(ctx, key, mgmt)
        ctx["category_has_unowned"] = _ctx_has_unowned(ctx)
        return render(request, partial, ctx)

    # Single-table overlay categories that render paginated from last-synced state.
    # spec: model, ctx var the partial loops, partial, search fields, order, FKs to
    # select_related, and the filter-box placeholder. Freshness comes from the
    # sync-complete / scheduler reconcile (reconcile_device covers every one of these).
    def _paged_category_specs(self):
        from .models import (
            NSOL2SapState,
            NSOSubinterfaceState,
            NSOSVIState,
            NSOVLANState,
        )

        base = "netbox_nso_plugin/categories/"
        return {
            # route_policy + static + redistribution used to live here. They are
            # client-side grids now (_GRID_CATEGORIES) — all rows at once, sorted/
            # filtered in the browser — so they no longer paginate or search server-side.
            "vlan": dict(
                model=NSOVLANState,
                ctx="vlan_states",
                partial=base + "vlan.html",
                search=["vlan__name", "device_name"],
                order=["vlan__vid"],
                sr=["vlan"],
                ph="Filter by name…",
            ),
            "svi": dict(
                model=NSOSVIState,
                ctx="svi_states",
                partial=base + "svi.html",
                search=["interface__name", "vrf"],
                order=["interface__name"],
                sr=["interface", "vlan"],
                ph="Filter by interface / VRF…",
            ),
            "subinterface": dict(
                model=NSOSubinterfaceState,
                ctx="subinterface_states",
                partial=base + "subinterface.html",
                search=["interface__name", "vrf"],
                order=["interface__name"],
                sr=["interface", "parent_interface"],
                ph="Filter by interface / VRF…",
            ),
            "l2_services": dict(
                model=NSOL2SapState,
                ctx="l2_sap_states",
                partial=base + "l2_services.html",
                search=["service_name", "port", "sap_id"],
                order=["service_name", "sap_id"],
                sr=["l2vpn", "termination"],
                ph="Filter by service / port / tag…",
            ),
        }

    def _render_paged_category(self, request, device, mgmt, key):
        """Render a single-table category paginated from last-synced NSO*State.

        Returns None if *key* isn't a paginated category (caller falls back to the
        reconcile-on-expand path). Reads persisted rows (fast); ?refresh=1 forces a
        live reconcile first. Server-side ?q filter + ?page, driven by the shared
        pager JS so paging/search keep the card open.
        """
        from django.core.paginator import Paginator
        from django.db.models import Q

        from .refusal_display import project_rows, row_projection
        from .template_content import _STATUS_BADGE

        spec = self._paged_category_specs().get(key)
        if spec is None:
            return None

        adapter_error = None
        if request.GET.get("refresh") and mgmt is not None and mgmt.adapter_device_id is not None:
            from .reconcile import reconcile_category

            self.target.require("change")
            try:
                reconcile_category(device, mgmt, key)
            except (AdapterError, DeploymentQuiesced) as exc:
                adapter_error = _public_refresh_error(exc)

        qs = spec["model"].objects.filter(management=mgmt)
        if spec["sr"]:
            qs = qs.select_related(*spec["sr"])
        qs = qs.order_by(*spec["order"])

        q = (request.GET.get("q") or "").strip()
        if q:
            cond = Q()
            for field in spec["search"]:
                cond |= Q(**{f"{field}__icontains": q})
            qs = qs.filter(cond)

        # Server-side state quick-filter — applied HERE (the one renderer for every paged
        # category) so route_policy / static / redistribution / vlan / svi / subinterface /
        # l2_services all get the drift/pending/in-sync quick-select without per-template work.
        rows = project_rows(qs)
        bucketed = [(row_projection(row)["bucket"], row) for row in rows]
        state_counts = {"all": len(rows), "drift": 0, "pending": 0, "in_sync": 0}
        for bucket, _row in bucketed:
            state_counts[bucket] += 1
        state = request.GET.get("state") or "all"
        if state in ("drift", "pending", "in_sync"):
            rows = [r for bucket, r in bucketed if bucket == state]
        else:
            state = "all"

        has_unowned = any(r.status in _UNOWNED_STATUSES for _b, r in bucketed)
        paginator = Paginator(rows, self._INTERFACES_PER_PAGE)
        page = paginator.get_page(request.GET.get("page") or 1)
        page_rows = list(page.object_list)
        if key == "l2_services":
            from dcim.models import Interface

            port_urls = {
                interface.name: interface.get_absolute_url()
                for interface in Interface.objects.filter(
                    device=device,
                    name__in={row.port for row in page_rows if row.port},
                )
            }
            for row in page_rows:
                row.port_url = port_urls.get(row.port)

        ctx = {
            "object": device,
            "mgmt": mgmt,
            "status_badge": _STATUS_BADGE,
            spec["ctx"]: page_rows,
            "page": page,
            "q": q,
            "state": state,
            "state_counts": state_counts,
            "placeholder": spec["ph"],
            "category_has_unowned": has_unowned,
            "adapter_error": adapter_error,
            "push_error": _category_push_error(key, mgmt),
            "paged": True,
        }
        _annotate_residue_rows(ctx, key, mgmt)
        return render(request, spec["partial"], ctx)

    def _render_interface_merged(self, request, device, mgmt):
        """Consolidated per-interface view: one row per interface, a column per attribute.

        Folds the four scattered per-interface scalar overlays (enabled/description,
        IPs, MTU, switchport) into a single client-side grid. Pivots the persisted
        NSO*State rows by interface; each attribute cell reuses that overlay's own
        status badge + Accept endpoint, so per-attribute Accept/Apply still works.
        Sorting, filtering and the drift/pending quick-filter all happen in the
        browser, so every row ships at once (json_script on first paint,
        ?format=json for post-action reloads).
        """
        from .models import (
            NSOInterfaceIPState,
            NSOInterfaceMtuState,
            NSOSwitchportState,
        )
        from .reconcile import reconcile_category
        from .refusal_display import project_rows

        # Read from last-synced state (fast); the Refresh icon (?refresh=1) forces a
        # live reconcile. Freshness otherwise comes from the sync-complete reconcile.
        adapter_error = None
        if request.GET.get("refresh") and mgmt is not None and mgmt.adapter_device_id is not None:
            self.target.require("change")
            try:
                reconcile_category(device, mgmt, "interface")
            except (AdapterError, DeploymentQuiesced) as exc:
                adapter_error = _public_refresh_error(exc)

        dev_filter = {"interface__device": device}
        # Index every overlay by interface id (enabled/description keyed by attribute).
        attr_states: dict[tuple[int, str], NSOInterfaceState] = {}
        for st in NSOInterfaceState.objects.filter(**dev_filter).select_related("interface"):
            attr_states[(st.interface_id, st.attribute)] = st
        mtu_states = {
            st.interface_id: st for st in NSOInterfaceMtuState.objects.filter(**dev_filter).select_related("interface")
        }
        sw_states = {
            st.interface_id: st
            for st in NSOSwitchportState.objects.filter(**dev_filter)
            .select_related("interface", "untagged_vlan")
            .prefetch_related("tagged_vlans")
        }
        ip_states: dict[int, list] = {}
        ifaces: dict[int, object] = {}
        for st in NSOInterfaceIPState.objects.filter(**dev_filter).select_related("interface").order_by("address"):
            ip_states.setdefault(st.interface_id, []).append(st)
            ifaces[st.interface_id] = st.interface
        for (iface_id, _attr), st in attr_states.items():
            ifaces[iface_id] = st.interface
        for iface_id, st in mtu_states.items():
            ifaces[iface_id] = st.interface
        for iface_id, st in sw_states.items():
            ifaces[iface_id] = st.interface

        project_rows(
            [
                *attr_states.values(),
                *mtu_states.values(),
                *sw_states.values(),
                *(row for rows in ip_states.values() for row in rows),
            ]
        )

        # The drift modal compares the observed switchport against the LIVE native
        # Interface value. Reload the small interface set with both VLAN relations
        # prefetched so serialising that second side does not become an N+1 query.
        from dcim.models import Interface

        ordered = sorted(
            Interface.objects.filter(pk__in=ifaces).select_related("untagged_vlan").prefetch_related("tagged_vlans"),
            key=lambda i: i.name,
        )
        links_by_iface, peer_ip_states = _interface_topology_payload(ordered, ip_states, request.user)
        native_ips = _native_ip_by_state(ip_states)

        projections_by_iface = {
            iface.id: _merged_iface_projection(iface, attr_states, mtu_states, sw_states, ip_states)
            for iface in ordered
        }
        counts = {"all": len(ordered), "drift": 0, "pending": 0}
        for projected in projections_by_iface.values():
            if projected["bucket"] in counts:
                counts[projected["bucket"]] += 1

        # The client-side grid sorts, filters and quick-filters in the browser, so the
        # payload always carries every row — no server state filter, no pagination.
        # ?format=json serves the grid's post-action reloads; the plain fragment embeds
        # the same payload via json_script so first paint needs no second request.
        payload = self._interface_merged_payload(
            ordered,
            projections_by_iface,
            counts,
            attr_states,
            mtu_states,
            sw_states,
            ip_states,
            links_by_iface,
            peer_ip_states,
            native_ips,
            adapter_error,
        )
        if request.GET.get("format") == "json":
            return JsonResponse(payload)

        return render(
            request,
            "netbox_nso_plugin/categories/interface.html",
            {
                "object": device,
                "grid_payload": payload,
                "counts": counts,
                "adapter_error": adapter_error,
            },
        )

    # Statuses whose rows offer an Accept action — mirrors _accept_cell.html exactly.
    _ACCEPTABLE_STATUSES = ("imported", "changed", "conflict", "drifted")

    # ── Category grids (nso-grid.js) ─────────────────────────────────────────────
    #
    # Categories rendered as a client-side grid instead of a server-rendered table.
    # Unlike Interfaces — where each attribute is its own overlay row and Accept is per
    # CELL — every routing overlay owns the whole ROW: one status, one accept_url. So
    # they all share one row serializer and differ only in their display fields.
    #
    # The payload is ALWAYS built from persisted overlay state, never from the reconcile's
    # return value. reconcile_category yields an empty context for a device with no
    # adapter_device_id, and a panel keyed off that context claims the category is empty
    # while NetBox is holding rows for it — an operator who unlinks a device watches their
    # accepted config vanish from the UI. Reading the DB is also what lets ?format=json
    # serve the grid's post-action reload without re-reconciling: the grid re-fetches after
    # every action, so reconciling there would mean a fresh device read per Accept click.
    #
    # reconcile_on_expand: these categories reconcile when first expanded (they used to
    # live on the reconcile-on-expand path). static/redistribution came off the paginated
    # path and reconcile only when the Refresh icon asks (?refresh=1).
    _GRID_CATEGORIES = ("lacp", "bfd", "ospf", "isis", "bgp", "static", "redistribution", "route_policy")

    def _grid_specs(self):
        """Per-category grid spec: sub-tables, their rows, and their display fields.

        sections maps section name -> (queryset, accept route, display fields). A
        single-section category ships a flat {rows, counts} payload; a multi-section one
        ships {"<section>": {rows, counts}, ...} and each grid picks its own section
        client-side (nso-grid.js opts.extract).
        """
        from .models import (
            NSOBFDInterfaceState,
            NSOBGPPeerState,
            NSOBGPPeerTemplateState,
            NSOLACPBundleState,
            NSOOSPFInstanceState,
            NSOOSPFInterfaceState,
            NSORedistributionState,
            NSORoutePolicyState,
            NSOStaticRouteState,
        )
        from .refusal_display import row_projection

        r = "plugins:netbox_nso_plugin:"

        def iface(st):
            return {"name": st.interface.name, "url": st.interface.get_absolute_url()}

        def linked(obj):
            """Render a resolved netbox-routing object, or None when it never matched."""
            return {"label": str(obj), "url": obj.get_absolute_url()} if obj else None

        def by_device(model, device, *sr):
            qs = model.objects.filter(management__device=device)
            return qs.select_related(*sr) if sr else qs

        bgp_observations = {}

        def bgp_peer_values(state):
            return _bgp_peer_grid_values(state, bgp_observations)

        def bgp_source(peer):
            if peer is None:
                return None
            if peer.update_source_id:
                return peer.update_source.name
            if peer.source_id:
                return str(peer.source.address).split("/")[0]
            return None

        def bgp_address_families(owner):
            if owner is None:
                return []
            out = []
            for paf in owner.address_families.all():
                inbound = [obj.name for obj in (paf.prefixlist_in, paf.routemap_in) if obj is not None]
                outbound = [obj.name for obj in (paf.prefixlist_out, paf.routemap_out) if obj is not None]
                out.append(
                    {
                        "af": paf.address_family.address_family,
                        "enabled": paf.enabled is not False,
                        "inbound": ", ".join(inbound) or None,
                        "outbound": ", ".join(outbound) or None,
                    }
                )
            return sorted(out, key=lambda item: item["af"])

        def redistribution_metric_types(state):
            options = {
                "ospf": (("1", "Type 1"), ("2", "Type 2")),
                "isis": (("internal", "Internal"), ("external", "External")),
            }
            return [
                {"value": "", "label": "Default"},
                *({"value": value, "label": label} for value, label in options.get(state.dest_protocol, ())),
            ]

        def lacp_members(state):
            return [
                {
                    **row_projection(member),
                    "model": member._meta.model_name,
                    "pk": member.pk,
                    "interface": iface(member),
                    "mode": member.mode or None,
                    "port_priority": member.port_priority,
                    "edit_url": reverse(r + "overlay_field_edit", args=["lacp_member", member.pk]),
                }
                for member in _lacp_member_rows(state)
            ]

        isis_sections = {
            "nsoisisinterfacestate": dict(
                name="interfaces",
                select_related=("interface",),
                ordering=("interface__name", "af"),
                ctx="isis_interfaces",
                accept=r + "routing_accept_isis_interface",
                fields={
                    "iface": iface,
                    "af": lambda st: st.af,
                    "process_tag": lambda st: st.process_tag or "default",
                    "circuit_type": lambda st: st.circuit_type or None,
                    "network_type": lambda st: st.network_type or None,
                    "metric": lambda st: st.metric,
                    "passive": lambda st: st.passive,
                    "bfd_enabled": lambda st: st.bfd_enabled,
                    "frr_enabled": lambda st: st.frr_enabled,
                    "frr_protection": lambda st: st.frr_protection or None,
                    "hello_auth": lambda st: (
                        (st.hello_auth_type or "on") if (st.hello_auth_present or st.hello_auth_type) else None
                    ),
                    "edit_url": lambda st: (
                        reverse(r + "overlay_field_edit", args=["isis_interface", st.pk])
                        if st.isis_interface_id
                        else None
                    ),
                },
            ),
            "nsoisisinstancestate": dict(
                name="instances",
                select_related=("isis_instance",),
                ordering=("process_tag",),
                ctx="isis_processes",
                accept=r + "routing_accept_isis_instance",
                fields={
                    "process_tag": lambda st: st.process_tag or "default",
                    "instance": lambda st: linked(st.isis_instance),
                    "net": lambda st: st.net or None,
                    "is_type": lambda st: st.is_type or None,
                    "metric_style": lambda st: st.metric_style or None,
                    "overload_bit": lambda st: st.overload_bit,
                    "fast_reroute": lambda st: st.fast_reroute or None,
                    "microloop_avoidance": lambda st: st.microloop_avoidance,
                    "area_auth": lambda st: f"{st.area_auth_type or '—'}{' ✓' if st.area_auth_present else ''}",
                    "domain_auth": lambda st: f"{st.domain_auth_type or '—'}{' ✓' if st.domain_auth_present else ''}",
                    "edit_url": lambda st: (
                        reverse(r + "overlay_field_edit", args=["isis_instance", st.pk])
                        if st.isis_instance_id
                        else None
                    ),
                },
            ),
            "nsoisisflexalgostate": dict(
                name="flex_algos",
                select_related=("isis_flex_algo",),
                ordering=("process_tag", "algo_id"),
                ctx="isis_flex_algos",
                accept=None,
                fields={
                    "process_tag": lambda st: st.process_tag or "default",
                    "algo_id": lambda st: st.algo_id,
                    "metric_type": lambda st: st.metric_type or None,
                    "priority": lambda st: st.priority,
                },
            ),
        }
        isis_owner_sections = _isis_grid_sections(isis_sections)

        return {
            "lacp": {
                "reconcile_on_expand": True,
                "sections": {
                    None: dict(
                        ctx="lacp_bundle_states",
                        qs=lambda d: by_device(NSOLACPBundleState, d, "interface").order_by("interface__name"),
                        accept=r + "lacp_accept_bundle",
                        related=_lacp_member_rows,
                        fields={
                            "bundle": iface,
                            "lag_id": lambda st: st.lag_id,
                            "min_links": lambda st: st.min_links,
                            "system_priority": lambda st: st.system_priority,
                            "system_id": lambda st: st.system_id or None,
                            "timer": lambda st: st.timer or None,
                            "admin_key": lambda st: st.admin_key,
                            # NX-P2: surface the vPC-protected flag so the operator sees which
                            # bundles are not onboardable (Accept is refused for them).
                            "vpc_sensitive": lambda st: st.vpc_sensitive,
                            "members": lacp_members,
                            "observed_members": lambda st: st.observed_members,
                            "device_present": lambda st: st.device_present,
                            "edit_url": lambda st: reverse(r + "overlay_field_edit", args=["lacp_bundle", st.pk]),
                        },
                    )
                },
            },
            "bfd": {
                "reconcile_on_expand": True,
                "sections": {
                    None: dict(
                        ctx="bfd_states",
                        qs=lambda d: by_device(NSOBFDInterfaceState, d, "interface").order_by("interface__name"),
                        accept=r + "bfd_accept",
                        fields={
                            "iface": iface,
                            "micro_bfd": lambda st: st.micro_bfd,
                            "min_tx": lambda st: st.min_tx,
                            "min_rx": lambda st: st.min_rx,
                            "multiplier": lambda st: st.multiplier,
                            "edit_url": lambda st: reverse(r + "overlay_field_edit", args=["bfd", st.pk]),
                        },
                    )
                },
            },
            "ospf": {
                "reconcile_on_expand": True,
                "sections": {
                    "instances": dict(
                        ctx="ospf_data.instances",
                        qs=lambda d: by_device(NSOOSPFInstanceState, d, "ospf_instance").order_by("process_id"),
                        accept=r + "routing_accept_ospf_instance",
                        fields={
                            "process_id": lambda st: st.process_id,
                            "vrf": lambda st: st.vrf or "global",
                            "router_id": lambda st: st.router_id or None,
                            "instance": lambda st: linked(st.ospf_instance),
                            "edit_url": lambda st: (
                                reverse(r + "overlay_field_edit", args=["ospf_instance", st.pk])
                                if st.ospf_instance_id
                                else None
                            ),
                        },
                    ),
                    "interfaces": dict(
                        ctx="ospf_data.interfaces",
                        qs=lambda d: by_device(NSOOSPFInterfaceState, d, "interface").order_by("interface__name"),
                        accept=r + "routing_accept_ospf_interface",
                        fields={
                            "iface": iface,
                            "process_id": lambda st: st.process_id,
                            "area_id": lambda st: st.area_id or None,
                            "network_type": lambda st: st.network_type or None,
                            "cost": lambda st: st.cost,
                            "passive": lambda st: st.passive,
                            "edit_url": lambda st: reverse(r + "overlay_field_edit", args=["ospf_interface", st.pk]),
                        },
                    ),
                },
            },
            "isis": {
                "reconcile_on_expand": True,
                "sections": isis_owner_sections,
            },
            "bgp": {
                "reconcile_on_expand": True,
                "sections": {
                    "routers": dict(
                        ctx="bgp_routers",
                        qs=lambda d: _visible_bgp_router_states(self.request.user, d),
                        accept=r + "routing_accept_bgp_router",
                        fields={
                            "asn": lambda st: st.asn_str,
                            "router_id": lambda st: (
                                str(st.bgp_router.router_id or "") if st.bgp_router_id else st.router_id
                            ),
                            "router": lambda st: linked(st.bgp_router),
                            "scopes": _bgp_router_display_scopes,
                            "edit_url": lambda st: (
                                reverse(r + "overlay_field_edit", args=["bgp_router", st.pk])
                                if st.bgp_router_id and _can_change_bgp_router(self.request.user, st)
                                else None
                            ),
                        },
                    ),
                    "peers": dict(
                        ctx="bgp_peers",
                        qs=lambda d: (
                            by_device(
                                NSOBGPPeerState,
                                d,
                                "bgp_peer",
                                "bgp_peer__local_as",
                                "bgp_peer__remote_as",
                                "bgp_peer__peer_group",
                                "bgp_peer__source",
                                "bgp_peer__update_source",
                            )
                            .prefetch_related(
                                "bgp_peer__address_families__address_family",
                                "bgp_peer__address_families__prefixlist_in",
                                "bgp_peer__address_families__prefixlist_out",
                                "bgp_peer__address_families__routemap_in",
                                "bgp_peer__address_families__routemap_out",
                            )
                            .order_by("asn_str", "vrf_name", "peer_address_str")
                        ),
                        accept=r + "routing_accept_bgp_peer",
                        fields={
                            "asn": lambda st: st.asn_str,
                            "vrf": lambda st: st.vrf_name or "global",
                            "peer_address": lambda st: st.peer_address_str,
                            "remote_as": lambda st: bgp_peer_values(st)["remote_as"],
                            "disabled": lambda st: bgp_peer_values(st)["enabled"] is False,
                            "peer": lambda st: linked(st.bgp_peer),
                            "enabled": lambda st: bgp_peer_values(st)["enabled"],
                            "local_as": lambda st: (
                                str(st.bgp_peer.local_as.asn) if st.bgp_peer_id and st.bgp_peer.local_as_id else None
                            ),
                            "peer_group": lambda st: (
                                st.bgp_peer.peer_group.name if st.bgp_peer_id and st.bgp_peer.peer_group_id else None
                            ),
                            "source": lambda st: bgp_source(st.bgp_peer),
                            "ttl": lambda st: st.bgp_peer.ttl if st.bgp_peer_id else None,
                            "bfd_enabled": lambda st: st.bgp_peer.bfd_enabled if st.bgp_peer_id else None,
                            "address_families": lambda st: bgp_address_families(st.bgp_peer),
                            "edit_url": lambda st: (
                                reverse(r + "overlay_field_edit", args=["bgp_peer", st.pk]) if st.bgp_peer_id else None
                            ),
                        },
                    ),
                    "templates": dict(
                        ctx="bgp_peer_templates",
                        qs=lambda d: (
                            by_device(NSOBGPPeerTemplateState, d, "template")
                            .prefetch_related(
                                "template__address_families__address_family",
                                "template__address_families__prefixlist_in",
                                "template__address_families__prefixlist_out",
                                "template__address_families__routemap_in",
                                "template__address_families__routemap_out",
                            )
                            .order_by("template_name")
                        ),
                        accept=r + "routing_accept_bgp_peer_template",
                        fields={
                            "template_name": lambda st: st.template_name,
                            "remote_as": lambda st: st.remote_as_str or None,
                            # BGPPeerTemplate intentionally has no detail view in the fork.
                            "template": lambda st: {"label": str(st.template)} if st.template else None,
                            "address_families": lambda st: bgp_address_families(st.template),
                        },
                    ),
                },
            },
            "static": {
                "reconcile_on_expand": False,
                "sections": {
                    None: dict(
                        ctx="static_routes",
                        qs=lambda d: by_device(NSOStaticRouteState, d, "static_route").order_by("nso_prefix"),
                        accept=r + "routing_accept_static_route",
                        fields={
                            "vrf": lambda st: st.nso_vrf or "global",
                            "prefix": lambda st: st.nso_prefix,
                            "next_hop": lambda st: st.nso_next_hop or None,
                            "metric": lambda st: st.static_route.metric if st.static_route else None,
                            "permanent": lambda st: st.static_route.permanent if st.static_route else None,
                            "tag": lambda st: st.static_route.tag if st.static_route else None,
                            "route": lambda st: linked(st.static_route),
                            "edit_url": lambda st: (
                                reverse(r + "overlay_field_edit", args=["static_route", st.pk])
                                if st.static_route_id
                                else None
                            ),
                        },
                    )
                },
            },
            "redistribution": {
                "reconcile_on_expand": False,
                "sections": {
                    None: dict(
                        ctx="redistribution_states",
                        qs=lambda d: by_device(NSORedistributionState, d, "redistribution").order_by(
                            "dest_protocol", "source_protocol"
                        ),
                        accept=r + "routing_accept_redistribution",
                        fields={
                            "dest_protocol": lambda st: st.dest_protocol,
                            "dest_ref": lambda st: st.dest_ref or None,
                            "source_protocol": lambda st: st.source_protocol,
                            "source_ref": lambda st: st.source_ref or None,
                            "route_map": lambda st: st.route_map or None,
                            "metric": lambda st: st.metric,
                            "metric_type": lambda st: st.metric_type or None,
                            "metric_type_options": redistribution_metric_types,
                            "edit_url": lambda st: (
                                reverse(r + "overlay_field_edit", args=["redistribution", st.pk])
                                if st.redistribution_id
                                else None
                            ),
                            "diff_url": lambda st: reverse(r + "routing_redistribution_diff", args=[st.pk]),
                        },
                    )
                },
            },
            "route_policy": {
                # Came off the paginated path (like static/redistribution): reconciles
                # only when the Refresh icon asks (?refresh=1), renders from persisted
                # state otherwise. Diff / Versions only exist once a NetBox object is
                # matched, so their urls are None until then and the client skips them.
                "reconcile_on_expand": False,
                "sections": {
                    None: dict(
                        ctx="route_policy_states",
                        qs=lambda d: (
                            by_device(NSORoutePolicyState, d, "content_type")
                            .prefetch_related("assigned_object")
                            .order_by("family", "object_name")
                        ),
                        accept=r + "routing_accept_route_policy",
                        fields={
                            "family": lambda st: st.family,
                            "name": lambda st: st.object_name,
                            "per_device": lambda st: st.classification_mode == "local",
                            "unsupported": lambda st: list(st.unsupported_members or []),
                            "obj": lambda st: linked(st.assigned_object),
                            "edit_url": lambda st: (
                                reverse(r + "overlay_field_edit", args=["route_map_name", st.pk])
                                if st.family == "route_map" and st.assigned_object
                                else None
                            ),
                            "diff_url": lambda st: (
                                reverse(r + "routing_route_policy_diff", args=[st.pk]) if st.assigned_object else None
                            ),
                            "versions_url": lambda st: (
                                reverse(r + "routing_route_policy_versions", args=[st.pk])
                                if st.assigned_object
                                else None
                            ),
                        },
                    )
                },
            },
        }

    def _grid_section(self, states, accept_route, fields, related=None):
        """Serialize projected owners and count the same buckets the grid filters."""
        from .redistribution_coverage import covered_by_management
        from .refusal_display import group_projection, project_rows, row_projection

        rows = []
        counts = {"all": 0, "drift": 0, "pending": 0}
        owners = project_rows(states)
        # A native-gap check reads redistribution coverage: read it once per management, not per row.
        covered = covered_by_management([st for st in owners if isinstance(st, NSORedistributionState)])
        related_rows = {id(st): list(related(st)) if related else [] for st in owners}
        project_rows([row for rows_of in related_rows.values() for row in rows_of])
        for st in owners:
            status_rows = [st, *related_rows[id(st)]]
            projections = [row_projection(row) for row in status_rows]
            grouped = group_projection(projections)
            counts["all"] += 1
            if grouped["bucket"] in counts:
                counts[grouped["bucket"]] += 1
            row = {
                "pk": st.pk,
                "model": st._meta.model_name,
                **projections[0],
                "status": st.status,
                **grouped,
                "residue": bool(getattr(st, "residue_survivor", False)),
                "residue_job": getattr(st, "residue_job_id", None),
                "last_sync": st.last_sync_at.strftime("%Y-%m-%d %H:%M") if st.last_sync_at else None,
                "native_gap": bool(accept_route)
                and st.status != "deploying"
                and _owned_native_gap(st, self.request.user, covered.get(st.management_id)),
            }
            row["accept_url"] = (
                reverse(accept_route, args=[st.pk])
                if accept_route
                and (any(item.status in self._ACCEPTABLE_STATUSES for item in status_rows) or row["native_gap"])
                else None
            )
            row.update({name: fn(st) for name, fn in fields.items()})
            rows.append(row)
        return {"rows": rows, "counts": counts}

    def _grid_payload(self, key, device, mgmt, adapter_error=None):
        """Build a grid category's whole payload from persisted overlay state."""
        spec = self._grid_specs()[key]
        states = {name: list(section["qs"](device)) for name, section in spec["sections"].items()}

        # Residue decoration reads the device's adapter jobs, so annotate the WHOLE
        # category in one pass rather than once per sub-table. _annotate_residue_rows
        # looks for each sub-table under the ctx path its matcher names (_residue_matchers,
        # e.g. "ospf_data.interfaces"), which is why every section carries that path
        # verbatim — get it wrong and the rows silently lose their residue badge.
        ctx: dict = {}
        for name, section in spec["sections"].items():
            path = section["ctx"]
            if "." in path:
                head, leaf = path.split(".", 1)
                ctx.setdefault(head, {})[leaf] = states[name]
            else:
                ctx[path] = states[name]
        _annotate_residue_rows(ctx, key, mgmt)

        # The key is emitted ONLY for a category that owns a banner. A null on every other
        # category would let that category's own grid reload hide an active failure
        # belonging to a different, still-expanded one.
        payload: dict = {"adapter_error": adapter_error}
        if key in _CATEGORY_PUSH_SCOPES:
            payload["push_error"] = _category_push_error(key, mgmt)
        for name, section in spec["sections"].items():
            built = self._grid_section(
                states[name],
                section["accept"],
                section["fields"],
                related=section.get("related"),
            )
            if key == "bgp" and name == "routers":
                for state, row in zip(states[name], built["rows"], strict=True):
                    if not _can_change_bgp_router(self.request.user, state):
                        row["accept_url"] = None
            if name is None:
                payload.update(built)
            else:
                payload[name] = built
        return payload

    def _render_grid_category(self, request, device, mgmt, key):
        """Render a grid category — or, for ?format=json, serve just its rows."""
        spec = self._grid_specs()[key]
        want_json = request.GET.get("format") == "json"

        adapter_error = None
        # Never reconcile for the JSON reload: the grid re-fetches after every action, so
        # that would be a device read per Accept click.
        may_reconcile = not want_json and mgmt is not None and mgmt.adapter_device_id is not None
        if (
            may_reconcile
            and (spec["reconcile_on_expand"] or request.GET.get("refresh"))
            and self._may_reconcile(request)
        ):
            from .reconcile import reconcile_category

            try:
                reconcile_category(device, mgmt, key)
            except (AdapterError, DeploymentQuiesced) as exc:
                adapter_error = _public_refresh_error(exc)

        payload = self._grid_payload(key, device, mgmt, adapter_error)
        if want_json:
            return JsonResponse(payload)

        # Bulk-accept shows only when something is still unowned — i.e. some row offers
        # an Accept, which is exactly the accept_url the grid itself renders.
        sections = {None: payload} if None in spec["sections"] else {n: payload[n] for n in spec["sections"]}
        # A native-gap Accept is not a bulk accept: bulk accept takes unowned rows only.
        section_has_unowned = {
            name: any(row["accept_url"] and not row.get("native_gap") for row in s["rows"])
            for name, s in sections.items()
        }

        from .template_content import _STATUS_BADGE

        return render(
            request,
            self._PARTIALS[key],
            {
                "object": device,
                "mgmt": mgmt,
                "status_badge": _STATUS_BADGE,
                "grid_payload": payload,
                "counts": payload.get("counts"),
                "adapter_error": adapter_error,
                "push_error": payload.get("push_error"),
                "category_has_unowned": any(section_has_unowned.values()),
                "section_has_unowned": section_has_unowned,
            },
        )

    def _interface_merged_payload(
        self,
        ordered,
        projections_by_iface,
        counts,
        attr_states,
        mtu_states,
        sw_states,
        ip_states,
        links_by_iface,
        peer_ip_states,
        native_ips,
        adapter_error,
    ):
        """Build the interface matrix from the common owner projections."""
        from dcim.models import Interface
        from django.contrib.contenttypes.models import ContentType

        from .refusal_display import row_projection
        from .summary import _netbox_value_for

        interface_type_id = ContentType.objects.get_for_model(Interface).pk

        def attr_cell(st, iface):
            if st is None:
                return None
            return {
                "pk": st.pk,
                "model": st._meta.model_name,
                "value": st.nso_value,
                "netbox_value": _netbox_value_for(st.attribute, iface),
                **row_projection(st),
                "status": st.status,
                "accept_url": (
                    reverse("plugins:netbox_nso_plugin:nsointerfacestate_accept", args=[st.pk])
                    if st.status in self._ACCEPTABLE_STATUSES
                    else None
                ),
                "edit_url": reverse("plugins:netbox_nso_plugin:nsointerfacestate_edit_field", args=[st.pk]),
            }

        def plain_cell(st, accept_route, extra):
            if st is None:
                return None
            cell = {
                "pk": st.pk,
                "model": st._meta.model_name,
                **row_projection(st),
                "status": st.status,
                "accept_url": (reverse(accept_route, args=[st.pk]) if st.status in self._ACCEPTABLE_STATUSES else None),
            }
            cell.update(extra)
            return cell

        def ip_cell(st):
            native = native_ips.get(st.pk)
            peer = peer_ip_states.get(st.pk)
            if native is None:
                assignment = "absent"
            elif native.assigned_object_id is None:
                assignment = "unassigned"
            elif native.assigned_object_type_id == interface_type_id and native.assigned_object_id == st.interface_id:
                assignment = st.interface.name
            else:
                assignment = "another object"
            return {
                "pk": st.pk,
                "model": st._meta.model_name,
                "address": str(st.address),
                "vrf": st.vrf,
                "secondary": st.secondary,
                **row_projection(st),
                "status": st.status,
                "url": native.get_absolute_url() if native is not None else None,
                # A changed IP row is retained only when the latest device snapshot
                # stopped reporting it; conflict/imported rows are still present.
                "device_present": st.status != "changed",
                "netbox": {
                    "present": native is not None,
                    "address": str(native.address) if native is not None else None,
                    "vrf": native.vrf.name if native is not None and native.vrf else "",
                    "assignment": assignment,
                },
                "accept_url": (
                    reverse("plugins:netbox_nso_plugin:nsointerfaceipstate_accept", args=[st.pk])
                    if st.status in self._ACCEPTABLE_STATUSES
                    else None
                ),
                "edit_url": reverse("plugins:netbox_nso_plugin:nsointerfaceipstate_edit", args=[st.pk]),
                "peer": (
                    {
                        "pk": peer.pk,
                        "address": peer.address,
                        "interface": f"{peer.interface.device.name} / {peer.interface.name}",
                    }
                    if peer is not None
                    else None
                ),
            }

        rows = []
        for iface in ordered:
            mtu = mtu_states.get(iface.id)
            sw = sw_states.get(iface.id)
            rows.append(
                {
                    "iface": {"id": iface.id, "name": iface.name, "url": iface.get_absolute_url()},
                    "link": links_by_iface.get(iface.id),
                    "enabled": attr_cell(attr_states.get((iface.id, "enabled")), iface),
                    "description": attr_cell(attr_states.get((iface.id, "description")), iface),
                    "mtu": plain_cell(
                        mtu,
                        "plugins:netbox_nso_plugin:interface_mtu_accept",
                        {"l2": mtu.l2_mtu, "ip": mtu.ip_mtu, "mpls": mtu.mpls_mtu, "bound_port": mtu.bound_port}
                        if mtu
                        else {},
                    ),
                    "ips": [ip_cell(st) for st in ip_states.get(iface.id, [])],
                    "switchport": plain_cell(
                        sw,
                        "plugins:netbox_nso_plugin:switchport_accept",
                        {
                            "mode": sw.mode,
                            "untagged": sw.untagged_vlan.vid if sw and sw.untagged_vlan else None,
                            "tagged": sorted(v.vid for v in sw.tagged_vlans.all()) if sw else [],
                            "netbox": {
                                "mode": iface.mode or "",
                                "untagged": iface.untagged_vlan.vid if iface.untagged_vlan else None,
                                "tagged": sorted(v.vid for v in iface.tagged_vlans.all()),
                            },
                        }
                        if sw
                        else {},
                    ),
                    **projections_by_iface[iface.id],
                }
            )
        return {"rows": rows, "counts": counts, "adapter_error": adapter_error}

    def _render_interfaces_page(self, request, device, mgmt):
        """Per-(interface, attribute) drift/pending view — paginated, filterable, read-only.

        One row per managed attribute showing NetBox value vs Device (NSO) value and the
        state (drift / pending apply / in sync). Filter by interface name (?q=) and by
        state (?state=drift|pending|in_sync|all). Read straight from persisted
        NSOInterfaceState — no reconcile; the cache is refreshed off-render.
        """
        from django.core.paginator import Paginator

        from .models import NSOInterfaceState
        from .refusal_display import project_rows, row_projection

        q = (request.GET.get("q") or "").strip()
        state = request.GET.get("state") or "all"

        qs = (
            NSOInterfaceState.objects.filter(interface__device=device)
            .select_related("interface")
            .order_by("interface__name", "attribute")
        )
        if q:
            qs = qs.filter(interface__name__icontains=q)

        # Classify every row value-aware (NetBox value vs device value), not by the
        # adapter's status — which lags and is blind to a value typed straight into
        # NetBox. Filtering/counts therefore happen in Python over the classified rows
        # so the chips, totals and badges always agree. The per-device row count is
        # bounded (≤2 attrs × interfaces), so this is cheap on tab load.
        classified = [(st, row_projection(st)) for st in project_rows(qs)]
        counts = {"all": len(classified), "drift": 0, "pending": 0}
        for _row, projected in classified:
            if projected["bucket"] in counts:
                counts[projected["bucket"]] += 1
        filtered = [
            item for item in classified if state not in {"drift", "pending", "in_sync"} or item[1]["bucket"] == state
        ]

        paginator = Paginator(filtered, self._INTERFACES_PER_PAGE)
        page = paginator.get_page(request.GET.get("page") or 1)

        rows = []
        for st, projected in page.object_list:
            iface = st.interface
            if st.attribute == "description":
                netbox_value = iface.description or "—"
            elif st.attribute == "enabled":
                netbox_value = "Yes" if iface.enabled else "No"
            else:
                netbox_value = "—"
            rows.append(
                {
                    **projected,
                    "state": st,
                    "iface_name": iface.name,
                    "iface_url": iface.get_absolute_url(),
                    "iface_enabled": iface.enabled,
                    "attribute": st.attribute,
                    "netbox_value": netbox_value,
                    "device_value": st.nso_value or "—",
                }
            )

        # If interface management is on but neither attribute leaf (description/enabled)
        # is selected, the adapter scope is empty and a sync can never produce rows.
        # Flag it so the empty state tells the operator that — instead of the misleading
        # "wait for the next sync".
        no_attrs_in_scope = bool(mgmt and mgmt.manage_interfaces and not mgmt.managed_attributes)

        return render(
            request,
            "netbox_nso_plugin/categories/interfaces_page.html",
            {
                "object": device,
                "rows": rows,
                "page": page,
                "q": q,
                "state": state,
                "counts": counts,
                "no_attrs_in_scope": no_attrs_in_scope,
            },
        )


# ── AJAX: NSO device names for match form datalist ────────────────────────────


class NSODeviceNamesView(AuthorizedView):
    """Return enriched JSON device list for a given NSOInstance (for match form datalist)."""

    policy = EndpointPolicy(Instance("instance_pk"), "read")

    def get(self, request, instance_pk):
        """Return JSON list of enriched NSO device dicts for the match form."""
        from . import adapter_client as client

        nso_instance = self.target.primary
        try:
            device_names = client.list_nso_devices(nso_instance.adapter_instance_id)
            return JsonResponse({"devices": device_names})
        except AdapterError as exc:
            return JsonResponse({"error": public_error_message(exc)}, status=502)


# ── Adapter Connection (singleton) ───────────────────────────────────────────


class _SingletonEditMixin:
    """Edit a settings singleton: change when its row exists, add otherwise, through NetBox's restricted queryset."""

    def get_required_permission(self):
        """Require change for the existing row and add only for the first one."""
        from utilities.permissions import get_permission_for_model

        action = "change" if self.queryset.model.objects.exists() else "add"
        return get_permission_for_model(self.queryset.model, action)

    def get_object(self, **kwargs):
        """Return the existing row through the restricted queryset (404 outside it), else a blank row."""
        existing = self.queryset.model.objects.values_list("pk", flat=True).first()
        if existing is None:
            return self.queryset.model()
        return get_object_or_404(self.queryset, pk=existing)


class AdapterConnectionEditView(AuthorizedGenericView, _SingletonEditMixin, generic.ObjectEditView):
    """Singleton edit view for AdapterConnection (URL + non-secret settings)."""

    policy = generic_policy()

    queryset = AdapterConnection.objects.all()
    form = AdapterConnectionForm
    template_name = "netbox_nso_plugin/adapterconnection.html"

    def get_extra_context(self, request, instance):
        """Surface derived-intent templates + the env-sourced bearer token status.

        Everything except the token is the editable DB row; the bearer token is read
        ONLY from PLUGINS_CONFIG / env (never the DB), so show its source + whether
        it is configured — otherwise the page is misleading about the effective config.
        """
        from . import adapter_client
        from .derived_intent import get_sentinel_templates

        resolved = adapter_client._resolve_config()
        db_url = (getattr(instance, "url", "") or "") if getattr(instance, "enabled", False) else ""
        return {
            "derived_intent_templates": get_sentinel_templates(),
            "token_configured": bool(resolved.get("token")),
            "effective_url": resolved.get("url") or "",
            "url_source": "Adapter Connection (DB)" if db_url else "PLUGINS_CONFIG / env",
        }


class NSOFailoverSettingsEditView(AuthorizedGenericView, _SingletonEditMixin, generic.ObjectEditView):
    """Singleton edit view for NSOFailoverSettings (global mgmt-IP failover tuning)."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/settings_object_edit.html"
    queryset = NSOFailoverSettings.objects.all()
    form = NSOFailoverSettingsForm

    def get(self, request, *args, **kwargs):
        """Render the form, warning first if failover is off at the adapter deployment level."""
        self.get_object(**kwargs)  # 404 before the adapter read when the row is outside the restriction
        self._warn_if_deployment_failover_disabled(request)
        return super().get(request, *args, **kwargs)

    @staticmethod
    def _warn_if_deployment_failover_disabled(request):
        """Surface when the adapter's deployment master switch (enable_failover) is off.

        Without this, enabling failover here is a silent no-op: the adapter gates the whole
        feature (probe loop + onboarding OOB bootstrap) on its static ``enable_failover``, and
        the runtime toggle these settings drive has no effect until that is on. Best-effort —
        an unreachable adapter must not block the settings page.
        """
        from . import adapter_client as client

        try:
            cfg = client.get_failover_config()
        except Exception as exc:  # noqa: BLE001 — adapter may be down; never block the page
            logger.debug("Could not read adapter failover config for deployment-state hint: %s", exc)
            return
        if cfg and cfg.get("deployment_enabled") is False:
            messages.warning(
                request,
                "Mgmt-IP failover is disabled at the adapter deployment level "
                "(enable_failover is off in the adapter config). These settings are saved but "
                "have no effect — the failover probe loop is not running and onboarding will not "
                "fall back to OOB — until the adapter operator sets enable_failover: true and "
                "restarts the adapter.",
            )


class NSOVaultSettingsEditView(AuthorizedGenericView, _SingletonEditMixin, generic.ObjectEditView):
    """Singleton edit view for NSOVaultSettings (Vault KV layout for generated refs)."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/settings_object_edit.html"
    queryset = NSOVaultSettings.objects.all()
    form = NSOVaultSettingsForm


# ── NSO Instance CRUD ────────────────────────────────────────────────────────


class NSOInstanceListView(AuthorizedGenericView, generic.ObjectListView):
    """List view for NSO instances."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/settings_object_list.html"
    queryset = NSOInstance.objects.all()
    table = NSOInstanceTable
    filterset = NSOInstanceFilterSet
    # Only advertise the bulk/single actions we actually wire up — the NetBox
    # default tuple includes Import / Bulk-Edit / Bulk-Rename, whose buttons would
    # render with formaction="None" (NoReverseMatch → None) and POST to a 404.
    actions = (AddObject, BulkExport, BulkDelete)


class NSOInstanceBulkDeleteView(AuthorizedGenericView, generic.BulkDeleteView):
    """Bulk-delete view for NSO instances."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/settings_bulk_delete.html"
    queryset = NSOInstance.objects.all()
    table = NSOInstanceTable
    filterset = NSOInstanceFilterSet


class NSOInstanceView(AuthorizedGenericView, generic.ObjectView):
    """Detail view for an NSO instance."""

    policy = generic_policy()

    queryset = NSOInstance.objects.all()


class NSOInstanceEditView(AuthorizedGenericView, generic.ObjectEditView):
    """Create/edit view for an NSO instance."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/settings_object_edit.html"
    queryset = NSOInstance.objects.all()
    form = NSOInstanceForm


class NSOInstanceDeleteView(AuthorizedGenericView, generic.ObjectDeleteView):
    """Delete view for an NSO instance."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/settings_object_delete.html"
    queryset = NSOInstance.objects.all()


# ── Link-role provisioning ─────────────────────────────────────────────────────


class NSOLinkRoleListView(AuthorizedGenericView, generic.ObjectListView):
    """List view for configurable link roles."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/links_object_list.html"
    queryset = NSOLinkRole.objects.all()
    table = NSOLinkRoleTable
    filterset = NSOLinkRoleFilterSet
    actions = (AddObject, BulkExport, BulkDelete)


class NSOLinkRoleView(AuthorizedGenericView, generic.ObjectView):
    """Detail view for a link role."""

    policy = generic_policy()

    queryset = NSOLinkRole.objects.all()


class NSOLinkRoleEditView(AuthorizedGenericView, generic.ObjectEditView):
    """Create/edit view for a link role."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/links_object_edit.html"
    queryset = NSOLinkRole.objects.all()
    form = NSOLinkRoleForm


class NSOLinkRoleDeleteView(AuthorizedGenericView, generic.ObjectDeleteView):
    """Delete view for a link role."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/links_object_delete.html"
    queryset = NSOLinkRole.objects.all()


class NSOLinkRoleBulkDeleteView(AuthorizedGenericView, generic.BulkDeleteView):
    """Bulk-delete view for link roles."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/links_bulk_delete.html"
    queryset = NSOLinkRole.objects.all()
    table = NSOLinkRoleTable
    filterset = NSOLinkRoleFilterSet


class NSOLinkRoleAssignmentListView(AuthorizedGenericView, generic.ObjectListView):
    """List view for link-role assignments."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/links_object_list.html"
    queryset = NSOLinkRoleAssignment.objects.select_related("role", "cable", "interface")
    table = NSOLinkRoleAssignmentTable
    filterset = NSOLinkRoleAssignmentFilterSet
    actions = (AddObject, BulkExport, BulkDelete)


class NSOLinkRoleAssignmentView(AuthorizedGenericView, generic.ObjectView):
    """Detail view for a link-role assignment."""

    policy = generic_policy()

    queryset = NSOLinkRoleAssignment.objects.select_related("role", "cable", "interface")


class NSOLinkRoleAssignmentEditView(AuthorizedGenericView, generic.ObjectEditView):
    """Create/edit view for a link-role assignment."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/links_object_edit.html"
    queryset = NSOLinkRoleAssignment.objects.all()
    form = NSOLinkRoleAssignmentForm


class NSOLinkRoleAssignmentDeleteView(AuthorizedGenericView, generic.ObjectDeleteView):
    """Delete view for a link-role assignment."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/links_object_delete.html"
    queryset = NSOLinkRoleAssignment.objects.all()


class NSOLinkRoleAssignmentBulkDeleteView(AuthorizedGenericView, generic.BulkDeleteView):
    """Bulk-delete view for link-role assignments."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/links_bulk_delete.html"
    queryset = NSOLinkRoleAssignment.objects.all()
    table = NSOLinkRoleAssignmentTable
    filterset = NSOLinkRoleAssignmentFilterSet


class NSOOnboardingDashboardView(AuthorizedView):
    """Combined NSO devices view (tabbed): Managed / Onboarded / Onboardable / Unmatched.

    Reads the NSO device inventory for the selected instance (default unless
    ``?instance=<adapter_instance_id>``) and compares it to NetBox. Read-only.
    URL: /plugins/nso/onboarding/
    """

    template_name = "netbox_nso_plugin/onboarding_dashboard.html"
    policy = EndpointPolicy(Collection(("netbox_nso_plugin.view_nsoinstance",)), "read")

    def get(self, request):
        """Render the tabbed view for the selected (or default) NSO instance."""
        from .onboarding import build_onboarding_dashboard

        instances = list(NSOInstance.objects.restrict(request.user, "view"))
        instance = permitted_instance(request.user, request.GET.get("instance")) or (
            instances[0] if instances else None
        )

        if instance is None:
            data = {
                "instance": "—",
                "error": "No NSO instance configured.",
                "onboarded": [],
                "candidates": [],
                "orphans": [],
            }
            managed = []
        else:
            data = build_onboarding_dashboard(instance, request.user)
            # nso_instance: the refresh below classifies every row through it, so without the
            # join the page costs one more query per managed device.
            managed = list(
                NSODeviceManagement.objects.restrict(request.user, "view")
                .filter(nso_instance=instance, device__in=Device.objects.restrict(request.user, "view"))
                .select_related("device", "nso_instance")
            )
            # Mirror the adapter's current last-sync state onto the rows before rendering.
            # The periodic job keeps them fresh with nobody watching; this makes the page
            # the operator is actually looking at current to the second. Best-effort: the
            # last-sync columns are a display nicety, never worth 500ing the dashboard.
            from .sync_cache import refresh_sync_caches

            try:
                refresh_sync_caches(managed)
            except Exception:  # noqa: BLE001 — see above
                logger.debug("Dashboard last-sync refresh failed", exc_info=True)
            # Annotate each managed row with the NED it actually runs on (live NSO
            # inventory), so the Managed tab shows it without a second page.
            ned_by_name = data.get("ned_by_nso_name") or {}
            for m in managed:
                m.ned_in_use = ned_by_name.get(m.nso_device_name)

        return render(
            request,
            self.template_name,
            {
                "data": data,
                "managed": managed,
                "instances": instances,
                "selected": instance.adapter_instance_id if instance else None,
            },
        )


class NSOOnboardView(AuthorizedView):
    """POST action: onboard one candidate device into NSO, then redirect to the dashboard.

    URL: POST /plugins/nso/onboard/  body: device=<pk>, instance=<adapter_instance_id>
    """

    # Provisioning calls the adapter after it commits the durable attempt: no operator transaction.
    policy = EndpointPolicy(Onboarding(), "adapter_action")

    def post(self, request):
        """Onboard the posted device into the selected (or default) NSO instance."""
        from .onboarding import onboard_candidate

        device, instance = self.target.device, self.target.related["instance"]

        redirect_url = reverse("plugins:netbox_nso_plugin:onboarding_dashboard")
        if instance is None:
            messages.error(request, "No NSO instance configured.")
            return redirect(redirect_url)

        ned_id = (request.POST.get("ned_id") or "").strip() or None
        try:
            result = onboard_candidate(device, instance, ned_id=ned_id)
        except Exception as exc:  # never 500 the action
            logger.exception("onboard action failed for device %s", device.pk)
            messages.error(request, f"Onboarding {device} failed ({type(exc).__name__}); see the server log.")
            return redirect(f"{redirect_url}?instance={instance.adapter_instance_id}")
        if result.get("permission_denied"):
            raise permissions_violation(result["permission_denied"])

        if result["ok"]:
            messages.success(
                request,
                f"Provisioning {device} into NSO ({instance.name})… this list updates automatically.",
            )
        else:
            error = result["error"]
            if isinstance(error, dict):
                error = error.get("message") or "A provision attempt is already active."
            messages.error(request, f"Could not onboard {device}: {error}")
        return redirect(f"{redirect_url}?instance={instance.adapter_instance_id}")


class NSOQuickManageView(AuthorizedView):
    """POST action: bring an already-in-NSO ('external') device under plugin management.

    The device exists in both NSO and NetBox but has no NSODeviceManagement record.
    Creates that record (no re-provisioning) and redirects to the dashboard.

    URL: POST /plugins/nso/manage/  body: device=<pk>, instance=<adapter_instance_id>,
    nso_name=<NSO device name>
    """

    policy = EndpointPolicy(Onboarding(), "native_mutation")

    def post(self, request):
        """Create the management record for the posted external device."""
        from .onboarding import manage_existing

        device, instance = self.target.device, self.target.related["instance"]

        redirect_url = reverse("plugins:netbox_nso_plugin:onboarding_dashboard")
        if instance is None:
            messages.error(request, "No NSO instance configured.")
            return redirect(redirect_url)

        nso_name = request.POST.get("nso_name") or device.name
        try:
            result = manage_existing(device, instance, nso_name)
        except PermissionsViolation:
            raise
        except Exception as exc:  # never 500 the action
            logger.exception("manage action failed for device %s", device.pk)
            messages.error(request, f"Managing {device} failed ({type(exc).__name__}); see the server log.")
            return redirect(f"{redirect_url}?instance={instance.adapter_instance_id}")

        if result["ok"]:
            messages.success(request, f"{device} is now managed by NSO ({instance.name}).")
        else:
            messages.error(request, f"Could not manage {device}: {result['error']}")
        return redirect(f"{redirect_url}?instance={instance.adapter_instance_id}")


class NSOOnboardStatusView(AuthorizedView):
    """Run the fenced provision-attempt sweep and report the management status.

    The dashboard invokes this view while a row is provisioning. The durable tombstone remains
    the sole completion owner. Once the row is terminal, this view only reports its status.

    URL: POST /plugins/nso/onboard-status/<pk>/  (pk = NSODeviceManagement id)
    """

    policy = EndpointPolicy(Management("add"), "adapter_action")

    def post(self, request, pk):
        """Sweep the provision attempt and return its onboarding status as JSON."""
        from .onboarding import advance_provisioning

        return JsonResponse(advance_provisioning(self.target.management))


class NSODerivedIntentTemplateListView(AuthorizedGenericView, generic.ObjectListView):
    """List database-managed interface-description templates."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/settings_object_list.html"
    queryset = NSODerivedIntentTemplate.objects.all()
    table = NSODerivedIntentTemplateTable
    filterset = NSODerivedIntentTemplateFilterSet
    actions = (AddObject, BulkExport, BulkDelete)


class NSODerivedIntentTemplateBulkDeleteView(AuthorizedGenericView, generic.BulkDeleteView):
    """Bulk-delete derived-intent templates."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/settings_bulk_delete.html"
    queryset = NSODerivedIntentTemplate.objects.all()
    table = NSODerivedIntentTemplateTable
    filterset = NSODerivedIntentTemplateFilterSet


class NSODerivedIntentTemplateView(AuthorizedGenericView, generic.ObjectView):
    """Display a derived-intent template."""

    policy = generic_policy()

    queryset = NSODerivedIntentTemplate.objects.all()


class NSODerivedIntentTemplateEditView(AuthorizedGenericView, generic.ObjectEditView):
    """Create or edit a derived-intent template."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/settings_object_edit.html"
    queryset = NSODerivedIntentTemplate.objects.all()
    form = NSODerivedIntentTemplateForm


class NSODerivedIntentTemplateDeleteView(AuthorizedGenericView, generic.ObjectDeleteView):
    """Delete a derived-intent template."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/settings_object_delete.html"
    queryset = NSODerivedIntentTemplate.objects.all()


class NSOPlatformNedMappingListView(AuthorizedGenericView, generic.ObjectListView):
    """List view for Platform→NED mappings."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/settings_object_list.html"
    queryset = NSOPlatformNedMapping.objects.all()
    table = NSOPlatformNedMappingTable
    filterset = NSOPlatformNedMappingFilterSet
    actions = (AddObject, BulkExport, BulkDelete)


class NSOPlatformNedMappingBulkDeleteView(AuthorizedGenericView, generic.BulkDeleteView):
    """Bulk-delete view for Platform→NED mappings."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/settings_bulk_delete.html"
    queryset = NSOPlatformNedMapping.objects.all()
    table = NSOPlatformNedMappingTable
    filterset = NSOPlatformNedMappingFilterSet


class NSOPlatformNedMappingView(AuthorizedGenericView, generic.ObjectView):
    """Detail view for a Platform→NED mapping."""

    policy = generic_policy()

    queryset = NSOPlatformNedMapping.objects.all()


class NSOPlatformNedMappingEditView(AuthorizedGenericView, generic.ObjectEditView):
    """Create/edit view for a Platform→NED mapping."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/settings_object_edit.html"
    queryset = NSOPlatformNedMapping.objects.all()
    form = NSOPlatformNedMappingForm


class NSOPlatformNedMappingDeleteView(AuthorizedGenericView, generic.ObjectDeleteView):
    """Delete view for a Platform→NED mapping."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/settings_object_delete.html"
    queryset = NSOPlatformNedMapping.objects.all()


# ── NSO Device Management CRUD ───────────────────────────────────────────────


class NSODevicesReturnMixin:
    """Return device-management forms to their originating NSO surface."""

    default_return_url = "plugins:netbox_nso_plugin:onboarding_dashboard"

    def get_return_url(self, request, obj=None):
        """Honor an explicit safe return URL, otherwise use the NSO Devices dashboard."""
        return super().get_return_url(request)


class NSODeviceManagementListView(AuthorizedGenericView, generic.ObjectListView):
    """List view for managed NSO devices.

    Refreshes the cached ``last_sync_*`` columns on each render via one bulk adapter
    call, so the list reflects current sync state without the operator first having to
    open each device's NSO tab. Compliance and per-protocol reconcile are NOT run here
    (those stay on the tab) — only the lightweight last-sync fields are polled.
    """

    policy = generic_policy()

    queryset = NSODeviceManagement.objects.select_related("device", "nso_instance")
    table = NSODeviceManagementTable
    filterset = NSODeviceManagementFilterSet
    actions = (AddObject, BulkExport, BulkDelete)

    def get_queryset(self, request):
        """Poll the adapter for last-sync state before the table is built."""
        qs = super().get_queryset(request)
        from .sync_cache import refresh_sync_caches

        refresh_sync_caches(qs)
        return qs


class NSODeviceManagementBulkDeleteView(AuthorizedGenericView, NSODevicesReturnMixin, generic.BulkDeleteView):
    """Bulk-delete view for managed NSO devices."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/nsodevicemanagement_bulk_delete.html"
    queryset = NSODeviceManagement.objects.select_related("device", "nso_instance")
    table = NSODeviceManagementTable
    filterset = NSODeviceManagementFilterSet


class NSODeviceManagementView(AuthorizedGenericView, generic.ObjectView):
    """Detail view for an NSO device management record."""

    policy = generic_policy()

    queryset = NSODeviceManagement.objects.select_related("device", "nso_instance")

    def get_extra_context(self, request, instance):
        """Inject live adapter data, falling back to cached snapshot on error."""
        from collections import Counter

        from . import adapter_client as client
        from .refusal_display import device_execution_summaries, project_rows, row_projection

        interfaces = None
        compliance = None
        adapter_error = None
        adapter_error_code = None

        if instance.adapter_device_id is not None:
            try:
                interfaces = client.get_interfaces_doc(instance.adapter_device_id).get("interfaces", [])
                compliance = client.get_state(instance.adapter_device_id)
            except AdapterError as exc:
                adapter_error = public_error_message(exc)
                adapter_error_code = exc.code
                # Fall back to snapshot so the page remains useful
                snapshot = instance.state_snapshot or {}
                interfaces = snapshot.get("interfaces")
                compliance = snapshot.get("compliance")

        rows = project_rows(
            NSOInterfaceState.objects.filter(interface__device=instance.device).select_related("interface")
        )
        compliance = {
            "managed_interfaces": len({row.interface_id for row in rows}),
            "by_status": dict(Counter(row_projection(row)["state"] for row in rows)),
            "last_checked_at": (compliance or {}).get("last_checked_at"),
        }
        return {
            "interfaces": interfaces,
            "compliance": compliance,
            "execution_summaries": device_execution_summaries(instance),
            "adapter_error": adapter_error,
            "adapter_error_code": adapter_error_code,
        }


class NSODeviceManagementEditView(AuthorizedGenericView, NSODevicesReturnMixin, generic.ObjectEditView):
    """Create/edit view for an NSO device management record."""

    policy = generic_policy()

    queryset = NSODeviceManagement.objects.all()
    form = NSODeviceManagementForm
    template_name = "netbox_nso_plugin/nsodevicemanagement_edit.html"

    def get_extra_context(self, request, instance):
        """Label the persistent return control for the actual originating surface."""
        context = super().get_extra_context(request, instance)
        return_url = self.get_return_url(request, instance)
        if return_url.startswith("/dcim/devices/") and return_url.endswith("/nso/"):
            context["nso_return_label"] = "Back to device NSO tab"
        else:
            context["nso_return_label"] = "Back to NSO Devices"
        return context


class NSODeviceManagementDeleteView(AuthorizedGenericView, NSODevicesReturnMixin, generic.ObjectDeleteView):
    """Delete view for an NSO device management record."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/nsodevicemanagement_delete.html"
    queryset = NSODeviceManagement.objects.all()


# ── Adapter actions ──────────────────────────────────────────────────────────

_ACTION_LABELS = {
    "sync": "Sync",
    "refresh-nso-state": "Refresh NSO state",
    "detect-drift": "Detect Drift",
    "connect": "Test Connection",
    "apply": "Apply Intent",
}


class ApplyRefused(Exception):
    """A precondition of the Apply is unmet, so no job is triggered and no row is promoted.

    A refusal carries delivery-registry keys and a phrase from the vocabulary below, never
    text: :func:`_apply_refusal_message` rebuilds the operator wording from those fields at
    the boundary, so nothing a raise site was told can be serialized into a response.
    """


class ApplyDeadlineExpired(ApplyRefused):
    """The preparation budget ran out before every scope was shipped."""


class ApplySnmpRefused(ApplyRefused):
    """The store-only SNMP refresh was refused, so this Apply would commit stale intent."""


class ApplyPreparationRefused(ApplyRefused):
    """One in-protocol scope's store-only preparation did not land."""

    def __init__(self, key, failure):
        super().__init__()
        self.key = key
        self.failure = failure


class ApplyDirectRefused(ApplyRefused):
    """One switching snapshot was not prepared after earlier slots may have been prepared."""

    def __init__(self, key, applied, failure):
        super().__init__()
        self.key = key
        self.applied = tuple(applied)
        self.failure = failure


class ApplyPromotionFailed(ApplyRefused):
    """NetBox could not mark the selected intent as deploying, so nothing was submitted."""


class ApplyIntentChanged(ApplyRefused):
    """Intent changed after one selected receipt was stored, so Apply must be retried."""


@dataclass(frozen=True)
class PreparedApply:
    """The durable identity of one prepared manual Apply."""

    attempt_id: object
    send_seq: int | None = None


_APPLY_PREVIEW_SALT = "netbox_nso_plugin.apply_preview"
_APPLY_PREVIEW_MAX_AGE = 900
_FRESH_PREVIEW_MESSAGE = (
    "Apply needs a fresh preview. The selection or executable inputs changed, or the preview expired."
)


def _confirmed_apply(request, management):
    """Load and promote the exact user-bound preview without preparing receipts."""
    from .apply_preflight import request_identity
    from .apply_state import IntentChangedDuringPreparation
    from .durable_capture import promote_snapshots
    from .models import NSOApplyAttempt

    token = request.POST.get("apply_preview", "")
    if len(token) > 1024:
        raise ApplyIntentChanged
    try:
        reference = signing.loads(token, salt=_APPLY_PREVIEW_SALT, max_age=_APPLY_PREVIEW_MAX_AGE)
    except signing.BadSignature as exc:
        raise ApplyIntentChanged from exc
    if (
        not isinstance(reference, dict)
        or set(reference) != {"attempt", "user", "management"}
        or reference["user"] != request.user.pk
        or reference["management"] != management.pk
    ):
        raise ApplyIntentChanged
    attempt = NSOApplyAttempt.objects.filter(
        pk=reference["attempt"], management=management, trigger_kind="manual"
    ).first()
    if attempt is None:
        raise ApplyIntentChanged
    try:
        identity = request_identity(attempt)
    except AdapterError as exc:
        raise ApplyIntentChanged from exc
    try:
        promote_snapshots(attempt)
    except IntentChangedDuringPreparation as exc:
        raise ApplyIntentChanged from exc
    except DatabaseError as exc:
        raise ApplyPromotionFailed from exc
    return PreparedApply(attempt.pk, attempt.send_seq), MappingProxyType(attempt.selected), identity


def _fresh_apply_preview_response(request, management, *, is_ajax):
    if is_ajax:
        return JsonResponse(
            {
                "status": "preflight_stale",
                "message": _FRESH_PREVIEW_MESSAGE,
                "preview_url": reverse("plugins:netbox_nso_plugin:device_apply_preview", args=[management.device_id]),
            },
            status=409,
        )
    messages.warning(request, _FRESH_PREVIEW_MESSAGE)
    return redirect(_device_nso_tab_url(management.device_id))


#: What a preparation step did, in the operator's words. A closed vocabulary: with the
#: delivery-registry labels it is everything a refusal may say.
_PREPARE_FAILED = "failed"
_PREPARE_NOT_SETTLED = "did not settle successfully"
_PREPARE_NOT_STARTED = "did not start before the preparation deadline expired"

_APPLY_DEADLINE_MESSAGE = "Apply stopped before submission because the intent preparation deadline expired."
_PREFLIGHT_STORE_MESSAGE = (
    "Apply preview stopped because NetBox could not store the preflight result. "
    "No stream was admitted. Try a fresh preview."
)
_APPLY_PROMOTION_MESSAGE = (
    "Apply stopped because NetBox could not mark the selected intent as deploying. "
    "No Apply job was enqueued and all local promotion marks were rolled back."
)
_APPLY_INTENT_CHANGED_MESSAGE = (
    "Apply stopped because NetBox intent changed during preparation. No Apply job was enqueued and no row was "
    "promoted. Switching snapshots might already be prepared. Retry Apply for the current intent."
)
_APPLY_REFUSED_MESSAGE = (
    "Apply stopped before submission because a precondition was unmet. Nothing was applied and no row was promoted."
)


def _push_error_message(mgmt, scope) -> str:
    """Map the persisted failure code for *scope* to safe operator text."""
    mgmt.refresh_from_db(fields=["intent_push_errors"])
    entry = (mgmt.intent_push_errors or {}).get(scope)
    if not isinstance(entry, dict):
        return "No cause was recorded."
    return public_error_message(AdapterError("", code=entry.get("code")))


def _snmp_refusal_message(mgmt) -> str:
    """Operator wording for the SNMP-refusal stop, rebuilt from the recorded cause."""
    return (
        f"Apply stopped: this device's SNMP intent refresh was refused "
        f"({_push_error_message(mgmt, 'snmp')}), so applying now would commit the SNMP intent the "
        "adapter still holds. Nothing was applied and no row was promoted."
    )


def _delivery_label(key) -> str:
    """Return one delivery key's operator label, which only the registry may supply."""
    from . import delivery

    return delivery.delivery_keys()[key].label


def _prepare_failure_message(key, failure) -> str:
    """Describe an in-protocol preparation failure that promoted nothing."""
    return (
        f"Apply stopped: {_delivery_label(key)} intent preparation {failure}. "
        "Nothing was applied and no row was promoted."
    )


def _direct_prepare_failure_message(key, applied_keys, failure) -> str:
    """Describe a switching preparation failure and any completed snapshots."""
    if applied_keys:
        applied = ", ".join(_delivery_label(applied_key) for applied_key in applied_keys)
        completed = f"Switching snapshots already prepared: {applied}."
    else:
        completed = "No switching snapshot completed before this failure."
    return (
        f"Apply stopped: {_delivery_label(key)} preparation {failure}. {completed} "
        "No Apply job was enqueued and no row was promoted."
    )


def _apply_refusal_message(exc, mgmt) -> str:
    """Rebuild the operator wording from the refusal's TYPE and its registry-keyed fields.

    CodeQL py/stack-trace-exposure: nothing here reads the exception's own text, and an
    unrecognised refusal says only that a precondition was unmet.
    """
    if isinstance(exc, ApplySnmpRefused):
        return _snmp_refusal_message(mgmt)
    if isinstance(exc, ApplyDirectRefused):
        return _direct_prepare_failure_message(exc.key, exc.applied, exc.failure)
    if isinstance(exc, ApplyPreparationRefused):
        return _prepare_failure_message(exc.key, exc.failure)
    if isinstance(exc, ApplyPromotionFailed):
        return _APPLY_PROMOTION_MESSAGE
    if isinstance(exc, ApplyIntentChanged):
        return _APPLY_INTENT_CHANGED_MESSAGE
    if isinstance(exc, ApplyDeadlineExpired):
        return _APPLY_DEADLINE_MESSAGE
    return _APPLY_REFUSED_MESSAGE


def _audit_capture(mgmt, scopes, trigger, remaining_budget) -> None:
    """Front one Apply capture with a pre-capture audit inside the Apply's send deadline.

    The audit budgets on ``time.monotonic()`` while the send deadline is on the drain's
    clock, so it is handed the Apply's REMAINING share rather than the deadline value.
    """
    import time

    from .renderer_audit import RendererAuditBudgetExceeded, RendererAuditRepairFailed, audit_renderer_scopes

    try:
        audit_renderer_scopes(
            mgmt.device_id,
            scopes,
            trigger=trigger,
            pre_capture=True,
            deadline=time.monotonic() + remaining_budget(),
        )
    except RendererAuditBudgetExceeded as exc:
        raise ApplyDeadlineExpired from exc
    except RendererAuditRepairFailed as exc:
        raise ApplyRefused from exc


def _push_direct_snapshots(mgmt, registry, remaining_budget, prepare_deadline) -> tuple[dict[str, int], dict[str, int]]:
    """Prepare switching snapshots and return selection and source revisions."""
    from . import delivery, drain
    from .renderer_audit import RendererAuditBudgetExceeded, RendererAuditRepairFailed

    applied_direct_keys = []
    selected = {}
    source_revisions = {}
    for entry in (candidate for candidate in registry.values() if not candidate.in_protocol):
        try:
            remaining_budget()
        except ApplyDeadlineExpired as exc:
            raise ApplyDirectRefused(entry.key, applied_direct_keys, _PREPARE_NOT_STARTED) from exc
        try:
            response = drain.push_now(
                mgmt.device_id,
                entry.key,
                mode=delivery.MODE_NORMAL,
                force=True,
                deadline_at=prepare_deadline,
            )
        except (
            AdapterError,
            DatabaseError,
            drain.ClaimBusy,
            delivery.SendDeadlineExceeded,
            RendererAuditBudgetExceeded,
            RendererAuditRepairFailed,
        ) as exc:
            logger.warning("Apply switching preparation failed for device %s: %s", mgmt.device_id, exc)
            raise ApplyDirectRefused(entry.key, applied_direct_keys, _PREPARE_FAILED) from exc
        if response is None:
            raise ApplyDirectRefused(entry.key, applied_direct_keys, _PREPARE_NOT_SETTLED)
        revision = response.get("selection_revision") if isinstance(response, dict) else None
        if type(revision) is not int or revision <= 0:
            raise ApplyDirectRefused(entry.key, applied_direct_keys, _PREPARE_NOT_SETTLED)
        source_revision = response.get("source_revision")
        if type(source_revision) is not int or source_revision < 0:
            raise ApplyDirectRefused(entry.key, applied_direct_keys, _PREPARE_NOT_SETTLED)
        selected[entry.section] = revision
        source_revisions[entry.key] = source_revision
        applied_direct_keys.append(entry.key)
    return selected, source_revisions


def _prepare_apply(mgmt):
    """Pre-Apply bookkeeping for one device's single Apply.

    Refresh adapter intent mirrors with store-only pushes. Prepare LACP and
    switchport snapshots after those pushes succeed. Capture the exact owner
    snapshots without changing their status. Confirmation promotes admitted owners.

    Return the durable attempt identity and an immutable adapter-stream selector.
    Raises :class:`ApplyRefused` when a preparation call escapes or the SNMP refresh is
    refused. Preparation completes before promotion, so an abort leaves no rows to roll back.
    Completed switching preparations remain selectable until another preparation replaces them.
    """
    from . import delivery, drain
    from .renderer_audit import RendererAuditBudgetExceeded, RendererAuditRepairFailed
    from .signals import stored_static_route_count

    prepare_deadline = drain._send_clock() + drain.SEND_DEADLINE.total_seconds()

    def remaining_budget():
        remaining = prepare_deadline - drain._send_clock()
        if remaining <= 0:
            raise ApplyDeadlineExpired
        return remaining

    _audit_capture(mgmt, tuple(delivery.delivery_keys()), "views._prepare_apply", remaining_budget)

    # Each of these takes its OWN forced claim, so Apply re-ships the operator's intent
    # whatever the acknowledged baseline says and whatever a queued claim was carrying:
    #   - LACP / switchport: owned in NetBox, never mirrored as adapter intent.
    #   - VLAN: the name lives on ipam.VLAN. Its signal queues a fresh snapshot, and this
    #     forced refresh also repairs any older missed or failed delivery before Apply.
    #   - interface description/enabled: an owned attribute (status in OWNED_STATES)
    #     whose adapter intent went stale is re-sent so Apply actually re-applies it.
    #     Ownership is status-based and kept durable by the reconciler's owned-guard,
    #     so this no longer re-pushes a row that genuinely drifted back to 'imported'.
    #   - route-policy / SVI / subinterface / BFD / MTU: mirrored as adapter intent (reactive
    #     push on accept/edit), but that mirror can go stale/empty (a failed push, an
    #     out-of-band adapter reset). These are all marked accepted->deploying below, so
    #     re-send the owned snapshot too — otherwise Apply applies nothing and the row
    #     sticks 'deploying' forever (observed on rg03 for route-policy: an owned as-path
    #     with no adapter intent row; SVI/subinterface/BFD/MTU share the same failure mode).
    #   - SNMP: mirrored reactively on accept and a failed push is swallowed, so the adapter
    #     mirror can be stale or absent. Refreshed store-only below — the Apply commits it.
    registry = delivery.delivery_keys()
    static_route_stored = False
    with drain.capture_successful_pushes() as pushed:
        for entry in (candidate for candidate in registry.values() if candidate.in_protocol):
            if entry.key == "snmp":
                continue
            remaining_budget()
            try:
                response = drain.push_now(
                    mgmt.device_id,
                    entry.key,
                    mode=delivery.MODE_STORE_ONLY,
                    force=True,
                    deadline_at=prepare_deadline,
                )
            except (
                AdapterError,
                DatabaseError,
                drain.ClaimBusy,
                delivery.SendDeadlineExceeded,
                RendererAuditBudgetExceeded,
                RendererAuditRepairFailed,
            ) as exc:
                logger.warning("Apply push failed for device %s: %s", mgmt.device_id, exc)
                raise ApplyPreparationRefused(entry.key, _PREPARE_FAILED) from exc
            if response is None:
                raise ApplyPreparationRefused(entry.key, _PREPARE_NOT_SETTLED)
            if entry.key == "static_route":
                # A forced claim is dropped only on a real rejection, and a static route settles
                # on a generation the adapter has to be holding. Promoting on a push the adapter
                # refused would create a 'deploying' row no result can ever name, stuck until
                # the backstop calls it failed.
                static_route_stored = stored_static_route_count(response) is not None

        # A normal SNMP push can enqueue a shrink-removal job before this Apply. Store the
        # snapshot without executing it, then select that exact receipt for promotion below.
        remaining_budget()
        try:
            outcome = drain.drain_key(
                mgmt.device_id,
                "snmp",
                mode=delivery.MODE_STORE_ONLY,
                force=True,
                deadline_at=prepare_deadline,
            )
        except (
            AdapterError,
            DatabaseError,
            drain.ClaimBusy,
            delivery.SendDeadlineExceeded,
            RendererAuditBudgetExceeded,
            RendererAuditRepairFailed,
        ) as exc:
            logger.warning("Apply push failed for device %s: %s", mgmt.device_id, exc)
            raise ApplyPreparationRefused("snmp", _PREPARE_FAILED) from exc
        if outcome == drain.REFUSED:
            # A store-only claim may not carry deletion authority (§4.3(d)), so the adapter still
            # holds the SNMP intent the operator deleted and this Apply would commit it.
            # Delivering that authority takes a NORMAL claim, whose removal and auto-apply jobs
            # are exactly what the store-only push exists to avoid ahead of trigger_apply and
            # would 409 this Apply anyway. So the precondition is reported rather than worked
            # around: the tick drains the pending claim and the operator re-applies.
            raise ApplySnmpRefused
        if outcome != drain.SUCCEEDED:
            raise ApplyPreparationRefused("snmp", _PREPARE_NOT_SETTLED)

    # Audit before switching preparation so a repair invalidates stale receipts without leaving a slot.
    _audit_capture(mgmt, tuple(registry), "views._prepare_apply.finalize", remaining_budget)

    # Switching preparations select the exact adapter slot returned by each POST.
    direct_selected, direct_source_revisions = _push_direct_snapshots(
        mgmt, registry, remaining_budget, prepare_deadline
    )

    if not static_route_stored:
        logger.warning(
            "Apply: the static-route intent push was not acknowledged for device %s: "
            "leaving those rows accepted because the adapter does not hold their intent",
            mgmt.device_id,
        )
    try:
        from .apply_state import IntentChangedDuringPreparation, capture_current_intent

        attempt = capture_current_intent(
            mgmt,
            registry,
            pushed,
            direct_selected=direct_selected,
            direct_source_revisions=direct_source_revisions,
            apply_attempt_id=uuid4(),
            static_route_stored=static_route_stored,
        )
    except IntentChangedDuringPreparation as exc:
        raise ApplyIntentChanged from exc
    except DatabaseError as exc:
        logger.warning("Apply deploying-mark transaction failed for device %s: %s", mgmt.device_id, exc)
        raise ApplyPromotionFailed from exc
    attempt.refresh_from_db(fields=["selected"])
    return PreparedApply(attempt.pk), MappingProxyType(attempt.selected)


def _rollback_prepare_apply(prepared, *, keep_streams=()) -> None:
    """Restore durable snapshots for streams without an enqueued generation."""
    from .durable_capture import restore_attempt

    if not isinstance(prepared, PreparedApply):
        raise TypeError("Apply rollback requires a durable prepared attempt")
    restore_attempt(prepared.attempt_id, keep_streams=keep_streams)


def _record_apply_response(prepared, *, http_status, response) -> bool:
    """Persist the exact replayable adapter answer for one local attempt."""
    from .apply_submission import record_response

    if not isinstance(prepared, PreparedApply):
        raise TypeError("Apply response recording requires a durable prepared attempt")
    return record_response(prepared.attempt_id, http_status=http_status, response=response, send_seq=prepared.send_seq)


def _stream_reason_message(prefix, reasons) -> str:
    """Format adapter stream reasons for an operator-visible Apply message."""
    if not isinstance(reasons, dict) or not reasons:
        return prefix
    detail = ", ".join(f"{stream} ({reason})" for stream, reason in sorted(reasons.items()))
    return f"{prefix}: {detail}."


_APPLY_UNEXECUTABLE_REASONS = frozenset(
    {
        "interface_attribute_eligibility_unresolved",
        "mixed_detach_replacement",
        "no_executable_interface",
        "unresolved_interface_identity",
        "outstanding_deletion_provenance",
    }
)
_PUBLIC_JOB_TYPES = frozenset(
    {"apply", "connect", "detect_drift", "provision", "removal", "sync", "sync_from_nso", "sync_now"}
)


def _validated_unexecutable_reasons(detail) -> dict:
    """Return only the adapter contract's fixed stream and reason vocabulary."""
    from . import delivery

    streams = detail.get("streams") if isinstance(detail, dict) else None
    valid_streams = {entry.section for entry in delivery.delivery_keys().values()}
    if (
        not isinstance(streams, dict)
        or not streams
        or any(
            stream not in valid_streams or type(reason) is not str or reason not in _APPLY_UNEXECUTABLE_REASONS
            for stream, reason in streams.items()
        )
    ):
        return {}
    return streams


class NSODeviceActionView(AuthorizedView):
    """Trigger an adapter action (sync / detect-drift / connect) via POST."""

    policy = EndpointPolicy(Management("change"), "adapter_action")

    def _incumbent_job(self, request, mgmt, exc, *, action, is_ajax):
        """Report the job that caused the admission conflict with truthful queue wording."""
        from . import adapter_client as client

        detail = exc.detail if isinstance(exc.detail, dict) else {}
        job_id = detail.get("job_id")
        if type(job_id) is not int or job_id <= 0:
            job_id = None
        incumbent_type = None
        if job_id is not None:
            try:
                incumbent_type = (client.get_job(job_id) or {}).get("type")
            except AdapterError:
                incumbent_type = None
        if incumbent_type not in _PUBLIC_JOB_TYPES:
            incumbent_type = None
        incumbent_state = "queued or running" if action == "apply" else "queued"
        msg = (
            f"Another job is already {incumbent_state}: {incumbent_type}."
            if incumbent_type
            else f"A job is already {incumbent_state} for this device."
        )
        if job_id is not None:
            msg += f" (Job ID: {job_id})"
        if is_ajax:
            return JsonResponse(
                {"status": "conflict", "message": msg, "job_id": job_id, "job_type": incumbent_type},
                status=409,
            )
        messages.warning(request, msg)
        return redirect(_device_nso_tab_url(mgmt.device.pk))

    def _apply_unreadable_response(self, request, mgmt, message, *, is_ajax):
        """Report an unreadable successful Apply response without reverting promoted rows."""
        logger.error(
            "Adapter accepted Apply for device %s but returned an unreadable response: %s", mgmt.device_id, message
        )
        if is_ajax:
            return JsonResponse({"status": "error", "message": message}, status=502)
        messages.error(request, message)
        return redirect(_device_nso_tab_url(mgmt.device.pk))

    def _apply_result(self, request, mgmt, result, prepared, selected, *, label, is_ajax):
        """Surface one successful Apply response and its complete generation chain."""
        if not isinstance(result, dict):
            return self._apply_unreadable_response(
                request, mgmt, "Adapter returned an invalid Apply response.", is_ajax=is_ajax
            )
        outcome = result.get("outcome")
        if outcome not in ("promoted", "no_op"):
            return self._apply_unreadable_response(
                request, mgmt, "Adapter returned an invalid Apply outcome.", is_ajax=is_ajax
            )
        _record_apply_response(prepared, http_status=200 if outcome == "no_op" else 202, response=result)
        expected_selected, skipped, partition_error = apply_stream_partition(result, selected)
        if partition_error:
            if outcome == "no_op" and result.get("generations") == []:
                _rollback_prepare_apply(prepared)
            return self._apply_unreadable_response(request, mgmt, partition_error, is_ajax=is_ajax)
        if outcome == "no_op":
            if set(skipped) != set(expected_selected) or result.get("generations") != []:
                if result.get("generations") == []:
                    _rollback_prepare_apply(prepared)
                return self._apply_unreadable_response(
                    request, mgmt, "Adapter returned incomplete Apply skip results.", is_ajax=is_ajax
                )
            _rollback_prepare_apply(prepared)
            msg = _stream_reason_message("Apply did not enqueue a job. Skipped streams", skipped)
            if is_ajax:
                return JsonResponse(
                    {
                        "status": "no_op",
                        "message": msg,
                        "skipped": skipped,
                        "generations": [],
                    }
                )
            messages.info(request, msg)
            return redirect(_device_nso_tab_url(mgmt.device.pk))
        generations = result.get("generations")
        if not isinstance(generations, list) or not generations:
            return self._apply_unreadable_response(
                request, mgmt, "Adapter promoted Apply without a generation chain.", is_ajax=is_ajax
            )
        promoted_streams, coverage_error = promoted_stream_coverage(generations, expected_selected, skipped)
        if coverage_error:
            return self._apply_unreadable_response(request, mgmt, coverage_error, is_ajax=is_ajax)
        job_id = generations[0]["job_id"]
        response_job_id = result.get("job_id")
        if job_id is None or type(response_job_id) is not int or response_job_id != job_id:
            # The promoted rows keep their mark (a generation carries them), but a stream
            # the adapter skipped has none, so nothing would ever settle it.
            _rollback_prepare_apply(prepared, keep_streams=promoted_streams)
            msg = (
                f"Apply promoted {len(generations)} generation(s), but the adapter reported an invalid head job. "
                "The promoted rows remain applying until a result settles them."
            )
            if is_ajax:
                return JsonResponse(
                    {"status": "error", "message": msg, "generations": generations},
                    status=502,
                )
            messages.error(request, msg)
            return redirect(_device_nso_tab_url(mgmt.device.pk))
        _rollback_prepare_apply(prepared, keep_streams=promoted_streams)
        msg = f"{label} triggered. Tracking {len(generations)} generation(s) from Job ID {job_id}."
        if skipped:
            msg = f"{msg} {_stream_reason_message('Skipped streams', skipped)}"
        if is_ajax:
            return JsonResponse(
                {
                    "status": "ok",
                    "message": msg,
                    "job_id": job_id,
                    "skipped": skipped,
                    "generations": generations,
                }
            )
        messages.success(request, msg)
        return redirect(_device_nso_tab_url(mgmt.device.pk))

    def _adapter_error(self, request, mgmt, exc, prepared, *, action, label, is_ajax):
        """Restore only a rejected sole send and preserve uncertain admissions."""
        definitely_not_enqueued = exc.definitely_not_enqueued
        rejected = False
        if prepared is not None and definitely_not_enqueued:
            rejected = _record_apply_response(prepared, http_status=exc.status_code, response=exc.rejection_response)
        if prepared is not None and (prepared.send_seq != 1 or definitely_not_enqueued and not rejected):
            msg = (
                "The adapter could not resolve this Apply retry. An earlier submission may already be admitted. "
                "Its state is unchanged. Restore adapter access and retry; reconciliation will resolve the admission."
            )
            if is_ajax:
                return JsonResponse({"status": "error", "message": msg}, status=502)
            messages.error(request, msg)
            return redirect(_device_nso_tab_url(mgmt.device.pk))
        if rejected:
            _rollback_prepare_apply(prepared)
        if isinstance(exc, PreflightStale):
            return _fresh_apply_preview_response(request, mgmt, is_ajax=is_ajax)
        if exc.code == "conflict":
            return self._incumbent_job(request, mgmt, exc, action=action, is_ajax=is_ajax)
        if action == "apply" and exc.code == "apply_unexecutable":
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            msg = _stream_reason_message(
                "Apply cannot execute the selected streams",
                _validated_unexecutable_reasons(detail),
            )
            if is_ajax:
                return JsonResponse({"status": "error", "message": msg}, status=409)
            messages.error(request, msg)
            return redirect(_device_nso_tab_url(mgmt.device.pk))
        # No deployment-gate branch here: the gate is the plugin's own middleware, which
        # answers the POST before this view runs. An adapter 503 is an ordinary adapter
        # failure and receives the same fixed public message as other adapter failures.
        if is_ajax:
            return JsonResponse({"status": "error", "message": public_error_message(exc)}, status=502)
        messages.error(request, f"Adapter error triggering {label}: {public_error_message(exc)}")
        return redirect(_device_nso_tab_url(mgmt.device.pk))

    def post(self, request, pk, action):
        """Fire the requested action against the nso-adapter and redirect back."""
        from . import adapter_client as client

        mgmt = self.target.management
        label = _ACTION_LABELS.get(action, action)
        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

        if action not in _ACTION_LABELS:
            if is_ajax:
                return JsonResponse({"status": "error", "message": f"Unknown action: {action}"}, status=400)
            messages.error(request, f"Unknown action: {action}")
            return redirect(mgmt.device.get_absolute_url())

        if not mgmt.link_ready:
            msg = _LINK_NOT_READY_MESSAGE
            if is_ajax:
                return JsonResponse({"status": "error", "message": msg}, status=409)
            messages.warning(request, msg)
            return redirect(_device_nso_tab_url(mgmt.device.pk))

        action_fn = {
            "sync": client.trigger_sync,
            "refresh-nso-state": client.trigger_sync_from_nso,
            "detect-drift": client.trigger_detect_drift,
            "connect": client.trigger_connect,
            "apply": client.trigger_apply,
        }[action]

        # Confirmation uses the exact durable selector from the preview.
        prepared = None
        selected = None
        try:
            if action == "apply":
                prepared, selected, identity = _confirmed_apply(request, mgmt)
        except ApplyIntentChanged:
            return _fresh_apply_preview_response(request, mgmt, is_ajax=is_ajax)
        except (ApplyRefused, DeploymentQuiesced) as exc:
            # CodeQL py/stack-trace-exposure: rebuild the wording from the refusal type and
            # its registry-keyed fields, never from the exception object.
            msg = _apply_refusal_message(exc, mgmt)
            logger.warning("Apply refused for device %s (%s): %s", mgmt.device_id, type(exc).__name__, msg)
            if is_ajax:
                return JsonResponse({"status": "error", "message": msg}, status=409)
            messages.error(request, msg)
            return redirect(_device_nso_tab_url(mgmt.device.pk))

        try:
            result = (
                action_fn(mgmt.adapter_device_id, prepared.attempt_id, selected, identity)
                if action == "apply"
                else action_fn(mgmt.adapter_device_id)
            )
            if action == "apply":
                return self._apply_result(request, mgmt, result, prepared, selected, label=label, is_ajax=is_ajax)

            job_id = result.get("job_id") if result else None
            if is_ajax:
                return JsonResponse({"status": "ok", "job_id": job_id})
            if job_id:
                messages.success(request, f"{label} triggered — Job ID: {job_id}. Refresh the page to see results.")
            else:
                messages.success(request, f"{label} triggered.")
        except AdapterError as exc:
            # Reconciliation owns any admission that this submission cannot rule out.
            return self._adapter_error(
                request,
                mgmt,
                exc,
                prepared,
                action=action,
                label=label,
                is_ajax=is_ajax,
            )

        return redirect(_device_nso_tab_url(mgmt.device.pk))


class NSOIntentResyncView(AuthorizedView):
    """POST: re-sync orphaned adapter intent to NetBox ownership (clears split-brain).

    Re-pushes the device's current owned intent for every orphaned scope; the adapter's
    full-replace then drops the rows NetBox no longer owns. Never writes to the device.
    """

    policy = EndpointPolicy(Management("change"), "adapter_action")

    def post(self, request, pk):
        """Re-sync orphaned adapter intent for the device, then redirect to the NSO tab."""
        from .intent_drift import resync_intent

        mgmt = self.target.management
        if mgmt.adapter_device_id is None:
            messages.warning(request, "Device is not yet onboarded to the adapter.")
            return redirect(_device_nso_tab_url(mgmt.device.pk))
        try:
            done, failed = resync_intent(mgmt.device, mgmt)
            if done:
                messages.success(request, f"Re-synced adapter intent — cleared orphaned: {', '.join(done)}.")
            if failed:
                # A refused or unanswered push cleared nothing, so it is reported as the
                # failure it is; the NSO tab renders the per-scope cause the claim recorded.
                messages.error(
                    request,
                    f"The adapter did not acknowledge: {', '.join(failed)}. That intent is still "
                    "orphaned. See the per-scope push error on this tab, then retry.",
                )
            if not done and not failed:
                messages.info(request, "No orphaned adapter intent to clear.")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Intent re-sync failed for device %s: %s", mgmt.device_id, exc)
            messages.error(request, "Intent re-sync failed. See the server log.")
        return redirect(_device_nso_tab_url(mgmt.device.pk))


#: Why an adapter action waits: the row's link is not served, so the adapter may act on another binding.
_LINK_NOT_READY_MESSAGE = (
    "The adapter link of this device is not recorded yet, so adapter actions wait. See the link state on the NSO tab."
)


def _link_retry_message(run) -> tuple[str, str]:
    """Return the message level and text for the outcome of one Retry link attempt."""
    from .link_runner import LinkResult

    if run.result is LinkResult.LINKED:
        if run.recorded:
            return "success", "Device linked to the adapter."
        return (
            "warning",
            "The adapter linked this device, but NetBox could not save the result. The next link run records it.",
        )
    if run.result in (LinkResult.REFUSED, LinkResult.FAILED, LinkResult.UNCERTAIN):
        text = f"Still couldn't link this device to the adapter: {run.message}"
        if not run.recorded:
            text += " NetBox could not save this result; the next link run retries."
        return "error", text
    return {
        LinkResult.SUPERSEDED: (
            "warning",
            "The device or its NSO identity changed during the link attempt. The link runs again for the new values.",
        ),
        LinkResult.NOT_OWED: ("success", "Device linked to the adapter."),
        LinkResult.PROVISIONING: ("warning", "A provision is in progress for this device; the link runs after it."),
        LinkResult.BUSY: (
            "warning",
            "A link attempt is already running for this device; its result will appear on the tab.",
        ),
        LinkResult.RETIRING: (
            "warning",
            "The link waits until the adapter device of the previous NetBox device is retired. It runs again later.",
        ),
        LinkResult.PAUSED: ("warning", "Intent deployment is quiesced; the link runs after it resumes."),
        LinkResult.ADDRESSES_CHANGED: (
            "warning",
            "The device addresses changed during the link attempt. The link runs again.",
        ),
        LinkResult.GONE: (
            "warning",
            "The NSO management record of this device was deleted during the link attempt, so NetBox saved no result.",
        ),
        LinkResult.BACKOFF: ("warning", "The link waits for its retry time."),
    }[run.result]


#: The Retry message when a lock wait timed out, by whether the link request was saved first.
_LINK_RETRY_LOCKED_MESSAGES = {
    False: "Another change holds the NSO management record of this device, so NetBox requested no link. Retry the link.",
    True: (
        "The link is requested, but another change holds a record it needs, so this attempt did not run. "
        "The next link run tries again."
    ),
}


class NSOAdapterLinkRetryView(AuthorizedView):
    """POST: request and run one adapter link attempt now, and report that attempt's own outcome."""

    policy = EndpointPolicy(Management("change"), "adapter_action")

    def post(self, request, pk):
        """Request the link, run one attempt in this request, then redirect to the NSO tab."""
        import time

        from django.db import OperationalError

        from . import link_runner
        from .jobs import lock_wait_timed_out, lock_waits_until

        mgmt = self.target.management
        deadline = time.monotonic() + link_runner.LINK_ATTEMPT_BUDGET_SECONDS
        requested = False
        try:
            # The attempt budget bounds the lock waits too, also when the database sets no lock timeout.
            with lock_waits_until(deadline):
                requested = link_runner.request_link(mgmt.pk) is not None
                # A row deleted after the authorization has no demand to run; the periodic pass retires its device.
                run = (
                    link_runner.run_link(mgmt.pk, deadline=deadline)
                    if requested
                    else link_runner.LinkRun(link_runner.LinkResult.GONE, True)
                )
        except OperationalError as exc:
            if not lock_wait_timed_out(exc):
                raise
            messages.warning(request, _LINK_RETRY_LOCKED_MESSAGES[requested])
            return redirect(_device_nso_tab_url(mgmt.device.pk))
        level, text = _link_retry_message(run)
        getattr(messages, level)(request, text)
        return redirect(_device_nso_tab_url(mgmt.device.pk))


class NSOForceRemovalView(AuthorizedView):
    """POST: re-run a blocked removal with the adapter's collateral guard disabled.

    The operator override for a ``removal_blocked_collateral`` failure: the tab banner
    shows the orphaned service rows and the dry-run device delta the adapter refused to
    commit; this deliberately flushes them (the adapter re-runs the scope's PUT-replace
    with ``force=true``). Destructive by design — the button carries a confirm dialog.
    """

    policy = EndpointPolicy(Management("change"), "adapter_action")

    def post(self, request, pk):
        """Queue the forced removal for the POSTed scope and report the job id."""
        from . import adapter_client as client

        mgmt = self.target.management
        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
        scope = (request.POST.get("scope") or "").strip()

        if not scope:
            if is_ajax:
                return JsonResponse({"status": "error", "message": "Missing removal scope."}, status=400)
            messages.error(request, "Missing removal scope.")
            return redirect(_device_nso_tab_url(mgmt.device.pk))
        if not mgmt.link_ready:
            msg = _LINK_NOT_READY_MESSAGE
            if is_ajax:
                return JsonResponse({"status": "error", "message": msg}, status=409)
            messages.warning(request, msg)
            return redirect(_device_nso_tab_url(mgmt.device.pk))

        try:
            result = client.trigger_force_removal(mgmt.adapter_device_id, scope)
            job_id = result.get("job_id") if result else None
            if is_ajax:
                return JsonResponse({"status": "ok", "job_id": job_id})
            messages.success(
                request,
                f"Force removal ({scope}) queued — Job ID: {job_id}. "
                "The orphaned service rows will be retracted from the device.",
            )
        except AdapterError as exc:
            if is_ajax:
                return JsonResponse({"status": "error", "message": public_error_message(exc)}, status=502)
            messages.error(request, f"Adapter error triggering force removal: {public_error_message(exc)}")
        return redirect(_device_nso_tab_url(mgmt.device.pk))


class _NSOGenerationActionView(AuthorizedView, abstract=True):
    """Apply one generation-scoped barrier action to the blocked head."""

    action = ""
    client_method = ""

    def post(self, request, pk):
        """CAS the operator action against the generation shown in the tab."""
        from . import adapter_client as client

        device, mgmt = self.target.device, self.target.management
        if mgmt is None or not mgmt.link_ready:
            messages.warning(request, _LINK_NOT_READY_MESSAGE)
            return redirect(_device_nso_tab_url(device.pk))
        try:
            generation_id = int(request.POST.get("generation_id", ""))
        except (TypeError, ValueError):
            messages.error(request, "Generation ID must be an integer.")
            return redirect(_device_nso_tab_url(device.pk))

        try:
            result = getattr(client, self.client_method)(mgmt.adapter_device_id, generation_id)
        except AdapterError as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            running_job_id = detail.get("job_id")
            head_generation_id = detail.get("head_generation_id")
            if exc.status_code == 409 and type(running_job_id) is int and running_job_id > 0:
                messages.warning(request, f"An action is already running. Job ID: {running_job_id}.")
            elif exc.status_code == 409 and type(head_generation_id) is int:
                messages.warning(
                    request,
                    f"Generation {generation_id} moved. The current blocked head is generation {head_generation_id}.",
                )
            else:
                messages.error(request, public_error_message(exc))
        else:
            job_id = result.get("job_id") if isinstance(result, dict) else None
            suffix = f" Job ID: {job_id}." if job_id is not None else ""
            messages.success(request, f"Generation {generation_id} {self.action} queued.{suffix}")
        return redirect(_device_nso_tab_url(device.pk))


_GENERATION_POLICY = EndpointPolicy(Management("change", by="device", optional=True), "adapter_action")


class NSOGenerationRetryView(_NSOGenerationActionView):
    """Retry the exact blocked generation shown to the operator."""

    policy = _GENERATION_POLICY

    action = "retry"
    client_method = "retry_generation"


class NSOGenerationAbandonView(_NSOGenerationActionView):
    """Abandon the exact blocked generation shown to the operator."""

    policy = _GENERATION_POLICY

    action = "abandonment"
    client_method = "abandon_generation"


_REVISION_DIGEST = re.compile(r"[0-9a-f]{64}")


class NSOSettlementIssueAcknowledgeView(AuthorizedView):
    """Acknowledge the settlement issue revision shown on the tab as outcome unknown."""

    policy = {"post": EndpointPolicy(SettlementIssueAcknowledgement(), "adapter_action")}

    def post(self, request, pk):
        """Record the acknowledgement, then request the normal settlement pass after commit."""
        from functools import partial

        from django.db import transaction

        from .settlement import request_settlement_pass
        from .settlement_acknowledgement import AcknowledgementRefused, acknowledge
        from .settlement_display import REFUSAL_TEXT, acknowledged_text

        issue, device = self.target.primary, self.target.device
        digest = request.POST.get("revision_digest", "")
        if not _REVISION_DIGEST.fullmatch(digest):
            raise BadRequest("Invalid settlement issue revision")
        try:
            receipt = acknowledge(issue, digest, request.user, request.POST.get("reason", ""))
        except AcknowledgementRefused as exc:
            messages.error(request, REFUSAL_TEXT[exc.code])
            return redirect(_device_nso_tab_url(device.pk))
        if receipt.replayed:
            messages.info(request, acknowledged_text(receipt.issue, replayed=True))
        else:
            transaction.on_commit(partial(request_settlement_pass, device.pk))
            messages.success(request, acknowledged_text(receipt.issue, replayed=False))
        return redirect(_device_nso_tab_url(device.pk))


def _job_with_outcome_counts(job):
    """Add the per-scope outcome counts that the tab's Apply failure message reads."""
    result = job.get("result")
    counts = (
        [
            {"scope": key.removesuffix("_count_by_outcome"), **value}
            for key, value in sorted(result.items())
            if key.endswith("_count_by_outcome")
        ]
        if isinstance(result, dict)
        else []
    )
    return {**job, "outcome_counts": counts}


def _removal_job_scope(job):
    """Best-effort scope attribution for a removal job.

    The queue context carries the scope for every job state; older adapter jobs
    predate context serialization, so fall back to the terminal result (succeeded)
    or the error detail (blocked/failed).
    """
    # context/result are objects by contract, but ``error.detail`` is free-form JSON.
    for part in (job.get("context"), job.get("result"), (job.get("error") or {}).get("detail")):
        if isinstance(part, dict) and part.get("scope"):
            return part["scope"]
    return None


def _blocked_removals(jobs):
    """Collect scopes whose LATEST removal job was blocked on collateral.

    Newest-first scan: the most recent removal job per scope decides — a later
    removal for the same scope (queued force re-run, or a clean success after the
    orphans were re-accepted) masks a stale block, while other scopes' jobs and
    non-removal jobs never do. A blocked removal means the intent retraction is NOT
    enforced on the device, so the entry carries everything the operator needs to
    resolve it: the scope, orphan keys and blocked job identity.
    """
    blocked = []
    seen_scopes = set()
    for job in jobs:
        if job.get("type") != "removal":
            continue
        scope = _removal_job_scope(job)
        if not scope or scope in seen_scopes:
            continue
        seen_scopes.add(scope)
        error = job.get("error") or {}
        if job.get("status") == "failed" and error.get("code") == "removal_blocked_collateral":
            detail = error.get("detail")
            detail = detail if isinstance(detail, dict) else {}
            orphans = detail.get("orphans")
            # The block itself is the operator-critical fact, so a junk orphans map
            # empties the list rather than hiding the banner that reports the block.
            orphans = orphans if isinstance(orphans, dict) else {}
            if not orphans:
                # pre-generalization job shape (isis-only guard era)
                orphans = {
                    label: value
                    for label, value in (
                        ("interface-config", detail.get("orphan_interfaces")),
                        ("process-config", detail.get("orphan_processes")),
                    )
                    if value
                }
            blocked.append(
                {
                    "scope": scope,
                    "job_id": job.get("id"),
                    "orphans": orphans,
                    "blocked_at": job.get("updated_at"),
                }
            )
    return blocked


def _residue_removals(jobs):
    """Collect scopes whose LATEST removal job SUCCEEDED but left device residue (#104-A).

    FASTMAP's reverse diff keeps service entries that picked up foreign leaves (the
    sw03 Vlan987 husk), so a removal can report success while its keys survive on the
    device; the adapter records survivors in ``job.result.residue``. Same newest-first
    per-scope masking as :func:`_blocked_removals`: a later removal for the scope
    (e.g. a clean re-run) displaces a stale residue report. The entry carries the
    surviving keys so the operator can attribute the re-imported unowned rows to the
    retraction instead of mistaking them for new device config.
    """
    found = []
    seen_scopes = set()
    for job in jobs:
        if job.get("type") != "removal":
            continue
        scope = _removal_job_scope(job)
        if not scope or scope in seen_scopes:
            continue
        seen_scopes.add(scope)
        result = job.get("result") or {}
        if job.get("status") == "succeeded" and result.get("residue"):
            found.append(
                {
                    "scope": scope,
                    "job_id": job.get("id"),
                    "residue": result["residue"],
                    "detected_at": job.get("updated_at"),
                }
            )
    return found


# ── #104 phase-2: per-row residue badges in the category grids ────────────────


def _norm_ip_triple(t):
    """Canonicalize an (interface, address, vrf) key for residue matching.

    The adapter reports the trigger's NetBox text form while the re-imported row
    carries the device form of the same address — IPv6 case and zero-compression
    can differ. Unparseable addresses fall back to the raw string.
    """
    import ipaddress

    iface, address, vrf = (tuple(t) + ("", "", ""))[:3]
    with contextlib.suppress(ValueError):
        address = str(ipaddress.ip_interface(address))
    return (iface, address, vrf)


def _residue_matchers():
    """Category key → (adapter removal scope, row matchers[, key normalizer]) for residue badging.

    Each matcher is (ctx path — ``var`` or ``var.subkey`` —, the residue YANG-list
    label — a per-row callable for route_policy's family bucketing —, row → key
    tuple). Key tuples mirror the adapter's removed-key grain verbatim; both sides
    are str-normalized before comparing, then passed through the spec's optional
    normalizer (interface_ips: IPv6 text forms). snmp communities match on the
    opaque SHA-256 label the export publishes (never the community string), so no
    secret is involved anywhere in the residue path.
    """
    from .delivery import delivery_keys

    def _iface(r):
        return (r.interface.name,)

    rp_family_lists = {  # mirrors the adapter's _ROUTE_POLICY_FAMILY_LISTS
        "prefix_list": "prefix-list",
        "community_list": "community-list",
        "as_path": "as-path",
        "route_map": "route-map",
    }

    return {
        "svi": ("svi", [("svi_states", "interface", _iface)]),
        "subinterface": ("subinterface", [("subinterface_states", "interface", _iface)]),
        "interface_mtu": ("interface_mtu", [("interface_mtu_states", "interface", _iface)]),
        "bfd": ("bfd", [("bfd_states", "interface", _iface)]),
        "static": (
            "static_route",
            [("static_routes", "route", lambda r: (r.nso_vrf or "", r.nso_prefix or "", r.nso_next_hop or ""))],
        ),
        "vlan": ("vlan", [("vlan_states", "vlan", lambda r: (r.vlan.vid,))]),
        "logging": ("logging", [("logging_data.hosts", "host", lambda r: (r.address,))]),
        "l2_services": ("l2_sap", [("l2_sap_states", "sap", lambda r: (r.service_name or "", r.sap_id or ""))]),
        "bgp": (
            "bgp",
            [
                ("bgp_routers", "router", lambda r: (r.asn_str,)),
                ("bgp_peers", "peer", lambda r: (r.peer_address_str or "",)),
            ],
        ),
        "isis": (
            "isis",
            [
                ("isis_interfaces", "interface-config", lambda r: (r.interface.name, r.af)),
                ("isis_processes", "process-config", lambda r: (r.process_tag or "",)),
            ],
        ),
        "ospf": (
            "ospf",
            [
                ("ospf_data.interfaces", "interface-config", _iface),
                ("ospf_data.instances", "process-config", lambda r: (r.process_id,)),
            ],
        ),
        "route_policy": (
            "route_policy",
            [("route_policy_states", lambda r: rp_family_lists.get(r.family or ""), lambda r: (r.object_name or "",))],
        ),
        "snmp": (
            "snmp",
            [
                ("snmp_data.communities", "community", lambda r: (r.community_hash or "",)),
                ("snmp_data.v3_users", "v3-user", lambda r: (r.username or "",)),
                ("snmp_data.hosts", "host", lambda r: (r.address or "",)),
            ],
        ),
        # #104 phase-3: interface receipt residue is value-grain. The adapter reports
        # the removed (interface, address, vrf) triples that survived the retraction.
        # The key is the ADAPTER's removal scope (VALID_REMOVAL_SCOPES), not the plugin's
        # outbound delivery key "ip"; card #1591 owns unifying the two vocabularies.
        "interface_ips": (
            delivery_keys()["interface"].section,
            [("interface_ips", "address", lambda r: (r.interface.name, r.address, r.vrf or ""))],
            _norm_ip_triple,
        ),
    }


def _annotate_residue_rows(ctx: dict, key: str, mgmt) -> None:
    """Mark grid rows that are a retraction's on-device residue (#104 phase-2).

    Reads the device's adapter jobs and reuses :func:`_residue_removals`' newest-
    first per-scope masking, then flags each row of *key*'s grids whose key is in
    the scope's latest residue report (``row.residue_survivor`` +
    ``row.residue_job_id``) — so a re-imported husk is attributable in place
    instead of reading as new device config. Best-effort decoration: adapter
    trouble or a half-linked row means no badge, never a broken grid (the tab
    banner remains the primary surface).
    """
    spec = _residue_matchers().get(key)
    if spec is None or mgmt is None or mgmt.adapter_device_id is None:
        return
    scope, matchers = spec[0], spec[1]
    norm = spec[2] if len(spec) > 2 else (lambda t: t)
    from . import adapter_client as client

    try:
        jobs = client.list_jobs(mgmt.adapter_device_id)
    except Exception:  # noqa: BLE001 — best-effort decoration only
        return
    entry = next((e for e in _residue_removals(jobs) if e.get("scope") == scope), None)
    if not entry:
        return
    # ``result`` is an object by contract; the residue map inside it is free-form JSON,
    # and this badge is decoration: a junk report costs the badge, never the grid.
    residue = entry.get("residue")
    keys_by_label = {
        label: {norm(tuple(str(p) for p in (k if isinstance(k, (list, tuple)) else (k,)))) for k in klist}
        for label, klist in (residue if isinstance(residue, dict) else {}).items()
        if isinstance(klist, (list, tuple))
    }
    for ctx_path, label, keyfn in matchers:
        rows = ctx
        for part in ctx_path.split("."):
            rows = rows.get(part) if isinstance(rows, dict) else None
        for row in rows or []:
            try:
                row_label = label(row) if callable(label) else label
                targets = keys_by_label.get(row_label)
                if targets and norm(tuple(str(p) for p in keyfn(row))) in targets:
                    row.residue_survivor = True
                    row.residue_job_id = entry.get("job_id")
            except Exception:  # noqa: BLE001 — one unmatched row must not kill the grid
                continue


class NSODeviceJobsView(AuthorizedView):
    """JSON summary of a device's adapter jobs for the tab's status strip.

    Returns the currently-active job (queued/running) if any, the most recent
    finished job (succeeded/failed) so an operator returning to the tab can see at a
    glance whether work is in flight and how the last run went, and any removals
    blocked by the adapter's collateral guard — those persist until resolved rather
    than being displaced by later jobs. Polled client-side while a job is active.
    """

    _ACTIVE = ("queued", "running")
    _TERMINAL = ("succeeded", "failed")
    policy = EndpointPolicy(DeviceRead(), "read")

    def get(self, request, pk):
        """Return the device's adapter jobs and the requested Apply generation chain."""
        mgmt = self.target.management
        if mgmt is None or mgmt.adapter_device_id is None:
            return JsonResponse(
                {
                    "onboarded": False,
                    "running": None,
                    "last": None,
                    "jobs": [],
                    "generations": [],
                    "apply_state": None,
                    "apply_state_error": None,
                    "blocked_removals": [],
                    "residue_removals": [],
                }
            )

        from . import adapter_client as client

        try:
            generation_ids = {int(value) for value in request.GET.getlist("generation_id")}
        except ValueError:
            return JsonResponse({"error": "generation_id must be an integer"}, status=400)
        raw_since_seq = request.GET.get("since_seq")
        try:
            since_seq = None if raw_since_seq is None else int(raw_since_seq)
        except ValueError:
            return JsonResponse({"error": "since_seq must be an integer"}, status=400)
        if since_seq is not None and since_seq < 0:
            return JsonResponse({"error": "since_seq must be non-negative"}, status=400)
        raw_job_id = request.GET.get("job_id")
        polled_job_ids = set()
        if raw_job_id is not None:
            polled_job_id = parse_object_id(raw_job_id)
            if not polled_job_id:
                return JsonResponse({"error": "job_id must be a positive integer"}, status=400)
            polled_job_ids.add(polled_job_id)
        try:
            jobs = client.list_jobs(mgmt.adapter_device_id)
            generations = (
                client.list_device_generations(mgmt.adapter_device_id, since_seq=since_seq) if generation_ids else []
            )
            # Rows after a truncation are unread and can be requested ones, so the filter must not drop the marker.
            for row in generations:
                if isinstance(row, client.ListingTruncation):
                    client.raise_item_error(row)
            generations = [row for row in generations if row.get("generation_id") in generation_ids]
            client.raise_evidence_errors(generations)
            generation_job_ids = {row.get("job_id") for row in generations if row.get("job_id") is not None}
            unlisted = _unlisted_device_jobs(mgmt.adapter_device_id, jobs, polled_job_ids | generation_job_ids)
        except AdapterError as exc:
            return JsonResponse({"error": public_error_message(exc)}, status=502)
        apply_state_error = None
        try:
            apply_state = client.get_device_apply_state(mgmt.adapter_device_id)
        except AdapterError as exc:
            logger.warning("Apply-state poll failed for device %s", pk, exc_info=True)
            apply_state = None
            apply_state_error = public_error_message(exc)
        from .refusal_display import job_projection

        jobs = [job_projection(job) for job in jobs]
        serialized_jobs = [*jobs, *(job_projection(job) for job in unlisted)]
        if generation_ids:
            serialized_jobs = [job for job in serialized_jobs if job.get("id") in generation_job_ids]

        # list_jobs is most-recent-first, so the first match in each bucket is newest.
        running = next((j for j in jobs if j.get("status") in self._ACTIVE), None)
        last = next((j for j in jobs if j.get("status") in self._TERMINAL), None)
        return JsonResponse(
            {
                "onboarded": True,
                "running": running,
                "last": last,
                "jobs": [_job_with_outcome_counts(job) for job in serialized_jobs],
                "generations": generations,
                "apply_state": apply_state,
                "apply_state_error": apply_state_error,
                "blocked_removals": _blocked_removals(jobs),
                "residue_removals": _residue_removals(jobs),
            }
        )


def _unlisted_device_jobs(adapter_device_id, listed, wanted):
    """Fetch each wanted job that the listing page does not hold, and keep only this device's jobs."""
    from . import adapter_client as client

    listed_ids = {job["id"] for job in listed}
    found = []
    for job_id in sorted(wanted - listed_ids):
        try:
            job = client.get_job(job_id)
        except AdapterError as exc:
            if exc.code == "not_found":
                continue
            raise
        if job.get("device_id") == adapter_device_id:
            found.append(job)
    return found


def _refresh_state_snapshot(mgmt):
    """Fetch and save one snapshot for the current adapter mapping."""
    from . import adapter_client as client
    from .intent_state import footprint_for_instance, mirror_transaction
    from .management_lifecycle import save_management
    from .read_gate import _is_authoritative

    binding = (mgmt.adapter_device_id, mgmt.adapter_source_epoch)
    compliance = client.get_state(mgmt.adapter_device_id)
    doc = client.get_interfaces_doc(mgmt.adapter_device_id)
    with mirror_transaction(footprint_for_instance(mgmt)):
        current = get_object_or_404(NSODeviceManagement, pk=mgmt.pk)
        _require_served_binding(current, binding)
        read_state = doc.get("read_state")
        authoritative = "read_state" not in doc or (isinstance(read_state, dict) and _is_authoritative(read_state))
        interfaces = (
            doc.get("interfaces", []) if authoritative else (current.state_snapshot or {}).get("interfaces", [])
        )
        current.state_snapshot = {
            "compliance": compliance,
            "interfaces": interfaces,
            "refreshed_at": timezone.now().isoformat(),
        }
        save_management(current, update_fields={"state_snapshot"})
    return authoritative


class NSORefreshStateView(AuthorizedView):
    """Fetch live compliance + interface data from the adapter and cache it."""

    policy = EndpointPolicy(Management("change"), "adapter_action")

    def post(self, request, pk):
        """Retry one stale refresh before asking the operator to try again."""
        from .intent_state import RendererTargetsChanged
        from .renderer_writer import IntentPlanStaleError

        for attempt in range(2):
            mgmt = self.target.reload()
            if not mgmt.link_ready:
                messages.warning(request, _LINK_NOT_READY_MESSAGE)
                break
            try:
                authoritative = _refresh_state_snapshot(mgmt)
            except (IntentPlanStaleError, RendererTargetsChanged):
                if attempt:
                    messages.warning(request, "Device state changed during refresh. Try again.")
                continue
            except AdapterError as exc:
                messages.error(request, f"Could not reach adapter: {public_error_message(exc)}")
                break
            if not authoritative:
                messages.warning(request, "Interface read unavailable. Kept last-known interface data.")
            messages.success(request, "Compliance data refreshed.")
            break

        return redirect(_device_nso_tab_url(mgmt.device.pk))


class NSODeviceReconcileView(AuthorizedView):
    """POST: queue a background refresh of the plugin's NSO*State display cache.

    Lighter than 'Sync Now' — it does NOT run an NSO/device sync; it just re-pulls
    the adapter's current state into the plugin cache so the tab counts update. The
    same reconcile the adapter's sync-complete callback runs automatically.
    """

    policy = EndpointPolicy(Management("change"), "adapter_action")

    def post(self, request, pk):
        """Enqueue the reconcile and redirect back to the device NSO tab."""
        from .reconcile import enqueue_device_reconcile

        mgmt = self.target.management
        if mgmt.adapter_device_id is None:
            messages.warning(request, "Device is not yet onboarded to the adapter.")
        else:
            enqueue_device_reconcile(mgmt.device_id)
            messages.success(request, "Refresh overlays queued — category counts will update shortly.")
        return redirect(_device_nso_tab_url(mgmt.device_id))


# ── NSO Interface State CRUD ─────────────────────────────────────────────────


class NSOInterfaceStateListView(AuthorizedGenericView, generic.ObjectListView):
    """Show interface owners whose projected state needs attention across devices."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/links_object_list.html"
    queryset = NSOInterfaceState.objects.select_related("interface", "interface__device")
    table = NSOInterfaceStateTable
    filterset = NSOInterfaceStateFilterSet
    # Sync-managed: no add/import/edit — just export + bulk-delete (cleanup).
    actions = (BulkExport, BulkDelete)

    def get_queryset(self, request):
        """Select attention rows with the same projection as the table."""
        from .refusal_display import project_rows, row_projection, settled_interface_owners

        queryset = super().get_queryset(request)
        candidates = queryset.exclude(pk__in=settled_interface_owners(queryset).values("pk"))
        pks = [row.pk for row in project_rows(candidates) if row_projection(row)["state"] != "in_sync"]
        return queryset.filter(pk__in=pks)


class NSOInterfaceStateBulkDeleteView(AuthorizedGenericView, generic.BulkDeleteView):
    """Bulk-delete view for NSOInterfaceState rows (cleanup)."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/links_bulk_delete.html"
    queryset = NSOInterfaceState.objects.all()
    table = NSOInterfaceStateTable
    filterset = NSOInterfaceStateFilterSet

    def post(self, request, **kwargs):
        """Delete the confirmed frozen row set through one renderer plan."""
        if "_confirm" not in request.POST:
            return super().post(request, **kwargs)

        from django.db.models import ProtectedError, RestrictedError
        from django.utils.safestring import mark_safe
        from django.utils.translation import gettext as _
        from utilities.error_handlers import handle_protectederror
        from utilities.exceptions import AbortRequest
        from utilities.forms import BulkDeleteForm
        from utilities.jobs import is_background_request, process_request_as_job

        model = self.queryset.model
        form = BulkDeleteForm(model, request.POST)
        if not form.is_valid():
            table = self.table(self.queryset.none(), orderable=False)
            return render(
                request,
                self.template_name,
                {
                    "model": model,
                    "form": form,
                    "table": table,
                    "return_url": self.get_return_url(request),
                    **self.get_extra_context(request),
                },
            )
        if request.POST.get("_all"):
            # self.queryset is the delete-restricted queryset NetBox's permission check built.
            queryset = self.queryset
            if self.filterset is not None:
                queryset = self.filterset(request.GET, queryset, request=request).qs
        else:
            queryset = self.queryset.filter(pk__in=form.cleaned_data["pk"])
        if form.cleaned_data["background_job"]:
            job_name = _("Bulk delete {count} {object_type}").format(
                count=len(form.cleaned_data["pk"]),
                object_type=model._meta.verbose_name_plural,
            )
            if process_request_as_job(self.__class__, request, name=job_name):
                return redirect(self.get_return_url(request))

        rows = list(queryset.order_by("pk"))
        for obj in rows:
            if hasattr(obj, "snapshot"):
                obj.snapshot()
            obj._changelog_message = form.cleaned_data.get("changelog_message")
        try:
            from .renderer_writer import (
                RendererMutationPlan,
                planned_delete,
                renderer_mirror_writes,
                renderer_writes,
            )

            plan = RendererMutationPlan.build(deletes=(planned_delete(obj) for obj in rows))
            mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
            with mutation as writer:
                for obj in rows:
                    writer.delete(obj)
                    if is_background_request(request):
                        request.job.logger.info(f"Deleted {obj}")
        except (ProtectedError, RestrictedError) as exc:
            handle_protectederror(queryset, request, exc)
        except AbortRequest as exc:
            messages.error(request, mark_safe(exc.message))
        else:
            msg = _("Deleted {count} {object_type}").format(
                count=len(rows),
                object_type=model._meta.verbose_name_plural,
            )
            if is_background_request(request):
                request.job.logger.info(msg)
                return None
            messages.success(request, msg)
        return redirect(self.get_return_url(request))


class NSOInterfaceStateView(AuthorizedGenericView, generic.ObjectView):
    """Detail view for an NSOInterfaceState record."""

    policy = generic_policy()

    queryset = NSOInterfaceState.objects.select_related("interface")


class NSOInterfaceStateDeleteView(AuthorizedGenericView, generic.ObjectDeleteView):
    """Delete view for an NSOInterfaceState record."""

    policy = generic_policy()

    template_name = "netbox_nso_plugin/links_object_delete.html"
    queryset = NSOInterfaceState.objects.all()

    def post(self, request, *args, **kwargs):
        """Delete one state through its exact renderer plan."""
        from django.db.models import ProtectedError, RestrictedError
        from django.utils.safestring import mark_safe
        from utilities.error_handlers import handle_protectederror
        from utilities.exceptions import AbortRequest
        from utilities.forms import DeleteForm

        from .renderer_writer import RendererMutationPlan, planned_delete, renderer_mirror_writes, renderer_writes

        obj = self.get_object(**kwargs)
        form = DeleteForm(request.POST, instance=obj)
        if not form.is_valid():
            return render(
                request,
                self.template_name,
                {
                    "object": obj,
                    "form": form,
                    "return_url": self.get_return_url(request, obj),
                    **self.get_extra_context(request, obj),
                },
            )

        if hasattr(obj, "snapshot"):
            obj.snapshot()
        obj._changelog_message = form.cleaned_data.pop("changelog_message", "")
        label = str(obj)
        try:
            plan = RendererMutationPlan.build(deletes=(planned_delete(obj),))
            mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
            with mutation as writer:
                writer.delete(obj)
        except (ProtectedError, RestrictedError) as exc:
            handle_protectederror([obj], request, exc)
            return redirect(obj.get_absolute_url())
        except AbortRequest as exc:
            messages.error(request, mark_safe(exc.message))
            return redirect(obj.get_absolute_url())

        messages.success(request, f"Deleted {self.queryset.model._meta.verbose_name} {label}")
        return_url = form.cleaned_data.get("return_url")
        from django.utils.http import url_has_allowed_host_and_scheme

        if return_url and url_has_allowed_host_and_scheme(
            return_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return redirect(return_url)
        return redirect(self.get_return_url(request, obj))


# ── Accept workflow ───────────────────────────────────────────────────────────


# Statuses where the NetBox value already matches the device — accepting them
# leaves nothing to apply.
_MATCHING_SOURCE_STATUSES = ("imported", "in_sync")


def _status_after_accept(source_status: str) -> str:
    """Status a row should take when the operator accepts it.

    Accepting a value that already matches the device (imported / in_sync) means
    NetBox simply owns what's already there — nothing to push, so it stays
    ``in_sync``. Accepting a *differing* value (changed / drifted / conflict) creates
    real intent that the device doesn't have yet → ``accepted`` ("pending apply").
    """
    return "in_sync" if source_status in _MATCHING_SOURCE_STATUSES else "accepted"


class NSOAcceptAttributeView(AuthorizedView):
    """Accept a single interface attribute as NetBox intent."""

    policy = EndpointPolicy(OverlayRow(NSOInterfaceState, "change"), "native_mutation")

    def post(self, request, pk):
        """Accept the interface state.

        Accepting a value that matches the device → in_sync (nothing to apply);
        a differing value → accepted, and the post_save signal pushes intent.
        """
        from .renderer_writer import RendererMutationPlan, planned_save, renderer_mirror_writes, renderer_writes

        state = self.target.primary
        candidate = copy.copy(state)
        candidate.status = _status_after_accept(state.status)
        candidate.accepted_at = timezone.now()
        fields = ("status", "accepted_at")
        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("accept"),
            saves=(planned_save(candidate, update_fields=fields),),
            planned_at=candidate.accepted_at,
        )
        mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
        with mutation as writer:
            writer.save(candidate, update_fields=fields)

        msg = f"Accepted {candidate.attribute} on {candidate.interface}."
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse({"status": "ok", "message": msg})
        messages.success(request, msg)
        return redirect(_device_nso_tab_url(candidate.interface.device_id))


class NSOAcceptDeviceView(AuthorizedView):
    """Accept the DEVICE's value into NetBox for a drifted interface attribute.

    The opposite of 'Keep NetBox': when the device changed out-of-band, this pulls the
    device (NSO) value onto the dcim.Interface so NetBox matches reality again → the
    attribute becomes in_sync. The write is suppressed so it is NOT pushed back as
    intent (the device already has the value — nothing to apply).
    """

    policy = EndpointPolicy(OverlayRow(NSOInterfaceState, "change"), "native_mutation")

    def post(self, request, pk):
        """Copy the device value onto the interface and mark the state in_sync."""
        from .renderer_writer import RendererMutationPlan, planned_save, renderer_mirror_writes, renderer_writes
        from .signals import suppress_intent_push

        state = self.target.primary
        iface = state.interface
        dev_val = state.nso_value
        iface_candidate = copy.copy(iface)
        state_candidate = copy.copy(state)
        saves = []
        if state.attribute == "description":
            iface_candidate.description = dev_val or ""
            saves.append(planned_save(iface_candidate, update_fields=("description",)))
        elif state.attribute == "enabled":
            iface_candidate.enabled = str(dev_val).lower() == "true"
            saves.append(planned_save(iface_candidate, update_fields=("enabled",)))
        state_candidate.status = "in_sync"
        state_candidate.accepted_at = timezone.now()
        state_fields = ("status", "accepted_at")
        saves.append(planned_save(state_candidate, update_fields=state_fields))
        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("accept"), saves=saves, planned_at=state_candidate.accepted_at
        )
        mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
        with mutation as writer, suppress_intent_push():
            if state.attribute in {"description", "enabled"}:
                writer.save(iface_candidate, update_fields=(state.attribute,))
            writer.save(state_candidate, update_fields=state_fields)

        msg = f"Adopted device value for {state.attribute} on {iface}."
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse({"status": "ok", "message": msg})
        messages.success(request, msg)
        return redirect(_device_nso_tab_url(iface.device_id))


class NSOInterfaceEditFieldView(AuthorizedView):
    """Inline-edit a managed interface attribute (description / enabled) from the NSO tab.

    One exact writer changes the native value and acquires the matching overlay.
    AJAX returns JSON so the tab can refresh rows without collapsing the category.
    """

    _EDITABLE = ("description", "enabled")
    _TRUE = ("true", "1", "on", "yes")
    policy = EndpointPolicy(OverlayRow(NSOInterfaceState, "change"), "native_mutation")

    def post(self, request, pk):
        """Apply and acquire the new value through one frozen mutation plan."""
        state = self.target.primary
        attribute = state.attribute
        if attribute not in self._EDITABLE:
            return JsonResponse({"status": "error", "message": f"{attribute} is not editable here."}, status=400)

        from .derived_intent import get_sentinel_templates, is_managed_description
        from .renderer_writer import RendererMutationPlan, planned_save, renderer_mirror_writes, renderer_writes
        from .summary import matches_device_value

        iface = state.interface
        raw = request.POST.get("value", "")
        iface_candidate = copy.copy(iface)
        if attribute == "description":
            iface_candidate.description = raw.strip()
            if is_managed_description(iface_candidate.description, get_sentinel_templates()):
                return JsonResponse(
                    {
                        "status": "error",
                        "errors": {
                            "description": [
                                "Derived sentinel descriptions cannot be edited here. Enter a literal description."
                            ]
                        },
                    },
                    status=400,
                )
        else:  # enabled
            iface_candidate.enabled = raw.strip().lower() in self._TRUE
        state_candidate = copy.copy(state)
        new_value = getattr(iface_candidate, attribute)
        state_candidate.status = (
            "in_sync" if matches_device_value(attribute, new_value, state_candidate.nso_value) else "accepted"
        )
        if state_candidate.accepted_at is None:
            state_candidate.accepted_at = timezone.now()
        state_fields = ("status", "accepted_at")
        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("operator_edit"),
            saves=(
                planned_save(iface_candidate, update_fields=(attribute,)),
                planned_save(state_candidate, update_fields=state_fields),
            ),
            planned_at=state_candidate.accepted_at,
        )
        mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
        with mutation as writer:
            writer.save(iface_candidate, update_fields=(attribute,))
            writer.save(state_candidate, update_fields=state_fields)

        return JsonResponse({"status": "ok", "message": f"Updated {attribute} on {iface_candidate.name}."})


def _unique_collision_response(obj, editable):
    """400 JSON when *obj* would violate a unique constraint, else None.

    ``field.clean()`` is FIELD-level only: it never checks unique / unique_together. So an
    inline edit to a value that collides with a sibling row — ``logging_host`` exposes
    ``address``, half of NSOLoggingHostState's (management, address) unique_together — sailed
    through validation, reached ``obj.save()``, and raised an unhandled IntegrityError: HTTP
    500, and a popover that just spins. Report the collision like any other field error.
    """
    from django.core.exceptions import ValidationError

    try:
        obj.validate_unique()
    except ValidationError as exc:
        collisions = {f: [str(m) for m in msgs] for f, msgs in exc.message_dict.items() if f in editable}
        elsewhere = [str(m) for f, msgs in exc.message_dict.items() if f not in editable for m in msgs]
        payload: dict = {"status": "error"}
        if collisions:
            payload["errors"] = collisions
        if elsewhere:
            payload["message"] = " ".join(elsewhere)
        return JsonResponse(payload, status=400)
    return None


def _bfd_field_errors(obj):
    """Return netbox-routing's BFD timer bounds as popover field errors."""
    errors = {}
    for name in ("min_tx", "min_rx"):
        value = getattr(obj, name)
        if value is not None and not 60 <= value <= 60000:
            errors[name] = ["Must be between 60 and 60000 ms."]
    if obj.multiplier is not None and not 0 <= obj.multiplier <= 255:
        errors["multiplier"] = ["Must be between 0 and 255."]
    return errors


def _logging_host_errors(obj):
    """Validate values against the logging-reconciler service contract."""
    errors = {}
    if obj.port is not None and not 1 <= obj.port <= 65_535:
        errors["port"] = ["Enter a port between 1 and 65535."]
    if obj.transport not in ("", "udp", "tcp"):
        errors["transport"] = ["Transport must be UDP, TCP, or device default."]
    return errors


def _snmp_community_errors(obj):
    """Validate community policy against the adapter's strict access enum."""
    if obj.access not in ("RO", "RW", "ro", "rw"):
        return {"access": ["Access must be RO or RW."]}
    return {}


def _snmp_host_errors(obj):
    """Validate trap/inform settings before the row becomes owned intent."""
    errors = {}
    if obj.version not in ("1", "v1", "2", "2c", "v2c", "3", "v3"):
        errors["version"] = ["Version must be v1, v2c, or v3."]
    if obj.notify_type not in ("trap", "traps", "inform", "informs"):
        errors["notify_type"] = ["Notification must be trap or inform."]
    if obj.port is not None and not 1 <= obj.port <= 65_535:
        errors["port"] = ["Enter a port between 1 and 65535."]
    if obj.version in ("3", "v3") and not obj.username:
        errors["username"] = ["A v3 security user is required for an SNMPv3 host."]
    return errors


def _ospf_instance_errors(obj):
    """Validate an inline router-ID edit against the linked native instance."""
    from django.core.exceptions import ValidationError

    native = obj.ospf_instance
    if native is None:
        return {"router_id": ["Only a linked NetBox OSPF instance can be edited inline."]}
    errors = {}
    try:
        native._meta.get_field("router_id").clean(obj.router_id, native)
    except ValidationError as exc:
        errors["router_id"] = [str(message) for message in exc.messages]
    if (
        obj.vrf
        and (native.vrf is None or native.vrf.name != obj.vrf)
        and operator_lookup(native._meta.get_field("vrf").remote_field.model, name=obj.vrf) is None
    ):
        errors.setdefault("router_id", []).append(f"The overlay VRF {obj.vrf!r} does not exist in NetBox.")
    return errors


def _ospf_interface_errors(obj):
    """Validate editable OSPF knobs using netbox-routing's real model rules."""
    from django.core.exceptions import ValidationError
    from netbox_routing.models import OSPFArea, OSPFInstance, OSPFInterface

    errors = {}
    native = OSPFInterface.objects.filter(interface=obj.interface).first()
    if native is None:
        return {"area_id": ["Only a linked NetBox OSPF interface can be edited inline."]}
    if (
        native.instance.process_id != obj.process_id
        and operator_lookup(OSPFInstance, device=obj.interface.device, process_id=obj.process_id) is None
    ):
        errors["area_id"] = [f"OSPF process {obj.process_id!r} does not exist on this device in NetBox."]
    if not obj.area_id:
        errors.setdefault("area_id", []).append("Area is required.")
    else:
        try:
            OSPFArea(area_id=obj.area_id, area_type="standard").full_clean()
        except ValidationError as exc:
            messages = exc.message_dict.get("area_id", exc.messages)
            errors.setdefault("area_id", []).extend(str(message) for message in messages)

    native = OSPFInterface.objects.filter(interface=obj.interface).first()
    if native is not None:
        for overlay_field, native_field in (("network_type", "network_type"), ("cost", "cost")):
            try:
                native._meta.get_field(native_field).clean(getattr(obj, overlay_field), native)
            except ValidationError as exc:
                errors[overlay_field] = [str(message) for message in exc.messages]
    return errors


def _isis_instance_errors(obj):
    """Validate safe process knobs without exposing authentication keys inline."""
    from django.core.exceptions import ValidationError
    from netbox_routing.helpers.isis import NET_RE

    native = obj.isis_instance
    if native is None:
        return {"net": ["Only a linked NetBox IS-IS instance can be edited inline."]}
    errors = {}
    if obj.net and not NET_RE.match(obj.net):
        errors["net"] = ["Enter a valid NET, e.g. 49.0001.0000.0000.0001.00."]
    for name in ("is_type", "metric_style", "overload_bit", "fast_reroute", "microloop_avoidance"):
        try:
            native._meta.get_field(name).clean(getattr(obj, name), native)
        except ValidationError as exc:
            errors[name] = [str(message) for message in exc.messages]
    return errors


def _isis_interface_errors(obj):
    """Validate safe interface knobs against the linked native IS-IS object."""
    from django.core.exceptions import ValidationError
    from netbox_routing.models import ISISInstance

    native = obj.isis_interface
    if native is None:
        return {"circuit_type": ["Only a linked NetBox IS-IS interface can be edited inline."]}
    if native.address_family != obj.af:
        return {"circuit_type": ["The linked NetBox IS-IS interface uses a different address family."]}
    errors = {}
    if (
        native.instance.process_tag != obj.process_tag
        and operator_lookup(ISISInstance, device=obj.interface.device, process_tag=obj.process_tag) is None
    ):
        errors["circuit_type"] = [f"IS-IS process {obj.process_tag!r} does not exist on this device in NetBox."]
    for name in (
        "circuit_type",
        "network_type",
        "metric",
        "passive",
        "bfd_enabled",
        "frr_enabled",
        "frr_protection",
    ):
        try:
            native._meta.get_field(name).clean(getattr(obj, name), native)
        except ValidationError as exc:
            errors[name] = [str(message) for message in exc.messages]
    if obj.frr_protection and obj.frr_enabled is not True:
        errors.setdefault("frr_protection", []).append("FRR protection requires FRR to be enabled.")
    return errors


def _bgp_peer_errors(obj):
    """Validate the editable native BGP peer fields without changing identity."""
    if obj.bgp_peer is None:
        return {"remote_as": ["Only a linked NetBox BGP peer can be edited inline."]}
    return {}


def _clean_bgp_remote_as(raw, current=None):
    """Resolve an ASN number to an existing or planned native ASN."""
    from django.core.exceptions import ValidationError
    from ipam.models import ASN

    from .bgp_reconciler import _parse_asn

    if not raw:
        return None
    try:
        number = _parse_asn(raw)
    except (TypeError, ValueError) as exc:
        raise ValidationError("Enter a valid ASN.") from exc
    number = ASN._meta.get_field("asn").clean(number, None)
    if current is not None and current.asn == number:
        return current
    return operator_lookup(ASN, asn=number, create_if_missing=True) or ASN(asn=number)


def _clean_overlay_field(key, field, raw, edit_obj):
    """Clean an inline value with the owning model's field validation."""
    if key in (
        "route_map_name",
        "bgp_peer",
        "redistribution",
        "lacp_bundle",
        "lacp_member",
        "vlan_name",
        "svi",
        "subinterface",
        "snmp_host",
    ):
        raw = raw.strip()
    if key == "bgp_peer" and field.name == "remote_as":
        return _clean_bgp_remote_as(raw, current=edit_obj.remote_as)
    value = raw if raw != "" else (None if field.null else "")
    return field.clean(value, edit_obj)


def _redistribution_errors(obj, user):
    """Validate policy knobs against the linked native redistribution scope."""
    from django.core.exceptions import ValidationError
    from netbox_routing.models import RouteMap

    native = obj.redistribution
    if native is None:
        return {"route_map": ["Only a linked NetBox redistribution can be edited inline."]}

    errors = {}
    route_map = None
    if obj.route_map:
        route_map = (
            native.route_map
            if native.route_map is not None and native.route_map.name == obj.route_map
            else RouteMap.objects.restrict(user, "view").filter(name=obj.route_map).first()
        )
        if route_map is None:
            errors["route_map"] = [f"Route map {obj.route_map!r} does not exist in NetBox."]

    native.route_map = route_map if route_map is not None or not obj.route_map else native.route_map
    native.metric = obj.metric
    native.metric_type = obj.metric_type
    try:
        native.full_clean()
    except ValidationError as exc:
        for field, field_messages in exc.message_dict.items():
            target = field if field in ("route_map", "metric", "metric_type") else "metric_type"
            errors.setdefault(target, []).extend(str(message) for message in field_messages)
    return errors


def _static_route_errors(obj):
    """Validate native static-route policy without exposing route identity inline."""
    from django.core.exceptions import ValidationError

    native = obj.static_route
    if native is None:
        return {"metric": ["Only a linked NetBox static route can be edited inline."]}
    if native.metric is None:
        return {"metric": ["Metric is required."]}

    errors = {}
    try:
        native.full_clean()
    except ValidationError as exc:
        for field, field_messages in exc.message_dict.items():
            target = field if field in ("metric", "permanent", "tag") else "metric"
            errors.setdefault(target, []).extend(str(message) for message in field_messages)
    return errors


def _lacp_errors(key, obj):
    """Validate LACP knobs against the uint16/string contract exposed by NSO."""
    from .lacp_topology import bundle_acquisition_blockers, bundle_of

    errors = {}
    if key == "lacp_bundle":
        for field in ("min_links", "system_priority", "admin_key"):
            value = getattr(obj, field)
            if value is not None and not 0 <= value <= 65_535:
                errors[field] = ["Enter a value between 0 and 65535."]
        if obj.timer not in ("", "fast", "slow"):
            errors["timer"] = ["Timer must be fast, slow, or default."]
        blockers = bundle_acquisition_blockers(obj)
        if blockers:
            errors.setdefault("timer", []).extend(blockers)
        return errors

    from .models import NSOLACPBundleState

    bundle = bundle_of(obj.interface)
    tracked = NSOLACPBundleState.objects.filter(management=obj.management, interface=bundle).first() if bundle else None
    if tracked is None:
        errors["mode"] = ["This member is not linked to a tracked LACP bundle."]
    elif blockers := bundle_acquisition_blockers(tracked):
        errors.setdefault("mode", []).extend(blockers)
    if obj.mode not in ("", "active", "passive", "on"):
        errors["mode"] = ["Mode must be active, passive, on, or default."]
    if obj.port_priority is not None and not 0 <= obj.port_priority <= 65_535:
        errors["port_priority"] = ["Enter a value between 0 and 65535."]
    return errors


def _vlan_name_errors(obj):
    """Validate a shared native VLAN rename, including its group/name constraint."""
    from django.core.exceptions import ValidationError

    errors = {}
    try:
        obj.vlan.full_clean()
    except ValidationError as exc:
        for field_messages in exc.message_dict.values():
            errors.setdefault("name", []).extend(str(message) for message in field_messages)
    return errors


def _subinterface_errors(obj):
    """Validate one subinterface with the shared identity contract."""
    from .subinterface_identity import subinterface_errors

    return subinterface_errors(obj)


def _svi_errors(obj):
    """Validate one SVI with the shared identity contract."""
    from .svi_identity import svi_errors

    return svi_errors(obj)


def _overlay_identity_plan(key, candidate):
    """Freeze identity inputs and validate their current values under the writer lock."""
    if key not in ("svi", "subinterface"):
        return (), None

    from dcim.models import Interface
    from ipam.models import VLAN

    dependencies = [candidate.interface]
    if key == "svi":
        if candidate.vlan_id is not None:
            dependencies.append(candidate.vlan)
            attachment = NSOVLANState.objects.filter(
                management_id=candidate.management_id, vlan_id=candidate.vlan_id
            ).first()
            if attachment is not None:
                dependencies.append(attachment)
    elif candidate.parent_interface_id is not None:
        dependencies.append(candidate.parent_interface)

    def validate_after_acquire():
        fresh = copy.copy(candidate)
        interface = Interface.objects.filter(pk=candidate.interface_id).first()
        if interface is None:
            raise _IntentTransactionNoOp({"interface": ["Interface no longer exists."]})
        fresh.interface = interface
        if key == "svi" and candidate.vlan_id is not None:
            fresh.vlan = VLAN.objects.filter(pk=candidate.vlan_id).first()
            fresh.status = NSOSVIState.objects.filter(pk=candidate.pk).values_list("status", flat=True).first()
        if key == "subinterface" and candidate.parent_interface_id is not None:
            fresh.parent_interface = Interface.objects.filter(pk=candidate.parent_interface_id).first()
        errors = (_svi_errors if key == "svi" else _subinterface_errors)(fresh)
        if errors:
            raise _IntentTransactionNoOp(errors)

    return dependencies, validate_after_acquire


def _bfd_native_writes(obj, *, create_only):
    """Plan the native BFD rows that carry one owned overlay's values (operator Accept or Edit)."""
    import copy

    from netbox_routing.models import BFDInterface, BFDProfile

    from .bfd_reconciler import _profile_values
    from .renderer_writer import planned_save

    saves = []
    operations = []
    current_native = BFDInterface.objects.filter(interface=obj.interface).first()
    if create_only and current_native is not None:
        return saves, operations
    profile_values = _profile_values({"min_tx": obj.min_tx, "min_rx": obj.min_rx, "multiplier": obj.multiplier})
    profile = None
    if profile_values is not None:
        name, tx, rx, multiplier = profile_values
        profile = (
            current_native.bfd_profile
            if current_native is not None
            and current_native.bfd_profile is not None
            and current_native.bfd_profile.name == name
            else operator_lookup(BFDProfile, name=name, create_if_missing=True)
        )
        if profile is None:
            profile = BFDProfile(name=name, min_tx_int=tx, min_rx_int=rx, multiplier=multiplier)
            saves.append(planned_save(profile, force_insert=True, natural_key=("name",)))
            operations.append((profile, None, True))

    native = (
        BFDInterface(interface=obj.interface, bfd_profile=profile, micro_bfd=obj.micro_bfd, enabled=True)
        if current_native is None
        else copy.copy(current_native)
    )
    native_fields = None
    native_created = current_native is None
    if current_native is not None:
        native.bfd_profile = profile
        native.micro_bfd = obj.micro_bfd
        if (
            current_native.bfd_profile_id != (profile.pk if profile is not None else None)
            or current_native.micro_bfd != obj.micro_bfd
        ):
            native_fields = ("bfd_profile", "micro_bfd")
        else:
            native = None
    if native is not None:
        saves.append(
            planned_save(
                native,
                update_fields=native_fields,
                force_insert=native_created,
                natural_key=("interface",),
            )
        )
        operations.append((native, native_fields, native_created))
    return saves, operations


def _save_owned_bfd_edit(obj, old_values):
    """Claim one BFD edit and apply its exact native and overlay write set."""
    import copy

    from . import status_machine as sm
    from .renderer_writer import RendererMutationPlan, planned_save, renderer_writes

    planned_at = timezone.now()
    saves, operations = _bfd_native_writes(obj, create_only=False)

    state = copy.copy(obj)
    if not sm.is_owned(state.status):
        state.accepted_at = planned_at
    state.status = sm.on_operator_edit(state.status)
    state_fields = {
        field_name for field_name, old_value in old_values.items() if getattr(state, field_name) != old_value
    }
    state_fields.add("status")
    if state.accepted_at is not None:
        state_fields.add("accepted_at")
    saves.append(planned_save(state, update_fields=state_fields))
    operations.append((state, state_fields, False))

    plan = RendererMutationPlan.build(grant=OwnershipGrant("operator_edit"), saves=saves, planned_at=planned_at)
    with renderer_writes(plan) as writer:
        for instance, update_fields, force_insert in operations:
            writer.save(instance, update_fields=update_fields, force_insert=force_insert)


def _static_route_affected_management_ids(route):
    """Include native assignments and overlay rows when authorizing a shared route edit."""
    managements = set(NSOStaticRouteState.objects.filter(static_route=route).values_list("management_id", flat=True))
    managements.update(NSODeviceManagement.objects.filter(device__in=route.devices.all()).values_list("pk", flat=True))
    return managements


def _save_owned_static_route_edit(obj, old_values):
    """Apply one shared static-route edit and re-arm its owned overlays exactly."""
    from . import status_machine as sm
    from .renderer_writer import (
        RendererMutationPlan,
        planned_m2m_add,
        planned_save,
        renderer_mirror_writes,
        renderer_writes,
    )
    from .signals import _STATIC_ROUTE_TRANSITION_FIELDS, _arm_static_route_generation

    route = obj.static_route
    operation = shared_operation(lambda: _static_route_affected_management_ids(route))
    native_fields = tuple(name for name, value in old_values.items() if getattr(route, name) != value)
    saves = [planned_save(route, update_fields=native_fields)]
    operations = [(route, native_fields)]
    planned_at = timezone.now()
    for state in NSOStaticRouteState.objects.filter(static_route=route).select_related("management").order_by("pk"):
        if state.pk != obj.pk and not sm.is_owned(state.status):
            continue
        candidate = copy.copy(state)
        candidate.status = sm.on_operator_edit(candidate.status)
        fields = list(_STATIC_ROUTE_TRANSITION_FIELDS)
        if state.pk == obj.pk and candidate.accepted_at is None:
            candidate.accepted_at = planned_at
            fields.append("accepted_at")
        candidate.nso_vrf = route.vrf.name if route.vrf else ""
        candidate.nso_prefix = str(route.prefix or "")
        candidate.nso_next_hop = str(route.next_hop or "")
        _arm_static_route_generation(candidate)
        saves.append(planned_save(candidate, update_fields=fields))
        operations.append((candidate, fields))

    device = obj.management.device
    assignments = () if route.devices.filter(pk=device.pk).exists() else (planned_m2m_add(route, "devices", (device,)),)
    plan = RendererMutationPlan.build(
        saves=saves, m2m_writes=assignments, planned_at=planned_at, grant=OwnershipGrant("operator_edit")
    )
    mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
    with mutation as writer, operation:
        for instance, update_fields in operations:
            writer.save(instance, update_fields=update_fields)
        if assignments:
            writer.m2m_add(route, "devices", (device,))


def _save_owned_redistribution_edit(obj, old_values, *, user):
    """Apply one destination-specific redistribution edit through an exact plan."""
    from netbox_routing.models import RouteMap

    from . import status_machine as sm
    from .renderer_writer import RendererMutationPlan, planned_save, renderer_writes

    planned_at = timezone.now()
    native = copy.copy(obj.redistribution)
    route_maps = RouteMap.objects.restrict(user, "view")
    if native.route_map is None or native.route_map.name != obj.route_map:
        native.route_map = route_maps.filter(name=obj.route_map).first() if obj.route_map else None
    native.metric = obj.metric
    native.metric_type = obj.metric_type
    native_fields = ("route_map", "metric", "metric_type")

    candidate = copy.copy(obj)
    if not sm.is_owned(candidate.status):
        candidate.accepted_at = planned_at
    candidate.status = sm.on_operator_edit(candidate.status)
    state_fields = {
        field_name for field_name, old_value in old_values.items() if getattr(candidate, field_name) != old_value
    }
    state_fields.add("status")
    _clear_apply_attempt(candidate, state_fields)
    if candidate.accepted_at is not None:
        state_fields.add("accepted_at")
    plan = RendererMutationPlan.build(
        grant=OwnershipGrant("operator_edit"),
        saves=(
            planned_save(native, update_fields=native_fields),
            planned_save(candidate, update_fields=state_fields),
        ),
        planned_at=planned_at,
    )
    with renderer_writes(plan) as writer:
        writer.save(native, update_fields=native_fields)
        writer.save(candidate, update_fields=state_fields)


def _save_owned_ospf_edit(obj, key, old_values):
    """Apply one OSPF process or interface edit through an exact plan."""
    from netbox_routing.models import OSPFArea, OSPFInstance, OSPFInterface

    from . import status_machine as sm
    from .ospf_reconciler import _area_candidates
    from .renderer_writer import RendererMutationPlan, planned_save, renderer_writes
    from .template_content import _OSPF_AUTH_MAP

    planned_at = timezone.now()
    saves = []
    operations = []
    if key == "ospf_instance":
        native = copy.copy(obj.ospf_instance)
        vrf_model = native._meta.get_field("vrf").remote_field.model
        native.router_id = obj.router_id
        if not native.vrf or native.vrf.name != obj.vrf:
            native.vrf = operator_lookup(vrf_model, name=obj.vrf) if obj.vrf else None
        native_fields = ("router_id", "vrf")
        saves.append(planned_save(native, update_fields=native_fields))
        operations.append((native, native_fields, False))
    else:
        current_native = OSPFInterface.objects.get(interface=obj.interface)
        native = copy.copy(current_native)
        area = (
            current_native.area
            if current_native.area is not None and current_native.area.area_id in _area_candidates(obj.area_id)
            else operator_lookup(OSPFArea, area_id__in=_area_candidates(obj.area_id), create_if_missing=True)
        )
        if area is None:
            area = OSPFArea(area_id=obj.area_id, area_type="standard")
            saves.append(planned_save(area, force_insert=True, natural_key=("area_id",)))
            operations.append((area, None, True))
        if native.instance.process_id != obj.process_id:
            native.instance = operator_lookup(OSPFInstance, device=obj.interface.device, process_id=obj.process_id)
            if native.instance is None:
                raise Http404
        native.area = area
        native.passive = obj.passive
        native.priority = obj.priority
        native.cost = obj.cost
        native.network_type = obj.network_type or None
        native.authentication = _OSPF_AUTH_MAP.get(obj.auth_type or "")
        native_fields = (
            "instance",
            "area",
            "passive",
            "priority",
            "cost",
            "network_type",
            "authentication",
        )
        saves.append(planned_save(native, update_fields=native_fields))
        operations.append((native, native_fields, False))

    candidate = copy.copy(obj)
    if not sm.is_owned(candidate.status):
        candidate.accepted_at = planned_at
    candidate.status = sm.on_operator_edit(candidate.status)
    state_fields = {
        field_name for field_name, old_value in old_values.items() if getattr(candidate, field_name) != old_value
    }
    state_fields.add("status")
    _clear_apply_attempt(candidate, state_fields)
    if candidate.accepted_at is not None:
        state_fields.add("accepted_at")
    saves.append(planned_save(candidate, update_fields=state_fields))
    operations.append((candidate, state_fields, False))

    plan = RendererMutationPlan.build(grant=OwnershipGrant("operator_edit"), saves=saves, planned_at=planned_at)
    with renderer_writes(plan) as writer:
        for instance, update_fields, force_insert in operations:
            writer.save(
                instance,
                update_fields=update_fields,
                force_insert=force_insert,
            )


def _save_owned_isis_edit(obj, key, old_values):
    """Claim one IS-IS edit and update its graph root through one exact plan."""
    import copy

    from . import status_machine as sm
    from .renderer_writer import RendererMutationPlan, planned_save, renderer_writes

    planned_at = timezone.now()
    candidate = copy.copy(obj)
    if not sm.is_owned(candidate.status):
        candidate.accepted_at = planned_at
    candidate.status = sm.on_operator_edit(candidate.status)

    if key == "isis_instance":
        native = copy.copy(candidate.isis_instance)
        native_fields = (
            "net",
            "is_type",
            "metric_style",
            "overload_bit",
            "fast_reroute",
            "microloop_avoidance",
        )
    else:
        from netbox_routing.models import ISISInstance

        native = copy.copy(candidate.isis_interface)
        if native.instance.process_tag != candidate.process_tag:
            native.instance = operator_lookup(
                ISISInstance, device=candidate.interface.device, process_tag=candidate.process_tag
            )
            if native.instance is None:
                raise Http404
        native_fields = (
            "instance",
            "circuit_type",
            "network_type",
            "metric",
            "passive",
            "bfd_enabled",
            "frr_enabled",
            "frr_protection",
        )
    for name in native_fields:
        if name != "instance":
            setattr(native, name, getattr(candidate, name))

    state_fields = {
        field_name
        for field_name, old_value in old_values.items()
        if hasattr(candidate, field_name) and getattr(candidate, field_name) != old_value
    }
    state_fields.add("status")
    _clear_apply_attempt(candidate, state_fields)
    if candidate.accepted_at is not None:
        state_fields.add("accepted_at")
    plan = RendererMutationPlan.build(
        grant=OwnershipGrant("operator_edit"),
        saves=(
            planned_save(native, update_fields=native_fields),
            planned_save(candidate, update_fields=state_fields),
        ),
        planned_at=planned_at,
    )
    with renderer_writes(plan) as writer:
        writer.save(native, update_fields=native_fields)
        writer.save(candidate, update_fields=state_fields)


def _bgp_router_errors(state):
    from .bgp_router_content import BGPIntentError, qualified_router, router_fragment
    from .ownership_planner import OwnershipNotQualified, require_router_acquisition_observation
    from .status_machine import is_owned

    try:
        qualified_router(state)
        router_fragment(state.asn_str, state.router_id, [])
        if not is_owned(state.status):
            require_router_acquisition_observation(state)
    except BGPIntentError as exc:
        return {"router_id": [exc.public_message]}
    except OwnershipNotQualified as exc:
        return {"router_id": [exc.public_message]}
    return {}


def _save_owned_bgp_router_edit(state, old_values, user):
    from netbox_routing.models import BGPRouter

    from . import status_machine as sm
    from .renderer_writer import RendererMutationPlan, planned_save, renderer_writes

    planned_at = timezone.now()
    native = copy.copy(state.bgp_router)
    native.router_id = state.router_id or None
    candidate = copy.copy(state)
    candidate.bgp_router = native
    candidate.status = sm.on_operator_edit(candidate.status)
    candidate.accepted_at = candidate.accepted_at or planned_at
    fields = {"router_id", "status", "accepted_at"}
    _clear_apply_attempt(candidate, fields)
    plan = RendererMutationPlan.build(
        grant=OwnershipGrant("operator_edit"),
        saves=(planned_save(native, update_fields=("router_id",)), planned_save(candidate, update_fields=fields)),
        planned_at=planned_at,
    )
    with renderer_writes(plan) as writer:
        writer.save(native, update_fields=("router_id",))
        writer.save(candidate, update_fields=fields)
        if not BGPRouter.objects.restrict(user, "change").filter(pk=native.pk).exists():
            raise PermissionDenied


def _save_owned_bgp_edit(obj, old_values):
    """Claim one BGP peer edit and update its native root through an exact plan."""
    from ipam.models import RIR

    from . import status_machine as sm
    from .renderer_writer import RendererMutationPlan, planned_save, renderer_writes

    planned_at = timezone.now()
    saves = []
    operations = []
    native = copy.copy(obj.bgp_peer)
    remote_as = native.remote_as
    if remote_as is not None and remote_as.pk is None:
        rir = operator_lookup(RIR, name=_AUTO_DISCOVERED_RIR, create_if_missing=True)
        if rir is None:
            rir = RIR(name=_AUTO_DISCOVERED_RIR, slug="nso-auto-discovered", is_private=True)
            saves.append(planned_save(rir, force_insert=True, natural_key=("name",)))
            operations.append((rir, None, True))
        remote_as.rir = rir
        saves.append(planned_save(remote_as, force_insert=True, natural_key=("asn",)))
        operations.append((remote_as, None, True))
    native_fields = tuple(name for name, old_value in old_values.items() if getattr(native, name) != old_value)
    saves.append(planned_save(native, update_fields=native_fields))
    operations.append((native, native_fields, False))

    candidate = copy.copy(obj)
    if not sm.is_owned(candidate.status):
        candidate.accepted_at = planned_at
    candidate.status = sm.on_operator_edit(candidate.status)
    state_fields = {"status"}
    _clear_apply_attempt(candidate, state_fields)
    if candidate.accepted_at is not None:
        state_fields.add("accepted_at")
    saves.append(planned_save(candidate, update_fields=state_fields))
    operations.append((candidate, state_fields, False))

    plan = RendererMutationPlan.build(grant=OwnershipGrant("operator_edit"), saves=saves, planned_at=planned_at)
    with renderer_writes(plan) as writer:
        for instance, update_fields, force_insert in operations:
            writer.save(instance, update_fields=update_fields, force_insert=force_insert)


def _owned_overlay_edit_footprint(obj, key):
    """Resolve the overlay and native rows changed by one inline edit."""
    from .intent_state import MutationFootprint, footprint_for_instance, renderer_input_specs

    native = {
        "interface_mtu": getattr(obj, "interface", None),
        "ospf_instance": getattr(obj, "ospf_instance", None),
        "ospf_interface": getattr(obj, "ospf_interface", None),
        "isis_instance": getattr(obj, "isis_instance", None),
        "isis_interface": getattr(obj, "isis_interface", None),
        "redistribution": getattr(obj, "redistribution", None),
        "static_route": getattr(obj, "static_route", None),
    }.get(key)
    footprints = [footprint_for_instance(obj)]
    if native is not None and native._meta.label_lower in renderer_input_specs():
        footprints.append(footprint_for_instance(native))
    return MutationFootprint.merge(*footprints)


def _clear_apply_attempt(obj, update_fields) -> None:
    """Clear a stale deployment fence when this overlay supports one."""
    from django.core.exceptions import FieldDoesNotExist

    try:
        obj._meta.get_field("apply_attempt_id")
    except FieldDoesNotExist:
        return
    obj.apply_attempt_id = None
    update_fields.add("apply_attempt_id")


def _save_owned_overlay_only_edit(obj, key, old_values):
    """Claim one edited overlay that has no matching native write."""
    import copy

    from . import status_machine as sm
    from .renderer_writer import RendererMutationPlan, planned_save, renderer_mirror_writes, renderer_writes

    candidate = copy.copy(obj)
    planned_at = timezone.now()
    if not sm.is_owned(candidate.status):
        candidate.accepted_at = planned_at
    candidate.status = sm.on_operator_edit(candidate.status)
    update_fields = {
        field_name for field_name, old_value in old_values.items() if getattr(candidate, field_name) != old_value
    }
    update_fields.add("status")
    _clear_apply_attempt(candidate, update_fields)
    if candidate.accepted_at is not None:
        update_fields.add("accepted_at")
    dependencies, validate_after_acquire = _overlay_identity_plan(key, candidate)
    plan = RendererMutationPlan.build(
        grant=OwnershipGrant("operator_edit"),
        saves=(planned_save(candidate, update_fields=update_fields),),
        read_dependencies=dependencies,
        validate_after_acquire=validate_after_acquire,
        planned_at=planned_at,
    )
    mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
    try:
        with mutation as writer:
            writer.save(candidate, update_fields=update_fields)
    except _IntentTransactionNoOp as exc:
        return exc.result
    return None


def _write_owned_interface_mtu(
    candidate,
    update_fields,
    *,
    planned_at,
    expected_state_values,
    expected_interface_mtu,
    grant,
):
    """Write one MTU ownership claim and its native interface value."""
    import copy

    from .renderer_writer import (
        IntentPlanStaleError,
        RendererMutationPlan,
        planned_save,
        renderer_mirror_writes,
        renderer_writes,
    )

    saves = []
    operations = []
    state_fields = set(update_fields) | set(expected_state_values)
    if candidate.l2_mtu is not None:
        clamped = min(int(candidate.l2_mtu), NSOInterfaceMtuStateAcceptView._NETBOX_MTU_MAX)
        interface = copy.copy(candidate.interface)
        interface.mtu = clamped
        fields = ("mtu",)
        saves.append(planned_save(interface, update_fields=fields))
        operations.append((interface, fields))
    saves.append(planned_save(candidate, update_fields=state_fields))
    operations.append((candidate, state_fields))

    plan = RendererMutationPlan.build(grant=grant, saves=saves, planned_at=planned_at)
    expected_before = {
        (candidate._meta.label_lower, candidate.pk): expected_state_values,
    }
    if candidate.l2_mtu is not None:
        expected_before[(candidate.interface._meta.label_lower, candidate.interface.pk)] = {
            "mtu": expected_interface_mtu
        }
    for write in plan.write_set:
        expected = expected_before.get((write.model_label, write.pk))
        if expected is None:
            continue
        before_values = dict(write.before_values)
        if any(before_values.get(field) != value for field, value in expected.items()):
            raise IntentPlanStaleError(f"{write.model_label} row {write.pk!r} changed before planning")
    mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
    with mutation as writer:
        for instance, fields in operations:
            writer.save(instance, update_fields=fields)


def _save_owned_interface_mtu_edit(obj, old_values, *, _retry_on_stale=True):
    """Claim one MTU edit and save its native interface through one exact plan."""
    import copy

    from . import status_machine as sm
    from .renderer_writer import IntentPlanStaleError

    planned_at = timezone.now()
    candidate = copy.copy(obj)
    if not sm.is_owned(candidate.status):
        candidate.accepted_at = planned_at
    candidate.status = sm.on_operator_edit(candidate.status)
    edited_fields = {
        field_name for field_name, old_value in old_values.items() if getattr(candidate, field_name) != old_value
    }
    state_fields = set(edited_fields)
    state_fields.add("status")
    if candidate.accepted_at is not None:
        state_fields.add("accepted_at")
    expected_state_values = {
        field_name: old_values.get(field_name, getattr(obj, field_name)) for field_name in state_fields
    }
    expected_state_values["l2_mtu"] = old_values.get("l2_mtu", obj.l2_mtu)

    try:
        _write_owned_interface_mtu(
            candidate,
            state_fields,
            grant=OwnershipGrant("operator_edit"),
            planned_at=planned_at,
            expected_state_values=expected_state_values,
            expected_interface_mtu=obj.interface.mtu,
        )
    except IntentPlanStaleError:
        if not _retry_on_stale:
            raise
        current = type(obj).objects.select_related("interface").get(pk=obj.pk)
        current_old_values = {field_name: getattr(current, field_name) for field_name in edited_fields}
        for field_name in edited_fields:
            setattr(current, field_name, getattr(obj, field_name))
        _save_owned_interface_mtu_edit(current, current_old_values, _retry_on_stale=False)


def _save_owned_overlay_edit(obj, key, old_values, *, user=None):
    """Claim an edited overlay and update its matching native NetBox object atomically."""
    if key in {
        "logging_host",
        "logging_levels",
        "snmp_community",
        "snmp_host",
        "snmp_system_info",
        "svi",
        "subinterface",
    }:
        return _save_owned_overlay_only_edit(obj, key, old_values)
    if key == "bfd":
        _save_owned_bfd_edit(obj, old_values)
        return None
    if key == "static_route":
        _save_owned_static_route_edit(obj, old_values)
        return None
    if key == "redistribution":
        _save_owned_redistribution_edit(obj, old_values, user=user)
        return None
    if key in {"ospf_instance", "ospf_interface"}:
        _save_owned_ospf_edit(obj, key, old_values)
        return None
    if key in {"isis_instance", "isis_interface"}:
        _save_owned_isis_edit(obj, key, old_values)
        return None
    if key == "bgp_router":
        _save_owned_bgp_router_edit(obj, old_values, user)
        return None
    if key == "bgp_peer":
        _save_owned_bgp_edit(obj, old_values)
        return None
    if key == "interface_mtu":
        _save_owned_interface_mtu_edit(obj, old_values)
        return None
    raise ValueError(f"unsupported owned overlay edit family: {key}")


def _route_map_name_errors(state, old_name):
    """Validate a route-map rename across its native and shared-overlay identities."""
    from django.core.exceptions import ValidationError

    from .models import NSORoutePolicyObjectClass, NSORoutePolicyState

    route_map = state.assigned_object
    if state.family != "route_map" or route_map is None or route_map._meta.label_lower != "netbox_routing.routemap":
        return {"object_name": ["Only a linked NetBox route map can be renamed inline."]}

    errors = {}
    try:
        route_map._meta.get_field("name").clean(state.object_name, route_map)
    except ValidationError as exc:
        errors["object_name"] = [str(message) for message in exc.messages]
    old_class_ids = tuple(
        NSORoutePolicyObjectClass.objects.filter(
            family="route_map",
            object_name=old_name,
        ).values_list("pk", flat=True)
    )
    for field_name, messages_list in _route_map_name_collision_errors(
        type(route_map),
        route_map.pk,
        state.object_name,
        old_class_ids,
    ).items():
        errors.setdefault(field_name, []).extend(messages_list)

    attached = NSORoutePolicyState.objects.filter(
        content_type_id=state.content_type_id,
        object_id=state.object_id,
    )
    attached_mgmt_ids = attached.values_list("management_id", flat=True)
    if (
        NSORoutePolicyState.objects.filter(
            management_id__in=attached_mgmt_ids,
            family="route_map",
            object_name=state.object_name,
        )
        .exclude(content_type_id=state.content_type_id, object_id=state.object_id)
        .exists()
    ):
        errors.setdefault("object_name", []).append("A route-map row with this name already exists on a device.")

    return errors


def _route_map_rename_dependents(route_map, old_name):
    """Discover every overlay and policy group that consumes a route-map name."""
    from django.db.models import Q
    from netbox_routing.models import RouteMapEntry

    from . import signals
    from .models import NSOBGPPeerState, NSORedistributionState

    owned = signals._OWNED_PUSH_STATUSES
    bgp_states = list(
        NSOBGPPeerState.objects.filter(
            Q(bgp_peer__address_families__routemap_in=route_map)
            | Q(bgp_peer__address_families__routemap_out=route_map),
            status__in=owned,
        ).select_related("management")
    )
    redistribution_states = list(
        NSORedistributionState.objects.filter(
            Q(redistribution__route_map=route_map) | Q(redistribution__isnull=True, route_map=old_name),
            status__in=owned,
        ).select_related("management")
    )
    dependent_groups = {
        ("route_map", name)
        for name in RouteMapEntry.objects.filter(Q(call_policy=route_map) | Q(apply_policy=route_map))
        .exclude(route_map=route_map)
        .values_list("route_map__name", flat=True)
    }
    return bgp_states, redistribution_states, dependent_groups


def _route_map_affected_management_ids(state, old_name):
    """Enumerate attachments and every dependent overlay group without visibility filtering."""
    route_map = state.assigned_object
    bgp, redistribution, groups = _route_map_rename_dependents(route_map, old_name)
    managements = set(
        NSORoutePolicyState.objects.filter(
            content_type_id=state.content_type_id, object_id=state.object_id
        ).values_list("management_id", flat=True)
    )
    managements.update(row.management_id for row in (*bgp, *redistribution))
    for family, name in groups:
        managements.update(
            NSORoutePolicyState.objects.filter(family=family, object_name=name).values_list("management_id", flat=True)
        )
    return managements


def _route_map_name_collision_errors(route_map_model, route_map_pk, new_name, class_ids):
    """Return exact native and classification rename conflicts."""
    from .models import NSORoutePolicyObjectClass

    if route_map_model.objects.filter(name=new_name).exclude(pk=route_map_pk).exists():
        return {"object_name": ["A route map with this name already exists."]}
    if class_ids and (
        NSORoutePolicyObjectClass.objects.filter(
            family="route_map",
            object_name=new_name,
        )
        .exclude(pk__in=class_ids)
        .exists()
    ):
        return {"object_name": ["A route-map classification with this name already exists."]}
    return {}


def _route_map_name_edit_operations(state, old_name, planned_at):
    """Build one prospective route-map rename and its dependent targets."""
    import copy

    from . import signals
    from . import status_machine as sm
    from .models import NSORoutePolicyObjectClass, NSORoutePolicyState
    from .renderer_writer import RendererMutationPlan, planned_save

    assigned = state.assigned_object
    route_map = type(assigned).objects.get(pk=assigned.pk)
    new_name = state.object_name
    bgp_states, redistribution_states, dependent_groups = _route_map_rename_dependents(route_map, old_name)
    attached = list(
        NSORoutePolicyState.objects.filter(
            content_type_id=state.content_type_id,
            object_id=state.object_id,
        ).order_by("pk")
    )
    classes = list(NSORoutePolicyObjectClass.objects.filter(family="route_map", object_name=old_name).order_by("pk"))
    class_ids = tuple(policy_class.pk for policy_class in classes)
    attached_ids = tuple(attached_state.pk for attached_state in attached)
    attached_management_ids = tuple(attached_state.management_id for attached_state in attached)
    fallback_redistribution = [
        row for row in redistribution_states if row.redistribution_id is None and row.route_map == old_name
    ]
    route_map_candidate = copy.copy(route_map)
    route_map_candidate.name = new_name
    operations = []
    for attached_state in attached:
        candidate = copy.copy(attached_state)
        candidate.object_name = new_name
        # Render the prospective row against the prospective native name.
        candidate.assigned_object = route_map_candidate
        update_fields = {"object_name", "content_type", "object_id"}
        if candidate.pk == state.pk:
            if not sm.is_owned(candidate.status):
                candidate.accepted_at = planned_at
            candidate.status = sm.on_operator_edit(candidate.status)
            candidate.apply_attempt_id = None
            update_fields.update({"status", "accepted_at", "apply_attempt_id"})
        operations.append((candidate, tuple(sorted(update_fields))))
    for policy_class in classes:
        candidate = copy.copy(policy_class)
        candidate.object_name = new_name
        operations.append((candidate, ("object_name",)))
    operations.append((route_map_candidate, ("name",)))
    for redistribution_state in fallback_redistribution:
        candidate = copy.copy(redistribution_state)
        candidate.route_map = new_name
        operations.append((candidate, ("route_map",)))

    def validate_after_acquire():
        errors = _route_map_name_collision_errors(type(route_map), route_map.pk, new_name, class_ids)
        if not errors and (
            NSORoutePolicyState.objects.filter(
                management_id__in=attached_management_ids,
                family="route_map",
                object_name=new_name,
            )
            .exclude(pk__in=attached_ids)
            .exists()
        ):
            errors = {"object_name": ["A route map with this name already exists."]}
        if errors:
            raise _IntentTransactionNoOp(errors)

    plan = RendererMutationPlan.build(
        grant=OwnershipGrant("operator_edit"),
        saves=(planned_save(candidate, update_fields=fields) for candidate, fields in operations),
        planned_at=planned_at,
        validate_after_acquire=validate_after_acquire,
    )
    dependent_route_policy_targets = set()
    for family, name in dependent_groups:
        dependent_route_policy_targets.update(
            NSORoutePolicyState.objects.filter(
                family=family,
                object_name=name,
                status__in=signals._OWNED_PUSH_STATUSES,
            ).values_list("management__device_id", flat=True)
        )
    # An unmapped device keeps its contribution: delivery waits for the link (#1930).
    targets = (
        dependent_route_policy_targets | {attached_state.management.device_id for attached_state in attached},
        {row.management.device_id for row in bgp_states},
        {(row.management.device_id, row.dest_protocol) for row in redistribution_states},
    )
    return plan, operations, targets


def _route_map_name_edit_plan(state, old_name):
    """Freeze a shared route-map rename without changing the database."""
    plan, _operations, _targets = _route_map_name_edit_operations(state, old_name, timezone.now())
    return plan


def _save_route_map_name_edit(state, old_name):
    """Atomically rename a shared route map and refresh every dependent intent scope."""
    from django.db import IntegrityError

    from . import signals
    from .renderer_writer import renderer_mirror_writes, renderer_writes
    from .signals import suppress_intent_push

    operation = shared_operation(lambda: _route_map_affected_management_ids(state, old_name))
    plan, operations, targets = _route_map_name_edit_operations(state, old_name, timezone.now())
    route_policy_targets, bgp_targets, redistribution_targets = targets
    mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
    try:
        with mutation as writer, operation:
            try:
                with transaction.atomic(), suppress_intent_push():
                    for candidate, update_fields in operations:
                        writer.save(candidate, update_fields=update_fields)
                    plan.validate_after_acquire()
            except IntegrityError:
                plan.validate_after_acquire()
                raise
            # Appended here, not on commit: the entry belongs to the transaction that renamed
            # the map, and the drain it schedules still runs after that transaction commits.
            for device_id in route_policy_targets:
                signals._schedule_intent_push((device_id, "route_policy"))
            for device_id in bgp_targets:
                signals._schedule_intent_push((device_id, "bgp"))
            for device_id, dest_protocol in redistribution_targets:
                signals._schedule_redistribution_push(device_id, dest_protocol)
    except _IntentTransactionNoOp as exc:
        return exc.result
    return None


def _lacp_member_bundle(obj):
    """Refuse an inline edit if its tracked native bundle disappeared."""
    from .lacp_topology import bundle_of
    from .models import NSOLACPBundleState

    bundle = bundle_of(obj.interface)
    if bundle is not None:
        try:
            return NSOLACPBundleState.objects.get(management=obj.management, interface=bundle)
        except NSOLACPBundleState.DoesNotExist:
            pass
    raise OwnershipNotQualified(
        f"{obj.interface.name} is no longer linked to a tracked LACP bundle. Refresh and retry.",
        device_id=obj.interface.device_id,
    )


def _save_lacp_edit(obj, key, old_values):
    """Own a complete LACP bundle while preserving which member actually changed."""
    import copy

    from . import status_machine as sm
    from .intent_state import reconcile_family_footprint
    from .lacp_topology import acquisition_validator, member_states
    from .renderer_writer import RendererMutationPlan, planned_save, renderer_mirror_writes, renderer_writes

    bundle = obj if key == "lacp_bundle" else _lacp_member_bundle(obj)
    validate = acquisition_validator(bundle)
    members = list(member_states(bundle))
    if key == "lacp_member" and obj.pk not in {member.pk for member in members}:
        raise OwnershipNotQualified(
            f"{obj.interface.name} is no longer a member of LACP bundle {bundle.interface.name}. Refresh and retry.",
            device_id=bundle.interface.device_id,
        )
    changed_values = {
        field_name: getattr(obj, field_name)
        for field_name, old_value in old_values.items()
        if getattr(obj, field_name) != old_value
    }
    now = timezone.now()
    saves = []
    candidates = []
    for member in members:
        candidate = copy.copy(member)
        if member.pk == getattr(obj, "pk", None) and key == "lacp_member":
            for field_name, value in changed_values.items():
                setattr(candidate, field_name, value)
            target_status = sm.on_operator_edit(member.status)
        elif sm.is_owned(member.status):
            target_status = member.status
        else:
            target_status = _status_after_accept(member.status)
        if not sm.is_owned(member.status):
            candidate.accepted_at = now
        candidate.status = target_status
        update_fields = {"status", "accepted_at"}
        if member.pk == getattr(obj, "pk", None) and key == "lacp_member":
            update_fields.update(changed_values)
        candidates.append((candidate, update_fields))
        saves.append(planned_save(candidate, update_fields=update_fields, expected_before=member))

    bundle_candidate = copy.copy(bundle)
    if key == "lacp_bundle":
        for field_name, value in changed_values.items():
            setattr(bundle_candidate, field_name, value)
    if not sm.is_owned(bundle.status):
        bundle_candidate.accepted_at = now
    bundle_candidate.status = (
        (sm.on_operator_edit(bundle.status) if key == "lacp_bundle" else bundle.status)
        if sm.is_owned(bundle.status)
        else "accepted"
    )
    bundle_update_fields = {"status", "accepted_at"}
    if key == "lacp_bundle":
        bundle_update_fields.update(changed_values)
    candidates.append((bundle_candidate, bundle_update_fields))
    bundle_before = copy.copy(bundle)
    if key == "lacp_bundle":
        for name, value in old_values.items():
            setattr(bundle_before, name, value)
    saves.append(planned_save(bundle_candidate, update_fields=bundle_update_fields, expected_before=bundle_before))

    plan = RendererMutationPlan.build(
        grant=OwnershipGrant("operator_edit"),
        saves=saves,
        planned_at=now,
        validate_after_acquire=validate,
        additional_footprints=(reconcile_family_footprint(bundle.management.device_id, ("lacp",)),),
    )
    mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
    with mutation as writer:
        for candidate, update_fields in candidates:
            writer.save(candidate, update_fields=update_fields)


def _vlan_name_edit_rows(vlan_model, vlan_id):
    """Load the native VLAN and every attachment used by one inline edit."""
    from .models import NSOVLANState

    vlan = vlan_model.objects.filter(pk=vlan_id).first()
    states = (
        ()
        if vlan is None
        else tuple(NSOVLANState.objects.filter(vlan=vlan).select_related("management").order_by("pk"))
    )
    return vlan, states


def _save_vlan_name_edit(obj):
    """Rename one shared VLAN and take ownership on every attached managed device."""
    import copy

    from django.db import IntegrityError

    from . import status_machine as sm
    from .renderer_writer import RendererMutationPlan, planned_save, renderer_mirror_writes, renderer_writes
    from .vlan_reconciler import vlan_affected_management_ids, vlan_name_matches

    vlan_model = type(obj.vlan)
    desired_name = obj.vlan.name
    stored_vlan, states = _vlan_name_edit_rows(vlan_model, obj.vlan_id)
    if stored_vlan is None:
        return {"name": ["This VLAN no longer exists. Refresh the page before editing it."]}
    operation = shared_operation(lambda: vlan_affected_management_ids(stored_vlan, references=False))
    vlan = copy.copy(stored_vlan)
    vlan.name = desired_name
    now = timezone.now()
    candidates = []
    for state in states:
        candidate = copy.copy(state)
        candidate.vlan = vlan
        if not sm.is_owned(candidate.status):
            candidate.accepted_at = now
        matches = vlan_name_matches(candidate)
        candidate.status = (
            sm.on_operator_edit(candidate.status)
            if candidate.status == "deploying"
            else ("in_sync" if matches else "accepted")
        )
        update_fields = {"status", "accepted_at"}
        _clear_apply_attempt(candidate, update_fields)
        candidates.append((candidate, update_fields))
    saves = [planned_save(vlan, update_fields=("name",))]
    saves.extend(planned_save(candidate, update_fields=fields) for candidate, fields in candidates)
    try:
        plan = RendererMutationPlan.build(grant=OwnershipGrant("operator_edit"), saves=saves, planned_at=now)
        mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
        with mutation as writer, operation:
            writer.save(vlan, update_fields=("name",))
            for candidate, fields in candidates:
                writer.save(candidate, update_fields=fields)
    except IntegrityError:
        from django.db.models import Q

        collision_scope = Q(group_id=vlan.group_id)
        if vlan.qinq_svlan_id is not None:
            collision_scope |= Q(qinq_svlan_id=vlan.qinq_svlan_id)
        collision = vlan_model.objects.filter(collision_scope, name=desired_name).exclude(pk=vlan.pk)
        if collision.exists():
            return {"name": ["A VLAN with this name already exists in this VLAN scope."]}
        raise
    return None


def _logging_levels_errors(obj, old_values):
    """Reject an inline edit that would clear the LAST managed severity.

    An all-blank owned row pushes ``local_levels: null`` — the un-manage wire shape
    that retracts every owned leaf (on NX: destination DISABLED). That retract must
    only be reachable through the Un-accept flow, whose confirm dialog states the
    consequence; a casual popover clear must not trigger it silently.
    """
    if obj.set_severities():
        return {}
    cleared = [f for f in obj.SEVERITY_FIELDS if not getattr(obj, f) and old_values.get(f)]
    if not cleared:
        return {}
    msg = (
        "Clearing the last managed severity would un-manage local levels and RETRACT them "
        "from the device (on NX this disables the destination). Use Un-accept instead."
    )
    return {f: [msg] for f in cleared}


def _overlay_family_errors(key, obj, old_values, *, user):
    """Run validation that spans fields or the linked native object."""
    simple_validator = {
        "logging_host": _logging_host_errors,
        "snmp_community": _snmp_community_errors,
        "snmp_host": _snmp_host_errors,
        "svi": _svi_errors,
        "subinterface": _subinterface_errors,
    }.get(key)
    if simple_validator is not None:
        return simple_validator(obj)
    if key == "logging_levels":
        return _logging_levels_errors(obj, old_values)
    if key == "bfd":
        return _bfd_field_errors(obj)
    if key == "ospf_instance":
        return _ospf_instance_errors(obj)
    if key == "ospf_interface":
        return _ospf_interface_errors(obj)
    if key == "isis_instance":
        return _isis_instance_errors(obj)
    if key == "isis_interface":
        return _isis_interface_errors(obj)
    if key == "bgp_router":
        return _bgp_router_errors(obj)
    if key == "bgp_peer":
        return _bgp_peer_errors(obj)
    if key == "redistribution":
        return _redistribution_errors(obj, user)
    if key == "static_route":
        return _static_route_errors(obj)
    if key in ("lacp_bundle", "lacp_member"):
        return _lacp_errors(key, obj)
    if key == "vlan_name":
        return _vlan_name_errors(obj)
    if key == "route_map_name":
        return _route_map_name_errors(obj, old_values["object_name"])
    return {}


def _save_overlay_edit(obj, key, old_values, *, user):
    """Dispatch a validated edit to its family-specific atomic save path."""
    if key == "route_map_name":
        return _save_route_map_name_edit(obj, old_values["object_name"])
    if key in ("lacp_bundle", "lacp_member"):
        _save_lacp_edit(obj, key, old_values)
    elif key == "vlan_name":
        return _save_vlan_name_edit(obj)
    else:
        return _save_owned_overlay_edit(obj, key, old_values, user=user)
    return None


class NSOOverlayFieldEditView(AuthorizedView):
    """Inline (popover) field edit on an overlay row from the NSO tab.

    One endpoint for every family the tab edits in place; each family names an
    explicit field whitelist (anything else is rejected, not ignored — a silent
    ignore would hide client bugs). Values are validated by the model field
    itself, then saved with a normal ``save()`` so the same post_save push
    signals fire as for the full-page edit forms.

    An inline edit TAKES OWNERSHIP (status → accepted, accepted_at set) — the
    tab's documented inline-edit semantic ("NetBox will own this value — same
    as Accept"). Anything weaker is silently futile: the category reconcile
    refreshes unowned rows from the device mirror, so an unowned edit evaporates
    on the next expand (caught live). Vault-touching fields (community
    secret/ref) stay in the full form — their validation writes to Vault and
    cannot run per-field.
    """

    _FAMILIES = {
        "snmp_system_info": ("NSOSnmpSystemInfoState", ("location", "contact")),
        "snmp_community": ("NSOSnmpCommunityState", ("access", "acl")),
        "snmp_host": ("NSOSnmpHostState", ("version", "notify_type", "port", "username")),
        "logging_host": (
            "NSOLoggingHostState",
            ("address", "port", "severity", "facility", "transport", "vrf", "source"),
        ),
        "logging_levels": (
            "NSOLoggingLevelState",
            ("console_severity", "monitor_severity", "module_severity"),
        ),
        "interface_mtu": ("NSOInterfaceMtuState", ("l2_mtu", "ip_mtu", "mpls_mtu")),
        "bfd": ("NSOBFDInterfaceState", ("min_tx", "min_rx", "multiplier", "micro_bfd")),
        "ospf_instance": ("NSOOSPFInstanceState", ("router_id",)),
        "ospf_interface": ("NSOOSPFInterfaceState", ("area_id", "network_type", "cost", "passive")),
        "isis_instance": (
            "NSOISISInstanceState",
            ("net", "is_type", "metric_style", "overload_bit", "fast_reroute", "microloop_avoidance"),
        ),
        "isis_interface": (
            "NSOISISInterfaceState",
            ("circuit_type", "network_type", "metric", "passive", "bfd_enabled", "frr_enabled", "frr_protection"),
        ),
        "bgp_router": ("NSOBGPRouterState", ("router_id",)),
        "bgp_peer": ("NSOBGPPeerState", ("remote_as", "enabled")),
        "redistribution": ("NSORedistributionState", ("route_map", "metric", "metric_type")),
        "static_route": ("NSOStaticRouteState", ("metric", "permanent", "tag")),
        "lacp_bundle": ("NSOLACPBundleState", ("min_links", "system_priority", "timer", "admin_key")),
        "lacp_member": ("NSOLACPMemberState", ("mode", "port_priority")),
        "vlan_name": ("NSOVLANState", ("name",)),
        "svi": ("NSOSVIState", ("vrf",)),
        "subinterface": ("NSOSubinterfaceState", ("dot1q_vlan", "vrf")),
        "route_map_name": ("NSORoutePolicyState", ("object_name",)),
    }
    policy = EndpointPolicy(
        OverlayFamily(
            {key: apps.get_model("netbox_nso_plugin", model) for key, (model, _fields) in _FAMILIES.items()},
            "change",
            rules={"vlan_name": shared_vlan_rename},
        ),
        "native_mutation",
    )

    def post(self, request, key, pk):
        """Validate and apply whitelisted field values; JSON in, JSON out."""
        from django.core.exceptions import ValidationError

        from .intent_state import RendererTargetsChanged
        from .renderer_writer import IntentPlanStaleError

        _model_name, editable = self._FAMILIES[key]

        rejected = sorted(f for f in request.POST if f not in editable and f != "csrfmiddlewaretoken")
        if rejected:
            return JsonResponse(
                {"status": "error", "message": f"field(s) not editable here: {', '.join(rejected)}"}, status=400
            )
        supplied = [f for f in editable if f in request.POST]
        if not supplied:
            return JsonResponse({"status": "error", "message": "no editable field supplied"}, status=400)

        obj = self.target.primary
        _prepare_bgp_edit(request.user, key, obj)
        if key == "bgp_peer" and obj.bgp_peer_id is None:
            return JsonResponse({"status": "error", "errors": _bgp_peer_errors(obj)}, status=400)
        edit_obj = (
            obj.bgp_peer
            if key == "bgp_peer"
            else obj.static_route
            if key == "static_route"
            else obj.vlan
            if key == "vlan_name"
            else obj
        )
        old_values = {field: getattr(edit_obj, field) for field in editable}
        errors: dict[str, list[str]] = {}
        changed = []
        for f in supplied:
            field = edit_obj._meta.get_field(f)
            try:
                value = _clean_overlay_field(key, field, request.POST.get(f, ""), edit_obj)
            except ValidationError as exc:
                errors[f] = [str(m) for m in exc.messages]
                continue
            if getattr(edit_obj, f) != value:
                setattr(edit_obj, f, value)
                changed.append(f)
        if errors:
            return JsonResponse({"status": "error", "errors": errors}, status=400)

        errors = _overlay_family_errors(key, obj, old_values, user=request.user)
        if errors:
            return JsonResponse({"status": "error", "errors": errors}, status=400)

        if changed:
            collision = (
                None if key in ("static_route", "vlan_name", "bgp_peer") else _unique_collision_response(obj, editable)
            )
            if collision is not None:
                return collision

            # Claim ownership (same transition as Accept on a differing value):
            # the edited value is intent the device doesn't have yet.
            try:
                errors = _save_overlay_edit(obj, key, old_values, user=request.user)
            except (IntentPlanStaleError, RendererTargetsChanged):
                # A retried plan still found a moved preimage; the plan rolled back whole.
                return JsonResponse(
                    {"status": "error", "message": "Routing state changed. Refresh the page and try again."},
                    status=409,
                )
            if errors:
                return JsonResponse({"status": "error", "errors": errors}, status=400)
        return JsonResponse({"status": "ok", "changed": changed})


class NSOBulkAcceptView(AuthorizedView):
    """Bulk-accept all 'changed' interface states for a device and push a single intent snapshot."""

    policy = EndpointPolicy(Management("change", "device_pk", by="device"), "native_mutation")

    def post(self, request, device_pk):
        """Accept all acceptable states for the given device.

        Matching (imported) values become in_sync (nothing to apply); differing
        (changed) values become accepted and trigger a single intent push.
        """
        device = self.target.device
        now = timezone.now()
        base = self.target.scoped(NSOInterfaceState)
        from .renderer_writer import RendererMutationPlan, planned_save, renderer_mirror_writes, renderer_writes

        candidates = list(base.filter(status__in=("imported", "changed")).order_by("pk"))
        planned_candidates = []
        for row in candidates:
            candidate = copy.copy(row)
            candidate.status = "in_sync" if row.status == "imported" else "accepted"
            fields = ("status",)
            if candidate.accepted_at is None:
                candidate.accepted_at = now
                fields = ("status", "accepted_at")
            planned_candidates.append((candidate, fields))
        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("accept"),
            saves=(planned_save(candidate, update_fields=fields) for candidate, fields in planned_candidates),
            planned_at=now,
        )
        if planned_candidates:
            mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
            with mutation as writer:
                for candidate, fields in planned_candidates:
                    writer.save(candidate, update_fields=fields)
        updated = len(planned_candidates)

        if updated:
            messages.success(request, f"Accepted {updated} interface attribute(s).")
        else:
            messages.info(request, "No attributes to accept.")

        return redirect(_device_nso_tab_url(device.pk))


def _join_props(parts):
    """Render the non-empty property fragments as a single ' · '-joined string."""
    return " · ".join(p for p in parts if p)


def _ospf_iface_detail(r):
    """Pushed OSPF-interface properties for the Apply preview.

    Prefer the live netbox-routing OSPFInterface (the actual values we push) — the
    overlay's value columns are refreshed from the device on reconcile and can read
    stale (None) before an owned change has been applied. Fall back to the overlay.
    """
    try:
        src = r.interface.ospf_interfaces
    except ObjectDoesNotExist:
        src = None
    area = (src.area.area_id or r.area_id) if src else r.area_id
    cost = src.cost if (src and src.cost is not None) else r.cost
    net = (src.network_type if src else "") or r.network_type
    prio = src.priority if (src and src.priority is not None) else r.priority
    passive = src.passive if src else r.passive
    return _join_props(
        [
            f"area {area}" if area else "",
            f"cost {cost}" if cost is not None else "",
            net,
            f"prio {prio}" if prio is not None else "",
            "passive" if passive else "",
            f"auth {r.auth_type}".strip() if r.auth_present else "",
        ]
    )


def _isis_iface_detail(r):
    """Pushed IS-IS-interface properties for the Apply preview.

    Prefer the linked netbox-routing ISISInterface (the values we push); fall back to
    the overlay's cached fields when it is not linked yet.
    """
    src = getattr(r, "isis_interface", None)
    metric = getattr(src, "metric", None) if src else None
    metric = metric if metric is not None else r.metric
    net = (getattr(src, "network_type", "") if src else "") or r.network_type
    ctype = (getattr(src, "circuit_type", "") if src else "") or r.circuit_type
    # tri-state BFD (#77): None = no opinion → silent; True/False IS pushed intent and
    # must be listed (the dry-run diff showed bfd-enabled while this stayed silent —
    # operator caught the mismatch on the first live preview).
    bfd = getattr(src, "bfd_enabled", None) if src else None
    bfd = bfd if bfd is not None else r.bfd_enabled
    return _join_props(
        [
            r.process_tag,
            r.af,
            ctype,
            net,
            f"metric {metric}" if metric is not None else "",
            "passive" if r.passive else "",
            "bfd on" if bfd is True else ("bfd off" if bfd is False else ""),
            "hello-auth" if r.hello_auth_present else "",
        ]
    )


def _apply_preview_interface_changes(device_pk):
    """Select pending interface owners through the common projection."""
    from .refusal_display import project_rows, row_projection

    changes = []
    owners = (
        NSOInterfaceState.objects.filter(interface__device_id=device_pk)
        .select_related("interface")
        .order_by("interface__name", "attribute")
    )
    for st in project_rows(owners):
        iface = st.interface
        projected = row_projection(st)
        if not projected["pending"]:
            continue
        if st.attribute == "description":
            netbox_val = iface.description or "—"
        elif st.attribute == "enabled":
            netbox_val = "Yes" if iface.enabled else "No"
        else:
            netbox_val = "—"
        changes.append(
            {
                **projected,
                "model": st._meta.model_name,
                "pk": st.pk,
                "status": st.status,
                "interface": iface.name,
                "attribute": st.attribute,
                "device": st.nso_value or "—",
                "netbox": netbox_val,
            }
        )
    return changes


def _apply_preview_owner_changes(device_pk):
    """List every settled owner outside the interface attribute panel."""

    def _iface(r):
        return r.interface.name

    bgp_observations = {}

    # (label, relations the formatters read, item, detail); the settlement registry selects every owner.
    preview_formatters = {
        "nsovlanstate": ("VLAN", ("vlan",), lambda r: f"VLAN {r.vlan.vid}", lambda r: f"name {r.vlan.name}"),
        "nsoswitchportstate": ("Switchport", ("interface",), _iface, lambda r: r.mode or ""),
        "nsosvistate": (
            "SVI / IRB",
            ("interface", "vlan"),
            _iface,
            lambda r: f"VLAN {r.vlan.vid}" if getattr(r, "vlan", None) else (r.vrf or ""),
        ),
        "nsosubinterfacestate": (
            "Subinterface",
            ("interface",),
            _iface,
            lambda r: f"dot1q {r.dot1q_vlan}" if r.dot1q_vlan else "",
        ),
        "nsobfdinterfacestate": (
            "BFD",
            ("interface",),
            _iface,
            lambda r: f"tx {r.min_tx or '?'} / rx {r.min_rx or '?'} x{r.multiplier or '?'}",
        ),
        "nsolacpbundlestate": ("LACP", ("interface",), _iface, lambda r: f"lag {r.lag_id}" if r.lag_id else ""),
        "nsostaticroutestate": (
            "Static route",
            (),
            lambda r: r.nso_prefix or "",
            lambda r: f"→ {r.nso_next_hop}" if r.nso_next_hop else "",
        ),
        "nsoisisinterfacestate": ("IS-IS interface", ("interface", "isis_interface"), _iface, _isis_iface_detail),
        "nsoisisinstancestate": ("IS-IS", (), lambda r: r.process_tag or "instance", lambda r: r.net or ""),
        "nsoospfinterfacestate": ("OSPF interface", ("interface__ospf_interfaces__area",), _iface, _ospf_iface_detail),
        "nsoospfinstancestate": ("OSPF", (), lambda r: f"process {r.process_id}", lambda r: r.router_id or ""),
        "nsobgprouterstate": (
            "BGP router",
            ("bgp_router",),
            lambda r: f"AS {r.asn_str}",
            lambda r: str(r.bgp_router.router_id or "") if r.bgp_router_id else "",
        ),
        "nsobgppeerstate": (
            "BGP peer",
            ("bgp_peer__remote_as",),
            lambda r: r.peer_address_str or "",
            lambda r: _bgp_peer_preview_detail(r, bgp_observations),
        ),
        "nsoroutepolicystate": ("Route policy", (), lambda r: r.object_name or "", lambda r: r.family or ""),
        "nsoredistributionstate": (
            "Redistribution",
            (),
            lambda r: f"{r.source_protocol} → {r.dest_protocol}",
            lambda r: r.route_map or "",
        ),
        "nsosnmpcommunitystate": ("SNMP community", (), lambda r: "community", lambda r: r.access or ""),
        "nsosnmpv3userstate": ("SNMP v3 user", (), lambda r: r.username or "user", lambda r: ""),
        "nsosnmphoststate": (
            "SNMP host",
            (),
            lambda r: r.address or "",
            lambda r: f"v{r.version}" if r.version else "",
        ),
        "nsosnmpsysteminfostate": ("SNMP system", (), lambda r: "system-info", lambda r: ""),
        "nsologginghoststate": ("Logging host", (), lambda r: r.address or "", lambda r: r.severity or ""),
        "nsologginglevelstate": (
            "Logging levels",
            (),
            lambda r: "local-levels",
            lambda r: ", ".join(f"{f.split('_')[0]}={v}" for f, v in r.set_severities().items()),
        ),
        "nsol2sapstate": ("L2 SAP", (), lambda r: r.sap_id or "", lambda r: r.service_name or ""),
        "nsointerfaceipstate": ("Interface IP", ("interface",), _iface, lambda r: _join_props([r.address, r.vrf])),
        "nsointerfacemtustate": (
            "Interface MTU",
            ("interface",),
            _iface,
            lambda r: _join_props(
                [f"{key} {getattr(r, key)}" for key in ("l2_mtu", "ip_mtu", "mpls_mtu") if getattr(r, key) is not None]
            ),
        ),
        "nsolacpmemberstate": (
            "LACP member",
            ("interface",),
            _iface,
            lambda r: _join_props([r.mode, f"priority {r.port_priority}" if r.port_priority is not None else ""]),
        ),
        "nsoisisflexalgostate": (
            "IS-IS Flex-Algo",
            (),
            lambda r: f"{r.process_tag} / {r.algo_id}",
            lambda r: r.metric_type or "",
        ),
    }

    from .delivery import delivery_keys
    from .refusal_display import project_rows, row_projection
    from .refusal_registry import OVERLAYS

    routing_changes = []
    for spec in OVERLAYS.values():
        model = spec.model
        if model is NSOInterfaceState:
            continue
        label, relations, item_fn, detail_fn = preview_formatters[model._meta.model_name]
        # Include pending owners and unresolved executions in the confirmation count.
        rows = model.objects.filter(**{spec.device_lookup: device_pk})
        if relations:  # select_related() without arguments follows every non-null FK
            rows = rows.select_related(*relations)
        for r in project_rows(rows):
            projected = row_projection(r)
            if not projected["pending"]:
                continue
            key = r.dest_protocol if len(spec.delivery_keys) > 1 else spec.delivery_keys[0]
            # A read can store a destination protocol that has no delivery key.
            entry = delivery_keys().get(key)
            scope_val = key if entry is not None and entry.in_protocol else None
            # Show the age of staged intent and whether it has ever been applied.
            accepted_at = getattr(r, "accepted_at", None)
            staged_days = int((timezone.now() - accepted_at).days) if accepted_at else None
            routing_changes.append(
                {
                    **projected,
                    "model": r._meta.model_name,
                    "pk": r.pk,
                    "category": label,
                    "item": item_fn(r),
                    "detail": detail_fn(r),
                    "status": r.status,
                    "scope": scope_val,
                    "staged_days": staged_days,
                    "never_applied": getattr(r, "last_apply_at", None) is None,
                }
            )
    return routing_changes


class NSOApplyPreviewView(AuthorizedView):
    """Prepare manual admission by POST; read the stored executable head by GET."""

    policy = {
        "get": EndpointPolicy(DeviceRead("device_pk"), "read"),
        "post": EndpointPolicy(Management("change", "device_pk", by="device", device_view=True), "adapter_action"),
    }

    def post(self, request, device_pk):
        """Prepare receipts once and return the adapter's complete admission verdict."""
        from . import adapter_client as client
        from .apply_preflight import preflight_message, stream_verdicts
        from .apply_state import IntentChangedDuringPreparation
        from .durable_capture import record_preflight
        from .models import NSOApplyAttempt
        from .refusal_display import attributed_projection

        management = self.target.management
        if management.adapter_device_id is None:
            return JsonResponse(
                {"status": "error", "message": "Device is not yet onboarded to the adapter."}, status=409
            )
        try:
            prepared, selected = _prepare_apply(management)
            preflight = client.apply_preflight(management.adapter_device_id, selected)
            attempt = NSOApplyAttempt.objects.get(pk=prepared.attempt_id)
            try:
                record_preflight(attempt, preflight)
            except DatabaseError as exc:
                logger.warning("Apply preflight store failed for device %s: %s", management.device_id, exc)
                return JsonResponse({"status": "error", "message": _PREFLIGHT_STORE_MESSAGE}, status=409)
        except (ApplyRefused, DeploymentQuiesced) as exc:
            message = _apply_refusal_message(exc, management)
            return JsonResponse({"status": "error", "message": message}, status=409)
        except IntentChangedDuringPreparation:
            return _fresh_apply_preview_response(request, management, is_ajax=True)
        except client.AdapterError as exc:
            if exc.code == "conflict":
                return NSODeviceActionView()._incumbent_job(request, management, exc, action="apply", is_ajax=True)
            return JsonResponse({"status": "error", "message": public_error_message(exc)}, status=502)
        can_apply = preflight["status"] == "ready"
        reference = (
            signing.dumps(
                {"attempt": str(attempt.pk), "user": request.user.pk, "management": management.pk},
                salt=_APPLY_PREVIEW_SALT,
            )
            if can_apply
            else None
        )
        changes = _apply_preview_interface_changes(device_pk)
        routing_changes = _apply_preview_owner_changes(device_pk)
        projection = attributed_projection(preflight["refusals"]) if preflight["refusals"] else None
        streams = stream_verdicts(preflight)
        total = len(changes) + len(routing_changes)
        response = JsonResponse(
            {
                "auto_apply": management.auto_apply,
                "changes": changes,
                "routing_changes": routing_changes,
                "routing": len(routing_changes),
                "total": total,
                "nothing_pending": total == 0
                and can_apply
                and not any(preflight["diffs"].values())
                and all(verdict["status"] != "blocked" for verdict in streams.values()),
                "outformat": "native",
                "device_diffs": preflight["diffs"] if can_apply else {"native": "", "cli": ""},
                "device_diff": {"device_intent": preflight["diffs"]["native"]}
                if can_apply and preflight["diffs"]["native"]
                else {},
                "diff_available": can_apply,
                "preview_status": preflight["status"],
                "streams": streams,
                "baseline_refused": preflight["baseline_refused"],
                "cross_stream": preflight["cross_stream"],
                "context_disturbed": preflight["context_disturbed"],
                "admitted_selection": preflight["admitted_selection"],
                "skips": preflight["skips"],
                "refusal": projection,
                "refusal_text": projection["text"] if projection else "",
                "can_apply": can_apply,
                "apply_preview": reference,
                "message": preflight_message(preflight),
            }
        )
        response["Cache-Control"] = "no-store"
        return response

    def get(self, request, device_pk):
        """Return {auto_apply, changes:[{interface, attribute, device, netbox}], routing}."""
        from django.http import JsonResponse

        mgmt = self.target.management
        auto_apply = bool(mgmt and mgmt.auto_apply)

        changes = _apply_preview_interface_changes(device_pk)

        routing_changes = _apply_preview_owner_changes(device_pk)

        # Right panel: the diff the Apply would push (NSO dry-run, no commit).
        # outformat=cli → NSO's NED-uniform +/- tree diff (rendered via diff2html);
        # outformat=native → device syntax (CLI lines / edit-config XML). Best-effort —
        # a slow/unavailable adapter must not block the preview.
        outformat = request.GET.get("outformat", "native")
        if outformat not in ("native", "cli"):
            outformat = "native"
        device_diff = {}
        # An EMPTY diff and an UNAVAILABLE diff are both {} on the wire, but they mean
        # opposite things: "the device already matches this intent" vs "we have no idea".
        # Every consumer that reads meaning INTO emptiness (the per-row "no device change"
        # badge, the skip-the-confirm-modal gate) must therefore know which one it got.
        diff_available = False
        generation_id = None
        document_digest = None
        preview_status = "unavailable"
        preview_refusals = []
        diff_error = "preview_unavailable"
        if mgmt is not None and mgmt.adapter_device_id is not None:
            from . import adapter_client as client

            try:
                preview = client.get_apply_diff(mgmt.adapter_device_id, outformat=outformat)
                generation_id = preview["generation_id"]
                document_digest = preview["document_digest"]
                preview_status = preview["status"]
                preview_refusals = preview["refusals"]
                device_diff = preview["diffs"] if preview_status in {"ready", "refused"} else {}
                if preview_status == "ready":
                    diff_available = True
                    diff_error = None
            except client.AdapterError as exc:
                diff_error = (
                    exc.code
                    if exc.code in ("invalid_response", "nso_unreachable", "nso_timeout", "configuration_error")
                    else "preview_unavailable"
                )
                logger.debug("apply-diff unavailable for device %s", device_pk)

        # #107: the Apply button auto-proceeds (no confirm modal) only when NOTHING would
        # be committed. The itemised total alone cannot prove that: accepting an imported
        # (matching) row lands it in_sync — invisible above — yet the first Apply still
        # commits the FASTMAP service adoption. The dry-run diff is the ground truth for
        # that whole class (any registry omission included), so total==0 must be backed
        # by an EMPTY diff before the modal may be skipped. Pending rows always require
        # confirmation — an unavailable adapter (device_diff={}) proves nothing, which is
        # why the gate demands diff_available and not merely an empty dict.
        from .refusal_display import attributed_projection

        preview_projection = attributed_projection(preview_refusals) if preview_refusals else None
        total = len(changes) + len(routing_changes)
        response = JsonResponse(
            {
                "auto_apply": auto_apply,
                "changes": changes,
                "routing_changes": routing_changes,
                "routing": len(routing_changes),
                "total": total,
                "nothing_pending": total == 0 and diff_available and not device_diff,
                "outformat": outformat,
                "device_diff": device_diff,
                "diff_available": diff_available,
                "generation_id": generation_id,
                "document_digest": document_digest,
                "preview_status": preview_status,
                "refusals": preview_refusals,
                "refusal": preview_projection,
                "refusal_text": preview_projection["text"] if preview_projection else "",
                "diff_error": diff_error,
            }
        )
        response["Cache-Control"] = "no-store"
        return response


# ── IP auto-assignment operator actions ──────────────────────────────────


class NSOAutoAssignIPView(AuthorizedView):
    """Operator action: auto-assign IPs to one or more interfaces from purpose pools.

    POST body: ``interface_pks`` (comma-separated or repeated query param).
    Redirects back to the device NSO tab with a success/error flash.
    """

    policy = EndpointPolicy(Management("change", "device_pk", by="device"), "native_mutation")

    def post(self, request, device_pk):
        """Auto-assign IPs from purpose pools to the requested interfaces."""
        from dcim.models import Interface

        from .ip_autoassign import auto_assign_ip

        device = self.target.device
        pks_raw = request.POST.getlist("interface_pks")
        pks = [pk for raw in pks_raw for value in raw.split(",") if (pk := parse_object_id(value.strip())) is not None]

        if not pks:
            messages.warning(request, "No interfaces selected for IP auto-assignment.")
            return redirect(_device_nso_tab_url(device.pk))

        interfaces = self.target.selected(Interface.objects.filter(device=device), pks)
        allocated_total, skipped_total, error_total = 0, 0, 0

        for iface in interfaces:
            try:
                with transaction.atomic():
                    result = auto_assign_ip(iface)
            except (ValidationError, DatabaseError, ObjectDoesNotExist):
                logger.exception("IP allocation failed for interface %s", iface.pk)
                error_total += 1
                messages.warning(request, f"{iface.name}: IP allocation failed. See the server log.")
                continue
            allocated_total += len(result["allocated"])
            skipped_total += len(result["skipped"])
            error_total += len(result["errors"])
            for entry in result["errors"]:
                messages.warning(
                    request,
                    f"{iface.name} ({entry.get('family', '')}): {entry['reason']}",
                )

        if allocated_total:
            messages.success(
                request,
                f"Auto-assigned {allocated_total} IP address(es) ({skipped_total} skipped, {error_total} error(s)).",
            )
        elif not error_total:
            messages.info(request, f"No IPs allocated ({skipped_total} interface(s) already have managed IPs).")

        return redirect(_device_nso_tab_url(device.pk))


class NSOProvisionLinkRoleView(AuthorizedView):
    """Operator action: provision one or more interfaces from their link roles.

    POST body: ``interface_pks`` (comma-separated or repeated). For each interface
    the resolved ``NSOLinkRole`` drives IP + description + IGP on both ends (p2p) or
    the interface (single-ended), atomically. Redirects to the device NSO tab with a
    per-interface summary flash.
    """

    policy = EndpointPolicy(Management("change", "device_pk", by="device"), "native_mutation")

    def post(self, request, device_pk):
        """Provision the requested interfaces from their assigned link roles."""
        from dcim.models import Interface

        from .link_role import provision_link_role

        device = self.target.device
        pks_raw = request.POST.getlist("interface_pks")
        pks = [pk for raw in pks_raw for value in raw.split(",") if (pk := parse_object_id(value.strip())) is not None]

        if not pks:
            messages.warning(request, "No interfaces selected for link-role provisioning.")
            return redirect(_device_nso_tab_url(device.pk))

        provisioned, skipped, rolled_back = 0, 0, 0
        covered: set[int] = set()  # ends already provisioned this batch (p2p link dedup)
        for iface in self.target.selected(Interface.objects.filter(device=device), pks):
            if iface.pk in covered:
                continue  # far end of a link already provisioned from the other side
            try:
                with transaction.atomic():
                    summary = provision_link_role(iface)
            except (ValidationError, DatabaseError, ObjectDoesNotExist):
                logger.exception("Link-role provisioning failed for interface %s", iface.pk)
                rolled_back += 1
                messages.warning(request, f"{iface.name}: Link-role provisioning failed. See the server log.")
                continue
            covered.update(summary.get("ends", []))
            if summary["provisioned"]:
                provisioned += 1
            elif summary["rolled_back"]:
                rolled_back += 1
                for err in summary["errors"]:
                    messages.warning(request, f"{iface.name}: {err.get('reason', 'provisioning error')}")
            elif summary["skipped"]:
                skipped += 1
                messages.info(request, f"{iface.name}: {summary['skipped']}")

        if provisioned:
            messages.success(
                request,
                f"Provisioned {provisioned} interface(s) from link roles "
                f"({skipped} skipped, {rolled_back} rolled back).",
            )
        elif rolled_back:
            messages.error(request, f"Link-role provisioning rolled back for {rolled_back} interface(s).")

        return redirect(_device_nso_tab_url(device.pk))


# ── Routing state accept views (Track A) ──────────────────────────────────────


def _owned_native_gap(state, user, covered):
    """Return whether an owned overlay's native row is missing or apart from it; its Accept materializes it.

    *covered* is the redistribution admission of the row's management (None for another overlay).
    """
    from netbox_routing.models import BFDInterface

    from .status_machine import is_owned

    if not is_owned(state.status):
        return False
    if isinstance(state, NSOBFDInterfaceState):
        return not BFDInterface.objects.filter(interface_id=state.interface_id).exists()
    if isinstance(state, NSOISISInterfaceState):
        native = state.isis_interface
        return native is not None and native.instance.process_tag != state.process_tag
    if isinstance(state, NSORedistributionState):
        if state.redistribution_id is not None:
            return False
        from .redistribution_reconciler import _resolve_redist_destination

        return _resolve_redist_destination(
            state.management.device, state.dest_protocol, state.dest_ref
        ) is not None and not _redistribution_materialization_blocker(state, user, covered)
    return False


def _accept_policy(model, *permissions):
    """Return the policy of a per-row Accept: change authority on the row's management."""
    return EndpointPolicy(OverlayRow(model, "change"), "native_mutation", permissions=permissions)


class RoutingStateAcceptMixin(AuthorizedView, abstract=True):
    """Accept one routing row through an exact renderer mutation plan."""

    # Extra columns _arm_accept() writes, saved in the same UPDATE as the status.
    accept_extra_fields: tuple[str, ...] = ()

    def _arm_accept(self, state) -> None:
        """Set family-specific state on *state* before the accepted row is saved."""

    def _accept_blocker(self, state) -> str:
        """Return why *state* cannot become owned, or an empty string."""
        return ""

    def _native_writes(self, candidate):
        """Plan the native rows that carry the accepted row's intent.

        Return (native saves, native operations, overlay fields, overlay references).
        """
        return (), (), (), ()

    def _validate_accept(self, states):
        """Check family coverage again after the writer acquires its locks."""

    def post(self, request, pk):  # noqa: D102
        import copy

        from .renderer_writer import RendererMutationPlan, planned_save, renderer_mirror_writes, renderer_writes

        state = self.target.primary
        if blocker := self._accept_blocker(state):
            messages.error(request, f"Cannot accept {state}: {blocker}")
            return redirect(_device_nso_tab_url(state.management.device_id))
        candidate = copy.copy(state)
        # Matching (imported/in_sync) → nothing to apply → in_sync; differing → accepted.
        candidate.status = _status_after_accept(state.status)
        # First acceptance only — staged_days measures waiting time since the operator
        # FIRST took ownership, so a re-accept must not reset it (#107 staleness badge).
        if candidate.accepted_at is None:
            candidate.accepted_at = timezone.now()
        self._arm_accept(candidate)
        native_saves, native_operations, native_fields, references = self._native_writes(candidate)
        fields = ("status", "accepted_at", *self.accept_extra_fields, *native_fields)
        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("accept"),
            saves=(*native_saves, planned_save(candidate, update_fields=fields, references=references)),
            planned_at=candidate.accepted_at,
            validate_after_acquire=lambda: self._validate_accept((state,)),
        )
        mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
        with mutation as writer:
            for instance, update_fields, force_insert in native_operations:
                writer.save(instance, update_fields=update_fields, force_insert=force_insert)
            writer.save(candidate, update_fields=fields)
        messages.success(request, f"Accepted routing state {candidate.pk}.")
        return redirect(_device_nso_tab_url(candidate.management.device_id))


class NSOL2SapStateAcceptView(AuthorizedView):
    """Accept one Nokia L2 SAP — mark owned (accepted_at) so NetBox is the source of truth.

    The exact writer saves the accepted row, finalizes its fingerprint, and lets the
    writer-gated signal schedule the device's complete L2 SAP intent snapshot.
    """

    policy = _accept_policy(NSOL2SapState)

    def post(self, request, pk):  # noqa: D102
        import copy

        from .renderer_writer import RendererMutationPlan, planned_save, renderer_mirror_writes, renderer_writes

        state = self.target.primary
        if state.service_type not in ("epipe", "vpls"):
            messages.error(
                request,
                f"Cannot accept {state.service_type or 'unknown'} L2 service {state.service_name}: "
                "the current writer supports only epipe and vpls SAPs.",
            )
            return redirect(_device_nso_tab_url(state.management.device_id))
        candidate = copy.copy(state)
        candidate.status = _status_after_accept(candidate.status)
        if candidate.accepted_at is None:
            candidate.accepted_at = timezone.now()
        fields = ("status", "accepted_at")
        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("accept"), saves=(planned_save(candidate, update_fields=fields),)
        )
        mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
        with mutation as writer:
            writer.save(candidate, update_fields=fields)
        messages.success(request, f"Accepted L2 SAP {state.service_name}:{state.sap_id}.")
        return redirect(_device_nso_tab_url(state.management.device_id))


class NSOLACPBundleStateAcceptView(AuthorizedView):
    """Accept one LACP bundle (and its member rows) — mark owned so NetBox is the source of truth.

    Accept only marks the rows owned; the device commit is deferred to the single
    device Apply (one flow, like every other scope). In auto-apply mode the
    post_save signal still commits immediately (lag-reconciler write path).
    """

    policy = _accept_policy(NSOLACPBundleState)

    def post(self, request, pk):  # noqa: D102
        import copy

        from .intent_state import IntentMutationProtocolError, reconcile_family_footprint
        from .lacp_topology import acquisition_validator, member_states
        from .renderer_writer import (
            RendererMutationPlan,
            planned_save,
            renderer_mirror_writes,
            renderer_writes,
        )

        for attempt in range(2):
            try:
                state = self.target.reload()
                validate = acquisition_validator(state)
                now = timezone.now()
                candidates = []
                originals = {}
                for member in member_states(state):
                    originals[(member._meta.label_lower, member.pk)] = member
                    candidate = copy.copy(member)
                    candidate.status = _status_after_accept(member.status)
                    if candidate.accepted_at is None:
                        candidate.accepted_at = now
                    candidates.append(candidate)
                bundle_candidate = copy.copy(state)
                bundle_candidate.status = _status_after_accept(state.status)
                if bundle_candidate.accepted_at is None:
                    bundle_candidate.accepted_at = now
                candidates.append(bundle_candidate)
                originals[(state._meta.label_lower, state.pk)] = state
                plan = RendererMutationPlan.build(
                    grant=OwnershipGrant("accept"),
                    saves=(
                        planned_save(
                            candidate,
                            update_fields=("status", "accepted_at"),
                            expected_before=originals[(candidate._meta.label_lower, candidate.pk)],
                        )
                        for candidate in candidates
                    ),
                    planned_at=now,
                    validate_after_acquire=validate,
                    additional_footprints=(reconcile_family_footprint(state.management.device_id, ("lacp",)),),
                )
                mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
                with mutation as writer:
                    for candidate in candidates:
                        writer.save(candidate, update_fields=("status", "accepted_at"))
            except OwnershipNotQualified:
                raise
            except IntentMutationProtocolError:
                if attempt == 0:
                    continue
                messages.error(request, "The LACP bundle changed. Refresh the page and try again.")
                return redirect(_device_nso_tab_url(state.management.device_id))
            break
        messages.success(request, f"Accepted LACP bundle {state.interface.name}.")
        return redirect(_device_nso_tab_url(state.management.device_id))


def _switchport_accept_plan(state):
    """Freeze the native, overlay, and tagged-VLAN writes for one switchport accept."""
    import copy

    from .renderer_writer import RendererMutationPlan, planned_m2m_set, planned_save

    now = timezone.now()
    tagged = tuple(state.tagged_vlans.order_by("pk"))
    interface = copy.copy(state.interface)
    interface.mode = state.mode or ""
    interface.untagged_vlan = state.untagged_vlan
    candidate = copy.copy(state)
    candidate.status = _status_after_accept(state.status)
    # staged_days measures the wait since FIRST acceptance; a re-accept must not reset it.
    if candidate.accepted_at is None:
        candidate.accepted_at = now
    plan = RendererMutationPlan.build(
        grant=OwnershipGrant("accept"),
        saves=(
            planned_save(interface, update_fields=("mode", "untagged_vlan")),
            planned_save(candidate, update_fields=("status", "accepted_at")),
        ),
        m2m_writes=(planned_m2m_set(interface, "tagged_vlans", tagged),),
        planned_at=now,
    )
    return plan, interface, candidate, tagged


class NSOSwitchportStateAcceptView(AuthorizedView):
    """Accept one L2 switchport: native-write the observed mode/VLANs + mark owned.

    Writes the NSO-observed mode/VLANs onto the native NetBox interface (NetBox
    becomes the source of truth). The device commit is deferred to the single
    device Apply (one flow); in auto-apply mode the post_save signal commits
    immediately (switchport-reconciler).
    """

    policy = _accept_policy(NSOSwitchportState)

    def post(self, request, pk):  # noqa: D102
        from .intent_state import IntentMutationProtocolError
        from .renderer_writer import renderer_mirror_writes, renderer_writes

        for _attempt in range(2):
            state = self.target.reload()
            if state.management.device_id != state.interface.device_id:
                continue
            plan, interface, candidate, tagged = _switchport_accept_plan(state)
            mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
            try:
                with mutation as writer:
                    writer.save(interface, update_fields=("mode", "untagged_vlan"))
                    writer.save(candidate, update_fields=("status", "accepted_at"))
                    writer.m2m_set(interface, "tagged_vlans", tagged)
            except OwnershipNotQualified:
                raise
            except IntentMutationProtocolError:
                continue
            state = candidate
            break
        else:
            messages.error(request, "The switchport changed. Refresh the page and try again.")
            return redirect(_device_nso_tab_url(state.management.device_id))
        messages.success(request, f"Accepted switchport {state.interface.name}.")
        return redirect(_device_nso_tab_url(state.management.device_id))


def _editable_native_ip(state, vrf_obj):
    """Return the native IP backing *state*, or one safe unassigned candidate.

    A matching object assigned elsewhere is intentionally not editable through this
    state: it remains a conflict link for inspection, and the operator may instead
    enter a free address for this interface.
    """
    from dcim.models import Interface
    from django.contrib.contenttypes.models import ContentType
    from ipam.models import IPAddress

    interface_type_id = ContentType.objects.get_for_model(Interface).pk
    matches = list(IPAddress.objects.filter(address=state.address, vrf=vrf_obj))
    own = next(
        (
            ip_obj
            for ip_obj in matches
            if ip_obj.assigned_object_type_id == interface_type_id and ip_obj.assigned_object_id == state.interface_id
        ),
        None,
    )
    if own is not None:
        return own
    unassigned = [ip_obj for ip_obj in matches if ip_obj.assigned_object_id is None]
    return unassigned[0] if len(unassigned) == 1 else None


def _peer_ip_state_for_edit(state):
    """Resolve the unambiguous IP state on *state*'s cable peer, if any."""
    from .derived_intent import find_peer
    from .models import NSOInterfaceIPState

    if state.interface.cable_id is None:
        return None
    peer = find_peer(state.interface)
    if peer is None:
        return None
    candidates = list(
        NSOInterfaceIPState.objects.filter(interface=peer)
        .select_related("interface", "interface__device")
        .order_by("address")
    )
    return _matching_peer_ip_state(state, candidates)


def _prepare_ip_update(state, field, raw):
    """Normalize one submitted address and resolve its VRF/native object."""
    from ipaddress import ip_interface

    from ipam.models import VRF

    value = (raw or "").strip()
    if not value:
        return None, "Enter an IP address with a prefix length."
    try:
        parsed = ip_interface(value)
    except ValueError:
        return None, "Enter a valid IPv4 or IPv6 address with a prefix length."
    if "/" not in value:
        return None, "Include the prefix length (for example, /31 or /128)."
    vrf_obj = VRF.objects.filter(name=state.vrf).first() if state.vrf else None
    if state.vrf and vrf_obj is None:
        return None, f"VRF '{state.vrf}' does not exist in NetBox."
    return {
        "field": field,
        "state": state,
        "address": str(parsed),
        "host": str(parsed.ip),
        "family": "ipv6" if parsed.version == 6 else "ipv4",
        "vrf": vrf_obj,
        "native": _editable_native_ip(state, vrf_obj),
    }, None


def _ip_update_collision_errors(updates):
    """Return field errors for an IP/state host collision in the same VRF."""
    from ipaddress import ip_interface

    from ipam.models import IPAddress

    errors = {}
    for update in updates:
        native = update["native"]
        clash = IPAddress.objects.filter(address__net_host=update["host"], vrf=update["vrf"])
        if native is not None:
            clash = clash.exclude(pk=native.pk)
        if clash.exists():
            errors[update["field"]] = [
                f"IP address {update['host']} already exists in this VRF; choose an unused address."
            ]
            continue
        state = update["state"]
        siblings = state.__class__.objects.filter(interface=state.interface, vrf=state.vrf).exclude(pk=state.pk)
        for sibling in siblings:
            try:
                same_host = str(ip_interface(sibling.address).ip) == update["host"]
            except ValueError:
                same_host = False
            if same_host:
                errors[update["field"]] = [
                    f"IP address {update['host']} is already tracked on this interface; choose an unused address."
                ]
                break

    if len(updates) == 2 and updates[0]["vrf"] == updates[1]["vrf"] and updates[0]["host"] == updates[1]["host"]:
        errors[updates[0]["field"]] = ["The local and peer addresses must be different."]
        errors[updates[1]["field"]] = ["The local and peer addresses must be different."]
    return errors


def _ip_edit_affected_management_ids(updates):
    """Include IP owners and BGP consumers whose content reads the changed addresses."""
    from ipaddress import ip_interface

    from .intent_state import footprint_for_instance

    devices = set()
    for update in updates:
        native = update["native"]
        if native is not None and update["host"] != str(ip_interface(str(native.address)).ip):
            devices.update(device_id for device_id, _scope in footprint_for_instance(native).revision_keys)
    return NSODeviceManagement.objects.filter(device_id__in=devices).values_list("pk", flat=True)


def _ip_edit_plan_and_operations(updates, planned_at):
    """Freeze every native and overlay write for one paired-address edit."""
    from ipam.models import IPAddress

    from .renderer_writer import RendererMutationPlan, planned_save

    saves = []
    native_operations = []
    state_candidates = {}
    state_fields = {}
    state_order = []
    update_ids = {update["state"].pk for update in updates}

    for update in updates:
        state = update["state"]
        changed = update["address"] != state.address
        candidate = state_candidates.setdefault(state.pk, copy.copy(state))
        if state.pk not in state_order:
            state_order.append(state.pk)
        fields = state_fields.setdefault(state.pk, set())
        candidate.address = update["address"]
        candidate.family = update["family"]
        candidate.status = "accepted" if changed else _status_after_accept(state.status)
        candidate.accepted_at = planned_at
        fields.update(("address", "family", "status", "accepted_at"))
        if changed and state.auto_assigned:
            candidate.auto_assigned = False
            candidate.source_pool = None
            candidate.peer_state = None
            fields.update(("auto_assigned", "source_pool", "peer_state"))
            if state.peer_state_id and state.peer_state_id not in update_ids:
                inverse = state.__class__.objects.filter(pk=state.peer_state_id, peer_state_id=state.pk).first()
                if inverse is not None:
                    inverse_candidate = state_candidates.setdefault(inverse.pk, copy.copy(inverse))
                    inverse_candidate.peer_state = None
                    state_fields.setdefault(inverse.pk, set()).add("peer_state")
                    if inverse.pk not in state_order:
                        state_order.append(inverse.pk)
        candidate.full_clean()

        current_native = update["native"]
        native = copy.copy(current_native) if current_native is not None else IPAddress(status="active")
        native.address = update["address"]
        native.vrf = update["vrf"]
        native.assigned_object = state.interface
        native.full_clean()
        created = current_native is None
        saves.append(
            planned_save(
                native,
                force_insert=created,
                natural_key=("address", "vrf"),
            )
        )
        native_operations.append((native, created))

    state_operations = []
    for state_id in state_order:
        candidate = state_candidates[state_id]
        fields = tuple(sorted(state_fields[state_id]))
        saves.append(planned_save(candidate, update_fields=fields))
        state_operations.append((candidate, fields))
    return (
        RendererMutationPlan.build(grant=OwnershipGrant("operator_edit"), saves=saves, planned_at=planned_at),
        native_operations,
        state_operations,
    )


def _authorize_planned_states(state_operations, user):
    """Authorize every overlay row a plan writes (a cleared inverse peer included) for change."""
    from .request_authorization import authorize_related_row

    for candidate, _fields in state_operations:
        authorize_related_row(candidate, user, "change")


class NSOInterfaceIPStateEditView(AuthorizedView):
    """Edit/materialize an interface IP from the merged grid, optionally with its peer.

    The local address is always updated. ``peer_address`` is opt-in: the popover
    prefills it for context, but an unchanged/blank value leaves the far end alone.
    Both requested updates validate before writing and commit atomically.
    """

    policy = EndpointPolicy(OverlayRow(NSOInterfaceIPState, "change"), "native_mutation")

    def post(self, request, pk):
        """Validate, atomically write native IPAM + overlays, then push owned intent."""
        from django.core.exceptions import ValidationError
        from django.db import IntegrityError

        from .intent_state import RendererTargetsChanged
        from .renderer_writer import IntentPlanStaleError, renderer_mirror_writes, renderer_writes
        from .request_authorization import authorize_related_row
        from .signals import _schedule_intent_push, suppress_intent_push

        state = self.target.primary
        local, error = _prepare_ip_update(state, "address", request.POST.get("address"))
        if error:
            return JsonResponse({"status": "error", "errors": {"address": [error]}}, status=400)

        updates = [local]
        peer_raw = (request.POST.get("peer_address") or "").strip()
        if peer_raw:
            peer_state = _peer_ip_state_for_edit(state)
            if peer_state is None:
                return JsonResponse(
                    {
                        "status": "error",
                        "errors": {"peer_address": ["No unambiguous IP address exists on the cable peer."]},
                    },
                    status=400,
                )
            peer, error = _prepare_ip_update(peer_state, "peer_address", peer_raw)
            if error:
                return JsonResponse({"status": "error", "errors": {"peer_address": [error]}}, status=400)
            if peer["address"] != peer_state.address:
                # A written cable peer is a second target: it must allow the change too.
                authorize_related_row(peer_state, request.user, "change")
                updates.append(peer)

        errors = _ip_update_collision_errors(updates)
        if errors:
            return JsonResponse({"status": "error", "errors": errors}, status=400)

        for update in updates:
            permission = "ipam.change_ipaddress" if update["native"] is not None else "ipam.add_ipaddress"
            if not request.user.has_perm(permission):
                raise PermissionDenied

        operation = shared_operation(lambda: _ip_edit_affected_management_ids(updates))
        try:
            plan, native_operations, state_operations = _ip_edit_plan_and_operations(updates, timezone.now())
            _authorize_planned_states(state_operations, request.user)
            mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
            with mutation as writer, operation:
                with suppress_intent_push():
                    for native, created in native_operations:
                        writer.save(native, force_insert=created)
                    for candidate, update_fields in state_operations:
                        writer.save(candidate, update_fields=update_fields)
                device_ids = {update["state"].interface.device_id for update in updates}
                for mgmt in NSODeviceManagement.objects.filter(device_id__in=device_ids):
                    _schedule_intent_push((mgmt.device_id, "ip"))
        except (IntentPlanStaleError, RendererTargetsChanged):
            return JsonResponse(
                {"status": "error", "errors": {"address": ["The address assignment changed. Refresh and retry."]}},
                status=400,
            )
        except (ValidationError, IntegrityError) as exc:
            messages_list = getattr(exc, "messages", None) or ["The address conflicts with an existing object."]
            return JsonResponse(
                {"status": "error", "errors": {updates[-1]["field"]: [str(message) for message in messages_list]}},
                status=400,
            )

        return JsonResponse(
            {
                "status": "ok",
                "message": f"Updated {len(updates)} interface address{'es' if len(updates) != 1 else ''}.",
            }
        )


class NSOInterfaceIPStateAcceptView(AuthorizedView):
    """Accept one interface IP as NetBox intent. NetBox IPAM does not change.

    The status machine's accept event takes ownership; Apply delivers the address.
    Sync from NSO is the verb that corrects NetBox to the device.
    """

    policy = _accept_policy(NSOInterfaceIPState)

    def post(self, request, pk):  # noqa: D102
        from . import status_machine as sm
        from .renderer_writer import RendererMutationPlan, planned_save, renderer_mirror_writes, renderer_writes

        state = self.target.primary
        device_id = state.interface.device_id
        if not sm.can(sm.ACCEPT, state.status):
            messages.error(
                request, f"Cannot accept {state.address} on {state.interface.name} from status {state.status}."
            )
            return redirect(_device_nso_tab_url(device_id))
        candidate = copy.copy(state)
        candidate.status = sm.advance(state.status, sm.ACCEPT)
        if candidate.accepted_at is None:
            candidate.accepted_at = timezone.now()
        fields = ("status", "accepted_at")
        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("accept"),
            saves=(planned_save(candidate, update_fields=fields),),
            planned_at=candidate.accepted_at,
        )
        mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
        with mutation as writer:
            writer.save(candidate, update_fields=fields)
        messages.success(request, f"Accepted {candidate.address} on {state.interface.name} as NetBox intent.")
        return redirect(_device_nso_tab_url(device_id))


class NSOStaticRouteStateAcceptView(RoutingStateAcceptMixin):
    """Accept one static route — and re-arm its generation even when nothing changed.

    A re-accept saves no native object, so no content transition can see it, yet it is a
    fresh statement of intent: without a new generation the result of the apply the
    operator is re-accepting away would still name this row and could settle it.
    """

    policy = _accept_policy(NSOStaticRouteState)
    accept_extra_fields = _STATIC_ROUTE_ARMED_FIELDS

    def _arm_accept(self, state):  # noqa: D102
        from .signals import _arm_static_route_generation

        _arm_static_route_generation(state)


def _isis_interface_native_writes(candidate):
    """Plan the repoint of an IS-IS interface to the accepted process, creating that process when missing."""
    from netbox_routing.models import ISISInstance

    from .renderer_writer import planned_save

    native = candidate.isis_interface
    # An empty process tag names the untagged process.
    if native is None or native.instance.process_tag == candidate.process_tag:
        return (), (), (), ()
    device = candidate.interface.device
    instance = operator_lookup(ISISInstance, device=device, process_tag=candidate.process_tag, create_if_missing=True)
    saves = []
    operations = []
    references = ()
    if instance is None:
        instance = ISISInstance(device=device, process_tag=candidate.process_tag)
        saves.append(planned_save(instance, force_insert=True, natural_key=("device", "process_tag")))
        operations.append((instance, None, True))
        references = (("instance", instance),)
    repointed = copy.copy(native)
    repointed.instance = instance
    saves.append(planned_save(repointed, update_fields=("instance",), references=references))
    operations.append((repointed, ("instance",), False))
    return saves, operations, (), ()


class NSOISISInterfaceStateAcceptView(RoutingStateAcceptMixin):
    """Accept one IS-IS interface; its native interface moves to the accepted process."""

    policy = _accept_policy(NSOISISInterfaceState)

    def _native_writes(self, candidate):  # noqa: D102
        return _isis_interface_native_writes(candidate)


class NSOISISInstanceStateAcceptView(RoutingStateAcceptMixin):  # noqa: D101
    policy = _accept_policy(NSOISISInstanceState)


class NSOBGPRouterStateAcceptView(RoutingStateAcceptMixin):
    policy = _accept_policy(NSOBGPRouterState, "netbox_routing.change_bgprouter")

    def _arm_accept(self, state):
        """Require a qualified matching read to confirm router intent after Accept."""
        state.status = "accepted"

    def _accept_blocker(self, state):
        errors = _bgp_router_errors(state)
        return " ".join(message for values in errors.values() for message in values)

    def post(self, request, pk):
        if not _can_change_bgp_router(request.user, self.target.primary):
            raise PermissionDenied
        return super().post(request, pk)


class NSOBGPPeerStateAcceptView(RoutingStateAcceptMixin):  # noqa: D101
    policy = _accept_policy(NSOBGPPeerState)

    def _arm_accept(self, state):
        """Require a qualified matching read to confirm peer intent after Accept."""
        state.status = "accepted"

    def _accept_blocker(self, state):
        return "the state has no linked NetBox BGP peer." if state.bgp_peer_id is None else ""


class NSOBGPPeerTemplateStateAcceptView(AuthorizedView):
    """Accept one BGP peer-group template — take ownership (no device apply path).

    Peer-group templates have no apply path, so accepting just marks the row owned
    (status + accepted_at). The 3-way reconcile already preserves the operator edit;
    accepting acknowledges the drift so it stops showing as un-owned.
    """

    policy = _accept_policy(NSOBGPPeerTemplateState)

    def post(self, request, pk):  # noqa: D102
        import copy

        from .renderer_writer import RendererMutationPlan, planned_save, renderer_mirror_writes

        state = self.target.primary
        candidate = copy.copy(state)
        candidate.status = _status_after_accept(candidate.status)
        candidate.accepted_at = timezone.now()
        fields = ("status", "accepted_at")
        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("accept"),
            saves=(planned_save(candidate, update_fields=fields),),
            planned_at=candidate.accepted_at,
        )
        with renderer_mirror_writes(plan) as writer:
            writer.save(candidate, update_fields=fields)
        messages.success(request, f"Accepted BGP peer-group template {state.template_name}.")
        return redirect(_device_nso_tab_url(state.management.device_id))


def _warn_route_policy_cascade(request, route_map_name, device_name, cascade):
    """Report referenced policy objects that acquisition could not own silently."""
    if cascade is None:
        return
    if cascade.drifted:
        refs = ", ".join(f"{family.replace('_', ' ')} {name}" for family, name in cascade.drifted)
        messages.warning(
            request,
            f"Route-map {route_map_name} references {len(cascade.drifted)} object(s) that differ on "
            f"{device_name}; left as-is (not overwritten). Resolve their drift before they ship: {refs}.",
        )
    if cascade.cross_device:
        refs = ", ".join(
            f"{family.replace('_', ' ')} {name} (from {source})" for family, name, source in cascade.cross_device
        )
        messages.warning(
            request,
            f"Route-map {route_map_name} references {len(cascade.cross_device)} shared object(s) whose "
            f"NetBox version was sourced from another device. Applying here pushes that version onto "
            f"{device_name}: {refs}.",
        )


class NSORoutePolicyStateAcceptView(RoutingStateAcceptMixin):
    """Per-row accept for a route-policy object.

    Owns it, and cascades ownership to a route-map's referenced prefix-lists /
    community-lists / as-paths so they're pushed too.
    """

    policy = _accept_policy(NSORoutePolicyState)

    def post(self, request, pk):  # noqa: D102
        import copy

        from .renderer_writer import renderer_mirror_writes, renderer_writes
        from .signals import _route_policy_acquisition_plan

        state = self.target.primary
        candidate = copy.copy(state)
        candidate.status = _status_after_accept(candidate.status)
        if candidate.accepted_at is None:
            candidate.accepted_at = timezone.now()
        fields = ("status", "accepted_at")
        route_maps = (
            (candidate.assigned_object,) if candidate.family == "route_map" and candidate.assigned_object else ()
        )
        plan, operations, cascade = _route_policy_acquisition_plan(
            candidate.management,
            grant=OwnershipGrant("accept"),
            primary_operations=((candidate, fields, False),),
            route_maps=route_maps,
        )
        mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
        with mutation as writer:
            for operation, update_fields, created in operations:
                writer.save(operation, update_fields=update_fields, force_insert=created)
        _warn_route_policy_cascade(
            request,
            candidate.object_name,
            candidate.management.device.name,
            cascade,
        )
        messages.success(request, f"Accepted routing state {candidate.pk}.")
        return redirect(_device_nso_tab_url(state.management.device_id))


# ── Shared-object versions + re-point (universal: route-policy now, ACL later) ──


class SharedObjectVersionsMixin(AuthorizedView, abstract=True):
    """Show every device's captured version of one globally-deduped named object.

    Globally-deduped objects (a route-map / community-list / … shared by name across
    devices) hold ONE device's content in NetBox while every device keeps its own
    captured version.  This lists all of them — which device is the materialized owner,
    which match it, which diverge — so an operator can pick which version NetBox should
    mirror.  Family-agnostic: an ACL overlay subclasses this with its own ``model_class``.
    """

    model_class = None
    materialize_url_name = ""
    template_name = "netbox_nso_plugin/shared_object_versions.html"

    def get(self, request, pk):  # noqa: D102
        from . import shared_object_ownership as ownership

        state = self.target.primary
        # Versions of managements the user may not view are left out of the list and its verdicts.
        visible = set(
            NSODeviceManagement.objects.restrict(request.user, "view")
            .filter(device__in=Device.objects.restrict(request.user, "view"))
            .values_list("pk", flat=True)
        )
        items = [
            item
            for item in ownership.version_items(self.model_class, state.family, state.object_name)
            if item["row"].management_id in visible
        ]
        self.decorate_items(items, state)
        return render(
            request,
            self.template_name,
            {
                "state": state,
                "object_name": state.object_name,
                "family": state.family.replace("_", "-"),
                "items": items,
                "device": getattr(state.management, "device", None),
                "materialize_url_name": self.materialize_url_name,
                **self.extra_context(state, items),
            },
        )

    def decorate_items(self, items, state):
        """Attach per-family display detail to each version item (hook; default no-op).

        The surface is family-agnostic; route-policy overrides this to attach a structured
        route-map summary so operators compare versions without reading raw JSON.
        """

    def extra_context(self, state, items) -> dict:
        """Per-family extra template context (hook; default none).

        Route-policy adds the MASTER/LOCAL classification + the diverging-group suggestion.
        """
        return {}


class SharedObjectMaterializeMixin(AuthorizedView, abstract=True):
    """Re-point a shared object's content to a chosen device's captured version.

    Refills the NetBox object from this device's capture and flips ownership (the former
    owner becomes the conflict).  Writes only into NetBox — pushing the new content to
    other devices is a separate, explicit Accept.  Family-agnostic: the policy names the row model.
    """

    def post(self, request, pk):  # noqa: D102
        from . import shared_object_ownership as ownership

        state = self.target.primary
        try:
            ownership.rematerialize(state)
        except ValueError as exc:
            messages.error(request, f"Could not use this version: {exc}")
            return redirect(_device_nso_tab_url(state.management.device_id))
        dev = getattr(state.management, "device", None)
        messages.success(
            request,
            f"NetBox now mirrors {dev}'s version of {state.family.replace('_', '-')} “{state.object_name}”.",
        )
        return redirect(_device_nso_tab_url(state.management.device_id))


class NSORoutePolicyVersionsView(SharedObjectVersionsMixin):  # noqa: D101
    model_class = NSORoutePolicyState
    policy = EndpointPolicy(OverlayRow(NSORoutePolicyState, "view"), "read")
    materialize_url_name = "plugins:netbox_nso_plugin:routing_materialize_route_policy"

    def decorate_items(self, items, state):
        """Attach a structured route-map summary to each device version (route_map only)."""
        if state.family != "route_map":
            return
        from .route_policy_structure import summarize_route_map

        for it in items:
            row = it.get("row")
            it["route_map"] = summarize_route_map(getattr(row, "captured", None)) if it.get("has_capture") else None

    def extra_context(self, state, items) -> dict:
        """MASTER/LOCAL classification + the heuristic 'diverging → suggest LOCAL' verdict.

        ``mode`` defaults MASTER (absence of a NSORoutePolicyObjectClass row); ``diverging`` is
        computed live from the per-device versions, and ``suggest_local`` flags a diverging
        MASTER group so the operator can mark it per-device in one click (never auto-applied).
        """
        from .models import NSORoutePolicyObjectClass

        row = NSORoutePolicyObjectClass.objects.filter(family=state.family, object_name=state.object_name).first()
        mode = row.mode if row else "master"
        diverging = any(it.get("comparable") and not it.get("matches_owner") and not it.get("is_owner") for it in items)
        return {
            "mode": mode,
            "diverging": diverging,
            "suggest_local": mode == "master" and diverging,
            "classify_url_name": "plugins:netbox_nso_plugin:routing_classify_route_policy",
        }


class NSORoutePolicyClassifyView(AuthorizedView):
    """Classify a route-policy object group MASTER (shared, dedup) or LOCAL (per-device).

    POST ``mode=local`` clears the false drift of a group that legitimately differs per device
    (each device keeps its own version, NSO tab only); ``mode=master`` re-materializes a shared
    owner. Re-processes the stored captures immediately (no device read). Gated on the same
    change permission as the other route-policy actions.
    """

    policy = _accept_policy(NSORoutePolicyState)

    def post(self, request, pk):  # noqa: D102
        from .route_policy_reconciler import set_classification

        state = self.target.primary
        mode = request.POST.get("mode")
        if mode not in ("master", "local"):
            messages.error(request, "Invalid classification.")
            return redirect("plugins:netbox_nso_plugin:routing_route_policy_versions", pk=pk)
        set_classification(state.family, state.object_name, mode)
        label = "per-device (local)" if mode == "local" else "shared (master)"
        messages.success(request, f"Marked {state.family.replace('_', '-')} {state.object_name} as {label}.")
        return redirect("plugins:netbox_nso_plugin:routing_route_policy_versions", pk=pk)


class NSORoutePolicyClassifyBulkView(AuthorizedView):
    """Bulk-mark a device's divergent route-policy groups as per-device (LOCAL).

    Lists this device's drifted (conflict/changed) shared route-policy objects with a Diff link
    so the operator can batch the genuinely-per-device ones (VRRP / per-region lists) in one POST
    instead of opening each Versions page. Marking is global per ``(family, name)`` group.
    """

    template_name = "netbox_nso_plugin/route_policy_classify_bulk.html"
    policy = MappingProxyType(
        {
            "get": EndpointPolicy(Management("change", "device_pk", by="device"), "read"),
            "post": EndpointPolicy(Management("change", "device_pk", by="device"), "native_mutation"),
        }
    )

    def _divergent_rows(self, mgmt):
        from .refusal_display import project_rows, row_projection

        rows = (
            NSORoutePolicyState.objects.filter(management=mgmt, is_materialized=False)
            .select_related("management__device")
            .order_by("family", "object_name")
        )
        return [row for row in project_rows(rows) if row_projection(row)["state"] == "drift"]

    def get(self, request, device_pk):  # noqa: D102
        mgmt = self.target.management
        return render(
            request,
            self.template_name,
            {"mgmt": mgmt, "object": mgmt.device, "rows": self._divergent_rows(mgmt)},
        )

    def post(self, request, device_pk):  # noqa: D102
        from .route_policy_reconciler import set_classification

        mgmt = self.target.management
        wanted = set(request.POST.getlist("state"))
        seen: set[tuple] = set()
        for state in self._divergent_rows(mgmt):
            if str(state.pk) in wanted and (state.family, state.object_name) not in seen:
                set_classification(state.family, state.object_name, "local")
                seen.add((state.family, state.object_name))
        if seen:
            messages.success(request, f"Marked {len(seen)} object(s) as per-device (local).")
        else:
            messages.warning(request, "No objects selected.")
        return redirect(_device_nso_tab_url(device_pk))


class NSORoutePolicyMaterializeView(SharedObjectMaterializeMixin):
    """Re-point one route-policy group through its exact graph plan."""

    policy = _accept_policy(NSORoutePolicyState)


# ── Drift delta: what differs between the device and what NetBox holds ──────────


class NSORoutePolicyDiffView(AuthorizedView):
    """Show the concrete delta between a device's captured route-map and the NetBox object.

    The status badge says *that* a route-map drifted (``conflict`` / ``changed``); this shows
    *what* — a per-entry, per-field comparison of the device's on-box capture against the
    materialised ``RouteMap``, so the operator can see exactly which match/set construct
    differs (e.g. a ``set as-path replace`` the device has but NetBox is missing).
    """

    template_name = "netbox_nso_plugin/route_policy_diff.html"
    modal_template_name = "netbox_nso_plugin/route_policy_diff_modal.html"
    policy = EndpointPolicy(OverlayRow(NSORoutePolicyState, "view"), "read")

    def get(self, request, pk):  # noqa: D102
        from .route_policy_diff import route_policy_state_diff, unified_policy_diff

        state = self.target.primary
        diff = route_policy_state_diff(state)
        template_name = self.modal_template_name if request.headers.get("HX-Request") == "true" else self.template_name
        return render(
            request,
            template_name,
            {
                "state": state,
                "object_name": state.object_name,
                "family": state.family.replace("_", "-"),
                "diff": diff,
                "unified_diff": unified_policy_diff(state),
                "device": getattr(state.management, "device", None),
            },
        )


class NSORedistributionDiffView(AuthorizedView):
    """Show the device-vs-NetBox delta for a redistribution overlay row (field-level)."""

    template_name = "netbox_nso_plugin/redistribution_diff.html"
    policy = EndpointPolicy(OverlayRow(NSORedistributionState, "view"), "read")

    def get(self, request, pk):  # noqa: D102
        from .route_policy_diff import redistribution_diff, unified_redistribution_diff

        state = self.target.primary
        return render(
            request,
            self.template_name,
            {
                "state": state,
                "diff": redistribution_diff(state),
                "unified_diff": unified_redistribution_diff(state),
                "device": getattr(state.management, "device", None),
            },
        )


class NSOOSPFInstanceStateAcceptView(RoutingStateAcceptMixin):  # noqa: D101
    policy = _accept_policy(NSOOSPFInstanceState)


class NSOOSPFInterfaceStateAcceptView(RoutingStateAcceptMixin):  # noqa: D101
    policy = _accept_policy(NSOOSPFInterfaceState)


def _redistribution_accept_blocker(state, covered):
    from .ownership_planner import OwnershipNotQualified, require_bgp_redistribution_destination
    from .redistribution_coverage import require_covered_component

    try:
        require_bgp_redistribution_destination(state)
        require_covered_component(state, covered)
    except OwnershipNotQualified as exc:
        return exc.public_message
    return ""


def _redistribution_native_writes(candidate, user):
    """Plan the native redistribution an accepted overlay without one names, with the accepted values."""
    from django.contrib.contenttypes.models import ContentType
    from netbox_routing.models import Redistribution, RouteMap

    from .redistribution_reconciler import _resolve_redist_destination
    from .renderer_writer import planned_save

    if candidate.redistribution_id is not None:
        return (), (), (), ()
    destination = _resolve_redist_destination(candidate.management.device, candidate.dest_protocol, candidate.dest_ref)
    if destination is None:
        return (), (), (), ()
    identity = {
        "destination_type": ContentType.objects.get_for_model(type(destination)),
        "destination_id": destination.pk,
        "source_protocol": candidate.source_protocol,
        "source_ref": candidate.source_ref,
    }
    existing = operator_lookup(Redistribution, create_if_missing=True, **identity)
    if existing is not None:
        candidate.redistribution = existing
        return (), (), ("redistribution",), ()
    route_map = (
        RouteMap.objects.restrict(user, "view").filter(name=candidate.route_map).first()
        if candidate.route_map
        else None
    )
    native = Redistribution(**identity, route_map=route_map, metric=candidate.metric, metric_type=candidate.metric_type)
    candidate.redistribution = native
    save = planned_save(
        native,
        force_insert=True,
        natural_key=("destination_type", "destination_id", "source_protocol", "source_ref"),
    )
    return (save,), ((native, None, True),), ("redistribution",), (("redistribution", native),)


def _redistribution_materialization_blocker(state, user, covered):
    """Return the shared refusal for a native-gap offer and its Accept request."""
    from netbox_routing.models import RouteMap

    if (
        state.redistribution_id is None
        and state.route_map
        and not RouteMap.objects.restrict(user, "view").filter(name=state.route_map).exists()
    ):
        return f"Route map {state.route_map!r} does not exist in NetBox."
    return _redistribution_accept_blocker(state, covered)


class NSORedistributionStateAcceptView(RoutingStateAcceptMixin):
    """Accept one redistribution; a missing native redistribution is created with the accepted values."""

    policy = _accept_policy(NSORedistributionState)

    def _accept_blocker(self, state):
        from .redistribution_coverage import applied_covered_protocols

        return _redistribution_materialization_blocker(
            state, self.request.user, applied_covered_protocols(state.management_id)
        )

    def _native_writes(self, candidate):  # noqa: D102
        return _redistribution_native_writes(candidate, self.request.user)

    def _validate_accept(self, states):
        _validate_redistribution_accept(states)


def _validate_redistribution_accept(states):
    from .redistribution_coverage import covered_by_management, require_covered_component

    covered = covered_by_management(states)
    for state in states:
        require_covered_component(state, covered[state.management_id])


# ── Routing bulk accept views (Track A) ───────────────────────────────────────


_BULK_ACCEPT_POLICY = EndpointPolicy(Management("change", "device_pk", by="device", optional=True), "native_mutation")


class RoutingBulkAcceptMixin(AuthorizedView, abstract=True):
    """Bulk 'Keep NetBox' for all DRIFTED routing rows of a device, then push intent."""

    model_class = None

    def _push(self, mgmt):
        """Record the accepted rows in the outbox; override in subclasses."""

    def _prepare_accept(self, current, candidate, *, drift):
        """Add family-specific accepted fields to one candidate."""
        return ()

    def _accept_blocker(self, state) -> str:
        """Return why *state* cannot become owned, or an empty string."""
        return ""

    def _first_accept_blocker(self, candidates):
        """Return the first (row, reason) of *candidates* that cannot become owned, or None."""
        return next(((row, reason) for row in candidates if (reason := self._accept_blocker(row))), None)

    def _validate_accept(self, states):
        """Check family coverage again after the writer acquires its locks."""

    def _build_accept_plan(self, mgmt, accepted, saves):
        """Build the family-specific exact plan and replay operations."""
        from .renderer_writer import RendererMutationPlan

        return RendererMutationPlan.build(
            grant=OwnershipGrant("accept"),
            saves=saves,
            validate_after_acquire=lambda: self._validate_accept(tuple(row for row, _fields in accepted)),
        ), [(*operation, False) for operation in accepted]

    def post(self, request, device_pk):  # noqa: D102
        import copy

        from .intent_state import IntentMutationProtocolError
        from .renderer_writer import planned_save, renderer_mirror_writes, renderer_writes

        mgmt = self.target.management
        if mgmt is None:
            messages.warning(request, "Device is not NSO-managed.")
            return redirect(_device_nso_tab_url(device_pk))

        # Accept = make NetBox the source of truth for not-yet-owned rows (imported)
        # and for drift. Already-owned rows (in_sync/accepted) are skipped (accepting
        # them was a repeatable no-op). Matching (imported) -> in_sync (nothing to
        # push); drift -> accepted (pending apply). _push() sends the snapshot once.
        count = 0
        for _attempt in range(2):
            candidates = list(
                self.target.scoped(self.model_class)
                .filter(status__in=["imported", "changed", "conflict"])
                .select_related("management")
                .order_by("pk")
            )
            blocked = self._first_accept_blocker(candidates)
            if blocked is not None:
                row, reason = blocked
                messages.error(request, f"Cannot accept {row}: {reason}")
                return redirect(_device_nso_tab_url(device_pk))
            accepted = []
            saves = []
            for row in candidates:
                candidate = copy.copy(row)
                drift = row.status in {"changed", "conflict"}
                candidate.status = "accepted" if drift else "in_sync"
                fields = ["status"]
                if candidate.accepted_at is None:
                    candidate.accepted_at = timezone.now()
                    fields.append("accepted_at")
                extra_fields = self._prepare_accept(row, candidate, drift=drift)
                fields = (*fields, *extra_fields)
                accepted.append((candidate, fields))
                saves.append(planned_save(candidate, update_fields=fields))
            count = len(accepted)
            if not count:
                break
            plan, write_operations = self._build_accept_plan(mgmt, accepted, saves)
            mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
            try:
                with mutation as writer:
                    for candidate, fields, created in write_operations:
                        writer.save(candidate, update_fields=fields, force_insert=created)
                    if mgmt.adapter_device_id is not None:
                        self._push(mgmt)
            except OwnershipNotQualified:
                raise
            except IntentMutationProtocolError:
                continue
            break
        else:
            messages.error(request, "Routing state changed. Refresh the page and try again.")
            return redirect(_device_nso_tab_url(device_pk))

        if count:
            messages.success(request, f"Accepted {count} routing state(s).")
        else:
            messages.info(request, "Nothing to accept — no drift.")
        return redirect(_device_nso_tab_url(device_pk))


class NSOStaticRouteBulkAcceptView(RoutingBulkAcceptMixin):  # noqa: D101
    policy = _BULK_ACCEPT_POLICY
    model_class = NSOStaticRouteState

    def _prepare_accept(self, current, candidate, *, drift):
        """Arm every static route this bulk action moves from drift into ownership."""
        if not drift:
            return ()
        from .signals import _arm_static_route_generation

        _arm_static_route_generation(candidate)
        return _STATIC_ROUTE_ARMED_FIELDS

    def _push(self, mgmt):
        _schedule_intent_push((mgmt.device_id, "static_route"))


class NSOISISInterfaceBulkAcceptView(RoutingBulkAcceptMixin):  # noqa: D101
    policy = _BULK_ACCEPT_POLICY
    model_class = NSOISISInterfaceState

    def _push(self, mgmt):
        _schedule_intent_push((mgmt.device_id, "isis"))


class NSOISISInstanceBulkAcceptView(RoutingBulkAcceptMixin):  # noqa: D101
    policy = _BULK_ACCEPT_POLICY
    model_class = NSOISISInstanceState

    def _push(self, mgmt):
        _schedule_intent_push((mgmt.device_id, "isis"))


class NSOBGPPeerBulkAcceptView(RoutingBulkAcceptMixin):  # noqa: D101
    policy = _BULK_ACCEPT_POLICY
    model_class = NSOBGPPeerState

    def _prepare_accept(self, current, candidate, *, drift):
        candidate.status = "accepted"
        return ()

    def _accept_blocker(self, state):
        return "the state has no linked NetBox BGP peer." if state.bgp_peer_id is None else ""

    def _push(self, mgmt):
        _schedule_intent_push((mgmt.device_id, "bgp"))


class NSORoutePolicyBulkAcceptView(RoutingBulkAcceptMixin):  # noqa: D101
    policy = _BULK_ACCEPT_POLICY
    model_class = NSORoutePolicyState

    def _build_accept_plan(self, mgmt, accepted, saves):
        from .signals import _route_policy_acquisition_plan

        route_maps = tuple(
            candidate.assigned_object
            for candidate, _fields in accepted
            if candidate.family == "route_map" and candidate.assigned_object is not None
        )
        return _route_policy_acquisition_plan(
            mgmt,
            grant=OwnershipGrant("accept"),
            primary_operations=tuple((candidate, fields, False) for candidate, fields in accepted),
            route_maps=route_maps,
        )[:2]

    def _push(self, mgmt):
        _schedule_intent_push((mgmt.device_id, "route_policy"))


class NSOOSPFInstanceBulkAcceptView(RoutingBulkAcceptMixin):  # noqa: D101
    policy = _BULK_ACCEPT_POLICY
    model_class = NSOOSPFInstanceState

    def _push(self, mgmt):
        _schedule_intent_push((mgmt.device_id, "ospf"))


class NSOOSPFInterfaceBulkAcceptView(RoutingBulkAcceptMixin):  # noqa: D101
    policy = _BULK_ACCEPT_POLICY
    model_class = NSOOSPFInterfaceState

    def _push(self, mgmt):
        _schedule_intent_push((mgmt.device_id, "ospf"))


class NSORedistributionBulkAcceptView(RoutingBulkAcceptMixin):  # noqa: D101
    policy = _BULK_ACCEPT_POLICY
    model_class = NSORedistributionState

    def _first_accept_blocker(self, candidates):
        from .redistribution_coverage import covered_by_management

        covered = covered_by_management(candidates)
        return next(
            (
                (row, reason)
                for row in candidates
                if (reason := _redistribution_accept_blocker(row, covered[row.management_id]))
            ),
            None,
        )

    def _validate_accept(self, states):
        _validate_redistribution_accept(states)

    def _push(self, mgmt):
        from .redistribution_coverage import applied_covered_protocols
        from .signals import _OWNED_PUSH_STATUSES, redistribution_destinations

        supported = set(redistribution_destinations()) & applied_covered_protocols(mgmt.pk)
        destinations = (
            self.model_class.objects.filter(
                management=mgmt,
                status__in=_OWNED_PUSH_STATUSES,
                dest_protocol__in=supported,
            )
            .order_by()
            .values_list("dest_protocol", flat=True)
            .distinct()
        )
        for scope in sorted(destinations):
            _schedule_intent_push((mgmt.device_id, scope))


# ── SNMP / Logging overlay accept + edit (operator modify → accept → push) ─────
# Accept marks the row owned (accepted_at + status); the device commit is deferred
# to the single device Apply — one flow, like every other scope. SNMP secrets are
# never stored; the push resolves them from Vault via each row's vault_ref.


class OverlayStateAcceptMixin(AuthorizedView, abstract=True):
    """Per-row accept for an SNMP/logging overlay — mark owned (accepted_at + status)."""

    renderer_scope = None

    def native_writes(self, candidate):
        """Plan the native rows that carry the accepted overlay's intent: (saves, operations)."""
        return (), ()

    def push_blocker(self, state) -> str:
        """Why accepting *state* could not be faithfully applied, or "" when it can.

        Owning a row that the push must then skip is worse than refusing the accept: the
        snapshot is a FULL-REPLACE, so the skipped row is a shrink the adapter detaches,
        and the operator is left with a row that reads 'accepted' but was never applied.
        """
        return ""

    def post(self, request, pk):  # noqa: D102
        return self._post_with_renderer_writer(request, self.target.primary)

    def _post_with_renderer_writer(self, request, state):
        """Accept one converted overlay through its exact renderer plan."""
        import copy

        from .intent_state import IntentMutationProtocolError
        from .renderer_writer import (
            RendererMutationPlan,
            planned_save,
            renderer_mirror_writes,
            renderer_writes,
        )

        fields = ("status", "accepted_at")
        for attempt in range(2):
            # Re-read the authorized row under the retry; its identity does not change.
            current = get_object_or_404(type(state), pk=state.pk)
            blocker = self.push_blocker(current)
            if blocker:
                messages.error(request, f"Cannot accept {current}: {blocker}")
                return redirect(_device_nso_tab_url(current.management.device_id))
            candidate = copy.copy(current)
            candidate.status = _status_after_accept(current.status)
            candidate.accepted_at = timezone.now()
            dependencies, validate_after_acquire = _overlay_identity_plan(self.renderer_scope, candidate)
            native_saves, native_operations = self.native_writes(candidate)
            try:
                plan = RendererMutationPlan.build(
                    grant=OwnershipGrant("accept"),
                    saves=(*native_saves, planned_save(candidate, update_fields=fields)),
                    read_dependencies=dependencies,
                    validate_after_acquire=validate_after_acquire,
                    planned_at=candidate.accepted_at,
                )
                mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
                with mutation as writer:
                    for instance, update_fields, force_insert in native_operations:
                        writer.save(instance, update_fields=update_fields, force_insert=force_insert)
                    writer.save(candidate, update_fields=fields)
                break
            except _IntentTransactionNoOp as exc:
                errors = exc.result
                blocker = " ".join(dict.fromkeys(message for messages in errors.values() for message in messages))
                messages.error(request, f"Cannot accept {current}: {blocker}")
                return redirect(_device_nso_tab_url(current.management.device_id))
            except OwnershipNotQualified:
                raise
            except IntentMutationProtocolError:
                if attempt:
                    messages.error(request, "Configuration state changed. Refresh the page and try again.")
                    return redirect(_device_nso_tab_url(current.management.device_id))
        messages.success(request, f"Accepted {candidate}.")
        return redirect(_device_nso_tab_url(candidate.management.device_id))


class NSOSnmpCommunityStateAcceptView(OverlayStateAcceptMixin):  # noqa: D101
    policy = _accept_policy(NSOSnmpCommunityState)
    renderer_scope = "snmp"


class NSOSnmpV3UserStateAcceptView(OverlayStateAcceptMixin):  # noqa: D101
    policy = _accept_policy(NSOSnmpV3UserState)
    renderer_scope = "snmp"

    def push_blocker(self, state):
        """Never let an accept downgrade a device-held authPriv user to noAuthNoPriv."""
        from .signals import snmp_v3_user_push_blocker

        return snmp_v3_user_push_blocker(state)


class NSOSnmpHostStateAcceptView(OverlayStateAcceptMixin):  # noqa: D101
    policy = _accept_policy(NSOSnmpHostState)
    renderer_scope = "snmp"

    def push_blocker(self, state):
        """v3 trap hosts have no username source on the overlay — not pushable."""
        from .signals import snmp_host_push_blocker

        return snmp_host_push_blocker(state)


class NSOSnmpSystemInfoStateAcceptView(OverlayStateAcceptMixin):  # noqa: D101
    policy = _accept_policy(NSOSnmpSystemInfoState)
    renderer_scope = "snmp"


def _save_exact_overlay_fields(state, fields, *, binding=None):
    """Save exact overlay fields and finalize content fingerprints when needed.

    *binding* is ``(management pk, (adapter device id, source epoch))`` of an adapter answer the
    fields come from; the save refuses once that link is no longer the served one.
    """
    from .renderer_writer import RendererMutationPlan, planned_save, renderer_mirror_writes, renderer_writes

    plan = RendererMutationPlan.build(saves=(planned_save(state, update_fields=fields),))
    mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
    with mutation as writer:
        if binding is not None:
            _require_served_binding(NSODeviceManagement.objects.get(pk=binding[0]), binding[1])
        writer.save(state, update_fields=fields)


def _require_served_binding(management, binding) -> None:
    """Refuse a write from an adapter answer once the row's served link differs from *binding*."""
    from .renderer_writer import IntentPlanStaleError

    if not management.link_ready or (management.adapter_device_id, management.adapter_source_epoch) != binding:
        raise IntentPlanStaleError("the adapter link changed during the request")


def _vault_version_label(version) -> str:
    return "?" if version is None else str(version)


class NSOSnmpCommunityStateVerifyView(AuthorizedView):
    """Resolve the row's Vault ref via the adapter and store the value fingerprint.

    Sets ``vault_secret_hash``/``vault_secret_version`` so the badge can state
    whether the Vault-held secret matches what the device reports. Values never
    leave the adapter. Only a sha256[:16] fingerprint travels.
    """

    policy = EndpointPolicy(OverlayRow(NSOSnmpCommunityState, "change"), "adapter_action")

    def post(self, request, pk):  # noqa: D102
        from . import adapter_client
        from .vault_refs import VaultRefError, parse_vault_ref

        state = self.target.primary
        redirect_url = _device_nso_tab_url(state.management.device_id)
        if not state.vault_ref:
            messages.error(request, "No Vault ref on this community. Set one (or a secret value) first.")
            return redirect(redirect_url)
        try:
            parse_vault_ref(state.vault_ref, require_key=True)
        except VaultRefError as exc:
            messages.error(request, f"Bad Vault ref: {exc}")
            return redirect(redirect_url)
        try:
            result = adapter_client.verify_secret(state.vault_ref)
        except AdapterError as exc:
            messages.error(request, f"Vault verify failed: {public_error_message(exc)}")
            return redirect(redirect_url)

        status = result["status"]
        if status == "present":
            state.vault_secret_hash = result["fingerprint"]
            state.vault_secret_version = result["version"]
            _save_exact_overlay_fields(state, ("vault_secret_hash", "vault_secret_version"))
            verdict = (
                "matches the device value"
                if state.vault_secret_hash == state.community_hash
                else "DIFFERS from the device value (apply pending, or the device changed out-of-band)"
            )
            messages.success(request, f"Vault secret verified (v{_vault_version_label(result['version'])}): {verdict}.")
        else:
            state.vault_secret_hash = ""
            state.vault_secret_version = None
            _save_exact_overlay_fields(state, ("vault_secret_hash", "vault_secret_version"))
            messages.warning(request, "Vault does not hold the referenced secret.")
        return redirect(redirect_url)


class NSOSnmpV3UserStateVerifyView(AuthorizedView):
    """Resolve the v3 user's Vault path and record its fixed auth and priv flags."""

    policy = EndpointPolicy(OverlayRow(NSOSnmpV3UserState, "change"), "adapter_action")

    def post(self, request, pk):  # noqa: D102
        from . import adapter_client
        from .vault_refs import VaultRefError, parse_vault_ref

        state = self.target.primary
        redirect_url = _device_nso_tab_url(state.management.device_id)
        if not state.vault_ref:
            messages.error(request, "No Vault ref on this v3 user. Set one (or secret values) first.")
            return redirect(redirect_url)
        try:
            parse_vault_ref(state.vault_ref, require_key=False)
        except VaultRefError as exc:
            messages.error(request, f"Bad Vault ref: {exc}")
            return redirect(redirect_url)
        try:
            result = adapter_client.verify_secret(state.vault_ref)
        except AdapterError as exc:
            messages.error(request, f"Vault verify failed: {public_error_message(exc)}")
            return redirect(redirect_url)

        status = result["status"]
        state.vault_has_auth = result["has_auth"] if status == "present" else False
        state.vault_has_priv = result["has_priv"] if status == "present" else False
        _save_exact_overlay_fields(state, ("vault_has_auth", "vault_has_priv"))
        fields = [name for name, present in (("auth", state.vault_has_auth), ("priv", state.vault_has_priv)) if present]
        if fields:
            messages.success(
                request, f"Vault holds: {', '.join(sorted(fields))} (v{_vault_version_label(result['version'])})."
            )
        else:
            messages.warning(request, "Vault does not hold auth or priv secrets for this user.")
        return redirect(redirect_url)


class NSOSnmpCommunityStateHarvestView(AuthorizedView):
    """Adopt the device-held community string into Vault by its fingerprint.

    The adapter reads the plaintext from NSO's config mirror (targeted per-NED
    subtree), writes it to Vault, and returns only ref + fingerprint — the
    secret is never displayed or stored in NetBox.
    """

    policy = EndpointPolicy(OverlayRow(NSOSnmpCommunityState, "change"), "adapter_action")

    def post(self, request, pk):  # noqa: D102
        from . import adapter_client
        from .forms import _vault_settings_layout
        from .renderer_writer import IntentPlanStaleError

        state = self.target.primary
        redirect_url = _device_nso_tab_url(state.management.device_id)
        management = state.management
        if not management.link_ready:
            messages.error(request, _LINK_NOT_READY_MESSAGE)
            return redirect(redirect_url)
        binding = (management.adapter_device_id, management.adapter_source_epoch)
        ref = state.vault_ref
        if not ref:
            kv_mount, base_path = _vault_settings_layout()
            if not (kv_mount and base_path):
                messages.error(
                    request,
                    "No Vault ref on this row and no enabled Vault settings to derive one — "
                    "configure Settings → Vault first.",
                )
                return redirect(redirect_url)
            ref = f"{kv_mount}/{base_path}/community/{state.community_hash}#community"
        try:
            result = adapter_client.harvest_community(management.adapter_device_id, state.community_hash, ref)
        except AdapterError as exc:
            messages.error(request, f"Harvest failed: {public_error_message(exc)}")
            return redirect(redirect_url)

        state.vault_ref = result.get("vault_ref") or ref
        state.vault_secret_hash = result.get("secret_hash") or ""
        state.vault_secret_version = result.get("version")
        try:
            _save_exact_overlay_fields(
                state,
                ("vault_ref", "vault_secret_hash", "vault_secret_version"),
                binding=(management.pk, binding),
            )
        except IntentPlanStaleError:
            messages.error(request, "The adapter link changed during the harvest. Harvest again.")
            return redirect(redirect_url)
        messages.success(
            request,
            f"Community harvested into Vault at {state.vault_ref!r} (v{result.get('version')}).",
        )
        return redirect(redirect_url)


class NSOLoggingHostStateAcceptView(OverlayStateAcceptMixin):  # noqa: D101
    policy = _accept_policy(NSOLoggingHostState)
    renderer_scope = "logging"


class NSOLoggingLevelStateAcceptView(OverlayStateAcceptMixin):  # noqa: D101
    policy = _accept_policy(NSOLoggingLevelState)
    renderer_scope = "logging"

    def push_blocker(self, state):
        """Refuse ownership of an all-blank row — it manages nothing, so the push would un-manage."""
        if not state.set_severities():
            return "no severity level is set; set at least one destination level before accepting"
        return ""


class NSOLoggingLevelStateUnacceptView(AuthorizedView):
    """Release ownership of the logging-levels singleton (un-accept = RETRACT).

    Dropping the row from the owned set makes the next snapshot push carry
    ``local_levels: null``, so the adapter deletes the levels intent and enqueues
    a PUT-replace retract — FASTMAP withdraws the owned severity leaves. On NX
    that renders ``no logging <dest>``, which DISABLES the destination (the NED
    default is not "revert to the previous severity"); the confirm dialog on the
    tab says so before this view is ever reached. ``deploying`` refuses: an
    in-flight Apply must settle before ownership can be released.
    """

    policy = _accept_policy(NSOLoggingLevelState)

    def post(self, request, pk):  # noqa: D102
        from . import status_machine as sm

        state = self.target.primary
        device_id = state.management.device_id
        if state.status == "deploying":
            messages.error(request, f"Cannot un-accept {state}: an Apply is in flight.")
            return redirect(_device_nso_tab_url(device_id))
        if not sm.is_owned(state.status):
            messages.error(request, f"Cannot un-accept {state}: it is not owned.")
            return redirect(_device_nso_tab_url(device_id))
        import copy

        from .renderer_writer import RendererMutationPlan, planned_save, renderer_writes

        candidate = copy.copy(state)
        candidate.status = sm.advance(candidate.status, sm.REVERT, to=sm.IMPORTED)
        candidate.accepted_at = None
        fields = ("status", "accepted_at")
        plan = RendererMutationPlan.build(saves=(planned_save(candidate, update_fields=fields),))
        with renderer_writes(plan) as writer:
            writer.save(candidate, update_fields=fields)
        state = candidate
        messages.warning(
            request,
            f"Un-accepted {state}: the managed levels are being retracted from the device — "
            "on NX this disables the affected destination(s) rather than reverting them.",
        )
        return redirect(_device_nso_tab_url(device_id))


class NSOSVIStateAcceptView(OverlayStateAcceptMixin):  # noqa: D101
    policy = _accept_policy(NSOSVIState)
    renderer_scope = "svi"

    def push_blocker(self, state):
        """Refuse ownership when the SVI identity is incomplete."""
        from .svi_identity import svi_errors

        return " ".join(dict.fromkeys(message for messages in svi_errors(state).values() for message in messages))


class NSOSubinterfaceStateAcceptView(OverlayStateAcceptMixin):  # noqa: D101
    policy = _accept_policy(NSOSubinterfaceState)
    renderer_scope = "subinterface"

    def push_blocker(self, state):
        """Refuse ownership when the full-replace serializer would omit the row."""
        messages_by_field = _subinterface_errors(state)
        return " ".join(dict.fromkeys(message for messages in messages_by_field.values() for message in messages))


class NSOInterfaceMtuStateAcceptView(OverlayStateAcceptMixin):
    """Accept a per-interface MTU overlay (Phase 2b).

    Marks the row owned AND adopts the native L2 MTU onto the dcim.Interface
    (clamped for NetBox), so NetBox's native field reflects the managed value.
    ip-mtu/mpls-mtu ride the overlay only.
    """

    policy = _accept_policy(NSOInterfaceMtuState)

    # NetBox dcim.Interface.mtu max (and the read-side clamp ceiling).
    _NETBOX_MTU_MAX = 65536

    @staticmethod
    def _accept(state, *, retry_on_stale=True):
        import copy

        from .renderer_writer import IntentPlanStaleError

        candidate = copy.copy(state)
        candidate.status = _status_after_accept(state.status)
        candidate.accepted_at = timezone.now()
        fields = ("status", "accepted_at")
        expected_state_values = {
            "status": state.status,
            "accepted_at": state.accepted_at,
            "l2_mtu": state.l2_mtu,
        }
        try:
            _write_owned_interface_mtu(
                candidate,
                fields,
                grant=OwnershipGrant("accept"),
                planned_at=candidate.accepted_at,
                expected_state_values=expected_state_values,
                expected_interface_mtu=state.interface.mtu,
            )
        except IntentPlanStaleError:
            if not retry_on_stale:
                raise
            current = type(state).objects.select_related("interface", "management").get(pk=state.pk)
            return NSOInterfaceMtuStateAcceptView._accept(current, retry_on_stale=False)
        return candidate

    def post(self, request, pk):  # noqa: D102
        from .renderer_writer import IntentPlanStaleError

        state = self.target.primary
        try:
            candidate = self._accept(state)
        except IntentPlanStaleError:
            messages.error(request, "Routing state changed. Refresh the page and try again.")
            return redirect(_device_nso_tab_url(state.management.device_id))
        messages.success(request, f"Accepted {candidate}.")
        return redirect(_device_nso_tab_url(candidate.management.device_id))


class NSOVLANStateAcceptView(OverlayStateAcceptMixin):  # noqa: D101
    policy = _accept_policy(NSOVLANState)
    renderer_scope = "vlan"


class NSOVLANRescopeView(AuthorizedView):
    """Re-scope a synced VLAN into a different (e.g. site-wide/shared) VLAN group.

    The device↔VLAN link is anchored on the overlay row, so a VLAN can leave its
    per-device group and stay synced. GET shows the target-group picker (annotated
    with whether each group already has this vid → a merge); POST performs the
    move-or-merge via :func:`vlan_reconciler.rescope_vlan`.
    """

    policy = MappingProxyType(
        {
            "get": EndpointPolicy(OverlayRow(NSOVLANState, "change"), "read"),
            "post": EndpointPolicy(OverlayRow(NSOVLANState, "change"), "native_mutation"),
        }
    )

    def get(self, request, pk):  # noqa: D102
        from ipam.models import VLAN, VLANGroup

        state = self.target.primary
        vid = state.vlan.vid
        groups = []
        for group in VLANGroup.objects.restrict(request.user, "view").exclude(pk=state.vlan.group_id).order_by("name"):
            merges = (
                VLAN.objects.restrict(request.user, "view")
                .filter(group=group, vid=vid)
                .exclude(pk=state.vlan.pk)
                .exists()
            )
            groups.append({"group": group, "merges": merges})
        return render(
            request,
            "netbox_nso_plugin/rescope_vlan.html",
            {"state": state, "groups": groups, "object": state.management.device},
        )

    def post(self, request, pk):  # noqa: D102
        from ipam.models import VLANGroup

        from .vlan_reconciler import rescope_vlan

        state = self.target.primary
        group = get_object_or_404(VLANGroup.objects.restrict(request.user, "view"), pk=request.POST.get("group"))
        device_id = state.management.device_id
        action, vlan = rescope_vlan(state, group, grant=OwnershipGrant("operator_edit"))
        if action == "noop":
            messages.info(request, f"VLAN {vlan.vid} is already in group {group}.")
        elif action == "moved":
            messages.success(request, f"Moved VLAN {vlan.vid} to group {group} (still synced).")
        else:
            messages.success(request, f"Merged VLAN {vlan.vid} onto the shared VLAN in group {group} (still synced).")
        return redirect(_device_nso_tab_url(device_id))


_RP_ATTACH_LABELS = {
    "prefix_list": "Prefix List",
    "community_list": "Community List",
    "as_path": "AS Path",
    "route_map": "Route Map",
}


def _attach_policy(*permissions):
    """Return the per-method policy of an attach or create form on one managed device."""
    target = Management("change", "device_pk", by="device")
    return MappingProxyType(
        {
            "get": EndpointPolicy(target, "read", permissions=permissions),
            "post": EndpointPolicy(target, "native_mutation", permissions=permissions),
        }
    )


class NSORoutePolicyAttachView(AuthorizedView):
    """Attach an existing netbox-routing policy object to this device (greenfield write).

    Handles prefix-list / route-map / community-list / as-path.
    The device↔object link is the NSORoutePolicyState overlay (content-type GFK), so
    one policy object can be attached to several devices. GET lists objects not yet
    attached to this device; POST creates an *accepted* overlay (which pushes the
    owned route-policy intent), written on the next Apply.
    """

    policy = _attach_policy()

    def get(self, request, device_pk):  # noqa: D102
        from django.contrib.contenttypes.models import ContentType

        from .ownership_planner import ROUTE_POLICY_NATIVE_MODEL_LABELS

        mgmt = self.target.management
        attached = set(NSORoutePolicyState.objects.filter(management=mgmt).values_list("content_type_id", "object_id"))
        candidates = []
        for family, native_model_label in ROUTE_POLICY_NATIVE_MODEL_LABELS.items():
            model = apps.get_model(native_model_label)
            ct = ContentType.objects.get_for_model(model)
            for obj in model.objects.restrict(request.user, "view").order_by("name"):
                if (ct.id, obj.pk) in attached:
                    continue
                candidates.append(
                    {"value": f"{family}:{ct.id}:{obj.pk}", "label": _RP_ATTACH_LABELS[family], "name": obj.name}
                )
        return render(
            request,
            "netbox_nso_plugin/attach_route_policy.html",
            {"mgmt": mgmt, "candidates": candidates, "object": mgmt.device},
        )

    def post(self, request, device_pk):  # noqa: D102
        from django.contrib.contenttypes.models import ContentType
        from django.utils import timezone

        from .ownership_planner import ROUTE_POLICY_NATIVE_MODEL_LABELS

        mgmt = self.target.management
        try:
            family, ct_id, obj_pk = request.POST.get("policy", "").split(":")
            ct = ContentType.objects.get_for_id(int(ct_id))
            # The shared object must be visible to the user: an excluded one is an invalid selection.
            obj = ct.model_class().objects.restrict(request.user, "view").get(pk=int(obj_pk))
            if ROUTE_POLICY_NATIVE_MODEL_LABELS.get(family) != obj._meta.label_lower:
                raise ValueError
        except (ValueError, ContentType.DoesNotExist, Exception):  # noqa: BLE001
            messages.error(request, "Invalid route-policy selection.")
            return redirect(_device_nso_tab_url(mgmt.device_id))

        # Capability pre-flight (block-with-override): if this device's (ned, sw) is KNOWN
        # not to support parts of the object, stop and show exactly what won't apply — unless
        # the operator already chose to override. Unknown / unreachable adapter → fail open
        # (never block on a verdict we don't have). See compatibility-matrix design.
        override = request.POST.get("override") == "1"
        preflight = self._preflight(mgmt, family, obj) if (mgmt.adapter_device_id and not override) else None
        if preflight and preflight.get("known") and not preflight.get("fully_supported"):
            return render(
                request,
                "netbox_nso_plugin/attach_route_policy.html",
                {
                    "mgmt": mgmt,
                    "object": mgmt.device,
                    "preflight": preflight,
                    "selected_policy": request.POST.get("policy", ""),
                    "selected_label": f"{family} {obj.name}",
                },
            )

        import copy

        from .renderer_writer import renderer_mirror_writes, renderer_writes
        from .signals import _OWNED_PUSH_STATUSES, _route_policy_acquisition_plan

        planned_at = timezone.now()
        current = NSORoutePolicyState.objects.filter(
            management=mgmt,
            family=family,
            object_name=obj.name,
        ).first()
        created = current is None
        if current is None:
            candidate = NSORoutePolicyState(
                management=mgmt,
                family=family,
                object_name=obj.name,
                content_type=ct,
                object_id=obj.pk,
                status="accepted",
                accepted_at=planned_at,
                last_sync_at=planned_at,
            )
            fields = None
        else:
            candidate = copy.copy(current)
            fields_set = {"content_type", "object_id", "last_sync_at"}
            if candidate.status not in _OWNED_PUSH_STATUSES:
                candidate.status = "accepted"
                candidate.accepted_at = planned_at
                fields_set.update(("status", "accepted_at"))
            candidate.content_type = ct
            candidate.object_id = obj.pk
            candidate.last_sync_at = planned_at
            fields = tuple(sorted(fields_set))
        plan, operations, cascade = _route_policy_acquisition_plan(
            mgmt,
            grant=OwnershipGrant("create"),
            primary_operations=((candidate, fields, created),),
            route_maps=(obj,) if family == "route_map" else (),
        )
        mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
        with mutation as writer:
            for operation, update_fields, force_insert in operations:
                writer.save(operation, update_fields=update_fields, force_insert=force_insert)
        _warn_route_policy_cascade(request, obj.name, mgmt.device.name, cascade)
        if override:
            # Operator overrode a known-negative verdict — be explicit about what won't land.
            messages.warning(
                request,
                f"Attached {family} {obj.name} to {mgmt.device.name} with override — "
                f"some parts won't apply on this device (see its capability check).",
            )
        else:
            messages.success(request, f"Attached {family} {obj.name} to {mgmt.device.name} — Apply to write it.")
        return redirect(_device_nso_tab_url(mgmt.device_id))

    @staticmethod
    def _preflight(mgmt, family, obj):
        """Run the adapter capability pre-flight for an attach (authoritative, probes once).

        Returns the adapter verdict dict, or ``None`` when there is nothing to check
        (prefix-list carries no flaggable constructs).
        """
        from . import adapter_client as client
        from .signals import _preflight_constructs

        community_members, set_keys, match_keys, aspath_names = _preflight_constructs(family, obj)
        if not (community_members or set_keys or match_keys or aspath_names):
            return None
        return client.preflight_route_policy(
            mgmt.adapter_device_id, community_members, set_keys, match_keys, aspath_names, refresh=True
        )


class NSOSubinterfaceCreateView(AuthorizedView):
    """Create a device-scoped owned dot1q subinterface."""

    policy = _attach_policy("netbox_nso_plugin.add_nsosubinterfacestate", "dcim.add_interface")

    def get(self, request, device_pk):
        management = self.target.management
        form = NSOSubinterfaceCreateForm(device=management.device)
        restrict_form_fields(form, request.user)
        return render(request, "netbox_nso_plugin/subinterface_form.html", {"form": form, "object": management.device})

    def post(self, request, device_pk):
        from django.core.exceptions import ValidationError

        from .intent_state import RendererTargetsChanged
        from .renderer_writer import IntentPlanStaleError
        from .subinterface_create import create_subinterface

        management = self.target.management
        form = NSOSubinterfaceCreateForm(request.POST, device=management.device)
        restrict_form_fields(form, request.user)
        if form.is_valid():
            try:
                create_subinterface(management, **form.cleaned_data)
            except ValidationError as exc:
                for field, errors in exc.message_dict.items():
                    for error in errors:
                        form.add_error(field if field in form.fields else None, error)
            except (IntentPlanStaleError, RendererTargetsChanged):
                form.add_error(None, "Subinterface state changed. Refresh the page and try again.")
            else:
                messages.success(request, "Subinterface created. Apply to write it to the device.")
                return redirect(_device_nso_tab_url(device_pk))
        return render(request, "netbox_nso_plugin/subinterface_form.html", {"form": form, "object": management.device})


class NSOSVICreateView(AuthorizedView):
    """Create a device-scoped owned SVI."""

    policy = _attach_policy("netbox_nso_plugin.add_nsosvistate", "dcim.add_interface")

    def get(self, request, device_pk):
        management = self.target.management
        form = NSOSVICreateForm(management=management)
        restrict_form_fields(form, request.user)
        return render(request, "netbox_nso_plugin/svi_form.html", {"form": form, "object": management.device})

    def post(self, request, device_pk):
        from django.core.exceptions import ValidationError

        from .intent_state import RendererTargetsChanged
        from .renderer_writer import IntentPlanStaleError
        from .svi_create import create_svi

        management = self.target.management
        form = NSOSVICreateForm(request.POST, management=management)
        restrict_form_fields(form, request.user)
        if form.is_valid():
            try:
                create_svi(management, **form.cleaned_data, svi_type=form.svi_type)
            except ValidationError as exc:
                if hasattr(exc, "message_dict"):
                    for field, errors in exc.message_dict.items():
                        for error in errors:
                            form.add_error(field if field in form.fields else None, error)
                else:
                    for error in exc.messages:
                        form.add_error(None, error)
            except (IntentPlanStaleError, RendererTargetsChanged):
                form.add_error(None, "SVI state changed. Refresh the page and try again.")
            else:
                messages.success(request, "SVI created. Apply to write it to the device.")
                return redirect(_device_nso_tab_url(device_pk))
        return render(request, "netbox_nso_plugin/svi_form.html", {"form": form, "object": management.device})


class NSOBgpPeerCreateView(AuthorizedView):
    """Create a greenfield BGP peer scoped to one managed device (in-tab "Add BGP peer").

    Builds the netbox-routing object graph (BGPRouter → BGPScope → BGPPeer + address
    families) the reconciler would build for a brownfield peer, reusing the reconciler's
    natural identities so a greenfield peer and a later reconcile of the same peer
    converge on one object. One exact writer creates the graph and accepted overlay.

    Authorization is TWO-sided, because this view is a door into another app: the caller
    must hold the netbox_routing add permission for the object graph it mints (the NSO
    permission alone must not become a back-door grant to create routing objects), and the
    target device is looked up through ``restrict()`` so an ObjectPermission scoped to a
    subset of devices is honoured here as it is in NetBox's own object views.
    """

    policy = _attach_policy(
        "netbox_routing.add_bgppeer",
        "netbox_routing.add_bgprouter",
        "netbox_routing.add_bgpscope",
        "netbox_routing.add_bgpaddressfamily",
        "netbox_routing.add_bgppeeraddressfamily",
    )

    def get(self, request, device_pk):  # noqa: D102
        mgmt = self.target.management
        form = NSOBgpPeerGreenfieldForm(device=mgmt.device)
        restrict_form_fields(form, request.user)
        return render(request, "netbox_nso_plugin/bgp_peer_form.html", self._ctx(mgmt, form))

    def post(self, request, device_pk):  # noqa: D102
        from .bgp_router_content import BGPIntentError

        mgmt = self.target.management
        form = NSOBgpPeerGreenfieldForm(request.POST, device=mgmt.device)
        restrict_form_fields(form, request.user)
        if not form.is_valid():
            return render(request, "netbox_nso_plugin/bgp_peer_form.html", self._ctx(mgmt, form))
        try:
            peer = self._create_peer(mgmt.device, form.cleaned_data, user=request.user)
        except BGPIntentError as exc:
            form.add_error(None, exc.public_message)
            return render(request, "netbox_nso_plugin/bgp_peer_form.html", self._ctx(mgmt, form))
        messages.success(
            request,
            f"Created BGP peer {peer.peer.address.ip} on {mgmt.device.name}. Apply to write it.",
        )
        return redirect(_device_nso_tab_url(mgmt.device_id))

    @staticmethod
    def _ctx(mgmt, form):
        return {"form": form, "object": mgmt.device, "mgmt": mgmt}

    @staticmethod
    def _create_peer(device, data, *, user=None):  # noqa: C901
        """Create one owned router, scope, peer, and AF graph through an exact plan."""
        from dcim.models import Device
        from django.contrib.contenttypes.models import ContentType
        from netbox_routing.models import (
            BGPAddressFamily,
            BGPPeer,
            BGPPeerAddressFamily,
            BGPRouter,
            BGPScope,
        )

        from .bgp_router_content import BGPIntentError, qualified_router
        from .models import NSOBGPPeerState, NSOBGPRouterState, NSODeviceManagement
        from .ownership_planner import require_qualifying_ownership
        from .renderer_writer import RendererMutationPlan, planned_save, renderer_writes
        from .signals import _schedule_intent_push, suppress_intent_push
        from .status_machine import is_owned

        management = NSODeviceManagement.objects.get(device=device)
        planned_at = timezone.now()
        device_type = ContentType.objects.get_for_model(Device)
        routers = list(
            BGPRouter.objects.filter(
                assigned_object_type=device_type,
                assigned_object_id=device.pk,
                asn=data["local_asn"],
            )
        )
        if len(routers) > 1:
            raise BGPIntentError("Resolve duplicate BGP routers for this device and ASN before adding a peer.")
        router = require_operator_view(routers[0]) if routers else None
        new_router = router is None
        if router is not None:
            state = NSOBGPRouterState.objects.filter(management=management, asn_str=str(data["local_asn"].asn)).first()
            if state is None or not is_owned(state.status) or state.bgp_router_id != router.pk:
                raise BGPIntentError("Accept the router and its scope / AF membership before adding a BGP peer.")
            qualified_router(state)
            require_qualifying_ownership(state)
            if user is not None and not _can_change_bgp_router(user, state):
                raise PermissionDenied
        saves = []
        operations = []

        def save(instance, *, force_insert=False, natural_key=(), references=()):
            references = tuple(references)
            saves.append(
                planned_save(
                    instance,
                    force_insert=force_insert,
                    natural_key=natural_key,
                    references=references,
                )
            )
            operations.append((instance, force_insert, references))

        if router is None:
            router = BGPRouter(
                assigned_object_type=device_type,
                assigned_object_id=device.pk,
                asn=data["local_asn"],
                name=str(data["local_asn"].asn),
            )
            save(
                router,
                force_insert=True,
                natural_key=("assigned_object_type", "assigned_object_id", "asn"),
            )
        scope = (
            operator_lookup(BGPScope, router=router, vrf=data.get("vrf"), create_if_missing=True)
            if router.pk is not None
            else None
        )
        if scope is None:
            scope = BGPScope(router=router, vrf=data.get("vrf"))
            save(scope, force_insert=True, natural_key=("router", "vrf"))
        peer = BGPPeer(
            scope=scope,
            peer=data["peer"],
            name=None,
            remote_as=data.get("remote_as"),
            local_as=data.get("peer_local_as"),
            ttl=data.get("ttl"),
            enabled=data.get("enabled", True),
            password=data.get("password") or None,
            peer_group=data.get("peer_group"),
            source=data.get("source"),
            update_source=data.get("update_source"),
        )
        save(peer, force_insert=True, natural_key=("scope", "peer", "name"))
        peer_type = ContentType.objects.get_for_model(BGPPeer)
        address_families = data.get("address_families") or ["ipv4-unicast"]
        for value in address_families:
            address_family = (
                operator_lookup(BGPAddressFamily, scope=scope, address_family=value, create_if_missing=True)
                if scope.pk is not None
                else None
            )
            if address_family is None:
                address_family = BGPAddressFamily(scope=scope, address_family=value)
                save(
                    address_family,
                    force_insert=True,
                    natural_key=("scope", "address_family"),
                )
            peer_address_family = BGPPeerAddressFamily(
                assigned_object_type=peer_type,
                assigned_object_id=None,
                address_family=address_family,
                enabled=True,
            )
            save(
                peer_address_family,
                force_insert=True,
                natural_key=("assigned_object_type", "assigned_object_id", "address_family"),
                references=(("assigned_object_id", peer),),
            )
        if new_router:
            current_router_state = NSOBGPRouterState.objects.filter(
                management=management, asn_str=str(data["local_asn"].asn)
            ).first()
            if current_router_state is None:
                router_state = NSOBGPRouterState(
                    management=management,
                    asn_str=str(data["local_asn"].asn),
                    bgp_router=router,
                    router_id=str(router.router_id or ""),
                    status="accepted",
                    accepted_at=planned_at,
                )
                save(router_state, force_insert=True, natural_key=("management", "asn_str"))
            else:
                if is_owned(current_router_state.status):
                    raise BGPIntentError("Resolve the existing BGP router state for this ASN before adding a peer.")
                router_state = copy.copy(current_router_state)
                router_state.bgp_router = router
                router_state.router_id = str(router.router_id or "")
                router_state.status = "accepted"
                router_state.accepted_at = planned_at
                save(router_state)
        peer_identity = {
            "management": management,
            "asn_str": str(data["local_asn"].asn),
            "vrf_name": data["vrf"].name if data.get("vrf") else "",
            "peer_address_str": str(data["peer"].address).split("/")[0],
        }
        peer_intent = {
            "bgp_peer": peer,
            "status": "accepted",
            "accepted_at": planned_at,
            "last_sync_at": planned_at,
        }
        current_state = NSOBGPPeerState.objects.filter(**peer_identity).first()
        if current_state is None:
            state = NSOBGPPeerState(**peer_identity, **peer_intent)
            save(
                state,
                force_insert=True,
                natural_key=("management", "asn_str", "vrf_name", "peer_address_str"),
            )
        else:
            if is_owned(current_state.status):
                raise BGPIntentError("Resolve the existing BGP peer state for this address before adding a peer.")
            state = copy.copy(current_state)
            for field, value in peer_intent.items():
                setattr(state, field, value)
            save(state)
        plan = RendererMutationPlan.build(grant=OwnershipGrant("create"), saves=saves, planned_at=planned_at)
        with renderer_writes(plan) as writer:
            with suppress_intent_push():
                for instance, force_insert, references in operations:
                    for field_name, related in references:
                        setattr(instance, field_name, related.pk)
                    writer.save(instance, force_insert=force_insert)
            _schedule_intent_push((device.pk, "bgp"))
        return peer


class NSORoutePolicyCapabilityView(AuthorizedView):
    """Operator-facing capability matrix for one device's route-policy support.

    Lists, per ``(ned_id, sw_version)``, which route-map / community constructs this device
    supports — native / translated / skipped / unsupported, with the source (probe vs a real
    device rejection). Read is cache-only (no live probe); ``?refresh=1`` (or the "Check now"
    POST) forces a fresh probe. This is the browsable companion to the attach-time block and
    the per-object panel badge.
    """

    policy = MappingProxyType(
        {
            "get": EndpointPolicy(Management("view", "device_pk", by="device", device_view=True), "adapter_action"),
            "post": EndpointPolicy(Management("change", "device_pk", by="device"), "adapter_action"),
        }
    )

    def get(self, request, device_pk):  # noqa: D102
        refresh = request.GET.get("refresh") == "1"
        mgmt = self.target.management
        if refresh:
            # A forced probe touches the device: it needs the same authority as the POST.
            self.target.require("change")
        return render(request, "netbox_nso_plugin/route_policy_capabilities.html", self._context(mgmt, refresh))

    def post(self, request, device_pk):  # noqa: D102
        mgmt = self.target.management
        ctx = self._context(mgmt, refresh=True)
        if ctx["known"]:
            messages.success(request, f"Refreshed capabilities for {mgmt.device.name}.")
        else:
            messages.warning(request, "Could not determine capabilities (adapter unreachable or device not probed).")
        return redirect(_device_capabilities_url(mgmt.device_id))

    @staticmethod
    def _context(mgmt, refresh):
        from . import adapter_client as client

        result: dict = {"known": False, "ned_id": "", "sw_version": "", "elements": []}
        if mgmt.adapter_device_id:
            result = client.get_device_capability(mgmt.adapter_device_id, refresh=refresh)
        # The 'coverage' row is a meta marker ("not assessed"), not a flaggable construct —
        # lift it out of the per-scope table and into a banner.
        elements = [el for el in result.get("elements", []) if el.get("scope") != "coverage"]
        coverage_unknown = result.get("coverage_unknown") or any(
            el.get("scope") == "coverage" and el.get("status") == "unknown" for el in result.get("elements", [])
        )
        # source='read' rows (H3) are per-scope read-support facts fed by the live read probe —
        # a different axis from the route-policy constructs, so they get their own table and
        # never count into the flagged-construct summary.
        read_rows = sorted(
            (el for el in elements if el.get("source") == "read"), key=lambda el: str(el.get("scope", ""))
        )
        constructs = [el for el in elements if el.get("source") != "read"]
        scopes: dict[str, list] = {"community": [], "rm-set": [], "rm-match": []}
        for el in constructs:
            scopes.setdefault(el.get("scope", "other"), []).append(el)
        flagged = sum(1 for el in constructs if el.get("status") in ("skipped", "unsupported"))
        return {
            "mgmt": mgmt,
            "object": mgmt.device,
            "known": result.get("known", False),
            "coverage_unknown": coverage_unknown,
            "ned_id": result.get("ned_id", ""),
            "sw_version": result.get("sw_version", ""),
            "scopes": scopes,
            "total": len(constructs),
            "flagged": flagged,
            "read_rows": read_rows,
            "read_readable": sum(1 for el in read_rows if el.get("status") == "native"),
        }


class NSOVLANAttachView(AuthorizedView):
    """Attach an existing (shared) ipam.VLAN to this device — greenfield write path.

    The device↔VLAN link is the NSOVLANState overlay, *not* the VLAN group, so the
    same shared VLAN can be attached to several devices; renaming the VLAN then
    propagates to all of them (one ipam.VLAN, N overlays). GET shows a picker of
    VLANs not yet attached to this device; POST creates an *accepted* overlay (which
    pushes the owned VLAN intent), so the vid+name is written on the next Apply.
    """

    policy = _attach_policy()

    def get(self, request, device_pk):  # noqa: D102
        from ipam.models import VLAN

        mgmt = self.target.management
        attached = NSOVLANState.objects.filter(management=mgmt).values_list("vlan_id", flat=True)
        vlans = (
            VLAN.objects.restrict(request.user, "view")
            .exclude(pk__in=list(attached))
            .select_related("group")
            .order_by("vid")
        )
        return render(
            request,
            "netbox_nso_plugin/attach_vlan.html",
            {"mgmt": mgmt, "vlans": vlans, "object": mgmt.device},
        )

    def post(self, request, device_pk):  # noqa: D102
        import copy

        from django.utils import timezone
        from ipam.models import VLAN

        mgmt = self.target.management
        try:
            vlan_id = int(request.POST.get("vlan", ""))
        except (TypeError, ValueError):
            messages.error(request, "Select a valid VLAN.")
            return redirect(_device_nso_tab_url(mgmt.device_id))
        # An attach needs view on the shared VLAN; an excluded VLAN reads as unavailable.
        vlan = VLAN.objects.restrict(request.user, "view").filter(pk=vlan_id).first()
        if vlan is None:
            messages.error(request, "The selected VLAN is no longer available.")
            return redirect(_device_nso_tab_url(mgmt.device_id))

        current = NSOVLANState.objects.filter(management=mgmt, vlan=vlan).first()
        created = current is None
        now = timezone.now()
        state = (
            NSOVLANState(management=mgmt, vlan=vlan, status="accepted", accepted_at=now)
            if created
            else copy.copy(current)
        )
        if not created and state.status not in ("accepted", "deploying", "in_sync", "apply_failed"):
            state.status = "accepted"
            state.accepted_at = now
        state.last_sync_at = now

        from .intent_state import RendererTargetsChanged
        from .renderer_writer import (
            IntentPlanStaleError,
            RendererMutationPlan,
            planned_save,
            renderer_mirror_writes,
            renderer_writes,
        )

        update_fields = None if created else ("status", "accepted_at", "last_sync_at")
        plan = RendererMutationPlan.build(
            grant=OwnershipGrant("create"),
            saves=(
                planned_save(
                    state,
                    update_fields=update_fields,
                    force_insert=created,
                    natural_key=("management", "vlan"),
                ),
            ),
            planned_at=now,
        )
        mutation = renderer_writes(plan) if plan.changes_content else renderer_mirror_writes(plan)
        try:
            with mutation as writer:
                writer.save(state, update_fields=update_fields, force_insert=created)
        except (IntentPlanStaleError, RendererTargetsChanged):
            messages.error(request, "The selected VLAN is no longer available.")
            return redirect(_device_nso_tab_url(mgmt.device_id))
        messages.success(
            request, f"Attached VLAN {vlan.vid} ({vlan.name or '—'}) to {mgmt.device.name} — Apply to write it."
        )
        return redirect(_device_nso_tab_url(mgmt.device_id))


class NSOBFDInterfaceStateAcceptView(OverlayStateAcceptMixin):
    """Accept one BFD overlay; a missing native BFD interface is created with the accepted values."""

    policy = _accept_policy(NSOBFDInterfaceState)
    renderer_scope = "bfd"

    def native_writes(self, candidate):  # noqa: D102
        return _bfd_native_writes(candidate, create_only=True)


class NSOSnmpCommunityStateEditView(AuthorizedGenericView, generic.ObjectEditView):  # noqa: D101
    policy = generic_policy()
    queryset = NSOSnmpCommunityState.objects.all()
    form = NSOSnmpCommunityStateForm


class NSOSnmpV3UserStateEditView(AuthorizedGenericView, generic.ObjectEditView):  # noqa: D101
    policy = generic_policy()
    queryset = NSOSnmpV3UserState.objects.all()
    form = NSOSnmpV3UserStateForm


class NSOSnmpHostStateEditView(AuthorizedGenericView, generic.ObjectEditView):  # noqa: D101
    policy = generic_policy()
    queryset = NSOSnmpHostState.objects.all()
    form = NSOSnmpHostStateForm


class NSOSnmpSystemInfoStateEditView(AuthorizedGenericView, generic.ObjectEditView):  # noqa: D101
    policy = generic_policy()
    queryset = NSOSnmpSystemInfoState.objects.all()
    form = NSOSnmpSystemInfoStateForm


class NSOLoggingHostStateEditView(AuthorizedGenericView, generic.ObjectEditView):  # noqa: D101
    policy = generic_policy()
    queryset = NSOLoggingHostState.objects.all()
    form = NSOLoggingHostStateForm


class NSOLoggingLevelStateEditView(AuthorizedGenericView, generic.ObjectEditView):  # noqa: D101
    policy = generic_policy()
    queryset = NSOLoggingLevelState.objects.all()
    form = NSOLoggingLevelStateForm


class NSOInterfaceMtuStateEditView(AuthorizedGenericView, generic.ObjectEditView):  # noqa: D101
    policy = generic_policy()
    queryset = NSOInterfaceMtuState.objects.all()
    form = NSOInterfaceMtuStateForm
