import csv
import io
import json
import os
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

JST = timezone(timedelta(hours=9))
OUTPUT_PATH = Path("docs/data.json")
INDEX_URL = os.environ.get(
    "JIHS_INDEX_URL",
    "https://id-info.jihs.go.jp/surveillance/idwr/rapid/",
)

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


def discover_teiten_csv_urls(target_years: list[int]) -> dict[tuple[int, int], str]:
    """
    IDWR速報データページから定点CSV (例: 2026-48-teiten.csv) のリンクを探索する。
    ※JIHS側のページ階層変更時は年別ページURLのパターンをここに合わせて調整。
    """
    found: dict[tuple[int, int], str] = {}
    csv_pattern = re.compile(r"(20\d{2})[-_/]?(\d{2})[-_]?teiten\.csv$", re.IGNORECASE)

    candidate_pages = [INDEX_URL] + [
        urljoin(INDEX_URL, f"{y}/index.html") for y in target_years
    ]

    for page_url in candidate_pages:
        try:
            resp = SESSION.get(page_url, timeout=20)
            if resp.status_code != 200:
                continue
        except requests.RequestException:
            continue

        soup = BeautifulSoup(resp.content, "html.parser")
        for a in soup.find_all("a", href=True):
            abs_url = urljoin(page_url, a["href"])
            m = csv_pattern.search(abs_url)
            if m:
                year, week = int(m.group(1)), int(m.group(2))
                if year in target_years:
                    found[(year, week)] = abs_url

    return found


def parse_teiten_csv(text: str) -> dict[str, float]:
    """
    IDWR定点CSVから都道府県別のインフルエンザ「定点当たり報告数」を抽出する。
    """
    rows = list(csv.reader(io.StringIO(text)))
    flu_col_idx = None
    data_start_row = 0

    # 1. 見出し行から「インフルエンザ」列を特定
    for i, row in enumerate(rows[:15]):
        for j, cell in enumerate(row):
            if "インフルエンザ" in cell.strip():
                flu_col_idx = j
                # 次の行で「定当」列の位置を確認（通常は flu_col_idx + 1）
                if i + 1 < len(rows):
                    sub = rows[i + 1]
                    for offset in (0, 1, 2):
                        if j + offset < len(sub) and "定当" in sub[j + offset]:
                            flu_col_idx = j + offset
                            break
                data_start_row = i + 2
                break
        if flu_col_idx is not None:
            break

    if flu_col_idx is None:
        raise ValueError("CSV内にインフルエンザの定点当たり報告数列が見つかりません")

    # 2. 都道府県行（総数→全国に正規化）を抽出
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

    csv_urls = discover_teiten_csv_urls(target_years)
    fetched_count = 0

    for (year, week), url in sorted(csv_urls.items()):
        y_key, w_key = str(year), str(week)
        # 既に取得済みの週はスキップ（最新年の直近2週のみ速報修正を反映するため再取得）
        already_exists = w_key in series.get("全国", {}).get(y_key, {})
        is_recent = year == now.year and week >= max(1, now.isocalendar().week - 2)
        if already_exists and not is_recent:
            continue

        try:
            resp = SESSION.get(url, timeout=20)
            resp.raise_for_status()
            parsed = parse_teiten_csv(decode_csv_bytes(resp.content))
            for pref, value in parsed.items():
                series.setdefault(pref, {}).setdefault(y_key, {})[w_key] = value
            fetched_count += 1
            print(f"Fetched {year}-W{week:02d} ({len(parsed)} prefectures)")
        except Exception as exc:
            print(f"Warning: failed to process {url}: {exc}")

    # 最新年・最新週のメタ情報を更新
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
        print(f"Saved {OUTPUT_PATH} (updated {fetched_count} weeks)")
    else:
        print("No new weeks fetched.")


if __name__ == "__main__":
    main()
