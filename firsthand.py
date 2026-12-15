"""第一手源頭資訊引擎：官方即時重訊、三大法人買賣超、內部人申報轉讓、盤中爆量異動。

只負責抓取與解析（不依賴 Streamlit）；快取由 app.py 的 st.cache_data 包裝。
連線沿用 market_scan._request 的 SSL 處理：一般驗證 → 寬鬆旗標 → 最後 verify=False。
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime, timezone

import pandas as pd

import market_scan as ms

TZ = "Asia/Taipei"
TWSE_MATERIAL = "https://openapi.twse.com.tw/v1/opendata/t187ap04_L"        # 上市公司每日重大訊息
TPEX_MATERIAL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O"     # 上櫃公司每日重大訊息
TWSE_INSIDER = "https://openapi.twse.com.tw/v1/opendata/t187ap12_L"         # 上市內部人持股轉讓事前申報
TPEX_INSIDER = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap12_O"      # 上櫃內部人持股轉讓事前申報
TWSE_T86 = "https://www.twse.com.tw/rwd/zh/fund/T86?date={day}&selectType=ALLBUT0999&response=json"
TWSE_MARGIN = "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date={day}&selectType=ALL&response=json"  # 上市融資融券（可查歷史日）
TPEX_MARGIN = "https://www.tpex.org.tw/www/zh-tw/margin/balance?date={y}%2F{m}%2F{d}&response=json"           # 上櫃融資融券（可查歷史日）
TWSE_SBL = "https://www.twse.com.tw/rwd/zh/marginTrading/TWT93U?date={day}&response=json"  # 上市信用額度總量管制餘額表（含借券賣出）
TPEX_SBL = "https://www.tpex.org.tw/www/zh-tw/margin/sbl?date={y}%2F{m}%2F{d}&response=json"  # 上櫃信用額度總量管制餘額表
SQUEEZE_RATIO = 30.0  # 券資比（%）超過此值才判斷軋空
TPEX_INSTI = "https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading"  # 上櫃三大法人（最新一日）

MIS_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={ex_ch}&json=1&delay=0"  # 證交所 MIS 即時報價

OFFICIAL_BADGE = "🏛️ 官方源頭公告"
FILING_LABEL = "（近期重要公告彙整）"
FILING_TERMS = "(營收 OR 法說會 OR 除息 OR 董事會 OR 公開資訊觀測站)"
HOT_RATIO = 1.8  # 盤中量能 ÷ 近 5 日均量 超過此倍數且上漲 → 主力異常爆量


def _num(v) -> int:
    f = ms.to_float(v)
    return int(f) if f is not None else 0


def _pick(row: dict, *keys: str) -> str:
    for k in keys:
        if row.get(k) not in (None, ""):
            return str(row[k]).strip()
    return ""


def _norm_keys(row: dict) -> dict:
    """TPEx 英文欄位名稱常夾雜空白，統一去空白、轉小寫。"""
    return {re.sub(r"\s", "", k).lower(): v for k, v in row.items()}


def _roc_time(day: str, hms: str) -> datetime | None:
    d = ms.roc_to_date(day)
    if not d:
        return None
    t = str(hms or "0").strip().zfill(6)
    try:
        return pd.Timestamp(f"{d} {t[:2]}:{t[2:4]}:{t[4:6]}", tz=TZ).to_pydatetime()
    except ValueError:
        return pd.Timestamp(d, tz=TZ).to_pydatetime()


# ---------------------------------------------------------------------
# ① 官方即時重大訊息（上市＋上櫃）
# ---------------------------------------------------------------------
def fetch_material() -> tuple[dict[str, list[dict]], list[str]]:
    out: dict[str, list[dict]] = {}
    errors = []
    for market, url in (("上市", TWSE_MATERIAL), ("上櫃", TPEX_MATERIAL)):
        try:
            rows = ms._get_json(url)
        except Exception:  # noqa: BLE001
            errors.append(f"{market}重大訊息")
            continue
        for r in rows:
            code = _pick(r, "公司代號", "SecuritiesCompanyCode")
            title = " ".join(_pick(r, "主旨 ", "主旨").split())
            if not code or not title:
                continue
            out.setdefault(code, []).append({
                "title": title, "link": None, "source": OFFICIAL_BADGE, "official": True,
                "published": _roc_time(_pick(r, "發言日期"), _pick(r, "發言時間")),
                "clause": _pick(r, "符合條款"),
            })
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    for items in out.values():
        items.sort(key=lambda x: x["published"] or oldest, reverse=True)
    return out, errors


# ---------------------------------------------------------------------
# ② 三大法人買賣超（單位：股；顯示時換算張）
# ---------------------------------------------------------------------
def fetch_t86(day: str) -> dict[str, dict] | None:
    """證交所 T86 三大法人買賣超日報（day=YYYYMMDD）。非交易日或尚未公布回傳 None；連線失敗拋錯。"""
    data = ms._get_json(TWSE_T86.format(day=day))
    if not isinstance(data, dict) or data.get("stat") != "OK" or not data.get("data"):
        return None
    idx = {f: i for i, f in enumerate(data.get("fields") or [])}

    def col(row, name):
        return _num(row[idx[name]]) if name in idx else 0

    out = {}
    for row in data["data"]:
        code = str(row[0]).strip()
        out[code] = {
            "foreign": col(row, "外陸資買賣超股數(不含外資自營商)"),
            "trust": col(row, "投信買賣超股數"),
            "dealer": col(row, "自營商買賣超股數"),
            "total": col(row, "三大法人買賣超股數"),
        }
    return out


def fetch_tpex_insti() -> tuple[str | None, dict[str, dict]]:
    """上櫃三大法人買賣明細（OpenAPI 只提供最新一日）。回傳 (資料日期 ISO, {代號: 買賣超})。"""
    rows = ms._get_json(TPEX_INSTI)
    out, day = {}, None
    for r in rows:
        n = _norm_keys(r)
        code = str(n.get("securitiescompanycode", "")).strip()
        if not code:
            continue
        d = ms.roc_to_date(str(n.get("date", "")))
        day = day or (d.isoformat() if d else None)
        out[code] = {
            "foreign": _num(n.get("foreigninvestorsincludemainlandareainvestors(foreigndealersexcluded)-difference")),
            "trust": _num(n.get("securitiesinvestmenttrustcompanies-difference")),
            "dealer": _num(n.get("dealers-difference")),
            "total": _num(n.get("totaldifference")),
        }
    return day, out


def recent_weekdays(n: int = 12, today: date | None = None) -> list[str]:
    """由今天往回的平日（YYYYMMDD），供逐日查詢 T86（國定假日由 API 回傳無資料自動略過）。"""
    d = pd.Timestamp(today or pd.Timestamp.now(tz=TZ).date())
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.strftime("%Y%m%d"))
        d -= pd.Timedelta(days=1)
    return out


def summarize_insti(days: list[tuple[str, dict | None]], code: str) -> dict | None:
    """days：由新到舊的 [(YYYYMMDD, T86 表)]。回傳最新一日與近 N 日累計（張）。"""
    hits = [(d, t[code]) for d, t in days if t and code in t]
    if not hits:
        return None
    lots = lambda v: round(v / 1000)  # noqa: E731
    latest_day, latest = hits[0]
    return {
        "date": f"{latest_day[:4]}-{latest_day[4:6]}-{latest_day[6:]}",
        "days": len(hits),
        "foreign_1d": lots(latest["foreign"]), "trust_1d": lots(latest["trust"]),
        "dealer_1d": lots(latest["dealer"]), "total_1d": lots(latest["total"]),
        "foreign_nd": lots(sum(h["foreign"] for _, h in hits)),
        "trust_nd": lots(sum(h["trust"] for _, h in hits)),
        "total_nd": lots(sum(h["total"] for _, h in hits)),
    }


# ---------------------------------------------------------------------
# ③ 內部人／大股東持股轉讓事前申報
# ---------------------------------------------------------------------
def fetch_insider() -> tuple[dict[str, list[dict]], list[str]]:
    out: dict[str, list[dict]] = {}
    errors = []
    for market, url in (("上市", TWSE_INSIDER), ("上櫃", TPEX_INSIDER)):
        try:
            rows = ms._get_json(url)
        except Exception:  # noqa: BLE001
            errors.append(f"{market}內部人申報轉讓")
            continue
        for r in rows:
            code = _pick(r, "公司代號", "SecuritiesCompanyCode")
            if not code:
                continue
            out.setdefault(code, []).append({
                "who": _pick(r, "姓名"),
                "role": _pick(r, "申報人身分", "申請人身分"),
                "method": _pick(r, "預定轉讓方式及股數-轉讓方式"),
                "lots": round(_num(_pick(r, "預定轉讓總股數-自有持股", "預定轉讓方式及股數-轉讓股數")) / 1000),
                "held_lots": round(_num(_pick(r, "目前持有股數-自有持股")) / 1000),
                "period": _pick(r, "有效轉讓期間"),
            })
    return out, errors


def insider_text(it: dict) -> str:
    period = it["period"]
    if "~" in period:
        a, b = (ms.roc_to_date(x.strip()) for x in period.split("~", 1))
        if a and b:
            period = f"{a}～{b}"
    return (f"{it['role'] or '內部人'}「{it['who'] or '未揭露'}」申報轉讓 {it['lots']:,} 張"
            f"（{it['method'] or '方式未揭露'}；目前持有 {it['held_lots']:,} 張；有效期間 {period or '未揭露'}）")


# ---------------------------------------------------------------------
# ④ 盤中爆量異動偵測
# ---------------------------------------------------------------------
def mis_channel(symbol: str) -> str:
    code = symbol.split(".")[0]
    return f"{'otc' if symbol.endswith('.TWO') else 'tse'}_{code}.tw"


def fetch_mis(symbols: tuple[str, ...]) -> dict[str, dict]:
    """證交所 MIS 即時報價（零延遲）：z 成交價、v 當日累積成交張數、y 昨收、d/t 資料日期與時間。
    z 為「-」（該盤無成交）時改用最佳買價。查無或失敗的股票不會出現在回傳結果中。"""
    if not symbols:
        return {}
    by_ch = {mis_channel(s): s for s in symbols}
    data = ms._get_json(MIS_URL.format(ex_ch="|".join(by_ch)))
    out = {}
    for m in (data or {}).get("msgArray", []) if isinstance(data, dict) else []:
        sym = by_ch.get(f"{m.get('ex')}_{m.get('c')}.tw")
        lots, prev = ms.to_float(m.get("v")), ms.to_float(m.get("y"))
        price = ms.to_float(m.get("z"))
        if price is None:
            price = ms.to_float(str(m.get("b") or "").split("_")[0])
        if not sym or lots is None:
            continue
        d = str(m.get("d") or "")
        out[sym] = {"price": price, "lots": int(lots), "prev": prev, "name": (m.get("n") or "").strip(),
                    "date": f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 else None, "time": m.get("t") or ""}
    return out


def volume_signal(full: pd.DataFrame, rt: dict | None = None) -> dict | None:
    """今日成交量 ÷ 前 5 個交易日平均量；量比 > 1.8 且上漲 → 主力異常爆量進場。
    有證交所 MIS 即時報價（rt）時用其零延遲累積張數 v 與即時成交價；否則退回 Yahoo 日 K（約延遲 15–20 分鐘）。"""
    if full is None or len(full) < 7:
        return None
    today = pd.Timestamp.now(tz=TZ).date()
    if rt and rt.get("date") and rt.get("price") and rt.get("prev"):
        day = date.fromisoformat(rt["date"])
        past = full[full.index.date < day]  # 排除 Yahoo 可能已含的當日 K 棒
        if len(past) < 5:
            return None
        avg5 = float(past["Volume"].iloc[-5:].mean()) / 1000
        if not avg5:
            return None
        return {
            "date": rt["date"], "time": rt["time"], "is_today": day == today, "source": "證交所 MIS 即時",
            "price": rt["price"], "lots": rt["lots"], "avg5_lots": round(avg5),
            "ratio": rt["lots"] / avg5, "pct": (rt["price"] / rt["prev"] - 1) * 100,
            "hot": rt["lots"] / avg5 > HOT_RATIO and rt["price"] > rt["prev"],
        }
    last, prev = full.iloc[-1], full.iloc[-2]
    avg5 = float(full["Volume"].iloc[-6:-1].mean())
    if not avg5:
        return None
    ratio = float(last["Volume"]) / avg5
    pct = (float(last["Close"]) / float(prev["Close"]) - 1) * 100
    return {
        "date": full.index[-1].date().isoformat(), "time": "", "source": "Yahoo（約延遲 15–20 分鐘）",
        "is_today": full.index[-1].date() == today, "price": float(last["Close"]),
        "lots": round(float(last["Volume"]) / 1000), "avg5_lots": round(avg5 / 1000),
        "ratio": ratio, "pct": pct, "hot": ratio > HOT_RATIO and pct > 0,
    }


def firsthand_lines(name: str, symbol: str, material: list[dict], insti: dict | None,
                    insider: list[dict], vol: dict | None, filings: list[dict] | None = None) -> str:
    """給 AI 的第一手情報區塊（純文字）。"""
    lines = [f"【⚡ 第一手源頭情報：{name}（{symbol}）】"]
    if material:
        lines.append("- 🏛️ 官方源頭重訊（公開資訊觀測站／證交所／櫃買中心當日重大訊息）：")
        lines += [f"  - {m['published']:%Y-%m-%d %H:%M}｜{m['title']}" if m["published"] else f"  - {m['title']}"
                  for m in material[:5]]
    else:
        lines.append("- 🏛️ 官方源頭重訊：今日無本公司重大訊息")
        if filings:
            lines.append(f"- 📰 近 7 天重要公告新聞{FILING_LABEL}（營收／法說會／除息／董事會／公開資訊觀測站相關媒體報導，非官方原文）：")
            lines += [f"  - {m['published']:%Y-%m-%d}｜{m['source']}｜{m['title']}" if m["published"]
                      else f"  - {m['source']}｜{m['title']}" for m in filings[:5]]
    if insti:
        lines.append(
            f"- 💰 三大法人買賣超（{insti['date']}，單位：張）：外資 {insti['foreign_1d']:+,}、投信 {insti['trust_1d']:+,}、"
            f"自營商 {insti['dealer_1d']:+,}、合計 {insti['total_1d']:+,}；"
            f"近 {insti['days']} 個交易日累計：外資 {insti['foreign_nd']:+,}、投信 {insti['trust_nd']:+,}、合計 {insti['total_nd']:+,}")
    else:
        lines.append("- 💰 三大法人買賣超：查無資料")
    if vol:
        lines.append(
            f"- 📊 量能異動（{vol['source']}，{vol['date']} {vol['time']}）：成交價 {vol['price']:,.2f}、累積成交 {vol['lots']:,} 張，"
            f"為近 5 日均量 {vol['avg5_lots']:,} 張的 {vol['ratio']:.2f} 倍，漲跌 {vol['pct']:+.2f}%"
            + ("｜🔥 主力異常爆量進場（量比 > 1.8 且上漲）" if vol["hot"] else ""))
    if insider:
        lines.append("- ⚠️ 內部人申報賣股預警：" + "；".join(insider_text(i) for i in insider[:3]))
    else:
        lines.append("- 內部人持股轉讓事前申報：今日無")
    return "\n".join(lines)


# ---------------------------------------------------------------------
# ⑤ 融資融券（信用交易）：券資比、主力軋空與斷頭賣壓（單位：張）
# ---------------------------------------------------------------------
def fetch_margin_trading(day: str, otc: bool = False) -> dict[str, dict] | None:
    """證交所 MI_MARGN（上市）或櫃買融資融券餘額（上櫃）的單日全市場表（day=YYYYMMDD）。
    回傳 {代號: {"margin": 融資餘額張, "short": 融券餘額張}}；非交易日或尚未公布回傳 None；連線失敗拋錯。"""
    if otc:
        data = ms._get_json(TPEX_MARGIN.format(y=day[:4], m=day[4:6], d=day[6:]))
        tables = data.get("tables") or [] if isinstance(data, dict) else []
        t = tables[0] if tables else {}
        rows, fields = t.get("data") or [], t.get("fields") or []
        if not rows or "資餘額" not in fields or "券餘額" not in fields:
            return None
        im, is_ = fields.index("資餘額"), fields.index("券餘額")
    else:
        data = ms._get_json(TWSE_MARGIN.format(day=day))
        if not isinstance(data, dict) or data.get("stat") != "OK":
            return None
        t = next((t for t in data.get("tables") or [] if "彙總" in str(t.get("title"))), {})
        rows = t.get("data") or []
        if not rows:
            return None
        im, is_ = 6, 12  # 欄位：代號、名稱、融資（買進、賣出、現金償還、前日餘額、今日餘額、限額）、融券（…、今日餘額＝第 12 欄）
    out = {}
    for r in rows:
        if len(r) > max(im, is_):
            out[str(r[0]).strip()] = {"margin": _num(r[im]), "short": _num(r[is_])}
    return out


def margin_signal(hist: list[tuple[str, dict]], df: pd.DataFrame) -> dict | None:
    """hist：由新到舊的 [(YYYYMMDD, {"margin","short"})]，至少 4 天才判斷 3 日連續變化；df：日 K（需 Close）。
    - 券資比（%）＝ 融券餘額 ÷ 融資餘額 × 100
    - 🔥 主力潛在軋空：券資比 > 30% 且收盤站上 MA20，且近 3 日每天都「資減券增」或「資券同增」
    - ⚠️ 斷頭多殺多：收盤跌破 MA20、近 3 日跌幅 > 5%，且融資餘額連續 3 日逆勢增加
    價格以融資券資料最新日（含）以前的收盤計算。"""
    if not hist:
        return None
    day, last = hist[0]
    ratio = last["short"] / last["margin"] * 100 if last["margin"] else None
    out = {"date": f"{day[:4]}-{day[4:6]}-{day[6:]}", "margin": last["margin"], "short": last["short"], "ratio": ratio,
           "days": len(hist), "d_margin": None, "d_short": None, "squeeze": False, "margin_call": False}
    if len(hist) >= 4:
        seq = [h for _, h in hist[:4]][::-1]  # 由舊到新
        dm = [b["margin"] - a["margin"] for a, b in zip(seq, seq[1:])]
        ds = [b["short"] - a["short"] for a, b in zip(seq, seq[1:])]
        out["d_margin"], out["d_short"] = sum(dm), sum(ds)
        c = df["Close"].astype(float).loc[:pd.Timestamp(day)] if df is not None and not df.empty else pd.Series(dtype=float)
        if len(c) >= 20:
            close, ma20 = float(c.iloc[-1]), float(c.iloc[-20:].mean())
            drop3 = (close / float(c.iloc[-4]) - 1) * 100
            out["squeeze"] = bool(ratio is not None and ratio > SQUEEZE_RATIO and close > ma20
                                  and all(s > 0 and m != 0 for m, s in zip(dm, ds)))  # 資減券增或資券同增
            out["margin_call"] = bool(close < ma20 and drop3 < -5 and all(m > 0 for m in dm))
            out["drop3"] = drop3
    return out


# ---------------------------------------------------------------------
# 💳 借券賣出（信用額度總量管制餘額表 TWT93U／櫃買 sbl；單位股，換算張）
# ---------------------------------------------------------------------
SBL_SHARE_TH, SBL_GROW_TH, SBL_COVER_TH = 5.0, 0.5, 3.0  # 占比 %、3 日增幅（占股本）%、3 日回補幅度 %


def fetch_sbl(day: str, otc: bool = False) -> dict[str, dict] | None:
    """單日全市場借券賣出表（day=YYYYMMDD）。回傳 {代號: {"sold": 當日借券賣出張, "bal": 當日借券賣出餘額張}}；
    非交易日或尚未公布回傳 None；連線失敗拋錯。欄位：…、借券賣出（前日餘額、當日賣出、當日還券、當日調整、當日餘額＝第 12 欄）。"""
    if otc:
        data = ms._get_json(TPEX_SBL.format(y=day[:4], m=day[4:6], d=day[6:]))
        tables = (data.get("tables") or []) if isinstance(data, dict) else []
        rows = (tables[0].get("data") or []) if tables else []
    else:
        data = ms._get_json(TWSE_SBL.format(day=day))
        if not isinstance(data, dict) or data.get("stat") != "OK":
            return None
        rows = data.get("data") or []
    if not rows:
        return None
    return {str(r[0]).strip(): {"sold": round(_num(r[9]) / 1000), "bal": round(_num(r[12]) / 1000)}
            for r in rows if len(r) > 12}


def sbl_signal(hist: list[tuple[str, dict]], df: pd.DataFrame | None, cap_lots: float | None) -> dict | None:
    """hist：由新到舊的 [(YYYYMMDD, {"sold","bal"})]；df：日 K（Close、Volume 股）；cap_lots：股本張數（實收資本額 ÷ 面額 10 元）。
    - 當日借券賣出占比（%）＝ 當日借券賣出張 ÷ 當日總成交張 × 100
    - 近 3 日借券增幅（%）＝ 近 3 日借券賣出餘額增加張數 ÷ 股本張數 × 100
    - 🚨 借券壓頂：餘額連續 3 日遞增，且（占比 > 5% 或 3 日增幅 > 0.5%）
    - 🔥 借券強勢回補：餘額連續 3 日遞減、3 日合計減少 > 3%，且收盤站上 MA20"""
    if not hist:
        return None
    day, last = hist[0]
    out = {"date": f"{day[:4]}-{day[4:6]}-{day[6:]}", "sold": last["sold"], "bal": last["bal"], "share": None,
           "d_bal": None, "grow": None, "press": False, "cover": False}
    c = pd.Series(dtype=float)
    if df is not None and not df.empty:
        upto = df.loc[:pd.Timestamp(day)]
        if not upto.empty and upto.index[-1].normalize() == pd.Timestamp(day) and "Volume" in upto:
            lots = float(upto["Volume"].iloc[-1]) / 1000
            out["share"] = last["sold"] / lots * 100 if lots > 0 else None
        c = upto["Close"].astype(float) if "Close" in upto else c
    if len(hist) >= 4:
        seq = [h["bal"] for _, h in hist[:4]][::-1]  # 由舊到新
        d = [b - a for a, b in zip(seq, seq[1:])]
        out["d_bal"] = sum(d)
        out["grow"] = out["d_bal"] / cap_lots * 100 if cap_lots and cap_lots > 0 else None
        up = all(x > 0 for x in d)
        out["press"] = bool(up and ((out["share"] or 0) > SBL_SHARE_TH or (out["grow"] or 0) > SBL_GROW_TH))
        cover_pct = -out["d_bal"] / seq[0] * 100 if seq[0] > 0 else 0
        above = len(c) >= 20 and float(c.iloc[-1]) > float(c.iloc[-20:].mean())
        out["cover"] = bool(all(x < 0 for x in d) and cover_pct > SBL_COVER_TH and above)
        out["cover_pct"] = cover_pct
    return out


def sbl_text(b: dict) -> str:
    """一行文字（給 AI 與信件）。"""
    t = f"借券賣出餘額 {b['bal']:,} 張、當日借券賣出 {b['sold']:,} 張"
    if b["share"] is not None:
        t += f"（占當日成交 {b['share']:.1f}%）"
    if b["d_bal"] is not None:
        t += f"，近 3 日餘額 {b['d_bal']:+,} 張" + (f"（占股本 {b['grow']:+.2f}%）" if b["grow"] is not None else "")
    if b["press"]:
        t += "；🚨 借券壓頂（外資避險／放空加碼）"
    if b["cover"]:
        t += "；🔥 借券強勢回補且站上 MA20"
    return t


def margin_text(m: dict) -> str:
    """一行文字（給 AI 與信件）。"""
    t = f"融資餘額 {m['margin']:,} 張、融券餘額 {m['short']:,} 張"
    if m["ratio"] is not None:
        t += f"、券資比 {m['ratio']:.1f}%"
    if m["d_margin"] is not None:
        t += f"（近 3 日融資 {m['d_margin']:+,} 張、融券 {m['d_short']:+,} 張）"
    if m["squeeze"]:
        t += "｜🔥 主力潛在軋空行情"
    if m["margin_call"]:
        t += "｜⚠️ 散戶死槓套牢，斷頭多殺多風險高"
    return t + f"（{m['date']}）"


# ---------------------------------------------------------------------
# ⑥ 月營收歷史（公開資訊觀測站彙總表）與個股每日本益比／股價淨值比歷史
# ---------------------------------------------------------------------
MOPS_REVENUE = "https://mopsov.twse.com.tw/nas/t21/{mkt}/t21sc03_{roc}_{month}_{kind}.html"  # kind 0 國內、1 國外（KY）
TWSE_PE_HIST = "https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU?date={y}{m:02d}01&stockNo={code}&response=json"
TPEX_PE_HIST = "https://www.tpex.org.tw/www/zh-tw/afterTrading/peQryStock?code={code}&date={y}%2F{m:02d}%2F01&response=json"
_REV_ROW = re.compile(r"<tr[^>]*>\s*<td[^>]*>\s*([0-9A-Z]{4,6})\s*</td>\s*<td[^>]*>[^<]*</td>((?:\s*<td[^>]*>[^<]*</td>){5})", re.I)
_TD = re.compile(r"<td[^>]*>([^<]*)</td>", re.I)


def fetch_mops_revenue(year: int, month: int, otc: bool = False, kind: int = 0) -> dict[str, dict] | None:
    """某年月（西元）全市場月營收彙總表。回傳 {代號: {"rev": 當月營收（千元）, "yoy": 去年同月增減%}}；
    尚未公布或查無資料回傳 None；連線失敗拋錯。"""
    url = MOPS_REVENUE.format(mkt="otc" if otc else "sii", roc=year - 1911, month=month, kind=kind)
    try:
        r = ms._request("GET", url, headers={"User-Agent": "Mozilla/5.0 (tw-stock-dashboard)"})
    except Exception as e:  # noqa: BLE001
        if "404" in str(e):
            return None
        raise
    text = r.content.decode("cp950", errors="replace")
    out = {}
    for code, cells in _REV_ROW.findall(text):
        v = [ms.to_float(x) for x in _TD.findall(cells)]  # 當月營收、上月營收、去年當月營收、上月比較%、去年同月%
        if not v or v[0] is None:
            continue
        yoy = v[4] if len(v) > 4 and v[4] is not None else (
            (v[0] / v[2] - 1) * 100 if len(v) > 2 and v[2] else None)
        out[code.upper()] = {"rev": v[0], "yoy": yoy}
    return out or None


def fetch_pe_month(code: str, year: int, month: int, otc: bool = False) -> list[tuple[pd.Timestamp, float | None, float | None]]:
    """單一個股某月每日（日期, 本益比, 股價淨值比）；本益比以近 4 季 EPS 計算，虧損時為空值。查無資料回傳空清單。"""
    if otc:
        data = ms._get_json(TPEX_PE_HIST.format(code=code, y=year, m=month))
        t = (data.get("tables") or [{}])[0] if isinstance(data, dict) else {}
        fields = t.get("fields") or ["日期", "本益比", "殖利率(%)", "股利年度", "股價淨值比", "財報年/季"]
        rows = t.get("data") or []
    else:
        data = ms._get_json(TWSE_PE_HIST.format(code=code, y=year, m=month))
        if not isinstance(data, dict) or data.get("stat") != "OK":
            return []
        fields, rows = data.get("fields") or [], data.get("data") or []
    if "本益比" not in fields or "股價淨值比" not in fields:
        return []
    ipe, ipb = fields.index("本益比"), fields.index("股價淨值比")
    out = []
    for r in rows:
        nums = re.findall(r"\d+", str(r[0]))
        if len(nums) < 3:
            continue
        try:
            day = pd.Timestamp(int(nums[0]) + 1911, int(nums[1]), int(nums[2]))
        except ValueError:
            continue
        pe, pb = ms.to_float(r[ipe]), ms.to_float(r[ipb])
        out.append((day, pe if pe and pe > 0 else None, pb if pb and pb > 0 else None))
    return out


# ---------------------------------------------------------------------
# ⑦ 集保戶股權分散表（每週快照，data/tdcc/）：千張大戶比與散戶比趨勢
# ---------------------------------------------------------------------
TDCC_UP, TDCC_UP_SUM = 2, 0.5      # 🔥 主力集中沉澱：連續 2 週大戶比上升，2 週累計 > +0.5 個百分點，且散戶比累計 < −0.5
TDCC_DOWN, TDCC_DOWN_SUM = 3, 1.0  # ⚠️ 大戶棄船：連續 3 週大戶比下降，3 週累計 < −1.0 個百分點，且散戶比累計增加


def tdcc_signal(df: pd.DataFrame) -> dict | None:
    """df：由舊到新、index 為資料日的週快照（big、retail、holders、big_holders）。
    週與週之間相隔超過 8 天（中間缺週）時，該段不判斷訊號。"""
    if df is None or df.empty:
        return None
    last = df.iloc[-1]
    out = {"date": df.index[-1].strftime("%Y-%m-%d"), "weeks": len(df), "big": float(last["big"]),
           "retail": float(last["retail"]), "holders": int(last["holders"]), "big_holders": int(last["big_holders"]),
           "d_big": None, "d_retail": None, "concentrate": False, "abandon": False}
    if len(df) < 2:
        return out
    db, dr = df["big"].diff(), df["retail"].diff()
    gap_ok = df.index.to_series().diff().dt.days.le(8)
    out["d_big"], out["d_retail"] = float(db.iloc[-1]), float(dr.iloc[-1])

    def window(n: int) -> bool:
        return len(df) > n and bool(gap_ok.iloc[-n:].all())

    if window(TDCC_UP):
        b, r = db.iloc[-TDCC_UP:], dr.iloc[-TDCC_UP:]
        out["concentrate"] = bool((b > 0).all() and b.sum() > TDCC_UP_SUM and r.sum() < -TDCC_UP_SUM)
    if window(TDCC_DOWN):
        b, r = db.iloc[-TDCC_DOWN:], dr.iloc[-TDCC_DOWN:]
        out["abandon"] = bool((b < 0).all() and b.sum() < -TDCC_DOWN_SUM and r.sum() > 0)
    return out


def tdcc_text(t: dict) -> str:
    s = f"千張大戶持股比 {t['big']:.2f}%、散戶（≤10 張）持股比 {t['retail']:.2f}%、股東 {t['holders']:,} 人"
    if t["d_big"] is not None:
        s += f"（較前一週 大戶 {t['d_big']:+.2f}、散戶 {t['d_retail']:+.2f} 個百分點）"
    if t["concentrate"]:
        s += "｜🔥 主力集中沉澱"
    if t["abandon"]:
        s += "｜⚠️ 大戶棄船散戶接盤"
    return s + f"（集保 {t['date']}，已累積 {t['weeks']} 週）"



# ---------------------------------------------------------------------
# 官方盤後日 K（最新一個交易日；以證交所／櫃買中心為主，補正 Yahoo 缺漏）
# ---------------------------------------------------------------------
# 證交所網站版「每日收盤行情（全部）」：參數寫 response=json 但實際回傳 UTF-8 CSV，比 OpenAPI 版更早更新
TWSE_DAY_ALL = "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY_ALL?response=json"


def _roc_ts(s) -> pd.Timestamp | None:
    d = ms.roc_to_date(str(s).replace("/", "").strip())
    return pd.Timestamp(d) if d else None


def _ohlcv(ts, o, h, l, c, v) -> dict | None:
    """五個值都要是有效數字（無成交時官方給 -- ）才採用。"""
    vals = [ms.to_float(x) for x in (o, h, l, c, v)]
    if ts is None or any(x is None for x in vals) or vals[3] <= 0:
        return None
    return {"date": ts, "Open": vals[0], "High": vals[1], "Low": vals[2], "Close": vals[3], "Volume": vals[4]}


def _twse_day_rows(text: str) -> list[list[str]]:
    """CSV（目前格式）或 JSON（fields／data）都能解析。"""
    text = text.lstrip("\ufeff").strip()
    if text.startswith("{"):
        import json
        j = json.loads(text)
        return [list(map(str, r)) for r in (j.get("data") or [])]
    rows = list(csv.reader(io.StringIO(text)))
    return [r for r in rows[1:] if len(r) >= 9]


def fetch_official_daily() -> tuple[dict[str, dict], list[str]]:
    """上市＋上櫃最新一個交易日的官方開高低收量（成交股數）。
    回傳 ({"2330.TW": {...開高低收量, "name": 中文簡稱}, ...}, 錯誤清單)；只保留普通股與 ETF，單一來源失敗時略過該市場。"""
    out, errors = {}, []
    try:
        text = ms._request("GET", TWSE_DAY_ALL).content.decode("utf-8-sig", "replace")
        for r in _twse_day_rows(text):
            # 日期, 證券代號, 證券名稱, 成交股數, 成交金額, 開盤價, 最高價, 最低價, 收盤價, ...
            code = r[1].strip()
            if ms.KEEP_CODE_RE.match(code) and (q := _ohlcv(_roc_ts(r[0]), r[5], r[6], r[7], r[8], r[3])):
                out[code + ".TW"] = {**q, "name": r[2].strip()}
    except Exception as e:  # noqa: BLE001
        errors.append(f"證交所每日收盤行情：{type(e).__name__}")
    try:
        for r in ms._request("GET", ms.TPEX_DAY).json():
            code = str(r.get("SecuritiesCompanyCode", "")).strip()
            if ms.KEEP_CODE_RE.match(code) and (q := _ohlcv(_roc_ts(r.get("Date")), r.get("Open"), r.get("High"),
                                                             r.get("Low"), r.get("Close"), r.get("TradingShares"))):
                out[code + ".TWO"] = {**q, "name": str(r.get("CompanyName", "")).strip()}
    except Exception as e:  # noqa: BLE001
        errors.append(f"櫃買中心每日收盤行情：{type(e).__name__}")
    return out, errors


def overlay_official(df: pd.DataFrame, q: dict | None, end: pd.Timestamp | None = None) -> pd.DataFrame:
    """以官方為主：官方最新交易日的開高低收量覆蓋 Yahoo 同一天的資料；Yahoo 缺這一天就補上。
    只動 df 已有的欄位；官方日期早於 df 第一天或晚於 end（回測結束日）時不處理。"""
    if not q or df.empty:
        return df
    ts = q["date"]
    if ts < df.index[0] or (end is not None and ts > end):
        return df
    cols = [c for c in ("Open", "High", "Low", "Close", "Volume") if c in df.columns]
    df = df.copy()
    for c in cols:
        df.loc[ts, c] = q[c]
    return df.sort_index()


# ---------------------------------------------------------------------
# 📊 季報三率（公開資訊觀測站「綜合損益表彙總表」t163sb04；全市場一季一張表，數值為年初累計、千元）
# ---------------------------------------------------------------------
MOPS_INCOME = "https://mopsov.twse.com.tw/mops/web/ajax_t163sb04"
_INC_REV = ("營業收入", "淨收益", "收益", "收入")
_INC_NET = ("本期淨利（淨損）", "本期稅後淨利（淨損）", "本期淨利")


def _income_value(row: dict, names) -> float | None:
    for n in names:
        if n in row and (v := ms.to_float(row[n])) is not None:
            return v
    return None


def fetch_income_season(roc_year: int, season: int, otc: bool = False) -> dict[str, dict] | None:
    """某年某季全市場綜合損益彙總（年初累計）。回傳 {代號: {"rev","cost","gross","op","net"}}（千元，缺值為 None）；
    尚未公布回傳 None；連線失敗拋錯。各產業（一般業、金融、證券、保險、異業）表格欄位不同，依表頭對應。"""
    form = {"encodeURIComponent": "1", "step": "1", "firstin": "1", "off": "1", "isQuery": "Y",
            "TYPEK": "otc" if otc else "sii", "year": str(roc_year), "season": f"{season:02d}"}
    r = ms._request("POST", MOPS_INCOME, data=form, timeout=25,
                    headers={"User-Agent": "Mozilla/5.0 (tw-stock-dashboard)"})
    text = r.content.decode("utf-8", "replace")
    out: dict[str, dict] = {}
    for tb in re.findall(r"<table[^>]*class='hasBorder'[^>]*>(.*?)</table>", text, re.S):
        heads = [re.sub(r"<[^>]+>|\s", "", h) for h in re.findall(r"<th[^>]*>(.*?)</th>", tb, re.S)]
        if "公司代號" not in heads:
            continue
        for tr in re.findall(r"<tr class='(?:even|odd)'>(.*?)</tr>", tb, re.S):
            cells = [re.sub(r"<[^>]+>|\s|&nbsp;", "", c) for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            row = dict(zip(heads, cells))
            code = row.get("公司代號", "")
            if not code:
                continue
            rev = _income_value(row, _INC_REV)
            if rev is None and "利息淨收益" in row:  # 銀行業：利息淨收益＋利息以外淨損益
                parts = [ms.to_float(row.get(k)) for k in ("利息淨收益", "利息以外淨損益")]
                rev = sum(p for p in parts if p is not None) if any(p is not None for p in parts) else None
            cost = _income_value(row, ("營業成本",))
            gross = _income_value(row, ("營業毛利（毛損）淨額", "營業毛利（毛損）"))
            if gross is None and rev is not None and cost is not None:
                gross = rev - cost
            out[code] = {"rev": rev, "cost": cost, "gross": gross,
                         "op": _income_value(row, ("營業利益（損失）", "營業利益")), "net": _income_value(row, _INC_NET)}
    return out or None


def latest_seasons(n: int, today: date | None = None) -> list[tuple[int, int]]:
    """依法定申報期限推估已公布的最近 n 季（西元年, 季），由舊到新。
    期限：Q1 5/15、Q2 8/14、Q3 11/14、年報（Q4）次年 3/31；期限隔天才視為已公布。"""
    d = today or datetime.now(timezone.utc).date()
    y, md = d.year, (d.month, d.day)
    if md > (11, 14):
        cur = (y, 3)
    elif md > (8, 14):
        cur = (y, 2)
    elif md > (5, 15):
        cur = (y, 1)
    elif md > (3, 31):
        cur = (y - 1, 4)
    else:
        cur = (y - 1, 3)
    out = [cur]
    while len(out) < n:
        yy, q = out[-1]
        out.append((yy - 1, 4) if q == 1 else (yy, q - 1))
    return out[::-1]


def quarter_ratios(cum: dict[tuple[int, int], dict | None]) -> pd.DataFrame:
    """由各季年初累計值還原單季（Q1＝累計；Qn＝本季累計 − 上季累計），計算三率（%）。
    回傳 index 為「YYYYQn」、欄位 rev／gross_m／op_m／net_m 的表（由舊到新）；缺上一季累計的季別略過。"""
    rows = []
    for (y, q) in sorted(cum):
        cur = cum.get((y, q))
        if not cur:
            continue
        prev = None if q == 1 else cum.get((y, q - 1))
        if q != 1 and not prev:
            continue

        def single(k):
            a = cur.get(k)
            if a is None:
                return None
            if q == 1:
                return a
            b = prev.get(k)
            return None if b is None else a - b
        rev = single("rev")
        if not rev or rev <= 0:
            continue
        pct = lambda v: v / rev * 100 if v is not None else None  # noqa: E731
        rows.append({"q": f"{y}Q{q}", "rev": rev, "gross_m": pct(single("gross")), "op_m": pct(single("op")),
                     "net_m": pct(single("net"))})
    return pd.DataFrame(rows).set_index("q") if rows else pd.DataFrame()


GOLD_GROSS_YOY, WARN_REV_YOY, WARN_GROSS_DROP = 1.5, 10.0, 2.0


def quality_signals(df: pd.DataFrame, rev_yoy: float | None) -> dict:
    """三率雙增黃金期與獲利結構惡化警示（皆為百分點比較）。
    - 🏆 三率雙增黃金期：本季毛利率 − 去年同季毛利率 > +1.5 個百分點，且本季營業利益率高於去年同季
    - ⚠️ 獲利結構惡化：最新月營收 YoY > 10%，但（毛利率連 2 季下滑且合計 > 2.0 個百分點，或本季營業利益率 < 0%）"""
    out = {"gold": False, "warn": False, "gross_yoy": None, "op_yoy": None, "gross_drop2": None}
    if df.empty:
        return out
    last = df.iloc[-1]
    y, q = int(df.index[-1][:4]), df.index[-1][-1]
    ly = f"{y - 1}Q{q}"
    if ly in df.index:
        base = df.loc[ly]
        if pd.notna(last["gross_m"]) and pd.notna(base["gross_m"]):
            out["gross_yoy"] = float(last["gross_m"] - base["gross_m"])
        if pd.notna(last["op_m"]) and pd.notna(base["op_m"]):
            out["op_yoy"] = float(last["op_m"] - base["op_m"])
        out["gold"] = bool(out["gross_yoy"] is not None and out["gross_yoy"] > GOLD_GROSS_YOY
                           and out["op_yoy"] is not None and out["op_yoy"] > 0)
    g = df["gross_m"].dropna()
    if len(g) >= 3 and g.index[-1] == df.index[-1]:
        d1, d2 = g.iloc[-2] - g.iloc[-3], g.iloc[-1] - g.iloc[-2]
        if d1 < 0 and d2 < 0:
            out["gross_drop2"] = float(-(d1 + d2))
    op_neg = pd.notna(last["op_m"]) and last["op_m"] < 0
    out["warn"] = bool(rev_yoy is not None and rev_yoy > WARN_REV_YOY
                       and ((out["gross_drop2"] or 0) > WARN_GROSS_DROP or op_neg))
    return out
