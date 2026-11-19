import os
import re
import time
import uuid
import threading
import httpx
from fastapi import APIRouter, Request, Depends, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, Response
from fastapi.templating import Jinja2Templates
from jose import jwt as jose_jwt

from database import get_db_ctx
from auth import require_sms_role
from routers.eloise import _lookup_commerce_vonage, _custom_audio_url, BASE_URL as ELOISE_BASE_URL
from routers.toktow_sms import _url_base, _client_from_host, _solde_compte, _get_contact_nom

router = APIRouter(prefix="/sms/voice")
templates = Jinja2Templates(directory="templates")

VONAGE_API_KEY = os.environ["VONAGE_API_KEY"]
VONAGE_API_SECRET = os.environ["VONAGE_API_SECRET"]
VONAGE_VOICE_APP_ID = "39bd83fe-9ed6-487b-9807-d1bd45a59e68"
VONAGE_VOICE_PRIVATE_KEY_PATH = "/var/www/toktow/secrets_vonage_ludvine_voice.pem"
VOICE_FROM_NUMBER = "32460262795"
PUBLIC_BASE = "https://toktow.net"
RECORDINGS_DIR = "/var/www/toktow/private_voice_ludvine"  # hors de /uploads (mount public) : acces uniquement via /sms/voice/recording/{id} authentifie

ROLES = ("sms_agent", "sms_manager", "admin")

# Tarifs prepaye (cout Vonage + marge de precaution, voir reference_vonage en memoire)
TARIF_VOIX_MOBILE = 0.22  # EUR/min, cout reel Vonage 0.19
TARIF_VOIX_FIXE = 0.10    # EUR/min, cout reel Vonage 0.07485


def _normalize_be_number(raw: str) -> str | None:
    """Normalise un numero vers le format international belge 32XXXXXXXXX.
    Retourne None si le numero n'est pas belge (+32) ou si le format est
    malforme (double-prefixage type "032..." apres nettoyage) -- dans ce cas
    l'appel/SMS ne doit jamais partir."""
    digits = re.sub(r"[^0-9]", "", raw or "")
    if (raw or "").strip().startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0") and not digits.startswith("32"):
        digits = "32" + digits[1:]
    if not digits.startswith("32") or digits.startswith("320"):
        return None
    return digits


def _classify_be_number(number_32: str) -> str:
    """number_32 au format 32XXXXXXXXX (sans +). Mobile belge = 9 chiffres
    apres le 32, fixe = 8 chiffres. Heuristique basee sur la longueur
    (fiable dans l'immense majorite des cas, pas garantie a 100%)."""
    rest = number_32[2:] if number_32.startswith("32") else number_32
    if len(rest) == 9:
        return "mobile"
    if len(rest) == 8:
        return "fixe"
    return "inconnu"


def _cout_appel(duree_secondes: int, type_numero: str) -> float:
    tarif = TARIF_VOIX_FIXE if type_numero == "fixe" else TARIF_VOIX_MOBILE  # inconnu -> tarif le + prudent (mobile)
    return round((duree_secondes / 60) * tarif, 4)

with open(VONAGE_VOICE_PRIVATE_KEY_PATH) as f:
    _VOICE_PRIVATE_KEY = f.read()


def _vonage_user_name(agent_id: int) -> str:
    return f"ludvine_agent_{agent_id}"


def _vonage_jwt(sub: str = None, ttl: int = 3600, full_acl: bool = False) -> str:
    now = int(time.time())
    claims = {
        "application_id": VONAGE_VOICE_APP_ID,
        "iat": now,
        "exp": now + ttl,
        "jti": str(uuid.uuid4()),
    }
    if sub:
        claims["sub"] = sub
    if full_acl:
        claims["acl"] = {
            "paths": {
                "/*/users/**": {},
                "/*/conversations/**": {},
                "/*/sessions/**": {},
                "/*/devices/**": {},
                "/*/image/**": {},
                "/*/media/**": {},
                "/*/applications/**": {},
                "/*/push/**": {},
                "/*/knocking/**": {},
                "/*/legs/**": {},
            }
        }
    return jose_jwt.encode(claims, _VOICE_PRIVATE_KEY, algorithm="RS256")


async def _ensure_vonage_user(agent) -> str:
    name = _vonage_user_name(agent["id"])
    display = f"{agent.get('prenom', '')} {agent.get('nom', '')}".strip() or name
    admin_token = _vonage_jwt(ttl=120)
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(
            "https://api.nexmo.com/v1/users",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"name": name, "display_name": display},
        )
    if r.status_code not in (200, 201, 409):
        print(f"[VOICE-LUDVINE] create user error {r.status_code}: {r.text[:300]}")
    return name


def _get_active_reception(conn, client_id):
    row = conn.execute(
        "SELECT a.* FROM voice_reception v JOIN agents a ON a.id = v.agent_id "
        "WHERE v.client_id = ? AND a.actif = 1", (client_id,)
    ).fetchone()
    return dict(row) if row else None


def _require_voice_actif(conn, agent):
    client = _get_client(conn, agent["client_id"])
    if client and not client["voice_actif"]:
        raise HTTPException(status_code=403, detail="Module Voice désactivé pour ce compte")


def _get_client(conn, client_id):
    row = conn.execute("SELECT * FROM toktow_clients WHERE id=?", (client_id,)).fetchone()
    return dict(row) if row else None


async def _read_vonage_params(request: Request):
    params = dict(request.query_params)
    if request.method == "POST":
        try:
            body = await request.json()
            params.update({k: v for k, v in body.items() if v not in (None, "")})
        except Exception:
            pass
    return params


def _fallback_ncco_eloise():
    return [
        {
            "action": "talk",
            "provider": "Google",
            "providerOptions": {"name": "fr-FR-Chirp3-HD-Sulafat", "language_code": "fr-FR"},
            "text": "Bonjour, je suis Éloïse. Personne n'est disponible pour le moment. "
                    "Laissez votre message après le bip, on vous rappellera.",
        },
        {
            "action": "record",
            "eventUrl": [PUBLIC_BASE + "/sms/voice/webhook/record"],
            "endOnSilence": 4,
            "timeOut": 60,
            "beepStart": True,
        },
        {
            "action": "talk",
            "language": "fr-FR",
            "text": "Au revoir.",
        },
    ]


# ── PWA (installable sur l'ecran d'accueil) ─────────────────────

@router.get("/manifest.json")
async def voice_manifest(request: Request):
    base = _url_base(request)
    client = _client_from_host(request.headers.get("host"))
    app_name = client["nom"] if client else "Toktow"
    return JSONResponse({
        "name": app_name,
        "short_name": app_name[:12],
        "start_url": f"{base}/voice/softphone",
        "scope": f"{base}/" if base else "/",
        "display": "standalone",
        "background_color": "#0a3d2e",
        "theme_color": "#0a3d2e",
        "icons": [
            {"src": "/static/voice_ludvine_icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/voice_ludvine_icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
        ],
    }, media_type="application/manifest+json")


@router.get("/sw.js")
async def voice_sw():
    js = (
        "self.addEventListener('install', e => self.skipWaiting());\n"
        "self.addEventListener('activate', e => self.clients.claim());\n"
        "self.addEventListener('fetch', e => {\n"
        "  e.respondWith(fetch(e.request).catch(() => caches.match(e.request)));\n"
        "});\n"
    )
    return Response(js, media_type="application/javascript")


# ── PAGES ────────────────────────────────────────────────────────

@router.get("/softphone", response_class=HTMLResponse)
async def softphone_page(request: Request, agent=Depends(require_sms_role(*ROLES))):
    with get_db_ctx() as conn:
        _require_voice_actif(conn, agent)
        active = _get_active_reception(conn, agent["client_id"])
        client = _get_client(conn, agent["client_id"])
    resp = templates.TemplateResponse("softphone.html", {
        "request": request, "agent": agent,
        "active_agent": active,
        "am_active": bool(active and active["id"] == agent["id"]),
        "numero_appel": client["numero"] if client else None,
        "base": _url_base(request), "active_tab": "voice",
    })
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


@router.get("/messages", response_class=HTMLResponse)
async def voice_messages(request: Request, agent=Depends(require_sms_role(*ROLES))):
    with get_db_ctx() as conn:
        _require_voice_actif(conn, agent)
        rows = conn.execute(
            "SELECT ap.*, a.prenom AS agent_prenom FROM appels_voix_ludvine ap "
            "LEFT JOIN agents a ON a.id = ap.agent_id "
            "WHERE ap.client_id = ? "
            "ORDER BY ap.created_at DESC LIMIT 100",
            (agent["client_id"],)
        ).fetchall()
        # Repertoire propre a l'agent connecte (voir agent_contacts / _get_contact_nom dans
        # toktow_sms.py) — le meme numero peut ne pas etre nomme pareil pour un autre agent.
        appels = []
        for r in rows:
            d = dict(r)
            d["nom"] = _get_contact_nom(conn, agent["id"], d["tel_distant"])
            appels.append(d)
    return templates.TemplateResponse("voice_messages.html", {
        "request": request, "agent": agent, "appels": appels, "base": _url_base(request), "active_tab": "voice",
    })


@router.get("/recording/{appel_id}")
async def voice_recording(appel_id: int, agent=Depends(require_sms_role(*ROLES))):
    with get_db_ctx() as conn:
        row = conn.execute(
            "SELECT recording_path FROM appels_voix_ludvine WHERE id=? AND client_id=?",
            (appel_id, agent["client_id"])
        ).fetchone()
    if not row or not row["recording_path"] or not os.path.exists(row["recording_path"]):
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(row["recording_path"], media_type="audio/wav")


# ── API SOFTPHONE ────────────────────────────────────────────────

@router.get("/token")
async def voice_token(agent=Depends(require_sms_role(*ROLES))):
    name = await _ensure_vonage_user(agent)
    token = _vonage_jwt(sub=name, ttl=43200, full_acl=True)
    with get_db_ctx() as conn:
        _require_voice_actif(conn, agent)
        client = _get_client(conn, agent["client_id"])
    from_number = client["numero"] if client else VOICE_FROM_NUMBER
    return JSONResponse({"token": token, "user_name": name, "from_number": from_number})


@router.post("/reception/toggle")
async def reception_toggle(agent=Depends(require_sms_role(*ROLES))):
    cid = agent["client_id"]
    with get_db_ctx() as conn:
        _require_voice_actif(conn, agent)
        row = conn.execute("SELECT agent_id FROM voice_reception WHERE client_id=?", (cid,)).fetchone()
        currently = row["agent_id"] if row else None
        if currently == agent["id"]:
            conn.execute(
                "UPDATE voice_reception SET agent_id=NULL, updated_at=datetime('now') WHERE client_id=?",
                (cid,)
            )
            new_state = None
        else:
            conn.execute(
                "INSERT INTO voice_reception (client_id, agent_id, updated_at) VALUES (?, ?, datetime('now')) "
                "ON CONFLICT(client_id) DO UPDATE SET agent_id=excluded.agent_id, updated_at=excluded.updated_at",
                (cid, agent["id"])
            )
            new_state = agent["id"]
    return JSONResponse({"ok": True, "active_agent_id": new_state})


@router.get("/reception/status")
async def reception_status(agent=Depends(require_sms_role(*ROLES))):
    with get_db_ctx() as conn:
        _require_voice_actif(conn, agent)
        active = _get_active_reception(conn, agent["client_id"])
    if not active:
        return JSONResponse({"active": None})
    return JSONResponse({
        "active": {"id": active["id"], "prenom": active["prenom"]},
        "is_me": active["id"] == agent["id"],
    })


# ── WEBHOOKS VONAGE VOICE ────────────────────────────────────────

@router.get("/webhook/answer")
@router.post("/webhook/answer")
async def voice_webhook_answer(request: Request):
    params = await _read_vonage_params(request)
    from_raw = str(params.get("from_user") or params.get("from") or "")
    to_raw = str(params.get("to", ""))
    endpoint_type = params.get("endpoint_type", "")

    if endpoint_type == "app" or "ludvine_agent_" in from_raw:
        # Appel sortant : l'agent (app) appelle un numero externe.
        clean_to = _normalize_be_number(to_raw)
        if not clean_to:
            print(f"[VOICE-LUDVINE] appel sortant bloque (hors +32 ou numero malforme) to={to_raw!r}")
            return JSONResponse([{
                "action": "talk", "language": "fr-FR",
                "text": "Ce numéro n'est pas autorisé depuis cette ligne.",
            }])

        from_number = VOICE_FROM_NUMBER
        agent_id_out = None
        client_id_out = 1
        m = re.search(r"ludvine_agent_(\d+)", from_raw)
        if m:
            agent_id_out = int(m.group(1))
            with get_db_ctx() as conn:
                agent_row = conn.execute(
                    "SELECT c.numero, c.id AS client_id FROM agents a JOIN toktow_clients c ON c.id = a.client_id "
                    "WHERE a.id = ?", (agent_id_out,)
                ).fetchone()
            if agent_row:
                from_number = agent_row["numero"]
                client_id_out = agent_row["client_id"]

        with get_db_ctx() as conn:
            solde = _solde_compte(conn, client_id_out)
        if solde <= 0:
            print(f"[VOICE-LUDVINE] appel sortant bloque, solde epuise (client_id={client_id_out}, solde={solde})")
            return JSONResponse([{
                "action": "talk", "language": "fr-FR",
                "text": "Le solde prépayé de ce compte est épuisé. Rechargez pour continuer à passer des appels.",
            }])

        conv_uuid = params.get("conversation_uuid") or params.get("uuid")
        with get_db_ctx() as conn:
            conn.execute(
                "INSERT INTO appels_voix_ludvine (direction, tel_distant, agent_id, statut, client_id, conversation_uuid) "
                "VALUES ('out', ?, ?, 'en_cours', ?, ?)",
                (clean_to, agent_id_out, client_id_out, conv_uuid)
            )

        return JSONResponse([{
            "action": "connect",
            "from": from_number,
            "endpoint": [{"type": "phone", "number": clean_to}],
        }])

    # Appel entrant PSTN sur le numero partage : on identifie le client par le numero appele.
    to_digits = re.sub(r"[^0-9]", "", to_raw)
    with get_db_ctx() as conn:
        client_row = conn.execute(
            "SELECT id FROM toktow_clients WHERE numero = ?", (to_digits,)
        ).fetchone()
        if not client_row:
            print(f"[VOICE-LUDVINE] aucun client pour to={to_raw}, fallback client_id=1")
        client_id = client_row["id"] if client_row else 1
        client = _get_client(conn, client_id)
        if client and not client["voice_actif"]:
            return JSONResponse([{"action": "talk", "language": "fr-FR", "text": "Ce service est momentanément indisponible."}])
        active = _get_active_reception(conn, client_id)
        cur = conn.execute(
            "INSERT INTO appels_voix_ludvine (direction, tel_distant, agent_id, statut, client_id) "
            "VALUES ('in', ?, ?, 'sonne', ?)",
            (from_raw, active["id"] if active else None, client_id)
        )
        appel_id = cur.lastrowid

    ncco = []
    if active:
        ncco.append({
            "action": "connect",
            "from": to_raw or VOICE_FROM_NUMBER,
            "timeout": 20,
            "endpoint": [{"type": "app", "user": _vonage_user_name(active["id"])}],
        })

    # Si "connect" echoue (personne active / pas de reponse), la NCCO
    # continue sur les actions suivantes. Si Ludvine a active le "repondeur"
    # (deviation_active, meme bouton que n'importe quel commerce Eloise), on
    # bascule sur le vrai moteur Eloise (menu 1/2, catalogue, message+email)
    # au lieu du message bricole maison.
    commerce = _lookup_commerce_vonage(to_raw)
    if commerce and commerce.get("deviation_active"):
        nom = commerce.get("nom") or "Ludvine"
        greeting_url = _custom_audio_url(commerce, "message")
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
            "eventUrl": [ELOISE_BASE_URL + "/eloise/webhook/dtmf"],
        })
    else:
        fallback = _fallback_ncco_eloise()
        fallback[1]["eventUrl"] = [PUBLIC_BASE + f"/sms/voice/webhook/record?appel_id={appel_id}"]
        ncco.extend(fallback)

    return JSONResponse(ncco)


@router.post("/webhook/record")
async def voice_webhook_record(request: Request):
    body = await request.json()
    query = dict(request.query_params)
    recording_url = body.get("recording_url")
    appel_id = query.get("appel_id")

    if not recording_url or not appel_id:
        return JSONResponse({"ok": True})
    appel_id = int(appel_id)

    def _download():
        try:
            os.makedirs(RECORDINGS_DIR, exist_ok=True)
            wav_path = f"{RECORDINGS_DIR}/rec_{appel_id}.wav"
            r = httpx.get(recording_url, auth=(VONAGE_API_KEY, VONAGE_API_SECRET), timeout=20)
            r.raise_for_status()
            with open(wav_path, "wb") as f:
                f.write(r.content)
            with get_db_ctx() as conn:
                conn.execute(
                    "UPDATE appels_voix_ludvine SET recording_path=?, statut='message' WHERE id=?",
                    (wav_path, appel_id)
                )
        except Exception as e:
            print(f"[VOICE-LUDVINE] record download error: {e}")

    threading.Thread(target=_download, daemon=True).start()
    return JSONResponse({"ok": True})


@router.post("/webhook/event")
async def voice_webhook_event(request: Request):
    try:
        body = await request.json()
        status = body.get("status")
        conv_uuid = body.get("conversation_uuid")
        print(f"[VOICE-LUDVINE-EVENT] status={status} uuid={conv_uuid} full={body}")
        if status == "completed" and conv_uuid:
            duree = int(body.get("duration") or 0)
            with get_db_ctx() as conn:
                row = conn.execute(
                    "SELECT id, tel_distant, direction FROM appels_voix_ludvine WHERE conversation_uuid=?",
                    (conv_uuid,)
                ).fetchone()
                if row and row["direction"] == "out":
                    type_numero = _classify_be_number(row["tel_distant"])
                    cout = _cout_appel(duree, type_numero)
                    conn.execute(
                        "UPDATE appels_voix_ludvine SET duree_secondes=?, type_numero=?, cout=?, statut='termine' WHERE id=?",
                        (duree, type_numero, cout, row["id"])
                    )
    except Exception as e:
        print(f"[VOICE-LUDVINE-EVENT] error: {e}")
    return JSONResponse({"ok": True})
