# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""#1503 Appendix O: the claim protocol and the drain pass over the durable outbox.

The outbox records what an operator transaction did; this is what turns those records into
one request and settles it. A claim is one short REPEATABLE READ transaction: it locks the
key's state row, folds every unconsumed entry, renders the body under the same snapshot,
allocates the logical operation id and commits. The send then runs with no transaction open
and no row held, and a second short transaction records the outcome under a compare-and-set
on that id.

The snapshot bracket is the point of the isolation level: under READ COMMITTED the fold and
the render see different worlds, so a deletion committing between them produces a body that
omits a route while carrying no authority for it, and the adapter detaches it. One snapshot
makes the concurrently committed deletion invisible to both, so the entry stays unconsumed
and the next claim ships it with the body that omits it.

A failed attempt is REPLAYED, never reallocated: the sequence names the operation, not the
attempt, so the far side can admit a retry against its receipt and answer a lost response
with the stored one. Only two things return a consumed row to unconsumed, and both are
here: :func:`abandon` and the restore rebase Appendix O's later chunk owns.

Two of the eighteen delivery keys hold no receipt and so may never be replayed at all. They
take the claim-less path of :func:`_deliver_direct` (the Rev 15 split, §7.1).
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import itertools
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar

from django.db import IntegrityError, OperationalError, connection, transaction

from . import delivery
from .deployment import DeploymentQuiesced
from .deployment import guarded as _deployment_guarded
from .deployment import operation as _deployment_operation
from .outbox import (
    CONTRIBUTION_KIND_ORDINARY,
    OP_REVOKE,
    advance_push_seq,
    allocate_push_seq,
    fold_state_transitions,
    fold_transitions,
    issued_push_seq,
    reduce_transitions,
    route_id_of,
    triple_of,
)

logger = logging.getLogger(__name__)

#: How long a claim's lease runs before a scavenger may take it over. Longer than any
#: sender's total deadline, so a live sender is never robbed of its own operation.
LEASE = datetime.timedelta(minutes=10)
#: Total wall clock one send may take. The client's ``(connect, read)`` tuple is not a
#: deadline: it measures the gap between bytes, so a dripping response resets it forever.
SEND_DEADLINE = datetime.timedelta(minutes=2)
#: Keys one drain pass may claim. It bounds KEYS, never a fold: a truncated fold would ship
#: a body without the authority for what the body already omits.
DRAIN_BATCH = 20
#: Synchronous redrains after a success, for latency only. The tick guarantees the rest.
DRAIN_CHAIN_MAX = 4
#: Largest sequence gap one restore may burn automatically. A larger far-side watermark
#: needs operator investigation instead of an unbounded walk through a NO CYCLE sequence.
MAX_RESTORE_GAP = 10_000_000
#: How long a forced call waits for an active claim before failing fast.
FORCE_WAIT = datetime.timedelta(seconds=5)
_FORCE_POLL = 0.2
_RETRIES = 3
# serialization_failure, deadlock_detected, unique_violation: all mean "retry the whole
# transaction", because a retry resumes on a snapshot the fold agrees with.
_RETRYABLE_SQLSTATES = {"40001", "40P01", "23505"}
# query_canceled: the fold outgrew the statement budget, which compaction is what fixes.
_STATEMENT_TIMEOUT = "57014"

NOTHING = "nothing"
REFUSED = "refused"
PARKED = "parked"
ABANDONED = "abandoned"
SUCCEEDED = "succeeded"
_PARKED_SEND = object()
_ABANDONED_SEND = object()
FAILED = "failed"
SUPERSEDED = "superseded"
UNACKNOWLEDGED = "unacknowledged"
REJECTED = "rejected"

WITHHELD = "withheld"


@dataclasses.dataclass(frozen=True)
class SuccessfulPush:
    """A caller-owned receipt and the exact plugin-side intent identity it stored."""

    push_seq: int
    identity: str
    revision: int


_SUCCESSFUL_PUSHES: ContextVar[dict[str, SuccessfulPush] | None] = ContextVar("nso_successful_pushes", default=None)

#: Why a durable ``degraded_deletions`` record was written. Never cleared by a push outcome:
#: only the explicit operator acknowledgement clears either of them.
LEGACY_MARK_DOWNGRADED = "legacy_mark_downgraded"
PRE_FENCE_DETACH = "pre_fence_detach"

#: When one key's unacknowledged degradation record is large enough to warn an operator about.
DEGRADED_ALERT_COUNT = 50

#: What each reason means to an operator, who reads a banner rather than a constant.
DEGRADED_REASONS = {
    LEGACY_MARK_DOWNGRADED: "sent unmarked: an unmarked contributor folded in with the deletion",
    PRE_FENCE_DETACH: "detached before the fence opened: the adapter dropped the row it could not remove",
}

#: Adapter rejections PROVEN to have had no effect: the request unwound through the claim
#: guard's rollback before its single commit (O-A5). Only these may abandon a sent claim.
PROVEN_NO_EFFECT = ("fence_shut", "store_only_deletion")

#: The adapter's refusal of the BODY, at the boundary: every raise site precedes the first
#: statement of the request's own transaction, so it is proven no-effect by the same rule.
BOUNDARY_REJECTION = "validation_error"

#: The adapter's delivery conflicts (api-contract "Delivery conflicts"): raised after receipt
#: admission and rolled back, so the request had no effect and its replay meets the same refusal.
DELIVERY_CONFLICTS = ("apply_unexecutable", "interface_proof_conflict")
#: The adapter refused a new delivery formed under another link control state (#1930).
LINK_NOT_READY = "link_not_ready"
#: How long a refused request that carries deletion authority waits before the tick resends it.
#: It cannot wait for Apply: a store-only push refuses while deletion authority is queued.
REFUSED_RETRY = datetime.timedelta(hours=1)
_CAPTURE_OUTCOME_FIELDS = ("last_success_identity", "last_success_at", "last_error_code", "last_error_at", "attempts")
_TAKEOVER_ABANDONED = object()


class ClaimBusy(Exception):
    """A forced call found an active claim and would not queue behind it."""


class ProtocolViolation(Exception):
    """A response that is not a partition of the claim it answers (§4.4)."""

    code = "nso_ack_not_a_partition"


class ClaimConflict(Exception):
    """The world changed under a claim: its exact-primary-key write hit a different count."""


class AuthorityPending(Exception):
    """A store-only claim was asked to carry deletion authority it can never deliver (§4.3(d))."""

    code = "nso_store_only_authority_pending"

    def __init__(self, message, *, management_id):
        super().__init__(message)
        self.management_id = management_id


class _CaptureRefused(Exception):
    """A local body validator refused capture before an HTTP request could run."""

    def __init__(self, failure, management, state, entry_ids, authority):
        super().__init__(str(failure))
        self.failure = failure
        self.management_id = management.pk
        self.mapping = mapping_epoch(management)
        self.source_epoch = management.adapter_source_epoch
        self.revision = state.claim_revision
        self.entry_ids = tuple(entry_ids)
        self.authority = authority
        self.outcome = tuple(getattr(state, field) for field in _CAPTURE_OUTCOME_FIELDS)


@dataclasses.dataclass(frozen=True)
class ClaimFlags:
    """The validated delivery semantics persisted with one active claim."""

    mode: str
    marking_mode: str
    mark_any: bool
    force: bool

    def __post_init__(self):
        if self.mode not in {delivery.MODE_NORMAL, delivery.MODE_STORE_ONLY, delivery.MODE_BACKFILL_ONLY}:
            raise ValueError(f"unknown claim mode {self.mode!r}")
        if self.marking_mode not in {delivery.MARKING_QUERY_FLAG, delivery.MARKING_PER_OBJECT}:
            raise ValueError(f"unknown marking mode {self.marking_mode!r}")
        if type(self.mark_any) is not bool or type(self.force) is not bool:
            raise ValueError("claim mark_any and force flags must be booleans")

    @classmethod
    def from_json(cls, value):
        """Decode the exact JSON shape stored in ``claim_flags``."""
        fields = {field.name for field in dataclasses.fields(cls)}
        if not isinstance(value, dict) or set(value) != fields:
            raise ValueError(f"claim flags must contain exactly {sorted(fields)}")
        return cls(**value)

    def as_json(self) -> dict:
        """Return the canonical JSON shape stored in ``claim_flags``."""
        return dataclasses.asdict(self)


@contextmanager
def capture_successful_pushes():
    """Collect each caller-owned claim that settles successfully inside this block."""
    pushed: dict[str, SuccessfulPush] = {}
    token = _SUCCESSFUL_PUSHES.set(pushed)
    try:
        yield pushed
    finally:
        _SUCCESSFUL_PUSHES.reset(token)


@dataclasses.dataclass
class Claim:
    """One logical operation: the request, its authority, and the id it is admitted under."""

    device_id: int
    scope: str
    adapter_device_id: int
    push_seq: int
    payload: object
    #: Plugin-side, mode-bearing: the acknowledged baseline an unchanged claim drops against.
    identity: str
    #: Durable content revision read in the same snapshot as ``payload``.
    revision: int
    deletions: list
    mark: bool | None
    mark_any: bool
    mode: str
    marking_mode: str
    rendered: object
    replayed: bool = False
    #: The link control sequence the claim was formed under (#1930); every send carries it.
    link_control_seq: int | None = None

    def __post_init__(self):
        ClaimFlags(self.mode, self.marking_mode, self.mark_any, False)
        if type(self.revision) is not int or self.revision < 0:
            raise ValueError("claim revision must be a non-negative integer")


@dataclasses.dataclass
class Acknowledgement:
    """Whether a response acknowledges a claim's authority exactly, and which ids it named."""

    exact: bool
    acknowledged: frozenset = frozenset()
    reason: str = ""


# ── Plumbing ──────────────────────────────────────────────────────────────────


def _refuse_in_transaction(what: str) -> None:
    """Refuse a drain-side operation nested in a caller's transaction.

    The claim runs at REPEATABLE READ, which PostgreSQL only accepts before any statement of
    a transaction, and the send must hold no lock at all. Both are impossible inside a
    caller's block, so this refuses rather than silently degrading to the caller's isolation.
    """
    if connection.in_atomic_block:
        raise RuntimeError(f"the intent outbox {what} must run outside an open transaction")


def _db_now():
    """Read the database clock, the only clock both sides of the lease agree on."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT now()")
        return cursor.fetchone()[0]


def _retryable(exc) -> bool:
    return getattr(exc.__cause__, "sqlstate", None) in _RETRYABLE_SQLSTATES


def _repeatable_read(work):
    """Run *work* in one REPEATABLE READ transaction, retrying the WHOLE transaction.

    A serialization failure can surface at the state-row lock or at an entry lock taken
    after waiting behind compaction, so retrying anything narrower would resume on a
    snapshot the fold no longer agrees with. Exhaustion leaves every row untouched and the
    tick supplies the next attempt.
    """
    for attempt in range(1, _RETRIES + 1):
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                return work()
        except (OperationalError, IntegrityError) as exc:
            if attempt == _RETRIES or not _retryable(exc):
                raise
            logger.info("intent outbox claim retried after %s (attempt %s)", type(exc).__name__, attempt)
    raise AssertionError("unreachable: the retry loop either returns or raises")


def _lock_state(device_id, scope):
    """Take the key's state row FOR UPDATE, creating it on demand.

    This row is the mutual-exclusion point of every drain-side operation (claim, outcome,
    abandon and compaction alike), so "never touches a row carrying a push_seq" is a lock
    rather than a predicate two readers can both satisfy.

    ``of=("self",)`` and the cleared ordering are load-bearing: ``Meta.ordering`` names the
    ``device`` FK, which orders by the RELATED model's ordering and so joins ``dcim_device``,
    and an unqualified ``select_for_update`` locks every joined table. That would take FOR
    UPDATE on the device row and block every operator transaction inserting anything that
    references it, the outbox entry included.
    """
    from .models import NSOIntentOutboxState

    rows = NSOIntentOutboxState.objects.select_for_update(of=("self",)).order_by()
    state = rows.filter(device_id=device_id, scope=scope).first()
    if state is None:
        NSOIntentOutboxState.objects.create(device_id=device_id, scope=scope)
        state = rows.get(device_id=device_id, scope=scope)
    return state


def _unconsumed(device_id, scope):
    from .models import NSOIntentOutboxEntry

    return NSOIntentOutboxEntry.objects.filter(device_id=device_id, scope=scope, consumed_by_push_seq__isnull=True)


def _contribution_marks(rows) -> tuple[bool | None, bool]:
    """Fold deletion marks from the ordinary contribution partition only."""
    ordinary = [row for row in rows if row.kind == CONTRIBUTION_KIND_ORDINARY]
    return (
        all(row.mark_and for row in ordinary) if ordinary else None,
        any(row.mark_any for row in ordinary),
    )


def _intent_revision(device_id, scope) -> int:
    """Lock and return the revision that brackets this claim's rendered snapshot.

    A renderer mutation that committed after the repeatable-read snapshot began updated
    this row. PostgreSQL then raises a serialization failure at ``FOR UPDATE`` and the
    outer claim retry starts with a fresh snapshot. A mutation that starts after this lock
    waits until the claim has folded and rendered.
    """
    from .models import NSOIntentRevision

    NSOIntentRevision.objects.get_or_create(device_id=device_id, scope=scope)
    revision = (
        NSOIntentRevision.objects.select_for_update(of=("self",)).order_by().get(device_id=device_id, scope=scope)
    )
    return int(revision.revision)


def _work_pending(state) -> bool:
    """Whether the key owes a send: an unconsumed entry, queued authority, or an open claim."""
    return (
        state.push_seq is not None or bool(state.queued_deletions) or _unconsumed(state.device_id, state.scope).exists()
    )


def request_identity(payload, *, mode, marking_mode, deletions, mark, epoch) -> str:
    """Return the identity of one request: its body, delivery modes, authority, and epoch.

    Two claims with the same identity are the same operation, which is what lets an unchanged
    save be dropped against the acknowledged baseline instead of re-sent. It is a PLUGIN-side
    fact and never leaves the plugin: the mode and the mark ride as query flags, so a body
    delivered store-only and the same body delivered normally are one wire digest and two
    identities, and dropping the second against the first would lose the delivery.

    *epoch* is the adapter mapping the body is delivered under (:func:`mapping_epoch`), and it
    is part of the identity for the same reason: a repaired link points the same body at a
    device that never received it, so an identity blind to the mapping would drop the delivery
    that mapping needs. Binding it here covers every writer of ``adapter_device_id`` at once.
    """
    material = {
        "payload": payload,
        "mode": mode,
        "marking_mode": marking_mode,
        "deletions": sorted(int(record["route_id"]) for record in deletions),
        # The flag as the wire carries it: no contributors and unmarked contributors are one
        # request, so they must be one identity or an unchanged save re-sends forever.
        "mark": bool(mark),
        "epoch": list(epoch),
    }
    return _sha256(material)


def refusal_fingerprint(identity: str, deletions) -> str:
    """Identify a refused request with its full deletion records, which the request identity omits."""
    return _sha256(
        {
            "request": identity,
            "deletions": sorted(delivery._wire_deletions(deletions), key=lambda record: record["route_id"]),
        }
    )


def mapping_epoch(mgmt) -> tuple:
    """Return the adapter a body is delivered to: its device row, and the store holding it.

    Appendix S's own epoch (``models.py``: the settlement cursor), for the same two events: a
    remapped device id and a rebuilt store both leave the far side holding nothing the
    acknowledged baseline can speak for.

    The OBSERVED incarnation is read ahead of the adopted one, because ``adapter_incarnation``
    is written only where a gated read publication adopts the new pair. A store rebuilt under
    the same numeric device id changes nothing else the row carries, so an epoch taken from the
    adopted field alone stays the dead store's for the whole adoption window: an unchanged save
    draining there matches the baseline, is retired with no request, and nothing re-enqueues
    it. The observed marker is the same fact recorded earlier, and it is the only one recorded
    at all for a pair the gate refuses to adopt, which an equal-born rebuild leaves forever.
    """
    return (mgmt.adapter_device_id, mgmt.reset_pending_incarnation or mgmt.adapter_incarnation or "")


def wire_digest(body) -> str:
    """Return the digest of the exact JSON body sent, which is what the receipt names (§4.4).

    The adapter computes its ``request_digest`` from the raw body it received, so this is
    the only value a receipt's digest can be compared against. It is DERIVED rather than
    stored: the claim already persists the payload it sent, and the envelope around it
    belongs to the scope's endpoint, so storing a digest of the two would be storing a
    value the row already determines.
    """
    if not isinstance(body, bytes):
        raise TypeError("wire_digest requires the serialized request bytes")
    return hashlib.sha256(body).hexdigest()


def _sha256(material) -> str:
    return delivery.canonical_fingerprint(material)


# ── The claim ─────────────────────────────────────────────────────────────────


def claim(device_id, scope, *, mode=delivery.MODE_NORMAL, force=False) -> Claim | None:
    """Form or replay the key's logical operation, and return it, or ``None`` if none is owed."""
    _refuse_in_transaction("claim")
    from .renderer_audit import audit_renderer_scopes

    audit_renderer_scopes(
        device_id,
        (scope,),
        trigger="drain.claim",
        pre_capture=True,
        deadline=_send_clock() + SEND_DEADLINE.total_seconds(),
    )
    return _claim_after_audit(device_id, scope, mode=mode, force=force)


def _claim_after_audit(device_id, scope, *, mode, force) -> Claim | None:
    """Capture one claim after its public or drain-level audit has completed."""
    claimed = _TAKEOVER_ABANDONED
    while claimed is _TAKEOVER_ABANDONED:
        # The abandon commits alone, so a refused re-form cannot roll it back.
        claimed = _repeatable_read(lambda: _claim_locked(device_id, scope, mode, force))
    return claimed


def _claim_locked(device_id, scope, mode, force) -> Claim | None:
    from .models import LINK_READY, NSODeviceManagement

    state = _lock_state(device_id, scope)
    now = _db_now()
    # Stamped for being TRIED, before anything can refuse: a key whose claim fails on every
    # tick must rotate to the back, or it occupies every pass and starves the rest.
    state.last_drain_attempted_at = now

    if state.claimed_at is not None and state.claimed_at > now - LEASE:
        state.save()
        if force:
            raise ClaimBusy(f"{device_id}/{scope} is claimed at push_seq {state.push_seq}")
        return None
    if not (force or state.push_seq is not None or _work_pending(state)):
        state.save()
        return None
    if state.fence_withheld_since is not None and mode != delivery.MODE_BACKFILL_ONLY:
        # While the fence is withheld the ONLY send permitted for the key is the
        # backfill-only claim that opens it: any ordinary or store-only push omits the
        # withheld route and would destroy its before-image (O-A4).
        state.save()
        logger.info("%s/%s is fence-withheld; only the backfill claim may send", device_id, scope)
        return None

    mgmt = (
        NSODeviceManagement.objects.select_for_update(of=("self",))
        .order_by()
        .filter(LINK_READY, device_id=device_id)
        .first()
    )
    if mgmt is None:
        # Unmanaged, or its link is owed or fenced: the work keeps until the link is served (#1930).
        state.save()
        return None

    if state.push_seq is not None:
        replay = _takeover(state, mgmt, now)
        return _TAKEOVER_ABANDONED if replay is None else replay
    return _form(state, mgmt, now, mode, force)


def _takeover(state, mgmt, now) -> Claim | None:
    """Replay the unacknowledged operation: same sequence, same body, fresh lease."""
    from .durable_capture import CaptureEpochChanged, validate_claim_capture

    flags = ClaimFlags.from_json(state.claim_flags)
    current_identity = request_identity(
        state.claim_payload,
        mode=flags.mode,
        marking_mode=flags.marking_mode,
        deletions=state.claim_deletions or [],
        mark=state.claim_mark,
        epoch=mapping_epoch(mgmt),
    )
    if current_identity != state.claim_identity:
        logger.info(
            "abandoning push_seq %s for %s/%s after its mapping epoch changed",
            state.push_seq,
            state.device_id,
            state.scope,
        )
        _abandon_locked(state)
        return None
    if state.claim_revision is None:
        raise ProtocolViolation(
            f"push_seq {state.push_seq} for {state.device_id}/{state.scope} has no durable intent revision"
        )
    rendered = delivery.render(state.scope, state.device_id, mgmt.adapter_device_id)
    try:
        validate_claim_capture(
            mgmt,
            state.scope,
            state.push_seq,
            state.claim_payload,
            state.claim_revision,
            state.claim_deletions or [],
            flags.marking_mode,
            rendered=rendered,
        )
    except CaptureEpochChanged:
        logger.info(
            "abandoning push_seq %s for %s/%s after its capture source epoch changed",
            state.push_seq,
            state.device_id,
            state.scope,
        )
        _abandon_locked(state)
        return None
    if state.claim_link_control_seq is None:
        raise ProtocolViolation(
            f"push_seq {state.push_seq} for {state.device_id}/{state.scope} has no link control sequence"
        )
    state.claimed_at = now
    state.save()
    logger.info("taking over push_seq %s for %s/%s", state.push_seq, state.device_id, state.scope)
    return Claim(
        device_id=state.device_id,
        scope=state.scope,
        adapter_device_id=mgmt.adapter_device_id,
        push_seq=state.push_seq,
        payload=state.claim_payload,
        identity=state.claim_identity,
        revision=state.claim_revision,
        deletions=list(state.claim_deletions or []),
        mark=state.claim_mark,
        mark_any=flags.mark_any,
        mode=flags.mode,
        marking_mode=flags.marking_mode,
        rendered=rendered,
        replayed=True,
        link_control_seq=state.claim_link_control_seq,
    )


def _capture_claim(state, management, rendered, mode, deletions, marking_mode, *, entry_ids=(), mark_any=False):
    """Preserve a proven local refusal while the claim transaction rolls back."""
    from .adapter_client import AdapterError
    from .durable_capture import capture_claim

    try:
        capture_claim(management, rendered, state.push_seq, state.claim_revision, mode, deletions, marking_mode)
    except AdapterError as exc:
        if not _rejected_at_boundary(exc):
            raise
        raise _CaptureRefused(exc, management, state, entry_ids, bool(mark_any or deletions)) from exc


def _form(state, mgmt, now, mode, force) -> Claim | None:
    """Fold every unconsumed entry, render under the same snapshot, and take the operation."""
    from .models import NSOIntentOutboxEntry

    device_id, scope = state.device_id, state.scope
    if mode == delivery.MODE_BACKFILL_ONLY:
        return _form_backfill(state, mgmt, now)
    marking_mode = delivery.delivery_keys()[scope].marking_mode
    rows = list(_unconsumed(device_id, scope).select_for_update().order_by("id"))
    entry_ids = [row.pk for row in rows]
    # RF-2: a repair asserts "the snapshot changed" and carries no authority, marks or
    # transitions alike, so both folds read the ordinary partition alone.
    ordinary = [row for row in rows if row.kind == CONTRIBUTION_KIND_ORDINARY]
    mark, mark_any = _contribution_marks(rows)
    folded = fold_state_transitions([record for row in ordinary for record in row.transitions], state)
    deletions = list(folded.queued.values())
    if mode == delivery.MODE_STORE_ONLY:
        # A deletion mark on a key whose pending rows recorded no provenance at all is
        # authority the FOLD cannot see: the request flag is the whole of it. Where a row
        # DID record its transitions the fold decides, so a revocation withdraws it as usual.
        untracked = mark_any and not any(row.transitions for row in ordinary)
        return _form_store_only(state, mgmt, now, deletions, untracked, force)

    revision = _intent_revision(device_id, scope)
    rendered = delivery.render(scope, device_id, mgmt.adapter_device_id)
    identity = request_identity(
        rendered.payload,
        mode=mode,
        marking_mode=marking_mode,
        deletions=deletions,
        mark=mark,
        epoch=mapping_epoch(mgmt),
    )

    if not force and refusal_fingerprint(identity, deletions) == state.refused_identity:
        # The adapter refused this exact request deterministically: Apply or new intent resends it.
        authority = bool(deletions or mark_any)
        if not authority:
            _retire(NSOIntentOutboxEntry.objects.filter(id__in=entry_ids), entry_ids)
        if not authority or now - state.last_error_at < REFUSED_RETRY:
            state.save()
            logger.info("%s/%s holds the request the adapter refused; it is not resent yet", device_id, scope)
            return None

    state.revoked_ids = sorted(folded.revoked)
    state.lineage_carry = folded.lineage_carry
    if not force and not deletions and identity == state.last_success_identity:
        # Nothing changed and nothing is owed. The rows are retired here because this path
        # has no outcome transaction, and rows nobody retires would hold the deployment gate
        # shut forever while no-op history grew.
        state.queued_deletions = []
        state.save()
        _retire(NSOIntentOutboxEntry.objects.filter(id__in=entry_ids), entry_ids)
        logger.debug("dropping the unchanged %s/%s claim and retiring %s rows", device_id, scope, len(entry_ids))
        return None

    push_seq = allocate_push_seq()
    _consume(entry_ids, push_seq)
    state.push_seq = push_seq
    state.claimed_at = now
    state.claim_payload = rendered.payload
    state.claim_identity = identity
    state.claim_deletions = deletions
    state.claim_mark = mark
    flags = ClaimFlags(mode, marking_mode, mark_any, bool(force))
    state.claim_flags = flags.as_json()
    state.claim_revision = revision
    state.claim_link_control_seq = mgmt.link_control_seq
    state.queued_deletions = []
    _capture_claim(state, mgmt, rendered, mode, deletions, marking_mode, entry_ids=entry_ids, mark_any=flags.mark_any)
    state.save()
    return Claim(
        device_id=device_id,
        scope=scope,
        adapter_device_id=mgmt.adapter_device_id,
        push_seq=push_seq,
        payload=rendered.payload,
        identity=identity,
        revision=revision,
        deletions=deletions,
        mark=mark,
        mark_any=flags.mark_any,
        mode=flags.mode,
        marking_mode=flags.marking_mode,
        rendered=rendered,
        link_control_seq=mgmt.link_control_seq,
    )


def _form_store_only(state, mgmt, now, deletions, untracked_mark, force) -> Claim:
    """Take a claim that carries the owned snapshot and consumes nothing (§4.3(d)).

    Store-only carries no ids and clears none, so the fold above is a READ: it decides the
    refusal and nothing else. Consuming the key's entries would let the outcome retire them
    (O1.36) on a request that delivered none of what they stand for, so the ordinary
    delivery would be gone with nothing on the wire that ever carried it. They stay
    unconsumed for the ordinary claim, which the tick supplies.

    The refusal is the same rule at its authority end: the adapter writes no tombstone for a
    store-only request (O-A3), so a deletion carried here would be acknowledged with the
    device untouched. Rolling the whole claim back leaves that authority where it was.

    Authority is read at BOTH ends, because a ``query_flag`` scope carries it in the request
    flag rather than in ids: a marked deletion folds to no ids at all, so a refusal reading
    only the folded ids would let the resync replace the adapter's stored rows while the
    removal job is suppressed, and the ordinary claim behind it would then render a body
    that no longer names the object and retract nothing.
    """
    device_id, scope = state.device_id, state.scope
    marking_mode = delivery.delivery_keys()[scope].marking_mode
    if deletions or untracked_mark:
        raise AuthorityPending(
            f"{device_id}/{scope} holds deletion authority a store-only request cannot carry", management_id=mgmt.pk
        )
    revision = _intent_revision(device_id, scope)
    rendered = delivery.render(scope, device_id, mgmt.adapter_device_id)
    push_seq = allocate_push_seq()
    state.push_seq = push_seq
    state.claimed_at = now
    state.claim_payload = rendered.payload
    state.claim_identity = request_identity(
        rendered.payload,
        mode=delivery.MODE_STORE_ONLY,
        marking_mode=marking_mode,
        deletions=[],
        mark=None,
        epoch=mapping_epoch(mgmt),
    )
    state.claim_deletions = []
    state.claim_mark = None
    flags = ClaimFlags(delivery.MODE_STORE_ONLY, marking_mode, False, bool(force))
    state.claim_flags = flags.as_json()
    state.claim_revision = revision
    state.claim_link_control_seq = mgmt.link_control_seq
    _capture_claim(state, mgmt, rendered, flags.mode, [], marking_mode)
    state.save()
    return Claim(
        device_id=device_id,
        scope=scope,
        adapter_device_id=mgmt.adapter_device_id,
        push_seq=push_seq,
        payload=rendered.payload,
        identity=state.claim_identity,
        revision=revision,
        deletions=[],
        mark=None,
        mark_any=flags.mark_any,
        mode=flags.mode,
        marking_mode=flags.marking_mode,
        rendered=rendered,
        link_control_seq=mgmt.link_control_seq,
    )


def _form_backfill(state, mgmt, now) -> Claim:
    """Take a claim that carries the owned snapshot and nothing else (§4.4).

    An explicit branch, never an implication of the mode: a backfill claim that ran the
    generic steps would fold the key's entries, move ``queued_deletions`` into
    ``claim_deletions`` and then take the adapter's 422 for carrying authority the mode
    forbids. It consumes no entry, so the real work is still owed after it succeeds.
    """
    revision = _intent_revision(state.device_id, state.scope)
    rendered = delivery.render(state.scope, state.device_id, mgmt.adapter_device_id)
    marking_mode = delivery.delivery_keys()[state.scope].marking_mode
    push_seq = allocate_push_seq()
    state.push_seq = push_seq
    state.claimed_at = now
    state.claim_payload = rendered.payload
    state.claim_identity = request_identity(
        rendered.payload,
        mode=delivery.MODE_BACKFILL_ONLY,
        marking_mode=marking_mode,
        deletions=[],
        mark=None,
        epoch=mapping_epoch(mgmt),
    )
    state.claim_deletions = []
    state.claim_mark = None
    flags = ClaimFlags(delivery.MODE_BACKFILL_ONLY, marking_mode, False, True)
    state.claim_flags = flags.as_json()
    state.claim_revision = revision
    state.claim_link_control_seq = mgmt.link_control_seq
    _capture_claim(state, mgmt, rendered, flags.mode, [], marking_mode)
    state.save()
    return Claim(
        device_id=state.device_id,
        scope=state.scope,
        adapter_device_id=mgmt.adapter_device_id,
        push_seq=push_seq,
        payload=rendered.payload,
        identity=state.claim_identity,
        revision=revision,
        deletions=[],
        mark=None,
        mark_any=flags.mark_any,
        mode=flags.mode,
        marking_mode=flags.marking_mode,
        rendered=rendered,
        link_control_seq=mgmt.link_control_seq,
    )


def _consume(entry_ids, push_seq) -> None:
    """Mark exactly the folded rows, and verify the count against the selection."""
    from .models import NSOIntentOutboxEntry

    if not entry_ids:
        return
    marked = NSOIntentOutboxEntry.objects.filter(id__in=entry_ids, consumed_by_push_seq__isnull=True).update(
        consumed_by_push_seq=push_seq
    )
    if marked != len(entry_ids):
        raise ClaimConflict(f"consumed {marked} of {len(entry_ids)} folded entries")


def _retire(queryset, expected_ids) -> None:
    """Delete exactly the named rows, aborting rather than proceeding on a changed world."""
    if not expected_ids:
        return
    deleted, _ = queryset.delete()
    if deleted != len(expected_ids):
        raise ClaimConflict(f"retired {deleted} of {len(expected_ids)} rows")


# ── Compaction ────────────────────────────────────────────────────────────────


def compact(device_id, scope) -> int:
    """Collapse the key's compactable unconsumed entries into one. Returns rows removed.

    It runs whatever the claim is doing. A claim stuck on a replayable failure keeps the key
    undrainable until its lease runs out, and a burst arriving behind it would otherwise
    accumulate one row per operator transaction with nothing to merge them.
    """
    _refuse_in_transaction("compaction")
    return _repeatable_read(lambda: _compact_locked(device_id, scope))


def _compact_locked(device_id, scope) -> int:
    from .models import NSOIntentOutboxEntry

    state = _lock_state(device_id, scope)
    held = {int(record["route_id"]) for record in state.claim_deletions or []}
    rows = list(_unconsumed(device_id, scope).select_for_update().order_by("id"))
    spans = []
    current = []
    for row in rows:
        row_is_compactable = _compactable(row, held)
        if not row_is_compactable or (current and row.kind != current[-1].kind):
            if current:
                spans.append(current)
            current = []
        if row_is_compactable:
            current.append(row)
    if current:
        spans.append(current)

    retired_count = 0
    for inputs in spans:
        if len(inputs) < 2:
            continue

        # Compact only contiguous rows of one kind. Crossing a repair or held row would move
        # transitions across it and could discard lineage that the interleaved row carries.
        # Update the HIGHEST-id input in place. A minted row would take an id above anything
        # that committed while this ran and reverse the real order during the later fold.
        survivor, retired = inputs[-1], [row.pk for row in inputs[:-1]]
        mark, mark_any = _contribution_marks(inputs)
        updated = NSOIntentOutboxEntry.objects.filter(pk=survivor.pk, consumed_by_push_seq__isnull=True).update(
            transitions=reduce_transitions([record for row in inputs for record in row.transitions]),
            mark_and=bool(mark),
            mark_any=mark_any,
        )
        if updated != 1:
            raise ClaimConflict(f"compaction rewrote {updated} rows for entry {survivor.pk}")
        _retire(NSOIntentOutboxEntry.objects.filter(pk__in=retired), retired)
        retired_count += len(retired)
        logger.debug("compacted %s rows into entry %s for %s/%s", len(inputs), survivor.pk, device_id, scope)
    return retired_count


def _compactable(row, held) -> bool:
    """Whether a row may be merged: it names no route an active claim already holds.

    The exactness proof needs the fold-time constant to hold from compaction until the later
    fold, and that interval spans the claim's success or abandon. Excluding the routes it
    holds makes the interval real; those rows compact on a later pass.
    """
    return not any(
        record.get("route_id") is not None and route_id_of(record["route_id"]) in held for record in row.transitions
    )


def compaction_candidates(limit=None, *, deadline=None, rotation=None) -> list[tuple[int, str]]:
    """Return keys with an eligible contiguous same-kind span, found before *deadline*.

    The keys come in ``(device_id, scope)`` order, from the first key after the one *rotation* (carried
    between runs) names, and then from the start. Until discovery finds a candidate, *rotation* names
    each key it reads, so that a pass whose discovery uses the deadline still moves on.
    """
    from django.db.models import Count, Q

    from .models import NSOIntentOutboxEntry, NSOIntentOutboxState

    limit = DRAIN_BATCH if limit is None else limit
    if limit == 0 or _past(deadline):
        return []
    grouped = (
        NSOIntentOutboxEntry.objects.filter(consumed_by_push_seq__isnull=True)
        .values_list("device_id", "scope")
        .annotate(rows=Count("id"))
        .filter(rows__gt=1)
        .order_by("device_id", "scope")
    )
    keys = grouped.iterator()
    after = (rotation or {}).get("compacted_after")
    if after is not None:
        later = Q(device_id__gt=after[0]) | Q(device_id=after[0], scope__gt=after[1])
        keys = itertools.chain(grouped.filter(later).iterator(), grouped.exclude(later).iterator())
    candidates = []
    for device_id, scope, _rows in keys:
        if _past(deadline):
            break
        if rotation is not None and not candidates:
            rotation["compacted_after"] = [device_id, scope]
        state = NSOIntentOutboxState.objects.filter(device_id=device_id, scope=scope).only("claim_deletions").first()
        held = {int(record["route_id"]) for record in (state.claim_deletions or [])} if state is not None else set()
        previous_kind = None
        for row in _unconsumed(device_id, scope).only("kind", "transitions").order_by("id").iterator():
            if _past(deadline):
                return candidates
            if not _compactable(row, held):
                previous_kind = None
            elif row.kind == previous_kind:
                candidates.append((device_id, scope))
                break
            else:
                previous_kind = row.kind
        if len(candidates) == limit:
            break
    return candidates


# ── The send ──────────────────────────────────────────────────────────────────


def revocation_hit(claim: Claim) -> bool:
    """Whether a committed re-ownership of an in-flight deletion is visible before the send.

    Best effort by operator decision (OQ-O-7): it promises to catch a revocation committed
    before this scan, not one committed while the socket is being written. The scan reads
    the unconsumed transitions as well as the state row, because a revocation that committed
    before the check lives in an entry no claim has folded yet.
    """
    if not claim.deletions:
        return False
    held = {int(record["route_id"]) for record in claim.deletions}
    with transaction.atomic():
        state = _lock_state(claim.device_id, claim.scope)
        if held & {int(route_id) for route_id in state.revoked_ids or []}:
            return True
        for row in _unconsumed(claim.device_id, claim.scope).only("transitions"):
            for record in row.transitions:
                route_id = record.get("route_id")
                if record.get("op") == OP_REVOKE and route_id is not None and int(route_id) in held:
                    return True
    return False


def send_claim(claim: Claim, *, deadline_at=None):
    """Make the claim's HTTP call before the monotonic *deadline_at*, and return the adapter's answer.

    Returns a private control sentinel when the device is no longer managed or the pre-send
    scan found a revocation, in both cases without sending. Parking is not a
    third abandon cause: the operation keeps its rows, its authority and its sequence, and
    resumes when the device is managed again.
    """
    _refuse_in_transaction("send")
    from . import signals

    if not signals._device_is_managed(claim.device_id):
        logger.info("device %s is no longer NSO-managed, parking push_seq %s", claim.device_id, claim.push_seq)
        return _PARKED_SEND
    if revocation_hit(claim):
        logger.info("a revocation withdrew authority from push_seq %s, abandoning it", claim.push_seq)
        abandon(claim)
        return _ABANDONED_SEND
    return delivery.send(
        claim.rendered,
        claim.payload,
        mode=claim.mode,
        mark=bool(claim.mark),
        deletions=claim.deletions,
        marking_mode=claim.marking_mode,
        push_seq=claim.push_seq,
        link_control_seq=claim.link_control_seq,
        deadline_at=_send_cutoff(deadline_at),
    )


def _send_clock() -> float:
    """Return the monotonic clock used for a shared send deadline."""
    return time.monotonic()


def _past(deadline) -> bool:
    """Whether a monotonic *deadline* is set and has passed."""
    return deadline is not None and _send_clock() >= deadline


def _send_cutoff(deadline_at) -> float:
    """Return the monotonic cutoff of one send, and refuse a cutoff that has passed."""
    _remaining_send_deadline(deadline_at)
    return _send_clock() + SEND_DEADLINE.total_seconds() if deadline_at is None else deadline_at


def _remaining_send_deadline(deadline_at) -> float:
    """Return this send's share of one drain deadline."""
    if deadline_at is None:
        return SEND_DEADLINE.total_seconds()
    remaining = deadline_at - _send_clock()
    if remaining <= 0:
        raise delivery.SendDeadlineExceeded("the shared send deadline expired before transport")
    return remaining


# ── The outcome ───────────────────────────────────────────────────────────────


#: The three lists that must partition a claim's requested set exactly (§4.4).
_ACK_LISTS = ("deleted_executed_ids", "deleted_degraded_ids", "deleted_moot_ids")


def _named_ids(response) -> list:
    """Every value *response* names in any acknowledgement list, verbatim."""
    if not isinstance(response, dict):
        return []
    return [value for name in _ACK_LISTS for value in (response.get(name) or [])]


def _route_ids(values) -> tuple[set[int] | None, object]:
    """Return the route ids *values* names, or ``(None, the offender)`` when one is not an id."""
    ids: set[int] = set()
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int | str):
            return None, value
        try:
            ids.add(int(value))
        except ValueError:
            return None, value
    return ids, None


def _malformed_list(response) -> str:
    """Why *response*'s acknowledgement lists are not id lists at all, or "" (§4.4).

    Checked at the boundary, before any rule reads them: an id coerced downstream raised
    out of the outcome, which left the claim active and made the stored response poisonous
    for every replay of it.
    """
    if not isinstance(response, dict):
        return ""
    for name in _ACK_LISTS:
        values = response.get(name)
        if values is None:
            continue
        if not isinstance(values, list):
            return f"{name} is not a list"
        _ids, offender = _route_ids(values)
        if offender is not None:
            return f"{name} names {offender!r}, which is not a route id"
    return ""


def acknowledgement(claim: Claim, response) -> Acknowledgement:
    """Whether *response* acknowledges the claim's authority exactly (§4.4).

    A ``query_flag`` scope carries its authority in the request flag rather than in ids, so
    a successful marked full-replace IS the deletion and acknowledges everything it claimed.
    A ``per_object`` scope must answer with three lists that partition the requested set:
    unique within each, pairwise disjoint, no id the claim did not request, exact coverage.

    A claim carrying NO authority is the same rule at its boundary: a store-only or
    backfill-only request, and every request of a key with nothing queued, must be answered
    with no ids at all. A response naming one is naming an id the claim never requested.

    An id that is not an id at all is refused here too, before any rule reads the lists: it
    is a protocol violation like every other, never an exception out of the outcome.
    """
    malformed = _malformed_list(response)
    if malformed:
        return Acknowledgement(False, reason=malformed)
    requested = {int(record["route_id"]) for record in claim.deletions}
    if not requested:
        named = _named_ids(response)
        if named:
            ids = sorted(int(value) for value in named)
            return Acknowledgement(False, reason=f"the acknowledgement names unrequested ids {ids}")
        return Acknowledgement(True)
    if claim.marking_mode != delivery.MARKING_PER_OBJECT:
        return Acknowledgement(True, frozenset(requested))
    if not isinstance(response, dict):
        return Acknowledgement(False, reason="the response carries no acknowledgement lists")
    seen: set[int] = set()
    for name in _ACK_LISTS:
        values = response.get(name)
        if not isinstance(values, list):
            return Acknowledgement(False, reason=f"{name} is missing")
        ids, _offender = _route_ids(values)
        if len(ids) != len(values):
            return Acknowledgement(False, reason=f"{name} repeats an id")
        if ids & seen:
            return Acknowledgement(False, reason="the acknowledgement lists overlap")
        seen |= ids
    if seen != requested:
        return Acknowledgement(False, reason="the acknowledgement does not cover the claim exactly")
    return Acknowledgement(True, frozenset(seen))


def _report_protocol_violation(claim: Claim, reason: str) -> None:
    """Surface a response that is not a partition of the claim, where an operator sees it.

    The state row already RECORDS it as ``ack_not_exact``. This is the reporting half: the
    per-scope rejection entry is what the device tab renders, and a response the plugin
    cannot validate has to read as a refusal rather than as silence.
    """
    from . import signals

    signals._record_push_outcome(
        claim.device_id,
        claim.scope,
        (signals.read_push_attempt(claim.device_id, claim.scope) or 0),
        ProtocolViolation(f"push_seq {claim.push_seq}: {reason}"),
    )


def _report_refusal(device_id, scope, exc, *, expected_management_id=None) -> None:
    """Surface a push this key may not conclude, where an operator reads its other refusals.

    Two callers, one rule: the store-only claim that may not carry authority (§4.3(d)) and
    the switching preparation that is not acknowledged. Neither
    is a silent drop: the caller reads a non-success, and the per-scope rejection entry is
    what the device tab renders.
    """
    from . import signals

    logger.warning("the %s/%s push was refused: %s", device_id, scope, exc)
    signals._record_push_outcome(
        device_id,
        scope,
        (signals.read_push_attempt(device_id, scope) or 0),
        exc,
        expected_management_id=expected_management_id,
    )


def _degradations(state, claim: Claim, response, now) -> list[dict]:
    """Return the §4.3(c) records this response owes, most attributable first.

    Two sources, one shape. The adapter's ``deleted_degraded_ids`` names the ids it dropped
    to a detach under the ratified class. ``removed_uncorrelated`` names the triples of the
    NULL-``route_id`` rows the request removed that no requested id claimed, and those drive
    the request-wide conservative rule: a deletion still PENDING for this key whose lineage
    contains one of them, or whose lineage is ``unverified`` and matched nothing, is
    attributed to that removal rather than left to be mooted silently later.

    The triples of the rows actually removed are part of the record: a route id alone tells
    an operator nothing about what left the service.
    """
    if not isinstance(response, dict):
        return []
    removed = [triple for triple in (response.get("removed_uncorrelated") or []) if isinstance(triple, dict)]
    records = []
    degraded_ids = sorted({int(value) for value in (response.get("deleted_degraded_ids") or [])})
    if degraded_ids:
        records.append(_degradation(degraded_ids, removed or _lineages(claim.deletions, degraded_ids), now, claim))
    if removed:
        pending = [record for record in _pending_deletions(state, claim) if _uncorrelated_hit(record, removed)]
        if pending:
            records.append(_degradation(sorted(int(r["route_id"]) for r in pending), removed, now, claim))
    return records


def _pending_deletions(state, claim: Claim) -> list[dict]:
    """Every deletion this key still owes, read from BOTH homes and from its unconsumed entries.

    A backfill claim skips the fold and the ``queued_deletions`` move entirely (§4.4), so a
    deletion committing after the fence shut is in an entry and in neither home. Reading the
    state row alone left that one unattributed while the same pass pruned its NULL-``route_id``
    row, and the next ordinary claim then folded it after the row was gone: the adapter moots
    it and the detach is silent.

    The fold is the authority algebra's own answer, not a second one, so a revocation
    committed behind the deletion withdraws it here exactly as it would in a claim. Ids an
    in-flight claim already carries are excluded: the response classifies those.
    """
    transitions = [
        record
        for row in _unconsumed(state.device_id, state.scope).only("kind", "transitions").order_by("id")
        if row.kind == CONTRIBUTION_KIND_ORDINARY
        for record in row.transitions
    ]
    folded = fold_transitions(
        transitions,
        claim_deletions=[int(record["route_id"]) for record in claim.deletions],
        queued=state.queued_deletions,
        revoked=state.revoked_ids,
    )
    return list(folded.queued.values())


def _degradation(route_ids, triples, now, claim: Claim) -> dict:
    return {
        "route_ids": route_ids,
        "triples": triples,
        "at": now.isoformat(),
        "reason": PRE_FENCE_DETACH,
        "device": claim.device_id,
    }


def _lineages(deletions, route_ids) -> list[dict]:
    """Return the triples the claim carried for *route_ids*, when the response reported none."""
    wanted = set(route_ids)
    return [
        triple for record in deletions if int(record["route_id"]) in wanted for triple in (record.get("triples") or [])
    ]


def _uncorrelated_hit(record, removed) -> bool:
    """Whether a pending deletion is attributable to one of the rows this request removed.

    An exact lineage match is `authority:399`'s ratified class. So is an ``unverified``
    record that matches nothing, because the pass removed a row no id claimed and the
    conservative direction is to attribute the detach rather than to keep it silent.
    """
    triples = record.get("triples") or []
    if any(triple in removed for triple in triples):
        return True
    return bool(record.get("unverified"))


def settle(claim: Claim, response) -> str:
    """Record the outcome of an acknowledged send, under a compare-and-set on the sequence."""
    _refuse_in_transaction("outcome")
    from .durable_capture import CaptureEpochChanged, acknowledge_claim_capture

    with transaction.atomic():
        state = _lock_state(claim.device_id, claim.scope)
        if state.push_seq != claim.push_seq:
            logger.info(
                "discarding the push_seq %s outcome for %s/%s: the key is now at %s",
                claim.push_seq,
                claim.device_id,
                claim.scope,
                state.push_seq,
            )
            return SUPERSEDED
        now = _db_now()
        ack = acknowledgement(claim, response)
        if not ack.exact:
            logger.warning("push_seq %s was not acknowledged exactly: %s", claim.push_seq, ack.reason)
            state.claimed_at = None
            state.attempts += 1
            state.last_error_code = "ack_not_exact"
            state.last_error_at = now
            state.save()
            _report_protocol_violation(claim, ack.reason)
            return UNACKNOWLEDGED

        try:
            acknowledge_claim_capture(claim, response, now)
        except CaptureEpochChanged:
            logger.warning(
                "push_seq %s for %s/%s succeeded; its durable selection from an earlier source epoch "
                "stays unacknowledged",
                claim.push_seq,
                claim.device_id,
                claim.scope,
            )
        _commit_acknowledged_claim(state, claim, response, ack, now)
    return SUCCEEDED


def _commit_acknowledged_claim(state, claim, response, ack, now):
    """Commit successful claim bookkeeping under the caller's existing state lock."""
    from .models import NSOIntentOutboxEntry

    if not connection.in_atomic_block:
        raise RuntimeError("acknowledged claim bookkeeping requires a transaction")
    if state.push_seq != claim.push_seq or state.device_id != claim.device_id or state.scope != claim.scope:
        raise ProtocolViolation("acknowledged claim differs from the locked outbox state")
    if claim.mark is False and claim.mark_any and claim.marking_mode == delivery.MARKING_QUERY_FLAG:
        # The fold downgraded a marked contributor, which is the query-flag AND. A
        # per-object scope delivers the deletion itself, so its AND has no wire effect.
        # It is recorded because the success path pops the transient error entry.
        state.degraded_deletions = [
            *state.degraded_deletions,
            {
                "route_ids": sorted(ack.acknowledged),
                # Each deletion holds a LINEAGE, and every reader of the record wants the
                # triples themselves: a list of lists renders as no route at all.
                "triples": _lineages(claim.deletions, ack.acknowledged),
                "at": now.isoformat(),
                "reason": LEGACY_MARK_DOWNGRADED,
                "device": claim.device_id,
            },
        ]
    state.degraded_deletions = [*state.degraded_deletions, *_degradations(state, claim, response, now)]
    if len(state.degraded_deletions) >= DEGRADED_ALERT_COUNT:
        logger.warning(
            "%s/%s holds %s unacknowledged degraded deletions; run nso_acknowledge_degraded_deletions",
            claim.device_id,
            claim.scope,
            len(state.degraded_deletions),
        )
    if claim.mode == delivery.MODE_BACKFILL_ONLY and state.fence_withheld_since is not None:
        # The one thing that lifts the withholding: the fence is open, so the deletion
        # the key is holding can be re-claimed at a NEW sequence and executed.
        logger.info("the fence opened for %s/%s; ordinary sends resume", claim.device_id, claim.scope)
        state.fence_withheld_since = None
    retired = NSOIntentOutboxEntry.objects.filter(
        device_id=claim.device_id, scope=claim.scope, consumed_by_push_seq=claim.push_seq
    )
    _retire(retired, list(retired.values_list("pk", flat=True)))
    state.revoked_ids = [int(route_id) for route_id in state.revoked_ids if int(route_id) not in ack.acknowledged]
    state.lineage_carry = {
        route_id: triple
        for route_id, triple in (state.lineage_carry or {}).items()
        if int(route_id) not in ack.acknowledged
    }
    _clear_claim(state)
    state.attempts = 0
    state.last_success_identity = claim.identity
    state.last_success_at = now
    state.refused_identity = ""
    state.save()
    _stamp_last_acked(claim)


def _stamp_last_acked(claim: Claim) -> None:
    """Record the triple the adapter accepted, which is the only one a deletion can match.

    Stamped from the acknowledged claim's OWN payload, on a normal or store-only success,
    a receipt replay included, and on an exact acknowledgement that named degraded ids: the
    body was still what the adapter accepted. A BACKFILL-ONLY success never stamps — it
    adopts ids and generations and accepts no content, so stamping it would record an
    acknowledgement the adapter never gave.

    Not filtered on the overlay's current generation: a late acknowledgement whose overlay
    has since advanced still acknowledged the intermediate triple, and that is exactly the
    one the lineage exists to remember.
    """
    if claim.scope != "static_route" or claim.mode == delivery.MODE_BACKFILL_ONLY:
        return
    from .models import NSOOwnershipManifest, NSOStaticRouteState

    triples_by_route = {}
    for route in claim.payload or []:
        route_id = route.get("route_id")
        if route_id is None:
            continue
        triples_by_route[route_id_of(route_id)] = triple_of(
            route.get("vrf") or "",
            route.get("prefix") or "",
            route.get("next_hop") or "",
        )
    rows = list(
        NSOStaticRouteState.objects.filter(
            management__device_id=claim.device_id,
            static_route_id__in=triples_by_route,
        ).only("static_route_id", "last_acked_triple")
    )
    for row in rows:
        row.last_acked_triple = triples_by_route[row.static_route_id]
    if rows:
        NSOStaticRouteState.objects.bulk_update(rows, ["last_acked_triple"])
    manifests = list(
        NSOOwnershipManifest.objects.filter(
            device_id=claim.device_id,
            scope="static_route",
            native_id__in=triples_by_route,
            ownership_state="owned",
        )
    )
    for manifest in manifests:
        manifest.acknowledged_lineage = [triples_by_route[manifest.native_id]]
    if manifests:
        NSOOwnershipManifest.objects.bulk_update(manifests, ["acknowledged_lineage"])


def record_failure(claim: Claim, exc: Exception) -> str:
    """Release the lease and count the attempt. The authority is untouched: it is replayed."""
    _refuse_in_transaction("outcome")
    with transaction.atomic():
        state = _lock_state(claim.device_id, claim.scope)
        if state.push_seq != claim.push_seq:
            return SUPERSEDED
        state.claimed_at = None
        state.attempts += 1
        state.last_error_code = str(getattr(exc, "code", "") or type(exc).__name__)[:64]
        state.last_error_at = _db_now()
        state.save()
    return FAILED


def abandon(claim: Claim) -> str:
    """Return the claim's rows to unconsumed and its authority to ``queued_deletions``.

    Legal only before the send or on a proven-no-effect response: after the send nothing but
    the receipt can say whether the far side applied the operation. The sequence is burned,
    never reissued.
    """
    _refuse_in_transaction("abandon")
    with transaction.atomic():
        state = _lock_state(claim.device_id, claim.scope)
        if state.push_seq != claim.push_seq:
            return SUPERSEDED
        _abandon_locked(state)
    return ABANDONED


def _abandon_locked(state) -> None:
    """Rehome one locked claim without opening another transaction."""
    from .models import NSOIntentOutboxEntry

    NSOIntentOutboxEntry.objects.using(state._state.db).filter(
        device_id=state.device_id, scope=state.scope, consumed_by_push_seq=state.push_seq
    ).update(consumed_by_push_seq=None)
    queued = {int(record["route_id"]): record for record in state.queued_deletions}
    revoked = {int(route_id) for route_id in state.revoked_ids or []}
    for record in state.claim_deletions or []:
        route_id = int(record["route_id"])
        if route_id not in revoked:
            queued.setdefault(route_id, record)
    state.queued_deletions = list(queued.values())
    _clear_claim(state)
    state.save()


def reset_offboard_state(device_id, *, using):
    """Reset delivery evidence while keeping pending deletion authority."""
    from django.db import connections
    from utilities.exceptions import AbortRequest

    from .models import NSOIntentOutboxState

    database = connections[using]
    if not database.in_atomic_block:
        raise RuntimeError("offboard reset requires the management deletion transaction")
    with database.cursor() as cursor:
        cursor.execute("SHOW transaction_isolation")
        isolation = cursor.fetchone()[0]
    if isolation != "read committed":
        raise AbortRequest("Offboarding requires a read committed transaction.")
    try:
        with transaction.atomic(using=using):
            states = list(
                NSOIntentOutboxState.objects.using(using)
                .select_for_update(nowait=True, of=("self",))
                .filter(device_id=device_id)
                .order_by("scope", "pk")
            )
    except OperationalError as exc:
        if getattr(exc.__cause__, "sqlstate", None) != "55P03":
            raise
        raise AbortRequest("Intent delivery is busy. Retry offboarding after it finishes.") from None

    for state in states:
        if state.push_seq is not None:
            _abandon_locked(state)
        else:
            _clear_claim(state)
        state.last_error_code = ""
        state.last_error_at = None
        state.degraded_deletions = []
        state.attempts = 0
        state.last_drain_attempted_at = None
        state.last_success_identity = ""
        state.last_success_at = None
        state.refused_identity = ""
        state.save()


# ── Switching preparations stay outside the receipt protocol ────────────────


def _deliver_direct(device_id, scope, *, mode, force, deadline_at) -> tuple[str, object]:
    """Prepare one switching snapshot through its shared authorization path."""
    from . import switching_preparation

    if mode != delivery.MODE_NORMAL:
        raise ValueError("switching preparation requires normal mode")
    return switching_preparation.prepare(device_id, scope, force=force, deadline_at=deadline_at)


# ── The drain ─────────────────────────────────────────────────────────────────


def _timed_out(exc) -> bool:
    """Whether the database cancelled the statement, which is the fold outgrowing its budget."""
    return getattr(exc.__cause__, "sqlstate", None) == _STATEMENT_TIMEOUT


def _stamp_attempt(device_id, scope) -> None:
    """Record that the key was tried, so a key that cannot be claimed still rotates."""
    with transaction.atomic():
        state = _lock_state(device_id, scope)
        state.last_drain_attempted_at = _db_now()
        state.save()


def _restamp_attempt(device_id, scope) -> bool:
    """Stamp a key whose drain RAISED, in a transaction of its own (O1.33).

    The claim stamps itself before anything can refuse, but that write rolls back with the
    transaction it belongs to, so a key raising inside the claim (a render that blows up, a
    fold that hits a non-retryable error) leaves no stamp at all and stays at the head of
    every bounded pass, starving the keys behind it. The compact-retry path already
    re-stamps for the same reason. Returns False when the stamp failed, so that the caller can
    rotate the key another way.
    """
    try:
        _stamp_attempt(device_id, scope)
    except Exception:  # noqa: BLE001 (a key that cannot even be stamped must not abort the pass)
        logger.exception("intent outbox attempt stamp failed for %s/%s", device_id, scope)
        return False
    return True


def _claim_or_compact(device_id, scope, *, mode, force):
    """Take the claim, compacting once if the fold outgrew the statement budget.

    Returns ``(claim_or_None, timed_out)``. A key that times out even after compaction keeps
    its work and is left STAMPED, so it rotates to the back of the next pass rather than
    spinning at the head of every one.
    """
    try:
        return _claim_or_wait(device_id, scope, mode=mode, force=force), False
    except OperationalError as exc:
        if not _timed_out(exc):
            raise
    logger.warning("the %s/%s fold timed out; compacting and retrying it once", device_id, scope)
    compact(device_id, scope)
    try:
        return _claim_or_wait(device_id, scope, mode=mode, force=force), False
    except OperationalError as retried:
        if not _timed_out(retried):
            raise
    _stamp_attempt(device_id, scope)
    return None, True


def drain_key(
    device_id,
    scope,
    *,
    mode=delivery.MODE_NORMAL,
    force=False,
    chain=DRAIN_CHAIN_MAX,
    reform=1,
    deadline_at=None,
) -> str:
    """Claim, send and settle one key before the monotonic *deadline_at*, then chain a bounded number of further drains."""
    outcome, _answer = _drain_once(
        device_id, scope, mode=mode, force=force, chain=chain, reform=reform, _deadline_at=deadline_at
    )
    return outcome


def push_now(device_id, scope, *, mode=delivery.MODE_NORMAL, force=False, deadline_at=None):
    """Drain one key synchronously and return the adapter's answer, or ``None``.

    The forced-push sites use this: a forced call is its own logical operation, never
    coalesced with a queued claim and never dropped as digest-equal, and several of them
    read the answer (the Apply's promotion gate, the fleet resync's stored count). ``None``
    means the operation was not acknowledged, which is what those callers act on.
    """
    outcome, answer = _drain_once(device_id, scope, mode=mode, force=force, _deadline_at=deadline_at)
    return answer if outcome == SUCCEEDED else None


def _send_failure_outcome(claimed, exc) -> str:
    """Triage one send failure into the outcome its evidence supports."""
    logger.warning("push_seq %s failed for %s/%s: %s", claimed.push_seq, claimed.device_id, claimed.scope, exc)
    if _proven_no_effect(exc):
        return _withhold(claimed, exc)
    if _rejected_at_boundary(exc) or _delivery_conflict(exc):
        return _dissolve(claimed, exc)
    return record_failure(claimed, exc)


def _claim_refusal_outcome(device_id, scope, refusal) -> str:
    """Report one claim refusal only while its guarded operation is current."""
    if isinstance(refusal, _CaptureRefused):
        return REJECTED if _record_capture_refusal(device_id, scope, refusal) else SUPERSEDED
    if not _record_claim_refusal(device_id, scope, refusal):
        return SUPERSEDED
    _report_refusal(device_id, scope, refusal, expected_management_id=refusal.management_id)
    return REFUSED


def _drain_once(
    device_id,
    scope,
    *,
    mode,
    force,
    chain=DRAIN_CHAIN_MAX,
    reform=1,
    _deadline_at=None,
    _chained=False,
    _audit=True,
) -> tuple[str, object]:
    """Run one claim/send/outcome cycle, returning ``(outcome, the adapter's answer)``.

    ``_chained`` marks a pass the drain started for latency, not one the caller asked for:
    its claim is nobody's operation to name, so it never records into an open capture.
    """
    if _deadline_at is None:
        # Before the admission, so that the time it takes counts against the caller's budget.
        _deadline_at = _send_clock() + SEND_DEADLINE.total_seconds()
    return _drain_admitted(
        device_id,
        scope,
        mode=mode,
        force=force,
        chain=chain,
        reform=reform,
        _deadline_at=_deadline_at,
        _chained=_chained,
        _audit=_audit,
    )


@_deployment_guarded("intent drain")
def _drain_admitted(device_id, scope, *, mode, force, chain, reform, _deadline_at, _chained, _audit):
    """Run :func:`_drain_once` under the deployment admission."""
    _refuse_in_transaction("drain")
    from .renderer_audit import audit_renderer_scopes

    audit_deadline = None
    if _audit and _deadline_at is not None:
        audit_started_at = time.monotonic()
        audit_deadline = audit_started_at + _remaining_send_deadline(_deadline_at)
    if _audit:
        audit_renderer_scopes(
            device_id,
            (scope,),
            trigger="drain._drain_once",
            pre_capture=True,
            deadline=audit_deadline,
        )
    if not delivery.delivery_keys()[scope].in_protocol:
        return _deliver_direct(device_id, scope, mode=mode, force=force, deadline_at=_deadline_at)
    # The mode THIS attempt may send in. The caller's own mode is what a re-form or a chain
    # resumes with, so a fence that opens mid-chain goes back to delivering, not backfilling.
    send_mode = _withheld_mode(device_id, scope, mode)
    try:
        claimed, timed_out = _claim_or_compact(device_id, scope, mode=send_mode, force=force)
    except (AuthorityPending, _CaptureRefused) as refusal:
        return _claim_refusal_outcome(device_id, scope, refusal), None
    if timed_out:
        return FAILED, None
    if claimed is None:
        return NOTHING, None
    try:
        answer = send_claim(claimed, deadline_at=_deadline_at)
    except Exception as exc:  # noqa: BLE001 (the operation is replayed, so the failure is data)
        if not _link_not_ready(exc):
            return _send_failure_outcome(claimed, exc), None
        answer = _reform_after_link_change(claimed, exc)
    if answer is _ABANDONED_SEND and reform > 0:
        # A fixed revocation resolves in ONE re-form: the re-form folds the revoking entry
        # with everything else, so the authority no longer names that route. A revocation
        # committing during the re-form is the accepted OQ-O-7 residual, not a loop.
        return _drain_once(
            device_id,
            scope,
            mode=mode,
            force=force,
            chain=chain,
            reform=reform - 1,
            _deadline_at=_deadline_at,
            _chained=_chained,
            _audit=False,
        )
    if answer is _PARKED_SEND:
        return PARKED, None
    if answer is _ABANDONED_SEND:
        return ABANDONED, None
    outcome = settle(claimed, answer)
    if outcome == SUCCEEDED:
        continued = _after_success(
            claimed,
            mode=mode,
            force=force,
            chain=chain,
            deadline_at=_deadline_at,
            chained=_chained,
        )
        if continued is not None:
            return continued
    return outcome, answer


def _after_success(claimed, *, mode, force, chain, deadline_at, chained):
    """Resolve any operation still owed after a successful preparatory pass."""
    device_id, scope = claimed.device_id, claimed.scope
    answered_other_work = _answered_other_work(claimed, mode, force)
    if not answered_other_work and not chained:
        pushed = _SUCCESSFUL_PUSHES.get()
        if pushed is not None:
            # Latest wins: one capture spans several caller calls, and a scope that settles
            # again there has genuinely moved on to a later sequence.
            pushed[scope] = SuccessfulPush(claimed.push_seq, claimed.identity, claimed.revision)
    if answered_other_work:
        if chain <= 0:
            logger.info(
                "%s/%s settled a preparatory operation after the chain budget expired",
                device_id,
                scope,
            )
            return NOTHING, None
        # What settled was somebody else's operation. This call's own mode and force are
        # still owed, so only the next claim's result can answer this call.
        return _drain_once(
            device_id,
            scope,
            mode=mode,
            force=force,
            chain=chain - 1,
            _deadline_at=deadline_at,
            _chained=chained,
            _audit=False,
        )
    if chain > 0 and mode == delivery.MODE_NORMAL and _pending(device_id, scope):
        # This chain is a latency optimization. The tick guarantees any remaining tail.
        from .renderer_audit import RendererAuditBudgetExceeded, RendererAuditRepairFailed

        try:
            _drain_once(
                device_id,
                scope,
                mode=mode,
                force=False,
                chain=chain - 1,
                _deadline_at=deadline_at,
                _chained=True,
                _audit=False,
            )
        except (DeploymentQuiesced, RendererAuditBudgetExceeded, RendererAuditRepairFailed) as exc:
            logger.info("%s/%s left its tail to the tick: %s", device_id, scope, exc)
    return None


def _answered_other_work(claim: Claim, mode, force) -> bool:
    """Whether the settled claim was not the operation this call asked for (§4.2).

    Request mode is per call, so two passes settle something else and both are preparatory.
    A TAKEOVER replays the unacknowledged operation with the body, the authority and the mode
    it was admitted under, so it can never answer a call that asked for a different mode or
    forced an operation of its own. A fence-withheld key SUBSTITUTES the backfill-only claim
    that opens the fence (§4.3(c)), which by definition delivers nothing: reporting its
    success as the caller's would promote static routes to ``deploying`` on a pass that
    carried no intent at all.
    """
    return claim.mode != mode or (claim.replayed and force)


def _withheld_mode(device_id, scope, mode) -> str:
    """Return the mode this key may actually send in, which a shut fence overrides (§4.3(c)).

    A fence-withheld key owes exactly one send: the backfill-only pass that opens the fence.
    Scheduling it is what bounds the withheld state, so the drain runs it in place of the
    ordinary claim rather than leaving the key stalled until an operator intervenes.
    """
    from .models import NSOIntentOutboxState

    if mode == delivery.MODE_BACKFILL_ONLY:
        return mode
    withheld = NSOIntentOutboxState.objects.filter(
        device_id=device_id, scope=scope, fence_withheld_since__isnull=False
    ).exists()
    if not withheld:
        return mode
    logger.info("%s/%s is fence-withheld; draining the backfill-only claim instead", device_id, scope)
    return delivery.MODE_BACKFILL_ONLY


def _link_not_ready(exc) -> bool:
    """Whether the adapter refused a NEW delivery formed under another link control state (#1930)."""
    return getattr(exc, "status_code", None) == 409 and getattr(exc, "code", None) == LINK_NOT_READY


def _reform_after_link_change(claim: Claim, exc):
    """Abandon a delivery the adapter proved it did not admit, so the drain re-forms it.

    The adapter runs replay detection before its control check, so the refused request had no
    effect. The contribution is kept: the re-form folds it again under the row's recorded link
    control state. When that record differs from the adapter's value too, the row links again.
    """
    from . import link_runner
    from .models import NSODeviceManagement

    logger.info("push_seq %s for %s/%s met link_not_ready; re-forming it", claim.push_seq, claim.device_id, claim.scope)
    abandon(claim)
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    adapter_value = detail.get("control_link_seq")
    management = NSODeviceManagement.objects.filter(device_id=claim.device_id).values("pk", "link_control_seq").first()
    if management is not None and adapter_value != management["link_control_seq"]:
        link_runner.request_link(management["pk"])
    return _ABANDONED_SEND


def _proven_no_effect(exc) -> bool:
    """Whether the adapter rejected the request BEFORE any effect, which lets it be abandoned.

    Post-send abandonment is otherwise forbidden: only the receipt can say whether the far
    side applied the operation. These codes are the exception the adapter proves, by
    unwinding through its claim guard's rollback ahead of its single commit.
    """
    detail = getattr(exc, "detail", None)
    detail = detail if isinstance(detail, dict) else {}
    return bool({getattr(exc, "code", None), detail.get("code"), detail.get("reason")} & set(PROVEN_NO_EFFECT))


def _rejected_at_boundary(exc) -> bool:
    """Whether the adapter refused the BODY, which is deterministic and had no effect.

    The refusal is raised before the request's first statement and repeats for the same
    bytes, so replaying it is not a retry: it is the same rejection, forever.
    """
    return getattr(exc, "code", None) == BOUNDARY_REJECTION


def _delivery_conflict(exc) -> bool:
    """Whether the adapter refused the promotion for a reason only an operator can correct."""
    return getattr(exc, "status_code", None) == 409 and getattr(exc, "code", None) in DELIVERY_CONFLICTS


def _dissolve(claim: Claim, exc) -> str:
    """Retire an authority-free refused body until an operator edit records new work."""
    from .models import NSOIntentOutboxEntry

    with transaction.atomic():
        state = _lock_state(claim.device_id, claim.scope)
        if state.push_seq != claim.push_seq:
            return SUPERSEDED
        entry_ids = list(
            NSOIntentOutboxEntry.objects.filter(
                device_id=claim.device_id,
                scope=claim.scope,
                consumed_by_push_seq=claim.push_seq,
            ).values_list("pk", flat=True)
        )
        _abandon_locked(state)
        if not claim.mark_any and not claim.deletions:
            returned_entries = NSOIntentOutboxEntry.objects.filter(pk__in=entry_ids, consumed_by_push_seq__isnull=True)
            _retire(returned_entries, entry_ids)
        state.last_error_code = str(getattr(exc, "code", "") or type(exc).__name__)[:64]
        state.last_error_at = _db_now()
        state.refused_identity = refusal_fingerprint(claim.identity, claim.deletions)
        state.save()
    logger.warning("%s/%s refused push_seq %s: %s", claim.device_id, claim.scope, claim.push_seq, exc)
    return REJECTED


def _record_capture_refusal(device_id, scope, refusal: _CaptureRefused) -> bool:
    """Retire only the refused authority-free batch after capture has rolled back."""
    from .apply_state import _DEVICE_INTENT_LOCK_NAMESPACE
    from .models import NSODeviceManagement

    with transaction.atomic():
        state = _lock_state(device_id, scope)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_xact_lock(%s, %s)", [_DEVICE_INTENT_LOCK_NAMESPACE, device_id])
            if not cursor.fetchone()[0]:
                transaction.set_rollback(True)
                return False
        management = (
            NSODeviceManagement.objects.order_by()
            .select_for_update(of=("self",), skip_locked=True)
            .filter(pk=refusal.management_id, device_id=device_id, adapter_device_id__isnull=False)
            .first()
        )
        if (
            management is None
            or state.push_seq is not None
            or state.claimed_at is not None
            or tuple(getattr(state, field) for field in _CAPTURE_OUTCOME_FIELDS) != refusal.outcome
            or mapping_epoch(management) != refusal.mapping
            or management.adapter_source_epoch != refusal.source_epoch
            or management.source_rekey_pending
            or _intent_revision(device_id, scope) != refusal.revision
        ):
            transaction.set_rollback(True)
            return False
        if not refusal.authority and refusal.entry_ids:
            entries = _unconsumed(device_id, scope).select_for_update().order_by("pk")
            if tuple(entries.values_list("pk", flat=True)) != tuple(sorted(refusal.entry_ids)):
                transaction.set_rollback(True)
                return False
            _retire(entries, refusal.entry_ids)
        now = _db_now()
        state.attempts += 1
        state.last_drain_attempted_at = now
        state.last_error_code = str(refusal.failure.code)[:64]
        state.last_error_at = now
        state.save()
        _report_refusal(device_id, scope, refusal.failure, expected_management_id=refusal.management_id)
    return True


def _record_claim_refusal(device_id, scope, exc: AuthorityPending) -> bool:
    """Record a rolled-back refusal only while its management row remains eligible."""
    from .models import NSODeviceManagement

    with transaction.atomic():
        state = _lock_state(device_id, scope)
        management = (
            NSODeviceManagement.objects.order_by()
            .select_for_update(of=("self",))
            .filter(pk=exc.management_id, device_id=device_id, adapter_device_id__isnull=False)
            .first()
        )
        if management is None:
            return False
        now = _db_now()
        state.attempts += 1
        state.last_drain_attempted_at = now
        state.last_error_code = str(getattr(exc, "code", "") or type(exc).__name__)[:64]
        state.last_error_at = now
        state.save()
    return True


def _withhold(claim: Claim, exc) -> str:
    """Abandon a proven-no-effect rejection and withhold the key's ordinary sends.

    The sequence is burned and the authority returns WHOLE to ``queued_deletions``, so the
    deletion survives and the ids can still be cross-checked against what a later pass
    reports removing. Only the backfill-only claim's acknowledged success lifts this.
    """
    with transaction.atomic():
        state = _lock_state(claim.device_id, claim.scope)
        if state.push_seq != claim.push_seq:
            return SUPERSEDED
        _abandon_locked(state)
        now = _db_now()
        if state.fence_withheld_since is None:
            state.fence_withheld_since = now
        state.last_error_code = str(getattr(exc, "code", "") or type(exc).__name__)[:64]
        state.last_error_at = now
        state.save()
    logger.warning("%s/%s is fence-withheld: %s", claim.device_id, claim.scope, exc)
    return WITHHELD


def degraded_deletions(device_id) -> list[dict]:
    """Return one rendered record per degradation recorded for *device_id*, newest first.

    The operator surface of §4.3(c). The record is durable and no push outcome clears it, so
    the device tab renders it as its own banner until the acknowledgement command clears it.
    A pure read of the state rows: it takes no lock and never touches the adapter, so it
    renders on a tab whose adapter is down exactly as on one whose adapter is up.
    """
    from django.utils.dateparse import parse_datetime

    from .models import NSOIntentOutboxState

    labels = delivery.delivery_keys()
    rendered = []
    rows = NSOIntentOutboxState.objects.filter(device_id=device_id).exclude(degraded_deletions=[])
    for state in rows:
        entry = labels.get(state.scope)
        for record in state.degraded_deletions:
            at = record.get("at") or ""
            rendered.append(
                {
                    "scope": state.scope,
                    "label": entry.label if entry else state.scope,
                    "route_ids": record.get("route_ids") or [],
                    "triples": [triple for triple in (record.get("triples") or []) if isinstance(triple, dict)],
                    "reason": DEGRADED_REASONS.get(record.get("reason"), record.get("reason") or "unknown"),
                    "at": parse_datetime(at) if at else None,
                    "sort_key": at,
                }
            )
    rendered.sort(key=lambda row: row["sort_key"], reverse=True)
    return rendered


def acknowledge_degraded_deletions(device_id=None, scope=None) -> list[tuple[int, str, list]]:
    """Clear the durable degradation records, and return exactly the ones cleared, per key.

    The ONLY thing that clears them. A push outcome never does: the transient per-scope
    error entry is popped by the very next success (`signals.py`), so a degradation
    recorded there would be erased before an operator could read it.

    Reading and clearing under the key's own state-row lock is what makes the returned set
    the whole set: every write of the field takes that lock, so a degradation recorded
    while the acknowledgement runs waits behind it and survives, uncleared and unreported.
    Reporting the return value is therefore reporting exactly what was cleared, which a
    caller that listed the records itself and then cleared blindly could not promise.
    """
    from .models import NSOIntentOutboxState

    acknowledged = []
    with transaction.atomic():
        rows = NSOIntentOutboxState.objects.select_for_update(of=("self",)).order_by().exclude(degraded_deletions=[])
        if device_id is not None:
            rows = rows.filter(device_id=device_id)
        if scope is not None:
            rows = rows.filter(scope=scope)
        for state in rows:
            acknowledged.append((state.device_id, state.scope, list(state.degraded_deletions)))
            state.degraded_deletions = []
            state.save(update_fields=["degraded_deletions"])
    return acknowledged


def _claim_or_wait(device_id, scope, *, mode, force) -> Claim | None:
    """Take the claim. A forced call waits a bounded time for an active one, then fails fast."""
    if not force:
        return _claim_after_audit(device_id, scope, mode=mode, force=False)
    deadline = time.monotonic() + FORCE_WAIT.total_seconds()
    while True:
        try:
            return _claim_after_audit(device_id, scope, mode=mode, force=True)
        except ClaimBusy:
            if time.monotonic() >= deadline:
                raise
            time.sleep(_FORCE_POLL)


def _pending(device_id, scope) -> bool:
    from .models import NSOIntentOutboxState

    state = NSOIntentOutboxState.objects.filter(device_id=device_id, scope=scope).first()
    if state is None:
        return _unconsumed(device_id, scope).exists()
    return _work_pending(state)


def pending_scopes(device_id) -> list[str]:
    """Return the delivery scopes of one device that hold unconsumed work, a claim, or queued deletion authority."""
    from django.db.models import Q

    from .models import NSOIntentOutboxEntry, NSOIntentOutboxState

    entries = NSOIntentOutboxEntry.objects.filter(device_id=device_id, consumed_by_push_seq__isnull=True)
    claimed = NSOIntentOutboxState.objects.filter(device_id=device_id).filter(
        Q(push_seq__isnull=False) | ~Q(queued_deletions=[])
    )
    # One statement, so that a claim abandoned during the read is seen as a claim or as its entries.
    scopes = entries.order_by().values_list("scope", flat=True)
    return sorted(scopes.union(claimed.order_by().values_list("scope", flat=True)).order_by())


def drain_candidates(limit=None, *, lock_skipped=None) -> list[tuple[int, str]]:
    """Return the keys this pass may claim, least recently attempted first.

    Re-queried, never taken from a caller's row objects: the tick's link pass writes the
    database while leaving those objects holding ``None`` or a replaced adapter id, so a reused
    list would skip a device linked this tick or push to an id that no longer exists.
    *lock_skipped* maps a key to when its lock wait last timed out, which counts as an attempt.
    """
    limit = DRAIN_BATCH if limit is None else limit
    return _ordered_candidates(limit, lock_skipped)[:limit]


def _ordered_candidates(limit, lock_skipped) -> list[tuple[int, str]]:
    """Return every key the candidate queries read, in drain order. The first *limit* are the batch."""
    from django.db.models import F, OuterRef, Q, Subquery

    from .models import NSOIntentOutboxEntry, NSOIntentOutboxState

    # A lock-skipped key moves back after the database's order, so each query reads one more row for each.
    fetch = limit + len(lock_skipped or {})
    fresh = _db_now() - LEASE
    state_for_entry = NSOIntentOutboxState.objects.filter(
        device_id=OuterRef("device_id"),
        scope=OuterRef("scope"),
    ).order_by()
    entries = (
        NSOIntentOutboxEntry.objects.filter(
            consumed_by_push_seq__isnull=True,
            device__nso_management__adapter_device_id__isnull=False,
        )
        .order_by()
        .values("device_id", "scope")
        .annotate(
            claimed_at=Subquery(state_for_entry.values("claimed_at")[:1]),
            attempted_at=Subquery(state_for_entry.values("last_drain_attempted_at")[:1]),
        )
        .filter(Q(claimed_at__isnull=True) | Q(claimed_at__lte=fresh))
        .order_by(F("attempted_at").asc(nulls_first=True), "device_id", "scope")
        .distinct()
        .values("device_id", "scope", "attempted_at")
    )
    states = (
        NSOIntentOutboxState.objects.filter(device__nso_management__adapter_device_id__isnull=False)
        .filter(Q(push_seq__isnull=False) | ~Q(queued_deletions=[]))
        .filter(Q(claimed_at__isnull=True) | Q(claimed_at__lte=fresh))
        .order_by(F("last_drain_attempted_at").asc(nulls_first=True), "device_id", "scope")
        .values("device_id", "scope", attempted_at=F("last_drain_attempted_at"))
    )
    by_key = {}
    # One statement, so that a claim abandoned during the read is seen as a claim or as its entries.
    for row in entries[:fetch].union(states[:fetch], all=True).order_by():
        key = (row["device_id"], row["scope"])
        attempted, skipped = row["attempted_at"], (lock_skipped or {}).get(key)
        by_key[key] = skipped if skipped is not None and (attempted is None or skipped > attempted) else attempted
    # Never-attempted keys sort before keys with a recorded attempt.
    ordered = [
        (attempted is not None, attempted or datetime.datetime.min.replace(tzinfo=datetime.UTC), key)
        for key, attempted in by_key.items()
    ]
    ordered.sort(key=lambda item: (item[0], item[1], item[2]))
    return [key for _stamped, _at, key in ordered]


def _keys_owing_send(keys) -> set[tuple[int, str]]:
    """Return the *keys* that still owe a send, also when they are unlinked or another drainer claims them."""
    from django.db.models import Q

    from .models import NSOIntentOutboxEntry, NSOIntentOutboxState

    if not keys:
        return set()
    match = Q()
    for device_id, scope in keys:
        match |= Q(device_id=device_id, scope=scope)
    entries = NSOIntentOutboxEntry.objects.filter(match, consumed_by_push_seq__isnull=True)
    states = NSOIntentOutboxState.objects.filter(match).filter(Q(push_seq__isnull=False) | ~Q(queued_deletions=[]))
    # One statement, so that work a claim gives back to its entries is seen once, and the database removes duplicates.
    keys = entries.order_by().values_list("device_id", "scope")
    return set(keys.union(states.order_by().values_list("device_id", "scope")).order_by())


def compact_intent_outbox(limit=None, *, deadline: float | None = None, rotation: dict | None = None) -> None:
    """Compact the bounded candidate set unless a deployment has paused it."""
    try:
        with _deployment_operation("intent outbox compaction"):
            _compact_intent_outbox(limit, deadline=deadline, rotation=rotation)
    except DeploymentQuiesced:
        logger.info("intent outbox compaction is paused for a deployment")


def _compact_intent_outbox(limit=None, *, deadline=None, rotation=None) -> None:
    """Compact an admitted candidate set without contacting the adapter, stopping between keys at *deadline*.

    *rotation* (carried between runs) keeps the last key the pass reached, and the next pass starts after it.
    """
    for index, (device_id, scope) in enumerate(compaction_candidates(limit, deadline=deadline, rotation=rotation)):
        # Discovery shares the deadline, so a pass that found a key compacts at least that key.
        if index and _past(deadline):
            break
        if rotation is not None:
            # Before the attempt, so that a key whose lock wait times out does not stay first.
            rotation["compacted_after"] = [device_id, scope]
        try:
            compact(device_id, scope)
        except Exception:  # noqa: BLE001 (one key's compaction must not abort the fleet pass)
            logger.exception("intent outbox compaction failed for %s/%s", device_id, scope)
    if _past(deadline):
        logger.info("intent outbox compaction deferred at the run deadline; remaining keys wait for the next tick")


def drain_intent_outbox(
    limit=None,
    *,
    deadline: float | None = None,
    compaction_deadline: float | None = None,
    rotation: dict | None = None,
) -> tuple[int, int]:
    """Appendix O's tick pass. Returns ``(drained, failed)``.

    Bounded, candidate-filtered and starvation-free: a key is attempted only when it owes a
    send, the stamp on every attempt rotates a replayably failing key to the back, and one
    key's failure aborts neither the pass nor the tick.

    Compaction runs first, over its OWN candidates: a key whose claim is stuck on a
    replayable failure is not drainable and would never be compacted otherwise, which is
    exactly the case where a burst accumulates.

    A monotonic *deadline* stops the pass between keys and bounds each key's send. An earlier
    *compaction_deadline* also ends compaction's lock waits, so that the sends keep the rest.
    A key whose lock wait timed out records no attempt, so *rotation* (carried between runs)
    keeps when the pass last reached it, and the next pass orders it as an attempt. It also
    keeps the last key compaction reached.
    """
    return _drain_intent_outbox(limit, deadline=deadline, compaction_deadline=compaction_deadline, rotation=rotation)


def _drain_intent_outbox(limit=None, *, deadline=None, compaction_deadline=None, rotation=None) -> tuple[int, int]:
    """Run one tick with a new deployment admission for each bounded stage."""
    from .jobs import _RunTimedOut, lock_wait_timed_out, lock_waits_until

    try:
        with _deployment_operation("intent outbox tick"):
            if compaction_deadline is None:
                _compact_intent_outbox(limit, deadline=deadline, rotation=rotation)
            else:
                with lock_waits_until(compaction_deadline):
                    _compact_intent_outbox(limit, deadline=compaction_deadline, rotation=rotation)
    except DeploymentQuiesced:
        logger.info("the intent outbox tick is paused for a deployment")
        return 0, 0

    skipped = {
        (int(device_id), scope): datetime.datetime.fromisoformat(at)
        for device_id, scope, at in (rotation or {}).get("lock_skipped", [])
    }
    drained = failed = 0
    limit = DRAIN_BATCH if limit is None else limit
    candidates = _ordered_candidates(limit, skipped)[:limit]
    pending = _keys_owing_send(skipped) | set(candidates)

    def keep_skips():
        # A skip outside this batch still orders its key next time. Keys that no longer owe a send drop out.
        # Kept at each skip, so that the run's timeout recovery records it too.
        if rotation is not None:
            rotation["lock_skipped"] = [[*key, at.isoformat()] for key, at in skipped.items() if key in pending]

    for index, (device_id, scope) in enumerate(candidates):
        remaining = None if deadline is None else deadline - _send_clock()
        if remaining is not None and remaining <= 0:
            logger.info("the intent outbox tick deferred %d keys to the next tick", len(candidates) - index)
            break
        try:
            try:
                key_deadline = (
                    None if deadline is None else min(deadline, _send_clock() + SEND_DEADLINE.total_seconds())
                )
                outcome = drain_key(device_id, scope, deadline_at=key_deadline)
            except DeploymentQuiesced:
                logger.info("the intent outbox tick stopped because a deployment started")
                break
            except Exception as exc:  # noqa: BLE001 (one key's adapter must not abort the fleet pass)
                logger.exception("intent outbox drain failed for %s/%s", device_id, scope)
                # After a lock timeout, the stamp would wait on the same row.
                if lock_wait_timed_out(exc) or not _restamp_attempt(device_id, scope):
                    skipped[(device_id, scope)] = datetime.datetime.now(tz=datetime.UTC)
                    keep_skips()
                failed += 1
                continue
        except _RunTimedOut:
            # The claim's attempt stamp rolls back. The run's timeout recovery records this skip instead.
            skipped[(device_id, scope)] = datetime.datetime.now(tz=datetime.UTC)
            keep_skips()
            raise
        if outcome == SUCCEEDED:
            drained += 1
        elif outcome in (FAILED, UNACKNOWLEDGED):
            failed += 1
    keep_skips()
    return drained, failed


# ── The restore ───────────────────────────────────────────────────────────────

RESTORE_SETTLED = "settled"
RESTORE_REBASED = "rebased"
RESTORE_FAILED_CLOSED = "failed_closed"
RESTORE_REPLAY = "replay"


def _sent_wire_digest(state, flags: ClaimFlags | None = None) -> str:
    """Digest the body the unresolved claim put on the wire, from the row that recorded it.

    The claim persists the payload it sent, and the envelope around it (``{"routes": …}``)
    belongs to the scope's endpoint, so the two together reproduce the exact body the adapter
    digested into its receipt. The render is for the endpoint's own call, never for its
    payload: this hashes what was sent, not what the device would render now.
    """
    flags = flags or ClaimFlags.from_json(state.claim_flags)
    rendered = delivery.render(state.scope, state.device_id, 0)
    return wire_digest(
        delivery.wire_body(
            rendered,
            state.claim_payload,
            deletions=state.claim_deletions or [],
            marking_mode=flags.marking_mode,
        )
    )


def _restored_claim_validation(state, receipt, flags) -> str | None:
    """Return a restore outcome when persisted claim evidence cannot settle."""
    from .durable_capture import CaptureEpochChanged, validate_claim_capture
    from .models import NSODeviceManagement
    from .refusal_registry import RegistryError

    if state.claim_revision is None:
        raise ProtocolViolation(
            f"push_seq {state.push_seq} for {state.device_id}/{state.scope} has no durable intent revision"
        )
    if receipt.get("request_digest") != _sent_wire_digest(state, flags):
        logger.error(
            "%s/%s holds push_seq %s at a digest the receipt does not name",
            state.device_id,
            state.scope,
            state.push_seq,
        )
        return RESTORE_FAILED_CLOSED
    management = (
        NSODeviceManagement.objects.select_for_update(of=("self",))
        .order_by()
        .filter(device_id=state.device_id, adapter_device_id__isnull=False)
        .first()
    )
    if management is None:
        return RESTORE_FAILED_CLOSED
    try:
        validate_claim_capture(
            management,
            state.scope,
            state.push_seq,
            state.claim_payload,
            state.claim_revision,
            state.claim_deletions or [],
            flags.marking_mode,
        )
    except CaptureEpochChanged:
        return None
    except RegistryError:
        return RESTORE_FAILED_CLOSED
    return None


def resolve_restored_claim(device_id, scope, receipt) -> str:
    """Resolve one restored claim against the adapter's receipt for its key (§4.6).

    *receipt* is what ``GET /api/v1/intent-receipts`` returned for this key, or ``None``.
    Four cases, and the first is why this exists rather than being folded into the outcome
    path: a same-sequence, same-digest receipt is settled only if its stored response is a
    real PARTITION of the claim, validated by the SAME check the outcome path runs. A union
    test would settle a response in which one id is both executed and degraded, and that
    contradiction then drives both the degradation record and this decision.
    """
    _refuse_in_transaction("restore")
    from .models import NSOIntentOutboxEntry

    accepted = None
    if receipt is not None:
        if not isinstance(receipt, dict):
            return RESTORE_FAILED_CLOSED
        accepted = receipt.get("accepted_push_seq")
        if isinstance(accepted, bool) or not isinstance(accepted, int) or accepted < 1:
            return RESTORE_FAILED_CLOSED

    while True:
        with transaction.atomic():
            state = _lock_state(device_id, scope)
            if state.push_seq is None:
                return RESTORE_REPLAY
            try:
                flags = ClaimFlags.from_json(state.claim_flags)
            except ValueError as exc:
                logger.error("%s/%s has invalid persisted claim flags: %s", device_id, scope, exc)
                return RESTORE_FAILED_CLOSED
            if accepted is None or accepted < state.push_seq:
                return RESTORE_REPLAY  # the far side never saw it; the ordinary replay carries it
            if accepted > state.push_seq:
                issued = issued_push_seq()
                if accepted - issued > MAX_RESTORE_GAP:
                    logger.error(
                        "%s/%s receipt push_seq %s is %s values ahead of the local sequence",
                        device_id,
                        scope,
                        accepted,
                        accepted - issued,
                    )
                    return RESTORE_FAILED_CLOSED
                # The sequence moves first. A rebase under a rewound sequence would hand the
                # next claim a stale id that the adapter refuses forever. End this transaction
                # after each bounded step so another operation can lock the key between steps.
                if advance_push_seq(accepted) < accepted:
                    continue

                # Preserve the authority and return the rows to unconsumed so a later claim
                # refolds them. Revoked ids stay revoked because re-ownership outlives a restore.
                revoked = {int(route_id) for route_id in state.revoked_ids or []}
                queued = {int(record["route_id"]): record for record in state.queued_deletions}
                for record in state.claim_deletions or []:
                    if int(record["route_id"]) not in revoked:
                        queued.setdefault(int(record["route_id"]), record)
                NSOIntentOutboxEntry.objects.filter(
                    device_id=device_id, scope=scope, consumed_by_push_seq=state.push_seq
                ).update(consumed_by_push_seq=None)
                state.queued_deletions = list(queued.values())
                _clear_claim(state)
                state.save()
                return RESTORE_REBASED
            validation = _restored_claim_validation(state, receipt, flags)
            if validation is not None:
                return validation
            break

    # Rebuilt from the row alone: nothing is sent, so the claim needs no adapter id.
    restored = Claim(
        device_id=device_id,
        scope=scope,
        adapter_device_id=0,
        push_seq=state.push_seq,
        payload=state.claim_payload,
        identity=state.claim_identity,
        revision=state.claim_revision,
        deletions=list(state.claim_deletions or []),
        mark=state.claim_mark,
        mark_any=flags.mark_any,
        mode=flags.mode,
        marking_mode=flags.marking_mode,
        rendered=None,
        replayed=True,
    )
    if settle(restored, receipt.get("stored_response")) != SUCCEEDED:
        return RESTORE_FAILED_CLOSED
    return RESTORE_SETTLED


def release_restored_replay(device_id, scope) -> None:
    """Release the snapshot's stale lease so a replay verdict can run immediately."""
    _refuse_in_transaction("restore")
    with transaction.atomic():
        state = _lock_state(device_id, scope)
        if state.push_seq is None:
            return
        state.claimed_at = None
        state.save(update_fields=["claimed_at"])


def clear_acknowledged_lineage() -> int:
    """Forget every acknowledged triple, which a restored database has no right to claim.

    A plugin-only restore can believe it holds ``{A, A}`` while the adapter is at C, so the
    lineage theorem's scope (tracked-era, non-restored rows) stops holding for every overlay
    at once. NULL is not a gap here: it IS the wire's ``unverified`` flag, and saying so is
    what keeps a later deletion attributable instead of silently moot.
    """
    from .models import NSOIntentOutboxState, NSOOwnershipManifest, NSOStaticRouteState

    # One fact, so one transaction: NULL triples beside a surviving carry would let the next
    # success stamp a triple the adapter never acknowledged.
    with transaction.atomic():
        cleared = NSOStaticRouteState.objects.exclude(last_acked_triple=None).update(last_acked_triple=None)
        NSOOwnershipManifest.objects.exclude(acknowledged_lineage=[]).update(acknowledged_lineage=[])
        NSOIntentOutboxState.objects.filter(scope="static_route").update(lineage_carry={})
    return cleared


def _clear_claim(state) -> None:
    """Drop the claim fields. The sequence is burned; it is never reissued."""
    state.claim_deletions = []
    state.push_seq = None
    state.claimed_at = None
    state.claim_payload = None
    state.claim_identity = ""
    state.claim_flags = {}
    state.claim_revision = None
    state.claim_link_control_seq = None
    state.claim_mark = None


def gate_blockers(device_id=None) -> list[str]:
    """Return §4.6's per-key deployment preconditions, as the reasons a gate would refuse.

    The command that enforces them is O3's; the predicate lives here because it reads the
    outbox's own invariants and is what a claim's own paths have to leave true.
    """
    from django.db.models import Q

    from .models import NSOIntentOutboxEntry, NSOIntentOutboxState

    rows = NSOIntentOutboxEntry.objects.all()
    # Only a row one of the six predicates below can name: expressed once, in SQL.
    states = NSOIntentOutboxState.objects.filter(
        Q(push_seq__isnull=False)
        | ~Q(queued_deletions=[])
        | ~Q(revoked_ids=[])
        | Q(claimed_at__isnull=False)
        | ~Q(claim_deletions=[])
        | Q(fence_withheld_since__isnull=False)
    )
    if device_id is not None:
        rows = rows.filter(device_id=device_id)
        states = states.filter(device_id=device_id)

    blockers = []
    for entry_device, scope in (
        rows.filter(consumed_by_push_seq__isnull=True).order_by().values_list("device_id", "scope").distinct()
    ):
        blockers.append(f"{entry_device}/{scope}: an unconsumed entry")
    for entry_device, scope in (
        rows.filter(consumed_by_push_seq__isnull=False).order_by().values_list("device_id", "scope").distinct()
    ):
        blockers.append(f"{entry_device}/{scope}: a row carrying a push_seq")
    for state in states:
        key = f"{state.device_id}/{state.scope}"
        if state.push_seq is not None:
            # A claim that consumed no row leaves nothing else behind, and a forced or
            # store-only one never consumes any: the sequence alone says the far side may
            # still hold an operation this key has not resolved.
            blockers.append(f"{key}: an unacknowledged operation")
        if state.queued_deletions:
            blockers.append(f"{key}: queued deletions")
        if state.revoked_ids:
            blockers.append(f"{key}: revoked ids")
        if state.claimed_at is not None:
            blockers.append(f"{key}: a live claim")
        if state.claim_deletions:
            blockers.append(f"{key}: in-flight deletion authority")
        if state.fence_withheld_since is not None:
            blockers.append(f"{key}: the fence is withheld")
    return sorted(set(blockers))
