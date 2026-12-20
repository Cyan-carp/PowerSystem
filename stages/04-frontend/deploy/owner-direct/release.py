"""One command for an owner-direct release: derive the spec, run the transaction, bring the receipts back.

What it removes is typing, never a gate. The spec it writes is the same `batch.json`
the manual path expects, and every derived value can be overridden by writing your own
file first (`up` fills only what is missing) or by passing a flag.

    python release.py up    --name drawer-scope-20261210-r1 --note "..." [--request "..."]
    python release.py show  artifacts/<batch>/batch.json
    python release.py pull  artifacts/<batch>/batch.json

`up` is resumable: a batch that already built or already activated skips those stages,
so a failed run is finished by running the same command again.
"""
import argparse
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[3]
sys.path.insert(0, str(HERE))
from remote import remote

PY = sys.executable
TERMINAL = {'build': 'built', 'activate': 'accepted'}

# Only single-stage batches are inferred. A batch that touches two stages needs a
# human decision about ordering and about what the controller will freeze, so it
# stops here instead of guessing.
STAGE_OF_TARGET = {
    'frontend': 'stages/04-frontend',
    'api': 'stages/02-backend',
}
IMAGE_OF_TARGET = {
    'frontend': 'powersystem-frontend',
    'api': 'powersystem-api',
}


def git(*args):
    p = subprocess.run(['git', '-c', 'core.quotePath=false', *args], cwd=ROOT,
                       capture_output=True, text=True, encoding='utf-8')
    if p.returncode:
        raise SystemExit('git_failed: ' + ' '.join(args) + '\n' + p.stderr.strip())
    return p.stdout.strip()


def read_json(path):
    return json.loads(pathlib.Path(path).read_text(encoding='utf-8'))


def write_json(path, value):
    pathlib.Path(path).write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n',
                                  encoding='utf-8', newline='\n')


def active_release():
    code = ("import json, pathlib\n"
            "print(json.dumps(json.loads(pathlib.Path('/opt/powersystem/runtime/production-stack"
            "/active.json').read_text())['release']))\n")
    return json.loads(remote(code))


def parent_facts(parent):
    """Parent source path and revision, from the parent batch record."""
    local = ROOT / 'artifacts' / parent / 'build-status.json'
    if local.is_file():
        status = read_json(local)
        source = status.get('sources', {}).get('source', {})
        if source.get('source') and source.get('revision'):
            return source['source'], source['revision']
    code = ("import json, pathlib\n"
            "p = pathlib.Path('/opt/powersystem/runtime/__P__/build-status.json')\n"
            "s = json.loads(p.read_text())['sources']['source']\n"
            "print(json.dumps({'source': s['source'], 'revision': s['revision']}))\n")
    reply = json.loads(remote(code.replace('__P__', parent)))
    return reply['source'], reply['revision']


def spec_path_for(name):
    return ROOT / 'artifacts' / name / 'batch.json'


def derive(name, note, request, reason, targets=None):
    parent = active_release()
    parent_source, parent_revision = parent_facts(parent)
    revision = git('rev-parse', 'HEAD')
    if revision == parent_revision:
        raise SystemExit('nothing_to_release: HEAD 与父批来源同一提交 ' + revision[:8])

    changed = [p for p in git('diff', '--name-only', parent_revision + '..' + revision).splitlines() if p]
    if not targets:
        stages_touched = sorted({p.split('/')[1] for p in changed if p.startswith('stages/')
                                and len(p.split('/')) > 1})
        inferred = [t for t, s in STAGE_OF_TARGET.items()
                    if pathlib.Path(s).name in stages_touched]
        if len(inferred) != 1 or len(stages_touched) != 1:
            raise SystemExit('targets_ambiguous: 改动涉及 ' + ', '.join(stages_touched or ['-'])
                             + '；请显式给 --targets 并在 batch.json 里写全')
        targets = inferred

    overlays, skipped = [], []
    for path in changed:
        if not any(path.startswith(STAGE_OF_TARGET[t] + '/') for t in targets):
            continue
        if (ROOT / path).is_file():
            overlays.append(path)
        else:
            skipped.append(path)
    if not overlays:
        raise SystemExit('no_overlays: 目标阶段没有已提交的文件改动')

    parent_spec = spec_path_for(parent)
    inherit = read_json(parent_spec) if parent_spec.is_file() else {}
    spec = {
        'release': name,
        'parent': parent,
        'parent_source': parent_source,
        'revision': revision,
        'note': note,
        'new_file_mode': inherit.get('new_file_mode', 420),
        'overlays': overlays,
        'targets': targets,
        'tags': {t: IMAGE_OF_TARGET[t] + ':' + name for t in targets},
        'owner_request': {'request': request, 'reason': reason},
    }
    for key in ('capacity_inheritance', 'timers', 'capacity_configs', 'source_tree'):
        if key in inherit:
            spec[key] = inherit[key]
    return spec, skipped


def stage_phase(spec_path, stage):
    status = spec_path.parent / ('build-status.json' if stage == 'build' else 'activation-status.json')
    if not status.is_file():
        return None
    return read_json(status).get('phase')


def run(args, label, spec_path):
    print('--- ' + label, flush=True)
    p = subprocess.run([PY, str(HERE / args[0]), *args[1:]], cwd=ROOT)
    if p.returncode:
        raise SystemExit(label + ' 未通过；状态与日志在 ' + str(spec_path.parent)
                         + '，修好后重跑同一命令（已完成的阶段会跳过）')


def public_check(spec):
    """Read the public entry and confirm it serves this revision with no missing chunk.

    Non-blocking on purpose: the host-side gate already passed, so a difference here
    means DNS/CDN/cache, not a bad candidate. It is printed as a number you can read
    instead of a check you have to perform.
    """
    import urllib.request

    base = 'https://www.cyancarp.cn'

    def get(path):
        with urllib.request.urlopen(base + path, timeout=10) as response:
            return response.read()

    try:
        version = json.loads(get('/version.json'))
        html = get('/').decode('utf-8', 'replace')
    except Exception as error:
        print('public   读取失败：' + type(error).__name__ + '（不影响发布结果）', flush=True)
        return

    want = spec['revision']
    served = str(version.get('revision', ''))
    refs = sorted(set(re.findall(r'assets/[A-Za-z0-9._-]+\.(?:js|css)', html)))
    # Vite 把视图分块写成 `import("./page-cache-BltxSiUE.js")`，只出现在入口 JS 里，
    # 所以要先读入口、再照它引用过的名字逐个探活，否则只测到 HTML 直接引的那几个。
    chunks = set(refs)
    for ref in [r for r in refs if r.endswith('.js')]:
        try:
            body = get('/' + ref).decode('utf-8', 'replace')
        except Exception:
            continue
        chunks.update('assets/' + n.split('/')[-1]
                      for n in re.findall(r'\./([A-Za-z0-9._/-]+\.js)', body))
    missing = []
    for ref in sorted(chunks):
        try:
            get('/' + ref)
        except Exception:
            missing.append(ref)
    print('public   version=' + ('ok' if served.startswith(want[:12]) else 'mismatch:' + served[:12])
          + ' chunks=' + str(len(chunks) - len(missing)) + '/' + str(len(chunks)) + '（入口可达）'
          + (' 缺:' + ','.join(missing) if missing else ''), flush=True)


def dirty_in(targets):
    """Uncommitted changes inside the target stage would be silently left behind.

    The overlays come from committed history, so a file edited but not committed never
    travels. Publishing with one in the tree looks successful and ships the old bytes.
    """
    prefixes = tuple(STAGE_OF_TARGET[t] + '/' for t in targets)
    lines = git('status', '--porcelain', '--untracked-files=no').splitlines()
    return [line[3:] for line in lines if line.strip() and line[3:].startswith(prefixes)]


def relay_rev_check(spec):
    """Desktop relay watch.py only reconnects when its REV equals /version.json.

    A frontend release changes that revision. Update both watch.py copies first;
    a stale REV makes the relay refuse safely, but the omission is easy to miss.
    """
    if 'frontend' not in spec.get('targets', []):
        return
    source = ROOT / 'tools' / 'relay-watch' / 'watch.py'
    if not source.is_file():
        return
    paths = [source]
    local = os.environ.get('LOCALAPPDATA')
    if local:
        installed = pathlib.Path(local) / 'PowerSystem' / 'relay-watch' / 'watch.py'
        if installed.is_file():
            paths.append(installed)
    want = spec['revision']
    stale = []
    for path in paths:
        text = path.read_text(encoding='utf-8')
        found = re.search(r"^REV = '([0-9a-f]{40})'$", text, re.M)
        value = found.group(1) if found else None
        if value != want:
            stale.append(str(path) + '=' + (value[:12] if value else '未找到'))
    if stale:
        raise SystemExit('relay_rev_stale: 先同步中转脚本 REV 到本批 ' + want[:12]
                         + ' 再发布：' + '；'.join(stale))
    print('relay    REV=' + want[:12] + ' 同步 ' + str(len(paths)) + ' 份', flush=True)


def up(args):
    name = args.name or default_name()
    path = spec_path_for(name)
    if path.is_file() and not args.force:
        spec = read_json(path)
        print('spec 已存在，沿用：' + str(path), flush=True)
    else:
        spec, skipped = derive(name, args.note, args.request, args.reason, args.targets)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, spec)
        print('spec 已生成：' + str(path), flush=True)
        if skipped:
            print('跳过已删除文件（需人工确认）：' + ', '.join(skipped), flush=True)

    print('release  ' + spec['release'])
    print('parent   ' + spec['parent'])
    print('revision ' + spec['revision'][:8])
    print('targets  ' + ','.join(spec['targets']))
    print('overlays ' + str(len(spec['overlays'])) + ' files', flush=True)
    dirty = dirty_in(spec['targets'])
    if dirty:
        print('工作区有未提交改动，不会进产物：' + ', '.join(dirty), flush=True)
        if not args.allow_dirty:
            raise SystemExit('working_tree_dirty: 先提交（或确认要发的是旧版本），再加 --allow-dirty')

    if args.dry_run:
        print('dry_run：未连服务器')
        return

    relay_rev_check(spec)

    if stage_phase(path, 'build') != TERMINAL['build']:
        run(['launch.py', 'build', str(path)], 'build 上传与派生', path)
        run(['poll.py', 'build', str(path)], 'build 等待', path)
    else:
        print('--- build 已完成，跳过', flush=True)

    if stage_phase(path, 'activate') != TERMINAL['activate']:
        run(['launch.py', 'activate', str(path)], 'activate 事务', path)
        run(['poll.py', 'activate', str(path)], 'activate 等待', path)
    else:
        print('--- activate 已完成，跳过', flush=True)

    pull(path)
    summary(path)
    if not args.skip_public:
        public_check(read_json(path))


def pull(path):
    spec = read_json(path)
    code = ("import json, pathlib\n"
            "run = pathlib.Path('/opt/powersystem/runtime/__N__')\n"
            "out = {}\n"
            "for n in ('source-tree-check.json', 'overlays.json'):\n"
            "    p = run / n\n"
            "    out[n] = p.read_text() if p.is_file() else None\n"
            "print(json.dumps(out))\n")
    reply = json.loads(remote(code.replace('__N__', spec['release'])))
    for name, body in reply.items():
        if body is None:
            print('未取到 ' + name + '（服务端无此文件）', flush=True)
            continue
        (path.parent / name).write_text(body, encoding='utf-8', newline='\n')


def seconds(a, b):
    try:
        t0 = datetime.datetime.fromisoformat(a)
        t1 = datetime.datetime.fromisoformat(b)
        return '%.1f 秒' % (t1 - t0).total_seconds()
    except (TypeError, ValueError):
        return 'unknown'


def summary(path):
    build = read_json(path.parent / 'build-status.json')
    activation = read_json(path.parent / 'activation-status.json')
    gate = activation.get('assets') or {}
    rollback = activation.get('rollback') or []
    image = (activation.get('images') or {}).get(activation.get('service', ''), '')
    print('')
    print('build    ' + seconds(build.get('started_at'), build.get('completed_at')))
    print('activate ' + seconds(activation.get('started_at'), activation.get('finished_at')))
    print('image    ' + image)
    print('gate     missing=' + json.dumps(gate.get('missing'))
          + ' rollback=' + str(sum(1 for r in rollback if r.get('rollbackable'))) + '/' + str(len(rollback)))
    print('dir      artifacts/' + path.parent.name + '/')


def default_name():
    today = datetime.datetime.now().strftime('%Y%m%d')
    root = ROOT / 'artifacts'
    used = []
    if root.is_dir():
        for p in root.iterdir():
            if p.is_dir() and ('-' + today + '-r') in p.name:
                tail = p.name.rsplit('-r', 1)[-1]
                if tail.isdigit():
                    used.append(int(tail))
    return 'release-' + today + '-r' + str(max(used or [0]) + 1)


def show(args):
    spec = read_json(args.spec)
    print(json.dumps(spec, indent=2, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description='owner-direct 单命令发布')
    sub = parser.add_subparsers(dest='command', required=True)

    p = sub.add_parser('up', help='推导 spec 并跑完 build → activate，回拉回执')
    p.add_argument('--name', help='批次名，默认 release-<日期>-rN')
    p.add_argument('--note', required=True, help='这一批做了什么（英文一句话，进 manifest）')
    p.add_argument('--request', default='直接发布上线', help='所有者原话或意图')
    p.add_argument('--reason', default='owner asked for this batch', help='为什么发这一批')
    p.add_argument('--targets', nargs='+', help='覆盖自动推断的服务名')
    p.add_argument('--force', action='store_true', help='重新推导并覆盖已有 batch.json')
    p.add_argument('--dry-run', action='store_true', help='只生成 spec 并打印，不连服务器')
    p.add_argument('--skip-public', action='store_true', help='跳过公网 version.json 与分包探活')
    p.add_argument('--allow-dirty', action='store_true',
                   help='目标阶段有未提交改动时仍继续（那些改动不会进产物）')
    p.set_defaults(func=up)

    s = sub.add_parser('show', help='打印 batch.json')
    s.add_argument('spec')
    s.set_defaults(func=show)

    l = sub.add_parser('pull', help='从服务端回拉回执文件')
    l.add_argument('spec')
    l.set_defaults(func=lambda a: (pull(pathlib.Path(a.spec)), summary(pathlib.Path(a.spec))))

    args = parser.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
