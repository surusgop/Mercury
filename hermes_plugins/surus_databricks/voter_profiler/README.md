# voter-profiler

Public-data research tool for voter-file records and public figures, with a
partisanship score and a markdown dossier.

## Modes — read this first

| Mode | Who it's for | What it does |
|---|---|---|
| `private` (default) | People who have **not** entered public life — e.g. entries in a purchased voter file | Voter-file fields, household/address linkage (`household.py`), partisanship score. FEC/GDELT/web are opt-in via `--enrich` / `--web-search` |
| `public` | **Public figures only** — officeholders, candidates, journalists, executives who have entered public life | Everything above plus Wikidata facts/handles, Wikipedia lede, platform footprint, press, scholar, video, images |

Private mode deliberately omits platform-account unmasking and personal-records
lookups (marriage, divorce, property, court). Those turn analytics into dossier
building on non-consenting citizens, so they are not implemented. If you need
that depth, the subject needs to be a public figure — or work at the aggregate
level (precinct/district), which needs no individual records at all.

## Usage

```bash
python profiler.py input.csv --mode public --depth deep --report
python profiler.py input.csv --mode private --report            # voter file + household only
python profiler.py input.csv --mode private --enrich --report   # + FEC/GDELT lookups
python profiler.py input.csv --mode public --extra-terms obituary "city council"
```

### Household linkage (private mode)
`household.py` groups records by normalized address and lists co-residents with
their age, gender, party, and registration date. It answers "who else is at this
address, and does a record there look like the same person under another surname?"
— using only the voter file you already license.

It does **not** infer maiden names, and a different surname at the same address is
not evidence of a name change: roommates, adult children, and recent movers are
indistinguishable to address linkage. Every dossier says so.

Accepts both L2 layouts (vertical field/value, and wide header+rows). Writes
`<voter_id>.json`, optional `<voter_id>.md` dossier, and `summary.csv`.

Flags: `--depth quick|standard|deep`, `--no-web`, `--max-searches N` (credit cap),
`--delay`, `--out`.

## Data sources

| Source | Depth | Key |
|---|---|---|
| **GDELT DOC 2.1** | Article list across 3 disambiguating query variants, deduped by URL; outlet/country diversity; date span; 5-year volume sparkline; tone distribution; headline co-occurrence | none |
| **SerpApi** | Google web (paginated), Google News, Scholar, YouTube, Images, plus per-platform `site:` sweeps (LinkedIn, Facebook, Instagram, X, TikTok, GitHub, Reddit, YouTube) in public mode | `SERPAPI_KEY` in `.env` |
| **FEC** | Individual contribution history: amounts, recipient committees, party, employers, occupations | `FEC_API_KEY` (free, api.data.gov/signup) |
| **Wikidata + Wikipedia** | Offices held, party, birth date/place, education, employer, official handles, lede summary | none |

### Caching and rate limits
- Every SerpApi response is cached under `.cache/serpapi/` and every GDELT
  response under `.cache/gdelt/`. Reruns cost nothing.
- SerpApi is metered: the tool checks `/account` at startup, prints remaining
  credits, and refuses to exceed `--max-searches` (default 60).
- GDELT throttles by IP (HTTP 429). The client self-throttles to one call per 6 s
  and retries with backoff; a burst of unthrottled calls will otherwise get you
  stuck in a 429 loop for minutes.

## Partisanship score

Weighted blend in `score.py`, −1.0 (strong D) … +1.0 (strong R):

- **Party registration** — weight 6 (voter file; often modeled, not self-reported)
- **FEC donation direction** — weight 5–8, growing with record count (revealed behavior)
- **Household party composition** — weight 2 (weak context)

Output includes a `confidence` derived from how many independent signals fired.

## Compliance

- Governed by your L2 license and state voter-file law.
- Not an FCRA consumer report — no employment, credit, tenancy, or insurance use.
- Name+city matching collides on common names; the dossier carries explicit
  caveats whenever confidence is low, no structured record matched, or news
  count is zero.

## Layout

```
parsers.py     L2 CSV -> normalized person dict
fec.py         FEC individual contributions (retry/backoff)
gdelt.py       GDELT deep footprint + cache/throttle
serpapi.py     SerpApi multi-engine client, cache, budget
queryplan.py   per-mode query plans + credit estimate
records.py     Wikidata/Wikipedia structured facts
score.py       partisanship scoring
report.py      markdown dossier renderer
household.py   address-level household linkage (private mode)
screening.py   name-only list screening: verdicts + evidence
screen.py      CLI for screening a roster (budgeted)
report_screen.py  coverage report from screening output
tavily.py      Tavily client: page content for verification + partisan text
partisan.py    anchored partisan-signal extraction and scoring
ballotpedia.py Ballotpedia party tags (row-parsed, profile-page authoritative)
party_lookup.py Wikidata/Wikipedia party lookup (free, rate-limited)
rescore.py     re-score saved evidence without new API calls
profiler.py    CLI orchestration
```

## Partisan leaning

`partisan.py` infers leaning for officials in nonpartisan local offices. Signals are
**anchored to the name** — a party word elsewhere in the sentence is ignored, because
"Chisholm is running as a Democrat against … Cullen" must not score Cullen.

| Signal | Weight | Example |
|---|---|---|
| Explicit label | 6 | `Name (Democratic)`, `Name, a Democrat`, `Democratic Supervisor Name` |
| Endorsement | 5 | `Name has been endorsed by the Democratic Party of Wisconsin` |
| FEC donations | 5–8 | `$2,700 to DEM committees / $0 to REP` |
| Organization | 2 | AFL-CIO, Sierra Club (left) / MacIver, WRI (right) |
| Rhetoric | 2 | `a progressive`, `a conservative` |

Score −1.0 (D) … +1.0 (R), with confidence scaled by total weight and every signal
carrying the sentence it came from. **A blank score means no evidence, not moderate.**

Snippets are too short to score well — 4 of 149 filers had a usable signal from
SerpApi snippets alone. `--tavily` fetches full page content so labels, endorsements,
and donation mentions inside article bodies become visible.

```bash
python screen.py filers.csv --out run2 --tavily --fec --budget 400
python screen.py filers.csv --out sei_run --only-verdicts ambiguous,no_signal --tavily --budget 40
```

`--only-verdicts` re-attacks just the rows that failed, so credit goes where matching
actually failed. `--fec` adds donation history (needs a free `FEC_API_KEY`).


For lists with no address (board members, SEI filers, appointees):

```bash
python screen.py filers.csv --out sei_run --budget 200 --delay 0.3
python report_screen.py sei_run
```

One SerpApi query per person (`"First Last" "County"`), escalated to a role-keyword
query only when the first is inconclusive (~1.2 credits/person). Verdicts:
`confirmed_official` / `likely` / `ambiguous` / `no_signal`. A hit only counts when
the page text contains the surname plus first name or initial — a `.gov` page that
merely mentions the job title is not evidence.

Budget math: the free tier is 250 searches/month, so a 700-name roster needs the
paid tier (~900 credits) to cover fully. Runs stop at `--budget` and report coverage.
