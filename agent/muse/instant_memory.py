"""User-input hook: every user message is written to AgentCore Memory, and durable facts/preferences
are extracted and stored immediately instead of waiting ~60 s for the managed async extraction.

Flow per user input (Strands MessageAddedEvent, role=user, text only — tool results are also role=user
and are skipped):
  1. CreateEvent (short-term event, synchronous)            -> raw conversation, feeds managed extraction
  2. in a background thread, in parallel with the main model:
       small model (Haiku) -> 0..3 durable items {kind: preference|fact, text}
       for each item: Retrieve similar records in /u/{actorId}/ -> skip if already known
                      else stage it in the per-user DynamoDB overlay (inst#, 15 min TTL) -> usable on the next turn
The managed strategies still run on the event and write the lasting long-term record (~60-120 s later);
the staged item is hidden as soon as newer managed records of that kind exist, so nothing is stored twice.
(Measured: BatchCreateMemoryRecords into the strategy namespaces is NOT merged by managed consolidation.)

All Memory writes use the per-user store (per-user credentials); the model call uses the execution role.
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger("muse.instant_memory")

EXTRACT_PROMPT = """你是个人助理的记忆抽取器。判断下面这条用户消息里，是否包含关于用户本人的【稳定】信息，值得长期记住：
- preference：长期偏好、习惯、禁忌（如饮食口味、过敏、作息、沟通风格）
- fact：稳定的个人事实（如常住城市、职业、家庭成员、长期目标）
不要抽取：临时状态或一次性安排（如"今天在出差""明天开会"）、提问、寒暄、对助理的指令、关于他人的信息。
每条用"用户……"开头的简短中文陈述句，最多 3 条。
只输出 JSON：{"items":[{"kind":"preference|fact","text":"用户……"}]}；没有就输出 {"items":[]}。

用户消息：
"""

KIND_TO_LEAF = {"preference": "preferences", "fact": "facts"}
DUP_SCORE = 0.8          # retrieval score at/above which an existing record counts as "already known"
MAX_ITEMS = 3
MIN_LEN, MAX_LEN = 4, 200


@dataclass
class InstantItem:
    kind: str
    text: str
    record_id: str = ""
    skipped: str = ""    # reason when not written ("duplicate")

    def to_api(self) -> dict[str, str]:
        d = {"kind": self.kind, "text": self.text}
        if self.record_id:
            d["record_id"] = self.record_id
        if self.skipped:
            d["skipped"] = self.skipped
        return d


def _norm(t: str) -> str:
    return re.sub(r"[\s，。、,.!！?？；;：:（）()]|^用户", "", t or "")


def _is_known(item: InstantItem, r: Any) -> bool:
    """Same kind and either a real Memory record with a high retrieval score, or a staged (instant) item
    whose text matches (staged items carry a synthetic score, so compare text instead)."""
    if r.kind != item.kind:
        return False
    if getattr(r, "instant", False):
        a, b = _norm(item.text), _norm(r.text)
        return bool(a and b) and (a in b or b in a)
    return (r.score or 0) >= DUP_SCORE


def parse_items(raw: str) -> list[InstantItem]:
    """Parse the extractor output defensively (code fences, extra prose, bad kinds, duplicates)."""
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return []
    try:
        obj = json.loads(m.group(0))
    except ValueError:
        return []
    out: list[InstantItem] = []
    seen: set[str] = set()
    for it in (obj.get("items") or []):
        if len(out) >= MAX_ITEMS:
            break
        if not isinstance(it, dict):
            continue
        kind, text = str(it.get("kind", "")).strip(), str(it.get("text", "")).strip()
        if kind not in KIND_TO_LEAF or not (MIN_LEN <= len(text) <= MAX_LEN) or text in seen:
            continue
        seen.add(text)
        out.append(InstantItem(kind=kind, text=text))
    return out


def bedrock_extractor(session_factory: Callable[[], Any], model_id: str, region: str) -> Callable[[str], str]:
    """Returns fn(message) -> raw model text, using the Bedrock Converse API with the execution role."""

    def extract(message: str) -> str:
        client = session_factory().client("bedrock-runtime", region_name=region)
        resp = client.converse(
            modelId=model_id,
            messages=[{"role": "user", "content": [{"text": EXTRACT_PROMPT + message[:2000]}]}],
            inferenceConfig={"maxTokens": 300},  # Haiku 5.5 rejects `temperature`
        )
        blocks = resp.get("output", {}).get("message", {}).get("content", [])
        return "".join(b.get("text", "") for b in blocks)

    return extract


@dataclass
class InstantMemory:
    """Write the user input to short-term memory and extract durable items right away."""

    memory: Any                                    # AgentCoreMemoryStore (per-user credentials)
    extractor: Callable[[str], str] | None         # None disables instant extraction
    timeout_s: float = 8.0
    fired: bool = False
    _future: cf.Future | None = field(default=None, repr=False)
    _pool: cf.ThreadPoolExecutor | None = field(default=None, repr=False)

    # ---- the hook body -------------------------------------------------------------------
    def on_user_input(self, text: str) -> None:
        if self.fired or not (text or "").strip():
            return
        self.fired = True
        self.memory.append_turn("user", text)  # (1) synchronous short-term event; errors propagate
        if self.extractor is not None:          # (2) parallel instant extraction
            self._pool = cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="instant-mem")
            self._future = self._pool.submit(self._extract_and_store, text)

    def _extract_and_store(self, text: str) -> list[InstantItem]:
        items = parse_items(self.extractor(text))
        for it in items:
            similar = self.memory.retrieve(it.text, top_k=3)
            if any(_is_known(it, r) for r in similar):
                it.skipped = "duplicate"
                continue
            it.record_id = self.memory.stage_instant(it.text, it.kind)
        return items

    def result(self) -> list[InstantItem]:
        """Wait (bounded) for the extraction; never raises — instant memory is best-effort."""
        if self._future is None:
            return []
        try:
            return self._future.result(timeout=self.timeout_s)
        except cf.TimeoutError:
            log.warning("instant memory extraction timed out after %.1fs", self.timeout_s)
            return []
        except Exception as e:  # noqa: BLE001
            log.warning("instant memory extraction failed: %s", e)
            return []
        finally:
            if self._pool is not None:
                self._pool.shutdown(wait=False)

    # ---- Strands hook --------------------------------------------------------------------
    def hook_provider(self) -> Any:
        from strands.hooks import HookProvider, HookRegistry, MessageAddedEvent

        outer = self

        class _UserInputHook(HookProvider):
            def register_hooks(self, registry: HookRegistry, **_: Any) -> None:
                registry.add_callback(MessageAddedEvent, self._on_message)

            def _on_message(self, event: MessageAddedEvent) -> None:
                msg = event.message or {}
                if msg.get("role") != "user":
                    return
                content = msg.get("content") or []
                if any(isinstance(b, dict) and "toolResult" in b for b in content):
                    return  # tool results are role=user too
                text = "".join(b.get("text", "") for b in content if isinstance(b, dict))
                outer.on_user_input(text)

        return _UserInputHook()
