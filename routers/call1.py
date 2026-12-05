import os
import re
from fastapi import APIRouter, Request, Depends, Form, HTTPException, Query, BackgroundTasks
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from datetime import date, datetime, timedelta
from auth import get_current_agent, require_role
from database import get_db_ctx, PACKS, CODES_PROMO, smtp_password
from logger import log_action, get_ip
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

router = APIRouter(prefix="/call1")
templates = Jinja2Templates(directory="templates")

LOCK_MINUTES = 12
RAPPEL_EXPIRY_MINUTES = 10
_FILTRE_EN_COURS = {}   # agent -> (fiche ouverte, filtre)
HEURES_AGENDA = [
    "09:00","09:30","10:00","10:30","11:00","11:30",
    "12:00","12:30","13:00","13:30",
    "14:00","14:30","15:00","15:30","16:00","16:30","17:00","17:30",
    "18:00","18:30","19:00","19:30"
]


# ─────────────────────────────────────────
# Helpers campagne / verrou / file
# ─────────────────────────────────────────

def get_active_campagne(agent_id: int, conn, is_admin: bool = False):
    # 1. Campagne explicitement sélectionnée par l'agent (uniquement si toujours attribuée)
    agent_row = conn.execute(
        "SELECT campagne_active_id FROM agents WHERE id=?", (agent_id,)
    ).fetchone()
    if agent_row and agent_row["campagne_active_id"]:
        if is_admin:
            camp = conn.execute(
                "SELECT * FROM campagnes WHERE id=? AND statut='active'",
                (agent_row["campagne_active_id"],)
            ).fetchone()
        else:
            camp = conn.execute("""
                SELECT c.* FROM campagnes c
                WHERE c.id=? AND c.statut='active' AND (
                    EXISTS (SELECT 1 FROM campagne_agents ca WHERE ca.campagne_id=c.id AND ca.agent_id=?)
                    OR EXISTS (
                        SELECT 1 FROM campagne_equipes ce
                        JOIN agents ag ON ag.equipe_id = ce.equipe_id
                        WHERE ce.campagne_id = c.id AND ag.id = ?
                    )
                )
            """, (agent_row["campagne_active_id"], agent_id, agent_id)).fetchone()
        if camp:
            return camp
        # Plus attribuée : on nettoie pour ne pas re-vérifier à chaque requête
        conn.execute(
            "UPDATE agents SET campagne_active_id=NULL WHERE id=? AND campagne_active_id=?",
            (agent_id, agent_row["campagne_active_id"])
        )

    # 2. Assignation directe agent → campagne
    camp = conn.execute("""
        SELECT c.* FROM campagnes c
        JOIN campagne_agents ca ON ca.campagne_id = c.id
        WHERE ca.agent_id = ? AND c.statut = 'active'
        ORDER BY c.created_at DESC LIMIT 1
    """, (agent_id,)).fetchone()
    if camp:
        return camp

    # 3. Assignation via équipe
    camp = conn.execute("""
        SELECT c.* FROM campagnes c
        JOIN campagne_equipes ce ON ce.campagne_id = c.id
        JOIN agents ag ON ag.equipe_id = ce.equipe_id
        WHERE ag.id = ? AND c.statut = 'active'
        ORDER BY c.created_at DESC LIMIT 1
    """, (agent_id,)).fetchone()
    if camp:
        return camp

    # 4. Fallback : première campagne active
    return conn.execute(
        "SELECT * FROM campagnes WHERE statut='active' ORDER BY created_at DESC LIMIT 1"
    ).fetchone()


def get_agent_campagnes(agent_id: int, conn, is_admin: bool = False) -> list:
    """Liste des campagnes actives accessibles à l'agent avec leur compte de fiches dispo."""
    if is_admin:
        campagnes = conn.execute(
            "SELECT * FROM campagnes WHERE statut='active' ORDER BY created_at DESC"
        ).fetchall()
    else:
        campagnes = conn.execute("""
            SELECT DISTINCT c.* FROM campagnes c
            WHERE c.statut = 'active' AND (
                EXISTS (SELECT 1 FROM campagne_agents ca WHERE ca.campagne_id=c.id AND ca.agent_id=?)
                OR EXISTS (
                    SELECT 1 FROM campagne_equipes ce
                    JOIN agents ag ON ag.equipe_id = ce.equipe_id
                    WHERE ce.campagne_id = c.id AND ag.id = ?
                )
            )
            ORDER BY c.created_at DESC
        """, (agent_id, agent_id)).fetchall()

    result = []
    for c in campagnes:
        count = conn.execute("""
            SELECT COUNT(*) as n FROM campagne_prospects cp
            JOIN prospects p ON cp.prospect_id = p.id
            WHERE cp.campagne_id = ?
              AND cp.statut_actuel IN ('a_appeler', 'pas_repondu')
              AND p.statut_email = 'ok_envoi_mail'
        """, (c["id"],)).fetchone()["n"]
        d = dict(c)
        d["fiches_dispo"] = count
        result.append(d)
    return result


def _cleanup_locks(conn):
    conn.execute(
        "DELETE FROM verrous WHERE expires_at < ? OR expires_at IS NULL",
        (datetime.now().isoformat(),)
    )


def _get_agent_verrou(agent_id: int, conn):
    # 19/11 user : un agent n a qu UN verrou (le plus recent). Des verrous en trop (double envoi de qualif) bloquaient l affichage sur une vieille fiche
    conn.execute("""DELETE FROM verrous WHERE agent_id=? AND id NOT IN
        (SELECT id FROM verrous WHERE agent_id=? ORDER BY locked_at DESC, id DESC LIMIT 1)""", (agent_id, agent_id))
    return conn.execute("""
        SELECT v.*, cp.prospect_id, cp.statut_actuel
        FROM verrous v
        JOIN campagne_prospects cp ON cp.id = v.cp_id
        WHERE v.agent_id = ? AND v.expires_at > ?
        ORDER BY v.locked_at DESC, v.id DESC
    """, (agent_id, datetime.now().isoformat())).fetchone()


def _get_next_cp_id(agent_id: int, campagne_id: int, conn) -> int | None:
    # Priorité 1 : nouvelles fiches jamais appelées
    row = conn.execute("""
        SELECT cp.id FROM campagne_prospects cp
        JOIN prospects p ON cp.prospect_id = p.id
        WHERE cp.campagne_id = ?
          AND cp.statut_actuel = 'a_appeler'
          AND p.statut_email = 'ok_envoi_mail'
          AND cp.id NOT IN (SELECT cp_id FROM verrous)
        ORDER BY cp.skipped_at ASC NULLS FIRST, cp.id ASC LIMIT 1
    """, (campagne_id,)).fetchone()

    if not row:
        # Priorité 2 : relances SS RÉPONSE
        row = conn.execute("""
            SELECT cp.id FROM campagne_prospects cp
            WHERE cp.campagne_id = ?
              AND cp.statut_actuel = 'pas_repondu'
              AND cp.id NOT IN (SELECT cp_id FROM verrous)
            ORDER BY cp.skipped_at ASC NULLS FIRST, cp.id ASC LIMIT 1
        """, (campagne_id,)).fetchone()

    return row["id"] if row else None


def _get_fiche_by_cp_id(cp_id: int, agent_id: int, conn, is_admin: bool = False):
    sql = """
        SELECT cp.id as cp_id, cp.statut_actuel, p.*,
               a.id as appel_id, a.notes, a.rappel_at, a.rdv_at, a.date_appel,
               a.pack_commande, a.prix_base, a.code_promo, a.prix_final,
               a.nom_contact, a.prenom_contact, a.fonction_contact,
               a.profil_tel_fixe, a.profil_tel_fixe2, a.profil_tel_mobile, a.profil_tel_mobile2,
               a.rdv_contact_nom, a.rdv_contact_grade,
               a.motif_rappel, a.commentaire_call1
        FROM campagne_prospects cp
        JOIN prospects p ON cp.prospect_id = p.id
        LEFT JOIN appels a ON a.id = (
            SELECT MAX(id) FROM appels WHERE campagne_prospect_id = cp.id
        )
        WHERE cp.id = ?
    """
    if is_admin:
        return conn.execute(sql, (cp_id,)).fetchone()
    return conn.execute(sql + " AND cp.agent_id = ? OR cp.agent_id IS NULL", (cp_id, agent_id)).fetchone()


def get_agent_stats(agent_id: int, conn, is_admin: bool = False) -> dict:
    today = date.today().isoformat()
    stats = {}
    for statut, key in [
        ("rdv_pris",      "ok"),
        ("rappeler",      "rappel"),
        ("pas_repondu",   "rep"),
        ("pas_interesse", "refus"),
        ("ferme",         "ferme"),
        ("whatsapp_envoye", "wa"),
    ]:
        stats[key] = conn.execute("""
            SELECT COUNT(*) as c FROM appels
            WHERE agent_id=? AND DATE(date_appel)=? AND statut=?
        """, (agent_id, today, statut)).fetchone()["c"]

    stats["total_today"] = sum(stats.values())

    if is_admin:
        stats["rappels_pending"] = conn.execute("""
            SELECT COUNT(*) as c FROM campagne_prospects cp
            JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            WHERE a.agent_rappel_id=? AND cp.statut_actuel='rappeler'
        """, (agent_id,)).fetchone()["c"]
    else:
        stats["rappels_pending"] = conn.execute("""
            SELECT COUNT(*) as c FROM campagne_prospects cp
            JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            WHERE a.agent_rappel_id=? AND cp.statut_actuel='rappeler'
              AND cp.campagne_id IN (
                  SELECT DISTINCT c.id FROM campagnes c WHERE c.statut='active' AND (
                      EXISTS (SELECT 1 FROM campagne_agents ca WHERE ca.campagne_id=c.id AND ca.agent_id=?)
                      OR EXISTS (SELECT 1 FROM campagne_equipes ce JOIN agents ag ON ag.equipe_id=ce.equipe_id WHERE ce.campagne_id=c.id AND ag.id=?)
                  )
              )
        """, (agent_id, agent_id, agent_id)).fetchone()["c"]

    return stats


# ─────────────────────────────────────────
# Routes principales Call1
# ─────────────────────────────────────────

@router.get("/prod", response_class=HTMLResponse)
async def call1_prod(
    request: Request,
    source: str = Query(""),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    with get_db_ctx() as conn:
        campagne = get_active_campagne(agent["id"], conn, is_admin=(agent["role"] == "admin"))
        _cleanup_locks(conn)

        fiche = None
        seconds_remaining = 0
        is_admin = agent["role"] == "admin"

        verrou = _get_agent_verrou(agent["id"], conn)

        # 05/12 user : « la liste Rep saute » → le filtre suit la fiche ouverte, même si une page sans filtre la recharge
        if verrou:
            if source in FILTRES_STATUT:
                _FILTRE_EN_COURS[agent["id"]] = (verrou["cp_id"], source)
            elif not source:
                memo = _FILTRE_EN_COURS.get(agent["id"])
                if memo and memo[0] == verrou["cp_id"]:
                    return RedirectResponse(url=f"/call1/prod?source={memo[1]}", status_code=303)

        # Pas de verrou → auto-charger uniquement en mode campagne (pas RAPPELS ni MES RAPPELS)
        if not verrou and campagne and source not in ('rappels', 'mes_rappels'):
            next_cp_id = _get_next_cp_id(agent["id"], campagne["id"], conn)
            if next_cp_id:
                expires_at_auto = (datetime.now() + timedelta(minutes=LOCK_MINUTES)).isoformat()
                conn.execute("""
                    INSERT OR REPLACE INTO verrous (cp_id, agent_id, locked_at, expires_at)
                    VALUES (?, ?, ?, ?)
                """, (next_cp_id, agent["id"], datetime.now().isoformat(), expires_at_auto))
                verrou = _get_agent_verrou(agent["id"], conn)

        if verrou:
            cp_id = verrou["cp_id"]
            expires_at = datetime.fromisoformat(verrou["expires_at"])
            seconds_remaining = max(0, int((expires_at - datetime.now()).total_seconds()))
            row = conn.execute("""
                SELECT cp.id as cp_id, cp.statut_actuel, p.*,
                       a.id as appel_id, a.notes, a.rappel_at, a.rdv_at, a.date_appel,
                       a.pack_commande, a.prix_base, a.code_promo, a.prix_final,
                       a.nom_contact, a.prenom_contact, a.fonction_contact,
                       a.profil_tel_fixe, a.profil_tel_fixe2, a.profil_tel_mobile, a.profil_tel_mobile2,
                       a.rdv_contact_nom, a.rdv_contact_grade,
                       a.motif_rappel, a.commentaire_call1
                FROM campagne_prospects cp
                JOIN prospects p ON cp.prospect_id = p.id
                LEFT JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
                WHERE cp.id=?
            """, (cp_id,)).fetchone()
            if row:
                fiche = dict(row)
            else:
                # Fiche introuvable (orpheline) → libérer le verrou
                conn.execute("DELETE FROM verrous WHERE cp_id=? AND agent_id=?",
                             (cp_id, agent["id"]))

        # Mes rappels nominatifs : aujourd'hui et après uniquement (campagnes toujours attribuées seulement)
        if is_admin:
            rappels_nominatifs = conn.execute("""
                SELECT cp.id as cp_id, p.nom_agence, a.rappel_at, a.motif_rappel,
                       a.nom_contact, a.prenom_contact, p.telephone
                FROM campagne_prospects cp
                JOIN prospects p ON cp.prospect_id = p.id
                JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
                WHERE a.agent_rappel_id=? AND cp.statut_actuel='rappeler'
                  AND a.rappel_at >= date('now')
                ORDER BY a.rappel_at ASC
                LIMIT 30
            """, (agent["id"],)).fetchall()
        else:
            rappels_nominatifs = conn.execute("""
                SELECT cp.id as cp_id, p.nom_agence, a.rappel_at, a.motif_rappel,
                       a.nom_contact, a.prenom_contact, p.telephone
                FROM campagne_prospects cp
                JOIN prospects p ON cp.prospect_id = p.id
                JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
                WHERE a.agent_rappel_id=? AND cp.statut_actuel='rappeler'
                  AND a.rappel_at >= date('now')
                  AND cp.campagne_id IN (
                      SELECT DISTINCT c.id FROM campagnes c WHERE c.statut='active' AND (
                          EXISTS (SELECT 1 FROM campagne_agents ca WHERE ca.campagne_id=c.id AND ca.agent_id=?)
                          OR EXISTS (SELECT 1 FROM campagne_equipes ce JOIN agents ag ON ag.equipe_id=ce.equipe_id WHERE ce.campagne_id=c.id AND ag.id=?)
                      )
                  )
                ORDER BY a.rappel_at ASC
                LIMIT 30
            """, (agent["id"], agent["id"], agent["id"])).fetchall()

        stats = get_agent_stats(agent["id"], conn, is_admin=is_admin)

        langue = agent.get("langue", "fr")
        script_key = f"script_call1_{langue}" if langue in ("fr", "es") else "script_call1_fr"
        config = {row["cle"]: row["valeur"] for row in
                  conn.execute("SELECT cle, valeur FROM configuration").fetchall()}
        script = config.get(script_key, config.get("script_call1_fr", ""))

        mes_campagnes = get_agent_campagnes(agent["id"], conn, is_admin=is_admin)

        # Pool commun RAPPELS : fiches en retard (rappel_at < aujourd'hui), toutes campagnes
        camp_ids = [c["id"] for c in mes_campagnes]
        if camp_ids:
            placeholders = ','.join('?' * len(camp_ids))
            rappels_commun_count = conn.execute(f"""
                SELECT COUNT(*) as c FROM campagne_prospects cp
                JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
                WHERE cp.campagne_id IN ({placeholders})
                  AND cp.statut_actuel = 'rappeler'
                  AND a.rappel_at < date('now')
            """, camp_ids).fetchone()["c"]
        else:
            rappels_commun_count = 0

        messagerie_count = 0
        ajoute_count = 0
        pas_repondu_count = 0
        rappels_count = 0
        admin_counts = {}
        if campagne:
            messagerie_count = conn.execute("""
                SELECT COUNT(*) as c FROM campagne_prospects
                WHERE campagne_id = ? AND statut_actuel = 'messagerie'
            """, (campagne["id"],)).fetchone()["c"]
            pas_repondu_count = conn.execute("""
                SELECT COUNT(*) as c FROM campagne_prospects
                WHERE campagne_id = ? AND statut_actuel = 'pas_repondu'
            """, (campagne["id"],)).fetchone()["c"]
            ajoute_count = conn.execute("""
                SELECT COUNT(*) as c FROM campagne_prospects
                WHERE campagne_id = ? AND statut_actuel = 'ajoute'
            """, (campagne["id"],)).fetchone()["c"]
            rappels_count = conn.execute("""
                SELECT COUNT(*) as c FROM campagne_prospects
                WHERE campagne_id = ? AND statut_actuel = 'rappeler'
            """, (campagne["id"],)).fetchone()["c"]

            if is_admin:
                for statut, key in [
                    ('ajoute',      'ajoute'),   # 10/11 user
                    ('a_appeler',   'a_appeler'),
                    ('pas_repondu', 'pas_repondu'),
                    ('rappeler',    'rappeler'),
                    ('rdv_pris',    'rdv_pris'),
                    ('bc_ok',       'bc_ok'),
                    ('vendu',       'vendu'),   # 14/10
                ]:
                    admin_counts[key] = conn.execute("""
                        SELECT COUNT(*) as c FROM campagne_prospects
                        WHERE campagne_id = ? AND statut_actuel = ?
                    """, (campagne["id"], statut)).fetchone()["c"]

    # 10/11 user : bouton Suivante grisé quand il n'y a plus de fiche dans le filtre en cours
    suivante_possible = True
    precedente_possible = False
    filtre_restantes = None   # 18/11 user : compteur « reste X sur Y » dans le filtre en cours
    filtre_total = None
    filtre_fixe = False
    fiche_suivante = None
    apercu_cp_id = 0
    try:
        if fiche and campagne and source not in ('rappels', 'mes_rappels'):
            with get_db_ctx() as conn:
                if source in FILTRES_STATUT:
                    suivante_possible = _voisin_filtre(conn, campagne["id"], source, fiche["cp_id"], "suiv") is not None
                    precedente_possible = _voisin_filtre(conn, campagne["id"], source, fiche["cp_id"], "prec") is not None
                    filtre_total = conn.execute("SELECT COUNT(*) c FROM campagne_prospects WHERE campagne_id=? AND statut_actuel=?", (campagne["id"], source)).fetchone()["c"]
                    filtre_restantes = conn.execute("SELECT COUNT(*) c FROM campagne_prospects WHERE campagne_id=? AND statut_actuel=? AND id>=?", (campagne["id"], source, fiche["cp_id"])).fetchone()["c"]
                    if source == "messagerie":   # 05/12 : reste = pas encore rappelées aujourd'hui (+ la fiche ouverte)
                        filtre_restantes = conn.execute(f"""SELECT COUNT(*) c FROM campagne_prospects cp
                            WHERE cp.campagne_id=? AND cp.statut_actuel='messagerie'
                              AND (substr({DERNIER_APPEL},1,10) < date('now') OR cp.id=?)""",
                            (campagne["id"], fiche["cp_id"])).fetchone()["c"]
                else:
                    suivante_possible = _get_next_cp_id(agent["id"], campagne["id"], conn) is not None
                    # 19/11 user : compteur « Reste X / Y » aussi dans la file generale (meme comptage que le chiffre de la campagne)
                    filtre_restantes = conn.execute("""SELECT COUNT(*) c FROM campagne_prospects cp JOIN prospects p ON p.id=cp.prospect_id
                        WHERE cp.campagne_id=? AND cp.statut_actuel='a_appeler' AND p.statut_email='ok_envoi_mail'""", (campagne["id"],)).fetchone()["c"]
                    if not filtre_restantes:   # 19/11 : plus de fiche neuve → on compte les REP à relancer
                        filtre_restantes = conn.execute("SELECT COUNT(*) c FROM campagne_prospects WHERE campagne_id=? AND statut_actuel='pas_repondu'", (campagne["id"],)).fetchone()["c"]
                    filtre_total = filtre_restantes
                    filtre_fixe = True   # 19/11 user : file generale = le total reste fixe, seul « Reste » descend
                # 19/11 user : encadre « fiche suivante » (nom, type, note Google, ville) pour la lire pendant l appel de la fiche en cours
                nid = (_voisin_filtre(conn, campagne["id"], source, fiche["cp_id"], "suiv") if source in FILTRES_STATUT
                       else _get_next_cp_id(agent["id"], campagne["id"], conn))
                if nid and nid != fiche["cp_id"]:
                    apercu_cp_id = nid
                    fiche_suivante = conn.execute(
                        "SELECT p.nom_agence, p.activite, p.google_rating, p.review_count, p.ville, p.telephone "
                        "FROM campagne_prospects cp JOIN prospects p ON p.id=cp.prospect_id WHERE cp.id=?", (nid,)).fetchone()
    except Exception:
        suivante_possible = True

    return templates.TemplateResponse("call1_prod.html", {
        "request": request,
        "suivante_possible": suivante_possible,
        "fiche_suivante": fiche_suivante,
        "apercu_cp_id": apercu_cp_id,
        "activite_label": _label_activite(fiche["activite"] if fiche else ""),
        "activite_suivante": _label_activite(fiche_suivante["activite"]) if fiche_suivante else "",
        "precedente_possible": precedente_possible,
        "filtre_restantes": filtre_restantes,
        "filtre_total": filtre_total,
        "filtre_fixe": filtre_fixe,
        "agent": agent,
        "fiche": fiche,
        "stats": stats,
        "packs": PACKS,
        "codes_promo": CODES_PROMO,
        "campagne": dict(campagne) if campagne else None,
        "mes_campagnes": mes_campagnes,
        "seconds_remaining": seconds_remaining,
        "rappels_nominatifs": [dict(r) for r in rappels_nominatifs],
        "script": script,
        "is_admin": is_admin,
        "now_iso": datetime.now().isoformat(),
        "messagerie_count": messagerie_count,
        "ajoute_count": ajoute_count,
        "pas_repondu_count": pas_repondu_count,
        "rappels_count": rappels_count,
        "rappels_commun_count": rappels_commun_count,
        "admin_counts": admin_counts,
        "source": source,
    })


@router.post("/switch-campagne")
async def switch_campagne(
    campagne_id: int = Form(...),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    """L'agent choisit sa campagne active depuis l'ascenseur."""
    with get_db_ctx() as conn:
        conn.execute(
            "UPDATE agents SET campagne_active_id=? WHERE id=?",
            (campagne_id, agent["id"])
        )
        # Libérer le verrou courant pour ne pas rester sur une fiche d'une autre campagne
        conn.execute("DELETE FROM verrous WHERE agent_id=?", (agent["id"],))
    return RedirectResponse(url="/call1/prod?source=campagne", status_code=303)


@router.post("/appel-suivant")
async def appel_suivant(
    request: Request,
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    with get_db_ctx() as conn:
        campagne = get_active_campagne(agent["id"], conn, is_admin=(agent["role"] == "admin"))
        if not campagne:
            return RedirectResponse(url="/call1/prod", status_code=303)

        _cleanup_locks(conn)

        # Déjà un verrou actif
        if _get_agent_verrou(agent["id"], conn):
            return RedirectResponse(url="/call1/prod", status_code=303)

        cp_id = _get_next_cp_id(agent["id"], campagne["id"], conn)
        if not cp_id:
            return RedirectResponse(url="/call1/prod", status_code=303)

        expires_at = (datetime.now() + timedelta(minutes=LOCK_MINUTES)).isoformat()
        conn.execute("""
            INSERT OR REPLACE INTO verrous (cp_id, agent_id, locked_at, expires_at)
            VALUES (?, ?, ?, ?)
        """, (cp_id, agent["id"], datetime.now().isoformat(), expires_at))

        fiche_info = conn.execute(
            "SELECT p.nom_agence FROM campagne_prospects cp JOIN prospects p ON p.id=cp.prospect_id WHERE cp.id=?",
            (cp_id,)
        ).fetchone()
        nom = fiche_info["nom_agence"] if fiche_info else None

    log_action(agent["id"], "fiche_ouverte", get_ip(request),
               prospect_id=cp_id, nom_agence=nom)
    return RedirectResponse(url="/call1/prod", status_code=303)


@router.post("/prendre-par-statut")
async def prendre_par_statut(
    statut: str = Form(...),
    reprendre: int = Form(0),   # 18/11 user : rouvrir la fiche où il s'était arrêté (id mémorisé par le navigateur)
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    """Charge la prochaine fiche d'un statut donné."""
    statuts_valides = ["ajoute", "a_appeler", "messagerie", "pas_repondu", "rappeler", "rdv_pris", "bc_ok", "vendu"]   # 10/11 : ajoute
    if statut not in statuts_valides:
        return RedirectResponse(url="/call1/prod", status_code=303)

    with get_db_ctx() as conn:
        conn.execute("DELETE FROM verrous WHERE agent_id=?", (agent["id"],))
        _cleanup_locks(conn)

        if statut == 'rappeler':
            is_admin = agent["role"] in ("admin", "superviseur")
            if is_admin:
                row = conn.execute("""
                    SELECT cp.id FROM campagne_prospects cp
                    JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
                    WHERE cp.statut_actuel = 'rappeler'
                      AND a.rappel_at < date('now')
                      AND cp.id NOT IN (SELECT cp_id FROM verrous)
                    ORDER BY cp.skipped_at ASC NULLS FIRST, a.rappel_at ASC
                    LIMIT 1
                """).fetchone()
            else:
                row = conn.execute("""
                    SELECT cp.id FROM campagne_prospects cp
                    JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
                    WHERE cp.statut_actuel = 'rappeler'
                      AND a.rappel_at < date('now')
                      AND cp.id NOT IN (SELECT cp_id FROM verrous)
                      AND cp.campagne_id IN (
                          SELECT DISTINCT c.id FROM campagnes c WHERE c.statut='active' AND (
                              EXISTS (SELECT 1 FROM campagne_agents ca WHERE ca.campagne_id=c.id AND ca.agent_id=?)
                              OR EXISTS (SELECT 1 FROM campagne_equipes ce JOIN agents ag ON ag.equipe_id=ce.equipe_id WHERE ce.campagne_id=c.id AND ag.id=?)
                          )
                      )
                    ORDER BY cp.skipped_at ASC NULLS FIRST, a.rappel_at ASC
                    LIMIT 1
                """, (agent["id"], agent["id"])).fetchone()
            redirect_source = "rappels"
        else:
            campagne = get_active_campagne(agent["id"], conn, is_admin=(agent["role"] == "admin"))
            if not campagne:
                return RedirectResponse(url="/call1/prod", status_code=303)
            row = conn.execute("""
                SELECT cp.id FROM campagne_prospects cp
                LEFT JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
                WHERE cp.campagne_id = ?
                  AND cp.statut_actuel = ?
                  AND cp.id >= ?
                  AND cp.id NOT IN (SELECT cp_id FROM verrous)
                ORDER BY cp.id ASC
                LIMIT 1
            """, (campagne["id"], statut, max(0, reprendre))).fetchone()
            if not row and reprendre > 0:   # plus rien après le point d'arrêt → depuis le début
                row = conn.execute("""
                    SELECT cp.id FROM campagne_prospects cp
                    WHERE cp.campagne_id = ? AND cp.statut_actuel = ?
                      AND cp.id NOT IN (SELECT cp_id FROM verrous)
                    ORDER BY cp.id ASC LIMIT 1
                """, (campagne["id"], statut)).fetchone()
            if statut == 'messagerie':   # 05/12 : l'onglet ouvre toujours la plus anciennement appelée
                nid = _plus_ancien_repondeur(conn, campagne["id"])
                row = {"id": nid} if nid else None
            redirect_source = statut

        if not row:
            return RedirectResponse(url=f"/call1/prod?source={redirect_source}", status_code=303)

        expires_at = (datetime.now() + timedelta(minutes=LOCK_MINUTES)).isoformat()
        conn.execute("""
            INSERT OR REPLACE INTO verrous (cp_id, agent_id, locked_at, expires_at)
            VALUES (?, ?, ?, ?)
        """, (row["id"], agent["id"], datetime.now().isoformat(), expires_at))

    return RedirectResponse(url=f"/call1/prod?source={redirect_source}", status_code=303)


@router.post("/prendre-rappel")
async def prendre_rappel(
    request: Request,
    cp_id: int = Form(...),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    """Prend un rappel nominatif spécifique depuis la colonne droite."""
    with get_db_ctx() as conn:
        _cleanup_locks(conn)
        conn.execute("DELETE FROM verrous WHERE agent_id=?", (agent["id"],))

        lock_exists = conn.execute(
            "SELECT id FROM verrous WHERE cp_id=? AND agent_id != ?", (cp_id, agent["id"])
        ).fetchone()
        if lock_exists:
            return RedirectResponse(url="/call1/prod", status_code=303)

        expires_at = (datetime.now() + timedelta(minutes=LOCK_MINUTES)).isoformat()
        conn.execute("""
            INSERT OR REPLACE INTO verrous (cp_id, agent_id, locked_at, expires_at)
            VALUES (?, ?, ?, ?)
        """, (cp_id, agent["id"], datetime.now().isoformat(), expires_at))

        fiche_info = conn.execute(
            "SELECT p.nom_agence FROM campagne_prospects cp JOIN prospects p ON p.id=cp.prospect_id WHERE cp.id=?",
            (cp_id,)
        ).fetchone()
        nom = fiche_info["nom_agence"] if fiche_info else None

    log_action(agent["id"], "rappel_ouvert", get_ip(request),
               prospect_id=cp_id, nom_agence=nom)
    return RedirectResponse(url="/call1/prod?source=mes_rappels", status_code=303)


@router.post("/liberer-verrou")
async def liberer_verrou(
    cp_id: int = Form(...),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    with get_db_ctx() as conn:
        conn.execute("DELETE FROM verrous WHERE cp_id=? AND agent_id=?", (cp_id, agent["id"]))
    return RedirectResponse(url="/call1/prod", status_code=303)


def _label_activite(v):
    """19/11 user : nom de l activite tel que Google l ecrit (ex. Institut de massages, Salon de coiffure), lisible, sans code de recherche."""
    t = (v or "").strip().lower().replace("_", "-").replace(" ", "-").strip("-.")
    if not t:
        return ""
    t = re.sub(r"-(hainaut|mons|bruxelles|belgique)$", "", t)
    t = t.replace("-", " ").strip(" .")
    for a_, b_ in (("beaute", "beauté"), ("bien etre", "bien-être"), ("esthetique", "esthétique"), ("a domicile", "à domicile")):
        t = t.replace(a_, b_)
    return t[:1].upper() + t[1:]


templates.env.filters["activite_label"] = _label_activite


DERNIER_APPEL = "COALESCE((SELECT MAX(date_appel) FROM appels WHERE campagne_prospect_id=cp.id),'')"


def _plus_ancien_repondeur(conn, campagne_id, sauf=0):
    r = conn.execute(f"""
        SELECT cp.id FROM campagne_prospects cp
        WHERE cp.campagne_id=? AND cp.statut_actuel='messagerie' AND cp.id<>?
          AND cp.id NOT IN (SELECT cp_id FROM verrous)
        ORDER BY {DERNIER_APPEL} ASC, cp.id ASC LIMIT 1
    """, (campagne_id, sauf)).fetchone()
    return r["id"] if r else None


def _voisin_filtre(conn, campagne_id, statut, cp_id, sens):
    """10/11 user : navigation LINÉAIRE dans un filtre (ordre fixe = id), sans tourner en rond.
    sens='suiv' → fiche d'id juste supérieur ; sens='prec' → id juste inférieur. None = bout de liste."""
    if sens == "suiv":
        op, ordre = ">", "ASC"
    else:
        op, ordre = "<", "DESC"
    if statut == "messagerie":   # 05/12 user : Répondeur = la plus anciennement appelée en premier
        r = conn.execute(f"""
            SELECT cp.id FROM campagne_prospects cp
            WHERE cp.campagne_id=? AND cp.statut_actuel=? AND ({DERNIER_APPEL}, cp.id) {op}
                  (SELECT {DERNIER_APPEL}, cp.id FROM campagne_prospects cp WHERE cp.id=?)
              AND cp.id NOT IN (SELECT cp_id FROM verrous)
            ORDER BY {DERNIER_APPEL} {ordre}, cp.id {ordre} LIMIT 1
        """, (campagne_id, statut, cp_id)).fetchone()
        return r["id"] if r else None
    r = conn.execute(f"""
        SELECT cp.id FROM campagne_prospects cp
        WHERE cp.campagne_id=? AND cp.statut_actuel=? AND cp.id {op} ?
          AND cp.id NOT IN (SELECT cp_id FROM verrous)
        ORDER BY cp.id {ordre} LIMIT 1
    """, (campagne_id, statut, cp_id)).fetchone()
    return r["id"] if r else None


@router.post("/suivante")
async def suivante(
    cp_id: int = Form(...),
    source: str = Form(""),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    """Libère le verrou, marque la fiche comme skippée, charge la suivante dans le même pool."""
    with get_db_ctx() as conn:
        cp_row = conn.execute("SELECT campagne_id, prospect_id FROM campagne_prospects WHERE id=?", (cp_id,)).fetchone()
        if cp_row and cp_row["campagne_id"] == 88:
            conn.execute(
                "INSERT INTO appels (prospect_id, campagne_prospect_id, agent_id, statut, notes) VALUES (?,?,?,?,?)",
                (cp_row["prospect_id"], cp_id, agent["id"], "whatsapp_envoye", "Message WhatsApp Éloïse envoyé (manuel, via Suivante)")
            )
            conn.execute("UPDATE campagne_prospects SET statut_actuel='whatsapp_envoye' WHERE id=?", (cp_id,))
        conn.execute("DELETE FROM verrous WHERE cp_id=? AND agent_id=?", (cp_id, agent["id"]))
        if source not in FILTRES_STATUT:   # 10/11 : en filtre, l'ordre est fixe (pas de file tournante)
            conn.execute("UPDATE campagne_prospects SET skipped_at=? WHERE id=?",
                         (datetime.now().isoformat(), cp_id))
        _cleanup_locks(conn)

        next_id = None
        if source == 'rappels':
            is_admin = agent["role"] in ("admin", "superviseur")
            if is_admin:
                row = conn.execute("""
                    SELECT cp.id FROM campagne_prospects cp
                    JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
                    WHERE cp.statut_actuel='rappeler'
                      AND a.rappel_at < date('now')
                      AND cp.id NOT IN (SELECT cp_id FROM verrous)
                    ORDER BY cp.skipped_at ASC NULLS FIRST, a.rappel_at ASC
                    LIMIT 1
                """).fetchone()
            else:
                row = conn.execute("""
                    SELECT cp.id FROM campagne_prospects cp
                    JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
                    WHERE cp.statut_actuel='rappeler'
                      AND a.rappel_at < date('now')
                      AND cp.id NOT IN (SELECT cp_id FROM verrous)
                      AND cp.campagne_id IN (
                          SELECT DISTINCT c.id FROM campagnes c WHERE c.statut='active' AND (
                              EXISTS (SELECT 1 FROM campagne_agents ca WHERE ca.campagne_id=c.id AND ca.agent_id=?)
                              OR EXISTS (SELECT 1 FROM campagne_equipes ce JOIN agents ag ON ag.equipe_id=ce.equipe_id WHERE ce.campagne_id=c.id AND ag.id=?)
                          )
                      )
                    ORDER BY cp.skipped_at ASC NULLS FIRST, a.rappel_at ASC
                    LIMIT 1
                """, (agent["id"], agent["id"])).fetchone()
            if row: next_id = row["id"]
        elif source == 'pas_repondu':
            campagne = get_active_campagne(agent["id"], conn, is_admin=(agent["role"] == "admin"))
            if campagne:
                row = conn.execute("""
                    SELECT cp.id FROM campagne_prospects cp
                    WHERE cp.campagne_id=? AND cp.statut_actuel='pas_repondu'
                      AND cp.id NOT IN (SELECT cp_id FROM verrous)
                    ORDER BY cp.skipped_at ASC NULLS FIRST, cp.id ASC LIMIT 1
                """, (campagne["id"],)).fetchone()
                if row: next_id = row["id"]
        elif source in ('messagerie', 'ajoute', 'a_appeler', 'rdv_pris', 'bc_ok', 'vendu'):   # 10/11 : Suivante reste dans le filtre, ordre linéaire
            campagne = get_active_campagne(agent["id"], conn, is_admin=(agent["role"] == "admin"))
            if campagne:
                next_id = _voisin_filtre(conn, campagne["id"], source, cp_id, "suiv")
        else:
            campagne = get_active_campagne(agent["id"], conn, is_admin=(agent["role"] == "admin"))
            if campagne:
                next_id = _get_next_cp_id(agent["id"], campagne["id"], conn)

        fin_liste = False
        if not next_id or next_id == cp_id:
            # 10/11 user : bout de la liste → on reste sur la fiche en cours et on signale « Fin de la liste »
            next_id = cp_id
            fin_liste = True
        if next_id:
            expires_at = (datetime.now() + timedelta(minutes=LOCK_MINUTES)).isoformat()
            conn.execute("""
                INSERT OR REPLACE INTO verrous (cp_id, agent_id, locked_at, expires_at)
                VALUES (?, ?, ?, ?)
            """, (next_id, agent["id"], datetime.now().isoformat(), expires_at))

    redirect_source = source or "campagne"
    if fin_liste:
        return RedirectResponse(url=f"/call1/prod?source={redirect_source}&fin=1", status_code=303)
    return RedirectResponse(url=f"/call1/prod?source={redirect_source}", status_code=303)


@router.post("/precedente")
async def precedente(
    cp_id: int = Form(...),
    cible_id: int = Form(...),
    source: str = Form(""),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    """20/10 user : flèche ← = revenir à la fiche précédente (historique de l'onglet de l'agent).
    Libère la fiche actuelle SANS la marquer passée (pas de skipped_at) et reprend la précédente,
    seulement si elle est dans une campagne active de l'agent et que personne d'autre ne l'a ouverte."""
    ok = False
    with get_db_ctx() as conn:
        _cleanup_locks(conn)
        if source in FILTRES_STATUT:   # 10/11 : ← = fiche d'avant DANS LE FILTRE (ordre fixe), jamais l'historique
            cur = conn.execute("SELECT campagne_id FROM campagne_prospects WHERE id=?", (cp_id,)).fetchone()
            cible_id = (_voisin_filtre(conn, cur["campagne_id"], source, cp_id, "prec") if cur else None) or 0
            if not cible_id:
                return RedirectResponse(url=f"/call1/prod?source={source}", status_code=303)
        cible = conn.execute("SELECT campagne_id FROM campagne_prospects WHERE id=?", (cible_id,)).fetchone()
        autorisees = {c["id"] for c in get_agent_campagnes(agent["id"], conn, is_admin=(agent["role"] == "admin"))}
        prise = conn.execute("SELECT agent_id FROM verrous WHERE cp_id=?", (cible_id,)).fetchone()
        # 10/11 user : ← reste dans le filtre en cours (la fiche cible doit encore avoir ce statut)
        statut_cible = conn.execute("SELECT statut_actuel FROM campagne_prospects WHERE id=?", (cible_id,)).fetchone()
        filtre_ok = (source not in ('messagerie', 'pas_repondu', 'ajoute', 'a_appeler', 'rdv_pris', 'bc_ok', 'vendu')
                     or (statut_cible and statut_cible["statut_actuel"] == source))
        if cible and filtre_ok and cible["campagne_id"] in autorisees and (not prise or prise["agent_id"] == agent["id"]):
            conn.execute("DELETE FROM verrous WHERE agent_id=?", (agent["id"],))   # 1 fiche à la fois par agent
            expires_at = (datetime.now() + timedelta(minutes=LOCK_MINUTES)).isoformat()
            conn.execute("""
                INSERT OR REPLACE INTO verrous (cp_id, agent_id, locked_at, expires_at)
                VALUES (?, ?, ?, ?)
            """, (cible_id, agent["id"], datetime.now().isoformat(), expires_at))
            ok = True

    redirect_source = source or "campagne"
    return RedirectResponse(url=f"/call1/prod?source={redirect_source}" + ("" if ok else "&precedente=occupee"),
                            status_code=303)


@router.post("/prendre-messagerie")
async def prendre_messagerie(
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    """Charge la fiche messagerie la plus ancienne de la campagne active."""
    with get_db_ctx() as conn:
        campagne = get_active_campagne(agent["id"], conn, is_admin=(agent["role"] == "admin"))
        if not campagne:
            return RedirectResponse(url="/call1/prod", status_code=303)

        # Libère le verrou courant si présent (switch volontaire vers mode répondeur)
        conn.execute("DELETE FROM verrous WHERE agent_id=?", (agent["id"],))
        _cleanup_locks(conn)

        nid = _plus_ancien_repondeur(conn, campagne["id"])
        row = {"id": nid} if nid else None

        if not row:
            return RedirectResponse(url="/call1/prod?source=messagerie", status_code=303)

        expires_at = (datetime.now() + timedelta(minutes=LOCK_MINUTES)).isoformat()
        conn.execute("""
            INSERT OR REPLACE INTO verrous (cp_id, agent_id, locked_at, expires_at)
            VALUES (?, ?, ?, ?)
        """, (row["id"], agent["id"], datetime.now().isoformat(), expires_at))

    return RedirectResponse(url="/call1/prod?source=messagerie", status_code=303)


@router.post("/api/extend-verrou")
async def extend_verrou(
    cp_id: int = Form(...),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    expires_at = (datetime.now() + timedelta(minutes=LOCK_MINUTES)).isoformat()
    with get_db_ctx() as conn:
        conn.execute("""
            UPDATE verrous SET expires_at=?
            WHERE cp_id=? AND agent_id=?
        """, (expires_at, cp_id, agent["id"]))
    return JSONResponse({"ok": True, "seconds": LOCK_MINUTES * 60})


# ─────────────────────────────────────────
# Qualification
# ─────────────────────────────────────────

def _tel9(t):
    d = re.sub(r"\D", "", t or "")
    return d[-9:]


def _propager_statut_jumelles(conn, prospect_id, cp_id, statut):
    """14/10 : même numéro de téléphone dans une autre campagne (fiche jumelle) encore à appeler / répondeur / rappel
    → prend le même statut final, pour ne jamais rappeler un commerce qui vient de refuser (ou d'acheter).
    Pas de ligne dans appels (sinon les stats d'appels du jour compteraient des appels qui n'ont pas eu lieu)."""
    row = conn.execute("SELECT telephone FROM prospects WHERE id=?", (prospect_id,)).fetchone()
    t9 = _tel9(row["telephone"] if row else "")
    if len(t9) < 8:
        return 0
    jumelles = conn.execute("""
        SELECT cp.id FROM campagne_prospects cp JOIN prospects p ON p.id = cp.prospect_id
        WHERE cp.id <> ? AND cp.statut_actuel IN ('a_appeler','pas_repondu','messagerie','rappeler')
          AND replace(replace(replace(replace(replace(p.telephone,' ',''),'+',''),'.',''),'/',''),'-','') LIKE ?
    """, (cp_id, "%" + t9)).fetchall()
    for j in jumelles:
        conn.execute("UPDATE campagne_prospects SET statut_actuel=? WHERE id=?", (statut, j["id"]))
        conn.execute("DELETE FROM verrous WHERE cp_id=?", (j["id"],))
    return len(jumelles)


FILTRES_STATUT = ('messagerie', 'pas_repondu', 'ajoute', 'a_appeler', 'rdv_pris', 'bc_ok', 'vendu')


@router.get("/api/fiche-courante")
async def api_fiche_courante(agent=Depends(require_role("agent", "admin", "superviseur"))):
    """19/11 : fiche verrouillee par l agent (sert a detecter un ecran perime)."""
    with get_db_ctx() as conn:
        v = _get_agent_verrou(agent["id"], conn)
    return {"cp_id": v["cp_id"] if v else 0}


@router.post("/qualifier")
async def qualifier_fiche(
    request: Request,
    cp_id: int = Form(...),
    statut: str = Form(...),
    notes: str = Form(""),
    rappel_at: str = Form(None),
    motif_rappel: str = Form(""),
    commentaire_call1: str = Form(""),
    nom_contact: str = Form(""),
    prenom_contact: str = Form(""),
    fonction_contact: str = Form(""),
    profil_tel_fixe: str = Form(""),
    profil_tel_fixe2: str = Form(""),
    profil_tel_mobile: str = Form(""),
    profil_tel_mobile2: str = Form(""),
    next_cp: int = Form(0),   # 19/11 user : la fiche annoncee par l apercu = celle qui s ouvre apres la qualif
    source: str = Form(""),   # 10/11 user : après qualification on reste dans le filtre en cours
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    statuts_valides = ["rappeler", "pas_repondu", "messagerie", "pas_interesse", "ferme",
                       "bc_ok", "hors_cible", "liste_noire", "vendu", "ajoute"]   # 14/10 : vendu ; 10/11 : ajoute
    if statut not in statuts_valides:
        raise HTTPException(400, "Statut invalide")

    with get_db_ctx() as conn:
        cp = conn.execute(
            "SELECT * FROM campagne_prospects WHERE id=?", (cp_id,)
        ).fetchone()
        if not cp:
            raise HTTPException(404, "Fiche introuvable")

        # 19/11 : page PERIMEE (onglet restaure apres l appel...) : l agent a deja une AUTRE fiche verrouillee -> on n enregistre rien
        # sur la mauvaise fiche, on recharge la fiche courante
        _lk = conn.execute("SELECT cp_id FROM verrous WHERE agent_id=? AND expires_at>? ORDER BY locked_at DESC, id DESC LIMIT 1",
                           (agent["id"], datetime.now().isoformat())).fetchone()
        if _lk and _lk["cp_id"] != cp_id:
            return RedirectResponse(url="/call1/prod" + (f"?source={source}" if source in FILTRES_STATUT else ""), status_code=303)

        today = date.today().isoformat()

        if cp["agent_id"] != agent["id"]:
            conn.execute(
                "UPDATE campagne_prospects SET agent_id=?, date_affectation=? WHERE id=?",
                (agent["id"], today, cp_id)
            )
            conn.execute(
                "UPDATE prospects SET agent_id=?, date_affectation=CURRENT_TIMESTAMP WHERE id=?",
                (agent["id"], cp["prospect_id"])
            )

        agent_rappel_id = agent["id"] if statut == "rappeler" else None

        voisine_rep = None
        if source == "messagerie":
            _cleanup_locks(conn)
            voisine_rep = _voisin_filtre(conn, cp["campagne_id"], source, cp_id, "suiv")

        conn.execute("""
            INSERT INTO appels (
                prospect_id, campagne_prospect_id, agent_id, statut, notes,
                rappel_at, commentaire_call1, motif_rappel, agent_rappel_id,
                nom_contact, prenom_contact, fonction_contact,
                profil_tel_fixe, profil_tel_fixe2, profil_tel_mobile, profil_tel_mobile2
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            cp["prospect_id"], cp_id, agent["id"], statut, notes,
            rappel_at or None, commentaire_call1 or None, motif_rappel or None, agent_rappel_id,
            nom_contact, prenom_contact, fonction_contact,
            profil_tel_fixe, profil_tel_fixe2, profil_tel_mobile, profil_tel_mobile2,
        ))

        conn.execute(
            "UPDATE campagne_prospects SET statut_actuel=? WHERE id=?",
            (statut, cp_id)
        )

        # 14/10 : Refus / Hors cible / Liste noire / Vendu → repris par les fiches JUMELLES (même numéro) des autres
        # campagnes encore appelables (ex. La Louvière : camp. 85 coiff/esthé et camp. 14 resto contiennent les mêmes salons)
        if statut in ("pas_interesse", "hors_cible", "liste_noire", "vendu"):
            _propager_statut_jumelles(conn, cp["prospect_id"], cp_id, statut)

        if nom_contact or prenom_contact or profil_tel_fixe or profil_tel_mobile:
            conn.execute("""
                UPDATE prospects SET
                    nom_contact = COALESCE(NULLIF(?, ''), nom_contact),
                    prenom_contact = COALESCE(NULLIF(?, ''), prenom_contact),
                    fonction_contact = COALESCE(NULLIF(?, ''), fonction_contact),
                    profil_tel_fixe = COALESCE(NULLIF(?, ''), profil_tel_fixe),
                    profil_tel_fixe2 = COALESCE(NULLIF(?, ''), profil_tel_fixe2),
                    profil_tel_mobile = COALESCE(NULLIF(?, ''), profil_tel_mobile),
                    profil_tel_mobile2 = COALESCE(NULLIF(?, ''), profil_tel_mobile2)
                WHERE id=?
            """, (
                nom_contact, prenom_contact, fonction_contact,
                profil_tel_fixe, profil_tel_fixe2, profil_tel_mobile, profil_tel_mobile2,
                cp["prospect_id"]
            ))

        conn.execute(
            "UPDATE prospects SET garage=FALSE, garage_date_entree=NULL WHERE id=? AND garage=TRUE",
            (cp["prospect_id"],)
        )

        conn.execute("DELETE FROM verrous WHERE cp_id=? AND agent_id=?", (cp_id, agent["id"]))

        nom = conn.execute(
            "SELECT nom_agence FROM prospects WHERE id=?", (cp["prospect_id"],)
        ).fetchone()
        log_nom = nom["nom_agence"] if nom else None
        log_prospect_id = cp["prospect_id"]

        # Auto-charge la fiche suivante sans passer par l'écran vide
        next_cp_id = None
        campagne_next = get_active_campagne(agent["id"], conn, is_admin=(agent["role"] == "admin"))
        if campagne_next:
            _cleanup_locks(conn)
            if source == "messagerie":
                next_cp_id = voisine_rep if cp["campagne_id"] == campagne_next["id"] else None
                if not next_cp_id:
                    next_cp_id = _plus_ancien_repondeur(conn, campagne_next["id"], sauf=cp_id)
            elif source in FILTRES_STATUT:
                # la fiche qualifiée quitte le filtre : on prend la suivante, sinon la précédente (la plus proche)
                next_cp_id = _voisin_filtre(conn, campagne_next["id"], source, cp_id, "suiv")
                if not next_cp_id and statut != source:   # 19/11 : si la fiche RESTE dans le filtre (ex. Rep dans la liste Rep), pas de retour en arriere = fin de liste (sinon ping-pong entre les 2 dernieres fiches)
                    next_cp_id = _voisin_filtre(conn, campagne_next["id"], source, cp_id, "prec")
                if not next_cp_id and statut == source:   # 19/11 user : fin de liste Rep = retour au début de la liste
                    r0 = conn.execute("SELECT cp.id FROM campagne_prospects cp WHERE cp.campagne_id=? AND cp.statut_actuel=? AND cp.id<>? AND cp.id NOT IN (SELECT cp_id FROM verrous) ORDER BY cp.id ASC LIMIT 1", (campagne_next["id"], source, cp_id)).fetchone()
                    next_cp_id = r0["id"] if r0 else None
            else:
                next_cp_id = _get_next_cp_id(agent["id"], campagne_next["id"], conn)
            # 19/11 user : l apercu annonce une fiche -> c est CELLE-LA qui s ouvre (sinon numero appele different de l apercu)
            if next_cp and next_cp != cp_id:
                _st = (source,) if source in FILTRES_STATUT else ("a_appeler", "pas_repondu")
                ok = conn.execute("SELECT cp.id FROM campagne_prospects cp WHERE cp.id=? AND cp.campagne_id=? "
                    "AND cp.statut_actuel IN (%s) AND (cp.agent_id IS NULL OR cp.agent_id=?) "
                    "AND cp.id NOT IN (SELECT cp_id FROM verrous)" % ",".join("?" * len(_st)),
                    (next_cp, campagne_next["id"]) + _st + (agent["id"],)).fetchone()
                if ok:
                    next_cp_id = next_cp
            if next_cp_id:
                expires_at = (datetime.now() + timedelta(minutes=LOCK_MINUTES)).isoformat()
                conn.execute("""
                    INSERT OR REPLACE INTO verrous (cp_id, agent_id, locked_at, expires_at)
                    VALUES (?, ?, ?, ?)
                """, (next_cp_id, agent["id"], datetime.now().isoformat(), expires_at))

    log_action(agent["id"], f"qualifie_{statut}", get_ip(request),
               prospect_id=log_prospect_id,
               nom_agence=log_nom,
               details=motif_rappel or None)
    if source in FILTRES_STATUT:
        return RedirectResponse(url=f"/call1/prod?source={source}" + ("" if next_cp_id else "&fin=1"), status_code=303)
    return RedirectResponse(url="/call1/prod", status_code=303)


@router.post("/prendre-rdv")
async def prendre_rdv(
    cp_id: int = Form(...),
    commercial_id: int = Form(...),
    date_rdv: str = Form(...),
    heure_rdv: str = Form(...),
    commentaire_call1: str = Form(""),
    notes: str = Form(""),
    nom_contact: str = Form(""),
    prenom_contact: str = Form(""),
    fonction_contact: str = Form(""),
    profil_tel_fixe: str = Form(""),
    profil_tel_fixe2: str = Form(""),
    profil_tel_mobile: str = Form(""),
    profil_tel_mobile2: str = Form(""),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    if not commentaire_call1.strip():
        return JSONResponse({"ok": False, "msg": "Le commentaire est obligatoire pour prendre un RDV"})
    with get_db_ctx() as conn:
        cp = conn.execute(
            "SELECT * FROM campagne_prospects WHERE id=?", (cp_id,)
        ).fetchone()
        if not cp:
            return JSONResponse({"ok": False, "msg": "Fiche introuvable"})

        # Vérifier disponibilité du créneau
        slot_taken = conn.execute("""
            SELECT id FROM rdv WHERE commercial_id=? AND date_rdv=? AND heure_rdv=?
        """, (commercial_id, date_rdv, heure_rdv)).fetchone()
        visite_taken = conn.execute("""
            SELECT id FROM visites WHERE commercial_id=? AND date_visite=? AND heure_visite=?
        """, (commercial_id, date_rdv, heure_rdv)).fetchone()
        if slot_taken or visite_taken:
            return JSONResponse({"ok": False, "msg": "Ce créneau est déjà occupé"})
        # Vérifier tampon 1h : le slot précédent ne doit pas avoir de RDV
        # (une visite ne prend que 30 min, elle ne consomme pas de tampon)
        idx = HEURES_AGENDA.index(heure_rdv) if heure_rdv in HEURES_AGENDA else -1
        if idx > 0:
            prev_h = HEURES_AGENDA[idx - 1]
            prev_taken = conn.execute("""
                SELECT id FROM rdv WHERE commercial_id=? AND date_rdv=? AND heure_rdv=?
            """, (commercial_id, date_rdv, prev_h)).fetchone()
            if prev_taken:
                return JSONResponse({"ok": False, "msg": "Un RDV existe déjà dans l'heure précédente (tampon 1h requis)"})

        today = date.today().isoformat()

        conn.execute(
            "UPDATE campagne_prospects SET agent_id=?, date_affectation=?, statut_actuel='rdv_pris' WHERE id=?",
            (agent["id"], today, cp_id)
        )
        conn.execute(
            "UPDATE prospects SET agent_id=?, date_affectation=CURRENT_TIMESTAMP WHERE id=?",
            (agent["id"], cp["prospect_id"])
        )

        conn.execute("""
            INSERT INTO rdv (cp_id, commercial_id, agent_id, date_rdv, heure_rdv, commentaire_call1)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (cp_id, commercial_id, agent["id"], date_rdv, heure_rdv, commentaire_call1 or None))

        rdv_at = f"{date_rdv}T{heure_rdv}:00"
        conn.execute("""
            INSERT INTO appels (
                prospect_id, campagne_prospect_id, agent_id, statut,
                notes, rdv_at, commentaire_call1,
                nom_contact, prenom_contact, fonction_contact,
                profil_tel_fixe, profil_tel_fixe2, profil_tel_mobile, profil_tel_mobile2
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            cp["prospect_id"], cp_id, agent["id"], "rdv_pris",
            notes or None, rdv_at, commentaire_call1 or None,
            nom_contact, prenom_contact, fonction_contact,
            profil_tel_fixe, profil_tel_fixe2, profil_tel_mobile, profil_tel_mobile2,
        ))

        if nom_contact or prenom_contact:
            conn.execute("""
                UPDATE prospects SET
                    nom_contact = COALESCE(NULLIF(?, ''), nom_contact),
                    prenom_contact = COALESCE(NULLIF(?, ''), prenom_contact),
                    fonction_contact = COALESCE(NULLIF(?, ''), fonction_contact),
                    profil_tel_fixe = COALESCE(NULLIF(?, ''), profil_tel_fixe),
                    profil_tel_fixe2 = COALESCE(NULLIF(?, ''), profil_tel_fixe2),
                    profil_tel_mobile = COALESCE(NULLIF(?, ''), profil_tel_mobile),
                    profil_tel_mobile2 = COALESCE(NULLIF(?, ''), profil_tel_mobile2)
                WHERE id=?
            """, (
                nom_contact, prenom_contact, fonction_contact,
                profil_tel_fixe, profil_tel_fixe2, profil_tel_mobile, profil_tel_mobile2,
                cp["prospect_id"]
            ))

        conn.execute(
            "UPDATE prospects SET garage=FALSE, garage_date_entree=NULL WHERE id=? AND garage=TRUE",
            (cp["prospect_id"],)
        )
        conn.execute("DELETE FROM verrous WHERE cp_id=? AND agent_id=?", (cp_id, agent["id"]))

        prospect = conn.execute("SELECT * FROM prospects WHERE id=?", (cp["prospect_id"],)).fetchone()
        commercial = conn.execute("SELECT * FROM agents WHERE id=?", (commercial_id,)).fetchone()
        config = {r["cle"]: r["valeur"] for r in
                  conn.execute("SELECT cle, valeur FROM configuration").fetchall()}

    if prospect and prospect["email"]:
        try:
            _send_rdv_email(config, dict(prospect), dict(commercial) if commercial else None,
                            date_rdv, heure_rdv, commentaire_call1)
        except Exception:
            pass

    return JSONResponse({"ok": True})


@router.post("/prendre-visite")
async def prendre_visite(
    cp_id: int = Form(...),
    commercial_id: int = Form(...),
    date_visite: str = Form(...),
    heure_visite: str = Form(...),
    motif: str = Form(...),
    nom_contact: str = Form(""),
    prenom_contact: str = Form(""),
    fonction_contact: str = Form(""),
    profil_tel_fixe: str = Form(""),
    profil_tel_fixe2: str = Form(""),
    profil_tel_mobile: str = Form(""),
    profil_tel_mobile2: str = Form(""),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    with get_db_ctx() as conn:
        cp = conn.execute(
            "SELECT * FROM campagne_prospects WHERE id=?", (cp_id,)
        ).fetchone()
        if not cp:
            return JSONResponse({"ok": False, "msg": "Fiche introuvable"})
        if not motif or not motif.strip():
            return JSONResponse({"ok": False, "msg": "Motif obligatoire"})

        slot_taken = conn.execute("""
            SELECT id FROM rdv WHERE commercial_id=? AND date_rdv=? AND heure_rdv=?
        """, (commercial_id, date_visite, heure_visite)).fetchone()
        visite_taken = conn.execute("""
            SELECT id FROM visites WHERE commercial_id=? AND date_visite=? AND heure_visite=?
        """, (commercial_id, date_visite, heure_visite)).fetchone()
        if slot_taken or visite_taken:
            return JSONResponse({"ok": False, "msg": "Ce créneau est déjà occupé"})

        # Pas de tampon 1h pour une visite : elle ne prend que son créneau de 30 min,
        # ni consommé ni imposé aux créneaux voisins.

        # Volontairement indépendant de la table rdv et de campagne_prospects.statut_actuel :
        # une visite ne doit pas fausser les stats RDV/pipeline call1-call2.
        conn.execute("""
            INSERT INTO visites (cp_id, commercial_id, agent_id, date_visite, heure_visite, motif)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (cp_id, commercial_id, agent["id"], date_visite, heure_visite, motif.strip()))

        if nom_contact or prenom_contact:
            conn.execute("""
                UPDATE prospects SET
                    nom_contact = COALESCE(NULLIF(?, ''), nom_contact),
                    prenom_contact = COALESCE(NULLIF(?, ''), prenom_contact),
                    fonction_contact = COALESCE(NULLIF(?, ''), fonction_contact),
                    profil_tel_fixe = COALESCE(NULLIF(?, ''), profil_tel_fixe),
                    profil_tel_fixe2 = COALESCE(NULLIF(?, ''), profil_tel_fixe2),
                    profil_tel_mobile = COALESCE(NULLIF(?, ''), profil_tel_mobile),
                    profil_tel_mobile2 = COALESCE(NULLIF(?, ''), profil_tel_mobile2)
                WHERE id=?
            """, (
                nom_contact, prenom_contact, fonction_contact,
                profil_tel_fixe, profil_tel_fixe2, profil_tel_mobile, profil_tel_mobile2,
                cp["prospect_id"]
            ))

        # La fiche sort du pool d'appel (elle ne revient pas en "à appeler"), mais avec un statut
        # dédié : n'entre dans aucune stat RDV (statut 'rdv_pris' / table rdv) et ne crée pas d'appel.
        conn.execute(
            "UPDATE campagne_prospects SET statut_actuel='visite_prevue' "
            "WHERE id=? AND statut_actuel IN ('a_appeler','pas_repondu','rappeler','messagerie')",
            (cp_id,)
        )
        conn.execute("DELETE FROM verrous WHERE cp_id=? AND agent_id=?", (cp_id, agent["id"]))

    return JSONResponse({"ok": True})


# ─────────────────────────────────────────
# API JSON (agenda, commerciaux, historique)
# ─────────────────────────────────────────

@router.get("/api/commerciaux")
async def api_commerciaux(agent=Depends(require_role("agent", "admin", "superviseur"))):
    with get_db_ctx() as conn:
        rows = conn.execute("""
            SELECT id, nom, prenom FROM agents
            WHERE role IN ('admin', 'superviseur') AND actif=1
            ORDER BY nom
        """).fetchall()
    return JSONResponse([dict(r) for r in rows])


@router.get("/api/agenda")
async def api_agenda(
    commercial_id: int,
    date: str = Query(None),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    try:
        target = date_cls.fromisoformat(date) if date else date_cls.today()
    except (ValueError, AttributeError):
        target = date_cls.today()

    monday = target - timedelta(days=target.weekday())
    week_dates = [monday + timedelta(days=i) for i in range(7)]

    with get_db_ctx() as conn:
        rdvs = conn.execute("""
            SELECT r.date_rdv, r.heure_rdv, r.commentaire_call1,
                   p.nom_agence, a.nom_contact, a.prenom_contact,
                   p.telephone, a.profil_tel_fixe, a.profil_tel_mobile,
                   ag.prenom || ' ' || ag.nom as call1_nom
            FROM rdv r
            JOIN campagne_prospects cp ON cp.id = r.cp_id
            JOIN prospects p ON cp.prospect_id = p.id
            LEFT JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            LEFT JOIN agents ag ON ag.id = r.agent_id
            WHERE r.commercial_id=?
              AND r.date_rdv BETWEEN ? AND ?
        """, (commercial_id, week_dates[0].isoformat(), week_dates[6].isoformat())).fetchall()

        visites = conn.execute("""
            SELECT v.date_visite, v.heure_visite, v.motif,
                   p.nom_agence, a.nom_contact, a.prenom_contact,
                   p.telephone, a.profil_tel_fixe, a.profil_tel_mobile
            FROM visites v
            JOIN campagne_prospects cp ON cp.id = v.cp_id
            JOIN prospects p ON cp.prospect_id = p.id
            LEFT JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            WHERE v.commercial_id=?
              AND v.date_visite BETWEEN ? AND ?
        """, (commercial_id, week_dates[0].isoformat(), week_dates[6].isoformat())).fetchall()

        blocages = conn.execute("""
            SELECT date_blocage, heure FROM blocages
            WHERE commercial_id=? AND date_blocage BETWEEN ? AND ?
        """, (commercial_id, week_dates[0].isoformat(), week_dates[6].isoformat())).fetchall()

        commercial = conn.execute(
            "SELECT id, nom, prenom FROM agents WHERE id=?", (commercial_id,)
        ).fetchone()

    rdv_map     = {f"{r['date_rdv']}|{r['heure_rdv']}": dict(r) for r in rdvs}
    visite_map  = {f"{v['date_visite']}|{v['heure_visite']}": dict(v) for v in visites}
    blocage_set = {f"{b['date_blocage']}|{b['heure']}" for b in blocages}

    grid = {}
    for d in week_dates:
        ds = d.isoformat()
        grid[ds] = {}
        for i, h in enumerate(HEURES_AGENDA):
            key = f"{ds}|{h}"
            rdv = rdv_map.get(key)
            visite = visite_map.get(key)
            bloque = key in blocage_set
            # Bloquer le slot suivant un RDV (tampon 1h = 2 slots de 30min).
            # Une visite ne prend que 30 min : elle ne déclenche pas de tampon.
            if not bloque and i > 0:
                prev_key = f"{ds}|{HEURES_AGENDA[i - 1]}"
                if prev_key in rdv_map:
                    bloque = True
            grid[ds][h] = {
                "libre": rdv is None and visite is None and not bloque,
                "rdv": rdv,
                "visite": visite,
                "bloque": bloque,
            }

    return JSONResponse({
        "commercial_id": commercial_id,
        "commercial_nom": f"{commercial['prenom']} {commercial['nom']}" if commercial else "",
        "semaine_debut": week_dates[0].isoformat(),
        "semaine_fin": week_dates[6].isoformat(),
        "dates": [d.isoformat() for d in week_dates],
        "heures": HEURES_AGENDA,
        "grid": grid,
    })


@router.get("/api/historique/{cp_id}")
async def api_historique(
    cp_id: int,
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    with get_db_ctx() as conn:
        rows = conn.execute("""
            SELECT a.statut, a.date_appel, a.motif_rappel, a.rappel_at,
                   a.commentaire_call1, ag.prenom || ' ' || ag.nom as agent_nom
            FROM appels a
            JOIN agents ag ON ag.id = a.agent_id
            WHERE a.campagne_prospect_id=?
            ORDER BY a.date_appel ASC
        """, (cp_id,)).fetchall()
    return JSONResponse([dict(r) for r in rows])


# ─────────────────────────────────────────
# Autosave + Recherche + Envoi lien
# ─────────────────────────────────────────

@router.post("/autosave")
async def autosave_fiche(
    cp_id: int = Form(...),
    notes: str = Form(""),
    email: str = Form(""),
    nom_contact: str = Form(""),
    prenom_contact: str = Form(""),
    fonction_contact: str = Form(""),
    profil_tel_fixe: str = Form(""),
    profil_tel_fixe2: str = Form(""),
    profil_tel_mobile: str = Form(""),
    profil_tel_mobile2: str = Form(""),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    with get_db_ctx() as conn:
        cp = conn.execute(
            "SELECT * FROM campagne_prospects WHERE id=?", (cp_id,)
        ).fetchone()
        if not cp:
            return JSONResponse({"ok": False})

        conn.execute("""
            UPDATE prospects SET
                email = CASE WHEN ? != '' THEN ? ELSE email END,
                nom_contact = CASE WHEN ? != '' THEN ? ELSE nom_contact END,
                prenom_contact = CASE WHEN ? != '' THEN ? ELSE prenom_contact END,
                fonction_contact = CASE WHEN ? != '' THEN ? ELSE fonction_contact END,
                profil_tel_fixe = CASE WHEN ? != '' THEN ? ELSE profil_tel_fixe END,
                profil_tel_fixe2 = CASE WHEN ? != '' THEN ? ELSE profil_tel_fixe2 END,
                profil_tel_mobile = CASE WHEN ? != '' THEN ? ELSE profil_tel_mobile END,
                profil_tel_mobile2 = CASE WHEN ? != '' THEN ? ELSE profil_tel_mobile2 END
            WHERE id=?
        """, (
            email, email,
            nom_contact, nom_contact, prenom_contact, prenom_contact,
            fonction_contact, fonction_contact, profil_tel_fixe, profil_tel_fixe,
            profil_tel_fixe2, profil_tel_fixe2, profil_tel_mobile, profil_tel_mobile,
            profil_tel_mobile2, profil_tel_mobile2, cp["prospect_id"]
        ))

        appel = conn.execute(
            "SELECT id FROM appels WHERE campagne_prospect_id=? ORDER BY id DESC LIMIT 1",
            (cp_id,)
        ).fetchone()
        if appel:
            conn.execute("""
                UPDATE appels SET
                    notes=?,
                    nom_contact=CASE WHEN ? != '' THEN ? ELSE nom_contact END,
                    prenom_contact=CASE WHEN ? != '' THEN ? ELSE prenom_contact END,
                    fonction_contact=CASE WHEN ? != '' THEN ? ELSE fonction_contact END,
                    profil_tel_fixe=CASE WHEN ? != '' THEN ? ELSE profil_tel_fixe END,
                    profil_tel_fixe2=CASE WHEN ? != '' THEN ? ELSE profil_tel_fixe2 END,
                    profil_tel_mobile=CASE WHEN ? != '' THEN ? ELSE profil_tel_mobile END,
                    profil_tel_mobile2=CASE WHEN ? != '' THEN ? ELSE profil_tel_mobile2 END
                WHERE id=?
            """, (
                notes,
                nom_contact, nom_contact, prenom_contact, prenom_contact,
                fonction_contact, fonction_contact, profil_tel_fixe, profil_tel_fixe,
                profil_tel_fixe2, profil_tel_fixe2, profil_tel_mobile, profil_tel_mobile,
                profil_tel_mobile2, profil_tel_mobile2, appel["id"]
            ))

    return JSONResponse({"ok": True})


# ──────────────────────────────────────────────────────────────────────
# 26/10 user : ajouter à la main une fiche Google absente du scraping
# (les « autres commerces » proposés par Google sur une fiche) pour en
# faire un RDV. Lien Google collé → nom pré-rempli ; doublon vérifié par téléphone.
# ──────────────────────────────────────────────────────────────────────
import asyncio as _asyncio
from urllib.parse import quote_plus
_SEM_LECTURE_GOOGLE = _asyncio.Semaphore(2)   # 2 lectures Google en même temps max (mémoire serveur)
_HOTES_GOOGLE = ("google.com", "google.be", "google.fr", "google.nl", "goo.gl", "maps.app.goo.gl", "g.co", "g.page")


def _hote_google(url: str) -> bool:
    from urllib.parse import urlparse
    try:
        u = urlparse(url)
    except ValueError:
        return False
    h = (u.hostname or "").lower()
    return u.scheme in ("http", "https") and any(h == d or h.endswith("." + d) for d in _HOTES_GOOGLE)


def _infos_lien_google(url: str) -> dict:
    """Nom (et place_id s'il y est) lus dans l'adresse d'une page Google Maps / recherche Google."""
    from urllib.parse import urlparse, parse_qs, unquote_plus
    u = urlparse(url)
    nom = ""
    m = re.search(r"/maps/place/([^/@?]+)", u.path)
    if m:
        nom = unquote_plus(m.group(1))
    else:
        qs = parse_qs(u.query)
        nom = (qs.get("q") or [""])[0]
        if nom.startswith("place_id:"):
            nom = ""
    pid = re.search(r"place_id[:=](ChIJ[\w-]{10,})", unquote_plus(url))
    return {"nom": nom.strip()[:150], "place_id": pid.group(1) if pid else ""}


def _chiffres_tel(t: str) -> str:
    """9 derniers chiffres (0471.. / +32471.. / 0032471.. → même clé)."""
    d = re.sub(r"\D", "", t or "")
    return d[-9:] if len(d) >= 8 else ""


@router.get("/api/lien-google")
async def api_lien_google(
    url: str = "",
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    url = url.strip()
    if not _hote_google(url):
        return JSONResponse({"ok": False, "erreur": "Collez un lien Google (Maps ou recherche)."})
    # Lien court (maps.app.goo.gl…) → on suit les redirections, uniquement vers Google
    from urllib.parse import urlparse
    if "google." not in (urlparse(url).hostname or "").lower():
        import httpx
        try:
            async with httpx.AsyncClient(timeout=6, follow_redirects=False) as client:
                for _ in range(5):
                    r = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
                    loc = r.headers.get("location")
                    if r.status_code not in (301, 302, 303, 307, 308) or not loc:
                        break
                    if not _hote_google(loc):   # le lien court sort de Google → refusé
                        return JSONResponse({"ok": False, "erreur": "Ce lien ne mène pas à une page Google."})
                    url = loc
        except Exception:
            return JSONResponse({"ok": False, "erreur": "Lien Google illisible, recopiez-le."})
        if "google." not in (urlparse(url).hostname or "").lower():
            return JSONResponse({"ok": False, "erreur": "Ce lien ne mène pas à une page Google."})
    infos = _infos_lien_google(url)
    # Téléphone, adresse, activité : lus sur la page Google (navigateur invisible, gratuit)
    page = {}
    if _hote_google(url):
        import json, os
        cible = url
        if "/maps" not in url and infos["nom"]:   # recherche Google → même recherche dans Maps
            cible = "https://www.google.com/maps/search/?api=1&hl=fr&query=" + quote_plus(infos["nom"])
        try:
            await _asyncio.wait_for(_SEM_LECTURE_GOOGLE.acquire(), timeout=30)
        except _asyncio.TimeoutError:
            return JSONResponse({**infos, "ok": True, "url": url[:1000]})
        try:
            proc = None
            try:
                proc = await _asyncio.create_subprocess_exec(
                    "/usr/bin/python3", os.path.join(os.path.dirname(__file__), "..", "scripts", "lire_fiche_google.py"),
                    cible, infos["nom"],
                    stdout=_asyncio.subprocess.PIPE, stderr=_asyncio.subprocess.DEVNULL)
                out, _ = await _asyncio.wait_for(proc.communicate(), timeout=75)
                page = json.loads(out.decode() or "{}")
            except Exception:
                if proc and proc.returncode is None:
                    proc.kill()
                    await proc.wait()
        finally:
            _SEM_LECTURE_GOOGLE.release()
    res = {"ok": True, "url": url[:1000], **infos}
    for k in ("nom", "telephone", "adresse", "code_postal", "ville", "activite", "note", "nb_avis", "place_id"):
        if isinstance(page.get(k), str) and page[k].strip():
            res[k] = page[k].strip()[:200]
    return JSONResponse(res)


@router.post("/api/ajouter-fiche")
async def api_ajouter_fiche(
    request: Request,
    nom_agence: str = Form(...),
    telephone: str = Form(...),
    adresse: str = Form(""),
    code_postal: str = Form(""),
    ville: str = Form(""),
    activite: str = Form(""),
    lien_google: str = Form(""),
    note: str = Form(""),
    nb_avis: str = Form(""),
    place_id: str = Form(""),
    campagne_id: int = Form(...),
    forcer: int = Form(0),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    nom_agence = nom_agence.strip()[:150]
    telephone = telephone.strip()[:40]
    cle = _chiffres_tel(telephone)
    if not nom_agence or not cle:
        return JSONResponse({"ok": False, "erreur": "Nom et téléphone obligatoires."})
    lien_google = lien_google.strip()[:1000]
    if lien_google and not _hote_google(lien_google):
        lien_google = ""
    # place_id lu sur la page Google (lien NFC = avis Google), sinon celui écrit dans le lien
    place_id = place_id.strip() if re.fullmatch(r"ChIJ[\w-]{10,100}", place_id.strip()) else ""
    if not place_id and lien_google:
        place_id = _infos_lien_google(lien_google)["place_id"]
    try:
        note_g = float(note.replace(",", ".").strip())
        note_g = note_g if 1 <= note_g <= 5 else None
    except ValueError:
        note_g = None
    nb = re.sub(r"\D", "", nb_avis)[:7]
    nb_avis_g = int(nb) if nb else None
    if note_g is not None and nb_avis_g is None:   # 26/10 user : une note Google a toujours un nombre d'avis
        return JSONResponse({"ok": False, "erreur": "Note Google saisie : le nombre d'avis est obligatoire."})

    with get_db_ctx() as conn:
        _cleanup_locks(conn)
        campagnes = {c["id"]: c["nom"] for c in get_agent_campagnes(agent["id"], conn, is_admin=(agent["role"] == "admin"))}
        if campagne_id not in campagnes:
            return JSONResponse({"ok": False, "erreur": "Campagne non disponible."})

        # Doublon : même téléphone (fiche ou profil saisi) ou même fiche Google
        doublons = []
        ids = set()
        for r in conn.execute("SELECT id, telephone, place_id FROM prospects"):
            if _chiffres_tel(r["telephone"]) == cle or (place_id and r["place_id"] == place_id):
                ids.add(r["id"])
        for r in conn.execute("""
            SELECT cp.prospect_id, a.profil_tel_fixe, a.profil_tel_fixe2, a.profil_tel_mobile, a.profil_tel_mobile2
            FROM appels a JOIN campagne_prospects cp ON cp.id = a.campagne_prospect_id
            WHERE COALESCE(a.profil_tel_fixe, a.profil_tel_fixe2, a.profil_tel_mobile, a.profil_tel_mobile2) IS NOT NULL
        """):
            if any(_chiffres_tel(r[k]) == cle for k in ("profil_tel_fixe", "profil_tel_fixe2", "profil_tel_mobile", "profil_tel_mobile2")):
                ids.add(r["prospect_id"])
        for pid in list(ids)[:10]:
            for cpr in conn.execute("""
                SELECT cp.id AS cp_id, cp.campagne_id, cp.statut_actuel, c.nom AS campagne,
                       p.nom_agence, p.ville
                FROM campagne_prospects cp
                JOIN campagnes c ON c.id = cp.campagne_id
                JOIN prospects p ON p.id = cp.prospect_id
                WHERE cp.prospect_id = ?
            """, (pid,)).fetchall():
                doublons.append({
                    "nom_agence": cpr["nom_agence"], "ville": cpr["ville"] or "",
                    "campagne": cpr["campagne"], "statut": cpr["statut_actuel"],
                    "cp_id": cpr["cp_id"] if cpr["campagne_id"] in campagnes else None,
                })
        if doublons and not forcer:
            return JSONResponse({"ok": False, "doublons": doublons})

        conn.execute("""
            INSERT INTO prospects
                (nom_agence, telephone, adresse, ville, code_postal, google_rating, review_count,
                 review_link, place_id, activite, source, statut_email, agent_id, date_affectation)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (nom_agence, telephone, adresse.strip()[:200] or None, ville.strip()[:100] or None,
              code_postal.strip()[:10] or None, note_g, nb_avis_g, (lien_google if (lien_google or "")[:4].lower() == "http" else None), place_id or None,
              activite.strip()[:100] or None, "ajout_manuel_google", "ok_envoi_mail",
              agent["id"], datetime.now().isoformat()))
        prospect_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("""
            INSERT INTO campagne_prospects (campagne_id, prospect_id, agent_id, date_affectation, statut_actuel)
            VALUES (?,?,?,?,'a_appeler')
        """, (campagne_id, prospect_id, agent["id"], date.today().isoformat()))
        cp_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        # La nouvelle fiche s'ouvre tout de suite chez cet agent (1 fiche à la fois)
        conn.execute("DELETE FROM verrous WHERE agent_id=?", (agent["id"],))
        conn.execute("""
            INSERT OR REPLACE INTO verrous (cp_id, agent_id, locked_at, expires_at)
            VALUES (?, ?, ?, ?)
        """, (cp_id, agent["id"], datetime.now().isoformat(),
              (datetime.now() + timedelta(minutes=LOCK_MINUTES)).isoformat()))

    log_action(agent["id"], "fiche_ajoutee_manuelle", get_ip(request),
               prospect_id=cp_id, nom_agence=nom_agence,
               details=f"campagne {campagne_id}" + (" (doublon forcé)" if doublons else ""))
    return JSONResponse({"ok": True, "cp_id": cp_id})


# 26/10 user : alerte du prochain RAPPEL à côté du bouton Agenda (heure en évidence, clignote)
@router.get("/api/prochain-rdv")
async def api_prochain_rdv(agent=Depends(require_role("admin", "commercial"))):
    from zoneinfo import ZoneInfo
    maintenant = datetime.now(ZoneInfo("Europe/Brussels"))   # rappel_at = heure belge
    # rappel gardé 30 min après l'heure
    limite = maintenant - timedelta(minutes=30)
    with get_db_ctx() as conn:
        # 26/10 user : « j'ai plusieurs prochains aujourd'hui » = ses RAPPELS (pas les RDV commerciaux)
        rp = conn.execute("""
            SELECT cp.id AS cp_id, substr(replace(a.rappel_at, 'T', ' '), 1, 10) AS date_rdv,
                   substr(replace(a.rappel_at, 'T', ' '), 12, 5) AS heure_rdv, p.nom_agence, p.ville,
                   a.motif_rappel
            FROM campagne_prospects cp
            JOIN prospects p ON p.id = cp.prospect_id
            JOIN appels a ON a.id = (SELECT MAX(id) FROM appels WHERE campagne_prospect_id = cp.id)
            WHERE a.agent_rappel_id = ? AND cp.statut_actuel = 'rappeler'
              AND substr(replace(a.rappel_at, 'T', ' '), 1, 16) >= ?
            ORDER BY substr(replace(a.rappel_at, 'T', ' '), 1, 16)
            LIMIT 1
        """, (agent["id"], limite.strftime("%Y-%m-%d %H:%M"))).fetchone()
    # 26/10 user : « ne s'affiche que les rappels » → la pastille ne montre que le prochain rappel
    choix = dict(rp, type="rappel") if rp else None
    if not choix:
        return JSONResponse({"rdv": None})
    d = choix
    try:
        quand = datetime.strptime(f"{d['date_rdv']} {d['heure_rdv']}", "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo("Europe/Brussels"))
        d["minutes"] = int((quand - maintenant).total_seconds() // 60)
    except ValueError:
        d["minutes"] = None
    return JSONResponse({"rdv": d})


@router.get("/search")
async def search_fiches(
    q: str = "",
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    q = q.strip()
    if len(q) < 2:
        return JSONResponse([])
    term = f"%{q}%"
    with get_db_ctx() as conn:
        rows = conn.execute("""
            SELECT cp.id as cp_id, cp.statut_actuel, p.nom_agence,
                   a.nom_contact, a.prenom_contact,
                   p.telephone, a.profil_tel_fixe, a.profil_tel_mobile
            FROM campagne_prospects cp
            JOIN prospects p ON cp.prospect_id = p.id
            LEFT JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            WHERE (cp.agent_id = ?
                   OR (cp.agent_id IS NULL AND (? = 'admin' OR EXISTS (SELECT 1 FROM campagne_agents ca WHERE ca.campagne_id=cp.campagne_id AND ca.agent_id=?))))
            AND (
                p.nom_agence LIKE ? COLLATE NOCASE
                OR a.nom_contact LIKE ? COLLATE NOCASE
                OR a.prenom_contact LIKE ? COLLATE NOCASE
                OR p.telephone LIKE ?
                OR a.profil_tel_fixe LIKE ?
                OR a.profil_tel_mobile LIKE ?
            )
            ORDER BY CASE cp.statut_actuel
                WHEN 'rdv_pris' THEN 0 WHEN 'rappeler' THEN 1
                WHEN 'bc_ok' THEN 2 WHEN 'a_appeler' THEN 3 ELSE 4 END
            LIMIT 12
        """, (agent["id"], agent["role"], agent["id"], term, term, term, term, term, term)).fetchall()
    return JSONResponse([dict(r) for r in rows])


@router.post("/envoyer-lien")
async def envoyer_lien_presentation(
    request: Request,
    prospect_id: int = Form(...),
    email_to: str = Form(default=""),
    message: str = Form(default=""),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    with get_db_ctx() as conn:
        prospect = conn.execute("SELECT * FROM prospects WHERE id=?", (prospect_id,)).fetchone()
        config = {r["cle"]: r["valeur"] for r in
                  conn.execute("SELECT cle, valeur FROM configuration").fetchall()}

    dest = email_to.strip() or (prospect["email"] if prospect else "")
    if not prospect or not dest:
        return JSONResponse({"ok": False, "msg": "Pas d'email pour ce prospect"})

    subject = f"Votre profil HelloPass — {prospect['nom_agence']}"
    url = prospect["hellovecard_url"] or "https://hellostar.be/friture-resto.html"
    raw_message = message.strip() or "22,5€/mois au lieu de 225€/mois\npour les 8 outils indispensables à\nvotre business.\n\nPassez une belle journée."
    # Retire une éventuelle ligne URL brute déjà présente dans le texte (le lien a maintenant son propre bouton)
    note_lines = [l for l in raw_message.splitlines() if l.strip() and not l.strip().startswith("http")]
    message_perso = "\n".join(note_lines) or "Passez une belle journée."

    try:
        full_html = _wrap_html_prospection(url, message_perso)
        _send_email(config, dest, subject, "", full_html=full_html)
        log_action(agent["id"], "email_envoye", get_ip(request),
                   prospect_id=prospect_id,
                   nom_agence=prospect["nom_agence"] if prospect else None,
                   details=dest)
        return JSONResponse({"ok": True, "msg": "Email envoyé"})
    except Exception as e:
        return JSONResponse({"ok": False, "msg": str(e)})


@router.post("/envoyer-sms")
async def envoyer_sms_presentation(
    request: Request,
    prospect_id: int = Form(...),
    tel_to: str = Form(default=""),
    message: str = Form(default=""),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    with get_db_ctx() as conn:
        prospect = conn.execute("SELECT * FROM prospects WHERE id=?", (prospect_id,)).fetchone()
        config = {r["cle"]: r["valeur"] for r in
                  conn.execute("SELECT cle, valeur FROM configuration").fetchall()}

    dest = tel_to.strip() or (prospect["profil_tel_mobile"] if prospect else "")
    if not prospect or not dest:
        return JSONResponse({"ok": False, "msg": "Pas de numéro mobile pour ce prospect"})

    url = prospect["hellovecard_url"] or "https://hellostar.be/friture-resto.html"
    text = message.strip() or f"22,5€/mois au lieu de 225€/mois\npour les 8 outils indispensables à\nvotre business.\n{url}"

    try:
        _send_sms(config, dest, text)
        log_action(agent["id"], "sms_envoye", get_ip(request),
                   prospect_id=prospect_id,
                   nom_agence=prospect["nom_agence"] if prospect else None,
                   details=dest)
        return JSONResponse({"ok": True, "msg": "SMS envoyé"})
    except Exception as e:
        return JSONResponse({"ok": False, "msg": str(e)})


@router.post("/prendre-garage")
async def prendre_fiche_garage(
    prospect_id: int = Form(...),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    with get_db_ctx() as conn:
        prospect = conn.execute(
            "SELECT * FROM prospects WHERE id=? AND garage=TRUE", (prospect_id,)
        ).fetchone()
        if not prospect:
            raise HTTPException(404, "Fiche garage introuvable")

        campagne = get_active_campagne(agent["id"], conn, is_admin=(agent["role"] == "admin"))
        if not campagne:
            raise HTTPException(400, "Aucune campagne active")

        today = date.today().isoformat()
        existing = conn.execute(
            "SELECT * FROM campagne_prospects WHERE prospect_id=? AND campagne_id=?",
            (prospect_id, campagne["id"])
        ).fetchone()

        if existing:
            conn.execute("""
                UPDATE campagne_prospects
                SET agent_id=?, statut_actuel='a_appeler', date_affectation=?
                WHERE prospect_id=? AND campagne_id=?
            """, (agent["id"], today, prospect_id, campagne["id"]))
            cp_id = existing["id"]
        else:
            cur = conn.execute("""
                INSERT INTO campagne_prospects
                (campagne_id, prospect_id, agent_id, date_affectation, statut_actuel)
                VALUES (?, ?, ?, ?, 'a_appeler')
            """, (campagne["id"], prospect_id, agent["id"], today))
            cp_id = cur.lastrowid

        conn.execute("""
            UPDATE prospects SET agent_id=?, date_affectation=CURRENT_TIMESTAMP, garage=FALSE
            WHERE id=?
        """, (agent["id"], prospect_id))

        _cleanup_locks(conn)
        if not _get_agent_verrou(agent["id"], conn):
            expires_at = (datetime.now() + timedelta(minutes=LOCK_MINUTES)).isoformat()
            conn.execute("""
                INSERT OR REPLACE INTO verrous (cp_id, agent_id, locked_at, expires_at)
                VALUES (?, ?, ?, ?)
            """, (cp_id, agent["id"], datetime.now().isoformat(), expires_at))

    return RedirectResponse(url="/call1/prod", status_code=303)


# ─────────────────────────────────────────
# Recap
# ─────────────────────────────────────────

@router.get("/recap", response_class=HTMLResponse)
async def call1_recap(request: Request, creer_ok: int = 0, creer_err: str = "", agent=Depends(require_role("agent", "admin", "superviseur"))):
    with get_db_ctx() as conn:
        if agent["role"] == "superviseur":
            agents_list = conn.execute("""
                SELECT a.* FROM agents a WHERE a.equipe_id = (
                    SELECT equipe_id FROM agents WHERE id=?
                ) AND a.role='agent'
            """, (agent["id"],)).fetchall()
        elif agent["role"] == "admin":
            agents_list = conn.execute(
                "SELECT * FROM agents WHERE role='agent' AND actif=1 ORDER BY nom"
            ).fetchall()
        else:
            agents_list = [agent]

        agent_stats = []
        for ag in agents_list:
            s = _get_recap_stats(ag["id"], conn)
            s["agent"] = dict(ag)
            agent_stats.append(s)

        my_stats = _get_recap_stats(agent["id"], conn)
        my_stats["agent"] = dict(agent)

    return templates.TemplateResponse("call1_recap.html", {
        "request": request,
        "agent": agent,
        "my_stats": my_stats,
        "agent_stats": agent_stats if agent["role"] in ("superviseur", "admin") else None,
        "creer_ok": creer_ok,
        "creer_err": creer_err,
    })


def _get_recap_stats(agent_id: int, conn) -> dict:
    stats = {}
    stats["recues"] = conn.execute(
        "SELECT COUNT(*) as c FROM campagne_prospects WHERE agent_id=?", (agent_id,)
    ).fetchone()["c"]
    stats["traitees"] = conn.execute("""
        SELECT COUNT(DISTINCT cp.id) as c FROM campagne_prospects cp
        WHERE cp.agent_id=? AND cp.statut_actuel NOT IN ('a_appeler','rappeler','pas_repondu')
    """, (agent_id,)).fetchone()["c"]
    stats["refus"] = conn.execute("""
        SELECT COUNT(*) as c FROM campagne_prospects
        WHERE agent_id=? AND statut_actuel IN ('pas_interesse','hors_cible','ferme')
    """, (agent_id,)).fetchone()["c"]
    stats["rdv"] = conn.execute(
        "SELECT COUNT(*) as c FROM campagne_prospects WHERE agent_id=? AND statut_actuel='rdv_pris'",
        (agent_id,)
    ).fetchone()["c"]
    stats["bc"] = conn.execute("""
        SELECT COUNT(*) as c FROM campagne_prospects
        WHERE agent_id=? AND statut_actuel IN ('bc_ok','paiement_recu','en_attente_photos','profils_crees','dossier_termine')
    """, (agent_id,)).fetchone()["c"]

    fin = conn.execute("""
        SELECT COALESCE(SUM(a.prix_final),0) as ca, COUNT(*) as nb_ventes,
               COALESCE(SUM(a.code_promo),0) as total_promo
        FROM appels a
        JOIN campagne_prospects cp ON cp.id = a.campagne_prospect_id
        WHERE a.agent_id=? AND a.statut='bc_ok'
          AND a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
    """, (agent_id,)).fetchone()

    stats["ca"] = fin["ca"] or 0
    stats["nb_ventes"] = fin["nb_ventes"] or 0
    stats["total_promo"] = fin["total_promo"] or 0
    stats["nb_profils"] = conn.execute("""
        SELECT COALESCE(SUM(CASE
            WHEN pack_commande IN ('Pack Business','Pack Business+') THEN COALESCE(nb_cartes, 0)
            WHEN pack_commande = 'Chef + 2 agents' THEN 3
            WHEN pack_commande = 'Chef + 3 agents' THEN 4
            WHEN pack_commande = 'Chef + 4 agents' THEN 5
            WHEN pack_commande = 'Chef + 5 agents' THEN 6
            WHEN pack_commande = 'Carte Black-Gold' THEN 1
            ELSE 0 END),0) as nb
        FROM appels WHERE agent_id=? AND statut='bc_ok'
    """, (agent_id,)).fetchone()["nb"]

    ca = stats["ca"]
    if ca <= 1000:
        taux = 0.30
    elif ca <= 2000:
        taux = 0.33
    elif ca <= 3000:
        taux = 0.36
    elif ca <= 4000:
        taux = 0.39
    else:
        taux = 0.40
    stats["taux_commission"] = taux
    stats["commission"] = round(ca * taux, 2)
    stats["moy_par_profil"] = round(stats["ca"] / stats["nb_profils"], 2) if stats["nb_profils"] > 0 else 0
    stats["promo_par_vente"] = round(stats["total_promo"] / stats["nb_ventes"], 2) if stats["nb_ventes"] > 0 else 0
    total_quals = stats["bc"] + stats["refus"]
    stats["pct_refus_bc"] = round(stats["refus"] / total_quals * 100, 1) if total_quals > 0 else 0
    return stats


# ─────────────────────────────────────────
# Helpers email
# ─────────────────────────────────────────

HV_EMAIL_HEADER = """
<div style="background:#0d1a6e;padding:22px 30px;text-align:center;border-radius:8px 8px 0 0;">
  <div style="color:#4dd9e0;font-family:Arial,sans-serif;font-size:13px;font-weight:800;letter-spacing:3px;text-transform:uppercase;margin-bottom:8px;">HELLOPASS</div>
  <div style="color:#f5a623;font-family:Georgia,serif;font-size:16px;font-style:italic;font-weight:700;line-height:1.4;">Les 8 outils indispensables pour faire tourner votre commerce pour 22,5€/mois au lieu de 225€.</div>
</div>
"""

HV_EMAIL_FOOTER = """
<div style="background:#0d1a6e;padding:18px 30px;text-align:center;border-radius:0 0 8px 8px;margin-top:0;">
  <div style="color:#f5a623;font-family:Arial,sans-serif;font-size:12px;font-weight:700;letter-spacing:1px;margin-bottom:6px;">HelloPass Belgium — HelloStar</div>
  <div style="color:#4dd9e0;font-family:Arial,sans-serif;font-size:11px;line-height:1.8;">
    Tél. <a href="tel:+32478114101" style="color:#4dd9e0;text-decoration:none;">0478 114 101</a>
    &nbsp;|&nbsp;
    <a href="mailto:contact@hellostar.be" style="color:#4dd9e0;text-decoration:none;">contact@hellostar.be</a>
  </div>
  <div style="color:#6a8fc4;font-family:Arial,sans-serif;font-size:10px;margin-top:4px;">
    <a href="https://hellopass.be" style="color:#6a8fc4;text-decoration:none;">hellopass.be</a>
    &nbsp;|&nbsp;
    <a href="https://hellostar.be" style="color:#6a8fc4;text-decoration:none;">hellostar.be</a>
  </div>
  <div style="color:#6a8fc4;font-family:Arial,sans-serif;font-size:10px;margin-top:6px;border-top:1px solid #1e3a8a;padding-top:6px;">
    <strong style="color:#8aa4d0;">MERCURE &amp; CO</strong> · Anvers, Belgium · TVA BE 524 352 306<br>
    WS +32 472 291 150 · <a href="mailto:contact@hellostar.be" style="color:#6a8fc4;text-decoration:none;">contact@hellostar.be</a>
  </div>
</div>
"""

def _wrap_html(body_html: str, slogan: str = "Les 8 outils indispensables pour faire tourner votre commerce pour 22,5€/mois au lieu de 225€.") -> str:
    return f"""<!DOCTYPE html>
<html lang="fr" xmlns="http://www.w3.org/1999/xhtml">
<head>
  <meta charset="utf-8">
  <meta name="color-scheme" content="light only">
  <meta name="supported-color-schemes" content="light only">
  <style>
    :root {{ color-scheme: light only; }}
    body, #body-wrap {{ background-color: #f4f4f4 !important; }}
    #content-wrap {{ background-color: #ffffff !important; }}
  </style>
</head>
<body id="body-wrap" style="margin:0;padding:0;background-color:#f4f4f4 !important;font-family:Arial,sans-serif;" bgcolor="#f4f4f4">
  <table width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#f4f4f4" style="background-color:#f4f4f4 !important;">
    <tr><td align="center" style="padding:20px;">
      <table width="560" cellpadding="0" cellspacing="0" border="0" style="max-width:560px;width:100%;">
        <!-- HEADER -->
        <tr><td bgcolor="#0d1a6e" style="background-color:#0d1a6e !important;padding:22px 30px;text-align:center;border-radius:8px 8px 0 0;">
          <div style="color:#4dd9e0;font-family:Arial,sans-serif;font-size:13px;font-weight:800;letter-spacing:3px;text-transform:uppercase;margin-bottom:8px;">HELLOPASS</div>
          <div style="color:#f5a623;font-family:Georgia,serif;font-size:16px;font-style:italic;font-weight:700;line-height:1.4;">{slogan}</div>
        </td></tr>
        <!-- BODY -->
        <tr><td id="content-wrap" bgcolor="#ffffff" style="background-color:#ffffff !important;padding:28px 30px;border-left:1px solid #e0e0e0;border-right:1px solid #e0e0e0;color:#333333 !important;">
          {body_html}
          <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:26px;">
            <tr><td style="border-top:1px solid #e6e6e6;font-size:1px;line-height:1px;padding:0;">&nbsp;</td></tr>
            <tr><td align="center" style="padding:20px 0 16px;">
              <div style="color:#a92222;font-family:Arial,sans-serif;font-size:11px;font-weight:800;letter-spacing:1.5px;text-transform:uppercase;margin-bottom:6px;">Ancien monde</div>
              <div style="color:#999999;font-family:Arial,sans-serif;font-size:24px;font-weight:900;text-decoration:line-through;text-decoration-color:#a92222;">&plusmn;225&euro;<span style="font-size:13px;font-weight:700;">/mois</span></div>
              <div style="color:#999999;font-family:Arial,sans-serif;font-size:11px;margin-top:4px;">des outils separes (agenda, fidelite, encaissement...)</div>
            </td></tr>
            <tr><td align="center" style="padding:16px 0 4px;border-top:1px solid #e6e6e6;">
              <div style="color:#0d1a6e;font-family:Arial,sans-serif;font-size:11px;font-weight:800;letter-spacing:1.5px;text-transform:uppercase;margin-bottom:6px;">Nouveau monde</div>
              <div style="color:#0d1a6e;font-family:Arial,sans-serif;font-size:28px;font-weight:900;">22,5&euro;<span style="font-size:13px;font-weight:700;">/mois</span></div>
              <div style="color:#666666;font-family:Arial,sans-serif;font-size:11px;margin-top:4px;">tout compris avec HelloPass, sans engagement</div>
            </td></tr>
          </table>
        </td></tr>
        <!-- FOOTER -->
        <tr><td bgcolor="#0d1a6e" style="background-color:#0d1a6e !important;padding:18px 30px;text-align:center;border-radius:0 0 8px 8px;">
          <div style="color:#f5a623;font-family:Arial,sans-serif;font-size:12px;font-weight:700;letter-spacing:1px;margin-bottom:6px;">HelloPass Belgium — HelloStar</div>
          <div style="color:#4dd9e0;font-family:Arial,sans-serif;font-size:11px;line-height:1.8;">
            Tél. <a href="tel:+32478114101" style="color:#4dd9e0;text-decoration:none;">0478 114 101</a>
            &nbsp;|&nbsp;
            <a href="mailto:contact@hellostar.be" style="color:#4dd9e0;text-decoration:none;">contact@hellostar.be</a>
          </div>
          <div style="color:#6a8fc4;font-family:Arial,sans-serif;font-size:10px;margin-top:4px;">
            <a href="https://hellopass.be" style="color:#6a8fc4;text-decoration:none;">hellopass.be</a>
            &nbsp;|&nbsp;
            <a href="https://hellostar.be" style="color:#6a8fc4;text-decoration:none;">hellostar.be</a>
          </div>
          <div style="color:#6a8fc4;font-family:Arial,sans-serif;font-size:10px;margin-top:6px;border-top:1px solid #1e3a8a;padding-top:6px;">
            <strong style="color:#8aa4d0;">MERCURE &amp; CO</strong> · Anvers, Belgium · TVA BE 524 352 306<br>
            WS +32 472 291 150 · <a href="mailto:contact@hellostar.be" style="color:#6a8fc4;text-decoration:none;">contact@hellostar.be</a>
          </div>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body></html>"""

RINGRING_API_KEY = os.environ["RINGRING_API_KEY"]
RINGRING_API_URL = "https://api.ringring.be/sms/v1/message"

def _send_sms(config: dict, to: str, text: str):
    import httpx, re as _re
    clean = _re.sub(r"[^0-9+]", "", str(to or "").strip())
    phone = "32" + clean[1:] if clean.startswith("0") else clean.lstrip("+")
    resp = httpx.post(
        RINGRING_API_URL,
        json={"apiKey": RINGRING_API_KEY, "to": phone, "message": text},
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        timeout=10,
    )
    ok = resp.status_code == 200 and resp.json().get("ResultCode") == 0
    if not ok:
        raise ValueError(f"RingRing erreur {resp.status_code}: {resp.text}")


NAXAI_CLIENT_ID = "TQRa7dqYa2hw8dUoiqefS819YXieQ5Bg"
NAXAI_CLIENT_SECRET = os.environ["NAXAI_CLIENT_SECRET"]
NAXAI_VOICE_FROM = "3224227911"
NAXAI_VOICEMAIL_AUDIO_URL = "https://hellopass.be/audio_test/dialogue_antonio_eloise.mp3"


def _send_voicemail_audio(to: str):
    """Déclenche un appel Naxai (AMD) qui dépose le dialogue Antonio/Éloïse
    sur le répondeur d'un prospect, quand un agent tombe sur une messagerie
    pendant ses appels manuels."""
    import httpx, re as _re
    clean = _re.sub(r"[^0-9+]", "", str(to or "").strip())
    phone = "32" + clean[1:] if clean.startswith("0") else clean.lstrip("+")

    token_resp = httpx.post(
        "https://auth.naxai.com/oauth2/token",
        data={
            "grant_type": "client_credentials",
            "client_id": NAXAI_CLIENT_ID,
            "client_secret": NAXAI_CLIENT_SECRET,
        },
        timeout=10,
    )
    token = token_resp.json().get("access_token") if token_resp.status_code == 200 else None
    if not token:
        raise ValueError(f"Naxai auth erreur {token_resp.status_code}: {token_resp.text}")

    call_resp = httpx.post(
        "https://api.naxai.com/voice/call",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={
            "from": NAXAI_VOICE_FROM,
            "to": [phone],
            "language": "fr-FR",
            "voice": "woman",
            "machineDetection": True,
            "welcome": {
                "replay": 1,
                "prompt": NAXAI_VOICEMAIL_AUDIO_URL,
            },
            "voicemail": {"prompt": NAXAI_VOICEMAIL_AUDIO_URL},
        },
        timeout=15,
    )
    if call_resp.status_code < 200 or call_resp.status_code >= 300:
        raise ValueError(f"Naxai call erreur {call_resp.status_code}: {call_resp.text}")
    return call_resp.json()


def _send_voicemail_audio_bg(to: str, agent_id: int, prospect_id: int, nom_agence: str | None):
    """Exécuté en tâche de fond après la réponse HTTP — ne bloque jamais le TA."""
    try:
        _send_voicemail_audio(to)
        log_action(agent_id, "audio_repondeur_envoye", "background",
                   prospect_id=prospect_id, nom_agence=nom_agence, details=to)
    except Exception as e:
        log_action(agent_id, "audio_repondeur_echec", "background",
                   prospect_id=prospect_id, nom_agence=nom_agence, details=str(e))


@router.post("/envoyer-audio-repondeur")
async def envoyer_audio_repondeur(
    background_tasks: BackgroundTasks,
    cp_id: int = Form(...),
    prospect_id: int = Form(...),
    tel_to: str = Form(default=""),
    source: str = Form(default=""),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    with get_db_ctx() as conn:
        prospect = conn.execute("SELECT * FROM prospects WHERE id=?", (prospect_id,)).fetchone()
        cp = conn.execute("SELECT * FROM campagne_prospects WHERE id=?", (cp_id,)).fetchone()

        dest = tel_to.strip() or (prospect["profil_tel_mobile"] if prospect else "") or (prospect["telephone"] if prospect else "")

        if cp and prospect and dest:
            today = date.today().isoformat()
            if cp["agent_id"] != agent["id"]:
                conn.execute(
                    "UPDATE campagne_prospects SET agent_id=?, date_affectation=? WHERE id=?",
                    (agent["id"], today, cp_id)
                )
            conn.execute(
                "INSERT INTO appels (prospect_id, campagne_prospect_id, agent_id, statut, notes) VALUES (?,?,?,?,?)",
                (prospect_id, cp_id, agent["id"], "eloise", "Message vocal Éloïse envoyé (auto)")
            )
            conn.execute("UPDATE campagne_prospects SET statut_actuel='eloise' WHERE id=?", (cp_id,))
            conn.execute("DELETE FROM verrous WHERE cp_id=? AND agent_id=?", (cp_id, agent["id"]))

            # Auto-charge la fiche suivante, comme les autres qualifications
            campagne_next = get_active_campagne(agent["id"], conn, is_admin=(agent["role"] == "admin"))
            if campagne_next:
                _cleanup_locks(conn)
                next_cp_id = _get_next_cp_id(agent["id"], campagne_next["id"], conn)
                if next_cp_id:
                    expires_at = (datetime.now() + timedelta(minutes=LOCK_MINUTES)).isoformat()
                    conn.execute("""
                        INSERT OR REPLACE INTO verrous (cp_id, agent_id, locked_at, expires_at)
                        VALUES (?, ?, ?, ?)
                    """, (next_cp_id, agent["id"], datetime.now().isoformat(), expires_at))

    if not prospect or not dest:
        return RedirectResponse(url="/call1/prod", status_code=303)

    background_tasks.add_task(_send_voicemail_audio_bg, dest, agent["id"], prospect_id, prospect["nom_agence"])

    return RedirectResponse(url=f"/call1/prod?source={source or 'campagne'}", status_code=303)

@router.post("/marquer-whatsapp-envoye")
async def marquer_whatsapp_envoye(
    cp_id: int = Form(...),
    prospect_id: int = Form(...),
    source: str = Form(default=""),
    agent=Depends(require_role("agent", "admin", "superviseur")),
):
    with get_db_ctx() as conn:
        prospect = conn.execute("SELECT * FROM prospects WHERE id=?", (prospect_id,)).fetchone()
        cp = conn.execute("SELECT * FROM campagne_prospects WHERE id=?", (cp_id,)).fetchone()

        if cp and prospect:
            today = date.today().isoformat()
            if cp["agent_id"] != agent["id"]:
                conn.execute(
                    "UPDATE campagne_prospects SET agent_id=?, date_affectation=? WHERE id=?",
                    (agent["id"], today, cp_id)
                )
            conn.execute(
                "INSERT INTO appels (prospect_id, campagne_prospect_id, agent_id, statut, notes) VALUES (?,?,?,?,?)",
                (prospect_id, cp_id, agent["id"], "whatsapp_envoye", "Message WhatsApp Éloïse envoyé (manuel)")
            )
            conn.execute("UPDATE campagne_prospects SET statut_actuel='whatsapp_envoye' WHERE id=?", (cp_id,))
            conn.execute("DELETE FROM verrous WHERE cp_id=? AND agent_id=?", (cp_id, agent["id"]))

            # Auto-charge la fiche suivante, comme les autres qualifications
            campagne_next = get_active_campagne(agent["id"], conn, is_admin=(agent["role"] == "admin"))
            if campagne_next:
                _cleanup_locks(conn)
                next_cp_id = _get_next_cp_id(agent["id"], campagne_next["id"], conn)
                if next_cp_id:
                    expires_at = (datetime.now() + timedelta(minutes=LOCK_MINUTES)).isoformat()
                    conn.execute("""
                        INSERT OR REPLACE INTO verrous (cp_id, agent_id, locked_at, expires_at)
                        VALUES (?, ?, ?, ?)
                    """, (next_cp_id, agent["id"], datetime.now().isoformat(), expires_at))

    return RedirectResponse(url=f"/call1/prod?source={source or 'campagne'}", status_code=303)

@router.get("/eloise-liste", response_class=HTMLResponse)
async def eloise_liste(request: Request, agent=Depends(require_role("admin", "superviseur"))):
    import re as _re
    with get_db_ctx() as conn:
        rows = conn.execute("""
            SELECT cp.id as cp_id, p.nom_agence, p.ville,
                   COALESCE(a.profil_tel_mobile, p.profil_tel_mobile, p.telephone) as tel,
                   a.date_appel, ag.nom as agent_nom, a.notes
            FROM campagne_prospects cp
            JOIN prospects p ON p.id = cp.prospect_id
            LEFT JOIN appels a ON a.campagne_prospect_id = cp.id AND a.statut='eloise'
            LEFT JOIN agents ag ON ag.id = cp.agent_id
            WHERE cp.statut_actuel = 'eloise'
            ORDER BY a.date_appel DESC
        """).fetchall()

        claims = {r["tel"]: r for r in conn.execute(
            "SELECT tel, position, claimed_at FROM eloise_offre50_claims"
        ).fetchall()}

    def _norm(tel):
        t = _re.sub(r"[^0-9+]", "", str(tel or "").strip())
        return "32" + t[1:] if t.startswith("0") else t.lstrip("+")

    prospects = []
    for r in rows:
        tel_norm = _norm(r["tel"])
        claim = claims.get(tel_norm)
        prospects.append({
            "nom_agence": r["nom_agence"],
            "ville": r["ville"],
            "tel": r["tel"],
            "date_appel": r["date_appel"],
            "agent_nom": r["agent_nom"],
            "a_clique": bool(claim),
            "position": claim["position"] if claim else None,
            "claimed_at": claim["claimed_at"] if claim else None,
            "decroche_direct": "DÉCROCHÉ EN DIRECT" in (r["notes"] or ""),
        })

    return templates.TemplateResponse("call1_eloise_liste.html", {
        "request": request,
        "agent": agent,
        "prospects": prospects,
        "total": len(prospects),
        "total_clics": sum(1 for p in prospects if p["a_clique"]),
    })



PROSPECTION_MODULES = [
    ("#0d1a6e", "Commande en ligne, 0% commission"),
    ("#17a2ad", "Éloïse — secrétaire IA 24/7"),
    ("#f5a623", "Carte de fidélité digitale"),
    ("#0d1a6e", "Loterie Nationale jusqu'à 500.000€"),
    ("#17a2ad", "Présence sur tous les réseaux sociaux"),
    ("#f5a623", "Carte de visite digitale"),
    ("#0d1a6e", "Paiement myPOS"),
    ("#17a2ad", "John fait tout pour vous"),
]


def _wrap_html_prospection(lien_url: str, message_perso: str,
                            slogan_courte: str = "Tous vos outils commerçants. Un seul abonnement.") -> str:
    """Mail de prospection : prix + 8 modules visibles dès l'ouverture, sans dépendre du clic."""
    import html as _html

    rows = []
    for i in range(0, len(PROSPECTION_MODULES), 2):
        c1, n1 = PROSPECTION_MODULES[i]
        pair2 = PROSPECTION_MODULES[i + 1] if i + 1 < len(PROSPECTION_MODULES) else None
        cell2 = ""
        if pair2:
            c2, n2 = pair2
            cell2 = f"""<table cellpadding="0" cellspacing="0" border="0"><tr>
                <td width="10" style="padding-right:8px;"><span style="display:inline-block;width:8px;height:8px;border-radius:2px;background:{c2};">&nbsp;</span></td>
                <td style="color:#333;font-family:Arial,sans-serif;font-size:12.5px;font-weight:700;">{_html.escape(n2)}</td>
            </tr></table>"""
        rows.append(f"""
        <tr>
          <td width="50%" valign="top" style="padding:5px 8px 5px 0;">
            <table cellpadding="0" cellspacing="0" border="0"><tr>
              <td width="10" style="padding-right:8px;"><span style="display:inline-block;width:8px;height:8px;border-radius:2px;background:{c1};">&nbsp;</span></td>
              <td style="color:#333;font-family:Arial,sans-serif;font-size:12.5px;font-weight:700;">{_html.escape(n1)}</td>
            </tr></table>
          </td>
          <td width="50%" valign="top" style="padding:5px 0 5px 8px;">{cell2}</td>
        </tr>""")
    modules_rows = "".join(rows)

    note_html = "".join(
        f"<p style='margin:0;color:#777;font-size:12px;line-height:1.6;font-style:italic;'>{_html.escape(line)}</p>"
        if line.strip() else "<br>"
        for line in message_perso.splitlines()
    )

    return f"""<!DOCTYPE html>
<html lang="fr" xmlns="http://www.w3.org/1999/xhtml">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width">
  <meta name="color-scheme" content="light only">
  <meta name="supported-color-schemes" content="light only">
  <style>
    :root {{ color-scheme: light only; }}
    body, #body-wrap {{ background-color: #f4f4f4 !important; }}
    #content-wrap {{ background-color: #ffffff !important; }}
  </style>
</head>
<body id="body-wrap" style="margin:0;padding:0;background-color:#f4f4f4 !important;font-family:Arial,sans-serif;" bgcolor="#f4f4f4">
  <table width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#f4f4f4" style="background-color:#f4f4f4 !important;">
    <tr><td align="center" style="padding:20px;">
      <table width="560" cellpadding="0" cellspacing="0" border="0" style="max-width:560px;width:100%;">
        <tr><td bgcolor="#0d1a6e" style="background-color:#0d1a6e !important;padding:26px 30px 24px;text-align:center;border-radius:8px 8px 0 0;">
          <div style="color:#4dd9e0;font-family:Arial,sans-serif;font-size:13px;font-weight:800;letter-spacing:3px;text-transform:uppercase;margin-bottom:14px;">HELLOPASS</div>
          <table cellpadding="0" cellspacing="0" border="0" style="margin:0 auto;"><tr>
            <td align="right" style="padding:0 12px 0 0;">
              <div style="color:rgba(255,255,255,.45);font-family:Arial,sans-serif;font-size:16px;font-weight:700;text-decoration:line-through;">225&euro;<span style="font-size:10px;">/mois</span></div>
            </td>
            <td align="center" style="padding:0 12px;color:rgba(255,255,255,.35);font-size:22px;">&rarr;</td>
            <td align="left" style="padding:0 0 0 12px;">
              <div style="color:#ffffff;font-family:Arial,sans-serif;font-size:34px;font-weight:900;line-height:1;">22,5&euro;<span style="font-size:14px;font-weight:700;">/mois</span></div>
            </td>
          </tr></table>
          <div style="color:#f5a623;font-family:Georgia,serif;font-size:14px;font-style:italic;font-weight:700;line-height:1.4;margin-top:14px;">{_html.escape(slogan_courte)}</div>
        </td></tr>

        <tr><td id="content-wrap" bgcolor="#ffffff" style="background-color:#ffffff !important;padding:0;border-left:1px solid #e0e0e0;border-right:1px solid #e0e0e0;color:#333333 !important;">

          <table width="100%" cellpadding="0" cellspacing="0" border="0">
            <tr><td style="padding:20px 30px 4px;">
              <div style="color:#0d1a6e;font-family:Arial,sans-serif;font-size:10px;font-weight:800;letter-spacing:1.2px;text-transform:uppercase;margin-bottom:10px;">Les 8 outils inclus</div>
              <table width="100%" cellpadding="0" cellspacing="0" border="0">
                {modules_rows}
              </table>
            </td></tr>
          </table>

          <table width="100%" cellpadding="0" cellspacing="0" border="0">
            <tr><td align="center" style="padding:20px 30px 6px;">
              <table cellpadding="0" cellspacing="0" border="0"><tr>
                <td bgcolor="#0d1a6e" style="background-color:#0d1a6e !important;border-radius:7px;">
                  <a href="{_html.escape(lien_url, quote=True)}" style="display:inline-block;padding:12px 26px;color:#ffffff;font-family:Arial,sans-serif;font-size:14px;font-weight:700;text-decoration:none;">Découvrir pour ma friterie</a>
                </td>
              </tr></table>
            </td></tr>
          </table>

          <table width="100%" cellpadding="0" cellspacing="0" border="0">
            <tr><td style="padding:18px 30px 26px;">
              <div style="border-top:1px solid #eeeeee;padding-top:14px;">
                {note_html}
              </div>
            </td></tr>
          </table>

        </td></tr>

        <tr><td bgcolor="#0d1a6e" style="background-color:#0d1a6e !important;padding:18px 30px;text-align:center;border-radius:0 0 8px 8px;">
          <div style="color:#f5a623;font-family:Arial,sans-serif;font-size:12px;font-weight:700;letter-spacing:1px;margin-bottom:6px;">HelloPass Belgium — HelloStar</div>
          <div style="color:#4dd9e0;font-family:Arial,sans-serif;font-size:11px;line-height:1.8;">
            Tél. <a href="tel:+32478114101" style="color:#4dd9e0;text-decoration:none;">0478 114 101</a>
            &nbsp;|&nbsp;
            <a href="mailto:contact@hellostar.be" style="color:#4dd9e0;text-decoration:none;">contact@hellostar.be</a>
          </div>
          <div style="color:#6a8fc4;font-family:Arial,sans-serif;font-size:10px;margin-top:4px;">
            <a href="https://hellopass.be" style="color:#6a8fc4;text-decoration:none;">hellopass.be</a>
            &nbsp;|&nbsp;
            <a href="https://hellostar.be" style="color:#6a8fc4;text-decoration:none;">hellostar.be</a>
          </div>
          <div style="color:#6a8fc4;font-family:Arial,sans-serif;font-size:10px;margin-top:6px;border-top:1px solid #1e3a8a;padding-top:6px;">
            <strong style="color:#8aa4d0;">MERCURE &amp; CO</strong> · Anvers, Belgium · TVA BE 524 352 306<br>
            WS +32 472 291 150 · <a href="mailto:contact@hellostar.be" style="color:#6a8fc4;text-decoration:none;">contact@hellostar.be</a>
          </div>
          <div style="color:#5578ad;font-family:Arial,sans-serif;font-size:9px;margin-top:8px;">
            Vous ne souhaitez plus recevoir ce type de message ? <a href="https://hellostar.be/opt-out/" style="color:#5578ad;text-decoration:underline;">Se désinscrire</a>
          </div>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body></html>"""


def _send_email(config: dict, to: str, subject: str, body: str, slogan: str = "Les 8 outils indispensables pour faire tourner votre commerce pour 22,5€/mois au lieu de 225€.", full_html: str | None = None):
    from email.header import Header
    host = config.get("smtp_host", "")
    if not host:
        raise ValueError("SMTP non configuré")
    port = int(config.get("smtp_port", 465))
    use_ssl = config.get("smtp_ssl", "true").lower() in ("true", "1", "yes")
    user = config.get("smtp_user", "")
    pwd = smtp_password()
    from_name = config.get("smtp_from_name", "HelloPass")
    from_addr = config.get("smtp_from", user)

    if full_html is not None:
        html_wrapped = full_html
    else:
        # Convertit le texte brut en HTML si ce n'est pas déjà du HTML
        if body.strip().startswith("<"):
            html_body = body
        else:
            html_body = "".join(
                f"<p style='margin:0 0 10px;color:#333;font-size:14px;line-height:1.6;'>{line}</p>"
                if line.strip() else "<br>"
                for line in body.splitlines()
            )
        html_wrapped = _wrap_html(html_body, slogan=slogan)

    # Génère une version plain text propre (sans balises HTML)
    import re as _re
    plain_text = _re.sub(r'<[^>]+>', ' ', html_wrapped)
    plain_text = _re.sub(r'&amp;', '&', plain_text)
    plain_text = _re.sub(r'&nbsp;', ' ', plain_text)
    plain_text = _re.sub(r' {2,}', ' ', plain_text)
    plain_text = '\n'.join(l.strip() for l in plain_text.splitlines() if l.strip())

    msg = MIMEMultipart("alternative")
    msg["From"] = f"{Header(from_name, 'utf-8').encode()} <{from_addr}>"
    msg["To"] = to
    msg["Subject"] = Header(subject, "utf-8").encode()
    msg.attach(MIMEText(plain_text, "plain", "utf-8"))
    msg.attach(MIMEText(html_wrapped, "html", "utf-8"))
    raw = msg.as_string()

    if use_ssl:
        with smtplib.SMTP_SSL(host, port) as srv:
            if user and pwd:
                srv.login(user, pwd)
            srv.sendmail(from_addr, to, raw)
    else:
        with smtplib.SMTP(host, port) as srv:
            srv.starttls()
            if user and pwd:
                srv.login(user, pwd)
            srv.sendmail(from_addr, to, raw)


def _send_rdv_email(config: dict, prospect: dict, commercial: dict | None,
                    date_rdv: str, heure_rdv: str, commentaire: str):
    if not prospect.get("email"):
        return
    prenom_prospect = prospect.get("prenom_contact") or ""
    nom_commercial = f"{commercial['prenom']} {commercial['nom']}" if commercial else "notre équipe"
    try:
        d = datetime.strptime(date_rdv, "%Y-%m-%d")
        date_fr = d.strftime("%d/%m/%Y")
    except ValueError:
        date_fr = date_rdv
    salutation = f"Bonjour {prenom_prospect}," if prenom_prospect else "Bonjour,"
    subject = f"Confirmation de votre RDV — {prospect['nom_agence']}"

    hv_url = prospect.get("hellovecard_url") or ""
    btn_html = ""
    if hv_url:
        btn_html = f"""
<div style="text-align:center;margin:28px 0 8px;">
  <a href="{hv_url}"
     style="display:inline-block;background:#0d1a6e;color:#4dd9e0;
            font-family:Arial,sans-serif;font-size:15px;font-weight:800;
            letter-spacing:1px;text-decoration:none;
            padding:14px 32px;border-radius:8px;
            border:2px solid #4dd9e0;">
    ✦ Voir votre carte HelloPass
  </a>
</div>
<p style="text-align:center;font-size:11px;color:#999;margin:6px 0 0;">
  {hv_url}
</p>"""

    body_html = f"""
<p style="margin:0 0 10px;color:#333;font-size:14px;line-height:1.6;">{salutation}</p>
<p style="margin:0 0 10px;color:#333;font-size:14px;line-height:1.6;">
  Je vous remercie pour votre accueil et vous confirme votre rendez-vous avec <strong>{nom_commercial}</strong>.
</p>
<p style="margin:0 0 20px;color:#333;font-size:14px;line-height:1.6;">
  📅 <strong>Le {date_fr} à {heure_rdv}</strong>
</p>
{btn_html}
<p style="margin:24px 0 0;color:#333;font-size:14px;line-height:1.6;">
  Cordialement,<br>L'équipe HelloPass
</p>"""

    _send_email(config, prospect["email"], subject, body_html)


# Import nécessaire pour api_agenda
from datetime import date as date_cls
