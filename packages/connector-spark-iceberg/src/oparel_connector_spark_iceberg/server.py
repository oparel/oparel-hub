"""MCP server entrypoint (`oparel.source-mcp.v1`) for the spark_iceberg connector."""

from __future__ import annotations

import tomllib
from collections.abc import Sequence
from pathlib import Path

from oparel.connectors.contracts import ConnectorManifest
from oparel.connectors.mcp_runtime import serve_connector_cli

from oparel_connector_spark_iceberg.connector import create_connector

_MANIFEST_PATH = Path(__file__).resolve().parent / "manifest.toml"


def _load_local_manifest() -> ConnectorManifest:
    with _MANIFEST_PATH.open("rb") as handle:
        return ConnectorManifest.from_mapping(tomllib.load(handle))


def main(argv: Sequence[str] | None = None) -> None:
    connector = create_connector(_load_local_manifest())
    serve_connector_cli(connector, argv)


if __name__ == "__main__":
    main()
