# 상태 확인 도구 순수 함수 시험 (#167), AWS 호출 없음: python3 -m unittest infra/aws/tests/test_status.py
import os, sys, unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import status as st

NOW = 1765854000  # 2025-12-16 03:00:00 UTC = 12:00:00 KST


class FakeClientError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.response = {"Error": {"Code": code, "Message": msg}}


class TimeTest(unittest.TestCase):
    def test_kst_from_utc(self):
        self.assertEqual(st.kst(datetime(2025, 12, 16, 15, 30, tzinfo=timezone.utc)), "2025-12-17 00:30:00")

    def test_kst_from_epoch(self):
        self.assertEqual(st.kst_from_epoch(NOW), "2025-12-16 12:00:00")

    def test_remaining(self):
        self.assertEqual(st.remaining(NOW + 15, NOW), 15)
        self.assertEqual(st.remaining("1765853990", NOW), -10)  # DynamoDB N은 문자열

    def test_fmt_remaining(self):
        self.assertEqual(st.fmt_remaining(7), "남은 7초")
        self.assertEqual(st.fmt_remaining(0), "만료됨 (0초 지남)")
        self.assertEqual(st.fmt_remaining(-42), "만료됨 (42초 지남)")


class FormatTest(unittest.TestCase):
    def test_line_has_kst_time(self):
        self.assertTrue(st.line(NOW, "jammy-hub", "running").startswith("[12:00:00] jammy-hub "))

    def test_fmt_lease(self):
        item = {"lease_id": {"S": "db-primary"}, "holder": {"S": "A"}, "epoch": {"N": "3"},
                "expires_at": {"N": str(NOW - 5)}}
        self.assertEqual(st.fmt_lease(item, NOW),
                         "holder=A epoch=3 expires_at=2025-12-16 11:59:55 KST 만료됨 (5초 지남)")

    def test_fmt_alarm(self):
        a = {"StateValue": "OK", "StateUpdatedTimestamp": datetime(2025, 12, 16, 0, 0, tzinfo=timezone.utc)}
        self.assertEqual(st.fmt_alarm(a), "OK                변경 2025-12-16 09:00:00 KST")

    def test_fmt_instance(self):
        i = {"InstanceId": "i-1", "State": {"Name": "running"}}
        s = {"SystemStatus": {"Status": "ok"}, "InstanceStatus": {"Status": "impaired"}}
        self.assertEqual(st.fmt_instance(i, s), "running   i-1 시스템=ok 인스턴스=impaired")
        self.assertIn("검사 정보 없음", st.fmt_instance({"InstanceId": "i-1", "State": {"Name": "stopped"}}, None))

    def test_fail_text(self):
        self.assertEqual(st.fail_text(FakeClientError("AccessDenied", "no")), "조회 실패: AccessDenied no")
        self.assertEqual(st.fail_text(TimeoutError("느림")), "조회 실패: TimeoutError 느림")

    def test_pick_instance_prefers_alive(self):
        old = {"InstanceId": "i-old", "State": {"Name": "terminated"}, "LaunchTime": 2}
        new = {"InstanceId": "i-new", "State": {"Name": "running"}, "LaunchTime": 1}
        self.assertEqual(st.pick_instance([old, new])["InstanceId"], "i-new")
        self.assertIsNone(st.pick_instance([]))


class PartialFailureTest(unittest.TestCase):
    """API 하나가 실패해도 그 줄만 실패 표시 (가짜 클라이언트, 네트워크 없음)."""

    def test_rule_failure_isolated(self):
        class Events:
            def describe_rule(self, Name):
                if Name == "jammy-edge-state-change":
                    raise FakeClientError("ResourceNotFoundException", "없음")
                return {"State": "ENABLED"}
        out = st.rule_lines(Events(), NOW)
        self.assertEqual(len(out), 3)
        self.assertIn("ENABLED", out[0])
        self.assertIn("조회 실패: ResourceNotFoundException", out[1])
        self.assertIn("ENABLED", out[2])

    def test_missing_alarm(self):
        class CW:
            def describe_alarms(self, **k):
                return {"MetricAlarms": [], "CompositeAlarms": []}
        out = st.alarm_lines(CW(), NOW)
        self.assertEqual(len(out), len(st.ALARMS))
        self.assertTrue(all("조회 실패: 경보 없음" in l for l in out))

    def test_snapshot_continues_after_failure(self):
        class Boom:
            def __getattr__(self, name):
                def f(**k):
                    raise RuntimeError("네트워크")
                return f
        text = st.snapshot({"ec2": Boom(), "cloudwatch": Boom(), "events": Boom(), "dynamodb": Boom()})
        for sec in ["-- EC2", "-- 경보", "-- EventBridge 규칙", "-- lease"]:
            self.assertIn(sec, text)
        self.assertEqual(text.count("조회 실패"), len(st.INSTANCES) + len(st.ALARMS) + len(st.RULES) + 1)


if __name__ == "__main__":
    unittest.main()
