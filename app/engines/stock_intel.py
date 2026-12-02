"""Stock Management Intelligence - item ledger analytics from VIEW_ITEM_LEDGER_PBI.

The view has one row per stock movement line (GRN, store issue, issue to WIP, production, rejection,
transfers, sales, adjustments ...). The page (stock_intel_v1.html) does all analytics in the browser:
ABC / XYZ / FSN, consumption forecast, purchase price variation, inspection lag, batch trace,
valuation reconciliation, anomaly checks, priority engine, offline assistant, Excel / HTML exports.

Here: read the period + the same-length previous period (for the "vs previous" figures), apply the user's
division lock on the server, pack the lines in the page's compact format, and compute a few KPI cards,
tables and totals checks for chat."""
from __future__ import annotations

import datetime as dt
import json
import math
import re
from pathlib import Path

from .. import config, datadb

ENGINE = "stock_intel"
DEFAULT_SOURCE = "VIEW_ITEM_LEDGER_PBI"
TEMPLATE = Path(__file__).resolve().parent.parent / "templates" / "dashboards" / "stock_intel_v1.html"
MAX_LINES = 450_000                       # current + previous period together; beyond this the page gets too heavy


class EngineError(Exception):
    pass


# page key -> view column
STR = {"tc": "TCODE", "tn": "TNATURE", "vr": "VRNO", "div": "DIV_CODE", "odiv": "OTHER_DIV_CODE", "ic": "ITEM_CODE",
       "inm": "ITEM_NAME", "gr": "OLDITEM_CODE", "um": "UM", "cc": "COST_CODE", "dp": "DEPT_CODE", "plc": "PLANT_CODE",
       "eq": "EQPT_CODE", "gd": "GODOWN_CODE", "bt": "BATCHNO", "ig": "ITEM_GROUP_NAME", "nat": "ITEM_NATURE",
       "cls": "ITEM_CLASS", "aum": "AUM", "rm": "REMARK", "ord": "ORDER_VRNO", "ind": "INDENT_VRNO",
       "ins": "INSPECTEDBY", "mk": "MAKE_CODE", "st": "STOCK_TYPE"}
NUM = {"sl": "SLNO", "qr": "QTYRECD", "qi": "QTYISSUED", "aqr": "AQTYRECD", "aqi": "AQTYISSUED", "nqr": "NQTYRECD",
       "nqi": "NQTYISSUED", "q4": "QTY4", "vrc": "VALRECD", "vis": "VALISSUED", "dr": "DRAMT", "cr": "CRAMT",
       "tx": "TAX_ONAMOUNT", "ta": "TAX_AMOUNT", "trt": "TAX_RATE", "rt": "RATE", "prt": "PARTYRATE"}
NUL = {"pq": "PARTYQTY", "qb": "QTYBILLED", "rq": "REACHEDQTY"}
DTS = {"idt": "INSPECTEDDATE", "vdt": "VALUATION_DATE"}
AF = [f"AFIELD{i}" for i in range(1, 19)]


def _k(s) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


def div_of(v) -> str:
    s = str(v or "").upper().strip()
    m = re.search(r"U\s*-?\s*([123])\b", s)
    return "U" + m.group(1) if m else ""


def _serial(v) -> float | None:
    """Excel-style day number (days since 1899-12-30, fraction = time) - what the page works in."""
    if v in (None, ""):
        return None
    if isinstance(v, dt.datetime):
        return (v - dt.datetime(1899, 12, 30)).total_seconds() / 86400
    if isinstance(v, dt.date):
        return float((v - dt.date(1899, 12, 30)).days)
    from .scrap_mis import _day
    d = _day(v)
    return float((d - dt.date(1899, 12, 30)).days) if d else None


def _n(v) -> float:
    if v in (None, ""):
        return 0.0
    try:
        f = float(v)
        return 0.0 if math.isnan(f) else f
    except (TypeError, ValueError):
        try:
            return float(re.sub(r"[,\s]", "", str(v)))
        except ValueError:
            return 0.0


def _r(v: float, nd: int = 4):
    v = round(v, nd)
    return int(v) if float(v).is_integer() else v


def resolve(source: str, allowed: list[str]) -> tuple[dict, list[str], dict]:
    info = datadb.describe_tables([source], allowed)[0]
    if info.get("error"):
        raise EngineError(f"{source} is not in the ERP replica yet (waiting for the Oracle -> MySQL sync)."
                          if "not found" in info["error"] else f"{source} {info['error']}")
    real = {_k(c["name"]): c for c in info["columns"]}
    want = {**STR, **NUM, **NUL, **DTS, "t": "VRDATE", **{a: a for a in AF}}
    cols = {key: real[_k(name)]["name"] for key, name in want.items() if _k(name) in real}
    for need in ("t", "tn", "ic"):
        if need not in cols:
            raise EngineError(f"{source}: column {want[need]} not found.")
    types = {c["name"]: c.get("type", "") for c in info["columns"]}
    return cols, [c["name"] for c in info["columns"]], types


def fetch(source, cols, types, d1, d2, allowed):
    from .scrap_mis import _date_filter, _day
    where, how = _date_filter(source, cols["t"], types.get(cols["t"], ""), d1, d2, allowed)
    keys = list(cols)
    sql = f"SELECT {', '.join('`' + cols[k] + '`' for k in keys)} FROM `{source}`" + (f" WHERE {where}" if where else "")
    res = datadb.run_select(sql, allowed, max_rows=MAX_LINES + 1, timeout=config.ENGINE_QUERY_TIMEOUT_SECONDS)
    if res.get("truncated") or len(res["rows"]) > MAX_LINES:
        raise EngineError(f"More than {MAX_LINES:,} ledger lines in this period - please choose a shorter period.")
    out, bad = [], 0
    for r in res["rows"]:
        d = dict(zip(keys, r))
        day = _day(d["t"])
        if day is None:
            bad += 1
            continue
        if d1 <= day <= d2:
            d["_day"] = day
            out.append(d)
    return out, sql, where, how, bad


def pack(rows: list[dict]) -> dict:
    D, C = {}, {}
    C["t"] = [(r["_day"] - dt.date(1899, 12, 30)).days for r in rows]
    for k in STR:
        ix: dict = {}
        C[k] = [ix.setdefault("" if r.get(k) is None else re.sub(r"\s+", " ", str(r[k]).strip()), len(ix)) for r in rows]
        D[k] = list(ix)
    for k in NUM:
        C[k] = [_r(_n(r.get(k))) for r in rows]
    for k in NUL:
        C[k] = [None if r.get(k) in (None, "") else _r(_n(r[k])) for r in rows]
    for k in DTS:
        C[k] = [(lambda s: None if s is None else _r(s, 6))(_serial(r.get(k))) for r in rows]
    af = []
    for r in rows:
        a = [_r(_n(r.get(x)), 2) for x in AF]
        af.append(a if any(a) else 0)
    C["af"] = af
    return {"n": len(rows), "D": D, "C": C}


def fill_rates(source, all_cols, where, allowed) -> dict:
    if not where:
        return {}
    sel = ", ".join(["COUNT(*)"] + [f"COUNT(NULLIF(TRIM(`{c}`),''))" for c in all_cols])
    try:
        r = datadb.run_select(f"SELECT {sel} FROM `{source}` WHERE {where}", allowed, max_rows=2,
                              timeout=config.ENGINE_QUERY_TIMEOUT_SECONDS)["rows"][0]
        n = int(r[0] or 0)
        return {c: round(int(v or 0) / n, 6) if n else 0 for c, v in zip(all_cols, r[1:])}
    except Exception:
        return {}


def page(rows_all: list[dict], init: dict) -> bytes:
    data = json.dumps(pack(rows_all), ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    ini = json.dumps(init, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    inj = f'<script id="smi-data">window.__INIT={ini};window.__DATA={data};</script>\n'
    t = TEMPLATE.read_text(encoding="utf-8")
    i = t.find("<script")                     # before the theme / library scripts, so they can read __INIT
    return (t[:i] + inj + t[i:]).encode("utf-8")


def run(skill: dict, from_date: str, to_date: str, allowed: list[str], division: str = "BOTH",
        plants: list[str] | None = None) -> dict:
    from .final_production import period_label
    st = json.loads(skill.get("sql_template") or "{}")
    source = st.get("source") or DEFAULT_SOURCE
    d1, d2 = sorted([dt.date.fromisoformat(from_date), dt.date.fromisoformat(to_date)])
    if plants:
        raise EngineError("Stock Intelligence is not available for plant-limited logins yet "
                          "(the item ledger carries plant codes, not your plant names).")
    cols, all_cols, types = resolve(source, allowed)
    one = (division or "BOTH").upper()
    if one in ("U1", "U2") and "div" not in cols:
        raise EngineError(f"{source} has no DIV_CODE column, so the {one}-only view cannot be applied.")
    raw, sql, where, how, bad = fetch(source, cols, types, d1, d2, allowed)
    n = (d2 - d1).days + 1
    p2 = d1 - dt.timedelta(days=1)
    p1 = p2 - dt.timedelta(days=n - 1)
    try:
        prv = fetch(source, cols, types, p1, p2, allowed)[0]
    except EngineError:
        prv = []
    if one in ("U1", "U2"):
        raw = [r for r in raw if div_of(r.get("div")) == one]
        prv = [r for r in prv if div_of(r.get("div")) == one]
    if not raw:
        raise EngineError(f"No item ledger lines in {source} for {period_label(d1, d2)}"
                          + (f" ({one} only)" if one in ("U1", "U2") else "") + ".")
    label = period_label(d1, d2)
    lock = f"{one} only" if one in ("U1", "U2") else ""

    tn = lambda r: str(r.get("tn") or "").strip()
    iss = sum(_n(r.get("vis")) for r in raw if tn(r) == "ISSI")
    grn = sum(_n(r.get("vrc")) for r in raw if tn(r) == "GRNI")
    piss = sum(_n(r.get("vis")) for r in prv if tn(r) == "ISSI")
    pgrn = sum(_n(r.get("vrc")) for r in prv if tn(r) == "GRNI")
    items = len({r.get("ic") for r in raw})
    bat = len({str(r.get("bt")).strip() for r in raw if r.get("bt") and not re.fullmatch(r"(?i)n\.?\s*d\.?|stock|na|nil|-+|0", str(r.get("bt")).strip())})
    L = lambda v: round(v / 1e5, 2)

    checks = [("Every ledger line has a readable date", bad == 0)]
    if where and one not in ("U1", "U2") and "vis" in cols:          # totals check only when nothing was filtered out on the server
        try:
            r = datadb.run_select(f"SELECT COUNT(*), SUM(CASE WHEN `{cols['tn']}`='ISSI' THEN `{cols['vis']}` ELSE 0 END) "
                                  f"FROM `{source}` WHERE {where}", allowed, max_rows=2, timeout=config.ENGINE_QUERY_TIMEOUT_SECONDS)
            n_sql, v_sql = int(r["rows"][0][0] or 0), float(r["rows"][0][1] or 0)
            checks.append(("Line count = direct SQL COUNT(*) of the view", n_sql == len(raw) + bad))
            checks.append(("Store issue value = direct SQL SUM(VALISSUED) where TNATURE = ISSI", abs(iss - v_sql) < 1))
        except Exception:
            pass

    def res(columns, data):
        return {"columns": columns, "rows": data, "row_count": len(data), "truncated": False, "sql": sql}

    mix: dict = {}
    for r in raw:
        a = mix.setdefault(tn(r) or "(blank)", [0, 0.0, 0.0])
        a[0] += 1
        if str(r.get("um") or "").strip().upper() == "KG":
            a[1] += _n(r.get("qr"))
            a[2] += _n(r.get("qi"))
    dep: dict = {}
    for r in raw:
        if tn(r) == "ISSI":
            k = str(r.get("dp") or "(blank)").strip()
            dep[k] = dep.get(k, 0.0) + _n(r.get("vis"))
    results = {
        "si_mix": res(["Transaction", "Lines", "KG in (MT)", "KG out (MT)"],
                      [[k, v[0], round(v[1] / 1000, 3), round(v[2] / 1000, 3)] for k, v in sorted(mix.items(), key=lambda kv: -kv[1][0])]),
        "si_dept": res(["Department", "Store issue value (₹ Lakh)", "Share %"],
                       [[k, L(v), round(v / iss * 100, 2) if iss else 0] for k, v in sorted(dep.items(), key=lambda kv: -kv[1])[:20]]),
    }
    sections = [{"result_id": "si_mix", "title": f"Movement mix — {label}" + (f" ({lock})" if lock else ""), "grand_total": False},
                {"result_id": "si_dept", "title": f"Top departments by store issue value — {label}", "grand_total": False,
                 "column_formats": {"Share %": "percent"},
                 "chart": {"type": "bar", "x": "Department", "y": ["Store issue value (₹ Lakh)"], "title": "Store issues by department"}}]

    def card(lbl, v, prev=None, unit=None, better=None):
        c = {"label": lbl, "value": v, "format": "number", "group": "Stock intelligence"}
        if unit:
            c["unit"] = unit
        if prev is not None and prv:
            c["previous"], c["previous_label"] = prev, "vs previous period"
        if better:
            c["better"] = better
        return c

    kp = [card("Store consumption", L(iss), L(piss), "₹ Lakh"), card("Goods received", L(grn), L(pgrn), "₹ Lakh"),
          card("Ledger lines", len(raw), len(prv)), card("Items moved", items), card("Batches", bat)]
    init = {"file": f"VERONICA live · {source} · {label}" + (f" · {lock}" if lock else ""),
            "cols": all_cols, "fill": fill_rates(source, all_cols, where, allowed), "nraw": len(raw),
            "dmin": (p1 - dt.date(1899, 12, 30)).days if prv else (d1 - dt.date(1899, 12, 30)).days,
            "dmax": (d2 - dt.date(1899, 12, 30)).days,
            "d1": (d1 - dt.date(1899, 12, 30)).days, "d2": (d2 - dt.date(1899, 12, 30)).days, "per": "", "live": 1}
    return {"label": label, "prev_label": f"{p1:%d-%m-%Y} to {p2:%d-%m-%Y}", "unit": "₹ Lakh",
            "columns_used": {k: v for k, v in cols.items()},
            "results": results, "sections": sections, "kpis": kp,
            "summary": {"period": label, "lock": lock or "none", "lines": len(raw), "store_issue_lakh": L(iss),
                        "grn_lakh": L(grn), "items": items, "batches": bat, "date_filter": how},
            "files": {"dashboard": page(sorted(prv + raw, key=lambda r: r["_day"]), init)},
            "checks": [{"check": c, "ok": ok} for c, ok in checks], "sql": sql,
            "row_counts": {k: v["row_count"] for k, v in results.items()}}
