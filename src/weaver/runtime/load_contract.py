"""Load metadata parsed from a declaration or installed module."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from ..declaration.metadata import (
    AUDIT_DELETE,
    AUDIT_INSERT,
    AUDIT_UPDATE,
    DEFAULT_DELETE_THRESHOLD,
    DEFAULT_REJECT_THRESHOLD,
    DEFAULT_STABILITY_ROWS,
    DEFAULT_UPDATE_THRESHOLD,
    FOLDER,
    PYTHON,
    TABLE,
    ObjectId,
    SesDocument,
    audit_column_name,
    parse_document,
)
from ..errors import LoadError


@dataclass(frozen=True)
class LoadContract:
    object_id: ObjectId
    primary_key: tuple[str, ...] = ()
    #: The declared unique keys, in declaration order, each a column tuple. Order
    #: matters: a row rejected by an earlier key does not choose the survivor of a
    #: later one, so the sequence is part of what the load means.
    unique_keys: tuple[tuple[str, ...], ...] = ()
    #: Declared non-null columns, excluding the separately validated primary key.
    not_null_columns: tuple[str, ...] = ()
    comparison_columns: tuple[str, ...] = ()
    #: Declared Comparison exclusions. Already applied to ``comparison_columns``
    #: when the schema is declared; the load applies them to the target's own
    #: columns when it is not.
    comparison_exclusions: tuple[str, ...] = ()
    identity_column: str | None = None
    incremental: bool = False
    #: Load the target only when it is empty.
    static: bool = False
    #: Whether the load keeps the row it replaces or removes, ended. Every
    #: comparison with the target then reads its current rows only.
    tracked: bool = False
    delete_threshold: int = DEFAULT_DELETE_THRESHOLD
    update_threshold: int = DEFAULT_UPDATE_THRESHOLD
    stability_rows: int = DEFAULT_STABILITY_ROWS
    #: The largest percentage of staged rows a load may reject and still publish.
    reject_threshold: int = DEFAULT_REJECT_THRESHOLD

    @property
    def qualified(self) -> str:
        return self.object_id.qualified

    @property
    def replaces_wholesale(self) -> bool:
        return not self.primary_key and not self.incremental

    @property
    def appends_only(self) -> bool:
        """Whether validated staging is inserted without target reconciliation."""
        return not self.primary_key and self.incremental

    @property
    def deletes_absent_rows(self) -> bool:
        return bool(self.primary_key) and not self.incremental

    @property
    def checks_merge_uniqueness(self) -> bool:
        """Whether partial changes must be checked against retained target rows."""
        return bool(self.primary_key) and self.incremental and bool(self.unique_keys)

    def may_breach(self, *, deleting: int, updating: int) -> bool:
        """Whether either count can breach at the smallest guarded target size."""
        if self.replaces_wholesale:
            return False
        return (
            deleting * 100 > self.delete_threshold * self.stability_rows
            or updating * 100 > self.update_threshold * self.stability_rows
        )

    def breaches(self, *, target_rows: int, deleting: int, updating: int) -> str | None:
        # Stability thresholds do not apply to empty, small, or replacement loads.
        if (
            self.replaces_wholesale
            or target_rows == 0
            or target_rows < self.stability_rows
        ):
            return None
        for count, limit, what in (
            (deleting, self.delete_threshold, "delete"),
            (updating, self.update_threshold, "update"),
        ):
            percentage = count * 100 / target_rows
            if percentage > limit:
                return (
                    f"{what} of {count} rows is {percentage:.1f}% of {target_rows}, "
                    f"over the {limit}% threshold"
                )
        return None

    def rejects_refused(self, *, staged: int, rejected: int) -> str:
        """Why a run without fault tolerance refuses these rejected rows."""

        return rejects_refused(staged=staged, rejected=rejected, unit="rows")

    def rejects_tolerated(self, *, staged: int, rejected: int) -> str:
        """What a load that published the rest of its rows left out."""

        return rejects_tolerated(staged=staged, rejected=rejected, unit="rows")

    def rejects_breach(self, *, staged: int, rejected: int) -> str | None:
        """Why this many rejected rows refuse the load, or ``None``."""

        return rejects_breach(
            staged=staged, rejected=rejected, limit=self.reject_threshold, unit="rows"
        )

    @classmethod
    def from_document(cls, document: SesDocument) -> "LoadContract":
        if document.kind != TABLE:
            raise LoadError(
                f"{document.qualified}: a {document.kind} has no table load contract"
            )
        return cls(
            object_id=document.object_id,
            primary_key=document.primary_key,
            unique_keys=document.unique_keys,
            not_null_columns=document.declared_not_null,
            comparison_columns=document.comparison_columns,
            comparison_exclusions=document.declared_comparison_exclusions,
            identity_column=document.identity,
            incremental=document.is_incremental,
            static=document.static,
            tracked=document.tracked,
            delete_threshold=document.delete_threshold,
            update_threshold=document.update_threshold,
            stability_rows=document.stability_rows,
            reject_threshold=document.reject_threshold,
        )


@dataclass(frozen=True)
class FolderLoadContract:
    object_id: ObjectId
    file_keys: tuple[str, ...] = ()
    incremental: bool = False
    #: Load the folder only when it is absent.
    static: bool = False
    #: The largest percentage of staged files a load may reject and still
    #: publish.
    reject_threshold: int = DEFAULT_REJECT_THRESHOLD

    @property
    def qualified(self) -> str:
        return self.object_id.qualified

    @property
    def replaces_wholesale(self) -> bool:
        return not self.incremental

    def rejects_refused(self, *, staged: int, rejected: int) -> str:
        """Why a run without fault tolerance refuses these rejected files."""

        return rejects_refused(staged=staged, rejected=rejected, unit="staged files")

    def rejects_tolerated(self, *, staged: int, rejected: int) -> str:
        """What a load that published the rest of its files left out."""

        return rejects_tolerated(staged=staged, rejected=rejected, unit="staged files")

    def rejects_breach(self, *, staged: int, rejected: int) -> str | None:
        """Why this many rejected files refuse the load, or ``None``."""

        return rejects_breach(
            staged=staged,
            rejected=rejected,
            limit=self.reject_threshold,
            unit="staged files",
        )

    @classmethod
    def from_document(cls, document: SesDocument) -> "FolderLoadContract":
        if document.kind != FOLDER:
            raise LoadError(
                f"{document.qualified}: a {document.kind} has no folder load contract"
            )
        return cls(
            object_id=document.object_id,
            file_keys=document.file_keys,
            incremental=document.is_incremental,
            static=document.static,
            reject_threshold=document.reject_threshold,
        )


def rejects_refused(*, staged: int, rejected: int, unit: str) -> str:
    """Why a load run without fault tolerance refused its rejects.

    Worded as the Warehouse procedure words it, so the refusal reads the same
    from either engine.
    """

    return (
        f"{rejected} of {staged} {unit} were rejected; without fault tolerance "
        "any reject refuses the load"
    )


def rejects_tolerated(*, staged: int, rejected: int, unit: str) -> str:
    """What a load that published the rest left out.

    Worded as the Warehouse procedure words it, so ``_.Log`` reads the same
    from either engine.
    """

    return f"{rejected} of {staged} {unit} were rejected and left out"


def rejects_breach(*, staged: int, rejected: int, limit: int, unit: str) -> str | None:
    """Whether rejects exceed ``limit`` percent of what was staged.

    Applies to every load, however small, and nothing waives it. Worded as the
    Warehouse procedure words it, so the refusal reads the same from either
    engine.
    """

    if not rejected or rejected * 100 <= limit * staged:
        return None
    # Rejects counted against nothing staged are all of it.
    if staged <= 0:
        percentage = Decimal("100.0")
    else:
        # Exact and rounded half up, as the procedure's decimal(18, 1) cast
        # rounds: a float rounds 1 in 16 (6.25%) down to 6.2.
        percentage = (Decimal(rejected * 100) / Decimal(staged)).quantize(
            Decimal("0.1"), rounding=ROUND_HALF_UP
        )
    return (
        f"{rejected} of {staged} {unit} were rejected, {percentage}%, "
        f"over the {limit}% reject threshold"
    )


def module_metadata_text(module) -> str:
    doc = getattr(module, "__doc__", None)
    name = getattr(module, "__name__", "<module>")
    if doc is None or not doc.strip():
        raise LoadError(
            f"deployed module {name!r} has no Weaver metadata; add the object's "
            "metadata docstring"
        )
    return inspect.cleandoc(doc)


def document_for_module(module) -> SesDocument:
    return parse_document(module_metadata_text(module), language=PYTHON)


def normalise_read_result(returned):
    if not isinstance(returned, tuple):
        return returned, None
    if len(returned) != 2:
        raise LoadError(
            "read() returned a tuple with "
            f"{len(returned)} values; return data, or (data, deletes)"
        )
    return returned


#: Rejection reasons shared by Warehouse and Delta load results. A reject table
#: is read by people, so a Warehouse reject and a Delta reject for the same
#: problem say the same thing.
#:
#: All four describe a recoverable problem with one incoming row. A load that
#: would leave the target itself invalid is a different matter and fails outright
#:. See :attr:`LoadContract.checks_merge_uniqueness`.
REASON_BLANK_PK = "blank_primary_key"
REASON_DUPLICATE_PK = "duplicate_primary_key"
REASON_NULL_COLUMN = "null_column"
REASON_DUPLICATE_UNIQUE = "duplicate_unique_key"

#: The column a reject table carries the reason in.
REJECTION_REASON = "_reject_reason"

#: How wide that column is. Wide enough for the longest reason plus the columns
#: it names, so a composite key's reason is not truncated into ambiguity.
REJECTION_REASON_WIDTH = 1000


def null_column_reason(column: str) -> str:
    return f"{REASON_NULL_COLUMN}: {column}"


def duplicate_unique_reason(columns) -> str:
    return f"{REASON_DUPLICATE_UNIQUE}: {', '.join(columns)}"


def delta_audit_columns() -> tuple[str, str, str]:
    return tuple(
        audit_column_name(logical, PYTHON)
        for logical in (AUDIT_INSERT, AUDIT_UPDATE, AUDIT_DELETE)
    )


__all__ = [
    "FolderLoadContract",
    "LoadContract",
    "delta_audit_columns",
    "document_for_module",
    "duplicate_unique_reason",
    "module_metadata_text",
    "normalise_read_result",
    "null_column_reason",
    "rejects_breach",
    "rejects_refused",
    "rejects_tolerated",
]
