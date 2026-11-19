"""
Injecte le listing telephonie_8mai dans le CRM comme campagne "NAMUR 2026".
- Crée la campagne
- Importe les 168 prospects
- Les lie à la campagne (campagne_prospects)
"""
import sqlite3
import openpyxl
from datetime import date

DB_PATH = "/var/www/toktow/crm.db"
XLSX_PATH = "/var/www/toktow/info_toktow/listing_telephonie_8mai.xlsx"
CAMPAGNE_NOM = "NAMUR 2026"
FICHES_PAR_JOUR = 30
TODAY = date.today().isoformat()

conn = sqlite3.connect(DB_PATH)
conn.row_factory = sqlite3.Row

# Vérifie que la campagne n'existe pas déjà
existing = conn.execute("SELECT id FROM campagnes WHERE nom=?", (CAMPAGNE_NOM,)).fetchone()
if existing:
    print(f"Campagne '{CAMPAGNE_NOM}' existe déjà (id={existing['id']}). Abandon.")
    conn.close()
    exit(1)

# 1. Crée la campagne
conn.execute(
    "INSERT INTO campagnes (nom, description, statut, fiches_par_jour) VALUES (?,?,?,?)",
    (CAMPAGNE_NOM, "Listing téléphonie 8 mai 2026 - Province de Namur", "active", FICHES_PAR_JOUR)
)
campagne_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
print(f"Campagne créée : id={campagne_id}, nom='{CAMPAGNE_NOM}'")

# 2. Lit le fichier Excel
wb = openpyxl.load_workbook(XLSX_PATH)
ws = wb["Listing telephonie"]
headers = [str(cell.value or "").strip() for cell in ws[1]]
print(f"Colonnes détectées : {headers}")

imported = 0
errors = []

for i, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
    r = {headers[j]: (str(v).strip() if v is not None else "") for j, v in enumerate(row)}

    nom_agence   = r.get("Nom agence", "").strip()
    nom_contact  = r.get("Dirigeant", "").strip()
    telephone    = r.get("Fixe", "").strip()
    mobile       = r.get("Mobile", "").strip()
    adresse      = r.get("Adresse", "").strip()
    hvc_url      = r.get("Lien offre", "").strip()

    if not nom_agence:
        errors.append(f"Ligne {i}: nom_agence vide, ignorée")
        continue

    try:
        conn.execute("""
            INSERT INTO prospects (
                nom_agence, nom_contact, telephone, profil_tel_mobile,
                adresse, hellovecard_url, source, statut_email
            ) VALUES (?,?,?,?,?,?,?,?)
        """, (
            nom_agence, nom_contact, telephone, mobile,
            adresse, hvc_url, "listing_8mai_2026", "ok_envoi_mail"
        ))
        prospect_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        # 3. Lie à la campagne
        conn.execute("""
            INSERT INTO campagne_prospects
            (campagne_id, prospect_id, date_affectation, statut_actuel)
            VALUES (?,?,?,'a_appeler')
        """, (campagne_id, prospect_id, TODAY))

        imported += 1
    except Exception as e:
        errors.append(f"Ligne {i} ({nom_agence}): {e}")

conn.commit()
conn.close()

print(f"\n✓ {imported} prospects importés et liés à la campagne '{CAMPAGNE_NOM}'")
if errors:
    print(f"\n⚠ {len(errors)} erreurs :")
    for e in errors:
        print(f"  - {e}")
