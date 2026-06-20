"""Unit tests for csv_import.py — Phase 1 only (no MySQL required).

Run from the skill directory:   python -m unittest test_csv_import.py
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

# Allow running from skill directory
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

from csv_import import CSVMysqlImporter  # noqa: E402

FIXTURES = HERE / "test_fixtures"


def _make_importer(csv_name: str) -> CSVMysqlImporter:
    """Build an importer pointed at a fixture, with a dummy DB config."""
    return CSVMysqlImporter(
        csv_path=str(FIXTURES / csv_name),
        db_config={
            "host": "localhost",
            "port": 3306,
            "user": "root",
            "password": "x",
            "database": "test",
            "charset": "utf8mb4",
            "local_infile": True,
        },
        table_name="t",
    )


class TestEncodingAndDelimiters(unittest.TestCase):
    def test_encoding_detection_handles_bom(self) -> None:
        imp = _make_importer("with_bom.csv")
        enc = imp.detect_encoding()
        self.assertEqual(enc, "utf-8-sig")

    def test_encoding_detection_upgrades_ascii_with_non_ascii_bytes(self) -> None:
        """Mostly-ASCII CSV with sparse non-ASCII bytes (£, é) must not be
        detected as plain ascii — that would crash pandas read_csv."""
        with tempfile.NamedTemporaryFile(
            "wb", suffix=".csv", delete=False
        ) as f:
            # 200 ASCII lines then 1 line with £ (UTF-8: 0xC2 0xA3) to
            # simulate UCI data shape (mostly ASCII with sparse £ symbols)
            ascii_lines = "".join(
                f"{i},widget,2.55\n" for i in range(200)
            ).encode("ascii")
            non_ascii = "999,lamp,£9.99\n".encode("utf-8")
            f.write(ascii_lines + non_ascii)
            tmp_path = f.name
        try:
            imp = CSVMysqlImporter(
                csv_path=tmp_path,
                db_config={
                    "host": "localhost", "port": 3306,
                    "user": "root", "password": "x",
                    "database": "test", "charset": "utf8mb4",
                },
                table_name="t",
            )
            enc = imp.detect_encoding()
            self.assertIn(enc.lower(), ("utf-8", "utf-8-sig"))
        finally:
            Path(tmp_path).unlink(missing_ok=True)

    def test_delimiter_detection_finds_pipe(self) -> None:
        # Build a pipe-delimited fixture on the fly
        with tempfile.NamedTemporaryFile(
            "w", suffix=".csv", delete=False, encoding="utf-8"
        ) as f:
            f.write("a|b|c\n1|2|3\n4|5|6\n")
            tmp = f.name
        try:
            imp = CSVMysqlImporter(
                csv_path=tmp,
                db_config={"host": "x", "user": "x", "password": "x", "database": "x"},
                table_name="t",
            )
            self.assertEqual(imp.detect_delimiter(), "|")
        finally:
            Path(tmp).unlink(missing_ok=True)

    def test_line_terminator_detection(self) -> None:
        # Use existing fixture (LF-terminated)
        imp = _make_importer("clean.csv")
        lt = imp.detect_line_terminator()
        self.assertIn(lt, ("\n", "\r\n"))


class TestCleaning(unittest.TestCase):
    def test_clean_csv_loads_correctly(self) -> None:
        imp = _make_importer("clean.csv")
        df = imp.clean_data()
        self.assertEqual(len(df), 10)
        self.assertEqual(set(df.columns), {"id", "product", "quantity", "price", "order_date"})

    def test_bom_is_stripped_from_columns(self) -> None:
        imp = _make_importer("with_bom.csv")
        df = imp.clean_data()
        # First column header must NOT contain the BOM character
        self.assertNotIn("\ufeff", df.columns[0])
        for c in df.columns:
            self.assertFalse(c.startswith("\ufeff"), f"BOM leaked into column: {c!r}")

    def test_gbk_encoding_reads_chinese(self) -> None:
        imp = _make_importer("with_gbk.csv")
        imp.detect_encoding()  # exercises detection
        df = imp.clean_data()
        self.assertIn("产品名称", df.columns)
        # First product value should be the Chinese string "苹果"
        self.assertEqual(str(df["产品名称"].iloc[0]), "苹果")

    def test_currency_symbols_are_stripped(self) -> None:
        import pandas as pd

        imp = _make_importer("with_currency.csv")
        df = imp.clean_data()
        # After cleaning, UnitPrice must be numeric; first row = 1234.56
        prices = pd.Series(df["UnitPrice"]).dropna()
        self.assertAlmostEqual(float(prices.iloc[0]), 1234.56, places=2)
        # Quantity should be int (all whole numbers)
        qtys = pd.Series(df["Quantity"]).dropna()
        self.assertEqual(int(qtys.iloc[0]), 10)

    def test_mixed_date_formats_all_parse(self) -> None:
        imp = _make_importer("messy_dates.csv")
        df = imp.clean_data()
        # After infer_and_cast_types the event_date column should be datetime
        self.assertTrue(
            str(df["event_date"].dtype).startswith("datetime64"),
            f"event_date dtype is {df['event_date'].dtype}",
        )
        parsed_ok = df["event_date"].notna().sum()
        total_non_null = df["event_date"].notna().sum() + df["event_date"].isna().sum()
        self.assertGreaterEqual(parsed_ok, int(total_non_null * 0.8))

    def test_whitespace_is_trimmed(self) -> None:
        # Build a fixture with extra whitespace in cells
        with tempfile.NamedTemporaryFile(
            "w", suffix=".csv", delete=False, encoding="utf-8"
        ) as f:
            f.write("id, name , value\n1,  alice  , 10\n2,  bob  , 20\n")
            tmp = f.name
        try:
            imp = CSVMysqlImporter(
                csv_path=tmp,
                db_config={"host": "x", "user": "x", "password": "x", "database": "x"},
                table_name="t",
            )
            df = imp.clean_data()
            self.assertIn("name", df.columns)
            self.assertEqual(str(df["name"].iloc[0]), "alice")
        finally:
            Path(tmp).unlink(missing_ok=True)

    def test_null_variants_become_nan(self) -> None:
        with tempfile.NamedTemporaryFile(
            "w", suffix=".csv", delete=False, encoding="utf-8"
        ) as f:
            f.write("id,note\n1,\n2,NA\n3,N/A\n4,NULL\n5,hello\n")
            tmp = f.name
        try:
            imp = CSVMysqlImporter(
                csv_path=tmp,
                db_config={"host": "x", "user": "x", "password": "x", "database": "x"},
                table_name="t",
            )
            df = imp.clean_data()
            # First 4 note values should be NaN
            import math
            for i in range(4):
                v = df["note"].iloc[i]
                self.assertTrue(pd_isna(v), f"row {i}: expected NaN, got {v!r}")
            self.assertEqual(str(df["note"].iloc[4]), "hello")
        finally:
            Path(tmp).unlink(missing_ok=True)


def pd_isna(v):
    """Local helper to avoid top-level pandas import noise."""
    import pandas as pd
    return pd.isna(v)


class TestSqliteSmoke(unittest.TestCase):
    """Smoke test that the cleaned CSV loads cleanly into sqlite (proxy for MySQL)."""

    def test_clean_csv_loads_into_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            imp = _make_importer("clean.csv")
            out = imp.run_phase1(output_path=str(Path(tmpdir) / "clean.csv"))
            self.assertTrue(Path(out).exists())

            # Load into sqlite to validate the file is syntactically valid
            con = sqlite3.connect(":memory:")
            try:
                # Use sqlite's CSV import via a virtual table-free approach
                with open(out, "r", encoding="utf-8") as f:
                    reader = iter(f.read().splitlines())
                    header = next(reader).split(",")
                    rows = [line.split(",") for line in reader]
                con.execute(
                    f"CREATE TABLE t ({', '.join(h + ' TEXT' for h in header)})"
                )
                for row in rows:
                    con.execute(
                        f"INSERT INTO t VALUES ({', '.join('?' for _ in row)})", row
                    )
                con.commit()
                count = con.execute("SELECT COUNT(*) FROM t").fetchone()[0]
                self.assertEqual(count, 10)
            finally:
                con.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
