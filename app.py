import os
import sqlite3

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
from dotenv import load_dotenv

from db import get_conn
from budget import (
    get_current_month_split,
    compute_compliance,
    get_monthly_buckets,
    get_top_merchants,
    get_pending_count,
    refresh_monthly_summary,
    seed_bucket_map,
)

load_dotenv()

BUCKET_COLORS = {
    "Needs": "#4ade80",
    "Wants": "#38bdf8",
    "Savings-Debt": "#f87171",
    "Pending": "#f59e0b",
}

st.set_page_config(page_title="Finance Dashboard", layout="wide", page_icon="💰")

# ── Sidebar navigation ────────────────────────────────────────────────────────
import datetime

with st.sidebar:
    st.markdown("## 💰 Finance Dashboard")
    page = st.radio(
        "Navigate",
        ["📊 Overview", "📋 Transactions", "📈 Budget Trend", "🏪 Merchants"],
        label_visibility="collapsed",
    )
    st.divider()

    # Month selector — build last 12 months as options
    today = datetime.date.today()
    month_options = [
        (today.replace(day=1) - datetime.timedelta(days=30 * i)).strftime("%Y-%m")
        for i in range(12)
    ]
    selected_month = st.selectbox(
        "Month",
        month_options,
        index=0,
        format_func=lambda m: datetime.datetime.strptime(m, "%Y-%m").strftime("%B %Y"),
    )

    st.caption("**Model**")
    model_name = os.getenv("OLLAMA_MODEL", "qwen2.5:7b-instruct")
    st.write(model_name)
    st.divider()
    if st.button("🔄 Refresh data"):
        st.cache_data.clear()
        st.rerun()

# ── Load data ────────────────────────────────────────────────────────────────
@st.cache_data(ttl=120)
def load_data(month: str):
    conn = get_conn()
    seed_bucket_map(conn)
    tx_df = pd.read_sql_query(
        "SELECT * FROM transactions WHERE strftime('%Y-%m', occurred_at) = ? ORDER BY occurred_at DESC",
        conn,
        params=(month,),
    )
    pending_df = pd.read_sql_query(
        "SELECT * FROM pending_categorizations WHERE status = 'pending' ORDER BY id DESC", conn
    )
    split, pending_amount = get_current_month_split(conn, month)
    compliance = compute_compliance(split, pending_amount)
    monthly_df = get_monthly_buckets(conn, months=6)
    merchants_df = get_top_merchants(conn, limit=10, month=month)
    conn.close()
    return tx_df, pending_df, split, pending_amount, compliance, monthly_df, merchants_df


tx_df, pending_df, split, pending_amount, compliance, monthly_df, merchants_df = load_data(selected_month)

if tx_df.empty and page == "📊 Overview":
    st.info("No transactions yet. Run `python pipeline.py --dry-run-samples` first.")
    st.stop()


# ── Pending review banner (shown on Overview and Transactions) ────────────────
def render_pending_banner():
    if pending_df.empty:
        return
    st.warning(
        f"⚠️ **{len(pending_df)} transaction{'s' if len(pending_df) > 1 else ''} need your budget category.** "
        f"Review in Telegram, or confirm inline below."
    )
    with st.expander("▶ Confirm inline", expanded=True):
        conn = get_conn()
        try:
            for _, row in pending_df.iterrows():
                col_desc, col_needs, col_wants, col_savings = st.columns([3, 1, 1, 1.4])
                col_desc.markdown(
                    f"**{row['merchant_raw']}** &nbsp; `{row['bank']}` &nbsp; "
                    f"{float(row['amount']):,.0f} {row['currency']}"
                )
                if col_needs.button("✅ Needs", key=f"n_{row['id']}"):
                    _confirm_bucket(conn, int(row["id"]), row["tx_dedup_key"], "Needs")
                if col_wants.button("🛍 Wants", key=f"w_{row['id']}"):
                    _confirm_bucket(conn, int(row["id"]), row["tx_dedup_key"], "Wants")
                if col_savings.button("💰 Savings/Debt", key=f"s_{row['id']}"):
                    _confirm_bucket(conn, int(row["id"]), row["tx_dedup_key"], "Savings-Debt")
        finally:
            conn.close()


def _confirm_bucket(conn, pending_id: int, dedup_key: str, bucket: str):
    from budget import refresh_monthly_summary
    conn.execute(
        "UPDATE transactions SET budget_bucket = ?, category_source = 'streamlit' WHERE dedup_key = ?",
        (bucket, dedup_key),
    )
    conn.execute(
        "UPDATE pending_categorizations SET status = 'resolved' WHERE id = ?",
        (pending_id,),
    )
    conn.commit()
    refresh_monthly_summary(conn)

    # Edit the Telegram message to remove inline buttons so it doesn't look active
    _remove_telegram_buttons(conn, pending_id, bucket)

    st.cache_data.clear()
    st.rerun()


def _remove_telegram_buttons(conn, pending_id: int, bucket: str):
    """Best-effort: edit the Telegram message to show confirmed status and remove buttons."""
    import asyncio

    token = os.getenv("TELEGRAM_TOKEN")
    if not token:
        return

    sent = conn.execute(
        "SELECT message_id, chat_id FROM telegram_sent WHERE pending_id = ?",
        (pending_id,),
    ).fetchone()
    if not sent or not sent["message_id"]:
        return

    merchant_row = conn.execute(
        "SELECT merchant_raw FROM pending_categorizations WHERE id = ?",
        (pending_id,),
    ).fetchone()
    merchant = merchant_row["merchant_raw"] if merchant_row else "Transaction"

    async def _edit():
        from telegram import Bot
        from telegram.error import TelegramError
        try:
            bot = Bot(token=token)
            await bot.edit_message_text(
                chat_id=sent["chat_id"],
                message_id=sent["message_id"],
                text=f"✅ _{merchant}_ confirmed as *{bucket}* (via dashboard)",
                parse_mode="Markdown",
            )
        except TelegramError:
            pass  # message may already be edited or too old — non-fatal

    try:
        asyncio.run(_edit())
    except RuntimeError:
        # asyncio.run() can't be called if there's already a running loop (rare in Streamlit)
        pass


# ════════════════════════════════════════════════════════════════════════════════
# PAGE: Overview
# ════════════════════════════════════════════════════════════════════════════════
if page == "📊 Overview":
    pending_count = len(pending_df)
    total_spend = tx_df.loc[tx_df["is_refund"] == 0, "amount"].sum()
    savings_total = split.get("Savings-Debt", 0.0)
    comp_savings = compliance.get("Savings-Debt", {})

    # KPI tiles
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Transactions", len(tx_df))
    k2.metric("Total Spend", f"{total_spend:,.0f} VND")
    delta_label = f"⚠ {pending_count} awaiting" if pending_count else "✅ all confirmed"
    k3.metric("Pending Review", pending_count, delta=delta_label, delta_color="inverse" if pending_count else "normal")
    savings_delta = f"{comp_savings.get('delta_pct', 0):.1%} vs target"
    k4.metric("Savings-Debt", f"{savings_total:,.0f} VND", delta=savings_delta)

    if pending_count:
        render_pending_banner()

    st.divider()

    col_donut, col_meter = st.columns(2)

    # 50/30/20 donut chart
    with col_donut:
        st.subheader("50/30/20 Budget Split")
        if pending_amount > 0:
            st.caption(
                f"⚠ {pending_amount:,.0f} VND unconfirmed spend excluded — "
                f"confirm pending transactions in Telegram for a complete picture."
            )
        if any(v > 0 for v in split.values()):
            donut_df = pd.DataFrame([
                {"bucket": k, "amount": v} for k, v in split.items() if v > 0
            ])
            fig = px.pie(
                donut_df, values="amount", names="bucket",
                hole=0.55,
                color="bucket",
                color_discrete_map=BUCKET_COLORS,
            )
            fig.update_traces(textposition="outside", textinfo="percent+label")
            fig.update_layout(
                showlegend=True, margin=dict(t=10, b=10, l=10, r=10),
                paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
                height=300,
            )
            st.plotly_chart(fig, use_container_width=True)
        else:
            st.info("No confirmed transactions this month yet.")

    # Compliance meter
    with col_meter:
        st.subheader("Compliance Meter")
        if pending_amount > 0:
            st.caption(
                f"⚠ Based on confirmed spend only. "
                f"{pending_amount:,.0f} VND still pending — percentages will shift once confirmed."
            )
        for bucket, target_pct in [("Needs", 0.50), ("Wants", 0.30), ("Savings-Debt", 0.20)]:
            comp = compliance.get(bucket, {})
            actual = comp.get("actual_pct", 0.0)
            delta = comp.get("delta_pct", 0.0)
            color = BUCKET_COLORS.get(bucket, "#94a3b8")
            icon = "🔴" if abs(delta) > 0.05 else ("🟡" if abs(delta) > 0.01 else "🟢")
            st.markdown(
                f"**{bucket}** &nbsp; {actual:.1%} &nbsp; "
                f"{'▲' if delta >= 0 else '▼'}{abs(delta):.1%} vs target {target_pct:.0%} {icon}"
            )
            fig_bar = go.Figure(go.Bar(
                x=[actual], orientation="h",
                marker_color=color, width=0.5,
            ))
            fig_bar.add_shape(
                type="line", x0=target_pct, x1=target_pct, y0=-0.5, y1=0.5,
                line=dict(color="white", width=2, dash="dash"),
            )
            fig_bar.update_layout(
                xaxis=dict(range=[0, 1], showticklabels=False, showgrid=False),
                yaxis=dict(showticklabels=False),
                height=40, margin=dict(t=0, b=0, l=0, r=0),
                paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(30,41,59,1)",
            )
            st.plotly_chart(fig_bar, use_container_width=True)

        # Savings tip
        savings_comp = compliance.get("Savings-Debt", {})
        savings_delta_pct = savings_comp.get("delta_pct", 0.0)
        if savings_delta_pct < 0:
            total_month = sum(split.values()) or 1
            shortfall = abs(savings_delta_pct) * total_month
            daily = shortfall / 30
            st.success(f"💡 Move {daily:,.0f} VND/day from Wants to Savings to reach the 20% target.")

    st.divider()
    st.subheader("Recent Transactions")
    display_cols = ["occurred_at", "bank", "merchant_clean", "amount", "currency", "budget_bucket", "category_source"]
    available = [c for c in display_cols if c in tx_df.columns]
    st.dataframe(tx_df[available].head(20), use_container_width=True)


# ════════════════════════════════════════════════════════════════════════════════
# PAGE: Transactions
# ════════════════════════════════════════════════════════════════════════════════
elif page == "📋 Transactions":
    render_pending_banner()

    st.subheader("Transactions")

    # Filters
    fc1, fc2, fc3 = st.columns(3)
    banks = ["All"] + sorted(tx_df["bank"].dropna().unique().tolist())
    buckets_all = ["All", "Needs", "Wants", "Savings-Debt", "Pending"]
    sel_bank = fc1.selectbox("Bank", banks)
    sel_bucket = fc2.selectbox("Bucket", buckets_all)
    search = fc3.text_input("🔍 Search merchant")

    filtered = tx_df.copy()
    if sel_bank != "All":
        filtered = filtered[filtered["bank"] == sel_bank]
    if sel_bucket != "All":
        filtered = filtered[filtered["budget_bucket"] == sel_bucket]
    if search:
        mask = (
            filtered["merchant_raw"].str.contains(search, case=False, na=False)
            | filtered["merchant_clean"].str.contains(search, case=False, na=False)
        )
        filtered = filtered[mask]

    display_cols = ["occurred_at", "bank", "merchant_clean", "amount", "currency", "budget_bucket", "category", "category_source"]
    available = [c for c in display_cols if c in filtered.columns]
    st.dataframe(filtered[available], use_container_width=True)
    st.caption(f"Showing {len(filtered):,} of {len(tx_df):,} transactions")


# ════════════════════════════════════════════════════════════════════════════════
# PAGE: Budget Trend
# ════════════════════════════════════════════════════════════════════════════════
elif page == "📈 Budget Trend":
    st.subheader("Monthly Spend by Budget Bucket — Last 6 Months")

    if monthly_df.empty:
        st.info("No monthly summary data yet. Run the pipeline at least once.")
    else:
        fig = px.bar(
            monthly_df,
            x="month", y="total_amount", color="budget_bucket",
            barmode="stack",
            color_discrete_map=BUCKET_COLORS,
            labels={"total_amount": "Amount (VND)", "month": "Month", "budget_bucket": "Bucket"},
            text_auto=".3s",
        )
        fig.update_layout(
            height=420,
            paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(15,23,42,1)",
            font=dict(color="#f8fafc"),
            legend_title_text="Budget Bucket",
            xaxis=dict(gridcolor="#334155"),
            yaxis=dict(gridcolor="#334155"),
        )
        st.plotly_chart(fig, use_container_width=True)

        # Month-over-month table
        st.subheader("Month-over-Month Summary")
        pivot = monthly_df.pivot_table(
            index="month", columns="budget_bucket", values="total_amount", fill_value=0
        ).reset_index()
        st.dataframe(pivot, use_container_width=True)


# ════════════════════════════════════════════════════════════════════════════════
# PAGE: Merchants
# ════════════════════════════════════════════════════════════════════════════════
elif page == "🏪 Merchants":
    st.subheader("Top Merchants by Total Spend — This Month")

    if merchants_df.empty:
        st.info("No merchant data yet.")
    else:
        # Horizontal bar chart
        fig = px.bar(
            merchants_df.sort_values("total_amount"),
            x="total_amount", y="merchant", orientation="h",
            color="budget_bucket",
            color_discrete_map=BUCKET_COLORS,
            text="total_amount",
            labels={"total_amount": "Total (VND)", "merchant": "Merchant"},
        )
        fig.update_traces(texttemplate="%{text:,.0f}", textposition="outside")
        fig.update_layout(
            height=max(300, len(merchants_df) * 42),
            paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(15,23,42,1)",
            font=dict(color="#f8fafc"),
            xaxis=dict(gridcolor="#334155"),
            yaxis=dict(gridcolor="#334155"),
            showlegend=True,
        )
        st.plotly_chart(fig, use_container_width=True)

        st.subheader("Merchant Table")
        st.dataframe(
            merchants_df.rename(columns={
                "merchant": "Merchant", "budget_bucket": "Bucket",
                "total_amount": "Total (VND)", "tx_count": "# Transactions"
            }),
            use_container_width=True,
        )
