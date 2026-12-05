"""台股分析儀表板：K 線、均線、成交量與 RSI。"""

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
import yfinance as yf
from plotly.subplots import make_subplots

# 台股習慣：上漲紅、下跌綠
UP_COLOR = "#e53935"
DOWN_COLOR = "#2e7d32"

COMMON_STOCKS = {
    "2330.TW": "台積電",
    "2317.TW": "鴻海",
    "2454.TW": "聯發科",
    "0050.TW": "元大台灣50",
}

PERIODS = {"3mo": "近 3 個月", "6mo": "近 6 個月", "1y": "近 1 年"}

st.set_page_config(page_title="台股分析儀表板", page_icon="📈", layout="wide")


@st.cache_data(ttl=600, show_spinner=False)
def load_history(symbol: str, period: str) -> pd.DataFrame:
    # 多抓一段資料，讓 MA20 / RSI 在區間起點就有值
    extra = {"3mo": "6mo", "6mo": "1y", "1y": "2y"}[period]
    df = yf.Ticker(symbol).history(period=extra, auto_adjust=False)
    if df.empty:
        return df
    df.index = df.index.tz_localize(None)
    df["MA5"] = df["Close"].rolling(5).mean()
    df["MA20"] = df["Close"].rolling(20).mean()
    df["RSI"] = compute_rsi(df["Close"], 14)

    months = {"3mo": 3, "6mo": 6, "1y": 12}[period]
    start = df.index[-1] - pd.DateOffset(months=months)
    return df[df.index >= start]


@st.cache_data(ttl=86400, show_spinner=False)
def load_name(symbol: str) -> str:
    if symbol in COMMON_STOCKS:
        return COMMON_STOCKS[symbol]
    try:
        info = yf.Ticker(symbol).info
        return info.get("longName") or info.get("shortName") or symbol
    except Exception:
        return symbol


def compute_rsi(close: pd.Series, window: int = 14) -> pd.Series:
    """Wilder 平滑法計算 RSI。"""
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / window, min_periods=window, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / window, min_periods=window, adjust=False).mean()
    rs = avg_gain / avg_loss
    return 100 - 100 / (1 + rs)


# ---------- 側邊欄 ----------
with st.sidebar:
    st.header("⚙️ 查詢設定")
    quick = st.selectbox(
        "常見台股",
        list(COMMON_STOCKS.keys()),
        format_func=lambda s: f"{s} {COMMON_STOCKS[s]}",
    )
    symbol = st.text_input(
        "股票代號（可自行輸入，上櫃股請用 .TWO）", value=quick
    ).strip().upper()
    period = st.radio(
        "時間區間", list(PERIODS.keys()), format_func=PERIODS.get, index=1
    )
    st.caption("資料來源：Yahoo Finance（約有 15–20 分鐘延遲）")

# 只輸入數字時自動補 .TW
if symbol and "." not in symbol:
    symbol = f"{symbol}.TW"

st.title("📈 台股分析儀表板")

if not symbol:
    st.info("請在左側輸入股票代號。")
    st.stop()

with st.spinner("載入資料中…"):
    df = load_history(symbol, period)

if df.empty or len(df) < 2:
    st.error(f"找不到 {symbol} 的資料，請確認代號是否正確（例如 2330.TW、6488.TWO）。")
    st.stop()

name = load_name(symbol)

# ---------- 頂部資訊卡 ----------
last, prev = df.iloc[-1], df.iloc[-2]
change = last["Close"] - prev["Close"]
pct = change / prev["Close"] * 100
color = UP_COLOR if change > 0 else DOWN_COLOR if change < 0 else "#757575"
arrow = "▲" if change > 0 else "▼" if change < 0 else "－"

c1, c2, c3, c4 = st.columns(4)
c1.metric("股票", f"{name}", symbol)
c2.metric("最新收盤價", f"{last['Close']:,.2f}", f"資料日期 {df.index[-1]:%Y-%m-%d}", delta_color="off")
c3.markdown(
    f"<div style='font-size:14px;opacity:.7'>漲跌金額</div>"
    f"<div style='font-size:2.2rem;color:{color};font-weight:600'>{arrow} {abs(change):,.2f}</div>",
    unsafe_allow_html=True,
)
c4.markdown(
    f"<div style='font-size:14px;opacity:.7'>漲跌幅</div>"
    f"<div style='font-size:2.2rem;color:{color};font-weight:600'>{arrow} {abs(pct):.2f}%</div>",
    unsafe_allow_html=True,
)

# ---------- 主圖表：K 線 + 均線 + 成交量 ----------
st.subheader("K 線圖與成交量")
fig = make_subplots(
    rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.03, row_heights=[0.75, 0.25]
)
fig.add_trace(
    go.Candlestick(
        x=df.index,
        open=df["Open"],
        high=df["High"],
        low=df["Low"],
        close=df["Close"],
        name="K 線",
        increasing=dict(line=dict(color=UP_COLOR), fillcolor=UP_COLOR),
        decreasing=dict(line=dict(color=DOWN_COLOR), fillcolor=DOWN_COLOR),
    ),
    row=1, col=1,
)
fig.add_trace(
    go.Scatter(x=df.index, y=df["MA5"], name="MA5", line=dict(color="#fb8c00", width=1.5)),
    row=1, col=1,
)
fig.add_trace(
    go.Scatter(x=df.index, y=df["MA20"], name="MA20", line=dict(color="#1e88e5", width=1.5)),
    row=1, col=1,
)
vol_colors = [UP_COLOR if c >= o else DOWN_COLOR for o, c in zip(df["Open"], df["Close"])]
fig.add_trace(
    go.Bar(x=df.index, y=df["Volume"] / 1000, name="成交量（張）", marker_color=vol_colors),
    row=2, col=1,
)
fig.update_layout(
    height=620,
    xaxis_rangeslider_visible=False,
    hovermode="x unified",
    legend=dict(orientation="h", y=1.04, x=0),
    margin=dict(l=10, r=10, t=30, b=10),
)
# 隱藏週末空白
fig.update_xaxes(rangebreaks=[dict(bounds=["sat", "mon"])])
fig.update_yaxes(title_text="股價", row=1, col=1)
fig.update_yaxes(title_text="張", row=2, col=1)
st.plotly_chart(fig, width="stretch")

# ---------- 副圖表：RSI ----------
st.subheader("RSI (14)")
rsi_now = df["RSI"].iloc[-1]
status = "超買" if rsi_now >= 70 else "超賣" if rsi_now <= 30 else "中性"
st.caption(f"最新 RSI：**{rsi_now:.1f}**（{status}）")

rsi_fig = go.Figure()
rsi_fig.add_trace(
    go.Scatter(x=df.index, y=df["RSI"], name="RSI(14)", line=dict(color="#8e24aa", width=1.8))
)
rsi_fig.add_hline(y=70, line_dash="dash", line_color=UP_COLOR, annotation_text="超買 70")
rsi_fig.add_hline(y=30, line_dash="dash", line_color=DOWN_COLOR, annotation_text="超賣 30")
rsi_fig.update_layout(
    height=260,
    yaxis=dict(range=[0, 100]),
    hovermode="x unified",
    margin=dict(l=10, r=10, t=10, b=10),
    showlegend=False,
)
rsi_fig.update_xaxes(rangebreaks=[dict(bounds=["sat", "mon"])])
st.plotly_chart(rsi_fig, width="stretch")

# ---------- 免責聲明 ----------
st.divider()
st.caption("⚠️ 本網站數據僅供研究參考，不構成任何投資建議。")
