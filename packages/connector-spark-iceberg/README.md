# Oparel connector-spark-iceberg

Read-only metadata and zero-scan Stage 1 observe connector for Apache Spark / Apache Iceberg lakehouses (`oparel.source-mcp.v1`).

Supports two read-only URL modes:
1. **PostgreSQL Iceberg JDBC/SQL catalog** (`postgresql://<host>:5432/iceberg_catalog`, credentials via `PGUSER`/`PGPASSWORD` or read-only role): queries `iceberg_tables` read-only and parses each table's `metadata_location` JSON file (requires `psycopg`, e.g. from `oparel-connector-postgres` or the `[postgres-catalog]` extra).
2. **Local Iceberg warehouse directory** (`file:///absolute/path/to/iceberg`): scans `<warehouse>/<namespace>/<table>/metadata/*.metadata.json` with zero external database dependencies.

## Install

```sh
uv pip install "git+https://github.com/oparel/oparel-hub.git#subdirectory=packages/connector-spark-iceberg"
oparel connector check spark_iceberg
```

## Configuration

Use section `[spark_iceberg]` with key `url`, or environment variable `OPAREL_SPARK_ICEBERG_URL`.
Capabilities: `probe`, `discover_catalog`, `observe_metadata` (reads Iceberg `metadata.json` snapshot summaries without scanning data files).
