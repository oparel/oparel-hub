"""Read a folder of `.sql` files into databases, tables and stored code.

The files decide what they are by their content, not by name or folder: SQL Server Management
Studio scripts, SSDT projects and loose fragments all work, and any part may be missing.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from oparel_connector_sqlfiles import modules
from oparel_connector_sqlfiles.model import (
    DatabaseExport,
    Module,
    Problem,
    Synonym,
    Table,
    key,
)
from oparel_connector_sqlfiles.references import read_name
from oparel_connector_sqlfiles.scanner import (
    STRING,
    Token,
    matching_parentheses,
    normalize_source,
    scan,
    string_value,
)
from oparel_connector_sqlfiles.statements import Statement, find_word, split_statements
from oparel_connector_sqlfiles.tables import read_description, read_items

MAX_FILE_BYTES = 64 * 1024 * 1024
DEFAULT_SCHEMA = "dbo"
# Scripting tools stamp the export time here; it must not make unchanged code look changed.
_EXPORT_STAMP = re.compile(r"/\*{3,}[ \t]*Object:[^\n]*?\*{3,}/")
# Exports often contain large data scripts. Without one of these words a file defines nothing.
_DEFINES = re.compile(r"\b(?:CREATE|ALTER|SP_ADDEXTENDEDPROPERTY|SP_EXECUTESQL)\b", re.IGNORECASE)
# SQLCMD mode and SSDT projects: `:setvar Name "value"` and `$(Name)`.
_SET_VARIABLE = re.compile(r"^[ \t]*:setvar[ \t]+(\w+)[ \t]+(?:\"([^\"\n]*)\"|(\S+))", re.M | re.I)
_VARIABLE = re.compile(r"\$\((\w+)\)")
_USE_VARIABLE = re.compile(r"^([ \t]*)USE[ \t]+(?:\[\$\(\w+\)\]|\$\(\w+\))", re.M | re.I)


class ExportError(ValueError):
    """The export folder cannot be read as asked."""


@dataclass(slots=True)
class _File:
    path: str
    text: str
    tokens: list[Token]


def read_export(
    root: Path, *, database: str | None = None, layout: str = "auto",
) -> dict[str, DatabaseExport]:
    """Databases by name.

    `USE [name]` in a file wins. Without it, `database` names the database, and with
    `layout="folders"` the first folder below the root does.
    """
    if layout not in {"auto", "folders"}:
        raise ExportError("The layout is either auto or folders.")
    if not root.is_dir():
        raise ExportError(f"The export folder does not exist: {root.name}")
    result: dict[str, DatabaseExport] = {}
    names: dict[str, str] = {}

    def select(name: str) -> DatabaseExport:
        canonical = names.setdefault(name.casefold(), name)
        return result.setdefault(canonical, DatabaseExport(canonical))

    for path in _sql_files(root):
        relative = path.relative_to(root).as_posix()
        fallback = database or root.resolve().name
        if layout == "folders" and "/" in relative:
            fallback = relative.split("/", 1)[0]
        try:
            text = read_text(path)
        except OSError:
            select(fallback).problems.append(
                Problem("unreadable_file", relative, "The file could not be read.", relative)
            )
            continue
        if _DEFINES.search(text) is None:
            continue
        text = _resolve_variables(text)
        _read_file(_File(relative, text, scan(text)), fallback, select)
    for item in result.values():
        _attach_names(item)
    return result


def read_text(path: Path) -> str:
    """Decode what Windows tools write: UTF-16 or UTF-8 with a mark, else UTF-8, else 1252."""
    if path.stat().st_size > MAX_FILE_BYTES:
        raise OSError("file too large")
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", errors="replace")
    elif raw.count(b"\0", 0, 4096) > min(len(raw), 4096) // 4:
        text = raw.decode("utf-16-le", errors="replace")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", errors="replace")
    return normalize_source(text)


def _resolve_variables(text: str) -> str:
    """Put in the value a script sets; otherwise the variable's name stands for the database.

    `[$(Sales)].dbo.Orders` is how SSDT writes a table of another database. A `USE` of a
    variable nobody sets names no database, so the fallback applies.
    """
    if "$(" not in text:
        return text
    values = {
        match[1].casefold(): match[2] if match[2] is not None else match[3]
        for match in _SET_VARIABLE.finditer(text)
    }

    def value(match: re.Match[str]) -> str:
        return values.get(match[1].casefold(), match[1])

    def use(match: re.Match[str]) -> str:
        name = _VARIABLE.search(match[0])
        assert name is not None
        return match[0] if name[1].casefold() in values else match[1]

    return _VARIABLE.sub(value, _USE_VARIABLE.sub(use, text))


def _sql_files(root: Path) -> Iterator[Path]:
    for path in sorted(root.rglob("*")):
        hidden = any(part.startswith(".") for part in path.relative_to(root).parts)
        if path.suffix.casefold() == ".sql" and path.is_file() and not hidden:
            yield path


def _read_file(file: _File, fallback: str, select) -> None:
    database = fallback
    found = 0
    spans: list[tuple[str, int, int, int]] = []  # database, first token, end token, text start
    for start, end in _batches(file.tokens):
        starts = [
            index for index in range(start, end) if modules.module_start(file.tokens, index)
        ]
        plain_end = starts[0] if starts else end
        for statement in split_statements(file.tokens[start:plain_end]):
            if statement.kind == "USE" and len(statement.tokens) > 1:
                database = statement.tokens[1].text
                continue
            found += _read_statement(file, statement, select(database))
        for position, index in enumerate(starts):
            stop = starts[position + 1] if position + 1 < len(starts) else end
            spans.append((database, index, stop, file.tokens[index - 1].end if index else 0))
    for database, index, stop, text_start in spans:
        _add_module(
            select(database), file, file.tokens[index:stop],
            text=file.text[text_start:file.tokens[stop - 1].end],
            first_line=file.text.count("\n", 0, text_start) + 1,
            alone=len(spans) == 1,
        )
    if found or spans:
        select(database).files.add(file.path)


def _batches(tokens: list[Token]) -> Iterator[tuple[int, int]]:
    start = 0
    for index, token in enumerate(tokens):
        if token.key != "GO" or not token.first:
            continue
        following = tokens[index + 1] if index + 1 < len(tokens) else None
        if following is None or following.first or following.kind == "number":
            if index > start:
                yield start, index
            start = index + 1
            if following is not None and not following.first:
                start += 1
    if start < len(tokens):
        yield start, len(tokens)


def _read_statement(file: _File, statement: Statement, database: DatabaseExport) -> int:
    tokens = statement.tokens
    second = tokens[1].key if len(tokens) > 1 else ""
    if statement.kind == "CREATE":
        table = find_word(tokens[:4], "TABLE")
        if table is not None:
            return _create_table(file, tokens, table, database)
        if second == "SYNONYM":
            return _create_synonym(file, tokens, database)
    elif statement.kind == "ALTER" and second == "TABLE":
        parts, after = read_name(tokens, 2)
        add = find_word(tokens, "ADD", start=after)
        table_key = _object_key(parts)
        if add is None or table_key is None:
            return 0
        known = database.tables.get(table_key)
        if known is None:
            # The constraint script came without, or before, its table.
            known = Table(parts[-2] if len(parts) > 1 else DEFAULT_SCHEMA, parts[-1], file.path, 0)
            database.tables[table_key] = known
        read_items(known, tokens[add + 1:])
        return 1
    elif statement.kind in {"EXEC", "EXECUTE"}:
        parts, after = read_name(tokens, 1)
        name = parts[-1].casefold() if parts else ""
        if name == "sp_addextendedproperty":
            described = read_description(tokens[after:])
            if described is not None:
                subject, value = described
                if value[0] >= database.descriptions.get(subject, (0, ""))[0]:
                    database.descriptions[subject] = value
                return 1
        elif name == "sp_executesql":
            return _scripted_module(file, tokens[after:], database)
    return 0


def _create_table(
    file: _File, tokens: list[Token], keyword: int, database: DatabaseExport,
) -> int:
    parts, after = read_name(tokens, keyword + 1)
    table_key = _object_key(parts)
    if table_key is None or after >= len(tokens) or not tokens[after].is_symbol("("):
        return 0
    known = database.tables.get(table_key)
    if known is not None and known.line:
        database.problems.append(
            Problem(
                "defined_twice", ".".join(parts),
                f"Also defined in {known.file}; the first definition counts.",
                file.path, tokens[0].line,
            )
        )
        return 1
    table = known or Table(parts[-2] if len(parts) > 1 else DEFAULT_SCHEMA, parts[-1], "", 0)
    table.file, table.line = file.path, tokens[0].line
    database.tables[table_key] = table
    close = matching_parentheses(tokens).get(after, len(tokens))
    read_items(table, tokens[after + 1:close])
    return 1


def _create_synonym(file: _File, tokens: list[Token], database: DatabaseExport) -> int:
    parts, after = read_name(tokens, 2)
    if not parts or after >= len(tokens) or tokens[after].key != "FOR":
        return 0
    target, end = read_name(tokens, after + 1)
    if not target:
        return 0
    schema = parts[-2] if len(parts) > 1 else DEFAULT_SCHEMA
    database.synonyms[key(schema, parts[-1])] = Synonym(
        schema, parts[-1], target, file.path, tokens[0].line,
        file.text[tokens[0].start:tokens[end - 1].end],
    )
    return 1


def _scripted_module(file: _File, tokens: list[Token], database: DatabaseExport) -> int:
    """Management Studio wraps code in `sp_executesql N'CREATE ...'` when it checks existence."""
    text = next((item for item in tokens if item.kind == STRING), None)
    if text is None:
        return 0
    inner_text = string_value(text)
    inner = scan(inner_text)
    start = next(
        (index for index in range(len(inner)) if modules.module_start(inner, index)), None,
    )
    if start is None:
        return 0
    _add_module(
        database, file, inner[start:], text=inner_text, first_line=text.line, alone=False,
    )
    return 1


def _add_module(
    database: DatabaseExport,
    file: _File,
    tokens: list[Token],
    *,
    text: str,
    first_line: int,
    alone: bool,
) -> None:
    header = modules.read_header(tokens)
    if header is None:
        return
    schema = header.parts[-2] if len(header.parts) > 1 else DEFAULT_SCHEMA
    name = header.parts[-1]
    text = _EXPORT_STAMP.sub("", text).rstrip()
    if alone:
        # One object in the file: evidence lines are the lines of the file.
        content, reference = "\n" * (first_line - 1) + text, file.path
    else:
        stripped = text.lstrip("\n \t")
        first_line += text[: len(text) - len(stripped)].count("\n")
        content, reference = stripped, f"{file.path}#L{first_line}"
    known = database.modules.get(key(schema, name))
    if known is not None and known.content.strip() != content.strip():
        database.problems.append(
            Problem(
                "defined_twice", f"{schema}.{name}",
                f"Also defined in {known.file}; the last definition counts.", file.path,
                first_line,
            )
        )
    database.modules[key(schema, name)] = Module(
        header.kind, schema, name, file.path, first_line, content, reference,
        header.signature if header.kind != modules.VIEW else "",
    )


def _attach_names(database: DatabaseExport) -> None:
    """Drop constraint-only entries that never got a table or columns of their own."""
    for table_key, table in list(database.tables.items()):
        if table.line == 0 and not table.columns and not table.foreign_keys:
            del database.tables[table_key]


def _object_key(parts: tuple[str, ...]) -> tuple[str, str] | None:
    if not parts or parts[-1].startswith("#"):
        return None
    return key(parts[-2] if len(parts) > 1 else DEFAULT_SCHEMA, parts[-1])
