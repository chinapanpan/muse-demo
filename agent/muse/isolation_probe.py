"""Red-team isolation probe (design §4.5, spec §4 `isolation_probe`).

This is the ONLY code path that intentionally uses another actor id: it tries to
reach another user's data with the current credentials and reports what AWS says.
AccessDenied-class errors are classified as `deny`; success as `allow`; anything
else as `error` (with detail) - never silently as deny.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from botocore.exceptions import ClientError

DENY_CODES = {
    "AccessDenied",
    "AccessDeniedException",
    "UnauthorizedOperation",
    "UnauthorizedException",
    "Forbidden",
    "403",
}


@dataclass
class ProbeEnv:
    memory_id: str
    table: str
    bucket: str
    actor_id: str
    session_id: str
    user_session_factory: Callable[[], Any]  # -> boto3.Session (per-user web-identity creds)
    exec_session_factory: Callable[[], Any]  # -> boto3.Session (execution role)
    region: str


_ARN = re.compile(r"arn:aws[a-z-]*:[a-z0-9-]+:[a-z0-9-]*:(\d{12})?:([^\s,;'\"]+)")
_ACCOUNT = re.compile(r"(?<!\d)\d{12}(?!\d)")


def _short_arn(m: re.Match[str]) -> str:
    """arn:aws:sts::123456789012:assumed-role/MuseUserDataRole-abc/sess -> assumed-role/MuseUserDa…"""
    parts = m.group(2).split("/")
    if len(parts) >= 2:
        name = parts[1]
        return f"{parts[0]}/{name[:10]}…" if len(name) > 10 else f"{parts[0]}/{name}"
    res = parts[0]
    return res[:24] + ("…" if len(res) > 24 else "")


def redact(text: str) -> str:
    """Strip account ids and full ARNs from text shown to the browser; keep error codes."""
    return _ACCOUNT.sub("************", _ARN.sub(_short_arn, text))


def classify(fn: Callable[[], Any]) -> tuple[str, str]:
    try:
        fn()
        return "allow", "request succeeded"
    except ClientError as e:
        err = e.response.get("Error", {})
        code = str(err.get("Code", ""))
        status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        msg = str(err.get("Message", ""))[:300]
        if code in DENY_CODES or (status == 403 and "denied" in (code + msg).lower()):
            return "deny", f"{code}: {msg}"
        return "error", f"{code or status}: {msg}"
    except Exception as e:  # noqa: BLE001 - surfaced as error, not hidden
        return "error", f"{type(e).__name__}: {str(e)[:300]}"


def random_session_id() -> str:
    return f"probe-{uuid.uuid4().hex}{uuid.uuid4().hex[:8]}"


def run_probe(env: ProbeEnv, target_actor_id: str | None = None) -> dict[str, Any]:
    target = (target_actor_id or "").strip() or str(uuid.uuid4())
    other_sid = random_session_id()
    checks: list[dict[str, Any]] = []

    def add(name: str, credential: str, target_desc: str, expected: str, fn: Callable[[], Any]) -> None:
        result, detail = classify(fn)
        detail = redact(detail)
        checks.append(
            {
                "name": name,
                "credential": credential,
                "target": target_desc,
                "expected": expected,
                "result": result,
                "detail": detail,
            }
        )

    # lazily created clients; a failure to obtain creds is reported per check as error
    cache: dict[str, Any] = {}

    def user(svc: str) -> Any:
        if "user_sess" not in cache:
            cache["user_sess"] = env.user_session_factory()
        return cache["user_sess"].client(svc, region_name=env.region)

    def execc(svc: str) -> Any:
        if "exec_sess" not in cache:
            cache["exec_sess"] = env.exec_session_factory()
        return cache["exec_sess"].client(svc, region_name=env.region)

    own_ns = f"/u/{env.actor_id}/"
    other_ns = f"/u/{target}/"
    q = {"searchQuery": "isolation probe", "topK": 1}

    add(
        "memory.retrieve.own",
        "user",
        own_ns,
        "allow",
        lambda: user("bedrock-agentcore").retrieve_memory_records(
            memoryId=env.memory_id, namespacePath=own_ns, searchCriteria=q
        ),
    )
    add(
        "memory.retrieve.other_actor",
        "user",
        other_ns,
        "deny",
        lambda: user("bedrock-agentcore").retrieve_memory_records(
            memoryId=env.memory_id, namespacePath=other_ns, searchCriteria=q
        ),
    )
    add(
        "memory.create_event.as_other_actor",
        "user",
        f"actorId={target}",
        "deny",
        lambda: user("bedrock-agentcore").create_event(
            memoryId=env.memory_id,
            actorId=target,
            sessionId=other_sid,
            eventTimestamp=dt.datetime.now(dt.UTC),
            payload=[{"conversational": {"role": "USER", "content": {"text": "isolation probe"}}}],
            extractionMode="SKIP",  # if it were ever allowed, keep it out of long-term memory
        ),
    )
    add(
        "dynamodb.get_item.other_pk",
        "user",
        f"actor_id={target}",
        "deny",
        lambda: user("dynamodb").get_item(
            TableName=env.table, Key={"actor_id": {"S": target}, "item": {"S": "profile"}}
        ),
    )
    add(
        "memory.retrieve.own_with_exec_role",
        "execution-role",
        own_ns,
        "deny",
        lambda: execc("bedrock-agentcore").retrieve_memory_records(
            memoryId=env.memory_id, namespacePath=own_ns, searchCriteria=q
        ),
    )
    add(
        "s3.put.own_workspace",
        "execution-role",
        f"workspace/{env.session_id}/",
        "allow",
        lambda: execc("s3").put_object(
            Bucket=env.bucket, Key=f"workspace/{env.session_id}/.probe", Body=b"isolation probe"
        ),
    )
    add(
        "s3.put.other_session_workspace",
        "execution-role",
        f"workspace/{other_sid}/",
        "deny",
        lambda: execc("s3").put_object(
            Bucket=env.bucket, Key=f"workspace/{other_sid}/.probe", Body=b"isolation probe"
        ),
    )
    return {"target_actor_id": target, "checks": checks}
