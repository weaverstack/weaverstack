"""The dry-run summary states what a Build changes physically and what it loses.

Classification is a core function over the preview mapping; the CLI only
formats it. The full per-action listing stays behind ``--verbose``.
"""

import importlib
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from factories import full_estate
from support.weaver_test import weaver_test
from test_build_fixed_point_cycle import _bindings, _inventories, installed_catalogue
from test_build_preview_representation import preview
from test_procedure_prune_install import (
    HAND_WRITTEN,
    OLD_PROCEDURES,
    _after,
    _before,
    _plan,
)

from weaver.build_bundle.preview import physical_summary
from weaver.catalogue.state import Catalogue
from weaver.declaration import parse_item_repository
from weaver.errors import CommandError
from weaver.locations import Location
from weaver_cli.main import SUMMARY_NAME_LIMIT, build_parser

LAKEHOUSE = "Lakehouse-Sales--lakehouse-Sales_LH"
WAREHOUSE = "Warehouse-Reporting--warehouse-Reporting_WH"


def groups(summary, target):
    item = next(i for i in summary["items"] if i["target"] == target)
    return {
        (g["category"], g["object_kind"], g["detail"]): g["names"]
        for g in item["groups"]
    }


def edited(tmp_path):
    repository = full_estate(tmp_path / "repo")
    catalogue = installed_catalogue(repository)
    rows = {item: dict(tables) for item, tables in catalogue.rows.items()}
    for tables in rows.values():
        tables["Registry"] = tuple(
            dict(row, signature="previous") for row in tables["Registry"]
        )
    return preview(repository, tmp_path / "plan", Catalogue(rows))


@weaver_test()
def test_rebuilt_tables_and_folders_lose_data_and_replaced_views_update(tmp_path):
    summary = physical_summary(edited(tmp_path).to_mapping())
    sales = groups(summary, "Sales_LH")
    assert sales[("drop_data", "table", "rebuilt")] == ["DWG.Customer", "DWG.Summary"]
    # Weaver regenerates its runtime load code; only the authored folder loses data.
    assert sales[("drop_data", "folder", "rebuilt")] == ["Raw.CustomerCsv"]
    assert sales[("update", "folder", None)] == ["_.Load"]
    assert sales[("update", "view", None)] == ["DWG.ActiveCustomer"]
    assert "_.Bookmark" in sales[("update", "runtime_reference", None)]
    reporting = groups(summary, "Reporting_WH")
    assert reporting[("drop_data", "table", "rebuilt")] == ["Sales.Customer"]
    assert "Sales.Live" in reporting[("update", "view", None)]
    assert reporting[("update", "stored_procedure", None)]
    # A dropped and recreated object is one entry, never also a create.
    assert summary["counts"]["create"] == 0
    assert summary["counts"]["drop_data"] == 4
    assert summary["certification"]["withdraw_before_work"] == 26


@weaver_test()
def test_new_estate_summary_only_creates(tmp_path):
    repository = full_estate(tmp_path / "repo")
    bindings = _bindings()
    found = _inventories(
        repository, {b.item: b.to_bound_target() for b in bindings.entries}
    )
    empty = {
        i: replace(
            v,
            schemas=(),
            folder_schemas=(),
            tables=(),
            views=(),
            folders=(),
            files=(),
            procedures=(),
        )
        for i, v in found.items()
    }
    result = preview(repository, tmp_path / "plan", Catalogue({}), inventories=empty)
    summary = physical_summary(result.to_mapping())
    counts = summary["counts"]
    assert counts["create"] and not counts["drop_data"]
    assert not counts["drop_definition"]
    assert "DWG.Customer" in groups(summary, "Sales_LH")[("create", "table", None)]


@weaver_test()
def test_removed_table_is_data_lost_without_rebuild(tmp_path):
    from test_build_fixed_point_cycle import PRESENTED

    repository = full_estate(tmp_path / "repo")
    catalogue = installed_catalogue(repository)
    found = _inventories(
        repository, {b.item: b.to_bound_target() for b in _bindings().entries}
    )
    found = {
        i: replace(v, runtime_references=PRESENTED) if v.kind == "lakehouse" else v
        for i, v in found.items()
    }
    (tmp_path / "repo/Lakehouse/Sales/Tables/DWG.Summary.sql").unlink()
    repository = parse_item_repository(Location(str(tmp_path / "repo")))
    result = preview(repository, tmp_path / "plan", catalogue, inventories=found)
    sales = groups(physical_summary(result.to_mapping()), "Sales_LH")
    assert "DWG.Summary" in sales[("drop_data", "table", "removed")]


@weaver_test()
def test_pruned_procedures_are_definition_only_drops(tmp_path):
    _bundle, planned = _plan(
        _after(tmp_path),
        tmp_path,
        installed=_before(tmp_path),
        catalogue_from=_after(tmp_path / "claims"),
    )
    summary = physical_summary(planned.to_mapping())
    dropped = groups(summary, "Reporting_WH")[
        ("drop_definition", "stored_procedure", None)
    ]
    assert set(dropped) == OLD_PROCEDURES | set(HAND_WRITTEN)
    assert not [
        g
        for item in summary["items"]
        for g in item["groups"]
        if g["object_kind"] == "stored_procedure"
        and g["category"] != "drop_definition"
        and set(g["names"]) & set(dropped)
    ]


def action(kind, *changes, target=LAKEHOUSE, uncertainty=None):
    return {
        "kind": kind,
        "target_id": target,
        "resource_node_id": None,
        "uncertainty": uncertainty,
        "physical_changes": [
            {
                "target_id": target,
                "effect": effect,
                "object_kind": object_kind,
                "name": name,
                "object_id": f"Lakehouse/Sales/Tables/{name}",
                "classification": classification,
            }
            for effect, object_kind, name, classification in changes
        ],
    }


def mapping(actions, *, prohibited=(), objects=()):
    return {
        "plan": {
            "targets": [
                {
                    "id": LAKEHOUSE,
                    "item_name": "Sales_LH",
                    "logical_item_type": "Lakehouse",
                    "logical_item_name": "Sales",
                },
                {
                    "id": "semantic",
                    "item_name": "Sales_Model",
                    "logical_item_type": "SemanticModel",
                    "logical_item_name": "Sales",
                },
            ],
            "build_envelope": {"selection": {"prohibited": list(prohibited)}},
        },
        "objects": list(objects),
        "actions": actions,
        "no_op": not actions,
        "certification": {"withdraw_before_work": ["a"], "publish_after_success": []},
        "validation_definitions": {"publish": [{"object_id": "b"}], "remove": []},
        "omitted_nodes": [],
    }


def protected_object(name):
    return {
        "identity": f"Lakehouse/Sales/Tables/{name}",
        "classification": "prohibited",
        "target_id": LAKEHOUSE,
        "physical_name": name,
        "physical_area": "Tables",
    }


@weaver_test()
def test_shortcut_removal_and_materialisation_retain_their_source():
    summary = physical_summary(
        mapping(
            [
                action("drop_shortcut", ("remove", "table", "Raw.Borrowed", "drop")),
                action(
                    "materialise_mirror",
                    ("add", "table", "Raw.Kept", "materialise"),
                ),
            ],
            prohibited=["Lakehouse/Sales/Tables/Raw.Kept"],
            objects=[protected_object("Raw.Kept")],
        )
    )
    sales = groups(summary, "Sales_LH")
    assert sales == {
        ("drop_definition", "table", "shortcut"): ["Raw.Borrowed"],
        ("materialise", "table", None): ["Raw.Kept"],
        ("protected", "table", None): ["Raw.Kept"],
    }
    assert summary["protected_dropped"] == []
    assert summary["certification"] == {
        "withdraw_before_work": 1,
        "publish_after_success": 0,
    }
    assert summary["validation_definitions"] == {"publish": 1, "remove": 0}


@weaver_test()
def test_runtime_folder_removal_is_definition_only_and_authored_folder_loses_data():
    summary = physical_summary(
        mapping(
            [
                action(
                    "prune_folder",
                    ("remove", "folder", "_.Load", "drop"),
                    ("remove", "folder_schema", "_", "drop"),
                    ("remove", "folder", "Raw.Old", "drop"),
                )
            ]
        )
    )
    assert groups(summary, "Sales_LH") == {
        ("drop_data", "folder", "removed"): ["Raw.Old"],
        ("drop_definition", "folder", None): ["_.Load"],
        ("drop_definition", "folder_schema", None): ["_"],
    }


@weaver_test()
def test_a_protected_object_reached_by_a_removal_is_named():
    summary = physical_summary(
        mapping(
            [action("drop_table", ("remove", "table", "Raw.Kept", "drop"))],
            prohibited=["Lakehouse/Sales/Tables/Raw.Kept"],
            objects=[protected_object("Raw.Kept")],
        )
    )
    assert summary["protected_dropped"] == ["Lakehouse/Sales/Tables/Raw.Kept"]


@weaver_test()
def test_semantic_model_deployment_is_an_update_that_may_purge_model_data():
    deployed = action("semantic_model", target="semantic")
    summary = physical_summary(mapping([deployed]))
    assert groups(summary, "Sales_Model") == {
        ("update", "semantic_model", "model_data"): ["Sales_Model"]
    }


def fake_preview(preview_mapping):
    return SimpleNamespace(
        to_mapping=lambda: preview_mapping,
        plan=SimpleNamespace(
            execution=SimpleNamespace(workspace_name="Demo"), bundle_id="abc"
        ),
    )


@weaver_test()
def test_cli_summary_caps_names_and_hides_catalogue_decisions(capsys):
    cli = importlib.import_module("weaver_cli.main")
    count = SUMMARY_NAME_LIMIT + 3
    views = [("add", "view", f"DWG.V{n:02d}", "create") for n in range(count)]
    cli._print_build_summary(fake_preview(mapping([action("build_view", *views)])))
    output = capsys.readouterr().out
    assert "Lakehouse/Sales → Sales_LH" in output
    assert f"  CREATE\n    {count} views\n      DWG.V00\n" in output
    assert f"DWG.V{SUMMARY_NAME_LIMIT - 1:02d}" in output
    assert f"DWG.V{SUMMARY_NAME_LIMIT:02d}" not in output
    assert "      and 3 more" in output
    assert "Certification" not in output and "Validation definition" not in output
    assert (
        "1 certifications withdrawn, 0 published, 0 removed; "
        "1 validation definitions published, 0 removed"
    ) in output
    assert "none dropped" in output and "--json" in output


@pytest.mark.parametrize("verbose", [False, True])
@weaver_test()
def test_cli_verbose_restores_the_full_listing(tmp_path, monkeypatch, capsys, verbose):
    cli = importlib.import_module("weaver_cli.main")
    planned = edited(tmp_path)
    result = SimpleNamespace(
        to_mapping=lambda: {},
        dry_run=True,
        preview=planned,
        succeeded=True,
        errors=(),
    )
    session = SimpleNamespace(workspace=None)

    @contextmanager
    def running(*args, **kwargs):
        yield session

    monkeypatch.setattr(cli, "_resolve_workspace", lambda args: None)
    monkeypatch.setattr(cli, "_running_session", running)
    monkeypatch.setattr(cli, "_command_context", lambda workspace: {})
    monkeypatch.setattr(cli.weaver, "build", lambda *a, **k: result)
    args = build_parser().parse_args(
        ["build", str(tmp_path), "--dry-run"] + (["--verbose"] if verbose else [])
    )
    assert cli.handle_build(args) == 0
    output = capsys.readouterr().out
    assert ("Certification withdraw_before_work:" in output) is verbose
    assert ("DROP, data lost" in output) is not verbose
    assert "Build plan (dry run)" in output


@weaver_test()
def test_cli_verbose_requires_dry_run(monkeypatch):
    cli = importlib.import_module("weaver_cli.main")
    monkeypatch.setattr(
        cli, "_running_session", lambda *a, **k: pytest.fail("opened session")
    )
    args = build_parser().parse_args(["build", ".", "--verbose"])
    with pytest.raises(CommandError, match="--verbose requires --dry-run"):
        cli.handle_build(args)
