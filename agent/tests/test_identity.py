import pytest

from muse.identity import IdentityError, decode_claims, identity_from_headers

from conftest import ALICE, BOB, SID, headers, make_jwt, tokens

ROLE = "arn:aws:iam::000000000000:role/MuseUserDataRole"


def ident(h, sid=SID, **kw):
    return identity_from_headers(h, sid, region="ap-northeast-1", user_data_role_arn=ROLE, **kw)


@pytest.mark.parametrize("lower", [True, False])
def test_valid_pair_case_insensitive(lower):
    a, i = tokens()
    who = ident(headers(a, i, lower=lower))
    assert who.actor_id == ALICE
    assert who.email == "alice@example.com"
    assert who.username == "alice"
    assert who.session_id == SID


def test_sub_mismatch_rejected():
    a, i = tokens(id_sub="sub-bob")
    with pytest.raises(IdentityError, match="sub"):
        ident(headers(a, i))


def test_aud_client_mismatch_rejected():
    a, i = tokens(aud="otherclient")
    with pytest.raises(IdentityError, match="aud"):
        ident(headers(a, i))


def test_actor_tag_mismatch_rejected():
    a, i = tokens(tag_actor=BOB)
    with pytest.raises(IdentityError, match="actor_id mismatch"):
        ident(headers(a, i))


def test_missing_headers():
    a, i = tokens()
    with pytest.raises(IdentityError, match="Authorization"):
        ident({"x-amzn-bedrock-agentcore-runtime-custom-id-token": i})
    with pytest.raises(IdentityError, match="id token"):
        ident({"authorization": f"Bearer {a}"})


def test_tokens_swapped_rejected():
    a, i = tokens()
    with pytest.raises(IdentityError):
        ident(headers(i, a))


def test_bad_actor_format_rejected():
    a, i = tokens(actor="../etc/x")
    with pytest.raises(IdentityError, match="format"):
        ident(headers(a, i))


def test_expired_rejected():
    a, i = tokens()
    with pytest.raises(IdentityError, match="expired"):
        ident(headers(a, i), now=9_999_999_999)


def test_malformed_jwt():
    with pytest.raises(IdentityError):
        decode_claims("not-a-jwt")
    with pytest.raises(IdentityError):
        decode_claims("a.!!!.c")


def test_missing_session_id():
    a, i = tokens()
    with pytest.raises(IdentityError, match="session"):
        ident(headers(a, i), sid=None)


class FakeSTS:
    def __init__(self):
        self.calls = []

    def assume_role_with_web_identity(self, **kw):
        self.calls.append(kw)
        return {"Credentials": {"AccessKeyId": "AK", "SecretAccessKey": "SK", "SessionToken": "ST"}}


def test_user_session_uses_id_token_and_caches():
    a, i = tokens()
    sts = FakeSTS()
    who = ident(headers(a, i), sts_factory=lambda: sts)
    s1 = who.user_session()
    s2 = who.user_session()
    assert s1 is s2
    assert len(sts.calls) == 1
    call = sts.calls[0]
    assert call == {
        "RoleArn": ROLE,
        "WebIdentityToken": i,
        "RoleSessionName": f"muse-{ALICE[:8]}",
        "DurationSeconds": 900,
    }
    creds = s1.get_credentials()
    assert creds.access_key == "AK" and creds.token == "ST"
