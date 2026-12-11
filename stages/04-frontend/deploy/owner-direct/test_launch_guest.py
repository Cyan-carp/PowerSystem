"""Execute the generated guest code against a temporary tree.

`py_compile` and `compile()` only check syntax, which is how the `[payload, mode]`
unpacking bug reached production. These tests run the real generated code with a
temporary directory and fake socket/subprocess, so runtime failures surface here.
"""
import base64
import hashlib
import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[3]
sys.path.insert(0, str(HERE))
import launch

RELEASE = 'probe-20261209-r1'
PARENT = 'parent-20261209-r1'
OVERLAY = 'stages/04-frontend/public/demo/index.html'
WORKER = 'build-worker.py'


class FakeSocket:
    hostname = 'powersystem-prod'

    @staticmethod
    def gethostname():
        return FakeSocket.hostname


class FakeSubprocess:
    DEVNULL = -3
    started = None

    class Popen:
        def __init__(self, args, **kwargs):
            FakeSubprocess.started = args
            self.pid = 4242


def spec_of(**overrides):
    spec = {
        'release': RELEASE,
        'parent': PARENT,
        'parent_source': '/unused',
        'revision': '0' * 40,
        'note': 'probe',
        'overlays': [OVERLAY],
        'targets': ['frontend'],
        'tags': {'frontend': 'powersystem-frontend:probe'},
        'owner_request': {'request': '直接发布上线', 'reason': 'probe'},
    }
    spec.update(overrides)
    return spec


class GuestCase(unittest.TestCase):
    def setUp(self):
        FakeSocket.hostname = 'powersystem-prod'
        FakeSubprocess.started = None
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        (self.tmp / 'runtime').mkdir()
        (self.tmp / 'state').mkdir()
        machine = self.tmp / 'etc-machine-id'
        machine.write_bytes(b'probe-machine\n')
        self.identity = {'hostname': 'powersystem-prod',
                         'machine_id_sha256': hashlib.sha256(b'probe-machine').hexdigest(),
                         'runtime_device': 1}
        (self.tmp / 'state' / 'active.json').write_text(json.dumps({'release': PARENT}))
        self.addCleanup(lambda: __import__('shutil').rmtree(self.tmp, ignore_errors=True))

    def render(self, stage, spec):
        template = launch.BUILD_GUEST if stage == 'build' else launch.ACTIVATE_GUEST
        worker = (HERE / launch.WORKERS[stage]).read_bytes()
        aux = {'spec.json': base64.b64encode(json.dumps(spec).encode()).decode(),
               'host-identity.json': base64.b64encode(json.dumps(self.identity).encode()).decode()}
        code = (template
                .replace('__IDENTITY_CHECK__', launch.IDENTITY_CHECK)
                .replace('__IDENTITY__', json.dumps(self.identity))
                .replace('__NAME__', spec['release'])
                .replace('__PARENT__', spec['parent'])
                .replace('__FILES__', json.dumps(launch.overlays_of(spec) if stage == 'build' else {}))
                .replace('__AUX__', json.dumps({k: [v, 0o600] for k, v in aux.items()}))
                .replace('__WORKER__', base64.b64encode(worker).decode())
                .replace('__WORKER_SHA__', hashlib.sha256(worker).hexdigest()))
        # Point the hard-coded production paths at the temporary tree and swap the two
        # modules the guest imports for fakes, so nothing touches the real host.
        # Paths are emitted POSIX-style: a Windows backslash inside the generated
        # source would be read as an escape sequence.
        base = str(self.tmp).replace('\\', '/')
        code = (code
                .replace('/opt/powersystem/runtime/production-stack', base + '/state')
                .replace('/opt/powersystem/runtime/', base + '/runtime/')
                .replace('/etc/machine-id', base + '/etc-machine-id')
                .replace('import base64, hashlib, json, os, pathlib, shutil, socket, subprocess',
                         'import base64, hashlib, json, os, pathlib, shutil\n'
                         'socket = _FAKE_SOCKET\nsubprocess = _FAKE_SUBPROCESS')
                .replace('import base64, hashlib, json, pathlib, socket, subprocess',
                         'import base64, hashlib, json, pathlib\n'
                         'socket = _FAKE_SOCKET\nsubprocess = _FAKE_SUBPROCESS'))
        return code

    def run_guest(self, stage, spec=None):
        code = self.render(stage, spec or spec_of())
        scope = {'_FAKE_SOCKET': FakeSocket, '_FAKE_SUBPROCESS': FakeSubprocess}
        exec(compile(code, '<guest:' + stage + '>', 'exec'), scope)
        return scope

    @property
    def run_dir(self):
        return self.tmp / 'runtime' / RELEASE


class BuildGuestTests(GuestCase):
    def test_build_runs_and_writes_every_artifact(self):
        self.run_guest('build')
        payload = (ROOT / OVERLAY).read_bytes()
        uploaded = self.run_dir / 'input' / OVERLAY
        self.assertTrue(uploaded.is_file())
        self.assertEqual(hashlib.sha256(uploaded.read_bytes()).hexdigest(),
                         hashlib.sha256(payload).hexdigest())
        overlays = json.loads((self.run_dir / 'overlays.json').read_text())
        self.assertEqual(overlays, {OVERLAY: hashlib.sha256(payload).hexdigest()})
        for name in ('spec.json', 'host-identity.json'):
            self.assertTrue((self.run_dir / name).is_file(), name)
        worker = self.run_dir / WORKER
        self.assertEqual(hashlib.sha256(worker.read_bytes()).hexdigest(),
                         hashlib.sha256((HERE / WORKER).read_bytes()).hexdigest())
        self.assertEqual(FakeSubprocess.started, ['python3', '-B', str(worker)])

    def test_build_rejects_wrong_host(self):
        FakeSocket.hostname = 'somewhere-else'
        with self.assertRaises(AssertionError):
            self.run_guest('build')

    def test_build_rejects_changed_baseline(self):
        (self.tmp / 'state' / 'active.json').write_text(json.dumps({'release': 'other-r1'}))
        with self.assertRaises(AssertionError):
            self.run_guest('build')

    def test_build_rejects_pending_transaction(self):
        (self.tmp / 'state' / 'pending.json').write_text('{}')
        with self.assertRaises(AssertionError):
            self.run_guest('build')

    def test_build_refuses_a_run_still_in_flight(self):
        self.run_dir.mkdir(parents=True)
        (self.run_dir / 'build-status.json').write_text(json.dumps({'phase': 'building'}))
        with self.assertRaises(AssertionError):
            self.run_guest('build')

    def test_build_clears_a_failed_previous_attempt(self):
        self.run_dir.mkdir(parents=True)
        stale = self.run_dir / 'stale-marker'
        stale.write_text('left behind')
        (self.run_dir / 'build-status.json').write_text(json.dumps({'phase': 'failed'}))
        self.run_guest('build')
        self.assertFalse(stale.exists())
        self.assertTrue((self.run_dir / WORKER).is_file())

    def test_build_clears_an_interrupted_attempt_without_status(self):
        self.run_dir.mkdir(parents=True)
        stale = self.run_dir / 'stale-marker'
        stale.write_text('worker never started')
        self.run_guest('build')
        self.assertFalse(stale.exists())


class ActivateGuestTests(GuestCase):
    def setUp(self):
        super().setUp()
        self.run_dir.mkdir(parents=True)

    def test_activate_runs_and_writes_aux_and_worker(self):
        self.run_guest('activate')
        for name in ('spec.json', 'host-identity.json'):
            self.assertTrue((self.run_dir / name).is_file(), name)
        worker = self.run_dir / 'activate-worker.py'
        self.assertEqual(hashlib.sha256(worker.read_bytes()).hexdigest(),
                         hashlib.sha256((HERE / 'activate-worker.py').read_bytes()).hexdigest())
        self.assertEqual(FakeSubprocess.started, ['python3', '-B', str(worker)])

    def test_activate_requires_an_existing_run_directory(self):
        __import__('shutil').rmtree(self.run_dir)
        with self.assertRaises(AssertionError):
            self.run_guest('activate')

    def test_activate_archives_a_failed_attempt_then_starts(self):
        (self.run_dir / 'activation-status.json').write_text(json.dumps({'phase': 'failed'}))
        self.run_guest('activate')
        self.assertTrue((self.run_dir / 'activation-status.json.failed-attempt').is_file())
        self.assertFalse((self.run_dir / 'activation-status.json').exists())

    def test_activate_refuses_to_start_twice(self):
        (self.run_dir / 'activation-status.json').write_text(json.dumps({'phase': 'replacing'}))
        with self.assertRaises(AssertionError):
            self.run_guest('activate')


class UnpackingRegressionTests(GuestCase):
    """The exact shape that reached production: aux values are [payload, mode] pairs."""

    def test_aux_pairs_unpack_without_error(self):
        aux = {'a': ['cGF5bG9hZA==', 0o600], 'b': ['e30=', 0o600]}
        unpacked = {name: (payload, mode) for name, (payload, mode) in aux.items()}
        self.assertEqual(unpacked['a'], ('cGF5bG9hZA==', 0o600))

    def test_rendered_code_uses_pair_unpacking(self):
        code = self.render('build', spec_of())
        self.assertIn('for name, (payload, mode) in', code)
        self.assertNotIn('for name, payload, mode in', code)


if __name__ == '__main__':
    unittest.main()
