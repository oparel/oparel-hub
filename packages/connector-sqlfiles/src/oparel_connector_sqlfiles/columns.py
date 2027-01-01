"""The columns a query returns: their names, their types and where their values come from.

Names are exact. A type is stated only where the text or a known column proves it; everything
else stays `unknown` rather than guessed. The origins of a column are all columns its expression
names. A column that only a `WHERE` or `JOIN` uses decides which rows appear, not what a value
is, so it is no origin.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace

from oparel_connector_sqlfiles.model import UNKNOWN_TYPE, Column
from oparel_connector_sqlfiles.references import (
    REMOTE_ROWSETS,
    Reference,
    ScalarTest,
    is_engine_rowset,
    is_hint_list,
    is_value_method,
    looks_like_scalar_function,
    name_list,
    read_name,
)
from oparel_connector_sqlfiles.scanner import (
    NUMBER,
    STRING,
    WORD,
    Token,
    matching_parentheses,
    scan,
    string_value,
)
from oparel_connector_sqlfiles.tables import read_type

Lookup = Callable[[tuple[str, ...]], list[Column] | None]

ASSIGNMENTS = frozenset({"=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^="})
_SET_OPERATORS = frozenset({"EXCEPT", "INTERSECT", "UNION"})
_FROM_ENDS = _SET_OPERATORS | {
    "FOR", "GROUP", "HAVING", "OPTION", "ORDER", "WHERE", "WINDOW",
}
_LIST_ENDS = _FROM_ENDS | {"FROM", "INTO"}
_SOURCE_ENDS = frozenset({
    "CROSS", "FULL", "INNER", "JOIN", "LEFT", "ON", "OUTER", "PIVOT", "RIGHT", "TABLESAMPLE",
    "UNPIVOT", "WITH", "FOR", "OUTPUT", "SET", "USING", "WHEN",
})
# Words of an expression that are no column, as long as nobody quotes them.
_EXPRESSION_WORDS = frozenset({
    "ALL", "AND", "ANY", "AS", "ASC", "BETWEEN", "BY", "CASE", "CURRENT", "CURRENT_DATE",
    "CURRENT_TIMESTAMP", "CURRENT_USER", "DEFAULT", "DESC", "DISTINCT", "ELSE", "END", "ESCAPE",
    "EXISTS", "FOR", "FROM", "GROUP", "HAVING", "IN", "IS", "LIKE", "NOT", "NULL", "ON", "OR",
    "ORDER", "OVER", "PERCENT", "SELECT", "SESSION_USER", "SOME", "SYSTEM_USER", "THEN", "TOP",
    "USER", "WHEN", "WHERE", "WITH", "WITHIN",
})
_WINDOW_WORDS = frozenset({
    "FOLLOWING", "PARTITION", "PRECEDING", "RANGE", "ROW", "ROWS", "UNBOUNDED",
})
_CONVERSIONS = frozenset({"CONVERT", "TRY_CONVERT"})
_CASTS = frozenset({"CAST", "PARSE", "TRY_CAST", "TRY_PARSE"})
_DATE_PART_FIRST = frozenset({
    "DATEADD", "DATEDIFF", "DATEDIFF_BIG", "DATENAME", "DATEPART", "DATETRUNC", "DATE_BUCKET",
})
_ROWSET_COLUMNS = {
    "GENERATE_SERIES": ("value",), "OPENJSON": ("key", "value", "type"),
    "STRING_SPLIT": ("value", "ordinal"),
}
# Full-text and semantic search: a key and a score of the engine.
_SEARCHES = frozenset({
    "CONTAINSTABLE", "FREETEXTTABLE", "SEMANTICKEYPHRASETABLE", "SEMANTICSIMILARITYTABLE",
    "VECTOR_SEARCH",
})
_FIRST_ARGUMENT = frozenset({
    "ABS", "FIRST_VALUE", "ISNULL", "LAG", "LAST_VALUE", "LEAD", "LOWER", "LTRIM", "MAX", "MIN",
    "NULLIF", "RTRIM", "TRIM", "UPPER",
})
_FIXED = {
    "CHECKSUM": "int", "COUNT": "int", "COUNT_BIG": "bigint", "DATALENGTH": "int",
    "DATEDIFF": "int", "DATENAME": "nvarchar(30)", "DATEPART": "int", "DAY": "int",
    "DENSE_RANK": "bigint", "EOMONTH": "date", "GETDATE": "datetime", "GETUTCDATE": "datetime",
    "LEN": "int", "MONTH": "int", "NEWID": "uniqueidentifier", "NTILE": "bigint", "RANK": "bigint",
    "ROW_NUMBER": "bigint", "SUSER_SNAME": "nvarchar(128)", "SYSDATETIME": "datetime2(7)",
    "SYSUTCDATETIME": "datetime2(7)", "YEAR": "int",
}

_TEXT_TYPE = re.compile(r"(n?varchar)\((\d+)\)")


@dataclass(frozen=True, slots=True)
class Origin:
    """A column of a stored object, or with `column=None` the object as a whole."""

    target: str
    column: str | None
    line_start: int = field(default=0, compare=False)
    line_end: int = field(default=0, compare=False)


Origins = frozenset[Origin]
_NONE: Origins = frozenset()
# Stands for a name nothing explains. A value made from it may come from any source of its
# statement, which is not the same as a constant.
UNEXPLAINED = Origin("?", None)
# The one column a scalar function returns; it has no name in SQL.
RESULT = "(result)"


@dataclass(frozen=True, slots=True)
class ResultColumn:
    name: str
    data_type: str = UNKNOWN_TYPE
    nullable: bool = True
    origins: Origins = _NONE
    copied: bool = False  # taken over unchanged, not computed
    line_start: int = 0
    line_end: int = 0
    hidden: bool = False


class Rows:
    """The columns of a table, a query or a temporary table, as far as they are known."""

    def __init__(
        self,
        columns: Iterable[ResultColumn] = (),
        *,
        passed: Origins = _NONE,
        target: Origin | None = None,
        unlisted: str | None = None,
        foreign: bool = False,
    ) -> None:
        self.columns = list(columns)
        # Rows from outside this lineage, such as a system view or a table parameter. They have
        # columns nobody lists, and no origin to follow.
        self.foreign = foreign
        # Objects whose columns pass through a `*` although the export does not list them.
        self.passed = passed
        # The stored object itself, for a column the code names and the export lacks.
        self.target = target
        # What to call these rows in a message when their columns are unknown.
        self.unlisted = unlisted
        self._index: dict[str, ResultColumn] | None = None

    def find(self, name: str) -> ResultColumn | None:
        if self._index is None:
            self._index = {}
            for column in self.columns:
                self._index.setdefault(column.name.casefold(), column)
        return self._index.get(name.casefold())

    def column(self, name: str) -> ResultColumn | None:
        """The column, also when only the object it must come from is known."""
        found = self.find(name)
        if found is None and self.foreign:
            return ResultColumn(name)
        if found is not None or not self.passed:
            return found
        if len(self.passed) == 1:
            only = next(iter(self.passed))
            return ResultColumn(name, origins=frozenset({replace(only, column=name)}), copied=True)
        return ResultColumn(name, origins=self.passed)

    def named(self, name: str) -> ResultColumn | None:
        """Like `column`, for code that says which table the column belongs to."""
        found = self.column(name)
        if found is None and self.target is not None:
            return ResultColumn(
                name, origins=frozenset({replace(self.target, column=name)}), copied=True,
            )
        return found

    def star(self) -> list[ResultColumn]:
        return [item for item in self.columns if not item.hidden]

    def whole(self) -> Origins:
        """The objects behind the rows, for a value that depends on them without a column."""
        if self.target is not None:
            return frozenset({self.target})
        return self.passed | {
            replace(origin, column=None) for item in self.columns for origin in item.origins
        }

    def renamed(self, names: Iterable[str]) -> Rows:
        """`AS d (a, b)`: explicit names win; what cannot be matched by position stays vague."""
        wanted = list(names)
        if not wanted:
            return self
        columns = self.star()
        if self.passed or len(columns) != len(wanted):
            return Rows(ResultColumn(name, origins=self.whole()) for name in wanted)
        return Rows(
            replace(column, name=name) for name, column in zip(wanted, columns, strict=True)
        )


class Names:
    """What a name means outside the query that uses it."""

    def __init__(
        self, lookup: Lookup | None = None, is_scalar_function: ScalarTest | None = None,
    ) -> None:
        self._lookup = lookup
        self.is_scalar_function = is_scalar_function

    def rows(self, parts: tuple[str, ...], line_start: int, line_end: int) -> Rows:
        reference = Reference(parts, line_start, line_end)
        if reference.is_local or reference.is_system:
            return Rows(foreign=True)
        return self.stored(parts, line_start, line_end)

    def stored(self, parts: tuple[str, ...], line_start: int, line_end: int) -> Rows:
        target = Origin(".".join(parts), None, line_start, line_end)
        columns = self._lookup(parts) if self._lookup is not None else None
        if columns is None:
            return Rows(passed=frozenset({target}), target=target, unlisted=target.target)
        return Rows(
            (
                ResultColumn(
                    item.name, item.data_type, item.nullable,
                    frozenset({replace(target, column=item.name)}), True, hidden=item.hidden,
                )
                for item in columns
            ),
            target=target,
        )

    def variable(self, name: str) -> ResultColumn | None:
        return None


@dataclass(slots=True)
class Source:
    alias: str
    rows: Rows


# The sources of a query and of the queries around it, the innermost first.
Scope = tuple[list[Source], ...]
Ctes = dict[str, Rows]


@dataclass(slots=True)
class QueryColumns:
    columns: list[Column]
    # Sources whose columns a `*` needs but the export does not contain.
    missing: list[str] = field(default_factory=list)


def query_columns(tokens: list[Token], lookup: Lookup) -> QueryColumns:
    reader = ColumnReader(tokens, Names(lookup))
    rows = reader.query(0, len(tokens), {})
    return QueryColumns(
        [Column(item.name, item.data_type, item.nullable) for item in rows.star()],
        list(dict.fromkeys(reader.missing)),
    )


class ColumnReader:
    def __init__(self, tokens: list[Token], names: Names) -> None:
        self.tokens = tokens
        self.names = names
        self.pairs = matching_parentheses(tokens)
        self.missing: list[str] = []
        self.unexplained: list[Token] = []

    # ---------- queries ----------

    def query(self, start: int, end: int, ctes: Ctes, outer: Scope = ()) -> Rows:
        """A whole query expression. `UNION` adds the origins of every branch by position."""
        tokens = self.tokens
        while start < end and tokens[end - 1].is_symbol(";"):
            end -= 1
        if start < end and tokens[start].key == "WITH":
            start, ctes = self.prelude(start + 1, end, ctes, outer)
        stop = self.until(start, end, _SET_OPERATORS)
        rows = self._branch(start, stop, ctes, outer)
        while stop < end:
            operator = tokens[stop].key
            start = stop + 1
            if start < end and tokens[start].key == "ALL":
                start += 1
            stop = self.until(start, end, _SET_OPERATORS)
            if operator == "UNION":  # the others only remove rows
                rows = _united(rows, self._branch(start, stop, ctes, outer))
        return rows

    def _branch(self, index: int, end: int, ctes: Ctes, outer: Scope) -> Rows:
        tokens = self.tokens
        if index < end and tokens[index].is_symbol("("):  # `(SELECT ...)` as a whole
            return self.query(index + 1, min(self.pairs.get(index, end), end), ctes, outer)
        while index < end and tokens[index].key != "SELECT":
            index += 1
        if index >= end:
            return Rows()
        index += 1
        if index < end and tokens[index].key in {"ALL", "DISTINCT"}:
            index += 1
        if index < end and tokens[index].key == "TOP":
            index += 1
            index = self.pairs.get(index, index) + 1
            if index < end and tokens[index].key == "PERCENT":
                index += 1
            if index + 1 < end and tokens[index].key == "WITH":  # WITH TIES
                index += 2
        stop = self.until(index, end, _LIST_ENDS)
        source = self.until(index, end, _FROM_ENDS | {"FROM"})
        sources: list[Source] = []
        if source < end and tokens[source].key == "FROM":
            sources = self.sources(
                source + 1, self.until(source + 1, end, _FROM_ENDS), ctes, outer,
            )
        return self.select_list(index, stop, ctes, (sources, *outer))

    def prelude(
        self, index: int, end: int, ctes: Ctes, outer: Scope = (),
    ) -> tuple[int, Ctes]:
        """Read `a AS (...), b (x, y) AS (...)` after `WITH`."""
        tokens = self.tokens
        ctes = dict(ctes)
        if index < end and tokens[index].key == "XMLNAMESPACES":
            index = self.pairs.get(index + 1, end) + 2
        while index < end and tokens[index].is_name and tokens[index].key != "SELECT":
            name = tokens[index].text.casefold()
            names, body = name_list(tokens, index + 1)
            if body + 1 >= end or tokens[body].key != "AS":
                break
            close = min(self.pairs.get(body + 1, end), end)
            ctes[name] = Rows(ResultColumn(item) for item in names)
            recursive = any(
                token.is_name and token.text.casefold() == name
                for token in tokens[body + 2:close]
            )
            # A recursive member reads what the round before it has found.
            for _ in range(3 if recursive else 1):
                ctes[name] = self.query(body + 2, close, ctes, outer).renamed(names)
            index = close + 1
            if index < end and tokens[index].is_symbol(","):
                index += 1
                continue
            break
        return index, ctes

    def until(self, index: int, end: int, words: frozenset[str]) -> int:
        """The first of these words outside parentheses and nested `CASE`s, or `end`."""
        while index < end:
            token = self.tokens[index]
            if token.is_symbol("("):
                index = self.pairs.get(index, end)
            elif token.key == "CASE":
                index = self._case_end(index, end)
            elif token.key in words and not self._inside_phrase(index):
                return index
            index += 1
        return end

    def _inside_phrase(self, index: int) -> bool:
        """`IS DISTINCT FROM`, `NEXT VALUE FOR`, `WITHIN GROUP` and `FOR SYSTEM_TIME AS OF`."""
        before = self.tokens[index - 1].key if index else ""
        after = self.tokens[index + 1].key if index + 1 < len(self.tokens) else ""
        return (before, self.tokens[index].key) in {
            ("DISTINCT", "FROM"), ("SYSTEM_TIME", "FROM"), ("VALUE", "FOR"), ("WITHIN", "GROUP"),
        } or (self.tokens[index].key, after) == ("FOR", "SYSTEM_TIME")

    def _case_end(self, index: int, end: int) -> int:
        depth = 0
        while index < end:
            token = self.tokens[index]
            if token.is_symbol("("):
                index = self.pairs.get(index, end)
            elif token.key in {"CASE", "END"}:
                depth += 1 if token.key == "CASE" else -1
                if not depth:
                    return index
            index += 1
        return end

    def items(self, start: int, end: int) -> list[tuple[int, int]]:
        """The parts between commas outside parentheses."""
        items = []
        first = index = start
        while index < end:
            if self.tokens[index].is_symbol("("):
                index = min(self.pairs.get(index, end), end)
            elif self.tokens[index].is_symbol(","):
                items.append((first, index))
                first = index + 1
            index += 1
        if first < end:
            items.append((first, end))
        return items

    def values(self, start: int, end: int, ctes: Ctes, scope: Scope) -> Rows:
        """`(a, b), (c, d)` after `VALUES`: one column per position."""
        rows: Rows | None = None
        for first, last in self.items(start, end):
            if not self.tokens[first].is_symbol("("):
                continue
            close = min(self.pairs.get(first, last), last)
            row = Rows(
                self._expression(f"column{position}", *item, ctes, scope)
                for position, item in enumerate(self.items(first + 1, close), start=1)
            )
            rows = row if rows is None else _united(rows, row)
        return rows if rows is not None else Rows()

    # ---------- FROM ----------

    def sources(self, start: int, end: int, ctes: Ctes, outer: Scope) -> list[Source]:
        tokens = self.tokens
        result: list[Source] = []
        scope = (result, *outer)  # `APPLY` sees the sources to its left
        index = start
        expecting = True
        while index < end:
            token = tokens[index]
            if expecting and token.is_symbol("("):
                close = min(self.pairs.get(index, end), end)
                inner = index + 1
                while inner < close and tokens[inner].is_symbol("("):
                    inner += 1
                opener = tokens[inner].key if inner < close else ""
                if opener in {"SELECT", "WITH"}:
                    rows = self.query(index + 1, close, ctes, scope)
                    index = self._named(close + 1, end, result, rows)
                elif opener == "VALUES":
                    rows = self.values(inner + 1, close, ctes, scope)
                    index = self._named(close + 1, end, result, rows)
                else:
                    result.extend(self.sources(index + 1, close, ctes, outer))
                    index = close + 1
                expecting = False
            elif token.is_symbol("("):
                index = min(self.pairs.get(index, end), end) + 1
            elif token.is_symbol(",") or token.key in {"JOIN", "APPLY"}:
                expecting = True
                index += 1
            elif token.key in {"PIVOT", "UNPIVOT"} and result and (
                index + 1 < end and tokens[index + 1].is_symbol("(")
            ):
                index = self._pivot(index, end, result, ctes, outer)
            elif expecting and token.is_name:
                index = self._source(index, end, result, ctes, scope)
                expecting = False
            else:
                index += 1
        return result

    def _source(
        self, index: int, end: int, result: list[Source], ctes: Ctes, scope: Scope,
    ) -> int:
        tokens = self.tokens
        parts, after = read_name(tokens, index)
        last = after - 1
        rows: Rows | None = None
        called = after < end and tokens[after].is_symbol("(")
        if called:
            close = min(self.pairs.get(after, end), end)
            if is_hint_list(tokens[after + 1:close]):
                called = False
            elif is_engine_rowset(parts) or is_value_method(parts):
                rows, close = self._engine_rows(parts, after, close, end, ctes, scope)
            after = close + 1
        if not called and len(parts) == 1:
            rows = ctes.get(parts[0].casefold())
        if rows is None:
            rows = self.names.rows(parts, tokens[index].line, tokens[last].line)
        return self._named(after, end, result, rows, parts[-1])

    def _named(
        self, index: int, end: int, result: list[Source], rows: Rows, name: str = "",
    ) -> int:
        """Read an optional alias and its column names, as in `AS d (a, b)`."""
        tokens = self.tokens
        if index + 1 < end and tokens[index].key == "FOR" and (
            tokens[index + 1].key == "SYSTEM_TIME"
        ):
            index = self._after_system_time(index + 2, end)
        if index < end and tokens[index].key == "AS":
            index += 1
        if index < end and tokens[index].is_name and tokens[index].key not in _SOURCE_ENDS:
            name = tokens[index].text
            index += 1
            names, after = name_list(tokens, index)
            if names and not is_hint_list(tokens[index + 1:after - 1]):
                rows = rows.renamed(names)
                index = after
        result.append(Source(name.casefold(), rows))
        return index

    def _after_system_time(self, index: int, end: int) -> int:
        """Skip `AS OF x`, `FROM x TO y`, `BETWEEN x AND y`, `CONTAINED IN (x, y)` or `ALL`."""
        tokens = self.tokens
        opener = tokens[index].key if index < end else ""
        if opener == "ALL":
            return index + 1
        if opener == "CONTAINED":
            return min(self.pairs.get(index + 2, end), end) + 1
        index += 2 if opener == "AS" else 1
        for _ in range(1 if opener == "AS" else 2):
            if index < end and tokens[index].key in {"AND", "TO"}:
                index += 1
            index += 1  # a literal, a variable or a function name
            if index < end and tokens[index].is_symbol("("):
                index = min(self.pairs.get(index, end), end) + 1
        return index

    def _engine_rows(
        self, parts: tuple[str, ...], opening: int, close: int, end: int, ctes: Ctes,
        scope: Scope,
    ) -> tuple[Rows, int]:
        """`OPENJSON(t.Doc)`, `STRING_SPLIT(t.Tags, ',')`, `t.Doc.nodes(...)`: their rows are made
        from their arguments."""
        tokens = self.tokens
        name = parts[-1].upper()
        if name in REMOTE_ROWSETS or name in _SEARCHES:
            return Rows(foreign=True), close
        origins: set[Origin] = set()
        if len(parts) > 1:
            self._add(self._name(parts[:-1], scope), origins, tokens[opening - 1])
        self._collect(opening + 1, close, ctes, scope, origins)
        columns: Iterable[str] = _ROWSET_COLUMNS.get(name, ("value",))
        if close + 2 < end and tokens[close + 1].key == "WITH" and (
            tokens[close + 2].is_symbol("(")
        ):
            opening = close + 2
            close = min(self.pairs.get(opening, end), end)
            columns = [
                tokens[first].text for first, _ in self.items(opening + 1, close)
                if tokens[first].is_name
            ]
        found = frozenset(origins)
        return Rows(ResultColumn(item, origins=found) for item in columns), close

    def _pivot(
        self, index: int, end: int, result: list[Source], ctes: Ctes, outer: Scope,
    ) -> int:
        tokens = self.tokens
        rows = result[-1].rows
        scope: Scope = ([result.pop()], *outer)
        opening, close = index + 1, min(self.pairs.get(index + 1, end), end)
        split = self.until(opening + 1, close, frozenset({"FOR"}))
        names, after = read_name(tokens, split + 1)
        listed: list[str] = []
        if after + 1 < close and tokens[after].key == "IN":
            listed, _ = name_list(tokens, after + 1)
        if tokens[index].key == "PIVOT":  # SUM(Amount) FOR Month IN ([1], [2])
            origins: set[Origin] = set()
            self._collect(opening + 1, split, ctes, scope, origins)
            if names:
                self._add(self._name(names, scope), origins, tokens[split + 1])
            used = {token.text.casefold() for token in tokens[opening + 1:after] if token.is_name}
            found = frozenset(origins)
            made = [ResultColumn(name, origins=found) for name in listed]
        else:  # Amount FOR Month IN (Jan, Feb): the names of the columns become values
            used = {name.casefold() for name in listed}
            parts = [item for name in listed if (item := rows.column(name)) is not None]
            value = _merged(tokens[opening + 1].text, parts)
            made = [value, *(ResultColumn(name) for name in names[-1:])]
        kept = [item for item in rows.star() if item.name.casefold() not in used]
        return self._named(
            close + 1, end, result,
            Rows([*kept, *made], passed=rows.passed, unlisted=rows.unlisted),
        )

    # ---------- SELECT list ----------

    def select_list(self, start: int, end: int, ctes: Ctes, scope: Scope) -> Rows:
        columns: list[ResultColumn] = []
        passed: Origins = _NONE
        for first, last in self.items(start, end):
            tokens = self.tokens
            if tokens[last - 1].is_symbol("*") and (
                last - first == 1 or tokens[last - 2].is_symbol(".")
            ):
                alias = tokens[last - 3].text.casefold() if last - first >= 3 else None
                for source in scope[0]:
                    if alias is not None and source.alias != alias:
                        continue
                    if source.rows.unlisted is not None:
                        self.missing.append(source.rows.unlisted)
                    passed |= source.rows.passed
                    columns.extend(
                        replace(
                            item, line_start=tokens[first].line, line_end=tokens[last - 1].line,
                        )
                        for item in source.rows.star()
                    )
            else:
                columns.append(self._item(first, last, ctes, scope, len(columns)))
        return Rows(columns, passed=passed)

    def _item(
        self, start: int, end: int, ctes: Ctes, scope: Scope, position: int,
    ) -> ResultColumn:
        tokens = self.tokens
        name: str | None = None
        first, last = start, end
        if end - start > 2 and tokens[start].is_name and (
            tokens[start + 1].is_symbol("=")
            or (tokens[start].text.startswith("@") and tokens[start + 1].text in ASSIGNMENTS)
        ):
            name, first = tokens[start].text, start + 2
        elif end - start > 2 and tokens[end - 2].key == "AS":
            name, last = _alias_text(tokens[end - 1]), end - 2
        elif (
            end - start > 1
            and (tokens[end - 1].is_name or tokens[end - 1].kind == STRING)
            and not tokens[end - 2].is_symbol(".")
            and tokens[end - 1].key not in {"END", "NULL"}
            and (tokens[end - 2].kind != "symbol" or tokens[end - 2].is_symbol(")"))
        ):
            name, last = _alias_text(tokens[end - 1]), end - 1
        elif tokens[end - 1].is_name and tokens[end - 1].key != "END":
            parts, after = read_name(tokens, start)
            name = parts[-1] if after == end else None
        return self._expression(name or f"column{position + 1}", first, last, ctes, scope)

    def _expression(
        self, name: str, start: int, end: int, ctes: Ctes, scope: Scope,
    ) -> ResultColumn:
        origins, copied = self.value(start, end, ctes, scope)
        lines = (
            (self.tokens[start].line, self.tokens[end - 1].line) if start < end else (0, 0)
        )
        return ResultColumn(
            name, self._type(start, end, ctes, scope), True, origins, copied, *lines,
        )

    # ---------- where a value comes from ----------

    def value(self, start: int, end: int, ctes: Ctes, scope: Scope) -> tuple[Origins, bool]:
        """The origins of an expression, and whether it only takes over one column."""
        tokens = self.tokens
        while start < end and tokens[start].is_symbol("(") and self.pairs.get(start) == end - 1:
            if tokens[start + 1].key in {"SELECT", "WITH"}:
                columns = self.query(start + 1, end - 1, ctes, scope).columns
                return (  # several columns only with FOR XML or FOR JSON
                    frozenset(origin for item in columns for origin in item.origins),
                    len(columns) == 1 and columns[0].copied,
                )
            start, end = start + 1, end - 1
        if start < end and tokens[start].is_name and (
            tokens[start].key not in _EXPRESSION_WORDS
        ):
            parts, after = read_name(tokens, start)
            if after == end:
                found: set[Origin] = set()
                column = self._name(parts, scope)
                self._add(column, found, tokens[start])
                return frozenset(found), column is not None and column.copied
        origins: set[Origin] = set()
        self._collect(start, end, ctes, scope, origins)
        return frozenset(origins), False

    def _collect(
        self, index: int, end: int, ctes: Ctes, scope: Scope, origins: set[Origin], *,
        window: bool = False,
    ) -> None:
        tokens = self.tokens
        while index < end:
            token = tokens[index]
            if token.is_symbol("(") and tokens[index + 1:index + 2] and (
                tokens[index + 1].key in {"SELECT", "WITH"}
            ):
                close = min(self.pairs.get(index, end), end)
                if tokens[index - 1].key != "EXISTS":
                    for column in self.query(index + 1, close, ctes, scope).columns:
                        origins |= column.origins
                index = close + 1
                continue
            if not token.is_name or (index and tokens[index - 1].is_symbol("$")):  # `$action`
                index += 1
                continue
            parts, after = read_name(tokens, index)
            opens = after < end and tokens[after].is_symbol("(")
            if opens and token.key == "OVER":
                close = min(self.pairs.get(after, end), end)
                self._collect(after + 1, close, ctes, scope, origins, window=True)
                index = close + 1
            elif len(parts) == 1 and (  # also `IN (...)` and `EXISTS (...)`
                token.key in _EXPRESSION_WORDS or (window and token.key in _WINDOW_WORDS)
            ):
                index = after
            elif opens:
                index = self._called(parts, index, after, end, ctes, scope, origins)
            elif token.kind == WORD and (skipped := self._phrase(index, end)):
                index = skipped
            else:
                self._add(self._name(parts, scope), origins, token)
                index = after

    def _phrase(self, index: int, end: int) -> int:
        """The index after words that belong to the syntax around them, or 0."""
        keys = [token.key for token in self.tokens[index:min(index + 3, end)]]
        if keys[:1] == ["COLLATE"]:
            return index + 2
        if keys == ["NEXT", "VALUE", "FOR"]:  # a sequence, not a column
            return read_name(self.tokens, index + 3)[1]
        if keys == ["AT", "TIME", "ZONE"]:
            return index + 3
        if keys[:2] in (["IGNORE", "NULLS"], ["RESPECT", "NULLS"]):
            return index + 2
        if keys[:1] in (["BOTH"], ["LEADING"], ["TRAILING"]) and index > 1 and (
            self.tokens[index - 2].key == "TRIM"
        ):
            return index + 1
        return 0

    def _called(
        self, parts: tuple[str, ...], index: int, opening: int, end: int, ctes: Ctes,
        scope: Scope, origins: set[Origin],
    ) -> int:
        """Collect from a call and return the index from which to read on."""
        tokens = self.tokens
        close = min(self.pairs.get(opening, end), end)
        if len(parts) > 1:
            if looks_like_scalar_function(parts, self.names.is_scalar_function):
                function = Reference(parts, tokens[index].line, tokens[opening - 1].line)
                if not function.is_system:
                    test = self.names.is_scalar_function
                    exported = test is not None and test(parts)
                    origins.add(
                        Origin(
                            function.target, RESULT if exported else None,
                            function.line_start, function.line_end,
                        )
                    )
            else:  # a method of an xml or spatial column
                self._add(self._name(parts[:-1], scope), origins, tokens[index])
            return opening + 1
        function_name = tokens[index].key
        if function_name in _CASTS:
            split = self.until(opening + 1, close, frozenset({"AS"}))
            self._collect(opening + 1, split, ctes, scope, origins)
            return close + 1
        if function_name in _CONVERSIONS or function_name in _DATE_PART_FIRST:
            for item in self.items(opening + 1, close)[1:]:
                self._collect(*item, ctes, scope, origins)
            return close + 1
        if function_name in {"COUNT", "COUNT_BIG"}:
            counted: set[Origin] = set()
            self._collect(opening + 1, close, ctes, scope, counted)
            if not counted and scope:  # `COUNT(*)` depends on the rows, not on a column
                counted = {item for source in scope[0] for item in source.rows.whole()}
            origins |= counted
            return close + 1
        return opening + 1

    def _add(self, column: ResultColumn | None, origins: set[Origin], token: Token) -> None:
        if column is not None:
            origins |= column.origins
        elif not token.text.startswith("@"):  # a parameter comes from no table
            origins.add(UNEXPLAINED)
            self.unexplained.append(token)

    def _name(self, parts: tuple[str, ...], scope: Scope) -> ResultColumn | None:
        if parts[0].startswith("@"):
            return self.names.variable(parts[0])
        name = parts[-1]
        if len(parts) > 1:
            qualifier = parts[-2].casefold()
            for level in scope:
                for source in level:
                    if source.alias == qualifier:
                        return source.rows.named(name)
            # `t.Location.Lat` reads a property of a column.
            found = self._name(parts[:-1], scope)
            return replace(found, copied=False, data_type=UNKNOWN_TYPE) if found else None
        for level in scope:
            known = [item for source in level if (item := source.rows.find(name)) is not None]
            if known:
                return known[0] if len(known) == 1 else _merged(name, known)
            unlisted = [
                source.rows for source in level if source.rows.passed or source.rows.foreign
            ]
            if len(unlisted) == 1:
                return unlisted[0].column(name)
            if unlisted:  # one of them has it, and nothing here says which one
                return ResultColumn(
                    name, origins=frozenset(item for rows in unlisted for item in rows.passed),
                )
        return None

    # ---------- types ----------

    def _type(self, start: int, end: int, ctes: Ctes, scope: Scope) -> str:
        tokens = self.tokens
        if start >= end:
            return UNKNOWN_TYPE
        token = tokens[start]
        if token.is_symbol("(") and self.pairs.get(start) == end - 1:
            if tokens[start + 1].key in {"SELECT", "WITH"}:
                columns = self.query(start + 1, end - 1, ctes, scope).columns
                return columns[0].data_type if columns else UNKNOWN_TYPE
            return self._type(start + 1, end - 1, ctes, scope)
        if end - start == 1 and token.kind == NUMBER:
            return "int" if token.text.isdigit() else UNKNOWN_TYPE
        if end - start == 1 and token.kind == STRING:
            kind = "nvarchar" if token.text[:1] in "Nn" else "varchar"
            return f"{kind}({max(1, len(string_value(token)))})"
        if token.key == "CASE":
            return self._case_type(start, end, ctes, scope)
        if not token.is_name:
            return UNKNOWN_TYPE
        declared = self._xml_value_type(start, end)
        if declared is not None:
            return declared
        parts, after = read_name(tokens, start)
        if after == end:
            column = self._name(parts, scope) if token.key not in _EXPRESSION_WORDS else None
            return column.data_type if column is not None else UNKNOWN_TYPE
        close = self.pairs.get(after) if tokens[after].is_symbol("(") else None
        if close is None or len(parts) != 1:
            return UNKNOWN_TYPE
        function = parts[0].upper()
        window = close + 1 < end and tokens[close + 1].key in {"OVER", "WITHIN"}
        if close != end - 1 and not window:
            return UNKNOWN_TYPE  # part of a larger expression
        arguments = self.items(after + 1, close)
        if function in {"CAST", "TRY_CAST"}:
            split = self.until(after + 1, close, frozenset({"AS"}))
            return read_type(tokens[:close], split + 1)[0] if split < close else UNKNOWN_TYPE
        if function in _CONVERSIONS:
            return read_type(tokens[:close], after + 1)[0]
        if function in _FIXED:
            return _FIXED[function]
        if not arguments:
            return UNKNOWN_TYPE
        if function == "COALESCE":  # the strongest type of all arguments, not the first one
            return _common_type({self._type(*item, ctes, scope) for item in arguments})
        inner = self._type(*arguments[0], ctes, scope)
        if function == "SUM":
            return _sum_type(inner)
        return inner if function in _FIRST_ARGUMENT else UNKNOWN_TYPE

    def _case_type(self, start: int, end: int, ctes: Ctes, scope: Scope) -> str:
        """Stated only when every branch that has a type agrees."""
        if self.tokens[end - 1].key != "END":
            return UNKNOWN_TYPE
        words = frozenset({"ELSE", "END", "THEN", "WHEN"})
        types = set()
        index = start + 1
        while (index := self.until(index, end, words)) < end:
            opener = self.tokens[index].key
            following = self.until(index + 1, end, words)
            if opener in {"ELSE", "THEN"} and self.tokens[index + 1].key != "NULL":
                types.add(self._type(index + 1, following, ctes, scope))
            index = max(index + 1, following)
        return _common_type(types)

    def _xml_value_type(self, start: int, end: int) -> str | None:
        """`doc.value('(path)[1]', 'nvarchar(50)')` names its type in the second argument."""
        tokens = self.tokens
        last = tokens[end - 2] if end - start > 6 and tokens[end - 1].is_symbol(")") else None
        if last is None or last.kind != STRING or not tokens[end - 3].is_symbol(","):
            return None
        opening = next(
            (index for index in range(end - 3, start, -1) if self.pairs.get(index) == end - 1),
            start,
        )
        if opening - start < 3 or tokens[opening - 1].key != "VALUE":
            return None
        return read_type(scan(string_value(last)), 0)[0]


def rename(columns: list[Column], names: list[str] | tuple[str, ...]) -> list[Column]:
    """Explicit column names win; without inferred columns only the names are known."""
    if not names:
        return columns
    return [
        Column(name, columns[index].data_type, columns[index].nullable)
        if index < len(columns) and len(columns) == len(names) else Column(name)
        for index, name in enumerate(names)
    ]


def _united(first: Rows, second: Rows) -> Rows:
    """Two branches of a `UNION`, or two rows of `VALUES`."""
    left, right = first.star(), second.star()
    passed = first.passed | second.passed
    if passed or len(left) != len(right):
        # Without all columns there is no position to go by.
        added = second.whole()
        return Rows(
            (
                replace(item, origins=item.origins | added, copied=False) if added else item
                for item in left
            ),
            passed=passed,
        )
    return Rows(
        replace(
            item, origins=item.origins | other.origins,
            copied=all(part.copied for part in (item, other) if part.origins),
        )
        for item, other in zip(left, right, strict=True)
    )


def _merged(name: str, columns: list[ResultColumn]) -> ResultColumn:
    return ResultColumn(
        name, _common_type({item.data_type for item in columns}),
        origins=frozenset(origin for item in columns for origin in item.origins),
        copied=all(item.copied for item in columns if item.origins),
    )


def _alias_text(token: Token) -> str:
    return string_value(token) if token.kind == STRING else token.text


def _common_type(types: set[str]) -> str:
    """The one type, or for texts of one kind the longest; anything else is not proven."""
    if len(types) == 1:
        return next(iter(types))
    texts = [_TEXT_TYPE.fullmatch(item) for item in types]
    if texts and all(texts) and len({item[1] for item in texts if item}) == 1:
        return max(types, key=lambda item: int(item[item.index("(") + 1:-1]))
    return UNKNOWN_TYPE


def _sum_type(inner: str) -> str:
    if inner in {"int", "smallint", "tinyint"}:
        return "int"
    if inner.startswith(("decimal(", "numeric(")):
        return f"decimal(38,{inner.rstrip(')').rpartition(',')[2]})"
    return {"bigint": "bigint", "float": "float", "money": "money", "real": "float",
            "smallmoney": "money"}.get(inner, UNKNOWN_TYPE)
