"""Poll one worker's status file on the production host until it reaches a terminal phase.

Prints one line per phase change so a long build or release stays readable, and writes
the final status next to the spec for the batch record.
"""
import argparse
import json
import pathlib
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from remote import remote

STAGES = {
    'build': {'file': 'build-status.json', 'log': 'build.log',
              'terminal': ('built', 'failed'), 'interval': 10},
    'activate': {'file': 'activation-status.json', 'log': 'activate.log',
                 'terminal': ('accepted', 'failed'), 'interval': 8},
}

PROBE = """
import json, pathlib
run = pathlib.Path('/opt/powersystem/runtime/__NAME__')
state = run/'__FILE__'
log = run/'__LOG__'
print(json.dumps({'status': json.loads(state.read_text()) if state.is_file() else {},
                  'log': log.read_text()[-700:] if log.is_file() else ''}))
"""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('stage', choices=sorted(STAGES))
    parser.add_argument('spec')
    parser.add_argument('timeout', nargs='?', type=int, default=None)
    args = parser.parse_args()

    config = STAGES[args.stage]
    spec_path = pathlib.Path(args.spec).resolve()
    spec = json.loads(spec_path.read_text(encoding='utf-8'))
    code = (PROBE.replace('__NAME__', spec['release'])
            .replace('__FILE__', config['file'])
            .replace('__LOG__', config['log']))
    deadline = time.monotonic() + (args.timeout or (1200 if args.stage == 'build' else 900))

    last = None
    while time.monotonic() < deadline:
        try:
            state = json.loads(remote(code) or '{}')
            status = state.get('status', {})
        except Exception as error:
            print('probe_error', type(error).__name__, str(error)[:120])
            time.sleep(config['interval'])
            continue
        phase = (status.get('phase'), status.get('service') or status.get('current', {}).get('service'))
        if phase != last:
            line = {'phase': phase[0], 'service': phase[1], 'images': status.get('images'),
                    'error': (status.get('error') or '')[:400]}
            if phase[0] == 'failed':
                line['log_tail'] = (state.get('log') or '')[-300:]
            print(json.dumps(line, ensure_ascii=False))
            last = phase
        if phase[0] in config['terminal']:
            (spec_path.parent / config['file']).write_text(
                json.dumps(status, indent=2, ensure_ascii=False), encoding='utf-8')
            print('final', phase[0])
            raise SystemExit(0 if phase[0] == config['terminal'][0] else 1)
        time.sleep(config['interval'])
    print('timeout')
    raise SystemExit(2)


if __name__ == '__main__':
    main()
