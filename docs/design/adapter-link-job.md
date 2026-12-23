# Adapter link job (#1930)

Status: **v2 r5 RATIFIED** (section 7.9), plugin and adapter together, including the first
increment. The v1 flow (sections 1-6) split at the round-5 cap and its split core was
blocked in round 6; the operator then reunited the plugin and adapter parts and started
again from a fresh blind co-design (2026-12-22).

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


## 7. Design v2: plugin and adapter together

### 7.1 Brief v2

Operator decision 2026-12-22: option 2 (reunite A and B; the adapter part must be done),
with a fresh blind co-design by Fable and gpt-6.3-astra. The round caps of the skill are
overridden by the operator for this design.

The v2 brief is section 1 (today's link, D1-D8, constraints, AC1-AC10, candidate shapes)
plus:

- **Decision v2.** Design the complete link: plugin scheduling, running and recording
  for one management row, and what the adapter checks and stores so that link effects
  apply in order, to the right adapter device, and recover correctly.
- **Further facts** given to both designers: adapter ids and epochs do not prove
  identity; the no-op rekey keeps the epoch; the adapter scheduler writes scope and IPs;
  onboard adopts a null-owner identity; intent delivery depends on adapter control state;
  the repair invalidates delivery baselines; plugin restore runs through
  `nso_intent_restore`; `adapter_instance_id` is editable.
- **Settled fact:** R0-1 (a client abort does not stop the adapter).
- **25 scenarios** from rounds 1-6, stated as situations without their fixes: B1-B9,
  N1, N2, N4, C1-C9 shapes, E1-E3, F1-F3, G1-G3, H1-H3.

### 7.2 Blind designs v2

Isolation: both designers got the same brief file and read code only from worktrees that
do not hold this record (plugin develop 591c3b2f plus a README change, adapter develop
8262669). Both were told not to open this record, `.handoff/`, kb data or the earlier
round files; their tool calls and logs show no access to them.

- **Design F (Fable, Claude agent, read-only, default effort; full text `adapter-link-job/v2-design-f.md`).** One adapter request per
  attempt: `PUT /api/v1/netbox-devices/{N}/link` with `X-Link-Seq`. The adapter keeps a
  per-NetBox-device fence row, resolves the target by owner and identity (never by the
  plugin's stored id), and binds, replaces control and admits the sync in one
  transaction. Plugin: `link_requested`/`link_served` counters, a DB-clock lease with a
  frozen target, an on-commit fast path in process, a drain gate on link pending, and
  the repair reduced to "request link on divergence".
- **Design S (gpt-6.3-astra, codex, read-only, effort high; full text `adapter-link-job/v2-design-s.md`).** Three adapter phases
  (bind, replace control, notify) plus a control-resolution endpoint and a retirement
  endpoint; an immutable assignment UUID per management row and device, with a retired
  assignment ledger; a session advisory lock per row instead of a lease; a writer epoch
  for restore; input-version triggers for device and IP changes; a plugin drain gate and
  an adapter-side intent check; no on-commit execution (periodic job and Retry only).

### 7.3 Divergence table v2

| # | Decision | F | S | Disposition and evidence |
|---|---|---|---|---|
| W1 | Adapter operations per attempt | One request: bind, control, sync admission in one transaction | Three phases plus control resolution | **F.** One transaction removes the stage windows behind D5, D6, F3 and G2 by construction. S needs the control-authorization interlock (S section 10) only because control is a separate phase. Depth: one endpoint hides the whole decision. |
| W2 | Ordering key | Per NetBox device, one global sequence | Per assignment UUID, retirement tombstones | **F.** E1 (two creates of one row name different devices) and F1 (two rows address one device) both reduce to "order requests per adapter target"; requests act only on devices owned by N or by nobody, and the N fence orders all of them. Delayed requests of a moved row act on the old N and are refused once a newer request for that N is admitted. S's retirement ledger is kept as an open item only for offboard (W8). |
| W3 | Plugin execution exclusivity | DB-clock lease with token | Session advisory lock across HTTP | **F.** Precedent `drain.LEASE` and `_db_now`; works with any connection pooling (S 19.6 names the pooling risk). The adapter fence makes an overlap after lease expiry harmless. |
| W4 | When work runs | On-commit fast path in process, budget-aware in jobs; periodic pass; Retry | Periodic pass and Retry only | **F**, with the H2 drain gate. Keeps develop's latency; no Redis on the path (C9). |
| W5 | Demand from management-row inputs | Python compare in `save_management` | Writer plan plus trigger | **Trigger** (v1 r3 change 1, ratified): a `BEFORE UPDATE` trigger bumps `link_requested` from one constant `LINK_INPUT_FIELDS`, so raw updates cannot skip demand. |
| W6 | Demand from device address inputs | `dcim.Device` save receiver | Version table with triggers on device and IP rows | **F's receiver plus the existing control audit compare** (`renderer_audit.py:387-394` turned into compare-then-request). An address change does not change how the adapter admits intent, so H2 does not apply; drift within one audit cadence is acceptable. Unresolved U2 asks the reviewer. |
| W7 | Deterministic refusal (identity claimed, leftover, 422) | Marked served with a banner | Kept owed, blocked | **S.** A refusal marked served opens the drain gate and lets intent go to a stale or foreign `adapter_device_id`. Refusal keeps work owed with `link_retry_at` backoff. |
| W8 | Offboard on row delete | Kept by stored id (F risk 6) | Retirement endpoint and ledger | **Owner-keyed delete:** `DELETE /api/v1/netbox-devices/{N}/link` with `X-Link-Seq`, acting only on a device owned by N. A bare-id delete can remove a reused foreign id (an H1 shape). The full retirement ledger is not needed: the N fence orders a delayed create against the delete. |
| W9 | Restore | Advance sequence above the adapter maximum; fence rows only on mismatch | Writer epoch transition; fence every row | **v1 r4 procedure (E4, closed in round 4) plus S's fence-all.** F's watermark alone repeats C7 (an in-flight pre-restore request can carry a sequence above the visible maximum). Stop old senders, restart the adapter (drops in-flight requests), read the maximum fence, advance the sequence, make every mapped row owed and fenced (G3). A writer epoch is the alternative if a restart cannot be guaranteed. |
| W10 | Intent ordering | Plugin drain gate | Plugin drain gate and adapter `link_not_ready` check | **Plugin gate only.** An intent request formed while the link was served was accepted by the operator under that control state; applying it under that state matches the operator's order. Gate covers claim, takeover and forced delivery (`drain.py:490-505`). |
| W11 | Running sync during a rekey | Family fences, as rekey today; epoch-conditional publication refuses stale results | Device claim, `device_busy` | **F** (today's behavior). Unresolved U1 asks the reviewer. |
| W12 | Instance-id correction | Allowed; children owed and fenced | Allowed with membership locks | **Allowed** (replaces v1 r3 change 3): a trigger on `NSOInstance` bumps children and sets their source fence; the adapter resolves by owner, so a changed instance is a rekey. |

### 7.4 Merged design v2 r1

**Plugin data** (`NSODeviceManagement`): `link_requested` (bigint, insert 1),
`link_served` (bigint, insert 0), `link_claim_token`, `link_claimed_at` (DB clock),
`link_target` (frozen JSON of the claimed request), `link_retry_at` (DB clock);
kept: `adapter_device_id`, `adapter_source_epoch`, `source_epoch_aware`,
`source_rekey_pending`, `adapter_link_error`, `adapter_link_attempted_at`; deleted:
`adapter_link_attempt`, `adapter_link_outcome_attempt`. Sequence `nso_link_seq`. All
link fields join `_STALE_SAVE_PROTECTED_FIELDS` and the mirror-only set.

**Owed and eligible.** Owed: `onboard_status == ""` and `link_served <
link_requested`. Eligible: owed, no live lease, `link_retry_at` null or past (Retry
ignores backoff). UI: "Adapter link pending" when owed and no error; the banner when
`adapter_link_error` is set.

**Demand writers.** (1) `BEFORE UPDATE` trigger on the management row: a change of any
column in `LINK_INPUT_FIELDS` (`device_id`, `nso_instance_id`, `nso_device_name`,
`manage_description`, `manage_enabled`, `auto_apply`, `sync_before_apply`,
`onboard_status`) sets `link_requested = OLD.link_requested + 1`. (2) Trigger on
`NSOInstance`: a change of `adapter_instance_id` bumps every child and sets its
`source_rekey_pending` (the instance save already holds every L5 row,
`intent_state.py:1705-1713`). (3) `dcim.Device` save receiver: a change of
`primary_ip4`, `primary_ip6` or `oob_ip` calls `request_link`. (4) `request_link(pk)`:
Retry, the periodic divergence detector, the control audit compare, page renders, and
read-gate incarnation adoption.

**Module `link_runner.py`** (the only caller of `adapter_client.link_device` and
`unlink_device`, the only writer of link outcome fields):
`request_link(pk) -> int`, `run_link(pk, *, deadline) -> LinkRun`,
`drain_link_requests(rows, snapshot, *, deadline, rotation)`, `link_state(mgmt)`.

**One attempt.**

1. *Claim* (one `mirror_transaction` over the control footprint, L2 L4 L5 L6; no
   adapter call): refuse `NOT_CLAIMABLE` (gone, provisioning, not owed), `BUSY` (live
   lease), `PAUSED` (deployment quiesced). Address coverage mismatch: recompute the
   footprint, up to 3 times, then `RETRY` (owed). If `source_rekey_pending`:
   `_invalidate_source_admissions`. Take `seq = nextval('nso_link_seq')`. Freeze
   `link_target = {request: link_requested, seq, N, nso_instance, nso_device_name,
   expected_device_id, attributes, auto_apply, sync_before_apply, primary_ip, oob_ip}`.
   Write the token and `link_claimed_at = now()` (DB clock). Cutoff = min(deadline, now
   + `LINK_ATTEMPT_BUDGET`); `LINK_LEASE` > budget + margin.
2. *Send* (no locks): `PUT /api/v1/netbox-devices/{N}/link`, header `X-Link-Seq`,
   under `delivery._under_deadline` (abortable, late results discarded).
3. *Record* (L4 then L5): row gone `GONE`; token differs `DISCARDED` (nothing written).
   - 200: write `adapter_device_id`, `adapter_source_epoch`, `source_epoch_aware`. If
     `created`, `rebound` or `identity_changed`: `invalidate_delivery_baselines`,
     `_invalidate_source_admissions`, the dead-rekey reset marker (H3, round-6
     non-blocking). Clear `source_rekey_pending` only when the row's current source
     equals the target identity. `link_served = max(link_served, target.request)`,
     error "", clear claim and `link_retry_at`. On commit: kick the outbox fast path for
     the device. `LINKED`.
   - 409 `identity_claimed`, `identity_leftover`, 422: error message, `link_retry_at =
     now + LINK_REFUSAL_RETRY` (30 min), clear claim, served unchanged. `REFUSED`.
   - 409 `link_stale`: error "the adapter holds newer link state", clear claim,
     `link_retry_at` short. `STALE`.
   - Transport, 5xx, deadline, invalid response: error, backoff, clear claim. `FAILED`.
   - Record write fails: nothing written, the lease expires, the row stays owed.
     `NOT_RECORDED`.

**Adapter endpoint `core/link.py` `bind_netbox_device`** (router `api/netbox_links.py`).
One transaction: validate (422 before locks); `netbox_link[N]` insert-or-lock FOR
UPDATE; refuse `X-Link-Seq <= netbox_link.link_seq` (409 `link_stale`, detail
`admitted_link_seq`); set it; resolve `by_owner(N)` and `by_identity(T)`; take the
all-family fences, then the device rows FOR UPDATE ascending; re-resolve (3 passes, then
409 `conflict` reason `retry`, transient); apply the case; replace `ManagedScope`,
`DeviceSettings` and failover IPs (no inner commit, failover safety kept: a refused OOB
replacement returns 409 `active_oob_conflict`); admit the sync through
`admit_coalescible_job` in the same transaction (no admission: success with
`sync_job_id = null`); commit. A server `lock_timeout` below the plugin request timeout.

| Case | owner N | identity T | Action |
|---|---|---|---|
| i | none | none | create `(N, T)`, epoch 1 |
| ii | none | null owner | adopt |
| iii | none | owner M != N | 409 `identity_claimed` |
| iv | D | D | control only |
| v | D | none | rekey D to T (epoch + 1, mirrors and scope cleared) |
| vi | D | L, null owner | 409 `identity_leftover` |
| vii | D | X, owner M != N | 409 `identity_claimed` |

Response: `device_id`, `source_epoch`, `link_seq`, `created`, `rebound` (`device_id !=
expected_device_id`), `identity_changed`, `sync_job_id`. Writes only devices owned by N
or by nobody. `DELETE /api/v1/netbox-devices/{N}/link` (same fence, same lock order)
offboards only the device owned by N; the management-row delete calls it through
`link_runner`. Trigger: `netbox_link.link_seq` only increases.

**Deleted, adapter:** the plugin onboard path of `POST /api/v1/devices` (the provision
path keeps the core function), `PATCH /api/v1/devices/{id}`, `PUT
/api/v1/devices/{id}/scope` (GET stays), `POST .../sync-notify`, the bare-id plugin
delete, and the scope and IP write of `_scheduled_scope_reconcile` (its offboard of absent
devices stays).

**Deleted, plugin:** `_sync_source_change`, `_onboard_into_adapter`,
`sync_scope_to_adapter`, `_queue_scope_sync`, `LINK_NOT_RECORDED`, `_start_link_attempt`,
`_record_link_error`, `_current_link_row`, `_stored_link_row`, `_link_mapping`,
`_locked_link_attempt`, `_sync_committed_scope_to_adapter`, `_link_to_adapter`,
`_notify_adapter`, `_record_link_outcome`, `push_management_control`, the send in
`_update_management_control`, `_classify`, `_broken_links`, `_flag_link_error`,
`reconcile_device_links`, the attempt fields, the client's `onboard_device`,
`patch_device`, `set_scope`/`set_control_state`, `sync_notify` and bare-id delete.

**Recovery and repair: one decision table** (the adapter's). The plugin classifies a row
as current iff `by_owner(N)` exists, its id equals `adapter_device_id`, its identity
equals the row's current source and its epoch equals `adapter_source_epoch`; otherwise
`request_link`. Nothing in the plugin chooses a device. Page renders and the mirror pass
write no warning.

**Callers.** Fast path: `on_commit` runs `run_link` once in process (twice if still
owed); in a system job only when more than `LINK_FAST_PATH_MIN` remains before the
request limit; never raises into the saver. Retry: `request_link` then `run_link`
synchronously; the message follows `LinkRun`. Periodic pass 2: detect divergence on the
snapshot, re-request refused rows past `link_retry_at`, then run eligible rows least
recently attempted first, capped per run, under the pass deadline. Provision completion:
an ordinary row save (trigger plus fast path).

**Drain gate (H2).** `drain._claim_locked` locks the management row with
`adapter_device_id__isnull=False` (`drain.py:490-505`); add `link_served ==
link_requested` and `source_rekey_pending = False`. Otherwise keep the work and return
`None`. This covers claim formation and takeover.

**Restore.** `nso_intent_restore`: (a) stop old web, RQ and audit senders before the
database is replaced; (b) bring the restored database up with the deployment gate
exclusive; (c) restart the adapter; (d) read the maximum `netbox_link.link_seq` (new
read endpoint); (e) advance `nso_link_seq` above it; (f) for every mapped row: clear the
claim, set `link_requested = link_served + 1`, `source_rekey_pending = True`, invalidate
admissions (G3); (g) open the gate. Adapter rebuild or restore: the fence is empty or
older, so plugin sequences stay higher; read-gate incarnation adoption requests a link
for every row, and `created`/`rebound` answers invalidate baselines.

**Guards.** Triggers: demand (W5), monotone counters (`link_requested` and `link_served`
never decrease, served never above requested, served changes only while the old row has
a claim token), the instance trigger, the adapter fence. Type constraint: `_record`
takes a `ClaimedLink` that only `_claim` builds. OpenGrep (local pre-commit only):
`link_device`/`unlink_device` only in `link_runner.py`; link outcome fields written only
in `link_runner.py` and the restore command; adapter `set_scope`, `upsert_failover_ips`,
`rekey_device` only in `core/link.py` and their definitions.

**Scenarios.** As design F section 10 (`adapter-link-job/v2-design-f.md`), with W7 (refusals stay owed: scenarios 18, 22),
W8 (offboard by owner) and W9 (restore: scenario 21) applied.

**Unresolved going into v2 round 1.**

- U1. Must the link endpoint take the device execution claim (a running sync during a
  rekey), or are the family fences and the epoch-conditional publication enough (W11)?
- U2. Is the device receiver plus the audit compare enough for address inputs (W6)?
- U3. Intent producers return early while `adapter_device_id` is null
  (`signals.py:1255-1263`), so an Accept during onboarding is dropped. Fold into this
  design, or a separate card?
- U4. Provision cleanup deletes by bare id (`provision_lifecycle.py:357-379`). Move it to
  the owner-keyed delete here, or a separate card?

### v2 round 1 (gpt-6.3-astra, effort high, on v2 r1): NOT-RATIFY

Kept by the reviewer: the single adapter transaction (W1), owner-based resolution,
durable demand, refusal kept owed (W7). Closed: family F, scenarios 1-3, 5, 7, 8, 10, 11,
13, 14, 18-20, 24, 25. Rejected: W2, W8, W9, W10, W11, W12. New blockers J1-J11.
Verified in session: J4 (`NSOInstance.save` builds `MutationFootprint.for_keys(())`, so it
holds no child L5 row, `models.py:376-383`), J5 (`_drain_once` branches to
`_deliver_direct` before `_claim_or_compact`, `drain.py:1637-1638`; the adapter reads
current control when an intent request arrives), J6 (the importer commits a changed
`ned_id` mid-sync, `core/importer.py:759-764`). J1, J2, J3, J7-J11 follow from the r1
text and were accepted.

### 7.5 Merged design v2 r2

Changes from v2 r1 (verbatim list):

1. **Two ordering keys (J1, E1, general rule of R:623-626).** Every link request carries
   `management_key` (the management row pk) and N. The adapter keeps `LinkHead[M]` and
   `NetboxLink[N]`, locks both in that order, refuses a sequence at or below either, and
   advances both. A delayed request of a moved row meets `LinkHead[M]`; a delayed request
   of another row for the same N meets `NetboxLink[N]`.
2. **Durable retirement (J1, J2, W8).** A change of `device_id` or a delete of the
   management row writes `NSOLinkRetirement(management_key, netbox_device_id)` in the same
   transaction (trigger-backed). The runner for M sends the retirement before any bind for
   the new N; a deleted row's retirement runs by itself. `DELETE
   /api/v1/netbox-devices/{N}/link` carries M and a sequence, passes both fences, and
   offboards the device owned by N only when `NetboxLink[N].management_key == M`; when
   another row has bound N since, it answers 200 `superseded` and deletes nothing. The
   bind sets `NetboxLink[N].management_key`. The heads persist after the device is gone,
   so a create that never arrived is refused later.
3. **No snapshot-authorized offboard (J2).** The adapter scheduler's offboard of devices
   absent from the plugin list is deleted together with its scope and IP write. The
   retirement protocol is the only plugin-driven offboard.
4. **Settlement checks binding inputs (J3, B3, C5).** Record compares the target's N,
   instance and source with the locked row. When they differ: write nothing (no mapping,
   no banner, no backoff), release the claim, return `SUPERSEDED`; the row stays owed. When
   only control inputs differ, the mapping write is valid and `link_served =
   target.request` (the row stays owed for the newer request).
5. **Source fence at the database (J3).** The demand trigger also sets
   `source_rekey_pending = True` and clears `link_retry_at` when `device_id`,
   `nso_instance_id` or `nso_device_name` change, so a raw update cannot skip the fence. Any
   input change clears `link_retry_at`.
6. **Instance correction refused while referenced (J4; W12 reverts to v1 r3 change 3).**
   `NSOInstance.adapter_instance_id` cannot change while any management row references the
   instance: model validation plus a `BEFORE UPDATE` trigger. A correction moves the rows
   to a corrected instance, which is an ordinary source change of each row. This needs no
   instance membership lock and leaves provision tombstones untouched.
7. **One delivery readiness predicate (J5, J9).** `link_ready(mgmt)`: mapped, `link_served
   == link_requested`, `source_rekey_pending` false, `onboard_status == ""`. Used by
   `_claim_locked` (claim and takeover), `_deliver_direct`, and switching preparation.
   Intent producers no longer return early when `adapter_device_id` is null
   (`signals.py:1255-1263`): the contribution is persisted and parks until ready (U3).
8. **Adapter-side control check for intent (J5, W10 rejected).** The link endpoint stores
   `Device.control_link_seq` (the sequence of the link that set the current control). The
   plugin records it at settlement (`link_control_seq`) and every intent request carries
   it. Intent admission compares it under the device document lock; a mismatch answers 409
   `link_not_ready`, a proven no-effect refusal that the drain parks and never dissolves.
9. **Device execution claim (J6, U1).** The link endpoint and the retirement endpoint
   acquire the existing device execution claim for every existing device they touch:
   discover candidates, take the claims in ascending device id with a bounded wait (409
   `device_busy`, transient), then the effect transaction: `LinkHead[M]`, `NetboxLink[N]`,
   family fences, device rows; re-resolve, and restart when the candidate set changed. A
   fresh insert creates the device and its claim in the same transaction (the provision
   pattern, `core/onboarding.py:479-537`).
10. **Transition evidence from local state (J7).** Settlement derives invalidation by
    comparing the confirmed `(device_id, source_epoch)` and the adapter incarnation with
    the row's last accepted values, not from the response flags. Any difference:
    `invalidate_delivery_baselines`, `_invalidate_source_admissions`, and the reset marker
    retargeted to the confirmed epoch.
11. **Restore arithmetic and adapter restore (J8).** Plugin restore step (f):
    `link_requested = link_requested + 1`, clear claims and `link_retry_at`, fence every
    mapped row. Adapter restore is an explicit procedure: restore the database, rotate the
    store incarnation before the adapter admits writes. The plugin's adoption of a new
    incarnation requests a link for every row and invalidates delivery baselines and
    receipts evidence for that adapter.
12. **No nested execution in budgeted jobs (J10).** Inside a budgeted system job the save
    hook does nothing; the job's own link pass runs the work. The fast path and its
    follow-on outbox kick run only in web requests.
13. **Retry reports two facts (J11).** `LinkRun` carries the adapter outcome (linked,
    refused, failed, uncertain, superseded) and whether it was recorded; Retry messages
    cover each combination.
14. **Provision cleanup (U4).** The bare-id `DELETE /api/v1/devices/{id}` stays for
    provision cleanup only (an OpenGrep rule limits its caller to `provision_lifecycle`).
    Its reused-id risk exists on develop today and is not widened; it goes to a new card.
15. **Address inputs (U2).** Settlement compares the locked effective addresses with the
    target; a difference keeps demand (bump). After a served link, an in-place IP edit
    converges through the control audit: the contract states eventual address convergence
    for that one path.
16. **Non-blocking.** N1: an existing queued winner is a successful admission; exhausted
    admission returns 503 and the link stays owed. N2: `active_oob_conflict` and
    `conflict/retry` are transient with backoff; `identity_claimed` and
    `identity_leftover` are operator refusals. N3: the migration makes every existing row
    owed once; DB guards cover counter monotonicity; token and target invariants are
    tested through the settlement API. N4: candidates are re-queried after inventory,
    with the rotation kept.

**Out of this design, new cards:** the adapter's `_scheduled_intent_reconcile` full
replace of interface intent (an intent-ordering defect on develop, not part of the link);
provision cleanup by bare id (change 14).

**Claim for round 2 (not yet REFUTED, the reviewer decides).** J3's strict AC6 part: an
old request that the adapter executes after a source edit commits, but before the new
request, leaves the adapter bound to the old source until the new request runs. Every
consumer is gated during that interval: the source fence blocks reads, `link_ready`
blocks delivery, and change 8 blocks intent admission. The design accepts the transient
state instead of S's control-resolution interlock, which blocks operator edits during an
adapter outage. Reopen if a consumer that does not check these gates is found.

### v2 round 2 (gpt-6.3-astra stopped by its content filter; opus reviewer, read-only): NOT-RATIFY

The astra run ended on OpenAI's cybersecurity content filter after reading code and
returned no review; per the launch reference the round went to an opus reviewer with the
same prompt and the round-1 review. Closed: J1-J4, J6-J11, N1-N4, U1-U4, scenarios 4, 6,
9, 12, 15, 16, 17, 21, 22, 23 (models: S15 0/176, E1 0/176, S16 0/5, identity swap
0/247). Not closed: J5. New blockers: K1 (change 3 deletes the only collector of orphan
adapter devices: plugin restore, adapter restore and cutover each leave a device owned by
N with no row and no retirement), K2 (the retained provision mapping writes N-owned
devices without touching either fence; model 21/66 bad, 0/165 with the fix), K3 (the
drain's takeover replays the same sequence and body, `drain.py:507-560`, and
`mapping_epoch` does not cover control, `drain.py:402-417`, so a parked claim either
stalls or replays under new control). Verified in session: K3's drain facts. The
round-2 claim is REFUTED as worded: the adapter's sync write-back, plugin operator
actions gated only on `adapter_device_id` (`views.py:3664-3677`, `3828-3836`,
`3863-3867`) and queued deployment generations act on the adapter's current binding in
every rebind window, on develop and under any design. Non-blocking NB1-NB14.

### 7.6 Merged design v2 r3

Changes from v2 r2 (verbatim list):

1. **Retirement is compare-and-set (K1).** A retirement carries `expected_key`. After both
   fences, the adapter offboards the device owned by N only when `NetboxLink[N].key ==
   expected_key` (a missing row reads as null); otherwise it answers 200 `superseded`.
   A retirement of row M sends `expected_key = M`.
2. **Orphan pass (K1).** The adapter inventory reports `NetboxLink[N].key` per device.
   The link pass, for each adapter owner N with no management row and no pending
   retirement, re-checks under N's device intent lock (L4, which management-row creation
   for N also takes) and writes a retirement with `expected_key` set to the reported key
   and no `management_key` (only `NetboxLink[N]` is consulted). A row created later for N
   binds with a higher sequence or changes the key, so the orphan retirement becomes stale
   or superseded. Devices created before v2 report a null key; the CAS on null is safe
   because a live row for N is excluded under L4 and its first bind sets the key.
3. **Provision mapping under both fences (K2).** A provision attempt allocates
   `nextval('nso_link_seq')` when it is created and stores it on the tombstone. The
   provision request carries M and that sequence. The adapter's provision mapping step
   (`_map_provisioned_device`) locks `LinkHead[M]` and `NetboxLink[N]` in the same order,
   refuses at or below either, advances both and sets `key = M`.
4. **Intent control check survives takeover (K3).** The drain freezes `link_control_seq`
   in the claim and replays it unchanged. The adapter runs replay detection before the
   control compare, so a committed push always replays. `link_not_ready` is a proven
   non-admission: the drain abandons the claim (`_abandon_locked`) and re-forms from
   current state through the existing `_ABANDONED_SEND` loop (`drain.py:1643-1650`). The
   contribution is kept.
5. **Control sequence moves only on a control change (NB1).** `Device.control_link_seq`
   advances only when the replaced control content differs from the stored content, so
   no-op links do not refuse in-flight intent.
6. **Operator actions gated (NB11, part of the refuted claim).** The plugin actions that
   today check only `adapter_device_id` (sync, refresh, detect drift, connect, force
   removal, generation retry and abandon) require `link_ready`. The adapter-side consumers
   that act on the current binding (sync write-back into NetBox, queued generations) are a
   cross-cutting gap on develop that this design does not widen; new card.
7. **Narrowed statement (replaces the round-2 claim).** Plugin consumers that derive
   authority from the link are gated by the source fence, `link_ready` and the intent
   control check. Adapter consumers that act on the adapter's current binding are exposed
   in every rebind window, independent of this design.
8. **Fence and key rules (NB2).** A refused bind advances both fences and leaves the key.
   A `superseded` retirement advances `LinkHead[M]` only, not `NetboxLink[N]`.
9. **Retirement rows (NB3, NB4).** `NSOLinkRetirement` has its own lease and backoff
   fields; restore clears them. Retirement failures are transient; M's next bind waits
   for M's retirement and shows "Adapter link pending: retiring the previous device". A
   pending (M, N) retirement is dropped at claim time when M's `device_id` is N again.
10. **Instance trigger concurrency (NB5).** The `NSOInstance` trigger locks the instance
    row `FOR UPDATE`, then counts references. The claim reads `adapter_instance_id` under
    `FOR SHARE`; settlement compares the instance string, not only the FK.
11. **Edits during provisioning refused (NB6).** Source and device edits are refused while
    `onboard_status` is set or an open provision tombstone references the row.
12. **Adapter transaction rules (NB7, NB8, NB9, first-increment notes).** Lock order:
    device claims, `LinkHead`, `NetboxLink`, family fences, device rows, scope, settings
    and IPs, then job admission last (its `SET LOCAL statement_timeout` must not shorten
    the rest). The claim is released inside the effect transaction. A restart after a
    changed candidate set releases every held claim first. `rekey_device`,
    `offboard_device` and `set_scope` lose their inner commits and `offboard_device` its
    own claim acquisition; they become transaction-local helpers.
13. **Lease clock (NB10).** `link_claimed_at = clock_timestamp()` after the locks are held.
14. **Freed identities re-request (NB12).** A settlement that frees an identity (rekey away
    or offboard) clears `link_retry_at` on rows refused with `identity_claimed` for that
    identity, so they retry on the next pass.
15. **"Not a web request" (NB13).** Change 12 of r2 applies to every context that is not a
    web request, including NetBox background jobs.
16. **Address contract (NB14).** Settlement compares addresses without L6 locks; address
    freshness is eventual by contract.

### v2 round 3 (opus reviewer, read-only, on v2 r3): NOT-RATIFY

Closed: K1, K2, K3, J5, NB1-NB14 (models: K2 0/159 damage, orphan pass 0 bad in six
cases). Change 2's null-key CAS is safe for integrity; a pending retirement can offboard a
leftover before a new row's first successful bind, which is non-blocking and shares L1's
fix. New blockers: L1 (a provision sequence fixed at attempt creation is refused on its
own replay, and the adapter re-queues an interrupted provision job,
`core/claim.py:224-231`; a retirement sent later with a send-time sequence starves the
attempt; next variant of E2), L2 (the link response does not return
`control_link_seq`, so after a no-op link the plugin and adapter values differ and
every intent is refused). Verified in session: the re-queue disposition. The reviewer
expects to ratify with L1 and L2 fixed.

### 7.7 Merged design v2 r4

Changes from v2 r3 (verbatim list):

1. **One rule for every fenced durable operation (L1, general fix).** An operation that
   has a durable plugin row (a retirement, a provision attempt) allocates its sequence
   when that row is written, under N's device intent lock (L4), stores it on the row, and
   resends the same sequence on every retry. The adapter stores the operation identity
   with the fence (`NetboxLink[N].last_op = (kind, operation id)`, and the same on
   `LinkHead[M]`) and accepts an equal sequence from the same operation identity as a
   replay that returns the stored result. A retirement that answers `link_stale` is
   complete. Binds keep claim-time sequences: a bind has no durable operation row, and a
   retried bind is a new claim with a new sequence that re-asserts the current desired
   state.
2. **No provision while a retirement for N is pending (L1).** Creating a provision attempt
   for N is refused while any retirement for N is pending, checked under L4 of N. With
   change 1 this makes the attempt's sequence higher than every retirement written for N.
3. **The response carries `control_link_seq` (L2).** The link response returns the
   device's `control_link_seq` after the transaction; settlement records that value as
   the row's `link_control_seq`.
4. **Freed identities include orphan retirements (round-3 NB12 note).** Change 14 of r3
   also fires when an orphan retirement offboards a device.
5. **Retirement claim wait (round-3 non-blocking).** Retirements use a short device-claim
   wait and rely on their backoff, so a long sync does not hold M's new bind for a whole
   job budget.
6. **UI text for a failed provision (round-3 NB6 note).** A `provision_failed` row cannot
   change its source; the banner says to delete and re-provision.

### v2 round 4 (opus reviewer, read-only, on v2 r4): NOT-RATIFY

Closed: L1, L2, the round-3 null-key note (models: fixed provision sequence 0 bad in four
variants; orphan against a later row 0/4 offboards after an admitted bind). Claim-time
sequences for binds do not reopen E2, J7 or K3. New blocker M1 (specification level): the
provision mapping is fenced and keyed on the management row M, but M is written only after
the adapter accepts the provision POST and is rolled back on a permission denial
(`onboarding.py:460-490`). Verified in session. Non-blocking: take L4(N) first in the
provision transaction; restore of an open tombstone can resubmit a stale sequence; an
orphan not yet retired can block a provision mapping (same as develop).

### 7.8 Merged design v2 r5

Changes from v2 r4 (verbatim list):

1. **Provision fenced on the attempt, not the row (M1).** The provision mapping consults
   `NetboxLink[N]` only, with operation identity `("provision", attempt id)`, and sets
   `NetboxLink[N].key = ("provision", attempt id)`. `LinkHead[M]` is not touched: the
   attempt's sequence exceeds every retirement written for N (r4 change 2), so a delayed
   bind of an earlier row is refused by that row's retirement or by `NetboxLink[N]`. The
   row's first bind after completion takes over the key (`key = M`).
2. **Retirement key while never bound (M1).** A row's retirement sends `expected_key =
   ("provision", attempt id)` while the row has not completed a bind, and `expected_key =
   M` afterwards.
3. **Orphan pass excludes open tombstones (M1).** The orphan pass skips N while an open
   provision tombstone references N; the tombstone sweep owns cleanup of a successful
   attempt without a row (`jobs.py:274-281`).
4. **Provision lock order (round-4 non-blocking).** The provision transaction takes L4(N)
   first, before the `NSOInstance` row, and allocates the attempt's sequence inside it.
5. **Restore note (round-4 non-blocking).** A restored open tombstone resubmits its stored
   sequence, which can be below fences advanced after the backup; the mapping is refused
   and the operator re-provisions under a new attempt. The restore notes say so.
6. **Out of scope, same as develop (round-4 non-blocking).** An orphan for N not yet
   retired makes a provision mapping answer "already onboarded"; letting the provision
   mapping use the bind's resolution cases is left to the provision card (#1937).

**First increment, acceptance conditions and regression interleavings:** as round-4
review section 5 (one cutover in both repositories; AC1-AC10 as restated plus the six
added conditions; regression interleavings 1-17), with M1 applied.


### v2 round 5 (opus reviewer, read-only, on v2 r5): RATIFY

Verdict: **RATIFY v2 r5**, plugin and adapter together, including the first increment
below. M1 closed (models: K2 plus orphan pass 0/56 damage; key handover after a
permission denial 0/60, normal 0/144, failed provision 0/112, delete before the first
bind 0/1132 bad, refused first bind 0/652). No new blocker. Invariant recorded from the
review: the sweep can mark a tombstone `terminal` only under the tombstone row lock, which
the submit transaction holds, so the orphan pass cannot act on N during the submit window.

### 7.9 Verdict and first increment

**Rules the increment must also apply (round-5 section 3):**

- A. **L4 first everywhere a tombstone is locked.** Provision attempt creation, provision
  submit and the tombstone sweep take L4(N) before any tombstone row (the sweep reads
  `netbox_device_id` without a lock, takes L4, then locks the tombstone and re-checks).
  Otherwise attempt creation and the sweep or submit form a deadlock cycle.
- B. **`expected_key` for a row without a provision attempt** (`manage_existing`) is M. A
  miss on a pre-v2 device (null key) falls through to the orphan pass.
- C. **Set-valued CAS.** `expected_key = {M}` plus `("provision", attempt id)` when the row
  has an attempt; the adapter offboards when the current key is in the set. The attempt id
  is stored on the row in the submit transaction.
- D. **"Open" is literal.** The orphan pass excludes N only while a tombstone is in state
  `open`, not "not closed", so a terminal tombstone stuck with `offboard_error` does not
  block collection.
- E. **New column for the link sequence.** The tombstone's existing `attempt_sequence` is
  a per-identity counter; the `nso_link_seq` value goes in a new column.

**Increment (one cutover, both repositories).**

Adapter:

- `LinkHead` and `NetboxLink` tables with `last_op` and key; the sequence trigger.
- `PUT /api/v1/netbox-devices/{N}/link` and the retirement endpoint under the r3 change-12
  transaction rules (device claims, `LinkHead`, `NetboxLink`, family fences, device rows,
  scope, settings and IPs, job admission last; the claim released in-transaction).
- `rekey_device`, `offboard_device` and `set_scope` as transaction-local helpers without
  inner commits; `offboard_device` without its own claim acquisition.
- The provision mapping fenced on `NetboxLink[N]` with the attempt key (r5 change 1).
- `Device.control_link_seq` (moves only on a control change) returned in the link
  response; the intent control check after replay detection in `begin_delivery`
  (`api/intent_push.py:140-157`), answering 409 `link_not_ready`.
- The inventory reports `NetboxLink[N].key` per device; a read endpoint for the maximum
  fence sequence (restore).
- Deletion of the scheduler's scope reconcile, its scope and IP writes and its offboard of
  absent devices; deletion of the plugin onboard path of `POST /api/v1/devices`, of
  `PATCH /api/v1/devices/{id}`, `PUT .../scope` and `POST .../sync-notify`. The bare-id
  `DELETE` stays for provision cleanup only (#1937).

Plugin:

- Counters, the demand and fence trigger, the monotone guard, the retirement trigger and
  `NSOLinkRetirement` with write-time sequences, leases and backoff.
- `link_runner`: claim (DB clock after locks), send under `delivery._under_deadline`,
  record with settlement on binding inputs, invalidation from local state, recording of
  `control_link_seq`; `LinkRun` reports the adapter outcome and the recording separately.
- `link_ready` on claim formation, takeover, direct delivery, switching preparation and
  the operator actions; intent producers persist contributions while unmapped; the drain
  freezes `link_control_seq` and re-forms on `link_not_ready`.
- The orphan pass and the provision preconditions (rules A-E).
- The instance trigger, restore steps, backoff rules, no nested execution outside web
  requests.
- Deletion of the old link path (section 7.4 list) and the attempt fields; the guards
  (triggers, the `ClaimedLink` type constraint, OpenGrep rules in local pre-commit only).

**Observable acceptance conditions.** AC1-AC10 as restated (section 3.4, AC1 restated),
plus:

1. After an edit, the row shows "Adapter link pending" until a link that started after
   the edit is recorded. A superseded result writes no banner and no mapping.
2. No adapter device whose owner has no row and no `open` tombstone survives two link
   passes.
3. A provision completes after an adapter re-queue, and is refused, with a message, while
   a retirement for N is pending.
4. After a no-op link, intent delivery is not refused. Intent formed before a control
   change is re-formed and never admitted under the new control.
5. Restore leaves every mapped row owed and fenced before the gate opens. An adapter
   restore rotates the incarnation and every row is re-linked.
6. Deleting a provisioned row before, during or after its first bind leaves no adapter
   device for N after two link passes. A refused first bind followed by a delete removes
   the provisioned device.
7. No transaction that locks a provision tombstone takes L4 after the tombstone; a runtime
   lock-order check covers it.

**Regression interleavings** (real PostgreSQL, existing integration infrastructure; each
red first against the current code where the behavior exists):

1. A delayed create across a row move, then reuse of the old N.
2. A delayed delete after the successor onboards; a retirement answering `superseded`.
3. A delayed bind of a deleted row across provisioning.
4. A provision re-queued after its mapping committed (replay).
5. A provision attempted while a retirement for N is busy.
6. Permission denial after the provision POST (no row, tombstone cleanup, orphan pass
   excluded while `open`).
7. An orphan retirement against a row created after it, with a refused and with a
   successful bind.
8. Plugin restore with rows created after the backup; adapter restore that resurrects a
   retired device.
9. A sync paused at the NED lookup while a rekey link waits for the claim; a failover tick
   racing a link.
10. A lost same-id rekey response with an existing reset marker.
11. Takeover after a control-only link; a committed replay with a frozen stale header; a
    no-op link followed by intent.
12. Direct switching delivery and operator actions while the row is owed.
13. Accept before the first mapping.
14. The instance-id trigger against a concurrent insert.
15. Restore with several outstanding revisions.
16. Provision completion at the job's work cutoff (no nested run).
17. Success and failure adapter outcomes, each followed by a failed record write.
18. A provisioned row deleted while its first bind is in flight.
19. A first bind refused (`identity_claimed`), then a delete.
20. A delete during provisioning, before and after the adapter mapping.
21. The orphan pass during the submit window (tombstone `open`, no row committed yet).
22. Attempt creation concurrent with the sweep completing an earlier attempt for N, and
    with a submit for N; no deadlock abort.
23. A terminal tombstone with `offboard_error` and no row: the orphan pass collects it and
    another row's `identity_claimed` clears.

**Delivery.** The adapter part lands first as a PR toward adapter develop; the plugin part
follows as a PR toward plugin develop and bumps the joined adapter pin. Both promote to
main together. Follow-up cards created after the increment lands: none beyond #1936,
#1937, #1938.

**Out of this design (cards):** #1936 (adapter `_scheduled_intent_reconcile`), #1937
(provision cleanup by bare id, provision resolution cases), #1938 (adapter consumers of
the current binding).

### 7.10 Adapter half as built (nso-adapter PR #171)

Code review: two rounds (opus reviewer; gpt-6.3-astra stopped by its content filter).
Round 1 found no invariant break; its findings (transient SQLSTATEs answered 500, the
verdict judged only after the claims, a vanished device read as busy, a provision replay
adopting an unlinked leftover, guard and doc gaps) are fixed with tests. Round 2 closed
them and found only minor test, doc and TRUNCATE-guard gaps.

Contract changes the plugin half builds against:

- Replay and stale requests answer at once, before any claim, and write nothing.
- `retry` also covers a deadlock, a statement timeout, a device deleted mid-request and the
  spent request budget. One request spends at most 20 s before its commit (from the replay
  read on). After the budget come the driver's close of a cancelled connection (2 s), the
  backend cancel call (4 s) and the claim release (6 s), so one request takes at most 32 s
  plus one commit (adapter `docs/api-contract.md`, Duration). The plugin client timeout for
  link and retirement requests is 40 s.
- A claim attempt is never cancelled: it can outlive a request that answered `retry`, so a
  quick retry can see `device_busy` for a short time.
- `control_link_seq` also moves on create, adopt and rekey.
- Every intent PUT sends `X-Link-Control-Seq`; a missing header is 422.

Protections the plugin half must own, because the adapter scope reconcile that held them
is deleted:

- **Mass-offboard valve.** The old reconcile did not offboard when the plugin list was
  empty, and offboarded at most half the fleet per tick. The adapter accepts any number of
  orphan retirements, so the orphan pass needs its own bound (for example: skip the pass
  when the plugin has no management rows for an instance that the adapter inventory
  shows as populated, and cap retirements per run).
- **Audit trail.** The old reconcile wrote a NetBox journal entry for each offboard. The
  orphan pass and the retirement path write it now, in NetBox, next to the decision.

Accepted consequence (r1 N2): while a device runs on its OOB address and NetBox holds a
different OOB address, every bind answers `active_oob_conflict`, the row stays owed, and
intent to that device waits until failback.
