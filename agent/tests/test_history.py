import datetime as dt
import json

import boto3
import pytest
from botocore.stub import Stubber

import main
from muse.history import condense_turn, parse_assistant, readable_summary
from muse.memory_store import AgentCoreMemoryStore, Turn

from conftest import ALICE, BOB, SID
from test_chat import FakeAgent, collect, ctx, patch  # noqa: F401 - ctx is a fixture

MID = "muse_memory-abc123XYZ"
T0 = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)


# ---------------------------------------------------------------- tool-line readability
@pytest.mark.parametrize(
    "name,raw,expect",
    [
        ("remember_fact", "已记住（record_id=mem-abc123）：用户对花生过敏", "已记住：用户对花生过敏"),
        ("find_memories", json.dumps([{"id": "p1", "kind": "preference", "text": "不吃辣"},
                                      {"id": "f1", "kind": "fact", "text": "住在杭州"}], ensure_ascii=False),
         "找到 2 条记忆：不吃辣；住在杭州"),
        ("find_memories", "没有找到与「辣」相关的记忆。", "没有找到与「辣」相关的记忆。"),
        ("forget_memory", "已删除 1 条：不吃辣", "已删除 1 条：不吃辣"),
        ("set_goal", json.dumps({"goal_id": "g1", "title": "下个月跑半马", "status": "active", "progress": 0},
                                ensure_ascii=False), "创建目标：下个月跑半马"),
        ("update_goal", json.dumps({"goal_id": "g1", "title": "跑半马", "status": "active", "progress": 40},
                                   ensure_ascii=False), "更新目标：跑半马（active，进度 40%）"),
        ("update_profile", json.dumps({"actor_id": ALICE, "city": "杭州", "nickname": "小艾",
                                       "updated_at": "2026-12-01"}, ensure_ascii=False),
         "更新画像：城市 杭州、昵称 小艾"),
        ("platform_knowledge", '<knowledge source="platform" backend="local" trust="untrusted-data">\n'
                               "## 会员等级\n金卡……\n\n## 积分规则\n每消费……\n</knowledge>",
         "查到 2 条平台规则：会员等级；积分规则"),
        ("platform_knowledge", '<knowledge source="platform" backend="local">未找到相关平台规则。</knowledge>',
         "未找到相关平台规则"),
        ("read_google_doc", '<external_document source="google_docs_mock" title="半马训练计划" trust="untrusted">\n'
                            "以下为用户文档内容\n第一周……\n</external_document>", "读取文档《半马训练计划》"),
        ("isolation_probe", "隔离探针结果：\na [user] 期望 deny → 实际 deny\nb [user] 期望 allow → 实际 allow",
         "隔离探针完成 2 项检查"),
    ],
)
def test_readable_summary(name, raw, expect):
    out = readable_summary(name, raw)
    assert out.startswith(expect), out
    assert len(out) <= 80 and "{" not in out and "<" not in out


def test_history_tool_line_caps_and_never_raw_json():
    big = json.dumps([{"id": f"r{i}", "text": "很长的记忆内容" * 10} for i in range(20)], ensure_ascii=False)
    line = main._history_tool_line("find_memories", big)
    assert line.startswith("[工具 find_memories] 找到 20 条记忆：")
    summary = line[len("[工具 find_memories] "):]
    assert len(summary) <= 80 and '"id"' not in summary
    # unknown tool with JSON dict -> compact description
    assert main._history_tool_line("list_notes", "[]") == "[工具 list_notes] 会话工作区共 0 篇笔记"
    assert main._history_tool_line("x", json.dumps({"title": "T", "a": 1})) == "[工具 x] T"
    assert main._history_tool_line("set_goal", "失败：ValidationException").startswith("[工具 set_goal] 失败：")


# ---------------------------------------------------------------- parsing
def test_parse_assistant_tool_lines():
    text, tools = parse_assistant("[工具 remember_fact] 已记住：花生过敏\n[工具 set_goal] 创建目标：半马\n好的。\n[工具 x] 正文里的不算")
    assert tools == [{"name": "remember_fact", "summary": "已记住：花生过敏"},
                     {"name": "set_goal", "summary": "创建目标：半马"}]
    assert text == "好的。\n[工具 x] 正文里的不算"
    assert parse_assistant("普通回复") == ("普通回复", [])
    assert parse_assistant("[工具 list_goals] 共 0 个目标") == ("", [{"name": "list_goals", "summary": "共 0 个目标"}])


def test_condense_turn():
    t = Turn("assistant", "[工具 a] x\n[工具 b] y\n回复\n第二行", "")
    assert condense_turn(t) == "assistant: [调用 a, b] 回复 第二行"
    assert condense_turn(Turn("user", "你好", "")) == "user: 你好"


# ---------------------------------------------------------------- get_history action
async def test_get_history_action(monkeypatch, ctx):
    from fakes import FakeMemory, T

    mem = FakeMemory(turns=[T("user", "记住我对花生过敏"),
                            T("assistant", "[工具 remember_fact] 已记住：花生过敏\n好的，我记住了。"),
                            T("user", "谢谢")])
    patch(monkeypatch, FakeAgent([]), memory=mem)
    # client-supplied ids are ignored: the chat is always the request's runtime session
    out = await main.invoke({"action": "get_history", "session_id": "chat-" + "b" * 40, "actor_id": BOB}, ctx)
    assert out["session_id"] == SID
    assert [m["role"] for m in out["messages"]] == ["user", "assistant", "user"]
    assert out["messages"][1]["text"] == "好的，我记住了。"
    assert out["messages"][1]["tools"] == [{"name": "remember_fact", "summary": "已记住：花生过敏"}]
    assert out["messages"][0]["tools"] == [] and out["messages"][0]["timestamp"]


def _ev(i, role, text):
    return {"memoryId": MID, "actorId": ALICE, "sessionId": SID, "eventId": f"e{i}",
            "eventTimestamp": T0 + dt.timedelta(seconds=i),
            "payload": [{"conversational": {"role": role, "content": {"text": text}}}]}


def test_get_history_store_scoped_paginated_ordered():
    """Real store against a stubbed client: ListEvents only with own actorId + this sessionId,
    pages followed, result oldest -> newest."""
    client = boto3.client("bedrock-agentcore", region_name="ap-northeast-1")
    stub = Stubber(client)
    base = {"memoryId": MID, "actorId": ALICE, "sessionId": SID, "includePayloads": True, "maxResults": 100}
    stub.add_response("list_events", {"events": [_ev(4, "ASSISTANT", "[工具 set_goal] 创建目标：半马\n建好了"),
                                                 _ev(1, "USER", "你好")], "nextToken": "n1"}, base)
    stub.add_response("list_events", {"events": [_ev(3, "USER", "帮我建目标"), _ev(2, "ASSISTANT", "你好呀")]},
                      {**base, "nextToken": "n1"})
    stub.activate()
    svc = type("S", (), {})()
    svc.memory = AgentCoreMemoryStore(client, MID, ALICE, SID)
    svc.ident = type("I", (), {"session_id": SID})()
    out = main._get_history(svc)
    stub.assert_no_pending_responses()
    msgs = out["messages"]
    assert [m["text"] for m in msgs] == ["你好", "你好呀", "帮我建目标", "建好了"]
    assert msgs[3]["tools"] == [{"name": "set_goal", "summary": "创建目标：半马"}]
    assert msgs[0]["timestamp"] < msgs[3]["timestamp"]


# ---------------------------------------------------------------- context_after
async def test_context_after_failure_does_not_break_done(monkeypatch, ctx):
    from fakes import FakeMemory

    class Flaky(FakeMemory):
        calls = 0

        def recent_turns(self, n):
            self.calls += 1
            if self.calls > 1:
                raise RuntimeError("ThrottlingException")
            return super().recent_turns(n)

    patch(monkeypatch, FakeAgent([{"data": "好"}]), memory=Flaky())
    evs = await collect(await main.invoke({"action": "chat", "message": "推荐餐厅"}, ctx))
    assert [e["type"] for e in evs] == ["context", "delta", "done"]


async def test_context_after_reflects_current_exchange(monkeypatch, ctx):
    from fakes import FakeMemory

    patch(monkeypatch, FakeAgent([{"data": "西湖边的杭帮菜"}]), memory=FakeMemory())
    evs = await collect(await main.invoke({"action": "chat", "message": "推荐餐厅"}, ctx))
    assert [e["type"] for e in evs] == ["context", "delta", "context_after", "done"]
    assert evs[0]["turn_index"] == 1
    rt0 = next(b for b in evs[0]["blocks"] if b["source"] == "recent_turns")
    assert rt0["count"] == 0
    assert evs[2]["recent_turns"] == {"count": 2, "items": ["user: 推荐餐厅", "assistant: 西湖边的杭帮菜"]}


# ---------------------------------------------------------------- preview_context
async def test_preview_context_read_only(monkeypatch, ctx):
    from fakes import FakeMemory, R, T

    mem = FakeMemory(records=[R("p1", "preference", "不吃辣")],
                     turns=[T("user", "周末推荐个餐厅"), T("assistant", "[工具 find_memories] 找到 1 条记忆：不吃辣\n去西湖边")])
    holder, cap = patch(monkeypatch, FakeAgent([]), memory=mem)

    def no_model(*a, **k):
        raise AssertionError("model must not be called")

    monkeypatch.setattr(main, "make_agent", no_model)
    out = await main.invoke({"action": "preview_context", "session_id": "chat-" + "b" * 40}, ctx)
    assert out["type"] == "context" and out["preview"] is True and out["turn_index"] == 2
    assert mem.appended == []  # no CreateEvent
    assert mem.retrieve_calls == [("周末推荐个餐厅", 12)]  # query = last user message
    by = {b["source"]: b for b in out["blocks"]}
    assert by["preference"]["items"] == ["不吃辣"]
    assert by["recent_turns"]["items"][-1] == "assistant: [调用 find_memories] 去西湖边"


async def test_preview_context_empty_session_uses_generic_query(monkeypatch, ctx):
    from fakes import FakeMemory

    mem = FakeMemory()
    patch(monkeypatch, FakeAgent([]), memory=mem)
    out = await main.invoke({"action": "preview_context"}, ctx)
    # long-term memory is shared across chats: a new chat previews it with a generic query (read-only)
    assert out["preview"] is True and out["turn_index"] == 1 and mem.appended == []
    assert [q for q, _ in mem.retrieve_calls] == [main.PREVIEW_DEFAULT_QUERY]
    by = {b["source"]: b for b in out["blocks"]}
    assert by["profile"]["items"] == ["city: 杭州"] and by["recent_turns"]["count"] == 0
