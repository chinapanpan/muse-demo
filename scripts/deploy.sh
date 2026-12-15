#!/usr/bin/env bash
# muse-demo deploy (phased, because Lambda@Edge config + Cognito callback need values that only exist after deploy).
#   Phase 1: MuseAuth, MuseData, MuseRuntime            -> write cdk/deployed-outputs.json
#   Phase 2: MuseWaf, MuseWeb (+ edge-lambda-stack)     -> edge config.json now has real pool/client/runtime
#   Phase 3: cdk deploy --all with cfDomain known       -> Cognito callback/logout URLs, Runtime OAUTH_CALLBACK_URL,
#                                                          edge allowedHosts pinned to the CloudFront domain
#   Then: apply Memory resource policy, create demo users.
# Usage: scripts/deploy.sh [--yes]   (--yes skips the confirmation after each cdk diff)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CDK="npx -y aws-cdk@2.1150.0"          # CLI >= 2.1149 needed for aws-cdk-lib 2.279.0 cloud assembly schema
export JSII_RUNTIME_PACKAGE_CACHE=disabled
export AWS_REGION=ap-northeast-1
YES="${1:-}"

confirm() { [ "$YES" = "--yes" ] && return 0; read -r -p "$1 [y/N] " a; [ "$a" = "y" ] || { echo aborted; exit 1; }; }

step() { echo; echo "=== $* ==="; }

step "venv"
cd "$ROOT/cdk"
[ -d .venv ] || python3.12 -m venv .venv
.venv/bin/pip install -q -r requirements-dev.txt
PY="$ROOT/cdk/.venv/bin/python"

step "edge build + unit tests"
"$ROOT/edge/build.sh"
(cd "$ROOT/edge" && node --test test/*.test.js >/dev/null && echo "edge tests ok")
(cd "$ROOT/cdk" && .venv/bin/python -m pytest -q tests)

deploy() {  # deploy <stacks...>
  (cd "$ROOT/cdk" && $CDK diff "$@" || true)
  confirm "deploy $*?"
  (cd "$ROOT/cdk" && timeout 3600 $CDK deploy --require-approval never "$@")
}

step "phase 1: auth / data / runtime"
deploy MuseAuth MuseData MuseRuntime
"$PY" "$ROOT/scripts/stack_outputs.py" --write

step "phase 2: waf / web (edge config from phase-1 outputs)"
deploy --exclusively MuseWaf MuseWeb "edge-lambda-stack-*"
"$PY" "$ROOT/scripts/stack_outputs.py" --write

step "phase 3: converge everything with the CloudFront domain"
deploy --all
"$PY" "$ROOT/scripts/stack_outputs.py" --write

step "memory resource policy (guardrail)"
"$PY" "$ROOT/scripts/apply_memory_policy.py" || echo "WARN: memory resource policy not applied (see message above)"

step "demo users"
"$PY" "$ROOT/scripts/create_demo_users.py"

CF=$("$PY" -c "import json;print(json.load(open('$ROOT/cdk/deployed-outputs.json'))['cfDomain'])")
echo; echo "Done. Open https://$CF/  (e2e: $PY scripts/e2e_test.py --reset-passwords)"
