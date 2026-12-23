# -*- coding: utf-8 -*-
"""
One Workday-only run on the user's own PC: pull, check, commit, push.

Started by workday_check.ps1, which supplies the Telegram credentials. Does
what check.yml does for everyone else, and the two never write the same file:
GitHub skips Workday (JOB_ALERT_SKIP_PLATFORMS) and this commits nothing but
state/seen, where a Workday-only run only touches Workday companies.
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PUSH_ATTEMPTS = 3


def log(message: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}", flush=True)


def git(*args: str) -> bool:
    """Runs git without ever prompting - nobody is there to answer."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    done = subprocess.run(["git", *args], cwd=REPO, env=env, text=True,
                          encoding="utf-8", errors="replace",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if done.returncode:
        log(f"git {args[0]} failed: {done.stdout.strip()}")
    return done.returncode == 0


def sync() -> bool:
    """Brings in GitHub's latest, keeping any state commit not yet pushed."""
    if git("pull", "--rebase", "--quiet"):
        return True
    subprocess.run(["git", "rebase", "--abort"], cwd=REPO,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return False


def main() -> int:
    # Leftovers of a run that was cut off. Discarded for the same reason a
    # killed GitHub run is: its alerts may never have been sent.
    if not git("checkout", "--quiet", "--", "state"):
        return 1
    # Also the "are we online" check. Offline must not count as eleven failures.
    if not sync():
        log("could not sync with GitHub; skipping this run")
        return 1

    env = dict(os.environ, JOB_ALERT_ONLY_PLATFORMS="workday", PYTHONUTF8="1",
               PYTHONDONTWRITEBYTECODE="1")
    env.pop("JOB_ALERT_SKIP_PLATFORMS", None)
    result = subprocess.run([sys.executable, "run.py"], cwd=REPO / "src", env=env)
    if result.returncode:
        log("the check failed; its state is discarded so nothing is lost")
        git("checkout", "--quiet", "--", "state")
        return result.returncode

    if not git("add", "state/seen"):
        return 1
    changed = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=REPO)
    if changed.returncode and not git(
            "-c", "user.name=job-alert-bot",
            "-c", "user.email=actions@users.noreply.github.com",
            "commit", "--quiet", "-m", "state update (workday, from PC) [skip ci]"):
        return 1

    for _ in range(PUSH_ATTEMPTS):
        if git("push", "--quiet"):
            log("done")
            return 0
        if not sync():       # GitHub's own run pushed first
            break
    log("could not push; the state commit is kept and goes out next run")
    return 1


if __name__ == "__main__":
    sys.exit(main())
