# lease_ctl switch 시험 (#163 --expired): python3 -m unittest infra/aws/tests/test_lease_ctl.py
import argparse, contextlib, io, os, sys, time, types, unittest

try:
    import boto3  # noqa: F401
    from botocore.exceptions import ClientError
except ImportError:  # 로컬엔 boto3 불필요
    class ClientError(Exception):
        def __init__(self, response, op):
            super().__init__(op)
            self.response = response
    sys.modules["boto3"] = types.SimpleNamespace(Session=None)
    sys.modules["botocore"] = types.ModuleType("botocore")
    sys.modules["botocore.exceptions"] = types.SimpleNamespace(ClientError=ClientError)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import lease_ctl


class FakeTable:
    """switch가 쓰는 조건부 update_item만 흉내: 조건 holder=:cur AND epoch=:e, epoch+1."""

    def __init__(self, holder, epoch, expires_at):
        self.item = {"lease_id": lease_ctl.LEASE_ID, "holder": holder, "epoch": epoch, "expires_at": expires_at}
        self.calls = []

    def update_item(self, **kw):
        self.calls.append(kw)
        v = kw["ExpressionAttributeValues"]
        assert kw["ConditionExpression"].startswith("#h=:cur AND #e=:e"), kw["ConditionExpression"]
        assert "#e=#e+:one" in kw["UpdateExpression"]
        if self.item["holder"] != v[":cur"] or self.item["epoch"] != v[":e"]:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        self.item.update(holder=v[":new"], epoch=self.item["epoch"] + v[":one"], expires_at=v[":x"],
                         updated_by=v[":u"], reason=v[":r"])
        return {"Attributes": dict(self.item)}


def switch(t, expired, epoch=7, holder="B"):
    args = argparse.Namespace(holder=holder, to="A", epoch=epoch, reason="test", expired=expired)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        lease_ctl.cmd_switch(t, args)


class SwitchTest(unittest.TestCase):
    def test_expired_switch_is_already_expired(self):
        t = FakeTable("B", 7, int(time.time()) + lease_ctl.TTL)  # B가 갱신 중(유효)
        switch(t, expired=True)
        self.assertEqual(t.item["holder"], "A")
        self.assertEqual(t.item["epoch"], 8)
        self.assertLessEqual(t.item["expires_at"], int(time.time()))  # dispatcher 갱신 조건 expires_at<=now

    def test_default_switch_keeps_ttl(self):
        before = int(time.time())
        t = FakeTable("B", 7, before)
        switch(t, expired=False)
        self.assertEqual((t.item["holder"], t.item["epoch"]), ("A", 8))
        self.assertGreaterEqual(t.item["expires_at"], before + lease_ctl.TTL)

    def test_expired_switch_still_checks_holder_and_epoch(self):
        for holder, epoch in (("B", 6), ("A", 7)):
            t = FakeTable(holder, 7, int(time.time()))
            with self.assertRaises(SystemExit):
                switch(t, expired=True, epoch=epoch, holder="B")
            self.assertEqual((t.item["holder"], t.item["epoch"]), (holder, 7))  # 안 바뀜

    def test_cli_flag_defaults_off(self):
        parsed = []
        orig_table, orig_switch, orig_argv = lease_ctl.table, lease_ctl.cmd_switch, sys.argv
        try:
            lease_ctl.table = lambda: None
            lease_ctl.cmd_switch = lambda t, a: parsed.append(a.expired)
            base = ["lease_ctl", "switch", "--holder", "B", "--to", "A", "--epoch", "7", "--reason", "r"]
            for argv in (base, base + ["--expired"]):
                sys.argv = argv
                lease_ctl.main()
        finally:
            lease_ctl.table, lease_ctl.cmd_switch, sys.argv = orig_table, orig_switch, orig_argv
        self.assertEqual(parsed, [False, True])


if __name__ == "__main__":
    unittest.main()
