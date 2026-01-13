#!/usr/bin/env python3
import json
import sys
from pathlib import Path


def _write_output(path: str, payload: dict) -> None:
    Path(path).write_text(json.dumps(payload, ensure_ascii=True), encoding="utf-8")


def _handle_exec(args: list[str]) -> int:
    output_path = None
    schema_path = None
    i = 0
    while i < len(args):
        if args[i] == "--output-last-message":
            output_path = args[i + 1]
            i += 2
            continue
        if args[i] == "--output-schema":
            schema_path = args[i + 1]
            i += 2
            continue
        i += 1

    if not output_path:
        return 0

    payload: dict[str, object] = {"message": "ok"}
    if schema_path:
        name = Path(schema_path).name
        if "plan" in name:
            payload = {
                "overview": "plan",
                "tasks": [],
                "test_plan": "",
                "done_definition": "",
            }
        elif "review" in name:
            payload = {
                "verdict": "APPROVE",
                "summary": "ok",
                "blocking_issues": [],
                "non_blocking_issues": [],
                "suggested_next_steps": [],
            }
        elif "documenter" in name:
            payload = {
                "architecture_diagram": "flowchart TD\\nA-->B",
                "data_flow_diagram": "flowchart TD\\nA-->B",
                "changes_summary": [],
                "design_decisions": [],
            }
        elif "explainer" in name:
            payload = {
                "overview": "overview",
                "step_by_step": [],
                "patterns_used": [],
                "glossary": [],
                "faq": [],
                "next_steps": [],
            }

    _write_output(output_path, payload)
    return 0


def main() -> int:
    args = sys.argv[1:]
    if not args:
        return 0
    if args[:2] == ["login", "status"]:
        print("logged in")
        return 0
    if args[0] == "--version":
        print("fake_codex 0.0.1")
        return 0
    if args[0] == "exec":
        return _handle_exec(args[1:])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
