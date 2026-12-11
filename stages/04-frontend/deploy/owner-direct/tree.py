#!/usr/bin/env python3
"""Expected file inventory for a commit, in the same vocabulary as the snapshot.

The production host has no git repository, and ``source-manifest.json`` identifies
files by sha256 while git identifies blobs by sha1 — so the comparison has to be
prepared where the repository is. ``git archive`` gives the exact bytes git would
export at that revision (no checkout, no working-tree line endings), and we hash
them here.

Used by ``launch.py build`` before upload; the output travels with the batch and is
compared on the host by ``guards.classify``. Run it by hand to see the drift:

    python3 stages/04-frontend/deploy/owner-direct/tree.py \
        --repo . --revision <40-hex> --output /tmp/expected-tree.json
"""
import argparse
import hashlib
import io
import json
import pathlib
import re
import subprocess
import sys
import tarfile

# Same five trees the source snapshot carries; other stages are never exported.
STAGES = ('02-backend', '04-frontend', '08-agent-rag', '09-ops-agent', '10-security-agent')
REVISION = re.compile(r'[a-f0-9]{40}\Z')


def git(repo, *args, **kwargs):
    # Same trap as the export step: on a Windows host with core.autocrlf=true,
    # `git archive` converts LF to CRLF on the way out, so the inventory would
    # disagree with every snapshot built with conversion off. Pin both settings
    # explicitly instead of trusting the machine.
    result = subprocess.run(['git', '-C', str(repo),
                             '-c', 'core.autocrlf=false', '-c', 'core.eol=lf',
                             '-c', 'core.quotePath=false', *args],
                            capture_output=True, **kwargs)
    if result.returncode:
        raise SystemExit('git %s failed: %s' % (' '.join(args), result.stderr.decode(errors='replace').strip()))
    return result.stdout


def build(repo, revision):
    if not REVISION.match(revision or ''):
        raise SystemExit('revision_must_be_40_hex:' + str(revision))
    git(repo, 'cat-file', '-e', revision + '^{commit}')
    paths = ['stages/' + stage for stage in STAGES]
    for path in paths:
        git(repo, 'cat-file', '-e', '%s:%s' % (revision, path))
    archive = git(repo, 'archive', '--format=tar', revision, '--', *paths)
    files = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode='r:') as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            name = member.name[2:] if member.name.startswith('./') else member.name
            handle = tar.extractfile(member)
            if handle is None:
                raise SystemExit('archive_member_unreadable:' + name)
            files[name] = hashlib.sha256(handle.read()).hexdigest()
    if not files:
        raise SystemExit('empty_archive_for_revision:' + revision)
    return {
        'format': 1,
        'kind': 'expected-source-tree/v1',
        'revision': revision,
        'stages': list(STAGES),
        'source': 'git archive',
        'files': dict(sorted(files.items())),
    }


def for_spec(spec_path, repo):
    """Reuse the cached inventory when it belongs to the same revision."""
    spec_path = pathlib.Path(spec_path).resolve()
    spec = json.loads(spec_path.read_text(encoding='utf-8'))
    cached = spec_path.parent / 'expected-tree.json'
    if cached.is_file():
        try:
            if json.loads(cached.read_text(encoding='utf-8')).get('revision') == spec['revision']:
                return cached.read_bytes()
        except (ValueError, OSError):
            pass
    payload = json.dumps(build(pathlib.Path(repo).resolve(), spec['revision']),
                         indent=1, ensure_ascii=False) + '\n'
    cached.write_text(payload, encoding='utf-8')
    return payload.encode('utf-8')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--repo', default='.')
    parser.add_argument('--revision', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    inventory = build(pathlib.Path(args.repo).resolve(), args.revision)
    target = pathlib.Path(args.output)
    target.write_text(json.dumps(inventory, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')
    stages = {stage: sum(1 for p in inventory['files'] if p.startswith('stages/' + stage + '/'))
              for stage in inventory['stages']}
    print(json.dumps({'revision': inventory['revision'], 'files': len(inventory['files']),
                      'stages': stages, 'output': str(target)}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
