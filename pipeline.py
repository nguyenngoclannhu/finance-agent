import argparse
import hashlib
import imaplib
import email
import os
import re
import sqlite3
from datetime import datetime, timedelta
from email.header import decode_header
from typing import Any, Optional, TypedDict

from bs4 import BeautifulSoup
from dotenv import load_dotenv
from langchain_core.prompts import ChatPromptTemplate
from langchain_ollama import ChatOllama
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from db import get_conn

from email.header import decode_header, make_header

load_dotenv()

CATEGORIES = [
    "Food & Drink",
    "Groceries",
    "Shopping",
    "Transport",
    "Utilities",
    "Subscriptions",
    "Entertainment",
    "Health",
    "Travel",
    "Other",
]

# ---------------------------------------------------------------------------
# 1. Regex Parsers (VIB + MB)
# ---------------------------------------------------------------------------

VIB_PATTERNS = {
    "card_last4": re.compile(r"Số thẻ:\s*[\d\*]+(\d{4})"),
    "amount_currency": re.compile(r"Giá trị:\s*([\d,\.]+)\s*([A-Z]{3})"),
    "timestamp": re.compile(r"Vào lúc:\s*(\d{2}:\d{2}\s+\d{2}/\d{2}/\d{4})"),
    "merchant_raw": re.compile(r"Tại\s+(.+)"),
}

MB_PATTERNS = {
    "card_last4": re.compile(r"Thông tin thẻ\s+[\d\.]+(\d{4})"),
    "remaining_limit": re.compile(r"Hạn mức tín dụng còn lại\s+([\d,\.]+)\s*([A-Z]{3})"),
    "amount_currency": re.compile(r"Giao dịch gần nhất\s+([+-]?[\d,\.]+)\s*([A-Z]{3})"),
    "timestamp": re.compile(r"Ngày, giờ giao dịch\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})"),
    "content": re.compile(r"Nội dung\s+(.+)"),
}


def _parse_number(raw: str) -> float:
    cleaned = raw.strip().replace(" ", "")
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        if len(parts[-1]) == 3:
            cleaned = cleaned.replace(",", "")
        else:
            cleaned = cleaned.replace(",", ".")
    return float(cleaned)


def parse_vib_email(body: str) -> Optional[dict[str, Any]]:
    amt = VIB_PATTERNS["amount_currency"].search(body)
    ts = VIB_PATTERNS["timestamp"].search(body)
    merch = VIB_PATTERNS["merchant_raw"].search(body)
    if not (amt and ts and merch):
        return None

    card = VIB_PATTERNS["card_last4"].search(body)
    dt = datetime.strptime(ts.group(1).strip(), "%H:%M %d/%m/%Y")

    return {
        "bank": "VIB",
        "card_last4": card.group(1) if card else None,
        "amount": abs(_parse_number(amt.group(1))),
        "is_refund": 0,
        "currency": amt.group(2),
        "remaining_limit": None,
        "occurred_at": dt.isoformat(),
        "merchant_raw": merch.group(1).strip(),
    }


def parse_mb_email(body: str) -> Optional[dict[str, Any]]:
    amt = MB_PATTERNS["amount_currency"].search(body)
    ts = MB_PATTERNS["timestamp"].search(body)
    content = MB_PATTERNS["content"].search(body)
    if not (amt and ts and content):
        return None

    card = MB_PATTERNS["card_last4"].search(body)
    limit = MB_PATTERNS["remaining_limit"].search(body)
    raw_amt = _parse_number(amt.group(1))
    dt = datetime.strptime(ts.group(1).strip(), "%Y-%m-%d %H:%M:%S")

    merchant_raw = re.sub(
        r"^Giao dịch chi tiêu tại\s+", "", content.group(1).strip(), flags=re.IGNORECASE
    )

    return {
        "bank": "MB",
        "card_last4": card.group(1) if card else None,
        "amount": abs(raw_amt),
        "is_refund": 1 if raw_amt > 0 else 0,
        "currency": amt.group(2),
        "remaining_limit": _parse_number(limit.group(1)) if limit else None,
        "occurred_at": dt.isoformat(),
        "merchant_raw": merchant_raw,
    }


def parse_transaction_email(subject: str, body: str) -> Optional[dict[str, Any]]:
    if "VIB Cash Back" in subject or "Ngân hàng Quốc Tế (VIB)" in body:
        return parse_vib_email(body)
    if "Ngân hàng TMCP Quân đội (MB)" in body:
        return parse_mb_email(body)
    return None


def make_dedup_key(tx: dict[str, Any]) -> str:
    payload = "|".join([
        str(tx.get("bank") or ""),
        str(tx.get("card_last4") or ""),
        str(tx.get("occurred_at") or ""),
        f"{float(tx['amount']):.2f}",
        str(tx.get("merchant_raw") or "").strip().upper(),
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 2. HITL Memory & LLM Categorizer
# ---------------------------------------------------------------------------

class CategorizationResult(BaseModel):
    merchant_clean: str = Field(description="Clean merchant brand name without legal prefixes")
    location_hint: Optional[str] = Field(default=None, description="Branch or area if present")
    category: str = Field(description=f"One of: {', '.join(CATEGORIES)}")
    confidence: float = Field(ge=0.0, le=1.0)


def build_categorizer_chain():
    model_name = os.getenv("OLLAMA_MODEL", "qwen2.5:7b-instruct")
    llm = ChatOllama(model=model_name, temperature=0)
    structured = llm.with_structured_output(CategorizationResult)
    prompt = ChatPromptTemplate.from_messages([
        (
            "system",
            "Normalize Vietnamese bank POS merchant names (strip HO KINH DOANH, CONG TY TNHH, CTY CP) "
            "and assign a category from: {categories}. Return confidence between 0.0 and 1.0.",
        ),
        (
            "human",
            "Bank: {bank}\nRaw merchant: {merchant_raw}\nAmount: {amount} {currency}",
        ),
    ])
    return prompt | structured


def teach_merchant(
    conn: sqlite3.Connection,
    merchant_raw: str,
    category: str,
    merchant_clean: Optional[str] = None,
    location_hint: Optional[str] = None,
) -> None:
    raw_key = merchant_raw.strip().upper()
    clean_name = merchant_clean or raw_key.title()
    conn.execute(
        """
        INSERT INTO merchant_cache (merchant_raw, merchant_clean, location_hint, category, source)
        VALUES (?, ?, ?, ?, 'user')
        ON CONFLICT(merchant_raw) DO UPDATE SET
            merchant_clean = excluded.merchant_clean,
            location_hint  = COALESCE(excluded.location_hint, merchant_cache.location_hint),
            category       = excluded.category,
            source         = 'user',
            updated_at     = CURRENT_TIMESTAMP
        """,
        (raw_key, clean_name, location_hint, category),
    )
    conn.execute(
        """
        UPDATE transactions
        SET category = ?, merchant_clean = ?, category_source = 'user'
        WHERE UPPER(merchant_raw) = ?
        """,
        (category, clean_name, raw_key),
    )
    conn.execute(
        "UPDATE pending_categorizations SET status = 'resolved' WHERE merchant_raw = ?",
        (raw_key,),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# 3. IMAP Ingest Helpers
# ---------------------------------------------------------------------------

def _decode_mime(value: Optional[str]) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except LookupError:
        parts = decode_header(value)
        out = []
        for chunk, enc in parts:
            if isinstance(chunk, bytes):
                if not enc or enc.lower() in ("unknown-8bit", "x-unknown", "default"):
                    out.append(chunk.decode("utf-8", errors="replace"))
                else:
                    try:
                        out.append(chunki.decode(enc, errors="replace"))
                    except LookupError:
                        out.append(chunk.decode("latin-1", errors="replace"))
        else:
            out.append(chunk)
    return "".join(out)


def _extract_body(msg: email.message.Message) -> str:
    plain, html = "", ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp:
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
            if ctype == "text/plain":
                plain += text + "\n"
            elif ctype == "text/html":
                html += text + "\n"
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            text = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
            if msg.get_content_type() == "text/html":
                html = text
            else:
                plain = text

    if plain.strip():
        return plain
    return BeautifulSoup(html, "html.parser").get_text("\n")


def fetch_imap_emails(conn: sqlite3.Connection, lookback_days: int = 7) -> list[dict[str, str]]:
    host = os.getenv("IMAP_HOST", "imap.gmail.com")
    user = os.getenv("IMAP_USER")
    password = os.getenv("IMAP_PASSWORD")
    if not (user and password):
        raise RuntimeError("Set IMAP_USER and IMAP_PASSWORD in .env (or pass --dry-run-samples).")

    row = conn.execute("SELECT value FROM sync_state WHERE key = 'last_since_date'").fetchone()
    if row:
        since_str = row["value"]
    else:
        since_str = (datetime.now() - timedelta(days=lookback_days)).strftime("%d-%b-%Y")

    messages: list[dict[str, str]] = []
    mail = imaplib.IMAP4_SSL(host)
    try:
        mail.login(user, password)
        mail.select("INBOX")
        status, data = mail.search(None, "SINCE", since_str)
        if status != "OK":
            return messages
        uids = data[0].split()
        for uid in uids:
            res, msg_data = mail.fetch(uid, "(RFC822)")
            if res != "OK":
                continue
            raw_email = msg_data[0][1]
            msg = email.message_from_bytes(raw_email)
            subject = _decode_mime(msg.get("Subject"))
            body = _extract_body(msg)
            if "VIB" in subject or "VIB" in body or "MB" in subject or "MB" in body:
                messages.append({"subject": subject, "body": body})
    finally:
        try:
            mail.logout()
        except Exception:
            pass

    new_since = (datetime.now() - timedelta(days=1)).strftime("%d-%b-%Y")
    conn.execute(
        """
        INSERT INTO sync_state (key, value) VALUES ('last_since_date', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (new_since,),
    )
    conn.commit()
    return messages


# ---------------------------------------------------------------------------
# 4. LangGraph Pipeline
# ---------------------------------------------------------------------------

class PipelineState(TypedDict):
    conn: Any
    threshold: float
    raw_emails: list[dict[str, str]]
    parsed_txs: list[dict[str, Any]]
    inserted: int
    skipped_dupes: int
    queued_reviews: int


def node_parse_and_dedup(state: PipelineState) -> dict[str, Any]:
    conn: sqlite3.Connection = state["conn"]
    parsed_txs: list[dict[str, Any]] = []
    skipped = 0

    for item in state["raw_emails"]:
        tx = parse_transaction_email(item.get("subject", ""), item.get("body", ""))
        if not tx:
            continue
        dedup_key = make_dedup_key(tx)
        exists = conn.execute(
            "SELECT 1 FROM transactions WHERE dedup_key = ?", (dedup_key,)
        ).fetchone()
        if exists:
            skipped += 1
            continue
        tx["dedup_key"] = dedup_key
        parsed_txs.append(tx)

    return {"parsed_txs": parsed_txs, "skipped_dupes": skipped}


def node_categorize_and_store(state: PipelineState) -> dict[str, Any]:
    conn: sqlite3.Connection = state["conn"]
    threshold = state["threshold"]
    chain = None
    inserted = 0
    queued = 0

    for tx in state["parsed_txs"]:
        raw_key = tx["merchant_raw"].strip().upper()

        cached = conn.execute(
            "SELECT merchant_clean, location_hint, category, source FROM merchant_cache WHERE merchant_raw = ?",
            (raw_key,),
        ).fetchone()

        if cached:
            merchant_clean = cached["merchant_clean"]
            location_hint = cached["location_hint"]
            category = cached["category"]
            category_source = f"cache_{cached['source']}"
        else:
            if chain is None:
                chain = build_categorizer_chain()
            pred: CategorizationResult = chain.invoke({
                "categories": ", ".join(CATEGORIES),
                "bank": tx["bank"],
                "merchant_raw": raw_key,
                "amount": tx["amount"],
                "currency": tx["currency"],
            })
            merchant_clean = pred.merchant_clean
            location_hint = pred.location_hint
            needs_review = (
                pred.category not in CATEGORIES
                or pred.category == "Other"
                or pred.confidence < threshold
            )
            if needs_review:
                category = "Needs Review"
                category_source = "pending"
                queued += 1
                conn.execute(
                    """
                    INSERT OR IGNORE INTO pending_categorizations
                        (tx_dedup_key, bank, amount, currency, occurred_at, merchant_raw, suggested_cat, confidence)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tx["dedup_key"],
                        tx["bank"],
                        tx["amount"],
                        tx["currency"],
                        tx["occurred_at"],
                        raw_key,
                        pred.category,
                        pred.confidence,
                    ),
                )
            else:
                category = pred.category
                category_source = "llm"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO merchant_cache
                        (merchant_raw, merchant_clean, location_hint, category, source)
                    VALUES (?, ?, ?, ?, 'llm')
                    """,
                    (raw_key, merchant_clean, location_hint, category),
                )

        conn.execute(
            """
            INSERT INTO transactions (
                dedup_key, bank, card_last4, occurred_at, amount, is_refund,
                currency, remaining_limit, merchant_raw, merchant_clean,
                location_hint, category, category_source
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tx["dedup_key"],
                tx["bank"],
                tx["card_last4"],
                tx["occurred_at"],
                tx["amount"],
                tx["is_refund"],
                tx["currency"],
                tx["remaining_limit"],
                raw_key,
                merchant_clean,
                location_hint,
                category,
                category_source,
            ),
        )
        inserted += 1

    conn.commit()
    return {"inserted": inserted, "queued_reviews": queued}


def build_graph():
    graph = StateGraph(PipelineState)
    graph.add_node("parse_and_dedup", node_parse_and_dedup)
    graph.add_node("categorize_and_store", node_categorize_and_store)
    graph.add_edge(START, "parse_and_dedup")
    graph.add_edge("parse_and_dedup", "categorize_and_store")
    graph.add_edge("categorize_and_store", END)
    return graph.compile()


SAMPLE_EMAILS = [
    {
        "subject": "Thông báo giao dịch Thẻ tín dụng VIB Cash Back",
        "body": (
            "Số thẻ: 5138***2171\n"
            "Chủ thẻ: NGUYEN NGOC LAN NHU\n"
            "Giao dịch: Thanh toán dịch vụ - hàng hóa\n"
            "Giá trị: 203,000 VND\n"
            "Vào lúc: 18:15 21/12/2026\n"
            "Tại PHE LA GOLDVIEW BEN VD"
        ),
    },
    {
        "subject": "Thông báo giao dịch thẻ MB",
        "body": (
            "Ngân hàng TMCP Quân đội (MB) xin thông báo\n"
            "Thông tin thẻ\t356418....7510\n"
            "Hạn mức tín dụng còn lại\t4,204,549 VND\n"
            "Giao dịch gần nhất\t-2,572,000 VND\n"
            "Ngày, giờ giao dịch\t2026-12-19 10:50:16\n"
            "Nội dung\tGiao dịch chi tiêu tại HO KINH DOANH TAI-PO"
        ),
    },
]


def main() -> None:
    parser = argparse.ArgumentParser(description="Run finance email ingestion pipeline.")
    parser.add_argument("--dry-run-samples", action="store_true", help="Use built-in VIB & MB samples.")
    parser.add_argument("--lookback-days", type=int, default=7)
    args = parser.parse_args()

    conn = get_conn()
    try:
        raw_emails = SAMPLE_EMAILS if args.dry_run_samples else fetch_imap_emails(conn, args.lookback_days)
        threshold = float(os.getenv("CONFIDENCE_THRESHOLD", "0.75"))

        app = build_graph()
        result = app.invoke({
            "conn": conn,
            "threshold": threshold,
            "raw_emails": raw_emails,
            "parsed_txs": [],
            "inserted": 0,
            "skipped_dupes": 0,
            "queued_reviews": 0,
        })
        print(
            f"Done. fetched={len(raw_emails)} inserted={result['inserted']} "
            f"skipped_dupes={result['skipped_dupes']} queued_reviews={result['queued_reviews']}"
        )
    finally:
        conn.close()


if __name__ == "__main__":
    main()
