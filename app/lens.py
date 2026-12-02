"""VENUS LENS - view-only browser over every ERP view in the replica (docs/lens/PRD.md).

Security model (docs/lens/PRD.md F4):
  * signed-in VERONICA browser only (session cookie), role must allow free questions on raw tables (or be admin);
  * a view is visible only when the role's allowed_tables lets it through (same rule as the SQL guard);
  * division-locked users (U1/U2) get their division's rows only - views without a division column are hidden;
  * plant / line locked users cannot use LENS (their lock is report-specific);
  * personal columns (bank, PAN, passport, family, address...) are never selected; the employee master
    exposes a short white-list of work columns only;
  * table and column names in SQL come only from the database's own column list (white-list); every value
    the user types travels as a bind parameter. Sessions are READ ONLY with a time limit.
Every open, export, find and refusal is written to logs/lens_audit.log.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import text

from . import config, datadb, store
from .access import table_ok

router = APIRouter()
log = logging.getLogger("lens")
TEMPLATE = Path(__file__).resolve().parent / "templates" / "lens.html"
PAGE_MAX = 200
BIG_VIEWS = {"view_item_ledger_pbi", "view_tubing_pbi", "view_acc_ledger_pbi", "view_acc_tran_engine_pbi"}
EXPORT_MAX = 100_000
QUERY_SECONDS = 60

# ------------------------------------------------------------------ catalogue
MODULES = [  # key, title, icon (emoji keeps the page free of icon fonts)
    ("sales", "Sales", "📦"), ("production", "Production", "🏭"), ("scrap", "Scrap", "♻️"),
    ("stores", "Stores & Stock", "🗄️"), ("purchase", "Purchase", "🧾"), ("accounts", "Accounts", "📒"),
    ("hr", "HR", "👥"), ("other", "Other views", "🗂️"),
]
# view -> (module, title, main date column, note); primary views first in each module
CATALOG = {
    "view_sale_invoice_pbi": ("sales", "Sale invoices", "SALE_DATE", ""),
    "view_sales_order_pbi": ("sales", "Sales orders", "SALES_ORDER_DATE", ""),
    "view_pending_qtns_eng_pbi": ("sales", "Quotations", "VRDATE", ""),
    "view_ld_sales_orders_pbi": ("sales", "LD sales orders", "ORDER_DATE", "Looks like an alternate of Sales orders (same row count) - to be confirmed."),
    "view_ld_orders_pbi": ("sales", "LD orders", "ORDER_DATE", "Looks like an alternate of Sales orders - to be confirmed."),
    "view_final_prod_pbi": ("production", "Final production", "VRDATE", ""),
    "view_job_cardwise_prod_pbi": ("production", "Job card production", "VRDATE", ""),
    "view_tubing_pbi": ("production", "Tubing (seamless process)", "VRDATE", ""),
    "view_welded_tubing_pbi": ("production", "Welded tubing", "VRDATE", ""),
    "view_weld_cond_pbi": ("production", "Weld / condition", "VRDATE", ""),
    "view_lsaw_pbi": ("production", "LSAW", "VRDATE", ""),
    "view_machine_capacity_pbi": ("production", "Machine capacity", "PRODUCTION_MONTH", ""),
    "view_m2m_pbi": ("production", "M2M conversion", "Production Date", ""),
    "view_slitting_pbi": ("production", "Slitting", "VRDATE", ""),
    "view_slitting_mis_pbi": ("production", "Slitting MIS", "Production Date", "Looks like an alternate of Slitting - to be confirmed."),
    "view_rejection_pbi": ("production", "Rejection", "VRDATE", "Warning: 'Production Qty' in this view is higher than real production. Do not use it as a rejection %."),
    "view_job_card_scrap_pbi": ("scrap", "Job card scrap", "Prod Date", ""),
    "view_cutting_scrap_pbi": ("scrap", "Cutting scrap", "VRDATE", ""),
    "view_seamless_scrap_mis_pbi": ("scrap", "Seamless scrap MIS", "Production Date", ""),
    "view_welded_scrap_mis_pbi": ("scrap", "Welded scrap MIS", "Production Date", ""),
    "view_welded_scrap_pbi": ("scrap", "Welded scrap", "VRDATE", "Looks like an alternate of Welded scrap MIS - to be confirmed."),
    "view_final_cutting_pbi": ("scrap", "Final cutting", "Prod Date", ""),
    "view_final_cutting_scrap_pbi": ("scrap", "Final cutting scrap", "Prod Date", "Looks like an alternate of Final cutting - to be confirmed."),
    "view_item_ledger_pbi": ("stores", "Item ledger (all stock movements)", "VRDATE", ""),
    "view_groupwise_stock_pbi": ("stores", "Group-wise stock (now)", "", ""),
    "view_issue_engine_pbi": ("stores", "Store issues", "VRDATE", ""),
    "view_requisition_eng_pbi": ("stores", "Requisitions", "REQUISITION_DATE", ""),
    "view_purchase_order_ordi_pbi": ("purchase", "Purchase orders", "VRDATE", ""),
    "view_grn_pbi": ("purchase", "Goods receipts (GRN)", "GRN_DATE", ""),
    "view_acc_tran_engine_pbi": ("accounts", "Account vouchers", "VRDATE", ""),
    "view_acc_ledger_pbi": ("accounts", "Account ledger", "VRDATE", ""),
    "view_acc_mast_pbi": ("accounts", "Account master (parties)", "", ""),
    "view_emp_mast_pbi": ("hr", "Employees", "JOIN_DATE", "Work details only. Personal details are never shown."),
}
DIV_COLS = ["DIV_CODE", "DIVISION_CODE", "DIV", "DIV CODE", "DIVISION", "DIVISION CODE"]
PARTY_COLS = {"PARTY_NAME", "CUSTOMER_NAME", "CUSTOMER NAME", "ACC_NAME"}
ITEM_COLS = {"ITEM_CODE", "ITEM CODE"}
DOC_RX = re.compile(r"(^|[ _])(VRNO|VOUCHER_NO|ORDER_NO|JOBCARD_NO|JOB CARD NO|GRN_NO|REQUISITION_NO|QUOTATION_NO|QUOTATION_VRNO|"
                    r"SO_VRNO|WO_VRNO|ORDER_VRNO|ISSUE_VRNO|REF1_VRNO|INDENT_VRNO|MPS_NO|PACKING_SLIP_NO|UDC_NO|BATCHNO|BATCH_NO|"
                    r"PARTYBILLNO|PROD VRNO|PRODUCTION VRNO|PRODUCTION NO|ACC_VRNO|SALES_ORDER_NO|ORDER_VOUCHER_NO|SALE_VOUCHER_NO|"
                    r"ACCOUNT_VOUCHER_NO|GATE_VOUCHER_NO)$", re.I)
# never selected, for anyone: personal / financial identifiers
DENY_RX = re.compile(r"(PASSWORD|PANNO|PAN_NO|AADHA|PASSPORT|BANK_ACC|BANK_ACCOUNT|PARTY_BANK|DRIVING|ESICNO|EPFNO|UAN)", re.I)
EMP_ALLOW = {"EMP_CODE", "EMP_NAME", "JOIN_DATE", "DEPT_CODE", "GRADE_CODE", "DESIG_CODE", "ENTITY_CODE", "PLANT_CODE", "DIV_CODE",
             "SKILL_STATUS", "WAGE_BASIS", "SHIFT_FLAG", "OFF_DAY", "REPORTING_TO", "LEFT_DATE", "EMP_CATG", "PERMANENT_DATE",
             "INCHARGE_FLAG", "RETIREMENT_DATE", "COST_CODE", "CODETYPE", "DEFAULT_SHIFT_CODE", "PAYROLL_SERIES", "WAGE_ACT"}
DATE_FMTS = [  # python, mysql, regex, length of the date part
    ("%Y-%m-%d", "%Y-%m-%d", r"^\d{4}-\d{2}-\d{2}", 10),
    ("%d-%b-%Y", "%d-%b-%Y", r"^\d{2}-[A-Za-z]{3}-\d{4}", 11),
    ("%d-%m-%Y", "%d-%m-%Y", r"^\d{2}-\d{2}-\d{4}", 10),
    ("%d/%m/%Y", "%d/%m/%Y", r"^\d{2}/\d{2}/\d{4}", 10),
    ("%d-%b-%y", "%d-%b-%y", r"^\d{2}-[A-Za-z]{3}-\d{2}$", 9),
    ("%b-%Y", "%b-%Y", r"^[A-Za-z]{3}-\d{4}$", 8),
    ("%Y-%m", "%Y-%m", r"^\d{4}-\d{2}$", 7),
    ("%Y%m", "%Y%m", r"^\d{6}$", 6),
]

# ------------------------------------------------------------------ audit
_alog = logging.getLogger("lens.audit")
_aset = False


def audit(user: dict | None, action: str, **kw) -> None:
    global _aset
    if not _aset:
        _aset = True
        try:
            d = config.BASE_DIR / "logs"
            d.mkdir(exist_ok=True)
            h = RotatingFileHandler(d / "lens_audit.log", maxBytes=5_000_000, backupCount=10, encoding="utf-8")
            h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
            _alog.addHandler(h)
            _alog.setLevel(logging.INFO)
            _alog.propagate = False
        except Exception:
            pass
    u = user or {}
    try:
        _alog.info(json.dumps({"user": u.get("username") or u.get("name"), "uid": u.get("id"), "role": u.get("role"),
                               "action": action, **kw}, default=str, ensure_ascii=False)[:4000])
    except Exception:
        pass


# ------------------------------------------------------------------ who is looking
class Ctx:
    def __init__(self, user: dict, role: dict):
        self.user, self.role = user, role
        self.allowed = role.get("allowed_tables") or []
        self.div = role.get("division_lock") or ""
        self.admin = bool(role.get("is_admin"))


def _ctx(request: Request) -> Ctx:
    tok = request.cookies.get("rb_sess", "")
    user = store.get_user_by_session(tok) if tok else None
    if not user:
        raise HTTPException(401, "Please sign in to VERONICA first.")
    from . import agent
    base = store.get_role(user["role"])
    role = agent.effective_role(user)
    if role.get("plant_lock") or role.get("line_lock"):
        _deny(user, "lens_locked_user", "LENS opened by a plant / line locked user")
        raise HTTPException(403, "LENS is not in your access. Please contact your admin.")
    if not (base.get("is_admin") or base.get("free_query", True)):
        _deny(user, "lens_no_free_query", "LENS opened by a role that may only run taught reports")
        raise HTTPException(403, "LENS is not in your access. Please contact your admin.")
    return Ctx(user, role)


def _deny(user, kind, detail):
    audit(user, "denied", kind=kind, detail=detail)
    try:
        from . import security
        security.denied(user, kind, detail, "lens")
    except Exception:
        pass


# ------------------------------------------------------------------ database
def _q(sql: str, params: dict | None = None, max_rows: int = 1000, seconds: int = QUERY_SECONDS):
    with datadb.engine.connect() as conn:
        if datadb.DIALECT == "mysql":
            conn.execute(text("SET SESSION TRANSACTION READ ONLY"))
            try:
                conn.execute(text(f"SET SESSION MAX_EXECUTION_TIME={int(seconds) * 1000}"))
            except Exception:
                conn.rollback()
                conn.execute(text("SET SESSION TRANSACTION READ ONLY"))
        res = conn.execute(text(sql), params or {})
        cols = list(res.keys())
        rows = res.fetchmany(max_rows)
        conn.rollback()
    return cols, [[datadb._jsonable(v) for v in r] for r in rows]


def _bq(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


_meta: dict = {}          # view -> {"at", "cols": [...], ...}
_mlock = threading.Lock()


def _kind(typ: str) -> str:
    t = (typ or "").upper()
    if any(k in t for k in ("INT", "DEC", "NUM", "FLOAT", "DOUBLE", "REAL")):
        return "num"
    if any(k in t for k in ("DATE", "TIME")):
        return "date"
    return "text"


def _detect_date(view: str, col: str) -> dict | None:
    try:
        _, rows = _q(f"SELECT {_bq(col)} FROM {_bq(view)} WHERE {_bq(col)} IS NOT NULL AND {_bq(col)} <> '' LIMIT 300", max_rows=300, seconds=20)
    except Exception:
        return None
    vals = [str(r[0]).strip() for r in rows if r[0] not in (None, "")]
    if not vals:
        return None
    for py, my, rx, n in DATE_FMTS:
        if sum(1 for v in vals if re.match(rx, v)) >= len(vals) * 0.95:
            if my in ("%b-%Y", "%Y-%m", "%Y%m"):                     # month only -> first day of month
                return {"fmt": my + "-%d", "len": n, "pad": "-01", "month": True}
            return {"fmt": my, "len": n, "pad": "", "month": False}
    return None


def meta(view: str) -> dict:
    """Columns of one view (white-list), with kind and role. Cached 30 min."""
    with _mlock:
        hit = _meta.get(view)
        if hit and time.time() - hit["at"] < 1800:
            return hit
    info = datadb.describe_tables([view], ["*"])[0]
    if info.get("error"):
        raise HTTPException(404, "View not found.")
    real = info["table"]
    is_emp = real.lower() == "view_emp_mast_pbi"
    cols = []
    for c in info["columns"]:
        n = c["name"]
        if DENY_RX.search(n) or (is_emp and n.upper() not in EMP_ALLOW):
            continue
        k = _kind(c.get("type", ""))
        d = {"name": n, "kind": k}
        u = n.upper()
        if k == "text" and ("DATE" in u or u in ("MONTH", "YEAR_MONTH", "PRODUCTION_MONTH", "VR_MONTH", "ORDER_MONTH")):
            fmt = _detect_date(real, n)
            if fmt:
                d.update(kind="date", text_date=fmt)
        if u in PARTY_COLS:
            d["role"] = "party"
        elif u in ITEM_COLS:
            d["role"] = "item"
        elif DOC_RX.search(u):
            d["role"] = "doc"
        cols.append(d)
    up = {c["name"].upper(): c["name"] for c in cols}
    divc = next((up[x] for x in DIV_COLS if x in up), None)
    cat = CATALOG.get(real.lower(), ("other", real, "", ""))
    main_date = up.get((cat[2] or "").upper()) if cat[2] else None
    if main_date and next(c for c in cols if c["name"] == main_date)["kind"] != "date":
        main_date = None
    out = {"at": time.time(), "view": real, "cols": cols, "by": {c["name"]: c for c in cols}, "div": divc,
           "module": cat[0], "title": cat[1], "date": main_date, "note": cat[3]}
    with _mlock:
        _meta[view] = out
    return out


def dexpr(m: dict, col: str) -> str:
    """SQL expression giving a real DATE for a date column (native or text)."""
    c = m["by"][col]
    if c.get("text_date"):
        f = c["text_date"]
        inner = f"LEFT(TRIM({_bq(col)}), {f['len']})" if not f["pad"] else f"CONCAT(LEFT(TRIM({_bq(col)}), {f['len']}), '{f['pad']}')"
        return f"STR_TO_DATE({inner}, '{f['fmt']}')"
    return f"DATE({_bq(col)})"


# ------------------------------------------------------------------ access
def visible_views(ctx: Ctx) -> list[str]:
    out = []
    for t in datadb.list_tables(ctx.allowed):
        if not t.lower().startswith("view_"):
            continue
        if t.lower() == "view_emp_mast_pbi" and not ctx.admin and not any(a.lower() == "view_emp_mast_pbi" for a in ctx.allowed):
            continue
        out.append(t)
    return out


def check_view(ctx: Ctx, view: str, quiet: bool = False) -> dict | None:
    real = next((t for t in visible_views(ctx) if t.lower() == (view or "").lower()), None)
    m = meta(real) if real else None
    if m and ctx.div and not m["div"]:
        m = None
    if not m:
        if quiet:
            return None
        _deny(ctx.user, "lens_view_blocked", f"view {(view or '')[:80]}" + (f" (user locked to {ctx.div})" if ctx.div else ""))
        raise HTTPException(403, "This view is not in your access. Please contact your admin.")
    return m


# ------------------------------------------------------------------ WHERE builder
def where(ctx: Ctx, m: dict, filters: list, q: str = "", skip_col: str | None = None) -> tuple[str, dict]:
    parts, p = [], {}
    if ctx.div:
        parts.append(f"TRIM({_bq(m['div'])}) = :_div")
        p["_div"] = ctx.div
    for i, f in enumerate(filters or []):
        col, op, v = f.get("c"), f.get("op"), f.get("v")
        if col not in m["by"] or col == skip_col:
            continue
        c = m["by"][col]
        key = f"p{i}"
        if c["kind"] == "date":
            e = dexpr(m, col)
        elif c["kind"] == "num" and op in ("ge", "le"):
            e = _bq(col)
        else:                       # = / IN compare as text: a number column never matches typed text by MySQL's cast-to-0
            e = f"TRIM({_bq(col)})"
        if op == "has" and v not in (None, ""):
            parts.append(f"{_bq(col)} LIKE :{key}")
            p[key] = "%" + str(v).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        elif op == "eq":
            parts.append(f"{e} = :{key}")
            p[key] = v
        elif op == "in" and isinstance(v, list) and v:
            vs = v[:300]
            names = [f"{key}_{j}" for j in range(len(vs))]
            nonblank = [n for n, x in zip(names, vs) if x not in (None, "")]
            sub = []
            if nonblank:
                sub.append(f"{e} IN ({', '.join(':' + n for n in nonblank)})")
            if any(x in (None, "") for x in vs):
                sub.append(f"({_bq(col)} IS NULL OR TRIM({_bq(col)}) = '')")
            parts.append("(" + " OR ".join(sub) + ")")
            for n, x in zip(names, vs):
                if x not in (None, ""):
                    p[n] = x
        elif op in ("ge", "le") and v not in (None, ""):
            if c["kind"] == "num":
                try:
                    v = float(v)
                except (TypeError, ValueError):
                    continue
            elif c["kind"] == "date":
                try:
                    v = dt.date.fromisoformat(str(v)[:10]).isoformat()
                except ValueError:
                    continue
            parts.append(f"{e} {'>=' if op == 'ge' else '<='} :{key}")
            p[key] = v
        elif op == "blank":
            parts.append(f"({_bq(col)} IS NULL OR TRIM({_bq(col)}) = '')")
        elif op == "notblank":
            parts.append(f"({_bq(col)} IS NOT NULL AND TRIM({_bq(col)}) <> '')")
    if q and q.strip():
        tcols = [c["name"] for c in m["cols"] if c["kind"] == "text" and not c.get("text_date")][:30]
        if tcols:
            p["_q"] = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            parts.append("(" + " OR ".join(f"{_bq(c)} LIKE :_q" for c in tcols) + ")")
    return (" WHERE " + " AND ".join(parts)) if parts else "", p


def _parse_filters(raw: str) -> list:
    if not raw:
        return []
    try:
        f = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "Bad filter.")
    if not isinstance(f, list) or len(f) > 40:
        raise HTTPException(400, "Bad filter.")
    return [x for x in f if isinstance(x, dict)]


_counts: dict = {}
_pages: dict = {}          # recent pages, 5 minutes (wide views without indexes sort slowly)


def _count(m, w, p) -> int:
    key = (m["view"], w, json.dumps(p, sort_keys=True, default=str))
    hit = _counts.get(key)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    _, rows = _q(f"SELECT COUNT(*) FROM {_bq(m['view'])}{w}", p, 1)
    n = int(rows[0][0] or 0)
    if len(_counts) > 2000:
        _counts.clear()
    _counts[key] = (time.time(), n)
    return n


def _sortkey(m, sort: str, desc: bool):
    """(sql expression, descending?) for the ORDER BY, or (None, None). Native dates sort on the raw column."""
    col = sort if sort in m["by"] else (m["date"] or "")
    if not col:
        return None, None
    c = m["by"][col]
    e = dexpr(m, col) if c.get("text_date") else _bq(col)
    return e, (desc if sort in m["by"] else True)


def _order(m, sort: str, desc: bool) -> str:
    e, d = _sortkey(m, sort, desc)
    return f" ORDER BY {e} {'DESC' if d else 'ASC'}" if e else ""


def _sync_times() -> dict:
    if datadb.DIALECT != "mysql":
        return {}
    try:
        _, rows = _q("SELECT TABLE_NAME, TABLE_ROWS, COALESCE(UPDATE_TIME, CREATE_TIME) FROM information_schema.tables "
                     "WHERE table_schema = DATABASE()", max_rows=5000, seconds=20)
        return {r[0].lower(): (r[1], r[2]) for r in rows}
    except Exception:
        return {}


# ------------------------------------------------------------------ pages
@router.get("/lens", response_class=HTMLResponse)
def lens_page(request: Request):
    tok = request.cookies.get("rb_sess", "")
    if not (tok and store.get_user_by_session(tok)):
        return RedirectResponse("/?next=/lens", status_code=303)
    from . import vendor
    return HTMLResponse(vendor.localize(TEMPLATE.read_text(encoding="utf-8")),
                        headers={"Cache-Control": "no-store", "X-Frame-Options": "SAMEORIGIN", "Referrer-Policy": "same-origin"})


@router.get("/lens/api/catalog")
async def api_catalog(request: Request):
    ctx = _ctx(request)

    def work():
        views = visible_views(ctx)
        st = _sync_times()
        mods = {k: {"key": k, "title": t, "icon": i, "views": []} for k, t, i in MODULES}
        order = {v: n for n, v in enumerate(CATALOG)}
        for v in sorted(views, key=lambda x: order.get(x.lower(), 999)):
            cat = CATALOG.get(v.lower(), ("other", v, "", ""))
            if ctx.div:
                try:
                    if not meta(v)["div"]:
                        continue
                except Exception:
                    continue
            rows, at = st.get(v.lower(), (None, None))
            mods[cat[0]]["views"].append({"view": v, "title": cat[1], "note": cat[3], "rows": rows,
                                          "as_of": str(at or "")})
        audit(ctx.user, "catalog", views=len(views))
        return {"user": ctx.user.get("name"), "admin": ctx.admin, "division": ctx.div,
                "synced": str(datadb.last_sync() or ""), "modules": [m for m in mods.values() if m["views"]]}
    return await run_in_threadpool(work)


@router.get("/lens/api/meta/{view}")
async def api_meta(view: str, request: Request):
    ctx = _ctx(request)
    m = await run_in_threadpool(check_view, ctx, view)
    return {k: m[k] for k in ("view", "title", "module", "date", "note", "div")} | {
        "cols": [{k: c[k] for k in ("name", "kind", "role") if k in c} for c in m["cols"]]}


@router.get("/lens/api/rows/{view}")
async def api_rows(view: str, request: Request, f: str = "", q: str = "", sort: str = "", desc: int = 1,
                   page: int = 1, size: int = 50, cols: str = ""):
    ctx = _ctx(request)
    filters = _parse_filters(f)

    def work():
        m = check_view(ctx, view)
        sel = [c for c in cols.split("|") if c in m["by"]] if cols else [c["name"] for c in m["cols"]]
        sel = sel or [c["name"] for c in m["cols"]]
        w, p = where(ctx, m, filters, q)
        sz = max(1, min(PAGE_MAX, size))
        pg = max(1, page)
        t0 = time.time()
        off = (pg - 1) * sz
        ck = (m["view"], w, json.dumps(p, sort_keys=True, default=str), tuple(sel), sort, bool(desc), pg, sz)
        hit = _pages.get(ck)
        if hit and time.time() - hit[0] < 300:
            return dict(hit[1], seconds=round(time.time() - t0, 2), cached=True)
        e, d = _sortkey(m, sort, bool(desc))
        big = (m["view"].lower() in BIG_VIEWS)
        with ThreadPoolExecutor(2) as ex:
            fut_total = ex.submit(_count, m, w, p)
            thr = None
            if e and big and off < 5000:
                # wide tables without indexes: find the sort value at the page's last row with a narrow query first,
                # then sort only the rows on the right side of it (same rows, same order, far less to sort)
                try:
                    _, tr = _q(f"SELECT {e} FROM {_bq(m['view'])}{w} ORDER BY {e} {'DESC' if d else 'ASC'} LIMIT 1 OFFSET {off + sz - 1}", p, 1)
                    thr = tr[0][0] if tr else None
                except Exception:
                    thr = None
            total = fut_total.result()
        w2, p2 = w, dict(p)
        if thr is not None:
            w2 = (w + " AND " if w else " WHERE ") + f"{e} {'>=' if d else '<='} :_thr"
            p2["_thr"] = thr
        sql = (f"SELECT {', '.join(_bq(c) for c in sel)} FROM {_bq(m['view'])}{w2}"
               + (f" ORDER BY {e} {'DESC' if d else 'ASC'}" if e else "") + f" LIMIT {sz} OFFSET {off}")
        names, rows = _q(sql, p2, sz)
        res = {"cols": names, "rows": rows, "total": total, "page": pg, "size": sz}
        if len(_pages) > 300:
            _pages.clear()
        _pages[ck] = (time.time(), res)
        if pg == 1:
            audit(ctx.user, "view", view=m["view"], filters=filters, q=q, total=total)
        return {"cols": names, "rows": rows, "total": total, "page": pg, "size": sz, "seconds": round(time.time() - t0, 2)}
    return await run_in_threadpool(work)


@router.get("/lens/api/values/{view}")
async def api_values(view: str, request: Request, c: str, f: str = "", q: str = "", s: str = ""):
    ctx = _ctx(request)
    filters = _parse_filters(f)

    def work():
        m = check_view(ctx, view)
        if c not in m["by"]:
            raise HTTPException(400, "Unknown column.")
        w, p = where(ctx, m, filters, q, skip_col=c)
        if s:
            p["_s"] = "%" + s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            w += (" AND " if w else " WHERE ") + f"{_bq(c)} LIKE :_s"
        names, rows = _q(f"SELECT TRIM({_bq(c)}) AS v, COUNT(*) AS n FROM {_bq(m['view'])}{w} GROUP BY TRIM({_bq(c)}) "
                         f"ORDER BY n DESC LIMIT 150", p, 150, seconds=30)
        return {"values": rows}
    return await run_in_threadpool(work)


@router.get("/lens/api/export/{view}")
async def api_export(view: str, request: Request, f: str = "", q: str = "", sort: str = "", desc: int = 1, cols: str = ""):
    ctx = _ctx(request)
    filters = _parse_filters(f)

    def work():
        from openpyxl import Workbook
        from openpyxl.styles import Font
        m = check_view(ctx, view)
        sel = [c for c in cols.split("|") if c in m["by"]] if cols else [c["name"] for c in m["cols"]]
        sel = sel or [c["name"] for c in m["cols"]]
        w, p = where(ctx, m, filters, q)
        total = _count(m, w, p)
        if total > EXPORT_MAX:
            audit(ctx.user, "export_refused", view=m["view"], total=total)
            raise HTTPException(413, f"{total:,} rows match. Excel export is limited to {EXPORT_MAX:,} rows - please narrow the filter.")
        names, rows = _q(f"SELECT {', '.join(_bq(c) for c in sel)} FROM {_bq(m['view'])}{w}{_order(m, sort, bool(desc))}",
                         p, EXPORT_MAX, seconds=180)
        wb = Workbook(write_only=True)
        ws = wb.create_sheet(re.sub(r"[\\/*?:\[\]]", "-", m["title"])[:30] or "Data")
        b = Font(bold=True)
        from openpyxl.cell import WriteOnlyCell

        def bold(v):
            c = WriteOnlyCell(ws, value=v)
            c.font = b
            return c
        ws.append([bold(f"VENUS LENS · {m['title']} ({m['view']})")])
        desc_f = "; ".join(f"{x.get('c')} {x.get('op')} {x.get('v')}" for x in filters) or "none"
        ws.append([f"Filters: {desc_f}" + (f" · search: {q}" if q else "") + (f" · division {ctx.div}" if ctx.div else "")])
        ws.append([f"Exported by {ctx.user.get('name')} on {dt.datetime.now():%d-%m-%Y %H:%M} · {len(rows):,} rows · ERP replica, read-only"])
        ws.append([])
        ws.append([bold(n) for n in names])
        for r in rows:
            ws.append([("" if v is None else v) for v in r])
        bio = io.BytesIO()
        wb.save(bio)
        audit(ctx.user, "export", view=m["view"], filters=filters, q=q, rows=len(rows))
        return bio.getvalue(), m
    data, m = await run_in_threadpool(work)
    fn = f"LENS_{m['title'].replace(' ', '_')[:40]}_{dt.datetime.now():%Y%m%d_%H%M}.xlsx"
    fn = re.sub(r"[^A-Za-z0-9_.()-]", "", fn)
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{fn}"', "Cache-Control": "no-store"})


@router.get("/lens/api/find")
async def api_find(request: Request, v: str, kind: str = "any"):
    """Where does this document no. / party / item appear? One count per view and column."""
    ctx = _ctx(request)
    v = (v or "").strip()
    if len(v) < 2 or len(v) > 120:
        raise HTTPException(400, "Type at least 2 characters.")
    kinds = {"doc", "party", "item"} if kind == "any" else {kind}

    def one(view):
        m = check_view(ctx, view, quiet=True)
        if not m:
            return []
        cs = [c for c in m["cols"] if c.get("role") in kinds][:25]
        if not cs:
            return []
        w, p = where(ctx, m, [])
        p["_v"] = v
        any_ = " OR ".join(f"TRIM({_bq(c['name'])}) = :_v" for c in cs)
        sums = ", ".join(f"SUM(TRIM({_bq(c['name'])}) = :_v)" for c in cs)
        try:
            _, rows = _q(f"SELECT {sums} FROM {_bq(m['view'])}" + (w + " AND " if w else " WHERE ") + f"({any_})", p, 1, seconds=60)
        except Exception as e:
            log.warning("lens find in %s failed: %s", m["view"], e)
            return []
        return [{"view": m["view"], "title": m["title"], "module": m["module"], "col": c["name"], "role": c["role"], "count": int(n or 0)}
                for c, n in zip(cs, rows[0]) if n]

    def work():
        views = visible_views(ctx)
        with ThreadPoolExecutor(6) as ex:
            out = [h for hs in ex.map(one, views) for h in hs]
        audit(ctx.user, "find", value=v, kind=kind, hits=len(out))
        return {"value": v, "hits": sorted(out, key=lambda h: (-h["count"]))}
    return await run_in_threadpool(work)


# ------------------------------------------------------------------ module pages: KPI cards and charts
# kpi: (label, view, sql expression, unit, decimals, extra where, uses period?)
MODULE_KPIS = {
    "sales": [("Dispatch", "view_sale_invoice_pbi", "SUM(`SALES_QTY_MT`)", "MT", 1, "", True),
              ("Invoices", "view_sale_invoice_pbi", "COUNT(DISTINCT `SALE_VOUCHER_NO`)", "", 0, "", True),
              ("Customers billed", "view_sale_invoice_pbi", "COUNT(DISTINCT `PARTY_NAME`)", "", 0, "", True),
              ("Order intake", "view_sales_order_pbi", "SUM(`NET_ORDER_QTY`)/1000", "MT", 1, "", True),
              ("Open order book", "view_sales_order_pbi", "SUM(`PENDING_QTY`)/1000", "MT", 1,
               "`PENDING_QTY` > 0 AND (`CLOSED_STATUS` IS NULL OR TRIM(`CLOSED_STATUS`) IN ('', 'Partialy Cancelled'))", False),
              ("Quotations in period", "view_pending_qtns_eng_pbi", "COUNT(DISTINCT `VRNO`)", "", 0, "", True)],
    "production": [("Final production", "view_final_prod_pbi", "SUM(`QTYRECD_MT`)", "MT", 1, "`TNATURE` = 'PROD'", True),
                   ("Production entries", "view_final_prod_pbi", "COUNT(DISTINCT `VRNO`)", "", 0, "`TNATURE` = 'PROD'", True),
                   ("Job cards produced", "view_job_cardwise_prod_pbi", "COUNT(DISTINCT `JOBCARD_NO`)", "", 0, "", True),
                   ("Plants reporting", "view_final_prod_pbi", "COUNT(DISTINCT `PLANT_CODE`)", "", 0, "`TNATURE` = 'PROD'", True)],
    "scrap": [("Production", "view_job_card_scrap_pbi", "SUM(`Prod Qty KG`)/1000", "MT", 1, "", True),
              ("Scrap", "view_job_card_scrap_pbi", "SUM(`Scarp Qty`)/1000", "MT", 1, "", True),
              ("Scrap %", "view_job_card_scrap_pbi", "100*SUM(`Scarp Qty`)/NULLIF(SUM(`Prod Qty with Scrap`),0)", "%", 2, "", True),
              ("Job cards", "view_job_card_scrap_pbi", "COUNT(DISTINCT `Job Card No`)", "", 0, "", True)],
    "stores": [("Store issues", "view_issue_engine_pbi", "SUM(`VAL_ISSUED`)/100000", "₹ L", 2, "", True),
               ("Goods received", "view_item_ledger_pbi", "SUM(`VALRECD`)/100000", "₹ L", 2, "`TNATURE` = 'GRNI'", True),
               ("Items issued", "view_issue_engine_pbi", "COUNT(DISTINCT `ITEM_CODE`)", "", 0, "", True),
               ("Requisitions", "view_requisition_eng_pbi", "COUNT(DISTINCT `REQUISITION_NO`)", "", 0, "", True)],
    "purchase": [("Purchase orders", "view_purchase_order_ordi_pbi", "COUNT(DISTINCT `VRNO`)", "", 0, "", True),
                 ("PO suppliers", "view_purchase_order_ordi_pbi", "COUNT(DISTINCT `ACC_CODE`)", "", 0, "", True),
                 ("GRNs", "view_grn_pbi", "COUNT(DISTINCT `GRN_NO`)", "", 0, "", True),
                 ("GRN suppliers", "view_grn_pbi", "COUNT(DISTINCT `ACC_CODE`)", "", 0, "", True)],
    "accounts": [("Debit", "view_acc_tran_engine_pbi", "SUM(`DRAMT`)/10000000", "₹ Cr", 2, "", True),
                 ("Credit", "view_acc_tran_engine_pbi", "SUM(`CRAMT`)/10000000", "₹ Cr", 2, "", True),
                 ("Vouchers", "view_acc_tran_engine_pbi", "COUNT(DISTINCT `VRNO`)", "", 0, "", True)],
    "hr": [("Active employees", "view_emp_mast_pbi", "COUNT(*)", "", 0, "(`LEFT_DATE` IS NULL OR TRIM(`LEFT_DATE`) = '')", False),
           ("Joined in period", "view_emp_mast_pbi", "COUNT(*)", "", 0, "", "JOIN_DATE"),
           ("Left in period", "view_emp_mast_pbi", "COUNT(*)", "", 0, "", "LEFT_DATE")],
}
# chart: (title, kind month|top, view, value expr, unit, dimension column, extra where, date column override)
MODULE_CHARTS = {
    "sales": [("Dispatch by month", "month", "view_sale_invoice_pbi", "SUM(`SALES_QTY_MT`)", "MT", "", "", ""),
              ("Top customers", "top", "view_sale_invoice_pbi", "SUM(`SALES_QTY_MT`)", "MT", "PARTY_NAME", "", ""),
              ("Dispatch by product group", "top", "view_sale_invoice_pbi", "SUM(`SALES_QTY_MT`)", "MT", "ITEM_GROUP_NAME", "", "")],
    "production": [("Final production by month", "month", "view_final_prod_pbi", "SUM(`QTYRECD_MT`)", "MT", "", "`TNATURE` = 'PROD'", ""),
                   ("By plant", "top", "view_final_prod_pbi", "SUM(`QTYRECD_MT`)", "MT", "PLANT_CODE", "`TNATURE` = 'PROD'", ""),
                   ("By product group", "top", "view_final_prod_pbi", "SUM(`QTYRECD_MT`)", "MT", "ITEM_GROUP_NAME", "`TNATURE` = 'PROD'", "")],
    "scrap": [("Scrap % by month", "month", "view_job_card_scrap_pbi", "100*SUM(`Scarp Qty`)/NULLIF(SUM(`Prod Qty with Scrap`),0)", "%", "", "", ""),
              ("Scrap by process", "top", "view_job_card_scrap_pbi", "SUM(`Scarp Qty`)/1000", "MT", "Process Name", "", ""),
              ("Scrap by machine", "top", "view_job_card_scrap_pbi", "SUM(`Scarp Qty`)/1000", "MT", "Machine Name", "", "")],
    "stores": [("Store issues by month", "month", "view_issue_engine_pbi", "SUM(`VAL_ISSUED`)/100000", "₹ L", "", "", ""),
               ("Issues by department", "top", "view_issue_engine_pbi", "SUM(`VAL_ISSUED`)/100000", "₹ L", "DEPT_NAME", "", ""),
               ("Requisitions by department", "top", "view_requisition_eng_pbi", "COUNT(DISTINCT `REQUISITION_NO`)", "", "DEPARTMENT_NAME", "", "")],
    "purchase": [("Purchase orders by month", "month", "view_purchase_order_ordi_pbi", "COUNT(DISTINCT `VRNO`)", "", "", "", ""),
                 ("GRNs by month", "month", "view_grn_pbi", "COUNT(DISTINCT `GRN_NO`)", "", "", "", ""),
                 ("PO lines by type", "top", "view_purchase_order_ordi_pbi", "COUNT(*)", "lines", "TRANTYPE_NAME", "", "")],
    "accounts": [("Debit by month", "month", "view_acc_tran_engine_pbi", "SUM(`DRAMT`)/10000000", "₹ Cr", "", "", ""),
                 ("Vouchers by type", "top", "view_acc_tran_engine_pbi", "COUNT(DISTINCT `VRNO`)", "", "TCODE", "", "")],
    "hr": [("Active by department", "top", "view_emp_mast_pbi", "COUNT(*)", "people", "DEPT_CODE", "(`LEFT_DATE` IS NULL OR TRIM(`LEFT_DATE`) = '')", "-"),
           ("Active by plant", "top", "view_emp_mast_pbi", "COUNT(*)", "people", "PLANT_CODE", "(`LEFT_DATE` IS NULL OR TRIM(`LEFT_DATE`) = '')", "-"),
           ("Joined by month", "month", "view_emp_mast_pbi", "COUNT(*)", "people", "", "", "JOIN_DATE")],
}
_mod_cache: dict = {}


def _period(ctx, m, w0, extra, dcol, d1, d2):
    w, p = where(ctx, m, [])
    conds = [w[7:]] if w else []
    if extra:
        conds.append(extra)
    if dcol and dcol in m["by"]:
        e = dexpr(m, dcol)
        conds.append(f"{e} >= :_d1 AND {e} <= :_d2")
        p.update(_d1=d1.isoformat(), _d2=d2.isoformat())
    elif dcol:
        return None, None
    return (" WHERE " + " AND ".join(conds)) if conds else "", p


@router.get("/lens/api/module/{key}")
async def api_module(key: str, request: Request, d1: str = "", d2: str = ""):
    ctx = _ctx(request)
    try:
        a = dt.date.fromisoformat(d1) if d1 else dt.date.today().replace(day=1)
        b = dt.date.fromisoformat(d2) if d2 else dt.date.today()
    except ValueError:
        raise HTTPException(400, "Dates must be YYYY-MM-DD.")
    if b < a or (b - a).days > 3700:
        raise HTTPException(400, "Bad period.")

    def work():
        vis = {v.lower(): v for v in visible_views(ctx)}
        ck = (key, a, b, ctx.div, tuple(sorted(vis)))
        hit = _mod_cache.get(ck)
        if hit and time.time() - hit[0] < 600:
            return hit[1]

        def mview(view):
            real = vis.get(view)
            if not real:
                return None
            m = meta(real)
            if ctx.div and not m["div"]:
                return None
            return m

        def kpi(spec):
            label, view, expr, unit, dec, extra, per = spec
            m = mview(view)
            if not m:
                return None
            dcol = (m["date"] if per is True else (per if isinstance(per, str) else None))
            w, p = _period(ctx, m, "", extra, dcol, a, b)
            if w is None:
                return None
            try:
                _, rows = _q(f"SELECT {expr} FROM {_bq(m['view'])}{w}", p, 1)
            except Exception as e:
                log.warning("lens kpi %s failed: %s", label, e)
                return {"label": label, "error": True, "view": m["view"]}
            v = rows[0][0]
            return {"label": label, "value": float(v) if v is not None else 0, "unit": unit, "dec": dec, "view": m["view"],
                    "title": m["title"], "period": bool(per), "date": dcol or ""}

        def chart(spec):
            title, kind, view, expr, unit, dim, extra, dover = spec
            m = mview(view)
            if not m:
                return None
            dcol = None if dover == "-" else (dover or m["date"])
            if kind == "month":
                if not dcol or dcol not in m["by"]:
                    return None
                mb = b
                ma = (b.replace(day=1) - dt.timedelta(days=330)).replace(day=1) if (b - a).days < 330 else a.replace(day=1)
                w, p = _period(ctx, m, "", extra, dcol, ma, mb)
                e = dexpr(m, dcol)
                sql = f"SELECT DATE_FORMAT({e}, '%Y-%m') AS k, {expr} AS v FROM {_bq(m['view'])}{w} GROUP BY k ORDER BY k"
            else:
                if dim not in m["by"]:
                    return None
                w, p = _period(ctx, m, "", extra, dcol, a, b) if dcol else _period(ctx, m, "", extra, None, a, b)
                sql = f"SELECT TRIM({_bq(dim)}) AS k, {expr} AS v FROM {_bq(m['view'])}{w} GROUP BY k ORDER BY v DESC LIMIT 12"
            if w is None:
                return None
            try:
                _, rows = _q(sql, p, 400)
            except Exception as e:
                log.warning("lens chart %s failed: %s", title, e)
                return None
            return {"title": title, "kind": kind, "unit": unit, "view": m["view"], "dim": dim, "date": dcol or "",
                    "data": [[r[0] if r[0] not in (None, "") else "(blank)", float(r[1] or 0)] for r in rows if r[0] is not None or kind == "top"]}

        with ThreadPoolExecutor(6) as ex:
            ks = list(ex.map(kpi, MODULE_KPIS.get(key, [])))
            cs = list(ex.map(chart, MODULE_CHARTS.get(key, [])))
        out = {"key": key, "d1": a.isoformat(), "d2": b.isoformat(), "kpis": [k for k in ks if k], "charts": [c for c in cs if c]}
        _mod_cache[ck] = (time.time(), out)
        audit(ctx.user, "module", module=key, d1=a, d2=b)
        return out
    return await run_in_threadpool(work)
