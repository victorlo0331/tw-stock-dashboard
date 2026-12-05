# 台股分析網站開發規範

本專案為 Streamlit 台股分析網站（主程式 `app.py`，另有 `market_scan.py`、`scenarios.py`），部署於 Streamlit Cloud。
每次修改或新增功能時，請務必遵守以下規範。

## 1. 語言規範
- 所有對話回覆、程式碼註解與網頁介面文字，一律使用**繁體中文（台灣慣用語）**。

## 2. 自動同步更新使用手冊（鐵律）
- 每當新增、刪除或修改網站的任何功能、指標公式、手續費規則或操作流程時，
  **必須同步檢查並更新**左側工作欄（`st.sidebar`）中「📖 系統使用手冊與操作指南」的內容
  （`app.py` 的 `USER_MANUAL` 常數，由 `render_user_manual()` 顯示）。
- 手冊說明必須與網站最新功能 100% 一致，不可遺漏；手冊只能描述程式中實際存在的功能、參數與數值。

## 3. 資安與記憶規範
- 自選股、持倉成本、可用資金、券商與預算透過網址參數（`st.query_params`：`wl`、`pos`、`cash`、`broker`、`bfee`、`budget` 等）
  與瀏覽器 localStorage 同步保存，修改時不可破壞此機制。
- **絕對不可將任何 API Key 寫死在程式碼中**；金鑰只能從 Streamlit Secrets／環境變數讀取，或由使用者在頁面手動輸入。

## 4. 部署規範
- 每次修改完成後，直接 `git commit` 並 `git push` 到 `origin main`，由 Streamlit Cloud 自動部署。
- **不要在本機（含背景）執行 `streamlit run`**，以節省電腦記憶體；驗證以語法檢查為主。
