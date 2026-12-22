import sqlite3, os

def get_conn(db_path: str = None) -> sqlite3.Connection:
    path = db_path or os.getenv("DB_PATH", "./data/finance.db")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS transactions (
            dedup_key       TEXT PRIMARY KEY,
            bank            TEXT NOT NULL,
            card_last4      TEXT,
            occurred_at     TEXT NOT NULL,
            amount          REAL NOT NULL,
            is_refund       INTEGER NOT NULL DEFAULT 0,
            currency        TEXT NOT NULL DEFAULT 'VND',
            remaining_limit REAL,
            merchant_raw    TEXT NOT NULL,
            merchant_clean  TEXT,
            location_hint   TEXT,
            category        TEXT NOT NULL DEFAULT 'Needs Review',
            category_source TEXT NOT NULL DEFAULT 'pending',
            created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS merchant_cache (
            merchant_raw   TEXT PRIMARY KEY,
            merchant_clean TEXT NOT NULL,
            location_hint  TEXT,
            category       TEXT NOT NULL,
            source         TEXT NOT NULL DEFAULT 'user',
            updated_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS pending_categorizations (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            tx_dedup_key  TEXT UNIQUE NOT NULL,
            bank          TEXT NOT NULL,
            amount        REAL NOT NULL,
            currency      TEXT NOT NULL,
            occurred_at   TEXT NOT NULL,
            merchant_raw  TEXT NOT NULL,
            suggested_cat TEXT,
            confidence    REAL,
            status        TEXT NOT NULL DEFAULT 'pending'
        );

        CREATE TABLE IF NOT EXISTS sync_state (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
    """)
    conn.commit()
    return conn
