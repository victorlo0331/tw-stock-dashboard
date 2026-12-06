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
    return _parse_json(rows[0].get("portfolio_json"))


def save_portfolio(client, email: str, data: dict) -> None:
    client.table(TABLE).upsert(
        {"user_email": email, "portfolio_json": data, "updated_at": datetime.now(timezone.utc).isoformat()},
        on_conflict="user_email",
    ).execute()


def _parse_json(data):
    if isinstance(data, str):  # 欄位若建成 text 型別
        try:
            data = json.loads(data or "{}")
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


def find_portfolio(client, email: str) -> tuple[str | None, dict | None, str]:
    """（給每日戰報用）忽略大小寫比對 Email；找不到且資料表只有 1 筆時自動採用該筆。
    回傳 (實際對應的 Email, portfolio_json, 說明)。連線失敗拋錯。"""
    rows = client.table(TABLE).select("user_email, portfolio_json").limit(1000).execute().data or []
    target = (email or "").strip().lower()
    if not rows:
        return None, None, ("user_portfolios 資料表沒有任何資料（若 SUPABASE_KEY 用的是 anon key，"
                            "可能被 RLS 擋住，請改用 service_role key；或網站尚未登入同步）")
    for r in rows:
        if target and str(r.get("user_email") or "").strip().lower() == target:
            return r.get("user_email"), _parse_json(r.get("portfolio_json")), "Email 比對成功"
    if len(rows) == 1:
        return (rows[0].get("user_email"), _parse_json(rows[0].get("portfolio_json")),
                f"找不到 {email or '（未設定 Email）'}，資料表只有 1 筆使用者資料，已自動採用")
    return None, None, (f"資料表共 {len(rows)} 筆使用者資料，但找不到 {email or '（未設定 Email）'}，"
                        "請設定 PORTFOLIO_EMAIL 為網站登入的 Email")


def _symbol(raw) -> str | None:
    s = str(raw or "").strip().upper()
    if not s:
        return None
    return s if "." in s else f"{s}.TW"  # 只寫代號時預設上市


def watchlist(data: dict | None) -> list[str]:
    """portfolio_json 的收藏自選股（相容 list 或逗號字串、watchlist／wl 欄位），正規化並去重。"""
    raw = (data or {}).get("watchlist", (data or {}).get("wl")) or []
    if isinstance(raw, str):
        raw = raw.replace("，", ",").split(",")
    return list(dict.fromkeys(s for s in map(_symbol, raw if isinstance(raw, list) else []) if s))


def holdings(data: dict | None) -> dict[str, dict]:
    """portfolio_json 中持有股數 > 0 且均價 > 0 的持股 {代號: {"shares", "cost"}}。
    相容 {代號: {shares, cost}}、[{symbol, shares, cost}] 與網址格式字串「代號:股數:均價,…」（positions／pos 欄位）。"""
    raw = (data or {}).get("positions", (data or {}).get("pos")) or {}
    items = []
    if isinstance(raw, dict):
        items = [(k, v.get("shares"), v.get("cost")) for k, v in raw.items() if isinstance(v, dict)]
    elif isinstance(raw, list):
        items = [(v.get("symbol") or v.get("code"), v.get("shares"), v.get("cost")) for v in raw if isinstance(v, dict)]
    elif isinstance(raw, str):
        items = [tuple(x.split(":")) for x in raw.split(",") if x.count(":") == 2]
    out = {}
    for sym, shares, cost in items:
        try:
            shares, cost = int(float(shares or 0)), float(cost or 0)
        except (TypeError, ValueError):
            continue
        if (sym := _symbol(sym)) and shares > 0 and cost > 0:
            out[sym] = {"shares": shares, "cost": cost}
    return out
