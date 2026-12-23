"""Two failures that looked like "no jobs" or "dead board" and were neither:
Workday's shared rate limit, and wix cards read before their data arrived."""

import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import fetchers
import throttle
from fetchers import api, browser
from profiles import load_all

URL = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/jobs/jobs"


class _Clock:
    def __init__(self):
        self.now, self.sleeps = 1000.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(throttle, "time", clock)
    monkeypatch.setattr(throttle, "MIN_INTERVAL_SECONDS", 2.0)
    throttle.reset()
    yield clock
    throttle.reset()


def _response(status, retry_after=None):
    r = requests.Response()
    r.status_code = status
    if retry_after is not None:
        r.headers["Retry-After"] = str(retry_after)
    return r


# --- throttle ---------------------------------------------------------------

def test_requests_are_spaced_across_tenants(clock):
    throttle.send(URL, lambda: _response(200))
    throttle.send(URL.replace("acme", "other"), lambda: _response(200))
    assert clock.sleeps == [throttle.MIN_INTERVAL_SECONDS]


def test_other_hosts_are_not_delayed_or_retried(clock):
    call = MagicMock(return_value=_response(429))
    throttle.send("https://www.comeet.co/x", call)
    throttle.send("https://notmyworkdayjobs.com/x", call)
    assert call.call_count == 2 and clock.sleeps == []


def test_a_429_is_retried_after_the_time_the_server_asks_for(clock):
    replies = iter([_response(429, 7), _response(200)])
    assert throttle.send(URL, lambda: next(replies)).status_code == 200
    assert clock.sleeps == [7]


def test_a_persistent_429_is_returned_not_hidden(clock):
    call = MagicMock(return_value=_response(429))
    assert throttle.send(URL, call).status_code == 429
    assert call.call_count == len(throttle.BACKOFF_SECONDS) + 1


def test_the_wait_budget_is_shared_by_the_whole_run(clock):
    """A blocked IP must not cost eleven companies a full set of retries."""
    for _ in range(11):
        throttle.send(URL, lambda: _response(429))
    waits = [s for s in clock.sleeps if s > throttle.MIN_INTERVAL_SECONDS]
    assert sum(waits) <= throttle.MAX_TOTAL_WAIT_SECONDS


def test_an_excessive_retry_after_gives_up_at_once(clock):
    call = MagicMock(return_value=_response(429, 3600))
    throttle.send(URL, call)
    assert call.call_count == 1 and clock.sleeps == []


def test_a_429_on_the_facets_raises_instead_of_walking_the_board(
        clock, monkeypatch):
    post = MagicMock(return_value=_response(429, 3600))
    monkeypatch.setattr(api.requests, "post", post)
    profile = SimpleNamespace(slug="acme", raw={"api": {
        "endpoint": URL, "israel_facet_auto": True, "fields": {}}})
    with pytest.raises(requests.HTTPError):
        api.fetch_workday(profile)
    assert post.call_count == 1


def test_workday_companies_never_overlap_and_others_still_run():
    lock, active, peak = threading.Lock(), [0], [0]

    def fetch(profile):
        if profile.slug.startswith("w"):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            threading.Event().wait(0.01)
            with lock:
                active[0] -= 1
        return []

    def profile(slug, platform):
        return SimpleNamespace(slug=slug, fetch_type="api",
                               raw={"api": {"platform": platform}})

    profiles = ([profile(f"w{i}", "workday") for i in range(6)]
                + [profile(f"c{i}", "comeet") for i in range(6)])
    with patch.object(fetchers, "fetch_jobs", side_effect=fetch):
        outcomes = fetchers.fetch_all(profiles)
    assert set(outcomes) == {p.slug for p in profiles}
    assert peak[0] == 1


def test_every_real_workday_profile_is_recognised_as_paced():
    profiles, _ = load_all()
    for p in profiles:
        endpoint = (p.raw.get("api") or {}).get("endpoint") or ""
        assert fetchers._is_paced(p) == throttle.is_paced(endpoint), p.slug


# --- loading placeholders ---------------------------------------------------

LOADING, READY = "Engineer\nLoading Location", "Engineer\nTel Aviv"
CFG = {"job_selector": ".card", "loading_text": "Loading Location"}
PROFILE = SimpleNamespace(slug="wix")


def _page(monkeypatch, listing_at):
    """A page whose cards are listing_at(seconds since it opened)."""
    clock = _Clock()
    monkeypatch.setattr(browser, "time", clock)
    page = MagicMock()
    page.eval_on_selector_all.side_effect = (
        lambda *_: listing_at(clock.now - 1000))
    page.wait_for_timeout.side_effect = lambda ms: clock.sleep(ms / 1000)
    return page, clock


def test_it_waits_past_placeholders_and_for_the_rest_of_the_list(monkeypatch):
    """The sequence measured live: 5 placeholders, 5 real cards, then 25."""
    def listing(t):
        if t < 8:
            return [LOADING] * 5
        return [READY] * (5 if t < 10 else 25)

    page, clock = _page(monkeypatch, listing)
    browser._await_cards_loaded(page, PROFILE, CFG)
    assert clock.now - 1000 >= 10 + browser._SETTLE_SECONDS


def test_placeholders_that_never_resolve_are_a_failure(monkeypatch):
    page, _ = _page(monkeypatch, lambda t: [LOADING] * 5)
    with pytest.raises(browser.ListingNeverRendered):
        browser._await_cards_loaded(page, PROFILE, CFG)


def test_a_posting_with_no_location_does_not_fail_the_company(monkeypatch):
    """Some wix postings show the placeholder permanently."""
    page, clock = _page(monkeypatch,
                        lambda t: [LOADING] * 5 if t < 8
                        else [READY] * 22 + [LOADING] * 3)
    browser._await_cards_loaded(page, PROFILE, CFG)
    assert clock.now - 1000 >= 8 + browser._PARTIAL_SETTLE_SECONDS


def test_profiles_without_loading_text_do_not_wait():
    page = MagicMock()
    browser._await_cards_loaded(page, PROFILE, {"job_selector": ".card"})
    page.eval_on_selector_all.assert_not_called()


def test_the_wix_profile_declares_its_placeholder():
    profiles, _ = load_all()
    wix = next(p for p in profiles if p.slug == "wix")
    assert wix.raw["playwright"]["loading_text"] == "Loading Location"
