# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""NetBox settings for test processes: no worker, queue or cache of the server sees their jobs and cache keys.

Each test process has private job, queue and registry keys in the task database of the server. No
other database is safe: other test suites on the same Redis server use and flush them. The cache
stays in process memory, because NetBox flushes the cache database at each start in DEBUG mode.
A child process that runs NetBox code must also use this module.
"""

import os
from uuid import uuid4

from netbox.settings import *  # noqa: F403

_STALE_AFTER_SECONDS = 24 * 60 * 60
_RUN_ENV = "NETBOX_NSO_TEST_RUN"
_KEY_MARK = "nso-test-"


def delete_stale_keys(connection):
    """Delete the keys of test processes that nothing used for one day."""
    keys = list(connection.scan_iter(match=f"*{_KEY_MARK}*", count=1000))
    with connection.pipeline(transaction=False) as pipe:
        for key in keys:
            pipe.object("idletime", key)
        idle_times = pipe.execute(raise_on_error=False)
    stale = [
        key for key, idle in zip(keys, idle_times, strict=True) if isinstance(idle, int) and idle > _STALE_AFTER_SECONDS
    ]
    if stale:
        connection.delete(*stale)


CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}

# xdist workers and child processes inherit the run identifier.
_IS_FIRST_PROCESS = _RUN_ENV not in os.environ
_RUN = os.environ.setdefault(_RUN_ENV, uuid4().hex[:12])
TEST_REDIS_NAMESPACE = f"{_KEY_MARK}{_RUN}-{os.environ.get('PYTEST_XDIST_WORKER', 'main')}"
os.environ["NETBOX_NSO_REDIS_KEY_NAMESPACE"] = TEST_REDIS_NAMESPACE

# The stub settings of a run without NetBox have no queues, and no RQ is installed there.
if "RQ_QUEUES" in globals():
    from django_rq.connection_utils import get_redis_connection
    from rq.job import Job
    from rq.queue import Queue
    from rq.registry import BaseRegistry

    Job.redis_job_namespace_prefix = f"rq:job:{TEST_REDIS_NAMESPACE}:"
    Queue.redis_queue_namespace_prefix = f"rq:queue:{TEST_REDIS_NAMESPACE}:"
    Queue.redis_queues_keys = f"rq:queues:{TEST_REDIS_NAMESPACE}"
    for _registry in BaseRegistry.__subclasses__():
        _registry.key_template = f"{_registry.key_template}:{TEST_REDIS_NAMESPACE}"
    if _IS_FIRST_PROCESS:
        with get_redis_connection(RQ_QUEUES["default"]) as _connection:  # noqa: F405
            delete_stale_keys(_connection)
