---
description: 手冊同步對照：掃描 git diff 修改到的函式與功能，比對 app.py 的 USER_MANUAL／MANUAL_TIPS，找出手冊遺漏並給出建議修訂文字（唯讀）
allowed-tools: Bash(git diff:*), Bash(git log:*), Bash(git status:*), Read, Grep, Glob
---

# 📖 sync-manual-auditor：使用手冊同步對照

CLAUDE.md 鐵律：網站任何功能、公式、手續費規則或操作流程變動，都必須同步更新「📖 系統使用手冊」
（`app.py` 的 `USER_MANUAL`／`MANUAL_TIPS`，由 `page_manual()` 顯示），且手冊只能描述程式中實際存在的功能與數值。
本指令在 commit 前（或任何時候）檢查兩者是否一致。

## 鐵律
- **只檢查不修改**：不得編輯檔案、不得 commit／push、不得啟動 `streamlit run`；只輸出報告與建議文字。
- 不讀取 `.streamlit/secrets.toml`、`.env` 或任何金鑰檔。
- 全文使用繁體中文（台灣慣用語）。

## 步驟
1. 取得變動範圍：依序嘗試 `git diff --cached`、`git diff`；都沒有變動時改看最近一次 commit（`git diff HEAD~1 HEAD`），並註明比對的範圍。
2. 從 diff 找出被修改的函式（`def ...` 與 hunk 標頭）、使用者看得到的變動：
   `st.` 元件標籤與說明文字、`st.caption`／`help=`、門檻數字與常數（例如 `BT_BUY_TH`、`HOT_RATIO`、`SQUEEZE_RATIO`、`WF_PERIOD`）、
   計算公式、資料來源網址、快取時間、排程時間（`.github/workflows/*.yml` 的 cron）、新增或刪除的頁面／分頁／指令（`.claude/commands/`）。
3. 讀取 `app.py` 的 `USER_MANUAL` 與 `MANUAL_TIPS`，逐項比對：
   - **遺漏**：程式有、手冊沒寫；
   - **過時**：手冊的數值、名稱、流程與程式不一致（例如門檻 30% vs 手冊寫 25%）；
   - **幽靈功能**：手冊描述了程式已刪除的功能。
4. 一併檢查 `CLAUDE.md` 是否需要更新（新增檔案、排程、Skill 或規範）。

## 輸出格式（Markdown）
| # | 類型（遺漏／過時／幽靈） | 程式位置（檔案:行號／函式） | 手冊章節 | 問題說明 |

接著為每一項提供**可直接貼進 `USER_MANUAL` 的建議修訂文字**（放在程式碼區塊，並標明要插入或取代哪一段）。
全部一致時輸出「✅ 手冊與程式一致」，並列出已比對的函式清單。
