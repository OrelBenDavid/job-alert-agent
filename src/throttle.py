# -*- coding: utf-8 -*-
"""
Pacing for hosts that rate-limit across ALL of their customers at once.

Every Workday tenant has its own hostname, which makes them look like
independent hosts. They are not: they share one Cloudflare front, and its rate
limit counts requests per client IP across the lot. From 2026-11-14 a run's
opening burst - 11 Workday companies fetched simultaneously - got a 429 for
about ten of them, on every run for over five weeks, while the same boards
answered 200 from a home connection.

So requests to these hosts go out one at a time with a gap between them, and a
429 is waited out rather than failed on. fetchers.fetch_all also runs these
companies on a single worker of their own, so that the waiting done here never
occupies the pool every other company is using.
"""

from __future__ import annotations   # see models.py - `X | None` on 3.9 too

import sys
import threading
import time
from urllib.parse import urlparse

_PACED_DOMAINS = ("myworkdayjobs.com",)

MIN_INTERVAL_SECONDS = 2.0

# Waits after successive 429s, used when the server sends no Retry-After.
BACKOFF_SECONDS = (15, 30, 60)

# The run-wide ceiling on time spent waiting out 429s. It is shared by all
# companies on purpose: if the runner's IP is blocked outright, eleven
# companies each retrying in full would take the run past the workflow's
# timeout, and a run killed there commits no state for anyone.
MAX_TOTAL_WAIT_SECONDS = 180

_lock = threading.Lock()
_last_request = float("-inf")
_waited = 0.0


def is_paced(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return any(host == d or host.endswith("." + d) for d in _PACED_DOMAINS)


def reset() -> None:
    """Restores a full wait budget. The state is per-process, i.e. per-run."""
    global _last_request, _waited
    _last_request, _waited = float("-inf"), 0.0


def _retry_after(response) -> float | None:
    """Retry-After in seconds. The HTTP-date form is ignored: the backoff
    ladder is a fine answer to it, and a misread clock is not."""
    try:
        return max(0.0, float(response.headers.get("Retry-After")))
    except (AttributeError, TypeError, ValueError):
        return None


def send(url: str, call):
    """Runs `call()` - a zero-argument function making one request to `url`.

    Unpaced hosts go straight through. For paced ones the final response is
    returned whatever its status, so a 429 that outlasts the retries reaches
    the caller's raise_for_status as an ordinary, visible fetch failure."""
    global _last_request, _waited
    if not is_paced(url):
        return call()

    with _lock:
        for attempt in range(len(BACKOFF_SECONDS) + 1):
            gap = MIN_INTERVAL_SECONDS - (time.monotonic() - _last_request)
            if gap > 0:
                time.sleep(gap)
            try:
                response = call()
            finally:
                _last_request = time.monotonic()

            if getattr(response, "status_code", None) != 429:
                return response
            if attempt == len(BACKOFF_SECONDS):
                return response

            asked = _retry_after(response)
            wait = BACKOFF_SECONDS[attempt] if asked is None else asked
            if _waited + wait > MAX_TOTAL_WAIT_SECONDS:
                print(f"[throttle] {urlparse(url).hostname}: 429, and waiting "
                      f"{wait:.0f}s more would exceed the run's "
                      f"{MAX_TOTAL_WAIT_SECONDS}s limit; giving up",
                      file=sys.stderr)
                return response
            print(f"[throttle] {urlparse(url).hostname}: 429, retrying in "
                  f"{wait:.0f}s (Retry-After: {asked})", file=sys.stderr)
            _waited += wait
            time.sleep(wait)
