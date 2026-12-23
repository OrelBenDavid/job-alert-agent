import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


@pytest.fixture(autouse=True)
def _no_real_pacing(monkeypatch):
    """Workday fetches are spaced seconds apart in production; the tests that
    mock those requests should not sleep for it."""
    import throttle
    monkeypatch.setattr(throttle, "MIN_INTERVAL_SECONDS", 0)
