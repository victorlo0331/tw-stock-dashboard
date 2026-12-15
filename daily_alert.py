"""📊 每日盤後自動巡檢 ＋ Gmail 戰報推播（由 GitHub Actions 排程執行，也可本機手動執行）。

環境變數（金鑰一律從環境變數／GitHub Secrets 讀取，不寫死在程式碼中）：
- SUPABASE_URL／SUPABASE_KEY  Supabase 雲端資料庫（選用）：優先讀取 user_portfolios 中該使用者的真實持股
- PORTFOLIO_EMAIL     選用，要讀取哪個 Email 的雲端持股（預設同 GMAIL_USER，需與網站登入 Email 相同）
- WATCHLIST           雲端沒有持股時的巡檢清單，逗號分隔（未設定時用雲端自選股，再沒有則用預設
                      2330.TW,2317.TW,2454.TW,0050.TW；只寫代號時預設上市 .TW）
- GEMINI_API_KEY      Gemini API Key（未設定或全部模型失敗時，改由本地量化規則引擎產生完整戰報）
- GEMINI_MODEL        選用，指定時排在模型輪換名單最前面
- ANTHROPIC_API_KEY   選用，有設定時 Gemini 全部失敗才改用 Claude 備援（依用量計費）
- GMAIL_USER          寄件與收件 Gmail 帳號
- GMAIL_APP_PASSWORD  Gmail 應用程式密碼（需開啟兩步驟驗證後產生）
- MAIL_TO             選用，收件人（預設同 GMAIL_USER）
- FORCE_SEND          設為 1 時，非交易日也寄送（手動測試用）

參數：--dry-run  不寄信，只把戰報印在終端機並存成 test-results/daily_alert_preview.html（非交易日也會產生）。

資料來源：證交所 MIS 即時報價（收盤價、成交張數）、Yahoo 日 K（均線／RSI／支撐壓力）、
證交所 T86／櫃買三大法人買賣超、上市櫃當日重大訊息、內部人持股轉讓事前申報。
"""
from __future__ import annotations

import argparse
import html
import logging
import os
import re
import smtplib
import sys
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import pandas as pd
import yfinance as yf

import cloud
import firsthand as fh

fh.ms.DEFAULT_TIMEOUT = 30  # 排程環境不需秒開：沿用較長超時，避免官方端點偶爾慢回應就漏報

logging.getLogger("yfinance").setLevel(logging.CRITICAL)  # 它的錯誤訊息會把股票代號印進公開紀錄

DEFAULT_WATCHLIST = "2330.TW,2317.TW,2454.TW,0050.TW"
GEMINI_MODELS = ["gemini-2.5-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-2.5-flash-lite"]
CLAUDE_MODEL = "claude-opus-5-5"
RETRY_WAIT = 15      # 每次失敗後等待秒數，再換下一個模型
AI_ROUNDS = 2        # 模型名單最多輪幾圈
BATCH_BUDGET = 240   # 每一批最多花幾秒嘗試 Gemini，避免排程逾時而整封信寄不出去
AI_TIMEOUT = 120     # 單次 AI 請求逾時秒數
SPLIT_OVER = 5       # 超過此檔數時，持倉與收藏分批生成
BATCH_MAX = 8        # 單批最多檔數
TZ = fh.TZ
UP, DOWN = "#d32f2f", "#2e7d32"  # 台股慣例：漲紅跌綠
FEE_RATE = 0.001425


def log(text: str) -> None:
    """印到執行紀錄。repo 是公開的，Actions 紀錄任何人都看得到，所以遮蔽 Email 與股票代號。"""
    text = re.sub(r"[\w.+-]+(?:@|%40)[\w-]+(?:\.[\w-]+)+", "***", str(text))
    print(re.sub(r"(?:(?:tse|otc)_)?(?<![0-9])[0-9]{4,6}[A-Z]?\.TWO?(?![A-Za-z])", "***", text, flags=re.I))


RUN_ERRORS: list[str] = []  # 本次執行中被攔下的錯誤，會附在信件開頭，絕不無聲失敗


def note_error(step: str, e: BaseException) -> None:
    """記下錯誤摘要（信件寄給本人，可較完整；公開紀錄經 log() 遮蔽）。"""
    msg = f"{step}：{type(e).__name__} {str(e)[:200]}"
    RUN_ERRORS.append(msg)
    log(f"❌ {msg}")


def guarded(step: str, fn, *args, default=None):
    """執行單一步驟；出錯時記錄並回傳 default，讓後續步驟照常進行。"""
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001
        note_error(step, e)
        return default


def blank_fact(sym: str, rt: dict | None = None, price: float | None = None, pct: float | None = None) -> dict:
    """資料整理失敗時的空白事實：保留報價，其餘欄位留空，讓規則引擎與數據表照常運作。"""
    rt = rt or {}
    return {"symbol": sym, "name": rt.get("name") or sym.split(".")[0], "rt": rt or None, "tech": None,
            "insti": None, "vol": None, "material": [], "insider": [], "holding": None, "margin": None, "sbl": None,
            "held": False, "price": price, "pct": pct, "date": rt.get("date")}


def load_cloud_portfolio() -> tuple[dict | None, str | None, str | None]:
    """讀取 PORTFOLIO_EMAIL（預設 GMAIL_USER，忽略大小寫）的 portfolio_json。
    回傳 (資料, 對應到的 Email, 失敗原因)；成功時失敗原因為 None。"""
    url, key = os.environ.get("SUPABASE_URL", "").strip(), os.environ.get("SUPABASE_KEY", "").strip()
    email = (os.environ.get("PORTFOLIO_EMAIL") or os.environ.get("GMAIL_USER") or "").strip().lower()
    missing = [n for n, v in (("SUPABASE_URL", url), ("SUPABASE_KEY", key)) if not v]
    if missing:
        return None, None, f"未設定 {'、'.join(missing)}（GitHub Secrets）"
    try:
        matched, data, note = cloud.find_portfolio(cloud.make_client(url, key), email)
    except Exception as e:  # noqa: BLE001
        return None, None, f"雲端讀取失敗：{type(e).__name__}: {str(e)[:200]}"
    if data is None:
        return None, matched, note
    log(f"☁️ {note}")
    return data, matched, None


def position_pnl(symbol: str, shares: int, cost: float, price: float) -> dict:
    """帳面預估淨損益（券商 APP 算法）：均價已含買進手續費；預扣牌告 0.1425% 賣出手續費（整股低消 20 元、零股 1 元）
    與證交稅（股票 0.3%／ETF 0.1%），皆無條件捨去。"""
    mv = shares * price
    total_cost = round(shares * cost)
    fee = max(20 if shares >= 1000 else 1, int(mv * FEE_RATE + 1e-9))
    tax = int(mv * (0.001 if symbol.split(".")[0].startswith("00") else 0.003) + 1e-9)
    net = mv - total_cost - fee - tax
    return {"shares": shares, "cost": cost, "price": price, "market_value": mv, "total_cost": total_cost,
            "net": net, "net_pct": net / total_cost * 100 if total_cost else 0.0}


def parse_watchlist(raw: str | None) -> list[str]:
    out = []
    for s in (raw or DEFAULT_WATCHLIST).replace("，", ",").split(","):
        s = s.strip().upper()
        if not s:
            continue
        out.append(s if "." in s else f"{s}.TW")
    return list(dict.fromkeys(out))


def indicators(symbol: str) -> tuple[pd.DataFrame, dict | None]:
    """近 6 個月日 K 與技術指標（MA5／MA20／MA60、RSI14、近 20 日支撐壓力、停損參考）。"""
    try:
        df = yf.Ticker(symbol).history(period="6mo", auto_adjust=False)
    except Exception:  # noqa: BLE001
        return pd.DataFrame(), None
    if df.empty:
        return df, None
    df.index = df.index.tz_localize(None)
    df = df.dropna(subset=["Close", "High", "Low"])  # Yahoo 偶爾會給當日空白 K 棒
    if len(df) < 60:
        return df, None
    c = df["Close"]
    delta = c.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rsi = 100 - 100 / (1 + gain / loss)
    support = float(df["Low"].iloc[-20:].min())
    return df, {
        "ma5": float(c.rolling(5).mean().iloc[-1]), "ma20": float(c.rolling(20).mean().iloc[-1]),
        "ma60": float(c.rolling(60).mean().iloc[-1]), "rsi": float(rsi.iloc[-1]),
        "support": support, "resistance": float(df["High"].iloc[-20:].max()),
        "stop": support * 0.97, "high60": float(df["High"].iloc[-60:].max()),
    }


def latest_t86() -> tuple[str | None, dict]:
    """最近一個有資料的交易日 T86（當日 16:00 後通常已公布）。"""
    for day in fh.recent_weekdays(8):
        try:
            table = fh.fetch_t86(day)
        except Exception as e:  # noqa: BLE001
            log(f"T86 {day} 讀取失敗：{e}")
            time.sleep(2)
            continue
        if table:
            return day, table
        time.sleep(1)  # 避免過快觸發證交所頻率限制
    return None, {}


def margin_tables(n: int = 4, fetch=None, label: str = "融資融券") -> dict[bool, list[tuple[str, dict]]]:
    """上市（False）／上櫃（True）由新到舊最近 n 個交易日的全市場表（預設融資融券；借券賣出傳入 fh.fetch_sbl）；
    當日尚未公布（約 21:00 後）自動用前幾個交易日；讀取失敗的日子略過。"""
    fetch = fetch or fh.fetch_margin_trading
    out: dict[bool, list[tuple[str, dict]]] = {False: [], True: []}
    for otc in (False, True):
        for day in fh.recent_weekdays(n + 7):
            try:
                table = fetch(day, otc)
            except Exception as e:  # noqa: BLE001
                log(f"{label} {'上櫃' if otc else '上市'} {day} 讀取失敗：{e}")
                time.sleep(2)
                continue
            if table:
                out[otc].append((day, table))
            if len(out[otc]) >= n:
                break
            time.sleep(1)  # 避免過快觸發頻率限制
    return out


def collect(symbols: list[str], holds: dict[str, dict] | None = None) -> tuple[list[dict], bool]:
    """回傳 (每檔事實資料, 今天是否為交易日)。"""
    try:
        quotes = fh.fetch_mis(tuple(symbols))
    except Exception as e:  # noqa: BLE001
        log(f"MIS 即時報價讀取失敗：{e}")
        quotes = {}
    material, m_err = guarded("當日重大訊息", fh.fetch_material, default=({}, []))
    insider, i_err = guarded("內部人持股轉讓申報", fh.fetch_insider, default=({}, []))
    for err in m_err + i_err:
        log(f"⚠️ {err} 讀取失敗")
    t86_day, t86 = guarded("證交所三大法人", latest_t86, default=(None, {}))
    try:
        tpex_day, tpex = fh.fetch_tpex_insti()
    except Exception as e:  # noqa: BLE001
        log(f"櫃買三大法人讀取失敗：{e}")
        tpex_day, tpex = None, {}
    margins = guarded("融資融券", margin_tables, default={True: [], False: []})
    sbls = guarded("借券賣出", margin_tables, 4, fh.fetch_sbl, "借券賣出", default={True: [], False: []})
    profiles = guarded("公司基本資料（股本）", lambda: fh.ms.fetch_company_profiles()[0], default={}) or {}

    today = pd.Timestamp.now(tz=TZ).date().isoformat()
    traded_today = any(q.get("date") == today for q in quotes.values())
    facts = []
    for sym in symbols:
        try:
            code = sym.split(".")[0]
            rt = quotes.get(sym)
            df, tech = indicators(sym)
            if sym.endswith(".TWO"):
                insti = fh.summarize_insti([(tpex_day.replace("-", ""), tpex)], code) if tpex_day else None
            else:
                insti = fh.summarize_insti([(t86_day, t86)], code) if t86_day else None
            vol = fh.volume_signal(df, rt) if not df.empty else None
            hist = [(d, t[code]) for d, t in margins[sym.endswith(".TWO")] if code in t]  # 非信用交易標的 → 空
            margin = fh.margin_signal(hist, df) if hist else None
            s_hist = [(d, t[code]) for d, t in sbls[sym.endswith(".TWO")] if code in t]  # 非借券標的 → 空
            cap = (profiles.get(code) or {}).get("實收資本額億元")
            sbl = fh.sbl_signal(s_hist, df, cap * 10000 if cap else None) if s_hist else None
            if not df.empty and df.index[-1].date().isoformat() == today:  # MIS 連不上時改用 Yahoo 判斷是否開盤
                traded_today = True
            # 日 K 抓不到而無法算量比時，仍用 MIS 報價算漲跌與持倉損益
            rt_price, rt_prev = (rt or {}).get("price"), (rt or {}).get("prev")
            price = vol["price"] if vol else rt_price
            pct = vol["pct"] if vol else (rt_price / rt_prev - 1) * 100 if rt_price and rt_prev else None
            day = (vol or rt or {}).get("date")
            if tech and day:  # 不含當日的前 20 日低點：含當日的支撐永遠不會被當日收盤跌破，無法用來判斷停損
                past = df[df.index < pd.Timestamp(day)]
                if len(past) >= 20:
                    tech["prev_support"] = float(past["Low"].iloc[-20:].min())
            h = (holds or {}).get(sym)
            holding = position_pnl(sym, h["shares"], h["cost"], price) if h and price else None
            facts.append({
                "symbol": sym, "name": (rt or {}).get("name") or code, "rt": rt, "tech": tech, "insti": insti,
                "vol": vol, "material": material.get(code, []), "insider": insider.get(code, []), "holding": holding,
                "margin": margin, "sbl": sbl, "held": bool(h), "price": price, "pct": pct, "date": day,
            })
        except Exception as e:  # noqa: BLE001  單檔出錯不拖垮整封信：保留報價，其餘欄位留空
            note_error("個股資料整理", e)
            rt = quotes.get(sym) or {}
            price, prev = rt.get("price"), rt.get("prev")
            facts.append(blank_fact(sym, rt, price, (price / prev - 1) * 100 if price and prev else None))
    return facts, traded_today


def fact_text(f: dict) -> str:
    """給 AI 的單檔事實（含第一手情報區塊）。"""
    lines = []
    if f["vol"]:
        v = f["vol"]
        lines.append(f"- 收盤／最新成交價 {v['price']:,.2f}（{v['date']} {v['time']}，漲跌 {v['pct']:+.2f}%）")
    if t := f["tech"]:
        lines.append(f"- MA5 {t['ma5']:,.2f}、MA20 {t['ma20']:,.2f}、MA60 {t['ma60']:,.2f}、RSI(14) {t['rsi']:.1f}")
        lines.append(f"- 近 20 日支撐 {t['support']:,.2f}／壓力 {t['resistance']:,.2f}；近 60 日最高 {t['high60']:,.2f}；"
                     f"停損參考（支撐 × 0.97）{t['stop']:,.2f}")
        if low := broken_low(f):
            lines.append(f"- ⚠️ 今日已跌破前 20 日低點 {low:,.2f}（原停損線 {low * 0.97:,.2f}）")
    if h := f.get("holding"):
        lines.append(f"- 💼 我的真實持倉：{h['shares']:,} 股、買入均價 {h['cost']:,.2f}、成本 {h['total_cost']:,} 元、"
                     f"市值 {h['market_value']:,.0f} 元，帳面預估淨損益 {h['net']:+,.0f} 元（{h['net_pct']:+.2f}%，已預扣賣出手續費與證交稅）")
    block = fh.firsthand_lines(f["name"], f["symbol"], f["material"], f["insti"], f["insider"], f["vol"])
    if f.get("margin"):
        block += "\n- 💳 融資融券：" + fh.margin_text(f["margin"])
    if f.get("sbl"):
        block += "\n- 🧾 借券賣出：" + fh.sbl_text(f["sbl"])
    return "\n".join(lines) + "\n" + block


SYSTEM = (
    "你是嚴謹的台股盤後分析師，全程使用繁體中文（台灣慣用語）。只能使用使用者提供的數據，"
    "不得捏造任何價格、張數、新聞或公告；資料不足時直接說明。"
    "判斷明日買賣點時，官方重訊、三大法人買賣超、量能異動與內部人申報的權重高於一般新聞；"
    "發現「法人大買但無消息」「利多但法人大賣」或內部人申報賣股時要明確點破。"
    "所有價位必須引用提供的支撐、壓力、均線或停損參考數字。內容僅供研究參考，不構成投資建議。"
)


def _num(v, fmt="{:+,}") -> str:
    return "—" if v is None else fmt.format(v)


def _color(v) -> str:
    return UP if (v or 0) > 0 else DOWN if (v or 0) < 0 else "#616161"


def hold_cell(h: dict | None) -> str:
    if not h:
        return "—"
    return (f"💼 <span style='color:{_color(h['net'])}'>{h['net']:+,.0f}<br><small>{h['net_pct']:+.2f}%</small></span>"
            f"<br><small>{h['shares']:,} 股@{h['cost']:,.2f}</small>")


# ---------------------------------------------------------------------
# 本地量化規則引擎：AI 沒有回應、或漏寫某檔時，用官方數據補上同樣結構的內容
# ---------------------------------------------------------------------
HOLD_ACTIONS = ("續抱", "分批止盈", "停損出場")


def _title(f: dict) -> str:
    return f"{html.escape(f['name'])}（{f['symbol'].split('.')[0]}）"


def _span(v, text: str) -> str:
    return f"<span style='color:{_color(v)}'>{text}</span>"


def insti_today(f: dict) -> dict | None:
    """三大法人資料日與報價日相同時才回傳，避免拿昨天的法人和今天的漲跌比較。"""
    i = f["insti"]
    return i if i and i["date"] == f["date"] else None


def insti_share(f: dict) -> float:
    """當日三大法人合計買賣超占成交量比重（%）；資料日不同或沒有成交量時為 0。"""
    i, lots = insti_today(f), (f["vol"] or {}).get("lots")
    return i["total_1d"] / lots * 100 if i and lots else 0.0


def bias(f: dict) -> tuple[str, int]:
    """多空計分：均線 ±3、法人 ±1、爆量 ±1、軋空 +1、內部人申報 −1、斷頭風險 −2、借券壓頂 −2、借券強勢回補 +1；
    ≥2 偏多、≤−2 偏空。"""
    score, p, t, m, v = 0, f["price"], f["tech"], f["margin"] or {}, f["vol"] or {}
    if p and t:
        score += (1 if p >= t["ma20"] else -1) + (1 if p >= t["ma60"] else -1) + (1 if t["ma5"] >= t["ma20"] else -1)
    if f["insti"]:
        total = f["insti"]["total_1d"]
        score += (total > 0) - (total < 0)
    if v.get("ratio", 0) > fh.HOT_RATIO:
        score += (v["pct"] > 0) - (v["pct"] < 0)
    score += bool(m.get("squeeze")) - bool(f["insider"]) - 2 * bool(m.get("margin_call"))
    b = f.get("sbl") or {}
    score += bool(b.get("cover")) - 2 * bool(b.get("press"))
    return ("偏多" if score >= 2 else "偏空" if score <= -2 else "觀望"), score


def broken_low(f: dict) -> float | None:
    """今日收盤跌破的前 20 日低點（沒有跌破則為 None）。"""
    low = (f["tech"] or {}).get("prev_support")
    return low if low and f["price"] and f["price"] < low else None


def hold_advice(f: dict) -> tuple[str, str]:
    """真實持倉的明日建議（三選一）與理由。"""
    h, t, p = f["holding"], f["tech"], f["price"]
    if not h:
        return "續抱", "今日報價暫未取得，無法計算損益與停損距離；這是資料不足時的預設值，請先自行確認收盤價"
    pnl = f"均價 {h['cost']:,.2f}、現價 {p:,.2f}，帳面 {_span(h['net'], f'{h['net']:+,.0f} 元（{h['net_pct']:+.2f}%）')}"
    if not t:
        return "續抱", f"{pnl}；日 K 資料不足，無法計算均線與停損線，此為資料不足時的預設值，請自行設定停損"
    trend, low = bias(f)[0], broken_low(f)
    if low and p <= low * 0.97:
        return "停損出場", f"{pnl}；已跌破停損線 {low * 0.97:,.2f}（前 20 日低點 {low:,.2f} × 0.97）"
    if low and h["net"] < 0 and trend == "偏空":
        return "停損出場", f"{pnl}；已跌破前 20 日低點 {low:,.2f} 且訊號偏空，先控制虧損"
    if low and h["net"] > 0:
        return "分批止盈", f"{pnl}；已跌破前 20 日低點 {low:,.2f}，先落袋一部分獲利"
    if h["net"] > 0 and p >= t["resistance"] * 0.98:
        return "分批止盈", f"{pnl}；已接近 20 日壓力 {t['resistance']:,.2f}，可先賣出一部分"
    if h["net_pct"] >= 20 and p < t["ma20"]:
        return "分批止盈", f"{pnl}；獲利超過 20% 但跌破 MA20 {t['ma20']:,.2f}，先保住部分獲利"
    note = f"已跌破前 20 日低點 {low:,.2f}，隔日站不回就減碼；" if low else ""
    if h["net_pct"] <= -20 and trend == "偏空":
        note += "虧損已超過 20% 且訊號偏空，不建議加碼攤平；"
    return "續抱", f"{pnl}；{note}還沒跌破停損參考 {t['stop']:,.2f}，跌破就出場"


def local_stock(f: dict) -> str:
    """單檔規則分析：持倉建議、今日表現與籌碼、明日判斷、買賣點與停損止盈。"""
    li, p, t, v, i = [], f["price"], f["tech"], f["vol"], f["insti"]
    if f["held"]:
        action, why = hold_advice(f)
        li.append(f"<b>明日持倉建議：{action}</b>。{why}。")
    today = []
    if p:
        chg = f"（{_span(f['pct'], f'{f['pct']:+.2f}%')}）" if f["pct"] is not None else ""
        today.append(f"收盤 {p:,.2f}{chg}")
    else:
        today.append("報價暫未取得")
    if v:
        today.append(f"成交 {v['lots']:,} 張、量比 {v['ratio']:.2f}")
    if i:
        total = i["total_1d"]
        when = "" if insti_today(f) else f"（{i['date']} 資料）"
        today.append(f"三大法人合計{_span(total, f'{total:+,} 張')}{when}，外資 {i['foreign_1d']:+,}、投信 {i['trust_1d']:+,}")
    else:
        today.append("三大法人查無資料")
    if m := f["margin"]:
        chg = f"、近 3 日 {m['d_margin']:+,} 張" if m["d_margin"] is not None else ""
        today.append(f"融資餘額 {m['margin']:,} 張{chg}、融券 {m['short']:,} 張")
    if b := f.get("sbl"):
        today.append(html.escape(fh.sbl_text(b)))
    li.append("<b>今日表現與籌碼：</b>" + "；".join(today) + "。")
    if p and t:
        trend, score = bias(f)
        pos = "、".join(f"{'站上' if p >= t[k] else '跌破'} {n} {t[k]:,.2f}" for k, n in
                       (("ma5", "MA5"), ("ma20", "MA20"), ("ma60", "MA60")))
        li.append(f"<b>明日判斷：{trend}</b>（多空計分 {score:+d}）。{pos}，RSI {t['rsi']:.0f}"
                  + ("，短線過熱" if t["rsi"] >= 70 else "，短線超賣" if t["rsi"] <= 30 else "") + "。")
        low = broken_low(f)
        below = [(t[k], n) for k, n in (("ma5", "MA5"), ("ma20", "MA20"), ("ma60", "MA60"), ("support", "20 日支撐"))
                 if t["stop"] < t[k] <= p]
        if trend == "偏空" or low:
            back = low if low else t["ma20"]
            buy = (f"先不進場，等站回{'前 20 日低點' if low else ' MA20'} {back:,.2f} 再評估" if p < back
                   else "訊號偏空，先不進場")
        elif below:
            price, name = max(below)
            buy = f"拉回 {name} {price:,.2f} 附近有撐再分批買"
        else:
            buy = "現價下方沒有可參考的支撐，先觀望"
        if p < t["resistance"] * 0.98:
            take = f"止盈看 20 日壓力 {t['resistance']:,.2f}"
        else:
            take = f"已貼近 20 日壓力 {t['resistance']:,.2f}，可分批止盈，其餘跌破 MA5 {t['ma5']:,.2f} 再出"
        stop = (f"原停損線 {low * 0.97:,.2f}{'已跌破' if p <= low * 0.97 else '，跌破就出場'}" if low
                else f"停損參考 {t['stop']:,.2f}")
        li.append(f"<b>買賣點與停損止盈參考：</b>{buy}；{stop}；{take}。")
    else:
        li.append("<b>明日判斷：觀望</b>。報價或日 K 資料不足，無法計算均線、支撐與壓力。")
        li.append("<b>買賣點與停損止盈參考：</b>資料不足，本次不提供價位。")
    return f"<h3>{_title(f)}</h3><ul>{''.join(f'<li>{x}</li>' for x in li)}</ul>"


def stock_alerts(f: dict) -> list[str]:
    """單檔第一手情報警示（純規則）。"""
    out, m, v, share = [], f["margin"] or {}, f["vol"] or {}, insti_share(f)
    if low := broken_low(f):
        out.append(f"收盤 {f['price']:,.2f} 跌破前 20 日低點 {low:,.2f}")
    for it in f["insider"][:2]:
        out.append("內部人申報賣股：" + html.escape(fh.insider_text(it)))
    if m.get("margin_call"):
        out.append("股價跌破 MA20 但融資連 3 日增加，有斷頭賣壓風險")
    if (f.get("sbl") or {}).get("press"):
        out.append("借券賣出餘額連 3 日增加且占比偏高，外資避險／放空壓力大")
    if share >= 10:
        if f["pct"] < 0:
            out.append(f"法人買超占成交量 {share:.0f}%，股價卻下跌")
        elif not f["material"]:
            out.append(f"法人買超占成交量 {share:.0f}%，但今日沒有官方重訊")
    elif share <= -10 and (f["pct"] > 0 or f["material"]):
        out.append(f"{'股價上漲' if f['pct'] > 0 else '有官方重訊'}，法人卻賣超占成交量 {-share:.0f}%")
    if v.get("hot"):
        out.append(f"爆量上漲，量比 {v['ratio']:.2f}")
    if m.get("squeeze"):
        out.append(f"券資比 {m['ratio']:.1f}% 且站上 MA20，有軋空機會")
    for x in f["material"][:2]:
        out.append("官方重訊：" + html.escape(x["title"]))
    return out


def local_head(facts: list[dict]) -> str:
    """📌 今日 3 大重點（固定 3 點）。"""
    quoted = [f for f in facts if f["pct"] is not None]
    points = []
    if quoted:
        up, down = sum(f["pct"] > 0 for f in quoted), sum(f["pct"] < 0 for f in quoted)
        big = max(quoted, key=lambda f: abs(f["pct"]))
        points.append(f"<b>漲跌：</b>{up} 檔上漲、{down} 檔下跌，波動最大的是{_title(big)}{_span(big['pct'], f'{big['pct']:+.2f}%')}。")
    else:
        points.append("<b>漲跌：</b>今日報價暫未取得，請以券商報價為準。")
    acts = [(f, hold_advice(f)[0]) for f in facts if f["held"] and f["holding"]]
    todo = [f"{_title(f)}{a}" for f, a in acts if a != "續抱"]
    if todo:
        points.append(f"<b>持倉要處理：</b>{'、'.join(todo)}。")
    elif acts:
        points.append(f"<b>持倉：</b>{len(acts)} 檔都沒有觸發停損或止盈條件，建議續抱。")
    chips = [f for f in facts if f["insti"]]
    if chips:
        def part(f):
            n = f["insti"]["total_1d"]
            return f"{_title(f)}{_span(n, f'{n:+,} 張')}"
        hi, lo = max(chips, key=lambda f: f["insti"]["total_1d"]), min(chips, key=lambda f: f["insti"]["total_1d"])
        seg = [f"買超最多 {part(hi)}"] if hi["insti"]["total_1d"] > 0 else []
        seg += [f"賣超最多 {part(lo)}"] if lo["insti"]["total_1d"] < 0 else []
        days = "、".join(sorted({f["insti"]["date"] for f in chips}))
        points.append(f"<b>三大法人：</b>{'，'.join(seg) or '買賣超皆為 0'}（{days}）。")
    else:
        points.append("<b>三大法人：</b>買賣超資料暫未取得。")
    tech = [f for f in facts if f["tech"] and f["price"]]
    above = sum(f["price"] >= f["tech"]["ma20"] for f in tech)
    points.append(f"<b>趨勢：</b>{len(tech)} 檔中有 {above} 檔站上 MA20。" if tech else "<b>趨勢：</b>日 K 資料暫未取得。")
    return f"<h3>📌 今日 3 大重點</h3><ul>{''.join(f'<li>{x}</li>' for x in points[:3])}</ul>"


def local_alert(facts: list[dict]) -> str:
    items = [f"<li><b>{_title(f)}</b>：{'；'.join(a)}</li>" for f in facts if (a := stock_alerts(f))]
    return f"<h3>🚨 第一手情報警示</h3><ul>{''.join(items) or '<li>今日沒有偵測到背離、內部人申報或官方重訊。</li>'}</ul>"


# ---------------------------------------------------------------------
# 雲端 AI：分批請求、多模型輪換、失敗等待重試
# ---------------------------------------------------------------------
def make_batches(facts: list[dict]) -> list[list[dict]]:
    """超過 SPLIT_OVER 檔時拆成「真實持倉」與「觀察收藏」，單批再以 BATCH_MAX 檔為上限。"""
    if len(facts) <= SPLIT_OVER:
        return [facts]
    groups = [[f for f in facts if f["held"]], [f for f in facts if not f["held"]]]
    return [g[i:i + BATCH_MAX] for g in groups for i in range(0, len(g), BATCH_MAX)]


def brief(f: dict) -> str:
    """其他批次股票的一行摘要，讓第一批能寫出涵蓋全部股票的重點與警示。"""
    i = f["insti"]
    line = f"- {f['name']}（{f['symbol']}）漲跌 {_num(f['pct'], '{:+.2f}%')}"
    line += f"、三大法人合計 {i['total_1d']:+,} 張（{i['date']}）" if i else ""
    alerts = stock_alerts(f)
    return line + (f"、異動：{html.unescape('；'.join(alerts))}" if alerts else "")


def build_prompt(batch: list[dict], date_text: str, others: list[dict], with_head: bool) -> str:
    body = "\n\n".join(f"### {f['name']}（{f['symbol']}）\n{fact_text(f)}" for f in batch)
    if with_head and others:
        body += "\n\n### 其他股票摘要（只用來寫重點與警示，不要另寫個股段落）\n" + "\n".join(map(brief, others))
    head = """- 第一段 <h3>📌 今日 3 大重點</h3>：用 3 個 <li> 濃縮全部股票最重要的變化（例如法人大買賣、爆量、重訊、內部人申報）。
- 第二段 <h3>🚨 第一手情報警示</h3>：用 <li> 列出背離、內部人申報、官方重訊；都沒有就寫一個 <li> 說明今日無警示。
""" if with_head else "- 不要寫「今日 3 大重點」與「第一手情報警示」，直接從個股段落開始。\n"
    return f"""請根據以下 {date_text} 盤後資料，撰寫一封簡潔的「📊 台股盤後重點與明日買賣點戰報」。

{body}

【輸出要求】
- 只輸出 HTML 片段（不要 <html>、<head>、<body>、<div>，不要用 ``` 包起來），使用 <h3>、<p>、<ul>、<li>、<b>，可用 inline style。
{head}- 接著每檔一小段，共 {len(batch)} 檔，每檔都要寫、不可省略。標題固定為 <h3>名稱（代號）</h3>，各用 3～4 個 <li>：今日表現與籌碼、
  明日偏多／觀望／偏空判斷、明日買點（引用支撐或均線價位）、停損與止盈價位（引用停損參考與壓力價位）。
- 有「💼 我的真實持倉」的股票，第一個 <li> 必須是 <b>明日持倉建議：續抱／分批止盈／停損出場</b>（三選一），
  並依買入均價、帳面淨損益%、停損參考價與壓力價說明理由；跌破停損參考價時要明確建議停損，接近壓力且獲利時建議分批止盈。
- 用白話寫給一般投資人看，少用術語。上漲數字用紅色 {UP}、下跌用綠色 {DOWN}。全文精簡，手機一眼看完。
"""


ALLOWED_TAGS = {"h3", "h4", "p", "ul", "ol", "li", "b", "strong", "span", "br", "small", "em", "table", "tr", "td", "th"}


def parse_sections(text: str, batch: list[dict]) -> dict[str, str]:
    """把 AI 輸出依 <h3> 拆段，只留下合格的段落：{"head" / "alert" / 股票代號: HTML}。"""
    text = re.sub(r"</?([a-zA-Z][a-zA-Z0-9]*)\b[^>]*>",
                  lambda m: m.group(0) if m.group(1).lower() in ALLOWED_TAGS else "", text.replace("```html", "").replace("```", ""))
    out: dict[str, str] = {}
    for sec in re.split(r"(?=<h3\b)", text):
        m = re.match(r"<h3\b.*?</h3>", sec, re.S)
        if not m or "<li" not in sec:
            continue
        title = re.sub(r"<[^>]+>", "", m.group(0))
        if "大重點" in title:
            if sec.count("<li") >= 3:
                out.setdefault("head", sec)
        elif "警示" in title:
            out.setdefault("alert", sec)
        else:
            for f in batch:
                code = re.escape(f["symbol"].split(".")[0])
                if re.search(rf"(?<![0-9A-Z]){code}(?![0-9A-Z])", title):
                    if "停損" in sec and (not f["held"] or any(a in sec for a in HOLD_ACTIONS)):
                        out.setdefault(f["symbol"], sec)
                    break
    return out


def _drop_tail(text: str) -> str:
    """輸出被長度上限截斷時，捨棄最後一個不完整段落。"""
    return text[:max(text.rfind("<h3"), 0)]


def ask_gemini(client, model: str, prompt: str) -> str:
    from google.genai import types

    resp = client.models.generate_content(
        model=model, contents=prompt,
        config=types.GenerateContentConfig(system_instruction=SYSTEM, temperature=0.3))
    text = resp.text or ""
    reason = resp.candidates[0].finish_reason if resp.candidates else None
    return _drop_tail(text) if reason == types.FinishReason.MAX_TOKENS else text


def ask_claude(prompt: str) -> str:
    import anthropic

    client = anthropic.Anthropic(timeout=AI_TIMEOUT, max_retries=1)  # 金鑰由 SDK 讀取 ANTHROPIC_API_KEY
    with client.messages.stream(model=CLAUDE_MODEL, max_tokens=32000, system=SYSTEM,
                                output_config={"effort": "medium"},
                                messages=[{"role": "user", "content": prompt}]) as stream:
        msg = stream.get_final_message()
    if msg.stop_reason == "refusal":
        return ""
    text = "".join(b.text for b in msg.content if b.type == "text")
    return _drop_tail(text) if msg.stop_reason == "max_tokens" else text


def ai_sections(prompt: str, batch: list[dict], need: set[str], dead: set[str]) -> tuple[dict[str, str], set[str]]:
    """依序輪換模型，直到 need 的段落齊全。回傳 (段落, 用到的模型)；dead 記錄確定不可用的模型，下一批不再嘗試。"""
    got: dict[str, str] = {}
    used: set[str] = set()

    def take(model: str, text: str) -> None:
        new = {k: v for k, v in parse_sections(text, batch).items() if k in need and k not in got}
        if new:
            got.update(new)
            used.add(model)
        log(f"{model} 有回應，合格段落累計 {len(got)}/{len(need)}")

    if key := os.environ.get("GEMINI_API_KEY", "").strip():
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=AI_TIMEOUT * 1000))
        models = list(dict.fromkeys(m for m in (os.environ.get("GEMINI_MODEL", "").strip(), *GEMINI_MODELS) if m))
        deadline, replies = time.monotonic() + BATCH_BUDGET, 0
        for model in models * AI_ROUNDS:
            if model in dead:
                continue
            if time.monotonic() > deadline:
                log("Gemini 已達本批時間上限，停止重試。")
                break
            try:
                take(model, ask_gemini(client, model, prompt))
                replies += 1
                if need <= got.keys() or replies >= 2:  # 有回應但缺段落時只多補一次，剩下交給規則引擎
                    break
            except Exception as e:  # noqa: BLE001
                code = getattr(e, "code", None)
                log(f"Gemini {model} 失敗：{type(e).__name__} {str(e)[:300]}")
                if code in (400, 401, 403, 404):  # 金鑰或模型本身的問題，等待也不會好
                    dead.add(model)
                    continue
                time.sleep(RETRY_WAIT)
    else:
        log("未設定 GEMINI_API_KEY。")
    if not need <= got.keys() and os.environ.get("ANTHROPIC_API_KEY", "").strip() and CLAUDE_MODEL not in dead:
        try:
            take(CLAUDE_MODEL, ask_claude(prompt))
        except Exception as e:  # noqa: BLE001
            dead.add(CLAUDE_MODEL)
            log(f"Claude 備援失敗：{type(e).__name__} {str(e)[:300]}")
    return got, used


def build_report(facts: list[dict], date_text: str) -> str:
    """組出完整戰報：AI 有寫的段落用 AI，缺的一律由規則引擎補上，所以重點、警示與每檔建議必定齊全。"""
    sections: dict[str, str] = {}
    used: set[str] = set()
    dead: set[str] = set()
    for n, batch in enumerate(make_batches(facts)):
        need = {f["symbol"] for f in batch} | ({"head", "alert"} if n == 0 else set())
        others = [f for f in facts if f not in batch]
        try:
            got, models = ai_sections(build_prompt(batch, date_text, others, n == 0), batch, need, dead)
        except Exception as e:  # noqa: BLE001
            log(f"第 {n + 1} 批 AI 生成失敗：{type(e).__name__} {str(e)[:300]}")
            continue
        sections.update(got)
        used |= models
    parts = [sections.get("head") or local_head(facts), sections.get("alert") or local_alert(facts)]
    parts += [sections.get(f["symbol"]) or local_stock(f) for f in facts]
    missing = [f["name"] for f in facts if f["symbol"] not in sections]
    if not sections:
        note = "⚙️ 雲端 AI 這次沒有回應，以下由本地量化規則引擎依官方數據產生。"
    else:
        note = f"🤖 以下由 {'、'.join(sorted(used))} 分析產生。"
        if missing:
            note += f"其中 {'、'.join(missing)} 由本地量化規則引擎補上。"
    log(f"戰報段落：AI 撰寫 {len(facts) - len(missing)} 檔（{'、'.join(sorted(used)) or '無'}），規則引擎 {len(missing)} 檔")
    return f"<p style='color:#757575;font-size:12px'>{html.escape(note)}</p>" + "\n".join(parts)


def data_table(facts: list[dict]) -> str:
    """程式產生的事實表（不經 AI），附在信件下方供核對。"""
    rows = []
    for f in facts:
        v, i, t = f["vol"] or {}, f["insti"] or {}, f["tech"] or {}
        flags = []
        if v.get("hot"):
            flags.append("🔥 爆量上漲")
        if f["insider"]:
            flags.append("⚠️ 內部人申報轉讓")
        if f["material"]:
            flags.append(f"🏛️ 重訊 {len(f['material'])} 則")
        mg = f.get("margin") or {}
        if mg.get("squeeze"):
            flags.append("🔥 主力潛在軋空")
        if mg.get("margin_call"):
            flags.append("⚠️ 融資斷頭風險")
        sb = f.get("sbl") or {}
        if sb.get("press"):
            flags.append("🚨 借券壓頂")
        if sb.get("cover"):
            flags.append("🔥 借券強勢回補")
        ratio = _num(mg.get("ratio"), "{:.1f}%")
        td = "padding:4px 6px;border-bottom:1px solid #eee;text-align:right"
        rows.append(
            f"<tr><td style='{td};text-align:left'>{html.escape(f['name'])}<br><small>{f['symbol']}</small></td>"
            f"<td style='{td}'>{_num(f['price'], '{:,.2f}')}</td>"
            f"<td style='{td};color:{_color(f['pct'])}'>{_num(f['pct'], '{:+.2f}%')}</td>"
            f"<td style='{td}'>{_num(v.get('lots'), '{:,}')}<br><small>量比 {_num(v.get('ratio'), '{:.2f}')}</small></td>"
            f"<td style='{td};color:{_color(i.get('foreign_1d'))}'>{_num(i.get('foreign_1d'))}</td>"
            f"<td style='{td};color:{_color(i.get('trust_1d'))}'>{_num(i.get('trust_1d'))}</td>"
            f"<td style='{td}'>{_num(mg.get('margin'), '{:,}')}<br><small>券資比 {ratio}</small></td>"
            f"<td style='{td}'>{_num(t.get('support'), '{:,.2f}')}<br><small>停損 {_num(t.get('stop'), '{:,.2f}')}</small></td>"
            f"<td style='{td}'>{hold_cell(f.get('holding'))}</td>"
            f"<td style='{td};text-align:left'>{'、'.join(flags) or '—'}</td></tr>")
    th = "padding:4px 6px;background:#f5f5f5;font-weight:600;text-align:right"
    head = "".join(f"<th style='{th}'>{h}</th>" for h in
                   ("股票", "收盤", "漲跌", "成交張數", "外資(張)", "投信(張)", "融資餘額(張)", "支撐", "持倉淨損益", "異動"))
    details = []
    for f in facts:
        for m in f["material"][:3]:
            details.append(f"<li>🏛️ <b>{html.escape(f['name'])}</b> 官方重訊：{html.escape(m['title'])}</li>")
        for it in f["insider"][:3]:
            details.append(f"<li style='color:{UP}'>⚠️ <b>{html.escape(f['name'])}</b> "
                           f"{html.escape(fh.insider_text(it))}</li>")
    return (f"<h3>📋 盤後數據總表（程式直接取自官方資料，未經 AI）</h3>"
            f"<table style='border-collapse:collapse;font-size:13px;width:100%'><tr>{head}</tr>{''.join(rows)}</table>"
            + (f"<ul style='font-size:13px'>{''.join(details)}</ul>" if details else ""))


def error_box() -> str:
    """本次執行有步驟出錯時，在信件開頭列出錯誤摘要。"""
    if not RUN_ERRORS:
        return ""
    items = "".join(f"<li>{html.escape(e)}</li>" for e in RUN_ERRORS[:12])
    return ("<div style='border:1px solid #ef9a9a;background:#ffebee;padding:8px 12px;margin:8px 0;font-size:13px'>"
            "<b>⚠️ 本次執行有部分步驟出錯，以下內容已盡量以取得的資料產生：</b>"
            f"<ul style='margin:4px 0'>{items}</ul></div>")


def safe_table(facts: list[dict]) -> str:
    return guarded("數據總表", data_table, facts, default="<p>⚠️ 數據總表產生失敗。</p>")


def fallback_email(facts: list[dict], date_text: str, status: str) -> str:
    """完整戰報組不出來時的最小版信件：錯誤摘要 ＋ 已抓到的報價表。"""
    rows = "".join(
        f"<tr><td style='padding:4px 8px'>{html.escape(str(f.get('name') or f['symbol']))}</td>"
        f"<td style='padding:4px 8px;text-align:right'>{f['price']:,.2f}</td>"
        f"<td style='padding:4px 8px;text-align:right;color:{_color(f.get('pct') or 0)}'>"
        f"{'' if f.get('pct') is None else f'{f['pct']:+.2f}%'}</td></tr>"
        for f in facts if isinstance(f.get("price"), (int, float)))
    quotes = (f"<h3>📋 已取得的報價</h3><table style='border-collapse:collapse;font-size:13px'>"
              f"<tr><th style='padding:4px 8px'>股票</th><th style='padding:4px 8px'>收盤</th>"
              f"<th style='padding:4px 8px'>漲跌</th></tr>{rows}</table>") if rows else "<p>⚠️ 本次未取得任何報價。</p>"
    return (f"<div style=\"font-family:-apple-system,'Microsoft JhengHei',sans-serif;max-width:720px;margin:auto\">"
            f"<h2>📊 台股盤後戰報（簡化版）</h2><p style='color:#757575'>{date_text}｜{html.escape(status)}</p>"
            f"{error_box()}{quotes}"
            f"<p style='color:#9e9e9e;font-size:12px'>完整戰報產生失敗，系統改寄簡化版，避免漏信。內容僅供研究參考，不構成任何投資建議。</p></div>")


def build_email(facts: list[dict], report: str, date_text: str, source: str, status: str) -> str:
    held = [f["holding"] for f in facts if f.get("holding")]
    summary = ""
    if held:
        cost, net = sum(h["total_cost"] for h in held), sum(h["net"] for h in held)
        summary = (f"<p style='font-size:15px'>💼 持股帳面預估淨損益：<b style='color:{_color(net)}'>{net:+,.0f} 元"
                   f"（{net / cost * 100:+.2f}%）</b>｜總成本 {cost:,} 元｜市值 {sum(h['market_value'] for h in held):,.0f} 元</p>")
    return f"""<div style="font-family:-apple-system,'Microsoft JhengHei',sans-serif;max-width:720px;margin:auto;color:#212121">
<h2 style="margin-bottom:4px">📊 台股盤後重點與明日買賣點戰報</h2>
<p style="font-size:12px;color:{'#2e7d32' if status.startswith('☁️') else '#c62828'};margin:0 0 4px">{html.escape(status)}</p>
<p style="color:#757575;margin-top:0">{date_text}｜{source} {len(facts)} 檔｜三大法人單位：張（紅＝買超、綠＝賣超）</p>
{error_box()}
{summary}
{report}
<hr style="border:none;border-top:1px solid #e0e0e0;margin:20px 0">
{safe_table(facts)}
<p style="color:#9e9e9e;font-size:12px">資料來源：證交所 MIS 即時報價、證交所 T86／櫃買三大法人、上市櫃當日重大訊息、證交所／櫃買融資融券餘額、內部人持股轉讓事前申報、Yahoo Finance 日 K。
持倉損益以牌告手續費 0.1425%（整股低消 20 元）與證交稅預扣，未計退傭，可能與網站所選券商略有差異。
本戰報由 GitHub Actions 自動產生，內容僅供研究參考，不構成任何投資建議。</p>
</div>"""


def send_mail(subject: str, html_body: str) -> None:
    user = os.environ.get("GMAIL_USER", "").strip()
    password = os.environ.get("GMAIL_APP_PASSWORD", "").strip().replace(" ", "")
    if not user or not password:
        raise SystemExit("❌ 未設定 GMAIL_USER 或 GMAIL_APP_PASSWORD，無法寄信。")
    to = os.environ.get("MAIL_TO", "").strip() or user
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.attach(MIMEText(re.sub(r"<[^>]+>", "", html_body), "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    for attempt in (1, 2, 3):  # SMTP 偶發斷線：重試，不讓整封信因一次連線失敗而漏寄
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
                smtp.login(user, password)
                smtp.sendmail(user, [a.strip() for a in to.split(",")], msg.as_string())
            break
        except smtplib.SMTPAuthenticationError:
            raise  # 密碼錯誤重試也沒用
        except Exception as e:  # noqa: BLE001
            if attempt == 3:
                raise
            log(f"寄信失敗（第 {attempt} 次）：{type(e).__name__}，30 秒後重試")
            time.sleep(30)
    log("✅ 戰報已寄出")


def preview(body: str) -> None:
    """--dry-run：印出純文字並存 HTML 預覽檔（test-results/ 已列入 .gitignore），不寄信。"""
    out = Path("test-results/daily_alert_preview.html")
    out.parent.mkdir(exist_ok=True)
    out.write_text(f"<!DOCTYPE html><meta charset='utf-8'>{body}", encoding="utf-8")
    text = re.sub(r"</(?:li|p|h2|h3|tr)>", "\n", body)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    print(re.sub(r"[ \t]*\n\s*", "\n", text))
    print(f"🧪 Dry-run 完成，未寄信。預覽檔：{out.resolve()}")


def main(dry_run: bool = False) -> None:
    """每一步都有防護：任何單一步驟出錯都只記錄錯誤，最後仍寄出含錯誤摘要與已抓到報價的戰報。"""
    data, email, error = guarded("讀取雲端持股", load_cloud_portfolio, default=(None, None, None))
    holds = guarded("解析雲端持股", cloud.holdings, data, default={}) or {}
    # 雲端有資料：收藏的自選股 ＋ 持股（股數 > 0）合併去重，全部納入
    symbols = list(dict.fromkeys([*holds, *(guarded("解析雲端自選股", cloud.watchlist, data, default=[]) or [])]))
    if symbols:
        source = "雲端收藏與持股"
        status = (f"☁️ 已從 Supabase 雲端同步帳號（{email}）的收藏與持股（共 {len(symbols)} 檔，"
                  f"其中 💼 真實持倉 {len(holds)} 檔）")
    else:
        env_wl = os.environ.get("WATCHLIST", "").strip()
        symbols = parse_watchlist(env_wl or None)
        fallback = "GitHub WATCHLIST 變數" if env_wl else "預設清單"
        reason = error or (f"帳號（{email}）的雲端資料沒有任何自選股或持股" if data is not None else "找不到雲端資料")
        source, status = "自選股", f"⚠️ {reason}，暫以{fallback}發送（共 {len(symbols)} 檔）"
    log(status)
    collected = guarded("抓取行情與籌碼", collect, symbols, holds)
    if collected is None:  # 整個資料蒐集失敗：無法判斷是否開盤，平日照樣寄出錯誤通知，絕不無聲失敗
        facts, traded_today = [blank_fact(s) for s in symbols], pd.Timestamp.now(tz=TZ).weekday() < 5
    else:
        facts, traded_today = collected
    force = os.environ.get("FORCE_SEND", "").strip().lower() in ("1", "true", "yes")
    if not traded_today and not force and not dry_run:
        log("今天不是交易日（MIS 報價日期不是今天），略過寄信。手動測試請設定 FORCE_SEND=1。")
        return
    now = pd.Timestamp.now(tz=TZ)
    date_text = f"{now:%Y-%m-%d}（{'一二三四五六日'[now.weekday()]}）"
    report = guarded("產生戰報內容", build_report, facts, date_text)
    if report is None:  # 連規則引擎都失敗：改用最精簡的警示段落
        report = guarded("產生精簡警示", local_alert, facts, default="")
    body = guarded("組合信件", build_email, facts, report, date_text, source, status)
    if body is None:
        body = fallback_email(facts, date_text, status)
    if dry_run:
        preview(body)
        return
    send_mail(f"📊 台股盤後戰報 {pd.Timestamp.now(tz=TZ):%Y-%m-%d}｜{len(facts)} 檔重點與明日買賣點", body)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="台股每日盤後戰報")
    parser.add_argument("--dry-run", action="store_true", help="只產生並印出戰報，不寄信")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows 終端機預設 cp950，印 emoji 會中斷
    try:
        main(args.dry_run)
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001  最後一道防線：仍試著寄出錯誤通知，不讓使用者整天收不到信
        note_error("執行中斷", e)
        if not args.dry_run:
            try:
                now = pd.Timestamp.now(tz=TZ)
                send_mail(f"⚠️ 台股盤後戰報 {now:%Y-%m-%d}｜執行異常通知",
                          fallback_email([], f"{now:%Y-%m-%d}", "戰報流程中斷，請到 GitHub Actions 查看紀錄"))
            except BaseException as mail_err:  # noqa: BLE001
                log(f"❌ 錯誤通知也寄送失敗：{type(mail_err).__name__}")
        sys.exit(1)
