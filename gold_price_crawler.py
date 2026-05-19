from __future__ import annotations

import re
import sys
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable

import pandas as pd
import requests
from bs4 import BeautifulSoup


# URL lịch sử của giavang.day có dạng:
# https://giavang.day/lich-su/2026-04-01
# Biến {day} sẽ được thay bằng từng ngày trong tháng 4/2026.
BASE_URL = "https://giavang.day/lich-su/{day}"

# Khoảng thời gian cần cào dữ liệu.
START_DATE = date(2026, 4, 1)
END_DATE = date(2026, 4, 30)

# Thư mục chứa các file CSV sau khi cào xong.
OUTPUT_DIR = Path("data")

# 5 thương hiệu lớn thường được dùng để so sánh giá vàng trong nước.
TARGET_BRANDS = ["SJC", "DOJI", "PNJ", "Bảo Tín Minh Châu", "Phú Quý"]


@dataclass(frozen=True)
class ProductRule:
    """Luật nhận diện một loại sản phẩm trong bảng giá của từng thương hiệu."""

    # Loại sản phẩm chuẩn hóa trong output: Vàng miếng hoặc Vàng nhẫn.
    product_type: str

    # Các từ khóa bắt buộc phải xuất hiện trong tên sản phẩm.
    include_any: tuple[str, ...]

    # Các từ khóa nếu xuất hiện thì loại dòng đó ra.
    exclude_any: tuple[str, ...] = ()

    # Các từ khóa ưu tiên nếu có nhiều dòng cùng khớp.
    prefer_any: tuple[str, ...] = ()


# Mỗi thương hiệu đặt tên sản phẩm khác nhau, nên cần luật riêng để lọc đúng:
# - Vàng miếng: thường là SJC 1 lượng, 10 lượng, 1kg hoặc tên "vàng miếng".
# - Vàng nhẫn: thường là nhẫn tròn/trơn 9999 hoặc 999.9.
PRODUCT_RULES: dict[str, tuple[ProductRule, ...]] = {
    "SJC": (
        ProductRule(
            "Vàng miếng",
            include_any=("vàng sjc 1l", "1kg"),
            prefer_any=("hồ chí minh", "miền bắc"),
        ),
        ProductRule(
            "Vàng nhẫn",
            include_any=("vàng nhẫn sjc",),
            prefer_any=("1 chỉ", "2 chỉ", "5 chỉ"),
        ),
    ),
    "DOJI": (
        ProductRule("Vàng miếng", include_any=("sjc",), exclude_any=("nhẫn",)),
        ProductRule("Vàng nhẫn", include_any=("nhẫn", "hưng thịnh vượng")),
    ),
    "PNJ": (
        ProductRule(
            "Vàng miếng",
            include_any=("sjc",),
            exclude_any=("nhẫn", "nữ trang"),
            prefer_any=("tphcm", "hà nội"),
        ),
        ProductRule("Vàng nhẫn", include_any=("nhẫn trơn pnj",)),
    ),
    "Bảo Tín Minh Châu": (
        ProductRule("Vàng miếng", include_any=("vàng miếng",)),
        ProductRule("Vàng nhẫn", include_any=("nhẫn tròn trơn",)),
    ),
    "Phú Quý": (
        ProductRule("Vàng miếng", include_any=("vàng miếng sjc",)),
        ProductRule("Vàng nhẫn", include_any=("nhẫn tròn phú quý",)),
    ),
}


def daterange(start: date, end: date) -> Iterable[date]:
    """Sinh lần lượt từng ngày từ start đến end, bao gồm cả ngày end."""

    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def normalize_text(value: str) -> str:
    """Chuẩn hóa tên sản phẩm để so khớp từ khóa dễ hơn."""

    value = value.lower()
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def parse_vnd(value: str) -> int | None:
    """Chuyển chuỗi giá như '17.370.000đ' thành số nguyên 17370000."""

    digits = re.sub(r"[^\d]", "", value)
    return int(digits) if digits else None


def fetch_soup(day: date, session: requests.Session) -> BeautifulSoup:
    """Tải HTML của một ngày lịch sử và parse bằng BeautifulSoup."""

    url = BASE_URL.format(day=day.isoformat())
    response = session.get(url, timeout=30)

    # Nếu web trả về lỗi 404/500, dòng này sẽ báo lỗi ngay để dễ phát hiện.
    response.raise_for_status()

    return BeautifulSoup(response.text, "html.parser")


def extract_brand_tables(soup: BeautifulSoup) -> dict[str, list[dict[str, object]]]:
    """Lấy các bảng giá theo thương hiệu từ HTML của một ngày."""

    tables: dict[str, list[dict[str, object]]] = {}

    # Trên trang này, tên thương hiệu nằm ở thẻ h2,
    # bảng giá tương ứng nằm ở table ngay sau h2 đó.
    for heading in soup.find_all("h2"):
        brand = heading.get_text(" ", strip=True)
        if brand not in TARGET_BRANDS:
            continue

        table = heading.find_next("table")
        if table is None:
            continue

        rows: list[dict[str, object]] = []
        for tr in table.find_all("tr")[1:]:
            # Bỏ dòng header, mỗi dòng còn lại thường có:
            # tên sản phẩm, giá mua, giá bán, chênh lệch.
            cells = [cell.get_text(" ", strip=True) for cell in tr.find_all(["td", "th"])]
            if len(cells) < 3:
                continue

            buy = parse_vnd(cells[1])
            sell = parse_vnd(cells[2])
            if buy is None or sell is None:
                continue

            rows.append(
                {
                    # Giữ tên sản phẩm gốc để người đọc kiểm tra lại.
                    "raw_product": cells[0],

                    # Tên đã chuẩn hóa dùng cho bước match_product().
                    "raw_product_norm": normalize_text(cells[0]),

                    # Giá trên giavang.day là VND/chỉ.
                    "buy_vnd_per_chi": buy,
                    "sell_vnd_per_chi": sell,
                }
            )
        tables[brand] = rows

    return tables


def match_product(rows: list[dict[str, object]], rule: ProductRule) -> dict[str, object] | None:
    """Chọn dòng sản phẩm phù hợp nhất với luật lọc."""

    candidates = []
    for row in rows:
        text = str(row["raw_product_norm"])

        # Dòng sản phẩm phải chứa đủ các từ khóa bắt buộc.
        if not all(token in text for token in rule.include_any):
            continue

        # Nếu chứa từ khóa cần loại bỏ thì bỏ qua.
        if any(token in text for token in rule.exclude_any):
            continue

        # Nếu nhiều dòng cùng khớp, dòng có nhiều từ khóa ưu tiên hơn sẽ được chọn.
        score = sum(token in text for token in rule.prefer_any)
        candidates.append((score, row))

    if not candidates:
        return None

    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def crawl_gold_prices(delay_seconds: float = 0.4) -> pd.DataFrame:
    """Cào dữ liệu từ START_DATE đến END_DATE và trả về DataFrame."""

    # Dùng Session để tái sử dụng kết nối HTTP và gắn User-Agent giống trình duyệt.
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0"})

    records: list[dict[str, object]] = []
    for day in daterange(START_DATE, END_DATE):
        # Tải và parse HTML của từng ngày.
        soup = fetch_soup(day, session)
        brand_tables = extract_brand_tables(soup)
        source_url = BASE_URL.format(day=day.isoformat())

        # Với mỗi ngày, tạo đủ 5 thương hiệu x 2 loại sản phẩm.
        # Nếu trang nguồn thiếu dữ liệu, dòng vẫn được giữ nhưng giá là None/NaN.
        for brand in TARGET_BRANDS:
            rows = brand_tables.get(brand, [])
            for rule in PRODUCT_RULES[brand]:
                product = match_product(rows, rule)

                record = {
                    "date": day.isoformat(),
                    "brand": brand,
                    "product_type": rule.product_type,
                    "product_name": None,
                    "buy_vnd_per_chi": None,
                    "sell_vnd_per_chi": None,
                    "buy_vnd_per_luong": None,
                    "sell_vnd_per_luong": None,
                    "source_url": source_url,
                }

                if product:
                    # Web trả giá theo chỉ; 1 lượng = 10 chỉ.
                    buy = int(product["buy_vnd_per_chi"])
                    sell = int(product["sell_vnd_per_chi"])
                    record.update(
                        {
                            "product_name": product["raw_product"],
                            "buy_vnd_per_chi": buy,
                            "sell_vnd_per_chi": sell,
                            "buy_vnd_per_luong": buy * 10,
                            "sell_vnd_per_luong": sell * 10,
                        }
                    )

                records.append(record)

        # Nghỉ nhẹ giữa các request để tránh gửi quá dồn dập vào website.
        time.sleep(delay_seconds)

    return pd.DataFrame(records)


def main() -> None:
    """Chạy crawler và xuất các file CSV."""

    # Tránh lỗi in tiếng Việt trên Windows console.
    sys.stdout.reconfigure(encoding="utf-8")

    OUTPUT_DIR.mkdir(exist_ok=True)
    df = crawl_gold_prices()

    # File đầy đủ: 30 ngày x 5 thương hiệu x 2 loại vàng = 300 dòng.
    csv_path = OUTPUT_DIR / "gold_prices_vn_2026_04.csv"
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")

    # File chỉ gồm các dòng có đủ giá mua và giá bán.
    available = df.dropna(subset=["buy_vnd_per_luong", "sell_vnd_per_luong"]).copy()
    available_path = OUTPUT_DIR / "gold_prices_vn_2026_04_available.csv"
    available.to_csv(available_path, index=False, encoding="utf-8-sig")

    # File các dòng bị thiếu dữ liệu trên trang nguồn.
    missing = df[df["buy_vnd_per_luong"].isna() | df["sell_vnd_per_luong"].isna()].copy()
    missing_path = OUTPUT_DIR / "gold_prices_vn_2026_04_missing.csv"
    missing.to_csv(missing_path, index=False, encoding="utf-8-sig")

    # Thống kê mỗi thương hiệu/loại vàng có bao nhiêu ngày có dữ liệu.
    summary = (
        df.assign(has_price=df["buy_vnd_per_luong"].notna() & df["sell_vnd_per_luong"].notna())
        .groupby(["brand", "product_type"], as_index=False)["has_price"]
        .sum()
        .rename(columns={"has_price": "days_with_data"})
    )
    summary_path = OUTPUT_DIR / "gold_prices_vn_2026_04_summary.csv"
    summary.to_csv(summary_path, index=False, encoding="utf-8-sig")

    # In kết quả để biết script đã chạy xong và lưu ở đâu.
    print(f"Saved {len(df)} rows to {csv_path}")
    print(f"Saved {len(available)} available price rows to {available_path}")
    print(f"Saved {len(missing)} missing rows to {missing_path}")
    print(f"Saved coverage summary to {summary_path}")
    print(summary.to_string(index=False))


if __name__ == "__main__":
    # Khi chạy: python gold_price_crawler.py
    # Python sẽ gọi main() để bắt đầu cào dữ liệu.
    main()
