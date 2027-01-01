"""Columns, keys and descriptions from `CREATE TABLE`, `ALTER TABLE` and extended properties."""

from __future__ import annotations

from dataclasses import replace

from oparel_connector_sqlfiles.model import UNKNOWN_TYPE, Column, ForeignKey, Table
from oparel_connector_sqlfiles.references import name_list, read_name
from oparel_connector_sqlfiles.scanner import NUMBER, STRING, WORD, Token, string_value
from oparel_connector_sqlfiles.statements import find_word

_CONSTRAINTS = frozenset(
    {"CHECK", "CONNECTION", "CONSTRAINT", "DEFAULT", "FOREIGN", "INDEX", "PERIOD", "PRIMARY",
     "UNIQUE"}
)
_TYPE_SYNONYMS = {
    "binary varying": "varbinary", "character": "char", "character varying": "varchar",
    "dec": "decimal", "double precision": "float", "integer": "int", "rowversion": "timestamp",
}
_LENGTH_TYPES = frozenset({"binary", "char", "nchar", "nvarchar", "varbinary", "varchar"})
_SCALE_TYPES = frozenset({"datetime2", "datetimeoffset", "time"})


def split_items(tokens: list[Token]) -> list[list[Token]]:
    """Split at commas outside parentheses."""
    items: list[list[Token]] = [[]]
    depth = 0
    for token in tokens:
        depth += {"(": 1, ")": -1}.get(token.text, 0) if token.kind == "symbol" else 0
        if depth == 0 and token.is_symbol(","):
            items.append([])
        else:
            items[-1].append(token)
    return [item for item in items if item]


def read_type(tokens: list[Token], index: int) -> tuple[str, int]:
    """A type as the live SQL Server connector writes it, for example `decimal(18,2)`."""
    parts, after = read_name(tokens, index)
    if not parts:
        return UNKNOWN_TYPE, index
    name = parts[-1]
    if after < len(tokens) and tokens[after].key in {"PRECISION", "VARYING"}:
        name = f"{name} {tokens[after].text}"
        after += 1
    arguments: list[str] = []
    if after < len(tokens) and tokens[after].is_symbol("("):
        after += 1
        while after < len(tokens) and not tokens[after].is_symbol(")"):
            if tokens[after].kind in {NUMBER, WORD}:
                arguments.append(tokens[after].text.casefold())
            after += 1
        after += 1
    return format_type(name, arguments), after


def format_type(name: str, arguments: list[str]) -> str:
    lowered = _TYPE_SYNONYMS.get(name.casefold(), name.casefold())
    if lowered in _LENGTH_TYPES:
        return f"{lowered}({arguments[0] if arguments else '1'})"
    if lowered in {"decimal", "numeric"}:
        precision, scale = [*arguments, *("18", "0")[len(arguments):]][:2]
        return f"{lowered}({precision},{scale})"
    if lowered in _SCALE_TYPES:
        return f"{lowered}({arguments[0] if arguments else '7'})"
    if lowered == "float" and arguments and arguments[0].isdigit() and int(arguments[0]) <= 24:
        return "real"
    # An alias type keeps the case its author gave it.
    return lowered if lowered in _ENGINE_TYPES else name


_ENGINE_TYPES = frozenset({
    "bigint", "bit", "date", "datetime", "float", "geography", "geometry", "hierarchyid",
    "image", "int", "json", "money", "ntext", "real", "smalldatetime", "smallint", "smallmoney",
    "sql_variant", "sysname", "text", "timestamp", "tinyint", "uniqueidentifier", "vector",
    "xml",
})


def read_items(table: Table, tokens: list[Token]) -> None:
    """Add the columns and constraints of a `CREATE TABLE (...)` or `ALTER TABLE ... ADD`."""
    for item in split_items(tokens):
        if item[0].kind == WORD and item[0].key in _CONSTRAINTS:
            _table_constraint(table, item)
        elif item[0].is_name:
            _column(table, item)
    keys = {name.casefold() for name in table.primary_key}
    known = {column.name.casefold(): column.name for column in table.columns}
    table.columns = [
        replace(
            column,
            nullable=column.nullable and column.name.casefold() not in keys,
            # What else the expression names is a type, a keyword or a function.
            uses=tuple(
                known[name.casefold()] for name in column.uses
                if name.casefold() in known and name.casefold() != column.name.casefold()
            ),
        )
        for column in table.columns
    ]


def _column(table: Table, item: list[Token]) -> None:
    name = item[0].text
    if any(column.name.casefold() == name.casefold() for column in table.columns):
        return
    if len(item) == 1:  # `timestamp` needs no column name
        table.columns.append(Column(name, format_type(name, []), False))
        return
    if item[1].key == "AS":  # computed; its type would need the engine
        named = tuple(
            dict.fromkeys(
                token.text for token, following in zip(item[2:], [*item[3:], None], strict=True)
                if token.is_name and not (following is not None and following.is_symbol("("))
            )
        )
        table.columns.append(Column(name, UNKNOWN_TYPE, True, skipped=True, uses=named))
        return
    data_type, index = read_type(item, 1)
    nullable = True
    constraint: str | None = None
    skipped = hidden = False
    while index < len(item):
        key = item[index].key
        previous = item[index - 1].key
        if key == "NULL" and previous != "DEFAULT":
            nullable = previous != "NOT"
        elif key == "IDENTITY":
            nullable, skipped = False, True
        elif key == "HIDDEN":
            skipped = hidden = True
        elif key == "CONSTRAINT" and index + 1 < len(item):
            constraint = item[index + 1].text
            index += 1
        elif key == "PRIMARY":
            table.primary_key = (name,)
        elif key == "REFERENCES":
            target, after = read_name(item, index + 1)
            columns, after = name_list(item, after)
            if target:
                table.foreign_keys.append(
                    ForeignKey(constraint, (name,), target, tuple(columns))
                )
            index = max(after, index + 1)
            continue
        index += 1
    table.columns.append(Column(name, data_type, nullable, skipped, hidden))


def _table_constraint(table: Table, item: list[Token]) -> None:
    name = item[1].text if item[0].key == "CONSTRAINT" and len(item) > 1 else None
    primary = find_word(item, "PRIMARY")
    foreign = find_word(item, "FOREIGN")
    if primary is not None:
        columns = _first_list(item, primary)
        if columns:
            table.primary_key = tuple(columns)
    elif foreign is not None:
        references = find_word(item, "REFERENCES")
        if references is None:
            return
        columns = _first_list(item[:references], foreign)
        target, after = read_name(item, references + 1)
        target_columns, _ = name_list(item, after)
        if columns and target:
            table.foreign_keys.append(
                ForeignKey(name, tuple(columns), target, tuple(target_columns))
            )


def _first_list(tokens: list[Token], start: int) -> list[str]:
    for index in range(start, len(tokens)):
        if tokens[index].is_symbol("("):
            return name_list(tokens, index)[0]
    return []


def read_description(tokens: list[Token]) -> tuple[tuple[str, str, str], tuple[int, str]] | None:
    """`sp_addextendedproperty`, with named or positional arguments."""
    names = [
        "name", "value", "level0type", "level0name", "level1type", "level1name", "level2type",
        "level2name",
    ]
    values: dict[str, str] = {}
    for position, item in enumerate(split_items(tokens)):
        if len(item) > 2 and item[0].text.startswith("@") and item[1].is_symbol("="):
            name, value = item[0].text[1:].casefold(), item[2]
        elif position < len(names):
            name, value = names[position], item[0]
        else:
            continue
        if value.kind == STRING:
            values[name] = string_value(value)
    priority = {"ms_description": 2, "description": 1}.get(values.get("name", "").casefold())
    text = " ".join(values.get("value", "").split())
    if (
        priority is None
        or not text
        or values.get("level0type", "").casefold() not in {"schema", "user"}
        or values.get("level1type", "").casefold() not in {"function", "table", "view"}
        or values.get("level2type", "column").casefold() != "column"
        or not values.get("level0name")
        or not values.get("level1name")
    ):
        return None
    subject = (values["level0name"], values["level1name"], values.get("level2name", ""))
    return (
        (subject[0].casefold(), subject[1].casefold(), subject[2].casefold()),
        (priority, text),
    )
