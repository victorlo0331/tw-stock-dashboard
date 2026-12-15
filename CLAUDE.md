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
- 自選股、持倉成本、可用資金、券商與預算透過網址參數（`st.query_params`：`wl`、`pos`、`cash`、`broker`、`bfee`、`budget`、頁面 `p`、配色 `ui`／`ubg`／`uac`、閱讀風格 `lang` 等）
  與瀏覽器 localStorage 同步保存，修改時不可破壞此機制。
- **絕對不可將任何 API Key 寫死在程式碼中**；金鑰只能從 Streamlit Secrets／環境變數讀取，或由使用者在頁面手動輸入。
- `.streamlit/config.toml` 會提交到 Git，**只能放主題／字型設定**（目前載入 Google Fonts：Inter、Noto Sans TC、JetBrains Mono）；金鑰只放 `.streamlit/secrets.toml`（已列入 `.gitignore`）或 Streamlit Cloud Secrets。

## 4. 部署規範
- 每次修改完成後，直接 `git commit` 並 `git push` 到 `origin main`，由 Streamlit Cloud 自動部署。
- **不要在本機（含背景）執行 `streamlit run`**，以節省電腦記憶體；驗證以語法檢查為主。

## 5. 全主動五大 AI 角色研發與資安審核顧問團（`.claude/commands/`）與每週驗收
五個角色都**不需要使用者出題**，執行後立即主動巡檢，且一律**唯讀**，不得修改程式碼：
- `/quant-advisor`（Skill 3 資深台股投研顧問）：診斷技術派／籌碼派／基本面估值派／總經輪動派的知識缺口，提出 3 個最該補齊的判斷模型。
- `/monthly-optimizer`（Skill 1 產品進化顧問）：巡檢 `app.py` 現有介面與功能，提出 3～4 個實用性與操作流暢度優化方向。
- `/feature-architect`（Skill 5 主動式新功能架構設計師）：吸收 Skill 3、Skill 1 的發現，主動設計 2～3 個全新功能架構藍圖
  （UI 位置、免費官方資料來源、計算公式、防呆機制），並在同一流程切換為 Skill 2 審查後，只為通過項目產出完整施工指令。
- `/skill-scout`（Skill 4 AI 工具與 Skill 獵人）：依技術棧推薦 3～4 個實用 Skill／自動化工作流（只推薦不安裝）。
- `/plan-auditor`（Skill 2 首席風控與架構審核官，最高權限最終守門員）：同時審查 Skill 5 的所有新功能架構與 Skill 4 推薦的新 Skill／工具，
  給出資安判定（✅／⚠️／❌）、API 額度與速度風險、等級（P0／P1／P2／REJECT）、風險級別（🟢／🟡／🔴）、施工優先順序與完整施工指令。
- 建議執行順序：`/quant-advisor` → `/monthly-optimizer` → `/feature-architect` → `/skill-scout` → `/plan-auditor`。
- **鐵律：任何新功能架構、新 Skill、hook、MCP Server、第三方套件或 GitHub Action，都必須先經 `/plan-auditor` 資安審查通過（非 REJECT）才能實裝**；
  審查重點包含 Secrets、Supabase RLS、Google OAuth、是否讀取 `SUPABASE_KEY`／`GEMINI_API_KEY`／`GMAIL_APP_PASSWORD` 等敏感環境變數、
  是否引入未驗證的第三方依賴或外部連線、是否遵守最小權限原則。
- **🚦 三級風險自動放行制（Risk-Tiered Auto-Approval）**：同時符合多級取最高，有疑慮往上一級判。
  - 🟢 **Level 1 低風險（自動核准、免問直接施工）**：純視覺排版美化（`taste-skill`）、微互動動畫與間距微調（`emil-design-eng`）、
    UI 文字說明調整、純本地記憶體／Session 快取優化。必須**同時**：不涉及任何 API 金鑰／Secrets、不更動 Supabase 資料表結構或 RLS、
    不新增外部第三方網路請求（含 CDN）與套件、`unsafe_allow_html` 只輸出固定字串或已 `html.escape` 的值、不改變計算結果與網址參數同步。
  - 🟡 **Level 2 中風險（檢查後施工）**：新增免費官方 Open Data 端點、新增 Python 套件、修改核心計算邏輯、新增唯讀 GitHub Action；
    施工前檢查 API 限流、快取 TTL／`max_entries`、記憶體與失敗降級，結果寫進回覆，不需停下詢問。
  - 🔴 **Level 3 高風險（強制攔截人工確認）**：Secrets／`.env`／金鑰、Supabase RLS 或資料表結構、Google OAuth 登入流程、
    外部未知來源腳本、hook、MCP Server、有寫入權限或會讀取 Secrets 的 GitHub Action；必須先列出風險並取得使用者明確確認。
  - 自動放行只省掉「等待確認」，**不豁免**本檔其他規範（同步更新手冊、金鑰不可寫死、不在本機 `streamlit run`、不得 `--no-verify`、commit 並 push）。
- **每週一台灣時間 09:00**，GitHub Actions（`.github/workflows/weekly_review.yml`，UTC `0 1 * * 1`）執行 `weekly_review.py`，
  以 Gemini 依序扮演五個角色產生《每週網站主動研發設計與資安驗收報告》寄到 `GMAIL_USER`（可 `workflow_dispatch` 手動執行）；
  只送程式大綱與手冊、不修改任何檔案。舊的每月體檢（`monthly_review.py`／`.yml`）已移除，避免重複排程。
  寄信前一定先跑 `review_check.py` 查核（資料來源對照 `VERIFIED_SOURCES`、函式／檔案存在、公式陷阱、三級風險重判）＋ Gemini 查核官補查，錯誤直接加註在施工指令開頭。**新驗證過的端點要登錄到 `review_check.VERIFIED_SOURCES`**；照每週信施工前仍須自行實測端點。

## 6. 開發把關工具
- 提交前 Hook 版本控管於 `.githooks/pre-commit`（離線 `py_compile` 語法檢查＋暫存區金鑰外洩掃描，失敗即中斷 commit）；
  新電腦需執行一次 `git config core.hooksPath .githooks` 啟用。**不得用 `--no-verify` 略過**，除非使用者明確要求。
- `/secret-leak-detector`：commit 前人工判讀版金鑰掃描；`/sync-manual-auditor`：修改功能後比對 `USER_MANUAL`／`MANUAL_TIPS` 是否同步。
  `/sync-manual-updater`：依 git diff 直接修補手冊常數（只改 `USER_MANUAL`／`MANUAL_TIPS`）；`/api-resilience-checker`：唯讀巡檢外部請求的 timeout、try-except 與降級。
- `.github/workflows/api_health.yml`（`api_health.py`）：每週日 UTC 12:00 Ping 證交所／櫃買／yfinance／Supabase／Gemini，日誌不得印出任何金鑰或 Header。
- `.github/workflows/actions_version_audit.yml`（`actions_audit.py`）：每月 1 日 UTC 02:23 唯讀稽核各 Action 是否有新主版本，具寫入權限工作流未釘選 commit SHA 即失敗；只有 `contents: read`、不讀自訂 Secrets。
- `.github/workflows/mops_realtime_alert.yml`（`mops_realtime_alert.py`）：台灣 08:07～23:22 每 15 分鐘巡邏持股當日重大訊息並寄 Gmail；讀取 Gmail／Supabase／Gemini（選用 Anthropic）Secrets，屬 🔴 Level 3（2026-12-16 使用者已確認）；只有 `contents: read`，已寄指紋（SHA-256、不含代號）存 Actions cache、不寫 repo；所有 Action 釘選 commit SHA。
- `.github/workflows/tdcc_weekly.yml`（`tdcc_snapshot.py`）：每週六 UTC 04:00（週一 02:00 補抓）存集保戶股權分散表快照到 `data/tdcc/`，累積千張大戶／散戶比歷史；不需 Secrets，`contents: write` 只用來 commit `data/tdcc/`（出現其他檔案即中止）；因持有寫入權限，`requests` 與 Action 一律固定版本／commit SHA，升級時需重新審核。網站只讀 repo 內快照，不即時連 TDCC。

## 7. 已安裝的外部開發 Skill（`.claude/skills/`，皆經首席風控審核後安裝）
| Skill | 來源 | 審核 | 限制 |
|---|---|---|---|
| `design-taste-frontend`（`taste-skill/`） | `Leonxlnx/taste-skill` | ⚠️ 需設防 | 已移除原檔的 Stop hook（會從家目錄執行 `node gate.mjs`）；`disable-model-invocation: true`，只在使用者輸入 `/design-taste-frontend` 時載入；未安裝其 assets／scripts，僅作視覺設計原則參考 |
| `emil-design-eng` | `emilkowalski/skills` | ✅ 通過 | 純設計指引；Streamlit 只能用 `st.markdown(..., unsafe_allow_html=True)` 局部套用 CSS，不得插入使用者輸入 |
| `playwright-cli` | `microsoft/playwright-cli` | ⚠️ 需設防 | CLI（`@playwright/cli`）只用 `npm install -g` 裝在本機，**嚴禁寫入 `requirements.txt`**；已移除 `allowed-tools` 預先授權；只測 Streamlit Cloud 網址；禁止 attach 使用者瀏覽器、讀取／儲存 Cookie 與 storage state；輸出只放 `test-results/`、`.playwright-cli/`、`playwright-report/`（已列入 `.gitignore`） |
- 更新這些外部 Skill 時，必須重新下載、逐行審查（惡意網址、讀取 `.env`／Secrets、hook、`allowed-tools`），並保留上述限制。

