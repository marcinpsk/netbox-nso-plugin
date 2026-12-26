# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""O3.19: join plugin emission to adapter marking and removal execution."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from copy import deepcopy
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests
from django.conf import settings
from django.db import connection, transaction
from django.test import SimpleTestCase, TransactionTestCase, tag

from ._outbox_case import make_device, own_route, without_commit_drain
from ._settlement_adapter import LoopbackOnlySession
from .mixins import IntentPushResetMixin, _CascadeFlushMixin

_WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "test.yaml"


def _adapter_commit_from_workflow() -> str:
    """Read the joined adapter pin from the workflow that checks it out."""
    match = re.search(
        r"repository: marcinpsk/nso-adapter\s+ref: ([0-9a-f]{40})",
        _WORKFLOW.read_text(encoding="utf-8"),
    )
    if match is None:
        raise AssertionError(f"O3c adapter commit is missing or malformed in {_WORKFLOW}")
    return match.group(1)


_ADAPTER_RUNTIME_DIGEST = "4a1f70614dea7738a5780f6ed4d4e51538e4add8ccf6422aae9a33d0a8af8580"
_ADAPTER_ROOT = Path(
    os.environ.get("NSO_JOINED_ADAPTER_ROOT", Path(__file__).resolve().parents[2].parent / ".o3c-adapter")
)
_DSN_CREDENTIAL = re.compile(r"(?<=://)[^:/@\s]+:[^@/\s]+(?=@)")
_DEVICE_INTENT_ROOT = "device-intent:device-intent"
_DEVICE_INTENT_PATH = f"/restconf/data/{_DEVICE_INTENT_ROOT}"
_STATE_READ_PATH = "/restconf/data/network-state-export:device-state-read/run"
_NSO_DEVICE_PATH = "/restconf/data/tailf-ncs:devices/device="
_PROVISION_COMPLETE_PATH = "/api/plugins/nso/provision-complete/"
_TERMINAL_JOB_STATUSES = frozenset({"succeeded", "partial", "failed"})


def _wait_until(probe, message: str, *, timeout: float = 45):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = probe()
        if last:
            return last
        time.sleep(0.05)
    raise AssertionError(f"{message}; last observation: {last!r}")


def _free_loopback_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _adapter_database_name() -> str:
    # Per-run derivation: concurrent suites and xdist workers must never share the store.
    plugin_test_db = str(connection.settings_dict["NAME"])
    if not plugin_test_db.startswith("test_"):
        raise AssertionError(f"O3c refuses to derive an adapter database from {plugin_test_db!r}")
    name = f"{plugin_test_db}_adapter"
    # PostgreSQL truncates at NAMEDATALEN-1 with only a notice, which would silently map two
    # base names onto one store and let reset_database() drop a database another worker owns.
    if len(name.encode()) > 63:
        raise AssertionError(f"the derived adapter database {name!r} exceeds PostgreSQL's 63 bytes")
    return name


class _AdapterWireSession(LoopbackOnlySession):
    """Use a real requests transport, limited to one adapter listener."""

    allowed_port: int | None = None
    records: list[dict] = []
    lock = threading.Lock()
    #: When set, a request it matches fails before it leaves the plugin, as a dropped connection.
    refuse = None

    @classmethod
    def reset(cls, port: int) -> None:
        cls.allowed_port = port
        cls.refuse = None
        with cls.lock:
            cls.records = []

    @classmethod
    def snapshot(cls) -> list[dict]:
        """Return the wire records captured up to this point."""
        with cls.lock:
            return list(cls.records)

    def send(self, request, **kwargs):
        parsed = urlparse(request.url)
        if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.port != self.allowed_port:
            raise requests.exceptions.ConnectionError("adapter network blocked outside the O3c listener")
        body = request.body.decode() if isinstance(request.body, bytes) else request.body
        record = {
            "method": request.method,
            "url": request.url,
            "headers": dict(request.headers),
            "body": json.loads(body) if body else None,
            "status": None,
        }
        with self.lock:
            self.records.append(record)
        refuse = type(self).refuse  # read through the class: a function stored there must not bind to self
        if refuse is not None and refuse(record):
            raise requests.exceptions.ConnectionError("the joined test dropped this request before the adapter")
        response = super().send(request, **kwargs)
        record["status"] = response.status_code
        return response


class _RestconfState:
    """Stateful device-intent service and device views at the NSO boundary."""

    def __init__(self):
        self.lock = threading.Lock()
        self.service: dict[str, dict] = {}
        self.device: dict[str, list[dict]] = {}
        self.calls: list[dict] = []
        self.held_device: str | None = None
        self.removal_read_started = threading.Event()
        self.allow_removal = threading.Event()
        self.nso_devices: set[str] = set()
        self.plugin_callbacks: list[tuple[str, dict]] = []
        self.unavailable_reads: set[str] = set()
        self.refused_svi_devices: set[str] = set()

    @staticmethod
    def key(entry: dict) -> tuple[str, str, str]:
        return (entry.get("vrf") or "", entry.get("prefix") or "", entry.get("next-hop") or "")

    def hold_removal_for(self, device_name: str) -> None:
        self.held_device = device_name
        self.removal_read_started.clear()
        self.allow_removal.clear()

    def service_document(self, device_name: str) -> dict | None:
        with self.lock:
            entry = deepcopy(self.service.get(device_name))
        return {_DEVICE_INTENT_ROOT: [entry]} if entry is not None else None

    def write(self, device_name: str, document: dict, *, dry_run: bool, no_networking: bool, query: str) -> None:
        routes = document.get("static-route", {}).get("route", [])
        record = {
            "method": "PUT",
            "device": device_name,
            "document": deepcopy(document),
            "dry_run": dry_run,
            "query": query,
        }
        with self.lock:
            self.calls.append(record)
            if dry_run:
                return
            previous = self.service.get(device_name, {})
            owned = {self.key(route) for route in previous.get("static-route", {}).get("route", [])}
            replacement = {self.key(route) for route in routes}
            if not no_networking:
                by_key = {
                    self.key(route): dict(route)
                    for route in self.device.get(device_name, [])
                    if self.key(route) not in owned - replacement
                }
                for route in routes:
                    by_key[self.key(route)] = dict(route)
                self.device[device_name] = list(by_key.values())
            self.service[device_name] = deepcopy(document)

    def device_section(self, device_name: str) -> dict:
        with self.lock:
            routes = [dict(route) for route in self.device.get(device_name, [])]
        manifest = json.loads((_ADAPTER_ROOT / "nso_adapter/nso/collection_manifest.json").read_text(encoding="utf-8"))
        collections = manifest["families"]["static-route"]["collections"]
        return {"status": "ok", "route": routes, manifest["marker"]: list(collections)}

    def plugin_callback_bodies(self, path: str) -> list[dict]:
        with self.lock:
            return [dict(body) for callback_path, body in self.plugin_callbacks if callback_path == path]

    def retractions(self, device_name: str) -> list[dict]:
        with self.lock:
            return [
                dict(call)
                for call in self.calls
                if call["device"] == device_name and call["method"] == "PUT" and not call["dry_run"]
            ]


class _RestconfHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Send headers and body at once: Nagle plus delayed ACK adds about 40 ms to each keep-alive response.
    disable_nagle_algorithm = True

    @property
    def state(self) -> _RestconfState:
        return self.server.state

    def log_message(self, *args):
        pass

    def _json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/yang-data+json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    @staticmethod
    def _service_device(path: str) -> str | None:
        if not path.startswith(f"{_DEVICE_INTENT_PATH}="):
            return None
        encoded_name = path.removeprefix(f"{_DEVICE_INTENT_PATH}=")
        return unquote(encoded_name) if encoded_name and "/" not in encoded_name else None

    @staticmethod
    def _nso_device(path: str) -> tuple[str, str] | None:
        """Split an NSO device-node path into (device name, action suffix)."""
        if not path.startswith(_NSO_DEVICE_PATH):
            return None
        name, _, action = path.removeprefix(_NSO_DEVICE_PATH).partition("/")
        return unquote(name), action

    def _nso_device_node(self, method: str) -> bool:
        """Serve the onboarding surface of one NSO device node; False when not addressed."""
        node = self._nso_device(urlparse(self.path).path)
        if node is None:
            return False
        name, action = node
        if method in ("PUT", "PATCH", "POST"):
            self._json_body()
        with self.state.lock:
            if method == "PUT" and not action:
                self.state.nso_devices.add(name)
            known = name in self.state.nso_devices
        if not known:
            self._send_json(404, {"errors": "unknown device"})
        elif method == "GET" and not action:
            self._send_json(200, {"tailf-ncs:device": [{"name": name}]})
        elif method == "POST" and action == "ssh/fetch-host-keys":
            self._send_json(200, {"tailf-ncs:output": {"result": "updated", "fingerprint": [{"value": "o3c"}]}})
        elif method == "POST" and action == "sync-from":
            self._send_json(200, {"tailf-ncs:output": {"result": True}})
        elif method in ("PUT", "PATCH") and not action:
            self._send_empty(204)
        else:
            self._send_json(404, {"errors": "unsupported device operation"})
        return True

    def do_GET(self):  # noqa: N802
        if self._nso_device_node("GET"):
            return
        parsed = urlparse(self.path)
        device_name = self._service_device(parsed.path)
        if device_name is None:
            self._send_json(404, {"errors": "unsupported test surface"})
            return
        if device_name == self.state.held_device and not self.state.allow_removal.is_set():
            self.state.removal_read_started.set()
            self.state.allow_removal.wait(45)
        if device_name in self.state.unavailable_reads:
            self._send_json(503, {"errors": "service unavailable"})
            return
        document = self.state.service_document(device_name)
        if document is None:
            self._send_json(404, {"errors": "unknown service instance"})
        else:
            self._send_json(200, document)

    def _write_service(self) -> None:
        parsed = urlparse(self.path)
        device_name = self._service_device(parsed.path)
        if device_name is None:
            self._send_json(404, {"errors": "unsupported test surface"})
            return
        body = self._json_body()
        entries = body.get(_DEVICE_INTENT_ROOT)
        if (
            not isinstance(entries, list)
            or len(entries) != 1
            or not isinstance(entries[0], dict)
            or entries[0].get("device") != device_name
        ):
            self._send_json(400, {"errors": "invalid device-intent document"})
            return
        query = parse_qs(parsed.query, keep_blank_values=True)
        dry_run = "dry-run" in query
        if not dry_run and device_name in self.state.refused_svi_devices:
            from netbox_nso_plugin.refusal_protocol import refusal, render_refusals, row_ref

            name = entries[0]["svi"]["interface"][0]["interface-name"]
            record = refusal("svi", row_ref("svi", "svi.interface", (("interface", (name,)),)), "parent-absent")
            self._send_json(
                500,
                {
                    "ietf-restconf:errors": {
                        "error": [
                            {
                                "error-type": "application",
                                "error-tag": "operation-failed",
                                "error-message": render_refusals((record,)),
                            }
                        ]
                    }
                },
            )
            return
        self.state.write(
            device_name,
            entries[0],
            dry_run=dry_run,
            no_networking="no-networking" in query,
            query=parsed.query,
        )
        if dry_run:
            result = (
                {"cli": {"local-node": {"data": ""}}}
                if query["dry-run"] == ["cli"]
                else {"native": {"device": [{"name": device_name, "data": ""}]}}
            )
            self._send_json(200, {"dry-run-result": result})
            return
        self._send_empty(204)

    def do_PUT(self):  # noqa: N802
        if not self._nso_device_node("PUT"):
            self._write_service()

    def do_PATCH(self):  # noqa: N802
        if not self._nso_device_node("PATCH"):
            self._send_json(404, {"errors": "unsupported test surface"})

    def do_DELETE(self):  # noqa: N802
        self._send_json(404, {"errors": "unsupported test surface"})

    def do_OPTIONS(self):  # noqa: N802
        self._send_json(404, {"errors": "unsupported test surface"})

    def do_HEAD(self):  # noqa: N802
        self._send_empty(404)

    def do_POST(self):  # noqa: N802
        if self._nso_device_node("POST"):
            return
        parsed = urlparse(self.path)
        if parsed.path == _STATE_READ_PATH:
            body = self._json_body()
            action_input = body.get("network-state-export:input") or {}
            device_name = action_input["device"]
            sections = {
                family: (
                    self.state.device_section(device_name) if family == "static-route" else {"status": "unsupported"}
                )
                for family in action_input.get("family") or []
            }
            self._send_json(
                200,
                {
                    "network-state-export:output": {
                        "atomic": True,
                        "device-name": device_name,
                        "last-updated": "2026-08-13T00:00:00Z",
                        **sections,
                    }
                },
            )
            return
        if parsed.path == _PROVISION_COMPLETE_PATH:
            body = self._json_body()
            with self.state.lock:
                self.state.plugin_callbacks.append((parsed.path, body))
            self._send_empty(204)
            return
        self._json_body()
        self._send_json(404, {"errors": "unsupported test surface"})


class _O3CEnvironment:
    """Own the adapter process, its isolated store, and the RESTCONF fake."""

    def __init__(self):
        self.adapter_port = 0
        self.db_name = _adapter_database_name()
        self.serving = False
        self.restconf = _RestconfState()
        self.restconf_server = ThreadingHTTPServer(("127.0.0.1", 0), _RestconfHandler)
        self.restconf_server.daemon_threads = True
        self.restconf_server.state = self.restconf
        self.restconf_thread = threading.Thread(target=self.restconf_server.serve_forever, daemon=True)
        self.tempdir = tempfile.TemporaryDirectory(prefix="nso-o3c-")
        self.process: subprocess.Popen | None = None
        self.log_handle = None

    @property
    def adapter_url(self) -> str:
        return f"http://127.0.0.1:{self.adapter_port}"

    @property
    def restconf_url(self) -> str:
        host, port = self.restconf_server.server_address[:2]
        return f"http://{host}:{port}"

    @staticmethod
    def _database_settings() -> dict:
        return settings.DATABASES["default"]

    @staticmethod
    def _runtime_digest() -> str:
        files = [
            # Every package file: the runtime also reads data files such as collection_manifest.json.
            *(
                path
                for path in (_ADAPTER_ROOT / "nso_adapter").rglob("*")
                if path.is_file() and path.suffix != ".pyc" and "__pycache__" not in path.parts
            ),
            *(_ADAPTER_ROOT / "alembic").rglob("*.py"),
            *(
                _ADAPTER_ROOT / name
                for name in ("scripts/docker-entrypoint.sh", "alembic.ini", "pyproject.toml", "uv.lock")
            ),
        ]
        manifest = []
        for path in sorted(files, key=lambda item: item.relative_to(_ADAPTER_ROOT).as_posix()):
            relative = path.relative_to(_ADAPTER_ROOT).as_posix()
            if not path.is_file():
                raise AssertionError(f"O3c adapter checkout is missing {relative}")
            manifest.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {relative}\n")
        return hashlib.sha256("".join(manifest).encode()).hexdigest()

    def _database_url(self) -> str:
        configured = self._database_settings()
        required = {name: configured.get(name) for name in ("HOST", "USER", "PASSWORD")}
        missing = [name for name, value in required.items() if value in (None, "")]
        if missing:
            raise AssertionError(f"O3c adapter database settings are missing: {', '.join(missing)}")
        port = configured.get("PORT")
        if port in (None, ""):
            with connection.cursor() as cursor:
                cursor.execute("SELECT inet_server_port()")
                port = cursor.fetchone()[0]
        user = quote(str(required["USER"]), safe="")
        password = quote(str(required["PASSWORD"]), safe="")
        host = str(required["HOST"])
        return f"postgresql+asyncpg://{user}:{password}@{host}:{port}/{self.db_name}"

    def reset_database(self) -> None:
        quoted = connection.ops.quote_name(self.db_name)
        with connection.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS {quoted} WITH (FORCE)")
            cursor.execute(f"CREATE DATABASE {quoted}")

    def drop_database(self) -> None:
        quoted = connection.ops.quote_name(self.db_name)
        with connection.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS {quoted} WITH (FORCE)")

    def query_store(self, statement: str, params=()) -> list[tuple]:
        connect_params = connection.get_connection_params()
        connect_params["dbname"] = self.db_name
        store_connection = connection.Database.connect(**connect_params)
        try:
            with store_connection.cursor() as cursor:
                cursor.execute(statement, params)
                return list(cursor.fetchall())
        finally:
            store_connection.close()

    def _write_config(self) -> tuple[Path, str]:
        token = "o3c-adapter-token"
        config_path = Path(self.tempdir.name) / "config.yaml"
        config_path.write_text(
            "\n".join(
                (
                    "secrets:",
                    "  provider: local",
                    "nso_instances:",
                    "  - name: o3c-pin",
                    f"    base_url: {json.dumps(self.restconf_url)}",
                    '    username_ref: "O3C_NSO_USERNAME"',
                    '    password_ref: "O3C_NSO_PASSWORD"',
                    "netbox:",
                    f"  base_url: {json.dumps(self.restconf_url)}",
                    '  api_token_ref: "O3C_NETBOX_TOKEN"',
                    "api:",
                    '  adapter_token_ref: "O3C_ADAPTER_TOKEN"',
                    'diagnostic_key_ref: "O3C_DIAGNOSTIC_KEY"',
                    f"database_url: {json.dumps(self._database_url())}",
                    "log_level: WARNING",
                    "log_format: console",
                    "scheduler:",
                    "  enable_nso_streams: false",
                    "  orphan_reap_interval: 0",
                    "  static_route_reclaim_interval: 0",
                    "  worker_concurrency: 1",
                    "",
                )
            ),
            encoding="utf-8",
        )
        return config_path, token

    def start(self) -> None:
        if not _ADAPTER_ROOT.is_dir():
            raise AssertionError(f"O3c adapter worktree is missing at {_ADAPTER_ROOT}")
        digest = self._runtime_digest()
        if digest != _ADAPTER_RUNTIME_DIGEST:
            expected_commit = _adapter_commit_from_workflow()
            raise AssertionError(
                f"O3c requires adapter {expected_commit}; runtime digest is {digest}, "
                f"expected {_ADAPTER_RUNTIME_DIGEST}"
            )
        uv = shutil.which("uv")
        if uv is None:
            raise AssertionError("O3c requires uv inside the NetBox devcontainer")
        self.reset_database()
        self.restconf_thread.start()
        self.serving = True
        config_path, token = self._write_config()
        environment = {
            **os.environ,
            "CONFIG_FILE": str(config_path),
            "DATABASE_URL": self._database_url(),
            "O3C_ADAPTER_TOKEN": token,
            "O3C_DIAGNOSTIC_KEY": "o3c-diagnostic-key",
            "O3C_NETBOX_TOKEN": "o3c-netbox-token",
            "O3C_NSO_USERNAME": "o3c-user",
            "O3C_NSO_PASSWORD": "o3c-password",
            "NO_PROXY": "127.0.0.1",
            "no_proxy": "127.0.0.1",
        }
        log_path = Path(self.tempdir.name) / "adapter.log"
        self.log_handle = log_path.open("w+b")
        self.adapter_port = _free_loopback_port()
        self.process = subprocess.Popen(
            [
                uv,
                "run",
                "--system-certs",
                "--frozen",
                "--",
                "scripts/docker-entrypoint.sh",
                "uvicorn",
                "nso_adapter.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.adapter_port),
            ],
            cwd=_ADAPTER_ROOT,
            env=environment,
            stdout=self.log_handle,
            stderr=subprocess.STDOUT,
        )
        self._wait_ready(log_path)

    def _wait_ready(self, log_path: Path) -> None:
        def ready():
            if self.process.poll() is not None:
                raise AssertionError(f"O3c adapter exited during startup:\n{self.log_text(log_path)}")
            try:
                client = HTTPConnection("127.0.0.1", self.adapter_port, timeout=1)
                client.request("GET", "/healthz")
                response = client.getresponse()
                response.read()
                client.close()
                return response.status == 200
            except OSError:
                return False

        try:
            _wait_until(ready, "O3c adapter did not become ready", timeout=180)
        except AssertionError as exc:
            raise AssertionError(f"{exc}\nAdapter output:\n{self.log_text(log_path)}") from exc

    def log_text(self, path: Path | None = None) -> str:
        if self.log_handle is not None:
            self.log_handle.flush()
        log_path = path or Path(self.tempdir.name) / "adapter.log"
        if not log_path.exists():
            return ""
        # The adapter runs against the store DSN, and a connection failure both logs it
        # and calls this method, whose output rides into assertion messages. Redact before
        # truncating: a cut inside the DSN drops the ``://`` the lookbehind matches on.
        text = _DSN_CREDENTIAL.sub("***:***", log_path.read_text(encoding="utf-8", errors="replace"))
        return text[-12000:]

    def stop(self) -> None:
        self.restconf.allow_removal.set()
        # Independent releases, in order: one that raises must not strand the socket, the
        # database or the temp directory for every later attempt. `setUpClass` calls this on
        # the preflight-failure path, where a stuck adapter is exactly what is expected.
        # The first failure is re-raised at the end.
        failure: BaseException | None = None
        for release in (
            self._stop_process,
            self._close_log,
            self._shutdown_restconf,
            self.restconf_server.server_close,
            self._join_restconf_thread,
            self.drop_database,
            self.tempdir.cleanup,
        ):
            try:
                release()
            except BaseException as exc:  # noqa: BLE001 - every release still has to run
                failure = failure or exc
        if failure is not None:
            raise failure

    def _stop_process(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)

    def _close_log(self) -> None:
        if self.log_handle is not None:
            self.log_handle.close()
            self.log_handle = None

    def _shutdown_restconf(self) -> None:
        if self.serving:
            self.restconf_server.shutdown()

    def _join_restconf_thread(self) -> None:
        if self.restconf_thread.is_alive():
            self.restconf_thread.join(timeout=10)


@tag("o3c", "cross_repository")
class TestO3CJoinedCrossRepositoryPin(_CascadeFlushMixin, IntentPushResetMixin, TransactionTestCase):
    """Run one joined edit through the plugin and pinned adapter processes."""

    @classmethod
    def setUpClass(cls):
        if not _ADAPTER_ROOT.is_dir():
            raise unittest.SkipTest(f"O3c adapter worktree is missing at {_ADAPTER_ROOT}")
        super().setUpClass()
        cls.environment = _O3CEnvironment()
        try:
            cls.environment.start()
        except BaseException as start_error:
            cleanup_failures = []
            for label, cleanup in (
                ("O3C environment cleanup", cls.environment.stop),
                ("Django class teardown", super().tearDownClass),
                ("Django class cleanups", cls.doClassCleanups),
            ):
                try:
                    cleanup()
                except Exception as cleanup_error:  # noqa: BLE001 - preserve the primary setup failure
                    cleanup_failures.append(f"{label} failed with {type(cleanup_error).__name__}")
                if label == "Django class cleanups":
                    for exception_type, _exception, _traceback in cls.tearDown_exceptions:
                        cleanup_failures.append(f"{label} failed with {exception_type.__name__}")
            for failure in cleanup_failures:
                start_error.add_note(failure)
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            cls.environment.stop()
        finally:
            super().tearDownClass()

    def setUp(self):
        super().setUp()
        from netbox_nso_plugin import adapter_client

        self.adapter_config = {
            "url": self.environment.adapter_url,
            "token": "o3c-adapter-token",
            "verify_tls": True,
            "ca_cert_path": None,
            "timeout": 30,
        }
        _AdapterWireSession.reset(self.environment.adapter_port)
        session_patch = patch("netbox_nso_plugin.adapter_client.requests.Session", _AdapterWireSession)
        config_patch = patch("netbox_nso_plugin.adapter_client._resolve_config", return_value=self.adapter_config)
        session_patch.start()
        config_patch.start()
        self.addCleanup(config_patch.stop)
        self.addCleanup(session_patch.stop)
        adapter_client.reset_session()
        self.addCleanup(adapter_client.reset_session)
        self.addCleanup(self.environment.restconf.allow_removal.set)
        self.addCleanup(self.environment.restconf.unavailable_reads.clear)
        self.addCleanup(self.environment.restconf.refused_svi_devices.clear)

    def _run_link(self, management):
        """Run one real link attempt against the pinned adapter and require its recorded success."""
        from netbox_nso_plugin.link_runner import LinkResult, run_link

        run = run_link(management.pk, deadline=time.monotonic() + 60)
        assert (run.result, run.recorded) == (LinkResult.LINKED, True), run
        management.refresh_from_db()
        return management

    def _link(self, device, instance, name: str):
        from netbox_nso_plugin.models import NSODeviceManagement

        management = NSODeviceManagement.objects.create(
            device=device,
            nso_instance=instance,
            nso_device_name=name,
            manage_routing=True,
            manage_static=True,
            sync_before_apply=False,
        )
        return self._run_link(management)

    def _enable_auto_apply(self, management) -> None:
        from netbox_nso_plugin.models import NSODeviceManagement

        NSODeviceManagement.objects.filter(pk=management.pk).update(auto_apply=True, sync_before_apply=False)
        self._run_link(management)

    def _terminal_job(self, adapter_device_id: int, job_type: str, *, after_id: int = 0):
        from netbox_nso_plugin import adapter_client

        jobs = adapter_client.list_jobs(adapter_device_id)
        matches = [job for job in jobs if job.get("type") == job_type and job["id"] > after_id]
        terminal = [job for job in matches if job.get("status") in _TERMINAL_JOB_STATUSES]
        return terminal[0] if terminal else None

    def test_pinned_adapter_validates_a_plugin_rendered_candidate(self):
        from ipam.models import VLAN, VLANGroup

        from netbox_nso_plugin import adapter_client, delivery
        from netbox_nso_plugin.apply_preflight import admits_intend, validate_candidate_preflight
        from netbox_nso_plugin.candidate_render import CandidateBatch
        from netbox_nso_plugin.models import NSOInstance, NSOVLANState
        from netbox_nso_plugin.ownership_grants import OwnershipGrant
        from netbox_nso_plugin.vlan_reconciler import rescope_vlan

        from ._candidate_render_case import ACCEPTED_AT
        from ._ownership_case import acquire_overlay

        instance = NSOInstance.objects.create(name="o3c-candidate", adapter_instance_id="o3c-pin")
        management = self._link(make_device("candidate-pin"), instance, "candidate-pin")
        group = VLANGroup.objects.create(name="Candidate survivor", slug="candidate-survivor")
        with without_commit_drain():
            source = acquire_overlay(
                NSOVLANState,
                management=management,
                vlan=VLAN.objects.create(vid=100, name="RETAINED"),
                status="in_sync",
                accepted_at=ACCEPTED_AT,
            )
            survivor = NSOVLANState.objects.create(
                management=management,
                vlan=VLAN.objects.create(group=group, vid=100, name="RETAINED"),
                status="imported",
            )
            rescope_vlan(source, group, grant=OwnershipGrant("operator_edit"))
        survivor.refresh_from_db()
        assert survivor.accepted_at == ACCEPTED_AT
        row = NSOVLANState(
            management=management,
            vlan=VLAN.objects.create(vid=101, name="candidate-vlan"),
            status="accepted",
            accepted_at=ACCEPTED_AT,
        )
        _wait_until(
            lambda: all(
                job["status"] in _TERMINAL_JOB_STATUSES
                for job in adapter_client.list_jobs(management.adapter_device_id)
            ),
            "candidate fixture jobs did not finish",
        )
        rendered = delivery.render(
            "vlan", management.device_id, management.adapter_device_id, candidates=CandidateBatch((row,))
        )
        assert rendered.payload[0] == {"vlan_id": 100, "name": "RETAINED", "accepted_at": ACCEPTED_AT.isoformat()}
        candidates = {"vlan": json.loads(delivery.wire_body(rendered, rendered.payload))}
        result = adapter_client.apply_candidate_preflight(management.adapter_device_id, candidates)
        assert validate_candidate_preflight(result, candidates) == result
        assert set(result["streams"]) == {"vlan"}
        assert result["status"] == "ready", result
        assert len(result["candidate_identity"]) == len(result["plan_digest"]) == 64
        assert result["delivery_effect"] == {"promotes": False}
        assert admits_intend(result)

    def test_intend_acquires_a_native_vlan_and_delivers_after_commit_without_promotion(self):
        from django.contrib.auth import get_user_model
        from django.test.utils import CaptureQueriesContext
        from ipam.models import VLAN

        from netbox_nso_plugin import adapter_client
        from netbox_nso_plugin.intent_acquisition import confirm_intend, preview_intend
        from netbox_nso_plugin.models import (
            NSOInstance,
            NSOIntentOutboxEntry,
            NSOIntentOutboxState,
            NSOOwnershipManifest,
            NSOVLANState,
        )
        from netbox_nso_plugin.vlan_reconciler import _device_vlan_group

        instance = NSOInstance.objects.create(name="o3c-intend", adapter_instance_id="o3c-pin")
        management = self._link(make_device("intend-vlan"), instance, "intend-vlan")
        vlan = VLAN.objects.create(group=_device_vlan_group(management.device), vid=101, name="native-intend")
        user = get_user_model().objects.create_superuser(username="joined-intend-admin", password="test-password")
        selection = [{"scope": "vlan", "native_model": "ipam.vlan", "native_id": vlan.pk, "options": {}}]
        _wait_until(
            lambda: all(
                job["status"] in _TERMINAL_JOB_STATUSES
                for job in adapter_client.list_jobs(management.adapter_device_id)
            ),
            "Intend fixture jobs did not finish",
        )
        jobs_before = adapter_client.list_jobs(management.adapter_device_id)
        generations_before = adapter_client.list_device_generations(management.adapter_device_id)
        _AdapterWireSession.reset(self.environment.adapter_port)

        with CaptureQueriesContext(connection) as preview_queries:
            preview = preview_intend(management, user, selection)

        assert preview.status == "ready", preview
        assert preview.preflight["status"] == "ready", preview.preflight
        assert preview.preflight["delivery_effect"] == {"promotes": False}
        assert preview.confirmation
        assert not NSOVLANState.objects.filter(management=management, vlan=vlan).exists()
        assert not [
            query["sql"]
            for query in preview_queries
            if "netbox_nso_plugin_" in query["sql"]
            and re.match(r"\s*(?:INSERT INTO|UPDATE|DELETE FROM)\b", query["sql"], re.IGNORECASE)
        ]

        with transaction.atomic():
            confirmed = confirm_intend(management, user, preview.confirmation)

            assert confirmed.status == "acquired", confirmed
            owned = NSOVLANState.objects.get(management=management, vlan=vlan)
            assert owned.status == "accepted"
            assert owned.accepted_at is not None
            assert NSOOwnershipManifest.objects.filter(
                device_id=management.device_id,
                scope="vlan",
                native_model_label="ipam.vlan",
                native_id=vlan.pk,
                ownership_state="owned",
                grant_kind="intend",
            ).exists()
            assert NSOIntentOutboxEntry.objects.filter(
                device_id=management.device_id,
                scope="vlan",
                kind="ordinary",
                consumed_by_push_seq__isnull=True,
            ).exists()
            assert not [
                record
                for record in _AdapterWireSession.snapshot()
                if record["method"] == "PUT" and urlparse(record["url"]).path.endswith("/vlan-intent")
            ]

        [push] = [
            record
            for record in _AdapterWireSession.snapshot()
            if record["method"] == "PUT" and urlparse(record["url"]).path.endswith("/vlan-intent")
        ]
        assert push["headers"].get("X-Push-Seq")
        assert "store_only" not in parse_qs(urlparse(push["url"]).query)
        assert push["body"]["vlans"] == [
            {"vlan_id": 101, "name": "native-intend", "accepted_at": owned.accepted_at.isoformat()}
        ]
        assert self.environment.query_store(
            "SELECT vlan_id, name, accepted_at FROM vlan_intent WHERE device_id = %s ORDER BY vlan_id",
            [management.adapter_device_id],
        ) == [(101, "native-intend", owned.accepted_at)]
        assert not NSOIntentOutboxEntry.objects.filter(device_id=management.device_id, scope="vlan").exists()
        state = NSOIntentOutboxState.objects.get(device_id=management.device_id, scope="vlan")
        assert state.push_seq is None
        assert state.last_success_at is not None
        assert adapter_client.list_jobs(management.adapter_device_id) == jobs_before
        assert adapter_client.list_device_generations(management.adapter_device_id) == generations_before

    def test_intend_refuses_a_retained_vlan_scalar_clear_without_plugin_writes(self):
        from django.contrib.auth import get_user_model
        from django.test.utils import CaptureQueriesContext
        from ipam.models import VLAN

        from netbox_nso_plugin import adapter_client, drain
        from netbox_nso_plugin.intent_acquisition import preview_intend
        from netbox_nso_plugin.models import NSOInstance, NSOVLANState
        from netbox_nso_plugin.vlan_reconciler import _device_vlan_group, save_vlan_content

        from ._ownership_case import acquire_overlay

        instance = NSOInstance.objects.create(name="o3c-intend-clear", adapter_instance_id="o3c-pin")
        management = self._link(make_device("intend-clear"), instance, "intend-clear")
        group = _device_vlan_group(management.device)
        retained = VLAN.objects.create(group=group, vid=100, name="RETAINED")
        acquire_overlay(NSOVLANState, management=management, vlan=retained, status="accepted")
        assert drain.drain_key(management.device_id, "vlan", chain=0) == drain.SUCCEEDED
        assert self.environment.query_store(
            "SELECT vlan_id, name FROM vlan_intent WHERE device_id = %s ORDER BY vlan_id",
            [management.adapter_device_id],
        ) == [(100, "RETAINED")]
        with without_commit_drain():
            retained.name = ""
            save_vlan_content(retained, update_fields=("name",))
        candidate = VLAN.objects.create(group=group, vid=101, name="new-native")
        user = get_user_model().objects.create_superuser(username="joined-intend-clear", password="test-password")
        selection = [{"scope": "vlan", "native_model": "ipam.vlan", "native_id": candidate.pk, "options": {}}]
        _wait_until(
            lambda: all(
                job["status"] in _TERMINAL_JOB_STATUSES
                for job in adapter_client.list_jobs(management.adapter_device_id)
            ),
            "Intend clear fixture jobs did not finish",
        )
        jobs_before = adapter_client.list_jobs(management.adapter_device_id)
        generations_before = adapter_client.list_device_generations(management.adapter_device_id)
        _AdapterWireSession.reset(self.environment.adapter_port)

        with CaptureQueriesContext(connection) as preview_queries:
            preview = preview_intend(management, user, selection)

        assert preview.status == "refused", preview
        assert preview.confirmation is None
        assert preview.preflight["status"] == "ready", preview.preflight
        assert preview.preflight["delivery_effect"]["promotes"] is True
        assert {"stream": "vlan", "kind": "removal"} in preview.preflight["delivery_effect"]["effects"]
        assert "vlan" in preview.message and "removal" in preview.message
        assert not [
            query["sql"]
            for query in preview_queries
            if "netbox_nso_plugin_" in query["sql"]
            and re.match(r"\s*(?:INSERT INTO|UPDATE|DELETE FROM)\b", query["sql"], re.IGNORECASE)
        ]
        assert not NSOVLANState.objects.filter(management=management, vlan=candidate).exists()
        [preflight] = [
            record
            for record in _AdapterWireSession.snapshot()
            if record["method"] == "POST" and urlparse(record["url"]).path.endswith("/apply-preflight")
        ]
        assert [item["name"] for item in preflight["body"]["candidates"]["vlan"]["vlans"]] == ["", "new-native"]
        assert not [record for record in _AdapterWireSession.snapshot() if record["method"] == "PUT"]
        assert self.environment.query_store(
            "SELECT vlan_id, name FROM vlan_intent WHERE device_id = %s ORDER BY vlan_id",
            [management.adapter_device_id],
        ) == [(100, "RETAINED")]
        assert adapter_client.list_jobs(management.adapter_device_id) == jobs_before
        assert adapter_client.list_device_generations(management.adapter_device_id) == generations_before

    def test_pinned_adapter_exposes_the_paginated_generation_listing(self):
        from netbox_nso_plugin import adapter_client
        from netbox_nso_plugin.models import NSOInstance

        instance = NSOInstance.objects.create(name="o3c-pin", adapter_instance_id="o3c-pin")
        management = self._link(make_device("generation-pin"), instance, "generation-pin")
        _AdapterWireSession.reset(self.environment.adapter_port)

        assert adapter_client.list_device_generations(management.adapter_device_id) == []

        [request] = _AdapterWireSession.snapshot()
        parsed = urlparse(request["url"])
        assert parsed.path == f"/api/v1/devices/{management.adapter_device_id}/generations"
        assert parse_qs(parsed.query) == {"limit": ["500"]}

    def test_pinned_adapter_serves_the_settlement_observation_reader(self):
        from uuid import uuid4

        from netbox_nso_plugin import adapter_client
        from netbox_nso_plugin.models import NSOInstance

        instance = NSOInstance.objects.create(name="o3c-pin", adapter_instance_id="o3c-pin")
        management = self._link(make_device("observation-pin"), instance, "observation-pin")
        unknown = uuid4()
        _AdapterWireSession.reset(self.environment.adapter_port)

        observation = adapter_client.get_settlement_observation(
            management.adapter_device_id, job_id=2**31 - 1, after_settle_seq=0, apply_attempt_ids=[unknown, unknown]
        )

        assert observation["job"] is None
        assert observation["absent"]["job_id"] == 2**31 - 1
        assert observation["absent"]["apply_attempt_ids"] == [str(unknown)]
        assert observation["device"]["device_id"] == management.adapter_device_id
        assert observation["deployment"]["unknown_apply_attempt_ids"] == [str(unknown)]
        [request] = _AdapterWireSession.snapshot()
        assert urlparse(request["url"]).path == (
            f"/api/v1/devices/{management.adapter_device_id}/settlement-observation"
        )
        assert request["body"] == {"job_id": 2**31 - 1, "after_settle_seq": 0, "apply_attempt_ids": [str(unknown)]}

    def test_a_plugin_onboard_completes_through_the_pinned_provision_attempt_contract(self):
        from uuid import uuid4

        from netbox_nso_plugin import adapter_client
        from netbox_nso_plugin.adapter_client import AdapterError
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance, NSOProvisionTombstone
        from netbox_nso_plugin.onboarding import onboard_candidate
        from netbox_nso_plugin.provision_lifecycle import sweep_provision_tombstones, validate_provision_evidence

        from .test_onboarding import _device

        instance = NSOInstance.objects.create(name="o3c-pin", adapter_instance_id="o3c-pin")
        device = _device("o3c-provisioned", ip="198.18.9.1/32")

        onboarded = onboard_candidate(device, instance, ned_id="cisco-ios-cli-6.114:cisco-ios-cli-6.114")

        assert onboarded["ok"], onboarded
        tombstone = NSOProvisionTombstone.objects.get(netbox_device_id=device.pk)
        attempt_id = tombstone.provision_attempt_id
        [admission] = [
            record for record in _AdapterWireSession.snapshot() if urlparse(record["url"]).path.endswith("/provision")
        ]
        assert admission["body"]["provision_attempt_id"] == str(attempt_id)

        def terminal_attempt():
            evidence = adapter_client.get_provision_attempt(attempt_id)
            return evidence if evidence["status"] in {"succeeded", "failed"} else None

        evidence = _wait_until(terminal_attempt, "the real adapter provision attempt did not finish")
        validate_provision_evidence(evidence, terminal_required=True)
        assert evidence["status"] == "succeeded", evidence
        assert evidence["result"]["ok"] is True, evidence
        assert admission["body"]["netbox_device_id"] == device.pk
        assert admission["body"]["link_seq"] == tombstone.link_seq
        mapped = evidence["result"]["device_id"]
        assert type(mapped) is int and mapped > 0, evidence
        [listed] = [row for row in adapter_client.list_devices() if row["netbox_device_id"] == device.pk]
        assert listed["link_key"] == {"kind": "provision", "provision_attempt_id": str(attempt_id)}
        assert str(evidence["job_id"]) == tombstone.adapter_job_id == onboarded["job_id"]

        callback = _wait_until(
            lambda: self.environment.restconf.plugin_callback_bodies(_PROVISION_COMPLETE_PATH),
            "the real adapter never posted the provision-complete callback",
        )
        assert callback == [evidence], "the callback must carry the document the poll serves"
        validate_provision_evidence(callback[0], terminal_required=True)

        retry = adapter_client.provision_device(**tombstone.canonical_request)
        assert retry["job_id"] == onboarded["job_id"], "a retried attempt must not provision again"

        with self.assertRaises(AdapterError) as unknown:
            adapter_client.get_provision_attempt(uuid4())
        assert unknown.exception.status_code == 404, "the plugin age-out relies on a 404 for an unknown attempt"

        assert sweep_provision_tombstones(attempt_id) == (1, 1)
        tombstone.refresh_from_db()
        management = NSODeviceManagement.objects.get(device=device)
        assert tombstone.state == "closed"
        assert tombstone.terminal_evidence == evidence
        assert management.onboard_status == ""
        assert management.onboard_steps == evidence["result"]["steps"]
        assert management.link_owed
        self._run_link(management)
        assert management.adapter_device_id == mapped, "the first bind keeps the provisioned device"
        [listed] = [row for row in adapter_client.list_devices() if row["netbox_device_id"] == device.pk]
        assert listed["link_key"] == {"kind": "management", "management_key": management.pk}

        host, port = self.environment.restconf_server.server_address[:2]
        device_path = f"{_NSO_DEVICE_PATH}{quote(management.nso_device_name, safe='')}"
        for method, path in (
            ("GET", f"{device_path}/unsupported"),
            ("PATCH", f"{device_path}/sync-from"),
            ("POST", device_path),
            ("DELETE", device_path),
        ):
            client = HTTPConnection(host, port, timeout=5)
            try:
                client.request(method, path)
                response = client.getresponse()
                response.read()
                assert response.status == 404, (method, path, response.status)
            finally:
                client.close()

    def test_a_link_binds_retires_and_reports_its_fence_through_the_pinned_adapter(self):
        """#1930 contract: bind, inventory key, link fence, retirement, and a replayed bind."""
        from netbox_nso_plugin import adapter_client, link_runner
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance, NSOLinkRetirement

        instance = NSOInstance.objects.create(name="o3c-link", adapter_instance_id="o3c-pin")
        device = make_device("link-contract")
        management = self._link(device, instance, "link-contract")
        [bind] = [
            record
            for record in _AdapterWireSession.snapshot()
            if record["method"] == "PUT" and urlparse(record["url"]).path.endswith(f"/netbox-devices/{device.pk}/link")
        ]
        seq = int(bind["headers"]["X-Link-Seq"])
        assert management.link_control_seq == seq, "a create moves control_link_seq"
        [listed] = [row for row in adapter_client.list_devices() if row["netbox_device_id"] == device.pk]
        assert listed["id"] == management.adapter_device_id
        assert listed["link_key"] == {"kind": "management", "management_key": management.pk}
        assert adapter_client.get_link_fence() >= seq

        replay = adapter_client.link_device(device.pk, bind["body"], link_seq=seq)
        assert replay["device_id"] == management.adapter_device_id, "an equal sequence replays the stored answer"
        noop = link_runner.request_link(management.pk)
        assert noop is not None
        self._run_link(management)
        assert management.link_control_seq == seq, "a no-op link keeps control_link_seq"

        NSODeviceManagement.objects.get(pk=management.pk).delete()
        [retirement] = NSOLinkRetirement.objects.filter(netbox_device_id=device.pk)
        run = link_runner.run_retirement(retirement.pk, deadline=time.monotonic() + 60)
        assert (run.complete, run.outcome) == (True, "retired"), run
        assert not [row for row in adapter_client.list_devices() if row["netbox_device_id"] == device.pk]

    def test_a_refused_link_keeps_the_row_owed_with_the_adapters_reason(self):
        from netbox_nso_plugin import link_runner
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

        instance = NSOInstance.objects.create(name="o3c-refused", adapter_instance_id="o3c-pin")
        self._link(make_device("link-holder"), instance, "contested-name")
        contender = NSODeviceManagement.objects.create(
            device=make_device("link-contender"), nso_instance=instance, nso_device_name="contested-name"
        )
        run = link_runner.run_link(contender.pk, deadline=time.monotonic() + 60)
        assert (run.result, run.recorded) == (link_runner.LinkResult.REFUSED, True), run
        contender.refresh_from_db()
        assert contender.link_owed and contender.adapter_device_id is None
        assert "another NetBox device" in contender.adapter_link_error

    def test_a_delivery_formed_under_old_control_is_refused_then_reformed(self):
        """#1930 acceptance 4: the pinned adapter answers link_not_ready and admits the re-formed delivery."""
        from netbox_nso_plugin import drain
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance

        from ._outbox_case import own_vlan, state_of

        instance = NSOInstance.objects.create(name="o3c-control", adapter_instance_id="o3c-pin")
        management = self._link(make_device("link-control"), instance, "link-control")
        old = management.link_control_seq
        own_vlan(management, 211, "ctl")
        _AdapterWireSession.refuse = lambda record: urlparse(record["url"]).path.endswith("/vlan-intent")
        assert drain.drain_key(management.device_id, "vlan") == drain.FAILED
        assert state_of(management.device, "vlan").claim_link_control_seq == old
        _AdapterWireSession.refuse = None
        NSODeviceManagement.objects.filter(pk=management.pk).update(manage_description=True)
        self._run_link(management)
        assert management.link_control_seq > old, "a control change moves control_link_seq"

        assert drain.drain_key(management.device_id, "vlan") == drain.SUCCEEDED

        puts = [
            record
            for record in _AdapterWireSession.snapshot()
            if record["method"] == "PUT" and urlparse(record["url"]).path.endswith("/vlan-intent")
        ]
        sent = [(int(record["headers"]["X-Link-Control-Seq"]), record["status"]) for record in puts]
        assert sent == [(old, None), (old, 409), (management.link_control_seq, 200)], sent
        assert self.environment.query_store(
            "SELECT vlan_id FROM vlan_intent WHERE device_id = %s", [management.adapter_device_id]
        ) == [(211,)]

    def test_one_joined_edit_retracts_only_the_removed_device_and_settles_the_retained_device(self):
        from netbox_nso_plugin import drain
        from netbox_nso_plugin.models import NSODeviceManagement, NSOInstance, NSOStaticRouteState
        from netbox_nso_plugin.settlement import consume_static_route_settlements

        from ._static_route_case import _assign_and_accept

        instance = NSOInstance.objects.create(name="o3c-pin", adapter_instance_id="o3c-pin")
        removed_device = make_device("o3c-removed", index=1)
        retained_device = make_device("o3c-retained", index=2)
        removed = self._link(removed_device, instance, "o3c-removed")
        retained = self._link(retained_device, instance, "o3c-retained")

        route = own_route(removed, "198.18.3.0/28", "198.18.3.1")
        with without_commit_drain(), transaction.atomic():
            _assign_and_accept(route, retained_device)

        self._enable_auto_apply(removed)
        self._enable_auto_apply(retained)
        assert drain.drain_key(removed_device.pk, "static_route", chain=0) == drain.SUCCEEDED
        assert drain.drain_key(retained_device.pk, "static_route", chain=0) == drain.SUCCEEDED
        initial_removed_job = _wait_until(
            lambda: self._terminal_job(removed.adapter_device_id, "apply"),
            "the removed device's initial apply did not finish",
        )
        initial_retained_job = _wait_until(
            lambda: self._terminal_job(retained.adapter_device_id, "apply"),
            "the retained device's initial apply did not finish",
        )
        assert initial_removed_job["status"] == "succeeded", (initial_removed_job, self.environment.log_text())
        assert initial_retained_job["status"] == "succeeded", (initial_retained_job, self.environment.log_text())

        deployed_keys = self.environment.query_store(
            """
            SELECT device.netbox_device_id, route.deployed_key
            FROM static_route_intent AS route
            JOIN devices AS device ON device.id = route.device_id
            WHERE device.netbox_device_id IN (%s, %s)
            ORDER BY device.netbox_device_id
            """,
            [removed_device.pk, retained_device.pk],
        )
        old_key = ["", "198.18.3.0/28", "198.18.3.1"]
        assert [(device_id, json.loads(key)) for device_id, key in deployed_keys] == [
            (removed_device.pk, old_key),
            (retained_device.pk, old_key),
        ], (deployed_keys, self.environment.log_text())

        consume_static_route_settlements(removed)
        consume_static_route_settlements(retained)
        assert set(NSOStaticRouteState.objects.filter(static_route=route).values_list("status", flat=True)) == {
            "in_sync"
        }

        initial_removed_commits = self.environment.restconf.retractions(removed.nso_device_name)
        initial_retained_commits = self.environment.restconf.retractions(retained.nso_device_name)
        assert len(initial_removed_commits) == len(initial_retained_commits) == 1
        for commit in (initial_removed_commits[0], initial_retained_commits[0]):
            assert commit["document"]["static-route"]["route"][0]["next-hop"] == "198.18.3.1"
            assert parse_qs(commit["query"]) == {"reconcile": ["keep-non-service-config"]}

        self.environment.restconf.hold_removal_for(removed.nso_device_name)
        _AdapterWireSession.reset(self.environment.adapter_port)

        with transaction.atomic():
            from ._static_route_case import _edit_owned_route, _unassign_and_retire

            _edit_owned_route(route, next_hop="198.18.3.2")
            _unassign_and_retire(route, removed_device)

        assert self.environment.restconf.removal_read_started.wait(45), (
            "the real adapter worker did not reach the removed device's RESTCONF read\n" + self.environment.log_text()
        )

        removed_puts = [
            record
            for record in _AdapterWireSession.snapshot()
            if record["method"] == "PUT"
            and f"/devices/{removed.adapter_device_id}/static-route-intent" in record["url"]
        ]
        assert len(removed_puts) == 1, removed_puts
        removed_wire = removed_puts[0]
        assert removed_wire["headers"].get("X-Push-Seq")
        assert removed_wire["body"]["routes"] == []
        assert [record["route_id"] for record in removed_wire["body"]["deleted_routes"]] == [route.pk]

        tombstones = self.environment.query_store(
            """
            SELECT tomb.route_id, tomb.marking, tomb.vrf, tomb.prefix, tomb.next_hop
            FROM static_route_tombstone AS tomb
            JOIN devices AS device ON device.id = tomb.device_id
            WHERE device.netbox_device_id = %s
            ORDER BY tomb.id
            """,
            [removed_device.pk],
        )
        assert tombstones == [(route.pk, "delete_origin", "", "198.18.3.0/28", "198.18.3.1")]

        self.environment.restconf.allow_removal.set()
        retraction = _wait_until(
            lambda: self.environment.restconf.retractions(removed.nso_device_name)[len(initial_removed_commits) :],
            "the removal never reached the RESTCONF PUT boundary",
        )[0]
        assert retraction["document"]["static-route"]["route"] == []
        assert parse_qs(retraction["query"]) == {"reconcile": ["keep-non-service-config"]}

        removed_job = _wait_until(
            lambda: self._terminal_job(removed.adapter_device_id, "removal"),
            "the real adapter removal job did not finish",
        )
        retained_job = _wait_until(
            lambda: self._terminal_job(retained.adapter_device_id, "apply", after_id=initial_retained_job["id"]),
            "the retained device's real adapter apply did not finish",
        )
        assert removed_job["status"] == "succeeded", removed_job
        assert retained_job["status"] == "succeeded", retained_job

        consume_static_route_settlements(retained)
        removed_outcome = consume_static_route_settlements(removed)
        retained_state = NSOStaticRouteState.objects.get(management=retained, static_route=route)
        assert retained_state.status == "in_sync"
        assert retained_state.nso_next_hop == "198.18.3.2"
        assert not NSOStaticRouteState.objects.filter(management=removed, static_route=route).exists()
        assert not removed_outcome.stalled

        removed.refresh_from_db()
        assert removed.settle_cursor_seq >= removed_job["settle_seq"]
        assert (
            self.environment.query_store(
                """
            SELECT tomb.id
            FROM static_route_tombstone AS tomb
            JOIN devices AS device ON device.id = tomb.device_id
            WHERE device.netbox_device_id = %s
            """,
                [removed_device.pk],
            )
            == []
        )

        retained_pushes = [
            record
            for record in _AdapterWireSession.snapshot()
            if record["method"] == "PUT"
            and f"/devices/{retained.adapter_device_id}/static-route-intent" in record["url"]
        ]
        assert len(retained_pushes) == 1, retained_pushes
        assert retained_pushes[0]["body"]["deleted_routes"] == []
        assert [entry["route_id"] for entry in retained_pushes[0]["body"]["routes"]] == [route.pk]
        assert retained_pushes[0]["body"]["routes"][0]["next_hop"] == "198.18.3.2"
        retained_commits = self.environment.restconf.retractions(retained.nso_device_name)[
            len(initial_retained_commits) :
        ]
        assert len(retained_commits) == 1, retained_commits
        assert retained_commits[0]["document"]["static-route"]["route"][0]["next-hop"] == "198.18.3.2"
        assert parse_qs(retained_commits[0]["query"]) == {"reconcile": ["keep-non-service-config"]}
        assert self.environment.restconf.service_document(removed.nso_device_name) == {
            _DEVICE_INTENT_ROOT: [retraction["document"]]
        }
        assert self.environment.restconf.device_section(removed.nso_device_name)["route"] == []
        assert self.environment.restconf.service_document(retained.nso_device_name) == {
            _DEVICE_INTENT_ROOT: [retained_commits[0]["document"]]
        }
        assert [
            route["next-hop"] for route in self.environment.restconf.device_section(retained.nso_device_name)["route"]
        ] == ["198.18.3.2"]
        assert NSODeviceManagement.objects.get(pk=removed.pk).adapter_device_id == removed.adapter_device_id

    def test_foreign_stream_commit_refusal_survives_settlement_and_display(self):
        from dcim.models import Interface
        from django.utils import timezone
        from ipam.models import VLAN

        from netbox_nso_plugin import adapter_client, drain
        from netbox_nso_plugin.models import (
            NSOApplyExecution,
            NSOInstance,
            NSOStaticRouteState,
            NSOSVIState,
            NSOVLANState,
        )
        from netbox_nso_plugin.refusal_display import device_execution_summaries
        from netbox_nso_plugin.settlement import consume_static_route_settlements
        from netbox_nso_plugin.vlan_reconciler import _device_vlan_group

        from ._ownership_case import acquire_overlay

        name = "o3c-foreign-refusal"
        instance = NSOInstance.objects.create(name="o3c-pin", adapter_instance_id="o3c-pin")
        device = make_device(name, index=6)
        management = self._link(device, instance, name)
        self.environment.restconf.refused_svi_devices.add(name)
        with without_commit_drain(), transaction.atomic():
            vlan = VLAN.objects.create(group=_device_vlan_group(device), vid=71, name="placeholder-foreign")
            NSOVLANState.objects.create(management=management, vlan=vlan, status="imported")
            interface = Interface.objects.create(device=device, name="Vlan71", type="virtual")
            acquire_overlay(
                NSOSVIState,
                management=management,
                interface=interface,
                vlan=vlan,
                status="accepted",
                accepted_at=timezone.now(),
            )
        self._enable_auto_apply(management)
        assert drain.drain_key(device.pk, "svi", chain=0) == drain.SUCCEEDED
        first = _wait_until(
            lambda: self._terminal_job(management.adapter_device_id, "apply"),
            "the initial SVI refusal did not finish",
        )
        assert first["status"] == "failed", first
        assert not consume_static_route_settlements(management).stalled
        generation_id = self._blocked_generation_id(management, first["id"])
        adapter_client.abandon_generation(management.adapter_device_id, generation_id)

        route = own_route(management, "198.18.6.0/28", "198.18.6.1")
        assert drain.drain_key(device.pk, "static_route", chain=0) == drain.SUCCEEDED
        failed = _wait_until(
            lambda: self._terminal_job(management.adapter_device_id, "apply", after_id=first["id"]),
            "the foreign-stream refusal did not finish",
        )
        assert failed["status"] == "failed", failed
        result = failed["result"]
        assert result["row_outcomes"]
        assert {row["stream"] for row in result["row_outcomes"]} == {"static_route"}
        assert {row["disposition"] for row in result["row_outcomes"]} == {"not_applied"}
        [cause] = result["refusals"]
        assert (cause["family"], cause["message_id"], cause["sender_phase"]) == ("svi", "parent-absent", "commit")
        assert {row["stream"] for row in cause["logical_rows"]} == {"svi"}
        consumed = consume_static_route_settlements(management)
        assert not consumed.stalled, consumed
        management.refresh_from_db()
        assert management.settle_cursor_seq >= failed["settle_seq"]
        execution = NSOApplyExecution.objects.get(management=management, carrier_job_id=failed["id"])
        assert execution.terminal_projection["carrier_job_result"]["refusals"] == [cause]
        state = NSOStaticRouteState.objects.get(management=management, static_route=route)
        assert state.status != "deploying"
        summaries = device_execution_summaries(management)
        expected = f"Blocked by svi svi.interface {cause['row']['key']} (not part of this Apply): {cause['message']}"
        assert any(expected in summary["summary"] for summary in summaries), summaries
        assert any("nothing committed" in summary["summary"] for summary in summaries), summaries

    def _settle_unprepared_failure(self, name: str, index: int):
        """Fail a real apply before preparation, then consume it through the unchanged settlement."""
        from netbox_nso_plugin import drain
        from netbox_nso_plugin.models import NSOApplyExecution, NSOInstance, NSOStaticRouteState
        from netbox_nso_plugin.settlement import consume_static_route_settlements

        instance = NSOInstance.objects.create(name="o3c-pin", adapter_instance_id="o3c-pin")
        device = make_device(name, index=index)
        management = self._link(device, instance, name)
        self.environment.restconf.unavailable_reads.add(name)
        route = own_route(management, f"198.18.{index}.0/28", f"198.18.{index}.1")
        self._enable_auto_apply(management)
        assert drain.drain_key(device.pk, "static_route", chain=0) == drain.SUCCEEDED
        failed = _wait_until(
            lambda: self._terminal_job(management.adapter_device_id, "apply"),
            "the unprepared apply did not finish",
        )
        assert failed["status"] == "failed", (failed, self.environment.log_text())
        assert self.environment.restconf.retractions(name) == [], "nothing may reach the device"
        outcomes = (failed.get("result") or {}).get("row_outcomes")
        assert outcomes, (failed, self.environment.log_text())
        assert {row["disposition"] for row in outcomes} == {"not_applied"}, outcomes

        consumed = consume_static_route_settlements(management)
        management.refresh_from_db()
        codes = list(NSOApplyExecution.objects.filter(management=management).values_list("invariant_code", flat=True))
        assert not consumed.stalled, (consumed, codes)
        assert management.settle_cursor_seq >= failed["settle_seq"]
        assert set(codes) == {""}, codes
        state = NSOStaticRouteState.objects.get(management=management, static_route=route)
        assert state.status != "in_sync", state.status
        return management, route, failed

    def _blocked_generation_id(self, management, job_id: int) -> int:
        from netbox_nso_plugin import adapter_client

        [generation] = [
            row
            for row in adapter_client.list_device_generations(management.adapter_device_id)
            if row["job_id"] == job_id
        ]
        assert generation["status"] == "failed", generation
        return generation["generation_id"]

    def _settle_next_apply(self, management, route, after_id: int, next_hop: str) -> None:
        from netbox_nso_plugin.models import NSOStaticRouteState
        from netbox_nso_plugin.settlement import consume_static_route_settlements

        succeeded = _wait_until(
            lambda: self._terminal_job(management.adapter_device_id, "apply", after_id=after_id),
            "the apply behind the consumed failure did not finish",
        )
        assert succeeded["status"] == "succeeded", (succeeded, self.environment.log_text())
        consumed = consume_static_route_settlements(management)
        management.refresh_from_db()
        assert not consumed.stalled, consumed
        assert management.settle_cursor_seq >= succeeded["settle_seq"]
        state = NSOStaticRouteState.objects.get(management=management, static_route=route)
        assert state.status == "in_sync", state.status
        assert state.nso_next_hop == next_hop

    def test_an_unprepared_failure_settles_and_a_retry_settles_behind_it(self):
        from netbox_nso_plugin import adapter_client

        management, route, failed = self._settle_unprepared_failure("o3c-unprepared-retry", 4)
        generation_id = self._blocked_generation_id(management, failed["id"])

        self.environment.restconf.unavailable_reads.clear()
        adapter_client.retry_generation(management.adapter_device_id, generation_id)
        self._settle_next_apply(management, route, failed["id"], "198.18.4.1")

    def test_an_abandoned_unprepared_failure_does_not_block_the_next_apply(self):
        from netbox_nso_plugin import adapter_client
        from netbox_nso_plugin.settlement import consume_static_route_settlements

        from ._static_route_case import _edit_owned_route

        management, route, failed = self._settle_unprepared_failure("o3c-unprepared-abandon", 5)
        generation_id = self._blocked_generation_id(management, failed["id"])
        adapter_client.abandon_generation(management.adapter_device_id, generation_id)
        assert not consume_static_route_settlements(management).stalled

        self.environment.restconf.unavailable_reads.clear()
        with transaction.atomic():
            _edit_owned_route(route, next_hop="198.18.5.2")
        self._settle_next_apply(management, route, failed["id"], "198.18.5.2")


@tag("o3c")
class TestO3CJoinedPinUvVersion(SimpleTestCase):
    def test_the_joined_pin_job_pins_a_uv_that_accepts_system_certs(self):
        import yaml

        jobs = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))["jobs"].values()
        (steps,) = [
            job["steps"]
            for job in jobs
            if any(step.get("with", {}).get("path") == ".o3c-adapter" for step in job["steps"])
        ]
        (setup_uv,) = [step for step in steps if step.get("uses", "").startswith("astral-sh/setup-uv@")]
        version = str(setup_uv.get("with", {}).get("version", ""))
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), f"setup-uv must pin an exact uv version, got {version!r}"
        # uv rejects --system-certs before 0.11.0.
        assert tuple(int(part) for part in version.split(".")) >= (0, 11, 0)


class TestAdapterWireSessionRefusal(SimpleTestCase):
    def test_a_refused_request_fails_as_a_dropped_connection(self):
        port = _free_loopback_port()
        _AdapterWireSession.reset(port)
        self.addCleanup(_AdapterWireSession.reset, None)
        _AdapterWireSession.refuse = lambda record: urlparse(record["url"]).path.endswith("/vlan-intent")
        prepared = requests.Request("PUT", f"http://127.0.0.1:{port}/api/v1/devices/1/vlan-intent", json={}).prepare()
        with self.assertRaisesRegex(requests.exceptions.ConnectionError, "dropped this request"):
            _AdapterWireSession().send(prepared)


class TestAdapterPins(SimpleTestCase):
    def test_every_pinned_adapter_checkout_names_the_joined_pin(self):
        import yaml

        refs = {
            step["with"]["ref"]
            for job in yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))["jobs"].values()
            for step in job["steps"]
            if step.get("with", {}).get("repository") == "marcinpsk/nso-adapter" and step["with"]["ref"] != "main"
        }
        assert refs == {_adapter_commit_from_workflow()}, f"pinned adapter checkouts disagree: {sorted(refs)}"


class TestO3CRuntimeDigest(SimpleTestCase):
    def test_the_digest_covers_package_data_files_and_ignores_bytecode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("scripts/docker-entrypoint.sh", "alembic.ini", "pyproject.toml", "uv.lock", "alembic/env.py"):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(name, encoding="utf-8")
            manifest = root / "nso_adapter/nso/collection_manifest.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_text('{"marker": "covered-collections"}', encoding="utf-8")
            bytecode = root / "nso_adapter/nso/__pycache__/collection_coverage.cpython-312.pyc"
            bytecode.parent.mkdir()
            bytecode.write_bytes(b"one")
            legacy_bytecode = root / "nso_adapter/nso/collection_coverage.pyc"
            legacy_bytecode.write_bytes(b"one")
            with patch(f"{__name__}._ADAPTER_ROOT", root):
                original = _O3CEnvironment._runtime_digest()
                bytecode.write_bytes(b"two")
                legacy_bytecode.write_bytes(b"two")
                assert _O3CEnvironment._runtime_digest() == original
                manifest.write_text('{"marker": "covered"}', encoding="utf-8")
                assert _O3CEnvironment._runtime_digest() != original


class TestO3CEnvironmentFailFast(SimpleTestCase):
    """Prove a failed preflight tears down without hanging the suite."""

    databases = {"default"}

    def test_joined_class_start_failure_releases_django_setup_and_keeps_the_original_error(self):
        from django.conf import settings

        events = []

        class FailingEnvironment:
            def start(self):
                events.append("start")
                raise RuntimeError("adapter start failed")

            def stop(self):
                events.append("stop")
                raise RuntimeError("adapter stop failed")

        class FailingJoinedCase(TestO3CJoinedCrossRepositoryPin):
            _overridden_settings = {"EMAIL_SUBJECT_PREFIX": "joined-pin-start"}

            def test_probe(self):
                pass

        def fail_class_cleanup():
            events.append("class-cleanup")
            raise LookupError("class cleanup failed")

        FailingJoinedCase.addClassCleanup(fail_class_cleanup)

        original_prefix = settings.EMAIL_SUBJECT_PREFIX
        with (
            patch(f"{__name__}._ADAPTER_ROOT", Path.cwd()),
            patch(f"{__name__}._O3CEnvironment", FailingEnvironment),
            self.assertRaisesRegex(RuntimeError, "^adapter start failed$") as raised,
        ):
            FailingJoinedCase.setUpClass()

        assert events == ["start", "stop", "class-cleanup"]
        assert original_prefix == settings.EMAIL_SUBJECT_PREFIX
        assert raised.exception.__notes__ == [
            "O3C environment cleanup failed with RuntimeError",
            "Django class cleanups failed with LookupError",
        ]

    def test_adapter_port_is_selected_only_when_starting_the_process(self):
        with patch(f"{__name__}._adapter_database_name", return_value="test_o3c_port_selection"):
            environment = _O3CEnvironment()
        self.addCleanup(environment.stop)

        assert environment.adapter_port == 0

    def test_a_missing_adapter_worktree_skips_the_joined_class(self):
        class MissingAdapterCase(TestO3CJoinedCrossRepositoryPin):
            def test_probe(self):
                pass

        result = unittest.TestResult()
        with tempfile.TemporaryDirectory() as directory:
            missing_root = Path(directory) / "missing-adapter"
            with (
                patch(f"{__name__}._adapter_database_name", lambda: f"test_o3c_missing_{Path(directory).name}"),
                patch(f"{__name__}._ADAPTER_ROOT", missing_root),
            ):
                unittest.TestSuite([MissingAdapterCase("test_probe")]).run(result)

        assert result.skipped, result.errors
        assert result.errors == []
        assert "O3c adapter worktree is missing" in result.skipped[0][1]

    def test_log_text_redacts_the_store_credential(self):
        environment = _O3CEnvironment()
        self.addCleanup(environment.stop)
        log_path = Path(environment.tempdir.name) / "adapter.log"
        log_path.write_text(
            'connection to "postgresql+asyncpg://nso_user:s3cr3t-pw@db-host:5432/store" failed\n',
            encoding="utf-8",
        )

        text = environment.log_text(log_path)

        assert "s3cr3t-pw" not in text
        assert "nso_user" not in text
        assert "postgresql+asyncpg://***:***@db-host:5432/store" in text

    def test_log_text_redacts_a_credential_that_straddles_the_truncation(self):
        """Truncating first would drop the ``://`` the redaction's lookbehind needs."""
        environment = _O3CEnvironment()
        self.addCleanup(environment.stop)
        log_path = Path(environment.tempdir.name) / "adapter.log"
        # Place the cut between the scheme and the password: the kept tail is exactly 12000
        # characters and starts at the password itself.
        tail = 's3cr3t-pw@db-host:5432/store" failed\n'
        head = "A" * 5000 + 'connection to "postgresql+asyncpg://nso_user:'
        log_path.write_text(head + tail + "x" * (12000 - len(tail)), encoding="utf-8")

        text = environment.log_text(log_path)

        assert "s3cr3t-pw" not in text, "the password survived the truncate-then-redact order"

    def test_stop_releases_every_resource_when_an_earlier_step_raises(self):
        """One failing release must not strand the socket and the temp directory."""
        environment = _O3CEnvironment()
        tempdir_name = environment.tempdir.name

        with patch.object(_O3CEnvironment, "drop_database", side_effect=RuntimeError("store still connected")):
            with self.assertRaises(RuntimeError):
                environment.stop()

        assert environment.restconf_server.socket.fileno() == -1, "the listening socket leaked"
        assert not Path(tempdir_name).exists(), "the temp directory leaked"

    @staticmethod
    def _database_exists(name: str) -> bool:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", [name])
            return cursor.fetchone() is not None

    def test_stop_releases_every_resource_when_the_process_will_not_die(self):
        """The three process/log/socket steps sat ABOVE the release loop, so a child that
        outlives both signals stranded the socket, the store database and the temp directory
        for every later attempt — on the preflight-failure path, where a stuck adapter is
        exactly what is expected."""

        class _StuckProcess:
            """A child that answers neither terminate() nor kill()."""

            def poll(self):
                return None

            def terminate(self):
                """The signal lands and the child ignores it."""

            def kill(self):
                """So does this one."""

            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired(cmd="adapter", timeout=timeout)

        environment = _O3CEnvironment()
        tempdir_name = environment.tempdir.name
        environment.reset_database()
        assert self._database_exists(environment.db_name), "the fixture never created the store"
        environment.process = _StuckProcess()

        with self.assertRaises(subprocess.TimeoutExpired):
            environment.stop()

        assert environment.restconf_server.socket.fileno() == -1, "the listening socket leaked"
        assert not self._database_exists(environment.db_name), "the adapter store database leaked"
        assert not Path(tempdir_name).exists(), "the temp directory leaked"

    def test_the_derived_adapter_database_name_fits_postgresql(self):
        """PostgreSQL truncates at 63 bytes with only a notice, so two runs could collide."""
        long_name = "test_" + "n" * 70
        with patch.dict(connection.settings_dict, {"NAME": long_name}):
            with self.assertRaisesRegex(AssertionError, "63"):
                _adapter_database_name()

    def test_stop_returns_before_the_restconf_thread_ever_served(self):
        environment = _O3CEnvironment()

        def stop_and_close():
            try:
                environment.stop()
            finally:
                connection.close()

        stopper = threading.Thread(target=stop_and_close, daemon=True)
        stopper.start()
        stopper.join(timeout=10)
        assert not stopper.is_alive(), "stop() hung: shutdown() waited for a serve loop that never ran"
