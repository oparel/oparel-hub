"""Import a whole export: one graph and one lineage document per database."""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

from oparel.lineage.analysis_application import run_static_lineage_use_case
from oparel.lineage.contracts import LineageDocument
from oparel.sdk import Oparel

from oparel_connector_sqlfiles.activity import Activity, read_activity
from oparel_connector_sqlfiles.catalog import (
    CONNECTOR,
    DatabaseCatalog,
    NameMap,
    ParsedModule,
    build_catalogs,
    scalar_function_test,
)
from oparel_connector_sqlfiles.connector import ExportLocation
from oparel_connector_sqlfiles.export import ExportError, read_export
from oparel_connector_sqlfiles.facts import RecordingAnalyzer, load_facts, save_facts
from oparel_connector_sqlfiles.lineage import lineage_input
from oparel_connector_sqlfiles.model import DatabaseExport, Problem, key
from oparel_connector_sqlfiles.modules import PROCEDURE

_FOLDER = "sqlfiles"
_NAME = re.compile(r"[^A-Za-z0-9_.-]+")
# Discovery runs in a subprocess and reads every file; large exports need more than the default.
_TIMEOUT_SECONDS = 1800


@dataclass(slots=True)
class DatabaseReport:
    """What one database gave, and what is missing or could not be followed."""

    database: str
    files: int
    tables: int
    views: int
    table_functions: int
    procedures: int
    scalar_functions: int
    triggers: int
    synonyms: int
    foreign_keys: int
    not_exported: tuple[str, ...]
    code_not_exported: tuple[str, ...]
    elsewhere: tuple[str, ...]
    writes: int
    problems: tuple[Problem, ...]
    # With a list of active procedures: how many run, and the names the lineage leaves out.
    active: int | None = None
    inactive: tuple[str, ...] = ()
    graph: str | None = None
    graph_status: str | None = None
    lineage: str | None = None
    analyzed: int = 0
    unresolved: tuple[str, ...] = ()
    # Columns that code fills or returns, and those known only as far as the whole table.
    columns: int = 0
    columns_open: tuple[str, ...] = ()
    report_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_procedures": self.active,
            "analyzed": self.analyzed,
            "code_not_exported": list(self.code_not_exported),
            "columns": self.columns,
            "columns_open": list(self.columns_open),
            "database": self.database,
            "elsewhere": list(self.elsewhere),
            "files": self.files,
            "foreign_keys": self.foreign_keys,
            "graph": self.graph,
            "graph_status": self.graph_status,
            "inactive_procedures": list(self.inactive),
            "lineage": self.lineage,
            "not_exported": list(self.not_exported),
            "problems": [item.to_dict() for item in self.problems],
            "procedures": self.procedures,
            "report_path": self.report_path,
            "scalar_functions": self.scalar_functions,
            "synonyms": self.synonyms,
            "table_functions": self.table_functions,
            "tables": self.tables,
            "triggers": self.triggers,
            "unresolved": list(self.unresolved),
            "views": self.views,
            "writes": self.writes,
        }


@dataclass(slots=True)
class _Read:
    database: DatabaseExport
    catalog: DatabaseCatalog
    code: list[ParsedModule]  # what the lineage covers
    report: DatabaseReport


@dataclass(slots=True)
class ExportReport:
    databases: list[DatabaseReport] = field(default_factory=list)
    activity: Activity | None = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "databases": [item.to_dict() for item in self.databases], "status": "ok",
        }
        if self.activity is not None:
            result["activity"] = {
                "called": self.activity.called,
                "computed_names": list(self.activity.computed),
                "listed": self.activity.listed,
                "not_found": list(self.activity.not_found),
                "several_matches": list(self.activity.several),
            }
        return result


def scan_export(location: ExportLocation, *, active: Sequence[Path] = ()) -> ExportReport:
    """Say what the files contain without writing any Oparel state."""
    databases, _names, activity = _read(location, active)
    return ExportReport([item.report for item in databases], activity)


def import_export(
    location: ExportLocation,
    *,
    state: Path,
    prefix: str = "",
    replace: bool = False,
    active: Sequence[Path] = (),
    schema: bool = True,
    lineage: bool = True,
    progress: Callable[[str], None] | None = None,
) -> ExportReport:
    """First the schema of every database, then the lineage of its code.

    `active` names files that say which procedures run; the lineage then leaves out the others.
    """
    oparel = Oparel(state)
    folder = state.expanduser().resolve() / _FOLDER
    databases, names_by_database, activity = _read(location, active)
    names = [graph_name(f"{prefix}{item.database.name}") for item in databases]
    for name in names:
        # Before anything is written, for all databases of the export.
        _check_owner(oparel, folder, location, name, replace=replace)
        if not schema and name not in oparel.graph.list():
            raise ExportError(
                f"Graph {name} does not exist yet. Run `oparel-sqlfiles schema` first."
            )
    folder.mkdir(parents=True, exist_ok=True)
    for item, name in zip(databases, names, strict=True):
        item.report.graph = name
        if schema:
            _report(progress, f"{item.database.name}: graph {name}")
            item.report.graph_status = _graph(oparel, folder, location, item, name)
    for item, name in zip(databases, names, strict=True):
        if lineage:
            _report(progress, f"{item.database.name}: lineage {name}")
            _lineage(oparel, folder, item, names_by_database, name, progress)
        report_path = folder / f"{name}.report.json"
        item.report.report_path = str(report_path)
        _write_json(report_path, item.report.to_dict())
    return ExportReport([item.report for item in databases], activity)


def graph_name(value: str) -> str:
    return _NAME.sub("-", value).strip("-.") or "export"


def _read(
    location: ExportLocation, active: Sequence[Path],
) -> tuple[list[_Read], NameMap, Activity | None]:
    databases = read_export(
        location.root, database=location.database, layout=location.layout,
    )
    exports = [
        databases[name] for name in sorted(databases, key=str.casefold) if databases[name].files
    ]
    names = NameMap(exports)
    catalogs = build_catalogs(exports, stubs=location.stubs)
    activity = read_activity(active, catalogs, names) if active else None
    result = []
    for item in exports:
        catalog = catalogs[item.name]
        code = [
            parsed for parsed in catalog.parsed
            if activity is None or parsed.module.kind != PROCEDURE
            or key(parsed.module.schema, parsed.module.name) in activity.procedures[item.name]
        ]
        report = _database_report(item, catalog, code)
        if activity is not None:
            report.active = len(activity.procedures[item.name])
            kept = {id(parsed) for parsed in code}
            report.inactive = tuple(
                parsed.module.label for parsed in catalog.parsed if id(parsed) not in kept
            )
        result.append(_Read(item, catalog, code, report))
    return result, names, activity


def _database_report(
    database: DatabaseExport, catalog: DatabaseCatalog, code: list[ParsedModule],
) -> DatabaseReport:
    problems = list(catalog.problems)
    for item in code:
        problems.extend(
            Problem(
                note.code, item.module.label, note.message, item.module.file,
                # Evidence counts from the start of the code; the reader wants the file's line.
                note.line if "#" not in item.module.source_reference
                else item.module.line + note.line - 1,
            )
            for note in item.flow.notes
        )
    kinds = [item.module.kind for item in catalog.parsed]
    return DatabaseReport(
        database=database.name,
        files=len(database.files),
        tables=sum(1 for item in database.tables.values() if item.line and item.columns),
        views=kinds.count("view"),
        table_functions=kinds.count("table function"),
        procedures=kinds.count("procedure"),
        scalar_functions=kinds.count("scalar function"),
        triggers=kinds.count("trigger"),
        synonyms=len(database.synonyms),
        foreign_keys=len(catalog.result.relationships),
        not_exported=catalog.not_exported,
        code_not_exported=catalog.code_not_exported,
        elsewhere=catalog.elsewhere,
        writes=sum(
            1 for item in code for write in item.flow.writes if write.excluded is None
        ),
        problems=tuple(problems),
    )


def _check_owner(
    oparel: Oparel, folder: Path, location: ExportLocation, name: str, *, replace: bool,
) -> None:
    """Refresh only what came from this folder; a live source of the same name stays."""
    config = folder / f"{name}.toml"
    if not config.is_file():
        taken = [
            kind for kind, names in (
                ("source", oparel.source.list()), ("graph", oparel.graph.list()),
                ("lineage", oparel.lineage.list()),
            ) if name in names
        ]
        if taken:
            raise ExportError(
                f"A {taken[0]} named {name} exists and did not come from SQL files. "
                "Use --prefix or another --state."
            )
        return
    url = tomllib.loads(config.read_text(encoding="utf-8"))[CONNECTOR]["url"]
    earlier = urlsplit(url).path
    if earlier != urlsplit(location.url).path and not replace:
        raise ExportError(
            f"Graph {name} was imported from {url2pathname(earlier)}. Objects missing in the new "
            "folder would disappear. Use --replace, or keep both with --prefix."
        )


def _graph(
    oparel: Oparel, folder: Path, location: ExportLocation, item: _Read, name: str,
) -> str:
    """Save what was read. The source profile lets `oparel source refresh` do the same later."""
    database = item.database.name
    config = folder / f"{name}.toml"
    url = ExportLocation(
        location.root, location.layout, location.stubs, location.database,
    ).url
    config.write_text(
        f"[{CONNECTOR}]\nurl = {json.dumps(url)}\ndefault_database = {json.dumps(database)}\n"
        f"timeout_seconds = {_TIMEOUT_SECONDS}\n",
        encoding="utf-8",
    )
    oparel.source.configure(
        name, connector=CONNECTOR, config_reference=f"state:{_FOLDER}/{config.name}",
        database=database, graphs=(name,), replace=True,
    )
    if name in oparel.graph.list():
        return oparel.graph.refresh(name, catalog=item.catalog.result).status
    oparel.graph.import_catalog(name, item.catalog.result)
    return "created"


def _lineage(
    oparel: Oparel,
    folder: Path,
    item: _Read,
    names: NameMap,
    name: str,
    progress: Callable[[str], None] | None,
) -> None:
    source = folder / f"{name}.lineage.json"
    payload = lineage_input(item.database, item.code, reference=str(source))
    if payload is None:
        return
    _write_json(source, payload)
    oparel.lineage.build(name, source=source)
    analyzer = RecordingAnalyzer(
        scalar_function_test(names, item.database),
        item.catalog.columns.lookup(item.database),
        item.catalog.columns.returned(item.database),
    )
    facts_path = folder / f"{name}.facts.json"
    facts = load_facts(facts_path)
    definitions = [definition["external_id"] for definition in payload["definitions"]]
    # Without the file, an interrupted run is repeated completely.
    facts_path.unlink(missing_ok=True)
    run = run_static_lineage_use_case(
        name,
        source_path=source,
        analyzer=analyzer,
        repeat=analyzer.outdated(definitions, facts),
        progress=progress,
        runtime=oparel.runtime,
    )
    save_facts(
        facts_path, {key: facts[key] for key in definitions if key in facts} | analyzer.facts,
    )
    item.report.lineage = name
    item.report.analyzed = run.applied
    item.report.unresolved = run.unresolved_definitions
    item.report.columns, item.report.columns_open = _column_coverage(oparel.lineage.load(name))


def _column_coverage(document: LineageDocument) -> tuple[int, tuple[str, ...]]:
    names = {item.id: item.name for item in document.definitions}
    flows = [
        (unit.definition_id, f"{unit.target}.{flow.column}", flow)
        for unit in document.write_units for flow in unit.columns or ()
    ] + [
        (item.definition_id, flow.column, flow)
        for item in document.analyses for flow in item.columns or ()
    ]
    found: dict[str, bool] = {}
    for definition, column, flow in flows:
        label = f"{names[definition]}: {column}"
        found[label] = found.get(label, False) or any(
            source.column is None for source in flow.sources
        )
    # `*` stands for columns that the code does not tell, as in `INSERT unlisted SELECT ...`.
    unknown = {
        f"{names[unit.definition_id]}: {unit.target}.*" for unit in document.write_units
        if unit.columns is None and unit.operation not in {"delete", "truncate"}
    } | {f"{names[item.definition_id]}: *" for item in document.analyses if item.columns is None}
    return len(found), tuple(sorted(
        unknown | {label for label, is_open in found.items() if is_open}
    ))


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _report(progress: Callable[[str], None] | None, message: str) -> None:
    if progress is not None:
        progress(message)
