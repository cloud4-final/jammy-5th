"""Read daily A archive seals through the existing D1 Garage configuration."""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import shlex


BUCKET = "jammy-meter"
AWS_FIELDS = {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"}


def connect():
    import boto3
    from botocore.config import Config

    inbox = Path.home() / "jammy/garage-inbox"
    credentials = {}
    for line in (inbox / "d1-garage.env").read_text().splitlines():
        name, separator, value = line.strip().removeprefix("export ").partition("=")
        if separator and name.strip() in AWS_FIELDS:
            (credentials[name.strip()],) = shlex.split(value, comments=True)
    return boto3.client(
        "s3", endpoint_url="https://10.11.11.5", region_name="garage",
        aws_access_key_id=credentials["AWS_ACCESS_KEY_ID"],
        aws_secret_access_key=credentials["AWS_SECRET_ACCESS_KEY"],
        aws_session_token=credentials.get("AWS_SESSION_TOKEN"),
        verify=str(inbox / "garage-ca.crt"),
        config=Config(connect_timeout=4, read_timeout=12, retries={"total_max_attempts": 2},
                      s3={"addressing_style": "path"}),
    )

def read(client, key, limit):
    item = client.get_object(Bucket=BUCKET, Key=key)
    with closing(item["Body"]) as body:
        if item["ContentLength"] > limit:
            raise ValueError(f"read limit exceeded for {key}")
        return body.read()

def listed_seals(client, prefix):
    keys = [obj["Key"] for page in client.get_paginator("list_objects_v2").paginate(
        Bucket=BUCKET, Prefix=prefix + "_SEALED-") for obj in page.get("Contents", [])]
    return keys

def sealed_entries(load, keys, prefix, max_files=2400):
    seals = {}
    owners = {}
    for key in sorted(keys):
        lane = re.search(r"ingest-(a[12])-", Path(key).name)
        if lane is None or not key.endswith(".json"):
            continue
        raw = load(key, 1024**2)
        seal = json.loads(raw)
        entries = seal["files"]
        if not entries or len(set(entries)) != len(entries):
            raise ValueError(f"empty seal or repeated Parquet object in {key}")
        seals[key] = {"lane": lane[1], "rows": seal["rows"], "files": len(entries), "sha256": sha256(raw).hexdigest()}
        if any(not f.startswith(prefix) or not f.endswith(".parquet") or f in owners for f in entries):
            raise ValueError("seal membership is ambiguous or points outside the hour")
        owners.update((f, key) for f in entries)
    if {obj["lane"] for obj in seals.values()} != {"a1", "a2"} or len(owners) > max_files:
        raise ValueError(f"unsealed lanes or excessive scope for {prefix}")
    return seals, owners
