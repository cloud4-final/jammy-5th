#!/usr/bin/env python3
"""Validate a full retained raw-b sequence index against independent DB evidence."""

import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path


def positive_integer(value):
    return type(value) is int and value > 0


def utc(value):
    timestamp = datetime.fromisoformat(value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value)
    if timestamp.tzinfo is None:
        raise ValueError("event timestamp must have an offset")
    return timestamp.astimezone(timezone.utc)


def select(index, hour, owner, profile, stream_first, stream_last, rows, expected_hash):
    start = utc(hour)
    if start.minute or start.second or start.microsecond:
        raise ValueError("expected a UTC hour boundary")
    end = start + timedelta(hours=1)
    if index["stream"] != "raw-b" or (index["first_seq"], index["last_seq"]) != (stream_first, stream_last):
        raise ValueError("index and current retained stream bounds differ")
    if not positive_integer(stream_first) or stream_last < stream_first:
        raise ValueError("invalid retained sequence window")
    messages = index["messages"]
    if len(messages) != stream_last - stream_first + 1:
        raise ValueError("missing sequence positions")

    selected, ids = [], set()
    for sequence, message in enumerate(messages, stream_first):
        if type(message["seq"]) is not int or message["seq"] != sequence:
            raise ValueError("out-of-order, repeated or missing sequence")
        matched = False
        if not message["events"]:
            raise ValueError("missing decoded accounting events")
        for event in message["events"]:
            if event["owner"] != owner or event["profile"] != profile:
                continue
            event_time = utc(event["event_time"])
            if start <= event_time < end:
                identifier = event["event_id"]
                if not identifier or identifier.strip() != identifier or "\n" in identifier or "\r" in identifier:
                    raise ValueError("invalid event ID")
                if identifier in ids:
                    raise ValueError("repeated event ID in raw stream")
                ids.add(identifier)
                matched = True
        if matched:
            selected.append(sequence)
    if not selected or selected[-1] - selected[0] + 1 != len(selected):
        raise ValueError("selected owner/hour sequence positions are empty or non-contiguous")
    digest = sha256(b"".join(identifier + b"\n" for identifier in sorted(i.encode() for i in ids))).hexdigest()
    if len(ids) != rows or digest != expected_hash:
        raise ValueError("event IDs do not match the independent db-b2 count/hash")
    return selected[0], selected[-1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("index", type=Path)
    parser.add_argument("hour")
    parser.add_argument("owner")
    parser.add_argument("profile")
    parser.add_argument("stream_first", type=int)
    parser.add_argument("stream_last", type=int)
    parser.add_argument("rows", type=int)
    parser.add_argument("expected_hash")
    args = parser.parse_args()
    try:
        if args.index.stat().st_size > 32 * 1024 * 1024:
            raise ValueError("retained index exceeds review limit")
        index = json.loads(args.index.read_text(encoding="utf-8"))
        first, last = select(index, args.hour, args.owner, args.profile,
                             args.stream_first, args.stream_last, args.rows, args.expected_hash)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.exit(1, f"seal bounds unavailable: {error}\n")
    print(first, last)


if __name__ == "__main__":
    main()
