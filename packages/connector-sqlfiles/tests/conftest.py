"""A small export as SQL Server Management Studio writes it: partial, two databases, UTF-16."""

from __future__ import annotations

from pathlib import Path

import pytest

STAMP = "/****** Object:  {kind} [{name}]    Script Date: {date} ******/\n"
HEADER = "USE [{database}]\nGO\n{stamp}SET ANSI_NULLS ON\nGO\nSET QUOTED_IDENTIFIER ON\nGO\n"

ORDERS = """CREATE TABLE [dbo].[Orders](
	[OrderID] [int] IDENTITY(1,1) NOT NULL,
	[CustomerID] [int] NOT NULL,
	[OrderDate] [datetime2](7) NOT NULL,
	[Amount] [decimal](18, 2) NULL,
	[Net]  AS ([Amount]/(1.19)) PERSISTED,
 CONSTRAINT [PK_Orders] PRIMARY KEY CLUSTERED ([OrderID] ASC) WITH (PAD_INDEX = OFF) ON [PRIMARY]
) ON [PRIMARY]
GO
ALTER TABLE [dbo].[Orders]  WITH CHECK ADD  CONSTRAINT [FK_Orders_Customers]
FOREIGN KEY([CustomerID])
REFERENCES [dbo].[Customers] ([CustomerID])
GO
ALTER TABLE [dbo].[Orders] CHECK CONSTRAINT [FK_Orders_Customers]
GO
EXEC sys.sp_addextendedproperty @name=N'MS_Description', @value=N'One row per order.' ,
 @level0type=N'SCHEMA',@level0name=N'dbo', @level1type=N'TABLE',@level1name=N'Orders'
GO
"""

RECENT_ORDERS = """CREATE FUNCTION [dbo].[tvfRecentOrders](@since [date])
RETURNS TABLE
AS
RETURN
(
	SELECT o.OrderID, o.CustomerID, o.Amount, c.Name AS CustomerName
	FROM dbo.Orders AS o WITH (NOLOCK)
	JOIN dbo.Customers c (NOLOCK) ON c.CustomerID = o.CustomerID
	WHERE o.OrderDate >= @since
)
GO
"""

SPLIT_ORDERS = """CREATE FUNCTION [dbo].[tvfOrderTotals](@since date)
RETURNS @result TABLE (CustomerID int NOT NULL, Total decimal(38, 2) NULL)
AS
BEGIN
	DECLARE @work TABLE (CustomerID int, Amount decimal(18, 2));
	INSERT INTO @work SELECT CustomerID, Amount FROM dbo.Orders WHERE OrderDate >= @since;
	INSERT @result (CustomerID, Total)
	SELECT CustomerID, SUM(Amount) FROM @work GROUP BY CustomerID;
	RETURN
END
GO
"""

LOAD_SALES = """-- Loads the fact table.
CREATE PROCEDURE [etl].[LoadFactSales]
	@since date = NULL
AS
BEGIN
	SET NOCOUNT ON;
	BEGIN TRY
		BEGIN TRAN;
		SELECT r.OrderID, r.CustomerID, r.Amount
		INTO #recent
		FROM Sales.dbo.tvfRecentOrders(@since) r;

		IF EXISTS (SELECT 1 FROM #recent)
		BEGIN
			;WITH src AS (
				SELECT r.OrderID, d.CustomerKey, r.Amount
				FROM #recent r
				LEFT JOIN dim.Customer d ON d.CustomerID = r.CustomerID
			)
			MERGE fact.Sales AS t
			USING src AS s ON t.OrderID = s.OrderID
			WHEN MATCHED THEN UPDATE SET t.Amount = s.Amount
			WHEN NOT MATCHED THEN INSERT (OrderID, CustomerKey, Amount)
				VALUES (s.OrderID, s.CustomerKey, s.Amount);
		END
		COMMIT;
		EXEC etl.WriteLog @message = N'done';
	END TRY
	BEGIN CATCH
		IF @@TRANCOUNT > 0 ROLLBACK;
		THROW;
	END CATCH
END
GO
"""

SALES_VIEW = """CREATE VIEW [rpt].[vSales]
AS
SELECT s.OrderID, c.Name AS [Customer Name], ISNULL(s.Amount, 0) AS Amount, t.Total
FROM fact.Sales s
JOIN dim.Customer c ON c.CustomerKey = s.CustomerKey
OUTER APPLY Sales.dbo.tvfOrderTotals('20200101') t
GO
"""

DIM_CUSTOMER = """CREATE TABLE [dim].[Customer](
	[CustomerKey] [int] NOT NULL,
	[CustomerID] [int] NOT NULL,
	[Name] [nvarchar](100) NULL
) ON [PRIMARY]
GO
"""


def write_object(
    root: Path, database: str, kind: str, name: str, body: str, *,
    date: str = "01.12.2026 08:00:00",
) -> Path:
    stamp = STAMP.format(kind=kind, name=name, date=date)
    path = root / f"{database}.{name}.{kind}.sql"
    text = HEADER.format(database=database, stamp=stamp) + body
    path.write_bytes(text.replace("\n", "\r\n").encode("utf-16"))
    return path


def write_export(root: Path, *, date: str = "01.12.2026 08:00:00") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for database, kind, name, body in (
        ("Sales", "Table", "dbo.Orders", ORDERS),
        ("Sales", "UserDefinedFunction", "dbo.tvfRecentOrders", RECENT_ORDERS),
        ("Sales", "UserDefinedFunction", "dbo.tvfOrderTotals", SPLIT_ORDERS),
        ("DWH", "Table", "dim.Customer", DIM_CUSTOMER),
        ("DWH", "StoredProcedure", "etl.LoadFactSales", LOAD_SALES),
        ("DWH", "View", "rpt.vSales", SALES_VIEW),
    ):
        write_object(root, database, kind, name, body, date=date)
    return root


@pytest.fixture
def export(tmp_path: Path) -> Path:
    """`dbo.Customers`, `fact.Sales` and `etl.WriteLog` are named in code but not exported."""
    return write_export(tmp_path / "export")
