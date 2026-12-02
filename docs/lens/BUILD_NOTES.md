# VENUS LENS — build notes (v1, 29-Nov-2026)

The PRD (docs/lens/PRD.md) was written and then the owner said "build now", so the other six design docs and
AGENTS.md were **not** written or reviewed. This file records the decisions taken while building so they can become
those docs later. Answers to PRD open questions below are **defaults chosen by the builder** — change them if wrong.

## Architecture
- One FastAPI router `app/lens.py`, included at the end of `app/main.py` (`app.include_router(_lens.router)`).
- One page `app/templates/lens.html`: plain HTML + JS, hash routes `#/`, `#/m/{module}`, `#/v/{view}?s={state}`,
  `#/find/{kind}/{value}`. Charts: ECharts 5.5.1 served from `/vendor/echarts.min.js` (no internet).
- API (all GET, all JSON except export):
  `/lens/api/catalog` · `/lens/api/meta/{view}` · `/lens/api/rows/{view}?f&q&sort&desc&page&size&cols` ·
  `/lens/api/values/{view}?c&f&q&s` · `/lens/api/export/{view}` (xlsx, max 100,000 rows) ·
  `/lens/api/find?v&kind` · `/lens/api/module/{key}?d1&d2`.
- Reads the replica with VERONICA's existing SQLAlchemy engine; every session `READ ONLY` + `MAX_EXECUTION_TIME`.
- Caches: column metadata 30 min, counts and pages 5 min, module summaries 10 min (all in memory).
- New views synced later appear automatically under "Other views".

## Security (server-side, never only in the page)
- Who: signed-in VERONICA browser (session cookie `rb_sess`). No cookie → 401 / redirect to sign-in.
- Role gate: admin, or a role with `free_query` on. Plant- or line-locked users are refused.
- Views: only those the role's `allowed_tables` lets through (same `table_ok` rule as the SQL guard);
  employee master only for admins or roles that name it.
- Division lock U1/U2: rows filtered by the view's division column; views without one are hidden.
- Columns: names come only from the database's column list; personal columns (PAN, passport, bank account,
  Aadhaar, driving licence, ESIC/EPF/UAN, passwords) never selected; employee master limited to 24 work columns.
- Values: always bind parameters (LIKE patterns escaped). Number columns compare as text for = / IN.
- Audit: `logs/lens_audit.log` (JSON lines: user, action, view, filters, row count). Refusals also go to the
  VERONICA security log / alerts.

## Defaults taken for PRD open questions
- Q1 duplicate-looking views: kept, labelled "Looks like an alternate … to be confirmed".
- Q2 rejection view: shown with a warning banner, never used in KPIs.
- Q3 data as of: MySQL `information_schema` UPDATE/CREATE time per table.
- Q4 values/rates: whatever the role's allowed views contain (no extra column hiding in v1).
- Q5 department → module: not built; access follows the existing VERONICA role table lists.
- Q7 party 360: exact name match across views (Find).

## Known limits (v1)
- No indexes in the replica: the 569k-row item ledger takes ~8–12 s for a sorted page on the laptop
  (other views 0.1–2 s). Repeat pages are cached 5 min. Fix: indexes on VRDATE/ITEM_CODE/VRNO in the sync job.
- "Quotations" view only holds Apr-2023 to Feb-2025 data, so its KPI shows 0 for current periods.
- Saved filters, compare periods, column dictionary (PRD P1/P2) not built.

## Tests run
- Laptop, real replica, admin: all 33 views open; 7 module summaries; filters, search, sort, values, export
  (2,931 rows → xlsx), export refusal above 100,000 rows, find doc/item/party, emp master shows only work columns.
- Injection: bad view name → 403; bad sort column / bad filter column ignored; quotes in values harmless.
- Simulated U1-locked limited role: catalog shows only allowed views; only U1 rows; other views 403; HR 403.
- Page: dark, light, phone (390 px, no sideways scroll), filter / sort / find / columns / export / paging /
  403 message, HTML in data shown as text.
