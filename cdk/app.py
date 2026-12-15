#!/usr/bin/env python3
"""muse-demo CDK app.

Stacks: MuseAuth, MuseData, MuseRuntime (ap-northeast-1), MuseWaf (us-east-1), MuseWeb (ap-northeast-1,
CloudFront + Lambda@Edge; the EdgeFunction construct adds its own us-east-1 support stack).
See README "Deploy" for the phased deploy (scripts/deploy.sh).
"""
import aws_cdk as cdk

from stacks.app_builder import build

app = cdk.App()
result = build(app)
if not result["edge_config"]["configured"]:
    print("[muse] edge/dist/config.json is a placeholder (no deployed-outputs.json yet). "
          "Deploy MuseAuth/MuseData/MuseRuntime first, then run scripts/stack_outputs.py --write (deploy.sh does this).")
app.synth()
