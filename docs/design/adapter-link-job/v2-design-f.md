# Design: the adapter link for one `NSODeviceManagement` row (#1930)

## 0. Summary

One durable link request per management row, one runner per row at a time, one adapter request per attempt, one adapter decision table.

- Plugin: two monotone counters on the row (`link_requested`, `link_served`), a leased claim (`link_claim_token`, `link_claimed_at`), a frozen target (`link_target`), and a global `link_seq` sequence. A row has pending link work iff `link_served < link_requested`. Only the claim holder records.
- Adapter: one idempotent endpoint, `PUT /api/v1/netbox-devices/{netbox_device_id}/link`, that binds the NetBox device to exactly one adapter device (create, adopt, or rekey), replaces its control state, enqueues a sync, and refuses requests whose `X-Link-Seq` is not newer than the last admitted one for that NetBox device. It resolves the target by NetBox owner and NSO identity, never by the plugin's stored id.
- The four-call sequence (onboard, rekey, scope PUT, sync-notify), the attempt-number fence, the on-commit callback, the repair's own remap/rekey/drop decisions, the sweep's link warnings, and the adapter's scheduler scope write are deleted.

Every claim about current code cites `file:line` under `plugin:netbox_nso_plugin/` (plugin) or `adapter:nso_adapter/` (adapter).

---

## 1. Shape and why

### 1.1 Chosen shape

S1, extended: the durable request lives on the management row, the attempt is one adapter request, and the adapter carries a per-NetBox-device sequence fence. Reasons:

1. The work unit is already the row. Every trigger today ends in a row save or a row read (`signals.py:901-914`, `sync_cache.py:255-265`, `views.py:3776-3801`). A second table (S2) adds a join and a second lock point for nothing: the outbox needs a separate table because many contributions fold into one send (`models.py:3324-3367`), whereas a link request has exactly one desired state, the row itself.
2. Holding the row lock across the round trip (S3) is what today's onboard does (`signals.py:864-884`: `client.onboard_device` runs inside `mirror_transaction`) and what the control push does (`management_lifecycle.py:155-202`). It blocks every operator save of that device for up to the adapter timeout (30 s default, `adapter_client.py:555-560`) and makes system-job lock waits (`jobs.py:38`, 30 s) race adapter timeouts. The new path makes no adapter call under L2-L8.
3. The settled fact (a late request can still apply) cannot be closed on the plugin side alone. Only the adapter can refuse an old request after a newer one. So the adapter needs a fence keyed by the plugin's request order, like `X-Push-Seq` for intent (`api/intent_push.py:41-50`, `core/receipt.py:318-371`).
4. Four calls create three windows (D5, D6, A19, scenario 3, 20). One call creates none.

### 1.2 Modules, interfaces, seams, depth

Plugin, new module `link_runner.py` (deep; narrow interface):

| Function | Role |
|---|---|
| `request_link(management_pk, *, reason) -> int` | Bumps `link_requested` under the row lock. The only way to ask for link work. Returns the new request number. |
| `run_link(management_pk, *, deadline=None) -> LinkRun` | One attempt: claim, send, record. Returns a `LinkRun` enum result plus message. The only caller of `adapter_client.link_device`. |
| `link_state(mgmt) -> LinkState` | Pure projection for templates/tables: `pending`, `failed(message)`, `linked`. |
| `drain_link_requests(rows, snapshot, *, deadline, rotation) -> (requested, run)` | The periodic pass. Detects divergence, re-requests, runs pending rows under the budget. |

Private, inside `link_runner.py`: `_claim(pk) -> ClaimedLink | Busy | NotClaimable`, `_send(ClaimedLink) -> Answer`, `_record(ClaimedLink, Answer) -> LinkRun`, `_link_inputs_changed(instance, update_fields, stored) -> bool`.

`ClaimedLink` is a frozen dataclass returned only by `_claim`. `_record` takes a `ClaimedLink`. There is no other code path to an outcome write. That is the type constraint of section 9.

Seams:
- HTTP boundary: `adapter_client.link_device(netbox_device_id, target, *, link_seq)`. Tests mock here only (`tests/_adapter_http.py:1-60` pattern, `make_session`).
- Save seam: `management_lifecycle.save_management` (`management_lifecycle.py:21-40`) computes the request bump inside the saving transaction, exactly where `_prepare_source_fence` already compares against the stored row (`management_lifecycle.py:55-79`).
- Job seam: `RefreshDeviceSyncCacheJob._run` pass 2 (`jobs.py:383-386`) calls `drain_link_requests` instead of `reconcile_device_links`.
- Audit seam: `renderer_audit.py:389-392` calls `reconcile_management_control`, which becomes compare-then-`request_link`; it no longer sends.

Adapter, new module `core/link.py` (deep): `bind_netbox_device(db, netbox_device_id, body, link_seq) -> LinkResult`. It owns the whole decision table (section 4). `api/netbox_links.py` is a thin router.

Where decisions live:
- "Which adapter device is this NetBox device's device" and "may this request apply": adapter, `core/link.py`, under the fence row lock.
- "Is link work pending" and "what is the recorded outcome": plugin, `link_runner._record`, under the row lock with the claim token.
- "Should a change request link work": plugin, `save_management` (row saves), NSOInstance receiver, Device address receiver, audit compare, periodic detector, read-gate incarnation adoption, Retry. All call `request_link`.

---

## 2. Data on both sides

### 2.1 Plugin, `NSODeviceManagement` (`models.py:437`)

| Field | Type | Meaning | Writer |
|---|---|---|---|
| `link_requested` | BigInteger, default 1 | Request number of the latest change that needs link work. | `request_link` and `save_management` (same transaction as the change). Monotone. |
| `link_served` | BigInteger, default 0 | Request number whose outcome is recorded. `served < requested` means pending. | `_record` only, under the claim token. Monotone. |
| `link_claim_token` | Char(32), default "" | Lease token of the running attempt; "" when none. | `_claim` sets, `_record` clears, lease expiry lets a new `_claim` replace. |
| `link_claimed_at` | DateTime null | Lease start. Lease length `LINK_LEASE = max(300 s, 4 x adapter timeout)`. | `_claim`. |
| `link_target` | JSON null | The frozen desired state the running attempt sent: `{request, link_seq, netbox_device_id, nso_instance, nso_device_name, expected_device_id, attributes, auto_apply, sync_before_apply, primary_ip, oob_ip}`. | `_claim`. |
| `link_bound` | JSON null | What the adapter last confirmed: `{device_id, nso_instance, nso_device_name, source_epoch, link_seq}`. | `_record` on success. |
| `adapter_device_id` | kept (`models.py:535`) | The bound adapter device. | `_record` on success (from the response). |
| `adapter_source_epoch`, `source_epoch_aware` | kept (`models.py:568-569`) | As today. | `_record` on success; read gate as today (`read_gate.py:703-732`). |
| `source_rekey_pending` | kept (`models.py:570`) | The source tuple on the row is not yet the one the adapter serves. | Set by `_prepare_source_fence` (`management_lifecycle.py:71-79`) and by the NSOInstance receiver; cleared only by `_record` when the confirmed identity equals the row's current source tuple. |
| `adapter_link_error` | kept (`models.py:540`) | Banner text. "" on recorded success. | `_record` only. |
| `adapter_link_attempted_at` | kept (`models.py:553`) | Rotation clock for the periodic pass. | `_claim`. |
| deleted | `adapter_link_attempt`, `adapter_link_outcome_attempt` (`models.py:556-557`, migration `0049`) | | |

Sequence `netbox_nso_plugin_link_seq` (Postgres sequence, created in the migration). `_claim` allocates `nextval` under the row lock, so sequence numbers per row are strictly increasing in claim order and globally unique. One global sequence, not a per-row counter, so a restore needs one watermark (same as `push_seq`, `outbox.py:41-65`, `management/commands/nso_intent_restore.py:49-62`).

`_PUSH_RECORD_FIELDS` (`models.py:677-684`) gains `link_requested`, `link_served`, `link_claim_token`, `link_claimed_at`, `link_target`, `link_bound` and loses the two deleted fields, so a full save cannot rewind them (`models.py:746-752`). `_MANAGEMENT_MIRROR_FIELDS` (`signals.py:666-702`) gains the new fields and loses the two deleted ones.

### 2.2 Adapter store

New table `netbox_link`:

| Column | Type | Meaning | Writer |
|---|---|---|---|
| `netbox_device_id` | Integer PK | The NetBox device. | link endpoint |
| `link_seq` | BigInteger not null | Highest admitted `X-Link-Seq` for this NetBox device. | link endpoint, under this row's FOR UPDATE |
| `device_id` | Integer null, no FK | The adapter device bound at the last admitted request. Informational (restore document). | link endpoint |
| `updated_at` | timestamptz | | link endpoint |

No FK on `device_id`, so teardown (`core/onboarding.py:1016-1109`) never touches this table and the lock order stays one-directional (section 3.4). A BEFORE UPDATE trigger refuses `NEW.link_seq <= OLD.link_seq` (DDL attached in alembic as the immutability DDL in `store/ddl.py:48-300` is).

`Device` (`store/models.py:124-158`) is unchanged: `netbox_device_id` with the partial unique index `uq_device_netbox_device_id` and `uq_device_nso_identity` are the two identities the resolver uses; `source_epoch` keeps its meaning.

The intent-receipts restore document (`nso_intent_restore.py:30-33` requires `receipts`, `global_max_push_seq`, `global_max_route_id`) gains `global_max_link_seq` and `netbox_links: [{netbox_device_id, device_id, link_seq}]`.

### 2.3 Request and response

`PUT /api/v1/netbox-devices/{netbox_device_id}/link`, header `X-Link-Seq: <int, 1..2^63-1>` (declared and required, same style as `api/intent_push.py:41-50`), body:

```
{ "nso_instance": str, "nso_device_name": str,
  "expected_device_id": int|null,
  "attributes": [str], "auto_apply": bool, "sync_before_apply": bool,
  "primary_ip": ip|null, "oob_ip": ip|null }
```

200 response: `{ "device_id": int, "source_epoch": int, "link_seq": int, "created": bool, "rebound": bool, "identity_changed": bool, "sync_job_id": int|null }`.

Errors, in refusal order (section 4): 422 `validation_error` (unknown instance, as `api/devices.py:629-631`; bad IPs); 409 `link_stale` `{admitted_link_seq}`; 409 `conflict` `{reason: "identity_claimed"}`; 409 `conflict` `{reason: "identity_leftover"}`. No 404: the resource is the NetBox device, which always exists from the adapter's point of view.

---

## 3. The link attempt, step by step

### 3.1 Phase 1: claim (one transaction, locks L2, L4, L5, L6)

Footprint: `_control_footprint(device_id)` (`management_lifecycle.py:118-142`), that is the device row and its current primary/OOB address rows. Open `mirror_transaction(footprint)` (`intent_state.py:2408-2447`), which takes the deployment gate (`lock_mutation`, `deployment.py:77-95`, via `_acquire` `intent_state.py:2268-2270`), L4 device intent lock, L5 management row(s) of the device, L6 source rows (`intent_state.py:2271-2283`, ranks `intent_state.py:26-40`). While quiesced this raises `DeploymentQuiesced`; the attempt returns `PAUSED` (pending stays).

Inside the transaction:
1. Read the row with `select_related("nso_instance")`. The NSOInstance row cannot change under us: an NSOInstance save resolves to every management device's keys (`intent_state.py:1705-1713`) and so takes every L5 row lock (`intent_state.py:2272-2282`). This closes #1929's unlocked `adapter_instance_id` read.
2. Not claimable, return `NOT_CLAIMABLE`: row gone; `onboard_status != ""`; `link_served == link_requested` (nothing pending).
3. Busy, return `BUSY`: `link_claim_token != ""` and `link_claimed_at > now - LINK_LEASE`.
4. Address coverage: the locked address ids must cover the device's current `primary_ip4_id`, `primary_ip6_id`, `oob_ip_id` (the check at `management_lifecycle.py:167-178`). On a mismatch roll back, recompute the footprint, retry up to 3 times, then return `RETRY` (pending stays). This is D2: a mismatch never ends an attempt without work.
5. If `source_rekey_pending`: `_invalidate_source_admissions(row)` (`signals.py:748-759`). Idempotent. The read gate already refuses admissions while the fence is set (`read_gate.py:762-765`).
6. Allocate `link_seq = nextval('netbox_nso_plugin_link_seq')`.
7. Build `link_target` from the locked rows: `request = link_requested`, identity `(nso_instance.adapter_instance_id, nso_device_name)`, `expected_device_id = adapter_device_id`, control from `managed_attributes` (`models.py:770-777`), `auto_apply`, `sync_before_apply`, `device_mgmt_addresses(device)` (`onboarding.py:49-61`).
8. Write under the held lock through `update_mirror_fields` (`intent_state.py:2566-2585`): `link_claim_token = uuid4().hex`, `link_claimed_at = now`, `link_target`, `adapter_link_attempted_at = now`.
9. Commit. No adapter call so far.

### 3.2 Phase 2: send (no locks)

`adapter_client.link_device(target.netbox_device_id, target, link_seq=target.link_seq)`. It is a write, so `requests_until` lets it run to its own timeouts once started and refuses to start it after the limit (`adapter_client.py:168-177`, `659-660`). `refuse_adapter_call_in_mutation_phase` (`native_authorization.py:702-711`) does not fire: the runner is never inside an operator native-mutation scope.

### 3.3 Phase 3: record (one transaction, L4 then L5)

`transaction.atomic()`, `lock_device_intent_transaction(device_id)` then `select_for_update(of=("self",))` on the row (`apply_state.py:64-86` order).

1. Row gone: return `GONE`. Nothing written.
2. `link_claim_token != ours`: another runner took over after lease expiry. Discard, return `DISCARDED`. Nothing written. This is the fence that replaces the attempt number: an outcome is written only by the holder of the claim it belongs to.
3. Decide by answer:

| Answer | Write | Result |
|---|---|---|
| 200 | `adapter_device_id`, `adapter_source_epoch`, `source_epoch_aware=True`, `link_bound`. If `rebound` or `identity_changed` or `created`: `invalidate_delivery_baselines(device_id)` (`sync_cache.py:306-329`), `_invalidate_source_admissions`, `reset_pending_source_epoch = source_epoch` as `signals.py:819` does. `source_rekey_pending = False` iff the row's current `(nso_instance.adapter_instance_id, nso_device_name)` equals the target identity (a newer source change keeps the fence; `link_requested` is already above `request` so the work stays pending). `link_served = max(link_served, request)`, `adapter_link_error = ""`, clear claim. `on_commit`: drain this device's outbox keys (section 6). | `LINKED` |
| 409 `identity_claimed`, 409 `identity_leftover`, 422 | `link_served = max(link_served, request)`, `adapter_link_error = public_error_message(exc)`, clear claim. | `REFUSED(message)` |
| 409 `link_stale` | Leave `link_served`. `adapter_link_error = "The adapter holds newer link state for this device; the link is retried."`, clear claim. Log with the admitted seq. | `STALE` |
| transport, 5xx, `request_limit`, invalid response | Leave `link_served`. `adapter_link_error = message`, clear claim. | `FAILED(message)` |
| record write itself fails | Nothing recorded. Claim stays until lease expiry. | `NOT_RECORDED` |

4. After the write, if `link_served < link_requested` the caller may loop once (fast path) or leave it to the job.

`link_served` advances only to `request` of the frozen target. A later change that bumped `link_requested` after the claim is never covered by this outcome. That is acceptance condition 2.

### 3.4 Adapter side of the attempt (`core/link.py`)

Lock order inside the endpoint: `netbox_link[N]` FOR UPDATE (new, first), then all-family advisory fences for each device to be written (`store/outcome_store.py:145-160`, in the order `rekey_device` takes them, `core/onboarding.py:886-887`), then device rows FOR UPDATE in ascending id. No `device_claim` is taken: today's plugin-path onboard (`core/onboarding.py:289-377`), rekey (`870-999`) and scope PUT (`api/scope.py:75-104`) take none either. "Claim before device" (`core/onboarding.py:1021-1024`) is therefore respected trivially; the new fence row is above the claim in the order because no claim holder ever takes it (no FK, no teardown write). Teardown's device FOR UPDATE (`core/onboarding.py:1042`) and intent writers' `lock_device_document` FOR NO KEY UPDATE (`core/generation.py:189-197`) serialize against our device FOR UPDATE.

Steps:
1. Validate instance (`get_config().nso_instances`, as `core/onboarding.py:281-284`) and body. 422 before any lock.
2. Lock or insert `netbox_link[N]`. If `link_seq <= stored` then 409 `link_stale`. Else set `link_seq = request seq` (the trigger enforces increase). The row stays locked to commit, so admitted requests for one NetBox device are serialized and applied in sequence order.
3. Resolve (non-locking reads): `by_owner = Device where netbox_device_id == N`; `by_identity = Device where (nso_instance, nso_device_name) == T`.
4. Take family fences and device row locks for the devices in the case; re-read; if the case changed, repeat from 3 (bounded to 3 passes, then 409 `conflict` reason `retry`, which the plugin treats as transient).
5. Apply the case (section 4). Replace `ManagedScope` (logic of `core/onboarding.py:1111-1138`), upsert `DeviceSettings` (`api/scope.py:85-96`), `upsert_failover_ips` (`core/failover.py:741`), set `mapping_status = mapped`, write `netbox_link.device_id`.
6. If `created` or `identity_changed` or scope/settings/IPs changed: `enqueue_job(device.id, JobType.sync, db)` as `_trigger` does (`api/actions.py:212-229`); if a sync is already queued, reuse its id. Otherwise `sync_job_id = null`.
7. Commit. One transaction, so a crash leaves either the old binding with the old `link_seq` or the new binding with the new one.

---

## 4. Adapter checks, order, lock, answers

Resolution cases, decided after step 4 above under the fence row, the family fences and the device row locks. N = NetBox device, T = target identity, E = `expected_device_id`.

| # | `by_owner` (owner N) | `by_identity` (identity T) | Action | Response flags |
|---|---|---|---|---|
| i | none | none | Insert `Device(N, T)`, epoch 1, create settle counter (`core/onboarding.py:356-359`). | `created`, `rebound = E is not null` |
| ii | none | owner NULL | Adopt: set `netbox_device_id = N` (`core/onboarding.py:318-340`). Epoch unchanged. | `rebound = (E != by_identity.id)` |
| iii | none | owner M != N | 409 `conflict` `identity_claimed`. Nothing written, `netbox_link` rolled back. | |
| iv | D | same D | Bound already. Control replace only. | `rebound = (E != D.id)` |
| v | D | none | Rekey D to T: `source_epoch += 1`, delete read mirrors and `ManagedScope`, reset `ned_id`, `sw_version`, sync fields (`core/onboarding.py:926-983`). | `identity_changed`, `rebound = (E != D.id)` |
| vi | D | L != D, owner NULL | 409 `conflict` `identity_leftover`. Nothing written. The operator offboards L (`DELETE /api/v1/devices/{id}`, `api/devices.py:962-988`) or changes the source. | |
| vii | D | X != D, owner M != N | 409 `conflict` `identity_claimed`. Nothing written. | |

Properties the plugin relies on:
- The endpoint writes only devices owned by N or owned by nobody. A device owned by another NetBox device is never renamed, rescoped or adopted (scenarios 8, 18, 22, 25).
- A real identity change always increments the epoch and clears scope and mirrors in the same transaction that re-sets the scope, so there is no moment where the new identity exists with the old scope (D5).
- A repeat of the same desired state is a no-op except for the `link_seq` advance and the response (idempotent for replays after lost responses, scenario 17).
- A lost race on `uq_device_nso_identity` or `uq_device_netbox_device_id` inside the transaction maps to 409 as `_resolve_lost_insert` does today (`core/onboarding.py:361-374`).

Deleted adapter paths: `POST /api/v1/devices` (`api/devices.py:601-631`; the core `onboard_device` stays for provision mode `core/onboarding.py:286-287`), `PATCH /api/v1/devices/{id}` (`api/devices.py:926-959`), `PUT /api/v1/devices/{id}/scope` (`api/scope.py:69-104`; the GET stays for the plugin's compare), `POST .../sync-notify` (`api/actions.py:375-392`) if its only caller is the plugin link path (verify at implementation), and the scope and IP write branch of `_scheduled_scope_reconcile` (`core/scheduler.py:162-164`). The offboard-of-absent-devices branch of the scheduler stays (`core/scheduler.py:115-160`).

---

## 5. Recovery, and one decision table

Plugin recovery per adapter answer is the table in 3.3. The things that used to be separate decisions collapse:

- Today's repair decides remap, rekey, drop-pointer, re-onboard, or operator-flag from a snapshot (`sync_cache.py:421-474`), and the attempt decides onboard vs rekey vs push from row flags (`signals.py:1086-1092`), and a 404 on push or PATCH re-onboards (`signals.py:794-804`, `1107-1117`). Three tables, three readers of the same state.
- New: the plugin has one question, "does the adapter's current state for NetBox device N match what the row says". If not, `request_link`. The adapter has the one table in section 4. The plugin applies whatever the answer says (`device_id`, `source_epoch`, `rebound`).

Divergence detection (`drain_link_requests` step 1 and page renders) is read-only classification against the snapshot: `by_owner = snapshot device with netbox_device_id == row.device_id`; the row is current iff `by_owner` exists, `by_owner.id == adapter_device_id`, its identity equals `(nso_instance.adapter_instance_id, nso_device_name)`, and `by_owner.source_epoch == adapter_source_epoch`. Anything else, including `by_owner is None`, is "request". This replaces `_classify`, `_broken_links`, `_MATCHED`/`_REMAPPED`/... (`sync_cache.py:38-43`, `172-191`, `288-303`). `_is_ours` (`sync_cache.py:149-158`) stays for the last-sync mirror.

Deterministic refusals (409 identity, 422) are recorded with `link_served = request`, so they do not spin. They are re-requested by the periodic pass once per `LINK_RETRY_INTERVAL` (30 min) while `adapter_link_error` is set, so an operator fix on the adapter side heals without a button press. Transient failures stay pending and are re-run every tick, capped.

The outbox drain respects the link: `_claim_locked` (`drain.py:465-505`) already locks the management row with `adapter_device_id__isnull=False` (`drain.py:490-500`). Add `link_served == link_requested` to that filter; otherwise return `None` with the work kept, like the unlinked case. Hence intent never reaches an adapter device whose control state is behind the row (scenario 23). The link's record phase drains the device's keys on commit, so the wait is one link round trip, not a tick.

`validate_claim_capture` and `mapping_epoch` (`drain.py:402-418`, `durable_capture.py:40-47`, `570-576`) keep working: `adapter_device_id` and `adapter_source_epoch` change only in `_record`, and a rebind invalidates baselines.

---

## 6. Callers, deadlines, budgets

| Caller | What it does | Deadline |
|---|---|---|
| Row save (`save_management`, `management_lifecycle.py:21-40`) | `_link_inputs_changed`: compares the stored row to the instance for `device`, `nso_instance`, `nso_device_name`, `manage_description`, `manage_enabled`, `auto_apply`, `sync_before_apply`, and `onboard_status` leaving `provisioning`/`provision_failed` to `""`. A create counts. If changed, adds `link_requested = stored + 1` to `update_fields` in the same write (the row is locked by the renderer writer at L5). Then `transaction.on_commit(lambda: _fast_path(pk))`. | `_fast_path` runs `run_link` once, then once more if still pending. Inside a job (`_request_limit` set, `adapter_client.py:168`) it runs only if more than `LINK_FAST_PATH_MIN = 45 s` remain before the request limit; otherwise it leaves the work to the tick. It never raises into the saver. |
| NSOInstance save (`models.py:361-401`) | New `post_save` receiver: `filter(nso_instance=instance).update(link_requested=F('link_requested')+1, source_rekey_pending=True)` when `adapter_instance_id` changed (compared in `pre_save`). The rows are already locked at L5 by the instance's footprint (`intent_state.py:1705-1713`). `on_commit` fast path per row, same budget rule. | as above |
| Device save (`dcim.Device`) | New `pre_save`/`post_save` pair: when `primary_ip4_id`, `primary_ip6_id` or `oob_ip_id` changed and the device has a management row, `request_link`. | as above |
| Retry button (`views.py:3765-3801`) | `request_link(pk, reason="retry")`, then `run_link(pk)` synchronously. Messages: `LINKED` -> "Device linked to the adapter."; `REFUSED`/`FAILED`/`STALE` -> "Still couldn't link this device to the adapter: {message}"; `BUSY` -> "A link attempt is already running for this device; its result will appear on the tab."; `NOT_RECORDED` -> "The adapter linked this device, but NetBox could not save the result. The next sync-cache run records it."; `DISCARDED`/`GONE` -> existing warnings; `PAUSED` -> "Deployment is quiesced; the link runs after it resumes." | request timeouts only |
| Periodic job pass 2 (`jobs.py:383-386`) | `drain_link_requests(rows, snapshot, deadline=before_drain, rotation)`: (1) if the snapshot exists, for each ready row with no pending work and no fresh claim, classify (section 5) and `request_link` on divergence; re-request rows with `adapter_link_error` set and `adapter_link_attempted_at` older than `LINK_RETRY_INTERVAL`. (2) Run pending rows, least-recently-attempted first with the `lock_skipped` rotation (`sync_cache.py:373-393`), at most `MAX_LINK_RUNS_PER_RUN = 10`, each under `skipped_on_lock_timeout` (`jobs.py:67-74`). Rows over the cap stay pending and show the pending badge; no warning is written. On a proven outage (`by_id is None and not snapshot_cut`, `jobs.py:402`) skip the pass. | `lock_waits_until(before_drain)` and `requests_until(before_drain)` as today (`jobs.py:383`). A write in flight at the limit runs to the adapter timeout, covered by the 360 s reserve (`jobs.py:30-36`). |
| Renderer audit cadence (`renderer_audit.py:389-392`) | `reconcile_management_control` keeps its GET compare under the footprint (`management_lifecycle.py:188-190`) and calls `request_link` on divergence instead of `set_control_state`. The `deadline` handling stays. | existing audit budget |
| Page renders (`views.py:258-262`, `2649-2652`, `2906-2908`) | `refresh_sync_cache` mirrors as today. `_refresh_row` no longer writes a warning; when the row is not current (section 5) and has no pending work it calls `request_link(reason="render")` under `skipped_on_lock_timeout`. The template shows "Adapter link pending" for `link_served < link_requested`, the red banner for `adapter_link_error`, nothing otherwise (`device_nso_tab.html:44-58`, `tables.py:102-106`, `onboarding_dashboard.html:66-67`). | none |
| Read gate incarnation adoption (`read_gate.py`) | When a new store incarnation is adopted, `request_link` (an adapter rebuild can leave an identical-looking device with empty scope, scenario 20). | none |
| Provision completion (`provision_lifecycle.py:462-471`) | Nothing special: the save of `onboard_status` to `""` is a row save, so the save seam bumps and fast-paths it. | job budget rule |

Lease: `LINK_LEASE = max(300 s, 4 x configured adapter timeout)`. A runner's single request cannot outlive its lease, so two runners never hold live adapter calls for one row (acceptance 1). The adapter seq fence makes an overlap harmless even if that assumption broke.

---

## 7. Restore procedure changes (`nso_intent_restore`)

Under the quiesced gate (the command already quiesces, `nso_intent_restore.py:13-14`), after the push-seq and route-id advances:

1. Read `global_max_link_seq` from the receipts document and advance `netbox_nso_plugin_link_seq` above it with the same bounded-batch walk as `_advance_push_seq_to` (`nso_intent_restore.py:49-62`), with the same `MAX_RESTORE_GAP` rule. Pre-restore in-flight requests carry seqs at or below the watermark and are refused `link_stale` by any post-restore request, or land before it and are then overwritten.
2. For every management row: `link_claim_token = ""`, `link_claimed_at = NULL`, `link_target = NULL`, `link_requested = link_served + 1`. Every row re-links once after resume. A row whose binding is already correct costs one no-op PUT.
3. For every row whose restored `link_bound` identity differs from its current source tuple, or whose `netbox_links` entry names a `device_id` different from `adapter_device_id`: also `source_rekey_pending = True`, `_invalidate_source_admissions`, `invalidate_delivery_baselines`. The read gate then refuses device data until the link confirms (`read_gate.py:762-765`).
4. Runners cannot start until `resume`: `_claim` joins `lock_mutation` (section 3.1).

Adapter restore or rebuild needs no procedure: `netbox_link` rows are either gone (fresh fence; plugin seqs are higher than anything new) or older (lower `link_seq`; plugin seqs only grow). The plugin's periodic detector requests re-links for rows whose snapshot classification diverges, and the incarnation adoption requests one for identical-looking rows.

---

## 8. What is deleted

Plugin:
- `signals.py:762-842` `_sync_source_change`; `845-888` `_onboard_into_adapter`; `891-914` `sync_scope_to_adapter`, `_queue_scope_sync`; `926` `LINK_NOT_RECORDED`; `929-1003` `_start_link_attempt`, `_record_link_error`, `_current_link_row`, `_stored_link_row`, `_link_mapping`, `_locked_link_attempt`; `1006-1157` `_sync_committed_scope_to_adapter`, `_link_to_adapter`, `_notify_adapter`, `_record_link_outcome`. `remember_adapter_source` (`728-745`) stays (it guards the fence on source changes).
- `management_lifecycle.py:145-212`: `_update_management_control` loses its send; `push_management_control` is deleted; `reconcile_management_control` becomes compare-then-request.
- `sync_cache.py`: `_classify`, `_broken_links`, `_flag_link_error`, `_BROKEN_LINK_MESSAGE`, `_LinkReconcileNoOp`, `MAX_RELINKS_PER_RUN`, `reconcile_device_links` (`38-51`, `172-191`, `255-303`, `332-497`). `_refresh_row` keeps the mirror branch.
- `models.py:554-557` the two attempt fields; migration `0050` removes them and adds section 2.1.
- `adapter_client.py`: `onboard_device` (`786-796`), `set_scope`/`set_control_state` (`926-957`), `patch_device` (`959-966`), `sync_notify` (`1445-1455`), after confirming no other callers. `get_control_state`/`get_scope`/`get_device` stay.
- `views.py:3765-3801` rewritten as section 6.
- Tests of the deleted functions in `tests/test_signals.py`, `tests/test_sync_cache.py`, `tests/test_management_control_audit.py` are replaced by section 11.

Adapter: section 4's list, plus `bindings/netbox/scope.py` fields `attributes`, `primary_ip`, `oob_ip` if the offboard branch needs only `netbox_device_id`.

---

## 9. Mechanical guards

1. Opengrep, plugin `.opengrep/nso-rules.yaml` (55 rules exist, same format as `nso-rules.yaml:4-18`):
   - `nso-link-send-outside-runner`: `pattern-either` on `adapter_client.link_device(...)`, `$C.link_device(...)`; `paths.include: netbox_nso_plugin/**`, `exclude: netbox_nso_plugin/link_runner.py, netbox_nso_plugin/tests/**`. Severity ERROR.
   - `nso-link-record-outside-runner`: patterns `$X.adapter_link_error = $V`, `$X.link_served = $V`, `$X.link_claim_token = $V`, `$Q.update(..., link_served=$V, ...)`, `$Q.update(..., adapter_link_error=$V, ...)`; same path exclusions plus `management/commands/nso_intent_restore.py` for the claim-clear.
   - `nso-link-request-direct-bump`: `$Q.update(..., link_requested=$V, ...)` outside `link_runner.py` and `management_lifecycle.py`.
2. DB trigger, plugin migration `RunSQL`, BEFORE UPDATE on `netbox_nso_plugin_nsodevicemanagement`: raise when `NEW.link_requested < OLD.link_requested`, or `NEW.link_served < OLD.link_served`, or `NEW.link_served > NEW.link_requested`, or (`NEW.link_served <> OLD.link_served` and `OLD.link_claim_token = ''`). The last clause enforces "only a claimed attempt records" at the database, independent of Python.
3. DB trigger, adapter alembic: `netbox_link` `link_seq` must increase on update.
4. Type constraint: `_record(claimed: ClaimedLink, answer)`; `ClaimedLink` is constructed only in `_claim`. A test asserts by AST that `ClaimedLink(` appears once in the package.
5. Adapter opengrep rule: `set_scope(`, `upsert_failover_ips(`, `rekey_device(` allowed only in `core/link.py`, `core/onboarding.py` (definitions) and tests.

---

## 10. Scenarios 1-25

1. Retry claims a row; the primary address changes between discovery and lock. Phase 1 step 4 detects the uncovered address id under the locks, rolls back, recomputes the footprint, and claims with the new addresses. The attempt sends. If it fails three times it returns `RETRY` and the row stays pending; nothing ends silently.
2. `auto_apply` A to B to A while a request is outstanding. Edit 1 bumps `link_requested` to r+1; the runner freezes target r+1 (B). Edit 2 bumps to r+2. The runner's answer records `link_served = r+1`; `r+2 > r+1` so the row stays pending and the fast path or tick sends target r+2 (A). If the first request is delayed past the second, the adapter refuses it as `link_stale` because the second carried a higher `X-Link-Seq`. Final adapter state is A in both orders.
3. Source phase finished for id 7, repair adopts id 8 before the control push. There is no separate control push and the repair adopts nothing. One request binds and sets control atomically; the response's `device_id` is what the row records.
4. `adapter_instance_id` X to Y on the instance. The instance save takes every L5 row lock (`intent_state.py:1705-1713`, `2272-2282`), so a claim either sees X before the save commits or Y after; the target identity is read under L5. The NSOInstance receiver bumps every row of the instance and sets `source_rekey_pending`. A runner in flight with X records binding X with `link_served = r`; the row is pending at r+1 and the next run rekeys the device to instance Y. Unknown instance on the adapter answers 422 and is recorded as a refusal banner. An unmapped child being onboarded: same, its first binding is under X or Y and the pending request corrects it.
5. Delayed PATCH to B after a newer no-op back to A. There is no PATCH; the B request has a lower `X-Link-Seq` than the later A request. The fence row holds the higher seq, so B is refused `link_stale` and nothing changes (D7).
6. An old sync is executing while the successor sends. The endpoint takes no claim, so it does not wait for the job. It takes the all-family fences and the device row FOR UPDATE, as rekey does today; the sync's publications for the old epoch are refused by the conditional epoch update (`core/importer.py:1329-1338`) and by the plugin's read gate (`read_gate.py:706-712`, `762-765`).
7. The adapter scheduler fetched scope A, a newer link wrote B, then the scheduler writes A. The scheduler's scope and IP write is deleted (`core/scheduler.py:162-164`). The only writer of control state is the link endpoint, under the seq fence.
8. After an adapter restore the stored id names another NetBox device's row at the same epoch. The resolver uses `by_owner` (owner N), never the stored id. The foreign row is not in any case that writes. The response's `device_id` differs from `expected_device_id`, so `rebound` is true and the plugin repoints and invalidates baselines. Page renders refuse to mirror the foreign row (`sync_cache.py:104-110`) until then.
9. A save inside a system job near the cutoff, or a stalled Redis at commit. The bump is in the saving transaction, so the work is durable. The fast path checks the remaining request budget and skips below 45 s; the next tick runs it. Redis is not on the path: the fast path is a Python `on_commit` and the tick is a system job already running.
10. A form loaded before a claim is saved after it. The save bumps `link_requested` above the frozen target's `request`; the record phase sets `link_served` only to that `request`, so the row stays pending and re-runs with the form's values. Protected fields stop the full save from rewinding link fields (`models.py:702`, `746-752`).
11. A sweep warning from an older snapshot races a newer success. Sweeps no longer write `adapter_link_error`; they call `request_link`, which only bumps a counter. The only writer of the banner is the claim holder's record. A bump from a stale snapshot costs one no-op link round trip (D8).
12. The record write fails after the adapter call. Success: nothing recorded, the claim stays, the lease expires, the next run re-claims with a new seq and sends the same state; the adapter answers idempotently and the success is recorded. No older failure can be recorded meanwhile because the claim token gate discards non-holders and `link_served` only moves forward (D1). Failure: same, the row stays pending with its previous banner and the pending badge.
13. Onboard committed, local id write failed, source changed before the replay. The adapter holds `(N, A)`. The next claim freezes `(N, B)`, `expected_device_id = null`. Case v: `by_owner` is `(N, A)`; it is rekeyed to B with epoch 2. The plugin records the id and epoch and clears the fence because the row's source is B.
14. Only `manage_description` changes. It is a promoted content field (`intent_state.py:116-131`) and a link input in `_link_inputs_changed`, so the save bumps and fast-paths. `managed_attributes` (`models.py:770-777`) is read from the locked row at claim time.
15. A row moves from device N1 and source A to N2 and B; N1 later gets a second row with C. Requests are keyed by NetBox device. The old row's requests after the edit target N2 and never touch N1's device again. For N1, the old delayed requests and the new row's requests are totally ordered by the fence on `netbox_link[N1]`: a delayed old request lands only if no newer request for N1 was admitted, and is refused `link_stale` otherwise. The new row's request finds `by_owner(N1) = (N1, A)` and rekeys it to C (case v). The device `(N2, B)` is created or adopted by the old row's request.
16. Two attempts for one row, before and after an edit of device and source, in flight at once. Only one claim exists per row, so this needs an expired lease. Then the two requests have different seqs and different NetBox devices. Each NetBox device's fence orders its own requests. The older device's leftover (owned by N1 with no plugin row) is offboarded by the adapter's absent-device pass (`core/scheduler.py:150-160`).
17. A committed rekey or onboard whose response is lost. The plugin treats the lost response as transient: pending, claim cleared. The next attempt sends the same desired state with a new seq; cases iv or ii apply with no change; the response carries the real id and epoch and the plugin records them.
18. A pending rekey whose stored id now belongs to another NetBox device: `by_owner(N)` is some other device or none; the foreign device is not in a writing case; cases i, ii, iv or v apply to N's own device. A stored id that names an unrelated null-owner row with a different identity while the desired identity is free: `by_owner(N)` none, `by_identity` none, case i creates; the unrelated row is untouched.
19. The desired identity exists with a null owner, after a dead rekey's 404 or at first onboard. `by_owner(N)` none, `by_identity` owner NULL: case ii adopts it, as `core/onboarding.py:318-340` does today.
20. The recipient changes between scope PUT and notify, or a rebuilt row is identical except for empty scope. There is one request, so no window exists. The scope is a full replace in that request. An identical-looking rebuilt row is caught by the audit compare (`renderer_audit.py:389-392`, GET device and scope) and by the incarnation adoption, both of which call `request_link`.
21. A plugin restore brings back older served state and a clear fence; pre-restore requests are in flight; the sequence is rewound. Section 7: the sequence is advanced above the adapter's `global_max_link_seq`, every row is re-requested, rows whose bound identity differs get the fence set and admissions invalidated. Pre-restore requests are refused `link_stale` after any post-restore request and are overwritten if they land first. Nothing runs while quiesced.
22. After an adapter rebuild the stored id belongs to another NetBox device and the repair flagged it. The repair now only requests. The request resolves by owner N: if N's desired identity is held by the foreign device, the adapter answers 409 `identity_claimed` and nothing is written; the banner names it for the operator. Automatic work cannot mutate the foreign row because no case writes a device owned by M != N.
23. `auto_apply` off, then an accept before the adapter has it. The save bumps `link_requested`; `_claim_locked` in the drain refuses to form a claim while `link_served < link_requested` (section 5), so the intent PUT waits; the link's record commits and drains the device's keys. The adapter then reads `auto_apply = false` at admission (`api/intent.py:210-214`). `manage_description` enabled then a description accept: same gate, so the attribute is in `ManagedScope` before the PUT (`api/intent.py:142-151`), and the drain does not retire the contribution with a 422.
24. The adapter device is deleted after the snapshot and the link re-creates under a new id before the repair runs. The response has `created` and `rebound`; the record phase calls `invalidate_delivery_baselines` (`sync_cache.py:306-329`), so the renderer audit re-delivers. The drain's takeover also abandons claims whose `mapping_epoch` changed (`drain.py:507-530`).
25. A pending rekey whose stored id was reused by another device while the desired identity is free. `by_owner(N)` is none (the reused id is owned by someone else), `by_identity` none: case i creates a device for N. The foreign device is never renamed, because the PATCH path no longer exists and the resolver never selects a device by the plugin's stored id.

---

## 11. Verification of the acceptance conditions

All tests go through the real entry points: `save_management` or a form POST, the Retry view POST, `RefreshDeviceSyncCacheJob._run`, and the device tab GET. Real Postgres (`TransactionTestCase` with `in_thread` from `tests/_outbox_case.py` for concurrency, as `tests/test_sync_cache.py:17-30` imports). The HTTP boundary is the only mock: `make_session` from `tests/_adapter_http.py:1-60` recording requests and returning real `requests.Response` objects. Adapter tests run the endpoint against the adapter's test database.

1. Never two concurrent adapter calls per row: two threads call `run_link` on one row; the HTTP mock blocks the first inside the request on an `Event`; assert the second returns `BUSY` and the mock saw one request. Lease test: set `link_claimed_at` past the lease, run again, assert a new seq and that the first's record returns `DISCARDED`.
2. Outcome after the last change: save edit 1, block the request; save edit 2; release; assert `link_served == r+1`, `link_requested == r+2`, pending badge rendered; let the fast path run; assert the last request body carries edit 2 and `link_served == r+2`.
3. D1: patch `update_mirror_fields` in `_record` to raise once; assert nothing recorded, claim present; advance the clock past the lease; run the job; assert success recorded and that an older `FAILED` answer injected in between is discarded (`DISCARDED`).
4. D2: change the device's primary IP between footprint discovery and lock (thread swap on `_control_footprint`); assert the request body carries the new address and an outcome is recorded; with the swap repeated three times assert `RETRY` and pending.
5. D4: a save with a source change; the mock answers 503; assert `source_rekey_pending` true, pending; run `_run` with a snapshot; the mock answers 200 with `identity_changed`; assert the fence cleared and the epoch recorded, with no Retry POST.
6. D5, D6: assert no request is sent while `onboard_status != ""`; assert the single request body contains both identity and control; the mock answers with a `device_id` different from the stored one and assert the row records that id and `invalidate_delivery_baselines` blanked the revisions.
7. D8: run `_refresh_row` with an old snapshot after a recorded success; assert `adapter_link_error` is still "" and `link_requested` was bumped at most once; run the link; assert no error written.
8. Retry: POST the view with the mock answering 200, 409 `identity_claimed`, 503, and with a live claim; assert the four messages.
9. Deadline: run `_run` with a `before_drain` that leaves 1 s and a mock that sleeps; assert the request limit refused starting a second link (`request_limit`) and the run ended inside the budget; assert at most `MAX_LINK_RUNS_PER_RUN` link requests per run.
10. Deletion: an import test asserts `signals` has no `_start_link_attempt`, `_record_link_error`, `_sync_committed_scope_to_adapter`, and the model has no `adapter_link_outcome_attempt`; the opengrep rules run in pre-commit.

Adapter: for every case i to vii a direct endpoint test with the prepared store state, asserting status, response flags, epoch, scope rows, `netbox_link.link_seq`, and that a foreign-owned device is byte-identical before and after. Fence tests: seq 10 after seq 12 is 409 `link_stale`; two concurrent requests for one NetBox device serialize (one connection holds the fence row, the other waits). Trigger test: a direct UPDATE lowering `link_seq` fails. Scheduler test: `_scheduled_scope_reconcile` with a plugin record differing from the store leaves scope and IPs unchanged and still offboards absent devices.

Plugin trigger test: a raw UPDATE setting `link_served` while `link_claim_token = ''` fails; lowering `link_requested` fails.

---

## 12. Open risks

1. Adapter lock order. The design puts `netbox_link[N]` first, then all-family fences, then device rows FOR UPDATE, following `rekey_device` (`core/onboarding.py:886-887`) and `_publish_sync_metadata` (`core/importer.py:1326-1333`). I could not confirm that no path takes the device row before a family fence. Implementation must check `api/intent*.py` and `core/apply.py` paths that call `lock_device_document` and then any fence; if one exists, the link endpoint must take the device row first and fences second and that path must be made consistent.
2. Fence row hold time. The fence row is held for the whole endpoint transaction, including the fence and device lock waits. Those waits are bounded by `apply_absorbed_span_bounds` (`store/outcome_store.py:154-156`) for fences; the device FOR UPDATE wait during a long teardown is not bounded by the endpoint. A server-side `lock_timeout` on the endpoint session is required and must be below the plugin's request timeout.
3. Deleting the adapter's scope write removes a healer that works when the plugin's RQ worker is down. The trade is deliberate: that healer is the cause of scenario 7. The plugin job is the only healer, and a down worker already stops the outbox drain.
4. Fleet-wide re-link after deploy. The migration sets `link_requested = 1`, `link_served = 0` on every row, so every row re-links once, capped at 10 per tick plus fast paths on saves. On a 1000-row fleet that is about eight hours of ticks before every row has re-linked. Acceptable, but visible as pending badges.
5. Page renders write. A render that classifies a row as divergent bumps a counter under L4/L5. This is one short write per divergent row per render, only when nothing is pending; today's render also writes (`sync_cache.py:264`). The lock wait on a busy row is skipped by `skipped_on_lock_timeout`.
6. Offboarding on row delete still uses the stored id (`signals.py:1180-1196`). A stale id yields a 404 and nothing happens; the adapter's absent-device pass cleans up later. A `DELETE /api/v1/netbox-devices/{N}/link` keyed by owner would be cleaner and is not in this design.
7. `sync_notify` and `set_scope` may have callers outside the link path that I did not enumerate; the deletion list must be confirmed with a grep at implementation time.
8. `identity_leftover` (case vi) requires operator action. Automatic deletion of a null-owner leftover is possible but destroys adapter mirrors for a device nothing owns; I chose refusal. If leftovers are common after provision rollbacks this becomes a support burden.

### Critical Files for Implementation

- plugin:netbox_nso_plugin/signals.py (lines 666-1157: the path to delete; the new `link_runner.py` replaces it)
- plugin:netbox_nso_plugin/management_lifecycle.py (save seam at 21-79; control footprint at 118-142; compare-then-request at 145-212)
- plugin:netbox_nso_plugin/sync_cache.py (classification and repair at 172-303, 332-497 to replace with `drain_link_requests`)
- adapter:nso_adapter/core/onboarding.py (onboard 253-377, rekey 870-999, set_scope 1111-1138: the logic the new `core/link.py` composes)
- adapter:nso_adapter/core/scheduler.py (82-175: the scope write to delete, the offboard pass to keep)
