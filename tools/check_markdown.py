#!/usr/bin/env python3
"""Scan generated markdown files for defects introduced by the converter.

Usage:
    python check_markdown.py <dir> [--json out.json] [--jobs N] [--top N]

The checker is rule based on purpose: a generic markdown linter drowns in
style warnings on a 140k file corpus, while the defects that matter here are
structural invariants of the generator output.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor

# --- rules -----------------------------------------------------------------

RULES = {
    "table-unbalanced": "opening/closing <table> counts differ",
    "table-cells": "row cell span does not match the table header span",
    "file-empty": "file has no content",
    "fence-unclosed": "code fence is not closed",
    "unsupported-html": "converter emitted <unsupported html=...>",
    "link-not-found": "converter emitted a (未找到链接) placeholder",
    "link-wiki-raw": "raw wiki href (index.php?title= / redlink=1) left in output",
    "link-target-missing": "relative ./X.md link points at a file that does not exist",
    "path-absolute": "absolute local path in output",
    "source-comment": "source html comment is missing or malformed",
    "bold-odd": "odd number of ** on a line (unbalanced bold)",
    "bold-line-start": "line starts with ** (bold marker at start of line)",
    "bold-double": "** ** sequence (empty bold)",
    "heading-jump": "heading level jumps by more than one",
}

RE_TABLE_OPEN = re.compile(r"<table\b", re.I)
RE_TABLE_CLOSE = re.compile(r"</table\s*>", re.I)
RE_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr\s*>", re.I | re.S)
RE_CELL = re.compile(r"<(td|th)\b([^>]*)>", re.I)
RE_COLSPAN = re.compile(r'colspan\s*=\s*"?(\d+)"?', re.I)
RE_FENCE = re.compile(r"^\s*```", re.M)
RE_UNSUPPORTED = re.compile(r"<unsupported html=")
RE_NOT_FOUND = re.compile(r"\(未找到链接\)")
RE_WIKI_RAW = re.compile(r"index\.php\?title=|redlink=1")
RE_MD_LINK = re.compile(r"\]\(\./([^)#\s]+\.md)(?:#[^)]*)?\)")
RE_HREF_LINK = re.compile(r'href\s*=\s*"\./([^"#]+\.md)(?:#[^"]*)?"')
RE_ABS_PATH = re.compile(r"[A-Za-z]:\\")
RE_SOURCE = re.compile(r"<!--\s*source html:\s*([^>]*?)\s*-->")
RE_HEADING = re.compile(r"^(#{1,6})\s")
RE_INLINE_CODE = re.compile(r"`[^`]*`")


KNOWN_NAMES: frozenset[str] = frozenset()


def _init_worker(names: frozenset[str]) -> None:
    global KNOWN_NAMES
    KNOWN_NAMES = names


def _scan_worker(path: str) -> list[tuple[str, int, str]]:
    return scan_file(path, KNOWN_NAMES)


def scan_file(path: str, known_names: frozenset[str]) -> list[tuple[str, int, str]]:
    problems: list[tuple[str, int, str]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError as error:
        return [("file-empty", 0, f"unreadable: {error}")]

    if not text.strip():
        return [("file-empty", 0, "")]

    # table balance
    opens = len(RE_TABLE_OPEN.findall(text))
    closes = len(RE_TABLE_CLOSE.findall(text))
    if opens != closes:
        problems.append(("table-unbalanced", 0, f"{opens} <table> vs {closes} </table>"))

    # per table: a header row must not span more columns than the data rows do
    for table in re.findall(r"<table\b.*?</table\s*>", text, re.I | re.S):
        header_spans: list[int] = []
        data_spans: list[int] = []
        for row in RE_ROW.findall(table):
            header_span = 0
            data_span = 0
            for tag, attrs in RE_CELL.findall(row):
                match = RE_COLSPAN.search(attrs or "")
                span = int(match.group(1)) if match else 1
                if tag.lower() == "th":
                    header_span += span
                else:
                    data_span += span
            if header_span:
                header_spans.append(header_span)
            if data_span:
                data_spans.append(data_span)
        if header_spans and data_spans and max(header_spans) > max(data_spans):
            problems.append(
                ("table-cells", 0, f"header span {max(header_spans)} vs data span {max(data_spans)}")
            )
            break

    if len(RE_FENCE.findall(text)) % 2:
        problems.append(("fence-unclosed", 0, f"{len(RE_FENCE.findall(text))} fence markers"))

    for line_number, line in enumerate(text.splitlines(), 1):
        if RE_UNSUPPORTED.search(line):
            problems.append(("unsupported-html", line_number, line.strip()[:120]))
        if RE_NOT_FOUND.search(line):
            problems.append(("link-not-found", line_number, line.strip()[:120]))
        if RE_WIKI_RAW.search(line):
            problems.append(("link-wiki-raw", line_number, line.strip()[:120]))
        if RE_ABS_PATH.search(line):
            problems.append(("path-absolute", line_number, line.strip()[:120]))

        stripped = RE_INLINE_CODE.sub("", line)
        bold_count = stripped.count("**")
        if bold_count % 2:
            problems.append(("bold-odd", line_number, line.strip()[:120]))
        if stripped.startswith("**"):
            problems.append(("bold-line-start", line_number, line.strip()[:120]))
        if "** **" in stripped:
            problems.append(("bold-double", line_number, line.strip()[:120]))

    for name in RE_MD_LINK.findall(text) + RE_HREF_LINK.findall(text):
        if name not in known_names:
            problems.append(("link-target-missing", 0, name))

    match = RE_SOURCE.search(text)
    if not match:
        problems.append(("source-comment", 0, "missing"))
    else:
        value = match.group(1)
        if not re.fullmatch(r"(main|file|other|archive)/\S+\.html", value):
            problems.append(("source-comment", 0, value[:120]))

    level = 0
    for line in text.splitlines():
        heading = RE_HEADING.match(line)
        if not heading:
            continue
        depth = len(heading.group(1))
        if level and depth > level + 1:
            problems.append(("heading-jump", 0, f"h{level} -> h{depth}"))
            break
        level = depth

    return problems


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("directory")
    parser.add_argument("--json", default=None)
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    parser.add_argument("--top", type=int, default=8)
    args = parser.parse_args()

    root = os.path.abspath(args.directory)
    paths = [os.path.join(root, name) for name in os.listdir(root) if name.endswith(".md")]
    known = frozenset(os.path.basename(path) for path in paths)
    print(f"scanning {len(paths)} files in {root}", file=sys.stderr)

    findings: list[dict] = []
    per_rule: Counter = Counter()
    rule_files: defaultdict[str, int] = defaultdict(int)

    with ProcessPoolExecutor(
        max_workers=args.jobs, initializer=_init_worker, initargs=(known,)
    ) as pool:
        chunk = max(1, len(paths) // (args.jobs * 8))
        for path, problems in zip(paths, pool.map(_scan_worker, paths, chunksize=chunk)):
            if not problems:
                continue
            relative = os.path.relpath(path, root).replace("\\", "/")
            seen_rules = set()
            for rule, line, detail in problems:
                per_rule[rule] += 1
                if rule not in seen_rules:
                    rule_files[rule] += 1
                    seen_rules.add(rule)
                findings.append(
                    {"file": relative, "line": line, "rule": rule, "detail": detail}
                )

    print(f"\nfiles scanned: {len(paths)}")
    print(f"findings:      {len(findings)}")
    print(f"files with:    {len({f['file'] for f in findings})}\n")
    for rule in RULES:
        count = per_rule.get(rule, 0)
        if not count:
            continue
        print(f"{rule:<22} {count:>8} findings in {rule_files[rule]:>7} files   {RULES[rule]}")

    for rule in RULES:
        samples = [f for f in findings if f["rule"] == rule][: args.top]
        if not samples:
            continue
        print(f"\n-- {rule}")
        for sample in samples:
            print(f"   {sample['file']}:{sample['line']}  {sample['detail']}")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump({"root": root, "findings": findings}, handle, ensure_ascii=False)
        print(f"\nreport written to {args.json}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
