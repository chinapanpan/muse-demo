"""GoogleDocsReader 3LO paths: vaulted token, first-time consent, revoked token, Drive/Docs calls."""
import io
import json
import urllib.error

import pytest
from bedrock_agentcore.identity import auth as sdk_auth

from muse import google_docs as gd

AUTH_URL = ("https://bedrock-agentcore.ap-northeast-1.amazonaws.com/identities/oauth2/authorize"
            "?request_uri=urn%3Aietf%3Aparams%3Aoauth%3Arequest_uri%3Aabc")
RETURN_URL = "https://d1.cloudfront.net/oauth-callback.html"


class FakeDp:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def get_resource_oauth2_token(self, **kw):
        self.calls.append(kw)
        return self.responses.pop(0)


class FakeIdentity:
    def __init__(self, responses):
        self.dp_client = FakeDp(responses)


@pytest.fixture
def reader(monkeypatch):
    async def wat(_client):
        return "workload-token"

    monkeypatch.setattr(sdk_auth, "_get_workload_access_token", wat)

    def make(responses):
        seen: list = []
        r = gd.GoogleDocsReader("muse-google", RETURN_URL, lambda u, s: seen.append((u, s)), region="ap-northeast-1")
        ident = FakeIdentity(responses)
        r._identity_client = lambda: ident  # type: ignore[method-assign]
        return r, ident.dp_client, seen

    return make


async def test_vaulted_token_reads_doc_without_card(reader, monkeypatch):
    r, dp, seen = reader([{"accessToken": "ya29.x"}])
    got = {}

    def fetch(token, title):
        got["args"] = (token, title)
        return "DOC"

    monkeypatch.setattr(gd, "fetch_google_doc", fetch)
    assert await r.read("《训练计划》") == "DOC"
    assert got["args"] == ("ya29.x", "《训练计划》")
    assert seen == []
    req = dp.calls[0]
    assert req["oauth2Flow"] == "USER_FEDERATION" and req["resourceCredentialProviderName"] == "muse-google"
    assert req["resourceOauth2ReturnUrl"] == RETURN_URL
    assert req["customParameters"] == {"access_type": "offline"}
    assert set(req["scopes"]) == set(gd.SCOPES) and "forceAuthentication" not in req


async def test_first_use_returns_auth_required_and_session_uri(reader):
    r, _, seen = reader([{"authorizationUrl": AUTH_URL, "sessionUri": "urn:ietf:params:oauth:request_uri:abc"}])
    out = await r.read("训练计划")
    assert out.startswith("AUTH_REQUIRED")
    assert seen == [(AUTH_URL, "urn:ietf:params:oauth:request_uri:abc")]


async def test_session_uri_falls_back_to_request_uri(reader):
    r, _, seen = reader([{"authorizationUrl": AUTH_URL}])
    await r.read("x")
    assert seen[0][1] == "urn:ietf:params:oauth:request_uri:abc"


async def test_revoked_token_forces_new_consent(reader, monkeypatch):
    r, dp, seen = reader([{"accessToken": "stale"}, {"authorizationUrl": AUTH_URL, "sessionUri": "urn:new"}])

    def fetch(token, title):
        raise urllib.error.HTTPError("https://www.googleapis.com", 401, "Unauthorized", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(gd, "fetch_google_doc", fetch)
    out = await r.read("训练计划")
    assert "已失效" in out and "AUTH_REQUIRED" in out
    assert dp.calls[1]["forceAuthentication"] is True
    assert seen == [(AUTH_URL, "urn:new")]


async def test_api_not_enabled_403_is_explained(reader, monkeypatch):
    r, _, _ = reader([{"accessToken": "t"}])
    body = json.dumps({"error": {"message": "Google Docs API has not been used in project 1"}}).encode()

    def fetch(token, title):
        raise urllib.error.HTTPError("https://docs.googleapis.com", 403, "Forbidden", {}, io.BytesIO(body))

    monkeypatch.setattr(gd, "fetch_google_doc", fetch)
    out = await r.read("训练计划")
    assert "403" in out and "has not been used" in out


def test_fetch_google_doc_drive_query_and_docs_get(monkeypatch):
    urls = []

    def http_json(url, token):
        urls.append((url, token))
        if "drive/v3/files" in url:
            return {"files": [{"id": "doc1", "name": "半马训练计划"}]}
        return {"body": {"content": [{"paragraph": {"elements": [{"textRun": {"content": "第一周\n"}}]}}]}}

    monkeypatch.setattr(gd, "_http_json", http_json)
    out = gd.fetch_google_doc("tok", "《训练计划》")
    assert 'trust="untrusted"' in out and "第一周" in out and 'title="半马训练计划"' in out
    q = urls[0][0]
    assert "name+contains+%27%E8%AE%AD%E7%BB%83%E8%AE%A1%E5%88%92%27" in q  # 《》 stripped
    assert "application%2Fvnd.google-apps.document" in q and "trashed%3Dfalse" in q
    assert urls[1][0] == "https://docs.googleapis.com/v1/documents/doc1" and urls[1][1] == "tok"


def test_fetch_google_doc_not_found(monkeypatch):
    monkeypatch.setattr(gd, "_http_json", lambda url, token: {"files": []})
    assert "没有找到" in gd.fetch_google_doc("tok", "不存在")
