"""Derive the reviewed overlays onto the parent source snapshot, then build each target.

Everything batch-specific comes from `spec.json` next to this file; the host identity
and the parent snapshot are verified before any file is touched.
"""
import copy, datetime, hashlib, importlib.util, json, pathlib, shutil, socket, sys, traceback
sys.dont_write_bytecode = True

RUN = pathlib.Path(__file__).resolve().parent
SPEC = json.loads((RUN / 'spec.json').read_text(encoding='utf-8'))
IDENTITY = json.loads((RUN / 'host-identity.json').read_text(encoding='utf-8'))
STORE = RUN / 'source-builds'
PARENT = pathlib.Path(SPEC['parent_source'])
TAGS = SPEC['tags']
REVISION = SPEC['revision']
NEW_FILE_MODE = SPEC.get('new_file_mode', 0o664)
NOTE = SPEC['note']
SOURCE_BUILD = '/opt/powersystem/stages/04-frontend/deploy/source-build.py'
STARTED = datetime.datetime.now(datetime.timezone.utc).isoformat()


def save(value):
    # Every phase overwrites the same status file, so the start time has to be carried
    # on each write: `measure.py` reads the final `built` document, not the first one.
    value.setdefault('started_at', STARTED)
    path = RUN / 'build-status.next.json'
    path.write_text(json.dumps(value, indent=2))
    path.replace(RUN / 'build-status.json')


def source_tree_check(manifest):
    """Compare the derived snapshot with the inventory of the claimed revision.

    The inventory is generated locally by `tree.py` (the host has no repository) and
    uploaded as `expected-tree.json`. Only paths that can reach the artifact block;
    everything else is recorded so the long-standing drift stays visible without
    freezing every frontend release.
    """
    inventory_path, guard_path = RUN / 'expected-tree.json', RUN / 'guards.py'
    assert inventory_path.is_file(), 'source_tree_inventory_missing'
    assert guard_path.is_file(), 'source_tree_guard_missing'
    inventory = json.loads(inventory_path.read_text(encoding='utf-8'))
    assert inventory.get('revision') == REVISION, 'source_tree_revision_mismatch'
    loader = importlib.util.spec_from_file_location('guards', guard_path)
    guards = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(guards)
    config = SPEC.get('source_tree') or {}
    must_match = list(config.get('must_match') or guards.default_must_match(SPEC['targets']))
    report = guards.classify(inventory['files'],
                             {path: value['sha256'] for path, value in manifest['files'].items()},
                             must_match, config.get('accepted_drift') or {})
    report.update(revision=REVISION, inventory='expected-tree.json',
                  must_match=must_match, summary=guards.describe(report))
    (RUN / 'source-tree-check.json').write_text(json.dumps(report, indent=2, ensure_ascii=False))
    return report


def main():
    assert socket.gethostname() == IDENTITY['hostname'], 'unexpected_host'
    assert hashlib.sha256(pathlib.Path('/etc/machine-id').read_bytes().strip()).hexdigest() == \
        IDENTITY['machine_id_sha256'], 'unexpected_machine'
    assert RUN.resolve() == RUN and RUN.stat().st_dev == IDENTITY['runtime_device'], 'unexpected_runtime'
    assert RUN.name == SPEC['release'], 'release_name_mismatch'
    loader = importlib.util.spec_from_file_location('sb', SOURCE_BUILD)
    sb = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(sb)

    overlays = json.loads((RUN / 'overlays.json').read_text(encoding='utf-8'))
    parent_info = sb.verify(PARENT)
    manifest = json.loads((PARENT / 'source-manifest.json').read_text(encoding='utf-8'))
    before = copy.deepcopy(manifest['files'])
    work = STORE / 'derive-staging'
    if work.exists():
        shutil.rmtree(work)
    save({'phase': 'preparing', 'parent': parent_info['sha256'], 'overlays': sorted(overlays),
          'started_at': datetime.datetime.now(datetime.timezone.utc).isoformat()})
    shutil.copytree(PARENT, work)
    changed = {}
    for relative, digest in sorted(overlays.items()):
        payload = (RUN / 'input' / relative).read_bytes()
        assert hashlib.sha256(payload).hexdigest() == digest, 'overlay_checksum_mismatch:' + relative
        target = work / relative
        previous = before.get(relative)
        if previous is None:
            # 新增文件：父快照里没有，必须同步补清单条目，否则 verify 的文件集校验不过。
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            manifest['files'][relative] = {'sha256': sb.sha(payload), 'mode': NEW_FILE_MODE}
            changed[relative] = {'before': None, 'after': sb.sha(payload)}
            continue
        assert target.is_file(), 'overlay_must_exist_here:' + relative
        previous_sha = previous['sha256']
        assert sb.sha(payload) != previous_sha, 'overlay_unchanged:' + relative
        target.write_bytes(payload)
        manifest['files'][relative]['sha256'] = sb.sha(payload)
        changed[relative] = {'before': previous_sha, 'after': sb.sha(payload)}
    manifest['revision'] = REVISION
    manifest['reviewed_overlays'] = sorted(set(manifest.get('reviewed_overlays', [])) | set(overlays))
    manifest['derivation'] = {'parent_source_sha256': parent_info['sha256'],
                              'changes': sorted(overlays), 'feature_revision': REVISION,
                              'note': NOTE}
    (work / 'source-manifest.json').write_text(json.dumps(manifest, indent=2))
    destination = STORE / 'contexts' / sb.digest(manifest)
    assert not destination.exists(), 'source_snapshot_already_exists'
    destination.parent.mkdir(parents=True, exist_ok=True)
    work.rename(destination)
    info = sb.verify(destination)
    derivation = {'parent': parent_info, 'source': info, 'changes': changed}
    (RUN / 'source-derivation.json').write_text(json.dumps(derivation, indent=2))

    save({'phase': 'source-tree', 'source': info, 'sources': derivation})
    report = source_tree_check(manifest)
    print(report['summary'], flush=True)
    if report['blocking']:
        raise RuntimeError('source_tree_drift: ' + ', '.join(
            '%s:%s' % (row['kind'], row['path']) for row in report['blocking'])
            + ' (fix it or declare it in spec.source_tree.accepted_drift;'
              ' see stages/04-frontend/deploy/owner-direct/README.md §来源核对与产物分块门禁)')
    tree_state = {'ok': report['ok'], 'counts': report['counts'],
                  'blocking': report['blocking'], 'accepted': report['accepted'],
                  'stale_acceptance': report['stale_acceptance'], 'summary': report['summary']}

    receipts = {}
    for service in sorted(TAGS):
        save({'phase': 'building', 'service': service, 'sources': derivation,
              'source_tree': tree_state})
        receipts[service] = sb.build(destination, service, TAGS[service], STORE)
    save({'phase': 'built', 'receipts': receipts, 'sources': derivation,
          'source_tree': tree_state,
          'completed_at': datetime.datetime.now(datetime.timezone.utc).isoformat()})


try:
    main()
except Exception:
    save({'phase': 'failed', 'error': traceback.format_exc()[-1500:]})
    raise
