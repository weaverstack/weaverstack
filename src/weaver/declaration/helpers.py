"""Which in-item ``lib/`` helpers each Python file imports, found statically.

A helper is a ``.py`` file under a Lakehouse item's ``lib/``, deployed beside
the item's modules so that ``lib`` is a top-level package at run time. A
document or another helper imports it as ``lib.dates``, ``from lib import
dates``, ``from lib.dates import parse`` or, inside ``lib/``, relatively.

Imports are read with the scanner documents use: every ``import`` and ``from``
statement anywhere in the file, inside functions, ``try`` blocks and ``if
TYPE_CHECKING:`` included, and nothing in a comment or a string. A helper is
parsed, never imported, and one that cannot be parsed imports nothing. Only
helpers of the importer's own item count: an absolute ``import dates`` names a
top-level module, never ``lib/dates.py``. A project holds no ``__init__.py``
under ``lib/``, so a package import runs no helper code of its own.

Build selection walks these imports backwards from a changed helper to the
documents that run it, and the signature upgrade in
:mod:`weaver.build_bundle.legacy_signatures` walks them forwards to recompute
what 0.11 recorded.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Iterable, Mapping

from .dependencies import PythonImport
from .model import WeaverDocumentId, WeaverItemId, WeaverRepository

#: A module's dotted path beneath the runtime import root: ``("lib", "dates")``.
Module = tuple[str, ...]

HELPER_DIRECTORY = "lib"


def helper_module(relative: str) -> Module | None:
    """``Lakehouse/Sales/lib/pkg/dates.py`` -> ``("lib", "pkg", "dates")``.

    ``None`` for a path that is not a Python file under an item's ``lib/``.
    """

    parts = relative.split("/")
    if len(parts) < 4 or parts[2] != HELPER_DIRECTORY or not relative.endswith(".py"):
        return None
    return module_of(relative)


def module_of(relative: str) -> Module:
    """The module a file under an item is imported as, item prefix removed."""

    parts = relative.split("/")[2:]
    return tuple(parts[:-1] + [parts[-1][:-3]])


def module_path(module: Module) -> str:
    """``("lib", "pkg", "dates")`` -> ``lib/pkg/dates.py``, within its item."""

    return "/".join(module) + ".py"


def helper_targets(
    imports: Iterable[PythonImport], current: Module, available
) -> tuple[Module, ...]:
    """The helpers in ``available`` that ``imports``, written in ``current``, name.

    ``from lib import dates`` names ``lib.dates`` as a module; ``from
    lib.dates import parse`` names ``lib.dates``. A relative import resolves
    from ``current``'s package and names nothing above the item.
    """

    found: set[Module] = set()
    package = current[:-1]
    for imported in imports:
        module = tuple(imported.module.split(".")) if imported.module else ()
        if imported.level:
            parents = imported.level - 1
            if parents > len(package):
                continue
            base = package[: len(package) - parents] + module
        else:
            base = module
        if base in available:
            found.add(base)
        for name in imported.names:
            candidate = base + tuple(name.split("."))
            if candidate in available:
                found.add(candidate)
    return tuple(sorted(found))


@dataclass(frozen=True)
class HelperImports:
    """Each item's helpers and what every Python file there imports.

    ``helpers`` maps each item's helper modules to their paths. ``imports``
    holds each helper's imports by path, and ``documents`` each Python
    document's path and imports.
    """

    helpers: Mapping[WeaverItemId, Mapping[Module, str]]
    imports: Mapping[str, tuple[PythonImport, ...]]
    documents: Mapping[WeaverDocumentId, tuple[str, tuple[PythonImport, ...]]]

    @classmethod
    def of(cls, repository: WeaverRepository) -> "HelperImports":
        from .source import PYTHON, _python_imports

        files = repository.support_file_contents
        helpers: dict[WeaverItemId, dict[Module, str]] = {}
        imports: dict[str, tuple[PythonImport, ...]] = {}
        for relative in sorted(files):
            module = helper_module(relative)
            if module is None:
                continue
            parts = relative.split("/")
            helpers.setdefault(WeaverItemId(parts[0], parts[1]), {})[module] = relative
            try:
                parsed = ast.parse(files[relative].decode("utf-8-sig"))
            except (UnicodeDecodeError, SyntaxError, ValueError):
                imports[relative] = ()
            else:
                imports[relative] = _python_imports(parsed)
        documents = {
            identity: (source.relative_path, tuple(source.python_imports))
            for identity, source in repository.source_documents.items()
            if source.language == PYTHON
        }
        return cls(helpers=helpers, imports=imports, documents=documents)

    def closure(self, identity: WeaverDocumentId) -> tuple[Module, ...]:
        """Every helper ``identity`` runs: what it imports, and their imports."""

        relative, imports = self.documents[identity]
        available = self.helpers.get(identity.item, {})
        pending = list(helper_targets(imports, module_of(relative), available))
        reached: set[Module] = set()
        while pending:
            helper = pending.pop()
            if helper in reached:
                continue
            reached.add(helper)
            pending.extend(
                helper_targets(self.imports[available[helper]], helper, available)
            )
        return tuple(sorted(reached))

    def imported_by(
        self, item: WeaverItemId, *, removed: Iterable[Module] = ()
    ) -> dict[Module, tuple[Module | WeaverDocumentId, ...]]:
        """Who imports each helper of ``item`` directly: helpers and documents.

        ``removed`` are helpers the item no longer holds. A file that still
        imports one is listed as its importer, since what it runs has changed.
        """

        available = self.helpers.get(item, {})
        known = set(available) | set(removed)
        found: dict[Module, set[Module | WeaverDocumentId]] = {}
        for module, relative in available.items():
            for target in helper_targets(self.imports[relative], module, known):
                found.setdefault(target, set()).add(module)
        for identity, (relative, imports) in self.documents.items():
            if identity.item != item:
                continue
            for target in helper_targets(imports, module_of(relative), known):
                found.setdefault(target, set()).add(identity)
        return {
            target: tuple(sorted(importers, key=_order))
            for target, importers in found.items()
        }


def _order(value) -> tuple[int, str]:
    if isinstance(value, tuple):
        return (0, module_path(value))
    return (1, str(value))


__all__ = [
    "HELPER_DIRECTORY",
    "HelperImports",
    "Module",
    "helper_module",
    "helper_targets",
    "module_of",
    "module_path",
]
