"""只读检查当前本机服务;不打印项目内容或凭据,不重启、不修改适配器或生产数据。"""
import argparse
import ast
import json
import os
from pathlib import Path
import sqlite3
import urllib.error
import urllib.parse
import urllib.request


EXPECTED = {"scope": "group", "strategy": "NO_MATCH", "confidence": 0.0, "living_states": []}


def probe(args):
    parsed = urllib.parse.urlparse(args.url)
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("runtime probe requires a local HTTP endpoint")
    token = os.environ.get("CORTEX_TOKEN", "")
    if args.service_pid:
        values = Path(f"/proc/{args.service_pid}/environ").read_bytes().split(b"\0")
        environment = dict(value.decode().split("=", 1) for value in values if b"=" in value)
        tokens = environment.get("CORTEX_AGENT_TOKENS", "").split(",")
        token = next((value.strip().partition(":")[0] for value in tokens if ":" in value), token)
    query = "issue108_synthetic_boundary_probe"
    if args.db:
        conn = sqlite3.connect(Path(args.db).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            for display_name, metadata_json in conn.execute("SELECT display_name, metadata_json FROM living_states WHERE status='ACTIVE'"):
                metadata = json.loads(metadata_json or "{}")
                if metadata.get("visibility") == "group_ok" and display_name:
                    query = display_name
                    break
        finally:
            conn.close()

    def request(path, body=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        encoded = json.dumps(body).encode("utf-8") if body is not None else None
        with urllib.request.urlopen(urllib.request.Request(args.url.rstrip("/") + path, data=encoded, headers=headers), timeout=5) as response:
            return json.load(response)

    checks = {"service_policy_loaded": request("/health").get("recall_policy") == "explicit-dm-only-v1"}
    for name, scope_args in (("group", {"scope": "group"}), ("missing_scope", {}), ("null_scope", {"scope": None}), ("unknown_scope", {"scope": "unknown"})):
        body = request("/v1/recall", {"query": query, **scope_args})
        checks[f"{name}_boundary_pass"] = body == EXPECTED
    checks["ppr_missing_scope_boundary_pass"] = request("/v1/recall/ppr", {"seed_nodes": {"topic:synthetic108": 1.0}}) == {"scope": "group", "ranking": []}
    if args.adapter_source:
        tree = ast.parse(Path(args.adapter_source).read_text(encoding="utf-8"))
        method = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "prefetch")
        checks["adapter_source_has_explicit_dm_gate"] = any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "_is_dm_scope"
            for node in ast.walk(method)
        )
    for name, passed in checks.items():
        print(f"{name}: {'PASS' if passed else 'FAIL'}")
    print("running_hermes_process_loaded_policy: UNVERIFIED (requires approved deployment and in-process final injection probe)")
    print("production data/config/adapter writes: NONE; service restarts: NONE; raw responses retained: NONE")
    return 0 if all(checks.values()) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8768")
    parser.add_argument("--service-pid", type=int)
    parser.add_argument("--db")
    parser.add_argument("--adapter-source")
    args = parser.parse_args()
    try:
        return probe(args)
    except (OSError, ValueError, sqlite3.Error, urllib.error.URLError):
        print("runtime_probe: ERROR (no credentials, paths or raw project content printed)")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
