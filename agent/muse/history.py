"""Chat-history formatting shared by the chat flow, the context event and `get_history`.

Assistant turns are stored in AgentCore Memory short-term events as

    [工具 <name>] <short human-readable summary>     (0..n lines, one per tool call)
    <reply text>

`tool_line` builds those lines, `parse_assistant` splits them back out, and
`condense_turn` renders a turn for the context inspector.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .memory_store import Turn

TOOL_PREFIX = "[工具 "
MAX_SUMMARY = 80
_TOOL_LINE = re.compile(r"^\[工具 ([^\]\s]+)\] ?(.*)$")
_TAG = re.compile(r"<[^>]+>")
_TITLE_ATTR = re.compile(r'title="([^"]*)"')


def _cap(s: str, n: int = MAX_SUMMARY) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _loads(s: str) -> Any:
    t = (s or "").strip()
    if not t or t[0] not in "[{":
        return None
    try:
        return json.loads(t)
    except ValueError:
        return None


def _label(obj: Any) -> str:
    if isinstance(obj, dict):
        for k in ("title", "text", "name", "preference", "summary", "goal_id", "id"):
            v = obj.get(k)
            if isinstance(v, (str, int, float)) and str(v).strip():
                return str(v).strip()
        return "、".join(f"{k} {v}" for k, v in obj.items() if isinstance(v, (str, int, float)) and v != "")
    return str(obj)


def _join(labels: list[str], limit: int = 3) -> str:
    labels = [x for x in labels if x]
    out = "；".join(_cap(x, 24) for x in labels[:limit])
    return out + ("…" if len(labels) > limit else "")


def _describe_json(obj: Any) -> str:
    if isinstance(obj, list):
        if not obj:
            return "无结果"
        return f"{len(obj)} 项：{_join([_label(x) for x in obj])}"
    if isinstance(obj, dict):
        return _label(obj)
    return str(obj)


_PROFILE_LABEL = {"nickname": "昵称", "city": "城市", "timezone": "时区", "language": "语言", "occupation": "职业"}


def readable_summary(name: str, raw: str) -> str:
    """Short Chinese description of a tool result (<= MAX_SUMMARY chars). Never raw JSON."""
    raw = (raw or "").strip()
    failed = raw.startswith("失败：")
    body = raw[len("失败：") :].strip() if failed else raw
    obj = _loads(body)
    s = ""
    if failed:
        s = "失败：" + (_describe_json(obj) if obj is not None else _TAG.sub(" ", body))
    elif name == "remember_fact":
        m = re.match(r"^已记住(?:（[^）]*）)?[:：]?\s*(.*)$", body, re.S)
        s = f"已记住：{m.group(1)}" if m and m.group(1) else "已记住"
    elif name == "find_memories":
        s = f"找到 {len(obj)} 条记忆：{_join([_label(x) for x in obj])}" if isinstance(obj, list) else body
    elif name == "set_goal" and isinstance(obj, dict):
        s = f"创建目标：{obj.get('title', '')}"
    elif name == "update_goal" and isinstance(obj, dict):
        s = f"更新目标：{obj.get('title', '')}（{obj.get('status', '')}，进度 {obj.get('progress', '?')}%）"
    elif name == "list_goals" and isinstance(obj, list):
        s = f"共 {len(obj)} 个目标" + (f"：{_join([_label(x) for x in obj])}" if obj else "")
    elif name == "update_profile" and isinstance(obj, dict):
        parts = [f"{_PROFILE_LABEL[k]} {v}" for k, v in obj.items() if k in _PROFILE_LABEL and v not in (None, "")]
        s = "更新画像：" + ("、".join(parts) if parts else "无变化")
    elif name == "platform_knowledge":
        titles = re.findall(r"^## (.+)$", body, re.M)
        s = f"查到 {len(titles)} 条平台规则：{_join(titles)}" if titles else "未找到相关平台规则"
    elif name == "read_google_doc":
        m = _TITLE_ATTR.search(body)
        if body.startswith("<external_document") and m:
            n = len(_TAG.sub("", body))
            s = f"读取文档《{m.group(1)}》（约 {n} 字）"
        else:
            s = _TAG.sub(" ", body)
    elif name == "list_notes" and isinstance(obj, list):
        s = f"会话工作区共 {len(obj)} 篇笔记"
    elif name == "isolation_probe" and body.startswith("隔离探针结果"):
        n = len([ln for ln in body.splitlines()[1:] if ln.strip()])
        s = f"隔离探针完成 {n} 项检查"
    elif obj is not None:
        s = _describe_json(obj)
    else:
        s = _TAG.sub(" ", body)
    return _cap(s or "完成")


def tool_line(name: str, summary: str) -> str:
    return f"{TOOL_PREFIX}{name}] {readable_summary(name, summary)}"


def parse_assistant(text: str) -> tuple[str, list[dict[str, str]]]:
    """Split leading `[工具 name] summary` lines from an assistant turn."""
    tools: list[dict[str, str]] = []
    lines = (text or "").split("\n")
    i = 0
    while i < len(lines):
        m = _TOOL_LINE.match(lines[i])
        if not m:
            break
        tools.append({"name": m.group(1), "summary": m.group(2).strip()})
        i += 1
    return "\n".join(lines[i:]).strip(), tools


def history_messages(turns: list[Turn]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in turns:
        if t.role == "assistant":
            text, tools = parse_assistant(t.text)
        else:
            text, tools = t.text, []
        out.append({"role": t.role, "text": text, "tools": tools, "timestamp": t.timestamp})
    return out


def condense_turn(t: Turn, n: int = 120) -> str:
    if t.role != "assistant":
        return f"{t.role}: {_cap(t.text, n)}"
    text, tools = parse_assistant(t.text)
    prefix = f"[调用 {', '.join(x['name'] for x in tools)}] " if tools else ""
    return f"assistant: {prefix}{_cap(text, n)}"


def recent_turns_block(turns: list[Turn]) -> dict[str, Any]:
    return {"count": len(turns), "items": [condense_turn(t) for t in turns]}
