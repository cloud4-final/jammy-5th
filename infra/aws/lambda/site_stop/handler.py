import datetime as dt
import os

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


LIMIT = dt.timedelta(seconds=60)
CONFIG = Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 2})


def stale(s3, bucket, key, now):
    try:
        modified = s3.head_object(Bucket=bucket, Key=key)["LastModified"]
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] not in (403, 404):
            raise
        return True
    return now - modified > LIMIT


def handler(event, context):
    value = stale(
        boto3.client("s3", config=CONFIG),
        os.environ["LIVE_BUCKET"],
        os.environ["LIVE_KEY"],
        dt.datetime.now(dt.timezone.utc),
    )
    boto3.client("cloudwatch", config=CONFIG).put_metric_data(
        Namespace="Jammy/Portal",
        MetricData=[{"MetricName": "SiteStale", "Value": int(value), "Unit": "Count"}],
    )
