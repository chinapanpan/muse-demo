"""Session workspace on S3: workspace/<runtime session id>/...

Uses execution-role credentials (fresh boto3.Session() inside the handler) so the
IAM policy `bucket/workspace/${aws:AgentCoreRuntimeSourceSid}/*` scopes access to
this runtime session. list_notes additionally needs s3:ListBucket with an
s3:prefix condition on the same path.
"""

from __future__ import annotations

import re
from typing import Any

_SAFE = re.compile(r"[^0-9A-Za-z一-鿿._-]+")


def safe_name(name: str) -> str:
    n = _SAFE.sub("-", name.strip()).strip(".-")[:80]
    if not n:
        raise ValueError("invalid note name")
    return n if n.endswith(".md") else f"{n}.md"


class Workspace:
    def __init__(self, s3: Any, bucket: str, session_id: str):
        if not bucket:
            raise RuntimeError("WORKSPACE_BUCKET is not configured")
        self.s3 = s3
        self.bucket = bucket
        self.session_id = session_id

    @property
    def prefix(self) -> str:
        return f"workspace/{self.session_id}/"

    def save_note(self, name: str, content: str) -> str:
        key = f"{self.prefix}notes/{safe_name(name)}"
        self.s3.put_object(
            Bucket=self.bucket, Key=key, Body=content.encode("utf-8"), ContentType="text/markdown; charset=utf-8"
        )
        return key

    def list_notes(self) -> list[dict[str, Any]]:
        resp = self.s3.list_objects_v2(Bucket=self.bucket, Prefix=f"{self.prefix}notes/", MaxKeys=100)
        return [
            {"name": o["Key"].rsplit("/", 1)[-1], "size": o.get("Size", 0), "updated_at": str(o.get("LastModified", ""))}
            for o in resp.get("Contents", [])
        ]
