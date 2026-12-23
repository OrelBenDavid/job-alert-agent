# -*- coding: utf-8 -*-
"""
Fetching jobs from known ATS platforms (Lever/Greenhouse/Comeet/
SmartRecruiters). This is the generic, profile-driven expression of the
same logic the career-site-profiler skill generates per-company in Step 6
- one function per platform, reading fields (endpoint, field mapping)
from the profile, instead of a separate function per company.

Adding a new company on an existing platform = a new
profiles/<slug>.json, zero code changes here. New code is only needed
when a new platform shows up.
"""

from __future__ import annotations   # see models.py - `X | None` on 3.9 too

import sys

import requests

import throttle
from models import Job, JobList
from relevance import (is_israel_country_code, is_israel_location,
                       is_relevant_location, is_relevant_with_country_codes,
                       names_remote)
from detail import (DEFAULT_SECTION_CONTENT_FIELD, DEFAULT_SECTION_HEADING_FIELD,
                    normalize_inline_value)


def _get_by_path(obj: dict, dotted_path: str):
    """Reads a nested field by a dotted string like "categories.location"
    or "location.name". This is what lets a profile declare a field
    mapping without writing platform-specific code.

    A numeric segment indexes a LIST - "bulletFields.3". Added 2026-08-20 for
    Workday, whose id lives in a positional array whose order differs per
    tenant, so the index has to be something a company record can override.
    An out-of-range index returns None rather than raising, the same as a
    missing dict key: a mapping that does not resolve is the caller's decision
    to handle, and every caller already treats None as "field absent".

    A numeric segment against a dict still reads it as a KEY first, so a
    platform whose JSON genuinely has "0" as a field name keeps working."""
    cur = obj
    for part in dotted_path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.lstrip("-").isdigit():
            index = int(part)
            cur = cur[index] if -len(cur) <= index < len(cur) else None
        else:
            return None
    return cur


# The strings a board uses to say "this posting's location field carries no
# place". Only when one of these is the location does a secondary field
# (Greenhouse offices[], Ashby secondaryLocations[]) get to decide relevance.
_UNRESOLVED_LOCATIONS = {"", "multiple locations", "multiple location",
                         "various", "various locations", "multiple"}


def _is_unresolved_location(location: str) -> bool:
    return (location or "").strip().lower() in _UNRESOLVED_LOCATIONS


def _inline_description(profile, item: dict) -> str | None:
    """The cheapest rung of the cheap-to-expensive ladder for descriptions:
    if the listing response already contains the description text, take it
    here and no per-posting request is ever built.

    Both live-verified platforms turn out to reach their description this
    way, for different reasons:
      - Greenhouse returns the full description under `content` when the
        endpoint carries ?content=true, while its posting PAGE serves only
        the application form - so inline is the ONLY path there.
      - Lever returns it under `lists`, a structured array rather than a
        string. Its posting page does serve the description, but fetching it
        would cost one request per posting for data the listing already sent
        - which the project's cheap-to-expensive rule rules out.

    Returns None for any profile that isn't declared inline - including
    every v2 profile, which have no detail_fetch at all."""
    cfg = profile.detail_fetch
    if not cfg or cfg.get("method") != "inline":
        return None
    raw = _get_by_path(item, cfg["inline_field"])

    # *** inline_prefix ***
    #
    # Some platforms expose the requirements as their OWN field, already
    # separated from the marketing copy - which sounds ideal and parses badly.
    # experience.classify_block decides what a bullet means from the heading
    # above it, and a field that is nothing but "<ul><li>…" has no heading at
    # all, so its bullets are never classified as requirements.
    #
    # Measured on HiBob, 17 Israel-relevant postings: the bare `requirements`
    # field yielded a years-of-experience number on 2, and the identical
    # content behind a synthetic "<h3>Requirements</h3>" yielded one on all 17.
    # The text was always there; only the signal that it was requirements text
    # was missing.
    #
    # This is a per-profile string rather than something inferred, because
    # prepending a requirements heading to a field that is NOT requirements
    # would do the opposite of help - it would promote nice-to-haves into
    # hard requirements and start suppressing jobs the user should see.
    prefix = cfg.get("inline_prefix") or ""
    if prefix and isinstance(raw, str):
        raw = prefix + raw

    return normalize_inline_value(
        raw,
        bool(cfg.get("content_is_html", True)),
        cfg.get("inline_section_heading", DEFAULT_SECTION_HEADING_FIELD),
        cfg.get("inline_section_content", DEFAULT_SECTION_CONTENT_FIELD))


def fetch_lever(profile) -> list[Job]:
    """Lever: one call, a direct array, no pagination. api_platforms.md -
    verified."""
    api = profile.raw["api"]
    r = requests.get(api["endpoint"], timeout=20)
    r.raise_for_status()
    postings = r.json()

    fields = api["fields"]
    jobs = JobList(board_total=len(postings))
    for p in postings:
        location = _get_by_path(p, fields["location"]) or ""
        title = (_get_by_path(p, fields["title"]) or "").strip()
        if not is_relevant_location(location, title):
            continue   # post_fetch - the correct approach for an api profile (SKILL Step 5)
        jobs.append(Job(
            id=str(_get_by_path(p, fields["id"]) or p.get("hostedUrl", "")),
            title=title,
            location=location.strip(),
            url=_get_by_path(p, fields["url"]) or "",
            company=profile.slug,
            description=_inline_description(profile, p),
        ))
    return jobs


def fetch_greenhouse(profile) -> list[Job]:
    """Greenhouse: ?content=true is mandatory - without it "Multiple
    Locations" can't be resolved, which requires checking offices as well
    as location.name."""
    api = profile.raw["api"]
    r = requests.get(api["endpoint"], timeout=20)
    r.raise_for_status()
    data = r.json()

    fields = api["fields"]
    postings = data.get("jobs", [])
    jobs = JobList(board_total=len(postings))
    for j in postings:
        location = _get_by_path(j, fields["location"]) or ""
        title = (_get_by_path(j, fields["title"]) or "").strip()
        offices = [o.get("name", "") for o in (j.get("offices") or [])]

        # *** offices[] is a FALLBACK, not an OR - fixed 2026-08-18 ***
        #
        # This used to keep a posting when location.name OR any office was
        # Israeli, which reads reasonably and is wrong. Greenhouse's offices[]
        # is not "where this job is"; on large boards it is the hiring
        # region's whole office list, attached to every posting in it.
        # Datadog publishes ['Bordeaux', 'Lisbon', 'Lyon', 'Madrid',
        # 'Montpellier', 'Nantes', 'Paris', 'Remote - France',
        # 'Sophia Antipolis', 'Tel Aviv'] on roles whose location.name is
        # plainly "Paris, France" - so the Tel Aviv entry kept 13 French and
        # Spanish jobs, and 21 across the whole corpus.
        #
        # The platform profile always said what this field is for: resolving
        # the literal "Multiple Locations" string, which is the one case where
        # location.name carries no place at all. So it is consulted only then.
        if _is_unresolved_location(location):
            relevant = any(is_relevant_location(o, title) for o in offices)
        else:
            relevant = is_relevant_location(location, title)
        if not relevant:
            continue
        display_location = location or ", ".join(offices)
        jobs.append(Job(
            id=str(_get_by_path(j, fields["id"])),
            title=title,
            location=display_location.strip(),
            url=_get_by_path(j, fields["url"]) or "",
            company=profile.slug,
            description=_inline_description(profile, j),
        ))
    return jobs


def _secondary_locations(job: dict, field: str | None) -> list[str]:
    """Ashby's extra locations for one posting, as plain strings.

    *** Read the caveat before changing this ***

    Both Ashby boards in the shortlist returned `secondaryLocations: []` on
    every posting on 2026-08-13, so the element shape could NOT be verified
    against a real response - only the field's existence and its emptiness
    were. Per the project convention, that is written down rather than
    asserted: the documented shape is `[{"location": "..."}]`, and this
    accepts both that and a bare string, because guessing one and getting it
    wrong costs a silently dropped job.

    Fails safe in the direction that matters. A posting is only ever ADDED by
    this, never removed, so a wrong guess cannot corrupt results - the worst
    case is a posting whose ONLY Israeli location is a secondary one going
    unseen, which is the same outcome as not reading the field at all."""
    if not field:
        return []
    out = []
    for entry in _get_by_path(job, field) or []:
        if isinstance(entry, dict):
            value = entry.get("location") or entry.get("name") or ""
        else:
            value = entry
        if isinstance(value, str) and value:
            out.append(value)
    return out


def fetch_ashby(profile) -> list[Job]:
    """Ashby: one call, everything in `jobs`, no pagination.

    VERIFIED live on 2026-08-13 against zafran-security (26 postings) and
    tavily (18). Shape: {"jobs": [...], "apiVersion": 1} - no cursor, no
    total, no page parameter. The board is small on both, so "does not
    paginate" is confirmed only at that size (see _onboarding/verify_report.md).

    `secondary_location_field` in the profile is optional and defaults to
    nothing being read - see _secondary_locations for why it is handled
    defensively rather than confidently.

    `isListed` is deliberately NOT filtered on: it was true for all 44
    postings across both boards, so a filter on it has never been exercised
    against a false value, and dropping postings on an untested predicate is
    exactly the silent loss this project avoids."""
    api = profile.raw["api"]
    r = requests.get(api["endpoint"], timeout=20)
    r.raise_for_status()
    data = r.json()

    fields = api["fields"]
    postings = data.get("jobs", [])
    jobs = JobList(board_total=len(postings))
    for j in postings:
        location = _get_by_path(j, fields["location"]) or ""
        title = (_get_by_path(j, fields["title"]) or "").strip()
        secondary = _secondary_locations(j, fields.get("secondary_location"))
        # Deliberately still an OR, unlike Greenhouse's offices[] above.
        # secondaryLocations is documented as further locations the posting is
        # genuinely open in, not a regional office list - so a posting whose
        # only Israeli location is a secondary one must survive. See
        # _secondary_locations for why this stays the fail-open direction.
        if not (is_relevant_location(location, title)
                or any(is_relevant_location(s, title) for s in secondary)):
            continue
        # Same rule as Greenhouse's offices fallback: show something real when
        # the primary field is empty but a secondary one carried the match.
        display_location = location or ", ".join(secondary)
        jobs.append(Job(
            id=str(_get_by_path(j, fields["id"]) or ""),
            title=title,
            location=display_location.strip(),
            url=_get_by_path(j, fields["url"]) or "",
            company=profile.slug,
            description=_inline_description(profile, j),
        ))
    return jobs


def fetch_hibob(profile) -> list[Job]:
    """HiBob's own careers product, on the company's own subdomain.

    VERIFIED live on 2026-08-13 against hibob-fa0ad69d0cb34a.careers.hibob.com
    (62 postings, 17 in Israel). Added for a single company, which is unusual -
    the justification is that HiBob dogfoods its own hiring product, so there
    is no third-party ATS to point at, and 17 Israeli roles is more than most
    companies in this project's corpus contribute.

    *** The Referer header is required, not decoration ***

    The endpoint returns HTTP 401 to a plain request and 200 with the same URL
    once Referer (and a browser-ish User-Agent) are set. That is a soft
    anti-scraping check rather than authentication - no cookie or token is
    involved - but it means this handler cannot share the bare requests.get
    the other platforms use. It is also the most likely thing to break here: if
    the check is ever tightened, this returns 401, which surfaces as an
    ordinary fetch error and reaches a maintenance alert after two consecutive
    runs. That is the loud failure, which is the acceptable one.

    Response shape: {"filterGroups": {...}, "jobAdDetails": [...]}. Location
    lives in `country` as a full name ("Israel"), NOT in `site`, which carries
    a two-letter code ("IL") that the relevance filter does not and should not
    match - "il" is far too short to be a safe keyword.
    """
    api = profile.raw["api"]
    endpoint = api["endpoint"]
    # Derived from the endpoint rather than stored separately: the two must
    # agree, and a profile that could set them independently would eventually
    # set them inconsistently.
    origin = "/".join(endpoint.split("/")[:3])
    r = requests.get(endpoint, timeout=20, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0",
        "Accept": "application/json",
        "Referer": origin + "/",
    })
    r.raise_for_status()
    data = r.json()

    fields = api["fields"]
    postings = data.get("jobAdDetails", [])
    jobs = JobList(board_total=len(postings))
    for j in postings:
        location = _get_by_path(j, fields["location"]) or ""
        title = (_get_by_path(j, fields["title"]) or "").strip()
        if not is_relevant_location(location, title):
            continue
        job_id = str(_get_by_path(j, fields["id"]) or "")
        jobs.append(Job(
            id=job_id,
            title=title,
            location=location.strip(),
            # The listing carries no per-posting link, only an id - so the URL
            # is built from the template in the profile. url is mandatory on
            # Job, and a blank one would render as an unlinked bullet forever.
            url=api["job_url_template"].replace("{id}", job_id),
            company=profile.slug,
            description=_inline_description(profile, j),
        ))
    return jobs


def _comeet_display_location(label: str, city: str) -> str:
    """Which of Comeet's two place fields to SHOW the user.

    `label` (location.name) is preferred whenever it carries information the
    structured `city` cannot: a recognisable Israeli place, or a remote/hybrid
    marker. "Jerusalem Office / Hybrid (In Israel)" and "Ramat Gan Hybrid" are
    real labels, and collapsing them to the bare city would drop the one thing
    the user needs to know about the arrangement.

    Otherwise the city wins, because the label is not a place at all. Measured
    across the 108 Comeet boards, this rewrites 50 postings' displayed
    location, every one of them an improvement: 'careers' -> "Giv'atayim",
    'www.final.co.il' -> 'Ramat Hasharon', 'GK8 by Galaxy' -> 'Ramat Gan',
    'ActiveFence HQ' -> "Binyamina-Giv'at Ada".

    Display only. The relevance decision reads both fields plus the country
    code and never depends on which one this picks."""
    if label and (is_israel_location(label) or names_remote(label)):
        return label
    return city or label


def fetch_comeet(profile) -> list[Job]:
    """Comeet: one call, a flat array of positions, no pagination.

    VERIFIED live on 2026-08-13 (this docstring previously recorded the token
    as never verified against a live company). Two things were established
    then and both matter here:

      - The API token is NOT the company uid. It is a separate per-company
        public value, resolved once at import time and baked into the profile's
        endpoint - never re-resolved at runtime, because resolving it costs a
        ~750 KB board-page fetch against a few KB for this call.
      - Every pagination parameter tried (page/limit/offset/skip) is IGNORED:
        the largest board in the set returned all 238 postings, with 238
        unique uids, no matter what was appended.

    The stable id is `uid` and the per-posting link is
    `url_comeet_hosted_page`; both come off the profile's field mapping.

    *** location.name is a LABEL, not a place - fixed 2026-08-19 ***

    This used to decide relevance from `location.name` alone, and that field is
    free text the company types itself. Audited across all 108 Comeet boards,
    it was a website ('www.final.co.il'), a page name ('careers'), an office
    nickname ('GK8 by Galaxy', 'ActiveFence HQ'), a street address ('Tozeret
    Haaretz 3'), a region ('EMEA'), an industrial park ('Idan Hanegev') and a
    misspelt city ('Herzeliya') - on postings whose `location.country` was "IL"
    every time. 47 Israel-relevant postings at 9 companies were being dropped,
    and four of those companies (bird_aerosystems, final, imagen, gk8) had
    therefore never delivered a single alert while looking perfectly healthy:
    their count was a steady 0, which is exactly what the health gate cannot
    see once `zero_is_plausible` is true.

    So all three fields are read, each for what it is actually good for:
      - `location.country` is a picker value, so it decides Israel outright
        (additive only - see relevance.is_israel_country_code).
      - `label` and `city` are joined for the text check, which is what lets
        the existing qualified-remote rule see "Remote" AND "New York" on the
        same posting. That direction matters too: it drops 11 foreign remote
        roles that the label alone kept.
      - the display string picks between them - see _comeet_display_location.

    Net across the corpus: +38 Israel-relevant postings, no health gate tripped.

    *** location.country also REJECTS now - added 2026-08-20 ***

    Being a picker value cuts both ways, and only the additive half was being
    used. Audited across all 202 live Comeet boards on 2026-08-20:
    location.country took 60 distinct values over ~3,200 postings and every
    non-empty one was a bare two-letter code, which is what earns the
    `country_code_is_authoritative` flag in comeet.json. 143 postings carry no
    code at all, which is why an ABSENT code still means nothing.

    What it removes is 10 postings at 4 companies, every one a US role the text
    filter had no way to see:
      - Faye 4 - "Remote - East Coast" / "West Coast - Remote". The marker list
        has countries, cities and states, but no coasts.
      - Linx Security 3 - "U.S. Remote". _normalize turns punctuation into
        spaces, so that string becomes " u s remote " and the `us` marker
        cannot match it. Adding "u s" to the marker list would be worse than
        this fix, not better.
      - Atera 2 and Sentra 1 - a bare "Remote" on a US req, sitting in a board
        that still delivers 12 and 8 postings, every one of them a physical
        Israeli place. Exactly the shape the company-level gate is blind to.

    All four keep only physically-Israeli postings afterwards (12, 8, 7, 7) -
    nothing that survives at these companies depends on the qualified-remote
    path at all, which is the strongest available evidence that the ten were
    the foreign remainder rather than a slice off the top.

    Six more at-risk postings are deliberately KEPT, because their text names
    an Israel-inclusive region that the single-country picker contradicts -
    Chaos Labs' "Remote"/"Europe"/GB and three like it. See
    relevance.ISRAEL_INCLUSIVE_REGIONS. No company loses an Israeli posting and
    none drops to zero.
    """
    api = profile.raw["api"]
    params = api.get("extra_params", {})
    r = requests.get(api["endpoint"], params=params, timeout=20)
    r.raise_for_status()
    positions = r.json()

    fields = api["fields"]
    city_field = fields.get("location_city")
    country_field = fields.get("location_country")
    # Opt-in, and absent everywhere it has not been verified live. Read as a
    # plain bool so a profile that omits it - or any hand-written Comeet
    # record - keeps the pre-2026-08-20 behaviour exactly.
    authoritative = bool(api.get("country_code_is_authoritative"))

    jobs = JobList(board_total=len(positions))
    for p in positions:
        label = (_get_by_path(p, fields["location"]) or "").strip()
        # Both optional, so a profile that maps neither behaves exactly as it
        # did before this fix - the platform profile supplies them for every
        # Comeet company at once.
        city = (_get_by_path(p, city_field) or "").strip() if city_field else ""
        country = (_get_by_path(p, country_field) or "") if country_field else ""
        title = (_get_by_path(p, fields["title"]) or "").strip()

        combined = ", ".join(part for part in (label, city) if part)
        if not is_relevant_with_country_codes(combined, title, [country],
                                              authoritative):
            continue
        jobs.append(Job(
            id=str(_get_by_path(p, fields["id"]) or p.get("id", "")),
            title=title,
            location=_comeet_display_location(label, city),
            url=_get_by_path(p, fields["url"]) or "",
            company=profile.slug,
            description=_inline_description(profile, p),
        ))
    return jobs


def fetch_smartrecruiters(profile) -> list[Job]:
    """SmartRecruiters: the only one of the four that requires pagination
    (offset/limit)."""
    api = profile.raw["api"]
    jobs, offset, limit = JobList(board_total=0), 0, 100
    max_pages = 50   # hard cap - protects against an inconsistent totalFound
    for _ in range(max_pages):
        r = requests.get(api["endpoint"], params={"offset": offset, "limit": limit},
                         timeout=20)
        r.raise_for_status()
        data = r.json()
        postings = data.get("content", [])
        if not postings:
            break
        jobs.board_total += len(postings)
        for p in postings:
            loc = p.get("location") or {}
            # `fullLocation` spells the country out - "Tel Aviv-Yafo, Tel Aviv
            # District, Israel" - while city+country gives "Tel Aviv-Yafo, il".
            # Both pass relevance when a recognised Israeli city is present,
            # but a posting with only a country would read as bare "il", which
            # is_relevant_location correctly declines to treat as Israel.
            # Verified live 2026-08-19 that fullLocation is populated.
            location = loc.get("fullLocation") or ", ".join(
                x for x in [loc.get("city"), loc.get("country")] if x)
            if not is_relevant_location(location, p.get("name", "").strip()):
                continue
            job_id = str(p.get("id") or p.get("ref", ""))
            jobs.append(Job(
                id=job_id, title=p.get("name", "").strip(), location=location,
                url=_build_sr_url(api, job_id),
                company=profile.slug,
                description=_inline_description(profile, p),
            ))
        offset += limit
        if offset >= data.get("totalFound", 0):
            break
    return jobs


def fetch_workable(profile) -> list[Job]:
    """Workable: one call to the account's widget endpoint, a flat `jobs` array.

    VERIFIED live 2026-08-19 against autofleet (9 postings) and jove (117).

    *** Why this platform is here at all, after being declined twice ***

    The 2026-08-18 sweep found Workable to be worth 1 company and concluded it
    did not pay for a handler. That reading was an artefact: discover_ats.py
    records that its Workable probes were being throttled at the time - 425
    HTTP 429s in one sweep - and get_json turns a 429 into None, which is
    indistinguishable from "no such board". Its share was unmeasured, not zero.

    Measured properly through Workable's own public aggregator, filtered to
    Israel: 38 companies and 141 live Israeli postings, in 8 requests. That is
    what pays for this function.

    *** The aggregator is NOT what this reads, and that distinction matters ***

    jobs.workable.com/api/v1/jobs?location=Israel is how the companies were
    FOUND. It is the wrong thing to fetch from, because it returns only
    postings whose location.countryName is Israel - it would silently drop
    exactly the qualified-remote roles ("Remote - EMEA") that relevance.py
    deliberately keeps, and it would do so invisibly, since a filtered feed
    looks identical to a small board. So each company is fetched from its own
    account endpoint, which returns its whole board, and relevance is decided
    here by the project's own rule.

    *** Locations: a structured country code, and free text underneath ***

    `locations[]` carries `countryCode`, a picker value - so it decides Israel
    outright via is_israel_country_code, which is additive and rejects nobody.
    This is the same lesson as Comeet's location.country: where a board
    publishes a structured code, that is the trustworthy field.

    ALL entries are checked, not just the first: a posting open in several
    places must survive if any one of them is Israeli, the same fail-open
    direction as Ashby's secondaryLocations.

    It also REJECTS, from 2026-08-20 - see `country_code_is_authoritative` in
    workable.json and relevance.is_relevant_with_country_codes. The field
    earned the flag on an audit of all 16 live boards: locations[].countryCode
    took 103 distinct values, every one a bare two-letter code, none empty, and
    it disagreed with the free-text `country` name on 0 of them. The measured
    effect on today's corpus is ZERO postings - the leak this closes is real
    and is currently all on Comeet - so the flag is set on the field's quality,
    not on a number, and is recorded that way rather than overstated.

    Underneath it, `city`/`state`/`country` are joined for the text test, which
    is what lets the qualified-remote rule see "Remote" and a foreign country
    on one posting and reject it. `country` is a full name here ("Israel",
    "United States"), not a code, which is what makes it safe to read as prose.

    *** One posting arrives once PER LOCATION, and must not become N alerts ***

    A multi-location opening is repeated in `jobs`, once for each place, every
    copy carrying the SAME shortcode and differing only in city/state/country.
    Measured 2026-08-19: Plateful returns 24 items for 6 real openings (one
    posting repeated across Philippines, Argentina, Colombia, Costa Rica,
    Nicaragua, Honduras); CXG 1,396 items for 539; Nuvei 73 for 64. 9 of the 16
    importable companies do this, so it is the platform's normal behaviour and
    not an edge case.

    Left alone that is the "one opening published once per city arriving as
    several alerts" defect already fixed for Comeet - and worse here, because
    the duplicates share an id: state is written before notification, so the
    same posting would be recorded and alerted several times over.

    So the records are COLLAPSED by shortcode before anything else, and the
    group is judged as one posting: relevant if ANY of its locations is
    Israel-relevant, displayed at the Israeli one. That is what the data means
    - one opening, several places - rather than a filter applied afterwards.

    *** Pagination ***

    There is none to drive. Verified on huzzle, which returns 2,360 items in a
    single response, and on jove (117): `limit`, `offset` and `page` are all
    ignored and return the identical payload. 2,360 in one call is far past any
    plausible per-page cap and is stronger evidence than Greenhouse's 437.
    """
    api = profile.raw["api"]
    params = api.get("extra_params", {})
    r = requests.get(api["endpoint"], params=params, timeout=20)
    r.raise_for_status()
    data = r.json()

    fields = api["fields"]
    locations_field = fields.get("locations")
    country_code_field = fields.get("location_country_code", "countryCode")
    authoritative = bool(api.get("country_code_is_authoritative"))

    def codes_of(item):
        if not locations_field:
            return []
        entries = _get_by_path(item, locations_field) or []
        if not isinstance(entries, list):
            return []
        return [e.get(country_code_field) for e in entries
                if isinstance(e, dict)]

    # Group first, in first-seen order so the output stays deterministic.
    groups: dict[str, list] = {}
    for j in data.get("jobs", []):
        key = str(_get_by_path(j, fields["id"]) or "")
        groups.setdefault(key, []).append(j)

    # The board size is the number of POSTINGS, not of rows: this platform
    # publishes one row per city for a single opening and the fetcher groups
    # them, so counting rows would report a board half again as large as it is.
    jobs = JobList(board_total=len(groups))
    for job_id, items in groups.items():
        first = items[0]
        title = (_get_by_path(first, fields["title"]) or "").strip()

        israeli_display, fallback_display, relevant = "", "", False
        for item in items:
            city = (_get_by_path(item, fields.get("location_city") or "")
                    or "").strip()
            state = (_get_by_path(item, fields.get("location_state") or "")
                     or "").strip()
            country = (_get_by_path(item, fields["location"]) or "").strip()
            combined = ", ".join(p for p in (city, state, country) if p)

            # Prefer the specific over the general, the way Comeet's display
            # rule does: "Tel Aviv-Yafo" reads better than "Israel".
            display = ", ".join(p for p in (city, state) if p) or country

            codes = codes_of(item)
            # The positive branch stays first and stays unconditional, so no
            # flag can ever reach a location that IS Israeli - it only decides
            # what happens to the ones that are not.
            if (any(is_israel_country_code(c) for c in codes)
                    or is_israel_location(combined)):
                relevant = True
                israeli_display = israeli_display or display
            elif is_relevant_with_country_codes(combined, title, codes,
                                                authoritative):
                relevant = True
                fallback_display = fallback_display or display

        if not relevant:
            continue
        jobs.append(Job(
            id=job_id,
            title=title,
            location=israeli_display or fallback_display,
            url=_get_by_path(first, fields["url"]) or "",
            company=profile.slug,
            description=_inline_description(profile, first),
        ))
    return jobs


def _workday_israel_facets(api: dict, slug: str) -> dict:
    """Israel's facet values on this tenant, read live. `{}` means "could not
    resolve" and the caller falls back to the unfiltered walk.

    Workday nests facets one level (`locationMainGroup` -> `locations`), so
    this walks the tree rather than assuming a depth, and it groups the values
    it keeps by the `facetParameter` they were found under - that name is what
    `appliedFacets` has to be keyed by, and it differs per tenant.

    Which values count as Israel is decided by relevance.is_israel_location,
    not by a substring test here. Two reasons: the descriptors do not agree on
    a format ("Yokneam, Haifa District, Israel" vs "Office - Israel - Tel
    Aviv" vs a bare city), and a second, private definition of "is this
    Israel" is exactly the kind of drift that puts a company's postings on the
    wrong side of a rule nobody remembers writing.

    Every exception is swallowed into `{}` on purpose. This runs before the
    real fetch, and a tenant that changes its facet shape must degrade to the
    old unfiltered behaviour - never to an empty result, which would read as a
    company with no open jobs.

    The one exception is a 429, which raises. Falling back there answers "you
    are sending too much" with up to 25 more requests, and if some of them get
    through, the result is a board truncated at 500 postings that looks like a
    successful fetch."""
    response = None
    try:
        response = throttle.send(api["endpoint"], lambda: requests.post(
            api["endpoint"], json={"appliedFacets": {}, "limit": 1,
                                   "offset": 0, "searchText": ""},
            timeout=20))
        response.raise_for_status()
        facets = response.json().get("facets") or []
    except Exception as e:          # noqa: BLE001 - see the docstring
        if getattr(response, "status_code", None) == 429:
            raise
        print(f"[workday facets] {slug}: could not read facets ({e}); "
              "falling back to the unfiltered walk", file=sys.stderr)
        return {}

    found: dict[str, list[str]] = {}

    def walk(node: dict) -> None:
        parameter = node.get("facetParameter")
        for value in node.get("values") or []:
            if value.get("values"):
                walk(value)
                continue
            descriptor = value.get("descriptor") or ""
            if parameter and value.get("id") and is_israel_location(descriptor):
                found.setdefault(parameter, []).append(value["id"])

    for facet in facets:
        walk(facet)

    if not found:
        print(f"[workday facets] {slug}: no Israeli facet value found; "
              "falling back to the unfiltered walk", file=sys.stderr)
    return found


def fetch_workday(profile) -> list[Job]:
    """Workday. VERIFIED live 2026-08-18 against crowdstrike/wd5 (449 postings
    company-wide, 13 in Israel) and verily/wd1 (71).

    Two things make this different from every other handler here.

    *** It is a POST, not a GET. *** The public job search is
    `wday/cxs/{tenant}/{site}/jobs` with a JSON body carrying the page window
    and the applied facets. Everything else in this module is a plain GET.

    *** It filters SERVER-SIDE, and it has to. *** Workday pages at 20 per
    request, so reading CrowdStrike's 449-posting board would cost 23 requests
    per company per run. `israel_facet` in the profile is that tenant's
    `locationCountry` facet id for Israel; applying it returns the 13 Israeli
    postings in ONE request. That is the skill's filter-before-fetching rule
    being worth ~22 requests a run, per company.

    The facet id is a Workday-internal GUID and differs per customer, so it is
    resolved once at import time and baked into the profile - the same
    treatment, for the same reason, as the Comeet token.

    If a profile carries no facet the fetch still works, unfiltered, and
    relevance is decided post-fetch like every other platform. That path is
    bounded by MAX_PAGES because an unfiltered board can be large.

    *** ...and "can be large" turned out to mean "is silently truncated" -
    fixed 2026-08-23 ***

    The unfiltered path walked 25 pages of 20 and stopped, so it saw the first
    500 postings of any board and no more. Measured across all 11 Workday
    companies on 2026-08-23, three were past that line and had been since the
    day they were imported:

        palo_alto_networks   1435 postings on the board, cap saw 500
        johnson_johnson      1731                            500
        merck                 888                            500

    Nothing could see it. The count was stable, well above zero and above
    every floor, so the health gate had nothing to compare against - this is
    exactly the "broken pagination" shape state.py's collapse checks describe
    and cannot detect when the truncation is there from the first run rather
    than appearing later. What it cost, verified live: Palo Alto Networks has
    151 Israel-relevant postings and the bot could see about 25 of them.

    The fix is not a bigger cap - 1731 postings is 87 requests for one company
    on every run. It is to make these three filter server-side like the other
    eight, and the reason they could not before is that their tenants expose no
    `locationCountry` facet at all. They expose `locations`, whose values are
    individual offices: "Yokneam, Haifa District, Israel", "Office - Israel -
    Tel Aviv", "ISR - Central District of Israel - Hod Hasharon".

    So `israel_facet_auto` resolves them AT FETCH TIME instead of baking them
    in, which is a deliberate difference from `israel_facet` above and not an
    inconsistency. A country facet is ONE id and a country does not appear
    twice; an office list is a set that grows whenever the company opens a
    site, and a baked set would silently stop returning the postings at any
    office added after the profile was written - the precise class of failure
    this whole change exists to remove. One extra request per run per company
    buys a filter that cannot go stale.

    Falling back is what keeps it safe: if the facets cannot be read, or name
    no Israeli value, the fetch drops through to the unfiltered walk rather
    than returning an empty list. A resolution failure must look like the old
    behaviour, never like a company with no jobs.
    """
    api = profile.raw["api"]
    fields = api["fields"]
    facet = api.get("israel_facet")
    if facet:
        applied = {"locationCountry": [facet]}
    elif api.get("israel_facet_auto"):
        applied = _workday_israel_facets(api, profile.slug)
    else:
        applied = {}

    # Counted across pages. On the faceted paths this is the size of the
    # FILTERED board, not of the whole tenant - which is the honest number
    # here: the whole board was never fetched, so claiming to know it would be
    # worse than reporting what was actually seen.
    jobs = JobList(board_total=0)
    offset, limit = 0, 20
    # *** A runaway guard, not the pagination rule. ***
    #
    # The loop's real exit is `offset >= total` below; this only bounds a
    # response that keeps claiming there is more. It used to be 5 pages when a
    # facet was applied, on the reasoning that "a filtered board is small by
    # construction" - which is true of a country facet and false of an office
    # list: Palo Alto Networks has 151 Israel-relevant postings, and at 5 pages
    # the auto-resolved filter would have replaced one silent truncation
    # (at 500) with a tighter one (at 100).
    #
    # One number for both paths, sized so a filtered board is never the thing
    # it stops. An UNfiltered board still truncates at 500 - that is what
    # israel_facet_auto exists to take those boards off, and any company left
    # on the unfiltered path is one whose whole board was verified to fit.
    max_pages = 25
    for _ in range(max_pages):
        body = {"appliedFacets": applied, "limit": limit, "offset": offset,
                "searchText": ""}
        r = throttle.send(api["endpoint"], lambda: requests.post(
            api["endpoint"], json=body, timeout=20))
        r.raise_for_status()
        data = r.json()
        postings = data.get("jobPostings", [])
        if not postings:
            break
        jobs.board_total += len(postings)

        for p in postings:
            location = _get_by_path(p, fields["location"]) or ""
            title = (_get_by_path(p, fields["title"]) or "").strip()
            if not is_relevant_location(location, title):
                continue
            # *** The id comes from the PROFILE's mapping - fixed 2026-08-20 ***
            #
            # This used to be a hardcoded `bulletFields[0]`, which made
            # api.fields.id decorative: the platform profile documented a
            # mapping the code never read, so no company could override it and
            # nothing said so. That is the shape of defect this project's
            # validate-at-load discipline exists to prevent - a profile that
            # loads, runs, raises nothing and describes something the fetcher
            # is not doing.
            #
            # bulletFields is a POSITIONAL array with no schema, and the
            # position is not the same on every tenant. Verified live across
            # all 11 Workday companies: 10 carry the requisition id at index 0
            # ('R29093', 'JR101044', 'JR-020552', '26WD97479'), and Aristocrat
            # (neogames) orders it ['Regular', 'Tel Aviv District', 'Israel',
            # 'R0021963', 'Aristocrat'] - index 0 is the EMPLOYMENT TYPE, and
            # every posting on that board is 'Regular'.
            #
            # The consequence was not a cosmetic duplicate. The diff runs on
            # Job.id, so both of that board's Israeli postings collapsed onto
            # the key 'Regular'; the survivor was a Bookkeeper, which roles.py
            # correctly blocks, and the on-family 'Games Product Manager' was
            # permanently un-alertable - a posting whose id is already seen can
            # never be new again. Nothing could see it either: last_count
            # stayed at 2, stable and above zero, so the health gate never
            # fired. It was found by health_report.py comparing last_count
            # against len(jobs), an invariant nothing had ever checked.
            job_id = _get_by_path(p, fields["id"])
            if job_id in (None, ""):
                # externalPath is the documented fallback and a poor id - it is
                # derived from the title, so it changes when a title is
                # reworded and produces a duplicate alert for an unchanged
                # posting. It is still better than dropping the posting.
                job_id = p.get("externalPath", "")
            job_id = str(job_id)
            jobs.append(Job(
                id=job_id, title=title, location=location.strip(),
                url=_build_workday_url(api, p.get("externalPath", "")),
                company=profile.slug,
                description=_inline_description(profile, p),
            ))

        offset += limit
        if offset >= int(data.get("total") or 0):
            break
    return jobs


def _build_workday_url(api: dict, external_path: str) -> str:
    """The human-facing posting URL, built from the CXS endpoint.

    Verified live 2026-08-18: the CXS endpoint
    `https://{host}/wday/cxs/{tenant}/{site}/jobs` maps to the public page
    `https://{host}/en-US/{site}{externalPath}`, which returns HTTP 200.
    Derived rather than stored so the two cannot drift apart.
    """
    if not external_path:
        return ""
    base = api["endpoint"].split("/wday/cxs/")[0]
    site = api["endpoint"].rstrip("/").split("/")[-2]
    return f"{base}/en-US/{site}{external_path}"


def _build_sr_url(api: dict, job_id: str) -> str:
    """Builds a SmartRecruiters job link from the company slug embedded in
    the endpoint."""
    # example endpoint: https://api.smartrecruiters.com/v1/companies/<co>/postings
    parts = api["endpoint"].rstrip("/").split("/")
    company = parts[parts.index("companies") + 1] if "companies" in parts else ""
    return f"https://jobs.smartrecruiters.com/{company}/{job_id}"


def fetch_teamtailor(profile) -> list[Job]:
    """Teamtailor: the JSON Feed every hosted career site serves at /jobs.json.

    VERIFIED live 2026-12-23 against careers.netafim.com (57 postings, 19 in
    Israel) and, for paging, orbia.teamtailor.com (100 per page). Paged by
    `next_url`, which is absent on the last page. It is an absolute URL chosen
    by the server, so it is followed as given, under a hard page cap.

    The place is in `_jobposting.jobLocation[]`, a list, with the country as a
    bare ISO code. Every entry is checked, so a posting open in several places
    survives if any one of them is Israeli. The city alone would not do: Magal,
    Hatserim and Yiftah are not in the relevance keyword list.
    """
    api = profile.raw["api"]
    fields = api["fields"]
    authoritative = bool(api.get("country_code_is_authoritative"))
    jobs = JobList(board_total=0)
    url, max_pages = api["endpoint"], 50
    for _ in range(max_pages):
        r = requests.get(url, timeout=20)
        r.raise_for_status()
        data = r.json()
        # Indexed, not .get(): a feed without `items` is a changed API and has
        # to fail loudly rather than read as an empty board.
        postings = data["items"]
        jobs.board_total += len(postings)
        for p in postings:
            title = (_get_by_path(p, fields["title"]) or "").strip()
            places = []
            for entry in _get_by_path(p, fields["location"]) or []:
                address = entry.get("address") or {}
                places.append(((address.get("addressLocality") or "").strip(),
                               (address.get("addressCountry") or "").strip()))
            text = ", ".join(city for city, _code in places if city)
            if not is_relevant_with_country_codes(
                    text, title, [code for _city, code in places],
                    authoritative):
                continue
            israeli = [city for city, code in places
                       if is_israel_country_code(code)]
            jobs.append(Job(
                id=str(_get_by_path(p, fields["id"]) or p.get("id", "")),
                title=title,
                location=(", ".join([c for c in israeli if c] + ["Israel"])
                          if israeli else text),
                url=_get_by_path(p, fields["url"]) or "",
                company=profile.slug,
                description=_inline_description(profile, p),
            ))
        url = data.get("next_url")
        if not url or not postings:
            break
    return jobs


def fetch_dayforce(profile) -> list[Job]:
    """Dayforce: the search call behind a jobs.dayforcehcm.com job board.

    VERIFIED live 2026-12-23 against twh/CANDIDATEPORTAL (LevelBlue, 51
    postings, 1 in Israel).

    It is a POST that needs the anonymous session token the board's own page
    asks for first, so a run is one GET plus one POST per page of 25, in one
    session. Paged by `paginationStart` against `maxCount`.
    """
    api = profile.raw["api"]
    fields = api["fields"]
    authoritative = bool(api.get("country_code_is_authoritative"))
    session = requests.Session()
    r = session.get(api["csrf_endpoint"], timeout=20)
    r.raise_for_status()
    headers = {"x-csrf-token": r.json()["csrfToken"]}

    jobs = JobList(board_total=0)
    start, max_pages = 0, 50
    for _ in range(max_pages):
        r = session.post(api["endpoint"], timeout=20, headers=headers, json={
            "clientNamespace": api["client_namespace"],
            "jobBoardCode": api["job_board_code"],
            "cultureCode": "en-US", "distanceUnit": 0,
            "exactLocationOnly": False, "paginationStart": start,
        })
        r.raise_for_status()
        data = r.json()
        postings = data["jobPostings"]
        if not postings:
            break
        jobs.board_total += len(postings)
        for p in postings:
            title = (_get_by_path(p, fields["title"]) or "").strip()
            places = _get_by_path(p, fields["location"]) or []
            labels = [(x.get("formattedAddress") or "").strip() for x in places]
            if p.get("hasVirtualLocation"):
                labels.append("Remote")
            text = ", ".join(label for label in labels if label)
            if not is_relevant_with_country_codes(
                    text, title, [x.get("isoCountryCode") for x in places],
                    authoritative):
                continue
            job_id = str(_get_by_path(p, fields["id"]) or "")
            jobs.append(Job(
                id=job_id, title=title, location=text,
                url=api["job_url_template"].replace("{id}", job_id),
                company=profile.slug,
                description=_inline_description(profile, p),
            ))
        start += len(postings)
        if start >= data["maxCount"]:
            break
    return jobs


_PLATFORM_DISPATCH = {
    "lever": fetch_lever,
    "greenhouse": fetch_greenhouse,
    "comeet": fetch_comeet,
    "smartrecruiters": fetch_smartrecruiters,
    "ashby": fetch_ashby,   # added 2026-08-13, after a live verification
                             # against both boards in the shortlist
    "hibob": fetch_hibob,   # added 2026-08-13; single-company, see the
                             # handler for why that was judged worth it
    "workday": fetch_workday,   # added 2026-08-19, after a live verification
                                 # against crowdstrike/wd5 and verily/wd1
    "workable": fetch_workable,  # added 2026-08-19. Declined twice before, on
                                  # a measurement that turned out to be an
                                  # artefact of Workable throttling the sweep -
                                  # see the handler. Its real Israeli share is
                                  # 38 companies and 141 postings.
    "teamtailor": fetch_teamtailor,  # added 2026-12-23 for Netafim
    "dayforce": fetch_dayforce,  # added 2026-12-23 for Cybereason, whose
                                  # hiring moved to its acquirer, LevelBlue
    # recruitee: still not implemented. Confirmed reachable by the 2026-08-18
    # sweep and then deliberately declined - 2 companies and a handful of
    # on-family postings, which does not pay for a handler to keep working.
    # Recorded rather than forgotten; EXPANSION_STRATEGY.md section 4 says to
    # measure its tenant count through Common Crawl before reconsidering.
}


def fetch(profile) -> list[Job]:
    """The entry point the main dispatcher calls for fetch_type == "api"."""
    platform = profile.raw["api"]["platform"]
    handler = _PLATFORM_DISPATCH.get(platform)
    if handler is None:
        raise NotImplementedError(
            f"{profile.slug}: api platform not implemented: {platform!r}. "
            "If this is Workable/Recruitee/Workday - it needs a live "
            "verification against api_platforms.md first, then a handler.")
    return handler(profile)
