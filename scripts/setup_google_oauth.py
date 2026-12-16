#!/usr/bin/env python3
"""Set up the Google Docs 3LO connector (AgentCore Identity USER_FEDERATION) for muse-demo.

Dry run by default; pass --apply to make changes. Idempotent (safe to re-run). Never prints the client secret.

1. Create (or update) the AgentCore Identity OAuth2 credential provider `muse-google` (vendor GoogleOauth2).
2. Print its AgentCore callback URL -> register it in Google Cloud Console as an "Authorized redirect URI".
3. Add the CloudFront return page https://<cf>/oauth-callback.html to the runtime's workload identity
   allowedResourceOauth2ReturnUrls (workload identity name comes from get-agent-runtime).
4. Print the cdk command that sets GOOGLE_PROVIDER_NAME on the runtime.

Credentials: --client-id + --client-secret, or env GOOGLE_CLIENT_SECRET (keeps the secret out of shell history),
or --secret-id <Secrets Manager secret> whose SecretString is JSON {"client_id": ..., "client_secret": ...}
(also accepts clientId/clientSecret, or Google's downloaded client JSON {"web": {...}}).

Examples:
  python scripts/setup_google_oauth.py --client-id 123.apps.googleusercontent.com          # dry run
  GOOGLE_CLIENT_SECRET=... python scripts/setup_google_oauth.py --client-id ... --apply
  python scripts/setup_google_oauth.py --secret-id muse/google-oauth-client --apply
  python scripts/setup_google_oauth.py --apply            # provider exists: only (re)check the return URL
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parent.parent
OUTPUTS_FILE = ROOT / "cdk" / "deployed-outputs.json"
REGION = os.environ.get("MUSE_REGION", "ap-northeast-1")
PROVIDER_NAME = "muse-google"
RETURN_PATH = "/oauth-callback.html"  # keep in sync with cdk/stacks/constants.py OAUTH_RETURN_PATH


def _err_code(e: ClientError) -> str:
    return e.response.get("Error", {}).get("Code", "")


def load_outputs() -> dict:
    if OUTPUTS_FILE.is_file():
        return json.loads(OUTPUTS_FILE.read_text())
    return {}


def parse_client_json(raw: str) -> tuple[str, str]:
    d = json.loads(raw)
    if isinstance(d, dict) and isinstance(d.get("web"), dict):  # Google "Download JSON" format
        d = d["web"]
    cid = d.get("client_id") or d.get("clientId") or ""
    sec = d.get("client_secret") or d.get("clientSecret") or ""
    if not cid or not sec:
        raise ValueError("secret JSON needs client_id and client_secret")
    return cid, sec


def resolve_credentials(args, session) -> tuple[str, str]:
    cid, sec = args.client_id or "", args.client_secret or os.environ.get("GOOGLE_CLIENT_SECRET", "")
    if args.secret_id:
        sm = session.client("secretsmanager", region_name=args.secret_region or args.region)
        raw = sm.get_secret_value(SecretId=args.secret_id)["SecretString"]
        s_cid, s_sec = parse_client_json(raw)
        cid, sec = cid or s_cid, sec or s_sec
    return cid, sec


def runtime_id_from(outputs: dict, explicit: str) -> str:
    if explicit:
        return explicit
    if outputs.get("RuntimeId"):
        return outputs["RuntimeId"]
    arn = outputs.get("runtimeArn") or outputs.get("RuntimeArn") or ""
    return arn.rsplit("/", 1)[-1] if "/" in arn else ""


def return_url_from(outputs: dict, explicit: str) -> str:
    if explicit:
        return explicit
    cf = outputs.get("cfDomain") or outputs.get("DistributionDomainName") or ""
    return f"https://{cf}{RETURN_PATH}" if cf else ""


def provider_config(cid: str, sec: str) -> dict:
    return {"googleOauth2ProviderConfig": {"clientId": cid, "clientSecret": sec}}


def ensure_provider(ctl, name: str, cid: str, sec: str, apply: bool, update_secret: bool) -> str:
    """Returns the AgentCore callback URL ("" if not known yet in dry-run)."""
    try:
        cur = ctl.get_oauth2_credential_provider(name=name)
    except ClientError as e:
        if _err_code(e) != "ResourceNotFoundException":
            raise
        cur = None

    if cur is None:
        if not (cid and sec):
            sys.exit(f"credential provider {name!r} does not exist: pass --client-id and --client-secret "
                     "(or GOOGLE_CLIENT_SECRET / --secret-id)")
        print(f"[provider] {name}: not found -> CREATE (vendor GoogleOauth2, clientId={cid}, clientSecret=***)")
        if not apply:
            print("[provider] dry run: the callback URL is issued on creation; re-run with --apply")
            return ""
        resp = ctl.create_oauth2_credential_provider(
            name=name, credentialProviderVendor="GoogleOauth2", oauth2ProviderConfigInput=provider_config(cid, sec),
            tags={"project": "muse-demo"},
        )
        print(f"[provider] created {resp['credentialProviderArn']}")
        return resp.get("callbackUrl", "")

    vendor = cur.get("credentialProviderVendor")
    if vendor != "GoogleOauth2":
        sys.exit(f"credential provider {name!r} exists with vendor {vendor}, expected GoogleOauth2")
    cur_cid = ((cur.get("oauth2ProviderConfigOutput") or {}).get("googleOauth2ProviderConfig") or {}).get("clientId", "")
    print(f"[provider] {name}: exists ({cur['credentialProviderArn']}), clientId={cur_cid}")
    want_update = bool(cid and sec) and (cid != cur_cid or update_secret)
    if cid and cid != cur_cid and not sec:
        sys.exit("client id differs from the existing provider: also pass the client secret to update it")
    if want_update:
        print(f"[provider] UPDATE clientId={cid}, clientSecret=***")
        if apply:
            resp = ctl.update_oauth2_credential_provider(
                name=name, credentialProviderVendor="GoogleOauth2", oauth2ProviderConfigInput=provider_config(cid, sec))
            return resp.get("callbackUrl") or cur.get("callbackUrl", "")
    else:
        print("[provider] no change" + ("" if update_secret or not sec else " (same client id; pass --update-secret to rotate the secret)"))
    return cur.get("callbackUrl", "")


def workload_identity_name(ctl, runtime_id: str) -> tuple[str, dict]:
    rt = ctl.get_agent_runtime(agentRuntimeId=runtime_id)
    arn = (rt.get("workloadIdentityDetails") or {}).get("workloadIdentityArn", "")
    if not arn:
        sys.exit(f"runtime {runtime_id} has no workloadIdentityDetails (is it deployed with a JWT authorizer?)")
    return arn.rsplit("/", 1)[-1], rt


def ensure_return_url(ctl, wi_name: str, url: str, apply: bool) -> None:
    wi = ctl.get_workload_identity(name=wi_name)
    urls = list(wi.get("allowedResourceOauth2ReturnUrls") or [])
    print(f"[workload] {wi_name}: allowedResourceOauth2ReturnUrls={urls}")
    if url in urls:
        print(f"[workload] {url} already allowed -> no change")
        return
    print(f"[workload] ADD {url}")
    if apply:
        ctl.update_workload_identity(name=wi_name, allowedResourceOauth2ReturnUrls=urls + [url])
        print("[workload] updated")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--client-id", default="")
    ap.add_argument("--client-secret", default="", help="prefer env GOOGLE_CLIENT_SECRET or --secret-id")
    ap.add_argument("--secret-id", default="", help="Secrets Manager secret with the Google client JSON")
    ap.add_argument("--secret-region", default="", help="region of --secret-id (default --region)")
    ap.add_argument("--name", default=PROVIDER_NAME, help="credential provider name (default muse-google)")
    ap.add_argument("--region", default=REGION)
    ap.add_argument("--runtime-id", default="", help="default: from cdk/deployed-outputs.json runtimeArn")
    ap.add_argument("--return-url", default="", help=f"default: https://<cfDomain>{RETURN_PATH}")
    ap.add_argument("--update-secret", action="store_true", help="update the provider even if the client id is unchanged")
    ap.add_argument("--apply", action="store_true", help="make changes (default: dry run)")
    args = ap.parse_args(argv)

    print(f"== muse-demo Google 3LO setup ({'APPLY' if args.apply else 'DRY RUN'}) region={args.region}")
    session = boto3.Session()
    ctl = session.client("bedrock-agentcore-control", region_name=args.region)
    outputs = load_outputs()
    cid, sec = resolve_credentials(args, session)

    callback = ensure_provider(ctl, args.name, cid, sec, args.apply, args.update_secret)

    runtime_id = runtime_id_from(outputs, args.runtime_id)
    return_url = return_url_from(outputs, args.return_url)
    rt: dict = {}
    if not runtime_id or not return_url:
        print("[workload] skipped: runtime id / CloudFront domain unknown (deploy first and run "
              "scripts/stack_outputs.py --write, or pass --runtime-id and --return-url)")
    else:
        wi_name, rt = workload_identity_name(ctl, runtime_id)
        ensure_return_url(ctl, wi_name, return_url, args.apply)

    env = rt.get("environmentVariables") or {}
    print()
    print("== Next steps")
    if callback:
        print("1. Google Cloud Console > APIs & Services > Credentials > your OAuth client (Web application)")
        print("   > Authorized redirect URIs, add exactly:")
        print(f"     {callback}")
    else:
        print("1. Run again with --apply to create the provider; it prints the AgentCore callback URL to register in Google.")
    if rt:
        print(f"   (runtime env now: GOOGLE_PROVIDER_NAME={env.get('GOOGLE_PROVIDER_NAME', '')!r} "
              f"OAUTH_CALLBACK_URL={env.get('OAUTH_CALLBACK_URL', '')!r})")
    ok_env = rt and env.get("GOOGLE_PROVIDER_NAME") == args.name and env.get("OAUTH_CALLBACK_URL") == return_url
    if ok_env:
        print("   Runtime already configured for this provider; no redeploy needed.")
    else:
        print("2. Point the runtime at the provider and upload web/oauth-callback.html (review the diff first):")
        print("     cd cdk && export JSII_RUNTIME_PACKAGE_CACHE=disabled && ../edge/build.sh")
        print(f"     npx -y aws-cdk@2.1150.0 diff --all -c googleProviderName={args.name}")
        print(f"     npx -y aws-cdk@2.1150.0 deploy --all -c googleProviderName={args.name}")
        print(f"   Every later deploy must pass -c googleProviderName={args.name} too, otherwise the runtime falls back to mock docs.")
        print("   Then re-run this script with --apply (idempotent) to confirm the return URL is still allowed.")
    print("3. Demo: docs/google-3lo-demo.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
