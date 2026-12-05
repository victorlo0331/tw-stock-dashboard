"""蒙地卡羅（GBM）股價模擬與多劇本推演 Prompt。

app.py 的「🎲 未來走勢模擬與全劇本推演」分頁與終端機 CLI 共用本模組，不依賴 Streamlit。

終端機用法：
    python scenarios.py 2330.TW                  # 30 日、1,000 次，輸出量化摘要
    python scenarios.py 2454.TW --days 60 --sims 2000 --zero-drift
    python scenarios.py 2330.TW --prompt         # 另外輸出可直接交給 LLM 的完整推演 Prompt
"""

from __future__ import annotations

import argparse
import json
import zlib
from urllib.parse import quote

import numpy as np
import pandas as pd
from scipy import stats

TRADING_DAYS = 252

# 四種劇本依「到期對數報酬 ÷ 期間波動 σ_T」切分（互斥、合計 100%）
#   極度樂觀：≥ +1.0σ_T｜溫和偏多：+0.3σ_T ～ +1.0σ_T｜區間震盪：±0.3σ_T 內｜悲觀回檔：≤ −0.3σ_T
BULL_SIGMA = 1.0
RANGE_SIGMA = 0.3

SCENARIO_NAMES = ["🚀 極度樂觀劇本", "📈 溫和偏多劇本", "⚖️ 區間震盪劇本", "⚠️ 悲觀回檔劇本"]


# ---------------------------------------------------------------------
# 量化模擬
# ---------------------------------------------------------------------
def estimate_params(close: pd.Series, lookback: int = TRADING_DAYS) -> dict:
    """以過去 lookback 個交易日的日對數報酬估計漂移與波動。"""
    r = np.log(close.astype(float)).diff().dropna().iloc[-lookback:]
    mu, sigma = float(r.mean()), float(r.std(ddof=1))
    return {
        "mu": mu,
        "sigma": sigma,
        "ann_return": float(np.expm1(mu * TRADING_DAYS)),
        "ann_vol": sigma * np.sqrt(TRADING_DAYS),
        "skew": float(stats.skew(r)),
        "kurtosis": float(stats.kurtosis(r)),  # 超額峰度，常態分配 = 0
        "n_obs": int(len(r)),
    }


def stable_seed(*parts) -> int:
    """同一組參數得到相同亂數，讓網頁重新整理時結果不跳動。"""
    return zlib.crc32("|".join(map(str, parts)).encode())


def simulate_gbm(s0: float, mu: float, sigma: float, days: int, n_sims: int,
                 seed: int | None = None) -> np.ndarray:
    """幾何布朗運動：ln S_{t+1} − ln S_t = μ + σZ。回傳 shape (n_sims, days + 1)，第 0 欄為現價。

    記憶體優化：使用 float32（比 float64 省一半），並以 in-place 運算避免產生多個暫存大陣列。
    """
    rng = np.random.default_rng(seed)
    z = rng.standard_normal((n_sims, days), dtype=np.float32)
    z *= np.float32(sigma)
    z += np.float32(mu)
    np.cumsum(z, axis=1, out=z)
    np.exp(z, out=z)
    z *= np.float32(s0)
    return np.hstack([np.full((n_sims, 1), s0, dtype=np.float32), z])


def compact_paths(paths: np.ndarray, n_lines: int = 50) -> dict:
    """只保留畫圖需要的資料：5 條分位數帶、n_lines 條樣本路徑、到期價格。

    5,000 次 × 90 日的完整路徑約 1.8 MB（float32），壓縮後約 40 KB，適合放進快取。
    """
    return {
        "bands": np.percentile(paths, [5, 25, 50, 75, 95], axis=0).astype(np.float32),
        "sample": paths[:n_lines].copy(),
        "final": paths[:, -1].copy(),
    }


def summarize(paths: np.ndarray, s0: float, support: float, resistance: float,
              mu: float, sigma: float) -> dict:
    final = paths[:, -1]
    days = paths.shape[1] - 1
    sigma_t = sigma * np.sqrt(days)
    pct = dict(zip(["p5", "p10", "p25", "p50", "p75", "p90", "p95"],
                   np.percentile(final, [5, 10, 25, 50, 75, 90, 95]).tolist()))

    lr = np.log(final / s0)
    hi, lo = BULL_SIGMA * sigma_t, RANGE_SIGMA * sigma_t
    masks = [lr >= hi, (lr >= lo) & (lr < hi), np.abs(lr) < lo, lr <= -lo]
    bounds = [(s0 * np.exp(hi), None), (s0 * np.exp(lo), s0 * np.exp(hi)),
              (s0 * np.exp(-lo), s0 * np.exp(lo)), (None, s0 * np.exp(-lo))]
    scenarios = [
        {"name": n, "prob": float(m.mean()), "low": b[0], "high": b[1],
         "median": float(np.median(final[m])) if m.any() else None}
        for n, m, b in zip(SCENARIO_NAMES, masks, bounds)
    ]

    path_max, path_min = paths[:, 1:].max(axis=1), paths[:, 1:].min(axis=1)
    var_price = pct["p5"]
    tail = final[final <= var_price]
    return {
        "days": days,
        "n_sims": int(paths.shape[0]),
        "s0": float(s0),
        **pct,
        "prob_up": float((final > s0).mean()),
        "prob_up_theory": float(stats.norm.cdf(mu * days / sigma_t)) if sigma_t > 0 else float(mu > 0),
        "prob_touch_resistance": float((path_max >= resistance).mean()) if resistance > s0 else 1.0,
        "prob_touch_support": float((path_min <= support).mean()) if support < s0 else 1.0,
        "prob_close_above_resistance": float((final >= resistance).mean()),
        "prob_close_below_support": float((final <= support).mean()),
        "var95_price": float(var_price),
        "var95_pct": float(var_price / s0 - 1),
        "cvar95_price": float(tail.mean()) if tail.size else float(var_price),
        "support": float(support),
        "resistance": float(resistance),
        "scenarios": scenarios,
    }


# ---------------------------------------------------------------------
# 多劇本推演 Prompt
# ---------------------------------------------------------------------
def _price(v) -> str:
    return "—" if v is None else f"{v:,.2f}"


def scenario_range_text(sc: dict) -> str:
    if sc["low"] is None:
        return f"≤ {_price(sc['high'])}"
    if sc["high"] is None:
        return f"≥ {_price(sc['low'])}"
    return f"{_price(sc['low'])} ～ {_price(sc['high'])}"


def build_scenario_prompt(name: str, symbol: str, drift_label: str, params: dict, summ: dict,
                          tech_lines: list[str] | None = None, fundamental_lines: list[str] | None = None,
                          news_titles: list[str] | None = None,
                          industry_titles: list[str] | None = None) -> str:
    s0, d = summ["s0"], summ["days"]
    bullets = lambda xs, empty: "\n".join(f"- {x}" for x in xs) if xs else f"- {empty}"  # noqa: E731
    numbered = lambda xs, empty: "\n".join(f"{i}. {x}" for i, x in enumerate(xs, 1)) if xs else empty  # noqa: E731
    sc_lines = "\n".join(
        f"- {sc['name']}：到期價 {scenario_range_text(sc)}，模擬基準機率 {sc['prob'] * 100:.1f}%"
        for sc in summ["scenarios"]
    )
    return f"""股票：{name}（{symbol}），現價 {s0:,.2f}
推演期間：未來 {d} 個交易日

【蒙地卡羅模擬結果】（幾何布朗運動 GBM，{summ['n_sims']:,} 條路徑，{drift_label}）
- 參數來源：過去 {params['n_obs']} 個交易日；年化報酬（漂移）{params['ann_return'] * 100:+.1f}%、年化波動率 {params['ann_vol'] * 100:.1f}%
- 日報酬偏態 {params['skew']:+.2f}、超額峰度 {params['kurtosis']:.2f}（峰度 > 0 代表肥尾，GBM 的常態假設可能低估極端行情）
- 到期價格分位：P5 {_price(summ['p5'])}｜P10 {_price(summ['p10'])}｜P25 {_price(summ['p25'])}｜P50 {_price(summ['p50'])}｜P75 {_price(summ['p75'])}｜P90 {_price(summ['p90'])}｜P95 {_price(summ['p95'])}
- 樂觀（前 10% 高標）≥ {_price(summ['p90'])}；基準（中位數）{_price(summ['p50'])}；悲觀（後 10% 低標）≤ {_price(summ['p10'])}
- 到期上漲機率 {summ['prob_up'] * 100:.1f}%（GBM 解析解 {summ['prob_up_theory'] * 100:.1f}%）
- 期間內觸及近 20 日壓力 {_price(summ['resistance'])} 的機率 {summ['prob_touch_resistance'] * 100:.1f}%；觸及近 20 日支撐 {_price(summ['support'])} 的機率 {summ['prob_touch_support'] * 100:.1f}%
- 95% VaR：到期最壞情況價格 {_price(summ['var95_price'])}（{summ['var95_pct'] * 100:+.1f}%）；跌破 VaR 時的平均價格（CVaR）{_price(summ['cvar95_price'])}
- 模擬劇本基準機率（依到期報酬切分，合計 100%）：
{sc_lines}

【技術面】
{bullets(tech_lines, '未提供')}

【基本面】
{bullets(fundamental_lines, '未提供')}

【最新個股新聞標題】
{numbered(news_titles, '（未取得）')}

【產業趨勢新聞標題】
{numbered(industry_titles, '（未取得）')}

請依序扮演三個角色，進行三輪推演後收斂成劇本矩陣：
- 🐂 多頭分析師：找出推升股價的催化劑與上檔空間。
- 🐻 空頭風險官：找出下行風險、估值泡沫與技術面破位訊號。
- 🌏 宏觀總經觀察家：從利率、匯率、地緣政治、資金流向與產業循環判斷大環境。

請用繁體中文，嚴格依下列格式輸出：
## 一、三方視角多輪推演
### 第 1 輪｜各自立論
（三個角色各 2～4 點，需引用上方數據或新聞）
### 第 2 輪｜交叉質詢
（每個角色至少反駁或補充另一角色的一個論點）
### 第 3 輪｜收斂共識與關鍵分歧
## 二、未來 4 種可能劇本矩陣表（未來 {d} 個交易日）
用 Markdown 表格輸出，欄位固定為：| 劇本 | 發生機率 | 價格區間 | 觸發條件 | 建議操作 |
四列依序為：
1. 🚀 極度樂觀劇本（價格區間填目標價區間）
2. 📈 溫和偏多劇本（價格區間填目標價區間）
3. ⚖️ 區間震盪劇本（價格區間填震盪價區間）
4. ⚠️ 悲觀回檔劇本（價格區間填支撐防線價；建議操作欄填停損避險策略）
規則：
- 四個發生機率加總必須等於 100%。
- 以「模擬劇本基準機率」為錨點；若依新聞、產業或總經調整，單一劇本調整幅度以 ±15 個百分點為上限，並在表格下方「機率調整說明」逐條說明調整幅度與理由。
- 價格需參考模擬分位數、支撐與壓力；表格儲存格內不可使用「|」符號。
### 機率調整說明
## 三、劇本監控清單
（哪些價格、量能、新聞或總經訊號出現，代表哪個劇本正在發生）
## 四、模型限制提醒
（GBM 假設、歷史波動外推、黑天鵝事件等）
"""


# ---------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------
def _google_news_titles(query: str, limit: int) -> list[str]:
    import feedparser

    url = f"https://news.google.com/rss/search?q={quote(query)}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    return [e.get("title", "") for e in feedparser.parse(url).entries[:limit]]


def main() -> None:
    import sys

    import yfinance as yf

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    ap = argparse.ArgumentParser(description="台股蒙地卡羅模擬與多劇本推演")
    ap.add_argument("symbol", help="股票代號，例如 2330.TW、6488.TWO；只打數字會補 .TW")
    ap.add_argument("--days", type=int, default=30, help="模擬交易日數（預設 30）")
    ap.add_argument("--sims", type=int, default=1000, help="模擬次數（預設 1000）")
    ap.add_argument("--zero-drift", action="store_true", help="零漂移：只用波動率，較保守")
    ap.add_argument("--prompt", action="store_true", help="另外輸出完整推演 Prompt（含 Google News 標題）")
    ap.add_argument("--name", default=None, help="股票中文名稱（用於新聞搜尋與 Prompt）")
    args = ap.parse_args()

    symbol = args.symbol.strip().upper()
    if "." not in symbol:
        symbol += ".TW"
    hist = yf.Ticker(symbol).history(period="2y", auto_adjust=False)
    if len(hist) < 60:
        raise SystemExit(f"查無 {symbol} 足夠的歷史資料")

    close = hist["Close"]
    recent = hist.iloc[-20:]
    support, resistance = float(recent["Low"].min()), float(recent["High"].max())
    params = estimate_params(close)
    mu = 0.0 if args.zero_drift else params["mu"]
    drift_label = "零漂移" if args.zero_drift else "歷史漂移"
    seed = stable_seed(symbol, hist.index[-1].date(), args.days, args.sims, drift_label)
    paths = simulate_gbm(float(close.iloc[-1]), mu, params["sigma"], args.days, args.sims, seed)
    summ = summarize(paths, float(close.iloc[-1]), support, resistance, mu, params["sigma"])

    print(json.dumps({"symbol": symbol, "date": str(hist.index[-1].date()), "drift": drift_label,
                      "params": params, "summary": summ}, ensure_ascii=False, indent=2, default=float))
    if args.prompt:
        name = args.name or symbol
        code = symbol.split(".")[0]
        news = _google_news_titles(f"{name} {code} when:7d", 10)
        print("\n" + "=" * 30 + " PROMPT " + "=" * 30 + "\n")
        print(build_scenario_prompt(name, symbol, drift_label, params, summ, news_titles=news))


if __name__ == "__main__":
    main()
