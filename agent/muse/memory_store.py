"""AgentCore Memory access via the boto3 `bedrock-agentcore` data-plane client.

We deliberately do NOT use AgentCoreMemorySessionManager: it uses its own actor /
namespace conventions (which do not satisfy the MuseUserDataRole IAM conditions)
and swallows retrieval errors. Here every call is explicit and every failure raises
MemoryStoreError (with the original botocore ClientError chained as __cause__).

Namespaces (spec §5) - all under /u/{actorId}/:
  /u/{actorId}/facts        semantic strategy
  /u/{actorId}/preferences  userPreference strategy
  /u/{actorId}/episodes     episodic strategy (+ /reflections)
  /u/{actorId}/explicit     self-managed, BatchCreateMemoryRecords

Verified against botocore 1.45.0 service model:
  RetrieveMemoryRecords(memoryId, namespace | namespacePath, searchCriteria{searchQuery, topK,
      memoryStrategyId?, metadataFilters?}, maxResults?, nextToken?) - `namespacePath` is the
      hierarchical (subtree) match, so one call on /u/{actorId}/ covers all kinds.
  ListMemoryRecords(memoryId, namespace | namespacePath, memoryStrategyId?, maxResults?, nextToken?)
  DeleteMemoryRecord(memoryId, memoryRecordId, namespace?)  - namespace used for IAM condition
  BatchCreateMemoryRecords(memoryId, records[{requestIdentifier, namespaces, content{text}, timestamp,
      memoryStrategyId?, metadata?}], clientToken?)
  CreateEvent(memoryId, actorId, sessionId?, eventTimestamp, payload[{conversational{role, content{text}}}])
  ListEvents(memoryId, sessionId, actorId, includePayloads?, maxResults?, nextToken?)
  ListSessions(memoryId, actorId, maxResults?, nextToken?)
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

from botocore.exceptions import BotoCoreError, ClientError

KINDS: tuple[str, ...] = ("fact", "preference", "episode", "explicit")
# namespace leaf -> kind
_LEAF_TO_KIND = {
    "facts": "fact",
    "preferences": "preference",
    "episodes": "episode",
    "reflections": "episode",
    "explicit": "explicit",
}
_KIND_TO_LEAVES = {
    "fact": ("facts",),
    "preference": ("preferences",),
    "episode": ("episodes", "reflections"),
    "explicit": ("explicit",),
}


class MemoryStoreError(RuntimeError):
    """Memory call failed. Never swallowed into an empty result."""

    def __init__(self, op: str, err: Exception):
        code = ""
        if isinstance(err, ClientError):
            code = err.response.get("Error", {}).get("Code", "")
        self.op = op
        self.code = code
        super().__init__(f"memory {op} failed: {code or type(err).__name__}: {err}")


class OwnershipError(PermissionError):
    """Record does not belong to the caller's /u/{actorId}/ subtree (or does not exist)."""


@dataclass
class MemoryRecord:
    id: str
    kind: str
    text: str
    namespace: str
    created_at: str
    score: float | None = None
    instant: bool = False   # staged by the user-input hook, not (yet) a Memory record

    def to_api(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "text": self.text,
            "namespace": self.namespace,
            "created_at": self.created_at,
            **({"instant": True} if self.instant else {}),
        }


@dataclass
class Turn:
    role: str  # "user" | "assistant"
    text: str
    timestamp: str


class MemoryPort(Protocol):
    actor_id: str
    session_id: str

    def append_turn(self, role: str, text: str) -> str: ...
    def recent_turns(self, n: int) -> list[Turn]: ...
    def retrieve(self, query: str, top_k: int = 10) -> list[MemoryRecord]: ...
    def list_records(self) -> list[MemoryRecord]: ...
    def delete_record(self, record_id: str) -> None: ...
    def remember(self, text: str, leaf: str = "explicit") -> str: ...
    def list_sessions(self) -> list[dict[str, Any]]: ...
    def hidden_ids(self) -> set[str]: ...


class TombstonePort(Protocol):
    def add_tombstone(self, record_id: str) -> None: ...
    def list_tombstones(self) -> set[str]: ...


def user_prefix(actor_id: str) -> str:
    return f"/u/{actor_id}/"


def namespace_for(actor_id: str, leaf: str) -> str:
    return f"/u/{actor_id}/{leaf}"


def kind_for_namespace(actor_id: str, namespace: str) -> str | None:
    """Map a namespace to a kind, or None if it is not inside this actor's subtree."""
    prefix = user_prefix(actor_id)
    if not namespace.startswith(prefix):
        return None
    leaf = namespace[len(prefix):].strip("/").split("/", 1)[0]
    return _LEAF_TO_KIND.get(leaf)


INSTANT_TTL_S = 15 * 60


def _ts(v: str) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(v)
        return t if t.tzinfo else t.replace(tzinfo=dt.UTC)
    except (TypeError, ValueError):
        return None


def _superseded(p: "MemoryRecord", records: list["MemoryRecord"]) -> bool:
    """An instant (hook) item is superseded once the managed extraction wrote a newer record of the same kind."""
    if not p.instant:
        return False
    pt = _ts(p.created_at)
    return pt is not None and any(
        r.kind == p.kind and not r.instant and (_ts(r.created_at) or pt) > pt for r in records)


def render_text(text: str) -> str:
    """userPreference records arrive as JSON ({"context", "preference", "categories"});
    render them as `<preference>（<context>）` so raw JSON never reaches the UI / prompt."""
    t = (text or "").strip()
    if not t.startswith("{"):
        return text
    try:
        obj = json.loads(t)
    except ValueError:
        return text
    if not isinstance(obj, dict):
        return text
    if not str(obj.get("preference") or "").strip():
        # episodic records: episode {"situation", "intent", ...} / reflection {"title", "hints", ...}
        if str(obj.get("title") or "").strip():
            hint = str(obj.get("hints") or "").strip()
            return f"反思：{obj['title'].strip()}" + (f"（{hint[:80]}）" if hint else "")
        if str(obj.get("situation") or "").strip():
            out = str(obj.get("assessment") or "").strip()
            return f"经历：{obj['situation'].strip()[:160]}" + (f"（结果：{out}）" if out else "")
        return text
    pref = str(obj["preference"]).strip()
    ctx = str(obj.get("context") or "").strip()
    return f"{pref}（{ctx}）" if ctx else pref


def _iso(v: Any) -> str:
    if isinstance(v, dt.datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=dt.UTC)
        return v.isoformat()
    return str(v) if v is not None else ""


class AgentCoreMemoryStore:
    """MemoryPort backed by AgentCore Memory. `client` must be built from the
    per-user boto3 session (identity.user_session()).

    `tombstones` (ProfileStore, per-user DynamoDB) records deleted ids: DeleteMemoryRecord is
    not reflected in the retrieval index immediately, so retrieve()/list_records() hide
    tombstoned ids. Tombstones are loaded once per invocation (one Query)."""

    def __init__(
        self,
        client: Any,
        memory_id: str,
        actor_id: str,
        session_id: str,
        tombstones: TombstonePort | None = None,
    ):
        if not memory_id:
            raise RuntimeError("MEMORY_ID is not configured")
        self.client = client
        self.memory_id = memory_id
        self.actor_id = actor_id
        self.session_id = session_id
        self.tombstones = tombstones
        self._hidden: set[str] | None = None
        self._pending: list[MemoryRecord] | None = None

    def hidden_ids(self) -> set[str]:
        if self._hidden is None:
            self._hidden = set(self.tombstones.list_tombstones()) if self.tombstones else set()
        return self._hidden

    def pending_records(self) -> list[MemoryRecord]:
        """Explicit memories written via remember() that the Memory index may not return yet
        (BatchCreateMemoryRecords -> List/Retrieve visibility lag). Loaded once per invocation."""
        if self._pending is None:
            self._pending = []
            lister = getattr(self.tombstones, "list_pending", None)
            for p in (lister() if lister else []):
                kind = kind_for_namespace(self.actor_id, p.get("namespace", ""))
                if kind and p.get("id"):
                    self._pending.append(MemoryRecord(id=p["id"], kind=kind, text=render_text(p.get("text", "")),
                                                      namespace=p["namespace"], created_at=p.get("created_at", ""),
                                                      instant=p.get("source") == "instant"))
        hidden = self.hidden_ids()
        return [r for r in self._pending if r.id not in hidden]

    # ---- helpers -------------------------------------------------------
    def _call(self, op: str, **kw: Any) -> dict[str, Any]:
        try:
            return getattr(self.client, op)(memoryId=self.memory_id, **kw)
        except (ClientError, BotoCoreError) as e:
            raise MemoryStoreError(op, e) from e

    def _to_record(self, s: dict[str, Any]) -> MemoryRecord | None:
        namespaces = s.get("namespaces") or []
        for ns in namespaces:
            kind = kind_for_namespace(self.actor_id, ns)
            if kind:
                return MemoryRecord(
                    id=s["memoryRecordId"],
                    kind=kind,
                    text=render_text((s.get("content") or {}).get("text", "")),
                    namespace=ns,
                    created_at=_iso(s.get("createdAt")),
                    score=s.get("score"),
                )
        return None  # not ours / unknown namespace -> never surfaced

    # ---- short-term events ----------------------------------------------
    def append_turn(self, role: str, text: str) -> str:
        role_u = {"user": "USER", "assistant": "ASSISTANT"}.get(role.lower())
        if not role_u:
            raise ValueError(f"unsupported role {role!r}")
        resp = self._call(
            "create_event",
            actorId=self.actor_id,
            sessionId=self.session_id,
            eventTimestamp=dt.datetime.now(dt.UTC),
            payload=[{"conversational": {"role": role_u, "content": {"text": text}}}],
        )
        return resp.get("event", {}).get("eventId", "")

    def recent_turns(self, n: int) -> list[Turn]:
        events: list[dict[str, Any]] = []
        token: str | None = None
        for _ in range(10):  # bounded pagination
            kw: dict[str, Any] = dict(
                actorId=self.actor_id, sessionId=self.session_id, includePayloads=True, maxResults=100
            )
            if token:
                kw["nextToken"] = token
            resp = self._call("list_events", **kw)
            events.extend(resp.get("events", []))
            token = resp.get("nextToken")
            if not token:
                break
        events.sort(key=lambda e: _iso(e.get("eventTimestamp")))
        turns: list[Turn] = []
        for e in events:
            for p in e.get("payload", []):
                conv = p.get("conversational")
                if not conv:
                    continue
                role = {"USER": "user", "ASSISTANT": "assistant"}.get(conv.get("role", ""))
                text = (conv.get("content") or {}).get("text", "")
                if role and text:
                    turns.append(Turn(role=role, text=text, timestamp=_iso(e.get("eventTimestamp"))))
        return turns[-n:] if n > 0 else []

    def list_sessions(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        token: str | None = None
        for _ in range(10):
            kw: dict[str, Any] = dict(actorId=self.actor_id, maxResults=100)
            if token:
                kw["nextToken"] = token
            resp = self._call("list_sessions", **kw)
            for s in resp.get("sessionSummaries", []):
                if s.get("actorId", self.actor_id) != self.actor_id:
                    continue
                out.append({"session_id": s["sessionId"], "created_at": _iso(s.get("createdAt"))})
            token = resp.get("nextToken")
            if not token:
                break
        return out

    def session_preview(self, session_id: str) -> tuple[str, str]:
        """(title, updated_at) of a session from its first user message."""
        resp = self._call(
            "list_events", actorId=self.actor_id, sessionId=session_id, includePayloads=True, maxResults=20
        )
        events = sorted(resp.get("events", []), key=lambda e: _iso(e.get("eventTimestamp")))
        title = ""
        for e in events:
            for p in e.get("payload", []):
                conv = p.get("conversational") or {}
                if conv.get("role") == "USER" and (conv.get("content") or {}).get("text"):
                    title = conv["content"]["text"].strip().replace("\n", " ")[:30]
                    break
            if title:
                break
        updated = _iso(events[-1].get("eventTimestamp")) if events else ""
        return title, updated

    # ---- long-term records ----------------------------------------------
    def retrieve(self, query: str, top_k: int = 10) -> list[MemoryRecord]:
        """ONE subtree retrieval over /u/{actorId}/ (namespacePath = hierarchical match)."""
        resp = self._call(
            "retrieve_memory_records",
            namespacePath=user_prefix(self.actor_id),
            searchCriteria={"searchQuery": query[:1000], "topK": top_k},
            maxResults=top_k,
        )
        recs = [self._to_record(s) for s in resp.get("memoryRecordSummaries", [])]
        hidden = self.hidden_ids()
        out = [r for r in recs if r is not None and r.id not in hidden]
        have = {r.id for r in out}
        # explicit memories not yet indexed / instant (hook) items: surfaced until the index has them
        # (explicit) or until the managed extraction produced newer records of that kind (instant)
        for p in self.pending_records():
            if p.id not in have and not _superseded(p, out):
                out.append(MemoryRecord(id=p.id, kind=p.kind, text=p.text, namespace=p.namespace,
                                        created_at=p.created_at, score=1.0, instant=p.instant))
        out.sort(key=lambda r: -(r.score or 0.0))
        return out

    def list_records(self) -> list[MemoryRecord]:
        out: list[MemoryRecord] = []
        seen: set[str] = set(self.hidden_ids())
        # One subtree listing over /u/{actorId}/ (episodes live under /u/{actorId}/episodes/{sessionId},
        # reflections under /u/{actorId}/episodes). Records outside the prefix are dropped by _to_record.
        for ns in (user_prefix(self.actor_id),):
            token: str | None = None
            for _ in range(20):
                kw: dict[str, Any] = dict(namespacePath=ns, maxResults=100)
                if token:
                    kw["nextToken"] = token
                resp = self._call("list_memory_records", **kw)
                for s in resp.get("memoryRecordSummaries", []):
                    r = self._to_record(s)
                    if r and r.id not in seen:
                        seen.add(r.id)
                        out.append(r)
                token = resp.get("nextToken")
                if not token:
                    break
        for p in self.pending_records():  # written but not yet visible in the index / instant hook items
            if p.id not in seen and not _superseded(p, out):
                seen.add(p.id)
                out.append(p)
        out.sort(key=lambda r: r.created_at, reverse=True)
        return out

    def delete_record(self, record_id: str) -> None:
        """Delete only after verifying via List that the record is in /u/{actorId}/."""
        owned = {r.id: r for r in self.list_records()}
        rec = owned.get(record_id)
        if rec is None:
            raise OwnershipError(f"record {record_id} not found in this user's memory")
        if rec.instant:  # hook-staged item: lives only in the per-user DynamoDB overlay
            deleter = getattr(self.tombstones, "delete_pending", None)
            if deleter:
                deleter(record_id)
        else:
            self._call("delete_memory_record", memoryRecordId=record_id, namespace=rec.namespace)
        self.hidden_ids().add(record_id)
        if self.tombstones is not None:
            self.tombstones.add_tombstone(record_id)

    def stage_instant(self, text: str, kind: str) -> str:
        """User-input hook result: stage a durable item in the per-user overlay (DynamoDB, 15 min TTL) so it is
        usable immediately. The managed extraction later writes the long-term record from the same event;
        the staged item is hidden as soon as newer managed records of that kind exist (no lasting duplicate)."""
        leaf = {"preference": "preferences", "fact": "facts"}.get(kind)
        if not leaf or not text.strip():
            raise ValueError(f"unsupported instant item {kind!r}")
        rid = f"inst-{uuid.uuid4().hex}"
        ns, now = namespace_for(self.actor_id, leaf), dt.datetime.now(dt.UTC).isoformat()
        adder = getattr(self.tombstones, "add_pending", None)
        if adder is None:
            raise RuntimeError("instant memory needs the per-user overlay store")
        adder(rid, text.strip()[:400], ns, now, ttl_s=INSTANT_TTL_S, source="instant")
        if self._pending is not None:
            self._pending.append(MemoryRecord(id=rid, kind=kind, text=text.strip()[:400], namespace=ns,
                                              created_at=now, instant=True))
        return rid

    def remember(self, text: str, leaf: str = "explicit") -> str:
        """Self-managed write (BatchCreateMemoryRecords) into /u/{actorId}/<leaf>. leaf is fixed by code
        (explicit | preferences | facts), never taken from the client."""
        if leaf not in ("explicit", "preferences", "facts"):
            raise ValueError(f"unsupported leaf {leaf!r}")
        text = text.strip()
        if not text:
            raise ValueError("empty memory text")
        resp = self._call(
            "batch_create_memory_records",
            records=[
                {
                    "requestIdentifier": uuid.uuid4().hex,
                    "namespaces": [namespace_for(self.actor_id, leaf)],
                    "content": {"text": text[:4000]},
                    "timestamp": dt.datetime.now(dt.UTC),
                }
            ],
        )
        failed = resp.get("failedRecords") or []
        if failed:
            f = failed[0]
            raise MemoryStoreError(
                "batch_create_memory_records",
                RuntimeError(f"{f.get('errorCode')}: {f.get('errorMessage')}"),
            )
        ok = resp.get("successfulRecords") or []
        if not ok or not ok[0].get("memoryRecordId"):
            raise MemoryStoreError("batch_create_memory_records", RuntimeError("no record id returned"))
        rid = ok[0]["memoryRecordId"]
        ns, now = namespace_for(self.actor_id, leaf), dt.datetime.now(dt.UTC).isoformat()
        adder = getattr(self.tombstones, "add_pending", None)
        if adder:
            adder(rid, text[:4000], ns, now)
        if self._pending is not None:
            self._pending.append(MemoryRecord(id=rid, kind=kind_for_namespace(self.actor_id, ns) or "explicit",
                                              text=text[:4000], namespace=ns, created_at=now))
        return rid
