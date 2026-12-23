from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def invoke(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, ROOT / "scripts/news.py", *args], cwd=root, capture_output=True, text=True)


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    shutil.copy(ROOT / "pyproject.toml", tmp_path)
    (tmp_path / "NEWS.md").write_text("# News\n\n<!-- TOWNCRIER -->\n\n## 0.1.0 (2025-01-01)\n\nOld notes.\n")
    (tmp_path / "news").mkdir()
    (tmp_path / "news/.gitkeep").touch()
    return tmp_path


@pytest.mark.parametrize(
    ("filename", "body"),
    [
        ("12.unknown", "Unknown."),
        ("12.bugfix.md", "Extra extension."),
        ("name.config", "Missing number."),
        ("13.feature", "  "),
        ("14.config", "First.\nSecond."),
        ("+slug.docs", "## Title"),
    ],
)
def test_invalid_fragment(checkout, filename, body):
    (checkout / "news" / filename).write_text(body)
    result = invoke(checkout, "check")
    assert result.returncode != 0 and filename in result.stderr


def test_prepare_and_extract_news(checkout):
    news = checkout / "news"
    (news / "12.bugfix").write_text("First fix.")
    (news / "12.bugfix.1").write_text("Second fix.")
    (news / "+example.config").write_text("New setting.")
    subprocess.run(["git", "init", "--quiet"], cwd=checkout, check=True)
    subprocess.run(["git", "add", "news"], cwd=checkout, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Release Test",
            "-c",
            "user.email=release@example.test",
            "commit",
            "--no-gpg-sign",
            "-qm",
            "fixture",
        ],
        cwd=checkout,
        check=True,
    )
    assert invoke(checkout, "check").returncode == 0
    candidate = invoke(checkout, "prepare", "0.2.0rc1")
    assert candidate.returncode == 0, candidate.stderr
    assert (news / "12.bugfix").exists()
    assert invoke(checkout, "prepare", "0.2.0rc1").returncode != 0
    assert invoke(checkout, "extract", "0.2.0").returncode != 0
    stable = invoke(checkout, "prepare", "0.2.0")
    assert stable.returncode == 0, stable.stderr
    assert list(news.iterdir()) == [news / ".gitkeep"]
    assert invoke(checkout, "check").returncode == 0
    assert invoke(checkout, "extract", "0.2.0rc1").returncode != 0
    release = invoke(checkout, "extract", "0.2.0")
    assert release.returncode == 0, release.stderr
    assert release.stdout.count("First fix.") == release.stdout.count("Second fix.") == 1
    assert "New setting." in release.stdout
    assert "https://github.com/rails-so/agent-lb/issues/12" in release.stdout
    assert "https://pypi.org/project/agent-lb/0.2.0/" in release.stdout
    assert "Old notes." not in release.stdout
    assert "Old notes." in (checkout / "NEWS.md").read_text()


def test_empty_release_section(checkout):
    history = checkout / "NEWS.md"
    history.write_text(history.read_text().replace("Old notes.", ""))
    assert invoke(checkout, "extract", "0.1.0").returncode != 0
