"""
SQLiteからデータを取得してapp/data/dashboard.jsonを生成する。

毎朝8時にcronから実行する。
https://inav.ice.com/pcf-download/listOfZips で公開中のZIP（直近8日分程度）を確認し、
当日までの日付のうちSQLiteに未格納のものをすべてダウンロードして2083のCSVを格納、
ダッシュボードを再生成する。過去に取得できなかった日も、公開中であれば自動で補完される。
"""
import io
import re
import sys
import time
import zipfile
from datetime import date, datetime, timezone, timedelta
from pathlib import Path

JST = timezone(timedelta(hours=9))

import requests

from scripts.db import get_conn, init_db
from scripts.parse import parse_csv
from scripts.build_dashboard import build

RAW_DIR = Path(__file__).parent.parent / "data" / "raw"
LIST_URL = "https://inav.ice.com/pcf-download/listOfZips"
ZIP_URL_TEMPLATE = "https://inav.ice.com/pcf-download/all/all_pcf_{date}.zip"
ETF_CODE = "2083"


# 配信元は一時的に 403 を返すことがあるため、403 もリトライ対象に含める
RETRY_STATUS = {403, 429, 500, 502, 503, 504}
RETRY_WAITS = (10, 30, 60, 120)  # 秒


def get_with_retry(url: str, timeout: int) -> requests.Response:
    """GETする。一時的なエラーは間隔を空けて再試行し、最後まで失敗すれば例外を投げる。"""
    for wait in (*RETRY_WAITS, None):
        try:
            resp = requests.get(url, timeout=timeout)
            resp.raise_for_status()
            return resp
        except (requests.HTTPError, requests.ConnectionError, requests.Timeout) as e:
            retryable = not isinstance(e, requests.HTTPError) or e.response.status_code in RETRY_STATUS
            if wait is None or not retryable:
                raise
            print(f"  取得失敗、{wait}秒後に再試行 — {e}", flush=True)
            time.sleep(wait)


def get_available_dates() -> list[date]:
    """listOfZips から利用可能な日付を昇順で返す。"""
    resp = get_with_retry(LIST_URL, timeout=15)
    found = set(re.findall(r"all_pcf_(\d{8})\.zip", resp.text))
    return sorted(datetime.strptime(d, "%Y%m%d").date() for d in found)


def fetch_csv(target_date: date) -> Path:
    """ZIPをダウンロードして2083のCSVをdata/raw/に保存し、パスを返す。"""
    url = ZIP_URL_TEMPLATE.format(date=target_date.strftime("%Y%m%d"))
    print(f"  ダウンロード: {url}")
    resp = get_with_retry(url, timeout=60)

    with zipfile.ZipFile(io.BytesIO(resp.content)) as z:
        matched = [f for f in z.namelist() if f.startswith(ETF_CODE)]
        if not matched:
            raise FileNotFoundError(f"ZIP内に {ETF_CODE} のファイルが見つかりません")
        csv_name = matched[0]
        csv_bytes = z.read(csv_name)

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    dest = RAW_DIR / f"{ETF_CODE}_{target_date.strftime('%Y%m%d')}.csv"
    dest.write_bytes(csv_bytes)
    print(f"  保存: {dest.name} (元ファイル名: {csv_name})")
    return dest


def store(target_date: date):
    """target_date のPCFをダウンロードしてSQLiteに格納する。"""
    fund_date, cash_component, df = parse_csv(fetch_csv(target_date))
    store_date = target_date.isoformat()
    rows = [
        (store_date, row.ticker, row.name, row.shares, row.price, row.value, row.ratio)
        for row in df.itertuples(index=False)
    ]
    with get_conn() as conn:
        conn.executemany(
            "INSERT INTO holdings (date, ticker, name, shares, price, value, ratio) VALUES (?,?,?,?,?,?,?)",
            rows,
        )
        conn.execute(
            "INSERT OR REPLACE INTO fund_stats (date, cash_component) VALUES (?,?)",
            (store_date, cash_component),
        )
    print(f"  INSERT: {store_date} — {len(rows)} 銘柄（PCF: {fund_date}）")


def main():
    today = datetime.now(JST).date()  # UTC基準でなくJST基準で当日付を決定
    print(f"[{datetime.now(JST).isoformat()}] fetch 開始 — {today}")

    print("  利用可能な日付を確認中...")
    try:
        available = get_available_dates()
    except Exception as e:
        print(f"  ERROR: listOfZips 取得失敗 — {e}")
        sys.exit(1)

    print(f"  最新利用可能日: {available[-1] if available else None}")
    if today not in available:
        print(f"  {today} のデータはまだ公開されていません")

    init_db()
    with get_conn() as conn:
        existing = {row[0] for row in conn.execute("SELECT DISTINCT date FROM holdings")}
    missing = [d for d in available if d <= today and d.isoformat() not in existing]
    if not missing:
        print("  未取得のデータはないためスキップ")
        return

    stored = 0
    today_failed = False
    for d in missing:
        try:
            store(d)
            stored += 1
        except Exception as e:
            if d == today:
                print(f"  ERROR: {d} の取得失敗 — {e}")
                today_failed = True
            else:
                # 過去分の失敗で当日分の更新を止めない（次回実行時に再試行される）
                print(f"::warning::{d} の補完に失敗 — {e}")

    if stored:
        print("  ダッシュボード再生成...")
        build()
    if today_failed:
        sys.exit(1)
    print("  完了")


if __name__ == "__main__":
    main()
