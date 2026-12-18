"""Issue #111: verify the independently deployed Hermes renderer uses the budget."""

import ast
import __future__
import logging
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from unittest import SkipTest

from baize.client.injection_budget import InjectionLine, budget_injection_lines, configured_injection_max_chars
from baize.core.visibility import SCOPE_DM


def test_deployed_adapter_budget_patch_renders_only_budgeted_lines(monkeypatch):
    adapter_source = os.environ.get("BAIZE_HERMES_ADAPTER_SOURCE")
    if not adapter_source:
        raise SkipTest("set BAIZE_HERMES_ADAPTER_SOURCE to verify the deployed adapter source")

    monkeypatch.setenv("CORTEX_INJECT_MAX_CHARS", "220")
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory) / "plugins" / "cortex" / "__init__.py"
        target.parent.mkdir(parents=True)
        shutil.copyfile(adapter_source, target)
        patch_path = Path(__file__).resolve().parents[1] / "deploy" / "hermes_plugin_issue111.patch"
        result = subprocess.run(
            ["patch", "--batch", "--fuzz=0", "-p1", "-i", str(patch_path)],
            cwd=directory,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        tree = ast.parse(target.read_text(encoding="utf-8"))
        provider = next(node for node in tree.body if isinstance(node, ast.ClassDef))
        methods = [
            node for node in provider.body
            if isinstance(node, ast.FunctionDef) and node.name in ("prefetch", "_is_dm_scope")
        ]
        adapter_class = ast.ClassDef(
            name="ActualAdapter",
            bases=[],
            keywords=[],
            body=methods,
            decorator_list=[],
        )
        module = ast.fix_missing_locations(ast.Module(body=[adapter_class], type_ignores=[]))
        namespace = {
            "SCOPE_DM": SCOPE_DM,
            "_DEFAULT_TIMEOUT": 5,
            "logger": logging.getLogger("test.issue111.adapter"),
            "InjectionLine": InjectionLine,
            "budget_injection_lines": budget_injection_lines,
            "configured_injection_max_chars": configured_injection_max_chars,
        }
        exec(compile(module, "actual_hermes_adapter_methods", "exec", flags=__future__.annotations.compiler_flag), namespace)
        adapter = namespace["ActualAdapter"]()
        adapter._session_id = "dm"

        class FakeScopes:
            def scope(self, session_id):
                return SCOPE_DM

        class FakeClient:
            def recall_scoped(self, *args, **kwargs):
                return {
                    "scope": "dm",
                    "living_states": [
                        {
                            "entity_id": f"proj:{card}",
                            "display_name": card,
                            "current_decision": f"定案{card}",
                            "metadata": {"facts": [
                                {"id": index, "text": f"{card}事实-{index}-" + ("内容" * 12)}
                                for index in range(20)
                            ]},
                        }
                        for card in ("甲", "乙", "丙")
                    ],
                }

        adapter._scopes = FakeScopes()
        adapter._client = FakeClient()
        text = adapter.prefetch("项目")

    assert len(text) <= 220
    assert all(f"定案{card}" in text for card in ("甲", "乙", "丙"))
    assert len(adapter._last_recalled) == len(text.splitlines())


if __name__ == "__main__":
    print("SKIP unless BAIZE_HERMES_ADAPTER_SOURCE is set")
