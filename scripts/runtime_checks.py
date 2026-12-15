from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from scripts.runtime_tree import Paths, run


def verified(paths: Paths, want: str, state: dict) -> bool:
    receipt = os.environ.get("AGENT_LB_FOLLOW_CHECKED_REV")
    if receipt:
        try:
            file = Path(receipt)
            if not file.is_absolute() or any(
                file.resolve().is_relative_to(root.resolve()) for root in (paths.src, paths.stage, paths.runtime)
            ):
                raise RuntimeError("checked revision must be outside source, stage and runtime")
            return file.read_text().strip() == want
        except (OSError, UnicodeError):
            return False
    if state.get("check_retry_rev") == want and time.time() < state.get("check_retry_at", 0):
        return False
    state["check_retry_rev"] = want
    state["check_retry_at"] = time.time() + 60
    try:
        result = run(
            [
                "gh",
                "run",
                "list",
                "--workflow",
                "ci.yml",
                "--event",
                "push",
                "--branch",
                "main",
                "--commit",
                want,
                "--limit",
                "1",
                "--json",
                "headSha,status,conclusion",
            ],
            cwd=paths.src,
            timeout=15,
        )
        if result.returncode:
            raise RuntimeError("cannot read main CI status")
        runs = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("main CI status unavailable") from exc
    passed = runs == [{"headSha": want, "status": "completed", "conclusion": "success"}]
    if passed or not runs or runs[0].get("status") != "completed":
        state.pop("check_retry_rev", None)
        state.pop("check_retry_at", None)
    return passed
