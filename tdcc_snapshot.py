"""📦 集保戶股權分散表每週快照（GitHub Actions 每週執行）。

TDCC 開放資料（https://opendata.tdcc.com.tw/getOD.ashx?id=1-5）只提供「最新一週」全市場資料，
因此每週把每檔股票的籌碼集中度存成 data/tdcc/YYYYMMDD.csv，累積成歷史供網站畫週趨勢與判斷訊號。

每檔保存（股數以集保庫存計）：
- big：千張大戶比（%）＝ 持股分級 15（1,000,001 股以上，即超過 1,000 張）股數 ÷ 合計（分級 17）股數 × 100
- retail：散戶比（%）＝ 持股分級 1～3（10,000 股以下，即 ≤ 10 張）股數 ÷ 合計股數 × 100
- holders：總持股人數；big_holders：千張大戶人數
只保留上市櫃股票與 ETF 代號，最多保留最近 KEEP_WEEKS 週。已存在同一資料日的檔案時不重複寫入。
不需要任何金鑰。
"""
from __future__ import annotations

import csv
import io
import re
import sys
from pathlib import Path

import requests

URL = "https://opendata.tdcc.com.tw/getOD.ashx?id=1-5"
OUT = Path(__file__).resolve().parent / "data" / "tdcc"
KEEP_WEEKS = 52
CODE = re.compile(r"^(?:[1-9]\d{3}[A-Z]?|00[1-9]\d{1,3}[A-Z]?)$")  # 一般股票 4 碼（含 KY 英文尾碼）與 ETF 00 開頭


def parse(text: str) -> tuple[str, dict[str, dict]]:
    rows = csv.reader(io.StringIO(text))
    next(rows, None)  # 表頭：資料日期,證券代號,持股分級,人數,股數,占集保庫存數比例%
    day, acc = "", {}
    for r in rows:
        if len(r) < 5:
            continue
        d, code, level = r[0].strip(), r[1].strip().upper(), r[2].strip()
        if not CODE.match(code) or not level.isdigit():
            continue
        day = day or d
        a = acc.setdefault(code, {"s15": 0, "s123": 0, "total": 0, "holders": 0, "big_holders": 0})
        lv, people, shares = int(level), int(r[3] or 0), int(r[4] or 0)
        if lv in (1, 2, 3):
            a["s123"] += shares
        elif lv == 15:
            a["s15"], a["big_holders"] = shares, people
        elif lv == 17:
            a["total"], a["holders"] = shares, people
    return day, {c: a for c, a in acc.items() if a["total"] > 0}


def main() -> None:
    r = requests.get(URL, headers={"User-Agent": "Mozilla/5.0 (tw-stock-dashboard tdcc snapshot)"}, timeout=120)
    r.raise_for_status()
    day, data = parse(r.content.decode("utf-8-sig", errors="replace"))
    if not re.fullmatch(r"\d{8}", day or "") or len(data) < 500:
        sys.exit(f"❌ 資料異常：資料日期 {day!r}、{len(data)} 檔")
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"{day}.csv"
    if path.exists():
        print(f"⏭️ {day} 已存在，略過")
    else:
        with path.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["code", "big", "retail", "holders", "big_holders"])
            for code in sorted(data):
                a = data[code]
                w.writerow([code, f"{a['s15'] / a['total'] * 100:.2f}", f"{a['s123'] / a['total'] * 100:.2f}",
                            a["holders"], a["big_holders"]])
        print(f"✅ 已寫入 {path.name}（{len(data)} 檔）")
    for old in sorted(OUT.glob("*.csv"))[:-KEEP_WEEKS]:
        old.unlink()
        print(f"🗑️ 移除超過 {KEEP_WEEKS} 週的 {old.name}")


if __name__ == "__main__":
    main()
