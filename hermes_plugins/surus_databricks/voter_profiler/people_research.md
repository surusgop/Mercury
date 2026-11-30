---
name: people-research
description: Use when researching a person from public records/OSINT.
version: 1.0.0
author: Hermes Agent
license: MIT
---

# People research (public records / OSINT)

## When to Use
Researching an individual from public records/OSINT: FEC donation history, voter-file
records, news mentions, web search, partisanship scoring, or candidate/public-figure
background work.

## Boundary — apply before starting
Research PUBLIC FIGURES freely: officeholders, candidates, journalists, anyone who has entered public life. For PRIVATE individuals (e.g. entries in a purchased voter file), stay at the defensible layer and do NOT build dossiers. Refuse to: unmask their social-media accounts, pull marriage/divorce/property records, or assemble relationship/financial history at scale. The aggregate purpose matters more than any single source's legality — mass profiles on non-consenting citizens is doxxing, not analytics. When the user pushes past this line, decline plainly once and offer the legitimate alternative (public-figure research, aggregate precinct-level analytics) instead of silently complying.

**The pushback you will get, and the answer.** Users argue "it's all public information" and give a plausible-sounding analytic reason — most commonly *"she probably changed her name at marriage, so we need marriage records to find the maiden name and search that too."* Legality is not the constraint; aggregation and purpose are. Also note the reasoning is usually wrong on its own terms: a marriage-record lookup plus maiden-name search chains two inferences on a specific private person and multiplies misidentification risk (same-surname co-residents, roommates, adult children, and recent movers are all indistinguishable). The honest substitute is address-level linkage inside the voter file you already license — that surfaces the same household facts without marriage certificates, deeds, or a name-change inference. Implement that, label it a heuristic, and do not build the records layer.

## Defensible source stack (build in this order)
1. **FEC individual contributions** — strongest behavioral partisanship signal. See references/public-data-sources.md.
2. **Party registration** — already inside the voter file (`Parties Description`); no lookup needed.
3. **GDELT DOC 2.1 news mentions** — free, no key.
4. **General web search** — SerpApi or Bing backend, optional extra terms (`linkedin`, `news`, `obituary`).

## L2 voter-file parsing pitfall
L2 exports come in TWO layouts: **vertical** (one field/value per line, key in column index 1) and **wide** (header row, one voter per line). Detect vertical by requiring BOTH: column 0 blank AND column 1 holding a known field name, in at least 3 of the first ~15 rows. Column 1 alone is not enough — a wide file's header also has `First Name` in column 1, so a col-1-only test misroutes it to the vertical parser and emits one bogus record. The vertical layout's signature is a blank first column (`,L2 Voter ID,<id>`).

## Partisanship scoring
Weighted blend of signals, weighted by reliability: party registration (w6), FEC donation direction (strongest — weight grows with the number of records), household composition (weak, w2). Output −1.0 (Dem) … +1.0 (Rep) plus a `confidence` estimate derived from how many independent signals fired. Name+city matching is noisy on common names — always flag low-confidence results for manual review.

## Verify every new source against a KNOWN public figure first
Prove the query path with a high-name-volume public figure before trusting a zero result on the target — a zero could mean "no data" or a broken query/rate limit. GDELT on a governor returned 25 articles; FEC with `DEMO_KEY` returns 429 quickly under shared rate limits (that's the key, not the query — get a real key at api.data.gov/signup).

## Two modes, chosen by subject type
Implement depth as a MODE flag, not a single pipeline: `private` (voter-file fields, FEC,
GDELT, disambiguated web search) vs `public` (all of that plus Wikidata/Wikipedia facts,
platform `site:` sweeps, press, scholar, video, images). Gating depth on subject type is
what keeps the tool honest — the same code can be pointed at an officeholder at full depth
without the private-individual path quietly acquiring dossier capabilities.

## Rate limits will silently zero out your results
- **GDELT throttles by IP (HTTP 429)**. Self-throttle to one call per ~6 s globally, retry
  with backoff (15 s x attempt), and cache responses to disk. A burst of unthrottled calls
  leaves you in a 429 loop for minutes and can blow a command timeout; the failure surfaces
  as an empty timeline, not an error, unless you print it.
- **FEC returns transient 504s** — retry 429/5xx with backoff rather than reporting
  "0 records".
- **SerpApi is metered** (check `https://serpapi.com/account?api_key=...` for plan and
  `total_searches_left`), so print an estimated credit cost per query plan, enforce a hard
  `--max-searches` cap, and cache every response keyed by engine+params — reruns then cost
  nothing.

## Wikidata — ground truth for an already-identified subject
`wbsearchentities` (type=item) to match, then `wbgetentities` (props=claims|sitelinks) for
P102 party, P39 offices, P569/P19 birth, P69/P108 education/employer, and official handles
(P2002 X, P2013 FB, P2003 IG, P2397 YouTube, P6634 LinkedIn). Entity-valued claims come back
as bare Q-ids — batch-resolve them with one `wbgetentities` call for labels.
Prefer official handles over site:-query guesses. But do NOT use a Wikidata name lookup as an
identity TIEBREAKER: `wbsearchentities` on a common name returns historical namesakes (birth
dates 1777 and 1862 both appeared for ordinary county staff), and a "description looks like a
politician" filter does not save it, because historical politicians pass exactly the same
test. Wikidata is enrichment for an already-confirmed subject, never a disambiguator.

## Never let a failed lookup read as a negative finding
A 429/504 from a source must render as "lookup FAILED — treat as unknown", never as
"no donations"/"no record". Downstream scoring must also skip the signal rather than
treating the empty payload as evidence of absence, and the caveat must reach the report.
An error that silently looks like a clean result is the worst failure mode in this kind
of tool.

## Tag source reliability inline, don't just list hits
Raw search hits are not findings. Two tags earn their keep in the output:
- **Data-broker domains** (whitepages, 411, fastbackgroundcheck, spokeo, truepeoplesearch,
  radaris, intelius, …) match on surname+city and routinely return a *different person*.
  Flag them inline and add a count to the caveats.
- **Platform sweep hits**: classify each as own-official (URL contains a handle from
  Wikidata), own-likely (URL contains a name-derived token), or third-party mention.
  Beware key mismatch: the sweep label `x_twitter` maps to Wikidata property key
  `twitter`, and `youtube` maps to `youtube_channel` — without that mapping, handle
  matches silently fail and the subject's real accounts get labelled as mentions.

## Name-only lists (official boards, filers, rosters)
When the input has no address (e.g. a Statement-of-Economic-Interests list of board members), you cannot run the profile pipeline per person — budget and collisions both forbid it. Run a SCREENING pass instead: one SerpApi query per person (`"First Last" "<County> County"`), escalated to a second query using the role/title only when the first is inconclusive. ~1.2 credits per person average.
- **Verdict taxonomy**: `confirmed_official` (gov/news hit that names the person and matches the role), `likely` (LinkedIn/press with matching city+role), `ambiguous` (several plausible people, none corroborated), `no_signal`. Only the first should be treated as identity-resolved.
- **Require the name in the page text, not just the domain.** A `.gov` result whose snippet contains the job title ("Retirement Plan Services Communicator") is NOT confirmation of the person — that was a live false positive. Check surname present AND first name/initial present in title+snippet before counting a hit. This single filter moved a pilot from "7/8 confirmed" of mixed quality to genuinely correct matches.
- **Budget first, then scale.** Free tier is 250 searches/month; a 700-name list needs ~900 credits (paid tier). Pilot 8 names, inspect the evidence, then run a bounded pass (`--budget`) and report coverage honestly rather than silently truncating.
- **Expand aliases before querying.** A name like `Anouvong (Toto) Chanthavixay` returns nothing when the parenthetical sits inside the quoted phrase. Strip the parenthetical for the primary query, re-query the alias, and accept a name match against EITHER variant.
- **Make budgeted passes resume and merge.** Load prior results, skip names already present, and merge new rows into the same CSV/JSON instead of overwriting — otherwise every partial run destroys the previous one and the budget is spent twice.
- Report the unresolved share as the headline number: for name-only input, 30–50% unresolvable is normal, and the fix is joining an address/DOB source, not more searching.

## Never attribute allegations on a name match
Scanning snippets for charged/lawsuit/fired/assault/fraud and pairing them with a name produces defamation-shaped output that is routinely wrong: a child-trafficking headline attached to a county facilities director whose only link was a shared surname, and a correctional-officer sex-assault story attached to a different filer. Do NOT print a per-person table of allegation hits, however caveated — the table itself is the assertion. Report only a count of allegation-bearing results plus the instruction to pull the underlying document and confirm identity (DOB, employer, middle initial) before repeating anything. The same rule governs negative press in a public-figure dossier: link the source, state what the outlet reported, never present the claim as a finding about the subject.

## Classify the roster before scoring partisanship
A "board and commission" roster is mostly staff. SEI/ethics filers, planning commissions and county boards mix career employees (directors, analysts, coordinators) with elected officials, and party leaning is not a meaningful attribute for a civil servant — scoring them manufactures speculation about private people. Classify every row first: `elected` (supervisor, sheriff, clerk, treasurer, executive, register of deeds, comptroller), `board_or_commission` (board, commission, committee, authority, trustee, member), `staff` (everything else), and write that class into the output CSV so a reader can filter it.

Then stop collapsing three different blanks into one label. Emit `nonpartisan office` when Ballotpedia says the office is nonpartisan (that is a finding), `n/a (civil service)` for staff, `not screened (API quota)` when a quota error (HTTP 432) stopped the lookup, and a blank-with-reason otherwise. Once they are all "no signal" the consumer cannot tell a structural answer from a failed lookup, and will read the whole column as centrism — or, worse, a person who was never screened looks like a confirmed centrist.

## Partisan scoring for NONPARTISAN local offices
County board seats, commissions, and most city offices are nonpartisan on the ballot, so leaning must be INFERRED — and every inference must be anchored to the name. Loose "party word appears in the same sentence" matching is a defamation factory: the sentence "Chisholm is running as a Democrat against Democratic Party incumbent Cullen" scored Cullen as a Democrat. Anchor patterns only: `Name (Democratic)`, `Name, a Democrat`, `Democratic Supervisor Name`, `Name has been endorsed by <party>`. Full-text sources (Tavily, not snippets) are required — short snippets yielded signals for only 4 of 149 officials, because labels and endorsements live in article bodies, not meta descriptions. Never emit 0.0 for "no evidence found": blank, with the reason stated, or the reader will treat silence as centrism.

Every scored row also carries a `sources_reasoning` string: which source fired, what it actually said, the weight and value applied, and what was deliberately excluded (voter-file modeled party, Haystaq/ideology scores, segmentation). The user treats that column as part of the deliverable — a bare score with no explanation is not acceptable output.

## Two search backends, different jobs
- **SerpApi (Google)**: DISCOVERY — cheap, one query per person, good recall on whether someone exists at all.
- **Tavily**: VERIFICATION and full text — returns page content, so you can prove the person is named in prose (not just that the domain appeared) and harvest partisan language from the body. Exclude data-broker domains at query time so they don't crowd results. Adding page content to a 149-name roster moved identity resolution from 99 to 135 confirmed — snippets alone cannot settle a common name.
- **Upgrade on name + role, never name alone.** Require both the person's name and a role word specific to the filing (drop generic director/manager/coordinator/analyst). A body match on the name only is `likely`; a body match naming the specific job title is `confirmed_official`. Without the role requirement a namesake in the same county gets promoted.
- Re-attack only the failures (`--only-verdicts ambiguous,no_signal`) instead of re-running the roster: the unresolved names are where the marginal credit actually buys accuracy.

## Ballotpedia is the structured source for local officials
For county/municipal officials, Ballotpedia beats prose inference — it lists each candidate with an explicit party tag, and `(Nonpartisan)` is a REAL answer (the office is nonpartisan), not a missing value. Report it as such instead of inventing a leaning.
- **Fetch it through Tavily** with `include_domains=['ballotpedia.org']` and parse the returned content; no scraping, no separate key.
- **Parse per table row.** Ballotpedia renders `| Name Incumbent | Office District 3) | Nonpartisan | Won General | | Next Candidate | ...`. The tag sits 60–90 chars after the name, so a small window misses it — but a large one leaks the NEXT candidate's tag. Cut the segment at `| |` (row boundary). Without that cut, a former Democratic legislator came back as **Green** because the row below him was a Green candidate.
- **Prefer the person's own profile URL** (`/First_Last`) over statewide results/preview pages, which list dozens of candidates side by side. If only statewide pages are available, cap the signal weight at 1 and label it "unverified".
- `Independent` is a real answer (score 0, low weight), not an absence of data.

## Wikidata rate-limits and fails silently
Wikidata's API returns HTTP 429 for an IP doing bulk lookups, and a swallowed exception then looks exactly like "this person has no party" — a wrong-negative. Propagate the error, back off, and never let a failed lookup render as a null finding. (Same class of bug as the FEC 504 case above.)

## Context-guard every structured lookup against namesakes
The profile-page rule fails on common names. 'Sean Hayes' (county facilities director) matched the ACTOR's Ballotpedia page and inherited a Libertarian tag; 'Scott Brown' (corporation counsel) picked up the Massachusetts senator's Republican tag; Keith Murphy, William Davidson and James Martin did the same. A name-shaped URL is not an identity.
Require a SECOND, independent condition before accepting a party tag:
- the page must mention the jurisdiction (e.g. `milwaukee`), and
- ideally a role word from the filing (`facilities`, `corporation counsel`).
If no context-confirmed page exists, return NOTHING and say why ("hits were namesakes") instead of falling back to the statewide table. The false positives this produces are the worst kind: a real person with a real-looking citation for someone else's party.

## Joining a licensed voter file (warehouse / Databricks)
When the user has a real voter file in a warehouse, the join is for GEOGRAPHY AND DISAMBIGUATION, not for partisanship — most such files either lack party or carry a modeled party that must be excluded on the user's instruction. Match conservatively, emit the confidence, and let the web path handle the rest; see references/databricks-voter-file.md for the connection recipe, SQL quirks, and the tiebreak order.
- **Prefer ambiguity over a convenient row.** Multiple plausible records with no defensible tiebreak means `ambiguous` and NO record — attaching someone else's address, turnout history, and household to a public official is a silent, damaging error.
- **Use the office itself as a key.** A district-scoped office ("Supervisor, 5th District") can only belong to a voter in that district; that single check converts many collisions into clean matches, and it uses the district rather than the person's home address.
- **Widen past the jurisdiction.** Officials often work in the county and live in a neighboring one, so restrict to the state and then prefer county residents; a county-only query inflates `no_match` badly.
- **Never use a namesake-prone source as the tiebreaker** (see the Wikidata rule above). Age plausibility and the middle initial embedded in `First A. Last` are safe; free structured lookups are not.

See references/public-data-sources.md for endpoint, parameter, and quirk details per source.
