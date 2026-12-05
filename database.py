import sqlite3
import os
from contextlib import contextmanager

DB_PATH = os.path.join(os.path.dirname(__file__), "crm.db")


def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def get_db_ctx():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _add_column_if_missing(conn, table, column, col_def):
    """Ajoute une colonne si elle n'existe pas déjà."""
    existing = [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")


def init_db():
    with get_db_ctx() as conn:
        # Création des tables principales
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS equipes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code_equipe TEXT UNIQUE NOT NULL,
                nom TEXT NOT NULL,
                responsable TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS agents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                equipe_id INTEGER REFERENCES equipes(id),
                nom TEXT NOT NULL,
                prenom TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                mot_de_passe TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'agent',
                langue TEXT NOT NULL DEFAULT 'fr',
                actif INTEGER DEFAULT 1,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS prospects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nom_agence TEXT NOT NULL,
                nom_contact TEXT,
                prenom_contact TEXT,
                fonction_contact TEXT,
                adresse TEXT,
                ville TEXT,
                code_postal TEXT,
                province TEXT,
                telephone TEXT,
                profil_tel_fixe TEXT,
                profil_tel_fixe2 TEXT,
                profil_tel_mobile TEXT,
                profil_tel_mobile2 TEXT,
                email TEXT,
                website TEXT,
                place_id TEXT,
                google_rating REAL,
                review_count INTEGER,
                review_link TEXT,
                hellovecard_url TEXT,
                source TEXT,
                statut_email TEXT DEFAULT 'non_ok_envoi_mail',
                email_envoye_at DATETIME,
                agent_id INTEGER REFERENCES agents(id),
                date_affectation DATETIME,
                garage BOOLEAN DEFAULT FALSE,
                garage_date_entree DATETIME,
                agent_origine_id INTEGER REFERENCES agents(id),
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS campagnes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nom TEXT NOT NULL,
                description TEXT,
                statut TEXT DEFAULT 'active',
                fiches_par_jour INTEGER DEFAULT 30,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS campagne_equipes (
                campagne_id INTEGER REFERENCES campagnes(id),
                equipe_id INTEGER REFERENCES equipes(id),
                assigned_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (campagne_id, equipe_id)
            );

            CREATE TABLE IF NOT EXISTS campagne_agents (
                campagne_id INTEGER REFERENCES campagnes(id),
                agent_id INTEGER REFERENCES agents(id),
                assigned_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (campagne_id, agent_id)
            );

            CREATE TABLE IF NOT EXISTS campagne_prospects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campagne_id INTEGER REFERENCES campagnes(id),
                prospect_id INTEGER REFERENCES prospects(id),
                agent_id INTEGER REFERENCES agents(id),
                date_affectation DATE,
                statut_actuel TEXT DEFAULT 'a_appeler',
                UNIQUE(prospect_id, campagne_id)
            );

            CREATE TABLE IF NOT EXISTS statuts_ref (
                code TEXT PRIMARY KEY,
                libelle TEXT NOT NULL,
                couleur TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS appels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                prospect_id INTEGER REFERENCES prospects(id),
                campagne_prospect_id INTEGER REFERENCES campagne_prospects(id),
                agent_id INTEGER REFERENCES agents(id),
                date_appel DATETIME DEFAULT CURRENT_TIMESTAMP,
                statut TEXT REFERENCES statuts_ref(code),
                notes TEXT,
                rappel_at DATETIME,
                rdv_at DATETIME,
                pack_commande TEXT,
                prix_base REAL,
                code_promo REAL DEFAULT 0,
                prix_final REAL,
                nom_contact TEXT,
                prenom_contact TEXT,
                fonction_contact TEXT,
                profil_tel_fixe TEXT,
                profil_tel_fixe2 TEXT,
                profil_tel_mobile TEXT,
                profil_tel_mobile2 TEXT,
                mode_paiement TEXT,
                signature_agent TEXT
            );

            CREATE TABLE IF NOT EXISTS agents_profil (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                appel_id INTEGER REFERENCES appels(id),
                nom TEXT,
                prenom TEXT,
                fonction TEXT,
                mobile TEXT,
                profil_url TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS garage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                prospect_id INTEGER REFERENCES prospects(id),
                agent_origine_id INTEGER REFERENCES agents(id),
                date_entree DATETIME DEFAULT CURRENT_TIMESTAMP,
                date_fiche_ancienne DATETIME,
                date_fiche_recente DATETIME,
                redistribue_a INTEGER REFERENCES agents(id),
                redistribue_at DATETIME
            );

            CREATE TABLE IF NOT EXISTS configuration (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cle TEXT UNIQUE NOT NULL,
                valeur TEXT
            );
        """)

        # Table logs_actions — traçabilité complète
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS logs_actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id INTEGER REFERENCES agents(id),
                action TEXT NOT NULL,
                prospect_id INTEGER,
                nom_agence TEXT,
                details TEXT,
                ip_address TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_logs_agent ON logs_actions(agent_id);
            CREATE INDEX IF NOT EXISTS idx_logs_created ON logs_actions(created_at);
        """)

        # Nouvelles tables v3 — file partagée + verrous + rdv commerciaux
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS verrous (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cp_id INTEGER UNIQUE REFERENCES campagne_prospects(id),
                agent_id INTEGER REFERENCES agents(id),
                locked_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                expires_at DATETIME NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rdv (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cp_id INTEGER REFERENCES campagne_prospects(id),
                commercial_id INTEGER REFERENCES agents(id),
                agent_id INTEGER REFERENCES agents(id),
                date_rdv DATE NOT NULL,
                heure_rdv TEXT NOT NULL,
                commentaire_call1 TEXT,
                commentaire_commercial TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS blocages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                commercial_id INTEGER REFERENCES agents(id),
                date_blocage DATE NOT NULL,
                heure TEXT NOT NULL,
                UNIQUE(commercial_id, date_blocage, heure)
            );

            CREATE TABLE IF NOT EXISTS centres (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nom_societe TEXT NOT NULL,
                pays TEXT NOT NULL DEFAULT 'Tunisie',
                nom_responsable TEXT NOT NULL,
                prenom_responsable TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                telephone TEXT NOT NULL,
                nb_agents_prevu INTEGER DEFAULT 1,
                message TEXT,
                statut TEXT NOT NULL DEFAULT 'en_attente',
                date_demande DATETIME DEFAULT CURRENT_TIMESTAMP,
                date_validation DATETIME,
                valide_par INTEGER REFERENCES agents(id),
                notes_admin TEXT
            );

            CREATE TABLE IF NOT EXISTS rdv_partenaires (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                centre_id INTEGER NOT NULL REFERENCES centres(id),
                reserve_par_id INTEGER REFERENCES agents(id),
                valide_par_id INTEGER REFERENCES agents(id),
                commercial_id INTEGER REFERENCES agents(id),
                date_rdv DATE NOT NULL,
                heure_rdv TEXT NOT NULL,
                statut TEXT NOT NULL DEFAULT 'reserve',
                reserve_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                expire_at DATETIME,
                valide_at DATETIME,
                nom_contact TEXT,
                prenom_contact TEXT,
                nom_societe_prospect TEXT,
                tel_fixe TEXT,
                tel_portable TEXT,
                email_prospect TEXT,
                commentaire TEXT,
                email_api_valide INTEGER DEFAULT 0,
                hlr_valide INTEGER DEFAULT 0,
                hlr_operateur TEXT,
                hlr_type TEXT,
                enregistrement_path TEXT,
                enregistrement_duree INTEGER,
                confirmation_envoyee_at DATETIME,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS sms_ludvine_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                direction TEXT NOT NULL,
                tel_contact TEXT NOT NULL,
                body TEXT NOT NULL,
                agent_id INTEGER REFERENCES agents(id),
                lu INTEGER DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS voice_reception (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                agent_id INTEGER REFERENCES agents(id),
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS appels_voix_ludvine (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                direction TEXT NOT NULL,
                tel_distant TEXT NOT NULL,
                agent_id INTEGER REFERENCES agents(id),
                statut TEXT,
                recording_path TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS toktow_credits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                client_id INTEGER NOT NULL REFERENCES toktow_clients(id),
                montant REAL NOT NULL,
                note TEXT,
                agent_id INTEGER REFERENCES agents(id),
                order_ref TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS toktow_numeros_pool (
                numero TEXT PRIMARY KEY,
                statut TEXT NOT NULL DEFAULT 'disponible',
                assigned_client_id INTEGER REFERENCES toktow_clients(id),
                assigned_at DATETIME,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS toktow_clients_creation_log (
                order_ref TEXT PRIMARY KEY,
                client_id INTEGER REFERENCES toktow_clients(id),
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
        """)


        # Migration: ajouter les colonnes manquantes sur les tables existantes
        _add_column_if_missing(conn, "agents", "centre_id", "INTEGER REFERENCES centres(id)")
        _add_column_if_missing(conn, "agents", "est_superviseur", "INTEGER DEFAULT 0")
        _add_column_if_missing(conn, "agents", "langue", "TEXT NOT NULL DEFAULT 'fr'")
        _add_column_if_missing(conn, "prospects", "agent_id", "INTEGER REFERENCES agents(id)")
        _add_column_if_missing(conn, "prospects", "date_affectation", "DATETIME")
        _add_column_if_missing(conn, "prospects", "garage", "BOOLEAN DEFAULT FALSE")
        _add_column_if_missing(conn, "prospects", "garage_date_entree", "DATETIME")
        _add_column_if_missing(conn, "prospects", "agent_origine_id", "INTEGER REFERENCES agents(id)")
        _add_column_if_missing(conn, "appels", "rdv_at", "DATETIME")
        _add_column_if_missing(conn, "appels", "signature_agent", "TEXT")
        _add_column_if_missing(conn, "appels", "rdv_contact_nom", "TEXT")
        _add_column_if_missing(conn, "appels", "rdv_contact_grade", "TEXT")
        _add_column_if_missing(conn, "appels", "motif_rappel", "TEXT")
        _add_column_if_missing(conn, "appels", "commentaire_call1", "TEXT")
        _add_column_if_missing(conn, "appels", "agent_rappel_id", "INTEGER REFERENCES agents(id)")
        _add_column_if_missing(conn, "agents", "campagne_active_id", "INTEGER REFERENCES campagnes(id)")
        _add_column_if_missing(conn, "agents", "last_seen", "DATETIME")
        _add_column_if_missing(conn, "appels", "nb_cartes", "INTEGER")
        _add_column_if_missing(conn, "appels", "adresse_livraison", "TEXT")
        _add_column_if_missing(conn, "appels", "carte1_type", "TEXT")
        _add_column_if_missing(conn, "appels", "carte1_nb", "INTEGER")
        _add_column_if_missing(conn, "appels", "carte2_type", "TEXT")
        _add_column_if_missing(conn, "appels", "carte2_nb", "INTEGER")
        _add_column_if_missing(conn, "appels_voix_ludvine", "duree_secondes", "INTEGER")
        _add_column_if_missing(conn, "appels_voix_ludvine", "type_numero", "TEXT")
        _add_column_if_missing(conn, "appels_voix_ludvine", "cout", "REAL")
        _add_column_if_missing(conn, "appels_voix_ludvine", "conversation_uuid", "TEXT")
        _add_column_if_missing(conn, "sms_ludvine_messages", "cout", "REAL")
        _add_column_if_missing(conn, "toktow_credits", "order_ref", "TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_toktow_credits_order_ref "
            "ON toktow_credits(order_ref) WHERE order_ref IS NOT NULL"
        )

        # Insert statuts_ref
        statuts = [
            ('a_appeler', 'À appeler', '#3B8BD4'),
            ('pas_repondu', 'Répondeur', '#888780'),
            ('messagerie', 'Messagerie', '#B4B2A9'),
            ('rappeler', 'À rappeler', '#EF9F27'),
            ('rdv_pris', 'RDV pris', '#1D9E75'),
            ('bc_ok', 'BC OK', '#639922'),
            ('paiement_recu', 'Paiement reçu', '#1D9E75'),
            ('en_attente_photos', 'En attente photos', '#EF9F27'),
            ('profils_crees', 'Profils créés', '#639922'),
            ('dossier_termine', 'Dossier terminé', '#27500A'),
            ('pas_interesse', 'Pas intéressé', '#D85A30'),
            ('hors_cible', 'Hors cible', '#993C1D'),
            ('liste_noire', 'Liste noire', '#A32D2D'),
            ('ferme', 'Fermé', '#4A4A4A'),
            ('vendu', 'Vendu', '#0B6E3A'),   # 14/10
            ('ajoute', 'Ajouté', '#7B3FA0'),   # 10/11 user
        ]
        conn.executemany(
            "INSERT OR IGNORE INTO statuts_ref (code, libelle, couleur) VALUES (?,?,?)",
            statuts
        )

        # Default configuration
        script_fr = """Bonjour, je suis [Prénom] de HelloVecard Belgium.

Je vous appelle car nous avons créé un profil digital pour votre agence — vous avez reçu un email il y a quelques jours.

HelloVecard, c'est la carte de visite NFC digitale pour les professionnels de l'immobilier. En quelques secondes, vos clients scannent votre carte et accèdent à toutes vos coordonnées, votre site, vos avis Google...

Nous travaillons déjà avec des centaines d'agences en Belgique.

Est-ce que vous avez eu l'occasion de consulter le profil que nous avons créé pour vous ?"""

        script_es = """Buenos días/tardes, soy [Nombre] de HelloVecard Belgium.

Le llamo porque hemos creado un perfil digital para su agencia — recibió un email hace unos días.

HelloVecard es la tarjeta de visita NFC digital para profesionales inmobiliarios. En segundos, sus clientes escanean su tarjeta y acceden a todos sus datos de contacto, su web, sus reseñas Google...

Ya trabajamos con cientos de agencias en Bélgica.

¿Ha tenido la oportunidad de consultar el perfil que creamos para usted?"""

        config_defaults = [
            ('fiches_par_jour', '30'),
            ('smtp_host', 'smtp.ionos.fr'),
            ('smtp_port', '465'),
            ('smtp_ssl', 'true'),
            ('smtp_user', 'john.nollet@hellostar.be'),
            ('smtp_password', ''),
            ('smtp_from', 'john.nollet@hellostar.be'),
            ('smtp_from_name', 'HelloVecard'),
            ('script_call1_fr', script_fr),
            ('script_call1_es', script_es),
        ]
        conn.executemany(
            "INSERT OR IGNORE INTO configuration (cle, valeur) VALUES (?,?)",
            config_defaults
        )

        # Create default admin if not exists
        from passlib.context import CryptContext
        pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")
        hashed = pwd_ctx.hash("admin123")
        conn.execute("""
            INSERT OR IGNORE INTO agents (nom, prenom, email, mot_de_passe, role, langue)
            VALUES ('John', 'Admin', 'admin@toktow.net', ?, 'admin', 'fr')
        """, (hashed,))


PACKS = {
    "Chef + 2 agents":  {"prix": 120, "profils": 3,  "per_card": False},
    "Chef + 3 agents":  {"prix": 144, "profils": 4,  "per_card": False},
    "Chef + 4 agents":  {"prix": 184, "profils": 5,  "per_card": False},
    "Chef + 5 agents":  {"prix": 225, "profils": 6,  "per_card": False},
    "Carte Black-Gold": {"prix": 0,   "profils": 1,  "per_card": False},
    "Pack Business":    {"prix_unitaire": 42, "min_cartes": 7,  "per_card": True},
    "Pack Business+":   {"prix_unitaire": 40, "min_cartes": 11, "per_card": True},
}

CODES_PROMO = [
    {"code": None,       "remise": 0,  "description": "Aucun"},
    {"code": "UBMCZCJD", "remise": 5,  "description": "3 cartes"},
    {"code": "B899S3N3", "remise": 10, "description": "4 profils"},
    {"code": "DWND5XWM", "remise": 15, "description": "5 profils"},
    {"code": "GQ7PEBM8", "remise": 18, "description": "3 cartes à 15€"},
    {"code": "PW23JV8F", "remise": 20, "description": "6 profils"},
    {"code": "XFGARSDU", "remise": 24, "description": "4 cartes à 6€"},
    {"code": "EDY2VVYW", "remise": 30, "description": "5 cartes à 6€"},
    {"code": "3HDHJR9Z", "remise": 36, "description": "6 cartes à 6€"},
    {"code": "Z4TXHDKN", "remise": 45, "description": "3 cartes à 15€"},
    {"code": "XGZPWAHJ", "remise": 60, "description": "4 cartes à 15€"},
    {"code": "94ATCYHM", "remise": 75, "description": "5 cartes à 15€"},
    {"code": "ANRAW3WR", "remise": 90, "description": "6 cartes à 15€"},
]


def smtp_password() -> str:
    """Mot de passe SMTP : lu dans l environnement (.env), jamais dans la base."""
    return os.environ.get("SMTP_PASSWORD", "")
