#!/usr/bin/env python3
"""Guardrails: attach a deny-only resource policy to the AgentCore Memory (see design.md §4.6):
the Runtime execution role is denied every action, and per-user (actorId-tagged) sessions are denied
anything outside their own actor / /u/<actorId>/ subtree.

PutResourcePolicy support for Memory resources is not documented everywhere (see design.md §10);
failures are printed with the reason and the script exits non-zero.
"""
import argparse
import json
import sys

import boto3
from botocore.exceptions import ClientError

from stack_outputs import REGION, get_outputs, require


TAG = "${aws:PrincipalTag/actorId}"
TAGGED = {"Null": {"aws:PrincipalTag/actorId": "false"}}  # only principals carrying a per-user tag
EVENT_ACTIONS = ["bedrock-agentcore:CreateEvent", "bedrock-agentcore:ListEvents", "bedrock-agentcore:GetEvent",
                 "bedrock-agentcore:DeleteEvent", "bedrock-agentcore:ListSessions"]
RECORD_QUERY_ACTIONS = ["bedrock-agentcore:RetrieveMemoryRecords", "bedrock-agentcore:ListMemoryRecords"]
RECORD_ID_ACTIONS = ["bedrock-agentcore:GetMemoryRecord", "bedrock-agentcore:DeleteMemoryRecord",
                     "bedrock-agentcore:BatchCreateMemoryRecords", "bedrock-agentcore:BatchUpdateMemoryRecords",
                     "bedrock-agentcore:BatchDeleteMemoryRecords"]


def build_policy(memory_arn: str, exec_role_arn: str) -> dict:
    """Deny-only guardrails (the identity policy on MuseUserDataRole is the primary control):
    1) the Runtime execution role can never use Memory;
    2) a principal carrying an actorId session tag can only touch its own actor / /u/<actorId>/ subtree
       (repeats the identity-policy rule on the resource, so a later over-broad grant cannot break isolation);
    3) tagged principals may not enumerate actors."""
    own_ns = f"/u/{TAG}/*"
    return {
        "Version": "2012-10-17",
        "Statement": [
            {"Sid": "DenyRuntimeExecutionRole", "Effect": "Deny", "Principal": {"AWS": exec_role_arn},
             "Action": "bedrock-agentcore:*", "Resource": memory_arn},
            {"Sid": "DenyOtherActorsEvents", "Effect": "Deny", "Principal": "*", "Action": EVENT_ACTIONS,
             "Resource": memory_arn,
             "Condition": {**TAGGED, "StringNotEquals": {"bedrock-agentcore:actorId": TAG}}},
            # request must scope to own subtree via namespacePath OR namespace (both conditions ANDed:
            # deny only if neither key matches; a missing key counts as "not like")
            {"Sid": "DenyOtherActorsRecordQueries", "Effect": "Deny", "Principal": "*",
             "Action": RECORD_QUERY_ACTIONS, "Resource": memory_arn,
             "Condition": {**TAGGED, "StringNotLike": {"bedrock-agentcore:namespacePath": own_ns,
                                                       "bedrock-agentcore:namespace": own_ns}}},
            {"Sid": "DenyOtherActorsRecordsById", "Effect": "Deny", "Principal": "*",
             "Action": RECORD_ID_ACTIONS, "Resource": memory_arn,
             "Condition": {**TAGGED, "StringNotLike": {"bedrock-agentcore:namespace": own_ns}}},
            {"Sid": "DenyActorEnumeration", "Effect": "Deny", "Principal": "*",
             "Action": ["bedrock-agentcore:ListActors"], "Resource": memory_arn, "Condition": TAGGED},
        ],
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", action="store_true", help="only print the current policy")
    ap.add_argument("--delete", action="store_true", help="remove the resource policy")
    args = ap.parse_args()

    memory_arn, exec_role_arn = require(get_outputs(), "MemoryArn", "ExecutionRoleArn")
    ctl = boto3.client("bedrock-agentcore-control", region_name=REGION)
    try:
        if args.show:
            print(json.dumps(json.loads(ctl.get_resource_policy(resourceArn=memory_arn)["policy"]), indent=2))
            return
        if args.delete:
            ctl.delete_resource_policy(resourceArn=memory_arn)
            print("resource policy deleted")
            return
        policy = build_policy(memory_arn, exec_role_arn)
        resp = ctl.put_resource_policy(resourceArn=memory_arn, policy=json.dumps(policy))
        print("PutResourcePolicy OK on", memory_arn)
        print(json.dumps(json.loads(resp.get("policy", json.dumps(policy))), indent=2))
    except ClientError as e:
        err = e.response.get("Error", {})
        print(f"PutResourcePolicy/GetResourcePolicy FAILED: {err.get('Code')}: {err.get('Message')}", file=sys.stderr)
        print("Isolation still holds (exec role has no Memory permissions), but the RBP guardrail is missing.",
              file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
