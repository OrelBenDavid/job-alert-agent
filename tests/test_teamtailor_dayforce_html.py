# -*- coding: utf-8 -*-
"""
The two handlers added on 2026-12-23 when dead boards were re-resolved, and the
html fetcher's empty-page check that Aiven's profile depends on.

Payload shapes are the ones served live that day.
"""

from types import SimpleNamespace

import pytest

from fetchers import api as api_mod
from fetchers import html as html_mod
from models import board_total_of
from profiles import find_profile_path, load_profile

DISABLED = ("armis", "base", "beamup", "clarity", "innovid")


class _Response:
    def __init__(self, payload=None, text=""):
        self._payload, self.text = payload, text

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


# --- Teamtailor ------------------------------------------------------------

def _tt(number, title, *places):
    return {"id": "uuid", "title": title, "content_html": "<p>body</p>",
            "url": f"https://careers.netafim.com/jobs/{number}-x",
            "_jobposting": {
                "identifier": {"value": str(number)},
                "jobLocation": [{"address": {"addressLocality": city,
                                             "addressCountry": code}}
                                for city, code in places]}}


def _serve(monkeypatch, pages):
    asked = []

    def get(url, **_kwargs):
        asked.append(url)
        return _Response(pages[url])

    monkeypatch.setattr(api_mod.requests, "get", get)
    return asked


def test_teamtailor_keeps_an_israeli_town_no_keyword_list_knows(monkeypatch):
    profile = load_profile(find_profile_path("netafim"))
    _serve(monkeypatch, {profile.raw["api"]["endpoint"]: {"items": [
        _tt(1, "Electrician", ("Magal", "IL")),
        _tt(2, "Agronomist", ("Ribeirão Preto", "BR")),
        _tt(3, "Product Manager", ("Fresno", "US"), ("Hatserim", "IL")),
    ]}})
    jobs = api_mod.fetch(profile)
    assert [(j.id, j.location) for j in jobs] == [
        ("1", "Magal, Israel"), ("3", "Hatserim, Israel")]
    assert jobs[0].url == "https://careers.netafim.com/jobs/1-x"
    assert "body" in jobs[0].description
    assert board_total_of(jobs) == 3


def test_teamtailor_follows_next_url_to_the_last_page(monkeypatch):
    profile = load_profile(find_profile_path("netafim"))
    first, second = profile.raw["api"]["endpoint"], "https://x/jobs.json?page=2"
    asked = _serve(monkeypatch, {
        first: {"items": [_tt(1, "A", ("Magal", "IL"))], "next_url": second},
        second: {"items": [_tt(2, "B", ("Magal", "IL"))]}})
    assert [j.id for j in api_mod.fetch(profile)] == ["1", "2"]
    assert asked == [first, second]


def test_teamtailor_changed_response_is_an_error_not_an_empty_board(monkeypatch):
    profile = load_profile(find_profile_path("netafim"))
    _serve(monkeypatch, {profile.raw["api"]["endpoint"]: {"version": "2"}})
    with pytest.raises(KeyError):
        api_mod.fetch(profile)


# --- Dayforce --------------------------------------------------------------

def _df(number, title, label, code, virtual=False):
    return {"jobPostingId": number, "jobTitle": title,
            "jobDescription": "<p>body</p>", "hasVirtualLocation": virtual,
            "postingLocations": [{"formattedAddress": label,
                                  "isoCountryCode": code}]}


def test_dayforce_sends_the_token_and_walks_every_page(monkeypatch):
    board = [_df(1, "Hunter", "Poland", "PL"),
             _df(2, "Cyber Manager ", "Israel", "IL"),
             _df(3, "Consultant", "United States", "US", virtual=True)]
    starts = []

    class Session:
        def get(self, _url, **_kwargs):
            return _Response({"csrfToken": "tok"})

        def post(self, _url, json, headers, **_kwargs):
            assert headers == {"x-csrf-token": "tok"}
            assert json["clientNamespace"] == "twh"
            starts.append(json["paginationStart"])
            page = board[json["paginationStart"]:][:2]
            return _Response({"jobPostings": page, "maxCount": len(board)})

    monkeypatch.setattr(api_mod.requests, "Session", Session)
    jobs = api_mod.fetch(load_profile(find_profile_path("cybereason")))
    assert starts == [0, 2]
    assert [(j.id, j.title, j.location) for j in jobs] == [
        ("2", "Cyber Manager", "Israel")]
    assert jobs[0].url.endswith("/twh/CANDIDATEPORTAL/jobs/2")
    assert board_total_of(jobs) == 3


# --- html ------------------------------------------------------------------

_CARD = ('<li><div><a href="https://careers.aiven.io/openings/{0}"><div>'
         '<div class="mb-3"><p>{1}</p></div><div class=""><p>{2}</p></div>'
         '</div></a></div></li>')


def _page(monkeypatch, text):
    monkeypatch.setattr(html_mod.requests, "get",
                        lambda *_a, **_k: _Response(text=text))


def test_aiven_selectors_read_a_card_and_count_the_whole_board(monkeypatch):
    _page(monkeypatch, "<ul>" + _CARD.format(7, "Engineer", "Israel")
          + _CARD.format(8, "Seller", "Finland") + "</ul>")
    jobs = html_mod.fetch(load_profile(find_profile_path("aiven")))
    assert [(j.title, j.location, j.url) for j in jobs] == [
        ("Engineer", "Israel", "https://careers.aiven.io/openings/7")]
    assert board_total_of(jobs) == 2


def test_a_page_where_nothing_matches_is_a_failure(monkeypatch):
    """1 -> 0 is below the collapse check's baseline, so for a company this
    small a broken selector would otherwise never be reported."""
    _page(monkeypatch, "<html><body>redesigned</body></html>")
    with pytest.raises(ValueError, match="job_selector"):
        html_mod.fetch(load_profile(find_profile_path("aiven")))


def test_an_empty_page_is_fine_where_zero_is_plausible(monkeypatch):
    _page(monkeypatch, "<html></html>")
    raw = load_profile(find_profile_path("aiven")).raw
    profile = SimpleNamespace(slug="x", raw=raw, careers_url="https://x",
                              zero_is_plausible=True)
    assert html_mod.fetch(profile) == []


@pytest.mark.parametrize("slug", DISABLED)
def test_a_company_with_no_board_is_off_and_says_why(slug):
    profile = load_profile(find_profile_path(slug))
    assert profile.enabled is False
    assert "2026-12-23" in profile.raw["_disabled_note"]
