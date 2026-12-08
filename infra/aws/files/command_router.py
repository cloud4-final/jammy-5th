#!/usr/bin/env python3
# 명령 라우터 (#63)
import json, os, time, urllib.request, urllib.error
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import boto3

E = os.environ
REGION = E.get("AWS_REGION", "ap-northeast-2")
TABLE, LEASE_ID = E.get("LEASE_TABLE", "jammy-lease"), E.get("LEASE_ID", "db-primary")
HOLDER = E.get("FORWARD_HOLDER", "A")
TARGET = E["TARGET_URL"]
EPOCH_HDR = E.get("EPOCH_HEADER", "X-Lease-Epoch")
QUEUE = E["QUEUE_URL"]
TIMEOUT = float(E.get("FORWARD_TIMEOUT", "3"))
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

def forward(body, epoch, sig):
    # body는 받은 bytes 그대로(서명 유지), 서명 헤더 3개도 값 그대로
    req = urllib.request.Request(TARGET, data=body, method="POST", headers={
        "Content-Type": "application/json", EPOCH_HDR: str(epoch), **sig})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status, r.read(), r.headers.get("Content-Type")
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers.get("Content-Type")

def to_unix(v):
    # Unix 초(숫자) 또는 시간대 있는 ISO 8601 → 정수 초, 아니면 None (#89)
    try:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return int(v)
        if isinstance(v, str):
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
            return int(dt.timestamp()) if dt.tzinfo else None
    except (ValueError, OverflowError):
        pass
    return None

def valid_until(msg, received):
    # min(body valid_until, 받은 시각+900초), 값은 있는데 형식 오류면 bad=True (#89)
    raw = msg.get("valid_until")
    cap, v = received + VALID_SEC, to_unix(raw)
    return (cap, raw is not None) if v is None else (min(v, cap), False)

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
            cid = msg.get("instruction_id")  # 있으면 이것만 검사, 없을 때만 command_id (#89)
            cid = msg.get("command_id") if cid is None else cid
            assert isinstance(cid, str) and 0 < len(cid) <= 128
        except Exception:
            return self.reply(400, {"error": "instruction_id"})

        reason = None
        try:
            holder, epoch, exp = read_lease()
            if holder != HOLDER:
                reason = f"holder={holder}"
            elif exp <= time.time():
                reason = "lease expired"
        except Exception as e:
            reason = f"lease read failed: {type(e).__name__}"

        if reason is None:
            try:
                code, resp, ctype = forward(body, epoch, sig)
                if 200 <= code < 300:
                    self.log_message("forwarded %s epoch=%s", cid, epoch)
                    return self.reply(200, {"result": "forwarded", "command_id": cid})
                if 400 <= code < 500:  # 거절(401 포함)은 보관 안 함, A 응답 그대로 (#89)
                    self.log_message("rejected %s code=%s", cid, code)
                    return self.reply_raw(code, resp, ctype)
                reason = f"forward {code}"
            except Exception as e:
                reason = f"forward failed: {type(e).__name__}"

        vu, bad = valid_until(msg, received)
        if bad:
            self.log_message("valid_until format %s %r -> +%ss", cid, msg.get("valid_until"), VALID_SEC)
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
