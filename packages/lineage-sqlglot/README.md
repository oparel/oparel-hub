# Oparel lineage-sqlglot

Conservative, write-centred static SQL lineage analyzer for Oparel via the `oparel.lineage_analyzers` entry point (requires `oparel>=0.0.6`).

## Install

```sh
uv pip install "git+https://github.com/oparel/oparel-hub.git#subdirectory=packages/lineage-sqlglot"
oparel lineage analyze <lineage> --source <file> --analyzer sqlglot
```

Supported dialects: DuckDB, PostgreSQL, SQLite, and SQL Server (`tsql`).
`sqlglot` is declared as an external PyPI dependency and is never bundled in this package.
