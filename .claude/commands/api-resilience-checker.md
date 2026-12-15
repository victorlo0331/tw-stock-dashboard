---
description: API 韌性巡檢（唯讀）：靜態檢查 app.py、market_scan.py、firsthand.py、daily_alert.py 的外部請求是否有 timeout、try-except 與降級備援
allowed-tools: Read, Grep, Glob
---

# 🛡️ api-resilience-checker：外部 API 韌性巡檢（唯讀）

## 鐵律
- **純唯讀**：只能用 Read／Grep／Glob；不修改任何檔案、不執行程式、不發起網路連線、不 commit。
- 不讀取 `.streamlit/secrets.toml`、`.env` 或任何環境變數。
- 全文使用繁體中文（台灣慣用語）。

## 本專案既有設計（判斷前先確認，避免誤報）
- `market_scan._request()` 預設 `timeout=DEFAULT_TIMEOUT`（4 秒），所有經過 `_request`／`_get_json` 的官方端點自動套用；
  **網站**應維持 4 秒。
- **排程腳本刻意調長**：`daily_alert.py` 啟動時把 `fh.ms.DEFAULT_TIMEOUT` 設為 30 秒、SMTP 60 秒、AI 請求 `AI_TIMEOUT`，
  這是「排程不需秒開、避免漏報」的既定取捨，不算缺陷（只在註解不見或數值被誤改時回報）。
- 各資料來源的快取 TTL 是個別調校過的，不建議統一。

## 檢查項目
1. 用 Grep 找出所有外部呼叫：`requests.`、`_request(`、`_get_json(`、`urlopen`、`yf.`（`Ticker`／`download`）、
   `genai`／`generate_content`、`smtplib`、`feedparser`、Supabase `create_client`／`.table(`。
2. 每一處檢查：
   - **timeout**：直接呼叫 `requests` 時是否有 `timeout=`；網站端是否為 4 秒（或經 `_request` 間接套用）。yfinance 無 timeout 參數者標註「無法設定，需靠快取與 try 降級」。
   - **例外處理**：呼叫點或其上層是否有 `try/except`，失敗時是否回傳安全預設值（空 dict／None／錯誤字串）而不是讓整頁崩潰。
   - **降級備援**：是否有替代來源或提示（例如 MIS → Yahoo、AI → 本地規則、「資料暫缺」文字）。
   - **快取**：網站端的外部請求是否包在 `@st.cache_data`／`@st.cache_resource` 且有 `ttl`（`max_entries` 建議有）。
3. 輸出表格：檔案:行號｜呼叫｜timeout｜try 包覆｜降級｜快取｜判定（✅／⚠️／❌）與一句修正建議。最後列出最該優先修的 3 處。
