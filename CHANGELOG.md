# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.1.1] - 2026-06-20

### Fixed
- **`detect_encoding()` upgrade logic**: chardet's 100KB sample missed sparse
  non-ASCII bytes (e.g. GBP pound symbols clustered at deep offsets in a 45MB
  CSV), leading to false "ascii" detection and `UnicodeDecodeError` when
  reading further into the file. Replaced multi-region sampling with a
  full-file scan so any non-ASCII byte anywhere in the file triggers an
  encoding upgrade (utf-8 or gbk).
- Added regression test
  `test_encoding_detection_upgrades_ascii_with_non_ascii_bytes` to lock
  this in.

## [0.1.0] - 2026-06-20

### Added
- Initial release of `csv-to-mysql-safe`.
- Two-phase import pipeline:
  - **Phase 1 (Python)**: auto-detect encoding (BOM, chardet, full-file
    non-ASCII scan), delimiter, line terminator; strip BOM and whitespace;
    unify null tokens; coerce types (numeric / datetime / string) with
    optional `column_types` overrides; emit clean UTF-8 CSV (no BOM, LF).
  - **Phase 2 (MySQL)**: enable `local_infile` on the server; create
    `DROP IF EXISTS` staging table (all VARCHAR, no indexes); `LOAD DATA
    LOCAL INFILE`; optional `INSERT INTO final SELECT ... FROM staging`
    with user-supplied schema and transfer SQL.
- CLI (`csv_import.py`) with `--clean-only` flag for Phase 1 alone.
- 5 test fixtures (clean, with_bom, with_gbk, with_currency, messy_dates)
  plus a generator script.
- 12 unit tests covering encoding, delimiter, BOM, whitespace, null
  normalization, type inference, date parsing, and sqlite smoke test.

### Inspired by
A real MySQL import session against the UCI Online Retail dataset
(541909 rows, 45 MB) that hit errors 1064 (syntax), 1146 (table not
found), 3948 (LOCAL INFILE disabled), 1366 (incorrect string value), and
chronic slowness from indexed LOAD DATA. Every one of those failure modes
is addressed in this skill.