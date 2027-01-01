"""What each analysis relied on outside its own code.

`INSERT t SELECT * FROM s` means something else once `s` has other columns, although the code is
the same. The importer therefore stores every answer the analyzer got about the rest of the
export, and repeats the analysis of a definition when one of them changes.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from pathlib import Path

from oparel.lineage.analyzers import StaticLineageAnalysisResult
from oparel.lineage.source import SourceDefinition

from oparel_connector_sqlfiles.analyzer import ADAPTER_VERSION, TsqlLineageAnalyzer
from oparel_connector_sqlfiles.column_flow import Returned
from oparel_connector_sqlfiles.columns import Lookup
from oparel_connector_sqlfiles.model import Column
from oparel_connector_sqlfiles.references import ScalarTest

Facts = dict[str, dict[str, str]]  # definition -> question -> digest of the answer


class RecordingAnalyzer(TsqlLineageAnalyzer):
    """The T-SQL analyzer with the knowledge of a whole export."""

    def __init__(
        self, is_scalar_function: ScalarTest, lookup: Lookup, returned: Returned,
    ) -> None:
        self.facts: Facts = {}
        self._asked: dict[str, str] = {}
        self._digests: dict[str, str] = {}
        self._answers = {
            "columns": lookup, "returned": returned, "scalar": is_scalar_function,
        }

        def columns_of(parts: tuple[str, ...]) -> list[Column] | None:
            self._note("columns", parts)
            return lookup(parts)

        def returned_by(parts: tuple[str, ...]) -> list[str] | None:
            self._note("returned", parts)
            return returned(parts)

        def is_scalar(parts: tuple[str, ...]) -> bool | None:
            self._note("scalar", parts)
            return is_scalar_function(parts)

        super().__init__(is_scalar, columns_of, returned_by)

    def analyze(
        self, definition: SourceDefinition, *, dialect: str | None = None,
    ) -> StaticLineageAnalysisResult:
        self._asked = self.facts[definition.external_id] = {}
        return super().analyze(definition, dialect=dialect)

    def outdated(self, definitions: Iterable[str], stored: Facts) -> set[str]:
        """Definitions without stored facts, and those that would get another answer now."""
        return {
            name for name in definitions
            if name not in stored or any(
                self._digest(question) != digest for question, digest in stored[name].items()
            )
        }

    def _note(self, kind: str, parts: tuple[str, ...]) -> None:
        question = json.dumps([kind, *(item.casefold() for item in parts)], ensure_ascii=False)
        self._asked[question] = self._digest(question)

    def _digest(self, question: str) -> str:
        if question not in self._digests:
            kind, *parts = json.loads(question)
            self._digests[question] = _digest(self._answers[kind](tuple(parts)))
        return self._digests[question]


def load_facts(path: Path) -> Facts:
    """Nothing for an import by another version, so that every analysis is repeated once."""
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["definitions"] if data["analyzer"] == ADAPTER_VERSION else {}


def save_facts(path: Path, facts: Facts) -> None:
    path.write_text(
        json.dumps({"analyzer": ADAPTER_VERSION, "definitions": facts}, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _digest(answer: object) -> str:
    if isinstance(answer, list):
        # The type of a column has no part in where its values come from.
        answer = [
            [item.name, item.skipped, item.hidden, item.uses] if isinstance(item, Column)
            else item for item in answer
        ]
    return hashlib.sha256(json.dumps(answer).encode()).hexdigest()[:16]
