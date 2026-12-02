# VENUS LENS — Product Requirements (v1)

Status: DRAFT for review · Owner: Shubham Kakde (ERP) · Date: 29-Nov-2026
Lives inside VERONICA (`C:\VeronicaAI` server, `C:\reportbot` laptop) at `/lens`. View-only.

## 1. Problem
Venus Pipes data sits in 33 ERP views synced to the MySQL replica `venusreplica`. Today people get it three ways:
ERP screens (slow, need ERP login and know-how), Excel exports mailed around (stale, uncontrolled), or a custom
dashboard built by ERP team per request (weeks of backlog). Nobody can simply *look up* "what did we dispatch to
X this month", "where is job card Y", "which GRNs for item Z" without asking ERP team.

## 2. Users (personas)
| Persona | Example | Needs | Sees |
|---|---|---|---|
| **Management** | Director, CFO, plant heads | Big picture, then drill to one document in ≤3 clicks; phone in meetings | All modules of their division |
| **Department staff** | Stores officer, sales coordinator, purchase exec, production supervisor | Find rows fast, filter, export to Excel for their work | Only their department's modules |
| **Admin** | Shubham (ERP) | Everything, who-saw-what log, grant access | All, incl. HR |

## 3. Goals (measurable) and non-goals
Goals (by 31-Jan-2027):
- G1 Every one of the 33 views is browsable in LENS (100% coverage) — no view needs an ERP screen to *look up*.
- G2 First page of any view opens in **≤ 2 s** on LAN for views up to 600k rows (server-side paging, 50 rows/page).
- G3 Excel export of a filtered result up to **100,000 rows in ≤ 30 s**.
- G4 **Zero** access leaks: automated tests prove a locked user cannot read another division / department / HR / accounts data through any URL or API.
- G5 ≥ 15 distinct weekly users after 4 weeks; ad-hoc "send me Excel of …" requests to ERP team down 50%.

Non-goals (v1): data entry or edits, approvals, writing to the replica or ERP, a native mobile app, WhatsApp/email push,
AI chat inside LENS screens (VERONICA chat already exists), Power BI replacement for heavy modelling.

## 4. Modules (all 33 views)
| Module | Views (primary first) |
|---|---|
| Sales | sale_invoice, sales_order, pending_qtns_eng (quotations), ld_sales_orders*, ld_orders* |
| Production | final_prod, job_cardwise_prod, tubing, welded_tubing, weld_cond, lsaw, machine_capacity, m2m, slitting, slitting_mis*, rejection† |
| Scrap | job_card_scrap, cutting_scrap, seamless_scrap_mis, welded_scrap_mis, welded_scrap*, final_cutting, final_cutting_scrap* |
| Stores & Stock | item_ledger, groupwise_stock, issue_engine, requisition_eng |
| Purchase | purchase_order_ordi, grn |
| Accounts | acc_ledger, acc_tran_engine, acc_mast |
| HR | emp_mast |

\* look like duplicates of another view (same row count / columns) — shown under "Alternate views" until confirmed (Q1).
† `view_rejection_pbi` "Production Qty" exceeds real production — shown with a warning banner, never used in KPIs (Q2).

## 5. Features
| ID | Feature | Priority |
|---|---|---|
| F1 | **LENS home + module pages**: menu of 7 modules; each module page has 4–6 KPI cards for a period (default this month), 2–3 charts, list of its views with "data as of" time | P0 |
| F2 | **View browser** for all 33 views: table with server-side paging, sort, global search box, column filters (text contains, list pick, number range, date range), column show/hide, Excel export of current filter | P0 |
| F3 | **Document drill-down + cross-links**: click a document no. (invoice, SO, job card, GRN, PO, requisition, voucher) → all its lines; click a customer / supplier / item → its 360 page (orders, invoices, GRNs, stock movements) | P0 |
| F4 | **Access control & audit**: reuse VERONICA login and roles; module + view + column rules, division / plant lock, HR and personal columns hidden; every view open and export logged | P0 |
| F5 | **Same look as VERONICA**: dark + light theme, desktop + phone (≥ 360 px), "data as of" on every screen | P0 |
| F6 | Saved filters / favourites per user, shareable LAN link to a filtered view | P1 |
| F7 | Global search (one box: customer, item, doc no., employee code) | P1 |
| F8 | Compare period (this month vs last, FY vs last FY) on module KPI cards | P1 |
| F9 | Column dictionary: plain-English meaning per column (e.g. AFIELD8 = IGST) | P1 |
| F10 | NEXUS-style story / TV mode for module pages | P2 |
| F11 | Scheduled Excel email of a saved filter | P2 |

## 6. User stories (P0)
**F1 Home + modules**
- As management, I open LENS and see the 7 modules I may access, each with this month's headline number.
  - [ ] Modules I may not access are not shown (not greyed — absent).
  - [ ] Module page KPIs use the same definitions as existing VERONICA dashboards (e.g. Sales value = item ledger SALE TAX_ONAMOUNT).
  - [ ] Period picker: This month / Last month / FY to date / custom range.
  - [ ] Each view tile shows row count and "data as of".

**F2 View browser**
- As a stores officer, I open Item Ledger, filter item code + date range + TNATURE=ISSI, and export to Excel.
  - [ ] First page ≤ 2 s; next page ≤ 1 s.
  - [ ] Filters combine with AND; active filters shown as removable chips.
  - [ ] Date columns stored as text ('dd-mm-yyyy', 'DD-MON-YYYY') filter correctly as dates.
  - [ ] Export = exactly the filtered rows and visible columns, with a header row naming filters, user and time.
  - [ ] Export > 100,000 rows is refused with a message to narrow the filter.
  - [ ] Empty result shows "No rows match" + "Clear filters".

**F3 Drill-down + 360**
- As a sales coordinator, I click invoice no. → see its lines; click customer → see their orders, pending qty, invoices, state/country.
  - [ ] Every doc-number column of a known type is a link.
  - [ ] Customer 360 shows: open orders (MT), dispatch this FY (MT), last 10 invoices, quotations pending.
  - [ ] Item 360 shows: stock by godown (groupwise stock), last 20 movements, open POs, last GRN rate.
  - [ ] Links respect access: a link to a module I can't see is plain text.

**F4 Access + audit**
- As admin, I decide who sees which module and know who exported what.
  - [ ] Role → modules mapping editable in VERONICA admin; default from department.
  - [ ] Division-locked user (U1/U2) gets only rows of their division; views with no division column are hidden for them.
  - [ ] HR module admin-only; personal columns (bank, PAN, Aadhaar-like IDs, birth date, religion, caste, address, phone, passport, family) never sent to any browser, admin included.
  - [ ] Accounts module: management + accounts role only.
  - [ ] Every view open, filter-apply and export written to the audit log (user, view, filters, row count, time).
  - [ ] Direct URL / API call to a forbidden view returns 403 and is logged.

**F5 Look**
- [ ] Theme toggle remembered per browser; follows VERONICA design tokens.
- [ ] On phone, table becomes card list (key 4 columns) with tap to expand.

## 7. Main flows
1. Login (VERONICA) → LENS home → module → view → filter → export.
2. Module page → KPI card click → view pre-filtered to that KPI's rows.
3. Any table → doc no. → document lines → customer/item → 360 page → another doc.
4. VERONICA chat answer → "Open in LENS" link with the same filter (P1).

## 8. Screens
| # | Screen | Route |
|---|---|---|
| S1 | LENS home (module tiles) | `/lens` |
| S2 | Module page (KPIs, charts, view list) | `/lens/m/{module}` |
| S3 | View browser | `/lens/v/{view}` |
| S4 | Document lines | `/lens/doc/{type}/{no}` |
| S5 | Customer / supplier 360 | `/lens/party/{name}` |
| S6 | Item 360 | `/lens/item/{code}` |
| S7 | Access + audit (admin) | VERONICA admin → LENS tab |

## 9. Open questions
- Q1 Are `ld_sales_orders`/`ld_orders` duplicates of `sales_order`, `slitting_mis` of `slitting`, `welded_scrap` of `welded_scrap_mis`, `final_cutting_scrap` of `final_cutting`? Keep, hide or merge?
- Q2 `view_rejection_pbi`: is there a correct rejection source, or should ERP team fix the view?
- Q3 "Data as of": does the Oracle→MySQL sync write a last-sync time per view we can read? If not, add a small sync-log table (written by the sync job only).
- Q4 Should department staff see **values / rates** (₹) or only quantities? (Draft: stores, purchase, sales see values of their module; production and scrap staff quantities only.)
- Q5 Department → module default mapping — confirm list (Stores→Stores & Stock; Purchase→Purchase + Stores; Sales/Marketing→Sales; PPC/Production→Production + Scrap; Accounts→Accounts + Purchase + Sales; HR→HR).
- Q6 Who confirms the meaning of TNATURE codes PROD, REJP, RETI, ISSW, M2M, ADJI, SRET, O2O, CNTI and AFIELD 1–18 for the column dictionary (F9)?
- Q7 Customer 360 joins party names across views by text (no common party code in sale/order views). Accept name match, or can ERP add ACC_CODE to those views?
