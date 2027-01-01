"""The export's stored code as Oparel's canonical lineage input."""

from __future__ import annotations

from typing import Any

from oparel_connector_sqlfiles.catalog import DIALECT, ParsedModule
from oparel_connector_sqlfiles.model import DatabaseExport
from oparel_connector_sqlfiles.modules import PROCEDURE, SCALAR_FUNCTION, TRIGGER

INPUT_VERSION = "oparel.lineage-input.v0.2"


def lineage_input(
    database: DatabaseExport, parsed: list[ParsedModule], *, reference: str,
) -> dict[str, Any] | None:
    """One definition per procedure, function, view, trigger and synonym, or None without code."""
    definitions: list[dict[str, str]] = []
    materializations: list[dict[str, str]] = []
    for item in parsed:
        module = item.module
        definition = _definition(
            database.name, module.kind, module.schema, module.name, module.content,
            module.source_reference,
        )
        definitions.append(definition)
        if module.kind not in {PROCEDURE, SCALAR_FUNCTION, TRIGGER}:
            materializations.append(_materialization(definition, module.label))
    for synonym in database.synonyms.values():
        definition = _definition(
            database.name, "synonym", synonym.schema, synonym.name, synonym.content,
            f"{synonym.file}#L{synonym.line}",
        )
        definitions.append(definition)
        materializations.append(_materialization(definition, f"{synonym.schema}.{synonym.name}"))
    if not definitions:
        return None
    definitions.sort(key=lambda item: item["external_id"].casefold())
    return {
        "definitions": definitions,
        "format_version": INPUT_VERSION,
        "materializations": materializations,
        "observations": [],
        "source": {"kind": "sqlfiles", "name": database.name, "reference": reference},
        "workflow": {
            "external_id": f"sqlfiles:{database.name}",
            "name": database.name,
            # Files say nothing about the order in which jobs run the code.
            "steps": [
                {
                    "definition_id": item["external_id"],
                    "depends_on": [],
                    "external_id": item["external_id"],
                    "name": item["name"],
                }
                for item in definitions
            ],
        },
    }


def _definition(
    database: str, kind: str, schema: str, name: str, content: str, reference: str,
) -> dict[str, str]:
    # A view and the code behind it are two things: the object is a node in the graph, the code
    # fills it. The suffix keeps references to the object from ending at the code.
    suffix = "" if kind in {PROCEDURE, SCALAR_FUNCTION, TRIGGER} else f" ({kind})"
    return {
        "content": content,
        "external_id": f"{kind}:{database}.{schema}.{name}",
        "kind": "procedure" if kind in {PROCEDURE, TRIGGER} else "query",
        "language": DIALECT,
        "name": f"{schema}.{name}{suffix}",
        "qualified_name": f"{database}.{schema}.{name}{suffix}",
        "source_reference": reference,
    }


def _materialization(definition: dict[str, str], target: str) -> dict[str, str]:
    return {
        "definition_id": definition["external_id"],
        "mode": "view",
        "source_reference": definition["source_reference"],
        "target": target,
    }
