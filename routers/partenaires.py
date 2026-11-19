from fastapi import APIRouter, Request, Depends, Form, Query, UploadFile, File
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, FileResponse, Response
from fastapi.templating import Jinja2Templates
from auth import require_role, hash_password
from database import get_db_ctx
from logger import log_action, get_ip
from datetime import datetime, timedelta, date as date_cls
import re, os, shutil, secrets, string

router = APIRouter()
templates = Jinja2Templates(directory="templates")

HEURES_AGENDA = [
    "09:00","09:30","10:00","10:30","11:00","11:30",
    "12:00","12:30","13:00","13:30",
    "14:00","14:30","15:00","15:30","16:00","16:30","17:00","17:30",
    "18:00","18:30","19:00","19:30","20:00"
]
JOURS_FR = ["Lundi","Mardi","Mercredi","Jeudi","Vendredi","Samedi","Dimanche"]
UPLOAD_DIR = "/var/www/toktow/uploads/recordings"
os.makedirs(UPLOAD_DIR, exist_ok=True)


def _norm_tel(tel: str) -> str:
    return re.sub(r"[\s\-\.\(\)]", "", tel.strip())


def _require_partenaire(agent=Depends(require_role("partenaire"))):
    return agent


def _expire_reservations():
    """Libère les créneaux expirés (>15 min sans validation)."""
    with get_db_ctx() as conn:
        conn.execute("""
            UPDATE rdv_partenaires
            SET statut='expire'
            WHERE statut='reserve' AND expire_at < CURRENT_TIMESTAMP
        """)
        conn.execute("""
            UPDATE rdv_partenaires
            SET statut='expire'
            WHERE filler_for IS NOT NULL
              AND filler_for IN (
                SELECT id FROM rdv_partenaires WHERE statut='expire'
              )
        """)


# ─── Vérifications temps réel inscription ───


def _bienvenue_html(prenom, nom_societe, em, mot_de_passe):
    return f"""
<div style="background:#0a3d2e;padding:26px 30px;text-align:center;border-radius:8px 8px 0 0;">
  <div style="color:#ffffff;font-family:Arial,sans-serif;font-size:28px;font-weight:900;letter-spacing:5px;">TOKTOW</div>
  <div style="color:#d4f5ec;font-family:Arial,sans-serif;font-size:13px;font-style:italic;margin-top:8px;">
    TOKTOW, la garantie d\'un partenaire qui tient ses engagements
  </div>
</div>
<div style="background:#ffffff;padding:28px 30px;border:1px solid #e0e0e0;">
  <p style="margin:0 0 14px;font-size:15px;font-weight:700;color:#0d1a6e;">Bienvenue {prenom} !</p>
  <p style="margin:0 0 14px;font-size:14px;color:#333;line-height:1.6;">
    Votre centre <strong>{nom_societe}</strong> a été validé comme partenaire TOKTOW.<br>
    Voici vos identifiants de connexion à la plateforme :
  </p>
  <div style="background:#f0faf6;border-left:4px solid #0a3d2e;border-radius:6px;padding:16px 20px;margin:18px 0;">
    <div style="font-size:13px;color:#555;margin-bottom:6px;">🌐 Plateforme</div>
    <div style="font-size:15px;font-weight:800;color:#0d1a6e;margin-bottom:12px;">https://toktow.net</div>
    <div style="font-size:13px;color:#555;margin-bottom:4px;">🏢 Centre</div>
    <div style="font-size:15px;font-weight:700;color:#222;margin-bottom:12px;">{nom_societe}</div>
    <div style="font-size:13px;color:#555;margin-bottom:4px;">📧 Login</div>
    <div style="font-size:15px;font-weight:700;color:#222;margin-bottom:12px;">{em}</div>
    <div style="font-size:13px;color:#555;margin-bottom:4px;">🔑 Mot de passe</div>
    <div style="font-size:18px;font-weight:900;color:#0a3d2e;letter-spacing:2px;">{mot_de_passe}</div>
  </div>
  <p style="margin:14px 0 6px;font-size:13px;color:#888;line-height:1.6;">
    Nous vous recommandons de modifier votre mot de passe lors de votre première connexion.<br>
    Pour toute question, contactez-nous à
    <a href="mailto:contact@hellostar.be" style="color:#0a3d2e;font-weight:700;">contact@hellostar.be</a>.
  </p>
</div>
<div style="background:#0a3d2e;padding:14px 30px;text-align:center;border-radius:0 0 8px 8px;">
  <div style="color:#ffffff;font-family:Arial,sans-serif;font-size:11px;font-style:italic;margin-bottom:8px;">
    TOKTOW, la garantie d\'un partenaire qui tient ses engagements
  </div>
  <div style="color:#d4f5ec;font-family:Arial,sans-serif;font-size:11px;line-height:1.8;">
    <strong style="color:#fff;">MERCURE &amp; CO</strong> · Anvers, Belgium<br>
    TVA BE 524 352 306 · WS +32 472 291 150<br>
    <a href="mailto:contact@hellostar.be" style="color:#d4f5ec;text-decoration:none;">contact@hellostar.be</a>
  </div>
</div>
"""

def _send_toktow_email(config: dict, to: str, subject: str, html_body: str):
    """Envoi email TOKTOW avec design propre, sans wrapper HV."""
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.header import Header
    host = config.get("smtp_host", "")
    port = int(config.get("smtp_port", 465))
    use_ssl = config.get("smtp_ssl", "true").lower() in ("true", "1", "yes")
    user = config.get("smtp_user", "")
    pwd = config.get("smtp_password", "")
    from_name = "TOKTOW Partenaires"
    from_addr = user  # Gmail force l'adresse authentifiée

    full_html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:20px;background:#f0faf6;font-family:Arial,sans-serif;">
  <div style="max-width:560px;margin:0 auto;">
    {html_body}
  </div>
</body></html>"""

    msg = MIMEMultipart("alternative")
    msg["From"] = f"{Header(from_name, 'utf-8').encode()} <{from_addr}>"
    msg["To"] = to
    msg["Subject"] = Header(subject, "utf-8").encode()
    msg.attach(MIMEText(full_html, "html", "utf-8"))

    if use_ssl:
        with smtplib.SMTP_SSL(host, port) as srv:
            if user and pwd:
                srv.login(user, pwd)
            srv.sendmail(from_addr, to, msg.as_string())
    else:
        with smtplib.SMTP(host, port) as srv:
            srv.starttls()
            if user and pwd:
                srv.login(user, pwd)
            srv.sendmail(from_addr, to, msg.as_string())


@router.get("/rejoindre/check-email")
async def check_email(email: str = Query(...)):
    import re, socket
    em = email.strip().lower()

    # Format strict
    if not re.match(r'^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$', em):
        return JSONResponse({"disponible": False, "msg": "Format d'email invalide."})

    # Doublon BDD
    with get_db_ctx() as conn:
        pris = (
            conn.execute("SELECT id FROM centres WHERE LOWER(email)=?", (em,)).fetchone() or
            conn.execute("SELECT id FROM agents WHERE LOWER(email)=?", (em,)).fetchone()
        )
    if pris:
        return JSONResponse({"disponible": False, "msg": "Cet email est déjà utilisé."})
    return JSONResponse({"disponible": True})


@router.get("/rejoindre/check-tel")
async def check_tel(telephone: str = Query(...)):
    tel = _norm_tel(telephone)
    if len(tel) < 8:
        return JSONResponse({"disponible": True})
    with get_db_ctx() as conn:
        pris = conn.execute(
            "SELECT id FROM centres WHERE REPLACE(REPLACE(REPLACE(telephone,' ',''),'-',''),'.','')=?",
            (tel,)
        ).fetchone()
    if pris:
        return JSONResponse({"disponible": False, "msg": "Ce numéro est déjà associé à une demande."})
    return JSONResponse({"disponible": True})



@router.get("/partenaire/check-email-prospect")
async def check_email_prospect(
    email: str = Query(...),
    rdv_id: int = Query(0),
    agent=Depends(require_role("partenaire", "admin", "superviseur"))
):
    import re, socket
    em = email.strip().lower()

    if not re.match(r'^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$', em):
        return JSONResponse({"ok": False, "msg": "Format d'email invalide."})

    domain = em.split("@")[1]
    try:
        socket.getaddrinfo(domain, None)
    except socket.gaierror:
        return JSONResponse({"ok": False, "msg": f"Domaine @{domain} introuvable."})

    with get_db_ctx() as conn:
        existing = conn.execute(
            "SELECT id, date_rdv, heure_rdv FROM rdv_partenaires "
            "WHERE LOWER(email_prospect)=? AND id!=? AND statut NOT IN ('expire','annule')",
            (em, rdv_id)
        ).fetchone()
    if existing:
        return JSONResponse({"ok": False,
            "msg": f"Email déjà utilisé dans un RDV du {existing['date_rdv']} à {existing['heure_rdv']}."})

    return JSONResponse({"ok": True})


@router.get("/rejoindre/check-fiscal")
async def check_fiscal(pays: str = Query(...), num: str = Query(...)):
    """Vérifie le numéro fiscal / TVA et retourne le nom de la société."""
    import requests as req_lib, xml.etree.ElementTree as ET

    num_clean = num.strip().upper().replace(' ', '').replace('.', '').replace('-', '')
    if len(num_clean) < 4:
        return JSONResponse({"found": None, "msg": "Numéro trop court."})

    # ── EU : VIES (Belgique, France) ──
    vies_codes = {"Belgique": "BE", "France": "FR"}
    if pays in vies_codes:
        cc = vies_codes[pays]
        vat = num_clean[len(cc):] if num_clean.startswith(cc) else num_clean
        soap = f"""<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
            xmlns:urn="urn:ec.europa.eu:taxud:vies:services:checkVat:types">
           <soapenv:Header/>
           <soapenv:Body>
              <urn:checkVat>
                 <urn:countryCode>{cc}</urn:countryCode>
                 <urn:vatNumber>{vat}</urn:vatNumber>
              </urn:checkVat>
           </soapenv:Body>
        </soapenv:Envelope>"""
        try:
            r = req_lib.post(
                "https://ec.europa.eu/taxation_customs/vies/services/checkVatService",
                data=soap.encode("utf-8"),
                headers={"Content-Type": "text/xml; charset=utf-8"},
                timeout=8
            )
            root = ET.fromstring(r.text)
            ns = {
                "soap": "http://schemas.xmlsoap.org/soap/envelope/",
                "urn": "urn:ec.europa.eu:taxud:vies:services:checkVat:types"
            }
            valid_el = root.find(".//urn:valid", ns)
            name_el  = root.find(".//urn:name", ns)
            is_valid = valid_el is not None and valid_el.text == "true"
            nom = (name_el.text or "").strip() if name_el is not None else ""
            if is_valid:
                return JSONResponse({"found": True, "nom": nom or "Nom non fourni par VIES",
                                     "msg": f"✓ Société trouvée : {nom or 'nom non divulgué'}"})
            else:
                return JSONResponse({"found": False, "nom": None,
                                     "msg": "✗ Numéro non trouvé dans VIES (registre EU)"})
        except Exception as e:
            return JSONResponse({"found": None, "nom": None,
                                 "msg": "⚠ Service VIES temporairement indisponible"})

    # ── Tunisie : DGI / Registre national ──
    if pays == "Tunisie":
        try:
            # Normaliser : extraire la partie numérique principale
            parts = num.strip().split("/")
            mat = parts[0].strip().zfill(7) if parts else num_clean[:7]
            r = req_lib.get(
                "https://www.registre.tn/espaceEntreprise/rechercheEntreprise.do",
                params={"matriculeFiscal": mat},
                headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "fr"},
                timeout=8
            )
            if r.status_code == 200 and len(r.text) > 200:
                import re as re_mod
                # Chercher le nom de société dans la page HTML
                m = re_mod.search(r'(?:Raison Sociale|Dénomination)[^<]*</[^>]+>\s*<[^>]+>([^<]+)<', r.text)
                if not m:
                    m = re_mod.search(r'class="[^"]*entreprise[^"]*"[^>]*>([^<]{4,})<', r.text, re_mod.IGNORECASE)
                if m:
                    nom = m.group(1).strip()
                    return JSONResponse({"found": True, "nom": nom,
                                         "msg": f"✓ Société trouvée : {nom}"})
                # Page chargée mais nom non extrait
                if "matricule" in r.text.lower() or "entreprise" in r.text.lower():
                    return JSONResponse({"found": True, "nom": None,
                                         "msg": "✓ Matricule trouvé (nom non extractible)"})
            return JSONResponse({"found": False, "nom": None,
                                 "msg": "✗ Matricule non trouvé dans le registre tunisien"})
        except Exception:
            return JSONResponse({"found": None, "nom": None,
                                 "msg": "⚠ Registre tunisien temporairement indisponible"})

    # ── Maroc : ICE ──
    if pays == "Maroc":
        try:
            r = req_lib.get(
                "https://www.ompic.ma/fr/search/company",
                params={"q": num_clean[:15]},
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=8
            )
            if r.status_code == 200:
                import re as re_mod
                m = re_mod.search(r'<td[^>]*>\s*([A-Z][^<]{3,60})\s*</td>', r.text)
                if m:
                    nom = m.group(1).strip()
                    return JSONResponse({"found": True, "nom": nom,
                                         "msg": f"✓ Société trouvée : {nom}"})
            return JSONResponse({"found": False, "nom": None,
                                 "msg": "✗ ICE non trouvé dans le registre marocain"})
        except Exception:
            return JSONResponse({"found": None, "nom": None,
                                 "msg": "⚠ Registre marocain temporairement indisponible"})

    # ── Autres pays ──
    return JSONResponse({"found": None, "nom": None,
                         "msg": "⚠ Vérification automatique non disponible pour ce pays"})


# ─── Page publique — Formulaire de demande ───

@router.get("/rejoindre", response_class=HTMLResponse)
async def rejoindre_page(request: Request):
    return templates.TemplateResponse("rejoindre.html", {"request": request})


@router.post("/rejoindre", response_class=HTMLResponse)
async def rejoindre_submit(
    request: Request,
    nom_societe: str = Form(...),
    pays: str = Form("Tunisie"),
    date_creation: str = Form(""),
    adresse_rue: str = Form(""),
    adresse_cp: str = Form(""),
    adresse_ville: str = Form(""),
    region: str = Form(""),
    num_tva: str = Form(""),
    num_rc: str = Form(""),
    nom_responsable: str = Form(...),
    prenom_responsable: str = Form(...),
    email: str = Form(...),
    telephone: str = Form(...),
    message: str = Form(""),
    activite_rdv: str = Form(""),
    activite_vente_ligne: str = Form(""),
    activite_vente_produits: str = Form(""),
):
    em = email.strip().lower()
    tel = _norm_tel(telephone)
    acts = []
    if activite_rdv:           acts.append("Prise de RDV")
    if activite_vente_ligne:   acts.append("Vente en ligne hellostar.be")
    if activite_vente_produits: acts.append("Marketplace TOKTOW")
    activites_str = ", ".join(acts) or None
    form_data = {
        "nom_societe": nom_societe, "pays": pays,
        "date_creation": date_creation, "adresse_rue": adresse_rue,
        "adresse_cp": adresse_cp, "adresse_ville": adresse_ville,
        "region": region, "num_tva": num_tva, "num_rc": num_rc,
        "nom_responsable": nom_responsable, "prenom_responsable": prenom_responsable,
        "email": email, "telephone": telephone,
        "message": message,
        "activite_rdv": activite_rdv,
        "activite_vente_ligne": activite_vente_ligne,
        "activite_vente_produits": activite_vente_produits,
    }

    def err(msg):
        return templates.TemplateResponse("rejoindre.html", {
            "request": request, "error": msg, "form": form_data,
        })

    try:
        with get_db_ctx() as conn:
            if (conn.execute("SELECT id FROM centres WHERE LOWER(email)=?", (em,)).fetchone() or
                    conn.execute("SELECT id FROM agents WHERE LOWER(email)=?", (em,)).fetchone()):
                return err("Cet email est déjà utilisé sur TOKTOW.")
            if conn.execute(
                "SELECT id FROM centres WHERE REPLACE(REPLACE(REPLACE(telephone,' ',''),'-',''),'.','')=?",
                (tel,)
            ).fetchone():
                return err("Ce numéro de téléphone est déjà associé à une demande.")

            conn.execute("""
                INSERT INTO centres
                    (nom_societe, pays, date_creation, adresse_rue, adresse_cp,
                     adresse_ville, region, num_tva, num_rc,
                     nom_responsable, prenom_responsable, email, telephone, message, activites)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                nom_societe.strip(), pays.strip(),
                date_creation.strip() or None, adresse_rue.strip() or None,
                adresse_cp.strip() or None, adresse_ville.strip() or None,
                region.strip() or None, num_tva.strip() or None,
                num_rc.strip() or None,
                nom_responsable.strip(), prenom_responsable.strip(),
                em, telephone.strip(), message.strip() or None,
                activites_str,
            ))

        try:
            with get_db_ctx() as conn:
                config = {r["cle"]: r["valeur"] for r in
                          conn.execute("SELECT cle, valeur FROM configuration").fetchall()}
            from routers.call1 import _send_email
            dest = config.get("email_notification_bc", "")
            if dest:
                cfg = dict(config)
                cfg["smtp_from"] = "commercial@hellostar.be"
                cfg["smtp_from_name"] = "TOKTOW Partenaires"
                msg_html = f"""
<div style="background:#0a3d2e;padding:22px 30px;text-align:center;border-radius:8px 8px 0 0;">
  <div style="color:#ffffff;font-family:Arial,sans-serif;font-size:24px;font-weight:900;letter-spacing:4px;">TOKTOW</div>
  <div style="color:#d4f5ec;font-family:Arial,sans-serif;font-size:12px;font-style:italic;margin-top:6px;">
    TOKTOW, la garantie d'un partenaire qui tient ses engagements
  </div>
</div>
<div style="background:#ffffff;padding:24px 30px;border:1px solid #e0e0e0;">
  <p style="margin:0 0 16px;font-size:15px;font-weight:800;color:#0d1a6e;">
    🔔 Nouvelle demande partenaire
  </p>
  <table style="width:100%;border-collapse:collapse;font-size:14px;">
    <tr><td style="padding:6px 0;color:#888;width:160px;">Société</td>
        <td style="padding:6px 0;font-weight:700;color:#222;">{nom_societe}</td></tr>
    <tr><td style="padding:6px 0;color:#888;">Pays</td>
        <td style="padding:6px 0;color:#222;">{pays}</td></tr>
    {'<tr><td style="padding:6px 0;color:#888;">Date création</td><td style="padding:6px 0;color:#222;">' + date_creation + '</td></tr>' if date_creation else ''}
    {'<tr><td style="padding:6px 0;color:#888;">Adresse</td><td style="padding:6px 0;color:#222;">' + adresse_rue + ', ' + adresse_cp + ' ' + adresse_ville + '</td></tr>' if adresse_rue else ''}
    {'<tr><td style="padding:6px 0;color:#888;">Région</td><td style="padding:6px 0;color:#222;">' + region + '</td></tr>' if region else ''}
    {'<tr><td style="padding:6px 0;color:#888;">TVA / Fiscal</td><td style="padding:6px 0;color:#222;">' + num_tva + '</td></tr>' if num_tva else ''}
    {'<tr><td style="padding:6px 0;color:#888;">RC / Registre</td><td style="padding:6px 0;color:#222;">' + num_rc + '</td></tr>' if num_rc else ''}
    <tr><td style="padding:6px 0;color:#888;">Responsable</td>
        <td style="padding:6px 0;color:#222;">{prenom_responsable} {nom_responsable}</td></tr>
    <tr><td style="padding:6px 0;color:#888;">Email</td>
        <td style="padding:6px 0;color:#0a3d2e;font-weight:700;">{email}</td></tr>
    <tr><td style="padding:6px 0;color:#888;">Téléphone</td>
        <td style="padding:6px 0;color:#222;">{telephone}</td></tr>
    {'<tr><td style="padding:6px 0;color:#888;vertical-align:top;">Message</td><td style="padding:6px 0;color:#555;line-height:1.5;">' + message + '</td></tr>' if message else ''}
    {'<tr><td style="padding:6px 0;color:#888;vertical-align:top;">Activités</td><td style="padding:6px 0;color:#0a3d2e;font-weight:700;">' + activites_str + '</td></tr>' if activites_str else ''}
  </table>
  <div style="margin-top:20px;text-align:center;">
    <a href="https://toktow.net/admin/centres"
       style="display:inline-block;padding:12px 28px;background:#0a3d2e;color:#ffffff;
              font-weight:800;font-size:14px;text-decoration:none;border-radius:8px;">
      Traiter la demande →
    </a>
  </div>
</div>
<div style="background:#0a3d2e;padding:12px 30px;text-align:center;border-radius:0 0 8px 8px;">
  <div style="color:#fff;font-size:11px;font-style:italic;">
    TOKTOW, la garantie d'un partenaire qui tient ses engagements
  </div>
</div>
"""
                _send_toktow_email(cfg, dest,
                    f"Nouvelle demande partenaire TOKTOW — {nom_societe}",
                    msg_html)
        except Exception:
            pass

        return templates.TemplateResponse("rejoindre.html", {
            "request": request, "success": True,
        })
    except Exception:
        return err("Erreur lors de l'enregistrement. Veuillez réessayer.")


# ─── Agenda Partenaire ───

@router.get("/partenaire/agenda", response_class=HTMLResponse)
async def partenaire_agenda(
    request: Request,
    date: str = Query(None),
    centre_filtre: str = Query(None),
    agent=Depends(require_role("partenaire", "admin", "superviseur")),
):
    _expire_reservations()
    centre_filtre = int(centre_filtre) if centre_filtre else None

    is_readonly = agent["role"] in ("admin", "superviseur")

    try:
        target = date_cls.fromisoformat(date) if date else date_cls.today()
    except (ValueError, TypeError):
        target = date_cls.today()

    monday = target - timedelta(days=target.weekday())
    week_dates = [monday + timedelta(days=i) for i in range(7)]

    centre_id = agent.get("centre_id")

    with get_db_ctx() as conn:
        rdvs_internes = conn.execute("""
            SELECT date_rdv, heure_rdv FROM rdv
            WHERE date_rdv BETWEEN ? AND ?
        """, (week_dates[0].isoformat(), week_dates[6].isoformat())).fetchall()

        if is_readonly:
            q = """
                SELECT rp.date_rdv, rp.heure_rdv, rp.statut, rp.centre_id,
                       rp.id as rdv_id, rp.nom_contact, rp.prenom_contact,
                       rp.nom_societe_prospect, rp.reserve_at, rp.expire_at, rp.filler_for,
                       COALESCE(NULLIF(c.nom_societe,""), c.prenom_responsable || " " || c.nom_responsable) as centre_nom,
                       a.prenom || ' ' || a.nom as agent_ta
                FROM rdv_partenaires rp
                LEFT JOIN centres c ON c.id = rp.centre_id
                LEFT JOIN agents a ON a.id = rp.reserve_par_id
                WHERE rp.date_rdv BETWEEN ? AND ?
                  AND rp.statut='valide'
            """
            params = [week_dates[0].isoformat(), week_dates[6].isoformat()]
            if centre_filtre:
                q += " AND rp.centre_id=?"
                params.append(centre_filtre)
            rdvs_part = conn.execute(q, params).fetchall()
            centres_list = [dict(c) for c in conn.execute(
                "SELECT id, COALESCE(NULLIF(nom_societe,''), prenom_responsable || ' ' || nom_responsable) as nom_societe FROM centres WHERE statut='actif' ORDER BY nom_societe"
            ).fetchall()]
        else:
            rdvs_part = conn.execute("""
                SELECT date_rdv, heure_rdv, statut, centre_id,
                       id as rdv_id, nom_contact, prenom_contact,
                       nom_societe_prospect, reserve_at, expire_at, filler_for
                FROM rdv_partenaires
                WHERE date_rdv BETWEEN ? AND ?
                  AND statut NOT IN ('expire','annule')
            """, (week_dates[0].isoformat(), week_dates[6].isoformat())).fetchall()
            centres_list = []

    pris_set = set()
    for r in rdvs_internes:
        pris_set.add(f"{r['date_rdv']}|{r['heure_rdv']}")

    mon_rdv_map = {}
    mon_filler_map = {}
    admin_rdv_map = {}
    for r in rdvs_part:
        key = f"{r['date_rdv']}|{r['heure_rdv']}"
        pris_set.add(key)
        if is_readonly:
            admin_rdv_map[key] = dict(r)
        else:
            if r["centre_id"] == centre_id:
                if r["filler_for"]:
                    mon_filler_map[key] = {"parent_id": r["filler_for"], "statut": r["statut"]}
                else:
                    mon_rdv_map[key] = dict(r)

    now_iso = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    grid = {}
    for d in week_dates:
        ds = d.isoformat()
        grid[ds] = {}
        for h in HEURES_AGENDA:
            key = f"{ds}|{h}"
            mon_rdv = mon_rdv_map.get(key)
            mon_filler = mon_filler_map.get(key)
            pris = key in pris_set
            grid[ds][h] = {
                "libre": not pris,
                "mon_rdv": mon_rdv,
                "mon_filler": mon_filler,
                "pris_autre": pris and not mon_rdv and not mon_filler,
                "admin_rdv": admin_rdv_map.get(key),
            }

    return templates.TemplateResponse("partenaire_agenda.html", {
        "request": request,
        "agent": agent,
        "week_dates": [d.isoformat() for d in week_dates],
        "jours": JOURS_FR,
        "heures": HEURES_AGENDA,
        "grid": grid,
        "semaine_debut": week_dates[0].isoformat(),
        "semaine_fin": week_dates[4].isoformat(),
        "prev_date": (monday - timedelta(days=7)).isoformat(),
        "next_date": (monday + timedelta(days=7)).isoformat(),
        "today_iso": date_cls.today().isoformat(),
        "now_iso": now_iso,
        "centre_id": centre_id,
        "is_readonly": is_readonly,
        "centres_list": centres_list,
        "centre_filtre": centre_filtre,
    })


@router.post("/partenaire/reserver")
async def partenaire_reserver(
    request: Request,
    date_rdv: str = Form(...),
    heure_rdv: str = Form(...),
    agent=Depends(_require_partenaire),
):
    centre_id = agent.get("centre_id")
    if not centre_id:
        return JSONResponse({"ok": False, "msg": "Compte non lié à un centre."})

    reserve_at = datetime.now()
    expire_at = reserve_at + timedelta(minutes=15)

    # Créneaux suivants (RDV = 1h = 3 x 30min)
    idx = HEURES_AGENDA.index(heure_rdv) if heure_rdv in HEURES_AGENDA else -1
    heure_rdv2 = HEURES_AGENDA[idx + 1] if idx >= 0 and idx + 1 < len(HEURES_AGENDA) else None
    heure_rdv3 = HEURES_AGENDA[idx + 2] if idx >= 0 and idx + 2 < len(HEURES_AGENDA) else None

    with get_db_ctx() as conn:
        # Anti-sabotage : 1 réservation active par agent max
        nb_actif = conn.execute(
            """SELECT COUNT(*) FROM rdv_partenaires
               WHERE reserve_par_id=? AND statut='reserve' AND filler_for IS NULL""",
            (agent["id"],)
        ).fetchone()[0]
        if nb_actif >= 2:
            return JSONResponse({"ok": False, "msg": "Vous avez déjà un créneau en cours de réservation. Libérez-le ou attendez son expiration avant d'en réserver un autre."})

        # Vérifier si le créneau principal est libre
        pris_interne = conn.execute(
            "SELECT id FROM rdv WHERE date_rdv=? AND heure_rdv=?",
            (date_rdv, heure_rdv)
        ).fetchone()
        pris_part = conn.execute("""
            SELECT id FROM rdv_partenaires
            WHERE date_rdv=? AND heure_rdv=?
              AND statut NOT IN ('expire','annule')
        """, (date_rdv, heure_rdv)).fetchone()

        if pris_interne or pris_part:
            return JSONResponse({"ok": False, "msg": "Ce créneau vient d'être pris. Choisissez-en un autre."})

        # Vérifier les 2ème et 3ème créneaux (RDV = 1h)
        if not heure_rdv2 or not heure_rdv3:
            return JSONResponse({"ok": False, "msg": "Ce créneau est trop tard dans la journée, impossible de réserver 1h."})
        for h_check in [heure_rdv2, heure_rdv3]:
            if conn.execute("SELECT id FROM rdv WHERE date_rdv=? AND heure_rdv=?", (date_rdv, h_check)).fetchone() or \
               conn.execute("SELECT id FROM rdv_partenaires WHERE date_rdv=? AND heure_rdv=? AND statut NOT IN ('expire','annule')", (date_rdv, h_check)).fetchone():
                return JSONResponse({"ok": False, "msg": f"Le créneau {heure_rdv} est libre mais {h_check} est déjà pris. Choisissez un autre horaire."})

        # Choisir le commercial avec le moins de RDV cette semaine
        commercial = conn.execute("""
            SELECT a.id FROM agents a
            LEFT JOIN rdv r ON r.commercial_id = a.id
                AND r.date_rdv BETWEEN DATE(?) AND DATE(?, '+6 days')
            WHERE a.role IN ('commercial','admin') AND a.actif=1
            GROUP BY a.id ORDER BY COUNT(r.id) ASC LIMIT 1
        """, (date_rdv, date_rdv)).fetchone()
        commercial_id = commercial["id"] if commercial else None

        conn.execute("""
            INSERT INTO rdv_partenaires
                (centre_id, reserve_par_id, commercial_id, date_rdv, heure_rdv,
                 statut, reserve_at, expire_at)
            VALUES (?,?,?,?,?,'reserve',?,?)
        """, (
            centre_id, agent["id"], commercial_id,
            date_rdv, heure_rdv,
            reserve_at.strftime('%Y-%m-%d %H:%M:%S'), expire_at.strftime('%Y-%m-%d %H:%M:%S')
        ))
        rdv_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        # Bloquer les 2ème et 3ème créneaux (fillers)
        for h_filler in [heure_rdv2, heure_rdv3]:
            conn.execute("""
                INSERT INTO rdv_partenaires
                    (centre_id, reserve_par_id, commercial_id, date_rdv, heure_rdv,
                     statut, reserve_at, expire_at, filler_for)
                VALUES (?,?,?,?,?,'reserve',?,?,?)
            """, (
                centre_id, agent["id"], commercial_id,
                date_rdv, h_filler,
                reserve_at.strftime('%Y-%m-%d %H:%M:%S'), expire_at.strftime('%Y-%m-%d %H:%M:%S'), rdv_id
            ))

    log_action(agent["id"], "rdv_partenaire_reserve", get_ip(request),
               details=f"centre={centre_id} {date_rdv} {heure_rdv}")
    return JSONResponse({
        "ok": True,
        "rdv_id": rdv_id,
        "expire_at": expire_at.strftime('%Y-%m-%d %H:%M:%S'),
        "redirect": f"/partenaire/mes-rdv?rdv_id={rdv_id}"
    })


# ─── Mes RDV + Validation ───

@router.get("/partenaire/mes-rdv", response_class=HTMLResponse)
async def partenaire_mes_rdv(
    request: Request,
    rdv_id: int = Query(None),
    agent=Depends(_require_partenaire),
):
    _expire_reservations()
    centre_id = agent.get("centre_id")

    with get_db_ctx() as conn:
        rdvs = conn.execute("""
            SELECT r.*, c.prenom || ' ' || c.nom as commercial_nom
            FROM rdv_partenaires r
            LEFT JOIN agents c ON c.id = r.commercial_id
            WHERE r.centre_id=? AND r.statut NOT IN ('expire','annule') AND r.filler_for IS NULL
            ORDER BY r.date_rdv ASC, r.heure_rdv ASC
        """, (centre_id,)).fetchall()

        selected = None
        if rdv_id:
            selected = conn.execute(
                "SELECT * FROM rdv_partenaires WHERE id=? AND centre_id=?",
                (rdv_id, centre_id)
            ).fetchone()
            if selected:
                selected = dict(selected)

    return templates.TemplateResponse("partenaire_rdv.html", {
        "request": request,
        "agent": agent,
        "rdvs": [dict(r) for r in rdvs],
        "selected": selected,
        "rdv_id": rdv_id,
        "today_iso": date_cls.today().isoformat(),
        "now_iso": datetime.now().isoformat(),
    })


@router.post("/partenaire/liberer")
async def partenaire_liberer(
    request: Request,
    rdv_id: int = Form(...),
    agent=Depends(_require_partenaire),
):
    centre_id = agent.get("centre_id")
    with get_db_ctx() as conn:
        rdv = conn.execute(
            """SELECT id FROM rdv_partenaires
               WHERE id=? AND centre_id=? AND statut='reserve' AND filler_for IS NULL""",
            (rdv_id, centre_id)
        ).fetchone()
        if not rdv:
            return JSONResponse({"ok": False, "msg": "Créneau introuvable ou déjà libéré."})
        conn.execute(
            """UPDATE rdv_partenaires SET statut='annule'
               WHERE id=? OR filler_for=?""",
            (rdv_id, rdv_id)
        )
    log_action(agent["id"], "rdv_partenaire_libere", get_ip(request),
               details=f"rdv_id={rdv_id}")
    return JSONResponse({"ok": True})


@router.post("/partenaire/sauvegarder-formulaire")
async def sauvegarder_formulaire(
    request: Request,
    rdv_id: int = Form(...),
    nom_contact: str = Form(""),
    prenom_contact: str = Form(""),
    nom_societe_prospect: str = Form(""),
    tel_fixe: str = Form(""),
    tel_portable: str = Form(""),
    email_prospect: str = Form(""),
    commentaire: str = Form(""),
    adresse: str = Form(""),
    code_postal: str = Form(""),
    localite: str = Form(""),
    secteur_activite: str = Form(""),
    site_web: str = Form(""),
    nombre_commerciaux: str = Form(""),
    agent=Depends(_require_partenaire),
):
    centre_id = agent.get("centre_id")

    # Validation champs obligatoires
    required = {
        "Prénom": prenom_contact, "Nom": nom_contact, "Société": nom_societe_prospect,
        "Tél fixe": tel_fixe, "Portable": tel_portable, "Email": email_prospect,
        "Secteur d'activité": secteur_activite, "Adresse": adresse,
        "Code postal": code_postal, "Localité": localite,
        "Nombre de commerciaux": nombre_commerciaux,
    }
    for label, val in required.items():
        if not val.strip():
            return JSONResponse({"ok": False, "msg": f"Le champ « {label} » est obligatoire."})

    nb_com = int(nombre_commerciaux.strip()) if nombre_commerciaux.strip().isdigit() else None

    with get_db_ctx() as conn:
        rdv = conn.execute(
            "SELECT * FROM rdv_partenaires WHERE id=? AND centre_id=? AND statut='reserve'",
            (rdv_id, centre_id)
        ).fetchone()
        if not rdv:
            return JSONResponse({"ok": False, "msg": "RDV introuvable ou déjà expiré."})

        conn.execute("""
            UPDATE rdv_partenaires SET
                nom_contact=?, prenom_contact=?, nom_societe_prospect=?,
                tel_fixe=?, tel_portable=?, email_prospect=?, commentaire=?,
                adresse=?, code_postal=?, localite=?, secteur_activite=?, site_web=?,
                nombre_commerciaux=?
            WHERE id=?
        """, (
            nom_contact.strip() or None, prenom_contact.strip() or None,
            nom_societe_prospect.strip() or None,
            tel_fixe.strip() or None, tel_portable.strip() or None,
            email_prospect.strip().lower() or None,
            commentaire.strip() or None,
            adresse.strip() or None, code_postal.strip() or None,
            localite.strip() or None, secteur_activite.strip() or None,
            site_web.strip() or None,
            nb_com,
            rdv_id
        ))
    return JSONResponse({"ok": True})


@router.post("/partenaire/upload-enregistrement")
async def upload_enregistrement(
    request: Request,
    rdv_id: int = Form(...),
    fichier: UploadFile = File(...),
    agent=Depends(_require_partenaire),
):
    centre_id = agent.get("centre_id")
    with get_db_ctx() as conn:
        rdv = conn.execute(
            "SELECT * FROM rdv_partenaires WHERE id=? AND centre_id=? AND statut='confirme'",
            (rdv_id, centre_id)
        ).fetchone()
        if not rdv:
            return JSONResponse({"ok": False, "msg": "RDV introuvable ou confirmation email manquante avant upload."})

    # Vérifier extension
    ext = os.path.splitext(fichier.filename or "")[1].lower()
    if ext not in (".mp3", ".m4a", ".wav", ".ogg", ".aac"):
        return JSONResponse({"ok": False, "msg": "Format non supporté. Utilisez MP3, M4A, WAV ou OGG."})

    # Vérifier taille max 15 Mo
    content = await fichier.read()
    if len(content) > 15 * 1024 * 1024:
        return JSONResponse({"ok": False, "msg": "Fichier trop volumineux (max 15 Mo)."})

    # Sauvegarder
    filename = f"centre{centre_id}_rdv{rdv_id}_{int(datetime.now().timestamp())}{ext}"
    filepath = os.path.join(UPLOAD_DIR, filename)
    with open(filepath, "wb") as f:
        f.write(content)

    with get_db_ctx() as conn:
        # Supprimer ancien fichier si existe
        old = conn.execute(
            "SELECT enregistrement_path FROM rdv_partenaires WHERE id=?", (rdv_id,)
        ).fetchone()
        if old and old["enregistrement_path"]:
            try:
                os.remove(os.path.join(UPLOAD_DIR, old["enregistrement_path"]))
            except Exception:
                pass
        conn.execute("""
            UPDATE rdv_partenaires
            SET enregistrement_path=?, statut='valide',
                valide_at=CURRENT_TIMESTAMP, valide_par_id=?
            WHERE id=?
        """, (filename, agent["id"], rdv_id))
        conn.execute(
            "UPDATE rdv_partenaires SET statut='valide', valide_at=CURRENT_TIMESTAMP WHERE filler_for=?",
            (rdv_id,)
        )

    log_action(agent["id"], "enregistrement_upload", get_ip(request),
               details=f"rdv_id={rdv_id}")
    return JSONResponse({"ok": True, "filename": filename})




# ─── Templates email confirmation par secteur ───

_PACK_BLOCK = """<div style="background:#f0f4ff;border-left:4px solid #0d1a6e;border-radius:4px;padding:16px 20px;margin:0 0 20px;">
  <p style="margin:0 0 10px;color:#0d1a6e;font-size:13px;font-weight:800;letter-spacing:1px;text-transform:uppercase;">
    Les 6 éléments de votre pack HelloVecard
  </p>
  <table style="width:100%;border-collapse:collapse;">
    <tr>
      <td style="width:50%;vertical-align:top;padding:4px 8px 4px 0;">
        <p style="margin:0 0 6px;color:#333;font-size:13px;line-height:1.5;"><span style="color:#f5a623;font-weight:800;">1.</span> Votre carte de visite digitale</p>
        <p style="margin:0 0 6px;color:#333;font-size:13px;line-height:1.5;"><span style="color:#f5a623;font-weight:800;">2.</span> Les icônes d'accès</p>
        <p style="margin:0;color:#333;font-size:13px;line-height:1.5;"><span style="color:#f5a623;font-weight:800;">3.</span> Vos réseaux sociaux &amp; le partage HelloVecard</p>
      </td>
      <td style="width:50%;vertical-align:top;padding:4px 0 4px 8px;border-left:1px solid #c8d4f0;">
        <p style="margin:0 0 6px;color:#333;font-size:13px;line-height:1.5;"><span style="color:#f5a623;font-weight:800;">4.</span> Trois types de cartes NFC</p>
        <p style="margin:0 0 6px;color:#333;font-size:13px;line-height:1.5;"><span style="color:#f5a623;font-weight:800;">5.</span> Profil indexé dans la recherche Google</p>
        <p style="margin:0;color:#333;font-size:13px;line-height:1.5;"><span style="color:#f5a623;font-weight:800;">6.</span> Badge Google dynamique 5 étoiles ⭐</p>
      </td>
    </tr>
  </table>
  <p style="margin:12px 0 0;color:#555;font-size:12px;font-style:italic;">
    Notre commercial vous présentera l'ensemble de ces éléments lors de votre rendez-vous.
  </p>
</div>"""

def _email_automobile(salutation, commercial_nom, date_fr, heure):
    body = f"""
<p style="margin:0 0 10px;color:#333;font-size:14px;line-height:1.6;">{salutation}</p>
<p style="margin:0 0 10px;color:#333;font-size:14px;line-height:1.6;">
  Je vous remercie pour votre accueil et vous confirme votre rendez-vous avec <strong>{commercial_nom}</strong>.
</p>
<p style="margin:0 0 24px;color:#333;font-size:15px;font-weight:700;">&#128197; Le {date_fr} à {heure}</p>
<table style="width:100%;border-collapse:collapse;margin:0 0 20px;">
  <tr>
    <td style="width:50%;vertical-align:top;padding:12px 10px 12px 0;border-right:1px solid #e0e0e0;">
      <p style="margin:0 0 10px;font-size:13px;font-weight:800;color:#0d1a6e;text-transform:uppercase;letter-spacing:1px;">Plateformes spécialisées</p>
      <p style="margin:0 0 6px;font-size:13px;color:#333;">&#9989; Indispensables</p>
      <p style="margin:0 0 6px;font-size:13px;color:#333;">&#9989; Rentables</p>
      <p style="margin:0 0 6px;font-size:13px;color:#333;">&#10060; Ultra chères</p>
      <p style="margin:0 0 6px;font-size:13px;color:#333;">&#10060; Vos concurrents sont juste à côté</p>
      <p style="margin:0;font-size:13px;color:#333;">&#10060; Solution : aucune</p>
    </td>
    <td style="width:50%;vertical-align:top;padding:12px 0 12px 14px;">
      <p style="margin:0 0 10px;font-size:13px;font-weight:800;color:#0d1a6e;text-transform:uppercase;letter-spacing:1px;">Les autres réseaux de visibilité</p>
      <p style="margin:0 0 6px;font-size:13px;color:#333;">&#9989; Indispensables</p>
      <p style="margin:0 0 6px;font-size:13px;color:#333;">&#9989; Ultra rentables</p>
      <p style="margin:0 0 6px;font-size:13px;color:#333;">&#9989; Gratuits</p>
      <p style="margin:0 0 6px;font-size:13px;color:#333;">&#10060; Ultra difficiles à exploiter</p>
      <p style="margin:0;font-size:13px;color:#333;">&#9989; Solution : <strong>HelloVecard</strong></p>
    </td>
  </tr>
</table>
{_PACK_BLOCK}
<p style="margin:0;color:#333;font-size:14px;line-height:1.6;">Cordialement,<br>L'équipe HelloVecard</p>"""
    slogan = "montrer vos véhicules à des acheteurs qui ne les voient pas encore aujourd'hui, sans concurrence directe et gratuitement."
    subject = "Votre RDV avec John de HelloVecard — ✅ Nouveaux acheteurs ✅ Sans concurrence ✅ Gratuit"
    return body, slogan, subject


def _email_defaut(salutation, commercial_nom, date_fr, heure):
    body = f"""
<p style="margin:0 0 10px;color:#333;font-size:14px;line-height:1.6;">{salutation}</p>
<p style="margin:0 0 10px;color:#333;font-size:14px;line-height:1.6;">
  Je vous remercie pour votre accueil et vous confirme votre rendez-vous avec <strong>{commercial_nom}</strong>.
</p>
<p style="margin:0 0 24px;color:#333;font-size:15px;font-weight:700;">&#128197; Le {date_fr} à {heure}</p>
{_PACK_BLOCK}
<p style="margin:0;color:#333;font-size:14px;line-height:1.6;">Cordialement,<br>L'équipe HelloVecard</p>"""
    slogan = "Votre première bonne impression qui ne s'efface jamais."
    subject = f"Confirmation de votre RDV — {commercial_nom}"
    return body, slogan, subject


def _build_email_body(secteur, salutation, commercial_nom, date_fr, heure):
    if secteur == "Automobile":
        return _email_automobile(salutation, commercial_nom, date_fr, heure)
    return _email_defaut(salutation, commercial_nom, date_fr, heure)


@router.post("/partenaire/envoyer-confirmation")
async def envoyer_confirmation(
    request: Request,
    rdv_id: int = Form(...),
    agent=Depends(_require_partenaire),
):
    centre_id = agent.get("centre_id")
    with get_db_ctx() as conn:
        rdv = conn.execute("""
            SELECT r.*, c.prenom || ' ' || c.nom as commercial_nom,
                   ct.nom_societe as centre_nom
            FROM rdv_partenaires r
            LEFT JOIN agents c ON c.id = r.commercial_id
            LEFT JOIN centres ct ON ct.id = r.centre_id
            WHERE r.id=? AND r.centre_id=?
        """, (rdv_id, centre_id)).fetchone()
        if not rdv:
            return JSONResponse({"ok": False, "msg": "RDV introuvable."})
        if not rdv["email_prospect"]:
            return JSONResponse({"ok": False, "msg": "Email prospect manquant."})

        config = {r["cle"]: r["valeur"] for r in
                  conn.execute("SELECT cle, valeur FROM configuration").fetchall()}

    try:
        d = datetime.strptime(rdv["date_rdv"], "%Y-%m-%d")
        date_fr = d.strftime("%d/%m/%Y")
    except Exception:
        date_fr = rdv["date_rdv"]

    prenom = (rdv["prenom_contact"] or "").strip()
    salutation = f"Bonjour {prenom}," if prenom else "Bonjour,"
    commercial_nom = rdv["commercial_nom"] or "notre équipe"
    heure = rdv["heure_rdv"]

    body_html, slogan_rdv, subject_rdv = _build_email_body(rdv["secteur_activite"] or "", salutation, commercial_nom, date_fr, heure)


    try:
        from routers.call1 import _send_email
        _send_email(config, rdv["email_prospect"],
                    subject_rdv,
                    body_html, slogan=slogan_rdv)

        with get_db_ctx() as conn:
            conn.execute("""
                UPDATE rdv_partenaires
                SET confirmation_envoyee_at=CURRENT_TIMESTAMP, statut='confirme'
                WHERE id=?
            """, (rdv_id,))
            conn.execute(
                "UPDATE rdv_partenaires SET statut='confirme' WHERE filler_for=?",
                (rdv_id,)
            )

        log_action(agent["id"], "rdv_partenaire_confirme", get_ip(request),
                   details=f"rdv_id={rdv_id}")
        return JSONResponse({"ok": True, "msg": "Confirmation envoyée ✓ — En attente de l'enregistrement audio"})
    except Exception as e:
        return JSONResponse({"ok": False, "msg": str(e)})


# ─── Gestion équipe (superviseur seulement) ───

@router.get("/partenaire/equipe", response_class=HTMLResponse)
async def partenaire_equipe(
    request: Request,
    agent=Depends(_require_partenaire),
):
    if not agent.get("est_superviseur"):
        return RedirectResponse(url="/partenaire/agenda", status_code=303)

    centre_id = agent.get("centre_id")
    with get_db_ctx() as conn:
        membres = conn.execute("""
            SELECT id, nom, prenom, email, actif, est_superviseur, created_at
            FROM agents
            WHERE centre_id=? AND role='partenaire'
            ORDER BY est_superviseur DESC, nom ASC
        """, (centre_id,)).fetchall()
        centre = conn.execute(
            "SELECT * FROM centres WHERE id=?", (centre_id,)
        ).fetchone()

    return templates.TemplateResponse("partenaire_equipe.html", {
        "request": request,
        "agent": agent,
        "membres": [dict(m) for m in membres],
        "centre": dict(centre) if centre else {},
    })


@router.post("/partenaire/equipe/ajouter")
async def equipe_ajouter(
    request: Request,
    prenom: str = Form(""),
    mot_de_passe: str = Form(...),
    agent=Depends(_require_partenaire),
):
    if not agent.get("est_superviseur"):
        return JSONResponse({"ok": False, "msg": "Accès refusé."})

    centre_id = agent.get("centre_id")
    with get_db_ctx() as conn:
        centre = conn.execute("SELECT email FROM centres WHERE id=?", (centre_id,)).fetchone()
        if not centre:
            return JSONResponse({"ok": False, "msg": "Centre introuvable."})
        login_email = centre["email"]
        conn.execute("""
            INSERT INTO agents (nom, prenom, email, mot_de_passe, role, centre_id, est_superviseur, actif)
            VALUES ('Agent',?,?,?,'partenaire',?,0,1)
        """, (prenom.strip() or 'TA', login_email, hash_password(mot_de_passe), centre_id))

    return JSONResponse({"ok": True, "login": login_email})


@router.post("/partenaire/equipe/toggle")
async def equipe_toggle(
    request: Request,
    membre_id: int = Form(...),
    agent=Depends(_require_partenaire),
):
    if not agent.get("est_superviseur"):
        return JSONResponse({"ok": False, "msg": "Accès refusé."})

    centre_id = agent.get("centre_id")
    with get_db_ctx() as conn:
        m = conn.execute(
            "SELECT * FROM agents WHERE id=? AND centre_id=? AND est_superviseur=0",
            (membre_id, centre_id)
        ).fetchone()
        if not m:
            return JSONResponse({"ok": False, "msg": "Membre introuvable."})
        conn.execute(
            "UPDATE agents SET actif=CASE WHEN actif=1 THEN 0 ELSE 1 END WHERE id=?",
            (membre_id,)
        )
        nouveau = conn.execute("SELECT actif FROM agents WHERE id=?", (membre_id,)).fetchone()
    return JSONResponse({"ok": True, "actif": nouveau["actif"]})


# ─── Admin — Gestion des centres partenaires ───



@router.get("/admin/rdv-partenaires")
async def admin_rdv_liste(
    request: Request,
    centre_id: int = Query(...),
    agent=Depends(require_role("admin", "superviseur")),
):
    with get_db_ctx() as conn:
        rdvs = conn.execute("""
            SELECT id, date_rdv, heure_rdv, nom_contact, prenom_contact,
                   nom_societe_prospect, statut, resultat
            FROM rdv_partenaires
            WHERE centre_id=? AND filler_for IS NULL
              AND statut NOT IN ('expire','annule')
            ORDER BY date_rdv DESC, heure_rdv DESC
        """, (centre_id,)).fetchall()
    return JSONResponse({"rdvs": [dict(r) for r in rdvs]})


@router.post("/admin/rdv-partenaires/resultat")
async def admin_set_resultat(
    request: Request,
    rdv_id: int = Form(...),
    resultat: str = Form(...),
    agent=Depends(require_role("admin")),
):
    if resultat not in ("refus", "vendu", "paye"):
        return JSONResponse({"ok": False, "msg": "Valeur invalide."})
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_db_ctx() as conn:
        rdv = conn.execute(
            "SELECT date_rdv FROM rdv_partenaires WHERE id=?", (rdv_id,)
        ).fetchone()
        if resultat == "refus":
            date_fact = _calc_date_facturation(rdv["date_rdv"], now_str) if rdv else None
            conn.execute(
                """UPDATE rdv_partenaires
                   SET resultat='refus', resultat_at=?, date_facturation=?, vente_ok=0
                   WHERE id=?""",
                (now_str, date_fact, rdv_id)
            )
        elif resultat == "vendu":
            date_fact = _calc_date_facturation(rdv["date_rdv"], now_str) if rdv else None
            conn.execute(
                """UPDATE rdv_partenaires
                   SET resultat='vendu', vente_ok=1, resultat_at=?, date_facturation=?
                   WHERE id=?""",
                (now_str, date_fact, rdv_id)
            )
        elif resultat == "paye":
            conn.execute("UPDATE rdv_partenaires SET resultat='paye' WHERE id=?", (rdv_id,))
    return JSONResponse({"ok": True})


@router.get("/admin/centres/pending-count")
async def pending_count(agent=Depends(require_role("admin", "superviseur"))):
    with get_db_ctx() as conn:
        n = conn.execute(
            "SELECT COUNT(*) FROM centres WHERE statut='en_attente'"
        ).fetchone()[0]
    return JSONResponse({"count": n})

@router.get("/admin/centres", response_class=HTMLResponse)
async def admin_centres(request: Request, agent=Depends(require_role("admin", "superviseur"))):
    with get_db_ctx() as conn:
        demandes = conn.execute("""
            SELECT c.*, a.prenom || ' ' || a.nom as validateur_nom
            FROM centres c
            LEFT JOIN agents a ON a.id = c.valide_par
            ORDER BY
                CASE c.statut
                    WHEN 'en_attente' THEN 0 WHEN 'actif' THEN 1
                    WHEN 'suspendu'   THEN 2 ELSE 3
                END, c.date_demande DESC
        """).fetchall()
    return templates.TemplateResponse("admin_centres.html", {
        "request": request, "agent": agent,
        "demandes": [dict(d) for d in demandes],
    })


@router.post("/admin/centres/valider")
async def valider_centre(
    request: Request,
    centre_id: int = Form(...),
    notes_admin: str = Form(""),
    agent=Depends(require_role("admin", "superviseur")),
):
    with get_db_ctx() as conn:
        centre = conn.execute("SELECT * FROM centres WHERE id=?", (centre_id,)).fetchone()
        if not centre:
            return JSONResponse({"ok": False, "msg": "Centre introuvable"})
        conn.execute("""
            UPDATE centres SET statut='actif', date_validation=CURRENT_TIMESTAMP,
                valide_par=?, notes_admin=? WHERE id=?
        """, (agent["id"], notes_admin.strip() or None, centre_id))
        em = centre["email"].strip().lower()
        compte_existant = conn.execute(
            "SELECT id FROM agents WHERE centre_id=? AND role='partenaire'", (centre_id,)
        ).fetchone()
        if not compte_existant:
            alphanum = string.ascii_letters + string.digits
            mot_de_passe = ''.join(secrets.choice(alphanum) for _ in range(10))
            conn.execute("""
                INSERT INTO agents (nom, prenom, email, mot_de_passe, role, centre_id, est_superviseur, actif)
                VALUES (?,?,?,?,'partenaire',?,1,1)
            """, (
                centre["nom_responsable"], centre["prenom_responsable"],
                em, hash_password(mot_de_passe), centre_id
            ))
        else:
            mot_de_passe = None

    log_action(agent["id"], "centre_valide", get_ip(request), details=f"centre_id={centre_id}")

    if mot_de_passe:
        try:
            with get_db_ctx() as conn:
                config = {r["cle"]: r["valeur"] for r in
                          conn.execute("SELECT cle, valeur FROM configuration").fetchall()}
            cfg = dict(config)
            cfg["smtp_from"] = "commercial@hellostar.be"
            cfg["smtp_from_name"] = "TOKTOW Partenaires"
            prenom = centre["prenom_responsable"]
            nom_societe = centre["nom_societe"]
            html_body = _bienvenue_html(prenom, nom_societe, em, mot_de_passe)
            _send_toktow_email(cfg, em,
                f"Bienvenue sur TOKTOW — Vos identifiants partenaire",
                html_body)
        except Exception:
            pass

    return JSONResponse({"ok": True, "email": em if mot_de_passe else None, "mdp": mot_de_passe})


@router.post("/admin/centres/refuser")
async def refuser_centre(
    request: Request,
    centre_id: int = Form(...),
    notes_admin: str = Form(""),
    agent=Depends(require_role("admin", "superviseur")),
):
    with get_db_ctx() as conn:
        conn.execute("""
            UPDATE centres SET statut='refuse', date_validation=CURRENT_TIMESTAMP,
                valide_par=?, notes_admin=? WHERE id=?
        """, (agent["id"], notes_admin.strip() or None, centre_id))
    return JSONResponse({"ok": True})


@router.post("/admin/centres/suspendre")
async def suspendre_centre(
    request: Request, centre_id: int = Form(...),
    agent=Depends(require_role("admin", "superviseur")),
):
    with get_db_ctx() as conn:
        conn.execute("UPDATE centres SET statut='suspendu' WHERE id=?", (centre_id,))
    return JSONResponse({"ok": True})


@router.post("/admin/centres/reactiver")
async def reactiver_centre(
    request: Request, centre_id: int = Form(...),
    agent=Depends(require_role("admin", "superviseur")),
):
    with get_db_ctx() as conn:
        conn.execute("UPDATE centres SET statut='actif' WHERE id=?", (centre_id,))
    return JSONResponse({"ok": True})


# ─── Admin — Créer compte superviseur pour un centre ───

@router.post("/admin/centres/creer-compte")
async def creer_compte_superviseur(
    request: Request,
    centre_id: int = Form(...),
    email: str = Form(...),
    mot_de_passe: str = Form(...),
    agent=Depends(require_role("admin", "superviseur")),
):
    em = email.strip().lower()
    with get_db_ctx() as conn:
        centre = conn.execute("SELECT * FROM centres WHERE id=?", (centre_id,)).fetchone()
        if not centre:
            return JSONResponse({"ok": False, "msg": "Centre introuvable"})
        if conn.execute("SELECT id FROM agents WHERE LOWER(email)=?", (em,)).fetchone():
            return JSONResponse({"ok": False, "msg": "Email déjà utilisé"})

        conn.execute("""
            INSERT INTO agents (nom, prenom, email, mot_de_passe, role, centre_id, est_superviseur, actif)
            VALUES (?,?,?,?,'partenaire',?,1,1)
        """, (
            centre["nom_responsable"], centre["prenom_responsable"],
            em, hash_password(mot_de_passe), centre_id
        ))

    # Email de bienvenue au centre partenaire
    try:
        with get_db_ctx() as conn:
            config = {r["cle"]: r["valeur"] for r in
                      conn.execute("SELECT cle, valeur FROM configuration").fetchall()}
        from routers.call1 import _send_email
        cfg = dict(config)
        cfg["smtp_from"] = "commercial@hellostar.be"
        cfg["smtp_from_name"] = "TOKTOW Partenaires"

        prenom = centre["prenom_responsable"]
        nom_societe = centre["nom_societe"]

        html_body = _bienvenue_html(prenom, nom_societe, em, mot_de_passe)
        _send_toktow_email(cfg, em,
            f"Bienvenue sur TOKTOW — Vos identifiants partenaire",
            html_body)
    except Exception:
        pass

    log_action(agent["id"], "compte_superviseur_cree", get_ip(request),
               details=f"centre_id={centre_id} email={em}")
    return JSONResponse({"ok": True})

# ─── Admin — Suivi paiements partenaires ───

@router.get("/admin/suivi-partenaires", response_class=HTMLResponse)
async def admin_suivi_partenaires(
    request: Request,
    centre_id: int = Query(None),
    agent=Depends(require_role("admin", "superviseur")),
):
    with get_db_ctx() as conn:
        centres = conn.execute(
            "SELECT id, nom_societe FROM centres WHERE statut IN ('actif','suspendu') ORDER BY nom_societe"
        ).fetchall()

        query = """
            SELECT r.id, r.date_rdv, r.heure_rdv, r.statut, r.resultat,
                   r.nom_contact, r.prenom_contact, r.nom_societe_prospect,
                   r.enregistrement_path, r.confirmation_envoyee_at,
                   r.valide_at, r.centre_id,
                   r.vente_ok, r.resultat_at, r.date_facturation,
                   c.nom_societe  AS centre_nom,
                   a.prenom || ' ' || a.nom AS agent_nom,
                   com.prenom || ' ' || com.nom AS commercial_nom,
                   fr.facture_id  AS facture_id,
                   fp.num_facture AS num_facture,
                   fp.statut      AS facture_statut
            FROM rdv_partenaires r
            LEFT JOIN centres  c   ON c.id   = r.centre_id
            LEFT JOIN agents   a   ON a.id   = r.reserve_par_id
            LEFT JOIN agents   com ON com.id = r.commercial_id
            LEFT JOIN facture_rdv          fr ON fr.rdv_id     = r.id
            LEFT JOIN factures_partenaires fp ON fp.id         = fr.facture_id
            WHERE r.filler_for IS NULL
              AND r.statut = 'valide'
        """
        params = []
        if centre_id:
            query += " AND r.centre_id = ?"
            params.append(centre_id)
        query += " ORDER BY r.date_rdv DESC, r.heure_rdv DESC"

        rdvs = conn.execute(query, params).fetchall()

        stats = conn.execute("""
            SELECT c.id, c.nom_societe,
                   COUNT(r.id)                                         AS total,
                   SUM(CASE WHEN r.resultat='vendu' THEN 1 ELSE 0 END) AS vendus,
                   SUM(CASE WHEN r.resultat='refus'  THEN 1 ELSE 0 END) AS refus,
                   SUM(CASE WHEN r.resultat IS NULL   THEN 1 ELSE 0 END) AS en_attente
            FROM centres c
            LEFT JOIN rdv_partenaires r
                   ON r.centre_id = c.id AND r.filler_for IS NULL AND r.statut='valide'
            WHERE c.statut IN ('actif','suspendu')
            GROUP BY c.id ORDER BY vendus DESC
        """).fetchall()

    from datetime import date as _date, timedelta as _td
    _today      = _date.today()
    _monday     = _today - _td(days=_today.weekday())
    _sem_debut  = (_monday - _td(weeks=1)).isoformat()   # lundi sem S-1
    _sem_fin    = (_monday - _td(days=1)).isoformat()    # dimanche sem S-1
    _sem_num    = (_monday - _td(weeks=1)).isocalendar()[1]

    with get_db_ctx() as conn2:
        _ctrl = conn2.execute("""
            SELECT
                COUNT(*)                                              AS total,
                SUM(CASE WHEN vente_ok=1               THEN 1 ELSE 0 END) AS ventes_ok,
                SUM(CASE WHEN resultat='refus'          THEN 1 ELSE 0 END) AS refus,
                SUM(CASE WHEN resultat IS NULL          THEN 1 ELSE 0 END) AS en_attente,
                SUM(CASE WHEN (
                    (vente_ok=1 OR resultat='refus')
                    AND date_facturation <= ?
                    AND id NOT IN (SELECT rdv_id FROM facture_rdv)
                ) THEN 1 ELSE 0 END)                                   AS pool_total,
                SUM(CASE WHEN (
                    (vente_ok=1 OR resultat='refus')
                    AND date_facturation <= ?
                    AND date_rdv BETWEEN ? AND ?
                    AND id NOT IN (SELECT rdv_id FROM facture_rdv)
                ) THEN 1 ELSE 0 END)                                   AS pool_sem
            FROM rdv_partenaires
            WHERE filler_for IS NULL AND statut='valide'
              AND date_rdv BETWEEN ? AND ?
        """, (_today.isoformat(), _today.isoformat(),
               _sem_debut, _sem_fin,
               _sem_debut, _sem_fin)).fetchone()

    ctrl = dict(_ctrl) if _ctrl else {}

    with get_db_ctx() as conn3:
        factures_query = """
            SELECT fp.id, fp.num_facture, fp.date_emission, fp.nb_vendus, fp.nb_refus,
                   fp.niveau, fp.montant, fp.statut, fp.centre_id,
                   c.nom_societe AS centre_nom
            FROM factures_partenaires fp
            LEFT JOIN centres c ON c.id = fp.centre_id
        """
        f_params = []
        if centre_id:
            factures_query += " WHERE fp.centre_id = ?"
            f_params.append(centre_id)
        factures_query += " ORDER BY fp.date_emission DESC, fp.id DESC"
        factures_rows = conn3.execute(factures_query, f_params).fetchall()

    return templates.TemplateResponse("admin_suivi_partenaires.html", {
        "request": request,
        "agent": agent,
        "centres": [dict(c) for c in centres],
        "rdvs": [dict(r) for r in rdvs],
        "stats": [dict(s) for s in stats],
        "factures": [dict(f) for f in factures_rows],
        "filtre_centre": centre_id,
        "today_iso": _today.isoformat(),
        "ctrl": ctrl,
        "sem_num": _sem_num,
        "sem_debut": _sem_debut,
        "sem_fin": _sem_fin,
    })

# ─── Helpers facturation ───

def _calc_date_facturation(date_rdv_str: str, resultat_at_str: str) -> str:
    from datetime import timedelta
    date_rdv    = date_cls.fromisoformat(date_rdv_str)
    resultat_at = datetime.strptime(resultat_at_str, "%Y-%m-%d %H:%M:%S").date()
    # Lundi de la semaine S+1 (règle S+1)
    monday_s1 = date_rdv - timedelta(days=date_rdv.weekday()) + timedelta(weeks=1)
    # Prochain lundi >= resultat_at (0=lundi)
    jours = (0 - resultat_at.weekday()) % 7
    next_monday = resultat_at + timedelta(days=jours)
    return max(monday_s1, next_monday).isoformat()

def _niveau_lot(nb_vendus: int, nb_refus: int) -> tuple:
    """Retourne (niveau, montant) pour un lot de 5."""
    TARIFS = {
        (5, 0): ("elite",      110.0),
        (4, 1): ("expert",      85.0),
        (3, 2): ("performant",  65.0),
        (2, 3): ("standard",    50.0),
    }
    return TARIFS.get((nb_vendus, nb_refus), ("inconnu", 0.0))


# ─── Admin — SET vente_ok ───

@router.post("/admin/rdv-partenaires/vente-ok")
async def admin_set_vente_ok(
    request: Request,
    rdv_id:   int  = Form(...),
    vente_ok: int  = Form(...),
    agent=Depends(require_role("admin", "superviseur")),
):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_db_ctx() as conn:
        rdv = conn.execute(
            "SELECT date_rdv FROM rdv_partenaires WHERE id=? AND filler_for IS NULL",
            (rdv_id,)
        ).fetchone()
        if not rdv:
            return JSONResponse({"ok": False, "msg": "RDV introuvable."})

        if vente_ok == 1:
            date_fact = _calc_date_facturation(rdv["date_rdv"], now_str)
            conn.execute(
                """UPDATE rdv_partenaires
                   SET vente_ok=1, resultat='vendu', resultat_at=?, date_facturation=?
                   WHERE id=?""",
                (now_str, date_fact, rdv_id)
            )
        else:
            conn.execute(
                """UPDATE rdv_partenaires
                   SET vente_ok=0, resultat_at=NULL, date_facturation=NULL
                   WHERE id=?""",
                (rdv_id,)
            )
            date_fact = None

    log_action(agent["id"], "rdv_vente_ok", get_ip(request),
               details=f"rdv_id={rdv_id} vente_ok={vente_ok}")
    return JSONResponse({"ok": True, "date_facturation": date_fact})


# ─── Helpers meilleur ratio ───

def _meilleur_ratio(nb_ventes: int, nb_refus: int):
    """Calcule le meilleur ensemble de lots de 5 (DP récursive mémoïsée)."""
    from functools import lru_cache
    LOTS = [(5, 0, 110.0), (4, 1, 85.0), (3, 2, 65.0), (2, 3, 50.0)]
    NOMS = {(5,0):'elite', (4,1):'expert', (3,2):'performant', (2,3):'standard'}

    @lru_cache(maxsize=None)
    def dp(v, r):
        best_m, best_l = 0.0, ()
        for lv, lr, m in LOTS:
            if lv <= v and lr <= r:
                sub_m, sub_l = dp(v - lv, r - lr)
                if m + sub_m > best_m:
                    best_m = m + sub_m
                    best_l = ((lv, lr, m),) + sub_l
        return best_m, best_l

    total, lots = dp(nb_ventes, nb_refus)
    dp.cache_clear()
    return total, [
        {'nb_vendus': lv, 'nb_refus': lr, 'niveau': NOMS[(lv, lr)], 'montant': m}
        for lv, lr, m in lots
    ]


# ─── Partenaire — Facturation ───

@router.get("/partenaire/facturation", response_class=HTMLResponse)
async def partenaire_facturation(
    request: Request,
    agent=Depends(_require_partenaire),
):
    from datetime import date as _date, timedelta as _td
    centre_id = agent.get("centre_id")
    if not centre_id:
        return HTMLResponse("Compte non lié à un centre.", status_code=403)

    today     = _date.today()
    is_monday = today.weekday() == 0

    with get_db_ctx() as conn:
        centre = conn.execute(
            """SELECT nom_societe, nom_responsable, prenom_responsable,
                      adresse_rue, adresse_cp, adresse_ville, pays,
                      num_tva, num_rc, email, telephone
               FROM centres WHERE id=?""",
            (centre_id,)
        ).fetchone()

        # ── Tableau hebdomadaire ──
        semaines = conn.execute("""
            SELECT
                strftime('%W', date_rdv)  AS sem_num,
                strftime('%Y', date_rdv)  AS annee,
                MIN(date_rdv)             AS sem_debut,
                MAX(date_rdv)             AS sem_fin,
                COUNT(*)                  AS total,
                SUM(CASE WHEN vente_ok=1               THEN 1 ELSE 0 END) AS ventes_ok,
                SUM(CASE WHEN resultat='refus'          THEN 1 ELSE 0 END) AS refus,
                SUM(CASE WHEN resultat IS NULL          THEN 1 ELSE 0 END) AS en_attente,
                SUM(CASE WHEN (vente_ok=1 OR resultat='refus')
                              AND date_facturation <= ?
                              AND id NOT IN (SELECT rdv_id FROM facture_rdv)
                         THEN 1 ELSE 0 END)                                AS facturables,
                SUM(CASE WHEN id IN (SELECT rdv_id FROM facture_rdv)
                         THEN 1 ELSE 0 END)                                AS factures
            FROM rdv_partenaires
            WHERE centre_id=? AND filler_for IS NULL AND statut='valide'
            GROUP BY strftime('%W-%Y', date_rdv)
            ORDER BY date_rdv DESC
        """, (today.isoformat(), centre_id)).fetchall()

        # ── Pool facturable ──
        pool = conn.execute("""
            SELECT r.id, r.date_rdv, r.heure_rdv, r.resultat, r.vente_ok,
                   r.resultat_at, r.date_facturation,
                   r.nom_societe_prospect, r.nom_contact, r.prenom_contact,
                   a.prenom || ' ' || a.nom AS agent_nom,
                   strftime('%W', r.date_rdv) AS sem_num
            FROM rdv_partenaires r
            LEFT JOIN agents a ON a.id = r.reserve_par_id
            WHERE r.centre_id=? AND r.filler_for IS NULL AND r.statut='valide'
              AND (r.vente_ok=1 OR r.resultat='refus')
              AND r.date_facturation <= ?
              AND r.id NOT IN (SELECT rdv_id FROM facture_rdv)
            ORDER BY r.date_rdv ASC
        """, (centre_id, today.isoformat())).fetchall()

        # ── Historique factures ──
        historique = conn.execute("""
            SELECT fp.*, COUNT(fr.rdv_id) AS nb_rdv
            FROM factures_partenaires fp
            LEFT JOIN facture_rdv fr ON fr.facture_id = fp.id
            WHERE fp.centre_id=?
            GROUP BY fp.id
            ORDER BY fp.created_at DESC
            LIMIT 20
        """, (centre_id,)).fetchall()

    pool_list  = [dict(r) for r in pool]
    nb_ventes  = sum(1 for r in pool_list if r['vente_ok'] == 1)
    nb_refus   = sum(1 for r in pool_list if r['resultat'] == 'refus')
    total_fact, lots_proposes = _meilleur_ratio(nb_ventes, nb_refus)

    return templates.TemplateResponse("partenaire_facturation.html", {
        "request":       request,
        "agent":         agent,
        "centre":        dict(centre) if centre else {},
        "semaines":      [dict(s) for s in semaines],
        "pool":          pool_list,
        "nb_ventes":     nb_ventes,
        "nb_refus":      nb_refus,
        "lots_proposes": lots_proposes,
        "total_fact":    total_fact,
        "historique":    [dict(h) for h in historique],
        "is_monday":     is_monday,
        "today_iso":     today.isoformat(),
    })


@router.post("/partenaire/emettre-facture")
async def partenaire_emettre_facture(
    request: Request,
    agent=Depends(_require_partenaire),
):
    if not agent.get("est_superviseur"):
        return JSONResponse({"ok": False, "msg": "Réservé au superviseur."})

    from datetime import date as _date
    today = _date.today()
    if today.weekday() != 0:
        return JSONResponse({"ok": False, "msg": "La facturation est disponible uniquement le lundi."})

    centre_id = agent.get("centre_id")
    data      = await request.json()
    num_facture = (data.get("num_facture") or "").strip()
    rdv_ids     = data.get("rdv_ids") or []

    if not num_facture:
        return JSONResponse({"ok": False, "msg": "Numéro de facture obligatoire."})
    if len(rdv_ids) == 0 or len(rdv_ids) % 5 != 0:
        return JSONResponse({"ok": False, "msg": "Le nombre de RDV doit être un multiple de 5."})

    with get_db_ctx() as conn:
        # Vérifier que tous les RDV appartiennent au centre et sont facturables
        for rid in rdv_ids:
            row = conn.execute("""
                SELECT id FROM rdv_partenaires
                WHERE id=? AND centre_id=? AND filler_for IS NULL AND statut='valide'
                  AND (vente_ok=1 OR resultat='refus')
                  AND date_facturation <= ?
                  AND id NOT IN (SELECT rdv_id FROM facture_rdv)
            """, (rid, centre_id, today.isoformat())).fetchone()
            if not row:
                return JSONResponse({"ok": False, "msg": f"RDV {rid} non facturable."})

        nb_vendus = conn.execute(
            "SELECT COUNT(*) FROM rdv_partenaires WHERE id IN ({}) AND vente_ok=1".format(
                ','.join('?' * len(rdv_ids))), rdv_ids
        ).fetchone()[0]
        nb_refus = len(rdv_ids) - nb_vendus

        # Calcule le montant total optimal (somme de tous les lots)
        mont_total, lots = _meilleur_ratio(nb_vendus, nb_refus)
        if len(lots) == 1:
            niv = lots[0]['niveau']
        else:
            niv = '+'.join(l['niveau'] for l in lots)
        mont = mont_total

        conn.execute("""
            INSERT INTO factures_partenaires
                (centre_id, num_facture, date_emission, nb_vendus, nb_refus, niveau, montant)
            VALUES (?,?,?,?,?,?,?)
        """, (centre_id, num_facture, today.isoformat(), nb_vendus, nb_refus, niv, mont))
        facture_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        for rid in rdv_ids:
            conn.execute("INSERT INTO facture_rdv (facture_id, rdv_id) VALUES (?,?)",
                         (facture_id, rid))

    log_action(agent["id"], "facture_emise", get_ip(request),
               details=f"centre={centre_id} num={num_facture} montant={mont}€ niveau={niv}")
    return JSONResponse({"ok": True, "facture_id": facture_id, "montant": mont, "niveau": niv})


@router.get("/partenaire/facture/{facture_id}", response_class=HTMLResponse)
async def partenaire_facture_print(
    request: Request,
    facture_id: int,
    agent=Depends(_require_partenaire),
):
    centre_id = agent.get("centre_id")
    with get_db_ctx() as conn:
        facture = conn.execute(
            "SELECT * FROM factures_partenaires WHERE id=? AND centre_id=?",
            (facture_id, centre_id)
        ).fetchone()
        if not facture:
            return HTMLResponse("Facture introuvable.", status_code=404)

        centre = conn.execute(
            """SELECT nom_societe, nom_responsable, prenom_responsable,
                      adresse_rue, adresse_cp, adresse_ville, pays,
                      num_tva, num_rc, email, telephone
               FROM centres WHERE id=?""", (centre_id,)
        ).fetchone()

        rdvs = conn.execute("""
            SELECT r.date_rdv, r.heure_rdv, r.nom_contact, r.prenom_contact,
                   r.nom_societe_prospect, r.vente_ok, r.resultat_at,
                   a.prenom || ' ' || a.nom AS agent_nom
            FROM facture_rdv fr
            JOIN rdv_partenaires r ON r.id = fr.rdv_id
            LEFT JOIN agents a ON a.id = r.reserve_par_id
            WHERE fr.facture_id=?
            ORDER BY r.date_rdv, r.heure_rdv
        """, (facture_id,)).fetchall()

    return templates.TemplateResponse("partenaire_facture_print.html", {
        "request":  request,
        "facture":  dict(facture),
        "centre":   dict(centre) if centre else {},
        "rdvs":     [dict(r) for r in rdvs],
        "agent":    agent,
    })


@router.post("/admin/factures/marquer-payee")
async def admin_facture_marquer_payee(
    request: Request,
    agent=Depends(require_role("admin")),
):
    data = await request.json()
    facture_id = data.get("facture_id")
    if not facture_id:
        return JSONResponse({"ok": False, "msg": "facture_id manquant."})

    with get_db_ctx() as conn:
        row = conn.execute(
            "SELECT id, statut, centre_id, num_facture, montant FROM factures_partenaires WHERE id=?",
            (facture_id,)
        ).fetchone()
        if not row:
            return JSONResponse({"ok": False, "msg": "Facture introuvable."})
        if row["statut"] == "payee":
            return JSONResponse({"ok": False, "msg": "Facture déjà marquée payée."})
        conn.execute(
            "UPDATE factures_partenaires SET statut='payee' WHERE id=?",
            (facture_id,)
        )

    log_action(agent["id"], "facture_payee", get_ip(request),
               details=f"facture_id={facture_id} centre={row['centre_id']} num={row['num_facture']} montant={row['montant']}€")
    return JSONResponse({"ok": True})


# ─── Supervision RDV (superviseur partenaire) ───

@router.get("/partenaire/supervision", response_class=HTMLResponse)
async def partenaire_supervision(
    request: Request,
    agent=Depends(_require_partenaire),
):
    if not agent.get("est_superviseur"):
        return RedirectResponse(url="/partenaire/agenda", status_code=303)

    centre_id = agent.get("centre_id")
    with get_db_ctx() as conn:
        rdvs = conn.execute("""
            SELECT r.id, r.date_rdv, r.heure_rdv, r.statut, r.resultat,
                   r.nom_contact, r.prenom_contact, r.nom_societe_prospect,
                   r.tel_fixe, r.tel_portable, r.email_prospect,
                   r.enregistrement_path, r.confirmation_envoyee_at,
                   r.commentaire, r.valide_at, r.created_at,
                   a.prenom AS agent_prenom, a.nom AS agent_nom
            FROM rdv_partenaires r
            LEFT JOIN agents a ON a.id = r.reserve_par_id
            WHERE r.centre_id=? AND r.filler_for IS NULL
              AND r.statut NOT IN ('expire','annule')
            ORDER BY r.date_rdv DESC, r.heure_rdv DESC
        """, (centre_id,)).fetchall()

    return templates.TemplateResponse("partenaire_supervision.html", {
        "request": request,
        "agent": agent,
        "rdvs": [dict(r) for r in rdvs],
    })


@router.post("/partenaire/supervision/valider")
async def supervision_valider(
    request: Request,
    rdv_id: int = Form(...),
    agent=Depends(_require_partenaire),
):
    if not agent.get("est_superviseur"):
        return JSONResponse({"ok": False, "msg": "Accès refusé."})

    centre_id = agent.get("centre_id")
    with get_db_ctx() as conn:
        rdv = conn.execute("""
            SELECT r.*, c.prenom || ' ' || c.nom as commercial_nom,
                   ct.nom_societe as centre_nom
            FROM rdv_partenaires r
            LEFT JOIN agents c ON c.id = r.commercial_id
            LEFT JOIN centres ct ON ct.id = r.centre_id
            WHERE r.id=? AND r.centre_id=? AND r.filler_for IS NULL
        """, (rdv_id, centre_id)).fetchone()

        if not rdv:
            return JSONResponse({"ok": False, "msg": "RDV introuvable."})
        if rdv["statut"] in ("valide", "confirme"):
            return JSONResponse({"ok": False, "msg": "Email de confirmation déjà envoyé."})
        if not rdv["email_prospect"]:
            return JSONResponse({"ok": False, "msg": "Email prospect manquant."})

        config = {r["cle"]: r["valeur"] for r in
                  conn.execute("SELECT cle, valeur FROM configuration").fetchall()}

    try:
        d = datetime.strptime(rdv["date_rdv"], "%Y-%m-%d")
        date_fr = d.strftime("%d/%m/%Y")
    except Exception:
        date_fr = rdv["date_rdv"]

    prenom = (rdv["prenom_contact"] or "").strip()
    salutation = f"Bonjour {prenom}," if prenom else "Bonjour,"
    commercial_nom = rdv["commercial_nom"] or "notre équipe"
    heure = rdv["heure_rdv"]

    body_html, slogan_rdv, subject_rdv = _build_email_body(rdv["secteur_activite"] or "", salutation, commercial_nom, date_fr, heure)


    try:
        from routers.call1 import _send_email
        _send_email(config, rdv["email_prospect"],
                    subject_rdv,
                    body_html, slogan=slogan_rdv)

        with get_db_ctx() as conn:
            conn.execute("""
                UPDATE rdv_partenaires
                SET confirmation_envoyee_at=CURRENT_TIMESTAMP, statut='confirme'
                WHERE id=?
            """, (rdv_id,))
            conn.execute(
                "UPDATE rdv_partenaires SET statut='confirme' WHERE filler_for=?",
                (rdv_id,)
            )

        log_action(agent["id"], "supervision_rdv_confirme", get_ip(request),
                   details=f"rdv_id={rdv_id}")
        return JSONResponse({"ok": True, "msg": "Confirmation envoyée ✓ — En attente de l'enregistrement audio"})
    except Exception as e:
        return JSONResponse({"ok": False, "msg": str(e)})


EXPORT_DIR = "/var/www/toktow/exports/csv"

@router.get("/admin/rdv-partenaires/export-csv/{rdv_id}")
async def export_rdv_csv(rdv_id: int, agent=Depends(require_role("admin", "superviseur"))):
    import csv, io as _io
    with get_db_ctx() as conn:
        row = conn.execute("""
            SELECT r.prenom_contact, r.nom_contact, r.nom_societe_prospect,
                   r.secteur_activite, r.adresse, r.code_postal, r.localite,
                   r.tel_fixe, r.tel_portable, r.email_prospect, r.site_web
            FROM rdv_partenaires r WHERE r.id=?
        """, (rdv_id,)).fetchone()
    if not row:
        return Response(status_code=404)

    output = _io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["Prénom","Nom","Société","Secteur d'activité","Adresse","Code postal","Localité","Tél fixe","Tél portable","Email","Site web"])
    writer.writerow([
        row["prenom_contact"] or "", row["nom_contact"] or "",
        row["nom_societe_prospect"] or "", row["secteur_activite"] or "",
        row["adresse"] or "", row["code_postal"] or "", row["localite"] or "",
        row["tel_fixe"] or "", row["tel_portable"] or "",
        row["email_prospect"] or "", row["site_web"] or "",
    ])
    content = output.getvalue().encode("utf-8-sig")

    # Sauvegarde sur le serveur
    filename = f"hellovecard_rdv{rdv_id}.csv"
    os.makedirs(EXPORT_DIR, exist_ok=True)
    with open(os.path.join(EXPORT_DIR, filename), "wb") as f:
        f.write(content)

    return Response(
        content=content,
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


@router.get("/admin/exports-csv", response_class=HTMLResponse)
async def admin_exports_csv(request: Request, agent=Depends(require_role("admin", "superviseur"))):
    files = []
    if os.path.isdir(EXPORT_DIR):
        for f in sorted(os.listdir(EXPORT_DIR), reverse=True):
            if f.endswith(".csv"):
                path = os.path.join(EXPORT_DIR, f)
                stat = os.stat(path)
                files.append({
                    "name": f,
                    "size": round(stat.st_size / 1024, 1),
                    "date": datetime.fromtimestamp(stat.st_mtime).strftime("%d/%m/%Y %H:%M"),
                    "url": f"/exports/csv/{f}",
                })
    return templates.TemplateResponse("admin_exports_csv.html", {
        "request": request, "agent": agent, "files": files
    })


@router.get("/admin/rdvs-partenaires", response_class=HTMLResponse)
async def admin_rdvs_partenaires(
    request: Request,
    centre_id: str = Query(None),
    statut: str = Query(None),
    enreg: str = Query(None),
    agent=Depends(require_role("admin", "superviseur")),
):
    with get_db_ctx() as conn:
        centres = conn.execute(
            "SELECT id, nom_societe FROM centres WHERE statut IN ('actif','suspendu') ORDER BY nom_societe"
        ).fetchall()

        q = """
            SELECT r.id, r.date_rdv, r.heure_rdv, r.statut, r.resultat,
                   r.nom_contact, r.prenom_contact, r.nom_societe_prospect,
                   r.enregistrement_path, r.centre_id, r.commentaire,
                   c.nom_societe AS centre_nom,
                   a.prenom || ' ' || a.nom   AS agent_nom,
                   com.prenom || ' ' || com.nom AS commercial_nom
            FROM rdv_partenaires r
            LEFT JOIN centres c   ON c.id = r.centre_id
            LEFT JOIN agents  a   ON a.id = r.reserve_par_id
            LEFT JOIN agents  com ON com.id = r.commercial_id
            WHERE r.filler_for IS NULL
              AND r.statut NOT IN ('expire','annule')
        """
        params = []
        centre_id_int = int(centre_id) if centre_id else None
        if centre_id_int:
            q += " AND r.centre_id=?"; params.append(centre_id_int)
        if statut is None:
            q += " AND r.statut='valide'"
        elif statut:
            q += " AND r.statut=?"; params.append(statut)
        if enreg == "1":
            q += " AND r.enregistrement_path IS NOT NULL"
        elif enreg == "0":
            q += " AND r.enregistrement_path IS NULL"
        q += " ORDER BY r.date_rdv DESC, r.heure_rdv DESC"
        rdvs = conn.execute(q, params).fetchall()

    return templates.TemplateResponse("admin_rdvs_partenaires.html", {
        "request": request,
        "agent": agent,
        "centres": [dict(c) for c in centres],
        "rdvs": [dict(r) for r in rdvs],
        "filtre_centre": centre_id_int,
        "filtre_statut": statut,
        "filtre_enreg": enreg,
    })


@router.get("/admin/rdv-partenaires/detail/{rdv_id}")
async def admin_rdv_detail(rdv_id: int, agent=Depends(require_role("admin", "superviseur"))):
    with get_db_ctx() as conn:
        row = conn.execute("""
            SELECT r.*,
                   c.nom_societe  AS centre_nom,
                   a.prenom || ' ' || a.nom   AS agent_nom,
                   com.prenom || ' ' || com.nom AS commercial_nom
            FROM rdv_partenaires r
            LEFT JOIN centres c   ON c.id   = r.centre_id
            LEFT JOIN agents  a   ON a.id   = r.reserve_par_id
            LEFT JOIN agents  com ON com.id = r.commercial_id
            WHERE r.id = ?
        """, (rdv_id,)).fetchone()
    if not row:
        return JSONResponse({"ok": False, "msg": "RDV introuvable."}, status_code=404)
    return JSONResponse({"ok": True, "rdv": dict(row)})


@router.get("/admin/rdv-partenaires/enregistrement/{rdv_id}")
async def stream_enregistrement(rdv_id: int, dl: bool = False, agent=Depends(require_role("admin", "superviseur"))):
    with get_db_ctx() as conn:
        row = conn.execute(
            "SELECT enregistrement_path FROM rdv_partenaires WHERE id=?", (rdv_id,)
        ).fetchone()
    if not row or not row["enregistrement_path"]:
        return JSONResponse({"ok": False, "msg": "Enregistrement introuvable."}, status_code=404)
    path = os.path.join(UPLOAD_DIR, row["enregistrement_path"])
    if not os.path.isfile(path):
        return JSONResponse({"ok": False, "msg": "Fichier absent du serveur."}, status_code=404)
    if dl:
        fname = row["enregistrement_path"]
        return FileResponse(path, media_type="application/octet-stream", headers={"Content-Disposition": f"attachment; filename=\"{ fname}\""})
    return FileResponse(path, media_type="audio/mpeg", filename=row["enregistrement_path"])




# ─── Onboarding HelloVecard ───

def _generer_lien_onboarding(rdv_id: int, conn):
    """Génère token onboarding et envoie lien au client si pas déjà fait."""
    existing = conn.execute(
        "SELECT id FROM onboarding_tokens WHERE rdv_id=?", (rdv_id,)
    ).fetchone()
    if existing:
        return

    rdv = conn.execute(
        "SELECT email_prospect, prenom_contact, nom_contact, secteur_activite"
        " FROM rdv_partenaires WHERE id=?",
        (rdv_id,)
    ).fetchone()
    if not rdv or not rdv["email_prospect"]:
        return

    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO onboarding_tokens"
        " (rdv_id, token, prenom_contact, nom_contact, email_prospect, secteur)"
        " VALUES (?,?,?,?,?,?)",
        (rdv_id, token,
         rdv["prenom_contact"], rdv["nom_contact"],
         rdv["email_prospect"], rdv["secteur_activite"])
    )

    cfg = {row["cle"]: row["valeur"]
           for row in conn.execute("SELECT cle, valeur FROM configuration").fetchall()}

    prenom = rdv["prenom_contact"] or ""
    nom    = rdv["nom_contact"] or ""
    lien   = f"https://toktow.net/onboarding/{token}"

    html_body = (
        '<div style="background:#fff;border-radius:12px;padding:28px;font-family:Arial,sans-serif;">'
        '<div style="text-align:center;margin-bottom:24px;">'
        '<span style="font-size:1.6rem;font-weight:800;color:#1a3a5c;">Hello</span>'
        '<span style="font-size:1.6rem;font-weight:800;color:#f8c94b;">Vecard</span>'
        '<div style="color:#6b7280;font-size:0.9rem;margin-top:4px;">Votre carte de visite digitale professionnelle</div>'
        '</div>'
        f'<p style="font-size:1rem;color:#374151;margin-bottom:16px;">Bonjour <strong>{prenom} {nom}</strong>,</p>'
        '<p style="font-size:0.95rem;color:#374151;line-height:1.6;margin-bottom:20px;">'
        'Bienvenue dans la famille HelloVecard ! 🎉<br><br>'
        'Votre carte de visite digitale est en cours de création.<br>'
        'Pour finaliser votre profil, cliquez sur le bouton ci-dessous et remplissez le formulaire'
        ' (3 minutes maximum).'
        '</p>'
        '<div style="text-align:center;margin:28px 0;">'
        f'<a href="{lien}" style="background:linear-gradient(135deg,#f8c94b,#e6a817);color:#0f1c2e;'
        'text-decoration:none;padding:16px 36px;border-radius:50px;'
        'font-weight:800;font-size:1rem;display:inline-block;">&#9999;&#65039; Créer ma carte HelloVecard</a>'
        '</div>'
        f'<p style="font-size:0.8rem;color:#9ca3af;text-align:center;">'
        f'Ou copiez ce lien : <a href="{lien}" style="color:#1a3a5c;word-break:break-all;">{lien}</a></p>'
        '<hr style="border:none;border-top:1px solid #e5e7eb;margin:24px 0">'
        '<p style="font-size:0.8rem;color:#6b7280;text-align:center;">'
        'Notre équipe crée votre carte dans les <strong>48h ouvrables</strong> après réception de vos informations.<br>'
        'Des questions ? <a href="mailto:contact@hellostar.be" style="color:#1a3a5c;">contact@hellostar.be</a>'
        '</p></div>'
    )

    try:
        _send_toktow_email(
            cfg,
            rdv["email_prospect"],
            "Créez votre carte HelloVecard — 3 minutes suffisent",
            html_body
        )
    except Exception:
        pass

@router.get("/admin/rdv-partenaires/download/{rdv_id}")
async def download_enregistrement(rdv_id: int, agent=Depends(require_role("admin", "superviseur"))):
    with get_db_ctx() as conn:
        row = conn.execute(
            "SELECT enregistrement_path FROM rdv_partenaires WHERE id=?", (rdv_id,)
        ).fetchone()
    if not row or not row["enregistrement_path"]:
        raise HTTPException(status_code=404, detail="Enregistrement introuvable.")
    path = os.path.join(UPLOAD_DIR, row["enregistrement_path"])
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Fichier absent du serveur.")
    fname = row["enregistrement_path"]
    return FileResponse(path, media_type="application/octet-stream", headers={"Content-Disposition": f'attachment; filename="{fname}"'})


# ---------------------------------------------------------------------------
# SUIVI RDV PARTENAIRES
# ---------------------------------------------------------------------------

@router.get("/partenaire/suivi-rdv", response_class=HTMLResponse)
async def suivi_rdv(
    request: Request,
    centre_id: str = Query(None),
    agent=Depends(require_role("partenaire", "admin", "superviseur")),
):
    centre_id = int(centre_id) if centre_id and centre_id.strip().isdigit() else None
    with get_db_ctx() as conn:
        is_partenaire = agent["role"] == "partenaire"
        if is_partenaire:
            rows = conn.execute("""
                SELECT r.id, r.date_rdv, r.heure_rdv,
                       r.prenom_contact, r.nom_contact, r.nom_societe_prospect,
                       r.tel_fixe, r.tel_portable, r.email_prospect,
                       c.nom_societe AS centre_nom,
                       r.suivi_resultat, r.suivi_date_rappel, r.suivi_heure_rappel,
                       r.suivi_motif, r.suivi_commentaire, r.suivi_rdv_avec
                FROM rdv_partenaires r
                LEFT JOIN centres c ON r.centre_id = c.id
                WHERE r.centre_id = ? AND r.filler_for IS NULL
                  AND r.statut NOT IN ('expire','annule')
                ORDER BY r.date_rdv DESC, r.heure_rdv
            """, (agent.centre_id,)).fetchall()
            centres = []
        else:
            sql = """
                SELECT r.id, r.date_rdv, r.heure_rdv,
                       r.prenom_contact, r.nom_contact, r.nom_societe_prospect,
                       r.tel_fixe, r.tel_portable, r.email_prospect,
                       c.nom_societe AS centre_nom,
                       r.suivi_resultat, r.suivi_date_rappel, r.suivi_heure_rappel,
                       r.suivi_motif, r.suivi_commentaire, r.suivi_rdv_avec
                FROM rdv_partenaires r
                LEFT JOIN centres c ON r.centre_id = c.id
                WHERE r.filler_for IS NULL AND r.statut NOT IN ('expire','annule')
            """
            params = []
            if centre_id:
                sql += " AND r.centre_id = ?"
                params.append(centre_id)
            sql += " ORDER BY r.date_rdv DESC, r.heure_rdv"
            rows = conn.execute(sql, params).fetchall()
            centres = conn.execute(
                """SELECT id,
                          COALESCE(NULLIF(nom_societe,''), prenom_responsable || ' ' || nom_responsable) AS nom_societe
                   FROM centres WHERE statut IN ('actif','suspendu')
                   ORDER BY nom_societe"""
            ).fetchall()

    return templates.TemplateResponse("partenaire_suivi_rdv.html", {
        "request": request,
        "agent": agent,
        "rdvs": [dict(r) for r in rows],
        "centres": [dict(c) for c in centres],
        "centre_id_filtre": centre_id,
        "is_partenaire": is_partenaire,
    })


@router.post("/partenaire/suivi-rdv/update")
async def suivi_rdv_update(
    rdv_id: int = Form(...),
    champ: str = Form(...),
    valeur: str = Form(""),
    agent=Depends(require_role("partenaire", "admin", "superviseur")),
):
    champs_autorisés = {
        "suivi_resultat", "suivi_date_rappel", "suivi_heure_rappel",
        "suivi_motif", "suivi_commentaire", "suivi_rdv_avec"
    }
    if champ not in champs_autorisés:
        raise HTTPException(status_code=400, detail="Champ invalide.")
    val = valeur.strip() or None
    with get_db_ctx() as conn:
        if agent["role"] == "partenaire":
            exists = conn.execute(
                "SELECT id FROM rdv_partenaires WHERE id=? AND centre_id=?",
                (rdv_id, agent["centre_id"])
            ).fetchone()
            if not exists:
                raise HTTPException(status_code=403, detail="Accès refusé.")
        conn.execute(
            f"UPDATE rdv_partenaires SET {champ}=? WHERE id=?", (val, rdv_id)
        )
        conn.commit()
    return JSONResponse({"ok": True})
