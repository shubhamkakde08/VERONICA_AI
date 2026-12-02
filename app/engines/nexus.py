"""VENUS NEXUS - one cinematic command view of the whole company, from the ERP replica.

Reads aggregates only (GROUP BY queries) from the views already synced:
  VIEW_ITEM_LEDGER_PBI   sales value, store consumption, goods received, material flow (KG)
  VIEW_SALE_INVOICE_PBI  dispatch MT by customer / item group / month, latest invoices
  VIEW_ACC_MAST_PBI      customer state / country (joined on PARTY_NAME = ACC_NAME)
  VIEW_FINAL_PROD_PBI    final production MT by day and plant
  VIEW_REJECTION_PBI     rejection MT by plant
  VIEW_SALES_ORDER_PBI   order intake by month, open order book by due month and country
Nothing is written anywhere. Division lock is applied in SQL."""
from __future__ import annotations

import datetime as dt
import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import config, datadb

ENGINE = "nexus"
TEMPLATE = Path(__file__).resolve().parent.parent / "templates" / "dashboards" / "nexus_v1.html"
V = {"ledger": "VIEW_ITEM_LEDGER_PBI", "inv": "VIEW_SALE_INVOICE_PBI", "acc": "VIEW_ACC_MAST_PBI",
     "prod": "VIEW_FINAL_PROD_PBI", "rej": "VIEW_REJECTION_PBI", "so": "VIEW_SALES_ORDER_PBI"}
STATE_FIX = {"TS": "TG", "OD": "OR", "CG": "CT", "UK": "UT", "UA": "UT", "TL": "TG", "PY": "PY", "DN": "DN", "DD": "DD"}


class EngineError(Exception):
    pass


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _cols(t, allowed):
    info = datadb.describe_tables([t], allowed)[0]
    if info.get("error"):
        return None
    return {c["name"].upper(): (c["name"], c.get("type", "")) for c in info["columns"]}


def _where(t, cols, name, d1, d2, allowed):
    from .scrap_mis import _date_filter
    real, typ = cols[name.upper()]
    return _date_filter(t, real, typ, d1, d2, allowed)[0]


def _q(sql, allowed, n=200000):
    return datadb.run_select(sql, allowed, max_rows=n, timeout=config.ENGINE_QUERY_TIMEOUT_SECONDS)["rows"]


def _div(cols, one, *names):
    if one not in ("U1", "U2", "U3"):
        return ""
    for n in names:
        if n.upper() in cols:
            return f" AND TRIM(`{cols[n.upper()][0]}`) = '{one}'"
    raise EngineError(f"no division column - the {one}-only view cannot be applied")


def _ledger(d1, d2, allowed, one):
    t = V["ledger"]
    c = _cols(t, allowed)
    if not c:
        return None
    w = _where(t, c, "VRDATE", d1, d2, allowed) + _div(c, one, "DIV_CODE")
    flows = _q(f"SELECT TNATURE, ITEM_NATURE, SUM(CASE WHEN UM='KG' THEN QTYRECD ELSE 0 END), SUM(CASE WHEN UM='KG' THEN QTYISSUED ELSE 0 END), "
               f"SUM(VALRECD), SUM(VALISSUED), SUM(TAX_ONAMOUNT), COUNT(*) FROM `{t}` WHERE {w} GROUP BY TNATURE, ITEM_NATURE", allowed)
    month = _q(f"SELECT DATE_FORMAT(VRDATE,'%Y-%m'), SUM(CASE WHEN TNATURE='SALE' THEN TAX_ONAMOUNT ELSE 0 END), "
               f"SUM(CASE WHEN TNATURE='ISSI' THEN VALISSUED ELSE 0 END), SUM(CASE WHEN TNATURE='GRNI' THEN VALRECD ELSE 0 END) "
               f"FROM `{t}` WHERE {w} GROUP BY 1 ORDER BY 1", allowed)
    dept = _q(f"SELECT DEPT_CODE, SUM(VALISSUED) FROM `{t}` WHERE {w} AND TNATURE='ISSI' GROUP BY DEPT_CODE ORDER BY 2 DESC LIMIT 12", allowed)
    return {"flows": [[a or "", b or "", _f(x), _f(y), _f(p), _f(q), _f(s), int(n)] for a, b, x, y, p, q, s, n in flows],
            "month": [[m, _f(a), _f(b), _f(g)] for m, a, b, g in month],
            "dept": [[d or "(blank)", _f(v)] for d, v in dept]}


def _invoices(d1, d2, allowed, one):
    from .scrap_mis import _day
    t = V["inv"]
    c = _cols(t, allowed)
    if not c:
        return None
    w = _where(t, c, "SALE_DATE", d1, d2, allowed) + _div(c, one, "DIVISION_CODE")
    rows = _q(f"SELECT TRIM(PARTY_NAME), ITEM_GROUP_NAME, SALE_DATE, SUM(SALES_QTY_MT), COUNT(*) FROM `{t}` WHERE {w} "
              f"GROUP BY TRIM(PARTY_NAME), ITEM_GROUP_NAME, SALE_DATE", allowed)
    cust: dict = {}
    month: dict = {}
    for p, g, d, mt, n in rows:
        day = _day(d)
        if not day or not (d1 <= day <= d2):
            continue
        k = (p or "(blank)", g or "(blank)")
        cust[k] = cust.get(k, 0) + _f(mt)
        m = f"{day:%Y-%m}"
        month[m] = month.get(m, 0) + _f(mt)
    last = _q(f"SELECT SALE_DATE, TRIM(PARTY_NAME), ITEM_GROUP_NAME, FINAL_GRADE, SUM(SALES_QTY_MT), SALE_VOUCHER_NO FROM `{t}` WHERE {w} "
              f"GROUP BY SALE_VOUCHER_NO, SALE_DATE, TRIM(PARTY_NAME), ITEM_GROUP_NAME, FINAL_GRADE", allowed)
    last = sorted(((_day(a), b, g, gr, _f(mt), v) for a, b, g, gr, mt, v in last if _day(a)), key=lambda r: (r[0], r[5]), reverse=True)[:40]
    return {"cust": [[p, g, round(v, 4)] for (p, g), v in cust.items() if v],
            "month": sorted([[m, round(v, 3)] for m, v in month.items()]),
            "last": [[f"{d:%Y-%m-%d}", b, g or "", (gr or "").strip(), round(mt, 3)] for d, b, g, gr, mt, v in last]}


def _geo(names, allowed):
    t = V["acc"]
    c = _cols(t, allowed)
    if not c or not names:
        return {}
    rows = _q(f"SELECT TRIM(ACC_NAME), STATE_CODE, COUNTRY, CITY FROM `{t}` WHERE ACC_NAME IS NOT NULL", allowed, 60000)
    out: dict = {}
    want = {n.upper() for n in names}
    for n, s, co, ci in rows:
        k = (n or "").upper()
        if k not in want:
            continue
        s = (s or "").strip().upper()
        co = (co or "").strip().upper()
        cur = out.get(k)
        score = (2 if s and s.isalpha() else 0) + (1 if co else 0)
        if not cur or score > cur[3]:
            out[k] = [STATE_FIX.get(s, s) if s.isalpha() else "", co, (ci or "").strip().title(), score]
    return {k: v[:3] for k, v in out.items()}


def _production(d1, d2, allowed, one):
    from .scrap_mis import _day
    t = V["prod"]
    c = _cols(t, allowed)
    if not c:
        return None
    w = _where(t, c, "VRDATE", d1, d2, allowed) + _div(c, one, "DIV_CODE")
    rows = _q(f"SELECT VRDATE, PLANT_CODE, ITEM_GROUP_NAME, SUM(QTYRECD_MT) FROM `{t}` WHERE {w} AND TNATURE='PROD' GROUP BY VRDATE, PLANT_CODE, ITEM_GROUP_NAME", allowed)
    day: dict = {}
    plant: dict = {}
    grp: dict = {}
    month: dict = {}
    for d, p, g, mt in rows:
        x = _day(d)
        if not x or not (d1 <= x <= d2):
            continue
        v = _f(mt)
        day[x.isoformat()] = day.get(x.isoformat(), 0) + v
        plant[p or "(blank)"] = plant.get(p or "(blank)", 0) + v
        grp[g or "(blank)"] = grp.get(g or "(blank)", 0) + v
        month[f"{x:%Y-%m}"] = month.get(f"{x:%Y-%m}", 0) + v
    rej: dict = {}
    t2 = V["rej"]
    c2 = _cols(t2, allowed)
    if c2 and "PRODUCTION QTY (MT)" in c2:
        w2 = _where(t2, c2, "VRDATE", d1, d2, allowed) + _div(c2, one, "DIV_CODE")
        for d, p, mt in _q(f"SELECT VRDATE, PLANT_CODE, SUM(`{c2['PRODUCTION QTY (MT)'][0]}`) FROM `{t2}` WHERE {w2} GROUP BY VRDATE, PLANT_CODE", allowed):
            x = _day(d)
            if x and d1 <= x <= d2:
                rej[p or "(blank)"] = rej.get(p or "(blank)", 0) + _f(mt)
    return {"day": sorted([[k, round(v, 3)] for k, v in day.items()]), "plant": plant, "rej": rej,
            "grp": sorted(grp.items(), key=lambda kv: -kv[1]), "month": sorted([[k, round(v, 3)] for k, v in month.items()])}


def _orders(d1, d2, allowed, one):
    from .scrap_mis import _day
    t = V["so"]
    c = _cols(t, allowed)
    if not c:
        return None
    dv = _div(c, one, "DIVISION_CODE")
    book = _q(f"SELECT DUE_DATE, COUNTRY, SUM(PENDING_QTY) FROM `{t}` WHERE PENDING_QTY > 0 AND (CLOSED_STATUS IS NULL OR TRIM(CLOSED_STATUS) IN ('','Partialy Cancelled')){dv} "
              f"GROUP BY DUE_DATE, COUNTRY", allowed)
    today = dt.date.today()
    due: dict = {}
    ctry: dict = {}
    over = 0.0
    for d, co, q in book:
        x = _day(d)
        mt = _f(q) / 1000
        co = (co or "").strip().upper() or "UNKNOWN"
        co = "INDIA" if co in ("IN", "INDIA") else co
        ctry[co] = ctry.get(co, 0) + mt
        if not x:
            continue
        if x < today:
            over += mt
        k = f"{x:%Y-%m}"
        due[k] = due.get(k, 0) + mt
    w = _where(t, c, "SALES_ORDER_DATE", d1, d2, allowed) + dv
    intake: dict = {}
    for d, q in _q(f"SELECT SALES_ORDER_DATE, SUM(NET_ORDER_QTY) FROM `{t}` WHERE {w} GROUP BY SALES_ORDER_DATE", allowed):
        x = _day(d)
        if x and d1 <= x <= d2:
            intake[f"{x:%Y-%m}"] = intake.get(f"{x:%Y-%m}", 0) + _f(q) / 1000
    return {"due": sorted([[k, round(v, 3)] for k, v in due.items()]), "country": sorted(([k, round(v, 3)] for k, v in ctry.items() if v > 0), key=lambda r: -r[1]),
            "overdue": round(over, 3), "open": round(sum(v for v in ctry.values() if v > 0), 3),
            "intake": sorted([[k, round(v, 3)] for k, v in intake.items()])}


def run(skill: dict, from_date: str, to_date: str, allowed: list[str], division: str = "BOTH",
        plants: list[str] | None = None) -> dict:
    from .final_production import period_label
    if plants:
        raise EngineError("VENUS NEXUS is company-wide; it is not available for plant-limited logins.")
    d1, d2 = sorted([dt.date.fromisoformat(from_date), dt.date.fromisoformat(to_date)])
    one = (division or "BOTH").upper()
    with ThreadPoolExecutor(5) as ex:
        fl = ex.submit(_ledger, d1, d2, allowed, one)
        fi = ex.submit(_invoices, d1, d2, allowed, one)
        fp = ex.submit(_production, d1, d2, allowed, one)
        fo = ex.submit(_orders, d1, d2, allowed, one)
        led, inv, prod, so = fl.result(), fi.result(), fp.result(), fo.result()
    if not any((led, inv, prod, so)):
        raise EngineError("None of the source views are in the ERP replica yet.")
    geo = _geo({p for p, g, v in (inv or {}).get("cust", [])}, allowed) if inv else {}
    label = period_label(d1, d2)
    data = {"label": label, "d1": d1.isoformat(), "d2": d2.isoformat(), "lock": one if one in ("U1", "U2", "U3") else "",
            "built": dt.datetime.now().strftime("%d-%m-%Y %H:%M"), "ledger": led, "inv": inv, "geo": geo, "prod": prod, "so": so}

    fl = {(a, b): r for r in (led or {}).get("flows", []) for a, b in [(r[0], r[1])]}
    sale_v = sum(r[6] for r in (led or {}).get("flows", []) if r[0] == "SALE")
    iss_v = sum(r[5] for r in (led or {}).get("flows", []) if r[0] == "ISSI")
    grn_v = sum(r[4] for r in (led or {}).get("flows", []) if r[0] == "GRNI")
    disp = sum(v for _, _, v in (inv or {}).get("cust", []))
    pmt = sum((prod or {}).get("plant", {}).values())
    kp = [{"label": "Sales value", "value": round(sale_v / 1e7, 2), "unit": "₹ Cr", "format": "number", "group": "Company"},
          {"label": "Dispatch", "value": round(disp, 1), "unit": "MT", "format": "number", "group": "Company"},
          {"label": "Final production", "value": round(pmt, 1), "unit": "MT", "format": "number", "group": "Company"},
          {"label": "Open order book", "value": round((so or {}).get("open", 0), 1), "unit": "MT", "format": "number", "group": "Company"},
          {"label": "Store consumption", "value": round(iss_v / 1e7, 2), "unit": "₹ Cr", "format": "number", "group": "Company"},
          {"label": "Goods received", "value": round(grn_v / 1e7, 2), "unit": "₹ Cr", "format": "number", "group": "Company"}]
    js = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str).replace("</", "<\\/")
    t = TEMPLATE.read_text(encoding="utf-8")
    i = t.find("<script")
    page = (t[:i] + f'<script id="nx-data">window.NX={js};</script>\n' + t[i:]).encode("utf-8")
    checks = [{"check": f"{n} read", "ok": bool(x)} for n, x in (("Item ledger", led), ("Sale invoices", inv), ("Final production", prod), ("Sales orders", so))]
    res = {"columns": ["KPI", "Value", "Unit"], "rows": [[k["label"], k["value"], k["unit"]] for k in kp], "row_count": len(kp), "truncated": False, "sql": ""}
    return {"label": label, "prev_label": "", "unit": "", "results": {"nx": res},
            "sections": [{"result_id": "nx", "title": f"VENUS NEXUS — {label}", "grand_total": False}], "kpis": kp,
            "summary": {k["label"]: f'{k["value"]} {k["unit"]}' for k in kp}, "files": {"dashboard": page},
            "checks": checks, "sql": "", "row_counts": {"nx": len(kp)}}
