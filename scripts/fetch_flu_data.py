import csv
import io
import json
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

JST = timezone(timedelta(hours=9))
OUTPUT_PATH = Path("docs/data.json")
BASE_URL = "https://id-info.jihs.go.jp/surveillance/idwr/provisional"

PREFECTURES = [
    "全国", "北海道", "青森県", "岩手県", "宮城県", "秋田県", "山形県", "福島県",
    "茨城県", "栃木県", "群馬県", "埼玉県", "千葉県", "東京都", "神奈川県", "新潟県",
    "富山県", "石川県", "福井県", "山梨県", "長野県", "岐阜県", "静岡県", "愛知県",
    "三重県", "滋賀県", "京都府", "大阪府", "兵庫県", "奈良県", "和歌山県", "鳥取県",
    "島根県", "岡山県", "広島県", "山口県", "徳島県", "香川県", "愛媛県", "高知県",
    "福岡県", "佐賀県", "長崎県", "熊本県", "大分県", "宮崎県", "鹿児島県", "沖縄県",
]

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "FluDashboardBot/1.0 (+GitHubActions)"})


def decode_csv_bytes(raw: bytes) -> str:
    """Shift_JIS(CP932) / UTF-8(BOM付き含む) を自動判別してデコード"""
    for enc in ("cp932", "utf-8-sig", "utf-8", "shift_jis"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("cp932", errors="replace")


def parse_teiten_csv(text: str) -> dict[str, float]:
    """IDWR定点CSVから都道府県別のインフルエンザ定点当たり報告数を抽出"""
    rows = list(csv.reader(io.StringIO(text)))
    flu_col_idx = None
    data_start_row = 0

    for i, row in enumerate(rows[:15]):
        for j, cell in enumerate(row):
            if "インフルエンザ" in cell.strip():
                flu_col_idx = j
                if i + 1 < len(rows):
                    sub = rows[i + 1]
                    for offset in (0, 1, 2):
                        if j + offset < len(sub) and (
                            "定当" in sub[j + offset] or "定点当" in sub[j + offset]
                        ):
                            flu_col_idx = j + offset
                            break
                data_start_row = i + 2
                break
        if flu_col_idx is not None:
            break

    if flu_col_idx is None:
        raise ValueError("CSV内にインフルエンザの定点当たり報告数列が見つかりません")

    result: dict[str, float] = {}
    pref_set = set(PREFECTURES)

    for row in rows[data_start_row:]:
        if len(row) <= flu_col_idx:
            continue
        raw_pref = row[0].strip().replace(" ", "").replace(" ", "")
        pref = "全国" if raw_pref in ("総数", "全国") else raw_pref
        if pref not in pref_set:
            continue

        val_str = row[flu_col_idx].strip()
        if val_str in ("", "-", "…", "NA"):
            continue
        try:
            result[pref] = round(float(val_str), 2)
        except ValueError:
            continue

    return result


def load_existing_data() -> dict:
    if OUTPUT_PATH.exists():
        with OUTPUT_PATH.open("r", encoding="utf-8") as f:
            return json.load(f)
    return {
        "updated_at": None,
        "prefectures": PREFECTURES,
        "series": {p: {} for p in PREFECTURES},
        "notes": {
            "baseline_change_week": "2025-W15",
            "baseline_change_text": "2025年第15週よりARIサーベイランス移行に伴い定点数・基準が変更されています。",
        },
    }


def main() -> None:
    now = datetime.now(JST)
    target_years = [now.year - 1, now.year]

    data = load_existing_data()
    series = data.setdefault("series", {p: {} for p in PREFECTURES})
    fetched_count = 0

    for year in target_years:
        y_key = str(year)
        consecutive_404 = 0

        for week in range(1, 54):
            w_key = str(week)
            already_exists = w_key in series.get("全国", {}).get(y_key, {})
            is_recent = year == now.year and week >= max(1, now.isocalendar().week - 2)
            if already_exists and not is_recent:
                consecutive_404 = 0
                continue

            url = f"{BASE_URL}/{year}/{week:02d}/{year}-{week:02d}-teiten.csv"
            try:
                resp = SESSION.get(url, timeout=20)
                if resp.status_code == 404:
                    consecutive_404 += 1
                    # 今年分は未公表週に達したら3週連続404で打ち切り
                    if year == now.year and consecutive_404 >= 3:
                        break
                    continue
                resp.raise_for_status()
                consecutive_404 = 0

                parsed = parse_teiten_csv(decode_csv_bytes(resp.content))
                if parsed:
                    for pref, value in parsed.items():
                        series.setdefault(pref, {}).setdefault(y_key, {})[w_key] = value
                    fetched_count += 1
                    print(f"Fetched {year}-W{week:02d} ({len(parsed)} prefectures)")
                time.sleep(0.1)
            except Exception as exc:
                print(f"Warning: failed to process {url}: {exc}")

    all_points = [
        (int(y), int(w))
        for y, weeks in series.get("全国", {}).items()
        for w in weeks.keys()
    ]
    if all_points:
        latest_year, latest_week = max(all_points)
        data["current_year"] = latest_year
        data["previous_year"] = latest_year - 1
        data["latest_week"] = latest_week
    else:
        data["current_year"] = now.year
        data["previous_year"] = now.year - 1
        data["latest_week"] = None

    if fetched_count > 0 or not OUTPUT_PATH.exists():
        data["updated_at"] = now.isoformat(timespec="seconds")
        OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with OUTPUT_PATH.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(
            f"Saved {OUTPUT_PATH} (fetched {fetched_count} weeks, "
            f"latest: {data['current_year']}-W{data['latest_week']})"
        )
    else:
        print("No new weeks fetched.")


if __name__ == "__main__":
    main()
