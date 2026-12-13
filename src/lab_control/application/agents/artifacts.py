"""Register each completed task atomically and expose only authorized files."""

from __future__ import annotations

from typing import TYPE_CHECKING

from lab_control.domain.instruments import DeviceError

if TYPE_CHECKING:
    from lab_control.application.agents.service import AgentService


def register_artifacts(service: AgentService, task, folder):
    root = folder.resolve()
    if root.is_file():
        paths, root = [root], root.parent
    else:
        paths = root.rglob("*")
    entries = []
    for path in paths:
        resolved = path.resolve()
        if path.is_file() and resolved.is_relative_to(root) and not path.is_symlink():
            artifact_id = service.ledger.fingerprint([task["id"], str(resolved)])[:32]
            entries.append(
                {
                    "id": artifact_id,
                    "task_id": task["id"],
                    "device_id": task["device_id"],
                    "path": str(resolved),
                    "root": str(root),
                    "name": path.relative_to(root).as_posix(),
                    "size": path.stat().st_size,
                    "channels": task.get("channels", []),
                }
            )
    service.ledger.save_artifacts(entries)


def list_artifacts(service: AgentService, client, grant_id, task_id=""):
    service.policy.require_grant(client, grant_id)
    result = []
    for artifact in service.ledger.artifacts(task_id):
        try:
            service._check(
                client,
                grant_id,
                artifact["device_id"],
                "results",
                channels=tuple(artifact.get("channels", [])),
            )
        except DeviceError:
            continue
        result.append({k: v for k, v in artifact.items() if k not in {"path", "root"}})
    return result


def get_artifact(service: AgentService, client, grant_id, artifact_id):
    value, path = service.artifact_path(client, grant_id, artifact_id)
    return {
        "id": value["id"],
        "name": value["name"],
        "size": path.stat().st_size,
        "download_path": f"/artifacts/{artifact_id}?grant_id={grant_id}",
    }


def artifact_path(service: AgentService, client, grant_id, artifact_id):
    value, path = service.ledger.artifact(artifact_id)
    service._check(client, grant_id, value["device_id"], "results", channels=tuple(value.get("channels", [])))
    return value, path
