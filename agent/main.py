"""muse-demo agent entrypoint (AgentCore Runtime, HTTP protocol, port 8080).

Payload contract: docs/impl-spec.md §4. `chat` returns an async generator of SSE
event dicts; all other actions return plain dicts.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import Any, AsyncIterator

from bedrock_agentcore.runtime import BedrockAgentCoreApp, RequestContext
from starlette.exceptions import HTTPException

from muse.config import Settings, settings
from muse.context_builder import ContextBuilder
from muse.google_docs import GoogleDocsReader, session_uri_from
from muse.identity import Identity, IdentityError, exec_session, identity_from_headers
from muse.isolation_probe import ProbeEnv, run_probe
from muse.knowledge import make_backend
from muse.memory_store import AgentCoreMemoryStore, OwnershipError
from muse.profile_store import ProfileStore
from muse.tools import TurnState, build_tools
from muse.workspace import Workspace

log = logging.getLogger("muse")
logging.basicConfig(level=logging.INFO)

app = BedrockAgentCoreApp()


# --------------------------------------------------------------------------- services
@dataclass
class Services:
    """Everything bound to one invocation. All AWS clients are created here, inside the
    handler, from fresh sessions (spec §5: session context keys)."""

    ident: Identity
    cfg: Settings
    _memory: AgentCoreMemoryStore | None = None
    _profiles: ProfileStore | None = None

    @property
    def memory(self) -> AgentCoreMemoryStore:
        if self._memory is None:
            client = self.ident.user_session().client("bedrock-agentcore", region_name=self.cfg.region)
            self._memory = AgentCoreMemoryStore(
                client, self.cfg.memory_id, self.ident.actor_id, self.ident.session_id, tombstones=self.profiles
            )
        return self._memory

    @property
    def profiles(self) -> ProfileStore:
        if self._profiles is None:
            client = self.ident.user_session().client("dynamodb", region_name=self.cfg.region)
            self._profiles = ProfileStore(client, self.cfg.user_table, self.ident.actor_id)
        return self._profiles

    def workspace(self) -> Workspace:
        s3 = exec_session(self.cfg.region).client("s3", region_name=self.cfg.region)
        return Workspace(s3, self.cfg.workspace_bucket, self.ident.session_id)

    def probe_env(self) -> ProbeEnv:
        return ProbeEnv(
            memory_id=self.cfg.memory_id,
            table=self.cfg.user_table,
            bucket=self.cfg.workspace_bucket,
            actor_id=self.ident.actor_id,
            session_id=self.ident.session_id,
            user_session_factory=self.ident.user_session,
            exec_session_factory=lambda: exec_session(self.cfg.region),
            region=self.cfg.region,
        )

    def turn_state(self) -> TurnState:
        auth_urls: list[tuple[str, str]] = []
        google = None
        if self.cfg.google_provider_name:
            google = GoogleDocsReader(
                self.cfg.google_provider_name,
                self.cfg.oauth_callback_url,
                lambda url, sess: auth_urls.append((url, sess)),
                region=self.cfg.region,
            )
        return TurnState(
            memory=self.memory,
            profiles=self.profiles,
            workspace_factory=self.workspace,
            knowledge_factory=lambda: make_backend(
                self.cfg.knowledge_backend,
                session_factory=lambda: exec_session(self.cfg.region),
                agent_context_id=self.cfg.aws_context_id,
                region=self.cfg.region,
            ),
            probe_env=self.probe_env(),
            google=google,
            auth_urls=auth_urls,
        )


def make_services(ident: Identity, cfg: Settings) -> Services:
    return Services(ident=ident, cfg=cfg)


def make_agent(cfg: Settings, system_prompt: str, history: list[dict[str, Any]], tools: list[Any]) -> Any:
    from strands import Agent
    from strands.models import BedrockModel

    model = BedrockModel(model_id=cfg.model_id, boto_session=exec_session(cfg.region), max_tokens=2048)
    return Agent(
        model=model,
        system_prompt=system_prompt,
        messages=history,
        tools=tools,
        callback_handler=None,
    )


# --------------------------------------------------------------------------- chat
def _tool_result_summary(tr: dict[str, Any]) -> str:
    parts = []
    for c in tr.get("content", []) or []:
        if "text" in c:
            parts.append(c["text"])
        elif "json" in c:
            parts.append(str(c["json"]))
    s = " ".join(parts).replace("\n", " ").strip()
    return s[:160] + ("…" if len(s) > 160 else "")


def _history_tool_line(name: str, summary: str) -> str:
    """Compact record of a tool call kept in chat history so later turns see what happened."""
    s = summary if len(summary) <= 80 else summary[:80] + "…"
    return f"[工具 {name}] {s}"


async def chat_stream(svc: Services, message: str) -> AsyncIterator[dict[str, Any]]:
    """Yields: context -> (tool|delta)* -> auth_required? -> done | error.

    tool and delta events are interleaved in the order the model produces them
    (text before a tool call, tool start/end, then more text)."""
    try:
        state = svc.turn_state()
        state.user_message = message
        built = await asyncio.to_thread(ContextBuilder(state.memory, state.profiles).build, message)
    except Exception as e:  # noqa: BLE001
        log.exception("context build failed")
        yield {"type": "error", "message": f"上下文组装失败：{e}"}
        return

    yield built.event

    try:
        await asyncio.to_thread(state.memory.append_turn, "user", message)
        agent = make_agent(svc.cfg, built.system_prompt, built.history, build_tools(state))
        text: list[str] = []
        tools_seen: dict[str, str] = {}
        tools_done: set[str] = set()
        tool_lines: list[str] = []
        async for ev in agent.stream_async(message):
            if not isinstance(ev, dict):
                continue
            if ev.get("data"):
                text.append(ev["data"])
                yield {"type": "delta", "text": ev["data"]}
            elif "current_tool_use" in ev:
                tu = ev.get("current_tool_use") or {}
                tid, name = tu.get("toolUseId"), tu.get("name")
                if tid and name and tid not in tools_seen:
                    tools_seen[tid] = name
                    yield {"type": "tool", "name": name, "status": "start", "summary": ""}
            elif "message" in ev:
                msg = ev["message"] or {}
                if msg.get("role") != "user":
                    continue
                for block in msg.get("content", []) or []:
                    tr = block.get("toolResult") if isinstance(block, dict) else None
                    if not tr or tr.get("toolUseId") in tools_done:
                        continue
                    tools_done.add(tr.get("toolUseId"))
                    name = tools_seen.get(tr.get("toolUseId"), "tool")
                    summary = _tool_result_summary(tr)
                    if tr.get("status") == "error":
                        summary = f"失败：{summary}"
                    tool_lines.append(_history_tool_line(name, summary))
                    yield {"type": "tool", "name": name, "status": "end", "summary": summary}
        reply = "".join(text).strip()
        turn_id = ""
        history_text = "\n".join([*tool_lines, reply] if reply else tool_lines)
        if history_text:
            turn_id = await asyncio.to_thread(state.memory.append_turn, "assistant", history_text)
        for url, sess in dict.fromkeys(state.auth_urls):
            yield {"type": "auth_required", "provider": "google", "url": url, "session_uri": sess}
        yield {"type": "done", "turn_id": turn_id or uuid.uuid4().hex}
    except Exception as e:  # noqa: BLE001
        log.exception("chat failed")
        yield {"type": "error", "message": str(e)[:500]}


# --------------------------------------------------------------------------- actions
def _list_memories(svc: Services) -> dict[str, Any]:
    return {
        "records": [r.to_api() for r in svc.memory.list_records()],
        "profile": svc.profiles.get_profile(),
        "goals": svc.profiles.list_goals(),
    }


def _display_name(svc: Services) -> str:
    """Profile nickname if set, else the email local part (never the Cognito UUID username)."""
    try:
        nick = str(svc.profiles.get_profile().get("nickname") or "").strip()
    except Exception as e:  # noqa: BLE001 - greeting must not fail whoami
        log.warning("whoami profile lookup failed: %s", e)
        nick = ""
    if nick:
        return nick
    email = svc.ident.email or ""
    return email.split("@", 1)[0] if email else ""


def _list_chats(svc: Services) -> dict[str, Any]:
    sessions = sorted(svc.memory.list_sessions(), key=lambda s: s["created_at"], reverse=True)[:20]
    chats = []
    for s in sessions:
        title, updated = svc.memory.session_preview(s["session_id"])
        chats.append(
            {"session_id": s["session_id"], "title": title or "新对话", "updated_at": updated or s["created_at"]}
        )
    chats.sort(key=lambda c: c["updated_at"], reverse=True)
    return {"chats": chats}


def _complete_oauth(svc: Services, session_uri: str) -> dict[str, Any]:
    from bedrock_agentcore.services.identity import IdentityClient, UserTokenIdentifier

    session_uri = session_uri_from(session_uri)  # raw sessionUri, request_uri value, or the whole auth URL
    if not session_uri:
        raise HTTPException(400, "session_uri required")
    try:
        IdentityClient(svc.cfg.region).complete_resource_token_auth(
            session_uri, UserTokenIdentifier(user_token=svc.ident.access_token)
        )
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        log.warning("complete_oauth failed: %s", e)
        return {"ok": False, "error": str(e)[:300]}


def handle_sync(svc: Services, action: str, payload: dict[str, Any]) -> dict[str, Any]:
    ident = svc.ident
    if action == "whoami":
        return {
            "actor_id": ident.actor_id,
            "email": ident.email,
            "username": ident.username,
            "display_name": _display_name(svc),
            "session_id": ident.session_id,
        }
    if action == "list_memories":
        return _list_memories(svc)
    if action == "delete_memory":
        rid = str(payload.get("record_id") or "")
        if not rid:
            raise HTTPException(400, "record_id required")
        try:
            svc.memory.delete_record(rid)
        except OwnershipError as e:
            raise HTTPException(403, str(e)) from e
        return {"ok": True}
    if action == "remember":
        text = str(payload.get("text") or "").strip()
        if not text:
            raise HTTPException(400, "text required")
        return {"ok": True, "record_id": svc.memory.remember(text)}
    if action == "list_chats":
        return _list_chats(svc)
    if action == "isolation_probe":
        return run_probe(svc.probe_env(), payload.get("target_actor_id") or None)
    if action == "complete_oauth":
        return _complete_oauth(svc, str(payload.get("session_uri") or ""))
    raise HTTPException(400, f"unknown action: {action}")


@app.entrypoint
async def invoke(payload: dict[str, Any], context: RequestContext):
    cfg = settings()
    if not isinstance(payload, dict):
        raise HTTPException(400, "payload must be a JSON object")
    action = str(payload.get("action") or "")
    try:
        ident = identity_from_headers(
            context.request_headers,
            context.session_id,
            region=cfg.region,
            user_data_role_arn=cfg.user_data_role_arn,
        )
    except IdentityError as e:
        log.warning("identity rejected: %s", e)
        raise HTTPException(401, f"unauthorized: {e}") from e

    svc = make_services(ident, cfg)
    if action == "chat":
        message = str(payload.get("message") or "").strip()
        if not message:
            raise HTTPException(400, "message required")
        return chat_stream(svc, message[:8000])
    return await asyncio.to_thread(handle_sync, svc, action, payload)


if __name__ == "__main__":
    app.run()
