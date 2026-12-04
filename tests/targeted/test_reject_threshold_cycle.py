"""``Reject percentage threshold``: how much a load may set aside and still publish.

A fault is anything that keeps a load from publishing all it staged, rejected
rows and files included. A table or folder declares the largest share of its
staged rows (or files) it may reject and still publish the rest. Over it, the
load refuses: nothing is written, and the rejects are kept with their reasons.

.. code-block:: text

    run without fault tolerance   any reject ─────────────── refuse
    fault-tolerant run            rejects / staged > limit ── refuse
                                  otherwise ───────────────── publish the rest

The default is 5: one rejected row in twenty publishes, one in ten refuses. 0
refuses any reject, and 100 never refuses for rejects. Unlike the stability
thresholds it applies to every load however small, and nothing waives it: a
reject is dealt with by fixing the source or changing the declaration.

A refusal is the outcome a stability breach has: ``is_refusal`` on the result,
``failed`` in the run and ``Failed`` in the catalogue.

Proved here for the Delta load against the recording Spark double, for a Folder
against real files, and for the Warehouse procedure by reading its generated
text. What orchestration does with the refusal is proved with an injected
dispatch in ``test_load_failure_cycle``.
"""

from __future__ import annotations

from pathlib import Path
from shutil import copytree

import pytest
from support.catalogues import Recording, never
from support.generated_load import procedure
from support.weaver_test import weaver_test
from support.workspaces import mounted_lakehouse
from test_delta_load_execution_boundary import (
    BUSY,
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
    DEFAULT_REJECT_THRESHOLD,
    PYTHON,
    SQL,
    parse_document,
)
from weaver.declaration.model import WAREHOUSE, WeaverItemId
from weaver.declaration.source import read_source_document
from weaver.declaration.tsql_load import INTOLERANT_MESSAGE
from weaver.errors import LoadError, MetadataError, WeaverError
from weaver.load_report import FAILED, SUCCEEDED_WITH_REJECTS
from weaver.locations import Location
from weaver.run.outcome import settle, status_of
from weaver.runtime.load_contract import (
    FolderLoadContract,
    LoadContract,
    rejects_breach,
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
        text += f"\n\nReject percentage threshold: {value}"
    return parse_document(text, language=language)


def _rejecting(staged: int, rejected: int) -> dict:
    """A keyed load that rejects ``rejected`` of ``staged`` rows."""

    return dict(BUSY, staging=staged, reject=rejected, clean=staged - rejected)


# --- the declaration ----------------------------------------------------------


@weaver_test()
def test_a_table_and_a_folder_tolerate_five_percent_unless_they_say_otherwise():
    table = _declared(TABLE, language=SQL)
    folder = _declared(FOLDER)

    assert DEFAULT_REJECT_THRESHOLD == 5
    assert table.reject_threshold == folder.reject_threshold == 5
    assert LoadContract.from_document(table).reject_threshold == 5
    assert FolderLoadContract.from_document(folder).reject_threshold == 5


@weaver_test()
@pytest.mark.parametrize("value", [0, 20, 100])
def test_a_declared_threshold_reaches_both_load_contracts(value):
    table = _declared(TABLE, value, language=SQL)
    folder = _declared(FOLDER, value)

    assert LoadContract.from_document(table).reject_threshold == value
    assert FolderLoadContract.from_document(folder).reject_threshold == value


@weaver_test()
@pytest.mark.parametrize(
    ("value", "said"),
    [
        ("five", "must be a whole percentage"),
        ("true", "must be a whole percentage"),
        (2.5, "must be a whole percentage"),
        (-1, "must be between 0 and 100"),
        (101, "must be between 0 and 100"),
    ],
)
def test_it_is_validated_as_the_stability_percentages_are(value, said):
    with pytest.raises(MetadataError, match=f"Reject percentage threshold {said}"):
        _declared(TABLE, value, language=SQL)


@weaver_test()
def test_a_view_cannot_declare_it():
    view = TABLE.replace("Table ID", "View ID").replace("Primary key: Entry id", "")

    with pytest.raises(
        MetadataError, match="Reject percentage threshold belongs to Folder and Table"
    ):
        _declared(view, 10, language=SQL)


@weaver_test()
def test_an_invalid_value_stops_the_project_from_being_read(tmp_path):
    root = tmp_path / "project"
    copytree(Path(__file__).parents[1] / "fixtures" / "build-lakehouse-item", root)
    document = root / "Lakehouse" / "Raw" / "Tables" / "DWG__Customer.py"
    text = document.read_text(encoding="utf-8")
    document.write_text(
        text.replace("Lineage:", "Reject percentage threshold: 150\n\nLineage:", 1),
        encoding="utf-8",
    )

    with pytest.raises(WeaverError, match="must be between 0 and 100"):
        with prepare_repository(
            Location(root.as_posix()), source_store=FilesystemStore()
        ):
            pass


@weaver_test()
def test_changing_it_changes_the_signature_build_compares():
    def signed(value: int) -> str:
        text = (
            f"/*\n{TABLE.strip()}\n\nReject percentage threshold: {value}\n*/\n"
            "select 1 as [Entry id];\n"
        )
        return read_source_document(
            "Sales.Ledger.sql", text.encode(), WAREHOUSE
        ).physical_signature

    assert signed(5) != signed(10)


# --- the measure ----------------------------------------------------------------


@weaver_test()
@pytest.mark.parametrize(
    ("staged", "rejected", "limit", "refused"),
    [
        (20, 1, 5, False),
        (10, 1, 5, True),
        (1000, 1, 0, True),
        (10, 10, 100, False),
        (10, 0, 0, False),
        (3, 1, 34, False),
        (3, 1, 33, True),
    ],
)
def test_the_share_refuses_only_when_it_exceeds_the_threshold(
    staged, rejected, limit, refused
):
    found = rejects_breach(staged=staged, rejected=rejected, limit=limit, unit="rows")

    assert (found is not None) is refused


@weaver_test()
def test_the_refusal_says_the_counts_the_share_and_the_threshold():
    assert rejects_breach(staged=10, rejected=1, limit=5, unit="rows") == (
        "1 of 10 rows were rejected, 10.0%, over the 5% reject threshold"
    )


@weaver_test()
def test_rejects_against_nothing_staged_are_the_whole_share():
    assert rejects_breach(staged=0, rejected=2, limit=5, unit="rows") == (
        "2 of 0 rows were rejected, 100.0%, over the 5% reject threshold"
    )


@weaver_test()
def test_the_share_rounds_half_up_as_the_warehouse_procedure_does():
    """A Warehouse casts the share to decimal(18, 1), which rounds 6.25 up."""

    assert "6.3%" in rejects_breach(staged=16, rejected=1, limit=5, unit="rows")


# --- a Delta table ------------------------------------------------------------


@weaver_test()
def test_one_reject_in_ten_refuses_at_the_default():
    spark, result = _load(
        _rejecting(10, 1), contract=_contract(reject_threshold=5), fault_tolerant=True
    )

    assert result.is_refusal and not result.succeeded
    assert result.error_message == (
        "1 of 10 rows were rejected, 10.0%, over the 5% reject threshold; "
        "the target was not modified"
    )
    assert (result.rows_read, result.rows_rejected) == (10, 1)
    assert (result.rows_inserted, result.rows_updated, result.rows_deleted) == (0, 0, 0)
    assert spark.mutations == []
    # The rejects are still kept, with their reasons.
    assert spark.created == ["Customer_Staging", "Customer_Reject"]
    assert status_of(result) == FAILED


@weaver_test()
def test_one_reject_in_twenty_publishes_the_rest_at_the_default():
    spark, result = _load(
        _rejecting(20, 1), contract=_contract(reject_threshold=5), fault_tolerant=True
    )

    assert not result.is_refusal
    assert result.rows_rejected == 1
    assert spark.mutations
    assert status_of(result) == SUCCEEDED_WITH_REJECTS
    assert result.error_message == (
        "1 of 20 rows were rejected and left out; the rest were loaded"
    )


@weaver_test()
def test_zero_refuses_a_single_reject():
    spark, result = _load(
        _rejecting(1000, 1), contract=_contract(reject_threshold=0), fault_tolerant=True
    )

    assert result.is_refusal
    assert spark.mutations == []


@weaver_test()
def test_one_hundred_never_refuses_for_rejects():
    spark, result = _load(
        _rejecting(3, 2), contract=_contract(reject_threshold=100), fault_tolerant=True
    )

    assert not result.is_refusal
    assert spark.mutations


@weaver_test()
def test_it_applies_however_small_the_target():
    """The stability thresholds wait for ``Stability row threshold`` target
    rows; this gate does not."""

    contract = _contract(reject_threshold=5, stability_rows=1_000_000)
    _spark, result = _load(
        dict(_rejecting(10, 1), target=9), contract=contract, fault_tolerant=True
    )

    assert result.is_refusal


@weaver_test()
def test_ignoring_the_stability_threshold_does_not_waive_it():
    spark, result = _load(
        _rejecting(10, 1),
        contract=_contract(reject_threshold=5),
        fault_tolerant=True,
        ignore_stability_threshold=True,
    )

    assert result.is_refusal
    assert spark.mutations == []


@weaver_test()
def test_a_run_without_fault_tolerance_refuses_any_reject():
    spark = _refused(
        _rejecting(1000, 1),
        contract=_contract(reject_threshold=100),
        match=(
            "1 of 1000 rows were rejected; without fault tolerance any reject "
            "refuses the load, so the target was not modified"
        ),
    )

    assert spark.mutations == []


@weaver_test()
def test_an_append_meets_the_same_gate_before_it_inserts():
    spark, result = _load(
        {"staging": 10, "reject": 1, "clean": 9},
        contract=_incremental(
            primary_key=(), unique_keys=(("Email",),), reject_threshold=5
        ),
        fault_tolerant=True,
    )

    assert result.is_refusal
    assert spark.mutations == []


# --- a Warehouse table: the generated procedure ---------------------------------


def _warehouse_procedure(
    value: int | None = None, *, header: str = "Primary key: Entry id"
) -> str:
    declared = f"\n\nReject percentage threshold: {value}" if value is not None else ""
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
    return "\n".join(line.strip() for line in procedure(installer).splitlines())


def _gate(payload: str, limit: int) -> str:
    start = payload.index(
        f"if @weaver_rows_rejected * 100 > {limit} * @weaver_rows_read"
    )
    return payload[start : payload.index("end;", start)]


@weaver_test()
@pytest.mark.parametrize("value", [None, 0, 20, 100])
def test_every_warehouse_load_carries_the_gate_with_its_threshold(value):
    limit = DEFAULT_REJECT_THRESHOLD if value is None else value
    gate = _gate(_warehouse_procedure(value), limit)

    assert f"over the {limit}% reject threshold; the target was not modified" in gate
    assert "set @weaver_is_refusal = cast(1 as bit);" in gate
    assert "set @weaver_error_message = @weaver_error;" in gate
    # Nothing waives it, and a run without fault tolerance refused before it.
    assert "@ignore_stability_threshold" not in gate
    assert "@fault_tolerant" not in gate
    assert gate.rstrip().endswith("return;")


@weaver_test()
def test_without_fault_tolerance_any_reject_refuses_first():
    payload = _warehouse_procedure(100)
    intolerant = payload.index("if @weaver_rows_rejected > 0 and @fault_tolerant = 0")

    gate = payload[intolerant : payload.index("if @weaver_rows_rejected * 100 > 100")]

    # Counted as the Delta load counts it: "N of M rows were rejected; ...".
    assert "cast(@weaver_rows_rejected as varchar(20))" in gate
    assert "+ ' of ' + cast(@weaver_rows_read as varchar(20))" in gate
    assert f"+ ' {INTOLERANT_MESSAGE}';" in gate
    assert "fault_tolerant = 0'" not in gate
    assert "throw 51020, @weaver_error, 1;" in gate


@weaver_test()
def test_the_gate_returns_before_the_target_is_written():
    payload = _warehouse_procedure()
    gate = payload.index("if @weaver_rows_rejected * 100 > 5 * @weaver_rows_read")

    assert payload.index("create table [Sales].[Ledger_Reject]") < gate
    assert gate < payload.index("insert into [Sales].[Ledger] (")
    assert gate < payload.index("update c\n")


@weaver_test()
def test_a_warehouse_append_refuses_the_same_way():
    payload = _warehouse_procedure(
        5, header="Incremental: true\n\nNot null:\n  - Amount"
    )
    gate = payload.index("if @weaver_rows_rejected * 100 > 5 * @weaver_rows_read")

    assert gate < payload.index("insert into [Sales].[Ledger] (")


@weaver_test()
def test_a_returned_warehouse_refusal_settles_as_a_failed_load():
    refusal = LoadResult.refusal(
        "1 of 10 rows were rejected, 10.0%, over the 5% reject threshold; "
        "the target was not modified",
        rows_read=10,
        rows_rejected=1,
    )

    returned, _sql = _warehouse(refusal, fault_tolerant=True)
    outcome = settle(_warehouse_node(), returned=returned)

    assert returned.is_refusal
    assert returned.rows_rejected == 1
    assert outcome.status == FAILED


@pytest.mark.parametrize(
    ("kind", "read", "rejected", "said"),
    [
        ("warehouse_procedure", 201, 1, "rejected 1 of 201 rows and loaded the rest"),
        ("python_table", 220, 20, "rejected 20 of 220 rows and loaded the rest"),
        ("python_folder", 21, 1, "rejected 1 of 21 staged files and loaded the rest"),
        ("python_folder", 1, 1, "rejected all 1 staged file"),
        ("python_table", 0, 1, "rejected 1 row and loaded the rest"),
    ],
)
@weaver_test()
def test_a_tolerated_reject_says_once_how_many_of_what_it_left_out(
    kind, read, rejected, said
):
    from types import SimpleNamespace

    # Every engine's own message repeats the count; the warning does not.
    tolerated = LoadResult(
        succeeded=True, rows_read=read, rows_rejected=rejected
    ).rejected(f"{rejected} of {read} rows were rejected and left out")
    node = SimpleNamespace(node_id="load:Sales.Customer", primitive_kind=kind)

    outcome = settle(node, returned=tolerated)

    assert outcome.status == SUCCEEDED_WITH_REJECTS
    (message,) = outcome.messages
    assert message.message == f"load:Sales.Customer {said}"


# --- a Folder -----------------------------------------------------------------


class Sales__Return(Folder):
    files: dict = {}
    threshold: int | None = None

    def _document(self):
        return _declared(FOLDER, type(self).threshold)

    def read(self):
        staging = self.staging_folder()
        for name, text in self.files.items():
            (staging.path / name).write_text(text, encoding="utf-8")
        return staging


@pytest.fixture
def returns(tmp_path):
    Sales__Return.files = {}
    Sales__Return.threshold = None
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


def _staged(claimed: int, stray: int) -> dict[str, str]:
    """``claimed`` files the File key matches and ``stray`` files it does not."""

    return {
        **{f"month{index}.csv": "new" for index in range(claimed)},
        **{f"notes{index}.txt": "unclaimed" for index in range(stray)},
    }


@weaver_test()
def test_one_stray_file_in_ten_leaves_the_folder_unchanged(returns):
    """A file no File key pattern matches is a rejected file like any other."""

    before = _published(returns)
    Sales__Return.files = _staged(9, 1)

    result = returns._load(fault_tolerant=True)

    assert result.is_refusal
    assert result.error_message == (
        "1 of 10 staged files were rejected, 10.0%, over the 5% reject "
        "threshold; the folder was not modified"
    )
    assert (result.rows_read, result.rows_rejected) == (10, 1)
    assert _published(returns) == before
    rejected = returns.path().with_name(returns.path().name + "_Reject")
    assert (rejected / "notes0.txt").read_text(encoding="utf-8") == "unclaimed"
    assert status_of(result) == FAILED


@weaver_test()
def test_one_stray_file_in_twenty_publishes_the_claimed_files(returns):
    Sales__Return.files = _staged(19, 1)

    result = returns._load(fault_tolerant=True)

    assert not result.is_refusal
    assert result.rows_rejected == 1
    assert result.error_message == (
        "1 of 20 staged files were rejected and left out; the rest were loaded"
    )
    assert _published(returns)["month0.csv"] == "new"
    assert "notes0.txt" not in _published(returns)


@weaver_test()
def test_a_folder_declaring_one_hundred_publishes_whatever_it_claims(returns):
    Sales__Return.threshold = 100
    Sales__Return.files = _staged(1, 2)

    result = returns._load(fault_tolerant=True)

    assert not result.is_refusal
    assert _published(returns)["month0.csv"] == "new"


@weaver_test()
def test_a_folder_load_without_fault_tolerance_refuses_any_reject(returns):
    before = _published(returns)
    Sales__Return.threshold = 100
    Sales__Return.files = _staged(19, 1)

    with pytest.raises(
        LoadError,
        match=(
            "1 of 20 staged files were rejected; without fault tolerance any "
            "reject refuses the load, so the folder was not modified"
        ),
    ):
        returns._load(fault_tolerant=False)

    assert _published(returns) == before


@weaver_test()
def test_a_refused_folder_keeps_its_staging_for_inspection(returns):
    """A refusal is a failure, so the staged tree survives as its evidence,
    as it does for a Delta table and a Warehouse."""

    Sales__Return.files = _staged(9, 1)

    result = returns._load(fault_tolerant=True)

    assert result.is_refusal
    staging = returns._staging_path()
    assert (staging / "notes0.txt").read_text(encoding="utf-8") == "unclaimed"
    assert (staging / "month0.csv").read_text(encoding="utf-8") == "new"


@weaver_test()
def test_a_recorded_folder_refusal_fails_and_leaves_the_bookmark(tmp_path):
    """``load()`` records the refusal as failed, advances no bookmark and
    keeps staging, exactly as the unrecorded load returns it."""

    writer = Recording()
    Sales__Return.threshold = None
    Sales__Return.files = _staged(9, 1)
    folder = Sales__Return(
        object(), lakehouse=mounted_lakehouse("Sales_LH", tmp_path)
    ).with_catalogue(never("Sales.Return", files=True, writer=writer))

    result = folder.load(fault_tolerant=True)

    assert result.is_refusal
    assert result.bookmark_datetime is None
    assert [row["result"] for row in writer.rows("LoadStatus")] == [FAILED]
    assert [row["result"] for row in writer.rows("Log")] == [FAILED]
    assert not writer.rows("Bookmark")
    assert (folder._staging_path() / "notes0.txt").exists()
    assert not (folder.path() / "month0.csv").exists()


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
            text.replace(
                "Lineage:", f"Reject percentage threshold: {value}\n\nLineage:", 1
            ),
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
@pytest.mark.parametrize("value", [None, 0, 20])
def test_the_table_dictionary_records_the_threshold_a_table_loads_with(tmp_path, value):
    tables, _folders = _recorded(tmp_path, value)

    expected = DEFAULT_REJECT_THRESHOLD if value is None else value
    assert tables["Customer"]["reject_percentage_threshold"] == expected


#: Every threshold the table dictionary records, by column, with its default.
THRESHOLDS = {
    "delete_percentage_threshold": ("Delete percentage threshold", 5),
    "update_percentage_threshold": ("Update percentage threshold", 20),
    "stability_row_threshold": ("Stability row threshold", 1_000_000),
    "reject_percentage_threshold": ("Reject percentage threshold", 5),
}


@weaver_test()
def test_the_table_dictionary_records_every_effective_threshold(tmp_path):
    """Declared values where declared, and the defaults a load applies where
    not, so the catalogue says what each load is held to."""

    def declare(root: Path) -> None:
        document = root / "Lakehouse" / "Raw" / "Tables" / "DWG__Customer.py"
        text = document.read_text(encoding="utf-8")
        document.write_text(
            text.replace(
                "Lineage:",
                "Delete percentage threshold: 2\n\nStability row threshold: 10\n\n"
                "Lineage:",
                1,
            ),
            encoding="utf-8",
        )

    tables, folders = _recorded(tmp_path, None, edit=declare)

    customer = tables["Customer"]
    assert {column: customer[column] for column in THRESHOLDS} == {
        "delete_percentage_threshold": 2,
        "update_percentage_threshold": 20,
        "stability_row_threshold": 10,
        "reject_percentage_threshold": 5,
    }
    view = tables["ActiveCustomer"]
    assert {column: view[column] for column in THRESHOLDS} == dict.fromkeys(THRESHOLDS)
    # A folder has no stability thresholds, only the reject threshold.
    assert all("delete_percentage_threshold" not in row for row in folders)
    assert {row["reject_percentage_threshold"] for row in folders} == {5}


@weaver_test()
def test_the_public_columns_are_numeric_and_nullable():
    for column, (public, _default) in THRESHOLDS.items():
        found = next(one for one in TABLE_DICTIONARY.columns if one.name == column)
        assert found.public_name == public
        assert found.warehouse_type == "bigint"
        assert not found.not_null
    (folder,) = (
        one for one in FOLDER_DICTIONARY.columns if one.name.endswith("_threshold")
    )
    assert folder.public_name == "Reject percentage threshold"


@weaver_test()
def test_a_folder_records_it_and_a_view_records_nothing(tmp_path):
    tables, folders = _recorded(tmp_path, 20)

    assert tables["ActiveCustomer"]["object_type"] == "view"
    assert tables["ActiveCustomer"]["reject_percentage_threshold"] is None
    assert folders
    assert {row["reject_percentage_threshold"] for row in folders} == {5}


@weaver_test()
def test_a_table_nothing_loads_records_nothing(tmp_path):
    def manual(root: Path) -> None:
        (root / "Lakehouse" / "Raw" / "Tables" / "DWG.Adjustment.sql").write_text(
            "/*\nTable ID: DWG.Adjustment\n\nDescription: Manual adjustments.\n\n"
            "Lineage: Entered by hand.\n\nDependencies: []\n\n"
            "Has load procedure: false\n\nSchema:\n  AdjustmentId: integer\n*/\n"
            "select 1 as AdjustmentId;\n",
            encoding="utf-8",
        )

    tables, _folders = _recorded(tmp_path, None, edit=manual)

    assert tables["Adjustment"]["reject_percentage_threshold"] is None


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
            if column.name not in THRESHOLDS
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
        "reject-threshold-upgrade",
    )
    upgrade = next(
        action
        for _, _, action in bundle.plan.actions()
        if action.id == "upgrade-catalogue"
    )
    sql = bundle.store.read(bundle.location / upgrade.payload).decode()

    assert set(catalogue.schema_additions) == {
        *(("TableDictionary", public) for public, _default in THRESHOLDS.values()),
        ("FolderDictionary", "Reject percentage threshold"),
    }
    for public, _default in THRESHOLDS.values():
        assert f"ALTER TABLE [_].[TableDictionary] ADD [{public}] bigint NULL;" in sql
    assert (
        "ALTER TABLE [_].[FolderDictionary] ADD [Reject percentage threshold] "
        "bigint NULL;" in sql
    )
    assert "DROP " not in sql
    assert "DELETE FROM" not in sql
