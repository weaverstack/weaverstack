from __future__ import annotations

import base64
import importlib
import json
from types import SimpleNamespace

import pytest
from support.weaver_test import weaver_test

from weaver.config import DEFAULT_FILE
from weaver.declaration.model import WeaverItemId
from weaver.errors import CommandError
from weaver.workspaces import TargetDeclaration, Workspace

CLI_MAIN = importlib.import_module("weaver_cli.main")


PROJECT = """\
workspace: Analytics
environment: Weaver
catalogue: Warehouse/Weaver
targets:
  Lakehouse/Sales: Sales_Dev
"""


def _notebook_part(dependencies: dict) -> dict:
    content = {"cells": [], "metadata": {"dependencies": dependencies}}
    return {
        "path": "notebook-content.ipynb",
        "payload": base64.b64encode(json.dumps(content).encode()).decode(),
        "payloadType": "InlineBase64",
    }


class RecordedFabric:
    """Answers the notebook run's REST calls and records what is submitted."""

    def __init__(self, dependencies: dict | None = None) -> None:
        self.dependencies = dependencies or {}
        self.parts: list[dict] | None = None
        #: Answer the definition request as a long-running operation, with
        #: this operation ID header (``None`` omits the header).
        self.operation: str | None = None
        self.asynchronous = False
        self.waited: list = []
        self.submitted: list[dict] = []
        self.definitions_read = 0

    def _definition(self) -> dict:
        parts = self.parts
        if parts is None:
            parts = [_notebook_part(self.dependencies)]
        return {"definition": {"parts": parts}}

    def request(self, method, path, payload=None, expected=(), **_kwargs):
        if path.endswith("/getDefinition?format=ipynb"):
            self.definitions_read += 1
            if self.asynchronous:
                headers = (
                    {"x-ms-operation-id": self.operation} if self.operation else {}
                )
                return SimpleNamespace(status_code=202, headers=headers)
            body = self._definition()
            return SimpleNamespace(status_code=200, headers={}, json=lambda: body)
        assert "/jobs/execute/instances" in path, path
        self.submitted.append(payload)
        return SimpleNamespace(status_code=202, headers={"Location": "job/1"})

    def wait_for_operation(self, response):
        self.waited.append(response)

    def get_json(self, url):
        if url == f"operations/{self.operation}/result":
            return self._definition()
        return {"status": "Completed"}


def _ref(item_id: str, workspace_id: str = "analytics-id") -> dict:
    return {"referenceType": "ById", "itemId": item_id, "workspaceId": workspace_id}


@pytest.fixture
def fabric(monkeypatch):
    """Fabric with the items the run names; each item's id spells its name."""

    module = importlib.import_module("weaver.fabric.notebooks")
    workspaces = {}

    def find_workspace(name, *, client):
        return workspaces.setdefault(
            name, SimpleNamespace(id=f"{name.lower()}-id", name=name)
        )

    def find_item(owner, name, *, item_type, client):
        return SimpleNamespace(
            id=f"{item_type.lower()}-{name}", name=name, workspace_id=owner.id
        )

    monkeypatch.setattr(module, "find_workspace", find_workspace)
    monkeypatch.setattr(module, "find_item", find_item)
    recorded = RecordedFabric()
    monkeypatch.setattr(module, "FabricClient", lambda: recorded)
    return recorded


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / DEFAULT_FILE).write_text(PROJECT, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run(*words: str) -> int:
    return CLI_MAIN.main(["fabric", "notebook", "run", "Refresh", "--no-wait", *words])


def _submitted(fabric) -> dict:
    (payload,) = fabric.submitted
    return payload["executionData"]["computeConfiguration"]


@weaver_test()
def test_a_named_workspace_runs_with_its_project_configuration(project, fabric):
    """`--workspace` naming the project's workspace still reads its file."""

    assert _run("--workspace", "Analytics") == 0

    assert _submitted(fabric) == {
        "defaultLakehouse": _ref("lakehouse-Sales_Dev"),
        "attachedEnvironment": _ref("environment-Weaver"),
    }


@weaver_test()
def test_a_named_configuration_file_runs_with_its_settings(fabric, tmp_path):
    config = tmp_path / "elsewhere.yml"
    config.write_text(PROJECT, encoding="utf-8")

    assert _run("--workspace", "Analytics", "--workspace-config", str(config)) == 0

    assert _submitted(fabric) == {
        "defaultLakehouse": _ref("lakehouse-Sales_Dev"),
        "attachedEnvironment": _ref("environment-Weaver"),
    }


@weaver_test()
def test_the_notebooks_own_bindings_come_before_the_configuration(project, fabric):
    fabric.dependencies = {
        "lakehouse": {
            "default_lakehouse": "bound-lakehouse",
            "default_lakehouse_name": "Bound",
            "default_lakehouse_workspace_id": "other-id",
        },
        "environment": {"environmentId": "bound-environment"},
    }

    assert _run() == 0

    assert _submitted(fabric) == {
        "defaultLakehouse": _ref("bound-lakehouse", "other-id"),
        "attachedEnvironment": _ref("bound-environment"),
    }


@pytest.mark.parametrize("unset", ["", None, "00000000-0000-0000-0000-000000000000"])
@weaver_test()
def test_a_binding_without_a_workspace_is_in_the_notebooks_own(project, fabric, unset):
    fabric.dependencies = {
        "lakehouse": {
            "default_lakehouse": "bound-lakehouse",
            "default_lakehouse_workspace_id": unset,
        },
        "environment": {"environmentId": "bound-environment", "workspaceId": unset},
    }

    assert _run() == 0

    assert _submitted(fabric) == {
        "defaultLakehouse": _ref("bound-lakehouse"),
        "attachedEnvironment": _ref("bound-environment"),
    }


@weaver_test()
def test_a_definition_read_as_an_operation_gives_the_notebooks_bindings(
    project, fabric
):
    fabric.asynchronous = True
    fabric.operation = "operation-1"
    fabric.dependencies = {
        "lakehouse": {"default_lakehouse": "bound-lakehouse"},
        "environment": {"environmentId": "bound-environment"},
    }

    assert _run() == 0

    assert len(fabric.waited) == 1
    assert _submitted(fabric) == {
        "defaultLakehouse": _ref("bound-lakehouse"),
        "attachedEnvironment": _ref("bound-environment"),
    }


@weaver_test()
def test_a_definition_operation_without_an_id_is_refused_before_submission(
    project, fabric, capsys
):
    fabric.asynchronous = True

    assert _run() != 0

    assert "without returning an operation ID" in capsys.readouterr().err
    assert fabric.waited == []
    assert fabric.submitted == []


@weaver_test()
def test_an_empty_notebook_part_binds_nothing(project, fabric):
    fabric.parts = [{"path": "notebook-content.ipynb", "payload": ""}]

    assert _run() == 0

    assert _submitted(fabric) == {
        "defaultLakehouse": _ref("lakehouse-Sales_Dev"),
        "attachedEnvironment": _ref("environment-Weaver"),
    }


@pytest.mark.parametrize(
    "payload",
    ["not base64!", base64.b64encode(b"{not json").decode()],
)
@weaver_test()
def test_an_unreadable_notebook_definition_is_a_fabric_error(
    project, fabric, capsys, payload
):
    fabric.parts = [{"path": "notebook-content.ipynb", "payload": payload}]

    assert _run() != 0

    assert "not a readable .ipynb file" in capsys.readouterr().err
    assert fabric.submitted == []


@pytest.mark.parametrize(
    "content", [["cells"], {"metadata": None}, {"metadata": {"dependencies": "x"}}]
)
@weaver_test()
def test_a_notebook_without_dependency_metadata_binds_nothing(project, fabric, content):
    payload = base64.b64encode(json.dumps(content).encode()).decode()
    fabric.parts = [{"path": "notebook-content.ipynb", "payload": payload}]

    assert _run() == 0

    assert _submitted(fabric) == {
        "defaultLakehouse": _ref("lakehouse-Sales_Dev"),
        "attachedEnvironment": _ref("environment-Weaver"),
    }


@weaver_test()
def test_explicit_values_win_over_the_notebook_and_the_configuration(project, fabric):
    fabric.dependencies = {
        "lakehouse": {"default_lakehouse": "bound-lakehouse"},
        "environment": {"environmentId": "bound-environment"},
    }

    assert _run("--lakehouse", "Scratch", "--environment", "Tools/Runtime") == 0

    assert _submitted(fabric) == {
        "defaultLakehouse": _ref("lakehouse-Scratch"),
        "attachedEnvironment": _ref("environment-Runtime", "tools-id"),
    }
    assert fabric.definitions_read == 0


@weaver_test()
def test_a_lakehouse_from_nowhere_is_refused_before_submission(
    fabric, tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)

    assert _run("--workspace", "Analytics") != 0

    assert "A Lakehouse is required to run this notebook" in capsys.readouterr().err
    assert fabric.submitted == []


@weaver_test()
def test_the_catalogue_is_not_treated_as_a_lakehouse(fabric):
    from weaver.fabric.notebooks import run_notebook

    workspace = Workspace(
        workspace="Analytics", catalogue="Warehouse/Weaver", environment="Weaver"
    )

    with pytest.raises(CommandError, match="Lakehouse is required"):
        run_notebook("Refresh", workspace=workspace, wait=False)
    assert fabric.submitted == []


@weaver_test()
def test_an_environment_from_nowhere_is_refused_before_submission(fabric):
    from weaver.fabric.notebooks import run_notebook

    workspace = Workspace(
        workspace="Analytics",
        targets={WeaverItemId.parse("Lakehouse/Sales"): TargetDeclaration("Sales")},
    )

    with pytest.raises(CommandError, match="Fabric Environment is required"):
        run_notebook("Refresh", workspace=workspace, wait=False)
    assert fabric.submitted == []


@weaver_test()
def test_notebook_failure_extracts_the_structured_provider_message(monkeypatch):
    module = importlib.import_module("weaver.fabric.notebooks")
    workspace = SimpleNamespace(id="workspace-id", name="Analytics")

    def find_item(owner, name, *, item_type, client):
        return SimpleNamespace(
            id=f"{item_type.lower()}-id",
            name=name,
            workspace_id=owner.id,
        )

    class Client:
        def request(self, *args, **kwargs):
            return SimpleNamespace(headers={"Location": "job/1"})

        def get_json(self, url):
            assert url == "job/1"
            return {
                "status": "Failed",
                "failureReason": {
                    "errorCode": "NotebookExecutionFailed",
                    "message": "Spark session unavailable",
                    "requestId": "request-1",
                },
            }

    monkeypatch.setattr(module, "find_workspace", lambda *_a, **_k: workspace)
    monkeypatch.setattr(module, "find_item", find_item)

    with pytest.raises(module.FabricError) as raised:
        module.run_notebook(
            "Refresh",
            workspace="Analytics",
            lakehouse="Sales",
            environment="Weaver",
            poll_interval=0,
            client=Client(),
        )

    assert str(raised.value) == "Notebook 'Refresh' Failed: Spark session unavailable"
    assert "{" not in str(raised.value)
