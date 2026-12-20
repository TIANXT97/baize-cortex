"""Issue #97 phase 3: verify cortex_add guidance in the deployed Hermes adapter."""

import __future__
import ast
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any, Dict, List
from unittest import SkipTest

from tests._hermes_patch import apply_patch_once


def _tool_schema(source: str) -> List[Dict[str, Any]]:
    tree = ast.parse(source)
    methods = [
        method
        for node in tree.body
        if isinstance(node, ast.ClassDef)
        for method in node.body
        if isinstance(method, ast.FunctionDef) and method.name == "get_tool_schemas"
    ]
    assert len(methods) == 1
    adapter_class = ast.ClassDef(
        name="ActualAdapter",
        bases=[],
        keywords=[],
        body=[methods[0]],
        decorator_list=[],
    )
    module = ast.fix_missing_locations(ast.Module(body=[adapter_class], type_ignores=[]))
    namespace = {"List": List, "Dict": Dict, "Any": Any}
    exec(compile(module, "actual_hermes_tool_schema", "exec", flags=__future__.annotations.compiler_flag), namespace)
    return namespace["ActualAdapter"]().get_tool_schemas()


def _without_descriptions(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_descriptions(item) for key, item in value.items() if key != "description"}
    if isinstance(value, list):
        return [_without_descriptions(item) for item in value]
    return value


def test_issue97_stage3_patch_updates_tool_guidance_without_changing_contract():
    adapter_source = os.environ.get("BAIZE_HERMES_ADAPTER_SOURCE")
    if not adapter_source:
        raise SkipTest("set BAIZE_HERMES_ADAPTER_SOURCE to verify the deployed adapter source")

    source_path = Path(adapter_source)
    source = source_path.read_text(encoding="utf-8")
    assert "if not self._is_dm_scope(session_id):" in source
    assert "from baize.client.injection_budget import" in source
    before = _tool_schema(source)
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory) / "plugins" / "cortex" / "__init__.py"
        target.parent.mkdir(parents=True)
        shutil.copyfile(source_path, target)
        patch_path = Path(__file__).resolve().parents[1] / "deploy" / "hermes_plugin_issue97_stage3.patch"
        apply_patch_once(target, patch_path, "要记到某张项目卡")
        patched = target.read_text(encoding="utf-8")
        assert not apply_patch_once(target, patch_path, "要记到某张项目卡")
        assert target.read_text(encoding="utf-8") == patched
        after = _tool_schema(target.read_text(encoding="utf-8"))

    assert _without_descriptions(after) == _without_descriptions(before)
    assert len(after) == 1
    schema = after[0]
    assert schema["name"] == "cortex_add"
    assert "MEMORY.md 空间不足" not in schema["description"]
    assert "proj:<卡的id>" in schema["description"]
    assert "正文最开头" in schema["description"]
    assert "不要自己调接口或改数据库来改卡" in schema["description"]
    assert "正文中间提到卡名不算锚点" in schema["description"]
    assert "proj:general_decisions" in schema["description"]

    properties = schema["parameters"]["properties"]
    assert properties["content"]["type"] == "string"
    assert "2000 字符" in properties["content"]["description"]
    assert "proj:" not in properties["content"]["description"]
    assert properties["category"]["type"] == "string"
    assert properties["category"]["enum"] == ["fact", "preference", "rule", "lesson"]
    assert schema["parameters"]["required"] == ["content", "category", "reason"]
