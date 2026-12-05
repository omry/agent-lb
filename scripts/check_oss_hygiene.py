#!/usr/bin/env python3
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
QUARANTINE_PATH = ROOT / "scripts" / "check" / "oss-hygiene-quarantine.txt"

SELF_EXCLUDED = frozenset(
    {
        "scripts/check_oss_hygiene.py",
        "scripts/check/oss-hygiene-quarantine.txt",
    }
)

NEVER_QUARANTINE_EXACT = frozenset(
    {
        "README.md",
        "AGENTS.md",
        "CLAUDE.md",
        "CONTRIBUTING.md",
        "GETTING-STARTED.md",
        "Makefile",
        "pyproject.toml",
        "check",
        "scripts/install-service.sh",
        "scripts/lint.py",
        "scripts/local_ci.py",
        "scripts/check_no_comments.py",
    }
)

NEVER_QUARANTINE_PREFIXES = (
    "app/",
    "frontend/",
    "clients/macos-menubar/",
    "docs/",
    ".github/",
    ".githooks/",
)

LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("/home/jobs", re.compile(r"/home/jobs")),
    ("/Users/", re.compile(r"/Users/")),
    ("/Volumes/StudioExt", re.compile(r"/Volumes/StudioExt")),
    ("ax42", re.compile(r"\bax42\b")),
    ("ax102", re.compile(r"\bax102\b")),
    ("StudioExt", re.compile(r"StudioExt", re.IGNORECASE)),
    ("aneym", re.compile(r"aneym", re.IGNORECASE)),
    ("chordtalent", re.compile(r"chordtalent", re.IGNORECASE)),
    ("prove-it", re.compile(r"prove-it", re.IGNORECASE)),
    ("case.edu", re.compile(r"case\.edu", re.IGNORECASE)),
    ("shelf-group", re.compile(r"shelf-group", re.IGNORECASE)),
    ("agent-rails/tools/gate", re.compile(r"agent-rails/tools/gate")),
    ("story-run", re.compile(r"story-run")),
    ("prod-evidence", re.compile(r"prod-evidence")),
    ("t3_setup_worktree", re.compile(r"t3_setup_worktree")),
    ("com.aneyman", re.compile(r"com\.aneyman", re.IGNORECASE)),
    ("tailf266ac", re.compile(r"tailf266ac", re.IGNORECASE)),
)


def _git_lines(*args: str) -> list[str]:
    result = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _is_never_quarantined(rel: str) -> bool:
    return rel in NEVER_QUARANTINE_EXACT or rel.startswith(NEVER_QUARANTINE_PREFIXES)


def _load_quarantine() -> tuple[dict[str, int], list[str]]:
    quarantine: dict[str, int] = {}
    errors: list[str] = []
    if not QUARANTINE_PATH.is_file():
        return quarantine, errors
    for lineno, raw in enumerate(QUARANTINE_PATH.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.rsplit(maxsplit=1)
        if len(parts) != 2 or not parts[1].isdigit():
            errors.append(f"{QUARANTINE_PATH.relative_to(ROOT)}:{lineno}: invalid entry (expected '<path> <max_leaks>')")
            continue
        rel, limit = parts[0], int(parts[1])
        if _is_never_quarantined(rel):
            errors.append(f"{QUARANTINE_PATH.relative_to(ROOT)}:{lineno}: core OSS path cannot be quarantined: {rel}")
            continue
        quarantine[rel] = limit
    return quarantine, errors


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


def _read_text(rel: str, staged: bool) -> str | None:
    if staged:
        result = subprocess.run(["git", "-C", str(ROOT), "show", f":{rel}"], capture_output=True, check=False)
        if result.returncode != 0:
            return None
        data = result.stdout
    else:
        path = ROOT / rel
        if not path.is_file():
            return None
        data = path.read_bytes()
    if b"\0" in data[:8192]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _scan_text(text: str) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for label, pattern in LEAK_PATTERNS:
            for _ in pattern.finditer(line):
                hits.append((lineno, label))
    return hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail on private host, path, or personal leaks in OSS files.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--all", action="store_true")
    group.add_argument("--staged", action="store_true")
    group.add_argument("--changed", action="store_true")
    parser.add_argument("--base", default="origin/main")
    args = parser.parse_args(argv)
    mode = "staged" if args.staged else "changed" if args.changed else "all"

    quarantine, errors = _load_quarantine()
    violations: list[str] = list(errors)
    quarantined_matches = 0
    quarantined_files = 0
    non_quarantined_matches = 0

    for rel in _target_files(mode, args.base):
        if rel in SELF_EXCLUDED:
            continue
        text = _read_text(rel, staged=(mode == "staged"))
        if text is None:
            continue
        hits = _scan_text(text)
        if not hits:
            continue
        if rel in quarantine and not _is_never_quarantined(rel):
            quarantined_files += 1
            quarantined_matches += len(hits)
            if len(hits) > quarantine[rel]:
                labels = sorted({label for _, label in hits})
                violations.append(
                    f"{rel}: quarantined Wave-3 file grew from {quarantine[rel]} to {len(hits)} leak(s) ({', '.join(labels)})"
                )
            continue
        non_quarantined_matches += len(hits)
        sample = ", ".join(f"L{ln}:{label}" for ln, label in hits[:5])
        extra = f" (+{len(hits) - 5} more)" if len(hits) > 5 else ""
        violations.append(f"{rel}: {len(hits)} OSS hygiene leak(s): {sample}{extra}")

    for line in violations:
        print(f"oss-hygiene: {line}", file=sys.stderr)
    print(
        f"oss-hygiene: {non_quarantined_matches} non-quarantined leak(s) "
        f"({quarantined_matches} quarantined across {quarantined_files} Wave-3 file(s))"
    )
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
