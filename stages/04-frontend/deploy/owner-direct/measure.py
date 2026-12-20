#!/usr/bin/env python3
"""Turn one batch's status files into the metric row the 专项 tracks.

The point is to stop reconstructing timings by hand: an earlier retrospective had to
read file mtimes and count seconds to answer "where did the time go", and nobody will
repeat that every release. Two of the three numbers are already on disk once the
workers write their status files; the third (探路) and the closing half of 记账 are
human, so they are parameters rather than guesses.

Usage:
    python3 stages/04-frontend/deploy/owner-direct/measure.py artifacts/<批次>/batch.json
    ... --explore-minutes 12 --record-minutes 8 --note "…"

Prints a Markdown row ready to paste into
`notes/01-…/跨版本专项修复与优化/专项优化-发布链效率/50-度量与基线.md`. Missing numbers print as `unknown`;
this tool never estimates.
"""
import argparse
import datetime
import json
import pathlib
import sys


def load(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def seconds(start, end):
    try:
        first = datetime.datetime.fromisoformat(str(start))
        last = datetime.datetime.fromisoformat(str(end))
    except (TypeError, ValueError):
        return None
    return round((last - first).total_seconds(), 1)


def minutes(value):
    return 'unknown' if value is None else '%g 分' % round(value / 60.0, 1)


def duration(value):
    if value is None:
        return 'unknown'
    whole = int(round(value))
    return '%d 分 %02d 秒' % (whole // 60, whole % 60)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('spec', help='批次 spec（batch.json）')
    parser.add_argument('--explore-minutes', type=float, default=None,
                        help='探路：从决定发布到第一条命令的分钟数（人填，填不出就留空）')
    parser.add_argument('--record-minutes', type=float, default=None,
                        help='记账：激活完成到回执与校验提交完成的分钟数')
    parser.add_argument('--note', default='', help='一行备注，写进表格')
    args = parser.parse_args()

    spec_path = pathlib.Path(args.spec).resolve()
    spec = load(spec_path)
    batch = spec_path.parent
    build = load(batch / 'build-status.json')
    activate = load(batch / 'activation-status.json')

    build_seconds = seconds(build.get('started_at'), build.get('completed_at'))
    activate_seconds = seconds(activate.get('started_at'), activate.get('finished_at'))
    execute = None
    if build_seconds is not None and activate_seconds is not None:
        execute = build_seconds + activate_seconds

    release = spec.get('release') or batch.name
    explore = None if args.explore_minutes is None else args.explore_minutes * 60
    record = None if args.record_minutes is None else args.record_minutes * 60
    total = None
    if execute is not None:
        total = execute + (explore or 0) + (record or 0)

    row = ('| %s | %s | %s | %s（构建 %s + 切换 %s） | %s | %s | %s |'
           % (release, spec.get('parent') or '—', minutes(explore), duration(execute),
              duration(build_seconds), duration(activate_seconds), minutes(record),
              duration(total) if total else 'unknown', args.note or '—'))
    print(row)
    if build_seconds is None:
        print('提示：build-status.json 没有 started_at（旧 worker 产物），执行耗时会缺失。',
              file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
