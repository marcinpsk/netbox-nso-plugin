# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 Marcin Zieba <marcinpsk@gmail.com>
"""Root conftest: inject netbox stubs so tests run without a full NetBox install."""

import os
import sys
import types

import pytest

# Each worker takes a private PostgreSQL test database on the shared dev instance, so the
# worker count must not follow the core count of the host.
MAX_PARALLEL_WORKERS = 16


def pytest_xdist_auto_num_workers(config):
    """Cap the `-n auto` worker count from the pyproject addopts."""
    from xdist.plugin import pytest_xdist_auto_num_workers as detected_num_workers

    return min(detected_num_workers(config), MAX_PARALLEL_WORKERS)


def _should_inject_netbox_stubs():
    """Return whether this test process needs the lightweight NetBox stubs."""
    return os.environ.get("NETBOX_NSO_USE_REAL_NETBOX") != "1"


def _inject_netbox_stubs():
    """Inject minimal netbox stubs into sys.modules.

    Called from pytest_configure so the stubs are in place before pytest-django
    attempts to load ``netbox.settings``.
    """
    if "netbox" in sys.modules:
        return

    # --- netbox.settings stub (required by pytest-django) ---
    settings_mod = types.ModuleType("netbox.settings")
    settings_mod.INSTALLED_APPS = ["netbox_nso_plugin"]
    settings_mod.DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
    settings_mod.USE_TZ = True
    settings_mod.SECRET_KEY = "test-secret-key-not-real"
    settings_mod.PLUGINS_CONFIG = {
        "netbox_nso_plugin": {
            "adapter_url": "http://adapter",
            "adapter_token": "test-token",
        }
    }

    # --- netbox.plugins stub ---
    plugins_mod = types.ModuleType("netbox.plugins")

    class PluginConfig:
        name = ""
        verbose_name = ""
        description = ""
        version = "0.0.0"
        base_url = ""
        min_version = ""
        required_settings = []
        default_settings = {}
        author = ""
        author_email = ""

        def ready(self):
            pass

    plugins_mod.PluginConfig = PluginConfig

    # --- netbox top-level ---
    netbox_mod = types.ModuleType("netbox")
    netbox_mod.plugins = plugins_mod
    netbox_mod.settings = settings_mod

    sys.modules["netbox"] = netbox_mod
    sys.modules["netbox.plugins"] = plugins_mod
    sys.modules["netbox.settings"] = settings_mod

    # Stub additional netbox sub-packages that plugin modules may import at
    # module level (views, models, tables, forms, filtersets, search, …).
    _stubs = [
        "netbox.views",
        "netbox.views.generic",
        "netbox.models",
        "netbox.filtersets",
        "netbox.tables",
        "netbox.forms",
        "netbox.search",
        "netbox.search.backends",
        "extras",
        "extras.models",
        "extras.tables",
        "extras.forms",
        "extras.filtersets",
        "dcim",
        "dcim.models",
        "dcim.tables",
        "dcim.forms",
        "utilities",
        "utilities.forms",
        "utilities.tables",
        "utilities.querysets",
        "ipam",
        "tenancy",
    ]
    for mod_name in _stubs:
        if mod_name not in sys.modules:
            sys.modules[mod_name] = types.ModuleType(mod_name)


def require_private_redis():
    """Stop the run if the server can see a job or a cache key of this process."""
    import django_rq
    from django.conf import settings

    namespace = getattr(settings, "TEST_REDIS_NAMESPACE", None)
    if not namespace:
        raise pytest.UsageError("Redis isolation is not in effect: run with the redis_isolated_settings module.")
    for name in settings.RQ_QUEUES:
        queue = django_rq.get_queue(name)
        if namespace not in queue.key or namespace not in queue.job_class.key_for("any"):
            raise pytest.UsageError(f"Redis isolation is not in effect: queue {name!r} is not private to this process.")
    for alias, cache in settings.CACHES.items():
        if cache["BACKEND"] != "django.core.cache.backends.locmem.LocMemCache":
            raise pytest.UsageError(f"Redis isolation is not in effect: cache {alias!r} is not in process memory.")


def pytest_configure(config):
    """Inject the NetBox stubs, or refuse settings whose jobs or cache keys the server can see."""
    from django.conf import settings

    if _should_inject_netbox_stubs():
        _inject_netbox_stubs()
    # The contract lane loads no Django settings, and the stub settings have no queues.
    if settings.configured and hasattr(settings, "RQ_QUEUES"):
        require_private_redis()
