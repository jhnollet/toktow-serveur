import os
import re
import httpx
from fastapi import APIRouter, Request, Form, Depends, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from database import get_db_ctx
from datetime import datetime
from auth import require_sms_role, hash_password, verify_password, create_access_token

router = APIRouter(prefix="/sms")
templates = Jinja2Templates(directory="templates")

VONAGE_API_KEY = os.environ["VONAGE_API_KEY"]
VONAGE_API_SECRET = os.environ["VONAGE_API_SECRET"]
VONAGE_SMS_FROM = "32460262795"
VONAGE_SMS_URL = "https://rest.nexmo.com/sms/json"

ROLES = ("sms_agent", "sms_manager", "admin")

# Tarif prepaye SMS (prix de vente fixe, decision du user 01/08 - independant du cout fournisseur reel)
TARIF_SMS = 0.10

# Secret partage avec le hook WooCommerce sur hellostar.be (produit "recharge to Account", id 4281)
RECHARGE_WEBHOOK_SECRET = os.environ["RECHARGE_WEBHOOK_SECRET"]

# Secret partage avec le tunnel myPOS "Licence Version" (hellostar.be/inscription/toktow-compte/)
CREATE_ACCOUNT_WEBHOOK_SECRET = os.environ["CREATE_ACCOUNT_WEBHOOK_SECRET"]

# Secret partage avec le tunnel myPOS "User version" (hellostar.be/inscription/toktow-personne/)
ADD_AGENT_WEBHOOK_SECRET = os.environ["ADD_AGENT_WEBHOOK_SECRET"]


def _tel_norm(tel: str) -> str:
    t = "".join(ch for ch in tel.strip() if ch.isdigit() or ch == "+")
    if t.startswith("00"):
        t = "+" + t[2:]
    if t.startswith("0"):
        t = "+32" + t[1:]
    if not t.startswith("+"):
        t = "+" + t
    return t


def _is_be_number(tel_intl: str) -> bool:
    """tel_intl au format +32XXXXXXXXX (sortie de _tel_norm). Rejette tout ce
    qui n'est pas belge ou malforme (double-prefixage type +320...)."""
    digits = tel_intl.lstrip("+")
    return digits.startswith("32") and not digits.startswith("320")


def _require_sms_actif(conn, agent):
    row = conn.execute("SELECT sms_actif FROM toktow_clients WHERE id=?", (agent["client_id"],)).fetchone()
    if row and not row["sms_actif"]:
        raise HTTPException(status_code=403, detail="Module SMS désactivé pour ce compte")


def _is_manager(agent) -> bool:
    return agent["role"] in ("sms_manager", "admin")


def _get_meta(conn, client_id, tel):
    return conn.execute(
        "SELECT * FROM sms_ludvine_conv_meta WHERE client_id=? AND tel_contact=?", (client_id, tel)
    ).fetchone()


# Repertoire de contacts (nom associe a un numero) : PROPRE A CHAQUE AGENT, jamais partage a
# l'echelle du commerce — deux agents du meme commerce peuvent nommer differemment le meme
# numero. Cle normalisee sans "+" pour rester compatible avec la table d'appels vocaux
# (appels_voix_ludvine.tel_distant, normalise sans "+" par _normalize_be_number cote voix).
def _contact_key(tel: str) -> str:
    return (tel or "").lstrip("+")


def _get_contact_nom(conn, agent_id, tel) -> str | None:
    row = conn.execute(
        "SELECT nom FROM agent_contacts WHERE agent_id=? AND tel=?", (agent_id, _contact_key(tel))
    ).fetchone()
    return row["nom"] if row else None


def _set_contact_nom(conn, agent_id, tel, nom: str | None) -> None:
    conn.execute(
        "INSERT INTO agent_contacts (agent_id, tel, nom) VALUES (?,?,?) "
        "ON CONFLICT(agent_id, tel) DO UPDATE SET nom=excluded.nom",
        (agent_id, _contact_key(tel), nom)
    )


def _can_access(meta, agent, manager) -> bool:
    if manager:
        return True
    if not meta or not meta["prive"]:
        return True
    return meta["owner_agent_id"] == agent["id"]


def _client_from_host(host: str):
    host = (host or "").split(":")[0]
    if host in ("", "toktow.net", "www.toktow.net"):
        return None
    slug = host.split(".")[0]
    with get_db_ctx() as conn:
        row = conn.execute("SELECT * FROM toktow_clients WHERE slug=?", (slug,)).fetchone()
    return dict(row) if row else None


def _url_base(request: Request) -> str:
    """Prefixe a utiliser dans les templates : vide sur un sous-domaine client
    (nginx reecrit deja les chemins vers /sms/... cote serveur), "/sms" sur le
    domaine generique toktow.net (pas de reecriture nginx la-bas)."""
    return "" if _client_from_host(request.headers.get("host")) else "/sms"


@router.get("/login", response_class=HTMLResponse)
async def sms_login_page(request: Request):
    client = _client_from_host(request.headers.get("host"))
    base = _url_base(request)
    return templates.TemplateResponse("login.html", {
        "request": request, "action": f"{base}/login",
        "client_nom": client["nom"] if client else None,
        "host": request.headers.get("host"),
    })


@router.post("/login")
async def sms_login(request: Request, email: str = Form(...), password: str = Form(...)):
    with get_db_ctx() as conn:
        candidates = conn.execute(
            "SELECT * FROM agents WHERE LOWER(email) = ? AND actif = 1", (email.lower(),)
        ).fetchall()

    agent = None
    for c in candidates:
        if c["role"] in ROLES and verify_password(password, c["mot_de_passe"]):
            agent = dict(c)
            break

    if not agent:
        return templates.TemplateResponse(
            "login.html",
            {"request": request, "action": "/sms/login", "error": "Email ou mot de passe incorrect"},
            status_code=401,
        )

    token = create_access_token({"sub": str(agent["id"])})
    resp = RedirectResponse(url="/sms/voice/softphone", status_code=303)
    resp.set_cookie(
        key="sms_access_token",
        value=token,
        httponly=True,
        max_age=43200,
        samesite="lax",
        secure=True,
    )
    return resp


@router.get("/logout")
async def sms_logout():
    resp = RedirectResponse(url="/sms/login", status_code=303)
    resp.delete_cookie("sms_access_token")
    return resp


@router.get("/inbox", response_class=HTMLResponse)
async def inbox(request: Request, agent=Depends(require_sms_role(*ROLES))):
    manager = _is_manager(agent)
    cid = agent["client_id"]
    with get_db_ctx() as conn:
        _require_sms_actif(conn, agent)
        rows = conn.execute("""
            SELECT tel_contact,
                   MAX(created_at) AS dernier_at,
                   (SELECT body FROM sms_ludvine_messages m2
                    WHERE m2.tel_contact = m1.tel_contact AND m2.client_id = ?
                    ORDER BY m2.created_at DESC LIMIT 1) AS dernier_body,
                   SUM(CASE WHEN direction='in' AND lu=0 THEN 1 ELSE 0 END) AS non_lus
            FROM sms_ludvine_messages m1
            WHERE m1.client_id = ?
            GROUP BY tel_contact
            ORDER BY dernier_at DESC
        """, (cid, cid)).fetchall()

        conversations = []
        for r in rows:
            meta = _get_meta(conn, cid, r["tel_contact"])
            if manager or _can_access(meta, agent, manager):
                d = dict(r)
                d["prive"] = bool(meta and meta["prive"])
                d["nom"] = _get_contact_nom(conn, agent["id"], r["tel_contact"])
                conversations.append(d)

    with get_db_ctx() as conn:
        reception = conn.execute(
            "SELECT a.prenom FROM voice_reception v JOIN agents a ON a.id = v.agent_id "
            "WHERE v.client_id = ? AND a.actif = 1", (cid,)
        ).fetchone()

    erreur = request.query_params.get("erreur")
    resp = templates.TemplateResponse("toktow_sms_inbox.html", {
        "reception_prenom": reception["prenom"] if reception else None,
        "request": request, "conversations": conversations, "agent": agent, "manager": manager, "erreur": erreur,
        "base": _url_base(request), "active_tab": "sms",
    })
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


def _conso_totaux(conn, cid, agent_id=None):
    """Totaux SMS/voix, pour tout le compte (agent_id=None) ou un seul agent."""
    filtre_agent_sms = "AND agent_id=?" if agent_id else ""
    filtre_agent_voix = "AND agent_id=?" if agent_id else ""
    params_sms = (cid, agent_id) if agent_id else (cid,)
    params_voix = (cid, agent_id) if agent_id else (cid,)

    sms = conn.execute(
        f"SELECT COUNT(*) AS nb, COALESCE(SUM(cout),0) AS cout FROM sms_ludvine_messages "
        f"WHERE client_id=? AND direction='out' {filtre_agent_sms}",
        params_sms
    ).fetchone()

    voix = conn.execute(
        f"SELECT type_numero, COUNT(*) AS nb, COALESCE(SUM(duree_secondes),0) AS duree, COALESCE(SUM(cout),0) AS cout "
        f"FROM appels_voix_ludvine WHERE client_id=? AND direction='out' AND statut='termine' {filtre_agent_voix} "
        f"GROUP BY type_numero",
        params_voix
    ).fetchall()

    voix_mobile = next((dict(r) for r in voix if r["type_numero"] == "mobile"), {"nb": 0, "duree": 0, "cout": 0})
    voix_fixe = next((dict(r) for r in voix if r["type_numero"] == "fixe"), {"nb": 0, "duree": 0, "cout": 0})
    voix_inconnu = next((dict(r) for r in voix if r["type_numero"] not in ("mobile", "fixe")), {"nb": 0, "duree": 0, "cout": 0})

    total_cout = (sms["cout"] or 0) + voix_mobile["cout"] + voix_fixe["cout"] + voix_inconnu["cout"]
    return {
        "sms_nb": sms["nb"], "sms_cout": round(sms["cout"] or 0, 2),
        "voix_mobile": voix_mobile, "voix_fixe": voix_fixe, "voix_inconnu": voix_inconnu,
        "total_cout": round(total_cout, 2),
    }


def _solde_compte(conn, cid) -> float:
    """Solde prepaye du compte entier (tous agents confondus) : total recharge - total consomme."""
    conso = _conso_totaux(conn, cid, agent_id=None)
    total_recharge = conn.execute(
        "SELECT COALESCE(SUM(montant),0) AS t FROM toktow_credits WHERE client_id=?", (cid,)
    ).fetchone()["t"]
    return round(total_recharge - conso["total_cout"], 2)


RECHARGE_PRODUIT_URL = "https://hellostar.be/produit/recharge-to-account/"
RECHARGE_PRIX_UNITE = 3.0  # prix du produit WooCommerce, montant = prix_unite x quantite


@router.get("/stats", response_class=HTMLResponse)
async def stats_page(request: Request, agent=Depends(require_sms_role(*ROLES))):
    manager = _is_manager(agent)
    cid = agent["client_id"]
    with get_db_ctx() as conn:
        conso = _conso_totaux(conn, cid, agent_id=None if manager else agent["id"])
        solde = None
        recharges = []
        slug = None
        if manager:
            client_row = conn.execute("SELECT slug FROM toktow_clients WHERE id=?", (cid,)).fetchone()
            slug = client_row["slug"] if client_row else None
            total_recharge = conn.execute(
                "SELECT COALESCE(SUM(montant),0) AS t FROM toktow_credits WHERE client_id=?", (cid,)
            ).fetchone()["t"]
            solde = round(total_recharge - conso["total_cout"], 2)
            recharges = [dict(r) for r in conn.execute(
                "SELECT * FROM toktow_credits WHERE client_id=? ORDER BY created_at DESC LIMIT 20", (cid,)
            ).fetchall()]

    recharge_url = f"{RECHARGE_PRODUIT_URL}?add-to-cart=4281&toktow_client={slug}" if slug else None

    return templates.TemplateResponse("toktow_stats.html", {
        "request": request, "agent": agent, "manager": manager, "conso": conso,
        "solde": solde, "recharges": recharges, "recharge_url": recharge_url,
        "recharge_prix_unite": RECHARGE_PRIX_UNITE,
        "tarif_sms": TARIF_SMS, "tarif_mobile": 0.22, "tarif_fixe": 0.10,
        "base": _url_base(request), "active_tab": "stats",
    })


@router.post("/stats/recharge")
async def stats_recharge(request: Request, montant: float = Form(...), note: str = Form(""),
                          agent=Depends(require_sms_role("admin"))):
    # Reserve a l'admin HelloPass (pas sms_manager) : Ludvine ne doit pas pouvoir
    # se crediter elle-meme un solde arbitraire, seul un vrai paiement confirme (myPOS,
    # a brancher) ou une saisie HelloPass doit alimenter le prepaye.
    with get_db_ctx() as conn:
        conn.execute(
            "INSERT INTO toktow_credits (client_id, montant, note, agent_id) VALUES (?, ?, ?, ?)",
            (agent["client_id"], montant, note, agent["id"])
        )
    return RedirectResponse(url=f"{_url_base(request)}/stats", status_code=303)


@router.get("/nouveau", response_class=HTMLResponse)
async def nouveau(request: Request, agent=Depends(require_sms_role(*ROLES))):
    with get_db_ctx() as conn:
        _require_sms_actif(conn, agent)
    return templates.TemplateResponse("toktow_sms_nouveau.html", {"request": request, "agent": agent, "base": _url_base(request), "active_tab": "sms"})


@router.get("/conversation/{tel}", response_class=HTMLResponse)
async def conversation(request: Request, tel: str, agent=Depends(require_sms_role(*ROLES))):
    tel = _tel_norm(tel)
    manager = _is_manager(agent)
    cid = agent["client_id"]
    with get_db_ctx() as conn:
        _require_sms_actif(conn, agent)
        meta = _get_meta(conn, cid, tel)
        if not _can_access(meta, agent, manager):
            return RedirectResponse(url="/sms/inbox?erreur=conversation_privee", status_code=303)

        conn.execute(
            "UPDATE sms_ludvine_messages SET lu=1 WHERE tel_contact=? AND direction='in' AND client_id=?",
            (tel, cid)
        )
        rows = conn.execute("""
            SELECT m.*, a.prenom AS agent_prenom
            FROM sms_ludvine_messages m
            LEFT JOIN agents a ON a.id = m.agent_id
            WHERE tel_contact=? AND m.client_id=?
            ORDER BY created_at ASC
        """, (tel, cid)).fetchall()
        nom = _get_contact_nom(conn, agent["id"], tel)

    messages = [dict(r) for r in rows]
    prive = bool(meta and meta["prive"])
    peut_toggle = manager or prive is False or (meta and meta["owner_agent_id"] == agent["id"])
    resp = templates.TemplateResponse("toktow_sms_conversation.html", {
        "request": request, "tel": tel, "messages": messages, "agent": agent, "nom": nom,
        "prive": prive, "peut_toggle": peut_toggle, "base": _url_base(request), "active_tab": "sms",
    })
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


@router.post("/conversation/{tel}/toggle-prive")
async def toggle_prive(tel: str, agent=Depends(require_sms_role(*ROLES))):
    tel = _tel_norm(tel)
    manager = _is_manager(agent)
    cid = agent["client_id"]
    with get_db_ctx() as conn:
        meta = _get_meta(conn, cid, tel)
        if not _can_access(meta, agent, manager):
            return RedirectResponse(url="/sms/inbox?erreur=conversation_privee", status_code=303)

        currently_private = bool(meta and meta["prive"])
        if currently_private:
            conn.execute(
                "UPDATE sms_ludvine_conv_meta SET prive=0, owner_agent_id=NULL WHERE client_id=? AND tel_contact=?",
                (cid, tel)
            )
        else:
            conn.execute(
                "INSERT INTO sms_ludvine_conv_meta (client_id, tel_contact, prive, owner_agent_id) VALUES (?,?,1,?) "
                "ON CONFLICT(client_id, tel_contact) DO UPDATE SET prive=1, owner_agent_id=excluded.owner_agent_id",
                (cid, tel, agent["id"])
            )
    return RedirectResponse(url=f"/sms/conversation/{tel.lstrip('+')}", status_code=303)


@router.post("/conversation/{tel}/nom")
async def set_nom(tel: str, nom: str = Form(""), agent=Depends(require_sms_role(*ROLES))):
    """Repertoire simple : associe un nom au numero, PROPRE A CET AGENT (table agent_contacts,
    jamais partage entre agents du meme commerce — voir _get_contact_nom/_set_contact_nom).
    Visible partout ou ce numero apparait pour cet agent (SMS, appels). Vide = retire le nom."""
    tel = _tel_norm(tel)
    manager = _is_manager(agent)
    cid = agent["client_id"]
    nom = nom.strip()
    with get_db_ctx() as conn:
        meta = _get_meta(conn, cid, tel)
        if not _can_access(meta, agent, manager):
            return RedirectResponse(url="/sms/inbox?erreur=conversation_privee", status_code=303)

        _set_contact_nom(conn, agent["id"], tel, nom or None)
    return RedirectResponse(url=f"/sms/conversation/{tel.lstrip('+')}", status_code=303)


@router.post("/send")
async def send(request: Request, tel: str = Form(...), body: str = Form(...),
               agent=Depends(require_sms_role(*ROLES))):
    tel = _tel_norm(tel)
    if not _is_be_number(tel):
        return RedirectResponse(url="/sms/inbox?erreur=numero_non_autorise", status_code=303)
    to_vonage = tel.lstrip("+")
    manager = _is_manager(agent)
    cid = agent["client_id"]

    with get_db_ctx() as conn:
        _require_sms_actif(conn, agent)
        meta = _get_meta(conn, cid, tel)
        if not _can_access(meta, agent, manager):
            return RedirectResponse(url="/sms/inbox?erreur=conversation_privee", status_code=303)
        if _solde_compte(conn, cid) <= 0:
            return RedirectResponse(url="/sms/inbox?erreur=solde_epuise", status_code=303)
        client_row = conn.execute("SELECT numero FROM toktow_clients WHERE id=?", (cid,)).fetchone()
    from_number = client_row["numero"] if client_row else VONAGE_SMS_FROM

    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(VONAGE_SMS_URL, data={
            "api_key": VONAGE_API_KEY,
            "api_secret": VONAGE_API_SECRET,
            "to": to_vonage,
            "from": from_number,
            "text": body,
        })
    ok = False
    try:
        data = r.json()
        ok = data.get("messages", [{}])[0].get("status") == "0"
    except Exception:
        ok = False

    with get_db_ctx() as conn:
        conn.execute(
            "INSERT INTO sms_ludvine_messages (direction, tel_contact, body, agent_id, lu, client_id, cout) "
            "VALUES ('out', ?, ?, ?, 1, ?, ?)",
            (tel, body, agent["id"], cid, TARIF_SMS if ok else 0)
        )

    return RedirectResponse(url=f"/sms/conversation/{tel.lstrip('+')}", status_code=303)


@router.post("/webhook/inbound")
@router.get("/webhook/inbound")
async def webhook_inbound(request: Request):
    params = dict(request.query_params)
    raw_body = b""
    if request.method == "POST":
        raw_body = await request.body()
        ctype = request.headers.get("content-type", "")
        if "application/json" in ctype:
            try:
                import json as _json
                params.update(_json.loads(raw_body or b"{}"))
            except Exception:
                pass
        else:
            try:
                form = await request.form()
                params.update(dict(form))
            except Exception:
                pass

    print(f"[TOKTOW-SMS] webhook inbound raw params: {params} | raw_body: {raw_body[:500]}")

    tel_from = _tel_norm(params.get("msisdn") or params.get("from") or params.get("from_number") or "")
    text = params.get("text") or params.get("body") or ""
    to_raw = "".join(ch for ch in str(params.get("to", "")) if ch.isdigit())

    if tel_from and text:
        with get_db_ctx() as conn:
            client_row = conn.execute(
                "SELECT id FROM toktow_clients WHERE numero=?", (to_raw,)
            ).fetchone()
            if not client_row:
                print(f"[TOKTOW-SMS] aucun client pour to={to_raw}, fallback client_id=1")
            client_id = client_row["id"] if client_row else 1
            conn.execute(
                "INSERT INTO sms_ludvine_messages (direction, tel_contact, body, lu, client_id) "
                "VALUES ('in', ?, ?, 0, ?)",
                (tel_from, text, client_id)
            )
    return {"ok": True}


@router.post("/webhook/recharge")
async def webhook_recharge(request: Request):
    """Appele par le hook WooCommerce sur hellostar.be quand une commande du
    produit "recharge to Account" (id 4281) passe payee. Idempotent via
    order_ref (index unique) : un replay du meme order_ref ne credite pas 2x."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")

    if body.get("secret") != RECHARGE_WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="forbidden")

    slug = str(body.get("client_slug") or "").strip()
    order_ref = str(body.get("order_ref") or "").strip()
    try:
        montant = float(body.get("montant") or 0)
    except (TypeError, ValueError):
        montant = 0

    if not slug or not order_ref or montant <= 0:
        raise HTTPException(status_code=400, detail="payload incomplet")

    with get_db_ctx() as conn:
        client_row = conn.execute("SELECT id FROM toktow_clients WHERE slug=?", (slug,)).fetchone()
        if not client_row:
            raise HTTPException(status_code=404, detail=f"client inconnu: {slug}")

        already = conn.execute(
            "SELECT id FROM toktow_credits WHERE order_ref=?", (order_ref,)
        ).fetchone()
        if already:
            return {"ok": True, "already_credited": True}

        conn.execute(
            "INSERT INTO toktow_credits (client_id, montant, note, order_ref) VALUES (?, ?, ?, ?)",
            (client_row["id"], montant, f"Recharge boutique — commande #{order_ref}", order_ref)
        )
    return {"ok": True}


@router.post("/webhook/creer-compte")
async def webhook_creer_compte(request: Request):
    """Appele par mypos-notify.php du tunnel "Licence Version" (hellostar.be/inscription/toktow-compte/)
    des que le 1er paiement (20€) est confirme — cree le compte Toktow immediatement, sans attendre
    la confirmation du mandat GoCardless (qui peut prendre plusieurs jours). Idempotent via order_ref."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")

    if body.get("secret") != CREATE_ACCOUNT_WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="forbidden")

    order_ref = str(body.get("order_ref") or "").strip()
    prenom = str(body.get("prenom") or "").strip()
    nom = str(body.get("nom") or "").strip()
    societe = str(body.get("societe") or "").strip()
    email = str(body.get("email") or "").strip().lower()
    password = str(body.get("password") or "")

    if not order_ref or not prenom or not societe or not email or len(password) < 6:
        raise HTTPException(status_code=400, detail="payload incomplet")

    with get_db_ctx() as conn:
        already = conn.execute(
            "SELECT client_id FROM toktow_clients_creation_log WHERE order_ref=?", (order_ref,)
        ).fetchone()
        if already:
            return {"ok": True, "already_created": True, "client_id": already["client_id"]}

        base_slug = re.sub(r"[^a-z0-9-]+", "-", societe.lower()).strip("-") or "compte"
        slug = base_slug
        n = 1
        while conn.execute("SELECT 1 FROM toktow_clients WHERE slug=?", (slug,)).fetchone():
            n += 1
            slug = f"{base_slug}-{n}"

        pool_row = conn.execute(
            "SELECT numero FROM toktow_numeros_pool WHERE statut='disponible' LIMIT 1"
        ).fetchone()
        numero = pool_row["numero"] if pool_row else f"EN-ATTENTE-{order_ref}"

        cur = conn.execute(
            "INSERT INTO toktow_clients (nom, numero, slug) VALUES (?, ?, ?)",
            (societe, numero, slug)
        )
        client_id = cur.lastrowid

        if pool_row:
            conn.execute(
                "UPDATE toktow_numeros_pool SET statut='assigne', assigned_client_id=?, assigned_at=datetime('now') WHERE numero=?",
                (client_id, numero)
            )

        conn.execute(
            "INSERT INTO agents (nom, prenom, email, mot_de_passe, role, langue, client_id) "
            "VALUES (?, ?, ?, ?, 'sms_manager', 'fr', ?)",
            (nom, prenom, email, hash_password(password), client_id)
        )

        conn.execute(
            "INSERT INTO toktow_clients_creation_log (order_ref, client_id) VALUES (?, ?)",
            (order_ref, client_id)
        )

    return {"ok": True, "client_id": client_id, "slug": slug, "numero_en_attente": pool_row is None}


@router.get("/webhook/statut-client")
async def webhook_statut_client(slug: str, secret: str):
    """Lecture seule, appelee par entry.php (tunnel 'User version' sur hellostar.be) AVANT le
    paiement des 5€, pour bloquer l'inscription en amont si la Licence Version (crm_actif) du
    commerce n'est pas active — evite de faire payer quelqu'un pour un ajout qui sera de toute
    facon refuse par /webhook/ajouter-agent apres coup (voir garde-fou du 03/08/2026)."""
    if secret != ADD_AGENT_WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="forbidden")
    with get_db_ctx() as conn:
        client_row = conn.execute(
            "SELECT nom, crm_actif FROM toktow_clients WHERE slug=?", (slug.strip(),)
        ).fetchone()
    if not client_row:
        raise HTTPException(status_code=404, detail=f"client inconnu: {slug}")
    return {"ok": True, "nom": client_row["nom"], "crm_actif": bool(client_row["crm_actif"])}


@router.post("/webhook/ajouter-agent")
async def webhook_ajouter_agent(request: Request):
    """Appele par mypos-notify.php du tunnel "User version" (hellostar.be/inscription/toktow-personne/)
    des que le 1er paiement (5€) est confirme — ajoute l'agent (role sms_agent) sur le compte Toktow
    EXISTANT identifie par client_slug (jamais de nouveau compte cree ici). Idempotent via order_ref."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json")

    if body.get("secret") != ADD_AGENT_WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="forbidden")

    order_ref = str(body.get("order_ref") or "").strip()
    slug = str(body.get("client_slug") or "").strip()
    prenom = str(body.get("prenom") or "").strip()
    nom = str(body.get("nom") or "").strip()
    email = str(body.get("email") or "").strip().lower()
    password = str(body.get("password") or "")

    if not order_ref or not slug or not prenom or not email or len(password) < 6:
        raise HTTPException(status_code=400, detail="payload incomplet")

    # Convention imposée (03/08/2026) : les logins agents Toktow sont des identifiants internes,
    # pas de vraies boîtes mail (aucun envoi n'est fait vers ce champ) — toujours prenom@toktow.net,
    # jamais l'email personnel réel de l'employé.
    if not email.endswith("@toktow.net"):
        raise HTTPException(status_code=400, detail="l'email de connexion doit être au format prenom@toktow.net")

    with get_db_ctx() as conn:
        already = conn.execute(
            "SELECT client_id FROM toktow_clients_creation_log WHERE order_ref=?", (order_ref,)
        ).fetchone()
        if already:
            return {"ok": True, "already_created": True, "client_id": already["client_id"]}

        client_row = conn.execute("SELECT id, slug, crm_actif FROM toktow_clients WHERE slug=?", (slug,)).fetchone()
        if not client_row:
            raise HTTPException(status_code=404, detail=f"client inconnu: {slug}")
        # Garde-fou (03/08/2026) : pas d'ajout d'employe (User version, 5€/mois) si la Licence
        # Version (20€/mois, compte de base) du commerce n'est plus active — crm_actif est le
        # champ prevu pour representer cet etat, voir CLAUDE.md section "systeme de licences".
        if not client_row["crm_actif"]:
            raise HTTPException(status_code=402, detail="licence de base inactive : impossible d'ajouter un employe tant que la Licence Version n'est pas payee/renouvelee")
        client_id = client_row["id"]

        conn.execute(
            "INSERT INTO agents (nom, prenom, email, mot_de_passe, role, langue, client_id) "
            "VALUES (?, ?, ?, ?, 'sms_agent', 'fr', ?)",
            (nom, prenom, email, hash_password(password), client_id)
        )

        conn.execute(
            "INSERT INTO toktow_clients_creation_log (order_ref, client_id) VALUES (?, ?)",
            (order_ref, client_id)
        )

    return {"ok": True, "client_id": client_id, "slug": client_row["slug"]}


@router.get("/utilisateurs", response_class=HTMLResponse)
async def utilisateurs(request: Request, agent=Depends(require_sms_role("sms_manager", "admin"))):
    with get_db_ctx() as conn:
        rows = conn.execute(
            "SELECT id, nom, prenom, email, role, actif, last_seen FROM agents "
            "WHERE role IN ('sms_agent','sms_manager') AND client_id=? ORDER BY role DESC, prenom",
            (agent["client_id"],)
        ).fetchall()
    users = []
    now = datetime.utcnow()
    for r in rows:
        u = dict(r)
        online = False
        if u.get('last_seen'):
            try:
                ls_dt = datetime.strptime(str(u['last_seen'])[:19], '%Y-%m-%d %H:%M:%S')
                online = (now - ls_dt).total_seconds() < 300
            except Exception:
                pass
        u['online'] = online
        users.append(u)
    users.sort(key=lambda x: (0 if x['online'] else 1, x['prenom']))

    with get_db_ctx() as conn:
        client_row = conn.execute("SELECT slug FROM toktow_clients WHERE id=?", (agent["client_id"],)).fetchone()
    ajouter_payant_url = (
        f"https://hellostar.be/inscription/toktow-personne/entry.php?toktow_client={client_row['slug']}"
        if client_row and client_row["slug"] else None
    )

    resp = templates.TemplateResponse("toktow_sms_utilisateurs.html", {
        "request": request, "agent": agent, "users": users, "base": _url_base(request), "active_tab": "sms",
        "ajouter_payant_url": ajouter_payant_url,
    })
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


@router.post("/utilisateurs/ajouter")
async def utilisateurs_ajouter(
    request: Request,
    prenom: str = Form(...),
    nom: str = Form(""),
    email: str = Form(...),
    password: str = Form(...),
    role: str = Form("sms_agent"),
    agent=Depends(require_sms_role("sms_manager", "admin")),
):
    if role not in ("sms_agent", "sms_manager"):
        role = "sms_agent"
    hashed = hash_password(password)
    with get_db_ctx() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO agents (nom, prenom, email, mot_de_passe, role, langue, client_id) "
            "VALUES (?, ?, ?, ?, ?, 'fr', ?)",
            (nom, prenom, email.lower().strip(), hashed, role, agent["client_id"])
        )
    return RedirectResponse(url="/sms/utilisateurs", status_code=303)


@router.post("/utilisateurs/{user_id}/toggle")
async def utilisateurs_toggle(user_id: int, agent=Depends(require_sms_role("sms_manager", "admin"))):
    with get_db_ctx() as conn:
        conn.execute(
            "UPDATE agents SET actif = 1 - actif WHERE id=? AND role IN ('sms_agent','sms_manager') AND client_id=?",
            (user_id, agent["client_id"])
        )
    return RedirectResponse(url="/sms/utilisateurs", status_code=303)
