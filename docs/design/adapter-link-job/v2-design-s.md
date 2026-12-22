# Adapter link for one NSODeviceManagement row

**Design decision for #1930**

Use a durable, coalescing link request on the management row, a PostgreSQL session-level execution lock, and an adapter-side binding protocol that orders source changes, control replacement and notification.

Give each assignment of a management row to a NetBox device its own immutable identity. Retire that identity explicitly when the assignment ends. The adapter must remember retired assignments even after it deletes their device records.

The plugin owns desired state. The adapter owns the decision about which adapter device can receive that state. Both participate in recovery.

This is a coordinated, single-version change to both repositories.

## 1. Scope and evidence

This design uses only the two source trees specified in the brief.

File references use these prefixes.

| Prefix | Source directory |
|---|---|
| `P` | `netbox_nso_plugin/` |
| `A` | `nso_adapter/` |

I could not open the external `codebase-design` skill under the blind-design directory restriction. I use its requested concepts of module depth, interfaces, seams and decision ownership below.

All proposed identifiers, endpoints and database columns in this document describe the new design unless identified as existing code.

No repository files were changed. No live services or test suites were used.

---

## 2. Why the current boundary is wrong

The link currently has several independent authorities over the same operation.

| Current authority | Decision it makes | Evidence |
|---|---|---|
| Save receiver | Whether to start link work | `P/signals.py:891-914` |
| Link callback | Onboard, rekey, control push and notification | `P/signals.py:1006-1145` |
| Attempt counters | Which callback may record an outcome | `P/signals.py:929-968`, `P/models.py:549-557` |
| Management lifecycle | Which adapter ID receives control | `P/management_lifecycle.py:145-202` |
| Inventory repair | Which mapping to adopt or discard | `P/sync_cache.py:172-190,398-468` |
| Renderer audit | Whether to replace adapter control independently | `P/renderer_audit.py:387-394` |
| Adapter scheduler | Whether to replace scope and addresses or offboard | `A/core/scheduler.py:82-165` |
| Adapter device API | Whether to create or rename an adapter device | `A/api/devices.py:590-631,921-959` |

These decisions do not share an operation identity.

For example, the control function obtains its adapter ID by reading the management row again. Its caller compares mappings before and after the call. Neither comparison proves which recipient received the request. The control function can also return `False` without sending anything, after which the callback returns without recording an outcome. See `P/management_lifecycle.py:152-192` and `P/signals.py:1096-1132`.

The adapter has a corresponding problem. Its existing device ID is an autoincrementing integer. A source epoch starts at 1. Database uniqueness covers the NSO identity and the non-null NetBox owner, but neither a serial nor an epoch identifies an individual lifetime of the recipient. See `A/store/models.py:124-160`.

The design must establish four separate facts.

1. **Demand.** Which committed plugin state still needs linking?
2. **Execution.** Who may run the link protocol for this management row?
3. **Authority.** Which assignment may change this adapter device?
4. **Completion.** Which exact request did the adapter finish, and can the plugin still record it?

One attempt counter cannot answer all four questions.

---

## 3. Shape and module boundaries

### 3.1 Chosen shape

Use a modified **S1** for active management rows.

Add a small durable retirement table for assignments that have ended. It is necessary because the management row can change device or disappear before its old adapter operation finishes.

Keep three distinct mechanisms.

| Mechanism | Responsibility |
|---|---|
| Requested and served revisions | Persist work and coalesce edits |
| Session advisory lock | Serialize plugin execution across transactions and HTTP calls |
| Adapter binding ledger | Enforce ownership, request order, idempotency and retirement |

Use three adapter operations for a normal link.

1. Establish the source binding.
2. Replace control.
3. Accept the immediate sync notification.

Each operation has an explicit durable postcondition. A later operation requires proof of the preceding operation.

A fourth operation resolves an uncertain control write. A fifth retires an assignment.

### 3.2 Why this shape

A separate leased job row for every live management row introduces another lifecycle and another representation of current demand. Lease expiration also permits takeover while a stalled sender is still executing.

Holding the management row lock during the entire operation would obstruct ordinary edits, hold the deployment and device locks during network waits, and still leave a late adapter request capable of committing after a timeout.

The existing intent outbox establishes a useful precedent for durable transactional demand, separate execution and periodic recovery. It also demonstrates the additional machinery needed for leased operations and unacknowledged sends. See `P/outbox.py:406-456`, `P/drain.py:59-69,465-528,1224-1263`.

The link has a simpler demand model. It only needs the latest complete state. It has no requirement to deliver the intermediate values of every edit.

### 3.3 Deep modules

```text
Plugin

  management_lifecycle / exact renderer writer
                  |
                  v
            link_state.py
         request / retire / observe
         prepare / accept / finish
                  |
                  v
            adapter_link.py
          run_link / drain_links
                  |
                  v
            adapter_client.py
                  |
            versioned HTTP
                  |
                  v
Adapter

            api/link.py
                  |
                  v
           core/link.py
       binding / order / recovery
           |             |
           v             v
     onboarding      control / jobs
     primitives       primitives
```

| Module | Public interface | Decisions hidden inside |
|---|---|---|
| `P/link_state.py` | `request_link`, `observe_link`, `prepare_link`, `accept_binding`, `finish_link`, `retire_assignment` | Which changes require work, row locking, freshness, source invalidation, delivery readiness |
| `P/adapter_link.py` | `run_link`, `drain_links` | Execution ownership, phase progression, deadlines and retry classification |
| `P/adapter_client.py` | Typed link requests and replies | HTTP, serialization, validation and public error translation |
| `P/sync_cache.py` | Inventory observation and mirror refresh | Snapshot acquisition and observation. No mapping mutation or independent recovery policy |
| `A/core/link.py` | `bind`, `replace_control`, `resolve_control`, `notify`, `retire` | Authority, ordering, recipient selection, transaction boundaries and receipts |
| `A/core/onboarding.py` | Transaction-local device primitives | Insert, adopt, rekey and teardown mechanics |
| `A/core/jobs.py` | Transaction-local sync admission | Queued-job coalescing and durable admission |

The most important seam is the HTTP contract. The plugin cannot infer an adapter mutation from an inventory snapshot. The adapter cannot infer plugin authority from a device ID alone.

---

## 4. Invariants

The implementation must preserve these invariants.

**I1. Durable demand**

A qualifying edit commits together with an unserved link revision. A rollback leaves neither.

**I2. Exclusive execution**

Only the holder of a management row's execution lock can initiate link calls or settle their outcomes.

**I3. Immutable assignment**

One assignment identifies exactly one management-row identity and one NetBox device. Changing the NetBox device ends the assignment.

**I4. Ordered adapter effects**

For a given assignment, the adapter never accepts a lower request revision after it has accepted a higher revision. An equal revision can only replay the same operation.

**I5. Explicit source authority**

A source change can rename only a device already bound to the requesting assignment. An unowned row can be adopted only by its exact desired NSO identity.

**I6. Exact control recipient**

Control requires the complete binding established by the source operation. Notification requires that same binding and a receipt for its control replacement.

**I7. Source transition safety**

The plugin cannot begin a source transition, device reassignment or provision takeover while a previously authorized control write can still take effect.

**I8. Durable completion**

Only a successful notification receipt for the current request permits the plugin to mark that request served.

**I9. Delivery admission**

An ordinary intent contribution remains durable until the adapter has the control state required to interpret it.

**I10. Restore isolation**

Requests issued before a restore cannot authorize new effects in the restored deployment.

---

## 5. Data model

### 5.1 Identities

The following notation is used throughout the document.

| Symbol | Meaning |
|---|---|
| `W` | UUID of the currently authorized plugin writer epoch |
| `S` | UUID of the current adapter store incarnation |
| `M` | Immutable UUID of the management row |
| `N` | NetBox device ID |
| `T` | Immutable UUID of one assignment of `M` to `N` |
| `R` | Requested revision within `T` |
| `D` | Adapter device integer ID |
| `U` | Immutable UUID of one adapter device lifetime |
| `E` | Adapter source epoch |
| `I` | Effective NSO identity, consisting of adapter instance ID and NSO device name |
| `C` | Canonical complete control document |
| `H` | Digest of `C` |

The complete recipient binding is:

```text
B = (S, D, U, T, N, I, E)
```

The complete link request is:

```text
K = (W, M, T, N, R)
```

`M` survives edits of the management row. `T` survives changes of source and control. `T` changes on an edit of `device_id`, including an edit back to a previously used device.

`U` survives a real source rekey of the same adapter device. A recreated adapter device always gets a new `U`.

The revision is local to the assignment. A database-global link sequence is unnecessary because the adapter permanently closes an assignment before a successor can use either side of that assignment.

### 5.2 Plugin management row

Add the following protected fields to `NSODeviceManagement`.

| Field | Type | Meaning and writer |
|---|---|---|
| `link_row_uuid` | UUID, unique | Management lifetime. Set on creation |
| `link_assignment_uuid` | UUID, unique | Current assignment. Set on creation and device reassignment |
| `link_requested` | positive bigint | Latest committed demand. Advanced by the request writer |
| `link_served` | nonnegative bigint | Latest successfully completed demand. Advanced only by `finish_link` |
| `link_source_revision` | nullable bigint | Revision for which the source was confirmed |
| `link_store_uuid` | nullable UUID | Store from the accepted binding |
| `link_device_uuid` | nullable UUID | Adapter device lifetime from the accepted binding |
| `link_bound_instance` | nullable string | Confirmed effective adapter instance |
| `link_bound_name` | nullable string | Confirmed NSO device name |
| `link_control_revision` | nullable bigint | Current request's confirmed control revision |
| `link_control_digest` | nullable digest | Exact confirmed control document |
| `link_control_open` | nullable structured record | Unresolved permission to send a particular control operation |
| `link_input_stamp` | structured record | Versions of external control inputs used by the current request |
| `link_next_retry_at` | nullable aware datetime | Earliest automatic retry |
| `link_failure_count` | nonnegative integer | Backoff state for current demand |
| `link_disposition` | enum | `pending`, `retryable`, `blocked`, `served` |
| `adapter_link_error` | existing text | Safe operator-facing failure or diagnostic |
| `adapter_link_attempted_at` | existing datetime | Fairness and diagnostics |

Retain these existing fields with stricter ownership.

- `adapter_device_id`
- `adapter_source_epoch`
- `source_epoch_aware`
- `source_rekey_pending`
- The existing read-admission reset fields
- Provision lifecycle fields

The existing management model defines the device and instance relations, control flags, link fields and provision state at `P/models.py:437-557,558-574,639-668`.

The existing read gate treats an absent mapping and `source_rekey_pending` as reasons to refuse publication. See `P/read_gate.py:749-764,900-909`.

Do not overload `adapter_incarnation` as the link's confirmed store field. It participates in an existing read-publication protocol with its own adoption and ambiguity rules. See `P/models.py:558-584` and `P/read_gate.py:624-664,779-819`.

The link records its accepted store separately and hands evidence to the shared read-admission service.

### 5.3 Derived state

```python
def link_pending(row):
    return (
        row.link_requested != row.link_served
        or row.link_control_open is not None
        or row.source_rekey_pending
        or row.link_disposition != "served"
    )
```

The complete readiness predicate additionally requires:

- Ready provision state.
- Valid current assignment.
- No unresolved predecessor retirement.
- Current external input versions.
- A complete binding for the desired identity.
- Confirmed source and control revisions equal to the requested revision.
- No conflicting observed adapter reset.

Every path that consumes readiness uses one function in `link_state.py`.

Store no separate editable `linked` boolean.

### 5.4 Plugin retirement table

Create `NSOLinkRetirement`.

| Field | Meaning |
|---|---|
| `assignment_uuid` | Primary key, the assignment being closed |
| `row_uuid` | Management lifetime that owned it |
| `netbox_device_id` | Original device ID, stored as a value |
| `writer_epoch` | Epoch that issued the retirement |
| `binding` | Last confirmed binding, if available |
| `reason` | Reassignment or management deletion |
| `requested_at`, `attempted_at`, `next_retry_at` | Durable scheduling |
| `completed_at` | Receipt of permanent closure |
| `error` | Safe diagnostic |

The table must survive deletion of the management row and the NetBox device. Do not use cascading foreign keys for these identities.

Create it in the same transaction that changes the assignment or deletes the management row.

An unconfirmed mapping still requires retirement. The adapter might have committed an onboard that the plugin never recorded.

### 5.5 External input versions

The authoritative control document is derived from these actual values.

- `manage_description`
- `manage_enabled`
- `auto_apply`
- `sync_before_apply`
- Primary management address
- OOB address

`managed_attributes` currently derives its result from two Boolean columns. See `P/models.py:769-777`. The control writer uses that property and both addresses at `P/management_lifecycle.py:179-192`. Address selection is centralized at `P/onboarding.py:49-61`.

The management device's primary IPv4, primary IPv6 and OOB references, and the referenced IP address values, are independently editable inputs.

Introduce a plugin-owned `NSOLinkInputVersion` table keyed by source model and primary key. Narrow PostgreSQL triggers advance its revision when a relevant device address reference or IP address value changes.

These triggers only update the version table. They never lock a management row. This avoids acquiring L5 from a native source writer already at L6.

A link request records the input versions, reference IDs and effective address values it captured. An input-version mismatch is durable demand even before a maintenance pass materializes a new `link_requested` revision.

The periodic candidate query includes mismatched external versions. The same comparison participates in readiness and outcome recording.

### 5.6 Adapter store

Extend the adapter store with the following data.

#### Store metadata

| Field | Meaning |
|---|---|
| `incarnation` | Existing store identity, rotated on rebuild and restore |
| `born` | Existing aware timestamp for read-admission ordering |
| `active_writer_epoch` | Authorized plugin writer UUID |
| `writer_enabled` | Whether normal binding mutations are admitted |

The adapter already persists store incarnation and caches it at startup. See `A/store/models.py:3025-3040` and `A/store/meta.py:30-62`.

#### Device

| Field | Meaning |
|---|---|
| `device_uuid` | Unique immutable device lifetime |
| `link_assignment_uuid` | Unique active assignment, nullable |
| `control_revision` | Revision of the complete committed control state |
| `control_digest` | Digest of the committed effective control state |
| `control_binding_epoch` | Source epoch for that control state |

Keep both existing uniqueness constraints on NSO identity and NetBox ownership. See `A/store/models.py:147-160`.

#### Link assignment ledger

Create `LinkAssignment`, keyed by `assignment_uuid`.

| Field | Meaning |
|---|---|
| `row_uuid`, `netbox_device_id` | Immutable assignment owner |
| `writer_epoch` | Writer that currently owns the assignment |
| `state` | `active` or `retired` |
| `highest_revision` | Highest admitted request revision |
| `request_digest` | Frozen source request identity for that revision |
| `bound_device_uuid`, `bound_device_id` | Confirmed recipient, if established |
| `bound_instance`, `bound_name`, `source_epoch` | Confirmed source |
| `control_status` | `not_started`, `applied` or `cancelled` |
| `control_digest` | Expected or committed control document |
| `notify_job_id` | Durable notification admission for the current revision |
| `retired_at` | Permanent closure time |

Enforce partial uniqueness of active assignments by management UUID and by NetBox device ID.

A retired assignment remains a tombstone. Its lifetime does not depend on the existence of the adapter device.

The ledger must also support retirement of an assignment that has never been seen before. This closes the delayed-create race.

#### Sync jobs

Add typed binding evidence to queued link syncs.

```text
writer epoch
store incarnation
assignment
device UUID
source epoch
control revision
control digest
```

A worker checks this evidence before executing the job.

#### Intent receipts

Extend durable intent receipts with the recipient lifetime, assignment and control evidence under which the request was admitted.

The current receipt surface contains the device ID, section, sequence, digest, modes and response. See `A/api/intent_receipts.py:69-111`.

This extension prevents a receipt from an earlier recipient being used as proof of delivery to a replacement.

---

## 6. Plugin writes and scheduling

### 6.1 Management saves

Integrate request creation into the sanctioned management writer.

The existing writer builds a frozen renderer mutation plan and chooses a content or mirror writer before saving. See `P/management_lifecycle.py:21-40`.

Extend that writer to declare the link-state mutation as part of the same plan.

Under the acquired management lock:

1. Read the stored row.
2. Compute the effective post-save values, respecting `update_fields`.
3. Classify the write.
4. Persist the content and required link changes in the same transaction.

Use the following classification.

| Write | Link action |
|---|---|
| Create a ready management row | Allocate `M` and `T`. Request initial link |
| Create a provisioning row | Allocate identities. Leave execution blocked by provision |
| Ordinary sanctioned content save | Advance `link_requested` |
| Change source or effective adapter instance | Advance demand and establish the source fence |
| Change NetBox device | Retire old assignment, allocate new assignment and request initial link |
| Complete provision successfully | Request link and establish the source fence |
| Provision failure | Preserve pending state and block execution |
| Link bookkeeping or unrelated mirror-only save | No new demand |

Use real persisted field names for classification. Include all existing qualifying management content saves, even when the effective control document happens to remain unchanged.

This preserves the current save-triggered behavior, including the special successful provision transition implemented at `P/signals.py:901-914` and `P/provision_lifecycle.py:461-487`.

A new request:

- Advances the requested revision.
- Sets disposition to pending.
- Clears an error that belongs to the superseded revision.
- Resets retry backoff.
- Keeps the previous served revision as historical evidence.
- Invalidates any previous control confirmation for the new request.
- Preserves unresolved control permission.

A control-only edit does not manufacture a source change.

There is no link `on_commit` callback.

### 6.2 Protecting stale saves

The current full-save protection covers specific record fields and `source_rekey_pending`. Explicit field saves bypass the full-save protection. See `P/models.py:676-702,707-752` and `P/management_lifecycle.py:43-52`.

Replace the link portion of that protection with a single authoritative set of link-owned fields.

Protect all request, assignment, mapping, source confirmation, control, result and retry fields. Protect the provision lifecycle fields from ordinary forms as well.

Ordinary content saves derive their write set from editable content. They cannot carry previously loaded link-state values.

Only the link-state writer can explicitly update link-owned columns. A lifecycle writer receives permission for its declared subset.

A stale form may request new demand. It cannot rewind or clear existing demand, binding evidence or unresolved operations.

### 6.3 Instance correction

The adapter instance ID is editable. See `P/forms.py:232`. The management form also exposes the device, instance and NSO device name at `P/forms.py:263-275`.

An `NSOInstance` correction must be a first-class source mutation.

Extend its existing default-instance transaction, which already uses shared dependencies and source rows, at `P/models.py:361-401`.

For an effective adapter ID change:

1. Discover the affected child management rows.
2. Declare an instance-membership shared dependency and all affected device IDs.
3. Take the normal L2-L8 footprint.
4. Re-read the instance and child membership under the locks.
5. Restart acquisition if membership changed.
6. Refuse the correction if an affected child has unresolved control permission.
7. Save the instance change.
8. Advance demand and establish source fences for all affected children in the same transaction.

Management creation, deletion and changes of instance take the corresponding shared membership dependencies. An edit between two instances takes both in canonical order.

The existing instance default dependency remains part of that footprint.

The effective identity always includes `NSOInstance.adapter_instance_id`. A foreign-key equality comparison is insufficient.

### 6.4 Source invalidation

On creation, a source change, a remap decision or an adapter lifetime change:

- Set `source_rekey_pending`.
- Invalidate family read admissions.
- Delete superseded observations.
- Advance publication sequences.
- Preserve or retarget read reset markers.
- Mark delivery readiness false.

The existing invalidation primitive resets family state and advances publication sequences at `P/signals.py:748-759`.

Move it into the shared read-admission service. Call it when the source becomes invalid, before any adapter source mutation.

Only acceptance of a complete, current binding can clear the source fence.

---

## 7. Locking and execution

### 7.1 Plugin lock order

Use the existing lock hierarchy.

| Level | Acquisition |
|---|---|
| L2 | Deployment operation and transaction mutation gate |
| L3 | Shared membership dependencies, when required |
| L4 | Device intent locks, sorted by device ID |
| L5 | Management rows, sorted by primary key |
| L6 | Source rows in declared model rank and primary-key order |
| L7 | Intent revisions, sorted by device and scope |
| L8 | Overlay and existing lifecycle locks |

The runtime assertion rejects descending lock levels and keys at `P/apply_state.py:34-60`. The actual acquisition order is implemented at `P/intent_state.py:2250-2319`.

Use `MutationFootprint`, `mirror_transaction` and `intent_transaction`. Do not add a late `select_for_update()` for an instance after acquiring revisions.

The existing source ranks include the management and instance models. See `P/intent_state.py:77-83,2194-2209`.

### 7.2 Execution lock

Add a dedicated PostgreSQL session advisory lock namespace for link execution.

Derive the key from `M`. A collision may serialize unrelated rows but must never allow two runners for one row.

Acquire it under the deployment operation guard, before entering any link transaction.

```text
deployment.operation("adapter link")
    try session advisory lock for M
        prepare transaction
        adapter calls
        acceptance transactions
        outcome transaction
    release session advisory lock
```

The deployment module already holds a shared session lock across operations and uses transaction-scoped mutation locks. See `P/deployment.py:77-120`.

The link runner must use a pinned database session. It must:

- Refuse execution inside a caller-owned transaction.
- Acquire with a nonblocking advisory-lock operation.
- Prevent reentrant acquisition on the same connection.
- Validate that it still owns the original session before each phase.
- Abort if the connection changes or ownership is uncertain.
- Release in `finally`.
- Discard a connection whose lock cleanup cannot be verified.

There is no time-based takeover.

A killed process releases its session lock when PostgreSQL detects the closed session. Persisted demand remains pending.

A runner that loses its session must not reconnect and settle its previous operation as though it still held the lock.

### 7.3 Scope of exclusivity

During normal execution, two plugin runners for one management row never issue link calls concurrently.

A client timeout can leave an adapter handler alive after the plugin runner returns. No plugin-side mutual exclusion mechanism can prevent that overlap in the network.

The adapter therefore serializes effective mutations and rejects superseded operations independently. Section 9 specifies that guarantee.

---

## 8. Link attempt

### 8.1 Interface

```python
run_link(
    management_pk,
    *,
    trigger,
    deadline,
) -> LinkResult
```

`LinkResult` contains:

- An immutable request identity, when one was claimed.
- The result of this invocation.
- A safe public message.
- Whether that outcome was durably recorded.
- Whether further work remains.

Possible results are:

```text
LINKED
FAILED_RETRYABLE
BLOCKED
BUSY
DEFERRED
SUPERSEDED
PROVISION_PENDING
DELETED
OUTCOME_UNCONFIRMED
```

The caller never reconstructs its result by reading the current banner.

### 8.2 Phase 0. Take execution ownership

Read the management UUID and acquire its session execution lock.

For Retry, create fresh demand when the current request is already served. Do this before address discovery or any HTTP operation.

If pending work already exists, resume that work. A user Retry can bypass the current backoff deadline. It cannot bypass an ownership conflict or an unfinished provision.

If another runner holds the lock, return `BUSY`. Preserve durable demand.

### 8.3 Phase 1. Resolve an outstanding control write

If `link_control_open` is present, resolve that exact operation before allowing a new source transition.

The plugin sends the stored request identity and binding to the adapter's control-resolution endpoint.

The adapter returns one of two durable answers.

- `applied` with the original control receipt.
- `cancelled`, which permanently prevents the original control operation from taking effect.

If the adapter does not answer, leave the permission open. Section 10 explains the reason.

### 8.4 Transaction A. Prepare the request

Discover the current device ID, instance and address references.

Acquire a declared footprint that includes:

- Device intent lock.
- Management row.
- Instance row.
- Device row.
- Referenced primary IPv4, primary IPv6 and OOB address rows.
- Any additional dependency rows required by the existing source revalidation protocol.

Use a mirror transaction for bookkeeping. Include all delivery revision keys when performing invalidation.

Re-read the management row and all inputs under the locks.

Reject or defer when:

- The row disappeared.
- The discovered device changed.
- Provision owns the row.
- A predecessor retirement is still outstanding.
- The current address references differ from discovery.
- A declared source row disappeared.
- An incompatible store reset is outstanding.

When external input stamps changed, materialize a new revision.

Freeze the exact source identity, complete control document and observed binding.

Persist `adapter_link_attempted_at`.

Commit before making the adapter call.

If address discovery failed, return `DEFERRED`. The request is already pending, including a Retry of a previously served row.

### 8.5 Phase 2. Establish the binding

Send:

```http
PUT /api/v1/link-assignments/{assignment_uuid}/binding
```

Example request structure:

```json
{
  "writer_epoch": "<uuid>",
  "store_incarnation": "<uuid>",
  "management_uuid": "<uuid>",
  "netbox_device_id": 42,
  "revision": 18,
  "source": {
    "nso_instance": "example-instance",
    "nso_device_name": "example-device"
  },
  "previous_binding": {
    "device_id": 7,
    "device_uuid": "<uuid>",
    "source_epoch": 3
  }
}
```

`previous_binding` is nullable and advisory. The immutable assignment determines authority.

A new or rebuilt store requires the current store incarnation obtained from a validated adapter metadata response. Do not substitute an old cached UUID when that response proves a reset.

Every link request establishes its binding, including a control-only request and a rekey back to the currently stored identity.

This is how a no-op source operation supersedes an older delayed source change.

### 8.6 Transaction B. Accept the binding

Reacquire the full relevant footprint.

Compare:

```text
M, T, N, R
effective instance and source
provision state
external input stamps
expected previous binding
```

Validate every field of the returned binding.

If any comparison fails, do not install the response, clear a source fence or record a failure for the current request.

If the binding is current:

1. Determine whether the recipient or source actually changed.
2. Invalidate read admissions when required.
3. Invalidate delivery baselines when required.
4. Persist the entire returned binding.
5. Set `link_source_revision = R`.
6. Clear `source_rekey_pending`.
7. Set the appropriate source reset markers.

Commit.

An onboard of a previously unmapped row follows the same procedure as a rekey. There is no separate path that can forget to clear the source fence.

If this transaction fails, the request remains pending. Replay uses the adapter's assignment ledger to find any committed binding.

### 8.7 Transaction C. Authorize control

Discover and lock the current control inputs again.

Revalidate:

```text
K is current
stored binding equals B
link_source_revision equals R
source_rekey_pending is false
onboard_status is empty
current input stamp equals the prepared stamp
current control document equals C
```

If an address changed, return `DEFERRED` and leave or create pending demand.

If any identity changed, return `SUPERSEDED`.

Persist an immutable `link_control_open` record containing:

```text
K
B
H
canonical control document
```

Commit.

This record is a durable authorization for exactly one control operation. It is also the evidence needed to resolve an aborted request.

### 8.8 Phase 3. Replace control

Send:

```http
PUT /api/v1/devices/{device_id}/scope
```

The body contains `K`, `B` and every control field.

```json
{
  "request": {
    "writer_epoch": "<uuid>",
    "management_uuid": "<uuid>",
    "assignment_uuid": "<uuid>",
    "netbox_device_id": 42,
    "revision": 18
  },
  "binding": {
    "store_incarnation": "<uuid>",
    "device_id": 7,
    "device_uuid": "<uuid>",
    "nso_instance": "example-instance",
    "nso_device_name": "example-device",
    "source_epoch": 3
  },
  "control": {
    "attributes": ["description"],
    "auto_apply": false,
    "sync_before_apply": true,
    "primary_ip": "198.18.0.10",
    "oob_ip": null
  }
}
```

Both IP fields are required. Explicit null clears a value.

The adapter computes the canonical digest itself. It returns the complete effective control and its receipt.

The plugin requires exact equality with the requested document.

### 8.9 Transaction D. Accept control

Under the management and source locks:

1. Confirm that the reply resolves the exact open authorization.
2. Clear `link_control_open`.
3. Record the control receipt only if `K`, `B`, the input versions and the control document remain current.

An ordinary control edit can supersede an open control operation. The old operation is resolved without marking the new request controlled.

A timeout or ambiguous failure leaves the authorization open.

A definitive rejection can clear the authorization only when the adapter guarantees that the request is terminally refused or cancelled.

### 8.10 Phase 4. Notify

Recheck current eligibility under the declared locks.

Send:

```http
POST /api/v1/devices/{device_id}/sync-notify
```

Include:

```text
K
B
control revision R
control digest H
```

Notification success means that a sync job was durably admitted for the exact controlled binding.

It does not mean the sync has completed successfully.

The existing notification endpoint admits a queued sync or reports a queued incumbent. See `A/api/actions.py:375-391,212-229`.

The new endpoint makes that distinction explicit in a successful response.

```json
{
  "revision": 18,
  "control_digest": "<digest>",
  "job_id": 123,
  "admission": "created"
}
```

The response also echoes the complete request and binding identities.

### 8.11 Transaction E. Record the outcome

Reacquire the footprint and compare the current request, binding, effective identity, source confirmation, control confirmation, provision state and input versions.

This comparison applies to **every outcome**, including failures before binding confirmation.

On success:

```text
link_served = R
link_disposition = served
adapter_link_error = ""
link_failure_count = 0
link_next_retry_at = NULL
```

On a retryable failure:

```text
link_served remains unchanged
link_disposition = retryable
adapter_link_error = safe failure message
link_failure_count increases
link_next_retry_at = bounded backoff deadline
```

On an ownership or configuration conflict:

```text
link_served remains unchanged
link_disposition = blocked
adapter_link_error = actionable message
```

On a superseded request, write nothing to the successor's outcome.

On a database failure, return `OUTCOME_UNCONFIRMED`. Do not start a second transaction that invents a different outcome for the failed write.

The next runner resumes the durable request.

---

## 9. Adapter protocol and transaction rules

### 9.1 One admission service

All link endpoints use the same service for:

- Writer and store validation.
- Assignment retirement.
- Revision ordering.
- Device claim acquisition.
- Recipient validation.
- Receipt replay.

A source handler, control handler and notify handler must not implement independent copies of these checks.

### 9.2 Locking

The adapter already has a device execution claim with an acquisition token. A claim row is exclusive per device, and a token check under row lock guards effects. See `A/store/models.py:1728-1757` and `A/core/claim.py:515-532`.

The current onboarding code documents the necessary distinction between a fresh insert and adoption of an existing device. See `A/core/onboarding.py:388-408`.

Add `link` to the closed claim-purpose set and its database constraint. The existing set is defined at `A/core/claim.py:62-63` and `A/store/models.py:1741-1749`.

Use this order for a link mutation.

1. Validate syntax and authorization.
2. Discover candidate device IDs without locking device rows.
3. End the discovery transaction.
4. Obtain required device claims in ascending adapter device ID order, with bounded waits.
5. Begin the effect transaction.
6. Lock and validate the claim tokens.
7. Join the store's shared writer-epoch guard.
8. Acquire assignment and identity serialization keys in canonical order.
9. Lock or create the assignment ledger record.
10. Acquire required read-family fences in their existing canonical order.
11. Lock and re-read candidate device rows.
12. Revalidate the discovery result and all ownership constraints.
13. Write device state, associated child state and operation receipts.
14. Commit.
15. Release claims.

Assignment and identity serialization keys cover `M`, `T`, `N` and the desired NSO identity, including negative lookups. The keys have a dedicated namespace and a deterministic order.

When discovery changes, release and restart acquisition. Never discover one additional device while holding a later-ranked lock and then attempt its claim.

For a fresh device, insert the device and claim together in the transaction that creates its binding. The fresh row is invisible to competing sessions. This follows the existing provision insertion pattern at `A/core/onboarding.py:479-537`.

A duplicate unique-key insertion requires fresh discovery and revalidation.

Keep the existing source-family fencing before device metadata changes. The current rekey takes all family fences at `A/core/onboarding.py:885-896`, and sync publishes device metadata while its family locks remain held at `A/core/importer.py:1243-1284,1318-1337`.

Do not introduce a device-row-to-family-lock inversion.

All writers that mutate assignment, source, control or an associated link notification must participate in this order.

### 9.3 Common refusal order

Under the effect transaction's locks, every operation checks the following in order.

| Order | Check | Refusal |
|---|---|---|
| 1 | Writer enabled and `W` matches | `409 writer_epoch_changed` |
| 2 | Store incarnation matches `S` | `409 store_changed` |
| 3 | Assignment is not retired | `409 assignment_retired` |
| 4 | Immutable assignment owner equals `M, N` | `409 assignment_conflict` |
| 5 | Request revision is admissible | `409 stale_revision` |
| 6 | Equal revision carries the same frozen request | `409 revision_reuse` |
| 7 | Required preceding phase is complete | `409 phase_incomplete` |
| 8 | Actual device and binding match | Typed missing or binding conflict |
| 9 | Operation-specific prerequisites hold | Typed business refusal |

A claim acquisition timeout returns `409 device_busy`. It grants no authority.

For a new binding revision, the binding endpoint is the only operation allowed to advance `highest_revision`.

Control and notify require equality with that revision. They cannot advance it.

When a higher revision is accepted, the adapter invalidates the previous revision's phase receipts for admission purposes. Historical evidence may be retained for diagnostics.

The adapter stores a consistent canonical representation of the source request. Mutable discovery hints do not participate in the immutable operation digest.

### 9.4 Binding endpoint

The adapter resolves the three relevant records under its locks.

- The device currently bound to `T`.
- The device currently owned by `N`.
- The device with desired NSO identity `I`.

The following is the authoritative recovery table.

| Adapter state | Action |
|---|---|
| `T` already binds a device with owner `N` and identity `I` | Confirm binding. Advance revision even when the source is unchanged |
| `T` binds a device with owner `N`, desired identity is free | Rekey that device |
| `T` binds a device with owner `N`, desired identity belongs to another device | Refuse `identity_claimed` |
| Stored device ID is missing, no assignment device or owner exists, desired identity is free | Create a new adapter device |
| Stored ID is foreign or unrelated, no assignment device or owner exists, desired identity is free | Ignore the stale locator. Create a separate adapter device unless an operator hold applies |
| Desired identity exists with a null owner and no active assignment, `N` is free | Adopt that exact identity |
| Desired identity already belongs to `N`, no incompatible assignment exists | Establish or restore the binding after validating assignment succession |
| `N` owns another device already bound to `T` | Recover that binding and perform the requested rekey |
| `N` owns another device without matching assignment evidence | Refuse `netbox_device_claimed` |
| Desired identity belongs to another NetBox device | Refuse `identity_claimed` |
| Device bound to `T` has a different non-null NetBox owner | Refuse `ownership_conflict` |
| Multiple candidates, incompatible assignment evidence or inconsistent ledger | Refuse `ambiguous_binding` |

A null NetBox owner proves that adoption may be possible. It does not authorize renaming the row.

In particular, an unrelated unowned device at the plugin's stored numeric ID is never a rekey candidate.

The current onboard code already distinguishes exact-owner idempotence, foreign-owner refusal and null-owner adoption at `A/core/onboarding.py:290-345`. The existing API exposes `netbox_device_claimed` at `A/api/devices.py:613-626`.

Move this decision into the new binding service. Eliminate the separate public onboard and rekey decision paths.

#### Real rekey

A real rekey:

- Preserves `U`.
- Changes the NSO identity.
- Increments `E`.
- Invalidates read mirrors and the prior scope.
- Invalidates the control receipt.
- Prevents execution of jobs carrying the previous binding.

The existing rekey already increments the epoch, preserves required interface intent anchors and removes read mirrors and scope. See `A/core/onboarding.py:919-982`.

Refactor those operations into transaction-local helpers.

#### No-op rekey

A request for the current source leaves `E` unchanged, as the existing code does at `A/core/onboarding.py:892-897`.

It still advances the ledger to the new revision.

This distinction closes the delayed PATCH problem.

#### Replay

An equal-revision binding replay returns the stored binding only after checking that the current device still has the same lifetime, owner, identity and epoch.

If the recipient disappeared, return `binding_missing`. Do not return stale success from the ledger.

The plugin then requests a new revision for recovery.

### 9.5 Control endpoint

After the common checks, require:

1. `R` is the current bound revision.
2. The exact device exists.
3. Its UUID, assignment, owner, effective source and epoch match `B`.
4. The control operation has not been cancelled.
5. A repeated operation carries the same digest.

Then replace all control state in one transaction.

- Managed attributes.
- `auto_apply`.
- `sync_before_apply`.
- Primary and OOB addresses.
- Control revision and digest.
- Assignment control receipt.

The existing scope implementation commits scope attributes inside `set_scope`, then writes settings and failover addresses in another transaction. See `A/core/onboarding.py:1111-1138` and `A/api/scope.py:75-104`.

Remove that inner commit.

There is an additional behavior that matters for completion. The existing failover helper may preserve the active OOB address and report a conflict when the requested address cannot safely replace it. See `A/core/failover.py:767-815`.

The link endpoint must preserve that safety behavior. It must never certify a control document that was only partially applied.

Validate the effective result before committing. Return a typed `409 active_oob_conflict` when the requested replacement is unsafe. Keep conflict diagnostics as a separate guarded diagnostic write if necessary.

A matching applied replay returns the original receipt after validating the effective stored control.

A changed control document under the same revision returns `409 revision_reuse`.

### 9.6 Control resolution endpoint

```http
PUT /api/v1/link-assignments/{assignment_uuid}/control-resolution
```

The caller supplies the unresolved `K`, `B` and `H`.

This is a serialized mutation, not a status GET.

Under the same assignment serialization and admission locks used by the control endpoint:

- If the control operation already committed, return its receipt.
- If the operation has not committed, record `cancelled` for that revision and return the cancellation receipt.
- If a higher revision or a retired assignment already makes it impossible, return that durable proof.
- If the store or writer epoch has changed, return the authenticated epoch evidence that makes the old operation inadmissible.

A delayed control call that arrives after cancellation must be rejected.

A delayed call that entered first must finish or roll back before the resolution can answer.

This provides a definitive answer for an operation whose HTTP response was lost.

### 9.7 Notify endpoint

Require:

- Exact current binding.
- Exact current request revision.
- Applied control receipt for that revision.
- Recomputed effective control matching the receipt.

Lock the queued sync winner or create a new job in the same transaction as the notification receipt.

The adapter already provides a transaction-local job admission primitive. It returns a created job or a locked queued winner and leaves the commit to its caller. See `A/core/jobs.py:112-155,170-185`.

Use that primitive instead of `enqueue_job`, which commits internally at `A/core/jobs.py:237-269`.

When coalescing:

- Update a compatible queued sync's required binding evidence under its job lock.
- Do not claim that a running older job fulfills the new revision.
- Admit a queued successor when necessary.

A duplicate notification for the same operation returns its original job receipt. Do not enqueue a second job solely because the original HTTP response was lost.

A generic HTTP 409 is never notification success.

The existing client accepts conflict detail as notification success at `P/adapter_client.py:1445-1456`. Remove that behavior.

### 9.8 Worker execution

A queued sync must acquire the normal device claim before execution.

Under the claim guard, validate the job's binding and control evidence against the current device. Mark a superseded queued job terminal without performing its sync.

The existing worker guards job start with `lock_claim` before locking the queued job. See `A/core/worker.py:213-259`.

A running link sync remains protected by the same device claim as its successor's binding and control operations.

A successor must receive `device_busy` or wait within its budget. It cannot rekey the device while the prior sync owns it.

Carry the claim registration and binding evidence into every transaction that publishes sync results. Protect the internal commits, including sync metadata publication. The existing sync worker passes the registration to its job wrapper, and the importer commits metadata inside the sync body. See `A/core/jobs.py:453-471,493-497` and `A/core/importer.py:1318-1337`.

If a claim is revoked, its old holder cannot publish results against the new binding.

### 9.9 Retirement endpoint

```http
PUT /api/v1/link-assignments/{assignment_uuid}/retirement
```

The request carries the original `W`, `M`, `T`, `N`, retirement reason and any confirmed `B`.

The adapter must:

1. Serialize against all operations for `T`.
2. Create a retired ledger record even if it has never seen `T`.
3. Validate any actual bound device by assignment and owner.
4. Invalidate control and queued work for that assignment.
5. Close the assignment permanently.
6. Perform the authorized offboard or handoff.
7. Commit the closure and effects together.

A stale numeric ID never authorizes teardown.

For a management deletion, perform the existing guarded offboard semantics for the exact owned device.

For a reassignment, release the old management association. Preserve an exact-owner device for a verified successor managing the same NetBox device. Otherwise offboard its adapter mapping under the old assignment's authority.

A handoff must carry the successor assignment explicitly. Revalidate the successor under the plugin's device lock before authorizing that handoff. The adapter records the succession atomically. It never transfers intent or control to a different NetBox device merely because its management row moved.

The existing teardown obtains a claim and removes subordinate state before deleting the device at `A/core/onboarding.py:1016-1057,1073-1107`. Extract its transaction-local body for use here.

The plugin cannot start a successor's binding until the relevant predecessor retirements have completed. This check covers both its management UUID and its NetBox device ID.

A replay of a completed retirement returns its receipt. It cannot retire a successor.

---

## 10. The control authorization boundary

This is the most consequential design decision.

Suppose a runner performs the following operations.

```text
Plugin confirms source A.
Plugin sends control for A.
HTTP request times out.
Plugin commits a source edit to B.
Adapter receives the delayed control for A.
```

The adapter has not yet received notice of B. A monotonic revision by itself cannot tell it that A's request is obsolete.

Holding a database row lock during the HTTP call also does not close this interval. A timeout releases the local lock while the remote operation can continue.

The durable `link_control_open` authorization closes the interval.

While an authorization is open, the plugin refuses or defers:

- Source edits.
- Effective adapter instance changes.
- Device reassignment.
- Mapping replacement.
- Provision takeover.
- Management deletion.

These operations must obtain a definitive control resolution first. A normal control edit may record newer demand while the old control authorization is outstanding.

The authorized operation is therefore either:

1. Applied before the source transition becomes locally valid.
2. Durably cancelled before that transition.
3. Made impossible by an authenticated writer or store epoch change.

A process crash after authorizing control and before actually sending it is harmless. The resolution operation cancels the unsent request.

A cancelled revision is never reused. If it is still the requested revision, issue a fresh revision.

**Tradeoff:** An adapter outage during an uncertain control write can delay a source edit or reassignment. The UI must explain the unresolved operation and offer Retry. The periodic runner also resolves it.

This is the cost of enforcing the strict requirement that control cannot take effect during an unfinished source transition without introducing a distributed transaction.

---

## 11. Recovery and inventory repair

### 11.1 One recovery decision table

The adapter binding service owns recipient selection.

The plugin owns scheduling, application of evidence and operator escalation.

Inventory repair does not select a replacement device and write it into the management row. It requests a fresh binding operation.

| Adapter answer | Plugin action |
|---|---|
| Valid binding receipt | Install it under the request comparison |
| Valid applied control receipt | Confirm control and proceed |
| Valid notify receipt | Attempt final outcome recording |
| Matching replay | Continue from the confirmed phase |
| `device_busy` | Keep pending. Retry with bounded backoff |
| `binding_missing`, `not_found` | Fence the old source, invalidate recipient evidence and request a new binding revision |
| `store_changed` | Validate the new store, fence previous evidence and enter store recovery |
| `writer_epoch_changed` | Stop normal work. Require deployment recovery |
| `stale_revision` | Reload demand. Discard superseded work. Investigate an unexplained adapter lead |
| `revision_reuse` | Block. Report a protocol invariant violation |
| `assignment_retired` | Reconcile assignment succession. Never reopen the retired assignment |
| `netbox_device_claimed` | Recover only through the assignment-aware binding service. Block an unproven owner |
| `identity_claimed`, `ownership_conflict`, `ambiguous_binding` | Block automatic mutation. Require operator resolution |
| `active_oob_conflict` | Retain pending demand and show the address conflict |
| Invalid request or configuration | Record the safe error and block until relevant input changes or Retry |
| Timeout, transport error, malformed response or 5xx | Preserve demand. Resolve uncertain writes and retry |
| Local transaction failure | Preserve demand. Never infer that the remote operation failed |

A missing resource is evidence about that resource. A transport outage is not evidence that a device disappeared.

Retries are bounded per invocation. A recovery that needs a replacement binding can continue once within the same invocation if its budget permits. Further recovery is left pending.

### 11.2 Snapshot observation

Change the bulk device inventory to return a coherent snapshot with:

- Store incarnation.
- Device IDs and lifetime UUIDs.
- NetBox owners.
- Active assignments.
- Effective source identities and epochs.
- Control revisions and digests.
- Last-sync mirror fields.

Keep inventory classification in `sync_cache.py` limited to:

```text
confirmed match
evidence of divergence
operator conflict
unavailable or incomplete evidence
```

The existing snapshot and classification logic is at `P/sync_cache.py:144-215`.

Before fetching the inventory, capture for each candidate:

```text
M, T, requested, served
effective instance and source
binding
control receipt
input stamps
```

When applying an observation:

1. Acquire the declared row and instance footprint.
2. Re-read the complete observation identity.
3. Discard the observation if anything changed.
4. Do not overwrite an existing pending or executing request.
5. For confirmed divergence of a served request, create fresh pending demand and save an appropriate diagnostic.
6. For an ownership conflict, establish an operator hold.
7. For a confirmed match, update only the mirror fields.

No warning receives an attempt number.

A warning cannot settle a request. A successful current request clears its warning.

The existing `_flag_link_error` obtains a new attempt number from the mapping it observed. See `P/sync_cache.py:268-285`. Remove that entire mechanism.

### 11.3 Recovery when the old ID is foreign

If a previously stored ID now identifies somebody else's device:

- Never PATCH it.
- Never send it control.
- Never notify it.
- Never delete it.
- Do not clear the operator hold automatically if repair has already classified it as requiring intervention.

Where automatic recovery is permitted and the desired identity is free, the binding endpoint may establish a separate valid recipient.

The server-side owner and assignment checks apply even if the plugin has stale or incomplete mapping evidence.

### 11.4 Delivery baseline invalidation

Move `invalidate_delivery_baselines` behind the binding acceptance interface.

The existing helper blanks verified renderer evidence under L7 revision locks at `P/sync_cache.py:306-329`. The renderer audit detects missing proof and appends repair contributions at `P/renderer_audit.py:207-222,238-280`.

Invalidate when:

- A confirmed adapter device disappears.
- `S`, `D` or `U` changes.
- The assignment changes.
- A real rekey changes source epoch.
- A restore invalidates recipient evidence.

The transaction accepting the new binding must also invalidate delivery evidence.

Do not depend on a later repair pass discovering the change.

Replace the existing delivery mapping epoch with the recipient identity:

```text
(S, U, T, E)
```

Include the adapter locator as diagnostic evidence as appropriate.

The current mapping epoch uses the adapter device ID and observed or adopted store incarnation. See `P/drain.py:402-417`. It participates in both acknowledged-body deduplication and abandoned claim detection at `P/drain.py:507-528,611-642`.

The replacement prevents unchanged intent for an old device lifetime from satisfying delivery to a new one.

Normal control-only requests should not invalidate every delivery baseline. They require a new control admission, but the prior recipient still exists.

---

## 12. Intent ordering

Moving link work out of the save callback creates a necessary dependency between the link and ordinary intent delivery.

The adapter currently validates managed attributes against its stored scope at `A/api/intent.py:142-151`. It reads `auto_apply` when deciding whether to promote at `A/api/intent.py:210-215` and `A/core/generation.py:307-314`.

The plugin can retire an authority-free rejected contribution at `P/drain.py:1782-1819`.

A delayed control change could therefore cause either an unauthorized automatic apply or a permanently lost intent contribution.

### 12.1 Persist before checking readiness

Intent acceptance continues to append durable outbox contributions inside the content transaction.

Remove adapter-ID-dependent early exits from sanctioned intent producers. For example, the current interface acceptance signal returns when `adapter_device_id` is null at `P/signals.py:1255-1263`.

The existence of a managed relationship determines whether to record intent. Link readiness determines when to deliver it.

Retain the existing teardown suppression. It prevents bookkeeping deletes from producing destructive replacement requests. See `P/signals.py:275-305` and `P/outbox.py:435-455`.

### 12.2 Gate claim formation

Make `link_state.delivery_authority()` the shared readiness test for:

- Ordinary claim formation.
- Expired-claim takeover.
- Forced delivery.
- Store-only and backfill delivery.
- Direct switching preparation.
- Any Apply path that depends on the adapter receiving current control.

Run the gate before rendering, consuming entries, allocating a new push sequence or retiring an unchanged contribution.

A pending link returns `LINK_PENDING` and leaves work intact.

The existing claim path obtains its state row before reading the management row at `P/drain.py:465-504`. Avoid introducing an inverse blocking lock between those tables. Use an explicitly ordered admission footprint or a bounded nonblocking acquisition with restart.

Binding acceptance must not synchronously drain intent while holding management or revision locks.

### 12.3 Fence the adapter acceptance

A claim that passes the plugin gate carries:

```text
W, S, U, T, N, E
control revision
control digest
existing intent request identity
```

Validate those fields in the adapter's shared intent admission service under the device document lock.

The existing shared intent entry point calls `note_write` and receipt admission at `A/api/intent_push.py:136-157`. Device document locking is defined at `A/core/generation.py:189-212`.

Put the binding and control validation before any effective projection, receipt or intent mutation.

An incompatible control or binding returns:

```text
409 link_not_ready
```

This is a proven no-effect refusal.

The plugin must preserve or safely reform the contribution. It must never pass this answer to `_dissolve()`.

The adapter serializes that check against control replacement and binding changes. A previously formed intent request arriving after a newer control revision cannot silently execute under the newer settings.

Validate acknowledgment settlement against the original recipient evidence too. A response for an old lifetime cannot certify the current lifetime.

### 12.4 Existing adapter reconciliation paths

Delete the scheduler's independent scope and failover-IP replacement.

Its current implementation fetches plugin scope, uses that snapshot for offboard decisions and writes attributes and addresses directly. See `A/core/scheduler.py:82-165,741-745`.

Also remove the independent plugin-derived interface intent replacement from the scheduler for managed devices. That path reads and full-replaces interface intent outside ordinary push admission at `A/core/scheduler.py:173-234`.

The plugin's durable link and intent repair paths become the authoritative reconciliation mechanisms.

The ordinary adapter sync scheduler can continue scheduling reads for valid active bindings. Its current selection and enqueue mechanism is at `A/core/scheduler.py:27-55`. It must exclude invalidated and retired bindings.

Likewise, replace the plugin renderer audit's direct control mutation with an observation that requests link work.

This leaves one control writer and one managed intent admission protocol.

---

## 13. Callers, fairness and deadlines

### 13.1 Ordinary saves

A save performs database work only for linking.

It does not:

- Contact the adapter.
- Enqueue an RQ job.
- Contact Redis.
- Register a link callback.

The periodic job guarantees execution. Retry provides the immediate operator path.

This choice accepts up to one maintenance interval of normal scheduling latency when capacity is available.

### 13.2 Retry

Keep the existing authorization and POST view. The current endpoint requires management change permission and reports the result of its own call at `P/views.py:3765-3801`.

Map `LinkResult` directly to messages.

| Result | Operator message |
|---|---|
| `LINKED` | Device linked to the adapter. |
| `FAILED_RETRYABLE` | The link failed. Show the safe reason and explain that automatic retry remains scheduled. |
| `BLOCKED` | Explain the ownership or configuration issue. |
| `BUSY` | Another adapter link operation is already running. |
| `DEFERRED` | The adapter link is pending. NetBox will retry it. |
| `SUPERSEDED` | The management settings changed during the operation. The new settings are pending. |
| `PROVISION_PENDING` | Provisioning must complete before linking. |
| `DELETED` | The management record was deleted during the operation. |
| `OUTCOME_UNCONFIRMED` | Explain what this attempt did and that NetBox could not confirm the stored result. |

An adapter success followed by a failed local outcome write must not produce an unconditional success message.

A failure whose error write fails still reports that invocation's safe failure and the missing local confirmation.

### 13.3 Periodic maintenance

Keep `RefreshDeviceSyncCacheJob` and its five-minute schedule.

The existing job has a 600-second RQ timeout, a separate work budget, deadline-bounded lock waits and separate repair, drain and settlement shares. See `P/jobs.py:23-58,99-130,185-219,296-346`.

Use the existing pass order.

| Pass | New responsibility |
|---|---|
| 1 | Fetch one bounded inventory snapshot and apply current observations |
| 2 | Drain retirements and durable link requests, including pending rekeys |
| 3 | Compact and drain eligible intent contributions |
| 4 | Sweep settlements |

Retain a reserved link share and the later passes' reserved shares.

Change pass 2 to query durable demand independently of the snapshot.

Its candidates include:

- Unserved requests.
- Unresolved control authorizations.
- Pending source rekeys.
- Missing bindings.
- External input-version mismatches.
- Due retryable failures.
- Incomplete retirements.

An inventory timeout does not erase these candidates.

A proven broad adapter outage may suppress repeated HTTP attempts for that tick. Persisted work remains available to the next tick.

Order candidates by:

1. Due time.
2. Least recently attempted.
3. Stable management identity.

Use a bounded batch and persisted rotation. Give retirement and active work separate opportunities to progress.

The existing repair clock and capped rotation address starvation at `P/models.py:549-553` and `P/sync_cache.py:398-419`. Preserve that fairness property.

### 13.4 Deadline propagation

Every invocation receives one absolute monotonic deadline.

For the periodic job, the upper limit is the existing `before_drain` cutoff calculated at `P/jobs.py:371-386`.

For each operation:

```python
send_deadline = min(
    pass_deadline - settlement_reserve,
    monotonic_now + per_request_cap,
)
```

Use `delivery._under_deadline` for every adapter operation, including:

- Metadata discovery.
- Binding.
- Control.
- Control resolution.
- Notification.
- Retirement.

That helper uses an independently abortable session, a monotonic wall-clock limit, and discards late results. See `P/delivery.py:249-313`.

A request timeout based solely on a gap between bytes is insufficient. The existing `requests_until` implementation also treats reads and writes differently at `P/adapter_client.py:168-178,329-338`.

Additionally:

- Check remaining time before candidate discovery, lock acquisition, each transaction and every HTTP dispatch.
- Bound `lock_timeout` and `statement_timeout` by the remaining database budget.
- Reserve time for outcome recording and lock release.
- Never begin another phase after its cutoff.
- Leave durable work pending when the budget expires.
- Propagate the system job's timeout exception.

Do not initiate a synchronous intent drain from the link's completion transaction.

### 13.5 Provision completion

The current hourly backstop advances provision tombstones with a deadline at `P/jobs.py:275-293`.

Its successful lifecycle save requests durable link work. It does not execute that work.

Provision mapping must use the same assignment authority. Generate `M` and `T` before the provision request, persist them with the provision tombstone, and transfer them to the resulting management row.

The existing provision flow can submit the remote job before creating the management row at `P/onboarding.py:444-488`. The adapter maps a provisioned device through onboarding at `A/core/onboarding.py:836-867`.

Bring that mapping operation into the binding service with a provision-specific, pre-control phase. A provision job cannot publish ordinary control or complete the plugin link.

Provision cleanup must retire the original assignment. Remove the bare-ID deletion path currently used at `P/provision_lifecycle.py:357-379` and `P/adapter_client.py:969-976`.

### 13.6 Page renders

The dashboard and management table currently invoke sync-cache refresh at `P/views.py:2638-2654,2903-2909`.

Retain bounded read-side observation.

A page render can:

- Refresh authoritative mirror fields.
- Display current pending or failed status.
- Record a conditionally valid divergence observation.

It cannot execute link work, adopt a mapping or allocate a competing outcome.

Update the existing banner and table column to distinguish pending, retryable and blocked states. Their current rendering locations are `P/templates/netbox_nso_plugin/device_nso_tab.html:43-66` and `P/tables.py:93-108`.

Pending state must outrank an old successful last-sync badge.

---

## 14. Restore and rebuild

### 14.1 Why a watermark alone is insufficient

The existing restore command closes the deployment gate, reads adapter receipts, advances intent and route sequences, resolves outstanding claims and resumes the gate. See `P/management/commands/nso_intent_restore.py:112-192`.

That protects sequence reuse for the receipts it can inspect.

An old link request can still be in transit during restoration. It might carry a revision greater than every request currently visible in the adapter.

Advancing a sequence cannot revoke that request.

Use an explicit writer-epoch transition.

### 14.2 Plugin database restore

Extend `nso_intent_restore` as follows.

1. Keep plugin mutations and system jobs quiesced.
2. Acquire the deployment recovery guard.
3. Request an exclusive adapter writer transition.
4. The adapter waits for admitted link and intent mutations to finish.
5. Generate and durably install a fresh writer epoch `W2`.
6. Reject all requests carrying `W1`, including delayed creates, notifications, retirements and intent sends.
7. Return a coherent adapter authority and receipt snapshot.
8. Persist `W2` in the restored plugin database.
9. Mark all restored management rows pending and source-fenced.
10. Invalidate old control confirmations, read admissions and delivery baselines.
11. Reconcile restored assignments with the adapter ledger.
12. Retire assignments that the authoritative restored inventory no longer owns, subject to explicit restore validation.
13. Allocate fresh assignment identities for restored management relationships where required.
14. Resolve the old intent receipts using their stored recipient identities.
15. Advance the existing intent and route sequences using the existing recovery rules.
16. Rebind and re-establish control through the normal link runner.
17. Resume normal mutation only after the recovery checks pass.

The restore process must not accept an adapter assignment merely because its numeric NetBox device ID matches a restored row.

A conflicting ownership history remains blocked for operator resolution.

The adapter writer transition is a privileged recovery operation. An ordinary plugin request cannot choose a new writer epoch or silently adopt the adapter's current epoch after rejection.

Make the transition resumable with a persisted recovery operation UUID. Repeating an interrupted restore must recover the same transition result or fail closed.

A pre-existing deployment gate remains the operator's gate. Preserve the existing ownership-of-resume behavior at `P/management/commands/nso_intent_restore.py:178-191`.

### 14.3 Adapter rebuild

A rebuilt store starts with:

- A fresh `S`.
- No enabled plugin writer.
- No trusted device lifetime evidence.
- No inherited control confirmations.

Pair it with the current plugin through the deployment recovery procedure.

The plugin invalidates every binding from the previous store. It requests fresh bindings and control, even when every integer ID happens to match.

Existing read-admission reset ordering and equal-born conflict handling must remain intact. See `P/read_gate.py:785-815`.

### 14.4 Adapter database restore

Restoring an adapter database backup can restore its old store UUID as well as its device IDs and receipts.

The current startup code reuses an existing `StoreMeta` record at `A/store/meta.py:30-55`. Normal startup therefore cannot distinguish a restored copy from its original database.

Require the adapter restore procedure to:

1. Start with mutation admission closed.
2. Rotate the store UUID and its born value.
3. Invalidate active writer admission.
4. Fence restored queued jobs and unresolved execution claims.
5. Run the coordinated recovery procedure.
6. Enable normal service only after pairing.

Make an adapter restore an explicit deployment operation. A routine process restart must preserve the store identity.

The operational requirement to identify an actual database restore is a real dependency. Section 19 describes its limit.

---

## 15. What is deleted

### Plugin

Delete the following link implementation from `signals.py`.

- `sync_scope_to_adapter`
- `_queue_scope_sync`
- `_sync_committed_scope_to_adapter`
- `_link_to_adapter`
- `_onboard_into_adapter`
- `_sync_source_change`
- `_notify_adapter`
- `_start_link_attempt`
- `_record_link_error`
- `_record_link_outcome`
- `_locked_link_attempt`
- The link-specific mapping comparisons
- `LINK_NOT_RECORDED`
- The best-effort bare-ID offboard callback

The current implementations occupy `P/signals.py:762-1196`.

Move the reusable source invalidation behavior into its authoritative service.

Delete these model fields:

```text
adapter_link_attempt
adapter_link_outcome_attempt
```

They are currently defined at `P/models.py:554-557`.

Also delete:

- The independent mapping repair branches in `P/sync_cache.py:398-475`.
- Attempt-based warning writes in `P/sync_cache.py:268-285`.
- The Boolean control-push interface at `P/management_lifecycle.py:145-212`.
- Direct renderer-audit control replacement at `P/renderer_audit.py:387-394`.
- The old plugin client onboard, patch and notification behavior.

Keep generic intent-attempt counters. They represent a different operation and are outside this replacement.

### Adapter

Delete or replace in place:

- Public unfenced device creation and rekey operations used by the plugin.
- Unfenced scope PUT.
- Unfenced link sync-notify.
- Unfenced plugin offboarding by numeric ID.
- The independent scope reconciliation and associated snapshot-based offboarding job.
- The independent managed interface-intent replacement job.
- Transaction commits inside source and scope primitives that participate in the new link transaction.

Retain reusable claim, onboarding, read invalidation, failover safety and job admission primitives.

There is one active HTTP contract. No legacy request body, optional ordering header or older endpoint remains able to mutate plugin-managed devices.

Regenerate the API schema and any generated clients from the new API definitions.

---

## 16. Mechanical enforcement

Use two small guards.

### 16.1 Database constraints and trigger

The plugin database enforces:

```text
0 <= link_served <= link_requested

served disposition requires:
    link_served = link_requested
    link_source_revision = link_requested
    link_control_revision = link_requested
    complete binding
    no open control authorization
    no pending source rekey
    ready provision state
    empty link error
```

A narrow trigger additionally rejects:

- Rewinding requested or served revisions within an assignment.
- Changing `M`.
- Changing the NetBox device without a fresh `T` and durable predecessor retirement.
- Changing a source, assignment or provision ownership while control permission remains open.
- Changing a qualifying management content field without advancing demand.
- Clearing the source fence without complete current binding evidence.

Use the same declared field set for the writer and generated trigger definition.

A separate instance guard verifies that a changed effective instance ID has corresponding child invalidations. Use a deferred check where the complete transaction must be visible.

The external device and IP triggers only advance source-version evidence.

### 16.2 API and writer guard

Add a small AST or OpenGrep check to CI that rejects direct calls to the low-level link mutation primitives outside their designated modules.

Cover these concrete failure cases:

- A signal registering link work through `transaction.on_commit`.
- A renderer audit directly calling `set_scope`.
- A scheduler calling `upsert_failover_ips` for plugin reconciliation.
- A public endpoint committing scope before settings.
- A plugin client sending a bare-ID PATCH, scope PUT, notify or DELETE.
- A signal or inventory repair writing link outcome fields directly.

Allow the transaction-local primitives inside the binding service and their legitimate non-link uses.

Test the guard with deliberately failing and neighboring valid fixtures. Bound the guard to these known cases. Do not attempt to infer arbitrary Python call graphs.

The database invariants and required API types provide the primary enforcement. The static check catches accidental reintroduction of the old entry points.

---

## 17. Scenario disposition

| # | Scenario | Outcome and deciding mechanism |
|---|---|---|
| 1 | Retry of a served row encounters changed addresses during discovery | Retry persists new demand first. The locked footprint detects the changed references. No control is sent. The request remains pending until a later run captures the new addresses. |
| 2 | `auto_apply` changes A→B→A during notify | Both saves advance demand. The original notification receipt names the older revision. Transaction E discards it. The latest A still requires a new successful request. |
| 3 | Source establishes ID 7, repair adopts ID 8 before control | Repair cannot directly adopt ID 8. Any legitimate mapping replacement advances demand and invalidates the binding. Transaction C requires the exact source receipt for ID 7. It cannot redirect that control to ID 8. |
| 4 | Instance ID corrected from X to Y | The instance writer locks membership and children, advances demand and fences sources. An in-flight X bind cannot finalize for Y. A mapped child rekeys under its assignment. An unmapped child recovers any committed X binding before changing it to Y. An outstanding control permission must first be resolved. |
| 5 | Delayed PATCH to B arrives after a newer no-op change to A | The replacement binding operation for A advances the adapter revision even though the source epoch stays unchanged. The older B operation receives `stale_revision`. |
| 6 | Old notify still executing during a successor | Notification admission and link mutations serialize on the adapter's guarded device and assignment state. An executing sync owns the device claim. The successor waits within budget or receives `device_busy`. Superseded queued jobs cannot execute. |
| 7 | Scheduler fetched scope A, plugin subsequently wrote B | The scheduler's independent scope and IP writer is deleted. There is no stale write path for A. |
| 8 | Stored ID now belongs to another NetBox device at the same epoch | The device UUID, assignment, owner and effective source fail binding validation. The foreign device receives no mutation. |
| 9 | Provision or repair saves near cutoff, or Redis stalls | Saves perform transactional database scheduling only. There is no link commit hook or Redis enqueue. The bounded maintenance pass runs the work when time permits. |
| 10 | Form loaded before claim is saved afterward | Link-owned fields are excluded from the form's persisted write set. The locked writer advances current demand without overwriting existing phase evidence or unresolved authorization. |
| 11 | Old inventory warning races a newer success | The observation compares the captured requested and served revisions, binding and source identity. The newer success invalidates the observation. A valid warning creates pending demand that a later success clears. |
| 12 | Outcome write fails for success or failure | The request was durable before HTTP. Neither failed settlement can advance `link_served`. The next run replays the operation or resumes it. Retry reports its own outcome and missing confirmation. |
| 13 | Onboard committed remotely, local ID write failed, desired source changes | The adapter ledger identifies the original device through `T` and `N`. The later binding request finds it even though the plugin never stored its ID. It rekeys that same owned device. |
| 14 | Only `manage_description` changes | The qualifying input list uses the persisted Boolean column. The request revision changes, and the fresh control document contains the newly derived attribute set. |
| 15 | Management row moves to another device and source, then a second row takes its old device | The first assignment is retired durably. Both successors wait for that closure. The adapter permits only the verified successor for the old NetBox owner. Delayed requests of the retired assignment are permanently rejected. |
| 16 | Two creates before and after a device/source reassignment are in flight | The old create carries a different `T`. Retirement serializes against it and creates a tombstone even if the create has not arrived. The new create uses a fresh assignment after closure. The old operation cannot subsequently establish ownership. |
| 17 | Committed onboard or rekey loses its response | Equal-revision replay revalidates the ledger and actual device, then returns the original binding. A replay neither creates another device nor increments the epoch twice. |
| 18 | Pending rekey points at a foreign device or unrelated null-owner row | The old ID is only a locator. The binding service rejects it as a rekey candidate. It resolves the exact owner and desired identity, creating a separate device if safe. An existing operator hold blocks automatic mutation. |
| 19 | Desired identity exists with a null owner | The binding service adopts that exact identity under its claim and uniqueness checks. It confirms the assignment, owner and source before authorizing control. |
| 20 | Recipient changes between control and notify, even with identical serial, owner, source and epoch | Notification requires `S`, `U`, the active assignment and the current control receipt. A recreated recipient or one with empty control cannot satisfy the receipt. Recovery repeats binding and control. |
| 21 | Plugin restored behind adapter with old requests in flight | Restore installs a fresh writer epoch under exclusive adapter admission. Previous requests are rejected. All restored rows become pending and source-fenced. Existing intent watermarks and receipts are reconciled before normal operation resumes. |
| 22 | Rebuild leaves a foreign ID and repair has flagged operator action | The operator hold blocks automatic binding changes. The adapter independently rejects mutation of the foreign ownership. Retry can recheck evidence but cannot override ownership. |
| 23 | `auto_apply` disabled or description management enabled immediately before accepting intent | Intent acceptance appends durable work. Claim formation waits for current control. Adapter acceptance checks the exact control receipt. No new intent is evaluated under the superseded settings or permanently retired because scope installation was late. |
| 24 | Adapter deletion occurs after snapshot and link re-onboards before repair | Binding acceptance detects the new lifetime and invalidates delivery baselines in the same transaction. The renderer audit produces repair contributions for the new recipient. The obsolete inventory snapshot cannot overwrite the result. |
| 25 | Pending rekey points at a reused foreign ID while desired identity is free | A source rename requires a current assignment-owned device. The foreign ID fails that check. The adapter may establish a separate safe binding. It never renames the foreign device. |

---

## 18. Verification plan

### 18.1 Test infrastructure

Use real PostgreSQL in both repositories.

For the plugin:

- Real NetBox models, forms, permissions and renderer writers.
- Real transaction boundaries.
- Separate database connections for competing requests and workers.
- Real Django test client requests for Retry, management editing and page rendering.
- Real `RefreshDeviceSyncCacheJob` and provision backstop entry points.
- Isolated database per test run.

For the adapter:

- Real FastAPI routing and request validation.
- Real SQLAlchemy sessions and database constraints.
- Real claim acquisition, source-family fences, receipt writes and queued jobs.
- A controlled NSO transport boundary where execution proceeds beyond link admission.

For paired tests:

- Run the real adapter application against its isolated database.
- Connect the plugin through its actual HTTP client.
- Use an HTTP boundary harness to delay, duplicate, reorder or lose responses.
- Keep database coordination real.

Use database barriers, held row locks, transactional test triggers and independent connections to produce ordering failures. Do not mock a management row, a claim, the renderer writer or a database commit.

### 18.2 Red-first regression sequence

First capture failures against the existing entry points for the behaviors that already exist.

| Regression | Existing behavior to expose |
|---|---|
| Lost successful outcome | An older failure can become visible after the newer result write fails |
| No-send control | Retry ends with no durable pending work |
| Failed rekey | Periodic maintenance does not resume the pending rekey |
| Wrong control recipient | The control function can obtain a different adapter ID from its caller |
| Same-value ABA | Equality of final values cannot distinguish intervening edits |
| Stale warning | Inventory observation can compete with a real link outcome |
| Split control commit | An error after attribute replacement leaves partial adapter control |
| Scheduler overwrite | Previously fetched control can overwrite newer pushed state |
| Delayed source operation | A later no-op rekey does not prevent an earlier request from applying |
| Intent before control | An accepted contribution reaches the adapter before new control is installed |

Where the new protocol requires new endpoints, write failing contract and integration tests before implementing those endpoints. A missing endpoint is only the initial red test. Each behavioral assertion must also fail against a deliberately weakened implementation of its ordering or ownership check.

### 18.3 Acceptance tests

| AC | End-to-end verification |
|---|---|
| **1. Exclusive execution** | Start Retry and maintenance on separate connections. Pause the first at each HTTP phase. Assert that the second does not dispatch. Kill the first session and verify recovery. Separately delay a remotely accepted request beyond client timeout and verify adapter-side serialization. |
| **2. Current outcome or pending** | Save source and control edits through real forms while each phase is paused. Include A→B→A. Assert that no old completion or failure settles newer demand. |
| **3. Lost success remains recoverable** | Use a temporary database trigger that rejects only the successful settlement update. Confirm remote completion, unchanged served revision and visible pending state. Remove the trigger and run maintenance. Assert successful replay and a clear banner. |
| **4. No-send remains pending** | Start Retry from a served row. Change the device's primary address between discovery and acquisition. Assert no control request, no notify and durable demand. Run maintenance and verify both sends and success. |
| **5. Automatic rekey recovery** | Reject the first source binding request at the HTTP boundary. Confirm the source fence remains. Run a later maintenance tick without a save or Retry. Verify corrected identity, epoch, scope and notification. |
| **6. Correct recipient and source** | Exercise unmapped rekey, provision ownership, remap before control, remap after control, instance correction, foreign-ID reuse and delayed source requests. Assert the exact recipient of every effective mutation in the adapter database. |
| **7. Warning freshness** | Delay the inventory HTTP response. Complete Retry first and then release the old snapshot. Assert no stale warning. Repeat with observation first and verify a later successful link clears it. |
| **8. Retry's own result** | Issue authenticated Django POST requests. Race a competing writer after the attempt settles and before the redirect. Assert the returned message describes that invocation, including busy, superseded and unrecorded results. |
| **9. Deadline safety** | Run real job entry points with held database locks, a response that drips bytes, an abandoned adapter call, a near-cutoff provision completion and an unavailable Redis boundary. Verify no new link sends after cutoff and progression of subsequent maintenance passes. |
| **10. Old path removed** | Assert model schema, registered receivers, HTTP contracts and static guard fixtures. Confirm no old counter, callback or independent mutation path remains reachable. |

### 18.4 Additional adapter integration tests

Run these against the real adapter database.

1. Two simultaneous binding requests for a previously absent identity.
2. Two assignments competing for a null-owner device.
3. An old source request arriving after a newer no-op source request.
4. A lower-revision control operation arriving after a higher-revision binding.
5. Equal revision with a different source or control document.
6. An original onboard response lost after commit.
7. A real rekey response lost after commit.
8. A failure immediately after scope attribute replacement.
9. A failure between address replacement and control receipt.
10. An active-OOB address refusal.
11. A running sync holding a claim while a rekey is attempted.
12. A revoked sync worker attempting late publication.
13. A queued sync whose binding was superseded before worker start.
14. Control resolution racing the original control PUT in both orders.
15. Retirement racing a device creation that has not reached the adapter.
16. A new device with the same integer ID and source epoch.
17. An adapter restore preserving old numeric IDs and old ledger rows.
18. A writer-epoch transition while requests are paused before and after admission.
19. An obsolete intent contribution arriving after control replacement.
20. A stale scheduler snapshot with the managed reconciliation writer removed.

For each race, assert the database state, receipt identity, effective control, assignment owner and queued job evidence. HTTP success codes alone are insufficient.

### 18.5 Small ordering-model check

I enumerated three small in-memory models while developing this design.

| Model | Orderings examined | Violations with guard | Violations without guard |
|---|---:|---:|---:|
| Delayed source, control and notification operations | 120 | 0 | 90 |
| Delayed create across assignment retirement and succession | 40 | 0 | 22 |
| Control authorization, resolution and source edit | 6 | 0 | 1 |

These models check the ordering principles in isolation. They do not model PostgreSQL lock behavior, transaction failures, deployment recovery or the complete application. They are supporting design evidence only.

---

## 19. Remaining risks and explicit tradeoffs

### 19.1 Literal HTTP overlap after timeout

A strict guarantee that two HTTP handlers can never exist concurrently is impossible when one client can time out after the adapter has read its request.

The design guarantees exclusive normal plugin execution and serialized, fenced adapter effects.

If acceptance condition 1 requires physical absence of overlapping network handlers, it needs clarification. That interpretation conflicts with the settled timeout behavior in the brief.

### 19.2 Availability during an uncertain control operation

A source correction or device reassignment can be delayed by an uncertain control write during an adapter outage.

Removing the authorization interlock restores the race described in section 10. The design prioritizes source correctness over immediate availability of those edits.

### 19.3 Restore identification

A restored adapter database that preserves every stored identity and starts without the recovery procedure cannot reliably identify itself as restored.

The deployment must enforce the restore transition before enabling mutation admission. An independent deployment identity outside the restored database would strengthen this requirement.

### 19.4 Assignment handoff and existing intent

A device reassignment can leave significant existing operator-owned state associated with the previous device.

The handoff must distinguish a successor managing that same NetBox device from a new management relationship for a different device. Never transfer existing deployment authority across that distinction.

Conflicting execution history or unresolved irreversible device operations must block automatic handoff for operator review.

### 19.5 Scheduling latency and capacity

Removing the link commit callback makes ordinary link execution asynchronous.

The five-minute job provides a recovery clock, but no finite per-run cap can guarantee a five-minute completion time for an arbitrarily large backlog.

Expose pending age, blocked count, unresolved control age, retirement backlog and oldest unserved request. Use those measurements to size the maintenance budget.

### 19.6 Session pooling

The execution lock requires a stable PostgreSQL session. Transaction-mode connection pooling cannot safely carry that lock across HTTP calls.

Verify the actual deployment connection topology before implementation. Use a dedicated session-capable connection for the runner if required.

### 19.7 Implementation verification

The repositories and services were read-only for this design. The proposed schema, lock graph, API changes and regression suite still require implementation and real integration testing.

---

## 20. Final recommendation

Adopt the durable management-row request, immutable assignment ledger, serialized runner and fenced three-phase adapter protocol as one coordinated release.

The essential change is that **a link is complete only when the adapter has durably confirmed the exact source, complete control and sync admission for the current committed request**.

An interrupted operation leaves durable work. A superseded operation loses authority. A different adapter device needs independent proof of ownership. A restored deployment needs a new writer epoch.

Those rules give the plugin and adapter one shared definition of successful linking and one recovery path.
