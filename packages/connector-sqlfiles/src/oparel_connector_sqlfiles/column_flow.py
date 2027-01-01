"""Column by column, where the rows of each write come from.

This runs beside the table-level analysis in `flow`. Temporary tables, table variables, scalar
variables and cursors remember the origins of their columns, so a write ends at stored columns
however many steps lie between. Every branch counts, as it does for tables: what a column can
hold is the union of all statements that fill it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace

from oparel_connector_sqlfiles.columns import (
    ASSIGNMENTS,
    RESULT,
    ColumnReader,
    Ctes,
    Lookup,
    Names,
    Origin,
    Origins,
    ResultColumn,
    Rows,
    Scope,
    Source,
)
from oparel_connector_sqlfiles.model import Column, Table
from oparel_connector_sqlfiles.modules import SCALAR_FUNCTION, TRIGGER, VIEW, ModuleHeader
from oparel_connector_sqlfiles.references import (
    Reference,
    ScalarTest,
    is_hint_list,
    name_list,
    read_name,
)
from oparel_connector_sqlfiles.scanner import Token
from oparel_connector_sqlfiles.statements import Statement, find_word
from oparel_connector_sqlfiles.tables import read_items

# The columns a procedure returns, for `INSERT INTO t EXEC p`; None when that is not known.
Returned = Callable[[tuple[str, ...]], list[str] | None]

_NOTHING: Origins = frozenset()
_CLAUSE_ENDS = frozenset({"FROM", "OPTION", "OUTPUT", "WHERE"})
_MERGE_ENDS = frozenset({"OPTION", "OUTPUT", "WHEN"})


@dataclass(slots=True)
class _Local:
    """A temporary table or table variable, filled statement by statement."""

    columns: dict[str, ResultColumn] = field(default_factory=dict)
    filled: set[str] = field(default_factory=set)
    passed: Origins = _NOTHING
    # Objects that fill it in a way that does not say which column.
    vague: Origins = _NOTHING
    declared: bool = False  # its column list is complete
    skipped: frozenset[str] = frozenset()  # filled by the engine, as an identity is

    def rows(self) -> Rows:
        columns = self.columns.values()
        if not self.vague:
            # `DECLARE @t dbo.OrderList` or a table filled by a caller: columns nobody lists.
            foreign = not self.columns and not self.passed
            return Rows(columns, passed=self.passed, foreign=foreign)
        return Rows(
            (
                replace(item, origins=item.origins | self.vague, copied=False)
                for item in columns
            ),
            passed=self.passed if self.declared else self.passed | self.vague,
        )

    def fill(self, columns: Iterable[ResultColumn]) -> None:
        for item in columns:
            key = item.name.casefold()
            known = self.columns.get(key)
            self.columns[key] = item if known is None else _joined(known, item)
            self.filled.add(key)


class ColumnFlows(Names):
    """The column side of one definition's analysis; `flow` calls it statement by statement."""

    def __init__(
        self,
        header: ModuleHeader | None,
        *,
        lookup: Lookup | None,
        returned: Returned | None,
        is_scalar_function: ScalarTest | None,
        later: ColumnFlows | None,
    ) -> None:
        super().__init__(lookup, is_scalar_function)
        self._header = header
        self._returned = returned
        # The state at the end of an earlier pass: a loop reads what the text fills further down.
        self._later = later
        self._tables: dict[str, _Local] = {}
        self._variables: dict[str, ResultColumn] = {}
        self._cursors: dict[str, Rows] = {}
        self._results: list[Rows] = []
        self._values: list[ResultColumn] = []

    # ---------- names ----------

    def rows(self, parts: tuple[str, ...], line_start: int, line_end: int) -> Rows:
        name = parts[-1].casefold()
        if name.startswith(("#", "@")):
            local = self._local(name)
            if local is None:
                return Rows(foreign=True)
            later = self._later._tables.get(name) if self._later is not None else None
            if later is not None:
                # A loop comes back to a column that the text fills further down.
                local = replace(local, columns={
                    key: later.columns[key]
                    if key not in local.filled and key in later.filled else item
                    for key, item in local.columns.items()
                })
            return local.rows()
        if len(parts) == 1 and name in {"inserted", "deleted"}:
            table = self._header.trigger_table if self._header is not None else None
            if self._header is not None and self._header.kind == TRIGGER:
                return self.stored(*table) if table is not None else Rows()
        return super().rows(parts, line_start, line_end)

    def variable(self, name: str) -> ResultColumn | None:
        key = name.casefold()
        found = self._variables.get(key)
        if found is None and self._later is not None:
            return self._later._variables.get(key)
        return found

    def _local(self, name: str) -> _Local | None:
        local = self._tables.get(name)
        if self._later is not None and (local is None or not (local.columns or local.vague)):
            return self._later._tables.get(name, local)
        return local

    # ---------- statements ----------

    def insert(
        self, statement: Statement, after: int, target: Reference, names: list[str],
        execute: int | None,
    ) -> list[ResultColumn] | None:
        tokens = statement.tokens
        reader, ctes = self._reader(statement)
        if execute is not None:
            rows = self._executed(tokens, execute)
        else:
            start = _rows_start(tokens, after)
            if start is None:  # DEFAULT VALUES
                return []
            if tokens[start].key == "VALUES":
                rows = reader.values(start + 1, len(tokens), ctes, ())
            else:
                rows = reader.query(start, len(tokens), ctes)
        return self._placed(target, names, rows) if rows is not None else None

    def update(
        self, statement: Statement, name: int, after: int, target: Reference,
    ) -> list[ResultColumn] | None:
        """`target` is the table itself, also where the text at `name` is an alias for it."""
        tokens = statement.tokens
        reader, ctes = self._reader(statement)
        end = len(tokens)
        begin = find_word(tokens, "SET", start=after)
        if begin is None:
            return None
        sources = self._from_clause(reader, ctes, begin, end)
        alias = read_name(tokens, name)[0][-1].casefold()
        if all(item.alias != alias for item in sources):
            sources.append(Source(alias, self._target_rows(target)))
        stop = reader.until(begin + 1, end, _CLAUSE_ENDS)
        return self._assignments(reader, begin + 1, stop, ctes, (sources,), target)

    def merge(
        self, statement: Statement, after: int, using: int, target: Reference,
    ) -> list[ResultColumn] | None:
        tokens = statement.tokens
        reader, ctes = self._reader(statement)
        end = len(tokens)
        on = reader.until(using, end, frozenset({"ON"}))
        fed = reader.sources(using + 1, on, ctes, ())
        alias = _alias(tokens, after, using) or target.name
        level = [*fed, Source(alias.casefold(), self._target_rows(target))]
        result: list[ResultColumn] = []
        when = reader.until(on, end, frozenset({"WHEN"}))
        while when < end:
            action = reader.until(when, end, frozenset({"THEN"})) + 1
            when = reader.until(action, end, _MERGE_ENDS)
            if action >= end:
                break
            if tokens[action].key == "UPDATE":
                result.extend(
                    self._assignments(reader, action + 2, when, ctes, (level,), target)
                )
            elif tokens[action].key == "INSERT":
                names, first = name_list(tokens, action + 1)
                if first < when and tokens[first].key == "VALUES":
                    rows = reader.values(first + 1, when, ctes, (fed,))
                    placed = self._placed(target, names, rows)
                    if placed is None:
                        return None
                    result.extend(placed)
            if when < end and tokens[when].key != "WHEN":
                break
        return _by_name(result)

    def output(
        self, statement: Statement, output: int, into: int, target: Reference,
        names: list[str], written: Reference, columns: list[ResultColumn] | None, using: int | None,
    ) -> list[ResultColumn] | None:
        """`OUTPUT inserted.a, deleted.b INTO x (c, d)`: the rows of the written table, new or
        old. A new value comes from where the statement took it, if it set one."""
        tokens = statement.tokens
        reader, ctes = self._reader(statement)
        before = self._target_rows(written)
        new = {item.name.casefold(): item for item in columns or ()}
        if columns is None or statement.kind == "DELETE":
            current = before
        else:
            current = Rows(
                [
                    *(new.pop(item.name.casefold(), item) for item in before.star()),
                    *new.values(),
                ],
                passed=before.passed, target=before.target,
            )
        level = [Source("inserted", current), Source("deleted", before)]
        if using is not None:
            on = reader.until(using, len(tokens), frozenset({"ON"}))
            level.extend(reader.sources(using + 1, on, ctes, ()))
        else:
            level.extend(self._from_clause(reader, ctes, into, len(tokens)))
        return self._placed(
            target, names, reader.select_list(output + 1, into, ctes, (level,)),
        )

    def select(self, statement: Statement, start: int) -> Rows:
        reader, ctes = self._reader(statement)
        return reader.query(start, len(statement.tokens), ctes)

    def select_into(self, target: Reference, rows: Rows) -> list[ResultColumn] | None:
        """The new table has the columns of the query. A `*` over an unlisted table hides some
        of them, unless the export contains the new table."""
        if not rows.passed or target.is_local:
            return _by_name(rows.star())
        known = self._table(target)
        if known is None:
            return None
        return [
            replace(found, name=item.name)
            for item in known if (found := rows.column(item.name)) is not None
        ]

    def selected(self, rows: Rows) -> None:
        """A `SELECT` without a target returns its rows to the caller."""
        self._results.append(rows)

    def return_value(self, tokens: list[Token]) -> None:
        """`RETURN x` in a scalar function."""
        origins, copied = ColumnReader(tokens, self).value(1, len(tokens), {}, ())
        self._values.append(
            ResultColumn(
                RESULT, origins=origins, copied=copied,
                line_start=tokens[0].line, line_end=tokens[-1].line,
            )
        )

    def assign_selected(self, rows: Rows) -> None:
        for item in rows.columns:
            if item.name.startswith("@"):
                self._assign(item.name, item)

    def assign(self, tokens: list[Token], name: str, start: int) -> None:
        """`SET @x = ...` and `DECLARE @x int = ...`, with the value from `start` on."""
        reader = ColumnReader(tokens, self)
        origins, copied = reader.value(start, len(tokens), {}, ())
        self._assign(name, ResultColumn(name, origins=origins, copied=copied))

    def assign_whole(self, name: str, origin: Origin) -> None:
        self._assign(name, ResultColumn(name, origins=frozenset({origin})))

    def declare_table(self, name: str, definition: list[Token]) -> None:
        """`DECLARE @t TABLE (...)` or `CREATE TABLE #t (...)`, given the column list."""
        table = Table("", "", "", 0)
        if definition:
            read_items(table, definition)
        self._tables[name.casefold()] = _Local(
            {
                item.name.casefold(): ResultColumn(item.name, item.data_type, item.nullable)
                for item in table.columns
            },
            declared=bool(table.columns),
            skipped=frozenset(item.name.casefold() for item in table.columns if item.skipped),
        )

    def start_table(self, name: str) -> None:
        self._tables[name.casefold()] = _Local()

    def empty_table(self, name: str) -> None:
        """`TRUNCATE TABLE #t` keeps the columns and drops what filled them."""
        local = self._tables.get(name.casefold())
        if local is None:
            return
        self._tables[name.casefold()] = _Local(
            {
                key: replace(item, origins=_NOTHING, copied=False)
                for key, item in local.columns.items()
            },
            declared=local.declared, skipped=local.skipped,
        )

    def fill_table(
        self, name: str, columns: list[ResultColumn] | None, objects: Iterable[str],
        passed: Origins = _NOTHING,
    ) -> None:
        """Rows written to a temporary table; without columns, only the objects are known."""
        local = self._tables.setdefault(name.casefold(), _Local())
        if columns is None:
            local.vague |= {Origin(target, None) for target in objects}
        else:
            local.fill(columns)
            local.passed |= passed

    def open_cursor(self, name: str, tokens: list[Token], start: int) -> None:
        reader = ColumnReader(tokens, self)
        self._cursors[name.casefold()] = reader.query(start, len(tokens), {})

    def fetch(self, name: str, variables: list[str]) -> None:
        rows = self._cursors.get(name.casefold())
        if rows is None and self._later is not None:
            rows = self._later._cursors.get(name.casefold())
        if rows is None:
            return
        for variable, item in zip(variables, rows.renamed(variables).columns, strict=True):
            self._assign(variable, item)

    def returned(self) -> list[ResultColumn] | None:
        """The rows the definition returns, for a procedure those of every result set. None when
        that is not known, or when several result sets do not share their columns."""
        header = self._header
        if header is not None and header.kind == SCALAR_FUNCTION:
            return _by_name(self._values) or None
        if header is not None and header.result_variable is not None:
            local = self._tables.get(header.result_variable.casefold())
            return local.rows().columns if local is not None else None
        if not self._results:
            return []
        first, *others = self._results
        columns = first.star()
        if any(item.passed or len(item.star()) != len(columns) for item in self._results):
            return None
        for other in others:
            columns = [
                _joined(item, part) for item, part in zip(columns, other.star(), strict=True)
            ]
        if header is not None and header.kind == VIEW:
            columns = Rows(columns).renamed(header.columns).columns
        return _by_name(columns)

    # ---------- helpers ----------

    def _reader(self, statement: Statement) -> tuple[ColumnReader, Ctes]:
        """A reader for the statement, with its leading `WITH` in scope."""
        reader = ColumnReader(statement.tokens, self)
        ctes: Ctes = {}
        if statement.verb and statement.tokens[0].key == "WITH":
            _, ctes = reader.prelude(1, statement.verb, {})
        return reader, ctes

    @staticmethod
    def _from_clause(
        reader: ColumnReader, ctes: Ctes, start: int, end: int,
    ) -> list[Source]:
        begin = reader.until(start, end, frozenset({"FROM"}))
        if begin >= end:
            return []
        stop = reader.until(begin + 1, end, frozenset({"OPTION", "WHERE"}))
        return reader.sources(begin + 1, stop, ctes, ())

    def _target_rows(self, target: Reference) -> Rows:
        return self.rows(target.parts, target.line_start, target.line_end)

    def _target_names(self, target: Reference) -> list[str] | None:
        """The columns an `INSERT` without a list fills, in order."""
        if target.is_local:
            local = self._local(target.name.casefold())
            if local is None or not local.columns or local.passed:
                return None
            return [
                item.name for key, item in local.columns.items() if key not in local.skipped
            ]
        columns = self._table(target)
        return [item.name for item in columns if not item.skipped] if columns else None

    def _table(self, target: Reference) -> list[Column] | None:
        if target.is_local or target.is_system or self._lookup is None:
            return None
        return self._lookup(target.parts)

    def _placed(
        self, target: Reference, names: list[str], rows: Rows,
    ) -> list[ResultColumn] | None:
        """The rows under the names of the columns they fill, or None when those are unknown."""
        wanted = names or self._target_names(target)
        if wanted is None:
            return None
        columns = rows.star()
        if not rows.passed and len(columns) != len(wanted):
            # The text and the exported table disagree, so a position proves nothing.
            return None
        placed = Rows(columns, passed=rows.passed).renamed(wanted).columns
        return self._computed(target, _by_name(placed))

    def _assignments(
        self, reader: ColumnReader, start: int, end: int, ctes: Ctes, scope: Scope,
        target: Reference,
    ) -> list[ResultColumn]:
        """`a = x, t.b = y, @v = c = z, d += 1` and `e.WRITE(x, 0, 0)` after `SET`."""
        tokens = reader.tokens
        result = []
        for first, last in reader.items(start, end):
            parts, after = read_name(tokens, first)
            if not parts or after >= last:
                continue
            variable = parts[0] if parts[0].startswith("@") else None
            if variable is not None and tokens[after].is_symbol("="):
                inner, following = read_name(tokens, after + 1)
                if inner and following < last and tokens[following].is_symbol("="):
                    parts, after = inner, following  # @v = column = expression
            name = parts[-1]
            if tokens[after].is_symbol("(") and len(parts) > 1:  # column.WRITE(...)
                name = parts[-2]
                origins, copied = reader.value(after, last, ctes, scope)
            elif tokens[after].text in ASSIGNMENTS:
                origins, copied = reader.value(after + 1, last, ctes, scope)
                if not tokens[after].is_symbol("="):
                    copied = False
            else:
                continue
            item = ResultColumn(
                name, origins=origins, copied=copied,
                line_start=tokens[first].line, line_end=tokens[last - 1].line,
            )
            if variable is not None:
                self._assign(variable, item)
            if not name.startswith("@"):
                result.append(item)
        return self._computed(target, _by_name(result))

    def _computed(self, target: Reference, columns: list[ResultColumn]) -> list[ResultColumn]:
        """A computed column of the table follows the columns it is made of."""
        known = self._table(target) or []
        written = {item.name.casefold(): item for item in columns}
        spelled = {item.name.casefold(): item.name for item in known}
        result = [
            replace(item, name=spelled.get(item.name.casefold(), item.name)) for item in columns
        ]
        for item in known:
            used = [name for name in item.uses if name.casefold() in written]
            if used:
                source = written[used[0].casefold()]
                result.append(
                    ResultColumn(
                        item.name,
                        origins=frozenset(
                            Origin(target.target, name, target.line_start, target.line_end)
                            for name in item.uses
                        ),
                        line_start=source.line_start, line_end=source.line_end,
                    )
                )
        return result

    def _executed(self, tokens: list[Token], execute: int) -> Rows | None:
        parts, after = read_name(tokens, execute + 1)
        if not parts or parts[0].startswith("@") or self._returned is None:
            return None
        names = self._returned(parts)
        if not names:
            return None
        origin = Origin(
            ".".join(parts), None, tokens[execute + 1].line, tokens[after - 1].line,
        )
        return Rows(
            ResultColumn(
                name, origins=frozenset({replace(origin, column=name)}), copied=True,
                line_start=origin.line_start, line_end=origin.line_end,
            )
            for name in names
        )

    def _assign(self, name: str, item: ResultColumn) -> None:
        key = name.casefold()
        known = self._variables.get(key)
        self._variables[key] = item if known is None else _joined(known, item)


def _joined(first: ResultColumn, second: ResultColumn) -> ResultColumn:
    """Two statements that fill one column."""
    return replace(
        first,
        origins=first.origins | second.origins,
        copied=all(item.copied for item in (first, second) if item.origins),
        line_start=first.line_start or second.line_start,
        line_end=first.line_end or second.line_end,
    )


def _by_name(columns: list[ResultColumn]) -> list[ResultColumn]:
    result: dict[str, ResultColumn] = {}
    for item in columns:
        key = item.name.casefold()
        result[key] = _joined(result[key], item) if key in result else item
    return list(result.values())


def _rows_start(tokens: list[Token], after: int) -> int | None:
    """Where the rows of an `INSERT` begin: at `SELECT`, `VALUES` or a parenthesis before them."""
    start = find_word(tokens, "SELECT", "VALUES", start=after)
    depth = 0
    for index in range(after, start if start is not None else len(tokens)):
        token = tokens[index]
        if token.is_symbol("(") and depth == 0 and index + 1 < len(tokens) and (
            tokens[index + 1].key in {"SELECT", "WITH"} or tokens[index + 1].is_symbol("(")
        ):
            return index
        depth += {"(": 1, ")": -1}.get(token.text, 0) if token.kind == "symbol" else 0
    return start


def _alias(tokens: list[Token], after: int, end: int) -> str | None:
    """`MERGE t WITH (HOLDLOCK) AS a USING ...`: the alias between target and `USING`."""
    index = after
    while index < end:
        if tokens[index].is_symbol("("):
            close = next(
                (item for item in range(index, end) if tokens[item].is_symbol(")")), end,
            )
            if not is_hint_list(tokens[index + 1:close]) and tokens[index - 1].key != "WITH":
                return None
            index = close + 1
        elif tokens[index].is_name and tokens[index].key not in {"AS", "WITH"}:
            return tokens[index].text
        else:
            index += 1
    return None
