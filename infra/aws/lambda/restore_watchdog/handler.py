import json
import os
from datetime import datetime, timedelta, timezone

import boto3


def handler(event, context):
    ec2 = boto3.client("ec2")
    sns = boto3.client("sns")
    now = datetime.now(timezone.utc)
    interrupted = event.get("detail-type") == "EC2 Spot Instance Interruption Warning"
    query = {"InstanceIds": [event["detail"]["instance-id"]]} if interrupted else {}
    pages = ec2.get_paginator("describe_instances").paginate(
        **query,
        Filters=[
            {"Name": "tag:JammyRestoreTest", "Values": ["true"]},
            {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]},
        ],
    )
    for page in pages:
        for reservation in page["Reservations"]:
            for instance in reservation["Instances"]:
                instance_id = instance["InstanceId"]
                if interrupted:
                    message = f"Restore Spot interrupted ({instance_id})"
                elif now - instance["LaunchTime"] >= timedelta(hours=1):
                    ec2.terminate_instances(InstanceIds=[instance_id])
                    message = f"Restore exceeded its runtime limit ({instance_id})"
                else:
                    continue
                print(message)
                sns.publish(
                    TopicArn=os.environ["TOPIC_ARN"],
                    Message=json.dumps({
                        "version": "1.0",
                        "source": "custom",
                        "content": {"description": message},
                    }),
                )
