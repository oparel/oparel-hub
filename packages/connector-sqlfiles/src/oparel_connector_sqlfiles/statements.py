"""Split T-SQL into statements by keyword, because semicolons are optional in T-SQL.

Control flow (`IF`, `WHILE`, `TRY`, `BEGIN`) only separates statements. Whether a branch runs is
not a static question, so every branch counts.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from oparel_connector_sqlfiles.scanner import SYMBOL, WORD, Token

_STARTERS = frozenset({
    "ALTER", "BACKUP", "BEGIN", "BREAK", "BULK", "CHECKPOINT", "CLOSE", "COMMIT", "CONTINUE",
    "CREATE", "DBCC", "DEALLOCATE", "DECLARE", "DELETE", "DENY", "DISABLE", "DROP", "ELSE",
    "ENABLE", "END", "EXEC", "EXECUTE", "FETCH", "GOTO", "GRANT", "IF", "INSERT", "KILL",
    "MERGE", "OPEN", "PRINT", "RAISERROR", "RECONFIGURE", "RESTORE", "RETURN", "REVERT",
    "REVOKE", "ROLLBACK", "SAVE", "SELECT", "SET", "THROW", "TRUNCATE", "UPDATE", "USE",
    "WAITFOR", "WHILE", "WITH",
})
_WRITE_VERBS = frozenset({"DELETE", "INSERT", "MERGE", "UPDATE"})
_PERMISSIONS = frozenset({"DENY", "GRANT", "REVOKE"})
_INSIDE_EXPRESSION = frozenset(
    {".", ",", "=", "+", "-", "/", "%", "<", ">", "<=", ">=", "<>", "!="}
)
_EVENT_PREFIXES = frozenset({"AFTER", "FOR", "OF", "ON", "THEN", "BULK"})
_JOIN_WORDS = frozenset({"FULL", "INNER", "LEFT", "OUTER", "RIGHT"})


@dataclass(slots=True)
class Statement:
    """One statement; `verb` is the index of its main verb, after a leading `WITH`."""

    kind: str
    tokens: list[Token] = field(default_factory=list)
    verb: int = 0

    @property
    def line(self) -> int:
        return self.tokens[self.verb].line


def split_statements(tokens: list[Token]) -> list[Statement]:
    result: list[Statement] = []
    current: Statement | None = None
    depth = 0
    cases = 0
    awaiting_verb = False  # after `WITH cte AS (...)`
    awaiting_rows = False  # after `INSERT INTO t`, until SELECT, VALUES or EXEC
    awaiting_set = False  # after `UPDATE t`
    awaiting_select = False  # after `DECLARE c CURSOR FOR WITH cte AS (...)`

    for index, token in enumerate(tokens):
        if token.kind == SYMBOL:
            if token.text == "(":
                depth += 1
            elif token.text == ")":
                depth = max(0, depth - 1)
            elif token.text == ";" and depth == 0:
                current, cases = None, 0
                awaiting_verb = awaiting_rows = awaiting_set = awaiting_select = False
                continue
        key = token.key if depth == 0 else ""
        if key == "CASE":
            cases += 1
        elif key == "END" and cases:
            cases -= 1
            key = ""
        elif key == "ELSE" and cases:
            key = ""

        if key in _STARTERS:
            previous = tokens[index - 1] if index else None
            following = tokens[index + 1] if index + 1 < len(tokens) else None
            after = tokens[index + 2] if index + 2 < len(tokens) else None
            if current is not None and awaiting_verb and key in (_WRITE_VERBS | {"SELECT"}):
                current.kind = key
                current.verb = len(current.tokens)
                awaiting_verb = False
                awaiting_rows, awaiting_set = key == "INSERT", key == "UPDATE"
            elif current is not None and awaiting_rows and key in {"SELECT", "EXEC", "EXECUTE"}:
                awaiting_rows = False
            elif current is not None and key == "SET" and awaiting_set:
                awaiting_set = False
            elif current is not None and key == "SELECT" and awaiting_select:
                awaiting_select = False
            elif (
                current is not None and previous is not None
                and key == "WITH" and previous.key == "FOR" and _opens_cte(following, after)
            ):
                awaiting_select = True
            elif _starts(key, token, previous, following, after, current):
                current = Statement(key)
                result.append(current)
                cases = 0
                awaiting_verb, awaiting_select = key == "WITH", False
                awaiting_rows, awaiting_set = key == "INSERT", key == "UPDATE"
        elif key == "VALUES":
            awaiting_rows = False

        if current is None:
            current = Statement(token.key or "OTHER")
            result.append(current)
        current.tokens.append(token)
    return result


def _starts(
    key: str,
    token: Token,
    previous: Token | None,
    following: Token | None,
    after: Token | None,
    current: Statement | None,
) -> bool:
    if previous is None or current is None:
        return True
    if previous.kind == SYMBOL and previous.text in _INSIDE_EXPRESSION:
        return False
    before = previous.key
    next_key = following.key if following is not None else ""
    opens = following is not None and following.is_symbol("(")
    if current.kind in _PERMISSIONS and key in (
        _WRITE_VERBS | {"SELECT", "EXEC", "EXECUTE", "ALTER", "CREATE"}
    ):
        return before == ")"
    if key == "SELECT":
        return before not in {"ALL", "AS", "EXCEPT", "FOR", "INTERSECT", "UNION"}
    if key in _WRITE_VERBS:
        if before in _EVENT_PREFIXES or (key == "UPDATE" and opens):
            return False
        return key != "MERGE" or not (before in _JOIN_WORDS or next_key == "JOIN")
    if key == "SET":
        # `ALTER DATABASE x SET`, `ON DELETE SET NULL`, `WHEN MATCHED THEN UPDATE SET`
        return current.kind != "ALTER" and before not in {"DELETE", "UPDATE"}
    if key in {"EXEC", "EXECUTE"}:
        return before != "WITH"
    if key == "WITH":
        return _opens_cte(following, after)
    if key == "IF":
        return current.kind not in {"ALTER", "CREATE", "DROP"} or before not in {
            "COLUMN", "CONSTRAINT", "FUNCTION", "INDEX", "PROC", "PROCEDURE", "SCHEMA",
            "SEQUENCE", "SYNONYM", "TABLE", "TRIGGER", "TYPE", "VIEW",
        }
    if key == "FETCH":
        return before not in {"ROW", "ROWS"}
    if key in {"ALTER", "DROP"} and current.kind == "ALTER":
        return next_key not in {"COLUMN", "CONSTRAINT", "PERIOD"}
    if key in {"ENABLE", "DISABLE"}:
        return next_key == "TRIGGER"
    if key == "THROW":
        return token.first or before in {"BEGIN", "ELSE"}
    return True


def _opens_cte(following: Token | None, after: Token | None) -> bool:
    if following is None or after is None or not following.is_name:
        return False
    if following.key == "XMLNAMESPACES":
        return after.is_symbol("(")
    return after.key == "AS" or (
        after.is_symbol("(") and following.key not in {"CHECK", "NOCHECK", "RESULT"}
    )


def depth_zero(tokens: list[Token]) -> list[int]:
    """Indexes of the tokens outside every parenthesis, without the parentheses themselves."""
    result = []
    depth = 0
    for index, token in enumerate(tokens):
        if token.kind == SYMBOL and token.text == "(":
            depth += 1
        elif token.kind == SYMBOL and token.text == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            result.append(index)
    return result


def find_word(tokens: list[Token], *words: str, start: int = 0) -> int | None:
    """The first of these words outside parentheses, from `start`."""
    for index in depth_zero(tokens):
        if index >= start and tokens[index].kind == WORD and tokens[index].key in words:
            return index
    return None
