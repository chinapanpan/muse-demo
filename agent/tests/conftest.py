import base64
import json
import time

import pytest

ALICE = "11111111-2222-4333-8444-555555555555"
BOB = "99999999-8888-4777-8666-555555555555"
CLIENT = "webclient123"
ISS = "https://cognito-idp.ap-northeast-1.amazonaws.com/ap-northeast-1_EXAMPLE"
SID = "chat-" + "a" * 40


def make_jwt(claims: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'RS256', 'kid': 'k'})}.{enc(claims)}.c2ln"


def tokens(actor=ALICE, sub="sub-alice", tag_actor=None, aud=CLIENT, client_id=CLIENT, id_sub=None):
    now = int(time.time())
    access = {
        "sub": sub, "client_id": client_id, "token_use": "access", "iss": ISS,
        "exp": now + 900, "username": "alice", "actor_id": actor,
    }
    idt = {
        "sub": id_sub or sub, "aud": aud, "token_use": "id", "iss": ISS, "exp": now + 900,
        "email": "alice@example.com", "cognito:username": "alice",
        "https://aws.amazon.com/tags": {
            "principal_tags": {"actorId": [tag_actor or actor]}, "transitive_tag_keys": ["actorId"],
        },
    }
    return make_jwt(access), make_jwt(idt)


def headers(access, idt, lower=True):
    if lower:
        return {"authorization": f"Bearer {access}",
                "x-amzn-bedrock-agentcore-runtime-custom-id-token": idt}
    return {"Authorization": f"Bearer {access}",
            "X-Amzn-Bedrock-AgentCore-Runtime-Custom-Id-Token": idt}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("INSTANT_MEMORY", "off")  # unit tests never call Bedrock; enabled explicitly where tested
    monkeypatch.setenv("AWS_REGION", "ap-northeast-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("MEMORY_ID", "mem-test")
    monkeypatch.setenv("USER_TABLE", "MuseUserData")
    monkeypatch.setenv("USER_DATA_ROLE_ARN", "arn:aws:iam::000000000000:role/MuseUserDataRole")
    monkeypatch.setenv("WORKSPACE_BUCKET", "muse-workspace-test")
    monkeypatch.delenv("GOOGLE_PROVIDER_NAME", raising=False)
    monkeypatch.delenv("KNOWLEDGE_BACKEND", raising=False)
