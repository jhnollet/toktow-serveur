#!/usr/bin/env python3
"""26/10 user : lit nom / téléphone / adresse / activité d une page Google Maps
(navigateur invisible, gratuit, pas d API payante). Appelé par /call1/api/lien-google.
Usage : lire_fiche_google.py <url google> [nom de secours] → JSON sur stdout."""
import os, sys, json, re
# Toktow tourne en www-data : navigateurs Playwright partagés (pas dans /root/.cache)
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/ms-playwright")
from urllib.parse import quote_plus, unquote
from playwright.sync_api import sync_playwright


def lire(pg, url):
    pg.goto(url, timeout=20000, wait_until="domcontentloaded")
    for sel in ["button[aria-label*=\"Tout accepter\"]", "form[action*=consent] button"]:
        try:
            pg.click(sel, timeout=2500)
            break
        except Exception:
            pass
    try:
        pg.wait_for_selector("[data-item-id^=\"phone:tel:\"], [data-item-id=\"address\"]", timeout=8000)
    except Exception:
        pass
    h1 = pg.query_selector("h1")
    r = {"nom": (h1.inner_text().strip() if h1 else ""), "telephone": "", "adresse": "",
         "code_postal": "", "ville": "", "activite": "", "note": "", "nb_avis": "", "place_id": ""}
    tel = pg.query_selector("[data-item-id^=\"phone:tel:\"]")
    if tel:
        lbl = tel.get_attribute("aria-label") or ""
        r["telephone"] = lbl.split(":", 1)[-1].strip() or tel.get_attribute("data-item-id")[10:]
    adr = pg.query_selector("[data-item-id=\"address\"]")
    if adr:
        a = (adr.get_attribute("aria-label") or "").split(":", 1)[-1].strip()
        a = re.sub(r",\s*(Belgique|België|Belgium|France)$", "", a)
        m = re.match(r"^(.*),\s*(\d{4,5})\s+(.+)$", a)
        if m:
            r["adresse"], r["code_postal"], r["ville"] = m.group(1).strip(), m.group(2), m.group(3).strip()
        else:
            r["adresse"] = a
    note = pg.query_selector("div.F7nice")   # 26/10 user : la note Google (le nb d'avis n'est pas montré hors connexion)
    if note:
        m = re.search(r"\b([1-5](?:[,.]\d)?)\b", note.inner_text())
        if m:
            r["note"] = m.group(1).replace(",", ".")
        m = re.search(r"\(([\d\s.\u202f\xa0]+)\)", note.inner_text())
        if m:
            r["nb_avis"] = re.sub(r"\D", "", m.group(1))
    cat = pg.query_selector("button[jsaction*=category]")
    if cat:
        r["activite"] = cat.inner_text().strip()
    # 26/10 user : « il manque le lien NFC » (= lien avis Google, construit avec le place_id).
    # Le place_id n'est pas dans la page : Google l'envoie quand on clique « Rédiger un avis ».
    avis = pg.query_selector("button[aria-label=\"Rédiger un avis\"]")
    if avis:
        try:
            with pg.expect_request(lambda q: "placeid=" in q.url, timeout=6000) as req:
                avis.click()
            m = re.search(r"placeid=(ChIJ[\w-]{10,})", unquote(req.value.url))
            if m:
                r["place_id"] = m.group(1)
        except Exception:
            pass
        for autre in pg.context.pages[1:]:   # fenêtre de connexion Google ouverte par le clic
            autre.close()
    return r


def main(url, secours):
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        try:
            pg = b.new_page(locale="fr-BE")
            res = lire(pg, url)
            if not res.get("telephone") and secours:
                res2 = lire(pg, "https://www.google.com/maps/search/?api=1&hl=fr&query=" + quote_plus(secours))
                if res2.get("nom"):
                    res = res2
            return res
        finally:
            b.close()


try:
    res = main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "")
except Exception as e:
    res = {"erreur": str(e)[:200]}
print(json.dumps(res, ensure_ascii=False))
