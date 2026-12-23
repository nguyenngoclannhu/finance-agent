import argparse
import hashlib
import imaplib
import email
import os
import re
import sqlite3
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from typing import Any, Optional, TypedDict

from bs4 import BeautifulSoup
from dotenv import load_dotenv
from langchain_core.prompts import ChatPromptTemplate
from langchain_ollama import ChatOllama
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from db import get_conn
from budget import get_bucket, seed_bucket_map, refresh_monthly_summary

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
    "Savings",
    "Debt Payment",
    "Other",
]

# ---------------------------------------------------------------------------
# 1. Bank Email Parser Registry
# ---------------------------------------------------------------------------
#
# HOW TO ADD A NEW BANK
# =====================
# 1. Define a *_PATTERNS dict with compiled regexes for that email format.
#    Keys you must have: "timestamp", "amount"  (required by parse_transaction_email)
#    Optional keys:      "card_last4", "content", "beneficiary", "tx_type",
#                        "ref_no", "remaining_limit"  — add any others freely.
#
# 2. Write a parse_<bank>_email(body) → Optional[dict] function that returns
#    the standard transaction dict (see _TX_FIELDS below) or None on no-match.
#
# 3. Add a detector entry to _BANK_DETECTORS (order = dispatch priority):
#       ("BANK_CODE", [subject_kw, ...], [body_kw, ...], parse_fn)
#    Keywords are plain strings matched case-sensitively against subject/body.
#    Use uppercase for subject/body keywords fed through .upper() in the IMAP
#    header filter, or exact Vietnamese strings for body-level matching.
#
# 4. Done — the IMAP header filter, body keep-filter, fast-path classifier,
#    and dispatch router all read from _BANK_DETECTORS automatically.
#
# _TX_FIELDS — the standard keys every parser must return:
#   bank          str   e.g. "VIB", "MB", "TCB"
#   card_last4    str|None
#   amount        float  always positive
#   is_refund     int    1 if credit/refund, 0 otherwise
#   currency      str   e.g. "VND", "USD"
#   remaining_limit  float|None
#   occurred_at   str   ISO-8601, e.g. "2026-12-22T19:42:19"
#   merchant_raw  str   raw POS name or beneficiary name

# ── VIB (Ngân hàng Quốc Tế) — card spend alerts ─────────────────────────────
# Sender: notify@vib.com.vn
# Subject contains "VIB Cash Back" / body contains "Ngân hàng Quốc Tế (VIB)"
# Format: plain-text; fields separated by newlines.

_VIB_PATTERNS = {
    "card_last4":      re.compile(r"Số thẻ:\s*[\d\*]+(\d{4})"),
    "amount_currency": re.compile(r"Giá trị:\s*([\d,\.]+)\s*([A-Z]{3})"),
    "timestamp":       re.compile(r"Vào lúc:\s*(\d{2}:\d{2}\s+\d{2}/\d{2}/\d{4})"),
    "merchant_raw":    re.compile(r"Tại\s+(.+)"),
}


def _parse_vib_email(body: str) -> Optional[dict[str, Any]]:
    amt  = _VIB_PATTERNS["amount_currency"].search(body)
    ts   = _VIB_PATTERNS["timestamp"].search(body)
    merch = _VIB_PATTERNS["merchant_raw"].search(body)
    if not (amt and ts and merch):
        return None
    card = _VIB_PATTERNS["card_last4"].search(body)
    dt   = datetime.strptime(ts.group(1).strip(), "%H:%M %d/%m/%Y")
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


# ── VIB eBanking — transfer confirmations ────────────────────────────────────
# Sender: info@myvib.vib.com.vn
# Subject: "Chuyển tiền nhanh đến tài khoản ngân hàng nội địa thành công"
#          (or similar "Chuyển tiền" variants)
# Format: HTML-only table; BeautifulSoup extracts label/value on separate lines.
# Key differences from VIB card email:
#   - Amount uses ₫ symbol: "300,000 ₫"  (not "VND")
#   - Timestamp label: "Ngày giao dịch"  (not "Vào lúc:")
#   - Timestamp format: "10:27 23/12/2026"  (same HH:MM DD/MM/YYYY)
#   - Beneficiary in "Đến tài khoản": "PSG2635311000000016 - PHAN THI KIM NGAN"
#   - Transfer note in "Diễn giải"

_VIB_TRANSFER_PATTERNS = {
    # "Ngày giao dịch\n\n10:27 23/12/2026"  (HTML) or plain with \t
    "timestamp": re.compile(
        r"Ng[aà]y\s*\r?\n?\s*giao\s*\r?\n?\s*d[ịi]ch\s+(\d{2}:\d{2}\s+\d{2}/\d{2}/\d{4})"
    ),
    # "Số tiền\n\n300,000 ₫"  —  ₫ or VND
    "amount": re.compile(
        r"S[ốo]\s*\r?\n?\s*ti[ềe]n\s+([\d,\.]+)\s*[₫đd]"
    ),
    # "Đến tài khoản\n\nPSG2635311000000016 - PHAN THI KIM NGAN"
    "beneficiary": re.compile(
        r"[ĐD][ếe]n\s*\r?\n?\s*t[àa]i\s*\r?\n?\s*kho[aả]n\s+(.+)"
    ),
    # "Tại ngân hàng\n\nMoMo"
    "dest_bank": re.compile(
        r"T[aạ]i\s*\r?\n?\s*ng[aâ]n\s*\r?\n?\s*h[aà]ng\s+(.+)"
    ),
    # "Diễn giải\n\nNguyen Ngoc Lan Nhu transfers money..."
    "note": re.compile(r"Di[eễ]n\s*\r?\n?\s*gi[aả]i\s+(.+)"),
    # "Số hoá đơn\n\n6357VNIB0232JVDW"
    "ref_no": re.compile(r"S[ốo]\s*\r?\n?\s*ho[aá]\s*\r?\n?\s*[đd][ơờ]n\s+(\S+)"),
}


def _parse_vib_transfer_email(body: str) -> Optional[dict[str, Any]]:
    ts  = _VIB_TRANSFER_PATTERNS["timestamp"].search(body)
    amt = _VIB_TRANSFER_PATTERNS["amount"].search(body)
    if not (ts and amt):
        return None
    ben      = _VIB_TRANSFER_PATTERNS["beneficiary"].search(body)
    dest_bank = _VIB_TRANSFER_PATTERNS["dest_bank"].search(body)
    note     = _VIB_TRANSFER_PATTERNS["note"].search(body)
    ref      = _VIB_TRANSFER_PATTERNS["ref_no"].search(body)
    dt       = datetime.strptime(ts.group(1).strip(), "%H:%M %d/%m/%Y")
    # Beneficiary: strip leading account number "XXXXXXX - NAME" → keep NAME
    raw_ben = ben.group(1).strip() if ben else ""
    merchant_raw = re.sub(r"^\S+\s*-\s*", "", raw_ben).strip() or raw_ben
    # Append destination bank to merchant for context (e.g. "PHAN THI KIM NGAN (MoMo)")
    if dest_bank:
        dest = dest_bank.group(1).strip()
        if dest and dest not in merchant_raw:
            merchant_raw = f"{merchant_raw} ({dest})"
    return {
        "bank": "VIB",
        "card_last4": None,
        "amount": abs(_parse_number(amt.group(1))),
        "is_refund": 0,
        "currency": "VND",
        "remaining_limit": None,
        "occurred_at": dt.isoformat(),
        "merchant_raw": merchant_raw or (note.group(1).strip() if note else ""),
        "ref_no": ref.group(1) if ref else None,
    }


# ── MB Card (Ngân hàng Quân đội — card SMS alerts) ───────────────────────────
# Sender: mbbank@mbbank.com.vn
# Body contains "Ngân hàng TMCP Quân đội (MB)"
# Format: plain-text; tab-separated label/value pairs.

_MBCARD_PATTERNS = {
    "card_last4":      re.compile(r"Thông tin thẻ\s+[\d\.]+(\d{4})"),
    "remaining_limit": re.compile(r"Hạn mức tín dụng còn lại\s+([\d,\.]+)\s*([A-Z]{3})"),
    "amount_currency": re.compile(r"Giao dịch gần nhất\s+([+-]?[\d,\.]+)\s*([A-Z]{3})"),
    "timestamp":       re.compile(r"Ngày, giờ giao dịch\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})"),
    "content":         re.compile(r"Nội dung\s+(.+)"),
}


def _parse_mbcard_email(body: str) -> Optional[dict[str, Any]]:
    amt     = _MBCARD_PATTERNS["amount_currency"].search(body)
    ts      = _MBCARD_PATTERNS["timestamp"].search(body)
    content = _MBCARD_PATTERNS["content"].search(body)
    if not (amt and ts and content):
        return None
    card    = _MBCARD_PATTERNS["card_last4"].search(body)
    limit   = _MBCARD_PATTERNS["remaining_limit"].search(body)
    raw_amt = _parse_number(amt.group(1))
    dt      = datetime.strptime(ts.group(1).strip(), "%Y-%m-%d %H:%M:%S")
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


# ── MBe Banking (MB eBanking transfer confirmations) ─────────────────────────
# Sender: mbebanking@mbbank.com.vn
# Subject: "Thong bao giao dich thanh cong"
# Format: HTML-only; BeautifulSoup splits labels with \r\n + spaces, e.g.:
#   "Ngày,\r\n  giờ giao dịch\n\n\n22-12-2026 19:42:19"
#   "Số\r\n  tiền giao dịch\n\n\n(VND) 450,000.00"

_MBEBANKING_PATTERNS = {
    # Handles plain "Ngày, giờ giao dịch\t22-12-2026 19:42:19"
    # and HTML-extracted "Ngày,\r\n  giờ giao dịch\n\n\n22-12-2026 19:42:19"
    "timestamp": re.compile(
        r"Ngày,?\s*\r?\n?\s*gi[ờ\w]+ giao d[ịi]ch\s+(\d{2}-\d{2}-\d{4}\s+\d{2}:\d{2}:\d{2})"
    ),
    # Plain:  "Số tiền giao dịch (VND)\t450,000.00"  → groups (1, 2)
    # HTML:   "(VND) 450,000.00"                      → groups (3, 4)
    "amount": re.compile(
        r"(?:"
        r"S[ốo]\s*\r?\n?\s*ti[ềe]n giao d[ịi]ch\s*\(([A-Z]{3})\)\s+([\d,\.]+)"
        r"|"
        r"\(([A-Z]{3})\)\s+([\d,\.]+)"
        r")"
    ),
    "tx_type":    re.compile(r"Lo[aạ][i\w]\s*\r?\n?\s*giao d[ịi]ch\s+(.+)"),
    "beneficiary":re.compile(r"Ng[ưu][ờo][i\w]\s*\r?\n?\s*th[ụu] h[ưu][ở\w]ng\s+(.+)"),
    "content":    re.compile(r"N[ội]i\s*\r?\n?\s*dung chuy[ểe]n ti[ềe]n\s+(.+)"),
    "ref_no":     re.compile(r"S[ốo]\s*\r?\n?\s*tham chi[ếe]u\s+(\S+)"),
}


def _parse_mbebanking_email(body: str) -> Optional[dict[str, Any]]:
    ts  = _MBEBANKING_PATTERNS["timestamp"].search(body)
    amt = _MBEBANKING_PATTERNS["amount"].search(body)
    if not (ts and amt):
        return None
    ref         = _MBEBANKING_PATTERNS["ref_no"].search(body)
    tx_type     = _MBEBANKING_PATTERNS["tx_type"].search(body)
    beneficiary = _MBEBANKING_PATTERNS["beneficiary"].search(body)
    content     = _MBEBANKING_PATTERNS["content"].search(body)
    dt          = datetime.strptime(ts.group(1).strip(), "%d-%m-%Y %H:%M:%S")
    # Amount: use whichever alternate matched (plain vs HTML)
    currency    = amt.group(1) or amt.group(3)
    raw_amount  = amt.group(2) or amt.group(4)
    # Beneficiary: strip trailing "- <account_number>"
    raw_ben = beneficiary.group(1).strip() if beneficiary else ""
    merchant_raw = re.sub(r"\s*-\s*\S+$", "", raw_ben).strip() or raw_ben
    return {
        "bank": "MB",
        "card_last4": None,
        "amount": abs(_parse_number(raw_amount)),
        "is_refund": 0,
        "currency": currency,
        "remaining_limit": None,
        "occurred_at": dt.isoformat(),
        "merchant_raw": merchant_raw or (content.group(1).strip() if content else ""),
        # Extra fields stored on the dict but not persisted to DB (not in schema)
        "tx_type": tx_type.group(1).strip() if tx_type else None,
        "ref_no":  ref.group(1) if ref else None,
    }


# ── PLACEHOLDER: Techcombank (TCB) ───────────────────────────────────────────
# Sender: notify@techcombank.com.vn  (unconfirmed — verify against a real email)
# Subject: "Thông báo giao dịch TCB" / body contains "Techcombank" or "TCB"
# TODO: fill in real patterns from a sample email and implement _parse_tcb_email.
#
# _TCB_PATTERNS = {
#     "timestamp":    re.compile(r"..."),
#     "amount":       re.compile(r"..."),
#     "card_last4":   re.compile(r"..."),
#     "merchant_raw": re.compile(r"..."),
# }
#
# def _parse_tcb_email(body: str) -> Optional[dict[str, Any]]:
#     raise NotImplementedError


# ── PLACEHOLDER: Vietcombank (VCB) ───────────────────────────────────────────
# Sender: vietcombank@vietcombank.com.vn  (unconfirmed)
# Subject: "Thông báo số dư tài khoản" / body contains "Vietcombank" or "VCB"
# TODO: fill in real patterns from a sample email and implement _parse_vcb_email.
#
# _VCB_PATTERNS = {
#     "timestamp":    re.compile(r"..."),
#     "amount":       re.compile(r"..."),
#     "card_last4":   re.compile(r"..."),
#     "merchant_raw": re.compile(r"..."),
# }
#
# def _parse_vcb_email(body: str) -> Optional[dict[str, Any]]:
#     raise NotImplementedError


# ── PLACEHOLDER: Vietinbank (CTG) ────────────────────────────────────────────
# Sender: vietinbank@vietinbank.vn  (unconfirmed)
# Subject / body contains "VietinBank" or "VIETINBANK"
# TODO: fill in real patterns from a sample email and implement _parse_ctg_email.
#
# _CTG_PATTERNS = {
#     "timestamp":    re.compile(r"..."),
#     "amount":       re.compile(r"..."),
#     "card_last4":   re.compile(r"..."),
#     "merchant_raw": re.compile(r"..."),
# }
#
# def _parse_ctg_email(body: str) -> Optional[dict[str, Any]]:
#     raise NotImplementedError


# ── Detector registry ─────────────────────────────────────────────────────────
# Each entry: (bank_code, subject_keywords, body_keywords, parser_fn)
#
# subject_keywords  — matched against raw subject (case-sensitive)
# body_keywords     — matched against raw body (case-sensitive)
# IMAP header filter uses .upper() on "subject+from", so also add uppercase
# versions of any sender-domain fragments to IMAP_HEADER_KEYWORDS below.
#
# Dispatch order matters: more specific detectors must come before broad ones
# (e.g. "MB eBanking" before "Ngân hàng TMCP Quân đội (MB)").

_BANK_DETECTORS: list[tuple[str, list[str], list[str], Any]] = [
    (
        "VIB_TRANSFER",
        ["Chuyển tiền"],                             # subject keywords (VIB eBanking transfer)
        ["info@myvib.vib.com.vn", "Ngày giao dịch", "Số hoá đơn"],
        _parse_vib_transfer_email,
    ),
    (
        "VIB",
        ["VIB Cash Back"],                           # subject keywords (VIB card spend)
        ["Ngân hàng Quốc Tế (VIB)"],
        _parse_vib_email,
    ),
    (
        "MB_EBANKING",
        [],
        ["MB eBanking", "mbebanking@mbbank.com.vn"],
        _parse_mbebanking_email,
    ),
    (
        "MB_CARD",
        [],
        ["Ngân hàng TMCP Quân đội (MB)"],
        _parse_mbcard_email,
    ),
    # Uncomment and complete when adding TCB:
    # ("TCB", ["Thông báo giao dịch TCB"], ["Techcombank", "TCB"], _parse_tcb_email),
    # Uncomment and complete when adding VCB:
    # ("VCB", [], ["Vietcombank", "VCB"], _parse_vcb_email),
    # Uncomment and complete when adding CTG:
    # ("CTG", [], ["VietinBank"], _parse_ctg_email),
]

# Keywords fed to the IMAP BODY.PEEK header filter (.upper() applied to "subject+from").
# Add the uppercase sender-domain fragment for any new bank here.
IMAP_HEADER_KEYWORDS: list[str] = ["VIB", "MB", "VIETINBANK", "MILITARYBANK", "MBEBANKING"]

# Fast-path body keywords — emails matching any of these skip the LLM classifier.
FAST_PATH_KEYWORDS: list[str] = [
    "VIB Cash Back",
    "Ngân hàng Quốc Tế (VIB)",
    "Ngân hàng TMCP Quân đội (MB)",
    "MB eBanking",
    "Số hoá đơn",        # VIB eBanking transfer
    "giao dịch",
    "Giá trị:",
]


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


def parse_transaction_email(subject: str, body: str) -> Optional[dict[str, Any]]:
    """Dispatch to the first matching bank parser."""
    for _code, subj_kws, body_kws, parser_fn in _BANK_DETECTORS:
        if any(kw in subject for kw in subj_kws) or any(kw in body for kw in body_kws):
            return parser_fn(body)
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


class TransactionalResult(BaseModel):
    is_transactional: bool = Field(description="True if the email is a bank transaction alert")
    reason: str = Field(description="One-sentence reason for the classification")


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


def build_transactional_classifier():
    model_name = os.getenv("OLLAMA_MODEL", "qwen2.5:7b-instruct")
    llm = ChatOllama(model=model_name, temperature=0)
    structured = llm.with_structured_output(TransactionalResult)
    prompt = ChatPromptTemplate.from_messages([
        (
            "system",
            "You are a classifier for Vietnamese bank emails. "
            "Return is_transactional=true ONLY for bank transaction alert emails from VIB or MB bank "
            "(debit/credit card spend, transfer confirmations). "
            "Newsletters, promotions, OTPs, and account notifications are NOT transactional.",
        ),
        ("human", "Subject: {subject}\n\nBody (first 500 chars):\n{body}"),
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
    bucket = get_bucket(category)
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
        SET category = ?, merchant_clean = ?, category_source = 'user', budget_bucket = ?
        WHERE UPPER(merchant_raw) = ?
        """,
        (category, clean_name, bucket, raw_key),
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
                        out.append(chunk.decode(enc, errors="replace"))
                    except LookupError:
                        out.append(chunk.decode("latin-1", errors="replace"))
            else:
                out.append(chunk)
        return "".join(out)


def _extract_body(msg: email.message.Message) -> str:
    """Extract the first text body from a message, ignoring quoted thread history.

    Gmail threads embed previous emails as additional MIME parts or as a quoted
    block at the bottom of the same part. We take only the FIRST text/plain or
    text/html part to avoid re-matching bank patterns from earlier messages in
    the thread.
    """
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
            if ctype == "text/plain" and not plain:
                plain = text          # take first plain part only
            elif ctype == "text/html" and not html:
                html = text           # take first HTML part only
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


def _load_imap_accounts() -> list[dict[str, str]]:
    """Return list of {host, user, password} dicts from env.

    Supports two config styles (checked in order):
      1. IMAP_ACCOUNTS — JSON array, e.g.:
            [{"user":"a@gmail.com","password":"xxxx xxxx xxxx xxxx"},
             {"user":"b@gmail.com","password":"yyyy yyyy yyyy yyyy"}]
         Optionally include "host" per entry; defaults to IMAP_HOST or imap.gmail.com.
      2. Legacy IMAP_USER + IMAP_PASSWORD — single account.
    """
    import json as _json
    default_host = os.getenv("IMAP_HOST", "imap.gmail.com")
    raw = os.getenv("IMAP_ACCOUNTS")
    if raw:
        entries = _json.loads(raw)
        return [
            {
                "host": e.get("host", default_host),
                "user": e["user"],
                "password": e["password"],
            }
            for e in entries
        ]
    # Legacy single-account fallback
    user = os.getenv("IMAP_USER")
    password = os.getenv("IMAP_PASSWORD")
    if user and password:
        return [{"host": default_host, "user": user, "password": password}]
    return []


def _fetch_one_account(
    mail: imaplib.IMAP4_SSL,
    since_str: str,
) -> list[dict[str, str]]:
    """Fetch bank-relevant emails from an already-logged-in IMAP connection."""
    messages: list[dict[str, str]] = []
    mail.select("INBOX")
    status, data = mail.search(None, "SINCE", since_str)
    if status != "OK":
        return messages

    uids = data[0].split()
    for uid in uids:
        res, hdr_data = mail.fetch(uid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)])")
        if res != "OK":
            continue
        raw_hdr = hdr_data[0][1]
        hdr_msg = email.message_from_bytes(raw_hdr)
        subject_peek = _decode_mime(hdr_msg.get("Subject", ""))
        sender_peek = hdr_msg.get("From", "")

        combined = (subject_peek + sender_peek).upper()
        if not any(kw in combined for kw in IMAP_HEADER_KEYWORDS):
            continue

        res, msg_data = mail.fetch(uid, "(RFC822)")
        if res != "OK":
            continue
        msg = email.message_from_bytes(msg_data[0][1])
        subject = _decode_mime(msg.get("Subject"))
        body = _extract_body(msg)
        if ("VIB" in subject or "VIB" in body or "MB" in subject or "MB" in body
                or any(kw.upper() in (subject + body).upper() for kw in IMAP_HEADER_KEYWORDS)):
            messages.append({"subject": subject, "body": body})
    return messages


def fetch_imap_emails(
    conn: sqlite3.Connection,
    lookback_days: int = 7,
    force_lookback: bool = False,
) -> list[dict[str, str]]:
    accounts = _load_imap_accounts()
    if not accounts:
        raise RuntimeError(
            "No IMAP accounts configured. Set IMAP_ACCOUNTS (JSON array) "
            "or IMAP_USER + IMAP_PASSWORD in .env."
        )

    all_messages: list[dict[str, str]] = []

    for account in accounts:
        host = account["host"]
        user = account["user"]
        password = account["password"]
        # Per-account sync key so each inbox has its own watermark
        sync_key = f"last_since_date:{user}"
        row = conn.execute(
            "SELECT value FROM sync_state WHERE key = ?", (sync_key,)
        ).fetchone()
        if row and not force_lookback:
            since_str = row["value"]
        else:
            since_str = (datetime.now() - timedelta(days=lookback_days)).strftime("%d-%b-%Y")

        mail = imaplib.IMAP4_SSL(host)
        try:
            mail.login(user, password)
            messages = _fetch_one_account(mail, since_str)
            all_messages.extend(messages)
        except Exception as exc:
            print(f"[warn] IMAP fetch failed for {user}: {exc}")
        finally:
            try:
                mail.logout()
            except Exception:
                pass

        new_since = (datetime.now() - timedelta(days=1)).strftime("%d-%b-%Y")
        conn.execute(
            """
            INSERT INTO sync_state (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (sync_key, new_since),
        )

    conn.commit()
    return all_messages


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
    notified_count: int


def node_classify_transactional(state: PipelineState) -> dict[str, Any]:
    """Filter raw emails to those classified as bank transaction alerts."""
    raw_emails = state["raw_emails"]
    if not raw_emails:
        return {"transactional_emails": []}

    # Fast path: if subject/body strongly matches known bank patterns, skip LLM
    transactional: list[dict[str, str]] = []
    uncertain: list[dict[str, str]] = []

    for item in raw_emails:
        subject = item.get("subject", "")
        body = item.get("body", "")
        # Heuristic: known bank transaction keywords → classify without LLM
        if any(kw in subject or kw in body for kw in FAST_PATH_KEYWORDS):
            transactional.append(item)
        else:
            uncertain.append(item)

    if uncertain:
        try:
            classifier = build_transactional_classifier()
            for item in uncertain:
                body_preview = item.get("body", "")[:500]
                result: TransactionalResult = classifier.invoke({
                    "subject": item.get("subject", ""),
                    "body": body_preview,
                })
                if result.is_transactional:
                    transactional.append(item)
        except Exception as exc:
            print(f"[warn] transactional classifier failed: {exc} — including uncertain emails")
            transactional.extend(uncertain)

    return {"transactional_emails": transactional}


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
            budget_bucket = get_bucket(category)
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
                budget_bucket = "Pending"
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
                budget_bucket = get_bucket(category)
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
                location_hint, category, category_source, budget_bucket
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                budget_bucket,
            ),
        )
        inserted += 1

    conn.commit()

    # Refresh monthly summary after inserts
    if inserted > 0:
        refresh_monthly_summary(conn)

    return {"inserted": inserted, "queued_reviews": queued}


def node_notify_telegram(state: PipelineState) -> dict[str, Any]:
    """
    Fire-and-forget Telegram notification for newly queued pending rows.
    Imports only notify_pending() — does NOT start the Application or event loop.
    Safe to call from the pipeline process.
    """
    if state["queued_reviews"] == 0:
        return {"notified_count": 0}

    conn: sqlite3.Connection = state["conn"]
    pending_rows = conn.execute(
        """
        SELECT p.id, p.tx_dedup_key, p.bank, p.amount, p.currency, p.occurred_at,
               p.merchant_raw, p.suggested_cat, p.confidence
        FROM pending_categorizations p
        LEFT JOIN telegram_sent ts ON ts.pending_id = p.id
        WHERE p.status = 'pending'
          AND ts.pending_id IS NULL
        ORDER BY p.id DESC
        """
    ).fetchall()

    if not pending_rows:
        return {"notified_count": 0}

    rows_as_dicts = [dict(row) for row in pending_rows]

    try:
        # Import only the fire-and-forget function; never import Application here
        from telegram_bot import notify_pending
        import asyncio
        asyncio.run(notify_pending(rows_as_dicts, conn))
        # Count rows actually recorded in telegram_sent after the call
        sent = conn.execute(
            "SELECT COUNT(*) FROM telegram_sent WHERE pending_id IN ({})".format(
                ",".join("?" * len(rows_as_dicts))
            ),
            [r["id"] for r in rows_as_dicts],
        ).fetchone()[0]
        return {"notified_count": sent}
    except ImportError:
        print("[warn] telegram_bot.py not found — skipping Telegram notification")
        return {"notified_count": 0}
    except Exception as exc:
        print(f"[warn] Telegram notification failed: {exc}")
        return {"notified_count": 0}


def build_graph():
    graph = StateGraph(PipelineState)
    graph.add_node("parse_and_dedup", node_parse_and_dedup)
    graph.add_node("categorize_and_store", node_categorize_and_store)
    graph.add_node("notify_telegram", node_notify_telegram)
    graph.add_edge(START, "parse_and_dedup")
    graph.add_edge("parse_and_dedup", "categorize_and_store")
    graph.add_edge("categorize_and_store", "notify_telegram")
    graph.add_edge("notify_telegram", END)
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
    {
        "subject": "Thông báo giao dịch thành công",
        "body": (
            "Cảm ơn Quý khách đã sử dụng dịch vụ MB eBanking.\n"
            "MB xin thông báo giao dịch của Quý khách đã được thực hiện như sau:\n"
            "Ngày, giờ giao dịch\t22-12-2026 19:42:19\n"
            "Loại giao dịch\tChuyển tiền nhanh ngoài MB\n"
            "Số tham chiếu\t26122219423507314\n"
            "Tài khoản trích nợ\tNGUYEN NGOC LAN NHU - 0906771798 (VND)\n"
            "Người thụ hưởng\tDANG THI THUY VI - 101553XX2193\n"
            "Số tiền giao dịch (VND)\t450,000.00\n"
            "Nội dung chuyển tiền\tNGUYEN NGOC LAN NHU chuyen tien"
        ),
    },
]


def main() -> None:
    parser = argparse.ArgumentParser(description="Run finance email ingestion pipeline.")
    parser.add_argument("--dry-run-samples", action="store_true", help="Use built-in VIB & MB samples.")
    parser.add_argument(
        "--lookback-days", type=int, default=None,
        help="Fetch emails from this many days ago, ignoring stored sync state.",
    )
    args = parser.parse_args()

    conn = get_conn()
    try:
        seed_bucket_map(conn)
        if args.dry_run_samples:
            raw_emails = SAMPLE_EMAILS
        elif args.lookback_days is not None:
            raw_emails = fetch_imap_emails(conn, args.lookback_days, force_lookback=True)
        else:
            raw_emails = fetch_imap_emails(conn)
        threshold = float(os.getenv("CONFIDENCE_THRESHOLD", "0.75"))

        pipeline = build_graph()
        result = pipeline.invoke({
            "conn": conn,
            "threshold": threshold,
            "raw_emails": raw_emails,
            "parsed_txs": [],
            "inserted": 0,
            "skipped_dupes": 0,
            "queued_reviews": 0,
            "notified_count": 0,
        })
        print(
            f"Done. fetched={len(raw_emails)} "
            f"inserted={result['inserted']} "
            f"skipped_dupes={result['skipped_dupes']} "
            f"queued_reviews={result['queued_reviews']} "
            f"notified={result['notified_count']}"
        )
    finally:
        conn.close()


if __name__ == "__main__":
    main()
