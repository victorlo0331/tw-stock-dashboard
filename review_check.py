"""🔍 每週驗收報告「寄出前查核」：在 weekly_review.py 寄信前，用程式逐條檢查 AI 五個角色的輸出是否正確。

1. 資料來源：報告提到的官方端點／資料集，對照「已實測驗證的端點清單」（VERIFIED_SOURCES，含常見誤用）與程式中實際使用的網址；
   不在清單內、且屬於官方網域的網址，實際連線測試一次（只連 OFFICIAL_HOSTS，不帶任何金鑰或自訂標頭）。
2. 函式與檔案：報告說要修改的函式／檔案，是否真的存在於程式碼中（新增的函式會標示「程式中尚無」供人工確認）。
3. 風險分級：首席風控官施工指令標示的 🟢／🟡／🔴，依 CLAUDE.md 三級風險規則重新判定；標太低就往上修正，並把修正寫進施工指令本身。
4. 公式陷阱：已知會在特定情況算錯的寫法（例如報酬率直接相除，大盤下跌時正負顛倒）。

只用標準函式庫；不讀取任何環境變數或 Secrets。
"""
from __future__ import annotations

import ast
import html
import re
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

# ---------------------------------------------------------------------
# 已實測驗證的端點（2026-12 實際連線確認；新增端點前請先實測再登錄）
# misuse：在提到此端點的前後文出現這些字，代表 AI 把它用錯了用途
# ---------------------------------------------------------------------
VERIFIED_SOURCES: list[dict] = [
    {"id": "t187ap05_L", "what": "上市公司每月營業收入彙總（只有最新一個月）", "misuse": ("損益", "季報", "毛利", "營業成本", "三率", "EPS", "歷史")},
    {"id": "mopsfin_t187ap05_O", "what": "上櫃公司每月營業收入彙總（只有最新一個月）", "misuse": ("損益", "季報", "毛利", "營業成本", "三率", "EPS", "歷史")},
    {"id": "t187ap06_L_ci", "what": "上市綜合損益表（一般業，只有最新一季）", "misuse": ("近 8 季", "8 季", "近 4 季", "歷史")},
    {"id": "mopsfin_t187ap06_O_ci", "what": "上櫃綜合損益表（一般業，只有最新一季）", "misuse": ("近 8 季", "8 季", "近 4 季", "歷史")},
    {"id": "t163sb04", "what": "公開資訊觀測站綜合損益表彙總表（POST mopsov.twse.com.tw/mops/web/ajax_t163sb04，可查歷史季；數值為年初累計，需相減還原單季）", "misuse": ()},
    {"id": "t187ap13_L", "what": "上市內部人持股轉讓事前申報（不是融資融券）", "misuse": ("融資", "融券")},
    {"id": "mopsfin_t187ap13_O", "what": "上櫃內部人持股轉讓事前申報（不是融資融券）", "misuse": ("融資", "融券")},
    {"id": "t187ap04_L", "what": "上市當日重大訊息", "misuse": ()},
    {"id": "t187ap03_L", "what": "上市公司基本資料（產業別、實收資本額）", "misuse": ()},
    {"id": "MI_MARGN", "what": "上市融資融券（rwd/zh/marginTrading/MI_MARGN?date=，可查歷史日）", "misuse": ()},
    {"id": "TWT93U", "what": "信用額度總量管制餘額表（含借券賣出）；OpenAPI 版會 302 轉址，需用 rwd/zh/marginTrading/TWT93U?date=", "misuse": ("openapi",)},
    {"id": "T86", "what": "上市三大法人買賣超日報（可查歷史日）", "misuse": ()},
    {"id": "BWIBBU", "what": "上市個股本益比／殖利率／股價淨值比", "misuse": ()},
    {"id": "STOCK_DAY_ALL", "what": "上市全部個股最新一日行情（OpenAPI 版較晚更新）", "misuse": ("歷史",)},
    {"id": "MI_INDEX", "what": "價格指數；OpenAPI 版只有最新一日，歷史需用 rwd/zh/afterTrading/MI_INDEX?date=&type=IND", "misuse": ()},
    {"id": "BFIAMU", "what": "各類指數日成交量值（含電子、化學生技醫療等上層加總類別，加總時需排除）", "misuse": ()},
    {"id": "FMTQIK", "what": "當月每日市場成交資訊（日期為 115/12/01 格式）", "misuse": ()},
    {"id": "1-5", "what": "集保戶股權分散表（opendata.tdcc.com.tw/getOD.ashx?id=1-5，只有最新一週；歷史靠 data/tdcc/ 每週快照）", "misuse": ("歷史", "近 12 週", "近 52 週"), "need": "tdcc"},
]
# 曾被 AI 引用、但查無公開 API 的代號：一律判定錯誤
UNVERIFIED_IDS = {"SFI-0402": "櫃買中心查無此代號的公開 API"}
OFFICIAL_HOSTS = ("openapi.twse.com.tw", "www.twse.com.tw", "www.tpex.org.tw", "mopsov.twse.com.tw",
                  "mops.twse.com.tw", "opendata.tdcc.com.tw")
NEGATION = re.compile(r"禁止|不得|不可|不讀|不需|嚴禁|不存取|不涉及|不會|沒有|無需|免")  # 同一句（逗號／句號之間）出現就視為否定
# 依 CLAUDE.md 第 5 節：🔴 Level 3 與 🟡 Level 2 的觸發條件
L3_RULES = [
    (r"GMAIL_APP_PASSWORD|SUPABASE_KEY|GEMINI_API_KEY|ANTHROPIC_API_KEY|GMAIL_USER", "讀取 Secrets／金鑰環境變數"),
    (r"GitHub Secrets|secrets\.|Secrets（|沿用.{0,6}Secrets|\.env\b|secrets\.toml", "使用 Secrets"),
    (r"\bRLS\b|資料表結構|建表|新增.{0,4}資料表", "Supabase 資料表結構或 RLS"),
    (r"OAuth", "Google OAuth 登入流程"),
    (r"\bhook\b|githooks|pre-push|pre-commit|Hook", "Git／Claude hook"),
    (r"\bMCP\b", "MCP Server"),
    (r"contents:\s*write|寫入權限|提交至倉庫|git push|\[skip ci\]", "具寫入權限的 GitHub Action"),
]
L2_RULES = [
    (r"OpenAPI|端點|rwd/zh|getOD\.ashx|ajax_t\d+", "新增官方 Open Data 端點"),
    (r"pip install|requirements|新增.{0,4}套件", "新增 Python 套件"),
    (r"公式|計分|加分|扣分|stage2_score|bias\(", "修改核心計算邏輯"),
    (r"\.github/workflows|\.yml\b|cron", "新增 GitHub Action"),
]
# 已知公式陷阱：(偵測樣式, 問題, 建議)
FORMULA_TRAPS = [
    (r"漲跌幅\s*[÷/]\s*[^）)\n]{0,12}漲跌幅", "兩個漲跌幅直接相除：大盤下跌或接近 0 時會正負顛倒或爆量放大",
     "改用（1＋類股報酬）÷（1＋大盤報酬）× 100，或直接比較兩者差值"),
    (r"(YoY|年增率)\s*[÷/]\s*[^）)\n]{0,10}(YoY|年增率)", "兩個成長率直接相除：分母為負或接近 0 時結果失真", "改用差值（百分點）比較"),
    (r"(毛利率|營業利益率|純益率)[^。\n]{0,20}[>＞]\s*\+?\d+(\.\d+)?%(?!\s*個百分點)", "毛利率等比率的變化應以「個百分點」表示，寫成 % 容易與相對變化混淆",
     "改寫為「＋N 個百分點」"),
]


def strip_tags(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", s or ""))


def code_inventory(root: Path, files: list[str]) -> tuple[set[str], set[str], str]:
    """程式中實際存在的頂層函式名稱、檔案路徑，以及所有原始碼（用來判斷端點是否已在使用）。"""
    funcs, paths, src_all = set(), set(), []
    for f in files:
        p = root / f
        if not p.exists():
            continue
        src = p.read_text(encoding="utf-8")
        src_all.append(src)
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                funcs.add(node.name)
    for p in root.rglob("*"):
        if p.is_file() and ".git" not in p.parts and ".venv" not in p.parts:
            paths.add(p.relative_to(root).as_posix())
    return funcs, paths, "\n".join(src_all)


def _window(text: str, start: int, end: int, n: int = 60) -> str:
    return text[max(0, start - n):end + n]


def check_sources(text: str, code_src: str, probe=None) -> list[dict]:
    """資料來源查核。probe(url) → (ok, 說明)；None 時不連網。"""
    out, seen = [], set()
    for s in VERIFIED_SOURCES:
        for m in re.finditer(rf"(?<![\w-]){re.escape(s['id'])}(?![\w-])", text):
            if s.get("need") and s["need"] not in _window(text, m.start(), m.end(), 80).lower():
                continue  # 「1-5」這類短代號只在提到集保時才算
            ctx = _window(text, m.start(), m.end())
            bad = [w for w in s["misuse"] if w.lower() in ctx.lower()]
            key = (s["id"], tuple(bad))
            if key in seen:
                continue
            seen.add(key)
            if bad:
                out.append({"level": "❌", "item": s["id"], "kind": "資料來源用錯",
                            "detail": f"{s['id']} 實際是「{s['what']}」，報告卻用於「{'、'.join(bad)}」相關用途。"})
    for bad_id, why in UNVERIFIED_IDS.items():
        if bad_id in text:
            out.append({"level": "❌", "item": bad_id, "kind": "端點無法查證", "detail": f"{bad_id}：{why}，不可直接施工。"})
    known = {s["id"] for s in VERIFIED_SOURCES}
    for url in sorted(set(re.findall(r"https?://[^\s<>\"'）)，。]+", text))):
        host = urlparse(url).netloc.lower()
        if host not in OFFICIAL_HOSTS or any(k in url for k in known) or url.split("?")[0] in code_src:
            continue
        if probe is None:
            out.append({"level": "⚠️", "item": url, "kind": "未登錄端點", "detail": "不在已驗證清單，施工前需實測。"})
            continue
        ok, note = probe(url)
        out.append({"level": "⚠️" if ok else "❌", "item": url, "kind": "未登錄端點",
                    "detail": f"實測：{note}。" + ("仍需確認欄位與歷史資料範圍。" if ok else "無法取得資料，不可施工。")})
    return out


def probe_url(url: str, timeout: int = 10) -> tuple[bool, str]:
    """只連官方網域、不帶任何金鑰；回傳 (可用, 說明)。"""
    if urlparse(url).netloc.lower() not in OFFICIAL_HOSTS:
        return False, "非官方網域，未測試"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (weekly-review-check)"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(4096)
            if r.geturl() != url and "openapi" in url:
                return False, f"被轉址到 {r.geturl()[:60]}"
            return bool(body.strip()) and b"<html" not in body[:200].lower(), f"HTTP {r.status}，回應 {len(body)} 位元組"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}"


def check_code_refs(text: str, funcs: set[str], paths: set[str]) -> list[dict]:
    """報告說要「修改」的函式與檔案是否存在。"""
    out, seen = [], set()
    for m in re.finditer(r"(修改|改寫|調整|擴充|呼叫|沿用)[^。\n]{0,30}?`?([A-Za-z_][A-Za-z0-9_]{3,})\(\)?", text):
        name = m.group(2)
        if name in seen or name in funcs or name.isupper():
            continue
        seen.add(name)
        out.append({"level": "⚠️", "item": f"{name}()", "kind": "函式不存在",
                    "detail": "報告說要修改／呼叫，但程式中沒有這個函式（可能名稱錯誤，或其實是新增）。"})
    for m in re.finditer(r"(修改|調整|擴充)[^。\n]{0,20}?([\w./-]+\.(?:py|yml|md))", text):
        f = m.group(2).lstrip("./")
        if f in seen or f in paths or any(p.endswith("/" + f) for p in paths):
            continue
        seen.add(f)
        out.append({"level": "⚠️", "item": f, "kind": "檔案不存在", "detail": "報告說要修改，但專案中沒有這個檔案。"})
    return out


def check_formulas(text: str) -> list[dict]:
    out = []
    for pat, why, fix in FORMULA_TRAPS:
        for m in re.finditer(pat, text):
            out.append({"level": "❌" if "相除" in why else "⚠️", "item": m.group(0)[:40], "kind": "公式陷阱",
                        "detail": f"{why}。建議：{fix}。"})
    return out


def _hits(rules, text: str) -> list[str]:
    found = []
    for pat, label in rules:
        for m in re.finditer(pat, text):
            clause = re.split(r"[，。；！？\n]", text[:m.start()])[-1]
            if NEGATION.search(clause):
                continue  # 「禁止讀取 .env」「禁止存取 A 或 B」這類否定句不算
            found.append(label)
            break
    return list(dict.fromkeys(found))


def required_level(text: str) -> tuple[int, list[str]]:
    l3 = _hits(L3_RULES, text)
    if l3:
        return 3, l3
    l2 = _hits(L2_RULES, text)
    return (2, l2) if l2 else (1, [])


LEVEL_ICON = {1: "🟢", 2: "🟡", 3: "🔴"}
LEVEL_NAME = {1: "🟢 Level 1 自動核准", 2: "🟡 Level 2 檢查後施工", 3: "🔴 Level 3 需使用者確認"}


def labeled_level(text: str) -> int | None:
    m = re.search(r"🔴|🟡|🟢", text)
    return {"🟢": 1, "🟡": 2, "🔴": 3}[m.group(0)] if m else None


def audit_part5(part5_html: str, code_src: str, funcs: set[str], paths: set[str], probe=None) -> tuple[str, list[dict]]:
    """逐一查核 Part 5 的施工指令（<pre>）：重判風險級別、檢查資料來源／函式／公式，並把修正直接寫進施工指令開頭。"""
    findings: list[dict] = []

    def fix(m: re.Match) -> str:
        raw = m.group(2)
        text = strip_tags(raw)
        lines = [l.strip() for l in text.strip().splitlines() if l.strip()]
        title = next((l for l in lines if "施工目標" in l), lines[0] if lines else "施工指令")
        title = re.sub(r"^\[?施工目標\]?\s*", "", title)[:40]
        notes = []
        have, (need, why) = labeled_level(text), required_level(text)
        if have is None or need > have:
            f = {"level": "❌" if have else "⚠️", "item": title, "kind": "風險分級",
                 "detail": f"標示為 {LEVEL_ICON.get(have, '未標示')}，依 CLAUDE.md 應為 {LEVEL_NAME[need]}（{'、'.join(why) or '—'}）。"}
            findings.append(f)
            notes.append(f"風險級別修正：{LEVEL_ICON.get(have, '未標示')} → {LEVEL_NAME[need]}（{'、'.join(why)}）")
        for f in check_sources(text, code_src, probe) + check_code_refs(text, funcs, paths) + check_formulas(text):
            f = {**f, "item": f"{title}｜{f['item']}"}
            findings.append(f)
            notes.append(f"{f['level']} {f['kind']}：{f['detail']}")
        if not notes:
            return m.group(0)
        banner = "【寄出前查核修正｜施工時以此為準】\n" + "\n".join(f"- {n}" for n in notes) + "\n\n"
        return m.group(1) + html.escape(banner) + raw + m.group(3)

    fixed = re.sub(r"(<pre[^>]*>)(.*?)(</pre>)", fix, part5_html, flags=re.S | re.I)
    return fixed, findings


def audit_report(parts: dict[int, str | None], root: Path, files: list[str], probe=None) -> tuple[dict[int, str | None], list[dict]]:
    """查核全部 5 個部分；回傳 (修正後的各部分 HTML, 查核發現)。Part 5 施工指令會被直接加註修正。"""
    funcs, paths, code_src = code_inventory(root, files)
    findings: list[dict] = []
    out = dict(parts)
    if parts.get(5):
        out[5], f5 = audit_part5(parts[5], code_src, funcs, paths, probe)
        findings += f5
    for k in (1, 2, 3, 4):  # 其他部分只查資料來源與公式（施工以 Part 5 為準）
        text = strip_tags(parts.get(k) or "")
        for f in check_sources(text, code_src, probe) + check_formulas(text):
            findings.append({**f, "item": f"Part {k}｜{f['item']}"})
    uniq, seen = [], set()
    for f in findings:
        key = (f["kind"], f["item"], f["detail"])
        if key not in seen:
            seen.add(key)
            uniq.append(f)
    return out, uniq


def facts_sheet() -> str:
    """給 AI 角色的「已實測驗證端點」清單，讓它們一開始就用對資料來源。"""
    lines = ["# 已實測驗證的官方資料端點（只能使用這些；其他端點必須標註「未驗證，需實測」）"]
    lines += [f"- {s['id']}：{s['what']}" for s in VERIFIED_SOURCES]
    lines += [f"- ❌ {k}：{v}，不可使用" for k, v in UNVERIFIED_IDS.items()]
    lines.append("# 公式注意事項\n- 兩個報酬率／成長率不可直接相除（分母為負或接近 0 會算錯）；相對強度用（1＋個股）÷（1＋大盤）。"
                 "\n- 毛利率等比率的變化一律寫「個百分點」。\n- 公開資訊觀測站季報為年初累計值，單季需相減。")
    return "\n".join(lines)


def summary_html(findings: list[dict], ai_note: str | None = None) -> str:
    bad = sum(f["level"] == "❌" for f in findings)
    warn = sum(f["level"] == "⚠️" for f in findings)
    head = (f"<p><b>❌ 錯誤 {bad} 項、⚠️ 需確認 {warn} 項</b>。Part 5 的施工指令已在開頭加上「寄出前查核修正」，"
            "<b>複製施工指令時請連同修正一起貼上</b>。</p>" if findings else
            "<p><b>✅ 程式查核沒有發現資料來源、函式、公式或風險分級錯誤。</b></p>")
    rows = "".join(
        f"<tr><td style='border:1px solid #ddd;padding:6px'>{f['level']}</td>"
        f"<td style='border:1px solid #ddd;padding:6px'>{html.escape(f['kind'])}</td>"
        f"<td style='border:1px solid #ddd;padding:6px'>{html.escape(f['item'])}</td>"
        f"<td style='border:1px solid #ddd;padding:6px'>{html.escape(f['detail'])}</td></tr>"
        for f in sorted(findings, key=lambda f: f["level"] != "❌"))
    table = (f"<table style='border-collapse:collapse;width:100%;font-size:13px'><tr>"
             f"<th style='border:1px solid #ddd;padding:6px'>判定</th><th style='border:1px solid #ddd;padding:6px'>類型</th>"
             f"<th style='border:1px solid #ddd;padding:6px'>項目</th><th style='border:1px solid #ddd;padding:6px'>說明</th></tr>{rows}</table>"
             if findings else "")
    return head + table + (ai_note or "")
