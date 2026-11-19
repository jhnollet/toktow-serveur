#!/usr/bin/env python3
"""
Script nuit - Detection commerces fermes via Playwright
Fichier source : PROSPECTION TAG HAINAUT BELGIQUE.xlsx
Duree estimee  : ~16h pour 14 000 lignes
Reprise auto   : si interrompu, reprend ou il s'est arrete
"""
import json, time, os
from datetime import datetime
import openpyxl
from playwright.sync_api import sync_playwright

FICHIER_EXCEL    = '/var/www/toktow/info_toktow/PROSPECTION TAG HAINAUT BELGIQUE.xlsx'
FICHIER_SORTIE   = '/var/www/toktow/info_toktow/LISTING_NETTOYE.xlsx'
FICHIER_PROGRESS = '/var/www/toktow/scripts/progress_nuit.json'
FICHIER_LOG      = '/var/www/toktow/scripts/log_fermes.txt'

DELAI_SEC = 3

def log(msg):
    ts = datetime.now().strftime('%H:%M:%S')
    line = '[{}] {}'.format(ts, msg)
    print(line)
    with open(FICHIER_LOG, 'a') as f:
        f.write(line + '\n')

def charger_progress():
    if os.path.exists(FICHIER_PROGRESS):
        with open(FICHIER_PROGRESS) as f:
            return json.load(f)
    return {'done': {}, 'derniere_ligne': 0}

def sauver_progress(prog):
    with open(FICHIER_PROGRESS, 'w') as f:
        json.dump(prog, f)

def check_ferme(page, place_id):
    try:
        url = 'https://www.google.com/maps/place/?q=place_id:{}&hl=fr'.format(place_id)
        page.goto(url, timeout=20000, wait_until='domcontentloaded')
        time.sleep(2)
        content = page.content().lower()
        if 'définitivement fermé' in content or 'permanently closed' in content:
            return 'CLOSED_PERMANENTLY'
        elif 'temporairement fermé' in content or 'temporarily closed' in content:
            return 'CLOSED_TEMPORARILY'
        return 'OPERATIONAL'
    except Exception as e:
        return 'ERREUR:{}'.format(str(e)[:50])

def main():
    log('=== DEMARRAGE SCRIPT NUIT ===')

    prog = charger_progress()
    done = prog['done']
    log('Progression existante: {} lignes deja traitees'.format(len(done)))

    log('Chargement Excel...')
    wb = openpyxl.load_workbook(FICHIER_EXCEL, read_only=True)
    ws = wb.active
    headers = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
    all_rows = list(ws.iter_rows(min_row=2, values_only=True))
    total = len(all_rows)
    log('Total lignes: {}'.format(total))

    stats = {'operational': 0, 'ferme': 0, 'temp_ferme': 0, 'erreur': 0, 'sans_id': 0}
    fermes = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            locale='fr-FR',
            user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36'
        )
        page = context.new_page()

        for i, row in enumerate(all_rows):
            place_id = row[23]
            nom = row[6] or 'Ligne {}'.format(i + 2)

            if not place_id:
                stats['sans_id'] += 1
                done[str(i)] = 'NO_ID'
                continue

            if str(i) in done:
                r = done[str(i)]
                if r == 'CLOSED_PERMANENTLY':
                    stats['ferme'] += 1
                    fermes.append(i)
                elif r == 'CLOSED_TEMPORARILY':
                    stats['temp_ferme'] += 1
                else:
                    stats['operational'] += 1
                continue

            status = check_ferme(page, place_id)
            done[str(i)] = status

            if status == 'CLOSED_PERMANENTLY':
                stats['ferme'] += 1
                fermes.append(i)
                log('[{}/{}] FERME: {}'.format(i + 1, total, nom))
            elif status == 'CLOSED_TEMPORARILY':
                stats['temp_ferme'] += 1
                log('[{}/{}] TEMP FERME: {}'.format(i + 1, total, nom))
            elif status.startswith('ERREUR'):
                stats['erreur'] += 1

            else:
                stats['operational'] += 1

            if (i + 1) % 20 == 0:
                sauver_progress({'done': done, 'derniere_ligne': i})
                log('--- {}/{} | OK:{} | Fermes:{} | Erreurs:{}'.format(
                    i + 1, total, stats['operational'], stats['ferme'], stats['erreur']))

            time.sleep(DELAI_SEC)

        browser.close()

    sauver_progress({'done': done, 'derniere_ligne': total})

    log('Generation du fichier nettoye...')
    fermes_set = set(fermes)
    wb_out = openpyxl.Workbook()
    ws_out = wb_out.active
    ws_out.append(headers)
    supprimes = 0
    for i, row in enumerate(all_rows):
        if i not in fermes_set:
            ws_out.append(list(row))
        else:
            supprimes += 1
    wb_out.save(FICHIER_SORTIE)

    log('=== TERMINE ===')
    log('OPERATIONAL   : {}'.format(stats['operational']))
    log('FERMES DEFIT. : {}'.format(stats['ferme']))
    log('TEMP FERMES   : {}'.format(stats['temp_ferme']))
    log('ERREURS       : {}'.format(stats['erreur']))
    log('SANS PLACE ID : {}'.format(stats['sans_id']))
    log('Fichier propre: {} ({} lignes)'.format(FICHIER_SORTIE, total - supprimes))

if __name__ == '__main__':
    main()
