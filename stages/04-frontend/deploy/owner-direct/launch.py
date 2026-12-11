"""Upload the batch spec plus one worker to the production host and start it detached.

`build` creates the run directory, uploads the reviewed overlays and starts the build
worker. `activate` requires that directory to already exist and starts the release
transaction. Both verify the host identity, the worker checksum and the active pointer
before anything runs, so a stale batch fails here instead of halfway through a release.
"""
import argparse
import base64
import hashlib
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[3]
sys.path.insert(0, str(HERE))
import tree
from remote import remote

WORKERS = {'build': 'build-worker.py', 'activate': 'activate-worker.py'}
REQUIRED = ('release', 'parent', 'targets')

IDENTITY_CHECK = """
assert socket.gethostname() == __IDENTITY__['hostname'], 'unexpected_host'
assert hashlib.sha256(pathlib.Path('/etc/machine-id').read_bytes().strip()).hexdigest() == \\
    __IDENTITY__['machine_id_sha256'], 'unexpected_machine'
"""

BUILD_GUEST = """
import base64, hashlib, json, os, pathlib, shutil, socket, subprocess
__IDENTITY_CHECK__
state = pathlib.Path('/opt/powersystem/runtime/production-stack')
assert json.loads((state/'active.json').read_text())['release'] == '__PARENT__', 'baseline_changed'
assert not (state/'pending.json').exists(), 'pending_transaction'
run = pathlib.Path('/opt/powersystem/runtime/__NAME__')
if os.path.lexists(run):
    previous = run/'build-status.json'
    # 只有仍在途的构建才拒绝；failed 或启动前就中断的残留可以清掉重来。
    assert not previous.is_file() or json.loads(previous.read_text()).get('phase') == 'failed', 'build_in_flight'
    shutil.rmtree(run)
run.mkdir(mode=0o700)
overlays = {}
for relative, item in __FILES__.items():
    path = run/'input'/relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(base64.b64decode(item['payload']))
    path.chmod(0o644)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert digest == item['sha256'], 'overlay_upload_mismatch:' + relative
    overlays[relative] = digest
(run/'overlays.json').write_text(json.dumps(overlays, indent=2))
for name, (payload, mode) in __AUX__.items():
    path = run/name
    path.write_bytes(base64.b64decode(payload))
    path.chmod(mode)
worker = run/'build-worker.py'
worker.write_bytes(base64.b64decode('__WORKER__'))
worker.chmod(0o600)
assert hashlib.sha256(worker.read_bytes()).hexdigest() == '__WORKER_SHA__', 'worker_checksum_mismatch'
with (run/'build.log').open('w') as log:
    proc = subprocess.Popen(['python3', '-B', str(worker)], stdin=subprocess.DEVNULL,
                            stdout=log, stderr=log, start_new_session=True)
print(json.dumps({'pid': proc.pid, 'overlays': overlays, 'worker_sha256': '__WORKER_SHA__'}))
"""

ACTIVATE_GUEST = """
import base64, hashlib, json, pathlib, socket, subprocess
__IDENTITY_CHECK__
run = pathlib.Path('/opt/powersystem/runtime/__NAME__')
assert run.is_dir(), 'run_directory_missing'
for name, (payload, mode) in __AUX__.items():
    path = run/name
    path.write_bytes(base64.b64decode(payload))
    path.chmod(mode)
worker = run/'activate-worker.py'
worker.write_bytes(base64.b64decode('__WORKER__'))
worker.chmod(0o600)
assert hashlib.sha256(worker.read_bytes()).hexdigest() == '__WORKER_SHA__', 'worker_checksum_mismatch'
state = run/'activation-status.json'
if state.is_file() and json.loads(state.read_text()).get('phase') == 'failed':
    state.replace(run/'activation-status.json.failed-attempt')
assert not state.exists(), 'activation_already_started'
with (run/'activate.log').open('w') as log:
    proc = subprocess.Popen(['python3', '-B', str(worker)], stdin=subprocess.DEVNULL,
                            stdout=log, stderr=log, start_new_session=True)
print(json.dumps({'pid': proc.pid, 'worker_sha256': '__WORKER_SHA__'}))
"""


def load(spec_path):
    spec = json.loads(pathlib.Path(spec_path).read_text(encoding='utf-8'))
    for key in REQUIRED:
        if not spec.get(key):
            raise SystemExit('spec_missing:' + key)
    return spec


def overlays_of(spec):
    files = {}
    normalized = []
    for relative in spec.get('overlays') or []:
        data = (ROOT / relative).read_bytes()
        # 规范要求文本增量统一 LF；仓库工作区在 core.autocrlf=true 下可能是 CRLF，
        # 直接上传会让服务器端构建与仓库快照逐字节不一致。
        if b'\r\n' in data:
            data = data.replace(b'\r\n', b'\n')
            normalized.append(relative)
        files[relative] = {'payload': base64.b64encode(data).decode(),
                           'sha256': hashlib.sha256(data).hexdigest()}
    if normalized:
        print('normalized_to_lf:', json.dumps(normalized, ensure_ascii=False))
    return files


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('stage', choices=sorted(WORKERS))
    parser.add_argument('spec')
    args = parser.parse_args()

    spec_path = pathlib.Path(args.spec).resolve()
    spec = load(spec_path)
    worker = (HERE / WORKERS[args.stage]).read_bytes()
    identity = json.loads((HERE / 'host-identity.json').read_text(encoding='utf-8'))
    aux = {'spec.json': (spec_path.read_bytes(), 0o600),
           'host-identity.json': ((HERE / 'host-identity.json').read_bytes(), 0o600)}
    if args.stage == 'build':
        # The host has no git repository, so the inventory of the claimed revision has
        # to be prepared here and travel with the batch. Cached per revision in the
        # batch directory so re-running a build does not regenerate it.
        aux['expected-tree.json'] = (tree.for_spec(spec_path, ROOT), 0o600)
        aux['guards.py'] = ((HERE / 'guards.py').read_bytes(), 0o600)

    template = BUILD_GUEST if args.stage == 'build' else ACTIVATE_GUEST
    code = (template
            .replace('__IDENTITY_CHECK__', IDENTITY_CHECK)
            .replace('__IDENTITY__', json.dumps(identity))
            .replace('__NAME__', spec['release'])
            .replace('__PARENT__', spec['parent'])
            .replace('__FILES__', json.dumps(overlays_of(spec) if args.stage == 'build' else {}))
            .replace('__AUX__', json.dumps({name: [base64.b64encode(payload).decode(), mode]
                                            for name, (payload, mode) in aux.items()}))
            .replace('__WORKER__', base64.b64encode(worker).decode())
            .replace('__WORKER_SHA__', hashlib.sha256(worker).hexdigest()))

    reply = remote(code)
    (spec_path.parent / ('launch-' + args.stage + '.json')).write_text(reply, encoding='utf-8')
    print(reply)


if __name__ == '__main__':
    main()
