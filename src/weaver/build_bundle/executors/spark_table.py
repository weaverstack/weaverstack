"""Infer and create a Spark SQL table within one action.

Setup and ``DESCRIBE QUERY`` run in one session, then declared-column constraints
are applied and Weaver audit columns are appended before strict ``CREATE TABLE``.
Only describe and create reach Spark; shape inference reads no data rows.

A Table whose document names ``Cluster by`` is clustered by Spark SQL once it
exists, whichever route created it: neither route writes clustering into the
Delta log itself.
"""

from __future__ import annotations

import json
from typing import Any

from ...declaration.clustering import (
    clusterable,
    delta_cluster_statements,
    delta_clustering,
    unclusterable_message,
)
from ...declaration.columns import validate_build_columns
from ...declaration.metadata import (
    AUDIT_COLUMNS,
    PYTHON,
    audit_column_name,
    signature_column_name,
)
from ...delta_protocol import ProtocolOptions
from ...errors import InstallError
from ..in_place import CLUSTER_TABLE, VERIFY_TABLE
from ..models import InstallAction
from .base import InstallationContext

# Delta audit names reserved from inferred business columns.
_AUDIT_NAMES = {audit_column_name(logical, PYTHON).lower() for logical in AUDIT_COLUMNS}

# A keyed load writes this internal column, so inferred output cannot also own it.
_SIGNATURE_NAME = signature_column_name(PYTHON).lower()


def deploy_delta_clustering(run, table: str, cluster_by, *, optimise: bool) -> dict:
    """Cluster the Delta Table ``table`` as its document declares, where it is not.

    ``run`` executes one Spark SQL statement and returns its rows. One
    ``DESCRIBE DETAIL`` decides: a Table already clustered by ``cluster_by``,
    in that order, is left as it is. Otherwise the clustering is set or
    removed, and with ``optimise`` a newly clustered Table is rewritten into
    its layout: ``OPTIMIZE``, or ``OPTIMIZE … FULL`` where it was clustered by
    other columns, which a plain ``OPTIMIZE`` leaves in their old layout.
    Removing clustering rewrites nothing.
    """

    from ..in_place import describe_shape

    wanted = tuple(cluster_by)
    detail = run(f"DESCRIBE DETAIL {table}")
    current = delta_clustering(dict(detail[0]) if detail else {})
    if current == wanted:
        return {"cluster_by": list(wanted), "clustering_changed": False}
    columns = describe_shape(run(f"DESCRIBE TABLE {table}")) if wanted else []
    types = dict(columns)
    missing = [name for name in wanted if name not in types]
    if missing:
        raise InstallError(
            f"{table}: Cluster by names column(s) the table does not have: "
            f"{', '.join(missing)}. Name its own columns in Cluster by"
        )
    for name in wanted:
        if not clusterable(types[name], warehouse=False):
            raise InstallError(
                f"{table}: {unclusterable_message(name, types[name], warehouse=False)}"
            )
    for statement in delta_cluster_statements(
        table, wanted, columns, clustered=bool(current)
    ):
        run(statement)
    optimised = None
    if optimise and wanted:
        optimised = "OPTIMIZE FULL" if current else "OPTIMIZE"
        run(f"OPTIMIZE {table} FULL" if current else f"OPTIMIZE {table}")
    return {
        "cluster_by": list(wanted),
        "clustering_changed": True,
        "clustered_before": list(current),
        "optimised": optimised,
    }


class SparkTableExecutor:
    name = "spark_table"

    def execute(
        self,
        action: InstallAction,
        payload: bytes | None,
        context: InstallationContext,
    ) -> dict[str, Any] | None:
        if action.kind == CLUSTER_TABLE:
            return self._cluster_in_place(action, payload, context)
        specification, details = self.prepare(action, payload, context)
        qualified, physical, identity_name, column_mapping, *policy = specification
        if action.kind == VERIFY_TABLE:
            return self._verify_in_place(
                action, qualified, physical, policy[0], context, details
            )
        creation_options: ProtocolOptions = (
            {"protocol_minima": policy[0]} if policy else {}
        )
        from ...sessions.direct_delta import direct_profile_supported

        direct = direct_profile_supported(physical, identity_name, column_mapping)
        if direct and context.create_direct_delta_table is not None:
            context.create_direct_delta_table(
                qualified, physical, identity_column=identity_name, **creation_options
            )
        else:
            assert context.create_delta_table is not None
            context.create_delta_table(
                qualified,
                physical,
                identity_column=identity_name,
                column_mapping=column_mapping,
                **creation_options,
            )
        if details["cluster_by"]:
            if context.spark_sql_batch is None:
                raise InstallError(
                    f"spark_table action {action.id!r} cannot cluster {qualified}: "
                    "this context offers no Spark SQL capability"
                )
            context.spark_sql_batch(
                delta_cluster_statements(
                    qualified,
                    details["cluster_by"],
                    [(name, type_) for name, type_, _nn in physical],
                ),
                exact_case=True,
            )
        return details

    def _cluster_in_place(self, action, payload, context) -> dict[str, Any]:
        """Deploy the declared clustering to a Table that keeps its data.

        The comparison is made here, against the installed Table, so a Table
        already clustered as declared costs one read.
        """

        if payload is None:
            raise InstallError(f"spark_table action {action.id!r} has no payload")
        if context.spark_sql_batch is None:
            raise InstallError(
                f"spark_table action {action.id!r} cannot read the clustering of "
                "its table: this context offers no Spark SQL capability"
            )
        instruction = json.loads(payload.decode("utf-8"))
        qualified = instruction["object"]

        def run(statement):
            return context.spark_sql_batch([statement], exact_case=True)

        return {
            "object": qualified,
            **deploy_delta_clustering(
                run, qualified, instruction["cluster_by"], optimise=True
            ),
        }

    def prepare(
        self,
        action: InstallAction,
        payload: bytes | None,
        context: InstallationContext,
        *,
        query_rows: list[dict] | None = None,
    ) -> tuple[tuple, dict[str, Any]]:
        if payload is None:
            raise InstallError(f"spark_table action {action.id!r} has no payload")
        if context.create_delta_table is None:
            raise InstallError(
                f"spark_table action {action.id!r} has no Delta table creation "
                "capability"
            )

        instruction = json.loads(payload.decode("utf-8"))
        # Both the query and table are fully qualified for the batch target;
        # session catalogue defaults must not influence inferred shape.
        qualified = instruction["object"]
        query = instruction.get("source_query")
        identity = instruction.get("identity_column")
        identity_name = identity[0] if identity is not None else None

        declared = instruction["declared_columns"]
        declared_names = (
            tuple(name for name, _type, _nn in declared)
            if declared is not None
            else None
        )
        references = tuple(
            (label, column) for label, column in instruction["references"]
        )
        if action.kind == VERIFY_TABLE:
            # The in-place check compares the declared shape; it reads no source.
            query = None
        if query is None:
            if declared_names is None:
                raise InstallError(
                    f"spark_table action {action.id!r} has neither a declared "
                    f"schema nor a source query for {qualified}"
                )
            business_columns = declared_names
            query_types = {}
        else:
            if context.spark_sql_batch is None:
                raise InstallError(
                    f"spark_table action {action.id!r} cannot read the query shape: "
                    "this context offers no Spark SQL capability"
                )
            # Setup and describe share one submission so temporary views remain visible.
            setup = list(instruction.get("setup") or ())
            query_columns, query_types = self._query_shape(
                [*setup, f"DESCRIBE QUERY {query}"],
                context,
                action=action,
                qualified=qualified,
                preloaded_rows=query_rows,
            )
            business_columns = validate_build_columns(
                qualified,
                query_columns,
                declared_columns=declared_names,
                references=references,
                identity=identity_name,
            )

        business = self._physical_columns(
            qualified,
            business_columns,
            declared,
            query_types,
            references,
            identity_name=identity_name,
        )
        physical = (
            ([] if identity is None else [tuple(identity)])
            + business
            + [tuple(entry) for entry in instruction["audit_columns"]]
            + [tuple(entry) for entry in instruction.get("internal_columns") or ()]
        )
        specification = (
            qualified,
            physical,
            identity_name,
            instruction.get("column_mapping", True),
        )
        if "protocol_minima" in instruction:
            specification += (instruction["protocol_minima"],)
        cluster_by = list(instruction.get("cluster_by") or ())
        types = {name: type_ for name, type_, _nn in physical}
        for column in cluster_by:
            # A declared type was refused when the document was parsed; this
            # is the type a query gave an inferred column.
            if column in types and not clusterable(types[column], warehouse=False):
                raise InstallError(
                    f"{qualified}: "
                    f"{unclusterable_message(column, types[column], warehouse=False)}"
                )
        details = {
            "object": qualified,
            "schema_mode": instruction["schema_mode"],
            "columns": [name for name, _type, _nn in physical],
            "cluster_by": cluster_by,
        }
        return specification, details

    def _verify_in_place(
        self, action, qualified, physical, minima, context, details
    ) -> dict[str, Any]:
        """Fail unless the installed Table already has the shape it would be given.

        The Table keeps its data, so nothing is created; see
        :mod:`weaver.build_bundle.in_place`. ``minima`` are the Delta protocol
        minima its document declares.
        """

        from ..in_place import REMEDY, describe_shape, shape_differences

        try:
            described = context.spark_sql_batch(
                [f"DESCRIBE TABLE {qualified}"], exact_case=True
            )
            detail_rows = context.spark_sql_batch(
                [f"DESCRIBE DETAIL {qualified}"], exact_case=True
            )
        except Exception as exc:
            raise InstallError(
                f"spark_table action {action.id!r} could not read the installed "
                f"shape of {qualified}: {exc}"
            ) from exc
        differences = shape_differences(
            [tuple(column) for column in physical],
            describe_shape(described),
            dict(detail_rows[0]) if detail_rows else {},
            minima,
        )
        if differences:
            raise InstallError(
                f"{qualified} cannot keep its data, because the new document "
                f"changes its shape: {'; '.join(differences)}. {REMEDY}."
            )
        return {**details, "in_place": True}

    def shape_request(
        self, action: InstallAction, payload: bytes | None
    ) -> list[str] | None:
        if payload is None:
            raise InstallError(f"spark_table action {action.id!r} has no payload")
        instruction = json.loads(payload.decode("utf-8"))
        query = instruction.get("source_query")
        if query is None:
            return None
        return [*(instruction.get("setup") or ()), f"DESCRIBE QUERY {query}"]

    def _query_shape(
        self,
        statements: list[str],
        context: InstallationContext,
        *,
        action: InstallAction,
        qualified: str,
        preloaded_rows: list[dict] | None = None,
    ) -> tuple[tuple[str, ...], dict[str, str]]:
        """Read ordered output names and types, reporting shape failures here."""

        if preloaded_rows is None:
            try:
                rows = context.spark_sql_batch(statements, exact_case=True)
            except Exception as exc:
                raise InstallError(
                    f"spark_table action {action.id!r} could not read the shape of "
                    f"the query behind {qualified}: {exc}"
                ) from exc
        else:
            rows = preloaded_rows

        columns: list[str] = []
        types: dict[str, str] = {}
        for row in rows:
            name = row.get("col_name")
            data_type = row.get("data_type")
            if not name or not data_type:
                raise InstallError(
                    f"spark_table action {action.id!r}: DESCRIBE QUERY returned a "
                    f"row without a column name and data type for {qualified}: {row!r}"
                )
            columns.append(name)
            types[name] = data_type
        if not columns:
            raise InstallError(
                f"spark_table action {action.id!r}: the query behind {qualified} "
                "produces no columns"
            )
        return tuple(columns), types

    def _physical_columns(
        self,
        qualified: str,
        business_columns: tuple[str, ...],
        declared: list | None,
        query_types: dict[str, str],
        references: tuple[tuple[str, str], ...],
        *,
        identity_name: str | None,
    ) -> list[tuple[str, str, bool]]:
        """Return business columns as ``(name, type, not_null)``.

        Declared columns retain their type and nullability. Inferred columns use
        query types and apply declared primary-key and not-null references.
        """

        collisions = [name for name in business_columns if name.lower() in _AUDIT_NAMES]
        if collisions:
            raise InstallError(
                f"{qualified}: the query produces column(s) reserved for Weaver's "
                "audit columns: " + ", ".join(collisions)
            )
        signature = [
            name for name in business_columns if name.lower() == _SIGNATURE_NAME
        ]
        if signature:
            raise InstallError(
                f"{qualified}: the query produces column(s) reserved for Weaver's "
                "row signature column: " + ", ".join(signature)
            )
        identity = [
            name
            for name in business_columns
            if identity_name is not None and name.lower() == identity_name.lower()
        ]
        if identity:
            raise InstallError(
                f"{qualified}: the query produces column(s) reserved for Weaver's "
                "identity column: " + ", ".join(identity)
            )

        if declared is not None:
            declared_by_name = {name: (type_, nn) for name, type_, nn in declared}
            return [(name, *declared_by_name[name]) for name in business_columns]

        not_null_names = {
            column
            for label, column in references
            if label in ("Primary key", "Not null")
        }
        return [
            (name, query_types[name], name in not_null_names)
            for name in business_columns
        ]
