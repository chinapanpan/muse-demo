"""Builds all muse-demo stacks. Shared by app.py and the unit tests."""
import hashlib
import json
import os
import subprocess
from pathlib import Path

import aws_cdk as cdk

from .auth_stack import AuthStack
from .constants import EDGE_REGION, MAIN_REGION, OAUTH_RETURN_PATH
from .data_stack import DataStack
from .runtime_stack import RuntimeStack
from .waf_stack import WafStack
from .web_stack import EDGE_DIST, ROOT, WebStack

CDK_DIR = Path(__file__).resolve().parent.parent
DEPLOYED_OUTPUTS = CDK_DIR / "deployed-outputs.json"  # written by scripts/stack_outputs.py (gitignored)


def load_deployed_outputs(path: Path = DEPLOYED_OUTPUTS) -> dict:
    if path.is_file():
        return json.loads(path.read_text())
    return {}


def write_edge_config(outputs: dict, cf_domain: str | None, region: str = MAIN_REGION) -> dict:
    """Lambda@Edge has no env vars, so its config is baked into the code asset at synth time."""
    if not (EDGE_DIST / "index.js").is_file():
        subprocess.run([str(ROOT / "edge" / "build.sh")], check=True)
    keys = ("userPoolId", "clientId", "cognitoDomain", "runtimeArn")
    cfg = {
        "configured": all(outputs.get(k) for k in keys),
        "region": region,
        **{k: outputs.get(k, "") for k in keys},
        "allowedHosts": [cf_domain] if cf_domain else [],  # empty -> any *.cloudfront.net host (phase 2 only)
    }
    (EDGE_DIST / "config.json").write_text(json.dumps(cfg, indent=2) + "\n")
    return cfg


def build(app: cdk.App, outputs: dict | None = None, write_edge: bool = True) -> dict:
    account = os.environ.get("CDK_DEFAULT_ACCOUNT")
    outputs = load_deployed_outputs() if outputs is None else outputs
    cf_domain = app.node.try_get_context("cfDomain") or outputs.get("cfDomain") or None

    main_env = cdk.Environment(account=account, region=MAIN_REGION)
    edge_env = cdk.Environment(account=account, region=EDGE_REGION)

    # Stable but non-guessable-ish Cognito domain prefix: derived from account+region, overridable via context.
    seed = f"{account or 'local'}:{MAIN_REGION}:muse-demo"
    domain_prefix = app.node.try_get_context("cognitoDomainPrefix") or (
        "muse-demo-" + hashlib.sha256(seed.encode()).hexdigest()[:10])

    auth = AuthStack(app, "MuseAuth", env=main_env, domain_prefix=domain_prefix, cf_domain=cf_domain)
    data = DataStack(
        app, "MuseData", env=main_env,
        user_pool_id=auth.user_pool.user_pool_id,
        web_client_id=auth.web_client.user_pool_client_id,
        oidc_provider_arn=auth.oidc_provider.oidc_provider_arn,
    )
    runtime = RuntimeStack(
        app, "MuseRuntime", env=main_env,
        discovery_url=auth.discovery_url,
        web_client_id=auth.web_client.user_pool_client_id,
        issuer_url=auth.user_pool.user_pool_provider_url,
        memory_id=data.memory.memory_id,
        user_table_name=data.table.table_name,
        user_data_role_arn=data.user_data_role.role_arn,
        workspace_bucket_name=data.workspace_bucket.bucket_name,
        model_id=app.node.try_get_context("modelId") or "jp.anthropic.claude-sonnet-5-5",
        google_provider_name=app.node.try_get_context("googleProviderName") or "",
        oauth_callback_url=f"https://{cf_domain}{OAUTH_RETURN_PATH}" if cf_domain else "",
        knowledge_backend=app.node.try_get_context("knowledgeBackend") or "local",
        aws_context_id=app.node.try_get_context("awsContextId") or "",
    )

    if write_edge:
        edge_cfg = write_edge_config(outputs, cf_domain)
    else:  # unit tests: do not touch edge/dist/config.json
        if not (EDGE_DIST / "index.js").is_file():
            subprocess.run([str(ROOT / "edge" / "build.sh")], check=True)
        edge_cfg = {"configured": False}
    waf = WafStack(app, "MuseWaf", env=edge_env, cross_region_references=True)
    web = WebStack(
        app, "MuseWeb", env=main_env, cross_region_references=True,
        web_acl_arn=waf.web_acl_arn,
        agentcore_host=f"bedrock-agentcore.{MAIN_REGION}.amazonaws.com",
    )
    # Edge config comes from deployed outputs of these stacks (two-phase deploy), so order explicitly.
    web.add_stack_dependency(runtime)
    web.add_stack_dependency(auth)

    for s in (auth, data, runtime, waf, web):
        cdk.Tags.of(s).add("project", "muse-demo")
    return {"auth": auth, "data": data, "runtime": runtime, "waf": waf, "web": web, "edge_config": edge_cfg}
