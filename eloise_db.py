import sqlite3
import os
from contextlib import contextmanager

ELOISE_DB_PATH = "/var/www/toktow/eloise.db"

@contextmanager
def get_eloise_db():
    conn = sqlite3.connect(ELOISE_DB_PATH, check_same_thread=False, timeout=15)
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

def init_eloise_db():
    with get_eloise_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS commerces_eloise (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                telephone       TEXT    NOT NULL UNIQUE,
                nom             TEXT    NOT NULL,
                email           TEXT    NOT NULL,
                hellopass_url TEXT,
                message_path    TEXT,
                pin             TEXT    NOT NULL,
                actif           INTEGER NOT NULL DEFAULT 1,
                created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS appels_eloise (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                commerce_id     INTEGER REFERENCES commerces_eloise(id),
                tel_client      TEXT,
                action          TEXT,
                transcription   TEXT,
                audio_path      TEXT,
                created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS demo_profils (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                nom             TEXT NOT NULL,
                hellopass_url TEXT,
                created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS push_tokens_ios (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                commerce_id     INTEGER NOT NULL REFERENCES commerces_eloise(id),
                device_token    TEXT    NOT NULL UNIQUE,
                created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_push_tokens_ios_commerce ON push_tokens_ios(commerce_id);

            -- Pool de numéros Vonage achetés d'avance mais pas encore attribués à un
            -- commerçant — voir memory project_eloise_vonage_integration pour le contexte
            -- (stock Vonage BE quasi épuisé, achat via procédure KYC manuelle avec le
            -- support Vonage, pas d'API self-service). Rempli à la main par le user
            -- (INSERT direct) au fur et à mesure des numéros obtenus.
            CREATE TABLE IF NOT EXISTS numeros_disponibles (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                numero              TEXT    NOT NULL UNIQUE,
                statut              TEXT    NOT NULL DEFAULT 'libre',
                assigned_commerce_id INTEGER REFERENCES commerces_eloise(id),
                assigned_at         DATETIME
            );
        """)
