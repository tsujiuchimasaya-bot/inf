import csv
import io
import json
import time
import unicodedata
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

JST = timezone(timedelta(hours=9))
OUTPUT_PATH = Path("docs/data.json")
BASE_URL = "https://id-info.jihs.go.jp/surveillance/idwr/provisional"
SCHEMA_VERSION = 2

DISEASES = ("flu", "covid")

PREFECTURES = [
    "全国", "北海道", "青森県", "岩手県", "宮城県", "秋田県", "山形県", "福島県",
    "茨城県", "栃木県", "群馬県", "埼玉県", "千葉県", "東京都", "神奈川県", "新潟県",
    "富山県", "石川県", "福井県", "山梨県", "長野県", "岐阜県", "静岡県", "愛知県",
    "三重県", "滋賀県", "京都府", "大阪府", "兵庫県", "奈良県", "和歌山県", "鳥取県",
    "島根県", "岡山県", "広島県", "山口県", "徳島県", "香川県", "愛媛県", "高知県",
    "福岡県", "佐賀県", "長崎県", "熊本県", "大分県", "宮崎県", "鹿児島県", "沖縄県",
]

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "FluDashboardBot/2.0 (+GitHubActions)"})


def decode_csv_bytes(raw: bytes) -> str:
    """Shift_JIS(CP932) / UTF-8(BOM付き含む) を自動判別してデコード"""
    for enc in ("cp932", "utf-8-sig", "utf-8", "shift_jis"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("cp932", errors="replace")


def match_disease(cell_text: str) -> str | None:
    """見出しセルから対象疾患（flu / covid）を判定"""
    norm = unicodedata.normalize("NFKC", cell_text).strip()
    upper = norm.upper()
    if "インフルエンザ" in norm and "菌" not in norm:
        return "flu"
    if "COVID-19" in upper or "COVID19" in upper or "新型コロナ" in norm:
        return "covid"
    return None


def parse_teiten_csv(text: str) -> dict[str, dict[str, float]]:
    """
    IDWR定点CSVから都道府県別のインフルエンザ・COVID-19の
    定点当たり報告数を抽出する（複数セクション構成にも対応）。
    """
    rows = list(csv.reader(io.StringIO(text)))
    result: dict[str, dict[str, float]] = {d: {} for d in DISEASES}
    pref_set = set(PREFECTURES)

    active_cols: dict[str, int] = {}
    skip_row_idx = -1

    for i, row in enumerate(rows):
        if i == skip_row_idx:
            continue
        if not row:
            continue

        # 対象疾患の見出し行を検出
        matched_in_row: dict[str, int] = {}
        for j, cell in enumerate(row):
            disease = match_disease(cell)
            if disease and disease not in matched_in_row:
                col_idx = j
                if i + 1 < len(rows):
                    sub = rows[i + 1]
                    for offset in (0, 1, 2):
                        if j + offset < len(sub) and (
                            "定当" in sub[j + offset] or "定点当" in sub[j + offset]
                        ):
                            col_idx = j + offset
                            break
                matched_in_row[disease] = col_idx

        if matched_in_row:
            active_cols = matched_in_row
            skip_row_idx = i + 1
            continue

        # 別の表（小児科・基幹定点など）が始まったらアクティブ列を解除
        first_cell = row[0].strip().replace(" ", "").replace(" ", "")
        if first_cell in ("都道府県", "報告数"):
            active_cols = {}
            continue

        if not active_cols:
            continue

        pref = "全国" if first_cell in ("総数", "全国") else first_cell
        if pref not in pref_set:
            continue

        for disease, col_idx in active_cols.items():
            if pref in result[disease] or len(row) <= col_idx:
                continue
            val_str = row[col_idx].strip()
            if val_str in ("", "-", "…", "NA"):
                continue
            try:
                result[disease][pref] = round(float(val_str), 2)
            except ValueError:
                continue

    return result


def create_empty_data() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": None,
        "prefectures": PREFECTURES,
        "fetched_weeks": [],
        "diseases": {
            "flu": {p: {} for p in PREFECTURES},
            "covid": {p: {} for p in PREFECTURES},
        },
        "notes": {
            "baseline_change_week": "2025-W15",
            "baseline_change_text": "2025年第15週よりARIサーベイランス移行に伴い定点数・基準が変更されています。",
        },
    }


def load_existing_data() -> dict:
    if OUTPUT_PATH.exists():
        with OUTPUT_PATH.open("r", encoding="utf-8") as f:
            existing = json.load(f)
        # 旧形式（v1）の場合は自動で新形式へ再構築する
        if existing.get("schema_version") == SCHEMA_VERSION:
            return existing
        print("Detected legacy data.json schema; rebuilding for flu + covid.")
    return create_empty_data()


def main() -> None:
    now = datetime.now(JST)
    target_years = [now.year - 1, now.year]

    data = load_existing_data()
    diseases_map = data.setdefault(
        "diseases",
        {d: {p: {} for p in PREFECTURES} for d in DISEASES},
    )
    fetched_set = set(data.get("fetched_weeks", []))
    fetched_count = 0

    for year in target_years:
        y_key = str(year)
        consecutive_404 = 0

        for week in range(1, 54):
            w_key = str(week)
            wk_id = f"{year}-{week:02d}"
            is_recent = year == now.year and week >= max(1, now.isocalendar().week - 2)
            if wk_id in fetched_set and not is_recent:
                consecutive_404 = 0
                continue

            url = f"{BASE_URL}/{year}/{week:02d}/{year}-{week:02d}-teiten.csv"
            try:
                resp = SESSION.get(url, timeout=20)
                if resp.status_code == 404:
                    consecutive_404 += 1
                    if year == now.year and consecutive_404 >= 3:
                        break
                    continue
                resp.raise_for_status()
                consecutive_404 = 0

                parsed = parse_teiten_csv(decode_csv_bytes(resp.content))
                if parsed["flu"] or parsed["covid"]:
                    for d in DISEASES:
                        for pref, value in parsed[d].items():
                            diseases_map.setdefault(d, {}).setdefault(pref, {}).setdefault(y_key, {})[w_key] = value
                    fetched_set.add(wk_id)
                    fetched_count += 1
                    print(
                        f"Fetched {wk_id} "
                        f"(flu: {len(parsed['flu'])}, covid: {len(parsed['covid'])})"
                    )
                time.sleep(0.1)
            except Exception as exc:
                print(f"Warning: failed to process {url}: {exc}")

    data["fetched_weeks"] = sorted(fetched_set)

    all_points = [
        (int(y), int(w))
        for y, weeks in diseases_map.get("flu", {}).get("全国", {}).items()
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
