"""Turn an exported database into the catalog a Oparel graph is built from."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from oparel.connectors.contracts import (
    CatalogField,
    CatalogObject,
    CatalogRelationship,
    CatalogResult,
)

from oparel_connector_sqlfiles.column_flow import Returned
from oparel_connector_sqlfiles.columns import Lookup, query_columns, rename
from oparel_connector_sqlfiles.export import DEFAULT_SCHEMA
from oparel_connector_sqlfiles.flow import DefinitionFlow, Usage, analyze_body
from oparel_connector_sqlfiles.model import (
    Column,
    DatabaseExport,
    Module,
    Problem,
    Table,
    key,
)
from oparel_connector_sqlfiles.modules import (
    PROCEDURE,
    SCALAR_FUNCTION,
    TABLE_FUNCTION,
    VIEW,
    ModuleHeader,
    read_header,
)
from oparel_connector_sqlfiles.references import ScalarTest
from oparel_connector_sqlfiles.scanner import Token, scan
from oparel_connector_sqlfiles.statements import find_word
from oparel_connector_sqlfiles.tables import read_items

CONNECTOR = "sqlfiles"
SOURCE_TYPE = "sqlserver"
DIALECT = "tsql"


@dataclass(slots=True)
class ParsedModule:
    module: Module
    tokens: list[Token]
    header: ModuleHeader
    flow: DefinitionFlow


@dataclass(slots=True)
class _Stub:
    schema: str
    name: str
    columns: dict[str, str] = field(default_factory=dict)
    users: set[str] = field(default_factory=set)


@dataclass(slots=True)
class _Gaps:
    tables: dict[tuple[str, str], _Stub] = field(default_factory=dict)
    code: dict[tuple[str, str], str] = field(default_factory=dict)
    elsewhere: dict[str, str] = field(default_factory=dict)


class ColumnCatalog:
    """The columns of every exported object, for code in any of the databases."""

    def __init__(self, names: NameMap, parsed: dict[str, list[ParsedModule]]) -> None:
        self._names = names
        self._modules = {
            (database, *key(item.module.schema, item.module.name)): item
            for database, items in parsed.items() for item in items
        }
        self.queries = {
            name: item for name, item in self._modules.items()
            if item.module.kind in {VIEW, TABLE_FUNCTION}
        }
        self.done: dict[int, list[Column]] = {}
        self.missing: dict[int, list[str]] = {}
        self._returned: dict[int, list[str] | None] = {}
        self._active: set[int] = set()

    def lookup(self, home: DatabaseExport) -> Lookup:
        """The columns of a table, view or table function; None when the export lacks them."""
        return lambda parts: self._lookup(home, parts)

    def returned(self, home: DatabaseExport) -> Returned:
        """The names of the columns a procedure returns."""
        return lambda parts: self._returned_by(home, parts)

    def _lookup(self, home: DatabaseExport, parts: tuple[str, ...]) -> list[Column] | None:
        database, schema, name = self._names.resolve(home, parts)
        if database is None:
            return None
        table = database.tables.get(key(schema, name))
        if table is not None and table.columns:
            return table.columns
        item = self.queries.get((database.name, *key(schema, name)))
        return self.columns_of(database, item) if item is not None else None

    def columns_of(self, home: DatabaseExport, item: ParsedModule) -> list[Column] | None:
        if id(item) in self.done:
            return self.done[id(item)]
        if id(item) in self._active:
            return None
        self._active.add(id(item))
        columns, missing = _read_columns(item, self.lookup(home))
        self._active.discard(id(item))
        self.done[id(item)], self.missing[id(item)] = columns, missing
        return columns

    def _returned_by(self, home: DatabaseExport, parts: tuple[str, ...]) -> list[str] | None:
        database, schema, name = self._names.resolve(home, parts)
        item = self._modules.get((database.name, *key(schema, name))) if database else None
        if database is None or item is None or item.module.kind != PROCEDURE:
            return None
        if id(item) not in self._returned:
            self._returned[id(item)] = None  # a procedure that calls itself
            flow = analyze_body(
                item.tokens, item.header, columns=True, lookup=self.lookup(database),
                returned=self.returned(database),
                is_scalar_function=scalar_function_test(self._names, database),
            )
            if flow.returned is not None:
                self._returned[id(item)] = [column.name for column in flow.returned]
        return self._returned[id(item)]


@dataclass(slots=True)
class DatabaseCatalog:
    """The catalog and everything that is missing from it."""

    result: CatalogResult
    parsed: list[ParsedModule]
    problems: list[Problem]
    columns: ColumnCatalog
    # Tables the code names although the export does not define them.
    not_exported: tuple[str, ...] = ()
    # Procedures and functions the code uses although the export does not define them.
    code_not_exported: tuple[str, ...] = ()
    # Names in databases or on servers the export does not cover at all.
    elsewhere: tuple[str, ...] = ()


class NameMap:
    """Which exported database a name belongs to, with synonyms followed."""

    def __init__(self, databases: Iterable[DatabaseExport]) -> None:
        self.databases = {item.name.casefold(): item for item in databases}

    def resolve(
        self, database: DatabaseExport, parts: tuple[str, ...],
    ) -> tuple[DatabaseExport | None, str, str]:
        """The database is None for a linked server or a database outside the export."""
        home: DatabaseExport | None = database
        for _ in range(8):  # a synonym cannot name another synonym; this only stops bad input
            schema, name = parts[-2] if len(parts) > 1 else DEFAULT_SCHEMA, parts[-1]
            if len(parts) > 3:
                return None, schema, name
            if len(parts) == 3:
                home = self.databases.get(parts[0].casefold())
            synonym = home.synonyms.get(key(schema, name)) if home is not None else None
            if synonym is None:
                return home, schema, name
            parts = synonym.target
        return home, schema, name


def scalar_function_test(names: NameMap, home: DatabaseExport) -> ScalarTest:
    """True for an exported scalar function; anything else is judged by its look."""

    def is_scalar_function(parts: tuple[str, ...]) -> bool | None:
        database, schema, name = names.resolve(home, parts)
        module = database.modules.get(key(schema, name)) if database is not None else None
        return True if module is not None and module.kind == SCALAR_FUNCTION else None

    return is_scalar_function


def _parse_modules(names: NameMap, database: DatabaseExport) -> list[ParsedModule]:
    is_scalar_function = scalar_function_test(names, database)
    result = []
    for module in database.modules.values():
        tokens = scan(module.content)
        header = read_header(tokens)
        if header is None:
            continue
        flow = analyze_body(tokens, header, is_scalar_function=is_scalar_function)
        result.append(ParsedModule(module, tokens, header, flow))
    return sorted(result, key=lambda item: item.module.label.casefold())


def build_catalogs(
    databases: Iterable[DatabaseExport], *, stubs: bool = True,
) -> dict[str, DatabaseCatalog]:
    """Catalogs by database name. Code in one database can use and prove tables of another."""
    exports = list(databases)
    names = NameMap(exports)
    parsed = {item.name: _parse_modules(names, item) for item in exports}
    problems = {item.name: list(item.problems) for item in exports}
    columns = ColumnCatalog(names, parsed)
    _read_queries(names, columns, problems)
    gaps = _gaps(names, parsed)
    return {
        item.name: _build_catalog(
            item, parsed[item.name], problems[item.name], columns, gaps[item.name], stubs=stubs,
        )
        for item in exports
    }


def _build_catalog(
    database: DatabaseExport,
    parsed: list[ParsedModule],
    problems: list[Problem],
    columns: ColumnCatalog,
    gaps: _Gaps,
    *,
    stubs: bool,
) -> DatabaseCatalog:
    missing = gaps.tables
    objects: list[CatalogObject] = []
    for table_key, table in database.tables.items():
        if table.line and table.columns:
            objects.append(_table_object(database, table))
        elif table_key not in missing:
            missing[table_key] = _Stub(table.schema, table.name)
    for item in parsed:
        if item.module.kind in {VIEW, TABLE_FUNCTION}:
            objects.append(_module_object(database, item, columns.done.get(id(item)) or []))
    relationships = _relationships(database, missing)
    if stubs:
        objects.extend(_stub_object(database, stub) for stub in missing.values())
    result = _result(database.name, objects, relationships)
    return DatabaseCatalog(
        result, parsed, problems, columns,
        tuple(sorted(f"{item.schema}.{item.name}" for item in missing.values())),
        tuple(sorted(gaps.code.values(), key=str.casefold)),
        tuple(sorted(gaps.elsewhere.values(), key=str.casefold)),
    )


def select_namespace(result: CatalogResult, namespace: str) -> CatalogResult:
    objects = [
        item for item in result.objects if item.namespace.casefold() == namespace.casefold()
    ]
    return _result(result.catalog, objects, list(result.relationships))


def _result(
    catalog: str, objects: list[CatalogObject], relationships: list[CatalogRelationship],
) -> CatalogResult:
    known = {
        key(item.namespace, item.name): {column.name.casefold(): column.name
                                         for column in item.fields}
        for item in objects
    }
    names = {key(item.namespace, item.name): (item.namespace, item.name) for item in objects}
    return CatalogResult(
        connector=CONNECTOR,
        source_type=SOURCE_TYPE,
        catalog=catalog,
        dialect=DIALECT,
        objects=tuple(sorted(objects, key=lambda item: (item.namespace, item.name))),
        relationships=tuple(
            sorted(
                _valid_relationships(relationships, known, names),
                key=lambda item: (item.from_namespace, item.from_object, item.name),
            )
        ),
    )


# ---------- objects ----------


def _table_object(database: DatabaseExport, table: Table) -> CatalogObject:
    known = {column.name.casefold(): column.name for column in table.columns}
    primary = tuple(
        known[name.casefold()] for name in table.primary_key if name.casefold() in known
    )
    return CatalogObject(
        table.schema, table.name, "table",
        _fields(database, table.schema, table.name, table.columns, frozenset(primary)),
        _description(database, table.schema, table.name), primary,
    )


def _module_object(
    database: DatabaseExport, item: ParsedModule, columns: list[Column],
) -> CatalogObject:
    module = item.module
    description = _description(database, module.schema, module.name)
    if module.kind == TABLE_FUNCTION:
        # A graph holds tables and views; a table function is a view with parameters.
        call = f"Table function {module.schema}.{module.name}{module.signature}."
        description = f"{call} {description}" if description else call
    return CatalogObject(
        module.schema, module.name, "view",
        _fields(database, module.schema, module.name, _unique(columns), frozenset()), description,
    )


def _stub_object(database: DatabaseExport, stub: _Stub) -> CatalogObject:
    users = sorted(stub.users, key=str.casefold)
    seen = (
        f" Used by {', '.join(users[:5])}{' and more' if len(users) > 5 else ''}." if users else ""
    )
    return CatalogObject(
        stub.schema, stub.name, "table",
        _fields(
            database, stub.schema, stub.name,
            [Column(name) for name in stub.columns.values()], frozenset(),
        ),
        "Not part of the exported files; known only from code that names it, so columns may be "
        f"missing.{seen}",
    )


def _fields(
    database: DatabaseExport, schema: str, name: str, columns: list[Column],
    primary: frozenset[str],
) -> tuple[CatalogField, ...]:
    return tuple(
        CatalogField(
            name=column.name, position=position, data_type=column.data_type,
            nullable=column.nullable,
            description=_description(database, schema, name, column.name),
            is_primary_key=column.name in primary,
        )
        for position, column in enumerate(columns, start=1)
    )


def _description(
    database: DatabaseExport, schema: str, name: str, column: str = "",
) -> str | None:
    found = database.descriptions.get((schema.casefold(), name.casefold(), column.casefold()))
    return found[1] if found else None


def _unique(columns: list[Column]) -> list[Column]:
    seen: set[str] = set()
    result = []
    for column in columns:
        if column.name.casefold() not in seen:
            seen.add(column.name.casefold())
            result.append(column)
    return result


# ---------- columns of views and table functions ----------


def _read_queries(
    names: NameMap, columns: ColumnCatalog, problems: dict[str, list[Problem]],
) -> None:
    """Read the columns of all views and table functions; `SELECT *` may reach other databases."""
    for (database, *_), item in columns.queries.items():
        found = columns.columns_of(names.databases[database.casefold()], item)
        module = item.module
        missing = columns.missing[id(item)]
        gaps = [
            ("open_star",
             f"SELECT * reads {source}, which is not in the export, so columns are missing.")
            for source in missing
        ]
        if not found and not missing:
            gaps.append(("no_columns", "The output columns could not be read."))
        problems[database].extend(
            Problem(code, module.label, message, module.file, module.line)
            for code, message in gaps
        )


def _read_columns(item: ParsedModule, lookup: Lookup) -> tuple[list[Column], list[str]]:
    header, tokens = item.header, item.tokens
    if header.result_columns is not None:
        first, last = header.result_columns
        table = Table("", "", "", 0)
        read_items(table, tokens[first:last])
        return table.columns, []
    body = tokens[header.body:]
    if item.module.kind == TABLE_FUNCTION:
        start = find_word(body, "RETURN")
        body = body[start + 1:] if start is not None else body
    found = query_columns(body, lookup)
    return rename(found.columns, header.columns), found.missing


# ---------- what the export does not contain ----------


def _gaps(names: NameMap, parsed: dict[str, list[ParsedModule]]) -> dict[str, _Gaps]:
    result = {name: _Gaps() for name in parsed}
    tables = {
        item.name: {key(table.schema, table.name) for table in item.tables.values()
                    if table.columns}
        for item in names.databases.values()
    }
    for home_name, items in parsed.items():
        home = names.databases[home_name.casefold()]
        bare = {name for _schema, name in (*tables[home_name], *home.modules)}
        for item in items:
            for usage in item.flow.usages:
                _add_gap(result, names, tables, home, bare, item, usage)
    return result


def _add_gap(
    result: dict[str, _Gaps],
    names: NameMap,
    tables: dict[str, set[tuple[str, str]]],
    home: DatabaseExport,
    bare: set[str],
    item: ParsedModule,
    usage: Usage,
) -> None:
    parts = usage.parts
    if len(parts) == 1 and (
        parts[0].casefold() in bare
        or (item.header.trigger_table is not None
            and parts[0].casefold() in {"inserted", "deleted"})
    ):
        return
    database, schema, name = names.resolve(home, parts)
    if database is None:
        label = ".".join(parts)
        result[home.name].elsewhere.setdefault(label.casefold(), label)
        return
    object_key = key(schema, name)
    if object_key in tables[database.name] or object_key in database.modules:
        return
    gaps = result[database.name]
    if usage.kind != "table":
        gaps.code.setdefault(object_key, f"{schema}.{name}")
        return
    stub = gaps.tables.setdefault(object_key, _Stub(schema, name))
    label = item.module.label
    stub.users.add(label if database is home else f"{home.name}.{label}")
    for column in usage.columns:
        stub.columns.setdefault(column.casefold(), column)


# ---------- foreign keys ----------


def _relationships(
    database: DatabaseExport, missing: dict[tuple[str, str], _Stub],
) -> list[CatalogRelationship]:
    result = []
    for table in database.tables.values():
        for position, item in enumerate(table.foreign_keys, start=1):
            schema = item.table[-2] if len(item.table) > 1 else DEFAULT_SCHEMA
            target_key = key(schema, item.table[-1])
            target = database.tables.get(target_key)
            target_columns = item.table_columns
            if target is not None and target.columns:
                target_columns = target_columns or target.primary_key
            else:
                stub = missing.setdefault(target_key, _Stub(schema, item.table[-1]))
                stub.users.add(f"{table.schema}.{table.name}")
                for column in target_columns:
                    stub.columns.setdefault(column.casefold(), column)
            if not table.columns:
                stub = missing.setdefault(
                    key(table.schema, table.name), _Stub(table.schema, table.name),
                )
                for column in item.columns:
                    stub.columns.setdefault(column.casefold(), column)
            result.append(
                CatalogRelationship(
                    item.name or f"FK_{table.name}_{position}", table.schema, table.name,
                    item.columns, schema, item.table[-1], target_columns,
                )
            )
    return result


def _valid_relationships(
    relationships: list[CatalogRelationship],
    known: dict[tuple[str, str], dict[str, str]],
    names: dict[tuple[str, str], tuple[str, str]],
) -> list[CatalogRelationship]:
    """Keep those whose tables and columns exist here, spelled as the objects spell them."""
    result: dict[tuple[str, str, str], CatalogRelationship] = {}
    for item in relationships:
        source_key = key(item.from_namespace, item.from_object)
        target_key = key(item.to_namespace, item.to_object)
        source, target = known.get(source_key), known.get(target_key)
        if (
            source is None or target is None
            or len(item.from_fields) != len(item.to_fields)
            or any(name.casefold() not in source for name in item.from_fields)
            or any(name.casefold() not in target for name in item.to_fields)
        ):
            continue
        relationship = CatalogRelationship(
            item.name, *names[source_key],
            tuple(source[name.casefold()] for name in item.from_fields), *names[target_key],
            tuple(target[name.casefold()] for name in item.to_fields),
        )
        result.setdefault((*names[source_key], item.name), relationship)
    return list(result.values())

