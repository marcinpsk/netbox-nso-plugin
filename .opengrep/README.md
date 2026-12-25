<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- Copyright (C) 2026 Marcin Zieba -->

# Local review checks

`nso-row-error-projection-bypass` also matches a literal serializer `source` whose last component is `last_apply_error`, such as `owner.last_apply_error`. A source held in a variable is covered by `test_refusal_display_parity.py::test_no_overlay_serializer_aliases_the_raw_error`, which checks the bound source of every overlay serializer field.

Run these checks before a commit:

```sh
scripts/check-review-patterns test
scripts/check-review-patterns scan
```

Install OpenGrep from its official release, or set `OPENGREP_BIN` to an installed
executable. The rules and fixtures are tested with OpenGrep 2.2.0. Install the
repository hooks with `pre-commit install --install-hooks`.

The pre-commit hooks scan the package and its test files when Python or JavaScript
code, rules, or the runner changes. The directory scan uses the root `.semgrepignore` instead
of OpenGrep defaults and disables Git ignore handling. It checks every Python
and JavaScript file under `netbox_nso_plugin` except files in
`/netbox_nso_plugin/migrations/`.
The leading slash anchors this path at the repository root. The scan applies no
file-size limit. Rule changes also run the annotated fixtures. Missing OpenGrep,
invalid rules, and findings fail the hook. An explicit target is also supported:
`scripts/check-review-patterns scan path/to/file.js`. Arguments after `scan` are
paths, not scanner options. Fixtures contain deliberate defects, so Ruff excludes
only `.opengrep/tests`.

Every rule ID and every positive pattern alternative must match at least one
`# ruleid:` Python or `// ruleid:` JavaScript fixture line. The fixture hook fails
when a rule or alternative has no matching defect. It also checks that a push builder definition
in `delivery.py` is reported. The tree scan checks the remaining path filters.

## Preserve CodeRabbit's default scan

The rules live in `.opengrep/nso-rules.yaml`. This custom filename does not match
CodeRabbit's documented OpenGrep configuration names. Do not rename it to
`opengrep.yml`, `opengrep.yaml`, `opengrep.config.yml`, `opengrep.config.yaml`, or
the corresponding `semgrep` names. Those files replace its fallback rule packs.

Run these custom rules only in pre-commit, not in a GitHub Actions workflow.
CodeRabbit documents that it skips OpenGrep when OpenGrep already runs in GitHub
workflows. The existing CI test and lint gates continue to run.

References checked on 2026-09-12:

- [CodeRabbit OpenGrep configuration and skip conditions](https://docs.coderabbit.ai/tools/opengrep).
- [LibreNMS integration](https://github.com/marcinpsk/netbox-librenms-plugin/pull/163).
  Its custom filename is useful here. Its workflow is not copied. The latest
  detailed reviews list other tools but no OpenGrep execution; they do not state
  an explicit skip reason.

## Coverage of recurring findings

| Issue class | Mechanical check | Limit |
| --- | --- | --- |
| Observation collection defaults hide unavailable coverage | `nso-observation-collection-empty-default` | Literal BGP, IS-IS, OSPF, policy, L2, LAG, SNMP, logging, static route, and VLAN root collection names read with `.get(...) or []` or `.get(..., [])` on `document` or `snapshot.document`. Dynamic keys, aliases, descendant entries, tuple defaults, and redistribution need the consumer census and behavior tests. The rule runs locally only. |
| Row error display bypasses correlated settlement evidence | `nso-row-error-projection-bypass` | Direct `.last_apply_error` access and literal `getattr` in serializers, views, and template tags must use `refusal_display.row_projection`. Settlement writers and the projection module are outside this display-only scope. Dynamic attribute names and dictionary reads are not checked. |
| Hex-digit literal searched in a test `repr()` that holds object addresses | `nso-test-hex-literal-in-object-repr` | String literals of hex digits passed to `assertIn` or `assertNotIn` with a `repr()` call in tests, with or without a failure message. A literal held in a variable and other assertion helpers are not checked. |
| Policy names folded into another identity | `nso-route-policy-name-folding` | Direct `object_name__iexact`, `Lower` or `Upper` of `object_name`, and canonical or module-qualified policy-model `name__iexact` lookups through any `objects` manager method. Local-variable `casefold()`, aliased models, and dynamic managers need reconcile integration tests. Tests are excluded. |
| Route-map `vendor_ext["unmapped"]` read without shape validation | `nso-route-map-unmapped-direct-read` | `get()` and subscript reads of the literal `"unmapped"` key outside `signals.route_map_entry_unmapped`. Writes (`setdefault`, subscript assignment) are allowed. A key held in a variable is not checked. Tests are excluded. |
| Empty fallback used as array validation before joining observed LACP members | `nso-observed-members-join-without-array-check` | JavaScript calls on `(row.observed_members \|\| [])` and `(row.observed_members ?? [])`. The rule accepts `Array.isArray` normalization and joins of other fields. Aliases and direct joins without a fallback are outside this call-shape check. |
| Push scheduled while suppression is active | `nso-push-inside-suppression` | Direct or module-qualified calls (`signals.suppress_intent_push()`) in a suppression context. It does not follow helper calls. |
| Assertion compares a value with itself | `nso-tautological-assertion` | Literal assertion shapes, not proof that every assertion reaches the intended path. |
| Test `setUp` skips the intent-push reset | `nso-intent-push-reset-setup-chain` | A `setUp` in a class that lists `IntentPushResetMixin` as a direct base must call `super().setUp()`. Inherited mixins and module-qualified base names are not followed. |
| Global monotonic clock patched through a module | `nso-global-monotonic-patch` | Literal `patch` targets that name `time.monotonic`. |
| Race test hides a broken barrier | `nso-swallowed-barrier-failure` | Exception handlers that contain only `pass` or a bare `return`. |
| Test thread join has no bounded timeout | `nso-unbounded-thread-join` | Enforces bounded `.join()` calls in test modules that contain a `threading` import.<br>Limit: An import inside a function, class, `if` or `else` branch, `try`, `except`, or `finally` block, loop, or `with` block does not enable detection of joins outside that block, although the module-level Python walk caught these cases.<br>Limit: Relative imports, such as `from .threading import Thread`, aliased `from ..threading import ...`, and relative wildcard imports, do not enable this rule, although they enabled the module-level Python walk.<br>Limit: The shared fixture file always imports from `threading`. The module-without-threading negative case remains covered only by the unit contract in the commit history. |
| Direct push builder used outside the delivery registry | `nso-retired-push-builder` | Covers calls, references, and imports in production Python modules. The owner file `delivery.py` is excluded. The rule also reports dotted imports, wildcard imports from a matching module, and matching names used as `case` captures.<br>New limit: Unlike the old AST check, this rule does not match Unicode-normalized identifier spellings.<br>Existing limit: A name built with `getattr` and a string is not matched. |
| Push builder defined outside its owner module | `nso-push-builder-definition-outside-signals` | Reports matching definitions outside `signals.py`. `test_delivery_registry.py` checks that every definition in `signals.py` is registered with delivery. |
| Retired in-memory coalescer state named in production | `nso-retired-coalescer-state` | Covers calls, references, and imports of `_pending_pushes` and `_last_pushed_hashes` in production Python modules. The rule also reports dotted imports, wildcard imports from a matching module, and matching names used as `case` captures.<br>New limit: Unlike the old AST check, this rule does not match Unicode-normalized identifier spellings.<br>Existing limit: A name built with `getattr` and a string is not matched. |
| Retired renderer-writer symbol named in production | `nso-retired-renderer-writer-symbol` | Covers calls, references, attributes, definitions, assignment targets, and imports of the retired renderer-writer names in production Python modules.<br>Limit: Unlike the old AST checks, this rule does not match Unicode-normalized identifier spellings. Python normalizes `_ＩＭＰＬＩＣＩＴ_PERMITS` to `_IMPLICIT_PERMITS`, but the text rule does not. |
| Renderer writer reference resolver has one owner | `nso-renderer-writer-single-resolver` | Requires exactly one direct `_resolve_reference` declaration in `RendererWriter`. Inherited, nested, missing, and duplicate declarations fail.<br>Limit: An `async def _resolve_reference` counts as a declaration for this rule. The retired Python guard counted only `def`.<br>Limit: Python normalizes fullwidth identifier letters before the retired AST guard runs. A class name such as `ＲendererWriter` fails that guard, and this rule does not report it. A method name such as `_ｒesolve_reference` satisfies that guard, but this rule reports the class.<br>Limit: The rule cannot follow an aliased class binding such as `RendererWriter = Writer`. Aliased classes with a missing or duplicate resolver fail the retired guard but escape this rule. An aliased class with exactly one resolver passes both checks.<br>Limit: A resolver added through class decoration or assignment (`_resolve_reference = other`) is not seen as a declaration by either implementation. |
| Retired interface receipt literal used outside the delivery registry | `nso-retired-interface-config-literal` | Covers ordinary single-quoted or double-quoted `"interface_config"` literals in production Python modules. The same literal pattern also reports `b"interface_config"` and `"interface_" + "config"`.<br>Limit: Escaped, adjacent, and f-string spellings are not covered.<br>Limit: The `delivery.py` owner is excluded by path, so the fixture does not test that exclusion. |
| Mutable display name used as VLAN group identity | `nso-vlan-group-mutable-lookup` | Imported `VLANGroup` manager calls with both `name` and `slug` lookup keys. |
| Exact write-set assertion loses duplicate writes | `nso-write-set-cardinality-assertion` | Direct `assertEqual` set comprehensions over a frozen `write_set`. Membership and subset checks stay valid. |
| Text file read or written without an explicit encoding | `nso-implicit-text-encoding` | `read_text`, `write_text`, `Path.open`, and builtin `open` calls that have no `encoding=` keyword. Any attribute call named `open` is reported, including `os.open` and `tokenize.open`, which have no encoding parameter. The rule also reports a positional encoding (`p.read_text("utf-8")`). An encoding that arrives through `**kwargs` or through a differently named keyword is not seen. The rule detects binary mode from a literal mode string only. |
| Duplicate adapter entries silently kept | `nso-silent-duplicate-adapter-entry` | Rejects `continue` on a seen key while iterating a redistribution `payload["entries"]` list or normalized VLAN entries. Other payload shapes still need behavior tests. |
| Model signal receiver connected without `dispatch_uid` | `nso-signal-connect-without-dispatch-uid` | `connect` calls on the `django.db.models.signals` objects, including module-qualified and aliased imports. A signal object stored in a variable is not followed. Test modules are excluded. |
| Deletion receiver connected without deletion origin | `nso-delete-signal-without-delete-origin` | Direct `pre_delete` and `post_delete` connects on `django.db.models.signals`, including module-qualified and aliased imports, when the receiver name starts with `_on_` (or a dotted receiver ends with such a name). Other receiver names and signal objects stored in variables are not covered. Test modules are excluded. |
| Request body read before validation | `nso-unchecked-request-body` | Reports every `request.data` or `self.request.data` read in production Python modules, including aliases. The `_request_body` helper and a call's `data=` keyword value are allowed. A request object bound under another name, such as `req`, is not seen. |
| Persisted overlay signature used without validation | `nso-unguarded-overlay-signature` | Reports direct and module-qualified calls, plus simple assignment aliases of `_qualifying_overlay_signature`, outside `_valid_overlay_signature` and `_qualifying_overlay_signatures` in production Python modules. Calls through an alias and indirect references are not followed. |
| Deployment gate resume() failure leaves intent work quiesced without guidance | `.opengrep/check-resume-failure-guidance.py` | The AST guard resolves absolute and relative imports, aliases, rebinding, and shadowing. It accepts a resume call only when that exact call is the sole statement in a try block. The single `except BaseException` handler must report both the quiesced state and the abort recovery command inside `contextlib.suppress(Exception)`, then use a bare raise. A `finally` body is allowed, but each resume call in it is checked separately. The abort exemption applies only to calls in the `if options["abort"]` body of `handle(self, *args, **options)`. Calls in `elif` and `else` branches remain guarded. |
| Interface name carried through a variable into VLAN identity | `.opengrep/check-vlan-identity-flow.py` (`nso-vlan-identity-flow`) | Requires astroid 4.x and preserves every reaching binding before the use or in an enclosing loop body unless a dominating plain assignment with a value or a complete if/elif/else overwrite must kill it on every path.<br>Limit: Cross-function flow, attribute storage, global and nonlocal bindings, regex aliases, helper implementations, control-flow feasibility, and a `while` condition that reads a binding made in the loop body are not tracked. Statements inside a loop body do see bindings made later in the same body. Free variables of comprehensions and lambdas resolve at their definition, and non-literal unpacking carries the whole value provenance. Function and lambda defaults and function decorators resolve in the enclosing scope. Default scope is production Python under `netbox_nso_plugin`, excluding tests and migrations. |
| Validation raised after the loop already skipped the entry | `.opengrep/check-adapter-error-continue.py` | The AST guard reports each `AdapterError` raise in a `for` or `async for` body only when a `continue` targets that same nearest loop. Nested loops do not leak their `continue` statements into an outer loop. The guard scans `netbox_nso_plugin/*_reconciler.py` from the existing pre-commit review-pattern hook. It recognizes fully qualified names, package aliases, module aliases, bare imported symbols, and aliased symbols through absolute or relative imports. Parameter shadowing suppresses that binding for the complete function.<br>Limit: An imported name that a later statement rebinds or deletes still counts as `AdapterError`.<br>Limit: An import must be visited before the function or loop that uses it. |
| Generation listing filter drops the truncation marker | `nso-generation-listing-filter-drops-truncation` | List, set, and dict comprehensions and generator expressions over a `list_device_generations(...)` call, or over a variable assigned from one, in production modules. A filter is accepted after a `for` loop whose `isinstance(row, <module>.ListingTruncation)` branch calls `raise_item_error(row)` or raises, after `raise_evidence_errors(<listing>)`, or when an enclosing one-argument predicate returns an expression that names `<module>.ListingTruncation`. Listings passed through other names, `filter()` calls, and loops that skip rows are not checked. Tests are excluded. |
| Registered renderer inputs written outside the writer | `test_renderer_writer_structure.py` | Uses the live model registry and reviewed call sites. Dynamic model targets need review. |
| Spec-less object mocks | Existing `mock-discipline` hook | Tests beyond the recorded baseline. |
| Duplicate definitions, dead imports, naive datetimes | Existing Ruff rules | Python source checked by the repository lint gate. |
| Raw SQL or ORM bypass leaves stale rendered intent | `test_renderer_audit.py` and `test_intent_outbox_claim.py` | Real database assertions cover drift, repair, and claim interleavings. |
| Frozen identity, timestamp, or pre-image lost during replay | `test_gated_reconcile.py`, `test_renderer_writer.py`, and reconcile tests | Real state changes prove refusal and replay behaviour. |
| Lock order, lifecycle transitions, ownership, permissions, malformed responses, and retry boundaries | Existing integration suites | Requires behavioural assertions. A syntax rule cannot establish these contracts. |
| Unclassified ownership acquisition | `nso-ownership-grant-literal`, `nso-ownership-grant-passive`, `nso-ownership-grant-planner` | Constructors use literal grant kinds. Passive modules cannot construct grants. The ownership planner can construct only `manifest_reown`. Import aliases are resolved; dynamic constructor lookup is not followed. |
| Caught exception text shown to the operator | `nso-caught-exception-text-to-operator` | Reports `str()` of an `except ... as` binding passed to `OwnershipNotQualified`, `_bgp_router_blocker`, or `<receiver>.add_error`, bare or module-qualified. A call on `self`, such as `self.add_error` in a form, is allowed because a form reports errors in its own input. An alias of the exception, an f-string, `repr`, or a helper that formats the text is not followed. CodeQL checks exception text in HTTP responses. |
| Overlay natural key read from `unique_together` | `nso-overlay-natural-key-from-unique-together` | Reports `<model>._meta.unique_together[0]` in production modules. `candidate_render.natural_key_fields` owns the read and also covers a singleton overlay keyed on its one-to-one field. The owner module is excluded by path. A `unique_together` held in a variable and then indexed is not matched. |
| Adapter error text in an Intend result | `nso-adapter-error-text-in-intend-result` | Reports `str()`, `repr()`, `.args` or an f-string of an `except ... as` binding whose caught types name `AdapterError`, passed to `_refusal` or `IntendResult`, bare or module-qualified. Only the matched handler's body is checked, so a later handler for another type can show its own text.<br>Limit: The handler must be one of the first three handlers of its `try`, and the `try` must have no `finally` clause. An alias of the exception or a helper that formats the text is not followed. |
| Model label in an Intend refusal | `nso-model-label-in-intend-refusal` | Reports `<obj>._meta.label_lower`, `<obj>._meta.label`, `<obj>.model_label`, `<obj>.state_model_label` or a bare `label` name in the message of `_Refused` or `_refusal`, bare or module-qualified. The operator reads these messages, so they use `_meta.verbose_name`.<br>Limit: Only the first argument is checked. A message built in a variable or by a helper is not followed, and `IntendResult` messages are not checked. |
| A subtest asserts a settlement diagnostic left by an earlier subtest | `nso-test-subtest-stale-diagnostic` | Reports a direct read of `settle_evidence_error` or a `settlement_stall_projection(...)` call in a `subTest` block inside a `for` loop when no `mirror_update(..., settle_evidence_error={})` call in the loop body or the subtest comes before the read. A reset before the loop does not count. Reads through helper methods and resets through other writers are not followed. When a reset comes before the loop, any reset in the subtest suppresses the report, also one after the read. |
| A system job tick saves its rotation in a `finally` block | `nso-system-job-carry-in-finally` | Reports `self.carry(...)` in the `finally` block of a `try` in `jobs.py`, with any number of `except` clauses and with or without an `else` clause. RQ's alarm can stop a statement in flight, and that block then runs on an unusable connection. Use `self.rotation()`. A save through another name is not checked. |
| An adapter link or retirement sent outside the link runner | `nso-link-send-outside-runner` | Reports `link_device(...)` and `unlink_device(...)`, bare or module-qualified, in production modules other than `link_runner.py`. A call through another name or an alias is not followed. |
| A link outcome written outside the link runner | `nso-link-record-outside-runner` | Reports an attribute assignment of `link_served`, `link_claim_token`, `link_control_seq`, `adapter_link_error` or `adapter_device_id`, an `.update(...)` that names one of the first four, `update_mirror_fields(...)` that names any of the five, and `NSODeviceManagement.objects.filter(...).update(..., adapter_device_id=...)`, outside `link_runner.py`. The database trigger `nso_link_demand_guard` also refuses a `link_served` change without a claim token. A write through `setattr` or a dictionary of fields is not matched. |
| An operator link attempt without a lock bound | `nso-link-attempt-unbounded-lock-wait` | Reports `request_link(...)` and `run_link(...)`, bare or module-qualified, in `views.py` and the management commands outside a `with lock_waits_until(...)` block, bare or module-qualified. The attempt budget must also end the lock waits, as in Retry. A call through another name, and a bound set by a caller in another function, are not followed. |
| Link work requested with a direct counter write | `nso-link-request-direct-bump` | Reports `.update(..., link_requested=...)` and an assignment of `link_requested` outside `link_runner.py`. Use `link_runner.request_link`. The demand trigger raises the counter for every link input change. |
| The bare-id adapter offboard outside provision cleanup | `nso-bare-device-delete-outside-provision` | Reports `delete_provisioned_device(...)`, bare or module-qualified, outside `provision_lifecycle.py`. A management row's adapter device is retired through the link (#1937 tracks the provision cleanup). |

No finite ruleset catches every review finding. These rules reject concrete,
repeated source patterns. Keep integration tests for stateful contracts and add
a fixture before adding a new rule. Include both a defect and a valid nearby
shape. First confirm that the defect is missed, then implement the rule and run
both commands above. Do not add a broad suppression to make the tree pass.

The `nso-overlay-raw-sql-dml` rule blocks INSERT, UPDATE, and DELETE against overlay tables in production cursor, raw queryset, and RawSQL calls. Tests and migrations are exempt. Overlay writes must use the guarded ORM seam.

The ownership refusal check rejects `str`, `repr`, and `.args` reads inside
bare and module-qualified `OwnershipNotQualified` handlers. Use the authored
`public_message` field. This check covers direct reads, not aliases or helper
functions. CodeQL still checks exception diagnostics in HTTP responses.

The `nso-nullable-isis-intent-bool` rule rejects direct Boolean conversion of
BFD and FRR intent fields in the shared IS-IS interface and device comparisons.
It also rejects conversion of their dictionary values. Display conversions
outside those comparisons remain valid. The rule does not follow aliases or
detect comparisons under other function names.

The `nso-request-identity-isdigit` rule rejects negative `isdigit()` guards
and `isdigit()` filters on integer list comprehensions in request authorization
and UI views. It also rejects raw `int()` calls in `Onboarding`,
`NSOAutoAssignIPView`, and `NSOProvisionLinkRoleView`. These boundaries use
`parse_object_id`, which rejects non-ASCII digits and conversion failures from
Python's integer digit limit. The rule recognizes the three literal class names.
It does not follow renamed classes or validators in other modules. Real request
tests cover Unicode and oversized identities on all four routes.

The `nso-bulk-allocation-failure-isolation` rule requires direct bulk allocation
and link-role calls in UI views to use a savepoint with the known allocation
failure handler. The rule recognizes bare and module-qualified call names,
an `atomic()` context, and the literal exception tuple. It does not follow
renamed functions, validate the context receiver, or prove loop continuation.
Real request tests verify rollback, continuation, public warnings, and whole-request
permission refusal. Unexpected protocol errors still propagate.
