from fastapi import APIRouter, Request, Depends, Form, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from datetime import date as date_cls, datetime, timedelta
from auth import require_role
from database import get_db_ctx, PACKS, CODES_PROMO
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

HEURES_AGENDA = [
    "09:00","09:30","10:00","10:30","11:00","11:30",
    "12:00","12:30","13:00","13:30",
    "14:00","14:30","15:00","15:30","16:00","16:30","17:00","17:30",
    "18:00","18:30","19:00","19:30"
]
JOURS_FR = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]

router = APIRouter(prefix="/call2")
templates = Jinja2Templates(directory="templates")

MODES_PAIEMENT = ["MyPos"]


@router.get("/prod", response_class=HTMLResponse)
async def call2_prod(request: Request, selected_id: int = None, agent=Depends(require_role("admin"))):
    if not selected_id:
        return RedirectResponse(url="/call2/rappel-list", status_code=302)
    with get_db_ctx() as conn:
        # List of BC OK waiting
        bc_list = conn.execute("""
            SELECT cp.id as cp_id, cp.statut_actuel, p.nom_agence, p.ville,
                   a.nom_contact, a.prenom_contact, a.pack_commande, a.prix_final,
                   a.date_appel, ag.prenom || ' ' || ag.nom as agent_nom
            FROM campagne_prospects cp
            JOIN prospects p ON cp.prospect_id = p.id
            JOIN appels a ON a.id = (SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            JOIN agents ag ON ag.id = cp.agent_id
            WHERE cp.statut_actuel = 'bc_ok'
            ORDER BY a.date_appel ASC
        """).fetchall()

        rdv_list = conn.execute("""
            SELECT cp.id as cp_id, p.nom_agence, a.nom_contact, a.prenom_contact,
                   a.rdv_at, a.rappel_at, ag.prenom || ' ' || ag.nom as agent_nom
            FROM campagne_prospects cp
            JOIN prospects p ON cp.prospect_id = p.id
            JOIN appels a ON a.id = (SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            JOIN agents ag ON ag.id = cp.agent_id
            WHERE cp.statut_actuel = 'rdv_pris'
            ORDER BY COALESCE(a.rdv_at, a.rappel_at) ASC
        """).fetchall()

        fiche = None
        appel = None
        if selected_id:
            fiche_row = conn.execute("""
                SELECT cp.id as cp_id, cp.statut_actuel, p.*
                FROM campagne_prospects cp
                JOIN prospects p ON cp.prospect_id = p.id
                WHERE cp.id=? AND cp.statut_actuel IN ('bc_ok','rdv_pris')
            """, (selected_id,)).fetchone()
            if fiche_row:
                fiche = dict(fiche_row)
                appel_row = conn.execute("""
                    SELECT * FROM appels WHERE campagne_prospect_id=?
                    ORDER BY id DESC LIMIT 1
                """, (selected_id,)).fetchone()
                if appel_row:
                    appel = dict(appel_row)

    return templates.TemplateResponse("call2_prod.html", {
        "request": request,
        "agent": agent,
        "bc_list": [dict(r) for r in bc_list],
        "rdv_list": [dict(r) for r in rdv_list],
        "fiche": fiche,
        "appel": appel,
        "selected_id": selected_id,
        "modes_paiement": MODES_PAIEMENT,
        "packs": PACKS,
        "codes_promo": CODES_PROMO,
    })


@router.post("/qualifier")
async def qualifier_call2(
    request: Request,
    cp_id: int = Form(...),
    statut: str = Form(...),
    notes: str = Form(""),
    rappel_at: str = Form(None),
    mode_paiement: str = Form(None),
    nom_agence: str = Form(""),
    nom_responsable: str = Form(""),
    telephone: str = Form(""),
    email: str = Form(""),
    adresse: str = Form(""),
    code_postal: str = Form(""),
    ville: str = Form(""),
    adresse_livraison: str = Form(""),
    pack_commande: str = Form(""),
    nb_cartes: str = Form(""),
    carte1_type: str = Form(""),
    carte1_nb: str = Form(""),
    carte2_type: str = Form(""),
    carte2_nb: str = Form(""),
    prix_base: str = Form(""),
    code_promo: str = Form("0"),
    prix_final: str = Form(""),
    agent=Depends(require_role("admin")),
):
    valid_statuts = ["paiement_recu", "pas_interesse", "rdv_pris", "rappeler"]
    if statut not in valid_statuts:
        raise HTTPException(400, "Statut invalide")

    with get_db_ctx() as conn:
        cp = conn.execute("SELECT * FROM campagne_prospects WHERE id=?", (cp_id,)).fetchone()
        if not cp:
            raise HTTPException(404, "Fiche introuvable")

        # Mettre à jour les coordonnées du prospect
        conn.execute("""
            UPDATE prospects SET
                nom_agence = CASE WHEN ? != '' THEN ? ELSE nom_agence END,
                telephone   = CASE WHEN ? != '' THEN ? ELSE telephone END,
                email       = CASE WHEN ? != '' THEN ? ELSE email END,
                adresse     = CASE WHEN ? != '' THEN ? ELSE adresse END,
                code_postal = CASE WHEN ? != '' THEN ? ELSE code_postal END,
                ville       = CASE WHEN ? != '' THEN ? ELSE ville END
            WHERE id=?
        """, (
            nom_agence, nom_agence,
            telephone, telephone,
            email, email,
            adresse, adresse,
            code_postal, code_postal,
            ville, ville,
            cp["prospect_id"]
        ))

        prix_base_val  = float(prix_base)  if prix_base  and prix_base.strip()  else None
        prix_final_val = float(prix_final) if prix_final and prix_final.strip() else None
        code_promo_val = float(code_promo) if code_promo and code_promo.strip() else 0
        nb_cartes_val  = int(nb_cartes)    if nb_cartes  and nb_cartes.strip()  else None
        carte1_nb_val  = int(carte1_nb)    if carte1_nb  and carte1_nb.strip()  else None
        carte2_nb_val  = int(carte2_nb)    if carte2_nb  and carte2_nb.strip()  else None

        # Récupérer le dernier appel bc_ok pour copier contact + mettre à jour pack/prix
        last_appel = conn.execute(
            "SELECT * FROM appels WHERE campagne_prospect_id=? ORDER BY id DESC LIMIT 1",
            (cp_id,)
        ).fetchone()

        # Mettre à jour le bc_ok avec le pack/prix saisi par John (pour les stats agent)
        if last_appel and pack_commande:
            conn.execute("""
                UPDATE appels SET
                    pack_commande=?, nb_cartes=?,
                    carte1_type=?, carte1_nb=?, carte2_type=?, carte2_nb=?,
                    prix_base=?, code_promo=?, prix_final=?,
                    adresse_livraison=CASE WHEN ? != '' THEN ? ELSE adresse_livraison END
                WHERE id=?
            """, (
                pack_commande, nb_cartes_val,
                carte1_type or None, carte1_nb_val, carte2_type or None, carte2_nb_val,
                prix_base_val, code_promo_val, prix_final_val,
                adresse_livraison, adresse_livraison,
                last_appel["id"]
            ))

        # Créer le nouvel appel avec l'agent_id original (pour traçabilité)
        original_agent_id = last_appel["agent_id"] if last_appel else agent["id"]
        rdv_at_val    = rappel_at or None if statut == "rdv_pris"  else None
        rappel_at_val = rappel_at or None if statut == "rappeler"  else None
        conn.execute("""
            INSERT INTO appels (
                prospect_id, campagne_prospect_id, agent_id, statut, notes,
                rappel_at, rdv_at, mode_paiement,
                pack_commande, nb_cartes, carte1_type, carte1_nb, carte2_type, carte2_nb,
                prix_base, code_promo, prix_final,
                nom_contact, prenom_contact, fonction_contact, adresse_livraison
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            cp["prospect_id"], cp_id, original_agent_id, statut, notes,
            rappel_at_val, rdv_at_val, mode_paiement,
            pack_commande or (last_appel["pack_commande"] if last_appel else None),
            nb_cartes_val or (last_appel["nb_cartes"] if last_appel else None),
            carte1_type or (last_appel["carte1_type"] if last_appel else None),
            carte1_nb_val or (last_appel["carte1_nb"] if last_appel else None),
            carte2_type or (last_appel["carte2_type"] if last_appel else None),
            carte2_nb_val or (last_appel["carte2_nb"] if last_appel else None),
            prix_base_val or (last_appel["prix_base"] if last_appel else None),
            code_promo_val,
            prix_final_val or (last_appel["prix_final"] if last_appel else None),
            last_appel["nom_contact"] if last_appel else None,
            last_appel["prenom_contact"] if last_appel else None,
            last_appel["fonction_contact"] if last_appel else None,
            adresse_livraison or None,
        ))

        conn.execute("UPDATE campagne_prospects SET statut_actuel=? WHERE id=?", (statut, cp_id))

    if statut == "rappeler":
        return RedirectResponse(url="/call2/rappel-list", status_code=303)
    if statut == "rdv_pris":
        return RedirectResponse(url="/call2/rdv-list", status_code=303)
    return RedirectResponse(url="/call2/bc-list", status_code=303)


@router.post("/qualifier-json")
async def qualifier_call2_json(
    request: Request,
    cp_id: int = Form(...),
    statut: str = Form(...),
    notes: str = Form(""),
    rappel_at: str = Form(None),
    mode_paiement: str = Form(None),
    nom_agence: str = Form(""),
    nom_responsable: str = Form(""),
    telephone: str = Form(""),
    email: str = Form(""),
    adresse: str = Form(""),
    code_postal: str = Form(""),
    ville: str = Form(""),
    adresse_livraison: str = Form(""),
    pack_commande: str = Form(""),
    nb_cartes: str = Form(""),
    carte1_type: str = Form(""),
    carte1_nb: str = Form(""),
    carte2_type: str = Form(""),
    carte2_nb: str = Form(""),
    prix_base: str = Form(""),
    code_promo: str = Form("0"),
    prix_final: str = Form(""),
    agent=Depends(require_role("admin")),
):
    valid_statuts = ["paiement_recu", "pas_interesse", "rdv_pris", "rappeler"]
    if statut not in valid_statuts:
        return JSONResponse({"ok": False, "msg": "Statut invalide"})
    try:
        with get_db_ctx() as conn:
            cp = conn.execute("SELECT * FROM campagne_prospects WHERE id=?", (cp_id,)).fetchone()
            if not cp:
                return JSONResponse({"ok": False, "msg": "Fiche introuvable"})
            if nom_agence or telephone or email or adresse or code_postal or ville:
                conn.execute("""
                    UPDATE prospects SET
                        nom_agence  = CASE WHEN ? != '' THEN ? ELSE nom_agence END,
                        telephone   = CASE WHEN ? != '' THEN ? ELSE telephone END,
                        email       = CASE WHEN ? != '' THEN ? ELSE email END,
                        adresse     = CASE WHEN ? != '' THEN ? ELSE adresse END,
                        code_postal = CASE WHEN ? != '' THEN ? ELSE code_postal END,
                        ville       = CASE WHEN ? != '' THEN ? ELSE ville END
                    WHERE id=?
                """, (
                    nom_agence, nom_agence, telephone, telephone,
                    email, email, adresse, adresse,
                    code_postal, code_postal, ville, ville, cp["prospect_id"]
                ))
            pb = float(prix_base) if prix_base.strip() else None
            pf = float(prix_final) if prix_final.strip() else None
            cp_val = float(code_promo) if code_promo.strip() else 0
            nb = int(nb_cartes) if nb_cartes.strip() else None
            c1nb = int(carte1_nb) if carte1_nb.strip() else None
            c2nb = int(carte2_nb) if carte2_nb.strip() else None
            last = conn.execute(
                "SELECT * FROM appels WHERE campagne_prospect_id=? ORDER BY id DESC LIMIT 1", (cp_id,)
            ).fetchone()
            if last and pack_commande:
                conn.execute("""
                    UPDATE appels SET pack_commande=?, nb_cartes=?,
                        carte1_type=?, carte1_nb=?, carte2_type=?, carte2_nb=?,
                        prix_base=?, code_promo=?, prix_final=?,
                        adresse_livraison=CASE WHEN ? != '' THEN ? ELSE adresse_livraison END
                    WHERE id=?
                """, (pack_commande, nb, carte1_type or None, c1nb, carte2_type or None, c2nb,
                      pb, cp_val, pf, adresse_livraison, adresse_livraison, last["id"]))
            orig_agent = last["agent_id"] if last else agent["id"]
            conn.execute("""
                INSERT INTO appels (
                    prospect_id, campagne_prospect_id, agent_id, statut, notes, rappel_at,
                    mode_paiement, pack_commande, nb_cartes,
                    carte1_type, carte1_nb, carte2_type, carte2_nb,
                    prix_base, code_promo, prix_final,
                    nom_contact, prenom_contact, fonction_contact, adresse_livraison
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                cp["prospect_id"], cp_id, orig_agent, statut, notes, rappel_at or None,
                mode_paiement,
                pack_commande or (last["pack_commande"] if last else None),
                nb or (last["nb_cartes"] if last else None),
                carte1_type or (last["carte1_type"] if last else None),
                c1nb or (last["carte1_nb"] if last else None),
                carte2_type or (last["carte2_type"] if last else None),
                c2nb or (last["carte2_nb"] if last else None),
                pb or (last["prix_base"] if last else None),
                cp_val,
                pf or (last["prix_final"] if last else None),
                last["nom_contact"] if last else None,
                last["prenom_contact"] if last else None,
                last["fonction_contact"] if last else None,
                adresse_livraison or None,
            ))
            conn.execute("UPDATE campagne_prospects SET statut_actuel=? WHERE id=?", (statut, cp_id))
        return JSONResponse({"ok": True})
    except Exception as e:
        return JSONResponse({"ok": False, "msg": str(e)})


@router.post("/envoyer-lien-paiement")
async def envoyer_lien_paiement(
    request: Request,
    cp_id: int = Form(...),
    nom_agence: str = Form(""),
    nom_responsable: str = Form(""),
    telephone: str = Form(""),
    email: str = Form(""),
    adresse: str = Form(""),
    code_postal: str = Form(""),
    ville: str = Form(""),
    adresse_livraison: str = Form(""),
    pack_commande: str = Form(""),
    nb_cartes: str = Form(""),
    carte1_type: str = Form(""),
    carte1_nb: str = Form(""),
    carte2_type: str = Form(""),
    carte2_nb: str = Form(""),
    prix_base: str = Form(""),
    code_promo: str = Form("0"),
    prix_final: str = Form(""),
    agent=Depends(require_role("admin")),
):
    with get_db_ctx() as conn:
        fiche = conn.execute("""
            SELECT p.email, p.nom_agence, p.adresse, p.ville, p.code_postal,
                   p.telephone, p.hellovecard_url,
                   a.nom_contact, a.prenom_contact, a.fonction_contact,
                   a.pack_commande, a.nb_cartes,
                   a.carte1_type, a.carte1_nb, a.carte2_type, a.carte2_nb,
                   a.prix_base, a.code_promo,
                   a.prix_final, a.mode_paiement, a.signature_agent,
                   ag.prenom || ' ' || ag.nom as agent_nom
            FROM campagne_prospects cp
            JOIN prospects p ON cp.prospect_id = p.id
            JOIN appels a ON a.id = (SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            JOIN agents ag ON ag.id = a.agent_id
            WHERE cp.id=?
        """, (cp_id,)).fetchone()
        config = {row["cle"]: row["valeur"] for row in
                  conn.execute("SELECT cle, valeur FROM configuration").fetchall()}

    if not fiche:
        return JSONResponse({"ok": False, "msg": "Fiche introuvable"})

    # Les champs du formulaire ont priorité sur la BDD
    dest_email = email.strip() or fiche["email"]
    if not dest_email:
        return JSONResponse({"ok": False, "msg": "Pas d'email pour ce prospect"})

    # Fusionner formulaire + BDD
    f_nom_agence    = nom_agence.strip()      or fiche["nom_agence"]
    f_responsable   = nom_responsable.strip() or f"{fiche['prenom_contact'] or ''} {fiche['nom_contact'] or ''}".strip() or "—"
    f_telephone     = telephone.strip()       or fiche["telephone"] or "—"
    f_adresse       = adresse.strip()         or fiche["adresse"] or "—"
    f_code_postal   = code_postal.strip()     or fiche["code_postal"] or "—"
    f_ville         = ville.strip()           or fiche["ville"] or "—"
    f_adresse_livr  = adresse_livraison.strip()

    PRIX_CARTE = {"Sceau de Confiance": 15.0, "Carte NFC": 6.0, "Carte Black-Gold": 0.0}

    # Champs commande : formulaire prioritaire sur BDD
    f_pack        = pack_commande.strip()   or fiche["pack_commande"] or ""
    f_prix_base   = float(prix_base)  if prix_base.strip()   else (fiche["prix_base"]  or 0.0)
    f_code_promo  = float(code_promo) if code_promo.strip()  else (fiche["code_promo"] or 0.0)
    f_prix_final  = float(prix_final) if prix_final.strip()  else (fiche["prix_final"] or 0.0)
    f_c1_type = carte1_type.strip() or (fiche["carte1_type"] or "")
    f_c1_nb   = int(carte1_nb) if carte1_nb.strip() else (fiche["carte1_nb"] or 0)
    f_c2_type = carte2_type.strip() or (fiche["carte2_type"] or "")
    f_c2_nb   = int(carte2_nb) if carte2_nb.strip() else (fiche["carte2_nb"] or 0)

    from datetime import date as _date
    prenom = (fiche['prenom_contact'] or '').strip()
    salutation = f"Bonjour {prenom}," if prenom else "Bonjour,"
    date_str = _date.today().strftime("%d/%m/%Y")

    promo_str      = f"-{f_code_promo:.0f} €" if f_code_promo else "—"
    prix_final_str = f"{f_prix_final:.2f} €"  if f_prix_final else "—"

    L  = "padding:7px 10px;font-size:12px;color:#666;border:1px solid #e0e0e0;background:#f7f7f7;white-space:nowrap;width:55%;"
    V  = "padding:7px 10px;font-size:12px;color:#222;border:1px solid #e0e0e0;font-weight:600;text-align:right;"
    H  = "padding:7px 10px;font-weight:700;font-size:12px;background:#0d1a6e;color:#fff;text-transform:uppercase;letter-spacing:1px;"
    VS = "padding:7px 10px;font-size:12px;color:#555;border:1px solid #e0e0e0;text-align:right;"

    # Prix pack fixe
    pack_info   = PACKS.get(f_pack, {})
    pack_prix_fixe = pack_info.get("prix", 0.0) if not pack_info.get("per_card") else 0.0

    ligne_pack = ""
    if pack_prix_fixe:
        ligne_pack = f'<tr><td style="{L}">{f_pack}</td><td style="{V}">{pack_prix_fixe:.2f} €</td></tr>'

    # Lignes détail cartes
    lignes_cartes = ""
    for ctype, cnb in [(f_c1_type, f_c1_nb), (f_c2_type, f_c2_nb)]:
        if ctype and cnb:
            pu = PRIX_CARTE.get(ctype, 0.0)
            total_c = round(pu * cnb, 2)
            pu_str = f"{pu:.2f}".replace('.', ',')
            lignes_cartes += f'\n  <tr><td style="{L}">{ctype} ({cnb} × {pu_str} €)</td><td style="{V}">{total_c:.2f} €</td></tr>'

    promo_row = ""
    if f_code_promo:
        promo_row = f'<tr><td style="{L}">Ristourne</td><td style="{VS}">{promo_str}</td></tr>'

    pack_label = f_pack or "—"

    subject = f"Votre bon de commande HelloVecard — {fiche['nom_agence']}"
    body = f"""<p style="margin:0 0 6px;font-size:14px;color:#222;">{salutation}</p>
<p style="margin:0 0 20px;font-size:13px;color:#555;">
  Suite à notre échange, veuillez trouver ci-dessous votre bon de commande HelloVecard.
</p>

<table style="width:100%;border-collapse:collapse;margin-bottom:14px;">
  <tr><td colspan="2" style="{H}">Coordonnées entreprise</td></tr>
  <tr><td style="{L}">Agence</td><td style="{V}">{f_nom_agence}</td></tr>
  <tr><td style="{L}">Responsable</td><td style="{V}">{f_responsable}</td></tr>
  <tr><td style="{L}">Téléphone</td><td style="{V}">{f_telephone}</td></tr>
  <tr><td style="{L}">Email</td><td style="{V}">{dest_email}</td></tr>
  <tr><td style="{L}">Adresse</td><td style="{V}">{f_adresse}</td></tr>
  <tr><td style="{L}">Code postal</td><td style="{V}">{f_code_postal}</td></tr>
  <tr><td style="{L}">Localité</td><td style="{V}">{f_ville}</td></tr>
  {"<tr><td style='" + L + "'>Adresse livraison</td><td style='" + V + "'>" + f_adresse_livr + "</td></tr>" if f_adresse_livr else ""}
</table>

<table style="width:100%;border-collapse:collapse;margin-bottom:14px;">
  <tr><td colspan="2" style="{H}">Détail commande</td></tr>
  <tr><td style="{L}">Pack</td><td style="{V}">{pack_label}</td></tr>
  {ligne_pack}
  {lignes_cartes}
  {promo_row}
  <tr>
    <td style="padding:10px;font-weight:700;font-size:13px;background:#f5a623;color:#0d1a6e;border:2px solid #f5a623;">TOTAL À PAYER</td>
    <td style="padding:10px;font-weight:700;font-size:16px;background:#f5a623;color:#0d1a6e;border:2px solid #f5a623;text-align:right;">{prix_final_str}</td>
  </tr>
</table>

<table style="width:100%;border-collapse:collapse;margin-bottom:18px;">
  <tr><td colspan="2" style="{H}">Modalité de paiement</td></tr>
  <tr><td colspan="2" style="padding:8px 10px;font-size:12px;border:1px solid #e0e0e0;color:#222;">
    Via <strong>MyPos</strong>
  </td></tr>
</table>

<div style="padding:10px 14px;background:#f0faf6;border-left:4px solid #0F6E56;
            font-size:12px;color:#555;margin-bottom:6px;line-height:1.6;">
  <strong>Livraison +/- 10 jours</strong> après réception du paiement,
  suivie de la collecte des informations de profil et de l'upload des images
  (photo profil, logo, carte de visite).
</div>

<p style="margin:12px 0 0;font-size:11px;color:#aaa;text-align:right;">
  Émis le {date_str} par {fiche['agent_nom']}
</p>"""

    try:
        from routers.call1 import _send_email
        _send_email(config, dest_email, subject, body)
        return JSONResponse({"ok": True, "msg": "Bon de commande envoyé"})
    except Exception as e:
        return JSONResponse({"ok": False, "msg": str(e)})


@router.get("/api/search-agenda")
async def search_prospects_agenda(
    q: str = Query(""),
    agent=Depends(require_role("admin", "commercial")),
):
    if not q or len(q) < 2:
        return JSONResponse([])
    like = f"%{q}%"
    with get_db_ctx() as conn:
        rows = conn.execute("""
            SELECT cp.id as cp_id, p.nom_agence, p.ville, p.telephone,
                   cp.statut_actuel,
                   a.nom_contact, a.prenom_contact,
                   a.profil_tel_mobile, a.profil_tel_fixe
            FROM campagne_prospects cp
            JOIN prospects p ON cp.prospect_id = p.id
            LEFT JOIN appels a ON a.id = (
                SELECT MAX(id) FROM appels WHERE campagne_prospect_id = cp.id
            )
            WHERE (p.nom_agence LIKE ? OR p.nom_contact LIKE ? OR p.ville LIKE ?)
              AND cp.statut_actuel NOT IN ('dossier_termine','liste_noire')
            ORDER BY p.nom_agence
            LIMIT 12
        """, (like, like, like)).fetchall()
    return JSONResponse([dict(r) for r in rows])


@router.get("/api/visites-jour")
async def api_visites_jour(date: str = Query(...), key: str = Query(...)):
    # Endpoint serveur-à-serveur (générateur de cartes sur hellopass.be) — pas de session
    # agent, protégé par clé partagée (table configuration, cle='generateur_api_key').
    with get_db_ctx() as conn:
        row = conn.execute(
            "SELECT valeur FROM configuration WHERE cle='generateur_api_key'"
        ).fetchone()
        if not row or key != row["valeur"]:
            raise HTTPException(status_code=403, detail="Clé invalide")

        rows = conn.execute("""
            SELECT v.heure_visite, v.motif,
                   p.nom_agence, p.adresse, p.ville, p.code_postal,
                   p.telephone, p.profil_tel_fixe, p.profil_tel_mobile,
                   p.place_id, p.google_rating, p.review_count
            FROM visites v
            JOIN campagne_prospects cp ON cp.id = v.cp_id
            JOIN prospects p ON p.id = cp.prospect_id
            WHERE v.date_visite = ?
            ORDER BY v.heure_visite
        """, (date,)).fetchall()
    return JSONResponse([dict(r) for r in rows])


@router.post("/agenda/creer-rdv")
async def agenda_creer_rdv(
    cp_id: int = Form(...),
    commercial_id: int = Form(...),
    date_rdv: str = Form(...),
    heure_rdv: str = Form(...),
    commentaire: str = Form(""),
    agent=Depends(require_role("admin")),
):
    if not commentaire.strip():
        return JSONResponse({"ok": False, "msg": "Le commentaire est obligatoire pour prendre un RDV"})
    with get_db_ctx() as conn:
        slot_taken = conn.execute(
            "SELECT id FROM rdv WHERE commercial_id=? AND date_rdv=? AND heure_rdv=?",
            (commercial_id, date_rdv, heure_rdv)
        ).fetchone()
        visite_taken = conn.execute(
            "SELECT id FROM visites WHERE commercial_id=? AND date_visite=? AND heure_visite=?",
            (commercial_id, date_rdv, heure_rdv)
        ).fetchone()
        if slot_taken or visite_taken:
            return JSONResponse({"ok": False, "msg": "Ce créneau est déjà occupé"})

        cp = conn.execute("SELECT * FROM campagne_prospects WHERE id=?", (cp_id,)).fetchone()
        if not cp:
            return JSONResponse({"ok": False, "msg": "Fiche introuvable"})

        conn.execute("""
            UPDATE campagne_prospects SET statut_actuel='rdv_pris',
            agent_id=?, date_affectation=CURRENT_TIMESTAMP WHERE id=?
        """, (agent["id"], cp_id))
        conn.execute("""
            INSERT INTO rdv (cp_id, commercial_id, agent_id, date_rdv, heure_rdv, commentaire_call1)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (cp_id, commercial_id, agent["id"], date_rdv, heure_rdv, commentaire or None))

        rdv_at = f"{date_rdv}T{heure_rdv}:00"
        conn.execute("""
            INSERT INTO appels (prospect_id, campagne_prospect_id, agent_id, statut, rdv_at, commentaire_call1)
            VALUES (?, ?, ?, 'rdv_pris', ?, ?)
        """, (cp["prospect_id"], cp_id, agent["id"], rdv_at, commentaire or None))

    return JSONResponse({"ok": True})


@router.post("/agenda/creer-visite")
async def agenda_creer_visite(
    cp_id: int = Form(...),
    commercial_id: int = Form(...),
    date_visite: str = Form(...),
    heure_visite: str = Form(...),
    motif: str = Form(...),
    agent=Depends(require_role("admin", "commercial")),
):
    with get_db_ctx() as conn:
        slot_taken = conn.execute(
            "SELECT id FROM rdv WHERE commercial_id=? AND date_rdv=? AND heure_rdv=?",
            (commercial_id, date_visite, heure_visite)
        ).fetchone()
        visite_taken = conn.execute(
            "SELECT id FROM visites WHERE commercial_id=? AND date_visite=? AND heure_visite=?",
            (commercial_id, date_visite, heure_visite)
        ).fetchone()
        if slot_taken or visite_taken:
            return JSONResponse({"ok": False, "msg": "Ce créneau est déjà occupé"})

        cp = conn.execute("SELECT id FROM campagne_prospects WHERE id=?", (cp_id,)).fetchone()
        if not cp:
            return JSONResponse({"ok": False, "msg": "Fiche introuvable"})
        if not motif or not motif.strip():
            return JSONResponse({"ok": False, "msg": "Motif obligatoire"})

        # Volontairement indépendant de la table rdv et de campagne_prospects.statut_actuel :
        # une visite ne doit pas fausser les stats RDV/pipeline call1-call2.
        conn.execute("""
            INSERT INTO visites (cp_id, commercial_id, agent_id, date_visite, heure_visite, motif)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (cp_id, commercial_id, agent["id"], date_visite, heure_visite, motif.strip()))

    return JSONResponse({"ok": True})


@router.post("/agenda/deplacer-visite")
async def deplacer_visite(
    visite_id: int = Form(...),
    date_visite: str = Form(...),
    heure_visite: str = Form(...),
    agent=Depends(require_role("admin", "commercial")),
):
    with get_db_ctx() as conn:
        visite = conn.execute("SELECT * FROM visites WHERE id=?", (visite_id,)).fetchone()
        if not visite:
            return JSONResponse({"ok": False, "msg": "Visite introuvable"})
        conflit_rdv = conn.execute(
            "SELECT id FROM rdv WHERE commercial_id=? AND date_rdv=? AND heure_rdv=?",
            (visite["commercial_id"], date_visite, heure_visite)
        ).fetchone()
        conflit_visite = conn.execute(
            "SELECT id FROM visites WHERE commercial_id=? AND date_visite=? AND heure_visite=? AND id!=?",
            (visite["commercial_id"], date_visite, heure_visite, visite_id)
        ).fetchone()
        if conflit_rdv or conflit_visite:
            return JSONResponse({"ok": False, "msg": "Créneau déjà occupé"})
        conn.execute(
            "UPDATE visites SET date_visite=?, heure_visite=? WHERE id=?",
            (date_visite, heure_visite, visite_id)
        )
    return JSONResponse({"ok": True})


@router.post("/agenda/supprimer-visite")
async def supprimer_visite(
    visite_id: int = Form(...),
    agent=Depends(require_role("admin", "commercial")),
):
    with get_db_ctx() as conn:
        visite = conn.execute("SELECT id, cp_id FROM visites WHERE id=?", (visite_id,)).fetchone()
        if not visite:
            return JSONResponse({"ok": False, "msg": "Visite introuvable"})
        conn.execute("DELETE FROM visites WHERE id=?", (visite_id,))
        # Visite annulée sans autre visite : la fiche redevient appelable (sinon elle serait perdue)
        reste = conn.execute("SELECT 1 FROM visites WHERE cp_id=?", (visite["cp_id"],)).fetchone()
        if not reste:
            conn.execute(
                "UPDATE campagne_prospects SET statut_actuel='a_appeler' "
                "WHERE id=? AND statut_actuel='visite_prevue'", (visite["cp_id"],)
            )
    return JSONResponse({"ok": True})


@router.post("/agenda/commenter-visite")
async def commenter_visite(
    visite_id: int = Form(...),
    commentaire_commercial: str = Form(""),
    agent=Depends(require_role("admin", "commercial")),
):
    with get_db_ctx() as conn:
        conn.execute(
            "UPDATE visites SET commentaire_commercial=? WHERE id=?",
            (commentaire_commercial or None, visite_id)
        )
    return JSONResponse({"ok": True})


@router.post("/agenda/refuser-visite")
async def refuser_visite(
    visite_id: int = Form(...),
    agent=Depends(require_role("admin", "commercial")),
):
    with get_db_ctx() as conn:
        visite = conn.execute("SELECT cp_id FROM visites WHERE id=?", (visite_id,)).fetchone()
        if not visite:
            return JSONResponse({"ok": False, "error": "Visite introuvable"})
        cp = conn.execute(
            "SELECT prospect_id FROM campagne_prospects WHERE id=?", (visite["cp_id"],)
        ).fetchone()
        conn.execute("DELETE FROM visites WHERE id=?", (visite_id,))
        conn.execute(
            "UPDATE campagne_prospects SET statut_actuel='pas_interesse' WHERE id=?",
            (visite["cp_id"],)
        )
        if cp:
            conn.execute("""
                INSERT INTO appels (prospect_id, campagne_prospect_id, agent_id, statut)
                VALUES (?, ?, ?, 'pas_interesse')
            """, (cp["prospect_id"], visite["cp_id"], agent["id"]))
    return JSONResponse({"ok": True})


@router.post("/agenda/marquer-vendu-visite")
async def marquer_vendu_visite(
    visite_id: int = Form(...),
    agent=Depends(require_role("admin", "commercial")),
):
    with get_db_ctx() as conn:
        visite = conn.execute("SELECT cp_id FROM visites WHERE id=?", (visite_id,)).fetchone()
        if not visite:
            return JSONResponse({"ok": False, "error": "Visite introuvable"})
        cp = conn.execute(
            "SELECT prospect_id FROM campagne_prospects WHERE id=?", (visite["cp_id"],)
        ).fetchone()
        conn.execute(
            "UPDATE campagne_prospects SET statut_actuel='paiement_recu' WHERE id=?",
            (visite["cp_id"],)
        )
        if cp:
            conn.execute("""
                INSERT INTO appels (prospect_id, campagne_prospect_id, agent_id, statut)
                VALUES (?, ?, ?, 'paiement_recu')
            """, (cp["prospect_id"], visite["cp_id"], agent["id"]))
    return JSONResponse({"ok": True})


# 07/11 user : bande verticale « jours de travail de ma femme » par demi-journée
# sur l'agenda (réduit le temps terrain). Table séparée, ne touche ni rdv ni blocages.
PERIODES_CONJOINT = ("matin", "aprem")

def _ensure_conjoint(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS agenda_conjoint (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            commercial_id INTEGER NOT NULL REFERENCES agents(id),
            date_jour DATE NOT NULL,
            periode TEXT NOT NULL CHECK (periode IN ('matin','aprem')),
            UNIQUE(commercial_id, date_jour, periode)
        )
    """)
    # 07/11 user : 2e couleur = jours de congé (ex. 11 novembre) → colonne type
    cols = [r[1] for r in conn.execute("PRAGMA table_info(agenda_conjoint)")]
    if "type" not in cols:
        conn.execute("ALTER TABLE agenda_conjoint ADD COLUMN type TEXT NOT NULL DEFAULT 'travail'")


@router.get("/agenda", response_class=HTMLResponse)
async def call2_agenda(
    request: Request,
    commercial_id: int = Query(None),
    date: str = Query(None),
    agent=Depends(require_role("admin", "commercial")),
):
    try:
        target = date_cls.fromisoformat(date) if date else date_cls.today()
    except (ValueError, TypeError):
        target = date_cls.today()

    monday = target - timedelta(days=target.weekday())
    week_dates = [monday + timedelta(days=i) for i in range(7)]

    with get_db_ctx() as conn:
        commerciaux = conn.execute("""
            SELECT id, nom, prenom FROM agents
            WHERE role IN ('commercial','admin') AND actif=1
            ORDER BY nom
        """).fetchall()

        if not commercial_id and commerciaux:
            commercial_id = commerciaux[0]["id"]

        rdvs = []
        visites_list = []
        blocages_list = []
        rappels_list = []
        conjoint_set = {}
        if commercial_id:
            rdvs = conn.execute("""
                SELECT r.id as rdv_id, r.date_rdv, r.heure_rdv,
                       r.commentaire_call1, r.commentaire_commercial,
                       p.nom_agence, p.telephone, p.place_id, p.code_postal, p.ville,
                       a.nom_contact, a.prenom_contact, a.profil_tel_fixe, a.profil_tel_mobile,
                       ag.prenom || ' ' || ag.nom as call1_nom,
                       cp.statut_actuel as statut_cp
                FROM rdv r
                JOIN campagne_prospects cp ON cp.id = r.cp_id
                JOIN prospects p ON cp.prospect_id = p.id
                LEFT JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
                LEFT JOIN agents ag ON ag.id = r.agent_id
                WHERE r.commercial_id=?
                  AND r.date_rdv BETWEEN ? AND ?
            """, (commercial_id, week_dates[0].isoformat(), week_dates[6].isoformat())).fetchall()

            visites_list = conn.execute("""
                SELECT v.id as visite_id, v.date_visite, v.heure_visite,
                       v.motif, v.commentaire_commercial,
                       p.nom_agence, p.telephone, p.place_id, p.code_postal, p.ville,
                       a.nom_contact, a.prenom_contact, a.profil_tel_fixe, a.profil_tel_mobile,
                       cp.statut_actuel as statut_cp
                FROM visites v
                JOIN campagne_prospects cp ON cp.id = v.cp_id
                JOIN prospects p ON cp.prospect_id = p.id
                LEFT JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
                WHERE v.commercial_id=?
                  AND v.date_visite BETWEEN ? AND ?
            """, (commercial_id, week_dates[0].isoformat(), week_dates[6].isoformat())).fetchall()

            blocages_list = conn.execute("""
                SELECT date_blocage, heure FROM blocages
                WHERE commercial_id=? AND date_blocage BETWEEN ? AND ?
            """, (commercial_id, week_dates[0].isoformat(), week_dates[6].isoformat())).fetchall()

            _ensure_conjoint(conn)
            conjoint_set = {
                f"{r['date_jour']}|{r['periode']}": r['type'] for r in conn.execute(
                    "SELECT date_jour, periode, type FROM agenda_conjoint "
                    "WHERE commercial_id=? AND date_jour BETWEEN ? AND ?",
                    (commercial_id, week_dates[0].isoformat(), week_dates[6].isoformat()))
            }

            rappels_list = conn.execute("""
                SELECT cp.id as cp_id, p.nom_agence, p.telephone, p.place_id, p.code_postal, p.ville,
                       a.rappel_at, a.motif_rappel,
                       a.nom_contact, a.prenom_contact, a.profil_tel_fixe, a.profil_tel_mobile
                FROM campagne_prospects cp
                JOIN prospects p ON cp.prospect_id = p.id
                JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
                WHERE a.agent_rappel_id=? AND cp.statut_actuel='rappeler'
                  AND a.rappel_at BETWEEN ? AND ?
                ORDER BY a.rappel_at ASC
            """, (commercial_id, week_dates[0].isoformat(), week_dates[6].isoformat() + "T23:59")).fetchall()

    rdv_map     = {f"{r['date_rdv']}|{r['heure_rdv']}": dict(r) for r in rdvs}
    visite_map  = {f"{v['date_visite']}|{v['heure_visite']}": dict(v) for v in visites_list}
    blocage_set = {f"{b['date_blocage']}|{b['heure']}" for b in blocages_list}

    # Rappels (call1) affichés dans la même grille — créneau de 30 min, arrondi
    # au plus proche créneau existant puisque rappel_at est une heure libre.
    rappel_map = {}
    # 17/11 user : les rappels ont maintenant leur propre onglet (Call2 > Rappels) → on ne les affiche plus dans l'agenda.
    # Pour les remettre : supprimer la ligne suivante.
    rappels_list = []
    for r in rappels_list:
        if not r["rappel_at"] or "T" not in r["rappel_at"]:
            continue
        d_part, t_part = r["rappel_at"].split("T")
        h, m = t_part[:5].split(":")
        slot = f"{int(h):02d}:{'00' if int(m) < 30 else '30'}"
        if slot < HEURES_AGENDA[0]:
            slot = HEURES_AGENDA[0]
        elif slot > HEURES_AGENDA[-1]:
            slot = HEURES_AGENDA[-1]
        key = f"{d_part}|{slot}"
        entry = dict(r)
        entry["heure_reelle"] = t_part[:5]
        rappel_map.setdefault(key, []).append(entry)

    grid = {}
    for d in week_dates:
        ds = d.isoformat()
        grid[ds] = {}
        for h in HEURES_AGENDA:
            key = f"{ds}|{h}"
            rdv = rdv_map.get(key)
            visite = visite_map.get(key)
            bloque = key in blocage_set
            grid[ds][h] = {
                "libre": rdv is None and visite is None and not bloque,
                "rdv": rdv,
                "visite": visite,
                "bloque": bloque,
                "rappels": rappel_map.get(key, []),
            }

    return templates.TemplateResponse("call2_agenda.html", {
        "request": request,
        "agent": agent,
        "commerciaux": [dict(c) for c in commerciaux],
        "commercial_id": commercial_id,
        "week_dates": [d.isoformat() for d in week_dates],
        "jours": JOURS_FR,
        "heures": HEURES_AGENDA,
        "grid": grid,
        "semaine_debut": week_dates[0].isoformat(),
        "semaine_fin": week_dates[6].isoformat(),
        "prev_date": (monday - timedelta(days=7)).isoformat(),
        "next_date": (monday + timedelta(days=7)).isoformat(),
        "today_iso": date_cls.today().isoformat(),
        "conjoint": conjoint_set,
    })


@router.post("/agenda/conjoint")
async def basculer_conjoint(
    commercial_id: int = Form(...),
    date_jour: str = Form(...),
    periode: str = Form(...),
    agent=Depends(require_role("admin", "commercial")),
):
    # un commercial ne colore que SON agenda ; l'admin peut colorer celui de tous
    if agent["role"] != "admin" and agent["id"] != commercial_id:
        return JSONResponse({"ok": False, "error": "Accès refusé"}, status_code=403)
    if periode not in PERIODES_CONJOINT:
        return JSONResponse({"ok": False, "error": "Période invalide"}, status_code=400)
    try:
        date_jour = date_cls.fromisoformat(date_jour).isoformat()
    except (ValueError, TypeError):
        return JSONResponse({"ok": False, "error": "Date invalide"}, status_code=400)
    with get_db_ctx() as conn:
        _ensure_conjoint(conn)
        # cycle au clic : rien → travail (violet) → congé (2e couleur) → rien
        row = conn.execute(
            "SELECT type FROM agenda_conjoint WHERE commercial_id=? AND date_jour=? AND periode=?",
            (commercial_id, date_jour, periode)).fetchone()
        if row is None:
            conn.execute(
                "INSERT OR IGNORE INTO agenda_conjoint (commercial_id, date_jour, periode, type) VALUES (?,?,?,'travail')",
                (commercial_id, date_jour, periode))
            etat = "travail"
        elif row["type"] == "travail":
            conn.execute(
                "UPDATE agenda_conjoint SET type='conge' WHERE commercial_id=? AND date_jour=? AND periode=?",
                (commercial_id, date_jour, periode))
            etat = "conge"
        else:
            conn.execute(
                "DELETE FROM agenda_conjoint WHERE commercial_id=? AND date_jour=? AND periode=?",
                (commercial_id, date_jour, periode))
            etat = ""
    return JSONResponse({"ok": True, "etat": etat, "actif": etat == "travail"})


@router.post("/agenda/commenter")
async def commenter_rdv(
    rdv_id: int = Form(...),
    commentaire_commercial: str = Form(""),
    agent=Depends(require_role("admin", "commercial")),
):
    with get_db_ctx() as conn:
        conn.execute(
            "UPDATE rdv SET commentaire_commercial=? WHERE id=?",
            (commentaire_commercial or None, rdv_id)
        )
    return JSONResponse({"ok": True})


# 07/11 user « permets de faire évoluer le rappel au niveau des commentaires » :
# le commentaire (motif) du rappel devient modifiable depuis l'agenda, comme pour un RDV.
@router.post("/agenda/commenter-rappel")
async def commenter_rappel(
    cp_id: int = Form(...),
    motif_rappel: str = Form(""),
    agent=Depends(require_role("admin", "commercial")),
):
    with get_db_ctx() as conn:
        a = conn.execute("""
            SELECT a.id, a.agent_rappel_id FROM campagne_prospects cp
            JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            WHERE cp.id=? AND cp.statut_actuel='rappeler'
        """, (cp_id,)).fetchone()
        if not a:
            return JSONResponse({"ok": False, "error": "Rappel introuvable"}, status_code=404)
        # un commercial ne modifie que SES rappels ; l'admin peut tout modifier
        if agent["role"] != "admin" and a["agent_rappel_id"] != agent["id"]:
            return JSONResponse({"ok": False, "error": "Accès refusé"}, status_code=403)
        # 07/11 user : on AJOUTE à la suite avec la date (l'ancien texte est gardé)
        ajout = (motif_rappel or "").strip()
        if not ajout:
            return JSONResponse({"ok": False, "error": "Commentaire vide"}, status_code=400)
        from zoneinfo import ZoneInfo
        jour = datetime.now(ZoneInfo("Europe/Brussels")).strftime("%d/%m")
        ancien = (conn.execute("SELECT motif_rappel FROM appels WHERE id=?", (a["id"],)).fetchone()[0] or "").rstrip()
        nouveau = (ancien + "\n" if ancien else "") + f"— {jour} : {ajout}"
        conn.execute("UPDATE appels SET motif_rappel=? WHERE id=?", (nouveau, a["id"]))
    return JSONResponse({"ok": True, "motif": nouveau})


@router.post("/agenda/bloquer")
async def bloquer_creneau(
    commercial_id: int = Form(...),
    date_blocage: str = Form(...),
    heure: str = Form(...),
    agent=Depends(require_role("admin")),
):
    with get_db_ctx() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO blocages (commercial_id, date_blocage, heure) VALUES (?,?,?)",
            (commercial_id, date_blocage, heure)
        )
    return JSONResponse({"ok": True})


@router.post("/agenda/debloquer")
async def debloquer_creneau(
    commercial_id: int = Form(...),
    date_blocage: str = Form(...),
    heure: str = Form(...),
    agent=Depends(require_role("admin")),
):
    with get_db_ctx() as conn:
        conn.execute(
            "DELETE FROM blocages WHERE commercial_id=? AND date_blocage=? AND heure=?",
            (commercial_id, date_blocage, heure)
        )
    return JSONResponse({"ok": True})


@router.get("/bc-list", response_class=HTMLResponse)
async def bc_list(request: Request, agent=Depends(require_role("admin"))):
    with get_db_ctx() as conn:
        bcs = conn.execute("""
            SELECT cp.id as cp_id, p.id as prospect_id,
                   p.nom_agence, p.telephone, p.place_id, p.email, p.code_postal,
                   p.adresse, p.ville,
                   a.id as appel_id, a.date_appel, a.notes, a.pack_commande,
                   a.prix_base, a.code_promo, a.prix_final,
                   a.carte1_type, a.carte1_nb, a.carte2_type, a.carte2_nb, a.nb_cartes,
                   a.nom_contact, a.prenom_contact, a.fonction_contact,
                   a.profil_tel_fixe, a.profil_tel_mobile, a.adresse_livraison,
                   ag.prenom || ' ' || ag.nom as call1_nom
            FROM campagne_prospects cp
            JOIN prospects p ON cp.prospect_id = p.id
            JOIN appels a ON a.id = (SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            JOIN agents ag ON ag.id = cp.agent_id
            WHERE cp.statut_actuel = 'bc_ok'
            ORDER BY a.date_appel ASC
        """).fetchall()
    return templates.TemplateResponse("bc_list.html", {
        "request": request,
        "agent": agent,
        "bcs": [dict(b) for b in bcs],
        "today_iso": date_cls.today().isoformat(),
        "packs": PACKS,
        "codes_promo": CODES_PROMO,
        "modes_paiement": MODES_PAIEMENT,
    })


@router.get("/rdv-list", response_class=HTMLResponse)
async def rdv_list(request: Request, agent=Depends(require_role("admin"))):
    with get_db_ctx() as conn:
        rdvs = conn.execute("""
            SELECT
                r.id as rdv_id,
                COALESCE(r.date_rdv, DATE(a.rdv_at)) as date_rdv,
                COALESCE(r.heure_rdv, SUBSTR(a.rdv_at,12,5)) as heure_rdv,
                r.commentaire_call1, r.commentaire_commercial,
                p.id as prospect_id, p.nom_agence, p.telephone, p.place_id, p.email,
                p.code_postal, p.adresse, p.ville, p.google_rating, p.review_count, p.review_link,
                p.place_id, p.hellovecard_url,
                cp.id as cp_id,
                ag_call1.prenom || ' ' || ag_call1.nom as call1_nom,
                ag_com.prenom || ' ' || ag_com.nom as commercial_nom,
                a.nom_contact, a.prenom_contact, a.profil_tel_fixe, a.profil_tel_mobile,
                a.pack_commande, a.prix_final, a.notes
            FROM campagne_prospects cp
            JOIN prospects p ON p.id = cp.prospect_id
            LEFT JOIN rdv r ON r.cp_id = cp.id
            LEFT JOIN agents ag_com ON ag_com.id = r.commercial_id
            LEFT JOIN appels a ON a.id = (
                SELECT MAX(id) FROM appels WHERE campagne_prospect_id = cp.id
            )
            LEFT JOIN agents ag_call1 ON ag_call1.id = COALESCE(r.agent_id, cp.agent_id)
            WHERE cp.statut_actuel = 'rdv_pris'
            ORDER BY COALESCE(r.date_rdv, DATE(a.rdv_at)) ASC,
                     COALESCE(r.heure_rdv, SUBSTR(a.rdv_at,12,5)) ASC
        """).fetchall()
    return templates.TemplateResponse("rdv_list.html", {
        "request": request,
        "agent": agent,
        "rdvs": [dict(r) for r in rdvs],
        "today_iso": date_cls.today().isoformat(),
    })


@router.post("/sauvegarder")
async def sauvegarder_call2(
    request: Request,
    cp_id: int = Form(...),
    notes: str = Form(""),
    mode_paiement: str = Form(None),
    nom_agence: str = Form(""),
    telephone: str = Form(""),
    email: str = Form(""),
    adresse: str = Form(""),
    code_postal: str = Form(""),
    ville: str = Form(""),
    adresse_livraison: str = Form(""),
    pack_commande: str = Form(""),
    nb_cartes: str = Form(""),
    carte1_type: str = Form(""),
    carte1_nb: str = Form(""),
    carte2_type: str = Form(""),
    carte2_nb: str = Form(""),
    prix_base: str = Form(""),
    code_promo: str = Form("0"),
    prix_final: str = Form(""),
    agent=Depends(require_role("admin")),
):
    with get_db_ctx() as conn:
        cp = conn.execute("SELECT * FROM campagne_prospects WHERE id=?", (cp_id,)).fetchone()
        if not cp:
            return JSONResponse({"ok": False, "msg": "Fiche introuvable"})

        # Mettre à jour les coordonnées du prospect
        conn.execute("""
            UPDATE prospects SET
                nom_agence  = CASE WHEN ? != '' THEN ? ELSE nom_agence END,
                telephone   = CASE WHEN ? != '' THEN ? ELSE telephone END,
                email       = CASE WHEN ? != '' THEN ? ELSE email END,
                adresse     = CASE WHEN ? != '' THEN ? ELSE adresse END,
                code_postal = CASE WHEN ? != '' THEN ? ELSE code_postal END,
                ville       = CASE WHEN ? != '' THEN ? ELSE ville END
            WHERE id=?
        """, (
            nom_agence, nom_agence,
            telephone, telephone,
            email, email,
            adresse, adresse,
            code_postal, code_postal,
            ville, ville,
            cp["prospect_id"]
        ))

        # Mettre à jour le dernier appel (notes + pack + prix)
        prix_base_val  = float(prix_base)  if prix_base  and prix_base.strip()  else None
        prix_final_val = float(prix_final) if prix_final and prix_final.strip() else None
        code_promo_val = float(code_promo) if code_promo and code_promo.strip() else 0
        nb_cartes_val  = int(nb_cartes)    if nb_cartes  and nb_cartes.strip()  else None
        carte1_nb_val  = int(carte1_nb)    if carte1_nb  and carte1_nb.strip()  else None
        carte2_nb_val  = int(carte2_nb)    if carte2_nb  and carte2_nb.strip()  else None

        last_appel = conn.execute(
            "SELECT * FROM appels WHERE campagne_prospect_id=? ORDER BY id DESC LIMIT 1",
            (cp_id,)
        ).fetchone()

        if last_appel:
            conn.execute("""
                UPDATE appels SET
                    notes=?,
                    mode_paiement=CASE WHEN ? IS NOT NULL THEN ? ELSE mode_paiement END,
                    pack_commande=CASE WHEN ? != '' THEN ? ELSE pack_commande END,
                    nb_cartes=CASE WHEN ? IS NOT NULL THEN ? ELSE nb_cartes END,
                    carte1_type=CASE WHEN ? != '' THEN ? ELSE carte1_type END,
                    carte1_nb=CASE WHEN ? IS NOT NULL THEN ? ELSE carte1_nb END,
                    carte2_type=CASE WHEN ? != '' THEN ? ELSE carte2_type END,
                    carte2_nb=CASE WHEN ? IS NOT NULL THEN ? ELSE carte2_nb END,
                    prix_base=CASE WHEN ? IS NOT NULL THEN ? ELSE prix_base END,
                    code_promo=?, prix_final=CASE WHEN ? IS NOT NULL THEN ? ELSE prix_final END,
                    adresse_livraison=CASE WHEN ? != '' THEN ? ELSE adresse_livraison END
                WHERE id=?
            """, (
                notes or last_appel["notes"],
                mode_paiement, mode_paiement,
                pack_commande, pack_commande,
                nb_cartes_val, nb_cartes_val,
                carte1_type, carte1_type,
                carte1_nb_val, carte1_nb_val,
                carte2_type, carte2_type,
                carte2_nb_val, carte2_nb_val,
                prix_base_val, prix_base_val,
                code_promo_val,
                prix_final_val, prix_final_val,
                adresse_livraison, adresse_livraison,
                last_appel["id"]
            ))

    return JSONResponse({"ok": True})


@router.post("/envoyer-confirmation-rdv")
async def envoyer_confirmation_rdv(
    request: Request,
    prospect_id: int = Form(...),
    email_to: str = Form(default=""),
    message: str = Form(default=""),
    agent=Depends(require_role("admin")),
):
    with get_db_ctx() as conn:
        prospect = conn.execute("SELECT * FROM prospects WHERE id=?", (prospect_id,)).fetchone()
        config = {r["cle"]: r["valeur"] for r in
                  conn.execute("SELECT cle, valeur FROM configuration").fetchall()}

    dest = email_to.strip() or (prospect["email"] if prospect else "")
    if not prospect or not dest:
        return JSONResponse({"ok": False, "msg": "Pas d'email pour ce prospect"})

    subject = f"Confirmation de votre rendez-vous — {prospect['nom_agence']}"
    body = message.strip()
    if not body:
        hv_url = prospect["hellovecard_url"] or "https://hellovecard.com"
        body = (
            f"Bonjour,\n\n"
            f"Nous confirmons votre rendez-vous.\n\n"
            f"Voici également votre carte de visite digitale HelloVecard :\n{hv_url}\n\n"
            f"Cordialement,\nL'équipe HelloVecard"
        )

    try:
        from routers.call1 import _send_email
        _send_email(config, dest, subject, body)
        log_action(agent["id"], "confirmation_rdv_envoyee", get_ip(request),
                   prospect_id=prospect_id,
                   nom_agence=prospect["nom_agence"] if prospect else None,
                   details=dest)
        return JSONResponse({"ok": True, "msg": "Confirmation envoyée"})
    except Exception as e:
        return JSONResponse({"ok": False, "msg": str(e)})


@router.post("/agenda/deplacer")
async def deplacer_rdv(
    rdv_id: int = Form(...),
    date_rdv: str = Form(...),
    heure_rdv: str = Form(...),
    agent=Depends(require_role("admin")),
):
    with get_db_ctx() as conn:
        rdv = conn.execute("SELECT * FROM rdv WHERE id=?", (rdv_id,)).fetchone()
        if not rdv:
            return JSONResponse({"ok": False, "msg": "RDV introuvable"})
        conflit = conn.execute(
            "SELECT id FROM rdv WHERE commercial_id=? AND date_rdv=? AND heure_rdv=? AND id!=?",
            (rdv["commercial_id"], date_rdv, heure_rdv, rdv_id)
        ).fetchone()
        if conflit:
            return JSONResponse({"ok": False, "msg": "Créneau déjà occupé"})
        conn.execute(
            "UPDATE rdv SET date_rdv=?, heure_rdv=? WHERE id=?",
            (date_rdv, heure_rdv, rdv_id)
        )
    return JSONResponse({"ok": True})


@router.post("/agenda/supprimer-rdv")
async def supprimer_rdv(
    rdv_id: int = Form(...),
    agent=Depends(require_role("admin")),
):
    with get_db_ctx() as conn:
        rdv = conn.execute("SELECT cp_id FROM rdv WHERE id=?", (rdv_id,)).fetchone()
        if not rdv:
            return JSONResponse({"ok": False, "error": "RDV introuvable"})
        conn.execute("DELETE FROM rdv WHERE id=?", (rdv_id,))
        conn.execute(
            "UPDATE campagne_prospects SET statut_actuel='rappeler' WHERE id=?",
            (rdv["cp_id"],)
        )
    return JSONResponse({"ok": True})


@router.post("/agenda/marquer-vendu")
async def marquer_vendu(
    rdv_id: int = Form(...),
    agent=Depends(require_role("admin")),
):
    with get_db_ctx() as conn:
        rdv = conn.execute("SELECT cp_id FROM rdv WHERE id=?", (rdv_id,)).fetchone()
        if not rdv:
            return JSONResponse({"ok": False, "error": "RDV introuvable"})
        cp = conn.execute(
            "SELECT prospect_id FROM campagne_prospects WHERE id=?", (rdv["cp_id"],)
        ).fetchone()
        conn.execute(
            "UPDATE campagne_prospects SET statut_actuel='paiement_recu' WHERE id=?",
            (rdv["cp_id"],)
        )
        if cp:
            conn.execute("""
                INSERT INTO appels (prospect_id, campagne_prospect_id, agent_id, statut)
                VALUES (?, ?, ?, 'paiement_recu')
            """, (cp["prospect_id"], rdv["cp_id"], agent["id"]))
    return JSONResponse({"ok": True})


@router.post("/agenda/refuser-rdv")
async def refuser_rdv(
    rdv_id: int = Form(...),
    agent=Depends(require_role("admin")),
):
    with get_db_ctx() as conn:
        rdv = conn.execute("SELECT cp_id FROM rdv WHERE id=?", (rdv_id,)).fetchone()
        if not rdv:
            return JSONResponse({"ok": False, "error": "RDV introuvable"})
        cp = conn.execute(
            "SELECT prospect_id FROM campagne_prospects WHERE id=?", (rdv["cp_id"],)
        ).fetchone()
        conn.execute("DELETE FROM rdv WHERE id=?", (rdv_id,))
        conn.execute(
            "UPDATE campagne_prospects SET statut_actuel='pas_interesse' WHERE id=?",
            (rdv["cp_id"],)
        )
        if cp:
            conn.execute("""
                INSERT INTO appels (prospect_id, campagne_prospect_id, agent_id, statut)
                VALUES (?, ?, ?, 'pas_interesse')
            """, (cp["prospect_id"], rdv["cp_id"], agent["id"]))
    return JSONResponse({"ok": True})


@router.post("/agenda/refuser-rappel")
async def refuser_rappel(
    cp_id: int = Form(...),
    agent=Depends(require_role("admin")),
):
    with get_db_ctx() as conn:
        cp = conn.execute(
            "SELECT prospect_id FROM campagne_prospects WHERE id=?", (cp_id,)
        ).fetchone()
        if not cp:
            return JSONResponse({"ok": False, "msg": "Fiche introuvable"})
        conn.execute(
            "UPDATE campagne_prospects SET statut_actuel='pas_interesse' WHERE id=?",
            (cp_id,)
        )
        conn.execute("""
            INSERT INTO appels (prospect_id, campagne_prospect_id, agent_id, statut)
            VALUES (?, ?, ?, 'pas_interesse')
        """, (cp["prospect_id"], cp_id, agent["id"]))
    return JSONResponse({"ok": True})


@router.post("/agenda/deplacer-rappel")
async def deplacer_rappel(
    cp_id: int = Form(...),
    date_rappel: str = Form(...),
    heure_rappel: str = Form(...),
    agent=Depends(require_role("admin")),
):
    with get_db_ctx() as conn:
        last = conn.execute(
            "SELECT id FROM appels WHERE campagne_prospect_id=? ORDER BY id DESC LIMIT 1",
            (cp_id,)
        ).fetchone()
        if not last:
            return JSONResponse({"ok": False, "msg": "Fiche introuvable"})
        conn.execute(
            "UPDATE appels SET rappel_at=? WHERE id=?",
            (f"{date_rappel}T{heure_rappel}:00", last["id"])
        )
    return JSONResponse({"ok": True})


@router.get("/rappel-list", response_class=HTMLResponse)
async def rappel_list(request: Request, agent=Depends(require_role("admin"))):
    with get_db_ctx() as conn:
        rappels = conn.execute("""
            SELECT
                cp.id as cp_id,
                p.id as prospect_id, p.nom_agence, p.telephone, p.place_id, p.email, p.code_postal,
                a.rappel_at, a.notes, a.motif_rappel, a.commentaire_call1, a.pack_commande, a.prix_final,
                a.nom_contact, a.prenom_contact,
                a.profil_tel_fixe, a.profil_tel_mobile,
                ag.prenom || ' ' || ag.nom as call1_nom
            FROM campagne_prospects cp
            JOIN prospects p ON p.id = cp.prospect_id
            LEFT JOIN appels a ON a.id = (
                SELECT MAX(id) FROM appels WHERE campagne_prospect_id = cp.id
            )
            LEFT JOIN agents ag ON ag.id = cp.agent_id
            WHERE cp.statut_actuel = 'rappeler'
            ORDER BY a.rappel_at ASC NULLS LAST
        """).fetchall()
    rappels = [dict(r) for r in rappels]
    # 17/11 user : un rappel déplacé crée un nouvel appel → l'ancien commentaire disparaissait de l'écran.
    # On joint les commentaires des appels PRÉCÉDENTS de la fiche (du plus récent au plus ancien).
    with get_db_ctx() as conn:
        for r in rappels:
            anciens = conn.execute("""
                SELECT a.date_appel, a.motif_rappel, a.notes, a.commentaire_call1
                FROM appels a
                WHERE a.campagne_prospect_id = ?
                  AND a.id <> (SELECT MAX(id) FROM appels WHERE campagne_prospect_id = ?)
                ORDER BY a.id DESC
            """, (r["cp_id"], r["cp_id"])).fetchall()
            textes = []
            for a in anciens:
                t = " · ".join(x.strip() for x in (a["motif_rappel"], a["notes"], a["commentaire_call1"]) if x and x.strip())
                if t:
                    d = (a["date_appel"] or "")[:16]
                    d = (d[8:10] + "/" + d[5:7] + " " + d[11:16]) if len(d) >= 16 else ""
                    textes.append((d + " : " if d else "") + t)
            r["historique"] = textes
    return templates.TemplateResponse("rappel_list.html", {
        "request": request,
        "agent": agent,
        "rappels": rappels,
        "today_iso": date_cls.today().isoformat(),
    })


@router.get("/recap", response_class=HTMLResponse)
async def call2_recap(request: Request, agent=Depends(require_role("admin"))):
    with get_db_ctx() as conn:
        stats = {}
        stats["paiements_recus"] = conn.execute("""
            SELECT COALESCE(SUM(a.prix_final),0) as total, COUNT(*) as nb
            FROM campagne_prospects cp
            JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            WHERE cp.statut_actuel='paiement_recu'
        """).fetchone()

        stats["bc_en_attente"] = conn.execute("""
            SELECT COALESCE(SUM(a.prix_final),0) as total, COUNT(*) as nb
            FROM campagne_prospects cp
            JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            WHERE cp.statut_actuel='bc_ok'
        """).fetchone()

        stats["ca_encaisse"] = conn.execute("""
            SELECT COALESCE(SUM(a.prix_final),0) as total
            FROM campagne_prospects cp
            JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            WHERE cp.statut_actuel IN ('paiement_recu','en_attente_photos','profils_crees','dossier_termine')
        """).fetchone()

        par_mode = conn.execute("""
            SELECT a.mode_paiement, COUNT(*) as nb, COALESCE(SUM(a.prix_final),0) as total
            FROM campagne_prospects cp
            JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            WHERE cp.statut_actuel IN ('paiement_recu','en_attente_photos','profils_crees','dossier_termine')
            AND a.mode_paiement IS NOT NULL
            GROUP BY a.mode_paiement
        """).fetchall()

        recent = conn.execute("""
            SELECT p.nom_agence, a.nom_contact, a.prenom_contact, a.pack_commande,
                   a.prix_final, a.mode_paiement, a.date_appel,
                   ag.prenom || ' ' || ag.nom as agent_nom
            FROM campagne_prospects cp
            JOIN prospects p ON cp.prospect_id=p.id
            JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            JOIN agents ag ON ag.id=cp.agent_id
            WHERE cp.statut_actuel IN ('paiement_recu','en_attente_photos','profils_crees','dossier_termine')
            ORDER BY a.date_appel DESC
            LIMIT 20
        """).fetchall()

    return templates.TemplateResponse("call2_recap.html", {
        "request": request,
        "agent": agent,
        "stats": {
            "paiements_recus": dict(stats["paiements_recus"]),
            "bc_en_attente": dict(stats["bc_en_attente"]),
            "ca_encaisse": dict(stats["ca_encaisse"]),
        },
        "par_mode": [dict(r) for r in par_mode],
        "recent": [dict(r) for r in recent],
    })
