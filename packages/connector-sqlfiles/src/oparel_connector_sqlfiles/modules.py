"""Headers of stored code: what a `CREATE PROCEDURE | VIEW | FUNCTION | TRIGGER` declares."""

from __future__ import annotations

from dataclasses import dataclass, field

from oparel_connector_sqlfiles.references import name_list, read_name
from oparel_connector_sqlfiles.scanner import SYMBOL, Token, matching_parentheses

PROCEDURE = "procedure"
VIEW = "view"
TABLE_FUNCTION = "table function"
SCALAR_FUNCTION = "scalar function"
TRIGGER = "trigger"

_KINDS = {
    "FUNCTION": SCALAR_FUNCTION,
    "PROC": PROCEDURE,
    "PROCEDURE": PROCEDURE,
    "TRIGGER": TRIGGER,
    "VIEW": VIEW,
}


@dataclass(slots=True)
class ModuleHeader:
    kind: str
    parts: tuple[str, ...]
    body: int  # index of the first body token
    parameters: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()  # `CREATE VIEW v (a, b)`
    # A multi-statement table function: its result variable and the span of its column list.
    result_variable: str | None = None
    result_columns: tuple[int, int] | None = None
    trigger_table: tuple[tuple[str, ...], int, int] | None = None
    external: bool = False  # CLR code, whose body is not SQL
    notes: list[str] = field(default_factory=list)

    @property
    def signature(self) -> str:
        return f"({', '.join(self.parameters)})" if self.parameters else "()"


def module_start(tokens: list[Token], index: int) -> bool:
    """Whether stored code starts at `index`; `GRANT CREATE VIEW TO x` does not."""
    if tokens[index].key not in {"CREATE", "ALTER"} or not tokens[index].first:
        return False
    keyword = _module_keyword(tokens, index)
    return (
        keyword is not None
        and keyword + 1 < len(tokens)
        and tokens[keyword + 1].is_name
        and tokens[keyword + 1].key not in {"TO", "ON"}
        and not (index and tokens[index - 1].key in {"GRANT", "DENY", "REVOKE"})
    )


def read_header(tokens: list[Token], start: int = 0) -> ModuleHeader | None:
    keyword = _module_keyword(tokens, start)
    if keyword is None:
        return None
    parts, index = read_name(tokens, keyword + 1)
    if not parts:
        return None
    header = ModuleHeader(_KINDS[tokens[keyword].key], parts, index)
    if header.kind == VIEW:
        names, index = name_list(tokens, index)
        header.columns = tuple(names)
        header.body = _after_as(tokens, index)
    elif header.kind == PROCEDURE:
        header.parameters = _parameters(tokens, index)
        header.body = _after_as(tokens, index)
    elif header.kind == TRIGGER:
        if index < len(tokens) and tokens[index].key == "ON":
            table, after = read_name(tokens, index + 1)
            if table and not (len(table) == 1 and table[0].upper() in {"DATABASE", "ALL"}):
                header.trigger_table = (table, tokens[index + 1].line, tokens[after - 1].line)
        header.body = _after_as(tokens, index)
    else:
        _function(tokens, index, header)
    header.external = (
        header.body + 1 < len(tokens)
        and tokens[header.body].key == "EXTERNAL"
        and tokens[header.body + 1].key == "NAME"
    )
    return header


def _module_keyword(tokens: list[Token], index: int) -> int | None:
    if index >= len(tokens) or tokens[index].key not in {"CREATE", "ALTER"}:
        return None
    index += 1
    if (
        index + 1 < len(tokens)
        and tokens[index].key == "OR"
        and tokens[index + 1].key == "ALTER"
    ):
        index += 2
    return index if index < len(tokens) and tokens[index].key in _KINDS else None


def _function(tokens: list[Token], index: int, header: ModuleHeader) -> None:
    pairs = matching_parentheses(tokens)
    if index < len(tokens) and tokens[index].is_symbol("("):
        close = pairs.get(index, len(tokens))
        header.parameters = _parameters(tokens[index + 1:close], 0)
        index = close + 1
    if index < len(tokens) and tokens[index].key == "RETURNS":
        index += 1
        if index < len(tokens) and tokens[index].key == "TABLE":
            header.kind = TABLE_FUNCTION
            index += 1
        elif index + 1 < len(tokens) and tokens[index].text.startswith("@"):
            header.kind = TABLE_FUNCTION
            header.result_variable = tokens[index].text
            index += 1
            if tokens[index].key == "TABLE" and index + 1 < len(tokens) and (
                tokens[index + 1].is_symbol("(")
            ):
                close = pairs.get(index + 1, len(tokens))
                header.result_columns = (index + 2, close)
                index = close + 1
    header.body = _after_as(tokens, index, "BEGIN", "RETURN")


def _after_as(tokens: list[Token], index: int, *openers: str) -> int:
    """The body starts after the first `AS` that is neither a parameter's nor `EXECUTE AS`."""
    depth = 0
    for position in range(index, len(tokens)):
        token = tokens[position]
        if token.kind == SYMBOL:
            depth += {"(": 1, ")": -1}.get(token.text, 0)
            continue
        if depth:
            continue
        if token.key in openers:
            return position
        if token.key == "AS":
            previous = tokens[position - 1]
            if previous.key in {"EXEC", "EXECUTE"} or previous.text.startswith("@"):
                continue
            return position + 1
    return len(tokens)


def _parameters(tokens: list[Token], index: int) -> tuple[str, ...]:
    """Parameter names: every `@name` that starts a declaration."""
    names = []
    depth = 0
    for position in range(index, len(tokens)):
        token = tokens[position]
        if token.kind == SYMBOL:
            depth += {"(": 1, ")": -1}.get(token.text, 0)
        if token.key == "AS" and not tokens[position - 1].text.startswith("@") and (
            tokens[position - 1].key not in {"EXEC", "EXECUTE"}
        ):
            break
        starts = position == index or tokens[position - 1].text in {",", "("}
        if token.text.startswith("@") and starts:
            names.append(token.text)
    return tuple(names)
