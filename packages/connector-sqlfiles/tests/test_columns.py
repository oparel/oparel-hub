"""Which column feeds which: through queries, temporary tables, variables and calls."""

from __future__ import annotations

from textwrap import dedent

import pytest

pytest.importorskip("oparel_connector_sqlfiles")

from oparel.lineage.source import SourceDefinition
from oparel_connector_sqlfiles.analyzer import TsqlLineageAnalyzer
from oparel_connector_sqlfiles.model import Column

TABLES = {
    "dbo.orders": ("OrderID", "CustomerID", "Amount", "Tax", "Doc"),
    "dbo.customers": ("CustomerID", "Name", "City"),
    "dbo.rates": ("Currency", "Rate"),
    "dbo.months": ("Product", "Jan", "Feb"),
}
FACT = [
    Column("FactKey", skipped=True), Column("OrderID"), Column("Customer"), Column("Amount"),
    Column("Net", skipped=True, uses=("Amount",)),
]


def lookup(parts: tuple[str, ...]) -> list[Column] | None:
    name = ".".join(parts).casefold()
    if name == "dbo.fact":
        return FACT
    return [Column(item) for item in TABLES[name]] if name in TABLES else None


def returned(parts: tuple[str, ...]) -> list[str] | None:
    return ["OrderID", "Total"] if parts[-1].casefold() == "getorders" else None


def analyze(sql: str, *, catalog: bool = True) -> dict:
    definition = SourceDefinition(
        external_id="p", kind="procedure", name="p", qualified_name="p", language="tsql",
        source_reference="p.sql", content=dedent(sql).strip(),
    )
    analyzer = TsqlLineageAnalyzer(None, lookup, returned) if catalog else TsqlLineageAnalyzer()
    result = analyzer.analyze(definition)
    assert result.complete, result.failure_code
    return result.analysis


def shown(columns: list[dict]) -> dict[str, list[str]]:
    return {
        item["column"]: [
            f"{source['target']}.{source['column'] or '*'}" for source in item["sources"]
        ]
        for item in columns
    }


def written(
    body: str, target: str = "dbo.T", *, catalog: bool = True,
) -> dict[str, list[str]] | None:
    """The column flows of the one write to `target`."""
    sql = f"CREATE PROCEDURE dbo.p @p int AS\nBEGIN\n{dedent(body).strip()}\nEND"
    analysis = analyze(sql, catalog=catalog)
    found = [item for item in analysis["writes"] if item["target"] == target]
    assert len(found) == 1, analysis["writes"]
    for flow in found[0].get("columns", ()):
        named = {source["target"] for source in found[0]["sources"]} | {target}
        assert {source["target"] for source in flow["sources"]} <= named
    return shown(found[0]["columns"]) if "columns" in found[0] else None


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # Expressions
        ("INSERT dbo.T (a, b) SELECT o.Amount, o.Amount + o.Tax FROM dbo.Orders o",
         {"a": ["dbo.Orders.Amount"], "b": ["dbo.Orders.Amount", "dbo.Orders.Tax"]}),
        ("INSERT dbo.T (a) SELECT CASE WHEN o.Tax > 0 THEN o.Amount ELSE 0 END FROM dbo.Orders o",
         {"a": ["dbo.Orders.Amount", "dbo.Orders.Tax"]}),
        ("INSERT dbo.T (a, b, c) SELECT 1, @p, GETDATE() FROM dbo.Orders",
         {"a": [], "b": [], "c": []}),
        ("INSERT dbo.T (a) SELECT CONVERT(date, CAST(DATEADD(day, 1, Doc) AS datetime2(3)), 104)"
         " FROM dbo.Orders", {"a": ["dbo.Orders.Doc"]}),
        ("INSERT dbo.T (a) SELECT SUM(Amount) OVER (PARTITION BY CustomerID ORDER BY OrderID"
         " ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) FROM dbo.Orders",
         {"a": ["dbo.Orders.Amount", "dbo.Orders.CustomerID", "dbo.Orders.OrderID"]}),
        ("INSERT dbo.T (a) SELECT o.Doc.value('(/a)[1]', 'int') FROM dbo.Orders o",
         {"a": ["dbo.Orders.Doc"]}),
        ("INSERT dbo.T (a, b) SELECT NEXT VALUE FOR dbo.Seq, Name COLLATE Latin1_General_CI_AS"
         " FROM dbo.Customers", {"a": [], "b": ["dbo.Customers.Name"]}),
        # A filter or a join decides about rows, not about values
        ("INSERT dbo.T (a) SELECT c.Name FROM dbo.Orders o JOIN dbo.Customers c"
         " ON c.CustomerID = o.CustomerID WHERE o.Amount > 5", {"a": ["dbo.Customers.Name"]}),
        # Names without a table resolve through the catalog
        ("INSERT dbo.T (a, b) SELECT Name, Amount FROM dbo.Orders o JOIN dbo.Customers c"
         " ON c.CustomerID = o.CustomerID",
         {"a": ["dbo.Customers.Name"], "b": ["dbo.Orders.Amount"]}),
        # An unlisted table: its columns count when no listed table has them
        ("INSERT dbo.T (a, b) SELECT Name, Other FROM dbo.Customers, dbo.Unlisted",
         {"a": ["dbo.Customers.Name"], "b": ["dbo.Unlisted.Other"]}),
        ("INSERT dbo.T (a) SELECT Other FROM dbo.Unlisted, dbo.Hidden",
         {"a": ["dbo.Hidden.*", "dbo.Unlisted.*"]}),
        # Whole objects
        ("INSERT dbo.T (a) SELECT COUNT(*) FROM dbo.Orders", {"a": ["dbo.Orders.*"]}),
        ("INSERT dbo.T (a) SELECT dbo.fnRate(o.Amount) FROM dbo.Orders o",
         {"a": ["dbo.fnRate.*", "dbo.Orders.Amount"]}),
        # Query shapes
        ("INSERT dbo.T (a) SELECT Amount FROM dbo.Orders UNION ALL SELECT Rate FROM dbo.Rates",
         {"a": ["dbo.Orders.Amount", "dbo.Rates.Rate"]}),
        ("INSERT dbo.T (a) SELECT Amount FROM dbo.Orders EXCEPT SELECT Rate FROM dbo.Rates",
         {"a": ["dbo.Orders.Amount"]}),
        ("INSERT dbo.T (a) SELECT (SELECT MAX(Rate) FROM dbo.Rates WHERE Currency = o.Doc)"
         " FROM dbo.Orders o", {"a": ["dbo.Rates.Rate"]}),
        ("INSERT dbo.T (a) SELECT CASE WHEN EXISTS (SELECT * FROM dbo.Rates) THEN Amount END"
         " FROM dbo.Orders", {"a": ["dbo.Orders.Amount"]}),
        ("INSERT dbo.T (a) SELECT x.total FROM dbo.Orders o"
         " CROSS APPLY (SELECT o.Amount + o.Tax AS total) x",
         {"a": ["dbo.Orders.Amount", "dbo.Orders.Tax"]}),
        ("INSERT dbo.T (a) SELECT v.x FROM dbo.Orders o CROSS APPLY (VALUES (o.Amount), (o.Tax))"
         " v (x)", {"a": ["dbo.Orders.Amount", "dbo.Orders.Tax"]}),
        ("INSERT dbo.T (a) SELECT j.k FROM dbo.Orders o CROSS APPLY OPENJSON(o.Doc)"
         " WITH (k int '$.k') j", {"a": ["dbo.Orders.Doc"]}),
        ("INSERT dbo.T (a) SELECT s.value FROM dbo.Orders o"
         " CROSS APPLY STRING_SPLIT(o.Doc, ',') s", {"a": ["dbo.Orders.Doc"]}),
        ("INSERT dbo.T (a) SELECT n.c.value('.', 'int') FROM dbo.Orders o"
         " CROSS APPLY o.Doc.nodes('/x') n(c)", {"a": ["dbo.Orders.Doc"]}),
        ("INSERT dbo.T (a) SELECT o.Amount FROM dbo.Orders FOR SYSTEM_TIME AS OF @p AS o"
         " JOIN dbo.Customers FOR SYSTEM_TIME AS OF @p AS c ON c.CustomerID = o.CustomerID",
         {"a": ["dbo.Orders.Amount"]}),
        ("INSERT dbo.T (a) SELECT o.Amount FROM dbo.Orders o (NOLOCK), dbo.Rates (NOLOCK)",
         {"a": ["dbo.Orders.Amount"]}),
        # PIVOT and UNPIVOT
        ("INSERT dbo.T (a, b) SELECT p.CustomerID, p.[1] FROM"
         " (SELECT CustomerID, Tax, Amount FROM dbo.Orders) s"
         " PIVOT (SUM(Amount) FOR Tax IN ([1], [2])) p",
         {"a": ["dbo.Orders.CustomerID"], "b": ["dbo.Orders.Amount", "dbo.Orders.Tax"]}),
        ("INSERT dbo.T (a, b, c) SELECT u.Product, u.Mon, u.Val FROM dbo.Months m"
         " UNPIVOT (Val FOR Mon IN (Jan, Feb)) u",
         {"a": ["dbo.Months.Product"], "b": [], "c": ["dbo.Months.Feb", "dbo.Months.Jan"]}),
    ],
)
def test_values_of_one_insert(body, expected):
    assert written(body) == expected


def test_common_table_expressions_nest_and_recurse():
    assert written("""
        WITH base AS (SELECT CustomerID AS id, Amount AS v FROM dbo.Orders),
        tree (id, v, path) AS (
            SELECT id, v, CAST('' AS nvarchar(100)) FROM base
            UNION ALL
            SELECT t.id, t.v, t.path + c.Name FROM tree t
            JOIN dbo.Customers c ON c.CustomerID = t.id
        )
        INSERT dbo.T (a, b, c) SELECT id, v, path FROM tree
    """) == {
        "a": ["dbo.Orders.CustomerID"], "b": ["dbo.Orders.Amount"], "c": ["dbo.Customers.Name"],
    }


def test_insert_without_a_list_follows_the_order_of_the_table():
    """The engine fills the identity; the computed column follows the column it is made of."""
    assert written(
        "INSERT INTO dbo.Fact SELECT o.OrderID, c.Name, o.Amount FROM dbo.Orders o"
        " JOIN dbo.Customers c ON c.CustomerID = o.CustomerID", "dbo.Fact",
    ) == {
        "OrderID": ["dbo.Orders.OrderID"], "Customer": ["dbo.Customers.Name"],
        "Amount": ["dbo.Orders.Amount"], "Net": ["dbo.Fact.Amount"],
    }


def test_positions_prove_nothing_when_text_and_table_disagree():
    assert written("INSERT INTO dbo.Fact SELECT OrderID FROM dbo.Orders", "dbo.Fact") is None
    assert written("INSERT INTO dbo.T SELECT OrderID FROM dbo.Orders") is None


def test_update_reads_its_target_and_its_sources():
    assert written("""
        UPDATE f SET f.Amount = o.Amount - f.Amount, Customer += c.Name, @p = OrderID = o.OrderID
        FROM dbo.Fact f JOIN dbo.Orders o ON o.OrderID = f.OrderID
        JOIN dbo.Customers c ON c.CustomerID = o.CustomerID
        WHERE o.Tax > 0
    """, "dbo.Fact") == {
        "Amount": ["dbo.Fact.Amount", "dbo.Orders.Amount"], "Customer": ["dbo.Customers.Name"],
        "OrderID": ["dbo.Orders.OrderID"], "Net": ["dbo.Fact.Amount"],
    }
    assert written("UPDATE dbo.Orders SET Tax = Amount * 0.19", "dbo.Orders") == {
        "Tax": ["dbo.Orders.Amount"],
    }


def test_merge_joins_its_branches():
    assert written("""
        MERGE dbo.Fact WITH (HOLDLOCK) AS t
        USING (SELECT OrderID, Amount, Tax, CustomerID FROM dbo.Orders) AS s
        ON t.OrderID = s.OrderID
        WHEN MATCHED AND s.Tax > 0 THEN
            UPDATE SET t.Amount = CASE WHEN s.Tax > 1 THEN s.Amount ELSE 0 END
        WHEN NOT MATCHED THEN INSERT (OrderID, Customer) VALUES (s.OrderID, s.CustomerID)
        WHEN NOT MATCHED BY SOURCE THEN DELETE;
    """, "dbo.Fact") == {
        "Amount": ["dbo.Orders.Amount", "dbo.Orders.Tax"], "OrderID": ["dbo.Orders.OrderID"],
        "Customer": ["dbo.Orders.CustomerID"], "Net": ["dbo.Fact.Amount"],
    }


def test_temporary_tables_variables_and_cursors_are_followed_back():
    assert written("""
        DECLARE @rate decimal(9, 2) = (SELECT MAX(Rate) FROM dbo.Rates), @id int, @name varchar(9)
        CREATE TABLE #work (id int IDENTITY, OrderID int, Total money, Who varchar(9))
        INSERT INTO #work SELECT OrderID, Amount * @rate, NULL FROM dbo.Orders
        DECLARE c CURSOR FAST_FORWARD FOR SELECT CustomerID, Name FROM dbo.Customers
        OPEN c
        FETCH NEXT FROM c INTO @id, @name
        WHILE @@FETCH_STATUS = 0
        BEGIN
            UPDATE #work SET Who = @name WHERE OrderID = @id
            FETCH NEXT FROM c INTO @id, @name
        END
        SELECT w.*, w.Total AS Again INTO #next FROM #work w
        INSERT dbo.T (a, b, c, d) SELECT OrderID, Total, Who, Again FROM #next
    """) == {
        "a": ["dbo.Orders.OrderID"], "b": ["dbo.Orders.Amount", "dbo.Rates.Rate"],
        "c": ["dbo.Customers.Name"], "d": ["dbo.Orders.Amount", "dbo.Rates.Rate"],
    }


def test_a_loop_reads_what_the_text_fills_later():
    assert written("""
        DECLARE @t TABLE (a int)
        WHILE @p > 0
        BEGIN
            INSERT dbo.T (a) SELECT a FROM @t
            INSERT @t SELECT Amount FROM dbo.Orders
        END
    """) == {"a": ["dbo.Orders.Amount"]}


def test_star_over_an_unlisted_table():
    """Its columns are unknown until the code names one."""
    assert written("""
        SELECT *, 1 AS flag INTO #t FROM dbo.Unlisted
        INSERT dbo.T (a, b) SELECT Price, flag FROM #t
    """) == {"a": ["dbo.Unlisted.Price"], "b": []}
    assert written("INSERT dbo.T (a, b) SELECT * FROM dbo.Unlisted") == {
        "a": ["dbo.Unlisted.*"], "b": ["dbo.Unlisted.*"],
    }
    assert written("SELECT * INTO dbo.T FROM dbo.Unlisted") is None
    assert written("SELECT * INTO dbo.T FROM dbo.Rates") == {
        "Currency": ["dbo.Rates.Currency"], "Rate": ["dbo.Rates.Rate"],
    }


def test_rows_of_a_procedure():
    assert written("INSERT dbo.T (a, b) EXEC dbo.GetOrders @p") == {
        "a": ["dbo.GetOrders.OrderID"], "b": ["dbo.GetOrders.Total"],
    }
    assert written("INSERT dbo.T (a, b) EXEC dbo.Unlisted @p") is None
    assert written("""
        CREATE TABLE #rows (a int, b int)
        INSERT #rows EXEC dbo.Unlisted
        INSERT dbo.T (a) SELECT a FROM #rows
    """) == {"a": ["dbo.Unlisted.*"]}


def test_output_stores_new_and_old_rows():
    """A generated key comes from the table that generated it."""
    assert written("""
        DECLARE @new TABLE (k int, v money)
        INSERT dbo.Fact (Amount) OUTPUT inserted.FactKey, inserted.Amount INTO @new
        SELECT Tax FROM dbo.Orders
        INSERT dbo.T (a, b) SELECT k, v FROM @new
    """) == {"a": ["dbo.Fact.FactKey"], "b": ["dbo.Orders.Tax"]}
    assert written("DELETE dbo.Orders OUTPUT deleted.OrderID, @p INTO dbo.T (a, b)") == {
        "a": ["dbo.Orders.OrderID"], "b": [],
    }


def test_a_name_nothing_explains_is_no_constant():
    """The column may come from any source of the write, and says so."""
    assert written("""
        SELECT OrderID INTO #t FROM dbo.Orders
        INSERT dbo.T (a, b) SELECT x.Typo, 1 FROM #t x
    """) == {"a": ["dbo.Orders.*"], "b": []}


def test_without_a_catalog_only_qualified_names_are_certain():
    assert written(
        "INSERT dbo.T (a, b, c) SELECT o.Amount, Name, 1 FROM dbo.Orders o, dbo.Customers c",
        catalog=False,
    ) == {
        "a": ["dbo.Orders.Amount"], "b": ["dbo.Customers.*", "dbo.Orders.*"], "c": [],
    }


def test_removing_rows_fills_no_column():
    assert written("DELETE t FROM dbo.T t JOIN dbo.Orders o ON o.OrderID = t.a") == {}
    assert written("TRUNCATE TABLE dbo.T") == {}


def test_a_trigger_reads_the_changed_rows_of_its_table():
    analysis = analyze("""
        CREATE TRIGGER dbo.tr ON dbo.Orders AFTER UPDATE AS
        INSERT dbo.Log (id, old) SELECT i.OrderID, d.Amount FROM inserted i
        JOIN deleted d ON d.OrderID = i.OrderID
    """)
    assert shown(analysis["writes"][0]["columns"]) == {
        "id": ["dbo.Orders.OrderID"], "old": ["dbo.Orders.Amount"],
    }


def test_returned_rows():
    view = analyze("CREATE VIEW dbo.v (who, total) AS\nSELECT c.Name, SUM(o.Amount)\n"
                   "FROM dbo.Orders o, dbo.Customers c GROUP BY c.Name")
    assert shown(view["columns"]) == {
        "who": ["dbo.Customers.Name"], "total": ["dbo.Orders.Amount"],
    }
    assert [item["transform"] for item in view["columns"]] == ["copy", "expression"]
    inline = analyze("CREATE FUNCTION dbo.f () RETURNS TABLE AS\nRETURN (\n"
                     "SELECT Amount AS a FROM dbo.Orders\n)")
    assert shown(inline["columns"]) == {"a": ["dbo.Orders.Amount"]}
    filled = analyze("CREATE FUNCTION dbo.f () RETURNS @r TABLE (a money, b int) AS\nBEGIN\n"
                     "INSERT @r (a) SELECT Amount FROM dbo.Orders\nRETURN\nEND")
    assert shown(filled["columns"]) == {"a": ["dbo.Orders.Amount"], "b": []}


def test_the_value_of_a_scalar_function():
    function = analyze("""
        CREATE FUNCTION dbo.fnNet (@amount money, @currency char(3)) RETURNS money AS
        BEGIN
            DECLARE @rate decimal(9, 4)
            SELECT @rate = r.Rate FROM dbo.Rates r WHERE r.Currency = @currency
            IF @rate IS NULL RETURN @amount
            RETURN @amount * @rate
        END
    """)
    assert shown(function["columns"]) == {"(result)": ["dbo.Rates.Rate"]}
    definition = SourceDefinition(
        external_id="p", kind="procedure", name="p", qualified_name="p", language="tsql",
        source_reference="p.sql",
        content="CREATE PROC dbo.p AS\n"
                "INSERT dbo.T (a) SELECT dbo.fnNet(Tax, 'EUR') FROM dbo.Orders",
    )
    known = TsqlLineageAnalyzer(lambda parts: parts[-1] == "fnNet", lookup)
    analysis = known.analyze(definition).analysis
    assert analysis is not None
    assert shown(analysis["writes"][0]["columns"]) == {
        "a": ["dbo.fnNet.(result)", "dbo.Orders.Tax"],
    }


def test_result_sets_of_a_procedure():
    """Branches with the same columns belong together; different ones prove nothing."""
    assert shown(analyze("""
        CREATE PROCEDURE dbo.p @x int AS
        IF @x = 1 SELECT OrderID, Amount FROM dbo.Orders
        ELSE SELECT CustomerID, Tax FROM dbo.Orders
    """)["columns"]) == {
        "OrderID": ["dbo.Orders.CustomerID", "dbo.Orders.OrderID"],
        "Amount": ["dbo.Orders.Amount", "dbo.Orders.Tax"],
    }
    assert "columns" not in analyze(
        "CREATE PROCEDURE dbo.p AS\nSELECT OrderID FROM dbo.Orders\nSELECT * FROM dbo.Rates"
    )
    assert analyze("CREATE PROCEDURE dbo.p AS\nDELETE dbo.Orders")["columns"] == []


def test_evidence_is_the_line_of_the_expression():
    analysis = analyze(
        "CREATE PROCEDURE dbo.p AS\nINSERT dbo.T (a, b)\nSELECT Amount,\n"
        "       CASE WHEN Tax > 0\n            THEN Tax END\nFROM dbo.Orders"
    )
    assert [
        (item["line_start"], item["line_end"], item["transform"])
        for item in analysis["writes"][0]["columns"]
    ] == [(3, 3, "copy"), (4, 5, "expression")]
