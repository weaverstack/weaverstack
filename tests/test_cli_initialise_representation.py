"""Required destination, revisable wizard and setup rendering."""

import importlib
import io
import json

import pytest
from support.weaver_test import weaver_test

from weaver.errors import CommandError
from weaver.initialise import FabricItemOutcome, InitialiseReport
from weaver_cli.initialise import collect, equivalent_command, render
from weaver_cli.main import build_parser


class Typed(io.StringIO):
    def isatty(self):
        return True


def parse(*args):
    return build_parser().parse_args(["initialise", *args])


@weaver_test()
def test_project_folder_is_optional_for_wizard_and_explicit_for_unattended_setup():
    assert parse().project_folder is None
    assert parse("--project-folder", ".").project_folder == "."
    assert (
        build_parser()
        .parse_args(["initialize", "--project-folder", "project"])
        .project_folder
        == "project"
    )
    with pytest.raises(SystemExit):
        parse("project")
    with pytest.raises(CommandError, match="--project-folder"):
        collect(
            parse(
                "--workspace",
                "Analytics",
                "--warehouse",
                "Curated",
                "--non-interactive",
            ),
            ask=False,
        )


@weaver_test()
def test_wizard_explains_choices_and_defaults_to_source_only_and_deferred(capsys):
    args = parse("--project-folder", "project", "--workspace", "Analytics")
    collect(args, stdin=Typed("\n\nLanding\n\n1\n1\n\n"))
    assert args.catalogue == "Catalogue" and args.environment == "Weaver"
    assert args.lakehouse == "Landing" and args.warehouse is None
    assert args.example is None and args.publish_environment is False
    text = capsys.readouterr().out
    for phrase in (
        "Warehouse that stores",
        "Add packages to its definition",
        "Press Enter",
        "Change an answer",
        "Publish the Environment now? [y/N]",
    ):
        assert phrase in text
    assert "[skip]" not in text and "[Y/n]" not in text


@weaver_test()
def test_wizard_extends_a_project_without_asking_for_its_bindings(tmp_path, capsys):
    (tmp_path / "workspace-config.yml").write_text(
        "workspace: Analytics\n"
        "catalogue: Warehouse/Records\n"
        "environment: Runtime\n"
        "targets:\n"
        "  Warehouse/Operations: Operations\n"
    )
    args = parse(
        "--project-folder",
        str(tmp_path),
        "--workspace",
        "Analytics",
        "--lakehouse",
        "Landing",
        "--example",
        "Parcel",
    )
    collect(args, stdin=Typed("1\n\n"))
    assert (args.catalogue, args.environment) == ("Records", "Runtime")
    assert (args.lakehouse, args.warehouse) == ("Landing", "Operations")
    text = capsys.readouterr().out
    assert "Catalogue name" not in text and "Use an existing Environment" not in text


@weaver_test()
def test_wizard_can_edit_a_typo_before_continue():
    args = parse(
        "--project-folder",
        "project",
        "--workspace",
        "Analytics",
        "--catalogue",
        "Catalogue",
        "--environment",
        "Weaver",
        "--lakehouse",
        "Ladning",
        "--warehouse",
        "Curated",
    )
    collect(args, stdin=Typed("1\n2\n5\nLanding\n1\n\n"))
    assert args.lakehouse == "Landing"
    assert not getattr(args, "cancelled", False)


@weaver_test()
def test_cancel_returns_without_publication():
    args = parse(
        "--project-folder",
        "project",
        "--workspace",
        "Analytics",
        "--catalogue",
        "Catalogue",
        "--environment",
        "Weaver",
        "--lakehouse",
        "Landing",
        "--warehouse",
        "Curated",
    )
    collect(args, stdin=Typed("1\n3\n"))
    assert args.cancelled and not args.publish_environment


@weaver_test()
def test_existing_item_hints_and_environment_selection(capsys):
    args = parse("--project-folder", "project", "--workspace", "Analytics")
    collect(
        args,
        stdin=Typed("\n1\n1\nLanding\nCurated\n3\n1\nn\n"),
        environments=lambda workspace: ("Runtime",),
        items=lambda workspace, kind: (
            ("Landing",) if kind == "Lakehouse" else ("Curated",)
        ),
    )
    assert args.environment == "Runtime" and args.example
    assert "Existing: Landing" in capsys.readouterr().out


@weaver_test()
def test_invalid_lakehouse_answer_is_retried(capsys):
    args = parse("--project-folder", "project", "--workspace", "Analytics")
    collect(args, stdin=Typed("\n\n1\nLanding\n\n1\n1\n\n"))
    assert args.lakehouse == "Landing"
    assert "not a valid Fabric Lakehouse name" in capsys.readouterr().out


@weaver_test()
def test_non_interactive_validates_without_prompts(capsys):
    args = parse(
        "--project-folder",
        "project",
        "--workspace",
        "Analytics",
        "--warehouse",
        "Curated",
        "--non-interactive",
    )
    assert collect(args, ask=False) is False
    assert not capsys.readouterr().out
    with pytest.raises(CommandError):
        collect(parse("--project-folder", "project"), ask=False)


@weaver_test()
def test_exhausted_input_stops_the_wizard():
    with pytest.raises(CommandError, match="Input ended"):
        collect(parse("--project-folder", "project"), stdin=Typed(""))


@weaver_test()
def test_equivalent_command_includes_publication_and_is_parseable():
    import shlex

    args = parse(
        "--project-folder",
        "my project",
        "--workspace",
        "Analytics",
        "--warehouse",
        "Curated",
        "--publish-environment",
        "--example",
        "Sales",
    )
    replay = build_parser().parse_args(shlex.split(equivalent_command(args))[1:])
    assert (
        replay.project_folder == "my project"
        and replay.publish_environment
        and replay.non_interactive
    )


@weaver_test()
def test_deferred_render_names_normal_publish_and_next_commands(capsys):
    render(
        InitialiseReport(
            project_folder="project",
            workspace="Analytics",
            resources=(FabricItemOutcome("Environment", "Weaver", "created"),),
        )
    )
    text = capsys.readouterr().out
    assert "publication deferred" in text
    assert (
        "weaver fabric environment publish --path Environment/Weaver.Environment"
        in text
    )
    assert "--dev" not in text
    assert "\nNext:\n\n  cd project" in text
    assert "  weaver workflow full" in text
    assert "\nOr run individually:\n" in text
    assert all(
        "  weaver " + name in text for name in ("build", "load", "test", "health")
    )
    assert text.index("weaver workflow full") < text.index("Or run individually:")


@weaver_test()
@pytest.mark.parametrize(
    "items, when",
    [((), "the first load that runs Python"), (("Lakehouse",), "the first build")],
)
def test_deferred_render_says_when_to_publish(capsys, items, when):
    render(
        InitialiseReport(
            project_folder="project",
            workspace="Analytics",
            resources=(
                FabricItemOutcome("Environment", "Weaver", "created"),
                *(FabricItemOutcome(role, "Landing", "created") for role in items),
            ),
        )
    )
    assert f"Publish it before {when}.\n" in capsys.readouterr().out


@weaver_test()
def test_json_initialise_is_machine_mode_without_prompts(monkeypatch, tmp_path, capsys):
    cli = importlib.import_module("weaver_cli.main")
    prompts = importlib.import_module("weaver_cli.initialise")
    calls = []
    asked = []
    monkeypatch.setattr(cli, "_prefer_desktop_credential", lambda *_args: None)

    def collect_workspace(args, *, ask=True, **kwargs):
        asked.append(("workspace", ask))
        return False

    def collect(args, *, ask=True, **kwargs):
        asked.append(("project", ask))
        return False

    monkeypatch.setattr(prompts, "collect_workspace", collect_workspace)
    monkeypatch.setattr(prompts, "collect", collect)

    def initialise(path, **kwargs):
        calls.append((path, kwargs, kwargs["session"].machine_output))
        return InitialiseReport(project_folder=str(path), workspace="Analytics")

    monkeypatch.setattr(cli.weaver, "initialise", initialise)
    args = parse(
        "--project-folder",
        str(tmp_path),
        "--workspace",
        "Analytics",
        "--warehouse",
        "Curated",
        "--example",
        "Sales",
        "--json",
    )
    assert cli.handle_initialise(args) == 0
    assert asked == [("workspace", False), ("project", False)]
    assert calls[0][1]["example"] and calls[0][1]["publish_environment"] is False
    assert calls[0][2] is True
    assert json.loads(capsys.readouterr().out)["environment_publication"] == "deferred"


@weaver_test()
def test_cancel_in_handler_never_calls_initialise(monkeypatch, capsys):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from weaver.sessions.testing import TestSession
    from weaver.workspaces import Workspace

    cli = importlib.import_module("weaver_cli.main")
    args = parse(
        "--project-folder",
        "project",
        "--workspace",
        "Analytics",
        "--catalogue",
        "Catalogue",
        "--environment",
        "Weaver",
        "--lakehouse",
        "Landing",
        "--warehouse",
        "Curated",
    )
    monkeypatch.setattr(cli, "_prefer_desktop_credential", lambda *_args: None)
    monkeypatch.setattr(cli.sys, "stdin", Typed("1\n3\n"))
    monkeypatch.setattr(
        cli,
        "_running_session",
        lambda *a: nullcontext(
            TestSession(
                workspace=Workspace(workspace="Analytics"),
                resolver=SimpleNamespace(client=object()),
            )
        ),
    )
    monkeypatch.setattr(
        cli, "_initialise_once", lambda *a, **k: pytest.fail("cancelled wizard mutated")
    )
    assert cli.handle_initialise(args) == 0
    assert "cancelled" in capsys.readouterr().out


@pytest.mark.parametrize(
    "folder_answer,expected_folder",
    [("", "Production"), ("custom", "custom"), ("UAT", "UAT")],
)
@weaver_test()
def test_workspace_review_change_rediscovers_and_recollects_targets(
    monkeypatch, capsys, folder_answer, expected_folder
):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from weaver.sessions.testing import TestSession

    cli = importlib.import_module("weaver_cli.main")
    args = parse()
    monkeypatch.setattr(cli, "_prefer_desktop_credential", lambda *_args: None)
    monkeypatch.setattr(
        cli.sys,
        "stdin",
        Typed(
            f"UAT\n{folder_answer}\n\n1\n1\nUatLanding\nUatReporting\n1\n"
            "2\n2\nProduction\n"
            + ("\n" if not folder_answer else "")
            + "1\n1\nProdLanding\nProdReporting\n1\nn\n"
        ),
    )
    clients = {workspace: object() for workspace in ("UAT", "Production")}
    opened = TestSession()
    monkeypatch.setattr(
        opened,
        "resolver",
        lambda workspace: SimpleNamespace(client=clients[workspace.workspace]),
    )
    monkeypatch.setattr(cli, "_running_session", lambda *a: nullcontext(opened))
    discoveries = []

    def environments(workspace, *, client):
        assert client is clients[workspace]
        discoveries.append((workspace, "Environment"))
        return ("UatRuntime",) if workspace == "UAT" else ("ProdRuntime",)

    def items(workspace, kind, *, client):
        assert client is clients[workspace]
        discoveries.append((workspace, kind))
        return (f"{'Uat' if workspace == 'UAT' else 'Prod'}{kind}",)

    onboarding = importlib.import_module("weaver.initialise")
    monkeypatch.setattr(onboarding, "available_environments", environments)
    monkeypatch.setattr(onboarding, "available_items", items)
    requests = []

    def initialise(args, *, session):
        requests.append(
            (args.workspace, args.environment, args.lakehouse, args.warehouse)
        )
        return InitialiseReport(
            project_folder=args.project_folder,
            workspace=args.workspace,
            resources=(FabricItemOutcome("Environment", args.environment, "existing"),),
        )

    monkeypatch.setattr(cli, "_initialise_once", initialise)
    assert cli.handle_initialise(args) == 0
    assert requests == [("Production", "ProdRuntime", "ProdLanding", "ProdReporting")]
    assert discoveries == [
        (workspace, kind)
        for workspace in ("UAT", "Production")
        for kind in ("Environment", "Lakehouse", "Warehouse")
    ]
    text = capsys.readouterr().out
    assert text.count("Set up a Weaver project.") == 1
    assert args.project_folder == expected_folder
    assert text.index("Fabric workspace:") < text.index("Project folder [UAT]:")
    assert text.count("Project folder [Production]:") == (0 if folder_answer else 1)
    final_review = text.rsplit("\nProject\n", 1)[1]
    assert "Uat" not in final_review


@weaver_test()
def test_add_example_is_not_a_public_command():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["add-example"])


@weaver_test()
def test_workspace_option_starts_at_project_folder(capsys):
    args = parse("--workspace", "Analytics")
    collect(args, stdin=Typed("\n\n\nLanding\n\n1\n1\n\n"))
    assert args.project_folder == "Analytics"
    text = capsys.readouterr().out
    assert text.count("Set up a Weaver project.") == 1
    assert "Fabric workspace:" not in text
    assert (
        text.index("A project folder contains")
        < text.index("Project folder [Analytics]:")
        < text.index("Catalogue name")
    )
    assert "Examples: Curated, Silver" in text


def _planned(folder, **values):
    return InitialiseReport(
        project_folder=str(folder),
        workspace="Analytics",
        resources=(
            FabricItemOutcome("Catalogue", "Catalogue", "existing"),
            FabricItemOutcome("Environment", "Weaver", "existing"),
            FabricItemOutcome("Report", "Executive summary for the board", "planned"),
        ),
        files=("README.md", "workspace-config.yml"),
        dry_run=True,
        **values,
    )


@weaver_test()
def test_a_dry_run_reads_as_the_shared_plan_frame(tmp_path):
    (tmp_path / "README.md").write_text("# Analytics\n")

    assert str(_planned(tmp_path)) == "\n".join(
        (
            "Initialise plan (dry run) — Workspace Analytics",
            "",
            "Fabric items",
            "  Create",
            "    1 report: Executive summary for the board",
            "  Keep",
            "    Catalogue (already exists)",
            "    Environment Weaver (already exists)",
            "",
            f"Project files in {tmp_path}",
            "  Create",
            "    1 file: workspace-config.yml",
            "  Keep",
            "    1 file already there",
            "",
            "Environment Weaver is not published now; run weaver initialise "
            "--publish-environment (or publish later with weaver fabric "
            "environment publish).",
            "",
            "Run weaver initialise without --dry-run to apply this plan.",
            "Nothing was changed.",
            "--json gives every action.",
        )
    )


@weaver_test()
def test_a_dry_run_that_would_publish_says_so_and_names_the_example(tmp_path):
    from weaver.initialise import ExampleOutcome

    text = _planned(
        tmp_path,
        publish_requested=True,
        example=ExampleOutcome(generated=True, name="Sales"),
    ).summary()

    assert "2 files, including the Sales example's source: README.md" in text
    assert "Environment Weaver would be published" in text
    # The next step repeats the flag that asked for publication.
    assert (
        "Run weaver initialise --publish-environment without --dry-run to apply "
        "this plan."
    ) in text
    assert text.count("--publish-environment") == 1
    assert not any(
        word.isupper() and word not in ("SQL",)
        for word in text.split()
        if len(word) > 1
    )


@weaver_test()
def test_an_executed_initialise_never_reads_as_a_plan(tmp_path):
    from dataclasses import replace

    executed = replace(_planned(tmp_path), dry_run=False)
    for text in (str(executed), executed.summary()):
        assert text == repr(executed)
        assert "dry run" not in text and "Nothing was changed." not in text


@weaver_test()
def test_the_cli_prints_the_dry_run_summary_and_json_stays_the_mapping(
    tmp_path, capsys
):
    cli = importlib.import_module("weaver_cli.main")
    report = _planned(tmp_path)

    cli._report(parse("--dry-run"), report, asked=False)
    assert capsys.readouterr().out == report.summary() + "\n"

    cli._report(parse("--dry-run", "--json"), report, asked=False)
    assert json.loads(capsys.readouterr().out) == report.to_mapping()
    assert "publish_requested" not in report.to_mapping()
