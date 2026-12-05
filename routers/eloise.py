import os, json, random, string, httpx, smtplib, re, subprocess, threading
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders

from fastapi import APIRouter, Request, Form, UploadFile, File, Header
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from eloise_db import get_eloise_db
from database import get_db_ctx, smtp_password   # pour lire la config SMTP de toktow
from apns_eloise import send_apns_to_commerce

router = APIRouter(prefix="/eloise")
templates = Jinja2Templates(directory="templates")

AUDIO_DIR = os.path.join(os.path.dirname(__file__), "..", "uploads", "eloise")
os.makedirs(AUDIO_DIR, exist_ok=True)

# ── Helpers ───────────────────────────────────────────────────────────

def _tel_norm(tel: str) -> str:
    """Normalise un numéro belge → +32XXXXXXXXX"""
    t = tel.strip().replace(" ", "").replace("-", "").replace(".", "")
    if t.startswith("00"):
        return "+" + t[2:]
    if t.startswith("0"):
        return "+32" + t[1:]
    if not t.startswith("+"):
        return "+" + t
    return t

def _get_smtp():
    import sqlite3 as _sqlite3
    conn = _sqlite3.connect("/var/www/toktow/crm.db")
    conn.row_factory = _sqlite3.Row
    rows = conn.execute(
        "SELECT cle, valeur FROM configuration WHERE cle IN "
        "('smtp_host','smtp_port','smtp_user','smtp_password','smtp_from','smtp_from_name','smtp_ssl')"
    ).fetchall()
    conn.close()
    cfg = {r["cle"]: r["valeur"] for r in rows}
    cfg["smtp_password"] = smtp_password()
    return cfg

def _send_email(to: str, subject: str, body_html: str, attachment_path: str = None):
    cfg = _get_smtp()
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = f"{cfg.get('smtp_from_name','HelloVeCard')} <{cfg['smtp_from']}>"
    msg["To"]      = to
    msg.attach(MIMEText(body_html, "html", "utf-8"))

    if attachment_path and os.path.exists(attachment_path):
        with open(attachment_path, "rb") as f:
            part = MIMEBase("audio", "mpeg")
            part.set_payload(f.read())
        encoders.encode_base64(part)
        fname = os.path.basename(attachment_path)
        part.add_header("Content-Disposition", f'attachment; filename="{fname}"')
        msg.attach(part)

    use_ssl = cfg.get("smtp_ssl", "false").lower() == "true"
    port    = int(cfg.get("smtp_port", 587))
    host    = cfg.get("smtp_host", "smtp.gmail.com")
    try:
        if use_ssl:
            import ssl as _ssl
            ctx = _ssl.create_default_context()
            with smtplib.SMTP_SSL(host, port, context=ctx) as s:
                s.login(cfg["smtp_user"], cfg["smtp_password"])
                s.sendmail(cfg["smtp_from"], to, msg.as_string())
        else:
            with smtplib.SMTP(host, port) as s:
                s.starttls()
                s.login(cfg["smtp_user"], cfg["smtp_password"])
                s.sendmail(cfg["smtp_from"], to, msg.as_string())
        return True
    except Exception as e:
        print(f"[ELOISE] Email error: {e}")
        return False


# ── INTERFACE CONFIGURATION COMMERCE ─────────────────────────────────

@router.get("/config", response_class=HTMLResponse)
async def config_page(request: Request, tel: str = "", msg: str = ""):
    commerce = None
    if tel:
        with get_eloise_db() as db:
            commerce = db.execute(
                "SELECT * FROM commerces_eloise WHERE telephone=?",
                (_tel_norm(tel),)
            ).fetchone()
    return templates.TemplateResponse("eloise_config.html", {
        "request": request,
        "tel": tel,
        "commerce": dict(commerce) if commerce else None,
        "msg": msg
    })

@router.post("/config/register")
async def config_register(
    telephone: str = Form(...),
    nom: str = Form(...),
    email: str = Form(...),
    hellopass_url: str = Form(""),
    pin: str = Form(...)
):
    tel = _tel_norm(telephone)
    if len(pin) < 4:
        from fastapi.responses import RedirectResponse
        return RedirectResponse(f"/eloise/config?tel={telephone}&msg=PIN+minimum+4+chiffres", status_code=303)
    with get_eloise_db() as db:
        existing = db.execute("SELECT id FROM commerces_eloise WHERE telephone=?", (tel,)).fetchone()
        if existing:
            db.execute(
                "UPDATE commerces_eloise SET nom=?, email=?, hellopass_url=?, pin=? WHERE telephone=?",
                (nom, email, hellopass_url, pin, tel)
            )
        else:
            db.execute(
                "INSERT INTO commerces_eloise (telephone, nom, email, hellopass_url, pin) VALUES (?,?,?,?,?)",
                (tel, nom, email, hellopass_url, pin)
            )
    from fastapi.responses import RedirectResponse
    return RedirectResponse(f"/eloise/config?tel={telephone}&msg=Configuration+enregistrée+✓", status_code=303)

@router.post("/config/upload-message")
async def upload_message(
    telephone: str = Form(...),
    pin: str = Form(...),
    audio: UploadFile = File(...)
):
    tel = _tel_norm(telephone)
    with get_eloise_db() as db:
        com = db.execute(
            "SELECT * FROM commerces_eloise WHERE telephone=? AND pin=?", (tel, pin)
        ).fetchone()
    if not com:
        from fastapi.responses import RedirectResponse
        return RedirectResponse(f"/eloise/config?tel={telephone}&msg=PIN+incorrect", status_code=303)

    content = await audio.read()
    filename = f"msg_{tel.replace('+','')}.mp3"
    filepath = os.path.join(AUDIO_DIR, filename)
    with open(filepath, "wb") as f:
        f.write(content)

    with get_eloise_db() as db:
        db.execute("UPDATE commerces_eloise SET message_path=? WHERE telephone=?", (filename, tel))

    from fastapi.responses import RedirectResponse
    return RedirectResponse(f"/eloise/config?tel={telephone}&msg=Message+uploadé+✓", status_code=303)


# ── API interne : lookup par numéro (pour hellovecard.com/c/) ─────────

@router.get("/api/lookup")
async def api_lookup(tel: str):
    t = _tel_norm(tel)
    with get_eloise_db() as db:
        com = db.execute(
            "SELECT nom, hellopass_url FROM commerces_eloise WHERE telephone=? AND actif=1",
            (t,)
        ).fetchone()
    if not com:
        return JSONResponse({"ok": False}, status_code=404)
    return JSONResponse({"ok": True, "nom": com["nom"], "url": com["hellopass_url"]})


# ── API interne serveur-à-serveur (wallet/backoffice/eloise/, .57) ────
# Protégée par clé partagée (pas de cookie eloise_session — appelant est
# le PHP du backoffice HelloPass, pas le navigateur du commerçant). Le
# secret ne doit jamais être exposé côté navigateur — seul le PHP .57
# le connaît et fait l'appel côté serveur.

INTERNAL_API_KEY = os.environ["INTERNAL_API_KEY"]

@router.get("/api/internal/status")
async def api_internal_status(tel: str, x_internal_key: str = Header(default="")):
    if x_internal_key != INTERNAL_API_KEY:
        return JSONResponse({"ok": False}, status_code=403)
    t = _tel_norm(tel)
    with get_eloise_db() as db:
        com = db.execute(
            "SELECT deviation_active, message_path FROM commerces_eloise WHERE telephone=? AND actif=1",
            (t,)
        ).fetchone()
    if not com:
        return JSONResponse({"ok": True, "exists": False})
    return JSONResponse({
        "ok": True, "exists": True,
        "configured": bool(com["message_path"]),
        "active": bool(com["deviation_active"]),
    })

@router.post("/api/internal/toggle")
async def api_internal_toggle(tel: str = Form(...), active: str = Form(...),
                               x_internal_key: str = Header(default="")):
    if x_internal_key != INTERNAL_API_KEY:
        return JSONResponse({"ok": False}, status_code=403)
    t = _tel_norm(tel)
    a = 1 if active in ("1", "true", "on") else 0
    with get_eloise_db() as db:
        cur = db.execute("UPDATE commerces_eloise SET deviation_active=? WHERE telephone=? AND actif=1", (a, t))
        if cur.rowcount == 0:
            return JSONResponse({"ok": False, "msg": "Commerce introuvable"}, status_code=404)
    return JSONResponse({"ok": True, "active": bool(a)})


# ── Tableau de bord basique ───────────────────────────────────────────

@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request, tel: str = "", pin: str = ""):
    commerce = None
    appels   = []
    error    = ""
    if tel and pin:
        t = _tel_norm(tel)
        with get_eloise_db() as db:
            com = db.execute(
                "SELECT * FROM commerces_eloise WHERE telephone=? AND pin=?", (t, pin)
            ).fetchone()
            if com:
                commerce = dict(com)
                rows = db.execute(
                    "SELECT * FROM appels_eloise WHERE commerce_id=? ORDER BY created_at DESC LIMIT 50",
                    (com["id"],)
                ).fetchall()
                appels = [dict(r) for r in rows]
            else:
                error = "Numéro ou PIN incorrect"
    return templates.TemplateResponse("eloise_dashboard.html", {
        "request": request,
        "tel": tel,
        "commerce": commerce,
        "appels": appels,
        "error": error
    })


# ── Page /c/{telephone} — redirect vers HelloVeCard ──────────────────

from fastapi.responses import RedirectResponse as _Redirect

@router.get("/c/{telephone}", response_class=HTMLResponse)
async def carte_redirect(telephone: str):
    """SMS client : eloise.one/c/0478XXXXXX → redirect vers la carte HVC du commerce."""
    t = _tel_norm(telephone)
    with get_eloise_db() as db:
        com = db.execute(
            "SELECT nom, hellopass_url FROM commerces_eloise WHERE telephone=? AND actif=1",
            (t,)
        ).fetchone()

    if not com or not com['hellopass_url']:
        # Commerce inconnu ou pas d'URL — page simple
        return HTMLResponse(content="""<!DOCTYPE html>
<html lang='fr'>
<head><meta charset='UTF-8'><meta name='viewport' content='width=device-width,initial-scale=1'>
<title>HelloVeCard</title>
<style>
  body{background:#0f0f1a;color:#eee;font-family:'Segoe UI',sans-serif;
       display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
  .box{text-align:center;padding:40px 24px}
  h1{font-size:22px;color:#e94560;margin-bottom:12px}
  p{color:#888;font-size:14px}
  a{color:#00b4d8;text-decoration:none;font-size:13px;margin-top:20px;display:block}
</style>
</head>
<body>
<div class='box'>
  <h1>📞 Éloïse</h1>
  <p>Ce commerce n'a pas encore activé sa carte digitale HelloVeCard.</p>
  <a href='https://hellovecard.com'>Découvrir HelloVeCard →</a>
</div>
</body></html>""", status_code=200)

    # Redirect 301 vers la carte
    return _Redirect(url=com['hellopass_url'], status_code=302)

# ── PAGE PRO COMMERÇANT — /eloise/pro/{telephone} ────────────────────

from fastapi import Cookie, Response
from typing import Optional

ELOISE_NUM = "+3265111029"

def _pro_ctx(request, telephone, commerce, appels, exists, error="", success="", profils=None):
    return {
        "request": request,
        "telephone": telephone,
        "commerce": commerce,
        "appels": appels,
        "exists": exists,
        "error": error,
        "success": success,
        "profils": profils or [],
    }

@router.get("/pro/{telephone}", response_class=HTMLResponse)
async def pro_page(request: Request, telephone: str, msg: str = "",
                   eloise_session: Optional[str] = Cookie(default=None)):
    tel = _tel_norm(telephone)
    commerce = None
    appels = []
    profils = []

    with get_eloise_db() as db:
        existing = db.execute(
            "SELECT * FROM commerces_eloise WHERE telephone=? AND actif=1", (tel,)
        ).fetchone()
        exists = existing is not None

        if eloise_session and eloise_session == tel and existing:
            commerce = dict(existing)
            rows = db.execute(
                "SELECT * FROM appels_eloise WHERE commerce_id=? ORDER BY created_at DESC LIMIT 20",
                (existing["id"],)
            ).fetchall()
            appels = [dict(r) for r in rows]
            profils = [dict(r) for r in db.execute(
                "SELECT * FROM demo_profils ORDER BY nom"
            ).fetchall()]

    return templates.TemplateResponse("eloise_pro.html",
        _pro_ctx(request, telephone, commerce, appels, exists, success=msg, profils=profils))

@router.post("/pro/{telephone}/register")
async def pro_register(request: Request, telephone: str,
                       nom: str = Form(...), prenom: str = Form(...), email: str = Form(...),
                       telephone_fixe: str = Form(...),
                       pin: str = Form(...), pin2: str = Form(...)):
    from fastapi.responses import RedirectResponse as _RR
    tel = _tel_norm(telephone)
    tel_fixe = _tel_norm(telephone_fixe)

    if pin != pin2:
        return templates.TemplateResponse("eloise_pro.html",
            _pro_ctx(request, telephone, None, [], False,
                     error="Les codes PIN ne correspondent pas."))
    if len(pin) < 4:
        return templates.TemplateResponse("eloise_pro.html",
            _pro_ctx(request, telephone, None, [], False,
                     error="Le PIN doit contenir au moins 4 chiffres."))
    if not telephone_fixe.strip():
        return templates.TemplateResponse("eloise_pro.html",
            _pro_ctx(request, telephone, None, [], False,
                     error="Le numéro fixe est obligatoire."))
    if not prenom.strip():
        return templates.TemplateResponse("eloise_pro.html",
            _pro_ctx(request, telephone, None, [], False,
                     error="Le prénom est obligatoire."))

    with get_eloise_db() as db:
        existing = db.execute(
            "SELECT id FROM commerces_eloise WHERE telephone=?", (tel,)
        ).fetchone()
        if existing:
            return templates.TemplateResponse("eloise_pro.html",
                _pro_ctx(request, telephone, None, [], True,
                         error="Ce numéro est déjà enregistré. Connectez-vous avec votre PIN."))

        # Attribution automatique depuis le pool de numéros Vonage déjà achetés
        # (numeros_disponibles) — voir eloise_db.py. Si le pool est vide (stock Vonage
        # BE quasi épuisé, achat manuel via KYC), on laisse eloise_number vide plutôt
        # que de réattribuer le même numéro à tout le monde (ancien bug) : fallback
        # = envoi manuel par l'admin, alerté par mail ci-dessous.
        libre = db.execute(
            "SELECT id, numero FROM numeros_disponibles WHERE statut='libre' ORDER BY id LIMIT 1"
        ).fetchone()

        db.execute(
            "INSERT INTO commerces_eloise (telephone, nom, prenom, email, telephone_fixe, eloise_number, pin, actif, deviation_active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0)",
            (tel, nom.strip(), prenom.strip(), email.strip(), tel_fixe, (libre["numero"] if libre else None), pin)
        )
        new_id = db.execute("SELECT id FROM commerces_eloise WHERE telephone=?", (tel,)).fetchone()["id"]

        if libre:
            db.execute(
                "UPDATE numeros_disponibles SET statut='assigne', assigned_commerce_id=?, assigned_at=CURRENT_TIMESTAMP WHERE id=?",
                (new_id, libre["id"])
            )
        else:
            _send_email(
                to="jhnollet@gmail.com",
                subject="⚠️ Éloïse — nouveau commerçant sans numéro dédié — pool vide",
                body_html=(
                    f"<p>{nom.strip()} {prenom.strip()} ({email.strip()}, {telephone}) vient de créer son "
                    f"espace Éloïse, mais le pool <code>numeros_disponibles</code> est vide — aucun numéro "
                    f"dédié ne lui a été attribué.</p>"
                    f"<p>À faire manuellement : obtenir un numéro Vonage (procédure KYC, voir memory "
                    f"project_eloise_vonage_integration), l'ajouter au pool "
                    f"(<code>INSERT INTO numeros_disponibles (numero) VALUES ('+32...')</code>), puis "
                    f"<code>UPDATE commerces_eloise SET eloise_number='+32...' WHERE id={new_id}</code>, "
                    f"et prévenir le commerçant de son numéro par email/SMS.</p>"
                )
            )

    pro_url = f"https://eloise.one/eloise/pro/{telephone}"
    numeroLigne = libre["numero"] if libre else None
    _send_email(
        to=email.strip(),
        subject="Éloïse — Votre espace est créé ✅",
        body_html=f"""
<div style="font-family:sans-serif;max-width:480px;margin:0 auto;padding:24px">
  <div style="background:linear-gradient(135deg,#e94560,#ff6b35);border-radius:16px;
       padding:28px;text-align:center;color:#fff;margin-bottom:24px">
    <div style="font-size:40px;margin-bottom:8px">📞</div>
    <h1 style="margin:0;font-size:22px">Éloïse est prête !</h1>
    <p style="margin:8px 0 0;opacity:.85;font-size:14px">Votre secrétaire digitale</p>
  </div>

  <p style="color:#333;font-size:15px">Bonjour <strong>{nom.strip()}</strong>,</p>
  <p style="color:#555;font-size:14px;line-height:1.6">
    Votre espace Éloïse a bien été créé. Conservez précieusement vos identifiants :
  </p>

  <div style="background:#f4f6fb;border-radius:12px;padding:20px;margin:20px 0">
    <table style="width:100%;font-size:14px;color:#333">
      <tr><td style="padding:6px 0;color:#888">Votre ligne</td>
          <td style="font-weight:700">{numeroLigne if numeroLigne else "Envoyée sous peu par notre équipe"}</td></tr>
      <tr><td style="padding:6px 0;color:#888">Accès</td>
          <td>Votre code PIN personnel</td></tr>
    </table>
  </div>

  <a href="{pro_url}" style="display:block;background:linear-gradient(135deg,#e94560,#ff6b35);
     color:#fff;text-decoration:none;text-align:center;padding:14px;border-radius:12px;
     font-weight:700;font-size:15px;margin:20px 0">
    Accéder à mon espace →
  </a>

  <p style="color:#aaa;font-size:12px;text-align:center;margin-top:16px">
    HelloPass · eloise.one
  </p>
</div>
"""
    )

    r = _RR(url=f"/eloise/pro/{telephone}", status_code=303)
    r.set_cookie("eloise_session", tel, max_age=86400*30, httponly=True, samesite="lax")
    return r

@router.post("/pro/{telephone}/login")
async def pro_login(request: Request, telephone: str, pin: str = Form(...)):
    from fastapi.responses import RedirectResponse as _RR
    tel = _tel_norm(telephone)
    with get_eloise_db() as db:
        com = db.execute(
            "SELECT * FROM commerces_eloise WHERE telephone=? AND pin=? AND actif=1",
            (tel, pin)
        ).fetchone()
    if not com:
        return templates.TemplateResponse("eloise_pro.html",
            _pro_ctx(request, telephone, None, [], True, error="PIN incorrect"))
    r = _RR(url=f"/eloise/pro/{telephone}", status_code=303)
    r.set_cookie("eloise_session", tel, max_age=86400*30, httponly=True, samesite="lax")
    return r

@router.get("/pro/{telephone}/logout")
async def pro_logout(telephone: str):
    from fastapi.responses import RedirectResponse as _RR
    r = _RR(url=f"/eloise/pro/{telephone}", status_code=303)
    r.delete_cookie("eloise_session")
    return r


# ── POINT D'ENTRÉE UNIVERSEL (app native) ─────────────────────────────
# Sert de page d'accueil à l'app Capacitor partagée par tous les commerçants
# Éloïse : redirige direct vers /pro/{telephone} si une session cookie valide
# existe déjà, sinon demande juste le numéro (le PIN/l'inscription sont déjà
# gérés automatiquement par /pro/{telephone} selon que le numéro existe ou non).

@router.get("/app", response_class=HTMLResponse)
async def app_entry(request: Request, msg: str = "",
                     eloise_session: Optional[str] = Cookie(default=None)):
    if eloise_session:
        from fastapi.responses import RedirectResponse as _RR
        return _RR(url=f"/eloise/pro/{eloise_session}", status_code=303)
    return templates.TemplateResponse("eloise_entry.html", {"request": request, "msg": msg})

@router.post("/app/goto")
async def app_goto(telephone: str = Form(...)):
    from fastapi.responses import RedirectResponse as _RR
    tel = telephone.strip()
    if not tel:
        return _RR(url="/eloise/app?msg=Numéro+requis", status_code=303)
    return _RR(url=f"/eloise/pro/{tel}", status_code=303)

# ── Enregistrer un token push natif iOS (app wrapper Capacitor "Eloise") ──
@router.post("/push-subscribe-ios")
async def push_subscribe_ios(commerce_id: int = Form(...), device_token: str = Form(...)):
    device_token = device_token.strip()
    if not commerce_id or not device_token:
        return JSONResponse({"ok": False, "msg": "Paramètres manquants"})
    with get_eloise_db() as db:
        # ON CONFLICT(device_token) : un même appareil qui se réenregistre (réinstall,
        # token renouvelé par Apple) met à jour sa ligne au lieu d'en créer une en double.
        db.execute(
            """INSERT INTO push_tokens_ios (commerce_id, device_token) VALUES (?, ?)
               ON CONFLICT(device_token) DO UPDATE SET commerce_id=excluded.commerce_id""",
            (commerce_id, device_token),
        )
    return JSONResponse({"ok": True})

@router.post("/pro/{telephone}/toggle")
async def pro_toggle(telephone: str, request: Request,
                     eloise_session: Optional[str] = Cookie(default=None)):
    tel = _tel_norm(telephone)
    if eloise_session != tel:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    try:
        data = await request.json()
        active = 1 if data.get("active") else 0
    except Exception:
        return JSONResponse({"ok": False}, status_code=400)
    with get_eloise_db() as db:
        db.execute("UPDATE commerces_eloise SET deviation_active=? WHERE telephone=?", (active, tel))
    return JSONResponse({"ok": True, "active": active})

@router.post("/pro/{telephone}/demo-profil/save")
async def demo_profil_save(telephone: str,
                            nom: str = Form(...), hellopass_url: str = Form(""),
                            eloise_session: Optional[str] = Cookie(default=None)):
    from fastapi.responses import RedirectResponse as _RR
    tel = _tel_norm(telephone)
    if eloise_session != tel:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    with get_eloise_db() as db:
        db.execute(
            "INSERT INTO demo_profils (nom, hellopass_url) VALUES (?, ?)",
            (nom.strip(), hellopass_url.strip())
        )
    return _RR(url=f"/eloise/pro/{telephone}?msg=Profil+%22{nom.strip()}%22+enregistré", status_code=303)

@router.post("/pro/{telephone}/demo-profil/activate")
async def demo_profil_activate(telephone: str, profil_id: int = Form(...),
                                eloise_session: Optional[str] = Cookie(default=None)):
    from fastapi.responses import RedirectResponse as _RR
    tel = _tel_norm(telephone)
    if eloise_session != tel:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    with get_eloise_db() as db:
        profil = db.execute("SELECT * FROM demo_profils WHERE id=?", (profil_id,)).fetchone()
        if not profil:
            return _RR(url=f"/eloise/pro/{telephone}?msg=Profil+introuvable", status_code=303)
        db.execute(
            "UPDATE commerces_eloise SET nom=?, hellopass_url=? WHERE telephone=?",
            (profil["nom"], profil["hellopass_url"], tel)
        )
    return _RR(url=f"/eloise/pro/{telephone}?msg=Basculé+sur+%22{profil['nom']}%22", status_code=303)

@router.post("/pro/{telephone}/demo-profil/delete")
async def demo_profil_delete(telephone: str, profil_id: int = Form(...),
                              eloise_session: Optional[str] = Cookie(default=None)):
    from fastapi.responses import RedirectResponse as _RR
    tel = _tel_norm(telephone)
    if eloise_session != tel:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    with get_eloise_db() as db:
        db.execute("DELETE FROM demo_profils WHERE id=?", (profil_id,))
    return _RR(url=f"/eloise/pro/{telephone}?msg=Profil+supprimé", status_code=303)

@router.post("/pro/{telephone}/upload-message")
async def pro_upload_message(telephone: str, request: Request,
                              eloise_session: Optional[str] = Cookie(default=None),
                              audio: UploadFile = File(...)):
    import shutil, subprocess
    tel = _tel_norm(telephone)
    if eloise_session != tel:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)

    sounds_dir = "/var/lib/asterisk/sounds/eloise_msg"
    os.makedirs(sounds_dir, exist_ok=True)

    safe_tel = tel.replace("+", "").replace(" ", "")
    mp3_path = f"/var/www/toktow/uploads/eloise/{safe_tel}.mp3"
    wav_path = f"{sounds_dir}/{safe_tel}.wav"

    os.makedirs(os.path.dirname(mp3_path), exist_ok=True)
    with open(mp3_path, "wb") as f:
        shutil.copyfileobj(audio.file, f)

    result = subprocess.run([
        "ffmpeg", "-y", "-i", mp3_path,
        "-ar", "8000", "-ac", "1", "-f", "wav", wav_path
    ], capture_output=True, text=True)

    if result.returncode != 0 or not os.path.exists(wav_path) or os.path.getsize(wav_path) == 0:
        return JSONResponse(
            {"ok": False, "error": f"conversion audio echouee: {result.stderr[-500:]}"},
            status_code=500
        )

    with get_eloise_db() as db:
        db.execute("UPDATE commerces_eloise SET message_path=? WHERE telephone=?",
                   (wav_path, tel))

    return JSONResponse({"ok": True, "path": wav_path})


@router.post("/pro/{telephone}/upload-cloture")
async def pro_upload_cloture(telephone: str, request: Request,
                              eloise_session: Optional[str] = Cookie(default=None),
                              audio: UploadFile = File(...)):
    import shutil, subprocess
    tel = _tel_norm(telephone)
    if eloise_session != tel:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)

    sounds_dir = "/var/lib/asterisk/sounds/eloise_msg"
    os.makedirs(sounds_dir, exist_ok=True)

    safe_tel = tel.replace("+", "").replace(" ", "")
    mp3_path = f"/var/www/toktow/uploads/eloise/{safe_tel}_cloture.mp3"
    wav_path = f"{sounds_dir}/{safe_tel}_cloture.wav"

    os.makedirs(os.path.dirname(mp3_path), exist_ok=True)
    with open(mp3_path, "wb") as f:
        shutil.copyfileobj(audio.file, f)

    result = subprocess.run([
        "ffmpeg", "-y", "-i", mp3_path,
        "-ar", "8000", "-ac", "1", "-f", "wav", wav_path
    ], capture_output=True, text=True)

    if result.returncode != 0 or not os.path.exists(wav_path) or os.path.getsize(wav_path) == 0:
        return JSONResponse(
            {"ok": False, "error": f"conversion audio echouee: {result.stderr[-500:]}"},
            status_code=500
        )

    with get_eloise_db() as db:
        db.execute("UPDATE commerces_eloise SET cloture_path=? WHERE telephone=?",
                   (wav_path, tel))

    return JSONResponse({"ok": True, "path": wav_path})


# ── WEBHOOKS VONAGE (test en concurrence de Zadarma) ──────────────────
# Même logique que l'AGI Asterisk (eloise_ivr.py) mais en NCCO : Vonage
# n'a pas de trunk SIP ici, le numéro belge appelle un webhook HTTP qui
# répond en JSON. Pas de mode démo — vrai test avec un vrai numéro acheté.

BASE_URL = "https://eloise.one"

VONAGE_API_KEY = os.environ["VONAGE_API_KEY"]
VONAGE_API_SECRET = os.environ["VONAGE_API_SECRET"]

RINGRING_API_KEY = os.environ["RINGRING_API_KEY"]
RINGRING_API_URL = "https://api.ringring.be/sms/v1/message"


def _vonage_num_variants(raw):
    clean = re.sub(r"\D", "", str(raw or ""))
    variants = {raw, clean}
    if clean.startswith("32"):
        variants.add("+" + clean)
        variants.add("0" + clean[2:])
    elif clean.startswith("0"):
        variants.add("+32" + clean[1:])
        variants.add("32" + clean[1:])
    elif clean:
        variants.add("+32" + clean)
        variants.add("32" + clean)
        variants.add("0" + clean)
    return [v for v in variants if v]


def _lookup_commerce_vonage(to_number):
    variants = _vonage_num_variants(to_number)
    if not variants:
        return None
    with get_eloise_db() as db:
        ph = ",".join("?" * len(variants))
        row = db.execute(
            f"SELECT * FROM commerces_eloise WHERE "
            f"(eloise_number IN ({ph}) OR eloise_number_vonage IN ({ph})) AND actif=1",
            variants + variants
        ).fetchone()
    return dict(row) if row else None


SOUNDS_ROOT = "/var/lib/asterisk/sounds"


def _custom_audio_url(commerce, kind):
    """WAV de la patronne (accueil ou clôture) — le mp3 uploadé est en réalité
    encodé Opus (venu du navigateur), illisible par Vonage. On sert plutôt le
    WAV 8kHz déjà généré par ffmpeg pour Asterisk (mêmes chemins, colonnes
    message_path/cloture_path), qui lui est un vrai PCM standard."""
    col = "cloture_path" if kind == "cloture" else "message_path"
    wav_path = commerce.get(col)
    if wav_path and wav_path.startswith(SOUNDS_ROOT) and os.path.exists(wav_path):
        return BASE_URL + "/asterisk-sounds" + wav_path[len(SOUNDS_ROOT):]
    return None


def _log_call_vonage(commerce_id, tel_client, action, audio_path=None):
    with get_eloise_db() as db:
        cur = db.execute(
            "INSERT INTO appels_eloise (commerce_id, tel_client, action, audio_path, created_at) "
            "VALUES (?,?,?,?,datetime('now'))",
            (commerce_id, tel_client, action, audio_path)
        )
        return cur.lastrowid


def _send_sms_ringring(to, text):
    clean = re.sub(r"[^0-9+]", "", str(to or "").strip())
    phone = "32" + clean[1:] if clean.startswith("0") else clean.lstrip("+")

    try:
        r = httpx.post(RINGRING_API_URL,
            json={"apiKey": RINGRING_API_KEY, "to": phone, "message": text},
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            timeout=10)
        ok = r.status_code == 200 and r.json().get("ResultCode") == 0
        if not ok:
            print(f"[ELOISE-VONAGE] ringring send error: {r.status_code} {r.text[:200]}")
        return ok
    except Exception as e:
        print(f"[ELOISE-VONAGE] ringring send exception: {e}")
        return False


async def _read_vonage_params(request: Request):
    params = dict(request.query_params)
    if request.method == "POST":
        try:
            body = await request.json()
            params.update({k: v for k, v in body.items() if v not in (None, "")})
        except Exception:
            pass
    return params


@router.get("/webhook/call")
@router.post("/webhook/call")
async def vonage_webhook_call(request: Request):
    params = await _read_vonage_params(request)
    to_num = params.get("to", "")

    commerce = _lookup_commerce_vonage(to_num)

    if not commerce:
        print(f"[ELOISE-VONAGE] numero non assigne: {to_num}")
        return JSONResponse([
            {"action": "talk", "language": "fr-FR",
             "text": "Ce numéro n'est pas encore configuré."}
        ])

    if not commerce.get("deviation_active", 0):
        print(f"[ELOISE-VONAGE] Eloise en pause pour {commerce.get('nom')}")
        return JSONResponse([])

    nom = commerce.get("nom") or "ce commerce"
    greeting_url = _custom_audio_url(commerce, "message")

    ncco = []
    if greeting_url:
        ncco.append({"action": "stream", "streamUrl": [greeting_url], "bargeIn": True})
    else:
        ncco.append({
            "action": "talk", "language": "fr-FR", "bargeIn": True,
            "text": (f"Bonjour, vous êtes bien chez {nom}. Tapez 1 pour recevoir sa carte "
                     "digitale par SMS, ou 2 pour lui laisser un message.")
        })

    ncco.append({
        "action": "input",
        "type": ["dtmf"],
        "dtmf": {"maxDigits": 1, "timeOut": 6},
        "eventUrl": [BASE_URL + "/eloise/webhook/dtmf"],
    })

    return JSONResponse(ncco)


@router.post("/webhook/dtmf")
async def vonage_webhook_dtmf(request: Request):
    body = await request.json()
    to_num = body.get("to", "")
    from_num = body.get("from", "")
    dtmf_field = body.get("dtmf")
    if isinstance(dtmf_field, dict):
        digit = (dtmf_field.get("digits") or "").strip()
    else:
        digit = (dtmf_field or "").strip()

    commerce = _lookup_commerce_vonage(to_num)
    if not commerce:
        return JSONResponse([])

    commerce_id = commerce["id"]
    nom = commerce.get("nom") or "ce commerce"
    tel_court = _tel_norm(commerce["telephone"]).replace("+", "")
    cloture_url = _custom_audio_url(commerce, "cloture")

    ncco = []

    if digit == "1":
        hvc_url = BASE_URL + "/c/" + tel_court
        text_sms = f"Voici la carte digitale de {nom} :\n{hvc_url}"
        threading.Thread(target=_send_sms_ringring, args=(from_num, text_sms), daemon=True).start()
        _log_call_vonage(commerce_id, from_num, "sms")
        threading.Thread(target=send_apns_to_commerce, args=(
            commerce_id, "📇 Carte digitale demandée",
            f"Un client ({from_num}) a demandé votre carte digitale par SMS."
        ), daemon=True).start()
        return JSONResponse(ncco)

    elif digit == "2":
        ncco.append({
            "action": "record",
            "eventUrl": [BASE_URL + f"/eloise/webhook/record?commerce_id={commerce_id}&from={from_num}"],
            "endOnSilence": 4,
            "timeOut": 30,
            "beepStart": True,
        })
        # pas de clôture ici : "record" ne bloque pas la suite côté Vonage,
        # elle jouerait par-dessus l'enregistrement. Le client raccroche
        # lui-même une fois son message terminé (comme un répondeur classique).
        return JSONResponse(ncco)

    if cloture_url:
        ncco.append({"action": "stream", "streamUrl": [cloture_url]})
    else:
        ncco.append({"action": "talk", "language": "fr-FR", "text": "Au revoir."})

    return JSONResponse(ncco)


@router.post("/webhook/record")
async def vonage_webhook_record(request: Request):
    body = await request.json()
    query = dict(request.query_params)
    recording_url = body.get("recording_url")
    commerce_id = query.get("commerce_id")
    from_num = query.get("from", "")

    if not recording_url or not commerce_id:
        return JSONResponse({"ok": True})

    commerce_id = int(commerce_id)
    appel_id = _log_call_vonage(commerce_id, from_num, "message")

    def _download_and_transcribe():
        try:
            wav_path = f"/var/www/toktow/uploads/eloise/vonage_rec_{appel_id}.wav"
            r = httpx.get(recording_url, auth=(VONAGE_API_KEY, VONAGE_API_SECRET), timeout=20)
            r.raise_for_status()
            with open(wav_path, "wb") as f:
                f.write(r.content)
            with get_eloise_db() as db:
                db.execute("UPDATE appels_eloise SET audio_path=? WHERE id=?", (wav_path, appel_id))
            subprocess.Popen(
                ["/usr/bin/python3", "/usr/share/asterisk/agi-bin/eloise_transcribe.py",
                 wav_path, str(appel_id), str(commerce_id), from_num],
                start_new_session=True
            )
        except Exception as e:
            print(f"[ELOISE-VONAGE] record download error: {e}")

    threading.Thread(target=_download_and_transcribe, daemon=True).start()
    return JSONResponse({"ok": True})


@router.post("/webhook/event")
async def vonage_webhook_event(request: Request):
    try:
        body = await request.json()
        print(f"[ELOISE-VONAGE-EVENT] status={body.get('status')} uuid={body.get('uuid')}")
    except Exception:
        pass
    return JSONResponse({"ok": True})
