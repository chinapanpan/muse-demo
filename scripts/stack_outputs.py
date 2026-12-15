#!/usr/bin/env python3
"""Read muse-demo CloudFormation stack outputs (describe-stacks) and optionally write cdk/deployed-outputs.json.

cdk/app.py reads deployed-outputs.json to bake the Lambda@Edge config.json and the Cognito callback URL
(two-phase deploy, see README). Usage:  python scripts/stack_outputs.py [--write]
"""
import argparse
import json
import os
import sys
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

REGION = os.environ.get("MUSE_REGION", "ap-northeast-1")
STACKS = ["MuseAuth", "MuseData", "MuseRuntime", "MuseWeb"]
CDK_OUTPUTS_FILE = Path(__file__).resolve().parent.parent / "cdk" / "deployed-outputs.json"


def get_outputs(region: str = REGION) -> dict:
    """Flat {OutputKey: value} across all muse stacks that exist."""
    cfn = boto3.client("cloudformation", region_name=region)
    out: dict = {}
    for name in STACKS:
        try:
            st = cfn.describe_stacks(StackName=name)["Stacks"][0]
        except ClientError as e:
            if "does not exist" in str(e):
                continue
            raise
        for o in st.get("Outputs", []):
            out[o["OutputKey"]] = o["OutputValue"]
    return out


def require(outputs: dict, *keys: str) -> list:
    missing = [k for k in keys if not outputs.get(k)]
    if missing:
        sys.exit(f"missing stack outputs {missing}; deploy the stacks first")
    return [outputs[k] for k in keys]


def cdk_config(outputs: dict) -> dict:
    return {
        "userPoolId": outputs.get("UserPoolId", ""),
        "clientId": outputs.get("WebClientId", ""),
        "cognitoDomain": outputs.get("CognitoDomain", ""),
        "runtimeArn": outputs.get("RuntimeArn", ""),
        "cfDomain": outputs.get("DistributionDomainName", ""),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help=f"write {CDK_OUTPUTS_FILE}")
    args = ap.parse_args()
    outputs = get_outputs()
    cfg = cdk_config(outputs)
    if args.write:
        CDK_OUTPUTS_FILE.write_text(json.dumps(cfg, indent=2) + "\n")
        print(f"wrote {CDK_OUTPUTS_FILE}")
    print(json.dumps(cfg, indent=2))


if __name__ == "__main__":
    main()
