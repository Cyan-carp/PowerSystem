#!/usr/bin/env python3
"""盘点 artifacts/ 顶层条目，并生成「从笔记能不能查到它」的索引。

用途：`artifacts/` 是 Git 忽略的运行产物库，条目上百、体量近 10 GiB。真正的问题不是
占多大空间，而是**查东西时必须全量翻目录**——因为没有任何一页笔记能一次列全。
本脚本只读不删，做两件事：

1. `artifacts/README-盘点.md`：体积 / 文件数 / 最后修改 / 入口状态 / 处置建议（原始台账）
2. `notes/02-工程规范边界与验收治理/运行产物说明/11-artifacts 顶层索引.md`：
   每个顶层条目 → 该去查哪一页笔记（可直接点击），无入口的单列成待补清单

用法：
    python tools/note-governance/audit_artifacts.py             # 摘要 + 写上面两个文件
    python tools/note-governance/audit_artifacts.py --top 20    # 只打印最大的 20 条
    python tools/note-governance/audit_artifacts.py --no-write  # 只看结果，不落文件
    python tools/note-governance/audit_artifacts.py --check     # 只报「没有笔记入口」的条目，有则退出码 1

引用判据（这是本脚本与「搜名字」的区别，很关键）：
    · 严格引用 = notes 里出现完整路径 `artifacts/<名字>`。只有这种才算「笔记明确指向」，
      因为它在笔记里是可核对的路径，不是顺口提到的词。
    · 仅提及   = 名字出现但从未以 `artifacts/<名字>` 形式出现（例如正文说「遥测那批」）。
      这类算「半登记」，能猜到但不等于能查到。
    · 无入口   = 名字在 notes 里一次都没出现。这类只能靠翻目录发现，是真正的盲区。

入口页选取优先级（决定索引里那个链接指向哪）：
    1. 严格引用页中的日志批次页（文件名形如 `56-…` / `56b-…`）——批次做了什么，那里最全；
    2. 严格引用页中的运行产物登记页（路径含 `运行产物说明`）；
    3. 其余严格引用页取路径最短的一篇（稳定排序，避免每次重跑换目标）；
    4. 只有「仅提及」时，取提及最多的一篇，并标记为半登记。
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS = ROOT / "artifacts"
NOTES = ROOT / "notes"
OUT_LEDGER = ARTIFACTS / "README-盘点.md"
INDEX_DIR = "02-工程规范边界与验收治理/运行产物说明"
OUT_INDEX = NOTES / INDEX_DIR / "11-artifacts 顶层索引.md"
OUT_BATCH = NOTES / INDEX_DIR / "11b-artifacts 批次目录索引.md"

REGENERABLE = {"go-cache", "venv", ".venv", "__pycache__", ".pytest_cache", ".cache", ".mypy_cache"}
META_SKIP = {"README.md", "README-盘点.md"}  # 根目录说明文件不入索引表，页首单独交代
META_PREFIX = "_"  # 下划线开头的是清理回执、改名映射等元文件，同样不当作产物登记
# 非工程产物：所有者 2026-12-02 决定不纳入产物索引（不是遗漏，是有意排除）。
NOT_PRODUCT = {"AI协作项目陈述"}
HEAVY = 512 * 1024**2
GIB = 1024**3
MIB = 1024**2

BATCH_RE = re.compile(r"^\d{2,3}b?-")
DATED_RE = re.compile(r"20\d{6}")
STAGE_RE = re.compile(r"^stage\d")
VERSION_RE = re.compile(r"^v\d-")

BEIJING = dt.timezone(dt.timedelta(hours=8))


def today_beijing() -> str:
    return dt.datetime.now(BEIJING).date().isoformat()


def measure(path: Path) -> tuple[int, int, float, int]:
    """返回（字节、文件数、最后修改、空目录数）。不读文件内容，只取元数据。"""
    size = files = 0
    newest = 0.0
    empty_dirs = 0
    for dirpath, dirnames, filenames in os.walk(path, onerror=lambda _: None):
        files += len(filenames)
        for name in filenames:
            try:
                st = os.stat(os.path.join(dirpath, name))
            except OSError:
                continue
            size += st.st_size
            newest = max(newest, st.st_mtime)
        if not filenames and not dirnames and Path(dirpath) != path:
            empty_dirs += 1
    return size, files, newest, empty_dirs


def load_notes() -> dict[str, str]:
    pages: dict[str, str] = {}
    for md in NOTES.rglob("*.md"):
        try:
            pages[md.relative_to(NOTES).as_posix()] = md.read_text(encoding="utf-8-sig", errors="ignore")
        except OSError:
            continue
    return pages


def classify(name: str) -> str:
    if BATCH_RE.match(name):
        return "批次"
    if DATED_RE.search(name):
        return "批次"
    if STAGE_RE.match(name):
        return "阶段根"
    if VERSION_RE.match(name):
        return "版本根"
    if name == "artifacts":
        return "异常"
    return "专题"


SELF_PAGES = {OUT_INDEX.relative_to(NOTES).as_posix(), OUT_BATCH.relative_to(NOTES).as_posix()}


def pick_entry(name: str, pages: dict[str, str], group: str = "") -> tuple[str | None, str, int]:
    """返回（入口页相对路径或 None、状态、严格引用页数）。状态：有主 / 仅提及 / 无主。

    必须排除本索引页自身：它的正文里写着 `artifacts/<名字>` 这种模板，不排除就会
    把「索引页」当成自己的入口，形成假的有主。

    入口还要按条目类型选，否则「引用次数最多」会把整版本根指到某个单批次上：
      · 阶段根 / 版本根 / 专题 / 散件 → 先找产物分卷（这批东西归谁管），批次日志退后；
      · 批次目录 → 先找对应批次日志（这批做了什么），产物分卷退后；
      · 只列名字的清单页（08/11 系列）永远排最后，它不是入口。
    """
    pool = {p: t for p, t in pages.items() if p not in SELF_PAGES}
    strict = [p for p, t in pool.items() if "artifacts/" + name in t or "artifacts\\" + name in t]
    if strict:
        def kind(p: str) -> tuple[int, int]:
            base = p.rsplit("/", 1)[-1]
            is_list = 3 if base.startswith(("08-", "11-")) else 0
            is_batchlog = 0 if ("部署与运维日志" in p and BATCH_RE.match(base)) else 1
            is_ledger = 0 if (INDEX_DIR in p and not is_list) else 1
            return (is_batchlog, is_ledger) if group == "批次" else (is_ledger, is_batchlog)

        def rank(p: str) -> tuple[int, ...]:
            base = p.rsplit("/", 1)[-1]
            is_list = 1 if base.startswith(("08-", "11-")) else 0
            return (is_list, *kind(p), len(p))

        return sorted(strict, key=rank)[0], "有主", len(strict)

    loose = [p for p, t in pool.items() if name in t]
    if loose:
        def rank_loose(p: str) -> tuple[int, int, str]:
            return (-pages[p].count(name), len(p), p)
        return sorted(loose, key=rank_loose)[0], "仅提及", 0
    return None, "无主", 0


def short_link(target: str, pages: dict[str, str]) -> str:
    """短名唯一时用短名，否则用完整路径，保证能解析且不指向同名页。"""
    base = target.rsplit("/", 1)[-1]
    stem = base[:-3] if base.endswith(".md") else base
    same = [p for p in pages if p.rsplit("/", 1)[-1][:-3] == stem]
    if len(same) <= 1:
        return f"[[{stem}]]"
    return f"[[{target[:-3] if target.endswith('.md') else target}|{stem}]]"


def human(size: int) -> str:
    if size >= GIB:
        return f"{size / GIB:.2f} GiB"
    if size >= MIB:
        return f"{size / MIB:.1f} MiB"
    return f"{size / 1024:.0f} KiB"


def advice(name: str, size: int, status: str) -> str:
    if name in REGENERABLE:
        return "可再生，可清"
    if name == "artifacts":
        return "误建嵌套，见 10 页 7.2"
    if status == "无主" and size >= HEAVY:
        return "大件且无笔记入口，必须登记或确认"
    if status == "无主":
        return "无笔记入口，待补索引或确认可归档"
    if status == "仅提及":
        return "仅被提及，未按路径指向"
    if size >= HEAVY:
        return "大件，保留但需登记保留依据"
    return "保留"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--top", type=int, default=0, help="只打印最大的 N 条")
    parser.add_argument("--no-write", action="store_true", help="不落文件")
    parser.add_argument("--check", action="store_true", help="只报无入口条目，存在则退出码 1")
    args = parser.parse_args()

    if not ARTIFACTS.is_dir():
        print(f"找不到 {ARTIFACTS}", file=sys.stderr)
        return 2

    pages = load_notes()
    rows: list[dict] = []
    total = file_count = 0
    n_dirs = n_top_files = 0

    for entry in sorted(os.scandir(ARTIFACTS), key=lambda e: e.name):
        if entry.name in META_SKIP or entry.name in NOT_PRODUCT or entry.name.startswith(META_PREFIX):
            continue
        is_dir = entry.is_dir(follow_symlinks=False)
        if is_dir:
            n_dirs += 1
            size, count, newest, empty = measure(Path(entry.path))
        else:
            n_top_files += 1
            st = entry.stat()
            size, count, newest, empty = (st.st_size, 1, st.st_mtime, 0)
        group = classify(entry.name) if is_dir else "散件"
        entry_page, status, strict_n = pick_entry(entry.name, pages, group)
        rows.append(
            {
                "name": entry.name,
                "kind": "目录" if is_dir else "文件",
                "size": size,
                "files": count,
                "newest": newest,
                "empty": empty,
                "strict": strict_n,
                "status": status,
                "entry": entry_page,
                "group": group,
            }
        )
        total += size
        file_count += count

    by_status: dict[str, list[dict]] = {"有主": [], "仅提及": [], "无主": []}
    for r in rows:
        by_status[r["status"]].append(r)

    if args.check:
        missing = by_status["无主"]
        if not missing:
            print(f"OK：{len(rows)} 个顶层条目均有笔记入口")
            return 0
        print(f"{len(missing)} 个条目在 notes 里没有任何指向：")
        for r in sorted(missing, key=lambda x: -x["size"]):
            print(f"  {human(r['size']):>10}  {r['name']}")
        return 1

    heavy = [r for r in rows if r["size"] >= HEAVY]
    print(f"顶层：{n_dirs} 个目录 + {n_top_files} 个文件，合计 {human(total)}，文件 {file_count} 个")
    print(f"  有主 {len(by_status['有主'])} / 仅提及 {len(by_status['仅提及'])} / 无主 {len(by_status['无主'])}")
    print(f"  >=512 MiB 大件 {len(heavy)} 个，占 {human(sum(r['size'] for r in heavy))}")
    print()

    order_key = {"无主": 0, "仅提及": 1, "有主": 2}
    ordered = sorted(rows, key=lambda r: (order_key[r["status"]], -r["size"]))
    head = ordered[: args.top] if args.top else ordered
    for r in head:
        when = dt.datetime.fromtimestamp(r["newest"]).strftime("%Y-%m-%d") if r["newest"] else "—"
        print(f"  {human(r['size']):>10}  {r['files']:>6} 文件  {when}  [{r['status']}]  {r['name']}")

    if args.no_write:
        return 0

    stamp = dt.datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M")

    # ---- 台账（纯数字，不带链接）----
    ledger = [
        "# artifacts 盘点（自动生成）",
        "",
        f"> 由 `python tools/note-governance/audit_artifacts.py` 于 {stamp} 生成，**只读快照、随时可重跑**。",
        "> 体积与条目数会变，本表不作为运行基线；判断「现在是什么样」只看 `notes/00-当前系统状态.md`。",
        f"> 查某个目录去哪篇文章看：`notes/{INDEX_DIR}/11-artifacts 顶层索引.md`。",
        "> 规则见 `notes/02-工程规范边界与验收治理/运行产物说明/07-运行产物目录收纳与命名规范.md`。",
        "",
        f"- 顶层：**{n_dirs} 个目录 + {n_top_files} 个文件**，合计 **{human(total)}**，文件 {file_count} 个",
        f"- 有笔记入口 {len(by_status['有主'])} 个；仅被提及 {len(by_status['仅提及'])} 个；完全无入口 {len(by_status['无主'])} 个",
        f"- >=512 MiB 大件 {len(heavy)} 个（{human(sum(r['size'] for r in heavy))}）",
        "",
        "| 目录 | 大小 | 文件 | 最后修改 | 入口 | 处置建议 |",
        "| --- | ---: | ---: | --- | --- | --- |",
    ]
    for r in sorted(rows, key=lambda x: -x["size"]):
        when = dt.datetime.fromtimestamp(r["newest"]).strftime("%Y-%m-%d") if r["newest"] else "—"
        ledger.append(
            f"| `{r['name']}` | {human(r['size'])} | {r['files']} | {when} | {r['status']} | {advice(r['name'], r['size'], r['status'])} |"
        )
    ledger += [
        "",
        "## 怎么用这张表",
        "",
        "- **可再生，可清**：跑一次构建又会生回来，清理不影响证据；删前仍按 07 第五节三核。",
        "- **无笔记入口**：要么补登到索引页，要么确认可归档；脚本只标记，不替人下删除结论。",
        "- **大件**：先确认是否唯一副本，再决定压缩、归档还是保留。",
    ]
    OUT_LEDGER.write_text("\n".join(ledger) + "\n", encoding="utf-8")

    # ---- 笔记索引页（带链接，给人查）----
    def cell(r: dict) -> str:
        if r["status"] == "无主":
            return "**无**"
        link = short_link(r["entry"], pages)
        if r["status"] == "仅提及":
            return f"{link}（仅提及）"
        extra = f" +{r['strict'] - 1}" if r["strict"] > 1 else ""
        return link + extra

    idx = [
        "---",
        "tags:",
        "  - 源网智联",
        "  - 运行产物",
        "  - 索引",
        "status: 现行",
        "scope: 跨版本",
        f"updated: {today_beijing()}",
        "---",
        "",
        "# artifacts 顶层索引（自动生成）",
        "",
        "> 由 `python tools/note-governance/audit_artifacts.py` 生成，**不要手改**；要改就改脚本后重跑。",
        f"> 生成时间 {stamp}（北京时间）。本页解决一件事：**要查 `artifacts/` 里某个目录，不用翻目录，先在这里找到对应笔记再顺着走**。",
        "> 体积与处置建议在 `artifacts/README-盘点.md`；保留与清理规则见 [[02-工程规范边界与验收治理/运行产物说明/07-运行产物目录收纳与命名规范|07 规范]]。",
        "> 不入表：根目录的 `README.md`、`_清理记录-*.json/md` 等说明与回执；`AI协作项目陈述/`（非工程产物，所有者决定不纳入索引）。",
        "",
        "## 读法",
        "",
        "- 「入口」= notes 里**按完整路径**（`artifacts/<名字>`）指向该目录的那篇文章，点进去就是这批产物的来龙去脉；`+N` 表示另有 N 篇也这样指向。",
        "- 「仅提及」= 笔记提到过名字，但从未写成路径，属半登记：能猜到用途，不能当可核对入口。",
        "- 「无」= notes 全文搜不到这个名字，只能翻目录发现——这正是本页要暴露的缺口。",
        "",
        "## 总览",
        "",
        f"- 顶层 **{len(rows)}** 个条目（{n_dirs} 目录 + {n_top_files} 文件），合计 **{human(total)}**、{file_count} 个文件。",
        f"- 有主 **{len(by_status['有主'])}** · 仅提及 **{len(by_status['仅提及'])}** · 无主 **{len(by_status['无主'])}**。",
        "",
    ]

    no_entry = sorted(by_status["无主"] + by_status["仅提及"], key=lambda r: (r["status"] != "无主", -r["size"]))
    if no_entry:
        idx += [
            "## 一、没有明确入口的条目（先看这里）",
            "",
            "这些条目在 notes 里没有按路径指向，查它们只能翻目录——也就等于新会话不知道它们存在。",
            "处理二选一：在对应批次页或分卷里写一句 `artifacts/<名字>`；或确认无用后在 10 页登记可归档。",
            "",
            "| 条目 | 入口 | 状态 | 目录内大小 |",
            "| --- | --- | --- | ---: |",
        ]
        for r in no_entry:
            idx.append(f"| `{r['name']}` | {cell(r)} | {r['status']} | {human(r['size'])} |")
        idx += ["", f"合计 {human(sum(r['size'] for r in no_entry))}、{len(no_entry)} 项。", ""]

    cn = "一二三四五六七八九十"
    # 批次单独成续页：它每月新增十余条，混在主表里两三个月就会顶穿 15,000。
    batch_rows = [r for r in rows if r["group"] == "批次"]
    groups = [
        ("阶段与版本根", ["阶段根", "版本根"]),
        ("专题", ["专题"]),
        ("散件", ["散件"]),
        ("异常", ["异常"]),
    ]
    offset = 1 + (1 if no_entry else 0)
    for title, keys in groups:
        bucket = [r for r in rows if r["group"] in keys]
        if not bucket:
            continue
        listed = [r for r in bucket if r["status"] != "无主"]
        missing_n = len(bucket) - len(listed)
        head = f"## {cn[offset - 1]}、{title}（{len(bucket)} 项"
        head += f"，{missing_n} 条在 notes 里搜不到，见第一节）" if missing_n else "）"
        idx += [head, "", "| 条目 | 入口 |", "| --- | --- |"]
        for r in sorted(listed, key=lambda x: x["name"]):
            idx.append(f"| `{r['name']}` | {cell(r)} |")
        idx.append("")
        offset += 1

    if batch_rows:
        clean = sum(1 for r in batch_rows if r["status"] == "有主")
        idx += [
            f"## {cn[offset - 1]}、批次（{len(batch_rows)}）→ 续页",
            "",
            f"{len(batch_rows)} 个批次目录单列一页：[[02-工程规范边界与验收治理/运行产物说明/11b-artifacts 批次目录索引|11b 批次目录索引]]"
            f"（{'全部有入口' if clean == len(batch_rows) else f'其中 {clean} 个有明确入口'}）。批次每月新增十余条，拆开是为了主页不会顶穿上限；"
            "查某个批次直接搜编号或目录名即可。",
            "",
        ]

    idx += [
        "## 维护",
        "",
        "- 新增顶层目录后重跑本脚本；没有笔记入口的条目会自动落到第一节，不需要手工改表。",
        "- `python tools/note-governance/audit_artifacts.py --check` 只做判定：有「无主」条目就退出码 1，可用于收尾自检。",
        "",
        "## 相关",
        "",
        "- [[02-工程规范边界与验收治理/运行产物说明/00-索引·运行产物说明|运行产物说明索引]]",
        "- [[02-工程规范边界与验收治理/运行产物说明/07-运行产物目录收纳与命名规范]] · [[02-工程规范边界与验收治理/运行产物说明/04-发布备份与文档治理产物]]",
        "- [[02-工程规范边界与验收治理/运行产物说明/10-产物登记与留存建议（2026-11-22）]]",
        "- [[00-当前系统状态]]",
    ]
    OUT_INDEX.parent.mkdir(parents=True, exist_ok=True)
    OUT_INDEX.write_text("\n".join(idx) + "\n", encoding="utf-8", newline="\n")

    bat = [
        "---",
        "tags:",
        "  - 源网智联",
        "  - 运行产物",
        "  - 索引",
        "status: 现行",
        "scope: 跨版本",
        f"updated: {today_beijing()}",
        "---",
        "",
        "# artifacts 批次目录索引（自动生成 · 11 续页）",
        "",
        "> 由 `python tools/note-governance/audit_artifacts.py` 生成，**不要手改**。",
        "> 这是 [[02-工程规范边界与验收治理/运行产物说明/11-artifacts 顶层索引|11 顶层索引]] 的续页，"
        "2026-12-02 从主页拆出：批次每月新增十余条，混在主页里两三个月就会顶穿上限。",
        "> 续页不进总索引，查批次从 11 进本页即可。体积与处置建议见 `artifacts/README-盘点.md`。",
        "",
        "## 读法",
        "",
        "与 11 一致：「入口」是 notes 里按 `artifacts/<名字>` 路径指向该目录的文章；"
        "「仅提及」是提到过名字但没写成路径；「无」是全文搜不到。",
        "",
        f"共 {len(batch_rows)} 个批次目录：有主 {sum(1 for r in batch_rows if r['status'] == '有主')}、"
        f"仅提及 {sum(1 for r in batch_rows if r['status'] == '仅提及')}、"
        f"无主 {sum(1 for r in batch_rows if r['status'] == '无主')}。",
        "",
        "| 条目 | 入口 | 状态 |",
        "| --- | --- | --- |",
    ]
    for r in sorted(batch_rows, key=lambda x: x["name"]):
        bat.append(f"| `{r['name']}` | {cell(r)} | {r['status']} |")
    bat += [
        "",
        "## 相关",
        "",
        "- 主页：[[02-工程规范边界与验收治理/运行产物说明/11-artifacts 顶层索引]]",
        "- [[02-工程规范边界与验收治理/运行产物说明/00-索引·运行产物说明|运行产物说明索引]] · "
        "[[02-工程规范边界与验收治理/运行产物说明/07-运行产物目录收纳与命名规范|07 规范]]",
    ]
    OUT_BATCH.write_text("\n".join(bat) + "\n", encoding="utf-8", newline="\n")

    chars = len("\n".join(idx))
    bchars = len("\n".join(bat))
    print(f"\n已写入 {OUT_LEDGER.relative_to(ROOT)}（{len(rows)} 行）")
    print(f"已写入 {OUT_INDEX.relative_to(ROOT)}（{chars} 字符{'，WARN 超过 13500 预警线' if chars > 13500 else ''}）")
    print(f"已写入 {OUT_BATCH.relative_to(ROOT)}（{bchars} 字符{'，WARN 超过 13500 预警线' if bchars > 13500 else ''}）")
    if max(chars, bchars) > 15000:
        print("ERROR 索引页超过 15,000 字符上限，必须再拆", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
