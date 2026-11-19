from fastapi import APIRouter, Request, Form, UploadFile, File
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from database import get_db_ctx
import secrets, os, json, shutil
from datetime import datetime

router = APIRouter()
templates = Jinja2Templates(directory="templates")

UPLOAD_DIR = "/var/www/toktow/uploads/onboarding"
os.makedirs(UPLOAD_DIR, exist_ok=True)

SECTEURS = {
    "immobilier": {
        "label": "Immobilier",
        "emoji": "🏠",
        "couleur": "#1D9E75",
        "boutons": ["Nos biens", "Nos locations"],
    },
    "artisan": {
        "label": "Artisan / Rénovation",
        "emoji": "🔨",
        "couleur": "#E07B39",
        "boutons": ["Nos réalisations", "Devis gratuit"],
    },
    "automobile": {
        "label": "Automobile",
        "emoji": "🚗",
        "couleur": "#2563EB",
        "boutons": ["Nos véhicules", "Prendre RDV"],
    },
    "medical": {
        "label": "Médical / Santé",
        "emoji": "⚕️",
        "couleur": "#0EA5E9",
        "boutons": ["Prendre RDV", "Nos services"],
    },
    "coiffure": {
        "label": "Coiffure / Esthétique",
        "emoji": "💇",
        "couleur": "#EC4899",
        "boutons": ["Nos prestations", "Prendre RDV"],
    },
    "friterie": {
        "label": "Friterie / Snack",
        "emoji": "🍟",
        "couleur": "#F59E0B",
        "boutons": ["Notre carte", "Commander"],
    },
    "restaurant": {
        "label": "Restaurant",
        "emoji": "🍽️",
        "couleur": "#DC2626",
        "boutons": ["Notre menu", "Réserver"],
    },
    "autre": {
        "label": "Autre",
        "emoji": "💼",
        "couleur": "#6366F1",
        "boutons": ["Nos services", "Nous contacter"],
    },
}

RESEAUX = {
    "facebook":  {"label": "Facebook",    "couleur": "#1877F2"},
    "instagram": {"label": "Instagram",   "couleur": "#E1306C"},
    "linkedin":  {"label": "LinkedIn",    "couleur": "#0A66C2"},
    "tiktok":    {"label": "TikTok",      "couleur": "#010101"},
    "youtube":   {"label": "YouTube",     "couleur": "#FF0000"},
    "twitter":   {"label": "X / Twitter", "couleur": "#000000"},
}


def _get_token(token: str):
    with get_db_ctx() as conn:
        row = conn.execute(
            "SELECT * FROM onboarding_tokens WHERE token=?", (token,)
        ).fetchone()
    return row


def _send_onboarding_email(cfg: dict, email: str, prenom: str, nom: str,
                            token: str, commande_ref: str, pack: str):
    lien = f"https://toktow.net/onboarding/{token}"
    recap = f"<br>Commande : <strong>{commande_ref}</strong>" if commande_ref else ""
    recap += f"<br>Pack : <strong>{pack}</strong>" if pack else ""

    html_body = (
        '<div style="background:#fff;border-radius:12px;padding:28px 32px;font-family:Arial,sans-serif;">'

        '<div style="text-align:center;margin-bottom:24px;">'
        '<span style="font-size:2rem;font-weight:800;color:#1a3a5c;">Hello</span>'
        '<span style="font-size:2rem;font-weight:800;color:#f8c94b;">Pass</span>'
        '<div style="color:#6b7280;font-size:0.85rem;margin-top:4px;">'
        'Votre carte de visite digitale professionnelle'
        '</div>'
        '</div>'

        f'<p style="font-size:1rem;color:#374151;margin-bottom:16px;">'
        f'Bonjour <strong>{prenom} {nom}</strong>,</p>'

        '<div style="background:#f0fff8;border:2px solid #1D9E75;border-radius:10px;'
        'padding:16px;margin-bottom:20px;">'
        '<div style="font-size:0.9rem;font-weight:700;color:#1D9E75;margin-bottom:6px;">'
        '&#10003;&nbsp; Paiement confirm&eacute;'
        '</div>'
        f'<div style="font-size:0.88rem;color:#374151;">{recap}</div>'
        '</div>'

        '<p style="font-size:0.95rem;color:#374151;line-height:1.7;margin-bottom:20px;">'
        'Votre carte HelloPass est en cours de cr&eacute;ation.<br>'
        'Pour finaliser votre profil, cliquez sur le bouton ci-dessous et remplissez '
        'le formulaire <strong>(3 minutes maximum)</strong> :'
        '<ul style="margin:12px 0 0 20px;color:#374151;font-size:0.9rem;">'
        '<li>Choisissez votre template selon votre m&eacute;tier</li>'
        '<li>Uploadez votre logo et vos photos</li>'
        '<li>S&eacute;lectionnez vos r&eacute;seaux sociaux</li>'
        '</ul>'
        '</p>'

        '<div style="text-align:center;margin:28px 0;">'
        f'<a href="{lien}" style="background:linear-gradient(135deg,#f8c94b,#e6a817);'
        'color:#0f1c2e;text-decoration:none;padding:16px 40px;border-radius:50px;'
        'font-weight:800;font-size:1rem;display:inline-block;">'
        '&#9999;&#65039;&nbsp; Cr&eacute;er ma carte HelloPass'
        '</a>'
        '</div>'

        f'<p style="font-size:0.78rem;color:#9ca3af;text-align:center;">'
        f'Lien direct : <a href="{lien}" style="color:#1a3a5c;word-break:break-all;">{lien}</a>'
        '</p>'

        '<hr style="border:none;border-top:1px solid #e5e7eb;margin:24px 0">'

        '<p style="font-size:0.8rem;color:#6b7280;text-align:center;">'
        'Notre &eacute;quipe cr&eacute;e votre carte dans les <strong>48h ouvrables</strong> '
        'apr&egrave;s r&eacute;ception de vos informations.<br>'
        'Questions&nbsp;: <a href="mailto:contact@hellostar.be" style="color:#1a3a5c;">'
        'contact@hellostar.be</a>'
        '</p>'
        '</div>'
    )

    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.header import Header

    host     = cfg.get("smtp_host", "")
    port     = int(cfg.get("smtp_port", 465))
    use_ssl  = cfg.get("smtp_ssl", "true").lower() in ("true", "1", "yes")
    user     = cfg.get("smtp_user", "")
    pwd      = cfg.get("smtp_password", "")

    full_html = (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        f'<body style="margin:0;padding:20px;background:#f0faf6;font-family:Arial,sans-serif;">'
        f'<div style="max-width:560px;margin:0 auto;">{html_body}</div>'
        '</body></html>'
    )

    msg = MIMEMultipart("alternative")
    msg["From"] = f"{Header('HelloPass', 'utf-8').encode()} <{user}>"
    msg["To"]   = email
    msg["Subject"] = Header(
        f"Bienvenue {prenom} — Créez votre carte HelloPass", "utf-8"
    ).encode()
    msg.attach(MIMEText(full_html, "html", "utf-8"))

    if use_ssl:
        with smtplib.SMTP_SSL(host, port) as srv:
            if user and pwd:
                srv.login(user, pwd)
            srv.sendmail(user, email, msg.as_string())
    else:
        with smtplib.SMTP(host, port) as srv:
            srv.starttls()
            if user and pwd:
                srv.login(user, pwd)
            srv.sendmail(user, email, msg.as_string())


def _send_admin_notification(cfg, tok, nom_societe, tel_agence, tel_agence_2, adresse, code_postal,
                              localite, num_ipi, liens, profils, template, logo_path):
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.header import Header

    admin_email = [cfg.get("smtp_user", ""), "john.nollet@hellostar.be"]
    admin_email = [e for e in admin_email if e]
    host    = cfg.get("smtp_host", "")
    port    = int(cfg.get("smtp_port", 465))
    use_ssl = cfg.get("smtp_ssl", "true").lower() in ("true", "1", "yes")
    user    = cfg.get("smtp_user", "")
    pwd     = cfg.get("smtp_password", "")

    prenom  = tok["prenom_contact"]
    nom     = tok["nom_contact"]
    email_c = tok["email_prospect"]

    # Profils
    profils_html = ""
    for i, p in enumerate(profils, 1):
        ipi_line = f"<br>&nbsp;&nbsp;N° IPI : <strong>{p.get('num_ipi','')}</strong>" if p.get("num_ipi") else ""
        photo = p.get("photo_path", "")
        recto = p.get("carte_recto_path", "")
        verso = p.get("carte_verso_path", "")
        photo_html = (
            f'<br><a href="https://toktow.net{photo}" style="display:inline-block;margin-top:6px;">'
            f'<img src="https://toktow.net{photo}" style="height:80px;border-radius:6px;border:1px solid #e5e7eb;"></a>'
        ) if photo else ""
        recto_line = f'<br>&nbsp;&nbsp;🪪 Recto carte : <a href="https://toktow.net{recto}">voir</a>' if recto else ""
        verso_line = f'<br>&nbsp;&nbsp;🔄 Verso carte : <a href="https://toktow.net{verso}">voir</a>' if verso else ""
        profils_html += (
            f'<div style="margin-bottom:10px;padding:10px;background:#f9fafb;border-radius:8px;">'
            f'<strong>Profil {i} : {p.get("prenom","")} {p.get("nom","")}</strong>'
            f'<br>&nbsp;&nbsp;Titre : {p.get("titre","")}'
            f'<br>&nbsp;&nbsp;Tél : {p.get("tel","") or "—"}'
            f'<br>&nbsp;&nbsp;Email : {p.get("email","") or "—"}'
            f'{ipi_line}'
            f'{photo_html}'
            f'{recto_line}'
            f'{verso_line}'
            f'</div>'
        )

    # Liens
    liens_html = ""
    for k, v in liens.items():
        if v:
            liens_html += f'<br>&nbsp;&nbsp;{k.capitalize()} : <a href="{v}">{v}</a>'

    adresse_full = " ".join(filter(None, [adresse, code_postal, localite]))

    html = (
        '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;">'
        '<div style="background:#1a3a5c;color:#f8c94b;padding:20px;border-radius:10px 10px 0 0;text-align:center;">'
        '<h2 style="margin:0">📋 Nouvelle soumission HelloPass</h2>'
        '</div>'
        '<div style="background:#fff;padding:24px;border:1px solid #e5e7eb;border-radius:0 0 10px 10px;">'
        f'<p><strong>Client :</strong> {prenom} {nom} — <a href="mailto:{email_c}">{email_c}</a></p>'
        f'<p><strong>Template :</strong> {template}</p>'
        f'<hr>'
        f'<p><strong>Entreprise :</strong> {nom_societe}</p>'
        f'<p><strong>Tél entreprise :</strong> {tel_agence or "—"}'
        + (f' / {tel_agence_2}' if tel_agence_2 else '') + '</p>'
        f'<p><strong>Adresse :</strong> {adresse_full or "—"}</p>'
        + (f'<p><strong>N° IPI entreprise :</strong> {num_ipi}</p>' if num_ipi else '')
        + (f'<p><strong>Logo :</strong> <a href="https://toktow.net{logo_path}">voir le logo</a></p>' if logo_path else '')
        + f'<hr><p><strong>Réseaux / Liens :</strong>{liens_html or " —"}</p>'
        f'<hr><p><strong>Profils ({len(profils)}) :</strong></p>'
        f'{profils_html}'
        '</div></div>'
    )

    full_html = (
        '<!DOCTYPE html><html><head><meta charset="utf-8"></head>'
        f'<body style="background:#f0faf6;padding:20px;">{html}</body></html>'
    )

    msg = MIMEMultipart("alternative")
    msg["From"] = f"{Header('HelloPass', 'utf-8').encode()} <{user}>"
    msg["To"]   = ", ".join(admin_email)
    msg["Subject"] = Header(
        f"[HelloPass] Nouvelle fiche : {prenom} {nom} — {nom_societe}", "utf-8"
    ).encode()
    msg.attach(MIMEText(full_html, "html", "utf-8"))

    if use_ssl:
        with smtplib.SMTP_SSL(host, port) as srv:
            if user and pwd:
                srv.login(user, pwd)
            srv.sendmail(user, admin_email, msg.as_string())
    else:
        with smtplib.SMTP(host, port) as srv:
            srv.starttls()
            if user and pwd:
                srv.login(user, pwd)
            srv.sendmail(user, admin_email, msg.as_string())


# ── API WooCommerce → génère token + envoie email ──

@router.post("/api/onboarding/generer")
async def api_generer_onboarding(request: Request):
    """Appelé par WooCommerce après paiement confirmé."""
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "JSON invalide."}, status_code=400)

    api_key = data.get("api_key", "")
    with get_db_ctx() as conn:
        cfg = {row["cle"]: row["valeur"]
               for row in conn.execute("SELECT cle, valeur FROM configuration").fetchall()}

    if not api_key or api_key != cfg.get("onboarding_api_key", ""):
        return JSONResponse({"ok": False, "msg": "Cle API invalide."}, status_code=403)

    prenom       = (data.get("prenom") or "").strip()
    nom          = (data.get("nom") or "").strip()
    email        = (data.get("email") or "").strip().lower()
    commande_ref = (data.get("commande_ref") or "").strip()
    pack         = (data.get("pack") or "").strip()

    if not email:
        return JSONResponse({"ok": False, "msg": "Email obligatoire."}, status_code=400)

    with get_db_ctx() as conn:
        existing = conn.execute(
            "SELECT token FROM onboarding_tokens WHERE email_prospect=? AND submitted_at IS NULL",
            (email,)
        ).fetchone()
        if existing:
            tok = existing["token"]
            return JSONResponse({
                "ok": True, "token": tok,
                "lien": f"https://toktow.net/onboarding/{tok}",
                "msg": "Token existant reutilise."
            })

        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO onboarding_tokens"
            " (rdv_id, token, prenom_contact, nom_contact, email_prospect, secteur)"
            " VALUES (?,?,?,?,?,?)",
            (0, token, prenom, nom, email, "")
        )

    try:
        _send_onboarding_email(cfg, email, prenom, nom, token, commande_ref, pack)
    except Exception:
        pass

    return JSONResponse({
        "ok": True,
        "token": token,
        "lien": f"https://toktow.net/onboarding/{token}"
    })


# ── Formulaire client ──

@router.get("/onboarding/{token}", response_class=HTMLResponse)
async def onboarding_form(request: Request, token: str):
    tok = _get_token(token)
    if not tok:
        return HTMLResponse("<h2>Lien invalide ou expiré.</h2>", status_code=404)
    if tok["submitted_at"]:
        return templates.TemplateResponse("onboarding_merci.html", {
            "request": request, "tok": dict(tok)
        })
    return templates.TemplateResponse("onboarding.html", {
        "request": request,
        "tok": dict(tok),
        "secteurs": SECTEURS,
        "reseaux": RESEAUX,
    })


@router.post("/onboarding/{token}/upload")
async def onboarding_upload(token: str, file: UploadFile = File(...),
                             type: str = Form("photo")):
    tok = _get_token(token)
    if not tok:
        return JSONResponse({"ok": False, "msg": "Token invalide."}, status_code=404)
    if tok["submitted_at"]:
        return JSONResponse({"ok": False, "msg": "Formulaire déjà soumis."})

    ext = os.path.splitext(file.filename or "")[-1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        return JSONResponse({"ok": False, "msg": "Format non supporté (jpg, png, webp)."})

    token_dir = os.path.join(UPLOAD_DIR, token)
    os.makedirs(token_dir, exist_ok=True)
    safe_name = f"{type}_{secrets.token_hex(6)}{ext}"
    dest = os.path.join(token_dir, safe_name)
    with open(dest, "wb") as f:
        shutil.copyfileobj(file.file, f)

    return JSONResponse({"ok": True, "path": f"/uploads/onboarding/{token}/{safe_name}"})


@router.post("/onboarding/{token}")
async def onboarding_submit(request: Request, token: str):
    tok = _get_token(token)
    if not tok:
        return JSONResponse({"ok": False, "msg": "Token invalide."}, status_code=404)
    if tok["submitted_at"]:
        return JSONResponse({"ok": False, "msg": "Formulaire déjà soumis."})

    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "Données invalides."}, status_code=400)

    nom_societe  = (data.get("nom_societe") or "").strip()
    tel_agence   = (data.get("tel_agence") or "").strip()
    tel_agence_2 = (data.get("tel_agence_2") or "").strip()
    adresse      = (data.get("adresse") or "").strip()
    code_postal  = (data.get("code_postal") or "").strip()
    localite     = (data.get("localite") or "").strip()
    num_ipi      = (data.get("num_ipi") or "").strip()
    profils      = data.get("profils", [])
    liens        = data.get("liens", {})
    # reseaux = liste des clés qui ont un lien renseigné
    reseaux = [k for k, v in liens.items() if v and k != "externe"]

    if not nom_societe:
        return JSONResponse({"ok": False, "msg": "Le nom de l'entreprise est obligatoire."})
    if not profils:
        return JSONResponse({"ok": False, "msg": "Ajoutez au moins un profil."})

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_db_ctx() as conn:
        conn.execute(
            "INSERT INTO onboarding_submissions"
            " (token_id, rdv_id, template_choisi, nom_societe, logo_path,"
            "  tel_agence, tel_entreprise_2, adresse, code_postal, localite, num_ipi,"
            "  reseaux_json, liens_json, profils_json, submitted_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                tok["id"], tok["rdv_id"],
                data.get("template_choisi", ""),
                nom_societe,
                data.get("logo_path", ""),
                tel_agence, tel_agence_2, adresse, code_postal, localite, num_ipi,
                json.dumps(reseaux, ensure_ascii=False),
                json.dumps(liens, ensure_ascii=False),
                json.dumps(profils, ensure_ascii=False),
                now_str,
            )
        )
        conn.execute(
            "UPDATE onboarding_tokens SET submitted_at=? WHERE token=?",
            (now_str, token)
        )
        cfg = {row["cle"]: row["valeur"]
               for row in conn.execute("SELECT cle, valeur FROM configuration").fetchall()}

    try:
        _send_admin_notification(cfg, tok, nom_societe, tel_agence, tel_agence_2, adresse, code_postal,
                                 localite, num_ipi, liens, profils,
                                 data.get("template_choisi", ""),
                                 data.get("logo_path", ""))
    except Exception:
        pass

    return JSONResponse({"ok": True})


@router.get("/onboarding/{token}/merci", response_class=HTMLResponse)
async def onboarding_merci(request: Request, token: str):
    tok = _get_token(token)
    if not tok:
        return HTMLResponse("<h2>Lien invalide.</h2>", status_code=404)
    return templates.TemplateResponse("onboarding_merci.html", {
        "request": request, "tok": dict(tok)
    })
