"""台股新聞波動雷達 + AI 買賣點分析系統。"""

import html
import importlib
import json
import math
import os
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

import feedparser
import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
import yfinance as yf
from bs4 import BeautifulSoup
from plotly.subplots import make_subplots
from streamlit.runtime.scriptrunner import add_script_run_ctx, get_script_run_ctx

import backtest as bt
import cloud
import firsthand as fh
import market_scan as ms
import scenarios as mc

# Streamlit Cloud 熱更新時，app.py 會重跑但 sys.modules 可能仍是舊版 backtest（缺少新屬性 → AttributeError）；
# 版本不符就強制重新載入。
BT_API_VERSION = 2
if getattr(bt, "API_VERSION", None) != BT_API_VERSION:
    bt = importlib.reload(bt)


def _fresh_module(mod):
    """Streamlit Cloud 自動更新程式碼時只會重跑 app.py，已載入的本地模組可能還是舊版
    （例如新版 app.py 呼叫 mc.compact_paths，但記憶體中的舊 scenarios 沒有這個函式）。
    檔案修改時間與上次載入時不同（或尚未記錄）就重新載入。"""
    import importlib

    mtime = os.path.getmtime(mod.__file__)
    if getattr(mod, "_loaded_mtime", None) != mtime:
        mod = importlib.reload(mod)
        mod._loaded_mtime = mtime
    return mod


ms = _fresh_module(ms)
mc = _fresh_module(mc)
fh = _fresh_module(fh)  # 新增融資融券、月營收、集保等函式後，避免 Cloud 沿用舊版 firsthand 模組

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
# 4～6 位數字（ETF 可能帶一個英文字尾，如 00631L），上市 .TW／上櫃 .TWO
SYMBOL_RE = re.compile(r"^\d{4,6}[A-Z]?\.(TW|TWO)$")

PERIODS = {"3mo": "近 3 個月", "6mo": "近 6 個月", "1y": "近 1 年"}

GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-2.5-pro"]

# 功能導航：四個主入口＋使用手冊，以及個股深度分析工作區的子分頁
PAGE_SCAN = "🔍 全市場潛力股雷達"
PAGE_BUDGET = "💰 預算智慧選股配置"
PAGE_BOARD = "⭐ 自選股總覽看板"
PAGE_STOCK = "📈 個股深度分析"
PAGE_MANUAL = "📖 系統使用手冊"
PAGE_HOME = "🏠 投資戰情室首頁"
LEGACY_PAGES = {"🏠 個人投資戰情室首頁": PAGE_HOME, "🔍 全市場 Top 10 潛力股雷達": PAGE_SCAN,
                "💰 預算智慧選股與配置": PAGE_BUDGET, "⭐ 我的自選股總覽看板": PAGE_BOARD,
                "📈 個股深度分析工作區": PAGE_STOCK}
PAGES = [PAGE_HOME, PAGE_SCAN, PAGE_BUDGET, PAGE_BOARD, PAGE_STOCK, PAGE_MANUAL]
PAGE_PARAM = {PAGE_HOME: "home", PAGE_SCAN: "scan", PAGE_BUDGET: "plan", PAGE_BOARD: "board", PAGE_STOCK: "stock",
              PAGE_MANUAL: "manual"}
DEFAULT_BUDGET = 10_000
STOCK_TABS = ["📊 K 線圖與 AI 買賣點", "🔭 產業願景與未來性", "🎲 未來走勢千次模擬與劇本", "🔗 供應鏈全景與新訂單情報",
              "⏳ 歷史策略回測驗證"]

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

# 🗣️ 閱讀風格模式：預設白話好懂版；網址參數 lang=plain|pro 記憶選擇
LANG_MODES = {"plain": "🌱 白話好懂", "pro": "📊 專業術語"}
LANG_DEFAULT = "plain"
AI_TONE = {
    "plain": "\n\n【語氣】請用跟 25 歲年輕上班族朋友聊天的白話口吻解說，避免艱澀術語"
             "（非用不可時，用括號補一句白話解釋），開頭先給一句話白話結論。",
    "pro": "\n\n【語氣】請採用資深台股投研顧問的專業報告語氣，精準使用技術面、籌碼面與估值專業指標分析。",
}


def init_lang_mode() -> None:
    """第一次載入時由網址參數 lang 還原閱讀風格；無效值改用預設（白話版）。"""
    if "lang_mode" not in st.session_state:
        q = st.query_params.get("lang", LANG_DEFAULT)
        st.session_state.lang_mode = q if q in LANG_MODES else LANG_DEFAULT


def lang_mode() -> str:
    m = st.session_state.get("lang_mode", LANG_DEFAULT)
    return m if m in LANG_MODES else LANG_DEFAULT


def t_label(plain_text: str, pro_text: str) -> str:
    """雙語對照：白話好懂版回傳 plain_text，專業術語版回傳 pro_text（純字串切換，不影響任何計算）。"""
    return pro_text if lang_mode() == "pro" else plain_text


SYSTEM_PROMPT = (
    "你是一位嚴謹的台股研究分析師。短線判斷只根據使用者提供的新聞標題、事件日期與技術指標；"
    "產業長線評估可運用你對產業結構與供應鏈的一般知識，但要標明屬於一般性產業認知，"
    "不得捏造具體數字、財測或新聞內容；資訊不足時請直接說明。全程使用繁體中文，以條列式輸出，"
    "並在結尾提醒內容僅供研究參考，不構成投資建議。"
)

st.set_page_config(page_title="台股新聞波動雷達 + AI 買賣點分析", page_icon="📡", layout="wide")

# 視覺系統：同一套卡片／圓角／字級／等寬數字；只用中性半透明色，淺色與深色主題都適用。純靜態字串，不插入任何使用者輸入。
THEME_CSS = """<style>
:root{
  --tw-ease:cubic-bezier(0.22,1,0.36,1);
  --tw-up:#FF4D4F;--tw-down:#00C853;--tw-gold:#F5B700;
  --tw-up-text:#e5383b;--tw-down-text:#0b8a43;--tw-gold-text:#b07d00;
  --tw-line:rgba(128,128,128,.18);--tw-line-hover:rgba(128,128,128,.36);
  --tw-surface:rgba(128,128,128,.05);--tw-surface-hover:rgba(128,128,128,.08);
  --tw-pill:#ffffff;--tw-track:rgba(128,128,128,.10);
  --tw-radius:12px;--tw-radius-sm:10px;
  --tw-num:'JetBrains Mono','Noto Sans TC',ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  --tw-shadow:inset 0 1px 0 rgba(255,255,255,.05),0 1px 1px rgba(0,0,0,.05),0 2px 6px -2px rgba(0,0,0,.10),
    0 12px 24px -18px rgba(0,0,0,.30);
  --tw-shadow-hover:inset 0 1px 0 rgba(255,255,255,.09),0 2px 4px rgba(0,0,0,.06),0 16px 32px -16px rgba(0,0,0,.34);
  --tw-hairline:linear-gradient(180deg,rgba(255,255,255,.16),rgba(255,255,255,.03) 45%,rgba(255,255,255,.07))}
@media (prefers-color-scheme:dark){:root{
  --tw-up-text:#FF4D4F;--tw-down-text:#00C853;--tw-gold-text:#F5B700;--tw-pill:rgba(255,255,255,.12)}}

/* ── 字級與等寬數字 ── */
[data-testid="stMain"] h1{font-weight:800;letter-spacing:-.025em;font-size:2.15rem;line-height:1.2}
[data-testid="stMain"] h2,[data-testid="stMain"] h3{letter-spacing:-.015em}
[data-testid="stMetricValue"],[data-testid="stMetricDelta"],.tw-num,.tw-kpi-value,.tw-big,.tw-mid,.tw-chip{
  font-family:var(--tw-num);font-variant-numeric:tabular-nums;font-feature-settings:"tnum" 1}
[data-testid="stMetricLabel"] p{font-size:.78rem;opacity:.6;letter-spacing:.03em}
[data-testid="stMetricValue"]{font-weight:700;letter-spacing:-.025em}
/* st.metric 數值依欄寬自動縮放並取消「…」截斷（窄欄的 4 欄 KPI 也能完整顯示價格） */
[data-testid="stMetric"]{container-type:inline-size}
[data-testid="stMetricValue"]{font-size:clamp(1rem,13.5cqi,2.25rem)!important}
[data-testid="stMetricValue"],[data-testid="stMetricValue"] *{text-overflow:clip!important;overflow:visible!important}
.tw-up{color:var(--tw-up-text)}.tw-down{color:var(--tw-down-text)}.tw-flat{color:inherit;opacity:.85}

/* ── 區塊卡片（Streamlit 容器） ── */
[class*="st-key-tw_card"]{border:1px solid var(--tw-line);background-color:var(--tw-surface);box-shadow:var(--tw-shadow);
  border-radius:var(--tw-radius);padding:1.25rem 1.35rem 1.1rem;
  transition:border-color 160ms var(--tw-ease),box-shadow 160ms var(--tw-ease)}
[class*="st-key-tw_card"]:not([class*="st-key-tw_card_news"]) [data-testid="stColumn"]+[data-testid="stColumn"]{
  border-left:1px solid var(--tw-line);padding-left:1.15rem}
[class*="st-key-tw_card"] [data-testid="stDataFrame"]{border-radius:var(--tw-radius-sm);overflow:hidden}
.tw-card-title{font-size:1.08rem;font-weight:700;letter-spacing:.005em;margin:0 0 .55rem}
.tw-section{font-size:1.08rem;font-weight:700;margin:1.1rem 0 .55rem}

/* ── Bento Grid 便當盒看板 ── */
.tw-bento{display:grid;gap:12px;margin:.35rem 0 1.05rem}
.tw-bento.c4{grid-template-columns:repeat(4,minmax(0,1fr))}
.tw-bento.c5{grid-template-columns:repeat(5,minmax(0,1fr))}
.tw-tile{position:relative;overflow:hidden;min-width:0;border:1px solid var(--tw-line);border-radius:var(--tw-radius);
  background-color:var(--tw-surface);box-shadow:var(--tw-shadow);padding:1rem 1.1rem .9rem;
  transition:transform 160ms var(--tw-ease),border-color 160ms var(--tw-ease),box-shadow 160ms var(--tw-ease),
    background-color 160ms var(--tw-ease)}
.tw-tile.span2{grid-column:span 2}.tw-tile.row2{grid-row:span 2}
.tw-tile.hero{display:flex;flex-direction:column;justify-content:space-between;gap:.5rem}
.tw-tile[data-tone]::before{content:"";position:absolute;inset:0 0 auto 0;height:2px;
  background:linear-gradient(90deg,transparent,var(--tw-bar) 18%,var(--tw-bar) 82%,transparent);
  box-shadow:0 0 12px 0 var(--tw-bar);opacity:.95}
.tw-tile[data-tone="bull"]{--tw-bar:var(--tw-up)}
.tw-tile[data-tone="bear"]{--tw-bar:var(--tw-down)}
.tw-tile[data-tone="flat"]{--tw-bar:var(--tw-gold)}
.tw-tile-head{display:flex;align-items:center;justify-content:space-between;gap:.5rem;font-size:.8rem;font-weight:600;
  opacity:.72;letter-spacing:.02em;margin-bottom:.5rem}
.tw-tone{font-size:.7rem;font-weight:700;letter-spacing:.06em;padding:.1rem .5rem;border-radius:999px}
.tw-tone.bull{color:var(--tw-up-text);background:color-mix(in srgb,var(--tw-up) 12%,transparent)}
.tw-tone.bear{color:var(--tw-down-text);background:color-mix(in srgb,var(--tw-down) 12%,transparent)}
.tw-tone.flat{color:var(--tw-gold-text);background:color-mix(in srgb,var(--tw-gold) 14%,transparent)}
.tw-label{font-size:.76rem;opacity:.56;letter-spacing:.03em}
/* 關鍵數字依卡片寬度自動縮放（容器查詢單位 cqi），一律單行，不會把金額拆成兩行 */
.tw-tile{container-type:inline-size}
.tw-big{font-size:clamp(1.5rem,12cqi,2.75rem);font-weight:750;line-height:1.05;letter-spacing:-.04em;white-space:nowrap}
.tw-mid{font-size:clamp(.95rem,16cqi,1.6rem);font-weight:720;line-height:1.15;letter-spacing:-.03em;white-space:nowrap}
.tw-kv{display:flex;align-items:baseline;justify-content:space-between;gap:.6rem;font-size:.86rem;
  padding:.34rem 0;border-top:1px dashed var(--tw-line)}
.tw-kv:first-of-type{border-top:0}
.tw-kv>span:first-child{opacity:.72;white-space:nowrap;flex-shrink:0}
.tw-kv b{font-weight:650}
.tw-kv small{display:block;text-align:right;font-size:.72rem;opacity:.6;font-weight:400}
.tw-foot{font-size:.72rem;opacity:.55;margin-top:.5rem;line-height:1.4}
.tw-note{font-size:.74rem;opacity:.7;margin-top:.25rem;line-height:1.4}
.tw-empty{font-size:1.4rem;font-weight:700;opacity:.4;padding:.4rem 0}

/* ── 漲跌膠囊與燈號徽章（微光） ── */
.tw-chip{display:inline-flex;align-items:center;gap:.5rem;font-size:1rem;font-weight:700;padding:.32rem .8rem;
  border-radius:999px;width:fit-content;transition:box-shadow 160ms var(--tw-ease)}
.tw-chip.tw-up{background:color-mix(in srgb,var(--tw-up) 12%,transparent);
  box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--tw-up) 38%,transparent),0 0 18px -6px var(--tw-up)}
.tw-chip.tw-down{background:color-mix(in srgb,var(--tw-down) 12%,transparent);
  box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--tw-down) 38%,transparent),0 0 18px -6px var(--tw-down)}
.tw-chip.tw-flat{background:var(--tw-track);box-shadow:inset 0 0 0 1px var(--tw-line)}
.tw-badge{display:inline-block;font-size:.74rem;font-weight:700;padding:.18rem .55rem;border-radius:999px;margin-top:.45rem}
.tw-badge.bull{color:var(--tw-up-text);background:color-mix(in srgb,var(--tw-up) 13%,transparent);
  box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--tw-up) 35%,transparent)}
.tw-badge.bear{color:var(--tw-down-text);background:color-mix(in srgb,var(--tw-down) 13%,transparent);
  box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--tw-down) 35%,transparent)}
span.stMarkdownBadge{transition:box-shadow 160ms var(--tw-ease),filter 160ms var(--tw-ease)}

/* ── 舊版 KPI 元件（其他頁面沿用） ── */
.tw-kpi-label{font-size:.78rem;opacity:.58;letter-spacing:.03em;margin-bottom:.25rem}
.tw-kpi-value{font-size:1.7rem;font-weight:720;line-height:1.15;letter-spacing:-.025em}
.tw-kpi-value.lg{font-size:2.4rem;font-weight:750;letter-spacing:-.035em}
.tw-kpi-sub{font-size:.8rem;opacity:.62;margin-top:.3rem}
.tw-sub{font-size:.8rem;opacity:.6}

/* ── 國際風向球小卡 ── */
.tw-mini{position:relative;overflow:hidden;border:1px solid var(--tw-line);background-color:var(--tw-surface);
  box-shadow:var(--tw-shadow);border-radius:var(--tw-radius-sm);padding:.62rem .8rem .55rem;line-height:1.4;
  transition:transform 160ms var(--tw-ease),border-color 160ms var(--tw-ease),box-shadow 160ms var(--tw-ease)}
.tw-mini[data-tone]::before{content:"";position:absolute;inset:0 0 auto 0;height:2px;
  background:linear-gradient(90deg,transparent,var(--tw-bar) 18%,var(--tw-bar) 82%,transparent);
  box-shadow:0 0 10px 0 var(--tw-bar)}
.tw-mini[data-tone="bull"]{--tw-bar:var(--tw-up)}.tw-mini[data-tone="bear"]{--tw-bar:var(--tw-down)}
.tw-mini[data-tone="flat"]{--tw-bar:var(--tw-gold)}
.tw-mini .n{font-size:.74rem;opacity:.68}.tw-mini .v{font-size:.98rem;font-weight:700}.tw-mini .w{font-size:.74rem;font-weight:600}
.st-key-tw_globalbar [data-testid="stMarkdownContainer"]{margin-bottom:0}

/* ── 分頁：膠囊分段控制器（選中底色卡片以 180ms 滑動） ── */
[data-testid="stTabs"] [role="tablist"]{gap:4px;padding:4px;width:fit-content;max-width:100%;background:var(--tw-track);
  border:1px solid var(--tw-line);border-radius:999px;margin-bottom:.9rem}
[data-testid="stTabs"] [role="tablist"]::after{display:none}
[data-testid="stTab"]{padding:0 1.05rem;border-radius:999px;height:2.35rem;transition:color 160ms var(--tw-ease),
  background-color 160ms var(--tw-ease)}
[data-testid="stTab"] .react-aria-SelectionIndicator{top:0;bottom:0;height:auto;border-radius:999px;z-index:0;
  transition:translate 160ms var(--tw-ease),background-color 160ms var(--tw-ease)}
[data-testid="stTab"][data-selected] .react-aria-SelectionIndicator{background-color:var(--tw-pill)!important;
  box-shadow:0 1px 2px rgba(0,0,0,.08),0 4px 12px -6px rgba(0,0,0,.25),inset 0 0 0 1px var(--tw-line)}
[data-testid="stTab"]>:not(.react-aria-SelectionIndicator){position:relative;z-index:1}
[data-testid="stTab"][data-selected] p{font-weight:700}

/* ── 按鈕：懸浮微光邊框＋按壓微縮 ── */
.stButton button,.stFormSubmitButton button{border-radius:var(--tw-radius-sm);font-weight:600;
  transition:transform 160ms var(--tw-ease),box-shadow 160ms var(--tw-ease),border-color 160ms var(--tw-ease),
    background-color 160ms var(--tw-ease)}
.stButton button:active,.stFormSubmitButton button:active{transform:scale(.985)}

/* ── 側邊欄：獨立層次＋自選股卡片列表 ── */
[data-testid="stSidebar"]{border-right:1px solid var(--tw-line);
  background-image:linear-gradient(180deg,rgba(128,128,128,.07),rgba(128,128,128,.02) 40%);
  box-shadow:inset -1px 0 0 rgba(255,255,255,.03),10px 0 30px -24px rgba(0,0,0,.45)}
[data-testid="stSidebar"] h2{font-size:.98rem;font-weight:750;letter-spacing:.03em}
[data-testid="stSidebar"] hr{margin:1.05rem 0;border-color:var(--tw-line)}
[class*="st-key-tw_wl_"]{border:1px solid var(--tw-line);border-radius:12px;background-color:var(--tw-surface);
  padding:.45rem .55rem .45rem .7rem;box-shadow:var(--tw-shadow);gap:.25rem;
  transition:transform 160ms var(--tw-ease),border-color 160ms var(--tw-ease),box-shadow 160ms var(--tw-ease)}
[class*="st-key-tw_wl_on_"]{border-color:color-mix(in srgb,var(--tw-gold) 55%,transparent);
  box-shadow:inset 3px 0 0 var(--tw-gold),var(--tw-shadow)}
.tw-wl{display:flex;align-items:baseline;gap:6px;padding:1px 0}
.tw-wl-mark{flex:none;font-style:normal;font-size:.7rem;line-height:1.35;white-space:nowrap}
.tw-wl-txt{display:flex;flex-direction:column;min-width:0}
.tw-wl b{display:block;font-size:.84rem;line-height:1.35}
.tw-wl span{display:block;margin-top:2px;font-size:.72rem;line-height:1.35;opacity:.6;font-family:var(--tw-num)}
/* 自選股卡片：上下 8px 呼吸空間，代號不貼底框；名稱與按鈕整列垂直置中 */
[class*="st-key-tw_wl_"]{padding-top:8px!important;padding-bottom:8px!important}
[class*="st-key-tw_wl_"] [data-testid="stHorizontalBlock"]{align-items:center!important}
[class*="st-key-tw_wl_"] [data-testid="stColumn"]{align-self:center}
[class*="st-key-tw_wl_"] [data-testid="stMarkdownContainer"],[class*="st-key-tw_wl_"] [data-testid="stMarkdownContainer"] p{
  margin:0!important}

/* ── 側邊欄：維持 Streamlit 預設寬度（不加寬、不壓縮主畫面），只收斂左右留白並依比例微縮字級、完整換行 ── */
[data-testid="stSidebarHeader"],[data-testid="stSidebarUserContent"]{padding-left:.55rem!important;padding-right:.55rem!important}
/* 導覽選項、按鈕、折疊面板標題與底部切換：一律單行（文案已精簡到預設寬度放得下），不換行、不出現「…」 */
[data-testid="stSidebar"] :is([data-testid="stRadioOption"] p,.stButton button p,.stFormSubmitButton button p,
  [data-testid="stExpander"] summary p){font-size:.78rem!important;line-height:1.3;letter-spacing:-.01em;
  white-space:nowrap!important;text-overflow:clip!important;overflow:visible}
[data-testid="stSidebar"] :is(.stButton button,.stFormSubmitButton button,[data-testid="stExpander"] summary){padding:6px 8px}
[data-testid="stSidebar"] [data-testid="stWidgetLabel"] p{font-size:.78rem!important;letter-spacing:-.01em}
/* 導覽選單恢復 0.90rem 大方字級並撐滿整列（選擇器權重高於上方單行規則） */
[data-testid="stSidebar"] .st-key-tw_nav [data-testid="stRadioOption"] p{font-size:.9rem!important;letter-spacing:0}
/* 側邊欄按鈕：穿透 button > div > p 每一層，拔除內層的 ellipsis 裁切與多餘左右內距 */
[data-testid="stSidebar"] button,[data-testid="stSidebar"] button div,[data-testid="stSidebar"] button p{
  padding-left:2px!important;padding-right:2px!important;min-width:0!important;text-overflow:clip!important;
  overflow:visible!important;white-space:nowrap!important}
/* 自選股列的「分析／刪除」小按鈕 */
[data-testid="stSidebar"] [class*="st-key-tw_wl_"] .stButton button{min-height:28px!important;width:100%;
  padding-top:2px!important;padding-bottom:2px!important}
[data-testid="stSidebar"] [class*="st-key-tw_wl_"] .stButton button p{font-size:.78rem!important;letter-spacing:0}
[data-testid="stSidebar"] [class*="st-key-tw_wl_"] [data-testid="stColumn"]{min-width:0!important}

/* ── 側邊欄功能導覽：隱藏單選圈圈，改為緊湊導覽列（只作用於 .st-key-tw_nav） ── */
.tw-brand{display:flex;flex-direction:column;gap:3px;padding:.1rem .2rem .8rem;margin-bottom:.7rem;
  border-bottom:1px solid var(--tw-line)}
.tw-brand b{font-size:1.02rem;font-weight:700;letter-spacing:.01em;line-height:1.3;color:var(--text-primary,inherit)}
.tw-brand span{font-size:.62rem;font-weight:600;letter-spacing:.22em;line-height:1.2;
  color:var(--text-secondary,inherit);opacity:.85;font-family:var(--tw-num)}
/* 導覽膠囊撐滿側邊欄寬度，與下方輸入框、按鈕左右切齊 */
.st-key-tw_nav,.st-key-tw_nav [data-testid="stElementContainer"],.st-key-tw_nav [data-testid="stRadio"],
.st-key-tw_nav [role="radiogroup"],.st-key-tw_nav label{width:100%!important;max-width:100%!important;box-sizing:border-box!important}
.tw-nav-label{font-size:.75rem;font-weight:600;letter-spacing:.14em;opacity:.55;margin:.15rem 0 .4rem .2rem}
.st-key-tw_nav [data-testid="stRadioGroup"]{gap:4px;min-height:0;align-items:stretch}
.st-key-tw_nav [data-testid="stRadioGroup"]>*{width:100%}
.st-key-tw_nav [data-testid="stRadioOption"]{position:relative;width:100%;box-sizing:border-box;padding:9px 12px;
  border-radius:8px;border:1px solid transparent;opacity:.72;
  transition:background-color 150ms var(--tw-ease),border-color 150ms var(--tw-ease),opacity 150ms var(--tw-ease),
    box-shadow 150ms var(--tw-ease)}
.st-key-tw_nav [data-testid="stRadioOption"]>div>div:first-child:not([data-testid]),
.st-key-tw_nav [data-testid="stRadioOption"] div:has(+[data-testid="stMarkdownContainer"]){display:none!important}
.st-key-tw_nav [data-testid="stRadioOption"]>div{gap:0}
.st-key-tw_nav [data-testid="stRadioOption"] p{margin:0}
.st-key-tw_nav [data-testid="stRadioOption"][data-selected],
.st-key-tw_nav [data-testid="stRadioOption"]:has(input:checked){opacity:1;background-color:rgba(128,128,128,.12);
  border-color:var(--tw-line);box-shadow:inset 0 1px 0 rgba(255,255,255,.06),0 1px 2px rgba(0,0,0,.05)}
.st-key-tw_nav [data-testid="stRadioOption"][data-selected] p,
.st-key-tw_nav [data-testid="stRadioOption"]:has(input:checked) p{font-weight:700}
.st-key-tw_nav [data-testid="stRadioOption"][data-selected]::before,
.st-key-tw_nav [data-testid="stRadioOption"]:has(input:checked)::before{content:"";position:absolute;left:-1px;top:7px;bottom:7px;
  width:3px;border-radius:3px;background:var(--tw-gold);box-shadow:0 0 10px var(--tw-gold)}

/* ── hover 只在有滑鼠的裝置啟用 ── */
@media (hover:hover) and (pointer:fine){
  .tw-tile:hover,.tw-mini:hover,[class*="st-key-tw_wl_"]:hover{transform:translateY(-2px);
    border-color:var(--tw-line-hover);box-shadow:var(--tw-shadow-hover)}
  .tw-tile:hover{background-color:var(--tw-surface-hover)}
  [class*="st-key-tw_card"]:hover{border-color:var(--tw-line-hover)}
  .tw-tile:hover .tw-chip.tw-up{box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--tw-up) 55%,transparent),0 0 22px -4px var(--tw-up)}
  .tw-tile:hover .tw-chip.tw-down{box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--tw-down) 55%,transparent),0 0 22px -4px var(--tw-down)}
  span.stMarkdownBadge:hover{box-shadow:0 0 0 1px color-mix(in srgb,currentColor 35%,transparent);filter:saturate(1.15)}
  [data-testid="stTab"]:not([data-selected]):hover{background-color:rgba(128,128,128,.08)}
  .st-key-tw_nav [data-testid="stRadioOption"]:not([data-selected]):hover{background-color:rgba(128,128,128,.08);opacity:1}
  .stButton button:hover,.stFormSubmitButton button:hover{
    box-shadow:0 0 0 3px color-mix(in srgb,currentColor 9%,transparent),0 6px 16px -8px rgba(0,0,0,.28)}}

/* ── 多空趨勢評分儀表板：在卡片內水平＋垂直置中 ── */
.st-key-tw_gauge{display:flex;align-items:center;justify-content:center}
.st-key-tw_gauge [data-testid="stPlotlyChart"]{width:100%;display:flex;align-items:center;justify-content:center;
  border:0!important;background:transparent!important;box-shadow:none!important}
.st-key-tw_gauge [data-testid="stPlotlyChart"]::after{display:none}  /* 不加卡片框，與右側評分依據融為一體 */

/* ── 持倉記帳分段按鈕（買入綠／賣出紅／校準金）與同色送出鈕：零光暈霧面純色，顏色固定不隨主題 ── */
[class*="st-key-seg_"] button{min-height:32px;font-weight:600;white-space:nowrap;
  transition:background-color 160ms var(--tw-ease),border-color 160ms var(--tw-ease),transform 160ms var(--tw-ease)}
:is([class*="st-key-seg_"],[class*="_submit_buy"],[class*="_submit_sell"],[class*="_submit_cal"]) button{box-shadow:none!important}
[class*="st-key-seg_"] button[data-testid="stBaseButton-secondary"]{background-color:var(--bg-card,transparent)!important;
  border:1px solid var(--tw-line)!important;color:var(--text-primary,inherit)!important}
[class*="st-key-seg_"] button[data-testid="stBaseButton-secondary"]:hover{border-color:var(--tw-line-hover,var(--tw-line))!important}
[class*="st-key-seg_"] button[data-testid="stBaseButton-secondary"] :is(p,div){color:var(--text-primary,inherit)!important}
[class*="st-key-seg_"] button[data-testid="stBaseButton-primary"],[class*="_submit_buy"] button,[class*="_submit_sell"] button,
[class*="_submit_cal"] button{background-color:var(--seg)!important;border:1px solid var(--seg-b,var(--seg))!important;
  color:var(--seg-fg,#FFFFFF)!important;font-weight:700}
:is([class*="st-key-seg_"] button[data-testid="stBaseButton-primary"],[class*="_submit_buy"] button,[class*="_submit_sell"] button,[class*="_submit_cal"] button):hover{
  background-color:var(--seg-h)!important;border-color:var(--seg-b,var(--seg-h))!important;
  box-shadow:none!important}  /* 蓋過全站主要按鈕的 hover 光暈 */
:is([class*="st-key-seg_"] button[data-testid="stBaseButton-primary"],[class*="_submit_buy"] button,[class*="_submit_sell"] button,[class*="_submit_cal"] button) :is(p,div){
  color:var(--seg-fg,#FFFFFF)!important}
[class*="st-key-seg_buy"],[class*="_submit_buy"]{--seg:#1E7E48;--seg-h:#18663A}
[class*="st-key-seg_sell"],[class*="_submit_sell"]{--seg:#B83232;--seg-h:#9B2828}
/* 校準＝與「🚀 啟動 AI 三輪多空辯論」等主要按鈕同底色（主題強調色，預設 #F59E0B），文字與買入／賣出一樣純白粗體 */
[class*="st-key-seg_cal"],[class*="_submit_cal"]{--seg:var(--accent-color);
  --seg-h:color-mix(in srgb,var(--accent-color) 78%,#fff)}

/* ── 新聞／重訊：來源膠囊、日期小字、標題自然換行 ── */
.tw-src{display:inline-block;font-size:.72rem;font-weight:600;line-height:1.5;padding:0 .5rem;margin-right:.45rem;
  border-radius:999px;white-space:nowrap;vertical-align:1px;color:var(--text-secondary,inherit);
  background:color-mix(in srgb,var(--text-primary,#888) 8%,transparent);
  box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--text-primary,#888) 14%,transparent)}
.tw-src.official{color:var(--accent-color,inherit);box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--accent-color,#888) 40%,transparent)}
.tw-news-meta{font-size:13px;color:var(--text-secondary,inherit);opacity:.85;white-space:nowrap}
[data-testid="stMain"] [data-testid="stMarkdownContainer"] :is(p,li,a){white-space:normal;overflow-wrap:anywhere;
  word-break:break-word}
[data-testid="stMain"] [data-testid="stMarkdownContainer"] li{line-height:1.5}

/* ── 主題化 HTML 表格（取代 canvas 表格，跟著配色變數） ── */
/* 現代無框線表格：移除外框與所有垂直格線，只留柔和水平分隔線（也套用到 Markdown 表格，例如使用手冊） */
.tw-table{width:100%;border-collapse:collapse;border-spacing:0;font-size:.86rem;border:0!important;
  background:transparent;margin:.25rem 0 .75rem}
.tw-table-wrap{overflow-x:auto;margin:.25rem 0 .75rem}
.tw-table-wrap .tw-table{margin:0}
.tw-table th{text-align:left;font-weight:600;font-size:.76rem;letter-spacing:.03em;padding:10px 12px;white-space:nowrap;
  color:var(--text-secondary,inherit);background:transparent;border-bottom:1px solid var(--tw-head-line,rgba(128,128,128,.28))}
.tw-table td{padding:10px 12px;border-bottom:1px solid var(--tw-row-line,rgba(128,128,128,.12));
  color:var(--text-primary,inherit);line-height:1.4}
.tw-table :is(th,td),[data-testid="stMarkdownContainer"] table :is(th,td){border-left:none!important;border-right:none!important;
  border-top:none!important}
[data-testid="stMarkdownContainer"] table{border:0!important;border-collapse:collapse}
[data-testid="stMarkdownContainer"] table th{border-bottom:1px solid var(--tw-head-line,rgba(128,128,128,.28))!important;
  background:transparent!important}
[data-testid="stMarkdownContainer"] table td{border-bottom:1px solid var(--tw-row-line,rgba(128,128,128,.12))!important}
.tw-table tr:last-child td{border-bottom:0}
/* 全站資料表格：表頭與數值同向置中（長段文字欄 .l 例外靠左）；捲動時表頭固定 */
.tw-table :is(th,td){text-align:center!important;vertical-align:middle!important}
.tw-table :is(th,td).l{text-align:left!important}
.tw-table-wrap[style*="max-height"] th{position:sticky;top:0;z-index:1;background:var(--bg-card,var(--tw-surface))}
.tw-table .r{text-align:right;font-family:var(--tw-num);font-variant-numeric:tabular-nums;font-weight:650;white-space:nowrap}
@media (hover:hover) and (pointer:fine){.tw-table tbody tr{transition:background-color 160ms var(--tw-ease)}
  .tw-table tbody tr:hover{background:color-mix(in srgb,var(--text-primary,#888) 4%,transparent)}}

/* ── 精品拋光：1px 漸層微光邊框（Hairline）、立體分段分頁、圖表容器融合、按壓回饋 ── */
[class*="st-key-tw_card"]{position:relative}
.tw-tile::after,.tw-mini::after,[class*="st-key-tw_card"]::after,[data-testid="stPlotlyChart"]::after{content:"";
  position:absolute;inset:0;border-radius:inherit;padding:1px;pointer-events:none;background:var(--tw-hairline);
  -webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);-webkit-mask-composite:xor;
  mask:linear-gradient(#000 0 0) content-box exclude,linear-gradient(#000 0 0)}
.tw-tile[data-tone="bull"]{background-image:linear-gradient(180deg,color-mix(in srgb,var(--tw-up) 7%,transparent),transparent 46%)}
.tw-tile[data-tone="bear"]{background-image:linear-gradient(180deg,color-mix(in srgb,var(--tw-down) 7%,transparent),transparent 46%)}
.tw-tile.hero .tw-big{text-shadow:0 0 28px color-mix(in srgb,currentColor 22%,transparent)}
[data-testid="stPlotlyChart"]{position:relative;border:1px solid var(--tw-line);border-radius:var(--tw-radius);
  background-color:var(--bg-card,var(--tw-surface));box-shadow:var(--tw-shadow);padding:.45rem .35rem .25rem;overflow:hidden}
[data-testid="stTabs"] [role="tablist"]{box-shadow:inset 0 1px 2px rgba(0,0,0,.22),inset 0 0 0 1px var(--tw-line)}
[data-testid="stTab"]:not([data-selected]) p{opacity:.72;transition:opacity 160ms var(--tw-ease)}
[data-testid="stTab"][data-selected] .react-aria-SelectionIndicator{
  background-image:linear-gradient(180deg,rgba(255,255,255,.14),rgba(255,255,255,0) 62%)}
[data-testid="stTab"],.st-key-tw_nav [data-testid="stRadioOption"]{transition:transform 160ms var(--tw-ease),
  color 160ms var(--tw-ease),background-color 160ms var(--tw-ease),border-color 160ms var(--tw-ease),opacity 160ms var(--tw-ease)}
[data-testid="stTab"]:active,.st-key-tw_nav [data-testid="stRadioOption"]:active{transform:scale(.985)}
@media (hover:hover) and (pointer:fine){
  [data-testid="stTab"]:not([data-selected]):hover p{opacity:1}
  [data-testid="stPlotlyChart"]:hover{border-color:var(--tw-line-hover)}
  [class*="st-key-tw_card"]:hover{box-shadow:var(--tw-shadow-hover)}}

/* ── 平板／手機 ── */
@media (max-width:900px){
  .tw-bento.c4,.tw-bento.c5{grid-template-columns:repeat(2,minmax(0,1fr))}
  .tw-tile.row2{grid-row:auto}}
@media (max-width:640px){
  [data-testid="stMain"] h1{font-size:1.65rem;line-height:1.25}
  .tw-big{font-size:2.3rem}
  .tw-bento.radar{grid-template-columns:minmax(0,1fr)}
  .st-key-tw_globalbar [data-testid="stHorizontalBlock"]{flex-wrap:wrap;gap:.5rem}
  .st-key-tw_globalbar [data-testid="stColumn"]{flex:1 1 calc(50% - .25rem)!important;min-width:calc(50% - .25rem)!important;
    width:calc(50% - .25rem)!important}
  [class*="st-key-tw_card"]{padding:1.05rem 1.05rem .95rem}
  [class*="st-key-tw_card"] [data-testid="stColumn"]+[data-testid="stColumn"]{border-left:0;padding-left:0;
    border-top:1px solid var(--tw-line);padding-top:.65rem}
  [data-testid="stTabs"] [role="tablist"]{border-radius:16px}}

/* ── 減少動態效果：保留顏色／陰影過渡，移除位移與縮放 ── */
@media (prefers-reduced-motion:reduce){
  .tw-tile,.tw-mini,[class*="st-key-tw_wl_"],.stButton button,.stFormSubmitButton button{
    transition:border-color 160ms var(--tw-ease),box-shadow 160ms var(--tw-ease),background-color 160ms var(--tw-ease)}
  .tw-tile:hover,.tw-mini:hover,[class*="st-key-tw_wl_"]:hover,.stButton button:active,.stFormSubmitButton button:active,
  [data-testid="stTab"]:active,.st-key-tw_nav [data-testid="stRadioOption"]:active{
    transform:none}
  [data-testid="stTab"] .react-aria-SelectionIndicator{transition:background-color 160ms var(--tw-ease)}}
</style>"""
st.markdown(THEME_CSS, unsafe_allow_html=True)


# =====================================================================
# 資料取得
# =====================================================================
@st.cache_data(ttl=900, max_entries=1, show_spinner=False)
def official_daily() -> dict[str, dict]:
    """證交所＋櫃買中心最新交易日官方開高低收（全市場各 1 次請求，15 分鐘快取）；失敗回傳空 dict，改用 Yahoo。"""
    try:
        return fh.fetch_official_daily()[0]
    except Exception:  # noqa: BLE001
        return {}


def with_official(df: pd.DataFrame, symbol: str, end: pd.Timestamp | None = None) -> pd.DataFrame:
    """日 K 以證交所／櫃買官方盤後為主：最新交易日用官方數字覆蓋或補上，再剔除仍有空值的列。"""
    df = fh.overlay_official(df, official_daily().get(symbol), end)
    # 開盤前／盤中 Yahoo 可能先給空白列（價格為 NaN），官方也沒有的就剔除，避免收盤價與損益變成 NaN
    return df.dropna(subset=[c for c in ("Open", "High", "Low", "Close") if c in df.columns])


@st.cache_data(ttl=600, max_entries=20, show_spinner=False)
def _load_full_history(symbol: str) -> pd.DataFrame:
    """近 2 年日 K＋指標。快取只存一份完整資料（不分圖表區間），並丟掉用不到的欄位。"""
    df = yf.Ticker(symbol).history(period="2y", auto_adjust=False)
    if df.empty:
        return df
    df = df[["Open", "High", "Low", "Close", "Volume"]].copy()
    df.index = df.index.tz_localize(None)
    df = with_official(df, symbol)
    if df.empty:
        return df
    return add_indicators(df)


def load_history(symbol: str, period: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """回傳 (顯示區間資料, 完整資料)。多抓 2 年讓 MA60 / MACD 在區間起點就有值。"""
    df = _load_full_history(symbol)
    if df.empty:
        return df, df
    months = {"3mo": 3, "6mo": 6, "1y": 12}[period]
    start = df.index[-1] - pd.DateOffset(months=months)
    return df[df.index >= start], df


@st.cache_data(ttl=86400, max_entries=200, show_spinner=False)
def load_name(symbol: str) -> str:
    if symbol in COMMON_STOCKS:
        return COMMON_STOCKS[symbol]
    if name := (official_daily().get(symbol) or {}).get("name"):  # 官方盤後中文簡稱（與日 K 共用同一份快取）
        return name
    try:
        info = yf.Ticker(symbol).info
        return info.get("longName") or info.get("shortName") or symbol
    except Exception:
        return symbol


def clean_text(text: str) -> str:
    """去除 HTML 標籤與多餘空白。"""
    return " ".join(BeautifulSoup(text or "", "html.parser").get_text(" ").split())


@st.cache_data(ttl=900, max_entries=50, show_spinner=False)
def fetch_google_news(query: str, limit: int = 20, lang: str = "zh") -> list[dict]:
    """Google News RSS。lang="zh"：台灣繁中；lang="en"：美國英文國際財經新聞。"""
    locale = "hl=en-US&gl=US&ceid=US:en" if lang == "en" else "hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    url = f"https://news.google.com/rss/search?q={quote(query)}&{locale}"
    try:  # feedparser 直接連網沒有超時設定：改由 _request 下載（4 秒超時），失敗回傳空清單
        feed = feedparser.parse(ms._request("GET", url, headers={"User-Agent": "Mozilla/5.0 (tw-stock-dashboard)"}).content)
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


@st.cache_data(ttl=900, max_entries=50, show_spinner=False)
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


@st.cache_data(ttl=3600, max_entries=20, show_spinner=False)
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


@st.cache_data(ttl=21600, max_entries=20, show_spinner=False)
def fetch_fundamentals(symbol: str) -> dict:
    """yfinance ticker.info 的基本面與產業欄位；ETF 或查無資料時多數為 None。"""
    try:
        info = yf.Ticker(symbol).info or {}
    except Exception:
        info = {}
    keys = ["quoteType", "longName", "shortName", "sector", "industry", "longBusinessSummary", "trailingPE", "forwardPE",
            "revenueGrowth", "grossMargins", "returnOnEquity", "marketCap"]
    return {k: info.get(k) for k in keys}


@st.cache_data(ttl=86400, max_entries=1, show_spinner=False)
def load_company_profiles() -> dict[str, dict]:
    """證交所＋櫃買中心全部公司官方基本資料（24 小時快取）。全部失敗時拋錯，不把空結果快取 24 小時。"""
    profiles, errors = ms.fetch_company_profiles()
    if not profiles:
        raise RuntimeError(f"官方公司基本資料讀取失敗：{'、'.join(errors)}")
    return profiles


@st.cache_data(ttl=86400, max_entries=200, show_spinner=False)
def load_main_business(code: str) -> dict:
    """公開資訊觀測站逐檔「主要經營業務」（24 小時快取；失敗時拋錯、不快取）。"""
    return ms.fetch_main_business(code)


def official_info(symbol: str) -> dict:
    """三層資料的第一、二層：官方中文產業別＋主要經營業務＋資本額，加上證交所／櫃買的本益比、殖利率。"""
    code = symbol.split(".")[0]
    try:
        profiles = load_company_profiles()
    except Exception:
        profiles = {}
    try:
        business = load_main_business(code) if ms.COMMON_STOCK_RE.match(code) else {}
    except Exception:
        business = {}
    info = ms.official_profile(code, profiles, business)
    try:
        market, _ = load_market_table()
        row = market[market["code"] == code]
        if not row.empty:
            r = row.iloc[0]
            for key, col in (("本益比", "pe"), ("殖利率%", "yield"), ("股價淨值比", "pb")):
                if pd.notna(r[col]):
                    info[key] = float(r[col])
    except Exception:
        pass
    return info


def fill_fundamentals(fund: dict, off: dict) -> dict:
    """yfinance 缺漏的本益比、營收成長率、毛利率改用官方資料補齊，並記錄每個欄位的來源。"""
    f = {**fund, "official": off, "sources": {}}
    if not isinstance(f.get("trailingPE"), (int, float)) and off.get("本益比"):
        f["trailingPE"] = off["本益比"]
        f["sources"]["trailingPE"] = "證交所／櫃買本益比"
    if not isinstance(f.get("revenueGrowth"), (int, float)) and off.get("累計營收年增率%") is not None:
        f["revenueGrowth"] = off["累計營收年增率%"] / 100
        f["sources"]["revenueGrowth"] = f"官方月營收：累計至 {off.get('營收資料年月', '最新月份')} 年增"
    if not isinstance(f.get("grossMargins"), (int, float)) and off.get("毛利率%") is not None:
        f["grossMargins"] = off["毛利率%"] / 100
        f["sources"]["grossMargins"] = f"官方財報：{off.get('財報期間', '最新一季累計')}"
    return f


def industry_topic(symbol: str, name: str, fund: dict) -> str:
    if symbol in STOCK_TOPICS:
        return STOCK_TOPICS[symbol]
    if fund.get("industry") in INDUSTRY_TOPICS:
        return INDUSTRY_TOPICS[fund["industry"]]
    if fund.get("sector") in SECTOR_TOPICS:
        return SECTOR_TOPICS[fund["sector"]]
    official_industry = (fund.get("official") or {}).get("產業別")
    if official_industry and official_industry not in ("其他", "綜合", "其他電子業"):
        return f"台灣 {official_industry.removesuffix('業')} 產業 展望"
    return f"{name} 產業 展望"


def official_lines(fund: dict) -> str:
    """給 AI 的官方產業背景區塊。"""
    off = fund.get("official") or {}
    v = lambda x, suffix="": "無資料" if x in (None, "") else f"{x}{suffix}"  # noqa: E731
    return "\n".join([
        f"- 官方產業別（證交所／櫃買中心）：{v(off.get('產業別'))}",
        f"- 主要經營業務（公開資訊觀測站）：{v(off.get('主要經營業務'))}",
        f"- 公司全名：{v(off.get('公司全名'))}；實收資本額：{v(off.get('實收資本額億元'), ' 億元')}；"
        f"成立日期：{v(off.get('成立日期'))}；上市櫃日期：{v(off.get('上市櫃日期'))}",
        f"- 官方估值（證交所 BWIBBU／櫃買本益比表）：本益比 {v(off.get('本益比'))}；殖利率 {v(off.get('殖利率%'), '%')}；"
        f"股價淨值比 {v(off.get('股價淨值比'))}",
        f"- 官方月營收：{v(off.get('營收資料年月'))} 單月年增 {v(off.get('月營收年增率%'), '%')}；"
        f"累計年增 {v(off.get('累計營收年增率%'), '%')}；毛利率（{v(off.get('財報期間'))}）{v(off.get('毛利率%'), '%')}",
    ])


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
# 🌐 全球連動：美股／匯率／原油指標 ＋ 國際英文財經新聞
# =====================================================================
GLOBAL_TICKERS = {
    "^SOX": "費城半導體", "^IXIC": "那斯達克", "NVDA": "輝達 NVIDIA",
    "TSM": "台積電 ADR", "TWD=X": "美元兌台幣", "CL=F": "WTI 原油",
}


@st.cache_data(ttl=1800, max_entries=5, show_spinner=False)
def load_global_indicators() -> list[dict]:
    """全球關鍵連動指標最新收盤與漲跌幅（只保留收盤價，讀完即釋放）。"""
    try:
        raw = yf.download(list(GLOBAL_TICKERS), period="10d", interval="1d", group_by="ticker",
                          auto_adjust=False, threads=True, progress=False)
    except Exception:
        return []
    out = []
    for t, name in GLOBAL_TICKERS.items():
        try:
            c = raw[t]["Close"].dropna()
        except KeyError:
            continue
        if len(c) < 2:
            continue
        last, prev = float(c.iloc[-1]), float(c.iloc[-2])
        out.append({"ticker": t, "name": name, "close": last, "pct": (last / prev - 1) * 100,
                    "date": c.index[-1].strftime("%m/%d")})
    del raw
    return out


def global_wind(ind: dict) -> tuple[str, int]:
    """台股角度的順風（+1）／逆風（-1）／持平（0）判讀。"""
    pct = ind["pct"]
    if abs(pct) < 0.1:
        return "持平", 0
    if ind["ticker"] == "TWD=X":  # 美元兌台幣上升＝台幣貶值，外資匯出壓力
        return ("台幣貶・資金逆風", -1) if pct > 0 else ("台幣升・資金順風", 1)
    if ind["ticker"] == "CL=F":   # 油價上漲＝成本與通膨壓力（原物料、航運另論）
        return ("油價漲・成本逆風", -1) if pct > 0 else ("油價跌・成本順風", 1)
    return ("順風", 1) if pct > 0 else ("逆風", -1)


def global_indicator_lines(inds: list[dict]) -> str:
    if not inds:
        return "- （暫時無法取得國際指標）"
    return "\n".join(f"- {i['name']}（{i['ticker']}）：{i['close']:,.2f}，{i['pct']:+.2f}%"
                     f"（資料日 {i['date']}；台股角度：{global_wind(i)[0]}）" for i in inds)


# 官方產業別／主要業務 → 國際英文新聞關鍵字
GLOBAL_NEWS_MAP = [
    (("半導體", "晶圓", "IC 設計", "IC設計"), "TSMC OR NVIDIA OR semiconductor AI", "半導體／AI"),
    (("電子零組件", "電腦及週邊", "光電", "通信網路", "電子通路", "資訊服務", "其他電子", "伺服器", "AI"),
     "Apple supply chain OR AI server", "電子供應鏈／AI 伺服器"),
    (("航運", "貨櫃", "海運"), "global container shipping freight rate", "全球航運運價"),
    (("鋼鐵", "塑膠", "油電燃氣", "化學", "橡膠", "水泥", "石化", "能源"),
     "crude oil OR steel price OR Fed rate", "原物料／能源／利率"),
    (("金融", "保險", "銀行", "證券"), "Fed interest rate OR US Treasury yield", "Fed 利率／美債殖利率"),
    (("生技", "醫療"), "FDA approval OR biotech stocks", "生技醫療"),
    (("汽車", "電動車"), "electric vehicle OR auto tariffs", "電動車／汽車關稅"),
]
SECTOR_GLOBAL = {
    "Technology": "Apple supply chain OR AI server", "Financial Services": "Fed interest rate OR US Treasury yield",
    "Energy": "crude oil OR steel price OR Fed rate", "Basic Materials": "crude oil OR steel price OR Fed rate",
    "Healthcare": "FDA approval OR biotech stocks",
}
DEFAULT_GLOBAL = ("Wall Street stocks OR Fed rate OR Asia markets", "國際總經／美股")


def global_news_topic(symbol: str, fund: dict) -> tuple[str, str]:
    """回傳 (英文搜尋關鍵字, 對應說明)。依序比對：官方產業別 → 主要經營業務 → Yahoo sector。"""
    if symbol.split(".")[0].startswith("00"):
        return "TSMC OR Taiwan stocks OR Fed rate", "台股大盤／ETF"
    off = fund.get("official") or {}
    for text in (str(off.get("產業別") or ""), str(off.get("主要經營業務") or "")[:300]):
        for keys, query, label in GLOBAL_NEWS_MAP:
            if text and any(k in text for k in keys):
                return query, label
    for sec, query in SECTOR_GLOBAL.items():
        if sec == (fund.get("sector") or ""):
            return query, next((lb for _, q, lb in GLOBAL_NEWS_MAP if q == query), sec)
    return DEFAULT_GLOBAL


def collect_global_news(query: str, limit: int = 6, days: int = 7) -> list[dict]:
    """近 7 天國際英文財經新聞（保留英文原標題、外媒來源、日期與連結），依 RSS 熱門度排序並去重。"""
    cutoff = datetime.now(timezone.utc) - pd.Timedelta(days=days)
    out, seen = [], set()
    for n in fetch_google_news(f"{query} when:{days}d", limit=40, lang="en"):
        key = re.sub(r"\W", "", n["title"].lower())[:40]
        if not n["title"] or key in seen or (n["published"] and n["published"] < cutoff):
            continue
        seen.add(key)
        out.append(n)
        if len(out) >= limit:
            break
    return out


def global_news_lines(items: list[dict]) -> str:
    return "\n".join(f"{i}. {fmt_time(n['published'])}｜{n['source']}｜{n['title']}"
                     for i, n in enumerate(items, 1)) or "（近 7 天未取得國際英文新聞）"


GLOBAL_FORMAT = """
## 🌍 全球連動與國際消息衝擊評估
（必填的獨立區塊，只能使用上方「全球關鍵連動指標」與「全球供應鏈與國際總經英文新聞」，禁止捏造外媒內容）
### 1. 國際外媒重點（翻譯摘要）
挑選 2～4 則最關鍵的英文新聞，各用 1～2 句繁體中文摘要，並標註出處，格式：【國際新聞依據：來源《英文原標題》】
### 2. 傳導路徑分析
具體說明這些國際事件、美股科技巨頭（NVDA、TSM ADR 等）表現、費半／那斯達克走勢、Fed 利率或美元兌台幣匯率、油價波動，
如何透過「供應鏈訂單／資金面（外資）／匯率／原物料成本」傳導到這檔台股，並判斷整體是順風或逆風。
### 3. 對買賣點與止盈停損的影響
說明國際因素是否需要調整上述買點、止盈目標或停損防線（例如費半重挫時提早執行移動停利）。
若國際新聞不足，請明說並只依指標分析。"""


# =====================================================================
# 🔗 供應鏈全景與新訂單情報：雙軌 Google News 搜尋（訂單合作／上中下游供應鏈）
# =====================================================================
SC_DAYS = 60   # 搜尋時間範圍（天）
SC_LIMIT = 8   # 每組保留最相關的新聞則數
SC_EN_LIMIT = 4  # 英文國際合作新聞則數
ORDER_TERMS_ZH = "(訂單 OR 合作 OR 簽約 OR 大單 OR 擴產 OR 客戶)"
ORDER_TERMS_EN = "(order OR contract OR partnership OR deal OR customer OR expansion)"
CHAIN_TERMS_ZH = "(供應鏈 OR 上游 OR 下游 OR 供應商 OR 概念股)"
_EN_SUFFIX_RE = re.compile(r"[,\s]+(co\.?|ltd\.?|limited|corporation|corp\.?|inc\.?|incorporated|company|"
                           r"holdings?|group|plc|s\.a\.)$", re.I)


def english_name(fund: dict) -> str | None:
    """取 Yahoo 英文公司名並去掉 Co., Ltd. 等字尾；不是英文時回傳 None。"""
    for raw in (fund.get("longName"), fund.get("shortName")):
        n = str(raw or "").strip()
        if not n or not n.isascii():
            continue
        prev = None
        while prev != n:
            prev, n = n, _EN_SUFFIX_RE.sub("", n).strip(" ,.")
        if len(n) >= 3:
            return n
    return None


def search_recent_news(query: str, limit: int = SC_LIMIT, days: int = SC_DAYS, lang: str = "zh") -> list[dict]:
    """近 N 天 Google News，保留 RSS 相關度排序，去除重複與過期標題。"""
    cutoff = datetime.now(timezone.utc) - pd.Timedelta(days=days)
    out, seen = [], set()
    for n in fetch_google_news(f"{query} when:{days}d", limit=40, lang=lang):
        key = re.sub(r"\W", "", n["title"].lower())[:40]
        if not n["title"] or key in seen or (n["published"] and n["published"] < cutoff):
            continue
        seen.add(key)
        out.append(n)
        if len(out) >= limit:
            break
    return out


def collect_supply_chain_news(symbol: str, name: str, fund: dict) -> dict:
    """搜尋組 A：新訂單與商業合作（中文＋英文國際）；搜尋組 B：上中下游供應鏈與概念股。"""
    code = symbol.split(".")[0]
    zh_name = name if name != symbol and not name.isascii() else code
    en = english_name(fund) or symbol
    q_orders = f'"{zh_name}" {ORDER_TERMS_ZH}'
    q_orders_en = f'"{en}" {ORDER_TERMS_EN}'
    q_chain = f'"{zh_name}" {CHAIN_TERMS_ZH}'
    return {
        "queries": {"A": q_orders, "A_en": q_orders_en, "B": q_chain},
        "orders": search_recent_news(q_orders),
        "orders_en": search_recent_news(q_orders_en, limit=SC_EN_LIMIT, lang="en"),
        "chain": search_recent_news(q_chain),
    }


def fmt_date(dt: datetime | None) -> str:
    return "日期不明" if dt is None else pd.Timestamp(dt).tz_convert(TZ).strftime("%Y-%m-%d")


def sc_news_lines(items: list[dict], prefix: str) -> str:
    return "\n".join(f"[{prefix}{i}] {fmt_date(n['published'])}｜{n['source']}｜{n['title']}"
                      for i, n in enumerate(items, 1)) or f"（近 {SC_DAYS} 天未搜尋到相關新聞）"


SUPPLY_CHAIN_SYSTEM = (
    "你是嚴謹的台股產業供應鏈研究員，只能根據使用者提供的官方資料與新聞標題撰寫報告，全部使用繁體中文（台灣慣用語）。"
    "絕對禁止捏造新聞中沒有出現的訂單金額、合作廠商、客戶名稱或日期；資料不足時必須如實寫出「新聞未揭露」或「資料不足」。"
)


def build_supply_chain_prompt(name: str, symbol: str, fund: dict, sc: dict) -> str:
    off = fund.get("official") or {}
    v = lambda x: "無資料" if x in (None, "") else str(x)  # noqa: E731
    return f"""請為 {name}（{symbol}）整理「供應鏈全景與新訂單情報」報告。

【官方資料（證交所／櫃買中心／公開資訊觀測站）】
- 公司全名：{v(off.get('公司全名'))}
- 官方中文產業別：{v(off.get('產業別'))}
- 主要經營業務：{v(off.get('主要經營業務'))}
- Yahoo 產業分類（輔助）：{v(fund.get('sector'))}／{v(fund.get('industry'))}

【搜尋組 A：新訂單與商業合作新聞】（近 {SC_DAYS} 天；編號｜日期｜媒體來源｜標題）
{sc_news_lines(sc['orders'], 'A')}

【搜尋組 A（英文）：國際合作消息】
{sc_news_lines(sc['orders_en'], 'E')}

【搜尋組 B：上中下游供應鏈與概念股報導】
{sc_news_lines(sc['chain'], 'B')}

【嚴格規則】
1. 訂單與合作表格只能填寫上方新聞標題中明確出現的對象與內容，每列都要在「情報來源與日期」標註新聞編號、媒體與日期（例：A3｜經濟日報｜2026-11-20）。
2. 新聞標題沒有提到具體金額時，「揭露金額或規模」欄必須填「新聞未揭露具體金額」，嚴禁自行估算、換算或編造任何數字。
3. 若組 A 沒有與本公司新訂單、合作、擴產直接相關的新聞，表格下方須明確寫出「近 {SC_DAYS} 天未搜尋到新訂單／合作相關新聞」，不可硬湊。
4. 供應鏈全景圖：新聞中提到的廠商請標註【新聞依據：編號】；依官方主要經營業務與公開產業常識推論的廠商請標註【產業常識，待查證】。
   上市櫃代號只在你非常確定時填寫，否則寫「代號待查證」；不確定是否為上市櫃公司就不要列出。
5. 英文新聞請翻譯成繁體中文摘要，並保留英文來源編號。

【輸出格式（三大區塊，依序輸出）】
## 🤝 近期新訂單、合作案與擴產動態表
| 合作/下單對象 | 合作或訂單內容 | 揭露金額或規模 | 情報來源與日期 |
|---|---|---|---|

## 🏭 上中下游供應鏈全景圖
### ⬆️ 上游（原料、零組件、設備供應商）
（列出關鍵原料／設備項目，以及相關上市櫃供應商名稱與代號）
### 🎯 中游／核心（本公司在供應鏈的關鍵角色與競爭優勢）
### ⬇️ 下游（終端應用、系統組裝廠、國際品牌大客戶）
（列出主要出貨對象、終端產品應用，以及相關上市櫃客戶名稱與代號）

## ⚡ 供應鏈連動觀察重點
說明目前哪一個上游瓶頸或下游大客戶（例如 NVIDIA、Apple、CSP 雲端巨頭等）的動向最直接影響這檔股票的未來營收，
並列出 2～3 個後續應追蹤的指標或事件；每項都要標註依據來源。
"""


def global_prompt_block(inds: list[dict], g_news: list[dict], g_topic: str) -> str:
    return (f"【🌐 全球關鍵連動指標（最新交易日漲跌幅）】\n{global_indicator_lines(inds)}\n\n"
            f"【🌐 全球供應鏈與國際總經英文新聞】（近 7 天，搜尋關鍵字：{g_topic}；時間｜外媒來源｜英文原標題）\n"
            f"{global_news_lines(g_news)}")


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


def risk_levels(df: pd.DataFrame) -> dict | None:
    """止盈／移動停利／停損價位（需要 High、Low、Close 與至少 60 根日 K）。
    - 第一止盈：近 20 日最高價與布林上軌（MA20 + 2σ）中，現價上方較近的壓力；已突破兩者時改用 現價 + 1 ATR
    - 第二止盈：max(近 60 日最高價, 近 20 日壓力 + 1.5 ATR)，且至少高於第一止盈
    - 移動停利：MA5（短線）、MA20（波段）；停損防守：近 20 日支撐 × 0.97"""
    if df is None or df.empty or not {"High", "Low", "Close"} <= set(df.columns):
        return None
    d = df.dropna(subset=["Close", "High", "Low"])
    if len(d) < 60:
        return None
    c, h, lo = d["Close"].astype(float), d["High"].astype(float), d["Low"].astype(float)
    close = float(c.iloc[-1])
    ma5, ma20 = float(c.rolling(5).mean().iloc[-1]), float(c.rolling(20).mean().iloc[-1])
    bb_up = ma20 + 2 * float(c.rolling(20).std().iloc[-1])
    prev = c.shift(1)
    tr = pd.concat([h - lo, (h - prev).abs(), (lo - prev).abs()], axis=1).max(axis=1)
    atr = float(tr.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean().iloc[-1])
    high20, high60 = float(h.iloc[-20:].max()), float(h.iloc[-60:].max())
    support = float(lo.iloc[-20:].min())

    above = [(v, n) for v, n in ((high20, "近 20 日最高價"), (bb_up, "布林通道上軌")) if v > close * 1.005]
    if above:
        t1, t1_basis = min(above)
    else:
        t1, t1_basis = close + atr, "已突破近 20 日高點與布林上軌，改以現價＋1 倍 ATR"
    t2, t2_basis = max((high60, "近 60 日最高價"), (high20 + 1.5 * atr, "近 20 日壓力＋1.5 倍 ATR"))
    if t2 <= t1 * 1.005:
        t2, t2_basis = t1 + 1.5 * atr, "第一止盈＋1.5 倍 ATR"
    stop = support * 0.97
    return {
        "close": close, "t1": t1, "t1_basis": t1_basis, "t2": t2, "t2_basis": t2_basis,
        "ma5": ma5, "ma20": ma20, "bb_up": bb_up, "atr": atr, "high20": high20, "high60": high60,
        "support": support, "stop": stop,
        "rr": (t1 - close) / (close - stop) if close > stop else None,
    }


def levels_lines(lv: dict) -> list[str]:
    """給 AI 的止盈／停損參考價位。"""
    c = lv["close"]

    def d(v):
        return f"{v:,.2f}（距現價 {(v / c - 1) * 100:+.1f}%）"

    return [
        f"- 🎯 第一止盈目標（短線壓力區）：{d(lv['t1'])}；依據：{lv['t1_basis']}"
        f"（近 20 日最高 {lv['high20']:,.2f}、布林上軌 {lv['bb_up']:,.2f}）",
        f"- 🚀 第二止盈目標（波段延伸區）：{d(lv['t2'])}；依據：{lv['t2_basis']}（ATR14 = {lv['atr']:,.2f}）",
        f"- 🛡️ 移動停利防守：MA5 {d(lv['ma5'])}（短線）、MA20 {d(lv['ma20'])}（波段）",
        f"- 🛑 停損防守價：{d(lv['stop'])}（近 20 日支撐 {lv['support']:,.2f} 下方 3%）",
        f"- 賺賠比（第一止盈空間 ÷ 停損距離）：{format(lv['rr'], '.2f') + ' : 1（賺 : 賠）' if lv['rr'] is not None else '現價已低於停損價，無法計算'}",
    ]


def exit_net(symbol: str, shares: int, avg_cost: float, price: float) -> dict:
    """若在 price 全數賣出：扣除賣出手續費與證交稅後的淨損益（券商 APP 算法）。"""
    c = calc_position(symbol, shares, avg_cost, price)
    return {"net": c["net"], "net_pct": c["net_pct"]}


# =====================================================================
# AI 分析
# =====================================================================
def build_prompt(name, symbol, df, change, pct, support, resistance, vol_ratio,
                 score, label, factors, events, news, fund, topic, industry_news, mode: str = "trade",
                 holding: str | None = None, levels: dict | None = None, global_block: str | None = None,
                 firsthand_block: str | None = None) -> str:
    """mode="trade"：三輪多空辯論＋買賣點裁決；mode="vision"：產業願景四維度評級。"""
    last = df.iloc[-1]
    level_block = ("\n【止盈與停損參考價位（程式計算，請引用）】\n" + "\n".join(levels_lines(levels)) + "\n"
                   if levels and mode == "trade" else "")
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
{level_block}
{chr(10) + firsthand_block + chr(10) if firsthand_block else ""}
【近期事件】
{event_lines}

【最新個股新聞標題】（時間｜來源｜標題｜波動關鍵字）
{news_lines}

【產業背景：台灣官方資料（優先採用）】
- 商品類型：{'ETF（請改以其追蹤指數與主要成分股的產業結構評估）' if is_etf else '個股'}
{official_lines(fund)}

【基本面數據：Yahoo Finance（缺漏欄位已用官方資料補齊並註明來源）】
- 板塊（sector）：{fund.get('sector') or '無資料'}；細分產業（industry）：{fund.get('industry') or '無資料'}
- 本益比 TTM：{fmt_num(fund.get('trailingPE'))}{src_note(fund, 'trailingPE')}；預估本益比：{fmt_num(fund.get('forwardPE'))}
- 營收成長率（YoY）：{fmt_pct(fund.get('revenueGrowth'))}{src_note(fund, 'revenueGrowth')}；毛利率：{fmt_pct(fund.get('grossMargins'))}{src_note(fund, 'grossMargins')}；ROE：{fmt_pct(fund.get('returnOnEquity'))}
- 公司簡介（Yahoo 英文）：{summary}

【中長線產業趨勢新聞】（搜尋關鍵字：{topic}）
{industry_lines}
{chr(10) + global_block + chr(10) if global_block else ""}
{DATA_GAP_RULE}
{chr(10) + holding + chr(10) if holding and mode == "trade" else ""}
{TRADE_FORMAT if mode == "trade" else VISION_FORMAT}{GLOBAL_FORMAT if global_block else ""}{HOLDING_FORMAT if holding and mode == "trade" else ""}"""


HOLDING_FORMAT = """
## 🎯 針對您目前持倉的「續抱 vs 賣出」策略評估
（這是最重要的區塊：請在報告最後加上這個標題，並以使用者的成本價與目前賺賠狀態為核心撰寫）
### 1. 持倉現況判讀
用 2～3 句說明：目前價相對「買入均價」「損益兩平價（含交易成本）」「支撐／壓力／MA20／MA60」的位置，
以及目前浮盈或浮虧對操作心態與風險承受度的意義。
### 2. 三種策略的觸發條件
用表格列出（欄位：策略｜觸發條件｜具體價位｜理由｜以使用者股數估算的損益金額）：
- 🛡️ **續抱觀察**：必須給出「移動停利價」（MA5 短線／MA20 波段，獲利時）或「停損防守價」（虧損時）的具體數字
- 💰 **逢高分批獲利了結**：第一止盈價賣出幾成、剩餘部位的移動停利價、第二止盈價如何處理，每批寫出價位、比例與預估淨賺金額
- ⛔ **破線停損退場**：跌破哪個具體價位（或虧損達幾 %）就出場，以及屆時的預估損益金額
價位必須引用上方的止盈目標、移動停利、停損防守、支撐、壓力、均線、成本價或損益兩平價；
損益金額請優先引用「若在各價位全數賣出的預估淨損益」，分批時依比例換算（可四捨五入）。
### 3. ✅ 綜合建議
在「續抱觀察／逢高分批獲利了結／破線停損退場」三者中明確選一個作為目前首選，一句話說明理由，
並結合最新新聞波動、支撐壓力位與產業前景。
最後提醒：以上為情境分析，非投資建議，請依個人資金狀況與風險承受度自行判斷。"""


def holding_context(name: str, h: dict, last: pd.Series, support: float, resistance: float,
                    vision_text: str | None = None, levels: dict | None = None, symbol: str = "") -> str:
    """給 AI 的使用者持倉資訊（只在使用者有持股時加入 prompt）。"""
    def dist(level: float) -> str:
        return f"{level:,.2f}（現價{'高於' if h['price'] >= level else '低於'}此價 {abs(h['price'] / level - 1) * 100:.1f}%）"

    lines = [
        "【🎯 使用者目前持倉（請據此提供個人化的續抱／賣出建議）】",
        f"- 股票：{name}；持有 {lots_text(h['shares'])}",
        f"- 買入均價 {h['cost']:,.2f} 元（已含買進手續費）；總投入成本 {h['total_cost']:,.0f} 元",
        f"- 目前價 {h['price']:,.2f} 元；目前市值 {h['market_value']:,.0f} 元",
        f"- 扣除預估賣出{'' if h['instant'] else '牌告'}手續費 {h['sell_fee']:,} 元與證交稅 {h['tax']:,} 元"
        f"（稅率 {h['tax_rate'] * 100:.1f}%）後，券商 APP 帳面預估淨損益 {h['net']:+,.0f} 元（{h['net_pct']:+.2f}%），"
        f"目前處於{'浮盈' if h['net'] > 0 else '浮虧' if h['net'] < 0 else '持平'}",
        f"- 使用者券商【{h['broker']}】電子下單 {discount_text(h['discount'])}"
        + ("，當下直接折抵" if h["instant"] else
           f"，次月預計退還手續費折讓約 {h['rebate']:,} 元（含退傭實拿約 {h['net_rebate']:+,.0f} 元）"),
        f"- 損益兩平價（含賣出手續費與證交稅）：{h['breakeven']:,.2f} 元",
        f"- 位置：近 20 日支撐 {dist(support)}；近 20 日壓力 {dist(resistance)}；"
        f"MA20 {dist(last['MA20'])}；MA60 {dist(last['MA60'])}",
    ]
    if levels:
        lines.append("- 若在以下價位「全數賣出」的預估淨損益（已扣賣出手續費與證交稅）：")
        for label, key in (("第一止盈", "t1"), ("第二止盈", "t2"), ("MA5 移動停利", "ma5"),
                           ("MA20 移動停利", "ma20"), ("停損防守", "stop")):
            r = exit_net(symbol, h["shares"], h["cost"], levels[key])
            lines.append(f"  - {label} {levels[key]:,.2f} 元 → {r['net']:+,.0f} 元（{r['net_pct']:+.2f}%）")
    if vision_text:
        lines += ["", "【先前完成的 AI 產業願景評估摘要（供參考）】", vision_text[:1500]]
    return "\n".join(lines)


DATA_GAP_RULE = """【資料缺漏處理原則】
- 產業定位與未來性，請優先依據「官方產業別」「主要經營業務」，再結合個股新聞與產業趨勢新聞分析。
- 部分財務比率顯示「無資料」時，不要以「產業資料不足」帶過，仍須完整分析產業領域、產品與未來性；
  只在相關評分項目中簡短註明哪些數據缺漏、因此降低了該項判斷的信心。
- 不得捏造上方未提供的財務數字。"""


def src_note(fund: dict, key: str) -> str:
    src = (fund.get("sources") or {}).get(key)
    return f"（來源：{src}）" if src else ""


TRADE_FORMAT = """請先讓 🐂 多方分析師與 🐻 空方分析師進行三輪辯論，再由 ⚖️ 裁判做出買賣點裁決。
依下列格式輸出，具體價位請引用上方支撐、壓力與均線數值：
## 1. 近期可能造成股價劇烈波動的關鍵因素
## 2. 三輪多空辯論
### 第 1 輪｜立論
（🐂 多方、🐻 空方各 2～3 點，需引用上方數據或新聞）
### 第 2 輪｜交叉反駁
（雙方至少各反駁對方一個論點）
### 第 3 輪｜最終陳述
## 3. ⚖️ 裁判裁決
### 消息面與技術面是否一致
### 短線（數日～2 週）買賣點
### 波段（1～3 個月）買賣點
### 💰 分批止盈計畫
（必填，引用上方「止盈與停損參考價位」：例如觸及第一止盈 XX 元先獲利了結 50%，剩餘 50% 改以 MA5／MA20 移動停利 XX 元防守，
觸及第二止盈 XX 元再出清或續抱；每一批都要寫出價位與賣出比例）
### 🛑 嚴格停損防線
（必填：跌破哪個具體價位或虧損達幾 % 必須無條件停損退場，並說明這個價位的依據與賺賠比是否划算）
### 風險提示
"""

EXIT_RULES = """
【止盈＋停損雙向風控（必填）】
- 💰 分批止盈計畫：寫出第一止盈價與賣出比例（例如先了結 50%），剩餘部位改用 MA5 或 MA20 移動停利防守價，以及第二止盈價的處理方式。
- 🛑 嚴格停損防線：寫出跌破哪個價位（或虧損達幾 %）必須停損退場。
- 價位請引用提供的止盈／停損參考價位，不可自行捏造。"""

VISION_FORMAT = """請依下列格式輸出：
## 1. 產業願景與未來性評估
每個維度標題後面給 1～5 顆星評級，用 ★ 與 ☆ 共 5 個符號表示（例如 ★★★★☆ 4/5），再條列 2～4 點說明：
### (1) 產業生命週期與成長動能
（判斷產業處於爆發期、成長期或成熟／衰退期；說明未來 1～3 年的市場需求與成長驅動力）
### (2) 公司競爭護城河與市場地位
（供應鏈中的議價能力、技術領先度或市佔率優勢）
### (3) 基本面估值與成長匹配度
（結合本益比、營收成長率與毛利率，評估目前股價是否已提前反映未來利多；星等越高代表估值越合理）
### (4) 中長線結構性風險
（技術替代、地緣政治、產能過剩、景氣循環反轉等；星等越高代表風險越可控、越低代表風險越高）
## 2. 短線買賣點 × 長線產業願景 綜合結論
（用 2～4 句話整合短線技術面與長線產業面，例如：產業處於長線多頭但短線技術面過熱，建議拉回季線分批布局）
"""


def backend_api_key() -> str:
    """優先讀 st.secrets，其次環境變數；都沒有則回傳空字串。"""
    try:
        key = st.secrets.get("GEMINI_API_KEY", "")
    except Exception:  # 沒有 secrets.toml 時存取 st.secrets 會拋錯
        key = ""
    return str(key or os.environ.get("GEMINI_API_KEY", "")).strip()


def run_gemini(api_key: str, model: str, prompt: str, system: str = SYSTEM_PROMPT,
               json_mode: bool = False, temperature: float = 0.4) -> str:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    config = types.GenerateContentConfig(
        system_instruction=system, temperature=temperature,
        response_mime_type="application/json" if json_mode else None,
    )
    resp = client.models.generate_content(model=model, contents=prompt, config=config)
    return resp.text or ("{}" if json_mode else "（AI 未回傳內容）")


FALLBACK_MODELS = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-2.5-pro"]
RETRY_CODES = {429, 500, 502, 503, 504}  # 塞車／限流／暫時性伺服器錯誤：等 2 秒重試一次，再不行換下一個模型
SKIP_CODES = {404}                       # 模型不存在或已下架：直接換下一個模型
FALLBACK_NOTE = "（註：主模型尖峰塞車，已自動切換為備援模型完成分析）"


def _error_code(e: Exception) -> int | None:
    code = getattr(e, "code", None)
    if isinstance(code, int):
        return code
    m = re.match(r"\s*(\d{3})\b", str(e))
    return int(m.group(1)) if m else None


def call_gemini_with_fallback(prompt: str, system_instruction: str | None = None, *,
                              json_mode: bool = False, temperature: float = 0.4,
                              retry_wait: float = 2.0) -> str:
    """統一的 Gemini 呼叫：依「使用者選擇的模型 → 備援清單」逐一嘗試。

    - 503／429 等暫時性錯誤：等待 retry_wait 秒重試一次，仍失敗就切換到下一個模型。
    - 404（模型不存在）：直接切換。
    - 其他錯誤（例如 API Key 無效）：立即拋出，不浪費額度。
    - 由備援模型完成時，一般文字結果會在最後附上一行小字備註；JSON 模式不附加（避免破壞格式），
      改記錄在 st.session_state["gemini_last"] 供畫面顯示。
    """
    import time

    models = list(dict.fromkeys([model, *FALLBACK_MODELS]))  # 去除重複、保留順序
    system = (system_instruction or SYSTEM_PROMPT) + FIRSTHAND_RULE  # 一手籌碼與重訊優先於二手新聞
    system += AI_TONE[lang_mode()]  # 🗣️ 依左側「閱讀風格模式」切換白話／專業語氣
    tried: list[str] = []
    last_error: Exception | None = None
    for i, m in enumerate(models):
        for attempt in (1, 2):
            try:
                text = run_gemini(api_key, m, prompt, system=system, json_mode=json_mode, temperature=temperature)
            except Exception as e:  # noqa: BLE001
                code, last_error = _error_code(e), e
                if code in RETRY_CODES and attempt == 1:
                    st.toast(f"⏳ {m} 暫時塞車（{code}），{retry_wait:.0f} 秒後重試…")
                    time.sleep(retry_wait)
                    continue
                if code in RETRY_CODES | SKIP_CODES:
                    tried.append(f"{m}（{code}）")
                    if i + 1 < len(models):
                        st.toast(f"🔁 {m} 無法使用（{code}），自動切換為備援模型 {models[i + 1]}")
                    break
                raise  # 非暫時性錯誤：直接回報
            fell_back = i > 0
            st.session_state["gemini_last"] = {"model": m, "fell_back": fell_back, "tried": tried}
            if fell_back and not json_mode:
                text += f"\n\n---\n*{FALLBACK_NOTE}主模型 `{model}` → 備援模型 `{m}`*"
            return text
    raise RuntimeError(f"所有模型皆暫時無法使用：{'、'.join(tried)}。最後錯誤：{last_error}")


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


def render_global_news(items: list[dict]) -> None:
    if not items:
        st.caption("近 7 天未取得相關國際英文新聞。")
    for n in items:
        st.markdown(
            f"**[{md_escape(n['title'])}]({n['link']})**  \n"
            f"<span style='opacity:.6;font-size:13px'>{fmt_time(n['published'])}｜🌐 {md_escape(n['source'])}</span>",
            unsafe_allow_html=True,
        )


def render_global_bar(inds: list[dict]) -> None:
    """🌐 全球關鍵連動指標橫向列：漲紅跌綠，並標示對台股是順風或逆風。"""
    if not inds:
        st.caption("🌐 全球連動指標暫時無法取得（Yahoo Finance），稍後重新整理即可。")
        return
    with st.container(key="tw_globalbar"):  # 手機版以 CSS 改成兩欄，避免 6 張小卡各占一整列
        cols = st.columns(len(inds))
    score = 0
    for col, i in zip(cols, inds):
        wind, sign = global_wind(i)
        score += sign
        pc = UP_COLOR if i["pct"] > 0 else DOWN_COLOR if i["pct"] < 0 else "#757575"
        wc = UP_COLOR if sign > 0 else DOWN_COLOR if sign < 0 else "#757575"
        col.markdown(
            f"<div class='tw-mini' data-tone='{'bull' if sign > 0 else 'bear' if sign < 0 else 'flat'}'>"
            f"<div class='n'>{i['name']}</div>"
            f"<div class='v tw-num'>{i['close']:,.2f} <span style='color:{pc};font-size:.82rem'>{i['pct']:+.2f}%</span></div>"
            f"<div class='w' style='color:{wc}'>{wind}</div></div>",
            unsafe_allow_html=True,
        )
    overall = "整體偏順風 🌤️" if score >= 2 else "整體偏逆風 🌧️" if score <= -2 else "多空交錯 ⛅"
    st.caption(f"🌐 國際風向球（最新交易日 {inds[0]['date']}，快取 30 分鐘）：順風 {sum(global_wind(i)[1] > 0 for i in inds)}、"
               f"逆風 {sum(global_wind(i)[1] < 0 for i in inds)} → **{overall}**。"
               "美元兌台幣上升代表台幣貶值；油價上漲對多數產業為成本壓力。")


def md_escape(text: str) -> str:
    for ch, rep in (("[", "［"), ("]", "］"), ("$", r"\$"), ("*", r"\*"), ("_", r"\_")):
        text = text.replace(ch, rep)
    return text


def md_html(text: str) -> str:
    """外部標題放進 unsafe_allow_html 的 Markdown：先跳脫 HTML（<、>、&），再跳脫 Markdown 符號。"""
    return md_escape(html.escape(str(text), quote=False))


SRC_CHIPS = {"official": ("🏛️ 官方源頭公告", "official"), "filing": ("📰 公告新聞", "filing")}


def src_chip(kind: str) -> str:
    """新聞／重訊來源的低眩光膠囊標籤（固定字串，取代 Streamlit 淺色徽章）。"""
    text, cls = SRC_CHIPS[kind]
    return f"<span class='tw-src {cls}'>{text}</span>"


NEUTRAL = "#424242"  # 舊版中性色；改用 inherit 跟隨淺色／深色主題文字色


def html_table(headers: list[str], rows: list[list[str]], right: set[int] = frozenset(),
               left: set[int] = frozenset(), max_h: int | None = None) -> str:
    """主題化 HTML 表格：headers／rows 的純文字一律先 esc()；rows 內要上色的儲存格由呼叫端傳入已組好的安全 HTML。
    right：靠右對齊（數字欄）的欄位索引。"""
    def cls(i: int) -> str:
        return "l" if i in left else "r" if i in right else ""
    head = "".join(f"<th class='{cls(i)}'>{esc(h)}</th>" for i, h in enumerate(headers))
    body = "".join("<tr>" + "".join(f"<td class='{cls(i)}'>{c}</td>" for i, c in enumerate(r)) + "</tr>"
                   for r in rows)
    scroll = f" style='max-height:{int(max_h)}px;overflow-y:auto'" if max_h else ""
    return (f"<div class='tw-table-wrap'{scroll}><table class='tw-table'><thead><tr>{head}</tr></thead>"
            f"<tbody>{body}</tbody></table></div>")  # 欄位多時可左右捲動，不擠壞版面


class Raw(str):
    """已組好的安全 HTML 儲存格（只能放程式產生、已跳脫的內容）。"""


def dict_table(rows: list[dict], right: tuple[str, ...] = (), left: tuple[str, ...] = (),
               max_h: int | None = None) -> str:
    """list[dict] → 主題化 HTML 表格（取代簡單的 st.dataframe）；一般值會跳脫，Raw 值原樣輸出。"""
    if not rows:
        return ""
    cols = list(dict.fromkeys(k for r in rows for k in r))
    idx = {i for i, c in enumerate(cols) if c in right}
    lidx = {i for i, c in enumerate(cols) if c in left}
    body = [[v if isinstance(v := r.get(c, ""), Raw) else esc("" if v is None else v) for c in cols] for r in rows]
    return html_table(cols, body, idx, lidx, max_h)


def num_cell(v, fmt: str, signed: bool = False):
    """數字儲存格：空值顯示「—」；signed=True 時依正負上色（紅＝正、綠＝負）。"""
    try:
        if v is None or pd.isna(v):
            return "—"
    except (TypeError, ValueError):
        return "—"
    text = fmt.format(v)
    return signed_cell(v, text) if signed else text


def signed_cell(v: float, text: str) -> Raw:
    """依正負上色（紅＝賺、綠＝賠、0 中性）的儲存格。"""
    return Raw(f"<span class='{tcls(tone_of(v))}'>{esc(text)}</span>")


def big_number(label: str, value: str, color: str, sub: str | None = None, large: bool = False) -> str:
    """KPI 卡：小字標籤＋大字等寬數字（sub 為次要說明，已在呼叫端確保不含使用者輸入或已跳脫）。"""
    c = "inherit" if color == NEUTRAL else color
    return (f"<div class='tw-kpi'><div class='tw-kpi-label'>{label}</div>"
            f"<div class='tw-kpi-value{' lg' if large else ''}' style='color:{c}'>{value}</div>"
            + (f"<div class='tw-kpi-sub'>{sub}</div>" if sub else "") + "</div>")


# ---------------------------------------------------------------------
# 🎨 介面外觀與主題配色（只產生固定格式的 CSS；所有顏色先以 #RRGGBB 白名單驗證）
# ---------------------------------------------------------------------
UI_THEMES = {  # 代號: (選單名稱, 背景主色, 卡片底色, 強調色, 主文字色)
    "night": ("🌌 彭博極夜黑（預設）", "#0B0E14", "#141923", "#F59E0B", "#F1F5F9"),
    "espresso": ("☕ 黑金暖米雙拼", "#171412", "#241F1B", "#D4A359", "#F5EFE6"),
    "ocean": ("🌊 深海量化藍（TradingView 風）", "#0F172A", "#1E293B", "#38BDF8", "#F1F5F9"),
    "light": ("☀️ 現代極簡亮白（Linear Light）", "#F8FAFC", "#FFFFFF", "#4F46E5", "#0F172A"),
    "custom": ("🎨 自訂調色盤（自由選色）", None, None, None, None),
}
UI_DEFAULT = "night"
# 個別主題的額外色票（側邊欄、細邊框、次要文字、台股漲跌色）；未列出的主題沿用自動推算值
UI_THEME_EXTRA = {
    "espresso": {"sidebar": "#1E1A17", "line": "rgba(239,232,220,.14)", "line_h": "rgba(239,232,220,.28)",
                 "text2": "#D6CBB8", "up": "#E05252", "down": "#34A873"},
}
UI_CUSTOM_DEFAULTS = {"ui_bg": "#0B0E14", "ui_accent": "#38BDF8"}
UI_PARAM = {"ui_bg": "ubg", "ui_accent": "uac"}
HEX_RE = re.compile(r"#[0-9A-Fa-f]{6}")
TEXT_DARK, TEXT_LIGHT = "#0F172A", "#F1F5F9"


def valid_hex(v) -> str | None:
    """只接受 #RRGGBB（網址參數可省略 #）；其他一律視為無效，避免把任意字串注入 CSS。"""
    v = str(v or "").strip()
    v = v if v.startswith("#") else "#" + v
    return v.upper() if HEX_RE.fullmatch(v) else None


def _rgb(h: str) -> tuple[int, int, int]:
    return int(h[1:3], 16), int(h[3:5], 16), int(h[5:7], 16)


def luminance(h: str) -> float:
    """WCAG 相對亮度（0 黑～1 白）。"""
    def ch(c: int) -> float:
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = _rgb(h)
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def contrast(a: str, b: str) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def mix(a: str, b: str, t: float) -> str:
    """a、b 兩色混合，t＝b 的比例。"""
    return "#" + "".join(f"{round(x + (y - x) * t):02X}" for x, y in zip(_rgb(a), _rgb(b)))


def init_ui_theme() -> None:
    """第一次載入時由網址參數 ui／ubg／uac 還原配色；無效值改用預設。"""
    if "ui_theme" not in st.session_state:
        q = st.query_params.get("ui", UI_DEFAULT)
        st.session_state.ui_theme = q if q in UI_THEMES else UI_DEFAULT
    for key, default in UI_CUSTOM_DEFAULTS.items():
        if key not in st.session_state:
            st.session_state[key] = valid_hex(st.query_params.get(UI_PARAM[key])) or default


def ui_palette() -> dict:
    """目前配色：背景／卡片／側邊欄／強調色／主文字色，並依背景亮度自動決定深色或淺色文字。"""
    key = st.session_state.get("ui_theme", UI_DEFAULT)
    key = key if key in UI_THEMES else UI_DEFAULT
    if key == "custom":
        bg = valid_hex(st.session_state.get("ui_bg")) or UI_CUSTOM_DEFAULTS["ui_bg"]
        accent = valid_hex(st.session_state.get("ui_accent")) or UI_CUSTOM_DEFAULTS["ui_accent"]
        text = TEXT_DARK if contrast(bg, TEXT_DARK) >= contrast(bg, TEXT_LIGHT) else TEXT_LIGHT
        dark = text == TEXT_LIGHT
        card = (mix(bg, "#FFFFFF", 0.06) if dark
                else mix(bg, "#000000", 0.03) if luminance(bg) > 0.9 else mix(bg, "#FFFFFF", 0.6))
    else:
        _, bg, card, accent, text = UI_THEMES[key]
        dark = luminance(bg) < 0.4
    extra = UI_THEME_EXTRA.get(key, {})
    sidebar = extra.get("sidebar") or (mix(bg, card, 0.55) if dark else mix(bg, TEXT_DARK, 0.03))
    accent_text = "#0B0E14" if contrast(accent, "#0B0E14") >= contrast(accent, "#FFFFFF") else "#FFFFFF"
    if accent.upper() == "#F59E0B":  # 琥珀亮橘主按鈕統一白色粗體字（與買入／賣出／校準一致）
        accent_text = "#FFFFFF"
    return {"key": key, "bg": bg, "card": card, "sidebar": sidebar, "accent": accent, "accent_text": accent_text,
            "text": text, "dark": dark, "extra": extra}


# ☕ 黑金暖米雙拼專屬：提示框、表格、下拉彈窗等 Streamlit 內建淺色元件一律改為深可可暖灰底＋燕麥米字（固定字串）
# 其他深色主題：st.dataframe 是 canvas 繪製、CSS 改不到底色 → 以反相濾鏡轉為深底亮字（保留紅綠色相），工具列同步深色
DARK_TABLE_CSS = """
[data-testid="stDataFrame"]{border:1px solid var(--tw-line);border-radius:10px;overflow:hidden}
[data-testid="stDataFrameResizable"]{filter:invert(.88) hue-rotate(180deg) contrast(1.18) brightness(1.06)}
[data-testid="stElementToolbarButtonContainer"],[data-testid="stElementToolbar"] button{
  background-color:var(--bg-card)!important;color:var(--text-primary)!important}
"""
# 深色主題：說明小字、KPI 標籤與表頭改用不透明的次要文字色（亮銀灰／暖沙米），不再以半透明壓暗
DARK_TEXT_CSS = """
.tw-table th{color:var(--tw-th)!important;font-weight:600}
.tw-table td{color:var(--tw-td)}
.tw-table .tw-up{color:#F87171!important}.tw-table .tw-down{color:#4ADE80!important}
.tw-label,.tw-foot,.tw-note,.tw-kpi-label,.tw-kpi-sub,.tw-sub,.tw-mini .n,.tw-kv>span:first-child,.tw-kv small,
[data-testid="stMetricLabel"] p{opacity:1!important;color:var(--text-secondary)!important}
.tw-tile-head{opacity:1!important;color:var(--text-secondary)}
[data-testid="stCaptionContainer"],[data-testid="stCaptionContainer"] *{opacity:1}
[data-testid="stApp"] :is(a,a:visited){color:var(--tw-link)!important;text-decoration-color:color-mix(in srgb,var(--tw-link) 40%,transparent)!important;
  text-underline-offset:3px;transition:color 160ms var(--tw-ease),text-decoration-color 160ms var(--tw-ease)}
[data-testid="stApp"] a:hover{color:color-mix(in srgb,var(--tw-link) 80%,#fff)!important;text-decoration-color:currentColor!important}
span.stMarkdownBadge{filter:invert(.9) hue-rotate(180deg);box-shadow:inset 0 0 0 1px rgba(0,0,0,.14)}
"""
ESPRESSO_CSS = """
[data-testid="stAlertContainer"]{background-color:var(--bg-card)!important;border:1px solid var(--tw-line)!important}
[data-testid="stAlertContainer"] *{color:var(--text-primary)!important}
[data-testid="stAlertContainer"]:has([data-testid="stAlertContentInfo"]){box-shadow:inset 3px 0 0 #D4A359}
[data-testid="stAlertContainer"]:has([data-testid="stAlertContentSuccess"]){box-shadow:inset 3px 0 0 #34A873}
[data-testid="stAlertContainer"]:has([data-testid="stAlertContentWarning"]){box-shadow:inset 3px 0 0 #E0A040}
[data-testid="stAlertContainer"]:has([data-testid="stAlertContentError"]){box-shadow:inset 3px 0 0 #E05252}
[data-testid="stDataFrame"],[data-testid="stTable"]{border:1px solid var(--tw-line);border-radius:10px;overflow:hidden}
[data-testid="stDataFrameResizable"]{filter:invert(.86) hue-rotate(180deg) sepia(.2) contrast(1.15) brightness(1.08)}  /* 表格為 canvas 繪製，以濾鏡轉為暖灰深底 */
[data-testid="stTable"] table,[data-testid="stTable"] th,[data-testid="stTable"] td{background-color:var(--bg-card)!important;
  color:var(--text-primary)!important;border-color:var(--tw-line)!important}
[data-baseweb="popover"],[data-baseweb="popover"] ul,[data-baseweb="menu"],[role="listbox"],[role="tooltip"],
[data-testid="stTooltipContent"]{background-color:var(--bg-card)!important;color:var(--text-primary)!important}
[data-testid="stCode"] pre,code{background-color:color-mix(in srgb,var(--bg-card) 80%,#000)!important}
[data-testid="stRadioOption"]:has(input:checked)>div>div:first-child:not([data-testid]){
  background-color:var(--accent-color)!important;border-color:var(--accent-color)!important}
[data-testid="stElementToolbarButtonContainer"],[data-testid="stElementToolbar"] button{
  background-color:var(--bg-card)!important;color:var(--text-primary)!important}
"""


# 深色主題（含黑金、極夜、深海、深色自訂）：提示框一律改為低眩光的深暖琥珀炭底，避免黑底中跳出刺眼亮色長條（固定字串）
DARK_ALERT_CSS = """
[data-testid="stAlertContainer"]{background-color:rgba(245,158,11,0.12)!important;border:1px solid rgba(245,158,11,0.35)!important;
  color:#F5EFE6!important}
[data-testid="stAlertContainer"] *{color:#F5EFE6!important}
[data-testid="stAlertContainer"]:has([data-testid="stAlertContentError"]){box-shadow:inset 3px 0 0 #E05252}
[data-testid="stAlertContainer"]:has([data-testid="stAlertContentWarning"]){box-shadow:inset 3px 0 0 #E0A040}
[data-testid="stAlertContainer"]:has([data-testid="stAlertContentSuccess"]){box-shadow:inset 3px 0 0 #34A873}
[data-testid="stAlertContainer"]:has([data-testid="stAlertContentInfo"]){box-shadow:inset 3px 0 0 #D4A359}
"""


def palette_css(pal: dict) -> str:
    """把配色寫成 CSS 變數並覆寫 Streamlit 主畫面、側邊欄、輸入元件與按鈕；台股紅漲綠跌色不受配色影響。"""
    d, ex = pal["dark"], pal.get("extra") or {}
    line = ex.get("line") or ("rgba(255,255,255,.08)" if d else "rgba(15,23,42,.10)")
    line_h = ex.get("line_h") or ("rgba(255,255,255,.16)" if d else "rgba(15,23,42,.22)")
    up, down = (ex["up"], ex["down"]) if "up" in ex else ("#FF4D4F", "#00C853") if d else ("#E5383B", "#0B8A43")
    text2 = ex.get("text2") or ("#CBD5E1" if d else "color-mix(in srgb,var(--text-primary) 62%,transparent)")  # 深色：亮銀灰
    bars = ":root{--tw-up:%s;--tw-down:%s}" % (up, down) if "up" in ex else ""  # 光條／膠囊也改用主題指定的漲跌色
    if pal["key"] == "espresso":
        bars += ESPRESSO_CSS
    elif d:
        bars += DARK_TABLE_CSS
    if d:
        warm = pal["key"] == "espresso"
        bars += DARK_ALERT_CSS
        bars += DARK_TEXT_CSS + ":root{--tw-link:%s;--tw-th:%s;--tw-td:%s}" % (
            "#FBBF24" if warm else "#60A5FA", "#EAE2D3" if warm else "#E2E8F0", "#F5EFE6" if warm else "#F8FAFC")
    return f"""<style>
:root{{--bg-main:{pal['bg']};--bg-card:{pal['card']};--bg-sidebar:{pal['sidebar']};--accent-color:{pal['accent']};
  --accent-text:{pal['accent_text']};--text-primary:{pal['text']};
  --tw-surface:var(--bg-card);--tw-surface-hover:color-mix(in srgb,var(--bg-card) 93%,var(--text-primary));
  --tw-line:{line};--tw-line-hover:{line_h};--tw-up-text:{up};--tw-down-text:{down};
  --tw-pill:{'rgba(255,255,255,.10)' if d else '#FFFFFF'};--tw-track:{'rgba(255,255,255,.05)' if d else 'rgba(15,23,42,.05)'};
  --tw-gold-text:{'#F5B700' if d else '#B07D00'};--text-secondary:{text2};--tw-row-line:{'rgba(255,255,255,.08)' if d else 'rgba(15,23,42,.07)'};
  --tw-head-line:{'rgba(255,255,255,.14)' if d else 'rgba(15,23,42,.16)'};color-scheme:{'dark' if d else 'light'}}}
{bars}
.stApp,[data-testid="stAppViewContainer"],[data-testid="stHeader"],[data-testid="stBottomBlockContainer"]{{
  background-color:var(--bg-main)!important}}
[data-testid="stSidebar"],[data-testid="stSidebarContent"]{{background-color:var(--bg-sidebar)!important}}
[data-testid="stApp"] :is([data-testid="stMarkdownContainer"],[data-testid="stWidgetLabel"],[data-testid="stMetricLabel"],
  [data-testid="stMetricValue"],[data-testid="stRadioOption"],[data-testid="stCheckbox"],[data-testid="stTab"],
  [data-testid="stExpander"] summary,h1,h2,h3,h4,h5,h6):not([data-testid^="stAlert"] *){{color:var(--text-primary)}}
[data-testid="stApp"] [data-testid="stCaptionContainer"]:not([data-testid^="stAlert"] *){{
  color:var(--text-secondary)}}
[data-testid="stApp"] .tw-up{{color:var(--tw-up-text)}}[data-testid="stApp"] .tw-down{{color:var(--tw-down-text)}}
[data-baseweb="input"],[data-baseweb="base-input"],[data-baseweb="textarea"],[data-baseweb="select"]>div,
[data-testid="stNumberInputContainer"],[data-testid="stExpander"] details{{background-color:var(--bg-card)!important;
  border-color:var(--tw-line)!important}}
[data-testid="stExpander"] summary{{background-color:transparent!important}}
[data-testid="stExpander"] summary:hover{{background-color:color-mix(in srgb,var(--text-primary) 8%,transparent)!important}}
[data-baseweb="input"] input,[data-baseweb="textarea"] textarea,[data-baseweb="select"] div,
[data-testid="stNumberInput"] input{{color:var(--text-primary)!important;-webkit-text-fill-color:var(--text-primary)}}
[data-testid="stTextInputRootElement"],[data-testid="stTextAreaRootElement"],[data-testid="stSelectbox"] [data-baseweb="select"] div,
[data-testid="stMultiSelect"] [data-baseweb="select"] div,[data-testid="stDateInput"] [data-baseweb="input"] div{{
  background-color:var(--bg-card)!important}}
.react-aria-ComboBox [role="group"],[data-testid="stDateInput"] [role="group"]{{background-color:var(--bg-card)!important;
  border-color:var(--tw-line)!important}}
[data-testid="stApp"] :is(input,textarea):not([type="checkbox"]):not([type="radio"]){{color:var(--text-primary)!important;
  -webkit-text-fill-color:var(--text-primary)!important;caret-color:var(--accent-color)}}
[data-testid="stApp"] :is(input,textarea)::placeholder{{color:color-mix(in srgb,var(--text-primary) 45%,transparent)!important;
  -webkit-text-fill-color:color-mix(in srgb,var(--text-primary) 45%,transparent)!important}}
.react-aria-ComboBox button,[data-testid="stDateInput"] button{{color:var(--text-primary)!important}}
[data-testid="stDateInput"] [role="group"] span{{color:var(--text-primary)!important}}
[data-testid="stDateInput"] button{{background-color:var(--bg-card)!important;border-color:var(--tw-line)!important}}
[data-testid="stMetricDelta"]{{background-color:color-mix(in srgb,var(--text-primary) 8%,transparent)!important;
  height:auto!important;max-width:100%}}
[data-testid="stMetricDelta"] *,[data-testid="stMetricLabel"] *{{white-space:normal!important;text-overflow:clip!important;
  overflow:visible!important}}
[data-testid="stSelectboxVirtualDropdown"],[data-testid="stMultiSelectVirtualDropdown"],
.react-aria-Popover,.react-aria-Popover [role="listbox"],.react-aria-Popover [role="dialog"]{{
  background-color:var(--bg-card)!important;color:var(--text-primary)!important;border-color:var(--tw-line)!important}}
[role="listbox"] [role="option"]{{color:var(--text-primary)!important}}
[role="listbox"] [role="option"]:is([data-focused],[data-hovered],[data-selected],[aria-selected="true"]){{
  background-color:color-mix(in srgb,var(--text-primary) 12%,transparent)!important}}
[data-testid="stRadioOption"]:not(:has(input:checked))>div>div:first-child:not([data-testid]){{
  background-color:var(--bg-card)!important;border-color:var(--tw-line-hover)!important}}
[data-testid="stMarkdownContainer"] code,[data-testid="stCaptionContainer"] code{{
  background-color:color-mix(in srgb,var(--text-primary) 9%,transparent);color:var(--text-primary)}}
[data-testid="stNumberInputStepDown"],[data-testid="stNumberInputStepUp"]{{background-color:var(--bg-card)!important;
  color:var(--text-primary)!important}}
[data-baseweb="popover"] :is(ul,[role="listbox"],[data-baseweb="menu"],[data-baseweb="calendar"]){{
  background-color:var(--bg-card)!important;color:var(--text-primary)!important}}
[data-baseweb="popover"] li{{color:var(--text-primary)!important}}
[data-testid="stBaseButton-secondary"],[data-testid="stBaseButton-secondaryFormSubmit"]{{
  background-color:var(--bg-card);color:var(--text-primary);border-color:var(--tw-line)}}
[data-testid="stBaseButton-primary"],[data-testid="stBaseButton-primaryFormSubmit"]{{background-color:var(--accent-color)!important;
  border-color:var(--accent-color)!important;color:var(--accent-text)!important}}
[data-testid="stBaseButton-primary"] :is(p,span,div),[data-testid="stBaseButton-primaryFormSubmit"] :is(p,span,div){{
  color:var(--accent-text)!important}}
[data-testid="stBaseButton-primary"],[data-testid="stBaseButton-primaryFormSubmit"],
[data-testid="stBaseButton-primary"] p,[data-testid="stBaseButton-primaryFormSubmit"] p{{font-weight:700}}
[class*="st-key-tw_card"] .tw-tile{{background-color:var(--bg-main)}}
.st-key-tw_nav [data-testid="stRadioOption"][data-selected]::before,
.st-key-tw_nav [data-testid="stRadioOption"]:has(input:checked)::before{{background:var(--accent-color);
  box-shadow:0 0 10px var(--accent-color)}}
[class*="st-key-tw_wl_on_"]{{border-color:color-mix(in srgb,var(--accent-color) 55%,transparent);
  box-shadow:inset 3px 0 0 var(--accent-color),var(--tw-shadow)}}
[data-testid="stTab"][data-selected] .react-aria-SelectionIndicator{{
  box-shadow:0 0 0 1px color-mix(in srgb,var(--accent-color) 45%,transparent),0 0 14px -4px var(--accent-color)!important}}
@media (hover:hover) and (pointer:fine){{
  [data-testid="stBaseButton-secondary"]:hover,[data-testid="stBaseButton-secondaryFormSubmit"]:hover{{
    background-color:var(--tw-surface-hover);border-color:var(--tw-line-hover)}}
  [data-testid="stBaseButton-primary"]:hover,[data-testid="stBaseButton-primaryFormSubmit"]:hover{{
    box-shadow:0 0 0 3px color-mix(in srgb,var(--accent-color) 28%,transparent),0 6px 16px -8px var(--accent-color)!important}}}}
</style>"""


def show_chart(fig, **kw) -> None:
    """所有 Plotly 圖表統一走這裡：圖表底色透明、融入外層卡片容器（CSS：卡片底色＋微光邊框＋12px 圓角），
    文字、格線與滑鼠提示框跟著目前配色，避免深色頁面出現白色圖表方塊或看不清的文字。
    K 線、損益等紅漲綠跌顏色由各圖表自行指定，不受影響。"""
    pal = ui_palette()
    grid = "rgba(255,255,255,0.08)" if pal["dark"] else "rgba(15,23,42,0.08)"
    fig.update_layout(paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)", font_color=pal["text"],
                      title_font_color=pal["text"], legend_font_color=pal["text"], legend_bgcolor="rgba(0,0,0,0)",
                      hoverlabel=dict(bgcolor=pal["card"], bordercolor=grid, font_color=pal["text"]))
    fig.update_xaxes(gridcolor=grid, zerolinecolor=grid, linecolor=grid, tickfont_color=pal["text"],
                     title_font_color=pal["text"])
    fig.update_yaxes(gridcolor=grid, zerolinecolor=grid, linecolor=grid, tickfont_color=pal["text"],
                     title_font_color=pal["text"])
    st.plotly_chart(fig, **kw)


TONE_LABEL = {"bull": "偏多", "bear": "偏空", "flat": "中性"}


def tone_of(v) -> str:
    """數值 → 多空色調（台股慣例：正數紅＝偏多、負數綠＝偏空、0 或無資料＝中性金）。"""
    try:
        return "bull" if v > 0 else "bear" if v < 0 else "flat"
    except TypeError:
        return "flat"


def tcls(tone: str) -> str:
    return {"bull": "tw-up", "bear": "tw-down"}.get(tone, "tw-flat")


def esc(v) -> str:
    return html.escape(str(v))


def tw_chip(text: str, tone: str) -> str:
    return f"<span class='tw-chip {tcls(tone)}'>{text}</span>"


def tw_badge(text: str, tone: str) -> str:
    return f"<span class='tw-badge {tone}'>{text}</span>"


def kv(label: str, value: str, sub: str = "") -> str:
    """儀表卡內的「標籤……數值」列（label、sub 由呼叫端確保為固定字串或已跳脫）。"""
    return (f"<div class='tw-kv'><span>{label}</span><span>{value}"
            + (f"<small>{sub}</small>" if sub else "") + "</span></div>")


def tile(title: str, body: str, tone: str | None = None, cls: str = "", foot: str = "") -> str:
    """便當盒卡片：tone＝bull／bear／flat 時頂部顯示 3px 狀態光條與多空標籤。"""
    head = (f"<div class='tw-tile-head'><span>{title}</span>"
            + (f"<span class='tw-tone {tone}'>{TONE_LABEL[tone]}</span>" if tone else "") + "</div>") if title else ""
    return (f"<div class='tw-tile {cls}'" + (f" data-tone='{tone}'" if tone else "") + f">{head}{body}"
            + (f"<div class='tw-foot'>{foot}</div>" if foot else "") + "</div>")


def bento(tiles: list[str], cols: int = 4, cls: str = "") -> str:
    return f"<div class='tw-bento c{cols} {cls}'>{''.join(tiles)}</div>"


def signed_html(v, unit: str = "", fmt: str = "{:+,}") -> str:
    if v is None:
        return "<b class='tw-num tw-flat'>—</b>"
    return f"<b class='tw-num {tcls(tone_of(v))}'>{fmt.format(v)}{unit}</b>"


def arrow_of(v) -> str:
    return "▲" if v > 0 else "▼" if v < 0 else "－"


def card_title(text: str) -> None:
    st.markdown(f"<div class='tw-card-title'>{text}</div>", unsafe_allow_html=True)


def tw_signed_color(v) -> str:
    """表格數字：正數紅、負數綠（台股慣例），0 與空值不上色。"""
    try:
        if v is None or pd.isna(v) or v == 0:
            return ""
    except (TypeError, ValueError):
        return ""
    return f"color:{UP_COLOR}" if v > 0 else f"color:{DOWN_COLOR}"


# =====================================================================
# 自選股清單
# =====================================================================
def normalize_symbol(raw: str) -> str:
    """去空白、轉大寫；只打數字時自動補 .TW。"""
    s = (raw or "").strip().upper()
    return f"{s}.TW" if s and "." not in s else s


@st.cache_data(ttl=3600, max_entries=20, show_spinner=False)
def has_price_data(symbol: str) -> bool:
    try:
        return not yf.Ticker(symbol).history(period="5d").empty
    except Exception:
        return False


def parse_watchlist(raw: str) -> list[str]:
    wl = [normalize_symbol(s) for s in raw.split(",")]
    return [s for s in dict.fromkeys(wl) if SYMBOL_RE.match(s)]


def parse_positions(raw: str | None) -> dict[str, dict]:
    """網址 pos 參數「代號:股數:買入均價,…」→ {代號: {"shares": 股數, "cost": 均價}}；格式錯誤的項目略過。"""
    out: dict[str, dict] = {}
    for item in (raw or "").split(","):
        parts = item.strip().split(":")
        if len(parts) != 3:
            continue
        sym = normalize_symbol(parts[0])
        try:
            shares, cost = int(float(parts[1])), float(parts[2])
        except ValueError:
            continue
        if SYMBOL_RE.match(sym) and 0 < shares <= 10**9 and 0 < cost < 10**6:
            out[sym] = {"shares": shares, "cost": cost}
    return out


def format_positions(pos: dict[str, dict]) -> str:
    fmt = lambda x: f"{x:.4f}".rstrip("0").rstrip(".")  # noqa: E731
    return ",".join(f"{s}:{p['shares']}:{fmt(p['cost'])}" for s, p in pos.items())


def set_positions(pos: dict[str, dict]) -> None:
    """更新持倉並清掉側邊欄輸入框的舊值（下次顯示時由新持倉重新帶入）；持倉股票自動加入自選股。"""
    st.session_state.positions = pos
    for k in [k for k in st.session_state if str(k).startswith(("pos_sh_", "pos_px_"))]:
        del st.session_state[k]
    for sym in pos:
        if sym not in st.session_state.watchlist:
            st.session_state.watchlist.append(sym)


def parse_cash(raw) -> int:
    try:
        v = int(float(str(raw)))
    except (ValueError, TypeError):
        return 0
    return v if 0 <= v <= 10**11 else 0


def set_cash(raw) -> None:
    st.session_state.cash = parse_cash(raw)
    st.session_state.pop("cash_in", None)


def on_cash_change() -> None:
    st.session_state.cash = parse_cash(st.session_state.cash_in)


def set_budget(raw) -> None:
    v = parse_cash(raw)
    st.session_state.budget = v if v >= 1000 else DEFAULT_BUDGET
    st.session_state.pop("budget_in", None)


def on_budget_change() -> None:
    st.session_state.budget = max(1000, parse_cash(st.session_state.budget_in))


def start_budget_plan() -> None:
    """側邊欄「幫我規劃這筆資金怎麼買」：跳到預算選股頁並自動執行海選。"""
    st.session_state.nav_page = PAGE_BUDGET
    st.session_state.budget_run = True


def init_watchlist() -> None:
    """第一次載入時，從網址參數 ?wl=...&pos=...&s=... 還原自選股、持倉與目前查看的股票。
    網址沒有 wl 參數時先用預設清單，再由 sync_watchlist_storage() 從瀏覽器 localStorage 還原。"""
    if "watchlist" not in st.session_state:
        raw = st.query_params.get("wl")
        st.session_state.wl_from_default = raw is None
        st.session_state.watchlist = list(DEFAULT_WATCHLIST) if raw is None else parse_watchlist(raw)
        set_positions(parse_positions(st.query_params.get("pos")))
    if "broker_code" not in st.session_state:  # 網址 ?broker=代號（自訂時另有 bfee=折數:低消）
        st.session_state.broker_from_url = "broker" in st.query_params
        init_broker(st.query_params.get("broker"), st.query_params.get("bfee"))
    if "cash" not in st.session_state:  # 網址 ?cash=可用現金
        st.session_state.cash_from_url = "cash" in st.query_params
        set_cash(st.query_params.get("cash"))
    if "budget" not in st.session_state:  # 網址 ?budget=預算；沒有時用可用現金或預設 10,000 元
        st.session_state.budget_from_url = "budget" in st.query_params
        set_budget(st.query_params.get("budget") or st.session_state.cash or DEFAULT_BUDGET)
    if "symbol_input" not in st.session_state:
        start = normalize_symbol(st.query_params.get("s", ""))
        st.session_state.symbol_input = start or (st.session_state.watchlist or ["2330.TW"])[0]
    if "nav_page" not in st.session_state:  # 網址 ?p=home|scan|plan|board|stock|manual 還原上次所在頁面；預設首頁
        by_param = {v: k for k, v in PAGE_PARAM.items()}
        st.session_state.nav_page = by_param.get(st.query_params.get("p", ""), PAGE_HOME)


# 瀏覽器 localStorage 備份：網址參數消失（從 Streamlit Cloud 主頁進入、重新部署、休眠喚醒）時也能還原清單。
# JS 每個工作階段（nonce）回報一次已存的清單；Python 完成還原後才開始把清單寫回瀏覽器，避免預設清單蓋掉舊資料。
_WL_STORE_JS = """
export default function(component) {
  const { data, setStateValue } = component;
  const KEY = "tw_stock_dashboard_watchlist";
  if (!data) return;
  let stored = null;
  try { stored = window.localStorage.getItem(KEY); } catch (e) {}
  if (window.__twWlNonce !== data.nonce) {
    window.__twWlNonce = data.nonce;
    setStateValue("saved", stored === null ? "__none__" : stored);
  }
  if (typeof data.save === "string" && data.save !== stored) {
    try { window.localStorage.setItem(KEY, data.save); } catch (e) {}
  }
}
"""
_wl_store = st.components.v2.component("tw_watchlist_store", js=_WL_STORE_JS)


def apply_stored_watchlist(saved: str | None) -> bool:
    """處理瀏覽器回報的已存清單。回傳 True 代表剛完成同步（需要重跑一次以寫回瀏覽器）。"""
    if st.session_state.get("wl_synced") or saved is None:
        return False
    st.session_state.wl_synced = True
    data = {}
    if saved != "__none__" and saved.startswith("{"):  # 新格式 {"wl", "pos", "broker", "bfee"}；舊格式只有逗號清單
        try:
            data = json.loads(saved)
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
    if data.get("broker") and not st.session_state.get("broker_from_url"):
        init_broker(str(data["broker"]), data.get("bfee"))
    if data.get("cash") and not st.session_state.get("cash_from_url"):
        set_cash(data["cash"])
    if data.get("budget") and not st.session_state.get("budget_from_url"):
        set_budget(data["budget"])
    if saved != "__none__" and st.session_state.get("wl_from_default"):
        if saved.startswith("{"):
            wl_raw, pos_raw = str(data.get("wl", "")), str(data.get("pos", ""))
        else:
            wl_raw, pos_raw = saved, ""
        st.session_state.watchlist = parse_watchlist(wl_raw)
        set_positions(parse_positions(pos_raw))
        if st.session_state.watchlist:
            n_pos = len(st.session_state.positions)
            flash("success", f"已從瀏覽器還原 {len(st.session_state.watchlist)} 檔自選股"
                             + (f"與 {n_pos} 筆持倉" if n_pos else "") + "。")
    return True


def sync_watchlist_storage() -> None:
    if "wl_nonce" not in st.session_state:
        import uuid
        st.session_state.wl_nonce = uuid.uuid4().hex
    try:  # 瀏覽器回報的已存清單在本輪開始前就已存在 session_state：先還原，不必再整頁重跑一次
        prev = st.session_state.get("wl_store")
        apply_stored_watchlist(prev.get("saved") if prev else None)
    except Exception:  # noqa: BLE001
        pass
    synced = st.session_state.get("wl_synced", False)
    res = _wl_store(
        key="wl_store",
        data={"nonce": st.session_state.wl_nonce,
              "save": json.dumps({"wl": ",".join(st.session_state.watchlist),
                                  "pos": format_positions(st.session_state.positions),
                                  "broker": st.session_state.broker_code,
                                  "bfee": custom_fee_param(),
                                  "cash": st.session_state.cash,
                                  "budget": st.session_state.budget}) if synced else None},
        default={"saved": None},
        on_saved_change=lambda: None,
    )
    if apply_stored_watchlist(getattr(res, "saved", None)):
        st.rerun()


def flash(kind: str, text: str) -> None:
    st.session_state.wl_msg = (kind, text)


def view_stock(symbol: str) -> None:
    """設定為當前分析股票，並跳轉到個股深度分析工作區的第一個子分頁。"""
    st.session_state.symbol_input = symbol
    go_stock_page()


def go_stock_page() -> None:
    st.session_state.nav_page = PAGE_STOCK
    st.session_state.stock_tab = STOCK_TABS[0]


def remove_stock(symbol: str) -> None:
    if symbol in st.session_state.watchlist:
        st.session_state.watchlist.remove(symbol)
        had_pos = symbol in st.session_state.positions
        set_positions({s: p for s, p in st.session_state.positions.items() if s != symbol})
        flash("info", f"已將 {symbol} 從自選股移除" + ("，並一併刪除它的持倉紀錄。" if had_pos else "。"))


POS_MODES = ["🟢 買入（加碼攤平）", "🔴 賣出（減碼／清倉）", "⚙️ 直接校準（手動設定）"]
SEG_TONES = (("買入", "buy"), ("賣出", "sell"), ("校準", "cal"))  # 分段按鈕：短名＋顏色類別（綠買／紅賣／金校準）


def _set_mode(key: str, value: str) -> None:
    st.session_state[key] = value


def mode_switch(key: str, modes: list[str], prefix: str) -> str:
    """取代 st.radio 的彩色分段按鈕；選中者為 primary（買入綠、賣出紅、校準琥珀金）。回傳目前模式。"""
    cur = st.session_state.get(key)
    if cur not in modes:
        cur = st.session_state[key] = modes[0]
    cols = st.columns(len(modes), gap="xxsmall")
    for col, m, (label, tone) in zip(cols, modes, SEG_TONES):
        col.button(label, key=f"seg_{tone}_{prefix}", type="primary" if m == cur else "secondary",
                   width="stretch", on_click=_set_mode, args=(key, m))
    return cur


def trade_msg(prefix: str, kind: str, text: str) -> None:
    st.session_state.trade_msg = (prefix, kind, text)
    st.toast(text, icon="✅" if kind == "success" else "⚠️")


def fill_price(key: str, symbol: str, kind: str) -> None:
    """記帳表單「🎯 帶入即時價／💰 帶入成本價」：只填入大於 0 的有效價格，抓不到時保留原值並提示。"""
    price = None
    try:
        if kind == "live":
            price = (mis_quotes([symbol]).get(symbol) or {}).get("price") or \
                (batch_quotes(quote_key([symbol])).get(symbol) or {}).get("close")
        else:
            price = (st.session_state.positions.get(symbol) or {}).get("cost")
        price = float(price) if price is not None else None
    except Exception:  # noqa: BLE001
        price = None
    if price and price > 0 and math.isfinite(price):
        st.session_state[key] = round(min(price, 999999.0), 2)
    else:
        st.toast("⚠️ 暫時抓不到即時價" if kind == "live" else "⚠️ 這檔沒有持倉成本可帶入")


def fill_all_shares(key: str, symbol: str) -> None:
    """「一鍵填入全部股數」：賣出股數＝目前持有股數。"""
    st.session_state[key] = int(st.session_state.positions.get(symbol, {}).get("shares", 0))


def record_trade(prefix: str, side: str, symbol: str) -> None:
    """確認買入／賣出記帳：重算持倉與可用現金，並立即寫回網址、瀏覽器與雲端。"""
    ss, k = st.session_state, f"{prefix}_{side}"
    n, price = int(ss.get(f"{k}_n") or 0), float(ss.get(f"{k}_px") or 0)
    use_cash = bool(ss.get(f"{k}_cash", True))
    if n <= 0 or price <= 0:
        trade_msg(prefix, "error", "股數與成交單價都必須大於 0。")
        return
    rule, pos, name = fee_rule(), dict(ss.positions), load_name(symbol)
    if side == "buy":
        r = trade_buy(pos.get(symbol), n, price, rule)
        if r["shares"] > 10**9 or r["cost"] >= 10**6:
            trade_msg(prefix, "error", "股數或均價超出可記錄範圍，請確認輸入。")
            return
        pos[symbol] = {"shares": r["shares"], "cost": r["cost"]}
        set_positions(pos)
        text = (f"已記錄買入 {name} {n:,} 股 @ {price:,.2f}（含手續費 {r['fee']:,} 元，共 {r['total']:,} 元）；"
                f"目前持有 {r['shares']:,} 股、新均價 {r['cost']:,.2f} 元。")
        kind = "success"
        if use_cash:
            short = r["total"] - int(ss.cash)
            set_cash(max(0, int(ss.cash) - r["total"]))
            text += f"可用現金扣除 {r['total']:,} 元。"
            if short > 0:
                kind = "warning"
                text += f"⚠️ 可用現金不足 {short:,} 元，已照常記帳並將可用現金歸零。"
    else:
        held = int(pos.get(symbol, {}).get("shares", 0))
        if held <= 0:
            trade_msg(prefix, "error", f"{name} 目前沒有持倉，無法賣出。")
            return
        if n > held:
            trade_msg(prefix, "error", f"賣出股數 {n:,} 股超過目前持有的 {held:,} 股。")
            return
        cost = float(pos[symbol]["cost"])
        r = trade_sell(symbol, cost, n, price, rule)
        if n == held:
            del pos[symbol]
        else:
            pos[symbol] = {"shares": held - n, "cost": cost}  # 剩餘部位維持原均價
        set_positions(pos)
        text = (f"已記錄賣出 {name} {n:,} 股 @ {price:,.2f}：淨入帳 {r['net_in']:,} 元"
                f"（手續費 {r['fee']:,}＋證交稅 {r['tax']:,}），**已實現淨損益 {r['pnl']:+,} 元（{r['pct']:+.2f}%）**"
                + (f"，次月另退傭約 {r['rebate']:,} 元" if r["rebate"] else "")
                + (f"；剩餘 {held - n:,} 股、均價 {cost:,.2f} 元。" if n < held else "；已全部賣出並移除此持倉。"))
        kind = "success"
        if use_cash:
            set_cash(int(ss.cash) + r["net_in"])
            text += f"可用現金加回 {r['net_in']:,} 元。"
    for x in ("n", "px"):
        ss.pop(f"{k}_{x}", None)
    trade_msg(prefix, kind, text)
    cloud_save()  # 已登入 Google 帳號時立即寫入 Supabase（每日盤後戰報讀取的也是這份）


def render_trade_panel(prefix: str, side: str, symbols: list[str] | None = None, fixed: str | None = None,
                       price_hint: float | None = None) -> None:
    """買入／賣出記帳表單（側邊欄與個股頁共用）；fixed 為個股頁目前的股票。"""
    ss, buy, k = st.session_state, side == "buy", f"{prefix}_{side}"
    if fixed:
        sym = fixed
    else:
        choices = list(symbols or []) if buy else [s for s in (symbols or []) if s in ss.positions]
        if not choices:
            st.caption("目前沒有持倉可以賣出。")
            return
        sym = st.selectbox("股票", choices, key=f"{k}_sym", format_func=lambda x: f"{load_name(x)}（{x}）")
    p = ss.positions.get(sym)
    if p:
        st.caption(f"目前持有 **{int(p['shares']):,} 股**・均價 {float(p['cost']):,.2f} 元")
    elif not buy:
        st.caption(f"{load_name(sym)} 目前沒有持倉，無法賣出。")
        return
    else:
        st.caption("目前沒有持倉，買入後會新增這筆持倉。")
    if price_hint and f"{k}_px" not in ss:
        ss[f"{k}_px"] = round(float(price_hint), 2)
    tax = "0.1%" if sym.split(".")[0].startswith("00") else "0.3%"
    with st.form(f"{k}_form", border=False):
        c1, c2 = st.columns(2)
        c1.number_input("買入股數" if buy else "賣出股數", key=f"{k}_n", min_value=0, max_value=10**9, step=1000,
                        help="1000 股 = 1 張；零股直接輸入股數。")
        c2.number_input(f"{'買入' if buy else '賣出'}成交單價（元）", key=f"{k}_px", min_value=0.0, max_value=999999.0,
                        step=0.5, format="%.2f")
        f1, f2 = (st.container(), st.container()) if prefix == "sb" else st.columns(2)
        f1.form_submit_button("🎯 帶入即時價", on_click=fill_price, args=(f"{k}_px", sym, "live"), width="stretch",
                              help="填入證交所 MIS 即時成交價（查無時用最新收盤）")
        f2.form_submit_button("💰 帶入成本價", on_click=fill_price, args=(f"{k}_px", sym, "cost"), width="stretch",
                              disabled=not p, help="填入目前持倉均價（沒有持倉時無法使用）")
        st.checkbox("同時從可用現金扣除買入總金額（含所選券商手續費）" if buy
                    else f"將賣出淨入帳金額（已扣手續費與 {tax} 證交稅）加回可用現金", value=True, key=f"{k}_cash")
        if buy:
            st.form_submit_button("確認買入記帳", on_click=record_trade, args=(prefix, side, sym),
                                  type="primary", width="stretch", key=f"{k}_submit_buy")
        else:
            # 側邊欄太窄：兩顆按鈕改為上下排列，避免「一鍵填入全部股數」被裁切；個股頁維持左右並排
            b1, b2 = (st.container(), st.container()) if prefix == "sb" else st.columns([1, 1.4])
            b1.form_submit_button("一鍵填入全部股數", on_click=fill_all_shares, args=(f"{k}_n", sym), width="stretch")
            b2.form_submit_button("確認賣出記帳", on_click=record_trade, args=(prefix, side, sym),
                                  type="primary", width="stretch", key=f"{k}_submit_sell")
    st.caption(fee_rule_caption(None if buy else (TAX_ETF if tax == "0.1%" else TAX_STOCK)))


def show_trade_msg(prefix: str) -> None:
    m = st.session_state.get("trade_msg")
    if m and m[0] == prefix:
        st.session_state.pop("trade_msg")
        getattr(st, m[1])(m[2])


def render_quick_trade(symbol: str, price: float) -> None:
    """個股頁「⚡ 快速記錄一筆買入／賣出」。"""
    prefix = f"sp_{symbol}"
    has_msg = (st.session_state.get("trade_msg") or ("",))[0] == prefix
    with st.expander("⚡ 快速記錄一筆買入 / 賣出", expanded=has_msg):
        show_trade_msg(prefix)
        side = mode_switch("sp_side", POS_MODES[:2], "sp")
        render_trade_panel(prefix, "buy" if side == POS_MODES[0] else "sell", fixed=symbol, price_hint=price)


def save_positions() -> None:
    """「💰 編輯持倉成本」表單送出：股數 > 0 且均價 > 0 才記錄；股數 0 代表沒有持倉。"""
    new, missing_cost = {}, []
    for sym in st.session_state.watchlist:
        shares = int(st.session_state.get(f"pos_sh_{sym}") or 0)
        cost = float(st.session_state.get(f"pos_px_{sym}") or 0)
        if shares > 0 and cost > 0:
            new[sym] = {"shares": shares, "cost": round(cost, 4)}
        elif shares > 0:
            missing_cost.append(sym)
    st.session_state.positions = new
    if missing_cost:
        flash("warning", f"{'、'.join(missing_cost)} 有股數但沒有買入均價，請補上均價後再儲存（其他持倉已儲存）。")
    else:
        flash("success", f"已儲存 {len(new)} 筆持倉。" if new else "已清除所有持倉。")


# 台股交易成本：手續費 0.1425% × 券商電子下單折數（整股／零股各有最低手續費）；
# 賣出證交稅：股票 0.3%、ETF（00 開頭）0.1%
FEE_RATE = 0.001425
TAX_STOCK, TAX_ETF = 0.003, 0.001

# 券商代號 → (顯示名稱, 折數 discount, 整股低消 min_fee_board, 零股低消 min_fee_odd, 當下直接折抵 instant)
# instant=False：成交時先預扣牌告 0.1425%，次月退還折讓金（多數券商）；True：成交當下直接以折扣後手續費收取
BROKERS: dict[str, tuple[str, float, int, int, bool]] = {
    "sinopac": ("永豐金證券（大戶投）", 0.20, 1, 1, False),
    "cathay": ("國泰證券", 0.28, 1, 1, True),
    "fubon": ("富邦證券", 0.18, 20, 1, False),
    "skis": ("新光證券（一般戶 2.8折）", 0.28, 20, 1, False),
    "skis_new": ("新光證券（新戶首年 0元）", 0.00, 0, 0, False),
    "pocket": ("口袋證券", 0.28, 1, 1, False),
    "kgi": ("凱基證券", 0.50, 20, 1, False),
    "yuanta": ("元大證券", 0.60, 20, 1, False),
    "esun_mega_capital": ("玉山 / 兆豐 / 群益（一般電子戶）", 0.50, 20, 1, False),
    "custom": ("⚙️ 自訂折數與低消", 1.00, 20, 1, False),
}
DEFAULT_BROKER = "sinopac"


def parse_custom_fee(raw: str | None) -> tuple[float, int] | None:
    """網址參數 bfee=折數:低消（例如 0.3:20）。"""
    try:
        d, m = str(raw).split(":", 1)
        d, m = float(d), int(float(m))
    except (ValueError, TypeError):
        return None
    return (round(d, 4), m) if 0 <= d <= 1 and 0 <= m <= 1000 else None


def init_broker(code: str | None = None, custom: str | None = None) -> None:
    """設定目前券商（canonical 狀態放在 broker_code / broker_disc / broker_min，不受 widget 清除影響）。"""
    st.session_state.broker_code = code if code in BROKERS else DEFAULT_BROKER
    disc, mn = parse_custom_fee(custom) or (0.28, 20)
    st.session_state.broker_disc, st.session_state.broker_min = disc, mn
    for k in ("broker_sel", "broker_disc_in", "broker_min_in"):
        st.session_state.pop(k, None)


def fee_rule() -> dict:
    code = st.session_state.get("broker_code", DEFAULT_BROKER)
    label, disc, mn_board, mn_odd, instant = BROKERS.get(code, BROKERS[DEFAULT_BROKER])
    if code == "custom":
        label = "自訂"
        disc = float(st.session_state.get("broker_disc", 0.28))
        mn_board = mn_odd = int(st.session_state.get("broker_min", 20))
    return {"code": code, "label": label, "discount": disc, "min_board": mn_board, "min_odd": mn_odd,
            "instant": instant}


def custom_fee_param() -> str | None:
    if st.session_state.get("broker_code") != "custom":
        return None
    return f"{float(st.session_state.broker_disc):g}:{int(st.session_state.broker_min)}"


def on_broker_change() -> None:
    st.session_state.broker_code = st.session_state.broker_sel


def on_custom_fee_change() -> None:
    st.session_state.broker_disc = round(float(st.session_state.broker_disc_in), 4)
    st.session_state.broker_min = int(st.session_state.broker_min_in)


def fee_rule_key() -> tuple:
    r = fee_rule()
    return (r["code"], r["discount"], r["min_board"], r["min_odd"])


def discount_text(disc: float) -> str:
    return "免手續費（0 折）" if disc == 0 else "無折扣" if disc >= 1 else f"{disc * 10:.1f} 折"


def min_fee_text(r: dict, shares: int | None = None) -> str:
    if shares is not None:
        return f"{'整股' if shares >= 1000 else '零股'}低消 {r['min_board'] if shares >= 1000 else r['min_odd']} 元"
    if r["min_board"] == r["min_odd"]:
        return f"低消 {r['min_board']} 元"
    return f"整股低消 {r['min_board']} 元／零股低消 {r['min_odd']} 元"


def fee_rule_caption(tax_rate: float | None = None, shares: int | None = None) -> str:
    r = fee_rule()
    tax = f"{tax_rate * 100:.1f}%" if tax_rate is not None else "0.3%（ETF 0.1%）"
    return (f"🏦 已自動套用【{r['label']}】費率：電子下單 {discount_text(r['discount'])}、"
            f"{min_fee_text(r, shares)}＋賣出證交稅 {tax}")


def _round(x: float) -> int:  # 四捨五入（避免 Python round 的銀行家捨入）
    return int(math.floor(x + 0.5))


def _floor(x: float) -> int:  # 無條件捨去（加極小值，避免 1425.0 算成 1424.9999 的浮點誤差）
    return int(math.floor(x + 1e-6))


def calc_position(symbol: str, shares: int, cost: float, price: float, rule: dict | None = None) -> dict:
    """與券商 APP（如永豐大戶投）一致的帳面損益：
    - 買入均價已含買進手續費 → 總投入成本 = round(股數 × 均價)，不再另扣買進手續費
    - 賣出手續費先以牌告 0.1425% 預扣（無條件捨去、套用低消），折讓金次月退還；
      「當下直接折抵」的券商（如國泰）則直接以折抵後手續費計算
    - 證交稅無條件捨去：股票 0.3%、ETF（00 開頭）0.1%"""
    rule = rule or fee_rule()
    disc, instant = rule["discount"], rule.get("instant", False)
    tax_rate = TAX_ETF if symbol.split(".")[0].startswith("00") else TAX_STOCK
    min_fee = rule["min_board"] if shares >= 1000 else rule["min_odd"]  # < 1000 股套用零股低消

    total_cost = _round(shares * cost)
    market_value = round(shares * price, 2)
    if instant:
        sell_fee = 0 if disc == 0 else max(min_fee, _floor(market_value * FEE_RATE * disc))
        rebate, fee_rate = 0, FEE_RATE * disc
    else:
        sell_fee = max(min_fee, _floor(market_value * FEE_RATE))
        rebate, fee_rate = _floor(sell_fee * (1 - disc)), FEE_RATE
    tax = _floor(market_value * tax_rate)
    gross = market_value - total_cost
    net = market_value - total_cost - sell_fee - tax  # APP 帳面預估淨損益
    return {
        "shares": shares, "cost": cost, "price": price, "tax_rate": tax_rate,
        "broker": rule["label"], "discount": disc, "min_fee": min_fee, "instant": instant,
        "total_cost": total_cost, "market_value": market_value,
        "sell_fee": sell_fee, "tax": tax, "rebate": rebate,
        "gross": gross, "gross_pct": gross / total_cost * 100,
        "net": net, "net_pct": net / total_cost * 100,  # APP 帳面報酬率
        "net_rebate": net + rebate,
        "breakeven": total_cost / (shares * (1 - fee_rate - tax_rate)),
    }


def charged_fee(amount: float, odd: bool, rule: dict) -> int:
    """成交當下實際收取的手續費：次月退傭制先收牌告 0.1425%；當下折抵制直接收折扣後費用。"""
    if amount <= 0:
        return 0
    mn = rule["min_odd"] if odd else rule["min_board"]
    if rule.get("instant"):
        return 0 if rule["discount"] == 0 else max(mn, _floor(amount * FEE_RATE * rule["discount"]))
    return max(mn, _floor(amount * FEE_RATE))


def buy_cash_needed(n: int, price: float, rule: dict) -> tuple[int, int]:
    """買 n 股需要的現金（整股與零股分開下單、各自計算手續費），回傳 (總金額含手續費, 手續費)。"""
    lots, odd = divmod(n, 1000)
    fee = charged_fee(lots * 1000 * price, False, rule) + charged_fee(odd * price, True, rule)
    return _round(n * price) + fee, fee


def trade_buy(old: dict | None, n: int, price: float, rule: dict) -> dict:
    """買入記帳：整股與零股分開計算手續費（成交當下實收），新均價＝(原持有成本＋本筆含手續費總金額) ÷ 新股數，
    與券商 APP「均價已含買進手續費」的算法一致。"""
    total, fee = buy_cash_needed(n, price, rule)
    o_sh, o_cost = (int(old["shares"]), float(old["cost"])) if old else (0, 0.0)
    shares = o_sh + n
    return {"shares": shares, "cost": round((o_sh * o_cost + total) / shares, 4), "total": total, "fee": fee,
            "amount": _round(n * price)}


def trade_sell(symbol: str, cost: float, n: int, price: float, rule: dict) -> dict:
    """賣出記帳：成交金額 − 實收手續費（整股／零股分開、套用低消）− 證交稅（股票 0.3%／ETF 0.1%，無條件捨去）
    ＝ 淨入帳；已實現淨損益＝淨入帳 − 賣出股數 × 均價。次月退傭另計，不算進淨入帳。"""
    lots, odd = divmod(n, 1000)
    fees = [charged_fee(lots * 1000 * price, False, rule), charged_fee(odd * price, True, rule)]
    fee = sum(fees)
    rebate = 0 if rule.get("instant") else sum(_floor(f * (1 - rule["discount"])) for f in fees)
    tax_rate = TAX_ETF if symbol.split(".")[0].startswith("00") else TAX_STOCK
    amount, tax = _round(n * price), _floor(n * price * tax_rate)
    net_in = amount - fee - tax
    basis = _round(n * cost)
    pnl = net_in - basis
    return {"amount": amount, "fee": fee, "tax": tax, "tax_rate": tax_rate, "net_in": net_in, "basis": basis,
            "pnl": pnl, "pct": pnl / basis * 100 if basis else 0.0, "rebate": rebate}


def max_buy_shares(budget: float, price: float, rule: dict) -> int:
    """預算內（含手續費）最多可買幾股。"""
    if budget <= 0 or price <= 0:
        return 0
    n = int(budget // (price * (1 + FEE_RATE)))
    while n > 0 and buy_cash_needed(n, price, rule)[0] > budget:
        n -= 1
    while buy_cash_needed(n + 1, price, rule)[0] <= budget:
        n += 1
    return n


def fee_detail_text(c: dict, many: bool = False) -> str:
    """損益卡片下方的手續費明細小字。"""
    r = fee_rule()
    head = f"預估賣出{'' if c['instant'] else '牌告'}手續費 {c['sell_fee']:,} 元＋證交稅 {c['tax']:,} 元"
    if c["instant"]:
        tail = f"{r['label']} {discount_text(r['discount'])}當下直接折抵（已以折抵後手續費計算）"
    elif c["rebate"] > 0:
        tail = (f"{r['label']} {discount_text(r['discount'])}次月預計再退折讓約 {c['rebate']:,} 元"
                f"（含退傭實拿淨損益約 {c['net_rebate']:+,.0f} 元）")
    else:
        tail = f"{r['label']} 無折讓退還"
    return f"🧾 {'合計' if many else ''}{head}｜{tail}"


def pnl_color(v: float) -> str:
    return UP_COLOR if v > 0 else DOWN_COLOR if v < 0 else "#757575"


def lots_text(shares: int) -> str:
    lots, odd = divmod(shares, 1000)
    return f"{shares:,} 股（" + (f"{lots} 張" if lots else "") + (f"{'＋' if lots else ''}{odd} 股零股" if odd else "") + "）"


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
        flash("success", f"已加入 {sym} {load_name(sym)}")


def trend_light(score: int) -> tuple[str, str]:
    """多空燈號：偏多紅、偏空綠（台股習慣）。"""
    if score >= 55:
        return "🔴 偏多", UP_COLOR
    if score <= 45:
        return "🟢 偏空", DOWN_COLOR
    return "🟡 觀望", "#f9a825"


@st.cache_data(ttl=1800, max_entries=20, show_spinner=False)
def run_monte_carlo(symbol: str, close: pd.Series, support: float, resistance: float,
                    days: int, n_sims: int, zero_drift: bool):
    """只快取統計結果與畫圖用的精簡資料（約 40 KB），完整路徑矩陣算完即釋放。"""
    params = mc.estimate_params(close)
    mu = 0.0 if zero_drift else params["mu"]
    seed = mc.stable_seed(symbol, close.index[-1].date(), days, n_sims, zero_drift)
    paths = mc.simulate_gbm(float(close.iloc[-1]), mu, params["sigma"], days, n_sims, seed)
    summ = mc.summarize(paths, float(close.iloc[-1]), support, resistance, mu, params["sigma"])
    view = mc.compact_paths(paths)
    del paths
    return params, view, summ


def fan_chart(full: pd.DataFrame, view: dict, summ: dict) -> go.Figure:
    hist = full["Close"].iloc[-60:]
    q, sample = view["bands"], view["sample"]
    days = q.shape[1] - 1
    future = pd.bdate_range(hist.index[-1] + pd.Timedelta(days=1), periods=days)
    x = [hist.index[-1], *future]

    fig = go.Figure()
    # 隨機路徑淡線：合併成一條 trace（以 None 斷開）提升效能
    xs, ys = [], []
    for p in sample:
        xs += [*x, None]
        ys += [*p.tolist(), None]
    fig.add_trace(go.Scatter(x=xs, y=ys, mode="lines", name=f"{len(sample)} 條隨機路徑",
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


def final_hist_chart(final: np.ndarray, summ: dict) -> go.Figure:
    fig = go.Figure(go.Histogram(x=final, nbinsx=60, marker_color="rgba(30,136,229,0.6)",
                                 name="到期價格分佈"))
    for key, label, color in (("p10", "悲觀 P10", DOWN_COLOR), ("p50", "中位數", "#0d47a1"),
                              ("p90", "樂觀 P90", UP_COLOR)):
        fig.add_vline(x=summ[key], line_dash="dash", line_color=color,
                      annotation_text=f"{label} {summ[key]:,.0f}")
    fig.add_vline(x=summ["s0"], line_color="#212121", annotation_text="現價", annotation_position="bottom right")
    fig.update_layout(height=300, margin=dict(l=10, r=10, t=30, b=10), showlegend=False,
                      xaxis_title="到期價格", yaxis_title="路徑數")
    return fig


@st.cache_data(ttl=600, max_entries=20, show_spinner=False)
def batch_quotes(symbols: tuple[str, ...]) -> dict[str, dict]:
    """單次 yf.download 批次抓所有股票近 5 日日 K（threads=True，不逐檔請求），最新交易日以官方盤後覆蓋。
    回傳 {代號: {"close": 最新價, "prev": 前一交易日收盤或 None}}；抓不到的股票不會出現在結果中。"""
    if not symbols:
        return {}
    try:
        raw = yf.download(list(symbols), period="5d", group_by="ticker", auto_adjust=False,
                          threads=True, progress=False, timeout=4)
    except Exception:  # noqa: BLE001
        raw = pd.DataFrame()
    out = {}
    for s in symbols:
        try:
            d = raw[s][["Open", "High", "Low", "Close", "Volume"]].copy()
            d.index = d.index.tz_localize(None) if d.index.tz is not None else d.index
            d = with_official(d, s)
        except (KeyError, TypeError, AttributeError):
            d = pd.DataFrame()
        if not d.empty:
            out[s] = {"close": float(d["Close"].iloc[-1]),
                      "prev": float(d["Close"].iloc[-2]) if len(d) > 1 else None}
        elif q := official_daily().get(s):  # Yahoo 查無時只用官方最新收盤
            out[s] = {"close": float(q["Close"]), "prev": None}
    del raw
    return out


def quote_key(symbols) -> tuple[str, ...]:
    """批次報價的快取鍵：去重＋排序，同一組股票不論順序都共用一份快取。"""
    return tuple(sorted(set(symbols)))


def quick_calcs(positions: dict[str, dict]) -> dict[str, dict]:
    """持倉損益（批次報價版，只算抓得到股價的持股）：側邊欄資產水位用，不必逐檔下載 2 年日 K。"""
    q = batch_quotes(quote_key(positions))
    return {sym: calc_position(sym, p["shares"], p["cost"], q[sym]["close"])
            for sym, p in positions.items() if q.get(sym)}


def prefetch(calls) -> None:
    """平行預熱快取：把多個互不相依、內部只呼叫 @st.cache_data 函式的工作丟到執行緒池同時跑，
    主程式接著照原順序呼叫時就直接命中快取。任何失敗都忽略（主程式會自行降級）。"""
    calls = list(calls)
    if len(calls) < 2:
        return
    ctx = get_script_run_ctx()

    def run(fn):
        add_script_run_ctx(threading.current_thread(), ctx)
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass

    with ThreadPoolExecutor(max_workers=min(6, len(calls))) as ex:
        list(ex.map(run, calls))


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
        "ma20": float(last["MA20"]), "ma60": float(last["MA60"]),
        "support": float(full["Low"].iloc[-20:].min()), "resistance": float(full["High"].iloc[-20:].max()),
        "levels": risk_levels(full),
    }


def asset_level(period: str, calcs: dict[str, dict] | None = None) -> dict | None:
    """資產水位：持倉總市值 + 可用現金。兩者皆為 0 時回傳 None。"""
    if calcs is None:
        calcs = quick_calcs(st.session_state.positions)
    mv = sum(c["market_value"] for c in calcs.values())
    cash = st.session_state.get("cash", 0)
    total = mv + cash
    if total <= 0:
        return None
    stock_pct, cash_pct = mv / total * 100, cash / total * 100
    return {"mv": mv, "cash": cash, "total": total, "stock_pct": stock_pct, "cash_pct": cash_pct,
            "text": f"總資產 {total:,.0f} 元｜持股佔比 {stock_pct:.1f}%・現金水位 {cash_pct:.1f}%"}


# =====================================================================
# 全市場潛力股海選（官方 OpenAPI）
# =====================================================================
@st.cache_data(ttl=3600, max_entries=20, show_spinner=False)
def load_market_table() -> tuple[pd.DataFrame, list[str]]:
    """證交所＋櫃買中心盤後總表（股票＋ETF，尚未過濾成交量）。原始 JSON 讀完即釋放，只快取精簡表。"""
    raw = ms.fetch_market_raw()
    table, errors = ms.build_market_table(raw), raw["errors"]
    del raw
    return table, errors


@st.cache_data(ttl=1800, max_entries=20, show_spinner=False)
def load_histories(symbols: tuple[str, ...]) -> dict[str, pd.DataFrame]:
    """批次下載近 6 個月日 K（MA60 需要至少 60 根）。只保留 High、Low、Close、Volume 並轉成 float32
    （High／Low 用於止盈停損價位的 ATR 與高低點）。"""
    if not symbols:
        return {}
    raw = yf.download(list(symbols), period="6mo", group_by="ticker", auto_adjust=False,
                      threads=True, progress=False)
    out = {}
    for s in symbols:
        try:
            d = raw[s][["High", "Low", "Close", "Volume"]].copy()
            d.index = d.index.tz_localize(None) if d.index.tz is not None else d.index
            out[s] = with_official(d, s).astype("float32")
        except KeyError:
            continue
    del raw
    return out


def recent_news(code: str, name: str, limit: int = 3, days: int = 7) -> list[dict]:
    """Google News RSS 近 7 天、標題含名稱或代號的前 3 則（保留 RSS 相關度排序）。"""
    cutoff = datetime.now(timezone.utc) - pd.Timedelta(days=days)
    out = []
    for n in fetch_google_news(f"{name} {code} when:{days}d"):
        if not n["published"] or n["published"] < cutoff:
            continue
        if name not in n["title"] and code not in n["title"]:
            continue
        out.append({**n, "date": pd.Timestamp(n["published"]).tz_convert(TZ).strftime("%Y-%m-%d")})
        if len(out) >= limit:
            break
    return out


def run_market_screen(strategy: str, api_key: str) -> dict:
    """全市場 → 第一階段 20 檔 → 第二階段 Top 10 → 事實包 → AI 實證說明。"""
    from concurrent.futures import ThreadPoolExecutor

    status = st.status("全市場海選進行中…", expanded=True)
    status.write("① 讀取證交所＋櫃買中心盤後總表…")
    market, errors = load_market_table()
    if market.empty:
        status.update(label="官方資料讀取失敗", state="error")
        return {"error": f"無法取得官方盤後資料（{'、'.join(errors) or '未知錯誤'}），請稍後再試。"}
    common = market[market["code"].str.match(ms.COMMON_STOCK_RE)]
    liquid = ms.filter_common_liquid(market)
    status.write(f"② 普通股 {len(common):,} 檔 → 日成交量 ≥ {ms.MIN_LOTS:,} 張剩 {len(liquid):,} 檔，套用策略初篩…")
    cands, matched = ms.stage1(liquid, strategy)

    status.write(f"③ 第一階段前 {ms.STAGE1_SIZE} 檔抓取近 60 日 K 線，計算均線與 RSI…")
    primary = tuple(cands["symbol"].head(ms.STAGE1_SIZE))
    hist = load_histories(primary)
    status.write("③-2 讀取類股資金輪動（所屬類股 RS > 105 且資金占有率放大者加 5 分；讀不到則不加分）…")
    try:
        sectors = sector_map(fetch_sector_rotation())
    except Exception:  # noqa: BLE001
        sectors = {}
    top = ms.stage2(cands, hist, strategy, sectors=sectors)
    if len(top) < ms.TOP_N:  # K 線不足時依序遞補
        hist = {**hist, **load_histories(tuple(cands["symbol"].iloc[ms.STAGE1_SIZE:]))}
        top = ms.stage2(cands, hist, strategy, sectors=sectors)

    status.write("④ 為 Top 10 蒐集近 7 天新聞與產業背景（官方產業別＋主要經營業務優先，Yahoo 板塊與簡介備援），建立事實包…")
    try:
        company = load_company_profiles()
    except Exception as e:  # noqa: BLE001
        company = {}
        errors = [*errors, f"company_profiles: {type(e).__name__}"]

    def business(code: str) -> dict:
        try:
            return load_main_business(code)
        except Exception:
            return {}

    with ThreadPoolExecutor(max_workers=5) as pool:
        news_list = list(pool.map(lambda r: recent_news(r[0], r[1]), zip(top["code"], top["name"])))
        profiles = list(pool.map(fetch_fundamentals, top["symbol"]))
        businesses = list(pool.map(business, top["code"]))
    facts = [ms.fact_sheet(i, r, n, p, ms.official_profile(r["code"], company, b))
             for i, ((_, r), n, p, b) in enumerate(zip(top.iterrows(), news_list, profiles, businesses), 1)]

    ai, ai_error, ai_model = {}, None, None
    if api_key and facts:
        status.write(f"⑤ Gemini（{model}，塞車時自動切換備援模型）依事實包撰寫實證說明…")
        try:
            data = json.loads(call_gemini_with_fallback(ms.build_screen_prompt(strategy, facts),
                                                        ms.SCREEN_SYSTEM_PROMPT, json_mode=True, temperature=0.2))
            ai_model = st.session_state.get("gemini_last")
            ai = {str(s.get("code", "")).strip(): s for s in data.get("stocks", [])}
        except Exception as e:  # noqa: BLE001
            ai_error = f"{type(e).__name__}: {e}"
    status.update(label=f"海選完成：選出 {len(facts)} 檔", state="complete", expanded=False)
    return {
        "strategy": strategy,
        "date": str(liquid["date"].dropna().max()) if not liquid.empty else "",
        "funnel": [len(market), len(common), len(liquid), matched, len(primary), len(facts)],
        "stage1": cands.head(ms.STAGE1_SIZE),
        "facts": facts,
        "ai": ai,
        "ai_error": ai_error,
        "ai_model": ai_model,
        "errors": errors,
        "time": pd.Timestamp.now(tz=TZ).strftime("%m/%d %H:%M"),
    }


# =====================================================================
# 💰 預算智慧選股：A 組整張低價轉強股 ＋ B 組零股強勢股 → AI 3 套購買組合
# =====================================================================
BUDGET_STRATEGY = "📈 爆量轉強＋合理估值潛力股"
BUDGET_A_MIN_LOTS, BUDGET_B_MIN_LOTS = 500, 1000   # 排除冷門殭屍股：日成交量下限（張）
BUDGET_A_N, BUDGET_B_N, BUDGET_POOL = 5, 8, 20
BUDGET_SPLITS = (1.0, 0.6, 0.5, 0.4)


def budget_quote(price: float, budget: float, rule: dict) -> dict:
    """在不同預算比例下可買股數與含手續費金額（給 AI 參考，避免它自己算錯）。"""
    out = {}
    for frac in BUDGET_SPLITS:
        n = max_buy_shares(budget * frac, price, rule)
        need, fee = buy_cash_needed(n, price, rule) if n else (0, 0)
        out[f"{frac:.0%} 預算（{budget * frac:,.0f} 元）"] = (
            f"可買 {lots_text(n)}，花費 {need:,} 元（含手續費 {fee:,} 元）" if n else "買不起 1 股")
    return out


def exit_levels_fact(symbol: str, lv: dict, budget: float, rule: dict) -> dict:
    """事實包用的止盈／停損價位，並以全額預算買進後在各價位全數賣出的預估淨損益。"""
    out = {
        "第一止盈": f"{lv['t1']:,.2f}（{lv['t1_basis']}，距現價 {(lv['t1'] / lv['close'] - 1) * 100:+.1f}%）",
        "第二止盈": f"{lv['t2']:,.2f}（{lv['t2_basis']}，距現價 {(lv['t2'] / lv['close'] - 1) * 100:+.1f}%）",
        "移動停利MA5": round(lv["ma5"], 2), "移動停利MA20": round(lv["ma20"], 2),
        "停損防守": f"{lv['stop']:,.2f}（近 20 日支撐下方 3%，距現價 {(lv['stop'] / lv['close'] - 1) * 100:+.1f}%）",
        "賺賠比（賺:賠）": f"{lv['rr']:.2f} : 1" if lv["rr"] is not None else None,
        "ATR14": round(lv["atr"], 2),
    }
    n = max_buy_shares(budget, lv["close"], rule)
    if n:
        avg = buy_cash_needed(n, lv["close"], rule)[0] / n
        for label, key in (("第一止盈", "t1"), ("第二止盈", "t2"), ("停損防守", "stop")):
            r = exit_net(symbol, n, avg, lv[key])
            out[f"全額預算買 {n:,} 股後於{label}全數賣出預估淨損益"] = f"{r['net']:+,.0f} 元（{r['net_pct']:+.2f}%）"
    return out


def run_budget_screen(budget: int, api_key: str) -> dict:
    from concurrent.futures import ThreadPoolExecutor

    rule = fee_rule()
    status = st.status(f"預算 {budget:,} 元全市場海選中…", expanded=True)
    status.write("① 讀取證交所＋櫃買中心盤後總表（排除 ETF、權證與你已持有的股票）…")
    market, errors = load_market_table()
    if market.empty:
        status.update(label="官方資料讀取失敗", state="error")
        return {"error": f"無法取得官方盤後資料（{'、'.join(errors) or '未知錯誤'}），請稍後再試。"}
    held = set(st.session_state.positions)
    common = market[market["code"].str.match(ms.COMMON_STOCK_RE) & market["close"].notna() & (market["close"] > 0)
                    & market["pct"].notna() & ~market["symbol"].isin(held)]
    a_pool = common[(common["lots"] >= BUDGET_A_MIN_LOTS) & (common["close"] <= budget / 1000)]
    a_pool = a_pool.loc[a_pool["close"].map(lambda p: buy_cash_needed(1000, float(p), rule)[0] <= budget).astype(bool)]
    b_pool = common[(common["lots"] >= BUDGET_B_MIN_LOTS) & (common["close"] <= budget)]
    b_pool = b_pool.loc[b_pool["close"].map(lambda p: buy_cash_needed(1, float(p), rule)[0] <= budget).astype(bool)]
    status.write(f"② 普通股 {len(common):,} 檔 → A 組整張買得起（股價 ≤ {budget / 1000:,.2f} 元、"
                 f"成交 ≥ {BUDGET_A_MIN_LOTS} 張）{len(a_pool):,} 檔；B 組 1 股買得起（成交 ≥ {BUDGET_B_MIN_LOTS:,} 張）"
                 f"{len(b_pool):,} 檔")
    a_c = ms.budget_a_stage1(a_pool, BUDGET_POOL)
    b_c, _ = ms.stage1(b_pool, BUDGET_STRATEGY, BUDGET_POOL) if not b_pool.empty else (b_pool, 0)

    status.write("③ 抓取候選股近 60 日 K 線，計算均線、RSI、量比與技術分數…")
    syms = tuple(sorted(set(a_c["symbol"].head(BUDGET_POOL)) | set(b_c["symbol"].head(BUDGET_POOL))))
    hist = load_histories(syms)
    a_top = ms.stage2(a_c, hist, BUDGET_STRATEGY, BUDGET_POOL, BUDGET_A_N) if not a_c.empty else pd.DataFrame()
    if not b_c.empty and not a_top.empty:
        b_c = b_c[~b_c["symbol"].isin(a_top["symbol"])]
    b_top = ms.stage2(b_c, hist, BUDGET_STRATEGY, BUDGET_POOL, BUDGET_B_N) if not b_c.empty else pd.DataFrame()
    level_map = {s: risk_levels(hist.get(s)) for top in (a_top, b_top) if not top.empty for s in top["symbol"]}
    del hist

    status.write("④ 蒐集近 7 天新聞與官方產業別、主要經營業務…")
    try:
        company = load_company_profiles()
    except Exception as e:  # noqa: BLE001
        company = {}
        errors = [*errors, f"company_profiles: {type(e).__name__}"]

    def business(code: str) -> dict:
        try:
            return load_main_business(code)
        except Exception:
            return {}

    groups = {}
    for gname, top in (("A", a_top), ("B", b_top)):
        if top.empty:
            groups[gname] = []
            continue
        with ThreadPoolExecutor(max_workers=5) as pool:
            news_list = list(pool.map(lambda r: recent_news(r[0], r[1]), zip(top["code"], top["name"])))
            businesses = list(pool.map(business, top["code"]))
        items = []
        for i, ((_, r), n, b) in enumerate(zip(top.iterrows(), news_list, businesses), 1):
            fact = ms.fact_sheet(i, r, n, None, ms.official_profile(r["code"], company, b))
            for k in ("官方板塊", "細分產業", "公司簡介"):
                fact.pop(k, None)
            if fact.get("主要經營業務"):
                fact["主要經營業務"] = fact["主要經營業務"][:150]
            fact["組別"] = "A 組・整張低價轉強股" if gname == "A" else "B 組・零股強勢潛力股"
            if gname == "A":
                cost1, fee1 = buy_cash_needed(1000, float(r["close"]), rule)
                fact["買1整張含手續費"] = f"{cost1:,} 元（手續費 {fee1:,} 元）"
            fact["預算試算"] = budget_quote(float(r["close"]), budget, rule)
            if lv := level_map.get(r["symbol"]):
                fact["止盈停損參考"] = exit_levels_fact(r["symbol"], lv, budget, rule)
            items.append({"symbol": r["symbol"], "fact": fact, "levels": lv})
        groups[gname] = items

    ai_text, ai_error = None, None
    if api_key and (groups["A"] or groups["B"]):
        status.write(f"⑤ Gemini（{model}）依真實股價與新聞設計 3 套購買組合…")
        try:
            ai_text = call_gemini_with_fallback(build_budget_prompt(budget, rule, groups), BUDGET_SYSTEM,
                                                temperature=0.3)
        except Exception as e:  # noqa: BLE001
            ai_error = f"{type(e).__name__}: {e}"
    status.update(label=f"預算海選完成：A 組 {len(groups['A'])} 檔、B 組 {len(groups['B'])} 檔",
                  state="complete", expanded=False)
    return {
        "budget": budget, "fee_key": fee_rule_key(), "rule_label": rule["label"],
        "groups": groups, "ai_text": ai_text, "ai_error": ai_error, "errors": errors,
        "funnel": [len(common), len(a_pool), len(b_pool)],
        "date": str(common["date"].dropna().max()) if not common.empty else "",
        "time": pd.Timestamp.now(tz=TZ).strftime("%m/%d %H:%M"),
        "held": sorted(held),
    }


BUDGET_SYSTEM = """你是台灣股市的小資金配置顧問，任務是依使用者的可用預算，從程式海選出的候選股中設計可直接執行的購買清單。
嚴格規則：
- 一律使用繁體中文，用 Markdown 標題與表格呈現。
- 只能推薦事實包裡的股票；股價、本益比、均線、RSI、新聞標題都只能引用事實包中的數字與文字，禁止捏造或引用事實包以外的新聞、財報、目標價。
- 每個方案的總花費（含買進手續費）都不得超過可用預算；股數必須是整數，並寫成「X 張 Y 股」或「Y 股（零股）」。
- 可買股數與花費請優先直接引用事實包「預算試算」欄位的數字；若使用其他金額拆分，手續費依提供的券商規則計算（無條件捨去、套用低消，整股與零股分開計費）。
- 引用新聞時寫出事實包中的標題；沒有新聞的股票要明說「近 7 天無相關新聞，僅依量價與技術面」。
- 每檔推薦股票都要寫出「代號＋名稱」、建議買進價位（參考收盤價、MA5、MA20），以及完整的雙向風控：
  💰 分批止盈計畫（第一止盈價先了結幾成、剩餘部位以 MA5／MA20 移動停利、第二止盈價如何處理）與
  🛑 嚴格停損防線（跌破哪個價位或虧損幾 % 必須出場）；價位與預估淨損益請引用事實包「止盈停損參考」。
- 最後提醒：以上為資金配置情境分析，非投資建議，請依個人狀況自行判斷。"""


def build_budget_prompt(budget: int, rule: dict, groups: dict[str, list[dict]]) -> str:
    def dump(items):
        return json.dumps([{k: v for k, v in it["fact"].items() if v not in (None, "", [])} for it in items],
                          ensure_ascii=False, indent=1)

    fee_desc = (f"成交當下直接以 {discount_text(rule['discount'])} 計算手續費" if rule["instant"] else
                f"成交時先收牌告 0.1425%（無條件捨去），次月退還折讓（{discount_text(rule['discount'])}）")
    a_note = "" if groups["A"] else "（本次預算內沒有符合條件的整張低價轉強股，A 組為空）"
    return f"""【使用者可用預算】{budget:,} 元（只考慮全新標的，已排除使用者目前持有的股票）
【券商手續費規則】{rule['label']}：{fee_desc}、{min_fee_text(rule)}；手續費 = max(低消, 無條件捨去(成交金額 × 0.1425%)) ；買進不需證交稅，賣出證交稅 0.3%

【A 組：整張買得起的低價轉強股（股價 ≤ {budget / 1000:,.2f} 元、日成交 ≥ {BUDGET_A_MIN_LOTS} 張）】{a_note}
{dump(groups['A'])}

【B 組：1 股就買得起的全市場強勢潛力股（適合零股配置、日成交 ≥ {BUDGET_B_MIN_LOTS:,} 張）】
{dump(groups['B'])}

請設計 3 套總花費不超過 {budget:,} 元的購買組合。每套方案的每一檔股票，表格或條列中都必須包含
「💰 分批止盈計畫」（例：觸及第一止盈 XX 元先賣 50%，剩餘改以 MA5 XX 元移動停利，第二止盈 XX 元出清）與
「🛑 停損防線」（跌破 XX 元或虧損 X% 出場），並寫出止盈／停損時的預估淨損益金額。依序輸出：

## 方案一：🎯 集中火力單押型
把預算集中在 1 檔目前勝率最高的候選股。用表格列出：代號＋名稱｜可買股數｜預估花費（含手續費）｜手續費｜建議買進價位｜停損點；表格下方說明選它的理由（引用技術面數據與新聞標題）與主要風險。

## 方案二：⚖️ 雙星分散配置型（零股組合）
把預算拆成兩筆（例如 60% 買一檔穩健產業龍頭零股＋40% 買一檔高爆發題材股零股），表格列出兩檔各自的配置金額、可買股數、預估花費、建議買進價位、停損點與入選原因，並寫出合計花費與剩餘現金。

## 方案三：💎 整張銅板轉機型
若 A 組有合適標的：說明買進 1 整張的優勢（例如除權息、股利以整張計算、流動性較佳）與風險（低價股波動、基本面轉機不確定），列出代號、1 整張花費、建議買進價位與停損點。
若 A 組為空或都不合適：改為「分批留現金策略」：建議先動用約一半預算（例如 {budget // 2:,} 元）買進哪一檔、可買股數與花費，另一半保留等拉回到哪個價位再加碼。

## 📌 三套方案比較與最終建議
用一張表比較三套方案的風險高低、適合對象、資金使用率，最後依目前市場訊號給出首選。"""


def plan_recommended(plan: dict) -> list[dict]:
    """依 AI 文字中出現的順序，找出被推薦的候選股（只認事實包內的代號，避免捏造）。"""
    items = {it["fact"]["代號"]: it for g in ("A", "B") for it in plan["groups"][g]}
    text = plan.get("ai_text") or ""
    seen = []
    for code in re.findall(r"(?<!\d)(\d{4})(?!\d)", text):
        if code in items and code not in seen:
            seen.append(code)
    return [items[c] for c in seen]


# =====================================================================
# ☁️ Supabase 雲端同步（只對 st.user 登入者啟用；未登入時沿用網址參數＋localStorage）
# =====================================================================
def secret_value(name: str) -> str:
    try:
        v = st.secrets.get(name, "")
    except Exception:  # 沒有 secrets.toml 時存取會拋錯
        v = ""
    return str(v or os.environ.get(name, "")).strip()


def auth_configured() -> bool:
    try:
        return "auth" in st.secrets
    except Exception:  # noqa: BLE001
        return False


def login_email() -> str | None:
    """目前登入者 Email（st.user）。未登入回傳 None：為避免公開網址的訪客共用、覆寫同一筆資料，未登入不啟用雲端同步。"""
    try:
        if st.user.is_logged_in:
            return str(st.user.get("email") or "").strip().lower() or None
    except Exception:  # noqa: BLE001  未設定登入功能
        pass
    return None


@st.cache_resource(show_spinner=False)
def cloud_client(url: str, key: str):
    return cloud.make_client(url, key)


def cloud_ctx():
    """回傳 (Supabase client, Email)；未登入、未設定金鑰或連線建立失敗時回傳 None。"""
    email, url, key = login_email(), secret_value("SUPABASE_URL"), secret_value("SUPABASE_KEY")
    if not (email and url and key):
        return None
    try:
        return cloud_client(url, key), email
    except Exception as e:  # noqa: BLE001
        st.session_state.cloud_error = str(e)
        return None


def portfolio_payload() -> dict:
    return {
        "watchlist": list(st.session_state.watchlist),
        "positions": {s: {"shares": p["shares"], "cost": p["cost"]} for s, p in st.session_state.positions.items()},
        "cash": st.session_state.cash, "broker": st.session_state.broker_code, "bfee": custom_fee_param(),
        "budget": st.session_state.budget,
    }


def apply_portfolio(data: dict) -> None:
    """雲端資料還原到畫面（沿用網址參數的解析與驗證規則），並阻止 localStorage 舊資料覆蓋。"""
    st.session_state.watchlist = parse_watchlist(",".join(map(str, data.get("watchlist") or [])))
    set_positions(parse_positions(format_positions(cloud.holdings(data))))
    init_broker(data.get("broker"), data.get("bfee"))
    set_cash(data.get("cash", 0))
    if data.get("budget"):
        set_budget(data["budget"])
    st.session_state.wl_from_default = False
    st.session_state.broker_from_url = st.session_state.cash_from_url = st.session_state.budget_from_url = True


def cloud_restore() -> None:
    """每個工作階段第一次載入時，從 Supabase 讀取登入者的 portfolio_json；連不上時退回網址參數（已由 init_watchlist 載入）。"""
    if "cloud_state" in st.session_state:
        return
    ctx = cloud_ctx()
    if not ctx:
        st.session_state.cloud_state = "off"
        return
    client, email = ctx
    try:
        data = cloud.load_portfolio(client, email)
    except Exception as e:  # noqa: BLE001  連不上：本次不寫入，避免用網址舊資料覆蓋雲端
        st.session_state.cloud_state, st.session_state.cloud_error = "error", str(e)
        return
    st.session_state.cloud_state = "on"
    st.session_state.cloud_last = None
    if data:
        apply_portfolio(data)
        st.session_state.cloud_last = json.dumps(portfolio_payload(), sort_keys=True)
        flash("success", f"☁️ 已從雲端還原 {len(st.session_state.watchlist)} 檔自選股"
                         f"與 {len(st.session_state.positions)} 筆持倉。")


def cloud_save() -> None:
    """內容有變動才 upsert（自選股、持倉、可用資金、券商、預算）；失敗時下次重跑自動重試。"""
    if st.session_state.get("cloud_state") != "on":
        return
    ctx = cloud_ctx()
    if not ctx:
        return
    payload = portfolio_payload()
    blob = json.dumps(payload, sort_keys=True)
    if blob == st.session_state.get("cloud_last"):
        return
    try:
        cloud.save_portfolio(*ctx, payload)
        st.session_state.cloud_last = blob
        st.session_state.pop("cloud_error", None)
    except Exception as e:  # noqa: BLE001
        st.session_state.cloud_error = str(e)
        st.toast("☁️ 雲端同步暫時失敗，下次操作時會自動重試。")


def render_cloud_panel() -> None:
    st.header("☁️ 雲端同步")
    email, state = login_email(), st.session_state.get("cloud_state")
    has_db = bool(secret_value("SUPABASE_URL") and secret_value("SUPABASE_KEY"))
    if email:
        if state == "on":
            st.success(f"已登入 {email}，自選股與持倉自動同步到雲端（跨裝置）。")
        elif state == "error":
            st.warning("雲端資料庫暫時連不上，本次改用網址參數保存（不會覆寫雲端資料）。重新整理可重試。")
        elif not has_db:
            st.info("管理者尚未設定 SUPABASE_URL／SUPABASE_KEY，雲端同步未啟用。")
        st.button("登出", on_click=st.logout, width="stretch")
    elif auth_configured() and has_db:
        st.caption("登入後自選股、持倉、可用資金與券商設定會自動同步到雲端，換手機或電腦登入即可還原。")
        st.button("🔐 登入啟用雲端同步", on_click=st.login, width="stretch")
    else:
        st.caption("雲端同步需由管理者設定登入功能（[auth]）與 Supabase 金鑰；目前資料保存在網址與瀏覽器中。")
    if st.session_state.get("cloud_error") and email:
        st.caption(f"⚠️ 最近一次雲端錯誤：{st.session_state.cloud_error[:120]}")


# =====================================================================
# 側邊欄
# =====================================================================
init_watchlist()
init_lang_mode()
cloud_restore()  # 登入者：雲端資料優先；未登入或連不上：沿用網址參數

# =====================================================================
# 📖 系統使用手冊（左側導航選「📖 系統使用手冊」後於右側主畫面以分頁呈現）
# =====================================================================
USER_MANUAL: list[tuple[str, str]] = [
    ("1️⃣ 快速上手 4 步驟", """
**🏠 首頁：個人投資戰情室**（打開網站預設進入，左側選單第 1 項）
- 🤖 **AI 戰情諮詢**（首頁最上方，全站唯一的綜合對話框）：只有**一個自然語言輸入框**＋「🚀 立即諮詢分析」按鈕，
  什麼都能問——消息真偽（誘餌還是順風車）、該警覺離場還是買入，或「我 120 元停損賣出、跌到 105 元再用拿回的錢買入會怎樣」。
  **載入首頁時不呼叫 AI、不額外抓資料**，按下按鈕才分析。持股或自選股有內部人申報賣股預警時，旁邊多一顆「⚡ 帶入上方預警」，
  一鍵把預警內容帶進同一個輸入框（可再修改），共用同一個回答區。
  - **自動辨識股票**：問題裡的代號（例 2313）或中文簡稱（持股、自選股、常用股與證交所／櫃買全市場盤後名單），最多 3 檔；
    沒點名股票時自動帶入你的持股（沒持股則用自選股）前 3 檔。每檔帶入現價（證交所 MIS 優先）、持有股數與均價、
    扣稅費後的預估淨損益與回本價、近 20 日支撐／壓力、停損參考（支撐 × 0.97）、MA20／MA60／RSI、技術評分，以及三大法人、官方重訊、內部人申報、融資融券與集保（同第 7️⃣ 節）。
  - **自動情境精算（程式算、AI 不心算）**：依價位前後的字詞判斷——數字後面接「止損／停損／停利／止盈／賣出／賣掉／出清／出場／賣」為**賣出價**；
    數字後面接「買回／接回／回補／買進／買入／再買／攤平／加碼／承接／買」，或前面有「跌到／跌至／跌回／回到／回測／拉回／低點」為**買回價**；
    「N 張」「N 股」為股數（沒寫時用持有股數，未持有則以 1 張試算）。精算對象為第一檔辨識到的股票，依左側所選券商計算：
    賣出成交金額、手續費、證交稅（股票 0.3%／ETF 0.1%）、**實拿現金**、已實現淨損益、次月退傭（不計入實拿）、
    **買回原股數的最高價**；有買回價時再算低點可買回股數（含手續費）、剩餘現金、**股數變化**、
    **總資產回本價變化**（股價要漲到多少，賣出全部持股的實拿現金＋剩餘現金才回到原始投入）、
    真的跌到買回價時換手比續抱多／少多少，以及沒跌到就反彈回現價時的**踏空**差額。只有買入價時（攤平），試算買入金額、可用現金是否足夠、攤平後均價與回本價。
  - **統一四段回覆**：📖 白話直白解讀、🎭 情報真偽鑑定（誘餌陷阱／洗盤假利空／順風車／真警訊，或操作劇本的成功條件與踏空、稅費風險）、
    🛡️ 行動與風控重點、👀 接下來 3 天關鍵觀察指標；精算表固定顯示在回覆上方。語氣跟著「🌱 白話好懂／📊 專業術語」閱讀風格切換。
  - **AI 與保底**：有 Gemini API Key 時由 Gemini 撰寫（塞車自動換備援模型），只能引用程式提供的數字；
    沒有金鑰或 AI 失敗時，改由**本地規則**產生同樣四段：重訊／內部人標題含利多關鍵字（營收創新高、庫藏股、法說會等）
    或利空關鍵字（處分、減資、注意股、處置、申報轉讓等），再對照三大法人近期合計買賣超——利多但法人賣超＝疑似誘餌、
    利空但法人買超＝疑似洗盤假利空、同向偏多＝順風車、利空且法人賣超＝真警訊。修改問題文字後，舊回答會自動隱藏。
- 🌐 **全市場類股資金輪動熱力圖**（AI 戰情諮詢下方的折疊區；🔍 全市場潛力股雷達頁頂部也有同一個區塊，兩處共用快取與開關）：
  按 **📥 載入類股資金輪動** 才讀取（首次約 15～30 秒；過去日期快取 7 天、彙整結果 30 分鐘）。
  資料來源為證交所 `BFIAMU`（各類指數日成交金額）、`MI_INDEX`（類股指數收盤）與 `FMTQIK`（全市場每日成交金額），只含**上市產業類股**，
  「電子」「化學生技醫療」等上層加總類別不重複列出；當日盤後尚未產出（假日或收盤後資料未公布）時自動以前一個交易日為準。
  - **20 日漲跌幅＝今日類股指數 ÷ 20 個交易日前指數 − 1**
  - **相對強度 RS＝（1＋類股 20 日漲跌幅）÷（1＋加權指數 20 日漲跌幅）× 100**：100＝與大盤同步、> 100 強於大盤；
    大盤下跌時抗跌的類股也會 > 100（不用「類股漲跌幅 ÷ 大盤漲跌幅」，因為大盤跌或接近 0 時會正負顛倒或爆量放大）。資料缺漏時 RS 預設 100。
  - **資金占有率＝類股當日成交金額 ÷ 全市場當日成交金額 × 100**，並與近 20 日平均占有率比較。
  - 🔥 **吸金主流**：RS > 105 且今日占有率 > 近 20 日平均 × 1.5；「資金放大」＝今日占有率高於 20 日平均。
  - 熱力圖方塊大小＝成交金額、顏色紅＝強於大盤／綠＝弱於大盤；下方表格可用分段按鈕切換
    **🏆 依相對強度排序｜🔥 依成交比重排序｜📈 依 20 日漲跌幅排序**（只在記憶體重新排序，不重新抓資料）。
- ⚡ **即時報價一覽**（AI 戰情諮詢下方，秒開）：持股（沒有持股時改看自選股）的即時價、漲跌%、今日張數與報價來源，
  以及持股與自選股的內部人申報賣股預警。即時價優先用證交所 MIS（1 次請求取回全部股票），查無時用 Yahoo **單次批次**下載近 5 日行情
  （最新交易日以官方盤後為準），不會一檔一檔請求。
- 按 **⚡ 載入三大法人／融資融券／集保籌碼雷達** 後，同一位置改為完整的 **⚡ 第一手異動與籌碼雷達**：
  量比、三大法人買賣超、官方重訊則數與異動訊號（判讀方式見第 7️⃣ 節）；本次瀏覽期間保持開啟，重新整理網頁後回到秒開的報價一覽。
- 報價一覽與籌碼雷達皆為無框線表格：表頭與數值置中對齊，儲存格留白 10px 12px；欄位太多時可左右捲動。
  深色主題下表頭為亮銀 #E2E8F0（☕ 為暖米白 #EAE2D3）、內文為霧白 #F8FAFC（☕ 為 #F5EFE6），表格內的漲跌紅綠調亮為 #F87171／#4ADE80。
  籌碼雷達下方說明：白話版只顯示一行重點（紅＝法人買超、綠＝賣超；量比大於 1.8 且上漲＝主力放量進場），專業版保留完整資料來源與規則。
- 💼 **帳面資產總覽**：預估淨損益（放在最前並以最大字級顯示，下方附報酬率；依所選券商預扣賣出手續費與證交稅，賺紅賠綠）、
  總投入成本、目前總市值、可用現金餘額。
- 🗣️ **閱讀風格模式**（左側工具列最下方，「🎨 介面外觀與配色」正下方）：一鍵切換
  **🌱 白話好懂**（白話好懂版，預設，給 20～30 歲投資新手的生活化說法）與 **📊 專業術語**（專業術語版，標準投研術語）。只改顯示文字與 AI 語氣，**所有數字與計算完全相同**。
  - 切換的標題與標籤：

    | 🌱 白話好懂版 | 📊 專業術語版 |
    |---|---|
    | ⏳ 時光機實戰演練（不偷看未來） | ⏳ Walk-Forward 無未來視角滾動盲測 |
    | 🐋 大戶 vs 散戶籌碼動向 | 🐋 週集保千張大戶持股集中度 |
    | 💹 月營收成長動能 × 🏷️ 歷史甜甜價 vs 昂貴價區間 | 💹 月營收 YoY 動能 × 🏷️ 本益比／本淨比河流圖（P/E & P/B River） |
    | ⚡ 散戶槓桿與軋空雷達 | ⚡ 融資融券餘額與券資比動能 |
    | 🏦 外資投信在買還是賣 | 🏦 三大法人買賣超 |
    | 📉 史上最慘跌多少 | 📉 最大回撤（Max Drawdown, MDD） |
    | ⚖️ 賺的時候比賠的時候多幾倍 | ⚖️ 平均賺賠比（Profit/Loss Ratio） |
    | 🎯 交易賺錢的比例 | 勝率（Win Rate） |
    | 演練總報酬率 | 盲測總報酬率 |
    | 超級大戶持股比 | 千張大戶持股比 |
    | 放空的人 ÷ 借錢買的人（券資比） | 券資比（融券÷融資） |
    | 今天量是平常幾倍 | 量比 |

  - **AI 報告語氣同步切換**：白話版請 AI 用「跟 25 歲上班族朋友聊天」的口吻、避免艱澀術語並先給一句話結論；
    專業版請 AI 用資深台股投研顧問的報告語氣與專業指標。已產生的 AI 報告不會自動改寫，切換後重新按 AI 按鈕即可。
  - 選擇記在網址參數 `lang`（`plain`＝白話、`pro`＝專業），重新整理或加入書籤都會保留；無效值自動回到白話版。
  - 本手冊沿用專業術語說明各功能，括號中的對照請參考上表。
- 🎨 **介面外觀與配色**（左側工具列最下方「🎨 介面外觀與配色」折疊區）：
  - 5 種配色：🌌 **彭博極夜黑**（預設，背景 #0B0E14、卡片 #141923、琥珀金強調色 #F59E0B）、
    ☕ **黑金暖米雙拼**（護眼暖色深色主題：背景黑咖啡 #171412、側邊欄摩卡 #1E1A17、卡片深可可 #241F1B、
    燕麥米白主文字 #F5EFE6、暖沙米次要文字 #D6CBB8、香檳暖金強調色 #D4A359、淡暖米細邊框；漲跌色改為沉穩紅 #E05252／沉穩綠 #34A873）、
    🌊 **深海量化藍**（#0F172A／#1E293B／亮藍 #38BDF8）、☀️ **現代極簡亮白**（#F8FAFC／白色卡片／靛藍 #4F46E5、深灰文字 #0F172A）、
    🎨 **自訂調色盤**（自選「背景主色」與「主題強調色」，預設 #0B0E14 與 #38BDF8）。
  - 配色會套用到主畫面、側邊欄、卡片、輸入框、按鈕、折疊面板標題（展開時也維持透明底色，不會出現淺底淺字）與所有圖表底色；**強調色**用於左側導覽選中指示條、主要按鈕、選中分頁外框與目前自選股的邊條。
  - 自訂背景時，系統依 WCAG 亮度公式自動選擇深色或淺色主文字（取對比較高者，並顯示對比值），不會出現白底白字；卡片與側邊欄顏色由背景自動推算。
  - **台股紅漲綠跌不受配色影響**：上漲／獲利一律紅色、下跌／虧損一律綠色（深色配色用亮紅 #FF4D4F／亮綠 #00C853，亮白配色用較深的紅綠以維持可讀性）；
    多空狀態光條的金色（中性）也固定不變。
  - 選擇記在網址參數 `ui`（自訂時另有 `ubg`、`uac`，不含 #），重新整理或加入書籤都會保留；網址中的顏色只接受 6 碼色碼，其他值自動改回預設。
  - ☕ 黑金暖米雙拼另外把 Streamlit 內建的淺色元件全部轉為深可可暖灰底＋燕麥米字：表格（以濾鏡轉成暖灰深底）、
    提示框（改為下述深暖琥珀炭底）、徽章、下拉選單彈窗、表格工具列；連結改為香檳金色，選中的單選圈圈改為強調色。
    此主題的多空光條與漲跌膠囊使用沉穩紅綠；K 線等 Plotly 圖表的紅綠線色不變。
  - 🌌 彭博極夜黑、🌊 深海量化藍與深色的自訂調色盤：若仍有 Streamlit 互動表格（`st.dataframe`），以反相濾鏡轉為深底亮字
    （紅綠仍保留色相）、工具列同步深色；☀️ 亮白與淺色自訂調色盤維持原本的淺色。目前全站資料表格皆已改為下述 HTML 表格。
    提示框（含首頁「⚠️ 內部人申報賣股預警」）在所有深色配色（☕ 黑金暖米、🌌 極夜黑、🌊 深海藍、深色自訂）一律改為低眩光的
    **深暖琥珀炭底**（琥珀色 12% 透明底＋35% 透明細框，文字燕麥米白 #F5EFE6），不再於黑底中跳出刺眼亮色長條；
    左側色條仍區分資訊金／成功綠／警告橘／錯誤紅。☀️ 亮白與淺色自訂調色盤維持 Streamlit 原本的提示框。
  - 個股工作區「🎯 量化技術面買賣點分析」的**評分依據**改為跟著配色的 HTML 表格（卡片底色、細邊框、次要文字色表頭），
    欄名隨閱讀風格切換（白話：看什麼／現在狀況／加減分；專業：評分因子／訊號狀態／分數貢獻），正分紅、負分綠、0 中性。
    表格採無外框、無垂直格線的現代設計，只保留柔和的水平分隔線（表頭線較明顯）；使用手冊等 Markdown 表格也套用同樣樣式。
  - 「🎯 止盈 × 移動停利 × 停損」價位表、「🧮 資金可買股數與攤平試算機」的分批布局表與攤平模擬表也改為同樣的無框線 HTML 表格，
    「若全數賣出預估淨損益」與「APP 帳面淨損益」依攤平後／賣出後的損益正負上色（紅＝賺、綠＝賠）。
  - **全站資料表格統一規格**：評分依據、止盈停損、資金試算、首頁即時報價一覽／籌碼雷達、📅 持股股息與股東會、
    ⭐ 自選股與持倉明細、🔍 第一階段候選名單、🧪 回測「當時判斷與交易明細」全部為主題化 HTML 表格：
    表頭與數值**置中對齊**、垂直置中，無任何垂直格線、只留極細水平分隔線，儲存格留白 10px 12px；
    只有回測明細的「AI 當時看到的過去市況依據」與「買賣動作」兩個長段文字欄靠左。
    損益、漲跌欄依正負上色（紅＝正／賺、綠＝負／賠）；欄位多時可左右捲動，候選名單與回測明細超過約 520px 高時在表格內上下捲動（表頭固定）。
    這些表格不提供點欄位標題排序；回測明細原本滑鼠提示的欄位說明改列在表格下方說明文字。使用手冊內的 Markdown 說明表格維持靠左排版。
  - **新聞與重訊列表**：來源標籤為低眩光半透明膠囊（「🏛️ 官方源頭公告」以強調色描邊、「📰 公告新聞」為中性灰），
    標題過長會自然換行完整顯示；深色主題下所有超連結改為亮天藍 #60A5FA（☕ 黑金暖米為香檳暖金 #FBBF24），
    游標移入時更亮並顯示底線。其他 Streamlit 徽章（如關鍵字熱度、籌碼訊號）在深色主題下也轉為深底亮字。
  - **深色主題文字亮度**：主文字為高明度柔霧白 #F1F5F9（☕ 黑金暖米為燕麥米白 #F5EFE6）；說明小字、KPI 標籤、表頭與卡片標題
    改用不透明的亮銀灰 #CBD5E1（☕ 為暖沙米 #D6CBB8），不再以半透明壓暗。深色主題下的互動表格也提高對比，格內文字更亮。
    左側多空趨勢評分儀表板為極簡設計：單一淡色底軌＋粗進度弧（55 分以上偏多紅 #E05252、45 分以下偏空綠 #34A873、
    中間盤整暖金 #D4A359，標題旁的狀態字同色），中央大字顯示分數、單位「分」較小的銀灰字；
    刻度 0／25／50／75／100 為 11px 低調銀灰，四周留白加大，0 與 100 不會被切掉；儀表板無外框、背景透明；
    儀表板在卡片內水平與垂直置中，並與右側「評分依據＋關鍵價位」垂直置中對齊。
- 🎨 **版面（金融級設計系統）**：
  - **字型**：英數字用 Inter、中文用 Noto Sans TC；股價、漲跌幅、損益與張數等數字一律用 JetBrains Mono 等寬數字，上下位數對齊
    （字型由 Google Fonts 載入，載入前先以系統字型顯示）。
  - **便當盒看板（Bento Grid）**：首頁「💼 帳面資產總覽」以最大格顯示**預估淨損益**（下方膠囊為報酬率，紅漲綠跌），
    旁邊為總投入成本、目前總市值、可用現金餘額；個股工作區頂部 **Hero 報價看板**以最大格顯示最新收盤價與「漲跌金額｜漲跌幅」膠囊，
    右側四格為 20 日支撐、20 日壓力（含距現價 %）、量比（今日量 ÷ 近 20 日均量）與 MA60 季線（站上／跌破）。
  - **日 K 資料以官方為主**：最新一個交易日的開盤、最高、最低、收盤與成交股數，一律採用證交所「每日收盤行情（全部）」（上市）
    與櫃買中心「上櫃股票每日收盤行情」（上櫃）的官方盤後資料（全市場各 1 次請求、15 分鐘快取），覆蓋或補上 Yahoo Finance 的同日資料；
    更早的歷史 K 線沿用 Yahoo Finance。官方暫時連不上時自動改用 Yahoo；兩邊都缺收盤價的日子會略過，不會讓頁面報錯。
    套用範圍：個股 K 線與指標、首頁持倉損益、自選股、預算智慧選股與歷史策略回測。
    有持股時另有「💰 即時預估淨損益」看板（持倉即時市值、含次月退傭實拿）。
  - **狀態指示光條**：有多空意義的卡片頂部有 2px 兩端漸隱的微光指示線與「偏多／偏空／中性」標籤——紅＝偏多、綠＝偏空、金＝中性；
    偏多／偏空卡片上緣另有極淡的紅／綠漸層底光。國際風向球小卡則是紅＝順風、綠＝逆風、金＝中性。
  - **卡片材質**：卡片、儀表卡與圖表一律 12px 圓角、多層柔和陰影，外框疊一層 1px 上亮下暗的漸層微光邊（深色配色較明顯）；
    首頁預估淨損益、個股報價等關鍵數字加大加粗並用等寬數字對齊（依卡片寬度自動縮放、一律單行），輔助標籤改為較淡的灰階。
  - **圖表**：所有 Plotly 圖表（K 線、河流圖、模擬與回測等）底色透明，放在與卡片同色、同圓角與微光邊框的容器中，
    滑鼠提示框也跟著目前配色。
  - **st.metric 數字卡**：數值依欄寬自動縮放、不再被截成「…」；下方比較膠囊（例如「買進持有 +44.71%」）改為跟配色一致的半透明底，
    文字過長時換行完整顯示，標籤過長也會換行。日期選擇欄的日期文字與右側日曆按鈕也跟著配色，深色主題下清楚可讀。
  - **分頁**為膠囊分段控制器：外層軌道有內凹陰影，選中的分頁以帶上緣微光的白色（深色主題為半透明）底卡標示並平滑滑動，
    未選中的分頁文字較淡、游標移入時變清楚。按鈕游標移入時邊框微亮、背景柔和提亮並出現淡淡光暈；
    按鈕、分頁與左側導覽選項按下時縮到 98.5%。
  - **側邊欄自選股**改為卡片列表，目前分析中的股票以金色左邊條與「▶」標示。
  - **側邊欄最上方品牌標頭**：「⚡ 台股 AI 量化戰情室」粗體標題＋極小字距英文副標「TW STOCK QUANT TERMINAL」，底部一道細分隔線。
  - **主要按鈕文字**：所有主要按鈕（如「🚀 幫我規劃這筆資金怎麼買」「🚀 啟動 AI 三輪多空辯論」）為粗體；
    強調色為琥珀亮橘 #F59E0B（預設彭博極夜黑）時一律白字，其他強調色依對比自動選深字或白字。
  - **側邊欄功能導航選單**改為緊湊導覽列（不顯示單選圈圈，選項撐滿側邊欄寬度、與下方輸入框和按鈕左右切齊）：目前所在頁面以淡底卡片、粗體與左側 3px 強調色指示條標示，
    游標移入其他項目時背景微亮；「圖表區間」等其他選項維持原樣。
  - 所有過渡動畫統一 0.16 秒、`cubic-bezier(0.22, 1, 0.36, 1)` 曲線。使用滑鼠時，卡片在游標移入時上浮 2px、邊框與陰影加深；
    手機觸控不觸發 hover。系統開啟「減少動態效果」時取消上浮與縮放，只保留顏色變化。
  - 左側工具列維持 Streamlit 預設寬度（不加寬、不壓縮右邊工作區）；左右內距收斂為 0.55rem。導覽選單、按鈕、折疊面板標題、
    欄位標題與底部切換字級 0.78rem（約 12.5px）、內距 6px 8px，**一律單行顯示**（不換行、不出現「…」）；自選股名稱 0.84rem。
  - 🧭 功能導覽選單字級 0.90rem（約 14.5px）、內距 9px 12px，選項撐滿整列寬度。
  - 自選股每列為「名稱 : 分析 : 刪除 ＝ 1.6 : 1 : 1」最窄間距（0.25rem）排列並整列垂直置中，卡片上下內距 8px（代號不貼底框），
    名稱與代號行高 1.35、間距 2px；目前分析中的「▶」獨立在左側，下方代號開頭與上方名稱第一個字垂直對齊；「分析」「刪除」按鈕高 28px、0.78rem；
    側邊欄所有按鈕左右內距 2px 並取消內層文字的「…」裁切，按鈕文字完整顯示。
  - 側邊欄「🔴 賣出」記帳的「一鍵填入全部股數」與「確認賣出記帳」改為上下排列（個股頁快速記帳仍左右並排）。
  - 導覽選單使用短標題：🏠 投資戰情室首頁、🔍 全市場潛力股雷達、💰 預算智慧選股配置、⭐ 自選股總覽看板、📈 個股深度分析、📖 系統使用手冊
    （進入後右側頁面標題仍為完整名稱）；側邊欄記帳方式為「買入／賣出／校準」三顆並排按鈕。
  - 手機版（寬度 640px 以下）：便當盒改成 2 欄、籌碼雷達儀表卡改成 1 欄、國際風向球每列 2 張、頁面標題字級縮小。
- 📅 **持股股息與股東會**：持有股數 > 0 的股票，列出每股現金股利（證交所最新一期股利分派；上櫃股改用 Yahoo）、
  預估可領股息（每股現金股利 × 持有股數）、除息日與股息發放日（Yahoo Finance）、股東會日期（證交所），
  未公告顯示「待公告」，日期已過標註「（已過）」。
- 📰 **今日持股與自選股情報總結**（「📅 持股股息與股東會」下方）：彙整持股＋自選股（依序最多 12 檔；沒有持股時只看自選股，
  需按「📰 載入自選股今日情報」才載入，維持首頁秒開）近 48 小時的官方重大訊息、近期公告新聞與 Google News 新聞，
  每檔取最新 6 則、全部新到舊排序後最多列 15 則。每則左側有股票膠囊（如「華通 2313」）與來源膠囊（🏛️ 官方源頭公告／📰 公告新聞），
  標題可點開原文、過長自然換行，右側為發布時間與來源。各股新聞以平行執行緒同時讀取（每個請求 4 秒超時、新聞約 15 分鐘快取）。
  - **✨ 一鍵 AI 總結今日持股情報**：按下才呼叫 Gemini（沿用全站的模型自動備援），依上述清單與你的持股均價、最新價，
    整理成「📌 今日持股關鍵大事懶人包（最多 3 條）／⚖️ 對你目前持倉的實質影響（偏利多／偏利空／短期雜音）／👀 接下來看盤觀察重點」，
    語氣依左側閱讀風格（🌱 白話／📊 專業）切換。結果保存在這次瀏覽中：同一天、持倉與閱讀風格不變時，切換頁面回來不用重按。
  - 沒有填 Gemini API Key、清單為空或 AI 呼叫失敗時，改顯示**本地規則摘要**：列出最多 3 則重點（官方重訊優先）、
    每檔相關消息則數與相對均價的漲跌%，不判斷利多利空。
- 📢 **持股近期重大資訊**：每檔最新 3 則（上市／上櫃當日官方重大訊息優先，標示「🏛️ 官方源頭公告」；
  當日沒有官方重訊時，先補近 7 天營收／法說會／除息／董事會相關公告新聞，標示「📰 公告新聞」膠囊，再補 Google News 近期新聞），點標題看原文，按「🔍 深入分析」直接進入個股分析。

1. **找標的**：左側「🧭 功能導航選單」選 **🔍 全市場潛力股雷達**（全市場海選技術面最強的 10 檔），
   或在「💵 可用資金預算」輸入金額後按 **🚀 幫我規劃這筆資金怎麼買**，進入 **💰 預算智慧選股配置**，取得 3 套 AI 購買組合。
   - 潛力股雷達第二階段計分：均線位置 50 分＋RSI 20 分＋量能 15 分＋策略專屬 15 分，另加**類股輪動加分 5 分**
     （股票的官方產業別對應到的上市類股 **RS > 105 且今日資金占有率高於近 20 日平均**；讀不到類股資料或對不到類股時一律 0 分，不影響海選）；
     綜合分數＝初篩 30%＋技術 70%。上櫃股以同名產業的上市類股判斷；預算智慧選股配置不套用這項加分。
2. **加入自選**：看中的股票按「⭐ 加入自選股」，或在「⭐ 自選股管理」直接輸入代號（例：`2330`、`2603.TW`，上櫃股用 `.TWO`）。
3. **深度分析**：在自選股清單按「分析」或看板上的「🔎 深入分析此股」，進入 **📈 個股深度分析工作區**。
4. **看五個分頁**：
   - 📊 **K 線圖與 AI 買賣點**：技術指標、買賣點、止盈／停損價位、💹 月營收動能與本益比河流圖（按鈕載入）、📦 週集保千張大戶走勢與 AI 綜合解讀
   - 🔭 **產業願景與未來性**：產業地位與長線題材
   - 🎲 **未來走勢千次模擬與劇本**：蒙地卡羅機率扇形圖與多空劇本推演
   - 🔗 **供應鏈全景與新訂單情報**：近 60 天新訂單／合作案，以及上中下游供應鏈拆解（詳見第 6️⃣ 節）
   - ⏳ **歷史策略回測驗證**：無未來視角滾動盲測——從自訂開始日（預設 1 年前、最早 5 年前）進場，每月只用當時以前的市況決定操作方式，再用之後的真實行情驗證損益（詳見第 5️⃣ 節）

**⚡ 秒開載入機制**：
- 首頁只載入報價、帳面資產、股利與持股新聞；籌碼雷達、全市場潛力股海選、月營收與 2 年本益比河流圖、個股深度籌碼都要**按下按鈕或進入該頁**才讀取。
- 首頁的股利資料與各持股新聞**同時平行讀取**，不再一檔接一檔排隊；開啟籌碼雷達時各股籌碼也同時讀取。
- 左側自選股名稱直接取自官方盤後行情（與日 K 共用同一份快取）；側邊欄「📊 資產水位」改用批次報價計算，不必逐檔下載 2 年日 K。
- 證交所、櫃買中心、公開資訊觀測站與 Google News 的連線一律 **4 秒超時**：任一官網 4 秒沒有回應就放棄，該區塊顯示「暫無資料」或改用備援來源，
  不會卡住整頁（每日戰報排程不需秒開，維持較長的超時）。所有官方資料都有快取，同一份資料在快取期間不會重複下載。
- 首次開啟網站時，從瀏覽器還原自選股與持倉後會在同一次畫面完成寫回，不需要額外重新載入一次整頁。

**🟢 盤中 30 秒自動更新**：首頁與個股工作區頂部有「🟢 開啟盤中 30 秒自動更新」開關。開啟後每 30 秒只局部刷新
即時報價、籌碼雷達與持倉損益（證交所 MIS 即時成交價），其他區塊與 AI 報告不會重新載入或閃爍；
關閉時只在你操作頁面時更新。換頁後開關會回到關閉。
"""),
    ("2️⃣ 如何永久保存自選股與持倉（必讀！）", """
**☁️ 方法一：登入雲端同步（跨裝置，推薦）**
- 左側「☁️ 雲端同步」按 **🔐 登入啟用雲端同步**，登入後系統以你的**登入 Email** 為帳號，
  打開網頁時自動從 Supabase 雲端資料庫（`user_portfolios` 資料表）還原自選股、持股股數、買入均價、可用資金、券商設定與預算。
- 之後每次新增／刪除自選股、修改持倉、可用資金或券商，都會**即時自動寫入雲端**；換手機或電腦登入同一個帳號就能看到相同資料。
- 第一次登入且雲端還沒有資料時，會把目前畫面上的清單（網址或瀏覽器備份）上傳成你的雲端資料。
- 雲端暫時連不上時，左側會顯示提醒，本次改用網址參數保存，**不會用舊資料覆蓋雲端**；重新整理即可重試。
- 🔒 **未登入時不啟用雲端同步**（避免公開網址的訪客看到或改到別人的資料），資料照舊存在網址與瀏覽器（見方法二）。
- 管理者設定：Streamlit Secrets 加入 `SUPABASE_URL`、`SUPABASE_KEY`（建議 service_role key，只存在伺服器端）與登入設定 `[auth]`；
  資料表建立 SQL 寫在專案 `cloud.py` 開頭說明。

**🔗 方法二：網址＋瀏覽器備份（未登入時）**
- 🔒 未登入時本系統**不集中儲存**你的資料，你的自選股、持倉股數、買入均價、可用資金、券商與預算，
  都即時同步在**瀏覽器網址列**（例如 `?wl=2330.TW,0050.TW&pos=...&cash=...&broker=...`），
  並自動備份一份在本機瀏覽器（localStorage）。
- ⭐ **新增或修改完畢後，請務必按 `Ctrl + D`（Mac：`⌘ + D`）加入書籤**；手機請點「分享 → 加入書籤／加入主畫面」。
  下次**從書籤打開**，資料才會完整保留。
- 📋 **備份／換裝置**：把目前網址列的**完整網址**複製起來（貼到記事本或 LINE 傳給自己），在其他裝置貼上打開即可還原全部清單與持倉。
- ⚠️ 修改持倉後網址會更新，**請重新加入書籤**（或覆蓋舊書籤），否則書籤裡仍是舊資料。
- 🧹 清除瀏覽器資料或使用無痕視窗時，本機備份會消失，請以書籤／網址為準。
"""),
    ("3️⃣ 券商手續費與真實損益計算", """
- 在「⭐ 自選股管理 → 💰 編輯持倉成本」選擇 **🏦 下單券商**（如永豐大戶投 2 折、國泰 2.8 折當下折抵、富邦 1.8 折…），
  也可選「⚙️ 自訂折數與低消」。
- **買入均價**請填券商 APP 顯示的成交均價（已含買進手續費），損益才會與 APP 一致。
- 系統比照券商 APP 的「預估損益」規則，**預扣賣出成本**：
  - 牌告手續費 **0.1425%**（無條件捨去，整股／零股分別套用最低手續費）
  - 證交稅：**一般股 0.3%／ETF 0.1%**
- 多數券商採「**次月退傭**」：成交時先收牌告手續費，系統會另外估算**次月退還的手續費折讓金**；
  國泰等「當下折抵」券商則直接以折扣後手續費計算。
- 「💵 目前可用現金」用於可買股數、攤平試算與 AI 資金配置規劃。

**📝 持倉記帳（買入／賣出／直接校準）**：「💰 編輯持倉成本 → 📝 持倉記帳」有 3 種模式，以三顆並排按鈕切換：**買入**（選中時霧面深翠綠 #1E7E48）、**賣出**（選中時霧面深磚紅 #B83232）、**校準**（選中時與「🚀 啟動 AI 三輪多空辯論」等主要按鈕同色：主題強調色，預設彭博極夜黑為琥珀亮橘 #F59E0B，文字為純白粗體）；
未選中的按鈕為卡片深底配中性細框；所有按鈕都是無光暈的平面純色，游標移入時只微幅變深。
下方送出鈕也跟著變色：「確認買入記帳」為深翠綠、「確認賣出記帳」為深磚紅、校準的「確認校準持倉」與「校準」同色（皆為白色粗體文字），避免記錯方向
（此處綠買紅賣是為了好分辨按鈕，與行情的紅漲綠跌無關）：
- 🟢 **買入（加碼攤平）**：選股票、輸入買入股數與成交單價，按「確認買入記帳」。
  - 手續費依所選券商計算（整股、零股分開計算並各自套用最低手續費；次月退傭制券商以成交當下實收的牌告手續費計入）。
  - **新均價＝（原股數 × 原均價＋本筆成交金額＋買進手續費）÷ 新總股數**（均價含買進手續費，與券商 APP 一致）；還沒有持倉的股票會新增一筆持倉。
  - 勾選「同時從可用現金扣除…」（預設勾選）時，可用現金減去本筆總金額；現金不足仍會照常記帳，可用現金歸零並提示不足金額。
- 🔴 **賣出（減碼／清倉）**：只列出有持倉的股票並顯示目前持有股數；可按「一鍵填入全部股數」，輸入成交單價後按「確認賣出記帳」。
- 買入與賣出表單都有 **🎯 帶入即時價**（證交所 MIS 即時成交價，查無時用最新收盤）與 **💰 帶入成本價**（目前持倉均價，沒有持倉時按鈕停用）；
  只會填入大於 0 的有效價格，抓不到時保留原本輸入並跳出提示。側邊欄為上下排列，個股頁快速記帳為左右並排。
  - **淨入帳＝成交金額 − 實收手續費 − 證交稅**（股票 0.3%、ETF 0.1%，無條件捨去）；
    **已實現淨損益＝淨入帳 − 賣出股數 × 均價**，報酬率以「賣出股數 × 均價」為分母，記帳後以提示框顯示，並另列次月預估退傭（不計入淨入帳）。
  - 剩餘股數維持原均價；全部賣出時自動移除這筆持倉（股票仍留在自選股）。
  - 勾選「將賣出淨入帳金額…加回可用現金」（預設勾選）時，淨入帳金額加回可用現金。
- ⚙️ **直接校準（手動設定）**：直接輸入每檔的總股數與平均成本，按「確認校準持倉」，方便與券商對帳單對齊。
- 防呆：股數與成交單價都必須大於 0；賣出股數不可超過目前持有股數。
- 個股深度分析工作區的持倉看板下方也有「⚡ 快速記錄一筆買入 / 賣出」折疊區（同樣用綠色「買入」／紅色「賣出」兩顆按鈕切換），可直接替目前這檔股票記帳（成交單價預設帶入最新收盤價，可修改）。
- 每次記帳後立即更新持倉與可用現金，並同步寫入網址參數（`pos`、`cash`）、瀏覽器備份；已用 Google 登入時同時寫入雲端，
  每日盤後戰報讀到的就是最新持股。

**🧮 對帳公式（與券商 APP「預估損益」一致）**

| 項目 | 公式 |
|---|---|
| 持有成本 | 持有股數 × 買入均價（均價已含買進手續費） |
| 預扣賣出手續費 | 現值 × 0.1425%（無條件捨去，不低於最低手續費）；當下折抵券商再乘以折數 |
| 預扣證交稅 | 現值 × 0.3%（ETF 0.1%，無條件捨去） |
| 帳面淨損益 | 現值 − 持有成本 − 賣出手續費 − 證交稅 |
| 次月退傭折讓 | 賣出手續費 × (1 − 折數)（無條件捨去） |
| 含退傭實拿 | 帳面淨損益 ＋ 次月退傭折讓 |

**範例（永豐金大戶投 2 折）**：1,000 股、均價 100 元、現價 110 元
→ 現值 110,000；賣出手續費 110,000 × 0.1425% = 156 元；證交稅 330 元；
帳面淨損益 = 110,000 − 100,000 − 156 − 330 = **+9,514 元**；
次月退傭 156 × 0.8 = 124 元 → 含退傭實拿約 **+9,638 元**。
"""),
    ("4️⃣ 全球連動與 AI 實證防幻覺機制", """
- 🌏 **全球指標**：同步抓取費城半導體（SOX）、那斯達克、輝達、**台積電 ADR**、美元兌台幣、原油等國際行情。
- 📰 **雙語新聞**：台灣繁中財經新聞＋國際英文財經外媒（如 Reuters、CNBC 等，經 Google News 彙整），
  保留英文原標題、來源與日期。
- 🧾 **防幻覺**：AI 只能根據程式提供的數據與新聞分析，每項理由都必須標註
  **【數據依據】**或**【新聞依據】／【國際新聞依據】**來源；價位一律引用程式計算的止盈／停損數字，不可自行捏造。
- 🔗 分析下方附有**原始新聞連結**，可點擊原文查證。
"""),
    ("5️⃣ 止盈、停損與千次模擬怎麼看", """
**K 線圖上的參考線**（台股慣例：漲紅跌綠）
- 🔴 **紅色虛線**：🎯 第一止盈（短線壓力區）、🚀 第二止盈（波段延伸區），標註距現價幅度 → 接近時可考慮分批獲利了結
- 🟢 **綠色虛線**：🛑 停損防守位（支撐） → 收盤跌破應嚴格出場
- 點線則為近 20 日支撐（綠）／壓力（紅）；搭配 MA5 移動停利保護獲利。

**💹 月營收動能與本益比河流圖**（第 1 分頁「📊 技術線圖」正下方；白話版標題為「💹 月營收成長動能 × 🏷️ 歷史甜甜價 vs 昂貴價區間」）
- 按 **📥 載入月營收動能與 2 年本益比河流圖** 才會讀取（首次約 15～30 秒，之後快取：過去月份本益比 30 天、本月 1 小時、月營收 7 天）；
  同一檔股票在本次瀏覽中載入後，切換回來會直接顯示。ETF 沒有月營收與本益比，只顯示說明。
- **📈 月營收年增率（YoY）雙線動能**：資料來自公開資訊觀測站每月營收彙總表（上市 sii／上櫃 otc，KY 公司自動改查國外公司表），
  取最近 14 個已公布月份。卡片顯示最新月份營收（億元）、單月 YoY、**近 3 個月 YoY 平均**與**近 12 個月 YoY 平均**（不足 12 個月顯示「—」）；
  圖中長條為單月 YoY（紅＝成長、綠＝衰退），橘線為 3 個月平均、藍線為 12 個月平均。
  - **🚀 營收動能加速期**：3 個月平均在**最新月份剛向上突破** 12 個月平均（上個月還在下方）；已在上方但不是本月新突破時，只提示「動能延續中」。
- **💹 本益比河流圖（近 2 年）**：每日本益比取自證交所 `BWIBBU`（上市）／櫃買個股本益比（上櫃）日資料（以近 4 季 EPS 計算），
  **TTM EPS＝每日收盤 ÷ 本益比**；河流帶＝每日 TTM EPS × 近 2 年本益比的 **20%、40%、60%、80% 分位數**，由下而上綠→黃→紅代表便宜到昂貴，黑線為收盤價。
  卡片顯示目前本益比、位於近 2 年的分位（0% 最便宜、100% 最貴）與 TTM EPS。
  - **防呆**：最新近 4 季 EPS ≤ 0（本益比無值）時，自動改用**股價淨值比（P/B）河流圖**（每股淨值＝收盤 ÷ 股價淨值比，河流帶＝每股淨值 × P/B 分位數），並以黃色提示。
  - 任何一項資料讀不到時只顯示「暫無資料」提示，不影響其他區塊。河流帶僅供評價位置參考，不構成投資建議。

**📊 季報三率雙增與獲利品質**（河流圖正下方；白話版標題「📊 賺錢能力有沒有變強？季報三率走勢」）
- 跟著上方「📥 載入月營收動能與 2 年本益比河流圖」按鈕一起載入；ETF 不顯示。資料來源為公開資訊觀測站「綜合損益表彙總表」（t163sb04），
  全市場一季一張表、各股共用快取 7 天（首次約 10～20 秒）；依法定申報期限（Q1 5/15、Q2 8/14、Q3 11/14、年報次年 3/31）推估最新一季，期限隔天才納入。
- 觀測站數字為年初累計，**單季＝本季累計 − 上季累計**（Q1 直接採用），所以會多讀 1 季、共 9 季，顯示近 8 季：
  **毛利率＝營業毛利 ÷ 營業收入**、**營業利益率＝營業利益 ÷ 營業收入**、**純益率＝本期淨利 ÷ 營業收入**（皆 × 100%）；上方 3 個數字為最新一季。
- 🏆 **三率雙增黃金期**（白話：賺錢能力明顯變強）：本季毛利率比去年同季高 **> 1.5 個百分點**，且本季營業利益率高於去年同季。
- ⚠️ **獲利結構惡化**（白話：營收在長、賺的錢卻變薄）：最新月營收 YoY **> 10%**，但毛利率**連 2 季下滑且合計 > 2.0 個百分點**，或本季營業利益率 < 0%。
- 防呆：官方產業別含「金融」或「金控」時不顯示毛利率（金融業以淨收益為分母，部分金融業沒有營業利益欄位）；不滿 4 季顯示「上市未滿 4 季，數據不足」；
  讀不到時顯示「季報資料暫缺」，不影響 K 線與其他區塊；讀取失敗的季別會列在說明並於下次重試。

**🎲 蒙地卡羅千次模擬（機率扇形圖）**
- 以過去 1 年報酬與波動率模擬 1,000 條（可調 500～5,000）未來股價路徑。
- **深藍粗線**＝中位數預測；**深藍色帶**＝50% 信賴區間（一半路徑落在此範圍）；**淺藍色帶**＝90% 信賴區間。
- 扇形越寬代表波動越大、不確定性越高；看「觸及壓力／支撐機率」與 **VaR 95%**（最差 5% 情境）評估風險。
- ⚠️ 模擬以歷史波動外推，無法預測黑天鵝事件，請當作機率參考而非預言。

**⏳ 歷史策略回測驗證**（個股工作區第 5 個分頁）——無未來視角滾動盲測（Walk-Forward；白話版標題為「⏳ 時光機實戰演練（不偷看未來）」）
- 頂部只有三個欄位：**開始演練日期**（預設 1 年前的今天，最早 5 年前）、**結束日期**（預設今天）、
  **💵 模擬初始本金**（預設 100,000 元，每次增減 10,000 元）。系統會從開始日再往前多抓約 250 天，
  供第一次決策回顧過去 60 個交易日並計算均線；股票上市太短時會自動延後起算日並在成果卡提示。
- **嚴格杜絕未來視角**：假設 AI 從開始日進場，每 **20 個交易日**（約每月）一個決策日；AI 只在決策日收盤後讀取**當天以前**的資料，
  完全不碰之後的價格或指標（所有均線、RSI、評分、布林通道、ATR 都只用過去資料計算）。
- **當下市況判斷**（看決策日收盤價、MA20、MA60、MA20 是否較 5 日前上揚、近 20 日漲跌幅、ATR14 波動率與其近 60 日平均倍數、RSI、
  近 5 日均量 ÷ 近 60 日均量），依序判定並決定接下來 1 個月的操作方式：
  - **空頭轉弱**（收盤 < MA60 且 MA20 < MA60，或近 20 日跌幅 ≥ 10%）→ **空手觀望避險**：持股隔日開盤全數出清、不買進，保護本金。
  - **爆量起漲**（收盤 > MA20 > MA60、近 20 日漲幅 ≥ 10%、RSI ≥ 60 且近 5 日均量 ≥ 近 60 日均量 1.3 倍）→ **帶量突破追擊**。
  - **多頭趨勢**（收盤 > MA20、MA20 > MA60 且 MA20 上揚）→ **月線趨勢＋8% 移動停利**或**多因子波段**：
    把兩者在過去 60 個交易日各模擬一次，取報酬較高者（相同時用月線趨勢）。
  - **區間震盪**（以上皆非）→ **RSI 超跌低接反彈**。
- **各操作方式的進出場規則**（訊號收盤後判斷、隔日開盤全額買進／全數出清；盤中停損／止盈以觸價成交，同一天同時觸及時保守假設先停損）：
  - **多因子波段**：本系統趨勢評分（均線排列、月線／季線、RSI、MACD）≥ 55 買進；≤ 45 出場；盤中跌破訊號日近 20 日最低 × 0.97 停損。
  - **月線趨勢＋8% 移動停利**：收盤站上 MA20 且 MA20 較前一日上揚買進；收盤跌破 MA20 或自持有期間最高收盤回落超過 8% 出場；盤中跌破進場價 −7% 停損。
  - **帶量突破追擊**：收盤創近 20 日收盤新高且成交量 > 前 5 日均量 1.5 倍買進；收盤跌破 MA10 出場；盤中 +15% 止盈、−5% 停損。
  - **RSI 超跌低接反彈**：RSI(14) < 30 且最低價觸及布林下軌（MA20 − 2σ）買進；收盤觸及布林上軌出場；盤中 +12% 止盈、−8% 停損。
- **接下來 1 個月的真實演練**：用決策時還不知道的行情實際買賣，計入所選券商手續費（含退傭）與賣出證交稅（股票 0.3%／ETF 0.1%），
  可買股數含整股＋零股；**現金與持股一路延續**：換操作方式時持股不強制賣出，改由新方式的出場規則接手（停損以原進場價計算，
  多因子波段則用決策日近 20 日最低 × 0.97），上一期尚未成交的訊號作廢；最後一期可能不足 20 個交易日。
- **💰 頂部成果卡片**：「初始本金 ➔ 最終總資金」，以及**淨損益金額**、**盲測總報酬率**、**勝率**（一輪＝買進到全數出清，扣費後獲利的比例）、
  **最大回撤 MDD**、**平均賺賠比**（獲利交易平均報酬率 ÷ 虧損交易平均報酬率絕對值；需同時有賺有賠的完整交易，否則顯示「—」）。
  淨損益、總報酬率與最大回撤下方附同期買進持有（開始日開盤全額買進持有到底）的數字，勝率下方為完整交易輪數；並寫出盲測比買進持有多賺／少賺多少元、
  演練起訖日、交易日數、決策次數、換操作方式次數與券商。
- **📈 模擬總資金（元）每日變化**：藍色實線為盲測總資金、灰色虛線為買進持有、灰色點線為初始本金。
  總資金＝現金＋持股以當日收盤價扣除賣出手續費與證交稅後的價值。
- **📜 當時判斷與交易明細**：每一期先列一行 **🧭 本期決策**（決策日期、**AI 當時看到的過去市況依據**——例如
  「收盤站上 MA20／MA60、MA20 上揚、近 20 日漲幅 +8.0%、ATR、RSI、量能 → 判定為【多頭趨勢】」與過去 60 日回顧、**當時採用的操作方式**、
  決策日總資金），下面接著列出該期實際成交的 🔺 買進／🔻 賣出（日期、動作與原因、**買賣價格**、股數、賣出淨損益，以及
  **操作後總資金餘額**＝操作後現金＋持股 × 成交價）；期末未賣出的部位顯示「⏸️ 持有中」（以最新收盤價估算，已預扣賣出成本）。
- ⚠️ 未計滑價、漲跌停無法成交與除權息（使用未還原股價），過去績效不代表未來。
"""),
    ("6️⃣ 供應鏈全景與新訂單情報", """
**怎麼用**
1. 進入 **📈 個股深度分析工作區**，點第 4 個子分頁 **🔗 供應鏈全景與新訂單情報**。
2. 按 **🔍 掃描供應鏈與最新訂單情報**，系統以中文股名搜尋 Google News **近 60 天**新聞（股名查不到時改用代號）：
   - **搜尋組 A（新訂單與商業合作）**：`"股名" (訂單 OR 合作 OR 簽約 OR 大單 OR 擴產 OR 客戶)`，取最相關 **8 則**；
     另以 Yahoo 英文公司名（查無時用股票代號）搜尋英文國際合作消息，取 **4 則**。
   - **搜尋組 B（上中下游供應鏈與概念股）**：`"股名" (供應鏈 OR 上游 OR 下游 OR 供應商 OR 概念股)`，取最相關 **8 則**。
3. 新聞標題連同證交所／櫃買中心「官方產業別」與公開資訊觀測站「主要經營業務」交給 Gemini，整理出三大區塊：
   - 🤝 **近期新訂單、合作案與擴產動態表**：合作/下單對象、合作或訂單內容、揭露金額或規模、情報來源與日期
   - 🏭 **上中下游供應鏈全景圖**：⬆️ 上游（原料、零組件、設備供應商）／🎯 中游核心角色與競爭優勢／⬇️ 下游（終端應用、組裝廠、品牌大客戶）
   - ⚡ **供應鏈連動觀察重點**：哪個上游瓶頸或下游大客戶（如 NVIDIA、Apple、CSP 雲端巨頭）最直接影響未來營收
4. 報告下方列出 **📎 可查證的原始新聞清單**（標題、媒體、日期、原文連結），可點擊核對金額與細節。

**🧾 防幻覺規則**
- 新聞未提到金額時一律顯示「**新聞未揭露具體金額**」，AI 不可估算或編造數字；近 60 天沒有訂單新聞會如實說明。
- 新聞提到的廠商標註【新聞依據：編號】；依主要業務與產業常識推論的廠商標註【**產業常識，待查證**】，代號不確定時寫「代號待查證」。

**小提醒**
- 未設定 Gemini API Key 時仍可掃描並列出原始新聞，但不會產生 AI 報告。
- 掃描結果保留到當天，換股票或隔天需重新掃描；ETF 沒有單一公司供應鏈，結果僅供參考。
"""),
    ("7️⃣ 第一手情報源判讀（重訊＋籌碼＋爆量）", """
媒體新聞通常比股價慢半拍，系統另外直接串接官方第一手資料，在 **🏠 首頁**（按「⚡ 載入三大法人／融資融券／集保籌碼雷達」後顯示）
與 **📈 個股深度分析工作區** 最上方的
**⚡ 第一手異動與籌碼雷達**（個股工作區）以 5 張儀表卡呈現，頂部光條讓多空 1 秒判讀：
- 🏦 **三大法人買賣超**：外資、投信最新一日（大字）與近 5 日累計；外資＋投信當日合計 > 0 為偏多（紅）、< 0 偏空（綠）、0 中性（金）。
- ⚡ **即時量價**：MIS 成交價、漲跌幅膠囊、量比與今日／均量張數；🔥 爆量上漲為偏多，否則依漲跌判斷。
- 💳 **資券槓桿**（卡片標題：白話版「⚡ 散戶槓桿與軋空雷達」／專業版「⚡ 融資融券餘額與券資比動能」）：券資比（大字）、融資／融券餘額與近 3 日增減；🔥 主力潛在軋空為偏多、⚠️ 斷頭風險為偏空，其餘中性。
- 📦 **週集保千張大戶**（卡片標題：白話版「🐋 大戶 vs 散戶籌碼動向」／專業版「🐋 週集保千張大戶持股集中度」）：千張大戶持股比（大字）與週變化、散戶持股比；🔥 主力集中沉澱為偏多、⚠️ 大戶棄船為偏空，其餘中性。
- 💳 **外資借券賣出動能**（卡片標題：白話版「💳 外資借券放空力道」／專業版「💳 外資借券賣出動能」）：借券賣出餘額（大字）、
  **當日借券賣出占比＝當日借券賣出張數 ÷ 當日總成交張數 × 100**、近 3 日餘額增減與
  **3 日增幅＝近 3 日借券賣出餘額增加張數 ÷ 股本張數 × 100**（股本張數以實收資本額 ÷ 面額 10 元估算，面額不是 10 元的公司會有誤差）。
  🚨 **借券壓頂**（偏空）：餘額**連續 3 日增加**，且占比 > 5% 或 3 日增幅 > 0.5%；
  🔥 **借券強勢回補**（偏多）：餘額**連續 3 日減少**、3 日合計減少 > 3%，且收盤站上 MA20。
  資料來源為證交所 TWT93U／櫃買「信用額度總量管制餘額表」（全市場一張表各股共用；歷史日快取 24 小時、當日 30 分鐘重查），
  當日晚間公布前自動用最近一個已公布的交易日；不在表中的標的顯示「非借券標的」。首頁籌碼雷達表另有「借券餘額(3日變化,張)」欄與 🚨／🔥 訊號。
- 任一項查無資料時，該卡顯示「—」與原因（中性金色），其餘照常顯示。官方重訊、內部人申報預警與資料來源說明列在儀表卡下方。

**⚡ 第一手異動與籌碼雷達** 優先顯示：

| 情報 | 來源 | 更新頻率 | 怎麼看 |
|---|---|---|---|
| 🏛️ **官方源頭公告** | 證交所 `t187ap04_L`／櫃買 `mopsfin_t187ap04_O` 當日重大訊息 | 每 5 分鐘 | 記者寫新聞前的最源頭公告；與新聞說法不同時以官方為準 |
| 📰 **近期重要公告彙整**（畫面標籤「📰 公告新聞」） | Google News 近 7 天含「營收、法說會、除息、董事會、公開資訊觀測站」的新聞 | 約 15 分鐘 | 週末假日或當日該股沒有官方重訊時自動補上，標示「（近期重要公告彙整）」；屬媒體轉述，非官方原文 |
| 💰 **三大法人買賣超** | 證交所 T86 日報（上市）／櫃買三大法人 OpenAPI（上櫃） | 盤後約 16:00 公布 | 外資、投信**最新一日**與**近 5 個交易日累計**張數；紅色＝買超、綠色＝賣超（上櫃僅最新一日） |
| 🔥 **盤中爆量異動** | 證交所 MIS 即時報價（`mis.twse.com.tw`）：成交價 `z`、當日累積成交張數 `v`、昨收 `y` | 15 秒快取 | 量比＝今日累積成交張數 ÷ 前 5 個交易日均量（Yahoo 日 K）；**量比 > 1.8 且現價高於昨收** → 「🔥 主力異常爆量進場（領先新聞訊號）」 |
| ⚠️ **內部人申報賣股預警** | 證交所 `t187ap12_L`／櫃買 `mopsfin_t187ap12_O` 內部人持股轉讓事前申報 | 每 30 分鐘 | 持股或自選股的董監、大股東申報轉讓時亮紅色警示，顯示申報人、轉讓張數、方式與有效期間 |
| 💳 **融資融券（資券籌碼）** | 證交所 `MI_MARGN` 融資融券彙總（上市）／櫃買融資融券餘額（上櫃），取最近 4 個交易日 | 盤後約 21:00 公布；當日 30 分鐘重查、過去日期快取 1 天 | 顯示最新一日融資餘額、融券餘額、**券資比**與近 3 日融資／融券增減（張）；判讀規則見下方。不能融資融券的標的（例如全額交割股、部分 ETF）或查無資料時，儀表卡顯示「—」與「非信用交易標的或查無融資融券資料」 |
| 📦 **週集保（大戶籌碼集中度）** | 集保結算所「集保戶股權分散表」開放資料；官方只提供最新一週，由 GitHub Actions 每週存一份快照到 repo 的 `data/tdcc/` 累積歷史（最多保留 52 週） | 每週五資料日、週六公布；排程每週六台灣時間 12:00 抓取、週一 10:00 補抓 | 顯示最新一週千張大戶持股比、散戶（≤10 張）持股比與較前一週的變化（百分點）；查無資料時顯示「週集保暫無資料」 |

**判讀重點**
- 📈 **法人連續買超＋爆量上漲，但新聞還沒報導** → 可能是領先訊號，留意是否有後續重訊。
- 📉 **新聞寫利多，但法人大賣** → 小心「利多出貨」。
- ⚠️ **內部人申報轉讓** → 未來一段期間可能有籌碼賣壓（贈與、信託等方式不一定在市場賣出，請看轉讓方式）。
- 💳 **券資比（%）＝ 融券餘額 ÷ 融資餘額 × 100**（張數比）。價格以融資券資料最新日（含）以前的收盤計算，MA20＝近 20 日收盤平均：
  - 🔥 **主力潛在軋空行情**（紅色）：券資比 **> 30%**、收盤**站上 MA20**，且近 3 個交易日**每天**都是「資減券增」或「資券同增」（融券增加、融資有變動）。
  - ⚠️ **散戶死槓套牢，斷頭多殺多風險高**（綠色）：收盤**跌破 MA20**、近 3 日跌幅 **> 5%**，且融資餘額**連續 3 日逆勢增加**。
  - 融券餘額為 0 時常見於停券期間（股東會、除權息前強制回補），此時券資比顯示 0%。
  - 首頁雷達的「異動訊號」欄也會列出 🔥 主力潛在軋空／⚠️ 融資斷頭風險；AI 分析與每日戰報同步納入融資融券資料。
- 📦 **週集保**：**千張大戶持股比＝持股超過 1,000 張（1,000,001 股以上）的股數 ÷ 集保總股數 × 100**；
  **散戶持股比＝10 張（10,000 股）以下的股數 ÷ 集保總股數 × 100**。個股第 1 分頁「🐋 大戶 vs 散戶籌碼動向」（專業版「🐋 週集保千張大戶持股集中度」）
  以雙軸折線圖畫出最近 12 週走勢（左軸大戶、右軸散戶），並顯示千張大戶人數與總股東人數：
  - 🔥 **主力集中沉澱**（紅色）：千張大戶比**連續 2 週上升**且 2 週累計 **> 0.5 個百分點**，散戶比 2 週累計**下降 > 0.5 個百分點**。
  - ⚠️ **大戶棄船散戶接盤**（綠色）：千張大戶比**連續 3 週下降**且 3 週累計 **> 1.0 個百分點**，散戶比同期累計增加。
  - 快照從 2026-12-04 這週開始累積：只有 1 週時只顯示數值與「資料累積中」提示，滿 2 週起顯示走勢圖，滿 3～4 週才可能出現燈號；
    週與週之間缺漏（間隔超過 8 天）的區段不判斷燈號。快照檔讀取失敗時只顯示「週集保快照讀取失敗」提示，不影響其他區塊。
  - 首頁雷達「異動訊號」欄同步列出 🔥 主力集中沉澱／⚠️ 大戶棄船；AI 分析也會讀入週集保數據（每日戰報不含週集保）。
- 盤中量比只算到目前為止的累積成交量，開盤初期量比偏低屬正常。
- 即時報價快取 15 秒；開啟頂部「🟢 開啟盤中 30 秒自動更新」後雷達每 30 秒自動刷新，
  未開啟時按個股雷達的 **🔄 更新即時報價** 或任何操作即重新讀取。
  MIS 暫時無法連線時，量比自動改用 Yahoo 成交量（約延遲 15–20 分鐘）並在雷達下方提示。

**🤖 AI 分析權重**：所有 Gemini 分析（買賣點、產業願景、劇本推演、資金配置）都會優先採信官方重訊、三大法人、
量能異動與內部人申報，權重高於媒體二手新聞；發現「法人大買但新聞未報導」「新聞利多但法人大賣」或內部人申報賣股時，
會在報告開頭以「🚨 第一手情報警示」提醒，並標註【一手依據】。
"""),
    ("8️⃣ 每日盤後 Gmail 戰報（自動推播）", """
專案內建 GitHub Actions 排程（`.github/workflows/daily_report.yml` 執行 `daily_alert.py`），
**週一至週五台灣時間 16:17** 觸發排程，自動巡檢並寄出「📊 台股盤後重點與明日買賣點戰報」到你的 Gmail，通常約 **16:20 前後**送達。
排程刻意設在冷門的非整點分鐘（UTC `17 8 * * 1-5`），避開 GitHub Actions 整點／刻鐘的全球排程尖峰，減少排隊延遲。
GitHub 尖峰時偶爾會**整個略過**排程，所以另設兩班備援：**台灣時間 17:47 與 19:17**；備援執行會先查詢當天是否已有成功的戰報執行，
有就自動略過，不會重複寄信（只有主班沒觸發或失敗時才補寄）。

**巡檢哪些股票？**
1. 讀取 Supabase 雲端 `user_portfolios` 中 **`PORTFOLIO_EMAIL`（預設等於 `GMAIL_USER`）** 的資料，Email **不分大小寫**比對；
   找不到且資料表**只有 1 筆**使用者資料時，自動採用那一筆。請用**同一個 Email 登入網站**並同步。
2. 找到雲端資料時，**所有收藏的自選股＋所有持股（股數 > 0）合併去重**全部納入戰報；
   有填股數與買入均價的股票額外標註「**💼 我的真實持倉**」並計算帳面損益。
3. 雲端讀不到或沒有任何自選股／持股時，才改用 GitHub `WATCHLIST` 變數；沒設定則用預設 2330、2317、2454、0050。

**信件標題下方的雲端讀取狀態行**（一秒排查設定問題）
- ☁️ 綠字：`已從 Supabase 雲端同步帳號（你的 Email）的收藏與持股（共 X 檔，其中 💼 真實持倉 Y 檔）`
- ⚠️ 紅字：直接寫出原因，例如「未設定 SUPABASE_URL、SUPABASE_KEY（GitHub Secrets）」「雲端讀取失敗：錯誤訊息」、
  「資料表共 N 筆使用者資料，但找不到你的 Email（請設定 PORTFOLIO_EMAIL）」、
  「資料表沒有任何資料（anon key 可能被 RLS 擋住，請改用 service_role key；或網站尚未登入同步）」，並註明改用哪一份清單發送。

**戰報內容**
- 每檔收盤價與漲跌、成交張數與量比（證交所 MIS）、三大法人最新買賣超（T86／櫃買）、當日官方重訊、內部人申報轉讓，
  以及最近 4 個交易日的融資融券（融資餘額、券資比、🔥 主力潛在軋空／⚠️ 融資斷頭風險訊號，規則同第 7️⃣ 節）。
  另含最近 4 個交易日的借券賣出餘額（🚨 借券壓頂／🔥 借券強勢回補，列入規則引擎警示與數據總表的異動訊號）。
- 每封信固定有「📌 今日 3 大重點」「🚨 第一手情報警示」與**每一檔**的今日表現與籌碼、明日判斷、買賣點與停損止盈參考，優先由 Gemini AI 撰寫（只能引用提供的數字）。
- **AI 忙碌時會耐心重試**：依序輪換 `gemini-2.5-flash` → `gemini-3.5-flash` → `gemini-3.5-flash-lite` → `gemini-2.5-flash-lite`，
  每次失敗等 15 秒再換下一個，最多輪 2 圈、每批約 4 分鐘；金鑰錯誤或模型已下架則不等待，直接換下一個。
- 選用的 Claude 備援：在 GitHub Secrets 新增 `ANTHROPIC_API_KEY` 後，Gemini 沒能寫齊時會改用 Claude（依用量計費，該批股票的數據與持倉會送到 Anthropic）；沒設定就不啟用。
- **超過 5 檔自動分批**：「💼 真實持倉」與「⭐ 觀察收藏」分開請 AI 撰寫再合併（單批最多 8 檔），避免內容過長而失敗。
- **AI 沒回應也有完整內容**：改由**本地量化規則引擎**依官方數據產生同樣結構的戰報；AI 只漏寫某幾檔時，也只補那幾檔。
  信件開頭會註明這次由哪個 AI 模型或規則引擎產生。
- **規則引擎的多空計分**：收盤站上／跌破 MA20、站上／跌破 MA60、MA5 高於／低於 MA20、三大法人買超／賣超、量比 > 1.8 的上漲／下跌，各 ±1 分；
  潛在軋空 +1、內部人申報轉讓 −1、融資斷頭風險 −2、🚨 借券壓頂 −2、🔥 借券強勢回補 +1（規則同第 7️⃣ 節）。**≥ 2 分偏多、≤ −2 分偏空，其餘觀望**。
- **規則引擎的持倉建議**（由上而下，符合即採用）：
  跌破「前 20 日低點（不含當日）× 0.97」，或跌破該低點且虧損又偏空 → **停損出場**；
  跌破該低點但仍獲利、獲利且距 20 日壓力 2% 以內、或獲利 ≥ 20% 且跌破 MA20 → **分批止盈**；其餘 → **續抱**（報價或日 K 資料不足時也暫列續抱，並會註明）。
- **規則引擎的警示條件**：跌破前 20 日低點、內部人申報、融資斷頭風險、爆量上漲、潛在軋空、官方重訊，
  以及三大法人買賣超達當日成交量 10% 以上且與股價方向或消息面不一致（法人與報價為同一天才比較）。
- 有持股時：信件開頭顯示**持股帳面預估淨損益總計**，每檔持股都會給出「**明日持倉建議：續抱／分批止盈／停損出場**」，
  並依買入均價、淨損益%、停損參考價與壓力價說明理由（損益以牌告手續費 0.1425% 與證交稅預扣，未計退傭，可能與網站所選券商略有差異）。
- 信件下方附**程式直接產生、未經 AI 的數據總表**（含融資餘額／券資比欄與持倉淨損益欄），方便核對。未設定 Gemini Key 時，戰報內容全部由規則引擎產生。
- 非交易日（國定假日）會自動略過不寄。
- **絕不無聲失敗**：每個步驟（雲端持股、報價籌碼、單檔整理、AI／規則引擎、組信）都有獨立防護，某一步出錯只記錄錯誤、其餘照常；
  信件開頭會以紅框列出「⚠️ 本次執行有部分步驟出錯」的錯誤摘要。連完整戰報都組不出來時，改寄只含錯誤摘要與已取得報價的**簡化版**；
  流程整個中斷時也會嘗試寄出「執行異常通知」。寄信遇到連線失敗會間隔 30 秒最多重試 3 次（密碼錯誤則不重試）。
  若整個資料蒐集都失敗而無法判斷是否開盤，平日仍會寄出錯誤通知。

**設定步驟（只需一次）**
1. Gmail 帳號開啟「兩步驟驗證」，到 Google 帳戶「應用程式密碼」產生一組 16 碼密碼。
2. GitHub 專案 → **Settings → Secrets and variables → Actions**：
   - **Secrets**：`GEMINI_API_KEY`、`GMAIL_USER`（你的 Gmail）、`GMAIL_APP_PASSWORD`（上一步的應用程式密碼）、
     `SUPABASE_URL`、`SUPABASE_KEY`（讀取雲端持股，與網站相同）、`ANTHROPIC_API_KEY`（選用，Claude 備援）
   - **Variables**（選用）：`WATCHLIST`（例：`2330.TW,2317.TW,2454.TW,0050.TW`）、`MAIL_TO`（另寄其他信箱）、
     `PORTFOLIO_EMAIL`（網站登入 Email 與 Gmail 不同時填寫）
3. 到 **Actions → Daily TW Stock Report → Run workflow** 手動一鍵測試發信（預設勾選「非交易日也強制寄送」）。
4. 在自己的電腦想先看內容、不寄信：執行 `python daily_alert.py --dry-run`，戰報會印在終端機並存成 `test-results/daily_alert_preview.html`。

⚠️ 網站只有**登入後**才會把自選股與持倉寫入雲端；未登入時資料只在網址與瀏覽器，戰報讀不到，會依 `WATCHLIST` 或預設清單巡檢。
GitHub 免費版排程仍可能延遲數分鐘，偶爾更久甚至略過（已有 17:47、19:17 兩班備援），送達時間不保證；當天都沒收到時可到 Actions 手動 Run workflow 補寄。若當日三大法人或融資融券資料在執行時尚未公布，戰報會自動改用最近一個已公布的交易日資料。金鑰只存在 GitHub Secrets，不會寫進程式碼；
GitHub Actions 執行紀錄只印檔數與執行狀態，Email 與股票代號一律遮蔽。

**🚨 持股重大訊息即時 Email 快報**（`.github/workflows/mops_realtime_alert.yml` 執行 `mops_realtime_alert.py`）
- **台灣時間每天（含週末）08:07～23:22，每 15 分鐘巡邏一次**（07、22、37、52 分；半夜休眠）。只看 Supabase 雲端的 **💼 真實持倉（股數 > 0）**；
  雲端讀不到時改用 GitHub `WATCHLIST` 變數或預設名單，並在信中註明是降級名單。
- 資料來源為證交所／櫃買中心**當日重大訊息** OpenAPI（`t187ap04_L`、`mopsfin_t187ap04_O`，官方端點 15 秒超時）。兩個市場都讀不到時該班不寄信、下一班再試。
- **同一則重訊只寄一次**：指紋＝SHA-256（代號｜發言日期時間｜主旨）前 20 碼，只存指紋與寄出時間（**不含股票代號**），保留 7 天；
  存在 GitHub Actions cache（`.alert_state/`），**不提交到 repo**、不寫 Supabase。寄信成功才記錄，失敗下一班會重寄。
- **首次執行或 cache 遺失**時，發言時間早於 60 分鐘前的重訊一律標為已讀，只寄最近 60 分鐘內的新重訊，避免一次轟炸；單次最多處理 10 則。
- 每封信列出每則重訊的：**📌 一句話白話翻譯**、**⚖️ 多空影響快評**（偏利多／偏利空／中性例行公告＋事件標籤）、**💼 持倉對照**
  （持有股數與張數、均價、現價、預扣牌告手續費與證交稅的預估淨損益）、**📋 官方重訊完整主旨、發布時間與符合條款**。
  同一班有多則時合併成一封。主旨格式：`🚨【持股重訊快報】華通(2313) 發布最新重大訊息（偏利多／法說會）`，多則時為「… 等 N 則最新重大訊息」。
- 快評依序由 **Gemini**（`gemini-2.5-flash` → `gemini-3.5-flash` → `gemini-3.5-flash-lite`）產生；有設定 `ANTHROPIC_API_KEY` 時 Gemini 失敗才改用 Claude（依用量計費）；
  都失敗時用**本地關鍵字規則**：庫藏股、營收創新高、法說會／法人說明會、取得訂單、得標、股利、財測上修、轉虧為盈、策略合作 → 偏利多；
  處分、減資、注意股、處置股、全額交割、虧損、財測下修、停工停產、意外事故、違約、訴訟裁罰、下市、背書保證／資金貸與、經營層異動 → 偏利空
  （兩者都有時利空優先）；其餘為中性例行公告。
- **測試**：到 **Actions → MOPS Realtime Alert → Run workflow** 勾選「寄一封樣本信」，會取持股最新一則重訊（持股今天都沒有時取全市場最新一則）寄出，不影響已寄紀錄；
  本機可執行 `python mops_realtime_alert.py --dry-run` 只印內容不寄信。
- 送達時間取決於官方 OpenAPI 更新與 GitHub 排程（尖峰時可能延遲或略過），**不保證即時**。權限只有 `contents: read`，所有 Action 釘選 commit SHA；
  使用與每日戰報相同的 Secrets，不需另外設定。公開 repo 的 Actions 執行時間免費。
"""),
    ("9️⃣ 常見問題排解（FAQ）", """
- **Q：AI 顯示暫時高負載（503）或無回應？**
  A：系統會自動等待重試，仍失敗就切換備援模型（結果末尾會註明）。稍等幾秒或**重新點擊按鈕**即可。
- **Q：自選股或持倉不見了？**
  A：請從之前加入的**書籤**打開，或貼上備份的完整網址（見第 2️⃣ 節）。
- **Q：看不到 AI 分析？**
  A：需設定 Gemini API Key（後台 Secrets 或左側「🤖 AI 設定」手動輸入）；未設定時仍可使用量化技術面分析。
- **Q：網站打開很慢？**
  A：首頁預設只載入報價與資產等輕量資料（見第 1️⃣ 節「⚡ 秒開載入機制」）；第一次開啟或 Streamlit Cloud 剛從休眠喚醒時，
  需要先下載官方盤後行情並建立快取，之後的操作會快很多。籌碼雷達、海選與河流圖都是按下按鈕才讀取。
- **Q：股價好像不是即時的？**
  A：日 K 的**最新交易日以證交所／櫃買中心官方盤後資料為主**（每 15 分鐘檢查一次，通常收盤後約 1 小時內更新），
  更早的歷史與當天盤中的日 K 來自 Yahoo Finance（約 15–20 分鐘延遲）；即時成交價請看「⚡ 即時量價」（證交所 MIS，15 秒更新）。

⚠️ **免責聲明**：本系統所有數據、模擬與 AI 分析僅供投資研究參考，不構成任何投資建議；投資前請自行判斷並承擔風險。
"""),
    ("🔟 AI 研發顧問團與每週驗收信", """
本專案內建「全主動五大 AI 角色研發與資安審核顧問團」，**不需要你出題或提案**，會主動找出網站的分析盲點、體驗問題與新功能機會；
**五個角色都只做唯讀分析，不會修改網站程式碼**。

**👥 五大 AI 角色（Claude Code 自訂指令，放在 `.claude/commands/`）**
| 指令 | 角色 | 做什麼 |
|---|---|---|
| `/quant-advisor` | Skill 3｜資深台股投研顧問 | 從技術派、籌碼派（大戶千張持股比／分點主力／融資券）、基本面估值派（月營收 YoY／本益比河流圖／毛利率）、總經輪動派四個維度打分，列出最該補齊的 3 個專業判斷模型 |
| `/monthly-optimizer` | Skill 1｜產品進化顧問 | 巡檢現有介面與功能，提出 3～4 個提升實用性與操作流暢度的優化方向 |
| `/feature-architect` | Skill 5｜主動式新功能架構設計師 | 吸收投研與體驗巡檢的發現，主動設計 2～3 個全新功能架構藍圖（UI 位置、免費官方資料來源、計算公式、防呆機制），並在同一流程切換為首席風控官審查，只為通過的設計產出完整施工指令 |
| `/skill-scout` | Skill 4｜AI 工具與 Skill 獵人 | 依本專案技術棧推薦 3～4 個實用 Skill／自動化工作流，說明用途、痛點與所需權限（只推薦不安裝） |
| `/plan-auditor` | Skill 2｜首席風控與架構審核官 | **最高權限最終守門員**：同時審查所有新功能架構與推薦的新 Skill／工具 |

- 建議在 Claude Code 依序執行：`/quant-advisor` → `/monthly-optimizer` → `/feature-architect` → `/skill-scout` → `/plan-auditor`。
- **資安判定**：✅ 安全通過／⚠️ 需設防限制／❌ 資安駁回。新功能檢查 Secrets、Supabase RLS、Google 登入與第三方套件風險；
  每個新 Skill／工具檢查是否讀取 `SUPABASE_KEY`、`GEMINI_API_KEY`、`GMAIL_APP_PASSWORD` 等敏感環境變數、
  是否引入未驗證的第三方套件或外部連線、是否遵守最小權限原則。另評估 API 免費額度與載入速度風險。
- **重要等級**：P0 緊急安全／P1 高價值實用／P2 體驗微調／REJECT 駁回，並排出施工優先順序；通過審核的項目附上可直接複製貼給 Claude Code 的完整施工指令。
- 🚦 **三級風險自動放行制**（每項另標風險級別；同時符合多級取最高，有疑慮往上一級判）：
  - 🟢 **Level 1 低風險 → 自動核准、免詢問直接施工**：純視覺排版美化、微互動動畫與間距、UI 文字說明、純本地記憶體／Session 快取優化，
    且不涉及金鑰、不改 Supabase 資料表結構或 RLS、不新增外部網路請求或套件、HTML 只輸出固定字串或已跳脫的值、不改變計算結果。
  - 🟡 **Level 2 中風險 → 檢查後施工**：新增免費官方 Open Data 端點、新增 Python 套件、修改核心計算邏輯、新增唯讀 GitHub Action；
    先檢查 API 限流、快取時間與記憶體用量，不需等待確認。
  - 🔴 **Level 3 高風險 → 強制攔截，需使用者確認**：金鑰／Secrets、Supabase 安全規則或資料表結構、Google 登入流程、外部未知來源腳本、
    hook、MCP Server、有寫入權限或會讀取 Secrets 的 GitHub Action。
  - 自動放行只省掉等待確認的步驟；同步更新本手冊、金鑰不可寫死、不在本機啟動伺服器等規範一律照常遵守。
- 🔒 **鐵律：所有新功能架構與推薦的新 Skill、外部工具或套件，都必須先經首席風控審核官資安審查通過（非 REJECT）才能實裝**；
  🟢 Level 1 審查通過即自動施工，🔴 Level 3 須另經使用者確認。

**🧰 開發把關工具（已通過首席風控審核後實裝）**
| 工具 | 類型 | 做什麼 |
|---|---|---|
| 🛡️ 提交前自動把關（`.githooks/pre-commit`） | Git Hook | 每次 `git commit` 自動執行：① **離線語法檢查**（對所有追蹤中的 `.py` 執行 `py_compile`，失敗即中斷並顯示檔案與行號）；② **金鑰外洩掃描**（暫存區新增的行含 Google `AIza…` 金鑰、Supabase JWT／`sb_secret_` 金鑰、`sk-` 金鑰、Gmail 應用程式密碼、`st.secrets[...] = "..."` 或 `*_API_KEY`／`*_PASSWORD`／`*_SECRET`／`*_TOKEN` 直接給值時阻擋，顯示時自動遮蔽）。不連網、不裝套件；新電腦複製專案後需執行一次 `git config core.hooksPath .githooks` 啟用 |
| `/secret-leak-detector` | Claude Code 指令 | 人工判讀版金鑰掃描：檢查暫存區（無暫存時看未暫存變更）與是否誤加入 `.streamlit/secrets.toml`、`.env`、憑證檔，逐筆列出遮蔽後內容與修正方式；金鑰若曾 push 需到服務後台撤銷重發 |
| `/sync-manual-auditor` | Claude Code 指令 | 掃描 `git diff` 修改到的函式、門檻、公式、排程與指令，比對 `USER_MANUAL`／`MANUAL_TIPS`，列出遺漏／過時／幽靈功能並附建議修訂文字 |
| `/sync-manual-updater` | Claude Code 指令 | 讀取 `git diff` 分析異動的函式與邏輯，**直接修補** `USER_MANUAL`／`MANUAL_TIPS`（白話版與專業版都寫）；只允許修改這兩個手冊常數，不連網、不讀金鑰、不 commit |
| `/api-resilience-checker` | Claude Code 指令 | 純唯讀靜態巡檢 `app.py`、`market_scan.py`、`firsthand.py`、`daily_alert.py` 的外部請求：timeout（網站 4 秒；每日戰報刻意調長為 30 秒）、try-except、降級備援與快取 TTL，列出最該優先修的 3 處 |
| 🩺 API 存活健檢（`.github/workflows/api_health.yml` 執行 `api_health.py`） | GitHub Action | **每週日台灣時間 20:00**（也可手動 Run workflow）輕量 Ping 證交所 OpenAPI、證交所 T86、櫃買 OpenAPI、yfinance、Supabase（Auth 健康檢查端點）與 Gemini（模型清單，不耗生成額度）；任一失敗 workflow 亮紅燈，GitHub 會寄失敗通知；日誌只印狀態碼與耗時，不印金鑰；未設定 Supabase／Gemini Secrets 時略過 |
| 📦 週集保快照（`.github/workflows/tdcc_weekly.yml` 執行 `tdcc_snapshot.py`） | GitHub Action | **每週六台灣時間 12:00**、週一 10:00 補抓（也可手動 Run workflow）下載集保戶股權分散表，計算每檔千張大戶比、散戶比與人數，存成 `data/tdcc/資料日.csv` 並只 commit 這個資料夾（暫存區出現其他檔案即中止）；套件與 Action 皆固定版本／SHA；同一資料日已存在會略過，超過 52 週的舊檔自動刪除；不需要任何 Secrets |
| 🔒 Actions 版本稽核（`.github/workflows/actions_version_audit.yml` 執行 `actions_audit.py`） | GitHub Action | **每月 1 日台灣時間 10:23**（也可手動 Run workflow）解析所有工作流的 `uses:`，向 GitHub API 查詢各 Action 最新正式版並標示「⚠️ 有新主版本」；具寫入權限的工作流若有 Action 未釘選 40 碼 commit SHA 即亮紅燈。只有 `contents: read`、不寫 repo、不讀任何自訂 Secrets；只回報、不會自動升級 |
| 🎨 `design-taste-frontend` | 外部 Skill（`Leonxlnx/taste-skill`） | 視覺設計美學原則（排版一致、邊界對齊、微互動、避免模板感）；已移除原檔會執行外部腳本的 hook，只在輸入 `/design-taste-frontend` 時載入，僅作參考 |
| ✨ `emil-design-eng` | 外部 Skill（`emilkowalski/skills`） | Emil Kowalski 設計工程與微互動規範（按壓回饋、動畫時長與緩動曲線、減少動態效果）；純指引 |
| 🎭 `playwright-cli` | 外部 Skill（`microsoft/playwright-cli`） | 自動化瀏覽器驗收與截圖：只測試部署在 Streamlit Cloud 的網站；CLI 只裝在開發者本機（不進 `requirements.txt`）；不連使用者自己的瀏覽器、不讀取或儲存 Cookie；截圖與快照存到已忽略的 `test-results/`、`.playwright-cli/`，不會上傳 |

**📬 每週一自動驗收信**
- GitHub Actions（`.github/workflows/weekly_review.yml` 執行 `weekly_review.py`）於**每週一台灣時間 09:00** 自動執行，
  也可到 **Actions → Weekly AI Site Review → Run workflow** 隨時手動測試。
- 用 Gemini 依序扮演五個角色自動接力，寄出「🩺 每週網站主動研發設計與資安驗收報告」到 `GMAIL_USER`（另設 `MAIL_TO` 變數可改寄其他信箱）：
  **Part 1** 投研顧問知識派別缺口 → **Part 2** 產品進化顧問體驗優化建議 → **Part 3** 新功能架構設計師的 2～3 個新功能藍圖
  → **Part 4** Skill 獵人推薦清單 → **Part 5** 首席風控審核官對 Part 3 與 Part 4 的逐條總審與完整施工指令。
- 只把程式大綱（函式名稱與說明）、依賴清單、工作流、`CLAUDE.md` 與本使用手冊送給 Gemini，送出前會遮蔽疑似金鑰的字串；
  不讀取 Supabase、不修改任何檔案。某一部分 AI 產生失敗時，信中會標示該部分失敗，其餘照常寄出。
- **🔍 寄出前查核**（`review_check.py`，寄信前一定執行）：五個角色寫完後，先用程式逐條檢查再寄出——
  ① **資料來源**：對照「已實測驗證的端點清單」（例如 `t187ap05_L` 是月營收不是季報、`t187ap13_L` 是內部人申報不是融資融券、
  OpenAPI `MI_INDEX` 只有最新一日、`SFI-0402` 查無公開 API），用錯用途或無法查證即判 ❌；不在清單內的官方網域網址會實際連線測試（每次最多 8 個，不帶任何金鑰）。
  ② **函式／檔案**：報告說要修改的函式或檔案不存在於程式中即標 ⚠️。
  ③ **公式陷阱**：兩個漲跌幅／成長率直接相除（大盤下跌時正負顛倒）判 ❌；毛利率等比率變化寫成 % 而非「個百分點」標 ⚠️。
  ④ **風險分級**：依 `CLAUDE.md` 三級規則重判每段施工指令（讀取 Secrets、hook、MCP、Supabase 結構／RLS、OAuth、具寫入權限的 Action 一律 🔴；
  官方端點、套件、核心公式、新 Action 至少 🟡），標太低就修正；「禁止讀取 .env」這類否定句不算。
  接著由 Gemini「查核官」補查程式規則抓不到的錯誤（除以 0、單位不一致、重複計算、與既有功能重複等）。
  有問題的施工指令會在 `<pre>` 開頭加上 **【寄出前查核修正｜施工時以此為準】**，複製時會一起帶走；信件最上方列出查核結果，
  主旨加上「查核 ❌N ⚠️M（已加註修正）」。查核本身失敗時仍會寄信，但會註明本週內容未經查核。各角色也會先拿到同一份已驗證端點清單。
- 使用與每日戰報相同的 GitHub Secrets：`GEMINI_API_KEY`、`GMAIL_USER`、`GMAIL_APP_PASSWORD`；未設定 Gemini Key 時只寄出設定提醒信。
"""),
]


MANUAL_TIPS = [
    ("🔖 必做：加入書籤", "新增自選股或修改持倉後按 `Ctrl + D`，下次從書籤打開資料才會完整保留。"),
    ("🧾 損益已扣成本", "損益已預扣賣出手續費與證交稅，另估次月退傭，與券商 APP 對帳一致。"),
    ("🤖 AI 有憑有據", "每項理由都標註【數據依據】或【新聞依據】，可點原文連結查證。"),
]


def page_manual() -> None:
    st.title("📖 系統使用手冊與操作指南")
    st.caption("10 大實戰教學，點選下方分頁切換章節；左側選單可隨時切回其他功能。")
    for col, (head, body) in zip(st.columns(len(MANUAL_TIPS)), MANUAL_TIPS):
        with col.container(border=True):
            st.markdown(f"**{head}**")
            st.caption(body)
    for tab, (_, body) in zip(st.tabs([t for t, _ in USER_MANUAL]), USER_MANUAL):
        with tab, st.container(border=True):
            st.markdown(body)


with st.sidebar:
    st.markdown("<div class='tw-brand'><b>⚡ 台股 AI 量化戰情室</b><span>TW STOCK QUANT TERMINAL</span></div>",
                unsafe_allow_html=True)  # 固定字串的品牌標頭
    sync_watchlist_storage()
    if st.session_state.get("nav_page") not in PAGES:  # 改名前的舊標籤（雲端更新時仍開著的分頁）→ 對應到新短標題
        st.session_state.nav_page = LEGACY_PAGES.get(st.session_state.get("nav_page"), PAGE_HOME)
    st.markdown("<div class='tw-nav-label'>🧭 功能導航選單</div>", unsafe_allow_html=True)
    with st.container(key="tw_nav"):  # 只改造這組導覽 radio 的外觀；路由仍由 key="nav_page" 決定
        st.radio("前往", PAGES, key="nav_page", label_visibility="collapsed", width="stretch")

    st.divider()
    st.header("💵 可用資金預算")
    st.session_state.setdefault("budget_in", int(st.session_state.budget))
    st.number_input("可用資金預算（NTD 元）", key="budget_in", min_value=1000, max_value=10**9, step=1000,
                    on_change=on_budget_change,
                    help="輸入想投入的金額，AI 會從全市場海選出這筆錢買得起的新潛力股，並設計 3 套購買組合。")
    st.button("🚀 幫我規劃這筆資金怎麼買", type="primary", on_click=start_budget_plan, width="stretch",
              key="btn_budget_sidebar")

    st.divider()
    st.header("📈 個股設定")
    st.text_input("股票代號（上櫃用 .TWO）", key="symbol_input", on_change=go_stock_page,
                  help="輸入代號後按 Enter，會直接進入個股深度分析工作區。")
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
    for i, sym in enumerate(st.session_state.watchlist):
        with st.container(key=f"tw_wl_{'on_' if sym == symbol else ''}{i}"):  # 卡片式列表；目前標的以金色邊條標示
            r1, r2, r3 = st.columns([1.6, 1.0, 1.0], gap="xxsmall", vertical_alignment="center")
            mark = "<i class='tw-wl-mark'>▶</i>" if sym == symbol else ""  # 三角形獨立一欄，代號與名稱首字對齊
            r1.markdown(f"<div class='tw-wl'>{mark}<div class='tw-wl-txt'><b>{esc(load_name(sym))}</b>"
                        f"<span>{esc(sym)}</span></div></div>", unsafe_allow_html=True)
            r2.button("分析", key=f"view_{sym}", on_click=view_stock, args=(sym,), width="stretch")
            r3.button("刪除", key=f"del_{sym}", on_click=remove_stock, args=(sym,), width="stretch")

    if st.session_state.watchlist:
        n_pos = len(st.session_state.positions)
        sb_msg = (st.session_state.get("trade_msg") or ("",))[0] == "sb"  # 剛記帳完自動展開，讓結果看得到
        with st.expander(f"💰 編輯持倉成本（{n_pos} 筆）", expanded=sb_msg):
            st.session_state.setdefault("broker_sel", st.session_state.broker_code)
            st.selectbox("🏦 選擇下單券商", list(BROKERS), key="broker_sel", on_change=on_broker_change,
                         format_func=lambda c: BROKERS[c][0],
                         help="依券商電子下單折數與最低手續費計算買賣手續費；持有 < 1000 股套用零股低消。")
            if st.session_state.broker_code == "custom":
                st.session_state.setdefault("broker_disc_in", float(st.session_state.broker_disc))
                st.session_state.setdefault("broker_min_in", int(st.session_state.broker_min))
                b1, b2 = st.columns(2)
                b1.number_input("自訂折數（0.00~1.00）", key="broker_disc_in", min_value=0.0, max_value=1.0,
                                step=0.01, format="%.2f", on_change=on_custom_fee_change,
                                help="例如 2.8 折填 0.28；不打折填 1.00；免手續費填 0。")
                b2.number_input("最低手續費（元）", key="broker_min_in", min_value=0, max_value=1000, step=1,
                                on_change=on_custom_fee_change)
            r = fee_rule()
            st.caption(f"目前費率：電子下單 {discount_text(r['discount'])}、{min_fee_text(r)}。")
            st.markdown("**💵 可用資金管理**")
            st.session_state.setdefault("cash_in", int(st.session_state.cash))
            st.number_input("目前可用現金（NTD 元）", key="cash_in", min_value=0, max_value=10**11, step=1000,
                            on_change=on_cash_change,
                            help="用於「資金可買股數與攤平試算」與「AI 資金配置規劃」；只存在你的瀏覽器與網址中。")
            st.markdown("**📝 持倉記帳**")
            show_trade_msg("sb")
            mode_switch("pos_mode", POS_MODES, "sb")  # 買入／賣出／校準 三顆彩色分段按鈕
            if st.session_state.pos_mode == POS_MODES[0]:
                render_trade_panel("sb", "buy", st.session_state.watchlist)
            elif st.session_state.pos_mode == POS_MODES[1]:
                render_trade_panel("sb", "sell", st.session_state.watchlist)
            else:
                st.caption("股數 1000 = 1 張；沒有持有就保持 0。填完按最下方「確認校準持倉」。")
                for sym in st.session_state.watchlist:  # 第一次顯示時由已存持倉帶入預設值
                    p = st.session_state.positions.get(sym, {})
                    st.session_state.setdefault(f"pos_sh_{sym}", int(p.get("shares", 0)))
                    st.session_state.setdefault(f"pos_px_{sym}", float(p.get("cost", 0.0)))
                with st.form("pos_form", border=False):
                    for sym in st.session_state.watchlist:
                        st.markdown(f"**{load_name(sym)}** <span style='opacity:.6'>{sym}</span>", unsafe_allow_html=True)
                        p1, p2 = st.columns(2)
                        p1.number_input("持有股數", key=f"pos_sh_{sym}", min_value=0, max_value=10**9, step=1000)
                        p2.number_input("買入均價（元）", key=f"pos_px_{sym}", min_value=0.0, max_value=999999.0,
                                        step=0.5, format="%.2f",
                                        help="請填券商 APP 顯示的成交均價（已含買進手續費），損益才會與 APP 一致。")
                    st.form_submit_button("確認校準持倉", on_click=save_positions, type="primary", width="stretch",
                                          key="sb_submit_cal")
    if lvl := asset_level(period):
        st.markdown(f"<div style='font-size:13px;margin:4px 0'>📊 <b>資產水位</b><br>{lvl['text']}</div>",
                    unsafe_allow_html=True)
    if st.session_state.get("cloud_state") == "on":
        st.caption("💾 清單與持倉已同步到雲端（依登入 Email 分開保存），同時保留網址與瀏覽器備份。")
    else:
        st.caption("💾 清單與持倉只保存在你自己的瀏覽器與網址中（網站不會集中儲存，與其他使用者完全分開），"
                   "重新整理或網站更新後都會保留；也可加入書籤或換裝置開啟。")

    st.divider()
    render_cloud_panel()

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
    st.caption("資料來源：日 K 以證交所／櫃買中心官方盤後為主（最新交易日），更早的歷史與盤中走勢用 Yahoo Finance；"
               "新聞來自 Google News")

    st.divider()
    init_ui_theme()
    with st.expander("🎨 介面外觀與配色", expanded=False):
        st.selectbox("主題配色", list(UI_THEMES), key="ui_theme", format_func=lambda k: UI_THEMES[k][0],
                     help="只改變畫面配色；台股紅漲綠跌顏色在任何配色下都不變。選擇會記在網址中，重新整理後保留。")
        if st.session_state.ui_theme == "custom":
            c_bg, c_ac = st.columns(2)
            c_bg.color_picker("背景主色", key="ui_bg")
            c_ac.color_picker("主題強調色", key="ui_accent",
                              help="控制左側導覽選中指示條、主要按鈕、選中分頁與目前自選股的亮色。")
            pal = ui_palette()
            st.caption(f"文字已依背景亮度自動切換為{'淺色' if pal['dark'] else '深色'}"
                       f"（對比 {contrast(pal['bg'], pal['text']):.1f}:1）。")
    st.radio("🗣️ 閱讀風格模式", list(LANG_MODES), key="lang_mode", format_func=LANG_MODES.get, horizontal=True,
             help="🌱 白話好懂：生活化說法、零門檻；📊 專業術語：標準投研術語（MDD、券資比、P/E River 等）。"
                  "同時切換之後產生的 AI 報告語氣；選擇記在網址中，重新整理後保留。")
st.markdown(palette_css(ui_palette()), unsafe_allow_html=True)  # 顏色皆已通過 #RRGGBB 白名單

# 同步到網址參數，加入書籤即可保存自選股與目前查看的股票
st.query_params["wl"] = ",".join(st.session_state.watchlist)
if st.session_state.positions:
    st.query_params["pos"] = format_positions(st.session_state.positions)
elif "pos" in st.query_params:
    del st.query_params["pos"]
st.query_params["broker"] = st.session_state.broker_code
if bfee := custom_fee_param():
    st.query_params["bfee"] = bfee
elif "bfee" in st.query_params:
    del st.query_params["bfee"]
if st.session_state.cash > 0:
    st.query_params["cash"] = str(st.session_state.cash)
elif "cash" in st.query_params:
    del st.query_params["cash"]
st.query_params["budget"] = str(st.session_state.budget)
st.query_params["s"] = symbol
st.query_params["p"] = PAGE_PARAM[st.session_state.nav_page]
st.query_params["ui"] = st.session_state.get("ui_theme", UI_DEFAULT)
st.query_params["lang"] = lang_mode()
for _k, _param in UI_PARAM.items():  # 自訂調色盤才記錄顏色（不含 #）
    _v = valid_hex(st.session_state.get(_k))
    if st.session_state.get("ui_theme") == "custom" and _v:
        st.query_params[_param] = _v[1:]
    elif _param in st.query_params:
        del st.query_params[_param]
cloud_save()  # ☁️ 登入者：自選股／持倉／現金／券商有變動時即時 upsert 到 Supabase

# =====================================================================
# ⚡ 第一手源頭資訊引擎（官方重訊／三大法人／內部人申報／盤中爆量）— 快取包裝與雷達區塊
# =====================================================================
@st.cache_data(ttl=300, max_entries=1, show_spinner=False)
def load_material() -> tuple[dict[str, list[dict]], list[str]]:
    """上市 t187ap04_L＋上櫃 mopsfin_t187ap04_O 當日即時重大訊息（每 5 分鐘更新）。"""
    return fh.fetch_material()


@st.cache_data(ttl=1800, max_entries=1, show_spinner=False)
def load_insider() -> tuple[dict[str, list[dict]], list[str]]:
    """上市 t187ap12_L＋上櫃 mopsfin_t187ap12_O 內部人持股轉讓事前申報。"""
    return fh.fetch_insider()


@st.cache_data(ttl=86400, max_entries=12, show_spinner=False)
def _load_t86_past(day: str) -> dict | None:
    return fh.fetch_t86(day)  # 連線失敗會拋錯、不快取


@st.cache_data(ttl=900, max_entries=2, show_spinner=False)
def _load_t86_today(day: str) -> dict | None:
    return fh.fetch_t86(day)  # 當日盤後約 16:00 後公布，15 分鐘重查


@st.cache_data(ttl=1800, max_entries=1, show_spinner=False)
def load_tpex_insti() -> tuple[str | None, dict[str, dict]]:
    return fh.fetch_tpex_insti()


INSTI_DAYS = 5  # 「近期」三大法人累計的交易日數


def load_t86_recent(n: int = INSTI_DAYS) -> list[tuple[str, dict]]:
    """由新到舊取最近 n 個有資料的交易日 T86（略過假日與尚未公布的當日）。"""
    today = pd.Timestamp.now(tz=TZ).strftime("%Y%m%d")
    out = []
    for day in fh.recent_weekdays(n + 7):
        try:
            table = (_load_t86_today if day == today else _load_t86_past)(day)
        except Exception:  # noqa: BLE001
            continue
        if table:
            out.append((day, table))
        if len(out) >= n:
            break
    return out


@st.cache_data(ttl=86400, max_entries=16, show_spinner=False)
def _load_margin_past(day: str, otc: bool) -> dict | None:
    return fh.fetch_margin_trading(day, otc)  # 連線失敗會拋錯、不快取


@st.cache_data(ttl=1800, max_entries=4, show_spinner=False)
def _load_margin_today(day: str, otc: bool) -> dict | None:
    return fh.fetch_margin_trading(day, otc)  # 當日約 21:00 後公布，30 分鐘重查


MARGIN_DAYS = 4  # 取最近 4 個交易日的融資融券餘額 → 3 日連續變化


def margin_history(symbol: str, n: int = MARGIN_DAYS) -> list[tuple[str, dict]]:
    """由新到舊最近 n 個交易日的融資融券餘額；非信用交易標的（表中沒有此代號）回傳空清單。"""
    code, otc = symbol.split(".")[0], symbol.endswith(".TWO")
    today = pd.Timestamp.now(tz=TZ).strftime("%Y%m%d")
    out = []
    for day in fh.recent_weekdays(n + 7):
        try:
            table = (_load_margin_today if day == today else _load_margin_past)(day, otc)
        except Exception:  # noqa: BLE001
            continue
        if not table:
            continue
        if code not in table:
            return []
        out.append((day, table[code]))
        if len(out) >= n:
            break
    return out


@st.cache_data(ttl=86400, max_entries=16, show_spinner=False)
def _load_sbl_past(day: str, otc: bool) -> dict | None:
    return fh.fetch_sbl(day, otc)  # 全市場一張表、各股共用；連線失敗會拋錯、不快取


@st.cache_data(ttl=1800, max_entries=4, show_spinner=False)
def _load_sbl_today(day: str, otc: bool) -> dict | None:
    return fh.fetch_sbl(day, otc)  # 當日約晚間公布，未公布前回傳 None，30 分鐘重查


def sbl_history(symbol: str, n: int = MARGIN_DAYS) -> list[tuple[str, dict]] | None:
    """由新到舊最近 n 個交易日的借券賣出（當日未公布時自動用前幾個交易日）；表中沒有此代號＝非借券標的，回傳 None。"""
    code, otc = symbol.split(".")[0], symbol.endswith(".TWO")
    today = pd.Timestamp.now(tz=TZ).strftime("%Y%m%d")
    out, seen = [], False
    for day in fh.recent_weekdays(n + 7):
        try:
            table = (_load_sbl_today if day == today else _load_sbl_past)(day, otc)
        except Exception:  # noqa: BLE001
            continue
        if not table:
            continue
        seen = True
        if code not in table:
            return None
        out.append((day, table[code]))
        if len(out) >= n:
            break
    return out if seen else []


def sbl_summary(symbol: str, full: pd.DataFrame | None) -> dict | None:
    """借券賣出動能；非借券標的回傳 {"na": True}，查無資料回傳 None（皆不拋錯）。"""
    try:
        hist = sbl_history(symbol)
        if hist is None:
            return {"na": True}
        if not hist:
            return None
        try:
            cap = (load_company_profiles().get(symbol.split(".")[0]) or {}).get("實收資本額億元")
        except Exception:  # noqa: BLE001
            cap = None
        return fh.sbl_signal(hist, full, cap * 10000 if cap else None)  # 股本張數 ≈ 實收資本額 ÷ 面額 10 元 ÷ 1000
    except Exception:  # noqa: BLE001
        return None


def margin_summary(symbol: str, full: pd.DataFrame | None) -> dict | None:
    try:
        return fh.margin_signal(margin_history(symbol), full)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------
# 💹 月營收 YoY 動能與本益比／股價淨值比河流圖（按鈕載入；過去月份長快取）
# ---------------------------------------------------------------------
REV_MONTHS = 14   # 月營收取 14 個月：12 個月平均＋判斷「本月剛向上突破」需要前一個月
RIVER_MONTHS = 24  # 河流圖回看 24 個月（2 年）
RIVER_QS = (0.2, 0.4, 0.6, 0.8)


@st.cache_data(ttl=7 * 86400, max_entries=60, show_spinner=False)
def _load_mops_revenue(year: int, month: int, otc: bool, kind: int) -> dict | None:
    time.sleep(0.3)  # 只在快取未命中時執行：放慢連續請求，避免觸發頻率限制
    return fh.fetch_mops_revenue(year, month, otc, kind)


@st.cache_data(ttl=30 * 86400, max_entries=1500, show_spinner=False)
def _load_pe_past(code: str, year: int, month: int, otc: bool) -> list:
    time.sleep(0.4)
    return fh.fetch_pe_month(code, year, month, otc)


@st.cache_data(ttl=3600, max_entries=50, show_spinner=False)
def _load_pe_current(code: str, year: int, month: int, otc: bool) -> list:
    return fh.fetch_pe_month(code, year, month, otc)


def fetch_monthly_revenue_history(symbol: str) -> pd.DataFrame:
    """近 REV_MONTHS 個已公布月份的營收（千元）與 YoY%，由舊到新；查無（ETF、KY 以外未上市櫃）回傳空表。
    上市讀公開資訊觀測站 sii、上櫃讀 otc 彙總表；國內公司表查不到時改查國外（KY）公司表。"""
    code, otc = symbol.split(".")[0].upper(), symbol.endswith(".TWO")
    month = pd.Timestamp.now(tz=TZ).tz_localize(None).to_period("M") - 1
    rows, kind, misses = [], None, 0
    while len(rows) < REV_MONTHS and misses < 3:
        y, m = month.year, month.month
        tables = []
        for k in ([kind] if kind is not None else [0, 1]):
            try:
                t = _load_mops_revenue(y, m, otc, k)
            except Exception:  # noqa: BLE001
                t = None
            if t and code in t:
                kind = k
                tables.append(t[code])
                break
        if tables:
            rows.append({"month": month.to_timestamp(), **tables[0]})
            misses = 0
        else:
            misses += 1  # 本月尚未公布（每月 10 日前）或查無此代號
            if not rows and misses >= 2:
                return pd.DataFrame()
        month -= 1
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows).set_index("month").sort_index()
    df["yoy3"] = df["yoy"].rolling(3).mean()
    df["yoy12"] = df["yoy"].rolling(12).mean()
    return df


def compute_pe_pb_river(symbol: str, hist_df: pd.DataFrame) -> dict | None:
    """近 2 年每日本益比（證交所 BWIBBU／櫃買 peQryStock）配合收盤價推算 TTM EPS＝收盤 ÷ 本益比，
    河流帶＝每日 TTM EPS × 近 2 年本益比 20／40／60／80 分位數。最新 TTM EPS ≤ 0（本益比無值）時改用
    股價淨值比：每股淨值＝收盤 ÷ 股價淨值比，河流帶＝每股淨值 × 股價淨值比分位數。"""
    code, otc = symbol.split(".")[0], symbol.endswith(".TWO")
    now = pd.Timestamp.now(tz=TZ).tz_localize(None)
    recs = []
    for i in range(RIVER_MONTHS, -1, -1):
        p = now.to_period("M") - i
        try:
            loader = _load_pe_current if i == 0 else _load_pe_past
            recs += loader(code, p.year, p.month, otc)
        except Exception:  # noqa: BLE001
            continue
    if not recs or hist_df is None or hist_df.empty:
        return None
    v = pd.DataFrame(recs, columns=["day", "pe", "pb"]).drop_duplicates("day").set_index("day").sort_index()
    v = v.join(hist_df["Close"].astype(float), how="inner")
    if len(v) < 60:
        return None
    use_pe = pd.notna(v["pe"].iloc[-1])
    col = "pe" if use_pe else "pb"
    if v[col].notna().sum() < 60:
        return None
    base = (v["Close"] / v[col]).ffill()  # TTM EPS 或每股淨值
    qs = v[col].quantile(list(RIVER_QS))
    bands = pd.DataFrame({f"{int(q * 100)}%": base * qs[q] for q in RIVER_QS})
    cur = v[col].dropna().iloc[-1]
    return {"mode": "PE" if use_pe else "PB", "df": v, "bands": bands, "qs": qs, "current": float(cur),
            "base": float(base.iloc[-1]), "rank": float((v[col].dropna() <= cur).mean() * 100),
            "start": v.index[0], "end": v.index[-1]}


def render_valuation_river(symbol: str, full: pd.DataFrame) -> None:
    """技術線圖下方：📈 月營收 YoY 雙線動能＋💹 本益比（或股價淨值比）河流圖。按鈕載入，避免每次看個股都多打數十個請求。"""
    st.subheader(t_label("💹 月營收成長動能 × 🏷️ 歷史甜甜價 vs 昂貴價區間",
                         "💹 月營收 YoY 動能 × 🏷️ 本益比／本淨比河流圖（P/E & P/B River）"))
    if symbol.split(".")[0].startswith("00"):
        st.caption("ETF 沒有月營收與本益比資料。")
        return
    key = f"val_loaded_{symbol}"
    if not st.session_state.get(key):
        st.caption(f"讀取公開資訊觀測站近 {REV_MONTHS} 個月營收與證交所／櫃買近 2 年每日本益比（首次約 15～30 秒，之後快取）。")
        if not st.button("📥 載入月營收動能與 2 年本益比河流圖", key=f"val_btn_{symbol}"):
            return
        st.session_state[key] = True
    with st.spinner("讀取月營收與近 2 年本益比…"):
        rev = fetch_monthly_revenue_history(symbol)
        river = compute_pe_pb_river(symbol, full)

    # 📈 月營收 YoY 雙線
    if rev.empty or rev["yoy"].notna().sum() < 3:
        st.info("📈 月營收暫無資料（公開資訊觀測站查無此代號或暫時無法連線）。")
    else:
        last = rev.iloc[-1]
        cross = (len(rev) >= 13 and pd.notna(last["yoy12"]) and pd.notna(rev["yoy12"].iloc[-2])
                 and last["yoy3"] > last["yoy12"] and rev["yoy3"].iloc[-2] <= rev["yoy12"].iloc[-2])
        m1, m2, m3, m4 = st.columns(4)
        m1.metric(f"{last.name:%Y 年 %m 月}營收", f"{last['rev'] / 1e5:,.2f} 億元")
        m2.metric("年增率 YoY", f"{last['yoy']:+.2f}%" if pd.notna(last["yoy"]) else "—")
        m3.metric("近 3 個月 YoY 平均", f"{last['yoy3']:+.2f}%" if pd.notna(last["yoy3"]) else "—")
        m4.metric("近 12 個月 YoY 平均", f"{last['yoy12']:+.2f}%" if pd.notna(last["yoy12"]) else "—",
                  help="已公布月份不足 12 個月時顯示「—」")
        if cross:
            st.markdown(":red-badge[🚀 營收動能加速期] 近 3 個月 YoY 平均本月向上突破近 12 個月 YoY 平均")
        elif pd.notna(last["yoy12"]) and last["yoy3"] > last["yoy12"]:
            st.caption("近 3 個月 YoY 平均仍高於 12 個月平均（動能延續中，非本月新突破）。")
        fig = go.Figure()
        fig.add_trace(go.Bar(x=rev.index, y=rev["yoy"], name="單月 YoY",
                             marker_color=[UP_COLOR if (y or 0) >= 0 else DOWN_COLOR for y in rev["yoy"]], opacity=0.45))
        fig.add_trace(go.Scatter(x=rev.index, y=rev["yoy3"], name="3 個月平均", line=dict(color="#e65100", width=2.5)))
        fig.add_trace(go.Scatter(x=rev.index, y=rev["yoy12"], name="12 個月平均", line=dict(color="#1565c0", width=2.5)))
        fig.update_layout(title="📈 月營收年增率（YoY）雙線動能", height=340, hovermode="x unified",
                          yaxis=dict(title="YoY（%）", ticksuffix="%"), margin=dict(l=10, r=10, t=50, b=10),
                          legend=dict(orientation="h", y=-0.2))
        show_chart(fig, width="stretch")

    # 💹 本益比／股價淨值比河流圖
    if not river:
        st.info("💹 本益比資料暫無（證交所／櫃買查無近 2 年資料或暫時無法連線）。")
        return
    pe = river["mode"] == "PE"
    unit, base_name = ("本益比", "TTM EPS") if pe else ("股價淨值比", "每股淨值")
    if not pe:
        st.warning("⚠️ 最新近 4 季 EPS（TTM）≤ 0，本益比無意義，已自動改用**股價淨值比（P/B）河流圖**。")
    b = river["bands"]
    fig = go.Figure()
    colors = ["rgba(46,125,50,.18)", "rgba(139,195,74,.18)", "rgba(255,193,7,.18)", "rgba(229,57,53,.18)"]
    for i, c in enumerate(b.columns):
        fig.add_trace(go.Scatter(x=b.index, y=b[c], name=f"{unit} {river['qs'].iloc[i]:.1f} 倍（{c} 分位）",
                                 line=dict(width=1, color="rgba(97,97,97,.5)"),
                                 fill="tonexty" if i else None, fillcolor=colors[i]))
    fig.add_trace(go.Scatter(x=river["df"].index, y=river["df"]["Close"], name="收盤價",
                             line=dict(color="#212121", width=2.2)))
    fig.update_layout(title=f"💹 {unit}河流圖（近 2 年，{base_name} × 歷史{unit} 20／40／60／80 分位）", height=420,
                      hovermode="x unified", yaxis=dict(title="股價（元）"), margin=dict(l=10, r=10, t=50, b=10),
                      legend=dict(orientation="h", y=-0.2))
    r1, r2, r3 = st.columns(3)
    r1.metric(f"目前{unit}", f"{river['current']:.2f} 倍")
    r2.metric(f"位於近 2 年分位", f"{river['rank']:.0f}%", help="0% 最便宜、100% 最貴（以近 2 年每日數值排序）")
    r3.metric(base_name, f"{river['base']:,.2f} 元", help=f"＝最新收盤 ÷ {unit}")
    show_chart(fig, width="stretch")
    st.caption(f"資料期間 {river['start']:%Y-%m-%d} 至 {river['end']:%Y-%m-%d}。{unit}取自證交所 BWIBBU／櫃買個股本益比日資料"
               f"（本益比以近 4 季 EPS 計算），{base_name}＝每日收盤 ÷ {unit}。河流帶僅供評價位置參考，不構成投資建議。")


# ---------------------------------------------------------------------
# 📊 季報三率雙增與獲利品質（公開資訊觀測站 t163sb04；全市場一季一張表，各股共用快取）
# ---------------------------------------------------------------------
QUARTERS = 8  # 顯示近 8 季


@st.cache_data(ttl=7 * 86400, max_entries=24, show_spinner=False)
def _load_income_season(roc_year: int, season: int, otc: bool) -> dict | None:
    time.sleep(0.3)  # 只在快取未命中時執行：放慢連續請求，避免觸發觀測站頻率限制
    return fh.fetch_income_season(roc_year, season, otc)  # 連線失敗會拋錯、不快取


def fetch_financial_ratios(symbol: str) -> tuple[pd.DataFrame, list[str]]:
    """近 8 季單季三率（%）；回傳 (表, 讀取失敗的季別)。多抓 1 季累計值，才能還原最早一季的單季數字。
    快取放在每季全市場表（_load_income_season）：失敗的季別不會被快取，下次重試；成功的季別各股共用。"""
    code, otc = symbol.split(".")[0], symbol.endswith(".TWO")
    seasons = fh.latest_seasons(QUARTERS + 1, pd.Timestamp.now(tz=TZ).date())
    cum, failed = {}, []
    for y, q in seasons:
        try:
            table = _load_income_season(y - 1911, q, otc)
        except Exception:  # noqa: BLE001
            failed.append(f"{y}Q{q}")
            continue
        cum[(y, q)] = (table or {}).get(code)
    df = fh.quarter_ratios(cum)
    return (df.iloc[-QUARTERS:] if not df.empty else df), failed


def render_quarter_quality(symbol: str) -> None:
    """個股第 1 分頁、河流圖下方：📊 季報三率走勢＋獲利品質提示卡（按「📥 載入月營收…」後才讀取）。"""
    if symbol.split(".")[0].startswith("00") or not st.session_state.get(f"val_loaded_{symbol}"):
        return
    st.subheader(t_label("📊 賺錢能力有沒有變強？季報三率走勢", "📊 季報三率雙增與獲利品質"))
    try:
        with st.spinner("讀取公開資訊觀測站近 9 季綜合損益表（首次約 10～20 秒，之後各股共用快取）…"):
            df, failed = fetch_financial_ratios(symbol)
    except Exception:  # noqa: BLE001
        df, failed = pd.DataFrame(), ["全部"]
    if df.empty:
        st.info("📊 季報資料暫缺（公開資訊觀測站查無此代號或暫時無法連線）。")
        return
    if len(df) < 4:
        st.info(f"📊 上市未滿 4 季，數據不足（目前只有 {len(df)} 季）。")
        return
    try:
        industry = str(official_info(symbol).get("產業別") or "")
    except Exception:  # noqa: BLE001
        industry = ""
    fin = "金融" in industry or "金控" in industry
    try:
        rev = fetch_monthly_revenue_history(symbol)
        rev_yoy = float(rev["yoy"].iloc[-1]) if not rev.empty and pd.notna(rev["yoy"].iloc[-1]) else None
    except Exception:  # noqa: BLE001
        rev_yoy = None
    sig = fh.quality_signals(df.assign(gross_m=None) if fin else df, rev_yoy)
    last = df.iloc[-1]
    lines = [("op_m", "營業利益率", "#F59E0B"), ("net_m", "純益率", "#60A5FA")]
    if not fin:
        lines.insert(0, ("gross_m", "毛利率", "#E05252"))
    cols = st.columns(len(lines))
    for c, (k, name, _) in zip(cols, lines):
        c.metric(f"{df.index[-1]} {name}", f"{last[k]:.2f}%" if pd.notna(last[k]) else "—")
    fig = go.Figure()
    for k, name, color in lines:
        fig.add_trace(go.Scatter(x=list(df.index), y=df[k], name=name, mode="lines+markers",
                                 line=dict(color=color, width=2.2), hovertemplate="%{y:.2f}%<extra>" + name + "</extra>"))
    fig.update_layout(title="📊 近 8 季單季三率走勢（%）", height=340, hovermode="x unified",
                      yaxis=dict(ticksuffix="%"), margin=dict(l=10, r=10, t=50, b=10), legend=dict(orientation="h", y=-0.2))
    show_chart(fig, width="stretch")
    if sig["gold"]:
        st.success(f"🏆 **{t_label('賺錢能力明顯變強（三率雙增黃金期）', '三率雙增黃金期')}**：毛利率比去年同季 "
                   f"{sig['gross_yoy']:+.2f} 個百分點（> +{fh.GOLD_GROSS_YOY:g}）、營業利益率 {sig['op_yoy']:+.2f} 個百分點。")
    if sig["warn"]:
        why = (f"毛利率連 2 季下滑合計 {sig['gross_drop2']:.2f} 個百分點" if (sig["gross_drop2"] or 0) > fh.WARN_GROSS_DROP
               else "本季營業利益率為負")
        st.warning(f"⚠️ **{t_label('營收在長、賺的錢卻變薄（獲利結構惡化）', '獲利結構惡化警示')}**：最新月營收 YoY "
                   f"{rev_yoy:+.2f}%（> {fh.WARN_REV_YOY:g}%），但{why}。")
    if not sig["gold"] and not sig["warn"]:
        gy = f"毛利率年增 {sig['gross_yoy']:+.2f} 個百分點、" if sig["gross_yoy"] is not None else ""
        oy = (f"營業利益率年增 {sig['op_yoy']:+.2f} 個百分點" if sig["op_yoy"] is not None
              else "此類金融業沒有營業利益欄位，請以純益率觀察" if fin else "缺去年同季資料")
        st.caption(f"獲利品質中性：{gy}{oy}。")
    st.caption(("金融業（" + esc(industry) + "）不顯示毛利率；" if fin else "")
               + "單季數字＝本季年初累計 − 上季累計（Q1 直接採用）；三率＝毛利、營業利益、本期淨利 ÷ 營業收入（金融業以淨收益為分母）。"
               + "資料來源：公開資訊觀測站綜合損益表彙總表（依法定申報期限推估最新一季）。"
               + (f" ⚠️ {'、'.join(failed)} 讀取失敗。" if failed else ""))


TDCC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "tdcc")  # 每週快照（tdcc_snapshot.py）
TDCC_WEEKS = 12  # 圖表與訊號取最近 12 週


def fetch_tdcc_distribution(symbol: str) -> pd.DataFrame:
    """讀取 repo 內 data/tdcc/ 最近 TDCC_WEEKS 週快照中這檔股票的千張大戶比、散戶比與股東人數（不連網）。
    快照檔名清單一併作為快取鍵：GitHub Actions 推入新的一週後立即生效。"""
    try:
        files = tuple(sorted(f for f in os.listdir(TDCC_DIR) if re.fullmatch(r"\d{8}\.csv", f))[-TDCC_WEEKS:])
    except OSError:
        return pd.DataFrame()
    return _read_tdcc(symbol.split(".")[0].upper(), TDCC_DIR, files)


@st.cache_data(ttl=86400, max_entries=100, show_spinner=False)
def _read_tdcc(code: str, folder: str, files: tuple[str, ...]) -> pd.DataFrame:
    rows = []
    for f in files:
        with open(os.path.join(folder, f), encoding="utf-8") as fp:
            for line in fp:
                if line.startswith(code + ","):
                    parts = line.strip().split(",")
                    if len(parts) != 5:  # 損毀的行直接略過，不讓整頁報錯
                        continue
                    try:
                        rows.append({"date": pd.Timestamp(f[:8]), "big": float(parts[1]), "retail": float(parts[2]),
                                     "holders": int(parts[3]), "big_holders": int(parts[4])})
                    except ValueError:
                        continue
                    break
    return pd.DataFrame(rows).set_index("date").sort_index() if rows else pd.DataFrame()


def tdcc_summary(symbol: str) -> dict | None:
    try:
        return fh.tdcc_signal(fetch_tdcc_distribution(symbol))
    except Exception:  # noqa: BLE001
        return None


def render_tdcc_chart(symbol: str) -> None:
    """📦 週集保千張大戶 vs 散戶持股比雙軸走勢圖（第 1 分頁）。"""
    st.subheader(t_label("🐋 大戶 vs 散戶籌碼動向", "🐋 週集保千張大戶持股集中度"))
    try:
        df = fetch_tdcc_distribution(symbol)
        t = fh.tdcc_signal(df)
    except Exception:  # noqa: BLE001
        st.info("週集保快照讀取失敗，暫不顯示。")
        return
    if not t:
        st.info("週集保暫無資料（此代號不在集保快照中，或快照尚未建立）。")
        return
    c1, c2, c3, c4 = st.columns(4)
    c1.metric(t_label(f"超級大戶持股比（{t['date']}）", f"千張大戶持股比（{t['date']}）"), f"{t['big']:.2f}%",
              f"{t['d_big']:+.2f} 個百分點（週）" if t["d_big"] is not None else None, delta_color="inverse")
    c2.metric("散戶（≤10 張）持股比", f"{t['retail']:.2f}%",
              f"{t['d_retail']:+.2f} 個百分點（週）" if t["d_retail"] is not None else None, delta_color="inverse")
    c3.metric("千張大戶人數", f"{t['big_holders']:,} 人")
    c4.metric("總股東人數", f"{t['holders']:,} 人")
    if t["concentrate"]:
        st.markdown(":red-badge[🔥 主力集中沉澱] 千張大戶比連續 2 週上升且累計 > 0.5 個百分點，散戶比累計下降 > 0.5 個百分點")
    if t["abandon"]:
        st.markdown(":green-badge[⚠️ 大戶棄船散戶接盤] 千張大戶比連續 3 週下降且累計 > 1.0 個百分點，散戶比同期增加")
    if len(df) < 2:
        st.info(f"📈 週集保資料累積中：目前只有 {len(df)} 週（{t['date']}），每週六自動新增一週，滿 2 週起顯示走勢、"
                "3～4 週後可判斷燈號。")
        return
    fig = make_subplots(specs=[[{"secondary_y": True}]])
    fig.add_trace(go.Scatter(x=df.index, y=df["big"], name="千張大戶持股比", mode="lines+markers",
                             line=dict(color=UP_COLOR, width=2.5)), secondary_y=False)
    fig.add_trace(go.Scatter(x=df.index, y=df["retail"], name="散戶（≤10 張）持股比", mode="lines+markers",
                             line=dict(color=DOWN_COLOR, width=2.5)), secondary_y=True)
    fig.update_layout(title=f"📦 近 {len(df)} 週集保籌碼：千張大戶（左軸）vs 散戶（右軸）", height=360,
                      hovermode="x unified", margin=dict(l=10, r=10, t=50, b=10), legend=dict(orientation="h", y=-0.2))
    fig.update_yaxes(title_text="千張大戶（%）", ticksuffix="%", secondary_y=False)
    fig.update_yaxes(title_text="散戶（%）", ticksuffix="%", secondary_y=True)
    show_chart(fig, width="stretch")
    st.caption("資料來源：集保結算所集保戶股權分散表（每週五資料日），由 GitHub Actions 每週存一份快照累積；"
               "千張大戶＝持股超過 1,000 張（1,000,001 股以上），散戶＝10 張（10,000 股）以下，比例以集保庫存股數計算。"
               "中間缺週時不判斷燈號。")


def insti_summary(symbol: str) -> dict | None:
    code = symbol.split(".")[0]
    if symbol.endswith(".TWO"):  # 上櫃：OpenAPI 只有最新一日
        try:
            day, table = load_tpex_insti()
        except Exception:  # noqa: BLE001
            return None
        return fh.summarize_insti([(day.replace("-", ""), table)], code) if day else None
    return fh.summarize_insti(load_t86_recent(), code)


@st.cache_data(ttl=15, max_entries=20, show_spinner=False)
def load_mis(symbols: tuple[str, ...]) -> dict[str, dict]:
    """證交所 MIS 即時報價（零延遲成交價與當日累積成交張數 v），15 秒快取。"""
    return fh.fetch_mis(symbols)


def mis_quotes(symbols) -> dict[str, dict]:
    try:
        return load_mis(tuple(dict.fromkeys(symbols)))
    except Exception:  # noqa: BLE001  MIS 失敗時退回 Yahoo 成交量
        return {}


def recent_filings(symbol: str, name: str, limit: int = 5, days: int = 7) -> list[dict]:
    """當日官方重訊為空時的備援：近 7 天含「營收、法說會、除息、董事會、公開資訊觀測站」的最新公告新聞。"""
    code = symbol.split(".")[0]
    q = f'"{name}"' if name != symbol and not name.isascii() else code
    cutoff = datetime.now(timezone.utc) - pd.Timedelta(days=days)
    items = [n for n in fetch_google_news(f"{q} {fh.FILING_TERMS} when:{days}d", limit=20)
             if n["title"] and not (n["published"] and n["published"] < cutoff)]
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    items.sort(key=lambda x: x["published"] or oldest, reverse=True)
    out, seen = [], set()
    for n in items:
        key = re.sub(r"\W", "", n["title"])[:30]
        if key not in seen:
            seen.add(key)
            out.append({**n, "filing": True})
        if len(out) >= limit:
            break
    return out


def firsthand_data(symbol: str, rt_map: dict[str, dict] | None = None) -> dict:
    """rt_map：已批次抓好的 MIS 即時報價；None 時自行抓這一檔。"""
    code = symbol.split(".")[0]
    if rt_map is None:
        rt_map = mis_quotes([symbol])
    try:
        material, m_err = load_material()
    except Exception:  # noqa: BLE001
        material, m_err = {}, ["重大訊息"]
    try:
        insider, i_err = load_insider()
    except Exception:  # noqa: BLE001
        insider, i_err = {}, ["內部人申報轉讓"]
    try:
        full = _load_full_history(symbol)
        vol = fh.volume_signal(full, rt_map.get(symbol)) if not full.empty else None
    except Exception:  # noqa: BLE001
        full, vol = None, None
    mat = material.get(code, [])
    filings = [] if mat else recent_filings(symbol, load_name(symbol))  # 當日無官方重訊 → 近 7 天公告新聞補齊
    return {"material": mat, "filings": filings, "insider": insider.get(code, []),
            "insti": insti_summary(symbol), "vol": vol, "margin": margin_summary(symbol, full), "tdcc": tdcc_summary(symbol),
            "sbl": sbl_summary(symbol, full),
            "errors": m_err + i_err}


def firsthand_block(symbol: str, name: str, fd: dict | None = None) -> str:
    fd = fd or firsthand_data(symbol)
    block = fh.firsthand_lines(name, symbol, fd["material"], fd["insti"], fd["insider"], fd["vol"], fd["filings"])
    margin = f"\n- 💳 融資融券：{fh.margin_text(fd['margin'])}" if fd.get("margin") else ""
    tdcc = f"\n- 📦 週集保：{fh.tdcc_text(fd['tdcc'])}" if fd.get("tdcc") else ""
    sbl = f"\n- 🧾 借券賣出：{fh.sbl_text(fd['sbl'])}" if fd.get("sbl") and not fd["sbl"].get("na") else ""
    return block + margin + tdcc + sbl


def firsthand_brief(symbol: str, rt_map: dict[str, dict] | None = None) -> str:
    """一行版第一手情報（給資金配置 AI）。"""
    fd = firsthand_data(symbol, rt_map)
    ins, vol, parts = fd["insti"], fd["vol"], []
    if ins:
        parts.append(f"三大法人（{ins['date']}，張）外資 {ins['foreign_1d']:+,}、投信 {ins['trust_1d']:+,}；"
                     f"近 {ins['days']} 日外資 {ins['foreign_nd']:+,}、投信 {ins['trust_nd']:+,}")
    if vol:
        parts.append(f"量比 {vol['ratio']:.2f} 倍（{vol['source']}）、漲跌 {vol['pct']:+.2f}%" + ("（🔥 主力異常爆量進場）" if vol["hot"] else ""))
    if fd["material"]:
        parts.append("官方重訊：" + "；".join(m["title"][:60] for m in fd["material"][:2]))
    elif fd["filings"]:
        parts.append(f"近期重要公告新聞{fh.FILING_LABEL}：" + "；".join(m["title"][:60] for m in fd["filings"][:2]))
    if fd["insider"]:
        parts.append("⚠️ 內部人申報賣股：" + "；".join(fh.insider_text(i) for i in fd["insider"][:2]))
    if fd.get("margin"):
        parts.append("融資融券：" + fh.margin_text(fd["margin"]))
    if fd.get("tdcc"):
        parts.append("週集保：" + fh.tdcc_text(fd["tdcc"]))
    if fd.get("sbl") and not fd["sbl"].get("na"):
        parts.append("借券賣出：" + fh.sbl_text(fd["sbl"]))
    return f"- {load_name(symbol)}（{symbol}）：" + ("｜".join(parts) or "查無第一手資料")


def sbl_tile(b: dict | None) -> str:
    """💳 外資借券賣出動能卡：壓頂 → 偏空、強勢回補 → 偏多。所有數字由程式產生，文字經 esc()。"""
    title = t_label("💳 外資借券放空力道", "💳 外資借券賣出動能")
    if not b:
        return tile(title, "<div class='tw-empty'>—</div>", "flat", foot="查無借券賣出資料（尚未公布或暫時無法讀取）")
    if b.get("na"):
        return tile(title, "<div class='tw-empty'>非借券標的</div>", "flat", foot="此標的不在信用額度總量管制表中")
    t = "bear" if b["press"] else "bull" if b["cover"] else "flat"
    share = f"{b['share']:.1f}%" if b["share"] is not None else "—"
    body = (f"<div class='tw-mid tw-num'>{b['bal']:,}<span style='font-size:.5em;opacity:.7'> 張</span></div>"
            f"<div class='tw-label'>{t_label('借來放空、還沒還的量', '借券賣出餘額')}</div>"
            + kv(t_label("今天借券放空占成交", "當日借券賣出占比"), f"<b class='tw-num'>{share}</b>", f"當日 {b['sold']:,} 張")
            + kv("近 3 日餘額", signed_html(b["d_bal"], " 張") if b["d_bal"] is not None else "<span class='tw-sub'>資料累積中</span>",
                 f"占股本 {b['grow']:+.2f}%" if b["grow"] is not None else "")
            + (tw_badge("🚨 借券壓頂（外資避險／放空加碼）", "bear")
               + f"<div class='tw-note'>餘額連 3 日增加，且占比 > {fh.SBL_SHARE_TH:g}% 或 3 日增幅 > {fh.SBL_GROW_TH:g}% 股本</div>"
               if b["press"] else "")
            + (tw_badge("🔥 借券強勢回補", "bull")
               + f"<div class='tw-note'>餘額連 3 日減少合計 > {fh.SBL_COVER_TH:g}%，且收盤站上 MA20</div>"
               if b["cover"] else ""))
    return tile(title, body, t, foot=f"資料日 {esc(b['date'])}｜證交所／櫃買借券賣出")


def render_firsthand_radar(fd: dict) -> None:
    """個股頁最上方：⚡ 第一手異動與籌碼雷達。"""
    with st.container(key="tw_card_radar_stock"):
        card_title("⚡ 第一手異動與籌碼雷達")
        for it in fd["insider"]:
            st.error(f"⚠️ **內部人申報賣股預警**：{md_escape(fh.insider_text(it))}")
        ins, vol, mg, td = fd["insti"], fd["vol"], fd.get("margin"), fd.get("tdcc")
        tiles = []
        if ins:  # 🏦 三大法人：外資＋投信當日合計決定多空
            t = tone_of(ins["foreign_1d"] + ins["trust_1d"])
            body = (kv("外資", signed_html(ins["foreign_1d"], " 張"), f"近 {ins['days']} 日 {ins['foreign_nd']:+,} 張")
                    + kv("投信", signed_html(ins["trust_1d"], " 張"), f"近 {ins['days']} 日 {ins['trust_nd']:+,} 張"))
            tiles.append(tile(t_label("🏦 外資投信在買還是賣", "🏦 三大法人買賣超"), body, t, foot=f"資料日 {esc(ins['date'])}｜紅＝買超、綠＝賣超"))
        else:
            tiles.append(tile(t_label("🏦 外資投信在買還是賣", "🏦 三大法人買賣超"), "<div class='tw-empty'>—</div>", "flat",
                              foot="查無三大法人資料（ETF 或資料尚未公布）"))
        if vol:  # ⚡ 即時量價：爆量上漲 → 偏多，否則依漲跌
            pt = tone_of(vol["pct"])
            t = "bull" if vol["hot"] else pt
            when = f"{vol['date']} {vol['time']}".strip()
            body = (f"<div class='tw-mid tw-num {tcls(pt)}'>{vol['price']:,.2f}</div>"
                    + tw_chip(f"{arrow_of(vol['pct'])} {abs(vol['pct']):.2f}%", pt)
                    + kv(t_label("今天量是平常幾倍", "量比"), f"<b class='tw-num'>{vol['ratio']:.2f} 倍</b>",
                         f"今日 {vol['lots']:,}／5 日均 {vol['avg5_lots']:,} 張")
                    + (tw_badge("🔥 主力異常爆量進場（領先新聞訊號）", "bull") if vol["hot"] else ""))
            tiles.append(tile("⚡ 即時量價", body, t, foot=f"成交 {esc(when)}｜{esc(vol['source'])}"))
        else:
            tiles.append(tile("⚡ 即時量價", "<div class='tw-empty'>—</div>", "flat", foot="暫無即時報價與量比"))
        if mg:  # 💳 資券槓桿：軋空 → 偏多、斷頭風險 → 偏空
            t = "bull" if mg["squeeze"] else "bear" if mg["margin_call"] else "flat"
            ratio = f"{fmt_num(mg['ratio'])}%" if mg["ratio"] is not None else "—"
            body = (f"<div class='tw-mid tw-num'>{ratio}</div><div class='tw-label'>{t_label('放空的人 ÷ 借錢買的人（券資比）', '券資比（融券÷融資）')}</div>"
                    + kv("融資餘額", f"<b class='tw-num'>{mg['margin']:,} 張</b>",
                         f"近 3 日 {mg['d_margin']:+,} 張" if mg["d_margin"] is not None else "")
                    + kv("融券餘額", f"<b class='tw-num'>{mg['short']:,} 張</b>",
                         f"近 3 日 {mg['d_short']:+,} 張" if mg["d_short"] is not None else "")
                    + (tw_badge("🔥 主力潛在軋空行情", "bull")
                       + "<div class='tw-note'>券資比 > 30%、站上 MA20，且連續 3 日資減券增或資券同增</div>"
                       if mg["squeeze"] else "")
                    + (tw_badge("⚠️ 散戶死槓套牢，斷頭多殺多風險高", "bear")
                       + "<div class='tw-note'>跌破 MA20、3 日跌幅 > 5%，融資卻連續 3 日逆勢增加</div>"
                       if mg["margin_call"] else ""))
            tiles.append(tile(t_label("⚡ 散戶槓桿與軋空雷達", "⚡ 融資融券餘額與券資比動能"), body, t, foot=f"資料日 {esc(mg['date'])}"))
        else:
            tiles.append(tile(t_label("⚡ 散戶槓桿與軋空雷達", "⚡ 融資融券餘額與券資比動能"), "<div class='tw-empty'>—</div>", "flat",
                              foot="非信用交易標的或查無融資融券資料"))
        if td:  # 📦 週集保：主力集中 → 偏多、大戶棄船 → 偏空
            t = "bull" if td["concentrate"] else "bear" if td["abandon"] else "flat"
            dbig = (f"<span class='tw-num {tcls(tone_of(td['d_big']))}'>週 {td['d_big']:+.2f}</span>"
                    if td["d_big"] is not None else "<span class='tw-sub'>資料累積中</span>")
            body = (f"<div class='tw-mid tw-num'>{td['big']:.2f}%</div><div class='tw-label'>千張大戶持股比　{dbig}</div>"
                    + kv("散戶（≤10 張）", f"<b class='tw-num'>{td['retail']:.2f}%</b>",
                         f"週 {td['d_retail']:+.2f}" if td["d_retail"] is not None else "")
                    + (tw_badge("🔥 主力集中沉澱", "bull") if td["concentrate"] else "")
                    + (tw_badge("⚠️ 大戶棄船散戶接盤", "bear") if td["abandon"] else ""))
            tiles.append(tile(t_label("🐋 大戶 vs 散戶籌碼動向", "🐋 週集保千張大戶持股集中度"), body, t, foot=f"集保 {esc(td['date'])}｜已累積 {td['weeks']} 週"))
        else:
            tiles.append(tile(t_label("🐋 大戶 vs 散戶籌碼動向", "🐋 週集保千張大戶持股集中度"), "<div class='tw-empty'>—</div>", "flat", foot="週集保暫無資料"))
        tiles.append(sbl_tile(fd.get("sbl")))
        st.markdown(bento(tiles, 5, "radar"), unsafe_allow_html=True)
        if fd["material"]:
            for m in fd["material"][:5]:
                st.markdown(f"{src_chip('official')}{md_html(m['title'])} "
                            f"<span style='opacity:.6;font-size:13px'>{fmt_time(m['published'])}</span>",
                            unsafe_allow_html=True)
        elif fd["filings"]:
            st.caption(f"🏛️ 今日無本公司官方重大訊息，改列近 7 天重要公告新聞{fh.FILING_LABEL}：")
            for m in fd["filings"][:5]:
                st.markdown(f"{src_chip('filing')}[{md_html(m['title'])}]({m['link']}) "
                            f"<span class='tw-news-meta'>{fmt_date(m['published'])}｜"
                            f"{md_html(m['source'])}</span>", unsafe_allow_html=True)
        else:
            st.caption("🏛️ 今日無本公司官方重大訊息，近 7 天也沒有營收、法說會、除息、董事會相關公告新聞。")
        if vol and vol["source"].startswith("Yahoo"):
            st.caption("⚠️ 證交所 MIS 即時報價暫時無法讀取，量比改用 Yahoo 成交量（約延遲 15–20 分鐘）。")
        st.button("🔄 更新即時報價", key="refresh_mis", help="即時報價快取 15 秒；按下即重新讀取證交所 MIS。")
        st.caption("資料來源：公開資訊觀測站／證交所／櫃買中心當日重訊（5 分鐘更新）、證交所 T86 與櫃買三大法人日報"
                   "（盤後公布，上櫃僅最新一日）、證交所／櫃買融資融券餘額（約 21:00 公布）、內部人持股轉讓事前申報、"
                   "證交所 MIS 即時成交價與累積張數（15 秒快取）。"
                   "買賣超紅色為買超、綠色為賣超。"
                   + (f" ⚠️ {'、'.join(fd['errors'])}暫時無法讀取。" if fd["errors"] else ""))


def render_insider_alerts(symbols: list[str]) -> None:
    """持股與自選股的內部人申報轉讓預警（上市＋上櫃各 1 次請求、30 分鐘快取）。"""
    try:
        insider, _ = load_insider()
    except Exception:  # noqa: BLE001
        insider = {}
    for sym in dict.fromkeys(symbols):
        for it in insider.get(sym.split(".")[0], []):
            st.error(f"⚠️ **內部人申報賣股預警｜{md_escape(load_name(sym))}（{sym}）**：{md_escape(fh.insider_text(it))}")


def render_home_quotes(targets: list[str], watch: list[str]) -> None:
    """首頁秒開版：內部人預警＋即時報價清單（MIS 1 次＋yf.download 1 次批次），籌碼雷達等使用者按下才載入。"""
    with st.container(key="tw_card_radar_home"):
        card_title("⚡ 即時報價一覽")
        render_insider_alerts(targets + watch)
        rt_map, yq = mis_quotes(targets), batch_quotes(quote_key(targets))
        rows = []
        for sym in targets:
            rt, q = rt_map.get(sym) or {}, yq.get(sym) or {}
            price, prev, src = rt.get("price"), rt.get("prev"), "證交所 MIS"
            if not price:
                price, prev, src = q.get("close"), q.get("prev"), "Yahoo／官方盤後"
            rows.append({
                "股票": f"{load_name(sym)}({sym.split('.')[0]})",
                "即時價": num_cell(price or None, "{:,.2f}"),
                "漲跌%": num_cell((price / prev - 1) * 100 if price and prev else None, "{:+.2f}%", signed=True),
                "今日張數": num_cell(rt.get("lots"), "{:,.0f}"),
                "報價來源": src if price else "—",
            })
        if rows:  # 主題化 HTML 表格：數字欄表頭與數值一起靠右切齊
            st.markdown(dict_table(rows, right=("即時價", "漲跌%", "今日張數")), unsafe_allow_html=True)
        st.button("⚡ 載入三大法人／融資融券／集保籌碼雷達", key="home_radar_load", width="stretch",
                  on_click=lambda: st.session_state.update(home_radar_on=True),
                  help="籌碼資料需要多次讀取官方日報，為了讓首頁秒開改為按下才載入；本次瀏覽期間會保持開啟。")
        st.caption("即時價優先用證交所 MIS 零延遲報價（15 秒快取），查無時用 Yahoo 近 5 日批次報價（最新交易日以官方盤後為準）。")


def render_home_radar(targets: list[str], watch: list[str]) -> None:
    """首頁 AI 戰情諮詢下方：持股（無持股時為自選股）的籌碼／量能一覽，加上持股與自選股的內部人申報預警。"""
    with st.container(key="tw_card_radar_home"):
        card_title("⚡ 第一手異動與籌碼雷達")
        render_insider_alerts(targets + watch)
        rows, rt_map = [], mis_quotes(targets)
        # 各股籌碼（三大法人、融資融券、2 年日 K 量比、公告新聞）平行預熱，再依原順序組表
        prefetch([lambda s=sym: firsthand_data(s, rt_map) for sym in targets])
        for sym in targets:
            fd = firsthand_data(sym, rt_map)
            ins, vol = fd["insti"] or {}, fd["vol"]
            signal = []
            if vol and vol["hot"]:
                signal.append("🔥 主力異常爆量進場")
            if fd["insider"]:
                signal.append("⚠️ 內部人申報賣股")
            if (mg := fd.get("margin")) and mg["squeeze"]:
                signal.append("🔥 主力潛在軋空")
            if mg and mg["margin_call"]:
                signal.append("⚠️ 融資斷頭風險")
            if (td := fd.get("tdcc")) and td["concentrate"]:
                signal.append("🔥 主力集中沉澱")
            if td and td["abandon"]:
                signal.append("⚠️ 大戶棄船")
            sb = fd.get("sbl") or {}
            if sb.get("press"):
                signal.append("🚨 借券壓頂")
            if sb.get("cover"):
                signal.append("🔥 借券強勢回補")
            rows.append({
                "股票": f"{load_name(sym)}({sym.split('.')[0]})",
                "外資(1日,張)": num_cell(ins.get("foreign_1d"), "{:+,.0f}", signed=True),
                "投信(1日,張)": num_cell(ins.get("trust_1d"), "{:+,.0f}", signed=True),
                f"外資(近{INSTI_DAYS}日,張)": num_cell(ins.get("foreign_nd"), "{:+,.0f}", signed=True),
                f"投信(近{INSTI_DAYS}日,張)": num_cell(ins.get("trust_nd"), "{:+,.0f}", signed=True),
                "即時價": num_cell(vol["price"] if vol else None, "{:,.2f}"),
                "漲跌%": num_cell(vol["pct"] if vol else None, "{:+.2f}%", signed=True),
                "今日張數": num_cell(vol["lots"] if vol else None, "{:,.0f}"),
                "量比(今日÷5日均)": num_cell(vol["ratio"] if vol else None, "{:.2f}"),
                "借券餘額(3日變化,張)": num_cell(sb.get("d_bal"), "{:+,.0f}", signed=True),
                "🏛️官方重訊": len(fd["material"]),
                "異動訊號": "、".join(signal) or "—",
            })
        if rows:  # 主題化 HTML 表格：數字欄（表頭＋數值）靠右、股票與異動訊號靠左
            st.markdown(dict_table(rows, right=tuple(k for k in rows[0] if k not in ("股票", "異動訊號"))),
                        unsafe_allow_html=True)
        st.caption(t_label(
            f"💡 紅字代表法人買超、綠字代表賣超；量比大於 {fh.HOT_RATIO} 且上漲代表主力放量進場。",
            f"即時價與今日張數來自證交所 MIS 零延遲報價（15 秒快取，查無時改用 Yahoo）。"
            f"量比 > {fh.HOT_RATIO} 且上漲 → 🔥 主力異常爆量進場（領先新聞訊號）。三大法人為盤後資料，"
            "上櫃股只有最新一日；融資融券訊號（🔥 主力潛在軋空／⚠️ 融資斷頭風險）規則同個股雷達；"
            "官方重訊標題列於下方「📢 持股近期重大資訊」。"))


FIRSTHAND_RULE = """

【⚡ 第一手情報優先原則（資料中有提供時必須遵守）】
1. 判斷買賣點與「續抱／賣出」時，權重順序：官方源頭重訊、三大法人真金白銀買賣超、盤中量能異動、內部人申報轉讓 ＞ 媒體二手新聞。
2. 必須主動點破以下背離，並放在報告最開頭的「🚨 第一手情報警示」：
   - 法人（外資／投信）大買或盤中主力爆量，但新聞還沒報導 → 提醒可能是領先訊號；
   - 新聞寫利多，但法人趁機大賣（疑似出貨）→ 提醒利多出貨風險；
   - 內部人／大股東申報轉讓持股 → 提醒籌碼面賣壓；
   - 官方重訊內容與媒體新聞說法不一致 → 以官方公告為準。
3. 引用時標註【一手依據：官方重訊／三大法人／量能異動／內部人申報】；若未提供第一手資料，請直接說明並忽略本原則，不可自行捏造籌碼數字。"""


# =====================================================================
# 🟢 盤中 30 秒局部自動更新（@st.fragment）
# =====================================================================
LIVE_EVERY = 30  # 秒


def live_toggle(key: str) -> bool:
    return st.toggle("🟢 開啟盤中 30 秒自動更新", key=key,
                     help="開啟後每 30 秒只局部刷新即時報價、籌碼雷達與損益數字（證交所 MIS 零延遲報價），"
                          "不會重新載入整頁，也不會中斷正在閱讀的 AI 報告。")


def run_live(fn, live: bool, *args) -> None:
    """以 st.fragment 執行 fn：開關開啟時 run_every=30 秒局部重跑，關閉時只在整頁重新整理時更新。"""
    st.fragment(run_every=LIVE_EVERY if live else None)(fn)(*args)


def live_stamp(live: bool) -> None:
    now = pd.Timestamp.now(tz=TZ).strftime("%H:%M:%S")
    st.caption(f"🕒 最後更新 {now}" + (f"｜🟢 每 {LIVE_EVERY} 秒自動更新中" if live else "｜自動更新已關閉"))


def live_calcs(positions: dict[str, dict], rt_map: dict[str, dict]) -> dict[str, dict]:
    """持倉損益：優先用證交所 MIS 即時成交價，查無時用批次報價（Yahoo 近 5 日＋官方盤後）最新收盤。"""
    out, fallback = {}, None
    for sym, p in positions.items():
        price = (rt_map.get(sym) or {}).get("price")
        if not price:  # MIS 查無 → 一次批次抓全部持股的 Yahoo＋官方最新價（不逐檔請求）
            if fallback is None:
                fallback = batch_quotes(quote_key(positions))
            price = (fallback.get(sym) or {}).get("close")
        if price:
            out[sym] = calc_position(sym, p["shares"], p["cost"], float(price))
    return out


def home_live_block(positions: dict[str, dict], watch: list[str]) -> None:
    """首頁頂部：⚡ 籌碼雷達＋💼 帳面資產總覽（即時價計算）。"""
    live = st.session_state.get("live_home", False)
    targets = list(positions) or watch
    if targets:  # 籌碼雷達按下「⚡ 載入」後才執行（Lazy Loading），預設只顯示批次即時報價
        (render_home_radar if st.session_state.get("home_radar_on") else render_home_quotes)(targets, watch)
    calcs = live_calcs(positions, mis_quotes(list(positions)) if positions else {})

    cost = sum(c["total_cost"] for c in calcs.values())
    mv = sum(c["market_value"] for c in calcs.values())
    net = sum(c["net"] for c in calcs.values())
    cash = st.session_state.get("cash", 0)
    nt = tone_of(net)
    fee_note = "已預扣賣出手續費與證交稅（券商：" + esc(fee_rule()["label"]) + "）"
    hero = tile("💼 預估淨損益",
                f"<div class='tw-big tw-num {tcls(nt)}'>{net:+,.0f}<span style='font-size:.45em;opacity:.7'> 元</span></div>"
                + (tw_chip(f"{arrow_of(net)} {abs(net / cost * 100):.2f}%", nt) if cost else "")
                + f"<div class='tw-note'>{fee_note}</div>", nt, "span2 hero")
    tiles = [hero,
             tile("總投入成本", f"<div class='tw-mid tw-num'>{cost:,.0f}</div><div class='tw-label'>元</div>"),
             tile("目前總市值", f"<div class='tw-mid tw-num'>{mv:,.0f}</div><div class='tw-label'>元</div>",
                  foot="證交所 MIS 即時價；查無時用最新收盤"),
             tile("可用現金餘額", f"<div class='tw-mid tw-num'>{cash:,.0f}</div><div class='tw-label'>元</div>")]
    st.markdown("<div class='tw-section'>💼 帳面資產總覽</div>" + bento(tiles, 5), unsafe_allow_html=True)
    live_stamp(live)
    if not positions:
        st.info("尚未輸入持倉。請在左側「⭐ 自選股管理 → 💰 編輯持倉成本」填入持有股數與買入均價。")
    elif missing := [s for s in positions if s not in calcs]:
        st.caption(f"⚠️ {'、'.join(missing)} 暫時抓不到股價，未計入總覽。")


def stock_live_block(symbol: str) -> None:
    """個股頁頂部：持倉即時損益＋⚡ 第一手異動與籌碼雷達。"""
    live = st.session_state.get("live_stock", False)
    rt_map = mis_quotes([symbol])
    if pos := st.session_state.positions.get(symbol):
        if c := live_calcs({symbol: pos}, rt_map).get(symbol):
            nt = tone_of(c["net"])
            hero = tile("💰 即時預估淨損益",
                        f"<div class='tw-big tw-num {tcls(nt)}'>{c['net']:+,.0f}"
                        f"<span style='font-size:.45em;opacity:.7'> 元</span></div>"
                        + tw_chip(f"{arrow_of(c['net_pct'])} {abs(c['net_pct']):.2f}%", nt)
                        + "<div class='tw-note'>已預扣賣出手續費與證交稅（券商：" + esc(fee_rule()["label"]) + "）</div>",
                        nt, "span2 hero")
            st.markdown(bento([
                hero,
                tile("持倉即時市值", f"<div class='tw-mid tw-num'>{c['market_value']:,.0f}</div>"
                                     f"<div class='tw-label'>元｜現價 <span class='tw-num'>{c['price']:,.2f}</span></div>"),
                tile("含次月退傭實拿", f"<div class='tw-mid tw-num {tcls(tone_of(c['net_rebate']))}'>"
                                       f"{c['net_rebate']:+,.0f}</div><div class='tw-label'>元</div>",
                     tone_of(c["net_rebate"])),
            ], 4), unsafe_allow_html=True)
    render_firsthand_radar(firsthand_data(symbol, rt_map))
    live_stamp(live)


# =====================================================================
# ⏳ 歷史策略回測驗證：無未來視角滾動盲測（Walk-Forward；計入手續費、退傭與證交稅）
# =====================================================================
BT_BUY_TH, BT_SELL_TH = 55, 45  # 多因子波段門檻：與燈號「≥55 偏多、≤45 偏空」一致
BT_WARMUP_DAYS = 120  # 往前多抓的日曆天：確保 ≥ 60 個交易日暖機（含春節等長假），MA60／RSI／MACD 有值
BT_MAX_YEARS = 5      # 開始日最早可選 5 年前
WF_EXTRA_DAYS = 130   # 再往前多抓的日曆天：第一次決策要回顧過去 60 個交易日，且回顧窗口首日也要有指標


@st.cache_data(ttl=3600, max_entries=10, show_spinner=False)
def load_backtest_range(symbol: str, start: date, end: date) -> pd.DataFrame:
    """回測用日 K：從「開始日 − 暖機緩衝」抓到結束日，算好全部指標（含暖機期，交易時再切掉）。"""
    df = yf.Ticker(symbol).history(start=start - timedelta(days=BT_WARMUP_DAYS), end=end + timedelta(days=1),
                                   auto_adjust=False)
    if df.empty:
        return df
    df = df[["Open", "High", "Low", "Close", "Volume"]].copy()
    df.index = df.index.tz_localize(None)
    df = with_official(df, symbol, pd.Timestamp(end))
    if df.empty:
        return df
    return add_indicators(df)


@st.cache_data(ttl=3600, max_entries=10, show_spinner=False)
def backtest_signals(symbol: str, start: date, end: date) -> tuple[pd.DataFrame, pd.Series, pd.Series]:
    """回傳 (含暖機期的日 K, 演練區間每日趨勢評分, 每日停損價)。
    評分只用當日以前的資料（含暖機期）；停損價 = 近 20 日最低 × 0.97。指標尚未算出的日子（上市未滿 60 日）略過。"""
    full = load_backtest_range(symbol, start, end)
    if full.empty:
        return full, pd.Series(dtype=float), pd.Series(dtype=float)
    days = full.index.normalize()
    in_range = (days >= pd.Timestamp(start)) & (days <= pd.Timestamp(end))
    valid = full[["MA60", "RSI", "DIF", "DEA", "HIST"]].notna().all(axis=1)
    scores, stops, idx = [], [], []
    for i in [i for i, ok in enumerate(in_range & valid) if ok]:
        w = full.iloc[: i + 1]
        scores.append(score_signals(w)[0])
        stops.append(float(w["Low"].iloc[-20:].min()) * 0.97)
        idx.append(full.index[i])
    return full, pd.Series(scores, index=idx, dtype=float), pd.Series(stops, index=idx, dtype=float)


def net_fee(amount: float, odd: bool, rule: dict) -> int:
    """實際負擔的手續費：次月退傭制 = 牌告手續費 − 退傭；當下折抵制 = 折後手續費。"""
    fee = charged_fee(amount, odd, rule)
    return fee if rule.get("instant") else fee - _floor(fee * (1 - rule["discount"]))


def bt_fee(n: int, price: float, rule: dict) -> int:
    lots, odd = divmod(n, 1000)
    return net_fee(lots * 1000 * price, False, rule) + net_fee(odd * price, True, rule)


def bt_trade_fns(symbol: str):
    """回測共用的買賣成本函式：依所選券商手續費（含退傭）與證交稅（股票 0.3%／ETF 0.1%）。"""
    rule = fee_rule()
    tax = TAX_ETF if symbol.split(".")[0].startswith("00") else TAX_STOCK

    def buy_fn(cash: float, price: float) -> tuple[int, int]:
        n = max_buy_shares(cash, price, rule)
        return n, _round(n * price) + bt_fee(n, price, rule)

    def sell_fn(n: int, price: float) -> int:
        return _round(n * price) - bt_fee(n, price, rule) - _floor(n * price * tax)

    return rule, buy_fn, sell_fn


def render_backtest(symbol: str, name: str) -> None:
    """⏳ 歷史策略回測驗證：每 20 個交易日只用「當時以前」的資料判斷市況、決定操作方式，再用之後未知的行情真實演練。"""
    st.subheader(t_label("⏳ 時光機實戰演練（不偷看未來）", "⏳ Walk-Forward 無未來視角滾動盲測"))
    today = pd.Timestamp.now(tz=TZ).date()
    earliest = (pd.Timestamp(today) - pd.DateOffset(years=BT_MAX_YEARS)).date()
    d1, d2, d3 = st.columns(3)
    start = d1.date_input("開始演練日期", value=(pd.Timestamp(today) - pd.DateOffset(years=1)).date(),
                          min_value=earliest, max_value=today, key="bt_start",
                          help=f"AI 假設在這一天進場，只知道這天以前的行情（最早可選 {BT_MAX_YEARS} 年前）。")
    end = d2.date_input("結束日期", value=today, min_value=earliest, max_value=today, key="bt_end")
    capital = d3.number_input("💵 模擬初始本金（元）", min_value=10_000, max_value=100_000_000, value=100_000,
                              step=10_000, format="%d", key="bt_capital_ntd")
    st.caption(f"🔒 **{t_label('不偷看未來的時光機演練', '無未來視角滾動盲測')}**：每 {bt.WF_PERIOD} 個交易日（約每月）站在當時的決策日，只看過去 "
               f"{bt.WF_LOOKBACK} 個交易日的市況決定接下來 1 個月的操作方式（多頭趨勢 → 月線趨勢＋8% 移動停利或多因子波段、"
               "爆量起漲 → 帶量突破追擊、區間震盪 → RSI 超跌低接反彈、空頭轉弱 → 空手觀望避險），"
               "再用當時還不知道的真實行情買賣（收盤判斷、隔日開盤成交），計入所選券商手續費（含退傭）與證交稅，現金與持股一路延續。")
    if start >= end:
        st.warning("開始演練日期必須早於結束日期。")
        return
    with st.spinner("下載歷史股價並逐月滾動盲測…"):
        try:
            full, scores, stops = backtest_signals(symbol, start - timedelta(days=WF_EXTRA_DAYS), end)
        except Exception as e:  # noqa: BLE001
            st.error(f"歷史股價下載失敗：{e}")
            return
        if full.empty:
            st.warning("查無歷史股價。")
            return
        d = bt.wf_prepare(full, scores, stops)
        days = d.index.normalize()
        in_range = np.flatnonzero((days >= pd.Timestamp(start)) & (days <= pd.Timestamp(end)))
        first = max(int(in_range[0]), bt.wf_first_ready(d) + 1) if len(in_range) else 0
        if not len(in_range) or first > int(in_range[-1]) - 19:
            st.warning("可演練的交易日不足 20 天（區間太短，或股票上市太短、還無法回顧過去 60 個交易日並計算季線），"
                       "請拉長區間或改選較晚的開始日。")
            return
        rule, buy_fn, sell_fn = bt_trade_fns(symbol)
        r = bt.run_walk_forward(d, first, int(in_range[-1]), capital, buy_fn, sell_fn, BT_BUY_TH, BT_SELL_TH)
    if not r["bh_feasible"]:
        st.warning("模擬本金不足以買進 1 股，請提高本金。")
        return

    eq, bh, logs = r["equity"], r["bh_equity"], r["logs"]
    fin, bh_fin = eq.iloc[-1], bh.iloc[-1]
    gain, edge = fin - capital, fin - bh_fin
    with st.container(border=True):
        st.markdown(f"#### 💰 初始本金 {capital:,.0f} 元 ➔ 最終總資金 {fin:,.0f} 元")
        k1, k2, k3, k4, k5 = st.columns(5)
        k1.metric("淨損益金額", f"{gain:+,.0f} 元", f"買進持有 {bh_fin - capital:+,.0f} 元", delta_color="off")
        k2.metric(t_label("演練總報酬率", "盲測總報酬率"), f"{r['total_return']:+.2f}%", f"買進持有 {r['bh_return']:+.2f}%", delta_color="off")
        k3.metric(t_label("🎯 交易賺錢的比例", "勝率（Win Rate）"), f"{r['win_rate']:.1f}%" if r["win_rate"] is not None else "—",
                  f"{r['n_trades']} 輪完整交易" + ("＋持有中" if r["open_position"] else ""), delta_color="off",
                  help="一輪完整交易＝從買進到全數出清；勝率＝扣除手續費與證交稅後獲利的比例")
        k4.metric(t_label("📉 史上最慘跌多少", "📉 最大回撤（Max Drawdown, MDD）"), f"{r['mdd']:.2f}%",
                  f"買進持有 {r['bh_mdd']:.2f}%", delta_color="off",
                  help=t_label("從最高點的總資金一路跌到之後最低點，最多曾經少掉幾 %；越小越抗跌。",
                               "淨值自前高回落至後續低點的最大跌幅（%），衡量策略下檔風險。"))
        k5.metric(t_label("⚖️ 賺的時候比賠的時候多幾倍", "⚖️ 平均賺賠比（Profit/Loss Ratio）"),
                  f"{r['payoff']:.2f} 倍" if r.get("payoff") is not None else "—",
                  delta_color="off",
                  help=t_label("賺錢那幾輪平均賺幾 % ÷ 賠錢那幾輪平均賠幾 %；大於 1 代表賺的時候賺得比賠的時候多。"
                               "需同時有賺有賠的完整交易才算得出來。",
                               "獲利交易平均報酬率 ÷ 虧損交易平均報酬率絕對值（以完整交易計）；需同時有獲利與虧損交易。"))
        st.markdown(f"與同期買進持有（最終 {bh_fin:,.0f} 元）相比，盲測"
                    f"<b style='color:{pnl_color(edge)}'>{'多賺' if edge >= 0 else '少賺'} {abs(edge):,.0f} 元</b>。"
                    f"<span style='opacity:.6;font-size:13px'>　演練期間 {r['start']:%Y-%m-%d} 至 {r['end']:%Y-%m-%d}"
                    f"（{len(eq)} 個交易日、{len(logs)} 次決策、換操作方式 {r['n_switches']} 次）｜券商：{rule['label']}"
                    + (f"｜⚠️ 所選開始日 {start} 歷史資料不足，實際從 {r['start']:%Y-%m-%d} 起算"
                       if r["start"].date() > start + timedelta(days=7) else "") + "</span>",
                    unsafe_allow_html=True)

    fig = go.Figure()
    fig.add_trace(go.Scatter(x=bh.index, y=bh, name="買進持有", line=dict(color="#9e9e9e", width=1.5, dash="dash"),
                             hovertemplate="%{x|%Y-%m-%d}　%{y:,.0f} 元<extra>買進持有</extra>"))
    fig.add_trace(go.Scatter(x=eq.index, y=eq, name="盲測總資金", line=dict(color="#1565c0", width=2.5),
                             hovertemplate="%{x|%Y-%m-%d}　%{y:,.0f} 元<extra>盲測</extra>"))
    fig.add_hline(y=capital, line=dict(color="#bdbdbd", width=1, dash="dot"),
                  annotation_text=f"初始本金 {capital:,.0f} 元", annotation_position="bottom left")
    fig.update_layout(title="📈 模擬總資金（元）每日變化", height=420, hovermode="x unified",
                      yaxis=dict(title="總資金（元）", tickformat=",.0f", ticksuffix=" 元"),
                      margin=dict(l=10, r=10, t=50, b=10), legend=dict(orientation="h", y=-0.15))
    show_chart(fig, width="stretch")

    st.markdown("#### 📜 當時判斷與交易明細")
    rows = []
    for lg in logs:
        rows.append({"決策日期": f"{lg['decision_day']:%Y-%m-%d}",
                     "AI 當時看到的過去市況依據（未偷看未來）": lg["basis"],
                     "當時採用的操作方式": lg["choice"], "日期": "", "買賣動作": "🧭 本期決策", "買賣價格": None, "股數": None,
                     "淨損益(元)": None,
                     "操作後總資金餘額(元)": round(lg["start_value"])})
        for x in lg["actions"]:
            sell = x["side"] == "sell"
            rows.append({"決策日期": "", "AI 當時看到的過去市況依據（未偷看未來）": "",
                         "當時採用的操作方式": "", "日期": f"{x['date']:%Y-%m-%d}",
                         "買賣動作": ("🔻 " if sell else "🔺 ") + x["action"] + f"（{x['reason']}）",
                         "買賣價格": round(x["price"], 2), "股數": x["qty"],
                         "淨損益(元)": round(x["pnl"]) if sell else None,
                         "操作後總資金餘額(元)": round(x["cash"] + x["after"] * x["price"])})
    if ot := r.get("open_trade"):
        rows.append({"決策日期": "", "AI 當時看到的過去市況依據（未偷看未來）": "", "當時採用的操作方式": "",
                     "日期": f"{ot['估算日']:%Y-%m-%d}", "買賣動作": "⏸️ 持有中（以最新收盤價估算，已預扣賣出成本）",
                     "買賣價格": round(ot["估算價"], 2), "股數": ot["股數"], "淨損益(元)": round(ot["pnl"]),
                     "操作後總資金餘額(元)": round(fin)})
    for row in rows:
        row["買賣價格"] = num_cell(row["買賣價格"], "{:,.2f}") if row["買賣價格"] is not None else ""
        row["股數"] = num_cell(row["股數"], "{:,}") if row["股數"] is not None else ""
        row["淨損益(元)"] = num_cell(row["淨損益(元)"], "{:+,.0f}", signed=True) if row["淨損益(元)"] is not None else ""
        row["操作後總資金餘額(元)"] = num_cell(row["操作後總資金餘額(元)"], "{:,.0f}")
    st.markdown(dict_table(rows, left=("AI 當時看到的過去市況依據（未偷看未來）", "買賣動作"), max_h=520),
                unsafe_allow_html=True)
    st.caption("淨損益＝賣出股數相對平均買進成本（含買進手續費），已扣賣出手續費與證交稅；總資金餘額：決策列＝決策日收盤的總資金"
               "（持股已預扣賣出成本），買賣列＝操作後現金＋持股 × 成交價。")
    st.caption("🧭 決策列只用決策日收盤以前的資料；其下的 🔺 買進／🔻 賣出是接下來約 20 個交易日照該操作方式實際成交的結果。"
               "換操作方式時持股不強制賣出，改由新方式的出場規則接手；改為空手觀望則隔日開盤全數出清。")
    st.caption("⚠️ 盲測已杜絕未來資料，但未計入滑價、漲跌停無法成交與除權息調整（使用未還原股價）；"
               "過去績效不代表未來報酬，僅供評估策略在實戰中的可行性。")


# =====================================================================
# 頁面：🏠 個人投資戰情室首頁（極簡：資產卡片／股息股東會／重大資訊）
# =====================================================================
TWSE_DIVIDEND = "https://openapi.twse.com.tw/v1/opendata/t187ap45_L"   # 上市公司股利分派情形
TWSE_MEETING = "https://openapi.twse.com.tw/v1/opendata/t187ap41_L"    # 上市公司股東會日期
CASH_DIV_FIELDS = ("股東配發-盈餘分配之現金股利(元/股)", "股東配發-法定盈餘公積發放之現金(元/股)",
                   "股東配發-資本公積發放之現金(元/股)")


def _twse_rows(url: str) -> list[dict]:
    """證交所 OpenAPI（沿用 market_scan 的 SSL 處理：一般驗證 → 寬鬆旗標 → verify=False）。"""
    return ms._get_json(url)


def _roc_text(s) -> str | None:
    d = ms.roc_to_date(str(s or "").strip())
    return d.isoformat() if d else None


@st.cache_data(ttl=21600, max_entries=1, show_spinner=False)
def load_twse_dividends() -> dict[str, dict]:
    """t187ap45_L：每檔取最新一期（股利年度＋董事會決議日最新）的每股現金股利與股東會日期。"""
    out: dict[str, dict] = {}
    for r in _twse_rows(TWSE_DIVIDEND):
        code = str(r.get("公司代號", "")).strip()
        rank = (str(r.get("股利年度", "")).zfill(3), str(r.get("董事會（擬議）股利分派日", "")))
        if code and (code not in out or rank > out[code]["rank"]):
            cash = sum(ms.to_float(r.get(k)) or 0 for k in CASH_DIV_FIELDS)
            out[code] = {"rank": rank, "cash": round(cash, 4), "period": r.get("股利所屬年(季)度") or "",
                         "meeting": _roc_text(r.get("股東會日期"))}
    return out


@st.cache_data(ttl=21600, max_entries=1, show_spinner=False)
def load_twse_meetings() -> dict[str, str]:
    """t187ap41_L：每檔最新的股東常（臨時）會開會日期。"""
    out: dict[str, str] = {}
    for r in _twse_rows(TWSE_MEETING):
        code, day = str(r.get("公司代號", "")).strip(), _roc_text(r.get("開會日期"))
        if code and day and day > out.get(code, ""):
            out[code] = day
    return out


@st.cache_data(ttl=21600, max_entries=50, show_spinner=False)
def load_yf_dividend(symbol: str) -> dict:
    """yfinance 除息日、股息發放日與最近一次每股股利（官方查無時備援）。"""
    out: dict = {}
    t = yf.Ticker(symbol)
    try:
        cal = t.calendar or {}
        if isinstance(cal, dict):
            for key, name in (("Ex-Dividend Date", "ex"), ("Dividend Date", "pay")):
                if cal.get(key):
                    out[name] = pd.Timestamp(cal[key]).date().isoformat()
    except Exception:
        pass
    try:
        info = t.info or {}
        if "ex" not in out and info.get("exDividendDate"):
            out["ex"] = pd.Timestamp(info["exDividendDate"], unit="s").date().isoformat()
        if info.get("lastDividendValue"):
            out["cash"] = float(info["lastDividendValue"])
    except Exception:
        pass
    return out


def date_cell(day: str | None) -> str:
    if not day:
        return "待公告"
    return f"{day}（已過）" if day < pd.Timestamp.now(tz=TZ).date().isoformat() else day


def dividend_rows(holdings: dict[str, dict]) -> tuple[list[dict], list[str]]:
    errors = []
    try:
        divs = load_twse_dividends()
    except Exception:
        divs, errors = {}, errors + ["證交所股利分派（t187ap45_L）"]
    try:
        meetings = load_twse_meetings()
    except Exception:
        meetings, errors = {}, errors + ["證交所股東會日期（t187ap41_L）"]
    rows = []
    for sym, p in holdings.items():
        code = sym.split(".")[0]
        off, yfd = divs.get(code) or {}, load_yf_dividend(sym)
        cash = off.get("cash") if off.get("cash") else yfd.get("cash")
        rows.append({
            "股票名稱(代號)": f"{load_name(sym)}({code})",
            "持有股數": p["shares"],
            "每股現金股利": round(cash, 4) if cash else None,
            "預估可領股息(元)": round(cash * p["shares"]) if cash else None,
            "除息日": date_cell(yfd.get("ex")),
            "股息發放日": date_cell(yfd.get("pay")),
            "股東會日期": date_cell(meetings.get(code) or off.get("meeting")),
        })
    return rows, errors


def home_news(symbol: str, name: str, material: dict[str, list[dict]], limit: int = 3) -> list[dict]:
    """官方重大訊息優先；沒有時先補近期重要公告新聞，再補 Google News 近 7 天新聞（不足時放寬到 30 天），去重後取 limit 則。"""
    code = symbol.split(".")[0]
    query = f"{name} {code}" if name != symbol else code
    news = fetch_google_news(f"{query} when:7d", limit=10)
    if len(news) < limit:
        news += fetch_google_news(f"{query} when:30d", limit=10)
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    news.sort(key=lambda x: x["published"] or oldest, reverse=True)
    official = material.get(code, [])
    filings = [] if official else recent_filings(symbol, name)  # 當日無官方重訊 → 近期重要公告彙整
    out, seen = [], set()
    for n in official + filings + news:
        key = re.sub(r"\W", "", n["title"])[:30]
        if n["title"] and key not in seen:
            seen.add(key)
            out.append(n)
        if len(out) >= limit:
            break
    return out


DIGEST_HOURS, DIGEST_MAX_STOCKS, DIGEST_MAX_ITEMS = 48, 12, 15
DIGEST_SYSTEM = """你是台股持股情報整理助理。只能根據使用者提供的新聞／重訊清單與持倉資料整理，不可捏造清單以外的事件或數字。
請用 Markdown 輸出以下三段（標題照抄），全文精簡：
### 📌 今日持股關鍵大事懶人包
最多 3 條，每條一句話講完今天發生什麼事，開頭標註股票名稱。
### ⚖️ 對你目前持倉的實質影響
逐檔（只寫有相關新聞的股票）標註「偏利多／偏利空／短期雜音」其一，並結合持股均價與目前價格給出客觀提醒；沒有持倉的自選股註明「尚未持有」。
### 👀 接下來看盤觀察重點
2～4 條具體可觀察的事項（例如公告後的量價反應、法說會日期、營收公布）。
最後一行加上：「以上為新聞整理，不構成投資建議。」"""


def digest_items(symbols: list[str], material: dict[str, list[dict]]) -> list[dict]:
    """彙整各股近 DIGEST_HOURS 小時的官方重訊與新聞（沿用 home_news 的快取與去重），新到舊排序。"""
    syms = list(dict.fromkeys(symbols))[:DIGEST_MAX_STOCKS]
    prefetch([lambda s=sym: home_news(s, load_name(s), material, limit=6) for sym in syms])  # 平行預熱（各請求 4 秒超時）
    cutoff = datetime.now(timezone.utc) - timedelta(hours=DIGEST_HOURS)
    out = []
    for sym in syms:
        name = load_name(sym)
        for n in home_news(sym, name, material, limit=6):
            pub = n.get("published")
            if pub is None and not n.get("official"):
                continue
            if pub is not None and pub < cutoff:
                continue
            out.append({**n, "sym": sym, "name": name})
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    out.sort(key=lambda x: x["published"] or oldest, reverse=True)
    return out[:DIGEST_MAX_ITEMS]


def digest_holdings(symbols: list[str]) -> list[dict]:
    """持倉均價 vs 最新價（批次報價，與首頁報價一覽共用快取）。"""
    q = batch_quotes(quote_key(symbols))
    rows = []
    for sym in symbols:
        p = st.session_state.positions.get(sym) or {}
        price = (q.get(sym) or {}).get("close")
        shares, cost = int(p.get("shares") or 0), float(p.get("cost") or 0)
        rows.append({"sym": sym, "name": load_name(sym), "shares": shares, "cost": cost, "price": price,
                     "pct": (price / cost - 1) * 100 if price and shares and cost else None})
    return rows


def digest_prompt(items: list[dict], holds: list[dict]) -> str:
    lines = ["【持倉與自選股】"]
    for h in holds:
        if h["shares"]:
            lines.append(f"- {h['name']}（{h['sym']}）持有 {h['shares']:,} 股、均價 {h['cost']:,.2f} 元、最新價 "
                         + (f"{h['price']:,.2f} 元（相對均價 {h['pct']:+.2f}%）" if h["pct"] is not None else "暫無"))
        else:
            lines.append(f"- {h['name']}（{h['sym']}）尚未持有" + (f"，最新價 {h['price']:,.2f} 元" if h["price"] else ""))
    lines.append(f"\n【近 {DIGEST_HOURS} 小時新聞與官方重訊（新到舊）】")
    for n in items:
        tag = "官方重訊" if n.get("official") else "公告新聞" if n.get("filing") else n.get("source", "新聞")
        when = f"{n['published']:%m/%d %H:%M}" if n.get("published") else "今日"
        lines.append(f"- [{n['name']}] {when}｜{tag}｜{n['title']}")
    return "\n".join(lines)


def digest_local(items: list[dict], holds: list[dict]) -> str:
    """沒有 AI 金鑰或 AI 失敗時的本地規則摘要：只做整理與數字，不判斷利多利空。"""
    top = sorted(items, key=lambda n: not n.get("official"))[:3]
    out = ["### 📌 今日持股關鍵大事懶人包"]
    out += [f"- **{md_html(n['name'])}**：{md_html(n['title'])}" for n in top] or ["- 近期沒有抓到相關新聞或重訊。"]
    out.append("### ⚖️ 對你目前持倉的實質影響")
    count = {}
    for n in items:
        count[n["sym"]] = count.get(n["sym"], 0) + 1
    related = [h for h in holds if count.get(h["sym"])]
    for h in related:
        pos = (f"持有 {h['shares']:,} 股、均價 {h['cost']:,.2f}，目前相對均價 {h['pct']:+.2f}%" if h["pct"] is not None
               else "尚未持有" if not h["shares"] else "暫無最新價")
        out.append(f"- **{md_html(h['name'])}**：{count[h['sym']]} 則相關消息；{pos}。")
    if not related:
        out.append("- 今天沒有與持股相關的消息。")
    out += ["### 👀 接下來看盤觀察重點",
            "- 有官方重訊的股票，留意公告後的量能（量比）與股價反應。",
            "- 到「⚡ 第一手異動與籌碼雷達」確認法人買賣超是否與新聞方向一致。",
            "（本地規則摘要：只整理清單與數字，不判斷利多利空；填入 Gemini API Key 可產生 AI 總結。）"]
    return "\n".join(out)


def render_home_digest(symbols: list[str], material: dict[str, list[dict]], title: bool = True) -> None:
    """🏠 首頁：📰 今日持股與自選股情報總結（新聞清單＋按需 AI 總結）。"""
    if title:
        st.subheader("📰 今日持股與自選股情報總結")
    items = digest_items(symbols, material)
    holds = digest_holdings(list(dict.fromkeys(symbols))[:DIGEST_MAX_STOCKS])
    today = pd.Timestamp.now(tz=TZ).strftime("%Y-%m-%d")
    pos_key = tuple((h["sym"], h["shares"], h["cost"]) for h in holds)
    ai_key = (today, pos_key, lang_mode())  # 同一天、同持倉、同閱讀風格：切換頁面不用重按
    if st.button("✨ 一鍵 AI 總結今日持股情報", type="primary", key="btn_home_digest", width="stretch"):
        text, how = None, "local"
        if api_key and items:
            with st.spinner("AI 整理今日持股情報中，約需 10–40 秒…"):
                try:
                    text, how = call_gemini_with_fallback(digest_prompt(items, holds), DIGEST_SYSTEM, temperature=0.3), "ai"
                except Exception as e:  # noqa: BLE001
                    st.warning(f"AI 總結失敗，改用本地規則摘要：{str(e)[:200]}")
        st.session_state["home_digest"] = {"key": ai_key, "how": how,
                                           "text": text or digest_local(items, holds)}
    res = st.session_state.get("home_digest")
    if res and res["key"] == ai_key:
        with st.container(border=True):
            st.markdown(res["text"].replace("$", r"\$"))
            if res["how"] == "local":
                st.caption("ℹ️ 以本地規則整理（未呼叫 AI）。")
    if not items:
        st.caption(f"近 {DIGEST_HOURS} 小時沒有抓到這些股票的新聞或官方重訊。")
    for n in items:
        chip = f"<span class='tw-src'>{esc(n['name'])} {esc(n['sym'].split('.')[0])}</span>"
        if n.get("official"):
            chip += src_chip("official")
        elif n.get("filing"):
            chip += src_chip("filing")
        title = md_html(n["title"])
        title = f"[{title}]({n['link']})" if n.get("link") else title
        when = fmt_time(n["published"]) if n.get("published") else "今日"
        src = "" if n.get("official") else f"｜{md_html(n['source'])}"
        st.markdown(f"- {chip}{title} <span class='tw-news-meta'>{when}{src}</span>", unsafe_allow_html=True)
    st.caption(f"每檔取最新 6 則（官方重訊優先），只列近 {DIGEST_HOURS} 小時內、最多 {DIGEST_MAX_ITEMS} 則；"
               f"最多彙整 {DIGEST_MAX_STOCKS} 檔，新聞約 15 分鐘更新。")


# =====================================================================
# 🏠 首頁最上方：🤖 AI 戰情諮詢對話框（唯一一個自然語言輸入框，幕後自動路由）
# 載入首頁時不呼叫 AI、不抓額外資料；按下「🚀 立即諮詢分析」才辨識股票、帶入數據與精算。
# =====================================================================
CONSULT_MAX_STOCKS = 3
CONSULT_NUM = r"\d+(?:,\d{3})*(?:\.\d+)?"
CONSULT_SELL_KW = ("止損", "停損", "停利", "止盈", "賣出", "賣掉", "出清", "出場", "賣")
CONSULT_BUY_KW = ("買回", "接回", "回補", "買進", "買入", "再買", "攤平", "加碼", "承接", "買")
CONSULT_DIP_KW = ("跌到", "跌至", "跌回", "回到", "回測", "拉回到", "拉回", "低點")
CONSULT_SYSTEM = """你是台股戰情諮詢顧問，只能根據使用者提供的「問題、持倉、行情籌碼數據、官方重訊與內部人申報、程式精算結果」回答。
嚴格規則：
1. 所有金額、股數、回本價一律直接引用【程式精算結果】，嚴禁自行心算或推算新的數字；資料沒有的就說「資料不足」。
2. 不可捏造清單以外的新聞、事件、財測或價位；支撐壓力與停損價只能引用提供的數值。
3. 判斷消息真偽時，以官方重訊、三大法人買賣超、量能與內部人申報（第一手）為主，媒體新聞為輔。
請用 Markdown 依序輸出以下四段（標題照抄），全文精簡、每段 2～4 點：
### 📖 白話直白解讀
（這則訊息或這個操作劇本到底在講什麼、精算結果一眼看懂）
### 🎭 情報真偽鑑定
（判斷是誘餌陷阱、洗盤假利空、順風車或真警訊；若是操作劇本，評估成功條件、踏空風險與稅費成本）
### 🛡️ 行動與風控重點
（結合持倉均價、支撐壓力與停損參考價，給出警覺點、離場價位或分批買入重點）
### 👀 接下來 3 天關鍵觀察指標
（2～4 個具體可觀察的指標）
最後一行加上：「以上僅供研究參考，不構成投資建議。」"""
CONSULT_BULL = ("營收創新高", "創新高", "庫藏股", "買回庫藏", "法說會", "調升", "上修", "獲利成長", "接單", "訂單",
                "擴產", "配息", "增加股利", "取得專利", "策略聯盟", "得標", "轉虧為盈")
CONSULT_BEAR = ("處分", "減資", "虧損", "下修", "停工", "火災", "違約", "注意股", "處置", "全額交割", "申報轉讓",
                "賣股", "裁罰", "訴訟", "跳票", "下市", "掏空", "衰退", "減少")


def consult_universe() -> dict[str, str]:
    """可辨識的股票：持倉＋自選股＋常用股＋官方盤後全市場（代號 → 中文簡稱）。"""
    names = {s: n for s, n in COMMON_STOCKS.items()}
    for sym, q in official_daily().items():
        if q.get("name"):
            names.setdefault(sym, q["name"])
    for sym in [*st.session_state.positions, *st.session_state.watchlist]:
        names.setdefault(sym, load_name(sym))
    return names


def consult_parse(question: str) -> dict:
    """從自然語言問題解析：提到的股票、賣出價、買回價、張數／股數（價位以前後文的關鍵字判斷）。"""
    q = question.replace("＄", "").replace("$", "")
    sell = buy = shares = None
    used: list[tuple[int, int]] = []
    if m := re.search(rf"({CONSULT_NUM})\s*張", q):
        shares, used = int(float(m.group(1).replace(",", "")) * 1000), [m.span()]
    elif m := re.search(r"(\d[\d,]*)\s*股(?!價|票|東|利|息)", q):
        shares, used = int(m.group(1).replace(",", "")), [m.span()]
    for m in re.finditer(CONSULT_NUM, q):
        if any(a <= m.start() < b for a, b in used):
            continue
        after, before = q[m.end():m.end() + 8], q[max(0, m.start() - 6):m.start()]
        if re.match(r"\s*(?:%|％|天|日|月|年|檔|次|倍|成)", after):
            continue
        a_txt = re.sub(r"^\s*(?:元|塊)?\s*", "", after)
        kind = None
        if any(a_txt.lstrip("附近左右時就先再").startswith(k) for k in CONSULT_SELL_KW):
            kind = "sell"
        elif any(a_txt.lstrip("附近左右時就先再").startswith(k) for k in CONSULT_BUY_KW):
            kind = "buy"
        elif any(k in before for k in CONSULT_DIP_KW):
            kind = "buy"
        elif any(before.rstrip(" 在於用以價").endswith(k) for k in CONSULT_BUY_KW):
            kind = "buy"
        elif any(before.rstrip(" 在於用以價").endswith(k) for k in CONSULT_SELL_KW):
            kind = "sell"
        if not kind:
            continue
        v = float(m.group(0).replace(",", ""))
        if v <= 0:
            continue
        if kind == "sell" and sell is None:
            sell = v
        elif kind == "buy" and buy is None:
            buy = v
        used.append(m.span())
    rest = "".join(" " if any(a <= i < b for a, b in used) else ch for i, ch in enumerate(q))
    universe = consult_universe()
    found: list[str] = []
    for code in re.findall(r"(?<![\d.])(\d{4,6}[A-Z]?)(?![\d.])", rest.upper()):
        for sym in (f"{code}.TW", f"{code}.TWO"):
            if sym in universe and sym not in found:
                found.append(sym)
                break
    taken = rest
    for sym, name in sorted(universe.items(), key=lambda kv: -len(kv[1] or "")):
        if name and len(name) >= 2 and name in taken and sym not in found:
            found.append(sym)
            taken = taken.replace(name, " ")
    return {"symbols": found[:CONSULT_MAX_STOCKS], "sell": sell, "buy": buy, "shares": shares}


def consult_breakeven(symbol: str, shares: int, cash: float, basis: float, rule: dict) -> float | None:
    """總資產回本價：股價漲到多少時「賣出 shares 股的實拿現金＋手上現金」≥ 原始投入成本（含手續費與證交稅）。"""
    if shares <= 0 or basis <= 0:
        return None
    if cash >= basis:
        return 0.0
    lo, hi = 0.0, max(basis / shares * 3, 1.0)
    while trade_sell(symbol, 0, shares, hi, rule)["net_in"] + cash < basis:
        hi *= 2
    for _ in range(60):
        mid = (lo + hi) / 2
        if trade_sell(symbol, 0, shares, mid, rule)["net_in"] + cash >= basis:
            hi = mid
        else:
            lo = mid
    return math.ceil(hi * 100) / 100


def consult_max_rebuy_price(n: int, cash: float, rule: dict) -> float | None:
    """實拿現金 cash 要買回 n 股（含手續費），買回價最高可以是多少。"""
    if n <= 0 or cash <= 0:
        return None
    lo, hi = 0.0, cash / n
    for _ in range(60):
        mid = (lo + hi) / 2
        if buy_cash_needed(n, mid, rule)[0] <= cash:
            lo = mid
        else:
            hi = mid
    return math.floor(lo * 100) / 100


def consult_scenario(symbol: str, price: float | None, hold: dict | None, req: dict, rule: dict) -> dict | None:
    """Python 精算：賣出（止損／停利）→ 低點用實拿現金買回／攤平。所有數字由程式算好，AI 只能引用。"""
    sell, buy = req.get("sell"), req.get("buy")
    if not sell and not buy:
        return None
    h_sh = int((hold or {}).get("shares") or 0)
    cost = float((hold or {}).get("cost") or 0)
    n = req.get("shares") or h_sh or 1000
    assumed = not req.get("shares") and not h_sh
    out = {"symbol": symbol, "n": n, "assumed_lot": assumed, "cost": cost or None, "price": price, "rows": []}
    rows = out["rows"]
    if sell:
        s = trade_sell(symbol, cost or sell, n, sell, rule)
        out["sell"] = s
        rows += [("賣出", f"{n:,} 股 × {sell:,.2f} 元，成交金額 {s['amount']:,} 元"),
                 ("賣出手續費／證交稅", f"{s['fee']:,} 元／{s['tax']:,} 元（稅率 {s['tax_rate'] * 100:.1f}%）"),
                 ("賣出實拿現金", f"{s['net_in']:,} 元")]
        if cost:
            rows.append(("已實現淨損益", f"{s['pnl']:+,} 元（{s['pct']:+.2f}%）"))
        if s["rebate"]:
            rows.append(("次月退傭（未計入實拿）", f"{s['rebate']:,} 元"))
        same = consult_max_rebuy_price(n, s["net_in"], rule)
        if same:
            out["same_price"] = same
            rows.append(("買回原股數的最高價", f"{same:,.2f} 元（買回價要 ≤ 此價，才能用實拿現金買回同樣 {n:,} 股）"))
        if buy:
            m = max_buy_shares(s["net_in"], buy, rule)
            total, bfee = buy_cash_needed(m, buy, rule) if m else (0, 0)
            left = s["net_in"] - total
            out.update(rebuy=m, rebuy_total=total, left=left)
            rows += [("低點買回", f"{buy:,.2f} 元可買 {m:,} 股（含手續費 {bfee:,} 元，共 {total:,} 元），剩餘現金 {left:,} 元"),
                     ("股數變化", f"{m - n:+,} 股（{n:,} → {m:,}）")]
            if cost:
                basis = _round(n * cost)
                old_be, new_be = consult_breakeven(symbol, n, 0, basis, rule), consult_breakeven(symbol, m, left, basis, rule)
                out.update(old_be=old_be, new_be=new_be)
                if old_be and new_be is not None:
                    rows.append(("總資產回本價", f"{old_be:,.2f} → {new_be:,.2f} 元（{new_be - old_be:+,.2f}；"
                                               f"含賣出手續費與證交稅，原始投入 {basis:,} 元）"))
            keep_b = trade_sell(symbol, 0, n, buy, rule)["net_in"]
            swap_b = (trade_sell(symbol, 0, m, buy, rule)["net_in"] if m else 0) + left
            out["diff_dip"] = swap_b - keep_b
            gap = swap_b - keep_b
            rows.append(("真的跌到買回價時", f"換手比續抱{'多' if gap >= 0 else '少'} {abs(gap):,} 元（以買回價全部賣出的實拿現金比較）"))
            if price:
                keep_now = trade_sell(symbol, 0, n, price, rule)["net_in"]
                out["miss"] = s["net_in"] - keep_now
                miss = s["net_in"] - keep_now
                rows.append(("沒跌到就反彈回現價時（踏空）",
                             f"只剩現金 {s['net_in']:,} 元，比續抱{'多' if miss >= 0 else '少'} {abs(miss):,} 元（現價 {price:,.2f}）"))
    elif buy:
        m = req.get("shares") or 1000
        total, bfee = buy_cash_needed(m, buy, rule)
        rows.append(("買入", f"{m:,} 股 × {buy:,.2f} 元，含手續費 {bfee:,} 元，共需 {total:,} 元"))
        cash = float(st.session_state.get("cash", 0) or 0)
        if cash:
            rows.append(("可用現金", f"{cash:,.0f} 元（{'足夠' if cash >= total else f'不足 {total - cash:,.0f} 元'}）"))
        if h_sh and cost:
            nb = trade_buy({"shares": h_sh, "cost": cost}, m, buy, rule)
            be = consult_breakeven(symbol, nb["shares"], 0, _round(nb["shares"] * nb["cost"]), rule)
            out.update(new_avg=nb["cost"], new_be=be)
            rows.append(("攤平後均價", f"{cost:,.2f} → {nb['cost']:,.2f} 元（{h_sh:,} → {nb['shares']:,} 股）"))
            if be:
                rows.append(("攤平後回本價", f"{be:,.2f} 元（含賣出手續費與證交稅）"))
        out["buy_only"] = {"n": m, "total": total}
    if assumed:
        rows.insert(0, ("試算股數", "未持有且未指定張數，以 1 張（1,000 股）試算"))
    return out


def consult_stock(symbol: str) -> dict:
    """單檔戰情：現價、持倉、支撐壓力、技術評分、三大法人、重訊與內部人申報（皆沿用既有快取）。"""
    name = load_name(symbol)
    rt = mis_quotes([symbol]).get(symbol) or {}
    price = rt.get("price") or (batch_quotes(quote_key([symbol])).get(symbol) or {}).get("close")
    info = {"symbol": symbol, "name": name, "price": price, "hold": None, "tech": None, "fd": None, "block": ""}
    pos = st.session_state.positions.get(symbol) or {}
    if int(pos.get("shares") or 0) > 0:
        h = {"shares": int(pos["shares"]), "cost": float(pos.get("cost") or 0)}
        if price and h["cost"]:
            s = trade_sell(symbol, h["cost"], h["shares"], price, fee_rule())
            h.update(net=s["pnl"], pct=s["pct"])
            h["be"] = consult_breakeven(symbol, h["shares"], 0, s["basis"], fee_rule())
        info["hold"] = h
    try:
        df = _load_full_history(symbol)
        if not df.empty and len(df) >= 60:
            last = df.iloc[-1]
            sup, res = float(df["Low"].iloc[-20:].min()), float(df["High"].iloc[-20:].max())
            info["tech"] = {"support": sup, "resistance": res, "stop": sup * 0.97, "ma20": float(last["MA20"]),
                            "ma60": float(last["MA60"]), "rsi": float(last["RSI"]), "score": score_signals(df)[0]}
    except Exception:  # noqa: BLE001
        pass
    try:
        info["fd"] = firsthand_data(symbol)
        info["block"] = firsthand_block(symbol, name, info["fd"])
    except Exception:  # noqa: BLE001
        pass
    return info


def consult_calc_md(calc: dict | None) -> str:
    if not calc:
        return ""
    name = load_name(calc["symbol"])
    lines = [f"**🧮 程式精算｜{md_escape(name)}（{calc['symbol']}）**　券商：{md_escape(fee_rule()['label'])}", "",
             "| 項目 | 結果 |", "|---|---|"]
    lines += [f"| {k} | {md_escape(v)} |" for k, v in calc["rows"]]
    return "\n".join(lines)


def consult_prompt(question: str, stocks: list[dict], calc: dict | None, auto: bool) -> str:
    rule = fee_rule()
    out = [f"【使用者問題】\n{question}", "",
           f"【交易成本設定】券商 {rule['label']}；手續費牌告 0.1425%、證交稅股票 0.3%／ETF 0.1%。"]
    if auto:
        out.append("（問題沒有點名股票，以下為使用者的持倉／自選股）")
    for s in stocks:
        out.append(f"\n【{s['name']}（{s['symbol']}）】")
        out.append(f"- 現價：{s['price']:,.2f} 元" if s["price"] else "- 現價：暫無")
        if h := s["hold"]:
            line = f"- 💼 持有 {h['shares']:,} 股、買入均價 {h['cost']:,.2f} 元"
            if "net" in h:
                line += f"，預估淨損益 {h['net']:+,} 元（{h['pct']:+.2f}%），回本價 {h['be']:,.2f} 元" if h.get("be") else ""
            out.append(line)
        else:
            out.append("- 尚未持有")
        if t := s["tech"]:
            out.append(f"- 近 20 日支撐 {t['support']:,.2f}／壓力 {t['resistance']:,.2f}；停損參考（支撐 × 0.97）{t['stop']:,.2f}；"
                       f"MA20 {t['ma20']:,.2f}、MA60 {t['ma60']:,.2f}、RSI {t['rsi']:.1f}；技術評分 {t['score']}／100")
        if s["block"]:
            out.append(s["block"])
    if calc:
        out.append("\n【程式精算結果（只能引用，不可自行計算）】")
        out += [f"- {k}：{v}" for k, v in calc["rows"]]
    return "\n".join(out)


def consult_tone(stock: dict) -> tuple[int, int, list[str]]:
    """本地規則：消息面（重訊／內部人關鍵字）與籌碼面（三大法人）方向。"""
    fd = stock.get("fd") or {}
    titles = [m["title"] for m in fd.get("material", [])] + [fh.insider_text(i) for i in fd.get("insider", [])]
    news = sum(any(k in t for k in CONSULT_BULL) for t in titles) - sum(any(k in t for k in CONSULT_BEAR) for t in titles)
    ins = fd.get("insti") or {}
    flow = (ins.get("total_nd") or 0)
    return news, flow, titles


def consult_local(question: str, stocks: list[dict], calc: dict | None, auto: bool) -> str:
    """沒有 AI 金鑰或 AI 失敗時的本地規則四段回覆（只用程式數據與關鍵字規則）。"""
    plain = lang_mode() == "plain"
    a, b, c, d = [], [], [], []
    if auto and stocks:
        a.append("問題沒有點名股票，以下以你的持倉／自選股為主。")
    if calc:
        rows = dict(calc["rows"])
        if "賣出實拿現金" in rows:
            a.append(f"照你的劇本賣出，扣完手續費與證交稅實拿 **{md_escape(rows['賣出實拿現金'])}**。")
        if "股數變化" in rows:
            a.append(f"低點買回後股數變化：{md_escape(rows['股數變化'])}"
                     + (f"；總資產回本價 {md_escape(rows['總資產回本價'])}" if "總資產回本價" in rows else "") + "。")
        if "攤平後均價" in rows:
            a.append(f"攤平後均價：{md_escape(rows['攤平後均價'])}。")
        if calc.get("same_price"):
            b.append(f"這趟來回要成功，買回價必須 ≤ **{calc['same_price']:,.2f} 元**才能買回原本股數；"
                     "高於這個價就等於白繳手續費與證交稅。")
        if calc.get("miss") is not None and calc["miss"] < 0:
            b.append(f"踏空風險：如果沒跌到買回價就反彈回現價，你會比續抱少 **{abs(calc['miss']):,} 元**。")
    for s in stocks:
        news, flow, titles = consult_tone(s)
        nm = md_escape(s["name"])
        if titles:
            a.append(f"**{nm}** 近期第一手訊息：" + "；".join(md_escape(t) for t in titles[:2]))
        if titles:
            if news > 0 and flow < 0:
                b.append(f"**{nm}**：消息偏利多、但法人近期賣超 {abs(flow):,} 張 → ⚠️ 可能是「{t_label('利多出貨的誘餌', '利多出貨（誘多）')}」，別追高。")
            elif news < 0 and flow > 0:
                b.append(f"**{nm}**：消息偏利空、但法人近期買超 {flow:,} 張 → 可能是「{t_label('嚇人的假利空（洗盤）', '洗盤型假利空')}」，先觀察支撐。")
            elif news > 0 and flow > 0:
                b.append(f"**{nm}**：消息與法人同向偏多（買超 {flow:,} 張）→ 比較像「順風車」，仍要守停損。")
            elif news < 0:
                b.append(f"**{nm}**：消息偏利空" + (f"、法人也賣超 {abs(flow):,} 張" if flow < 0 else "") + " → 屬「真警訊」，提高警覺。")
            else:
                b.append(f"**{nm}**：訊息屬例行公告或方向不明，以籌碼與價格反應為準。")
        if t := s["tech"]:
            px = s["price"]
            where = ("跌破停損參考價" if px and px < t["stop"] else "在支撐之上" if px and px >= t["support"] else "接近支撐")
            c.append(f"**{nm}**：支撐 {t['support']:,.2f}、壓力 {t['resistance']:,.2f}，"
                     f"停損參考 **{t['stop']:,.2f}**；目前{where}，技術評分 {t['score']}／100。")
        if h := s["hold"]:
            if h.get("be"):
                c.append(f"**{nm}**：持有 {h['shares']:,} 股、均價 {h['cost']:,.2f}，"
                         f"扣稅費後回本價 {h['be']:,.2f}，目前預估 {h.get('net', 0):+,} 元。")
        d.append(f"**{nm}**：三大法人是否連續同向買賣超（近期合計 {flow:+,} 張）")
    if not b:
        b.append("目前沒有足夠的第一手訊息可判斷真偽，以法人動向與價格是否守住支撐為準。")
    if not c:
        c.append("缺少日 K 資料，請到「🔍 個股深度分析」確認支撐壓力後再行動。")
    d += ["成交量是否放大（量比 > 1.5）且方向與消息一致", "收盤是否守住 MA20 與近 20 日支撐"]
    if not a:
        a.append("沒有辨識到股票或價位；可以寫股票名稱／代號，例如「華通 120 元停損、跌到 105 元買回會怎樣」。")
    sec = [("### 📖 白話直白解讀", a), ("### 🎭 情報真偽鑑定", b), ("### 🛡️ 行動與風控重點", c),
           ("### 👀 接下來 3 天關鍵觀察指標", d[:4])]
    body = "\n".join(f"{h}\n" + "\n".join(f"- {x}" for x in xs) for h, xs in sec)
    tip = "（本地規則整理：只用程式數據與關鍵字判斷；填入 Gemini API Key 可得到 AI 完整解讀。）" if plain else \
          "（本地規則引擎：關鍵字＋籌碼方向判讀，未呼叫 AI。）"
    return body + f"\n\n{tip}\n\n以上僅供研究參考，不構成投資建議。"


def consult_alert_text(symbols: list[str]) -> str | None:
    """「⚡ 帶入上方預警」：取第一則內部人申報轉讓（或持股官方重訊）組成提問。"""
    try:
        insider = load_insider()[0]
    except Exception:  # noqa: BLE001
        insider = {}
    for sym in dict.fromkeys(symbols):
        if items := insider.get(sym.split(".")[0]):
            return (f"{load_name(sym)}（{sym.split('.')[0]}）{fh.insider_text(items[0])}。"
                    "這是誘餌還是順風車？我該警覺離場還是可以買入？")
    return None


def run_consult(question: str) -> None:
    req = consult_parse(question)
    positions = [s for s, p in st.session_state.positions.items() if p.get("shares", 0) > 0]
    syms, auto = req["symbols"], not req["symbols"]
    if auto:
        syms = (positions or list(st.session_state.watchlist))[:CONSULT_MAX_STOCKS]
    stocks = [consult_stock(s) for s in syms]
    calc = None
    if stocks and (req["sell"] or req["buy"]):
        s0 = stocks[0]
        calc = consult_scenario(s0["symbol"], s0["price"], s0["hold"], req, fee_rule())
    text, how = None, "local"
    if api_key:
        try:
            text = call_gemini_with_fallback(consult_prompt(question, stocks, calc, auto), CONSULT_SYSTEM, temperature=0.3)
            how = "ai"
        except Exception as e:  # noqa: BLE001
            st.warning(f"AI 分析失敗，改用本地規則回覆：{str(e)[:200]}")
    st.session_state["consult_res"] = {
        "q": question, "how": how, "text": text or consult_local(question, stocks, calc, auto),
        "calc": consult_calc_md(calc), "names": [f"{s['name']}（{s['symbol']}）" for s in stocks], "auto": auto,
        "lang": lang_mode()}


def render_consult(symbols: list[str]) -> None:
    """🤖 AI 戰情諮詢對話框：唯一輸入框＋立即諮詢按鈕；有預警時多一顆「⚡ 帶入上方預警」快捷鈕。"""
    with st.container(key="tw_card_consult", border=True):
        card_title("🤖 AI 戰情諮詢")
        alert = consult_alert_text(symbols) if symbols else None
        st.text_area("用一句話問任何問題", key="consult_q", height=90, label_visibility="collapsed",
                     placeholder="例：華通內部人申報賣股是誘餌還是順風車？／我 120 元停損賣出、跌到 105 元再買回會怎樣？")
        cols = st.columns([3, 1] if alert else [1])
        go = cols[0].button("🚀 立即諮詢分析", type="primary", key="btn_consult", width="stretch")
        if alert:
            cols[1].button("⚡ 帶入上方預警", key="btn_consult_alert", width="stretch",
                           on_click=lambda: st.session_state.update(consult_q=alert),
                           help="把內部人申報賣股預警帶入輸入框，可再自行修改。")
        q = (st.session_state.get("consult_q") or "").strip()
        if go:
            if not q:
                st.warning("請先輸入問題。")
            else:
                with st.spinner("辨識股票、帶入持倉與籌碼、精算稅費中…（使用 AI 約需 10–40 秒）"):
                    run_consult(q[:1000])
        res = st.session_state.get("consult_res")
        if res and res["q"] == q[:1000]:
            if res["names"]:
                st.caption(("未點名股票，自動帶入：" if res["auto"] else "分析標的：") + "、".join(res["names"]))
            if res["calc"]:
                st.markdown(res["calc"])
            st.markdown(res["text"].replace("$", r"\$") if res["how"] == "ai" else res["text"])
            if res["how"] == "local":
                st.caption("ℹ️ 以本地規則整理（未呼叫 AI）。")
        st.caption("按下才分析，不拖慢首頁。價位、股數與回本價由程式依目前券商手續費與證交稅精算，AI 只負責解讀。")


def page_home() -> None:
    st.title("🏠 個人投資戰情室")
    positions = {s: p for s, p in st.session_state.positions.items() if p.get("shares", 0) > 0}
    watch = st.session_state.watchlist
    render_consult([*positions, *watch])  # 🤖 AI 戰情諮詢（首頁最上方唯一對話框；按下才分析）
    render_sector_rotation("home")  # 🌐 類股資金輪動（折疊區，按下才載入）
    live = live_toggle("live_home")
    run_live(home_live_block, live, positions, list(watch))
    if not positions:  # 沒有持股：情報總結改看自選股，按下才載入（維持首頁秒開）
        if watch:
            st.subheader("📰 今日持股與自選股情報總結")
            if st.session_state.get("home_digest_on"):
                try:
                    material = load_material()[0]
                except Exception:  # noqa: BLE001
                    material = {}
                render_home_digest(list(watch), material, title=False)
            else:
                st.button("📰 載入自選股今日情報", key="home_digest_load", width="stretch",
                          on_click=lambda: st.session_state.update(home_digest_on=True))
        return

    try:
        material, _ = load_material()
    except Exception:  # noqa: BLE001
        material = {}
    # 股利（證交所 2 張表＋各持股 Yahoo）與各持股新聞同時平行預熱，下面照原順序顯示時直接命中快取
    prefetch([load_twse_dividends, load_twse_meetings]
             + [lambda s=sym: load_yf_dividend(s) for sym in positions]
             + [lambda s=sym: home_news(s, load_name(s), material) for sym in positions]
             + [lambda s=sym: home_news(s, load_name(s), material, limit=6)  # 📰 情報總結（持股＋自選股）
                for sym in list(dict.fromkeys([*positions, *watch]))[:DIGEST_MAX_STOCKS]])

    # 區塊二：📅 持股股息與股東會一覽表
    st.subheader("📅 持股股息與股東會")
    with st.spinner("讀取股利與股東會資料…"):
        rows, errors = dividend_rows(positions)
    for r in rows:  # 主題化 HTML 表格（置中對齊、無垂直格線）
        r["持有股數"] = num_cell(r["持有股數"], "{:,.0f}")
        r["每股現金股利"] = num_cell(r["每股現金股利"], "{:.4g} 元")
        r["預估可領股息(元)"] = num_cell(r["預估可領股息(元)"], "{:,.0f}")
    st.markdown(dict_table(rows), unsafe_allow_html=True)
    st.caption("每股現金股利取證交所最新一期分派（上櫃股改用 Yahoo）；除息日、發放日來自 Yahoo Finance。"
               + (f" ⚠️ {'、'.join(errors)} 暫時無法讀取。" if errors else ""))

    render_home_digest([*positions, *watch], material)  # 📰 今日持股與自選股情報總結

    # 區塊三：📢 持股公司近期重大資訊
    st.subheader("📢 持股近期重大資訊")
    for idx, sym in enumerate(positions):
        name = load_name(sym)
        with st.container(key=f"tw_card_news_{idx}"):
            head, btn = st.columns([5, 1], vertical_alignment="center")
            head.markdown(f"**{md_escape(name)}** <span style='opacity:.6'>{sym}</span>", unsafe_allow_html=True)
            btn.button("🔍 深入分析", key=f"home_{sym}", on_click=view_stock, args=(sym,), width="stretch")
            items = home_news(sym, name, material)
            if not items:
                st.caption("近期無相關資訊。")
            for n in items:
                title = md_html(n["title"])
                title = f"[{title}]({n['link']})" if n.get("link") else title
                if n.get("official"):
                    title = src_chip("official") + title
                elif n.get("filing"):
                    title = src_chip("filing") + title
                src = "" if n.get("official") else f"｜{md_html(n['source'])}"
                st.markdown(f"- {title} <span class='tw-news-meta'>{fmt_date(n['published'])}{src}</span>",
                            unsafe_allow_html=True)


# =====================================================================
# 頁面：⭐ 我的自選股總覽看板
# =====================================================================
def page_board() -> None:
    st.title("⭐ 我的自選股總覽看板")
    st.caption("一覽所有自選股的即時行情與多空燈號；點「🔎 深入分析此股」進入個股深度分析工作區。")
    render_global_bar(load_global_indicators())
    wl = st.session_state.watchlist
    if not wl:
        st.caption("自選股清單是空的，請在左側邊欄新增。")
    snaps = {sym: stock_snapshot(sym, period) for sym in wl}
    positions = st.session_state.positions
    calcs = {sym: calc_position(sym, p["shares"], p["cost"], float(snaps[sym]["close"]))
             for sym, p in positions.items() if snaps.get(sym)}

    lvl = asset_level(period, calcs)
    if lvl:
        render_asset_level(lvl)
    if calcs:
        render_portfolio_summary(calcs, [s for s in positions if s not in calcs])
    elif wl:
        st.info("💡 在左側「💰 編輯持倉成本」輸入持有股數與買入均價，這裡就會顯示投資組合總損益。")

    if wl:
        render_watchlist_table(wl, snaps, calcs)
    render_allocation_ai(lvl, calcs, snaps)

    per_row = 4
    for i in range(0, len(wl), per_row):
        cols = st.columns(per_row)
        for col, sym in zip(cols, wl[i:i + per_row]):
            with col.container(border=True):
                snap = snaps[sym]
                title = load_name(sym)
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
                if c := calcs.get(sym):
                    st.markdown(
                        f"<div style='font-size:13px;margin-top:4px'>💰 {c['shares']:,} 股 @ {c['cost']:,.2f}<br>"
                        f"淨損益 <b style='color:{pnl_color(c['net'])}'>{c['net']:+,.0f} 元"
                        f"（{c['net_pct']:+.2f}%）</b></div>",
                        unsafe_allow_html=True,
                    )
                st.button("🔎 深入分析此股", key=f"board_{sym}", on_click=view_stock, args=(sym,),
                          type="primary" if sym == symbol else "secondary", width="stretch")
    st.caption("燈號依趨勢評分：≥55 偏多、46–54 觀望、≤45 偏空。漲紅跌綠。")


def render_asset_level(lvl: dict) -> None:
    with st.container(border=True):
        a1, a2, a3, a4 = st.columns(4)
        a1.markdown(big_number("總資產（持股市值＋現金）", f"{lvl['total']:,.0f}", "#424242"), unsafe_allow_html=True)
        a2.markdown(big_number("可用現金", f"{lvl['cash']:,.0f}", "#424242"), unsafe_allow_html=True)
        a3.markdown(big_number("持股佔比", f"{lvl['stock_pct']:.1f}%", "#424242"), unsafe_allow_html=True)
        a4.markdown(big_number("現金水位", f"{lvl['cash_pct']:.1f}%", "#424242"), unsafe_allow_html=True)
        st.progress(min(max(lvl["stock_pct"] / 100, 0.0), 1.0), text=f"📊 資產水位：{lvl['text']}")


ALLOC_SYSTEM = """你是台灣股市的資金配置顧問，熟悉部位控管、分批布局與停損紀律。
規則：
- 一律使用繁體中文，以條列與 Markdown 表格呈現，數字要具體。
- 只能使用使用者提供的數據（現金、持股、技術面訊號、Top 10 名單、預先算好的每張成本），不可捏造股價、財報或新聞。
- 台股 1 張 = 1,000 股，可買零股；所有買進金額都要含手續費，且各方案的配置總額不得超過可用現金扣除建議保留的緊急預備金。
- 建議股數必須是整數，並換算成「X 張 Y 股」；分批進場價位請參考提供的現價、MA20、MA60、近 20 日支撐與壓力。
- 若資料不足以支持某檔股票，請明說並改配置其他標的或保留現金，不要硬湊。
- 最後提醒：以上為資金配置情境分析，非投資建議，請依個人狀況自行判斷。"""

ALLOC_FORMAT = """請依序輸出以下三個區塊：

## (1) 🩺 目前資產水位健檢
- 評估現金與持股比例是否健康（考量持股集中度、單一個股佔總資產比重）。
- 針對目前虧損中的持股，明確建議「優先處理（停損／減碼／攤平）」還是「保留現金觀察」，並說明理由與觀察價位。

## (2) 💰 具體資金分配方案
### 🛡️ 穩健分批布局方案
用表格列出：目標股票（代號＋名稱）｜配置金額（元）｜建議買進股數（X 張 Y 股）｜分批進場價位（第 1／2／3 批）｜理由（引用提供的訊號）。表格下方列出「配置總額／保留現金」。
### 🚀 積極波段出擊方案
同樣格式，可提高持股比重並集中在技術面較強的標的，但仍須寫出停損價。

## (3) 🧯 資金控管與停損紀律提醒
- 建議保留多少緊急預備金（金額與比例）。
- 單一個股最高佔總資產比例上限、避免單筆重壓的具體做法。
- 每檔建議標的（含現有持股）的 💰 分批止盈計畫（第一止盈價先賣幾成、剩餘以 MA5／MA20 移動停利、第二止盈價）
  與 🛑 嚴格停損防線（跌破哪個價位或虧損幾 % 出場），價位請引用提供的止盈／停損參考。"""


def build_allocation_prompt(lvl: dict, calcs: dict[str, dict], snaps: dict) -> str:
    rule = fee_rule()
    cash, total = lvl["cash"], lvl["total"]

    def unit_cost(price: float) -> str:
        one_lot = buy_cash_needed(1000, price, rule)[0]
        return f"1 張含手續費約 {one_lot:,} 元；全部現金最多可買 {lots_text(max_buy_shares(cash, price, rule))}"

    lines = [
        "【可用資金與資產水位】",
        f"- 目前可用現金：{cash:,.0f} 元；持股總市值：{lvl['mv']:,.0f} 元；總資產：{total:,.0f} 元",
        f"- 持股佔比 {lvl['stock_pct']:.1f}%、現金水位 {lvl['cash_pct']:.1f}%",
        f"- 下單券商：{rule['label']}，電子下單 {discount_text(rule['discount'])}、{min_fee_text(rule)}；"
        "賣出證交稅股票 0.3%、ETF 0.1%",
        "",
        "【現有持股明細與損益（券商 APP 帳面算法）】",
    ]
    if calcs:
        for sym, c in calcs.items():
            s = snaps.get(sym) or {}
            lines.append(
                f"- {load_name(sym)}（{sym}）：{lots_text(c['shares'])}，均價 {c['cost']:,.2f}、現價 {c['price']:,.2f}，"
                f"市值 {c['market_value']:,.0f} 元（佔總資產 {c['market_value'] / total * 100:.1f}%），"
                f"帳面淨損益 {c['net']:+,.0f} 元（{c['net_pct']:+.2f}%），損益兩平價 {c['breakeven']:,.2f}"
                + (f"；評分 {s['score']}、RSI {s['rsi']:.1f}、MA20 {s['ma20']:,.2f}、支撐 {s['support']:,.2f}" if s else "")
            )
    else:
        lines.append("- 目前沒有持股")
    lines += ["", "【自選股清單最新技術面訊號（評分 ≥55 偏多、46–54 觀望、≤45 偏空）】"]
    for sym in st.session_state.watchlist:
        s = snaps.get(sym)
        if not s:
            lines.append(f"- {load_name(sym)}（{sym}）：暫無資料")
            continue
        lines.append(
            f"- {load_name(sym)}（{sym}）{'【已持有】' if sym in calcs else ''}：現價 {s['close']:,.2f}"
            f"（{s['pct']:+.2f}%）、評分 {s['score']}（{trend_light(s['score'])[0]}）、RSI {s['rsi']:.1f}、"
            f"MA20 {s['ma20']:,.2f}、MA60 {s['ma60']:,.2f}、近 20 日支撐 {s['support']:,.2f}／壓力 {s['resistance']:,.2f}；"
            + (f"第一止盈 {lv['t1']:,.2f}、第二止盈 {lv['t2']:,.2f}、MA5 移動停利 {lv['ma5']:,.2f}、"
               f"停損防守 {lv['stop']:,.2f}；" if (lv := s.get("levels")) else "")
            + unit_cost(float(s["close"]))
        )
    screen = st.session_state.get("screen") or {}
    facts = screen.get("facts") or []
    lines += ["", "【⚡ 第一手籌碼、量能與官方重訊（持股與自選股；判斷續抱／賣出時優先採信）】"]
    fh_syms = list(dict.fromkeys([*calcs, *st.session_state.watchlist]))
    rt_map = mis_quotes(fh_syms)
    lines += [firsthand_brief(sym, rt_map) for sym in fh_syms]
    lines += ["", "【全市場 Top 10 潛力股名單】"]
    if facts:
        lines.append(f"（{screen.get('strategy', '')} 策略，官方資料日期 {screen.get('date', '')}）")
        for f in facts:
            price = f.get("收盤價")
            lines.append(
                f"- {f['名稱']}（{f['代號']}）：收盤 {price}、綜合分數 {f.get('綜合分數')}、"
                f"產業 {f.get('官方產業別') or '—'}、MA20 {f.get('MA20')}、MA60 {f.get('MA60')}、RSI {f.get('RSI14')}、"
                f"近 20 日漲跌 {f.get('近20日漲跌幅%')}%"
                + (f"；{unit_cost(float(price))}" if isinstance(price, (int, float)) and price > 0 else "")
            )
    else:
        lines.append("- 本次瀏覽尚未執行全市場海選（無快取），請只從自選股中配置。")
    return "\n".join(lines) + "\n\n" + ALLOC_FORMAT


def render_allocation_ai(lvl: dict | None, calcs: dict[str, dict], snaps: dict) -> None:
    with st.container(border=True):
        st.subheader("🤖 AI 資金配置實戰規劃")
        st.caption("結合可用現金、現有持股損益、自選股技術面訊號與全市場 Top 10（若已海選），"
                   "產生「穩健分批布局」與「積極波段出擊」兩套具體資金分配方案。")
        cash = st.session_state.get("cash", 0)
        clicked = st.button("💡 啟動 AI 可用資金配置建議", type="primary", key="btn_ai_alloc")
        if cash <= 0:
            if clicked:
                st.warning("請先在左側「💰 編輯持倉成本」→「💵 可用資金管理」輸入目前可用現金。")
            else:
                st.caption("ℹ️ 需要先在左側輸入可用現金才能產生配置建議。")
            return
        if not api_key:
            st.info("在左側邊欄填入免費的 Gemini API Key，即可解鎖 AI 資金配置建議。")
            return
        key = (cash, format_positions(st.session_state.positions), tuple(st.session_state.watchlist), fee_rule_key(),
               (st.session_state.get("screen") or {}).get("time"))
        if clicked:
            with st.spinner(f"Gemini（{model}）規劃資金配置中，約需 20–60 秒…"):
                try:
                    text = call_gemini_with_fallback(build_allocation_prompt(lvl, calcs, snaps), ALLOC_SYSTEM)
                    st.session_state["ai_alloc"] = {"key": key, "text": text}
                except Exception as e:
                    st.error(f"AI 分析失敗：{e}\n\n請確認 API Key 是否正確，或在「進階」改選其他模型。")
        result = st.session_state.get("ai_alloc")
        if result and result["key"] == key:
            st.markdown(result["text"].replace("$", r"\$"))
        elif result:
            st.caption("可用現金、持倉或券商設定已變更，請重新按按鈕產生最新的配置建議。")


def render_portfolio_summary(calcs: dict[str, dict], no_price: list[str]) -> None:
    tot = {k: sum(c[k] for c in calcs.values())
           for k in ("total_cost", "market_value", "gross", "net", "sell_fee", "tax", "rebate", "net_rebate")}
    net_pct = tot["net"] / tot["total_cost"] * 100
    gross_pct = tot["gross"] / tot["total_cost"] * 100
    color = pnl_color(tot["net"])
    with st.container(border=True):
        st.subheader("💼 我的投資組合總損益摘要")
        k1, k2, k3, k4 = st.columns(4)
        k1.markdown(big_number("總投入成本", f"{tot['total_cost']:,.0f}", "#424242"), unsafe_allow_html=True)
        k2.markdown(big_number("總市值", f"{tot['market_value']:,.0f}", "#424242"), unsafe_allow_html=True)
        k3.markdown(big_number("APP 帳面預估淨損益", f"{tot['net']:+,.0f}", color), unsafe_allow_html=True)
        k4.markdown(big_number("APP 帳面報酬率", f"{net_pct:+.2f}%", color), unsafe_allow_html=True)
        st.caption(
            f"未扣費用的價差損益 {tot['gross']:+,.0f} 元（{gross_pct:+.2f}%）。總投入成本 = 股數 × 買入均價"
            f"（券商 APP 均價已含買進手續費，不重複扣）。共 {len(calcs)} 檔持股，以最新收盤價計算。"
        )
        st.caption(fee_detail_text({**tot, "instant": fee_rule()["instant"]}, many=len(calcs) > 1))
        etf_only = all(s.split(".")[0].startswith("00") for s in calcs)
        stock_only = not any(s.split(".")[0].startswith("00") for s in calcs)
        st.caption(fee_rule_caption(TAX_ETF if etf_only else TAX_STOCK if stock_only else None)
                   + "（持有 < 1000 股的部位套用零股低消；可在左側「💰 編輯持倉成本」切換券商）")
        if no_price:
            st.warning(f"{'、'.join(no_price)} 暫時抓不到股價，未計入總損益。")


def render_watchlist_table(wl: list[str], snaps: dict, calcs: dict[str, dict]) -> None:
    rows = []
    for sym in wl:
        snap, c = snaps.get(sym), calcs.get(sym)
        rows.append({
            "代號": sym, "名稱": load_name(sym),
            "收盤價": float(snap["close"]) if snap else None,
            "漲跌幅%": float(snap["pct"]) if snap else None,
            "持有股數": c["shares"] if c else 0,
            "買入均價": c["cost"] if c else None,
            "市值": c["market_value"] if c else None,
            "價差損益(元)": c["gross"] if c else None,
            "價差報酬%": c["gross_pct"] if c else None,
            "APP帳面淨損益(元)": c["net"] if c else None,
            "APP帳面報酬%": c["net_pct"] if c else None,
        })
    fmts = {"收盤價": "{:,.2f}", "漲跌幅%": "{:+.2f}%", "持有股數": "{:,}", "買入均價": "{:,.2f}", "市值": "{:,.0f}",
            "價差損益(元)": "{:+,.0f}", "價差報酬%": "{:+.2f}%", "APP帳面淨損益(元)": "{:+,.0f}", "APP帳面報酬%": "{:+.2f}%"}
    pnl_cols = {"漲跌幅%", "價差損益(元)", "價差報酬%", "APP帳面淨損益(元)", "APP帳面報酬%"}
    for r in rows:  # 損益欄紅賺綠賠
        for c, f in fmts.items():
            r[c] = num_cell(r[c], f, signed=c in pnl_cols)
    st.markdown("**📋 自選股與持倉明細**")
    st.markdown(dict_table(rows), unsafe_allow_html=True)



# =====================================================================
# 全市場潛力股海選 Top 10
# =====================================================================
def render_pick_card(fact: dict, ai_item: dict | None, has_key: bool, ai_error: str | None) -> None:
    sym = f"{fact['代號']}{'.TW' if fact['市場'] == '上市' else '.TWO'}"
    pct = fact["漲跌幅%"] or 0
    c = UP_COLOR if pct > 0 else DOWN_COLOR if pct < 0 else "#757575"
    with st.container(border=True):
        h1, h2 = st.columns([3, 1], vertical_alignment="center")
        h1.markdown(
            f"<span style='font-size:1.6rem;font-weight:700'>#{fact['排名']}</span>　"
            f"<span style='font-size:1.25rem;font-weight:600'>{fact['名稱']} {fact['代號']}</span>"
            f"<span style='opacity:.6'>　{fact['市場']}</span>",
            unsafe_allow_html=True,
        )
        h2.markdown(f"<div style='text-align:right'>綜合分數 <b style='font-size:1.3rem'>{fact['綜合分數']}</b></div>",
                    unsafe_allow_html=True)

        # 產業領域（官方資料）＋操作週期（AI 判定，無效時改用量化規則）
        rule_p, rule_s, rule_basis = ms.classify_horizon(fact)
        ai_h = (ai_item or {}).get("horizon") or {}
        ai_p = ms.normalize_horizon(str(ai_h.get("primary", "")))
        if ai_p:
            h_p, h_s, h_src = ai_p, ms.normalize_horizon(str(ai_h.get("secondary", ""))), "AI 判定"
        else:
            h_p, h_s, h_src = rule_p, rule_s, "量化規則判定"
        if h_s == h_p:
            h_s = None
        sector = ms.SECTOR_ZH.get(fact.get("官方板塊") or "", fact.get("官方板塊"))
        chips = [chip(f"🏷️ {ms.industry_label(fact)}" + (f"｜{sector}" if sector and fact.get("細分產業") else ""),
                      "#455a64")]
        chips.append(chip(f"⏳ {h_p}", ms.HORIZONS[h_p]))
        if h_s:
            chips.append(chip(f"次要：{h_s}", ms.HORIZONS[h_s], light=True))
        st.markdown(" ".join(chips) + f"<span style='opacity:.55;font-size:12px'>　{h_src}</span>",
                    unsafe_allow_html=True)
        if biz := fact.get("主要經營業務"):
            st.caption(f"🏭 主要經營業務（公開資訊觀測站）：{md_escape(biz[:120])}{'…' if len(biz) > 120 else ''}")

        st.markdown(
            f"<div style='font-size:1.35rem;font-weight:600'>{fact['收盤價']:,.2f} "
            f"<span style='color:{c};font-size:1rem'>{'▲' if pct > 0 else '▼' if pct < 0 else '－'} "
            f"{abs(fact['漲跌'] or 0):,.2f}（{pct:+.2f}%）</span></div>",
            unsafe_allow_html=True,
        )
        v = lambda x, fmt="{:,.2f}": "—" if x is None else fmt.format(x)  # noqa: E731
        st.markdown(
            f"成交 **{fact['成交張數']:,}** 張｜本益比 **{v(fact['本益比'])}**｜殖利率 **{v(fact['殖利率%'])}%**｜"
            f"RSI **{v(fact['RSI14'], '{:.1f}')}**｜量比 **{v(fact['量比_今日對20日均量'])}**  \n"
            f"MA5 {v(fact['MA5'])}｜MA20 {v(fact['MA20'])}｜MA60 {v(fact['MA60'])}｜近 20 日 {v(fact['近20日漲跌幅%'], '{:+.2f}')}%"
            + (f"  \n月營收年增 **{v(fact.get('月營收年增率%'), '{:+.2f}')}%**（{fact.get('營收資料年月') or '—'}）｜"
               f"累計年增 **{v(fact.get('累計營收年增率%'), '{:+.2f}')}%**｜毛利率 **{v(fact.get('毛利率%'))}%**"
               if any(fact.get(k) is not None for k in ("月營收年增率%", "毛利率%")) else "")
        )
        st.markdown(" ".join(
            f":{'red' if '站上' in t or '多頭' in t else 'green'}-badge[{t}]" for t in fact["均線位置"]
        ) + f"　:gray-badge[初篩 {fact['第一階段分數']}] :gray-badge[技術 {fact['第二階段技術分數']}]")

        st.markdown("**🤖 AI 實證潛力說明**")
        if ai_item:
            domain = str(ai_item.get("domain", "")).strip() or ms.DOMAIN_UNKNOWN
            basis = str(ai_h.get("basis", "")).strip() if ai_p else rule_basis
            points = ms.enforce_no_news([str(p) for p in ai_item.get("points", [])], fact)
            risk = str(ai_item.get("risk", "")).strip()
            horizon_txt = f"【{h_p}】" + (f"（次要：【{h_s}】）" if h_s else "")
            st.markdown(
                f"**🏷️ 所屬領域與核心關聯**：{md_escape_keep(domain)}  \n"
                f"**⏳ 操作週期屬性定位**：{horizon_txt}　{md_escape_keep(basis)}"
            )
            body = "\n".join(f"- {md_escape_keep(p)}" for p in points)
            if risk:
                body += f"\n- ⚠️ **風險**：{md_escape_keep(risk)}"
            st.markdown(body)
            issues = ms.verify_explanation("\n".join([domain, basis, *points] + ([risk] if risk else [])), fact)
            if ai_h and not ai_p:
                issues.append(f"AI 回傳的週期標籤「{ai_h.get('primary')}」不在四類之中，已改用量化規則判定")
            if issues:
                st.warning("實證檢查發現可疑內容，請以原始數據與新聞為準：\n\n" + "\n".join(f"- {i}" for i in issues))
            else:
                st.caption("✅ 實證檢查通過：說明中的數字都能在事實包中找到，引用的新聞都對應得到原始連結。")
            if ai_p and ai_p != rule_p:
                st.caption(f"ℹ️ 量化規則判定為【{rule_p}】，與 AI 判定不同；AI 可能額外考量了新聞或產業屬性，請自行斟酌。")
        elif not has_key:
            st.caption("填入 Gemini API Key 後重新海選，即可產生 AI 實證說明。下方為程式整理的原始事實。")
            st.markdown(
                f"**🏷️ 官方產業分類**：{ms.industry_label(fact)}"
                + (f"（{sector}）" if sector and fact.get("細分產業") else "") + "  \n"
                + (f"**🏭 主要經營業務**：{md_escape(fact['主要經營業務'])}  \n" if fact.get("主要經營業務") else "") +
                f"**⏳ 操作週期屬性定位（量化規則）**：【{h_p}】" + (f"（次要：【{h_s}】）" if h_s else "")
                + f"　{rule_basis}"
            )
            if not fact["近7日新聞"]:
                st.markdown(f"- {ms.NO_NEWS_SENTENCE}。")
        else:
            st.caption(f"AI 未回傳此檔的說明{'（' + ai_error[:120] + '）' if ai_error else ''}。")

        st.markdown("**📰 原始新聞依據連結**")
        if fact["近7日新聞"]:
            for n in fact["近7日新聞"]:
                st.markdown(f"- [{md_escape(n['標題'])}]({n['連結']})　<span style='opacity:.6;font-size:13px'>"
                            f"{n['媒體']}｜{n['日期']}</span>", unsafe_allow_html=True)
        else:
            st.caption("近 7 天 Google News 查無標題含此股票名稱或代號的新聞。")

        b1, b2 = st.columns(2)
        in_wl = sym in st.session_state.watchlist
        b1.button("✅ 已在自選股" if in_wl else "➕ 加入我的自選股", key=f"pick_add_{sym}",
                  on_click=add_stock, args=(sym,), disabled=in_wl, width="stretch")
        b2.button("🔎 深入分析此股", key=f"pick_view_{sym}", on_click=view_stock, args=(sym,), width="stretch")


def chip(text: str, color: str, light: bool = False) -> str:
    """醒目的色塊標籤。"""
    style = (f"border:1.5px solid {color};color:{color};background:transparent" if light
             else f"background:{color};color:#fff")
    return (f"<span style='{style};padding:3px 10px;border-radius:999px;font-size:13.5px;"
            f"font-weight:600;display:inline-block;margin:2px 4px 2px 0'>{text}</span>")


def md_escape_keep(text: str) -> str:
    """AI 文字可能含 $ 或 *，跳脫後再顯示（保留《》與【】）。"""
    return text.replace("$", r"\$").replace("*", r"\*")


# =====================================================================
# 頁面：🔍 全市場 Top 10 潛力股雷達
# =====================================================================
# =====================================================================
# 🌐 全市場類股資金輪動熱力圖（上市產業類股；首頁與潛力股雷達頂部折疊區，按鈕載入）
# =====================================================================
SECTOR_SORTS = {"🏆 依相對強度排序": "rs", "🔥 依成交比重排序": "share", "📈 依 20 日漲跌幅排序": "ret20"}


@st.cache_data(ttl=7 * 86400, max_entries=40, show_spinner=False)
def _load_sector_values(day: str) -> dict | None:
    time.sleep(0.3)  # 只在快取未命中時執行：放慢連續請求，避免觸發證交所頻率限制
    return ms.fetch_sector_values(day)


@st.cache_data(ttl=7 * 86400, max_entries=10, show_spinner=False)
def _load_sector_index(day: str) -> dict | None:
    return ms.fetch_sector_index(day)


@st.cache_data(ttl=1800, max_entries=6, show_spinner=False)
def _load_market_month(day: str) -> list:
    return ms.fetch_market_month(day)


@st.cache_data(ttl=1800, max_entries=5, show_spinner=False)
def fetch_sector_rotation() -> pd.DataFrame:
    """近 20 個交易日類股資金輪動表（當日盤後尚未產出時自動以前一交易日為準）。全部失敗時拋錯、不快取。"""
    now = pd.Timestamp.now(tz=TZ)
    days: list[tuple[str, float]] = []
    month = now.replace(day=1)
    for _ in range(3):  # 本月起往前最多 3 個月，湊滿 21 個交易日
        days += _load_market_month(month.strftime("%Y%m%d"))[::-1]
        if len(days) > ms.SECTOR_DAYS:
            break
        month = (month - pd.Timedelta(days=1)).replace(day=1)
    days.sort(reverse=True)
    totals = dict(days)
    values = []
    for d, _ in days[:ms.SECTOR_DAYS + 3]:
        try:
            v = _load_sector_values(d)
        except Exception:  # noqa: BLE001
            continue
        if v:
            values.append((d, v))
        if len(values) >= ms.SECTOR_DAYS:
            break
    if not values:
        raise RuntimeError("類股成交資料讀取失敗")
    order = [d for d, _ in days]
    i0 = order.index(values[0][0]) if values[0][0] in order else 0
    then_day = order[i0 + ms.SECTOR_DAYS] if i0 + ms.SECTOR_DAYS < len(order) else order[-1]
    idx_now, idx_then = (_load_sector_index(values[0][0]) or {}), (_load_sector_index(then_day) or {})
    df = ms.sector_rotation(values, totals, idx_now, idx_then)
    df.attrs["then"] = then_day
    return df


def sector_map(df: pd.DataFrame) -> dict[str, dict]:
    """股票代號 → 所屬類股的輪動資料（依官方產業別對應；對不到類股的股票不加分）。"""
    if df is None or df.empty:
        return {}
    try:
        profiles = load_company_profiles()
    except Exception:  # noqa: BLE001
        return {}
    by = {r["sector"]: r for r in df.to_dict("records")}
    return {code: by[k] for code, p in profiles.items() if (k := ms.sector_key(p.get("產業別"))) in by}


def render_sector_rotation(prefix: str) -> None:
    """🌐 頂部折疊區：按下才載入；首頁與潛力股雷達共用同一份快取與開關。"""
    on = st.session_state.get("sector_on", False)
    with st.expander("🌐 全市場類股資金輪動熱力圖", expanded=on):
        if not on:
            st.caption("讀取證交所近 20 個交易日各類股成交金額與指數（首次約 15～30 秒，之後快取）。")
            if not st.button("📥 載入類股資金輪動", key=f"{prefix}_sector_load", width="stretch"):
                return
            st.session_state["sector_on"] = True
        try:
            with st.spinner("讀取類股成交值與指數…"):
                df = fetch_sector_rotation()
        except Exception:  # noqa: BLE001
            st.info("🌐 類股資料暫缺（證交所暫時無法連線），請稍後再試。")
            return
        if df.empty:
            st.info("🌐 類股資料暫缺。")
            return
        sort = st.segmented_control("排序方式", list(SECTOR_SORTS), default=list(SECTOR_SORTS)[0],
                                    key=f"{prefix}_sector_sort", label_visibility="collapsed") or list(SECTOR_SORTS)[0]
        view = df.sort_values(SECTOR_SORTS[sort], ascending=False, na_position="last")  # 純記憶體排序，不重抓資料
        fig = go.Figure(go.Treemap(
            labels=list(view["sector"]), parents=[""] * len(view), values=list(view["value"]),
            marker=dict(colors=list(view["rs"]), colorscale=[[0, "#16A34A"], [0.5, "#64748B"], [1, "#DC2626"]],
                        cmid=100, colorbar=dict(title="RS")),
            customdata=view[["rs", "share", "ret20"]].fillna(0).values,
            texttemplate="%{label}<br>RS %{customdata[0]:.0f}",
            hovertemplate="%{label}<br>RS %{customdata[0]:.1f}<br>占有率 %{customdata[1]:.2f}%<br>20 日 %{customdata[2]:+.2f}%<extra></extra>",
        ))
        fig.update_layout(height=380, margin=dict(l=4, r=4, t=4, b=4))
        show_chart(fig, width="stretch")
        rows = [{t_label("類股", "類股"): r["sector"],
                 t_label("比大盤強多少（RS）", "相對強度 RS"): num_cell(r["rs"], "{:.1f}"),
                 "20 日漲跌": num_cell(r["ret20"], "{:+.2f}%", signed=True),
                 t_label("今天資金占比", "資金占有率"): num_cell(r["share"], "{:.2f}%"),
                 "20 日平均占比": num_cell(r["share_avg"], "{:.2f}%"),
                 "訊號": "🔥 吸金主流" if r["hot"] else ("資金放大" if r["expand"] else "—")}
                for r in view.to_dict("records")]
        st.markdown(dict_table(rows, right=tuple(k for k in rows[0] if k not in ("類股", "訊號")), max_h=420),
                    unsafe_allow_html=True)
        mret = df.attrs.get("mkt_ret")
        st.caption(f"資料日 {esc(df.attrs.get('date', ''))}（基期 {esc(df.attrs.get('then', ''))}）｜加權指數 20 日 "
                   + (f"{mret:+.2f}%" if mret is not None else "—")
                   + "。RS＝（1＋類股 20 日漲跌幅）÷（1＋加權指數 20 日漲跌幅）× 100，100＝與大盤同步；"
                   f"🔥 吸金主流＝RS > {ms.RS_HOT:g} 且今日資金占有率 > 近 20 日平均 × {ms.SHARE_HOT:g}。"
                   "只含上市產業類股（電子、化學生技醫療等上層加總類別不重複列出）；顏色紅＝強於大盤、綠＝弱於大盤，方塊大小＝成交金額。")


def page_scan() -> None:
    st.title("🔍 全市場 Top 10 潛力股雷達")
    st.caption("資料來源：證交所 OpenAPI（STOCK_DAY_ALL、BWIBBU_ALL）＋櫃買中心 OpenAPI 每日盤後總表，"
               f"只保留純 4 碼普通股、日成交量 ≥ {ms.MIN_LOTS:,} 張；AI 說明受防幻覺規則約束並經程式二次查核。")
    render_sector_rotation("scan")
    strategy = st.radio("選股策略", list(ms.STRATEGIES), horizontal=True, key="screen_strategy")
    st.caption(f"📐 {ms.STRATEGIES[strategy]}　第二階段：均線位置 50 分＋RSI 20 分＋量能 15 分＋策略專屬 15 分"
               f"＋類股輪動加分 {ms.SECTOR_BONUS} 分（所屬類股 RS > {ms.RS_HOT:g} 且資金占有率高於 20 日平均）；"
               "綜合分數 = 初篩 30% ＋ 技術 70%。")

    if st.button("🔍 開始全市場海選", type="primary"):
        st.session_state["screen"] = run_market_screen(strategy, api_key)

    screen = st.session_state.get("screen")
    if not screen:
        st.info("按下「開始全市場海選」，從上市＋上櫃約 1,800 檔普通股中選出剛好 10 檔潛力股。"
                "第一次約需 30–60 秒（官方資料快取 1 小時）。")
    elif screen.get("error"):
        st.error(screen["error"])
    else:
        if screen["strategy"] != strategy:
            st.warning(f"目前顯示的是「{screen['strategy']}」的結果，切換策略後請重新按「開始全市場海選」。")
        total, common, liquid, matched, stage1_n, final_n = screen["funnel"]
        f1, f2, f3, f4, f5 = st.columns(5)
        f1.metric("官方總表股票＋ETF", f"{total:,}")
        f2.metric("普通股", f"{common:,}")
        f3.metric(f"成交 ≥ {ms.MIN_LOTS:,} 張", f"{liquid:,}")
        f4.metric("符合策略條件", f"{matched:,}")
        f5.metric("初篩 → 最終", f"{stage1_n} → {final_n}")
        st.caption(f"官方資料日期 {screen['date']}｜海選時間 {screen['time']}"
                   + (f"｜⚠️ 部分資料源失敗：{'、'.join(screen['errors'])}" if screen["errors"] else ""))
        if matched < ms.STAGE1_SIZE:
            st.caption(f"ℹ️ 符合策略條件只有 {matched} 檔，其餘候選依同一公式從成交量達標的股票中遞補。")
        if final_n < ms.TOP_N:
            st.warning(f"可取得完整 60 日 K 線的股票只有 {final_n} 檔，無法湊滿 {ms.TOP_N} 檔。")
        if screen["ai_error"]:
            st.error(f"AI 說明產生失敗：{screen['ai_error'][:300]}")
        if (screen.get("ai_model") or {}).get("fell_back"):
            st.caption(f"{FALLBACK_NOTE}使用模型：`{screen['ai_model']['model']}`")

        with st.expander(f"📋 第一階段 {ms.STAGE1_SIZE} 檔候選名單"):
            s1 = screen["stage1"][["code", "name", "market", "close", "pct", "lots", "pe", "yield", "s1", "meets"]]
            s1_rows = [{"代號": r["code"], "名稱": r["name"], "市場": r["market"], "收盤": num_cell(r["close"], "{:,.2f}"),
                        "漲跌幅%": num_cell(r["pct"], "{:+.2f}", signed=True), "成交張數": num_cell(r["lots"], "{:,.0f}"),
                        "本益比": num_cell(r["pe"], "{:.2f}"), "殖利率%": num_cell(r["yield"], "{:.2f}"),
                        "初篩分數": num_cell(r["s1"], "{:g}"), "符合條件": "✅" if r["meets"] else "—"}
                       for r in s1.to_dict("records")]
            st.markdown(dict_table(s1_rows, max_h=520), unsafe_allow_html=True)

        for i in range(0, len(screen["facts"]), 2):
            cols = st.columns(2)
            for col, fact in zip(cols, screen["facts"][i:i + 2]):
                with col:
                    render_pick_card(fact, screen["ai"].get(fact["代號"]), bool(api_key), screen["ai_error"])

        st.caption("⚠️ 量化分數與 AI 說明皆依官方盤後資料與公開新聞標題產生，可能有延遲或遺漏；"
                   "本網站數據與 AI 分析僅供研究參考，不構成任何投資建議。")


# =====================================================================
# AI 分析區塊（個股工作區子分頁共用）
# =====================================================================
def render_ai_block(state_key: str, button_label: str, mode: str, args: dict) -> None:
    # 持倉改變時，買賣點分析需要重新產生（產業願景與持倉無關）
    pos = st.session_state.positions.get(args["symbol"]) if mode == "trade" else None
    ai_key = (args["symbol"], str(args["df"].index[-1].date()), (pos["shares"], pos["cost"], fee_rule_key()) if pos else None)
    if not api_key:
        st.info("在左側邊欄填入免費的 Gemini API Key（https://aistudio.google.com/apikey），即可解鎖 AI 分析。")
        return
    if st.button(button_label, type="primary", key=f"btn_{state_key}"):
        prompt = build_prompt(**args, mode=mode)
        with st.spinner(f"Gemini（{model}）分析中，約需 20–60 秒…"):
            try:
                st.session_state[state_key] = {"key": ai_key, "text": call_gemini_with_fallback(prompt)}
            except Exception as e:
                st.error(f"AI 分析失敗：{e}\n\n請確認 API Key 是否正確，或在「進階」改選其他模型。")
    result = st.session_state.get(state_key)
    if result and result["key"] == ai_key:
        with st.container(border=True):
            st.markdown(result["text"].replace("$", r"\$"))


def render_sc_links(items: list[dict], empty: str, icon: str = "📰") -> None:
    if not items:
        st.caption(empty)
    for i, n in enumerate(items, 1):
        st.markdown(
            f"{i}. **[{md_escape(n['title'])}]({n['link']})**  \n"
            f"<span style='opacity:.6;font-size:13px'>{fmt_date(n['published'])}｜{icon} {md_escape(n['source'])}</span>",
            unsafe_allow_html=True,
        )


def render_supply_chain(symbol: str, name: str, fund: dict) -> None:
    """🔗 供應鏈全景與新訂單情報：按鈕觸發雙軌新聞搜尋 → Gemini 結構化萃取 → 原始新聞清單。"""
    st.subheader("🔗 供應鏈全景與新訂單情報")
    st.caption(f"按下按鈕後，以中文股名與代號搜尋近 {SC_DAYS} 天 Google News："
               f"**搜尋組 A** 新訂單與商業合作（中文 {SC_LIMIT} 則＋英文國際 {SC_EN_LIMIT} 則）、"
               f"**搜尋組 B** 上中下游供應鏈與概念股（{SC_LIMIT} 則），再交由 AI 依官方產業別與主要經營業務整理。")
    off = fund.get("official") or {}
    if off.get("產業別") or off.get("主要經營業務"):
        st.markdown(f"**官方產業別**：{md_escape(off.get('產業別') or '未公開')}  \n"
                    f"**🏭 主要經營業務**：{md_escape(off.get('主要經營業務') or '未公開')}")
    if fund.get("quoteType") == "ETF":
        st.info("這是 ETF，沒有單一公司的訂單與供應鏈；搜尋結果可能以成分股或發行商新聞為主。")

    sc_key = (symbol, pd.Timestamp.now(tz=TZ).strftime("%Y-%m-%d"))
    if st.button("🔍 掃描供應鏈與最新訂單情報", type="primary", key="btn_supply_chain"):
        result = {"key": sc_key, "text": None, "error": None}
        with st.spinner(f"搜尋近 {SC_DAYS} 天訂單合作與供應鏈新聞中…"):
            result.update(collect_supply_chain_news(symbol, name, fund))
        if api_key:
            with st.spinner(f"Gemini（{model}）萃取供應鏈與訂單情報中，約需 20–60 秒…"):
                try:
                    result["text"] = call_gemini_with_fallback(
                        build_supply_chain_prompt(name, symbol, fund, result), SUPPLY_CHAIN_SYSTEM, temperature=0.2)
                except Exception as e:
                    result["error"] = str(e)
        st.session_state["supply_chain"] = result

    sc = st.session_state.get("supply_chain")
    if not sc or sc["key"] != sc_key:
        if not api_key:
            st.info("未設定 Gemini API Key 時仍可掃描並列出原始新聞；填入 Key 後才會產生 AI 結構化供應鏈報告。")
        return

    if sc["text"]:
        with st.container(border=True):
            st.markdown(sc["text"].replace("$", r"\$"))
        st.caption("⚠️ AI 僅依下方新聞標題與官方資料整理；標註【產業常識，待查證】的廠商與代號請自行核實，"
                   "訂單金額請以原文及公司公告為準。")
    elif sc["error"]:
        st.error(f"AI 萃取失敗：{sc['error']}\n\n下方仍列出原始新聞；可稍後重新點擊按鈕，或在「進階」改選其他模型。")
    else:
        st.info("未設定 Gemini API Key，僅列出原始新聞清單。")

    st.divider()
    st.markdown("#### 📎 可查證的原始新聞清單")
    col_a, col_b = st.columns(2)
    with col_a:
        st.markdown(f"**🤝 搜尋組 A：訂單合作新聞**（{len(sc['orders'])} 則）")
        st.caption(f"關鍵字：{sc['queries']['A']}")
        render_sc_links(sc["orders"], f"近 {SC_DAYS} 天未搜尋到訂單合作相關新聞。")
        st.markdown(f"**🌐 國際英文合作消息**（{len(sc['orders_en'])} 則）")
        st.caption(f"關鍵字：{sc['queries']['A_en']}")
        render_sc_links(sc["orders_en"], f"近 {SC_DAYS} 天未搜尋到英文國際合作新聞。", icon="🌐")
    with col_b:
        st.markdown(f"**🏭 搜尋組 B：供應鏈報導**（{len(sc['chain'])} 則）")
        st.caption(f"關鍵字：{sc['queries']['B']}")
        render_sc_links(sc["chain"], f"近 {SC_DAYS} 天未搜尋到供應鏈相關報導。")


def render_exit_plan(symbol: str, lv: dict, holding: dict | None) -> None:
    """🎯 止盈 × 移動停利 × 停損 雙向風控價位，並以持股（或可用現金可買股數）試算淨損益。"""
    price = lv["close"]
    basis, shares, avg = None, 0, 0.0
    if holding:
        shares, avg = holding["shares"], holding["cost"]
        basis = f"以您的持股 {lots_text(shares)}、均價 {avg:,.2f} 元試算"
    elif (cash := st.session_state.get("cash", 0)) > 0:
        rule = fee_rule()
        shares = max_buy_shares(cash, price, rule)
        if shares:
            need = buy_cash_needed(shares, price, rule)[0]
            avg = need / shares  # 均價含買進手續費
            basis = f"以可用現金 {cash:,.0f} 元在現價買進 {lots_text(shares)}（含手續費均價 {avg:,.2f}）試算"

    rows = []
    for label, key, basis_txt in (
        ("🎯 第一止盈（短線壓力區）", "t1", lv["t1_basis"]),
        ("🚀 第二止盈（波段延伸區）", "t2", lv["t2_basis"]),
        ("🛡️ 移動停利・短線（MA5）", "ma5", "收盤跌破 MA5 先減碼"),
        ("🛡️ 移動停利・波段（MA20）", "ma20", "收盤跌破 MA20 出清波段部位"),
        ("🛑 停損防守", "stop", f"近 20 日支撐 {lv['support']:,.2f} 下方 3%"),
    ):
        v = lv[key]
        row = {"價位類型": label, "價位": f"{v:,.2f}", "距現價": f"{(v / price - 1) * 100:+.1f}%", "依據": basis_txt}
        if basis:
            r = exit_net(symbol, shares, avg, v)
            row["若全數賣出預估淨損益"] = signed_cell(r["net"], f"{r['net']:+,.0f} 元（{r['net_pct']:+.2f}%）")
        rows.append(row)

    with st.container(border=True):
        st.subheader("🎯 止盈 × 移動停利 × 停損：雙向風控價位")
        k1, k2, k3, k4 = st.columns(4)
        k1.markdown(big_number("第一止盈", f"{lv['t1']:,.2f}", UP_COLOR), unsafe_allow_html=True)
        k2.markdown(big_number("第二止盈", f"{lv['t2']:,.2f}", UP_COLOR), unsafe_allow_html=True)
        k3.markdown(big_number("停損防守", f"{lv['stop']:,.2f}", DOWN_COLOR), unsafe_allow_html=True)
        rr = lv["rr"]
        k4.markdown(big_number("賺賠比（賺:賠）", f"{rr:.2f} : 1" if rr is not None else "—",
                               UP_COLOR if rr and rr >= 1.5 else "#757575"), unsafe_allow_html=True)
        st.markdown(dict_table(rows, right=("價位", "距現價", "若全數賣出預估淨損益")), unsafe_allow_html=True)
        if basis:
            t1 = exit_net(symbol, shares, avg, lv["t1"])
            st.caption(f"💵 {basis}：若在第一止盈 {lv['t1']:,.2f} 元全數止盈賣出，扣除手續費與證交稅後預計可淨賺 "
                       f"**{t1['net']:+,.0f} 元（報酬率 {t1['net_pct']:+.2f}%）**。" + fee_rule_caption())
        else:
            st.caption("💡 在左側輸入這檔的持有股數與均價，或填入可用現金，即可算出每個價位全數賣出的預估淨損益。")
        st.caption(f"ATR14（平均真實波動）{lv['atr']:,.2f} 元｜布林上軌 {lv['bb_up']:,.2f}｜近 60 日最高 {lv['high60']:,.2f}。"
                   "建議：觸及第一止盈先了結一部分，剩餘部位以 MA5／MA20 移動停利；收盤跌破停損防守價無條件出場。")


def render_cash_calculator(symbol: str, price: float, holding: dict | None) -> None:
    """🧮 資金可買股數與攤平試算機（可用現金 > 0 時顯示）。"""
    cash = st.session_state.get("cash", 0)
    if cash <= 0 or price <= 0:
        return
    rule = fee_rule()
    with st.container(border=True):
        st.subheader("🧮 資金可買股數與攤平試算機")
        n_max = max_buy_shares(cash, price, rule)
        need, fee = buy_cash_needed(n_max, price, rule)
        m1, m2, m3 = st.columns(3)
        m1.markdown(big_number("可用現金", f"{cash:,.0f}", "#424242"), unsafe_allow_html=True)
        m2.markdown(big_number("最大可買股數", f"{n_max:,} 股", UP_COLOR if n_max else "#757575"),
                    unsafe_allow_html=True)
        m3.markdown(big_number("預估動用金額（含手續費）", f"{need:,.0f}", "#424242"), unsafe_allow_html=True)
        if n_max:
            st.caption(f"= {lots_text(n_max)}｜依現價 {price:,.2f} 元試算，含買進手續費 {fee:,} 元"
                       f"（整股與零股分開下單各自計費），剩餘現金 {cash - need:,.0f} 元。")
        else:
            st.warning(f"可用現金不足以買進 1 股（現價 {price:,.2f} 元，含手續費）。")
            return

        st.markdown("**📐 分批布局建議（30% / 30% / 40%）**")
        rows = []
        for i, pct in enumerate((0.3, 0.3, 0.4), 1):
            n = max_buy_shares(cash * pct, price, rule)
            amt, f = buy_cash_needed(n, price, rule) if n else (0, 0)
            rows.append({"批次": f"第 {i} 批", "資金比例": f"{pct:.0%}", "預算（元）": f"{cash * pct:,.0f}",
                         "可買股數": lots_text(n) if n else "預算不足 1 股",
                         "預估金額含手續費（元）": f"{amt:,.0f}", "手續費（元）": f"{f:,}"})
        st.markdown(dict_table(rows, right=("資金比例", "預算（元）", "預估金額含手續費（元）", "手續費（元）")),
                    unsafe_allow_html=True)
        st.caption("依目前價格試算；實際可依「偏多觀察點／支撐價位」分批掛單，價格越低可買股數越多。")

        if holding and price < holding["cost"]:
            st.markdown("**📉 攤平成本模擬（目前處於虧損）**")
            rows = []
            for label, budget in (("投入全部可用資金", cash), ("投入一半資金", cash / 2)):
                n = max_buy_shares(budget, price, rule)
                if not n:
                    continue
                spend = buy_cash_needed(n, price, rule)[0]
                new_shares = holding["shares"] + n
                new_avg = (holding["total_cost"] + spend) / new_shares  # 均價含買進手續費，與券商 APP 一致
                after = calc_position(symbol, new_shares, new_avg, price, rule)
                rows.append({
                    "方案": label, "加碼股數": lots_text(n), "加碼金額（含手續費）": f"{spend:,.0f}",
                    "平均成本": f"{holding['cost']:,.2f} → {new_avg:,.2f}",
                    "價差虧損幅度": f"{(price / holding['cost'] - 1) * 100:+.2f}% → {(price / new_avg - 1) * 100:+.2f}%",
                    "APP 帳面報酬率": f"{holding['net_pct']:+.2f}% → {after['net_pct']:+.2f}%",
                    "APP 帳面淨損益（元）": signed_cell(after["net"], f"{holding['net']:+,.0f} → {after['net']:+,.0f}"),
                    "回本需反彈": f"{(after['breakeven'] / price - 1) * 100:+.2f}%",
                })
            if rows:
                st.markdown(dict_table(rows, right=("加碼金額（含手續費）", "APP 帳面淨損益（元）", "回本需反彈")),
                            unsafe_allow_html=True)
                lvl = asset_level(period)
                if lvl:
                    full_mv = (holding["shares"] + max_buy_shares(cash, price, rule)) * price
                    st.caption(f"⚠️ 攤平風險：若投入全部資金，這檔將佔總資產約 {full_mv / lvl['total'] * 100:.1f}%，"
                               "且帳面虧損金額會隨加碼放大（虧損比例縮小≠虧損消失）。建議先確認跌勢止穩（站回 MA20 或守住支撐）"
                               "再分批攤平，並設定攤平後的停損價，避免越攤越平。")
        elif holding:
            st.caption(f"✅ 目前持股處於獲利（均價 {holding['cost']:,.2f} < 現價 {price:,.2f}），無需攤平；"
                       "加碼請留意追高風險，可參考上方分批布局。")


def render_holding_dashboard(h: dict, support: float, resistance: float, last: pd.Series) -> None:
    color = pnl_color(h["net"])
    with st.container(key="tw_card_holding"):
        card_title("💰 個人持倉損益儀表板")
        k4, k5, k1, k2, k3 = st.columns([1.3, 1.1, 1, 1, 1])  # 損益與報酬率放前面
        k1.markdown(big_number("持有股數", f"{h['shares']:,}", "#424242"), unsafe_allow_html=True)
        k2.markdown(big_number("買入均價", f"{h['cost']:,.2f}", "#424242"), unsafe_allow_html=True)
        k3.markdown(big_number("目前市值", f"{h['market_value']:,.0f}", "#424242"), unsafe_allow_html=True)
        k4.markdown(big_number("APP 帳面淨損益", f"{h['net']:+,.0f}", color, large=True), unsafe_allow_html=True)
        k5.markdown(big_number("APP 帳面報酬率", f"{h['net_pct']:+.2f}%", color, large=True), unsafe_allow_html=True)
        st.caption(
            f"{lots_text(h['shares'])}｜總投入成本 {h['total_cost']:,.0f} 元（均價已含買進手續費）｜"
            f"未扣費用價差 {h['gross']:+,.0f} 元（{h['gross_pct']:+.2f}%）｜**損益兩平價 {h['breakeven']:,.2f} 元**"
        )
        st.caption(fee_detail_text(h))
        st.caption(fee_rule_caption(h["tax_rate"], h["shares"]))
        price = h["price"]
        refs = [("近 20 日支撐", support), ("MA20", last["MA20"]), ("MA60", last["MA60"]),
                ("損益兩平價", h["breakeven"]), ("近 20 日壓力", resistance)]
        st.caption("📍 關鍵價位：" + "｜".join(
            f"{n} {v:,.2f}（{'↑' if price >= v else '↓'} {abs(price / v - 1) * 100:.1f}%）" for n, v in refs))
        st.caption("🎯 到「📊 K 線圖與 AI 買賣點」或「🎲 劇本推演」啟動 AI，會自動附上這筆持倉，產生「續抱 vs 賣出」個人化策略評估。")


# =====================================================================
# 頁面：📈 個股深度分析工作區
# =====================================================================
def page_stock() -> None:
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

    st.title(f"📈 個股深度分析工作區：{name}（{symbol}）")
    qt = tone_of(change)
    hero = tile(f"{esc(name)} · {esc(symbol)}",
                f"<div class='tw-label'>最新收盤價（資料日期 {full.index[-1]:%Y-%m-%d}）</div>"
                f"<div class='tw-big tw-num {tcls(qt)}' style='font-size:2.85rem'>{last['Close']:,.2f}</div>"
                + tw_chip(f"{arrow} {abs(change):,.2f}<span style='opacity:.45'>｜</span>{arrow} {abs(pct):.2f}%", qt)
                + "<div class='tw-label' style='margin-top:.2rem'>漲跌金額｜漲跌幅（較前一交易日）</div>",
                qt, "span2 row2 hero")
    st.markdown(bento([  # Hero 報價看板：收盤價最大，右側四格為關鍵價位與量能（皆為既有計算結果）
        hero,
        tile("20 日支撐", f"<div class='tw-mid tw-num'>{support:,.2f}</div>"
                          f"<div class='tw-label'>距現價 <span class='tw-num'>{(support / last['Close'] - 1) * 100:+.1f}%</span></div>"),
        tile("20 日壓力", f"<div class='tw-mid tw-num'>{resistance:,.2f}</div>"
                          f"<div class='tw-label'>距現價 <span class='tw-num'>{(resistance / last['Close'] - 1) * 100:+.1f}%</span></div>"),
        tile("量比", f"<div class='tw-mid tw-num'>{vol_ratio:.2f} 倍</div><div class='tw-label'>今日量 ÷ 近 20 日均量</div>"),
        tile("MA60 季線", f"<div class='tw-mid tw-num'>{last['MA60']:,.2f}</div>"
                          f"<div class='tw-label'>收盤{'站上' if last['Close'] >= last['MA60'] else '跌破'}季線</div>",
             "bull" if last["Close"] >= last["MA60"] else "bear"),
    ], 4), unsafe_allow_html=True)
    render_global_bar(load_global_indicators())  # 🌐 國際風向球
    live = live_toggle("live_stock")
    with st.spinner("讀取官方重訊、三大法人與量能異動…"):
        run_live(stock_live_block, live, symbol)  # 即時報價、持倉損益、籌碼雷達：開啟時每 30 秒局部刷新
        first_block = firsthand_block(symbol, name)

    # =====================================================================
    # 💰 個人持倉損益儀表板（只有持股時顯示）
    # =====================================================================
    holding = None
    if pos := st.session_state.positions.get(symbol):
        holding = calc_position(symbol, pos["shares"], pos["cost"], float(last["Close"]))
        render_holding_dashboard(holding, support, resistance, last)
    render_quick_trade(symbol, float(last["Close"]))  # ⚡ 快速記錄一筆買入／賣出（沒有持倉時也可直接買入）

    # =====================================================================
    # 資料蒐集（各子分頁與 AI 共用）
    # =====================================================================
    with st.spinner("蒐集最新新聞、事件與產業資料中…"):
        news = collect_news(symbol, name)
        events = fetch_events(symbol)
        fund = fill_fundamentals(fetch_fundamentals(symbol), official_info(symbol))
        topic = industry_topic(symbol, name, fund)
        industry_news = collect_industry_news(topic, news)
        global_inds = load_global_indicators()
        g_query, g_label = global_news_topic(symbol, fund)
        global_news = collect_global_news(g_query)
    global_block = global_prompt_block(global_inds, global_news, f"{g_label}：{g_query}")

    score, factors = score_signals(full)
    label = score_label(score)[0]
    buys, risks = trade_points(full, support, resistance)
    levels = risk_levels(full)
    holding_text = None
    if holding:
        vision = st.session_state.get("ai_vision")
        vision_text = vision["text"] if vision and vision["key"][:2] == (symbol, str(full.index[-1].date())) else None
        holding_text = holding_context(name, holding, last, support, resistance, vision_text, levels, symbol)
    ai_args = dict(name=name, symbol=symbol, df=full, change=change, pct=pct, support=support,
                   resistance=resistance, vol_ratio=vol_ratio, score=score, label=label, factors=factors,
                   events=events, news=news, fund=fund, topic=topic, industry_news=industry_news,
                   holding=holding_text, levels=levels, global_block=global_block,
                   firsthand_block=first_block)

    # 子分頁開啟狀態會被記住：按下 AI／模擬按鈕重新整理後仍停留在同一分頁，且只渲染目前開啟的分頁
    t_chart, t_vision, t_sim, t_chain, t_bt = st.tabs(STOCK_TABS, key="stock_tab", on_change="rerun")
    if t_chart.open:
        with t_chart:
            # =====================================================================
            # 多空訊號儀表板
            # =====================================================================
            st.subheader("🎯 量化技術面買賣點分析")

            g_col, f_col = st.columns([1, 1.3], vertical_alignment="center")  # 儀表板與評分依據垂直置中對齊
            with g_col, st.container(key="tw_gauge"):
                # 極簡儀表板：單一柔和底軌＋依多空變色的粗進度弧；中央分數以註解排版（數字大、單位小）
                pal = ui_palette()
                g_tone = "#E05252" if score >= 55 else "#34A873" if score <= 45 else "#D4A359"
                g_muted = "#94A3B8" if pal["dark"] else "#64748B"
                g_track = "rgba(255,255,255,0.07)" if pal["dark"] else "rgba(15,23,42,0.07)"
                gauge = go.Figure(go.Indicator(
                    mode="gauge",
                    value=score,
                    domain={"x": [0, 1], "y": [0, 0.80]},  # 上方留給標題，與 50 刻度之間有呼吸空間
                    title={"text": f"多空趨勢評分　<b style='color:{g_tone}'>{label}</b>",
                           "font": {"size": 15, "color": pal["text"]}},
                    gauge={
                        "axis": {"range": [0, 100], "tickvals": [0, 25, 50, 75, 100], "tickwidth": 0,
                                 "ticklen": 0, "tickfont": {"size": 11, "color": g_muted}},
                        "bar": {"color": g_tone, "thickness": 0.72},
                        "bgcolor": "rgba(0,0,0,0)", "borderwidth": 0,
                        "steps": [{"range": [0, 100], "color": g_track}],
                    },
                ))
                gauge.add_annotation(
                    x=0.5, y=0.17, xref="paper", yref="paper", showarrow=False, xanchor="center", yanchor="middle",
                    text=f"<b>{score}</b><span style='font-size:18px;color:{g_muted}'> 分</span>",
                    font={"size": 54, "color": pal["text"], "family": "JetBrains Mono, Inter, sans-serif"})
                gauge.update_layout(height=300, margin=dict(l=36, r=42, t=42, b=18),  # 右側多留白，100 三位數完整顯示
                                    paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)")
                show_chart(gauge, width="stretch")
            with f_col:
                st.markdown("**評分依據**（基準 50 分）")
                st.markdown(html_table(
                    [t_label("看什麼", "評分因子"), t_label("現在狀況", "訊號狀態"), t_label("加減分", "分數貢獻")],
                    [[esc(name), esc(state), f"<span class='{tcls(tone_of(pts))}'>{pts:+d}</span>" if pts else "0"]
                     for name, state, pts in factors],
                    right={2}), unsafe_allow_html=True)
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

            if levels:
                render_exit_plan(symbol, levels, holding)
            render_cash_calculator(symbol, float(last["Close"]), holding)

            # =====================================================================
            # 技術線圖：K 線 + 均線 + 成交量 + RSI + MACD
            # =====================================================================
            st.subheader("📊 技術線圖")
            if levels:
                st.caption(f"紅色虛線＝止盈目標（上方空間 {(levels['t1'] / levels['close'] - 1) * 100:+.1f}%／"
                           f"{(levels['t2'] / levels['close'] - 1) * 100:+.1f}%）；綠色虛線＝停損防守"
                           f"（下方距離 {(levels['stop'] / levels['close'] - 1) * 100:+.1f}%）；"
                           + (f"賺賠比（賺:賠）{levels['rr']:.2f} : 1" + ("（划算）" if levels["rr"] >= 1.5 else "（偏低，留意）")
                              if levels["rr"] is not None else "現價已低於停損價"))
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
            if levels:  # 止盈目標（紅色虛線）與停損防守（綠色虛線），標註距現價幅度
                px_now = levels["close"]
                for y, text, color, pos in (
                    (levels["t1"], "🎯 第一止盈", UP_COLOR, "top right"),
                    (levels["t2"], "🚀 第二止盈", UP_COLOR, "top right"),
                    (levels["stop"], "🛑 停損防守", DOWN_COLOR, "bottom right"),
                ):
                    fig.add_hline(y=y, line_dash="dash", line_color=color, line_width=1.6, row=1, col=1,
                                  annotation_text=f"{text} {y:,.2f}（{(y / px_now - 1) * 100:+.1f}%）",
                                  annotation_position=pos, annotation_font_color=color)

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
            show_chart(fig, width="stretch")
            render_valuation_river(symbol, full)
            render_quarter_quality(symbol)  # 📊 季報三率（跟著上方「📥 載入月營收…」按鈕一起載入）
            render_tdcc_chart(symbol)

            # =====================================================================
            # 新聞波動雷達
            # =====================================================================
            st.subheader("📰 新聞波動雷達")

            tw_col, gl_col = st.columns(2)
            with tw_col:
                st.subheader(f"🇹🇼 台灣個股與產業新聞（{len(news)} 則）")
                if not news:
                    st.warning("暫時抓不到新聞，請稍後再試。")
                render_news(news)
            with gl_col:
                st.subheader(f"🌐 全球連動與外媒動態（{len(global_news)} 則）")
                st.caption(f"依產業自動對應國際關鍵字【{g_label}】：`{g_query}`（Google News 美國英文版，近 7 天）")
                render_global_news(global_news)

            n_col, e_col = st.columns([1, 1])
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
                st.subheader("🌍 國際風向摘要")
                if global_inds:
                    for i in global_inds:
                        wind, sign = global_wind(i)
                        st.markdown(f"- **{i['name']}** {i['pct']:+.2f}% → "
                                    f"<span style='color:{UP_COLOR if sign > 0 else DOWN_COLOR if sign < 0 else '#757575'}'>"
                                    f"{wind}</span>", unsafe_allow_html=True)
                else:
                    st.caption("暫時無法取得國際指標。")

            st.subheader("🤖 AI 三輪多空辯論・買賣點裁決")
            st.caption("🐂 多方 vs 🐻 空方三輪辯論（立論 → 交叉反駁 → 最終陳述），再由 ⚖️ 裁判依最新 10 則新聞、"
                       "技術指標與支撐壓力裁決短線與波段買賣點；並結合美股指標與外媒新聞輸出「🌍 全球連動與國際消息衝擊評估」。")
            if holding:
                st.caption(f"🎯 已偵測到您持有 {holding['shares']:,} 股（均價 {holding['cost']:,.2f}），"
                           "AI 報告最後會新增「續抱 vs 賣出」個人化策略評估。")
            render_ai_block("ai_trade", "🚀 啟動 AI 三輪多空辯論", "trade", ai_args)
    if t_vision.open:
        with t_vision:
            is_etf = fund.get("quoteType") == "ETF"
            st.subheader("🏭 產業定位與基本面")
            if is_etf:
                st.info("這是 ETF，沒有單一公司的財務數據；AI 會改以追蹤指數與主要成分股的產業結構評估。")
            off = fund.get("official") or {}
            yf_industry = fund.get("industry") or fund.get("sector")
            yf_label = (ms.INDUSTRY_ZH.get(fund.get("industry") or "", fund.get("industry"))
                        or ms.SECTOR_ZH.get(fund.get("sector") or "", fund.get("sector")))
            s1, s2, s3 = st.columns([1, 1.6, 1])
            s1.metric("官方產業別", off.get("產業別") or yf_label or "未公開",
                      help="來源：證交所／櫃買中心公司基本資料與公開資訊觀測站；查無時改用 Yahoo Finance 產業分類。")
            s2.metric("Yahoo 細分產業", yf_label or "—", help=f"Yahoo Finance 原文：{yf_industry}" if yf_industry else None)
            cap = fund.get("marketCap")
            if isinstance(cap, (int, float)):
                s3.metric("市值", f"{cap / 1e8:,.0f} 億")
            else:
                s3.metric("實收資本額", f"{off['實收資本額億元']:,.2f} 億" if off.get("實收資本額億元") else "—")

            if off.get("主要經營業務"):
                st.markdown(f"**🏭 主要經營業務**（公開資訊觀測站）：{md_escape(off['主要經營業務'])}")
            facts_line = [f"{k}：{off[k]}" for k in ("公司全名", "成立日期", "上市櫃日期") if off.get(k)]
            if off.get("實收資本額億元") and isinstance(cap, (int, float)):
                facts_line.append(f"實收資本額：{off['實收資本額億元']:,.2f} 億元")
            if facts_line:
                st.caption("｜".join(facts_line))

            m1, m2, m3, m4, m5 = st.columns(5)
            src = fund.get("sources") or {}
            m1.metric("本益比（TTM）", fmt_num(fund.get("trailingPE")), help=src.get("trailingPE") or "來源：Yahoo Finance")
            m2.metric("殖利率（官方）", f"{off['殖利率%']:.2f}%" if off.get("殖利率%") is not None else "—",
                      help="來源：證交所 BWIBBU／櫃買本益比表")
            m3.metric("營收成長率（YoY）", fmt_pct(fund.get("revenueGrowth")),
                      help=src.get("revenueGrowth") or "來源：Yahoo Finance（最近一季年增）")
            m4.metric("毛利率", fmt_pct(fund.get("grossMargins")), help=src.get("grossMargins") or "來源：Yahoo Finance")
            m5.metric("ROE", fmt_pct(fund.get("returnOnEquity")))
            if src:
                st.caption("🔁 Yahoo Finance 缺漏、已改用官方資料補齊：" + "；".join(src.values()))
            if off.get("月營收年增率%") is not None:
                st.caption(f"📈 官方月營收（{off.get('營收資料年月')}）：單月年增 {off['月營收年增率%']:+.2f}%、"
                           f"累計年增 {fmt_num(off.get('累計營收年增率%'))}%")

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

            st.subheader("🤖 AI 產業願景四維度護城河評級")
            st.caption("AI 綜合基本面數據、5 則產業趨勢新聞與公司簡介，對 (1) 產業生命週期與成長動能、(2) 競爭護城河與市場地位、"
                       "(3) 估值與成長匹配度、(4) 中長線結構性風險 各給 1～5 星，並做出短線 × 長線綜合結論。")
            render_ai_block("ai_vision", "🚀 啟動 AI 四維度護城河評級", "vision", ai_args)
    if t_sim.open:
        with t_sim:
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

            params, view, summ = run_monte_carlo(symbol, full["Close"], float(support), float(resistance),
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

            show_chart(fan_chart(full, view, summ), width="stretch")

            h_col, s_col = st.columns([1.3, 1])
            with h_col:
                show_chart(final_hist_chart(view["final"], summ), width="stretch")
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
            sim_ai_key = (symbol, str(full.index[-1].date()), sim_days, sim_n, zero_drift,
                          (holding["shares"], holding["cost"], fee_rule_key()) if holding else None)
            if not api_key:
                st.info("填入 Gemini API Key 後即可啟動 AI 全可能性劇本推演。")
            elif st.button("🎯 啟動 AI 全可能性劇本推演", type="primary"):
                tech_lines = [
                    f"MA5 {last['MA5']:,.2f}、MA20 {last['MA20']:,.2f}、MA60 {last['MA60']:,.2f}",
                    f"RSI(14) {last['RSI']:.1f}；MACD DIF {last['DIF']:.2f}／訊號線 {last['DEA']:.2f}",
                    f"近 20 日支撐 {support:,.2f}、壓力 {resistance:,.2f}；量比 {vol_ratio:.2f}",
                    f"系統趨勢評分 {score}/100（{label}）",
                    *([ln.lstrip("- ") for ln in levels_lines(levels)] if levels else []),
                ]
                fundamental_lines = [
                    f"官方產業別：{(fund.get('official') or {}).get('產業別') or '無資料'}；"
                    f"主要經營業務：{((fund.get('official') or {}).get('主要經營業務') or '無資料')[:200]}；"
                    f"Yahoo 產業：{fund.get('sector') or '無資料'}／{fund.get('industry') or '無資料'}",
                    f"本益比 TTM {fmt_num(fund.get('trailingPE'))}、預估 {fmt_num(fund.get('forwardPE'))}",
                    f"營收成長 {fmt_pct(fund.get('revenueGrowth'))}、毛利率 {fmt_pct(fund.get('grossMargins'))}、"
                    f"ROE {fmt_pct(fund.get('returnOnEquity'))}",
                ]
                prompt = mc.build_scenario_prompt(
                    name, symbol, drift_mode, params, summ, tech_lines, fundamental_lines,
                    [f"{fmt_time(n['published'])} {n['title']}" for n in news],
                    [f"{fmt_time(n['published'])} {n['title']}" for n in industry_news],
                )
                prompt += "\n\n" + first_block + "\n" + EXIT_RULES + "\n\n" + global_block + "\n請在報告最後加上以下區塊：" + GLOBAL_FORMAT
                if holding_text:
                    prompt += ("\n\n" + holding_text + "\n請在劇本矩陣與監控清單之後，"
                               "結合上方四種劇本的機率與價格區間，加上以下區塊：" + HOLDING_FORMAT)
                with st.spinner(f"Gemini（{model}）三方推演中，約需 30–90 秒…"):
                    try:
                        st.session_state["sim_ai"] = {"key": sim_ai_key, "text": call_gemini_with_fallback(prompt)}
                    except Exception as e:
                        st.error(f"AI 推演失敗：{e}\n\n請確認 API Key 是否正確，或在「進階」改選其他模型。")
            sim_ai = st.session_state.get("sim_ai")
            if sim_ai and sim_ai["key"] == sim_ai_key:
                with st.container(border=True):
                    st.markdown(sim_ai["text"].replace("$", r"\$"))

            st.caption("⚠️ 蒙地卡羅模擬假設報酬服從常態分配並以歷史波動外推，無法預測黑天鵝事件；"
                       "機率僅代表模型情境，非實際預測。")

    if t_chain.open:
        with t_chain:
            render_supply_chain(symbol, name, fund)

    if t_bt.open:
        with t_bt:
            render_backtest(symbol, name)


# =====================================================================
# 頁面：💰 預算智慧選股與配置
# =====================================================================
def render_budget_stock(it: dict, prefix: str, budget: int) -> None:
    f, sym = it["fact"], it["symbol"]
    with st.container(border=True):
        pct = f.get("漲跌幅%") or 0
        st.markdown(
            f"**{md_escape(f['名稱'])}** <span style='opacity:.6'>{f['代號']}・{f['市場']}</span>　"
            + chip(f["組別"], "#6d4c41", light=True)
            + f"<div style='font-size:1.35rem;font-weight:600'>{f['收盤價']:,.2f}"
              f" <span style='font-size:.95rem;color:{pnl_color(pct)}'>{pct:+.2f}%</span></div>",
            unsafe_allow_html=True,
        )
        industry = f.get("官方產業別") or "產業別未公開"
        pe = f.get("本益比")
        st.caption(f"🏷️ {industry}｜綜合分數 {f.get('綜合分數')}｜RSI {f.get('RSI14')}｜量比 {f.get('量比_今日對20日均量')}｜"
                   f"本益比 {pe if pe else '—'}｜{'、'.join(f.get('均線位置') or [])}")
        if f.get("買1整張含手續費"):
            st.caption(f"💎 買 1 整張：{f['買1整張含手續費']}")
        full = next(iter(f["預算試算"].values()))
        st.caption(f"💵 {budget:,} 元全投入：{full}")
        if lv := it.get("levels"):
            net_t1 = next((v for k, v in f.get("止盈停損參考", {}).items() if "第一止盈全數賣出" in k), None)
            st.caption(f"🎯 止盈 {lv['t1']:,.2f}／{lv['t2']:,.2f}｜🛡️ MA5 {lv['ma5']:,.2f}｜🛑 停損 {lv['stop']:,.2f}"
                       + (f"｜賺賠比 {lv['rr']:.2f} : 1" if lv["rr"] is not None else "")
                       + (f"｜第一止盈淨賺 {net_t1}" if net_t1 else ""))
        news = f.get("近7日新聞") or []
        if news:
            st.markdown("\n".join(f"- [{md_escape(n['標題'])}]({n['連結']})　<span style='opacity:.6;font-size:12px'>"
                                  f"{n['媒體']}｜{n['日期']}</span>" for n in news[:2]), unsafe_allow_html=True)
        else:
            st.caption("📰 近 7 天查無相關新聞。")
        b1, b2 = st.columns(2)
        in_wl = sym in st.session_state.watchlist
        b1.button("✅ 已在自選股" if in_wl else "➕ 加入自選股", key=f"{prefix}_add_{sym}",
                  on_click=add_stock, args=(sym,), disabled=in_wl, width="stretch")
        b2.button("🔍 深入分析此股", key=f"{prefix}_view_{sym}", on_click=view_stock, args=(sym,), width="stretch")


def page_budget() -> None:
    st.title("💰 預算智慧選股與配置")
    budget = int(st.session_state.budget)
    rule = fee_rule()
    st.caption("輸入可用資金後，從上市＋上櫃約 1,800 檔普通股中海選出「這筆錢買得起」的新潛力股"
               "（排除 ETF、冷門股與你已持有的股票），再由 AI 設計 3 套不超過預算的購買組合。")
    m1, m2, m3 = st.columns(3)
    m1.markdown(big_number("可用資金預算", f"{budget:,}", "#424242"), unsafe_allow_html=True)
    m2.markdown(big_number("A 組整張門檻（股價）", f"≤ {budget / 1000:,.2f}", "#424242"), unsafe_allow_html=True)
    m3.markdown(big_number("B 組零股門檻（股價）", f"≤ {budget:,}", "#424242"), unsafe_allow_html=True)
    st.caption(fee_rule_caption() + "｜預算可在左側「💵 可用資金預算」修改。")

    run = st.session_state.pop("budget_run", False)
    if st.button("🚀 幫我規劃這筆資金怎麼買", type="primary", key="btn_budget_page") or run:
        st.session_state["budget_plan"] = run_budget_screen(budget, api_key)

    plan = st.session_state.get("budget_plan")
    if not plan:
        st.info(f"按下「幫我規劃這筆資金怎麼買」，開始以 {budget:,} 元預算海選（第一次約需 30–60 秒，官方資料快取 1 小時）。")
        return
    if plan.get("error"):
        st.error(plan["error"])
        return
    if plan["budget"] != budget or plan["fee_key"] != fee_rule_key():
        st.warning(f"目前顯示的是預算 {plan['budget']:,} 元（{plan['rule_label']}）的結果；"
                   "預算或券商已變更，請重新按「幫我規劃這筆資金怎麼買」。")
    common_n, a_n, b_n = plan["funnel"]
    st.caption(f"官方資料日期 {plan['date']}｜海選時間 {plan['time']}｜普通股 {common_n:,} 檔 → "
               f"A 組可整張買 {a_n:,} 檔、B 組可零股買 {b_n:,} 檔 → 精選 A {len(plan['groups']['A'])} 檔＋"
               f"B {len(plan['groups']['B'])} 檔"
               + (f"｜已排除持股：{'、'.join(plan['held'])}" if plan["held"] else "")
               + (f"｜⚠️ 部分資料源失敗：{'、'.join(plan['errors'])}" if plan["errors"] else ""))

    st.subheader("🤖 AI 專屬資金配置顧問：3 套購買組合")
    if plan["ai_text"]:
        with st.container(border=True):
            st.markdown(plan["ai_text"].replace("$", r"\$"))
        recs = plan_recommended(plan)
        if recs:
            st.subheader("📌 AI 推薦標的：一鍵追蹤與深入研究")
            cols = st.columns(min(len(recs), 3))
            for i, it in enumerate(recs):
                with cols[i % len(cols)]:
                    render_budget_stock(it, "rec", plan["budget"])
    elif plan["ai_error"]:
        st.error(f"AI 配置建議產生失敗：{plan['ai_error'][:300]}")
    elif not api_key:
        st.info("在左側邊欄填入免費的 Gemini API Key 後重新規劃，即可產生 3 套 AI 購買組合。下方為海選出的候選股原始數據。")
    elif not (plan["groups"]["A"] or plan["groups"]["B"]):
        st.warning("這筆預算在全市場找不到符合流動性條件的候選股，請提高預算後再試。")

    for g, title, empty_msg in (
        ("A", f"💎 A 組：整張買得起的低價轉強股（股價 ≤ {plan['budget'] / 1000:,.2f} 元）",
         "預算內沒有符合流動性與轉強條件的整張低價股（AI 方案三會改用分批留現金策略）。"),
        ("B", "🚀 B 組：全市場強勢潛力股（零股配置）", "預算內沒有符合條件的零股候選股。"),
    ):
        items = plan["groups"][g]
        with st.expander(f"{title}｜{len(items)} 檔", expanded=not plan["ai_text"]):
            if not items:
                st.caption(empty_msg)
            for i in range(0, len(items), 2):
                cols = st.columns(2)
                for col, it in zip(cols, items[i:i + 2]):
                    with col:
                        render_budget_stock(it, f"pool{g}", plan["budget"])
    st.caption("⚠️ 候選股依官方盤後資料、技術指標與近 7 天新聞標題篩選，AI 方案只引用這些事實；"
               "股價可能已變動，下單前請再確認。本網站數據與 AI 分析僅供研究參考，不構成任何投資建議。")


# =====================================================================
# 頁面路由
# =====================================================================
if st.session_state.nav_page == PAGE_HOME:
    page_home()
elif st.session_state.nav_page == PAGE_SCAN:
    page_scan()
elif st.session_state.nav_page == PAGE_BUDGET:
    page_budget()
elif st.session_state.nav_page == PAGE_BOARD:
    page_board()
elif st.session_state.nav_page == PAGE_MANUAL:
    page_manual()
else:
    page_stock()

# =====================================================================
# 免責聲明
# =====================================================================
st.divider()
st.caption("⚠️ 本網站數據與 AI 分析僅供研究參考，不構成任何投資建議。")
