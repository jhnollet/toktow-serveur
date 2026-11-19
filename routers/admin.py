from fastapi import APIRouter, Request, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from auth import require_role, hash_password
from database import get_db_ctx
from datetime import datetime, date
import sqlite3

router = APIRouter()
templates = Jinja2Templates(directory="templates")


# ---- RECAP JOHN ----
@router.get("/recap-john", response_class=HTMLResponse)
async def recap_john(request: Request, section: str = "call1", agent=Depends(require_role("admin"))):
    with get_db_ctx() as conn:
        equipes = conn.execute("SELECT * FROM equipes ORDER BY nom").fetchall()
        equipes_data = []

        for eq in equipes:
            agents_eq = conn.execute(
                "SELECT * FROM agents WHERE equipe_id=? AND role='agent' AND actif=1",
                (eq["id"],)
            ).fetchall()

            agents_stats = []
            for ag in agents_eq:
                from routers.call1 import _get_recap_stats
                s = _get_recap_stats(ag["id"], conn)
                s["agent"] = dict(ag)
                agents_stats.append(s)

            totaux = {
                "recues": sum(s["recues"] for s in agents_stats),
                "rdv": sum(s["rdv"] for s in agents_stats),
                "bc": sum(s["bc"] for s in agents_stats),
                "ca": sum(s["ca"] for s in agents_stats),
                "nb_profils": sum(s["nb_profils"] for s in agents_stats),
                "total_promo": sum(s["total_promo"] for s in agents_stats),
                "refus": sum(s["refus"] for s in agents_stats),
            }
            equipes_data.append({
                "equipe": dict(eq),
                "agents": agents_stats,
                "totaux": totaux,
            })

        global_totaux = {
            "recues": sum(e["totaux"]["recues"] for e in equipes_data),
            "rdv": sum(e["totaux"]["rdv"] for e in equipes_data),
            "bc": sum(e["totaux"]["bc"] for e in equipes_data),
            "ca": sum(e["totaux"]["ca"] for e in equipes_data),
            "nb_profils": sum(e["totaux"]["nb_profils"] for e in equipes_data),
            "refus": sum(e["totaux"]["refus"] for e in equipes_data),
        }

        stock_stats = {
            "total": conn.execute("SELECT COUNT(*) as c FROM prospects").fetchone()["c"],
            "non_ok": conn.execute("SELECT COUNT(*) as c FROM prospects WHERE statut_email='non_ok_envoi_mail'").fetchone()["c"],
            "ok": conn.execute("SELECT COUNT(*) as c FROM prospects WHERE statut_email='ok_envoi_mail'").fetchone()["c"],
            "garage": conn.execute("SELECT COUNT(*) as c FROM prospects WHERE garage=TRUE").fetchone()["c"],
        }

        commissions = []
        all_agents = conn.execute(
            "SELECT * FROM agents WHERE role='agent' AND actif=1 ORDER BY nom"
        ).fetchall()
        for ag in all_agents:
            from routers.call1 import _get_recap_stats
            s = _get_recap_stats(ag["id"], conn)
            commissions.append({
                "agent": dict(ag),
                "ca": s["ca"],
                "taux": s["taux_commission"],
                "commission": s["commission"],
            })

        superviseurs = conn.execute(
            "SELECT * FROM agents WHERE role='superviseur' AND actif=1"
        ).fetchall()
        sup_commissions = []
        for sup in superviseurs:
            team_agents = conn.execute(
                "SELECT * FROM agents WHERE equipe_id=(SELECT equipe_id FROM agents WHERE id=?) AND role='agent'",
                (sup["id"],)
            ).fetchall()
            total_sup_commission = 0
            for ag in team_agents:
                from routers.call1 import _get_recap_stats
                s = _get_recap_stats(ag["id"], conn)
                ca = s["ca"]
                if ca <= 1000:
                    taux_sup = 0.05
                elif ca <= 2000:
                    taux_sup = 0.06
                elif ca <= 3000:
                    taux_sup = 0.07
                elif ca <= 4000:
                    taux_sup = 0.08
                else:
                    taux_sup = 0.10
                total_sup_commission += ca * taux_sup
            sup_commissions.append({
                "superviseur": dict(sup),
                "commission": round(total_sup_commission, 2),
            })

        # Préparation des dossiers démo (personnes au rôle « preparateur ») : dossiers PRÊTS par jour / semaine / mois / total
        from datetime import timedelta
        auj = date.today(); lundi = auj - timedelta(days=auj.weekday()); debut_mois = auj.replace(day=1)
        tr = conn.execute("SELECT valeur FROM configuration WHERE cle='tarif_dossier'").fetchone()
        tarif_dossier = float(tr["valeur"]) if tr else 0.0
        preparation = []
        for pr in conn.execute("SELECT * FROM agents WHERE role='preparateur' AND actif=1 ORDER BY prenom").fetchall():
            def nb(depuis=None):
                if depuis: return conn.execute("SELECT COUNT(*) n FROM dossier_demo WHERE pret_par=? AND date(pret_le)>=?", (pr["id"], depuis.isoformat())).fetchone()["n"]
                return conn.execute("SELECT COUNT(*) n FROM dossier_demo WHERE pret_par=? AND pret_le IS NOT NULL", (pr["id"],)).fetchone()["n"]
            ce_mois = nb(debut_mois)
            preparation.append({"agent": dict(pr), "jour": conn.execute("SELECT COUNT(*) n FROM dossier_demo WHERE pret_par=? AND date(pret_le)=?", (pr["id"], auj.isoformat())).fetchone()["n"],
                                "semaine": nb(lundi), "mois": ce_mois, "total": nb(),
                                "plats": conn.execute("SELECT COUNT(*) n FROM dossier_plats x JOIN dossier_demo d ON d.id=x.dossier_id WHERE d.maj_par=?", (pr["id"],)).fetchone()["n"],
                                "montant_mois": round(ce_mois * tarif_dossier, 2)})

        # Données GARAGE pour le dashboard
        garage_data = conn.execute("""
            SELECT p.id, p.nom_agence, p.ville, p.telephone, p.email,
                   p.garage_date_entree,
                   ag.prenom || ' ' || ag.nom as agent_origine,
                   cp.statut_actuel, cp.agent_id as agent_actuel_id,
                   ag2.prenom || ' ' || ag2.nom as agent_actuel_nom
            FROM prospects p
            LEFT JOIN agents ag ON ag.id = p.agent_origine_id
            LEFT JOIN campagne_prospects cp ON cp.prospect_id = p.id
                AND cp.id = (SELECT MAX(id) FROM campagne_prospects WHERE prospect_id=p.id)
            LEFT JOIN agents ag2 ON ag2.id = cp.agent_id
            WHERE p.garage = TRUE
            ORDER BY p.garage_date_entree ASC
        """).fetchall()

        agents_actifs = conn.execute(
            "SELECT * FROM agents WHERE role IN ('agent','superviseur') AND actif=1 ORDER BY nom"
        ).fetchall()

    return templates.TemplateResponse("recap_john.html", {
        "request": request,
        "agent": agent,
        "equipes_data": equipes_data,
        "global_totaux": global_totaux,
        "stock_stats": stock_stats,
        "commissions": commissions,
        "sup_commissions": sup_commissions,
        "preparation": preparation,
        "tarif_dossier": tarif_dossier,
        "garage_data": [dict(r) for r in garage_data],
        "agents_actifs": [dict(a) for a in agents_actifs],
        "section": section,
    })


# ---- GESTION ----
@router.get("/gestion", response_class=HTMLResponse)
async def gestion(request: Request, agent=Depends(require_role("admin", "superviseur"))):
    with get_db_ctx() as conn:
        equipes = conn.execute("SELECT * FROM equipes ORDER BY nom").fetchall()
        agents = conn.execute("""
            SELECT a.*, e.nom as equipe_nom FROM agents a
            LEFT JOIN equipes e ON e.id=a.equipe_id
            ORDER BY a.nom
        """).fetchall()
        campagnes_raw = conn.execute("SELECT * FROM campagnes ORDER BY created_at DESC").fetchall()
        config = {row["cle"]: row["valeur"] for row in
                  conn.execute("SELECT cle, valeur FROM configuration").fetchall()}

        campagnes = []
        for c in campagnes_raw:
            cid = c["id"]
            stats = conn.execute("""
                SELECT
                    COUNT(*) as total,
                    SUM(CASE WHEN cp.statut_actuel='a_appeler'
                             AND p.statut_email='ok_envoi_mail' THEN 1 ELSE 0 END) as a_appeler,
                    SUM(CASE WHEN cp.statut_actuel='ajoute' THEN 1 ELSE 0 END) as ajoute,
                    SUM(CASE WHEN cp.statut_actuel='messagerie' THEN 1 ELSE 0 END) as repondeur,
                    SUM(CASE WHEN cp.statut_actuel='pas_repondu' THEN 1 ELSE 0 END) as ss_reponse,
                    SUM(CASE WHEN cp.statut_actuel='rappeler' THEN 1 ELSE 0 END) as rappels,
                    SUM(CASE WHEN cp.statut_actuel='rdv_pris' THEN 1 ELSE 0 END) as rdv,
                    SUM(CASE WHEN cp.statut_actuel IN ('bc_ok','paiement_recu',
                        'en_attente_photos','profils_crees','dossier_termine') THEN 1 ELSE 0 END) as bc,
                    SUM(CASE WHEN cp.statut_actuel='pas_interesse' THEN 1 ELSE 0 END) as refus,
                    SUM(CASE WHEN cp.statut_actuel='hors_cible' THEN 1 ELSE 0 END) as hors_cible,
                    SUM(CASE WHEN cp.statut_actuel='liste_noire' THEN 1 ELSE 0 END) as liste_noire,
                    SUM(CASE WHEN cp.statut_actuel='vendu' THEN 1 ELSE 0 END) as vendu,
                    SUM(CASE WHEN cp.statut_actuel='eloise' THEN 1 ELSE 0 END) as eloise
                FROM campagne_prospects cp
                JOIN prospects p ON cp.prospect_id = p.id
                WHERE cp.campagne_id = ?
            """, (cid,)).fetchone()
            ca = conn.execute("""
                SELECT COALESCE(SUM(a.prix_final), 0) as ca
                FROM appels a
                JOIN campagne_prospects cp ON cp.id = a.campagne_prospect_id
                WHERE cp.campagne_id = ? AND a.statut = 'bc_ok'
            """, (cid,)).fetchone()["ca"]
            equipes_c = conn.execute("""
                SELECT e.id, e.nom FROM equipes e
                JOIN campagne_equipes ce ON ce.equipe_id = e.id
                WHERE ce.campagne_id = ?
            """, (cid,)).fetchall()
            agents_c = conn.execute("""
                SELECT ag.id, ag.nom, ag.prenom FROM agents ag
                JOIN campagne_agents ca ON ca.agent_id = ag.id
                WHERE ca.campagne_id = ?
            """, (cid,)).fetchall()
            row = dict(c)
            row["stats"] = {k: (v or 0) for k, v in dict(stats).items()}
            row["stats"]["ca"] = ca
            row["stats"]["dispo"] = (row["stats"]["a_appeler"] or 0) + (row["stats"]["ss_reponse"] or 0)
            row["equipes_assignees"] = [dict(e) for e in equipes_c]
            row["agents_assignes"] = [dict(a) for a in agents_c]
            campagnes.append(row)

        agents_call1 = conn.execute("""
            SELECT id, nom, prenom FROM agents
            WHERE role IN ('agent','superviseur') AND actif=1 ORDER BY nom
        """).fetchall()

        # Supervision : stats par agent × campagne
        rows_sup = conn.execute("""
            SELECT ag.id as agent_id, ag.prenom, ag.nom, ag.actif, c.id as campagne_id, c.nom as campagne_nom,
                SUM(CASE WHEN cp.statut_actuel='messagerie'    THEN 1 ELSE 0 END) as repondeur,
                SUM(CASE WHEN cp.statut_actuel='pas_repondu'   THEN 1 ELSE 0 END) as ss_reponse,
                SUM(CASE WHEN cp.statut_actuel='rappeler'      THEN 1 ELSE 0 END) as rappels,
                SUM(CASE WHEN cp.statut_actuel='rdv_pris'      THEN 1 ELSE 0 END) as rdv,
                SUM(CASE WHEN cp.statut_actuel IN ('bc_ok','paiement_recu',
                    'en_attente_photos','profils_crees','dossier_termine') THEN 1 ELSE 0 END) as bc,
                SUM(CASE WHEN cp.statut_actuel='pas_interesse' THEN 1 ELSE 0 END) as refus,
                SUM(CASE WHEN cp.statut_actuel='hors_cible'    THEN 1 ELSE 0 END) as hors_cible,
                SUM(CASE WHEN cp.statut_actuel='vendu'         THEN 1 ELSE 0 END) as vendu,
                COUNT(*) as total
            FROM agents ag
            JOIN campagne_prospects cp ON cp.agent_id = ag.id
            JOIN campagnes c ON c.id = cp.campagne_id
            WHERE ag.role IN ('agent','superviseur','admin')
            GROUP BY ag.id, c.id
            ORDER BY ag.nom, ag.prenom, c.created_at DESC
        """).fetchall()

        # Regrouper par agent
        supervision = {}
        for r in rows_sup:
            aid = r["agent_id"]
            if aid not in supervision:
                supervision[aid] = {
                    "id": aid, "prenom": r["prenom"], "nom": r["nom"], "actif": r["actif"],
                    "campagnes": [],
                    "totaux": {"repondeur":0,"ss_reponse":0,"rappels":0,"rdv":0,"bc":0,"refus":0,"hors_cible":0,"vendu":0,"total":0}
                }
            camp_row = {k: r[k] for k in ("campagne_nom","repondeur","ss_reponse","rappels","rdv","bc","refus","hors_cible","vendu","total")}
            supervision[aid]["campagnes"].append(camp_row)
            for k in ("repondeur","ss_reponse","rappels","rdv","bc","refus","hors_cible","vendu","total"):
                supervision[aid]["totaux"][k] += r[k] or 0
        supervision_list = list(supervision.values())

    return templates.TemplateResponse("gestion.html", {
        "request": request,
        "agent": agent,
        "equipes": [dict(e) for e in equipes],
        "agents": [dict(a) for a in agents],
        "agents_call1": [dict(a) for a in agents_call1],
        "campagnes": campagnes,
        "config": config,
        "supervision": supervision_list,
    })


# ---- EQUIPES ----
@router.post("/gestion/equipe/creer")
async def creer_equipe(
    code_equipe: str = Form(...),
    nom: str = Form(...),
    responsable: str = Form(""),
    agent=Depends(require_role("admin")),
):
    try:
        with get_db_ctx() as conn:
            conn.execute(
                "INSERT INTO equipes (code_equipe, nom, responsable) VALUES (?,?,?)",
                (code_equipe.upper(), nom, responsable)
            )
    except sqlite3.IntegrityError:
        return RedirectResponse(url="/gestion?erreur=code_equipe_existe", status_code=303)
    return RedirectResponse(url="/gestion", status_code=303)


@router.post("/gestion/equipe/supprimer")
async def supprimer_equipe(
    equipe_id: int = Form(...),
    agent=Depends(require_role("admin")),
):
    with get_db_ctx() as conn:
        conn.execute("DELETE FROM equipes WHERE id=?", (equipe_id,))
    return RedirectResponse(url="/gestion", status_code=303)


# ---- AGENTS ----
@router.post("/gestion/agent/creer")
async def creer_agent(
    nom: str = Form(...),
    prenom: str = Form(...),
    email: str = Form(...),
    mot_de_passe: str = Form(...),
    role: str = Form(...),
    langue: str = Form("fr"),
    equipe_id: str = Form(""),
    agent=Depends(require_role("admin")),
):
    hashed = hash_password(mot_de_passe)
    eq_id = int(equipe_id) if equipe_id else None
    with get_db_ctx() as conn:
        conn.execute("""
            INSERT INTO agents (nom, prenom, email, mot_de_passe, role, langue, equipe_id)
            VALUES (?,?,?,?,?,?,?)
        """, (nom, prenom, email, hashed, role, langue, eq_id))
    return RedirectResponse(url="/gestion", status_code=303)


@router.post("/gestion/agent/modifier")
async def modifier_agent(
    agent_id: int = Form(...),
    nom: str = Form(...),
    prenom: str = Form(...),
    email: str = Form(...),
    role: str = Form(...),
    langue: str = Form("fr"),
    equipe_id: str = Form(""),
    mot_de_passe: str = Form(""),
    actif: int = Form(1),
    agent=Depends(require_role("admin")),
):
    eq_id = int(equipe_id) if equipe_id else None
    with get_db_ctx() as conn:
        if mot_de_passe:
            hashed = hash_password(mot_de_passe)
            conn.execute("""
                UPDATE agents SET nom=?,prenom=?,email=?,role=?,langue=?,equipe_id=?,mot_de_passe=?,actif=?
                WHERE id=?
            """, (nom, prenom, email, role, langue, eq_id, hashed, actif, agent_id))
        else:
            conn.execute("""
                UPDATE agents SET nom=?,prenom=?,email=?,role=?,langue=?,equipe_id=?,actif=?
                WHERE id=?
            """, (nom, prenom, email, role, langue, eq_id, actif, agent_id))
    return RedirectResponse(url="/gestion", status_code=303)


# ---- CAMPAGNES ----
@router.post("/gestion/campagne/creer")
async def creer_campagne(
    nom: str = Form(...),
    description: str = Form(""),
    fiches_par_jour: int = Form(30),
    agent=Depends(require_role("admin", "superviseur")),
):
    with get_db_ctx() as conn:
        conn.execute("""
            INSERT INTO campagnes (nom, description, fiches_par_jour)
            VALUES (?,?,?)
        """, (nom, description, fiches_par_jour))
    return RedirectResponse(url="/gestion", status_code=303)


@router.post("/gestion/campagne/modifier")
async def modifier_campagne(
    campagne_id: int = Form(...),
    nom: str = Form(...),
    description: str = Form(""),
    statut: str = Form("active"),
    fiches_par_jour: int | None = Form(None),
    agent=Depends(require_role("admin", "superviseur")),
):
    # 07/11 user « changer le nom d'une campagne » : le formulaire n'envoie pas
    # fiches_par_jour → on GARDE la valeur existante (avant : remise à 30 à chaque modif)
    nom = (nom or "").strip()
    if not nom:
        return RedirectResponse(url="/gestion#campagnes", status_code=303)
    if statut not in ("active", "inactive"):
        statut = "active"
    with get_db_ctx() as conn:
        conn.execute("""
            UPDATE campagnes SET nom=?,description=?,statut=?,
                   fiches_par_jour=COALESCE(?, fiches_par_jour)
            WHERE id=?
        """, (nom[:200], description, statut, fiches_par_jour, campagne_id))
    return RedirectResponse(url="/gestion#campagnes", status_code=303)


@router.post("/gestion/agent/supprimer")
async def supprimer_agent(
    agent_id: int = Form(...),
    agent=Depends(require_role("admin")),
):
    with get_db_ctx() as conn:
        conn.execute("DELETE FROM agents WHERE id=?", (agent_id,))
    return RedirectResponse(url="/gestion#agents", status_code=303)


@router.post("/gestion/campagne/supprimer")
async def supprimer_campagne(
    campagne_id: int = Form(...),
    agent=Depends(require_role("admin", "superviseur")),
):
    with get_db_ctx() as conn:
        conn.execute("UPDATE agents SET campagne_active_id=NULL WHERE campagne_active_id=?", (campagne_id,))
        conn.execute("DELETE FROM verrous WHERE cp_id IN (SELECT id FROM campagne_prospects WHERE campagne_id=?)", (campagne_id,))
        conn.execute("DELETE FROM rdv WHERE cp_id IN (SELECT id FROM campagne_prospects WHERE campagne_id=?)", (campagne_id,))
        conn.execute("DELETE FROM appels WHERE campagne_prospect_id IN (SELECT id FROM campagne_prospects WHERE campagne_id=?)", (campagne_id,))
        conn.execute("DELETE FROM campagne_agents WHERE campagne_id=?", (campagne_id,))
        conn.execute("DELETE FROM campagne_equipes WHERE campagne_id=?", (campagne_id,))
        conn.execute("DELETE FROM campagne_prospects WHERE campagne_id=?", (campagne_id,))
        conn.execute("DELETE FROM campagnes WHERE id=?", (campagne_id,))
    return RedirectResponse(url="/gestion#campagnes", status_code=303)


@router.post("/gestion/campagne/assigner-equipe")
async def assigner_equipe_campagne(
    campagne_id: int = Form(...),
    equipe_id: int = Form(...),
    agent=Depends(require_role("admin", "superviseur")),
):
    with get_db_ctx() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO campagne_equipes (campagne_id, equipe_id)
            VALUES (?,?)
        """, (campagne_id, equipe_id))
    return RedirectResponse(url="/gestion#campagnes", status_code=303)


@router.post("/gestion/campagne/retirer-equipe")
async def retirer_equipe_campagne(
    campagne_id: int = Form(...),
    equipe_id: int = Form(...),
    agent=Depends(require_role("admin", "superviseur")),
):
    with get_db_ctx() as conn:
        conn.execute(
            "DELETE FROM campagne_equipes WHERE campagne_id=? AND equipe_id=?",
            (campagne_id, equipe_id)
        )
        # Reset la campagne active des agents de cette équipe qui l'avaient sélectionnée
        # (sinon ils continuent à voir ses fiches/répondeurs après le retrait)
        conn.execute(
            "UPDATE agents SET campagne_active_id=NULL WHERE equipe_id=? AND campagne_active_id=?",
            (equipe_id, campagne_id)
        )
    return RedirectResponse(url="/gestion#campagnes", status_code=303)


# ---- SUPERVISEUR : créer agent ----
@router.post("/superviseur/creer-agent")
async def superviseur_creer_agent(
    nom: str = Form(...),
    prenom: str = Form(...),
    email: str = Form(...),
    mot_de_passe: str = Form(...),
    langue: str = Form("fr"),
    agent=Depends(require_role("admin", "superviseur")),
):
    with get_db_ctx() as conn:
        # Récupère l'équipe du superviseur
        sup = conn.execute("SELECT equipe_id FROM agents WHERE id=?", (agent["id"],)).fetchone()
        equipe_id = sup["equipe_id"] if sup else None
        if not equipe_id and agent["role"] == "superviseur":
            return RedirectResponse(url="/call1/recap?creer_err=Aucune+équipe+assignée", status_code=303)
        # Vérifie que l'email n'existe pas déjà
        existing = conn.execute("SELECT id FROM agents WHERE email=?", (email,)).fetchone()
        if existing:
            return RedirectResponse(url="/call1/recap?creer_err=Email+déjà+utilisé", status_code=303)
        hashed = hash_password(mot_de_passe)
        conn.execute("""
            INSERT INTO agents (nom, prenom, email, mot_de_passe, role, langue, equipe_id)
            VALUES (?,?,?,?,?,?,?)
        """, (nom, prenom, email, hashed, "agent", langue, equipe_id))
    return RedirectResponse(url="/call1/recap?creer_ok=1", status_code=303)


@router.post("/gestion/campagne/assigner-agent")
async def assigner_agent_campagne(
    campagne_id: int = Form(...),
    agent_id: int = Form(...),
    agent=Depends(require_role("admin", "superviseur")),
):
    with get_db_ctx() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO campagne_agents (campagne_id, agent_id)
            VALUES (?,?)
        """, (campagne_id, agent_id))
    return RedirectResponse(url="/gestion#campagnes", status_code=303)


@router.post("/gestion/campagne/retirer-agent")
async def retirer_agent_campagne(
    campagne_id: int = Form(...),
    agent_id: int = Form(...),
    agent=Depends(require_role("admin", "superviseur")),
):
    with get_db_ctx() as conn:
        conn.execute(
            "DELETE FROM campagne_agents WHERE campagne_id=? AND agent_id=?",
            (campagne_id, agent_id)
        )
        # Si c'était la campagne active de cet agent, reset
        conn.execute(
            "UPDATE agents SET campagne_active_id=NULL WHERE id=? AND campagne_active_id=?",
            (agent_id, campagne_id)
        )
    return RedirectResponse(url="/gestion#campagnes", status_code=303)


# ---- CONFIGURATION ----
@router.post("/gestion/config/sauvegarder")
async def sauvegarder_config(
    request: Request,
    agent=Depends(require_role("admin")),
):
    form = await request.form()
    keys = [
        "fiches_par_jour", "smtp_host", "smtp_port", "smtp_ssl", "smtp_user",
        "smtp_password", "smtp_from", "smtp_from_name",
        "script_call1_fr", "script_call1_es"
    ]
    with get_db_ctx() as conn:
        for key in keys:
            val = form.get(key, "")
            conn.execute(
                "INSERT INTO configuration (cle, valeur) VALUES (?,?) "
                "ON CONFLICT(cle) DO UPDATE SET valeur=excluded.valeur",
                (key, val)
            )
    return RedirectResponse(url="/gestion#config", status_code=303)


# ---- GARAGE ----
@router.post("/garage/envoyer")
async def envoyer_au_garage(
    prospect_ids: str = Form(...),
    agent=Depends(require_role("admin")),
):
    """L'admin envoie des fiches au garage."""
    ids = [int(x) for x in prospect_ids.split(",") if x.strip().isdigit()]
    if not ids:
        return JSONResponse({"ok": False, "msg": "Aucun ID"})

    with get_db_ctx() as conn:
        for pid in ids:
            prospect = conn.execute("SELECT * FROM prospects WHERE id=?", (pid,)).fetchone()
            if not prospect:
                continue
            # Récupérer l'agent actuel comme agent_origine
            agent_origine_id = prospect["agent_id"] or None
            conn.execute("""
                UPDATE prospects SET
                    garage=TRUE,
                    garage_date_entree=CURRENT_TIMESTAMP,
                    agent_origine_id=COALESCE(?, agent_origine_id),
                    agent_id=NULL
                WHERE id=?
            """, (agent_origine_id, pid))
            # Supprimer les assignments actifs dans campagne_prospects
            # pour que la fiche quitte le stock de l'agent d'origine
            # et réapparaisse dans le GARAGE
            conn.execute("""
                DELETE FROM campagne_prospects
                WHERE prospect_id=?
                AND statut_actuel NOT IN ('pas_interesse','hors_cible','liste_noire','vendu',
                                          'bc_ok','paiement_recu','en_attente_photos',
                                          'profils_crees','dossier_termine')
            """, (pid,))

    return JSONResponse({"ok": True, "msg": f"{len(ids)} fiche(s) envoyée(s) au garage"})


@router.post("/garage/redistribuer")
async def redistribuer_garage(
    prospect_id: int = Form(...),
    agent_dest_id: int = Form(...),
    agent=Depends(require_role("admin")),
):
    """L'admin redistribue une fiche du garage à un agent spécifique."""
    with get_db_ctx() as conn:
        prospect = conn.execute(
            "SELECT * FROM prospects WHERE id=? AND garage=TRUE", (prospect_id,)
        ).fetchone()
        if not prospect:
            raise HTTPException(404, "Fiche garage introuvable")

        campagne = conn.execute(
            "SELECT * FROM campagnes WHERE statut='active' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        if not campagne:
            raise HTTPException(400, "Aucune campagne active")

        from datetime import date
        today = date.today().isoformat()

        # Insérer/mettre à jour dans campagne_prospects
        existing = conn.execute(
            "SELECT * FROM campagne_prospects WHERE prospect_id=? AND campagne_id=?",
            (prospect_id, campagne["id"])
        ).fetchone()

        if existing:
            conn.execute("""
                UPDATE campagne_prospects
                SET agent_id=?, statut_actuel='a_appeler', date_affectation=?
                WHERE prospect_id=? AND campagne_id=?
            """, (agent_dest_id, today, prospect_id, campagne["id"]))
        else:
            conn.execute("""
                INSERT INTO campagne_prospects
                (campagne_id, prospect_id, agent_id, date_affectation, statut_actuel)
                VALUES (?,?,?,?,'a_appeler')
            """, (campagne["id"], prospect_id, agent_dest_id, today))

        # Attribution définitive à l'agent de destination
        conn.execute("""
            UPDATE prospects SET
                garage=FALSE, garage_date_entree=NULL,
                agent_id=?, date_affectation=CURRENT_TIMESTAMP
            WHERE id=?
        """, (agent_dest_id, prospect_id))

    return JSONResponse({"ok": True, "msg": "Fiche redistribuée"})


@router.get("/garage", response_class=HTMLResponse)
async def garage_page(request: Request, agent=Depends(require_role("admin"))):
    with get_db_ctx() as conn:
        fiches = conn.execute("""
            SELECT p.id, p.nom_agence, p.ville, p.province, p.telephone, p.email,
                   p.statut_email, p.garage_date_entree,
                   ag.prenom || ' ' || ag.nom as agent_origine
            FROM prospects p
            LEFT JOIN agents ag ON ag.id = p.agent_origine_id
            WHERE p.garage = TRUE
            ORDER BY p.garage_date_entree ASC
        """).fetchall()

        agents_actifs = conn.execute(
            "SELECT * FROM agents WHERE role IN ('agent','superviseur') AND actif=1 ORDER BY nom"
        ).fetchall()

        stats = {
            "total": len(fiches),
            "plus_ancienne": fiches[0]["garage_date_entree"] if fiches else None,
            "plus_recente": fiches[-1]["garage_date_entree"] if fiches else None,
        }

    return templates.TemplateResponse("garage.html", {
        "request": request,
        "agent": agent,
        "fiches": [dict(f) for f in fiches],
        "agents_actifs": [dict(a) for a in agents_actifs],
        "stats": stats,
    })


@router.get("/logs", response_class=HTMLResponse)
async def logs_page(
    request: Request,
    agent_id: int = None,
    action: str = None,
    limit: int = 200,
    agent=Depends(require_role("admin")),
):
    with get_db_ctx() as conn:
        agents_list = conn.execute(
            "SELECT id, prenom || ' ' || nom as nom FROM agents WHERE actif=1 ORDER BY nom"
        ).fetchall()

        filters = []
        params = []
        if agent_id:
            filters.append("l.agent_id = ?")
            params.append(agent_id)
        if action:
            filters.append("l.action = ?")
            params.append(action)
        where = ("WHERE " + " AND ".join(filters)) if filters else ""

        logs = conn.execute(f"""
            SELECT l.*, ag.prenom || ' ' || ag.nom as agent_nom
            FROM logs_actions l
            LEFT JOIN agents ag ON ag.id = l.agent_id
            {where}
            ORDER BY l.created_at DESC
            LIMIT ?
        """, params + [limit]).fetchall()

    return templates.TemplateResponse("logs.html", {
        "request": request,
        "agent": agent,
        "logs": [dict(l) for l in logs],
        "agents_list": [dict(a) for a in agents_list],
        "filter_agent_id": agent_id,
        "filter_action": action,
    })

# ---- PRESENCE AGENTS ----
@router.get("/presence", response_class=HTMLResponse)
async def presence(request: Request, agent=Depends(require_role("admin", "superviseur"))):
    from datetime import datetime, timedelta

    now = datetime.utcnow()
    since = now - timedelta(hours=24)
    since_str = since.strftime("%Y-%m-%d %H:%M:%S")
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")

    with get_db_ctx() as conn:
        agents_list = conn.execute("""
            SELECT id, nom, prenom, role, equipe_id, last_seen
            FROM agents WHERE actif=1 AND role IN ('agent','superviseur','onboarding')
            ORDER BY nom
        """).fetchall()

        events = conn.execute("""
            SELECT agent_id, action, created_at
            FROM logs_actions
            WHERE action IN ('login','logout') AND created_at >= ?
            ORDER BY agent_id, created_at ASC
        """, (since_str,)).fetchall()

    events_by_agent = {}
    for e in events:
        aid = e["agent_id"]
        if aid not in events_by_agent:
            events_by_agent[aid] = []
        events_by_agent[aid].append(dict(e))

    def to_pct(dt_str):
        if not dt_str:
            return None
        try:
            dt = datetime.strptime(str(dt_str)[:19], "%Y-%m-%d %H:%M:%S")
            delta = (dt - since).total_seconds()
            return max(0.0, min(100.0, delta / 86400.0 * 100.0))
        except Exception:
            return None

    agents_data = []
    for ag in agents_list:
        ag_dict = dict(ag)
        ag_events = events_by_agent.get(ag["id"], [])

        sessions = []
        i = 0
        while i < len(ag_events):
            ev = ag_events[i]
            if ev["action"] == "login":
                login_time = ev["created_at"]
                logout_time = None
                if i + 1 < len(ag_events) and ag_events[i + 1]["action"] == "logout":
                    logout_time = ag_events[i + 1]["created_at"]
                    i += 2
                else:
                    i += 1
                sessions.append({"login": login_time, "logout": logout_time})
            else:
                i += 1

        timeline_bars = []
        for s in sessions:
            left = to_pct(s["login"])
            end_str = s["logout"] or now_str
            right = to_pct(end_str)
            if left is not None and right is not None and right > left:
                try:
                    login_dt = datetime.strptime(str(s["login"])[:19], "%Y-%m-%d %H:%M:%S")
                    end_dt = datetime.strptime(str(end_str)[:19], "%Y-%m-%d %H:%M:%S")
                    dur_min = int((end_dt - login_dt).total_seconds() / 60)
                except Exception:
                    dur_min = 0
                timeline_bars.append({
                    "left": round(left, 2),
                    "width": round(right - left, 2),
                    "login": str(s["login"]),
                    "logout": str(s["logout"]) if s["logout"] else None,
                    "duration_min": dur_min,
                })

        last_seen = ag_dict.get("last_seen")
        online = False
        if last_seen:
            try:
                ls_dt = datetime.strptime(str(last_seen)[:19], "%Y-%m-%d %H:%M:%S")
                online = (now - ls_dt).total_seconds() < 300
            except Exception:
                pass

        agents_data.append({
            "agent": ag_dict,
            "online": online,
            "sessions": sessions,
            "timeline_bars": timeline_bars,
        })

    # Trier: en ligne en premier
    agents_data.sort(key=lambda x: (0 if x["online"] else 1, x["agent"]["nom"]))

    # Graduations de la timeline (toutes les 2h)
    timeline_ticks = []
    for h in range(0, 25, 2):
        dt = since + timedelta(hours=h)
        pct = h / 24.0 * 100.0
        timeline_ticks.append({"pct": round(pct, 2), "label": dt.strftime("%H:%M")})

    return templates.TemplateResponse("presence.html", {
        "request": request,
        "agent": agent,
        "agents_data": agents_data,
        "since": since_str,
        "now": now_str,
        "timeline_ticks": timeline_ticks,
    })


# ---- STATS LIVE ----
def _get_stats_live_data(conn):
    rows = conn.execute("""
        SELECT
            DATE(ap.date_appel)                                         AS jour,
            a.id                                                         AS agent_id,
            a.prenom || ' ' || a.nom                                    AS agent,
            COUNT(*)                                                     AS total,
            SUM(CASE WHEN ap.statut='pas_repondu'   THEN 1 ELSE 0 END) AS pas_rep,
            SUM(CASE WHEN ap.statut='messagerie'    THEN 1 ELSE 0 END) AS msg,
            SUM(CASE WHEN ap.statut='pas_interesse' THEN 1 ELSE 0 END) AS pas_int,
            SUM(CASE WHEN ap.statut='rappeler'      THEN 1 ELSE 0 END) AS rappel,
            SUM(CASE WHEN ap.statut='rdv_pris'      THEN 1 ELSE 0 END) AS rdv,
            SUM(CASE WHEN ap.statut='hors_cible'    THEN 1 ELSE 0 END) AS hors_c,
            SUM(CASE WHEN ap.statut='vendu'         THEN 1 ELSE 0 END) AS vendu
        FROM appels ap
        JOIN agents a ON a.id = ap.agent_id
        WHERE DATE(ap.date_appel) >= '2026-05-01'
        GROUP BY DATE(ap.date_appel), ap.agent_id
        ORDER BY jour DESC, agent
    """).fetchall()

    # Grouper par jour
    jours = {}
    for r in rows:
        j = r["jour"]
        if j not in jours:
            jours[j] = {"jour": j, "agents": [], "total": 0, "pas_rep": 0, "msg": 0, "pas_int": 0, "rappel": 0, "rdv": 0, "hors_c": 0, "vendu": 0}
        jours[j]["agents"].append(dict(r))
        for k in ("total", "pas_rep", "msg", "pas_int", "rappel", "rdv", "hors_c", "vendu"):
            jours[j][k] += r[k]

    return list(jours.values())


@router.get("/stats-live", response_class=HTMLResponse)
async def stats_live(request: Request, agent=Depends(require_role("admin", "superviseur"))):
    with get_db_ctx() as conn:
        jours = _get_stats_live_data(conn)
    return templates.TemplateResponse("stats_live.html", {
        "request": request,
        "agent": agent,
        "jours": jours,
        "last_update": datetime.now().strftime("%H:%M:%S"),
    })


@router.get("/api/stats-live", response_class=JSONResponse)
async def api_stats_live(request: Request, agent=Depends(require_role("admin", "superviseur"))):
    with get_db_ctx() as conn:
        jours = _get_stats_live_data(conn)
    return {"jours": jours, "last_update": datetime.now().strftime("%H:%M:%S")}


# ---- DETAIL AGENT / JOUR ----
@router.get("/stats-agent", response_class=HTMLResponse)
async def stats_agent(request: Request, agent_id: int, jour: str, agent=Depends(require_role("admin", "superviseur"))):
    with get_db_ctx() as conn:
        ag = conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
        if not ag:
            raise HTTPException(status_code=404, detail="Agent introuvable")

        rows = conn.execute("""
            SELECT
                SUBSTR(ap.date_appel,12,5)                                        AS heure,
                p.nom_agence,
                COALESCE(NULLIF(p.profil_tel_fixe,''), p.telephone)               AS tel,
                ap.statut,
                COALESCE(c.nom,'—')                                               AS campagne,
                COALESCE(ap.notes,'')                                             AS note
            FROM appels ap
            JOIN prospects p ON p.id = ap.prospect_id
            LEFT JOIN campagne_prospects cp ON cp.id = ap.campagne_prospect_id
            LEFT JOIN campagnes c ON c.id = cp.campagne_id
            WHERE ap.agent_id = ? AND DATE(ap.date_appel) = ?
            ORDER BY ap.date_appel
        """, (agent_id, jour)).fetchall()

        appels = [dict(r) for r in rows]
        total = len(appels)
        compteurs = {}
        for a in appels:
            compteurs[a["statut"]] = compteurs.get(a["statut"], 0) + 1

    return templates.TemplateResponse("stats_agent.html", {
        "request": request,
        "agent": agent,
        "ag": dict(ag),
        "jour": jour,
        "appels": appels,
        "total": total,
        "compteurs": compteurs,
    })


@router.get("/admin/listing-repondeur", response_class=HTMLResponse)
async def listing_repondeur(request: Request, agent=Depends(require_role("admin", "superviseur"))):
    with get_db_ctx() as conn:
        rows = conn.execute("""
            SELECT c.nom AS campagne,
                   p.nom_agence AS entreprise,
                   COALESCE(NULLIF(p.profil_tel_mobile,''), p.telephone) AS mobile,
                   p.place_id AS place_id,
                   MAX(a.date_appel) AS date_appel
            FROM campagne_prospects cp
            JOIN campagnes c ON c.id = cp.campagne_id
            JOIN prospects p ON p.id = cp.prospect_id
            LEFT JOIN appels a ON a.campagne_prospect_id = cp.id
            WHERE cp.statut_actuel = 'pas_repondu'
            GROUP BY cp.id
            ORDER BY c.nom, date_appel DESC
        """).fetchall()

    par_campagne = {}
    for r in rows:
        par_campagne.setdefault(r["campagne"], []).append({
            "entreprise": r["entreprise"],
            "mobile": r["mobile"],
            "place_id": r["place_id"],
            "date_appel": r["date_appel"],
        })

    return templates.TemplateResponse("listing_repondeur.html", {
        "request": request,
        "agent": agent,
        "par_campagne": par_campagne,
    })
