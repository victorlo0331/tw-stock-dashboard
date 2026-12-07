---
description: 金鑰外洩偵測：檢查 git 暫存區（staged diff）是否含硬編碼的 API Key、Supabase Key、密碼或 st.secrets 寫死給值，發現即阻擋並警告（唯讀）
allowed-tools: Bash(git diff:*), Bash(git status:*), Bash(git ls-files:*), Read, Grep
---

# 🔐 secret-leak-detector：提交前金鑰外洩偵測

在 `git commit` 前執行，檢查**暫存區新增的內容**有沒有把金鑰寫死在程式碼裡。
（`.githooks/pre-commit` 會在每次 commit 自動用同一組規則機器攔截；本指令提供更完整的人工判讀與修正建議。）

## 鐵律
- **只檢查不修改**：不得編輯檔案、不得 commit／push、不得執行 `git add`／`git reset`。
- **絕不讀取** `.streamlit/secrets.toml`、`.env` 或任何環境變數；報告中**不得完整顯示疑似金鑰**，只顯示前 4 碼並以「＊＊＊（已遮蔽）」取代其餘部分。
- 全文使用繁體中文（台灣慣用語）。

## 步驟
1. 執行 `git diff --cached -U0 --no-color`，只看以 `+` 開頭的新增行（沒有暫存內容時改看 `git diff -U0`，並註明「未暫存」）。
2. 逐行比對下列規則：
   | 類型 | 規則 |
   |---|---|
   | Google／Gemini API Key | `AIza[0-9A-Za-z_-]{35}` |
   | Supabase JWT（anon／service_role） | `eyJh[0-9A-Za-z_-]+\.[0-9A-Za-z_-]+\.[0-9A-Za-z_-]+` |
   | Supabase 新版 secret key | `sb_secret_[0-9A-Za-z_-]{10,}` |
   | OpenAI 類金鑰 | `sk-[0-9A-Za-z_-]{24,}` |
   | Gmail 應用程式密碼 | 引號內 `xxxx xxxx xxxx xxxx`（4 組 4 個小寫字母） |
   | `st.secrets` 寫死給值 | `st.secrets[...] = "..."`，或 `st.secrets.get("X", "真實金鑰")` 的預設值看起來像金鑰 |
   | 變數直接給值 | `*_API_KEY`、`*_PASSWORD`、`*_SECRET`、`*_TOKEN`、`SUPABASE_KEY` 等名稱被指派 16 字以上的字串常值 |
   | 網址夾帶金鑰 | `?key=`、`apikey=`、`token=` 後面接長字串 |
3. 也檢查是否誤把 `.streamlit/secrets.toml`、`.env`、`*.pem`、`credentials*.json` 加入暫存區（`git diff --cached --name-only`），以及 `.gitignore` 是否仍忽略 `.streamlit/secrets.toml`。

## 輸出
- **沒有發現**：「✅ 未發現硬編碼金鑰，可以 commit」，並列出檢查過的檔案數。
- **有發現**：開頭用「🚨 已阻擋：請勿 commit」，逐筆列出 `檔案:行號`、類型、遮蔽後內容，並給出修正方式：
  1. 改從 `st.secrets["..."]`（網站）或 `os.environ["..."]`（GitHub Actions 腳本）讀取，金鑰放 Streamlit Secrets／GitHub Secrets；
  2. 用 `git restore --staged <檔案>` 移出暫存區後修改（由使用者自行執行）；
  3. 若金鑰**曾經被 commit 或 push**，必須到該服務後台**立即撤銷並重新產生（rotate）**，只刪程式碼不夠。
