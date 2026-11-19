from fastapi import APIRouter, Request, Depends, Form
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from auth import require_role
from database import get_db_ctx
from datetime import datetime
import httpx
import os

router = APIRouter(prefix="/superviseur")
templates = Jinja2Templates(directory="templates")

GOOGLE_WEBAPP_URL = os.getenv("GOOGLE_WEBAPP_URL", "")


def _get_campagnes_superviseur(agent_id: int, role: str, conn):
    if role == "admin":
        return conn.execute(
            "SELECT * FROM campagnes WHERE statut='active' ORDER BY nom"
        ).fetchall()
    return conn.execute("""
        SELECT DISTINCT c.* FROM campagnes c
        WHERE c.statut = 'active' AND (
            EXISTS (SELECT 1 FROM campagne_agents ca WHERE ca.campagne_id=c.id AND ca.agent_id=?)
            OR EXISTS (
                SELECT 1 FROM campagne_equipes ce
                JOIN agents ag ON ag.equipe_id = ce.equipe_id
                WHERE ce.campagne_id = c.id AND ag.id = ?
            )
        )
        ORDER BY c.nom
    """, (agent_id, agent_id)).fetchall()


@router.get("/listing", response_class=HTMLResponse)
async def listing(
    request: Request,
    campagne_id: int = 0,
    filtre: str = "non_ok_envoi_mail",
    search: str = "",
    agent=Depends(require_role("admin", "superviseur")),
):
    with get_db_ctx() as conn:
        campagnes = _get_campagnes_superviseur(agent["id"], agent["role"], conn)

        # Campagne sélectionnée : première par défaut
        camp_ids = [c["id"] for c in campagnes]
        if campagne_id not in camp_ids and camp_ids:
            campagne_id = camp_ids[0]

        prospects = []
        total_non_ok = 0
        total_ok = 0

        if campagne_id:
            # Compteurs
            total_non_ok = conn.execute("""
                SELECT COUNT(*) as c FROM campagne_prospects cp
                JOIN prospects p ON p.id = cp.prospect_id
                WHERE cp.campagne_id = ? AND p.statut_email = 'non_ok_envoi_mail'
            """, (campagne_id,)).fetchone()["c"]

            total_ok = conn.execute("""
                SELECT COUNT(*) as c FROM campagne_prospects cp
                JOIN prospects p ON p.id = cp.prospect_id
                WHERE cp.campagne_id = ? AND p.statut_email = 'ok_envoi_mail'
            """, (campagne_id,)).fetchone()["c"]

            # Liste des prospects selon filtre
            where_statut = "p.statut_email = ?" if filtre in ("non_ok_envoi_mail", "ok_envoi_mail") else "1=1"
            params = [campagne_id]
            if filtre in ("non_ok_envoi_mail", "ok_envoi_mail"):
                params.append(filtre)

            search_clause = ""
            if search:
                search_clause = "AND (p.nom_agence LIKE ? OR p.ville LIKE ? OR p.email LIKE ?)"
                params += [f"%{search}%", f"%{search}%", f"%{search}%"]

            prospects = conn.execute(f"""
                SELECT p.id, p.nom_agence, p.ville, p.email, p.statut_email,
                       p.hellovecard_url, p.email_envoye_at,
                       ag.prenom || ' ' || ag.nom as agent_nom
                FROM campagne_prospects cp
                JOIN prospects p ON p.id = cp.prospect_id
                LEFT JOIN agents ag ON ag.id = cp.agent_id
                WHERE cp.campagne_id = ? AND {where_statut} {search_clause}
                ORDER BY p.nom_agence ASC
            """, params).fetchall()

    return templates.TemplateResponse("superviseur_listing.html", {
        "request": request,
        "agent": agent,
        "campagnes": [dict(c) for c in campagnes],
        "campagne_id": campagne_id,
        "filtre": filtre,
        "search": search,
        "prospects": [dict(p) for p in prospects],
        "total_non_ok": total_non_ok,
        "total_ok": total_ok,
        "google_webapp_ok": bool(GOOGLE_WEBAPP_URL),
    })


@router.post("/envoyer-mail")
async def envoyer_mail(
    prospect_id: int = Form(...),
    campagne_id: int = Form(...),
    agent=Depends(require_role("admin", "superviseur")),
):
    """Envoie un mail via Google Apps Script et passe le prospect à ok_envoi_mail."""
    if not GOOGLE_WEBAPP_URL:
        return JSONResponse({"ok": False, "error": "Web App Google non configurée"})

    with get_db_ctx() as conn:
        prospect = conn.execute(
            "SELECT * FROM prospects WHERE id=?", (prospect_id,)
        ).fetchone()

    if not prospect or not prospect["email"]:
        return JSONResponse({"ok": False, "error": "Pas d'email pour ce prospect"})

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(GOOGLE_WEBAPP_URL, json={
                "email": prospect["email"],
                "attention": prospect["nom_agence"] or "",
            })
        result = resp.json()
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)})

    if result.get("ok"):
        with get_db_ctx() as conn:
            conn.execute("""
                UPDATE prospects SET statut_email='ok_envoi_mail', email_envoye_at=?
                WHERE id=?
            """, (datetime.now().isoformat(), prospect_id))
        return JSONResponse({"ok": True})
    else:
        return JSONResponse({"ok": False, "error": result.get("error", "Erreur inconnue")})


@router.post("/envoyer-mails-bulk")
async def envoyer_mails_bulk(
    request: Request,
    campagne_id: int = Form(...),
    agent=Depends(require_role("admin", "superviseur")),
):
    """Envoie les mails à tous les prospects non_ok_envoi_mail de la campagne."""
    if not GOOGLE_WEBAPP_URL:
        return JSONResponse({"ok": False, "error": "Web App Google non configurée"})

    with get_db_ctx() as conn:
        prospects = conn.execute("""
            SELECT p.id, p.email, p.nom_agence FROM campagne_prospects cp
            JOIN prospects p ON p.id = cp.prospect_id
            WHERE cp.campagne_id = ? AND p.statut_email = 'non_ok_envoi_mail'
              AND p.email IS NOT NULL AND p.email != ''
            ORDER BY p.id ASC
        """, (campagne_id,)).fetchall()

    envoyes = 0
    erreurs = 0

    async with httpx.AsyncClient(timeout=15) as client:
        for p in prospects:
            try:
                resp = await client.post(GOOGLE_WEBAPP_URL, json={
                    "email": p["email"],
                    "attention": p["nom_agence"] or "",
                })
                result = resp.json()
                if result.get("ok"):
                    with get_db_ctx() as conn:
                        conn.execute("""
                            UPDATE prospects SET statut_email='ok_envoi_mail', email_envoye_at=?
                            WHERE id=?
                        """, (datetime.now().isoformat(), p["id"]))
                    envoyes += 1
                else:
                    erreurs += 1
            except Exception:
                erreurs += 1

    return JSONResponse({"ok": True, "envoyes": envoyes, "erreurs": erreurs})
