from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from pathlib import Path

NEWS = Path("NEWS.md")
MARKER = "<!-- TOWNCRIER -->\n"


def fragments() -> list[Path]:
    config = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["tool"]["towncrier"]
    categories = {item["directory"] for item in config["type"]}
    paths = []
    for path in sorted(Path(config["directory"]).iterdir()):
        if path.name in config["ignore"]:
            continue
        match = re.fullmatch(r"(?:[1-9][0-9]*|\+[a-z0-9][a-z0-9-]*)\.([a-z_]+)(?:\.[1-9][0-9]*)?", path.name)
        if not match or match[1] not in categories or path.is_symlink() or not path.is_file():
            raise SystemExit(f"{path}: expected a news fragment such as news/123.bugfix")
        lines = path.read_text(encoding="utf-8").splitlines()
        if len(lines) != 1 or not lines[0].strip() or lines[0].lstrip().startswith(("#", "- ", "* ")):
            raise SystemExit(f"{path}: write one nonempty line without a heading or bullet")
        paths.append(path)
    return paths


def history() -> tuple[str, str]:
    text = NEWS.read_text(encoding="utf-8")
    if text.count(MARKER) != 1:
        raise SystemExit(f"Expected one Towncrier marker in {NEWS}")
    header, _, entries = text.partition(MARKER)
    return header + MARKER, entries.lstrip()


def prepare(version: str) -> None:
    from packaging.version import Version

    paths = fragments()
    header, entries = history()
    if re.search(rf"^## {re.escape(version)} ", entries, re.MULTILINE):
        raise SystemExit(f"{NEWS} already contains {version}")
    rendered = subprocess.check_output(
        [sys.executable, "-m", "towncrier", "build", "--draft", "--version", version], text=True
    )
    release_notes(version, rendered)
    if not Version(version).is_prerelease and paths:
        remove = ["sl", "remove"] if Path(".sl").is_dir() else ["git", "rm"]
        subprocess.run([*remove, "--", *paths], check=True)
    NEWS.write_text(f"{header}\n{rendered.rstrip()}\n\n{entries}", encoding="utf-8")


def release_notes(version: str, entries: str) -> str:
    first, _, _ = entries.partition("\n## ")
    title, _, body = first.partition("\n")
    if not re.fullmatch(rf"## {re.escape(version)} \(\d{{4}}-\d{{2}}-\d{{2}}\)", title) or not body.strip():
        raise SystemExit(f"Expected release notes for {version} at the top of {NEWS}")
    return f"{body.strip()}\n\n[Agent LB {version} on PyPI](https://pypi.org/project/agent-lb/{version}/)"


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    for name in ("prepare", "extract"):
        commands.add_parser(name).add_argument("version")
    args = parser.parse_args()
    if args.command == "check":
        history()
        print(f"Checked {len(fragments())} news fragments")
    elif args.command == "prepare":
        prepare(args.version)
    else:
        _, entries = history()
        print(release_notes(args.version, entries))


if __name__ == "__main__":
    main()
