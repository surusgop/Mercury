# Joining a voter file from Azure Databricks

Dense, tested notes for matching a name-only official roster against a large voter table
(14M rows, ~900k for one county). Verified end to end against a live workspace.

## Connect with the SQL Statement Execution REST API
`pip install databricks-sql-connector` is the usual advice and it is the wrong first move on
Python 3.13+ / Windows (wheel gaps). The REST API needs only HTTPS:

```
POST https://<workspace>.azuredatabricks.net/api/2.0/sql/statements/
Authorization: Bearer <PAT>
{
  "warehouse_id": "<id>",
  "statement": "SELECT ...",
  "wait_timeout": "50s",
  "on_wait_timeout": "CONTINUE",
  "format": "JSON_ARRAY",
  "disposition": "INLINE",
  "catalog": "<catalog>", "schema": "<schema>"
}
```

Poll `GET /api/2.0/sql/statements/{statement_id}` while `status.state` is `PENDING`/`RUNNING`,
then check `status.state == 'SUCCEEDED'`. Errors arrive as `status.error.message`.

### Pitfalls that cost real time
- **The HTTP path's last segment is NOT always the warehouse id.** `sql/protocolv1/o/<org>/0319-175612-kxjtsfyb`
  produced `HTTP 400: ... is not a valid endpoint id`; the real SQL warehouse was
  `f12edca7f36d2744`. Always list `GET /api/2.0/sql/warehouses` and take `id`.
- **Column names containing dots must be backticked**: `` `registered_address.state` ``.
  Spark parses the unquoted form as a struct field and errors with
  `UNRESOLVED_COLUMN`. Alias every dotted column (`AS city`, `AS county`).
- **`next_chunk_internal_link` is a relative path.** Prefix the host or `urllib` raises
  `ValueError: unknown url type`. Results over ~25MB always need chunk following.
- **Check the token before building anything else**: `GET /api/2.0/sql/warehouses` and
  `GET /api/2.0/preview/scim/v2/Me` confirm auth and identity in two calls.

## Query strategy
- **Pull by surname IN-list**, not one query per person: 711 surnames in chunks of ~150
  returns ~600k rows in under a minute and is then pure local matching. Per-person queries
  are hundreds of round-trips against a warehouse that bills by the second.
- Normalize both sides before comparing: `UPPER(REGEXP_REPLACE(last_name,'[^A-Za-z]',''))`
  so `O'Connor`, `Oconnor`, `Coggs-Jones` all collapse.
- **Restrict to the STATE, then prefer the county** in Python. County-only filters produce a
  large `no_match` population because officials frequently live in a neighboring county.
- Cache the pulled rows and re-match offline; the tiebreak logic will be tuned several times
  and each re-query is a warehouse round-trip.

## Match confidence and tiebreak order
Emit a confidence with every match, and a reason string next to it:

| Confidence | Meaning |
|---|---|
| `unique` | exactly one record survives name filtering |
| `disambiguated` | several candidates, one survives an explicit tiebreak |
| `ambiguous` | several plausible records, no defensible tiebreak — emit NO record |
| `no_match` | nobody in the file matches |

Tiebreaks, in order — stop at the first that yields exactly one:
1. **County residence**, when the office is county-scoped.
2. **District parsed from the office title** (`Supervisor, 5th District` → 5) against the
   file's district key (`MILWAUKEE CNTY SUP DIST 05`). This is the strongest and cheapest
   disambiguator for district-scoped offices and avoids touching anyone's home address.
3. **Middle initial** parsed out of `First A. Last` against the record's `middle_name`.
4. **Age plausibility**: drop birth years outside roughly 1935–2008; a 1926 or 2010 record is
   either a namesake or a data error.

Do NOT add a birth-date tiebreak sourced from a name lookup — Wikidata returns historical
namesakes and will silently eliminate the correct record.

## Fields to use and fields to refuse
- Use: name, `birthdate`, `registered_at`, address city/zip, `precinct.name`, district
  columns, ward.
- **Refuse modeled partisanship**: an appended `party` code, Haystaq/ideology scores,
  "voter segmentation", ticket-splitting and candidate-preference scores. In a state with no
  party registration these are all inference dressed as data, and the user's instruction is
  to exclude them. Say in the reasoning field that they were excluded and why.
- Expect sparse columns: `is_active_voter` and modeled turnout columns were null or absent
  across an entire county slice, and `birthdate` was null for roughly half the rows. Probe
  null rates before designing a rule around any column.

## Output shape
The final CSV should carry, per person: the roster fields, `match_confidence`, the joined
voter-record fields, `partisan_score` / `partisan_label` / `partisan_confidence`, `role_class`,
and `sources_reasoning`. Rows that fail to match are not dropped — they continue down the web
path and are still scored, with the reasoning field stating that the voter file did not match.
