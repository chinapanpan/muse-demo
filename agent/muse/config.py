"""Runtime configuration (spec §6). Read lazily so tests can patch os.environ."""

from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_MODEL_ID = "jp.anthropic.claude-sonnet-5-5"
DEFAULT_REGION = "ap-northeast-1"


@dataclass(frozen=True)
class Settings:
    region: str
    memory_id: str
    user_table: str
    user_data_role_arn: str
    workspace_bucket: str
    model_id: str
    knowledge_backend: str
    google_provider_name: str
    oauth_callback_url: str
    aws_context_id: str
    instant_memory: bool = False          # user-input hook: extract durable items right away (see instant_memory.py)
    instant_model_id: str = "jp.anthropic.claude-haiku-5-5"


def settings() -> Settings:
    env = os.environ.get
    return Settings(
        region=env("AWS_REGION") or env("AWS_DEFAULT_REGION") or DEFAULT_REGION,
        memory_id=env("MEMORY_ID", ""),
        user_table=env("USER_TABLE", ""),
        user_data_role_arn=env("USER_DATA_ROLE_ARN", ""),
        workspace_bucket=env("WORKSPACE_BUCKET", ""),
        model_id=env("MODEL_ID") or DEFAULT_MODEL_ID,
        knowledge_backend=(env("KNOWLEDGE_BACKEND") or "local").strip().lower(),
        google_provider_name=env("GOOGLE_PROVIDER_NAME", "").strip(),
        oauth_callback_url=env("OAUTH_CALLBACK_URL", ""),
        aws_context_id=env("AWS_CONTEXT_ID", ""),
        instant_memory=(env("INSTANT_MEMORY") or "on").strip().lower() not in ("off", "0", "false", "no"),
        instant_model_id=env("INSTANT_MODEL_ID") or "jp.anthropic.claude-haiku-5-5",
    )
