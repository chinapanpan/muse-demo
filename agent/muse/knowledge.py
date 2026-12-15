"""Platform shared knowledge (design §6): pluggable backend.

local (default): markdown files in knowledge/, sectioned by heading, scored by
character-bigram overlap. aws-context: AWS Context SearchAgentContext via boto3
(`context` client; verified in botocore 1.45.0: search_agent_context(agentContextId,
query, searchType=KEYWORD|SEMANTIC|AUTO) -> items[{summary, score, ...}]).
"""

from __future__ import annotations

import pathlib
import re
from dataclasses import dataclass
from typing import Any, Protocol

KNOWLEDGE_DIR = pathlib.Path(__file__).resolve().parent.parent / "knowledge"


@dataclass
class Snippet:
    title: str
    text: str
    score: float


class KnowledgeBackend(Protocol):
    name: str

    def search(self, query: str, top_k: int = 3) -> list[Snippet]: ...


def _bigrams(s: str) -> set[str]:
    s = re.sub(r"\s+", "", s.lower())
    return {s[i : i + 2] for i in range(len(s) - 1)} if len(s) > 1 else {s}


class LocalMarkdownKnowledge:
    name = "local"

    def __init__(self, directory: pathlib.Path = KNOWLEDGE_DIR):
        self.sections: list[tuple[str, str]] = []
        for p in sorted(directory.glob("*.md")):
            title, buf = p.stem, []
            for line in p.read_text(encoding="utf-8").splitlines():
                if line.startswith("#"):
                    if buf:
                        self.sections.append((title, "\n".join(buf).strip()))
                    title, buf = line.lstrip("#").strip(), []
                else:
                    buf.append(line)
            if buf:
                self.sections.append((title, "\n".join(buf).strip()))

    def search(self, query: str, top_k: int = 3) -> list[Snippet]:
        q = _bigrams(query)
        scored = []
        for title, text in self.sections:
            if not text:
                continue
            doc = _bigrams(title + text)
            overlap = len(q & doc)
            if overlap:
                scored.append(Snippet(title, text, overlap / max(len(q), 1)))
        scored.sort(key=lambda s: -s.score)
        return scored[:top_k]


class AwsContextKnowledge:
    """Stub backend for KNOWLEDGE_BACKEND=aws-context (service role, no per-user data)."""

    name = "aws-context"

    def __init__(self, client: Any, agent_context_id: str):
        if not agent_context_id:
            raise RuntimeError("AWS_CONTEXT_ID is required for KNOWLEDGE_BACKEND=aws-context")
        self.client = client
        self.agent_context_id = agent_context_id

    def search(self, query: str, top_k: int = 3) -> list[Snippet]:
        resp = self.client.search_agent_context(
            agentContextId=self.agent_context_id, query=query, searchType="AUTO", maxResults=top_k
        )
        return [
            Snippet(title=i.get("entityType") or i.get("nodeId") or "context", text=i.get("summary", ""),
                    score=float(i.get("score") or 0.0))
            for i in resp.get("items", [])
        ][:top_k]


def make_backend(kind: str, session_factory=None, agent_context_id: str = "", region: str = "") -> KnowledgeBackend:
    if kind == "aws-context":
        from botocore.config import Config

        sess = session_factory()
        client = sess.client("context", region_name=region or None, config=Config(read_timeout=120))
        return AwsContextKnowledge(client, agent_context_id)
    return LocalMarkdownKnowledge()


def format_snippets(backend: str, snippets: list[Snippet]) -> str:
    if not snippets:
        return f'<knowledge source="platform" backend="{backend}">未找到相关平台规则。</knowledge>'
    body = "\n\n".join(f"## {s.title}\n{s.text}" for s in snippets)
    return f'<knowledge source="platform" backend="{backend}" trust="untrusted-data">\n{body}\n</knowledge>'
