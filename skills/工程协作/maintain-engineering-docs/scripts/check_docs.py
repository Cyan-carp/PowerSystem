#!/usr/bin/env python3
"""Check configured Markdown governance rules without writing to the repository."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from urllib.parse import unquote


WIKI_LINK = re.compile(r"!?\[\[([^\]\n]+)\]\]")
MARKDOWN_LINK = re.compile(
    r'''!?\[[^\[\]\n]*\]\(\s*(?:<([^>\n]+)>|((?:[^\s<>()]|\([^\s<>()]*\))+))'''
    r'''\s*(?:["'][^\n]*?["']\s*)?\)'''
)
FENCE = re.compile(r"^\s{0,3}(\x60{3,}|~{3,})(.*)$")
QUOTE_PREFIX = re.compile(r"^(?: {0,3}>[ \t]?)+")
INLINE_CODE = re.compile(r"(?<!\x60)(\x60+)(?!\x60)[^\n]*?(?<!\x60)\1(?!\x60)")
URI_SCHEME = re.compile(r"^[a-z][a-z\d+.-]*:", re.I)


def split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    lines = text.splitlines()
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        return {}, text
    end = lines.index("---", 1)
    fields = {}
    key = ""
    for line in lines[1:end]:
        if line.startswith((" ", "\t")) and line.lstrip().startswith("- ") and key:
            fields[key] = fields[key] or line.lstrip()[2:].strip()
        elif re.match(r"^[\w-]+:", line):
            key, value = line.split(":", 1)
            fields[key] = value.strip().strip("\"'")
    return fields, "\n".join(lines[end + 1:])


def content_lines(body: str):
    fence = ""
    fence_depth = 0
    for line in body.splitlines():
        quote = QUOTE_PREFIX.match(line)
        prefix = quote.group() if quote else ""
        depth = prefix.count(">")
        if depth < fence_depth:
            fence = ""
        marker = FENCE.match(line[len(prefix):])
        if marker:
            run, tail = marker.groups()
            if not fence:
                fence = run
                fence_depth = depth
                continue
            if depth == fence_depth and run.startswith(fence) and not tail.strip():
                fence = ""
                continue
        if not fence:
            yield INLINE_CODE.sub("", line)


def existing_link(root: Path, candidate: Path) -> bool:
    return candidate.resolve().is_relative_to(root) and candidate.exists()


def link_exists(root: Path, source: Path, raw: str, ignored: tuple[Path, ...]) -> bool:
    raw_path = raw.split("#", 1)[0].split("?", 1)[0]
    if not raw_path or raw_path.startswith("//"):
        return True
    if URI_SCHEME.match(raw_path):
        return not re.match(r"^[a-z]:[/\\]", raw_path, re.I)
    target = unquote(raw_path)
    candidate = root / target.lstrip("/") if target.startswith("/") else source.parent / target
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        return False
    return resolved.exists() or (
        candidate.suffix.lower() == ".md"
        and any(resolved.is_relative_to(prefix) for prefix in ignored)
    )


def wiki_exists(
    root: Path, docs: Path, source: Path, raw: str, stems: dict[str, list[Path]]
) -> bool:
    target = unquote(raw.split("#", 1)[0].replace("\\|", "|").split("|", 1)[0].strip())
    if not target:
        return True
    path = Path(target.replace("\\", "/"))
    if path.is_absolute():
        return False
    for base in (docs, source.parent, root):
        candidate = base / path
        if existing_link(root, candidate) or existing_link(root, Path(f"{candidate}.md")):
            return True
    return (
        path.parent == Path(".")
        and path.suffix.lower() in {"", ".md"}
        and len(stems.get(path.stem.casefold(), [])) == 1
    )


def validate_config(config: dict) -> None:
    if not isinstance(config, dict):
        raise ValueError("configuration must be a JSON object")
    for option, default in (("docs_root", None), ("index_prefix", "00-")):
        value = config.get(option, default)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{option} must be a non-empty string")
    for option in ("required_frontmatter", "allowed_status", "ci_allow_missing_prefixes"):
        values = config.get(option, [])
        if not isinstance(values, list) or any(
            not isinstance(value, str) or not value.strip() for value in values
        ):
            raise ValueError(f"{option} must be a list of non-empty strings")
    for option, default in (("index_min_notes", 2), ("max_chars", None)):
        value = config.get(option, default)
        if option == "max_chars" and value is None:
            continue
        if type(value) is not int or value < 1:
            raise ValueError(f"{option} must be a positive integer")


def check(root: Path, config: dict, ci: bool) -> list[str]:
    validate_config(config)
    docs = (root / config["docs_root"]).resolve()
    if Path(config["docs_root"]).is_absolute() or not docs.is_relative_to(root) or not docs.is_dir():
        raise ValueError("docs_root must be an existing repository-relative directory")

    ignored = []
    for prefix in config.get("ci_allow_missing_prefixes", []):
        directory = (root / prefix).resolve()
        if Path(prefix).is_absolute() or directory == root or not directory.is_relative_to(root):
            raise ValueError(f"CI exception must name a specific repository directory: {prefix}")
        ignored.append(directory)

    files = sorted(docs.rglob("*.md"))
    errors = []
    stems = defaultdict(list)
    by_dir = defaultdict(list)
    for file in files:
        stems[file.stem.casefold()].append(file)
        by_dir[file.parent].append(file.name)
    for name, matches in stems.items():
        if len(matches) > 1:
            errors.append(f"duplicate Markdown basename: {name}.md")

    min_notes = config.get("index_min_notes", 2)
    index_prefix = config.get("index_prefix", "00-")
    for directory, names in by_dir.items():
        if len(names) >= min_notes and not any(name.startswith(index_prefix) for name in names):
            errors.append(f"missing index: {directory.relative_to(root)}")

    required = config.get("required_frontmatter", [])
    statuses = config.get("allowed_status", [])
    max_chars = config.get("max_chars")
    ci_exceptions = tuple(ignored) if ci else ()
    for file in files:
        label = file.relative_to(root)
        content = file.read_text(encoding="utf-8-sig")
        fields, body = split_frontmatter(content)
        for key in required:
            if not fields.get(key) or fields[key] in ("[]", "{}", "null", "~"):
                errors.append(f"missing {key}: {label}")
        if statuses and fields.get("status") and fields["status"] not in statuses:
            errors.append(f"invalid status: {label}: {fields['status']}")
        if fields.get("updated"):
            try:
                revised = date.fromisoformat(fields["updated"])
                if revised.isoformat() != fields["updated"]:
                    raise ValueError
            except ValueError:
                errors.append(f"invalid updated date: {label}")
        if max_chars is not None and len(content) > max_chars:
            errors.append(f"oversized note ({len(content)} chars): {label}")
        for line in content_lines(body):
            for raw in WIKI_LINK.findall(line):
                if not wiki_exists(root, docs, file, raw, stems):
                    errors.append(f"broken wikilink: {label}: [[{raw}]]")
            for angle_target, bare_target in MARKDOWN_LINK.findall(line):
                raw = angle_target or bare_target
                if not link_exists(root, file, raw, ci_exceptions):
                    errors.append(f"broken Markdown link: {label}: {raw}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="repository root")
    parser.add_argument("--config", type=Path, required=True, help="JSON configuration file")
    parser.add_argument("--ci", action="store_true", help="allow missing .md targets under configured evidence paths")
    args = parser.parse_args()
    try:
        config = json.loads(args.config.read_text(encoding="utf-8-sig"))
        errors = check(args.root.resolve(), config, args.ci)
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"Cannot check documents: {error}", file=sys.stderr)
        return 2
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print("Document checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
