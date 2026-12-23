# Re-resolving the 10 dead identifiers

Done 2026-08-13 with the `career-site-profiler` skill. Every company below was
investigated from its own careers page (Step 0 → Step 1a → Step 1b), and for the
JS-rendered ones, in a browser reading the actual network calls.

**Three were recovered and are now imported and seeded. Seven stay out**, each for a
stated reason.

## Correction to the Phase 1 verdict

The Phase 1 report claimed the 82,866-byte Comeet shell was "a positive identification of
a closed/migrated account." That was wrong. The board-page URL is `/jobs/{slug}/{uid}`,
and a **known-good uid with a wrong slug returns the identical shell** — so the test could
not tell a dead account from a stale slug.

REE Automotive is the proof: uid `D3.00B` was correct all along and its Comeet account is
live and rendering jobs today. The row was still correctly *excluded* (it would not have
fetched), but the reason given was stronger than the evidence supported.

A second, broader lesson: **the shortlist's `ats` column was wrong, not merely stale, for
two of the three recoveries.** Viz.ai and Insightec were both listed as Greenhouse and are
on Ashby and Comeet respectively. Re-resolving on the assumption that only the *identifier*
had changed would have found neither.

---

## Recovered (3)

### Viz.ai → Ashby, slug `Viz.ai`

`www.viz.ai/careers` is a landing page; its "View open positions" call-to-action is a
plain link to `www.viz.ai/jobs`, which embeds `jobs.ashbyhq.com/Viz.ai?embed=js`. This is
exactly the Step 0.5 case — a real, working branded page that links out to the actual
board with no HTTP redirect.

The slug is **`Viz.ai` verbatim**, capital V and a literal dot. No lowercase slug guess
would ever have found it, which is why the brute-force probe in `discover_ats.py` did not.

15 postings, 2 Israel-relevant. Ashby was already implemented, so this cost no code.

### Insightec → Comeet, uid `4A.004`

`insightec.com/careers/` runs the Comeet WordPress plugin and its page source carries the
widget config verbatim: `comeet_uid` `4A.004` and its token. Confirmed live — 22 postings,
5 Israel-relevant (Haifa, Kiryat Ono, plus EMEA-remote).

The shortlist had this as Greenhouse `insightec`, which 404s.

### HiBob → its own product

HiBob has moved off Comeet entirely and now runs hiring on its own careers product:
`www.hibob.com/careers/` links every posting to
`hibob-fa0ad69d0cb34a.careers.hibob.com/jobs/<uuid>`, backed by a JSON endpoint at
`/api/job-ad`.

**Only the browser found this.** The page source still contains Comeet CSS class names
left over from the old integration, so the signature scan reported "Comeet" and found no
uid — a false positive that a source-only pass would have recorded as "still Comeet,
identifier dead."

62 postings, **17 Israel-relevant** — more than most companies in the corpus. This one
needed a new platform handler; see the notes in `profiles/_platforms/hibob.json` for the
two things about it worth knowing (the required `Referer` header, and `inline_prefix`).

---

## Not recovered (7)

### On a platform with no handler here (4)

| Company | Now on | Note |
|---|---|---|
| Digital Turbine | **Workday** `digitalturbine.wd501.myworkdayjobs.com/Digital_Turbine_External_Careers` | Its careers page *still calls* `api.lever.co/v0/postings/digitalturbine` from stale JS — the dead endpoint the shortlist recorded. The live board is Workday. |
| NeoGames | **Workday**, under Aristocrat | Acquired; `neogames.com` now redirects to `aristocratinteractive.com`, board `AristocratExternalCareersSite`. No longer an Israeli-HQ company in the sense the shortlist meant. |
| CyberProof | **RippleHire** (`usource.ripplehire.com`) | UST-group ATS, hash-routed SPA. |
| Cyberbit | **BambooHR** (`rangeforce.bamboohr.com`) | Merged with RangeForce; hiring runs under the RangeForce entity. |

Workday is the only one of these that appears twice, and it is in the skill's platform
table as UNVERIFIED. Adding it is a real piece of work — it is a `POST` with a JSON body,
unlike every platform here — and two companies is thin justification. Worth revisiting
only if a Workday sweep of the seed list turns up more.

### Self-hosted, no ATS (3)

| Company | Finding |
|---|---|
| Deep Instinct | Jobs are server-rendered directly into `deepinstinct.com/careers`. **5 roles, all Sales/CS, all US or Japan remote — zero Israeli openings.** A `fetch_type: html` profile is possible but currently buys nothing. |
| MASSIVit | Server-rendered WordPress page. **1 open role** ("Purchase Leader", Israel) — not R&D. The Comeet plugin's CSS is still on the page but no live widget. |
| REE Automotive | Comeet uid `D3.00B` is live and the WordPress plugin renders 2 roles (1 Israeli, Glil Yam) — but the **token published in the page config returns HTTP 400** against the public API, because the plugin fetches server-side with a different credential. So there is no usable API path; an `html` profile against `ree.auto/careers/` would work, for 1 Israeli role. |

All three are `html`-profile candidates rather than dead ends. None was written, because
each is a bespoke scrape — the fragile, high-maintenance category this project deliberately
keeps to a minimum — for a combined **2 Israeli roles**. Revisit if any of them grows.

---

## What was not verified

- The seven above were identified but **not** profiled: no selectors were recorded and no
  fetch was attempted against them, so nothing here claims they *would* work.
- HiBob's `/api/job-ad` was verified against one tenant only. Whether the same shape holds
  for other HiBob customers is unknown and untested.
- Cyberbit's board was identified from a link on its careers page; the BambooHR endpoint
  itself was never called.

---

# Second pass, 2026-12-23: 13 boards that died after import

## Recovered (8)

| Company | Now read from | Israel / board | How it was confirmed |
|---|---|---|---|
| Windward | https://jobs.ashbyhq.com/windward | 2 / 9 | Windward's own careers page links every role to this Ashby board. |
| Como (formerly Vivid) | https://jobs.ashbyhq.com/como | 4 / 5 | The company was renamed: vivid.security now redirects to como.io, whose careers page links its roles to this Ashby board. |
| Resident Home (Ashley Digital) | https://job-boards.greenhouse.io/ashleydigital | 7 / 11 | Resident Home's own careers page links 'View job openings' to this Greenhouse board. |
| Tavily | https://job-boards.eu.greenhouse.io/tavily | 6 / 13 | Tavily's own careers page (www.tavily.com/careers/jobs) lists its roles from this Greenhouse board. |
| eToro | https://job-boards.eu.greenhouse.io/etoroltd | 5 / 16 | Greenhouse board named 'etoro Ltd'. Its posting ids are the ones in eToro's own careers URLs (www.etoro.com/about/careers/position/{id}/). |
| Netafim | https://careers.netafim.com/jobs | 18 / 57 | Netafim's own careers host, a Teamtailor site run by its parent, Orbia. |
| Cybereason (LevelBlue) | https://jobs.dayforcehcm.com/en-US/twh/CANDIDATEPORTAL | 1 / 51 | Cybereason was acquired by LevelBlue; its careers page redirects to LevelBlue's, which links to this Dayforce board. |
| Aiven | https://aiven.io/careers/job | 1 / 49 | Aiven's own site. Its former Greenhouse board (aiven36) no longer exists and the page names no hiring platform behind it. |

## Disabled (5)

| Company | Finding |
|---|---|
| Armis | Acquired by ServiceNow (completed April 2026). The Greenhouse board is gone, no Armis board replaced it, and ServiceNow's careers site puts a bot check in front of its listings. An 'Armis' SmartRecruiters page exists but holds two postings from 2017. |
| Base | The Ashby board is gone and nothing replaced it. It also appears to have been the wrong company: its roles match base.club, a US social app, not base.ai. |
| BeamUP | The Greenhouse board disappeared between 2026-12-21 and 2026-12-23. beamup.ai still requests it and gets a 404; the two roles published on the site itself are for the US and strategic accounts. Worth re-checking, as the board may return. |
| Clarity | The Greenhouse board is gone and getclarity.ai has no careers page. Press reports say Deel agreed to acquire the company. |
| Innovid | Merged into Mediaocean. The Greenhouse board is gone; Mediaocean's own board (careers.mediaocean.com) had 6 postings, none in Israel. |

## What was not verified

- Every fetch was made from a home connection. Whether Dayforce and aiven.io
  answer GitHub's runners is not known until the first scheduled run.
- Tavily's Israeli openings were all on Nebius's board too, under other ids, so
  the same role can arrive under both names.
- That "base" was always the wrong company is inferred from its job titles.
