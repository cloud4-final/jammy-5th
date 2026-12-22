import json
import os
import re
import unittest


ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as source:
        return source.read()


class RunbookTest(unittest.TestCase):
    def test_portal_users_example_matches_the_app_fields(self):
        example = re.search(r"# portal-users\.json +(\{.*\})", read("docs", "aws-ready.md"))[1]
        example = example.replace("<user>", "u").replace("<pw>", "p").replace("<tenant_id>", "t")
        self.assertEqual(set(json.loads(example)["u"]), {"tenant_id", "password"})

    def test_manual_inputs_and_secret_recovery_are_listed(self):
        runbook = read("docs", "aws-ready.md")
        table = runbook.split("### 홍석현 수동 입력", 1)[1].split("### rollback", 1)[0]
        for name in ("portal_plants_enabled", "relay_count", "restore_test_volume_gib", "restore_test_cipher_kms_key_arn"):
            self.assertIn(name, table)
        for secret in ("portal-users", "portal-plants"):
            self.assertIn(f"restore-secret --secret-id jammy/{secret}", runbook)
            self.assertIn(f'aws_secretsmanager_secret.portal_web["{secret}"]', runbook)


class PlanGuardTest(unittest.TestCase):
    def test_every_portal_resource_is_guarded_against_removal(self):
        workflow = read(".github", "workflows", "terraform-plan.yml")
        guard = re.compile(json.loads('"' + re.search(r'select\(\.address \| test\("(.*)"\)\)', workflow)[1] + '"'))
        for name in ("portal_bucket.tf", "portal_publisher_iam.tf", "portal_web.tf", "public_status.tf", "site_stop.tf"):
            for kind, label in re.findall(r'^resource "(\w+)" "(\w+)"', read("infra", "aws", name), re.M):
                self.assertRegex(f"{kind}.{label}", guard)


class SiteStopPolicyTest(unittest.TestCase):
    def test_alarm_function_cannot_list_the_portal_bucket(self):
        self.assertNotIn("s3:ListBucket", read("infra", "aws", "site_stop.tf"))


if __name__ == "__main__":
    unittest.main()
