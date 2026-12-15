"""🔒 GitHub Actions 版本與 SHA 釘選稽核（每月由 actions_version_audit.yml 執行，只讀不寫）。

- 解析 .github/workflows/*.yml 的 `uses:`，透過 GitHub REST API 查詢各 Action 最新正式版（只讀公開資訊）。
- 有寫入權限（permissions 含 `: write`）的工作流，所有第三方 Action 必須釘選 40 碼 commit SHA，否則以失敗結束。
- 只用標準函式庫；GITHUB_TOKEN 只放在 Authorization 標頭提高查詢額度，不印出任何 Header 或金鑰。
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from pathlib import Path

USES_RE = re.compile(r"^\s*-?\s*uses:\s*([\w.-]+/[\w.-]+)(?:/[^@\s]*)?@([^\s#]+)(?:\s*#\s*(\S+))?", re.M)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def latest_release(repo: str) -> str | None:
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/releases/latest",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "actions-audit"})
    if token := os.environ.get("GITHUB_TOKEN", "").strip():
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r).get("tag_name")
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ 查詢 {repo} 最新版失敗：{type(e).__name__}")
        return None


def major(tag: str | None) -> int | None:
    m = re.match(r"v?(\d+)", tag or "")
    return int(m.group(1)) if m else None


def main() -> int:
    rows, violations, cache = [], [], {}
    for wf in sorted(Path(".github/workflows").glob("*.y*ml")):
        text = wf.read_text(encoding="utf-8")
        writes = bool(re.search(r"^\s+[\w-]+:\s*write\b", text, re.M))
        for repo, ref, comment in USES_RE.findall(text):
            pinned = bool(SHA_RE.match(ref))
            if repo not in cache:
                cache[repo] = latest_release(repo)
            latest = cache[repo]
            cur = comment if pinned else ref
            outdated = major(latest) is not None and major(cur) is not None and major(cur) < major(latest)
            status = "✅"
            if writes and not pinned:
                status = "❌ 寫入權限工作流未釘選 SHA"
                violations.append(f"{wf.name}: {repo}@{ref}")
            elif outdated:
                status = "⚠️ 有新主版本"
            rows.append(f"| {wf.name} | {'write' if writes else 'read'} | {repo} | {ref[:12]}{' (' + comment + ')' if comment else ''} "
                        f"| {latest or '查詢失敗'} | {status} |")
    report = ["## 🔒 GitHub Actions 版本與 SHA 釘選稽核", "",
              "| 工作流 | 權限 | Action | 目前版本 | 最新正式版 | 判定 |", "|---|---|---|---|---|---|", *rows, ""]
    report.append("❌ 以下寫入權限工作流必須改釘 commit SHA：\n" + "\n".join(f"- {v}" for v in violations)
                  if violations else "✅ 所有具寫入權限的工作流都已釘選 commit SHA。")
    report.append("\n升級 Action 版本前，請依 CLAUDE.md 先經 /plan-auditor 審核；寫入權限工作流升級後需重新釘選 SHA。")
    out = "\n".join(report)
    print(out)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as f:
            f.write(out + "\n")
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
