"""Durable request deduplication and artifact references; never stores curve arrays."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from lab_control.domain.instruments import DeviceError, jsonable


class MissingTaskError(LookupError):
    """Updating a missing row does not constitute a durable journal entry."""


class AgentLedger:
    def __init__(self, repository) -> None:
        self.repository = repository
        with repository.lock, repository.db:
            repository.db.execute(
                "CREATE TABLE IF NOT EXISTS agent_tasks "
                "(id TEXT PRIMARY KEY, client TEXT NOT NULL, request TEXT NOT NULL, "
                "fingerprint TEXT NOT NULL, document TEXT NOT NULL, UNIQUE(client, request))"
            )
            repository.db.execute(
                "CREATE TABLE IF NOT EXISTS agent_artifacts (id TEXT PRIMARY KEY, document TEXT NOT NULL)"
            )
            repository.db.execute(
                "CREATE TABLE IF NOT EXISTS agent_request_aliases "
                "(client TEXT, request TEXT, fingerprint TEXT, task_id TEXT, PRIMARY KEY(client, request))"
            )
        # A new process cannot know whether a previously accepted command reached
        # the instrument. Keep its idempotency key and evidence, never replay it.
        for task in self.tasks(active_only=True):
            task.update(
                state="interrupted", error="软件已重启；上次操作最终状态需核对", code="outcome_unknown"
            )
            self.update(task)

    @staticmethod
    def fingerprint(value: Any) -> str:
        payload = json.dumps(jsonable(value), sort_keys=True, ensure_ascii=False, allow_nan=False)
        return hashlib.sha256(payload.encode()).hexdigest()

    def find_request(self, client: str, request: str, fingerprint: str) -> dict | None:
        with self.repository.lock:
            row = self.repository.db.execute(
                "SELECT fingerprint, document FROM agent_tasks WHERE client=? AND request=?",
                (client, request),
            ).fetchone()
        if row is None:
            with self.repository.lock:
                alias = self.repository.db.execute(
                    "SELECT fingerprint, task_id FROM agent_request_aliases WHERE client=? AND request=?",
                    (client, request),
                ).fetchone()
            if alias is None:
                return None
            if alias[0] != fingerprint:
                raise DeviceError("request_id 已用于不同请求", "request_conflict")
            return self.get(alias[1])
        task = json.loads(row[1])
        if row[0] != fingerprint and task.get("original_request_fingerprint") != fingerprint:
            raise DeviceError("request_id 已用于不同请求", "request_conflict")
        return task

    def find_stop(self, client: str, request: str, grant: str, target: str) -> dict | None:
        """Recover the original device even if the GUI monitor has been replaced."""
        with self.repository.lock:
            row = self.repository.db.execute(
                "SELECT document FROM agent_tasks WHERE client=? AND request=?", (client, request)
            ).fetchone()
            device = json.loads(row[0])["device_id"] if row else ""
            fingerprint = self.fingerprint([grant, device, "stop", {"task_id": target}])
            return self.find_request(client, request, fingerprint)

    def alias(self, client: str, request: str, fingerprint: str, task_id: str) -> None:
        with self.repository.lock, self.repository.db:
            self.repository.db.execute(
                "INSERT INTO agent_request_aliases VALUES (?,?,?,?)", (client, request, fingerprint, task_id)
            )

    def insert(self, task: dict, fingerprint: str) -> None:
        with self.repository.lock, self.repository.db:
            self.repository.db.execute(
                "INSERT INTO agent_tasks VALUES (?, ?, ?, ?, ?)",
                (
                    task["id"],
                    task["client_id"],
                    task["request_id"],
                    fingerprint,
                    json.dumps(jsonable(task), ensure_ascii=False, allow_nan=False),
                ),
            )

    def update(self, task: dict) -> None:
        with self.repository.lock, self.repository.db:
            cursor = self.repository.db.execute(
                "UPDATE agent_tasks SET document=? WHERE id=?",
                (json.dumps(jsonable(task), ensure_ascii=False, allow_nan=False), task["id"]),
            )
            if cursor.rowcount != 1:
                raise MissingTaskError(task["id"])

    def get(self, task_id: str) -> dict:
        with self.repository.lock:
            row = self.repository.db.execute(
                "SELECT document FROM agent_tasks WHERE id=?", (task_id,)
            ).fetchone()
        if row is None:
            raise DeviceError("任务不存在", "task_not_found")
        return json.loads(row[0])

    def tasks(
        self, *, active_only: bool = False, history_only: bool = False, limit: int = 200, offset: int = 0
    ) -> list[dict]:
        with self.repository.lock:
            # The restart pass must see all active rows, including older requests.
            query = "SELECT document FROM agent_tasks"
            if active_only or history_only:
                operator = "NOT IN" if history_only else "IN"
                query += (
                    f" WHERE json_extract(document, '$.state') {operator} (SELECT value FROM json_each(?))"
                )
            query += " ORDER BY rowid DESC"
            params: tuple[Any, ...] = (json.dumps(sorted(ACTIVE)),) if active_only or history_only else ()
            if not active_only:
                query += " LIMIT ? OFFSET ?"
                params += (limit, offset)
            rows = self.repository.db.execute(query, params).fetchall()
        return [json.loads(row[0]) for row in rows]

    def save_artifact(self, value: dict) -> None:
        self.save_artifacts([value])

    def save_artifacts(self, values: list[dict]) -> None:
        with self.repository.lock, self.repository.db:
            self.repository.db.executemany(
                "INSERT OR REPLACE INTO agent_artifacts VALUES (?, ?)",
                [(value["id"], json.dumps(value, ensure_ascii=False)) for value in values],
            )

    def artifacts(self, task_id: str = "") -> list[dict]:
        with self.repository.lock:
            query = "SELECT document FROM agent_artifacts"
            if task_id:
                query += " WHERE json_extract(document, '$.task_id') = ?"
            rows = self.repository.db.execute(
                query + " ORDER BY rowid DESC", (task_id,) if task_id else ()
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def artifact(self, artifact_id: str) -> tuple[dict, Path]:
        with self.repository.lock:
            row = self.repository.db.execute(
                "SELECT document FROM agent_artifacts WHERE id=?", (artifact_id,)
            ).fetchone()
        if row is None:
            raise DeviceError("产物不存在", "artifact_not_found")
        value = json.loads(row[0])
        path, root = Path(value["path"]).resolve(), Path(value["root"]).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise DeviceError("产物已移动或路径不在登记目录内", "artifact_unavailable")
        # A registered regular file must not turn into a link to a different file.
        if str(path) != value["path"]:
            raise DeviceError("产物路径已变化", "artifact_unavailable")
        return value, path


ACTIVE = frozenset({"accepted", "running", "stopping", "binary_saved", "converting"})
