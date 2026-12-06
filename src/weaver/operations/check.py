"""Source-only project checking."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..errors import CommandError
from ..locations import Location
from ..store import FilesystemStore


@dataclass(frozen=True)
class CheckResult:
    project_folder: str
    #: The parsed project, as `project_mapping` writes it.
    project: dict = field(default_factory=dict)


def check(project_folder=None) -> CheckResult:
    """Parse and validate a project folder without contacting Fabric."""

    from ..build_bundle.workflow import prepare_repository

    location = Location(str(Path.cwd() if project_folder is None else project_folder))
    if location.is_url:
        raise CommandError("check needs a local project folder")
    with prepare_repository(location, source_store=FilesystemStore()) as prepared:
        project = project_mapping(prepared.repository)
    return CheckResult(project_folder=location.value, project=project)


def project_mapping(repository) -> dict:
    """The parsed project as plain data, for tools that read a project without
    running it: each source document with its declaration and its SQL, and the
    resolved dependencies between documents.

    A SQL document's ``sql`` splits its body as the build does: ``setup`` are
    the statements that return no rows, and ``queries`` the ones that do. A
    Test's queries are its expected then its actual side, an Assumption's its
    violating rows, a Table's its rows and, for an incremental one, then the
    keys to delete, and a View's its one query. Other documents have no ``sql``.
    """

    documents = sorted(
        repository.source_documents.items(), key=lambda pair: str(pair[0])
    )
    return {
        "documents": [_document(str(ident), source) for ident, source in documents],
        "dependencies": sorted(
            (
                {
                    "consumer": str(edge.consumer),
                    "producer": str(edge.producer),
                    "reference": edge.reference,
                    "resolution": edge.resolution_kind,
                }
                for edge in repository.dependency_edges
            ),
            key=lambda edge: (edge["consumer"], edge["producer"], edge["reference"]),
        ),
    }


def _document(ident: str, source) -> dict:
    document = source.document
    return {
        "id": ident,
        "path": source.relative_path,
        "kind": document.kind,
        "language": source.language,
        "incremental": document.is_incremental,
        "schema": [
            {
                "name": column.name,
                "type": column.type,
                "not_null": column.not_null,
                "identity": column.is_identity,
            }
            for column in document.schema
        ],
        "primary_key": list(document.primary_key),
        "unique_keys": [list(key) for key in document.unique_keys],
        "foreign_keys": [
            {
                "columns": list(key.columns),
                "references": (
                    key.logical_reference.target
                    if key.logical_reference is not None
                    else key.reference.qualified
                ),
                "reference_columns": list(key.reference_columns),
            }
            for key in document.foreign_keys
        ],
        "not_null": list(document.declared_not_null),
        "identity": document.identity,
        "sql": _sql(source),
    }


def _sql(source) -> dict | None:
    from ..declaration.metadata import SPARK_SQL, SQL, VIEW

    if source.sql_body is None or source.language not in (SPARK_SQL, SQL):
        return None
    if source.kind == VIEW:
        # A View is one query, and may leave out its final ';'.
        from ..sql_statements import parse_statements

        return {
            "setup": [],
            "queries": [
                statement.text for statement in parse_statements(source.sql_body)
            ],
        }
    if source.language == SPARK_SQL:
        from ..declaration.spark_sql_program import parse_spark_sql_program as parse
    else:
        from ..declaration.tsql_program import parse_tsql_program as parse
    program = parse(source.sql_body, what=source.relative_path, error=CommandError)
    return {
        "setup": [statement.sql for statement in program.setup],
        "queries": [statement.sql for statement in program.queries],
    }
