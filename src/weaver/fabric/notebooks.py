"""Deploy and execute Fabric notebooks from the optional desktop CLI."""

from __future__ import annotations

import base64
import time
from dataclasses import dataclass
from pathlib import Path

from ..errors import CommandError, reported_message
from .client import FabricClient, FabricError
from .resources import (
    ENVIRONMENT,
    LAKEHOUSE,
    NOTEBOOK,
    ItemNotFoundError,
    find_item,
    find_workspace,
)

_SUPPORTED = {
    ".ipynb": ("ipynb", "notebook-content.ipynb"),
    ".py": ("fabricGitSource", "notebook-content.py"),
}
_TERMINAL = {"completed", "failed", "cancelled", "canceled", "deduped"}
_SUCCEEDED = {"completed", "deduped"}


@dataclass(frozen=True)
class NotebookPushResult:
    workspace: str
    notebook: str
    notebook_id: str
    source: str
    action: str

    def to_mapping(self) -> dict:
        return self.__dict__.copy()


@dataclass(frozen=True)
class NotebookRunResult:
    workspace: str
    notebook: str
    notebook_id: str
    job_url: str
    status: str
    exit_value: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status.casefold() in _SUCCEEDED

    def to_mapping(self) -> dict:
        return self.__dict__.copy()


def push_notebook(
    source: str | Path,
    *,
    workspace: str,
    name: str | None = None,
    description: str | None = None,
    client: FabricClient | None = None,
) -> NotebookPushResult:
    """Create or update a Notebook definition without transporting its Resources."""

    source_path = Path(source).expanduser()
    if not source_path.is_file():
        raise CommandError(f"Notebook source was not found: {source_path}")
    try:
        definition_format, part_path = _SUPPORTED[source_path.suffix.casefold()]
    except KeyError as exc:
        raise CommandError(
            "Notebook source must use the .py or .ipynb extension."
        ) from exc
    notebook_name = name or source_path.stem
    client = client or FabricClient()
    physical_workspace = find_workspace(workspace, client=client)
    definition = {
        "definition": {
            "format": definition_format,
            "parts": [
                {
                    "path": part_path,
                    "payload": base64.b64encode(source_path.read_bytes()).decode(
                        "ascii"
                    ),
                    "payloadType": "InlineBase64",
                }
            ],
        }
    }
    try:
        notebook = find_item(
            physical_workspace, notebook_name, item_type=NOTEBOOK, client=client
        )
    except ItemNotFoundError:
        payload = {"displayName": notebook_name, **definition}
        if description:
            payload["description"] = description
        response = client.request(
            "POST",
            f"workspaces/{physical_workspace.id}/notebooks",
            payload=payload,
            expected=(200, 201, 202),
        )
        client.wait_for_operation(response)
        notebook = find_item(
            physical_workspace, notebook_name, item_type=NOTEBOOK, client=client
        )
        action = "created"
    else:
        response = client.request(
            "POST",
            f"workspaces/{physical_workspace.id}/notebooks/{notebook.id}/updateDefinition",
            payload=definition,
            expected=(200, 202),
        )
        client.wait_for_operation(response)
        action = "updated"
    return NotebookPushResult(
        workspace=physical_workspace.name,
        notebook=notebook.name,
        notebook_id=notebook.id,
        source=str(source_path),
        action=action,
    )


@dataclass(frozen=True)
class NotebookBindings:
    """The default Lakehouse and Environment a notebook names, as references."""

    lakehouse: dict | None = None
    environment: dict | None = None


def notebook_bindings(notebook, *, client: FabricClient) -> NotebookBindings:
    """Read the default Lakehouse and Environment the notebook is bound to."""

    response = client.request(
        "POST",
        f"workspaces/{notebook.workspace_id}/notebooks/{notebook.id}"
        "/getDefinition?format=ipynb",
        expected=(200, 202),
    )
    if response.status_code == 202:
        operation = response.headers.get("x-ms-operation-id")
        client.wait_for_operation(response)
        if not operation:
            raise FabricError(
                "Fabric returned the notebook definition without an operation ID."
            )
        body = client.get_json(f"operations/{operation}/result")
    else:
        body = response.json()
    return _bindings(body.get("definition") or {}, home=notebook.workspace_id)


def _bindings(definition: dict, *, home: str) -> NotebookBindings:
    import json

    for part in definition.get("parts") or ():
        if not str(part.get("path", "")).endswith(".ipynb"):
            continue
        content = json.loads(base64.b64decode(part.get("payload") or ""))
        dependencies = (content.get("metadata") or {}).get("dependencies") or {}
        lakehouse = dependencies.get("lakehouse") or {}
        environment = dependencies.get("environment") or {}
        return NotebookBindings(
            lakehouse=_by_id(
                lakehouse.get("default_lakehouse"),
                lakehouse.get("default_lakehouse_workspace_id") or home,
            ),
            environment=_by_id(
                environment.get("environmentId"), environment.get("workspaceId") or home
            ),
        )
    return NotebookBindings()


def _by_id(item_id, workspace_id) -> dict | None:
    if not item_id:
        return None
    return {"referenceType": "ById", "itemId": item_id, "workspaceId": workspace_id}


def run_notebook(
    name: str,
    *,
    workspace,
    lakehouse: str | None = None,
    environment=None,
    wait: bool = True,
    timeout: float = 7200.0,
    poll_interval: float = 10.0,
    client: FabricClient | None = None,
) -> NotebookRunResult:
    """Run a notebook with a resolved default Lakehouse and Environment.

    ``workspace`` is a Workspace name or a resolved ``Workspace``. Each of the
    Lakehouse and Environment is the one given here, else the one the notebook
    is bound to, else the workspace configuration's: its one Lakehouse target
    and its Environment.
    """

    from ..workspaces import EnvironmentRef, Workspace

    client = client or FabricClient()
    configured = (
        workspace
        if isinstance(workspace, Workspace)
        else Workspace(workspace=workspace)
    )
    physical_workspace = find_workspace(configured.workspace, client=client)
    notebook = find_item(physical_workspace, name, item_type=NOTEBOOK, client=client)
    bound = (
        NotebookBindings()
        if lakehouse is not None and environment is not None
        else notebook_bindings(notebook, client=client)
    )

    def reference(item) -> dict:
        return {
            "referenceType": "ById",
            "itemId": item.id,
            "workspaceId": item.workspace_id,
        }

    if lakehouse is None and bound.lakehouse is None:
        lakehouses = configured.configured_lakehouses
        if len(lakehouses) != 1:
            raise CommandError(
                "A Lakehouse is required to run this notebook. "
                "Use --lakehouse or configure exactly one Lakehouse for this workspace."
            )
        lakehouse = lakehouses[0]
    if lakehouse is not None:
        default_lakehouse = reference(
            find_item(physical_workspace, lakehouse, item_type=LAKEHOUSE, client=client)
        )
    else:
        default_lakehouse = bound.lakehouse

    if environment is None and bound.environment is None:
        environment = configured.environment
        if environment is None:
            raise CommandError(
                "A Fabric Environment is required to run this notebook. "
                "Use --environment or configure one for this workspace."
            )
    if environment is not None:
        environment_ref = EnvironmentRef.parse(environment)
        environment_workspace_name = environment_ref.owner(configured.workspace)
        environment_workspace = (
            physical_workspace
            if environment_workspace_name == configured.workspace
            else find_workspace(environment_workspace_name, client=client)
        )
        attached_environment = reference(
            find_item(
                environment_workspace,
                environment_ref.name,
                item_type=ENVIRONMENT,
                client=client,
            )
        )
    else:
        attached_environment = bound.environment

    payload = {
        "executionData": {
            "compute": "Spark",
            "computeConfiguration": {
                "defaultLakehouse": default_lakehouse,
                "attachedEnvironment": attached_environment,
            },
        }
    }
    response = client.request(
        "POST",
        f"workspaces/{physical_workspace.id}/notebooks/{notebook.id}/jobs/execute/instances?beta=false",
        payload=payload,
        expected=(202,),
    )
    job_url = response.headers.get("Location") or response.headers.get("location")
    if not job_url:
        raise FabricError(
            "Fabric accepted the notebook job without returning its location."
        )
    result = NotebookRunResult(
        workspace=physical_workspace.name,
        notebook=notebook.name,
        notebook_id=notebook.id,
        job_url=job_url,
        status="Accepted",
    )
    if not wait:
        return result

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(max(0.0, poll_interval))
        body = client.get_json(job_url)
        status = str(body.get("status") or body.get("state") or "Unknown")
        if status.casefold() not in _TERMINAL:
            continue
        result = NotebookRunResult(
            workspace=physical_workspace.name,
            notebook=notebook.name,
            notebook_id=notebook.id,
            job_url=job_url,
            status=status,
            exit_value=body.get("exitValue"),
        )
        if not result.succeeded:
            reason = (
                body.get("failureReason") or body.get("error") or "no reason returned"
            )
            message = reported_message(reason) or "no reason returned"
            raise FabricError(f"Notebook {name!r} {status}: {message}")
        return result
    raise FabricError(
        f"Notebook {name!r} did not finish within {int(timeout)} seconds."
    )
