"""Which tables, functions and columns one statement names, read from its tokens.

The walk follows T-SQL's own table positions: after `FROM`, `JOIN`, `APPLY` and `USING`, and after
a comma inside a `FROM` list. Common table expressions are followed only when the statement uses
them, so an unused one adds nothing.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace

from oparel_connector_sqlfiles.scanner import NAME, WORD, Token, matching_parentheses

# Words that end a table source, so they are no alias.
_NOT_AN_ALIAS = frozenset({
    "AND", "AS", "APPLY", "BEGIN", "CASE", "CLOSE", "CROSS", "DEALLOCATE", "DECLARE", "DEFAULT",
    "DELETE", "DROP", "ELSE", "END", "EXCEPT", "EXEC", "EXECUTE", "FETCH", "FOR", "FROM",
    "FULL", "GO", "GROUP", "HAVING", "HOLDLOCK", "IF", "INNER", "INSERT", "INTERSECT", "INTO",
    "JOIN", "LEFT", "MERGE", "NOLOCK", "ON", "OPEN", "OPTION", "OR", "ORDER", "OUTER", "OUTPUT",
    "PIVOT", "PRINT", "RETURN", "RIGHT", "SELECT", "SET", "TABLESAMPLE", "TRUNCATE", "UNION",
    "UNPIVOT", "UPDATE", "USING", "VALUES", "WHEN", "WHERE", "WHILE", "WITH",
})
_ENDS_FROM = frozenset({
    "EXCEPT", "FOR", "GROUP", "HAVING", "INTERSECT", "OPTION", "ORDER", "OUTPUT", "SELECT",
    "SET", "UNION", "VALUES", "WHEN", "WHERE", "WINDOW",
})
# Rowset functions that are part of the engine. They read no table of their own.
_ENGINE_ROWSETS = frozenset({
    "CHANGETABLE", "CONTAINSTABLE", "FREETEXTTABLE", "GENERATE_SERIES", "OPENDATASOURCE",
    "OPENJSON", "OPENQUERY", "OPENROWSET", "OPENXML", "PREDICT", "SEMANTICKEYPHRASETABLE",
    "SEMANTICSIMILARITYTABLE", "STRING_SPLIT", "REGEXP_MATCHES", "REGEXP_SPLIT_TO_TABLE",
    "VECTOR_SEARCH",
})
# `FROM Orders (NOLOCK)`: the old hint syntax without WITH looks like a function call.
_TABLE_HINTS = frozenset({
    "FASTFIRSTROW", "FORCESEEK", "HOLDLOCK", "NOLOCK", "NOWAIT", "PAGLOCK", "READCOMMITTED",
    "READCOMMITTEDLOCK", "READPAST", "READUNCOMMITTED", "REPEATABLEREAD", "ROWLOCK",
    "SERIALIZABLE", "SNAPSHOT", "TABLOCK", "TABLOCKX", "UPDLOCK", "XLOCK",
})
_SPATIAL_METHOD = re.compile(r"ST[A-Z]")
REMOTE_ROWSETS = frozenset({"OPENDATASOURCE", "OPENQUERY", "OPENROWSET"})
# Methods of xml, spatial and hierarchyid values look like a schema-qualified function.
_VALUE_METHODS = frozenset({
    "buffer", "exist", "geometryn", "getancestor", "getdescendant", "getlevel",
    "getreparentedvalue", "getroot", "isdescendantof", "lat", "long", "makevalid", "modify",
    "nodes", "numpoints", "parse", "pointn", "query", "reduce", "reorientobject", "tostring",
    "value", "write",
})
SYSTEM_SCHEMAS = frozenset({"sys", "information_schema"})
SYSTEM_DATABASES = frozenset({"master", "model", "msdb", "tempdb"})


# Procedures of the engine. Many teams name their own code `sp_...` too, so the prefix alone
# proves nothing: an unknown name counts as own code and is reported when the export lacks it.
_SYSTEM_PROCEDURES = frozenset({
    "sp_addextendedproperty", "sp_addlinkedserver", "sp_addlinkedsrvlogin", "sp_addlogin",
    "sp_addmessage", "sp_addrole", "sp_addrolemember", "sp_addserver", "sp_addsrvrolemember",
    "sp_addtype", "sp_adduser", "sp_attach_db", "sp_autostats", "sp_bindefault", "sp_bindrule",
    "sp_change_users_login", "sp_changedbowner", "sp_changeobjectowner", "sp_columns",
    "sp_configure", "sp_createstats", "sp_cycle_errorlog", "sp_databases", "sp_dboption",
    "sp_depends", "sp_detach_db", "sp_dropextendedproperty", "sp_droplinkedsrvlogin",
    "sp_droplogin", "sp_dropmessage", "sp_droprole", "sp_droprolemember", "sp_dropserver",
    "sp_dropsrvrolemember", "sp_droptype", "sp_dropuser",
    "sp_estimate_data_compression_savings", "sp_execute", "sp_execute_external_script",
    "sp_execute_remote", "sp_executesql", "sp_fkeys", "sp_getapplock", "sp_getbindtoken",
    "sp_grantdbaccess", "sp_grantlogin", "sp_help", "sp_helpconstraint", "sp_helpdb",
    "sp_helpfile", "sp_helpfilegroup", "sp_helpindex", "sp_helplogins", "sp_helprole",
    "sp_helprolemember", "sp_helprotect", "sp_helpserver", "sp_helpstats", "sp_helptext",
    "sp_helptrigger", "sp_helpuser", "sp_indexoption", "sp_invoke_external_rest_endpoint",
    "sp_lock", "sp_monitor", "sp_msforeachdb", "sp_msforeachtable", "sp_oacreate",
    "sp_oadestroy", "sp_oageterrorinfo", "sp_oagetproperty", "sp_oamethod", "sp_oasetproperty",
    "sp_oastop", "sp_pkeys", "sp_prepare", "sp_procoption", "sp_purge_jobhistory",
    "sp_readerrorlog", "sp_recompile", "sp_refreshsqlmodule", "sp_refreshview",
    "sp_releaseapplock", "sp_rename", "sp_renamedb", "sp_reset_connection", "sp_resetstatus",
    "sp_revokedbaccess", "sp_revokelogin", "sp_send_dbmail", "sp_sequence_get_range",
    "sp_serveroption", "sp_set_session_context", "sp_setapprole", "sp_settriggerorder",
    "sp_spaceused", "sp_special_columns", "sp_sproc_columns", "sp_start_job", "sp_statistics",
    "sp_stop_job", "sp_stored_procedures", "sp_tableoption", "sp_tables", "sp_testlinkedserver",
    "sp_unbindefault", "sp_unbindrule", "sp_unprepare", "sp_unsetapprole",
    "sp_updateextendedproperty", "sp_updatestats", "sp_validname", "sp_who", "sp_who2",
    "sp_xtp_merge_checkpoint_files",
})
_SYSTEM_FAMILIES = (
    "sp_add_job", "sp_cdc_", "sp_delete_job", "sp_describe_", "sp_fulltext_", "sp_help_job",
    "sp_query_store_", "sp_trace_", "sp_update_job", "sp_xml_", "xp_",
)


def is_system_procedure(parts: tuple[str, ...]) -> bool:
    if len(parts) > 1 and parts[-2].casefold() in SYSTEM_SCHEMAS:
        return True
    if len(parts) > 2 and parts[-3].casefold() in SYSTEM_DATABASES:
        return True
    name = parts[-1].casefold()
    return (len(parts) == 1 or parts[-2].casefold() == "dbo") and (
        name in _SYSTEM_PROCEDURES or name.startswith(_SYSTEM_FAMILIES)
    )


# Whether a dotted call is a scalar function; None leaves it to the look of the name.
ScalarTest = Callable[[tuple[str, ...]], bool | None]


@dataclass(frozen=True, slots=True)
class Reference:
    """A name in a table position (or a scalar function call) with the lines that show it."""

    parts: tuple[str, ...]
    line_start: int
    line_end: int
    alias: str | None = None
    kind: str = "table"  # table | function | scalar
    via: tuple[str, ...] = ()
    depth: int = 0
    position: int = -1

    @property
    def target(self) -> str:
        return ".".join(self.parts)

    @property
    def name(self) -> str:
        return self.parts[-1]

    @property
    def is_local(self) -> bool:
        return self.name.startswith(("#", "@"))

    @property
    def is_system(self) -> bool:
        lowered = [part.casefold() for part in self.parts]
        return (
            (len(lowered) >= 2 and lowered[-2] in SYSTEM_SCHEMAS)
            or (len(lowered) >= 3 and lowered[-3] in SYSTEM_DATABASES)
            or (len(lowered) == 1 and lowered[0] in {"sysobjects", "syscolumns", "sysindexes"})
        )


@dataclass(slots=True)
class _Cte:
    start: int
    end: int
    scope: dict[str, _Cte]
    found: tuple[Reference, ...] | None = None
    open: bool = False


@dataclass(slots=True)
class StatementReferences:
    """The references of one token range and the notes about what could not be followed."""

    references: list[Reference] = field(default_factory=list)
    # Every table position once, also inside a common table expression, for reading columns.
    direct: list[Reference] = field(default_factory=list)
    remote: list[Token] = field(default_factory=list)
    cte_names: frozenset[str] = frozenset()


def read_references(
    tokens: list[Token],
    *,
    start: int = 0,
    end: int | None = None,
    is_scalar_function: ScalarTest | None = None,
) -> StatementReferences:
    walk = _Walk(tokens, is_scalar_function)
    result = StatementReferences()
    result.references = list(walk.range(start, len(tokens) if end is None else end, {}, 0))
    result.direct = walk.direct
    result.remote = walk.remote
    result.cte_names = frozenset(walk.cte_names)
    return result


def read_name(tokens: list[Token], index: int) -> tuple[tuple[str, ...], int]:
    """The dotted name at `index` and the index after it; `db..t` means the default schema."""
    parts: list[str] = []
    position = index
    while position < len(tokens) and tokens[position].is_name:
        parts.append(tokens[position].text)
        position += 1
        if position >= len(tokens) or not tokens[position].is_symbol("."):
            break
        position += 1
        while position < len(tokens) and tokens[position].is_symbol("."):
            parts.append("dbo")
            position += 1
    return tuple(parts), position


class _Walk:
    def __init__(
        self,
        tokens: list[Token],
        is_scalar_function: ScalarTest | None,
    ) -> None:
        self.tokens = tokens
        self.pairs = matching_parentheses(tokens)
        self.is_scalar_function = is_scalar_function
        self.direct: list[Reference] = []
        self.remote: list[Token] = []
        self.cte_names: set[str] = set()

    def range(
        self, start: int, end: int, scope: dict[str, _Cte], depth: int, *, sources: bool = False,
    ) -> Iterator[Reference]:
        """References between two indexes; `sources` starts inside a parenthesised join."""
        tokens = self.tokens
        index = start
        if index < end and tokens[index].key == "WITH":
            index, scope = self._prelude(index, end, scope)
        expecting = in_from = sources
        while index < end:
            token = tokens[index]
            if token.is_symbol("("):
                close = min(self.pairs.get(index, end), end)
                inner = index + 1
                opens_query = inner < close and tokens[inner].key in {"SELECT", "WITH", "VALUES"}
                trims = index > start and tokens[index - 1].key == "TRIM"
                if not trims:
                    yield from self.range(
                        inner, close, scope, depth + 1, sources=expecting and not opens_query,
                    )
                expecting = False
                index = close + 1
                continue
            key = token.key
            if token.is_symbol(","):
                expecting = in_from
            elif key == "FROM":
                # `IS DISTINCT FROM` compares two values.
                expecting = in_from = tokens[index - 1].key != "DISTINCT" if index else True
            elif key in {"JOIN", "APPLY", "USING"}:
                expecting = True
                in_from = in_from or key != "USING"
            elif expecting and token.is_name and key not in _NOT_AN_ALIAS:
                found, index = self._source(index, end, scope, depth)
                yield from found
                expecting = False
                continue
            elif key in _ENDS_FROM:
                expecting = in_from = False
            elif key == "INTO":  # `INTO dbo.Audit (id)` names a target, not a function
                _, after = read_name(tokens, index + 1)
                index = max(index + 1, min(after, end))
                continue
            elif token.is_name:
                call = self._scalar_call(index, depth)
                parts, after = read_name(tokens, index)
                if call is not None:
                    yield call
                index = max(index + 1, min(after, end)) if parts else index + 1
                continue
            index += 1

    def _prelude(
        self, index: int, end: int, scope: dict[str, _Cte],
    ) -> tuple[int, dict[str, _Cte]]:
        """Register `WITH a AS (...), b AS (...)` and return the index of the main verb."""
        tokens = self.tokens
        scope = dict(scope)
        index += 1
        if index < end and tokens[index].key == "XMLNAMESPACES":
            index = self.pairs.get(index + 1, end) + 1
            if index < end and tokens[index].is_symbol(","):
                index += 1
        while index < end and tokens[index].is_name:
            name = tokens[index].text
            body = index + 1
            if body < end and tokens[body].is_symbol("("):
                body = self.pairs.get(body, end) + 1
            if body + 1 >= end or tokens[body].key != "AS" or not tokens[body + 1].is_symbol("("):
                break
            close = min(self.pairs.get(body + 1, end), end)
            # A CTE sees the earlier ones and itself.
            visible = dict(scope)
            cte = _Cte(body + 2, close, visible)
            visible[name.casefold()] = cte
            scope[name.casefold()] = cte
            self.cte_names.add(name.casefold())
            index = close + 1
            if index < end and tokens[index].is_symbol(","):
                index += 1
                continue
            break
        return index, scope

    def _source(
        self, index: int, end: int, scope: dict[str, _Cte], depth: int,
    ) -> tuple[list[Reference], int]:
        tokens = self.tokens
        first = tokens[index]
        parts, after = read_name(tokens, index)
        last = tokens[after - 1] if after > index else first
        after = max(after, index + 1)
        called = after < end and tokens[after].is_symbol("(")
        if called:
            inner = tokens[after + 1:min(self.pairs.get(after, end), end)]
            if is_hint_list(inner):
                called = False
                after = min(self.pairs.get(after, end), end) + 1
        found: list[Reference] = []
        if called:
            arguments = after
            after = min(self.pairs.get(after, end), end)
            found.extend(self.range(arguments + 1, after, scope, depth + 1))
            after += 1
        name = parts[-1]
        engine = called and is_engine_rowset(parts)
        method = called and is_value_method(parts)
        if engine and name.upper() in REMOTE_ROWSETS:
            self.remote.append(first)
        alias, after = self._alias(after, end)
        if engine or method:
            return found, after
        cte = scope.get(name.casefold()) if len(parts) == 1 and not called else None
        if cte is not None:
            found.extend(
                replace(item, via=(name, *item.via), depth=depth, alias=None, position=index)
                for item in self._cte(cte)
            )
            return found, after
        reference = Reference(
            parts, first.line, last.line, alias,
            "function" if called else "table", depth=depth, position=index,
        )
        found.append(reference)
        self.direct.append(reference)
        return found, after

    def _cte(self, cte: _Cte) -> tuple[Reference, ...]:
        if cte.open:  # the recursive part of a recursive CTE
            return ()
        if cte.found is None:
            cte.open = True
            cte.found = tuple(self.range(cte.start, cte.end, cte.scope, 1))
            cte.open = False
        return cte.found

    def _alias(self, index: int, end: int) -> tuple[str | None, int]:
        tokens = self.tokens
        if index < end and tokens[index].key == "FOR" and index + 1 < end and (
            tokens[index + 1].key == "SYSTEM_TIME"
        ):
            index += 2
            while index < end and not (tokens[index].key == "AS" and tokens[index + 1:index + 2]
                                       and tokens[index + 1].key != "OF"):
                if tokens[index].key in _NOT_AN_ALIAS - {"AS", "FROM", "AND"}:
                    return None, index
                index += 1
        if index < end and tokens[index].key == "AS":
            index += 1
        elif index < end and tokens[index].kind == WORD and tokens[index].key in _NOT_AN_ALIAS:
            return None, index
        if index < end and tokens[index].is_name and not tokens[index].text.startswith(("@", "#")):
            return tokens[index].text, index + 1
        return None, index

    def _scalar_call(self, index: int, depth: int) -> Reference | None:
        """`schema.function(...)` outside a table position is a user-defined scalar function."""
        parts, after = read_name(self.tokens, index)
        if (
            after >= len(self.tokens)
            or not self.tokens[after].is_symbol("(")
            or not looks_like_scalar_function(parts, self.is_scalar_function)
        ):
            return None
        return Reference(
            parts, self.tokens[index].line, self.tokens[after - 1].line, kind="scalar",
            depth=depth, position=index,
        )


def is_engine_rowset(parts: tuple[str, ...]) -> bool:
    return len(parts) == 1 and parts[0].upper() in _ENGINE_ROWSETS


def is_value_method(parts: tuple[str, ...]) -> bool:
    return len(parts) > 1 and parts[-1].casefold() in _VALUE_METHODS


def is_hint_list(tokens: list[Token]) -> bool:
    """The inside of `(NOLOCK, INDEX)`, which looks like the arguments of a function."""
    return bool(tokens) and all(
        item.is_symbol(",") or item.key in _TABLE_HINTS for item in tokens
    )


def looks_like_scalar_function(parts: tuple[str, ...], test: ScalarTest | None) -> bool:
    """Whether a dotted call is a user-defined function and no method of a value."""
    if len(parts) < 2 or parts[0].startswith("@"):
        return False
    known = test(parts) if test is not None else None
    if known is not None:
        return known
    return not (
        len(parts) > 3 or is_value_method(parts) or _SPATIAL_METHOD.match(parts[-1])
    )


def used_columns(tokens: list[Token], references: list[Reference]) -> dict[int, list[str]]:
    """Columns written as `alias.column`, by the position of the reference they belong to.

    An alias that names two different tables in one statement proves nothing and is left out.
    """
    owners: dict[str, int | None] = {}
    for item in references:
        if item.kind != "table" or item.position < 0 or item.via:
            continue
        for name in {(item.alias or item.name).casefold()}:
            owners[name] = item.position if name not in owners else (
                owners[name] if owners[name] == item.position else None
            )
    result: dict[int, list[str]] = {}
    index = 0
    while index < len(tokens):
        if not tokens[index].is_name:
            index += 1
            continue
        parts, after = read_name(tokens, index)
        called = after < len(tokens) and tokens[after].is_symbol("(")
        if len(parts) >= 2 and not called:
            owner = owners.get(parts[-2].casefold())
            if owner is not None and parts[-1] not in result.get(owner, []):
                result.setdefault(owner, []).append(parts[-1])
        index = max(after, index + 1)
    return result


def name_list(tokens: list[Token], index: int) -> tuple[list[str], int]:
    """`(a, [b c], d)` at `index` as names, or nothing when it is another kind of parenthesis."""
    if index >= len(tokens) or not tokens[index].is_symbol("("):
        return [], index
    names: list[str] = []
    position = index + 1
    while position < len(tokens) and tokens[position].kind in (WORD, NAME):
        names.append(tokens[position].text)
        position += 1
        if position < len(tokens) and tokens[position].key in {"ASC", "DESC"}:
            position += 1
        if position < len(tokens) and tokens[position].is_symbol(","):
            position += 1
            continue
        break
    if position < len(tokens) and tokens[position].is_symbol(")"):
        return names, position + 1
    return [], index
