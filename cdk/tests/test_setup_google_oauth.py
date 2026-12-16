"""scripts/setup_google_oauth.py against a fake bedrock-agentcore-control client (no AWS calls)."""
import importlib.util
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "setup_google_oauth.py"
spec = importlib.util.spec_from_file_location("setup_google_oauth", SCRIPT)
sg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sg)

CB = "https://bedrock-agentcore.ap-northeast-1.amazonaws.com/identities/oauth2/callback/uuid-1"


class FakeCtl:
    def __init__(self, provider=None, urls=None):
        self.provider, self.urls, self.writes = provider, list(urls or []), []

    def get_oauth2_credential_provider(self, name):
        if not self.provider:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetOauth2CredentialProvider")
        return self.provider

    def create_oauth2_credential_provider(self, **kw):
        self.writes.append(("create", kw))
        return {"credentialProviderArn": "arn:provider", "callbackUrl": CB}

    def update_oauth2_credential_provider(self, **kw):
        self.writes.append(("update", kw))
        return {"callbackUrl": CB}

    def get_agent_runtime(self, agentRuntimeId):
        return {"workloadIdentityDetails": {"workloadIdentityArn": f"arn:aws:x:workload-identity/{agentRuntimeId}"},
                "environmentVariables": {}}

    def get_workload_identity(self, name):
        return {"allowedResourceOauth2ReturnUrls": self.urls}

    def update_workload_identity(self, **kw):
        self.writes.append(("wi", kw))
        self.urls = kw["allowedResourceOauth2ReturnUrls"]


EXISTING = {"credentialProviderArn": "arn:provider", "credentialProviderVendor": "GoogleOauth2", "callbackUrl": CB,
            "oauth2ProviderConfigOutput": {"googleOauth2ProviderConfig": {"clientId": "cid"}}}


def test_dry_run_creates_nothing_and_hides_secret(capsys):
    ctl = FakeCtl()
    assert sg.ensure_provider(ctl, "muse-google", "cid", "TOPSECRET", apply=False, update_secret=False) == ""
    sg.ensure_return_url(ctl, "rt-1", "https://d1/oauth-callback.html", apply=False)
    assert ctl.writes == []
    assert "TOPSECRET" not in capsys.readouterr().out


def test_apply_creates_provider_and_adds_return_url(capsys):
    ctl = FakeCtl(urls=["https://other/cb"])
    assert sg.ensure_provider(ctl, "muse-google", "cid", "TOPSECRET", apply=True, update_secret=False) == CB
    kind, kw = ctl.writes[0]
    assert kind == "create" and kw["credentialProviderVendor"] == "GoogleOauth2"
    assert kw["oauth2ProviderConfigInput"] == {"googleOauth2ProviderConfig": {"clientId": "cid", "clientSecret": "TOPSECRET"}}
    name, _ = sg.workload_identity_name(ctl, "muse_agent-abc")
    assert name == "muse_agent-abc"
    sg.ensure_return_url(ctl, name, "https://d1/oauth-callback.html", apply=True)
    assert ctl.urls == ["https://other/cb", "https://d1/oauth-callback.html"]
    assert "TOPSECRET" not in capsys.readouterr().out


def test_idempotent_rerun_makes_no_writes():
    ctl = FakeCtl(provider=EXISTING, urls=["https://d1/oauth-callback.html"])
    assert sg.ensure_provider(ctl, "muse-google", "cid", "s", apply=True, update_secret=False) == CB
    sg.ensure_return_url(ctl, "rt", "https://d1/oauth-callback.html", apply=True)
    assert ctl.writes == []


def test_changed_client_id_updates_provider():
    ctl = FakeCtl(provider=EXISTING)
    sg.ensure_provider(ctl, "muse-google", "cid2", "s2", apply=True, update_secret=False)
    assert ctl.writes[0][0] == "update"


def test_missing_provider_without_credentials_exits():
    with pytest.raises(SystemExit):
        sg.ensure_provider(FakeCtl(), "muse-google", "", "", apply=True, update_secret=False)


def test_parse_client_json_formats():
    assert sg.parse_client_json('{"client_id": "a", "client_secret": "b"}') == ("a", "b")
    assert sg.parse_client_json('{"web": {"client_id": "a", "client_secret": "b"}}') == ("a", "b")
    assert sg.return_url_from({"cfDomain": "d1.cloudfront.net"}, "") == "https://d1.cloudfront.net/oauth-callback.html"
    assert sg.runtime_id_from({"runtimeArn": "arn:aws:bedrock-agentcore:r:1:runtime/muse_agent-x"}, "") == "muse_agent-x"
