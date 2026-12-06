"""⏳ 歷史策略回測：以本系統的量化趨勢評分做多單進出場，計入券商手續費（含退傭）與證交稅。

所有模式共用規則：訊號一律以「當日收盤後判斷、隔一個交易日開盤價成交」，避免偷看未來；
盤中觸及停損價時以 min(開盤價, 停損價) 成交。每日淨值 = 現金 ＋ 持股以收盤價扣除賣出成本後的價值。

三種模擬交易方式（MODES）：
1. 波段全進全出（原版策略）
   - 空手且評分 ≥ 買進門檻 → 隔日開盤全額買進；停損價 = 進場訊號日近 20 日最低 × 0.97
   - 評分 ≤ 賣出門檻 → 隔日開盤全數出清；盤中跌破停損價 → 全數出清
2. 分批加減碼（50% 試單＋50% 加碼／分批止盈）
   - 空手且評分 ≥ 買進門檻 → 隔日開盤投入 50% 現金試單（停損價同上、記下第一止盈價）
   - 試單後任一天收盤評分仍 ≥ 買進門檻 → 隔日開盤投入剩餘現金加碼（每輪只加碼 1 次，部分止盈後不再加碼）
   - 盤中最高價觸及第一止盈 → 以 max(開盤價, 第一止盈) 賣出 50% 部位
   - 部分止盈前：評分 ≤ 賣出門檻 → 隔日全數出清；部分止盈後：收盤跌破 MA5（移動停利）→ 隔日全數出清
   - 任何時候盤中跌破停損價 → 全數出清
3. 逢低訊號分批買進（長線累積股數）
   - 資金分 5 等份；出現「買進訊號」（評分由 < 門檻轉為 ≥ 門檻）或「回測支撐訊號」
     （收盤在近 20 日最低價 ~ +3% 內且收紅 K，前一日不是支撐訊號）→ 隔日開盤買進 1 份；兩次買進至少間隔 5 個交易日
   - 中途不因評分轉弱賣出；只有收盤價低於平均成本 25% 時觸發「極端停損」隔日全數出清，之後仍可繼續分批買進
   - 抱到結束日，以最後收盤價計算總市值與報酬率
Buy & Hold：同一起始日開盤全部買進、期末收盤價扣除賣出成本。
"""
from __future__ import annotations

from typing import Callable

import numpy as np
import pandas as pd

BuyFn = Callable[[float, float], tuple[int, int]]   # (可用現金, 價格) → (股數, 含手續費總成本)
SellFn = Callable[[int, float], int]                # (股數, 價格) → 扣手續費與證交稅後實拿
TargetFn = Callable[[pd.Timestamp], "float | None"]  # 訊號日 → 第一止盈價

MODE_SWING = "波段全進全出（原版策略）"
MODE_SCALE = "分批加減碼（50% 試單＋50% 加碼／分批止盈）"
MODE_ACCUM = "逢低訊號分批買進（長線累積股數）"
MODES = [MODE_SWING, MODE_SCALE, MODE_ACCUM]

ACCUM_UNITS = 5            # 長線累積：資金分幾等份
ACCUM_GAP = 5              # 長線累積：兩次買進至少間隔幾個交易日
ACCUM_SUPPORT_BAND = 1.03  # 回測支撐：收盤 ≤ 近 20 日最低 × 1.03
EXTREME_STOP = 0.25        # 長線累積：收盤低於平均成本 25% → 極端停損


class _Book:
    """部位帳本：記錄每一筆買賣動作、平均成本（含買進手續費）與完整一輪（買進到全數出清）的損益。"""

    def __init__(self, capital: float, buy_fn: BuyFn, sell_fn: SellFn):
        self.cash, self.buy_fn, self.sell_fn = float(capital), buy_fn, sell_fn
        self.shares, self.basis = 0, 0.0
        self.actions: list[dict] = []
        self.trades: list[dict] = []
        self._new_round()

    def _new_round(self) -> None:
        self.first_day, self.first_px, self.round_pnl, self.round_cost, self.round_qty = None, 0.0, 0.0, 0.0, 0

    def buy(self, day, px: float, budget: float, action: str, reason: str) -> bool:
        qty, cost = self.buy_fn(min(budget, self.cash), px)
        if qty <= 0:
            return False
        self.cash -= cost
        self.shares += qty
        self.basis += cost
        if self.first_day is None:
            self.first_day, self.first_px = day, px
        self.round_cost += cost
        self.round_qty += qty
        self.actions.append({"date": day, "action": action, "side": "buy", "price": px, "qty": qty,
                             "after": self.shares, "avg": self.basis / self.shares, "first": self.first_day,
                             "pnl": None, "ret": None, "reason": reason})
        return True

    def sell(self, day, px: float, qty: int, action: str, reason: str) -> None:
        qty = min(qty, self.shares)
        if qty <= 0:
            return
        avg = self.basis / self.shares
        proceeds = self.sell_fn(qty, px)
        part = self.basis * qty / self.shares
        pnl = proceeds - part
        self.cash += proceeds
        self.basis -= part
        self.shares -= qty
        self.round_pnl += pnl
        self.actions.append({"date": day, "action": action, "side": "sell", "price": px, "qty": qty,
                             "after": self.shares, "avg": avg, "first": self.first_day,
                             "pnl": pnl, "ret": (proceeds / part - 1) * 100 if part else 0.0, "reason": reason})
        if self.shares == 0:  # 一輪結束：記錄一筆完整交易（勝率與交易次數以此計算）
            self.basis = 0.0
            self.trades.append({"進場日": self.first_day, "進場價": self.first_px, "出場日": day, "出場價": px,
                                "股數": self.round_qty, "出場原因": reason, "pnl": self.round_pnl,
                                "報酬率%": self.round_pnl / self.round_cost * 100 if self.round_cost else 0.0})
            self._new_round()

    def value(self, px: float) -> float:
        return self.cash + (self.sell_fn(self.shares, px) if self.shares else 0)

    def avg_cost(self) -> float:
        return self.basis / self.shares if self.shares else 0.0


def run_backtest(df: pd.DataFrame, scores: pd.Series, stops: pd.Series, capital: float,
                 buy_fn: BuyFn, sell_fn: SellFn, buy_th: int = 55, sell_th: int = 45,
                 mode: str = MODE_SWING, target_fn: TargetFn | None = None) -> dict:
    """df：日 K（Open/High/Low/Close，模式 2 需要 MA5），scores：每日趨勢評分，stops：每日停損價（近 20 日最低 × 0.97）。"""
    d = df.loc[scores.index]
    a = {c: d[c].astype(float).to_numpy() for c in ("Open", "High", "Low", "Close")}
    a["ma5"] = d["MA5"].astype(float).to_numpy() if "MA5" in d else a["Close"]
    sc, st_px = scores.to_numpy(), stops.to_numpy()
    book = _Book(capital, buy_fn, sell_fn)
    runner = {MODE_SWING: _swing, MODE_SCALE: _scale, MODE_ACCUM: _accumulate}[mode]
    equity = runner(book, d.index, a, sc, st_px, buy_th, sell_th, target_fn, capital)

    closes = a["Close"]
    open_trade = None
    if book.shares > 0:  # 期末仍持有：以最後收盤價扣除賣出成本估算（只供明細表顯示）
        value = sell_fn(book.shares, closes[-1])
        open_trade = {"進場日": book.first_day, "進場價": book.first_px, "估算日": d.index[-1],
                      "估算價": closes[-1], "股數": book.shares, "avg": book.avg_cost(),
                      "pnl": value - book.basis, "報酬率%": (value / book.basis - 1) * 100 if book.basis else 0.0}

    bh_qty, bh_cost = buy_fn(capital, a["Open"][0])
    bh_cash = capital - bh_cost
    bh = pd.Series([bh_cash + (sell_fn(bh_qty, c) if bh_qty else 0) for c in closes], index=d.index)
    eq = pd.Series(equity, index=d.index)
    trades = book.trades
    wins = sum(1 for t in trades if t["pnl"] > 0)
    return {
        "mode": mode, "equity": eq, "bh_equity": bh, "trades": trades, "actions": book.actions,
        "marks": [{"date": x["date"], "price": x["price"], "side": x["side"], "reason": x["action"]}
                  for x in book.actions],
        "total_return": (eq.iloc[-1] / capital - 1) * 100,
        "bh_return": (bh.iloc[-1] / capital - 1) * 100,
        "n_trades": len(trades), "win_rate": wins / len(trades) * 100 if trades else None,
        "mdd": max_drawdown(eq), "bh_mdd": max_drawdown(bh),
        "open_position": book.shares > 0, "open_trade": open_trade, "start": d.index[0], "end": d.index[-1],
        "bh_feasible": bh_qty > 0,
    }


def _swing(book, idx, a, sc, st_px, buy_th, sell_th, target_fn, capital) -> np.ndarray:
    """① 波段全進全出（原版策略，進出場邏輯與舊版完全相同）。"""
    n = len(idx)
    equity = np.zeros(n)
    stop, pending, pending_stop = None, None, None
    for i in range(n):
        day, o = idx[i], a["Open"][i]
        if pending == "buy" and book.shares == 0:
            if book.buy(day, o, book.cash, "全額買進", "評分 ≥ 買進門檻"):
                stop = pending_stop
        elif pending == "sell" and book.shares > 0:
            book.sell(day, o, book.shares, "全數出清", "評分轉弱（≤ 賣出門檻）")
        pending = None
        if book.shares > 0 and stop is not None and a["Low"][i] <= stop:
            book.sell(day, min(o, stop), book.shares, "全數出清", "觸發停損")
        equity[i] = book.value(a["Close"][i])
        if i + 1 < n:
            if book.shares == 0 and sc[i] >= buy_th:
                pending, pending_stop = "buy", st_px[i]
            elif book.shares > 0 and sc[i] <= sell_th:
                pending = "sell"
    return equity


def _scale(book, idx, a, sc, st_px, buy_th, sell_th, target_fn, capital) -> np.ndarray:
    """② 分批加減碼：50% 試單 → 50% 加碼 → 觸及第一止盈賣 50% → 剩餘部位跌破 MA5 移動停利或停損出清。"""
    n = len(idx)
    equity = np.zeros(n)
    stop = target = None
    stage, tp_done = 0, False  # stage：0 空手、1 已試單、2 已加碼
    pending, pending_stop, pending_target, exit_reason = None, None, None, ""
    for i in range(n):
        day, o = idx[i], a["Open"][i]
        if pending == "trial" and book.shares == 0:
            if book.buy(day, o, book.cash * 0.5, "50% 試單買進", "評分 ≥ 買進門檻"):
                stage, tp_done, stop, target = 1, False, pending_stop, pending_target
        elif pending == "add" and book.shares > 0:
            if book.buy(day, o, book.cash, "50% 加碼買進", "試單後趨勢持續多頭（評分仍 ≥ 買進門檻）"):
                stage = 2
        elif pending == "exit" and book.shares > 0:
            book.sell(day, o, book.shares, "全數出清", exit_reason)
        pending = None

        if book.shares > 0 and stop is not None and a["Low"][i] <= stop:
            book.sell(day, min(o, stop), book.shares, "全數出清", "觸發停損")
        elif book.shares > 0 and not tp_done and target and a["High"][i] >= target:
            qty = book.shares // 2 if book.shares >= 2 else book.shares
            book.sell(day, max(o, target), qty, "部分止盈賣出（50%）", f"觸及第一止盈 {target:,.2f}")
            tp_done = True
        if book.shares == 0:
            stage, tp_done, stop, target = 0, False, None, None
        equity[i] = book.value(a["Close"][i])

        if i + 1 < n:
            if book.shares == 0:
                if sc[i] >= buy_th:
                    pending, pending_stop = "trial", st_px[i]
                    pending_target = target_fn(idx[i]) if target_fn else None
            elif tp_done:
                if a["Close"][i] < a["ma5"][i]:
                    pending, exit_reason = "exit", "部分止盈後跌破 MA5 移動停利"
            elif sc[i] <= sell_th:
                pending, exit_reason = "exit", "評分轉弱（≤ 賣出門檻）"
            elif stage == 1 and sc[i] >= buy_th:
                pending = "add"
    return equity


def _accumulate(book, idx, a, sc, st_px, buy_th, sell_th, target_fn, capital) -> np.ndarray:
    """③ 逢低訊號分批買進：每次買進訊號或回測支撐訊號買 1 份（20% 資金），只在極端停損時出清，抱到結束日。"""
    n = len(idx)
    equity = np.zeros(n)
    unit = capital / ACCUM_UNITS
    pending, reason, last_buy, n_buys = None, "", -ACCUM_GAP, 0
    prev_buy_sig = prev_sup = False
    for i in range(n):
        day, o, c = idx[i], a["Open"][i], a["Close"][i]
        if pending == "buy":
            if book.buy(day, o, unit, f"分批買進第 {n_buys + 1} 份（20%）", reason):
                n_buys, last_buy = n_buys + 1, i
        elif pending == "exit" and book.shares > 0:
            book.sell(day, o, book.shares, "全數出清", f"極端停損（收盤低於平均成本 {EXTREME_STOP:.0%}）")
        pending = None
        equity[i] = book.value(c)

        support = st_px[i] / 0.97  # 近 20 日最低價
        buy_sig = sc[i] >= buy_th
        sup = support <= c <= support * ACCUM_SUPPORT_BAND and c > o
        if i + 1 < n:
            if book.shares > 0 and c <= book.avg_cost() * (1 - EXTREME_STOP):
                pending = "exit"
            elif i - last_buy >= ACCUM_GAP and ((buy_sig and not prev_buy_sig) or (sup and not prev_sup)):
                pending = "buy"
                reason = ("買進訊號（評分升破買進門檻）" if buy_sig and not prev_buy_sig
                          else "回測支撐訊號（近 20 日低點附近收紅 K）")
        prev_buy_sig, prev_sup = buy_sig, sup
    return equity


def max_drawdown(eq: pd.Series) -> float:
    """最大回撤（%，負值）。"""
    peak = eq.cummax()
    return float(((eq / peak) - 1).min() * 100) if len(eq) else 0.0
