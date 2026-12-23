import re
import tomllib
from pathlib import Path

import nox


@nox.session(venv_backend="uv")
def bump(session: nox.Session) -> None:
    """Set the release version or increment major, minor or patch."""
    if len(session.posargs) != 1:
        session.error("Usage: nox -s bump -- major|minor|patch|VERSION")
    session.run("python", "scripts/news.py", "check")
    config = tomllib.loads(Path("pyproject.toml").read_text())
    target = session.posargs[0]
    if target in {"major", "minor", "patch"}:
        args = [target]
    else:
        if not re.fullmatch(config["tool"]["bumpversion"]["parse"], target, re.VERBOSE):
            session.error("Expected major, minor, patch or a version such as 0.2.0 or 0.2.0-rc.1")
        args = ["--new-version", target]
    session.install("bump-my-version==1.8.8", "packaging==26.2", *config["dependency-groups"]["news"])
    version = target
    if target in {"major", "minor", "patch"}:
        version = session.run(
            "bump-my-version", "show", "--increment", target, "new_version", silent=True
        ).strip()
    if not Path(".sl").exists():
        session.run("python", "scripts/release.py", "check-tags", version)
    session.run("bump-my-version", "bump", *args)
    session.run("uv", "lock", external=True)
    version = session.run("uv", "version", "--short", external=True, silent=True).strip()
    session.run("python", "scripts/release.py", "plan", version)
    session.run("python", "scripts/news.py", "prepare", version)
