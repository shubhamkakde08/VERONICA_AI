"""Seamless & BA Production + Scrap (/tubingprod) - rebuilt from Power BI 'Seamless(Pipe_Tube_BA)_Production_Details_Report.pbix'.

Source VIEW_TUBING_PBI (one row per production entry / job card line). Quantities in KG.
  Production Qty (MT)        = SUM(QTYRECD) / 1000
  Production + Scrap (MT)    = SUM(QTYPROD) / 1000
  Total Scrap (MT)           = SUM(ACTUAL_RM_SCRAP) / 1000
  Job cards                  = COUNT(DISTINCT WO_VRNO)
  Scrap %                    = Scrap / (Production + Scrap) * 100
  ITEM_GRP  = 'FG Seamless' for FG Seamless and Seamless U-Tube, else ITEM_GROUP
  PROCESS   = 'Bright Annealling Against Solution' when PLANT_CODE='BA' AND ITEM_GROUP='FG Seamless'
              AND EQPT_NAME='Bright Against Solution', else PROCESS_NAME
The page holds the whole financial year (month level) so its month buttons, plant / item group / job card type /
machine slicers and the month-on-month insights work in the browser; job cards are counted as distinct WO_VRNO
for whatever is selected (every grouped row carries the list of its job cards)."""
from __future__ import annotations

import base64
import datetime as dt
import io
import json
import re
from pathlib import Path

from .. import config, datadb

ENGINE = "tubing_prod"
DEFAULT_SOURCE = "VIEW_TUBING_PBI"
TEMPLATE = Path(__file__).resolve().parent.parent / "templates" / "dashboards" / "tubing_prod_v1.html"
BA_PLANTS, SMLS_PLANTS = ["BA", "SMLST"], ["SMLP2", "SMLSP"]


class EngineError(Exception):
    pass


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _s(v) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()


def fy_start(d: dt.date) -> dt.date:
    return dt.date(d.year if d.month >= 4 else d.year - 1, 4, 1)


def _q(sql, allowed, n=600_000):
    return datadb.run_select(sql, allowed, max_rows=n, timeout=config.ENGINE_QUERY_TIMEOUT_SECONDS)


def _view(allowed) -> str:
    have = {t.lower(): t for t in datadb._all_tables()}
    v = have.get(DEFAULT_SOURCE.lower())
    if not v:
        raise EngineError(f"{DEFAULT_SOURCE} is not in the ERP replica yet (waiting for the Oracle -> MySQL sync).")
    return v


def run(skill: dict, from_date: str, to_date: str, allowed: list[str], division: str = "BOTH", user: dict | None = None) -> dict:
    d1, d2 = dt.date.fromisoformat(from_date), dt.date.fromisoformat(to_date)
    if (division or "").upper() == "U1":
        raise EngineError("Seamless / BA production is division U2 - this report is not available for a U1-locked user.")
    v = _view(allowed)
    fy = fy_start(d2)
    lo = min(fy, d1)
    rng = f"VRDATE >= '{lo.isoformat()}' AND VRDATE <= '{d2.isoformat()} 23:59:59'"
    sql = (f"SELECT DATE_FORMAT(VRDATE,'%Y-%m'), PLANT_CODE, ITEM_GROUP, PROCESS_NAME, JOBCARD_TYPE, EQPT_NAME, FINAL_GRADE, EMP_NAME1, WO_VRNO, "
           f"SUM(QTYRECD), SUM(QTYPROD), SUM(ACTUAL_RM_SCRAP), COUNT(*) FROM `{v}` WHERE {rng} GROUP BY 1,2,3,4,5,6,7,8,9")
    res = _q(sql, allowed)
    if res.get("truncated"):
        raise EngineError("Too many production lines for one page - choose a shorter period.")
    dims = {k: {} for k in ("m", "p", "g", "pr", "j", "e", "fg", "op", "wo")}

    def ix(k, val):
        d = dims[k]
        if val not in d:
            d[val] = len(d)
        return d[val]

    groups: dict = {}
    for m, plant, grp, proc, jct, eq, fg, op, wo, qr, qp, sc, n in res["rows"]:
        plant, grp0, proc, jct, eq, fg, op = _s(plant), _s(grp), _s(proc), _s(jct).upper(), _s(eq), _s(fg), _s(op)
        grp = "FG Seamless" if grp0 in ("FG Seamless", "Seamless U-Tube") else (grp0 or "(blank)")
        if plant == "BA" and grp0 == "FG Seamless" and eq == "Bright Against Solution":
            proc = "Bright Annealling Against Solution"
        key = (ix("m", str(m)), ix("p", plant or "(blank)"), ix("g", grp), ix("pr", proc or "(blank)"), ix("j", jct or "(blank)"),
               ix("e", eq or "(blank)"), ix("fg", fg or "(blank)"), ix("op", op or "(blank)"))
        g = groups.get(key)
        if g is None:
            g = groups[key] = [0.0, 0.0, 0.0, 0, []]
        g[0] += _f(qr); g[1] += _f(qp); g[2] += _f(sc); g[3] += int(n or 0)
        g[4].append(ix("wo", _s(wo)))
    rows = [[*k, round(g[0], 3), round(g[1], 3), round(g[2], 3), g[3], sorted(set(g[4]))] for k, g in groups.items()]
    daily = [[str(a)[:10], _s(b), round(_f(c), 3), round(_f(e), 3)] for a, b, c, e in
             _q(f"SELECT DATE(VRDATE), PLANT_CODE, SUM(QTYPROD), SUM(ACTUAL_RM_SCRAP) FROM `{v}` WHERE {rng} GROUP BY 1,2", allowed)["rows"]]
    dq = [[str(r[0])[:10], *[_s(x) for x in r[1:6]], round(_f(r[6]), 3), round(_f(r[7]), 3), round(_f(r[8]), 3)] for r in
          _q(f"SELECT VRDATE, VRNO, PLANT_CODE, PROCESS_NAME, EQPT_NAME, WO_VRNO, QTYRECD, ACTUAL_RM_SCRAP, QTYPROD FROM `{v}` "
             f"WHERE {rng} AND ABS(QTYPROD - QTYRECD - ACTUAL_RM_SCRAP) > 1 ORDER BY ABS(QTYPROD - QTYRECD - ACTUAL_RM_SCRAP) DESC", allowed, 2000)["rows"]]
    pfy, pto = dt.date(fy.year - 1, 4, 1), dt.date(d2.year - 1, d2.month, d2.day) if not (d2.month == 2 and d2.day == 29) else dt.date(d2.year - 1, 2, 28)
    prev = [[str(a), _s(b), round(_f(c), 3), round(_f(e), 3), round(_f(f), 3)] for a, b, c, e, f in
            _q(f"SELECT DATE_FORMAT(VRDATE,'%Y-%m'), PLANT_CODE, SUM(QTYRECD), SUM(QTYPROD), SUM(ACTUAL_RM_SCRAP) FROM `{v}` "
               f"WHERE VRDATE >= '{pfy.isoformat()}' AND VRDATE <= '{pto.isoformat()} 23:59:59' GROUP BY 1,2", allowed)["rows"]]
    dn = {k: [x for x, _ in sorted(d.items(), key=lambda t: t[1])] for k, d in dims.items()}
    sel_months = [m for m in dn["m"] if f"{d1:%Y-%m}" <= m <= f"{d2:%Y-%m}"]
    data = {"dims": dn, "rows": rows, "daily": daily, "dq": dq, "prev": prev, "sel": sel_months,
            "fy": f"{fy.year}-{str(fy.year + 1)[2:]}", "fy_start": fy.isoformat(), "from": d1.isoformat(), "to": d2.isoformat(),
            "built": dt.datetime.now().strftime("%d-%b-%Y %H:%M"), "source": v, "ba": BA_PLANTS, "smls": SMLS_PLANTS}

    # ---- figures for the chat / briefing (selected months, all plants)
    mi = {m: i for i, m in enumerate(dn["m"])}
    sm = {mi[m] for m in sel_months}
    S = [r for r in rows if r[0] in sm]

    def tot(L):
        qr = sum(r[8] for r in L); qp = sum(r[9] for r in L); sc = sum(r[10] for r in L)
        wos = set()
        for r in L:
            wos.update(r[12])
        return qr, qp, sc, len(wos)
    T = tot(S)
    pn = dn["p"]
    by_plant = []
    for pi, p in enumerate(pn):
        t = tot([r for r in S if r[1] == pi])
        if t[1]:
            by_plant.append((p, t))
    grpn = {"BA + SMLST": BA_PLANTS, "SMLP2 + SMLSP": SMLS_PLANTS}
    label = f"{d1:%d-%b-%y} → {d2:%d-%b-%y}"
    kpis = [{"label": "Production", "value": round(T[0] / 1000, 2), "unit": "MT", "format": "number", "group": "All plants"},
            {"label": "Production + scrap", "value": round(T[1] / 1000, 2), "unit": "MT", "format": "number", "group": "All plants"},
            {"label": "Scrap", "value": round(T[2] / 1000, 2), "unit": "MT", "format": "number", "group": "All plants"},
            {"label": "Scrap %", "value": round(T[2] / T[1] * 100, 2) if T[1] else 0, "format": "percent", "group": "All plants", "better": "down"},
            {"label": "Job cards", "value": T[3], "format": "number", "group": "All plants"}]
    for nm, pl in grpn.items():
        t = tot([r for r in S if pn[r[1]] in pl])
        kpis += [{"label": "Production", "value": round(t[0] / 1000, 2), "unit": "MT", "format": "number", "group": nm},
                 {"label": "Scrap %", "value": round(t[2] / t[1] * 100, 2) if t[1] else 0, "format": "percent", "group": nm, "better": "down"}]
    cols = ["Plant", "Item group", "Process", "FINAL prod+scrap MT", "INTER prod+scrap MT", "Total prod+scrap MT",
            "FINAL scrap MT", "INTER scrap MT", "Total scrap MT", "Scrap %", "Production MT", "Job cards"]
    mat = {}
    for r in S:
        k = (pn[r[1]], dn["g"][r[2]], dn["pr"][r[3]])
        a = mat.setdefault(k, {"F": [0, 0], "I": [0, 0], "qr": 0, "wo": set()})
        t = "F" if dn["j"][r[4]] == "FINAL" else "I"
        a[t][0] += r[9]; a[t][1] += r[10]; a["qr"] += r[8]; a["wo"].update(r[12])
    mrows = []
    for k in sorted(mat, key=lambda k: (k[0], k[1], -(mat[k]["F"][0] + mat[k]["I"][0]))):
        a = mat[k]; tp = a["F"][0] + a["I"][0]; ts = a["F"][1] + a["I"][1]
        mrows.append([*k, round(a["F"][0] / 1000, 2), round(a["I"][0] / 1000, 2), round(tp / 1000, 2), round(a["F"][1] / 1000, 2),
                      round(a["I"][1] / 1000, 2), round(ts / 1000, 2), round(ts / tp * 100, 2) if tp else 0, round(a["qr"] / 1000, 2), len(a["wo"])])
    results = {"tub_matrix": {"columns": cols, "rows": mrows, "row_count": len(mrows), "truncated": False, "sql": sql}}
    sections = [{"result_id": "tub_matrix", "title": f"Job card-wise production & scrap — {label}", "total_columns": cols[3:9] + [cols[10]]}]
    xl = excel(data, mrows, cols, T, label, by_plant)
    files = {"excel": xl, "dashboard": dashboard(data)}
    checks = [{"check": "Prod + scrap = production + scrap (rows off by more than 1 kg listed on the page)", "ok": not dq},
              {"check": "Data up to the end of the period", "ok": bool(daily) and max(x[0] for x in daily) >= (d2 - dt.timedelta(days=3)).isoformat()}]
    summary = {"period": label, "production_mt": round(T[0] / 1000, 2), "prod_plus_scrap_mt": round(T[1] / 1000, 2), "scrap_mt": round(T[2] / 1000, 2),
               "scrap_pct": round(T[2] / T[1] * 100, 2) if T[1] else 0, "job_cards": T[3],
               "by_plant": {p: {"prod_mt": round(t[0] / 1000, 2), "scrap_pct": round(t[2] / t[1] * 100, 2) if t[1] else 0, "job_cards": t[3]} for p, t in by_plant},
               "note": "Production sums every process stage (a tube is counted at each stage) - it is process throughput, not finished output.",
               "data_quality_rows": len(dq)}
    return {"label": label, "prev_label": "", "results": results, "sections": sections, "kpis": kpis, "summary": summary, "files": files,
            "checks": checks, "sql": sql, "columns_used": {"date": "VRDATE", "production": "QTYRECD", "prod_plus_scrap": "QTYPROD", "scrap": "ACTUAL_RM_SCRAP", "job_card": "WO_VRNO"},
            "row_counts": {"source_groups": len(res["rows"]), "page_rows": len(rows), "dq": len(dq)}}


def excel(D, mrows, cols, T, label, by_plant) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter as L
    wb = Workbook(); ws = wb.active; ws.title = "Summary"
    hdr = PatternFill("solid", fgColor="0B2556"); wf = Font(bold=True, color="FFFFFF")
    ws.append([f"Seamless & BA Production + Scrap · {label}"]); ws["A1"].font = Font(bold=True, size=14)
    ws.append(["All plants", "Production MT", "Prod + scrap MT", "Scrap MT", "Scrap %", "Job cards"])
    ws.append(["Total", round(T[0] / 1000, 2), round(T[1] / 1000, 2), round(T[2] / 1000, 2), round(T[2] / T[1] * 100, 2) if T[1] else 0, T[3]])
    for p, t in by_plant:
        ws.append([p, round(t[0] / 1000, 2), round(t[1] / 1000, 2), round(t[2] / 1000, 2), round(t[2] / t[1] * 100, 2) if t[1] else 0, t[3]])
    for c in ws[2]:
        c.fill = hdr; c.font = wf
    ws.append([]); ws.append(["Job cards are distinct WO_VRNO; plant rows do not add up to the total when a job card runs in two plants."])
    ws.append(["Production sums every process stage: it is process throughput, not finished output."])
    ws.column_dimensions["A"].width = 26
    for i in range(2, 7):
        ws.column_dimensions[L(i)].width = 16

    def sheet(name, head, data, w=None):
        s = wb.create_sheet(name); s.append(head)
        for c in s[1]:
            c.fill = hdr; c.font = wf; c.alignment = Alignment(wrap_text=True)
        for r in data:
            s.append(r)
        s.freeze_panes = "A2"; s.auto_filter.ref = f"A1:{L(len(head))}{max(2, len(data) + 1)}"
        for i, x in enumerate(w or []):
            s.column_dimensions[L(i + 1)].width = x
    sheet("Job card matrix", cols, mrows, [10, 16, 32] + [13] * 9)
    dn = D["dims"]
    mo = {}
    for r in D["rows"]:
        a = mo.setdefault((dn["m"][r[0]], dn["p"][r[1]]), [0, 0, 0])
        a[0] += r[8]; a[1] += r[9]; a[2] += r[10]
    sheet("Monthly", ["Month", "Plant", "Production MT", "Prod + scrap MT", "Scrap MT", "Scrap %"],
          [[m, p, round(a[0] / 1000, 2), round(a[1] / 1000, 2), round(a[2] / 1000, 2), round(a[2] / a[1] * 100, 2) if a[1] else 0] for (m, p), a in sorted(mo.items())], [10, 10, 14, 14, 12, 10])
    sheet("Data quality", ["Date", "Voucher", "Plant", "Process", "Machine", "Job card", "Production kg", "Scrap kg", "Prod + scrap kg"], D["dq"], [11, 14, 8, 24, 30, 14, 12, 10, 12])
    bio = io.BytesIO(); wb.save(bio)
    return bio.getvalue()


def dashboard(D) -> bytes:
    t = TEMPLATE.read_text(encoding="utf-8")
    a = "/*@@DATA@@*/null"
    if t.count(a) != 1:
        raise EngineError("tubing_prod_v1.html template marker missing.")
    return t.replace(a, json.dumps(D, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")).encode("utf-8")
