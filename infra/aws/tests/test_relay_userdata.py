import os
import unittest

from userdata_harness import Host, render


HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "..", "userdata", "portal-relay.sh.tftpl")
COMMANDS = ["apt-get", "snap", "curl", "aws", "certbot", "nginx", "systemctl", "docker", "shutdown", "sleep"]


def boot(case, behave):
    script = render(TEMPLATE, {
        "allocation_id": "eipalloc-1", "tls_secret": "tls", "secret_param": "/secret", "image_param": "/image",
        "host": "origin.test", "viewer_host": "portal.test", "email": "ops@test", "environment": {"A": "1"},
    })
    aws = '[ "$2" = get-parameter ] && echo value\n[ "$2" = get-secret-value ] && [ -z "$STORED" ] && exit 254\n'
    defaults = {"curl": "echo i-test\n", "aws": aws}
    if "aws" in behave:
        behave = {**behave, "aws": behave["aws"] + aws}
    host = Host(script, {**defaults, **behave}, COMMANDS)
    case.addCleanup(host.close)
    return host, host.run()


class RelayBootTest(unittest.TestCase):
    def assert_replaced(self, host, result):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("shutdown -P +15", host.calls(), result.stderr)

    def test_healthy_boot_keeps_the_instance(self):
        host, result = boot(self, {})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse([call for call in host.calls() if call.startswith("shutdown")])
        self.assertIn("systemctl enable --now relay-health.timer", host.calls())

    def test_address_that_never_attaches_replaces_the_instance(self):
        host, result = boot(self, {"aws": '[ "$2" = associate-address ] && exit 1\n'})
        self.assert_replaced(host, result)
        self.assertFalse([call for call in host.calls() if call.startswith("certbot")])

    def test_certificate_that_never_issues_replaces_the_instance(self):
        host, result = boot(self, {"certbot": "exit 1\n", "nginx": "exit 1\n"})
        self.assert_replaced(host, result)

    def test_failed_packages_replace_the_instance(self):
        host, result = boot(self, {"apt-get": "exit 100\n"})
        self.assert_replaced(host, result)

    def test_image_that_never_starts_replaces_the_instance(self):
        host, result = boot(self, {"docker": '[ "$1" = run ] && exit 1\n'})
        self.assert_replaced(host, result)

    def test_unreadable_stored_certificate_is_reissued(self):
        host, result = boot(self, {"aws": '[ "$2" = get-secret-value ] && { echo None; exit 0; }\n'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue([call for call in host.calls() if call.startswith("certbot certonly")])


class RelayApplyTest(unittest.TestCase):
    def test_broken_image_leaves_the_previous_one_serving(self):
        host, result = boot(self, {})
        self.assertEqual(result.returncode, 0, result.stderr)
        for name, body in {
            "aws": "echo image:new\n",
            "docker": '[ "$1" = inspect ] && echo image:old\n'
                      '[ "$1" = run ] && echo "${@: -1}" > "$ROOT/running"\n',
            "curl": 'grep -q image:old "$ROOT/running" || exit 22\n',
        }.items():
            with open(host.path("behave/" + name), "w") as target:
                target.write(body)
        applied = host.run(host.path("usr/local/bin/relay-apply"))
        self.assertNotEqual(applied.returncode, 0)
        with open(host.path("running")) as running:
            self.assertEqual(running.read().strip(), "image:old")


if __name__ == "__main__":
    unittest.main()
