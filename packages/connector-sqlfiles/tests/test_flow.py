"""What one piece of code writes, and from which persistent objects."""

from __future__ import annotations

from textwrap import dedent

import pytest

pytest.importorskip("oparel_connector_sqlfiles")

from oparel.lineage.source import SourceDefinition
from oparel_connector_sqlfiles.analyzer import TsqlLineageAnalyzer


def analyze(sql: str) -> dict:
    definition = SourceDefinition(
        external_id="p", kind="procedure", name="p", qualified_name="p", language="tsql",
        source_reference="p.sql", content=dedent(sql).strip(),
    )
    result = TsqlLineageAnalyzer().analyze(definition)
    assert result.complete, result.failure_code
    return result.analysis


def flows(sql: str) -> list[tuple[str, str, list[str]]]:
    return [
        (item["operation"], item["target"], sorted(source["target"] for source in item["sources"]))
        for item in analyze(sql)["writes"]
    ]


def excluded(sql: str) -> list[tuple[str, str, str]]:
    return [
        (item["operation"], item["target"], item["disposition"])
        for item in analyze(sql)["excluded_writes"]
    ]


def procedure(body: str) -> str:
    return f"CREATE PROCEDURE dbo.p @since date AS\nBEGIN\n{dedent(body).strip()}\nEND"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("INSERT INTO dbo.T (a) SELECT a FROM dbo.S;", [("insert", "dbo.T", ["dbo.S"])]),
        ("INSERT dbo.T VALUES (1)", [("insert", "dbo.T", [])]),
        ("SELECT a INTO dbo.T FROM dbo.S s JOIN dbo.R r ON r.a = s.a",
         [("select_into", "dbo.T", ["dbo.R", "dbo.S"])]),
        ("UPDATE t SET a = s.a FROM dbo.T t JOIN dbo.S s ON s.k = t.k",
         [("update", "dbo.T", ["dbo.S"])]),
        ("DELETE t FROM dbo.T t WHERE NOT EXISTS (SELECT 1 FROM dbo.S s WHERE s.k = t.k)",
         [("delete", "dbo.T", ["dbo.S"])]),
        ("TRUNCATE TABLE dbo.T", [("truncate", "dbo.T", [])]),
        ("INSERT INTO dbo.T EXEC dbo.Rows", [("insert", "dbo.T", ["dbo.Rows"])]),
        ("INSERT INTO dbo.T SELECT a FROM Other..S (NOLOCK)",
         [("insert", "dbo.T", ["Other.dbo.S"])]),
        ("INSERT INTO dbo.T SELECT f.a FROM dbo.S s CROSS APPLY dbo.tvf(s.a) f",
         [("insert", "dbo.T", ["dbo.S", "dbo.tvf"])]),
        ("INSERT INTO dbo.T SELECT a FROM dbo.S UNION ALL SELECT a FROM dbo.R",
         [("insert", "dbo.T", ["dbo.R", "dbo.S"])]),
        ("INSERT INTO dbo.T SELECT dbo.fnRate(a) FROM dbo.S",
         [("insert", "dbo.T", ["dbo.S", "dbo.fnRate"])]),
    ],
)
def test_one_statement(body, expected):
    assert flows(procedure(body)) == expected


def test_control_flow_only_separates_statements():
    assert flows(procedure("""
        BEGIN TRY
            IF @since IS NULL
                DELETE FROM dbo.A
            ELSE
                INSERT INTO dbo.B SELECT x FROM dbo.S
            WHILE EXISTS (SELECT 1 FROM dbo.Queue)
            BEGIN
                UPDATE dbo.C SET x = CASE WHEN y = 1 THEN 2 ELSE 3 END
            END
        END TRY
        BEGIN CATCH
            INSERT INTO dbo.Log (msg) VALUES (ERROR_MESSAGE());
            THROW;
        END CATCH
    """)) == [
        ("delete", "dbo.A", []), ("insert", "dbo.B", ["dbo.S"]), ("update", "dbo.C", []),
        ("insert", "dbo.Log", []),
    ]


def test_local_tables_are_followed_back():
    sql = procedure("""
        DECLARE @t TABLE (a int);
        CREATE TABLE #stage (a int);
        INSERT INTO #stage SELECT a FROM dbo.S;
        INSERT INTO @t SELECT a FROM #stage;
        WITH x AS (SELECT a FROM @t)
        INSERT INTO dbo.T SELECT a FROM x;
    """)
    assert flows(sql) == [("insert", "dbo.T", ["dbo.S"])]
    write = analyze(sql)["writes"][0]
    assert {"#stage", "@t"} <= set(write["sources"][0]["via"])
    assert {item[2] for item in excluded(sql)} == {"local_intermediate"}


def test_variables_and_cursors_carry_values():
    assert flows(procedure("""
        DECLARE @key int = (SELECT MAX(k) FROM dbo.Keys);
        DECLARE @v int;
        DECLARE c CURSOR FOR SELECT a FROM dbo.S;
        OPEN c; FETCH NEXT FROM c INTO @v;
        INSERT INTO dbo.T (k, v) VALUES (@key, @v);
    """)) == [("insert", "dbo.T", ["dbo.Keys", "dbo.S"])]


def test_merge_is_one_write_and_output_into_is_another():
    assert flows(procedure("""
        MERGE dbo.T AS t
        USING (SELECT k, a FROM dbo.S) AS s ON s.k = t.k
        WHEN MATCHED THEN UPDATE SET a = s.a
        WHEN NOT MATCHED THEN INSERT (k, a) VALUES (s.k, s.a)
        WHEN NOT MATCHED BY SOURCE THEN DELETE
        OUTPUT inserted.k INTO dbo.Audit (k);
    """)) == [("merge", "dbo.T", ["dbo.S"]), ("insert", "dbo.Audit", ["dbo.S"])]


def test_dynamic_sql_is_named_but_never_claimed():
    sql = procedure("""
        DECLARE @sql nvarchar(max) = N'INSERT INTO dbo.T SELECT a FROM dbo.S';
        EXEC sp_executesql @sql;
        EXEC (@sql);
    """)
    assert flows(sql) == []
    assert excluded(sql) == [("insert", "dbo.T", "dynamic_sql")]
    analysis = analyze(sql)
    assert [item["target"] for item in analysis["observations"]] == ["dbo.S"]
    assert "Dynamic SQL" in " ".join(analysis["warnings"])


def test_calls_and_reads_without_a_write_are_observations():
    analysis = analyze(procedure("EXEC dbo.Other @a = 1; SELECT a FROM dbo.S;"))
    assert {(item["operation"], item["target"]) for item in analysis["observations"]} == {
        ("call", "dbo.Other"), ("read", "dbo.S"),
    }


def test_trigger_rows_come_from_its_table():
    assert flows("""
        CREATE TRIGGER dbo.trg ON dbo.Orders AFTER INSERT, UPDATE AS
        INSERT INTO dbo.Audit (k) SELECT k FROM inserted;
    """) == [("insert", "dbo.Audit", ["dbo.Orders"])]


def test_comments_strings_and_quoted_names_are_no_code():
    assert flows(procedure("""
        /* outer /* INSERT INTO dbo.X SELECT 1 */ still a comment */
        -- DELETE FROM dbo.Y
        PRINT 'UPDATE dbo.Z SET a = 1';
        INSERT INTO [dbo].[Order Details] ([select]) SELECT [from] FROM [dbo].[S];
    """)) == [("insert", "dbo.Order Details", ["dbo.S"])]


def test_evidence_points_at_the_lines_that_show_the_name():
    write = analyze(procedure("""
        INSERT INTO dbo.T (a)
        SELECT s.a
        FROM dbo.S s
    """))["writes"][0]
    assert (write["line_start"], write["sources"][0]["line_start"]) == (3, 5)


def test_own_procedures_may_start_like_those_of_the_engine():
    analysis = analyze(procedure("""
        EXEC sp_LoadCustomers;
        EXEC dbo.sp_UpdateDimension;
        EXEC sp_rename 'dbo.A', 'B';
        EXEC dbo.sp_executesql N'SELECT 1';
        EXEC sp_updatestats; EXEC sp_getapplock 'x';
        EXEC msdb.dbo.sp_start_job 'j'; EXEC xp_cmdshell 'dir';
    """))
    assert [item["target"] for item in analysis["observations"]] == [
        "sp_LoadCustomers", "dbo.sp_UpdateDimension",
    ]
