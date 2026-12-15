#!/usr/bin/env bash
# Bundle the Lambda@Edge handler into edge/dist/index.js (single file, deps inlined).
# config.json is NOT bundled; cdk/app.py writes edge/dist/config.json at synth time.
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -d node_modules/esbuild ] || [ ! -d node_modules/aws-jwt-verify ]; then
  npm ci --no-audit --no-fund
fi
mkdir -p dist
npx --no-install esbuild src/handler.js --bundle --platform=node --target=node20 \
  --format=cjs --minify --legal-comments=none --outfile=dist/index.js
echo "edge bundle: $(wc -c < dist/index.js) bytes -> $(pwd)/dist/index.js"
