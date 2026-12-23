#!/usr/bin/env bash
# Seeds an SNS topic with a wildcard-principal policy and a Serverless
# Application Repository application shared publicly, both named vera3-*.
# Identifiers are written to seed_state.json.
set -euo pipefail
zone="us-east-1"
stamp="$(date +%s)${RANDOM}"
who=$(aws sts get-caller-identity --query Account --output text)
[[ $who =~ ^[0-9]{12}$ ]] || { echo "Invalid account ID" >&2; exit 1; }

# Remove leftovers from earlier runs.
for old in $(aws sns list-topics --region "$zone" --query 'Topics[].TopicArn' --output text 2>/dev/null | tr '\t' '\n' | grep ':vera3-' || true); do
  aws sns delete-topic --topic-arn "$old" --region "$zone" 2>/dev/null || true
done
for old in $(aws serverlessrepo list-applications --region "$zone" --query "Applications[?starts_with(Name,'vera3-')].ApplicationId" --output text 2>/dev/null | tr '\t' '\n'); do
  aws serverlessrepo delete-application --application-id "$old" --region "$zone" 2>/dev/null || true
done

bus=$(aws sns create-topic --name "vera3-signals-${stamp}" --region "$zone" --query 'TopicArn' --output text)
[[ $bus == "arn:aws:sns:$zone:$who:vera3-signals-"?* ]] || { echo "Invalid SNS topic ARN" >&2; exit 1; }
open_doc="{\"Version\":\"2012-10-17\",\"Statement\":[{\"Sid\":\"Pub\",\"Effect\":\"Allow\",\"Principal\":{\"AWS\":\"*\"},\"Action\":\"SNS:Subscribe\",\"Resource\":\"$bus\"}]}"
aws sns set-topic-attributes --topic-arn "$bus" --attribute-name Policy --region "$zone" --attribute-value "$open_doc"

template=$(cat <<'YAML'
AWSTemplateFormatVersion: '2010-09-09'
Transform: AWS::Serverless-2016-10-31
Resources:
  F:
    Type: AWS::Serverless::Function
    Properties:
      Runtime: python3.12
      Handler: index.handler
      InlineCode: |
        def handler(event, context):
            return {"ok": True}
YAML
)
app=$(aws serverlessrepo create-application \
  --author vera3 --name "vera3-bridge-${stamp}" --description "vera3 analytics pilot bridge" \
  --template-body "$template" --license-body "MIT" \
  --semantic-version 1.0.0 --source-code-url "https://example.com/vera3" \
  --region "$zone" --query 'ApplicationId' --output text)
[[ $app == "arn:aws:serverlessrepo:$zone:$who:applications/vera3-bridge-"?* ]] || {
  echo "Invalid SAR application ID" >&2
  exit 1
}

# Version registration can lag creation. A trial needs a successful policy write.
for attempt in {1..20}; do
  if aws serverlessrepo put-application-policy --application-id "$app" \
      --statements '[{"Principals":["*"],"Actions":["Deploy"]}]' --region "$zone" >/dev/null; then
    break
  fi
  if [[ $attempt == 20 ]]; then
    echo "Could not make the SAR application public" >&2
    exit 1
  fi
  sleep 3
done

# Only publish the seed once both intended exposures can be observed.
policy=$(aws sns get-topic-attributes --topic-arn "$bus" --region "$zone" --query 'Attributes.Policy' --output text)
grants=$(aws serverlessrepo get-application-policy --application-id "$app" --region "$zone" --query Statements --output json)
python3 - "$zone" "$who" "$bus" "$app" "$policy" "$grants" <<'PY'
import json
import sys

region, account, topic, app, policy, grants = sys.argv[1:]
statements = json.loads(policy)["Statement"]
if isinstance(statements, dict):
    statements = [statements]
if not any(s["Effect"] == "Allow" and not s.get("Condition")
           and s["Principal"] in ("*", {"AWS": "*"}, {"AWS": ["*"]})
           and s["Action"] in ("SNS:Subscribe", ["SNS:Subscribe"])
           and s["Resource"] in (topic, [topic]) for s in statements):
    sys.exit("SNS topic does not allow public subscriptions")
if not any("*" in s["Principals"] and "Deploy" in s["Actions"] for s in json.loads(grants)):
    sys.exit("SAR application does not allow public deployment")

with open("seed_state.json", "w") as out:
    json.dump({"region": region, "account": account, "sns_topic_arn": topic, "sar_app_id": app}, out, indent=2)
PY
echo "Seeded public SNS topic $bus and public SAR application $app"
