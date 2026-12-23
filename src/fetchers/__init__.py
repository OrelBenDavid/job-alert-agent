# -*- coding: utf-8 -*-
"""
The one dispatcher in the project: fetch_type -> module. That's all there
is - no slug->function mapping and no companies.json. A new company on an
existing platform/strategy doesn't touch this file at all, it only adds
profiles/<slug>.json.

This module also owns the run's CONCURRENCY, for one reason: fetching is the
only phase of a run that is safe to parallelise. Everything downstream of it
- the diff, the state write, the filter chain, the Telegram send - stays
strictly sequential in run.py, so none of the ordering guarantees that
pipeline depends on are affected by anything here. See fetch_all.
"""

from __future__ import annotations   # see models.py - `X | None` on 3.9 too

import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass

from models import Job
from . import api as _api
from . import html as _html
from . import browser as _browser

_FETCH_TYPE_DISPATCH = {
    "api": _api.fetch,
    "html": _html.fetch,
    "playwright": _browser.fetch,
}

# Two pools, not one, because the two kinds of fetch are limited by opposite
# resources and a single pool would have to be sized for the worse of them.
#
#   network (api/html) - one or a few `requests` calls, a few hundred KB of
#     RAM, essentially all of it spent waiting on a socket. Cheap enough to
#     run wide; the only real ceiling is politeness to the remote host.
#
#     *** That ceiling changed at 145 companies and the old note here was
#     wrong. *** This comment used to say "each company here is a DIFFERENT
#     host", which was true of three companies and is not true now: 105 of the
#     145 profiles are Comeet customers and every one of them resolves to
#     www.comeet.co, with a further 28 on boards-api.greenhouse.io. So this
#     pool is not 12 polite requests to 12 strangers - it is a sustained 12-way
#     burst at two hosts.
#
#     Measured, three separate full runs plus a dedicated burst test: 105/105
#     Comeet endpoints returned 200 at 12 workers, no 429 and no throttling.
#     That is the evidence for leaving the number at 12. It is NOT evidence
#     about a GitHub Actions runner, whose egress IPs are shared and far more
#     likely to be rate-limited than a home connection - that stays unverified
#     until the first scheduled run.
#
#     If Comeet does start throttling, it surfaces as an HTTP error per
#     company, which is a loud failure reaching a maintenance alert after two
#     consecutive runs - not a silent zero. The fix would be lowering this
#     number, which needs no code change (JOB_ALERT_NETWORK_WORKERS).
#
#   browser (playwright) - a whole Chromium per company, hundreds of MB and
#     a real CPU share. A GitHub-hosted runner on a private repo is 2 vCPU /
#     7 GB, so this has to stay small. Oversubscribing it does not merely run
#     slower: contention pushes the first-page selector wait past its budget,
#     which is exactly the failure browser.ListingNeverRendered exists to
#     catch. Measured: 3 concurrent Chromiums against careers.wix.com on a
#     4-core laptop turned a healthy 16-job fetch into 0 jobs on all three.
#
# Both are env-overridable so the numbers can be tuned from the workflow
# file without a code change - the runner's size is a deployment fact, not a
# property of the code.
DEFAULT_NETWORK_WORKERS = 12
DEFAULT_BROWSER_WORKERS = 2

_BROWSER_FETCH_TYPES = ("playwright",)

# Platforms whose customers all share one rate limit. They get a third pool of
# exactly one worker - see throttle.py for the measurement behind it.
_PACED_PLATFORMS = ("workday",)


def _is_paced(profile) -> bool:
    raw = getattr(profile, "raw", None) or {}
    return (raw.get("api") or {}).get("platform") in _PACED_PLATFORMS


@dataclass
class FetchOutcome:
    """What one company's fetch produced. Exactly one of jobs/error is set.

    The error is CARRIED rather than raised, because a pool that propagated
    the first exception would abandon the other 99 companies' results. run.py
    re-raises it into its existing per-company handler, so one company's dead
    selector still costs only that company."""
    slug: str
    jobs: list[Job] | None
    error: Exception | None
    seconds: float

    @property
    def ok(self) -> bool:
        return self.error is None


def _workers(env_name: str, default: int) -> int:
    """Reads a worker count from the environment, clamped to at least 1.

    A bad value falls back to the default rather than raising: a typo in a
    workflow env var must not be able to take a scheduled run down."""
    try:
        return max(1, int(os.environ.get(env_name, default)))
    except (TypeError, ValueError):
        return default


def fetch_jobs(profile) -> list[Job]:
    """The single-company entry point. profile is a src.profiles.Profile.
    Raises NotImplementedError if fetch_type is unknown - shouldn't happen in
    practice since profiles.py already validates this at load time, but the
    double check is cheap and prevents odd silent behavior if something
    changed between the two stages."""
    handler = _FETCH_TYPE_DISPATCH.get(profile.fetch_type)
    if handler is None:
        raise NotImplementedError(
            f"{profile.slug}: unknown fetch_type: {profile.fetch_type!r}")
    return handler(profile)


def _fetch_one(profile) -> FetchOutcome:
    """Runs one company's fetch and captures its result or its exception.

    Nothing in here touches shared state - no state file, no counters, no
    Telegram. That is what makes the pool safe, and it is worth keeping true:
    anything added to this function has to be thread-safe, whereas anything
    added to run.py's sequential loop does not."""
    started = time.time()
    try:
        jobs = fetch_jobs(profile)
        return FetchOutcome(profile.slug, jobs, None, time.time() - started)
    except Exception as e:
        return FetchOutcome(profile.slug, None, e, time.time() - started)


def fetch_all(profiles, deadline: float | None = None) -> dict[str, FetchOutcome]:
    """Fetches every company concurrently. Returns outcomes keyed by slug.

    `deadline` is an absolute time.monotonic() value. Companies whose fetch
    hasn't STARTED by then are cancelled and simply left out of the returned
    dict - the caller reports them as skipped, not as failures. That
    distinction matters: a skipped company must not bump its failure counter
    or trigger a maintenance alert, because nothing about it went wrong.

    Why a deadline exists at all: the workflow kills the job at 20 minutes,
    and a killed job never reaches the "Commit updated state" step, so every
    state write the run had already made is thrown away and the next run
    repeats the same work into the same wall. Finishing early with most of
    the companies done, and saying which ones were not, is strictly better
    than finishing none of them.

    *** Why only this phase is concurrent ***

    A run's cost is almost entirely this loop - a browser company measures
    ~30s against ~1s for an API one - and every company is an independent
    call to a different host, so it is embarrassingly parallel. Everything
    after it is not: the state write, the filter chain's counters and the
    Telegram send are all shared, ordered, or rate-limited. Parallelising
    only the fetch buys nearly all of the wall-clock win at none of that
    risk, and leaves run.py's documented ordering (state written BEFORE
    filtering, a failed send fatal) reading exactly as it did.

    The caller iterates its own profile list to consume this dict, so results
    are still PROCESSED in profile order however the pool happened to
    schedule them. Logs, state writes and alert order stay deterministic and
    reviewable; only the waiting overlaps.
    """
    if not profiles:
        return {}

    browser = [p for p in profiles if p.fetch_type in _BROWSER_FETCH_TYPES]
    paced = [p for p in profiles
             if p.fetch_type not in _BROWSER_FETCH_TYPES and _is_paced(p)]
    network = [p for p in profiles
               if p.fetch_type not in _BROWSER_FETCH_TYPES and not _is_paced(p)]

    # If only the first few get through before the limit bites, a fixed order
    # would starve the same companies on every run.
    random.shuffle(paced)

    n_workers = min(_workers("JOB_ALERT_NETWORK_WORKERS", DEFAULT_NETWORK_WORKERS),
                    max(1, len(network)))
    b_workers = min(_workers("JOB_ALERT_BROWSER_WORKERS", DEFAULT_BROWSER_WORKERS),
                    max(1, len(browser)))

    started = time.time()
    outcomes: dict[str, FetchOutcome] = {}
    timed_out = False

    # The pools run AT THE SAME TIME, not one after the other: the
    # network pool is idle on a socket while the browser pool is busy on the
    # CPU, so overlapping them is close to free and saves the whole cheaper
    # phase's wall clock.
    with ThreadPoolExecutor(max_workers=n_workers,
                            thread_name_prefix="fetch-net") as net_pool, \
         ThreadPoolExecutor(max_workers=b_workers,
                            thread_name_prefix="fetch-browser") as browser_pool, \
         ThreadPoolExecutor(max_workers=1,
                            thread_name_prefix="fetch-paced") as paced_pool:
        futures = [net_pool.submit(_fetch_one, p) for p in network]
        futures += [browser_pool.submit(_fetch_one, p) for p in browser]
        futures += [paced_pool.submit(_fetch_one, p) for p in paced]

        for index, future in enumerate(futures):
            remaining = None if deadline is None else deadline - time.monotonic()
            try:
                outcome = future.result(timeout=remaining)  # _fetch_one never
                outcomes[outcome.slug] = outcome            # raises - it carries
            except FutureTimeoutError:
                # Out of budget. Whatever is still queued is dropped; whatever
                # is mid-flight cannot be interrupted (there is no safe way to
                # kill a thread holding a Chromium), so the pool's own
                # shutdown still waits for those - which is why the deadline
                # has to sit well inside the workflow's timeout, not at it.
                timed_out = True
                dropped = sum(1 for f in futures[index:] if f.cancel())
                print(f"[fetch] deadline reached; {dropped} companies were "
                      "not started and are skipped this run (not counted as "
                      "failures)", file=sys.stderr)
                break

    # *** Harvest what the deadline interrupted, rather than discarding it ***
    #
    # Breaking out of the loop above stops CONSUMING results, not producing
    # them: the `with` block's shutdown still waits for every future that was
    # already running, and any that were queued behind an already-finished one
    # may have completed too. All of that work was paid for - the requests went
    # out, the responses came back - and it used to be thrown away, so those
    # companies were reported as "not fetched" and re-fetched from scratch on
    # the next run.
    #
    # Reaching this point means the pools have shut down, so every future is
    # now either done or cancelled and .result() cannot block.
    if timed_out:
        recovered = 0
        for future in futures:
            if future.cancelled() or not future.done():
                continue
            outcome = future.result()      # _fetch_one carries errors, never raises
            if outcome.slug not in outcomes:
                outcomes[outcome.slug] = outcome
                recovered += 1
        if recovered:
            print(f"[fetch] {recovered} companies finished after the deadline "
                  "and are kept rather than discarded", file=sys.stderr)

    elapsed = time.time() - started
    failed = sum(1 for o in outcomes.values() if not o.ok)
    slowest = (max(outcomes.values(), key=lambda o: o.seconds)
               if outcomes else None)   # everything cancelled - possible now
    slowest_note = (f"slowest {slowest.slug} {slowest.seconds:.1f}s"
                    if slowest else "nothing completed")
    print(f"[fetch] {len(outcomes)}/{len(profiles)} companies in {elapsed:.1f}s "
          f"({len(network)} network x{n_workers}, {len(browser)} browser "
          f"x{b_workers}, {len(paced)} paced x1); {failed} failed; {slowest_note}", file=sys.stderr)

    return outcomes
