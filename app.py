"""台股新聞波動雷達 + AI 買賣點分析系統。"""

import os
import re
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import quote

import feedparser
import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
import yfinance as yf
from bs4 import BeautifulSoup
from plotly.subplots import make_subplots

import scenarios as mc

# 台股習慣：上漲紅、下跌綠
UP_COLOR = "#e53935"
DOWN_COLOR = "#2e7d32"
TZ = "Asia/Taipei"

COMMON_STOCKS = {
    "2330.TW": "台積電",
    "2317.TW": "鴻海",
    "2454.TW": "聯發科",
    "0050.TW": "元大台灣50",
    "0056.TW": "元大高股息",
    "2308.TW": "台達電",
    "2382.TW": "廣達",
    "2412.TW": "中華電",
    "2603.TW": "長榮",
    "2881.TW": "富邦金",
    "2882.TW": "國泰金",
    "2891.TW": "中信金",
    "3711.TW": "日月光投控",
}
DEFAULT_WATCHLIST = ["2330.TW", "2317.TW", "2454.TW", "0050.TW"]

# 潛力股雷達的預設掃描範圍：台股權值股與熱門中大型股（可在畫面上再加自訂代號）
SCAN_UNIVERSE = {
    # 半導體
    "2330.TW": "台積電", "2303.TW": "聯電", "2454.TW": "聯發科", "3711.TW": "日月光投控",
    "2379.TW": "瑞昱", "3034.TW": "聯詠", "3443.TW": "創意", "3661.TW": "世芯-KY",
    "2408.TW": "南亞科", "2344.TW": "華邦電", "2449.TW": "京元電子", "6488.TWO": "環球晶",
    "5347.TWO": "世界先進", "3105.TWO": "穩懋", "8299.TWO": "群聯",
    # AI 伺服器／電腦／網通
    "2317.TW": "鴻海", "2382.TW": "廣達", "3231.TW": "緯創", "6669.TW": "緯穎",
    "2357.TW": "華碩", "2376.TW": "技嘉", "2377.TW": "微星", "4938.TW": "和碩",
    "2345.TW": "智邦", "2395.TW": "研華", "3017.TW": "奇鋐", "2059.TW": "川湖",
    "3653.TW": "健策", "3533.TW": "嘉澤",
    # 電子零組件／光學／PCB
    "2308.TW": "台達電", "2327.TW": "國巨", "2301.TW": "光寶科", "3008.TW": "大立光",
    "3037.TW": "欣興", "2368.TW": "金像電", "2383.TW": "台光電",
    # 金融
    "2881.TW": "富邦金", "2882.TW": "國泰金", "2891.TW": "中信金", "2886.TW": "兆豐金",
    "2884.TW": "玉山金", "2885.TW": "元大金", "2892.TW": "第一金", "2880.TW": "華南金",
    "2883.TW": "凱基金", "5880.TW": "合庫金",
    # 航運／傳產／電信
    "2603.TW": "長榮", "2609.TW": "陽明", "2615.TW": "萬海", "2618.TW": "長榮航",
    "2610.TW": "華航", "2002.TW": "中鋼", "1301.TW": "台塑", "1303.TW": "南亞",
    "1326.TW": "台化", "6505.TW": "台塑化", "1101.TW": "台泥", "1216.TW": "統一",
    "2207.TW": "和泰車", "2912.TW": "統一超", "2412.TW": "中華電", "3045.TW": "台灣大",
    "4904.TW": "遠傳",
}
COMMON_STOCKS.update(SCAN_UNIVERSE)

SCAN_STRATEGIES = {
    "🏆 綜合潛力排行": "技術評分 40%、20 日動能 20%、量能 10%、營收成長 20%、估值 10% 加權，列出分數最高的 15 檔。",
    "🚀 突破新高": "股價距 60 日高點 3% 以內、站上月線，且近 5 日均量大於前 20 日均量 1.2 倍。",
    "📶 多頭排列量增": "收盤 > MA5 > MA20 > MA60 的多頭排列，且近期量能放大（量比 ≥ 1）。",
    "🔄 超賣反彈": "RSI ≤ 35，且出現 MACD 黃金交叉或收盤站回 MA5，留意跌深反彈。",
    "💎 成長價值": "營收年增 ≥ 20%、毛利率 ≥ 25%，且簡化 PEG（本益比 ÷ 營收成長%）≤ 1，成長性高但估值尚未過度反映。",
}
# 4～6 位數字（ETF 可能帶一個英文字尾，如 00631L），上市 .TW／上櫃 .TWO
SYMBOL_RE = re.compile(r"^\d{4,6}[A-Z]?\.(TW|TWO)$")

PERIODS = {"3mo": "近 3 個月", "6mo": "近 6 個月", "1y": "近 1 年"}

GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-2.5-pro"]

# 波動關鍵字：分類 → (徽章顏色, 關鍵字)
KEYWORD_GROUPS = {
    "營運財報": ("orange", ["法說會", "營收", "財報", "獲利", "EPS", "毛利率", "擴產", "訂單",
                          "砍單", "庫存", "漲價", "減產", "展望", "earnings", "guidance"]),
    "法人籌碼": ("violet", ["外資", "投信", "自營商", "目標價", "調升", "調降", "評等",
                          "upgrade", "downgrade"]),
    "股利": ("green", ["股利", "除息", "除權", "配息", "殖利率", "dividend"]),
    "總經政策": ("blue", ["降息", "升息", "聯準會", "Fed", "通膨", "關稅", "匯率", "制裁",
                         "出口管制", "tariff"]),
    "產業趨勢": ("primary", ["先進封裝", "AI", "供應鏈", "產能", "資本支出", "需求", "補貼",
                           "滲透率", "政策", "電動車", "伺服器", "運價"]),
}

# 產業趨勢新聞的搜尋關鍵字：個股指定 > yfinance industry > sector > 公司名稱
STOCK_TOPICS = {
    "2330.TW": "半導體 AI 先進封裝 產業趨勢",
    "2317.TW": "AI 伺服器 電動車 代工 產業趨勢",
    "2454.TW": "IC設計 AI 手機晶片 產業趨勢",
    "0050.TW": "台股 大盤 權值股 展望",
    "0056.TW": "高股息 ETF 台股 展望",
    "2308.TW": "電源 儲能 AI 資料中心 產業趨勢",
    "2382.TW": "AI 伺服器 供應鏈 產業趨勢",
    "2412.TW": "電信 5G 產業展望",
    "2603.TW": "貨櫃航運 運價 產業展望",
    "2881.TW": "金控 升降息 產業展望",
    "2882.TW": "金控 壽險 升降息 產業展望",
    "2891.TW": "金控 銀行 升降息 產業展望",
    "3711.TW": "先進封裝 封測 產業趨勢",
}
INDUSTRY_TOPICS = {
    "Semiconductors": "半導體 AI 晶片 產業趨勢",
    "Semiconductor Equipment & Materials": "半導體設備 材料 產業趨勢",
    "Computer Hardware": "AI 伺服器 供應鏈 產業趨勢",
    "Electronic Components": "電子零組件 AI 供應鏈 產業趨勢",
    "Communication Equipment": "網通 5G 產業趨勢",
    "Consumer Electronics": "消費電子 產業趨勢",
    "Electrical Equipment & Parts": "電源 儲能 電動車 產業趨勢",
    "Marine Shipping": "貨櫃航運 運價 產業展望",
    "Airlines": "航空 客運 貨運 產業展望",
    "Auto Parts": "汽車零組件 電動車 產業趨勢",
    "Steel": "鋼鐵 產業展望",
    "Specialty Chemicals": "石化 特用化學 產業展望",
    "Chemicals": "石化 產業展望",
    "Banks - Regional": "銀行 升降息 產業展望",
    "Insurance - Life": "壽險 產業展望",
    "Telecom Services": "電信 產業展望",
    "Biotechnology": "生技 新藥 產業趨勢",
}
SECTOR_TOPICS = {
    "Technology": "科技 AI 供應鏈 產業趨勢",
    "Financial Services": "金融 升降息 產業展望",
    "Industrials": "工業 機械 產業展望",
    "Consumer Cyclical": "消費 產業展望",
    "Consumer Defensive": "民生消費 產業展望",
    "Basic Materials": "原物料 產業展望",
    "Communication Services": "電信 媒體 產業展望",
    "Healthcare": "生技醫療 產業趨勢",
    "Energy": "能源 產業展望",
    "Utilities": "公用事業 綠能 產業展望",
    "Real Estate": "營建 房地產 展望",
}

SYSTEM_PROMPT = (
    "你是一位嚴謹的台股研究分析師。短線判斷只根據使用者提供的新聞標題、事件日期與技術指標；"
    "產業長線評估可運用你對產業結構與供應鏈的一般知識，但要標明屬於一般性產業認知，"
    "不得捏造具體數字、財測或新聞內容；資訊不足時請直接說明。全程使用繁體中文，以條列式輸出，"
    "並在結尾提醒內容僅供研究參考，不構成投資建議。"
)

st.set_page_config(page_title="台股新聞波動雷達 + AI 買賣點分析", page_icon="📡", layout="wide")


# =====================================================================
# 資料取得
# =====================================================================
@st.cache_data(ttl=600, show_spinner=False)
def load_history(symbol: str, period: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """回傳 (顯示區間資料, 完整資料)。多抓 2 年讓 MA60 / MACD 在區間起點就有值。"""
    df = yf.Ticker(symbol).history(period="2y", auto_adjust=False)
    if df.empty:
        return df, df
    df.index = df.index.tz_localize(None)
    df = add_indicators(df)
    months = {"3mo": 3, "6mo": 6, "1y": 12}[period]
    start = df.index[-1] - pd.DateOffset(months=months)
    return df[df.index >= start], df


@st.cache_data(ttl=86400, show_spinner=False)
def load_name(symbol: str) -> str:
    if symbol in COMMON_STOCKS:
        return COMMON_STOCKS[symbol]
    try:
        info = yf.Ticker(symbol).info
        return info.get("longName") or info.get("shortName") or symbol
    except Exception:
        return symbol


def clean_text(text: str) -> str:
    """去除 HTML 標籤與多餘空白。"""
    return " ".join(BeautifulSoup(text or "", "html.parser").get_text(" ").split())


@st.cache_data(ttl=900, show_spinner=False)
def fetch_google_news(query: str, limit: int = 20) -> list[dict]:
    url = f"https://news.google.com/rss/search?q={quote(query)}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    try:
        feed = feedparser.parse(url)
    except Exception:
        return []
    items = []
    for e in feed.entries[:limit]:
        published = None
        if getattr(e, "published_parsed", None):
            published = datetime(*e.published_parsed[:6], tzinfo=timezone.utc)
        source = (e.get("source") or {}).get("title") or "Google News"
        title = clean_text(e.get("title", ""))
        # Google News 標題尾端會附上「 - 來源」
        if title.endswith(f" - {source}"):
            title = title[: -len(source) - 3]
        items.append({"title": title, "link": e.get("link"), "published": published, "source": source})
    return items


@st.cache_data(ttl=900, show_spinner=False)
def fetch_yf_news(symbol: str) -> list[dict]:
    try:
        raw = yf.Ticker(symbol).news or []
    except Exception:
        return []
    items = []
    for n in raw:
        c = n.get("content") or n  # 新版格式包在 content 底下
        title = clean_text(c.get("title", ""))
        link = ((c.get("canonicalUrl") or {}).get("url")
                or (c.get("clickThroughUrl") or {}).get("url")
                or c.get("link"))
        published = None
        try:
            if c.get("pubDate"):
                published = pd.Timestamp(c["pubDate"]).to_pydatetime()
            elif c.get("providerPublishTime"):
                published = datetime.fromtimestamp(c["providerPublishTime"], tz=timezone.utc)
        except Exception:
            pass
        provider = c.get("provider")
        source = (provider.get("displayName") if isinstance(provider, dict) else None) \
            or c.get("publisher") or "Yahoo Finance"
        if title and link:
            items.append({"title": title, "link": link, "published": published, "source": source})
    return items


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_events(symbol: str) -> list[tuple[str, str]]:
    """近期除權息 / 財報日期（yfinance calendar + 配息紀錄）。"""
    t = yf.Ticker(symbol)
    events = []
    try:
        cal = t.calendar
        if isinstance(cal, pd.DataFrame):
            cal = cal.iloc[:, 0].to_dict() if not cal.empty else {}
    except Exception:
        cal = {}
    labels = {
        "Earnings Date": "財報／法說預估日",
        "Ex-Dividend Date": "除權息日",
        "Dividend Date": "股利發放日",
    }
    for key, label in labels.items():
        value = (cal or {}).get(key)
        if value is None:
            continue
        values = value if isinstance(value, (list, tuple)) else [value]
        dates = []
        for v in values:
            try:
                dates.append(pd.Timestamp(v).strftime("%Y-%m-%d"))
            except Exception:
                pass
        if dates:
            events.append((label, " ~ ".join(dates)))
    try:
        div = t.dividends
        if not div.empty:
            events.append(("最近一次配息", f"{div.index[-1]:%Y-%m-%d}，每股 {div.iloc[-1]:.2f} 元"))
    except Exception:
        pass
    return events


def find_keywords(text: str) -> list[tuple[str, str]]:
    """回傳 [(關鍵字, 分類)]。英文關鍵字不分大小寫並比對完整單字。"""
    found = []
    for group, (_, words) in KEYWORD_GROUPS.items():
        for w in words:
            if w.isascii():
                if re.search(rf"\b{re.escape(w)}\b", text, re.IGNORECASE):
                    found.append((w, group))
            elif w in text:
                found.append((w, group))
    return found


def collect_news(symbol: str, name: str, limit: int = 10) -> list[dict]:
    code = symbol.split(".")[0]
    query = f"{name} {code}" if name != symbol else code
    google = fetch_google_news(f"{query} when:7d")
    if len(google) < 5:  # 一週內新聞太少就放寬
        google = fetch_google_news(query)
    items = google + fetch_yf_news(symbol)

    oldest = datetime.min.replace(tzinfo=timezone.utc)
    items.sort(key=lambda x: x["published"] or oldest, reverse=True)
    seen, out = set(), []
    for it in items:
        key = re.sub(r"\W", "", it["title"])[:30]
        if not it["title"] or key in seen:
            continue
        seen.add(key)
        out.append({**it, "keywords": find_keywords(it["title"])})
        if len(out) >= limit:
            break
    return out


@st.cache_data(ttl=21600, show_spinner=False)
def fetch_fundamentals(symbol: str) -> dict:
    """yfinance ticker.info 的基本面與產業欄位；ETF 或查無資料時多數為 None。"""
    try:
        info = yf.Ticker(symbol).info or {}
    except Exception:
        info = {}
    keys = ["quoteType", "sector", "industry", "longBusinessSummary", "trailingPE", "forwardPE",
            "revenueGrowth", "grossMargins", "returnOnEquity", "marketCap"]
    return {k: info.get(k) for k in keys}


def industry_topic(symbol: str, name: str, fund: dict) -> str:
    if symbol in STOCK_TOPICS:
        return STOCK_TOPICS[symbol]
    if fund.get("industry") in INDUSTRY_TOPICS:
        return INDUSTRY_TOPICS[fund["industry"]]
    if fund.get("sector") in SECTOR_TOPICS:
        return SECTOR_TOPICS[fund["sector"]]
    return f"{name} 產業 展望"


def collect_industry_news(topic: str, exclude: list[dict], limit: int = 5) -> list[dict]:
    """中長線產業趨勢新聞：近 30 天優先，並排除已出現在個股新聞裡的標題。"""
    items = fetch_google_news(f"{topic} when:30d")
    if len(items) < limit * 2:
        items = items + fetch_google_news(topic)
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    items = sorted(items, key=lambda x: x["published"] or oldest, reverse=True)
    seen = {re.sub(r"\W", "", n["title"])[:30] for n in exclude}
    out = []
    for it in items:
        key = re.sub(r"\W", "", it["title"])[:30]
        if not it["title"] or key in seen:
            continue
        seen.add(key)
        out.append({**it, "keywords": find_keywords(it["title"])})
        if len(out) >= limit:
            break
    return out


# =====================================================================
# 技術指標與訊號
# =====================================================================
def compute_rsi(close: pd.Series, window: int = 14) -> pd.Series:
    """Wilder 平滑法計算 RSI。"""
    delta = close.diff()
    avg_gain = delta.clip(lower=0).ewm(alpha=1 / window, min_periods=window, adjust=False).mean()
    avg_loss = (-delta.clip(upper=0)).ewm(alpha=1 / window, min_periods=window, adjust=False).mean()
    return 100 - 100 / (1 + avg_gain / avg_loss)


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    c = df["Close"]
    for n in (5, 20, 60):
        df[f"MA{n}"] = c.rolling(n).mean()
    df["RSI"] = compute_rsi(c, 14)
    df["DIF"] = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    df["DEA"] = df["DIF"].ewm(span=9, adjust=False).mean()
    df["HIST"] = df["DIF"] - df["DEA"]
    return df


def macd_cross(df: pd.DataFrame, lookback: int = 3) -> str | None:
    """近 lookback 日內是否出現黃金交叉 / 死亡交叉。"""
    diff = df["HIST"].iloc[-(lookback + 1):]
    for prev, cur in zip(diff.iloc[::-1].iloc[1:], diff.iloc[::-1]):
        if prev <= 0 < cur:
            return "golden"
        if prev >= 0 > cur:
            return "dead"
    return None


def score_signals(df: pd.DataFrame) -> tuple[int, list[tuple[str, str, int]]]:
    last = df.iloc[-1]
    close, ma5, ma20, ma60, rsi = last["Close"], last["MA5"], last["MA20"], last["MA60"], last["RSI"]
    factors: list[tuple[str, str, int]] = []

    if close > ma5 > ma20 > ma60:
        factors.append(("均線排列", "多頭排列（價 > MA5 > MA20 > MA60）", 20))
    elif close < ma5 < ma20 < ma60:
        factors.append(("均線排列", "空頭排列（價 < MA5 < MA20 < MA60）", -20))
    else:
        factors.append(("均線排列", "均線糾結，無明確排列", 0))

    factors.append(("股價 vs MA20", "站上月線" if close > ma20 else "跌破月線", 10 if close > ma20 else -10))
    factors.append(("MA20 vs MA60", "月線在季線之上" if ma20 > ma60 else "月線在季線之下",
                    5 if ma20 > ma60 else -5))

    if rsi >= 70:
        factors.append(("RSI(14)", f"{rsi:.1f}，超買過熱", -5))
    elif rsi >= 50:
        factors.append(("RSI(14)", f"{rsi:.1f}，多方偏強", 10))
    elif rsi > 30:
        factors.append(("RSI(14)", f"{rsi:.1f}，空方偏強", -10))
    else:
        factors.append(("RSI(14)", f"{rsi:.1f}，超賣，留意反彈", 5))

    cross = macd_cross(df)
    if cross == "golden":
        factors.append(("MACD 交叉", "近 3 日黃金交叉", 10))
    elif cross == "dead":
        factors.append(("MACD 交叉", "近 3 日死亡交叉", -10))
    elif last["HIST"] > 0:
        factors.append(("MACD 交叉", "DIF 位於訊號線之上", 5))
    else:
        factors.append(("MACD 交叉", "DIF 位於訊號線之下", -5))

    factors.append(("MACD 零軸", "DIF 在零軸之上" if last["DIF"] > 0 else "DIF 在零軸之下",
                    5 if last["DIF"] > 0 else -5))

    score = int(max(0, min(100, 50 + sum(f[2] for f in factors))))
    return score, factors


def score_label(score: int) -> tuple[str, str]:
    if score >= 70:
        return "偏多", UP_COLOR
    if score >= 55:
        return "中性偏多", "#ef6c00"
    if score > 45:
        return "盤整", "#757575"
    if score > 30:
        return "中性偏空", "#558b2f"
    return "偏空", DOWN_COLOR


def trade_points(df: pd.DataFrame, support: float, resistance: float) -> tuple[list[str], list[str]]:
    last = df.iloc[-1]
    close, ma20, ma60, rsi = last["Close"], last["MA20"], last["MA60"], last["RSI"]
    cross = macd_cross(df)
    buys, risks = [], []

    buys.append(f"**回測支撐**：回落至 20 日支撐 **{support:,.2f}** 附近且止跌（量縮、下影線），可列為低接觀察區。")
    if close > ma20:
        buys.append(f"**月線守穩**：目前站上 MA20（**{ma20:,.2f}**），回測不破可視為多方延續。")
    else:
        buys.append(f"**站回月線**：若帶量站回 MA20（**{ma20:,.2f}**）之上，可視為轉強訊號。")
    buys.append(f"**突破壓力**：帶量突破 20 日壓力 **{resistance:,.2f}**，為波段轉強確認點。")
    if cross == "golden":
        buys.append("**MACD 黃金交叉**：近 3 日 DIF 上穿訊號線，短線動能翻多。")
    if rsi <= 30:
        buys.append(f"**RSI 超賣**：RSI {rsi:.1f} 已進入超賣區，留意止跌反彈訊號。")

    stop = support * 0.97
    risks.append(f"**停損參考**：收盤跌破 20 日支撐 **{support:,.2f}**，停損可設約 **{stop:,.2f}**"
                 f"（距現價 {(stop / close - 1) * 100:.1f}%）。")
    risks.append(f"**壓力區**：接近 **{resistance:,.2f}** 卻量縮無法突破，留意短線獲利了結賣壓。")
    if rsi >= 70:
        risks.append(f"**RSI 過熱**：RSI {rsi:.1f} 高於 70，追高風險升高，可分批減碼。")
    if cross == "dead":
        risks.append("**MACD 死亡交叉**：近 3 日 DIF 下穿訊號線，短線動能轉弱。")
    if close < ma20:
        risks.append(f"**月線反壓**：股價在 MA20（**{ma20:,.2f}**）之下，反彈至月線附近易遇賣壓。")
    if ma20 < ma60:
        risks.append(f"**中期趨勢偏弱**：月線低於季線 MA60（**{ma60:,.2f}**），波段操作宜保守。")
    return buys, risks


# =====================================================================
# AI 分析
# =====================================================================
def build_prompt(name, symbol, df, change, pct, support, resistance, vol_ratio,
                 score, label, factors, events, news, fund, topic, industry_news) -> str:
    last = df.iloc[-1]
    is_etf = fund.get("quoteType") == "ETF"
    summary = (fund.get("longBusinessSummary") or "無")[:1200]
    industry_lines = "\n".join(
        f"{i}. {fmt_time(n['published'])}｜{n['source']}｜{n['title']}"
        for i, n in enumerate(industry_news, 1)
    ) or "（未取得產業新聞）"
    factor_lines = "\n".join(f"- {n}：{s}（{p:+d} 分）" for n, s, p in factors)
    event_lines = "\n".join(f"- {k}：{v}" for k, v in events) or "- 無公布資料"
    news_lines = "\n".join(
        f"{i}. {fmt_time(n['published'])}｜{n['source']}｜{n['title']}"
        f"｜關鍵字：{'、'.join(k for k, _ in n['keywords']) or '無'}"
        for i, n in enumerate(news, 1)
    ) or "（未取得新聞）"
    return f"""股票：{name}（{symbol}）
資料日期：{df.index[-1]:%Y-%m-%d}
最新收盤：{last['Close']:,.2f}，單日漲跌：{change:+,.2f}（{pct:+.2f}%）

【技術指標】
- MA5={last['MA5']:,.2f}、MA20={last['MA20']:,.2f}、MA60={last['MA60']:,.2f}
- RSI(14)={last['RSI']:.1f}
- MACD：DIF={last['DIF']:.2f}、訊號線={last['DEA']:.2f}、柱狀體={last['HIST']:.2f}
- 近 20 日支撐={support:,.2f}、壓力={resistance:,.2f}
- 量比（今日量 / 20 日均量）={vol_ratio:.2f}
- 系統趨勢評分：{score}/100（{label}）
{factor_lines}

【近期事件】
{event_lines}

【最新個股新聞標題】（時間｜來源｜標題｜波動關鍵字）
{news_lines}

【基本面與產業背景】（來源：Yahoo Finance）
- 商品類型：{'ETF（請改以其追蹤指數與主要成分股的產業結構評估）' if is_etf else '個股'}
- 板塊（sector）：{fund.get('sector') or '無資料'}；細分產業（industry）：{fund.get('industry') or '無資料'}
- 本益比 TTM：{fmt_num(fund.get('trailingPE'))}；預估本益比：{fmt_num(fund.get('forwardPE'))}
- 營收成長率（YoY）：{fmt_pct(fund.get('revenueGrowth'))}；毛利率：{fmt_pct(fund.get('grossMargins'))}；ROE：{fmt_pct(fund.get('returnOnEquity'))}
- 公司簡介：{summary}

【中長線產業趨勢新聞】（搜尋關鍵字：{topic}）
{industry_lines}

請依下列格式輸出，具體價位請引用上方支撐、壓力與均線數值：
## 1. 近期可能造成股價劇烈波動的關鍵因素
## 2. 消息面與技術面是否一致
## 3. 買賣點觀察策略
### 短線（數日～2 週）
### 波段（1～3 個月）
### 風險提示
## 4. 產業願景與未來性評估
每個維度標題後面給 1～5 顆星評級，用 ★ 與 ☆ 共 5 個符號表示（例如 ★★★★☆ 4/5），再條列 2～4 點說明：
### (1) 產業生命週期與成長動能
（判斷產業處於爆發期、成長期或成熟／衰退期；說明未來 1～3 年的市場需求與成長驅動力）
### (2) 公司競爭護城河與市場地位
（供應鏈中的議價能力、技術領先度或市佔率優勢）
### (3) 基本面估值與成長匹配度
（結合本益比、營收成長率與毛利率，評估目前股價是否已提前反映未來利多；星等越高代表估值越合理）
### (4) 中長線結構性風險
（技術替代、地緣政治、產能過剩、景氣循環反轉等；星等越高代表風險越可控、越低代表風險越高）
## 5. 短線買賣點 × 長線產業願景 綜合結論
（用 2～4 句話整合短線技術面與長線產業面，例如：產業處於長線多頭但短線技術面過熱，建議拉回季線分批布局）
"""


def backend_api_key() -> str:
    """優先讀 st.secrets，其次環境變數；都沒有則回傳空字串。"""
    try:
        key = st.secrets.get("GEMINI_API_KEY", "")
    except Exception:  # 沒有 secrets.toml 時存取 st.secrets 會拋錯
        key = ""
    return str(key or os.environ.get("GEMINI_API_KEY", "")).strip()


def run_gemini(api_key: str, model: str, prompt: str) -> str:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    resp = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(system_instruction=SYSTEM_PROMPT, temperature=0.4),
    )
    return resp.text or "（AI 未回傳內容）"


# =====================================================================
# 小工具
# =====================================================================
def fmt_time(dt: datetime | None) -> str:
    if dt is None:
        return "時間不明"
    return pd.Timestamp(dt).tz_convert(TZ).strftime("%m/%d %H:%M")


def fmt_pct(v) -> str:
    return f"{v * 100:.1f}%" if isinstance(v, (int, float)) and pd.notna(v) else "無資料"


def fmt_num(v) -> str:
    return f"{v:.1f}" if isinstance(v, (int, float)) and pd.notna(v) else "無資料"


def render_news(items: list[dict]) -> None:
    for n in items:
        badges = " ".join(f":{KEYWORD_GROUPS[g][0]}-badge[{k}]" for k, g in n["keywords"])
        st.markdown(
            f"**[{md_escape(n['title'])}]({n['link']})**  \n"
            f"<span style='opacity:.6;font-size:13px'>{fmt_time(n['published'])}｜{n['source']}</span> {badges}",
            unsafe_allow_html=True,
        )


def md_escape(text: str) -> str:
    for ch, rep in (("[", "［"), ("]", "］"), ("$", r"\$"), ("*", r"\*"), ("_", r"\_")):
        text = text.replace(ch, rep)
    return text


def big_number(label: str, value: str, color: str) -> str:
    return (f"<div style='font-size:14px;opacity:.7'>{label}</div>"
            f"<div style='font-size:2rem;color:{color};font-weight:600'>{value}</div>")


# =====================================================================
# 自選股清單
# =====================================================================
def normalize_symbol(raw: str) -> str:
    """去空白、轉大寫；只打數字時自動補 .TW。"""
    s = (raw or "").strip().upper()
    return f"{s}.TW" if s and "." not in s else s


@st.cache_data(ttl=3600, show_spinner=False)
def has_price_data(symbol: str) -> bool:
    try:
        return not yf.Ticker(symbol).history(period="5d").empty
    except Exception:
        return False


def init_watchlist() -> None:
    """第一次載入時，從網址參數 ?wl=...&s=... 還原自選股與目前查看的股票。"""
    if "watchlist" not in st.session_state:
        raw = st.query_params.get("wl")
        if raw is None:
            wl = list(DEFAULT_WATCHLIST)
        else:
            wl = [normalize_symbol(s) for s in raw.split(",")]
            wl = [s for s in dict.fromkeys(wl) if SYMBOL_RE.match(s)]
        st.session_state.watchlist = wl
    if "symbol_input" not in st.session_state:
        start = normalize_symbol(st.query_params.get("s", ""))
        st.session_state.symbol_input = start or (st.session_state.watchlist or ["2330.TW"])[0]


def flash(kind: str, text: str) -> None:
    st.session_state.wl_msg = (kind, text)


def view_stock(symbol: str) -> None:
    st.session_state.symbol_input = symbol


def remove_stock(symbol: str) -> None:
    if symbol in st.session_state.watchlist:
        st.session_state.watchlist.remove(symbol)
        flash("info", f"已將 {symbol} 從自選股移除。")


def add_stock(raw: str | None = None) -> None:
    from_input = raw is None
    raw = st.session_state.get("new_symbol", "") if from_input else raw
    if from_input:
        st.session_state.new_symbol = ""
    sym = normalize_symbol(raw)
    if not sym:
        return
    if not SYMBOL_RE.match(sym):
        flash("error", f"「{raw}」格式不正確，請輸入如 2603.TW、2382、6488.TWO。")
        return
    # 只打數字且上市查無資料時，自動改試上櫃 .TWO
    if not has_price_data(sym) and "." not in raw and has_price_data(sym.replace(".TW", ".TWO")):
        sym = sym.replace(".TW", ".TWO")
    if sym in st.session_state.watchlist:
        flash("warning", f"{sym} 已經在自選股清單中。")
    elif not has_price_data(sym):
        flash("error", f"查不到 {sym} 的股價資料，請確認代號是否正確。")
    else:
        st.session_state.watchlist.append(sym)
        flash("success", f"已加入 {sym} {COMMON_STOCKS.get(sym, '')}")


def trend_light(score: int) -> tuple[str, str]:
    """多空燈號：偏多紅、偏空綠（台股習慣）。"""
    if score >= 55:
        return "🔴 偏多", UP_COLOR
    if score <= 45:
        return "🟢 偏空", DOWN_COLOR
    return "🟡 觀望", "#f9a825"


@st.cache_data(ttl=1800, show_spinner=False)
def run_monte_carlo(symbol: str, close: pd.Series, support: float, resistance: float,
                    days: int, n_sims: int, zero_drift: bool):
    params = mc.estimate_params(close)
    mu = 0.0 if zero_drift else params["mu"]
    seed = mc.stable_seed(symbol, close.index[-1].date(), days, n_sims, zero_drift)
    paths = mc.simulate_gbm(float(close.iloc[-1]), mu, params["sigma"], days, n_sims, seed)
    summ = mc.summarize(paths, float(close.iloc[-1]), support, resistance, mu, params["sigma"])
    return params, paths, summ


def fan_chart(full: pd.DataFrame, paths: np.ndarray, summ: dict, n_lines: int = 50) -> go.Figure:
    hist = full["Close"].iloc[-60:]
    days = paths.shape[1] - 1
    future = pd.bdate_range(hist.index[-1] + pd.Timedelta(days=1), periods=days)
    x = [hist.index[-1], *future]
    q = np.percentile(paths, [5, 25, 50, 75, 95], axis=0)

    fig = go.Figure()
    # 隨機路徑淡線：合併成一條 trace（以 None 斷開）提升效能
    xs, ys = [], []
    for p in paths[:n_lines]:
        xs += [*x, None]
        ys += [*p, None]
    fig.add_trace(go.Scatter(x=xs, y=ys, mode="lines", name=f"{n_lines} 條隨機路徑",
                             line=dict(color="rgba(120,144,156,0.25)", width=1), hoverinfo="skip"))
    for lo, hi, label, color in ((q[0], q[4], "90% 信賴區間", "rgba(30,136,229,0.15)"),
                                 (q[1], q[3], "50% 信賴區間", "rgba(30,136,229,0.30)")):
        fig.add_trace(go.Scatter(x=x, y=hi, mode="lines", line=dict(width=0), showlegend=False, hoverinfo="skip"))
        fig.add_trace(go.Scatter(x=x, y=lo, mode="lines", line=dict(width=0), fill="tonexty",
                                 fillcolor=color, name=label, hoverinfo="skip"))
    fig.add_trace(go.Scatter(x=x, y=q[2], mode="lines", name="中位數預測",
                             line=dict(color="#0d47a1", width=2.5)))
    fig.add_trace(go.Scatter(x=hist.index, y=hist, mode="lines", name="歷史收盤",
                             line=dict(color="#212121", width=2)))
    fig.add_hline(y=summ["resistance"], line_dash="dot", line_color=UP_COLOR,
                  annotation_text=f"20 日壓力 {summ['resistance']:,.2f}", annotation_position="top left")
    fig.add_hline(y=summ["support"], line_dash="dot", line_color=DOWN_COLOR,
                  annotation_text=f"20 日支撐 {summ['support']:,.2f}", annotation_position="bottom left")
    fig.update_layout(height=520, hovermode="x unified", margin=dict(l=10, r=10, t=30, b=10),
                      legend=dict(orientation="h", y=1.06, x=0), yaxis_title="股價")
    return fig


def final_hist_chart(paths: np.ndarray, summ: dict) -> go.Figure:
    fig = go.Figure(go.Histogram(x=paths[:, -1], nbinsx=60, marker_color="rgba(30,136,229,0.6)",
                                 name="到期價格分佈"))
    for key, label, color in (("p10", "悲觀 P10", DOWN_COLOR), ("p50", "中位數", "#0d47a1"),
                              ("p90", "樂觀 P90", UP_COLOR)):
        fig.add_vline(x=summ[key], line_dash="dash", line_color=color,
                      annotation_text=f"{label} {summ[key]:,.0f}")
    fig.add_vline(x=summ["s0"], line_color="#212121", annotation_text="現價", annotation_position="bottom right")
    fig.update_layout(height=300, margin=dict(l=10, r=10, t=30, b=10), showlegend=False,
                      xaxis_title="到期價格", yaxis_title="路徑數")
    return fig


def stock_snapshot(symbol: str, period: str) -> dict | None:
    try:
        _, full = load_history(symbol, period)
    except Exception:
        return None
    if full.empty or len(full) < 60:
        return None
    last, prev = full.iloc[-1], full.iloc[-2]
    score, _ = score_signals(full)
    return {
        "close": last["Close"],
        "pct": (last["Close"] / prev["Close"] - 1) * 100,
        "rsi": last["RSI"],
        "score": score,
    }


# =====================================================================
# 潛力股雷達
# =====================================================================
@st.cache_data(ttl=1800, show_spinner=False)
def download_prices(symbols: tuple[str, ...]) -> dict[str, pd.DataFrame]:
    """一次批次下載多檔一年股價並算好指標。"""
    raw = yf.download(list(symbols), period="1y", group_by="ticker", auto_adjust=False,
                      threads=True, progress=False)
    out = {}
    for s in symbols:
        try:
            d = raw[s].dropna(subset=["Close"]).copy()
        except KeyError:
            continue
        if len(d) >= 70:
            if d.index.tz is not None:
                d.index = d.index.tz_localize(None)
            out[s] = add_indicators(d)
    return out


def scan_row(sym: str, d: pd.DataFrame, fund: dict) -> dict:
    c, last = d["Close"], d.iloc[-1]
    score, _ = score_signals(d)
    ret = lambda n: (c.iloc[-1] / c.iloc[-1 - n] - 1) * 100  # noqa: E731
    vol_ratio = d["Volume"].iloc[-5:].mean() / max(d["Volume"].iloc[-25:-5].mean(), 1)
    high60 = d["High"].iloc[-60:].max()
    pe, growth = fund.get("trailingPE"), fund.get("revenueGrowth")
    peg = pe / (growth * 100) if isinstance(pe, (int, float)) and isinstance(growth, (int, float)) \
        and pe > 0 and growth > 0 else None
    gross = fund.get("grossMargins")
    return {
        "代號": sym,
        "名稱": COMMON_STOCKS.get(sym, sym.split(".")[0]),
        "收盤": last["Close"],
        "漲跌幅%": ret(1),
        "5日%": ret(5),
        "20日%": ret(20),
        "60日%": ret(60),
        "RSI": last["RSI"],
        "技術評分": score,
        "量比": vol_ratio,
        "距60日高%": (last["Close"] / high60 - 1) * 100,
        "營收成長%": growth * 100 if isinstance(growth, (int, float)) else None,
        "毛利率%": gross * 100 if isinstance(gross, (int, float)) else None,
        "本益比": pe if isinstance(pe, (int, float)) else None,
        "PEG": peg,
        "多頭排列": bool(last["Close"] > last["MA5"] > last["MA20"] > last["MA60"]),
        "站上月線": bool(last["Close"] > last["MA20"]),
        "站上MA5": bool(last["Close"] > last["MA5"]),
        "MACD交叉": macd_cross(d),
    }


def highlight_tags(r: pd.Series) -> str:
    tags = []
    if r["多頭排列"]:
        tags.append("多頭排列")
    if r["距60日高%"] >= -3:
        tags.append("近60日新高")
    if r["量比"] >= 1.5:
        tags.append(f"量增{r['量比']:.1f}x")
    if r["MACD交叉"] == "golden":
        tags.append("MACD金叉")
    if r["RSI"] <= 30:
        tags.append("RSI超賣")
    elif r["RSI"] >= 70:
        tags.append("RSI過熱")
    if pd.notna(r["營收成長%"]) and r["營收成長%"] >= 20:
        tags.append(f"營收+{r['營收成長%']:.0f}%")
    if pd.notna(r["PEG"]) and r["PEG"] <= 1:
        tags.append(f"PEG {r['PEG']:.2f}")
    return "、".join(tags)


def run_scan(symbols: list[str]) -> pd.DataFrame:
    """下載股價 → 平行抓基本面 → 計算指標與潛力分數。"""
    from concurrent.futures import ThreadPoolExecutor

    progress = st.progress(0.0, text="批次下載股價中…")
    prices = download_prices(tuple(symbols))
    syms = list(prices)
    funds: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for i, (s, f) in enumerate(zip(syms, pool.map(fetch_fundamentals, syms)), 1):
            funds[s] = f
            progress.progress(i / max(len(syms), 1), text=f"抓取基本面資料 {i}/{len(syms)}…")
    progress.empty()

    df = pd.DataFrame([scan_row(s, prices[s], funds[s]) for s in syms])
    if df.empty:
        return df
    pct_rank = lambda col, asc=True: (df[col].rank(pct=True, ascending=asc) * 100).fillna(50)  # noqa: E731
    df["潛力分數"] = (
        0.4 * df["技術評分"]
        + 0.2 * pct_rank("20日%")
        + 0.1 * pct_rank("量比")
        + 0.2 * pct_rank("營收成長%")
        + 0.1 * pct_rank("PEG", asc=False)
    ).round(0).astype(int)
    df["亮點"] = df.apply(highlight_tags, axis=1)
    return df.sort_values("潛力分數", ascending=False).reset_index(drop=True)


def apply_strategy(df: pd.DataFrame, strategy: str) -> pd.DataFrame:
    if strategy == "🚀 突破新高":
        df = df[(df["距60日高%"] >= -3) & df["站上月線"] & (df["量比"] >= 1.2)]
    elif strategy == "📶 多頭排列量增":
        df = df[df["多頭排列"] & (df["量比"] >= 1.0)]
    elif strategy == "🔄 超賣反彈":
        df = df[(df["RSI"] <= 35) & ((df["MACD交叉"] == "golden") | df["站上MA5"])]
    elif strategy == "💎 成長價值":
        df = df[(df["營收成長%"] >= 20) & (df["毛利率%"] >= 25) & (df["PEG"] <= 1)]
    else:
        df = df.head(15)
    return df


def build_scan_prompt(strategy: str, picks: pd.DataFrame) -> str:
    lines = []
    for _, r in picks.iterrows():
        lines.append(
            f"- {r['名稱']}（{r['代號']}）：潛力分數 {r['潛力分數']}、收盤 {r['收盤']:,.2f}、"
            f"20日 {r['20日%']:+.1f}%、60日 {r['60日%']:+.1f}%、RSI {r['RSI']:.1f}、技術評分 {r['技術評分']}、"
            f"量比 {r['量比']:.2f}、距60日高 {r['距60日高%']:+.1f}%、"
            f"營收成長 {fmt_num(r['營收成長%'])}%、毛利率 {fmt_num(r['毛利率%'])}%、"
            f"本益比 {fmt_num(r['本益比'])}、PEG {fmt_num(r['PEG'])}｜亮點：{r['亮點'] or '無'}"
        )
    return f"""以下是台股潛力股雷達依「{strategy}」策略篩出的前 {len(picks)} 檔股票與量化數據：
{chr(10).join(lines)}

請用繁體中文、條列式輸出：
## 1. 逐檔潛力解讀
每檔一個小標題，說明：潛力邏輯（技術面 + 基本面 + 所屬產業的一般性趨勢）、主要風險、可觀察的進場條件（引用數據，例如回測月線、突破前高）。
## 2. 橫向比較
哪 1～2 檔的「趨勢 × 成長 × 估值」最均衡？哪些屬於短線過熱或基本面支撐不足？
## 3. 操作提醒
分批布局、停損紀律與產業集中度風險。
"""


# =====================================================================
# 側邊欄
# =====================================================================
init_watchlist()

with st.sidebar:
    st.header("⚙️ 查詢設定")
    st.text_input("股票代號（可自行輸入，上櫃股請用 .TWO）", key="symbol_input")
    symbol = normalize_symbol(st.session_state.symbol_input)
    period = st.radio("圖表區間", list(PERIODS), format_func=PERIODS.get, index=1)
    if symbol and SYMBOL_RE.match(symbol) and symbol not in st.session_state.watchlist:
        st.button(f"⭐ 將 {symbol} 加入自選股", on_click=add_stock, args=(symbol,), width="stretch")

    st.divider()
    st.header("⭐ 自選股管理")
    with st.form("add_form", clear_on_submit=False, border=False):
        a1, a2 = st.columns([3, 2], vertical_alignment="bottom")
        a1.text_input("新增自選股", key="new_symbol", placeholder="例：2603.TW、2382")
        a2.form_submit_button("加入清單", on_click=add_stock, width="stretch")
    if msg := st.session_state.pop("wl_msg", None):
        getattr(st, msg[0])(msg[1])

    if not st.session_state.watchlist:
        st.caption("清單是空的，請在上方新增股票。")
    for sym in st.session_state.watchlist:
        r1, r2, r3 = st.columns([3, 1.4, 1.4], vertical_alignment="center")
        label = f"**{COMMON_STOCKS.get(sym, sym.split('.')[0])}** {sym}"
        r1.markdown(f"▶ {label}" if sym == symbol else label)
        r2.button("查看", key=f"view_{sym}", on_click=view_stock, args=(sym,), width="stretch")
        r3.button("刪除", key=f"del_{sym}", on_click=remove_stock, args=(sym,), width="stretch")
    st.caption("🔖 清單已同步到網址，把這個頁面加入書籤，下次打開清單就會還原。")

    st.divider()
    st.header("🤖 AI 設定")
    api_key = backend_api_key()
    if api_key:
        st.success("🔐 已從後台 Secrets／環境變數讀取 Gemini API Key")
    else:
        api_key = st.text_input(
            "Gemini API Key（備用手動輸入）", type="password",
            help="到 https://aistudio.google.com/apikey 免費申請。手動輸入的金鑰只在這次瀏覽使用，不會被儲存。",
        ).strip()
        st.caption(
            "💡 建議到後台設定，免每次輸入：本機建立 `.streamlit/secrets.toml` 寫入 "
            "`GEMINI_API_KEY = \"你的金鑰\"`；部署到 Streamlit Cloud 則在 App settings → Secrets 設定。"
        )
        if not api_key:
            st.info("目前顯示「量化技術面買賣點分析」。\n\n填入免費 Gemini API Key，可解鎖「AI 新聞與買賣點綜合解讀」。")
    with st.expander("進階：選擇 Gemini 模型"):
        model = st.selectbox("模型", GEMINI_MODELS, index=0)
    st.caption("資料來源：Yahoo Finance、Google News（股價約有 15–20 分鐘延遲）")

# 同步到網址參數，加入書籤即可保存自選股與目前查看的股票
st.query_params["wl"] = ",".join(st.session_state.watchlist)
st.query_params["s"] = symbol

st.title("📡 台股新聞波動雷達 + AI 買賣點分析")

# =====================================================================
# 自選股即時總覽看板
# =====================================================================
with st.expander("⭐ 我的自選股總覽看板", expanded=True):
    wl = st.session_state.watchlist
    if not wl:
        st.caption("自選股清單是空的，請在左側邊欄新增。")
    per_row = 4
    for i in range(0, len(wl), per_row):
        cols = st.columns(per_row)
        for col, sym in zip(cols, wl[i:i + per_row]):
            with col.container(border=True):
                snap = stock_snapshot(sym, period)
                title = f"{COMMON_STOCKS.get(sym) or load_name(sym)}"
                st.markdown(f"**{md_escape(title)}** <span style='opacity:.6'>{sym}</span>",
                            unsafe_allow_html=True)
                if snap is None:
                    st.caption("暫無資料")
                    continue
                pct_color = UP_COLOR if snap["pct"] > 0 else DOWN_COLOR if snap["pct"] < 0 else "#757575"
                light, light_color = trend_light(snap["score"])
                st.markdown(
                    f"<div style='font-size:1.5rem;font-weight:600'>{snap['close']:,.2f}"
                    f" <span style='font-size:1rem;color:{pct_color}'>{snap['pct']:+.2f}%</span></div>"
                    f"<div style='font-size:13px'>RSI {snap['rsi']:.1f}｜評分 {snap['score']}｜"
                    f"<b style='color:{light_color}'>{light}</b></div>",
                    unsafe_allow_html=True,
                )
                st.button("查看分析" if sym != symbol else "分析中 ▶", key=f"board_{sym}",
                          on_click=view_stock, args=(sym,), disabled=sym == symbol, width="stretch")
    st.caption("燈號依趨勢評分：≥55 偏多、46–54 觀望、≤45 偏空。漲紅跌綠。")

if not symbol:
    st.info("請在左側輸入股票代號。")
    st.stop()

with st.spinner("載入股價資料中…"):
    df, full = load_history(symbol, period)

if df.empty or len(full) < 60:
    st.error(f"找不到 {symbol} 的足夠資料，請確認代號是否正確（例如 2330.TW、6488.TWO）。")
    st.stop()

name = load_name(symbol)

# =====================================================================
# 頂部資訊卡
# =====================================================================
last, prev = full.iloc[-1], full.iloc[-2]
change = last["Close"] - prev["Close"]
pct = change / prev["Close"] * 100
color = UP_COLOR if change > 0 else DOWN_COLOR if change < 0 else "#757575"
arrow = "▲" if change > 0 else "▼" if change < 0 else "－"

recent = full.iloc[-20:]
support, resistance = recent["Low"].min(), recent["High"].max()
vol_ratio = last["Volume"] / full["Volume"].iloc[-21:-1].mean()

c1, c2, c3, c4 = st.columns(4)
c1.metric("股票", name, symbol)
c2.metric("最新收盤價", f"{last['Close']:,.2f}", f"資料日期 {full.index[-1]:%Y-%m-%d}", delta_color="off")
c3.markdown(big_number("漲跌金額", f"{arrow} {abs(change):,.2f}", color), unsafe_allow_html=True)
c4.markdown(big_number("漲跌幅", f"{arrow} {abs(pct):.2f}%", color), unsafe_allow_html=True)

# =====================================================================
# 資料蒐集（兩個分頁與 AI 共用）
# =====================================================================
with st.spinner("蒐集最新新聞、事件與產業資料中…"):
    news = collect_news(symbol, name)
    events = fetch_events(symbol)
    fund = fetch_fundamentals(symbol)
    topic = industry_topic(symbol, name, fund)
    industry_news = collect_industry_news(topic, news)

score, factors = score_signals(full)
label, label_color = score_label(score)
buys, risks = trade_points(full, support, resistance)

tab_short, tab_long, tab_scan, tab_sim = st.tabs(
    ["📈 短線技術與新聞買賣點", "🔭 產業願景與未來性評估", "🔍 潛力股雷達", "🎲 未來走勢模擬與全劇本推演"]
)

with tab_short:
    # =====================================================================
    # 多空訊號儀表板
    # =====================================================================
    st.subheader("🎯 量化技術面買賣點分析")

    g_col, f_col = st.columns([1, 1.3])
    with g_col:
        gauge = go.Figure(go.Indicator(
            mode="gauge+number",
            value=score,
            number={"suffix": " 分"},
            title={"text": f"多空趨勢評分：<b style='color:{label_color}'>{label}</b>"},
            gauge={
                "axis": {"range": [0, 100]},
                "bar": {"color": "#424242", "thickness": 0.25},
                "steps": [
                    {"range": [0, 30], "color": "#a5d6a7"},
                    {"range": [30, 45], "color": "#dcedc8"},
                    {"range": [45, 55], "color": "#eeeeee"},
                    {"range": [55, 70], "color": "#ffcdd2"},
                    {"range": [70, 100], "color": "#ef9a9a"},
                ],
            },
        ))
        gauge.update_layout(height=280, margin=dict(l=20, r=20, t=60, b=10))
        st.plotly_chart(gauge, width="stretch")
    with f_col:
        st.markdown("**評分依據**（基準 50 分）")
        st.dataframe(
            pd.DataFrame(factors, columns=["項目", "狀態", "加減分"]),
            hide_index=True, width="stretch",
        )
        k1, k2, k3, k4 = st.columns(4)
        k1.metric("20 日支撐", f"{support:,.2f}")
        k2.metric("20 日壓力", f"{resistance:,.2f}")
        k3.metric("MA60", f"{last['MA60']:,.2f}")
        k4.metric("量比", f"{vol_ratio:.2f}")

    b_col, r_col = st.columns(2)
    with b_col:
        st.markdown(f"<h4 style='color:{UP_COLOR}'>📈 偏多觀察點（買點參考）</h4>", unsafe_allow_html=True)
        st.markdown("\n".join(f"- {b}" for b in buys))
    with r_col:
        st.markdown(f"<h4 style='color:{DOWN_COLOR}'>⚠️ 風險警示點（賣點／停損參考）</h4>", unsafe_allow_html=True)
        st.markdown("\n".join(f"- {r}" for r in risks))

    # =====================================================================
    # 技術線圖：K 線 + 均線 + 成交量 + RSI + MACD
    # =====================================================================
    st.subheader("📊 技術線圖")
    fig = make_subplots(
        rows=4, cols=1, shared_xaxes=True, vertical_spacing=0.03,
        row_heights=[0.5, 0.15, 0.17, 0.18],
        subplot_titles=("", "成交量（張）", "RSI (14)", "MACD (12, 26, 9)"),
    )
    fig.add_trace(go.Candlestick(
        x=df.index, open=df["Open"], high=df["High"], low=df["Low"], close=df["Close"], name="K 線",
        increasing=dict(line=dict(color=UP_COLOR), fillcolor=UP_COLOR),
        decreasing=dict(line=dict(color=DOWN_COLOR), fillcolor=DOWN_COLOR),
    ), row=1, col=1)
    for col, c in (("MA5", "#fb8c00"), ("MA20", "#1e88e5"), ("MA60", "#8e24aa")):
        fig.add_trace(go.Scatter(x=df.index, y=df[col], name=col, line=dict(color=c, width=1.5)), row=1, col=1)
    fig.add_hline(y=support, line_dash="dot", line_color=DOWN_COLOR, row=1, col=1,
                  annotation_text=f"支撐 {support:,.2f}", annotation_position="bottom left")
    fig.add_hline(y=resistance, line_dash="dot", line_color=UP_COLOR, row=1, col=1,
                  annotation_text=f"壓力 {resistance:,.2f}", annotation_position="top left")

    vol_colors = [UP_COLOR if c >= o else DOWN_COLOR for o, c in zip(df["Open"], df["Close"])]
    fig.add_trace(go.Bar(x=df.index, y=df["Volume"] / 1000, name="成交量", marker_color=vol_colors,
                         showlegend=False), row=2, col=1)

    fig.add_trace(go.Scatter(x=df.index, y=df["RSI"], name="RSI(14)", line=dict(color="#6d4c41", width=1.5),
                             showlegend=False), row=3, col=1)
    fig.add_hline(y=70, line_dash="dash", line_color=UP_COLOR, row=3, col=1, annotation_text="超買 70")
    fig.add_hline(y=30, line_dash="dash", line_color=DOWN_COLOR, row=3, col=1, annotation_text="超賣 30")

    hist_colors = [UP_COLOR if h >= 0 else DOWN_COLOR for h in df["HIST"]]
    fig.add_trace(go.Bar(x=df.index, y=df["HIST"], name="MACD 柱", marker_color=hist_colors,
                         showlegend=False), row=4, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=df["DIF"], name="DIF", line=dict(color="#fb8c00", width=1.3),
                             showlegend=False), row=4, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=df["DEA"], name="訊號線", line=dict(color="#1e88e5", width=1.3),
                             showlegend=False), row=4, col=1)

    fig.update_layout(
        height=900, xaxis_rangeslider_visible=False, hovermode="x unified",
        legend=dict(orientation="h", y=1.03, x=0), margin=dict(l=10, r=10, t=30, b=10),
    )
    fig.update_xaxes(rangebreaks=[dict(bounds=["sat", "mon"])])
    fig.update_yaxes(range=[0, 100], row=3, col=1)
    st.plotly_chart(fig, width="stretch")

    # =====================================================================
    # 新聞波動雷達
    # =====================================================================
    st.subheader("📰 新聞波動雷達")

    n_col, e_col = st.columns([2, 1])
    with e_col:
        st.subheader("📅 近期除權息／財報")
        if events:
            for k, v in events:
                st.markdown(f"- **{k}**：{v}")
        else:
            st.caption("目前無公布資料。")

        st.subheader("🔥 波動關鍵字熱度")
        counter = Counter((k, g) for n in news for k, g in n["keywords"])
        if counter:
            st.markdown(" ".join(
                f":{KEYWORD_GROUPS[g][0]}-badge[{k} ×{c}]" for (k, g), c in counter.most_common()
            ))
            hot = sum(1 for n in news if n["keywords"])
            st.caption(f"{len(news)} 則新聞中有 {hot} 則含波動關鍵字。")
        else:
            st.caption("最新新聞中未出現波動關鍵字。")
        st.caption("　".join(f":{c}-badge[{g}]" for g, (c, _) in KEYWORD_GROUPS.items()))

    with n_col:
        st.subheader(f"🗞️ 最新 {len(news)} 則相關新聞")
        if not news:
            st.warning("暫時抓不到新聞，請稍後再試。")
        render_news(news)

# =====================================================================
# 產業願景與未來性評估
# =====================================================================
with tab_long:
    is_etf = fund.get("quoteType") == "ETF"
    st.subheader("🏭 產業定位與基本面")
    if is_etf:
        st.info("這是 ETF，沒有單一公司的財務數據；AI 會改以追蹤指數與主要成分股的產業結構評估。")
    s1, s2, s3 = st.columns([1, 1.6, 1])
    s1.metric("所屬板塊（sector）", fund.get("sector") or "無資料")
    s2.metric("細分產業（industry）", fund.get("industry") or "無資料")
    cap = fund.get("marketCap")
    s3.metric("市值", f"{cap / 1e8:,.0f} 億" if isinstance(cap, (int, float)) else "無資料")

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("本益比（TTM）", fmt_num(fund.get("trailingPE")))
    m2.metric("預估本益比", fmt_num(fund.get("forwardPE")))
    m3.metric("營收成長率（YoY）", fmt_pct(fund.get("revenueGrowth")))
    m4.metric("毛利率", fmt_pct(fund.get("grossMargins")))
    m5.metric("ROE", fmt_pct(fund.get("returnOnEquity")))

    pe, growth = fund.get("trailingPE"), fund.get("revenueGrowth")
    if isinstance(pe, (int, float)) and isinstance(growth, (int, float)) and growth > 0:
        peg = pe / (growth * 100)
        verdict = "偏便宜" if peg < 1 else "大致合理" if peg <= 2 else "偏貴，股價可能已提前反映成長"
        st.markdown(f"**估值溫度計**：本益比 ÷ 營收成長率(%) ≈ **{peg:.2f}**（{verdict}）")
        st.caption("以營收成長近似獲利成長的簡化 PEG：< 1 偏便宜、1～2 合理、> 2 偏貴。僅供快速篩選參考。")
    elif not is_etf:
        st.caption("營收成長率為負或資料不足，無法計算估值溫度計。")

    if fund.get("longBusinessSummary"):
        with st.expander("📄 公司簡介（Yahoo Finance 英文原文）"):
            st.write(fund["longBusinessSummary"])

    st.subheader("📡 中長線產業趨勢新聞")
    st.caption(f"搜尋關鍵字：{topic}（近 30 天優先）")
    if industry_news:
        render_news(industry_news)
    else:
        st.warning("暫時抓不到產業趨勢新聞，請稍後再試。")

    st.subheader("⭐ 四大維度星等評估")
    st.markdown(
        "- (1) 產業生命週期與成長動能\n"
        "- (2) 公司競爭護城河與市場地位\n"
        "- (3) 基本面估值與成長匹配度\n"
        "- (4) 中長線結構性風險\n\n"
        "以上四項的 1～5 星評級與說明，以及「短線買賣點 × 長線產業願景」綜合結論，"
        "請按頁面下方的 **🚀 一鍵啟動 AI 綜合買賣點分析** 產生。"
    )

# =====================================================================
# 潛力股雷達
# =====================================================================
with tab_scan:
    st.subheader("🔍 潛力股雷達")
    st.caption(f"預設掃描 {len(SCAN_UNIVERSE)} 檔台股權值股與熱門中大型股，"
               "綜合技術面、動能、量能、營收成長與估值找出潛力股。")

    o1, o2 = st.columns([1, 1])
    include_wl = o1.checkbox("一併掃描我的自選股", value=True)
    extra_raw = o2.text_input("額外加入代號（逗號或空白分隔）", placeholder="例：2603、6488.TWO、3529")
    extra = [normalize_symbol(s) for s in re.split(r"[,\s，、]+", extra_raw) if s.strip()]
    bad = [s for s in extra if not SYMBOL_RE.match(s)]
    if bad:
        st.warning(f"以下代號格式不正確，已略過：{'、'.join(bad)}")
    universe = list(dict.fromkeys(
        list(SCAN_UNIVERSE)
        + (st.session_state.watchlist if include_wl else [])
        + [s for s in extra if SYMBOL_RE.match(s)]
    ))

    if st.button(f"🔍 開始掃描（{len(universe)} 檔）", type="primary"):
        with st.spinner("掃描中，第一次約需 20–60 秒（之後 30 分鐘內有快取）…"):
            st.session_state["scan"] = {
                "df": run_scan(universe),
                "time": pd.Timestamp.now(tz=TZ).strftime("%m/%d %H:%M"),
            }

    scan = st.session_state.get("scan")
    if not scan:
        st.info("按下「開始掃描」產生潛力股排行。")
    elif scan["df"].empty:
        st.error("掃描失敗或查無資料，請稍後再試。")
    else:
        all_df = scan["df"]
        strategy = st.radio("選股策略", list(SCAN_STRATEGIES), horizontal=True)
        st.caption(f"📐 {SCAN_STRATEGIES[strategy]}　｜　掃描時間 {scan['time']}，共 {len(all_df)} 檔有效資料")
        picks = apply_strategy(all_df, strategy)

        if picks.empty:
            st.warning("目前沒有符合這個策略的股票，換個策略看看。")
        else:
            show_cols = ["名稱", "代號", "潛力分數", "收盤", "漲跌幅%", "20日%", "RSI",
                         "量比", "營收成長%", "本益比", "PEG", "亮點"]
            pct_color = lambda v: (f"color:{UP_COLOR}" if v > 0 else f"color:{DOWN_COLOR}" if v < 0 else "") \
                if pd.notna(v) else ""  # noqa: E731
            styled = picks[show_cols].style.map(pct_color, subset=["漲跌幅%", "20日%"])
            st.dataframe(
                styled, hide_index=True, width="stretch",
                column_config={
                    "潛力分數": st.column_config.ProgressColumn("潛力分數", min_value=0, max_value=100, format="%d"),
                    "收盤": st.column_config.NumberColumn(format="%.2f"),
                    "漲跌幅%": st.column_config.NumberColumn(format="%+.2f%%"),
                    "20日%": st.column_config.NumberColumn(format="%+.1f%%"),
                    "RSI": st.column_config.NumberColumn(format="%.1f"),
                    "量比": st.column_config.NumberColumn(format="%.2f"),
                    "營收成長%": st.column_config.NumberColumn(format="%+.1f%%"),
                    "本益比": st.column_config.NumberColumn(format="%.1f"),
                    "PEG": st.column_config.NumberColumn(format="%.2f"),
                    "亮點": st.column_config.TextColumn(width="large"),
                },
            )

            p1, p2, p3 = st.columns([2, 1, 1], vertical_alignment="bottom")
            pick = p1.selectbox("選一檔進一步動作", picks["代號"].tolist(),
                                format_func=lambda s: f"{COMMON_STOCKS.get(s, s)} {s}")
            p2.button("📈 查看完整分析", on_click=view_stock, args=(pick,), width="stretch")
            p3.button("⭐ 加入自選股", on_click=add_stock, args=(pick,), width="stretch",
                      disabled=pick in st.session_state.watchlist)

            st.markdown("##### 🤖 AI 潛力股解讀")
            top = picks.head(5)
            scan_ai_key = (strategy, scan["time"])
            if not api_key:
                st.caption("填入 Gemini API Key 後，可讓 AI 解讀前 5 檔的潛力邏輯與風險。")
            elif st.button(f"🤖 AI 解讀前 {len(top)} 檔潛力股"):
                with st.spinner(f"Gemini（{model}）分析中，約需 20–60 秒…"):
                    try:
                        st.session_state["scan_ai"] = {
                            "key": scan_ai_key,
                            "text": run_gemini(api_key, model, build_scan_prompt(strategy, top)),
                        }
                    except Exception as e:
                        st.error(f"AI 分析失敗：{e}")
            scan_ai = st.session_state.get("scan_ai")
            if scan_ai and scan_ai["key"] == scan_ai_key:
                with st.container(border=True):
                    st.markdown(scan_ai["text"].replace("$", r"\$"))

        st.caption("⚠️ 潛力分數為量化規則計算，基本面資料來自 Yahoo Finance，可能有缺漏或延遲；僅供研究參考。")

# =====================================================================
# 未來走勢模擬與全劇本推演
# =====================================================================
with tab_sim:
    st.subheader("🎲 蒙地卡羅千次股價模擬")
    st.caption("以過去 1 年日報酬率與波動率，用幾何布朗運動（GBM）模擬大量未來股價路徑，"
               "估計各價位與劇本的發生機率。")
    o1, o2, o3 = st.columns([1, 1, 1.4])
    sim_days = o1.select_slider("模擬天數（交易日）", options=[30, 60, 90], value=30)
    sim_n = o2.select_slider("模擬次數", options=[500, 1000, 2000, 5000], value=1000)
    drift_mode = o3.radio("漂移假設", ["歷史漂移", "零漂移（保守）"], horizontal=True,
                          help="歷史漂移：沿用過去 1 年平均報酬，強勢股會偏樂觀。"
                               "零漂移：只保留波動，適合檢視純風險。")
    zero_drift = drift_mode != "歷史漂移"

    params, paths, summ = run_monte_carlo(symbol, full["Close"], float(support), float(resistance),
                                          sim_days, sim_n, zero_drift)
    s0 = summ["s0"]

    k1, k2, k3, k4 = st.columns(4)
    k1.metric(f"{sim_days} 日後上漲機率", f"{summ['prob_up'] * 100:.1f}%",
              f"解析解 {summ['prob_up_theory'] * 100:.1f}%", delta_color="off")
    k2.metric("突破 20 日壓力機率", f"{summ['prob_touch_resistance'] * 100:.1f}%",
              f"壓力 {summ['resistance']:,.2f}", delta_color="off",
              help="模擬期間內任一天觸及壓力價的路徑比例；到期仍站上壓力的機率為 "
                   f"{summ['prob_close_above_resistance'] * 100:.1f}%。")
    k3.metric("跌破 20 日支撐機率", f"{summ['prob_touch_support'] * 100:.1f}%",
              f"支撐 {summ['support']:,.2f}", delta_color="off",
              help="模擬期間內任一天觸及支撐價的路徑比例；到期仍在支撐之下的機率為 "
                   f"{summ['prob_close_below_support'] * 100:.1f}%。")
    k4.metric("95% VaR 最壞情況價格", f"{summ['var95_price']:,.2f}",
              f"{summ['var95_pct'] * 100:+.1f}%", delta_color="inverse",
              help=f"有 95% 的模擬路徑到期價格高於此價；最差 5% 情境的平均價（CVaR）為 {summ['cvar95_price']:,.2f}。")

    st.plotly_chart(fan_chart(full, paths, summ), width="stretch")

    h_col, s_col = st.columns([1.3, 1])
    with h_col:
        st.plotly_chart(final_hist_chart(paths, summ), width="stretch")
    with s_col:
        st.markdown("**模擬參數與分位數**")
        drift_text = "0%（零漂移）" if zero_drift else f"{params['ann_return'] * 100:+.1f}%"
        st.markdown(
            f"- 年化報酬（漂移）：{drift_text}"
            f"｜年化波動率：{params['ann_vol'] * 100:.1f}%\n"
            f"- 偏態 {params['skew']:+.2f}｜超額峰度 {params['kurtosis']:.2f}"
            f"{'（肥尾明顯，極端行情可能被低估）' if params['kurtosis'] > 1 else ''}\n"
            f"- 🔻 悲觀 P10：**{summ['p10']:,.2f}**（{(summ['p10'] / s0 - 1) * 100:+.1f}%）\n"
            f"- ⚖️ 基準 P50：**{summ['p50']:,.2f}**（{(summ['p50'] / s0 - 1) * 100:+.1f}%）\n"
            f"- 🔺 樂觀 P90：**{summ['p90']:,.2f}**（{(summ['p90'] / s0 - 1) * 100:+.1f}%）"
        )

    st.markdown("**📊 模擬劇本基準機率**（依到期報酬切分，AI 推演以此為錨點）")
    sc_cols = st.columns(4)
    for col, sc in zip(sc_cols, summ["scenarios"]):
        with col.container(border=True):
            st.markdown(f"**{sc['name']}**")
            st.markdown(f"<div style='font-size:1.6rem;font-weight:600'>{sc['prob'] * 100:.1f}%</div>",
                        unsafe_allow_html=True)
            st.caption(f"到期價 {mc.scenario_range_text(sc)}")
    st.caption(f"切分方式：以期間波動 σ_T（{params['ann_vol'] * np.sqrt(sim_days / 252) * 100:.1f}%）為單位，"
               "≥ +1σ 極度樂觀、+0.3σ～+1σ 溫和偏多、±0.3σ 內區間震盪、≤ −0.3σ 悲觀回檔。")

    st.divider()
    st.subheader("🧠 AI 多角度全可能性劇本推演")
    st.caption("🐂 多頭分析師 × 🐻 空頭風險官 × 🌏 宏觀總經觀察家，三輪推演後輸出 4 種劇本矩陣表。")
    sim_ai_key = (symbol, str(full.index[-1].date()), sim_days, sim_n, zero_drift)
    if not api_key:
        st.info("填入 Gemini API Key 後即可啟動 AI 全可能性劇本推演。")
    elif st.button("🎯 啟動 AI 全可能性劇本推演", type="primary"):
        tech_lines = [
            f"MA5 {last['MA5']:,.2f}、MA20 {last['MA20']:,.2f}、MA60 {last['MA60']:,.2f}",
            f"RSI(14) {last['RSI']:.1f}；MACD DIF {last['DIF']:.2f}／訊號線 {last['DEA']:.2f}",
            f"近 20 日支撐 {support:,.2f}、壓力 {resistance:,.2f}；量比 {vol_ratio:.2f}",
            f"系統趨勢評分 {score}/100（{label}）",
        ]
        fundamental_lines = [
            f"產業：{fund.get('sector') or '無資料'}／{fund.get('industry') or '無資料'}",
            f"本益比 TTM {fmt_num(fund.get('trailingPE'))}、預估 {fmt_num(fund.get('forwardPE'))}",
            f"營收成長 {fmt_pct(fund.get('revenueGrowth'))}、毛利率 {fmt_pct(fund.get('grossMargins'))}、"
            f"ROE {fmt_pct(fund.get('returnOnEquity'))}",
        ]
        prompt = mc.build_scenario_prompt(
            name, symbol, drift_mode, params, summ, tech_lines, fundamental_lines,
            [f"{fmt_time(n['published'])} {n['title']}" for n in news],
            [f"{fmt_time(n['published'])} {n['title']}" for n in industry_news],
        )
        with st.spinner(f"Gemini（{model}）三方推演中，約需 30–90 秒…"):
            try:
                st.session_state["sim_ai"] = {"key": sim_ai_key, "text": run_gemini(api_key, model, prompt)}
            except Exception as e:
                st.error(f"AI 推演失敗：{e}\n\n請確認 API Key 是否正確，或在「進階」改選其他模型。")
    sim_ai = st.session_state.get("sim_ai")
    if sim_ai and sim_ai["key"] == sim_ai_key:
        with st.container(border=True):
            st.markdown(sim_ai["text"].replace("$", r"\$"))

    st.caption("⚠️ 蒙地卡羅模擬假設報酬服從常態分配並以歷史波動外推，無法預測黑天鵝事件；"
               "機率僅代表模型情境，非實際預測。")

# =====================================================================
# AI 綜合分析（短線買賣點 × 產業願景）
# =====================================================================
st.divider()
st.header("🤖 AI 綜合解讀：短線買賣點 × 產業願景")
ai_key = (symbol, str(full.index[-1].date()))
if not api_key:
    st.info("在左側邊欄填入免費的 Gemini API Key（https://aistudio.google.com/apikey），即可解鎖 AI 綜合解讀。")
else:
    st.caption("AI 會綜合：最新 10 則個股新聞、技術指標與支撐壓力、基本面數據、5 則產業趨勢新聞。")
    if st.button("🚀 一鍵啟動 AI 綜合買賣點分析", type="primary"):
        prompt = build_prompt(name, symbol, full, change, pct, support, resistance, vol_ratio,
                              score, label, factors, events, news, fund, topic, industry_news)
        with st.spinner(f"Gemini（{model}）分析中，約需 20–60 秒…"):
            try:
                st.session_state["ai_result"] = {"key": ai_key, "text": run_gemini(api_key, model, prompt)}
            except Exception as e:
                st.error(f"AI 分析失敗：{e}\n\n請確認 API Key 是否正確，或在「進階」改選其他模型。")
    result = st.session_state.get("ai_result")
    if result and result["key"] == ai_key:
        with st.container(border=True):
            st.markdown(result["text"].replace("$", r"\$"))

# =====================================================================
# 免責聲明
# =====================================================================
st.divider()
st.caption("⚠️ 本網站數據與 AI 分析僅供研究參考，不構成任何投資建議。")
