"""⏳ 歷史策略回測：以本系統的量化趨勢評分做多單進出場，計入券商手續費（含退傭）與證交稅。

規則（全部以「訊號日收盤後判斷、隔一個交易日開盤價成交」，避免偷看未來）：
- 空手且趨勢評分 ≥ 買進門檻 → 隔日開盤以全部資金買進（整股＋零股，扣手續費）
- 持有中：
  - 當日最低價觸及停損價（進場訊號日的近 20 日支撐 × 0.97）→ 以 min(開盤價, 停損價) 停損出場
  - 趨勢評分 ≤ 賣出門檻 → 隔日開盤賣出
- 期末仍持有時，以最後收盤價扣除賣出成本計算淨值（不計為一筆已完成交易）
Buy & Hold：同一起始日開盤全部買進、期末收盤價扣除賣出成本。
"""
from __future__ import annotations

from typing import Callable

import numpy as np
import pandas as pd

BuyFn = Callable[[float, float], tuple[int, int]]   # (可用現金, 價格) → (股數, 含手續費總成本)
SellFn = Callable[[int, float], int]                # (股數, 價格) → 扣手續費與證交稅後實拿


def run_backtest(df: pd.DataFrame, scores: pd.Series, stops: pd.Series, capital: float,
                 buy_fn: BuyFn, sell_fn: SellFn, buy_th: int = 55, sell_th: int = 45) -> dict:
    """df：日 K（Open/High/Low/Close），scores：每日趨勢評分，stops：每日的停損價（近 20 日支撐 × 0.97）。"""
    d = df.loc[scores.index]
    opens, highs, lows, closes = (d[c].astype(float).to_numpy() for c in ("Open", "High", "Low", "Close"))
    sc, st_px = scores.to_numpy(), stops.to_numpy()
    n = len(d)
    cash, shares, stop = float(capital), 0, None
    entry_cost, entry_date, entry_px = 0, None, 0.0
    pending = None  # 隔日開盤要執行的動作："buy"／"sell"
    pending_stop = None
    equity = np.zeros(n)
    trades, marks = [], []

    for i in range(n):
        day = d.index[i]
        if pending == "buy" and shares == 0:
            qty, cost = buy_fn(cash, opens[i])
            if qty > 0:
                shares, cash = qty, cash - cost
                entry_cost, entry_date, entry_px = cost, day, opens[i]
                stop = pending_stop
                marks.append({"date": day, "price": opens[i], "side": "buy"})
        elif pending == "sell" and shares > 0:
            cash, shares = _close(trades, marks, cash, shares, opens[i], day, "評分轉弱", sell_fn,
                                  entry_cost, entry_date, entry_px)
        pending = None

        if shares > 0 and stop is not None and lows[i] <= stop:  # 盤中觸及停損
            px = min(opens[i], stop)
            cash, shares = _close(trades, marks, cash, shares, px, day, "觸及停損", sell_fn,
                                  entry_cost, entry_date, entry_px)

        equity[i] = cash + (sell_fn(shares, closes[i]) if shares else 0)

        if i + 1 < n:
            if shares == 0 and sc[i] >= buy_th:
                pending, pending_stop = "buy", st_px[i]
            elif shares > 0 and sc[i] <= sell_th:
                pending = "sell"

    # 期末仍持有：只供明細表顯示（以最後收盤價扣除賣出成本估算），不影響策略與報酬計算
    open_trade = None
    if shares > 0:
        value = sell_fn(shares, closes[-1])
        open_trade = {"進場日": entry_date, "進場價": entry_px, "估算日": d.index[-1], "估算價": closes[-1],
                      "股數": shares, "pnl": value - entry_cost,
                      "報酬率%": (value / entry_cost - 1) * 100 if entry_cost else 0.0}

    # Buy & Hold
    bh_qty, bh_cost = buy_fn(capital, opens[0])
    bh_cash = capital - bh_cost
    bh_equity = np.array([bh_cash + (sell_fn(bh_qty, c) if bh_qty else 0) for c in closes])

    eq = pd.Series(equity, index=d.index)
    bh = pd.Series(bh_equity, index=d.index)
    wins = sum(1 for t in trades if t["pnl"] > 0)
    return {
        "equity": eq, "bh_equity": bh, "trades": trades, "marks": marks,
        "total_return": (eq.iloc[-1] / capital - 1) * 100,
        "bh_return": (bh.iloc[-1] / capital - 1) * 100,
        "n_trades": len(trades), "win_rate": wins / len(trades) * 100 if trades else None,
        "mdd": max_drawdown(eq), "bh_mdd": max_drawdown(bh),
        "open_position": shares > 0, "open_trade": open_trade, "start": d.index[0], "end": d.index[-1],
        "bh_feasible": bh_qty > 0,
    }


def _close(trades, marks, cash, shares, px, day, reason, sell_fn, entry_cost, entry_date, entry_px):
    proceeds = sell_fn(shares, px)
    trades.append({"進場日": entry_date, "進場價": entry_px, "出場日": day, "出場價": px, "股數": shares,
                   "出場原因": reason, "pnl": proceeds - entry_cost,
                   "報酬率%": (proceeds / entry_cost - 1) * 100 if entry_cost else 0.0})
    marks.append({"date": day, "price": px, "side": "sell", "reason": reason})
    return cash + proceeds, 0


def max_drawdown(eq: pd.Series) -> float:
    """最大回撤（%，負值）。"""
    peak = eq.cummax()
    return float(((eq / peak) - 1).min() * 100) if len(eq) else 0.0
