#!/usr/bin/env python3
"""GDPR-style "delete everything about one user" job (there is no delete-by-actor API).

Deletes, for one actorId: AgentCore Memory short-term events (all sessions), long-term records under
/u/<actorId>/, DynamoDB MuseUserData items (PK = actorId), S3 workspace objects of the user's sessions,
and optionally the Cognito user. Runs with the operator's (admin) credentials. Dry-run unless --yes.

  python scripts/delete_user_data.py --email alice@example.com            # dry run
  python scripts/delete_user_data.py --email alice@example.com --yes [--delete-cognito-user]
"""
import argparse
import sys

import boto3

from stack_outputs import REGION, get_outputs, require


def paginate(fn, key, **kw):
    token = None
    while True:
        resp = fn(**kw, **({"nextToken": token} if token else {}))
        yield from resp.get(key, [])
        token = resp.get("nextToken")
        if not token:
            return


def resolve_actor(idp, pool_id, email):
    u = idp.admin_get_user(UserPoolId=pool_id, Username=email)
    actor = next((a["Value"] for a in u["UserAttributes"] if a["Name"] == "custom:actor_id"), None)
    if not actor:
        sys.exit(f"{email} has no custom:actor_id")
    return actor


def main() -> None:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--email")
    g.add_argument("--actor-id")
    ap.add_argument("--yes", action="store_true", help="actually delete (default: dry run)")
    ap.add_argument("--delete-cognito-user", action="store_true")
    args = ap.parse_args()

    out = get_outputs()
    memory_id, table, bucket, pool_id = require(out, "MemoryId", "UserTableName", "WorkspaceBucketName", "UserPoolId")
    idp = boto3.client("cognito-idp", region_name=REGION)
    actor = args.actor_id or resolve_actor(idp, pool_id, args.email)
    dry = not args.yes
    tag = "[dry-run] " if dry else ""
    print(f"{tag}deleting data for actorId={actor}")

    dp = boto3.client("bedrock-agentcore", region_name=REGION)
    s3 = boto3.client("s3", region_name=REGION)
    ddb = boto3.resource("dynamodb", region_name=REGION).Table(table)

    # 1. short-term events + session workspaces
    sessions = [s["sessionId"] for s in paginate(dp.list_sessions, "sessionSummaries", memoryId=memory_id, actorId=actor)]
    n_events = n_objs = 0
    for sid in sessions:
        for ev in paginate(dp.list_events, "events", memoryId=memory_id, actorId=actor, sessionId=sid,
                           includePayloads=False):
            n_events += 1
            if not dry:
                dp.delete_event(memoryId=memory_id, actorId=actor, sessionId=sid, eventId=ev["eventId"])
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=f"workspace/{sid}/"):
            keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            n_objs += len(keys)
            if keys and not dry:
                s3.delete_objects(Bucket=bucket, Delete={"Objects": keys, "Quiet": True})
    print(f"{tag}sessions={len(sessions)} events={n_events} workspace_objects={n_objs}")

    # 2. long-term records in the actor's namespace tree
    prefix = f"/u/{actor}/"
    n_rec = 0
    for rec in list(paginate(dp.list_memory_records, "memoryRecordSummaries", memoryId=memory_id,
                             namespacePath=prefix, maxResults=100)):
        ns = (rec.get("namespaces") or [prefix])[0]
        if not ns.startswith(prefix):  # paranoia: never delete outside the actor's tree
            continue
        n_rec += 1
        if not dry:
            dp.delete_memory_record(memoryId=memory_id, memoryRecordId=rec["memoryRecordId"], namespace=ns)
    print(f"{tag}memory_records={n_rec}")

    # 3. DynamoDB profile / goals
    from boto3.dynamodb.conditions import Key
    items, kw = [], {"KeyConditionExpression": Key("actor_id").eq(actor), "ProjectionExpression": "actor_id, #i",
                     "ExpressionAttributeNames": {"#i": "item"}}
    while True:
        r = ddb.query(**kw)
        items += r["Items"]
        if "LastEvaluatedKey" not in r:
            break
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]
    if not dry:
        with ddb.batch_writer() as bw:
            for it in items:
                bw.delete_item(Key={"actor_id": it["actor_id"], "item": it["item"]})
    print(f"{tag}ddb_items={len(items)}")

    # 4. optional: Cognito user
    if args.delete_cognito_user and args.email:
        if not dry:
            idp.admin_delete_user(UserPoolId=pool_id, Username=args.email)
        print(f"{tag}cognito user {args.email} deleted")
    if dry:
        print("dry run only; re-run with --yes to delete")


if __name__ == "__main__":
    main()
