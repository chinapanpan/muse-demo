import time

from muse.instant_memory import InstantMemory, parse_items
from muse.memory_store import MemoryRecord


class FakeStore:
    def __init__(self, similar=()):
        self.turns, self.written, self.similar = [], [], list(similar)

    def append_turn(self, role, text):
        self.turns.append((role, text))
        return "ev1"

    def retrieve(self, query, top_k=10):
        return list(self.similar)

    def stage_instant(self, text, kind):
        self.written.append((kind, text))
        return f"inst-{len(self.written)}"


def test_parse_items_is_defensive():
    raw = '```json\n{"items":[{"kind":"preference","text":"用户不太喜欢吃辣"},' \
          '{"kind":"preference","text":"用户不太喜欢吃辣"},{"kind":"plan","text":"用户明天开会"},' \
          '{"kind":"fact","text":"短"},{"kind":"fact","text":"用户常住杭州"}]}\n```'
    assert [(i.kind, i.text) for i in parse_items(raw)] == [("preference", "用户不太喜欢吃辣"), ("fact", "用户常住杭州")]
    assert parse_items("not json") == []
    assert parse_items('{"items": []}') == []


def test_user_input_writes_event_then_instant_record():
    store = FakeStore()
    im = InstantMemory(store, extractor=lambda m: '{"items":[{"kind":"preference","text":"用户不太喜欢吃辣"}]}')
    im.on_user_input("我在新加坡出差，但个人不太喜欢吃辣的东西。")
    assert store.turns == [("user", "我在新加坡出差，但个人不太喜欢吃辣的东西。")]  # short-term event first, synchronously
    items = im.result()
    assert [i.to_api() for i in items] == [{"kind": "preference", "text": "用户不太喜欢吃辣", "record_id": "inst-1"}]
    assert store.written == [("preference", "用户不太喜欢吃辣")]


def test_fires_once_per_turn_and_skips_known_items():
    known = MemoryRecord(id="m0", kind="fact", text="用户住在杭州", namespace="/u/a/facts", created_at="", score=0.92)
    store = FakeStore(similar=[known])
    im = InstantMemory(store, extractor=lambda m: '{"items":[{"kind":"fact","text":"用户常住杭州"}]}')
    im.on_user_input("我住杭州")
    im.on_user_input("我住杭州")  # second MessageAddedEvent in the same turn is ignored
    items = im.result()
    assert len(store.turns) == 1 and store.written == []
    assert items[0].skipped == "duplicate"


def test_extraction_failures_and_timeouts_are_best_effort():
    store = FakeStore()

    def boom(_):
        raise RuntimeError("bedrock down")

    im = InstantMemory(store, extractor=boom)
    im.on_user_input("我对花生过敏")
    assert im.result() == [] and store.turns == [("user", "我对花生过敏")]

    slow = InstantMemory(FakeStore(), extractor=lambda m: time.sleep(1) or '{"items":[]}', timeout_s=0.05)
    slow.on_user_input("hi there")
    assert slow.result() == []


def test_disabled_extractor_still_writes_event():
    store = FakeStore()
    im = InstantMemory(store, extractor=None)
    im.on_user_input("你好")
    assert store.turns == [("user", "你好")] and im.result() == []


def test_strands_hook_ignores_tool_results_and_assistant_messages():
    from types import SimpleNamespace

    from strands.hooks import HookRegistry, MessageAddedEvent

    store = FakeStore()
    im = InstantMemory(store, extractor=None)
    reg = HookRegistry()
    im.hook_provider().register_hooks(reg)
    agent = SimpleNamespace()
    for msg in (
        {"role": "assistant", "content": [{"text": "好的"}]},
        {"role": "user", "content": [{"toolResult": {"toolUseId": "t1", "content": [{"text": "ok"}]}}]},
        {"role": "user", "content": [{"text": "我不吃香菜"}]},
    ):
        reg.invoke_callbacks(MessageAddedEvent(agent=agent, message=msg))
    assert store.turns == [("user", "我不吃香菜")]


def test_staged_items_only_count_as_known_when_text_matches():
    staged = MemoryRecord(id="inst-1", kind="preference", text="用户不太喜欢吃辣", namespace="/u/a/preferences",
                          created_at="", score=1.0, instant=True)
    store = FakeStore(similar=[staged])
    im = InstantMemory(store, extractor=lambda m: '{"items":[{"kind":"preference","text":"用户对花生过敏"},'
                                                   '{"kind":"preference","text":"用户不太喜欢吃辣。"}]}')
    im.on_user_input("我对花生过敏，也不太喜欢吃辣")
    items = im.result()
    assert [(i.text, i.skipped) for i in items] == [("用户对花生过敏", ""), ("用户不太喜欢吃辣。", "duplicate")]
    assert store.written == [("preference", "用户对花生过敏")]
