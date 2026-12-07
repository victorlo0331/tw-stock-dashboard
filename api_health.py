"""🩺 外部 API 存活健檢（GitHub Actions 每週日執行）：證交所／櫃買 OpenAPI、yfinance、Supabase、Gemini。

只做輕量 Ping，不寫入任何資料、不呼叫 Gemini 生成（只列模型清單，不耗生成額度）。
日誌只印「服務名稱、HTTP 狀態碼、耗時」，絕不印出網址參數、Header 或金鑰；錯誤訊息會先遮蔽任何金鑰值。
任一服務失敗時以 exit 1 結束，讓 GitHub 寄出 workflow 失敗通知；Supabase／Gemini 未設定 Secrets 時標示「略過」，不算失敗。
"""
from __future__ import annotations

import os
import sys
import time

import requests

UA = {"User-Agent": "Mozilla/5.0 (tw-stock-dashboard health check)", "Accept": "application/json"}
SECRET_ENVS = ("SUPABASE_URL", "SUPABASE_KEY", "GEMINI_API_KEY")


def _mask(text: str) -> str:
    for k in SECRET_ENVS:
        v = os.environ.get(k, "").strip()
        if v:
            text = text.replace(v, "＊＊＊")
    return text[:200]


def _http(url: str, headers: dict | None = None) -> tuple[bool, str]:
    r = requests.get(url, headers={**UA, **(headers or {})}, timeout=30)
    return r.ok, f"HTTP {r.status_code}"


def check_twse() -> tuple[bool, str]:
    return _http("https://openapi.twse.com.tw/v1/opendata/t187ap04_L")


def check_twse_rwd() -> tuple[bool, str]:
    return _http("https://www.twse.com.tw/rwd/zh/fund/T86?selectType=ALLBUT0999&response=json")


def check_tpex() -> tuple[bool, str]:
    return _http("https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading")


def check_yfinance() -> tuple[bool, str]:
    import yfinance as yf

    df = yf.Ticker("2330.TW").history(period="5d")
    return (not df.empty), f"{len(df)} 筆日 K"


def check_supabase() -> tuple[bool | None, str]:
    url, key = os.environ.get("SUPABASE_URL", "").strip().rstrip("/"), os.environ.get("SUPABASE_KEY", "").strip()
    if not url or not key:
        return None, "未設定 SUPABASE_URL／SUPABASE_KEY，略過"
    # 只呼叫 Auth 健康檢查端點（確認服務存活與金鑰有效），不讀取任何資料表
    r = requests.get(f"{url}/auth/v1/health", headers={**UA, "apikey": key}, timeout=30)
    return r.ok, f"HTTP {r.status_code}"


def check_gemini() -> tuple[bool | None, str]:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return None, "未設定 GEMINI_API_KEY，略過"
    r = requests.get("https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
                     headers={**UA, "x-goog-api-key": key}, timeout=30)  # 金鑰放 Header，不放網址
    return r.ok, f"HTTP {r.status_code}"


CHECKS = [  # (名稱, 函式, 失敗時是否讓 workflow 紅燈)
    ("證交所 OpenAPI（重大訊息）", check_twse, True),
    ("證交所網站資料（T86 三大法人）", check_twse_rwd, True),
    ("櫃買中心 OpenAPI（三大法人）", check_tpex, True),
    ("Yahoo Finance（yfinance 2330.TW）", check_yfinance, True),
    ("Supabase REST", check_supabase, True),
    ("Gemini API（模型清單）", check_gemini, True),
]


def main() -> None:
    rows, failed = [], []
    for name, fn, core in CHECKS:
        t0 = time.time()
        try:
            ok, note = fn()
        except Exception as e:  # noqa: BLE001
            ok, note = False, f"{type(e).__name__}: {_mask(str(e))}"
        ms = (time.time() - t0) * 1000
        icon = "⏭️" if ok is None else "✅" if ok else "❌"
        rows.append(f"| {icon} | {name} | {note} | {ms:,.0f} ms |")
        print(f"{icon} {name}：{note}（{ms:,.0f} ms）")
        if ok is False and core:
            failed.append(name)
    summary = "\n".join(["## 🩺 外部 API 存活健檢", "", "| 狀態 | 服務 | 結果 | 耗時 |", "|---|---|---|---|", *rows])
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as f:
            f.write(summary + "\n")
    if failed:
        print("❌ 失敗：" + "、".join(failed))
        sys.exit(1)
    print("✅ 全部通過（或未設定而略過）")


if __name__ == "__main__":
    main()
