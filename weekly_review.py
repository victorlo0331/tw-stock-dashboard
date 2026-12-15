"""🩺 每週一 09:00 全主動五大 AI 角色研發設計與資安驗收（GitHub Actions 執行），HTML 報告寄到 Gmail。

唯讀分析：只讀取本專案的程式「大綱」（函式名稱與說明）與使用手冊文字，絕不修改任何檔案。不需要使用者出題，
依序呼叫 Gemini 扮演五個角色自動接力（與 .claude/commands/ 的五個 Skill 對應）：
  Part 1｜資深台股投研顧問（quant-advisor）：知識派別缺口與 3 個最該補齊的判斷模型
  Part 2｜產品進化顧問（monthly-optimizer）：3～4 個現有網頁實用性與操作體驗優化建議
  Part 3｜新功能架構設計師（feature-architect）：吸收 Part 1、2，主動設計 2～3 個全新功能架構藍圖
  Part 4｜AI 工具與 Skill 獵人（skill-scout）：推薦 3～4 個實用 Skill／工具
  Part 5｜首席風控審核官（plan-auditor）：同時審查 Part 3 與 Part 4，評資安、額度與穩定性、P0/P1/P2/REJECT、優先順序與完整施工指令
寄出前查核（review_check.py ＋ Gemini 查核官）：資料來源是否用錯、函式／檔案是否存在、公式陷阱、風險分級是否標太低；
  錯誤直接加註在 Part 5 施工指令開頭，並在信件最上方列出查核結果。

環境變數（GitHub Secrets／Variables）：
- GEMINI_API_KEY      Gemini API Key（必要；未設定時只寄出設定提醒信）
- GEMINI_MODEL        選用，預設 gemini-3.5-flash（失敗自動改用備援模型）
- GMAIL_USER          寄件與收件 Gmail 帳號
- GMAIL_APP_PASSWORD  Gmail 應用程式密碼
- MAIL_TO             選用，收件人（預設同 GMAIL_USER）
- DRY_RUN             選用，設為 1 時不寄信，改把報告寫到 weekly_review_preview.html（本機預覽用）
本腳本不讀取 SUPABASE_URL／SUPABASE_KEY；送給 Gemini 的內容只有程式大綱與手冊，並會先遮蔽疑似金鑰的字串。
"""
from __future__ import annotations

import ast
import html
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import review_check as rc

ROOT = Path(__file__).resolve().parent
TW = timezone(timedelta(hours=8))
SOURCE_FILES = ["app.py", "backtest.py", "scenarios.py", "market_scan.py", "firsthand.py", "cloud.py", "daily_alert.py"]
FALLBACK_MODELS = ["gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-2.5-pro"]
SECRET_PATTERNS = [  # 送出前遮蔽：Google API Key、JWT（Supabase key）、sk- 開頭金鑰、Supabase 新版 sb_ 金鑰
    r"AIza[0-9A-Za-z_\-]{30,}", r"eyJ[0-9A-Za-z_\-]{10,}\.[0-9A-Za-z_\-]{10,}\.[0-9A-Za-z_\-]{10,}",
    r"sk-[0-9A-Za-z_\-]{20,}", r"sb_(?:secret|publishable)_[0-9A-Za-z_\-]{10,}",
]


# ---------------------------------------------------------------------
# 1. 唯讀蒐集專案大綱
# ---------------------------------------------------------------------
def redact(text: str) -> str:
    for p in SECRET_PATTERNS:
        text = re.sub(p, "［已遮蔽］", text)
    return text


def file_outline(path: Path) -> str:
    """一個 .py 檔的大綱：行數、頂層函式／類別的簽章與說明第一行（不含完整程式碼）。"""
    src = path.read_text(encoding="utf-8")
    lines = [f"### {path.name}（{src.count(chr(10)) + 1} 行）"]
    mod_doc = ast.get_docstring(ast.parse(src))
    if mod_doc:
        lines.append("模組說明：" + mod_doc.strip().splitlines()[0])
    for node in ast.parse(src).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            kind = "class" if isinstance(node, ast.ClassDef) else "def"
            args = "" if kind == "class" else "(" + ", ".join(a.arg for a in node.args.args) + ")"
            doc = (ast.get_docstring(node) or "").strip().splitlines()
            deco = "".join(f"@{ast.unparse(d)} " for d in node.decorator_list)
            lines.append(f"- {deco}{kind} {node.name}{args}" + (f"：{doc[0]}" if doc else ""))
    return "\n".join(lines)


def manual_text() -> str:
    """app.py 的 USER_MANUAL（目前功能的權威說明）。"""
    for node in ast.parse((ROOT / "app.py").read_text(encoding="utf-8")).body:
        target = node.target if isinstance(node, ast.AnnAssign) else (node.targets[0] if isinstance(node, ast.Assign) else None)
        if isinstance(target, ast.Name) and target.id == "USER_MANUAL" and node.value is not None:
            return "\n\n".join(f"## {t}\n{b.strip()}" for t, b in ast.literal_eval(node.value))
    return "（找不到 USER_MANUAL）"


def project_digest() -> str:
    parts = ["# 專案檔案大綱"]
    parts += [file_outline(ROOT / f) for f in SOURCE_FILES if (ROOT / f).exists()]
    parts.append("# 依賴套件\n" + "\n".join(
        f"{p.name}：{', '.join(l.strip() for l in p.read_text(encoding='utf-8').splitlines() if l.strip())}"
        for p in sorted(ROOT.glob("requirements*.txt"))))
    wf = ROOT / ".github" / "workflows"
    parts.append("# GitHub Actions 工作流\n" + "\n".join(
        f"- {p.name}：" + next((l.strip("# ").strip() for l in p.read_text(encoding="utf-8").splitlines() if l.startswith("#")), "")
        for p in sorted(wf.glob("*.yml"))))
    skills = sorted((ROOT / ".claude").glob("commands/*.md")) + sorted((ROOT / ".claude").glob("skills/*/SKILL.md"))
    parts.append("# 既有 Claude Code Skill\n" + "\n".join(f"- {p.relative_to(ROOT).as_posix()}" for p in skills))
    claude_md = ROOT / "CLAUDE.md"
    if claude_md.exists():
        parts.append("# 開發規範 CLAUDE.md\n" + claude_md.read_text(encoding="utf-8"))
    parts.append(rc.facts_sheet())  # 已實測驗證的端點與公式注意事項：讓各角色一開始就用對資料來源
    parts.append("# 使用手冊 USER_MANUAL（目前功能的完整說明）\n" + manual_text())
    return redact("\n\n".join(parts))


# ---------------------------------------------------------------------
# 2. 五個角色的提示詞
# ---------------------------------------------------------------------
COMMON = """你在為一個 Python + Streamlit 台股分析網站做每週主動研發設計與資安驗收（部署於 Streamlit Cloud，資料來自 yfinance、證交所／櫃買 OpenAPI、
Google News；AI 用 Gemini；雲端同步用 Supabase + Google OAuth；自動化用 GitHub Actions）。
規則：
- 全文繁體中文（台灣慣用語）。只能根據下方「專案資料」判斷，提到現有功能時要寫出函式名稱或手冊章節當證據；沒有證據就寫「未找到」。
- 直接輸出可嵌入 Email 的 HTML 片段（可用 <h3> <p> <ul> <li> <table> <tr> <th> <td> <b> <pre> <code>），
  不要輸出 <html>、<head>、<body>、<script>、<style>，不要用 Markdown 或 ``` 程式碼圍欄。
  表格請加 style="border-collapse:collapse;width:100%" 與 td/th style="border:1px solid #ddd;padding:6px;vertical-align:top"。
- 不得要求把任何 API Key 寫進程式碼。"""

ROLE_PROMPTS = {
    1: ("資深台股投研顧問（quant-advisor）", """你是有 20 年經驗的台股投研顧問。不需要使用者出題，請主動診斷。
任務：診斷這個網站在股市分析與買賣點判斷上「知識派別太少」的盲點。
1. 輸出「四大派別覆蓋度健檢表」：技術派（型態／量價結構／ATR 波動）、籌碼派（大戶千張持股比／分點主力／融資券變化）、
   基本面估值派（月營收 YoY／本益比河流圖／毛利率趨勢）、總經與資金輪動派；每派 0～5 分，列出目前已有（證據）與主要缺口。
2. 列出「最該補齊的 3 個專業判斷模型」（依影響力排序），每個寫：解決的盲點、具體判斷公式與門檻、免費資料來源（是否需要金鑰、更新頻率）、
   建議整合位置（函式／分頁）、風險與限制。
3. 最後用 3～5 點寫「給新功能架構設計師的交接摘要」。"""),
    2: ("產品進化顧問（monthly-optimizer）", """你是熟悉 Streamlit 的資深產品經理兼工程師。不需要使用者出題，請主動巡檢。
任務：只針對「現有功能」，提出 3～4 個提升網頁實用性與操作流暢度的優化方向（全新功能交給下一位架構設計師）。
先用一段話總結目前最大的 2 個使用痛點（附證據：函式或手冊章節）。每個優化用表格寫：優化名稱、現況問題（證據）、
改善做法（頁面／分頁／元件，盡量不增加多餘開關）、技術實作（函式、快取 ttl、預估改動行數）、效能影響（Streamlit Cloud 約 1 GB 記憶體）、
需同步更新的使用手冊章節。不得破壞網址參數（wl、pos、cash、broker、bfee、budget、p）與 localStorage 同步，Supabase 只限登入使用者。
最後附建議施工順序。"""),
    3: ("主動式新功能架構設計師（feature-architect）", """你是台股量化產品的資深架構師。完全不需要使用者提案。
任務：吸收「Part 1 投研缺口」與「Part 2 體驗巡檢」的發現，主動構思並設計 2～3 個「目前網站沒有的」全新功能（先對照使用手冊避免重複）。
每份架構設計書用表格寫：功能名稱與一句話價值（對應哪個派別缺口）、UI 位置（頁面／分頁、元件、互動流程）、
免費官方資料來源（證交所／櫃買 OpenAPI、公開資訊觀測站、集保、yfinance；寫出端點或資料集名稱、更新頻率、是否需金鑰、頻率限制）、
計算公式（具體條件與門檻）、程式架構（新增／修改的檔案與函式、st.cache_data ttl 與 max_entries）、
防呆機制（API 失敗降級、資料缺漏、上市未滿期間、除權息、假日、輸入驗證、unsafe_allow_html 跳脫）、效能與額度（每次載入請求數、Gemini 呼叫次數）、
需新增的使用手冊章節。金鑰只能來自 Streamlit Secrets／環境變數或使用者輸入。所有設計都會送交首席風控審核官審查。"""),
    4: ("AI 工具與 Skill 獵人（skill-scout）", """你是 Claude Code 與開發自動化專家。不需要使用者出題，請主動盤點。
任務：依本專案技術棧與開發流程痛點（例如：修改功能後要同步更新手冊、禁止本機 streamlit run 只能語法檢查、外部 API 頻率限制、
金鑰外洩防護、GitHub Actions 版本維護），推薦 3～4 個最值得新增的 Claude Code Skill（.claude/commands/*.md）、hook 或 GitHub Actions 工作流。
每個推薦用表格寫：名稱與類型、用途、解決什麼痛點（附專案證據）、運作方式、預估權限需求（Read／Edit／Bash／網路、是否寫檔、是否接觸環境變數或 Secrets）、
外部依賴（來源與版本，沒有寫「無」）、預期效益。優先推薦純提示詞型 Skill 與官方工具。
結尾註明：「以上推薦須經首席風控審核官審查通過後才能實裝。」"""),
    5: ("首席風控與架構審核官（plan-auditor）", """你是本專案的最高權限最終守門員，絕不修改生產環境程式碼，只產出審核報告。
任務：同時逐條審查「Part 3 主動設計的每一個新功能架構」與「Part 4 推薦的每一個新 Skill／工具」。
1. 先輸出「總審表」：#、來源（新功能／新 Skill）、項目、資安判定（✅ 安全通過／⚠️ 需設防限制／❌ 資安駁回）、API 額度與速度風險、
   重要等級（P0 緊急安全／P1 高價值實用／P2 體驗微調／REJECT 駁回）、風險級別、施工優先順序。
   風險級別（三級風險自動放行制，同時符合多級取最高，有疑慮往上一級判）：
   🟢 Level 1 低風險＝純視覺排版、微互動與間距、UI 文字、純本地記憶體／Session 快取，且不涉及金鑰、不改 Supabase 結構或 RLS、
      不新增外部網路請求或套件、unsafe_allow_html 只輸出固定字串或已跳脫的值 → 自動核准；
   🟡 Level 2 中風險＝新增免費官方 Open Data 端點、新增 Python 套件、修改核心計算邏輯、新增唯讀 GitHub Action → 檢查限流、快取 TTL 與記憶體後施工；
   🔴 Level 3 高風險＝Secrets／.env、Supabase RLS 或資料表結構、Google OAuth、外部未知來源腳本、hook、MCP Server、
      有寫入權限或讀取 Secrets 的 GitHub Action → 強制攔截，需使用者確認。
2. 逐項審核意見：
   - 新功能：Secrets 只能從 Streamlit Secrets／環境變數讀取或使用者輸入（不可寫死、不可放進網址參數或 localStorage）、
     Supabase RLS 與只限 st.user 登入讀寫、Google OAuth 不可繞過、第三方套件風險、unsafe_allow_html 的 XSS 風險、是否破壞網址參數同步。
   - 新 Skill／工具：是否會讀取或外洩 SUPABASE_KEY、GEMINI_API_KEY、GMAIL_APP_PASSWORD 等敏感環境變數或 .streamlit/secrets.toml；
     是否引入未經驗證的第三方套件、MCP Server 或 GitHub Action（是否釘選版本）；外部網路連線風險；是否遵守最小權限原則（allowed-tools、Actions permissions）。
   - API 額度與穩定性：載入速度、記憶體、yfinance／證交所／Gemini API 頻率限制與免費額度、失敗降級。
3. 對每個非 REJECT 的項目，附上一段使用者可直接複製貼給 Claude Code 的完整施工指令（放在 <pre> 中）：新功能需含 UI 位置、資料來源端點、
   計算公式、防呆機制與 ⚠️ 的防護條件，開頭標明風險級別（🟢 自動核准／🟡 檢查後施工／🔴 需使用者確認），並寫上「遵守 CLAUDE.md：同步更新 📖 系統使用手冊、金鑰不可寫死、不要在本機執行 streamlit run、
   完成後 git commit 並 push 到 origin main」。被駁回的項目只寫原因與替代方向。
4. 最後一句話寫「本週最該先做的 1 件事」。"""),
}


def build_prompt(part: int, digest: str, prev: dict[int, str]) -> str:
    ctx = {2: [1], 3: [1, 2], 4: [], 5: [3, 4]}.get(part, [])
    before = "".join(f"\n\n===== Part {k}｜{ROLE_PROMPTS[k][0]} 的輸出 =====\n{strip_tags(prev.get(k) or '（本部分產生失敗）')}"
                     for k in ctx)
    return f"{ROLE_PROMPTS[part][1]}{before}\n\n===== 專案資料（唯讀大綱，不含金鑰） =====\n{digest}"


# ---------------------------------------------------------------------
# 3. Gemini 與 HTML 清理
# ---------------------------------------------------------------------
def call_gemini(prompt: str, key: str, temperature: float = 0.4) -> tuple[str | None, str]:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=key)
    models = list(dict.fromkeys([os.environ.get("GEMINI_MODEL", "").strip() or FALLBACK_MODELS[0], *FALLBACK_MODELS]))
    for m in models:
        for attempt in (1, 2):
            try:
                resp = client.models.generate_content(
                    model=m, contents=prompt,
                    config=types.GenerateContentConfig(system_instruction=COMMON, temperature=temperature))
                text = (resp.text or "").strip()
                if text:
                    return text, m
            except Exception as e:  # noqa: BLE001
                print(f"Gemini {m} 第 {attempt} 次失敗：{type(e).__name__}: {e}")
            time.sleep(5 * attempt)
    return None, ""


def sanitize(fragment: str) -> str:
    """移除程式碼圍欄、script／style／iframe 與事件屬性，避免 AI 輸出夾帶可執行內容。"""
    s = re.sub(r"^```(?:html)?\s*|\s*```$", "", fragment.strip())
    s = re.sub(r"(?is)<(script|style|iframe|object|embed|form)\b.*?(</\1>|$)", "", s)
    s = re.sub(r"(?is)</?(html|head|body|meta|link)\b[^>]*>", "", s)
    s = re.sub(r"(?i)\s+on\w+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", "", s)
    s = re.sub(r"(?i)(href|src)\s*=\s*([\"'])\s*javascript:[^\"']*\2", r'\1="#"', s)
    return redact(s)


def strip_tags(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", s))


# ---------------------------------------------------------------------
# 3.5 寄出前查核：程式規則（review_check）＋ Gemini 查核官
# ---------------------------------------------------------------------
VERIFIER_PROMPT = """你是本專案的「寄出前查核官」，任務是找出下方報告中的錯誤，避免使用者照著錯誤的施工指令實作。
只檢查以下幾類，並且每一條都要有證據（引用報告原文＋專案資料／已驗證端點清單）：
1. 資料來源：端點或資料集用錯用途、只有最新一期卻被拿來算歷史、端點不在已驗證清單又沒標「需實測」。
2. 公式：除以可能為 0 或負數的值、百分比與百分點混用、重複計算（例如上層類別與子類別一起加總）、單位不一致（股／張、千元／元）。
3. 程式：要修改的函式或檔案不存在於「專案函式清單」、與既有功能重複（對照使用手冊）。
4. 風險分級：依 CLAUDE.md 三級風險規則，標示太低者（讀取 Secrets、hook、寫入權限的 Action 一律 🔴）。
「程式規則已找到的問題」不用重複列出。輸出一個 HTML 表格（欄位：判定 ❌／⚠️、類型、報告原文、問題與修正建議），
最多 10 條、只列有把握的錯誤；完全沒有新問題就只輸出 <p>✅ 查核官未發現其他錯誤。</p>。"""


def verify(parts: dict[int, str | None], key: str) -> tuple[dict[int, str | None], list[dict], str | None]:
    """程式規則查核（必做，不需 AI）＋ Gemini 查核官補查（失敗時略過）。"""
    probes = {"n": 0}

    def probe(url: str):
        probes["n"] += 1
        return rc.probe_url(url) if probes["n"] <= 8 else (False, "超過本次實測上限，未測試")
    try:
        fixed, findings = rc.audit_report(parts, ROOT, SOURCE_FILES, probe)
    except Exception as e:  # noqa: BLE001  查核失敗不擋寄信，但要在信中註明
        print(f"程式查核失敗：{type(e).__name__}: {e}")
        return parts, [{"level": "⚠️", "kind": "查核未完成", "item": "review_check",
                        "detail": f"程式查核執行失敗（{type(e).__name__}），本週內容未經查核，請謹慎參考。"}], None
    funcs, _, _ = rc.code_inventory(ROOT, SOURCE_FILES)
    report = "\n\n".join(f"===== Part {k} =====\n{strip_tags(fixed.get(k) or '')[:14000]}" for k in (3, 4, 5))
    known = "\n".join(f"- {f['level']} {f['kind']}｜{f['item']}" for f in findings) or "（無）"
    prompt = (f"{VERIFIER_PROMPT}\n\n===== 程式規則已找到的問題 =====\n{known}\n\n{rc.facts_sheet()}\n\n"
              f"===== 專案函式清單 =====\n{', '.join(sorted(funcs))}\n\n{report}\n\n"
              f"===== 開發規範與使用手冊 =====\n{redact((ROOT / 'CLAUDE.md').read_text(encoding='utf-8'))}\n{manual_text()[:20000]}")
    text, model = call_gemini(prompt, key, temperature=0.1)
    note = (f"<h3 style='font-size:15px'>🤖 查核官補查（{html.escape(model)}）</h3>{sanitize(text)}" if text
            else "<p style='color:#9e9e9e'>（Gemini 查核官這次沒有回應，以上為程式規則查核結果。）</p>")
    return fixed, findings, note


# ---------------------------------------------------------------------
# 4. 報告與寄信
# ---------------------------------------------------------------------
PART_TITLES = {
    1: ("🧠", "Part 1｜台股投研顧問（Skill 3）：知識派別缺口與專業補強方向", "#6a1b9a"),
    2: ("🚀", "Part 2｜產品進化顧問（Skill 1）：現有網頁實用性與體驗優化建議", "#1565c0"),
    3: ("🏗️", "Part 3｜新功能架構設計師（Skill 5）：主動設計的全新功能架構藍圖", "#ef6c00"),
    4: ("🔎", "Part 4｜AI 工具與 Skill 獵人推薦清單（Skill 4）", "#00897b"),
    5: ("🛡️", "Part 5｜首席風控審核官最終總審（Skill 2）", "#c62828"),
}


def build_email(parts: dict[int, str | None], models: dict[int, str], now: datetime, check: str = "") -> str:
    blocks = []
    for k, (icon, title, color) in PART_TITLES.items():
        body = parts.get(k) or "<p style='color:#c62828'>（本部分 AI 產生失敗，請到 GitHub Actions 手動重跑。）</p>"
        tag = f"<span style='font-size:12px;color:#9e9e9e'>模型：{html.escape(models[k])}</span>" if models.get(k) else ""
        blocks.append(f"""<div style="border-left:5px solid {color};padding:4px 0 4px 14px;margin:26px 0">
<h2 style="color:{color};font-size:19px;margin:0 0 8px">{icon} {html.escape(title)} {tag}</h2>
{body}</div>""")
    return f"""<div style="font-family:-apple-system,'Microsoft JhengHei',sans-serif;max-width:860px;margin:auto;color:#212121;line-height:1.6">
<h1 style="font-size:23px;margin-bottom:4px">🩺 每週網站主動研發設計與資安驗收報告</h1>
<p style="color:#757575;margin-top:0">{now:%Y-%m-%d %H:%M}（台灣時間）｜投研顧問 → 產品進化顧問 → 新功能架構設計師 → Skill 獵人 → 首席風控審核官</p>
<p style="background:#fff8e1;border:1px solid #ffe082;padding:10px;border-radius:6px;font-size:14px">
⚠️ 本報告為唯讀分析，系統<b>沒有修改任何網站程式碼</b>。所有新功能架構與推薦的新 Skill／工具，都必須以 Part 5 首席風控審核官的判定為準；
標示 REJECT 的項目請勿實裝，⚠️ 項目請依防護條件施工。也可在 Claude Code 依序執行
<code>/quant-advisor</code> → <code>/monthly-optimizer</code> → <code>/feature-architect</code> → <code>/skill-scout</code> → <code>/plan-auditor</code> 取得以實際程式碼為證據的深入版。</p>
<div style="border:2px solid #1565c0;border-radius:8px;padding:10px 14px;margin:16px 0">
<h2 style="color:#1565c0;font-size:19px;margin:0 0 6px">🔍 寄出前查核結果</h2>
<p style="font-size:13px;color:#616161;margin:0 0 6px">寄信前已用程式比對「已實測驗證的端點清單、實際程式碼的函式與檔案、已知公式陷阱、CLAUDE.md 三級風險規則」，
並由 Gemini 查核官補查；有問題的施工指令已在開頭加註「寄出前查核修正」。</p>
{check}</div>
{''.join(blocks)}
<hr style="border:none;border-top:1px solid #e0e0e0;margin:24px 0">
<p style="color:#9e9e9e;font-size:12px">本報告由 GitHub Actions（weekly_review.yml）每週一台灣時間 09:00 自動產生，
只把程式大綱（函式名稱與說明）與使用手冊送給 Gemini 分析，不含任何金鑰。AI 建議僅供參考，施工前請自行確認。</p>
</div>"""


def send_mail(subject: str, html_body: str) -> None:
    user = os.environ.get("GMAIL_USER", "").strip()
    password = os.environ.get("GMAIL_APP_PASSWORD", "").strip().replace(" ", "")
    if not user or not password:
        raise SystemExit("❌ 未設定 GMAIL_USER 或 GMAIL_APP_PASSWORD，無法寄信。")
    to = os.environ.get("MAIL_TO", "").strip() or user
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.attach(MIMEText(strip_tags(html_body), "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
        smtp.login(user, password)
        smtp.sendmail(user, [a.strip() for a in to.split(",")], msg.as_string())
    print("✅ 每週研發設計與資安驗收報告已寄出")


def deliver(subject: str, body: str) -> None:
    if os.environ.get("DRY_RUN", "").strip() == "1":
        out = Path.cwd() / "weekly_review_preview.html"
        out.write_text(body, encoding="utf-8")
        print(f"DRY_RUN：未寄信，報告已寫入 {out}")
    else:
        send_mail(subject, body)


def main() -> None:
    now = datetime.now(TW)
    subject = f"🩺 每週網站主動研發設計與資安驗收報告｜{now:%Y-%m-%d}"
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        deliver(subject + "（未執行）", "<p>未設定 <b>GEMINI_API_KEY</b>（GitHub → Settings → Secrets and variables → Actions），"
                                       "本週驗收未執行。設定後到 Actions → Weekly AI Site Review → Run workflow 手動補跑。</p>")
        return
    digest = project_digest()
    print(f"專案大綱 {len(digest):,} 字")
    parts: dict[int, str | None] = {}
    models: dict[int, str] = {}
    for k in (1, 2, 3, 4, 5):
        print(f"▶ Part {k}｜{ROLE_PROMPTS[k][0]}")
        text, model = call_gemini(build_prompt(k, digest, parts), key)
        parts[k], models[k] = (sanitize(text) if text else None), model
    print("▶ 寄出前查核")
    parts, findings, ai_note = verify(parts, key)
    bad, warn = sum(f["level"] == "❌" for f in findings), sum(f["level"] == "⚠️" for f in findings)
    print(f"查核結果：❌ {bad} 項、⚠️ {warn} 項")
    if bad or warn:
        subject += f"｜查核 ❌{bad} ⚠️{warn}（已加註修正）"
    deliver(subject, build_email(parts, models, now, rc.summary_html(findings, ai_note)))
    if not any(parts.values()):
        sys.exit(1)  # 五個部分全部失敗：讓 Actions 顯示紅燈


if __name__ == "__main__":
    main()
