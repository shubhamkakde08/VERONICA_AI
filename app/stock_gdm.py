"""Stock MIS - shared Godown Master (one copy on the server, every user sees it).

GET  /api/stock-mis/godown-master   signed-in user: which master the server uses
POST /api/stock-mis/godown-master   admin only, header X-Veronica: 1, JSON {"m": {code: [name, plant, dept]}, "src": "..."}
The file data/godown_master.json is injected into the Stock MIS page by the engine."""
from __future__ import annotations

import json
import logging
import re
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from . import config, store

router = APIRouter()
log = logging.getLogger("veronica.stock_gdm")
FILE = config.BASE_DIR / "data" / "godown_master.json"
AUDIT = config.BASE_DIR / "logs" / "godown_master_audit.log"
MAX_BYTES = 2 * 1024 * 1024
CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_/ .]{0,19}$")


def _user(request: Request) -> dict:
    tok = request.cookies.get("rb_sess", "")
    u = store.get_user_by_session(tok) if tok else None
    if not u:
        raise HTTPException(401, "Please sign in to VERONICA.")
    return u


def _clean(s, n=120) -> str:
    return re.sub(r"[\x00-\x1f<>]", "", str(s if s is not None else "")).strip()[:n]


@router.get("/api/stock-mis/godown-master")
def info(request: Request):
    _user(request)
    if not FILE.is_file():
        return {"ok": True, "server": False}
    try:
        j = json.loads(FILE.read_text(encoding="utf-8"))
        return {"ok": True, "server": True, "src": j.get("src"), "ts": j.get("ts"), "by": j.get("by"), "count": len(j.get("m") or {})}
    except Exception:
        return {"ok": True, "server": False}


@router.post("/api/stock-mis/godown-master")
async def publish(request: Request):
    if request.headers.get("x-veronica") != "1":
        raise HTTPException(400, "Missing header.")
    u = _user(request)
    if not store.get_role(u["role"]).get("is_admin"):
        return JSONResponse({"ok": False, "error": "Only an admin can publish the godown master for all users."}, status_code=403)
    raw = await request.body()
    if not raw or len(raw) > MAX_BYTES:
        return JSONResponse({"ok": False, "error": "Empty or larger than 2 MB."}, status_code=400)
    try:
        body = json.loads(raw.decode("utf-8"))
        m_in = body.get("m") or {}
        assert isinstance(m_in, dict)
    except Exception:
        return JSONResponse({"ok": False, "error": "Bad request body."}, status_code=400)
    m = {}
    for c, v in m_in.items():
        c = _clean(c, 20)
        if not c or not CODE.match(c) or not isinstance(v, (list, tuple)):
            continue
        v = list(v) + ["", "", ""]
        m[c] = [_clean(v[0]), _clean(v[1], 20), _clean(v[2], 60)]
    if not m or len(m) > 5000:
        return JSONResponse({"ok": False, "error": "No valid godown rows (need GODOWN_CODE and DEPARTMENT)."}, status_code=400)
    ts = int(time.time() * 1000)
    src = _clean(body.get("src") or "Godown master", 80)
    doc = {"m": m, "src": src, "ts": ts, "by": u.get("name") or "", "at": time.strftime("%d-%b-%Y %H:%M")}
    FILE.parent.mkdir(parents=True, exist_ok=True)
    if FILE.is_file():
        FILE.replace(FILE.with_name("godown_master.prev.json"))
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    tmp.replace(FILE)
    try:
        from . import dash
        with dash._lock:
            for k in [k for k in dash._cache if k and k[0] == "stock-mis"]:
                dash._cache.pop(k, None)
    except Exception:
        pass
    try:
        AUDIT.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": doc["at"], "user": u.get("name"), "id": u.get("id"), "count": len(m), "src": src}) + "\n")
    except Exception:
        pass
    log.info("godown master published by %s: %d godowns", u.get("name"), len(m))
    return {"ok": True, "count": len(m), "ts": ts, "src": src, "at": doc["at"], "by": doc["by"]}
