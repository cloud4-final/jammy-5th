#!/usr/bin/env python3
"""Plan a recovery from verified inventories before any production writes."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy

from recovery_apply import Driver, apply


PLANNER = runpy.run_path(str(Path(__file__).with_name('plan-archive-recovery.py')))
HEX = re.compile(r'[a-f0-9]{64}')
RECOVERY_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')


def read_json(path):
    return json.loads(path.read_text())


def encoded(result):
    return (json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode()


def verified_b_archive(proof, marker, hour, first, last):
    """Require an unchanged object scan and a marker for the same entire sequence range."""
    aws, raw = proof['aws_archive'], proof['nats']
    expected_prefix = f'jammy-meter/jammy-b/raw/profile=solar/dt={hour[:10]}/hour={hour[11:]}/'
    expected_range = (first, last)
    seal = marker['seal']
    closure = seal['closure']
    verified = {file['key']: file for file in closure['verified_files']}
    if (aws['prefix'] != expected_prefix or (aws['first_seq'], aws['last_seq']) != expected_range
            or (raw['first_hour_seq'], raw['last_hour_seq']) != expected_range
            or aws['list_http'] != 200 or aws['listing_unchanged_during_check'] is not True
            or aws['duplicate_event_id'] != 0 or aws['contiguous_sequences'] is not True
            or aws['sequence_positions'] != last - first + 1
            or raw['distinct_events'] <= 0 or raw['distinct_events'] != aws['verified_parquet_rows']
            or raw['sorted_id_sha256'] != aws['sorted_archive_ids_sha256']
            or not HEX.fullmatch(aws['object_hash_index_sha256'] or '')
            or not HEX.fullmatch(raw['sorted_id_sha256'] or '')
            or not HEX.fullmatch(marker['seal_sha256'] or '')
            or marker['seal_key'] != expected_prefix + '_SEALED-ingest-b.json'
            or closure['reason'] != 'ingest_stopped' or closure['stream'] != 'raw-b'
            or (closure['first_seq'], closure['final_seq']) != expected_range
            or closure['event_ids_sha256'] != raw['sorted_id_sha256']
            or seal['rows'] != closure['rows'] or seal['rows'] != raw['distinct_events']
            or len(seal['files']) != aws['parquet_objects'] or len(verified) != len(seal['files'])
            or verified.keys() != set(seal['files'])
            or any(not key.startswith(expected_prefix) or not HEX.fullmatch(file['sha256'] or '')
                   for key, file in verified.items())
            or sum(row['rows'] for row in verified.values()) != seal['rows']):
        raise ValueError('B archive evidence is incomplete or inconsistent. Fresh verification is required.')
    return {'status': 'not_needed_b_sealed', 'seal_sha256': marker['seal_sha256'],
            'event_ids_sha256': raw['sorted_id_sha256'], 'source_batches': last - first + 1,
            'rows': seal['rows'], 'files': len(seal['files'])}


def matching_scope(record, recovery_id, hour, first, last):
    if (record['recovery_id'] != recovery_id or PLANNER['utc'](record['hour_utc']).strftime('%Y-%m-%dT%H') != hour
            or record['raw_b_sequence_range'] != [first, last]):
        raise ValueError('Recovery, hour or sequence range differs from the verified record.')


def plan(args):
    if bool(args.b_proof) != bool(args.b_marker):
        raise ValueError('Supply both B archive proof and the seal marker observation.')
    if args.b_proof:
        result = verified_b_archive(read_json(args.b_proof), read_json(args.b_marker), args.hour, args.first, args.last)
    else:
        if not all((args.record, args.raw_b, args.garage)):
            raise ValueError('An incomplete B archive requires the verified recovery record and both inventories.')
        record = read_json(args.record)
        matching_scope(record, args.recovery_id, args.hour, args.first, args.last)
        result = PLANNER['reconcile'](record, args.raw_b, args.garage, replay_manifest=args.replay_manifest)
        status = result['next_step']
        if result['partially_present_sequences']:
            status = 'blocked_partial_batch'
        if status.startswith('prepare_') and not result.get('selected_replay'):
            status = 'blocked_missing_replay_manifest'
        result['status'] = status
    content = {'recovery_id': args.recovery_id, 'hour_utc': args.hour, 'sequence_range': [args.first, args.last],
               'result': result}
    return content


def check_live(value, digest, epoch, driver):
    result = value["result"]
    request = {"plan": value, "plan_sha256": digest, "a_lease_epoch": epoch, "driver_sha256": driver.identity}
    b_archive = driver.call("b_archive", request)
    if b_archive.get("status") == "not_needed_b_sealed":
        return b_archive
    if result["status"] == "not_needed_b_sealed" or b_archive.get("status") != "verified_incomplete":
        raise ValueError("B archive proof was not confirmed.")
    runtime = driver.call("write_ready", request)
    if runtime.get("status") != "ready":
        return {"status": "live_read_verified", "b_archive": b_archive["status"], "runtime": runtime}
    ready = driver.call("a_ready", request)
    if (ready.get("holder"), ready.get("lease_epoch"), ready.get("ingest_ready"), ready.get("db_writable")) != (
            "A", epoch, True, True
    ):
        raise ValueError("A lease, ingest or primary database does not match the recovery plan.")
    return {"status": "live_read_verified", "b_archive": b_archive["status"],
            "runtime": runtime}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=Path, default=Path.home() / 'jammy-recovery')
    commands = parser.add_subparsers(dest='command', required=True)
    for command in ('status', 'plan', 'check', 'apply'):
        sub = commands.add_parser(command)
        sub.add_argument('recovery_id')
        if command == 'check':
            sub.add_argument('--epoch', required=True, type=int)
            sub.add_argument('--driver', type=Path)
        if command == 'apply':
            sub.add_argument('--stage', choices=('first', 'rest'), required=True)
            sub.add_argument('--approve', required=True)
            sub.add_argument('--driver', type=Path, required=True)
        if command == 'plan':
            sub.add_argument('--hour', required=True)
            sub.add_argument('--first', required=True, type=int)
            sub.add_argument('--last', required=True, type=int)
            for name in ('record', 'raw-b', 'garage', 'replay-manifest', 'b-proof', 'b-marker'):
                sub.add_argument(f'--{name}', type=Path)
    args = parser.parse_args()
    try:
        if not RECOVERY_ID.fullmatch(args.recovery_id):
            raise ValueError('Invalid recovery ID.')
        key = f'{args.recovery_id}/plan.json'
        if args.command == 'plan':
            PLANNER['utc'](args.hour + ':00:00Z')
            if not 1 <= args.first <= args.last:
                raise ValueError('Invalid original sequence bounds.')
            value = plan(args)
            PLANNER['record_local'](args.state_dir, key, encoded(value))
        else:
            value = read_json(args.state_dir / key)
            if value['recovery_id'] != args.recovery_id:
                raise ValueError('Stored recovery ID differs from the requested ID.')
        result = value['result']
        digest = sha256(encoded(value)).hexdigest()
        if args.command == 'apply':
            status = apply(args.state_dir / args.recovery_id, value, digest, args.approve,
                           args.stage, Driver(args.driver))
            print(json.dumps({'recovery_id': args.recovery_id, 'plan_sha256': digest, 'status': status},
                             ensure_ascii=False, sort_keys=True))
            return 0
        state_file = args.state_dir / args.recovery_id / 'state.json'
        if args.command == 'status' and state_file.exists():
            state = read_json(state_file)
            result = {**result, 'status': state.get('status', result['status'])}
        if args.command == 'check' and result.get('a_lease_epoch') not in (None, args.epoch):
            raise ValueError('A lease epoch changed. Verify fresh evidence and use a new recovery ID.')
        response = {'recovery_id': args.recovery_id, 'plan_sha256': digest, 'status': result['status'],
                    'source_batches': result.get('source_batches'),
                    'source_events': result.get('source_events', result.get('rows')), 'production_writes': 0}
        if args.command == 'check' and args.driver and not result['status'].startswith(('blocked_', 'review_')):
            response['live'] = check_live(value, digest, args.epoch, Driver(args.driver))
        print(json.dumps(response, ensure_ascii=False, sort_keys=True))
        return 2 if result['status'].startswith(('blocked_', 'review_')) else 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(2, f'{error}\n')


if __name__ == '__main__':
    raise SystemExit(main())
