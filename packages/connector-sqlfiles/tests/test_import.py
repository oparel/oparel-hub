"""The whole way: files to graph and lineage, and a trace across procedures and functions."""

from __future__ import annotations

import pytest

pytest.importorskip("oparel_connector_sqlfiles")

from conftest import write_export, write_object
from oparel.connectors.contracts import CatalogRequest, ConnectorFailure
from oparel.connectors.host import load_connector
from oparel.sdk import Oparel
from oparel_connector_sqlfiles.cli import main
from oparel_connector_sqlfiles.connector import ExportLocation
from oparel_connector_sqlfiles.export import ExportError
from oparel_connector_sqlfiles.importer import import_export


@pytest.fixture
def state(tmp_path):
    return tmp_path / "state" / ".oparel"


def upstream(oparel: Oparel, reference: str) -> set[str]:
    trace = oparel.lineage.upstream(
        reference, lineages=oparel.lineage.list(), graphs=oparel.graph.list(),
    )
    return {hop["source"]["reference"] for hop in trace.to_dict()["hops"]}


def test_lineage_through_procedure_and_table_functions(export, state):
    report = import_export(ExportLocation(export), state=state)
    assert [(item.database, item.analyzed, item.unresolved) for item in report.databases] == [
        ("DWH", 2, ()), ("Sales", 2, ()),
    ]
    found = upstream(Oparel(state), "DWH.rpt.vSales")
    assert {
        "DWH.fact.Sales", "DWH.dim.Customer", "Sales.dbo.tvfRecentOrders",
        "Sales.dbo.tvfOrderTotals", "Sales.dbo.Orders", "Sales.dbo.Customers",
    } <= found


def test_column_lineage_across_databases(export, state):
    """Through a view, MERGE, a common table expression, a temporary table and a function."""
    report = import_export(ExportLocation(export), state=state)
    assert [(item.database, item.columns, item.columns_open) for item in report.databases] == [
        ("DWH", 7, ()), ("Sales", 6, ()),
    ]
    oparel = Oparel(state)
    trace = oparel.lineage.upstream(
        "DWH.rpt.vSales.Amount", lineages=oparel.lineage.list(), graphs=oparel.graph.list(),
    )
    assert [(hop.source.reference, hop.transform) for hop in trace.hops] == [
        ("DWH.fact.Sales.Amount", "expression"),
        ("Sales.dbo.tvfRecentOrders.Amount", "copy"),
        ("Sales.dbo.Orders.Amount", "copy"),
    ]
    assert upstream(oparel, "DWH.rpt.vSales.Total") == {
        "Sales.dbo.tvfOrderTotals.Total", "Sales.dbo.Orders.Amount",
    }


def test_columns_that_lead_to_a_whole_table_are_listed(state, tmp_path):
    folder = other_folder(tmp_path / "count")
    write_object(folder, "DWH", "Table", "dbo.X", "CREATE TABLE dbo.X (a int)\nGO\n")
    write_object(
        folder, "DWH", "View", "dbo.vX",
        "CREATE VIEW dbo.vX AS SELECT a, COUNT(*) AS n FROM dbo.X GROUP BY a\nGO\n",
    )
    write_object(
        folder, "DWH", "StoredProcedure", "dbo.P",
        "CREATE PROCEDURE dbo.P AS INSERT dbo.Unlisted SELECT a FROM dbo.X\nGO\n",
    )
    report = import_export(ExportLocation(folder), state=state).databases[0]
    assert (report.columns, report.columns_open) == (
        2, ("dbo.P: dbo.Unlisted.*", "dbo.vX (view): n"),
    )


def test_a_second_import_only_analyzes_what_changed(export, state):
    import_export(ExportLocation(export), state=state)
    write_export(export, date="24.12.2026 10:00:00")
    write_object(
        export, "DWH", "View", "rpt.vSales",
        "CREATE VIEW rpt.vSales AS SELECT OrderID FROM fact.Sales\nGO\n",
    )
    report = import_export(ExportLocation(export), state=state)
    assert [(item.graph_status, item.analyzed) for item in report.databases] == [
        ("changed", 1), ("unchanged", 0),
    ]


def test_unchanged_code_is_read_again_when_a_table_it_uses_changed(state, tmp_path):
    """`SELECT *` and a call of another procedure mean what the other object says today."""
    folder = other_folder(tmp_path / "star")

    def write(kind, name, body):
        write_object(folder, "DWH", kind, name, body + "\nGO\n")

    def table(columns):
        write("Table", "dbo.S", f"CREATE TABLE dbo.S ({columns})")

    def source(column):
        trace = Oparel(state).lineage.upstream(
            f"DWH.dbo.{column}", lineages=("DWH",), graphs=("DWH",),
        )
        return trace.hops[0].source.reference, trace.hops[0].state

    table("a int, b int")
    write("Table", "dbo.T", "CREATE TABLE dbo.T (x int, y int)")
    write("Table", "dbo.U", "CREATE TABLE dbo.U (z int)")
    write("StoredProcedure", "dbo.Star", "CREATE PROC dbo.Star AS INSERT dbo.T SELECT * FROM dbo.S")
    write("StoredProcedure", "dbo.Get", "CREATE PROC dbo.Get AS SELECT * FROM dbo.U")
    write("StoredProcedure", "dbo.Other", "CREATE PROC dbo.Other AS DELETE dbo.U")

    def run():
        return import_export(ExportLocation(folder), state=state).databases[0].analyzed

    assert run() == 3
    oparel = Oparel(state)
    unit = next(item for item in oparel.lineage.load("DWH").write_units if item.target == "dbo.T")
    oparel.lineage.decide("DWH", unit.id, decision="validate", reason="Checked.")
    assert (run(), source("T.x")) == (0, ("DWH.dbo.S.a", "validated"))
    table("b int, a int")
    # The decision was about the earlier columns, so it asks for a new one.
    assert (run(), source("T.x")) == (1, ("DWH.dbo.S.b", "review_required"))
    table("b bigint, a bigint")
    assert run() == 0
    (state / "sqlfiles" / "DWH.facts.json").unlink()  # as after an interrupted run
    assert (run(), source("T.x")) == (3, ("DWH.dbo.S.b", "review_required"))


def test_connector_and_import_agree(export, state):
    """`oparel source refresh` reads through the connector and must not see a difference."""
    import_export(ExportLocation(export), state=state)
    assert Oparel(state).source.refresh_graph("DWH", "DWH").status == "unchanged"


def test_an_import_never_takes_over_foreign_state(export, state, tmp_path):
    import_export(ExportLocation(export), state=state)
    other = tmp_path / "other"
    write_object(other_folder(other), "DWH", "Table", "dbo.X", "CREATE TABLE dbo.X (a int)\n")
    with pytest.raises(ExportError, match="--replace"):
        import_export(ExportLocation(other), state=state)
    (state / "sqlfiles" / "DWH.toml").unlink()  # as if a live connector had made it
    with pytest.raises(ExportError, match="did not come from SQL files"):
        import_export(ExportLocation(export), state=state)


def other_folder(path):
    path.mkdir()
    return path


def test_connector_selects_one_database(export):
    adapter = load_connector("sqlfiles")
    url = ExportLocation(export).url
    with pytest.raises(ConnectorFailure, match="Select one database"):
        adapter.discover_catalog(CatalogRequest(url))
    result = adapter.discover_catalog(CatalogRequest(url, "dwh", "rpt"))
    assert [(item.namespace, item.name) for item in result.objects] == [("rpt", "vSales")]


def test_command_line(export, state, capsys):
    assert main(["scan", str(export)]) == 0
    assert not state.exists()
    assert main(["import", str(export), "--state", str(state), "--prefix", "files-"]) == 0
    output = capsys.readouterr().out
    assert "tables not in the export  1: fact.Sales" in output
    assert set(Oparel(state).graph.list()) == {"files-DWH", "files-Sales"}
    assert main(["scan", str(export / "missing")]) == 1
