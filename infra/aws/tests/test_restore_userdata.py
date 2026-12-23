import os
import re
import unittest

from userdata_harness import Host, render


HERE = os.path.dirname(os.path.abspath(__file__))


class RestoreUserDataTest(unittest.TestCase):
    def test_failed_package_install_is_still_reported(self):
        script = render(os.path.join(HERE, "..", "userdata", "restore-test.sh.tftpl"), {
            "log_group": "/jammy/restore", "topic_arn": "arn:topic", "cipher_param": "/p",
            "bucket": "b", "restore_script": "",
        })
        host = Host(script, {
            "apt-get": "exit 100\n",
            "jq": "exit 127\n",
            "curl": "echo i-test\n",
            "snap": 'cp "$ROOT/bin/shutdown" "$ROOT/bin/aws"\n',
        }, ["apt-get", "jq", "curl", "snap", "shutdown"])
        self.addCleanup(host.close)
        host.run()
        published = [call for call in host.calls() if call.startswith("aws sns publish")]
        self.assertTrue(published, host.calls())
        self.assertIn("stage=packages", published[0])
        self.assertTrue([call for call in host.calls() if call.startswith("aws logs put-log-events")])


class PromoteScriptTest(unittest.TestCase):
    def test_standby_publisher_gets_the_same_rollout_budget_as_other_apps(self):
        path = os.path.join(HERE, "..", "..", "onpremise", "postgresql", "scripts", "b2-promote.sh")
        with open(path, encoding="utf-8") as source:
            script = source.read()
        self.assertRegex(script, r'rollout status "\$publisher" --timeout=180s')


if __name__ == "__main__":
    unittest.main()
