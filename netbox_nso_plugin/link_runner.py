# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""The adapter link of one management row (#1930, docs/design/adapter-link-job.md section 7).

A row owes link work while ``link_served < link_requested``. A database trigger bumps
``link_requested`` on every link input change; :func:`request_link` bumps it for every other
reason. One attempt claims the row under a DB-clock lease, sends one fenced request to the
adapter with no lock held, and records the answer under the claim token. Retirements of the
adapter device of a moved or deleted row, and of an orphan adapter device, run here too.

This module is the only caller of ``adapter_client.link_device`` and ``unlink_device`` and the
only writer of the link outcome fields, apart from the restore command.
"""

from __future__ import annotations

import collections
import dataclasses
import datetime
import enum
import logging
import time
import uuid

from django.db import connection, transaction
from django.db.models import F, Q

logger = logging.getLogger(__name__)

#: The management-row columns whose change makes link work owed (the demand trigger's list).
LINK_INPUT_FIELDS = (
    "device_id",
    "nso_instance_id",
    "nso_device_name",
    "manage_description",
    "manage_enabled",
    "auto_apply",
    "sync_before_apply",
    "onboard_status",
)
#: The columns whose change also sets the source fence (``source_rekey_pending``).
SOURCE_INPUT_FIELDS = ("device_id", "nso_instance_id", "nso_device_name")
LINK_SEQUENCE = "nso_link_seq"
#: One attempt's wall-clock budget: the link request timeout plus its connect and record time.
LINK_ATTEMPT_BUDGET_SECONDS = 50
#: Longer than one attempt, so that a live lease always outlives its own request.
LINK_LEASE = datetime.timedelta(minutes=5)
#: The backoff after an operator refusal (identity claimed, leftover, invalid request).
LINK_REFUSAL_RETRY = datetime.timedelta(minutes=30)
#: The backoff after a transient failure.
LINK_TRANSIENT_RETRY = datetime.timedelta(minutes=1)
MAX_LINK_RUNS_PER_RUN = 10
MAX_RETIREMENTS_PER_RUN = 10
#: The mass-offboard valve: at most this many orphan retirements are pending on one NSO instance.
MAX_PENDING_ORPHAN_RETIREMENTS = 10
#: At most this many orphan retirements are written in one pass, over all instances.
MAX_ORPHAN_WRITES_PER_PASS = 10
#: How long an automatic link request waits for a lock, in a page render and in the periodic pass.
DIVERGENT_REQUEST_LOCK_SECONDS = 2
#: The part of the pass's remaining time the divergence scan may use; the rest is for retirements and owed links.
DIVERGENCE_SCAN_SHARE = 0.5
_ADDRESS_ATTEMPTS = 3
_NEVER = datetime.datetime.min.replace(tzinfo=datetime.UTC)
_REFUSAL_REASONS = frozenset({"identity_claimed", "identity_leftover"})

_MESSAGES = {
    "identity_claimed": "The NSO device name is linked to another NetBox device in the adapter.",
    "identity_leftover": (
        "An adapter device without a NetBox link holds this NSO device name. "
        "Offboard it in the adapter, or change the NSO device name."
    ),
    "validation_error": "The adapter refused the link request. Check the NSO instance and the management addresses.",
    "link_stale": "The adapter holds newer link state for this device; the link runs again.",
    "device_busy": "The adapter device is busy with another operation; the link runs again.",
    "retry": "The adapter link targets changed during the request; the link runs again.",
    "active_oob_conflict": (
        "The device runs on its out-of-band address, which the link may not replace now; "
        "the link runs again after failback."
    ),
    "job_admission_exhausted": "The adapter could not admit the sync job; the link runs again.",
    "deadline": "The adapter did not answer the link request in time; the link runs again.",
}


class LinkResult(enum.StrEnum):
    """What one :func:`run_link` call did."""

    LINKED = "linked"
    REFUSED = "refused"
    FAILED = "failed"
    UNCERTAIN = "uncertain"
    SUPERSEDED = "superseded"
    NOT_OWED = "not_owed"
    PROVISIONING = "provisioning"
    BUSY = "busy"
    BACKOFF = "backoff"
    RETIRING = "retiring"
    PAUSED = "paused"
    ADDRESSES_CHANGED = "addresses_changed"
    GONE = "gone"


#: Results of an attempt that sent its request.
SENT_RESULTS = frozenset(
    {LinkResult.LINKED, LinkResult.REFUSED, LinkResult.FAILED, LinkResult.UNCERTAIN, LinkResult.SUPERSEDED}
)


@dataclasses.dataclass(frozen=True)
class LinkRun:
    """The adapter outcome of one attempt and whether NetBox recorded it."""

    result: LinkResult
    recorded: bool
    message: str = ""


@dataclasses.dataclass(frozen=True)
class ClaimedLink:
    """One claimed attempt: the only input :func:`_record` accepts. Only :func:`_claim` builds one."""

    management_pk: int
    device_id: int
    token: str
    target: dict
    cutoff: float

    def body(self) -> dict:
        """Return the wire body of the link request (api-contract.md, ``PUT .../link``)."""
        target = self.target
        return {
            "management_key": target["management_key"],
            "identity": {"nso_instance": target["nso_instance"], "nso_device_name": target["nso_device_name"]},
            "expected_device_id": target["expected_device_id"],
            "control": {
                "attributes": list(target["attributes"]),
                "auto_apply": target["auto_apply"],
                "sync_before_apply": target["sync_before_apply"],
                "primary_ip": target["primary_ip"],
                "oob_ip": target["oob_ip"],
            },
        }


@dataclasses.dataclass(frozen=True)
class _Answer:
    response: dict | None = None
    error: Exception | None = None


@dataclasses.dataclass(frozen=True)
class RetirementRun:
    """The outcome of one retirement attempt. ``complete`` means the row is gone."""

    complete: bool
    outcome: str


@dataclasses.dataclass(frozen=True)
class LinkStatus:
    """What the NSO tab and the tables show about one row's link."""

    pending: bool
    retiring: bool
    error: str


@dataclasses.dataclass
class RetirementBudget:
    """The retirement sends one periodic run may still make, shared by every caller in the run."""

    left: int = MAX_RETIREMENTS_PER_RUN

    def take(self) -> bool:
        if self.left <= 0:
            return False
        self.left -= 1
        return True


@dataclasses.dataclass
class LinkPassResult:
    """Counters of one periodic link pass."""

    requested: int = 0
    orphaned: int = 0
    retired: int = 0
    linked: int = 0


# ── Shared helpers ───────────────────────────────────────────────────────────


def _db_clock():
    """Read the database clock after the locks are held: both sides of a lease agree on it."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT clock_timestamp()")
        return cursor.fetchone()[0]


class _PassClock:
    """The database clock, read once at the start of a pass and carried on by this host's monotonic clock.

    A skip stamp then uses the clock of the attempt stamps without a query, also in the run's timeout handler.
    """

    def __init__(self):
        # Before the read: a slow answer then moves a stamp later, never earlier than the database time.
        self._read_at = time.monotonic()
        self.start = _db_clock()

    def now(self) -> datetime.datetime:
        return self.start + datetime.timedelta(seconds=time.monotonic() - self._read_at)


def allocate_link_seq() -> int:
    """Return the next link sequence value. Values strictly increase and are never reused."""
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT nextval('{LINK_SEQUENCE}')")  # noqa: S608 (a module constant, not input)
        return int(cursor.fetchone()[0])


def issued_link_seq() -> int:
    """Return the highest link sequence value already issued, without allocating one."""
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT last_value, is_called FROM {LINK_SEQUENCE}")  # noqa: S608 (a module constant)
        last_value, is_called = cursor.fetchone()
    return int(last_value) if is_called else int(last_value) - 1


def advance_link_seq(watermark: int) -> int:
    """Move the link sequence above *watermark* with ``nextval`` only, and return what it reached."""
    from django.core.management.base import CommandError

    from .drain import MAX_RESTORE_GAP
    from .outbox import PUSH_SEQ_ADVANCE_BATCH

    watermark = int(watermark)
    reached = issued_link_seq()
    if watermark - reached > MAX_RESTORE_GAP:
        raise CommandError(
            f"The adapter's link fence {watermark} is {watermark - reached} values ahead of the local link sequence"
        )
    while reached < watermark:
        step = min(watermark - reached, PUSH_SEQ_ADVANCE_BATCH)
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT max(nextval('{LINK_SEQUENCE}')) FROM generate_series(1, %s)",  # noqa: S608 (a constant)
                [step],
            )
            advanced = int(cursor.fetchone()[0])
        if advanced <= reached:
            raise CommandError(f"The link sequence advance stalled at {advanced}, below the adapter's {watermark}")
        reached = advanced
    return reached


def in_web_request() -> bool:
    """Return whether this code runs inside a web request; link work never nests in other contexts."""
    from netbox.context import current_request

    return current_request.get() is not None


def _identity(row) -> tuple[str, str]:
    return (row.nso_instance.adapter_instance_id, row.nso_device_name)


def invalidate_source_admissions(management) -> int:
    """Fence every in-flight family body of *management* before its source changes in the adapter."""
    from .models import NSOFamilyReadState
    from .read_gate import _RESET_FIELDS, delete_observations

    delete_observations(management)
    return NSOFamilyReadState.objects.filter(management=management).update(
        **_RESET_FIELDS,
        publication_sequence=F("publication_sequence") + 1,
    )


def _write(management, *, expected=None, **values) -> None:
    """Write lifecycle fields of one management row through the mirror permit, under its row lock.

    With *expected*, write only when the locked row still has those field values.
    """
    from .intent_state import update_mirror_fields

    update_mirror_fields(management, expected=expected, **values)


def request_link(management_pk: int) -> int | None:
    """Make link work owed for one row and return its new request number, or None when the row is gone.

    The unconditional way to ask for link work apart from the demand trigger; it also clears a
    backoff. :func:`request_divergent_link` is the conditional way.
    """
    from .models import NSODeviceManagement

    with transaction.atomic():
        # A counter-only UPDATE: it also runs inside a native writer's signal scope (a device address save).
        updated = NSODeviceManagement.objects.filter(pk=management_pk).update(
            link_requested=F("link_requested") + 1, link_retry_at=None
        )
        if not updated:
            return None
        return NSODeviceManagement.objects.filter(pk=management_pk).values_list("link_requested", flat=True).get()


def request_link_formed_under(device_id: int, adapter_device_id: int, control_seq: int) -> bool:
    """Request a link for a device's served row while it holds the binding and control state a refused delivery had.

    Owed work or a claim already brings a link, and a refused link keeps its backoff.
    """
    from .models import NSODeviceManagement

    # One conditional UPDATE: a link that records another binding or control state first makes it match nothing.
    return bool(
        NSODeviceManagement.objects.filter(
            device_id=device_id,
            adapter_device_id=adapter_device_id,
            link_control_seq=control_seq,
            onboard_status="",
            link_claim_token="",
            link_served=F("link_requested"),
        ).update(link_requested=F("link_requested") + 1)
    )


def request_divergent_link(management, *, deadline: float | None = None) -> bool:
    """Request a link for a served row whose adapter device diverged, only while the row is as *management* read it.

    The automatic request of a page render or the periodic pass. A row that changed after that read
    (newer demand, a claim, a refusal and its backoff) keeps its state. A lock wait that passes
    :data:`DIVERGENT_REQUEST_LOCK_SECONDS`, or the monotonic *deadline*, raises the lock-wait error,
    and the caller skips the row. Afterwards *management* holds the whole current row, unless the
    row was deleted or its device or NSO source changed.
    """
    from .jobs import lock_waits_until
    from .models import NSODeviceManagement

    limit = time.monotonic() + DIVERGENT_REQUEST_LOCK_SECONDS
    with lock_waits_until(limit if deadline is None else min(deadline, limit)), transaction.atomic():
        observed = (
            # of=self and no default ordering: ordering by the device FK would join and lock dcim_device.
            NSODeviceManagement.objects.select_for_update(of=("self",))
            .filter(
                pk=management.pk,
                onboard_status="",
                link_claim_token="",
                link_requested=management.link_requested,
                link_served=F("link_requested"),
                # The binding the caller compared: a read can move the epoch without new demand.
                adapter_device_id=management.adapter_device_id,
                adapter_source_epoch=management.adapter_source_epoch,
            )
            .order_by()
            .values_list("pk", flat=True)
            .first()
        )
        if observed is not None:
            # Under the same limit: a table lock can let the row lock through and still block the UPDATE.
            NSODeviceManagement.objects.filter(pk=management.pk).update(link_requested=F("link_requested") + 1)
        # In the transaction: a table lock queued behind it cannot hold the reload after the commit.
        try:
            management.refresh_if_same_source()
        except NSODeviceManagement.DoesNotExist:
            logger.info("Management row %s was deleted or rebound during its link check", management.pk)
    return observed is not None


def link_state(management) -> LinkStatus:
    """Project one row's link for display."""
    from .models import NSOLinkRetirement

    retiring = NSOLinkRetirement.objects.filter(management_key=management.pk).exists()
    return LinkStatus(
        pending=management.link_owed,
        retiring=retiring and management.link_owed,
        error=management.adapter_link_error,
    )


def current_adapter_device(management, devices_by_owner: dict) -> dict | None:
    """Return the adapter device that serves *management* now, or None when its link diverged.

    Current: exactly one adapter device is owned by the row's NetBox device, and its id, NSO
    identity and source epoch are the ones the row recorded.
    """
    owned = devices_by_owner.get(management.device_id) or []
    if len(owned) != 1:
        return None
    device = owned[0]
    if device.get("netbox_device_id") != management.device_id or device.get("id") != management.adapter_device_id:
        return None
    if (device.get("nso_instance"), device.get("nso_device_name")) != _identity(management):
        return None
    if device.get("source_epoch") != management.adapter_source_epoch:
        return None
    return device


# ── One attempt ──────────────────────────────────────────────────────────────


def run_link(management_pk: int, *, deadline: float, budget: RetirementBudget | None = None) -> LinkRun:
    """Run one link attempt for a row before the monotonic *deadline*: retire, claim, send, record.

    *budget* bounds the retirement sends of a periodic run; other callers send without a bound.
    """
    from .deployment import DeploymentQuiesced

    if not _run_management_retirements(management_pk, deadline=deadline, budget=budget):
        _stamp_attempt(management_pk)
        return LinkRun(LinkResult.RETIRING, True)
    try:
        claimed = _claim(management_pk, deadline=deadline)
    except DeploymentQuiesced:
        return LinkRun(LinkResult.PAUSED, True)
    if not isinstance(claimed, ClaimedLink):
        return claimed
    answer = _send(claimed)
    run, freed = _record_or_report(claimed, answer)
    if freed is not None:
        _free_identity(freed, exclude_pk=management_pk)
    if run.result is LinkResult.LINKED and run.recorded and in_web_request():
        _kick_outbox(claimed.device_id, deadline=deadline)
    return run


def _stamp_attempt(management_pk: int) -> None:
    """Move a row that waits for its retirements to the back of the pass rotation."""
    from .deployment import DeploymentQuiesced
    from .models import NSODeviceManagement

    try:
        _write(NSODeviceManagement(pk=management_pk), adapter_link_attempted_at=_db_clock())
    except DeploymentQuiesced:
        return


def _claim(management_pk: int, *, deadline: float) -> ClaimedLink | LinkRun:
    """Claim one owed row under the control footprint (L2, L4, L5, L6). No adapter call."""
    from .intent_state import RendererTargetsChanged
    from .management_lifecycle import _control_footprint
    from .models import NSODeviceManagement

    for _attempt in range(_ADDRESS_ATTEMPTS):
        device_id = NSODeviceManagement.objects.filter(pk=management_pk).values_list("device_id", flat=True).first()
        if device_id is None:
            return LinkRun(LinkResult.GONE, True)
        footprint = _control_footprint(device_id)
        if footprint is None:
            return LinkRun(LinkResult.GONE, True)
        try:
            claimed = _claim_locked(management_pk, device_id, footprint, deadline=deadline)
        except RendererTargetsChanged:
            # A footprint row was deleted or moved before the lock: read the footprint again.
            claimed = _ADDRESSES_MOVED
        if claimed is not _ADDRESSES_MOVED:
            return claimed
    return LinkRun(LinkResult.ADDRESSES_CHANGED, True)


_ADDRESSES_MOVED = object()


def _claim_locked(management_pk, device_id, footprint, *, deadline):
    from .intent_state import mirror_transaction
    from .models import NSODeviceManagement, NSOInstance, NSOLinkRetirement
    from .onboarding import device_mgmt_addresses

    with mirror_transaction(footprint):
        row = (
            NSODeviceManagement.objects.select_related("device__primary_ip4", "device__primary_ip6", "device__oob_ip")
            .filter(pk=management_pk)
            .first()
        )
        if row is None:
            return LinkRun(LinkResult.GONE, True)
        if row.device_id != device_id:
            return _ADDRESSES_MOVED
        if row.onboard_status:
            return LinkRun(LinkResult.PROVISIONING, True)
        if not row.link_owed:
            return LinkRun(LinkResult.NOT_OWED, True)
        retirements = list(NSOLinkRetirement.objects.select_for_update().filter(management_key=row.pk))
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT adapter_instance_id FROM {NSOInstance._meta.db_table} WHERE id = %s FOR SHARE",
                [row.nso_instance_id],
            )
            adapter_instance_id = cursor.fetchone()[0]
        now = _db_clock()
        if row.link_claim_token and row.link_claimed_at is not None and row.link_claimed_at > now - LINK_LEASE:
            return LinkRun(LinkResult.BUSY, True)
        if row.link_retry_at is not None and row.link_retry_at > now:
            return LinkRun(LinkResult.BACKOFF, True)
        locked_addresses = {source.pk for source in footprint.source_rows if source.model_label == "ipam.ipaddress"}
        device = row.device
        current_addresses = {
            address for address in (device.primary_ip4_id, device.primary_ip6_id, device.oob_ip_id) if address
        }
        if not current_addresses <= locked_addresses:
            return _ADDRESSES_MOVED
        # The row is back on a device it was leaving: that retirement would remove the device it binds.
        returned = [
            retirement.pk
            for retirement in retirements
            if retirement.netbox_device_id == row.device_id
            and (not retirement.claim_token or retirement.claimed_at <= now - LINK_LEASE)
        ]
        NSOLinkRetirement.objects.filter(pk__in=returned).delete()
        if len(retirements) > len(returned):
            return LinkRun(LinkResult.RETIRING, True)
        if row.source_rekey_pending:
            invalidate_source_admissions(row)
        primary_ip, oob_ip = device_mgmt_addresses(device)
        target = {
            "request": row.link_requested,
            "seq": allocate_link_seq(),
            "netbox_device_id": row.device_id,
            "management_key": row.pk,
            "nso_instance": adapter_instance_id,
            "nso_device_name": row.nso_device_name,
            "expected_device_id": row.adapter_device_id,
            "attributes": sorted(row.managed_attributes),
            "auto_apply": row.auto_apply,
            "sync_before_apply": row.sync_before_apply,
            "primary_ip": primary_ip,
            "oob_ip": oob_ip,
        }
        token = uuid.uuid4().hex
        _write(row, link_claim_token=token, link_claimed_at=now, link_target=target, adapter_link_attempted_at=now)
        cutoff = min(deadline, time.monotonic() + LINK_ATTEMPT_BUDGET_SECONDS)
        return ClaimedLink(management_pk=row.pk, device_id=row.device_id, token=token, target=target, cutoff=cutoff)


def _send(claimed: ClaimedLink) -> _Answer:
    """Send the claimed request with no lock held, bounded by the attempt's cutoff."""
    from . import adapter_client
    from .delivery import SendDeadlineExceeded, _under_deadline

    target = claimed.target

    def call(_body):
        return adapter_client.link_device(target["netbox_device_id"], claimed.body(), link_seq=target["seq"])

    try:
        return _Answer(response=_under_deadline(call, claimed.cutoff)(None))
    except (adapter_client.AdapterError, SendDeadlineExceeded) as exc:
        return _Answer(error=exc)


def _reason(exc) -> str:
    detail = getattr(exc, "detail", None)
    reason = detail.get("reason") if isinstance(detail, dict) else None
    return reason if isinstance(reason, str) else str(getattr(exc, "code", "") or "")


def _classify_error(exc) -> tuple[LinkResult, str, datetime.timedelta]:
    """Map one failed link request to its result, its banner text and its backoff."""
    from .adapter_client import AdapterError, public_error_message

    if not isinstance(exc, AdapterError):
        return LinkResult.UNCERTAIN, _MESSAGES["deadline"], LINK_TRANSIENT_RETRY
    reason = _reason(exc)
    if exc.status_code == 409 and reason in _REFUSAL_REASONS:
        return LinkResult.REFUSED, _MESSAGES[reason], LINK_REFUSAL_RETRY
    if exc.status_code == 422:
        return LinkResult.REFUSED, _MESSAGES["validation_error"], LINK_REFUSAL_RETRY
    if exc.status_code in (409, 503) and reason in _MESSAGES:
        return LinkResult.FAILED, _MESSAGES[reason], LINK_TRANSIENT_RETRY
    if exc.status_code == 503 and exc.code == "job_admission_exhausted":
        return LinkResult.FAILED, _MESSAGES["job_admission_exhausted"], LINK_TRANSIENT_RETRY
    if exc.code == "request_limit" or (type(exc.status_code) is int and 400 <= exc.status_code < 500):
        return LinkResult.FAILED, public_error_message(exc), LINK_TRANSIENT_RETRY
    return LinkResult.UNCERTAIN, public_error_message(exc), LINK_TRANSIENT_RETRY


def _record_or_report(claimed: ClaimedLink, answer: _Answer) -> tuple[LinkRun, tuple | None]:
    """Record the answer; a record that cannot commit leaves the claim to expire and the work owed."""
    from django.db import DatabaseError

    try:
        return _record(claimed, answer)
    except DatabaseError:
        logger.exception("Could not record the adapter link answer for management row %s", claimed.management_pk)
        if answer.error is None:
            return LinkRun(LinkResult.LINKED, False), None
        result, message, _backoff = _classify_error(answer.error)
        return LinkRun(result, False, message), None


def _record(claimed: ClaimedLink, answer: _Answer) -> tuple[LinkRun, tuple | None]:
    """Record one answer under the claim token (L4 then L5). Return the run and an identity the answer freed."""
    from .apply_state import lock_device_intent_transaction, lock_order_scope
    from .models import NSODeviceManagement
    from .sync_cache import invalidate_delivery_baselines

    target = claimed.target
    with transaction.atomic(), lock_order_scope():
        lock_device_intent_transaction(claimed.device_id)
        row = (
            NSODeviceManagement.objects.select_for_update(of=("self",))
            .select_related("nso_instance", "device__primary_ip4", "device__primary_ip6", "device__oob_ip")
            .filter(pk=claimed.management_pk)
            .first()
        )
        if row is None:
            return LinkRun(_sent_result(answer), False), None
        if row.link_claim_token != claimed.token:
            logger.info("Discarded a link answer for management row %s: its claim was taken over", row.pk)
            return LinkRun(_sent_result(answer), False), None
        released = {"link_claim_token": "", "link_claimed_at": None}
        binding = (row.device_id, row.nso_instance.adapter_instance_id, row.nso_device_name)
        if binding != (target["netbox_device_id"], target["nso_instance"], target["nso_device_name"]):
            _write(row, **released)
            return LinkRun(LinkResult.SUPERSEDED, True), None
        now = _db_clock()
        if answer.error is not None:
            result, message, backoff = _classify_error(answer.error)
            logger.warning("Adapter link for management row %s: %s (%s)", row.pk, result, _reason(answer.error))
            if row.link_requested > target["request"]:
                # Newer demand arrived during the request: the old answer neither shows nor delays it.
                _write(row, **released)
                return LinkRun(result, True, message), None
            _write(row, **released, adapter_link_error=message, link_retry_at=now + backoff)
            return LinkRun(result, True, message), None
        response = answer.response
        values = {
            **released,
            "adapter_device_id": response["device_id"],
            "adapter_source_epoch": response["source_epoch"],
            "source_epoch_aware": True,
            "link_control_seq": response["control_link_seq"],
            "link_served": max(row.link_served, target["request"]),
            "link_retry_at": None,
            "adapter_link_error": "",
            "link_bound": {"nso_instance": target["nso_instance"], "nso_device_name": target["nso_device_name"]},
        }
        if row.link_requested == target["request"]:
            # A fence armed during the request (a rebuilt store) waits for a link that covers its demand.
            values["source_rekey_pending"] = False
        if (row.adapter_device_id, row.adapter_source_epoch) != (response["device_id"], response["source_epoch"]):
            invalidate_delivery_baselines(row.device_id)
            blanked = invalidate_source_admissions(row)
            values["reset_pending_source_epoch"] = response["source_epoch"] if blanked else None
        from dcim.models import Device

        from .onboarding import device_mgmt_addresses

        # Lock the device row after the management row; the next statement then reads an address save in flight.
        list(Device.objects.select_for_update(of=("self",)).filter(pk=row.device_id).values_list("pk", flat=True))
        device = Device.objects.select_related("primary_ip4", "primary_ip6", "oob_ip").get(pk=row.device_id)
        if list(device_mgmt_addresses(device)) != [target["primary_ip"], target["oob_ip"]]:
            values["link_requested"] = F("link_requested") + 1
        bound = row.link_bound or {}
        _write(row, **values)
        freed = None
        if bound and bound != values["link_bound"]:
            freed = (bound.get("nso_instance"), bound.get("nso_device_name"))
        return LinkRun(LinkResult.LINKED, True), freed


def _sent_result(answer: _Answer) -> LinkResult:
    return LinkResult.LINKED if answer.error is None else _classify_error(answer.error)[0]


def _free_identity(identity: tuple, *, exclude_pk: int | None = None) -> None:
    """Let rows that wait for a freed NSO identity retry on the next pass.

    The link that freed the identity is already recorded: a held row keeps its backoff, and the others still retry.
    """
    from .jobs import skipped_on_lock_timeout
    from .models import NSODeviceManagement

    instance_id, device_name = identity
    if not instance_id or not device_name:
        return
    rows = NSODeviceManagement.objects.filter(
        nso_instance__adapter_instance_id=instance_id, nso_device_name=device_name, link_retry_at__isnull=False
    )
    if exclude_pk is not None:
        rows = rows.exclude(pk=exclude_pk)
    for row in rows.order_by("pk"):
        # A refusal recorded after the read re-arms the backoff for its own reason: keep it.
        unchanged = {
            "nso_instance_id": row.nso_instance_id,
            "nso_device_name": row.nso_device_name,
            "link_retry_at": row.link_retry_at,
        }
        with skipped_on_lock_timeout(f"Freed identity kept the backoff of management row {row.pk}"):
            _write(row, expected=unchanged, link_retry_at=None)


def _kick_outbox(device_id: int, *, deadline: float) -> None:
    """Drain the device's parked intent before the link's monotonic *deadline* (web requests only)."""
    from . import drain

    def expired() -> bool:
        if time.monotonic() < deadline:
            return False
        logger.info("Intent outbox drain after the link left NetBox device %s to the outbox tick", device_id)
        return True

    try:
        if expired():
            return
        for scope in drain.pending_scopes(device_id):
            if expired():
                return
            drain.drain_key(device_id, scope, deadline_at=deadline)
    except Exception:  # noqa: BLE001 (the link committed; the periodic drain retries every parked key)
        logger.exception("Intent outbox drain after the link failed for NetBox device %s", device_id)


# ── The fast path ────────────────────────────────────────────────────────────


def schedule_fast_path(management_pk: int) -> None:
    """Run the row's link after this web request's transaction commits. Other contexts leave it to the pass."""
    if in_web_request():
        transaction.on_commit(lambda: _fast_path(management_pk))


def _fast_path(management_pk: int) -> None:
    """Run the link once, and once more when it is still owed. Never raise into the code that saved the row."""
    from .jobs import lock_waits_until
    from .models import LINK_OWED, NSODeviceManagement

    try:
        for _attempt in range(2):
            if not NSODeviceManagement.objects.filter(LINK_OWED, pk=management_pk).exists():
                return
            deadline = time.monotonic() + LINK_ATTEMPT_BUDGET_SECONDS
            # A web request: the lock waits end at the deadline too, also when the database sets no lock timeout.
            with lock_waits_until(deadline):
                run = run_link(management_pk, deadline=deadline)
            if run.result is not LinkResult.LINKED:
                return
    except Exception:  # noqa: BLE001 (an on_commit callback must not raise; the periodic pass runs the work)
        logger.exception("The adapter link fast path failed for management row %s", management_pk)


# ── Retirements ──────────────────────────────────────────────────────────────


def _run_management_retirements(management_pk: int, *, deadline: float, budget: RetirementBudget | None) -> bool:
    """Run the row's pending retirements of other devices in sequence order. Return False while one remains."""
    from .models import NSODeviceManagement, NSOLinkRetirement

    device_id = NSODeviceManagement.objects.filter(pk=management_pk).values_list("device_id", flat=True).first()
    pending = (
        NSOLinkRetirement.objects.filter(management_key=management_pk)
        .exclude(netbox_device_id=device_id)
        .order_by("link_seq")
        .values_list("pk", flat=True)
    )
    return all(
        run_retirement(retirement_id, deadline=deadline, budget=budget).complete for retirement_id in list(pending)
    )


def run_retirement(retirement_id: int, *, deadline: float, budget: RetirementBudget | None = None) -> RetirementRun:
    """Claim, send and record one retirement. Its sequence and operation id are fixed at write time."""
    from . import adapter_client
    from .delivery import SendDeadlineExceeded, _under_deadline
    from .deployment import DeploymentQuiesced, lock_mutation
    from .models import NSODeviceManagement, NSOLinkRetirement

    try:
        with transaction.atomic():
            lock_mutation()
            retirement = NSOLinkRetirement.objects.select_for_update().filter(pk=retirement_id).first()
            if retirement is None:
                return RetirementRun(True, "gone")
            if (
                retirement.management_key is not None
                and NSODeviceManagement.objects.filter(
                    pk=retirement.management_key, device_id=retirement.netbox_device_id
                ).exists()
            ):
                # The row is back on this device; its next claim drops the retirement (NB4).
                return RetirementRun(False, "returned")
            now = _db_clock()
            if (
                retirement.claim_token
                and retirement.claimed_at is not None
                and retirement.claimed_at > now - LINK_LEASE
            ):
                return RetirementRun(False, "busy")
            if retirement.retry_at is not None and retirement.retry_at > now:
                return RetirementRun(False, "backoff")
            if budget is not None and not budget.take():
                return RetirementRun(False, "deferred")
            token = uuid.uuid4().hex
            NSOLinkRetirement.objects.filter(pk=retirement_id).update(
                claim_token=token, claimed_at=now, attempted_at=now
            )
    except DeploymentQuiesced:
        return RetirementRun(False, "paused")
    body = {
        "retirement_id": retirement.pk,
        "management_key": retirement.management_key,
        "expected_keys": retirement.expected_keys,
    }

    def call(_body):
        return adapter_client.unlink_device(retirement.netbox_device_id, body, link_seq=retirement.link_seq)

    cutoff = min(deadline, time.monotonic() + LINK_ATTEMPT_BUDGET_SECONDS)
    try:
        answer = _Answer(response=_under_deadline(call, cutoff)(None))
    except (adapter_client.AdapterError, SendDeadlineExceeded) as exc:
        answer = _Answer(error=exc)
    from django.db import DatabaseError

    try:
        run = _record_retirement(retirement, token, answer)
    except DatabaseError:
        # The claim expires and the retirement runs again; an equal sequence replays its answer.
        logger.exception("Could not record retirement %s", retirement.pk)
        return RetirementRun(False, "not_recorded")
    if run.outcome == "retired" and retirement.nso_instance and retirement.nso_device_name:
        _free_identity((retirement.nso_instance, retirement.nso_device_name))
    return run


def _record_retirement(retirement, token: str, answer: _Answer) -> RetirementRun:
    from .models import NSOLinkRetirement

    with transaction.atomic():
        current = NSOLinkRetirement.objects.select_for_update().filter(pk=retirement.pk).first()
        if current is None or current.claim_token != token:
            return RetirementRun(current is None, "discarded")
        if answer.error is None:
            outcome = answer.response["outcome"]
            _journal_retirement(current, outcome, answer.response.get("device_id"))
            current.delete()
            logger.info("Retirement %s of NetBox device %s: %s", current.pk, current.netbox_device_id, outcome)
            return RetirementRun(True, outcome)
        if getattr(answer.error, "status_code", None) == 409 and _reason(answer.error) == "link_stale":
            # A newer operation owns the NetBox device: the retirement is complete.
            _journal_retirement(current, "link_stale", None)
            current.delete()
            return RetirementRun(True, "link_stale")
        _result, message, backoff = _classify_error(answer.error)
        NSOLinkRetirement.objects.filter(pk=current.pk).update(
            claim_token="", claimed_at=None, retry_at=_db_clock() + backoff, last_error=message
        )
        logger.warning("Retirement %s of NetBox device %s failed: %s", current.pk, current.netbox_device_id, message)
        return RetirementRun(False, "failed")


def _journal_retirement(retirement, outcome: str, adapter_device_id) -> None:
    """Record a terminal retirement outcome on the NetBox device's journal, in the transaction that records it."""
    from dcim.models import Device
    from extras.models import JournalEntry

    device = Device.objects.filter(pk=retirement.netbox_device_id).first()
    if device is None:
        return
    name = retirement.nso_device_name or "unknown"
    reason = (
        "no NSO management record owns it"
        if retirement.management_key is None
        else f"its NSO management record {retirement.management_key} moved to another device or was deleted"
    )
    if outcome == "retired" and adapter_device_id is not None:
        text = (
            f"The NSO adapter offboarded its device {adapter_device_id} (NSO name {name}) for this NetBox "
            f"device, because {reason}. Its adapter-side mirror and intent were removed. "
            "Manage the device in NSO again to onboard it."
        )
    elif outcome == "retired":
        text = (
            f"The NSO adapter retired the link of this NetBox device (NSO name {name}), because {reason}. "
            "The adapter held no device for it, so nothing was offboarded now."
        )
    elif outcome == "superseded":
        text = (
            f"The NSO adapter kept its device for this NetBox device (NSO name {name}): a newer link holds it. "
            "This retirement offboarded nothing."
        )
    else:
        text = (
            f"The NSO adapter refused a retirement for this NetBox device (NSO name {name}): newer link state "
            "holds the NetBox device. An earlier attempt of this retirement may already have offboarded the "
            "adapter device."
        )
    JournalEntry.objects.create(assigned_object=device, kind="warning", created_by=None, comments=text)


def inventory_entry_problem(device: dict) -> str | None:
    """Return why one adapter inventory entry cannot prove an orphan, or None when it can."""
    instance = device.get("nso_instance")
    if not isinstance(instance, str) or not instance:
        return "it has no NSO instance"
    if "link_key" not in device:
        return "it has no link key"
    key = device["link_key"]
    if key is None:
        return None
    if not isinstance(key, dict):
        return "its link key is not an object"
    if key.get("kind") == "management" and type(key.get("management_key")) is int:
        return None
    if key.get("kind") == "provision" and isinstance(key.get("provision_attempt_id"), str):
        return None
    return "its link key has an unknown shape"


def _orphan_caps(devices_by_owner: dict, managed_instances: set) -> dict:
    """Return the orphan retirements each NSO instance may have pending: half its inventory at most."""
    inventory: dict = {}
    for devices in devices_by_owner.values():
        for device in devices:
            instance = device.get("nso_instance")
            if isinstance(instance, str) and instance:
                inventory[instance] = inventory.get(instance, 0) + 1
    unguarded = sorted(instance for instance in inventory if instance not in managed_instances)
    if unguarded:
        logger.warning(
            "Link pass skipped the orphans of NSO instances %s: the adapter lists devices, but no management row "
            "uses the instance",
            unguarded,
        )
    return {instance: count // 2 for instance, count in inventory.items() if instance in managed_instances}


def _write_orphan_retirements(devices_by_owner: dict, *, deadline: float) -> int:
    """Write a retirement for each adapter device that no management row owns, within the valve."""
    from .apply_state import lock_device_intent_transaction, lock_order_scope
    from .models import NSODeviceManagement, NSOInstance, NSOLinkRetirement, NSOProvisionTombstone

    managed_instances = set(
        NSOInstance.objects.filter(managed_devices__isnull=False).values_list("adapter_instance_id", flat=True)
    )
    # The valve bounds the pending retirements per instance, so lagging sends cannot let later passes add more.
    pending = collections.Counter(
        NSOLinkRetirement.objects.filter(management_key__isnull=True).values_list("nso_instance", flat=True)
    )
    caps = {
        instance: min(half, MAX_PENDING_ORPHAN_RETIREMENTS) - pending[instance]
        for instance, half in _orphan_caps(devices_by_owner, managed_instances).items()
    }
    excluded = (
        set(NSODeviceManagement.objects.values_list("device_id", flat=True))
        | set(NSOLinkRetirement.objects.values_list("netbox_device_id", flat=True))
        | set(NSOProvisionTombstone.objects.filter(state="open").values_list("netbox_device_id", flat=True))
    )
    written = 0
    held: dict = {}
    deferred = 0
    for owner in sorted(set(devices_by_owner) - excluded):
        devices = devices_by_owner[owner]
        if len(devices) != 1:
            logger.warning(
                "Link pass skipped NetBox device %s: the adapter lists %d devices for it", owner, len(devices)
            )
            continue
        device = devices[0]
        problem = inventory_entry_problem(device)
        if problem is not None:
            logger.warning(
                "Link pass skipped adapter device %s of NetBox device %s: %s", device.get("id"), owner, problem
            )
            continue
        instance = device["nso_instance"]
        if instance not in caps:
            continue
        if caps[instance] <= 0:
            held[instance] = held.get(instance, 0) + 1
            continue
        if written >= MAX_ORPHAN_WRITES_PER_PASS:
            deferred += 1
            continue
        if time.monotonic() >= deadline:
            logger.info("Link pass stopped its orphan pass at its deadline")
            break
        with transaction.atomic(), lock_order_scope():
            lock_device_intent_transaction(owner)
            if (
                NSODeviceManagement.objects.filter(device_id=owner).exists()
                or NSOLinkRetirement.objects.filter(netbox_device_id=owner).exists()
                or NSOProvisionTombstone.objects.filter(state="open", netbox_device_id=owner).exists()
            ):
                continue
            NSOLinkRetirement.objects.create(
                management_key=None,
                netbox_device_id=owner,
                expected_keys=[device["link_key"]],
                link_seq=allocate_link_seq(),
                nso_instance=instance,
                nso_device_name=device.get("nso_device_name") or "",
            )
        caps[instance] -= 1
        written += 1
        logger.warning("Link pass retires orphan adapter device %s of NetBox device %s", device.get("id"), owner)
    for instance, count in sorted(held.items()):
        logger.warning(
            "Link pass held back %d orphan adapter devices of NSO instance %r: its pending retirements reached "
            "half of its inventory or %d",
            count,
            instance,
            MAX_PENDING_ORPHAN_RETIREMENTS,
        )
    if deferred:
        logger.info("Link pass wrote %d orphan retirements; %d more wait for the next pass", written, deferred)
    return written


def fence_restored_links() -> int:
    """Make every row owe a link, and fence every mapped row, before a restore opens the gate.

    A restored row can carry a served link and a clear source fence for an older binding, so a
    read before its next link could adopt a newer source's body. Retirement leases clear too.
    """
    from .models import NSODeviceManagement, NSOLinkRetirement

    with transaction.atomic():
        NSOLinkRetirement.objects.update(claim_token="", claimed_at=None, retry_at=None)
        rows = list(NSODeviceManagement.objects.select_for_update().order_by("pk"))
        for row in rows:
            values = {
                "link_claim_token": "",
                "link_claimed_at": None,
                "link_retry_at": None,
                "link_requested": F("link_requested") + 1,
            }
            if row.adapter_device_id is not None:
                values["source_rekey_pending"] = True
                invalidate_source_admissions(row)
            _write(row, **values)
    return len(rows)


# ── The periodic pass ────────────────────────────────────────────────────────


def index_by_owner(devices) -> dict:
    """Index one adapter inventory by the NetBox device that owns each device."""
    by_owner: dict = {}
    for device in devices:
        owner = device.get("netbox_device_id")
        if type(owner) is int:
            by_owner.setdefault(owner, []).append(device)
    return by_owner


def drain_link_requests(snapshot: tuple, *, deadline: float, rotation: dict) -> LinkPassResult:
    """Run one periodic link pass inside the job's *deadline*.

    *snapshot* is the ``(rows, by_id, by_owner)`` triple of ``sync_cache._snapshot``: management
    rows read before the adapter inventory, and that inventory (None when it was not read). With
    an inventory: request a link for every served row whose adapter device diverged, and retire
    orphan adapter devices within the valve. Then run due retirements and owed links, least
    recently attempted first. All retirement sends of the run share one budget.
    """
    from .jobs import skipped_on_lock_timeout

    rows, _by_id, devices_by_owner = snapshot
    result = LinkPassResult()

    def in_time() -> bool:
        # Each stage starts with plain reads, which no lock bound limits: none starts after the deadline.
        return time.monotonic() < deadline

    if devices_by_owner is not None and in_time():
        scan_deadline = time.monotonic() + (deadline - time.monotonic()) * DIVERGENCE_SCAN_SHARE
        result.requested = _request_divergent(rows, devices_by_owner, deadline=scan_deadline, rotation=rotation)
        if in_time():
            with skipped_on_lock_timeout("Link pass skipped its orphan pass"):
                result.orphaned = _write_orphan_retirements(devices_by_owner, deadline=deadline)
    budget = RetirementBudget()
    if in_time():
        result.retired = _run_due_retirements(deadline, budget, rotation)
    if in_time():
        result.linked = _run_owed_links(deadline, rotation, budget)
    return result


def _request_divergent(rows, devices_by_owner: dict, *, deadline: float, rotation: dict) -> int:
    """Request a link for each served row whose adapter device diverged.

    *rows* were read before the inventory, so a link served after the inventory read keeps its newer
    request number, and the conditional request leaves that row alone. A row whose lock wait timed
    out moves behind the others in the next pass (``rotation["divergence_skipped"]``), so locked rows
    cannot hold the rest of the scan on every pass. So does a row that the run's timeout interrupts.
    """
    from .jobs import _RunTimedOut, skipped_on_lock_timeout

    requested = 0
    served = [
        row
        for row in rows
        if not row.onboard_status and not row.link_claim_token and row.link_served == row.link_requested
    ]
    current = {row.pk for row in served}
    clock = _PassClock()
    skipped = {
        int(pk): datetime.datetime.fromisoformat(at) for pk, at in rotation.get("divergence_skipped", {}).items()
    }

    def keep_skips():
        # Also at each skip, so that the run's timeout recovery records it.
        rotation["divergence_skipped"] = {str(pk): at.isoformat() for pk, at in skipped.items() if pk in current}

    for row in sorted(served, key=lambda row: (skipped.get(row.pk, _NEVER), row.pk)):
        if current_adapter_device(row, devices_by_owner) is not None:
            continue
        if time.monotonic() >= deadline:
            logger.info("Link pass stopped its divergence check at its deadline")
            break
        finished = False
        try:
            with skipped_on_lock_timeout(f"Link pass skipped management row {row.pk}"):
                requested += int(request_divergent_link(row, deadline=deadline))
                finished = True
        except _RunTimedOut:
            skipped[row.pk] = clock.now()
            keep_skips()
            raise
        if not finished:
            skipped[row.pk] = clock.now()
            keep_skips()
    keep_skips()
    return requested


def _run_due_retirements(deadline: float, budget: RetirementBudget, rotation: dict) -> int:
    """Run the head retirement of each row and every orphan retirement, least recently attempted first.

    A retirement whose lock wait timed out moves behind the others in the next pass
    (``rotation["retirement_skipped"]``). So does a retirement that the run's timeout interrupts.
    """
    from .jobs import _RunTimedOut, skipped_on_lock_timeout
    from .models import NSOLinkRetirement

    clock = _PassClock()
    now = clock.start
    stale_lease = now - LINK_LEASE
    heads = {}
    for retirement in NSOLinkRetirement.objects.order_by("link_seq"):
        # A row's retirements run in sequence order: only its lowest one is due.
        heads.setdefault(retirement.management_key or ("orphan", retirement.pk), retirement)
    due = [
        retirement
        for retirement in heads.values()
        if not (retirement.claim_token and retirement.claimed_at is not None and retirement.claimed_at > stale_lease)
        and not (retirement.retry_at is not None and retirement.retry_at > now)
    ]
    current = {retirement.pk for retirement in heads.values()}
    skipped = {
        int(pk): datetime.datetime.fromisoformat(at) for pk, at in rotation.get("retirement_skipped", {}).items()
    }

    def keep_skips():
        # Also at each skip, so that the run's timeout recovery records it.
        rotation["retirement_skipped"] = {str(pk): at.isoformat() for pk, at in skipped.items() if pk in current}

    due.sort(
        key=lambda retirement: (
            max(retirement.attempted_at or _NEVER, skipped.get(retirement.pk, _NEVER)),
            retirement.link_seq,
        )
    )
    completed = 0
    for retirement in due:
        if budget.left <= 0 or time.monotonic() >= deadline:
            break
        finished = False
        try:
            with skipped_on_lock_timeout(f"Link pass skipped retirement {retirement.pk}"):
                completed += int(run_retirement(retirement.pk, deadline=deadline, budget=budget).complete)
                finished = True
        except _RunTimedOut:
            skipped[retirement.pk] = clock.now()
            keep_skips()
            raise
        if not finished:
            skipped[retirement.pk] = clock.now()
            keep_skips()
    keep_skips()
    return completed


def _run_owed_links(deadline: float, rotation: dict, budget: RetirementBudget) -> int:
    from django.db import OperationalError

    from .jobs import _RunTimedOut, lock_wait_timed_out
    from .models import LINK_OWED, NSODeviceManagement

    clock = _PassClock()
    now = clock.start
    eligible = (
        NSODeviceManagement.objects.filter(LINK_OWED)
        .filter(Q(link_retry_at__isnull=True) | Q(link_retry_at__lte=now))
        .filter(Q(link_claim_token="") | Q(link_claimed_at__lte=now - LINK_LEASE))
        .values_list("pk", "adapter_link_attempted_at")
    )
    skipped = {int(pk): datetime.datetime.fromisoformat(at) for pk, at in rotation.get("lock_skipped", {}).items()}
    ordered = sorted(eligible, key=lambda item: (max(item[1] or _NEVER, skipped.get(item[0], _NEVER)), item[0]))

    def skip(pk):
        skipped[pk] = clock.now()
        rotation["lock_skipped"] = {str(key): at.isoformat() for key, at in skipped.items()}

    linked = 0
    for index, (pk, _attempted_at) in enumerate(ordered):
        if index >= MAX_LINK_RUNS_PER_RUN or time.monotonic() >= deadline:
            logger.info("Link pass deferred %d owed rows to the next run", len(ordered) - index)
            break
        try:
            run = run_link(pk, deadline=deadline, budget=budget)
        except _RunTimedOut:
            skip(pk)
            raise
        except OperationalError as exc:
            if not lock_wait_timed_out(exc):
                raise
            skip(pk)
            logger.warning("Link pass skipped management row %s: its lock wait timed out", pk)
            continue
        linked += int(run.result is LinkResult.LINKED and run.recorded)
    owed = {pk for pk, _attempted_at in ordered}
    rotation["lock_skipped"] = {str(key): at.isoformat() for key, at in skipped.items() if key in owed}
    return linked
