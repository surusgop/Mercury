# Public data sources for people research

Endpoint, parameter, key, and quirk details per source. Each returns a plain dict;
keep the same "return dict" shape so new sources drop in beside these.

## FEC individual contributions
- **Base**: `https://api.open.fec.gov/v1`
- **Endpoint**: `/schedules/schedule_a/`
- **Key**: `api_key` param; `DEMO_KEY` works but rate-limits fast (shared pool → 429s).
  Get a real key at `https://api.data.gov/signup`, set env `FEC_API_KEY`.
- **Params**: `contributor_name` = `"Last, First"` (surname-first, EXACT match — collisions
  on common names; spot-check), `contributor_state`, `contributor_city` (uppercase),
  `sort=-contribution_receipt_date`, `per_page=100`.
- **Response** `results[]`: `contribution_receipt_amount`, `committee.party`
  (DEM/REP/other), `committee.name`, `contributor_employer`, `contributor_occupation`,
  `contribution_receipt_date`, `two_year_transaction_period`.
- **Quirk**: transient `504 Gateway Timeout` is common — retry 429/5xx with backoff
  (4 s x attempt, 3 attempts) or you will misreport real donors as "0 records".
- **Partisanship**: party codes `DEM` → −1.0, `REP` → +1.0; score = (rep$ − dem$) / (rep$ + dem$),
  weight scaled by record count (more donations → more confidence).

## GDELT DOC 2.1 — news mentions (no key)
- **Base**: `https://api.gdeltproject.org/api/v2/doc/doc`
- **artlist**: `query` = `"Full Name"` plus optional `"City"`/`"State"` to disambiguate,
  `mode=artlist`, `maxrecords` (≤250), `format=json`, `sourcelang=english`, optional
  `timespan` (e.g. `12m`, `5y`). Response `articles[]`: `title`, `url`, `domain`,
  `seendate`, `sourcecountry`, `socialimage`. Run 2–3 progressively looser query variants
  and dedupe by URL — it materially widens coverage.
- **timeline**: `mode=timelinevol` (or `timelinetone`, `timelinetonechart`) with `timespan`.
  Shape is `{"timeline":[{"series":"Volume Intensity","data":[{"date":"20251118T000000Z","value":0.021}]}]}`.
  Note `timelinevol` values are **normalized volume intensity, not raw article counts** —
  label them accordingly in reports. `timelinetone` values are tone scores (−10…+10).
- **Rate limit (critical)**: GDELT throttles by IP and returns **HTTP 429** on bursts.
  Throttle globally to ≥6 s between calls, retry with 15 s x attempt backoff, and cache
  responses to disk. Without throttling you get stuck in 429 for minutes and the failure
  looks like an empty timeline rather than an error.
- Zero mentions is normal for private individuals; confirm the path against a public figure first.

## SerpApi (Google + engines) — general web
- **URL**: `https://serpapi.com/search.json`
- **Account/quota**: `https://serpapi.com/account?api_key=...` → `plan_name`,
  `searches_per_month`, `total_searches_left`, `this_month_usage`. Check it before a batch.
- **Engines**: `google` (`num`≤100, paginate with `start=0,10,20`; stop when
  `serpapi_pagination.next` is absent), `google_news` (`news_results[]`, `sort_by=date`),
  `google_scholar` (`organic_results[].publication_info.summary`, `inline_links.cited_by.total`),
  `youtube` (`video_results[]`), `google_images` (`images_results[]`).
- **Key**: env `SERPAPI_KEY`; **free tier is 250 searches/month** (older docs say 100) —
  read the live number from `/account` rather than assuming, and re-check it at the start of
  every batch because plans change mid-project (a 250/month account became a 5,000/month
  Starter plan between runs; the tool must not hardcode the old cap).
  Cache every response keyed by engine+params and print an estimated cost per plan.
- **Platform sweeps** (public figures only): `site:linkedin.com/in "Name"`,
  `site:facebook.com`, `site:instagram.com`, `(site:x.com OR site:twitter.com)`,
  `site:tiktok.com`, `site:github.com`, `site:reddit.com`, `site:youtube.com`.
- **Response** `organic_results[]`: `title`, `link`, `snippet`, `date`, `position`.
- **Quirk**: a query with zero matches returns HTTP 200 with
  `{"error": "Google hasn't returned any results for this query."}`. Treat that as an empty
  result set (verdict `no_signal`), NOT a failed lookup — otherwise a batch marks dozens of
  people as `error` and it looks like an outage when the name simply has no footprint.

## Tavily — page content for verification and full text
- **Search**: `POST https://api.tavily.com/search`, JSON body
  `{"query", "max_results", "search_depth": "basic"|"advanced", "include_domains", "exclude_domains", "days"}`;
  header `Authorization: Bearer <TAVILY_API_KEY>`. Response `results[]`: `title`, `url`,
  `content` (the extracted page text — this is the point), `score`.
- **Usage/quota**: `GET https://api.tavily.com/usage` → `account.current_plan`,
  `plan_usage`, `plan_limit`. Caveat: this endpoint lags badly and can report single digits
  after hundreds of calls — use it to confirm the plan and hard limit, not to budget a run;
  track your own call count and cache to disk instead.
- **Cost shape**: `basic` ≈ 1 credit, `advanced` ≈ 2. Use `advanced` for identity
  verification and `basic` for broad partisan/keyword sweeps.
- **`include_domains` is how you query one authoritative site** (e.g. `["ballotpedia.org"]`)
  without scraping it. `exclude_domains` with the data-broker list keeps Whitepages-class
  pages out of every result set.
- **Cache by (query, params) hash** — name-verification queries get re-run constantly when
  rescoring, and a cache turns a full re-pass into zero credits.

## Ballotpedia — party tags for local officials (via Tavily)
- Query: `"<First Last>" ballotpedia` with `include_domains=['ballotpedia.org']`, `depth=basic`.
  Parse the returned markdown text; do not scrape the site directly.
- **Table rows** look like
  `| Sheldon Wasserman Incumbent | Milwaukee County Board of Supervisors District 3) | Nonpartisan | Won General | | John Eckblad ...`.
  The party tag sits ~60–90 chars after the name. Read forward from the name, then **cut the
  segment at `| |`** (the next row's boundary). A 160-char window without that cut attributed
  a Green candidate's tag to a former Democratic legislator.
- **Prefer the person's profile page** (`/First_Last`) — statewide results and preview pages
  interleave dozens of candidates and are the source of most misattribution. If only
  statewide pages matched, cap the signal weight at 1 and mark it unverified.
- `Nonpartisan` on a county-board race is a real answer, not missing data;
  `Independent` is a real answer with score 0, not an absence of data.

## Wikidata / Wikipedia — structured public-figure facts (no key)
- **Match**: `https://www.wikidata.org/w/api.php?action=wbsearchentities&search=NAME&language=en&format=json&type=item&limit=10`
  → `search[]` with `id`, `label`, `description`. Prefer candidates whose description
  contains politician/official/journalist/actor/business; surface the top 5 as ambiguity.
- **Facts**: `action=wbgetentities&ids=Q…&props=claims|labels|descriptions|sitelinks`.
  Properties worth pulling: P102 party, P39 position held, P569 birth date (time value,
  strip leading `+`), P19 birthplace, P69 educated at, P108 employer, P734 family name,
  P856 official website, and handles P2002 X / P2013 Facebook / P2003 Instagram /
  P2397 YouTube / P6634 LinkedIn / P2001 TikTok.
- **Quirk**: entity-valued claims arrive as `{"entity":"Q123"}` with no label — collect all
  Q-ids and batch-resolve with one `wbgetentities&ids=A|B|C&props=labels&languages=en`
  (≤50 ids per call).
- **Bulk lookups get HTTP 429 from the IP** (`"You are making too many requests to the API"`
  as plain text, not JSON). Back off, and make sure the caller can distinguish this from
  "no Wikidata item" — otherwise every subject silently scores as party-unknown.
- **Wikipedia lede**: `https://en.wikipedia.org/api/rest_v1/page/summary/<Title>` → `extract`,
  `content_urls.desktop.page`, `thumbnail.source`. Use `sitelinks.enwiki.title` from Wikidata.

## Standard query set
- **private mode**: base `"Full Name" "City" State`, plus one loose variant
  `"Full Name" State`; no platform sweeps, no records fishing.
- **public mode**: identity (2 pages), news, scholar, video, images, then the platform sweep
  list above, then any `--extra-terms`. Rate-limit ≈1 s between SerpApi calls.
