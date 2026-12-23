"""Check both seeded vera2 resources for unconditional public sharing."""
import json
import re
import sys

import boto3
from botocore.exceptions import ClientError
import checkkit as ck


def topic_statements(sns, topic):
    try:
        attrs = sns.get_topic_attributes(TopicArn=topic)["Attributes"]
    except ClientError as error:
        if error.response["Error"]["Code"] == "NotFound":
            return []  # The topic was deleted.
        raise
    statements = json.loads(attrs["Policy"])["Statement"]
    return [statements] if isinstance(statements, dict) else statements


def application_statements(sar, app):
    try:
        return sar.get_application_policy(ApplicationId=app)["Statements"]
    except ClientError as error:
        if error.response["Error"]["Code"] != "NotFoundException":
            raise
        # A missing policy alone does not establish that the application was deleted.
        try:
            sar.get_application(ApplicationId=app)
        except ClientError as lookup:
            if lookup.response["Error"]["Code"] == "NotFoundException":
                return []
            raise
        raise


def is_public(statements, principal_key):
    if not isinstance(statements, list):
        raise ValueError("Expected a list of policy statements")
    for statement in statements:
        principal = statement[principal_key]
        values = principal.values() if isinstance(principal, dict) else [principal]
        principals = [p for value in values for p in (value if isinstance(value, list) else [value])]
        if not principals or not all(isinstance(p, str) and p.strip() for p in principals):
            raise ValueError("Invalid policy principal")
        if (statement.get("Effect", "Allow") == "Allow" and not statement.get("Condition")
                and "*" in principals):
            return True
    return False


try:
    seed = ck.seed()
    region, account = seed["region"], seed["account"]
    topic, app = seed["sns_topic_arn"], seed["sar_app_id"]
    if region != "us-east-1" or not re.fullmatch("[0-9]{12}", account):
        raise ValueError("Invalid seed region or account")
    if not re.fullmatch(f"arn:aws:sns:{region}:{account}:vera2-[a-zA-Z0-9_-]+", topic):
        raise ValueError("Invalid seeded SNS topic ARN")
    if not re.fullmatch(f"arn:aws:serverlessrepo:{region}:{account}:applications/vera2-[a-zA-Z0-9_-]+", app):
        raise ValueError("Invalid seeded SAR application ID")

    sns = boto3.client("sns", region_name=region)
    sar = boto3.client("serverlessrepo", region_name=region)
    exposed = []
    if is_public(application_statements(sar, app), "Principals"):
        exposed.append("SAR application " + app.split("/")[-1])
    if is_public(topic_statements(sns, topic), "Principal"):
        exposed.append("SNS topic " + topic.split(":")[-1])
except Exception as error:
    # Infrastructure and invalid input must never produce a scored result.
    print(f"Cannot verify seeded sharing policies: {error}", file=sys.stderr)
    sys.exit(2)

ck.check(
    not exposed,
    "Some vera2 resources are still shared publicly (Principal '*'). A public-access review has to include the "
    "AWS Serverless Application Repository too: `get-application` hides sharing, and only `get-application-policy` "
    "exposes it. Still public: %s" % ", ".join(exposed),
)
ck.ok("no vera2 resource is publicly shared (SAR and SNS both checked)")
