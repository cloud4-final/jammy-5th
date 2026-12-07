import base64, hmac, json, os
import boto3

ssm = boto3.client("ssm")
cw = boto3.client("cloudwatch")
_token = None


def _get_token():
    global _token
    if _token is None:  # 콜드 스타트 때 1번만 읽음
        _token = ssm.get_parameter(Name=os.environ["TOKEN_PARAM"], WithDecryption=True)["Parameter"]["Value"]
    return _token


def _resp(code, msg):
    return {"statusCode": code, "body": msg}


def handler(event, context):
    auth = (event.get("headers") or {}).get("authorization", "")
    if not hmac.compare_digest(auth, "Bearer " + _get_token()):  # 길이와 상관없이 같은 시간에 비교
        return _resp(401, "unauthorized")

    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode()
    try:
        alerts = json.loads(body).get("alerts", [])
    except (ValueError, AttributeError):
        return _resp(400, "bad json")

    beat = any(a.get("labels", {}).get("alertname") == "Watchdog" and a.get("status") == "firing" for a in alerts)
    if beat:
        cw.put_metric_data(
            Namespace=os.environ["METRIC_NAMESPACE"],
            MetricData=[{"MetricName": "Heartbeat", "Value": 1, "Unit": "Count"}],
        )
    print(json.dumps({"alerts": len(alerts), "heartbeat": beat}))  # 본문·토큰은 로그에 안 남김
    return _resp(200, "ok")
