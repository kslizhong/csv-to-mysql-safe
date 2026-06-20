# csv-to-mysql-safe

A two-phase CSV-to-MySQL importer that survives dirty data, bad encodings, and large files.

## What it does

1. **Phase 1 (Python):** detect encoding/BOM/delimiter, strip whitespace and currency symbols, normalize nulls, infer types, write a clean UTF-8 CSV.
2. **Phase 2 (MySQL):** `LOAD DATA LOCAL INFILE` the clean CSV into a staging table (no indexes), then `INSERT...SELECT` into a typed/indexed final table.

This pattern is robust to MySQL errors 1064, 1146, 1366, 3948, and 1262.

## Install

```bash
pip install pymysql pandas chardet PyYAML
```

Python 3.9+ recommended.

## Quick Start

```python
from csv_import import CSVMysqlImporter

importer = CSVMysqlImporter(
    csv_path="data.csv",
    db_config={
        "host": "localhost",
        "port": 3306,
        "user": "root",
        "password": "yourpassword",
        "database": "ecommerce",
        "charset": "utf8mb4",
        "local_infile": True,
    },
    table_name="orders",
    column_types={"UnitPrice": "float64", "Quantity": "int64"},
)

# Phase 1 only (write clean CSV, skip MySQL)
importer.run_phase1(output_path="data.clean.csv")

# End-to-end (requires a schema_sql and insert_sql for the final table)
result = importer.run(
    schema_sql="CREATE TABLE orders (...) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4",
    insert_sql="INSERT INTO orders (...) SELECT ... FROM orders_staging",
)
print(result)
```

## CLI Usage

```bash
python csv_import.py data.csv \
    --user root \
    --password yourpassword \
    --database ecommerce \
    --table orders \
    --column-types '{"UnitPrice":"float64","Quantity":"int64"}'
```

`--clean-only` runs Phase 1 only (no MySQL connection).

`--config path/to/db_config.yaml` loads the DB config from a YAML file (overrides individual flags).

## Two-Phase Workflow

```
data.csv (dirty)         data.clean.csv (UTF-8, no BOM)         orders_staging (VARCHAR)         orders (typed, indexed)
   |                              |                                       |                                  |
   |  detect_encoding             |                                       |                                  |
   |  detect_delimiter            |                                       |                                  |
   |  strip whitespace            |                                       |                                  |
   |  clean currency/sep          |                                       |                                  |
   |  infer types                 |                                       |                                  |
   |----------------------------> |                                       |                                  |
                                  |  LOAD DATA LOCAL INFILE ...           |                                  |
                                  |  IGNORE 1 ROWS                        |                                  |
                                  |-------------------------------------->|                                  |
                                                                              |  INSERT ... SELECT                |
                                                                              |--------------------------------->|
```

If Phase 2 fails, the clean CSV is on disk and you can retry. If Phase 1 fails, the original CSV is untouched.

## Common Issues & Solutions

1. **MySQL error 3948 ("Loading local data is disabled")**: the importer calls `SET GLOBAL local_infile=1` and reconnects. If it still fails, your user lacks `SUPER` privileges; ask the DBA to set the server variable, or use `mysql --local-infile=1` on the client.
2. **MySQL error 1146 ("Table doesn't exist")**: the staging table is dropped and recreated every run. The final table is dropped and recreated only if you pass `schema_sql` to `run()`.
3. **MySQL error 1366 ("Incorrect string value")**: the connection uses `utf8mb4`. If a column still fails, the source cell likely contains an invalid byte sequence — Phase 1 will surface this as a warning.
4. **Slow `LOAD DATA`**: ensure you're loading into a staging table (no indexes, no constraints). The final transfer is the only step that hits indexed columns.
5. **Chinese / non-ASCII paths**: the importer converts backslashes to forward slashes in the `LOAD DATA` path. Use plain ASCII paths when possible.

## Testing

```bash
# Generate the dirty-CSV fixtures
cd test_fixtures
python generate.py
cd ..

# Run the unit test suite (no MySQL required)
python -m unittest test_csv_import.py
```

The test suite covers: BOM stripping, GBK reading, currency cleaning, mixed date parsing, whitespace trimming, null normalization, encoding/delimiter detection, and a SQLite smoke test of the cleaned CSV.

## Templates

- `templates/db_config.template.yaml` — DB connection settings (host, user, password, charset).
- `templates/column_types.template.yaml` — column type overrides for Phase 1 inference.

Copy a template, fill in real values, and pass it via `--config` or load it manually.

## License

MIT.
