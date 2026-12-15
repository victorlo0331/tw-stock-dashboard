"""台股全市場（上市＋上櫃）動態海選 Top 10 ＋ 實證防幻覺檢查。

資料來源（官方盤後 OpenAPI，免寫死名單）：
- 證交所 STOCK_DAY_ALL：Code、Name、TradeVolume（股）、TradeValue、ClosingPrice、Change
- 證交所 BWIBBU_ALL：Code、PEratio、DividendYield、PBratio
- 櫃買中心 tpex_mainboard_daily_close_quotes：SecuritiesCompanyCode、CompanyName、Close、Change、
  TradingShares（股）、TransactionAmount
- 櫃買中心 tpex_mainboard_peratio_analysis：SecuritiesCompanyCode、PriceEarningRatio、YieldRatio、PriceBookRatio
- 公司基本資料 t187ap03_L／mopsfin_t187ap03_O：全名、產業別代碼、實收資本額、成立與上市櫃日期
- 月營收 t187ap05_L／mopsfin_t187ap05_O：中文產業別、營收年增率
- 綜合損益表 t187ap06_L_ci／mopsfin_t187ap06_O_ci：毛利率
- 公開資訊觀測站 t05st03（逐檔）：主要經營業務（OpenAPI 沒有這個欄位）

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

# 公司基本資料（產業別代碼、全名、資本額、成立日）、月營收（中文產業別、營收年增率）、綜合損益表（毛利率）
TWSE_PROFILE = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
TPEX_PROFILE = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"
TWSE_REVENUE = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"
TPEX_REVENUE = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"
TWSE_INCOME = "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ci"
TPEX_INCOME = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_ci"
# 公開資訊觀測站「公司基本資料」：OpenAPI 沒有「主要經營業務」，只有這裡有（逐檔查詢）
MOPS_PROFILE = "https://mops.twse.com.tw/mops/api/t05st03"

# 證交所／櫃買中心產業別代碼 → 中文（月營收表查不到中文名稱時使用）
INDUSTRY_CODE_ZH = {
    "01": "水泥工業", "02": "食品工業", "03": "塑膠工業", "04": "紡織纖維", "05": "電機機械",
    "06": "電器電纜", "08": "玻璃陶瓷", "09": "造紙工業", "10": "鋼鐵工業", "11": "橡膠工業",
    "12": "汽車工業", "14": "建材營造", "15": "航運業", "16": "觀光餐旅", "17": "金融保險",
    "18": "貿易百貨", "19": "綜合", "20": "其他", "21": "化學工業", "22": "生技醫療業",
    "23": "油電燃氣業", "24": "半導體業", "25": "電腦及週邊設備業", "26": "光電業",
    "27": "通信網路業", "28": "電子零組件業", "29": "電子通路業", "30": "資訊服務業",
    "31": "其他電子業", "32": "文化創意業", "33": "農業科技業", "34": "電子商務",
    "35": "綠能環保", "36": "數位雲端", "37": "運動休閒", "38": "居家生活", "80": "管理股票",
    "91": "存託憑證",
}

MIN_LOTS = 1500          # 日成交量下限（張）
STAGE1_SIZE = 20         # 第一階段候選數
TOP_N = 10               # 最終名單，嚴格 10 檔
COMMON_STOCK_RE = re.compile(r"^[1-9]\d{3}$")  # 純 4 碼且不以 0 開頭 → 排除 ETF、特別股、權證
KEEP_CODE_RE = re.compile(r"^([1-9]\d{3}|00\d{2,4}[A-Z]?)$")  # 讀入時保留：普通股＋ETF（查名稱用），丟掉權證等

STRATEGIES = {
    "📈 爆量轉強＋合理估值潛力股": "當日上漲且本益比 0～30 倍；第一階段依成交張數 35%、漲幅 45%、低本益比 20% 排名。",
    "💰 高殖利率＋低本益比價值股": "殖利率 ≥ 4% 且本益比 0～15 倍；第一階段依殖利率 50%、低本益比 30%、成交張數 20% 排名。",
    "🚀 強勢動能突破股": "當日漲幅 ≥ 3%；第一階段依漲幅 60%、成交張數 40% 排名。",
}
DEFAULT_STRATEGY = next(iter(STRATEGIES))

NO_NEWS_SENTENCE = "近期無公開重大新聞報導，本次入選純粹基於量價與技術面轉強"
DOMAIN_UNKNOWN = "公開資料不足，無法判定核心關聯"

SCREEN_SYSTEM_PROMPT = f"""你是台股量化研究助理，任務是只根據使用者提供的「事實包（Fact Sheet）」逐檔說明股票入選潛力名單的原因。

【防幻覺鐵律】
1. 嚴格禁止捏造任何未出現在資料中的數字、營收、訂單或事件。
2. 每一句潛力理由後方，必須明確標註依據來源，例如：【數據依據：收盤價 XX 元、PE XX、站上 20 日均線】或【新聞依據：媒體名稱《新聞標題》】。
3. 若該檔股票無近期新聞，必須直接寫明『{NO_NEWS_SENTENCE}』，嚴禁自行腦補。

【補充規則】
- 數字只能照抄事實包中的數值（可四捨五入到小數 1 位），不可自行推算新數字。
- 新聞依據的媒體名稱與《標題》必須與事實包完全一致，不可改寫或合併標題。
- 不得提供目標價、保證報酬或明確買賣指令。
- 全程使用繁體中文。

【所屬領域與操作週期標籤】
- 「所屬領域與核心關聯」優先根據事實包的「官方產業別」與「主要經營業務」（證交所／櫃買中心／公開資訊觀測站官方資料），
  再參考官方板塊、細分產業、公司簡介（Yahoo Finance）與新聞標題撰寫，
  句末標註【官方資料依據：產業別…／主要經營業務…】、【公司簡介依據：…】或【新聞依據：媒體《標題》】。
- 本益比、殖利率或財務比率缺漏「不代表」無法判斷產業領域；只要有官方產業別或主要經營業務，就必須寫出具體領域與業務。
  只有在官方產業別、主要經營業務、公司簡介與新聞全部缺漏時，才可寫「公開資料不足，無法判定核心關聯」。
- 「操作週期屬性」只能從【⚡ 短期動能股】、【🌊 中期波段股】、【🏛️ 長期價值/成長股】、【🔥 話題題材股】四類中選擇，
  並附上事實包中的量化依據。"""

# 操作週期屬性：標籤 → 徽章顏色
HORIZONS = {
    "⚡ 短期動能股": "#ef6c00",
    "🌊 中期波段股": "#1e88e5",
    "🏛️ 長期價值/成長股": "#6a1b9a",
    "🔥 話題題材股": "#d81b60",
}
_HORIZON_KEYS = {"短期": "⚡ 短期動能股", "中期": "🌊 中期波段股", "長期": "🏛️ 長期價值/成長股", "題材": "🔥 話題題材股",
                 "話題": "🔥 話題題材股"}

# yfinance industry → 中文（未列出者顯示英文原文）
INDUSTRY_ZH = {
    "Semiconductors": "半導體", "Semiconductor Equipment & Materials": "半導體設備與材料",
    "Computer Hardware": "電腦硬體", "Electronic Components": "電子零組件",
    "Communication Equipment": "通訊網路設備", "Consumer Electronics": "消費性電子",
    "Electrical Equipment & Parts": "電機電子設備", "Scientific & Technical Instruments": "精密儀器",
    "Information Technology Services": "資訊服務", "Software - Application": "應用軟體",
    "Software - Infrastructure": "基礎軟體", "Electronics & Computer Distribution": "電子通路",
    "Solar": "太陽能", "Marine Shipping": "航運", "Airlines": "航空",
    "Integrated Freight & Logistics": "物流", "Auto Parts": "汽車零組件",
    "Auto Manufacturers": "汽車製造", "Steel": "鋼鐵", "Aluminum": "鋁業", "Copper": "銅業",
    "Chemicals": "化學", "Specialty Chemicals": "特用化學", "Oil & Gas Refining & Marketing": "石油煉製",
    "Building Materials": "建材", "Engineering & Construction": "營建工程",
    "Real Estate - Development": "建設開發", "Real Estate Services": "不動產服務",
    "Banks - Regional": "銀行", "Banks - Diversified": "銀行", "Insurance - Life": "壽險",
    "Insurance - Property & Casualty": "產險", "Capital Markets": "證券", "Credit Services": "租賃信貸",
    "Financial Conglomerates": "金控", "Asset Management": "資產管理",
    "Telecom Services": "電信", "Textile Manufacturing": "紡織", "Apparel Manufacturing": "成衣",
    "Footwear & Accessories": "製鞋", "Packaged Foods": "食品", "Food Distribution": "食品通路",
    "Grocery Stores": "零售超市", "Department Stores": "百貨", "Specialty Retail": "專門零售",
    "Leisure": "休閒", "Lodging": "觀光飯店", "Restaurants": "餐飲",
    "Biotechnology": "生技", "Drug Manufacturers - Specialty & Generic": "製藥",
    "Medical Devices": "醫療器材", "Medical Instruments & Supplies": "醫療耗材",
    "Specialty Industrial Machinery": "工業機械", "Industrial Distribution": "工業通路",
    "Metal Fabrication": "金屬加工", "Tools & Accessories": "工具機",
    "Paper & Paper Products": "造紙", "Packaging & Containers": "包裝",
    "Utilities - Renewable": "綠能", "Utilities - Regulated Electric": "電力",
    "Rubber & Plastics": "橡膠塑膠", "Furnishings, Fixtures & Appliances": "家電家具",
    "Electronic Gaming & Multimedia": "遊戲", "Internet Content & Information": "網路服務",
    "Pollution & Treatment Controls": "環保", "Security & Protection Services": "安控",
    "Aerospace & Defense": "航太國防", "Farm Products": "農產品",
    "Business Equipment & Supplies": "辦公設備與事務機器", "Conglomerates": "綜合企業",
    "Household & Personal Products": "家用與個人用品", "Beverages - Non-Alcoholic": "飲料",
    "Residential Construction": "住宅營建", "Infrastructure Operations": "基礎建設營運",
    "Oil & Gas Equipment & Services": "油氣設備與服務", "Diagnostics & Research": "檢測與研究",
    "Luxury Goods": "精品", "Recreational Vehicles": "自行車與休旅車", "Trucking": "陸運貨運",
    "Railroads": "鐵路運輸", "Waste Management": "廢棄物處理", "Advertising Agencies": "廣告",
    "Education & Training Services": "教育訓練", "Staffing & Employment Services": "人力資源",
    "Specialty Business Services": "商業服務", "Consulting Services": "顧問服務",
    "Rental & Leasing Services": "租賃服務", "Lumber & Wood Production": "木材",
    "Other Industrial Metals & Mining": "金屬礦業", "Agricultural Inputs": "農業資材",
    "Health Information Services": "醫療資訊", "Medical Care Facilities": "醫療院所",
    "Pharmaceutical Retailers": "藥品零售", "Internet Retail": "電商", "Entertainment": "娛樂",
    "Publishing": "出版", "Broadcasting": "廣播電視", "Gambling": "博弈",
    "Travel Services": "旅遊服務", "Personal Services": "個人服務", "Auto & Truck Dealerships": "汽車經銷",
    "Home Improvement Retail": "居家修繕零售", "Uranium": "鈾礦", "Gold": "黃金",
    "Oil & Gas Integrated": "綜合石油", "Oil & Gas E&P": "油氣探勘", "Thermal Coal": "煤炭",
    "Utilities - Diversified": "綜合公用事業", "Utilities - Regulated Gas": "天然氣",
    "Utilities - Independent Power Producers": "民營電廠", "Insurance - Diversified": "綜合保險",
    "Insurance Brokers": "保險經紀", "Mortgage Finance": "房貸金融", "Shell Companies": "控股公司",
}
SECTOR_ZH = {
    "Technology": "科技", "Financial Services": "金融", "Industrials": "工業",
    "Consumer Cyclical": "循環性消費", "Consumer Defensive": "民生消費", "Basic Materials": "原物料",
    "Communication Services": "通訊服務", "Healthcare": "醫療保健", "Energy": "能源",
    "Utilities": "公用事業", "Real Estate": "不動產",
}


def industry_label(fact: dict) -> str:
    """產業標籤：證交所／櫃買官方中文產業別 → yfinance 細分產業 → yfinance 板塊。"""
    if fact.get("官方產業別"):
        return fact["官方產業別"]
    ind, sec = fact.get("細分產業"), fact.get("官方板塊")
    if ind:
        return INDUSTRY_ZH.get(ind, ind)
    if sec:
        return SECTOR_ZH.get(sec, sec)
    return "產業別未公開"


def normalize_horizon(label: str | None) -> str | None:
    """把 AI 回傳的週期文字對應到四個標準標籤；對不上回傳 None。"""
    if not label:
        return None
    for k, v in _HORIZON_KEYS.items():
        if k in label:
            return v
    return None


def classify_horizon(f: dict) -> tuple[str, str | None, str]:
    """程式端量化規則判定（AI 未回傳或標籤無效時使用，也作為交叉比對）。回傳 (主要, 次要, 依據)。"""
    pe, y = f.get("本益比"), f.get("殖利率%")
    pct, vr, rsi, ret20 = (f.get(k) or 0 for k in ("漲跌幅%", "量比_今日對20日均量", "RSI14", "近20日漲跌幅%"))
    close, ma20, ma60 = f["收盤價"], f.get("MA20") or 0, f.get("MA60") or 0
    bull = "均線多頭排列" in f.get("均線位置", [])

    theme = (pe is None or pe > 40) and (pct >= 5 or vr >= 2)
    long_ = (pe is not None and 0 < pe <= 15 and (y or 0) >= 4) or \
            (bull and pe is not None and 0 < pe <= 25 and (y or 0) >= 2)
    mid = close > ma20 and close > ma60 and 50 <= rsi <= 70 and 5 <= ret20 <= 30
    short = pct >= 5 or vr >= 2 or rsi > 70
    strong_short = pct >= 7 or rsi > 70 or ret20 > 25 or vr >= 3  # 短線訊號強烈時優先標為短期

    order = [("🔥 話題題材股", theme), ("⚡ 短期動能股", strong_short), ("🏛️ 長期價值/成長股", long_),
             ("🌊 中期波段股", mid), ("⚡ 短期動能股", short)]
    hits = list(dict.fromkeys(k for k, ok in order if ok))
    if not hits:
        hits = ["🌊 中期波段股" if close > ma20 else "⚡ 短期動能股"]
    v = lambda x, s="": "無資料" if x is None else f"{x}{s}"  # noqa: E731
    basis = (f"【數據依據：漲跌幅 {v(f.get('漲跌幅%'), '%')}、量比 {v(f.get('量比_今日對20日均量'))}、"
             f"RSI14 {v(f.get('RSI14'))}、本益比 {v(pe)}、殖利率 {v(y, '%')}、近20日漲跌幅 {v(f.get('近20日漲跌幅%'), '%')}"
             f"{'、均線多頭排列' if bull else ''}】")
    return hits[0], (hits[1] if len(hits) > 1 else None), basis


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


_HEADERS = {"User-Agent": "Mozilla/5.0 (tw-stock-dashboard)", "Accept": "application/json"}
# 網站：任何官方端點 4 秒（連線／兩次收到資料的間隔）沒回應就放棄並降級，不卡住整頁。
# GitHub Actions 排程（daily_alert.py）不需秒開，會在啟動時自行調長。
DEFAULT_TIMEOUT = 4


def _request(method: str, url: str, **kw) -> requests.Response:
    """三段式 SSL 處理：一般驗證 → 寬鬆旗標（仍驗證憑證）→ 最後才對這些公開唯讀資料關閉驗證。"""
    kw.setdefault("headers", _HEADERS)
    kw.setdefault("timeout", DEFAULT_TIMEOUT)
    try:
        r = requests.request(method, url, **kw)
    except requests.exceptions.SSLError:
        s = requests.Session()
        s.mount("https://", _LenientSSLAdapter())
        try:
            r = s.request(method, url, **kw)
        except requests.exceptions.SSLError:
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            r = requests.request(method, url, verify=False, **kw)
    r.raise_for_status()
    return r


def _get_json(url: str) -> list[dict]:
    return _request("GET", url).json()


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
    """合併上市、上櫃行情與本益比／殖利率（尚未套用成交量過濾）。

    記憶體優化：櫃買總表約 1.4 萬列大多是權證，讀入時就只保留股票與 ETF 代號
    （ETF 只用來查中文名稱），並只留下需要的欄位。
    """
    rows = []
    twpe = {r["Code"].strip(): r for r in raw.get("twse_pe", [])}
    for r in raw.get("twse_day", []):
        code = r.get("Code", "").strip()
        if not KEEP_CODE_RE.match(code):
            continue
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
        if not KEEP_CODE_RE.match(code):
            continue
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
    df = df.drop(columns=["shares"])
    df[["market", "suffix"]] = df[["market", "suffix"]].astype("category")
    return df


# ---------------------------------------------------------------------
# 官方公司基本資料（產業別、主要經營業務、資本額、營收成長、毛利率）
# ---------------------------------------------------------------------
def _ymd(s) -> str | None:
    s = str(s or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    m = re.match(r"^(\d{2,3})/(\d{1,2})/(\d{1,2})$", s)  # 民國 87/07/18
    if m:
        return f"{int(m[1]) + 1911}-{int(m[2]):02d}-{int(m[3]):02d}"
    return None


def fetch_company_profiles() -> tuple[dict[str, dict], list[str]]:
    """上市＋上櫃全部公司（約 2,000 檔）的官方基本資料，回傳 (代號 → 精簡欄位, 錯誤清單)。

    合併三種官方 OpenAPI，只保留需要的欄位（原始 JSON 約 7 MB，精簡後約 1 MB 以下）：
    - 基本資料：公司全名、產業別代碼、實收資本額、成立日期、上市櫃日期
    - 月營收：中文產業別、最新月營收年增率、累計營收年增率
    - 綜合損益表：本年累計毛利率
    """
    out: dict[str, dict] = {}
    errors: list[str] = []

    def load(key, url):
        try:
            return _get_json(url)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{key}: {type(e).__name__}")
            return []

    for r in load("twse_profile", TWSE_PROFILE):
        code = str(r.get("公司代號", "")).strip()
        out[code] = {"公司全名": r.get("公司名稱", "").strip(), "市場": "上市",
                     "產業別": INDUSTRY_CODE_ZH.get(str(r.get("產業別", "")).strip()),
                     "實收資本額億元": _round((to_float(r.get("實收資本額")) or 0) / 1e8, 2) or None,
                     "成立日期": _ymd(r.get("成立日期")), "上市櫃日期": _ymd(r.get("上市日期"))}
    for r in load("tpex_profile", TPEX_PROFILE):
        code = str(r.get("SecuritiesCompanyCode", "")).strip()
        out[code] = {"公司全名": r.get("CompanyName", "").strip(), "市場": "上櫃",
                     "產業別": INDUSTRY_CODE_ZH.get(str(r.get("SecuritiesIndustryCode", "")).strip()),
                     "實收資本額億元": _round((to_float(r.get("Paidin.Capital.NTDollars")) or 0) / 1e8, 2) or None,
                     "成立日期": _ymd(r.get("DateOfIncorporation")), "上市櫃日期": _ymd(r.get("DateOfListing"))}

    for key, url in (("twse_revenue", TWSE_REVENUE), ("tpex_revenue", TPEX_REVENUE)):
        for r in load(key, url):
            code = str(r.get("公司代號", "")).strip()
            if code not in out:
                continue
            d = out[code]
            if (ind := str(r.get("產業別", "")).strip()):
                d["產業別"] = ind  # 月營收表直接提供中文產業別，比代碼對照更完整
            ym = str(r.get("資料年月", "")).strip()
            if len(ym) == 5 and ym.isdigit():
                d["營收資料年月"] = f"{int(ym[:3]) + 1911}-{ym[3:]}"
            d["月營收年增率%"] = _round(to_float(r.get("營業收入-去年同月增減(%)")), 2)
            d["累計營收年增率%"] = _round(to_float(r.get("累計營業收入-前期比較增減(%)")), 2)

    for key, url, code_key, year_key, q_key in (
            ("twse_income", TWSE_INCOME, "公司代號", "年度", "季別"),
            ("tpex_income", TPEX_INCOME, "SecuritiesCompanyCode", "Year", "Season")):
        for r in load(key, url):
            code = str(r.get(code_key, "")).strip()
            rev, gp = to_float(r.get("營業收入")), to_float(r.get("營業毛利（毛損）淨額"))
            if code in out and rev and rev > 0 and gp is not None:
                out[code]["毛利率%"] = _round(gp / rev * 100, 2)
                y, q = str(r.get(year_key, "")).strip(), str(r.get(q_key, "")).strip()
                if y.isdigit():
                    out[code]["財報期間"] = f"{int(y) + 1911} 年前 {q} 季累計"
    return out, errors


def _round(v, nd=2):
    return None if v is None else round(float(v), nd)


def fetch_main_business(code: str) -> dict:
    """公開資訊觀測站「公司基本資料」：主要經營業務＋中文產業別（逐檔查詢，查無時回傳空 dict）。"""
    r = _request("POST", MOPS_PROFILE, json={"companyId": code},
                 headers={**_HEADERS, "Content-Type": "application/json"})
    res = (r.json() or {}).get("result") or {}
    val = lambda k: str((res.get(k) or {}).get("value") or "").strip()  # noqa: E731
    biz = re.sub(r"[、，,]{2,}", "、", val("mainBusiness")).strip("、，, ")
    biz = re.sub(r"\s+", " ", biz)
    return {k: v for k, v in {
        "主要經營業務": biz[:500] or None,
        "產業別": val("industryCategory") or None,
        "公司全名": val("companyName") or None,
    }.items() if v}


def official_profile(code: str, profiles: dict[str, dict], business: dict | None = None) -> dict:
    """合併官方總表與觀測站逐檔資料；觀測站的產業別與全名優先。"""
    return {**profiles.get(code, {}), **(business or {})}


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


def budget_a_stage1(df: pd.DataFrame, n: int = STAGE1_SIZE) -> pd.DataFrame:
    """預算 A 組（整張買得起的低價股）初篩：當日量增轉強（上漲）或低本益比（0～15 倍）優先；
    分數＝漲幅 40%＋成交張數 30%＋低本益比 30%。輸入應已過濾價格與流動性。"""
    if df.empty:
        return df.assign(s1=[], meets=[])
    d = df.copy()
    pe_ok = d["pe"].where(d["pe"] > 0)
    cond = (d["pct"] > 0) | ((d["pe"] > 0) & (d["pe"] <= 15))
    d["s1"] = (0.4 * _rank(d["pct"]) + 0.3 * _rank(d["lots"]) + 0.3 * _rank(pe_ok, ascending=False)).round(1)
    d["meets"] = cond.fillna(False)
    return d.sort_values(["meets", "s1"], ascending=[False, False]).head(n * 2)


# ---------------------------------------------------------------------
# 第二階段：技術面精算
# ---------------------------------------------------------------------
def _rsi(close: pd.Series, n: int = 14) -> pd.Series:
    delta = close.diff()
    g = delta.clip(lower=0).ewm(alpha=1 / n, min_periods=n, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, min_periods=n, adjust=False).mean()
    return 100 - 100 / (1 + g / loss)


def technicals(hist: pd.DataFrame) -> dict | None:
    """hist 需至少 60 根日 K，只會用到 Close 與 Volume 欄位。"""
    if hist.empty or "Close" not in hist:
        return None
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


# ---------------------------------------------------------------------
# 🌐 全市場類股資金輪動（上市產業類股指數；歷史日可查）
# ---------------------------------------------------------------------
TWSE_BFIAMU = "https://www.twse.com.tw/rwd/zh/afterTrading/BFIAMU?date={day}&response=json"   # 各類指數日成交量值
TWSE_MI_IND = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={day}&type=IND&response=json"  # 價格指數
TWSE_FMTQIK = "https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date={day}&response=json"   # 當月每日市場成交資訊
SECTOR_PARENTS = ("電子", "化學生技醫療")  # 上層加總類別（包含子類股），不列入輪動避免重複計算
SECTOR_DAYS = 20
RS_HOT, SHARE_HOT, SECTOR_BONUS = 105.0, 1.5, 5


def sector_key(name: str) -> str:
    """類股指數名稱與公司產業別統一成同一個鍵：去掉「類指數」「工業」「業」等字尾（例：半導體類指數、半導體業 → 半導體）。"""
    k = re.sub(r"\s", "", str(name or ""))
    k = re.sub(r"(類報酬指數|類指數)$", "", k)
    k = re.sub(r"(工業|業)$", "", k)
    return k


def fetch_sector_values(day: str) -> dict[str, float] | None:
    """單日各產業類股成交金額（元），只留最底層類股；非交易日或尚未公布回傳 None；連線失敗拋錯。"""
    data = _get_json(TWSE_BFIAMU.format(day=day))
    if not isinstance(data, dict) or data.get("stat") != "OK" or not data.get("data"):
        return None
    out = {}
    for r in data["data"]:
        k = sector_key(r[0])
        if k and k not in SECTOR_PARENTS and (v := to_float(r[2])) is not None:
            out[k] = v
    return out or None


def fetch_sector_index(day: str) -> dict[str, float] | None:
    """單日上市產業類股指數收盤（含「加權」＝發行量加權股價指數）；非交易日回傳 None；連線失敗拋錯。"""
    data = _get_json(TWSE_MI_IND.format(day=day))
    if not isinstance(data, dict) or data.get("stat") != "OK":
        return None
    out = {}
    for t in data.get("tables") or []:
        if "臺灣證券交易所" not in str(t.get("title")) or "價格指數" not in str(t.get("title")):
            continue
        for r in t.get("data") or []:
            name = re.sub(r"\s", "", str(r[0]))
            v = to_float(r[1])
            if v is None:
                continue
            if name == "發行量加權股價指數":
                out["加權"] = v
            elif name.endswith("類指數"):
                out[sector_key(name)] = v
    return out or None


def fetch_market_month(day: str) -> list[tuple[str, float]]:
    """day 所在月份每個交易日的全市場成交金額（元）：[(YYYYMMDD, 金額)]，由舊到新；連線失敗拋錯。"""
    data = _get_json(TWSE_FMTQIK.format(day=day))
    out = []
    if isinstance(data, dict) and data.get("stat") == "OK":
        for r in data.get("data") or []:
            d = roc_to_date(str(r[0]).replace("/", ""))  # 115/12/01 → 1151201
            if d and (v := to_float(r[2])) is not None:
                out.append((d.strftime("%Y%m%d"), v))
    return out


def sector_rotation(values: list[tuple[str, dict]], totals: dict[str, float],
                    idx_now: dict[str, float], idx_then: dict[str, float]) -> pd.DataFrame:
    """values：由新到舊 [(YYYYMMDD, {類股: 成交金額})]（最多 20 日）；totals：{日: 全市場成交金額}；idx_now／idx_then：今日與 20 日前指數。
    - 20 日漲跌幅（%）＝ 今日指數 ÷ 20 個交易日前指數 − 1
    - 相對強度 RS ＝（1 ＋ 類股 20 日漲跌幅）÷（1 ＋ 加權指數 20 日漲跌幅）× 100（100＝與大盤同步；資料缺漏時預設 100）
    - 資金占有率（%）＝ 類股當日成交金額 ÷ 全市場當日成交金額 × 100；與近 20 日平均占有率比較
    - 🔥 吸金主流：RS > 105 且今日占有率 > 近 20 日平均 × 1.5"""
    if not values:
        return pd.DataFrame()
    day0, today = values[0]
    def ret(k):
        a, b = idx_now.get(k), idx_then.get(k)
        return (a / b - 1) if a and b else None
    mkt = ret("加權")
    rows = []
    for k, v in today.items():
        tot0 = totals.get(day0)
        share = v / tot0 * 100 if tot0 else None
        hist = [d[k] / totals[dd] * 100 for dd, d in values if k in d and totals.get(dd)]
        avg = sum(hist) / len(hist) if hist else None
        r = ret(k)
        rs = (1 + r) / (1 + mkt) * 100 if r is not None and mkt is not None and (1 + mkt) > 0 else 100.0
        rows.append({"sector": k, "value": v, "share": share, "share_avg": avg, "ret20": r * 100 if r is not None else None,
                     "rs": rs, "days": len(hist),
                     "hot": bool(rs > RS_HOT and share is not None and avg and share > avg * SHARE_HOT),
                     "expand": bool(share is not None and avg and share > avg)})
    df = pd.DataFrame(rows).sort_values("rs", ascending=False).reset_index(drop=True)
    df.attrs.update(date=day0, mkt_ret=mkt * 100 if mkt is not None else None)
    return df


def sector_bonus(sector: dict | None) -> int:
    """海選第二階段加分：所屬類股 RS > 105 且資金占有率高於近 20 日平均 → +5；沒有類股資料一律 0 分。"""
    if not sector:
        return 0
    rs, expand = sector.get("rs"), sector.get("expand")
    return SECTOR_BONUS if isinstance(rs, (int, float)) and rs > RS_HOT and expand else 0


def stage2_score(row: pd.Series, t: dict, strategy: str, sector: dict | None = None) -> int:
    """均線 50＋RSI 20＋量能 15＋策略 15（滿分 100），另加類股資金輪動加分 0／5（sector_bonus）。"""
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
    try:
        s += sector_bonus(sector)
    except Exception:  # noqa: BLE001  類股資料異常一律不加分，不中斷海選
        pass
    return int(s)


def ma_tags(close: float, t: dict) -> list[str]:
    tags = [f"{'站上' if close > t[k] else '跌破'} {n} 日均線" for k, n in (("ma5", 5), ("ma20", 20), ("ma60", 60))]
    if close > t["ma5"] > t["ma20"] > t["ma60"]:
        tags.append("均線多頭排列")
    return tags


def stage2(cands: pd.DataFrame, histories: dict[str, pd.DataFrame], strategy: str,
           n_primary: int = STAGE1_SIZE, top_n: int = TOP_N, sectors: dict[str, dict] | None = None) -> pd.DataFrame:
    """先精算前 n_primary 檔；有效不足 top_n 時依第一階段順位往下遞補，確保剛好 top_n 檔。"""
    rows = []
    for i, (_, r) in enumerate(cands.iterrows()):
        valid = len(rows)
        if i >= n_primary and valid >= top_n:
            break
        t = technicals(histories.get(r["symbol"], pd.DataFrame()))
        if t is None:
            continue
        sec = (sectors or {}).get(r["code"])
        s2 = stage2_score(r, t, strategy, sec)
        rows.append({**r.to_dict(), **t, "s2": s2, "sector_bonus": sector_bonus(sec), "score": round(0.3 * r["s1"] + 0.7 * s2, 1),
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


def fact_sheet(rank: int, r: pd.Series, news: list[dict], profile: dict | None = None,
               official: dict | None = None) -> dict:
    """profile：yfinance ticker.info 的 sector、industry、longBusinessSummary（中小型股常缺漏）。
    official：official_profile() 的官方資料（產業別、主要經營業務、資本額、營收年增率、毛利率）。"""
    profile, official = profile or {}, official or {}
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
        "官方產業別": official.get("產業別"),
        "主要經營業務": official.get("主要經營業務"),
        "公司全名": official.get("公司全名"),
        "實收資本額億元": official.get("實收資本額億元"),
        "成立日期": official.get("成立日期"),
        "營收資料年月": official.get("營收資料年月"),
        "月營收年增率%": official.get("月營收年增率%"),
        "累計營收年增率%": official.get("累計營收年增率%"),
        "毛利率%": official.get("毛利率%"),
        "官方板塊": profile.get("sector"),
        "細分產業": profile.get("industry"),
        "公司簡介": (profile.get("longBusinessSummary") or "")[:600] or None,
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
{{"stocks": [{{
  "code": "代號",
  "domain": "一句話：所屬產業領域、主要業務、與什麼趨勢或供應鏈相關【官方資料依據：…】、【公司簡介依據：…】或【新聞依據：媒體《標題》】",
  "horizon": {{"primary": "四類之一", "secondary": "四類之一或空字串", "basis": "判定理由【數據依據：…】"}},
  "points": ["潛力理由 1【數據依據：…】", "潛力理由 2【新聞依據：媒體《標題》】"],
  "risk": "一句風險提醒【數據依據：…】"
}}]}}
要求：
- stocks 必須剛好 {len(facts)} 筆、依排名排序，code 與事實包一致。
- domain：優先根據「官方產業別」「主要經營業務」（官方中文資料），其次「官方板塊」「細分產業」「公司簡介」
  （Yahoo 英文原文，請用繁體中文轉述）與新聞標題，綜合寫出具體的產業領域、產品與相關趨勢；
  財務比率缺漏不影響 domain 的判斷。只有上述資料「全部」缺漏時才寫「{DOMAIN_UNKNOWN}」，
  不得用常識補充未出現的產品、客戶或訂單。
- 「月營收年增率%」「累計營收年增率%」「毛利率%」為官方財報數據，可作為潛力理由或風險的【數據依據】；值為 null 代表官方未公布，不得自行估算。
- horizon.primary／secondary 只能是：「⚡ 短期動能股」「🌊 中期波段股」「🏛️ 長期價值/成長股」「🔥 話題題材股」。
  判定參考（以事實包數據為準）：
  · 🏛️ 長期價值/成長股：本益比 0～15 且殖利率 ≥ 4%，或均線多頭排列且本益比 ≤ 25、殖利率 ≥ 2%
  · 🌊 中期波段股：站上 20 與 60 日均線、RSI 50～70、近 20 日漲幅 5～30%
  · ⚡ 短期動能股：單日漲幅 ≥ 5%、量比 ≥ 2 或 RSI > 70
  · 🔥 話題題材股：本益比缺漏或 > 40（缺乏基本面支撐），主要靠爆量與新聞消息推動
  · 若單日漲幅 ≥ 7%、RSI > 70、近 20 日漲幅 > 25% 或量比 ≥ 3，代表短線過熱，primary 應優先標為「⚡ 短期動能股」，
    長期或中期屬性改放 secondary
- horizon.basis 必須引用事實包中的數字，例如「PE 8.3 且殖利率 8.66%」。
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
    missing = [ln for ln in lines if "依據" not in ln and NO_NEWS_SENTENCE not in ln and DOMAIN_UNKNOWN not in ln]
    if missing:
        issues.append(f"{len(missing)} 句理由未標註依據來源")
    return issues


def enforce_no_news(points: list[str], fact: dict) -> list[str]:
    """無新聞時強制第一點為固定聲明（AI 漏寫時由程式補上）。"""
    if fact["近7日新聞"]:
        return points
    rest = [p for p in points if NO_NEWS_SENTENCE not in p]
    return [NO_NEWS_SENTENCE + "。", *rest]
