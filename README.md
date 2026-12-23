# job-alert-agent

A Telegram bot that watches companies' careers pages and alerts on new job
postings (Israel-relevant, including qualified remote). Runs entirely on
GitHub Actions - there is no server.

## How it works

- **A profile IS the registration.** Every company is one JSON file, in the
  structure defined by `career-site-profiler`. There is no separate
  `companies.json`. A company can be written two ways, and they behave
  identically because the second resolves into the first at load time:
  - `profiles/<slug>.json` — a full standalone profile. The right answer for a
    company that doesn't fit any platform's shape (`wix`).
  - `profiles/companies/<slug>.json` — a thin record naming a `platform` plus
    only what differs for that company (endpoint, health numbers). It is merged
    over `profiles/_platforms/<platform>.json`, which holds everything
    identical across every customer of that ATS, and the merged document is
    then validated exactly like a standalone profile.

  `platform` selects a **file**, nothing more. The fetch dispatch still reads
  `fetch_type` and `api.platform` off the *resolved* document, so there is no
  platform-name-to-function map anywhere in the resolution path, and a company
  may override any inherited field.
- **The dispatcher** (`src/fetchers/__init__.py`) reads `fetch_type` from the
  profile and routes to the matching module (`api.py` / `html.py` /
  `browser.py`), which in turn read further fields (`platform`,
  `pagination.method`, `israel_filter.structure`) to pick a strategy. A new
  company on an existing combination = one new JSON file, zero code.
- **"New job" detection** always runs on `Job.id` (the ATS's own id, or a
  canonicalized link) and never on display text - so a cosmetic change on the
  company's side can't produce a duplicate alert.
- **Health gate**, three thresholds. State is not overwritten and a
  maintenance alert goes out after two consecutive failures. A fetch that
  *raises* is counted the same way (`state.record_failure`) - it reaches the
  same threshold as a suspicious zero, rather than being logged and forgotten.
  See "Health gate" below for the three and why they don't overlap.
- **A profile is validated at load, not at fetch.** Anything the fetchers
  actually read is checked up front - the API platform must have a handler, a
  `ui_interaction` filter must carry `ui_actions_structured`, a
  `flat_multi_location` one must carry the selectors it walks. The failure
  these prevent is the quiet kind: a profile that loads, runs, raises nothing,
  and returns the wrong set of jobs.
- **Relevance = Israel, or remote that Israel can actually reach**
  (`src/relevance.py`, kept in sync with the skill's `RELEVANCE_HELPER`).
  `Remote`, `Remote - EMEA`, `Remote - Europe`, `Remote - Global` are kept;
  anything naming a foreign country **or city** is not - `Remote - New York`,
  `Hybrid - Boston`, `Remote - Zurich`. The city half of that list matters
  only at scale: with three companies those postings barely appear, with a
  hundred they are a steady trickle of jobs nobody here can take.
  A **qualified-remote posting also has its title checked** against the same
  marker list, because the region is routinely written there instead -
  `Technical Account Manager - UK` at location `Remote`. The title is consulted
  on that path only: a role with a physical Israeli location is relevant
  whatever its title says, or `Sales Engineer, DACH - Tel Aviv` would be
  dropped for naming the market it serves.
  Where a board publishes a **structured country code** next to the free text,
  that field is read on its own (`is_israel_country_code`): `IL` means Israel
  outright. A code is only safe read from a field declared to hold one — `il`
  is far too short to match inside prose, which is why it is not a keyword.
  A **foreign** code rejects nobody **unless its platform profile sets
  `api.country_code_is_authoritative`**, which only Comeet and Workable do and
  only after their fields were audited live. Even then it never outranks a
  positive signal: a physical Israeli location wins, an `IL` code wins, and so
  does text naming a region that *contains* Israel (`EMEA`, `Europe`,
  `Global`, `Worldwide`). See "A country code that can say no" below.
- **The fetch phase - and only the fetch phase - runs concurrently**
  (`fetchers.fetch_all`). Everything after it stays sequential and in profile
  order. See below.
- **A filter chain** (`src/filters.py`) runs between the diff and the send,
  deciding what is *shown* - not what counts as new. See below.

## Concurrency and run time

A run's cost is almost entirely the fetch loop, and every company is an
independent call to a different host - so the fetch runs in two pools, sized
by the resource each kind of fetch actually consumes:

| Pool | Companies | Default | Bounded by |
|---|---|---|---|
| `JOB_ALERT_NETWORK_WORKERS` | `api`, `html` | 12 | remote-host politeness; each is a different host |
| `JOB_ALERT_BROWSER_WORKERS` | `playwright` | 2 | RAM/CPU - one whole Chromium each |

Measured per company: **api ~0.4-1s, playwright ~30s**. That ~30x gap is why
the two are pooled separately, and why the browser count is the one that
decides a run's wall clock.

**The browser bound is a correctness limit, not a performance knob.**
Oversubscribing it doesn't just run slower - contention pushes the
first-page selector wait past its budget. Measured on the live Wix page: 3
concurrent Chromiums on a 4-core laptop turned a healthy 16-job fetch into
**0 jobs on all three**. Raise it only together with a bigger runner
(GitHub-hosted is 2 vCPU / 7 GB on a private repo, 4 / 16 on a public one).

**Everything downstream of the fetch stays sequential**, in profile order:
the diff, the state write, the filter chain's shared counters and the
Telegram send are order- or rate-sensitive, and cost little enough that
parallelising them would buy noise and risk. Results are consumed in profile
order however the pool scheduled them, so logs, state writes and alert order
stay deterministic.

Rough wall clock at 100 companies, dominated by the browser count:

| Mix (api/html/playwright) | Sequential | Concurrent |
|---|---|---|
| 80 / 15 / 5 | ~7 min | **~2 min** |
| 60 / 15 / 25 | ~15 min | **~4 min** |
| 40 / 20 / 40 | ~24 min (over the 20-min timeout) | **~6 min** |

Fixed overhead is ~2 min regardless of company count (checkout, pip install,
`playwright install --with-deps`, the state commit).

### Time budgets

The estimates above are estimates. A slow site, a cold CDN or a retry can
double a company's time, so there are two hard budgets, both sized against
check.yml's `timeout-minutes: 20` rather than against anything in the code:

| Budget | Default | What it does |
|---|---|---|
| `JOB_ALERT_FETCH_BUDGET_SECONDS` | 780 (13 min) | Once reached, companies whose fetch hasn't *started* are skipped for this run. Not failures - nothing was tried, so no counter bump and no maintenance alert. |
| `JOB_ALERT_COMPANY_BUDGET_SECONDS` | 240 | Wall-clock ceiling on one company's paginated walk (`pagination.max_seconds` overrides per profile). Exceeding it **raises** - a partial page walk would be indistinguishable from a company with fewer jobs. |

**Why a budget at all**: the workflow kills the job at 20 minutes, and a
killed job never reaches the "Commit updated state" step - so every state
write the run had already made is thrown away, and the next run repeats the
same work into the same wall. Finishing early with some companies skipped is
strictly better than finishing none of them. The company budget exists
because the fetch budget can only stop companies that haven't *started*: a
thread holding a Chromium can't be interrupted.

The detail layer has a matching budget: `MAX_DETAIL_FETCHES_PER_RUN` (40) is
a **run-wide** allowance shared by every company, not 40 per company. It is
almost never reached, because **93% of postings carry their description
inline** in the listing response and so cost no request at all. Re-measured
2026-08-20 at 368 companies: **343 are `detail_fetch.method: inline`**, `wix`
has no `detail_fetch` at all, and the remaining **24 use `json`** — one GET
per *new* posting, drawing on the shared budget. The inline share went UP as
the corpus grew, from 91% to 93%, because every platform added since is
inline: Comeet via `&details=true`, Workable via `?details=true`. That was a
deliberate selection criterion, not luck — see EXPANSION_STRATEGY.md.
That headroom is what makes a much larger company count viable — the cap, not
the fetch time, was the binding constraint.

**Telegram sends are paced** at ~1/second (`JOB_ALERT_SEND_INTERVAL`) and a
429 is retried after the `retry_after` Telegram asks for. Every company sends
to the same chat, so at three companies this never fires and at a hundred it
is the likeliest thing to break.

**Actions minutes**: only billed on a *private* repo. At 8 runs/day that is
240 runs/month, so a 2,000-minute free tier affords ~8 min per run - which
sequential fetching at 100 companies would blow, and concurrent fetching
comfortably fits. On a public repo this cost does not exist.

## Health gate

The worst failure this project has is not a crash - it is the scraper quietly
returning *fewer* jobs than exist. The diff only reports what it saw; what it
didn't see is never mentioned, nothing raises, and the bot goes silent while
looking perfectly healthy. Three checks, covering three different shapes of
that (all skipped when `zero_is_plausible`):

| Check | Catches | Needs |
|---|---|---|
| count is **0** after a healthy run of **≥ 3** | a dead `job_selector` | nothing |
| count below **`health.expected_min_jobs`**, from a run above it | **slow decay** - a drift downwards over weeks never trips a run-to-run comparison | a number in the profile |
| count below **40% of the last healthy run** (baseline ≥ 10) | **sudden breakage** - broken pagination, page 1 parses and pages 2..N stop coming | nothing |

**The zero check has a baseline too, and it is the newest of the three.** It
did not, and fired on `1 -> 0` — the smallest and most ordinary event a job
board can produce, one role being filled. Measured over the five days to
2026-08-23: **every** maintenance message the bot sent, roughly 26 of them
against 5-10 job alerts on a working day, came from four companies going
`1 -> 0`. Not one was broken. The ratio check had always refused to judge a
board below 10 for exactly this reason; the zero check now refuses below
`ZERO_COLLAPSE_MIN_BASELINE` (**3**). What that gives up is a per-run alert for
a fetch breaking at a one-posting company — which the corpus health report
catches instead, and which is read on purpose rather than while the user is
trying to read job alerts.

The last two overlap on a good day and cover opposite failure shapes on a bad
one, which is why both are there. **The ratio is the one that scales**:
`expected_min_jobs` is a number a human picked on one day, and at a hundred
companies those numbers go stale faster than anyone maintains them. Set it
lazily - roughly half the observed count is fine. It only has to catch the
decay the ratio can't see.

**Every hit times out - but not on the same clock.** While the gate holds,
`process_company` returns no new jobs, so the hold is never free.

- A **partial collapse** costs *jobs*: a false positive silently stops
  detecting real postings at that company, which is the very failure the gate
  exists to prevent. After `PARTIAL_COLLAPSE_ACCEPT_AFTER` (**3** runs, ~9h)
  it reports the drop one last time, accepts the lower count, and resumes.
- A **total zero** costs *attention*. This used to hold forever, on the
  reasoning that a frozen zero misses no jobs - true about jobs, false about
  the alert. `should_alert_failure` fired on **every** run once the counter was
  past its threshold, so a company that genuinely closed its last Israeli role
  re-sent the identical maintenance alert every three hours, indefinitely, with
  no path back to healthy that didn't involve a human editing JSON. Observed on
  `panaya`: six identical alerts for a board that is perfectly healthy and
  simply has no Israeli opening right now. So it accepts too, after
  `TOTAL_ZERO_ACCEPT_AFTER` (**6** runs, ~18h) - longer than a partial,
  because holding a zero really is the cheaper mistake.

### How often a failure is allowed to say so

Independent of the gate, and the other half of the 2026-08-23 noise fix.
`failure_alert_due` replaces the old `failures >= threshold`, which re-sent the
identical message on every run once a company was two runs into trouble. The
rule now: **alert when it breaks, then only when the failure count doubles.**

At a three-hour cron a company that stays broken is reported at 6h, 12h, 24h,
2d and 4d — five messages in the first week instead of 55 — then 8d, 16d, and
a couple a month after that. Each silence is twice as long as the last, which
is the property worth having: the alert stays alive for a breakage nobody has
fixed without ever being the reason the channel stops being read. A healthy run
zeroes the counter, so a company that recovers and breaks again is loud again
immediately.

And whatever survives both rules is **batched**: every company-level
maintenance event in a run goes out as one digest message
(`notifier.format_maintenance_digest`), after the job alerts rather than
before. A single event still renders exactly as it always did. The count in the
header is the thing a per-company message could never say — three companies
reads as churn, forty reads as the bot itself, and arriving one at a time those
two looked identical.

Accepting either one empties nothing it can't recover from: if the drop *was* a
breakage, the postings that stopped coming back are now un-seen and re-alert the
moment the fetch is fixed. That errs toward re-sending rather than toward
silence, which is the direction every decision in this project takes.

> A gate with no exit is not a safer gate. It either blocks real postings or
> repeats one alert until the user stops reading them - and the next one will
> be real.

## Corpus health report

`src/health_report.py` — the corpus-level twin of the health gate, and the
standing report `_onboarding/EXPANSION_STRATEGY.md` section 7 asks for by name.
Read-only, costs no requests, reads only `state/` and `profiles/`.

```bash
cd src
python health_report.py            # the full report
python health_report.py --telegram # the /health summary
```

**Why it has to be corpus-level.** Every check in the run compares a company
against *itself*. That is structurally blind to a company that has never
delivered anything: its fetch succeeds, its count is a steady and plausible
`0`, so the gate has nothing to compare against and `zero_is_plausible` is
true because it was true on the day it was imported. That is exactly how the
Comeet location bug hid at `bird_aerosystems`, `final`, `imagen` and `gk8` —
found only because someone noticed those four had never sent a single alert.
At 145 companies it hid for months; at 368 it hides better.

**State does not record whether an alert was sent**, and the report does not
pretend otherwise. It uses two labelled proxies:

| Proxy | What it reads | Strength |
|---|---|---|
| **deliverable** | the stored title, put back through `roles.classify`; `target` or `unknown` means the role filter would pass it | strong — zero of these means the company *cannot* deliver, whatever its fetch does |
| **churn** | a posting whose `first_seen` is later than the company's earliest (seeding stamps one timestamp on the whole batch, so anything later was genuinely *detected*) | weak — a small board goes weeks without a req, so it is a watchlist ranked by board size |

Seven sections: structurally silent companies, **implausibly small boards**,
duplicate job ids, health-gate state, staleness, distribution by platform, and
the filter funnel.

**It runs on a schedule now** (`.github/workflows/health.yml`, Sunday 06:00
UTC), and that is not a small change. This report could always be asked for
over Telegram and nothing asked for it — so on 2026-08-23 an audit found four
companies whose ATS had moved out from under a still-valid endpoint, `wiz`
pointed at a board with two postings on it for eleven days, and three Workday
boards silently truncated at 500 postings. Every one of those is visible in
this report. The report was simply never run, which is the whole difference
between a detector and a standing check.

### The board is the denominator

**Every number this project stores is post-filter**, and that is why the wrong
endpoint was invisible. `last_count` is the *Israel-relevant* count, so these
two are the same observation:

| | board returns | Israel-relevant | `last_count` |
|---|---:|---:|---:|
| a real zero | 41 postings | 0 | `0` |
| the wrong board | 2 postings | 0 | `0` |

Both stable, both healthy, both satisfying every check in the project — because
every check compares a company against *itself*, and a company pointed at the
wrong board is perfectly consistent with itself forever. `wiz` had
`board_token: wizprivate`, a real Greenhouse board with two postings on it,
against `wizinc` with 124 postings and 22 Israel-relevant. It was verified,
green, and had a test asserting the mis-resolution was a fact about the
company.

So fetchers now return `models.JobList` — a `list` subclass carrying
`board_total`, the size of the whole board before relevance — `state` records
it as `last_board_total`, and the report flags any board of **≤ 3** postings.
A `list` subclass rather than a new return type so that no caller had to
change, and so a fetcher that does not report the number (`html`,
`playwright`) returns a plain list whose `board_total` reads as `None`:
"not reported" and "reported as zero" have to stay distinguishable, since
telling zeros apart is the entire point.

It pays for itself in the alert text too. "Got 0 jobs" now continues with
either *"the board itself still returns 41 postings"* (the fetch works; the
Israeli roles are gone) or *"the board itself returned 0 postings of any kind"*
(check the endpoint).

**The duplicate-id check is new and it found something on its first run.**
`process_company` writes `last_count = len(fetched)` and the `jobs` map keyed
by `Job.id` in the same breath, so on a healthy run the two must agree. A gap
means two postings shared one id and the dict kept one — and because the diff
runs on `Job.id`, the loser is not merely hidden, it is *permanently
un-alertable*. Nothing else in the project compares those two numbers.

Measured 2026-08-20 across all 368 companies, exactly one company disagrees:
**`neogames` reports `last_count: 2` against one stored job whose id is the
literal string `"Regular"`.** The Workday platform profile maps
`api.fields.id` to `bulletFields.0` and documents it as the requisition id
(`R29093`); on the Aristocrat tenant that field holds the *employment type*
instead, so every posting on that board arrives as `"Regular"`. The other 10
Workday companies are fine (`R29093`, `JR101044`, `R-093278`, …), which is why
this looks healthy from every angle except this one. The company's health gate
has never fired and never will.

**The `expected_min_jobs` check catches what the gate cannot see.** The gate
fires only on `count < floor <= previous` and accepts the new count after three
runs, so a company that *settles* below its floor is invisible to it forever
after — the stale-floor case that started the 2026-08-19 maintenance pass
(Datadog, lowered from 4 to 0). The report lists them every time it runs.

**Platform-level silence is called out explicitly**, because that is the shape
a fetcher or platform-profile defect makes: not one failing company, but one
platform's boards quietly wrong together while every other platform looks
normal. A platform with at least 5 companies whose silent rate is 2× the
corpus rate is flagged.

**Per-company filter funnel, honestly scoped.** `state/filter_stats.json` is
corpus-wide and carries no slug, so "which company produced the undetermined
pile" is not answerable from it. What *is* answerable is which companies can
never produce a number at all, because their profile has no way to reach a
description — the report lists those instead (today: `wix` alone).

## Experience filter

Default: **ON**, suppressing postings that require **more than one year** of
experience.

The experience requirement is not in the job listing (the listing returns
only `id`/`title`/`location`/`url`), so there is a detail layer
(`src/detail.py`) that fetches the posting's description according to
`detail_fetch` in the profile - `inline` (the description already arrived
with the listing, zero requests), `html`, `playwright`, or `none`.

**Always check for `inline` before building a per-posting request.** This is
the project's cheap-to-expensive rule, and it has paid off: both Lever and
Greenhouse return the full description in the listing itself, so both
verified companies cost zero extra requests. `inline_field` also supports a
field that is an **array of sections**
(`[{text: heading, content: "<li>..."}]`, Lever's shape) and not just a
string - `detail.render_sections` turns it into HTML before parsing, keeping
the headings, because the heading is what promotes an unmarked bullet to
"mandatory".

**Order of operations - critical:**

```
fetch → dedupe → diff against state → NEW jobs
      → write ALL new ids to state        ← BEFORE filtering
      → title pre-check → detail fetch → filter chain
      → notify survivors
```

State is written **before** filtering on purpose: state means "everything
ever seen", filtering is presentation only. If suppressed jobs were left out
of state, each one would look new on every run and its detail page would be
re-fetched forever. **Accepted consequence:** turning the filter off does not
retroactively deliver jobs suppressed while it was on. There is no replay
mechanism, by design.

**What happens when a send fails.** That same ordering means a company whose
alert failed has jobs recorded as "seen" that the user never saw, and
committing that would make the loss permanent. So the run **rewinds that one
company** to its pre-run state - the jobs are un-seen and re-sent next run -
and every other company still commits. Only if the rewind itself fails does
the run exit non-zero, which skips the commit step and discards everything.

That fallback used to be the only behaviour, and it had a cost that only
appears at scale: discarding every company's state meant one broken company
re-sent *all* the others' alerts on the next run, every run, until it was
fixed.

**Fail-open**: if no number is found, the posting is **sent**, flagged.
Losing a relevant job costs far more than two seconds of scrolling. A
detail-layer failure (404, dead selector, timeout) is likewise just
"undetermined" - it does **not** mark the company as failing, does not block
the state write, and does not abort the run. That is entirely separate from
`health` / `expected_min_jobs`, which concern the listing and were left
untouched.

**Three flag levels** (all three are sent - the flag only sorts them):

| Flag (as sent, in Hebrew) | Meaning |
|---|---|
| `✅ ניסיון: עד שנה` | A number was found, and it is at or below the threshold |
| `⚠️ לא צוינה דרישת ניסיון` | No number found at all |
| `🔶 לא צוין מספר, יש סימני ותק` | No number, but `proven experience` / an advanced-degree requirement is present |

The third level exists because, per Indeed Hiring Lab data (US, April 2024),
only ~30% of postings state a number of years - meaning "undetermined" is the
majority, and without a further split the flag would be meaningless.

**The title pre-check** rejects `senior`/`lead`/`staff`/`principal`/`manager`
and friends at zero request cost. A junior-sounding title does **not** earn
an automatic pass on the *experience* question: per LinkedIn analysis, ~35% of
postings labelled "entry-level" still demand 3+ years, so they are still
fetched and still evaluated on their stated number.

What a junior word *does* do (added 2026-08-18) is stop a seniority noun
elsewhere in the same title from rejecting the posting outright. The only
false negative in the bot's entire delivered history was mprest's **`Junior
Project Manager`**, rejected for containing "manager". Also added that day,
with the count each caught on a live snapshot: `leader` (33 - `lead` is
whole-word, so it never matched `Leader`), `experienced` (20), `expert` (15),
and the C-level set. Deliberately *not* added: `specialist` (30 postings, and
it is a level rather than a seniority - `Technical Support Specialist -
Student Position`) and `owner` (`Product Owner` is routinely a mid role).
`(CTO Group)` is exempted - at Mobileye that names an organisation, not a
level.

## Role filter

Default: **ON**. Suppresses postings outside the user's job families, from the
title alone - so it costs no request, and it runs **first** in the chain, which
means an off-target posting never reaches the experience filter's detail fetch
either.

The four target families are software/data/ML engineering, hardware/VLSI/
embedded, data analyst/BI/product, and IT/technical support. Everything else -
finance/legal, sales/CS/marketing, HR/admin, manual and warehouse - is
rejected. Measured before it existed: **~47% of delivered alerts were outside
these families** (Bookkeeper, Payroll Accountant, General Counsel, Securities
Sales Representative, Warehouse Clerk, Marketing Admin).

**It is a blocklist, not an allowlist, and that is not an accident.** The
corpus contains real on-target roles whose titles name no technology at all -
`DFIR`, `CyOps Analyst`, `InfoSec & SecOps`, `Junior Intelligence Analyst`,
`System Integrator`. An allowlist drops every one of them, and state is written
before filtering, so a drop is permanent. So: blocked domain → reject, target
family → pass, **neither → pass, flagged `❓ תפקיד לא מזוהה`** (~15% of
postings). `/filter role off` disables it; `send_unknown: false` in
`state/filters.json` inverts the fail-open, and is the role filter's equivalent
of `strict` - off by default for the same reason.

`roles.TECH_OVERRIDES` is what lets both of these be right at once: a bare
`engineer` is deliberately **absent** from it, so `Sales Engineer` stays
blocked while `Support Engineer` does not. Matching is whole-word throughout -
`Salesforce Developer` must not read as sales.

### Hebrew titles carry a gender infix

Israeli boards write gender-inclusive forms — `מנהל.ת`, `מפעיל/ת`, `עובד.ת` —
and `_normalize` turns that punctuation into a space. So the infix lands
**between the words** of a multi-word term and the term silently stops
matching: `מנהל.ת חשבונות` normalizes to `מנהל ת חשבונות`, which is why
`הנהלת חשבונות` — on the blocklist since the beginning — never caught a single
bookkeeper posting. Measured: the term `מנהל חשבונות` scores **0 hits** across
2,101 live postings, while the single word `חשבונות` catches it.

**Prefer single words when adding Hebrew terms.** `משאבי אנוש` and
`סוכן מכירות` are fragile the same way today; both survive only because
`מכירות` catches the sales case anyway.

### Adding a term is a permanent drop, so it gets measured first

14 Hebrew terms were added on 2026-08-19, after the Comeet location fix started
surfacing SodaStream's and SolarEdge's factory-floor postings. Each was run
against the whole live corpus and the **complete** list of postings it removes
was read by hand before it went in. Together they move **21 of 2,101 postings**
(1.0%) from `unknown` to `blocked`, and move **nothing** out of `target` — the
target count is identical before and after, at 1,370. What goes: solderer,
bookkeeper, production worker, payroll accountant, admin manager, plant
operations coordinator, collections clerk, lathe/milling operator, machine
operator, injection-moulding technician, customer service rep, building
maintenance, SMT operator, Wolt Market pickers, and seven QC inspectors.

Eight candidates were **rejected**, each by a specific posting it would have
taken. They are listed in `roles.py` with the reason, because the reason is the
useful part:

| Rejected | The posting that killed it |
|---|---|
| `ייצור` (production, correct spelling) | `טכנאי/ת ייצור רכיבים אופטיים מדויקים` — a target role — and `הנדסאי/ת אלקטרוניקה בהנדסת ייצור`, which is electronics practical engineering |
| `מרכיב` (assembler) | MKS's `Temp Calibration Technician/Assembler`, a target role on `technician` |
| `משמרת` (shift) | an IT/NOC shift lead is written the same way; 2 factory postings is not worth that |
| `לקוחות` (customers) | `תמיכה בלקוחות` is IT support |
| `תפעולית` (operational) | broader than `מפעלית` for the same single hit |
| `מחסן` (warehouse) | 0 hits today, and it is the second word of `מחסן נתונים` — data warehouse |
| `שבבי` (machining) | shares its root with `שבב` — a **chip**, the hardware family this bot exists for |
| `עיבוד` (processing) | `עיבוד תמונה` and `עיבוד נתונים` are image and data processing |

`יצור` **is** on the list and `ייצור` is not, which looks like a typo and isn't:
the defective spelling appears only in `עובד.ת יצור` (production worker), while
the correct one appears in on-target hardware titles.

**`מבקר` knowingly contradicts the English list**, by an explicit call. `quality
control` and `quality assurance` are `TARGET_FAMILIES` terms, so an English QC
title passes and the Hebrew one does not. All seven postings it catches are
production-line inspection — `Finishing Operator / מבקר/ת איכות`, a metal
plant, an aerospace QC bench — not the software QA those English terms are
aimed at. `מבקר` (inspector/auditor) does **not** collide with `בקרה` (control),
so `מהנדס/ת בקרה` stays on target. The residual risk is stated rather than
hidden: a Hebrew software-QA role written `מבקר/ת איכות תוכנה` would now be
dropped silently. Nothing in the corpus is written that way, and no override
was invented for a posting that has never been observed — but that is the shape
to watch.

### A second Hebrew trap: prepositions glue on

`ב/ל/כ/מ/ש/ה` attach directly to the following noun, so `מפעל` (factory) scores
**0 hits** while the corpus plainly contains `למפעל מתכת` and `במפעל ההרכבות`.
Stripping those prefixes generally is *not* safe — `בקרה` would become `קרה` —
so the answer is to pick a term that appears unprefixed rather than chase the
inflections. Two factory postings are deliberately left delivered-and-flagged
for exactly this reason.

**Repeat titles are tagged, never dropped** (`🔁 כותרת שכבר הופיעה`). A posting
that is closed and re-opened comes back with a NEW id - a new Comeet uid, or a
new Wix URL slug, which is what Wix's id is derived from - so the diff
correctly sees a brand-new job and alerts again. Two of the 24 alerts delivered
between 13 and 18 Aug were this (Kaltura `Help Desk`, Wix `Payroll
Accountant`); each company had exactly one live posting with that title, so it
was **not** the per-city duplication `collapse_duplicate_titles` handles.

`filters.recently_seen_titles` reads the company's **pre-run** state snapshot -
`jobs` already records every posting's title and `first_seen`, so no new
storage was needed - and marks any title seen in the last
`REPEAT_TITLE_WINDOW_DAYS` (14). It must be the pre-run snapshot: the state
write happens before filtering, so the live file already contains the new job
and every title would match itself.

Tagging rather than suppressing is a deliberate call. `Help Desk` and `QA
Engineer` are exactly the titles a company reuses for a genuine second req, and
a drop would be permanent - there is no replay. The tag costs one skimmable
line; a wrong suppression costs a job.

Temporary and maternity-cover roles are **tagged, never dropped**
(`⏳ משרה זמנית/חלופת לידה`): Wix's `QA Engineer (Temp position)` and Playtika's
`UI/UX Designer - maternity leave replacement` are real entry points.

**Commands:**

```
/filter                    state of every filter
/filter role on|off        turn the role filter on or off
/filter experience on|off  turn one on or off
/minexp 2                  change the threshold (in years)
/minexp strict on|off      in strict mode, "undetermined" is suppressed
                           instead of sent
/stats                     per-filter counters, each in its own vocabulary:
                           experience - rejected by title / number found and
                           passed / number found and rejected / undetermined /
                           undetermined with seniority signals
                           role - in-scope / off-target / unclassified sent /
                           unclassified dropped
/health                    the corpus-health summary: how many companies can
                           never deliver anything, duplicate job ids, failing
                           companies, stale fetches, platform outliers. Reads
                           state and profiles only - no fetch, unlike /jobs.
                           The full listing is the CLI report.
```

Settings are stored in `state/filters.json`, which the workflow already
commits - so they can be changed from a phone with no commit and without
touching the workflow. The `/stats` counters are the only way to tell whether
the filter genuinely works or merely appears to: the ~30% figure is US
aggregate data and may not hold for Israeli postings.

## Adding a company

1. Open a conversation with Claude and ask to add the company - this invokes
   the `career-site-profiler` skill. That skill is also what determines the
   company's `detail_fetch` (verifying it against a real posting URL) - it is
   never guessed by hand.
2. Save the resulting `profile.json`. If the company sits on an ATS that
   already has `profiles/_platforms/<platform>.json`, write a thin record to
   `profiles/companies/<slug>.json` instead — `platform`, `slug`, `name`,
   `careers_url`, `api.endpoint` and `health`, and let the rest be inherited.
   Otherwise save the full profile as `profiles/<slug>.json`.
3. Run `python run.py --seed` (manually, via `workflow_dispatch` or locally)
   to seed state without firing alerts for every already-open posting.
   **`--seed` only touches companies that have no state yet**, so it is safe
   to run after adding profiles in batches: the existing companies cost no
   fetch and keep their `first_seen` history. `--seed --force` re-seeds
   everything, which resets that history - rarely what you want.
   If the fetch budget runs out mid-seed, the companies that were reached are
   committed; just run `--seed` again for the rest.

   For a large batch, seed in **stages** rather than all at once:

   ```bash
   python run.py --seed --limit 25
   ```

   Re-run it to take the next 25 — because the command skips what is already
   seeded, repeated runs walk the backlog without repeating a company, and the
   order is stable so the batches are reproducible. `--only <file>` seeds a
   named list of slugs instead (one per line, `#` comments allowed). Staging
   matters because seeding is the one irreversible step in adding a company: it
   decides which postings count as already-known and are therefore never
   alerted, so doing 139 in one pass records that decision for ~1,350 postings
   with no chance to look in between.
4. From the next cron run, the company is under normal monitoring.

**`/add` in Telegram does NOT do this automatically (deliberate in v1)** - it
only reports that a manual profiling session is needed. `/remove <slug>`
disables a company (`enabled: false`) without deleting history. `/list` shows
every company and its status (names only, not jobs). `/jobs <slug>` fetches
live (not from state) the currently open Israel-relevant postings for that
company - up to 20 in one message (Telegram's 4096-character limit), with a
link to the full careers page if there are more.

**Telegram commands do not run in the background.** No process is listening -
they are read once per cron run (piggybacked), so response time is up to one
cron interval (3 hours) plus GitHub's usual delay. This is a deliberate
design decision: a dedicated cron for commands would on its own burn a
private repo's entire Actions quota.

## Running locally

```bash
pip install -r requirements.txt
python -m playwright install --with-deps chromium   # only if a playwright company exists
export TELEGRAM_BOT_TOKEN=...
export TELEGRAM_CHAT_ID=...
export JOB_ALERT_BROWSER_WORKERS=2   # optional - see "Concurrency and run time"
export JOB_ALERT_SEND_INTERVAL=0     # optional - disable send pacing locally
cd src
python run.py --seed           # seeds only companies with no state yet
python run.py --seed --force   # re-seed everything (resets first_seen)
python run.py                  # a normal run
python health_report.py        # the corpus-health report - read-only, no fetch
```

## Tests

```bash
cd tests && python -m pytest -v
```

## Current status

**368 companies are registered, 363 enabled and 5 disabled**, as of 2026-12-23.
The 5 have no usable job board any more; see the 2026-12-23 pass below.

The registry reached 368 on 2026-08-20, up from 256 on 2026-08-19
and from 145 before that. All 368 load with no profile errors. The last full
live run fetched **368/368 with 0 failures in 24 seconds**, a wall clock set
entirely by `wix`, the single `playwright` company, with every API company
finishing inside it.

| Platform | Companies | Shape |
|---|---:|---|
| Comeet | 196 | thin records over `_platforms/comeet.json` — **−3 on 2026-08-23** and **−3 on 2026-12-23**, migrated away |
| Greenhouse | 83 | thin records over `_platforms/greenhouse.json`; 4 disabled |
| Ashby | 28 | thin records — **+2 on 2026-08-23**; 1 disabled |
| Workable | 16 | added 2026-08-19 — new fetcher, new platform profile |
| Lever | 16 | thin records (1 EU-hosted) |
| SmartRecruiters | 13 | added 2026-08-19 — the fetcher existed but no platform profile did |
| Workday | 11 | added 2026-08-19 — new fetcher, new platform profile; +2 on 2026-08-20 |
| HiBob | 1 | its own careers product — see below |
| Teamtailor | 1 | `netafim` — added 2026-12-23, new fetcher |
| Dayforce | 1 | `cybereason`, through LevelBlue — added 2026-12-23, new fetcher |
| *(standalone)* | 2 | `wix`, the only `playwright` company, and `aiven`, the only `html` one |

**The corpus holds ~3,000 Israel-relevant postings and turns over ~55 a working
day** (measured from `first_seen` across every state file: 59 Wed, 56 Thu, 5
Fri, 0 Sat). Of the whole corpus, 19% is off-family, 58% of what remains is
rejected on a senior title, and ~17% survives to be delivered — of which **94%
passes because nothing could disqualify it**, not because it was verified
junior. Only 29 postings in the entire live corpus state a requirement of one
year or less. That last number is the honest answer to "why so few jobs": the
filters are working, and the market is the constraint.

### The 2026-12-23 pass: 13 dead boards

Thirteen companies had been failing on every run because the board they pointed
at no longer existed. Eight were found again, five have none and are disabled.

- **Repaired:** `windward` and `vivid` (now named Como) on Ashby;
  `resident_home`, `tavily` and `etoro` on Greenhouse; `netafim` on Teamtailor;
  `cybereason` on its acquirer LevelBlue's Dayforce board; `aiven` read from its
  own page.
- **Disabled:** `armis`, `base`, `beamup`, `clarity`, `innovid`. Each profile
  says why in `_disabled_note`.

They were deliberately **not re-seeded**: what is open there today was never
seen while the boards were dead, so it goes through the normal filters once.

An `html` page on which `job_selector` matches nothing is now an error rather
than an empty list. Aiven has one Israeli opening, and 1 → 0 is below the health
gate's baseline, so a broken selector would have been silent.

The evidence per company is in `_onboarding/dead_rows_reresolution.md`.

### The 2026-08-23 pass: the maintenance channel, and what a post-filter count cannot see

Two problems that turned out to share a cause — every number the project keeps
is measured *after* the Israel filter, and every check compares a company only
against *itself*.

**The noise.** Roughly 26 maintenance messages in five days, against 5-10 job
alerts on a working day. All of them from four companies going `1 -> 0`, none
of them broken. Two independent multipliers, both fixed above: the zero check
had no minimum baseline, and a company two runs into trouble re-alerted on
every run forever. Events that were never real are gone; the repeats of real
ones are on a doubling schedule; whatever survives is one digest message per
run.

**The silence.** A raw-board audit — every board fetched twice, once with
relevance forced true — turned up 225 Israel-relevant postings the bot could
not see:

| Company | Was | Cause | Now |
|---|---:|---|---:|
| `palo_alto_networks` | ~25 | Workday walked 25 pages of 20 and stopped; the board holds 1,435 | **149** |
| `aidoc` | 0 | moved Comeet → Greenhouse `aidocmedical` | **27** |
| `moon_active` | 0 | moved Comeet → Ashby `moonactive` | **24** |
| `wiz` | 0 | `board_token: wizprivate` (2 postings) → `wizinc` (124) | **22** |
| `johnson_johnson` | 1 | 1,731-posting board, truncated at 500 | **21** |
| `merck` | 3 | 888-posting board, truncated at 500 | **11** |
| `novidea_software` | 0 | moved Comeet → Ashby `novidea` | 0 (a real zero) |

None of it raised anything. The migrated Comeet endpoints still *authenticate* —
a wrong token answers HTTP 400, these answer HTTP 200 with `[]` — and the
Workday truncation was there from the first run, so it collapsed nothing for
the gate to compare against. Three further companies (`ai21_labs`, `fabric`,
`playstudios`) were checked the same way and are genuinely empty; their
profiles now record that, so the next audit doesn't repeat the search.

Both fixes are structural rather than one-off: `board_total` makes the wrong
endpoint visible, `israel_facet_auto` resolves Workday's location facet live
instead of baking a list that goes stale, and the health report now runs
weekly. **The relevance filter was cleared in the same audit** — of 8,363
postings dropped as not-Israel-relevant, zero carried an Israeli city in their
location.

### The 2026-08-20 change: a country code that can say no

`EXPANSION_STRATEGY.md` step 8 recorded the bare-`Remote` rule as the thing to
revisit before any global-platform expansion, and named the asymmetry
underneath it: `is_israel_country_code` was additive, so a foreign code
identified nobody and **rejected** nobody.

The company-level admission gates added a day earlier stop a whole US employer
at import — CapsLock, MRIoA, BDR Solutions, OuterBox, ROI Agency, Medvidi, each
one `location.country == "US"` with a label reading `Remote`. What they cannot
do is judge a *posting* inside a company that genuinely hires here. Measured
through the real fetcher against **all 202 live Comeet and 16 live Workable
boards** on 2026-08-20, that is exactly where the remainder was.

**The field earned the right to reject; the flag records that it did.**
`api.country_code_is_authoritative` is opt-in per platform and absent
everywhere it has not been verified:

| Platform | Field | Distinct values | Shape | Empty |
|---|---|---:|---|---:|
| Comeet | `location.country` | 60 over ~3,200 postings | every non-empty one a bare 2-letter code | 143 |
| Workable | `locations[].countryCode` | 103 | all 2-letter; 0 disagreements with the free-text country name | 0 |

Greenhouse's `location.name` is free text a company types by hand and has no
flag, so its behaviour is byte-identical to before —
`tests/test_country_code_authority.py` pins the un-flagged path against the
exact expression the fetchers used previously.

**What it dropped: 1,606 → 1,596 postings. Ten, all Comeet, all US roles.**

| Company | Postings | Location text | Why the text rule could not see it |
|---|---:|---|---|
| `faye` | 4 | `Remote - East Coast`, `West Coast - Remote` | the marker list has countries, cities and states — no coasts |
| `linx_security` | 3 | `U.S. Remote` | `_normalize` turns punctuation into spaces, so this reads `u s remote` and the `us` marker cannot match |
| `atera_networks` | 2 | `Remote` | bare, on a US req, in a board that still delivers 12 Israeli postings |
| `sentra` | 1 | `Remote` | same, beside 8 |

Zero Israeli postings lost, **no company dropped to zero**, no health floor or
relative-collapse threshold crossed anywhere in the corpus (`14→12`, `11→7`,
`10→7`, `9→8`, against a collapse ratio of 0.4). Afterwards all four companies
deliver **only** postings whose location text names a physical Israeli place —
nothing surviving there rests on the qualified-remote path at all, which is the
strongest available evidence that the ten were the foreign remainder and not a
slice off the top.

**Six at-risk postings were deliberately kept.** When the free text names a
region that *contains* Israel and the picker names one country, the two
disagree — and this project fails open on a disagreement about location. Chaos
Labs publishes `{"name": "Remote", "city": "Europe", "country": "GB"}` on three
engineering roles and Prisma Photonics `{"name": "Europe (Remote)",
"country": "GB"}` on a Director, Sales EMEA; a company that meant "United
Kingdom" had no reason to type "Europe" beside it. The carve-out is not free:
Quantum Machines' `EMEA Remote, Stugart` (a misspelt Stuttgart) and Upwind's
`EMEA (Remote), Lecrín` (a village in Granada) are physically abroad and
survive on their `EMEA` token. Both are delivered today, so that is not a
regression — it is the price of not guessing about the other four. Without the
carve-out Chaos Labs would have gone to **zero**, tripping its health gate.

Workable's flag changes **nothing** on today's corpus and is set on the field's
quality rather than on a number. That is recorded as such in
`profiles/_platforms/workable.json` rather than dressed up.

### 2026-08-20: the first corpus-health report

`src/health_report.py`, run against all 368 companies. Headline: **2,821
tracked postings, 2,278 of them deliverable (80.8%)**, 368/368 profiles load,
0 seed gaps, 0 unreadable state files, 0 companies stale past 24h, 0 profiles
unverified past 90 days, 0 companies parked below their `expected_min_jobs`.

**18 companies (4.9%) are structurally silent** — they have no tracked posting
whose title the role filter would pass, so they cannot deliver anything today:

- **12 track no postings at all.** Nine carry `zero_is_plausible: true` and are
  correct by construction (`wiz` is the worked example). **Three do not** —
  `nielsen`, `panaya`, `slice` — and of those `panaya` is the already-recorded
  case whose single Israeli role was filled. The other two are the ones worth a
  live check.
- **6 track postings, none deliverable**: `windward` (Controller, Sales
  Director, Solution Engineer), `media_force`, `bookaway`, `scylladb`,
  `verifone`, `neogames`. Every one is a correct rejection by `roles.py` — a
  sourcing outcome (gate 4 in EXPANSION_STRATEGY.md 7), not a scraper defect.

**No platform is an outlier.** Silent rates: Comeet 5.4% (202 companies),
Greenhouse 6.1% (82), SmartRecruiters 7.7% (13), Workday 9.1% (11), and 0.0%
for Ashby, Lever, Workable, HiBob and `wix`. Against a 4.9% corpus rate,
nothing is near the 2× flag. **That is the measurement that says the Comeet
location bug is genuinely gone** — before the 2026-08-19 fix, that column is
what would have been several times the corpus rate.

**One real defect, and the duplicate-id check is the only thing that sees
it: `neogames`.** Its state holds `last_count: 2` against a single stored job
keyed `"Regular"` — the Workday `bulletFields.0` mapping described above. The
profile's own import note records **"3 postings on the board, 3
Israel-relevant, 2 of them in a target job family"**; what survives in state is
one `Bookkeeper`, which the role filter correctly blocks. So the collision is
not hiding filler — it is hiding both of that board's on-family postings, and
will keep hiding every future one, because the diff runs on `Job.id` and that
id never changes. The fix needs a live read of the Aristocrat tenant to see
which field actually holds its requisition id; it is a per-company
`api.fields.id` override, not a platform change (the other 10 Workday companies
return `R29093`, `JR101044`, `R-093278` and friends, all correct).

**Three companies carry `consecutive_failures > 0`**, all consistent with
ordinary churn rather than breakage: `pontera` at 5 (one posting, gate holding,
one run short of `TOTAL_ZERO_ACCEPT_AFTER`), `wix` and `speak` at 1 each.

**The churn proxy reports "not applicable yet", deliberately.** 356 of 368
companies were seeded within the last 7 days. Of the 128 seeded on 2026-08-13,
63 (49%) had detected a new posting 6.9 days later — so a 7-day window would
put half the corpus on the watchlist and discriminate nothing. The window is
14 days and the report says how many companies are too young rather than
printing a reassuring `0`.

**Filter funnel, lifetime:** 43.3% of the postings that reached the detail
layer got an explicit number of years (5 passed, 66 rejected), and **93 were
delivered fail-open with no number found** (77 plain, 16 with seniority
signals). Only one company is *structurally* undeterminable — `wix`, 22
postings, no `detail_fetch` — so that pile is boards that simply do not state
a number, not a parser that cannot reach them.

**Postings per company** are heavily skewed: max 131, median 5. 12 companies at
0, 169 at 1–4, 162 at 5–19, 25 at 20+.

### The 2026-08-19 expansion: discovery, inverted

`_onboarding/EXPANSION_STRATEGY.md` is the full plan. Its core finding is that
discovery was running in the wrong direction — `company name → guess a slug →
probe 7 platforms → prove identity` cost 288,000 requests for 88 companies and
put a third of its raw hits on the wrong company. **Enumerating ATS tenants
first and asking which are Israeli** removes the wrong-company failure mode
entirely, because the tenant id *is* the identifier the fetcher needs.

Two sources, both free, both now imported:

- **Common Crawl's URL index** → 270 `comeet.com/jobs/{slug}/{uid}` pairs across
  four crawls, 224 unprofiled. `_onboarding/gate_comeet_candidates.py` probes
  and gates them; **94 passed**, carrying 536 on-family postings of which 532
  are physically in Israel.
- **Workable's own Israel feed** → 38 companies in 8 requests, **16 passed**
  the gates, carrying 49 Israel-relevant postings.

**It only pays on an Israel-dense platform.** Sampled the same day: Comeet
(an Israeli vendor) yields **40%** boards with a physical Israeli posting;
Greenhouse (global) yields **1.0%** of 4,295 tenants, against 82 already
profiled. A blanket sweep of a global ATS is recorded in the plan as *rejected
on measurement*.

**A company-level admission gate was added, and it is not a relevance change.**
9 Comeet and several Workable candidates passed the on-family test with no role
in Israel at all — US employers whose `location.country` is `US` and whose label
or city happens to read `Remote`. `relevance.py` keeps a bare `Remote` on
purpose and still does; what it cannot do is judge a *company*. A company with
no physical Israeli role in a target family is not an Israeli employer, and
importing it buys eight fetches a day forever to deliver roles nobody here can
take. A company *with* an Israeli presence still gets the fail-open per-posting
rule in full, qualified remote included.

### The 2026-08-19 maintenance pass: a location field that was never a location

Triggered by two repeating maintenance alerts. Both turned out to be the gate
working correctly on one company and reporting nothing useful; auditing *why*
found a much larger silent loss underneath.

**`location.name` is a label, not a place.** Comeet is 108 of the 256
companies, and its platform profile mapped a posting's location to
`location.name` alone. That field is free text the company types itself.
Audited across all 108 live boards it held:

| What was actually in `location.name` | Company |
|---|---|
| `www.final.co.il` — a website | Final |
| `careers` — a page name | Imagen |
| `GK8 by Galaxy` — an office nickname | GK8 |
| `ActiveFence HQ` | ActiveFence |
| `Tozeret Haaretz 3` — a street address | DriveNets |
| `EMEA` — a region | Lumenis |
| `Idan Hanegev` — an industrial estate | SodaStream |
| `Herzeliya` — a **misspelt** city | BIRD Aerosystems |

Every one of those postings carried `location.country == "IL"`. **47
Israel-relevant postings at 9 companies were being dropped**, and four of them —
`bird_aerosystems`, `final`, `imagen`, `gk8` — had therefore **never delivered a
single alert** in the project's history. Nothing could have caught this: their
count was a steady, plausible `0`, so the health gate had nothing to compare
against, and `zero_is_plausible` was true because it was true on the day they
were imported.

The fix reads all three fields, each for what it is good for:

- **`location.country`** is a picker value, so it decides Israel outright — and
  is **additive only**. A non-Israeli code rejects nothing: some boards leave it
  blank on genuinely Israeli roles, and a req can be attached to a foreign
  office while the role is open here.
- **`location.name` + `location.city`** are joined for the text check. That
  direction matters too: the label alone read `Remote` as open-to-anywhere,
  while `Remote` **+** `New York` lets the existing qualified-remote rule see
  the foreign metro. **11 foreign remote roles are now correctly dropped**,
  9 of them at one company.
- The **displayed** location picks between them: the label wins when it carries
  something the bare city cannot (`Ramat Gan, Israel (Hybrid)`), otherwise the
  city does. 50 alert lines improve — `careers` → `Giv'atayim`.

Net: **+38 Israel-relevant postings**, no health gate tripped anywhere.

An ISO code cannot simply go in `ISRAEL_KEYWORDS`: matching there is whole-word
on a padded string, and `il` is two letters that appear as standalone tokens in
real location text. Reading it from a field *declared* to hold a country code is
a different operation, and that is what makes it safe — see
`relevance.is_israel_country_code`.

**Two smaller bugs, found while verifying the above:**

- **`/list` reported 255 of 256 companies as paused.** It read `enabled`
  straight off each profile file, which is correct only for a standalone
  profile — a platform-backed company record *inherits* that field from
  `_platforms/<platform>.json`, so it read as `None` for every one of them.
  All 256 were being fetched perfectly well the entire time. It now reads the
  resolved profile, so the command cannot disagree with the run again. It also
  now surfaces profiles that failed to load (previously one malformed file
  raised out of `json.loads` and the user simply got no reply), and truncates
  before the 4096-character limit rather than 400-ing once the board grows.
- **The fetch deadline discarded work it had already paid for.** Breaking out
  of the result loop stops *consuming* results, not producing them — the pools'
  shutdown still waits for everything in flight. Those companies were reported
  as "not fetched" and re-fetched from scratch next run. They are now harvested.

Dead code removed: `Job.to_dict`/`from_dict` (never called, and their docstring
claimed to be the state serializer — a future change to the state format would
have been made there, correctly, and had no effect at all) and
`RunStats.total`.

### The 2026-08-19 pass: Workday, SmartRecruiters, and a duplicate that had shipped

24 more companies, closing every gap the 2026-08-18 import left open except
the two that were deliberately declined.

**A duplicate was found and removed.** `gong.json` (from the original 145) and
`gong_io.json` (from the 2026-08-18 import) both pointed at Greenhouse board
`gongio` — the seed list carries the same company under two names. Both were
live on `main`, so Gong's board was being monitored twice: every Israeli posting
diffed, stored and alerted **twice**, with both companies looking perfectly
healthy the whole time. `gong_io` and its state file are gone, and
`import_companies.py` now has an **endpoint-collision check** that refuses to
write anything when two different names resolve to one board. It is checked
against companies already on disk, not just within a batch, which is what would
have caught this.

**Workday** (9 companies) needed a fetcher, a platform profile, and a new
`detail_fetch` method:

- It is the only **POST** endpoint in the project, and the only one that filters
  **server-side**. That is not an optimisation: Workday pages at 20 postings per
  request, so CrowdStrike's 449-posting board would cost 23 requests per company
  per run. Its `locationCountry` facet returns the 13 Israeli ones in **one**.
  The facet id is a per-tenant GUID, resolved once at import and baked in — the
  same treatment as the Comeet token, for the same reason.
- Its listing carries **no description at all**, and its detail endpoint returns
  JSON rather than markup, so neither `inline` nor `html` could reach it. Hence
  **`detail_fetch.method: "json"`**, new in `detail.py` — distinct from
  `embedded_json`, which anchors on a `VAR = {...}` assignment inside a page and
  has nothing to anchor on here. Verified live: 8,890-character descriptions,
  and `read_experience` parsing real numbers out of them.
- **Two companies came back from the dead because of it.** `digital_turbine` and
  `neogames` were written off in Phase 1 for exactly one reason — they had moved
  to Workday and Workday had no handler. `tests/test_platform_profiles.py`
  records the recovery.

**SmartRecruiters** (13 companies) needed only a platform profile;
`fetch_smartrecruiters` had existed since before the platform mechanism and had
never been run against a live board by anything here. Two things were corrected
while verifying it: it now reads `location.fullLocation` in preference to
`city + country`, because the latter renders as `"Tel Aviv-Yafo, il"` and a
posting carrying only the country would read as bare `il` (which is also
Illinois, and correctly rejected); and its detail returns `jobAd.sections` as a
**mapping** rather than a list, so `_extract_from_json` grew a dict branch that
keeps `Qualifications` a real heading.

**All 14 previously-`unverifiable` candidates were resolved, and none needed a
human after all.** Two identity checks were missing rather than impossible:

- SmartRecruiters publishes the company name on **every posting**
  (`posting.company.name`) — it just has no company-name *endpoint*, which is
  where `board_name()` had looked. That verified 12 of the 14 outright.
- An un-branded Ashby board reports its title as the bare word `"Jobs"`, so
  there was no name to compare. `company_named_in_postings()` asks the board's
  own text instead: **Lemonade names itself in 34 of 34 postings**, Simply in 4
  of 5. That is stronger evidence than a title, not weaker.

**Two candidates were dropped, both recorded in `DELIBERATE_DROPS`:**

| Dropped | Why |
|---|---|
| Paradox | Its careers page links to **Workday Inc's own careers site** (341 postings of Workday's hiring), not its own board. The fingerprint route trusts an id because the company published it — and here the company published its vendor's. |
| Flow Security | Resolves to CrowdStrike's board; CrowdStrike acquired them. Caught by the new endpoint-collision check, not by eye. |

**Still deliberately not implemented**: Workable (1 company) and Recruitee (2),
worth **4 on-family postings between them** — not enough to justify two more
handlers to keep working. The candidates are recorded so the decision is
recoverable.

**Datadog's health floor was lowered from 4 to 0.** It had been firing on
consecutive scheduled runs. Datadog genuinely shrank — 16 Israel-relevant
postings at import, 3 now and stable at 3 — so this was a stale floor, not a
broken fetch. Per the importer's own `FLOOR_MIN_COUNT` rule a board under 12
postings gets no absolute floor at all.

### The 2026-08-18 import: 88 companies from the discovery sweep

`_onboarding/discover_ats.py discover` was run over **all 7,801 unprofiled rows**
of `israeli_companies_seed.csv` — 5 hours, ~288,000 requests, one HTTP 429 in
total. It found **342 reachable boards (4.4%)**, of which **117 have at least one
Israel-relevant posting in a target job family**; the other 225 are structurally
dead (175 have open postings but none in Israel, 39 have empty boards, 11 are
Israeli but entirely off-family) and were not imported.

Of the 117, **88 were imported** — those on a platform that already has both a
`_platforms/` profile and a fetcher, so each is one JSON file and zero code. The
remaining 29 are deferred and listed below.

- **Yield is heavily size-dependent**, and size is not the proxy it looks like.
  Per 100 companies probed, on-family postings found: `l` **86**, `xl` **54**,
  `m` **15**, `s` **4**, `xs` **0.7**. The `xs` bucket cost 4,138 probes for 29
  postings — worth running once to establish that, not worth running again.
- **The seed CSV is now exhausted.** Growing past 233 is a sourcing problem, not
  a scraping one: another pass over the same file cannot help.
- The new companies are the same calibre as the existing ones — they add **391
  on-family postings across 88 companies**, against 856 across the original 145.
- **A caveat on the sweep's own numbers.** `discover` predicted +606 on-family
  and the real figure after import is +391. The probe's Israel test is looser
  than the fetcher's: `probe_greenhouse` joins `location.name` and `offices[]`
  into one string, while the fetcher consults `offices[]` only when
  `location.name` carries no place (the defect fixed on 2026-08-18, see below).
  So sweep counts over-report Greenhouse boards and should be read as a ranking
  signal, not as a forecast.

**29 candidates were found but NOT imported**, all for stated reasons:

| Reason | Count | Notes |
|---|---:|---|
| No fetcher for the platform | 11 | Workday — the biggest gap, 69 on-family postings incl. Palo Alto Networks, CrowdStrike Israel R&D, MKS Instruments |
| Identity `unverifiable` | 14 | the platform publishes no company name, so nothing proved the board is theirs. **Lemonade** is the significant one (24 on-family, Ashby); the other 13 are small SmartRecruiters boards worth 1–5 each |
| No fetcher for the platform | 3 | Recruitee ×2, Workable ×1 — 4 on-family postings between them, not worth an adapter |
| No `_platforms/` profile | 1 | SmartRecruiters — `fetch_smartrecruiters` exists in `api.py` but no platform profile does |

**All 88 are seeded**, in four batches of 25 via `--seed --limit 25`, recording
600 postings as already-known. A follow-up `--seed` reports no gap, and the
existing 145 companies' state was not touched — their `first_seen` history is
intact.

139 of these were bulk-imported by `_onboarding/import_companies.py` from a
152-row shortlist that was **live-verified first** (see
`_onboarding/verify_report.md`): 10 identifiers were dead and skipped, and
BioCatch's second, abandoned board was dropped by an explicit decision. The
importer is idempotent and re-runnable.

**All 145 are seeded.** The first 142 in six batches of 25 via
`--seed --limit 25`; the last three when they were added. A simulated run
afterwards reported **0 seed gaps, 0 fetch failures, 0 health-gate trips, and
2 new jobs** (ordinary churn).

**The 10 dead identifiers from the shortlist were re-resolved** — 3 recovered,
7 deliberately left out. Full findings in
`_onboarding/dead_rows_reresolution.md`:

- **Viz.ai** → Ashby, slug `Viz.ai` (capital V, literal dot — no lowercase
  guess would have found it). Listed as *Greenhouse* in the shortlist.
- **Insightec** → Comeet uid `4A.004`. Also listed as Greenhouse. So for two of
  the three, the shortlist's *platform* was wrong, not just the identifier.
- **HiBob** → its own careers product, 17 Israel-relevant roles. Needed a new
  handler; only a browser found it, because the page source still carries
  leftover Comeet CSS class names that read as a false positive.
- The other 7 moved to Workday (Digital Turbine, NeoGames-via-Aristocrat),
  RippleHire (CyberProof) or BambooHR (Cyberbit) — none implemented here — or
  self-host with almost nothing open (Deep Instinct 0 Israeli roles, MASSIVit
  1 non-R&D, REE 1).

This also corrected a **wrong claim in the Phase 1 report**: the 82,866-byte
Comeet "shell" page was cited as proof of a closed account, but a known-good
uid with a *wrong slug* returns the same page. The rows were still correctly
excluded, but the stated evidence was stronger than it was.

**⚠️ The scheduled workflow has not been turned on for this set.** The cron in
`check.yml` dates from the 3-company era and only fires from the default
branch, so **merging this branch is what makes it live.**

**A second `offices[]` defect was fixed on 2026-08-18.** The fetcher treated
`offices[]` as an OR against `location.name`, so any posting on a board whose
regional office list happens to include Tel Aviv was kept regardless of where
the role actually is. Datadog attaches
`[Bordeaux, Lisbon, Lyon, Madrid, ..., Tel Aviv]` to roles located in Paris and
Madrid: 13 of them leaked, 21 across the corpus. `offices[]` is now consulted
**only when `location.name` carries no place** (empty, `Multiple Locations`),
which is what the platform profile always said it was for.

**An earlier relevance-filter leak was found and fixed while verifying the seed.**
Greenhouse publishes a separate `offices[]` array whose entries the fetcher
checks individually, and office names are bare sub-national remote regions with
no country token — `Remote - Colorado`, `Remote - Texas`. Checked alone those
hit the remote keyword, matched no foreign marker, and were kept as qualified
remote: exactly the `Remote-US` case `relevance.py` says it excludes. 31
distinct office strings were leaking, 68 jobs at Datadog alone. All 50 US
states and the Canadian provinces are now markers, and the 5 companies whose
counts changed were re-seeded. Invisible at 3 companies because neither Lever
nor the Wix page produces that shape of string.

- **14 companies carry `zero_is_plausible: true`** because a live check found
  their board reachable and non-empty but with no Israel-relevant postings.
  Without that flag each would fire a false maintenance alert on its first run.
- `mobileye` - API profile (Lever), **live-verified** on 2026-08-11, 2026-08-12
  and 2026-08-13: 117-122 Israel-relevant postings (`expected_min_jobs: 20`,
  `zero_is_plausible: false`). State is seeded (`state/seen/`), no seed gap.
  Migrated to a thin record on 2026-08-13; its hand-chosen health numbers and
  its EU API host are preserved as per-company overrides.
- `wiz` - API profile (Greenhouse), **live-verified** on 2026-08-12 (the
  earlier profile note claiming the endpoint was unreachable was stale - this
  environment's egress was blocked on 2026-08-11 and is open now). The board
  has exactly 2 open jobs company-wide, both outside Israel, so it returns 0
  Israel-relevant postings and `zero_is_plausible: true` remains correct.
  State is seeded, no seed gap.
- `wix` - `playwright` profile (no known ATS; the careers page is built on
  Wix's own platform), **live-verified** on 2026-08-11 two ways: a DOM/network
  inspection in the browser, and a real `fetch()` run returning 15 Tel Aviv
  postings (`expected_min_jobs: 6`, `zero_is_plausible: false`). The Israel
  filter runs `post_fetch` over the full list rather than the site's location
  picker, which breaks when filtering two cities at once - see
  `israel_filter._note` in the profile. Re-verified on 2026-08-12: selectors
  intact, 16 then 17 Israel-relevant postings an hour apart (ordinary churn,
  not drift - the profile was not rebuilt). **Seed gap closed on 2026-08-12**:
  `state/seen/wix.json` holds 17 ids. Seeded wix alone rather than via a full
  `run.py --seed`, so mobileye and wiz kept their existing state instead of
  having every `first_seen` reset to the seed timestamp.
  - **Fixed on 2026-08-12, found while sizing the fetch pools:** a first run
    returned **0 jobs without raising**. Not a dead selector - the
    `comp-*` ids are all still present. The cards on this page land 4-9s
    after `load` fires, and `_fetch_url_pages` gave *every* page the same
    flat 10s selector budget while treating expiry as "no more pages". A
    merely slow first page therefore returned an empty list that is
    indistinguishable from "no open roles", and the health gate then reports
    it as a broken selector. Page 1 now gets its own budget (30s, profile-
    overridable via `pagination.first_page_timeout_ms`), one retry, and then
    raises `ListingNeverRendered` instead of returning nothing. This is a
    prerequisite for concurrency, not a side quest: under 3 concurrent
    browsers the old code returned 0 jobs *every* time.
  - **Fixed on 2026-12-23: zero jobs again, by another route.** The page now
    shows 5 placeholder cards ("Loading Location") for 7-10s, then 5 real
    ones, then the full list. The placeholders satisfied the selector wait and
    were dropped as non-Israeli, so wix read as 0 jobs and the health gate
    eventually accepted it. `playwright.loading_text` names the placeholder;
    the fetcher waits until cards hold real data and the list has stopped
    changing, and raises if that never happens. A few wix postings show the
    placeholder permanently; those are logged and treated as outside Israel.

**Workday is checked from a PC, not from GitHub (2026-12-23).** From 2026-11-14
about 10 of the 11 Workday companies got a 429 on every GitHub run. Pacing the
requests (`src/throttle.py`) did not help there: one tenant was refused four
times in a row across 105 seconds of waiting, while a home connection loads all
11. So `check.yml` skips them (`JOB_ALERT_SKIP_PLATFORMS`) and a scheduled task
on the user's PC runs `local/workday_check.py` every 3 hours while the PC is on.

- Set up, or change the Telegram token: run `local/setup.ps1` in PowerShell.
- It lives in `job-alert-workday` in the user's home folder, with its own clone
  and `log.txt`. The token is stored encrypted for that Windows user.
- It commits only Workday files under `state/seen/`, so it cannot conflict with
  GitHub's runs. If the PC is off for long, the weekly health report shows those
  companies as stale.

### Experience filter status

**Determination rate across the whole live corpus, measured 2026-08-23: 63%,
up from 54%.** That number is the one that matters for noise: an undetermined
reading is a PASS, so every point of it is a posting delivered with a ⚠️ tag
that nobody can act on. Measured over the 943 postings that reach the parser
with a description, the two fixes below turned 86 of them from "no stated
requirement" into a number, with **zero** postings moving the other way — and
the delivered pile fell from 464 to 382.

Both were measured, not guessed, and both were failures of *classification*
rather than of the number regexes:

- **A bullet that opens with its duration is now its own anchor.** Every
  number normally has to sit near the word "experience", which is what stops
  "15+ years since starting the company" reading as a requirement. But 46
  postings said `5+ years in ML roles`, `4+ years as a Full stack Web
  Developer`, `3+ years building server-side applications` — a correctly
  identified mandatory bullet, a plainly stated number, and no keyword
  anywhere in the sentence. What separates those from the marketing case is
  **position**: a requirement bullet opens with its duration, prose buries it.
  So the anchor is granted only at the start of a block, after at most one
  qualifier, and only in a block already classified mandatory.
- **A heading can now say "optional" as well as "required".** The heading
  heuristic promoted anything under a header matching `experience` — which
  includes **"Preferred Experience"**, so a whole nice-to-have section was
  read as hard requirements and its years disqualified postings. Optional
  headings are checked first now, and that change can only ever *add*
  postings. The requirement-heading list also grew by nine entries, each one
  taken off a live block that stated a number and was left `unknown`
  ("What You'll Bring", "We expect you to have", "Must:", …). `about you`
  is spelled with the word boundary on purpose: every posting has an
  "About <company>" section, and promoting that would make the company's own
  history a hiring requirement.

- **`mobileye` and `wiz` are on `schema_version: 3`** with `detail_fetch`
  **live-verified on 2026-08-12**, both `method: inline` (zero extra
  requests):
  - `mobileye` → `inline_field: lists`. Lever's listing already contains the
    entire description, so `method: html` is unnecessary. The field was
    chosen by testing each candidate against the real parser over 25 live
    postings: `description`/`descriptionBody` hold only the intro paragraph
    and yielded a number on 0 of 25, while `lists` yielded one on 18.
  - `wiz` → `inline_field: content` with `content_is_html: true` (the field
    arrives as HTML **and** HTML-escaped - verified live). This is the only
    viable path there: a Greenhouse posting page serves only the application
    form.
- **Live result on Mobileye:** of 122 Israel-relevant postings, 5 pass the
  filter (95% suppressed) - 63 rejected by title, 54 on an explicitly stated
  number of years. The determination rate is **91%**, against the ~30% US
  baseline the design was planned around: Israeli tech postings state a
  number far more often than the US average.
- Note: no Mobileye posting requires one year or less (the lowest found is
  two years, in 6 postings), which is why `passed_with_number` is 0.
  `/minexp 2` would open up those 6.
- **Comeet (105 companies) uses `detail_fetch.method: inline`** — changed
  2026-08-18, from the `embedded_json` page scrape added 2026-08-13. The
  listing endpoint *does* serve every description; it just needs
  `&details=true`, which `api.extra_params` now adds. Verified live against
  all 105 boards: 105/105 returned a populated `details` array, the same
  `{name, value}` section shape the page scrape was reaching.
  The scrape worked but cost **one GET and ~1.06s per new posting** against the
  run-wide cap of 40; this costs **zero extra requests** and is uncapped, for
  57 KB → 244 KB on the one listing call. That is the change that unblocks
  scaling the company count: a single company reworking its board used to spend
  the entire run's detail allowance, leaving every later posting `undetermined`
  and delivered untriaged.
- **`wix` is still `schema_version: 2` with no `detail_fetch`**, so the
  filter only works at the title level there and everything else is sent with
  `⚠️`. That is correct fail-open behaviour, not a bug. Determining how to
  reach a posting's description there needs a `career-site-profiler` session
  (the listing is `playwright`, and the posting page itself has not been
  examined).
