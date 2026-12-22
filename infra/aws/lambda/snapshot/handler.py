import base64
import datetime as dt
import http.client
import json
import os

import boto3


PATHS = ("/api/overview", "/api/instructions", "/api/ranking", "/api/anomalies")
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


def read_edge(edge, authorization):
    conn = http.client.HTTPConnection(edge, 8082, timeout=3)
    responses = {}
    basis = None
    try:
        for path in PATHS:
            conn.request("GET", path, headers={"Authorization": authorization})
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError(f"{path} returned {response.status}")
            if path == "/api/overview":
                basis = response.getheader("X-Jammy-As-Of")
                if not basis or dt.datetime.fromisoformat(basis.replace("Z", "+00:00")).utcoffset() is None:
                    raise ValueError("overview did not return a valid X-Jammy-As-Of")
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError(f"{path} response limits exceeded")
            responses[path] = json.loads(raw)
    finally:
        conn.close()
    return basis, responses


def handler(event, context):
    users = json.loads(boto3.client("secretsmanager").get_secret_value(
        SecretId=os.environ["DASHBOARD_USERS_SECRET"],
    )["SecretString"])
    user, password = next(iter(users.items()))
    if not user or ":" in user or not isinstance(password, str) or not password:
        raise ValueError("Invalid snapshot credentials")
    authorization = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode("ascii")

    for edge in json.loads(os.environ["SNAPSHOT_EDGE_IPS"]):
        try:
            basis, responses = read_edge(edge, authorization)
            break
        except (OSError, ValueError, http.client.HTTPException) as exc:
            print(json.dumps({"event": "snapshot_edge_failed", "edge": edge, "error_type": type(exc).__name__}))
    else:
        raise RuntimeError("No edge returned a complete snapshot")

    boto3.client("s3").put_object(
        Bucket=os.environ["SNAPSHOT_BUCKET"],
        Key="snapshot/dashboard.json",
        ContentType="application/json",
        Body=json.dumps({
            "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "basis_as_of": basis,
            "responses": responses,
        }).encode(),
    )
    print(json.dumps({"event": "snapshot_published", "basis_as_of": basis}))
