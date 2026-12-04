"""``weaver catalogue-dashboard`` at the command line: what it passes and prints."""

from __future__ import annotations

import json

import pytest
from support.weaver_test import weaver_test

import weaver
from weaver.operations.catalogue_dashboard import (
    CatalogueDashboardResult,
    DashboardItem,
)
from weaver_cli import main


@pytest.fixture
def captured(monkeypatch, desktop_credential):
    seen: dict = {}

    def fake(**kwargs):
        seen.update(kwargs)
        catalogues = tuple(kwargs["catalogue"] or ("Demo/Warehouse/Weaver",))
        return CatalogueDashboardResult(
            workspace="Demo",
            catalogue=catalogues[0],
            catalogues=catalogues,
            mode="import" if kwargs["import_mode"] else "directLake",
            name=kwargs["name"] or "Estate",
            items=(DashboardItem("SemanticModel", "Estate", "updated", "id"),),
            sources=("_.Log",),
            warnings=("No connection reaches finance;Weaver.",)
            if kwargs["import_mode"]
            else (),
        )

    monkeypatch.setattr(weaver, "deploy_catalogue_dashboard", fake)
    return seen


def _run(*args):
    return main(
        ["catalogue-dashboard", "--workspace", "Demo", "--name", "Estate", *args]
    )


@weaver_test()
def test_each_catalogue_is_passed_in_order_and_direct_lake_is_the_default(
    captured, capsys
):
    assert (
        _run(
            "--catalogue",
            "Finance/Warehouse/Weaver",
            "--catalogue",
            "Central/Warehouse/Weaver",
        )
        == 0
    )

    assert captured["catalogue"] == [
        "Finance/Warehouse/Weaver",
        "Central/Warehouse/Weaver",
    ]
    assert captured["import_mode"] is False
    out = capsys.readouterr().out
    assert "over Direct Lake" in out
    assert out.index("Finance/Warehouse/Weaver") < out.index("Central/Warehouse/Weaver")


@weaver_test()
def test_import_mode_is_asked_for_and_reported(captured, capsys):
    assert (
        _run("--ImportMode", "--catalogue", "Finance/Warehouse/Weaver", "--json") == 0
    )

    assert captured["import_mode"] is True
    result = json.loads(capsys.readouterr().out)
    assert result["mode"] == "import"
    assert result["catalogues"] == ["Finance/Warehouse/Weaver"]
    assert result["warnings"] == ["No connection reaches finance;Weaver."]


@pytest.fixture
def exported(monkeypatch, desktop_credential):
    from weaver.operations.catalogue_dashboard import (
        CatalogueDashboardExport,
        ExportedPage,
    )

    seen: dict = {}

    def fake(path, **kwargs):
        seen.update(kwargs, path=path)
        return CatalogueDashboardExport(
            workspace="Demo",
            name=kwargs["name"] or "Estate",
            path=str(path),
            pages=(
                ExportedPage("workspaces", "Workspaces", "workspaces.html", 301203),
                ExportedPage("entities", "Entity dictionary", "entities.html", 2157253),
            ),
        )

    monkeypatch.setattr(weaver, "export_catalogue_dashboard", fake)
    return seen


@weaver_test()
def test_export_names_the_folder_and_each_page_it_wrote(exported, capsys):
    code = main(
        ["catalogue-dashboard", "export", "--workspace", "Demo", "--path", "out"]
    )

    assert code == 0
    assert exported["path"] == "out" and exported["name"] is None
    out = capsys.readouterr().out
    assert "Catalogue Dashboard  Estate  in Demo" in out
    assert "Exported to out" in out
    assert "entities.html" in out and "2,157,253 characters" in out
    assert "Open out/index.html" in out


@weaver_test()
def test_export_json_is_the_result_mapping(exported, capsys):
    code = main(
        [
            "catalogue-dashboard",
            "export",
            "--workspace",
            "Demo",
            "--name",
            "Estate",
            "--path",
            "out",
            "--json",
        ]
    )

    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["name"] == "Estate" and printed["path"] == "out"
    assert printed["pages"][1] == {
        "page": "entities",
        "title": "Entity dictionary",
        "file": "entities.html",
        "characters": 2157253,
    }


@weaver_test()
def test_the_bare_command_still_deploys(captured, capsys):
    assert _run() == 0
    assert captured["name"] == "Estate"


def _planned(mode="directLake", status="created"):
    return CatalogueDashboardResult(
        workspace="Demo",
        catalogue="Demo/Warehouse/Catalogue",
        catalogues=("Demo/Warehouse/Catalogue", "Finance/Warehouse/Weaver"),
        mode=mode,
        name="Estate Dashboard",
        items=(
            DashboardItem("SemanticModel", "Estate Dashboard", status),
            DashboardItem("Report", "Estate Dashboard", status),
        ),
        sources=tuple(f"_.Table{n}" for n in range(22)),
        dry_run=True,
    )


@weaver_test()
def test_a_dry_run_reads_as_the_shared_plan_frame():
    assert str(_planned()) == "\n".join(
        (
            "Catalogue dashboard plan (dry run) — Workspace Demo",
            "",
            "Estate Dashboard",
            "  Create",
            "    1 semantic model, refreshed after deployment",
            "    1 report",
            "",
            "Catalogues",
            "  Keep",
            "    2 catalogues, read over Direct Lake, never changed",
            "      Demo/Warehouse/Catalogue",
            "      Finance/Warehouse/Weaver",
            "",
            "Run weaver catalogue-dashboard without --dry-run to deploy it.",
            "Nothing was changed.",
            "--json gives every action.",
        )
    )


@weaver_test()
def test_creating_an_import_model_says_to_connect_first_and_repeats_the_flag():
    text = _planned(mode="import").summary()

    assert "  Create\n    1 semantic model, refreshed after deployment\n" in text
    assert "imported into the model, never changed" in text
    assert "create a cloud connection to each before deploying." in text
    assert "Updating the model clears" not in text
    assert (
        "Run weaver catalogue-dashboard --ImportMode without --dry-run to deploy it."
    ) in text


@weaver_test()
def test_more_catalogues_than_the_name_limit_end_in_a_count():
    from dataclasses import replace

    from weaver.dry_run import NAME_LIMIT

    many = tuple(f"Team{n:02d}/Warehouse/Weaver" for n in range(NAME_LIMIT + 2))
    text = replace(_planned(mode="import"), catalogues=many).summary()

    assert f"    {NAME_LIMIT + 2} catalogues, imported into the model" in text
    assert f"Team{NAME_LIMIT - 1:02d}/Warehouse/Weaver" in text
    assert f"Team{NAME_LIMIT:02d}/Warehouse/Weaver" not in text
    assert "      and 2 more\n" in text


@weaver_test()
def test_an_executed_dashboard_deployment_never_reads_as_a_plan():
    from dataclasses import replace

    executed = replace(_planned(), dry_run=False)
    for text in (str(executed), executed.summary()):
        assert text == repr(executed)
        assert "dry run" not in text and "Nothing was changed." not in text


@weaver_test()
def test_updating_an_import_model_says_its_data_is_imported_again():
    text = _planned(mode="import", status="updated").summary()

    assert "  Update\n    1 semantic model" in text
    assert "imported into the model, never changed" in text
    assert "Updating the model clears its imported data." in text
    assert "22" not in text and "tables" not in text
    assert not any(
        word.isupper() and word not in ("SQL",)
        for word in text.split()
        if len(word) > 1
    )


@weaver_test()
def test_the_cli_prints_the_dry_run_summary_and_json_stays_the_mapping(
    monkeypatch, desktop_credential, capsys
):
    monkeypatch.setattr(weaver, "deploy_catalogue_dashboard", lambda **_: _planned())

    assert _run("--dry-run") == 0
    assert capsys.readouterr().out == _planned().summary() + "\n"
    assert _run("--dry-run", "--json") == 0
    assert json.loads(capsys.readouterr().out) == _planned().to_mapping()
