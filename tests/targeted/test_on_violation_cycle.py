"""``On violation: abort``: a table or folder that never publishes a partial result.

Some tables must not take their safe rows while others are set aside: a ledger,
a reconciliation, a regulatory return. Only the engineer knows which, so the
declaration says it, and the run's fault tolerance cannot overrule it.

The rule is one branch after reject discovery, before anything is written:

.. code-block:: text

    rejects found ── reject (the default) ── publish the accepted rows
                  └─ abort ─────────────────── refuse; nothing is written

A refusal is the outcome a stability breach already has: ``is_refusal`` on the
result, ``failed`` in the run and ``Failed`` in the catalogue. The rejected rows
are still kept with their reasons, because that is what an operator reads next.

Proved here for the Delta load against the recording Spark double, for a Folder
against real files, and for the Warehouse procedure by reading its generated
text. What orchestration does with the refusal is proved with an injected
dispatch, beside the other fault-tolerance claims in ``test_load_failure_cycle``.
"""

from __future__ import annotations

from pathlib import Path
from shutil import copytree

import pytest
from support.catalogues import never
from support.generated_load import procedure
from support.weaver_test import weaver_test
from support.workspaces import mounted_lakehouse
from test_delta_load_execution_boundary import (
    BUSY,
    NO_OP,
    _contract,
    _incremental,
    _load,
    _refused,
)
from test_stability_waiver_boundary import _warehouse, _warehouse_node

from weaver import Folder
from weaver.build_bundle.workflow import prepare_repository
from weaver.catalogue.projection import project_item_catalogue
from weaver.catalogue.tables import FOLDER_DICTIONARY, TABLE_DICTIONARY
from weaver.declaration.metadata import (
    ON_VIOLATION_ABORT,
    ON_VIOLATION_REJECT,
    PYTHON,
    SQL,
    parse_document,
)
from weaver.declaration.model import WAREHOUSE, WeaverItemId
from weaver.declaration.source import read_source_document
from weaver.errors import LoadError, MetadataError, WeaverError
from weaver.load_report import FAILED, SUCCEEDED_WITH_REJECTS
from weaver.locations import Location
from weaver.run.outcome import settle, status_of
from weaver.runtime.folder_load import FOLDER_ABORTED_MESSAGE
from weaver.runtime.load_contract import (
    ABORTED_MESSAGE,
    FolderLoadContract,
    LoadContract,
)
from weaver.runtime.load_result import LoadResult
from weaver.store import FilesystemStore

TABLE = """
Table ID: Sales.Ledger

Description: Ledger entries.

Lineage: The finance system.

Primary key: Entry id
"""

FOLDER = """
Folder ID: Sales.Return

Description: Regulatory return files.

Lineage: The finance system.

File key: "*.csv"
"""


def _declared(text: str, value=None, *, language: str = PYTHON):
    text = text.strip()
    if value is not None:
        text += f"\n\nOn violation: {value}"
    return parse_document(text, language=language)


# --- the declaration ----------------------------------------------------------


@weaver_test()
def test_a_table_and_a_folder_reject_unless_they_say_otherwise():
    table = _declared(TABLE, language=SQL)
    folder = _declared(FOLDER)

    assert table.on_violation == folder.on_violation == ON_VIOLATION_REJECT
    assert not LoadContract.from_document(table).aborts_on_violation
    assert not FolderLoadContract.from_document(folder).aborts_on_violation


@weaver_test()
def test_abort_reaches_both_load_contracts():
    table = _declared(TABLE, "abort", language=SQL)
    folder = _declared(FOLDER, "abort")

    assert table.on_violation == folder.on_violation == ON_VIOLATION_ABORT
    assert LoadContract.from_document(table).aborts_on_violation
    assert FolderLoadContract.from_document(folder).aborts_on_violation


@weaver_test()
@pytest.mark.parametrize("value", ["skip", "Abort", "true", "[abort]"])
def test_any_other_value_is_refused_by_name(value):
    with pytest.raises(MetadataError, match="On violation must be reject or abort"):
        _declared(TABLE, value, language=SQL)


@weaver_test()
def test_a_view_cannot_declare_it():
    view = TABLE.replace("Table ID", "View ID").replace("Primary key: Entry id", "")

    with pytest.raises(MetadataError, match="On violation belongs to Folder and Table"):
        _declared(view, "abort", language=SQL)


@weaver_test()
def test_an_invalid_value_stops_the_project_from_being_read(tmp_path):
    """The parse a build and an install both start from refuses the document."""

    root = tmp_path / "project"
    copytree(Path(__file__).parents[1] / "fixtures" / "build-lakehouse-item", root)
    document = root / "Lakehouse" / "Raw" / "Tables" / "DWG__Customer.py"
    text = document.read_text(encoding="utf-8")
    document.write_text(
        text.replace("Lineage:", "On violation: discard\n\nLineage:", 1),
        encoding="utf-8",
    )

    with pytest.raises(WeaverError, match="On violation must be reject or abort"):
        with prepare_repository(
            Location(root.as_posix()), source_store=FilesystemStore()
        ):
            pass


@weaver_test()
def test_changing_it_changes_the_signature_build_compares():
    """A definition change, as every edit to a document is."""

    def signed(value: str) -> str:
        text = f"/*\n{TABLE.strip()}\n\nOn violation: {value}\n*/\nselect 1 as [Entry id];\n"
        return read_source_document(
            "Sales.Ledger.sql", text.encode(), WAREHOUSE
        ).physical_signature

    assert signed("reject") != signed("abort")


# --- a Delta table ------------------------------------------------------------


@weaver_test()
def test_an_aborting_delta_load_writes_nothing_in_a_tolerant_run():
    """One duplicate key, a fault-tolerant run: refused, with the reject kept."""

    spark, result = _load(
        dict(BUSY, reject=1, clean=2),
        contract=_contract(aborts_on_violation=True),
        fault_tolerant=True,
    )

    assert result.is_refusal and not result.succeeded
    assert result.error_message == ABORTED_MESSAGE
    assert (result.rows_read, result.rows_rejected) == (3, 1)
    assert (result.rows_inserted, result.rows_updated, result.rows_deleted) == (0, 0, 0)
    assert spark.mutations == []
    assert spark.created == ["Customer_Staging", "Customer_Reject"]
    assert status_of(result) == FAILED


@weaver_test()
def test_the_same_input_without_abort_loads_its_survivors():
    spark, result = _load(dict(BUSY, reject=1, clean=2), fault_tolerant=True)

    assert not result.is_refusal
    assert result.rows_rejected == 1
    assert spark.mutations
    assert status_of(result) == SUCCEEDED_WITH_REJECTS


@weaver_test()
def test_an_aborting_delta_load_raises_in_an_intolerant_run():
    spark = _refused(
        dict(NO_OP, reject=1),
        contract=_contract(aborts_on_violation=True),
        match="On violation is abort",
    )

    assert spark.created == ["Customer_Staging", "Customer_Reject"]
    assert spark.mutations == []


@weaver_test()
def test_an_aborting_delta_load_with_nothing_rejected_loads_as_usual():
    spark, result = _load(
        BUSY, contract=_contract(aborts_on_violation=True), fault_tolerant=True
    )

    assert result.succeeded
    assert spark.mutations


@weaver_test()
def test_an_aborting_append_writes_nothing_either():
    """The unkeyed incremental path meets the same gate before it inserts."""

    spark, result = _load(
        {"staging": 3, "reject": 1, "clean": 2},
        contract=_incremental(
            primary_key=(), unique_keys=(("Email",),), aborts_on_violation=True
        ),
        fault_tolerant=True,
    )

    assert result.is_refusal
    assert spark.mutations == []


# --- a Warehouse table: the generated procedure ---------------------------------


def _warehouse_procedure(
    value: str | None, *, header: str = "Primary key: Entry id"
) -> str:
    declared = f"\n\nOn violation: {value}" if value else ""
    source = (
        "/*\nTable ID: Sales.Ledger\n\nDescription: Ledger entries.\n\n"
        f"Lineage: The finance system.\n\n{header}{declared}\n\n"
        "Schema:\n  Entry id: varchar(50)\n  Amount: decimal(18, 2)\n*/\n"
        "select 1 as [Entry id], 2.0 as [Amount];\n"
    )
    installer = (
        read_source_document("Sales.Ledger.sql", source.encode(), WAREHOUSE)
        .create_load(item=WeaverItemId("Warehouse", "Reporting"))
        .payload.decode()
    )
    return procedure(installer)


def _flush(payload: str) -> str:
    """The procedure with each line's indentation removed, for reading order."""

    return "\n".join(line.strip() for line in payload.splitlines())


def _gate(payload: str) -> str:
    """The reject gate, from its condition to the end of its block."""

    payload = _flush(payload)
    start = payload.index("if @weaver_rows_rejected > 0")
    return payload[start : payload.index("end;", start)]


@weaver_test()
def test_an_aborting_warehouse_load_refuses_whatever_fault_tolerance_says():
    gate = _gate(_warehouse_procedure("abort"))

    assert gate.startswith("if @weaver_rows_rejected > 0\nbegin")
    assert f"set @weaver_error_message = '{ABORTED_MESSAGE}';" in gate
    assert "set @weaver_is_refusal = cast(1 as bit);" in gate
    # Fault tolerance decides only whether the refusal is raised or returned.
    assert "if @fault_tolerant = 0 and @return_refusal = 0\n" in gate
    assert gate.rstrip().endswith("return;")


@weaver_test()
def test_a_rejecting_warehouse_load_has_no_gate_whatever_fault_tolerance_says():
    """It publishes its accepted rows in any run; fault tolerance decides only
    what a failure does to the rest of the run."""

    for value in (None, "reject"):
        payload = _flush(_warehouse_procedure(value))

        assert "throw 51020" not in payload
        assert ABORTED_MESSAGE not in payload
        assert "rows were rejected and excluded from the load" in payload


@weaver_test()
def test_the_abort_gate_returns_before_the_target_is_written():
    """Rejects are counted and kept first; every write to the target follows."""

    payload = _flush(_warehouse_procedure("abort"))
    gate = payload.index("if @weaver_rows_rejected > 0\nbegin")

    assert payload.index("create table [Sales].[Ledger_Reject]") < gate
    assert gate < payload.index("insert into [Sales].[Ledger] (")
    assert gate < payload.index("update c\n")


@weaver_test()
def test_an_aborting_warehouse_append_refuses_the_same_way():
    payload = _flush(
        _warehouse_procedure(
            "abort", header="Incremental: true\n\nNot null:\n  - Amount"
        )
    )
    gate = _gate(payload)

    assert gate.startswith("if @weaver_rows_rejected > 0\nbegin")
    assert ABORTED_MESSAGE in gate
    assert payload.index("if @weaver_rows_rejected > 0\nbegin") < payload.index(
        "insert into [Sales].[Ledger] ("
    )


@weaver_test()
def test_a_returned_warehouse_abort_settles_as_a_failed_load():
    refusal = LoadResult.refusal(ABORTED_MESSAGE, rows_read=3, rows_rejected=1)

    returned, _sql = _warehouse(refusal, fault_tolerant=True)
    outcome = settle(_warehouse_node(), returned=returned)

    assert returned.is_refusal
    assert returned.rows_rejected == 1
    assert outcome.status == FAILED


# --- a Folder -----------------------------------------------------------------


class Sales__Return(Folder):
    files: dict = {}
    on_violation: str | None = None

    def _document(self):
        return _declared(FOLDER, type(self).on_violation)

    def read(self):
        staging = self.staging_folder()
        for name, text in self.files.items():
            (staging.path / name).write_text(text, encoding="utf-8")
        return staging


@pytest.fixture
def returns(tmp_path):
    Sales__Return.files = {}
    Sales__Return.on_violation = None
    folder = Sales__Return(
        object(), lakehouse=mounted_lakehouse("Sales_LH", tmp_path)
    ).with_catalogue(never("Sales.Return", files=True))
    Sales__Return.files = {"january.csv": "published"}
    assert folder._load().succeeded
    return folder


def _published(folder) -> dict[str, str]:
    root = folder.path()
    return {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in root.rglob("*")
        if path.is_file() and not path.relative_to(root).parts[0].startswith("_")
    }


@weaver_test()
def test_an_aborting_folder_with_one_rejected_file_is_left_unchanged(returns):
    before = _published(returns)
    Sales__Return.on_violation = "abort"
    Sales__Return.files = {
        "january.csv": "restated",
        "february.csv": "new",
        "notes.txt": "not claimed by *.csv",
    }

    result = returns._load(fault_tolerant=True)

    assert result.is_refusal
    assert result.error_message == FOLDER_ABORTED_MESSAGE
    assert (result.rows_read, result.rows_rejected) == (3, 1)
    assert _published(returns) == before
    rejected = returns.path().with_name(returns.path().name + "_Reject")
    assert (rejected / "notes.txt").read_text(encoding="utf-8") == (
        "not claimed by *.csv"
    )
    assert status_of(result) == FAILED


@weaver_test()
def test_an_aborting_folder_raises_in_an_intolerant_load(returns):
    before = _published(returns)
    Sales__Return.on_violation = "abort"
    Sales__Return.files = {"february.csv": "new", "notes.txt": "unclaimed"}

    with pytest.raises(LoadError, match="On violation is abort"):
        returns._load(fault_tolerant=False)

    assert _published(returns) == before


@weaver_test()
def test_the_same_folder_without_abort_publishes_its_claimed_files(returns):
    Sales__Return.files = {"february.csv": "new", "notes.txt": "unclaimed"}

    result = returns._load(fault_tolerant=True)

    assert not result.is_refusal
    assert result.rows_rejected == 1
    assert _published(returns)["february.csv"] == "new"


# --- what the catalogue records -------------------------------------------------

ITEM = WeaverItemId.parse("Lakehouse/Raw")


def _recorded(tmp_path, value, *, edit=None):
    root = tmp_path / "project"
    copytree(Path(__file__).parents[1] / "fixtures" / "build-lakehouse-item", root)
    if edit is not None:
        edit(root)
    if value is not None:
        document = root / "Lakehouse" / "Raw" / "Tables" / "DWG__Customer.py"
        text = document.read_text(encoding="utf-8")
        document.write_text(
            text.replace("Lineage:", f"On violation: {value}\n\nLineage:", 1),
            encoding="utf-8",
        )
    with prepare_repository(
        Location(root.as_posix()), source_store=FilesystemStore()
    ) as prepared:
        repository = prepared.repository
        owned = next(one for one in repository.items if one.identity == ITEM)
        projection = project_item_catalogue(
            repository, item=ITEM, retained=owned.documents
        )
        return (
            {row["object_name"]: row for row in projection.for_table(TABLE_DICTIONARY)},
            projection.for_table(FOLDER_DICTIONARY),
        )


@weaver_test()
@pytest.mark.parametrize("value", [None, "reject", "abort"])
def test_the_table_dictionary_records_what_a_table_does(tmp_path, value):
    tables, _folders = _recorded(tmp_path, value)

    assert tables["Customer"]["on_violation"] == (value or "reject")


@weaver_test()
def test_a_folder_records_it_and_a_view_records_nothing(tmp_path):
    tables, folders = _recorded(tmp_path, "abort")

    assert tables["ActiveCustomer"]["object_type"] == "view"
    assert tables["ActiveCustomer"]["on_violation"] is None
    assert folders
    assert {row["on_violation"] for row in folders} == {"reject"}


@weaver_test()
def test_a_table_nothing_loads_records_nothing(tmp_path):
    """Something other than a load fills it, so there is no load to abort."""

    def manual(root: Path) -> None:
        (root / "Lakehouse" / "Raw" / "Tables" / "DWG.Adjustment.sql").write_text(
            "/*\nTable ID: DWG.Adjustment\n\nDescription: Manual adjustments.\n\n"
            "Lineage: Entered by hand.\n\nDependencies: []\n\n"
            "Has load procedure: false\n\nSchema:\n  AdjustmentId: integer\n*/\n"
            "select 1 as AdjustmentId;\n",
            encoding="utf-8",
        )

    tables, _folders = _recorded(tmp_path, None, edit=manual)

    assert tables["Adjustment"]["on_violation"] is None


@weaver_test()
def test_an_older_catalogue_gains_the_column_in_place(tmp_path):
    """A catalogue built before the key existed keeps every row it holds."""

    from test_semantic_model_build_cycle import bundle_for, prepared
    from test_semantic_model_catalogue_cycle import ITEM as MODEL

    from weaver.build_bundle.workflow import BuildState
    from weaver.catalogue.connection import catalogue_connection
    from weaver.catalogue.state import (
        CHECKED_TABLES,
        Catalogue,
        read_catalogue_state,
    )

    _, repository, bindings, session, state = prepared(tmp_path)
    session.answer_tsql(
        "SELECT TABLE_NAME, COLUMN_NAME, IS_NULLABLE FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = N'_'",
        [
            {
                "TABLE_NAME": table.name,
                "COLUMN_NAME": table.public_name_of(column.name),
                "IS_NULLABLE": "NO" if column.not_null else "YES",
            }
            for table in CHECKED_TABLES
            for column in table.columns
            if column.name != "on_violation"
        ],
    )

    catalogue = Catalogue.from_mapping(
        read_catalogue_state(catalogue_connection(session), (MODEL,)).to_mapping()
    )
    bundle = bundle_for(
        tmp_path,
        repository,
        bindings,
        BuildState(catalogue, state.target_inventories),
        "on-violation-upgrade",
    )
    upgrade = next(
        action
        for _, _, action in bundle.plan.actions()
        if action.id == "upgrade-catalogue"
    )
    sql = bundle.store.read(bundle.location / upgrade.payload).decode()

    assert set(catalogue.schema_additions) == {
        ("TableDictionary", "On violation"),
        ("FolderDictionary", "On violation"),
    }
    for table in ("TableDictionary", "FolderDictionary"):
        assert f"ALTER TABLE [_].[{table}] ADD [On violation] varchar(128) NULL;" in sql
    assert "DROP " not in sql
    assert "DELETE FROM" not in sql
