"""Generate dirty CSV fixtures for testing csv_import.py.

Run from this directory:  python generate.py
Produces 5 files that each exercise a specific class of CSV problem.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

HERE = Path(__file__).parent


def _save(df: pd.DataFrame, name: str, **kwargs) -> Path:
    out = HERE / name
    df.to_csv(out, index=False, **kwargs)
    print(f"  wrote {out}  rows={len(df)}  size={out.stat().st_size}B")
    return out


def make_clean() -> Path:
    """Standard, well-formed CSV."""
    df = pd.DataFrame(
        {
            "id": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
            "product": ["A", "B", "C", "A", "B", "C", "A", "B", "C", "A"],
            "quantity": [10, 20, 30, 40, 50, 60, 70, 80, 90, 100],
            "price": [1.50, 2.50, 3.50, 4.50, 5.50, 6.50, 7.50, 8.50, 9.50, 10.50],
            "order_date": [
                "2024-01-01 10:00:00",
                "2024-01-02 11:00:00",
                "2024-01-03 12:00:00",
                "2024-01-04 13:00:00",
                "2024-01-05 14:00:00",
                "2024-01-06 15:00:00",
                "2024-01-07 16:00:00",
                "2024-01-08 17:00:00",
                "2024-01-09 18:00:00",
                "2024-01-10 19:00:00",
            ],
        }
    )
    return _save(df, "clean.csv")


def make_with_bom() -> Path:
    """UTF-8 with BOM (\\ufeff) prefix on the first header."""
    df = pd.DataFrame(
        {
            "id": list(range(1, 11)),
            "name": [f"item_{i}" for i in range(1, 11)],
            "value": [i * 1.25 for i in range(1, 11)],
        }
    )
    out = HERE / "with_bom.csv"
    # Write via bytes so we can prepend the BOM
    csv_text = df.to_csv(index=False)
    out.write_bytes(b"\xef\xbb\xbf" + csv_text.encode("utf-8"))
    print(f"  wrote {out}  rows={len(df)}  size={out.stat().st_size}B")
    return out


def make_with_gbk() -> Path:
    """GBK-encoded CSV with Chinese product names."""
    df = pd.DataFrame(
        {
            "id": list(range(1, 11)),
            "产品名称": [
                "苹果",
                "香蕉",
                "橘子",
                "葡萄",
                "西瓜",
                "草莓",
                "蓝莓",
                "芒果",
                "菠萝",
                "樱桃",
            ],
            "价格": [5.0, 3.0, 4.0, 8.0, 15.0, 12.0, 20.0, 7.0, 10.0, 25.0],
        }
    )
    out = HERE / "with_gbk.csv"
    df.to_csv(out, index=False, encoding="gbk")
    print(f"  wrote {out}  rows={len(df)}  size={out.stat().st_size}B")
    return out


def make_with_currency() -> Path:
    """Numeric columns contaminated with $ and thousand separators."""
    df = pd.DataFrame(
        {
            "id": list(range(1, 11)),
            "product": [f"P{i}" for i in range(1, 11)],
            "UnitPrice": [
                "$1,234.56",
                "$2,345.67",
                "$3,456.78",
                "$4,567.89",
                "$5,678.90",
                "$6,789.01",
                "$7,890.12",
                "$8,901.23",
                "$9,012.34",
                "$10,123.45",
            ],
            "Quantity": [10, 20, 30, 40, 50, 60, 70, 80, 90, 100],
        }
    )
    return _save(df, "with_currency.csv")


def make_messy_dates() -> Path:
    """Three different date formats interleaved."""
    formats = [
        ("2024-01-15", "2024-02-20", "2024-03-25"),
        ("01/15/2024", "02/20/2024", "03/25/2024"),
        ("15-01-2024", "20-02-2024", "25-03-2024"),
        ("2024.04.01", "2024.04.15", "2024.04.30"),
        ("2024/05/01", "2024/05/15", "2024/05/30"),
    ]
    rows: list[dict] = []
    for i, (d1, d2, d3) in enumerate(formats, start=1):
        for j, d in enumerate((d1, d2, d3), start=1):
            rows.append(
                {
                    "id": (i - 1) * 3 + j,
                    "event_date": d,
                    "value": (i - 1) * 3 + j,
                }
            )
    # Add 5 more rows to make >=10 with a fourth format
    extra = [
        ("2024-06-01 10:00:00", 16),
        ("06/15/2024 11:00:00", 17),
        ("2024.07.01", 18),
        ("07/15/2024", 19),
        ("2024-08-01 09:30:00", 20),
    ]
    for d, vid in extra:
        rows.append({"id": vid, "event_date": d, "value": vid})
    df = pd.DataFrame(rows)
    return _save(df, "messy_dates.csv")


def main() -> None:
    print("generating dirty-CSV fixtures:")
    make_clean()
    make_with_bom()
    make_with_gbk()
    make_with_currency()
    make_messy_dates()
    print("done.")


if __name__ == "__main__":
    main()
