# 台股分析網站開發規範

本專案為 Streamlit 台股分析網站（主程式 `app.py`，另有 `market_scan.py`、`scenarios.py`），部署於 Streamlit Cloud。
每次修改或新增功能時，請務必遵守以下規範。

## 1. 語言規範
- 所有對話回覆、程式碼註解與網頁介面文字，一律使用**繁體中文（台灣慣用語）**。

## 2. 自動同步更新使用手冊（鐵律）
- 每當新增或修改網站任何功能（含刪除功能、指標公式、手續費規則或操作流程）時，
  **必須同步更新右側主畫面「📖 系統使用手冊」分頁的對應說明內容**
  （左側導航選單選「📖 系統使用手冊」進入；內容為 `app.py` 的 `USER_MANUAL`／`MANUAL_TIPS` 常數，由 `page_manual()` 顯示）。
- 手冊說明必須與網站最新功能 100% 一致，不可遺漏；手冊只能描述程式中實際存在的功能、參數與數值。

## 3. 資安與記憶規範
- 自選股、持倉成本、可用資金、券商與預算透過網址參數（`st.query_params`：`wl`、`pos`、`cash`、`broker`、`bfee`、`budget`、頁面 `p` 等）
  與瀏覽器 localStorage 同步保存，修改時不可破壞此機制。
- **絕對不可將任何 API Key 寫死在程式碼中**；金鑰只能從 Streamlit Secrets／環境變數讀取，或由使用者在頁面手動輸入。

## 4. 部署規範
- 每次修改完成後，直接 `git commit` 並 `git push` 到 `origin main`，由 Streamlit Cloud 自動部署。
- **不要在本機（含背景）執行 `streamlit run`**，以節省電腦記憶體；驗證以語法檢查為主。

## 5. 四大 AI 角色協作機制（`.claude/commands/`）與每月體檢
- `/quant-advisor`（Skill 3 資深台股投研顧問）：診斷技術派／籌碼派／基本面估值派／總經資金輪動派的知識缺口，提出 3 個最該補齊的判斷模型。
- `/monthly-optimizer`（Skill 1 產品進化顧問）：結合投研建議與 `app.py` 介面，提出 4 個具體網頁優化方案。
- `/skill-scout`（Skill 4 AI 工具與 Skill 獵人）：依技術棧推薦 3～4 個實用 Skill／自動化工具（只推薦不安裝）。
- `/plan-auditor`（Skill 2 首席風控與架構審核官，雙重最終守門員）：同時審查 Skill 1 的網頁方案與 Skill 4 推薦的新 Skill／工具，
  給出資安判定（✅／⚠️／❌）、穩定性與免費額度風險、等級（P0／P1／P2／REJECT）、施工順序與現成施工指令。
- 建議執行順序：`/quant-advisor` → `/monthly-optimizer` → `/skill-scout` → `/plan-auditor`；四個角色一律**唯讀**，不得修改程式碼。
- **鐵律：任何新 Skill、hook、MCP Server、第三方套件或 GitHub Action，都必須先經 `/plan-auditor` 資安審查通過（非 REJECT）才能實裝**；
  審查重點包含是否讀取 `SUPABASE_KEY`／`GEMINI_API_KEY`／`GMAIL_APP_PASSWORD` 等敏感環境變數、是否引入未驗證的第三方依賴或外部連線、是否遵守最小權限原則。
- 每月 1 號台灣時間 09:00，GitHub Actions（`.github/workflows/monthly_review.yml`）執行 `monthly_review.py`，
  以 Gemini 依序扮演四個角色產生 HTML 體檢報告寄到 `GMAIL_USER`（可 `workflow_dispatch` 手動執行）；只送程式大綱與手冊、不修改任何檔案。
