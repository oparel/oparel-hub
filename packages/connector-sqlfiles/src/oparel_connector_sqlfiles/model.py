"""What an export contains, independent of the SQL dialect that wrote it."""

from __future__ import annotations

from dataclasses import dataclass, field

UNKNOWN_TYPE = "unknown"


@dataclass(frozen=True, slots=True)
class Column:
    name: str
    data_type: str = UNKNOWN_TYPE
    nullable: bool = True
    # The engine fills it: `INSERT INTO t SELECT ...` without a column list leaves it out.
    skipped: bool = False
    # `SELECT *` leaves it out.
    hidden: bool = False
    # The columns of the same table a computed column is made of.
    uses: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ForeignKey:
    name: str | None
    columns: tuple[str, ...]
    table: tuple[str, ...]
    table_columns: tuple[str, ...]


@dataclass(slots=True)
class Table:
    schema: str
    name: str
    file: str
    line: int
    columns: list[Column] = field(default_factory=list)
    primary_key: tuple[str, ...] = ()
    foreign_keys: list[ForeignKey] = field(default_factory=list)


@dataclass(slots=True)
class Module:
    """Stored code. `content` keeps the text; evidence lines count from its first line."""

    kind: str
    schema: str
    name: str
    file: str
    line: int
    content: str
    source_reference: str
    signature: str = ""

    @property
    def label(self) -> str:
        return f"{self.schema}.{self.name}"


@dataclass(frozen=True, slots=True)
class Synonym:
    schema: str
    name: str
    target: tuple[str, ...]
    file: str
    line: int
    content: str


@dataclass(frozen=True, slots=True)
class Problem:
    """A gap in the result, said plainly: where it is and what is missing because of it."""

    code: str
    subject: str
    message: str
    file: str | None = None
    line: int | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "file": self.file,
            "line": self.line,
            "message": self.message,
            "subject": self.subject,
        }


@dataclass(slots=True)
class DatabaseExport:
    name: str
    tables: dict[tuple[str, str], Table] = field(default_factory=dict)
    modules: dict[tuple[str, str], Module] = field(default_factory=dict)
    synonyms: dict[tuple[str, str], Synonym] = field(default_factory=dict)
    # (schema, object, column or "") -> (priority, text)
    descriptions: dict[tuple[str, str, str], tuple[int, str]] = field(default_factory=dict)
    problems: list[Problem] = field(default_factory=list)
    files: set[str] = field(default_factory=set)


def key(schema: str, name: str) -> tuple[str, str]:
    """SQL Server compares names without case in its usual collations."""
    return schema.casefold(), name.casefold()
