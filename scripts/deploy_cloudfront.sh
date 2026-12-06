#!/usr/bin/env bash
set -euo pipefail

unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_DEFAULT_PROFILE AWS_PROFILE
export AWS_PROFILE="portfolio"
export AWS_REGION="${AWS_REGION:-us-west-2}"

ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
BUCKET_NAME="crm-multiagent-web-${ACCOUNT_ID}-${AWS_REGION}"
LAMBDA_NAME="crm-multiagent-api-origin"
DIST_ID="${CLOUDFRONT_DIST_ID:-E3L0WA0EECSNT2}"
RATE_LIMITER_LAYER="arn:aws:lambda:${AWS_REGION}:${ACCOUNT_ID}:layer:portfolio-bedrock-rate-limiter:2"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

echo "=== Deploying CRM Multi-Agent Ops to AWS (${ACCOUNT_ID} / ${AWS_REGION}) ==="

# 1. Build clean Python 3.12 x86_64 Lambda deployment package with Pydantic v2 & tenacity
BUILD_DIR="/tmp/crm_multiagent_lambda_build"
TMP_ZIP="/tmp/crm_multiagent_lambda.zip"
rm -rf "$BUILD_DIR" "$TMP_ZIP"
mkdir -p "$BUILD_DIR"

uv pip install \
  --target "$BUILD_DIR" \
  --python-platform x86_64-manylinux2014 \
  --python-version 3.12 \
  pydantic tenacity >/dev/null

cp -R "$REPO_ROOT/backend" "$BUILD_DIR/backend"
mkdir -p "$BUILD_DIR/sql" "$BUILD_DIR/data" "$BUILD_DIR/benchmarks"
cp "$REPO_ROOT/sql/schema.sql" "$BUILD_DIR/sql/schema.sql"
cp "$REPO_ROOT/data/tickets_40.jsonl" "$BUILD_DIR/data/tickets_40.jsonl"
cp "$REPO_ROOT/benchmarks/results.json" "$BUILD_DIR/benchmarks/results.json"

(cd "$BUILD_DIR" && find . -name "__pycache__" -type d -exec rm -rf {} + && zip -qr "$TMP_ZIP" .)
echo "Lambda package size: $(du -h "$TMP_ZIP" | awk '{print $1}')"

# 2. Deploy code to AWS Lambda & ensure portfolio-bedrock-rate-limiter:2 layer remains attached
aws lambda update-function-code \
  --function-name "$LAMBDA_NAME" \
  --zip-file "fileb://${TMP_ZIP}" >/dev/null
aws lambda wait function-updated --function-name "$LAMBDA_NAME"

aws lambda update-function-configuration \
  --function-name "$LAMBDA_NAME" \
  --runtime python3.12 \
  --handler backend.lambda_handler.lambda_handler \
  --layers "$RATE_LIMITER_LAYER" >/dev/null
aws lambda wait function-updated --function-name "$LAMBDA_NAME"

# 3. Sync Operations Blueprint UI (web/index.html + docs/architecture.svg) to private S3 origin
aws s3 cp "$REPO_ROOT/web/index.html" "s3://${BUCKET_NAME}/index.html" --content-type "text/html; charset=utf-8"
aws s3 cp "$REPO_ROOT/docs/architecture.svg" "s3://${BUCKET_NAME}/architecture.svg" --content-type "image/svg+xml"

# 4. Invalidate CloudFront distribution
INV_ID="$(aws cloudfront create-invalidation --distribution-id "$DIST_ID" --paths "/*" --query Invalidation.Id --output text)"
echo "CloudFront invalidation created: ${INV_ID}"
echo "Live URL: https://d3212ddv92kwfu.cloudfront.net/"
