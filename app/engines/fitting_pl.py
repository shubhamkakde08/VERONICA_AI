"""Fitting Trading P&L (U3 trading fittings, godown GOLIA) - same logic as the Excel 'Fitting Trading P&L':

    Profit / (Loss) = Closing stock + Sales - Purchase - Opening stock        (values)

  * Purchase = GRN of trading fittings in the month: VIEW_GRN_PBI, GODOWN_CODE = GOLIA, item codes H...
               qty Kg = AQTYRECD, Nos = QTYRECD, value = MAT_VALU (Nos x rate, basic)       [= 'Fitting GRN' report]
  * Sales    = VIEW_ITEM_LEDGER_PBI, TNATURE = SALE, GODOWN_CODE = GOLIA, item codes H...
               Kg = AQTYISSUED, Nos = QTYISSUED, value = AFIELD1 (material amount, basic)   [= 'Fitting Sale' report]
  * Closing  = item-wise fitting stock (Nos, Kg) at month end, valued Nos x GRN rate; no GRN rate -> the item's
               previous GRN rate in VIEW_GRN_PBI. Source: the ERP stock view when it is in the replica (saved as the
               month's snapshot), or the uploaded 'Stock Sheet Fitting - Itemwise' Excel of that month.
  * Opening  = previous month's closing snapshot. If it was never saved: estimated = closing - all GOLIA movements of
               the month (item ledger), at the same rates, and flagged as an estimate.
Item type: ERP item class (ELB, TEE, FLG ...) or the stock sheet's 'Item Class Name'; CS = codes HC, SS = HS / HU."""
from __future__ import annotations

import base64
import datetime as dt
import io
import json
import re
from pathlib import Path

from .. import config, datadb

ENGINE = "fitting_pl"
TEMPLATE = Path(__file__).resolve().parent.parent / "templates" / "dashboards" / "fitting_pl_v1.html"
SNAP_DIR = config.BASE_DIR / "data" / "fitting_stock"
GRN_V, LEDGER_V = "VIEW_GRN_PBI", "VIEW_ITEM_LEDGER_PBI"
STOCK_VIEWS = ["VIEW_WIP_STOCK_PBI", "VIEW_STOCK_PBI", "VIEW_STOCK", "VIEW_FITTING_STOCK_PBI", "VIEW_STOCK_FITTING_PBI"]
GODOWN = "GOLIA"
CLASS_CODE = {"ELB": "Elbow", "TEE": "Tee", "FLG": "Flange", "RED": "Reducer", "NIP": "Nipple", "COUP": "Coupling",
              "STUB": "Stub End", "STB": "Stub End", "CAP": "Cap", "SOCK": "Sockolet", "WELD": "Weldolet",
              "SSMIS": "Misc Fittings", "CSMIS": "Misc Fittings", "BOLT": "Bolt", "NUT": "Nut", "WASH": "Washer",
              "GASK": "Gasket"}
CLASS_NAME = {"ELBOW": "Elbow", "TEE": "Tee", "FLANGE": "Flange", "REDUCER": "Reducer", "NIPPLE": "Nipple",
              "COUPLING": "Coupling", "STUB END": "Stub End", "CAP/END-CAP": "Cap", "SOCKOLET": "Sockolet",
              "WELDOLET": "Weldolet", "CS MISC FITT": "Misc Fittings", "SS MISC FITT": "Misc Fittings",
              "BOLT": "Bolt", "NUT": "Nut", "WASHER": "Washer", "GASKET": "Gasket", "GASKET RUBBER": "Gasket"}
KW = [("Stub End", r"STUB"), ("Elbow", r"ELBOW"), ("Tee", r"\bTEE\b|CROSS"), ("Reducer", r"REDUC"),
      ("Cap", r"\bCAP\b|END[- ]?CAP"), ("Coupling", r"COUPL"), ("Nipple", r"NIPP?LE|SWAGE"), ("Sockolet", r"SOCKOLET"),
      ("Weldolet", r"WELDOLET"), ("Flange", r"FLANGE"), ("Bolt", r"\bBOLT"), ("Nut", r"\bNUTS?\b"),
      ("Washer", r"WASHER"), ("Gasket", r"GASKET")]
ORDER = ["Flange", "Elbow", "Tee", "Reducer", "Stub End", "Nipple", "Coupling", "Cap", "Sockolet", "Weldolet",
         "Bolt", "Nut", "Washer", "Gasket", "Misc Fittings"]


class EngineError(Exception):
    pass


def parent(code: str) -> str:
    c = (code or "").upper()
    return "CS Fittings" if c.startswith("HC") else ("SS Fittings" if c.startswith(("HS", "HU")) else "Other Fittings")


def _kw(name: str) -> str:
    u = (name or "").upper()
    for k, rx in KW:
        if re.search(rx, u):
            return k
    return "Misc Fittings"


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        try:
            return float(re.sub(r"[,\s]", "", str(v)))
        except ValueError:
            return 0.0


def _q(sql, allowed, n=200_000):
    return datadb.run_select(sql, allowed, max_rows=n, timeout=config.ENGINE_QUERY_TIMEOUT_SECONDS)


def _months(d1: dt.date):
    m1 = d1.replace(day=1)
    nxt = (m1 + dt.timedelta(days=32)).replace(day=1)
    prev = (m1 - dt.timedelta(days=1)).replace(day=1)
    return m1, nxt - dt.timedelta(days=1), prev


# ------------------------------------------------------------------ stock snapshots
def snap_path(ym: str) -> Path:
    return SNAP_DIR / f"stock_{ym}.json"


def load_snap(ym: str):
    p = snap_path(ym)
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_snap(ym: str, rows: list, source: str, as_on: str) -> None:
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    tmp = snap_path(ym).with_suffix(".tmp")
    tmp.write_text(json.dumps({"month": ym, "source": source, "as_on": as_on, "rows": rows}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(snap_path(ym))


STOCK_COLS = [("parent", ["PARENT GROUP", "PARENT_GROUP", "PARENTGROUP", "PARENT_GRP"]),
              ("busn", ["BUSN. NATURE", "BUSN NATURE", "BUSN_NATURE", "BUSINESS NATURE", "BUSINESS_NATURE", "BUSN_NAT"]),
              ("godown", ["GODOWN", "GODOWN_CODE", "GODOWN CODE", "GODOWNCODE"]),
              ("cls", ["ITEM CLASS NAME", "ITEM_CLASS_NAME", "ITEM CLASS", "ITEM_CLASS", "CLASS_NAME"]),
              ("code", ["ITEM CODE", "ITEM_CODE", "ITEMCODE"]), ("name", ["ITEM NAME", "ITEM_NAME", "ITEM_DESC", "ITEMNAME"]),
              ("batch", ["BATCHNO", "BATCH NO", "BATCH_NO", "BATCH"]), ("ref", ["REF_SLNO", "REF SLNO", "REF_SL_NO", "REFSLNO"]),
              ("grn_rate", ["GRN RATE", "GRN_RATE", "GRNRATE"]), ("m2m_rate", ["M2M RATE", "M2M_RATE"]),
              ("nos", ["CLOSING NOS", "CLOSING_NOS", "CLOSING QTY", "CLOSING_QTY", "STOCK NOS", "STOCK_NOS", "STOCK_QTY", "BAL_QTY",
                       "BALANCE_QTY", "CL_QTY", "CLQTY", "QTY_NOS", "NOS", "QTY"]),
              ("kg", ["CLOSING WT.", "CLOSING WT", "CLOSING_WT", "CLOSING KG", "CLOSING_KG", "STOCK KG", "STOCK_KG", "CLOSING_AQTY",
                      "STOCK_AQTY", "BAL_AQTY", "CL_AQTY", "STOCK_WT", "WEIGHT", "WT", "AQTY", "QTY_KG", "KG"])]


def _norm(s) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


def map_cols(H: list) -> dict:
    HN = [_norm(h) for h in H]
    out = {}
    for k, cands in STOCK_COLS:
        j = next((j for c in cands for j, h in enumerate(HN) if h == _norm(c)), -1)
        out[k] = j
    return out


def rows_from_table(H: list, data: list) -> list:
    C = map_cols(H)
    miss = [k for k in ("code", "nos") if C[k] < 0]
    if miss:
        raise EngineError("Stock sheet: column(s) not found: " + ", ".join(miss) + ". Columns: " + ", ".join(map(str, H)))
    g = lambda r, k: (r[C[k]] if C[k] >= 0 and C[k] < len(r) else None)
    out = []
    for r in data:
        code = str(g(r, "code") or "").strip()
        if not code or not code.upper().startswith("H"):
            continue
        busn = str(g(r, "busn") or "").strip().upper()
        if busn and busn != "TRD":
            continue
        out.append({"code": code, "name": str(g(r, "name") or "").strip(), "cls": str(g(r, "cls") or "").strip(),
                    "godown": str(g(r, "godown") or "").strip(), "batch": str(g(r, "batch") or "").strip(),
                    "ref": str(g(r, "ref") or "").strip(), "grn_rate": _f(g(r, "grn_rate")), "m2m_rate": _f(g(r, "m2m_rate")),
                    "nos": _f(g(r, "nos")), "kg": _f(g(r, "kg"))})
    return out


def parse_stock_excel(data: bytes) -> tuple[str, list]:
    """'Stock Sheet Fitting - Itemwise' export -> (YYYY-MM of the period end, rows)."""
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    except Exception as e:
        raise EngineError(f"Could not read the Excel file ({e}). Save it as .xlsx and try again.")
    for ws in wb.worksheets:
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        hi = next((i for i, r in enumerate(rows[:30]) if any(_norm(c) == "ITEMCODE" for c in r)), -1)
        if hi < 0:
            continue
        text = " ".join(str(c) for r in rows[:hi] for c in r if c)
        m = re.search(r"to\s+(\d{1,2})-([A-Za-z]{3})-(\d{2,4})", text, re.I)
        if not m:
            raise EngineError("Could not find the period ('Period from .. to ..') at the top of the stock sheet.")
        y = int(m.group(3)) + (2000 if len(m.group(3)) == 2 else 0)
        mon = dt.datetime.strptime(m.group(2).title(), "%b").month
        return f"{y:04d}-{mon:02d}", rows_from_table(rows[hi], rows[hi + 1:])
    raise EngineError("This does not look like the 'Stock Sheet Fitting - Itemwise' export (no 'Item Code' column).")


def _stock_view(allowed):
    have = {t.lower(): t for t in datadb._all_tables()}
    for v in STOCK_VIEWS:
        if v.lower() in have:
            return have[v.lower()]
    return None


def read_stock_view(view, allowed) -> list:
    """Fitting stock now, from the ERP stock view (VIEW_WIP_STOCK_PBI): only item codes H.., trading nature."""
    H = _q(f"SELECT * FROM `{view}` LIMIT 0", allowed, 1)["columns"]
    C = map_cols(H)
    if C["code"] < 0 or C["nos"] < 0:
        raise EngineError(f"{view}: item code / closing quantity column not found. Columns: " + ", ".join(H))
    r = _q(f"SELECT * FROM `{view}` WHERE `{H[C['code']]}` LIKE 'H%'", allowed, 500_000)
    return rows_from_table(r["columns"], r["rows"])


# ------------------------------------------------------------------ classes and rates
def class_maps(allowed) -> tuple[dict, dict]:
    r = _q(f"SELECT DISTINCT ITEM_CODE, ITEM_CLASS FROM `{GRN_V}` WHERE ITEM_CODE LIKE 'H%'", allowed)
    by_code, by_sch = {}, {}
    for code, cl in r["rows"]:
        if code and cl:
            by_code[code] = str(cl).strip().upper()
            by_sch.setdefault(code[:5], str(cl).strip().upper())
    return by_code, by_sch


def item_type(code: str, name: str, cls_name: str, by_code: dict, by_sch: dict) -> str:
    if cls_name and cls_name.strip().upper() in CLASS_NAME:
        return CLASS_NAME[cls_name.strip().upper()]
    c = by_code.get(code) or by_sch.get((code or "")[:5])
    if c and c in CLASS_CODE:
        return CLASS_CODE[c]
    return _kw(name)


def last_grn_rates(codes: list, upto: dt.date, allowed) -> dict:
    out = {}
    codes = sorted({c for c in codes if re.match(r"^[A-Za-z0-9]+$", c or "")})
    for i in range(0, len(codes), 300):
        part = codes[i:i + 300]
        r = _q(f"SELECT ITEM_CODE, GRN_DATE, RATE FROM `{GRN_V}` WHERE ITEM_CODE IN ({','.join(repr(c) for c in part)}) "
               f"AND GRN_DATE <= '{upto.isoformat()} 23:59:59' AND RATE > 0 ORDER BY GRN_DATE", allowed)
        for code, d, rate in r["rows"]:
            out[code] = (_f(rate), str(d)[:10])
    return out


def value_stock(rows: list, upto: dt.date, allowed, notes: list, label: str) -> None:
    """Nos x GRN rate; missing GRN rate -> previous GRN rate of the item (VIEW_GRN_PBI)."""
    need = [r["code"] for r in rows if r["grn_rate"] <= 0 and r["nos"]]
    prev = last_grn_rates(need, upto, allowed) if need else {}
    unpriced = []
    for r in rows:
        if r["grn_rate"] > 0:
            r["rate"], r["rate_src"] = r["grn_rate"], "GRN rate"
        elif r["code"] in prev:
            r["rate"], r["rate_src"] = prev[r["code"]][0], f"previous GRN {prev[r['code']][1]}"
        else:
            r["rate"], r["rate_src"] = 0.0, "no GRN rate found"
            if r["nos"]:
                unpriced.append(r["code"])
        r["value"] = r["nos"] * r["rate"]
    fixed = sum(1 for r in rows if r.get("rate_src", "").startswith("previous"))
    if fixed:
        notes.append(f"{label}: {fixed} stock line(s) had no GRN rate - valued at the item's previous GRN rate.")
    if unpriced:
        notes.append(f"{label}: {len(unpriced)} line(s) have no GRN rate at all and are valued at 0: {', '.join(sorted(set(unpriced))[:12])}.")


# ------------------------------------------------------------------ main
def run(skill: dict, from_date: str, to_date: str, allowed: list[str], division: str = "BOTH", user: dict | None = None) -> dict:
    d1 = dt.date.fromisoformat(from_date)
    m1, m2, prevm = _months(d1)
    ym, pym = f"{m1:%Y-%m}", f"{prevm:%Y-%m}"
    today = dt.date.today()
    notes: list[str] = []
    one = (division or "").upper()
    if one in ("U1", "U2"):
        raise EngineError("Fitting trading is division U3 - this report is not available for a U1 / U2 locked user.")
    by_code, by_sch = class_maps(allowed)
    sql_grn = (f"SELECT GRN_NO, GRN_DATE, ITEM_CODE, ITEM_NAME, ITEM_CLASS, BATCHNO, REF_SLNO, QTYRECD, AQTYRECD, RATE, MAT_VALU "
               f"FROM `{GRN_V}` WHERE GODOWN_CODE = '{GODOWN}' AND ITEM_CODE LIKE 'H%' "
               f"AND GRN_DATE >= '{m1.isoformat()}' AND GRN_DATE <= '{m2.isoformat()} 23:59:59'")
    sql_sale = (f"SELECT VRNO, VRDATE, ITEM_CODE, ITEM_NAME, BATCHNO, REF_SLNO, QTYISSUED, AQTYISSUED, RATE, AFIELD1 "
                f"FROM `{LEDGER_V}` WHERE TNATURE = 'SALE' AND GODOWN_CODE = '{GODOWN}' AND ITEM_CODE LIKE 'H%' "
                f"AND VRDATE >= '{m1.isoformat()}' AND VRDATE <= '{m2.isoformat()} 23:59:59'")
    G = _q(sql_grn, allowed)["rows"]
    S = _q(sql_sale, allowed)["rows"]
    grn = [{"doc": r[0], "date": str(r[1])[:10], "code": r[2], "name": r[3] or "", "cls": "", "batch": r[5] or "", "ref": r[6] or "",
            "nos": _f(r[7]), "kg": _f(r[8]), "rate": _f(r[9]), "value": _f(r[10])} for r in G]
    sale = [{"doc": r[0], "date": str(r[1])[:10], "code": r[2], "name": r[3] or "", "cls": "", "batch": r[4] or "", "ref": r[5] or "",
             "nos": _f(r[6]), "kg": _f(r[7]), "rate": _f(r[8]), "value": _f(r[9])} for r in S]

    # closing stock of the month
    view = _stock_view(allowed)
    closing, csrc = None, ""
    snap = load_snap(ym)
    if view and m1 <= today <= m2:
        try:
            closing = read_stock_view(view, allowed)
            if not closing:
                raise EngineError(f"{view} has no trading fitting lines (item codes H.., nature TRD).")
            csrc = f"{view} (live, as on {today:%d-%b-%Y})"
            if not (snap and str(snap.get("source", "")).startswith("uploaded")):   # an uploaded month-end sheet wins
                save_snap(ym, closing, view, today.isoformat())
            else:
                closing, csrc = snap["rows"], f"{snap['source']} (saved {snap.get('as_on', '')})"
        except EngineError as e:
            if not snap:
                raise
            notes.append(f"Stock view not used ({e}) - using the saved stock of {m1:%b-%Y}.")
            closing = None
    if closing is not None:
        pass
    elif snap:
        closing, csrc = snap["rows"], f"{snap['source']} (saved {snap.get('as_on', '')})"
    elif view and today > m2:
        raise EngineError(f"No stock was saved for {m1:%b-%Y}. Upload that month's 'Stock Sheet Fitting - Itemwise' Excel on the dashboard.")
    else:
        raise EngineError(f"No fitting stock for {m1:%b-%Y} yet: the ERP stock view is not in the replica. Upload the month's "
                          f"'Stock Sheet Fitting - Itemwise' Excel on the Fitting Trading P&L dashboard (Upload stock).")
    closing = [dict(r) for r in closing]
    value_stock(closing, m2, allowed, notes, "Closing")

    # opening = previous month's closing snapshot, else estimate from the month's movements
    psnap = load_snap(pym)
    if psnap:
        opening = [dict(r) for r in psnap["rows"]]
        osrc = f"closing of {prevm:%b-%Y} ({psnap['source']}, saved {psnap.get('as_on', '')})"
        value_stock(opening, prevm + dt.timedelta(days=31) - dt.timedelta(days=(prevm + dt.timedelta(days=31)).day), allowed, notes, "Opening")
        est = False
    else:
        mv = _q(f"SELECT ITEM_CODE, SUM(COALESCE(QTYRECD,0)) - SUM(COALESCE(QTYISSUED,0)), SUM(COALESCE(AQTYRECD,0)) - SUM(COALESCE(AQTYISSUED,0)) "
                f"FROM `{LEDGER_V}` WHERE GODOWN_CODE = '{GODOWN}' AND ITEM_CODE LIKE 'H%' "
                f"AND VRDATE >= '{m1.isoformat()}' AND VRDATE <= '{m2.isoformat()} 23:59:59' GROUP BY ITEM_CODE", allowed)["rows"]
        net = {c: (_f(n), _f(k)) for c, n, k in mv}
        agg: dict = {}
        for r in closing:
            a = agg.setdefault(r["code"], {"code": r["code"], "name": r["name"], "cls": r["cls"], "godown": r["godown"], "batch": "", "ref": "",
                                           "nos": 0.0, "kg": 0.0, "value": 0.0})
            a["nos"] += r["nos"]; a["kg"] += r["kg"]; a["value"] += r["value"]
        names = {x["code"]: x["name"] for x in grn + sale}
        opening, neg = [], []
        for code in sorted(set(agg) | set(net)):
            a = agg.get(code) or {"code": code, "name": names.get(code, ""), "cls": "", "godown": GODOWN, "batch": "", "ref": "", "nos": 0.0, "kg": 0.0, "value": 0.0}
            dn, dk = net.get(code, (0.0, 0.0))
            nos, kg = a["nos"] - dn, a["kg"] - dk
            rate = (a["value"] / a["nos"]) if a["nos"] else 0.0
            if not rate:
                g = [x for x in grn if x["code"] == code and x["rate"]]
                rate = g[-1]["rate"] if g else 0.0
            if nos < -0.001 or kg < -0.001:
                neg.append(code)
                nos, kg = max(nos, 0.0), max(kg, 0.0)
            if nos or kg:
                opening.append({**a, "nos": nos, "kg": kg, "grn_rate": rate, "m2m_rate": 0.0, "rate": rate, "value": nos * rate,
                                "rate_src": "estimated from closing rate"})
        osrc = f"ESTIMATE: {m1:%b-%Y} closing minus all {GODOWN} movements of the month (item ledger) - upload the {prevm:%b-%Y} stock sheet for the exact figure"
        est = True
        notes.insert(0, f"Opening stock is an ESTIMATE (no saved closing for {prevm:%b-%Y}). Upload the {prevm:%b-%Y} 'Stock Sheet Fitting - Itemwise' Excel to make it exact.")
        if neg:
            notes.append(f"Opening estimate: {len(neg)} item(s) came out negative and were set to 0: {', '.join(neg[:10])}.")

    # item type + parent for every line
    for L in (grn, sale, closing, opening):
        for r in L:
            r["parent"] = parent(r["code"])
            r["type"] = item_type(r["code"], r.get("name", ""), r.get("cls", ""), by_code, by_sch)

    # P&L grid
    keys = ("open", "pur", "sale", "close")
    grid: dict = {}
    for k, L in zip(keys, (opening, grn, sale, closing)):
        for r in L:
            g = grid.setdefault((r["parent"], r["type"]), {kk: [0.0, 0.0, 0.0] for kk in keys})
            g[k][0] += r["kg"]; g[k][1] += r["value"]; g[k][2] += r["nos"]
    rank = {t: i for i, t in enumerate(ORDER)}
    lines = []
    for p in ("CS Fittings", "SS Fittings", "Other Fittings"):
        ts = sorted([t for (pp, t) in grid if pp == p], key=lambda t: (rank.get(t, 99), t))
        for t in ts:
            g = grid[(p, t)]
            lines.append({"parent": p, "type": t, **{k: g[k] for k in keys},
                          "profit": g["close"][1] + g["sale"][1] - g["pur"][1] - g["open"][1]})
    tot = lambda f: {k: [sum(x[k][i] for x in f) for i in range(3)] for k in keys}
    parents = []
    for p in ("CS Fittings", "SS Fittings", "Other Fittings"):
        f = [x for x in lines if x["parent"] == p]
        if f:
            t = tot(f)
            parents.append({"parent": p, **t, "profit": t["close"][1] + t["sale"][1] - t["pur"][1] - t["open"][1]})
    T = tot(lines)
    T["profit"] = T["close"][1] + T["sale"][1] - T["pur"][1] - T["open"][1]

    # item level
    items: dict = {}
    for k, L in zip(keys, (opening, grn, sale, closing)):
        for r in L:
            it = items.setdefault(r["code"], {"code": r["code"], "name": r.get("name") or "", "parent": r["parent"], "type": r["type"],
                                               **{kk: [0.0, 0.0, 0.0] for kk in keys}})
            if not it["name"] and r.get("name"):
                it["name"] = r["name"]
            it[k][0] += r["kg"]; it[k][1] += r["value"]; it[k][2] += r["nos"]
    for it in items.values():
        it["profit"] = it["close"][1] + it["sale"][1] - it["pur"][1] - it["open"][1]
        it["cogs"] = it["open"][1] + it["pur"][1] - it["close"][1]

    # flags
    flags = []
    for it in items.values():
        if it["sale"][1] > 0 and it["open"][2] <= 0 and it["pur"][2] <= 0:
            flags.append(("Sold without opening stock or purchase", it["code"], it["name"], it["sale"][1]))
        if it["pur"][1] > 0 and it["sale"][1] == 0 and it["close"][2] < it["pur"][2] * 0.5:
            flags.append(("Bought but neither sold nor in closing stock", it["code"], it["name"], it["pur"][1]))
    for x in closing:
        if x["nos"] and x["kg"] and x["value"] / x["kg"] > 20000:
            flags.append(("Very high value per kg in closing (check unit / weight)", x["code"], x["name"], x["value"]))
    for x in closing:
        if x["nos"] and not x["kg"]:
            flags.append(("Closing Nos without weight (kg = 0)", x["code"], x["name"], x["value"]))

    label = f"{m1:%b-%Y}"
    sales_v, cogs = T["sale"][1], T["open"][1] + T["pur"][1] - T["close"][1]
    kpis = [{"label": "Sales", "value": round(sales_v / 1e5, 2), "unit": "₹ L", "format": "number", "group": "Fitting trading"},
            {"label": "Purchase (GRN)", "value": round(T["pur"][1] / 1e5, 2), "unit": "₹ L", "format": "number", "group": "Fitting trading"},
            {"label": "Profit / (Loss)", "value": round(T["profit"] / 1e5, 2), "unit": "₹ L", "format": "number", "group": "Fitting trading",
             "status": "good" if T["profit"] >= 0 else "bad"},
            {"label": "Margin on sales", "value": round(T["profit"] / sales_v * 100, 2) if sales_v else 0, "format": "percent", "group": "Fitting trading"},
            {"label": "Closing stock", "value": round(T["close"][1] / 1e5, 2), "unit": "₹ L", "format": "number", "group": "Fitting trading"},
            {"label": "Closing stock", "value": round(T["close"][0] / 1000, 2), "unit": "MT", "format": "number", "group": "Fitting trading"}]
    cols = ["Fitting", "Item type", "Opening Kg", "Opening ₹", "Purchase Kg", "Purchase ₹", "Sales Kg", "Sales ₹", "Closing Kg", "Closing ₹", "Profit / (Loss) ₹"]
    rr = lambda x: [round(x["open"][0], 3), round(x["open"][1], 2), round(x["pur"][0], 3), round(x["pur"][1], 2), round(x["sale"][0], 3),
                    round(x["sale"][1], 2), round(x["close"][0], 3), round(x["close"][1], 2), round(x["profit"], 2)]
    results = {"fit_pl": {"columns": cols, "rows": [[x["parent"], x["type"], *rr(x)] for x in lines], "row_count": len(lines), "truncated": False, "sql": sql_grn}}
    sections = [{"result_id": "fit_pl", "title": f"Fitting Trading P&L — {label}", "total_columns": cols[2:]}]
    checks = [{"check": "Purchase total = sum of GRN lines (GOLIA)", "ok": abs(T["pur"][1] - sum(x["value"] for x in grn)) < 0.5},
              {"check": "Sales total = sum of SALE lines (GOLIA)", "ok": abs(T["sale"][1] - sum(x["value"] for x in sale)) < 0.5},
              {"check": "Closing total = stock lines x rate", "ok": abs(T["close"][1] - sum(x["value"] for x in closing)) < 0.5},
              {"check": "Opening is the saved closing of last month (not an estimate)", "ok": not est}]
    meta = {"label": label, "month": ym, "prev": f"{prevm:%b-%Y}", "opening_source": osrc, "closing_source": csrc, "estimate": est,
            "built": dt.datetime.now().strftime("%d-%b-%Y %H:%M"), "notes": notes, "stock_view": view or "",
            "formula": "Profit / (Loss) = Closing stock + Sales - Purchase - Opening stock"}
    data = {"meta": meta, "lines": lines, "parents": parents, "total": T, "items": sorted(items.values(), key=lambda x: (x["parent"], x["type"], x["code"])),
            "grn": grn, "sale": sale, "closing": closing, "opening": opening, "flags": flags}
    xl = excel(data)
    files = {"excel": xl, "dashboard": dashboard(data, xl)}
    summary = {"period": label, "sales_inr": round(sales_v, 2), "purchase_inr": round(T["pur"][1], 2), "opening_inr": round(T["open"][1], 2),
               "closing_inr": round(T["close"][1], 2), "profit_inr": round(T["profit"], 2), "cogs_inr": round(cogs, 2),
               "by_parent": {p["parent"]: round(p["profit"], 2) for p in parents}, "opening_is_estimate": est, "notes": notes[:5]}
    return {"label": label, "prev_label": meta["prev"], "results": results, "sections": sections, "kpis": kpis, "summary": summary,
            "files": files, "checks": checks, "sql": sql_grn + ";\n" + sql_sale, "columns_used": {"godown": GODOWN, "stock": csrc, "opening": osrc},
            "row_counts": {"grn": len(grn), "sale": len(sale), "closing": len(closing), "opening": len(opening)}}


# ------------------------------------------------------------------ Excel (same layout as 'Fitting Trading P&L')
def excel(D: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter as L
    wb = Workbook()
    ws = wb.active
    ws.title = "Profit loss"
    m = D["meta"]
    hdr = PatternFill("solid", fgColor="1F3864"); sub = PatternFill("solid", fgColor="D9E1F2"); par = PatternFill("solid", fgColor="FFF2CC")
    wf = Font(bold=True, color="FFFFFF"); bf = Font(bold=True); thin = Side(style="thin", color="BFBFBF")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    ws["A1"] = f"Fitting Trading Sale Movement - {m['label']}"; ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = m["formula"] + "   ·   Opening: " + m["opening_source"]; ws["A2"].font = Font(italic=True, color="7F7F7F")
    groups = [("Opening Stock", "open"), ("Purchase", "pur"), ("Sales", "sale"), ("Closing Stock", "close")]
    ws.cell(4, 1, "Row Labels")
    for i, (g, _) in enumerate(groups):
        c = 2 + i * 3
        ws.cell(3, c, g); ws.merge_cells(start_row=3, start_column=c, end_row=3, end_column=c + 2)
        for j, h in enumerate(["Qty (Kg)", "Value (₹)", "Rate per Kg"]):
            ws.cell(4, c + j, h)
    ws.cell(3, 14, "Profit / (Loss)"); ws.cell(4, 14, "₹"); ws.cell(4, 15, "")
    for r in (3, 4):
        for c in range(1, 16):
            x = ws.cell(r, c); x.fill = hdr; x.font = wf; x.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True); x.border = box
    row = 5
    first_rows = []

    def put(r, label, rec, fill=None, bold=False, formula_sum=None):
        ws.cell(r, 1, label)
        for i, (_, k) in enumerate(groups):
            c = 2 + i * 3
            if formula_sum:
                ws.cell(r, c, "=" + "+".join(f"{L(c)}{x}" for x in formula_sum))
                ws.cell(r, c + 1, "=" + "+".join(f"{L(c + 1)}{x}" for x in formula_sum))
            else:
                ws.cell(r, c, round(rec[k][0], 3) or None); ws.cell(r, c + 1, round(rec[k][1], 2) or None)
            ws.cell(r, c + 2, f"=IFERROR({L(c + 1)}{r}/{L(c)}{r},0)")
        ws.cell(r, 14, f"=N(K{r})+N(H{r})-N(E{r})-N(B{r})".replace("K", "L").replace("H", "I").replace("E", "F").replace("B", "C"))
        ws.cell(r, 15, f'=IF(N{r}>=0,"Profit","Loss")')
        for c in range(1, 16):
            x = ws.cell(r, c); x.border = box
            if fill: x.fill = fill
            if bold: x.font = bf
            if c > 1 and c < 15:
                x.number_format = "#,##0.00" if (c - 2) % 3 != 0 or c == 14 else "#,##0.000"
    for p in D["parents"]:
        prow = row; row += 1; kids = []
        for x in [l for l in D["lines"] if l["parent"] == p["parent"]]:
            put(row, "    " + x["type"], x); kids.append(row); row += 1
        put(prow, p["parent"], p, fill=par, bold=True, formula_sum=kids)
        first_rows.append(prow); row += 1
    put(row, "Grand Total", D["total"], fill=sub, bold=True, formula_sum=first_rows)
    ws.column_dimensions["A"].width = 24
    for c in range(2, 16):
        ws.column_dimensions[L(c)].width = 14
    ws.freeze_panes = "B5"
    r = row + 2
    for n in [m["formula"], "Purchase = GRN of godown GOLIA (VIEW_GRN_PBI, material value = Nos x rate).",
              "Sales = item ledger SALE lines of godown GOLIA (material amount, basic, before tax).",
              "Closing = month-end fitting stock: Nos x GRN rate (no GRN rate -> previous GRN rate). Source: " + m["closing_source"],
              "Opening = " + m["opening_source"]] + m["notes"]:
        ws.cell(r, 1, n).font = Font(color="595959"); r += 1

    def sheet(title, head, rows, widths=None):
        s = wb.create_sheet(title)
        s.append(head)
        for c in range(1, len(head) + 1):
            x = s.cell(1, c); x.fill = hdr; x.font = wf; x.alignment = Alignment(wrap_text=True)
        for rw in rows:
            s.append(rw)
        s.freeze_panes = "A2"; s.auto_filter.ref = f"A1:{L(len(head))}{max(2, len(rows) + 1)}"
        for i, w in enumerate(widths or []):
            s.column_dimensions[L(i + 1)].width = w
        return s
    sheet("Item detail", ["Fitting", "Item type", "Item code", "Item name", "Opening Nos", "Opening Kg", "Opening ₹", "Purchase Nos", "Purchase Kg",
                          "Purchase ₹", "Sales Nos", "Sales Kg", "Sales ₹", "Closing Nos", "Closing Kg", "Closing ₹", "Cost of goods sold ₹", "Profit / (Loss) ₹"],
          [[i["parent"], i["type"], i["code"], i["name"], i["open"][2], round(i["open"][0], 3), round(i["open"][1], 2), i["pur"][2], round(i["pur"][0], 3),
            round(i["pur"][1], 2), i["sale"][2], round(i["sale"][0], 3), round(i["sale"][1], 2), i["close"][2], round(i["close"][0], 3),
            round(i["close"][1], 2), round(i["cogs"], 2), round(i["profit"], 2)] for i in D["items"]], [12, 14, 12, 60] + [12] * 14)
    sheet("GRN", ["GRN date", "GRN number", "Fitting", "Item type", "Item code", "Item name", "Batch", "Ref", "Nos", "Kg", "Rate (per No)", "Material value ₹"],
          [[g["date"], g["doc"], g["parent"], g["type"], g["code"], g["name"], g["batch"], g["ref"], g["nos"], g["kg"], g["rate"], g["value"]] for g in D["grn"]],
          [11, 14, 12, 12, 12, 60, 14, 18, 8, 10, 12, 14])
    sheet("Sales", ["Bill date", "Bill number", "Fitting", "Item type", "Item code", "Item name", "Batch", "Ref", "Nos", "Kg", "Rate (per No)", "Material amount ₹"],
          [[g["date"], g["doc"], g["parent"], g["type"], g["code"], g["name"], g["batch"], g["ref"], g["nos"], g["kg"], g["rate"], g["value"]] for g in D["sale"]],
          [11, 14, 12, 12, 12, 60, 14, 18, 8, 10, 12, 14])
    for nm, L_ in (("Closing stock", D["closing"]), ("Opening stock", D["opening"])):
        sheet(nm, ["Fitting", "Item type", "Godown", "Item code", "Item name", "Batch", "Ref", "GRN rate", "Rate used", "Rate source", "Nos", "Kg", "Value ₹"],
              [[x["parent"], x["type"], x.get("godown", ""), x["code"], x["name"], x.get("batch", ""), x.get("ref", ""), x.get("grn_rate", 0), x.get("rate", 0),
                x.get("rate_src", ""), x["nos"], x["kg"], round(x["value"], 2)] for x in L_], [12, 12, 8, 12, 60, 14, 18, 10, 10, 22, 10, 10, 14])
    sheet("Checks", ["Check", "Item code", "Item name", "₹"], [list(f) for f in D["flags"]], [48, 12, 60, 14])
    bio = io.BytesIO(); wb.save(bio)
    return bio.getvalue()


def dashboard(D: dict, xl: bytes) -> bytes:
    t = TEMPLATE.read_text(encoding="utf-8")
    js = json.dumps(D, ensure_ascii=False, default=str, separators=(",", ":")).replace("</", "<\\/")
    a, b = "/*@@DATA@@*/null", "/*@@XL@@*/\"\""
    if t.count(a) != 1 or t.count(b) != 1:
        raise EngineError("fitting_pl_v1.html template markers missing.")
    return t.replace(a, js).replace(b, json.dumps(base64.b64encode(xl).decode())).encode("utf-8")
