"""Which procedures really run, read from a list or from the files of a scheduler.

The names of all procedures are known from the export. So any text that names them can say which
ones are in use: a plain list, JSON from a scheduler's API, or a folder of Airflow DAGs.
"""

from __future__ import annotations

import ast
import html
import json
import re
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from oparel_connector_sqlfiles.catalog import DatabaseCatalog, NameMap
from oparel_connector_sqlfiles.export import DEFAULT_SCHEMA, ExportError, read_text
from oparel_connector_sqlfiles.model import DatabaseExport, key
from oparel_connector_sqlfiles.modules import PROCEDURE, TRIGGER
from oparel_connector_sqlfiles.references import is_system_procedure

_SUFFIXES = frozenset({
    ".cfg", ".csv", ".dtsx", ".json", ".py", ".sql", ".txt", ".xml", ".yaml", ".yml",
})
_MARKUP = frozenset({".dtsx", ".xml"})
_PART = r"(?:\[(?:[^\]]|\]\])+\]|\"[^\"]+\"|[^\W\d][\w@$#]*)"
_NAME = re.compile(rf"{_PART}(?:\s*\.\s*{_PART}|\s*\.(?=\s*\.)){{0,4}}")
_CALL = re.compile(rf"\bEXEC(?:UTE)?\s+(?:@\w+\s*=\s*)?({_NAME.pattern})", re.IGNORECASE)
# `EXEC etl.{table}` or `EXEC {{ params.name }}`: the name exists only when the job runs.
_COMPUTED = re.compile(
    rf"\bEXEC(?:UTE)?\s+(?:@\w+\s*=\s*)?(?:{_PART}\s*\.\s*)*[\w\[\"]*(?:\{{|%s|%\(|\$\{{)",
    re.IGNORECASE,
)
_SQL_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
_OFF_WHEN_FALSE = frozenset({"active", "enabled", "is_active", "is_enabled"})
_OFF_WHEN_TRUE = frozenset({"disabled", "is_disabled", "is_paused", "paused"})
_NAME_KEYS = ("procedure", "procedure_name", "name", "object")
_LIST_KEYS = frozenset({"active", "procedures", "stored_procedures"})


@dataclass(slots=True)
class Activity:
    """The active procedures of an export and what the list left open."""

    # Database name -> keys of the procedures that run.
    procedures: dict[str, set[tuple[str, str]]]
    listed: int = 0
    # Not listed, but executed by a listed procedure or by a trigger.
    called: int = 0
    not_found: tuple[str, ...] = ()
    several: tuple[str, ...] = ()
    computed: tuple[str, ...] = ()


@dataclass(slots=True)
class _Found:
    # Written as the source writes them; a missing name in `stated` is worth reporting.
    stated: dict[tuple[str, ...], None] = field(default_factory=dict)
    mentioned: dict[tuple[str, ...], None] = field(default_factory=dict)
    computed: list[str] = field(default_factory=list)


def read_activity(
    paths: Iterable[Path], catalogs: dict[str, DatabaseCatalog], names: NameMap,
) -> Activity:
    found = _Found()
    for path in paths:
        for file in _files(path):
            _read_file(file, found)
    procedures = _Procedures(names)
    active: dict[str, set[tuple[str, str]]] = {name: set() for name in catalogs}
    missing: list[str] = []
    several: list[str] = []
    for parts in (*found.stated, *found.mentioned):
        matches = procedures.find(parts)
        for database, procedure in matches:
            active[database].add(procedure)
        label = ".".join(parts)
        if len(matches) > 1:
            several.append(label)
        elif not matches and parts in found.stated and not is_system_procedure(parts):
            missing.append(label)
    listed = sum(len(items) for items in active.values())
    if not listed:
        shown = ", ".join(str(path) for path in paths)
        raise ExportError(f"No procedure of the export is named in: {shown}")
    _follow_calls(active, catalogs, names)
    return Activity(
        active, listed, sum(len(items) for items in active.values()) - listed,
        tuple(sorted(set(missing), key=str.casefold)),
        tuple(sorted(set(several), key=str.casefold)),
        tuple(dict.fromkeys(found.computed)),
    )


class _Procedures:
    def __init__(self, names: NameMap) -> None:
        self.names = names
        self.schemas: dict[tuple[str, str], list[str]] = {}
        for database in names.databases.values():
            for (schema, name), module in database.modules.items():
                if module.kind == PROCEDURE:
                    self.schemas.setdefault((database.name, name), []).append(schema)

    def find(self, parts: tuple[str, ...]) -> list[tuple[str, tuple[str, str]]]:
        """All procedures a name can mean; a list without databases may fit several."""
        if len(parts) > 3:
            return []
        homes: list[DatabaseExport] = list(self.names.databases.values())
        if len(parts) == 3:
            homes = [item for item in homes if item.name.casefold() == parts[0].casefold()]
        result = []
        for home in homes:
            schemas = [parts[-2] if len(parts) > 1 else DEFAULT_SCHEMA]
            if len(parts) == 1 and self._at(home, (DEFAULT_SCHEMA, parts[0])) is None:
                schemas = self.schemas.get((home.name, parts[0].casefold()), [])
            for schema in schemas:
                match = self._at(home, (schema, parts[-1]))
                if match is not None:
                    result.append(match)
        return list(dict.fromkeys(result))

    def _at(
        self, home: DatabaseExport, parts: tuple[str, str],
    ) -> tuple[str, tuple[str, str]] | None:
        database, schema, name = self.names.resolve(home, parts)
        module = database.modules.get(key(schema, name)) if database is not None else None
        if database is None or module is None or module.kind != PROCEDURE:
            return None
        return database.name, key(schema, name)


def _follow_calls(
    active: dict[str, set[tuple[str, str]]],
    catalogs: dict[str, DatabaseCatalog],
    names: NameMap,
) -> None:
    """A procedure that an active one executes is active too, also in another database."""
    parsed = {
        (database, key(item.module.schema, item.module.name)): item
        for database, catalog in catalogs.items() for item in catalog.parsed
    }
    queue = deque((database, item) for database, items in active.items() for item in items)
    # Nothing starts a trigger but its table, so what it executes can always run.
    queue.extend(place for place, item in parsed.items() if item.module.kind == TRIGGER)
    seen = set(queue)
    while queue:
        home, procedure = queue.popleft()
        for usage in parsed[home, procedure].flow.usages:
            if usage.kind != "call":
                continue
            database, schema, name = names.resolve(names.databases[home.casefold()], usage.parts)
            target = (database.name if database is not None else "", key(schema, name))
            if target in seen or target not in parsed or (
                parsed[target].module.kind != PROCEDURE
            ):
                continue
            seen.add(target)
            active[target[0]].add(target[1])
            queue.append(target)


# ---------- files ----------


def _files(path: Path) -> list[Path]:
    path = path.expanduser()
    if path.is_file():
        return [path]
    if not path.is_dir():
        raise ExportError(f"The list of active procedures does not exist: {path}")
    return sorted(
        item for item in path.rglob("*")
        if item.suffix.casefold() in _SUFFIXES and item.is_file()
        and not any(part.startswith((".", "__")) for part in item.relative_to(path).parts)
    )


def _read_file(path: Path, found: _Found) -> None:
    try:
        text = read_text(path)
    except OSError as exc:
        raise ExportError(f"The file could not be read: {path}") from exc
    suffix = path.suffix.casefold()
    if suffix == ".json":
        try:
            _read_json(json.loads(text), path, found, stated=True)
        except json.JSONDecodeError as exc:
            raise ExportError(f"The file is not valid JSON: {path}, line {exc.lineno}") from exc
    elif suffix in {".txt", ".csv"}:
        for line in text.splitlines():
            if not line.lstrip().startswith(("#", "--")):
                _read_entry(line.strip().strip(",;"), path, found, stated=True)
    elif suffix == ".py":
        for value in _python_strings(text):
            _read_entry(value, path, found, stated=False)
    else:
        _read_code(html.unescape(text) if suffix in _MARKUP else text, path, found)


def _read_json(value: Any, path: Path, found: _Found, *, stated: bool) -> None:
    """Our own simple forms, or any other JSON whose texts name procedures."""
    if isinstance(value, str):
        _read_entry(value, path, found, stated=stated)
    elif isinstance(value, list):
        for item in value:
            _read_json(item, path, found, stated=stated)
    elif isinstance(value, dict):
        lowered = {name.casefold(): item for name, item in value.items()}
        if any(lowered.get(name) is False for name in _OFF_WHEN_FALSE) or any(
            lowered.get(name) is True for name in _OFF_WHEN_TRUE
        ):
            return
        parts = _json_name(lowered)
        if parts:
            found.stated[parts] = None
            return
        for name, item in lowered.items():
            _read_json(item, path, found, stated=name in _LIST_KEYS)


def _json_name(value: dict[str, Any]) -> tuple[str, ...]:
    """`{"database": "DWH", "schema": "etl", "name": "Load"}`; the schema marks it as ours."""
    schema, database = value.get("schema"), value.get("database")
    name = next((value[item] for item in _NAME_KEYS if isinstance(value.get(item), str)), None)
    if name is None or not (isinstance(schema, str) or "procedure" in value):
        return ()
    parts = _parts(name)
    if len(parts) == 1 and isinstance(schema, str):
        parts = (schema, *parts)
    if len(parts) == 2 and isinstance(database, str):
        parts = (database, *parts)
    return parts


def _read_entry(value: str, path: Path, found: _Found, *, stated: bool) -> None:
    """One text: either exactly a name, or code that may name procedures."""
    value = value.strip()
    if _NAME.fullmatch(value):
        (found.stated if stated else found.mentioned)[_parts(value)] = None
    elif value:
        _read_code(value, path, found)


def _read_code(text: str, path: Path, found: _Found) -> None:
    text = _SQL_COMMENT.sub(" ", text)
    for match in _COMPUTED.finditer(text):
        found.computed.append(f"{path.name}: {' '.join(match[0].split())}")
    for match in _CALL.finditer(text):
        if not text.startswith(("{", "%", "$"), match.end()):
            found.stated[_parts(match[1])] = None
    for match in _NAME.finditer(text):
        parts = _parts(match[0])
        if len(parts) > 1:  # a single word outside EXEC proves nothing
            found.mentioned[parts] = None


def _python_strings(text: str) -> Iterator[str]:
    """String literals of a DAG; comments and docstrings start nothing."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        yield text
        return
    skipped: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            skipped.add(id(node.value))
        elif isinstance(node, ast.JoinedStr):
            skipped.update(id(item) for item in node.values)
            yield "".join(
                str(item.value) if isinstance(item, ast.Constant) else "{}"
                for item in node.values
            )
        elif (
            isinstance(node, ast.Constant) and isinstance(node.value, str)
            and id(node) not in skipped
        ):
            yield node.value


def _parts(text: str) -> tuple[str, ...]:
    parts = []
    for item in re.findall(rf"{_PART}|\.(?=\s*\.)", text):
        if item == ".":
            parts.append(DEFAULT_SCHEMA)
        elif item[0] == "[":
            parts.append(item[1:-1].replace("]]", "]"))
        else:
            parts.append(item.strip('"'))
    return tuple(parts)

