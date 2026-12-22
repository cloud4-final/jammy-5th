import datetime as dt
import json
import os

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError


FRESHNESS = dt.timedelta(minutes=3)
CLOCK_SKEW = dt.timedelta(seconds=30)
AWS_ERRORS = (BotoCoreError, ClientError)
CONFIG = Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1})


def service_state(ddb, cw, now):
    try:
        item = ddb.get_item(
            TableName=os.environ["LEASE_TABLE"],
            Key={"lease_id": {"S": "db-primary"}},
            ConsistentRead=True,
        ).get("Item")
        if not item:
            return "checking"
        if int(item["expires_at"]["N"]) <= now.timestamp():
            return "unavailable"
        if item.get("holder", {}).get("S") not in ("A", "B"):
            return "checking"
        heartbeat = cw.get_metric_statistics(
            Namespace="Jammy/Obs",
            MetricName="Heartbeat",
            StartTime=now - dt.timedelta(minutes=15),
            EndTime=now,
            Period=60,
            Statistics=["Sum"],
        )["Datapoints"]
        return "available" if any(point["Sum"] > 0 for point in heartbeat) else "degraded"
    except (*AWS_ERRORS, KeyError, TypeError, ValueError) as exc:
        print(json.dumps({"event": "status_service_check_failed", "error_type": type(exc).__name__}))
        return "checking"


def data_state(s3, bucket, tenants, now):
    if not tenants:
        return "checking", None
    timestamps = []
    for tenant in tenants:
        try:
            response = s3.get_object(Bucket=bucket, Key=f"portal/{tenant}/latest.json")
            with response["Body"] as body:
                payload = json.load(body)
            stamp = dt.datetime.fromisoformat(payload["as_of"].replace("Z", "+00:00"))
            if stamp.utcoffset() is None or stamp > now + CLOCK_SKEW:
                return "checking", None
            timestamps.append(stamp)
        except (*AWS_ERRORS, AttributeError, KeyError, TypeError, ValueError) as exc:
            print(json.dumps({"event": "status_data_check_failed", "error_type": type(exc).__name__}))
            return "checking", None
    oldest = min(timestamps)
    return ("stale" if now - oldest > FRESHNESS else "fresh"), oldest


def rfc3339(value):
    return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def handler(event, context):
    now = dt.datetime.now(dt.timezone.utc)
    s3 = boto3.client("s3", config=CONFIG)
    bucket = os.environ["STATUS_BUCKET"]
    tenants = json.loads(os.environ["STATUS_TENANTS"])
    service = service_state(boto3.client("dynamodb", config=CONFIG), boto3.client("cloudwatch", config=CONFIG), now)
    data, oldest = data_state(s3, bucket, tenants, now)
    s3.put_object(
        Bucket=bucket,
        Key="public/status.json",
        ContentType="application/json",
        CacheControl="public, max-age=30",
        Body=json.dumps({
            "service": {"state": service},
            "data": {"state": data, "as_of": rfc3339(oldest) if oldest else None},
            "last_checked_at": rfc3339(now),
        }).encode(),
    )
