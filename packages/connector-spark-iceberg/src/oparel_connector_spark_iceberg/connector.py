"""Read-only Spark / Apache Iceberg Lakehouse connector (`oparel.source-mcp.v1`).

Supports two read-only URL modes:
1. PostgreSQL Iceberg JDBC/SQL Catalog (`postgresql://...` pointing at `iceberg_catalog`):
   Queries `iceberg_tables` read-only and reads each table's `metadata_location` JSON file.
2. Direct local Iceberg warehouse directory (`file:///path/to/iceberg` or plain directory path):
   Scans `<warehouse>/<namespace>/<table>/metadata/*.metadata.json` with zero database dependencies.

Stage 1 (`observe_metadata`) reads only Iceberg `metadata.json` snapshot summaries
(`total-records`, `total-files-size`, `current-snapshot-id`, `timestamp-ms`) — zero data scan!
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from oparel.connectors.contracts import (
    CatalogField,
    CatalogObject,
    CatalogRequest,
    CatalogResult,
    ConnectorFailure,
    ConnectorManifest,
    ProbeRequest,
    ProbeResult,
    SampleRequest,
    SampleResult,
)
from oparel.connectors.observe_contracts import (
    ObjectMetadataSnapshot,
    ObserveMetadataRequest,
    ObserveMetadataResult,
)

_ICEBERG_TO_SPARK_TYPE = {
    "boolean": "boolean",
    "int": "int",
    "long": "bigint",
    "float": "float",
    "double": "double",
    "date": "date",
    "time": "time",
    "timestamp": "timestamp",
    "timestamptz": "timestamp",
    "string": "string",
    "uuid": "string",
    "binary": "binary",
}


@dataclass(frozen=True, slots=True)
class _IcebergTableEntry:
    catalog_name: str
    namespace: str
    table_name: str
    metadata_path: Path


class SparkIcebergConnector:
    def __init__(self, manifest: ConnectorManifest) -> None:
        self.manifest = manifest

    def probe(self, request: ProbeRequest) -> ProbeResult:
        entries, mode, catalog_name = _list_iceberg_tables(request.url, request.database)
        return ProbeResult(
            connector=self.manifest.name,
            source_type=self.manifest.source_type,
            server_name=None,
            database_name=request.database or catalog_name,
            product_version="1.7",
            product_level=f"iceberg-{mode}",
            edition=f"Apache Spark / Iceberg ({len(entries)} tables)",
            capabilities=self.manifest.capabilities,
        )

    def discover_catalog(self, request: CatalogRequest) -> CatalogResult:
        entries, _mode, catalog_name = _list_iceberg_tables(request.url, request.database)
        ns_filter = request.namespace.casefold() if request.namespace else None

        objects: list[CatalogObject] = []
        for entry in entries:
            if ns_filter and entry.namespace.casefold() != ns_filter:
                continue
            meta = _read_metadata_json(entry.metadata_path)
            fields = _extract_fields(meta)
            desc = _table_description(meta)
            objects.append(
                CatalogObject(
                    namespace=entry.namespace,
                    name=entry.table_name,
                    kind="table",
                    description=desc,
                    fields=fields,
                    primary_key=(),
                )
            )

        return CatalogResult(
            connector=self.manifest.name,
            source_type=self.manifest.source_type,
            catalog=request.database or catalog_name,
            dialect=self.manifest.dialect,
            objects=tuple(objects),
            relationships=(),
        )

    def sample_rows(self, request: SampleRequest) -> SampleResult:
        raise ConnectorFailure(
            "unsupported_capability",
            "The spark_iceberg connector is metadata-only and does not expose sample_rows.",
        )

    def observe_metadata(self, request: ObserveMetadataRequest) -> ObserveMetadataResult:
        """Stage 1 zero-scan metadata pulse directly from Iceberg metadata.json snapshots."""
        started = time.perf_counter()
        entries, _mode, catalog_name = _list_iceberg_tables(request.url, request.database)
        by_key = {(e.namespace.casefold(), e.table_name.casefold()): e for e in entries}
        snapshots: list[ObjectMetadataSnapshot] = []
        for ref in request.objects:
            entry = by_key.get((ref.namespace.casefold(), ref.object_name.casefold()))
            if entry is None or not entry.metadata_path.is_file():
                snapshots.append(
                    ObjectMetadataSnapshot(
                        namespace=ref.namespace,
                        object_name=ref.object_name,
                        kind="table",
                        row_count=None,
                        byte_size=None,
                        version_token=None,
                        last_modified_at=None,
                        origin="catalog_stats",
                        is_estimate=False,
                        note="table_not_found",
                    )
                )
                continue
            try:
                meta = _read_metadata_json(entry.metadata_path)
                row_count, byte_size, version_token, last_modified_at = _snapshot_stats(meta)
                fields = _extract_fields(meta)
                fp = _schema_fingerprint(fields)
                snapshots.append(
                    ObjectMetadataSnapshot(
                        namespace=ref.namespace,
                        object_name=ref.object_name,
                        kind="table",
                        row_count=row_count,
                        byte_size=byte_size,
                        version_token=version_token,
                        last_modified_at=last_modified_at,
                        origin="catalog_stats",
                        is_estimate=False,
                        schema_fingerprint=fp,
                    )
                )
            except Exception as exc:
                snapshots.append(
                    ObjectMetadataSnapshot(
                        namespace=ref.namespace,
                        object_name=ref.object_name,
                        kind="table",
                        row_count=None,
                        byte_size=None,
                        version_token=None,
                        last_modified_at=None,
                        origin="catalog_stats",
                        is_estimate=False,
                        note=f"error:{type(exc).__name__}",
                    )
                )
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return ObserveMetadataResult(
            connector=self.manifest.name,
            catalog=request.database or catalog_name,
            snapshots=tuple(snapshots),
            duration_ms=elapsed_ms,
        )


def _list_iceberg_tables(
    url: str,
    database: str | None,
) -> tuple[list[_IcebergTableEntry], str, str]:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme in {"postgresql", "postgres"}:
        return _list_from_postgres_catalog(url, database)
    warehouse = _resolve_local_path(url)
    return _list_from_warehouse_dir(warehouse, database)


def _list_from_postgres_catalog(
    url: str,
    database: str | None,
) -> tuple[list[_IcebergTableEntry], str, str]:
    try:
        import psycopg
    except ImportError as exc:
        raise ConnectorFailure(
            "missing_dependency",
            "PostgreSQL Iceberg catalog mode requires `psycopg`.",
        ) from exc
    try:
        with psycopg.connect(
            url, autocommit=True, options="-c default_transaction_read_only=on"
        ) as conn:
            rows = conn.execute(
                "SELECT catalog_name, table_namespace, table_name, metadata_location "
                "FROM iceberg_tables ORDER BY table_namespace, table_name"
            ).fetchall()
    except Exception as exc:
        raise ConnectorFailure(
            "catalog_connection_failed",
            f"Could not query PostgreSQL iceberg_tables catalog: {exc}",
        ) from exc

    entries: list[_IcebergTableEntry] = []
    catalog_name = database or "iceberg"
    for cat, ns, tbl, loc in rows:
        if database and cat and cat.casefold() != database.casefold():
            continue
        if cat:
            catalog_name = str(cat)
        meta_path = _resolve_local_path(str(loc))
        entries.append(
            _IcebergTableEntry(
                catalog_name=str(cat or catalog_name),
                namespace=str(ns),
                table_name=str(tbl),
                metadata_path=meta_path,
            )
        )
    return entries, "jdbc-catalog", catalog_name


def _list_from_warehouse_dir(
    warehouse: Path,
    database: str | None,
) -> tuple[list[_IcebergTableEntry], str, str]:
    if not warehouse.is_dir():
        raise ConnectorFailure(
            "warehouse_not_found",
            f"Iceberg warehouse directory does not exist: {warehouse}",
        )
    entries: list[_IcebergTableEntry] = []
    catalog_name = database or warehouse.name
    for ns_dir in sorted(warehouse.iterdir()):
        if not ns_dir.is_dir() or ns_dir.name.startswith("."):
            continue
        for tbl_dir in sorted(ns_dir.iterdir()):
            meta_dir = tbl_dir / "metadata"
            if not meta_dir.is_dir():
                continue
            candidates = sorted(
                meta_dir.glob("*.metadata.json"),
                key=lambda p: (p.stat().st_mtime_ns, p.name),
            )
            if not candidates:
                continue
            entries.append(
                _IcebergTableEntry(
                    catalog_name=catalog_name,
                    namespace=ns_dir.name,
                    table_name=tbl_dir.name,
                    metadata_path=candidates[-1],
                )
            )
    return entries, "warehouse-dir", catalog_name


def _resolve_local_path(raw: str) -> Path:
    parsed = urlsplit(raw)
    if parsed.scheme.lower() == "file":
        path_str = unquote(parsed.path)
        if parsed.netloc and parsed.netloc not in {"", "localhost"}:
            path_str = f"//{parsed.netloc}{path_str}"
        return Path(path_str)
    return Path(raw).expanduser()


def _read_metadata_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConnectorFailure("metadata_not_found", f"Iceberg metadata file not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConnectorFailure(
            "invalid_metadata", f"Could not parse Iceberg metadata: {path}"
        ) from exc
    if not isinstance(data, dict):
        raise ConnectorFailure(
            "invalid_metadata", f"Iceberg metadata root must be an object: {path}"
        )
    return data


def _extract_fields(meta: dict[str, Any]) -> tuple[CatalogField, ...]:
    current_id = meta.get("current-schema-id")
    schemas = meta.get("schemas") or []
    schema: dict[str, Any] | None = None
    for candidate in schemas:
        if isinstance(candidate, dict) and candidate.get("schema-id") == current_id:
            schema = candidate
            break
    if schema is None and schemas and isinstance(schemas[-1], dict):
        schema = schemas[-1]
    if schema is None and isinstance(meta.get("schema"), dict):
        schema = meta["schema"]
    if schema is None:
        return ()

    raw_fields = schema.get("fields") or []
    out: list[CatalogField] = []
    for idx, field in enumerate(raw_fields, start=1):
        if not isinstance(field, dict) or not field.get("name"):
            continue
        out.append(
            CatalogField(
                name=str(field["name"]),
                data_type=_format_iceberg_type(field.get("type")),
                nullable=not bool(field.get("required", False)),
                position=idx,
                is_primary_key=False,
                description=str(field["doc"]) if field.get("doc") else None,
            )
        )
    return tuple(out)


def _format_iceberg_type(raw: Any) -> str:
    if isinstance(raw, str):
        return _ICEBERG_TO_SPARK_TYPE.get(raw.lower(), raw)
    if isinstance(raw, dict):
        kind = str(raw.get("type", "struct")).lower()
        if kind == "list":
            return f"array<{_format_iceberg_type(raw.get('element'))}>"
        if kind == "map":
            k_type = _format_iceberg_type(raw.get("key"))
            v_type = _format_iceberg_type(raw.get("value"))
            return f"map<{k_type},{v_type}>"
        return kind
    return "string"


def _table_description(meta: dict[str, Any]) -> str | None:
    props = meta.get("properties")
    if isinstance(props, dict):
        comment = props.get("comment") or props.get("description")
        if comment:
            return str(comment)
    return None


def _snapshot_stats(
    meta: dict[str, Any],
) -> tuple[int | None, int | None, str | None, str | None]:
    current_snap_id = meta.get("current-snapshot-id")
    snapshots = meta.get("snapshots") or []
    snap: dict[str, Any] | None = None
    for candidate in snapshots:
        if isinstance(candidate, dict) and candidate.get("snapshot-id") == current_snap_id:
            snap = candidate
            break
    if snap is None and snapshots and isinstance(snapshots[-1], dict):
        snap = snapshots[-1]
    if snap is None:
        schema_id = meta.get("current-schema-id", 0)
        return None, None, f"schema:{schema_id}:empty", None

    summary = snap.get("summary") if isinstance(snap.get("summary"), dict) else {}
    row_count = _safe_int(summary.get("total-records"))
    byte_size = _safe_int(summary.get("total-files-size"))
    snap_id = snap.get("snapshot-id")
    schema_id = meta.get("current-schema-id", 0)
    version_token = f"snap:{snap_id}:schema:{schema_id}"
    ts_ms = _safe_int(snap.get("timestamp-ms"))
    last_modified_at = (
        datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
        if ts_ms is not None
        else None
    )
    return row_count, byte_size, version_token, last_modified_at


def _schema_fingerprint(fields: tuple[CatalogField, ...]) -> str:
    payload = "|".join(f"{f.name}:{f.data_type}:{'N' if f.nullable else 'R'}" for f in fields)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _safe_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def create_connector(manifest: ConnectorManifest) -> SparkIcebergConnector:
    return SparkIcebergConnector(manifest)
