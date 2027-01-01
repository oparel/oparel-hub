"""Data flow inside one definition: what each write is fed from.

Temporary tables, table variables, scalar variables and cursors are followed back to the physical
objects that filled them. Statements count in text order and every branch counts, so the result
is what the code can do, not what one run did.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace

from oparel_connector_sqlfiles.column_flow import ColumnFlows, Returned
from oparel_connector_sqlfiles.columns import (
    ASSIGNMENTS,
    UNEXPLAINED,
    Lookup,
    Origin,
    ResultColumn,
)
from oparel_connector_sqlfiles.modules import (
    SCALAR_FUNCTION,
    TABLE_FUNCTION,
    TRIGGER,
    VIEW,
    ModuleHeader,
)
from oparel_connector_sqlfiles.references import (
    REMOTE_ROWSETS,
    Reference,
    ScalarTest,
    StatementReferences,
    is_system_procedure,
    name_list,
    read_name,
    read_references,
    used_columns,
)
from oparel_connector_sqlfiles.scanner import (
    STRING,
    Token,
    matching_parentheses,
    scan,
    string_value,
)
from oparel_connector_sqlfiles.statements import Statement, depth_zero, find_word, split_statements

_OUTPUT_ENDS = ("SELECT", "VALUES", "EXEC", "EXECUTE", "FROM", "WHERE", "DEFAULT", "OPTION")


@dataclass(frozen=True, slots=True)
class Source:
    target: str
    line_start: int
    line_end: int
    via: tuple[str, ...] = ()
    reason: str = "Named in a table position of this statement."


@dataclass(slots=True)
class Write:
    operation: str
    target: str
    line_start: int
    line_end: int
    sources: tuple[Source, ...] = ()
    # None for a persistent write, else why no lineage is claimed for it.
    excluded: str | None = None
    reason: str = "The statement names this write target."
    # The columns it fills; None when only the objects are known.
    columns: tuple[ResultColumn, ...] | None = None


@dataclass(frozen=True, slots=True)
class Note:
    """Something static analysis cannot follow, for the reader of the result."""

    code: str
    line: int
    message: str


@dataclass(slots=True)
class Usage:
    """An object the code names; for a table with the columns it is seen to have."""

    parts: tuple[str, ...]
    kind: str
    columns: list[str] = field(default_factory=list)
    written: bool = False


@dataclass(slots=True)
class DefinitionFlow:
    writes: list[Write] = field(default_factory=list)
    reads: dict[str, Source] = field(default_factory=dict)
    calls: dict[str, Source] = field(default_factory=dict)
    notes: list[Note] = field(default_factory=list)
    usages: list[Usage] = field(default_factory=list)
    # The rows this code returns; None when their columns are not known.
    returned: tuple[ResultColumn, ...] | None = None


def analyze_body(
    tokens: list[Token],
    header: ModuleHeader | None = None,
    *,
    is_scalar_function: ScalarTest | None = None,
    columns: bool = False,
    lookup: Lookup | None = None,
    returned: Returned | None = None,
) -> DefinitionFlow:
    """`columns` adds column flows. `lookup` and `returned` tell the columns of a table and of a
    procedure's rows; without them only names the code qualifies can be followed."""
    body = tokens[header.body:] if header is not None else tokens
    if header is not None and header.external:
        flow = DefinitionFlow()
        flow.notes.append(Note("external_code", tokens[0].line, "The body is CLR code, not SQL."))
        return flow
    statements = split_statements(body)
    # Twice, because a loop can read a temporary table before the text shows how it is filled.
    result = DefinitionFlow()
    later: _Analysis | None = None
    for _ in range(2):
        state = ColumnFlows(
            header, lookup=lookup, returned=returned, is_scalar_function=is_scalar_function,
            later=later.columns if later is not None else None,
        ) if columns else None
        if state is not None and header is not None and header.result_variable is not None:
            first, last = header.result_columns or (0, 0)
            state.declare_table(header.result_variable, tokens[first:last])
        analysis = _Analysis(
            header, is_scalar_function, later.locals if later is not None else {}, state,
        )
        analysis.run(statements)
        result, later = analysis.flow, analysis
        if state is not None:
            rows = state.returned()
            if rows is not None:
                reads = tuple(result.reads.values())
                result.returned = tuple(_with_sources("", rows, reads)[0])
    return result


class _Analysis:
    def __init__(
        self,
        header: ModuleHeader | None,
        is_scalar_function: ScalarTest | None,
        later: dict[str, dict[str, Source]],
        columns: ColumnFlows | None = None,
    ) -> None:
        self.columns = columns
        self.header = header
        self.is_scalar_function = is_scalar_function
        self.later = later
        self.locals: dict[str, dict[str, Source]] = {}
        self.sql_texts: dict[str, list[Token]] = {}
        self.dynamic_names: dict[Token, list[str]] = {}
        self.flow = DefinitionFlow()
        self.unfilled: set[str] = set()
        for name in header.parameters if header is not None else ():
            self.locals[name.casefold()] = {}

    def run(self, statements: list[Statement]) -> None:
        for statement in statements:
            self._statement(statement)

    def _statement(self, statement: Statement) -> None:
        tokens = statement.tokens
        self._remember_texts(tokens)
        handler = {
            "BULK": self._bulk_insert,
            "CREATE": self._create,
            "DECLARE": self._declare,
            "DELETE": self._delete,
            "DROP": self._create,
            "EXEC": self._execute,
            "EXECUTE": self._execute,
            "FETCH": self._fetch,
            "INSERT": self._insert,
            "MERGE": self._merge,
            "SELECT": self._select,
            "SET": self._set,
            "TRUNCATE": self._truncate,
            "UPDATE": self._update,
        }.get(statement.kind)
        if handler is not None:
            handler(statement)
        elif statement.kind not in {"ALTER", "GRANT", "REVOKE", "DENY", "USE"}:
            self._read(tokens)
            if self.columns is None or self.header is None:
                return
            opening = 1 if statement.kind == "RETURN" else 0
            if len(tokens) <= opening:
                return
            if self.header.kind in {TABLE_FUNCTION, VIEW} and tokens[opening].is_symbol("("):
                self.columns.selected(self.columns.select(statement, opening))
            elif self.header.kind == SCALAR_FUNCTION and opening:
                self.columns.return_value(tokens)

    # ---------- statements ----------

    def _insert(self, statement: Statement) -> None:
        tokens = statement.tokens
        index = _skip_top(tokens, statement.verb + 1)
        if index < len(tokens) and tokens[index].key == "INTO":
            index += 1
        target = self._target(tokens, index)
        if target is None:
            return
        reference, after = target
        names, rows = name_list(tokens, after)
        execute = find_word(tokens, "EXEC", "EXECUTE", start=after)
        found = self._references(tokens, after, prelude=statement.verb)
        if execute is not None:
            sources = self._executed_rows(tokens, execute)
        else:
            sources = self._sources(found, tokens)
        columns = None
        if self.columns is not None:
            columns = self.columns.insert(statement, rows, reference, names, execute)
        self._write("insert", statement, reference, sources, names=names, columns=columns)
        self._output(statement, after, sources, reference, columns)

    def _update(self, statement: Statement) -> None:
        tokens = statement.tokens
        index = _skip_top(tokens, statement.verb + 1)
        if index < len(tokens) and tokens[index].key == "STATISTICS":
            return
        self._modify("update", statement, index)

    def _delete(self, statement: Statement) -> None:
        tokens = statement.tokens
        index = _skip_top(tokens, statement.verb + 1)
        if index < len(tokens) and tokens[index].key == "FROM":
            index += 1
        self._modify("delete", statement, index)

    def _modify(self, operation: str, statement: Statement, index: int) -> None:
        """UPDATE and DELETE may name an alias of their own FROM clause as the target."""
        tokens = statement.tokens
        target = self._target(tokens, index)
        if target is None:
            return
        reference, after = target
        found = self._references(tokens, after, prelude=statement.verb)
        if len(reference.parts) == 1:
            name = reference.name.casefold()
            named = [
                item for item in found.references
                if item.depth == 0 and item.kind == "table" and not item.via
                and (item.alias or item.name).casefold() == name
            ]
            if named:
                reference = named[0]
                found.references = [
                    item for item in found.references if item.position != reference.position
                ]
            elif name in found.cte_names:
                self._read_found(found, tokens)
                self.flow.writes.append(
                    Write(
                        operation, reference.target, statement.line,
                        max(statement.line, reference.line_end), excluded="unresolved",
                        reason="The write goes through a common table expression.",
                    )
                )
                self.flow.notes.append(
                    Note(
                        "write_through_cte", statement.line,
                        f"{operation.upper()} changes a table through the common table expression "
                        f"{reference.target}.",
                    )
                )
                return
        sources = self._sources(found, tokens)
        columns: list[ResultColumn] | None = []  # removing rows fills no column
        if operation == "update":
            columns = None
            if self.columns is not None:
                columns = self.columns.update(statement, index, after, reference)
        self._write(operation, statement, reference, sources, columns=columns)
        self._output(statement, after, sources, reference, columns)

    def _merge(self, statement: Statement) -> None:
        tokens = statement.tokens
        index = _skip_top(tokens, statement.verb + 1)
        if index < len(tokens) and tokens[index].key == "INTO":
            index += 1
        target = self._target(tokens, index)
        using = find_word(tokens, "USING", start=index)
        if target is None or using is None:
            return
        reference, after = target
        sources = self._sources(
            self._references(tokens, using, prelude=statement.verb), tokens,
        )
        names: list[str] = []
        insert = find_word(tokens, "INSERT", start=using)
        if insert is not None:
            names, _ = name_list(tokens, insert + 1)
        columns = None
        if self.columns is not None:
            columns = self.columns.merge(statement, after, using, reference)
        self._write("merge", statement, reference, sources, names=names, columns=columns)
        self._output(statement, using, sources, reference, columns, using=using)

    def _truncate(self, statement: Statement) -> None:
        tokens = statement.tokens
        index = statement.verb + 1
        if index < len(tokens) and tokens[index].key == "TABLE":
            index += 1
        target = self._target(tokens, index)
        if target is not None:
            self._write("truncate", statement, target[0], (), columns=[])

    def _bulk_insert(self, statement: Statement) -> None:
        tokens = statement.tokens
        if len(tokens) < 3 or tokens[1].key != "INSERT":
            return
        target = self._target(tokens, 2)
        if target is not None:
            self._write("insert", statement, target[0], ())
            self._note("file_source", statement.line, "BULK INSERT loads a file.")

    def _select(self, statement: Statement) -> None:
        tokens = statement.tokens
        into = find_word(tokens, "INTO", start=statement.verb)
        found = self._references(tokens, statement.verb, prelude=statement.verb)
        rows = self.columns.select(statement, statement.verb) if self.columns is not None else None
        if into is not None:
            target = self._target(tokens, into + 1)
            if target is not None:
                sources = self._sources(found, tokens)
                columns = None
                if self.columns is not None and rows is not None:
                    columns = self.columns.select_into(target[0], rows)
                self._write(
                    "select_into", statement, target[0], sources, line=tokens[into].line,
                    names=_output_names(tokens, statement.verb + 1, into), columns=columns,
                    passed=rows.passed if rows is not None else frozenset(),
                )
                return
        self._read_found(found, tokens)
        assigned = _assigned(tokens, statement.verb)
        if self.columns is not None and rows is not None:
            if assigned:
                self.columns.assign_selected(rows)
            else:
                self.columns.selected(rows)
        if assigned:
            sources = self._sources(found, tokens, excluding=assigned)
            for name in assigned:
                self._fill(name, sources)

    def _set(self, statement: Statement) -> None:
        tokens = statement.tokens
        found = self._read(tokens)
        if len(tokens) > 2 and tokens[1].text.startswith("@"):
            self._fill(tokens[1].text, self._sources(found, tokens, excluding=[tokens[1].text]))
            if self.columns is not None and tokens[2].text in ASSIGNMENTS:
                query = find_word(tokens, "FOR", start=3)
                if len(tokens) > 3 and tokens[3].key == "CURSOR" and query is not None:
                    self.columns.open_cursor(tokens[1].text, tokens, query + 1)
                else:
                    self.columns.assign(tokens, tokens[1].text, 3)

    def _declare(self, statement: Statement) -> None:
        tokens = statement.tokens
        if len(tokens) > 1 and not tokens[1].text.startswith("@"):
            if find_word(tokens, "CURSOR") is not None:
                found = self._read(tokens)
                self._fill(f"cursor {tokens[1].text}", self._sources(found, tokens))
                query = find_word(tokens, "FOR")
                if self.columns is not None and query is not None:
                    self.columns.open_cursor(tokens[1].text, tokens, query + 1)
            return
        chunks: list[list[Token]] = [[]]
        outside = set(depth_zero(tokens))
        for index, token in enumerate(tokens[1:], start=1):
            if index in outside and token.is_symbol(","):
                chunks.append([])
            else:
                chunks[-1].append(token)
        for chunk in chunks:
            if not chunk or not chunk[0].text.startswith("@"):
                continue
            name = chunk[0].text
            table = find_word(chunk[:3], "TABLE")
            if table is not None:
                self.locals[name.casefold()] = {}
                if self.columns is not None:
                    self.columns.declare_table(name, chunk[table + 2:-1])
                continue
            self._fill(name, self._sources(self._read(chunk), chunk, excluding=[name]))
            value = next(
                (index for index in depth_zero(chunk) if chunk[index].is_symbol("=")), None,
            )
            if self.columns is not None and value is not None:
                self.columns.assign(chunk, name, value + 1)

    def _fetch(self, statement: Statement) -> None:
        tokens = statement.tokens
        source, into = find_word(tokens, "FROM"), find_word(tokens, "INTO")
        if into is None:
            return
        index = (source if source is not None else 0) + 1
        if index < len(tokens) and tokens[index].key == "GLOBAL":
            index += 1
        name = tokens[index].text
        key = name if name.startswith("@") else f"cursor {name}"
        rows = self._local(key)
        if self.columns is not None:
            self.columns.fetch(
                name, [token.text for token in tokens[into + 1:] if token.text.startswith("@")],
            )
        for token in tokens[into + 1:]:
            if token.text.startswith("@"):
                self._fill(
                    token.text,
                    tuple(replace(item, via=(name, *item.via)) for item in rows.values())
                    if not name.startswith("@") else tuple(rows.values()),
                )

    def _create(self, statement: Statement) -> None:
        """`CREATE TABLE #t` and `DROP TABLE #t` start a temporary table afresh."""
        tokens = statement.tokens
        table = find_word(tokens, "TABLE")
        if table is None:
            return
        index = table + 1
        if tokens[index:index + 1] and tokens[index].key == "IF":
            index += 2
        while index < len(tokens):
            parts, after = read_name(tokens, index)
            if not parts:
                return
            local = parts[-1].casefold()
            if local.startswith("#") and (statement.kind == "CREATE" or local in self.locals):
                self.locals[local] = {}
                if self.columns is not None:
                    close = matching_parentheses(tokens).get(after, after)
                    self.columns.declare_table(local, tokens[after + 1:close])
            if after >= len(tokens) or not tokens[after].is_symbol(","):
                return
            index = after + 1

    def _execute(self, statement: Statement) -> None:
        tokens = statement.tokens
        if len(tokens) > 1 and tokens[1].key == "AS":  # EXECUTE AS USER
            return
        self._read(tokens)
        index = 1
        if len(tokens) > 2 and tokens[1].text.startswith("@") and tokens[2].is_symbol("="):
            index = 3
        self._call(tokens, index)

    # ---------- calls ----------

    def _executed_rows(self, tokens: list[Token], execute: int) -> tuple[Source, ...]:
        """`INSERT INTO t EXEC p` takes the rows the procedure returns."""
        source = self._call(tokens, execute + 1)
        return (source,) if source is not None else ()

    def _call(self, tokens: list[Token], index: int) -> Source | None:
        if index >= len(tokens):
            return None
        if tokens[index].is_symbol("(") or tokens[index].text.startswith("@"):
            self._dynamic(tokens, index)
            return None
        parts, after = read_name(tokens, index)
        if not parts:
            return None
        name = parts[-1].casefold()
        if name == "sp_executesql":
            self._dynamic(tokens, index)
            return None
        if is_system_procedure(parts):
            return None
        source = Source(
            ".".join(parts), tokens[index].line, tokens[after - 1].line,
            reason="Rows or output values of the procedure called here.",
        )
        self.flow.calls.setdefault(
            source.target.casefold(), replace(source, reason="The code executes this procedure."),
        )
        self.flow.usages.append(Usage(parts, "call"))
        for position in range(after, len(tokens)):
            if tokens[position].key in {"OUT", "OUTPUT"}:
                variable = tokens[position - 1].text
                if variable.startswith("@"):
                    self._fill(variable, (source,))
                    if self.columns is not None:
                        self.columns.assign_whole(
                            variable,
                            Origin(source.target, None, source.line_start, source.line_end),
                        )
        return source

    def _dynamic(self, tokens: list[Token], index: int) -> None:
        line = tokens[index].line
        texts = [item for item in tokens if item.kind == STRING]
        for token in tokens[index:]:
            if token.text.startswith("@"):
                texts.extend(self.sql_texts.get(token.text.casefold(), ()))
        named: list[str] = []
        for text in dict.fromkeys(texts):
            if text not in self.dynamic_names:  # one text often runs in several places
                self.dynamic_names[text] = self._dynamic_text(text)
            named.extend(self.dynamic_names[text])
        self._note(
            "dynamic_sql", line,
            "Dynamic SQL is not followed"
            + (f"; its text names {', '.join(dict.fromkeys(named))}." if named else "."),
        )

    def _dynamic_text(self, text: Token) -> list[str]:
        """Names a literal shows. They are hints, so writes stay excluded from the lineage."""
        inner = _Analysis(None, self.is_scalar_function, {})
        inner.run(split_statements(scan(string_value(text))))
        names = []
        last = text.line + text.text.count("\n")
        for write in inner.flow.writes:
            if write.excluded is None:
                names.append(write.target)
                self.flow.writes.append(
                    replace(
                        write, line_start=text.line + write.line_start - 1,
                        line_end=text.line + write.line_end - 1, sources=(),
                        excluded="dynamic_sql", reason="Named as a write in dynamic SQL text.",
                    )
                )
        reads = {
            **inner.flow.reads,
            **{
                source.target.casefold(): source
                for write in inner.flow.writes for source in write.sources
            },
        }
        for call in inner.flow.calls.values():
            names.append(call.target)
            self.flow.calls.setdefault(
                call.target.casefold(),
                Source(call.target, text.line, last, reason="Named in dynamic SQL text."),
            )
        self.flow.usages.extend(item for item in inner.flow.usages if item.kind == "call")
        for key, source in reads.items():
            names.append(source.target)
            self.flow.reads.setdefault(
                key,
                Source(source.target, text.line, last, reason="Named in dynamic SQL text."),
            )
        return names

    def _remember_texts(self, tokens: list[Token]) -> None:
        """String literals of a statement belong to every variable it assigns."""
        texts = [item for item in tokens if item.kind == STRING and len(item.text) > 12]
        if texts:
            for token in tokens:
                if token.text.startswith("@"):
                    self.sql_texts.setdefault(token.text.casefold(), []).extend(texts)

    # ---------- reads, writes and locals ----------

    def _references(
        self, tokens: list[Token], start: int, *, prelude: int = 0,
    ) -> StatementReferences:
        """References from `start` on, with the statement's leading `WITH` in scope."""
        if prelude:
            view = [*tokens[:prelude], *tokens[start:]]
            found = read_references(view, is_scalar_function=self.is_scalar_function)
            shift = start - prelude
            found.references = [_shift(item, prelude, shift) for item in found.references]
            found.direct = [_shift(item, prelude, shift) for item in found.direct]
        else:
            found = read_references(
                tokens, start=start, is_scalar_function=self.is_scalar_function,
            )
        for token in found.remote:
            self._note(
                "remote_source", token.line,
                f"{token.text.upper()} reads another server or a file.",
            )
        self._use(tokens, found.direct)
        return found

    def _read(self, tokens: list[Token]) -> StatementReferences:
        found = self._references(tokens, 0)
        self._read_found(found, tokens)
        return found

    def _read_found(self, found: StatementReferences, tokens: list[Token]) -> None:
        for item in found.references:
            for source in self._physical(item):
                self.flow.reads.setdefault(source.target.casefold(), source)

    def _sources(
        self,
        found: StatementReferences,
        tokens: list[Token],
        *,
        excluding: Iterable[str] = (),
    ) -> tuple[Source, ...]:
        self._read_found(found, tokens)
        result: dict[str, Source] = {}

        def add(items: Iterable[Source], via: tuple[str, ...]) -> None:
            for item in items:
                candidate = replace(item, via=(*via, *item.via)) if via else item
                known = result.get(candidate.target.casefold())
                if known is None or len(candidate.via) < len(known.via):
                    result[candidate.target.casefold()] = candidate

        for reference in found.references:
            if reference.is_local:
                rows = self._local(reference.name, line=reference.line_start)
                if rows is not None:
                    add(rows.values(), (*reference.via, reference.name))
            else:
                add(self._physical(reference), ())
        skipped = {name.casefold() for name in excluding}
        for token in tokens:
            key = token.text.casefold()
            if token.text.startswith("@") and key not in skipped and self.locals.get(key):
                add(self.locals[key].values(), (token.text,))
        return tuple(result.values())

    def _physical(self, reference: Reference) -> tuple[Source, ...]:
        if reference.is_local or reference.is_system:
            return ()
        if (
            self.header is not None
            and self.header.kind == TRIGGER
            and len(reference.parts) == 1
            and reference.name.casefold() in {"inserted", "deleted"}
        ):
            if self.header.trigger_table is None:
                return ()
            parts, start, end = self.header.trigger_table
            return (
                Source(
                    ".".join(parts), start, end, (reference.name, ),
                    "The trigger reads the changed rows of its own table.",
                ),
            )
        return (
            Source(
                reference.target, reference.line_start, reference.line_end, reference.via,
                {
                    "function": "A table function used as a table.",
                    "scalar": "A scalar function whose value this statement uses.",
                }.get(reference.kind, "Named in a table position of this statement."),
            ),
        )

    def _local(self, name: str, line: int | None = None) -> dict[str, Source]:
        key = name.casefold()
        if self.locals.get(key):
            return self.locals[key]
        rows = self.later.get(key)
        if rows:
            return rows
        if key not in self.locals and key.startswith("#") and rows is None:
            self._note_once(
                "outside_temporary_table", line or 1,
                f"The temporary table {name} is created and filled outside this code.", key,
            )
        return {}

    def _note_once(self, code: str, line: int, message: str, key: str) -> None:
        if key not in self.unfilled:
            self.unfilled.add(key)
            self._note(code, line, message)

    def _fill(self, name: str, sources: Iterable[Source]) -> None:
        rows = self.locals.setdefault(name.casefold(), {})
        for source in sources:
            rows.setdefault(source.target.casefold(), source)

    def _target(self, tokens: list[Token], index: int) -> tuple[Reference, int] | None:
        parts, after = read_name(tokens, index)
        if not parts:
            return None
        if len(parts) == 1 and parts[0].upper() in REMOTE_ROWSETS:
            self._note(
                "remote_target", tokens[index].line,
                f"{parts[0].upper()} writes to another server.",
            )
        return (
            Reference(parts, tokens[index].line, tokens[after - 1].line, position=-1), after,
        )

    def _write(
        self,
        operation: str,
        statement: Statement,
        target: Reference,
        sources: tuple[Source, ...],
        *,
        line: int | None = None,
        names: Iterable[str] = (),
        columns: list[ResultColumn] | None = None,
        passed: frozenset[Origin] = frozenset(),
    ) -> None:
        start = line if line is not None else statement.line
        end = max(start, target.line_end)
        excluded = None
        reason = "The statement names this write target."
        if target.is_local:
            excluded, reason = "local_intermediate", "The target is local to this code."
            if operation in {"select_into", "truncate"}:
                self.locals[target.name.casefold()] = {}
            self._fill(target.name, sources)
            if self.columns is not None:
                if operation == "select_into":
                    self.columns.start_table(target.name)
                elif operation == "truncate":
                    self.columns.empty_table(target.name)
                self.columns.fill_table(
                    target.name, columns, [item.target for item in sources], passed,
                )
        elif len(target.parts) == 1 and target.name.upper() in REMOTE_ROWSETS:
            excluded, reason = "unresolved", "The target lies on another server."
        elif target.is_system:
            excluded, reason = "unresolved", "The target is a system object."
        else:
            self.flow.usages.append(
                Usage(target.parts, "table", list(names), written=True)
            )
            if self.columns is not None and columns is not None:
                columns, sources = _with_sources(target.target, columns, sources)
            sources = tuple(item for item in sources if not _same(item.target, target.target))
        self.flow.writes.append(
            Write(
                operation, target.target, start, end, sources, excluded, reason,
                tuple(columns) if columns is not None else None,
            )
        )

    def _output(
        self,
        statement: Statement,
        start: int,
        sources: tuple[Source, ...],
        written: Reference,
        columns: list[ResultColumn] | None,
        *,
        using: int | None = None,
    ) -> None:
        """`OUTPUT ... INTO x` inserts the changed rows into a second table."""
        tokens = statement.tokens
        output = find_word(tokens, "OUTPUT", start=start)
        if output is None:
            return
        into = find_word(tokens, "INTO", start=output)
        stop = find_word(tokens, *_OUTPUT_ENDS, start=output)
        if into is None or (stop is not None and stop < into):
            return
        target = self._target(tokens, into + 1)
        if target is not None:
            names, _ = name_list(tokens, target[1])
            stored = None
            if self.columns is not None:
                stored = self.columns.output(
                    statement, output, into, target[0], names, written, columns, using,
                )
            self._write(
                "insert", statement, target[0], sources, line=tokens[into].line, names=names,
                columns=stored,
            )

    def _use(self, tokens: list[Token], direct: list[Reference]) -> None:
        columns = used_columns(tokens, direct)
        for item in direct:
            if not item.is_local and not item.is_system:
                self.flow.usages.append(
                    Usage(item.parts, item.kind, columns.get(item.position, []))
                )

    def _note(self, code: str, line: int, message: str) -> None:
        note = Note(code, line, message)
        if note not in self.flow.notes:
            self.flow.notes.append(note)


def _shift(item: Reference, boundary: int, shift: int) -> Reference:
    """Positions after the cut-out target move back to their place in the statement."""
    return replace(item, position=item.position + shift) if item.position >= boundary else item


def _skip_top(tokens: list[Token], index: int) -> int:
    if index < len(tokens) and tokens[index].key == "TOP":
        index += 1
        if index < len(tokens) and tokens[index].is_symbol("("):
            depth = 0
            while index < len(tokens):
                depth += {"(": 1, ")": -1}.get(tokens[index].text, 0)
                index += 1
                if depth == 0:
                    break
        else:
            index += 1
        if index < len(tokens) and tokens[index].key == "PERCENT":
            index += 1
    return index


def _assigned(tokens: list[Token], start: int) -> list[str]:
    """Variables a SELECT assigns: `@x = ...` in its select list."""
    names = []
    outside = depth_zero(tokens)
    for index in outside:
        if index <= start:
            continue
        if tokens[index].key == "FROM":
            break
        if (
            tokens[index].text.startswith("@")
            and index + 1 < len(tokens)
            and tokens[index + 1].text in ASSIGNMENTS
            and (tokens[index - 1].is_symbol(",") or index == start + 1
                 or tokens[index - 1].text in {")", "DISTINCT", "PERCENT"}
                 or tokens[index - 1].kind == "number")
        ):
            names.append(tokens[index].text)
    return names


def _output_names(tokens: list[Token], start: int, end: int) -> list[str]:
    """Column names of a select list, as far as the text states them."""
    names: list[str] = []
    outside = [index for index in depth_zero(tokens) if start <= index < end]
    item: list[Token] = []
    for index in [*outside, end]:
        if index == end or tokens[index].is_symbol(","):
            if item and item[-1].is_name and item[-1].key not in {"END", "NULL"}:
                names.append(item[-1].text)
            item = []
        else:
            item.append(tokens[index])
    return list(dict.fromkeys(names))


def _with_sources(
    target: str, columns: list[ResultColumn], sources: tuple[Source, ...],
) -> tuple[list[ResultColumn], tuple[Source, ...]]:
    """Make both levels agree: every origin of a column is a source of the write."""
    known = {item.target.casefold(): item for item in sources}
    result = []
    for column in columns:
        origins = set()
        for origin in column.origins:
            if origin == UNEXPLAINED:
                origins |= {
                    Origin(item.target, None) for item in sources if not _same(item.target, target)
                }
                continue
            if _same(origin.target, target):
                origins.add(replace(origin, target=target))
                continue
            if origin.target.casefold() not in known:
                if not origin.line_start:
                    continue
                # `OUTPUT inserted.Id INTO x` stores a value of the table just written.
                known[origin.target.casefold()] = Source(
                    origin.target, origin.line_start, origin.line_end,
                    reason="A value of this object is stored.",
                )
            origins.add(origin)
        result.append(replace(column, origins=frozenset(origins)))
    return result, tuple(known.values())


def _same(left: str, right: str) -> bool:
    """One table; a name without a schema means `dbo`, another database is another table."""
    first, second = (
        tuple(part.casefold() for part in value.split(".")) for value in (left, right)
    )
    return (first if len(first) > 1 else ("dbo", *first)) == (
        second if len(second) > 1 else ("dbo", *second)
    )
