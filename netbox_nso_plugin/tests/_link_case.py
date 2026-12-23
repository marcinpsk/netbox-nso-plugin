# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""Fixtures for tests that start from a management row linked to the adapter."""

from __future__ import annotations


def mark_link_served(management, *, adapter_device_id=None, source_epoch=1):
    """Make a fixture row start from a linked row: the adapter device id and source epoch a link leaves.

    ``source_epoch=None`` leaves the row's source epoch as it is (an epoch-unaware row).
    """
    from netbox_nso_plugin.models import NSODeviceManagement

    values = {}
    if adapter_device_id is not None:
        values["adapter_device_id"] = adapter_device_id
    if adapter_device_id is not None and source_epoch is not None:
        values.update(adapter_source_epoch=source_epoch, source_epoch_aware=True)
    if values:
        NSODeviceManagement.objects.filter(pk=management.pk).update(**values)
    management.refresh_from_db()
    return management
