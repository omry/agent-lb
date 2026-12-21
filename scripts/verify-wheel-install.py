from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path


def verify_install(wheel: Path, root: Path) -> None:
    venv = root / "venv"
    bin_dir = venv / "bin"
    python = bin_dir / "python"
    subprocess.run(["uv", "venv", "--python", "3.13", venv], cwd=root, check=True)
    subprocess.run(["uv", "pip", "install", "--python", python, wheel], cwd=root, check=True)
    subprocess.run(["uv", "pip", "check", "--python", python], cwd=root, check=True)

    env = {
        "HOME": str(root),
        "PATH": f"{bin_dir}{os.pathsep}{os.defpath}",
        "AGENT_LB_DATA_DIR": str(root),
    }

    def run(command: str, *args: str) -> None:
        print(f"Checking installed {command} {' '.join(args)}", flush=True)
        subprocess.run([bin_dir / command, *args], cwd=root, env=env, check=True)

    run("agent-lb", "--help")
    run("agent-lb-db", "upgrade", "head")
    run("agent-lb-db", "check")
    run("agent-lb-startup", "--no-write", "service", "--samples", "1")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: verify-wheel-install.py WHEEL")
    with tempfile.TemporaryDirectory(prefix="agent-lb-install-") as directory:
        verify_install(Path(sys.argv[1]).resolve(strict=True), Path(directory))
