"""Distinguish implemented software entry points from reserved model placeholders offline."""

from __future__ import annotations

import argparse
import ast
import json
import re
from pathlib import Path

from lab_control.instruments.devices.catalog import load_definitions


def declared_entry(path: Path, names: tuple[str, ...]) -> str | None:
    """Inspect declarations only. Never execute an acceptance module or open a resource."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in names:
            body = node.body[1:] if ast.get_docstring(node) is not None else node.body
            if not body or (len(body) == 1 and isinstance(body[0], (ast.Raise, ast.Pass))):
                return "reserved"
            return node.name
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if (alias.asname or alias.name) in names:
                    return alias.asname or alias.name
    return None


def entry_status(definition) -> dict:
    directory = definition.root / "hardware"
    plan = (directory / "README.md").read_text(encoding="utf-8")
    default = directory / "readonly.py"
    entry = declared_entry(default, ("main", "verify")) if default.exists() else None
    result = {"state": "available", "reserved_readonly": entry == "reserved"}
    if entry and entry != "reserved":
        return {**result, "entry": "readonly." + entry}
    verify = directory / "verify.py"
    if callable(definition.readonly_check) and verify.exists():
        if declared_entry(verify, ("verify_readonly",)) == "verify_readonly":
            return {**result, "entry": "verify.verify_readonly"}
    if callable(definition.readonly_probe) and (directory / "preflight.py").exists():
        if declared_entry(directory / "preflight.py", ("preflight",)) == "preflight":
            return {**result, "entry": "preflight.preflight"}
    if verify.exists() and re.search(r"hardware\.verify\b[^\n]*--phase\s+readonly\b", plan):
        if declared_entry(verify, ("main",)) == "main":
            return {**result, "entry": "verify.main --phase readonly"}
    if entry == "reserved" and "not_tested" in plan:
        return {**result, "state": "reserved", "entry": None}
    raise ValueError("No usable read-only entry or documented pending placeholder")


def inventory(required=()) -> dict:
    entries, errors = {}, {}
    for adapter, definition in load_definitions().items():
        try:
            entries[adapter] = entry_status(definition)
        except (OSError, SyntaxError, ValueError) as exc:
            errors[adapter] = str(exc)
    for adapter in required:
        if entries.get(adapter, {}).get("state") != "available":
            errors.setdefault(adapter, "Required read-only entry is reserved or missing")
    return {"passed": not errors, "hardware_tested": False, "entries": entries, "errors": errors}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-entry", action="append", default=[], metavar="ADAPTER")
    report = inventory(parser.parse_args().require_entry)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
