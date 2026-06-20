"""Two-phase CSV to MySQL importer.

Phase 1: Python preprocessing of dirty CSV (encoding, BOM, delimiters,
         currency symbols, thousand separators, mixed date formats).
Phase 2: MySQL LOAD DATA LOCAL INFILE into a staging table, then
         transfer to a final table with proper types/indexes.

Designed to recover from common failure modes:
- MySQL error 1064 (syntax): caused by hidden chars / bad delimiters
- MySQL error 1146 (table not found): caused by segmented scripts
- MySQL error 3948 (LOCAL INFILE disabled): server/client flags
- MySQL error 1366 (incorrect string value): utf8 vs utf8mb4, BOM
- MySQL error 1262 (row truncated): thousand separators, currency symbols
- Slow LOAD DATA: direct load into indexed final table
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import chardet
import pandas as pd
import pymysql
import yaml


# Default null tokens to coerce to NaN
DEFAULT_NA_VALUES = ["", "NA", "N/A", "N/A", r"\N", "null", "NULL", "None"]

# Regex patterns for numeric cleaning
_CURRENCY_RE = re.compile(r"[\$€£¥]")
_THOUSAND_RE = re.compile(r",")

# Date column hints (lowercase substrings)
_DATE_HINTS = ("date", "time", "day", "timestamp")


class CSVMysqlImporter:
    """Two-phase CSV to MySQL importer with automatic dirty-data cleaning."""

    def __init__(
        self,
        csv_path: str,
        db_config: Dict[str, Any],
        table_name: str,
        column_types: Optional[Dict[str, str]] = None,
        verbose: bool = True,
    ) -> None:
        """Initialize importer.

        Args:
            csv_path: Path to the input CSV file.
            db_config: MySQL connection parameters (host, port, user,
                password, database, charset, local_infile).
            table_name: Target table name (used for staging & final).
            column_types: Optional override mapping column name -> pandas dtype.
            verbose: If True, print progress messages.
        """
        self.csv_path = Path(csv_path)
        self.db_config = dict(db_config)
        self.table_name = table_name
        self.column_types = column_types or {}
        self.verbose = verbose

        # State populated during processing
        self.encoding: Optional[str] = None
        self.delimiter: Optional[str] = None
        self.line_terminator: Optional[str] = None
        self.df: Optional[pd.DataFrame] = None
        self.clean_csv_path: Optional[Path] = None
        self.errors: List[str] = []
        self.warnings: List[str] = []
        self.staging_table: str = f"{table_name}_staging"

    # ------------------------------------------------------------------
    # Logging helper
    # ------------------------------------------------------------------
    def _log(self, msg: str) -> None:
        if self.verbose:
            print(f"[csv-import] {msg}", flush=True)

    def _record_error(self, method: str, exc: Exception) -> None:
        msg = f"{method} failed: {type(exc).__name__}: {exc}"
        self.errors.append(msg)
        self._log(f"ERROR: {msg}")

    # ------------------------------------------------------------------
    # Phase 1: CSV inspection
    # ------------------------------------------------------------------
    def detect_encoding(self) -> str:
        """Detect file encoding using chardet + multi-region sampling.

        chardet can miss non-ASCII bytes in sparse regions (e.g. £ symbols
        deep in a 45MB mostly-ASCII file would still detect as "ascii" from
        the first 100KB). To catch this, we sample multiple regions across
        the whole file and verify the detected encoding actually decodes them.

        Returns:
            Detected encoding string suitable for pandas/open().
        """
        try:
            raw = self.csv_path.read_bytes()[: 100 * 1024]
            # BOMs are definitive
            if raw.startswith(b"\xef\xbb\xbf"):
                self.encoding = "utf-8-sig"
                self._log(f"detected encoding: {self.encoding} (BOM)")
                return self.encoding
            if raw.startswith(b"\xff\xfe"):
                self.encoding = "utf-16-le"
                self._log(f"detected encoding: {self.encoding} (BOM)")
                return self.encoding
            if raw.startswith(b"\xfe\xff"):
                self.encoding = "utf-16-be"
                self._log(f"detected encoding: {self.encoding} (BOM)")
                return self.encoding

            detected = chardet.detect(raw)
            self.encoding = detected.get("encoding") or "utf-8"
            # chardet often guesses utf-8 for GBK; sanity check
            if self.encoding and self.encoding.lower().startswith("gb"):
                self.encoding = "gbk"

            # chardet often guesses "ascii" for files with sparse non-ASCII
            # bytes deep in the file. Verify by sampling multiple regions.
            if self.encoding and self.encoding.lower() in ("ascii", "us-ascii", ""):
                upgraded = self._detect_non_ascii_regions()
                if upgraded:
                    self.encoding = upgraded
            # Final verification: try decoding a small sample with the
            # detected encoding. If it fails, fall back to UTF-8.
            try:
                raw[:1024].decode(self.encoding)
            except (UnicodeDecodeError, LookupError):
                self.encoding = "utf-8"

            self._log(f"detected encoding: {self.encoding}")
            return self.encoding
        except Exception as exc:  # noqa: BLE001
            self._record_error("detect_encoding", exc)
            self.encoding = "utf-8"
            return self.encoding

    def _detect_non_ascii_regions(self) -> Optional[str]:
        """Full-file scan for non-ASCII bytes. chardet's 100KB sample can
        miss sparse non-ASCII bytes that only appear later in the file
        (e.g. £ symbols clustered at specific offsets in a 45MB CSV).

        Returns:
            'utf-8' / 'gbk' if non-ASCII bytes are found and decode cleanly,
            or None if the file is truly pure ASCII.
        """
        try:
            with self.csv_path.open("rb") as f:
                # Try UTF-8 first (most common worldwide)
                f.seek(0)
                try:
                    data = f.read()
                    data.decode("utf-8")
                    if any(b > 0x7F for b in data):
                        return "utf-8"
                    return None  # truly pure ASCII
                except UnicodeDecodeError:
                    pass
                # Try GBK (common Chinese encoding)
                f.seek(0)
                try:
                    data = f.read()
                    data.decode("gbk")
                    if any(b > 0x7F for b in data):
                        return "gbk"
                except UnicodeDecodeError:
                    pass
            return None
        except Exception:  # noqa: BLE001
            return None

    def detect_delimiter(self) -> str:
        """Detect field delimiter using csv.Sniffer.

        Returns:
            Detected delimiter (defaults to ',').
        """
        try:
            if self.encoding is None:
                self.detect_encoding()
            with self.csv_path.open("r", encoding=self.encoding, newline="") as f:
                sample = f.read(8192)
            try:
                self.delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
            except csv.Error:
                self.delimiter = ","
            self._log(f"detected delimiter: {repr(self.delimiter)}")
            return self.delimiter
        except Exception as exc:  # noqa: BLE001
            self._record_error("detect_delimiter", exc)
            self.delimiter = ","
            return self.delimiter

    def detect_line_terminator(self) -> str:
        """Detect line terminator (\n vs \r\n).

        Returns:
            Line terminator string ("\n" or "\r\n").
        """
        try:
            with self.csv_path.open("rb") as f:
                head = f.read(4096)
            if b"\r\n" in head:
                self.line_terminator = "\r\n"
            else:
                self.line_terminator = "\n"
            self._log(f"detected line terminator: {repr(self.line_terminator)}")
            return self.line_terminator
        except Exception as exc:  # noqa: BLE001
            self._record_error("detect_line_terminator", exc)
            self.line_terminator = "\n"
            return self.line_terminator

    # ------------------------------------------------------------------
    # Phase 1: Read & clean
    # ------------------------------------------------------------------
    def read_csv(self) -> pd.DataFrame:
        """Read CSV into a DataFrame, all columns as strings first.

        Performs:
        - BOM stripping from column names
        - Whitespace trimming on column names and string cells
        - NaN coercion for common null tokens
        - Permissive bad-line handling

        Returns:
            DataFrame with string-dtype columns (cleaned).
        """
        try:
            if self.encoding is None:
                self.detect_encoding()
            if self.delimiter is None:
                self.detect_delimiter()
            if self.line_terminator is None:
                self.detect_line_terminator()

            read_kwargs: Dict[str, Any] = {
                "filepath_or_buffer": str(self.csv_path),
                "encoding": self.encoding,
                "sep": self.delimiter,
                "dtype": str,
                "keep_default_na": False,
                "na_values": list(DEFAULT_NA_VALUES),
                "skipinitialspace": True,
            }

            try:
                df = pd.read_csv(**read_kwargs, engine="python", on_bad_lines="warn")
            except TypeError:
                # older pandas without on_bad_lines
                df = pd.read_csv(**read_kwargs, engine="python")

            # Strip BOM/whitespace from column names
            df.columns = [
                str(c).replace("\ufeff", "").strip() for c in df.columns
            ]
            # Drop any fully-empty columns that the parser invented
            df = df.dropna(axis=1, how="all")

            # Strip whitespace from all object (string) cells
            for col in df.select_dtypes(include=["object", "string"]).columns:
                df[col] = df[col].astype("string").str.strip()

            self.df = df
            self._log(
                f"read CSV: {len(df)} rows, {len(df.columns)} columns: "
                f"{list(df.columns)[:6]}{'...' if len(df.columns) > 6 else ''}"
            )
            return df
        except Exception as exc:  # noqa: BLE001
            self._record_error("read_csv", exc)
            raise

    def _looks_like_date_column(self, col_name: str) -> bool:
        lowered = col_name.lower()
        return any(hint in lowered for hint in _DATE_HINTS)

    def _clean_numeric_series(self, s: "pd.Series") -> "pd.Series":
        """Strip currency symbols and thousand separators, then cast to numeric."""
        cleaned = s.astype("string").str.replace(_CURRENCY_RE, "", regex=True)
        cleaned = cleaned.str.replace(",", "", regex=False)
        result = pd.to_numeric(cleaned, errors="coerce")
        # Force a Series so the type checker and pandas 2/3 stay happy
        return pd.Series(result, index=s.index)

    def infer_and_cast_types(self) -> pd.DataFrame:
        """Infer column types (numeric / datetime / string) and cast.

        column_types override (e.g. {"UnitPrice": "float64"}).
        """
        try:
            if self.df is None:
                self.read_csv()
            assert self.df is not None

            for col in list(self.df.columns):
                col_series: "pd.Series" = self.df[col]  # type: ignore[assignment]
                override = self.column_types.get(col)
                if override == "datetime64[ns]" or (
                    isinstance(override, str) and "datetime" in override
                ):
                    self.df[col] = pd.to_datetime(  # type: ignore[index]
                        col_series, format="mixed", errors="coerce"
                    )
                    continue
                if override in ("int64", "float64", "numeric"):
                    cleaned = self._clean_numeric_series(col_series)
                    if override == "int64":
                        self.df[col] = cleaned.astype("Int64")  # type: ignore[index]
                    else:
                        self.df[col] = cleaned  # type: ignore[index]
                    continue
                if override == "string":
                    continue
                if override is not None:
                    # Try generic conversion
                    try:
                        self.df[col] = col_series.astype(override)  # type: ignore[index]
                    except (ValueError, TypeError):
                        self.warnings.append(
                            f"column '{col}': override '{override}' failed, kept as string"
                        )
                    continue

                # Auto-detect
                if self._looks_like_date_column(col):
                    parsed = pd.to_datetime(
                        col_series, format="mixed", errors="coerce"
                    )
                    non_null = int(col_series.notna().sum())
                    parsed_ok = int(parsed.notna().sum())
                    if non_null and parsed_ok / non_null >= 0.8:
                        self.df[col] = parsed  # type: ignore[index]
                        continue
                    self.warnings.append(
                        f"column '{col}': date hint matched but <80% parsed, kept as string"
                    )
                else:
                    numeric = self._clean_numeric_series(col_series)
                    non_null = int(col_series.notna().sum())
                    if non_null and int(numeric.notna().sum()) / non_null >= 0.9:
                        # Use Int64 when all non-null values are whole numbers
                        is_whole = (numeric.dropna() % 1 == 0).all()  # type: ignore[union-attr]
                        if is_whole:
                            self.df[col] = numeric.astype("Int64")  # type: ignore[index]
                        else:
                            self.df[col] = numeric  # type: ignore[index]
                        continue
                # default: keep as string
                self.df[col] = col_series.astype("string")  # type: ignore[index]

            self._log(f"type inference complete; dtypes:\n{self.df.dtypes}")
            return self.df
        except Exception as exc:  # noqa: BLE001
            self._record_error("infer_and_cast_types", exc)
            raise

    def clean_data(self) -> pd.DataFrame:
        """Run read + type inference (full Phase 1 pipeline)."""
        self.read_csv()
        self.infer_and_cast_types()
        assert self.df is not None
        self._log(f"cleaned: {len(self.df)} rows, {len(self.df.columns)} columns")
        return self.df

    def save_clean_csv(self, output_path: Optional[str] = None) -> Path:
        """Save the cleaned DataFrame as UTF-8 (no BOM), LF-terminated CSV.

        Args:
            output_path: Optional explicit path. Defaults to
                <input>.clean.csv next to the source.

        Returns:
            Path to the written clean CSV.
        """
        try:
            if self.df is None:
                self.clean_data()
            assert self.df is not None

            out = Path(output_path) if output_path else self.csv_path.with_suffix(
                ".clean.csv"
            )
            # Serialize datetimes to ISO strings (MySQL friendly)
            df_to_write = self.df.copy()
            for col in df_to_write.select_dtypes(include="datetime").columns:
                df_to_write[col] = df_to_write[col].dt.strftime("%Y-%m-%d %H:%M:%S")

            df_to_write.to_csv(
                out,
                index=False,
                encoding="utf-8",
                lineterminator="\n",
                quoting=csv.QUOTE_MINIMAL,
            )
            self.clean_csv_path = out
            self._log(f"wrote clean CSV: {out} ({out.stat().st_size} bytes)")
            return out
        except Exception as exc:  # noqa: BLE001
            self._record_error("save_clean_csv", exc)
            raise

    # ------------------------------------------------------------------
    # Phase 2: MySQL
    # ------------------------------------------------------------------
    def _connect(self, *, with_local_infile: bool = True) -> pymysql.connections.Connection:
        cfg = dict(self.db_config)
        cfg["local_infile"] = bool(with_local_infile and cfg.get("local_infile", True))
        cfg.setdefault("charset", "utf8mb4")
        return pymysql.connect(**cfg)

    def ensure_local_infile(self) -> bool:
        """Enable local_infile on the server and verify the client flag works.

        Returns:
            True if the server now reports local_infile=ON, else False.
        """
        try:
            conn = self._connect(with_local_infile=False)
            try:
                with conn.cursor() as cur:
                    cur.execute("SET GLOBAL local_infile = 1")
                    cur.execute("SHOW VARIABLES LIKE 'local_infile'")
                    row = cur.fetchone()
                    self._log(f"server local_infile status: {row}")
                conn.commit()
            finally:
                conn.close()
            # Probe with a client that has local_infile enabled
            test_conn = self._connect(with_local_infile=True)
            test_conn.close()
            return True
        except Exception as exc:  # noqa: BLE001
            self._record_error("ensure_local_infile", exc)
            return False

    def create_staging_table(self) -> str:
        """Create a permissive staging table (all VARCHAR(500), no indexes).

        Returns:
            Staging table name.
        """
        try:
            if self.df is None:
                self.clean_data()
            assert self.df is not None
            conn = self._connect()
            try:
                with conn.cursor() as cur:
                    cur.execute(f"DROP TABLE IF EXISTS `{self.staging_table}`")
                    cols = ", ".join(
                        f"`{c}` VARCHAR(500) NULL" for c in self.df.columns
                    )
                    cur.execute(
                        f"CREATE TABLE `{self.staging_table}` ({cols}) "
                        "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
                    )
                conn.commit()
            finally:
                conn.close()
            self._log(f"created staging table: {self.staging_table}")
            return self.staging_table
        except Exception as exc:  # noqa: BLE001
            self._record_error("create_staging_table", exc)
            raise

    def create_final_table(self, schema_sql: str) -> None:
        """Create the final table from user-supplied DDL.

        Args:
            schema_sql: Full CREATE TABLE statement (must include the table
                name matching self.table_name).
        """
        try:
            conn = self._connect()
            try:
                with conn.cursor() as cur:
                    cur.execute(f"DROP TABLE IF EXISTS `{self.table_name}`")
                    cur.execute(schema_sql)
                conn.commit()
            finally:
                conn.close()
            self._log(f"created final table: {self.table_name}")
        except Exception as exc:  # noqa: BLE001
            self._record_error("create_final_table", exc)
            raise

    def load_staging(self, clean_csv_path: Optional[str] = None) -> int:
        """LOAD DATA LOCAL INFILE the clean CSV into the staging table.

        Args:
            clean_csv_path: Override path to the clean CSV. Defaults to
                the most recent self.clean_csv_path.

        Returns:
            Number of rows loaded (as reported by ROW_COUNT()).
        """
        try:
            csv_file = Path(clean_csv_path) if clean_csv_path else self.clean_csv_path
            if csv_file is None:
                raise ValueError("no clean CSV available; run Phase 1 first")
            conn = self._connect(with_local_infile=True)
            try:
                with conn.cursor() as cur:
                    # Local path needs forward slashes per MySQL spec
                    path_for_sql = str(csv_file).replace("\\", "/")
                    sql = (
                        f"LOAD DATA LOCAL INFILE '{path_for_sql}' "
                        f"INTO TABLE `{self.staging_table}` "
                        "CHARACTER SET utf8mb4 "
                        "FIELDS TERMINATED BY ',' "
                        "ENCLOSED BY '\"' "
                        "LINES TERMINATED BY '\\n' "
                        "IGNORE 1 ROWS"
                    )
                    cur.execute(sql)
                    rows = cur.rowcount
                conn.commit()
            finally:
                conn.close()
            self._log(f"loaded {rows} rows into {self.staging_table}")
            return rows
        except Exception as exc:  # noqa: BLE001
            self._record_error("load_staging", exc)
            raise

    def transfer_to_final(self, insert_sql: str) -> int:
        """Execute the user-supplied INSERT INTO final SELECT FROM staging.

        Args:
            insert_sql: Full INSERT statement.

        Returns:
            Number of rows transferred.
        """
        try:
            conn = self._connect()
            try:
                with conn.cursor() as cur:
                    cur.execute(insert_sql)
                    rows = cur.rowcount
                conn.commit()
            finally:
                conn.close()
            self._log(f"transferred {rows} rows into {self.table_name}")
            return rows
        except Exception as exc:  # noqa: BLE001
            self._record_error("transfer_to_final", exc)
            raise

    def drop_staging(self) -> None:
        """Drop the staging table (cleanup)."""
        try:
            conn = self._connect()
            try:
                with conn.cursor() as cur:
                    cur.execute(f"DROP TABLE IF EXISTS `{self.staging_table}`")
                conn.commit()
            finally:
                conn.close()
            self._log(f"dropped staging table {self.staging_table}")
        except Exception as exc:  # noqa: BLE001
            self._record_error("drop_staging", exc)

    # ------------------------------------------------------------------
    # Orchestration
    # ------------------------------------------------------------------
    def run_phase1(self, output_path: Optional[str] = None) -> Path:
        """Run Phase 1 only: read, clean, type-infer, write clean CSV."""
        self.clean_data()
        return self.save_clean_csv(output_path)

    def run_phase2(
        self,
        clean_csv_path: str,
        schema_sql: Optional[str] = None,
        insert_sql: Optional[str] = None,
        drop_staging: bool = True,
    ) -> Dict[str, Any]:
        """Run Phase 2 only: load staging, optionally create final & transfer.

        Args:
            clean_csv_path: Path to an existing clean CSV.
            schema_sql: Optional DDL for the final table. If None, data
                stays in staging.
            insert_sql: Optional INSERT...SELECT statement.
            drop_staging: If True, drop the staging table at the end.

        Returns:
            Result dict with row counts and warnings.
        """
        self.clean_csv_path = Path(clean_csv_path)
        self.ensure_local_infile()

        if self.df is None:
            # Re-read to know column order for staging table
            self.read_csv()

        self.create_staging_table()
        rows_loaded = self.load_staging(clean_csv_path)

        final_rows = 0
        if schema_sql is not None:
            self.create_final_table(schema_sql)
        if insert_sql is not None:
            final_rows = self.transfer_to_final(insert_sql)

        if drop_staging and (schema_sql is not None and insert_sql is not None):
            self.drop_staging()

        return {
            "rows_in": len(self.df) if self.df is not None else 0,
            "rows_loaded": rows_loaded,
            "clean_csv": str(self.clean_csv_path),
            "final_rows": final_rows,
            "warnings": list(self.warnings),
        }

    def run(
        self,
        schema_sql: Optional[str] = None,
        insert_sql: Optional[str] = None,
        output_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """End-to-end: Phase 1 + Phase 2.

        Args:
            schema_sql: DDL for the final table. If None, data stays in staging.
            insert_sql: INSERT...SELECT. If None, transfer step is skipped.
            output_path: Where to write the clean CSV.

        Returns:
            Result dict including errors and warnings.
        """
        self.run_phase1(output_path)
        result = self.run_phase2(
            clean_csv_path=str(self.clean_csv_path),
            schema_sql=schema_sql,
            insert_sql=insert_sql,
            drop_staging=bool(schema_sql and insert_sql),
        )
        result["errors"] = list(self.errors)
        return result


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------
def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Two-phase CSV to MySQL importer (dirty-data safe)."
    )
    parser.add_argument("csv_path", help="Input CSV file")
    parser.add_argument("--host", default="localhost")
    parser.add_argument("--port", type=int, default=3306)
    parser.add_argument("--user", default="root")
    parser.add_argument("--password", required=True)
    parser.add_argument("--database", required=True)
    parser.add_argument("--table", required=True)
    parser.add_argument(
        "--column-types",
        help='JSON string overriding column dtypes, e.g. \'{"UnitPrice":"float64"}\'',
    )
    parser.add_argument(
        "--clean-only",
        action="store_true",
        help="Run Phase 1 only (write clean CSV, do not touch MySQL).",
    )
    parser.add_argument(
        "--config",
        help="Path to a YAML DB config file (overrides individual flags).",
    )
    args = parser.parse_args(argv)

    db_config: Dict[str, Any] = {
        "host": args.host,
        "port": args.port,
        "user": args.user,
        "password": args.password,
        "database": args.database,
        "charset": "utf8mb4",
        "local_infile": True,
    }
    if args.config:
        with open(args.config, "r", encoding="utf-8") as f:
            db_config.update(yaml.safe_load(f) or {})

    column_types: Dict[str, str] = {}
    if args.column_types:
        column_types = json.loads(args.column_types)

    importer = CSVMysqlImporter(
        csv_path=args.csv_path,
        db_config=db_config,
        table_name=args.table,
        column_types=column_types,
    )

    if args.clean_only:
        out = importer.run_phase1()
        print(f"OK: clean CSV written to {out}")
        return 0

    if not importer.ensure_local_infile():
        print("ERROR: could not enable local_infile; check server privileges.")
        return 2

    result = importer.run()
    print(json.dumps(result, indent=2, default=str))
    return 0 if not importer.errors else 1


if __name__ == "__main__":
    sys.exit(_main())
