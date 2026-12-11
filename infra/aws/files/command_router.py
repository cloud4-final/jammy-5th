#!/usr/bin/env python3
# 명령 라우터 (#63)
import http.client, json, os, re, time
from datetime import datetime
from urllib.parse import urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import boto3

E = os.environ
REGION = E.get("AWS_REGION", "ap-northeast-2")
TABLE, LEASE_ID = E.get("LEASE_TABLE", "jammy-lease"), E.get("LEASE_ID", "db-primary")
urls = lambda v: [u.strip() for u in v.split(",") if u.strip()]
TARGETS = urls(E["TARGET_URL"])  # A: main→a1→a2 순서 (#111)
TARGETS_B = urls(E.get("TARGET_URL_B", ""))  # B: cp-b2만, 비면 B는 보관 (#135)
EPOCH_HDR = E.get("EPOCH_HEADER", "X-Lease-Epoch")
QUEUE = E["QUEUE_URL"]
CONNECT_TIMEOUT = float(E.get("CONNECT_TIMEOUT", "1"))  # 연결 단계 (#111)
TIMEOUT = float(E.get("FORWARD_TIMEOUT", "3"))  # 연결 후 송신·응답 대기
VALID_SEC = 900
PATH = "/v1/instructions"  # A 서명 재료에 path가 들어가므로 A와 같은 경로 (#89)
SIG_HDRS = ("X-Jammy-Key-Id", "X-Jammy-Timestamp", "X-Jammy-Signature")  # 그대로 전달 (#89)

ddb = boto3.client("dynamodb", region_name=REGION)
sqs = boto3.client("sqs", region_name=REGION)

def read_lease():
    item = ddb.get_item(TableName=TABLE, Key={"lease_id": {"S": LEASE_ID}},
                        ConsistentRead=True).get("Item", {})
    return (item.get("holder", {}).get("S"), int(item.get("epoch", {}).get("N", 0)),
            int(item.get("expires_at", {}).get("N", 0)))

class ConnectFail(Exception):
    pass

def post_one(url, body, hdrs):
    u = urlsplit(url)
    c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=CONNECT_TIMEOUT)
    try:
        # connect 실패 = 요청 안 나감 → 다음 노드, 전송 뒤 예외는 SQS 보관(중복 방지) (#111)
        try:
            c.connect()
        except Exception as e:
            raise ConnectFail(type(e).__name__)
        c.sock.settimeout(TIMEOUT)  # 여기부터 응답 대기 시간 제한
        c.request("POST", u.path or "/", body=body, headers=hdrs)
        r = c.getresponse()
        return r.status, r.read(), r.getheader("Content-Type")
    finally:
        c.close()

def forward(body, epoch, sig, targets):
    # body는 받은 bytes 그대로(서명 유지), 서명 헤더 3개도 값 그대로
    hdrs = {"Content-Type": "application/json", EPOCH_HDR: str(epoch), **sig}
    fails = []
    for url in targets:  # 주인 목록만, A·B 섞지 않음 (#135)
        try:
            return post_one(url, body, hdrs) + (url,)  # 응답 오면 코드 무관 멈춤
        except ConnectFail as e:
            fails.append(f"{urlsplit(url).hostname} {e}")
    raise ConnectFail("; ".join(fails))

RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")

def to_unix(v):
    # RFC3339(시간대 필수)만 → 정수 초, 아니면 None (#98)
    if not isinstance(v, str) or not RFC3339.match(v):
        return None
    s = v.replace("Z", "+00:00")
    if "." in s:  # 소수 초를 6자리로 맞춤 (python 버전별 fromisoformat 차이)
        head, rest = s.split(".", 1)
        s = f"{head}.{(rest[:-6] + '000000')[:6]}{rest[-6:]}"
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except (ValueError, OverflowError):  # 13월 같은 값
        return None

def valid_until(msg, received):
    # min(valid_until, 받은 시각+900), 형식 오류면 None (#98)
    v = to_unix(msg.get("valid_until"))
    return None if v is None else min(v, received + VALID_SEC)

def enqueue(body, vu, cid, sig):
    attrs = {"valid_until": {"DataType": "Number", "StringValue": str(vu)}}
    attrs.update({h: {"DataType": "String", "StringValue": v} for h, v in sig.items()})  # 서명 보관 (#89)
    sqs.send_message(QueueUrl=QUEUE, MessageBody=body.decode(),
                     MessageGroupId="commands", MessageDeduplicationId=cid,
                     MessageAttributes=attrs)

class H(BaseHTTPRequestHandler):
    def reply(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def reply_raw(self, code, data, ctype):
        # A 응답을 코드·body·Content-Type 그대로 돌려줌 (#89)
        self.send_response(code)
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(200, {"status": "ok"}) if self.path == "/healthz" else self.reply(404, {})

    def do_POST(self):
        if self.path != PATH:
            return self.reply(404, {})
        # 서명 헤더 확인을 ID 검사보다 먼저: 없으면 전달·보관 안 함 (#89)
        sig = {h: self.headers.get(h) for h in SIG_HDRS}
        missing = [h for h, v in sig.items() if not v]
        if missing:
            self.log_message("unsigned (missing %s)", ",".join(missing))
            return self.reply(401, {"error": "missing signature headers", "missing": missing})
        received = int(time.time())
        n = int(self.headers.get("Content-Length", 0))
        if not 0 < n <= 65536:
            return self.reply(400, {"error": "body size"})
        body = self.rfile.read(n)
        try:
            msg = json.loads(body)
            cid = msg.get("instruction_id")  # 없을 때만 command_id (#89)
            cid = msg.get("command_id") if cid is None else cid
            assert isinstance(cid, str) and 0 < len(cid) <= 128
        except Exception:
            return self.reply(400, {"error": "instruction_id"})

        reason = None
        try:
            holder, epoch, exp = read_lease()  # 강한 일관성 읽기 (#135)
            targets = {"A": TARGETS, "B": TARGETS_B}.get(holder)
            if targets is None:
                reason = f"holder={holder}"
            elif exp <= time.time():
                reason = "lease expired"
            elif not targets:
                reason = f"holder={holder}, no target"
        except Exception as e:
            reason = f"lease read failed: {type(e).__name__}"

        if reason is None:
            try:
                code, resp, ctype, url = forward(body, epoch, sig, targets)
                if 200 <= code < 300:
                    self.log_message("forwarded %s epoch=%s to %s", cid, epoch, url)
                    return self.reply(200, {"result": "forwarded", "command_id": cid})
                if 400 <= code < 500:  # 거절은 보관 없이 그대로 (#89)
                    self.log_message("rejected %s code=%s by %s", cid, code, url)
                    return self.reply_raw(code, resp, ctype)
                reason = f"forward {code} by {url}"
            except ConnectFail as e:
                reason = f"all connect failed: {e}"
            except Exception as e:
                reason = f"forward failed: {type(e).__name__}"

        vu = valid_until(msg, received)
        if vu is None:  # 보관하면 dispatcher가 DLQ로 보냄 (#98)
            self.log_message("bad valid_until %s %r", cid, msg.get("valid_until"))
            return self.reply(422, {"error": "valid_until", "instruction_id": cid})
        if vu <= received:  # 이미 만료된 지시는 보관 안 함 (#89)
            self.log_message("expired %s valid_until=%s received=%s", cid, vu, received)
            return self.reply(422, {"error": "expired", "instruction_id": cid})
        try:
            enqueue(body, vu, cid, sig)
        except Exception as e:
            self.log_message("enqueue failed %s %s", cid, e)
            return self.reply(503, {"result": "error", "command_id": cid})
        self.log_message("queued %s (%s)", cid, reason)
        return self.reply(202, {"result": "queued", "command_id": cid, "reason": reason})

if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(E.get("PORT", "8081"))), H).serve_forever()
