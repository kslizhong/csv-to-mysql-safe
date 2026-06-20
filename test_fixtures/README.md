# Test fixtures for csv-to-mysql-safe

Five small CSVs that each exercise one class of CSV problem the importer handles.

## Files

| File | Purpose | What it tests |
|---|---|---|
| `clean.csv` | Well-formed baseline | Sanity check: 10 rows, 5 columns, all parse cleanly |
| `with_bom.csv` | UTF-8 with `\ufeff` BOM on header | BOM detection & stripping |
| `with_gbk.csv` | GBK-encoded Chinese column names | Encoding detection (`chardet` + `utf-8-sig` fallback) |
| `with_currency.csv` | `$1,234.56` price values | Currency & thousand-separator stripping |
| `messy_dates.csv` | 4 different date formats in one column | `pd.to_datetime(format="mixed")` |

## Regenerate

```bash
python generate.py
```

Each file is regenerated fresh on every run; the script is idempotent.

## Sizes

Each fixture is intentionally small (<500 bytes, 10-20 rows) so the test suite stays fast. The real-world pattern was verified on a 45 MB / 541,909-row dataset; the fixtures prove the *logic*, not the *scale*.
