# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930: fixtures for the adapter link tests."""

from __future__ import annotations

import datetime
import threading
import time

from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Site
from django.db import connection

INSTANCE_ID = "inst"


def make_device(tag: str, index: int = 1, *, address: str | None = None):
    """Create a NetBox device, optionally with a primary IPv4 address."""
    from ipam.models import IPAddress

    mfg, _ = Manufacturer.objects.get_or_create(name=f"Lk{tag}Mfg", slug=f"lk{tag}mfg")
    device_type, _ = DeviceType.objects.get_or_create(manufacturer=mfg, model=f"Lk{tag}Dev", slug=f"lk{tag}dev")
    role, _ = DeviceRole.objects.get_or_create(name=f"Lk{tag}Role", slug=f"lk{tag}role")
    site, _ = Site.objects.get_or_create(name=f"Lk{tag}Site", slug=f"lk{tag}site")
    device = Device.objects.create(name=f"lk-{tag}-{index}", device_type=device_type, role=role, site=site)
    if address is not None:
        device.primary_ip4 = IPAddress.objects.create(address=address)
        device.save()
    return device


def make_instance(adapter_instance_id: str = INSTANCE_ID, name: str | None = None):
    from netbox_nso_plugin.models import NSOInstance

    instance, _ = NSOInstance.objects.get_or_create(
        adapter_instance_id=adapter_instance_id, defaults={"name": name or f"{adapter_instance_id}-name"}
    )
    return instance


def manage(device, *, instance=None, name=None, **fields):
    """Create a management row through the production writer, as an operator form would."""
    from netbox_nso_plugin.management_lifecycle import save_management
    from netbox_nso_plugin.models import NSODeviceManagement

    return save_management(
        NSODeviceManagement(
            device=device,
            nso_instance=instance or make_instance(),
            nso_device_name=name or f"nso-{device.name}",
            **fields,
        )
    )


def mark_link_served(management, *, adapter_device_id=None, source_epoch=1, control_seq=0):
    """Record a served link as a finished attempt leaves it, for fixtures that start from a linked row.

    ``source_epoch=None`` leaves the row's source epoch as it is (an epoch-unaware row).
    """
    from netbox_nso_plugin.models import NSODeviceManagement

    rows = NSODeviceManagement.objects.filter(pk=management.pk)
    rows.update(link_claim_token="fixture")
    values = {
        "link_served": NSODeviceManagement.objects.filter(pk=management.pk)
        .values_list("link_requested", flat=True)
        .get(),
        "link_claim_token": "",
        "link_claimed_at": None,
        "source_rekey_pending": False,
        "link_control_seq": control_seq,
    }
    if adapter_device_id is not None:
        values["adapter_device_id"] = adapter_device_id
    if adapter_device_id is not None and source_epoch is not None:
        values.update(adapter_source_epoch=source_epoch, source_epoch_aware=True)
    rows.update(**values)
    management.refresh_from_db()
    return management


def expire_backoff(management) -> None:
    """Let the next attempt run as if the row's backoff had passed."""
    from netbox_nso_plugin.models import NSODeviceManagement

    NSODeviceManagement.objects.filter(pk=management.pk).update(link_retry_at=None)


class BehindClock:
    """The datetime module of an application host whose clock runs one hour behind the database clock."""

    UTC = datetime.UTC
    timedelta = datetime.timedelta

    class datetime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.datetime.now(tz) - datetime.timedelta(hours=1)


def clock_that_spends_the_deadline(pass_deadline: float):
    """A database clock whose second read lasts past *pass_deadline*, as a slow round trip under load does."""
    from netbox_nso_plugin import link_runner

    real = link_runner._db_clock
    calls = []

    def read():
        calls.append(1)
        if len(calls) == 2:
            time.sleep(max(0.0, pass_deadline - time.monotonic()) + 0.1)
        return real()

    return read


def deadline(seconds: float = 30) -> float:
    return time.monotonic() + seconds


class Gate:
    """Block one adapter request inside the far side until the test releases it."""

    def __init__(self, path_suffix="/link", method="PUT"):
        self.path_suffix = path_suffix
        self.method = method
        self.entered = threading.Event()
        self.release = threading.Event()
        self.armed = True

    def __call__(self, method, path, body):
        if self.armed and method == self.method and path.endswith(self.path_suffix):
            self.armed = False
            self.entered.set()
            if not self.release.wait(30):
                raise AssertionError("the gated adapter request was never released")


def backend_waits_on_lock(pid: int) -> bool:
    """Report whether the backend *pid* is waiting for a lock."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", [pid])
        row = cursor.fetchone()
    return row is not None and row[0] == "Lock"


def wait_for(probe, message: str, timeout: float = 15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if probe():
            return
        time.sleep(0.02)
    raise AssertionError(message)


class Worker:
    """Run one callable on its own thread and database connection; keep its result or error."""

    def __init__(self, work):
        self.work = work
        self.result = None
        self.error = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        try:
            self.result = self.work()
        except BaseException as exc:  # noqa: BLE001 (re-raised by join on the test thread)
            self.error = exc
        finally:
            connection.close()

    def start(self, case, *, release=()):
        """Start the thread. At *case* cleanup, set each *release* event, then join the thread."""
        case.addCleanup(self._finish, release)
        self.thread.start()
        return self

    def _finish(self, release=()):
        """Set each *release* event, then wait for the thread, so that it cannot outlive its test."""
        for event in release:
            event.set()
        self.thread.join(30)
        assert not self.thread.is_alive(), "the worker never finished"

    def wait_result(self, timeout: float = 30):
        self.thread.join(timeout)
        assert not self.thread.is_alive(), "the worker never finished"
        if self.error is not None:
            raise self.error
        return self.result
