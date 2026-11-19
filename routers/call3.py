from fastapi import APIRouter, Request, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from auth import require_role
from database import get_db_ctx

router = APIRouter(prefix="/call3")
templates = Jinja2Templates(directory="templates")


@router.get("/prod", response_class=HTMLResponse)
async def call3_prod(request: Request, selected_id: int = None, agent=Depends(require_role("onboarding", "admin"))):
    with get_db_ctx() as conn:
        dossiers = conn.execute("""
            SELECT cp.id as cp_id, p.nom_agence, p.ville, p.email,
                   a.nom_contact, a.prenom_contact, a.pack_commande, a.prix_final,
                   a.date_appel, cp.statut_actuel,
                   ag.prenom || ' ' || ag.nom as agent_nom
            FROM campagne_prospects cp
            JOIN prospects p ON cp.prospect_id = p.id
            JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            JOIN agents ag ON ag.id=cp.agent_id
            WHERE cp.statut_actuel IN ('paiement_recu','en_attente_photos','profils_crees')
            ORDER BY a.date_appel ASC
        """).fetchall()

        fiche = None
        appel = None
        profils = []
        if selected_id:
            fiche_row = conn.execute("""
                SELECT cp.id as cp_id, cp.statut_actuel, p.*
                FROM campagne_prospects cp
                JOIN prospects p ON cp.prospect_id = p.id
                WHERE cp.id=? AND cp.statut_actuel IN ('paiement_recu','en_attente_photos','profils_crees')
            """, (selected_id,)).fetchone()
            if fiche_row:
                fiche = dict(fiche_row)
                appel_row = conn.execute(
                    "SELECT * FROM appels WHERE campagne_prospect_id=? ORDER BY id DESC LIMIT 1",
                    (selected_id,)
                ).fetchone()
                if appel_row:
                    appel = dict(appel_row)
                profils_rows = conn.execute(
                    "SELECT * FROM agents_profil WHERE appel_id=?",
                    (appel_row["id"] if appel_row else 0,)
                ).fetchall()
                profils = [dict(r) for r in profils_rows]

    # Determine nb_profils from pack
    pack_map = {
        "Chef + 2 agents": 3, "Chef + 3 agents": 4,
        "Chef + 4 agents": 5, "Chef + 5 agents": 6,
    }
    nb_profils_attendus = 0
    if appel and appel.get("pack_commande"):
        nb_profils_attendus = pack_map.get(appel["pack_commande"], 0)

    return templates.TemplateResponse("call3_prod.html", {
        "request": request,
        "agent": agent,
        "dossiers": [dict(r) for r in dossiers],
        "fiche": fiche,
        "appel": appel,
        "profils": profils,
        "nb_profils_attendus": nb_profils_attendus,
        "selected_id": selected_id,
    })


@router.post("/sauvegarder-profils")
async def sauvegarder_profils(
    request: Request,
    agent=Depends(require_role("onboarding", "admin")),
):
    form = await request.form()
    cp_id = int(form.get("cp_id", 0))
    appel_id = int(form.get("appel_id", 0))
    nb = int(form.get("nb_profils", 0))

    profils = []
    for i in range(1, nb + 1):
        profils.append({
            "nom": form.get(f"profil_nom_{i}", ""),
            "prenom": form.get(f"profil_prenom_{i}", ""),
            "fonction": form.get(f"profil_fonction_{i}", ""),
            "mobile": form.get(f"profil_mobile_{i}", ""),
        })

    with get_db_ctx() as conn:
        # Delete existing profils for this appel
        conn.execute("DELETE FROM agents_profil WHERE appel_id=?", (appel_id,))
        for p in profils:
            if p["nom"] or p["prenom"]:
                conn.execute("""
                    INSERT INTO agents_profil (appel_id, nom, prenom, fonction, mobile)
                    VALUES (?,?,?,?,?)
                """, (appel_id, p["nom"], p["prenom"], p["fonction"], p["mobile"]))

        # Update status
        conn.execute(
            "UPDATE campagne_prospects SET statut_actuel='en_attente_photos' WHERE id=?",
            (cp_id,)
        )
        conn.execute("""
            INSERT INTO appels (prospect_id, campagne_prospect_id, agent_id, statut, notes)
            SELECT prospect_id, id, ?, 'en_attente_photos', 'Profils encodés, en attente de photos'
            FROM campagne_prospects WHERE id=?
        """, (agent["id"], cp_id))

    return RedirectResponse(url=f"/call3/prod?selected_id={cp_id}", status_code=303)


@router.post("/marquer-profils-crees")
async def marquer_profils_crees(
    cp_id: int = Form(...),
    agent=Depends(require_role("onboarding", "admin")),
):
    with get_db_ctx() as conn:
        cp = conn.execute("SELECT * FROM campagne_prospects WHERE id=?", (cp_id,)).fetchone()
        if not cp:
            raise HTTPException(404)
        conn.execute("UPDATE campagne_prospects SET statut_actuel='profils_crees' WHERE id=?", (cp_id,))
        conn.execute("""
            INSERT INTO appels (prospect_id, campagne_prospect_id, agent_id, statut)
            VALUES (?, ?, ?, 'profils_crees')
        """, (cp["prospect_id"], cp_id, agent["id"]))
    return RedirectResponse(url=f"/call3/prod?selected_id={cp_id}", status_code=303)


@router.post("/marquer-termine")
async def marquer_termine(
    cp_id: int = Form(...),
    agent=Depends(require_role("onboarding", "admin")),
):
    with get_db_ctx() as conn:
        cp = conn.execute("SELECT * FROM campagne_prospects WHERE id=?", (cp_id,)).fetchone()
        if not cp:
            raise HTTPException(404)
        conn.execute("UPDATE campagne_prospects SET statut_actuel='dossier_termine' WHERE id=?", (cp_id,))
        conn.execute("""
            INSERT INTO appels (prospect_id, campagne_prospect_id, agent_id, statut)
            VALUES (?, ?, ?, 'dossier_termine')
        """, (cp["prospect_id"], cp_id, agent["id"]))
    return RedirectResponse(url="/call3/prod", status_code=303)


@router.get("/recap", response_class=HTMLResponse)
async def call3_recap(request: Request, agent=Depends(require_role("onboarding", "admin"))):
    with get_db_ctx() as conn:
        stats = {}
        stats["en_attente"] = conn.execute(
            "SELECT COUNT(*) as c FROM campagne_prospects WHERE statut_actuel='paiement_recu'"
        ).fetchone()["c"]
        stats["en_attente_photos"] = conn.execute(
            "SELECT COUNT(*) as c FROM campagne_prospects WHERE statut_actuel='en_attente_photos'"
        ).fetchone()["c"]
        stats["profils_crees"] = conn.execute(
            "SELECT COUNT(*) as c FROM campagne_prospects WHERE statut_actuel='profils_crees'"
        ).fetchone()["c"]
        stats["dossiers_termines"] = conn.execute(
            "SELECT COUNT(*) as c FROM campagne_prospects WHERE statut_actuel='dossier_termine'"
        ).fetchone()["c"]

        recent = conn.execute("""
            SELECT p.nom_agence, a.nom_contact, a.pack_commande, cp.statut_actuel, a.date_appel,
                   (SELECT COUNT(*) FROM agents_profil WHERE appel_id=a.id) as nb_profils_encodes
            FROM campagne_prospects cp
            JOIN prospects p ON cp.prospect_id=p.id
            JOIN appels a ON a.id=(SELECT MAX(id) FROM appels WHERE campagne_prospect_id=cp.id)
            WHERE cp.statut_actuel IN ('en_attente_photos','profils_crees','dossier_termine')
            ORDER BY a.date_appel DESC
            LIMIT 20
        """).fetchall()

    return templates.TemplateResponse("call3_recap.html", {
        "request": request,
        "agent": agent,
        "stats": stats,
        "recent": [dict(r) for r in recent],
    })
