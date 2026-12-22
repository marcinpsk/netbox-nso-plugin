# Adapter link job (#1930)

Status: split at the round-5 cap. The plugin scheduling core (A) is ratified; adapter
admission and restore (B) are not. Record of the design-blind flow: brief, blind designs,
merge, ratify rounds.

## 1. Brief

### Decision

Choose the shape that replaces the `on_commit` adapter link callback, so that the link
attempts for one management row cannot race each other and every link outcome is
either recorded or left as resumable work.

### What the link does today

The adapter link connects one `NSODeviceManagement` row (one NetBox device managed by
NSO) to its adapter device row. One attempt runs these steps
(`signals._sync_committed_scope_to_adapter`, `signals._link_to_adapter`):

1. Onboard (`POST /api/v1/devices`) when the row has no `adapter_device_id` or was just
   created. The adapter call runs while the row is locked; the returned id and source
   epoch are saved in that transaction (`signals._onboard_into_adapter`).
2. Or rekey when `source_rekey_pending` is set: a fenced two-transaction sequence
   (`signals._sync_source_change`). Transaction 1 takes the deployment gate, the device
   intent lock and the row lock, invalidates source admissions. Then `PATCH
   /api/v1/devices/{id}` runs outside any transaction. Transaction 2 re-checks the source
   tuple and clears `source_rekey_pending`. A 404 on the PATCH re-onboards.
3. Push the control state (`management_lifecycle.push_management_control`): it locks
   the device, its address rows and the management row, reads the row again and sends
   `PUT` scope (`set_control_state`) to the row's current `adapter_device_id` while the
   locks are held. It returns False when the row has no adapter id or its addresses
   changed. A 404 re-onboards once and pushes again.
4. Send sync-notify (`POST .../sync-notify`) so the adapter syncs now.
5. Record the outcome on the row: `adapter_link_error` ("" on success, a message on
   failure), shown as the NSO tab banner and in the device table.

Who starts an attempt:

- Every sanctioned save of the row: the `post_save` receiver queues
  `transaction.on_commit(_sync_committed_scope_to_adapter)` (`signals._queue_scope_sync`).
  It is skipped while `onboard_status` is `provisioning` or `provision_failed`, and for
  saves that only write mirror fields (except the save that completes a provision).
- The "Retry adapter link" button (`views.NSOAdapterLinkRetryView`) runs one attempt
  synchronously in the request and reports that attempt's own outcome.
- The link repair (`sync_cache.reconcile_device_links`, pass 2 of the 5-minute
  `RefreshDeviceSyncCacheJob`) changes a broken mapping and re-saves the row, so the
  save's callback runs the attempt. It skips rows with `onboard_status` or
  `source_rekey_pending` set (`sync_cache._broken_links`). Rows over the per-run cap
  get a warning instead (`sync_cache._flag_link_error`).
- The last-sync mirror pass and a page render write a "mapping is broken" warning
  (`sync_cache._refresh_row` -> `_flag_link_error`).

How attempts are fenced today: each attempt takes the next `adapter_link_attempt`
number under the row lock, runs the adapter calls without a lock, then records under
the row lock only when no later attempt recorded (`adapter_link_outcome_attempt`) and
the row's `_link_mapping` tuple still equals what the attempt saw. `_flag_link_error`
takes an attempt number too, so an older callback cannot clear a newer warning.

### Open defects this design must close

From the PR #159 reviews (card #1930 holds the full list):

- **D1** A success whose outcome write fails (lock timeout, DB error) is lost; an older
  attempt's failure can then be recorded (4691262663).
- **D2** A control push that sends nothing (`push_management_control` returns False)
  ends the attempt with no outcome and no resumable work: no scope push, no
  sync-notify, no banner (4691262672).
- **D3** Failures before the confirmed push record without a mapping fence; the push's
  own locked mapping is not returned to the attempt (4708072367).
- **D4** A rekey whose PATCH fails stays pending forever: the repair skips
  `source_rekey_pending` rows, so only Retry or another save resumes it (4708072384).
- **D5** A stale attempt can push control settings to the adapter id that still serves
  the old source while `source_rekey_pending` is set (A5). Onboarding an unmapped row
  can leave `source_rekey_pending` set, so the attempt reports success while the read
  gate still rejects device data (A6).
- **D6** A rekey or remap during sync-notify lets success be recorded for a mapping the
  attempt never notified (A9/A15). An A-B-A remap inside the push window passes both
  mapping reads (A19). An `NSOInstance.adapter_instance_id` corrected between load and
  onboarding makes the attempt fail with a stale banner (A20); the sweep warning reads
  that id without the instance lock (4688237883, card #1929).
- **D7** A delayed rekey PATCH for source A can finalize an older epoch over a newer one
  after an A->B->A rekey: the finalize compares only the source tuple.
- **D8** A stale inventory snapshot warning takes a newer attempt number than a retry
  that started before it, so the retry's success cannot clear it (fixed in place in
  80f4420b with a mapping check; the attempt-number scheme is still the cause).

### Constraints

- Postgres, Django ORM, NetBox plugin. Plugin code runs in web requests and in RQ
  workers (system jobs). There is no long-running plugin daemon.
- Declared lock order L2-L8, enforced at runtime (`apply_state.LockOrderViolation`):
  the deployment gate (`deployment.lock_mutation`), the device intent lock (L4), the
  management row (L5), source rows such as the device and its IP addresses (L6),
  intent revisions (L7). `intent_state.mirror_transaction` / `intent_transaction` take
  a declared footprint.
- System jobs must finish inside their RQ timeout (PR #159). Each pass of
  `RefreshDeviceSyncCacheJob` has a budget share and a monotonic deadline; adapter
  sends take an absolute cutoff (`delivery._under_deadline`).
- No backwards compatibility: one version, change shapes in place, delete the old path
  in the same change (workspace rule).
- Adapter changes are allowed (`marcinpsk/nso-adapter`). Adapter facts: onboard is
  idempotent for the same NSO identity and NetBox device and answers 409 when another
  NetBox device owns the identity; the rekey PATCH answers 404 for a missing device and
  409 for a claimed identity; the scope PUT is a full replace.
- Existing durable-work precedent in the plugin: the intent outbox (`outbox.py`,
  `drain.py`): a durable row per contribution, an on-commit fast path, a periodic sweep
  in `RefreshDeviceSyncCacheJob` that drains leftovers, and a per-key claim that lets
  one drain run at a time.
- Operator-visible contract: the NSO tab banner (`adapter_link_error`), the device
  table column, and the Retry button's message stay.

### Observable acceptance conditions

1. Two attempts for one row never run adapter calls at the same time.
2. After the last change to a row, the recorded outcome is the outcome of an attempt
   that started after that change, or the row shows link work as pending.
3. A success whose outcome write fails leaves the work pending; the next run records
   success, and no older failure replaces it (D1).
4. A control push that sends nothing leaves the work pending; a later run sends the
   scope push and sync-notify and records an outcome (D2).
5. A failed rekey PATCH is resumed by the periodic job without operator action (D4).
6. No control push and no success while the row's rekey or provision is unfinished, and
   the control push goes to the adapter id that the attempt linked (D5, D6).
7. A sweep warning never replaces a newer success and is never left uncleared by a later
   success for the same mapping (D8).
8. The Retry button still reports the outcome of the attempt it ran.
9. Link work inside system jobs stays inside the job's deadline.
10. The attempt-number fence (`_start_link_attempt`, `_record_link_error`,
    `adapter_link_outcome_attempt`) and the `on_commit` link callback are deleted, not
    kept beside the new path.

### Evidence pointers

- Plugin: `netbox_nso_plugin/signals.py` (link path, lines ~700-1160),
  `management_lifecycle.py` (`_update_management_control`), `sync_cache.py`
  (`_refresh_row`, `_flag_link_error`, `_broken_links`, `reconcile_device_links`),
  `views.py` (`NSOAdapterLinkRetryView`), `jobs.py` (`RefreshDeviceSyncCacheJob`),
  `models.py` (`NSODeviceManagement` link fields), `outbox.py`, `drain.py`,
  `apply_state.py`, `intent_state.py`.
- Adapter: `nso_adapter/api/devices.py` (`onboard_device`, `rekey_device`),
  `nso_adapter/core/onboarding.py`.
- Card #1930 result log (the PR #159 review findings it collected).

### Candidate shapes

- **S1** Durable link request on the management row: a requested counter that every
  qualifying change bumps, a claim that one runner holds per row, and a completion
  that records against the request it served.
- **S2** A separate link-job table (one row per management row) with a lease, modelled
  on the intent outbox.
- **S3** Hold the row lock across the whole adapter round trip, so attempts serialize
  on the lock and the outcome is written in the same transaction.

## 2. Blind designs

Inputs: the brief in section 1 without its candidate-shapes subsection. Each designer
read the code itself. Neither saw the other design before both were complete.

### 2.1 Design A (Claude Opus 5.5, drafted in the session before reading design B)

**Shape: level-triggered link work on the management row, run under a DB-clock lease
(S1 with the outbox lease precedent).**

Data on `NSODeviceManagement`:

- `adapter_link_claimed_at` (DB clock, null) and `adapter_link_claim` (UUID, null): the
  lease. Taken and released under the row lock. `LINK_LEASE` is longer than the
  attempt's total cutoff, the same rule as `drain.LEASE` > `drain.SEND_DEADLINE`.
- `adapter_link_served` (digest, blank): the link target that the last recorded outcome
  served. The target is the `_link_mapping` tuple plus the row's control fields
  (`managed_attributes`, `auto_apply`, `sync_before_apply`).
- `adapter_link_outcome_at` (DB clock, null): when that outcome was recorded.
- Kept: `adapter_link_error` (banner), `adapter_link_attempted_at` (repair rotation).
- Deleted: `adapter_link_attempt`, `adapter_link_outcome_attempt`, `LINK_NOT_RECORDED`,
  `_start_link_attempt`, `_record_link_error`, the `on_commit` link callback.

Pending rule (level-triggered, so no write can forget to request work): a row has link
work when `onboard_status == ""` and either `digest(target) != adapter_link_served`, or
the last outcome is a failure whose retry is due.

Module: `link_job.py`, interface `run_link(management_pk, *, deadline=None) ->
LinkOutcome` with outcomes `LINKED`, `FAILED(message)`, `PENDING(reason)`, `BUSY`,
`GONE`. It is the only caller of `onboard_device`, `patch_device`, `sync_notify` and the
link's control push, and the only writer of `adapter_link_error`.

One attempt:

1. Claim under the row lock (L5): refuse with `BUSY` when a live lease exists; record
   the claim token and `claimed_at = now()`. Compute the cutoff `min(deadline, start +
   LINK_ATTEMPT_BUDGET)`.
2. Onboard or rekey, each adapter call bounded by the cutoff (`delivery._under_deadline`).
   Every write back (onboard result, rekey finalize) happens under the row lock and
   checks the claim token. A token mismatch ends the attempt with no write.
3. Control push: `push_management_control` returns what it sent and to which
   `adapter_device_id`, read under its own locks, and refuses while
   `source_rekey_pending` or `onboard_status` is set. It sends nothing to a row whose
   rekey is unfinished (D5).
4. Sync-notify to the adapter id the push used (D6).
5. Record under the row lock with the token check: `adapter_link_error`,
   `adapter_link_served = digest(target that the push sent)`, `adapter_link_outcome_at
   = now()`, release the claim. A target that changed since the push stays pending.

Why no two attempts' adapter calls overlap, even with a stalled worker: every adapter
call of an attempt ends by its cutoff (pre-check plus waiter abort, PR #159), and the
lease outlives the cutoff, so a new claim can only start after the old attempt's last
possible send. The rekey PATCH of a stalled attempt therefore cannot land after a newer
rekey (D7), with no adapter change.

Who runs it:

- After commit of a qualifying save: an `on_commit` kick calls `run_link` for that row
  (latency only; `BUSY` is fine because the running attempt or the sweep finishes it).
- `RefreshDeviceSyncCacheJob`: a pass over rows with pending link work, inside its
  budget share. It also resumes a pending rekey (D4) and an expired lease (worker crash,
  RQ timeout, D1).
- Retry button: runs `run_link` synchronously and reports its outcome; `BUSY` says an
  attempt is running.

Sweep warnings (`_flag_link_error`): written by the link module only, under the row
lock, when no live lease exists, the classified target equals the current target, and
the inventory snapshot is newer than `adapter_link_outcome_at` (DB clock). A warning
therefore never replaces a newer success, and a later success replaces it (D8).

Locks: the claim and every write take only L5 (and the L2/L4/L5/L6 sets that rekey
transaction 1 and the control push take today). No DB lock is held across an adapter
call beyond what onboarding and the control push hold today.

Failure behaviour: worker crash or RQ timeout leaves the lease to expire and the work
pending. Adapter outage records `FAILED`; the sweep retries. Lock timeout at record
leaves the work pending (D1). Row deleted: `GONE`.

Guard: an opengrep rule that allows calls of `onboard_device`, `patch_device`,
`sync_notify` and writes of `adapter_link_error` / `adapter_link_served` only in
`link_job.py`.

Tests (real DB, real threads, adapter faked at the HTTP boundary): two concurrent
`run_link` calls (one `BUSY`); a failing outcome write followed by a sweep run that
records success; a push skipped by an address change that the next run completes; a
failed PATCH resumed by the sweep; a stale snapshot warning that does not replace a
newer success; Retry outcomes.

### 2.2 Design B (codex gpt-6.1-sol, effort high, blind)

Input: section 1 without the candidate shapes, plus read-only access to both repos. It
did not see design A. Summary (full text kept with the session evidence):

- A separate `NSOAdapterLinkWork` table keyed by NetBox device id (survives management
  deletion), with `generation` from a Postgres sequence, `pending`, `not_before`,
  `observation_token`, `source_prepared_generation`.
- `request_link(writer, management_id, reason)` inside every sanctioned mutation
  transaction (management settings, source, provision, Device/IP, NSOInstance id), with
  the work row in the mutation footprint at L5.
- Runner exclusion by a session advisory lock (new L3) held for the whole run, no lease.
- One execution transaction holds L4-L6 (and NSOInstance `FOR SHARE`) across source,
  control and notify calls, up to ~28 s.
- Adapter protocol: a link-head row per NetBox device with a generation high-water
  mark, `ensure_source` / `complete_control` (control + sync admission in one adapter
  transaction) / `ensure_absent`, durable receipts for replay.
- Renderer audit's control reconcile and the offboard path move under the same owner.
- `on_commit` only enqueues an RQ job; the request never contacts the adapter.
- Warning admission by an observation token captured before the inventory read.

## 3. Merge

### 3.1 Divergence table

| # | Decision | A | B | Evidence | Disposition | Consequence |
|---|---|---|---|---|---|---|
| V1 | Runner exclusion | DB-clock lease on the row | Session advisory lock, no expiry | The outbox uses a DB-clock lease (`drain.LEASE`, `_db_now`) and has no session-pinned connection. A session lock needs a pinned backend and leaks on a reused connection; B lists that as its own risk. | **A** (lease). | The lease must outlive the attempt's total cutoff, including SQL (adopt B's statement-timeout point, V9). |
| V2 | Delayed adapter request after the client gave up | Claimed the cutoff makes overlap impossible | Adapter fence needed | Correct for B: `_under_deadline` aborts the client socket; the adapter keeps processing a request it already read. A's D7 claim is REFUTED. | **B in substance, smaller mechanism**: rekey PATCH carries `expected_source_epoch`; the adapter compares it under its all-family fence after the refresh (`core/onboarding.py:885-893`) and answers 409 `source_changed`. Control PUT carries a monotonic `control_seq`; the adapter refuses a lower one. | Adapter change: two optional request fields become required in one version. No receipt table. |
| V3 | Pending representation | Level-triggered digest of the link target vs `adapter_link_served` | Edge-triggered generation bumped by `request_link` in every mutation | A digest cannot be forgotten by a writer; a generation needs every writer of mapping or control fields (including `.update()` paths in `sync_cache`) to call `request_link`. Call site that differs: `sync_cache._mirror_management(current, adapter_device_id=...)`. | **A**. | Device/IP changes are not in the row digest: control convergence for them stays with the renderer audit (V7). |
| V4 | Locks across adapter calls | Only what onboarding and the control push hold today | L4-L6 held across source + control + notify (~28 s) | Holding L4 blocks every intent mutation of the device for the whole round trip. A closes D6 through the digest of what the push sent (a change after the push leaves the row pending). | **A**. | The control push returns the recipient id and the digest it sent, read under its own locks. |
| V5 | Separate table vs row fields; deletion | Row fields; deletion out of scope | Table survives deletion; durable `ensure_absent` | Card #1930 scopes the link, not offboarding. Onboard is idempotent per identity and NetBox device (`core/onboarding.py:253-276`), so a crash before saving the id re-adopts on the next run. | **A**; durable offboard named as a follow-up. | An adapter row orphaned by a management delete during onboarding stays an open item (section 6). |
| V6 | Replay receipts | Re-run idempotent steps | Adapter receipts per stage | Onboard idempotent, PATCH to the current target is a no-op (`onboarding.py:894-897`), scope PUT is a full replace; a repeated sync-notify queues one more sync. | **A**. | A crash after notify can cause one extra sync job. |
| V7 | Control writers | Link push and renderer audit reconcile both stay | Audit runs through the link owner | Both call `_update_management_control` under the same footprint and send the current state; the stale-write risk is closed by `control_seq` (V2). D5 applies to both. | **A**, with the rekey/provision gate moved into `_update_management_control` so both callers get it. | One control function owns the gate and the sequence. |
| V8 | Fast path | Inline `on_commit` kick | `on_commit` enqueues an RQ job | The intent outbox drains inline on commit (`signals._drain_intent_pushes`); the link runs inline today. The banner on the redirect stays current. | **A**. Undispositioned risk: request latency during an adapter outage (bounded by the attempt budget). | Round 1 to attack. |
| V9 | SQL bound | Lock waits only | `statement_timeout` from the remaining budget | Correct for B: `jobs.py:99` bounds lock waits, not statement time; the lease rule needs a bound on every step. | **B**. | |
| V10 | Warning ordering | DB-clock snapshot time vs `adapter_link_outcome_at` | Observation token captured before the inventory read | A token needs no clock. | **B**: the token is `(digest, adapter_link_outcome_seq)`, captured before the inventory read. | |
| V11 | Onboard clears `source_rekey_pending` | Not stated | Yes | A6 | **B**. | |
| V12 | Outcome types | `LINKED/FAILED/PENDING/BUSY/GONE` | Adds "adapter acknowledged, record failed" | Retry must say the link landed but was not recorded (today's `LINK_NOT_RECORDED`). | **B**: `UNRECORDED`. | |
| V13 | Pending in the UI | Banner only | Show pending work, also with no error | An operator cannot see owed work today. | **B**. | Template and table change. |

### 3.2 Merged design r1

Module `link_job.py` owns the link. Interface:

```python
run_link(management_pk: int, *, deadline: float | None = None) -> LinkOutcome
# LINKED | FAILED(message) | PENDING(reason) | BUSY | GONE | UNRECORDED
drain_links(*, deadline: float, rotation: dict) -> tuple[int, int]
link_pending(mgmt) -> bool
observe_broken(observation: LinkObservation, message: str) -> bool
```

Data on `NSODeviceManagement` (one migration; `PLUGIN_MIGRATION_HEAD` bumped):
`adapter_link_claim` (UUID, null), `adapter_link_claimed_at` (DB clock, null),
`adapter_link_served` (digest, blank), `adapter_link_outcome_seq` (bigint),
`adapter_control_seq` (bigint, from a Postgres sequence at send time). Kept:
`adapter_link_error`, `adapter_link_attempted_at`. Deleted: `adapter_link_attempt`,
`adapter_link_outcome_attempt`.

Link target digest: the `_link_mapping` tuple (with `NSOInstance.adapter_instance_id`)
plus `managed_attributes`, `auto_apply`, `sync_before_apply`. Pending: `onboard_status
== ""` and (`digest(target) != adapter_link_served` or the last outcome failed and its
retry is due).

Attempt:

1. Claim under L5: `BUSY` if `adapter_link_claimed_at > now() - LINK_LEASE`; else write
   a new token and `claimed_at = now()`. Cutoff = `min(deadline, start +
   LINK_ATTEMPT_BUDGET)`; `LINK_LEASE` > budget + SQL margin. Every statement runs with
   `statement_timeout` and `lock_timeout` from the remaining budget.
2. Source: onboard (no id) or rekey (`source_rekey_pending`). Adapter calls run under
   `delivery._under_deadline`. The rekey PATCH sends `expected_source_epoch`; a 409
   `source_changed` reads the adapter device, adopts its epoch when it is still this
   NetBox device's, and retries once. Write-backs run under L5 with the token check;
   onboard clears `source_rekey_pending`.
3. Control: `_update_management_control` refuses while `onboard_status` or
   `source_rekey_pending` is set, takes `control_seq` under its locks, and returns
   `(adapter_device_id, digest)` of what it sent, or `None` (no send: the row stays
   pending).
4. Notify the returned `adapter_device_id`.
5. Record under L5 with the token check: `adapter_link_error`, `adapter_link_served =
   digest`, `adapter_link_outcome_seq += 1`, release the claim. A failed record returns
   `UNRECORDED` and leaves the claim to expire; the work stays pending.

Callers: an `on_commit` kick for qualifying saves; `drain_links` as a pass of
`RefreshDeviceSyncCacheJob` within the repair share (also picks expired leases and
pending rekeys); the Retry view (synchronous, reports its own outcome); the repair
writes the mapping and lets the digest make the row pending. Warnings go through
`observe_broken` with a token captured before the inventory read.

Adapter: `DevicePatch.expected_source_epoch` (required), compared under the all-family
fence; scope PUT `control_seq` (required), stored per device, lower refused with 409.

Guard: opengrep rule; only `link_job.py` calls `onboard_device`, `patch_device`,
`sync_notify` and writes `adapter_link_error`, `adapter_link_served`,
`adapter_link_claim`; only `_update_management_control` calls `set_control_state`.

Deleted: `_sync_committed_scope_to_adapter`, `_link_to_adapter`, `_start_link_attempt`,
`_record_link_error`, `_record_link_outcome`, `_locked_link_attempt`,
`LINK_NOT_RECORDED`, the attempt fields, `_flag_link_error`'s attempt logic.

### 3.3 Unresolved going into round 1

- V8 inline kick vs RQ enqueue (request latency in an outage).
- Whether the digest misses a link-relevant input.
- Whether `control_seq` is needed given the audit reconcile heals stale control.

## 4. Ratify rounds

Section 0 (REFUTED claims with evidence and reopening condition):

- R0-1. A's claim "the cutoff makes adapter-side overlap impossible, so D7 needs no
  adapter change" is REFUTED by B: a client abort does not stop the adapter from
  processing a request it already read. Reopens if the adapter gains request
  cancellation on client disconnect.

### Round 1 (gpt-6.2-astra, effort high, on r1): NOT-RATIFY

Blockers B1-B9, non-blocking N1-N4. Verified in session before revision:

- B3: `_update_management_control` looks the row up by `device_id` and sends to its
  current `adapter_device_id` (`management_lifecycle.py:155-191`). Confirmed.
- B4: `NSOInstanceForm` edits `adapter_instance_id` (`forms.py:225-230`); the source
  fence compares only the FK and the name (`management_lifecycle.py:55-78`). Confirmed.
- B5: the adapter rekey to the current target returns without an epoch change
  (`core/onboarding.py:894-897`). Confirmed.
- B7: the adapter `scope_reconcile` job pulls the plugin scope and writes attributes and
  failover IPs directly (`core/scheduler.py:160-162`); the scope PUT commits in
  `set_scope` before settings and IPs (`api/scope.py:75-104`). Confirmed.
- B9: provision completion saves `ONBOARD_EVIDENCE_FIELDS` (`provision_lifecycle.py:
  465-471`), the save that queues a link attempt, from inside a system job. Confirmed.
- B1, B2, B6, B8: interleavings over code already read; accepted.

All nine blockers and N1-N4 accepted. Dispositions changed: V1 (lease kept for plugin
ownership only), V2, V3, V7, V8.

### 3.4 Merged design r2

Changes from r1 (verbatim list):

1. The digest is replaced by a revision: `adapter_link_revision`, bumped by a Postgres
   `BEFORE UPDATE` trigger when a link input column changes (precedent: the freeze
   triggers of migration 0039). Pending is `adapter_link_served_revision <
   adapter_link_revision`. (B1, B2)
2. Retry, and a repair that proves an unchanged id dead, bump the revision explicitly.
   (B1, B8)
3. The runner carries its claimed revision across its own write-backs under the row
   lock. (B2)
4. The control push receives the expected target and compares it before sending. (B3)
5. Every outcome write, success or failure, is fenced on the claimed revision and the
   gates. (B3, N3)
6. `adapter_instance_id` cannot change while a row of that instance is mapped; onboard
   holds the instance row `FOR SHARE`. (B4)
7. A per-device source-request high-water mark on the adapter, advanced on a no-op too.
   (B5)
8. AC1 is restated as one live plugin sender plus ordered adapter effects. (B6)
9. The adapter's scheduled control writes are removed; the scope PUT becomes one
   transaction with a control sequence check. (B7)
10. Adapter mutations check the expected NetBox owner. The 404 re-onboard paths stay.
    (B8)
11. `on_commit` only enqueues an RQ job; system-job entry points pass their cutoff; the
    link pass has its own budget share. (B9)
12. Link fields are stale-save protected (N1). The observation token is carried through
    repair (N2). Outcome types are split (N3). `netbox_device_claimed` on onboard
    recovers through the rekey path (N4).

**AC1 restated (change 8).** "At most one plugin attempt per row holds the right to
send at any time (the lease), and an adapter effect of a superseded attempt that
arrives late cannot apply after an effect of a newer attempt (sequence fences on the
adapter)." Reason: a client cannot stop the adapter from executing a request it already
read (R0-1); the defects D1-D8 are about outcomes and ordering, which this predicate
covers. A late sync-notify only queues one more sync job.

**Data on `NSODeviceManagement`** (one migration, `PLUGIN_MIGRATION_HEAD` bumped):

| Field | Meaning |
|---|---|
| `adapter_link_revision` (bigint) | Bumped by the trigger on a change of: `device_id`, `nso_instance_id`, `nso_device_name`, `onboard_status`, `adapter_device_id`, `adapter_source_epoch`, `source_rekey_pending`, `adapter_incarnation`, `managed_attributes`, `auto_apply`, `sync_before_apply`. Retry and a dead-id repair bump it explicitly. |
| `adapter_link_served_revision` (bigint) | The revision the last successful outcome served. |
| `adapter_link_claim` (UUID, null), `adapter_link_claimed_at` (DB clock, null), `adapter_link_claimed_revision` (bigint, null) | The lease and the revision it serves. |
| `adapter_link_outcome_seq` (bigint) | Incremented by every recorded outcome; half of the warning token. |
| `adapter_link_retry_at` (DB clock, null) | Backoff after a recorded failure. |
| kept: `adapter_link_error`, `adapter_link_attempted_at` (repair rotation) | |
| deleted: `adapter_link_attempt`, `adapter_link_outcome_attempt` | |

All link fields join `_STALE_SAVE_PROTECTED_FIELDS` and the mirror-only field set, so a
form save cannot write them back and their own writes start no attempt (N1).

**Pending and eligibility.** Owed: `onboard_status == ""` and `served_revision <
revision`. Eligible now: owed, no live lease, and `retry_at` is null or past. The
sweep, the UI ("link pending") and Retry use the same owed predicate.

**Module `link_job.py`** (the only module that calls `onboard_device`, `patch_device`,
`sync_notify`, and writes the link fields):

```python
run_link(management_pk: int, *, deadline: float, force: bool = False) -> LinkResult
drain_links(*, deadline: float, rotation: dict) -> tuple[int, int]
observe_broken(observation: LinkObservation, message: str) -> bool
link_owed(mgmt) -> bool
```

`LinkResult`: `LINKED`, `FAILED(message)`, `FAILED_UNRECORDED(message)`,
`LINKED_UNRECORDED`, `PENDING(reason)`, `BUSY`, `GONE`. `deadline` is required: every
entry passes its absolute cutoff.

**One attempt:**

1. Claim (L5, short transaction): `force` bumps the revision first (Retry). Refuse
   `BUSY` on a live lease; `PENDING("not owed")` when nothing is owed. Write token,
   `claimed_at = now()`, `claimed_revision = revision`, and take `request_seq =
   nextval('nso_link_request_seq')`. Cutoff = `min(deadline, now + LINK_ATTEMPT_BUDGET)`;
   `LINK_LEASE` > budget + SQL margin; every statement has `statement_timeout` and
   `lock_timeout` from the remaining budget.
2. Source, each adapter call under `delivery._under_deadline`:
   - no `adapter_device_id`: onboard, holding L5 and the `NSOInstance` row `FOR SHARE`
     (L6). On `netbox_device_claimed`, look the adapter device up by NetBox id and, when
     it is this device's, adopt it and continue as a rekey (N4).
   - `source_rekey_pending`: rekey transaction 1 as today, then `PATCH` with
     `request_seq`, `expected_netbox_device_id`. A 404 re-onboards (kept). Transaction 2
     clears the fence only if the token and revision still match.
   - Each write-back runs under L5: token and `revision == claimed_revision` must hold;
     after the write the trigger bumps the revision, and the runner sets
     `claimed_revision` to the new value in the same transaction (its own write is not
     a new request). Onboard clears `source_rekey_pending` (A6).
3. Control: `_update_management_control(device_id, expected=LinkTarget(pk, revision,
   adapter_device_id, source_epoch))` compares under its locks before sending, refuses
   while `onboard_status` or `source_rekey_pending` is set, takes `control_seq =
   nextval('nso_control_seq')` under the locks, and sends `control_seq` and
   `expected_netbox_device_id`. No send returns `PENDING`; the row stays owed.
4. Notify the expected `adapter_device_id`, only if the revision still matches.
5. Record (L5, short transaction): token, `revision == claimed_revision` and the gates
   must still hold. Success: `served_revision = claimed_revision`, error "",
   `outcome_seq += 1`, release the lease. Failure: error message, `retry_at`,
   `outcome_seq += 1`, release the lease, revision unserved. A superseded attempt
   records nothing and returns `PENDING("superseded")`. A record that cannot commit
   returns `*_UNRECORDED`; the lease expires and the row stays owed.

**Callers.** Qualifying saves: an `on_commit` hook that only enqueues an RQ job
`run_link(pk, deadline=job cutoff)`; enqueue failure loses nothing because the row is
owed. `RefreshDeviceSyncCacheJob`: a link pass with its own budget share after the
repair, least-recently-attempted first, also covers pending rekeys and expired leases.
Retry: `run_link(pk, deadline=request cutoff, force=True)`, synchronous; the message
reflects its `LinkResult`. Repair: writes the mapping (the trigger makes the row owed)
or bumps the revision for a proven-dead unchanged id.

**Instance id (B4).** A change of `NSOInstance.adapter_instance_id` is refused while any
management row of that instance has an `adapter_device_id`: model validation plus a
`BEFORE UPDATE` trigger (fail closed). The edit takes the instance row `FOR UPDATE`;
onboard holds it `FOR SHARE`, so an unmapped row cannot register with an id that
changes under it.

**Warnings (N2).** `LinkObservation` carries `(pk, revision, outcome_seq)` read before
the inventory request and is carried unchanged into repair and warning decisions.
`observe_broken` writes only under L5 when the token is unchanged and no live lease
exists; it records the warning without serving a revision.

**Adapter changes:**

- `Device.source_request_hwm` (bigint). `PATCH` requires `request_seq` and
  `expected_netbox_device_id`; under the all-family fences, after the refresh, it
  refuses `request_seq <= hwm` (409 `stale_request`) and an owner mismatch (409
  `owner_mismatch`), then sets `hwm = request_seq`, also on a no-op. Onboard sets
  `hwm` when it creates or adopts.
- Scope PUT requires `control_seq` and `expected_netbox_device_id`. One transaction
  under a device row lock: refuse `control_seq <= Device.control_hwm` (409
  `stale_control`) and an owner mismatch; write attributes, settings and failover IPs;
  set `control_hwm`. `set_scope` stops committing.
- `scope_reconcile` keeps its offboard of devices absent from the plugin list and stops
  writing attributes and IPs.
- A plugin DB restore can rewind the plugin sequences below an adapter hwm: a live
  runner that receives `stale_request` or `stale_control` advances its sequence past
  the returned hwm once and retries (only a restore can make a live claim's sequence
  stale, because a newer claim always takes a later value).

**Guard.** opengrep rule: only `link_job.py` calls `onboard_device`, `patch_device`,
`sync_notify` and writes the link fields; only `_update_management_control` calls
`set_control_state`. The revision trigger and the instance-id trigger are DB guards.

**Deleted:** `_sync_committed_scope_to_adapter`, `_link_to_adapter`,
`_start_link_attempt`, `_record_link_error`, `_record_link_outcome`,
`_locked_link_attempt`, `LINK_NOT_RECORDED`, the attempt fields,
`_flag_link_error`'s attempt logic, the adapter scheduler's scope writes.

**Out of scope, named:** durable offboard (an adapter row orphaned when the management
row is deleted during onboarding); the renderer audit's control reconcile keeps its own
schedule (it shares the control gate and `control_seq`).

### Round 2 (gpt-6.2-astra, effort high, on r2): NOT-RATIFY

Closed: B1, B5, B7, B9, N1, N2, N3. Not closed: B2 (via C1), B3 (via C5), B4 (via C3),
B6 (via C2), B8 (via C2, C4), N4 (via C6). New blockers C1-C9. Verified in session:
C1 (`managed_attributes` is a property over `manage_description` and `manage_enabled`,
`models.py:769-777`), C8 (one shared snapshot for the mirror and repair passes,
`jobs.py:361-366`). The rest are interleavings over code already read; all accepted.

The reviewer names the recurring mechanism: **adapter admission** across source,
control, notify and restore (C2, C4, C7). r3 replaces the per-endpoint fences with one
admission rule, and round 3 asks for two verdicts: A on the plugin scheduling core, B on
adapter admission.

### 3.5 Merged design r3

Changes from r2 (verbatim list):

1. The trigger column list comes from one constant `LINK_INPUT_FIELDS` (real columns,
   including `manage_description` and `manage_enabled`); the migration and a test both
   read it, and the test asserts that every column `managed_attributes` reads is in it.
   New rows insert with `revision = 1`, `served_revision = 0`; the migration makes every
   existing row owed once. (C1)
2. One adapter admission rule replaces the separate source and control watermarks, and
   covers onboard, PATCH, every scope PUT and the link's sync-notify. (C2, C4, B6, B8)
3. `NSOInstance.adapter_instance_id` is immutable while any management row references
   the instance (mapped or not); a correction moves the rows to a corrected instance,
   which arms the rekey fence through the FK change. (C3)
4. A verified adapter row with a null NetBox owner is adopted through onboard. (C4)
5. Gates are per stage: a failed PATCH records `FAILED` while the rekey is still pending;
   control and success need it cleared. (C5)
6. A recovered id from `netbox_device_claimed` is saved with `source_rekey_pending =
   True` and the admission invalidation in one transaction. (C6)
7. Plugin DB restore is an explicit ordering boundary in the restore procedure. (C7)
8. For the shared maintenance snapshot, only the repair decides repair-or-warning per
   broken row; the mirror pass no longer warns. An identical warning does not advance
   `outcome_seq`. Page renders still warn through `observe_broken`. (C8)
9. Saves inside a budgeted system job do not enqueue the RQ kick; the link pass finds
   the owed row. (C9)
10. Retry checks the lease before it bumps the revision; a bump clears `retry_at`;
    forced Retry ignores backoff; a no-send or a superseded attempt releases its claim.
    (non-blocking findings)

**Adapter link admission (one module, `core/link_admission.py`).** Every link mutation
carries `LinkRequest(netbox_device_id, request_seq, expected_binding)`, where
`expected_binding = (nso_instance, nso_device_name, source_epoch)`, or `None` for an
onboard that creates. In one transaction, under one per-device row lock taken before the
existing family fences (the adapter's claim-before-device order is kept):

1. Refuse `request_seq < device.link_hwm` (409 `stale_request`, detail carries `hwm`).
2. Refuse when `device.netbox_device_id` is set and differs (409 `owner_mismatch`), or
   when the current binding differs from `expected_binding` (409 `binding_changed`,
   detail carries the current binding). A null owner is refused by PATCH, PUT and notify
   and adopted only by onboard.
3. Set `device.link_hwm = request_seq` (equal is accepted: the stages of one claim share
   one `request_seq`), run the effect in the same transaction, and return the binding
   read inside that transaction.

Effects: onboard (create or adopt, sets `link_hwm`); PATCH (rekey; a no-op still
advances `link_hwm`); scope PUT (attributes, settings and failover IPs in one
transaction; `set_scope` stops committing); notify (admits the sync job in the same
transaction; the existing queued-incumbent answer keeps its own reason). The 409
reasons are distinct, so the plugin client can tell them apart.

Ordering argument: any accepted request of a newer claim raises `link_hwm`, so every
later-arriving request of an older claim is refused at step 1, whatever endpoint it
used (C2). A binding change (rekey) is visible at step 2 to every request that expected
the old binding, also with the same `request_seq`.

Plugin side: a claim takes `request_seq = nextval('nso_link_request_seq')`; every stage
of that attempt sends it. The renderer audit's control reconcile takes its own
`nextval` under its locks and does not send while the row is owed or claimed, so it can
never carry a lower sequence than a live claim that started after it.

**Restore (C7).** The restore procedure (`nso_intent_restore`) gains a link step:
restart the adapter (this drops every in-flight request, so nothing pre-restore can be
admitted later), read the adapter's maximum `link_hwm`, set `nso_link_request_seq`
above it, then start the plugin workers. A live runner that still receives
`stale_request` stops with `FAILED("link sequence behind the adapter; run the restore
procedure")` instead of advancing the sequence itself.

**Verdict request for round 3.** A: the plugin scheduling core (revision, owed
predicate, claim, per-stage gates, record, callers, warnings, guard). B: adapter link
admission and the restore boundary.

### Round 3 (gpt-6.2-astra, effort high, on r3): A RATIFY, B NOT-RATIFY

**Verdict A: RATIFY r3** for the plugin scheduling core (revision, owed predicate,
claim, per-stage gates, record, callers, warnings, guard). Closed: C1, C3, C5, C6, C8,
C9, B2, B3, B4, N4.

**Verdict B: NOT-RATIFY r3** for adapter admission and restore. Not closed: C4, C7, B6,
B8. New blockers, all B: E1 (two creates for one management row after an edit of its
NetBox device and source consult different device-row watermarks; next variant of C2,
general rule: every pair of effects that AC1 orders must consult a common key that
survives the edit), E2 (a committed source operation whose response is lost cannot be
replayed: the replay meets `binding_changed`), E3 (a pending rekey whose stored id now
belongs to another NetBox device has no recovery), E4 (the restore must stop the old
senders before the database is replaced). Non-blocking: keep the dead-rekey reset
marker in the same local transaction; implement notify on the transaction-neutral job
admission primitive.

### 3.6 Adapter admission r4 (B only; A unchanged from r3)

Changes from r3 (verbatim list):

1. The ordering key is the plugin management row, not the adapter device row: the
   adapter keeps `LinkHead(management_key, hwm)`, and every link mutation (create
   included) locks and checks that row. (E1)
2. One bounded recovery branch for `binding_changed`, an onboard that meets an existing
   binding, and `owner_mismatch`. (E2, E3)
3. The restore procedure stops the old senders before the database is replaced. (E4)
4. Notify uses the transaction-neutral job admission primitive; the dead-rekey reset
   marker is written in the same local transaction as the replacement id. (non-blocking)

**Admission r4.** Every link mutation carries `LinkRequest(management_key,
netbox_device_id, request_seq, expected_binding)`. `management_key` is the plugin
`NSODeviceManagement` pk (stable across edits of its device and source). In one
adapter transaction:

1. `INSERT ... ON CONFLICT DO NOTHING` then `SELECT ... FOR UPDATE` the `LinkHead` row
   of `management_key`. This is the first lock of every link mutation, before the
   device row and the family fences (the adapter's existing claim-before-device order
   follows it).
2. Refuse `request_seq < head.hwm` (409 `stale_request`).
3. For a mutation on an existing device: refuse an owner mismatch (409
   `owner_mismatch`) and a binding mismatch (409 `binding_changed`), each with the
   current owner and binding in the detail. For a create: refuse when the NetBox device
   or the NSO identity already has a row (409 `netbox_device_claimed` /
   `identity_claimed`, with the existing row's id, owner and binding).
4. Set `head.hwm = request_seq`, run the effect, return the binding read in the same
   transaction.

Because every request of one management row locks the same `LinkHead` row first, a
request of an older claim that arrives after any accepted request of a newer claim is
refused at step 2, whichever device row or identity either one names (E1). A deleted
and re-created management row gets a new pk; its interaction with in-flight requests of
the old pk stays with the durable-offboard follow-up, and adapter uniqueness on
`netbox_device_id` still refuses a second create for the same device.

**Recovery branch (plugin runner, once per stage, same claim and `request_seq`).** On
`binding_changed`, a create conflict, or `owner_mismatch`:

1. Re-resolve with reads: the adapter device by NetBox id, and by the desired NSO
   identity.
2. Our device exists (owner equals this NetBox device): adopt its id and its current
   binding under the claim (local write with the rekey fence kept), then send one
   admitted request with that exact expectation: a no-op PATCH when its binding already
   equals the desired source, else a PATCH to the desired source. Finalize locally only
   from the binding the accepted request returned (E2).
3. No device for this NetBox device, and the stored id has another owner: drop the
   stale pointer under the claim (keep the rekey fence and the admission invalidation)
   and onboard the desired identity with the same `request_seq` (E3).
4. The desired identity belongs to another NetBox device: record `FAILED` with the
   operator-visible conflict ("NSO identity is claimed by another NetBox device").
5. Any other answer, or a second conflict: record `FAILED`; the row stays owed with
   backoff.

**Restore r4 (E4).** Preconditions in `nso_intent_restore`, in order: (a) stop the old
web, RQ and audit senders (all plugin processes) before the plugin database is
replaced; (b) bring the restored database up with the deployment gate in its exclusive
transition, so no new link admission starts; (c) restart the adapter; (d) read the
maximum `LinkHead.hwm`; (e) set `nso_link_request_seq` above it; (f) open the gate and
start the plugin processes. A live runner that still receives `stale_request` records
`FAILED("link sequence behind the adapter; run the restore procedure")`.

### Round 4 (gpt-6.2-astra, effort high, on r4): B NOT-RATIFY, A stays RATIFY

Closed: E1, E2, E3, E4, C7, B6 (for the per-row AC1). Not closed: C4 (F2), B8 (F2, F3).
New blockers: F1 (the other direction of E1: two management rows in turn address one
adapter device, so a delayed request of the first row passes the first row's head and
overwrites the second row's control), F2 (an unowned adapter row for the desired
identity falls through to `FAILED`; r4 lost r3's adoption rule), F3 (recovery during
notify changes the recipient after the scope PUT, so success can be recorded for a
recipient that never got the control state). Verdict A: no finding reopens it.

### 3.7 Adapter admission r5 (B only; A unchanged from r3)

Changes from r4 (verbatim list):

1. **Every key rule.** A link mutation compares and advances the watermark of every key
   it affects, in one transaction: the `LinkHead` of its management row and the
   `link_hwm` of the adapter device row it reads or writes (adopt, PATCH, no-op PATCH,
   PUT, notify, and the row a create inserts). Lock order: `LinkHead`, then the device
   row, then the existing family fences. Both watermarks come from one allocator, so a
   request of any older claim, from any management row, is refused by whichever key a
   newer request already advanced. (F1)
2. **Complete recovery table** (plugin runner, under the claim, same `request_seq`):

   | Re-resolved state | Transition |
   |---|---|
   | A device owned by this NetBox device exists | adopt its id and binding, keep the rekey fence, send one admitted no-op or rekey PATCH with that exact expectation, finalize from the accepted binding |
   | No owned device; the desired identity has a row with a null owner | send an admitted onboard **adoption** of that row with its observed binding; the adapter rechecks the null owner, the binding and that this NetBox device owns no row, then assigns the owner and advances both watermarks in one commit (r3 rule restored) |
   | No owned device; the stored id has another owner; the desired identity is free | drop the stale pointer (keep the fence and the admission invalidation), onboard the desired identity |
   | The desired identity is owned by another NetBox device | `FAILED` with the operator-visible conflict |
   | Anything else, or a second conflict in one stage | `FAILED`, owed, backoff |

   A recovery that replaces the adapter id also invalidates delivery baselines, as the
   repair does today (`sync_cache.invalidate_delivery_baselines`). (F2, non-blocking)
3. **Same-recipient rule.** A success needs the scope PUT and the notify of one claim to
   name the same final adapter id and binding. A recovery that changes the recipient or
   the binding after the scope PUT persists the fenced recovery, releases the claim and
   returns `PENDING`; the next claim pushes and notifies the recovered target. (F3)
4. Notify admits through `admit_coalescible_job` in the admission transaction; the
   queued-incumbent answer is translated after the commit. (non-blocking)

### Round 5 (gpt-6.2-astra, effort high, on r5): B NOT-RATIFY, A stays RATIFY

Closed: F1, F2, F3, C4. Not closed: B8 (G1, G2). New blockers:

- **G1** (next variant of the recovery table): a pending rekey whose stored id resolves
  to an unrelated row with a null owner falls through to `FAILED` on every run. Fix:
  the drop-and-onboard branch also covers a stored row with a null owner and an
  identity other than the desired one (the existing repair regression expects this).
- **G2** (next variant of the same-recipient rule): an adapter store rebuilt between the
  scope PUT and notify can hold an identical `(id, owner, source, epoch)` with empty
  scope and lower watermarks, so notify passes. Fix: the device stores the
  `request_seq` of its last successful scope PUT; notify requires it to equal the
  notifying claim's `request_seq`.
- **G3** (new mechanism, restore): a plugin restore brings back rows whose
  `served_revision` and clear rekey fence describe an older binding; a reconcile before
  repair can run a newer source's read body against the restored row. Fix: before the
  deployment gate reopens, make every restored mapped row owed and arm its rekey fence.

Non-blocking: distinguish a device watermark advanced by another management row from
an allocator behind the adapter (the `stale_request` banner); keep the notify helper's
"no admission" result as owed work.

## 5. Verdict

- **A, the plugin scheduling core: RATIFIED on r3** (round 3, confirmed in rounds 4
  and 5). Scope: the link revision and its trigger, the owed predicate and eligibility,
  the DB-clock lease, per-stage gates, the record rules, the callers (enqueue-only
  kick, link pass, Retry), warnings with the observation token, the instance-id rule,
  stale-save protection, the opengrep guard, and the deletions.
- **B, adapter link admission and restore: NOT RATIFIED at the round-5 cap.** The
  blockers cluster in one mechanism: adapter-side ordering and recovery across
  management rows, adapter rows, stages and restores. Every round closed the previous
  round's traces and found the next variant (C2 -> E1 -> F1, C4 -> E3 -> F2 -> G1,
  F3 -> G2) plus one new restore case (G3).

### Proposed split (operator decision)

**Core to build first: A against the current adapter API.** No adapter changes. It
closes D1, D2, D3, D4, D5 and D8, and the plugin-local parts of D6 (control and success
fenced on the claimed revision and the rekey/provision gates; the control push compares
the expected target under its locks). Its own acceptance predicate holds without B: a
real input change or an accepted Retry creates visible owed work, one live claim owns
it, only the claimed revision can be served, and interrupted work stays selectable
inside the job budget (reviewer's predicate, round 2).

**Left for B (new design card):** D7 and the second half of restated AC1 (a late
adapter effect of a superseded attempt cannot apply after a newer one), owner and
binding checks at the adapter, the recovery table beyond today's 404 re-onboard and
repair paths, and the restore boundary (E4, G3). These gaps exist on develop today;
the core does not widen them.

Why the core stands alone: no rule in A reads an adapter watermark, receipt or
admission answer; A's recovery uses the existing adapter answers (404 re-onboard,
idempotent same-owner onboard). Risk to weigh: the reviewer's round-5 note keeps "the
end-to-end link replacement blocked on B", meaning the link is not fully ordered until
B lands. The split ships A as the final plugin scheduling design, not a stopgap: B adds
fields to the same requests later.

### 5.1 Split core r6-A (operator chose the split, 2026-12-22)

r6-A is r3's verdict A with every element that sends to, or depends on, adapter link
admission removed. The adapter API stays as it is on develop. Changes from r3 (verbatim
list):

1. No `nso_link_request_seq` and no `nso_control_seq`. Requests carry no sequence, no
   `expected_netbox_device_id` and no expected binding. The PATCH, onboard, scope PUT and
   sync-notify requests keep their current shapes.
2. The plugin handles only the adapter answers that exist today: onboard 409
   `netbox_device_claimed` (lookup by NetBox id, adopt, save with
   `source_rekey_pending = True` and the admission invalidation in one transaction), the
   PATCH 404 re-onboard, and the PATCH 409 for a claimed identity (recorded as `FAILED`).
   A verified adapter row with a null NetBox owner is adopted through onboard, which the
   adapter already does (`core/onboarding.py:318`).
3. The restore link step (C7, E4, G3) moves to B. The plugin restore procedure does not
   change.
4. The adapter-side items of r2 and r3 move to B: the admission module, `link_hwm`,
   `source_request_hwm`, `control_hwm`, the 409 reasons, `set_scope` as one
   transaction, and the removal of the scheduler's scope writes.

Kept from r2 and r3, unchanged: the data table (3.4) with the revision trigger column list
from `LINK_INPUT_FIELDS` (r3 change 1); the owed predicate and eligibility; the DB-clock
lease and the cutoff; `link_job.py` and its interface; the claim and record fences on the
token and the claimed revision; per-stage gates (r3 change 5); the control push that
compares the expected `LinkTarget` under its locks and refuses while onboarding or a
rekey is unfinished; notify only while the revision matches; the callers (enqueue-only
`on_commit` kick, the link pass in `RefreshDeviceSyncCacheJob`, Retry with `force`,
budgeted saves that do not enqueue); the instance-id rule (r3 change 3) with its model
validation and trigger; warnings with the observation token (r3 change 8); stale-save
protection; the opengrep guard; the plugin deletions.

**Acceptance predicate for r6-A.** AC1 first half (one live plugin sender per row, the
lease), and AC2 to AC10 as written in section 1. AC6 holds for the plugin side: the
control push and success are fenced on the claimed revision and the gates, and the push
compares the expected target under its locks.

**Residual gaps, the same as on develop today, now owned by B:** D7; the second half of
restated AC1 (an adapter effect of a superseded attempt that the adapter executes after
the client cutoff can apply after a newer attempt's effect); adapter-side owner and
binding checks; recovery beyond the 404 re-onboard and the repair paths; the adapter
scheduler's scope writes; the restore boundary.

**Verdict request (round 6, the one counted round for the split core).** Does r6-A
satisfy its own predicate without B, and does it not depend on B for correctness,
recovery, authorization or integrity? Does it widen any residual gap compared with
develop?

### Round 6 (gpt-6.3-astra, effort high, on r6-A): NOT-RATIFY, design blocked

The one counted round for the split core. Three blockers, each checked in session
against the code:

- **H1** (caused by removing B): the repair refuses a mapping whose adapter row belongs
  to another NetBox device (`sync_cache.py:440-446`) and skips pending rekeys, but the
  owed predicate has no ownership condition. The migration makes every row owed, so the
  automatic link pass pushes scope to the foreign row, or PATCHes a reused id during a
  pending rekey. Develop reaches these rows only on an operator save or Retry. Smallest
  fix: verify the recipient (owner and binding, device GET) before an automatic send, and
  keep a foreign or ambiguous mapping ineligible.
- **H2** (already in r3's A): develop runs the link in the request's `on_commit`
  (`signals.py:914`), so control reaches the adapter before the save returns. The
  enqueue-only kick lets a following Accept deliver intent while the adapter still holds
  the old `auto_apply` or managed attributes (automatic Apply after the operator turned
  it off; a 422 refusal that retires the contribution). Smallest fix: park
  control-dependent delivery while the control revision is unserved, or keep the
  synchronous request-time run.
- **H3** (already in r3's A): the repair invalidates delivery baselines after a remap
  (`sync_cache.py:431`); the 404 re-onboard path (`signals.py:1098-1117`) does not. An
  automatic pass can re-onboard first and consume the evidence the repair would use, so
  the audit never recreates the lost intent. Smallest fix: invalidate delivery baselines
  in the same transaction as every replacement-id write.

Non-blocking: keep the dead-rekey reset marker with the replacement mapping; test the
instance-id trigger under concurrency; use the current adapter error contract
(`exc.detail["reason"]`); keep lease and deadline accounting separate; test the
assembled maintenance tick; bump `PLUGIN_MIGRATION_HEAD`.

**Status: blocked.** Under the skill, a split core does not split again. Next step is an
operator decision (section 6).

## 6. Open work and next action

- **Operator decision (design blocked after round 6).** Options:
  1. (Recommended) Override the cap for one round on r7-A: r6-A plus the three plugin-side
     fixes, chosen so the core cannot widen a develop gap by construction: keep the
     synchronous request-time link run for web saves (the RQ kick only where no request
     exists), make a row with an unverified, foreign or ambiguous recipient ineligible for
     automatic sends, and invalidate delivery baselines with every replacement-id write.
  2. Reunite A and B and continue B's design (G1-G3 plus H1) before any code.
  3. Drop the automatic link pass from the first increment: durable revision and lease
     only, attempts still started by saves and Retry as on develop. This closes D1-D3 and
     D8 but not D4.
- B: a new design card seeded with G1-G3, H1's atomic part, the round-5 non-blocking
  findings and section 3.7, created after A's first increment lands.
