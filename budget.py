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


def get_current_month_split(
    conn: sqlite3.Connection,
    month: Optional[str] = None,
) -> tuple[dict[str, float], float]:
    """
    Return (split, pending_amount) for the given month (YYYY-MM, defaults to current).

    split = {'Needs': X, 'Wants': Y, 'Savings-Debt': Z} — confirmed transactions only.
    pending_amount = total VND spend still awaiting bucket confirmation.
    """
    if month is None:
        import datetime
        month = datetime.date.today().strftime("%Y-%m")

    # Confirmed transactions — exclude refunds for Needs/Wants but keep all for Savings-Debt
    rows = conn.execute(
        """
        SELECT budget_bucket, SUM(amount) AS total
        FROM transactions
        WHERE strftime('%Y-%m', occurred_at) = ?
          AND budget_bucket NOT IN ('Pending', 'Needs Review')
          AND currency = 'VND'
          AND (is_refund = 0 OR budget_bucket = 'Savings-Debt')
        GROUP BY budget_bucket
        """,
        (month,),
    ).fetchall()
    result: dict[str, float] = {"Needs": 0.0, "Wants": 0.0, "Savings-Debt": 0.0}
    for row in rows:
        if row["budget_bucket"] in result:
            result[row["budget_bucket"]] = float(row["total"])

    # Unconfirmed spend — reported separately so the dashboard can flag it
    pending_row = conn.execute(
        """
        SELECT COALESCE(SUM(t.amount), 0) AS total
        FROM transactions t
        WHERE strftime('%Y-%m', t.occurred_at) = ?
          AND t.is_refund = 0
          AND t.budget_bucket IN ('Pending', 'Needs Review')
          AND t.currency = 'VND'
        """,
        (month,),
    ).fetchone()
    pending_amount = float(pending_row["total"]) if pending_row else 0.0

    return result, pending_amount


def compute_compliance(split: dict[str, float], pending_amount: float = 0.0) -> dict[str, dict]:
    """
    Given confirmed spend per bucket and unconfirmed pending amount, compute:
    - actual % of confirmed-only total
    - target %
    - delta vs target
    - whether the number is reliable (pending_amount == 0)
    """
    total = sum(split.values()) or 1.0
    return {
        bucket: {
            "actual_pct": split.get(bucket, 0.0) / total,
            "target_pct": TARGETS[bucket],
            "delta_pct": (split.get(bucket, 0.0) / total) - TARGETS[bucket],
            "amount": split.get(bucket, 0.0),
            "pending_amount": pending_amount,  # same value on every bucket — caller decides how to show it
        }
        for bucket in TARGETS
    }


def get_top_merchants(
    conn: sqlite3.Connection,
    limit: int = 10,
    month: Optional[str] = None,
) -> pd.DataFrame:
    """Return top N merchants by total VND spend for the given month (defaults to current)."""
    if month is None:
        import datetime
        month = datetime.date.today().strftime("%Y-%m")
    df = pd.read_sql_query(
        """
        SELECT
            COALESCE(merchant_clean, merchant_raw) AS merchant,
            budget_bucket,
            SUM(amount)  AS total_amount,
            COUNT(*)     AS tx_count
        FROM transactions
        WHERE strftime('%Y-%m', occurred_at) = :month
          AND is_refund = 0
          AND currency = 'VND'
        GROUP BY COALESCE(merchant_clean, merchant_raw)
        ORDER BY total_amount DESC
        LIMIT :limit
        """,
        conn,
        params={"month": month, "limit": limit},
    )
    return df


def get_pending_count(conn: sqlite3.Connection) -> int:
    """Return count of transactions still awaiting bucket confirmation."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM pending_categorizations WHERE status = 'pending'"
    ).fetchone()
    return int(row["n"]) if row else 0
