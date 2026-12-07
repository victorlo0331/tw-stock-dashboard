"""⏳ 歷史策略回測驗證：無未來視角滾動盲測（Walk-Forward），計入券商手續費（含退傭）與證交稅。

嚴格時間隔離：
- 每 WF_PERIOD（20）個交易日一個決策日 t；AI 只在 t 收盤後讀取 t 以前的資料（市況診斷看當天指標、
  策略回顧看 [t−60, t]），決定接下來 20 個交易日用哪一種操作方式，完全不碰 t 之後的價格或指標。
- 所有指標（MA／RSI／MACD 評分／布林／ATR／20 日新高／前 5 日均量）都是只看過去的滾動計算。
- 交易期間每天的訊號一律以「當日收盤後判斷、隔一個交易日開盤價成交」；盤中觸及停損／止盈以觸價計算
  （停損以 min(開盤價, 停損價)、止盈以 max(開盤價, 止盈價) 成交；同一天同時觸及時保守假設先停損）。
- 同一本帳（現金＋持股）一路延續：換操作方式時持股不強制賣出，改由新方式的出場規則接手；改為空手觀望則隔日開盤全數出清。
每日淨值 = 現金 ＋ 持股以收盤價扣除賣出成本後的價值。買進持有：同一起始日開盤全額買進、期末收盤價扣除賣出成本。
"""
from __future__ import annotations

from typing import Callable

import numpy as np
import pandas as pd

BuyFn = Callable[[float, float], tuple[int, int]]   # (可用現金, 價格) → (股數, 含手續費總成本)
SellFn = Callable[[int, float], int]                # (股數, 價格) → 扣手續費與證交稅後實拿

API_VERSION = 2    # 介面版本：app.py 發現已載入的舊版模組時會強制重新載入（避免熱更新沿用舊模組）
WF_PERIOD = 20     # 每 20 個交易日（約 1 個月）重新判斷一次
WF_LOOKBACK = 60   # 決策時回顧過去 60 個交易日

S1 = "多因子波段"
S2 = "月線趨勢＋8% 移動停利"
S3 = "RSI 超跌低接反彈"
S4 = "帶量突破追擊"
CASH = "空手觀望避險"
CHOICES = [S1, S2, S4, S3, CASH]
REGIME_BULL, REGIME_BURST, REGIME_RANGE, REGIME_BEAR = "多頭趨勢", "爆量起漲", "區間震盪", "空頭轉弱"
REGIME_PLAN = {REGIME_BULL: f"{S2} 或 {S1}", REGIME_BURST: S4, REGIME_RANGE: S3, REGIME_BEAR: CASH}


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
                             "pnl": None, "ret": None, "reason": reason, "cash": self.cash, "cost": cost})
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
                             "pnl": pnl, "ret": (proceeds / part - 1) * 100 if part else 0.0, "reason": reason,
                             "cash": self.cash, "proceeds": proceeds})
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


def _arrays(d: pd.DataFrame) -> dict[str, np.ndarray]:
    a = {c: d[c].astype(float).to_numpy() for c in ("Open", "High", "Low", "Close")}
    a["ma5"] = d["MA5"].astype(float).to_numpy() if "MA5" in d else a["Close"]
    return a


def _finish(book: "_Book", d: pd.DataFrame, a: dict, equity: np.ndarray, capital: float,
            buy_fn: BuyFn, sell_fn: SellFn) -> dict:
    """共用的績效結算：淨值、買進持有基準、完整交易、勝率、賺賠比、MDD、期末持有部位與每日持股。"""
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
    wins = [t["報酬率%"] for t in trades if t["pnl"] > 0]
    losses = [t["報酬率%"] for t in trades if t["pnl"] <= 0]
    return {
        "capital": float(capital), "equity": eq, "bh_equity": bh, "trades": trades, "actions": book.actions,
        "total_return": (eq.iloc[-1] / capital - 1) * 100,
        "bh_return": (bh.iloc[-1] / capital - 1) * 100,
        "n_trades": len(trades), "win_rate": len(wins) / len(trades) * 100 if trades else None,
        "avg_win": float(np.mean(wins)) if wins else None, "avg_loss": float(np.mean(losses)) if losses else None,
        "payoff": (float(np.mean(wins)) / abs(float(np.mean(losses)))) if wins and losses and np.mean(losses) else None,
        "mdd": max_drawdown(eq), "bh_mdd": max_drawdown(bh),
        "open_position": book.shares > 0, "open_trade": open_trade, "start": d.index[0], "end": d.index[-1],
        "bh_feasible": bh_qty > 0,
    }


def add_rule_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """策略 ②～④ 需要的指標（在含暖機期的完整資料上計算，避免區間開頭為空值）。"""
    d = df.copy()
    c = d["Close"]
    d["MA10"] = c.rolling(10).mean()
    if "MA20" not in d:
        d["MA20"] = c.rolling(20).mean()
    std20 = c.rolling(20).std()
    d["BB_UP"], d["BB_LO"] = d["MA20"] + 2 * std20, d["MA20"] - 2 * std20
    d["HIGH20C"] = c.rolling(20).max()                      # 含當日的近 20 日最高收盤價
    d["VOL5"] = d["Volume"].shift(1).rolling(5).mean()      # 前 5 日均量（不含當日）
    return d


def wf_prepare(df: pd.DataFrame, scores: pd.Series, stops: pd.Series) -> pd.DataFrame:
    """盲測用欄位：策略規則指標、前一日 MA20、ATR14，以及多因子評分 SCORE 與停損價 STOP（沒有值的日子為 NaN）。"""
    d = add_rule_indicators(df)
    d["MA20_PREV"] = d["MA20"].shift(1)
    prev_c = d["Close"].shift(1)
    tr = pd.concat([d["High"] - d["Low"], (d["High"] - prev_c).abs(), (d["Low"] - prev_c).abs()], axis=1).max(axis=1)
    d["ATR14"] = tr.rolling(14).mean()
    d["SCORE"] = scores.reindex(d.index)
    d["STOP"] = stops.reindex(d.index)
    return d


def _rules_for(d: pd.DataFrame, buy_th: int, sell_th: int) -> dict[str, dict]:
    """各操作方式的進出場規則（以 d 的位置索引取值，只讀當天的值）。
    stop：買進時的停損價 = f(訊號日 i, 進場價)；tp_pct：盤中止盈百分比。"""
    c = d["Close"].astype(float).to_numpy()
    low = d["Low"].astype(float).to_numpy()
    col = {k: d[k].astype(float).to_numpy() for k in
           ("MA10", "MA20", "MA20_PREV", "BB_UP", "BB_LO", "HIGH20C", "VOL5", "RSI", "Volume", "SCORE", "STOP")}
    return {
        S1: dict(entry=lambda i: col["SCORE"][i] >= buy_th,
                 close_exit=lambda i, s: "評分轉弱（≤ 賣出門檻）" if col["SCORE"][i] <= sell_th else None,
                 stop=lambda i, ep: col["STOP"][i], stop_label="跌破近 20 日低點 × 0.97", tp_pct=None,
                 entry_reason=f"多因子評分 ≥ {buy_th}"),
        S2: dict(entry=lambda i: c[i] > col["MA20"][i] and col["MA20"][i] > col["MA20_PREV"][i],
                 close_exit=lambda i, s: ("收盤跌破 MA20" if c[i] < col["MA20"][i]
                                          else "自波段高點回落超過 8%（移動停利）" if c[i] < s["peak"] * 0.92 else None),
                 stop=lambda i, ep: ep * 0.93, stop_label="−7% 硬停損", tp_pct=None, entry_reason="站上上揚的 MA20"),
        S3: dict(entry=lambda i: col["RSI"][i] < 30 and low[i] <= col["BB_LO"][i],
                 close_exit=lambda i, s: "收盤觸及布林上軌（反彈止盈）" if c[i] >= col["BB_UP"][i] else None,
                 stop=lambda i, ep: ep * 0.92, stop_label="−8% 硬停損", tp_pct=0.12, entry_reason="RSI < 30 且觸及布林下軌"),
        S4: dict(entry=lambda i: (c[i] >= col["HIGH20C"][i] and col["VOL5"][i] > 0
                                  and col["Volume"][i] > col["VOL5"][i] * 1.5),
                 close_exit=lambda i, s: "收盤跌破 MA10" if c[i] < col["MA10"][i] else None,
                 stop=lambda i, ep: ep * 0.95, stop_label="−5% 硬停損", tp_pct=0.15,
                 entry_reason="帶量（> 5 日均量 1.5 倍）創 20 日新高"),
    }


def wf_first_ready(d: pd.DataFrame) -> int:
    """第一個可以當決策日的位置：當天與回顧窗口第一天（t−60）的指標、評分都已算出。"""
    need = ["MA20", "MA60", "RSI", "BB_LO", "HIGH20C", "VOL5", "MA10", "MA20_PREV", "ATR14", "SCORE", "STOP"]
    ok = d[need].notna().all(axis=1).to_numpy()
    for t in range(WF_LOOKBACK, len(d)):
        if ok[t] and ok[t - WF_LOOKBACK]:
            return t
    return len(d)


def wf_diagnose(d: pd.DataFrame, t: int) -> dict:
    """站在位置 t 的收盤後診斷市況：只讀 d.iloc[:t+1]（均線排列、趨勢強度、ATR 波動率、RSI 位階、量能）。"""
    h = d.iloc[: t + 1]
    row = h.iloc[-1]
    c, ma20, ma60, rsi = float(row["Close"]), float(row["MA20"]), float(row["MA60"]), float(row["RSI"])
    slope_up = ma20 > float(h["MA20"].iloc[-6])
    ret20 = (c / float(h["Close"].iloc[-21]) - 1) * 100
    atr_pct = float(row["ATR14"]) / c * 100
    atr_avg = float((h["ATR14"] / h["Close"]).iloc[-WF_LOOKBACK - 1:].mean() * 100)
    atr_ratio = atr_pct / atr_avg if atr_avg else 1.0
    vol_ratio = float(h["Volume"].iloc[-5:].mean() / h["Volume"].iloc[-WF_LOOKBACK - 1:].mean())
    if (c < ma60 and ma20 < ma60) or ret20 <= -10:
        regime = REGIME_BEAR
    elif c > ma20 > ma60 and ret20 >= 10 and rsi >= 60 and vol_ratio >= 1.3:
        regime = REGIME_BURST
    elif c > ma20 and ma20 > ma60 and slope_up:
        regime = REGIME_BULL
    else:
        regime = REGIME_RANGE
    pos = lambda ma, nm: f"站上 {nm}（{ma:,.2f}）" if c > ma else f"跌破 {nm}（{ma:,.2f}）"  # noqa: E731
    text = (f"收盤 {c:,.2f} 元，{pos(ma20, 'MA20')}、{pos(ma60, 'MA60')}，MA20 {'上揚' if slope_up else '下彎'}且"
            f"{'在 MA60 之上' if ma20 > ma60 else '在 MA60 之下'}；近 20 日{'漲' if ret20 >= 0 else '跌'}幅 {ret20:+.1f}%，"
            f"ATR 波動率 {atr_pct:.2f}%（近 {WF_LOOKBACK} 日平均的 {atr_ratio:.2f} 倍），RSI {rsi:.0f}，"
            f"近 5 日均量為近 {WF_LOOKBACK} 日均量的 {vol_ratio:.2f} 倍")
    return {"regime": regime, "text": text}


class _Sim:
    """逐日撮合：同一本帳跨期延續，依每段指定的操作方式執行（訊號收盤判斷 → 隔日開盤成交）。"""

    def __init__(self, d: pd.DataFrame, rules: dict, book: _Book):
        self.d, self.a, self.idx, self.rules, self.book = d, _arrays(d), d.index, rules, book
        self.state = {"entry_px": 0.0, "peak": 0.0, "stop": None}
        self.active, self.pending, self.reason, self.pstop = None, None, "", None
        self.equity: list[float] = []

    def _signal(self, j: int) -> None:
        b, self.pending, self.reason, self.pstop = self.book, None, "", None
        if self.active == CASH:
            if b.shares > 0:
                self.pending, self.reason = "sell", "改為空手觀望避險"
            return
        rule = self.rules[self.active]
        if b.shares == 0:
            if rule["entry"](j):
                self.pending, self.reason, self.pstop = "buy", rule["entry_reason"], j
        elif r := rule["close_exit"](j, self.state):
            self.pending, self.reason = "sell", r

    def switch(self, choice: str, t: int) -> None:
        """決策日 t 收盤後改用 choice：持股交給新方式的停損規則接手，並用新方式重新判斷 t 的訊號（舊訊號作廢）。"""
        self.active = choice
        if self.book.shares > 0 and choice != CASH:
            self.state["stop"] = self.rules[choice]["stop"](t, self.state["entry_px"])
        self._signal(t)

    def run(self, lo: int, hi: int, last: bool) -> None:
        a, b, st = self.a, self.book, self.state
        tag = lambda s: f"{self.active}：{s}" if self.active != CASH else s  # noqa: E731
        for i in range(lo, hi + 1):
            day, o, h, low, c = self.idx[i], a["Open"][i], a["High"][i], a["Low"][i], a["Close"][i]
            if self.pending == "buy" and b.shares == 0:
                if b.buy(day, o, b.cash, "全額買進", tag(self.reason)):
                    stop = self.rules[self.active]["stop"](self.pstop, o)
                    self.state = st = {"entry_px": o, "peak": o, "stop": stop if stop == stop else None}
            elif self.pending == "sell" and b.shares > 0:
                b.sell(day, o, b.shares, "全數出清", tag(self.reason))
            self.pending = None
            if b.shares > 0 and self.active != CASH:
                rule = self.rules[self.active]
                tp = rule["tp_pct"]
                if st["stop"] is not None and low <= st["stop"]:
                    b.sell(day, min(o, st["stop"]), b.shares, "全數出清", tag(f"觸發停損（{rule['stop_label']}）"))
                elif tp is not None and h >= st["entry_px"] * (1 + tp):
                    b.sell(day, max(o, st["entry_px"] * (1 + tp)), b.shares, "全數出清", tag(f"觸及止盈（+{tp:.0%}）"))
            if b.shares > 0:
                st["peak"] = max(st["peak"], c)
            self.equity.append(b.value(c))
            if i < hi or not last:
                self._signal(i)


def wf_lookback_return(d: pd.DataFrame, rules: dict, choice: str, t: int, capital: float,
                       buy_fn: BuyFn, sell_fn: SellFn) -> float:
    """站在 t 回顧 [t−60, t]：該操作方式在這段「已知歷史」的報酬率（%）。不碰 t 之後的資料。"""
    sim = _Sim(d, rules, _Book(capital, buy_fn, sell_fn))
    sim.switch(choice, t - WF_LOOKBACK)
    sim.run(t - WF_LOOKBACK + 1, t, last=True)
    return (sim.equity[-1] / capital - 1) * 100


def run_walk_forward(d: pd.DataFrame, start_pos: int, end_pos: int, capital: float, buy_fn: BuyFn, sell_fn: SellFn,
                     buy_th: int = 55, sell_th: int = 45) -> dict:
    """滾動盲測：d 需先經 wf_prepare；在位置 [start_pos, end_pos] 實際交易，start_pos − 1 為第一個決策日。"""
    rules = _rules_for(d, buy_th, sell_th)
    book = _Book(capital, buy_fn, sell_fn)
    sim = _Sim(d, rules, book)
    logs = []
    for lo in range(start_pos, end_pos + 1, WF_PERIOD):
        hi, t = min(lo + WF_PERIOD - 1, end_pos), lo - 1
        diag = wf_diagnose(d, t)
        regime, why = diag["regime"], ""
        if regime == REGIME_BULL:  # 多頭：比較兩種順勢方式在過去 60 日的表現，取較佳者
            p1 = wf_lookback_return(d, rules, S1, t, capital, buy_fn, sell_fn)
            p2 = wf_lookback_return(d, rules, S2, t, capital, buy_fn, sell_fn)
            choice = S1 if p1 > p2 else S2
            why = f"；過去 {WF_LOOKBACK} 日回顧：{S2} {p2:+.1f}%、{S1} {p1:+.1f}%，取較佳者"
        else:
            choice = REGIME_PLAN[regime]
        start_value = sim.equity[-1] if sim.equity else float(capital)
        n0 = len(book.actions)
        sim.switch(choice, t)
        sim.run(lo, hi, last=hi == end_pos)
        logs.append({"decision_day": d.index[t], "first_day": d.index[lo], "last_day": d.index[hi], "regime": regime,
                     "basis": f"{diag['text']} → 判定為【{regime}】{why}", "choice": choice,
                     "start_value": start_value, "end_value": sim.equity[-1], "pnl": sim.equity[-1] - start_value,
                     "actions": book.actions[n0:]})
    dt = d.iloc[start_pos: end_pos + 1]
    res = _finish(book, dt, _arrays(dt), np.array(sim.equity), capital, buy_fn, sell_fn)
    return {"logs": logs, "n_switches": sum(1 for j in range(1, len(logs)) if logs[j]["choice"] != logs[j - 1]["choice"]),
            **res}


def max_drawdown(eq: pd.Series) -> float:
    """最大回撤（%，負值）。"""
    peak = eq.cummax()
    return float(((eq / peak) - 1).min() * 100) if len(eq) else 0.0

