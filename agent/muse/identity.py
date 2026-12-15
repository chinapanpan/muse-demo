"""Caller identity for one invocation.

The Runtime JWT authorizer has already verified the access token signature
(discovery URL + allowedClients). The ID token is *not* trusted here for
authorization: it is only handed to STS AssumeRoleWithWebIdentity, and STS
verifies its signature against the IAM OIDC provider. We still decode both and
cross-check claims so that a mismatched pair (access token of user A + id token
of user B) is rejected with 401 before anything else happens.
"""

from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

import boto3

AUTH_HEADER = "authorization"
ID_TOKEN_HEADER = "x-amzn-bedrock-agentcore-runtime-custom-id-token"
TAGS_CLAIM = "https://aws.amazon.com/tags"
CLOCK_SKEW_S = 60
# actor ids are random UUIDs; reject anything that could escape the /u/{actorId}/ prefix
ACTOR_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{7,63}$")


class IdentityError(Exception):
    """Authentication / token consistency failure -> HTTP 401."""


def _b64url_json(segment: str) -> dict[str, Any]:
    pad = "=" * (-len(segment) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(segment + pad))
    except Exception as e:  # noqa: BLE001
        raise IdentityError(f"malformed JWT segment: {e}") from e


def decode_claims(token: str) -> dict[str, Any]:
    """Decode JWT payload WITHOUT signature verification (see module docstring)."""
    parts = token.split(".")
    if len(parts) != 3 or not all(parts[:2]):
        raise IdentityError("token is not a JWT")
    claims = _b64url_json(parts[1])
    if not isinstance(claims, dict):
        raise IdentityError("JWT payload is not an object")
    return claims


def header_lookup(headers: Mapping[str, str] | None, name: str) -> str:
    """Case-insensitive header lookup."""
    if not headers:
        return ""
    lname = name.lower()
    for k, v in headers.items():
        if k.lower() == lname:
            return v or ""
    return ""


def _tag_actor_id(id_claims: dict[str, Any]) -> str:
    tags = id_claims.get(TAGS_CLAIM)
    if isinstance(tags, str):  # some IdPs serialize nested claims as JSON strings
        try:
            tags = json.loads(tags)
        except ValueError:
            tags = None
    if not isinstance(tags, dict):
        raise IdentityError(f"id token missing {TAGS_CLAIM} claim")
    val = (tags.get("principal_tags") or {}).get("actorId")
    if isinstance(val, list):
        val = val[0] if val else None
    if not isinstance(val, str) or not val:
        raise IdentityError("id token tag claim has no actorId")
    return val


@dataclass
class Identity:
    access_token: str
    id_token: str
    access_claims: dict[str, Any]
    id_claims: dict[str, Any]
    actor_id: str
    session_id: str
    region: str
    user_data_role_arn: str
    # factory for STS client, overridable in tests
    sts_factory: Callable[[], Any] | None = None
    _user_session: boto3.Session | None = field(default=None, repr=False)

    @property
    def sub(self) -> str:
        return self.access_claims["sub"]

    @property
    def email(self) -> str:
        return self.id_claims.get("email", "")

    @property
    def username(self) -> str:
        return (
            self.access_claims.get("username")
            or self.id_claims.get("cognito:username")
            or self.access_claims.get("cognito:username")
            or ""
        )

    def user_session(self) -> boto3.Session:
        """Per-user credentials (PrincipalTag/actorId signed by Cognito, enforced by STS).

        Cached for this invocation only: Identity objects are created per request.
        """
        if self._user_session is None:
            if not self.user_data_role_arn:
                raise RuntimeError("USER_DATA_ROLE_ARN is not configured")
            sts = self.sts_factory() if self.sts_factory else exec_session(self.region).client(
                "sts", region_name=self.region
            )
            creds = sts.assume_role_with_web_identity(
                RoleArn=self.user_data_role_arn,
                WebIdentityToken=self.id_token,
                RoleSessionName=f"muse-{self.actor_id[:8]}",
                DurationSeconds=900,
            )["Credentials"]
            self._user_session = boto3.Session(
                aws_access_key_id=creds["AccessKeyId"],
                aws_secret_access_key=creds["SecretAccessKey"],
                aws_session_token=creds["SessionToken"],
                region_name=self.region,
            )
        return self._user_session


def exec_session(region: str | None = None) -> boto3.Session:
    """Fresh execution-role session. Must be created inside the handler so that the
    Runtime-injected session context keys (aws:AgentCoreRuntimeSourceSid) apply."""
    return boto3.Session(region_name=region) if region else boto3.Session()


def identity_from_headers(
    headers: Mapping[str, str] | None,
    session_id: str | None,
    *,
    region: str,
    user_data_role_arn: str,
    now: float | None = None,
    sts_factory: Callable[[], Any] | None = None,
) -> Identity:
    raw_auth = header_lookup(headers, AUTH_HEADER).strip()
    if not raw_auth:
        raise IdentityError("Authorization header not forwarded (check requestHeaderAllowlist)")
    if raw_auth[:7].lower() != "bearer ":
        raise IdentityError("Authorization is not a Bearer token")
    access_token = raw_auth[7:].strip()
    id_token = header_lookup(headers, ID_TOKEN_HEADER).strip()
    if not id_token:
        raise IdentityError("id token header missing")

    ac = decode_claims(access_token)
    ic = decode_claims(id_token)

    if ac.get("token_use") not in (None, "access"):
        raise IdentityError("Authorization token is not an access token")
    if ic.get("token_use") not in (None, "id"):
        raise IdentityError("id token header does not carry an id token")
    if not ac.get("sub") or ac.get("sub") != ic.get("sub"):
        raise IdentityError("sub mismatch between access token and id token")
    aud = ic.get("aud")
    aud_list = aud if isinstance(aud, list) else [aud]
    if not ac.get("client_id") or ac.get("client_id") not in aud_list:
        raise IdentityError("id token aud does not match access token client_id")
    if ac.get("iss") and ic.get("iss") and ac["iss"] != ic["iss"]:
        raise IdentityError("issuer mismatch")
    t = time.time() if now is None else now
    for name, c in (("access", ac), ("id", ic)):
        exp = c.get("exp")
        if isinstance(exp, (int, float)) and exp + CLOCK_SKEW_S < t:
            raise IdentityError(f"{name} token expired")

    actor_id = ac.get("actor_id")
    if not isinstance(actor_id, str) or not actor_id:
        raise IdentityError("access token has no actor_id claim")
    if not ACTOR_ID_RE.match(actor_id):
        raise IdentityError("actor_id has an unexpected format")
    if _tag_actor_id(ic) != actor_id:
        raise IdentityError("actor_id mismatch between access token and id token tag")

    if not session_id:
        raise IdentityError("runtime session id missing")

    return Identity(
        access_token=access_token,
        id_token=id_token,
        access_claims=ac,
        id_claims=ic,
        actor_id=actor_id,
        session_id=session_id,
        region=region,
        user_data_role_arn=user_data_role_arn,
        sts_factory=sts_factory,
    )
