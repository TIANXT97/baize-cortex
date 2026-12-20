"""Issue #100 phase 1: independently deployed Hermes adapter forwards session scope."""

import ast
import os
import shutil
import tempfile
from pathlib import Path
from unittest import SkipTest

from tests._hermes_patch import apply_patch_once


def test_deployed_adapter_scope_patch_forwards_scope_to_client_calls():
    adapter_source = os.environ.get("BAIZE_HERMES_ADAPTER_SOURCE")
    if not adapter_source:
        raise SkipTest("set BAIZE_HERMES_ADAPTER_SOURCE to verify the deployed adapter source")

    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory) / "plugins" / "cortex" / "__init__.py"
        target.parent.mkdir(parents=True)
        shutil.copyfile(adapter_source, target)
        patch_path = Path(__file__).resolve().parents[1] / "deploy" / "hermes_plugin_issue100_stage1.patch"
        assert apply_patch_once(target, patch_path, "scope=self._scopes.scope(sid)")
        patched = target.read_text(encoding="utf-8")
        tree = ast.parse(patched)

    provider = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "CortexProvider")
    methods = {node.name: node for node in provider.body if isinstance(node, ast.FunctionDef)}
    expected_calls = {
        "handle_tool_call": "cortex_add",
        "record_config_change": "record_config_change",
        "on_memory_write": "on_memory_write",
        "sync_turn": "sync_turn",
    }
    for method_name, target_name in expected_calls.items():
        calls = [
            node for node in ast.walk(methods[method_name])
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == target_name
            and any(keyword.arg == "scope" for keyword in node.keywords)
        ]
        assert calls, f"{method_name} does not pass a scope to {target_name}"
    explicit_call = next(
        node for node in ast.walk(methods["handle_tool_call"])
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "cortex_add"
    )
    assert any(keyword.arg == "session_id" for keyword in explicit_call.keywords)
