"""Cognito Pre Token Generation V2 trigger.

ID token     : https://aws.amazon.com/tags = {"principal_tags": {"actorId": [<actor_id>]}, "transitive_tag_keys": ["actorId"]}
               -> consumed by sts:AssumeRoleWithWebIdentity as session tag actorId (signed by Cognito).
Access token : actor_id = <actor_id>
Users without custom:actor_id are rejected (no token is issued).
"""
import re

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def handler(event, context):
    attrs = (event.get("request") or {}).get("userAttributes") or {}
    actor_id = (attrs.get("custom:actor_id") or "").strip().lower()
    if not _UUID.match(actor_id):
        # Raising makes Cognito refuse to issue tokens for this user.
        raise Exception("user has no valid custom:actor_id; refusing to issue tokens")

    event.setdefault("response", {})
    event["response"]["claimsAndScopeOverrideDetails"] = {
        "idTokenGeneration": {
            "claimsToAddOrOverride": {
                "https://aws.amazon.com/tags": {
                    "principal_tags": {"actorId": [actor_id]},
                    "transitive_tag_keys": ["actorId"],
                }
            }
        },
        "accessTokenGeneration": {"claimsToAddOrOverride": {"actor_id": actor_id}},
    }
    return event
