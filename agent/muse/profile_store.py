"""DynamoDB profile + goals (table MuseUserData, PK actor_id, SK item).

Items: SK "profile", SK "goal#<goal_id>" and SK "tomb#<memoryRecordId>" (delete tombstones,
expire via the table TTL attribute `ttl`). The client must come from the per-user
session; IAM `dynamodb:LeadingKeys == ${aws:PrincipalTag/actorId}` enforces the PK.
"""

from __future__ import annotations

import datetime as dt
import time
import uuid
from decimal import Decimal
from typing import Any

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

PROFILE_FIELDS = ("nickname", "city", "timezone", "language", "occupation", "bio")
GOAL_STATUSES = ("active", "paused", "done", "dropped")
TOMBSTONE_PREFIX = "tomb#"
TOMBSTONE_TTL_S = 7 * 24 * 3600
PENDING_PREFIX = "pend#"
PENDING_TTL_S = 24 * 3600

_ser = TypeSerializer()
_de = TypeDeserializer()


def _now() -> str:
    return dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()


def _plain(item: dict[str, Any]) -> dict[str, Any]:
    out = {k: _de.deserialize(v) for k, v in item.items()}
    for k, v in out.items():
        if isinstance(v, Decimal):
            out[k] = int(v) if v == int(v) else float(v)
    return out


class ProfileStore:
    def __init__(self, client: Any, table: str, actor_id: str):
        if not table:
            raise RuntimeError("USER_TABLE is not configured")
        self.client = client
        self.table = table
        self.actor_id = actor_id

    def _key(self, item: str) -> dict[str, Any]:
        return {"actor_id": {"S": self.actor_id}, "item": {"S": item}}

    # ---- profile --------------------------------------------------------
    def get_profile(self) -> dict[str, Any]:
        resp = self.client.get_item(TableName=self.table, Key=self._key("profile"), ConsistentRead=True)
        item = resp.get("Item")
        if not item:
            return {}
        p = _plain(item)
        p.pop("actor_id", None)
        p.pop("item", None)
        return p

    def update_profile(self, fields: dict[str, str]) -> dict[str, Any]:
        clean = {k: str(v)[:200] for k, v in fields.items() if k in PROFILE_FIELDS and v not in (None, "")}
        if not clean:
            raise ValueError(f"no valid profile fields; allowed: {', '.join(PROFILE_FIELDS)}")
        clean["updated_at"] = _now()
        names = {f"#f{i}": k for i, k in enumerate(clean)}
        values = {f":v{i}": _ser.serialize(v) for i, v in enumerate(clean.values())}
        expr = "SET " + ", ".join(f"#f{i} = :v{i}" for i in range(len(clean)))
        resp = self.client.update_item(
            TableName=self.table,
            Key=self._key("profile"),
            UpdateExpression=expr,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
            ReturnValues="ALL_NEW",
        )
        p = _plain(resp.get("Attributes", {}))
        p.pop("actor_id", None)
        p.pop("item", None)
        return p

    # ---- goals ----------------------------------------------------------
    def list_goals(self) -> list[dict[str, Any]]:
        goals: list[dict[str, Any]] = []
        kw: dict[str, Any] = dict(
            TableName=self.table,
            KeyConditionExpression="actor_id = :a AND begins_with(#i, :g)",
            ExpressionAttributeNames={"#i": "item"},
            ExpressionAttributeValues={":a": {"S": self.actor_id}, ":g": {"S": "goal#"}},
        )
        while True:
            resp = self.client.query(**kw)
            for it in resp.get("Items", []):
                g = _plain(it)
                goals.append(
                    {
                        "goal_id": g.get("goal_id") or g["item"].split("#", 1)[1],
                        "title": g.get("title", ""),
                        "status": g.get("status", "active"),
                        "progress": int(g.get("progress", 0)),
                        "updated_at": g.get("updated_at", ""),
                    }
                )
            if not resp.get("LastEvaluatedKey"):
                break
            kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        goals.sort(key=lambda g: g["updated_at"], reverse=True)
        return goals

    def set_goal(self, title: str, progress: int = 0) -> dict[str, Any]:
        title = title.strip()[:200]
        if not title:
            raise ValueError("goal title is empty")
        gid = uuid.uuid4().hex[:12]
        goal = {
            "goal_id": gid,
            "title": title,
            "status": "active",
            "progress": max(0, min(100, int(progress))),
            "updated_at": _now(),
        }
        item = {"actor_id": self.actor_id, "item": f"goal#{gid}", **goal}
        self.client.put_item(
            TableName=self.table,
            Item={k: _ser.serialize(v) for k, v in item.items()},
            ConditionExpression="attribute_not_exists(#i)",
            ExpressionAttributeNames={"#i": "item"},
        )
        return goal

    def update_goal(
        self, goal_id: str, *, status: str | None = None, progress: int | None = None, title: str | None = None
    ) -> dict[str, Any]:
        sets: dict[str, Any] = {}
        if status is not None:
            if status not in GOAL_STATUSES:
                raise ValueError(f"status must be one of {GOAL_STATUSES}")
            sets["status"] = status
        if progress is not None:
            sets["progress"] = max(0, min(100, int(progress)))
        if title:
            sets["title"] = title.strip()[:200]
        if not sets:
            raise ValueError("nothing to update")
        sets["updated_at"] = _now()
        names = {f"#f{i}": k for i, k in enumerate(sets)}
        names["#i"] = "item"
        values = {f":v{i}": _ser.serialize(v) for i, v in enumerate(sets.values())}
        resp = self.client.update_item(
            TableName=self.table,
            Key=self._key(f"goal#{goal_id}"),
            UpdateExpression="SET " + ", ".join(f"#f{i} = :v{i}" for i in range(len(sets))),
            ConditionExpression="attribute_exists(#i)",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
            ReturnValues="ALL_NEW",
        )
        g = _plain(resp["Attributes"])
        return {
            "goal_id": goal_id,
            "title": g.get("title", ""),
            "status": g.get("status", "active"),
            "progress": int(g.get("progress", 0)),
            "updated_at": g.get("updated_at", ""),
        }

    # ---- memory delete tombstones ----------------------------------------
    def add_tombstone(self, record_id: str) -> None:
        """Mark a deleted memory record so it is hidden while the memory index catches up."""
        self.client.put_item(
            TableName=self.table,
            Item={
                "actor_id": {"S": self.actor_id},
                "item": {"S": f"{TOMBSTONE_PREFIX}{record_id}"},
                "ttl": {"N": str(int(time.time()) + TOMBSTONE_TTL_S)},
            },
        )

    def list_tombstones(self) -> set[str]:
        ids: set[str] = set()
        kw: dict[str, Any] = dict(
            TableName=self.table,
            KeyConditionExpression="actor_id = :a AND begins_with(#i, :t)",
            ExpressionAttributeNames={"#i": "item"},
            ExpressionAttributeValues={":a": {"S": self.actor_id}, ":t": {"S": TOMBSTONE_PREFIX}},
            ProjectionExpression="#i",
        )
        while True:
            resp = self.client.query(**kw)
            for it in resp.get("Items", []):
                ids.add(it["item"]["S"][len(TOMBSTONE_PREFIX):])
            if not resp.get("LastEvaluatedKey"):
                break
            kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return ids

    # ---- explicit memories not yet visible in the Memory index -----------
    def add_pending(self, record_id: str, text: str, namespace: str, created_at: str,
                    ttl_s: int = PENDING_TTL_S, source: str = "explicit") -> None:
        """BatchCreateMemoryRecords is not immediately visible to List/Retrieve (measured ~4-7 s);
        keep a short-lived copy so the explicit memory is usable right away."""
        self.client.put_item(
            TableName=self.table,
            Item={
                "actor_id": {"S": self.actor_id},
                "item": {"S": f"{PENDING_PREFIX}{record_id}"},
                "text": {"S": text},
                "namespace": {"S": namespace},
                "created_at": {"S": created_at},
                "source": {"S": source},
                "ttl": {"N": str(int(time.time()) + ttl_s)},
            },
        )

    def list_pending(self) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        kw: dict[str, Any] = dict(
            TableName=self.table,
            KeyConditionExpression="actor_id = :a AND begins_with(#i, :p)",
            ExpressionAttributeNames={"#i": "item"},
            ExpressionAttributeValues={":a": {"S": self.actor_id}, ":p": {"S": PENDING_PREFIX}},
            ConsistentRead=True,
        )
        while True:
            resp = self.client.query(**kw)
            for it in resp.get("Items", []):
                out.append({
                    "id": it["item"]["S"][len(PENDING_PREFIX):],
                    "text": it.get("text", {}).get("S", ""),
                    "namespace": it.get("namespace", {}).get("S", ""),
                    "created_at": it.get("created_at", {}).get("S", ""),
                    "source": it.get("source", {}).get("S", "explicit"),
                })
            if not resp.get("LastEvaluatedKey"):
                break
            kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return out

    def delete_pending(self, record_id: str) -> None:
        self.client.delete_item(TableName=self.table, Key=self._key(f"{PENDING_PREFIX}{record_id}"))

