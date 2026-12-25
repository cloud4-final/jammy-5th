#!/bin/sh
set -eu

analytics=$(cd "$(dirname "$0")" && pwd)
runtime="$HOME/jammy/multi-day-analysis/runtime"
archive="$HOME/jammy/d1-daily-archive"
export JAVA_HOME="$runtime/jre/usr/lib/jvm/java-21-openjdk-amd64"
export SPARK_LOCAL_IP=127.0.0.1
export PYSPARK_PYTHON="$archive/.venv/bin/python"
export PYTHONPATH="$analytics/deps:$runtime/spark-deps:$runtime/spark-deps/py4j-0.10.9.9-src.zip"

exec flock -n "$analytics/run.lock" timeout 600 "$PYSPARK_PYTHON" \
    "$analytics/publish_hourly_iceberg.py" "$archive/state" "$analytics/catalog" "$@"
