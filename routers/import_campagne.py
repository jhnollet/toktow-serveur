import os
import glob
from datetime import date
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
import openpyxl

from fastapi.templating import Jinja2Templates
from auth import require_role
from database import get_db_ctx

router = APIRouter()
templates = Jinja2Templates(directory="templates")

XLSX_DIR = "/var/www/toktow/info_toktow"

COL_ACTIVITE   = 0
COL_TEL_RAW    = 1
COL_NB_AVIS    = 2
COL_NOTE       = 3
COL_REVIEW_LINK = 5
COL_NOM        = 6
COL_ADRESSE    = 7
COL_VILLE      = 8
COL_CP         = 9
COL_TEL        = 14
COL_PLACE_ID   = 23
COL_EMAIL      = 25

GENRE_RULES = [
    ("💇 Coiffure & Barbier",      ["coiffure", "coiffeur", "barbier", "barbershop"]),
    ("💆 Beauté & Soins",          ["beaute", "esthetique", "massage", "masseur", "masseuse",
                                    "onglerie", "manucure", "tatouage", "piercing",
                                    "yoga", "pilates", "hammam", "soins", "soin-",
                                    "nails", "maquillage", "epilation", "institut",
                                    "reflexolog", "bien-etre", "relaxation", "spa-"]),
    ("🍞 Boulangerie & Pâtisserie", ["boulangerie", "patisserie", "viennoiserie",
                                     "confiserie", "chocolatier", "chocolaterie",
                                     "biscuiterie", "dessert"]),
    ("🥩 Bouche & Alimentation",   ["laiterie", "-boucherie", "charcuterie", "fromagerie",
                                    "poissonnerie", "-primeur-", "epicerie", "alimentation",
                                    "supermarche", "traiteur", "caviste", "cave-a-vins",
                                    "herboristerie", "dietetique", "nutrition", "bio-",
                                    "fruits", "legumes", "grillades"]),
    ("🍽️ Restauration & Café",     ["restaurant", "brasserie", "-cafe-", "-cafe$", "bistro",
                                    "friterie", "pizzeria", "pizza", "kebab", "sushi",
                                    "burger", "fast-food", "snack", "sandwicherie",
                                    "creperie", "glacier", "-bar-", "taverne", "pub",
                                    "chinois-a-emporter", "livraison-de"]),
    ("🏥 Santé & Paramédical",     ["pharmacie", "medecin", "dentiste", "kinesitherapie",
                                    "kine", "opticien", "orthopediste", "orthophoniste",
                                    "infirmier", "laboratoire", "veterinaire", "clinique",
                                    "hopital", "osteopathe", "psychologue", "psychiatre",
                                    "cardiologue", "chirurgien", "dermatologue",
                                    "gynecologie", "pediatre", "acupuncteur",
                                    "nutritionniste", "drugstore", "praticien-de-medecine"]),
    ("🚗 Automobile",              ["garage-auto", "carrosserie", "mecanique", "pneu",
                                    "pneumatique", "car-wash", "lavage-auto",
                                    "-moto", "bicyclette", "-velo", "scooter",
                                    "concessionnaire"]),
    ("🏠 Bâtiment & Rénovation",   ["plombier", "electricien", "menuisier", "charpentier",
                                    "peintre", "carreleur", "serrurier", "vitrier",
                                    "couvreur", "chauffag", "climatisation", "isolation",
                                    "demenagement", "renovation", "construction",
                                    "maconnerie", "toiture", "soudeur", "ferronnier",
                                    "ebeniste", "cuisiniste", "fournisseur-de-portes",
                                    "entrepreneur-specialise", "geometre"]),
    ("👔 Mode & Textile",          ["vetement", "-mode-", "pret-a-porter", "chaussure",
                                    "lingerie", "bijoutier", "bijouterie", "joailler",
                                    "maroquinerie", "couturier", "couture", "retouche",
                                    "textile", "friperie", "laine"]),
    ("🛒 Commerce & Distribution", ["magasin", "boutique", "distribution", "grossiste",
                                    "librairie", "papeterie", "tabac", "jouet", "cadeaux",
                                    "decoration", "meubles", "electromenager", "cigare",
                                    "cigarette", "figurine", "collectionn", "bricolage",
                                    "feng-shui", "mariage"]),
    ("🏫 Éducation & Formation",   ["ecole", "formation", "auto-ecole", "cours",
                                    "academie", "soutien-scolaire", "langue",
                                    "universite", "college", "creche"]),
    ("💼 Services Pro & Finance",  ["comptable", "avocat", "notaire", "agence-immobiliere",
                                    "assurance", "banque", "conseiller", "consultant",
                                    "architecte", "expert", "fiduciaire", "interim",
                                    "ressources-humaines", "coach", "coaching",
                                    "organisateur", "evenement", "celebrant",
                                    "coworking", "decorateur"]),
    ("🎭 Loisirs & Sport",         ["sport", "fitness", "gym", "musculation", "musique",
                                    "cinema", "theatre", "galerie", "musee", "club",
                                    "piscine", "tennis", "football", "natation", "danse",
                                    "arts-martiaux", "bowling", "billard",
                                    "laser-game", "paintball", "jeux-video",
                                    "loisirs-creatifs", "lieu-devenements"]),
    ("🏨 Hébergement & Tourisme",  ["hotel", "auberge", "gite", "chambres-dhotes",
                                    "camping", "tourisme", "agence-de-voyage"]),
    ("🌿 Fleurs & Jardin",         ["fleuriste", "jardinerie", "jardinage", "fleurs",
                                    "plantes", "paysagiste", "energie-solaire"]),
    ("🐾 Animaux",                 ["animalerie", "toilettage", "dresseur", "veterinaire"]),
    ("🖥️ Informatique & Tech",     ["informatique", "ordinateur", "reparation-telephone",
                                    "reparation-informatique", "electronique",
                                    "photographe", "telecom", "mobiles", "cybercafe"]),
    ("🔧 Artisanat & Industrie",   ["artisan", "industrie", "fabrication", "atelier",
                                    "imprimerie", "imprimeur", "serigraphie", "graveur", "gravure",
                                    "luthier", "marbre", "pressing"]),
]

# Exact-match overrides : slug exact → genre (évite les faux positifs regex)
_EXACT_GENRE = {
    "cafe":   "🍽️ Restauration & Café",
    "café":   "🍽️ Restauration & Café",
    "bistro": "🍽️ Restauration & Café",
    "boucherie-charcuterie": "🥩 Bouche & Alimentation",
    "cave-a-vins":           "🥩 Bouche & Alimentation",
}


def _classify_activite(slug: str) -> str:
    a = slug.lower().rstrip("-. ")
    if a in _EXACT_GENRE:
        return _EXACT_GENRE[a]
    for genre, keywords in GENRE_RULES:
        for kw in keywords:
            # Support ancrage : -kw = doit être précédé d'un tiret, kw$ = fin de chaîne
            if kw.startswith("-") and kw.endswith("-"):
                if kw[1:-1] in a.split("-"):
                    return genre
            elif kw.startswith("-"):
                if ("-" + kw[1:]) in a or a.startswith(kw[1:]):
                    return genre
            elif kw.endswith("$"):
                if a.endswith(kw[:-1]):
                    return genre
            else:
                if kw in a:
                    return genre
    return "🔵 Autres"


def _list_xlsx():
    files = glob.glob(os.path.join(XLSX_DIR, "*.xlsx"))
    return sorted([os.path.basename(f) for f in files])


def _load_rows(filename: str):
    path = os.path.join(XLSX_DIR, filename)
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    rows = []
    for i, row in enumerate(ws.iter_rows(min_row=2, values_only=True)):
        nom = str(row[COL_NOM] or "").strip()
        if not nom:
            continue
        rows.append(row)
    wb.close()
    return rows


@router.get("/admin/import-campagne", response_class=HTMLResponse)
async def import_campagne_page(
    request: Request,
    agent=Depends(require_role("admin")),
):
    fichiers = _list_xlsx()
    return templates.TemplateResponse("admin_import_campagne.html", {
        "request": request,
        "agent": agent,
        "fichiers": fichiers,
    })


@router.post("/admin/import-campagne/analyse", response_class=JSONResponse)
async def analyse_fichier(request: Request, agent=Depends(require_role("admin"))):
    body = await request.json()
    filename = body.get("fichier", "")
    if not filename or ".." in filename:
        return JSONResponse({"error": "Fichier invalide"}, status_code=400)

    rows = _load_rows(filename)

    activites: dict[str, int] = {}
    villes: dict[str, int] = {}
    codes: dict[str, int] = {}
    cp_to_villes: dict[str, set] = {}
    ville_to_cps: dict[str, set] = {}
    cp_act_count: dict[str, dict[str, int]] = {}

    for row in rows:
        act = str(row[COL_ACTIVITE] or "").strip()
        ville = str(row[COL_VILLE] or "").strip()
        cp = str(row[COL_CP] or "").strip()
        if act:
            activites[act] = activites.get(act, 0) + 1
        if ville:
            villes[ville] = villes.get(ville, 0) + 1
        if cp:
            codes[cp] = codes.get(cp, 0) + 1
        if cp and ville:
            cp_to_villes.setdefault(cp, set()).add(ville)
            ville_to_cps.setdefault(ville, set()).add(cp)
        if cp and act:
            cp_act_count.setdefault(cp, {})
            cp_act_count[cp][act] = cp_act_count[cp].get(act, 0) + 1

    sorted_activites = sorted(
        [{"nom": k, "count": v} for k, v in activites.items()],
        key=lambda x: -x["count"]
    )

    genre_map: dict[str, list] = {}
    for act in sorted_activites:
        g = _classify_activite(act["nom"])
        genre_map.setdefault(g, []).append(act)

    genres = []
    for genre_name, _ in GENRE_RULES:
        if genre_name in genre_map:
            genres.append({"nom": genre_name, "activites": genre_map[genre_name]})
    if "🔵 Autres" in genre_map:
        genres.append({"nom": "🔵 Autres", "activites": genre_map["🔵 Autres"]})

    return JSONResponse({
        "total": len(rows),
        "activites": sorted_activites,
        "genres": genres,
        "villes": sorted([{"nom": k, "count": v} for k, v in villes.items()], key=lambda x: -x["count"]),
        "codes": sorted([{"nom": k, "count": v} for k, v in codes.items()], key=lambda x: x["nom"]),
        "cp_to_villes": {k: list(v) for k, v in cp_to_villes.items()},
        "ville_to_cps": {k: list(v) for k, v in ville_to_cps.items()},
        "cp_act_count": cp_act_count,
    })


@router.post("/admin/import-campagne/preview", response_class=JSONResponse)
async def preview_filtre(request: Request, agent=Depends(require_role("admin"))):
    body = await request.json()
    filename = body.get("fichier", "")
    activites_sel = set(body.get("activites", []))
    villes_sel = set(body.get("villes", []))
    codes_sel = set(body.get("codes", []))
    note_min = float(body.get("note_min", 0))

    if not filename or ".." in filename:
        return JSONResponse({"error": "Fichier invalide"}, status_code=400)

    rows = _load_rows(filename)
    count = 0
    for row in rows:
        act = str(row[COL_ACTIVITE] or "").strip()
        ville = str(row[COL_VILLE] or "").strip()
        cp = str(row[COL_CP] or "").strip()
        try:
            note = float(row[COL_NOTE] or 0)
        except (TypeError, ValueError):
            note = 0.0

        if activites_sel and act not in activites_sel:
            continue
        if villes_sel and ville not in villes_sel:
            continue
        if codes_sel and cp not in codes_sel:
            continue
        if note_min > 0 and note < note_min:
            continue
        count += 1

    return JSONResponse({"count": count})


@router.post("/admin/import-campagne/creer", response_class=JSONResponse)
async def creer_campagne(request: Request, agent=Depends(require_role("admin"))):
    body = await request.json()
    filename   = body.get("fichier", "")
    nom_camp   = body.get("nom_campagne", "").strip()
    desc_camp  = body.get("description", "").strip()
    fiches_j   = int(body.get("fiches_par_jour", 30))
    activites_sel = set(body.get("activites", []))
    villes_sel    = set(body.get("villes", []))
    codes_sel     = set(body.get("codes", []))
    note_min      = float(body.get("note_min", 0))

    if not filename or ".." in filename:
        return JSONResponse({"error": "Fichier invalide"}, status_code=400)
    if not nom_camp:
        return JSONResponse({"error": "Nom de campagne requis"}, status_code=400)

    rows = _load_rows(filename)
    today = date.today().isoformat()

    with get_db_ctx() as conn:
        existing = conn.execute("SELECT id FROM campagnes WHERE nom=?", (nom_camp,)).fetchone()
        if existing:
            return JSONResponse({"error": f"Campagne '{nom_camp}' existe déjà"}, status_code=409)

        conn.execute(
            "INSERT INTO campagnes (nom, description, statut, fiches_par_jour) VALUES (?,?,?,?)",
            (nom_camp, desc_camp or f"Import {filename}", "active", fiches_j)
        )
        campagne_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        imported = 0
        skipped  = 0

        for row in rows:
            act   = str(row[COL_ACTIVITE] or "").strip()
            ville = str(row[COL_VILLE] or "").strip()
            cp    = str(row[COL_CP] or "").strip()
            try:
                note = float(row[COL_NOTE] or 0)
            except (TypeError, ValueError):
                note = 0.0

            if activites_sel and act not in activites_sel:
                skipped += 1; continue
            if villes_sel and ville not in villes_sel:
                skipped += 1; continue
            if codes_sel and cp not in codes_sel:
                skipped += 1; continue
            if note_min > 0 and note < note_min:
                skipped += 1; continue

            nom       = str(row[COL_NOM] or "").strip()
            telephone = str(row[COL_TEL] or row[COL_TEL_RAW] or "").strip()
            adresse   = str(row[COL_ADRESSE] or "").strip()
            cp        = str(row[COL_CP] or "").strip()
            email     = str(row[COL_EMAIL] or "").strip() or None
            review_link = str(row[COL_REVIEW_LINK] or "").strip() or None
            if review_link and not review_link[:4].lower() == "http":
                review_link = None
            place_id  = str(row[COL_PLACE_ID] or "").strip() or None

            try:
                nb_avis = int(row[COL_NB_AVIS] or 0)
            except (TypeError, ValueError):
                nb_avis = 0

            try:
                conn.execute("""
                    INSERT INTO prospects
                        (nom_agence, telephone, adresse, ville, code_postal,
                         google_rating, review_count, review_link, place_id,
                         email, activite, source, statut_email)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    nom, telephone, adresse, ville, cp,
                    note if note > 0 else None, nb_avis if nb_avis > 0 else None,
                    review_link, place_id,
                    email, act, f"import_{filename[:30]}", "ok_envoi_mail"
                ))
                prospect_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

                conn.execute("""
                    INSERT INTO campagne_prospects
                        (campagne_id, prospect_id, date_affectation, statut_actuel)
                    VALUES (?,?,?,'a_appeler')
                """, (campagne_id, prospect_id, today))

                imported += 1
            except Exception:
                skipped += 1

        conn.commit()

    return JSONResponse({
        "ok": True,
        "campagne_id": campagne_id,
        "nom": nom_camp,
        "imported": imported,
        "skipped": skipped,
    })
