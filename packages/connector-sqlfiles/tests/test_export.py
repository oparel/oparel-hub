"""Reading files: what they contain, which database they belong to, and what is missing."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("oparel_connector_sqlfiles")

from conftest import write_export, write_object
from oparel_connector_sqlfiles.catalog import build_catalogs
from oparel_connector_sqlfiles.export import read_export


def catalogs(root: Path, **options):
    return build_catalogs(read_export(root, **options).values())


def objects(root: Path) -> dict:
    result = catalogs(root, database="db")["db"].result
    return {f"{item.namespace}.{item.name}": item for item in result.objects}


def types(item) -> dict[str, str]:
    return {column.name: column.data_type for column in item.fields}


def write(root: Path, name: str, text: str, encoding: str = "utf-8") -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding=encoding)


def test_management_studio_export(export):
    result = catalogs(export)
    assert set(result) == {"DWH", "Sales"}
    sales = {item.name: item for item in result["Sales"].result.objects}
    orders = sales["Orders"]
    assert types(orders) == {
        "OrderID": "int", "CustomerID": "int", "OrderDate": "datetime2(7)",
        "Amount": "decimal(18,2)", "Net": "unknown",
    }
    assert (orders.primary_key, orders.description) == (("OrderID",), "One row per order.")
    assert types(sales["tvfOrderTotals"]) == {"CustomerID": "int", "Total": "decimal(38,2)"}
    assert sales["tvfRecentOrders"].kind == "view"
    assert sales["tvfRecentOrders"].description == "Table function dbo.tvfRecentOrders(@since)."
    relationship, = result["Sales"].result.relationships
    assert (relationship.from_object, relationship.to_object) == ("Orders", "Customers")


def test_a_partial_export_says_what_is_missing(export):
    dwh, sales = (catalogs(export)[name] for name in ("DWH", "Sales"))
    assert (dwh.not_exported, dwh.code_not_exported) == (("fact.Sales",), ("etl.WriteLog",))
    assert (sales.not_exported, sales.elsewhere) == (("dbo.Customers",), ())
    stub = next(item for item in dwh.result.objects if item.name == "Sales")
    assert "Not part of the exported files" in stub.description
    assert set(types(stub)) == {"OrderID", "CustomerKey", "Amount"}
    assert set(types(stub).values()) == {"unknown"}


def test_a_view_takes_types_from_another_database(export):
    view = next(item for item in catalogs(export)["DWH"].result.objects if item.name == "vSales")
    assert types(view) == {
        "OrderID": "unknown", "Customer Name": "nvarchar(100)", "Amount": "unknown",
        "Total": "decimal(38,2)",
    }


def test_code_names_missing_tables_of_a_neighbour_and_of_an_unknown_database(tmp_path):
    write_export(tmp_path)
    write_object(
        tmp_path, "DWH", "StoredProcedure", "etl.LoadMore",
        "CREATE PROCEDURE etl.LoadMore AS\n"
        "INSERT INTO dim.Customer SELECT i.InvoiceID FROM Sales.dbo.Invoices i\n"
        "JOIN Crm.dbo.Accounts a ON a.ID = i.ID JOIN [SRV1].[Erp].[dbo].[Items] e ON e.ID = a.ID\n",
    )
    result = catalogs(tmp_path)
    assert result["Sales"].not_exported == ("dbo.Customers", "dbo.Invoices")
    assert result["DWH"].elsewhere == ("Crm.dbo.Accounts", "SRV1.Erp.dbo.Items")
    stub = next(item for item in result["Sales"].result.objects if item.name == "Invoices")
    assert "Used by DWH.etl.LoadMore." in stub.description


def test_stubs_can_be_left_out(export):
    result = build_catalogs(read_export(export).values(), stubs=False)
    assert "fact" not in {item.namespace for item in result["DWH"].result.objects}
    assert result["DWH"].not_exported == ("fact.Sales",)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-16-le", "cp1252"])
def test_windows_encodings(tmp_path, encoding):
    write(tmp_path, "t.sql", "CREATE TABLE dbo.Größe (Länge int)\n", encoding)
    assert types(objects(tmp_path)["dbo.Größe"]) == {"Länge": "int"}


def test_the_database_comes_from_use_then_layout_then_name(tmp_path):
    write(tmp_path, "Alpha/a.sql", "CREATE TABLE dbo.A (x int)")
    write(tmp_path, "Alpha/b.sql", "USE [Beta]\nGO\nCREATE TABLE dbo.B (x int)")
    assert set(read_export(tmp_path, layout="folders")) == {"Alpha", "Beta"}
    assert set(read_export(tmp_path, database="Named")) == {"Named", "Beta"}
    assert set(read_export(tmp_path)) == {tmp_path.name, "Beta"}


def test_sqlcmd_variables(tmp_path):
    write(tmp_path, "a.sql", ':setvar Db "Alpha"\nUSE [$(Db)]\nGO\nCREATE TABLE dbo.A (x int)')
    write(tmp_path, "b.sql", "USE [$(Db)]\nGO\nCREATE TABLE dbo.B (x int)")
    write(tmp_path, "c.sql", "CREATE VIEW dbo.C AS SELECT x FROM [$(Alpha)].dbo.A")
    result = catalogs(tmp_path, database="db")
    assert set(result) == {"Alpha", "db"}
    view = next(item for item in result["db"].result.objects if item.name == "C")
    assert types(view) == {"x": "int"}


def test_code_wrapped_in_a_string(tmp_path):
    write(tmp_path, "v.sql", (
        "IF NOT EXISTS (SELECT * FROM sys.views WHERE object_id = OBJECT_ID(N'[dbo].[v]'))\n"
        "EXEC dbo.sp_executesql @statement = N'CREATE VIEW [dbo].[v] AS SELECT ''it'' AS a'\nGO\n"
    ))
    assert types(objects(tmp_path)["dbo.v"]) == {"a": "varchar(2)"}


def test_several_objects_in_one_file(tmp_path):
    write(tmp_path, "all.sql", (
        "CREATE TABLE dbo.T (a int NOT NULL PRIMARY KEY, b dbo.Money2 NULL)\nGO\n"
        "CREATE VIEW dbo.v AS SELECT * FROM dbo.T\nGO\n"
        "CREATE OR ALTER PROCEDURE dbo.p AS DELETE FROM dbo.T\nGO\n"
    ))
    result = read_export(tmp_path, database="db")["db"]
    assert [item.source_reference for item in result.modules.values()] == [
        "all.sql#L3", "all.sql#L5",
    ]
    assert types(objects(tmp_path)["dbo.v"]) == {"a": "int", "b": "Money2"}


def test_view_columns(tmp_path):
    write(tmp_path, "t.sql", "CREATE TABLE dbo.T (a int, b nvarchar(20), x xml)")
    write(tmp_path, "v.sql", """
        CREATE VIEW dbo.v AS
        WITH c (k, n) AS (SELECT a, COUNT(*) FROM dbo.T GROUP BY a)
        SELECT c.k, c.n, total = SUM(c.n), t.b AS [B Name], CAST(t.a AS bigint) big,
               ROW_NUMBER() OVER (ORDER BY t.a) AS rn, ISNULL(t.b, '') AS safe,
               CASE WHEN t.a = 1 THEN 'yes' ELSE 'no' END AS flag,
               COALESCE(t.a, 1.5) AS mixed, t.a + 1 AS computed,
               t.x.value('(/a)[1]', 'nvarchar(30)') AS fromXml
        FROM c JOIN dbo.T t ON t.a = c.k
    """)
    assert types(objects(tmp_path)["dbo.v"]) == {
        "k": "int", "n": "int", "total": "int", "B Name": "nvarchar(20)", "big": "bigint",
        "rn": "bigint", "safe": "nvarchar(20)", "flag": "varchar(3)", "mixed": "unknown",
        "computed": "unknown", "fromXml": "nvarchar(30)",
    }


def test_a_semicolon_after_a_table_function_belongs_to_no_column(tmp_path):
    write(tmp_path, "f.sql", "CREATE FUNCTION f() RETURNS TABLE AS RETURN SELECT 1 AS a, 2 AS b;")
    assert list(types(objects(tmp_path)["dbo.f"])) == ["a", "b"]


def test_an_open_star_is_reported(tmp_path):
    write(tmp_path, "v.sql", "CREATE VIEW dbo.v AS SELECT * FROM dbo.Missing")
    result = catalogs(tmp_path, database="db")["db"]
    assert [item.code for item in result.problems] == ["open_star"]


def test_a_new_export_date_changes_nothing(tmp_path):
    first = read_export(write_export(tmp_path / "a", date="01.12.2026 08:00:00"))
    second = read_export(write_export(tmp_path / "b", date="15.12.2026 09:30:00"))
    for name, database in first.items():
        assert {key: item.content for key, item in database.modules.items()} == {
            key: item.content for key, item in second[name].modules.items()
        }


def test_data_scripts_and_hidden_folders_are_skipped(tmp_path):
    write(tmp_path, "data.sql", "INSERT INTO dbo.T VALUES (1)\n" * 10)
    write(tmp_path, ".git/x.sql", "CREATE TABLE dbo.X (a int)")
    assert read_export(tmp_path) == {}
