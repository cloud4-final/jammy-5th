import os
import re
import unittest


AWS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


class FilesLifecycleTest(unittest.TestCase):
    def test_only_meter_copies_lose_old_versions(self):
        with open(os.path.join(AWS, "s3.tf"), encoding="utf-8") as source:
            block = source.read().split('resource "aws_s3_bucket_lifecycle_configuration" "files" {', 1)[1].split("\n}", 1)[0]
        cleaning = [rule for rule in block.split("\n  rule {")[1:] if "noncurrent_version_expiration" in rule]
        self.assertTrue(cleaning)
        for rule in cleaning:
            self.assertRegex(rule, r'filter \{ prefix = "jammy-meter/')


if __name__ == "__main__":
    unittest.main()
