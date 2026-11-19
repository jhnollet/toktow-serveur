import os
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import RedirectResponse, HTMLResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.middleware.cors import CORSMiddleware

from database import init_db
from eloise_db import init_eloise_db
from routers import auth_router, call1, call2, call3, stock, admin, superviseur, partenaires, onboarding, import_campagne, eloise, toktow_sms, voice_ludvine, dossiers
from routers import asterisk as asterisk_router

app = FastAPI(
    title="TOKTOW CRM — HelloVecard Belgium",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# Static files
app.mount("/static", StaticFiles(directory="static"), name="static")
app.mount("/exports", StaticFiles(directory="exports"), name="exports")
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")
# 10/11 : Asterisk désinstallé -> ne monte le dossier que s il existe (sinon le service ne démarre plus)
import os as _os
if _os.path.isdir("/var/lib/asterisk/sounds"):
    app.mount("/asterisk-sounds", StaticFiles(directory="/var/lib/asterisk/sounds"), name="asterisk_sounds")

# CORS (local only)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://toktow.net"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routers
app.include_router(auth_router.router)
app.include_router(asterisk_router.router)
app.include_router(call1.router)
app.include_router(call2.router)
app.include_router(call3.router)
app.include_router(stock.router)
app.include_router(admin.router)
app.include_router(superviseur.router)
app.include_router(partenaires.router)
app.include_router(onboarding.router)
app.include_router(import_campagne.router)
app.include_router(dossiers.router)
app.include_router(eloise.router)
app.include_router(toktow_sms.router)
app.include_router(voice_ludvine.router)


@app.on_event("startup")
def startup():
    init_eloise_db()
    init_db()


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def root(request: Request):
    host = request.headers.get("host", "").split(":")[0].lower()
    if host in ("eloise.one", "www.eloise.one"):
        return FileResponse("static/eloise_landing.html")
    return RedirectResponse(url="/login")


OFFRE50_MAX = 50

def _offre50_db():
    import sqlite3
    conn = sqlite3.connect("/var/www/toktow/crm.db")
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS eloise_offre50_claims (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tel TEXT UNIQUE NOT NULL,
            position INTEGER NOT NULL,
            claimed_at TEXT NOT NULL
        )
    """)
    return conn


BOT_UA_MARKERS = ("bot", "crawl", "spider", "unshort", "preview", "facebookexternalhit",
                  "curl/", "wget/", "python-requests", "scanner", "unfurl", "whatsapp")

# Plages IP des proxys Google (pré-visite/unfurling de liens dans Gmail/Google Messages) :
# UA identique à un vrai Chrome desktop, donc invisible au filtre BOT_UA_MARKERS ci-dessus.
# Confirmé 01/09/2026 : 49 des 50 "clics" offre50 venaient en fait de ces IP (google-proxy-*.google.com).
import ipaddress as _ipaddress
BOT_IP_NETWORKS = tuple(_ipaddress.ip_network(n) for n in (
    "66.249.64.0/19", "74.125.0.0/16", "64.233.160.0/19",
    "72.14.192.0/18", "209.85.128.0/17", "216.239.32.0/19",
))

def _is_bot_request(request: Request) -> bool:
    ua = request.headers.get("user-agent", "").lower()
    if any(marker in ua for marker in BOT_UA_MARKERS):
        return True
    ip_raw = request.headers.get("x-real-ip") or (request.client.host if request.client else "")
    try:
        ip = _ipaddress.ip_address(ip_raw)
    except ValueError:
        return False
    return any(ip in net for net in BOT_IP_NETWORKS)


@app.get("/offre50/{tel}")
async def offre50(request: Request, tel: str):
    import re as _re
    from datetime import datetime as _dt
    host = request.headers.get("host", "").split(":")[0].lower()
    if host not in ("eloise.one", "www.eloise.one"):
        raise HTTPException(status_code=404)
    if not _re.fullmatch(r"\d{6,15}", tel):
        return RedirectResponse(url="/")
    if _is_bot_request(request):
        # Scanners de sécurité (url-unshort, Google Messages, facebookexternalhit...) pré-visitent
        # les liens des SMS pour les scanner/générer l'aperçu — jamais un vrai clic humain,
        # ne doit ni compter une place ni déclencher le mail d'alerte.
        return RedirectResponse(url="/")

    conn = _offre50_db()
    existing = conn.execute("SELECT position FROM eloise_offre50_claims WHERE tel=?", (tel,)).fetchone()
    if existing:
        conn.close()
        return RedirectResponse(url="https://eloise.one/?promo50=1")

    count = conn.execute("SELECT COUNT(*) as c FROM eloise_offre50_claims").fetchone()["c"]
    if count >= OFFRE50_MAX:
        conn.close()
        return RedirectResponse(url="https://eloise.one/")

    position = count + 1
    conn.execute(
        "INSERT INTO eloise_offre50_claims (tel, position, claimed_at) VALUES (?, ?, ?)",
        (tel, position, _dt.now().isoformat()),
    )
    conn.commit()
    conn.close()

    try:
        eloise._send_email(
            "contact@hellostar.be",
            f"Eloise - offre 50 premiers : demande #{position}/{OFFRE50_MAX}",
            f"<p>Un prospect a ouvert le lien de l'offre 50 premiers (prix bloque 3 ans).</p>"
            f"<p>Telephone : {tel}</p><p>Position : {position}/{OFFRE50_MAX}</p>",
        )
    except Exception:
        pass

    return RedirectResponse(url="https://eloise.one/?promo50=1")


@app.get("/favicon.ico")
async def favicon(request: Request):
    host = request.headers.get("host", "").split(":")[0].lower()
    if host in ("eloise.one", "www.eloise.one"):
        return FileResponse("static/eloise-favicon.ico")
    raise HTTPException(status_code=404)


@app.exception_handler(303)
async def redirect_handler(request: Request, exc):
    return RedirectResponse(url=exc.headers.get("Location", "/login"), status_code=303)


# Filtres Jinja2 personnalisés
def _fmt_date(val):
    """Convertit YYYY-MM-DD ou YYYY-MM-DD HH:MM:SS en JJ/MM/AAAA à HH:MM"""
    if not val:
        return ""
    s = str(val)
    try:
        if "T" in s:
            s = s.replace("T", " ")
        parts = s.split(" ")
        date_part = parts[0]  # YYYY-MM-DD
        time_part = parts[1][:5] if len(parts) > 1 else ""
        y, m, d = date_part.split("-")
        result = f"{d}/{m}/{y}"
        if time_part:
            result += f" à {time_part}"
        return result
    except Exception:
        return s


def _fmt_date_short(val):
    """Convertit YYYY-MM-DD en JJ/MM/AAAA"""
    if not val:
        return ""
    try:
        y, m, d = str(val)[:10].split("-")
        return f"{d}/{m}/{y}"
    except Exception:
        return str(val)


def _ensure_url(val):
    """Ajoute https:// si l'URL n'a pas de protocole"""
    if not val:
        return ""
    s = str(val).strip()
    if s.startswith("http://") or s.startswith("https://"):
        return s
    return "https://" + s


def _tel_be(val):
    """Convertit un numéro belge commençant par 0 en +32XXXXXXXX"""
    if not val:
        return ""
    s = str(val).strip().replace(" ", "").replace("-", "").replace(".", "")
    if s.startswith("00"):
        return "+" + s[2:]
    if s.startswith("0"):
        return "+32" + s[1:]
    return s


# Attacher les filtres à tous les templates via une instance globale
from fastapi.templating import Jinja2Templates as _JT

import json as _json

_templates = _JT(directory="templates")
_templates.env.policies["json.dumps_kwargs"] = {"ensure_ascii": False}
_templates.env.filters["fmt_date"] = _fmt_date
_templates.env.filters["fmt_date_short"] = _fmt_date_short
_templates.env.filters["tel_be"] = _tel_be
_templates.env.filters["ensure_url"] = _ensure_url

# Patcher les routers pour utiliser nos filtres
import routers.call1 as _c1
import routers.call2 as _c2
import routers.call3 as _c3
import routers.stock as _s
import routers.admin as _a
import routers.auth_router as _ar
import routers.superviseur as _sup
import routers.partenaires as _par
import routers.import_campagne as _ic
import routers.eloise as _el

for mod in [_c1, _c2, _c3, _s, _a, _ar, _sup, _par, _ic, _el]:
    if hasattr(mod, 'templates'):
        mod.templates = _templates


# ── Route /c/{telephone} — redirect HelloVeCard (Éloïse) ─────────────
from fastapi.responses import RedirectResponse as _RR
from eloise_db import get_eloise_db as _get_eloise_db
from routers.eloise import _tel_norm

@app.get("/c/{telephone}")
async def carte_redirect(telephone: str):
    t = _tel_norm(telephone)
    with _get_eloise_db() as db:
        com = db.execute(
            "SELECT nom, hellopass_url FROM commerces_eloise WHERE telephone=? AND actif=1",
            (t,)
        ).fetchone()
    if not com or not com['hellopass_url']:
        return HTMLResponse(content="""<!DOCTYPE html>
<html lang='fr'><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width,initial-scale=1'>
<title>HelloVeCard</title>
<style>body{background:#0f0f1a;color:#eee;font-family:'Segoe UI',sans-serif;
display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
.box{text-align:center;padding:40px 24px}h1{font-size:22px;color:#e94560;margin-bottom:12px}
p{color:#888;font-size:14px}a{color:#00b4d8;text-decoration:none;font-size:13px;margin-top:20px;display:block}
</style></head><body><div class='box'><h1>📞 Éloïse</h1>
<p>Ce commerce n'a pas encore activé sa carte digitale HelloVeCard.</p>
<a href='https://hellovecard.com'>Découvrir HelloVeCard →</a>
</div></body></html>""")
    return _RR(url=com['hellopass_url'], status_code=302)
