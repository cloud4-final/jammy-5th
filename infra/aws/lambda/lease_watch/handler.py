import json
import logging
import os
import time

import boto3

TABLE = os.environ["LEASE_TABLE"]
LEASE_ID = os.environ.get("LEASE_ID", "db-primary")
NAMESPACE = os.environ.get("METRIC_NAMESPACE", "Jammy/Lease")

ddb = boto3.client("dynamodb")
cw = boto3.client("cloudwatch")
log = logging.getLogger()
log.setLevel(logging.INFO)


def handler(event, context):
    item = ddb.get_item(
        TableName=TABLE,
        Key={"lease_id": {"S": LEASE_ID}},
        ConsistentRead=True,  # 인수 직후 옛 값을 읽지 않도록
    ).get("Item")

    if not item:
        # 지표를 쓰지 않음 → 경보 ①이 "지표 없음"으로 울림
        log.warning(json.dumps({"lease_id": LEASE_ID, "status": "missing"}))
        return

    now = int(time.time())
    expires_at = int(item["expires_at"]["N"])
    epoch = int(item["epoch"]["N"])
    holder = item.get("holder", {}).get("S", "?")
    remaining = expires_at - now  # 만료되면 음수

    cw.put_metric_data(
        Namespace=NAMESPACE,
        MetricData=[
            {"MetricName": "LeaseRemainingSeconds", "Value": remaining, "Unit": "Seconds"},
            {"MetricName": "LeaseEpoch", "Value": epoch, "Unit": "Count"},
        ],
    )
    log.info(json.dumps({"lease_id": LEASE_ID, "holder": holder, "epoch": epoch, "remaining": remaining}))
