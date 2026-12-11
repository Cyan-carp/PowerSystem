#!/usr/bin/env python3
"""Read-only queue depth snapshot for the demo console.

Runs on the host from its own timer (60 s). Everything here is a counter read:
two SQLite queue databases and one EMQX client listing. A failed source is
recorded as null with a reason instead of reusing the previous value, because a
stale "0 pending" is indistinguishable from a healthy queue.

Writes one atomic JSON file into the directory the API already mounts read-only.
"""

import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time

DASHBOARD = pathlib.Path('/var/lib/powersystem-capacity/dashboard')
OUTPUT = DASHBOARD / 'queue-snapshot.json'
VOLUMES = pathlib.Path('/var/lib/docker/volumes')
GATEWAY_ROOT = VOLUMES / 'powersystem-stage4_gateway-state' / '_data'
SIMULATOR_ROOT = VOLUMES / 'powersystem-stage4_simulator-state' / '_data'
EMQX_CONTAINER = 'powersystem-stage4-emqx-1'
SCHEMA_VERSION = 1


def locate(root, name):
    """The queue file the running service actually writes.

    A service may move its data directory inside the same volume and leave the
    previous database at the volume root (gateway did this on 2026-10-29). Take
    the newest match; on equal timestamps prefer the nested layout.
    """
    candidates = [path for path in (root / name, *root.glob('*/' + name)) if path.is_file()]
    if not candidates:
        raise FileNotFoundError(str(root / name))
    return max(candidates, key=lambda path: (path.stat().st_mtime, len(path.parts)))


def count_rows(path, table):
    connection = sqlite3.connect('file:' + str(path) + '?mode=ro', uri=True, timeout=3)
    try:
        connection.execute('BEGIN')
        return int(connection.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0])
    finally:
        connection.close()


def parse_clients(text):
    """Per-client delivery backlog from ``emqx ctl clients list`` output.

    EMQX keeps unacknowledged QoS1 messages in the session queue; a growing
    ``enqueued`` means the subscriber is not keeping up. A missing field is a
    zero queue, an unparsable one is an error: silently reading it as 0 would
    hide exactly the backlog this probe exists to find.
    """
    clients = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith('Client('):
            continue
        fields = {}
        for part in line[len('Client('):].rstrip(')').split(', '):
            if '=' in part:
                key, value = part.split('=', 1)
                fields[key.strip()] = value.strip()

        def number(key):
            try:
                return int(fields.get(key, '0'))
            except ValueError:
                raise RuntimeError('emqx_field_unparsed:' + key)

        clients.append({'client_id': line[7:].split(',', 1)[0],
                        'enqueued': number('enqueued_msgs'),
                        'inflight': number('inflight'),
                        'awaiting_rel': number('awaiting_rel')})
    return clients


def read_emqx():
    proc = subprocess.run(['docker', 'exec', EMQX_CONTAINER, 'emqx', 'ctl', 'clients', 'list'],
                          capture_output=True, text=True, timeout=15)
    # The pinned image exits non-zero on a successful listing, so the payload is
    # the only reliable success signal: no parsed client means no measurement.
    clients = parse_clients(proc.stdout)
    if not clients:
        raise RuntimeError('emqx_ctl_no_clients:rc=' + str(proc.returncode))
    return {
        'enqueued': sum(client['enqueued'] for client in clients),
        'inflight': sum(client['inflight'] for client in clients),
        'awaiting_rel': sum(client['awaiting_rel'] for client in clients),
        'clients': clients,
    }


def main():
    started = time.monotonic()
    snapshot = {'schema_version': SCHEMA_VERSION, 'errors': []}
    for key, root, name, table in (
            ('gateway', GATEWAY_ROOT, 'gateway.sqlite', 'pending'),
            ('simulator', SIMULATOR_ROOT, 'simulator.sqlite', 'outbox')):
        field = 'pending' if key == 'gateway' else 'outbox_pending'
        try:
            path = locate(root, name)
            snapshot[key] = {field: count_rows(path, table), 'database': str(path),
                             'database_age_seconds': round(time.time() - path.stat().st_mtime, 1)}
        except (OSError, sqlite3.Error, RuntimeError) as error:
            snapshot[key] = {field: None, 'database': None}
            snapshot['errors'].append(key + ':' + type(error).__name__ + ':' + str(error)[:120])
    try:
        snapshot['mqtt'] = read_emqx()
    except (OSError, subprocess.SubprocessError, RuntimeError) as error:
        snapshot['mqtt'] = {'enqueued': None, 'inflight': None, 'awaiting_rel': None, 'clients': []}
        snapshot['errors'].append('mqtt:' + type(error).__name__ + ':' + str(error)[:120])
    snapshot['observed_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    snapshot['seconds'] = round(time.monotonic() - started, 3)
    DASHBOARD.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=str(DASHBOARD), prefix='.queue-snapshot.')
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as stream:
            json.dump(snapshot, stream, ensure_ascii=False, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, OUTPUT)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise
    print(json.dumps({'output': str(OUTPUT), 'errors': snapshot['errors'],
                      'seconds': snapshot['seconds']}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
