"""Read-only metadata connector for a folder of exported SQL files."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import url2pathname

from oparel.connectors.contracts import (
    CatalogRequest,
    CatalogResult,
    ConnectorFailure,
    ConnectorManifest,
    ProbeRequest,
    ProbeResult,
    SampleRequest,
    SampleResult,
)

from oparel_connector_sqlfiles.catalog import (
    CONNECTOR,
    SOURCE_TYPE,
    build_catalogs,
    select_namespace,
)
from oparel_connector_sqlfiles.export import ExportError, read_export
from oparel_connector_sqlfiles.model import DatabaseExport

_OPTIONS = {"layout": ("auto", "folders"), "stubs": ("on", "off")}


@dataclass(frozen=True, slots=True)
class ExportLocation:
    root: Path
    layout: str = "auto"
    stubs: bool = True
    # The database of files that do not name one with `USE`.
    database: str | None = None

    @property
    def url(self) -> str:
        options = {"layout": self.layout, "stubs": "on" if self.stubs else "off"}
        if self.database is not None:
            options["database"] = self.database
        return f"{self.root.as_uri()}?{urlencode(options)}"


def parse_location(url: str) -> ExportLocation:
    parts = urlsplit(url)
    if parts.scheme not in {"file", "sqlfiles"} or parts.netloc not in {"", "localhost"}:
        raise ConnectorFailure(
            "unsupported_url", "Name the export folder as file:///absolute/folder.",
        )
    options = {name: values[-1] for name, values in parse_qs(parts.query).items()}
    database = options.pop("database", None)
    for name, value in options.items():
        if value not in _OPTIONS.get(name, ()):
            raise ConnectorFailure("invalid_config", f"Unsupported option in the URL: {name}")
    root = Path(url2pathname(parts.path))
    if not root.is_absolute() or not root.is_dir():
        raise ConnectorFailure("invalid_target", "Select an existing absolute export folder.")
    return ExportLocation(
        root, options.get("layout", "auto"), options.get("stubs", "on") == "on", database,
    )


class SqlFilesConnector:
    def __init__(self, manifest: ConnectorManifest) -> None:
        self.manifest = manifest

    def probe(self, request: ProbeRequest) -> ProbeResult:
        _databases, database = _select(parse_location(request.url), request.database)
        return ProbeResult(
            CONNECTOR, SOURCE_TYPE, None, database.name, None, None,
            f"{len(database.files)} SQL files", self.manifest.capabilities,
        )

    def discover_catalog(self, request: CatalogRequest) -> CatalogResult:
        location = parse_location(request.url)
        databases, database = _select(location, request.database)
        result = build_catalogs(databases, stubs=location.stubs)[database.name].result
        return select_namespace(result, request.namespace) if request.namespace else result

    def sample_rows(self, request: SampleRequest) -> SampleResult:
        raise ConnectorFailure("unsupported_capability", "SQL files contain no rows.")


def _select(
    location: ExportLocation, name: str | None,
) -> tuple[list[DatabaseExport], DatabaseExport]:
    """Every database of the export and the wanted one."""
    found = _found(location, location.database)
    if name is not None and name.casefold() not in found and location.database is None:
        # No file says which database it belongs to, so the caller's name is the answer.
        found = _found(location, name)
    if name is not None:
        if name.casefold() not in found:
            raise ConnectorFailure(
                "invalid_scope", f"The export contains no objects of database {name}.",
            )
        return list(found.values()), found[name.casefold()]
    if len(found) != 1:
        names = ", ".join(sorted(item.name for item in found.values())) or "none"
        raise ConnectorFailure(
            "database_required", f"Select one database of this export: {names}.",
        )
    return list(found.values()), next(iter(found.values()))


def _found(location: ExportLocation, fallback: str | None) -> dict[str, DatabaseExport]:
    try:
        databases = read_export(location.root, database=fallback, layout=location.layout)
    except ExportError as exc:
        raise ConnectorFailure("invalid_target", str(exc)) from exc
    return {key.casefold(): value for key, value in databases.items() if value.files}


def create_connector(manifest: ConnectorManifest) -> SqlFilesConnector:
    return SqlFilesConnector(manifest)
