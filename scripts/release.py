from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path


def version_plan(expected: str) -> dict[str, str]:
    from packaging.version import Version

    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    version = Version(project["version"])
    if (
        project["name"] != "agent-lb"
        or expected != str(version)
        or version.local
        or project["version"].strip() != project["version"]
    ):
        raise SystemExit(f"Expected agent-lb {expected}, found {project['name']} {version}")

    tree = ast.parse(Path("app/__init__.py").read_text())
    versions = [
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets)
    ]
    frontend = json.loads(Path("frontend/package.json").read_text())["version"]
    if versions != [project["version"]] or frontend != project["version"]:
        raise SystemExit("Version mismatch between pyproject.toml, app/__init__.py and frontend/package.json")
    return {
        "version": expected,
        "tag": f"v{expected}",
        "prerelease": str(version.is_prerelease).lower(),
    }


def check_tags(expected: str) -> list[str]:
    from packaging.version import InvalidVersion, Version

    version = Version(expected)
    candidates = [version]
    if version.is_prerelease:
        candidates.append(Version(version.base_version))
    tags = subprocess.run(
        ["git", "for-each-ref", "--format=%(refname:strip=2)", "refs/tags/v*"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    for tag in tags:
        try:
            tagged_version = Version(tag[1:])
        except InvalidVersion:
            continue
        if tagged_version in candidates:
            raise SystemExit(f"Existing tag {tag} conflicts with version {expected}. Prepare a new version.")
    return [str(candidate) for candidate in candidates]


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def manifest(version: str) -> dict[str, str]:
    stem = f"agent_lb-{version}"
    wheel = Path("dist") / f"{stem}-py3-none-any.whl"
    sdist = Path("dist") / f"{stem}.tar.gz"
    files = {p for p in Path("dist").iterdir() if p.name != ".gitignore"}
    if files != {wheel, sdist} or any(p.is_symlink() or not p.is_file() for p in files):
        raise SystemExit(f"Expected only {wheel} and {sdist} in dist/")

    with zipfile.ZipFile(wheel) as archive:
        wheel_info = archive.read(f"{stem}.dist-info/METADATA")
    with tarfile.open(sdist, "r:gz") as source:
        info = source.extractfile(f"{stem}/PKG-INFO")
        if info is None:
            raise SystemExit("Missing source distribution metadata")
        source_info = info.read()
    for metadata in (wheel_info, source_info):
        headers = BytesParser().parsebytes(metadata, headersonly=True)
        if headers.get_all("Name") != ["agent-lb"] or headers.get_all("Version") != [version]:
            raise SystemExit(f"Distribution metadata does not match agent-lb {version}")
    return {path.name: digest(path) for path in (wheel, sdist)}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("plan", "check-tags", "manifest", "verify"))
    parser.add_argument("version")
    args = parser.parse_args()
    if args.command == "plan":
        for name, value in version_plan(args.version).items():
            print(f"{name}={value}")
    elif args.command == "check-tags":
        print(*check_tags(args.version), sep="\n")
    elif args.command == "manifest":
        print(json.dumps(manifest(args.version), sort_keys=True))
    else:
        expected = json.loads(os.environ["MANIFEST"])
        release = json.load(sys.stdin)
        files = release["urls"]
        remote = {item["filename"]: item["digests"]["sha256"] for item in files}
        if (
            release["info"]["name"] != "agent-lb"
            or release["info"]["version"] != args.version
            or len(files) != 2
            or remote != expected
        ):
            raise SystemExit("PyPI files or digests differ from the release manifest")
        print(f"Verified both agent-lb {args.version} distributions on PyPI")


if __name__ == "__main__":
    main()
