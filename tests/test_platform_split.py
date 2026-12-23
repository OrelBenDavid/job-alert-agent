"""Workday is checked from a PC and everything else from GitHub. The two runs
must cover every company between them and never write the same file."""

import sys
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import run as run_mod
from profiles import load_enabled


def _run(monkeypatch, tmp_path, **env):
    """A normal run with every side effect mocked; returns the mocks and the
    slugs that were fetched."""
    for name in ("JOB_ALERT_ONLY_PLATFORMS", "JOB_ALERT_SKIP_PLATFORMS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    fetched = []
    mocks = {n: MagicMock() for n in ("process_commands", "save_stats")}
    for name, mock in mocks.items():
        monkeypatch.setattr(run_mod, name, mock)
    monkeypatch.setattr(run_mod.state_module, "RUN_STATE_PATH",
                        tmp_path / "run.json")
    monkeypatch.setattr(run_mod, "load_state",
                        lambda slug: {"last_success": "x", "jobs": {}})
    monkeypatch.setattr(run_mod, "fetch_all", lambda profiles, deadline: (
        fetched.extend(p.slug for p in profiles) or {}))
    run_mod._run_normal()
    return mocks, set(fetched)


def test_the_two_runs_cover_every_company_exactly_once(monkeypatch, tmp_path):
    _, github = _run(monkeypatch, tmp_path, JOB_ALERT_SKIP_PLATFORMS="workday")
    _, pc = _run(monkeypatch, tmp_path, JOB_ALERT_ONLY_PLATFORMS="workday")
    everyone = {p.slug for p in load_enabled()[0]}
    assert github | pc == everyone
    assert not github & pc
    assert "palo_alto_networks" in pc and "wix" in github


def test_with_neither_variable_set_everything_is_checked(monkeypatch, tmp_path):
    mocks, fetched = _run(monkeypatch, tmp_path)
    assert fetched == {p.slug for p in load_enabled()[0]}
    mocks["process_commands"].assert_called_once()
    mocks["save_stats"].assert_called_once()


def test_a_partial_run_leaves_shared_files_alone(monkeypatch, tmp_path):
    """Two processes reading Telegram commands would steal them from each
    other, and shared counters would conflict on every push."""
    mocks, _ = _run(monkeypatch, tmp_path, JOB_ALERT_ONLY_PLATFORMS="workday")
    mocks["process_commands"].assert_not_called()
    mocks["save_stats"].assert_not_called()
    assert run_mod.state_module.RUN_STATE_PATH.name == "run_partial.json"


def test_github_skips_what_the_pc_checks():
    workflow = (ROOT / ".github/workflows/check.yml").read_text(encoding="utf-8")
    script = (ROOT / "local/workday_check.py").read_text(encoding="utf-8")
    assert 'JOB_ALERT_SKIP_PLATFORMS: "workday"' in workflow
    assert 'JOB_ALERT_ONLY_PLATFORMS="workday"' in script
