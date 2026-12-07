"""⏳ 歷史策略回測：以本系統的量化趨勢評分做多單進出場，計入券商手續費（含退傭）與證交稅。

所有模式共用規則：訊號一律以「當日收盤後判斷、隔一個交易日開盤價成交」，避免偷看未來；
盤中觸及停損價時以 min(開盤價, 停損價) 成交。每日淨值 = 現金 ＋ 持股以收盤價扣除賣出成本後的價值。

三種模擬交易方式（MODES；以下為策略 ① 多因子評分的版本，策略 ②～④ 的對應版本見 _rule_runner／_rule_scale／_rule_accum）：
1. 方式 A：波段全進全出（原版預設）
   - 空手且評分 ≥ 買進門檻 → 隔日開盤全額買進；停損價 = 進場訊號日近 20 日最低 × 0.97
   - 評分 ≤ 賣出門檻 → 隔日開盤全數出清；盤中跌破停損價 → 全數出清
2. 方式 B：分批加減碼（50% 試單＋50% 加碼／分批止盈）
   - 空手且評分 ≥ 買進門檻 → 隔日開盤投入 50% 現金試單（停損價同上、記下第一止盈價）
   - 試單後任一天收盤評分仍 ≥ 買進門檻 → 隔日開盤投入剩餘現金加碼（每輪只加碼 1 次，部分止盈後不再加碼）
   - 盤中最高價觸及第一止盈 → 以 max(開盤價, 第一止盈) 賣出 50% 部位
   - 部分止盈前：評分 ≤ 賣出門檻 → 隔日全數出清；部分止盈後：收盤跌破 MA5（移動停利）→ 隔日全數出清
   - 任何時候盤中跌破停損價 → 全數出清
3. 方式 C：逢低訊號分批買進（分 5 等份長線累積）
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

MODE_SWING = "方式 A：波段全進全出（原版預設）"
MODE_SCALE = "方式 B：分批加減碼（50% 試單＋50% 加碼／分批止盈）"
MODE_ACCUM = "方式 C：逢低訊號分批買進（分 5 等份長線累積）"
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


def run_backtest(df: pd.DataFrame, scores: pd.Series, stops: pd.Series, capital: float,
                 buy_fn: BuyFn, sell_fn: SellFn, buy_th: int = 55, sell_th: int = 45,
                 mode: str = MODE_SWING, target_fn: TargetFn | None = None) -> dict:
    """策略 ① 多因子波段：df：日 K（Open/High/Low/Close，模式 2 需要 MA5），scores：每日趨勢評分，
    stops：每日停損價（近 20 日最低 × 0.97）。"""
    d = df.loc[scores.index]
    a = _arrays(d)
    sc, st_px = scores.to_numpy(), stops.to_numpy()
    book = _Book(capital, buy_fn, sell_fn)
    runner = {MODE_SWING: _swing, MODE_SCALE: _scale, MODE_ACCUM: _accumulate}[mode]
    equity = runner(book, d.index, a, sc, st_px, buy_th, sell_th, target_fn, capital)
    return {"mode": mode, **_finish(book, d, a, equity, capital, buy_fn, sell_fn)}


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
    held = pd.Series(0, index=d.index, dtype=float)  # 每日收盤後持股數（判斷是否避開大跌段）
    for x in book.actions:
        held.loc[x["date"]:] = x["after"]
    return {
        "capital": float(capital), "equity": eq, "bh_equity": bh, "trades": trades, "actions": book.actions, "held": held,
        "marks": [{"date": x["date"], "price": x["price"], "side": x["side"], "reason": x["action"]}
                  for x in book.actions],
        "total_return": (eq.iloc[-1] / capital - 1) * 100,
        "bh_return": (bh.iloc[-1] / capital - 1) * 100,
        "n_trades": len(trades), "win_rate": len(wins) / len(trades) * 100 if trades else None,
        "avg_win": float(np.mean(wins)) if wins else None, "avg_loss": float(np.mean(losses)) if losses else None,
        "payoff": (float(np.mean(wins)) / abs(float(np.mean(losses)))) if wins and losses and np.mean(losses) else None,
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


# =====================================================================
# 🏆 5 大交易策略 PK（②～④ 規則型策略同樣套用所選的模擬交易方式 A／B／C；⑤ 固定買進持有作為基準）
# =====================================================================
S1 = "① 多因子波段策略（原版）"
S2 = "② 月線趨勢＋8% 移動停利"
S3 = "③ RSI 超跌低接＋反彈止盈"
S4 = "④ 帶量突破 20 日新高"
S5 = "⑤ 買進持有（基準）"
STRATEGIES = [S1, S2, S3, S4, S5]
TREND_FAMILY = {S1, S2, S4}  # 順勢策略；S3 為逆勢低接

STRATEGY_RULES = {
    S1: "多因子趨勢評分（均線排列＋月線／季線＋RSI＋MACD）≥ 買進門檻買進、≤ 賣出門檻或跌破近 20 日低點 × 0.97 出場。",
    S2: "收盤站上 MA20 且 MA20 較前一日上揚 → 隔日開盤買進；收盤自持有期間最高收盤價回落超過 8% 或跌破 MA20 → 隔日開盤出場；"
        "盤中跌破進場價 −7% 硬停損。",
    S3: "RSI(14) < 30 且最低價觸及或跌破布林通道下軌（MA20 − 2σ）→ 隔日開盤買進；收盤觸及布林上軌 → 隔日開盤止盈，"
        "或盤中達進場價 +12% 止盈；盤中跌破進場價 −8% 硬停損。",
    S4: "收盤價創近 20 日收盤新高且成交量 > 前 5 日均量 1.5 倍 → 隔日開盤買進；盤中達進場價 +15% 止盈、跌破 −5% 停損，"
        "或收盤跌破 MA10 → 隔日開盤出場。",
    S5: "回測第一天開盤全額買進，持有到最後一天（以最後收盤價扣除賣出成本計算），作為比較基準。",
}

STRATEGY_RISKS = {
    S1: "多因子評分屬於順勢系統，在橫盤震盪、均線反覆糾結時，評分會在門檻附近來回，容易出現「買進後很快轉弱出場」的連續小賠；"
        "急跌時要等隔日開盤或跌破近 20 日低點才出場，跳空大跌仍可能擴大虧損。",
    S2: "月線追蹤在盤整期會頻繁站上又跌破 MA20，產生多次小額停損；8% 移動停利在高波動股票上可能過早被洗出場，錯過後段主升。",
    S3: "逆勢低接最怕「跌了還會再跌」的空頭趨勢股：RSI 超賣可能持續鈍化，接刀後觸發 −8% 停損；在單邊大多頭行情中也常抱不住、太早止盈。",
    S4: "突破追價在假突破多的盤整盤勢勝率會明顯下降，−5% 停損容易被正常震盪掃出場；遇到消息面跳空也可能停損價成交不到。",
    S5: "買進持有完全不設停損，遇到空頭或個股利空時須承受完整跌幅（見 MDD），資金長時間被套。",
}


MODE_RISKS = {
    MODE_SWING: "",
    MODE_SCALE: "分批加減碼在震盪盤容易出現「試單 → 加碼 → 停損」，加碼後虧損會放大；止盈只先賣一半，之後若急跌，剩下一半仍會回吐獲利。",
    MODE_ACCUM: "分批累積中途不停利、幾乎不停損（只有收盤低於平均成本 25% 才出場），策略原本的停損／止盈條件在此方式下不會執行；"
                "遇到長期空頭時 5 份資金會陸續套在場內，最大回撤可能接近買進持有。",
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


def _rule_runner(book, d: pd.DataFrame, a: dict, entry, close_exit, stop_pct: float | None,
                 tp_pct: float | None, entry_reason: str) -> np.ndarray:
    """方式 A（全進全出）：收盤判斷 → 隔日開盤成交；盤中先檢查硬停損（保守假設先於止盈發生）再檢查止盈。
    entry(i) → bool；close_exit(i, state) → 出場原因或 None（state 含 entry_px 與持有期間最高收盤 peak）。"""
    n, idx = len(d), d.index
    equity = np.zeros(n)
    pending, reason = None, ""
    state = {"entry_px": 0.0, "peak": 0.0}
    for i in range(n):
        day, o, h, lo, c = idx[i], a["Open"][i], a["High"][i], a["Low"][i], a["Close"][i]
        if pending == "buy" and book.shares == 0:
            if book.buy(day, o, book.cash, "全額買進", entry_reason):
                state = {"entry_px": o, "peak": o}
        elif pending == "sell" and book.shares > 0:
            book.sell(day, o, book.shares, "全數出清", reason)
        pending = None
        if book.shares > 0:
            ep = state["entry_px"]
            if stop_pct is not None and lo <= ep * (1 - stop_pct):
                book.sell(day, min(o, ep * (1 - stop_pct)), book.shares, "全數出清", f"觸發硬停損（−{stop_pct:.0%}）")
            elif tp_pct is not None and h >= ep * (1 + tp_pct):
                book.sell(day, max(o, ep * (1 + tp_pct)), book.shares, "全數出清", f"觸及止盈（+{tp_pct:.0%}）")
        if book.shares > 0:
            state["peak"] = max(state["peak"], c)
        equity[i] = book.value(c)
        if i + 1 < n:
            if book.shares == 0 and entry(i):
                pending = "buy"
            elif book.shares > 0 and (r := close_exit(i, state)):
                pending, reason = "sell", r
    return equity


def _rule_scale(book, d: pd.DataFrame, a: dict, entry, close_exit, stop_pct: float | None,
                tp_pct: float | None, entry_reason: str, target_fn: TargetFn | None) -> np.ndarray:
    """方式 B（分批加減碼）套用在規則型策略：
    進場訊號 → 隔日開盤 50% 現金試單；試單後收盤高於試單價（趨勢延續）→ 隔日投入剩餘現金加碼；
    盤中觸及止盈價（策略有 +X% 止盈用該價，否則用訊號日的系統第一止盈價）→ 先賣出一半；
    止盈後收盤跌破 MA5（移動停利）、策略本身的收盤出場條件、或盤中跌破試單價的硬停損 → 全數出清。"""
    n, idx = len(d), d.index
    equity = np.zeros(n)
    pending, reason, pending_target = None, "", None
    state = {"entry_px": 0.0, "peak": 0.0}
    stage, tp_done, target = 0, False, None
    for i in range(n):
        day, o, h, lo, c = idx[i], a["Open"][i], a["High"][i], a["Low"][i], a["Close"][i]
        if pending == "trial" and book.shares == 0:
            if book.buy(day, o, book.cash * 0.5, "50% 試單買進", entry_reason):
                state, stage, tp_done = {"entry_px": o, "peak": o}, 1, False
                target = o * (1 + tp_pct) if tp_pct is not None else pending_target
                if target is not None and target <= o:
                    target = None
        elif pending == "add" and book.shares > 0:
            if book.buy(day, o, book.cash, "50% 加碼買進", "試單後收盤高於試單價（趨勢延續）"):
                stage = 2
        elif pending == "sell" and book.shares > 0:
            book.sell(day, o, book.shares, "全數出清", reason)
        pending = None
        if book.shares > 0:
            ep = state["entry_px"]
            if stop_pct is not None and lo <= ep * (1 - stop_pct):
                book.sell(day, min(o, ep * (1 - stop_pct)), book.shares, "全數出清", f"觸發硬停損（−{stop_pct:.0%}）")
            elif not tp_done and target is not None and h >= target:
                qty = book.shares // 2 if book.shares >= 2 else book.shares
                book.sell(day, max(o, target), qty, "部分止盈賣出（50%）", f"觸及止盈價 {target:,.2f}")
                tp_done = True
        if book.shares == 0:
            stage, tp_done, target = 0, False, None
        else:
            state["peak"] = max(state["peak"], c)
        equity[i] = book.value(c)
        if i + 1 < n:
            if book.shares == 0:
                if entry(i):
                    pending = "trial"
                    pending_target = None if tp_pct is not None else (target_fn(idx[i]) if target_fn else None)
            elif r := close_exit(i, state):
                pending, reason = "sell", r
            elif tp_done and c < a["ma5"][i]:
                pending, reason = "sell", "部分止盈後跌破 MA5 移動停利"
            elif stage == 1 and not tp_done and c > state["entry_px"]:
                pending = "add"
    return equity


def _rule_accum(book, d: pd.DataFrame, a: dict, entry, entry_reason: str, capital: float) -> np.ndarray:
    """方式 C（逢低訊號分批買進）套用在規則型策略：本金分 5 等份，策略的進場訊號「新出現」（前一日沒有訊號）
    → 隔日開盤買進 1 份，兩次至少間隔 5 個交易日；中途不因策略出場條件賣出，
    只有收盤低於平均成本 25% 觸發極端停損全數出清；抱到結束日。"""
    n, idx = len(d), d.index
    equity = np.zeros(n)
    unit = capital / ACCUM_UNITS
    pending, last_buy, n_buys, prev = None, -ACCUM_GAP, 0, False
    for i in range(n):
        day, o, c = idx[i], a["Open"][i], a["Close"][i]
        if pending == "buy":
            if book.buy(day, o, unit, f"分批買進第 {n_buys + 1} 份（20%）", entry_reason):
                n_buys, last_buy = n_buys + 1, i
        elif pending == "exit" and book.shares > 0:
            book.sell(day, o, book.shares, "全數出清", f"極端停損（收盤低於平均成本 {EXTREME_STOP:.0%}）")
            n_buys = 0
        pending = None
        equity[i] = book.value(c)
        sig = bool(entry(i))
        if i + 1 < n:
            if book.shares > 0 and c <= book.avg_cost() * (1 - EXTREME_STOP):
                pending = "exit"
            elif sig and not prev and i - last_buy >= ACCUM_GAP:
                pending = "buy"
        prev = sig
    return equity


def run_strategy(name: str, df: pd.DataFrame, scores: pd.Series, stops: pd.Series, capital: float,
                 buy_fn: BuyFn, sell_fn: SellFn, buy_th: int = 55, sell_th: int = 45,
                 mode: str = MODE_SWING, target_fn: TargetFn | None = None) -> dict:
    """在與策略 ① 相同的交易日區間（scores.index）執行指定策略與模擬交易方式。df 需先經 add_rule_indicators。
    策略 ⑤ 買進持有為比較基準，不套用交易方式（固定第一天全額買進）。"""
    if name == S1:
        return {"name": name, **run_backtest(df, scores, stops, capital, buy_fn, sell_fn, buy_th, sell_th, mode, target_fn)}
    d = df.loc[scores.index]
    a = _arrays(d)
    col = {k: d[k].astype(float).to_numpy() for k in ("MA10", "MA20", "BB_UP", "BB_LO", "HIGH20C", "VOL5", "RSI", "Volume")}
    ma20_prev = df["MA20"].shift(1).loc[scores.index].astype(float).to_numpy()
    book = _Book(capital, buy_fn, sell_fn)
    c = a["Close"]
    if name == S5:
        equity = np.zeros(len(d))
        book.buy(d.index[0], a["Open"][0], book.cash, "全額買進", "回測第一天買進持有")
        for i in range(len(d)):
            equity[i] = book.value(c[i])
        return {"name": name, "mode": None, **_finish(book, d, a, equity, capital, buy_fn, sell_fn)}
    if name == S2:
        rule = dict(
            entry=lambda i: c[i] > col["MA20"][i] and col["MA20"][i] > ma20_prev[i],
            close_exit=lambda i, s: ("收盤跌破 MA20" if c[i] < col["MA20"][i]
                                     else "自波段高點回落超過 8%（移動停利）" if c[i] < s["peak"] * 0.92 else None),
            stop_pct=0.07, tp_pct=None, entry_reason="站上上揚的 MA20")
    elif name == S3:
        rule = dict(
            entry=lambda i: col["RSI"][i] < 30 and a["Low"][i] <= col["BB_LO"][i],
            close_exit=lambda i, s: "收盤觸及布林上軌（反彈止盈）" if c[i] >= col["BB_UP"][i] else None,
            stop_pct=0.08, tp_pct=0.12, entry_reason="RSI < 30 且觸及布林下軌")
    elif name == S4:
        rule = dict(
            entry=lambda i: c[i] >= col["HIGH20C"][i] and col["VOL5"][i] > 0 and col["Volume"][i] > col["VOL5"][i] * 1.5,
            close_exit=lambda i, s: "收盤跌破 MA10" if c[i] < col["MA10"][i] else None,
            stop_pct=0.05, tp_pct=0.15, entry_reason="帶量（> 5 日均量 1.5 倍）創 20 日新高")
    else:
        raise ValueError(name)
    if mode == MODE_SCALE:
        equity = _rule_scale(book, d, a, target_fn=target_fn, **rule)
    elif mode == MODE_ACCUM:
        equity = _rule_accum(book, d, a, rule["entry"], rule["entry_reason"], capital)
    else:
        equity = _rule_runner(book, d, a, **rule)
    return {"name": name, "mode": mode, **_finish(book, d, a, equity, capital, buy_fn, sell_fn)}


def worst_drawdown(eq: pd.Series) -> tuple[pd.Timestamp, pd.Timestamp, float]:
    """最大回撤的 (高點日, 低點日, 跌幅%)。"""
    dd = eq / eq.cummax() - 1
    trough = dd.idxmin()
    peak = eq.loc[:trough].idxmax()
    return peak, trough, float(dd.min() * 100)


def pick_champion(results: dict[str, dict]) -> tuple[str, str]:
    """冠軍規則：在 MDD 不比買進持有更深（容許 2 個百分點）的策略中取總報酬率最高；
    若沒有任何策略符合，改取「總報酬率 ÷ |MDD|」（報酬回撤比）最高者。回傳 (策略名稱, 選擇規則說明)。"""
    bh_mdd = results[S5]["mdd"]
    ok = {k: r for k, r in results.items() if r["mdd"] >= bh_mdd - 2}
    if ok:
        best = max(ok, key=lambda k: ok[k]["total_return"])
        return best, f"在最大回撤不比買進持有（{bh_mdd:.2f}%）更深的策略中，總報酬率最高"
    best = max(results, key=lambda k: results[k]["total_return"] / max(abs(results[k]["mdd"]), 0.01))
    return best, "所有策略回撤都比買進持有深，改取「總報酬率 ÷ 最大回撤」最高者"


def max_drawdown(eq: pd.Series) -> float:
    """最大回撤（%，負值）。"""
    peak = eq.cummax()
    return float(((eq / peak) - 1).min() * 100) if len(eq) else 0.0


# =====================================================================
# ⏳ AI 時光機盲測（Walk-Forward 無未來視角滾動模擬）
# 嚴格時間隔離：決策日 t 收盤後，只用 df.iloc[:t+1]（t 當天以前）的價格與指標做市況診斷與策略回顧；
# 選出的策略從 t+1 開盤起實際交易 WF_PERIOD 個交易日，期間每天的訊號也只用當天收盤以前的資料、隔日開盤成交。
# 所有指標（MA／RSI／布林／ATR／20 日新高）皆為只看過去的滾動計算，不含任何未來資料。
# =====================================================================
WF_PERIOD = 20     # 每 20 個交易日（約 1 個月）重新診斷並盲選一次
WF_LOOKBACK = 60   # 決策時回顧過去 60 個交易日
WF_BONUS = 8       # 策略與當下市況吻合時的加分（百分點）
WF_CASH = "⑥ 空手觀望避險"
WF_CHOICES = [S2, S4, S3, WF_CASH]
REGIME_BULL, REGIME_BURST, REGIME_RANGE, REGIME_BEAR = "多頭趨勢", "動能爆發", "區間震盪", "空頭轉弱"
WF_REGIME_PICK = {REGIME_BULL: S2, REGIME_BURST: S4, REGIME_RANGE: S3, REGIME_BEAR: WF_CASH}
WF_RULES = (f"每 {WF_PERIOD} 個交易日的決策日收盤後，只回顧過去 {WF_LOOKBACK} 個交易日：先依均線排列、近 20 日漲跌幅、"
            f"ATR 波動率與 RSI 判定市況（{'／'.join(WF_REGIME_PICK)}），再把 ②③④ 三套策略在這 {WF_LOOKBACK} 日各自回測一次；"
            f"綜合分數 = 近 {WF_LOOKBACK} 日回測報酬率（%）＋與市況吻合加 {WF_BONUS} 分（空手觀望的報酬固定為 0，"
            f"空頭轉弱時同樣加 {WF_BONUS} 分），選分數最高者執行接下來 {WF_PERIOD} 個交易日。")


def wf_prepare(df: pd.DataFrame) -> pd.DataFrame:
    """盲測需要的額外欄位：前一日 MA20、ATR14（真實波動區間 14 日平均，只用當日以前資料）。"""
    d = add_rule_indicators(df)
    d["MA20_PREV"] = d["MA20"].shift(1)
    prev_c = d["Close"].shift(1)
    tr = pd.concat([d["High"] - d["Low"], (d["High"] - prev_c).abs(), (d["Low"] - prev_c).abs()], axis=1).max(axis=1)
    d["ATR14"] = tr.rolling(14).mean()
    return d


def _rules_for(d: pd.DataFrame) -> dict[str, dict]:
    """策略 ②③④ 的方式 A（全進全出）規則，lambda 以 d 的位置索引取值（與 run_strategy 完全相同的條件）。"""
    c = d["Close"].astype(float).to_numpy()
    low = d["Low"].astype(float).to_numpy()
    col = {k: d[k].astype(float).to_numpy()
           for k in ("MA10", "MA20", "MA20_PREV", "BB_UP", "BB_LO", "HIGH20C", "VOL5", "RSI", "Volume")}
    return {
        S2: dict(entry=lambda i: c[i] > col["MA20"][i] and col["MA20"][i] > col["MA20_PREV"][i],
                 close_exit=lambda i, s: ("收盤跌破 MA20" if c[i] < col["MA20"][i]
                                          else "自波段高點回落超過 8%（移動停利）" if c[i] < s["peak"] * 0.92 else None),
                 stop_pct=0.07, tp_pct=None, entry_reason="站上上揚的 MA20"),
        S3: dict(entry=lambda i: col["RSI"][i] < 30 and low[i] <= col["BB_LO"][i],
                 close_exit=lambda i, s: "收盤觸及布林上軌（反彈止盈）" if c[i] >= col["BB_UP"][i] else None,
                 stop_pct=0.08, tp_pct=0.12, entry_reason="RSI < 30 且觸及布林下軌"),
        S4: dict(entry=lambda i: (c[i] >= col["HIGH20C"][i] and col["VOL5"][i] > 0
                                  and col["Volume"][i] > col["VOL5"][i] * 1.5),
                 close_exit=lambda i, s: "收盤跌破 MA10" if c[i] < col["MA10"][i] else None,
                 stop_pct=0.05, tp_pct=0.15, entry_reason="帶量（> 5 日均量 1.5 倍）創 20 日新高"),
    }


def wf_first_ready(d: pd.DataFrame) -> int:
    """第一個可以當決策日的位置：當天有 MA60，且往前 WF_LOOKBACK 日的回顧窗口第一天指標都已算出。"""
    need = ["MA20", "MA60", "RSI", "BB_LO", "HIGH20C", "VOL5", "MA10", "MA20_PREV", "ATR14"]
    ok = d[need].notna().all(axis=1).to_numpy()
    for t in range(WF_LOOKBACK, len(d)):
        if ok[t] and ok[t - WF_LOOKBACK]:
            return t
    return len(d)


def wf_diagnose(d: pd.DataFrame, t: int) -> dict:
    """站在位置 t 的收盤後診斷市況：只讀 d.iloc[:t+1]。"""
    h = d.iloc[: t + 1]
    row = h.iloc[-1]
    c, ma20, ma60, rsi = float(row["Close"]), float(row["MA20"]), float(row["MA60"]), float(row["RSI"])
    ma20_5 = float(h["MA20"].iloc[-6])
    ret20 = (c / float(h["Close"].iloc[-21]) - 1) * 100
    atr_pct = float(row["ATR14"]) / c * 100
    atr_avg = float((h["ATR14"] / h["Close"]).iloc[-WF_LOOKBACK - 1:].mean() * 100)
    atr_ratio = atr_pct / atr_avg if atr_avg else 1.0
    slope_up = ma20 > ma20_5
    if (c < ma60 and ma20 < ma60) or ret20 <= -10:
        regime = REGIME_BEAR
    elif c > ma20 > ma60 and ret20 >= 10 and rsi >= 60:
        regime = REGIME_BURST
    elif c > ma20 and ma20 > ma60 and slope_up:
        regime = REGIME_BULL
    else:
        regime = REGIME_RANGE
    pos = lambda v, ma, nm: f"站上 {nm}（{ma:,.2f}）" if v > ma else f"跌破 {nm}（{ma:,.2f}）"  # noqa: E731
    text = (f"收盤 {c:,.2f} 元，{pos(c, ma20, 'MA20')}、{pos(c, ma60, 'MA60')}，"
            f"MA20 {'上揚' if slope_up else '下彎'}、{'在 MA60 之上' if ma20 > ma60 else '在 MA60 之下'}；"
            f"近 20 日{'漲' if ret20 >= 0 else '跌'}幅 {ret20:+.1f}%，ATR 波動率 {atr_pct:.2f}%"
            f"（為近 {WF_LOOKBACK} 日平均的 {atr_ratio:.2f} 倍）、RSI {rsi:.0f}")
    return {"regime": regime, "text": text, "close": c, "ret20": ret20, "rsi": rsi, "atr_pct": atr_pct}


def wf_lookback_returns(d: pd.DataFrame, t: int, capital: float, buy_fn: BuyFn, sell_fn: SellFn) -> dict[str, float]:
    """站在 t 回顧 [t−60, t]：②③④ 在這段已知歷史各自回測的報酬率（%），以及同段買進持有。完全不碰 t 之後的資料。"""
    w = d.iloc[t - WF_LOOKBACK: t + 1]
    a = _arrays(w)
    out = {}
    for k, rule in _rules_for(w).items():
        eq = _rule_runner(_Book(capital, buy_fn, sell_fn), w, a, **rule)
        out[k] = (eq[-1] / capital - 1) * 100
    q, cost = buy_fn(capital, a["Open"][0])
    out["bh"] = ((capital - cost + (sell_fn(q, a["Close"][-1]) if q else 0)) / capital - 1) * 100
    return out


def wf_choose(regime: str, perf: dict[str, float]) -> tuple[str, dict[str, float]]:
    """綜合分數最高者勝出；同分時取與市況吻合的策略。"""
    pick = WF_REGIME_PICK[regime]
    score = {k: (perf[k] if k != WF_CASH else 0.0) + (WF_BONUS if k == pick else 0) for k in WF_CHOICES}
    best = max(WF_CHOICES, key=lambda k: (round(score[k], 6), k == pick))
    return best, score


def run_walk_forward(d: pd.DataFrame, start_pos: int, end_pos: int, capital: float,
                     buy_fn: BuyFn, sell_fn: SellFn) -> dict:
    """滾動盲測：d 需先經 wf_prepare；在位置 [start_pos, end_pos] 的交易日實際交易，start_pos − 1 為第一個決策日。
    同一本帳（現金＋持股）跨期延續：換策略時持股不強制賣出，改由新策略的出場規則接手（停損／止盈以原進場價計算）；
    改選空手觀望時，隔日開盤全數出清。"""
    a = _arrays(d)
    rules = _rules_for(d)
    book = _Book(capital, buy_fn, sell_fn)
    state = {"entry_px": 0.0, "peak": 0.0}
    active, pending, reason = None, None, ""
    equity, logs = [], []
    idx = d.index

    def signal(j: int):
        if active == WF_CASH:
            return ("sell", "AI 改選空手觀望避險") if book.shares > 0 else (None, "")
        rule = rules[active]
        if book.shares == 0:
            return ("buy", rule["entry_reason"]) if rule["entry"](j) else (None, "")
        r = rule["close_exit"](j, state)
        return ("sell", r) if r else (None, "")

    for k, i in enumerate(range(start_pos, end_pos + 1)):
        if k % WF_PERIOD == 0:  # 決策日 t = i − 1 收盤後：診斷＋盲選，只用 t 以前的資料
            t = i - 1
            diag = wf_diagnose(d, t)
            perf = wf_lookback_returns(d, t, capital, buy_fn, sell_fn)
            choice, score = wf_choose(diag["regime"], perf)
            if logs:
                logs[-1]["end_value"] = equity[-1]
            logs.append({"decision_day": idx[t], "first_day": idx[i], "last_day": idx[min(i + WF_PERIOD - 1, end_pos)],
                         "regime": diag["regime"], "diag": diag["text"], "perf": perf, "score": score,
                         "choice": choice, "prev": active, "start_value": equity[-1] if equity else float(capital),
                         "n_actions_before": len(book.actions)})
            active = choice
            pending, reason = signal(t)  # 新策略在決策日收盤重新判斷訊號（舊策略未成交的訊號作廢）
        day, o, h, lo, c = idx[i], a["Open"][i], a["High"][i], a["Low"][i], a["Close"][i]
        if pending == "buy" and book.shares == 0:
            if book.buy(day, o, book.cash, "全額買進", f"{active.split(' ', 1)[-1]}：{reason}"):
                state = {"entry_px": o, "peak": o}
        elif pending == "sell" and book.shares > 0:
            book.sell(day, o, book.shares, "全數出清", reason if active == WF_CASH
                      else f"{active.split(' ', 1)[-1]}：{reason}")
        pending = None
        if book.shares > 0 and active != WF_CASH:
            rule, ep = rules[active], state["entry_px"]
            sp, tp = rule["stop_pct"], rule["tp_pct"]
            name = active.split(" ", 1)[-1]
            if sp is not None and lo <= ep * (1 - sp):
                book.sell(day, min(o, ep * (1 - sp)), book.shares, "全數出清", f"{name}：觸發硬停損（−{sp:.0%}）")
            elif tp is not None and h >= ep * (1 + tp):
                book.sell(day, max(o, ep * (1 + tp)), book.shares, "全數出清", f"{name}：觸及止盈（+{tp:.0%}）")
        if book.shares > 0:
            state["peak"] = max(state["peak"], c)
        equity.append(book.value(c))
        if i < end_pos:
            pending, reason = signal(i)
    logs[-1]["end_value"] = equity[-1]
    for j, lg in enumerate(logs):
        nxt = logs[j + 1]["n_actions_before"] if j + 1 < len(logs) else len(book.actions)
        lg["n_actions"] = nxt - lg["n_actions_before"]
        lg["pnl"] = lg["end_value"] - lg["start_value"]
    dt = d.iloc[start_pos: end_pos + 1]
    res = _finish(book, dt, _arrays(dt), np.array(equity), capital, buy_fn, sell_fn)
    return {"name": "⏳ AI 時光機盲測", "mode": None, "logs": logs,
            "n_switches": sum(1 for j, lg in enumerate(logs) if j and lg["choice"] != logs[j - 1]["choice"]), **res}
