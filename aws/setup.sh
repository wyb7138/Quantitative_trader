#!/usr/bin/env bash
# One-time AWS infrastructure setup for Quant_trader.
# Edit the variables below, then run:  bash aws/setup.sh
# Safe to re-run — skips resources that already exist.
#
# Prerequisites: AWS CLI configured (aws configure), and an IAM user/role
# with permissions to create S3, DynamoDB, SNS, Lambda, EventBridge resources.

set -uo pipefail

# Disable the AWS CLI pager so commands print directly instead of opening
# `less` (which otherwise freezes the script waiting for a keypress).
export AWS_PAGER=""

# ── Configuration — edit these ────────────────────────────────────────────────
REGION="us-east-1"
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
CACHE_BUCKET="quant-cache-${ACCOUNT_ID}"   # must be globally unique
TABLE_NAME="quant-paper-state"
TRADES_TABLE="quant-trades"
SNS_TOPIC="quant-alerts"
ALERT_EMAIL="wyb.404@gmail.com"               # change this
LAMBDA_FUNCTION="quant-paper-trader"
LAMBDA_ROLE="quant-paper-trader-role"
LOG_GROUP="/quant/paper-trader"
AI_SECRET_ID="quant-trader/anthropic"          # Secrets Manager: {"ANTHROPIC_API_KEY": "..."}
# ─────────────────────────────────────────────────────────────────────────────

echo "=== Setting up Quant_trader AWS infrastructure in ${REGION} ==="

# 1. S3 bucket for parquet cache + backtest reports
echo "→ S3 bucket: ${CACHE_BUCKET}"
if aws s3api head-bucket --bucket "${CACHE_BUCKET}" 2>/dev/null; then
  echo "   Already exists — skipping."
else
  if [ "${REGION}" = "us-east-1" ]; then
    aws s3api create-bucket --bucket "${CACHE_BUCKET}" --region "${REGION}"
  else
    aws s3api create-bucket --bucket "${CACHE_BUCKET}" --region "${REGION}" \
      --create-bucket-configuration LocationConstraint="${REGION}"
  fi
fi
aws s3api put-public-access-block --bucket "${CACHE_BUCKET}" \
  --public-access-block-configuration \
  "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true"

# 2. DynamoDB table for paper trading state (single item, pk only)
echo "→ DynamoDB table: ${TABLE_NAME}"
if aws dynamodb describe-table --table-name "${TABLE_NAME}" --region "${REGION}" 2>/dev/null; then
  echo "   Already exists — skipping."
else
  aws dynamodb create-table \
    --table-name "${TABLE_NAME}" \
    --attribute-definitions AttributeName=pk,AttributeType=S \
    --key-schema AttributeName=pk,KeyType=HASH \
    --billing-mode PAY_PER_REQUEST \
    --region "${REGION}"
fi

# 2b. DynamoDB table for trade history (pk + sk, sortable by time)
echo "→ DynamoDB table: ${TRADES_TABLE}"
if aws dynamodb describe-table --table-name "${TRADES_TABLE}" --region "${REGION}" 2>/dev/null; then
  echo "   Already exists — skipping."
else
  aws dynamodb create-table \
    --table-name "${TRADES_TABLE}" \
    --attribute-definitions AttributeName=pk,AttributeType=S AttributeName=sk,AttributeType=S \
    --key-schema AttributeName=pk,KeyType=HASH AttributeName=sk,KeyType=RANGE \
    --billing-mode PAY_PER_REQUEST \
    --region "${REGION}"
fi

# 3. SNS topic for trade alerts (create-topic is idempotent)
echo "→ SNS topic: ${SNS_TOPIC}"
TOPIC_ARN=$(aws sns create-topic --name "${SNS_TOPIC}" --region "${REGION}" \
  --query TopicArn --output text)
echo "   Topic ARN: ${TOPIC_ARN}"

echo "→ Subscribing ${ALERT_EMAIL} to alerts"
aws sns subscribe --topic-arn "${TOPIC_ARN}" --protocol email \
  --notification-endpoint "${ALERT_EMAIL}" --region "${REGION}"
echo "   Check your email to confirm the SNS subscription."

# 4. CloudWatch log group (with retention so logs don't accumulate forever)
echo "→ CloudWatch log group: ${LOG_GROUP}"
aws logs create-log-group --log-group-name "${LOG_GROUP}" --region "${REGION}" 2>/dev/null || echo "   Already exists — skipping."
aws logs put-retention-policy --log-group-name "${LOG_GROUP}" \
  --retention-in-days 14 --region "${REGION}" 2>/dev/null \
  && echo "   Retention set to 14 days." || true

# 5. IAM role for Lambda
echo "→ IAM role: ${LAMBDA_ROLE}"
TRUST_POLICY='{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": {"Service": "lambda.amazonaws.com"},
    "Action": "sts:AssumeRole"
  }]
}'
if aws iam get-role --role-name "${LAMBDA_ROLE}" 2>/dev/null; then
  echo "   Already exists — skipping create."
  ROLE_ARN=$(aws iam get-role --role-name "${LAMBDA_ROLE}" --query Role.Arn --output text)
else
  ROLE_ARN=$(aws iam create-role \
    --role-name "${LAMBDA_ROLE}" \
    --assume-role-policy-document "${TRUST_POLICY}" \
    --query Role.Arn --output text)
fi
echo "   Role ARN: ${ROLE_ARN}"

# Substitute the actual bucket name into the policy before attaching
sed "s/YOUR_CACHE_BUCKET/${CACHE_BUCKET}/g" aws/iam_policy.json > /tmp/quant_policy.json
aws iam put-role-policy \
  --role-name "${LAMBDA_ROLE}" \
  --policy-name quant-paper-trader-policy \
  --policy-document file:///tmp/quant_policy.json

aws iam attach-role-policy \
  --role-name "${LAMBDA_ROLE}" \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole 2>/dev/null || true

echo "→ Waiting for IAM role to propagate..."
sleep 15

# 6a. Build a pandas/numpy Lambda layer.
# yfinance 1.x pulls in curl_cffi (native libcurl) which, combined with
# pandas and numpy, pushes the single-zip unzipped size past Lambda's 250 MB
# limit.  Moving pandas + numpy to a dedicated layer keeps each artefact
# well under its own 250 MB quota.
echo "→ Building pandas/numpy Lambda layer (manylinux2014_x86_64)"
rm -rf /tmp/pandas_layer
mkdir -p /tmp/pandas_layer/python

python3 -m pip install \
  --platform manylinux2014_x86_64 \
  --target /tmp/pandas_layer/python \
  --implementation cp \
  --python-version 3.12 \
  --only-binary=:all: \
  --upgrade \
  pandas numpy

# Remove any stale archive first — zip -r APPENDS to an existing file,
# which would otherwise accumulate content across runs.
rm -f /tmp/pandas_layer.zip
cd /tmp/pandas_layer && zip -r /tmp/pandas_layer.zip python/ \
  -x "*.pyc" -x "*/__pycache__/*" -x "*.dist-info/*" > /dev/null
cd - > /dev/null
echo "   Layer zip: $(du -sh /tmp/pandas_layer.zip | cut -f1)"

aws s3 cp /tmp/pandas_layer.zip "s3://${CACHE_BUCKET}/lambda/pandas_layer.zip" --region "${REGION}"

LAYER_ARN=$(aws lambda publish-layer-version \
  --layer-name "quant-pandas-numpy" \
  --description "pandas + numpy for quant-paper-trader (manylinux2014_x86_64, python3.12)" \
  --content "S3Bucket=${CACHE_BUCKET},S3Key=lambda/pandas_layer.zip" \
  --compatible-runtimes python3.12 \
  --region "${REGION}" \
  --query LayerVersionArn \
  --output text)
echo "   Layer ARN: ${LAYER_ARN}"

# 6b. Build the slim function zip.
# Install yfinance with --no-deps so pip never pulls in pandas/numpy, then
# install yfinance's non-pandas/numpy deps explicitly.  This avoids the
# post-install rm dance that missed .dist-info, .libs dirs, etc.
# curl_cffi is intentionally omitted: its bundled libcurl fails to load on
# Lambda AL2023 (OpenSSL/TLS mismatch), and yfinance gracefully falls back
# to plain requests, which works fine for our polling cadence.
echo "→ Packaging Lambda deployment zip (manylinux2014_x86_64 wheels)"
rm -rf /tmp/lambda_pkg
mkdir -p /tmp/lambda_pkg

# yfinance itself is pure Python — install without pulling deps
python3 -m pip install \
  --no-deps \
  --platform manylinux2014_x86_64 \
  --target /tmp/lambda_pkg \
  --implementation cp \
  --python-version 3.12 \
  --only-binary=:all: \
  --upgrade \
  yfinance

# yfinance runtime deps, excluding pandas/numpy (layer) and their sub-deps
# (python-dateutil, pytz, tzdata, six) which are also installed by the layer.
python3 -m pip install \
  --platform manylinux2014_x86_64 \
  --target /tmp/lambda_pkg \
  --implementation cp \
  --python-version 3.12 \
  --only-binary=:all: \
  --upgrade \
  requests \
  multitasking \
  platformdirs \
  peewee \
  beautifulsoup4 \
  protobuf \
  websockets

# Anthropic SDK for the strategy agent (pure-Python + binary wheels for its deps)
python3 -m pip install \
  --platform manylinux2014_x86_64 \
  --target /tmp/lambda_pkg \
  --implementation cp \
  --python-version 3.12 \
  --only-binary=:all: \
  --upgrade \
  anthropic

# Copy only the Python source modules Lambda needs.
# data/ is copied file-by-file to avoid pulling in data/cache/ (which can be
# hundreds of MB of parquet files from local backtests).
cp -r backtest paper_trader portfolio strategy ai agent broker /tmp/lambda_pkg/
cp config.py lambda_handler.py main.py /tmp/lambda_pkg/
mkdir -p /tmp/lambda_pkg/data
cp data/__init__.py data/fetcher.py /tmp/lambda_pkg/data/

echo "   Pre-zip contents (top items by size):"
du -sh /tmp/lambda_pkg/* 2>/dev/null | sort -rh | head -15
echo "   Total pre-zip: $(du -sh /tmp/lambda_pkg | cut -f1)"

# Remove any stale archive first — zip -r APPENDS to an existing file,
# which would otherwise accumulate content (and old deps) across runs.
rm -f /tmp/quant_lambda.zip
cd /tmp/lambda_pkg && zip -r /tmp/quant_lambda.zip . \
  -x "*.pyc" \
  -x "*/__pycache__/*" \
  -x "*.dist-info/*" \
  > /dev/null
cd - > /dev/null

ZIP_SIZE=$(du -sh /tmp/quant_lambda.zip | cut -f1)
echo "   Function zip: ${ZIP_SIZE}"

# Upload zip to S3 (bypasses the 50 MB direct-upload limit)
echo "→ Uploading deployment zip to S3"
aws s3 cp /tmp/quant_lambda.zip "s3://${CACHE_BUCKET}/lambda/quant_lambda.zip" --region "${REGION}"

echo "→ Lambda function: ${LAMBDA_FUNCTION}"
ENV_VARS="Variables={CACHE_BUCKET=${CACHE_BUCKET},STATE_TABLE=${TABLE_NAME},TRADES_TABLE=${TRADES_TABLE},ALERT_TOPIC_ARN=${TOPIC_ARN},CW_LOG_GROUP=${LOG_GROUP},AI_SECRET_ID=${AI_SECRET_ID}}"
if aws lambda get-function --function-name "${LAMBDA_FUNCTION}" --region "${REGION}" 2>/dev/null; then
  echo "   Already exists — updating code and layers."
  aws lambda update-function-code \
    --function-name "${LAMBDA_FUNCTION}" \
    --s3-bucket "${CACHE_BUCKET}" \
    --s3-key "lambda/quant_lambda.zip" \
    --region "${REGION}"
  aws lambda wait function-updated \
    --function-name "${LAMBDA_FUNCTION}" \
    --region "${REGION}"
  aws lambda update-function-configuration \
    --function-name "${LAMBDA_FUNCTION}" \
    --environment "${ENV_VARS}" \
    --layers "${LAYER_ARN}" \
    --region "${REGION}"
else
  aws lambda create-function \
    --function-name "${LAMBDA_FUNCTION}" \
    --runtime python3.12 \
    --role "${ROLE_ARN}" \
    --handler lambda_handler.handler \
    --code "S3Bucket=${CACHE_BUCKET},S3Key=lambda/quant_lambda.zip" \
    --timeout 300 \
    --memory-size 512 \
    --environment "${ENV_VARS}" \
    --layers "${LAYER_ARN}" \
    --region "${REGION}"
fi

LAMBDA_ARN="arn:aws:lambda:${REGION}:${ACCOUNT_ID}:function:${LAMBDA_FUNCTION}"

# 7. EventBridge rule — put-rule is idempotent.
# Fire every minute only during US market hours instead of 24/7, which cuts
# Lambda invocations (and their CloudWatch log volume) by ~75%.  The cron is
# in UTC; 13:00-21:59 UTC is a DST-safe superset covering US market hours
# (09:30-16:00 ET) in both EST and EDT, Mon-Fri.
echo "→ EventBridge schedule (every minute, US market hours, Mon-Fri)"
aws events put-rule \
  --name quant-paper-tick \
  --schedule-expression "cron(* 13-21 ? * MON-FRI *)" \
  --state ENABLED \
  --region "${REGION}"

aws lambda add-permission \
  --function-name "${LAMBDA_FUNCTION}" \
  --statement-id EventBridgeTrigger \
  --action lambda:InvokeFunction \
  --principal events.amazonaws.com \
  --source-arn "arn:aws:events:${REGION}:${ACCOUNT_ID}:rule/quant-paper-tick" \
  --region "${REGION}" 2>/dev/null || true

aws events put-targets \
  --rule quant-paper-tick \
  --targets "Id=1,Arn=${LAMBDA_ARN}" \
  --region "${REGION}"

# 8. Weekly strategy-agent run: same Lambda, different input.
# Monday 13:15 UTC (before the US open). The agent only PROPOSES unless the
# user switched the Agent tab to "Apply automatically".
echo "→ EventBridge schedule (strategy agent, weekly)"
aws events put-rule \
  --name quant-strategy-agent \
  --schedule-expression "cron(15 13 ? * MON *)" \
  --state ENABLED \
  --region "${REGION}"

aws lambda add-permission \
  --function-name "${LAMBDA_FUNCTION}" \
  --statement-id EventBridgeAgentTrigger \
  --action lambda:InvokeFunction \
  --principal events.amazonaws.com \
  --source-arn "arn:aws:events:${REGION}:${ACCOUNT_ID}:rule/quant-strategy-agent" \
  --region "${REGION}" 2>/dev/null || true

aws events put-targets \
  --rule quant-strategy-agent \
  --targets "Id=1,Arn=${LAMBDA_ARN},Input='{\"task\":\"agent\"}'" \
  --region "${REGION}"

if ! aws secretsmanager describe-secret --secret-id "${AI_SECRET_ID}" --region "${REGION}" >/dev/null 2>&1; then
  echo "   NOTE: create the API key secret before the first agent run:"
  echo "   aws secretsmanager create-secret --name ${AI_SECRET_ID} --secret-string '{\"ANTHROPIC_API_KEY\":\"sk-ant-...\"}' --region ${REGION}"
fi

echo ""
echo "=== Setup complete ==="
echo ""
echo "Resources:"
echo "  S3 bucket   : ${CACHE_BUCKET}"
echo "  DynamoDB    : ${TABLE_NAME} (state), ${TRADES_TABLE} (trade history)"
echo "  SNS topic   : ${TOPIC_ARN}"
echo "  Lambda      : ${LAMBDA_FUNCTION}"
echo "  EventBridge : quant-paper-tick (every minute, US market hours, Mon-Fri)"
echo "  CloudWatch  : ${LOG_GROUP} (14-day retention)"
echo ""
echo "Set these env vars to use AWS features locally:"
echo "  export CACHE_BUCKET=${CACHE_BUCKET}"
echo "  export STATE_TABLE=${TABLE_NAME}"
echo "  export TRADES_TABLE=${TRADES_TABLE}"
echo "  export ALERT_TOPIC_ARN=${TOPIC_ARN}"
echo "  export CW_LOG_GROUP=${LOG_GROUP}"
echo ""
echo "View stored trades any time with:"
echo "  python main.py trades              # recent trades + stats"
echo "  python main.py trades --symbol AAPL"
echo "  python main.py trades --export trades.csv"
