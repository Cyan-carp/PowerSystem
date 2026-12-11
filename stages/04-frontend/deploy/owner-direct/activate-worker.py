"""Owner-authorized release transaction: freeze, replace, verify, switch the pointer, re-bind capacity.

Everything batch-specific comes from `spec.json` next to this file. `timers` and
`capacity_configs` are optional: when empty, no systemd unit is touched and no
capacity binding is rewritten, which is what a pure frontend batch wants.
"""
import copy, fcntl, hashlib, importlib.util, json, os, pathlib, shutil, socket, subprocess, sys, time
sys.dont_write_bytecode = True
os.umask(0o077)

RUN = pathlib.Path(__file__).resolve().parent
SPEC = json.loads((RUN / 'spec.json').read_text(encoding='utf-8'))
IDENTITY = json.loads((RUN / 'host-identity.json').read_text(encoding='utf-8'))
root = pathlib.Path('/opt/powersystem/runtime/production-stack')
name = RUN.name
parent = SPEC['parent']
targets = SPEC['targets']
timers = SPEC.get('timers') or []
configs = [pathlib.Path(p) for p in (SPEC.get('capacity_configs') or [])]
CONTROLLER = '/opt/powersystem/stages/04-frontend/deploy/production-stack.py'
SOURCE_BUILD = '/opt/powersystem/stages/04-frontend/deploy/source-build.py'

assert socket.gethostname() == IDENTITY['hostname'], 'unexpected_host'
assert hashlib.sha256(pathlib.Path('/etc/machine-id').read_bytes().strip()).hexdigest() == \
    IDENTITY['machine_id_sha256'], 'unexpected_machine'
assert RUN.resolve() == RUN and RUN.stat().st_dev == IDENTITY['runtime_device'], 'unexpected_runtime'
assert name == SPEC['release'], 'release_name_mismatch'


def module(alias, path):
    loader = importlib.util.spec_from_file_location(alias, path)
    obj = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(obj)
    return obj


ps = module('ps', CONTROLLER)
sb = module('sb', SOURCE_BUILD)
status = {'phase': 'preparing', 'release': name, 'started_at': ps.now(), 'services': targets}


def save():
    ps.write(RUN / 'activation-status.json', status)


def call(args, timeout=180):
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    assert p.returncode == 0, 'command_failed:' + args[0] + ':' + str(p.returncode) + ':' + p.stderr[-200:]
    return p.stdout


def invariant(row):
    return {'environment': sorted(row['Config']['Env']),
            'mounts': sorted((v['Destination'], v['Source'], v['RW']) for v in row['Mounts']),
            'ports': row['HostConfig']['PortBindings'], 'restart': row['HostConfig']['RestartPolicy'],
            'readonly': row['HostConfig']['ReadonlyRootfs'], 'security': row['HostConfig']['SecurityOpt'],
            'logging': row['HostConfig']['LogConfig'], 'command': row['Config']['Cmd'],
            'entrypoint': row['Config']['Entrypoint'], 'user': row['Config']['User']}


def healthy(service, image):
    deadline = time.monotonic() + 300
    identity = None
    while time.monotonic() < deadline:
        row = json.loads(call(['docker', 'inspect', 'powersystem-stage4-' + service + '-1']))[0]
        assert row['Image'] == image and row['RestartCount'] == 0 and not row['State']['OOMKilled'], \
            'instance_unstable:' + service
        identity = identity or row['Id']
        assert identity == row['Id'], 'instance_replaced_twice:' + service
        health = row['State'].get('Health', {}).get('Status')
        status['current'] = {'service': service, 'health': health, 'id': identity}
        save()
        if row['State']['Running'] and health == 'healthy':
            return row
        assert row['State']['Status'] not in ('dead', 'exited'), 'instance_exited:' + service
        time.sleep(3)
    raise RuntimeError('startup_timeout:' + service)


save()
try:
    with (root / 'deployment.lock').open('a') as lock, (root / 'backup.lock').open('a') as backup_lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(backup_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pointer = ps.read(root / 'active.json')
        assert pointer['release'] == parent and not (root / 'pending.json').exists(), 'baseline_changed'
        active_sha = ps.sha(root / 'active.json')
        previous, old = ps.active()
        assert previous == root / 'releases' / parent, 'parent_release_mismatch'
        assert old['release'] == parent, 'parent_manifest_mismatch'
        built = ps.read(RUN / 'build-status.json')
        assert built['phase'] == 'built' and sorted(built['receipts']) == sorted(targets), 'build_not_ready'
        tree_state = built.get('source_tree') or {}
        assert tree_state.get('ok') is True, 'source_tree_unverified'
        before_rows = ps.inspect()
        before = ps.states(before_rows)
        assert {s: r['Image'] for s, r in before_rows.items()} == old['images'], 'baseline_images_changed'
        old_config = json.loads(call(ps.compose(previous) + ['config', '--format', 'json']))
        images = dict(old['images'])
        sources = []
        for service in targets:
            image = built['receipts'][service]['image']
            meta = json.loads(call(['docker', 'image', 'inspect', image]))[0]
            sources.append(sb.verify_receipt(image, service, str(RUN / 'source-builds'), meta))
            images[service] = image
        # Same gate the controller applies in prepare(), reused rather than restated:
        # a candidate may not drop a logical chunk that the serving image still ships.
        # Runs before drain() so a bad candidate never pauses tasks.
        assets = None
        if 'frontend' in targets:
            baseline = before_rows['frontend']['Image']
            missing = ps.missing_chunks(images['frontend'], baseline)
            allowed = bool(SPEC.get('allow_asset_shrink'))
            assets = {'checked_against': baseline, 'missing': missing, 'allowed': allowed,
                      'gate_executed': True}
            status['assets'] = assets
            save()
            assert not missing or allowed, 'frontend_assets_missing:' + ','.join(missing)
        ps.drain()
        originals = {s: invariant(before_rows[s]) for s in targets}
        references = []
        for path in configs:
            config = ps.read(path)
            assert config['active_sha256'] == active_sha, 'capacity_binding_stale:' + str(path)
            if config.get('api_image') is not None:
                assert config['api_image'] == before_rows['api']['Image'], 'capacity_api_image_stale'
            references.append({'path': str(path), 'before': config, 'sha256': ps.sha(path)})
        for timer in timers:
            assert call(['systemctl', 'is-active', timer]).strip() == 'active', 'timer_not_active:' + timer
        candidate = root / 'releases' / name
        assert not candidate.exists(), 'candidate_exists'
        (candidate / 'private').mkdir(parents=True, mode=0o700)
        candidate.chmod(0o700)
        frozen = ps.read(previous / 'private/compose.json')
        for service in targets:
            frozen['services'][service]['image'] = images[service]
        ps.write(candidate / 'private/compose.json', frozen)
        args = [x.replace(str(previous), str(candidate)) if isinstance(x, str) else x
                for x in ps.read(previous / 'private/origin-args.json')]
        ps.write(candidate / 'private/origin-args.json', args)
        for artifact in ['gate.py', 'registry-helper.py']:
            shutil.copyfile(previous / artifact, candidate / artifact)
            (candidate / artifact).chmod(0o600)
        ps.write(candidate / 'owner-request.json', {
            'request': SPEC['owner_request']['request'], 'scope': targets,
            'reason': SPEC['owner_request']['reason'],
            'gate_executed': False, 'tests_executed': False, 'new_backup_created': False,
            'policy': 'repository owner-direct release policy',
            'preserve_capacity_policies': True,
            'capacity_binding_refresh': bool(configs),
            'capacity_api_image_refresh': 'api' in targets})
        manifest = copy.deepcopy(old)
        manifest.pop('reset_execution', None)
        manifest.pop('private_reference_repair', None)
        mutables = dict(manifest.get('private_references') or {})
        # 父批 manifest 可能冻结了主机每分钟刷新的采样快照；控制器已排除这类路径，
        # 生产控制器上线该修复后本段不再必要。
        stale_dashboard = sorted(p for p in mutables
                                 if p.endswith('/dashboard/disk-breakdown.json')
                                 or p.endswith('/dashboard/queue-snapshot.json'))
        for path in stale_dashboard:
            mutables.pop(path)
        manifest['private_references'] = mutables
        if stale_dashboard:
            manifest['private_reference_repair'] = {
                'removed': stale_dashboard, 'parent_release': parent,
                'reason': 'host sampling snapshots refresh every minute and cannot be frozen references'}
        manifest.update(release=name, parent=parent, created_at=ps.now(), services=sorted(targets),
                        images=images, before=before, source_builds=sources,
                        controller_sha256=ps.sha(CONTROLLER),
                        backup_tier='owner-direct',
                        capacity_inheritance=SPEC.get(
                            'capacity_inheritance',
                            {'logging': 'json-file 20m x 5', 'policy_changed': False}))
        manifest['files'] = {f: ps.sha(candidate / f) for f in
                             ['private/compose.json', 'private/origin-args.json', 'gate.py',
                              'registry-helper.py', 'owner-request.json']}
        ps.write(candidate / 'manifest.json', manifest)
        ps.immutable(candidate)
        expanded = json.loads(call(ps.compose(candidate) + ['config', '--format', 'json']))
        expected = copy.deepcopy(old_config)
        for service in targets:
            expected['services'][service]['image'] = images[service]
        assert expanded == expected, 'configuration_changed_beyond_declared_scope'
        status.update(phase='prepared', manifest_sha256=ps.digest(manifest),
                      images={s: images[s] for s in targets})
        save()
        ps.write(RUN / 'capacity-bindings-before.json', references)
        for timer in timers:
            call(['systemctl', 'stop', timer])
        deadline = time.monotonic() + 110
        while any(call(['systemctl', 'show', t.replace('.timer', '.service'), '-p', 'ActiveState', '--value']).strip()
                  in ('activating', 'active', 'deactivating') for t in timers):
            assert time.monotonic() < deadline, 'capacity_worker_did_not_finish'
            time.sleep(2)
        transaction = {'previous': parent, 'candidate': name, 'services': targets, 'before': before,
                       'started_at': ps.now(), 'kind': 'owner_direct_release',
                       'gate_executed': False, 'tests_executed': False, 'new_backup_created': False}
        ps.write(root / 'pending.json', transaction)
        for service in targets:
            status.update(phase='replacing', service=service)
            save()
            with (RUN / (service + '-activation.log')).open('w') as log:
                p = subprocess.run(ps.compose(candidate) + ['up', '-d', '--no-deps', '--no-build',
                                                            '--pull', 'never', service],
                                   stdout=log, stderr=log, timeout=300)
                assert p.returncode == 0, 'compose_failed:' + service
            row = healthy(service, images[service])
            assert invariant(row) == originals[service], 'runtime_configuration_changed:' + service
        status['phase'] = 'refreshing_registry'
        save()
        ps.refresh_registry(candidate, manifest['origin_environment'])
        final_rows = ps.inspect()
        final = ps.states(final_rows)
        assert set(final) == set(before), 'service_set_changed'
        for service in before:
            if service in targets:
                continue
            keys = ['id', 'image', 'restarts'] if service == 'ops-executor' else list(before[service])
            assert all(final[service][k] == before[service][k] for k in keys), \
                'unrelated_service_changed:' + service
        assert {s: r['Image'] for s, r in final_rows.items()} == images, 'final_images_mismatch'
        assert ps.read(root / 'active.json') == pointer, 'pointer_moved_during_release'
        # 可回退性原本每次出事才现算：写脚本加载本模块，对最近几批逐个跑 immutable()。
        # 记进回执后，答案随发布一起落地，不必再在故障时刻造工具。
        rollback = []
        for path in sorted((root / 'releases').glob('*'),
                           key=lambda item: item.stat().st_mtime, reverse=True)[:5]:
            notes = {}
            row = {'release': path.name}
            try:
                ps.immutable(path, notes)
                row['rollbackable'] = True
            except Exception as error:
                row['rollbackable'] = False
                row['reason'] = type(error).__name__ + ':' + str(error)[:120]
            if notes.get('pruned_images'):
                row['pruned_images'] = notes['pruned_images']
            rollback.append(row)
        status['rollback'] = rollback
        save()

        acceptance = {'kind': 'owner_explicit_acceptance_without_gates', 'profile': 'manual', 'passed': True,
                      'manifest_sha256': ps.digest(manifest), 'states': final, 'accepted_at': ps.now(),
                      'services': targets, 'gate_executed': False, 'gate_passed': None, 'tests_executed': False,
                      'new_backup_created': False, 'functional_acceptance': False, 'previous': parent,
                      'executor_registry_reloaded': True, 'CAP_full_acceptance_unchanged': True,
                      'asset_gate': assets, 'source_tree': tree_state, 'rollback': rollback}
        gate = 'owner-acceptance-without-gates.json'
        ps.write(candidate / gate, acceptance)
        ps.set_active(candidate, gate, pointer.get('backup_baseline'))
        active_now = ps.sha(root / 'active.json')
        refreshed = []
        for reference in references:
            path = pathlib.Path(reference['path'])
            assert ps.sha(path) == reference['sha256'], 'capacity_config_changed:' + str(path)
            updated = copy.deepcopy(reference['before'])
            updated['active_sha256'] = active_now
            changed_fields = ['active_sha256']
            if 'api' in targets and updated.get('api_image') is not None:
                updated['api_image'] = images['api']
                changed_fields.append('api_image')
            ps.write(path, updated)
            refreshed.append({'path': str(reference['path']), 'before_sha256': reference['sha256'],
                              'after_sha256': ps.sha(path), 'changed_fields': sorted(changed_fields)})
        ps.write(RUN / 'capacity-bindings-refreshed.json', refreshed)
        transaction.update(completed_at=ps.now(), outcome='owner_accepted', manifest_sha256=ps.digest(manifest))
        ps.write(candidate / 'completed-transaction.json', transaction)
        (root / 'pending.json').replace(RUN / 'completed-pending.json')
        for timer in timers:
            call(['systemctl', 'start', timer])
        if stale_dashboard:
            ps.write(RUN / 'ledger-repair.json', {'parent': parent, 'removed': stale_dashboard,
                                                  'at': ps.now(), 'active_sha256': active_now})
        status.update(phase='accepted', finished_at=ps.now(), active=ps.read(root / 'active.json'),
                      pending=False, unchanged_container_ids=len(before) - len(targets),
                      executor_restarted_for_registry=True, capacity_bindings=refreshed,
                      timers={t: call(['systemctl', 'is-active', t]).strip() for t in timers})
        save()
        print(json.dumps(status, ensure_ascii=False))
except Exception as error:
    status.update(phase='failed', error=type(error).__name__ + ':' + str(error), failed_at=ps.now())
    save()
    raise
