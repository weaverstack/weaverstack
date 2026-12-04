"""Migration: recognise Python signatures recorded before 0.12. Delete after 0.12.0.

Before 0.12, a Python document's signature also covered every in-item ``lib/``
module it statically imported, so editing one helper changed every importer's
signature. A document now signs its own file, and each helper is a runtime
artefact signed by its own bytes. A changed helper still rebuilds every object
that imports it, directly or through other helpers, and what reads them: Build
selection makes each importer an impact root
(:func:`weaver.build_bundle.incremental.helper_reach`), and ``no_impact``
naming the helper cuts it.

A catalogue built earlier still holds the combined value, in Registry, the
dictionaries, TestDictionary and Dependency. Build computes that value from the
source as it stands: a stored signature equal to it describes unchanged source,
so Build rewrites it to the current signature in the catalogue upgrade, before
it plans, and plans against the rewritten rows. A stored value matching neither
form is a real change. A helper edited since the last Build therefore rebuilds
its importers once: their stored values match neither form, and the helper's
own Registry row differs from its bytes.

Recognising the form, not a version number, also upgrades a catalogue mirrored
from an older Weaver, whose rows a fork copies as they were.
"""

from __future__ import annotations

import hashlib
from typing import Iterable, Mapping

from ..catalogue.render import (
    NOW,
    VALUES_ROWS,
    InstallationScope,
    InstallationScopes,
)
from ..catalogue.state import Catalogue
from ..catalogue.tables import AUDIT_UPDATE_COLUMN, PROJECTED_TABLES, SIGNATURE
from ..catalogue.tsql import identifier, literal, qualified_name
from ..declaration.model import WeaverDocumentId, WeaverItemId, WeaverRepository
from ..declaration.source import PYTHON, content_hash
from ..signatures import implementation_signature


def legacy_python_signatures(
    repository: WeaverRepository,
) -> dict[WeaverDocumentId, str]:
    """Each Python document's pre-0.12 signature, where it differs from today's.

    That is its own file and the transitive closure of the in-item ``lib/``
    modules it imports, found statically. A document importing no helper signed
    its own file then too, so it is absent.
    """

    from ..declaration.helpers import module_path

    files = repository.support_file_contents
    found = repository.helper_imports
    legacy = {}
    for identity, source in repository.source_documents.items():
        if source.language != PYTHON:
            continue
        reached = found.closure(identity)
        if not reached:
            continue
        prefix = f"{identity.item}/"
        digest = hashlib.sha256()
        entries = [(source.relative_path, source.source_hash)] + [
            (
                prefix + module_path(module),
                content_hash(files[prefix + module_path(module)]),
            )
            for module in reached
        ]
        for relative, signature in entries:
            digest.update(relative.encode("utf-8"))
            digest.update(b"\0")
            digest.update(signature.encode("ascii"))
            digest.update(b"\n")
        legacy[identity] = digest.hexdigest()
    return legacy


def upgrade_legacy_signatures(
    catalogue: Catalogue,
    repository: WeaverRepository,
    *,
    items: Iterable[WeaverItemId],
) -> tuple[Catalogue, tuple[str, ...]]:
    """Rewrite these items' pre-0.12 Python signatures to today's.

    Returns the catalogue as the statements leave it, so planning compares
    against current signatures, and the ``UPDATE`` statements that rewrite each
    table holding any. They change only rows still holding an old value. A signature is a
    SHA-256 of the document's path and content, so a value identifies its row.
    """

    items = set(items)
    current: dict[str, str] = {}
    for identity, signature in legacy_python_signatures(repository).items():
        if identity.item not in items:
            continue
        source = repository.source_documents[identity]
        # The dictionaries and Registry hold the physical signature; TestDictionary
        # and Dependency hold the source signature.
        physical = implementation_signature(signature, source.implementation_version)
        current[signature] = source.source_hash
        current[physical] = source.physical_signature
    if not current:
        return catalogue, ()

    projected = {table.name for table in PROJECTED_TABLES}
    rows = {}
    rewritten: dict[str, dict[str, set[WeaverItemId]]] = {}
    for item, tables in catalogue.rows.items():
        if item not in items:
            rows[item] = tables
            continue
        rows[item] = {
            name: tuple(
                _rewritten(row, current, rewritten.setdefault(name, {}), item)
                for row in table_rows
            )
            if name in projected
            else table_rows
            for name, table_rows in tables.items()
        }
    statements = tuple(
        statement
        for table in PROJECTED_TABLES
        if rewritten.get(table.name)
        for statement in _updates(table, rewritten[table.name], current)
    )
    if not statements:
        return catalogue, ()
    return catalogue.with_rows(rows), statements


def _rewritten(row, current, found, item):
    old = row.get(SIGNATURE)
    if old not in current:
        return row
    found.setdefault(old, set()).add(item)
    return {**row, SIGNATURE: current[old]}


def _updates(table, found: Mapping[str, set[WeaverItemId]], current):
    signature = identifier(table.public_name_of(SIGNATURE))
    updated = identifier(table.public_name_of(AUDIT_UPDATE_COLUMN))
    items = sorted({item for held in found.values() for item in held}, key=str)
    scopes = InstallationScopes(
        tuple(InstallationScope(item.item_type, item.item_name) for item in items)
    )
    old = sorted(found)
    # T-SQL limits a table value constructor to 1,000 rows.
    for start in range(0, len(old), VALUES_ROWS):
        values = ",\n       ".join(
            f"({literal(value)}, {literal(current[value])})"
            for value in old[start : start + VALUES_ROWS]
        )
        yield (
            f"UPDATE [t] SET [t].{signature} = [m].[New], [t].{updated} = {NOW}\n"
            f"FROM {qualified_name(table)} AS [t]\n"
            f"JOIN (VALUES {values}) AS [m] ([Old], [New])\n"
            f"  ON [t].{signature} = [m].[Old]\n"
            f"WHERE {scopes.predicate_for('[t]')};"
        )


__all__ = ["legacy_python_signatures", "upgrade_legacy_signatures"]
