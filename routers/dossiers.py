"""Dossiers démo (15/11/2026) : une personne « préparateur » complète, pour chaque resto, ce qui sert à construire sa démo Food
(site perso ou non, liens, logo, carte, images). Fichiers rangés HORS du dossier public, servis seulement aux connectés."""
import os
import re
import secrets
import sqlite3
from datetime import datetime

from fastapi import APIRouter, Depends, Request, Form, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from auth import require_role
from datetime import date
from database import get_db_ctx

router = APIRouter()
with get_db_ctx() as _c:
    _c.execute("""CREATE TABLE IF NOT EXISTS dossier_plats (
        id INTEGER PRIMARY KEY AUTOINCREMENT, dossier_id INTEGER NOT NULL REFERENCES dossier_demo(id) ON DELETE CASCADE,
        rang INTEGER NOT NULL, nom TEXT NOT NULL, prix REAL, categorie TEXT DEFAULT "", description TEXT DEFAULT "",
        fichier_id INTEGER, UNIQUE(dossier_id, rang))""")
NB_PLATS = 10
templates = Jinja2Templates(directory="templates")
BASE = "/var/www/toktow/dossiers_demo"
dep = require_role("admin", "superviseur", "preparateur")

GENRES = {"logo": "Logo", "carte": "Carte / menu", "image": "Image (devanture, plat, salle)", "autre": "Autre"}
SIGNATURES = {".jpg": (b"\xff\xd8\xff",), ".jpeg": (b"\xff\xd8\xff",), ".png": (b"\x89PNG\r\n\x1a\n",),
              ".gif": (b"GIF87a", b"GIF89a"), ".webp": (b"RIFF",), ".pdf": (b"%PDF",)}
MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp", ".pdf": "application/pdf"}
MAX_OCTETS = 15 * 1024 * 1024
MAX_FICHIERS_PAR_GENRE = 60
CHAMPS = ("site_perso", "site_url", "facebook", "instagram", "tiktok", "ubereats", "takeaway", "deliveroo", "autres_liens", "horaires", "notes")
LONGUEUR = {"site_perso": 5, "horaires": 1500, "notes": 3000, "autres_liens": 1500}   # défaut 400


def _meme_origine(request: Request):
    """Anti-CSRF simple : un POST doit venir de notre propre site."""
    o = request.headers.get("origin") or request.headers.get("referer") or ""
    h = request.headers.get("host", "")
    if not o or re.sub(r"^https?://", "", o).split("/")[0] != h:
        raise HTTPException(status_code=403, detail="Origine refusée")


def _google(place_id):
    return f"https://www.google.com/maps/place/?q=place_id:{place_id}" if place_id else ""


CAMPAGNE_NOM = "Restos Hainaut – dossier complet"


def exporter_vers_call1(c, did):
    """Dossier prêt → le resto devient une fiche Call1 (table prospects) dans la campagne « dossier complet »."""
    d = c.execute("SELECT * FROM dossier_demo WHERE id=?", (did,)).fetchone()
    pid = d["prospect_id"]
    if not pid:
        row = None
        if d["place_id"]: row = c.execute("SELECT id FROM prospects WHERE place_id=?", (d["place_id"],)).fetchone()
        if not row and d["tel"]: row = c.execute("SELECT id FROM prospects WHERE telephone=?", (d["tel"],)).fetchone()
        if row: pid = row["id"]
        else:
            site = d["site_url"] if d["site_perso"] == "oui" else ""
            pid = c.execute("INSERT INTO prospects (nom_agence, ville, code_postal, telephone, website, place_id, source, activite) VALUES (?,?,?,?,?,?,?,?)",
                            (d["nom"], d["ville"], d["cp"], d["tel"], site, d["place_id"], "dossier_demo_pret_20261115", (d["type"] or "").lower())).lastrowid
        c.execute("UPDATE dossier_demo SET prospect_id=? WHERE id=?", (pid, did))
    camp = c.execute("SELECT id FROM campagnes WHERE nom=?", (CAMPAGNE_NOM,)).fetchone()
    if camp: cid = camp["id"]
    else:
        cid = c.execute("INSERT INTO campagnes (nom, description, statut, fiches_par_jour) VALUES (?,?,?,?)",
                        (CAMPAGNE_NOM, "Restos dont le dossier démo est complet (préparé via la page Dossiers)", "active", 30)).lastrowid
    if not c.execute("SELECT 1 FROM campagne_prospects WHERE campagne_id=? AND prospect_id=?", (cid, pid)).fetchone():
        c.execute("INSERT INTO campagne_prospects (campagne_id, prospect_id, date_affectation, statut_actuel) VALUES (?,?,?,?)",
                  (cid, pid, date.today().isoformat(), "a_appeler"))


@router.get("/dossiers/par-prospect/{pid}")
def par_prospect(pid: int, agent=Depends(require_role("admin", "superviseur", "agent"))):
    """Encadré « Dossier démo » de la fiche Call1 (lecture seule, sans les fichiers)."""
    with get_db_ctx() as c:
        d = c.execute("SELECT id, site_perso, site_url, facebook, instagram, ubereats, takeaway, deliveroo, autres_liens, horaires, notes, statut, slug FROM dossier_demo WHERE prospect_id=?", (pid,)).fetchone()
        if not d: return JSONResponse({"existe": False})
        nb = c.execute("SELECT genre, COUNT(*) n FROM dossier_fichiers WHERE dossier_id=? GROUP BY genre", (d["id"],)).fetchall()
    out = dict(d); out["existe"] = True; out["fichiers"] = {r["genre"]: r["n"] for r in nb}
    return JSONResponse(out)


@router.get("/dossiers-aide", response_class=HTMLResponse)
def aide(request: Request, agent=Depends(dep)):
    return templates.TemplateResponse("dossiers_aide.html", {"request": request, "agent": agent})

@router.get("/dossiers", response_class=HTMLResponse)
def liste(request: Request, agent=Depends(dep), q: str = "", etat: str = "", statut: str = "", type: str = "", chaines: int = 0):
    sql = ["SELECT d.*, (SELECT COUNT(*) FROM dossier_fichiers f WHERE f.dossier_id=d.id) AS nb_fichiers, (SELECT COUNT(*) FROM dossier_plats x WHERE x.dossier_id=d.id) AS nb_plats FROM dossier_demo d WHERE 1=1"]
    p = []
    if not chaines: sql.append("AND d.chaine=0")
    if q: sql.append("AND (d.nom LIKE ? OR d.ville LIKE ? OR d.cp LIKE ? OR d.tel LIKE ?)"); p += [f"%{q}%"] * 4
    if etat: sql.append("AND d.etat_site_auto=?"); p.append(etat)
    if statut: sql.append("AND d.statut=?"); p.append(statut)
    if type: sql.append("AND d.type=?"); p.append(type)
    sql.append("ORDER BY CASE d.statut WHEN 'a_faire' THEN 0 WHEN 'en_cours' THEN 1 ELSE 2 END, d.ville, d.nom")
    with get_db_ctx() as c:
        rows = [dict(r) for r in c.execute(" ".join(sql), p).fetchall()]
        stats = {r["statut"]: r["n"] for r in c.execute("SELECT statut, COUNT(*) n FROM dossier_demo WHERE chaine=0 GROUP BY statut")}
        etats = [r[0] for r in c.execute("SELECT DISTINCT etat_site_auto FROM dossier_demo ORDER BY 1")]
        types = [r[0] for r in c.execute("SELECT DISTINCT type FROM dossier_demo ORDER BY 1")]
    for r in rows: r["google"] = _google(r["place_id"])
    return templates.TemplateResponse("dossiers_list.html", {"request": request, "agent": agent, "rows": rows, "stats": stats, "etats": etats,
                                      "types": types, "q": q, "etat": etat, "statut": statut, "type_f": type, "chaines": chaines})


@router.get("/dossiers/{did}", response_class=HTMLResponse)
def fiche(did: int, request: Request, agent=Depends(dep)):
    with get_db_ctx() as c:
        d = c.execute("SELECT * FROM dossier_demo WHERE id=?", (did,)).fetchone()
        if not d: raise HTTPException(status_code=404)
        fichiers = [dict(r) for r in c.execute("SELECT * FROM dossier_fichiers WHERE dossier_id=? ORDER BY genre, id", (did,)).fetchall()]
        suivant = c.execute("SELECT id FROM dossier_demo WHERE chaine=0 AND statut!='pret' AND id>? ORDER BY id LIMIT 1", (did,)).fetchone()
    d = dict(d); d["google"] = _google(d["place_id"])
    with get_db_ctx() as c:
        plats = {r["rang"]: dict(r) for r in c.execute("SELECT * FROM dossier_plats WHERE dossier_id=?", (did,)).fetchall()}
    images = [f for f in fichiers if not f["fichier"].endswith(".pdf")]
    par_genre = {g: [f for f in fichiers if f["genre"] == g] for g in GENRES}
    return templates.TemplateResponse("dossier_fiche.html", {"request": request, "agent": agent, "d": d, "par_genre": par_genre, "genres": GENRES,
                                      "plats": plats, "images": images, "nb_plats": NB_PLATS, "suivant": suivant["id"] if suivant else None})


@router.post("/dossiers/{did}/enregistrer")
async def enregistrer(did: int, request: Request, agent=Depends(dep)):
    _meme_origine(request)
    f = await request.form()
    vals = {k: str(f.get(k, "")).strip()[: LONGUEUR.get(k, 400)] for k in CHAMPS}
    if vals["site_perso"] not in ("", "oui", "non"): vals["site_perso"] = ""
    for k in ("site_url", "facebook", "instagram", "tiktok", "ubereats", "takeaway", "deliveroo"):
        if vals[k] and not re.match(r"^https?://", vals[k], re.I): vals[k] = "https://" + vals[k]
    statut = "pret" if f.get("pret") else None
    with get_db_ctx() as c:
        if not c.execute("SELECT 1 FROM dossier_demo WHERE id=?", (did,)).fetchone(): raise HTTPException(status_code=404)
        nb = c.execute("SELECT COUNT(*) FROM dossier_fichiers WHERE dossier_id=?", (did,)).fetchone()[0]
        sans_tt = 1 if f.get("sans_tiktok") else 0
        sans_ig = 1 if f.get("sans_instagram") else 0
        rempli = any(vals[k] for k in CHAMPS) or nb > 0 or sans_tt or sans_ig
        statut = statut or ("en_cours" if rempli else "a_faire")
        c.execute(f"UPDATE dossier_demo SET {', '.join(k + '=?' for k in CHAMPS)}, statut=?, maj_le=?, maj_par=? WHERE id=?",
                  [vals[k] for k in CHAMPS] + [statut, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), agent["id"], did])
        c.execute("UPDATE dossier_demo SET sans_tiktok=?, sans_instagram=? WHERE id=?", (sans_tt, sans_ig, did))
        avant = c.execute("SELECT pret_le FROM dossier_demo WHERE id=?", (did,)).fetchone()["pret_le"]
        if statut == "pret" and not avant:
            c.execute("UPDATE dossier_demo SET pret_le=?, pret_par=? WHERE id=?", (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), agent["id"], did))
        elif statut != "pret" and avant:
            c.execute("UPDATE dossier_demo SET pret_le=NULL, pret_par=NULL WHERE id=?", (did,))
        if statut == "pret": exporter_vers_call1(c, did)
    suivant = str(f.get("aller") or "")
    if suivant == "suivant":
        with get_db_ctx() as c:
            s = c.execute("SELECT id FROM dossier_demo WHERE chaine=0 AND statut!='pret' AND id>? ORDER BY id LIMIT 1", (did,)).fetchone()
        if s: return RedirectResponse(f"/dossiers/{s['id']}", status_code=303)
        return RedirectResponse("/dossiers", status_code=303)
    return RedirectResponse(f"/dossiers/{did}", status_code=303)


@router.post("/dossiers/{did}/envoyer")
async def envoyer(did: int, request: Request, genre: str = Form(...), fichiers: list[UploadFile] = File(...), agent=Depends(dep)):
    _meme_origine(request)
    if genre not in GENRES: raise HTTPException(status_code=400, detail="Genre inconnu")
    with get_db_ctx() as c:
        if not c.execute("SELECT 1 FROM dossier_demo WHERE id=?", (did,)).fetchone(): raise HTTPException(status_code=404)
        deja = c.execute("SELECT COUNT(*) FROM dossier_fichiers WHERE dossier_id=? AND genre=?", (did, genre)).fetchone()[0]
    dossier = os.path.join(BASE, str(int(did)))
    os.makedirs(dossier, exist_ok=True)
    ok, refus = 0, []
    if len(fichiers) > 60: refus.append("60 fichiers maximum par envoi"); fichiers = fichiers[:60]
    for up in fichiers:
        ext = os.path.splitext(up.filename or "")[1].lower()
        if ext == "": ext = ".png" if (up.content_type or "") == "image/png" else ""
        if ext not in SIGNATURES: refus.append(f"{(up.filename or '?')[:60]} : format non accepté"); continue
        if deja + ok >= MAX_FICHIERS_PAR_GENRE: refus.append("trop de fichiers dans cette catégorie"); break
        data = await up.read(MAX_OCTETS + 1)
        if len(data) > MAX_OCTETS: refus.append(f"{(up.filename or '?')[:60]} : plus de 15 Mo"); continue
        if not any(data.startswith(s) for s in SIGNATURES[ext]) or (ext == ".webp" and data[8:12] != b"WEBP"):
            refus.append(f"{(up.filename or '?')[:60]} : le contenu ne correspond pas au format"); continue
        nom = secrets.token_hex(10) + ext
        with open(os.path.join(dossier, nom), "wb") as fh: fh.write(data)
        with get_db_ctx() as c:
            c.execute("INSERT INTO dossier_fichiers (dossier_id,genre,fichier,nom_origine,taille,cree_le,cree_par) VALUES (?,?,?,?,?,?,?)",
                      (did, genre, nom, re.sub(r"[^\w .()-]", "_", (up.filename or "image"))[:80], len(data), datetime.now().strftime("%Y-%m-%d %H:%M:%S"), agent["id"]))
            c.execute("UPDATE dossier_demo SET statut=CASE WHEN statut='pret' THEN 'pret' ELSE 'en_cours' END, maj_le=?, maj_par=? WHERE id=?",
                      (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), agent["id"], did))
        ok += 1
    if "application/json" in request.headers.get("accept", ""): return JSONResponse({"ok": ok, "refus": refus})
    return RedirectResponse(f"/dossiers/{did}", status_code=303)


@router.get("/dossiers/{did}/fichier/{fid}")
def fichier(did: int, fid: int, agent=Depends(dep)):
    with get_db_ctx() as c:
        r = c.execute("SELECT * FROM dossier_fichiers WHERE id=? AND dossier_id=?", (fid, did)).fetchone()
    if not r: raise HTTPException(status_code=404)
    chemin = os.path.join(BASE, str(int(did)), os.path.basename(r["fichier"]))
    if not os.path.isfile(chemin): raise HTTPException(status_code=404)
    ext = os.path.splitext(chemin)[1].lower()
    return FileResponse(chemin, media_type=MIME.get(ext, "application/octet-stream"), headers={"X-Content-Type-Options": "nosniff", "Content-Disposition": "inline"})


@router.post("/dossiers/{did}/fichier/{fid}/supprimer")
def supprimer(did: int, fid: int, request: Request, agent=Depends(dep)):
    _meme_origine(request)
    with get_db_ctx() as c:
        r = c.execute("SELECT * FROM dossier_fichiers WHERE id=? AND dossier_id=?", (fid, did)).fetchone()
        if r:
            c.execute("DELETE FROM dossier_fichiers WHERE id=?", (fid,))
            try: os.remove(os.path.join(BASE, str(int(did)), os.path.basename(r["fichier"])))
            except OSError: pass
    return RedirectResponse(f"/dossiers/{did}", status_code=303)


def _prix(txt):
    t = re.sub(r"[^0-9,.]", "", str(txt or "")).replace(",", ".")
    try:
        v = float(t)
    except ValueError:
        return None
    return round(v, 2) if 0 < v < 1000 else None


@router.post("/dossiers/{did}/plats")
async def enregistrer_plats(did: int, request: Request, agent=Depends(dep)):
    """Les 10 plats à montrer dans la démo (nom, prix, catégorie, description, photo choisie parmi les images du dossier)."""
    _meme_origine(request)
    f = await request.form()
    with get_db_ctx() as c:
        if not c.execute("SELECT 1 FROM dossier_demo WHERE id=?", (did,)).fetchone(): raise HTTPException(status_code=404)
        ok_ids = {r["id"] for r in c.execute("SELECT id, fichier FROM dossier_fichiers WHERE dossier_id=?", (did,)).fetchall() if not r["fichier"].endswith(".pdf")}
        c.execute("DELETE FROM dossier_plats WHERE dossier_id=?", (did,))
        n = 0
        for i in range(1, NB_PLATS + 1):
            nom = str(f.get(f"nom_{i}", "")).strip()[:80]
            if not nom: continue
            fid = str(f.get(f"photo_{i}", "")).strip()
            fid = int(fid) if fid.isdigit() and int(fid) in ok_ids else None
            c.execute("INSERT INTO dossier_plats (dossier_id, rang, nom, prix, categorie, description, fichier_id) VALUES (?,?,?,?,?,?,?)",
                      (did, i, nom, _prix(f.get(f"prix_{i}")), str(f.get(f"cat_{i}", "")).strip()[:40], str(f.get(f"desc_{i}", "")).strip()[:300], fid))
            n += 1
        if n:
            c.execute("UPDATE dossier_demo SET statut=CASE WHEN statut='pret' THEN 'pret' ELSE 'en_cours' END, maj_le=?, maj_par=? WHERE id=?",
                      (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), agent["id"], did))
    return RedirectResponse(f"/dossiers/{did}#plats", status_code=303)


@router.post("/dossiers/{did}/final")
async def enregistrer_final(did: int, request: Request, agent=Depends(dep)):
    """Matériel pour le PRODUIT FINAL (profil complet) : carte complète collée en texte, présentation, services, livraison."""
    _meme_origine(request)
    f = await request.form()
    with get_db_ctx() as c:
        if not c.execute("SELECT 1 FROM dossier_demo WHERE id=?", (did,)).fetchone(): raise HTTPException(status_code=404)
        c.execute("UPDATE dossier_demo SET carte_texte=?, presentation=?, livraison_info=?, srv_emporter=?, srv_livraison=?, srv_surplace=?, "
                  "statut=CASE WHEN statut='pret' THEN 'pret' ELSE 'en_cours' END, maj_le=?, maj_par=? WHERE id=?",
                  (str(f.get("carte_texte", "")).strip()[:40000], str(f.get("presentation", "")).strip()[:3000], str(f.get("livraison_info", "")).strip()[:1000],
                   1 if f.get("srv_emporter") else 0, 1 if f.get("srv_livraison") else 0, 1 if f.get("srv_surplace") else 0,
                   datetime.now().strftime("%Y-%m-%d %H:%M:%S"), agent["id"], did))
    return RedirectResponse(f"/dossiers/{did}#final", status_code=303)


@router.post("/dossiers/tarif")
async def tarif(request: Request, agent=Depends(require_role("admin"))):
    """Tarif par dossier prêt (€) pour le tableau des commissions."""
    _meme_origine(request)
    f = await request.form()
    v = _prix(f.get("tarif"))
    with get_db_ctx() as c:
        c.execute("INSERT INTO configuration (cle, valeur) VALUES ('tarif_dossier', ?) ON CONFLICT(cle) DO UPDATE SET valeur=excluded.valeur", (str(v if v else 0),))
    return RedirectResponse("/recap-john?section=commissions", status_code=303)
