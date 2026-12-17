"""授权后用 CPython 3.14 sys.remote_exec 执行;只验证已加载代码,不导入或替换插件。

仅构造隔离实例并使用内存 transport,不访问生产数据库、Outbox 或模型。
结果只写到本项目 docs/test-results/issue108/deployed-hermes-inprocess.json。
"""
import json
import os
from pathlib import Path
import sys
from datetime import datetime, timezone


ROOT = Path("/data/baize-cortex")
ADAPTER = Path("/data/home/.hermes/plugins/cortex/__init__.py")
OUTPUT = ROOT / "docs/test-results/issue108/deployed-hermes-inprocess.json"


def probe():
    cmdline = Path("/proc/self/cmdline").read_bytes()
    assert b"hermes" in cmdline and b"gateway" in cmdline
    loaded = [
        module for module in list(sys.modules.values())
        if getattr(module, "__file__", None)
        and Path(module.__file__).resolve() == ADAPTER
        and hasattr(module, "CortexProvider")
    ]
    assert loaded, "adapter has not been loaded by this process"
    client_module = sys.modules["baize.client.plugin"]
    assert Path(client_module.__file__).resolve() == ROOT / "baize/client/plugin.py"
    checks = {}
    name = "合成星桥工程一零八"
    decision = "10.23.45.67 fictional108@example.invalid /srv/synthetic108/private"
    fact = "合成私有事实 192.168.108.9"
    rule = "不确定时明确说明。"
    packet = {"scope": "group", "living_states": [{
        "entity_id": "proj:synthetic108", "display_name": name,
        "current_decision": decision,
        "metadata": {"visibility": "group_ok", "aliases": ["合成别名"],
                     "facts": [{"id": 1081, "text": fact}]},
    }]}

    class SyntheticClient:
        def __init__(self):
            self.calls = 0

        def recall_scoped(self, *args, **kwargs):
            self.calls += 1
            return packet

    for index, module in enumerate(loaded):
        provider_type = module.CortexProvider
        assert "_is_dm_scope" in provider_type.prefetch.__code__.co_names
        adapter = provider_type.__new__(provider_type)
        adapter._session_id = "issue108-isolated-probe"
        synthetic = SyntheticClient()
        adapter._client = synthetic
        for chat_type in ("group", "forum", "channel", None, "", "unknown", 0, []):
            adapter._scopes = client_module.SessionScopes()
            adapter._scopes.bind(adapter._session_id, chat_type)
            adapter._last_recalled = [{"content": "stale synthetic memory"}]
            assert adapter.prefetch(name) == ""
            assert adapter._last_recalled == []
        assert synthetic.calls == 0
        checks[f"adapter_{index}_non_dm_final_render_empty"] = True
        adapter._scopes.bind(adapter._session_id, "dm")
        rendered = adapter.prefetch(name)
        assert name in rendered and decision in rendered and fact in rendered
        assert synthetic.calls == 1
        assert adapter.prefetch(name, session_id="issue108-unbound") == ""
        checks[f"adapter_{index}_dm_final_render_preserved"] = True

        client = client_module.CortexClient.__new__(client_module.CortexClient)
        client._session_id = adapter._session_id
        client._scopes = client_module.SessionScopes()
        client._token = None
        client._resident_url = "http://synthetic.invalid/v1/resident"
        client._recall_url = "http://synthetic.invalid/v1/recall"
        client._resident_cache = {}
        client._timeout = 1
        calls = []

        def recall_transport(url, body, headers, timeout):
            calls.append(body)
            return 200, packet, {}

        client._transport = recall_transport
        for chat_type in ("group", None, "", "unknown"):
            client._scopes = client_module.SessionScopes()
            client.bind_session(client._session_id, chat_type)
            assert client.prefetch(name, as_text=True) == ""
        assert calls == []
        client.bind_session(client._session_id, "dm")
        assert decision in client.prefetch(name, as_text=True)
        assert calls[-1]["scope"] == "dm"
        checks[f"client_{index}_non_dm_blocked_dm_preserved"] = True

        def resident_transport(url, headers, timeout):
            if "scope=dm" in url:
                return 200, {"scope": "dm", "title": client_module.RESIDENT_TITLE,
                             "text": decision}, {}
            return 200, {"scope": "group", "title": decision, "text": decision, "rules": [
                {"id": 1081, "scope": "group_ok", "text": rule},
                {"id": 1082, "scope": "group_ok", "text": decision},
                {"id": 1083, "scope": "dm", "text": "合成私有规则"},
            ]}, {}

        client._get_transport = resident_transport
        adapter._client = client
        adapter._scopes = client._scopes
        assert decision in adapter.system_prompt_block()
        client.bind_session(client._session_id, "group")
        assert adapter.system_prompt_block() == f"{client_module.RESIDENT_TITLE}\n- {rule}"
        client._resident_cache = {}
        client._get_transport = lambda *args: (200, {"text": decision, "rules": [
            {"id": 1081, "scope": "group_ok", "text": rule},
        ]}, {})
        assert adapter.system_prompt_block() == ""
        checks[f"adapter_{index}_resident_safety_and_scope_echo"] = True
    return {"loaded_adapter_modules": len(loaded), "checks": checks,
            "running_hermes_process_loaded_policy": "PASS"}


def main():
    report = {"pid": os.getpid(), "checked_at": datetime.now(timezone.utc).isoformat(),
              "production_objects_modified": False, "network_or_model_calls": 0,
              "production_db_or_outbox_writes": 0}
    try:
        report.update(probe())
    except Exception as error:
        report.update({"running_hermes_process_loaded_policy": "FAIL",
                       "error_type": type(error).__name__})
    OUTPUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


main()
