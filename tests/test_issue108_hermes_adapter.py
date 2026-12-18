"""对指定 Hermes 适配器应用部署补丁并验证渲染;不声称验证了运行进程。"""
import ast
import __future__
import logging
import os
from pathlib import Path
import shutil
import tempfile
from unittest import SkipTest

from baize.client.outbox import Outbox
from baize.client.injection_budget import InjectionLine, budget_injection_lines, configured_injection_max_chars
from baize.client.plugin import CortexClient, SessionScopes
from baize.core.resident import TITLE
from baize.core.visibility import SCOPE_DM
from tests._hermes_patch import apply_patch_once


def test_issue108_patch_is_forward_only_and_idempotent():
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory) / "plugins" / "cortex" / "__init__.py"
        target.parent.mkdir(parents=True)
        target.write_text(
            "class Provider:\n"
            "    def prefetch(self, query, *, session_id=\"\"):\n"
            "        self._last_recalled = []\n"
            "        if not query or len(query.strip()) < 2:\n"
            "            return \"\"\n",
            encoding="utf-8",
        )
        patch_path = Path(__file__).resolve().parents[1] / "deploy" / "hermes_plugin_issue108.patch"
        marker = "if not self._is_dm_scope(session_id):\n            return \"\""

        assert apply_patch_once(target, patch_path, marker)
        patched = target.read_text(encoding="utf-8")
        assert marker in patched
        assert not apply_patch_once(target, patch_path, marker)
        assert target.read_text(encoding="utf-8") == patched


def test_actual_adapter_rendering_with_patch_and_misbehaving_client():
    adapter_source = os.environ.get("BAIZE_HERMES_ADAPTER_SOURCE")
    if not adapter_source:
        raise SkipTest("set BAIZE_HERMES_ADAPTER_SOURCE to verify deployment adapter source")
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory) / "plugins" / "cortex" / "__init__.py"
        target.parent.mkdir(parents=True)
        shutil.copyfile(adapter_source, target)
        deploy_dir = Path(__file__).resolve().parents[1] / "deploy"
        for patch_name, marker in (
            ("hermes_plugin_issue108.patch", "if not self._is_dm_scope(session_id):\n            return \"\""),
            ("hermes_plugin_issue111.patch", "from baize.client.injection_budget import"),
        ):
            apply_patch_once(target, deploy_dir / patch_name, marker)
        tree = ast.parse(target.read_text(encoding="utf-8"))
        provider = next(node for node in tree.body if isinstance(node, ast.ClassDef))
        methods = [node for node in provider.body if isinstance(node, ast.FunctionDef) and node.name in ("prefetch", "_is_dm_scope", "system_prompt_block")]
        assert len(methods) == 3
        adapter_class = ast.ClassDef(name="ActualAdapter", bases=[], keywords=[], body=methods, decorator_list=[])
        module = ast.fix_missing_locations(ast.Module(body=[adapter_class], type_ignores=[]))
        namespace = {
            "SCOPE_DM": SCOPE_DM,
            "_DEFAULT_TIMEOUT": 5,
            "logger": logging.getLogger("test.issue108.adapter"),
            "InjectionLine": InjectionLine,
            "budget_injection_lines": budget_injection_lines,
            "configured_injection_max_chars": configured_injection_max_chars,
        }
        exec(compile(module, "actual_hermes_adapter_methods", "exec", flags=__future__.annotations.compiler_flag), namespace)
        adapter = namespace["ActualAdapter"]()
        adapter._session_id = "s"
        adapter._scopes = SessionScopes()

        class LeakyClient:
            def __init__(self):
                self.calls = 0

            def recall_scoped(self, *args, **kwargs):
                self.calls += 1
                return {"scope": "group", "living_states": [{
                    "entity_id": "proj:synthetic108", "display_name": "合成工程",
                    "current_decision": "10.23.45.67 fictional108@example.invalid /srv/synthetic108/private",
                    "metadata": {"visibility": "group_ok", "aliases": ["合成别名"], "facts": [{"id": 1, "text": "合成私有事实"}]},
                }]}

        leaky = LeakyClient()
        adapter._client = leaky
        for chat_type in ("group", None, "", "unknown", "forum", 0, []):
            adapter._scopes.bind("s", chat_type)
            adapter._last_recalled = [{"content": "stale"}]
            assert adapter.prefetch("合成工程") == ""
            assert adapter._last_recalled == []
        assert leaky.calls == 0
        adapter._scopes.bind("s", "dm")
        dm = adapter.prefetch("合成工程")
        assert "10.23.45.67" in dm and "合成私有事实" in dm
        assert leaky.calls == 1
        assert adapter.prefetch("合成工程", session_id="unbound") == ""
        client = CortexClient("http://testserver", None, "s", Outbox(os.path.join(directory, "outbox.jsonl")), get_transport=lambda *args: (200, {
            "scope": "group", "title": TITLE, "rules": [{"id": 1, "scope": "group_ok", "text": "不确定时明确说明。"}],
        }, {}))
        adapter._client = client
        adapter._scopes.bind("s", "group")
        assert adapter.system_prompt_block() == f"{TITLE}\n- 不确定时明确说明。"


if __name__ == "__main__":
    test_actual_adapter_rendering_with_patch_and_misbehaving_client()
    print("PASS actual Hermes adapter source + deployment patch rendering (not running-process verification)")
