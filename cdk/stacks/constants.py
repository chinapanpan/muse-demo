"""Shared names / settings for the muse-demo CDK app."""
MAIN_REGION = "ap-northeast-1"
EDGE_REGION = "us-east-1"
# Bedrock "jp" cross-region inference geography (inference profile lives in ap-northeast-1, routes to both).
JP_GEO_REGIONS = ["ap-northeast-1", "ap-northeast-3"]
DEFAULT_MODEL_ID = "jp.anthropic.claude-sonnet-5-5"

RUNTIME_NAME = "muse_agent"
# Google 3LO return page (static S3 object web/oauth-callback.html behind the edge login check). Must also be in the
# runtime workload identity allowedResourceOauth2ReturnUrls (scripts/setup_google_oauth.py).
OAUTH_RETURN_PATH = "/oauth-callback.html"
MEMORY_NAME = "muse_memory"
USER_TABLE_NAME = "MuseUserData"

ACTOR_NS_PREFIX = "/u/{actorId}/"
NAMESPACES = {
    "facts": "/u/{actorId}/facts",
    "preferences": "/u/{actorId}/preferences",
    "episodes": "/u/{actorId}/episodes/{sessionId}",
    "reflections": "/u/{actorId}/episodes",  # must be a prefix of the episodic namespace
    "explicit": "/u/{actorId}/explicit",  # self-managed (BatchCreateMemoryRecords), not a strategy
}

ID_TOKEN_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-Id-Token"
OAUTH_SCOPES = ["openid", "email", "profile"]
