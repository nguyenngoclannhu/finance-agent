import os
import sqlite3
import pandas as pd
import streamlit as st
from dotenv import load_dotenv
import matplotlib.pyplot as plt 

load_dotenv()
DB_PATH = os.getenv("DB_PATH", "/home/hermione/finance-agent/data/finance.db")

st.set_page_config(page_title="VIB & MB Finance Dashboard", layout="wide")
st.title("VIB & MB Transaction Dashboard")

conn = sqlite3.connect(DB_PATH)
tx_df = pd.read_sql_query(
    "SELECT * FROM transactions ORDER BY occurred_at DESC", conn
)
pending_df = pd.read_sql_query(
    "SELECT * FROM pending_categorizations WHERE status = 'pending'", conn
)
conn.close()

if tx_df.empty:
    st.info("No transactions yet. Run pipeline.py first.")
    st.stop()

c1, c2, c3 = st.columns(3)
c1.metric("Transactions", len(tx_df))
c2.metric("Total Spend", f"{tx_df['amount'].sum():,.0f} VND")
c3.metric("Pending Reviews", len(pending_df))

st.subheader("Spend by Category")
by_cat = tx_df.groupby("category", as_index=False)["amount"].sum()
st.bar_chart(by_cat.set_index("category"))

st.subheader("Recent Transactions")
st.dataframe(tx_df, use_container_width=True)

st.subheader("Spending Breakdown")
col_left, col_right = st.columns(2)

# Pie Chart 1: Number of transactions per category
with col_left:
    st.markdown("**Transactions by Category**")
    cat_counts = tx_df["category"].fillna("Uncategorized").value_counts()

    fig1, ax1 = plt.subplots(figsize=(5, 4))
    ax1.pie(
        cat_counts.values,
        labels=cat_counts.index,
        autopct="%1.1f%%",
        startangle=90,
    )
    ax1.axis("equal")  # Keep circle round
    st.pyplot(fig1)
    plt.close(fig1)

# Pie Chart 2: Total money spent by bank
with col_right:
    st.markdown("**Money Spent by Bank**")
    bank_spend = (
        tx_df.assign(bank=tx_df["bank"].fillna("Unknown"))
        .groupby("bank")["amount"]
        .sum()
        .sort_values(ascending=False)
    )

    fig2, ax2 = plt.subplots(figsize=(5, 4))
    ax2.pie(
        bank_spend.values,
        labels=[f"{b}\n({v:,.0f} VND)" for b, v in bank_spend.items()],
        autopct="%1.1f%%",
        startangle=90,
    )
    ax2.axis("equal")
    st.pyplot(fig2)
    plt.close(fig2)
