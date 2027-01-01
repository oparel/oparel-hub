# Spark / Iceberg Connector Authoring Notes

Configure a `spark_iceberg` source using either:
- a read-only PostgreSQL Iceberg JDBC/SQL catalog URL (`postgresql://<host>:5432/iceberg_catalog`), or
- a local Iceberg warehouse directory (`file:///path/to/iceberg`).

Capabilities: `probe`, `discover_catalog`, `observe_metadata` (zero-scan snapshot metadata).
