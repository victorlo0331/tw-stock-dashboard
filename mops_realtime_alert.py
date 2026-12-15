"""🚨 持股重大訊息即時 Email 快報（GitHub Actions 每 15 分鐘執行；也可本機手動執行）。

流程：讀取 Supabase 雲端「💼 真實持倉」（股數 > 0）→ 抓上市＋上櫃當日重大訊息 → 只挑持股、且沒寄過的新重訊
→ Gemini 白話快評（失敗時有設定 ANTHROPIC_API_KEY 才改用 Claude，再失敗用本地關鍵字規則）→ 寄 Gmail → 記錄已寄指紋。

防重複寄信：每則重訊的指紋＝SHA-256（代號｜發言日期時間｜主旨）前 20 碼，只存指紋與時間（不含股票代號），
狀態檔 .alert_state/notified_mops.json 由工作流用 GitHub Actions cache 保存，**不提交到 repo**（repo 為公開，避免洩漏持股）。
首次執行（或 cache 遺失）時，發言時間早於 SEED_MINUTES 分鐘前的重訊一律標為已讀，只寄最近的新重訊，避免一次轟炸。

環境變數（金鑰一律從環境變數／GitHub Secrets 讀取，不寫死在程式碼中）：
- SUPABASE_URL／SUPABASE_KEY、PORTFOLIO_EMAIL：同每日戰報，讀取雲端真實持股
- WATCHLIST          雲端讀不到時的降級名單（逗號分隔；未設定用 2330.TW,2317.TW,2454.TW,0050.TW），信中會註明
- GEMINI_API_KEY     白話快評（選用）；ANTHROPIC_API_KEY：選用 Claude 備援（依用量計費）
- GMAIL_USER／GMAIL_APP_PASSWORD／MAIL_TO：寄件設定

參數：--test-latest  寄一封樣本信（取持股最新一則重訊；持股今天都沒有時取全市場最新一則），不讀寫狀態檔
      --dry-run      不寄信、不寫狀態檔，只印出會寄的內容
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import daily_alert as da  # 共用：雲端持股讀取、持倉損益、遮蔽版 log、Gmail 寄信
import firsthand as fh

fh.ms.DEFAULT_TIMEOUT = 15  # 排程不需秒開：官方端點 15 秒超時
STATE = Path(".alert_state/notified_mops.json")
SEED_MINUTES = 60      # 首次執行只寄最近 60 分鐘內的重訊
KEEP_DAYS = 7          # 指紋保留天數
MAX_PER_RUN = 10       # 單次最多處理幾則（避免異常時大量寄信）
GEMINI_MODELS = ["gemini-2.5-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite"]
CLAUDE_MODEL = da.CLAUDE_MODEL
TZ = ZoneInfo(fh.TZ)  # fh.TZ 是時區名稱字串
BULL = {"營收創新高": "營收創新高", "創新高": "創新高", "庫藏股": "庫藏股", "法說會|法人說明會": "法說會", "取得.*訂單": "取得訂單",
        "得標": "得標", "增加.*股利|配發.*股利|股利": "股利", "上修": "財測上修", "轉虧為盈": "轉虧為盈", "策略聯盟|合作": "策略合作"}
BEAR = {"處分": "處分資產", "減資": "減資", "注意": "列注意股", "處置": "列處置股", "全額交割": "全額交割", "虧損": "虧損",
        "下修": "財測下修", "停工|停產": "停工停產", "火災|爆炸|災害": "意外事故", "違約|跳票": "違約", "訴訟|裁罰|罰鍰": "訴訟裁罰",
        "下市|終止上市|終止上櫃": "下市", "背書保證|資金貸與": "背書保證／資金貸與", "董事.*辭任|總經理.*異動|財務主管.*異動": "經營層異動"}
ROUTINE = ("股東常會", "股東會", "董事會", "除權息", "更正", "補充", "澄清", "子公司")
SYSTEM = """你是台股持股重大訊息快評助理。只能根據提供的重訊主旨、符合條款與持倉數字判斷，不可捏造公告以外的內容或數字。
用繁體中文（台灣慣用語）輸出三行純文字（不要 Markdown 標題）：
第 1 行「📌 一句話白話翻譯：」用 25 歲上班族聽得懂的話說明這則公告在講什麼。
第 2 行「⚖️ 多空影響：」開頭寫「偏利多」「偏利空」或「中性例行公告」其一，接著一句理由。
第 3 行「🏷️ 標籤：」2～6 個字的事件類型（例如法說會、營收創新高、處分資產）。"""


def fingerprint(code: str, item: dict) -> str:
    pub = item.get("published")
    key = f"{code}|{pub.isoformat() if pub else ''}|{item.get('title', '')}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:20]


def load_state() -> dict | None:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as e:  # noqa: BLE001  狀態檔損毀：視同首次執行（只寄最近的新重訊）
        da.log(f"⚠️ 狀態檔讀取失敗（{type(e).__name__}），以首次執行處理")
        return None


def save_state(state: dict) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).isoformat()
    state["sent"] = {k: v for k, v in state.get("sent", {}).items() if v >= cutoff}
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def load_holdings() -> tuple[dict[str, dict], str]:
    """雲端真實持倉（股數 > 0）；讀不到時降級用 WATCHLIST／預設名單（沒有成本資料）。"""
    data, email, error = da.load_cloud_portfolio()
    holds = da.cloud.holdings(data) if data is not None else {}
    if holds:
        return holds, f"☁️ 已讀取雲端帳號的真實持倉（{len(holds)} 檔）"
    reason = error or "雲端沒有任何持股"
    syms = da.parse_watchlist(os.environ.get("WATCHLIST", "").strip() or None)
    return {s: {} for s in syms}, f"⚠️ {reason}，暫以{'WATCHLIST 變數' if os.environ.get('WATCHLIST') else '預設名單'}巡邏（{len(syms)} 檔）"


def local_review(title: str, clause: str) -> dict:
    """本地關鍵字規則：偏利多／偏利空／中性例行公告＋標籤。"""
    text = f"{title} {clause}"
    bull = [tag for pat, tag in BULL.items() if re.search(pat, text)]
    bear = [tag for pat, tag in BEAR.items() if re.search(pat, text)]
    if bear and len(bear) >= len(bull):
        tone, tag = "偏利空", bear[0]
    elif bull:
        tone, tag = "偏利多", bull[0]
    else:
        tone, tag = "中性例行公告", next((r for r in ROUTINE if r in text), "一般公告")
    plain = re.sub(r"^(本公司|公告本公司|代子公司\S*?公告)", "", title).strip("：: ") or title
    why = {"偏利多": f"公告內容涉及「{tag}」，通常被市場視為正面訊號",
           "偏利空": f"公告內容涉及「{tag}」，通常需要提高警覺",
           "中性例行公告": "屬於例行或程序性公告，對股價影響通常有限"}[tone]
    return {"plain": f"公司發布：{plain}", "tone": tone, "why": why, "tag": tag, "how": "本地關鍵字規則"}


def _parse_ai(text: str) -> dict | None:
    def grab(label):
        m = re.search(label + r"[：:]\s*(.+)", text)
        return m.group(1).strip() if m else ""
    plain, impact, tag = grab("一句話白話翻譯"), grab("多空影響"), grab("標籤")
    tone = next((t for t in ("偏利多", "偏利空", "中性例行公告") if impact.startswith(t)), None)
    if not plain or not tone:
        return None
    return {"plain": plain, "tone": tone, "why": impact[len(tone):].lstrip("，,：: ") or impact, "tag": tag[:12] or "重大訊息"}


def ai_review(prompt: str) -> dict | None:
    """Gemini（多模型輪換）→ 有設定 ANTHROPIC_API_KEY 才用 Claude；都失敗回傳 None。"""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        try:
            from google import genai
            from google.genai import types
            client = genai.Client(api_key=key)
            for m in GEMINI_MODELS:
                try:
                    resp = client.models.generate_content(
                        model=m, contents=prompt,
                        config=types.GenerateContentConfig(system_instruction=SYSTEM, temperature=0.2))
                    if r := _parse_ai(resp.text or ""):
                        return {**r, "how": m}
                except Exception as e:  # noqa: BLE001
                    da.log(f"Gemini {m} 失敗：{type(e).__name__}")
        except Exception as e:  # noqa: BLE001
            da.log(f"Gemini 初始化失敗：{type(e).__name__}")
    if os.environ.get("ANTHROPIC_API_KEY", "").strip():
        try:
            import anthropic
            client = anthropic.Anthropic(timeout=60, max_retries=1)
            msg = client.messages.create(model=CLAUDE_MODEL, max_tokens=600, system=SYSTEM,
                                         messages=[{"role": "user", "content": prompt}])
            text = "".join(b.text for b in msg.content if b.type == "text")
            if r := _parse_ai(text):
                return {**r, "how": CLAUDE_MODEL}
        except Exception as e:  # noqa: BLE001
            da.log(f"Claude 備援失敗：{type(e).__name__}")
    return None


def review(sym: str, name: str, item: dict, hold: dict, price: float | None) -> dict:
    pos = ""
    if hold.get("shares") and price:
        p = da.position_pnl(sym, hold["shares"], hold["cost"], price)
        pos = f"持有 {hold['shares']:,} 股、均價 {hold['cost']:,.2f}、現價 {price:,.2f}、預估淨損益 {p['net']:+,.0f} 元（{p['net_pct']:+.2f}%）"
    prompt = (f"股票：{name}（{sym}）\n重訊主旨：{item['title']}\n符合條款：{item.get('clause') or '未揭露'}\n"
              f"持倉：{pos or '未提供'}")
    return ai_review(prompt) or local_review(item["title"], item.get("clause") or "")


def build_mail(events: list[dict], source: str) -> tuple[str, str]:
    first = events[0]
    tag = f"{first['r']['tone']}／{first['r']['tag']}"
    head = f"{first['name']}({first['sym'].split('.')[0]})"
    subject = (f"🚨【持股重訊快報】{head} 發布最新重大訊息（{tag}）" if len(events) == 1
               else f"🚨【持股重訊快報】{head} 等 {len(events)} 則最新重大訊息（{tag}）")
    color = {"偏利多": "#d32f2f", "偏利空": "#2e7d32", "中性例行公告": "#757575"}
    cards = []
    for e in events:
        r, h, it = e["r"], e["hold"], e["item"]
        when = f"{it['published']:%Y-%m-%d %H:%M}" if it.get("published") else "今日"
        if h.get("shares") and e["price"]:
            p = da.position_pnl(e["sym"], h["shares"], h["cost"], e["price"])
            pos = (f"持有 <b>{h['shares']:,} 股（{h['shares'] / 1000:g} 張）</b>、均價 {h['cost']:,.2f} 元、現價 {e['price']:,.2f} 元，"
                   f"預估淨損益 <b style='color:{da._color(p['net'])}'>{p['net']:+,.0f} 元（{p['net_pct']:+.2f}%）</b>"
                   "（已預扣牌告手續費與證交稅）")
        elif h.get("shares"):
            pos = f"持有 {h['shares']:,} 股、均價 {h['cost']:,.2f} 元（暫時抓不到現價）"
        else:
            pos = "降級名單（雲端讀不到持倉，無成本資料）"
        cards.append(f"""<div style="border:1px solid #e0e0e0;border-left:5px solid {color[r['tone']]};border-radius:6px;padding:10px 14px;margin:12px 0">
<h3 style="margin:0 0 6px">{html.escape(e['name'])}（{html.escape(e['sym'])}）</h3>
<p style="margin:4px 0"><b>📌 一句話白話翻譯：</b>{html.escape(r['plain'])}</p>
<p style="margin:4px 0"><b>⚖️ 多空影響快評：</b><b style="color:{color[r['tone']]}">{html.escape(r['tone'])}</b>（{html.escape(r['tag'])}）— {html.escape(r['why'])}</p>
<p style="margin:4px 0"><b>💼 持倉對照：</b>{pos}</p>
<p style="margin:4px 0;font-size:13px;color:#616161"><b>📋 官方重訊完整主旨：</b>{html.escape(it['title'])}<br>
發布時間：{when}｜符合條款：{html.escape(it.get('clause') or '未揭露')}｜快評來源：{html.escape(r['how'])}</p></div>""")
    body = f"""<div style="font-family:-apple-system,'Microsoft JhengHei',sans-serif;max-width:680px;margin:auto;color:#212121">
<h2 style="margin-bottom:4px">🚨 持股重大訊息快報</h2>
<p style="font-size:12px;color:#757575;margin:0">{html.escape(source)}</p>
{''.join(cards)}
<p style="color:#9e9e9e;font-size:12px">資料來源：證交所／櫃買中心當日重大訊息 OpenAPI（t187ap04_L、mopsfin_t187ap04_O）。
本快報由 GitHub Actions 每 15 分鐘巡邏一次，送達時間受官方更新與 GitHub 排程影響，不保證即時；同一則重訊只會寄一次。
快評僅供參考，不構成投資建議。</p></div>"""
    return subject, body


def main(test_latest: bool = False, dry_run: bool = False) -> None:
    holds, source = load_holdings()
    da.log(source)
    material, errors = fh.fetch_material()
    for err in errors:
        da.log(f"⚠️ {err} 讀取失敗")
    if errors and not material:
        raise SystemExit(1)  # 兩個市場都讀不到：亮紅燈，但不寄信（下一班會再試）
    now = datetime.now(TZ)
    state = None if test_latest else load_state()
    seeding = state is None and not test_latest
    state = state or {"sent": {}}
    found = []
    for sym, hold in holds.items():
        for it in material.get(sym.split(".")[0], []):
            fp = fingerprint(sym.split(".")[0], it)
            if not test_latest and fp in state["sent"]:
                continue
            found.append((sym, hold, it, fp))
    if test_latest:
        found.sort(key=lambda x: x[2].get("published") or now, reverse=True)
        if not found:  # 持股今天沒有重訊：取全市場最新一則當樣本
            allx = [(f"{c}.TW", {}, it, "") for c, items in material.items() for it in items[:1]]
            found = sorted(allx, key=lambda x: x[2].get("published") or now, reverse=True)[:1]
        found = found[:1]
    elif seeding:
        recent = now - timedelta(minutes=SEED_MINUTES)
        for sym, hold, it, fp in [f for f in found if (f[2].get("published") or now) < recent]:
            state["sent"][fp] = now.isoformat()  # 首次執行：舊重訊標為已讀
        found = [f for f in found if (f[2].get("published") or now) >= recent]
        da.log("首次執行（或狀態 cache 遺失）：較早的重訊已標為已讀")
    found = found[:MAX_PER_RUN]
    da.log(f"新重訊 {len(found)} 則")
    if not found:
        if not test_latest and not dry_run:
            save_state(state)
        return
    quotes = {}
    try:
        quotes = fh.fetch_mis(tuple(dict.fromkeys(f[0] for f in found)))
    except Exception as e:  # noqa: BLE001
        da.log(f"MIS 報價讀取失敗：{type(e).__name__}")
    events = []
    for sym, hold, it, fp in found:
        q = quotes.get(sym) or {}
        name = q.get("name") or sym.split(".")[0]
        events.append({"sym": sym, "name": name, "hold": hold, "item": it, "fp": fp, "price": q.get("price"),
                       "r": review(sym, name, it, hold, q.get("price"))})
    subject, body = build_mail(events, source + ("｜🧪 樣本測試信" if test_latest else ""))
    if dry_run:
        print(subject)
        print(re.sub(r"[ \t]*\n\s*", "\n", html.unescape(re.sub(r"<[^>]+>", " ", body))))
        return
    da.send_mail(subject, body)
    if not test_latest:
        for e in events:
            state["sent"][e["fp"]] = now.isoformat()  # 寄出成功才記錄，失敗下一班會重寄
        save_state(state)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="持股重大訊息即時 Email 快報")
    parser.add_argument("--test-latest", action="store_true", help="寄一封樣本信（不讀寫狀態檔）")
    parser.add_argument("--dry-run", action="store_true", help="不寄信、不寫狀態檔")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        main(args.test_latest, args.dry_run)
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        da.log(f"❌ 執行失敗：{type(e).__name__}: {e}")
        sys.exit(1)
