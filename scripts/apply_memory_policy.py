#!/usr/bin/env python3
"""Guardrail: attach a resource policy to the AgentCore Memory that DENIES the Runtime execution role every
bedrock-agentcore action. Personal data must only be reached with per-user (AssumeRoleWithWebIdentity) creds.

PutResourcePolicy support for Memory resources is not documented everywhere (see design.md §10);
failures are printed with the reason and the script exits non-zero.
"""
import argparse
import json
import sys

import boto3
from botocore.exceptions import ClientError

from stack_outputs import REGION, get_outputs, require


def build_policy(memory_arn: str, exec_role_arn: str) -> dict:
    return {
        "Version": "2012-10-17",
        "Statement": [{
            "Sid": "DenyRuntimeExecutionRole",
            "Effect": "Deny",
            "Principal": {"AWS": exec_role_arn},
            "Action": "bedrock-agentcore:*",
            "Resource": memory_arn,
        }],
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
