#!/usr/bin/env python3
# 명령 라우터 (#63)
import json, os, time, urllib.request, urllib.error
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

ddb = boto3.client("dynamodb", region_name=REGION)
sqs = boto3.client("sqs", region_name=REGION)

def read_lease():
    item = ddb.get_item(TableName=TABLE, Key={"lease_id": {"S": LEASE_ID}},
                        ConsistentRead=True).get("Item", {})
    return (item.get("holder", {}).get("S"), int(item.get("epoch", {}).get("N", 0)),
            int(item.get("expires_at", {}).get("N", 0)))

def forward(body, epoch):
    req = urllib.request.Request(TARGET, data=body, method="POST", headers={
        "Content-Type": "application/json", EPOCH_HDR: str(epoch)})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()

def enqueue(body, cid, received):
    sqs.send_message(QueueUrl=QUEUE, MessageBody=body.decode(),
                     MessageGroupId="commands", MessageDeduplicationId=cid,
                     MessageAttributes={"valid_until": {
                         "DataType": "Number", "StringValue": str(received + VALID_SEC)}})

class H(BaseHTTPRequestHandler):
    def reply(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(200, {"status": "ok"}) if self.path == "/healthz" else self.reply(404, {})

    def do_POST(self):
        if self.path != "/commands":
            return self.reply(404, {})
        received = int(time.time())
        n = int(self.headers.get("Content-Length", 0))
        if not 0 < n <= 65536:
            return self.reply(400, {"error": "body size"})
        body = self.rfile.read(n)
        try:
            cid = json.loads(body)["command_id"]
            assert isinstance(cid, str) and 0 < len(cid) <= 128
        except Exception:
            return self.reply(400, {"error": "command_id"})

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
                code, resp = forward(body, epoch)
                if 200 <= code < 300:
                    self.log_message("forwarded %s epoch=%s", cid, epoch)
                    return self.reply(200, {"result": "forwarded", "command_id": cid})
                if 400 <= code < 500:  # 거절된 명령은 보관 안 함
                    self.log_message("rejected %s code=%s", cid, code)
                    return self.reply(code, {"result": "rejected", "command_id": cid})
                reason = f"forward {code}"
            except Exception as e:
                reason = f"forward failed: {type(e).__name__}"

        try:
            enqueue(body, cid, received)
        except Exception as e:
            self.log_message("enqueue failed %s %s", cid, e)
            return self.reply(503, {"result": "error", "command_id": cid})
        self.log_message("queued %s (%s)", cid, reason)
        return self.reply(202, {"result": "queued", "command_id": cid, "reason": reason})

if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(E.get("PORT", "8081"))), H).serve_forever()
