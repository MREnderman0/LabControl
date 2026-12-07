"""Formal runtime/session and evidence lifecycle shared by SDK hardware checks."""

from __future__ import annotations

import hashlib
import json
import platform
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.instruments import jsonable, utc_now
from lab_control.storage.hardware_documents import refresh_after_batch
from lab_control.storage.hardware_records import atomic_json, normalize, publish_report
from lab_control.storage.repository import application_home


def result_exit_code(folder: Path) -> int:
    report = json.loads((folder / "results.json").read_text(encoding="utf-8"))
    return int(any(stage.get("status") in {"failed", "blocked"} for stage in report["stages"].values()))


class SdkBatch:
    def __init__(self, config, model: str, scope: str):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", config.expected_serial):
            raise ValueError("An explicit safe asset serial is required")
        self.config, self.model = config, model
        self.folder = (
            application_home()
            / "hardware-tests"
            / (model + "-" + config.expected_serial)
            / (datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-sdk-acceptance")
        )
        self.folder.mkdir(parents=True, exist_ok=False)
        self.report = {
            "adapter_id": config.adapter,
            "model": model,
            "config": jsonable(config),
            "resource": config.resource,
            "scope": scope,
            "started_at": utc_now(),
            "stages": {},
            "operations": [],
            "final_state": "Not yet queried",
        }
        source = Path(__file__).resolve().parents[2]
        self.report["source_sha256"] = {
            path.relative_to(source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(source.rglob("*.py"))
        }
        self.report["environment"] = {"python": sys.version, "platform": platform.platform()}
        self.runtime: ApplicationRuntime | None = None
        self.key = ""
        self.phase = "compatibility_connection"
        self.adapter: Any = None
        self.trace_sequence = -1
        self.save()

    def save(self):
        if self.adapter is not None:
            entries = list(self.adapter.io_trace)
            atomic_json(self.folder / "sdk-calls.json", entries)
            with (self.folder / "sdk-calls.jsonl").open("a", encoding="utf-8") as stream:
                for entry in entries:
                    sequence = entry.get("sequence", -1)
                    if sequence > self.trace_sequence:
                        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
                        self.trace_sequence = sequence
        atomic_json(self.folder / "results.json", self.report)

    def mark(self, phase, status="passed", **evidence):
        self.report["stages"][phase] = {"status": status, **jsonable(evidence)}
        self.save()

    def __enter__(self):
        try:
            self.runtime = ApplicationRuntime((self.config,), hardware=True)
            self.key = self.runtime.add(self.config)
            identity = self.runtime.connect(self.key, configure_acquisition=False).result(30)
            self.adapter = self.runtime.sessions.sessions[self.key].adapter
            self.report["identity"] = jsonable(identity)
            self.mark("identity")
            self.mark("compatibility_connection")
            return self
        except Exception as exc:
            self.__exit__(type(exc), exc, exc.__traceback__)
            raise

    def call(self, operation, argument=None):
        assert self.runtime is not None
        record = {"at": utc_now(), "operation": operation, "argument": jsonable(argument)}
        self.report["operations"].append(record)
        try:
            result = self.runtime.sessions.submit(self.key, operation, argument).result(15)
            record["result"] = jsonable(result)
            return result
        except Exception as exc:
            record["error"] = str(exc)
            raise
        finally:
            self.save()

    def __exit__(self, kind, exc, tb):
        if exc:
            self.mark(self.phase, "failed", reason=str(exc))
        if self.runtime is not None:
            try:
                if self.adapter is None and self.key in self.runtime.sessions.sessions:
                    self.adapter = self.runtime.sessions.sessions[self.key].adapter
                self.runtime.close()
            except Exception as cleanup:
                self.report["cleanup_error"] = str(cleanup)
        for stage in ("enumeration", "reconnection", "physical_output"):
            self.report["stages"].setdefault(stage, {"status": "not_tested"})
        self.report["finished_at"] = utc_now()
        self.save()
        publish_report(
            self.folder,
            lambda r: normalize(
                r,
                adapter_id=self.config.adapter,
                model=self.model,
                stage_names={},
                expected_models=(self.model,),
            ),
        )
        rows = [f"# {self.model} 硬件验收", "", self.report["scope"], "", "| 项目 | 结果 |", "| --- | --- |"]
        rows.extend(f"| {name} | {item['status']} |" for name, item in self.report["stages"].items())
        rows.extend(
            [
                "",
                "原始请求、回读、恢复及最终状态见 [results.json](results.json)。",
                "SDK 调用见 [sdk-calls.json](sdk-calls.json)。物理精度仅在有外部标准时另行判定。",
                "",
            ]
        )
        (self.folder / "record.md").write_text("\n".join(rows), encoding="utf-8")
        refresh_after_batch(self.folder)
        return False
