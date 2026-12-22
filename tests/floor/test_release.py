from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/release.py"


def invoke(root: Path, command: str, version: str, *, manifest=None, publication=None):
    return subprocess.run(
        [sys.executable, SCRIPT, command, version],
        cwd=root,
        input=json.dumps(publication),
        env={**os.environ, "MANIFEST": json.dumps(manifest)},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    ("source", "normalized", "prerelease"),
    [("0.1.0", "0.1.0", "false"), ("1.2.0-beta.3", "1.2.0b3", "true"), ("0.2.0-rc.1", "0.2.0rc1", "true")],
)
def test_release_plan_checks_source_versions(tmp_path, source, normalized, prerelease):
    (tmp_path / "app").mkdir()
    (tmp_path / "frontend").mkdir()
    (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "agent-lb"\nversion = "{source}"\n')
    (tmp_path / "app/__init__.py").write_text(f'__version__ = "{source}"')
    frontend = tmp_path / "frontend/package.json"
    frontend.write_text(json.dumps({"version": source}))
    result = invoke(tmp_path, "plan", normalized)
    assert result.returncode == 0, result.stderr
    assert dict(line.split("=", 1) for line in result.stdout.splitlines()) == {
        "version": normalized,
        "tag": f"v{normalized}",
        "prerelease": prerelease,
    }
    assert invoke(tmp_path, "plan", "0.0.1").returncode != 0
    frontend.write_text('{"version": "0.0.2"}')
    assert invoke(tmp_path, "plan", normalized).returncode != 0


def test_release_checks_candidate_and_final_tags(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "codex-lb"\nversion = "0.1.1"\n')
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "tag.gpgSign", "false"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Release Test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "release@example.test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "pyproject.toml"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "fixture"], cwd=tmp_path, check=True)
    for tag in ("v0.1.1", "v0.2", "v1.20.0-beta.3", "vendor"):
        subprocess.run(["git", "tag", tag], cwd=tmp_path, check=True)

    for version, tag in (
        ("0.1.1", "v0.1.1"),
        ("1.20.0b3", "v1.20.0-beta.3"),
        ("0.1.1b1", "v0.1.1"),
        ("0.2.0rc1", "v0.2"),
    ):
        result = invoke(tmp_path, "check-tags", version)
        assert result.returncode != 0 and f"Existing tag {tag} " in result.stderr
    for version, expected in (
        ("0.1.0", ["0.1.0"]),
        ("1.20.0rc1", ["1.20.0rc1", "1.20.0"]),
        ("1.20.0", ["1.20.0"]),
    ):
        result = invoke(tmp_path, "check-tags", version)
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == expected


def test_release_manifest_checks_distribution_contents_and_publication(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    metadata = b"Name: agent-lb\nVersion: 0.1.0\n"
    sdist = dist / "agent_lb-0.1.0.tar.gz"
    wheel = dist / "agent_lb-0.1.0-py3-none-any.whl"
    with tarfile.open(sdist, "w:gz") as source:
        info = tarfile.TarInfo("agent_lb-0.1.0/PKG-INFO")
        info.size = len(metadata)
        source.addfile(info, io.BytesIO(metadata))
    assert invoke(tmp_path, "manifest", "0.1.0").returncode != 0
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("agent_lb-0.1.0.dist-info/METADATA", metadata)
    result = invoke(tmp_path, "manifest", "0.1.0")
    assert result.returncode == 0, result.stderr
    files = json.loads(result.stdout)
    assert files == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (wheel, sdist)}
    urls = [{"filename": name, "digests": {"sha256": digest}} for name, digest in files.items()]

    def verify(items):
        publication = {"info": {"name": "agent-lb", "version": "0.1.0"}, "urls": items}
        return invoke(tmp_path, "verify", "0.1.0", manifest=files, publication=publication).returncode

    assert verify(urls) == 0
    assert verify(urls[:1]) != 0
    assert verify(urls + urls[:1]) != 0
    urls[0]["digests"]["sha256"] = "0" * 64
    assert verify(urls) != 0
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("agent_lb-0.1.0.dist-info/METADATA", b"Name: agent-lb\nVersion: 0.1.1\n")
    assert invoke(tmp_path, "manifest", "0.1.0").returncode != 0
