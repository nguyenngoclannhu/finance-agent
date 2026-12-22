"""
50/30/20 budget engine.

Owns the sub-category → budget-bucket mapping, monthly summary refresh,
and all aggregation queries used by both pipeline.py and app.py.
"""

import sqlite3
from typing import Optional

import pandas as pd

BUCKET_MAP: dict[str, str] = {
    "Food & Drink": "Needs",
    "Groceries": "Needs",
    "Transport": "Needs",
    "Utilities": "Needs",
    "Health": "Needs",
    "Shopping": "Wants",
    "Entertainment": "Wants",
    "Subscriptions": "Wants",
    "Travel": "Wants",
    "Other": "Wants",
    "Savings": "Savings-Debt",
    "Debt Payment": "Savings-Debt",
    "Needs Review": "Pending",
}

TARGETS = {"Needs": 0.50, "Wants": 0.30, "Savings-Debt": 0.20}


def get_bucket(sub_category: str) -> str:
    """Return budget bucket for a sub_category; defaults to 'Wants' if unknown."""
    return BUCKET_MAP.get(sub_category, "Wants")


def seed_bucket_map(conn: sqlite3.Connection) -> None:
    """Idempotently seed budget_bucket_map table from BUCKET_MAP."""
    conn.executemany(
        """
        INSERT INTO budget_bucket_map (sub_category, budget_bucket) VALUES (?, ?)
        ON CONFLICT(sub_category) DO UPDATE SET budget_bucket = excluded.budget_bucket
        """,
        [(cat, bucket) for cat, bucket in BUCKET_MAP.items() if bucket != "Pending"],
    )
    conn.commit()


def refresh_monthly_summary(conn: sqlite3.Connection, month: Optional[str] = None) -> None:
    """
    Recompute monthly_summary rows for the given month (YYYY-MM).
    Defaults to the current calendar month. Replaces existing rows atomically.
    """
    if month is None:
        import datetime
        month = datetime.date.today().strftime("%Y-%m")

    conn.execute(
        "DELETE FROM monthly_summary WHERE month = ?",
        (month,),
    )
    conn.execute(
        """
        INSERT INTO monthly_summary (month, budget_bucket, currency, total_amount, tx_count)
        SELECT
            strftime('%Y-%m', occurred_at) AS month,
            budget_bucket,
            currency,
            SUM(amount)   AS total_amount,
            COUNT(*)      AS tx_count
        FROM transactions
        WHERE strftime('%Y-%m', occurred_at) = ?
          AND is_refund = 0
          AND budget_bucket NOT IN ('Pending', 'Needs Review')
        GROUP BY strftime('%Y-%m', occurred_at), budget_bucket, currency
        """,
        (month,),
    )
    conn.commit()


def get_monthly_buckets(conn: sqlite3.Connection, months: int = 6) -> pd.DataFrame:
    """Return monthly_summary for the last N months as a DataFrame (VND only)."""
    df = pd.read_sql_query(
        """
        SELECT month, budget_bucket, total_amount, tx_count
        FROM monthly_summary
        WHERE month >= strftime('%Y-%m', date('now', :offset))
          AND currency = 'VND'
        ORDER BY month ASC, budget_bucket ASC
        """,
        conn,
        params={"offset": f"-{months - 1} months"},
    )
    return df


def get_current_month_split(conn: sqlite3.Connection) -> dict[str, float]:
    """
    Return {'Needs': X, 'Wants': Y, 'Savings-Debt': Z} totals for current month (VND).
    Missing buckets are returned as 0.0.
    """
    rows = conn.execute(
        """
        SELECT budget_bucket, SUM(amount) AS total
        FROM transactions
        WHERE strftime('%Y-%m', occurred_at) = strftime('%Y-%m', 'now')
          AND is_refund = 0
          AND budget_bucket NOT IN ('Pending', 'Needs Review')
          AND currency = 'VND'
        GROUP BY budget_bucket
        """
    ).fetchall()
    result: dict[str, float] = {"Needs": 0.0, "Wants": 0.0, "Savings-Debt": 0.0}
    for row in rows:
        if row["budget_bucket"] in result:
            result[row["budget_bucket"]] = float(row["total"])
    return result


def compute_compliance(split: dict[str, float]) -> dict[str, dict]:
    """
    Given current month's spend per bucket, compute actual %, target %, and delta.
    Returns a dict keyed by bucket name.
    """
    total = sum(split.values()) or 1.0
    return {
        bucket: {
            "actual_pct": split.get(bucket, 0.0) / total,
            "target_pct": TARGETS[bucket],
            "delta_pct": (split.get(bucket, 0.0) / total) - TARGETS[bucket],
            "amount": split.get(bucket, 0.0),
        }
        for bucket in TARGETS
    }


def get_top_merchants(conn: sqlite3.Connection, limit: int = 10) -> pd.DataFrame:
    """Return top N merchants by total VND spend this month."""
    df = pd.read_sql_query(
        """
        SELECT
            COALESCE(merchant_clean, merchant_raw) AS merchant,
            budget_bucket,
            SUM(amount)  AS total_amount,
            COUNT(*)     AS tx_count
        FROM transactions
        WHERE strftime('%Y-%m', occurred_at) = strftime('%Y-%m', 'now')
          AND is_refund = 0
          AND currency = 'VND'
        GROUP BY COALESCE(merchant_clean, merchant_raw)
        ORDER BY total_amount DESC
        LIMIT :limit
        """,
        conn,
        params={"limit": limit},
    )
    return df


def get_pending_count(conn: sqlite3.Connection) -> int:
    """Return count of transactions still awaiting bucket confirmation."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM pending_categorizations WHERE status = 'pending'"
    ).fetchone()
    return int(row["n"]) if row else 0
