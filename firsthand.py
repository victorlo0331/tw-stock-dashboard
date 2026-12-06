"""第一手源頭資訊引擎：官方即時重訊、三大法人買賣超、內部人申報轉讓、盤中爆量異動。

只負責抓取與解析（不依賴 Streamlit）；快取由 app.py 的 st.cache_data 包裝。
連線沿用 market_scan._request 的 SSL 處理：一般驗證 → 寬鬆旗標 → 最後 verify=False。
"""
from __future__ import annotations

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
TPEX_INSTI = "https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading"  # 上櫃三大法人（最新一日）

OFFICIAL_BADGE = "🏛️ 官方源頭公告"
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
def volume_signal(full: pd.DataFrame) -> dict | None:
    """今日（最新一根日 K）成交量 ÷ 前 5 日平均量；量比 > 1.8 且上漲 → 主力異常爆量進場。"""
    if full is None or len(full) < 7:
        return None
    last, prev = full.iloc[-1], full.iloc[-2]
    avg5 = float(full["Volume"].iloc[-6:-1].mean())
    if not avg5:
        return None
    ratio = float(last["Volume"]) / avg5
    pct = (float(last["Close"]) / float(prev["Close"]) - 1) * 100
    today = pd.Timestamp.now(tz=TZ).date()
    return {
        "date": full.index[-1].date().isoformat(),
        "is_today": full.index[-1].date() == today,
        "lots": round(float(last["Volume"]) / 1000), "avg5_lots": round(avg5 / 1000),
        "ratio": ratio, "pct": pct, "hot": ratio > HOT_RATIO and pct > 0,
    }


def firsthand_lines(name: str, symbol: str, material: list[dict], insti: dict | None,
                    insider: list[dict], vol: dict | None) -> str:
    """給 AI 的第一手情報區塊（純文字）。"""
    lines = [f"【⚡ 第一手源頭情報：{name}（{symbol}）】"]
    if material:
        lines.append("- 🏛️ 官方源頭重訊（公開資訊觀測站／證交所／櫃買中心當日重大訊息）：")
        lines += [f"  - {m['published']:%Y-%m-%d %H:%M}｜{m['title']}" if m["published"] else f"  - {m['title']}"
                  for m in material[:5]]
    else:
        lines.append("- 🏛️ 官方源頭重訊：今日無本公司重大訊息")
    if insti:
        lines.append(
            f"- 💰 三大法人買賣超（{insti['date']}，單位：張）：外資 {insti['foreign_1d']:+,}、投信 {insti['trust_1d']:+,}、"
            f"自營商 {insti['dealer_1d']:+,}、合計 {insti['total_1d']:+,}；"
            f"近 {insti['days']} 個交易日累計：外資 {insti['foreign_nd']:+,}、投信 {insti['trust_nd']:+,}、合計 {insti['total_nd']:+,}")
    else:
        lines.append("- 💰 三大法人買賣超：查無資料")
    if vol:
        lines.append(
            f"- 📊 量能異動（{vol['date']}{'，盤中即時' if vol['is_today'] else ''}）：成交 {vol['lots']:,} 張，"
            f"為近 5 日均量 {vol['avg5_lots']:,} 張的 {vol['ratio']:.2f} 倍，漲跌 {vol['pct']:+.2f}%"
            + ("｜🔥 主力異常爆量進場（量比 > 1.8 且上漲）" if vol["hot"] else ""))
    if insider:
        lines.append("- ⚠️ 內部人申報賣股預警：" + "；".join(insider_text(i) for i in insider[:3]))
    else:
        lines.append("- 內部人持股轉讓事前申報：今日無")
    return "\n".join(lines)
