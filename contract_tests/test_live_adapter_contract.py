# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""Cross-repository contract checks against a disposable live nso-adapter.

This module intentionally lives outside the normal test tree: the fast suite's
session guard must never permit network access. CI invokes this module alone
after starting an isolated adapter and PostgreSQL store.
"""

import json
import os
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

import pytest
from _fake_nso import fake_nso
from django.conf import settings
from django.utils import timezone
from django.utils.functional import empty

pytestmark = pytest.mark.skipif(
    os.environ.get("NSO_LIVE_ADAPTER_TEST") != "1",
    reason="requires the dedicated disposable live-adapter test environment",
)


_UNSET = object()


def test_generation_dispositions_match_the_committed_adapter_openapi_enum():
    """Pin every adapter generation status to one plugin disposition."""
    from netbox_nso_plugin.apply_settlement import GENERATION_DISPOSITIONS

    snapshot = Path(os.environ["LIVE_ADAPTER_OPENAPI_SNAPSHOT"]).resolve()
    openapi = json.loads(snapshot.read_text(encoding="utf-8"))
    openapi_statuses = set(openapi["components"]["schemas"]["GenerationStatus"]["enum"])

    assert set(GENERATION_DISPOSITIONS) == openapi_statuses
    from netbox_nso_plugin.tests._settlement_adapter import GENERATION_RESPONSE_FIELDS

    listing = openapi["components"]["schemas"]["DeviceGenerationOut"]
    assert set(listing["required"]) == set(listing["properties"]) == GENERATION_RESPONSE_FIELDS
    head = openapi["components"]["schemas"]["DeploymentEvidenceHeadOut"]
    assert "stream_revisions" in head["required"]


def test_generation_wire_keys_match_the_live_adapter_contract():
    """Keep Apply evidence and the generation fake aligned with real adapter responses."""
    from netbox_nso_plugin.apply_settlement import _GENERATION_FIELDS
    from netbox_nso_plugin.tests._settlement_adapter import GENERATION_RESPONSE_FIELDS

    # The preflight dry-runs the selection, so this test needs an NSO that answers it.
    with _live_client() as client, fake_nso(), _devices(client, 1) as (device_id,):
        prepared = client.apply_lag_config(
            device_id,
            [{"name": "Port-channel1", "lag_id": 1, "members": []}],
            accepted_at=timezone.now().isoformat(),
            deleted_roots=[],
            source_revision=1,
        )
        assert prepared["status"] == "prepared"
        attempt_id = uuid4()
        selected = {"lag": prepared["selection_revision"]}
        preflight = client.apply_preflight(device_id, selected)
        assert preflight["status"] == "ready", preflight
        admitted = client.trigger_apply(device_id, attempt_id, selected, preflight["preflight_identity"])
        assert admitted["outcome"] == "promoted"
        apply_job_id = admitted["job_id"]

        evidence = client.get_deployment_evidence(device_id, [attempt_id])
        assert len(evidence["attempts"]) == 1
        generations = evidence["attempts"][0]["generations"]
        assert generations
        assert all(set(generation) == _GENERATION_FIELDS for generation in generations)

        listed = client.list_device_generations(device_id)
        assert listed
        assert all(set(generation) == GENERATION_RESPONSE_FIELDS for generation in listed)

        _wait_for_job(client, apply_job_id, "the Apply job")


def _wait_for_job(client, job_id, what):
    """Wait until the adapter job *job_id* is terminal and return it."""
    deadline = time.monotonic() + 60
    status = None
    while time.monotonic() < deadline:
        job = client.get_job(job_id)
        status = job["status"]
        if status in {"succeeded", "failed"}:
            return job
        time.sleep(0.5)
    raise AssertionError(f"{what} (adapter job {job_id}) is not terminal within 60s; last status: {status}")


@contextmanager
def _live_client():
    """Point the real plugin HTTP client at the live adapter for the block.

    ``PLUGINS_CONFIG`` is process-global and the auth arm below poisons the token in it, so the
    process state is put back on the way out — a later test must not inherit either. Three entry
    states, each with its own way back: unconfigured settings (this job runs with no settings
    module), configured without the key, and configured with a value to keep.
    """
    plugin_config = {
        "netbox_nso_plugin": {
            "adapter_url": os.environ["NSO_LIVE_ADAPTER_URL"],
            "adapter_token": os.environ["NSO_LIVE_ADAPTER_TOKEN"],
        }
    }
    configured_here = not settings.configured
    previous = _UNSET if configured_here else getattr(settings, "PLUGINS_CONFIG", _UNSET)
    if configured_here:
        settings.configure(PLUGINS_CONFIG=plugin_config)
    else:
        settings.PLUGINS_CONFIG = plugin_config

    import netbox_nso_plugin.adapter_client as client

    client.reset_config_cache()
    client.reset_session()
    try:
        yield client
    finally:
        if configured_here:
            settings._wrapped = empty  # settings.configure() has no public undo
        elif previous is _UNSET:
            delattr(settings, "PLUGINS_CONFIG")
        else:
            settings.PLUGINS_CONFIG = previous
        client.reset_config_cache()
        client.reset_session()


def test_the_live_client_restores_every_process_settings_state():
    """The one pin here that needs no adapter: the context owns process-global state.

    The auth arm points ``adapter_token`` at a deliberately wrong value, so a context that
    exits without restoring hands every later test a client that cannot authenticate. All
    three entry states have to come back to themselves, and the two absent ones are the trap:
    a context that only ever assigns leaves its replacement installed, which is then the
    "previous" value the next entry keeps.
    """

    def poison_and_fail():
        """Enter, replace the config, poison its token, and leave by an exception."""
        with pytest.raises(RuntimeError), _live_client():
            settings.PLUGINS_CONFIG["netbox_nso_plugin"]["adapter_token"] = "intentionally-wrong-test-token"
            raise RuntimeError("the block failed with the config replaced and its token poisoned")

    settings._wrapped = empty  # this job's own entry state: no settings module at all
    poison_and_fail()
    assert not settings.configured, "the live-client context left the process settings configured"

    settings._wrapped = empty
    settings.configure()  # configured, but holding no PLUGINS_CONFIG of its own
    poison_and_fail()
    assert not hasattr(settings, "PLUGINS_CONFIG"), "the live-client context leaked its PLUGINS_CONFIG"

    kept = {"netbox_nso_plugin": {"adapter_url": "https://kept.invalid", "adapter_token": "kept-token"}}
    settings.PLUGINS_CONFIG = kept
    poison_and_fail()
    assert settings.PLUGINS_CONFIG is kept, "the live-client context did not put the previous config back"
    assert kept["netbox_nso_plugin"]["adapter_token"] == "kept-token", "the poisoned token reached the kept config"

    settings._wrapped = empty  # and back to the unconfigured state this job starts in


def _entry(route_id, generation, **overrides):
    """One static-route intent entry in the plugin's own wire shape."""
    entry = {
        "route_id": route_id,
        "generation": generation,
        "vrf": "",
        "prefix": "10.9.0.0/16",
        "next_hop": "10.0.0.1",
        "permanent": False,
        "tag": None,
        "metric": 3,
    }
    entry.update(overrides)
    if entry["metric"] is None:
        # The plugin omits an unset metric, and an omitted leaf is a CLEAR to the adapter.
        del entry["metric"]
    return entry


# The control_link_seq each linked contract device answered with; an intent PUT carries it.
_CONTROL_LINK_SEQ: dict[int, int] = {}
# The terminal sync job each linked contract device's link admitted.
_LINK_SYNC_JOB: dict[int, dict] = {}


def _put_static_routes(client, push_seq, device_id, routes):
    """Send one production-shaped static-route push with its durable and link control sequences."""
    with client.push_seq(push_seq), client.link_control_seq(_CONTROL_LINK_SEQ[device_id]):
        return client.put_static_route_intent(device_id, routes)


def test_live_adapter_read_and_auth_contract():
    """Exercise the real plugin HTTP client, adapter auth, ORM reads, and response schemas."""
    with _live_client() as client:
        devices = client.list_devices()
        assert isinstance(devices, list)

        failover = client.get_failover_config()
        assert {
            "enabled",
            "deployment_enabled",
            "primary_probe_interval",
            "oob_probe_interval",
            "failure_threshold",
            "success_threshold",
            "probe_timeout",
            "active_probe_timeout",
            "probe_concurrency",
            "max_flips_per_tick",
            "sync_from_after_switch",
        } == set(failover)

        settings.PLUGINS_CONFIG["netbox_nso_plugin"]["adapter_token"] = "intentionally-wrong-test-token"
        client.reset_config_cache()
        with pytest.raises(client.AdapterError) as exc_info:
            client.list_devices()
        assert exc_info.value.code == "unauthorized"


@contextmanager
def _devices(client, count):
    """Link *count* throwaway adapter devices and retire them afterwards (#1930 link API)."""
    tag = uuid4().hex[:8]
    base = int(uuid4().int % 1_000_000) + 1_000_000
    # Fences outlive their devices, so every run takes sequences above every earlier run's.
    seq = time.time_ns()
    made = []
    try:
        for index in range(count):
            netbox_device_id = base + index
            body = {
                "management_key": netbox_device_id,
                "identity": {"nso_instance": "contract", "nso_device_name": f"contract-{tag}-{index}"},
                "expected_device_id": None,
                "control": {
                    "attributes": [],
                    "auto_apply": False,
                    "sync_before_apply": True,
                    "primary_ip": None,
                    "oob_ip": None,
                },
            }
            linked = client.link_device(netbox_device_id, body, link_seq=seq + index)
            made.append((netbox_device_id, linked))
            _CONTROL_LINK_SEQ[linked["device_id"]] = linked["control_link_seq"]
            # The Apply preflight refuses a device with a queued or running job, so every test starts settled.
            _LINK_SYNC_JOB[linked["device_id"]] = _wait_for_job(
                client, linked["sync_job_id"], f"the sync job of the link of adapter device {linked['device_id']}"
            )
        yield [linked["device_id"] for _netbox_device_id, linked in made]
    finally:
        for index, (netbox_device_id, linked) in enumerate(made):
            _CONTROL_LINK_SEQ.pop(linked["device_id"], None)
            _LINK_SYNC_JOB.pop(linked["device_id"], None)
            retirement = {
                "retirement_id": netbox_device_id,
                "management_key": netbox_device_id,
                "expected_keys": [{"kind": "management", "management_key": netbox_device_id}],
            }
            with suppress(client.AdapterError):
                client.unlink_device(netbox_device_id, retirement, link_seq=seq + count + index)


def _settle(client, device_id, *, previously=0):
    """Run one real device action to its terminal state and return the finished job.

    The instance the contract adapter is configured with points at a closed port, so the
    job fails — which is what this needs. A failure is a terminal write down the same
    ``terminalize`` path a success takes, so it allocates a real settlement sequence.
    """
    client.trigger_sync(device_id)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        jobs, _ = client.get_settlement_feed(device_id, after_settle_seq=previously, limit=10)
        if jobs:
            return jobs[0]
        time.sleep(0.5)
    raise AssertionError(f"no terminal job for adapter device {device_id} within 60s")


def test_a_timos_metric_edit_creates_no_pending_clear():
    """P1.3's owed adapter half, joined: the plugin's own client pushes, the real store answers.

    Nokia's default preference 5 used to be suppressed on the plugin's wire, so an operator
    edit 3 → 5 arrived as an *omission* — which the adapter reads NED-agnostically as "clear
    this leaf", recording a clear and owing the device a networked retract for a value it
    already had. The plugin now always sends the metric.

    The fingerprint is the evidence available over the contract, and it is the adapter's
    own: a SHA-256 over the exact wire entry the **stored** row renders. Equal to a device
    that was pushed 5 once means the edited device's store really ends holding 5. The
    ``pending_clear`` column itself has no wire form, so the carrier half of this pin is
    asserted where the column can be read —
    ``nso-adapter/tests/api/test_static_route_pending_clear.py::test_p1_3_a_timos_metric_edit_records_no_clear_and_no_removal``.
    """
    with _live_client() as client, _devices(client, 4) as ids:
        edited, cleared, control_five, control_three = ids

        _put_static_routes(client, 1, edited, [_entry(41, 101, metric=3)])
        _put_static_routes(client, 2, edited, [_entry(41, 102, metric=5)])  # the 3 → 5 edit

        _put_static_routes(client, 3, cleared, [_entry(41, 201, metric=3)])
        _put_static_routes(client, 4, cleared, [_entry(41, 202, metric=None)])  # the old wire

        _put_static_routes(client, 5, control_five, [_entry(41, 301, metric=5)])
        _put_static_routes(client, 6, control_three, [_entry(41, 401, metric=3)])

        def fingerprint(device_id):
            routes = client.get_static_route_intent(device_id)["routes"]
            assert [row["route_id"] for row in routes] == [41], routes
            return routes[0]["fingerprint"]

        five, three = fingerprint(control_five), fingerprint(control_three)
        assert five != three, "the fingerprint does not move with the metric, so it proves nothing"

        assert fingerprint(edited) == five, "the store did not end holding 5"
        assert fingerprint(cleared) not in (five, three), "an omitted metric was not read as a clear"

        # And the edit owes the device nothing: no removal job carries a retract for it.
        assert [job for job in client.list_jobs(edited) if job["type"] == "removal"] == []


def test_an_identity_edit_is_a_replacement_not_a_delete_plus_insert():
    """The adapter half of the identity edit: the pk decides, so A→B updates one row.

    The plugin names every route by its NetBox pk. That is what lets the store tell a
    *replacement* from an unrelated delete plus insert — and getting it wrong is not a
    cosmetic difference: a delete writes a tombstone and queues a networked removal that
    retracts the route from the device, moments before the insert puts it back.

    Only the pk half is expressible here. Whether the successful apply then advances the
    row's ``deployed_key`` needs a device write, which needs the RESTCONF boundary
    OQ-R3-4 left to the R5 live gate.
    """
    with _live_client() as client, _devices(client, 1) as (device_id,):
        _put_static_routes(client, 7, device_id, [_entry(41, 101, prefix="10.9.0.0/16")])
        _put_static_routes(client, 8, device_id, [_entry(41, 102, prefix="10.9.0.0/24")])  # A → B

        routes = client.get_static_route_intent(device_id)["routes"]
        assert [row["route_id"] for row in routes] == [41], f"the edit did not land on one row: {routes}"
        assert routes[0]["generation"] == 102
        assert [job for job in client.list_jobs(device_id) if job["type"] == "removal"] == [], (
            "the identity edit read as a delete plus an insert and queued a retract"
        )


def test_the_ordered_settlement_feed_contract():
    """S3's feed, over the real socket: the client's own parameters, validation and header.

    The in-suite settlement pins run against a double, so the shape of the request the
    plugin builds and the shape of the answer it parses are only ever checked against each
    other there. This is the one place both sides are real, and the rows are real terminal
    jobs the adapter sequenced itself.
    """
    with _live_client() as client, _devices(client, 1) as (device_id,):
        # The link admits a sync job of its own, so the cursor starts after it.
        base = _LINK_SYNC_JOB[device_id]["settle_seq"]
        assert isinstance(base, int), _LINK_SYNC_JOB[device_id]
        first = _settle(client, device_id, previously=base)
        second = _settle(client, device_id, previously=first["settle_seq"])

        page, incarnation = client.get_settlement_feed(device_id, after_settle_seq=base, limit=100)
        assert incarnation, "the cursor epoch cannot be compared without X-Store-Incarnation"
        assert [job["id"] for job in page] == [first["id"], second["id"]], "the feed is not in commit order"
        assert all(isinstance(job["settle_seq"], int) for job in page), page
        assert first["settle_seq"] < second["settle_seq"]

        # The cursor is a cursor: past the first row, only the second is served.
        after_first, _ = client.get_settlement_feed(device_id, after_settle_seq=first["settle_seq"], limit=100)
        assert [job["id"] for job in after_first] == [second["id"]]

        # The header must be on an EMPTY page too — that is exactly the stale-cursor state.
        past_the_end, still_carried = client.get_settlement_feed(device_id, after_settle_seq=10**9, limit=1)
        assert past_the_end == []
        assert still_carried == incarnation

        with pytest.raises(client.AdapterError) as unscoped:
            client._request("GET", "/api/v1/jobs", params={"order": "asc"})
        assert unscoped.value.code == "validation_error"

        for bad_limit in (0, 5000):
            with pytest.raises(client.AdapterError) as rejected:
                client.get_settlement_feed(device_id, after_settle_seq=0, limit=bad_limit)
            assert rejected.value.code == "validation_error", f"limit={bad_limit} was clamped, not rejected"
