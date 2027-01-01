# Oparel connector-sqlfiles

Build a Oparel graph and lineage from exported SQL Server source files. No database connection, no
SQL is executed, and no further package is needed.

It reads what SQL Server Management Studio, SSDT projects and similar tools write: one file per
object or one large script, UTF-8, UTF-16 or Windows-1252. **The export may be incomplete.**

## Install

Requires a Oparel build with `run_static_lineage_use_case` (after 0.0.6).

```sh
uv pip install "git+https://github.com/oparel/oparel-hub.git#subdirectory=packages/connector-sqlfiles"
```

## Use

```sh
oparel-sqlfiles scan ./export                            # what the files contain, writes nothing
oparel-sqlfiles schema ./export                          # 1. one graph per database
oparel-sqlfiles lineage ./export --active active.json    # 2. lineage of the procedures in use
oparel lineage trace rpt.vSales                          # then as with a live database
oparel lineage upstream DWH.rpt.vSales.Amount            # the same for one column
```

`oparel-sqlfiles import` does both steps. Without `--active` the lineage covers all procedures.

Run the same commands again after a new export. They refresh the graph, keep descriptions and
reviews, and analyze only code that changed or that uses a table, view or procedure whose columns
changed. A reviewed write that now has other sources or columns asks for a new review.

Which database a file belongs to: `USE [name]` in the file, else `--layout folders` (the first
folder level is the database), else `--database NAME`, else the name of the export folder.

An import never touches a graph or source that did not come from SQL files, and it takes over a
graph from another folder only with `--replace`. Use `--prefix files-` to keep both.

## Only the procedures in use

`--active` takes a file or a folder and can be repeated. What an active procedure executes is
active too, also in another database. Views, functions, synonyms and triggers always stay.

| Source | How it is read |
| --- | --- |
| `.txt` | One name per line, such as `etl.LoadSales` or `DWH.etl.LoadSales` |
| `.json` | A list of names, or objects with `schema`, `name` and optional `database` and `active` |
| Airflow DAG folder | Procedures named in the SQL texts of `.py` and `.sql` files, not in comments |
| Other `.json`, `.yaml`, `.sql`, `.dtsx`, `.xml` | Any text that names a procedure of the export; JSON parts with `is_paused: true` or `enabled: false` are skipped |

The result lists names that the export does not contain, names that fit several databases, and
names that exist only when the job runs, such as `EXEC etl.{table}`. Whether a DAG is paused is not
visible in its file, and disabled SQL Server Agent jobs in a script count as active.

Without a scheduler, SQL Server itself can say what ran since its plan cache was last cleared:

```sql
SELECT CONCAT(DB_NAME(database_id), '.', OBJECT_SCHEMA_NAME(object_id, database_id), '.',
              OBJECT_NAME(object_id, database_id))
FROM sys.dm_exec_procedure_stats
WHERE database_id > 4 AND database_id <> 32767
GROUP BY database_id, object_id;
```

Procedures that lose their place in the list leave the lineage, together with reviews of their
writes. The change report of `oparel lineage build` keeps a record of them.

## What you get

| In the files | In Oparel |
| --- | --- |
| Tables | Columns, types, primary keys, foreign keys, `MS_Description` texts |
| Views | A view with its output columns; types where the text or a known column proves them |
| Table functions | A view described as `Table function dbo.f(@p)`, with its output columns |
| Procedures, triggers | Lineage: which tables each write is fed from, with file lines as evidence |
| Scalar functions, synonyms | Lineage, followed to the tables behind them |
| Named, but not exported | A table marked "Not part of the exported files", with the columns the code shows |

Lineage follows temporary tables, table variables, common table expressions, variables, cursors,
`OUTPUT ... INTO`, `INSERT ... EXEC` and names in other databases. The graph uses the same ids as
the built-in `sqlserver` connector for a database of the same name.

## Column lineage

Every write, view, function and procedure result is also read column by column: which columns the
value is built from, on which line, and whether it is taken over or computed. This works through
all the steps above and through `UNION`, `MERGE`, `APPLY`, `PIVOT`, `OPENJSON`, computed columns
and scalar functions, also across databases:

```text
rpt.vSales.Amount        <- fact.Sales.Amount                 ISNULL(...), line 10
fact.Sales.Amount        <- Sales.dbo.tvfRecentOrders.Amount  MERGE from a temporary table, line 29
dbo.tvfRecentOrders.Amount <- dbo.Orders.Amount               line 13
```

`oparel semantic impact --graph DWH --field staging.Sales.Profit` uses the same facts to say which
measures of an imported Power BI, Cube or dbt model depend on a column.

- Origins are the columns a value is built from, with `CASE` conditions and window clauses. Columns
  used only in `WHERE`, `JOIN ... ON` or `GROUP BY` are not origins, though they decide which rows
  count. The table trace contains their tables.
- `COUNT(*)` and names the export cannot explain lead to the whole table. The import counts these
  columns, and the report lists them under `columns_open`. No name is dropped silently.
- A `SELECT *` or an `INSERT` without a column list needs the table in the export. Without it, the
  step stays at table level.

## Correct by hand

What files do not show, such as a load tool that copies a source system into staging tables, can be
added, and a wrong connection can be taken out. Both stay on the next import:

```sh
oparel lineage connect ERP.dbo.Orders DWH.staging.Orders --same-columns --via "Load tool"
oparel lineage connect --file mapping.csv --same-columns     # source;target, one pair per line
oparel lineage disconnect dim.Customer.Name fact.Sales.Amount
oparel lineage edits
```

## Limits

- Dynamic SQL is not followed. Tables its text names are listed as reads, never as proven writes.
- A write through a common table expression (`WITH c AS (...) UPDATE c`) is listed as unresolved.
- Computed columns, `PIVOT` results and arithmetic have the type `unknown`.
- Tables known only from code get only the columns written as `alias.column`.
- Whether a branch or a job really runs is not visible in files; every branch counts.

Every run writes all open points to `.oparel/sqlfiles/<database>.report.json`.

## Single parts

- Connector `sqlfiles`: section `[sqlfiles]` with `url = "file:///path/export?layout=auto&stubs=on"`,
  or the environment variable `OPAREL_SQLFILES_URL`.
- Lineage analyzer `tsql`: `oparel lineage analyze NAME --source input.json --analyzer tsql` for
  T-SQL from any other source.
