"""Per-user dashboard rights, set by an admin on /admin/dashboard-access.

For each user one of three settings (saved in data/dash_access.json):
  * role default  - no entry: the user sees the dashboards their role allows (old behaviour)
  * all           - "*": every live dashboard, whatever the role
  * selected      - a list of dashboard keys: ONLY these dashboards
A dashboard granted here may be opened even when the role's table list does not cover its ERP views: the views of
the granted dashboards are added for that user (private views such as the employee master stay blocked)."""
from __future__ import annotations

import html
import json
import logging
import threading

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import config, store

log = logging.getLogger("dash_access")
router = APIRouter()
FILE = config.BASE_DIR / "data" / "dash_access.json"
_lock = threading.Lock()


def _load() -> dict:
    try:
        d = json.loads(FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def get(user: dict):
    """None = role default, "*" = all dashboards, list = only these."""
    v = _load().get(str(user["id"]))
    if v == "*" or isinstance(v, list):
        return v
    return None


def set_(user_id: int, mode: str, names: list[str]) -> object:
    from .dash import DASHBOARDS
    with _lock:
        d = _load()
        if mode == "all":
            d[str(user_id)] = "*"
        elif mode == "some":
            d[str(user_id)] = [n for n in dict.fromkeys(names or []) if n in DASHBOARDS]
        else:
            d.pop(str(user_id), None)
        FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
        tmp.replace(FILE)
        return d.get(str(user_id))


def _admin(user: dict) -> bool:
    return bool(store.get_role(user["role"]).get("is_admin"))


def ok(user: dict, name: str, sk: dict | None) -> bool:
    """May this user open dashboard `name`?"""
    if not sk:
        return False
    if _admin(user):
        return True
    g = get(user)
    if g is None:
        return store.skill_allowed(sk, user)
    return g == "*" or name in g


def skill_ok(sk: dict, user: dict) -> bool:
    """Same rule for a report skill used inside a dashboard (Director MIS areas)."""
    if _admin(user):
        return True
    g = get(user)
    if g is None:
        return store.skill_allowed(sk, user)
    if g == "*":
        return True
    from .dash import DASHBOARDS
    return any(DASHBOARDS[n][0] == sk.get("name") for n in g if n in DASHBOARDS)


def extra_tables(user: dict) -> list[str]:
    """ERP views of the dashboards granted on this page (added to the role's list for this user's dashboards)."""
    g = get(user)
    if g is None or _admin(user):
        return []
    from .access import skill_tables
    from .dash import DASHBOARDS
    from . import engines as _engines
    names = list(DASHBOARDS) if g == "*" else [n for n in g if n in DASHBOARDS]
    eng = _engines.load()
    out: set = set()
    for n in names:
        skill, eng_name, _, _ = DASHBOARDS[n]
        sk = store.get_skill(skill)
        if sk:
            out |= skill_tables(sk)
            try:
                st = json.loads(sk.get("sql_template") or "{}")
                if isinstance(st, dict) and isinstance(st.get("source"), str):
                    out.add(st["source"].upper())
            except ValueError:
                pass
        e = eng.get(eng_name)
        if e is not None:
            src = getattr(e, "DEFAULT_SOURCE", None)
            if isinstance(src, str):
                out.add(src.upper())
            v = getattr(e, "V", None)
            if isinstance(v, dict):
                out |= {x.upper() for x in v.values() if isinstance(x, str) and x.upper().startswith("VIEW_")}
    if g == "*" or "director-mis" in names:     # the director page is built from every area
        for n, (skill, eng_name, _, _) in DASHBOARDS.items():
            e = eng.get(eng_name)
            src = getattr(e, "DEFAULT_SOURCE", None) if e is not None else None
            if isinstance(src, str):
                out.add(src.upper())
    return sorted(out)



def granted_skill(sk: dict, user: dict) -> bool:
    """True when an admin granted (on the access page) a dashboard that is built from this report skill."""
    g = get(user)
    if g is None or not sk:
        return False
    from .dash import DASHBOARDS
    names = list(DASHBOARDS) if g == "*" else [n for n in g if n in DASHBOARDS]
    return any(DASHBOARDS[n][0] == sk.get("name") for n in names)


def accessible(user: dict) -> list[tuple[str, str]]:
    """(key, title) of every live dashboard this user may open."""
    from .dash import DASHBOARDS
    out = []
    for n, (skill, _, title, _) in DASHBOARDS.items():
        sk = store.get_skill(skill)
        if sk and ok(user, n, sk):
            out.append((n, title))
    return out


def _key(cmd: str) -> str:
    return cmd.lower().replace("_", "-").strip("-")


def slash(cmd: str, user: dict) -> str | None:
    """Chat commands for live dashboards: /dashboards lists them, /stock-mis (any dashboard key) opens one.
    Returns an instruction for the assistant, or None when the command is not a dashboard command."""
    from .dash import DASHBOARDS, link
    k = _key(cmd)
    alias = {n.replace("-", ""): n for n in DASHBOARDS}
    k = k if k in DASHBOARDS else alias.get(k.replace("-", ""), k)
    if k in ("dashboards", "dashboard", "dash", "live"):
        mine = accessible(user)
        if not mine:
            return ("(User typed /dashboards but no live dashboard is in their access. Reply ONLY with a short polite line in their "
                    "language: \"I'm sorry, no dashboards are in your access yet. Please contact your admin.\")")
        lines = "\n".join(f"- [{t}]({link(user, n)})  ·  /{n}" for n, t in mine)
        return ("(User typed /dashboards. Reply in their language with one short intro line, then EXACTLY this list of clickable links, "
                f"unchanged, nothing else:\n{lines}\n)")
    if k not in DASHBOARDS:
        return None
    skill, _, title, sub = DASHBOARDS[k]
    sk = store.get_skill(skill)
    if not ok(user, k, sk):
        try:
            from . import security
            security.denied(user, "report_blocked", f"dashboard command /{k}", "")
        except Exception:
            pass
        return ("(User tried a dashboard that is outside their access. Reply ONLY with a short polite line in their language like "
                "\"I'm sorry, this information is not in your access. Please contact your admin.\" - no reason, no role or permission details.)")
    return (f"(User typed /{k} = the live dashboard '{title}' ({sub}). Do NOT run any report. Reply in their language with one short line "
            f"and this clickable link exactly: [Open {title}]({link(user, k)}) . Mention that it opens with the latest ERP data.)")


def me_entries(user: dict) -> list[dict]:
    """Extra chips for the chat's Reports list: one per live dashboard (opens the link via its /command)."""
    try:
        return [{"name": n, "title": f"📊 {t}"} for n, t in accessible(user)]
    except Exception:
        return []

# ------------------------------------------------------------------ admin page
def _viewer(request: Request) -> dict | None:
    tok = request.cookies.get("rb_sess", "")
    return store.get_user_by_session(tok) if tok else None


def _need_admin(request: Request) -> dict:
    u = _viewer(request)
    if not u:
        raise HTTPException(401, "Please sign in to VERONICA.")
    if not _admin(u):
        try:
            from . import security
            security.denied(u, "admin_blocked", "dashboard access page", "web")
        except Exception:
            pass
        raise HTTPException(403, "Admins only.")
    return u


@router.get("/api/admin/dash-access")
def api_list(request: Request):
    _need_admin(request)
    from .dash import DASHBOARDS
    dashes = [{"key": n, "title": t, "skill": s} for n, (s, _, t, _) in DASHBOARDS.items()]
    skills = {d["key"]: store.get_skill(d["skill"]) for d in dashes}
    data = _load()
    users = []
    for u in store.list_users():
        role = store.get_role(u["role"]) if u.get("role") else {}
        is_admin = bool(role.get("is_admin"))
        by_role = [d["key"] for d in dashes if skills[d["key"]] and (is_admin or store.skill_allowed(skills[d["key"]], u))]
        g = data.get(str(u["id"]))
        users.append({"id": u["id"], "name": u.get("name"), "username": u.get("username") or "", "role": u.get("role"),
                      "division": u.get("division") or "", "active": u.get("active", True), "admin": is_admin,
                      "mode": "all" if g == "*" else ("some" if isinstance(g, list) else "role"),
                      "names": g if isinstance(g, list) else [], "by_role": by_role})
    return {"dashboards": dashes, "users": users}


@router.post("/api/admin/dash-access")
async def api_save(request: Request):
    me = _need_admin(request)
    if request.headers.get("x-veronica") != "1":
        raise HTTPException(400, "Bad request.")
    try:
        body = await request.json()
        uid, mode, names = int(body["user_id"]), body.get("mode"), body.get("names") or []
    except Exception:
        raise HTTPException(400, "Bad request.")
    if mode not in ("role", "all", "some") or not isinstance(names, list) or not all(isinstance(x, str) for x in names):
        raise HTTPException(400, "Bad request.")
    u = store.get_user(uid)
    if not u:
        raise HTTPException(404, "No such user.")
    got = set_(uid, mode, names)
    log.info("dashboard access of user #%s (%s) set to %s by %s", uid, u.get("name"), got if got is not None else "role default", me.get("name"))
    try:
        from . import security
        security.denied(me, "rbac_change", f"dashboard access of {u.get('name')} set to "
                        f"{'all dashboards' if got == '*' else (', '.join(got) if isinstance(got, list) else 'role default')}",
                        "web", notify=False)
    except Exception:
        pass
    try:
        from . import dash
        dash._cache.clear()
    except Exception:
        pass
    return {"user_id": uid, "mode": mode, "names": got if isinstance(got, list) else []}


@router.get("/admin/dashboard-access", response_class=HTMLResponse)
def page(request: Request):
    u = _viewer(request)
    if not u:
        return RedirectResponse("/?next=/admin/dashboard-access", status_code=303)
    _need_admin(request)
    return HTMLResponse(PAGE.replace("%NAME%", html.escape(config.ASSISTANT_NAME)),
                        headers={"Cache-Control": "no-store", "X-Frame-Options": "SAMEORIGIN"})


PAGE = r"""<!doctype html><html lang="en" data-theme="dark"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>%NAME% · Dashboard access</title>
<script>(function(){var t=null;try{t=localStorage.getItem('dash-theme')}catch(e){}document.documentElement.setAttribute('data-theme',t==='light'?'light':'dark')})();</script>
<style>
:root[data-theme=dark]{color-scheme:dark;--bg:#04070e;--tx:#e8edf5;--mu:#7c889c;--card:rgba(255,255,255,.035);--ln:rgba(255,255,255,.09);--chip:#cfe7ff;--chipb:rgba(120,200,255,.25);--acc:#3b8cff;--ok:#34d399;--warn:#f5b93b;--in:#0a1424}
:root[data-theme=light]{color-scheme:light;--bg:#eef2f8;--tx:#121826;--mu:#5b6578;--card:#fff;--ln:rgba(20,30,50,.12);--chip:#1d4f86;--chipb:rgba(30,90,160,.3);--acc:#2563eb;--ok:#059669;--warn:#b45309;--in:#fff}
*{box-sizing:border-box}body{margin:0;font:14px/1.5 Inter,Segoe UI,system-ui,sans-serif;color:var(--tx);background:var(--bg);padding:24px 16px 60px}
.w{max-width:1100px;margin:0 auto}h1{font-size:20px;margin:0}.sub{color:var(--mu);margin:4px 0 16px}
.bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:14px}
input.q{height:36px;border-radius:10px;border:1px solid var(--chipb);background:var(--in);color:var(--tx);padding:0 12px;min-width:240px;font:inherit}
.btn{padding:8px 14px;border-radius:10px;border:1px solid var(--chipb);background:rgba(59,140,255,.12);color:var(--chip);font:inherit;font-weight:600;cursor:pointer;text-decoration:none}
.btn.pri{background:var(--acc);color:#fff;border-color:var(--acc)}.btn:disabled{opacity:.5}
.u{border:1px solid var(--ln);background:var(--card);border-radius:14px;padding:14px 16px;margin-bottom:10px}
.u h3{margin:0;font-size:15px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}.u h3 small{color:var(--mu);font-weight:500;font-size:12px}
.tag{font-size:11px;font-weight:700;padding:2px 8px;border-radius:999px;border:1px solid var(--chipb);color:var(--chip)}
.tag.all{border-color:var(--ok);color:var(--ok)}.tag.some{border-color:var(--warn);color:var(--warn)}
.modes{display:flex;gap:6px;flex-wrap:wrap;margin:10px 0 8px}
.modes label{display:flex;gap:6px;align-items:center;border:1px solid var(--ln);border-radius:10px;padding:6px 10px;cursor:pointer;font-size:13px}
.modes label:has(input:checked){border-color:var(--acc);background:rgba(59,140,255,.12)}
.ds{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:6px}
.ds label{display:flex;gap:8px;align-items:center;font-size:13px;padding:5px 8px;border-radius:8px;border:1px solid var(--ln)}
.ds label.off{opacity:.45}.ds label em{margin-left:auto;font-style:normal;font-size:10.5px;color:var(--mu)}
.row{display:flex;gap:8px;align-items:center;margin-top:10px;flex-wrap:wrap}.msg{font-size:12.5px;color:var(--mu)}
.note{font-size:12.5px;color:var(--mu);border:1px dashed var(--ln);border-radius:10px;padding:10px 12px;margin-bottom:14px}
</style></head><body><div class="w">
<h1>🔐 Dashboard access</h1><div class="sub">Choose, per user, which live dashboards they can open.</div>
<div class="note"><b>Role default</b> = what the user's role allows today (shown greyed below). <b>All dashboards</b> = every dashboard. <b>Only selected</b> = just the ticked ones, nothing else.
Changes apply at once (the user may need to reopen Dashboards). A granted dashboard also works in chat: its report command and /dashboards, /stock-mis style links. Admins always see everything. Division / plant locks still apply inside each dashboard.</div>
<div class="bar"><input class="q" id="q" placeholder="Search user, login or role…"><button class="btn" id="th">Theme</button><a class="btn" href="/">← VERONICA</a><span class="msg" id="gm"></span></div>
<div id="list">Loading…</div></div>
<script>
'use strict';
const E=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let D=null;
document.getElementById('th').onclick=()=>{const t=document.documentElement.getAttribute('data-theme')==='dark'?'light':'dark';document.documentElement.setAttribute('data-theme',t);try{localStorage.setItem('dash-theme',t)}catch(e){}};
async function load(){const r=await fetch('/api/admin/dash-access',{credentials:'same-origin'});if(!r.ok){document.getElementById('list').textContent='Could not load ('+r.status+').';return}D=await r.json();draw()}
function tag(u){return u.admin?'<span class="tag all">admin · everything</span>':u.mode==='all'?'<span class="tag all">all dashboards</span>':u.mode==='some'?`<span class="tag some">only ${u.names.length} selected</span>`:'<span class="tag">role default</span>'}
function card(u){const id='u'+u.id;return `<div class="u" id="${id}" data-q="${E((u.name+' '+u.username+' '+u.role).toLowerCase())}"><h3>${E(u.name)} <small>${E(u.username||'no web login')} · role ${E(u.role)}${u.division?' · division '+E(u.division):''}${u.active?'':' · inactive'}</small>${tag(u)}</h3>
 ${u.admin?'<div class="msg" style="margin-top:6px">Admins can open every dashboard.</div>':`<div class="modes">${[['role','Role default'],['all','All dashboards'],['some','Only selected']].map(([m,l])=>`<label><input type="radio" name="m${u.id}" value="${m}" ${u.mode===m?'checked':''}> ${l}</label>`).join('')}</div>
 <div class="ds">${D.dashboards.map(d=>`<label><input type="checkbox" value="${E(d.key)}"> ${E(d.title)}<em></em></label>`).join('')}</div>
 <div class="row"><button class="btn pri" data-save>Save</button><span class="msg"></span></div>`}</div>`}
function sync(el,u){if(u.admin)return;const m=el.querySelector('input[type=radio]:checked').value;el.querySelectorAll('.ds label').forEach(l=>{const cb=l.querySelector('input'),k=cb.value,role=u.by_role.includes(k);
 if(m==='role'){cb.checked=role;cb.disabled=true;l.classList.toggle('off',!role);l.querySelector('em').textContent=role?'by role':''}
 else if(m==='all'){cb.checked=true;cb.disabled=true;l.classList.remove('off');l.querySelector('em').textContent=''}
 else{cb.disabled=false;l.classList.remove('off');l.querySelector('em').textContent=role?'role has it':''}})}
function draw(){const L=document.getElementById('list');L.innerHTML=D.users.map(card).join('');
 D.users.forEach(u=>{const el=document.getElementById('u'+u.id);if(u.admin)return;
  el.querySelectorAll('.ds input').forEach(cb=>{if(u.mode==='some')cb.checked=u.names.includes(cb.value)});sync(el,u);
  el.querySelectorAll('input[type=radio]').forEach(r=>r.onchange=()=>{if(r.value==='some'&&!el.querySelectorAll('.ds input:checked').length)el.querySelectorAll('.ds input').forEach(cb=>cb.checked=u.by_role.includes(cb.value));
   if(r.value==='some'){el.querySelectorAll('.ds input').forEach(cb=>cb.disabled=false)}sync(el,u);if(r.value==='some')el.querySelectorAll('.ds input').forEach(cb=>{})});
  el.querySelector('[data-save]').onclick=async e=>{const b=e.target,msg=el.querySelector('.row .msg');const m=el.querySelector('input[type=radio]:checked').value;const names=[...el.querySelectorAll('.ds input:checked')].map(c=>c.value);
   if(m==='some'&&!names.length&&!confirm('No dashboard ticked: this user will see no dashboards. Save?'))return;
   b.disabled=true;msg.textContent='Saving…';
   try{const r=await fetch('/api/admin/dash-access',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-Veronica':'1'},body:JSON.stringify({user_id:u.id,mode:m,names})});
    if(!r.ok)throw new Error((await r.json().catch(()=>({}))).detail||r.status);const j=await r.json();u.mode=j.mode;u.names=j.names;el.querySelector('h3 .tag').outerHTML=tag(u);msg.textContent='Saved ✓'}
   catch(x){msg.textContent='Could not save: '+x.message}finally{b.disabled=false}}})}
document.getElementById('q').oninput=e=>{const q=e.target.value.trim().toLowerCase();document.querySelectorAll('.u').forEach(u=>u.style.display=!q||u.dataset.q.includes(q)?'':'none')};
load();
</script></body></html>"""
