# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 Marcin Zieba <marcinpsk@gmail.com>
"""#1930 AC10: the old link path is gone, and only a claim can reach the record."""

from __future__ import annotations

import ast
from pathlib import Path

from django.test import SimpleTestCase

_PACKAGE = Path(__file__).resolve().parents[1]


class TestOldLinkPathIsDeleted(SimpleTestCase):
    def test_the_attempt_fence_and_the_commit_callback_are_gone(self):
        from netbox_nso_plugin import adapter_client, management_lifecycle, models, signals, sync_cache

        gone = {
            signals: (
                "_start_link_attempt",
                "_record_link_error",
                "_sync_committed_scope_to_adapter",
                "_link_to_adapter",
                "_onboard_into_adapter",
                "_sync_source_change",
                "_queue_scope_sync",
                "sync_scope_to_adapter",
                "LINK_NOT_RECORDED",
                "offboard_device_from_adapter",
                "remember_adapter_source",
            ),
            sync_cache: ("reconcile_device_links", "_flag_link_error", "_broken_links", "_classify"),
            management_lifecycle: ("push_management_control", "_update_management_control", "_prepare_source_fence"),
            adapter_client: (
                "onboard_device",
                "patch_device",
                "set_scope",
                "set_control_state",
                "sync_notify",
                "delete_device",
            ),
        }
        for module, names in gone.items():
            for name in names:
                with self.subTest(module=module.__name__, name=name):
                    self.assertFalse(hasattr(module, name))
        field_names = {field.name for field in models.NSODeviceManagement._meta.get_fields()}
        self.assertFalse({"adapter_link_attempt", "adapter_link_outcome_attempt"} & field_names)


class TestClaimedLinkTypeConstraint(SimpleTestCase):
    def test_only_the_claim_builds_a_claimed_link(self):
        constructions = []
        for path in _PACKAGE.rglob("*.py"):
            if "tests" in path.relative_to(_PACKAGE).parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef):
                    for call in ast.walk(node):
                        if (
                            isinstance(call, ast.Call)
                            and isinstance(call.func, ast.Name)
                            and call.func.id == "ClaimedLink"
                        ):
                            constructions.append((path.name, node.name))
        self.assertEqual(constructions, [("link_runner.py", "_claim_locked")])

    def test_the_record_takes_a_claimed_link(self):
        import inspect

        from netbox_nso_plugin import link_runner

        parameter = inspect.signature(link_runner._record).parameters["claimed"]
        self.assertEqual(parameter.annotation, "ClaimedLink")
