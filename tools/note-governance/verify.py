#!/usr/bin/env python3
"""Run the documentation gate exactly as it must pass, in one command.

Why this exists: the same three checks live in `.github/workflows/notes-check.yml`,
but the release work happens on a branch that is deliberately never pushed, so CI
never sees it. The detector was there; the trigger was not. This script is the
trigger, and `git` hooks call it before a commit lands.

Steps, in order (first failure stops the run):

1. parser regression tests   `-m unittest discover -s tools/note-governance`
2. generated log index       `build_log_index.py --check`（有待生成内容即失败）
3. vault links and metadata  `check_notes.py --ci`
4. note graph freshness      `build_graph.py --check`

Usage:
    python tools/note-governance/verify.py            # 全量，逐段输出
    python tools/note-governance/verify.py --quiet    # 只输出失败段与结论

Exit codes: 0 all green, 1 a step failed, 2 the interpreter could not run a step.
"""
import argparse
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
STEPS = (
    ('parser-tests', ['-B', '-m', 'unittest', 'discover',
                      '-s', 'tools/note-governance', '-p', 'test_*.py']),
    ('log-index', ['-B', 'tools/note-governance/build_log_index.py', '--check']),
    ('vault-links', ['-B', 'tools/note-governance/check_notes.py', '--ci']),
    ('note-graph', ['-B', 'tools/note-graph/build_graph.py', '--check']),
)


def run(args):
    return subprocess.run([sys.executable, *args], cwd=ROOT, capture_output=True, text=True,
                          encoding='utf-8', errors='replace')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--quiet', action='store_true', help='只在失败时输出细节')
    args = parser.parse_args()
    failures = []
    for name, argv in STEPS:
        result = run(argv)
        ok = result.returncode == 0
        if not ok:
            failures.append((name, result))
            print('FAIL ' + name, file=sys.stderr)
            for stream in (result.stdout, result.stderr):
                tail = (stream or '').strip()
                if tail:
                    print(tail[-1500:], file=sys.stderr)
            break
        if not args.quiet:
            tail = [line for line in (result.stdout or '').splitlines() if line.strip()]
            print('ok   ' + name + ('  ' + tail[-1].strip() if tail else ''))
    if failures:
        print('verify: %s failed; fix it before committing.' % failures[0][0], file=sys.stderr)
        return 1
    if not args.quiet:
        print('verify: all %d steps green' % len(STEPS))
    return 0


if __name__ == '__main__':
    sys.exit(main())
