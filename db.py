import sqlite3
import os


def get_conn(db_path: str = None) -> sqlite3.Connection:
    path = db_path or os.getenv("DB_PATH", "./data/finance.db")
    os.makedirs(os.path.dirname(path) if os.path.dirname(path) else ".", exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row

    # WAL mode for safe concurrent access (pipeline + telegram bot + dashboard)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")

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
            budget_bucket   TEXT NOT NULL DEFAULT 'Pending',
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
            status        TEXT NOT NULL DEFAULT 'pending',
            created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS sync_state (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS budget_bucket_map (
            sub_category  TEXT PRIMARY KEY,
            budget_bucket TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS monthly_summary (
            month         TEXT NOT NULL,
            budget_bucket TEXT NOT NULL,
            currency      TEXT NOT NULL DEFAULT 'VND',
            total_amount  REAL NOT NULL DEFAULT 0,
            tx_count      INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (month, budget_bucket, currency)
        );

        CREATE TABLE IF NOT EXISTS telegram_sent (
            pending_id  INTEGER PRIMARY KEY,
            sent_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            message_id  INTEGER,
            chat_id     TEXT
        );
    """)

    # Idempotent column migrations for existing DBs
    for sql in [
        "ALTER TABLE transactions ADD COLUMN budget_bucket TEXT NOT NULL DEFAULT 'Pending'",
        "ALTER TABLE pending_categorizations ADD COLUMN created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP",
        "ALTER TABLE telegram_sent ADD COLUMN chat_id TEXT",
    ]:
        try:
            conn.execute(sql)
        except sqlite3.OperationalError:
            pass  # column already exists

    conn.commit()
    return conn
