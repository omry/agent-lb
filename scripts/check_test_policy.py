#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
SUFFIXES = {".py", ".js", ".ts", ".mjs", ".tsx", ".jsx", ".cjs", ".mts", ".cts"}


def _git(*args: str) -> bytes:
    result = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, check=False)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip())
    return result.stdout


def _ref_exists(ref: str) -> bool:
    result = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--verify", f"{ref}^{{commit}}"], capture_output=True, check=False)
    return result.returncode == 0


def _source(ref: str | None, path: str) -> str:
    if ref is None:
        return (ROOT / path).read_text(encoding="utf-8")
    try:
        return _git("show", f"{ref}:{path}").decode("utf-8")
    except UnicodeError as error:
        raise ValueError(f"{path}: cannot classify invalid UTF-8") from error


def _is_test_file(path: str) -> bool:
    p = PurePosixPath(path)
    return (
        re.fullmatch(r"test_.*\.py|.*_test\.py|.*\.(?:test|spec)\..+", p.name) is not None
        or (p.suffix in SUFFIXES and bool({"tests", "__tests__"} & set(p.parts)))
    )


def _is_helper(path: str) -> bool:
    p = PurePosixPath(path)
    return bool({"tests", "__tests__", "floor"} & set(p.parts)) or p.name == "conftest.py"


def _tracked(ref: str) -> set[str]:
    return {os.fsdecode(p) for p in _git("ls-tree", "-rz", "--name-only", ref).split(b"\0") if p}


def _python_mocks(path: str, body: str) -> list[str]:
    tree = ast.parse(body, filename=path)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                if item.name.split(".")[0] in {"mock", "pytest_mock"} or item.name.startswith("unittest.mock"):
                    hits.append(f"line {node.lineno}: mock import {item.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for item in node.names:
                full = f"{mod}.{item.name}" if mod else item.name
                if full.split(".")[0] in {"mock", "pytest_mock"} or full.startswith("unittest.mock"):
                    hits.append(f"line {node.lineno}: mock import {full}")
        elif isinstance(node, ast.arg) and node.arg == "mocker":
            hits.append(f"line {node.lineno}: mocker fixture")
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "monkeypatch" and node.attr in {"setattr", "delattr"}:
                hits.append(f"line {node.lineno}: monkeypatch.{node.attr}")
    return hits


def _python_in_process_imports(path: str, body: str, files: set[str]) -> list[str]:
    tree = ast.parse(body, filename=path)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [item.name for item in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parent = list(PurePosixPath(path).parent.parts)
                count = node.level - 1
                target = parent[: len(parent) - count] if count <= len(parent) else []
                if node.module:
                    target += node.module.split(".")
                if not _is_helper("/".join(target)):
                    hits.append(f"line {node.lineno}: relative import of repo code")
                continue
            names = [node.module or ""]
        else:
            continue
        roots = [str(folder) + "/" for folder in PurePosixPath(path).parents if str(folder) != "."]
        prefixes = ["", "src/", *roots, *(root + "src/" for root in roots)]
        for name in names:
            top = name.split(".")[0]
            for prefix in prefixes:
                candidates = (
                    prefix + name.replace(".", "/") + ".py",
                    prefix + name.replace(".", "/") + "/__init__.py",
                )
                package = prefix + top + "/"
                if any(p in files and not _is_helper(p) for p in candidates) or any(
                    p.startswith(package) and not _is_helper(p) for p in files
                ):
                    hits.append(f"line {node.lineno}: in-process import {name}")
                    break
    return hits


def _js_mocks(body: str) -> list[str]:
    pattern = r"""\b(?:jest|vi)\.(?:mock|fn|spyOn)\s*\(|\bmock\.module\s*\(|["']sinon["']"""
    return [f"mock {match[0].strip()}" for match in re.finditer(pattern, body)]


def _removed_fragments(diff: list[str]) -> dict[str | None, list[str]]:
    fragments: dict[str | None, list[str]] = {}
    path: str | None = None
    run: list[str] = []
    for line in _git("diff", "--no-renames", "--unified=0", *diff, "--").decode(errors="replace").splitlines():
        if line.startswith("--- "):
            path = line[6:] if line.startswith("--- a/") else None
        if line.startswith("-") and not line.startswith("--- "):
            run.append(line[1:])
        elif run:
            fragments.setdefault(path, []).append("\n".join(run))
            run = []
    if run:
        fragments.setdefault(path, []).append("\n".join(run))
    return fragments


def _moved_block(path: str, block: str, removed: dict[str | None, list[str]]) -> bool:
    return any(
        "\n" + block + "\n" in "\n" + fragment + "\n"
        for origin, fragments in removed.items()
        if origin and origin != path and _is_test_file(origin)
        for fragment in fragments
    )


def _is_pure_python_move(path: str, body: str, removed: dict[str | None, list[str]]) -> bool:
    tree = ast.parse(body, filename=path)
    functions = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
    ]
    if not functions:
        return False
    lines = body.splitlines()
    for node in functions:
        start = min([node.lineno, *[d.lineno for d in node.decorator_list]]) - 1
        if not _moved_block(path, "\n".join(lines[start : node.end_lineno]), removed):
            return False
    return all(
        node in functions
        or isinstance(node, (ast.Import, ast.ImportFrom))
        or (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
        for node in tree.body
    )


def _check_added(paths: list[str], ref: str | None, files: set[str], removed: dict[str | None, list[str]]) -> list[str]:
    violations: list[str] = []
    for path in paths:
        if not _is_test_file(path):
            continue
        body = _source(ref, path)
        try:
            if path.endswith(".py"):
                if _is_pure_python_move(path, body, removed):
                    continue
                mocks = _python_mocks(path, body)
                in_process = _python_in_process_imports(path, body, files)
                if mocks:
                    violations.append(f"{path}: new mock/patch test ({mocks[0]}); verify against live app/CLI/HTTP")
                elif in_process and not path.startswith("tests/e2e/"):
                    violations.append(
                        f"{path}: new in-process unit test ({in_process[0]}); verify against live app/CLI/HTTP"
                    )
            else:
                mocks = _js_mocks(body)
                if mocks:
                    violations.append(f"{path}: new mock test ({mocks[0]}); verify against live app/CLI/HTTP")
        except SyntaxError as error:
            violations.append(f"{path}: invalid Python syntax: {error}")
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enforce test-audit policy against new mock/unit test files.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--staged", action="store_true")
    group.add_argument("--base", default=None)
    args = parser.parse_args(argv)

    try:
        if args.staged:
            ref = _git("write-tree").decode().strip()
            diff = ["--cached"]
            fields = _git("diff", "--name-status", "-z", "--no-renames", *diff, "--").split(b"\0")
            added = [
                os.fsdecode(fields[i + 1])
                for i in range(0, len(fields) - 1, 2)
                if fields[i].decode() == "A"
            ]
            violations = _check_added(added, ref, _tracked(ref), _removed_fragments(diff))
        else:
            base_ref = args.base
            if base_ref is None:
                if _ref_exists("origin/main"):
                    base_ref = "origin/main"
                elif _ref_exists("HEAD~1"):
                    base_ref = "HEAD~1"
            violations = []
            if base_ref and _ref_exists(base_ref):
                base = _git("merge-base", base_ref, "HEAD").decode().strip()
                if base != _git("rev-parse", "HEAD").decode().strip():
                    diff = [base, "HEAD"]
                    fields = _git("diff", "--name-status", "-z", "--no-renames", *diff, "--").split(b"\0")
                    added = [
                        os.fsdecode(fields[i + 1])
                        for i in range(0, len(fields) - 1, 2)
                        if fields[i].decode() == "A"
                    ]
                    violations.extend(_check_added(added, "HEAD", _tracked("HEAD"), _removed_fragments(diff)))
            untracked = [
                os.fsdecode(p)
                for p in _git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0")
                if p
            ]
            if untracked:
                violations.extend(_check_added(untracked, None, _tracked("HEAD"), {}))
        for violation in violations:
            print(f"test-policy: {violation}", file=sys.stderr)
        print(f"test-policy: {len(violations)} violation(s)")
        return 1 if violations else 0
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"test-policy: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
