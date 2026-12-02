"""Stock MIS Dashboard - groupwise stock snapshot from VIEW_GROUPWISE_STOCK_PBI.

The view holds the stock on hand now (no date): one row per division / item nature / item group / godown /
grade / finish with STOCK_QTY in KG. The page (stock_mis_v1.html) does all slicing in the browser; here we
read the view, apply the user's division lock, and compute the KPI cards and tables for chat and Excel."""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from zoneinfo import ZoneInfo

from .. import config, datadb

ENGINE = "stock_mis"
DEFAULT_SOURCE = "VIEW_GROUPWISE_STOCK_PBI"
WIP_SOURCE = "VIEW_WIP_STOCK_PBI"         # WIP tab: work-order balance to process (kg; fittings in Nos)
WIP_COLS = ["DIV_CODE", "WO_SERIES", "ITEM_GROUP_NAME", "QUOTATION_VRNO", "PROCESS_SEQ", "CUSTOMER_NAME", "WO_VRNO", "WO_VRDATE",
            "ITEM_CODE", "ITEM_NAME", "LENGTH", "OD", "THK", "ITEM_TYPE", "GRADE", "BATCHNO", "MPS_NO", "NEXT_HALL_NO",
            "ITEM_NATURE", "OLDITEM_CODE", "FINAL_GRADE", "BALANCE_TO_PROCESS"]
WIP_OPTIONAL = {"ITEM_NATURE", "OLDITEM_CODE", "FINAL_GRADE"}      # added to the view on 01-Dec-2026
WIP_HIST = config.BASE_DIR / "data" / "wip_hist.json"
TEMPLATE = Path(__file__).resolve().parent.parent / "templates" / "dashboards" / "stock_mis_v1.html"
SNAPSHOT = True                      # stock as on now - the period does not apply
NATN = {"FG": "Finished Goods", "RM": "Raw Material", "SM": "Semi-Finished", "SC": "Scrap"}
# page column order -> candidate view column names (exact normalised match first, then 'contains')
COLS = [("div", ["DIVISION_CODE", "DIVISION", "DIV_CODE", "UNIT"]),
        ("nat", ["ITEM_NATURE", "NATURE"]),
        ("grp", ["ITEM_GROUP_NAME", "ITEM_GROUP", "GROUP_NAME"]),
        ("gdn", ["GODOWN_CODE", "GODOWN", "LOCATION_CODE"]),
        ("grade", ["FINAL_GRADE", "GRADE"]),
        ("fin", ["FINISH_TYPE", "FINISH"]),
        ("qty", ["STOCK_QTY", "STOCK_QTY_KG", "STOCK_QTY(KG)", "CLOSING_QTY", "QTY"])]


class EngineError(Exception):
    pass


def norm(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str("" if s is None else s).lower())


def columns(H: list[str]) -> dict:
    HN = [norm(h) for h in H]
    used: set = set()
    out = {}
    for key, cands in COLS:
        j = next((j for c in cands for j, h in enumerate(HN) if j not in used and h == norm(c)), -1)
        if j < 0:
            j = next((j for c in cands for j, h in enumerate(HN) if j not in used and h and norm(c) in h), -1)
        if j >= 0:
            used.add(j)
        out[key] = j
    return out


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        try:
            return float(re.sub(r"[,\s]", "", str(v or "")))
        except ValueError:
            return 0.0


def stage_of(g: str) -> str:
    """Same keyword buckets as the page's stageOf()."""
    c = (g or "").upper().strip()
    if not c:
        return "Unmapped"
    for st, rx in (("Rejection", r"REJ"), ("Rework", r"REW|R2W"), ("Scrap Yard", r"SCR|SC\d$|^S\dSC"), ("QC / TPI", r"QC|TPI"),
                   ("Dispatch", r"DIS"), ("WIP / Process", r"WIP|WP\d?$|WT$|CUT|SOL|SLT"), ("FG Store", r"FG\d|FIN|F-[A-C]|FT\d"),
                   ("RM Store", r"RM\d?$|MC\d|^LORM"), ("Pickling", r"PIC"), ("Export", r"EXP"), ("Job-work / Transit", r"JOB|OUTS|INWD")):
        if re.search(rx, c):
            return st
    return "Other Store"


def fetch(source: str, allowed: list[str]):
    info = datadb.describe_tables([source], allowed)[0]
    if info.get("error"):
        raise EngineError(f"{source} is not in the ERP replica yet (waiting for the Oracle -> MySQL sync)."
                          if "not found" in info["error"] else f"{source} {info['error']}")
    sql = f"SELECT * FROM `{source}`"
    res = datadb.run_select(sql, allowed, max_rows=500_000, timeout=config.ENGINE_QUERY_TIMEOUT_SECONDS)
    if res.get("truncated"):
        raise EngineError(f"{source} has more rows than one dashboard can show.")
    H = list(res["columns"])
    C = columns(H)
    miss = [k for k, v in C.items() if v < 0 and k in ("nat", "grp", "gdn", "qty")]
    if miss:
        raise EngineError(f"{source}: column(s) not found for {', '.join(miss)}. Columns: " + ", ".join(H))
    rows = []
    for r in res["rows"]:
        g = lambda k: (str(r[C[k]]).strip() if C[k] >= 0 and r[C[k]] is not None else "")
        q = _num(r[C["qty"]])
        if not q:
            continue
        rows.append([g("div"), g("nat"), g("grp"), g("gdn"), g("grade"), g("fin"), round(q, 3)])
    return H, C, rows, sql


def fetch_wip(allowed: list[str], division: str, now) -> dict:
    """WIP lines for the WIP tab + the day's totals (kept one per day in data/wip_hist.json for 'vs earlier' arrows)."""
    out = {"source": WIP_SOURCE, "asof": now.date().isoformat(), "rows": [], "hist": [], "note": "", "stamp": f"{WIP_SOURCE} · read {now:%d-%b-%Y %H:%M}"}
    have = {t.lower(): t for t in datadb._all_tables()}
    if WIP_SOURCE.lower() not in have:
        out["note"] = f"{WIP_SOURCE} is not in the ERP replica yet - it appears after the Oracle -> MySQL sync copies it."
        return out
    src = have[WIP_SOURCE.lower()]
    try:
        H = [c for c in datadb.run_select(f"SELECT * FROM `{src}` LIMIT 0", allowed, max_rows=1)["columns"]]
        HU = {norm(h): h for h in H}
        miss = [c for c in WIP_COLS if norm(c) not in HU and c not in WIP_OPTIONAL]
        if miss:
            out["note"] = f"{src}: column(s) not found: {', '.join(miss)}."
            return out
        use = [c for c in WIP_COLS if norm(c) in HU]
        out["cols"] = use
        cols = ", ".join(f"`{HU[norm(c)]}`" for c in use)
        where = ""
        one = (division or "").upper()
        if one in ("U1", "U2", "U3"):
            where = f" WHERE `{HU[norm('DIV_CODE')]}` = '{one}'"
        res = datadb.run_select(f"SELECT {cols} FROM `{src}`{where}", allowed, max_rows=300_000, timeout=config.ENGINE_QUERY_TIMEOUT_SECONDS)
    except Exception as e:                         # no access for this role, or the view is being re-copied
        out["note"] = f"WIP data not available: {str(e)[:160]}"
        return out
    rows = []
    qi, di, ni = use.index("BALANCE_TO_PROCESS"), use.index("WO_VRDATE"), use.index("ITEM_NAME")
    for r in res["rows"]:
        r = list(r)
        q = _num(r[qi])
        if not q:
            continue
        r[qi] = round(q, 4)
        r[di] = str(r[di] or "")[:10]
        r[ni] = re.sub(r"\s+", " ", str(r[ni] or "")).strip()
        r = [("" if v is None else (v if isinstance(v, (int, float)) else str(v).strip())) for v in r]
        rows.append(r)
    out["rows"] = rows
    # day totals (whole company only, so the arrows compare like with like)
    gi, bi = use.index("ITEM_GROUP_NAME"), use.index("BATCHNO")
    kg = [(r[qi], r[di]) for r in rows if "FITTING" not in str(r[gi]).upper()]
    def older(d):
        s = 0.0
        for q, ds in kg:
            try:
                if (now.date() - dt.date.fromisoformat(ds)).days > d:
                    s += q
            except ValueError:
                pass
        return round(s / 1000, 3)
    today = {"d": now.date().isoformat(), "mt": round(sum(q for q, _ in kg) / 1000, 3), "wo": len({r[use.index("WO_VRNO")] for r in rows}),
             "bt": len({str(r[bi]).strip() for r in rows if str(r[bi]).strip()}),
             "o7": older(7), "o15": older(15), "o30": older(30)}
    out["today"] = today
    try:
        hist = json.loads(WIP_HIST.read_text(encoding="utf-8")) if WIP_HIST.is_file() else {}
    except Exception:
        hist = {}
    if not where:
        hist[today["d"]] = today
        hist = dict(sorted(hist.items())[-120:])
        try:
            WIP_HIST.parent.mkdir(parents=True, exist_ok=True)
            WIP_HIST.write_text(json.dumps(hist), encoding="utf-8")
        except Exception:
            pass
        out["hist"] = list(hist.values())
    return out


def dashboard(rows: list, stamp: str, wip: dict | None = None) -> bytes:
    t = TEMPLATE.read_text(encoding="utf-8")
    js = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    a, b = "/*@@ROWS@@*/[]", '/*@@STAMP@@*/"Stock snapshot · VIEW_GROUPWISE_STOCK_PBI"'
    if t.count(a) != 1 or t.count(b) != 1:
        raise EngineError("stock_mis_v1.html template markers missing.")
    t = t.replace(a, js).replace(b, json.dumps(stamp, ensure_ascii=False))
    w = "/*@@WIP@@*/null"
    if wip is not None and t.count(w) == 1:
        t = t.replace(w, json.dumps({k: v for k, v in wip.items() if k != "today"}, ensure_ascii=False, separators=(",", ":"), default=str).replace("</", "<\\/"))
    t = _inject_gdm(t)
    return t.encode("utf-8")


GDM_FILE = config.BASE_DIR / "data" / "godown_master.json"


def _inject_gdm(t: str) -> str:
    """Shared godown master: data/godown_master.json (published by an admin) replaces the built-in one for every user."""
    try:
        if not GDM_FILE.is_file() or "/*@@GDMSRV@@*/null" not in t:
            return t
        j = json.loads(GDM_FILE.read_text(encoding="utf-8"))
        m = j.get("m") or {}
        if not isinstance(m, dict) or not m:
            return t
        mj = json.dumps(m, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        t2, n = re.subn(r"/\*@@GDM@@\*/\{.*?\};", lambda _: "/*@@GDM@@*/" + mj + ";", t, count=1, flags=re.S)
        if n != 1:
            return t
        meta = {k: j.get(k) for k in ("src", "ts", "at", "by")}
        return t2.replace("/*@@GDMSRV@@*/null", "/*@@GDMSRV@@*/" + json.dumps(meta, ensure_ascii=False).replace("</", "<\\/"), 1)
    except Exception:
        return t


def run(skill: dict, from_date: str, to_date: str, allowed: list[str], division: str = "BOTH") -> dict:
    st = json.loads(skill.get("sql_template") or "{}")
    source = st.get("source") or DEFAULT_SOURCE
    H, C, rows, sql = fetch(source, allowed)
    one = (division or "").upper()
    if one in ("U1", "U2"):                         # division lock: only that unit's stock
        rows = [r for r in rows if r[0].upper() == one]
    now = dt.datetime.now(ZoneInfo(config.TIMEZONE))
    label = f"Stock as on {now:%d-%b-%Y %H:%M}"
    if not rows:
        raise EngineError(f"No stock rows in {source}" + (f" for {one}." if one in ("U1", "U2") else "."))
    T = sum(r[6] for r in rows) / 1000.0                                     # KG -> MT

    def by(i):
        m: dict = {}
        for r in rows:
            k = (r[i] if i >= 0 else stage_of(r[3])) or "(Blank)"
            m[k] = m.get(k, 0.0) + r[6] / 1000.0
        return sorted(m.items(), key=lambda kv: -kv[1])

    nat, div, grp, gdn, stg = dict(by(1)), by(0), by(2), by(3), dict(by(-1))
    sh = lambda v: round(v / T * 100, 2) if T else 0
    res = lambda cols, data: {"columns": cols, "rows": data, "row_count": len(data), "truncated": False, "sql": sql}
    results = {
        "st_nature": res(["Item Nature", "Name", "Stock (MT)", "Share %"], [[k, NATN.get(k, k), round(v, 3), sh(v)] for k, v in by(1)]),
        "st_div": res(["Division", "Stock (MT)", "Share %"], [[k, round(v, 3), sh(v)] for k, v in div]),
        "st_group": res(["Item Group", "Stock (MT)", "Share %"], [[k, round(v, 3), sh(v)] for k, v in grp]),
        "st_godown": res(["Godown", "Stage", "Stock (MT)", "Share %"], [[k, stage_of(k), round(v, 3), sh(v)] for k, v in gdn[:25]]),
    }
    sections = [
        {"result_id": "st_nature", "title": f"Stock by item nature — {label}", "total_columns": ["Stock (MT)", "Share %"],
         "chart": {"type": "pie", "x": "Item Nature", "y": ["Stock (MT)"], "title": "Stock by item nature"}},
        {"result_id": "st_div", "title": "Stock by division", "total_columns": ["Stock (MT)", "Share %"],
         "chart": {"type": "bar", "x": "Division", "y": ["Stock (MT)"], "title": "Stock by division (MT)"}},
        {"result_id": "st_group", "title": "Stock by item group", "total_columns": ["Stock (MT)", "Share %"]},
        {"result_id": "st_godown", "title": "Top 25 godowns", "grand_total": False, "column_formats": {"Share %": "percent"}},
    ]
    checks = [("Item-nature table = total stock", abs(sum(v for _, v in by(1)) - T) < 0.001),
              ("Division table = total stock", abs(sum(v for _, v in div) - T) < 0.001)]
    if one not in ("U1", "U2"):
        try:
            r = datadb.run_select(f"SELECT SUM(`{H[C['qty']]}`) FROM `{source}`", allowed, max_rows=2,
                                  timeout=config.ENGINE_QUERY_TIMEOUT_SECONDS)
            checks.append(("Dashboard total = SUM(STOCK_QTY) in the view (direct SQL)", abs(_num(r["rows"][0][0]) / 1000.0 - T) < 0.01))
        except Exception:
            pass
    risk = stg.get("Rework", 0) + stg.get("Rejection", 0)
    wip = fetch_wip(allowed, one, now)
    wt = wip.get("today") or {}
    G = "Stock on hand"
    kp = [{"label": "Total stock", "value": round(T, 1), "unit": "MT", "format": "number", "group": G},
          {"label": "Finished goods (FG)", "value": round(nat.get("FG", 0), 1), "unit": "MT", "format": "number", "group": G},
          {"label": "Raw material (RM)", "value": round(nat.get("RM", 0), 1), "unit": "MT", "format": "number", "group": G},
          {"label": "Semi-finished (SM)", "value": round(nat.get("SM", 0), 1), "unit": "MT", "format": "number", "group": G},
          {"label": "Scrap (SC)", "value": round(nat.get("SC", 0), 1), "unit": "MT", "format": "number", "group": G},
          {"label": "Ready @ dispatch", "value": round(stg.get("Dispatch", 0), 1), "unit": "MT", "format": "number", "group": G},
          {"label": "Rework + rejection", "value": round(risk, 1), "unit": "MT", "format": "number", "group": G},
          {"label": "Item groups", "value": len(grp), "format": "number", "group": G},
          {"label": "Godowns", "value": len(gdn), "format": "number", "group": G},
          {"label": "Stock lines", "value": len(rows), "format": "number", "group": G}]
    if wt:
        W = "WIP stock (work orders)"
        kp += [{"label": "Total WIP", "value": round(wt["mt"], 1), "unit": "MT", "format": "number", "group": W},
               {"label": "Active work orders", "value": wt["wo"], "format": "number", "group": W},
               {"label": "WIP older than 15 days", "value": round(wt["o15"], 1), "unit": "MT", "format": "number", "group": W},
               {"label": "WIP older than 30 days", "value": round(wt["o30"], 1), "unit": "MT", "format": "number", "group": W}]
    summary = {"as_on": label, "total_mt": round(T, 2), "by_nature_mt": {k: round(v, 2) for k, v in nat.items()},
               "by_division_mt": [[k, round(v, 2)] for k, v in div], "top_groups_mt": [[k, round(v, 2)] for k, v in grp[:5]],
               "top_godowns_mt": [[k, round(v, 2)] for k, v in gdn[:5]], "rework_rejection_mt": round(risk, 2),
               "wip": wt or {"note": wip.get("note", "")}}
    return {"label": label, "prev_label": "", "unit": "MT", "snapshot": True,
            "columns_used": {k: (H[v] if v >= 0 else "— not found —") for k, v in C.items()},
            "results": results, "sections": sections, "kpis": kp, "summary": summary,
            "files": {"dashboard": dashboard(rows, f"{label} · {source}", wip)},
            "checks": [{"check": n, "ok": ok} for n, ok in checks], "sql": sql,
            "row_counts": {k: v["row_count"] for k, v in results.items()}}
