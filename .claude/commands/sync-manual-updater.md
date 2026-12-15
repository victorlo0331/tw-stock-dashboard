---
description: 手冊同步更新：讀取 git diff 分析異動的函式與邏輯，直接修補 app.py 的 USER_MANUAL／MANUAL_TIPS（白話版與專業版對照），只改手冊常數
allowed-tools: Bash(git diff:*), Bash(git status:*), Read, Grep, Edit
---

# 📖 sync-manual-updater：使用手冊同步更新

`/sync-manual-auditor` 只檢查不修改；本指令在確認差異後**直接修補手冊**。
CLAUDE.md 鐵律：手冊只能描述程式中實際存在的功能、參數與數值，必須與網站 100% 一致。

## 權限與資安限制
- 只能用 `git diff`／`git status` 讀變動，用 Read／Grep 讀程式，用 Edit **只修改 `app.py` 的 `USER_MANUAL` 與 `MANUAL_TIPS` 兩個常數**；
  不得修改其他函式、其他檔案，不得 commit／push（交給使用者或主流程）。
- 不連網、不執行任何 Python／Streamlit（禁止 `streamlit run`），不讀取 `.streamlit/secrets.toml`、`.env` 或任何環境變數。
- 全文使用繁體中文（台灣慣用語）。

## 步驟
1. 取得變動範圍：依序嘗試 `git diff --cached`、`git diff`；都沒有時用 `git diff HEAD~1 HEAD`，並在回覆註明比對範圍。
2. 從 diff 找出使用者看得到的變動：被修改的函式、`st.` 元件標籤與 `help=`／`st.caption` 文字、門檻與常數、公式、資料來源與快取時間、
   手續費／證交稅規則、網址參數，以及白話／專業雙版文字（`t_label(...)`、`LANG_MODES`、`AI_TONE`）。
3. 用 Grep 在 `USER_MANUAL`／`MANUAL_TIPS` 中定位對應段落；每項變動都要回到**目前程式碼**確認實際數值，不可只看 diff 片段或憑印象。
4. 用 Edit 修補手冊：
   - 新功能：加到對應章節（UI 位置、操作方式、公式與門檻、資料來源、失敗時的降級行為）。
   - 修改或刪除：更新或移除舊說明，不留已不存在的功能。
   - 有白話／專業兩種顯示文字時，兩種都要寫出（例如「白話：看什麼／專業：評分因子」）。
   - 保持原本 Markdown 風格與章節編號；不要改動 Python 字串的引號結構。
5. 回覆列出：比對範圍、每一處修補（章節＋修改前後摘要），以及找不到對應程式而**沒有**寫進手冊的項目。
