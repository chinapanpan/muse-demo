import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "pre_token", Path(__file__).resolve().parent.parent / "lambdas" / "pre_token" / "index.py")
pre_token = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pre_token)

ACTOR = "6f1c2c1e-1b7a-4f6b-9d77-2a1a1c0b9e10"


def test_adds_claims():
    ev = pre_token.handler({"version": "2", "request": {"userAttributes": {"custom:actor_id": ACTOR}}, "response": {}},
                           None)
    d = ev["response"]["claimsAndScopeOverrideDetails"]
    tags = d["idTokenGeneration"]["claimsToAddOrOverride"]["https://aws.amazon.com/tags"]
    assert tags == {"principal_tags": {"actorId": [ACTOR]}, "transitive_tag_keys": ["actorId"]}
    assert d["accessTokenGeneration"]["claimsToAddOrOverride"]["actor_id"] == ACTOR


@pytest.mark.parametrize("attrs", [{}, {"custom:actor_id": ""}, {"custom:actor_id": "not-a-uuid"}])
def test_rejects_missing_actor(attrs):
    with pytest.raises(Exception):
        pre_token.handler({"request": {"userAttributes": attrs}, "response": {}}, None)
