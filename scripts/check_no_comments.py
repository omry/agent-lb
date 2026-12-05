#!/usr/bin/env python3
from __future__ import annotations

import argparse
import io
import re
import subprocess
import sys
import tokenize
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
VENDORED = re.compile(r"(^|/)(vendor|node_modules|dist|build|\.venv)/")
EXTENSIONS = {".py", ".sh"}
HASH_NAMES = {"Dockerfile", "Containerfile", "Makefile", "GNUmakefile", "Caddyfile"}
ALIASES = {".bash": ".sh", ".zsh": ".sh", ".mk": ".sh", ".pyi": ".py"}

DIRECTIVE = re.compile(
    r"""^(?:
      noqa(?::\s*[A-Z]+[0-9]+(?:\s*,\s*[A-Z]+[0-9]+)*)?
    | type:\s*ignore(?:\[[\w\-, ]+\])?
    | (?:pyrefly|ty):\s*ignore\s*(?:\[[\w\-, ]+\])?
    | pyright:\s*[\w\-=, \[\]]+
    | mypy:\s*[\w\-=, ]+
    | pragma:\s*no\s+(?:cover|branch)
    | fmt:\s*(?:skip|off|on)
    | isort:\s*(?:skip|skip_file|off|on)
    | shellcheck(?:\s+(?:disable|enable|source|shell|external-sources)=\S+)+
    | (?:eslint|oxlint)-(?:disable|enable)(?:-next-line|-line)?(?:\s+[\w@/\-]+(?:\s*,\s*[\w@/\-]+)*)?
    | stylelint-(?:disable|enable)(?:-next-line|-line)?(?:\s+[\w@/\-]+(?:\s*,\s*[\w@/\-]+)*)?
    | biome-ignore(?:-all|-start|-end)?\s+lint/\S+:\s*\S.*
    | @ts-(?:ignore|expect-error|nocheck|check)
    | @(?:vitest|jest)-environment\s+[\w\-]+
    | (?:istanbul|c8|v8)\s+ignore(?:\s+(?:next|else|if|start|stop|file))?
    | prettier-ignore
    | swiftlint:(?:disable|enable)(?::next|:this|:previous)?(?:\s+[\w]+)+
    | swift-tools-version:\s*[\d.]+
    | /\s*<reference\s+(?:types|path|lib)="[^"]+"\s*/>
    | (?:syntax|escape|check)=\S+
    | -\*-\s*coding[:=]\s*[\w\-]+\s*-\*-
    | SPDX-License-Identifier:\s*\S.*
    | Copyright\s.*
    | @generated\b.*
    | .*\b(?:auto-?)?generated\b.*\bdo\s+not\s+edit\b.*
    )$""",
    re.X | re.I,
)
GENERATED_HEADER = re.compile(r"@generated\b|\b(?:auto-?)?generated\b.*\bdo\s+not\s+edit\b", re.I)
GENERATED_BY = re.compile(r"\bgenerated\s+by\s+[`\"']?([\w./\-]+)", re.I)
FIX = "delete it, and fix the hack it excuses or encode its constraint as a type, runtime check or lint rule"


def _comments(text: str, suffix: str):
    if suffix == ".py":
        try:
            tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
        except tokenize.TokenError:
            return
        for tok in tokens:
            if tok.type == tokenize.COMMENT:
                yield tok.start[0], tok.end[0], tok.string[1:]
        return
    if suffix == ".sh":
        for idx, line in enumerate(text.splitlines(), 1):
            stripped = line.lstrip()
            if stripped.startswith("#"):
                yield idx, idx, stripped[1:]


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def tracked(staged: bool) -> dict[str, bytes]:
    if not staged:
        names = git("ls-files", "-z", "--cached", "--others", "--exclude-standard").decode().split("\0")
        return {name: (ROOT / name).read_bytes() for name in names if name and (ROOT / name).is_file()}
    entries = [entry.split("\t", 1) for entry in git("ls-files", "-s", "-z").decode().split("\0") if entry]
    blobs = {path: meta.split()[1] for meta, path in entries if meta.startswith("100")}
    batch = subprocess.run(
        ["git", "-C", str(ROOT), "cat-file", "--batch"],
        input="".join(f"{sha}\n" for sha in blobs.values()).encode(),
        capture_output=True,
        check=True,
    ).stdout
    contents, cursor = {}, 0
    for path in blobs:
        header_end = batch.index(b"\n", cursor)
        size = int(batch[cursor:header_end].split()[2])
        contents[path] = batch[header_end + 1 : header_end + 1 + size]
        cursor = header_end + 1 + size + 1
    return contents


def language(path: str, text: str) -> str | None:
    pure = PurePosixPath(path)
    suffix = ALIASES.get(pure.suffix, pure.suffix)
    if suffix in EXTENSIONS:
        return suffix
    if pure.name in HASH_NAMES or pure.name.startswith(("Dockerfile.", "Containerfile.")):
        return ".sh"
    if not pure.suffix and text.startswith("#!"):
        return ".py" if "python" in text.splitlines()[0] else ".sh"
    return None


def generated(text: str, files: dict[str, bytes]) -> bool:
    header = "\n".join(text.splitlines()[:3])
    if GENERATED_HEADER.search(header):
        return True
    match = GENERATED_BY.search(header)
    return bool(match) and match.group(1) in files


def allowed(body: str, line: int) -> bool:
    text = body.strip()
    if line == 1 and text.startswith("!"):
        return True
    parts = [part.strip(" \t*") for part in re.split(r"\s#\s*", text)]
    return all(DIRECTIVE.match(part) for part in parts if part)


def violations(files: dict[str, bytes]):
    for path in sorted(files):
        if VENDORED.search(path):
            continue
        try:
            text = files[path].decode("utf-8")
        except UnicodeDecodeError:
            continue
        suffix = language(path, text)
        if suffix is None or generated(text, files):
            continue
        for first, _last, body in _comments(text, suffix):
            if allowed(body, first):
                continue
            yield f"{path}:{first}: comment outside the keep list (shebang, license, lint/type directive, generated marker); fix: {FIX}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Refuse every code comment outside the keep list.")
    parser.add_argument("--staged", action="store_true")
    args = parser.parse_args()
    found = list(violations(tracked(args.staged)))
    for line in found:
        print(line, file=sys.stderr)
    if found:
        print(f"no-comments: {len(found)} comment(s) refused", file=sys.stderr)
        print(
            "next: delete each listed comment; keep only shebangs, licenses, lint/type directives and generated markers",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
