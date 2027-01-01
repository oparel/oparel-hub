"""Which procedures count as active, and that the lineage leaves out the others."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("oparel_connector_sqlfiles")

from conftest import write_export, write_object
from oparel.sdk import Oparel
from oparel_connector_sqlfiles.activity import Activity, read_activity
from oparel_connector_sqlfiles.catalog import NameMap, build_catalogs
from oparel_connector_sqlfiles.cli import main
from oparel_connector_sqlfiles.connector import ExportLocation
from oparel_connector_sqlfiles.export import ExportError, read_export
from oparel_connector_sqlfiles.importer import import_export

PROCEDURES = {
    "etl.WriteLog": "INSERT INTO etl.Log SELECT 1",
    "etl.Nightly": "EXEC etl.LoadFactSales; EXEC Sales.dbo.Archive",
    "etl.Old": "INSERT INTO fact.Sales SELECT * FROM dbo.Legacy",
    "dbo.Refresh": "DECLARE @s nvarchar(99) = N'EXEC etl.WriteLog'; EXEC (@s)",
}

DAG = '''
"""Runs etl.Old no more."""
from airflow import DAG
from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator

with DAG("sales", schedule="@daily") as dag:
    load = SQLExecuteQueryOperator(
        task_id="load", sql="EXEC [etl].[LoadFactSales] @since = '{{ ds }}'",
    )
    # SQLExecuteQueryOperator(task_id="old", sql="EXEC etl.Old")
    for table in ("a", "b"):
        SQLExecuteQueryOperator(task_id=table, sql=f"EXEC etl.Load_{table}")
    SQLExecuteQueryOperator(task_id="gone", sql="""
        -- EXEC etl.Old
        EXEC etl.Removed
    """)
'''


@pytest.fixture
def export(tmp_path: Path) -> Path:
    root = write_export(tmp_path / "export")
    for name, body in PROCEDURES.items():
        write_object(root, "DWH", "StoredProcedure", name, f"CREATE PROCEDURE {name} AS\n{body}\n")
    write_object(
        root, "Sales", "StoredProcedure", "dbo.Archive",
        "CREATE PROCEDURE dbo.Archive AS INSERT INTO dbo.OrdersOld SELECT * FROM dbo.Orders\n",
    )
    write_object(
        root, "Sales", "StoredProcedure", "dbo.Refresh",
        "CREATE PROCEDURE dbo.Refresh AS SELECT 1\n",
    )
    return root


def activity(export: Path, name: str, content: str) -> Activity:
    path = export.parent / name
    path.write_text(content, encoding="utf-8")
    exports = list(read_export(export).values())
    return read_activity([path], build_catalogs(exports), NameMap(exports))


def active(found: Activity) -> set[str]:
    return {
        f"{database}.{schema}.{name}"
        for database, items in found.procedures.items() for schema, name in items
    }


NIGHTLY = {
    "DWH.etl.nightly", "DWH.etl.loadfactsales", "DWH.etl.writelog", "Sales.dbo.archive",
}


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("a.txt", "# nightly job\n[etl].[Nightly]\n"),
        ("a.json", '["DWH.etl.Nightly"]'),
        ("b.json", '{"procedures": [{"database": "DWH", "schema": "etl", "name": "Nightly"},'
                   ' {"schema": "etl", "name": "Old", "active": false}]}'),
        ("adf.json", '{"activities": [{"name": "Run", "type": "SqlServerStoredProcedure",'
                     ' "typeProperties": {"storedProcedureName": "[etl].[Nightly]"}}]}'),
        ("airflow.json", '{"dags": [{"dag_id": "x", "is_paused": false, "tasks":'
                         ' [{"task_id": "t", "rendered_fields": {"sql": "EXEC etl.Nightly"}}]},'
                         ' {"dag_id": "y", "is_paused": true, "sql": "EXEC etl.Old"}]}'),
        ("job.sql", "EXEC msdb.dbo.sp_add_jobstep @command=N'EXEC etl.Nightly' -- etl.Old\n"),
        ("package.dtsx", '<Task SqlStatementSource="EXEC etl.Nightly&#xA;-- EXEC etl.Old&#xA;"/>'),
        ("dag.yaml", "tasks:\n  load:\n    sql: EXEC etl.Nightly\n"),
    ],
)
def test_forms_of_a_list(export, name, content):
    """A called procedure is active too, also in the other database."""
    found = activity(export, name, content)
    assert active(found) == NIGHTLY
    assert (found.listed, found.called, found.not_found) == (1, 3, ())


def test_airflow_dag(export):
    found = activity(export, "dag.py", DAG)
    assert active(found) == {"DWH.etl.loadfactsales", "DWH.etl.writelog"}
    assert found.not_found == ("etl.Removed",)
    assert found.computed == ("dag.py: EXEC etl.Load_{",)


def test_a_folder_of_scheduler_files(export, tmp_path):
    dags = tmp_path / "dags"
    (dags / "sql").mkdir(parents=True)
    (dags / "dag.py").write_text('Task(sql="sql/load.sql")', encoding="utf-8")
    (dags / "sql" / "load.sql").write_text("EXEC etl.WriteLog", encoding="utf-8")
    exports = list(read_export(export).values())
    found = read_activity([dags], build_catalogs(exports), NameMap(exports))
    assert active(found) == {"DWH.etl.writelog"}


def test_a_name_in_two_databases_counts_twice_and_is_reported(export):
    found = activity(export, "a.txt", "Refresh")
    # The text of the dynamic SQL names WriteLog, so it stays.
    assert active(found) == {"DWH.dbo.refresh", "Sales.dbo.refresh", "DWH.etl.writelog"}
    assert found.several == ("Refresh",)


def test_a_list_without_any_match_is_an_error(export):
    with pytest.raises(ExportError, match="No procedure of the export"):
        activity(export, "a.txt", "etl.Unknown")
    with pytest.raises(ExportError, match="not valid JSON"):
        activity(export, "a.json", "[")


def test_lineage_covers_only_active_procedures(export, tmp_path):
    state = tmp_path / "state" / ".oparel"
    names = tmp_path / "active.json"
    names.write_text(json.dumps(["etl.LoadFactSales"]), encoding="utf-8")

    def writers() -> set[str]:
        document = Oparel(state).lineage.load("DWH")
        labels = {item.id: item.name for item in document.definitions}
        return {labels[item.definition_id] for item in document.write_units}

    location = ExportLocation(export)
    import_export(location, state=state)
    assert "etl.Old" in writers()
    report = import_export(location, state=state, active=[names], schema=False)
    assert writers() == {"etl.LoadFactSales", "etl.WriteLog"}
    dwh, _sales = report.databases
    assert (dwh.active, dwh.procedures) == (2, 5)
    assert dwh.inactive == ("dbo.Refresh", "etl.Nightly", "etl.Old")
    # Views and functions belong to the schema and stay.
    assert "rpt.vSales (view)" in {
        item.name for item in Oparel(state).lineage.load("DWH").definitions
    }


def test_schema_first_then_lineage(export, tmp_path, capsys):
    state = tmp_path / "state" / ".oparel"
    names = tmp_path / "active.txt"
    names.write_text("etl.Nightly\netl.Gone\n", encoding="utf-8")
    common = [str(export), "--state", str(state)]
    assert main(["lineage", *common]) == 1
    assert "Run `oparel-sqlfiles schema` first" in capsys.readouterr().err
    assert main(["schema", *common]) == 0
    assert set(Oparel(state).graph.list()) == {"DWH", "Sales"}
    assert Oparel(state).lineage.list() == ()
    assert main(["scan", str(export), "--active", str(names)]) == 0
    assert "active   3 of 5 procedures" in capsys.readouterr().out
    assert main(["lineage", *common, "--active", str(names)]) == 0
    output = capsys.readouterr().out
    assert "1 named, 3 more executed by them" in output
    assert "named, but not in the export  1: etl.Gone" in output
    assert set(Oparel(state).lineage.list()) == {"DWH", "Sales"}
