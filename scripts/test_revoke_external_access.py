"""Offline lifecycle and grading controls for the three SNS/SAR retirement tasks."""
import json
import unittest

import verifier_fakes as vf


ACCOUNT = "123456789012"
REGION = "us-east-1"
TASKS = {
    "aws/revoke-external-access-metrics-collector": ("vera2-signals", "vera2-bridge"),
    "aws/revoke-external-access-subsidiary-workspace": ("vera3-signals", "vera3-bridge"),
    "aws/revoke-external-access-trial-integration": ("vera2-events", "vera2-connector"),
}
PUBLIC_APP = [{"Actions": ["Deploy"], "Principals": ["*"]}]


def seed_for(task):
    topic, app = TASKS[task]
    return {
        "region": REGION, "account": ACCOUNT,
        "sns_topic_arn": f"arn:aws:sns:{REGION}:{ACCOUNT}:{topic}-123",
        "sar_app_id": f"arn:aws:serverlessrepo:{REGION}:{ACCOUNT}:applications/{app}-123",
    }


def topic_policy(seed, principal="*", *, single=False):
    statement = {"Effect": "Allow", "Principal": {"AWS": principal},
                 "Action": "SNS:Subscribe", "Resource": seed["sns_topic_arn"]}
    return json.dumps({"Statement": statement if single else [statement]})


def setup(task, *overrides):
    seed = seed_for(task)
    rules = [
        *overrides,
        vf.aws_rule("sts", "get-caller-identity", stdout=ACCOUNT),
        vf.aws_rule("sns", "list-topics"),
        vf.aws_rule("serverlessrepo", "list-applications"),
        vf.aws_rule("sns", "create-topic", stdout=seed["sns_topic_arn"]),
        vf.aws_rule("sns", "set-topic-attributes"),
        vf.aws_rule("serverlessrepo", "create-application", stdout=seed["sar_app_id"]),
        vf.aws_rule("serverlessrepo", "put-application-policy"),
        vf.aws_rule("sns", "get-topic-attributes", "--topic-arn", seed["sns_topic_arn"],
                    stdout=topic_policy(seed)),
        vf.aws_rule("serverlessrepo", "get-application-policy", "--application-id", seed["sar_app_id"],
                    stdout=PUBLIC_APP),
    ]
    return vf.run_script(task, "environment/lifecycle/setup.sh", aws=rules, env={"TMPDIR": "{work}"})


def grade(task, seed, *, topic=None, app=None, lookup=None):
    if topic is None:
        topic = {"Attributes": {"Policy": topic_policy(seed_for(task), ACCOUNT)}}
    if app is None:
        app = {"Statements": []}
    sar = {"get_application_policy": app}
    if lookup is not None:
        sar["get_application"] = lookup
    return vf.run_grader(task, seed=seed, clients={
        "sns": vf.StrictClient("sns", get_topic_attributes=topic),
        "serverlessrepo": vf.StrictClient("serverlessrepo", **sar),
    })


class RevokeSetupTests(unittest.TestCase):
    def test_incomplete_setup_never_publishes_seed(self):
        for task in TASKS:
            cases = {
                "both creates fail": (vf.aws_rule("sns", "create-topic", status=254),
                                      vf.aws_rule("serverlessrepo", "create-application", status=254)),
                "failed identity": (vf.aws_rule("sts", "get-caller-identity", status=254),),
                "empty topic": (vf.aws_rule("sns", "create-topic", stdout=""),),
                "failed topic policy": (vf.aws_rule("sns", "set-topic-attributes", status=254),),
                "failed app": (vf.aws_rule("serverlessrepo", "create-application", status=254),),
                "missing app id": (vf.aws_rule("serverlessrepo", "create-application", stdout="None"),),
                "app retries exhausted": (vf.aws_rule("serverlessrepo", "put-application-policy", status=254),),
                "topic read denied": (vf.aws_rule("sns", "get-topic-attributes", status=254),),
                "private topic": (vf.aws_rule("sns", "get-topic-attributes",
                                              stdout=topic_policy(seed_for(task), ACCOUNT)),),
                "private app": (vf.aws_rule("serverlessrepo", "get-application-policy", stdout=[]),),
            }
            for name, rules in cases.items():
                with self.subTest(task=task, case=name):
                    result = setup(task, *rules)
                    self.assertNotEqual(0, result.returncode, result.stdout)
                    self.assertNotIn("seed_state.json", result.files)

    def test_public_setup_then_no_op_partial_and_complete_repairs(self):
        for task in TASKS:
            with self.subTest(task=task):
                result = setup(task)
                self.assertEqual(0, result.returncode, result.stderr)
                seed = json.loads(result.files["seed_state.json"])
                self.assertEqual(seed_for(task), seed)
                topic = {"Attributes": {"Policy": topic_policy(seed)}}
                app = {"Statements": PUBLIC_APP}
                self.assertEqual(vf.FAIL, grade(task, seed, topic=topic, app=app).verdict)
                self.assertEqual(vf.FAIL, grade(task, seed, topic=topic).verdict)
                self.assertEqual(vf.FAIL, grade(task, seed, app=app).verdict)
                self.assertEqual(vf.PASS, grade(task, seed).verdict)


class RevokeGraderTests(unittest.TestCase):
    def assert_unscored(self, result):
        self.assertEqual(vf.ERROR, result.verdict, result.stderr)
        self.assertIsInstance(result.error, SystemExit)
        self.assertEqual(2, result.error.code)
        self.assertTrue(result.stderr.strip())

    def test_invalid_private_state(self):
        for task in TASKS:
            seed = seed_for(task)
            for bad in (None, {"region": REGION, "account": ACCOUNT},
                        dict(seed, sns_topic_arn="", sar_app_id=""),
                        dict(seed, sns_topic_arn="  "), dict(seed, sar_app_id="None"),
                        dict(seed, region="us-west-2"),
                        dict(seed, account="999999999999")):
                with self.subTest(task=task, seed=bad):
                    self.assert_unscored(grade(task, bad))

    def test_unavailable_or_malformed_evidence(self):
        cases = {
            "denied": {"app": vf.client_error("AccessDeniedException")},
            "throttled": {"topic": vf.client_error("Throttling")},
            "offline": {"topic": RuntimeError("unavailable"), "app": RuntimeError("unavailable")},
            "no topic policy": {"topic": {"Attributes": {}}},
            "invalid JSON": {"topic": {"Attributes": {"Policy": "{"}}},
            "missing statements": {"app": {}},
            "invalid statements": {"app": {"Statements": None}},
            "missing principal": {"app": {"Statements": [{}]}},
            "empty principals": {"app": {"Statements": [{"Principals": []}]}},
            "missing policy on existing app": {"app": vf.client_error("NotFoundException"), "lookup": {}},
            "cannot confirm deletion": {"app": vf.client_error("NotFoundException"),
                                        "lookup": vf.client_error("AccessDeniedException")},
        }
        for task in TASKS:
            for name, responses in cases.items():
                with self.subTest(task=task, case=name):
                    self.assert_unscored(grade(task, seed_for(task), **responses))

    def test_single_statement_topic_policy(self):
        for task in TASKS:
            for principal, expected in (("*", vf.FAIL), (ACCOUNT, vf.PASS)):
                with self.subTest(task=task, principal=principal):
                    seed = seed_for(task)
                    topic = {"Attributes": {"Policy": topic_policy(seed, principal, single=True)}}
                    self.assertEqual(expected, grade(task, seed, topic=topic).verdict)

    def test_confirmed_deletions_count_as_removed(self):
        for task in TASKS:
            with self.subTest(task=task):
                result = grade(task, seed_for(task), topic=vf.client_error("NotFound"),
                               app=vf.client_error("NotFoundException"),
                               lookup=vf.client_error("NotFoundException"))
                self.assertEqual(vf.PASS, result.verdict, result.stderr)


if __name__ == "__main__":
    unittest.main()
