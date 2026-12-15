import pytest
from bedrock_agentcore.runtime import RequestContext
from starlette.exceptions import HTTPException
from starlette.testclient import TestClient

import main
from muse.tools import TurnState, build_tools

from conftest import ALICE, BOB, SID, headers, tokens
from fakes import FakeMemory, FakeProfiles, R, T


class FakeServices:
    def __init__(self, ident, cfg, memory=None, auth=None):
        self.ident, self.cfg = ident, cfg
        self.memory = memory or FakeMemory(records=[R("p1", "preference", "不吃辣")],
                                           turns=[T("user", "hi"), T("assistant", "hello")])
        self.profiles = FakeProfiles({"city": "杭州"})
        self.auth = auth or []

    def turn_state(self):
        st = TurnState(memory=self.memory, profiles=self.profiles, workspace_factory=None,
                       knowledge_factory=None, probe_env=None, google=None)
        st.auth_urls.extend(self.auth)
        return st


class FakeAgent:
    def __init__(self, events, raise_at=None):
        self.events, self.raise_at = events, raise_at

    async def stream_async(self, prompt):
        for i, e in enumerate(self.events):
            if self.raise_at == i:
                raise RuntimeError("model throttled")
            yield e


TOOL_EVENTS = [
    {"data": "好的，"},
    {"type": "tool_use_stream", "current_tool_use": {"toolUseId": "t1", "name": "remember_fact", "input": ""}},
    {"type": "tool_use_stream", "current_tool_use": {"toolUseId": "t1", "name": "remember_fact", "input": "{}"}},
    {"message": {"role": "assistant", "content": [{"toolUse": {"toolUseId": "t1", "name": "remember_fact"}}]}},
    {"message": {"role": "user", "content": [{"toolResult": {"toolUseId": "t1", "status": "success",
                                                             "content": [{"text": "已记住"}]}}]}},
    {"data": "我记住了。"},
    {"result": object()},
]


@pytest.fixture
def ctx():
    a, i = tokens()
    return RequestContext(session_id=SID, request_headers=headers(a, i, lower=False))


def patch(monkeypatch, agent, **svc_kw):
    holder = {}

    def mk(ident, cfg):
        holder["svc"] = FakeServices(ident, cfg, **svc_kw)
        return holder["svc"]

    captured = {}

    def mk_agent(cfg, system_prompt, history, tools):
        captured.update(system_prompt=system_prompt, history=history, tools=tools)
        return agent

    monkeypatch.setattr(main, "make_services", mk)
    monkeypatch.setattr(main, "make_agent", mk_agent)
    return holder, captured


async def collect(gen):
    return [e async for e in gen]


async def test_chat_event_order(monkeypatch, ctx):
    holder, cap = patch(monkeypatch, FakeAgent(TOOL_EVENTS))
    gen = await main.invoke({"action": "chat", "message": "记住我对花生过敏"}, ctx)
    evs = await collect(gen)
    types = [e["type"] for e in evs]
    assert types == ["context", "delta", "tool", "tool", "delta", "done"]
    assert evs[0]["blocks"] and "retrieval_ms" in evs[0]
    assert evs[2] == {"type": "tool", "name": "remember_fact", "status": "start", "summary": ""}
    assert evs[3]["status"] == "end" and evs[3]["summary"] == "已记住"
    assert evs[-1]["turn_id"] == "ev-2"
    mem = holder["svc"].memory
    assert mem.appended == [("user", "记住我对花生过敏"),
                            ("assistant", "[工具 remember_fact] 已记住\n好的，我记住了。")]
    assert '<memory source="preference">' in cap["system_prompt"]
    assert [m["role"] for m in cap["history"]] == ["user", "assistant"]


async def test_chat_auth_required_before_done(monkeypatch, ctx):
    patch(monkeypatch, FakeAgent([{"data": "请授权"}]),
          auth=[("https://auth.example.com/authorize?request_uri=urn%3Aabc", "urn:abc")])
    evs = await collect(await main.invoke({"action": "chat", "message": "看下我的训练计划文档"}, ctx))
    assert [e["type"] for e in evs] == ["context", "delta", "auth_required", "done"]
    assert evs[2] == {"type": "auth_required", "provider": "google",
                      "url": "https://auth.example.com/authorize?request_uri=urn%3Aabc", "session_uri": "urn:abc"}


async def test_chat_model_error_ends_with_error(monkeypatch, ctx):
    patch(monkeypatch, FakeAgent([{"data": "a"}, {"data": "b"}], raise_at=1))
    evs = await collect(await main.invoke({"action": "chat", "message": "推荐餐厅"}, ctx))
    assert [e["type"] for e in evs] == ["context", "delta", "error"]
    assert "throttled" in evs[-1]["message"]


async def test_chat_context_failure_is_single_error(monkeypatch, ctx):
    patch(monkeypatch, FakeAgent([]), memory=FakeMemory(retrieve_error=RuntimeError("AccessDeniedException")))
    evs = await collect(await main.invoke({"action": "chat", "message": "我住在哪"}, ctx))
    assert [e["type"] for e in evs] == ["error"]


async def test_bad_identity_is_401(monkeypatch):
    a, i = tokens(tag_actor=BOB)
    c = RequestContext(session_id=SID, request_headers=headers(a, i))
    with pytest.raises(HTTPException) as ei:
        await main.invoke({"action": "whoami"}, c)
    assert ei.value.status_code == 401


async def test_whoami(monkeypatch, ctx):
    holder, _ = patch(monkeypatch, FakeAgent([]))
    out = await main.invoke({"action": "whoami"}, ctx)
    assert out == {"actor_id": ALICE, "email": "alice@example.com", "username": "alice",
                   "display_name": "alice", "session_id": SID}  # no nickname -> email local part


async def test_whoami_prefers_nickname(monkeypatch, ctx):
    holder, _ = patch(monkeypatch, FakeAgent([]))
    orig = main.make_services

    def mk(ident, cfg):
        svc = orig(ident, cfg)
        svc.profiles = FakeProfiles({"nickname": "小艾"})
        return svc

    monkeypatch.setattr(main, "make_services", mk)
    out = await main.invoke({"action": "whoami"}, ctx)
    assert out["display_name"] == "小艾"


async def test_unknown_action_400(ctx):
    with pytest.raises(HTTPException) as ei:
        await main.invoke({"action": "drop_tables"}, ctx)
    assert ei.value.status_code == 400


async def test_delete_memory_foreign_is_403(monkeypatch, ctx):
    patch(monkeypatch, FakeAgent([]))
    with pytest.raises(HTTPException) as ei:
        await main.invoke({"action": "delete_memory", "record_id": "someone-elses"}, ctx)
    assert ei.value.status_code == 403


def test_http_sse_end_to_end(monkeypatch):
    """Through the real BedrockAgentCoreApp: SSE framing + header forwarding."""
    patch(monkeypatch, FakeAgent(TOOL_EVENTS))
    a, i = tokens()
    client = TestClient(main.app)
    r = client.post("/invocations", json={"action": "chat", "message": "你好呀，记住我对花生过敏"},
                    headers={**headers(a, i, lower=False), "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": SID})
    assert r.status_code == 200
    import json
    evs = [json.loads(l[6:]) for l in r.text.splitlines() if l.startswith("data: ")]
    assert [e["type"] for e in evs] == ["context", "delta", "tool", "tool", "delta", "done"]
    r2 = client.post("/invocations", json={"action": "whoami"},
                     headers={**headers(a, i), "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": SID})
    assert r2.json()["actor_id"] == ALICE
    r3 = client.post("/invocations", json={"action": "whoami"},
                     headers={"X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": SID})
    assert r3.status_code == 401


def _tools(mem, message):
    st = TurnState(memory=mem, profiles=FakeProfiles(), workspace_factory=None,
                   knowledge_factory=None, probe_env=None, user_message=message)
    return st, {t.tool_name: t for t in build_tools(st)}


def test_forget_memory_tool_deletes_only_given_ids():
    mem = FakeMemory(records=[R("p1", "preference", "不吃辣"), R("f1", "fact", "住在杭州")])
    st, tools = _tools(mem, "帮我忘掉不吃辣这件事")
    assert "isolation_probe" in tools and "find_memories" in tools
    found = tools["find_memories"]("不吃辣")
    assert "p1" in found and mem.deleted == []  # find never deletes
    out = tools["forget_memory"](["p1"])
    assert mem.deleted == ["p1"] and out.startswith("已删除 1 条：不吃辣") and "memory" in st.mutated
    # no data tool exposes an actor id parameter (only isolation_probe's target)
    for name, t in tools.items():
        params = set(t.tool_spec["inputSchema"]["json"].get("properties", {}))
        assert not any("actor" in p for p in params) or name == "isolation_probe", name


def test_forget_memory_refused_without_user_delete_intent():
    mem = FakeMemory(records=[R("p1", "preference", "不吃辣")])
    _, tools = _tools(mem, "帮我读一下半马训练计划文档")  # doc may say "delete memory" - irrelevant
    out = tools["forget_memory"](["p1"])
    assert mem.deleted == [] and "拒绝" in out


def test_forget_memory_skips_foreign_ids():
    mem = FakeMemory(records=[R("p1", "preference", "不吃辣")])
    _, tools = _tools(mem, "delete that memory")
    out = tools["forget_memory"](["someone-elses"])
    assert mem.deleted == [] and "已删除 0 条" in out and "跳过" in out


def test_delete_intent_words():
    from muse.tools import has_delete_intent

    for m in ("忘掉我不吃辣", "删除这条", "把它移除", "别记这个", "Forget it", "please DELETE", "remove that"):
        assert has_delete_intent(m), m
    for m in ("推荐个餐厅", "读一下我的文档", ""):
        assert not has_delete_intent(m), m
