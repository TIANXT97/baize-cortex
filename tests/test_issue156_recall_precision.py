"""#156 短句的项目直达与文本兜底准入。"""
from contextlib import closing

import pytest

from baize.intelligence.recall_router import CognitiveRecallRouter
from baize.storage.db import init_db


@pytest.fixture
def router():
    with closing(init_db(":memory:")) as conn:
        router = CognitiveRecallRouter(conn)
        put = router.living.update_decision
        # 按抽检中的证据构造最小样本。决策里有「挂进」「路由」，两张卡各有一条含零散片段的事实。
        put("proj:mihomo", "Mihomo 出海与旁路由分流", "把专线挂进代理池，按路由规则分组", metadata={
            "aliases": ["mihomo", "旁路由", "分流", "三毛专线", "出海代理"],
        })
        put("proj:pirten_codex", "Pirten 直连 Codex 流水线", "直连模式", metadata={
            "aliases": ["pirten_codex", "Pirten", "pirten-codex"],
        })
        put("proj:baize_cortex", "白泽 Cortex 记忆服务", "继续维护记忆索引", metadata={
            "aliases": ["cortex", "白泽", "慢波蒸馏", "夜间整理"],
            "facts": [{"id": 1, "text": "每日额度按时刷新，开工前同步进度"}],
        })
        put("proj:hermes", "Hermes 助手", "消息转发", metadata={
            "facts": [{"id": 1, "text": "权限检查沿用旧方案"}],
        })
        put("proj:10router", "10router 路由管理", "路由池维护", metadata={"aliases": ["10router"]})
        yield router


@pytest.mark.parametrize(("query", "entity"), [
    ("Mihomo内核更新了？", "proj:mihomo"),
    ("没有违反codex的使用规则吧", "proj:pirten_codex"),
    ("10router 端点是多少", "proj:10router"),
    ("cortex接下来该做哪里了？", "proj:baize_cortex"),
])
def test_direct_project(router, query, entity):
    out = router.recall(query, scope="dm")
    assert out["strategy"] == "LIVING_STATE_DIRECT"
    assert out["confidence"] == 1.0
    assert out["state"]["entity_id"] == entity


def test_casefold_applies_to_an_alias_absent_from_the_display_name(router):
    router.living.update_decision("proj:street", "街道图示", "", metadata={"aliases": ["Straße"]})
    out = router.recall("STRASSE有变更吗", scope="dm")
    assert out["strategy"] == "LIVING_STATE_DIRECT"
    assert out["state"]["entity_id"] == "proj:street"


@pytest.mark.parametrize("query", ["AI", "MCP", "MCP有更新吗", "XY", "the", "Code", "mycodexhelper"])
def test_short_generic_or_partial_word_cannot_route_directly(router, query):
    router.living.update_decision("proj:bridge", "The AI MCP XY 桥接器", "", metadata={"aliases": ["XY"]})
    assert router.recall(query, scope="dm")["strategy"] != "LIVING_STATE_DIRECT"


@pytest.mark.parametrize(("display", "aliases"), [
    ("备用 ax7 设备", []),
    ("备用设备", ["edge_aX7"]),
])
def test_display_word_must_be_unique_across_current_cards(router, display, aliases):
    # 同卡重复不算冲突，另一张现役卡的展示名或复合别名里出现同词才算。
    put = router.living.update_decision
    put("proj:main", "主机 AX7", "", metadata={"aliases": ["AX7-primary"]})
    query = "检查Ax7状态"
    out = router.recall(query, scope="dm")
    assert out["strategy"] == "LIVING_STATE_DIRECT" and out["state"]["entity_id"] == "proj:main"
    put("proj:other", display, "", metadata={"aliases": aliases})
    for ambiguous in (query, "AX7"):
        assert router.recall(ambiguous, scope="dm")["strategy"] != "LIVING_STATE_DIRECT"
    router.conn.execute("UPDATE living_states SET status = 'ARCHIVED' WHERE entity_id = 'proj:other'")
    assert router.recall(query, scope="dm")["strategy"] == "LIVING_STATE_DIRECT"


@pytest.mark.parametrize("query", [
    "现在应该有额度了，能开工了吧。",
    "挂进去吧，勾选上仅在路由组使用，把glm5.3flash放进glm5.3flash那个组",
    "继续吧",
    "做吧",
])
def test_generic_evidence_does_not_select_a_project(router, query):
    out = router.recall(query, scope="dm")
    assert out["strategy"] != "DECISION_TEXT_MATCH"
    assert not [s for s in out["living_states"] if not s["provisional"]]


def test_permission_and_plan_fragments_do_not_identify_the_assistant(router):
    out = router.recall("软路由就是你做的，你有权限，去搞吧，按B方案去搞", scope="dm")
    assert "proj:hermes" not in {s["entity_id"] for s in out["living_states"]}


def test_contiguous_phrase_in_one_fact_still_qualifies_in_a_longer_query(router):
    router.living.update_decision("proj:ops", "运维手册", "", metadata={
        "facts": [{"id": 1, "text": "计划在中午重启服务并暂停同步"}],
    })
    out = router.recall("何时重启服务", scope="dm")
    assert out["strategy"] == "DECISION_TEXT_MATCH"
    assert out["confidence"] == 0.6
    assert out["state"]["entity_id"] == "proj:ops"
