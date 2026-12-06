"""☁️ Supabase 雲端同步：user_portfolios 資料表（每位使用者 Email 一筆 portfolio_json）。

不依賴 Streamlit，網站（app.py）與每日戰報（daily_alert.py）共用。
金鑰只從 Streamlit Secrets／環境變數讀取（SUPABASE_URL、SUPABASE_KEY），不寫死在程式碼中。

資料表建立 SQL（在 Supabase → SQL Editor 執行一次）：
    create table if not exists public.user_portfolios (
      user_email     text primary key,
      portfolio_json jsonb not null default '{}'::jsonb,
      updated_at     timestamptz not null default now()
    );
    alter table public.user_portfolios enable row level security;
    -- 網站與戰報都在伺服器端以 service_role key 存取（會略過 RLS），不開放 anon key 讀寫。

portfolio_json 格式：
    {"watchlist": ["2330.TW", ...], "positions": {"2330.TW": {"shares": 1000, "cost": 950.5}},
     "cash": 100000, "broker": "sinopac", "bfee": null, "budget": 10000}
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

TABLE = "user_portfolios"


def make_client(url: str, key: str):
    from supabase import create_client

    return create_client(url, key)


def load_portfolio(client, email: str) -> dict | None:
    """讀取該 Email 的 portfolio_json；沒有資料回傳 None；連線失敗拋錯。"""
    res = client.table(TABLE).select("portfolio_json").eq("user_email", email).limit(1).execute()
    rows = res.data or []
    if not rows:
        return None
    data = rows[0].get("portfolio_json")
    if isinstance(data, str):  # 欄位若建成 text 型別
        data = json.loads(data or "{}")
    return data if isinstance(data, dict) else None


def save_portfolio(client, email: str, data: dict) -> None:
    client.table(TABLE).upsert(
        {"user_email": email, "portfolio_json": data, "updated_at": datetime.now(timezone.utc).isoformat()},
        on_conflict="user_email",
    ).execute()


def holdings(data: dict | None) -> dict[str, dict]:
    """portfolio_json 中持有股數 > 0 且均價 > 0 的持股 {代號: {"shares", "cost"}}。"""
    out = {}
    for sym, p in ((data or {}).get("positions") or {}).items():
        try:
            shares, cost = int(p.get("shares", 0)), float(p.get("cost", 0))
        except (TypeError, ValueError, AttributeError):
            continue
        if shares > 0 and cost > 0:
            out[str(sym).upper()] = {"shares": shares, "cost": cost}
    return out
