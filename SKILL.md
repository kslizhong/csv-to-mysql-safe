---
name: csv-to-mysql-safe
description: Use when importing CSV files into MySQL Workbench and previous attempts failed with errors 1064 (syntax), 1146 (table not found), 3948 (LOCAL INFILE disabled), 1366 (incorrect string value), 1262 (row truncated), or when CSV has unknown encoding (BOM, GBK, UTF-16), currency symbols ($£€¥), thousand separators, mixed date formats, embedded delimiters/quotes, or when LOAD DATA is too slow (>10 min for 100k rows). Triggers: dirty CSV import, audit-ready SQL workpaper needed, repeatable cross-file CSV imports, two-phase clean-then-load workflow.
---

# csv-to-mysql-safe

## Overview

**Python preprocess dirty CSV -> LOAD DATA clean CSV into a staging table -> INSERT to a typed final table.** Never let MySQL parse raw, unknown-quality CSV. Never `LOAD DATA` directly into a final table with indexes. Never use the `utf8` charset (use `utf8mb4`).

The bundled `csv_import.py` module does the cleaning, the staging, and the transfer. The bundled `templates/` directory provides DB config and column-type override starters.

## When to Use

Use this skill when any of the following are true:

- Previous `LOAD DATA` failed with MySQL error **1064** (syntax), **1146** (table not found), **3948** (LOCAL INFILE disabled), **1366** (incorrect string value), or **1262** (row truncated).
- The CSV may be UTF-8 with BOM, GBK/GB18030, UTF-16, or unknown encoding.
- The CSV contains currency symbols (`$` `€` `£` `¥`), thousand separators (`1,234.56`), or mixed date formats (`2024-01-15` / `01/15/2024` / `15-01-2024`).
- A direct `LOAD DATA` into a fully-typed, indexed final table runs for >10 minutes on >100k rows.
- You need a **repeatable** import you can re-run for cross-file audits.

## When NOT to Use

- The CSV is small (<5k rows) and the table is empty with no constraints. A single MySQL GUI import is faster.
- The data is already clean and lives in a `.sql` dump. Use `mysql < dump.sql` instead.
- You need streaming/ETL. This module loads the whole DataFrame in memory (OK to ~5M rows; beyond that, chunk it).
- The target is not MySQL (use pandas `to_sql` or a sqlite loader).

## Core Pattern

```
+----------------+       +-----------------+       +-----------------+
|  dirty.csv     |  -->  |  clean.csv      |  -->  |  staging table  |  -->  final table
|  (unknown enc, |       |  (utf-8, LF,    |       |  (VARCHAR(500), |       |  (typed, indexed)
|   BOM, $,,)    |       |   typed dtypes) |       |   no indexes)   |       |
+----------------+       +-----------------+       +-----------------+
   Python/Pandas              Python/Pandas              LOAD DATA             INSERT...SELECT
```

Three boundaries. Each has a single owner. If a step fails, the upstream artifact (the clean CSV) is reusable.

## Quick Reference

| Symptom in source CSV | Fix in `csv_import.py` |
|---|---|
| UTF-8 BOM (`\ufeff`) on first header | `detect_encoding()` returns `utf-8-sig`; column names are stripped automatically |
| GBK / GB18030 / UTF-16 encoded | `chardet` detection + explicit BOM sniff |
| Thousand separators (`1,234.56`) | `_clean_numeric_series()` strips them before `pd.to_numeric` |
| Currency symbols (`$ € £ ¥`) | Same helper, regex `[\$€£¥]` |
| Mixed date formats | `pd.to_datetime(..., format="mixed", errors="coerce")`; column name must hint at date (contains `date`/`time`/`day`) |
| Embedded commas / quotes in fields | `csv.QUOTE_MINIMAL` on write; `skipinitialspace=True` on read |
| `LOAD DATA` slow on indexed table | Staging table has no indexes; transfer is `INSERT...SELECT` |
| MySQL error 1146 (table not found) | `DROP TABLE IF EXISTS` before every `CREATE TABLE` |
| MySQL error 3948 (LOCAL INFILE disabled) | `ensure_local_infile()` runs `SET GLOBAL local_infile=1` and reconnects |
| MySQL error 1064 from inline `--` comments | Use `#` comments in any helper SQL; all template SQL is comment-free |
| Whitespace in headers / fields | `.str.strip()` on every object column; `.strip()` on column names |
| 4-byte chars (emoji, CJK extensions) | Connection uses `charset='utf8mb4'` |

## Implementation

The skill ships one class, `CSVMysqlImporter` (`csv_import.py`):

- `detect_encoding() -> str` — BOM sniff first, `chardet` fallback.
- `detect_delimiter() -> str` — `csv.Sniffer`, falls back to `,`.
- `detect_line_terminator() -> str` — `\n` vs `\r\n`.
- `read_csv() -> DataFrame` — read all as `str`, strip BOM/whitespace, normalize nulls.
- `infer_and_cast_types() -> DataFrame` — auto-detect numeric/datetime/string; respect `column_types` override.
- `save_clean_csv(output_path=None) -> Path` — write UTF-8 (no BOM), LF, `QUOTE_MINIMAL`.
- `ensure_local_infile() -> bool` — `SET GLOBAL local_infile=1`; verify with probe connection.
- `create_staging_table() -> str` — `DROP IF EXISTS` + all `VARCHAR(500) NULL`, no indexes.
- `create_final_table(schema_sql)` — user-supplied DDL with proper types/indexes.
- `load_staging(clean_csv_path) -> int` — `LOAD DATA LOCAL INFILE ... IGNORE 1 ROWS`.
- `transfer_to_final(insert_sql) -> int` — runs the user `INSERT...SELECT`; `INSERT...SELECT` from staging to final.
- `drop_staging()` — cleanup.

Orchestration: `run_phase1()`, `run_phase2()`, or `run()` end-to-end. CLI:

```bash
python csv_import.py data.csv --user root --password SECRET --database ecommerce --table orders \
    --column-types '{"UnitPrice":"float64","Quantity":"int64"}'
```

## Common Mistakes

1. **Skipping Python preprocessing and letting MySQL parse dirty CSV.** MySQL's `LOAD DATA` parser does not understand `$`, `,`-thousand separators, BOMs, or mixed date formats. Result: errors 1262, 1366, 1300. Always clean first.
2. **Using `utf8` instead of `utf8mb4`.** `utf8` in MySQL is a 3-byte subset of UTF-8 and silently truncates 4-byte characters (emoji, rare CJK). Always `utf8mb4` end-to-end.
3. **`LOAD DATA` directly into a final table with indexes and constraints.** 10-100x slower than loading into an empty, unindexed staging table. Staging first, transfer second.
4. **Forgetting `IGNORE 1 ROWS` on `LOAD DATA`.** The header row gets loaded as data; `id` columns collide; everything downstream fails.
5. **Not trimming whitespace from column names and field values.** Excel-exported CSVs frequently have leading/trailing spaces in headers (`" name"` instead of `name`), which silently breaks `INSERT` statements.

## Real-World Impact

This pattern was used on the UCI Online Retail dataset (`data.csv`, 45 MB, 541,909 rows, mixed date formats, mixed encodings):

- **Phase 1 (clean):** ~3 seconds (single pass, all in pandas).
- **Phase 2 (load + transfer):** ~25 seconds (staging `LOAD DATA`) + ~40 seconds (`INSERT...SELECT` to typed/indexed final).
- **Errors before this pattern:** 1064, 1146, 3948, 1366, slow `LOAD DATA`. **Errors after:** 0.

The clean CSV is reusable: every later audit query, export, or re-import reads from the same artifact.
