"""Oparel's lineage analyzer for T-SQL, installed as `tsql` under `oparel.lineage_analyzers`."""

from __future__ import annotations

from collections.abc import Collection, Iterable

from oparel.lineage.analyzers import StaticLineageAnalysisResult
from oparel.lineage.core import reference_present
from oparel.lineage.coverage import write_markers
from oparel.lineage.source import SourceDefinition

from oparel_connector_sqlfiles.column_flow import Returned
from oparel_connector_sqlfiles.columns import Lookup, Origin, ResultColumn
from oparel_connector_sqlfiles.flow import DefinitionFlow, Note, Source, Write, analyze_body
from oparel_connector_sqlfiles.model import Column
from oparel_connector_sqlfiles.modules import read_header
from oparel_connector_sqlfiles.references import ScalarTest, read_name
from oparel_connector_sqlfiles.scanner import Token, scan

ADAPTER_VERSION = "oparel.sqlfiles-lineage.v0.2"
ENGINE_VERSION = "1"
_LANGUAGES = frozenset({"mssql", "sqlserver", "t-sql", "tsql"})


class TsqlLineageAnalyzer:
    """Reads writes, reads and calls from tokens. It never runs SQL and needs no parser package."""

    def __init__(
        self,
        is_scalar_function: ScalarTest | None = None,
        lookup: Lookup | None = None,
        returned: Returned | None = None,
    ) -> None:
        # An importer that knows the whole export answers these exactly. Without it,
        # `schema.name(...)` counts as a function call unless it looks like a method of an xml or
        # spatial value, and a column without a table name stays open between several tables.
        self._is_scalar_function = is_scalar_function
        self._lookup = lookup
        self._returned = returned

    @property
    def name(self) -> str:
        return "tsql"

    def analyze(
        self, definition: SourceDefinition, *, dialect: str | None = None,
    ) -> StaticLineageAnalysisResult:
        if (dialect or definition.language).strip().casefold() not in _LANGUAGES:
            return _result(failure="tsql_unsupported_dialect")
        tokens = scan(definition.content)
        synonym = _synonym(tokens)
        if synonym is not None:
            columns = self._lookup(tuple(synonym.target.split("."))) if self._lookup else None
            return _result(analysis=_synonym_workfile(synonym, columns))
        header = read_header(tokens)
        if header is not None and header.external:
            return _result(failure="tsql_external_code")
        flow = analyze_body(
            tokens, header, is_scalar_function=self._is_scalar_function, columns=True,
            lookup=self._lookup, returned=self._returned,
        )
        return _result(analysis=workfile(definition, flow))


def create_analyzer() -> TsqlLineageAnalyzer:
    return TsqlLineageAnalyzer()


def workfile(definition: SourceDefinition, flow: DefinitionFlow) -> dict[str, object]:
    """The flow in Oparel's proposal format, with every claim checked against its own lines."""
    lines = definition.content.splitlines()
    notes = list(flow.notes)

    def shown(target: str, start: int, end: int) -> bool:
        return reference_present(target, "\n".join(lines[start - 1:end]))

    writes: dict[tuple[str, str, int], dict[str, object]] = {}
    excluded: dict[tuple[str, str, int], dict[str, object]] = {}
    used: set[str] = set()
    for write in flow.writes:
        if not shown(write.target, write.line_start, write.line_end):
            notes.append(_not_shown(write.target, write.line_start))
            continue
        key = write.operation, write.target.casefold(), write.line_start
        if write.excluded is not None:
            excluded.setdefault(key, _excluded(write))
            continue
        sources = []
        for source in write.sources:
            if shown(source.target, source.line_start, source.line_end):
                sources.append(_source(source))
                used.add(source.target.casefold())
            else:
                notes.append(_not_shown(source.target, source.line_start))
        writes.setdefault(
            key,
            {
                **_columns(write.columns, {write.target, *(item["target"] for item in sources)}),
                "line_end": write.line_end,
                "line_start": write.line_start,
                "operation": write.operation,
                "reason": write.reason,
                "sources": sources,
                "target": write.target,
                "warnings": [],
            },
        )
    _cover_markers(definition, lines, writes, excluded, notes)
    observations = [
        {
            "line_end": source.line_end,
            "line_start": source.line_start,
            "operation": operation,
            "reason": source.reason,
            "target": source.target,
        }
        for operation, items in (
            ("read", [item for key, item in flow.reads.items() if key not in used]),
            ("call", list(flow.calls.values())),
        )
        for source in items
        if shown(source.target, source.line_start, source.line_end)
    ]
    return {
        **_columns(flow.returned),
        "excluded_writes": list(excluded.values()),
        "observations": observations,
        "summary": _summary(len(writes), len(flow.reads), len(flow.calls), len(notes)),
        "warnings": list(dict.fromkeys(f"Line {item.line}: {item.message}" for item in notes)),
        "writes": list(writes.values()),
    }


def _columns(
    columns: Iterable[ResultColumn] | None, sources: Collection[object] | None = None,
) -> dict[str, object]:
    """The column flows of a write or of returned rows; no key when they are not known."""
    if columns is None:
        return {}
    shown = {str(item).casefold() for item in sources} if sources is not None else None
    result = []
    for column in columns:
        origins = {
            (origin.target.casefold(), (origin.column or "").casefold()): origin
            for origin in sorted(
                column.origins, key=lambda item: (item.target, item.column or ""),
            )
        }
        if shown is not None and any(target not in shown for target, _column in origins):
            return {}  # a source could not be matched to its line, so the columns prove nothing
        result.append(
            {
                "column": column.name,
                "line_end": max(column.line_end, column.line_start, 1),
                "line_start": max(column.line_start, 1),
                "sources": [
                    {"column": origin.column, "target": origin.target}
                    for _key, origin in sorted(origins.items())
                ],
                "transform": "copy" if column.copied and len(origins) == 1 else "expression",
            }
        )
    return {"columns": result}


def _cover_markers(
    definition: SourceDefinition,
    lines: list[str],
    writes: dict[tuple[str, str, int], dict[str, object]],
    excluded: dict[tuple[str, str, int], dict[str, object]],
    notes: list[Note],
) -> None:
    """Every possible write Oparel finds must be explained; say so when this analysis cannot."""
    explained = {(operation, line) for operation, _target, line in (*writes, *excluded)}
    for marker in write_markers(definition.content, language=definition.language):
        if (marker.operation, marker.line) in explained:
            continue
        word = next(
            (item.text for item in scan(lines[marker.line - 1]) if item.is_name), marker.operation,
        )
        excluded[(marker.operation, word.casefold(), marker.line)] = {
            "disposition": "unresolved",
            "line_end": marker.line,
            "line_start": marker.line,
            "operation": marker.operation,
            "reason": "This line looks like a write whose target the analysis could not read.",
            "target": word,
        }
        notes.append(Note("unread_write", marker.line, "A possible write could not be read."))


def _excluded(write: Write) -> dict[str, object]:
    return {
        "disposition": write.excluded,
        "line_end": write.line_end,
        "line_start": write.line_start,
        "operation": write.operation,
        "reason": write.reason,
        "target": write.target,
    }


def _source(source: Source) -> dict[str, object]:
    return {
        "line_end": source.line_end,
        "line_start": source.line_start,
        "reason": source.reason,
        "role": "unknown",
        "target": source.target,
        "via": list(dict.fromkeys(source.via)),
    }


def _not_shown(target: str, line: int) -> Note:
    return Note(
        "unproven_name", line, f"{target} could not be matched to its line and is left out.",
    )


def _summary(writes: int, reads: int, calls: int, notes: int) -> str:
    parts = [
        f"{count} {noun if count == 1 else plural}"
        for count, noun, plural in (
            (writes, "write", "writes"),
            (reads, "table read", "tables read"),
            (calls, "procedure call", "procedure calls"),
            (notes, "open point", "open points"),
        )
        if count
    ]
    return f"Static T-SQL analysis: {', '.join(parts) or 'no table access found'}."


def _synonym(tokens: list[Token]) -> Source | None:
    if len(tokens) < 5 or tokens[0].key != "CREATE" or tokens[1].key != "SYNONYM":
        return None
    _, after = read_name(tokens, 2)
    if after >= len(tokens) or tokens[after].key != "FOR":
        return None
    target, end = read_name(tokens, after + 1)
    return Source(
        ".".join(target), tokens[after + 1].line, tokens[end - 1].line,
        reason="The synonym stands for this object.",
    )


def _synonym_workfile(source: Source, columns: list[Column] | None) -> dict[str, object]:
    return {
        **_columns(
            None if columns is None else [
                ResultColumn(
                    item.name, origins=frozenset({Origin(source.target, item.name)}), copied=True,
                    line_start=source.line_start, line_end=source.line_end,
                )
                for item in columns
            ]
        ),
        "excluded_writes": [],
        "observations": [
            {
                "line_end": source.line_end,
                "line_start": source.line_start,
                "operation": "read",
                "reason": source.reason,
                "target": source.target,
            }
        ],
        "summary": f"Synonym for {source.target}.",
        "warnings": [],
        "writes": [],
    }


def _result(
    *, analysis: dict[str, object] | None = None, failure: str | None = None,
) -> StaticLineageAnalysisResult:
    return StaticLineageAnalysisResult(
        status="unsupported" if analysis is None else "complete",
        dialect="tsql",
        engine_version=ENGINE_VERSION,
        adapter_version=ADAPTER_VERSION,
        analysis=analysis,
        failure_code=failure,
    )
