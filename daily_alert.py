"""📊 每日盤後自動巡檢 ＋ Gmail 戰報推播（由 GitHub Actions 排程執行，也可本機手動執行）。

環境變數（金鑰一律從環境變數／GitHub Secrets 讀取，不寫死在程式碼中）：
- SUPABASE_URL／SUPABASE_KEY  Supabase 雲端資料庫（選用）：優先讀取 user_portfolios 中該使用者的真實持股
- PORTFOLIO_EMAIL     選用，要讀取哪個 Email 的雲端持股（預設同 GMAIL_USER，需與網站登入 Email 相同）
- WATCHLIST           雲端沒有持股時的巡檢清單，逗號分隔（未設定時用雲端自選股，再沒有則用預設
                      2330.TW,2317.TW,2454.TW,0050.TW；只寫代號時預設上市 .TW）
- GEMINI_API_KEY      Gemini API Key（未設定時改寄純數據版戰報）
- GEMINI_MODEL        選用，預設 gemini-3.5-flash（失敗自動改用備援模型）
- GMAIL_USER          寄件與收件 Gmail 帳號
- GMAIL_APP_PASSWORD  Gmail 應用程式密碼（需開啟兩步驟驗證後產生）
- MAIL_TO             選用，收件人（預設同 GMAIL_USER）
- FORCE_SEND          設為 1 時，非交易日也寄送（手動測試用）

資料來源：證交所 MIS 即時報價（收盤價、成交張數）、Yahoo 日 K（均線／RSI／支撐壓力）、
證交所 T86／櫃買三大法人買賣超、上市櫃當日重大訊息、內部人持股轉讓事前申報。
"""
from __future__ import annotations

import html
import os
import re
import smtplib
import sys
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import pandas as pd
import yfinance as yf

import cloud
import firsthand as fh

fh.ms.DEFAULT_TIMEOUT = 30  # 排程環境不需秒開：沿用較長超時，避免官方端點偶爾慢回應就漏報

DEFAULT_WATCHLIST = "2330.TW,2317.TW,2454.TW,0050.TW"
FALLBACK_MODELS = ["gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-2.5-pro"]
TZ = fh.TZ
UP, DOWN = "#d32f2f", "#2e7d32"  # 台股慣例：漲紅跌綠
FEE_RATE = 0.001425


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
    print(f"☁️ {note}（{matched}）")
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
    if df.empty or len(df) < 60:
        return df, None
    df.index = df.index.tz_localize(None)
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
            print(f"T86 {day} 讀取失敗：{e}")
            time.sleep(2)
            continue
        if table:
            return day, table
        time.sleep(1)  # 避免過快觸發證交所頻率限制
    return None, {}


def margin_tables(n: int = 4) -> dict[bool, list[tuple[str, dict]]]:
    """上市（False）／上櫃（True）由新到舊最近 n 個交易日的融資融券全市場表；讀取失敗的日子略過。"""
    out: dict[bool, list[tuple[str, dict]]] = {False: [], True: []}
    for otc in (False, True):
        for day in fh.recent_weekdays(n + 7):
            try:
                table = fh.fetch_margin_trading(day, otc)
            except Exception as e:  # noqa: BLE001
                print(f"融資融券 {'上櫃' if otc else '上市'} {day} 讀取失敗：{e}")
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
        print(f"MIS 即時報價讀取失敗：{e}")
        quotes = {}
    material, m_err = fh.fetch_material()
    insider, i_err = fh.fetch_insider()
    for err in m_err + i_err:
        print(f"⚠️ {err} 讀取失敗")
    t86_day, t86 = latest_t86()
    try:
        tpex_day, tpex = fh.fetch_tpex_insti()
    except Exception as e:  # noqa: BLE001
        print(f"櫃買三大法人讀取失敗：{e}")
        tpex_day, tpex = None, {}
    margins = margin_tables()

    today = pd.Timestamp.now(tz=TZ).date().isoformat()
    traded_today = any(q.get("date") == today for q in quotes.values())
    facts = []
    for sym in symbols:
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
        if not df.empty and df.index[-1].date().isoformat() == today:  # MIS 連不上時改用 Yahoo 判斷是否開盤
            traded_today = True
        holding = None
        if (h := (holds or {}).get(sym)) and vol:
            holding = position_pnl(sym, h["shares"], h["cost"], vol["price"])
        facts.append({
            "symbol": sym, "name": (rt or {}).get("name") or code, "rt": rt, "tech": tech, "insti": insti,
            "vol": vol, "material": material.get(code, []), "insider": insider.get(code, []), "holding": holding,
            "margin": margin,
        })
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
    if h := f.get("holding"):
        lines.append(f"- 💼 我的真實持倉：{h['shares']:,} 股、買入均價 {h['cost']:,.2f}、成本 {h['total_cost']:,} 元、"
                     f"市值 {h['market_value']:,.0f} 元，帳面預估淨損益 {h['net']:+,.0f} 元（{h['net_pct']:+.2f}%，已預扣賣出手續費與證交稅）")
    block = fh.firsthand_lines(f["name"], f["symbol"], f["material"], f["insti"], f["insider"], f["vol"])
    if f.get("margin"):
        block += "\n- 💳 融資融券：" + fh.margin_text(f["margin"])
    return "\n".join(lines) + "\n" + block


SYSTEM = (
    "你是嚴謹的台股盤後分析師，全程使用繁體中文（台灣慣用語）。只能使用使用者提供的數據，"
    "不得捏造任何價格、張數、新聞或公告；資料不足時直接說明。"
    "判斷明日買賣點時，官方重訊、三大法人買賣超、量能異動與內部人申報的權重高於一般新聞；"
    "發現「法人大買但無消息」「利多但法人大賣」或內部人申報賣股時要明確點破。"
    "所有價位必須引用提供的支撐、壓力、均線或停損參考數字。內容僅供研究參考，不構成投資建議。"
)


def build_prompt(facts: list[dict], date_text: str) -> str:
    body = "\n\n".join(f"### {f['name']}（{f['symbol']}）\n{fact_text(f)}" for f in facts)
    return f"""請根據以下 {date_text} 盤後資料，撰寫一封簡潔的「📊 台股盤後重點與明日買賣點戰報」。

{body}

【輸出要求】
- 只輸出 HTML 片段（不要 <html>、<head>、<body>，不要用 ``` 包起來），使用 <h3>、<p>、<ul>、<li>、<b>、<table>，可用 inline style。
- 第一段 <h3>📌 今日 3 大重點</h3>：用 3 個 <li> 濃縮全部股票最重要的變化（例如法人大買賣、爆量、重訊、內部人申報）。
- 若有任何背離或內部人申報，加一段 <h3>🚨 第一手情報警示</h3>；沒有就省略。
- 接著每檔一小段 <h3>名稱（代號）</h3>，各用 3～4 個 <li>：今日表現與籌碼、明日偏多／觀望／偏空判斷、
  明日買點（引用支撐或均線價位）、停損與止盈價位（引用停損參考與壓力價位）。
- 有「💼 我的真實持倉」的股票，第一個 <li> 必須是 <b>明日持倉建議：續抱／分批止盈／停損出場</b>（三選一），
  並依買入均價、帳面淨損益%、停損參考價與壓力價說明理由；跌破停損參考價時要明確建議停損，接近壓力且獲利時建議分批止盈。
- 上漲數字用紅色 {UP}、下跌用綠色 {DOWN}。全文精簡，手機一眼看完。
"""


def call_gemini(prompt: str) -> str | None:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        print("未設定 GEMINI_API_KEY，改寄純數據版戰報。")
        return None
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=key)
    models = list(dict.fromkeys([os.environ.get("GEMINI_MODEL", "").strip() or FALLBACK_MODELS[0], *FALLBACK_MODELS]))
    for m in models:
        for attempt in (1, 2):
            try:
                resp = client.models.generate_content(
                    model=m, contents=prompt,
                    config=types.GenerateContentConfig(system_instruction=SYSTEM, temperature=0.3))
                text = (resp.text or "").strip()
                text = re.sub(r"^```(?:html)?\s*|\s*```$", "", text)
                print(f"Gemini 完成（模型 {m}）")
                return text
            except Exception as e:  # noqa: BLE001
                print(f"Gemini {m} 第 {attempt} 次失敗：{e}")
                if attempt == 1:
                    time.sleep(3)
    return None


def _num(v, fmt="{:+,}") -> str:
    return "—" if v is None else fmt.format(v)


def _color(v) -> str:
    return UP if (v or 0) > 0 else DOWN if (v or 0) < 0 else "#616161"


def hold_cell(h: dict | None) -> str:
    if not h:
        return "—"
    return (f"💼 <span style='color:{_color(h['net'])}'>{h['net']:+,.0f}<br><small>{h['net_pct']:+.2f}%</small></span>"
            f"<br><small>{h['shares']:,} 股@{h['cost']:,.2f}</small>")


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
        ratio = _num(mg.get("ratio"), "{:.1f}%")
        td = "padding:4px 6px;border-bottom:1px solid #eee;text-align:right"
        rows.append(
            f"<tr><td style='{td};text-align:left'>{html.escape(f['name'])}<br><small>{f['symbol']}</small></td>"
            f"<td style='{td}'>{_num(v.get('price'), '{:,.2f}')}</td>"
            f"<td style='{td};color:{_color(v.get('pct'))}'>{_num(v.get('pct'), '{:+.2f}%')}</td>"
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


def build_email(facts: list[dict], ai_html: str | None, date_text: str, source: str, status: str) -> str:
    ai = ai_html or "<p>（本次未取得 AI 濃縮分析，以下為官方數據總表。）</p>"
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
{summary}
{ai}
<hr style="border:none;border-top:1px solid #e0e0e0;margin:20px 0">
{data_table(facts)}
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
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
        smtp.login(user, password)
        smtp.sendmail(user, [a.strip() for a in to.split(",")], msg.as_string())
    print(f"✅ 戰報已寄出至 {to}")


def main() -> None:
    data, email, error = load_cloud_portfolio()
    holds = cloud.holdings(data)
    # 雲端有資料：收藏的自選股 ＋ 持股（股數 > 0）合併去重，全部納入
    symbols = list(dict.fromkeys([*holds, *cloud.watchlist(data)]))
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
    print(status)
    print(f"巡檢清單：{', '.join(symbols)}")
    facts, traded_today = collect(symbols, holds)
    force = os.environ.get("FORCE_SEND", "").strip().lower() in ("1", "true", "yes")
    if not traded_today and not force:
        print("今天不是交易日（MIS 報價日期不是今天），略過寄信。手動測試請設定 FORCE_SEND=1。")
        return
    now = pd.Timestamp.now(tz=TZ)
    date_text = f"{now:%Y-%m-%d}（{'一二三四五六日'[now.weekday()]}）"
    ai_html = call_gemini(build_prompt(facts, date_text))
    body = build_email(facts, ai_html, date_text, source, status)
    send_mail(f"📊 台股盤後戰報 {pd.Timestamp.now(tz=TZ):%Y-%m-%d}｜{len(facts)} 檔重點與明日買賣點", body)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        print(f"❌ 執行失敗：{e}")
        sys.exit(1)
