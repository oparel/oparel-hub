"""`oparel-sqlfiles`: look into an export, or import it into a Oparel state directory."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from oparel.errors import OparelError

from oparel_connector_sqlfiles.activity import Activity
from oparel_connector_sqlfiles.connector import ExportLocation
from oparel_connector_sqlfiles.export import ExportError
from oparel_connector_sqlfiles.importer import (
    DatabaseReport,
    ExportReport,
    import_export,
    scan_export,
)

_SHOWN = 8


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    location = ExportLocation(
        arguments.folder.expanduser().resolve(), arguments.layout, not arguments.no_stubs,
        arguments.database,
    )
    try:
        if arguments.command == "scan":
            report = scan_export(location, active=arguments.active)
        else:
            report = import_export(
                location, state=arguments.state, prefix=arguments.prefix,
                replace=arguments.replace, active=getattr(arguments, "active", ()),
                schema=arguments.command != "lineage", lineage=arguments.command != "schema",
                progress=(
                    (lambda line: print(line, file=sys.stderr)) if arguments.verbose else None
                ),
            )
    except (ExportError, OparelError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if arguments.format == "json":
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render(report))
    return 0 if report.databases else 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="oparel-sqlfiles", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("scan", "Say what the files contain. Writes nothing."),
        ("schema", "Step 1: create or refresh one graph per database, without lineage."),
        ("lineage", "Step 2: analyze the code, all of it or only the active procedures."),
        ("import", "Both steps: every schema first, then the lineage."),
    ):
        command = commands.add_parser(name, help=text, description=text)
        command.add_argument("folder", type=Path, help="Folder with .sql files, read recursively.")
        command.add_argument(
            "--database", help="Database of files without USE. Default: the folder's name.",
        )
        command.add_argument(
            "--layout", choices=("auto", "folders"), default="auto",
            help="folders: the first folder level names the database.",
        )
        command.add_argument(
            "--no-stubs", action="store_true",
            help="Leave out tables that the code names but the export does not define.",
        )
        command.add_argument("--format", choices=("text", "json"), default="text")
        if name != "schema":
            command.add_argument(
                "--active", type=Path, action="append", default=[], metavar="PATH",
                help="File or folder that names the procedures in use: a list (.txt, .json) or "
                "scheduler files such as Airflow DAGs. Repeatable. Default: all procedures.",
            )
        if name != "scan":
            command.add_argument("--state", type=Path, default=Path(".oparel"))
            command.add_argument("--prefix", default="", help="Put before every graph name.")
            command.add_argument(
                "--replace", action="store_true",
                help="Take over a graph that was imported from another folder.",
            )
            command.add_argument("--verbose", action="store_true")
    return parser


def render(report: ExportReport) -> str:
    if not report.databases:
        return "No tables, views, procedures or functions found."
    parts = [_render_database(item) for item in report.databases]
    if report.activity is not None:
        parts.append(_render_activity(report.activity))
    return "\n\n".join(parts)


def _render_activity(activity: Activity) -> str:
    lines = [
        f"Active procedures  {activity.listed} named, {activity.called} more executed by them",
    ]
    for label, values in (
        ("named, but not in the export", activity.not_found),
        ("fits several procedures, all count", activity.several),
        ("name only known when the job runs", activity.computed),
    ):
        if values:
            lines.append(f"  {label}  {len(values)}: {_some(values)}")
    return "\n".join(lines)


def _render_database(item: DatabaseReport) -> str:
    lines = [
        f"{item.database}  ({item.files} files)",
        f"  schema   {item.tables} tables, {item.views} views, {item.table_functions} table "
        f"functions, {item.foreign_keys} foreign keys",
        f"  code     {item.procedures} procedures, {item.scalar_functions} scalar functions, "
        f"{item.triggers} triggers, {item.synonyms} synonyms, {item.writes} writes",
    ]
    if item.active is not None:
        lines.append(f"  active   {item.active} of {item.procedures} procedures")
    if item.graph and item.graph_status:
        lines.append(f"  graph    {item.graph} ({item.graph_status})")
    if item.lineage:
        lines.append(f"  lineage  {item.lineage}: {item.analyzed} definitions analyzed now")
    if item.columns or item.columns_open:
        lines.append(
            f"  columns  {item.columns} followed"
            + (
                f", {len(item.columns_open)} places lead only to a whole table"
                if item.columns_open else ""
            )
        )
    if item.unresolved:
        lines.append(f"  not analyzed  {_some(item.unresolved)}")
    for label, values in (
        ("tables not in the export", item.not_exported),
        ("code not in the export", item.code_not_exported),
        ("in other databases", item.elsewhere),
    ):
        if values:
            lines.append(f"  {label}  {len(values)}: {_some(values)}")
    counts = Counter(problem.code for problem in item.problems)
    if counts:
        lines.append("  open points")
        for code, count in counts.most_common():
            example = next(problem for problem in item.problems if problem.code == code)
            place = f"{example.file}:{example.line}" if example.line else example.file or ""
            lines.append(f"    {count:>4}  {code}  e.g. {place}  {example.message}")
    if item.report_path:
        lines.append(f"  details  {item.report_path}")
    return "\n".join(lines)


def _some(values: Sequence[str]) -> str:
    more = f" and {len(values) - _SHOWN} more" if len(values) > _SHOWN else ""
    return ", ".join(values[:_SHOWN]) + more


if __name__ == "__main__":
    raise SystemExit(main())
