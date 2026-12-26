# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""The server and the other test processes do not see the jobs and cache keys of a test process."""

import json
import os
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

import django_rq
import netbox.settings as server_settings
import pytest
from django.conf import settings
from django.core.cache import CacheHandler, cache
from django.test import SimpleTestCase, TestCase, override_settings
from django_rq.connection_utils import get_redis_connection
from netbox.search.jobs import SearchCacheJob
from redis.client import Pipeline
from rq import SimpleWorker, Worker, worker_registration
from rq.job import Job as RQJob
from rq.queue import Queue

from netbox_nso_plugin.read_gate import lease_key
from redis_isolated_settings import delete_stale_keys

DAY = 24 * 60 * 60


class TestServerRedisIsolation(TestCase):
    def test_a_netbox_job_does_not_reach_the_queue_of_the_server(self):
        server = get_redis_connection(server_settings.RQ_QUEUES["default"])

        with self.captureOnCommitCallbacks(execute=True):
            job_id = str(SearchCacheJob.enqueue().job_id)
        queue = django_rq.get_queue("default")
        self.addCleanup(RQJob.fetch(job_id, connection=queue.connection).delete)

        self.assertIn(job_id, queue.job_ids)
        self.assertIsNone(server.lpos("rq:queue:default", job_id))
        self.assertFalse(server.exists(f"rq:job:{job_id}"))

    def test_a_cache_key_does_not_reach_the_cache_of_the_server(self):
        server_cache = CacheHandler(server_settings.CACHES)["default"]
        self.addCleanup(server_cache.close)
        key = f"nso-isolation-{uuid4().hex}"

        cache.set(key, "value", 60)
        self.addCleanup(cache.delete, key)

        self.assertEqual(cache.get(key), "value")
        self.assertFalse(server_cache.has_key(key))

    def test_a_test_worker_does_not_reach_the_worker_lists_of_the_server(self):
        server = get_redis_connection(server_settings.RQ_QUEUES["default"])
        queue = django_rq.get_queue("default")
        worker = SimpleWorker([queue], connection=queue.connection)
        self.addCleanup(queue.connection.delete, worker.key)
        self.addCleanup(worker.register_death)

        worker.register_birth()

        self.assertIn(worker.name, [found.name for found in Worker.all(queue=queue)])
        self.assertIn(worker.name, [found.name for found in Worker.all(queue.connection)])
        for server_list in ("rq:workers", "rq:workers:default"):
            self.assertFalse(server.sismember(server_list, worker.key), server_list)


class TestRunGuard(SimpleTestCase):
    def _configure(self):
        import conftest as root_conftest

        root_conftest.pytest_configure(None)

    def test_the_isolated_settings_are_accepted(self):
        self._configure()

    def test_settings_that_reach_the_server_stop_the_run(self):
        cases = {
            "server settings": (override_settings(TEST_REDIS_NAMESPACE=None), "redis_isolated_settings"),
            "shared queue key": (patch.object(Queue, "redis_queue_namespace_prefix", "rq:queue:"), "queue"),
            "shared job key": (patch.object(RQJob, "redis_job_namespace_prefix", "rq:job:"), "queue"),
            "server cache": (override_settings(CACHES=server_settings.CACHES), "cache"),
        }
        for name, (change, message) in cases.items():
            with self.subTest(name), change:
                with self.assertRaisesRegex(pytest.UsageError, f"Redis isolation is not in effect.*{message}"):
                    self._configure()


def _keys():
    """Return each kind of key of this process."""
    queue = django_rq.get_queue("default")
    registries = ("started", "finished", "failed", "deferred", "scheduled", "canceled")
    return {
        "job": queue.job_class.key_for("any"),
        "queue": queue.key,
        "queues": queue.redis_queues_keys,
        "workers": worker_registration.REDIS_WORKER_KEYS,
        "queue workers": worker_registration.WORKERS_BY_QUEUE_KEY % queue.name,
        "lease": lease_key(1),
        **{name: getattr(queue, f"{name}_job_registry").key for name in registries},
    }


class TestProcessSeparation(SimpleTestCase):
    def _child_keys(self, **changes):
        code = (
            "import json, django; django.setup(); from netbox_nso_plugin.tests.test_redis_isolation import _keys; "
            "print(json.dumps(_keys()))"
        )
        env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "redis_isolated_settings",
            "PYTHONPATH": os.pathsep.join(filter(None, sys.path)),
            **changes,
        }
        env = {name: value for name, value in env.items() if value is not None}
        child = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(child.returncode, 0, child.stderr)
        return json.loads(child.stdout.splitlines()[-1])

    def test_another_worker_and_another_run_share_no_key_with_this_process(self):
        own = _keys()
        for name, value in own.items():
            self.assertIn(settings.TEST_REDIS_NAMESPACE, value, name)
        for change in ({"PYTEST_XDIST_WORKER": "gw-other"}, {"NETBOX_NSO_TEST_RUN": "other"}):
            with self.subTest(**change):
                other = self._child_keys(**change)
                self.assertEqual(set(own.values()) & set(other.values()), set())

    def test_a_child_of_this_process_shares_its_keys(self):
        self.assertEqual(self._child_keys(), _keys())

    def test_a_new_run_deletes_only_stale_test_keys(self):
        connection = get_redis_connection(settings.RQ_QUEUES["default"])
        name = uuid4().hex
        stale = [f"rq:job:nso-test-{name}:stale", f"nso-test-{name}:stale", f"rq:wip:default:nso-test-{name}"]
        fresh, foreign = f"rq:job:nso-test-{name}:fresh", f"rq:job:{name}"
        self.addCleanup(connection.delete, *stale, fresh, foreign)
        connection.set(foreign, "value")
        payload = connection.dump(foreign)
        connection.restore(foreign, 0, payload, replace=True, idletime=DAY + 600)
        for key in stale:
            connection.restore(key, 0, payload, idletime=DAY + 600)
        connection.restore(fresh, 0, payload, idletime=DAY - 600)

        self._child_keys()
        self.assertEqual(connection.exists(*stale), len(stale), "a child process of a run deletes nothing")
        self._child_keys(NETBOX_NSO_TEST_RUN=None)

        self.assertEqual([connection.exists(*stale), connection.exists(fresh), connection.exists(foreign)], [0, 1, 1])

    def test_the_cleanup_keeps_a_value_that_another_process_writes_after_the_idle_check(self):
        connection = get_redis_connection(settings.RQ_QUEUES["default"])
        writer = get_redis_connection(settings.RQ_QUEUES["default"])
        key = f"nso-test-{uuid4().hex}:stale"
        self.addCleanup(connection.delete, key)
        connection.set(key, "old")
        connection.restore(key, 0, connection.dump(key), replace=True, idletime=DAY + 600)
        execute = Pipeline.execute

        def execute_then_write(pipe, *args, **kwargs):
            result = execute(pipe, *args, **kwargs)
            writer.set(key, "new")
            return result

        # Scan only this key: a stale key of the test above is still in use on another worker.
        own_key = patch.object(connection, "scan_iter", return_value=[key.encode()])
        with own_key, patch.object(Pipeline, "execute", execute_then_write):
            delete_stale_keys(connection)

        self.assertEqual(connection.get(key), b"new")
