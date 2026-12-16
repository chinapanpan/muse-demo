import datetime as dt

import boto3
import pytest
from botocore.stub import ANY, Stubber

from muse.memory_store import (
    AgentCoreMemoryStore,
    MemoryStoreError,
    OwnershipError,
    kind_for_namespace,
)

from conftest import ALICE, BOB, SID

MID = "muse_memory-abc123XYZ"
def R(x):
    return "mem-" + x.ljust(40, "0")


T0 = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)


def rec(rid, ns, text, score=None):
    r = {"memoryRecordId": R(rid), "content": {"text": text}, "memoryStrategyId": "s1",
         "namespaces": [ns], "createdAt": T0}
    if score is not None:
        r["score"] = score
    return r


@pytest.fixture
def store():
    client = boto3.client("bedrock-agentcore", region_name="ap-northeast-1")
    stub = Stubber(client)
    stub.activate()
    yield AgentCoreMemoryStore(client, MID, ALICE, SID), stub
    stub.deactivate()


def test_kind_mapping():
    assert kind_for_namespace(ALICE, f"/u/{ALICE}/facts") == "fact"
    assert kind_for_namespace(ALICE, f"/u/{ALICE}/preferences/") == "preference"
    assert kind_for_namespace(ALICE, f"/u/{ALICE}/episodes") == "episode"
    assert kind_for_namespace(ALICE, f"/u/{ALICE}/reflections") == "episode"
    assert kind_for_namespace(ALICE, f"/u/{ALICE}/explicit") == "explicit"
    assert kind_for_namespace(ALICE, f"/u/{BOB}/facts") is None
    assert kind_for_namespace(ALICE, f"/u/{ALICE}x/facts") is None
    assert kind_for_namespace(ALICE, f"/users/{ALICE}/facts") is None


def test_retrieve_single_subtree_call_and_filters_foreign(store):
    s, stub = store
    stub.add_response(
        "retrieve_memory_records",
        {"memoryRecordSummaries": [
            rec("r1", f"/u/{ALICE}/facts", "住在杭州", 0.5),
            rec("r2", f"/u/{ALICE}/preferences", "不吃辣", 0.9),
            rec("r3", f"/u/{BOB}/facts", "bob 的秘密", 0.99),
        ]},
        {"memoryId": MID, "namespacePath": f"/u/{ALICE}/",
         "searchCriteria": {"searchQuery": "吃饭", "topK": 10}, "maxResults": 10},
    )
    out = s.retrieve("吃饭", top_k=10)
    stub.assert_no_pending_responses()
    assert [(r.id, r.kind) for r in out] == [(R("r2"), "preference"), (R("r1"), "fact")]


def test_retrieve_error_surfaces(store):
    s, stub = store
    stub.add_client_error("retrieve_memory_records", "AccessDeniedException", "denied", 403)
    with pytest.raises(MemoryStoreError) as ei:
        s.retrieve("x")
    assert ei.value.code == "AccessDeniedException"


def _stub_list_all(stub, per_ns):
    # single subtree listing over /u/{actorId}/
    stub.add_response(
        "list_memory_records",
        {"memoryRecordSummaries": [r for recs in per_ns.values() for r in recs]},
        {"memoryId": MID, "namespacePath": f"/u/{ALICE}/", "maxResults": 100},
    )


def test_list_records_per_namespace(store):
    s, stub = store
    _stub_list_all(stub, {
        "facts": [rec("f1", f"/u/{ALICE}/facts", "女儿 6 岁")],
        "preferences": [rec("p1", f"/u/{ALICE}/preferences", "不吃辣")],
        "explicit": [rec("e1", f"/u/{ALICE}/explicit", "对花生过敏")],
        "episodes": [rec("ep1", f"/u/{ALICE}/episodes/chat-abc", "上次退房")],
        "foreign": [rec("x1", "/u/someone-else/facts", "不应出现")],
    })
    out = s.list_records()
    stub.assert_no_pending_responses()
    assert {(r.id, r.kind) for r in out} == {(R("f1"), "fact"), (R("p1"), "preference"), (R("e1"), "explicit"), (R("ep1"), "episode")}
    assert out[0].to_api().keys() == {"id", "kind", "text", "namespace", "created_at"}


def test_delete_own_record_passes_namespace(store):
    s, stub = store
    _stub_list_all(stub, {"preferences": [rec("p1", f"/u/{ALICE}/preferences", "不吃辣")]})
    stub.add_response(
        "delete_memory_record", {"memoryRecordId": R("p1")},
        {"memoryId": MID, "memoryRecordId": R("p1"), "namespace": f"/u/{ALICE}/preferences"},
    )
    s.delete_record(R("p1"))
    stub.assert_no_pending_responses()


def test_delete_foreign_record_refused_without_delete_call(store):
    s, stub = store
    _stub_list_all(stub, {"facts": [rec("f1", f"/u/{ALICE}/facts", "x")]})
    with pytest.raises(OwnershipError):
        s.delete_record(R("bob"))
    stub.assert_no_pending_responses()  # no delete_memory_record stubbed -> none attempted


def test_remember_writes_explicit_namespace(store):
    s, stub = store
    stub.add_response(
        "batch_create_memory_records",
        {"successfulRecords": [{"memoryRecordId": R("new1"), "status": "SUCCEEDED"}], "failedRecords": []},
        {"memoryId": MID, "records": [{"requestIdentifier": ANY, "namespaces": [f"/u/{ALICE}/explicit"],
                                       "content": {"text": "我对花生过敏"}, "timestamp": ANY}]},
    )
    assert s.remember("我对花生过敏") == R("new1")


def test_remember_failed_record_raises(store):
    s, stub = store
    stub.add_response(
        "batch_create_memory_records",
        {"successfulRecords": [], "failedRecords": [
            {"memoryRecordId": R("x"), "status": "FAILED", "errorCode": 403, "errorMessage": "denied"}]},
    )
    with pytest.raises(MemoryStoreError):
        s.remember("x")


def test_append_turn_and_recent_turns(store):
    s, stub = store
    stub.add_response(
        "create_event",
        {"event": {"memoryId": MID, "actorId": ALICE, "sessionId": SID, "eventId": "ev1",
                   "eventTimestamp": T0, "payload": []}},
        {"memoryId": MID, "actorId": ALICE, "sessionId": SID, "eventTimestamp": ANY,
         "payload": [{"conversational": {"role": "USER", "content": {"text": "你好"}}}]},
    )
    assert s.append_turn("user", "你好") == "ev1"

    def ev(i, role, text):
        return {"memoryId": MID, "actorId": ALICE, "sessionId": SID, "eventId": f"e{i}",
                "eventTimestamp": T0 + dt.timedelta(seconds=i),
                "payload": [{"conversational": {"role": role, "content": {"text": text}}}]}

    stub.add_response(
        "list_events",
        {"events": [ev(3, "USER", "c"), ev(1, "USER", "a"), ev(2, "ASSISTANT", "b")]},
        {"memoryId": MID, "actorId": ALICE, "sessionId": SID, "includePayloads": True, "maxResults": 100},
    )
    turns = s.recent_turns(2)
    assert [(t.role, t.text) for t in turns] == [("assistant", "b"), ("user", "c")]


def test_list_sessions(store):
    s, stub = store
    stub.add_response(
        "list_sessions",
        {"sessionSummaries": [{"sessionId": SID, "actorId": ALICE, "createdAt": T0}]},
        {"memoryId": MID, "actorId": ALICE, "maxResults": 100},
    )
    assert s.list_sessions() == [{"session_id": SID, "created_at": T0.isoformat()}]


class FakeTombs:
    def __init__(self, ids=()):
        self.ids = set(ids)
        self.added = []
        self.list_calls = 0

    def list_tombstones(self):
        self.list_calls += 1
        return set(self.ids)

    def add_tombstone(self, rid):
        self.added.append(rid)


def _tomb_store(ids=()):
    client = boto3.client("bedrock-agentcore", region_name="ap-northeast-1")
    stub = Stubber(client)
    stub.activate()
    tombs = FakeTombs(ids)
    return AgentCoreMemoryStore(client, MID, ALICE, SID, tombstones=tombs), stub, tombs


def test_tombstoned_records_hidden_from_retrieve_and_list_single_load():
    s, stub, tombs = _tomb_store({R("p1")})
    stub.add_response("retrieve_memory_records", {"memoryRecordSummaries": [
        rec("p1", f"/u/{ALICE}/preferences", "不吃辣", 0.9), rec("f1", f"/u/{ALICE}/facts", "住在杭州", 0.5)]})
    assert [r.id for r in s.retrieve("吃")] == [R("f1")]
    _stub_list_all(stub, {"x": [rec("p1", f"/u/{ALICE}/preferences", "不吃辣"),
                                rec("f1", f"/u/{ALICE}/facts", "住在杭州")]})
    assert [r.id for r in s.list_records()] == [R("f1")]
    assert tombs.list_calls == 1  # loaded once per invocation


def test_delete_writes_tombstone_and_hides_immediately():
    s, stub, tombs = _tomb_store()
    _stub_list_all(stub, {"p": [rec("p1", f"/u/{ALICE}/preferences", "不吃辣")]})
    stub.add_response("delete_memory_record", {"memoryRecordId": R("p1")})
    s.delete_record(R("p1"))
    assert tombs.added == [R("p1")]
    # index lag: retrieval still returns the deleted record -> filtered
    stub.add_response("retrieve_memory_records", {"memoryRecordSummaries": [
        rec("p1", f"/u/{ALICE}/preferences", "不吃辣", 0.9)]})
    assert s.retrieve("辣") == []
    stub.assert_no_pending_responses()


def test_profile_store_tombstones():
    from muse.profile_store import ProfileStore

    client = boto3.client("dynamodb", region_name="ap-northeast-1")
    stub = Stubber(client)
    stub.activate()
    ps = ProfileStore(client, "MuseUserData", ALICE)
    stub.add_response("put_item", {}, {"TableName": "MuseUserData", "Item": {
        "actor_id": {"S": ALICE}, "item": {"S": "tomb#rid1"}, "ttl": {"N": ANY}}})
    ps.add_tombstone("rid1")
    stub.add_response("query", {"Items": [{"item": {"S": "tomb#rid1"}}]}, {
        "TableName": "MuseUserData", "KeyConditionExpression": "actor_id = :a AND begins_with(#i, :t)",
        "ExpressionAttributeNames": {"#i": "item"},
        "ExpressionAttributeValues": {":a": {"S": ALICE}, ":t": {"S": "tomb#"}}, "ProjectionExpression": "#i"})
    assert ps.list_tombstones() == {"rid1"}
    stub.assert_no_pending_responses()


def test_user_preference_json_rendered():
    from muse.memory_store import render_text

    raw = '{"context":"用户聊到饮食时提到","preference":"不吃辣","categories":["饮食"]}'
    assert render_text(raw) == "不吃辣（用户聊到饮食时提到）"
    assert render_text('{"preference":"喜欢简短"}') == "喜欢简短"
    assert render_text('{"a":1}') == '{"a":1}'
    assert render_text("普通文本") == "普通文本"
    assert render_text("{not json") == "{not json"


def test_to_record_renders_preference_json(store):
    s, stub = store
    _stub_list_all(stub, {"p": [rec("p1", f"/u/{ALICE}/preferences",
                                    '{"context":"聊饮食","preference":"不吃辣","categories":["food"]}')]})
    assert s.list_records()[0].text == "不吃辣（聊饮食）"


class FakeTombsPending(FakeTombs):
    def __init__(self, ids=(), pending=()):
        super().__init__(ids)
        self.pending = list(pending)

    def add_pending(self, rid, text, ns, created_at, ttl_s=None, source="explicit"):
        self.pending.append({"id": rid, "text": text, "namespace": ns, "created_at": created_at, "source": source})

    def list_pending(self):
        return list(self.pending)


def _pending_store(ids=(), pending=()):
    client = boto3.client("bedrock-agentcore", region_name="ap-northeast-1")
    stub = Stubber(client)
    stub.activate()
    t = FakeTombsPending(ids, pending)
    return AgentCoreMemoryStore(client, MID, ALICE, SID, tombstones=t), stub, t


def test_remember_is_visible_before_index_catches_up():
    s, stub, t = _pending_store()
    stub.add_response("batch_create_memory_records",
                      {"successfulRecords": [{"memoryRecordId": R("new1"), "status": "SUCCEEDED"}], "failedRecords": []})
    rid = s.remember("我对花生过敏")
    assert t.pending and t.pending[0]["id"] == rid
    # index lag: list and retrieve do not return the new record yet
    _stub_list_all(stub, {})
    assert [(r.id, r.kind) for r in s.list_records()] == [(R("new1"), "explicit")]
    stub.add_response("retrieve_memory_records", {"memoryRecordSummaries": []})
    assert [r.id for r in s.retrieve("过敏")] == [R("new1")]
    stub.assert_no_pending_responses()


def test_pending_deduped_once_indexed_and_hidden_when_deleted():
    p = {"id": R("e1"), "text": "对花生过敏", "namespace": f"/u/{ALICE}/explicit", "created_at": "2026-12-16T00:00:00+00:00"}
    foreign = {"id": R("x1"), "text": "不应出现", "namespace": "/u/someone-else/explicit", "created_at": ""}
    s, stub, _ = _pending_store(pending=[p, foreign])
    _stub_list_all(stub, {"e": [rec("e1", f"/u/{ALICE}/explicit", "对花生过敏")]})
    assert [r.id for r in s.list_records()] == [R("e1")]  # no duplicate, foreign pending dropped
    s2, stub2, _ = _pending_store(ids={R("e1")}, pending=[p])
    _stub_list_all(stub2, {})
    assert s2.list_records() == []


def test_render_text_episode_and_reflection_json():
    from muse.memory_store import render_text

    ep = '{"situation":"用户想规划新加坡行程","intent":"x","assessment":"Yes","turns":[]}'
    rf = '{"title":"Clarify requirements first","hints":"Ask about time budget","confidence":"0.8"}'
    assert render_text(ep) == "经历：用户想规划新加坡行程（结果：Yes）"
    assert render_text(rf) == "反思：Clarify requirements first（Ask about time budget）"
    assert render_text('{"foo": 1}') == '{"foo": 1}'


def test_instant_item_visible_until_managed_extraction_supersedes_it():
    s, stub, t = _pending_store()
    rid = s.stage_instant("用户不太喜欢吃辣", "preference")
    assert rid.startswith("inst-") and t.pending[0]["source"] == "instant"
    # before managed extraction: visible in list and retrieve
    _stub_list_all(stub, {})
    assert [(r.id, r.instant) for r in s.list_records()] == [(rid, True)]
    stub.add_response("retrieve_memory_records", {"memoryRecordSummaries": []})
    assert [r.id for r in s.retrieve("吃饭")] == [rid]
    # managed extraction wrote a newer preference -> the staged item is hidden (no duplicate)
    newer = rec("p9", f"/u/{ALICE}/preferences", "不太喜欢吃辣（点餐时）")
    newer["createdAt"] = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=90)
    _stub_list_all(stub, {"p": [newer]})
    assert [r.id for r in s.list_records()] == [R("p9")]
    stub.assert_no_pending_responses()


def test_delete_instant_item_touches_only_overlay():
    s, stub, t = _pending_store()
    deleted = []
    t.delete_pending = lambda rid: deleted.append(rid)
    rid = s.stage_instant("用户对花生过敏", "preference")
    _stub_list_all(stub, {})
    s.delete_record(rid)  # no delete_memory_record stubbed -> must not be called
    assert deleted == [rid] and t.added == [rid]
    stub.assert_no_pending_responses()
