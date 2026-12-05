#!/usr/bin/env python3
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FROZEN_PATH = ROOT / "scripts" / "check" / "file-size-frozen.txt"
MAX_BYTES = 20_000
SOURCE_SUFFIXES = frozenset({".py", ".ts", ".tsx"})


def _git_lines(*args: str) -> list[str]:
    result = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _load_frozen() -> tuple[dict[str, int], list[str]]:
    frozen: dict[str, int] = {}
    errors: list[str] = []
    if not FROZEN_PATH.is_file():
        return frozen, errors
    for lineno, raw in enumerate(FROZEN_PATH.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.rsplit(maxsplit=1)
        if len(parts) != 2 or not parts[1].isdigit():
            errors.append(f"{FROZEN_PATH.relative_to(ROOT)}:{lineno}: invalid entry (expected '<path> <max_bytes>')")
            continue
        frozen[parts[0]] = int(parts[1])
    return frozen, errors


def _target_files(mode: str, base: str) -> list[str]:
    if mode == "staged":
        return _git_lines("diff", "--cached", "--name-only", "--diff-filter=ACMR")
    if mode == "changed":
        files = set(_git_lines("diff", "--name-only", "--diff-filter=ACMR", f"{base}...HEAD"))
        files.update(_git_lines("diff", "--name-only", "--diff-filter=ACMR"))
        files.update(_git_lines("diff", "--cached", "--name-only", "--diff-filter=ACMR"))
        files.update(_git_lines("ls-files", "--others", "--exclude-standard"))
        return sorted(files)
    raw = subprocess.check_output(["git", "-C", str(ROOT), "ls-files", "-z"]).decode("utf-8")
    return sorted(rel for rel in raw.split("\0") if rel)


def _file_size(rel: str, staged: bool) -> int | None:
    if staged:
        result = subprocess.run(["git", "-C", str(ROOT), "cat-file", "-s", f":{rel}"], capture_output=True, text=True, check=False)
        if result.returncode != 0:
            return None
        return int(result.stdout.strip())
    path = ROOT / rel
    if not path.is_file():
        return None
    return path.stat().st_size


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enforce the 20 KB cap on Python/TS/TSX source files.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--all", action="store_true")
    group.add_argument("--staged", action="store_true")
    group.add_argument("--changed", action="store_true")
    parser.add_argument("--base", default="origin/main")
    args = parser.parse_args(argv)
    mode = "staged" if args.staged else "changed" if args.changed else "all"

    frozen, errors = _load_frozen()
    violations: list[str] = list(errors)
    checked = 0

    for rel in _target_files(mode, args.base):
        if Path(rel).suffix not in SOURCE_SUFFIXES:
            continue
        size = _file_size(rel, staged=(mode == "staged"))
        if size is None:
            continue
        checked += 1
        limit = frozen.get(rel, MAX_BYTES)
        if size > limit:
            kind = "frozen file grew" if rel in frozen else "exceeds 20 KB cap"
            violations.append(f"{rel}: {size} bytes ({kind}; max {limit} bytes)")

    for line in violations:
        print(f"file-size: {line}", file=sys.stderr)
    print(f"file-size: checked {checked} source file(s), {len(violations)} violation(s)")
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
