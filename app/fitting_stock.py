"""Fitting Trading P&L - month-end stock sheets (upload of the ERP 'Stock Sheet Fitting - Itemwise' Excel).

POST /api/fitting-stock/upload   body = the .xlsx bytes; header X-Veronica: 1; signed-in user with the Fitting P&L dashboard
GET  /api/fitting-stock/list     months saved
The month is read from the sheet's 'Period from .. to ..' line; it becomes that month's closing and next month's opening."""
from __future__ import annotations

import json
import logging
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from . import config, dash_access, store

router = APIRouter()
log = logging.getLogger("veronica.fitting_stock")
MAX_BYTES = 15 * 1024 * 1024
AUDIT = config.BASE_DIR / "logs" / "fitting_stock_audit.log"


def _user(request: Request) -> dict:
    tok = request.cookies.get("rb_sess", "")
    u = store.get_user_by_session(tok) if tok else None
    if not u:
        raise HTTPException(401, "Please sign in to VERONICA.")
    if not dash_access.ok(u, "fitting-pl", store.get_skill("fitting_trading_pl")):
        raise HTTPException(403, "The Fitting Trading P&L is not in your access.")
    return u


def _audit(u: dict, what: str) -> None:
    try:
        AUDIT.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "user": u.get("name"), "id": u.get("id"), "what": what}) + "\n")
    except Exception:
        pass


@router.get("/api/fitting-stock/list")
def list_months(request: Request):
    _user(request)
    from .engines import fitting_pl as F
    out = []
    if F.SNAP_DIR.is_dir():
        for p in sorted(F.SNAP_DIR.glob("stock_*.json")):
            try:
                j = json.loads(p.read_text(encoding="utf-8"))
                out.append({"month": j.get("month"), "source": j.get("source"), "as_on": j.get("as_on"), "rows": len(j.get("rows") or [])})
            except Exception:
                continue
    return {"ok": True, "months": out}


@router.post("/api/fitting-stock/upload")
async def upload(request: Request):
    if request.headers.get("x-veronica") != "1":
        raise HTTPException(400, "Missing header.")
    u = _user(request)
    data = await request.body()
    if not data or len(data) > MAX_BYTES:
        return JSONResponse({"ok": False, "error": "Empty file or larger than 15 MB."}, status_code=400)
    if data[:2] != b"PK":
        return JSONResponse({"ok": False, "error": "Not an .xlsx file (save the ERP export as .xlsx)."}, status_code=400)
    from .engines import fitting_pl as F
    try:
        ym, rows = F.parse_stock_excel(data)
    except F.EngineError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    if not rows:
        return JSONResponse({"ok": False, "error": "No trading fitting stock lines (item codes H.., nature TRD) in this sheet."}, status_code=400)
    F.save_snap(ym, rows, "uploaded stock sheet", time.strftime("%Y-%m-%d %H:%M"))
    try:                                   # drop cached P&L pages so the next open uses the new stock
        from . import dash
        with dash._lock:
            for k in [k for k in dash._cache if k and k[0] == "fitting-pl"]:
                dash._cache.pop(k, None)
    except Exception:
        pass
    _audit(u, f"uploaded stock sheet {ym}: {len(rows)} lines")
    log.info("fitting stock %s uploaded by %s (%d lines)", ym, u.get("name"), len(rows))
    return {"ok": True, "month": ym, "rows": len(rows)}
