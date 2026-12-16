# muse-demo CDK / edge / scripts

## Stacks
| Stack | Region | Contents |
|---|---|---|
| MuseAuth | ap-northeast-1 | Cognito user pool (admin-create only, ESSENTIALS, immutable `custom:actor_id`), Managed Login domain `muse-demo-<sha256(account,region)[:10]>` (override `-c cognitoDomainPrefix=`), `web` client (public, code+PKCE, ADMIN_USER_PASSWORD_AUTH, 15m/15m/1d), Pre Token Generation V2 (`lambdas/pre_token`), IAM OIDC provider |
| MuseData | ap-northeast-1 | AgentCore Memory (`/u/{actorId}/facts|preferences|episodes`, 30-day events), DynamoDB `MuseUserData`, S3 workspace bucket, `MuseUserDataRole` (AssumeRoleWithWebIdentity + TagSession, aud = web client, ABAC on `${aws:PrincipalTag/actorId}`) |
| MuseRuntime | ap-northeast-1 | AgentCore Runtime from `../agent` (linux/amd64, V2, `CpuConfigurations` X86_64 override), JWT authorizer (Cognito discovery URL, allowedClients=[web]), header allowlist, execution role without Memory/DynamoDB access |
| MuseWaf | us-east-1 | WAF WebACL (CLOUDFRONT): rate limit 300/5min/IP, IpReputation, KnownBadInputs, CommonRuleSet |
| MuseWeb | ap-northeast-1 (+ auto `edge-lambda-stack-*` in us-east-1) | private S3 + OAC, CloudFront (`/api/*` -> `bedrock-agentcore.ap-northeast-1.amazonaws.com`), Lambda@Edge viewer-request on all behaviors, security headers policy, BucketDeployment of `../web` + generated `config.js` |

## CloudFront domain / Cognito callback chicken-and-egg: phased deploy
Lambda@Edge cannot use env vars, and its `config.json` (user pool id, client id, Cognito domain, runtime ARN) must
contain concrete values, not CloudFormation tokens. The Cognito callback URL needs the CloudFront domain, which only
exists after MuseWeb is deployed. Approach (no custom resources, CloudFormation stays the owner of every setting):

1. **Phase 1** `cdk deploy MuseAuth MuseData MuseRuntime`. Callback/logout URLs are `https://localhost/...` placeholders.
2. `scripts/stack_outputs.py --write` reads describe-stacks into `cdk/deployed-outputs.json` (gitignored).
3. **Phase 2** `cdk deploy --exclusively MuseWaf MuseWeb edge-lambda-stack-*`. At synth time `app.py` writes
   `edge/dist/config.json` from that file. `allowedHosts` is still empty, so the edge accepts any `*.cloudfront.net`
   Host and builds `redirect_uri` from the Host header. Cognito still rejects any redirect URI that is not registered.
4. `stack_outputs.py --write` again, which now includes `cfDomain`.
5. **Phase 3** `cdk deploy --all`. The Cognito client gets `https://<cf>/oauth2/callback` and `https://<cf>/`.
   The Runtime gets `OAUTH_CALLBACK_URL=https://<cf>/oauth-callback.html` (Google 3LO return page, see `docs/google-3lo-demo.md`). The edge config pins `allowedHosts=[<cf>]`.
   From this point every later `cdk deploy --all` makes no further changes.

If `deployed-outputs.json` is missing, synth still works: the edge config gets `"configured": false` and the
edge function answers 503.

`scripts/deploy.sh` runs all of the above, then `apply_memory_policy.py` and `create_demo_users.py`.

## Commands
```bash
cd cdk && python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
export JSII_RUNTIME_PACKAGE_CACHE=disabled      # needed if ~/.cache is group-writable (jsii refuses it)
../edge/build.sh && npx -y aws-cdk@2.1150.0 synth   # CLI >= 2.1149 is required for aws-cdk-lib 2.279.0
.venv/bin/python -m pytest -q tests             # CDK assertions + pre-token lambda
(cd ../edge && npm test)                        # node:test
```
Context flags: `modelId`, `googleProviderName` (e.g. `muse-google`, created by `scripts/setup_google_oauth.py`), `knowledgeBackend`, `awsContextId`, `cognitoDomainPrefix`, `cfDomain`.

## Known limitations
- CloudFront uses its default `*.cloudfront.net` certificate. With that certificate the viewer TLS policy is fixed
  (TLSv1), so `TLS1.2_2021` only applies once you attach a custom domain and ACM certificate.
- Lambda@Edge runs on `nodejs20.x` (per spec). AWS lists it as deprecated, and creation will be blocked on 2027-07-29.
- The S3 workspace condition uses `StringLike aws:AgentCoreRuntimeSourceArn = arn:...:runtime/muse_agent-*` instead of
  the exact ARN. The exact ARN would create a role <-> runtime circular reference.
- Episodic reflections are not configured: a reflection namespace must be a prefix of the episodic namespace.
