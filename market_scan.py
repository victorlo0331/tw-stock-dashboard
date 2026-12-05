"""台股全市場（上市＋上櫃）動態海選 Top 10 ＋ 實證防幻覺檢查。

資料來源（官方盤後 OpenAPI，免寫死名單）：
- 證交所 STOCK_DAY_ALL：Code、Name、TradeVolume（股）、TradeValue、ClosingPrice、Change
- 證交所 BWIBBU_ALL：Code、PEratio、DividendYield、PBratio
- 櫃買中心 tpex_mainboard_daily_close_quotes：SecuritiesCompanyCode、CompanyName、Close、Change、
  TradingShares（股）、TransactionAmount
- 櫃買中心 tpex_mainboard_peratio_analysis：SecuritiesCompanyCode、PriceEarningRatio、YieldRatio、PriceBookRatio

本模組不依賴 Streamlit；快取由 app.py 包裝。
"""

from __future__ import annotations

import json
import re
import ssl
from datetime import date

import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter

TWSE_DAY = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TWSE_PE = "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL"
TPEX_DAY = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TPEX_PE = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis"

MIN_LOTS = 1500          # 日成交量下限（張）
STAGE1_SIZE = 20         # 第一階段候選數
TOP_N = 10               # 最終名單，嚴格 10 檔
COMMON_STOCK_RE = re.compile(r"^[1-9]\d{3}$")  # 純 4 碼且不以 0 開頭 → 排除 ETF、特別股、權證

STRATEGIES = {
    "📈 爆量轉強＋合理估值潛力股": "當日上漲且本益比 0～30 倍；第一階段依成交張數 35%、漲幅 45%、低本益比 20% 排名。",
    "💰 高殖利率＋低本益比價值股": "殖利率 ≥ 4% 且本益比 0～15 倍；第一階段依殖利率 50%、低本益比 30%、成交張數 20% 排名。",
    "🚀 強勢動能突破股": "當日漲幅 ≥ 3%；第一階段依漲幅 60%、成交張數 40% 排名。",
}
DEFAULT_STRATEGY = next(iter(STRATEGIES))

NO_NEWS_SENTENCE = "近期無公開重大新聞報導，本次入選純粹基於量價與技術面轉強"

SCREEN_SYSTEM_PROMPT = f"""你是台股量化研究助理，任務是只根據使用者提供的「事實包（Fact Sheet）」逐檔說明股票入選潛力名單的原因。

【防幻覺鐵律】
1. 嚴格禁止捏造任何未出現在資料中的數字、營收、訂單或事件。
2. 每一句潛力理由後方，必須明確標註依據來源，例如：【數據依據：收盤價 XX 元、PE XX、站上 20 日均線】或【新聞依據：媒體名稱《新聞標題》】。
3. 若該檔股票無近期新聞，必須直接寫明『{NO_NEWS_SENTENCE}』，嚴禁自行腦補。

【補充規則】
- 數字只能照抄事實包中的數值（可四捨五入到小數 1 位），不可自行推算新數字。
- 新聞依據的媒體名稱與《標題》必須與事實包完全一致，不可改寫或合併標題。
- 不得提供目標價、保證報酬或明確買賣指令。
- 全程使用繁體中文。"""


# ---------------------------------------------------------------------
# 官方資料抓取
# ---------------------------------------------------------------------
class _LenientSSLAdapter(HTTPAdapter):
    """證交所憑證在 Python 3.13 的 X509 嚴格模式下可能驗證失敗；仍驗證憑證，只關閉嚴格旗標。"""

    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        if hasattr(ssl, "VERIFY_X509_STRICT"):
            ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
        kwargs["ssl_context"] = ctx
        return super().init_poolmanager(*args, **kwargs)


def _get_json(url: str) -> list[dict]:
    headers = {"User-Agent": "Mozilla/5.0 (tw-stock-dashboard)", "Accept": "application/json"}
    try:
        r = requests.get(url, headers=headers, timeout=30)
    except requests.exceptions.SSLError:
        s = requests.Session()
        s.mount("https://", _LenientSSLAdapter())
        r = s.get(url, headers=headers, timeout=30)
    r.raise_for_status()
    return r.json()


def to_float(v) -> float | None:
    s = str(v).replace(",", "").replace("+", "").strip()
    if s in ("", "-", "--", "---", "N/A", "除息", "除權", "除權息"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def roc_to_date(s: str) -> date | None:
    s = str(s).strip()
    if len(s) == 7 and s.isdigit():
        return date(int(s[:3]) + 1911, int(s[3:5]), int(s[5:]))
    return None


def fetch_market_raw() -> dict[str, list[dict]]:
    """抓 4 張官方盤後總表（單一失敗時該表回傳空清單）。"""
    out, errors = {}, []
    for key, url in (("twse_day", TWSE_DAY), ("twse_pe", TWSE_PE), ("tpex_day", TPEX_DAY), ("tpex_pe", TPEX_PE)):
        try:
            out[key] = _get_json(url)
        except Exception as e:  # noqa: BLE001
            out[key] = []
            errors.append(f"{key}: {type(e).__name__}")
    out["errors"] = errors
    return out


def build_market_table(raw: dict) -> pd.DataFrame:
    """合併上市、上櫃行情與本益比／殖利率，回傳全部 4 碼代號（尚未套用成交量過濾）。"""
    rows = []
    twpe = {r["Code"].strip(): r for r in raw.get("twse_pe", [])}
    for r in raw.get("twse_day", []):
        code = r.get("Code", "").strip()
        pe = twpe.get(code, {})
        rows.append({
            "code": code, "name": r.get("Name", "").strip(), "market": "上市", "suffix": ".TW",
            "date": roc_to_date(r.get("Date", "")),
            "close": to_float(r.get("ClosingPrice")), "change": to_float(r.get("Change")),
            "shares": to_float(r.get("TradeVolume")), "value": to_float(r.get("TradeValue")),
            "pe": to_float(pe.get("PEratio")), "yield": to_float(pe.get("DividendYield")),
            "pb": to_float(pe.get("PBratio")),
        })
    tppe = {r["SecuritiesCompanyCode"].strip(): r for r in raw.get("tpex_pe", [])}
    for r in raw.get("tpex_day", []):
        code = r.get("SecuritiesCompanyCode", "").strip()
        pe = tppe.get(code, {})
        rows.append({
            "code": code, "name": r.get("CompanyName", "").strip(), "market": "上櫃", "suffix": ".TWO",
            "date": roc_to_date(r.get("Date", "")),
            "close": to_float(r.get("Close")), "change": to_float(r.get("Change")),
            "shares": to_float(r.get("TradingShares")), "value": to_float(r.get("TransactionAmount")),
            "pe": to_float(pe.get("PriceEarningRatio")), "yield": to_float(pe.get("YieldRatio")),
            "pb": to_float(pe.get("PriceBookRatio")),
        })
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["lots"] = df["shares"] / 1000  # 股 → 張
    prev = df["close"] - df["change"]
    df["pct"] = np.where(prev > 0, df["change"] / prev * 100, np.nan)
    df["symbol"] = df["code"] + df["suffix"]
    return df


def filter_common_liquid(df: pd.DataFrame, min_lots: float = MIN_LOTS) -> pd.DataFrame:
    """只留純 4 碼、非 0 開頭的普通股，排除空值與日成交量 < min_lots 張。"""
    m = df["code"].str.match(COMMON_STOCK_RE) & df["close"].notna() & (df["close"] > 0) & (df["lots"] >= min_lots)
    return df[m].copy()


# ---------------------------------------------------------------------
# 第一階段：全市場初篩
# ---------------------------------------------------------------------
def _rank(s: pd.Series, ascending: bool = True) -> pd.Series:
    return (s.rank(pct=True, ascending=ascending) * 100).fillna(0)


def stage1(df: pd.DataFrame, strategy: str, n: int = STAGE1_SIZE) -> tuple[pd.DataFrame, int]:
    """回傳 (依分數排序的候選股, 符合策略條件的檔數)。條件不足 n 檔時以同公式從其餘股票補足。"""
    d = df.copy()
    pe_ok = d["pe"].where(d["pe"] > 0)
    if strategy == "💰 高殖利率＋低本益比價值股":
        cond = (d["yield"] >= 4) & (d["pe"] > 0) & (d["pe"] <= 15)
        d["s1"] = 0.5 * _rank(d["yield"]) + 0.3 * _rank(pe_ok, ascending=False) + 0.2 * _rank(d["lots"])
    elif strategy == "🚀 強勢動能突破股":
        cond = d["pct"] >= 3
        d["s1"] = 0.6 * _rank(d["pct"]) + 0.4 * _rank(d["lots"])
    else:  # 爆量轉強＋合理估值
        cond = (d["pct"] > 0) & (d["pe"] > 0) & (d["pe"] <= 30)
        d["s1"] = 0.35 * _rank(d["lots"]) + 0.45 * _rank(d["pct"]) + 0.2 * _rank(pe_ok, ascending=False)
    d["s1"] = d["s1"].round(1)
    d["meets"] = cond.fillna(False)
    matched = int(d["meets"].sum())
    d = d.sort_values(["meets", "s1"], ascending=[False, False])
    return d.head(max(n * 2, n)), matched  # 多留一倍作為第二階段備援


# ---------------------------------------------------------------------
# 第二階段：技術面精算
# ---------------------------------------------------------------------
def _rsi(close: pd.Series, n: int = 14) -> pd.Series:
    delta = close.diff()
    g = delta.clip(lower=0).ewm(alpha=1 / n, min_periods=n, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, min_periods=n, adjust=False).mean()
    return 100 - 100 / (1 + g / loss)


def technicals(hist: pd.DataFrame) -> dict | None:
    """hist 需至少 60 根日 K。"""
    hist = hist.dropna(subset=["Close"])
    if len(hist) < 60:
        return None
    c, v = hist["Close"], hist["Volume"]
    ma5, ma20, ma60 = (float(c.rolling(n).mean().iloc[-1]) for n in (5, 20, 60))
    prior = v.iloc[-21:-1].mean()
    return {
        "ma5": ma5, "ma20": ma20, "ma60": ma60,
        "rsi": float(_rsi(c).iloc[-1]),
        "vol_ratio": float(v.iloc[-1] / prior) if prior > 0 else np.nan,
        "ret20": float((c.iloc[-1] / c.iloc[-21] - 1) * 100),
    }


def stage2_score(row: pd.Series, t: dict, strategy: str) -> int:
    close = row["close"]
    s = 0
    s += 10 if close > t["ma5"] else 0
    s += 15 if close > t["ma20"] else 0
    s += 15 if close > t["ma60"] else 0
    s += 10 if close > t["ma5"] > t["ma20"] > t["ma60"] else 0                      # 均線位置 50
    rsi = t["rsi"]
    s += 20 if 50 <= rsi <= 70 else 10 if (40 <= rsi < 50 or 70 < rsi <= 80) else 0    # RSI 20
    vr = t["vol_ratio"]
    s += 15 if vr >= 2 else 10 if vr >= 1.5 else 5 if vr >= 1 else 0                  # 量能 15
    if strategy == "💰 高殖利率＋低本益比價值股":                                         # 策略專屬 15
        y = row["yield"] or 0
        s += 15 if y >= 6 else 10 if y >= 5 else 5 if y >= 4 else 0
    elif strategy == "🚀 強勢動能突破股":
        r = t["ret20"]
        s += 15 if r >= 20 else 10 if r >= 10 else 5 if r >= 5 else 0
    else:
        pe = row["pe"]
        s += 0 if not pe or pe <= 0 else 15 if pe <= 15 else 10 if pe <= 25 else 5 if pe <= 40 else 0
    return int(s)


def ma_tags(close: float, t: dict) -> list[str]:
    tags = [f"{'站上' if close > t[k] else '跌破'} {n} 日均線" for k, n in (("ma5", 5), ("ma20", 20), ("ma60", 60))]
    if close > t["ma5"] > t["ma20"] > t["ma60"]:
        tags.append("均線多頭排列")
    return tags


def stage2(cands: pd.DataFrame, histories: dict[str, pd.DataFrame], strategy: str,
           n_primary: int = STAGE1_SIZE, top_n: int = TOP_N) -> pd.DataFrame:
    """先精算前 n_primary 檔；有效不足 top_n 時依第一階段順位往下遞補，確保剛好 top_n 檔。"""
    rows = []
    for i, (_, r) in enumerate(cands.iterrows()):
        valid = len(rows)
        if i >= n_primary and valid >= top_n:
            break
        t = technicals(histories.get(r["symbol"], pd.DataFrame()))
        if t is None:
            continue
        s2 = stage2_score(r, t, strategy)
        rows.append({**r.to_dict(), **t, "s2": s2, "score": round(0.3 * r["s1"] + 0.7 * s2, 1),
                     "tags": ma_tags(r["close"], t), "primary": i < n_primary})
    out = pd.DataFrame(rows)
    if out.empty:
        return out
    return out.sort_values("score", ascending=False).head(top_n).reset_index(drop=True)


# ---------------------------------------------------------------------
# 事實包與 AI Prompt
# ---------------------------------------------------------------------
def _r(v, nd=2):
    return None if v is None or (isinstance(v, float) and np.isnan(v)) else round(float(v), nd)


def fact_sheet(rank: int, r: pd.Series, news: list[dict]) -> dict:
    return {
        "排名": rank,
        "代號": r["code"],
        "名稱": r["name"],
        "市場": r["market"],
        "資料日期": str(r["date"]) if r["date"] else None,
        "收盤價": _r(r["close"]),
        "漲跌": _r(r["change"]),
        "漲跌幅%": _r(r["pct"]),
        "成交張數": int(round(r["lots"])),
        "成交金額億元": _r((r["value"] or 0) / 1e8),
        "本益比": _r(r["pe"]),
        "殖利率%": _r(r["yield"]),
        "股價淨值比": _r(r["pb"]),
        "MA5": _r(r["ma5"]),
        "MA20": _r(r["ma20"]),
        "MA60": _r(r["ma60"]),
        "RSI14": _r(r["rsi"], 1),
        "量比_今日對20日均量": _r(r["vol_ratio"]),
        "近20日漲跌幅%": _r(r["ret20"]),
        "均線位置": r["tags"],
        "第一階段分數": _r(r["s1"], 1),
        "第二階段技術分數": int(r["s2"]),
        "綜合分數": _r(r["score"], 1),
        "近7日新聞": [{"媒體": n["source"], "標題": n["title"], "日期": n["date"], "連結": n["link"]}
                   for n in news],
    }


def build_screen_prompt(strategy: str, facts: list[dict]) -> str:
    slim = [{k: v for k, v in f.items() if k != "近7日新聞"} | {
        "近7日新聞": [{k: n[k] for k in ("媒體", "標題", "日期")} for n in f["近7日新聞"]]
    } for f in facts]
    return f"""選股策略：{strategy}（{STRATEGIES[strategy]}）
篩選流程：全市場上市＋上櫃普通股 → 日成交量 ≥ {MIN_LOTS:,} 張 → 第一階段量化初篩前 {STAGE1_SIZE} 名 →
第二階段均線、RSI、量能精算 → 綜合分數前 {TOP_N} 名。

以下是 {len(facts)} 檔入選股票的事實包（JSON）：
{json.dumps(slim, ensure_ascii=False, indent=1)}

請逐檔說明「為什麼有潛力」，並只輸出以下 JSON（不要有其他文字）：
{{"stocks": [{{"code": "代號", "points": ["潛力理由 1【數據依據：…】", "潛力理由 2【新聞依據：媒體《標題》】"], "risk": "一句風險提醒【數據依據：…】"}}]}}
要求：
- stocks 必須剛好 {len(facts)} 筆、依排名排序，code 與事實包一致。
- 每檔 points 3～4 點，每一點結尾都必須有【數據依據：…】或【新聞依據：…】。
- 「近7日新聞」為空的股票，points 第一點必須是：「{NO_NEWS_SENTENCE}」，且不得出現任何【新聞依據】。
- 風險提醒可引用 RSI 過熱、跌破均線、本益比偏高、量能不足等事實包中的數據。"""


# ---------------------------------------------------------------------
# 實證檢查（程式端二次防線）
# ---------------------------------------------------------------------
_NUM_RE = re.compile(r"(?<![A-Za-z])\d+(?:,\d{3})*(?:\.\d+)?")
_LABEL_RE = re.compile(r"(MA|RSI|MACD|KD)\s*\(?\d+\)?", re.IGNORECASE)
_SAFE_INTS = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 14, 20, 60, 100, MIN_LOTS}


def _fact_numbers(obj) -> list[float]:
    nums: list[float] = []
    if isinstance(obj, dict):
        for v in obj.values():
            nums += _fact_numbers(v)
    elif isinstance(obj, list):
        for v in obj:
            nums += _fact_numbers(v)
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        nums.append(abs(float(obj)))
    elif isinstance(obj, str):
        nums += [float(x.replace(",", "")) for x in _NUM_RE.findall(obj)]
    return nums


def verify_explanation(text: str, fact: dict) -> list[str]:
    """回傳問題清單；空清單代表通過。"""
    issues = []
    known = _fact_numbers(fact)
    cleaned = _LABEL_RE.sub("", text)
    bad = []
    for tok in _NUM_RE.findall(cleaned):
        x = float(tok.replace(",", ""))
        if x in _SAFE_INTS:
            continue
        # 只容許「四捨五入到小數 1 位」或「取整數」的差異
        if not any(abs(x - k) <= 0.0501 or (x.is_integer() and abs(x - round(k)) < 1e-9) for k in known):
            bad.append(tok)
    if bad:
        issues.append(f"以下數字無法在事實包中找到：{'、'.join(dict.fromkeys(bad))}")

    titles = [n["標題"] for n in fact["近7日新聞"]]
    for cited in re.findall(r"《(.+?)》", text):
        c = cited.strip()
        if not any(c in t or t in c or c[:12] == t[:12] for t in titles):
            issues.append(f"引用的新聞《{c[:30]}…》不在事實包中")
    if not titles and "新聞依據" in text:
        issues.append("事實包無新聞，卻出現【新聞依據】")
    lines = [ln for ln in re.split(r"\n+", text) if ln.strip()]
    missing = [ln for ln in lines if "依據" not in ln and NO_NEWS_SENTENCE not in ln]
    if missing:
        issues.append(f"{len(missing)} 句理由未標註依據來源")
    return issues


def enforce_no_news(points: list[str], fact: dict) -> list[str]:
    """無新聞時強制第一點為固定聲明（AI 漏寫時由程式補上）。"""
    if fact["近7日新聞"]:
        return points
    rest = [p for p in points if NO_NEWS_SENTENCE not in p]
    return [NO_NEWS_SENTENCE + "。", *rest]
