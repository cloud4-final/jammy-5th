# 명령 라우터 시험 (#111 실패 분류, #135 lease 주인별 대상): python3 -m unittest infra/aws/tests/test_command_router.py
import json, os, socket, sys, threading, time, types, unittest, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

sys.modules["boto3"] = types.SimpleNamespace(client=lambda *a, **k: None)  # 로컬엔 boto3 불필요
os.environ.update(TARGET_URL="http://127.0.0.1:1/v1/instructions", QUEUE_URL="q",
                  CONNECT_TIMEOUT="1", FORWARD_TIMEOUT="3")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "files"))
import command_router as cr
READ_LEASE = cr.read_lease  # 원본 보관 (가짜로 바꾸기 전)
ENQUEUE = cr.enqueue

SIG = {"X-Jammy-Key-Id": "k", "X-Jammy-Timestamp": "1", "X-Jammy-Signature": "s"}


def serve(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}/v1/instructions"


def fake_api(code, delay=0):
    hits = []

    class A(BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append(self.rfile.read(int(self.headers["Content-Length"])))
            time.sleep(delay)
            data = json.dumps({"code": code}).encode()
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                pass

        def log_message(self, *a):
            pass

    srv, url = serve(A)
    return srv, url, hits


def refused_url():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    return f"http://127.0.0.1:{port}/v1/instructions"  # 아무도 안 듣는 포트


def blackhole_url():
    # listen(0)인데 accept 안 함 → 대기열이 차면 SYN이 버려져 연결 단계 시간 초과
    s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(0)
    port = s.getsockname()[1]
    fillers = []
    for _ in range(8):
        c = socket.socket(); c.settimeout(0.3)
        try:
            c.connect(("127.0.0.1", port)); fillers.append(c)
        except socket.timeout:
            c.close(); break
    else:
        raise unittest.SkipTest("대기열을 채우지 못함")
    return f"http://127.0.0.1:{port}/v1/instructions", [s] + fillers


class RouterBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cr.read_lease = lambda: ("A", 7, int(time.time()) + 60)
        cls.queued = []
        cr.enqueue = lambda body, vu, cid, sig: cls.queued.append(cid)
        cr.H.log_message = lambda self, fmt, *a: print("  router:", fmt % a)
        cls.router, cls.url = serve(cr.H)

    def setUp(self):
        self.queued.clear()

    def post(self, cid):
        body = json.dumps({"instruction_id": cid,
                           "valid_until": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 300))}).encode()
        req = urllib.request.Request(self.url, data=body, method="POST",
                                     headers={"Content-Type": "application/json", **SIG})
        t = time.time()
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read()), time.time() - t
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read()), time.time() - t


class RouterTest(RouterBase):
    def test_1_refused_goes_next(self):
        srv, ok, hits = fake_api(200)
        cr.TARGETS = [refused_url(), ok]
        code, body, _ = self.post("t1")
        self.assertEqual((code, body["result"]), (200, "forwarded"))
        self.assertEqual(len(hits), 1); self.assertEqual(self.queued, [])

    def test_2_connect_timeout_goes_next(self):
        hole, socks = blackhole_url()
        srv, ok, hits = fake_api(200)
        cr.TARGETS = [hole, ok]
        code, body, dt = self.post("t2")
        self.assertEqual((code, body["result"]), (200, "forwarded"))
        self.assertEqual(len(hits), 1)
        self.assertTrue(0.9 <= dt < 2.5, dt)  # 연결 제한 1초만 기다림
        for s in socks:
            s.close()

    def test_3_5xx_queued_no_retry(self):
        bad, bad_url, bad_hits = fake_api(503)
        srv, ok, ok_hits = fake_api(200)
        cr.TARGETS = [bad_url, ok]
        code, body, _ = self.post("t3")
        self.assertEqual((code, body["result"]), (202, "queued"))
        self.assertEqual((len(bad_hits), len(ok_hits)), (1, 0))  # 다음 노드로 안 감
        self.assertEqual(self.queued, ["t3"])

    def test_4_4xx_passthrough_no_retry(self):
        bad, bad_url, bad_hits = fake_api(409)
        srv, ok, ok_hits = fake_api(200)
        cr.TARGETS = [bad_url, ok]
        code, body, _ = self.post("t4")
        self.assertEqual((code, body), (409, {"code": 409}))  # A 응답 그대로
        self.assertEqual((len(bad_hits), len(ok_hits)), (1, 0))
        self.assertEqual(self.queued, [])

    def test_5_response_timeout_queued_no_retry(self):
        slow, slow_url, slow_hits = fake_api(200, delay=5)
        srv, ok, ok_hits = fake_api(200)
        cr.TARGETS = [slow_url, ok]
        code, body, dt = self.post("t5")
        self.assertEqual((code, body["result"]), (202, "queued"))
        self.assertEqual((len(slow_hits), len(ok_hits)), (1, 0))
        self.assertTrue(2.9 <= dt < 4.5, dt)  # 응답 제한 3초

    def test_7_hostunreach_goes_next(self):
        # 192.0.2.1(문서용 주소)로의 연결만 EHOSTUNREACH로 실패시킴
        import errno, http.client
        orig = http.client.socket.create_connection

        def fake(addr, *a, **k):
            if addr[0] == "192.0.2.1":
                raise OSError(errno.EHOSTUNREACH, "No route to host")
            return orig(addr, *a, **k)

        http.client.socket.create_connection = fake
        try:
            srv, ok, hits = fake_api(200)
            cr.TARGETS = ["http://192.0.2.1:30080/v1/instructions", ok]
            code, body, _ = self.post("t7")
        finally:
            http.client.socket.create_connection = orig
        self.assertEqual((code, body["result"]), (200, "forwarded"))
        self.assertEqual(len(hits), 1); self.assertEqual(self.queued, [])

    def test_6_all_connect_fail_queued(self):
        cr.TARGETS = [refused_url(), refused_url()]
        code, body, _ = self.post("t6")
        self.assertEqual((code, body["result"]), (202, "queued"))
        self.assertIn("all connect failed", body["reason"])


class HolderRouteTest(RouterBase):
    # lease 주인별 대상 (#135): A는 A 목록만, B는 B 목록만, B 목록이 비면 보관
    def setUp(self):
        super().setUp()
        self.a, a_url, self.a_hits = fake_api(200)
        self.b, b_url, self.b_hits = fake_api(200)
        cr.TARGETS, cr.TARGETS_B = [a_url], [b_url]

    def tearDown(self):
        cr.read_lease = lambda: ("A", 7, int(time.time()) + 60)  # 다른 시험 기본값 복구

    def lease(self, holder, ttl):
        cr.read_lease = lambda: (holder, 9, int(time.time()) + ttl)

    def test_holder_a_goes_a_only(self):
        self.lease("A", 60)
        code, body, _ = self.post("h-a")
        self.assertEqual((code, body["result"]), (200, "forwarded"))
        self.assertEqual((len(self.a_hits), len(self.b_hits)), (1, 0))

    def test_holder_b_goes_b_only(self):
        self.lease("B", 60)
        code, body, _ = self.post("h-b")
        self.assertEqual((code, body["result"]), (200, "forwarded"))
        self.assertEqual((len(self.a_hits), len(self.b_hits)), (0, 1))
        self.assertEqual(self.queued, [])

    def test_holder_b_no_target_queued(self):
        self.lease("B", 60)
        cr.TARGETS_B = []
        code, body, _ = self.post("h-b-empty")
        self.assertEqual((code, body["result"], body["reason"]), (202, "queued", "holder=B, no target"))
        self.assertEqual((len(self.a_hits), len(self.b_hits)), (0, 0))  # A로 새지 않음
        self.assertEqual(self.queued, ["h-b-empty"])

    def test_lease_expired_queued(self):
        for holder in ("A", "B"):
            self.queued.clear()
            self.lease(holder, -1)
            code, body, _ = self.post(f"h-exp-{holder}")
            self.assertEqual((code, body["reason"]), (202, "lease expired"))
            self.assertEqual(self.queued, [f"h-exp-{holder}"])
        self.assertEqual((len(self.a_hits), len(self.b_hits)), (0, 0))

    def test_unknown_holder_queued(self):
        self.lease("C", 60)
        code, body, _ = self.post("h-c")
        self.assertEqual((code, body["reason"]), (202, "holder=C"))
        self.assertEqual((len(self.a_hits), len(self.b_hits)), (0, 0))

    def test_consistent_read(self):
        # 인수 직후 옛 주인을 읽지 않도록 강한 일관성 읽기
        calls = []
        cr.ddb = types.SimpleNamespace(get_item=lambda **k: calls.append(k) or {"Item": {}})
        READ_LEASE()
        self.assertIs(calls[0].get("ConsistentRead"), True)

    def test_code_fits_ssm(self):
        # SSM Advanced 파라미터 한도 8KB
        self.assertLessEqual(os.path.getsize(cr.__file__), 8192)


class QueueContractTest(unittest.TestCase):
    def test_retry_keeps_group_dedup_id_signature_and_body(self):
        sqs = Mock()
        body = b'{"instruction_id":"cmd-1", "valid_until":"2026-12-22T00:20:00Z"}'
        with patch.object(cr, "sqs", sqs):
            ENQUEUE(body, 1797898500, "cmd-1", SIG)
            ENQUEUE(body, 1797898499, "cmd-1", SIG)
            ENQUEUE(body.replace(b"cmd-1", b"cmd-2"), 1797898500, "cmd-2", SIG)

        calls = [call.kwargs for call in sqs.send_message.call_args_list]
        self.assertEqual([call["MessageGroupId"] for call in calls], ["commands"] * 3)
        self.assertEqual([call["MessageDeduplicationId"] for call in calls], ["cmd-1", "cmd-1", "cmd-2"])
        self.assertEqual(calls[0]["QueueUrl"], cr.QUEUE)
        self.assertEqual(calls[0]["MessageBody"].encode(), body)
        self.assertEqual(calls[0]["MessageAttributes"], {
            "valid_until": {"DataType": "Number", "StringValue": "1797898500"},
            **{key: {"DataType": "String", "StringValue": value} for key, value in SIG.items()},
        })

    def test_queue_validity_caps_at_nine_hundred_seconds(self):
        received = cr.to_unix("2026-12-22T00:00:00Z")
        self.assertEqual(cr.valid_until({"valid_until": "2026-12-22T00:20:00Z"}, received), received + 900)
        self.assertEqual(cr.valid_until({"valid_until": "2026-12-22T00:03:00Z"}, received), received + 180)
        self.assertIsNone(cr.valid_until({"valid_until": "2026-12-22T00:03:00"}, received))

    def test_queue_configuration_is_fifo_with_explicit_dedup_and_retention(self):
        source = os.path.join(os.path.dirname(cr.__file__), "..", "sqs.tf")
        with open(source, encoding="utf-8") as queue:
            commands = queue.read().split('resource "aws_sqs_queue" "commands" {', 1)[1].split("\n}", 1)[0]
        self.assertRegex(commands, r'\bname\s*=\s*"jammy-commands\.fifo"')
        self.assertRegex(commands, r'\bfifo_queue\s*=\s*true')
        self.assertRegex(commands, r'\bcontent_based_deduplication\s*=\s*false')
        self.assertRegex(commands, r'\bmessage_retention_seconds\s*=\s*3600')


if __name__ == "__main__":
    unittest.main(verbosity=2)
