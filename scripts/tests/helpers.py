"""Shared fixtures and subprocess helpers for lxl-skills tests."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

SCRIPT = SCRIPTS_DIR / "checkpoint.py"
HTTP_SCRIPT = SCRIPTS_DIR / "http_suite.py"
SERVICE_SCRIPT = SCRIPTS_DIR / "service_verify.py"


def fixture_confirmation(scope=None):
    ddl = dict(mode="none")
    if "ddl" in (scope or {}).get("side_effects", []):
        ddl = dict(mode="execute", source="fixture-user#ddl", target=dict(server="fixture", database="fixture"))
    return dict(plan_source="fixture-user#plan", decisions=[], ddl=ddl)


def fixture_request(root, payload, task=None):
    """迁移原有成功场景夹具；新授权门禁测试必须用 fixtures=False 绕过。"""
    payload = json.loads(json.dumps(payload or {}))
    state = payload.get("state")
    if isinstance(state, dict) and state.get("route") == "L2":
        state.setdefault("confirmation", fixture_confirmation(state.get("authorization_scope")))
    changes = payload.get("changes", {})
    if "authorization_text" in changes and "authorization_scope" in changes:
        changes.setdefault("confirmation", fixture_confirmation(changes["authorization_scope"]))
        changes["confirmation"]["plan_source"] += "-r" + str(changes.get("requirement_revision", 1))
    evidence = payload.get("evidence", {})
    if not isinstance(evidence, dict):
        return payload
    rows = [evidence] if "completed_stage" in evidence else list(evidence.values())
    needs_execution = any(isinstance(row, dict) and row.get("review_mode") == "independent"
                          and all(row.get(k) for k in ("executor", "source")) for row in rows)
    if needs_execution and task and (Path(root) / ".lxl-skills/state" / (task + ".md")).exists():
        import checkpoint as cp
        from lxl_checkpoint import manifest
        root = Path(root).resolve()
        path = root / ".lxl-skills/state" / (task + ".md")
        data = cp.parse_state_bytes(path.read_bytes(), task, root)[0][0]
        _, _, current, _ = manifest.refresh_current_manifest(root, root / ".lxl-skills", data)
        digest = manifest.inline_manifest(current)["sha256"]
        evidence = payload.get("evidence", {})
        rows = [evidence] if "completed_stage" in evidence else evidence.values()
        for row in rows:
            if isinstance(row, dict) and row.get("review_mode") == "independent" and all(row.get(k) for k in ("executor", "source")):
                row.setdefault("execution", dict(agent_id=row["executor"], task_id="fixture-" + row["executor"],
                    status="completed", result="passed", summary="synthetic fixture result",
                    requirement_revision=data["requirement_revision"], manifest_sha256=digest))
    return payload


def checkpoint(root, operation, task=None, payload=None, expect_ok=True, extra=None, *, fixtures=True):
    if fixtures:
        payload = fixture_request(root, payload, task)
    command = [sys.executable, "-B", str(SCRIPT), operation, "--root", str(root)]
    if task:
        command.extend(["--task-id", task])
    if extra:
        command.extend(extra)
    result = subprocess.run(command, input=json.dumps(payload or {}).encode("utf-8"),
                            capture_output=True, check=False)
    try:
        response = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AssertionError(f"checkpoint output is not JSON: {result.stdout!r}") from exc
    if expectation := (response.get("ok") is expect_ok):
        return response
    raise AssertionError(
        f"unexpected checkpoint result ({result.returncode}): {response!r}; "
        f"stderr={result.stderr.decode('utf-8', errors='replace')}")


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def file_implementation(summary):
    return dict(summary=summary, result="passed", build=dict(not_applicable="测试夹具为独立文本文件，无构建工程"))


def finish_artifact(root, task, generation):
    return checkpoint(root, "finish", task, dict(expected_generation=generation, report="已核对文件",
        cleanup="passed", processes="none", ports=[], evidence=dict(verifying=dict(result="passed",
        review_mode="independent", executor="checker", source="fixture comparison", summary="核对输出"))))


def init_task(root, task, files, route="L2"):
    state = {
        "task_id": task,
        "status": "authorized",
        "route": route,
        "scan_root": ".",
        "baseline_type": "non_git",
        "requirement_revision": 1,
        "planned_files": files,
        "test_code_changed": "unknown",
        "authorization_scope": {"files": files},
        "authorization_text": "test authorization",
        "retry_counts": {},
        "next_action": "requirement review",
    }
    if route == "L2":
        state["verification_goal"] = "artifact"
    response = checkpoint(root, "init", payload={"state": state, "body": "# task\n"})
    assert response["result"]["kind"] == "v3"
    state_file = root / ".lxl-skills" / "state" / f"{task}.md"
    text = state_file.read_text(encoding="utf-8")
    assert '"baseline_manifest"' not in text
    assert '"checkpoint_manifest"' not in text
    assert '"manifest_meta"' in text
    return response


def transition(root, task, expected, target, result, basis=None, changes=None,
               expect_ok=True):
    current = checkpoint(root, "status", task)["result"]
    payload = {
        "expected_generation": current["generation"],
        "next_status": target,
        "evidence": {
            "completed_stage": current["status"],
            "result": result,
            "summary": f"{current['status']} -> {target}",
            "basis": basis or [],
            "review_mode": (
                "independent" if current["status"] in ("reviewing", "test_reviewing", "verifying") else None
            ),
        },
        "changes": changes or {},
    }
    if current.get("verification_goal") == "artifact" and result == "passed":
        if current["status"] == "implementing":
            payload["evidence"].update(file_implementation("文件已写入"))
        if current["status"] in ("reviewing", "test_reviewing"):
            payload["evidence"].update(quality="passed", executor="reader", source="fixture diff")
    assert current["generation"] == expected
    response = checkpoint(root, "transition", task, payload, expect_ok=expect_ok)
    if expect_ok:
        required = response["result"]["required_rules"]
        assert all(set(row) <= {"path", "sha256", "bytes", "content"} for row in required)
        assert all("content" not in row for row in required)
        assert response["result"]["stage_contract"]
    return response


def advance_to_review(root, task, changed_path, test_changed=False, scope=None):
    transition(root, task, 0, "requirement_reviewing", "passed")
    transition(root, task, 1, "implementing", "passed")
    write(root / changed_path, "current implementation\n")
    changes = {"test_code_changed": test_changed}
    if scope:
        changes["authorization_scope"] = scope
    transition(root, task, 2, "reviewing", "passed", basis=[changed_path],
               changes=changes)


def run_git(project, *args):
    result = subprocess.run(["git", "-C", str(project), *args], capture_output=True, check=False)
    if result.returncode:
        raise AssertionError(result.stderr.decode("utf-8", errors="replace"))
    return result.stdout


def service_verify(args_list, payload=None, expect_ok=True):
    command = [sys.executable, "-B", str(SERVICE_SCRIPT), *args_list]
    stdin_bytes = json.dumps(payload).encode("utf-8") if payload is not None else b""
    result = subprocess.run(command, input=stdin_bytes, capture_output=True, check=False)
    try:
        response = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AssertionError(f"service_verify output is not JSON: {result.stdout!r}") from exc
    if response.get("ok") is expect_ok:
        return response
    raise AssertionError(
        f"unexpected service_verify result ({result.returncode}): {response!r}; "
        f"stderr={result.stderr.decode('utf-8', errors='replace')}")
