#!/usr/bin/env python3
"""Functional and acceleration regression tests for lxl-skills."""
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

SCRIPT = Path(__file__).with_name("checkpoint.py")
HTTP_SCRIPT = Path(__file__).with_name("http_suite.py")
SERVICE_SCRIPT = Path(__file__).with_name("service_verify.py")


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


def test_non_git_flow_with_authorization_guard():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        write(project / "src/service.cs", "baseline service\n")
        write(project / "src/server.cs", "baseline server\n")
        init_task(project, "guard", ["src/service.cs"])
        transition(project, "guard", 0, "requirement_reviewing", "passed")
        transition(project, "guard", 1, "implementing", "passed")
        write(project / "src/service.cs", "service change\n")
        write(project / "src/server.cs", "server change\n")
        denied = transition(project, "guard", 2, "reviewing", "passed",
                            basis=["src/service.cs", "src/server.cs"],
                            changes={"test_code_changed": False}, expect_ok=False)
        assert denied["error"]["code"] == "AUTHORIZATION_SCOPE_VIOLATION"

        write(project / "src/server.cs", "baseline server\n")
        write(project / "src/service.cs", "service change\n")
        transition(project, "guard", 2, "reviewing", "passed",
                   basis=["src/service.cs"], changes={"test_code_changed": False})
        transition(project, "guard", 3, "verifying", "passed", basis=["src/service.cs"])
        denied = transition(project, "guard", 4, "completed", "passed", expect_ok=False)
        assert denied["error"]["code"] == "INVALID_TRANSITION"
        completed = finish_artifact(project, "guard", 4)
        assert completed["result"]["status"] == "completed"


def test_l2_test_branch():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        write(project / "src/service.cs", "baseline service\n")
        write(project / "tests/service.test.cs", "baseline test\n")
        init_task(project, "testbranch", ["tests/service.test.cs"])
        advance_to_review(project, "testbranch", "tests/service.test.cs", test_changed=True)
        transition(project, "testbranch", 3, "test_preparation", "passed",
                   basis=["tests/service.test.cs"])
        transition(project, "testbranch", 4, "test_reviewing", "passed")
        transition(project, "testbranch", 5, "verifying", "passed",
                   basis=["tests/service.test.cs"])
        finish_artifact(project, "testbranch", 6)


def test_non_git_change_detection():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        write(project / "a.txt", "a\n")
        init_task(project, "detect", ["a.txt"])
        write(project / "a.txt", "changed\n")
        response = checkpoint(project, "check", "detect", payload={})["result"]
        assert response["changed_since_checkpoint"] == ["a.txt"]
        assert not response["manifest_matches_checkpoint"]


def run_git(project, *args):
    result = subprocess.run(["git", "-C", str(project), *args], capture_output=True, check=False)
    if result.returncode:
        raise AssertionError(result.stderr.decode("utf-8", errors="replace"))
    return result.stdout


def test_git_incremental_change_detection():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        run_git(project, "init", "-q")
        run_git(project, "config", "user.email", "selftest@example.invalid")
        run_git(project, "config", "user.name", "lxl selftest")
        write(project / "src/app.cs", "baseline\n")
        run_git(project, "add", "src/app.cs")
        run_git(project, "commit", "-qm", "baseline")
        state = {
            "task_id": "gitflow",
            "status": "authorized",
            "route": "L1",
            "scan_root": ".",
            "baseline_type": "git",
            "requirement_revision": 1,
            "planned_files": ["src/app.cs"],
            "test_code_changed": "unknown",
            "authorization_scope": {"files": ["src/app.cs"]},
            "authorization_text": "test authorization",
            "retry_counts": {},
            "next_action": "review",
        }
        checkpoint(project, "init", payload={"state": state, "body": ""})
        transition(project, "gitflow", 0, "requirement_reviewing", "passed")
        transition(project, "gitflow", 1, "implementing", "passed")
        write(project / "src/app.cs", "changed\n")
        changed = checkpoint(project, "check", "gitflow", payload={})["result"]
        assert changed["changed_since_checkpoint"] == ["src/app.cs"]
        reviewing = transition(project, "gitflow", 2, "reviewing", "passed",
                               basis=["src/app.cs"])
        assert reviewing["result"]["manifest_files"] == 1
        state_text = (project / ".lxl-skills" / "state" / "gitflow.md").read_text(
            encoding="utf-8")
        assert len(state_text.encode("utf-8")) < 6000


def test_git_clean_status_after_restore():
    """初始暂存的新增被撤销、旧改动被还原，均会从状态输出中消失。"""
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        run_git(project, "init", "-q")
        for file in ("edited.txt", "removed.txt"):
            write(project / file, "original")
            run_git(project, "add", file)
        run_git(project, "-c", "user.name=selftest", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
        write(project / "edited.txt", "user change")
        run_git(project, "rm", "removed.txt")
        write(project / "draft.txt", "user draft")
        run_git(project, "add", "draft.txt")
        checkpoint(project, "start", payload={
            "state": {"task_id": "restore", "route": "L1", "authorization_scope": {"files": ["label.txt"]},
                      "authorization_text": "只改标签"},
            "evidence": {"authorized": "已授权", "requirement_reviewing": "已复核"}})
        draft = project / "draft.txt"
        initial = draft.stat()
        write(draft, "user DRAFT")
        os.utime(draft, ns=(initial.st_atime_ns, initial.st_mtime_ns))
        assert draft.stat().st_size == initial.st_size and draft.stat().st_mtime_ns == initial.st_mtime_ns
        changed = checkpoint(project, "check", "restore", {})["result"]
        assert changed["authorization_violations"] == ["draft.txt"]
        run_git(project, "checkout", "HEAD", "--", "edited.txt", "removed.txt")
        (project / "draft.txt").unlink()
        run_git(project, "add", "-u", "--", "draft.txt")
        check = checkpoint(project, "check", "restore", {})["result"]
        assert not check["manifest_matches_checkpoint"]
        assert check["authorization_violations"] == check["changed_since_checkpoint"] == [
            "draft.txt", "edited.txt", "removed.txt"]


def test_git_untracked_delete_and_rule_modes():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        run_git(project, "init", "-q")
        run_git(project, "config", "user.email", "selftest@example.invalid")
        run_git(project, "config", "user.name", "lxl selftest")
        write(project / "tracked.cs", "tracked\n")
        run_git(project, "add", "tracked.cs")
        run_git(project, "commit", "-qm", "baseline")
        write(project / "untracked.txt", "temporary\n")
        state = {
            "task_id": "untracked",
            "status": "authorized",
            "route": "L1",
            "scan_root": ".",
            "baseline_type": "git",
            "requirement_revision": 1,
            "planned_files": ["tracked.cs", "untracked.txt"],
            "test_code_changed": "unknown",
            "authorization_scope": {"files": ["tracked.cs", "untracked.txt"]},
            "authorization_text": "test authorization",
            "retry_counts": {},
            "next_action": "review",
        }
        checkpoint(project, "init", payload={"state": state, "body": ""})
        (project / "untracked.txt").unlink()
        changed = checkpoint(project, "check", "untracked", payload={})["result"]
        assert changed["changed_since_checkpoint"] == ["untracked.txt"]
        write(project / "untracked.txt", "temporary\n")

        current = checkpoint(project, "status", "untracked")["result"]
        request = {
            "expected_generation": current["generation"],
            "next_status": "requirement_reviewing",
            "evidence": {
                "completed_stage": "authorized",
                "result": "passed",
                "summary": "review",
                "basis": [],
            },
            "changes": {},
        }
        compact = checkpoint(project, "transition", "untracked", request)["result"]
        assert compact["stage_contract"]
        assert all("content" not in row for row in compact["required_rules"])
        current = checkpoint(project, "status", "untracked")["result"]
        request["expected_generation"] = current["generation"]
        request["evidence"]["completed_stage"] = "requirement_reviewing"
        request["next_status"] = "implementing"
        full = checkpoint(project, "transition", "untracked", request,
                          extra=["--full-rules"])["result"]
        assert full["required_rules"]
        assert all("content" in row for row in full["required_rules"])


def test_confirmed_baseline_deletion_repair():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        run_git(project, "init", "-q")
        run_git(project, "config", "user.email", "selftest@example.invalid")
        run_git(project, "config", "user.name", "lxl selftest")
        write(project / "tracked.cs", "baseline\n")
        run_git(project, "add", "tracked.cs")
        run_git(project, "commit", "-qm", "baseline")
        write(project / "docs/unused.docx", "user document\n")
        state = {
            "task_id": "ack-delete",
            "status": "authorized",
            "route": "L1",
            "scan_root": ".",
            "baseline_type": "git",
            "requirement_revision": 1,
            "planned_files": ["tracked.cs"],
            "test_code_changed": "unknown",
            "authorization_scope": {"files": ["tracked.cs"]},
            "authorization_text": "test authorization",
            "retry_counts": {},
            "next_action": "review",
        }
        checkpoint(project, "init", payload={"state": state, "body": ""})
        transition(project, "ack-delete", 0, "requirement_reviewing", "passed")
        transition(project, "ack-delete", 1, "implementing", "passed")
        write(project / "tracked.cs", "changed\n")
        (project / "docs/unused.docx").unlink()
        before = checkpoint(project, "check", "ack-delete", payload={})["result"]
        assert before["authorization_violations"] == ["docs/unused.docx"]

        current = checkpoint(project, "status", "ack-delete")["result"]
        repaired = checkpoint(project, "ack-baseline-deletion", "ack-delete", {
            "expected_generation": current["generation"],
            "path": "docs/unused.docx",
            "reason": "用户确认删除无用文档",
            "user_confirmed": True,
        })["result"]
        assert repaired["acknowledged_path"] == "docs/unused.docx"
        assert repaired["remaining_changes"] == ["tracked.cs"]
        after = checkpoint(project, "check", "ack-delete", payload={})["result"]
        assert after["changed_since_checkpoint"] == ["tracked.cs"]
        assert after["acknowledged_since_checkpoint"] == ["docs/unused.docx"]
        assert after["authorization_violations"] == []
        assert after["current_manifest_sha256"] == before["current_manifest_sha256"]
        write(project / "tracked.cs", "baseline\n")
        acknowledged = checkpoint(project, "check", "ack-delete", payload={})["result"]
        assert acknowledged["manifest_matches_checkpoint"]
        assert acknowledged["current_manifest_sha256"] != acknowledged["manifest_sha256"]
        write(project / "tracked.cs", "changed\n")
        state_text = (project / ".lxl-skills" / "state" / "ack-delete.md").read_text(
            encoding="utf-8")
        assert '"baseline_acknowledgements"' in state_text
        transition(project, "ack-delete", 2, "reviewing", "passed",
                   basis=["tracked.cs"], changes={"test_code_changed": False})


def test_confirmed_baseline_deletion_guards():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        run_git(project, "init", "-q")
        run_git(project, "config", "user.email", "selftest@example.invalid")
        run_git(project, "config", "user.name", "lxl selftest")
        write(project / "tracked.cs", "baseline\n")
        run_git(project, "add", "tracked.cs")
        run_git(project, "commit", "-qm", "baseline")
        write(project / "untracked.txt", "temporary\n")
        state = {
            "task_id": "ack-guard",
            "status": "authorized",
            "route": "L1",
            "scan_root": ".",
            "baseline_type": "git",
            "requirement_revision": 1,
            "planned_files": ["tracked.cs"],
            "test_code_changed": "unknown",
            "authorization_scope": {"files": ["tracked.cs"]},
            "authorization_text": "test authorization",
            "retry_counts": {},
            "next_action": "review",
        }
        checkpoint(project, "init", payload={"state": state, "body": ""})
        current = checkpoint(project, "status", "ack-guard")["result"]
        existing = checkpoint(project, "ack-baseline-deletion", "ack-guard", {
            "expected_generation": current["generation"],
            "path": "untracked.txt",
            "reason": "test",
            "user_confirmed": True,
        }, expect_ok=False)
        assert existing["error"]["code"] == "BASELINE_FILE_STILL_EXISTS"

        (project / "tracked.cs").unlink()
        tracked = checkpoint(project, "ack-baseline-deletion", "ack-guard", {
            "expected_generation": current["generation"],
            "path": "tracked.cs",
            "reason": "test",
            "user_confirmed": True,
        }, expect_ok=False)
        assert tracked["error"]["code"] == "BASELINE_NOT_USER_OWNED"


def test_git_rename_detection():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        run_git(project, "init", "-q")
        run_git(project, "config", "user.email", "selftest@example.invalid")
        run_git(project, "config", "user.name", "lxl selftest")
        write(project / "old.cs", "same content\n")
        run_git(project, "add", "old.cs")
        run_git(project, "commit", "-qm", "baseline")
        state = {
            "task_id": "rename",
            "status": "authorized",
            "route": "L1",
            "scan_root": ".",
            "baseline_type": "git",
            "requirement_revision": 1,
            "planned_files": ["old.cs", "new.cs"],
            "test_code_changed": "unknown",
            "authorization_scope": {"files": ["old.cs", "new.cs"]},
            "authorization_text": "test authorization",
            "retry_counts": {},
            "next_action": "review",
        }
        checkpoint(project, "init", payload={"state": state, "body": ""})
        run_git(project, "mv", "old.cs", "new.cs")
        changed = checkpoint(project, "check", "rename", payload={})["result"]
        assert changed["changed_since_checkpoint"] == ["new.cs", "old.cs"]


def test_lite_storage():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        write(project / "src/service.cs", "before")
        init_task(project, "lite", ["src/service.cs"], route="L1")
        advance_to_review(project, "lite", "src/service.cs")
        review = transition(project, "lite", 3, "verifying", "passed", ["src/service.cs"])
        assert review["result"]["next_action"] == "completed"
        transition(project, "lite", 4, "completed", "passed")
        assert [p.name for p in (project / ".lxl-skills").rglob("*") if p.is_file()] == ["lite.md"]


def test_legacy_stage_rules_history():
    from lxl_checkpoint import common, flow

    legacy_rules = {
        "implementing": ["references/code-quality.md"],
        "reviewing": ["agents/reviewer.md", "references/change-detection.md",
                      "references/code-quality.md", "references/review-tables.md"],
        "completed": ["references/templates.md", "references/review-tables.md",
                      "references/test-report.md", "references/learning.md"],
    }
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        task = "legacy-rules"
        write(project / "a.txt", "baseline")
        init_task(project, task, ["a.txt"], route="L1")
        transition(project, task, 0, "requirement_reviewing", "passed")
        transition(project, task, 1, "implementing", "passed")
        state_file = project / ".lxl-skills/state" / f"{task}.md"
        for stage in ("implementing", "reviewing", "completed"):
            text = state_file.read_text(encoding="utf-8")
            header, body = text[4:].split("\n---\n", 1)
            data = json.loads(header)
            assert data["status"] == stage
            assert set(data["stage_evidence"][-1]["rules_read"]) == flow.REQUIRED_RULES[stage]
            # 模拟合并规则文档前已落盘的历史记录，读取和续办都须保留原文。
            data["stage_evidence"][-1]["rules_read"] = legacy_rules[stage]
            write(state_file, "---\n" + json.dumps(data) + "\n---\n" + body)
            previous = state_file.read_bytes()
            for operation in ("status", "check"):
                assert checkpoint(project, operation, task)["result"]["status"] == stage
                assert state_file.read_bytes() == previous
            try:
                flow.stage_rules(stage, legacy_rules[stage])
            except common.StateError as exc:
                assert exc.code == "INVALID_RULES_READ"
            else:
                raise AssertionError("新阶段不能使用旧规则集合")
            if stage == "implementing":
                write(project / "a.txt", "changed")
                transition(project, task, 2, "reviewing", "passed", ["a.txt"],
                           changes={"test_code_changed": False})
            elif stage == "reviewing":
                transition(project, task, 3, "verifying", "passed", ["a.txt"])
                transition(project, task, 4, "completed", "passed")
            current_header = state_file.read_text(encoding="utf-8")[4:].split("\n---\n", 1)[0]
            assert json.loads(current_header)["stage_evidence"][:len(data["stage_evidence"])] == data["stage_evidence"]

        # 历史兼容仅接受完整的已知集合，缺项、重复、未知路径和混合新旧规则均拒绝。
        for invalid in ([], legacy_rules["completed"][:-1],
                        legacy_rules["completed"] + [legacy_rules["completed"][0]],
                        legacy_rules["completed"] + ["references/unknown.md"]):
            data["stage_evidence"][-1]["rules_read"] = invalid
            write(state_file, "---\n" + json.dumps(data) + "\n---\n" + body)
            error = checkpoint(project, "check", task, expect_ok=False)["error"]
            assert error["code"] in ("INVALID_RULES_READ", "MISSING_REQUIRED_RULES"), error
        for stage, legacy in legacy_rules.items():
            mixed = sorted(set(legacy) | flow.REQUIRED_RULES[stage])
            if set(mixed) == set(legacy):
                continue
            try:
                flow.stage_rules(stage, mixed, historical=True)
            except common.StateError as exc:
                assert exc.code == "INVALID_RULES_READ"
            else:
                raise AssertionError("历史记录不能混用新旧规则")


def test_manifest_tamper_is_rejected():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        write(project / "a.txt", "a\n")
        init_task(project, "tamper", ["a.txt"])
        state = project / ".lxl-skills" / "state" / "tamper.md"
        text = state.read_text(encoding="utf-8")
        header, body = text[4:].split("\n---\n", 1)
        data = json.loads(header)
        data["manifest_meta"]["baseline"]["entries"]["a.txt"] = "0" * 64
        write(state, "---\n" + json.dumps(data) + "\n---\n" + body)
        failed = checkpoint(project, "status", "tamper", expect_ok=False)
        assert failed["error"]["code"] == "MANIFEST_TAMPERED"


def test_auto_transport_and_interrupted_delivery():
    """同一订单在两种传输下均须同时验证 HTTP 和业务；中断后禁止沿用上轮成功报告。"""
    import http_suite as http
    import service_verify as sv
    from unittest.mock import patch
    hits = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            hits.append(self.path)
            body = b'{"items":[{"orderNo":"SO-0142"}]}'
            self.send_response(500 if self.path == "/error" else 200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write(root / "appsettings.json", "{}")
            case = dict(id="order", acceptance_id="AC-01", name="订单号核对", mode="read_only",
                        method="GET", path="/ok", expected={"status": 200, "json_equals": {"items.0.orderNo": "SO-0142"}})
            suite = dict(task_id="auto-check", requirement_revision=1, config_source="appsettings.json",
                         report=".lxl-skills/deliveries/auto-check.md", base_url=f"http://127.0.0.1:{server.server_port}")
            report = root / suite["report"]
            for path, verdict in (("/error", "failed"), ("/ok", "passed")):
                task = "auto-check" if path == "/ok" else "auto-error"
                suite.update(transport="curl", cases=[dict(case, path=path)], task_id=task,
                             report=f".lxl-skills/deliveries/{task}.md")
                report = root / suite["report"]
                out = http.execute(root, {"suite": suite}, details=True)
                assert out["result"] == out["cases"][0]["result"] == verdict, out
                body = report.read_text(encoding="utf-8")
                assert "SO-0142" in body and "curl" in body
                assert ("500" if path == "/error" else "200") in body
            assert hits == ["/error", "/ok"]
            try:
                http.execute(root, {"suite": dict(suite, transport="auto")})
            except http.SuiteError as exc:
                assert exc.code == "INVALID_SUITE"
            else:
                raise AssertionError("已移除的 auto transport 未被拒绝")
            # 用户提供的 Markdown 折叠块不应被识别成用例。
            suite["delivery"] = "说明" + chr(10) + "<details><summary>备注</summary>正文</details>"
            out = http.execute(root, {"suite": suite})
            out = http.execute(root, {"suite": dict(suite, incremental=True, report_sha256=out["report_sha256"])})
            assert out["passed"] == 1 and out["result"] == "passed"
            try:
                http.execute(root, {"suite": dict(suite, report=".lxl-skills/deliveries/other.md")})
            except http.SuiteError as exc:
                assert exc.code == "INVALID_REPORT"
            else:
                raise AssertionError("同任务更换报告文件未被拒绝")
            saved = report.read_bytes()
            # 模拟报告替换前中断；旧文件完好也不能拿它签发本轮交付。
            with patch.object(http.os, "replace", side_effect=OSError("报告写入中断")):
                try:
                    http.execute(root, {"suite": suite})
                except OSError as exc:
                    assert "报告写入中断" in str(exc)
                else:
                    raise AssertionError("报告写入失败却返回成功")
            assert report.read_bytes() == saved and len(list(report.parent.glob("*.running"))) == 1
            overview = checkpoint(root, "status")["result"]
            assert overview["status"] == "verification_pending" and overview["verification"][0]["task"] == "auto-check"
            assert overview["verification"][0]["results"] == {"order": "passed"}
            finish = dict(cleanup="passed", processes="none", ports=[], report_sha256=out["report_sha256"])
            err = checkpoint(root, "finish-test", "auto-check", finish, expect_ok=False)["error"]
            assert err["code"] == "CLEANUP_PENDING" and report.read_bytes() == saved, err
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert not thread.is_alive() and sv.inspect_port(server.server_port)["released"]


def test_curl_suite_and_report():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            body = b'{"items":[{"orderNo":"SO-0142"}]}'
            self.send_response(500 if self.path == "/error" else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        wrong_echo = False

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            if self.wrong_echo and json.loads(body).get("value") == 0:
                body = b'{"value":-1}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            write(project / "appsettings.json", '{"AllowedHosts":"*"}\n')
            payload = {
                "suite": {
                    "base_url": f"http://127.0.0.1:{server.server_port}",
                    "config_source": "appsettings.json",
                    "task_id": "http-selftest",
                    "requirement_revision": 1,
                    "report": ".lxl-skills/deliveries/http-selftest-测试结果.md",
                    "evidence_dir": ".lxl-skills/deliveries/http-selftest-evidence",
                    "max_parallel": 2,
                    "noproxy": True,
                    "redact": ["secret-value"],
                    "cases": [
                        {
                            "id": "API-01",
                            "acceptance_id": "AC-01",
                            "name": "读取精确订单号",
                            "mode": "read_only",
                            "method": "GET",
                            "path": "/ok",
                            "headers": {
                                "Accept": "application/json",
                                "Authorization": "Bearer secret-value"
                            },
                            "expected": {
                                "status": 200,
                                "json_equals": {"items.0.orderNo": "SO-0142"},
                                "text_contains": ["SO-0142"]
                            }
                        },
                        {
                            "id": "API-02",
                            "acceptance_id": "AC-02",
                            "name": "无持久化回显",
                            "mode": "read_only",
                            "method": "POST",
                            "path": "/echo",
                            "headers": {"Content-Type": "application/json"},
                            "body": {"token": "secret-value", "value": 1},
                            "expected": {
                                "status": 200,
                                "json_equals": {"value": 1}
                            }
                        }
                    ]
                }
            }
            input_file = project / "suite.json"
            input_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "-B", str(HTTP_SCRIPT), "--root", str(project),
                 "--input", str(input_file)],
                capture_output=True, check=False,
                env={**os.environ, "LXL_DEBUG": "1"})
            try:
                response = json.loads(result.stdout.decode("utf-8"))
            except json.JSONDecodeError as exc:
                raise AssertionError(
                    result.stderr.decode("utf-8", errors="replace")) from exc
            assert response["ok"] is True, response
            assert response["result"]["passed"] == 2
            report = project / response["result"]["report"]
            report_text = report.read_text(encoding="utf-8")
            assert "请求示例" in report_text
            assert "返回结果" in report_text
            assert "SO-0142" in report_text
            assert "secret-value" not in report_text
            assert "[REDACTED]" in report_text
            assert list(report.parent.iterdir()) == [report]
            suite = payload["suite"]
            suite.pop("evidence_dir")
            suite["delivery"] = "## 代码审查\n核对请求与回显"
            original = suite["cases"][1]
            # 独立的压测计划使用各自任务，避免将订单验收替换成回显用例。
            for size in (10, 100):
                suite.update(task_id=f"echo-{size}", report=f".lxl-skills/deliveries/echo-{size}.md")
                if size > 30:
                    suite["allow_large_suite"] = True
                else:
                    suite.pop("allow_large_suite", None)
                report = project / suite["report"]
                # 每条回显必须与自己的请求匹配，同时检查重跑后只有一份报告。
                suite["cases"] = [dict(original, id=f"ECHO-{i}", body={"value": i},
                                       expected={"status": 200, "json_equals": {"value": i}})
                                  for i in range(size)]
                run = subprocess.run([sys.executable, "-B", str(HTTP_SCRIPT), "--root", str(project),
                                      "--input", "-"], input=json.dumps(payload).encode(),
                                     capture_output=True, check=True)
                totals = json.loads(run.stdout)["result"]
                assert totals["cases"] == []
                assert totals["passed"] == size and totals["failed"] == totals["skipped"] == 0
                text = report.read_text(encoding="utf-8")
                assert text.count("<details>") == size and "核对请求与回显" in text
                assert all(f"ECHO-{i} " in text for i in range(size))
                assert {p.name for p in report.parent.rglob("*")} == {"http-selftest-测试结果.md", "echo-10.md"} | ({"echo-100.md"} if size == 100 else set())
                print(f"PASS {size} curl cases, 1 report, 0 case directories")
            suite["incremental"] = True
            suite.pop("delivery")
            batch = suite["cases"]
            # HTTP 200 但回显值错误时必须失败，重跑其他项不得把失败抹掉。
            for index, value, failures in ((0, -1, 1), (1, 1, 1), (0, 0, 0)):
                suite["report_sha256"] = totals["report_sha256"]
                Handler.wrong_echo = value == -1
                suite["cases"] = [batch[index]]
                run = subprocess.run([sys.executable, "-B", str(HTTP_SCRIPT), "--root", str(project),
                                      "--input", "-", "--details"], input=json.dumps(payload).encode(), capture_output=True)
                response = json.loads(run.stdout)
                assert response["ok"], response
                totals = response["result"]
                assert totals["failed"] == failures and totals["passed"] == 100 - failures, totals
                assert len(totals["cases"]) == 1
                text = report.read_text(encoding="utf-8")
                assert text.count("<details>") == 100 and "核对请求与回显" in text
                assert {p.name for p in report.parent.rglob("*")} == {"http-selftest-测试结果.md", "echo-10.md"} | ({"echo-100.md"} if size == 100 else set())
            print("PASS incremental reruns: 99/1, 99/1, 100/0")
            import http_suite as http
            from lxl_checkpoint import evidence
            suite["report_sha256"] = totals["report_sha256"]
            for change in (dict(body={"value": 99}), dict(headers={"Content-Type": "application/json", "X-Round": "2"})):
                try:
                    http.execute(project, {"suite": dict(suite, cases=[dict(batch[0], **change)])})
                except http.SuiteError as exc:
                    assert exc.code == "PLAN_CHANGED", exc
                else:
                    raise AssertionError("不应复用变化前的请求证据")
            assert all(row["acceptance_id"] for row in evidence.load(project, suite["task_id"])["rows"])
            suite.pop("incremental")
            suite.pop("report_sha256")
            suite.pop("allow_large_suite", None)
            suite["task_id"] = "standalone"
            suite["report"] = ".lxl-skills/deliveries/standalone.md"
            rule = {"count": 1, "all": {"orderNo": "SO-0142"}, "unique": "orderNo"}
            query = dict(id="read", name="读取订单", acceptance_id="AC1", method="GET",
                         mode="read_only", path="/ok", expected={"status": 200, "lists": {"items": rule}})
            suite["cases"] = [query, dict(query, id="again", depends_on=["read"])]
            batch_result = http.execute(project, payload)
            assert batch_result["passed"] == 2
            # 响应正文相同，仅 HTTP 状态变化。无效计划连第一条合法请求都不能发出。
            error_case = dict(query, id="error", path="/error")
            alternate = dict(suite, task_id="status", report=".lxl-skills/deliveries/status.md")
            before = list(requests)
            for field in ("mode", "status"):
                invalid = dict(error_case, expected=dict(error_case["expected"]))
                (invalid if field == "mode" else invalid["expected"]).pop(field)
                try:
                    http.execute(project, {"suite": dict(alternate, cases=[query, invalid])})
                except http.SuiteError as exc:
                    assert exc.code == "INVALID_CASE" and field in str(exc), exc
                else:
                    raise AssertionError(f"漏填 {field} 仍执行")
                assert requests == before and not (project / alternate["report"]).exists()
            no_ct = dict(id="no-ct", name="缺Content-Type", acceptance_id="AC1", method="POST",
                         mode="write_isolated", path="/echo", body={"value": 1},
                         expected={"status": 200, "json_equals": {"value": 1}})
            try:
                http.execute(project, {"suite": dict(alternate, cases=[query, no_ct])})
            except http.SuiteError as exc:
                assert exc.code == "INVALID_CASE" and "Content-Type" in str(exc), exc
            else:
                raise AssertionError("JSON 对象 body 缺 Content-Type 仍执行")
            assert requests == before and not (project / alternate["report"]).exists()
            too_many = [dict(query, id=f"R-{i:02}") for i in range(31)]
            try:
                http.execute(project, {"suite": dict(alternate, cases=too_many)})
            except http.SuiteError as exc:
                assert exc.code == "INVALID_SUITE" and "30" in str(exc), exc
            else:
                raise AssertionError("超过 30 个业务用例未被默认上限拦截")
            assert requests == before and not (project / alternate["report"]).exists()
            alternate["cases"] = [error_case]
            failed = http.execute(project, {"suite": alternate})
            text = (project / alternate["report"]).read_text(encoding="utf8")
            assert failed["result"] == "failed" and failed["failed"] == 1
            assert "HTTP 状态码：`500`" in text and "SO-0142" in text
            error_case["expected"] = dict(query["expected"], status=[500, 503])
            alternate.update(task_id="expected-error", report=".lxl-skills/deliveries/expected-error.md")
            accepted = http.execute(project, {"suite": alternate})
            assert accepted["passed"] == 1
            old_report = (project / alternate["report"]).read_bytes()
            alternate.update(requirement_revision=2, report_sha256="0" * 64)
            try:
                http.execute(project, {"suite": alternate})
            except http.SuiteError as exc:
                assert exc.code == "INVALID_REPORT"
            else:
                raise AssertionError("过期摘要不应覆盖原报告")
            alternate["report_sha256"] = accepted["report_sha256"]
            assert http.execute(project, {"suite": alternate})["passed"] == 1
            assert (project / alternate["report"]).with_suffix(".r1.md").read_bytes() == old_report
            assert b"requirement_revision: 2\n" in (project / alternate["report"]).read_bytes()
            suite.update(incremental=True, report_sha256=batch_result["report_sha256"], cases=[query])
            try:
                http.execute(project, payload)
            except http.SuiteError as exc:
                assert exc.code == "INVALID_SUITE" and "again" in str(exc)
            else:
                raise AssertionError("漏跑依赖用例")
            config = project / suite["config_source"]
            original_config = config.read_bytes()
            for change in (dict(cases=[dict(suite["cases"][0], mode="dependent"), dict(query, id="again", depends_on=["read"])]),
                           dict(environment_id="other"), {}):
                if not change:
                    config.write_bytes(original_config + b" ")
                try:
                    http.execute(project, {"suite": dict(suite, **change)})
                except http.SuiteError as exc:
                    assert exc.code == ("PLAN_CHANGED" if "cases" in change else "INVALID_REPORT"), exc
                else:
                    raise AssertionError("模式、环境或配置更改后不可复用旧证据")
            # 此处服务归测试夹具管理，先关闭再验证独立交付。
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            assert not thread.is_alive()
            finish = dict(cleanup="passed", processes="exited", ports=[server.server_port],
                          report_sha256=batch_result["report_sha256"])
            assert checkpoint(project, "finish-test", "standalone", finish, False)["error"]["code"] == "INVALID_REPORT"
            assert evidence.load(project, "standalone")
            config.write_bytes(original_config)
            other = evidence.location(project, "echo-100")
            before = other.read_bytes()
            retained = [project / ".lxl-skills" / name for name in
                        ("profile.json", "knowledge.md", "improvements/next.md", "suites/fixture.json")]
            for item in retained:
                write(item, "{}")
            for _ in range(2):
                assert checkpoint(project, "finish-test", "standalone", finish)["result"]["status"] == "completed"
            text = (project / suite["report"]).read_text(encoding="utf8")
            assert text.count("## 交付记录") == 1 and text.count("<details>") == 2
            assert evidence.load(project, "standalone") is None and other.read_bytes() == before
            assert all(item.read_bytes() == b"{}" for item in retained)
            assert not (project / ".lxl-skills/state").exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_business_assertions():
    import http_suite as http

    case = dict(id="orders", name="订单筛选", acceptance_id="AC1", method="GET",
                path="/ok", mode="read_only", expected={"status": 200})
    try:
        http.validate_case(case, {"orders"})
    except http.SuiteError as exc:
        assert exc.code == "INVALID_CASE"
    else:
        raise AssertionError("仅状态码不能作为业务验收")

    rule = {"count": 2, "all": {"status": "approved"}, "unique": "id"}
    case["expected"]["lists"] = {"items": rule}
    http.validate_case(case, {"orders"})
    first = {"id": 1, "status": "approved"}
    for second, failures in ((dict(first, id=2), []),
                             (dict(first, id=2, status="draft"), ["items.1.status"]),
                             (first, ["items.1.id"])):
        body = json.dumps({"items": [first, second]})
        checks = http.evaluate(case, 200, body, 0, "")
        assert [row["name"] for row in checks if not row["passed"]] == failures, checks


def test_http_required_fields():
    import http_suite as http

    case = dict(id="orders", name="订单筛选", acceptance_id="AC1", method="GET",
                path="/ok", mode="read_only", expected={"json_equals": {"items.0.orderNo": "SO-0142"}})
    for status in (None, False, 99, 600, "200", [], [200, True], [200, "500"]):
        try:
            http.validate_case(dict(case, expected=dict(case["expected"], status=status)), {"orders"})
        except http.SuiteError as exc:
            assert exc.code == "INVALID_CASE" and "status" in str(exc)
        else:
            raise AssertionError(f"无效状态码被接受 {status!r}")
    http.validate_case(dict(case, expected={"status": 204, "empty_body": True}), {"orders"})


def test_http_malformed_structures():
    """错误输入必须在任何请求前返回业务错误，合法断言和依赖保持可用。"""
    import http_suite as http

    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        write(project / "appsettings.json", "{}")
        case = dict(id="orders", name="订单筛选", acceptance_id="AC1", method="GET",
                    path="/orders", mode="read_only",
                    expected={"status": 200, "json_equals": {"items.0.orderNo": "SO-0142"}})
        suite = dict(base_url="http://127.0.0.1:1", config_source="appsettings.json",
                     report=".lxl-skills/deliveries/input.md", cases=[case])
        invalid = [([], "INVALID_INPUT"), ({"suite": []}, "INVALID_SUITE")]
        for value in ([], {}, None, 1):
            invalid.append(({"suite": dict(suite, base_url=value)}, "INVALID_SUITE"))
            invalid.append(({"suite": dict(suite, cases=[dict(case, id=value)])}, "INVALID_CASE"))
            invalid.append(({"suite": dict(suite, cases=[dict(case, depends_on=[value])])}, "INVALID_CASE"))
        invalid.extend([
            ({"suite": dict(suite, base_url="http://[")}, "INVALID_SUITE"),
            ({"suite": dict(suite, cases=[case, case])}, "INVALID_SUITE"),
            ({"suite": dict(suite, cases=[None])}, "INVALID_CASE"),
            ({"suite": dict(suite, cases=[dict(case, expected={"status": 200, "json_equals": {1: True}})])}, "INVALID_CASE"),
        ])
        for payload, expected in invalid:
            try:
                http.validate_suite(project, payload)
            except http.SuiteError as exc:
                assert exc.code == expected, (payload, expected, exc.code)
            else:
                raise AssertionError(f"错误输入未被拒绝：{payload!r}")
        actual = http.validate_suite(project, {"suite": suite})
        assert actual == suite
        assert all(row["passed"] for row in http.evaluate(case, 200, '{"items":[{"orderNo":"SO-0142"}]}', 0, ""))


def test_shadow_detection_compatibility():
    """显式授权的忽略项和 Git 已跟踪的构建目录源码都参与判定。"""
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        run_git(project, "init", "-q")
        write(project / ".gitignore", "private/\n")
        write(project / "src/build/rules.py", "基线规则\n")
        write(project / "src/main.py", "基线入口\n")
        write(project / "private/settings.json", '{"environment":"development"}')
        run_git(project, "add", ".gitignore", "src")
        state = dict(task_id="shadow", status="authorized", route="L1",
                     scan_root=".", baseline_type="git", requirement_revision=1,
                     planned_files=["private/settings.json", "private/new.json"],
                     test_code_changed="unknown",
                     authorization_scope={"files": ["private/settings.json", "private/new.json", "src/main.py"]},
                     authorization_text="核对开发配置和构建规则", retry_counts={})
        checkpoint(project, "init", payload={"state": state})
        path = project / ".lxl-skills/state/shadow.md"
        before = path.read_bytes()
        write(project / "private/settings.json", '{"environment":"test"}')
        write(project / "src/build/rules.py", "修改规则\n")
        normal = checkpoint(project, "check", "shadow")["result"]
        detailed = checkpoint(project, "check", "shadow", extra=["--diagnostics"])["result"]
        diagnostics = detailed.pop("diagnostics")
        assert detailed == normal, (normal, detailed)
        assert normal["changed_since_checkpoint"] == ["private/settings.json", "src/build/rules.py"]
        assert normal["authorization_violations"] == ["src/build/rules.py"]
        assert not normal["manifest_matches_checkpoint"]
        assert {x["path"] for x in diagnostics["shadow_detection"]["paths"]} == {"private/new.json"}
        assert all(value >= 0 for value in diagnostics["timing_ms"].values())
        assert path.read_bytes() == before
        (project / "private/settings.json").unlink()
        deleted = checkpoint(project, "check", "shadow", extra=["--diagnostics"])["result"]
        assert "private/settings.json" in deleted["changed_since_checkpoint"]
        assert path.read_bytes() == before


def test_install_source_aliases_preserve_guards():
    """源码联接可安装和维护，写入目标及包内路径仍拒绝联接。"""
    if os.name != "nt":
        print("SKIP Windows 源码联接安装测试：当前宿主不是 Windows")
        return
    import shutil

    original = SCRIPT.resolve().parents[1]
    package = (original / "scripts/package.txt").read_text(encoding="utf-8").splitlines()
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        links = []

        def copy_source(destination, omit_references=False):
            for relative in package + ["scripts/install.ps1"]:
                if omit_references and relative.startswith("references/"):
                    continue
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(original / relative, target)

        def junction(path, target):
            quote = lambda value: "'" + str(value).replace("'", "''") + "'"
            result = subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                "$ErrorActionPreference='Stop'\nNew-Item -ItemType Junction -Path "
                + quote(path) + " -Target " + quote(target) + " | Out-Null"],
                capture_output=True, timeout=30)
            assert result.returncode == 0, result.stderr
            links.append(path)

        def run(installer, *arguments, success=True, message=""):
            result = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(installer), *map(str, arguments)], capture_output=True, timeout=60)
            output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
            assert (result.returncode == 0) is success, output
            assert message in output, output
            return output

        try:
            source = project / "real" / "lxl-skills"
            copy_source(source)
            alias = project / "source-alias"
            parent_alias = project / "parent-alias"
            chain = project / "chain-alias"
            junction(alias, source)
            junction(parent_alias, source.parent)
            junction(chain, alias)
            installer = alias / "scripts/install.ps1"
            run(installer, "-Validate", message="源文件校验通过")
            run(source / "scripts/install.ps1", "-Source", alias, "-Validate")
            run(parent_alias / "lxl-skills/scripts/install.ps1", "-Validate")
            run(chain / "scripts/install.ps1", "-Validate")
            print("PASS source aliases: direct, explicit, ancestor, chain")

            claude, codex = project / "claude-skills", project / "codex-skills"
            options = ["-ClaudeDir", claude, "-CodexDir", codex]
            run(installer, *options)
            marker = dict(line.split("=", 1) for line in
                (claude / "lxl-skills/.lxl-skills-install").read_text(encoding="utf-8").splitlines())
            assert Path(marker["source"]) == source
            assert (codex / "lxl-skills").resolve() != source
            assert (codex / "lxl-skills/.lxl-skills-install").is_file()
            run(installer, *options, "-Doctor")
            write(claude / "lxl-skills/references/intake.md", "drifted")
            run(installer, *options, "-Sync")
            run(installer, *options, "-Doctor")
            backups = list(project.glob("claude-skills.lxl-skills-backups/*/previous/references/intake.md"))
            assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "drifted"
            run(installer, *options, "-PruneBackups", "-Keep", "1", "-DryRun")
            print("PASS alias install/doctor/sync/prune: canonical marker, backup preserved")

            protected = project / "protected"
            write(protected / "sentinel.txt", "must survive")
            before = {p.relative_to(protected): p.read_bytes() for p in protected.rglob("*") if p.is_file()}
            target_alias = project / "target-alias"
            junction(target_alias, protected)
            guard_codex = project / "guard-codex"
            run(installer, "-ClaudeDir", target_alias, "-CodexDir", guard_codex,
                success=False, message="路径必须是普通目录")
            junction(project / "guard-skills.lxl-skills-backups", protected)
            run(installer, "-ClaudeDir", project / "guard-skills", "-CodexDir", guard_codex,
                success=False, message="路径必须是普通目录")
            run(installer, "-ClaudeDir", source.parent, "-CodexDir", guard_codex,
                success=False, message="安装路径与技能源码重叠")
            foreign = project / "foreign-skills"
            write(foreign / "lxl-skills/owner.txt", "foreign owner")
            run(installer, "-ClaudeDir", foreign, "-CodexDir", guard_codex, "-Sync",
                success=False, message="已有内容不属于本安装器")
            bad_source = project / "bad-source"
            copy_source(bad_source, omit_references=True)
            junction(bad_source / "references", source / "references")
            run(bad_source / "scripts/install.ps1", "-Validate",
                success=False, message="路径必须是普通目录")
            assert {p.relative_to(protected): p.read_bytes() for p in protected.rglob("*") if p.is_file()} == before
            assert (foreign / "lxl-skills/owner.txt").read_text(encoding="utf-8") == "foreign owner"
            assert not guard_codex.exists() and not (project / "guard-skills").exists()
            print("PASS guards: target link, backup link, overlap, foreign owner, package link; sentinels unchanged")
        finally:
            # 仅移除本临时目录中的联接目录项，避免清理夹具时遍历其目标。
            for link in reversed(links):
                assert link.parent.resolve().is_relative_to(project), link
                if os.path.lexists(link):
                    os.rmdir(link)


def test_install_recovery_diagnostics():
    """只读诊断必须保留未知锁和暂存备份，不触发安装或恢复。"""
    if os.name != "nt":
        print("SKIP Windows 安装诊断：当前宿主不是 Windows")
        return
    installer = SCRIPT.with_name("install.ps1")
    with tempfile.TemporaryDirectory() as temp:
        # CI 的 TEMP 可能是 8.3 短路径，安装器输出长路径；先归一化再断言。
        project = Path(temp).resolve()
        claude = project / "claude-skills"
        codex = project / "codex-skills"
        maintenance = project / "claude-skills.lxl-skills-backups"
        lock_path = maintenance / "install.lock"
        staged = maintenance / "interrupted/new/receipt.txt"
        backup = maintenance / "interrupted/previous/receipt.txt"
        write(lock_path, "未知操作锁，保留现场")
        write(staged, "待核实暂存")
        write(backup, "待核实备份")
        before = {path: path.read_bytes() for path in (lock_path, staged, backup)}
        command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                   "-File", str(installer), "-Doctor",
                   "-ClaudeDir", str(claude), "-CodexDir", str(codex)]
        result = subprocess.run(command, capture_output=True, check=False, timeout=60)
        output = result.stdout.decode("utf-8", errors="replace")
        assert result.returncode != 0, "缺失安装不能被诊断为健康"
        for expected in (str(lock_path), str(staged.parent), str(backup.parent)):
            assert expected in output, (expected, output, result.stderr)
        assert {path: path.read_bytes() for path in before} == before
        assert not claude.exists() and not codex.exists()


def test_review_risk():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        for task in ("normal", "high", "unspecified"):
            state = dict(task_id=task, route="L2", verification_goal="artifact", authorization_scope={"files": ["label.txt"]},
                         authorization_text="调整标题")
            if task != "unspecified":
                state["review_risk"] = task
            start = checkpoint(project, "start", payload=dict(state=state, evidence=dict(
                authorized="确认文件范围", requirement_reviewing="复核标题")))["result"]
            assert start["code_review"] == ("self" if task == "normal" else "independent")
            write(project / "label.txt", task)
            review = dict(result="passed", summary="核对标题", basis=["label.txt"],
                          quality="passed", review_mode="self")
            request = dict(expected_generation=start["generation"], test_code_changed=False,
                           evidence=dict(implementing=file_implementation("更新标题"), reviewing=review))
            if task != "normal":
                rejected = checkpoint(project, "review", task, request, expect_ok=False)
                assert rejected["error"]["code"] == "INVALID_EVIDENCE"
                review.update(review_mode="independent")
                assert checkpoint(project, "review", task, request, False)["error"]["code"] == "INVALID_EVIDENCE"
                review.update(executor="reader", source="title diff")
            result = checkpoint(project, "review", task, request)["result"]
            assert result["status"] == "verifying"
            assert (project / "label.txt").read_text(encoding="utf8") == task
            verify = dict(result="passed", summary="标题与预期一致", review_mode="self")
            finish = dict(expected_generation=result["generation"], evidence=dict(verifying=verify),
                          cleanup="passed", processes="none", ports=[], report="核对标题")
            rejected = checkpoint(project, "finish", task, finish, expect_ok=False)
            assert rejected["error"]["code"] == "INVALID_EVIDENCE"
            verify["review_mode"] = "automated"
            if task != "normal":
                rejected = checkpoint(project, "finish", task, finish, expect_ok=False)
                assert rejected["error"]["code"] == "INVALID_EVIDENCE"
                verify.update(review_mode="independent", executor="reader", source="title comparison")
                assert checkpoint(project, "finish", task, finish, False)["error"]["code"] == "INVALID_EVIDENCE"
                verify["executor"] = "checker"
            assert checkpoint(project, "finish", task, finish)["result"]["status"] == "completed"


def test_resume_and_escalate():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        task = "resume-review"
        state = dict(task_id=task, route="L2", verification_goal="artifact", review_risk="normal",
                     authorization_scope={"files": ["label.txt"]}, authorization_text="更新标题")
        result = checkpoint(project, "start", payload=dict(state=state, evidence=dict(
            authorized="授权标题", requirement_reviewing="范围明确")))["result"]
        write(project / "label.txt", "首页")
        result = checkpoint(project, "review", task, dict(expected_generation=result["generation"],
            test_code_changed=False, evidence=dict(implementing=file_implementation("更新标题"), reviewing=dict(
                result="blocked", summary="等待确认关联页面"))))["result"]
        assert result["status"] == "blocked"
        result = checkpoint(project, "transition", task, dict(expected_generation=result["generation"],
            next_status="reviewing", evidence=dict(completed_stage="blocked", result="resumed",
                                                   summary="关联页面已确认")))["result"]
        review = dict(result="passed", summary="核对标题", quality="passed", basis=["label.txt"], review_mode="self")
        result = checkpoint(project, "review", task, dict(expected_generation=result["generation"],
            evidence=dict(reviewing=review)))["result"]
        assert result["status"] == "verifying" and result["verification"] == "automated"
        result = checkpoint(project, "finish", task, dict(expected_generation=result["generation"],
            escalate_reason="发现跨角色可见性影响"))["result"]
        assert result["status"] == "implementing" and result["verification"] == "independent"
        saved = (project / ".lxl-skills/state/resume-review.md").read_text(encoding="utf8")
        assert json.loads(saved.split("---")[1])["retry_counts"] == {}
        request = dict(expected_generation=result["generation"], test_code_changed=False,
                       evidence=dict(implementing=file_implementation("重新核对"), reviewing=review))
        assert checkpoint(project, "review", task, request, False)["error"]["code"] == "INVALID_EVIDENCE"
        review.update(review_mode="independent", executor="reader", source="title diff")
        result = checkpoint(project, "review", task, request)["result"]
        assert result["status"] == "verifying" and result["code_review"] == "independent"


def test_lock_recovery():
    import checkpoint as cp
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        code = """import checkpoint, sys, os
from pathlib import Path
with checkpoint.lock(Path(sys.argv[1]), 'active'):
    print('ready', flush=True)
    sys.stdin.readline()
    os._exit(17)
"""
        with subprocess.Popen([sys.executable, "-B", "-c", code, temp], cwd=SCRIPT.parent,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                assert child.stdout.readline().strip() == b"ready"
                try:
                    with cp.lock(folder, "active"):
                        raise AssertionError("抢占了活跃锁")
                except cp.StateError as exc:
                    assert exc.code == "LOCK_EXISTS", exc
            finally:
                child.communicate(b"exit\n", timeout=5)
            assert child.returncode == 17
        with cp.lock(folder, "active"):
            assert (folder / "active.lock").exists()
        assert not (folder / "active.lock").exists()


def test_changed_verification():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        task = "title-change"
        state = dict(task_id=task, route="L2", verification_goal="artifact", review_risk="normal",
                     authorization_scope={"files": ["label.txt"]}, authorization_text="调整标题")
        result = checkpoint(project, "start", payload=dict(state=state, evidence=dict(
            authorized="已授权", requirement_reviewing="仅修改标题")))["result"]

        def step(operation, expected, **payload):
            nonlocal result
            payload["expected_generation"] = result["generation"]
            response = checkpoint(project, operation, task, payload, expect_ok=expected.islower())
            if "error" in response:
                assert response["error"]["code"] == expected, response
            else:
                result = response["result"]
                assert result["status"] == expected, result

        review = dict(result="passed", quality="passed", basis=["label.txt"], review_mode="self", summary="核对标题")
        write(project / "label.txt", "首页")
        for action in ("repair_required", "blocked", "cancelled"):
            step("review", "verifying", test_code_changed=False, evidence=dict(implementing=file_implementation("更新标题"), reviewing=review))
            write(project / "label.txt", "首页-" + action)
            step("finish", "STALE_STAGE_EVIDENCE", evidence=dict(verifying=dict(
                result="passed", review_mode="automated", summary="沿用原验收")))
            if action == "cancelled":
                step("transition", "cancelled", next_status="cancelled", evidence=dict(
                    completed_stage="verifying", result=action, summary="取消任务"))
            elif action == "blocked":
                step("finish", "blocked", evidence=dict(verifying=dict(result=action, summary="等待核对")))
                resume = dict(completed_stage="blocked", result="resumed", summary="确认本任务修改")
                step("transition", "STALE_STAGE_EVIDENCE", next_status="verifying", evidence=resume)
                step("transition", "implementing", next_status="implementing", evidence=resume)
            else:
                repair = dict(verifying=dict(result=action, cause="标题后缀缺失", summary="已核对修改归属"))
                extra = project / "other.txt"
                write(extra, "越界")
                step("finish", "AUTHORIZATION_SCOPE_VIOLATION", evidence=repair)
                extra.unlink()
                step("finish", "implementing", evidence=repair)


def test_reauthorization():
    """沿用标题修改样例，验证复审前原修改不丢失、额外文件不能抢跑。"""
    import checkpoint as cp

    for stage in ("implementing", "reviewing", "test_preparation", "test_reviewing", "verifying"):
        cp.transition_allowed(dict(status=stage, route="L2"), "awaiting_confirmation", "needs_confirmation")
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        task = "title-change"
        state = dict(task_id=task, route="L2", verification_goal="artifact", review_risk="normal",
                     authorization_scope={"files": ["label.txt"]}, authorization_text="调整标题")
        result = checkpoint(project, "start", payload=dict(state=state, evidence=dict(
            authorized="已授权", requirement_reviewing="仅修改标题")))["result"]
        write(project / "label.txt", "首页")
        extra = project / "other.txt"
        write(extra, "未获授权")
        rejected = transition(project, task, result["generation"], "awaiting_confirmation",
                              "needs_confirmation", expect_ok=False)
        assert rejected["error"]["code"] == "AUTHORIZATION_SCOPE_VIOLATION"
        extra.unlink()
        review = dict(result="passed", quality="passed", basis=["label.txt"], review_mode="self", summary="复核标题")
        result = checkpoint(project, "review", task, dict(expected_generation=2, test_code_changed=False,
                            evidence=dict(implementing=file_implementation("更新标题"), reviewing=review)))["result"]
        assert result["status"] == "verifying"
        waiting = transition(project, task, 4, "awaiting_confirmation", "needs_confirmation")["result"]
        assert waiting["pending_renewal"] and waiting["test_code_changed"] == "unknown"
        assert waiting["changed_files"] == ["label.txt"]
        renewed = dict(requirement_revision=2, authorization_text="同步两个页面的标题",
                       authorization_scope={"files": ["label.txt", "other.txt"]})

        def deny(changes, code):
            response = transition(project, task, 5, "requirement_reviewing", "confirmed",
                                  changes=changes, expect_ok=False)
            assert response["error"]["code"] == code, response

        deny({}, "AUTHORIZATION_REQUIRED")
        deny(dict(renewed, requirement_revision=1), "AUTHORIZATION_IMMUTABLE")
        deny(dict(renewed, authorization_scope={"files": ["other.txt"]}), "AUTHORIZATION_SCOPE_VIOLATION")
        write(extra, "首页")
        deny(renewed, "UNEXPECTED_EARLY_CHANGE")
        extra.unlink()
        current = transition(project, task, 5, "requirement_reviewing", "confirmed", changes=renewed)["result"]
        assert current["requirement_revision"] == 2 and not current["pending_renewal"]
        assert current["manifest_sha256"] == waiting["manifest_sha256"]
        state_path = project / ".lxl-skills" / "state" / (task + ".md")
        saved = cp.parse_state_bytes(state_path.read_bytes(), task, project)[0][0]
        assert saved["stage_evidence"][-1]["prior_authorization"]["authorization_scope"] == state["authorization_scope"]
        assert saved["authorization_scope"] == renewed["authorization_scope"]
        transition(project, task, 6, "implementing", "passed")
        write(extra, "首页")
        request = dict(expected_generation=7, test_code_changed=False,
                       evidence=dict(implementing=file_implementation("同步标题"), reviewing=review))
        rejected = checkpoint(project, "review", task, request, expect_ok=False)
        assert rejected["error"]["code"] == "INCOMPLETE_REVIEW_SCOPE"
        review["basis"].append("other.txt")
        reviewed = checkpoint(project, "review", task, request)["result"]
        assert reviewed["changed_files"] == ["label.txt", "other.txt"]
        assert all((project / name).read_text(encoding="utf8") == "首页" for name in review["basis"])
        done = checkpoint(project, "finish", task, dict(expected_generation=reviewed["generation"],
            evidence=dict(verifying=dict(result="passed", review_mode="automated", summary="两个标题相同")),
            cleanup="passed", processes="none", ports=[], report="两个标题均为首页"))["result"]
        assert done["status"] == "completed" and not state_path.exists()
        assert "两个标题均为首页" in Path(done["report"]).read_text(encoding="utf8")


def test_batch_limits():
    import http_suite as http
    import checkpoint as cp
    paths = []
    release = threading.Event()
    next_request = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            if self.path == "/hold" and not next_request.wait(4):
                return
            if self.path == "/last":
                next_request.set()
            if self.path == "/slow":
                release.wait(5)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"title":"Home"}')

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve()
            write(project / "appsettings.json", "{}")
            cases = [dict(id=name, name=name, acceptance_id=name, mode="read_only", method="GET",
                          path="/" + name, expected=dict(status=200, json_equals={"title": "Home"}))
                     for name in ("first", "slow", "last")]
            suite = dict(base_url=f"http://127.0.0.1:{server.server_port}", noproxy=True, cases=cases,
                         config_source="appsettings.json", report=".lxl-skills/deliveries/limits.md",
                         batch_timeout_seconds=1, max_parallel=1)
            totals = http.execute(project, dict(suite=suite), details=True)
            assert paths == ["/first", "/slow"], paths
            assert [row["result"] for row in totals["cases"]] == ["passed", "failed", "skipped"], totals
            assert "整批超时" in (project / suite["report"]).read_text(encoding="utf8")
            release.set()
            paths.clear()
            cases[1]["path"] = "/hold"
            suite.update(batch_timeout_seconds=10, max_parallel=2)
            totals = http.execute(project, dict(suite=suite))
            assert totals["passed"] == 3 and totals["cases"] == [], totals
            paths.clear()
            cases[0]["expected"]["json_equals"]["title"] = "Other"
            cases[1]["depends_on"] = ["first"]
            cases[2]["depends_on"] = ["slow"]
            suite["batch_timeout_seconds"] = 10
            totals = http.execute(project, dict(suite=suite))
            assert paths == ["/first"] and totals["failed"] == 1 and totals["skipped"] == 2, totals
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert not thread.is_alive()
    cp.check_cleanup(dict(cleanup="passed", processes="exited", ports=[server.server_port]))


def test_compact_flow():
    import checkpoint as cp
    from argparse import Namespace
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        args = Namespace(root=str(project), full_rules=False)
        folder = project / ".lxl-skills"
        reports = folder / "deliveries"
        write(reports / "manual.md", "用户资料")
        write(project / "label.txt", "首页")
        passed = {"result": "passed", "summary": "核对页面标题"}
        review = dict(passed, quality="passed", basis=["label.txt"], review_mode="independent", executor="reader", source="diff")
        evidence = dict(authorized=passed, requirement_reviewing=passed, implementing=file_implementation("更新标题"),
                        reviewing=review, verifying=dict(passed, review_mode="independent", executor="checker", source="comparison"))
        request = dict(evidence=evidence, test_code_changed=False, cleanup="passed",
                       processes="none", ports=[], report="标题与预期一致")

        def reject(code):
            try:
                cp.op_transition(args)
            except cp.StateError as error:
                assert error.code == code, error
                return
            raise AssertionError(code)

        with patch.object(cp, "input_json", side_effect=lambda: fixture_request(project, request, args.task_id)):
            for route in ("L1", "L2"):
                for index in range(100):
                    task = f"{route}-{index:03}"
                    args.task_id = task
                    args.operation = "start"
                    request["state"] = dict(task_id=task, route=route, status="authorized", verification_goal="artifact",
                        test_code_changed="unknown", requirement_revision=1,
                        authorization_scope={"files": ["label.txt"]}, authorization_text="调整标题")
                    request["expected_generation"] = cp.op_init(args)["generation"]
                    write(project / "label.txt", task)
                    args.operation = "review" if route == "L2" else "finish"
                    if index == 0:
                        review.pop("quality")
                        reject("QUALITY_REQUIRED")
                        review["quality"] = "passed"
                    if route == "L2":
                        if index == 1:
                            for stage in ("reviewing", "verifying"):
                                if stage == "verifying":
                                    request["expected_generation"] = cp.op_transition(args)["generation"]
                                    args.operation = "finish"
                                original = evidence[stage]
                                evidence[stage] = dict(original, result="repair_required", cause="标题错误")
                                result = cp.op_transition(args)
                                assert result["status"] == "implementing"
                                request["expected_generation"] = result["generation"]
                                evidence[stage] = original
                                args.operation = "review"
                                write(project / "label.txt", task + stage)
                        request["expected_generation"] = cp.op_transition(args)["generation"]
                        args.operation = "finish"
                        if index == 0:
                            request.pop("report")
                            reject("INVALID_REPORT")
                            request["report"] = "标题与预期一致"
                            with socket.socket() as listener:
                                listener.bind(("127.0.0.1", 0))
                                listener.listen()
                                request.update(ports=[listener.getsockname()[1]], processes="exited")
                                reject("CLEANUP_PENDING")
                    if route == "L2" and index == 2:
                        with patch.object(cp.delivery, "cleanup_evidence", side_effect=PermissionError):
                            try:
                                cp.op_transition(args)
                            except PermissionError:
                                assert (folder / "state" / f"{task}.md").exists()
                            else:
                                raise AssertionError("未触发报告保留失败场景")
                        before = (reports / f"{task}.md").read_bytes()
                    assert cp.op_transition(args)["status"] == "completed"
                    if route == "L2" and index == 2:
                        assert before == (reports / f"{task}.md").read_bytes()
                    request.update(ports=[], processes="none")
                    assert not list((folder / "state").iterdir())
                if route == "L1":
                    assert list(reports.iterdir()) == [reports / "manual.md"]
        assert {p.stem for p in reports.iterdir()} == {"manual", *(f"L2-{i:03}" for i in range(100))}
        assert (reports / "manual.md").read_text(encoding="utf8") == "用户资料"
        latest = (reports / "L2-099.md").read_text(encoding="utf8").splitlines()[0]
        assert latest.startswith(f"<!-- lxl-{cp.REPORT_VERSION} "), latest


def test_report_version_matches_skill():
    import checkpoint as cp
    version = (Path(__file__).resolve().parents[1] / "SKILL.md").read_text(
        encoding="utf8").split('version: "', 1)[1].split('"', 1)[0]
    assert cp.REPORT_VERSION == version.split("-", 1)[0], (cp.REPORT_VERSION, version)
    root = SCRIPT.resolve().parents[1]
    changes = (root / "CHANGELOG.md").read_text(encoding="utf8").splitlines()
    latest = next(line for line in changes if line.startswith("| ") and line[2:3].isdigit())
    assert latest.split("|")[1].strip() == version, (latest, version)
    package = set((root / "scripts/package.txt").read_text(encoding="utf8").splitlines())
    for module in (root / "scripts/lxl_checkpoint").glob("*.py"):
        assert module.relative_to(root).as_posix() in package, module


def test_install_backup_folding_and_prune():
    """Doctor 折叠超过 3 条的历史备份；PruneBackups 仅清理合规纯 previous 批次，保留中断现场和未知目录。"""
    if os.name != "nt":
        print("SKIP Windows 备份治理：当前宿主不是 Windows")
        return
    installer = SCRIPT.with_name("install.ps1")
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        claude = project / "claude-skills"
        codex = project / "codex-skills"
        maint = project / "claude-skills.lxl-skills-backups"
        standard = [
            "20261210T010000Z-11111111aaaaaaaa",
            "20261211T010000Z-22222222bbbbbbbb",
            "20261212T010000Z-33333333cccccccc",
            "20261213T010000Z-44444444dddddddd",
            "20261214T010000Z-55555555eeeeeeee",
        ]
        for name in standard:
            write(maint / name / "previous/marker.txt", name)
        interrupted = maint / "20261215T010000Z-66666666ffffffff"
        write(interrupted / "new/staged.txt", "staged")
        write(interrupted / "previous/prev.txt", "prev")
        foreign = maint / "manual-backup"
        write(foreign / "previous/keep.txt", "keep")

        # Doctor 默认只展示最近 3 条 previous，但展示全部 new，并提示折叠数量
        doc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(installer), "-Doctor",
             "-ClaudeDir", str(claude), "-CodexDir", str(codex)],
            capture_output=True, check=False, timeout=60,
        )
        doc_out = doc.stdout.decode("utf-8", errors="replace")
        assert str(interrupted / "new") in doc_out, doc_out
        assert "历史备份未展开" in doc_out, doc_out

        # DryRun 预览不删除任何文件
        dry = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(installer), "-PruneBackups", "-Keep", "2", "-DryRun",
             "-ClaudeDir", str(claude), "-CodexDir", str(codex)],
            capture_output=True, check=False, timeout=60,
        )
        assert dry.returncode == 0, dry.stderr.decode("utf-8", errors="replace")
        for name in standard:
            assert (maint / name).exists()

        # 正式清理保留最新 2 份标准批次，删除最旧 3 份，绝不碰中断现场和未知目录
        pruned = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(installer), "-PruneBackups", "-Keep", "2",
             "-ClaudeDir", str(claude), "-CodexDir", str(codex)],
            capture_output=True, check=False, timeout=60,
        )
        assert pruned.returncode == 0, pruned.stderr.decode("utf-8", errors="replace")
        for name in standard[:3]:
            assert not (maint / name).exists(), f"应清理旧备份 {name}"
        for name in standard[3:]:
            assert (maint / name).exists(), f"应保留最新备份 {name}"
        assert (interrupted / "new/staged.txt").exists() and (interrupted / "previous/prev.txt").exists()
        assert (foreign / "previous/keep.txt").exists()


def test_http_extract_and_cleanup():
    """提取变量自动脱敏；业务中途失败时，已成功的创建仍由独立 cleanup 清理；创建失败则跳过清理。"""
    created_items = {}
    deleted_items = []
    secret_token = "tok_super_secret_987654"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, payload):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length) if length else b""
            if self.path == "/login":
                self._send(200, {"ok": True, "data": {"token": secret_token}})
            elif self.path == "/items":
                if self.headers.get("Authorization") != f"Bearer {secret_token}":
                    self._send(401, {"ok": False})
                    return
                item_id = "ord-42"
                created_items[item_id] = True
                self._send(201, {"ok": True, "data": {"id": item_id}})
            elif self.path == "/items-fail":
                self._send(500, {"ok": False, "error": "boom"})
            else:
                self._send(404, {"ok": False})

        def do_GET(self):
            if self.path.startswith("/items/"):
                # 故意返回错误业务字段，制造中途断言失败
                self._send(200, {"ok": True, "status": "unexpected", "remaining": len(created_items)})
            else:
                self._send(404, {"ok": False})

        def do_DELETE(self):
            if self.path.startswith("/items/"):
                if self.headers.get("Authorization") != f"Bearer {secret_token}":
                    self._send(401, {"ok": False})
                    return
                item_id = self.path.split("/")[-1]
                deleted_items.append(item_id)
                created_items.pop(item_id, None)
                self._send(200, {"ok": True, "deleted": item_id})
            else:
                self._send(404, {"ok": False})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve()
            write(project / "appsettings.json", "{}")
            # 场景 A：login -> create -> query(失败) -> cleanup 依然执行并脱敏 token
            suite_a = {
                "suite": {
                    "base_url": base_url,
                    "config_source": "appsettings.json",
                    "report": ".lxl-skills/deliveries/extract-a.md",
                    "noproxy": True,
                    "cases": [
                        {
                            "id": "login", "acceptance_id": "AC-1", "name": "登录",
                            "method": "POST", "path": "/login", "mode": "read_only",
                            "extract": {"token": "data.token"},
                            "expected": {"status": 200, "json_equals": {"ok": True}},
                        },
                        {
                            "id": "create", "acceptance_id": "AC-2", "name": "创建",
                            "method": "POST", "path": "/items", "mode": "write_isolated",
                            "depends_on": ["login"],
                            "headers": {"Authorization": "Bearer {{login.token}}"},
                            "extract": {"id": "data.id"},
                            "expected": {"status": 201, "json_equals": {"ok": True}},
                        },
                        {
                            "id": "query", "acceptance_id": "AC-3", "name": "查询失败",
                            "method": "GET", "path": "/items/{{create.id}}", "mode": "dependent",
                            "depends_on": ["create"],
                            "expected": {"status": 200, "json_equals": {"status": "ready"}},
                        },
                    ],
                    "cleanup": [
                        {
                            "id": "clean_item", "acceptance_id": "CL-1", "name": "删除测试单",
                            "method": "DELETE", "path": "/items/{{create.id}}", "mode": "write_isolated",
                            "run_if_passed": ["login", "create"],
                            "cleanup_contract": {"verify_path":"/items/{id}", "count_path":"remaining"},
                            "headers": {"Authorization": "Bearer {{login.token}}"},
                            "expected": {"status": 200, "json_equals": {"ok": True}},
                        },
                    ],
                }
            }
            res_a = subprocess.run(
                [sys.executable, "-B", str(HTTP_SCRIPT), "--root", str(project), "--input", "-", "--details"],
                input=json.dumps(suite_a).encode("utf-8"), capture_output=True, check=False,
            )
            out_a = json.loads(res_a.stdout.decode("utf-8"))
            assert out_a["ok"] is True, out_a
            assert out_a["result"]["result"] == "failed"
            assert out_a["result"]["cleanup"] == {"passed": 1, "failed": 0, "skipped": 0}
            assert deleted_items == ["ord-42"] and not created_items
            report_text = (project / ".lxl-skills/deliveries/extract-a.md").read_text(encoding="utf-8")
            assert secret_token not in report_text, "敏感提取 token 不得泄漏到报告"
            assert "## 清理结果" in report_text

            # 场景 B：创建失败时，清理必须自动跳过，不发送 DELETE
            deleted_items.clear()
            suite_b = {
                "suite": {
                    "base_url": base_url,
                    "config_source": "appsettings.json",
                    "report": ".lxl-skills/deliveries/extract-b.md",
                    "noproxy": True,
                    "cases": [
                        {
                            "id": "create_bad", "acceptance_id": "AC-1", "name": "创建失败",
                            "method": "POST", "path": "/items-fail", "mode": "write_isolated",
                            "extract": {"id": "data.id"},
                            "expected": {"status": 201, "json_equals": {"ok": True}},
                        },
                    ],
                    "cleanup": [
                        {
                            "id": "clean_bad", "acceptance_id": "CL-1", "name": "不应触发清理",
                            "method": "DELETE", "path": "/items/{{create_bad.id}}", "mode": "write_isolated",
                            "run_if_passed": ["create_bad"],
                            "cleanup_contract": {"verify_path":"/items/{id}", "count_path":"remaining"},
                            "expected": {"status": 200, "json_equals": {"ok": True}},
                        },
                    ],
                }
            }
            res_b = subprocess.run(
                [sys.executable, "-B", str(HTTP_SCRIPT), "--root", str(project), "--input", "-"],
                input=json.dumps(suite_b).encode("utf-8"), capture_output=True, check=False,
            )
            out_b = json.loads(res_b.stdout.decode("utf-8"))
            assert out_b["ok"] is True and out_b["result"]["cleanup"]["skipped"] == 1
            assert deleted_items == [] and out_b["result"]["cleanup_pending"]
    finally:
        server.shutdown()
        server.server_close()


def test_http_base_suite_and_export():
    """通过时导出脱敏套件并支持 --base-suite 合并运行；失败时不导出。"""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            code = 200 if self.path in ("/ping", "/extra") else 500
            raw = json.dumps({"ok": code == 200, "path": self.path}).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve()
            write(project / "appsettings.json", "{}")
            literal_secret = "Bearer literal_secret_xyz"
            suite1 = {
                "suite": {
                    "base_url": base_url,
                    "config_source": "appsettings.json",
                    "report": ".lxl-skills/deliveries/export-1.md",
                    "noproxy": True,
                    "redact": ["custom_secret_val"],
                    "cases": [
                        {
                            "id": "ping", "acceptance_id": "AC-1", "name": "健康检查",
                            "method": "GET", "path": "/ping", "mode": "read_only",
                            "headers": {"Authorization": literal_secret, "X-Trace": "custom_secret_val"},
                            "expected": {"status": 200, "json_equals": {"ok": True}},
                        },
                    ],
                }
            }
            r1 = subprocess.run(
                [sys.executable, "-B", str(HTTP_SCRIPT), "--root", str(project), "--input", "-",
                 "--export-suite", ".lxl-skills/suites/base.json"],
                input=json.dumps(suite1).encode("utf-8"), capture_output=True, check=False,
            )
            o1 = json.loads(r1.stdout.decode("utf-8"))
            assert o1["ok"] is True and o1["result"]["exported_suite"] == ".lxl-skills/suites/base.json", o1
            exported_text = (project / ".lxl-skills/suites/base.json").read_text(encoding="utf-8")
            assert literal_secret not in exported_text and "custom_secret_val" not in exported_text
            assert "[REDACTED]" in exported_text

            # 合并 base-suite 与新增用例一起执行
            suite2 = {
                "suite": {
                    "base_url": base_url,
                    "config_source": "appsettings.json",
                    "report": ".lxl-skills/deliveries/export-2.md",
                    "noproxy": True,
                    "cases": [
                        {
                            "id": "extra", "acceptance_id": "AC-2", "name": "增量用例",
                            "method": "GET", "path": "/extra", "mode": "read_only",
                            "expected": {"status": 200, "json_equals": {"ok": True}},
                        },
                    ],
                }
            }
            r2 = subprocess.run(
                [sys.executable, "-B", str(HTTP_SCRIPT), "--root", str(project), "--input", "-",
                 "--base-suite", ".lxl-skills/suites/base.json"],
                input=json.dumps(suite2).encode("utf-8"), capture_output=True, check=False,
            )
            o2 = json.loads(r2.stdout.decode("utf-8"))
            assert o2["ok"] is True and o2["result"]["passed"] == 2 and o2["result"]["failed"] == 0, o2

            import http_suite as http
            export = ".lxl-skills/suites/complete.json"
            full = dict(suite2["suite"], task_id="complete", requirement_revision=1,
                        report=".lxl-skills/deliveries/complete.md",
                        cases=suite1["suite"]["cases"] + suite2["suite"]["cases"])
            first = http.execute(project, {"suite": full}, export_suite=export)
            partial = dict(full, cases=full["cases"][1:], incremental=True, report_sha256=first["report_sha256"])
            retry = http.execute(project, {"suite": partial}, export_suite=export)
            assert retry["passed"] == 2 and retry["exported_suite"] is None and retry["export_skipped"]
            assert len(http.load_base_suite(project, export)[0]) == 2
            inc_new = ".lxl-skills/suites/inc-only.json"
            assert http.write_export(project, inc_new, {"schema_version": 1, "incremental": True, "cases": []}) == inc_new
            assert http.write_export(project, inc_new, {"schema_version": 1, "incremental": True, "cases": [{"id": "x"}]}) is None
            assert json.loads((project / inc_new).read_text(encoding="utf-8"))["cases"] == []

            # 失败时不得写入导出套件
            suite3 = {
                "suite": {
                    "base_url": base_url,
                    "config_source": "appsettings.json",
                    "report": ".lxl-skills/deliveries/export-3.md",
                    "noproxy": True,
                    "cases": [
                        {
                            "id": "bad", "acceptance_id": "AC-3", "name": "失败用例",
                            "method": "GET", "path": "/fail", "mode": "read_only",
                            "expected": {"status": 200, "json_equals": {"ok": True}},
                        },
                    ],
                }
            }
            r3 = subprocess.run(
                [sys.executable, "-B", str(HTTP_SCRIPT), "--root", str(project), "--input", "-",
                 "--export-suite", ".lxl-skills/suites/should-not-exist.json"],
                input=json.dumps(suite3).encode("utf-8"), capture_output=True, check=False,
            )
            o3 = json.loads(r3.stdout.decode("utf-8"))
            assert o3["ok"] is True and o3["result"]["exported_suite"] is None
            assert not (project / ".lxl-skills/suites/should-not-exist.json").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_status_overview_and_profile():
    """status 省略 task-id 返回多任务与锁总览；profile 支持授权写入与过期检测。"""
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        write(project / "src/app.py", "print('ok')\n")
        write(project / "appsettings.json", "{}")

        # 空项目 status 总览与缺失 profile
        empty = checkpoint(project, "status")["result"]
        assert empty["kind"] == "overview" and empty["status"] == "no_active_task"
        assert empty["profile"] == {"present": False, "stale": False}
        missing_prof = checkpoint(project, "profile")["result"]
        assert missing_prof["present"] is False and missing_prof["stale"] is False

        # 未经确认拒绝写入 profile
        denied = checkpoint(project, "profile", payload={"profile": {"stack": "dotnet"}},
                            expect_ok=False, extra=["--write"])
        assert denied["error"]["code"] == "USER_CONFIRMATION_REQUIRED"

        # 授权后写入 profile 并核对新鲜/过期状态
        saved = checkpoint(project, "profile", payload={
            "user_confirmed": True,
            "profile": {
                "stack": "dotnet-webapi",
                "commands": {"build": "dotnet build", "test": "dotnet test"},
                "config_sources": ["appsettings.json"],
                "detection_hints": {"watch_ignored_files": ["private/local.json"]},
                "auth_hint": "POST /login -> data.token",
            },
        }, extra=["--write"])["result"]
        assert saved["present"] is True and saved["stale"] is False and saved["missing_configs"] == []

        # 初始化两个任务 + 1 个残留锁文件
        init_task(project, "task-a", ["src/app.py"], route="L1")
        init_task(project, "task-b", ["src/app.py"], route="L2")
        write(project / ".lxl-skills/state/stale.lock", "")

        overview = checkpoint(project, "status")["result"]
        assert overview["kind"] == "overview" and overview["status"] == "active_tasks"
        assert overview["count"] == 2
        assert {row["task_id"] for row in overview["tasks"]} == {"task-a", "task-b"}
        assert [row["index"] for row in overview["tasks"]] == [1, 2]
        assert overview["locks"] == ["stale.lock"]
        assert overview["profile"] == {"present": True, "stale": False}

        # 删除引用的配置文件后，profile 自动标为 stale
        (project / "appsettings.json").unlink()
        stale_prof = checkpoint(project, "profile")["result"]
        assert stale_prof["present"] is True and stale_prof["stale"] is True
        assert stale_prof["missing_configs"] == ["appsettings.json"]


def test_unsupported_state_version_rejected():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        write(project / ".lxl-skills/state/legacy-v2.md", "---\nstate_version: 2\ntask_id: legacy-v2\n---\n")
        err = checkpoint(project, "check", "legacy-v2", expect_ok=False)["error"]
        assert err["code"] == "UNSUPPORTED_VERSION"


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


def test_service_verify_parse_config():
    with tempfile.TemporaryDirectory() as temp:
        cfg = Path(temp) / "appsettings.json"
        raw = (
            "\ufeff{\n"
            "  // 整行注释\n"
            '  "Urls": "http://127.0.0.1:15019",\n'
            '  "ApiSecret": "super-secret-value",\n'
            '  "pgsqlConns": [\n'
            "    {\n"
            '      "connectionString": "Host=127.0.0.1;Port=5432;Username=demo;Password=my_pass_123;",\n'
            '      "schemas": [\n'
            '        "esmart_mold_manage", //默认\n'
            '        "esmart_netmsv_material", /* 块注释 */\n'
            "      ],\n"
            "    },\n"
            "  ],\n"
            "}\n"
        )
        cfg.write_text(raw, encoding="utf-8")
        res = service_verify(["parse-config", "--file", str(cfg)])["result"]["config"]
        assert res["Urls"] == "http://127.0.0.1:15019"
        assert res["ApiSecret"] == "***"
        conn = res["pgsqlConns"][0]["connectionString"]
        assert "my_pass_123" not in conn and "Password=***" in conn
        assert res["pgsqlConns"][0]["schemas"] == ["esmart_mold_manage", "esmart_netmsv_material"]
        key_res = service_verify(["parse-config", "--file", str(cfg), "--key", "pgsqlConns.0.schemas"])["result"]
        assert key_res["value"] == ["esmart_mold_manage", "esmart_netmsv_material"]
        multi_res = service_verify(
            ["parse-config", "--file", str(cfg), "--key", "Urls", "--key", "ApiSecret", "--key", "NotExist"]
        )["result"]
        assert multi_res["values"]["Urls"] == "http://127.0.0.1:15019"
        assert multi_res["values"]["ApiSecret"] == "***"
        assert multi_res["values"]["NotExist"] is None
        assert multi_res["missing"] == ["NotExist"]


def test_request_deadline_and_chain():
    """持续分段返回不能重置总预算；直接引用提速也要拒绝无依赖的变量。"""
    import time
    import http_suite as http
    import service_verify as sv

    class Drip(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                for byte in body:
                    self.wfile.write(bytes([byte]))
                    time.sleep(.08)
            except ConnectionError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Drip)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        case = dict(id="ping", acceptance_id="AC1", name="慢速响应", method="GET", path="/drip",
                    mode="read_only", expected={"status": 200, "json_equals": {"ok": True}})
        url = f"http://127.0.0.1:{server.server_port}"
        result = sv._run_case(dict(case, timeout_seconds=1), url, deadline=time.monotonic()+.2)
        assert not result["passed"] and result["elapsed_ms"] < 750 and result["errors"], result
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            write(root / "appsettings.json", "{}")
            parent = dict(case, extract={"id": "data.id"})
            child = dict(case, id="child", path="/items/{{ping.id}}", depends_on=["ping"])
            suite = dict(base_url=url, config_source="appsettings.json", report=".lxl-skills/deliveries/chain.md",
                         cases=[parent, child])
            assert http.validate_suite(root, {"suite": suite}) == suite
            for broken in (dict(child, depends_on=[]), dict(child, path="/items/{{ping.other}}")):
                try:
                    http.validate_suite(root, {"suite": dict(suite, cases=[parent, broken])})
                except http.SuiteError as exc:
                    assert exc.code == "INVALID_CASE"
                else:
                    raise AssertionError("未声明的引用不应通过")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    assert not thread.is_alive() and sv.inspect_port(server.server_port)["released"]


def test_tree_and_incomplete_scan():
    from lxl_checkpoint import manifest, common, process_tree
    from unittest.mock import patch
    import socket
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        write(root / "draft.txt", "user draft")
        original = Path.lstat
        def denied(path):
            if path.name == "draft.txt":
                raise PermissionError("draft.txt")
            return original(path)
        with patch.object(Path, "lstat", denied):
            try:
                manifest.full_manifest(root, ".")
            except common.StateError as exc:
                assert exc.code == "SCAN_INCOMPLETE"
            else:
                raise AssertionError("读取异常不应形成可信清单")
        # 子进程不占任何申报端口，使用独立管道的 EOF 验证它确实退出。
        child = "import time; print('child-ready', flush=True); time.sleep(15)"
        parent = "import sys,subprocess,time; subprocess.Popen([sys.executable,'-c',sys.argv[1]]);time.sleep(15)"
        proc = process_tree.start_service([sys.executable, "-c", parent, child], stdout=subprocess.PIPE)
        try:
            assert proc.stdout.readline().strip() == b"child-ready"
        finally:
            info = process_tree.stop_service(proc, 3)
        assert info["exited"] and proc.communicate(timeout=2)[0] == b"", info


def test_service_crash_and_conflict():
    import socket
    import service_verify as sv
    with tempfile.TemporaryDirectory() as temp:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        script = Path(temp) / "crash.py"
        write(script, """from http.server import BaseHTTPRequestHandler, HTTPServer
import os, sys
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Length', '11')
        self.end_headers()
        self.wfile.write(b'{"ok":true}')
        self.wfile.flush()
        os._exit(23)
HTTPServer(('127.0.0.1',int(sys.argv[1])),H).serve_forever()
""")
        ping = dict(acceptance_id='ping', name='ping', mode='read_only', method='GET', id="ping", path="/ping", expected={"status": 200, "json_equals": {"ok": True}})
        spec = dict(cmd=[sys.executable, "-B", str(script), str(port)], cwd=temp, ports=[port],
                    data_writes=False, verify_cmd=[sys.executable, "-c", "import time; time.sleep(.2)"], cases=[ping])
        for extra in (dict(expected={"json_equals": {"ok": True}}), dict(expected={"status": 200}),
                      dict(assert_text_contains=["NEVER-HERE"]), dict(assert_json={"ok": 1}), dict(expect_status=404)):
            err = service_verify(["run", "--input", "-"], dict(spec, cases=[dict(ping, **extra)]), False)
            assert err["error"]["code"] == "INVALID_CASE" and sv.inspect_port(port)["released"]
        result = service_verify(["run", "--input", "-"], spec)["result"]
        assert result["cases"][0]["passed"] and result["process"]["exit_code"] == 23, result
        assert not result["passed"] and result["ports_released"] and result["failures"]


def test_port_unknown_and_suite_timeout():
    """故障注入仅用于复现系统拒绝探测，服务正常启停另有实测。"""
    from argparse import Namespace
    from unittest.mock import patch
    import service_verify as sv
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    args = Namespace(ports=[port], input="-")
    spec = {"cmd": [sys.executable, "-c", "raise SystemExit(1)"], "ports": [port]}
    with patch.object(sv, "_tcp_bind_free", return_value=None), patch.object(sv, "load_json_input", return_value=spec):
        state = sv.op_check_ports(args)
        assert not state["all_released"] and state["unknown"] == [port] and not state["occupied"]
        try:
            sv.op_run(args)
        except sv.VerifyError as exc:
            assert exc.code == "PORT_UNKNOWN"
        else:
            raise AssertionError("端口未知仍然启动服务")
    assert sv.op_check_ports(args)["all_released"]
    cfg = {"payload": {"suite": {}}}
    assert sv.suite_timeout(cfg) == 345
    cfg["payload"]["suite"]["batch_timeout_seconds"] = 2
    assert sv.suite_timeout(cfg) == 19
    spec["http_suite"] = dict(cfg, timeout=4)
    response = service_verify(["run", "--input", "-"], spec, expect_ok=False)
    assert response["error"]["code"] == "INVALID_INPUT" and "19" in response["error"]["message"]


def test_service_verify_run_and_ports():
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    pre = service_verify(["check-ports", "--ports", str(port)])["result"]
    assert pre["all_released"] is True and pre["occupied"] == []

    server_code = (
        "import json, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "port = int(sys.argv[1])\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def log_message(self, *a): pass\n"
        "    def do_GET(self):\n"
        "        body = json.dumps({'ok': True, 'path': self.path}).encode()\n"
        "        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(body)\n"
        "    def do_POST(self):\n"
        "        n = int(self.headers.get('Content-Length', '0'))\n"
        "        req = json.loads(self.rfile.read(n) or b'{}')\n"
        "        body = json.dumps({'page': {'totalCount': 2}, 'sortType': req.get('SortType')}).encode()\n"
        "        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(body)\n"
        "HTTPServer(('127.0.0.1', port), H).serve_forever()\n"
    )
    with tempfile.TemporaryDirectory() as temp:
        tmp = Path(temp)
        srv = tmp / "mini_srv.py"
        srv.write_text(server_code, encoding="utf-8")
        marker = tmp / "marker.txt"
        spec = {
            "cmd": [sys.executable, "-B", str(srv), str(port)],
            "cwd": str(tmp),
            "ports": [port],
            "ready": {
                "tcp_port": port,
                "tcp_timeout": 10,
                "http_url": f"http://127.0.0.1:{port}/health",
                "http_timeout": 10,
                "http_retries": 3,
            },
            "data_writes": False,
            "setup_cmd": [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('created')"],
            "cases": [
                {'acceptance_id':'get_health', 'name':'get_health', 'mode':'read_only',
                    "id": "get_health",
                    "method": "GET",
                    "url": f"http://127.0.0.1:{port}/health",
                    "expected": {"status": 200, "json_equals": {"ok": True}},
                },
                {'acceptance_id':'post_sort', 'name':'post_sort', "headers":{"Content-Type":"application/json"},
                    "id": "post_sort", "mode": "read_only",
                    "method": "POST",
                    "url": f"http://127.0.0.1:{port}/api/query",
                    "body": {"SortType": 1},
                    "expected": {"status": 200, "json_equals": {"page.totalCount": 2, "sortType": 1}},
                    "select": ["sortType"],
                },
            ],
            "cleanup_cmd": [sys.executable, "-c", f"import pathlib; pathlib.Path({str(marker)!r}).unlink(missing_ok=True)"],
        }
        unsafe = dict(spec, cases=[dict(spec["cases"][1], mode="write_isolated")], cleanup_cmd=None)
        assert service_verify(["run", "--input", "-"], unsafe, False)["error"]["code"] == "CLEANUP_REQUIRED"
        assert not marker.exists()
        run_res = service_verify(["run", "--input", "-"], payload=spec)["result"]
        assert run_res["passed"] is True, run_res
        assert run_res["process"]["exited"] is True
        assert run_res["ports_released"] is True
        assert not marker.exists()
        assert run_res["cases"][1]["selected"] == {"sortType": 1}

        for remaining in (1, 0):
            cleanup = list(spec["cleanup_cmd"])
            cleanup[-1] += f"; print('{{\"remaining\":{remaining}}}')"
            result = service_verify(["run", "--input", "-"], dict(spec, data_writes=True, cleanup_cmd=cleanup))["result"]
            assert result["passed"] == (remaining == 0) and result["ports_released"] and not marker.exists(), result
            assert result["data_cleanup"] == ("pending" if remaining else "verified_zero")
        plain = list(spec["cleanup_cmd"])
        plain[-1] += "; print('cleaned')"
        non_json = service_verify(["run", "--input", "-"], dict(spec, data_writes=True, cleanup_cmd=plain))["result"]
        assert not non_json["passed"] and non_json["data_cleanup"] == "pending", non_json
        assert non_json["cleanup"]["ok"] and non_json["cleanup"]["exit_code"] == 0 and "cleaned" in non_json["cleanup"]["stdout"]
        assert "未取得实测零残留证据" in non_json["failures"]
        timeout_spec = dict(spec, verify_timeout=.2,
                            verify_cmd=[sys.executable, "-c", "import time;time.sleep(3)"])
        timed = service_verify(["run", "--input", "-"], payload=timeout_spec)["result"]
        assert not timed["passed"] and "超时" in timed["failures"][0] and timed["cleanup"]["ok"], timed
        assert timed["process"]["exited"] and timed["ports_released"] and not marker.exists()

        # 断言失败时仍必须执行 cleanup_cmd、停服并释放端口
        bad_spec = dict(spec)
        bad_spec["cases"] = [{'acceptance_id':'must_fail', 'name':'must_fail', 'mode':'read_only',
            "id": "must_fail",
            "method": "GET",
            "url": f"http://127.0.0.1:{port}/health",
            "expected": {"status": 200, "json_equals": {"ok": False}},
        }]
        fail_res = service_verify(["run", "--input", "-"], payload=bad_spec)["result"]
        assert fail_res["passed"] is False
        assert fail_res["process"]["exited"] is True
        assert fail_res["ports_released"] is True
        assert not marker.exists()


def test_optional_diagnostics_compatibility():
    """诊断开关只增加耗时字段，不能改变 HTTP 或服务验收结果。"""
    import socket
    import http_suite as http

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        def suite_payload(project):
            write(project / "appsettings.json", "{}")
            return {
                "suite": {
                    "task_id": "diag-http",
                    "requirement_revision": 1,
                    "base_url": base_url,
                    "config_source": "appsettings.json",
                    "report": ".lxl-skills/deliveries/diag-http.md",
                    "cases": [{
                        "id": "probe",
                        "acceptance_id": "AC-DIAG",
                        "name": "诊断兼容探测",
                        "mode": "read_only",
                        "method": "GET",
                        "path": "/health",
                        "expected": {"status": 200, "text_contains": ["ok"]},
                    }],
                }
            }

        with tempfile.TemporaryDirectory() as plain_temp, tempfile.TemporaryDirectory() as diag_temp:
            plain_project = Path(plain_temp).resolve()
            diag_project = Path(diag_temp).resolve()
            plain = http.execute(plain_project, suite_payload(plain_project), details=True)
            detailed = http.execute(
                diag_project, suite_payload(diag_project), details=True, diagnostics=True)
            assert plain["result"] == "passed" and plain["passed"] == 1
            assert "diagnostics" not in plain
            assert (plain["passed"], plain["failed"], plain["result"]) == (
                detailed["passed"], detailed["failed"], detailed["result"])
            assert [(row["id"], row["result"]) for row in plain["cases"]] == [
                (row["id"], row["result"]) for row in detailed["cases"]
            ]
            timing = detailed["diagnostics"]["timing_ms"]
            assert {"preparation", "validation", "case_execution",
                    "report_generation", "report_write", "response_and_export", "total"} <= timing.keys()
            assert all(value >= 0 for value in timing.values())

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve()
            server_script = project / "diag_server.py"
            server_script.write_text(
                """from http.server import BaseHTTPRequestHandler, HTTPServer
import sys

class H(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = b'{"ok":1,"items":[]}'
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

HTTPServer(('127.0.0.1', int(sys.argv[1])), H).serve_forever()
""",
                encoding="utf-8",
            )
            spec = {
                "cmd": [sys.executable, "-B", str(server_script), str(port)],
                "cwd": str(project),
                "ports": [port],
                "ready": {
                    "tcp_port": port,
                    "http_url": f"http://127.0.0.1:{port}/health",
                    "http_timeout": 5,
                    "http_retries": 1,
                },
                "cases": [{'acceptance_id':'health', 'name':'health', 'mode':'read_only',
                    "id": "health",
                    "method": "GET",
                    "url": f"http://127.0.0.1:{port}/health",
                    "expected": {"status": 200, "text_contains": ["ok"], "json_equals": {"ok": 1}, "lists": {"items": {"count": 0}}},
                }],
            }
            marker = project / "running.txt"
            spec["data_writes"] = False
            spec["setup_cmd"] = [sys.executable, "-c", "from pathlib import Path; Path('running.txt').touch()"]
            spec["cleanup_cmd"] = [sys.executable, "-c", "from pathlib import Path; Path('running.txt').unlink()"]
            payload = suite_payload(project)
            payload["suite"]["base_url"] = f"http://127.0.0.1:{port}"
            spec["http_suite"] = {"root": str(project), "payload": payload, "details": True}
            # 内层通过而最终核查失败，不得跳过外层事实直接签发报告。
            failed_outer = service_verify(["run", "--input", "-"], dict(spec,
                verify_cmd=[sys.executable, "-c", "raise SystemExit(9)"]))["result"]
            inner = failed_outer["http_suite"]["result"]
            assert not failed_outer["passed"] and failed_outer["verify_cmd"]["exit_code"] == 9
            assert inner["result"] == "passed" and failed_outer["ports_released"] and not marker.exists()
            error = checkpoint(project, "finish-test", "diag-http", dict(cleanup="passed", processes="exited",
                ports=[port], report_sha256=inner["report_sha256"]), expect_ok=False)["error"]
            assert error["code"] == "VERIFICATION_FAILED", error
            before = (project / inner["report"]).read_bytes()
            try:
                http.execute(project, payload)
            except http.SuiteError as exc:
                assert exc.code == "SERVICE_REQUIRED", exc
            else:
                raise AssertionError("单跑内层批测不应覆盖外层失败")
            assert (project / inner["report"]).read_bytes() == before
            for success in (True, False):
                if not success:
                    payload["suite"].update(task_id="diag-invalid", report=".lxl-skills/deliveries/diag-invalid.md")
                    spec["cases"][0]["expected"] = {"status": 200, "text_contains": ["missing-text"],
                                                    "json_equals": {"ok": True},
                                                    "lists": {"items": {"all": {"code": "MAT-001"}}}}
                    payload["suite"]["cases"][0]["expected"] = dict(spec["cases"][0]["expected"])
                for diag in (False, True):
                    cmd = [sys.executable, "-B", str(SERVICE_SCRIPT), "run", "--input", "-", "--strict-exit"]
                    if diag:
                        cmd.append("--diagnostics")
                    proc = subprocess.run(cmd, input=json.dumps(spec).encode(), capture_output=True, timeout=60)
                    assert proc.returncode == (0 if success else 1), proc.stdout
                    result = json.loads(proc.stdout)["result"]
                    assert result["passed"] is success and result["cases"][0]["passed"] is success, result
                    assert result["process"]["exited"] and result["ports_released"]
                    assert result["cleanup"]["ok"] and not marker.exists()
                    nested = result["http_suite"]["result"]
                    verdict = "passed" if success else "failed"
                    assert nested["result"] == nested["cases"][0]["result"] == verdict
                    report = (project / nested["report"]).read_text(encoding="utf-8")
                    assert f"result: {verdict}" in report
                    if not success:
                        errors = " ".join(result["cases"][0]["errors"])
                        assert all(k in errors for k in ("JSON ok", "非空", "missing-text")), errors
                        failed = [c for c in result["cases"][0]["checks"] if not c["passed"]]
                        assert any(c["name"] == "JSON ok" and c["expected"] is True
                                   and type(c["actual"]) is int and c["actual"] == 1 for c in failed), failed
                        assert all(k in report for k in ("JSON ok", "非空", "missing-text")), report
                    assert ("diagnostics" in nested) == ("diagnostics" in result) == diag
                    if diag:
                        detailed = result
            timing = detailed["diagnostics"]["timing_ms"]
            assert {"preflight", "process_start", "tcp_probe", "http_probe",
                    "setup", "cases", "http_suite", "verify_command",
                    "verification", "cleanup", "process_stop", "port_release", "total"} <= timing.keys()
            assert all(value >= 0 for value in timing.values())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert not thread.is_alive()


def test_profile_ports_and_start_defaults():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        write(project / "a.txt", "v1")
        write(project / "appsettings.json", "{}")
        # 扩展的 ports 与 ready_url 可正常保存读取
        prof = checkpoint(project, "profile", payload={
            "user_confirmed": True,
            "profile": {
                "stack": "dotnet",
                "config_sources": ["appsettings.json"],
                "ports": [15019, 17019],
                "ready_url": "http://127.0.0.1:15019/api/health",
            },
        }, extra=["--write"])["result"]
        assert prof["present"] is True and prof["stale"] is False
        assert prof["profile"]["ports"] == [15019, 17019]
        assert prof["profile"]["ready_url"] == "http://127.0.0.1:15019/api/health"
        write(project / "appsettings.json", json.dumps({"Urls": "http://127.0.0.1:17019"}))
        invalidated = checkpoint(project, "profile")["result"]
        assert invalidated["stale"] and invalidated["changed_configs"] == ["appsettings.json"]
        # 非法端口被拒绝
        bad_prof = checkpoint(project, "profile", payload={
            "user_confirmed": True,
            "profile": {"ports": [0]},
        }, extra=["--write"], expect_ok=False)["error"]
        assert bad_prof["code"] == "INVALID_PROFILE"
        # start 省略 planned_files 时自动从 authorization_scope.files 补齐具体路径（忽略通配符）
        start_res = checkpoint(project, "start", payload={
            "state": {
                "task_id": "l1-default-planned",
                "route": "L1",
                "authorization_scope": {"files": ["a.txt", "src/*.cs"]},
                "authorization_text": "L1 自动补齐 planned_files 测试",
            },
            "evidence": {"authorized": "已授权", "requirement_reviewing": "已复核"},
        })["result"]
        state_file = project / ".lxl-skills/state/l1-default-planned.md"
        _, header, _ = state_file.read_text(encoding="utf-8").split("---", 2)
        saved = json.loads(header)
        assert saved["planned_files"] == ["a.txt"]
        assert start_res["generation"] == 2


def test_service_verify_assertions_template_and_bridge():
    import socket
    tpl1 = service_verify(["template", "--mode", "l1"])["result"]
    tpl2 = service_verify(["template", "--mode", "l2"])["result"]
    assert tpl1["mode"] == "l1" and "cases" in tpl1["template"]
    assert tpl2["mode"] == "l2" and "http_suite" in tpl2["template"]
    import http_suite as http
    tpl = service_verify(["template", "--mode", "l2", "--scenario", "write-read"])["result"]["template"]
    plan = tpl["http_suite"]["payload"]["suite"]
    http.validate_plan(dict(plan, _nested_service=True, _external_cleanup=True))
    assert plan["cases"][1]["depends_on"] == [plan["cases"][0]["id"]] and tpl["cleanup_cmd"]
    for patch in [dict(depends_on=["other"]), dict(expect_status=200), dict(assert_json={"ok": True}),
                  dict(assert_len={"data": 1}), dict(expected={"status": 200, "lengths": {"data": {"min": "1"}}}),
                  dict(expected={"status": 200, "lengths": {"data": {"min": 2, "max": 1}}}),
                  dict(expected={"status": 200, "order": [1]})]:
        spec = dict(tpl1["template"], cases=[dict(tpl1["template"]["cases"][0], **patch)])
        assert service_verify(["run", "--input", "-"], spec, False)["error"]["code"] == "INVALID_CASE"

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    server_code = (
        "import json, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "port = int(sys.argv[1])\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def log_message(self, *a): pass\n"
        "    def do_GET(self):\n"
        "        body = json.dumps({'ok': True, 'data': [{'code': 'B', 'sort': 1}, {'code': 'A', 'sort': 2}]}).encode()\n"
        "        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(body)\n"
        "HTTPServer(('127.0.0.1', port), H).serve_forever()\n"
    )
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        write(project / "a.txt", "v1")
        write(project / "appsettings.json", "{}")
        srv = project / "mini_bridge.py"
        srv.write_text(server_code, encoding="utf-8")

        # 1) 启动 L2 normal 任务（声明必验项，自动补齐 planned_files）
        start_res = checkpoint(project, "start", payload={
            "state": {
                "task_id": "bridge-l2",
                "route": "L2", "verification_goal": "business", "acceptance_ids": ["AC-01", "order_check"],
                "review_risk": "normal",
                "authorization_scope": {"files": ["a.txt"]},
                "authorization_text": "验证 service_verify 与 http_suite 桥接及 finish 透传",
            }, "evidence": {"requirement_reviewing": "核对列表与排序"}
        })["result"]
        assert start_res["generation"] == 2
        write(project / "a.txt", "v2")
        rev_res = checkpoint(project, "review", "bridge-l2", payload={
            "expected_generation": start_res["generation"],
            "test_code_changed": False,
            "evidence": {
                "implementing": file_implementation("已修改 a.txt"),
                "reviewing": {"result": "passed", "quality": "passed", "review_mode": "self",
                              "basis": ["a.txt"], "summary": "自检通过"},
            },
        })["result"]

        # 1b) template 暴露 include_body，活跃开发任务禁止用正式 task_id 跑非同名 -probe.md 探测报告
        assert service_verify(["template", "--mode", "l1"])["result"]["template"]["cases"][0].get("include_body") is True
        assert any("include_body=true" in n for n in service_verify(["template", "--mode", "l2"])["result"]["notes"])
        bad_tf = service_verify(["run", "--input", "-"], payload={
            "temporary_files": "", "cmd": [sys.executable, "-V"], "cwd": str(project), "ports": [port],
        }, expect_ok=False)
        assert bad_tf["error"]["code"] == "INVALID_INPUT", bad_tf
        bad_probe = service_verify(["run", "--input", "-"], payload={
            "root": str(project), "task_id": "bridge-l2",
            "cmd": [sys.executable, "-B", str(srv), str(port)], "cwd": str(project), "ports": [port],
            "http_suite": {"root": str(project), "payload": {"suite": {
                "task_id": "bridge-l2", "requirement_revision": 1, "base_url": f"http://127.0.0.1:{port}",
                "config_source": "appsettings.json", "report": ".lxl-skills/deliveries/bridge-l2-probe.md",
                "cases": [{"id": "p1", "acceptance_id": "AC-01", "name": "探测", "mode": "read_only",
                           "method": "GET", "path": "/api/list", "expected": {"status": 200, "text_contains": ["ok"]}}],
            }}},
        }, expect_ok=False)
        assert bad_probe["error"]["code"] == "INVALID_REPORT" and "include_body" in bad_probe["error"]["message"], bad_probe

        # 2) 用 service_verify.py run 同时测高频断言 + http_suite 桥接
        evidence_file = project / ".lxl-skills/evidence/bridge-l2/check.py"
        write(evidence_file, "temporary")
        run_res = service_verify(["run", "--input", "-"], payload={
            "temporary_files": ["check.py"],
            "cmd": [sys.executable, "-B", str(srv), str(port)],
            "cwd": str(project),
            "ports": [port],
            "ready": {"tcp_port": port, "http_url": f"http://127.0.0.1:{port}/api/list", "http_timeout": 10},
            "cases": [{'acceptance_id':'order_check', 'name':'order_check', 'mode':'read_only',
                "id": "order_check",
                "method": "GET",
                "url": f"http://127.0.0.1:{port}/api/list",
                "expected": {
                    "status": 200,
                    "lengths": {"data": 2},
                    "order": {"list": "data", "field": "code", "expected": ["B", "A"]},
                    "not_null": ["ok", "data.0.code"],
                },
            }],
            "http_suite": {
                "root": str(project),
                "payload": {
                    "suite": {
                        "task_id": "bridge-l2",
                        "requirement_revision": 1,
                        "base_url": f"http://127.0.0.1:{port}",
                        "config_source": "appsettings.json",
                        "report": ".lxl-skills/deliveries/bridge-l2.md",
                        "cases": [{
                            "id": "s1",
                            "acceptance_id": "AC-01",
                            "name": "列表校验",
                            "mode": "read_only",
                            "method": "GET",
                            "path": "/api/list",
                            "expected": {"status": 200, "json_equals": {"ok": True}},
                        }],
                    }
                },
            },
        })["result"]
        assert run_res["passed"] is True, run_res
        assert run_res["http_suite"]["ok"] is True
        assert run_res["http_suite"]["result"]["report_sha256"]

        # 矛盾证据必须在签发及删除状态前停止，重试仍使用原 generation。
        conflict = checkpoint(project, "finish", "bridge-l2", payload={
            "expected_generation": rev_res["generation"], "cleanup": "passed", "ports": [port],
            "processes": "exited", "report_sha256": run_res["http_suite"]["result"]["report_sha256"],
            "evidence": {"verifying": {"result": "passed", "review_mode": "automated", "summary": "手工通过"}},
            "service_verify": dict(run_res, passed=False, failures=["业务断言失败"]),
        }, expect_ok=False)
        assert conflict["error"]["code"] == "VERIFICATION_FAILED"
        assert (project / ".lxl-skills/state/bridge-l2.md").exists()
        assert evidence_file.exists() and run_res["temporary_evidence"]["task"] == "bridge-l2"
        # 3) finish 直接透传 service_verify（免手抄 cleanup/processes/ports/report_sha256）并合并综合报告正文
        fin_res = checkpoint(project, "finish", "bridge-l2", payload={
            "expected_generation": rev_res["generation"],
            "evidence": {"verifying": {"result": "passed", "review_mode": "automated", "summary": "桥接验收通过"}},
            "service_verify": run_res,
            "report": "# 综合报告（验证）\n\n## 风险与限制\n需先执行 SQL；Password=secret_999",
        })["result"]
        assert fin_res["status"] == "completed"
        assert not (project / ".lxl-skills/evidence").exists()
        assert not (project / ".lxl-skills/state").exists()
        report_path = Path(fin_res["report"]).resolve()
        assert report_path == (project / ".lxl-skills/deliveries/bridge-l2.md").resolve()
        report_text = report_path.read_text(encoding="utf-8")
        assert "## 风险与限制\n需先执行 SQL；Password=***" in report_text and "secret_999" not in report_text
        assert report_text.count("# 综合交付报告") == 1 and "# 综合报告" not in report_text
        assert report_text.index("## 风险与限制") < report_text.index("## 测试结果") < report_text.index("## 交付记录")

        # 4) 验证 expected.order 失败分支被准确捕获，且空 temporary_files=[] 不误报缺 root/task_id
        bad_run = service_verify(["run", "--input", "-"], payload={
            "temporary_files": [],
            "cmd": [sys.executable, "-B", str(srv), str(port)],
            "cwd": str(project),
            "ports": [port],
            "cases": [{'acceptance_id':'order_mismatch', 'name':'order_mismatch', 'mode':'read_only',
                "id": "order_mismatch",
                "method": "GET",
                "url": f"http://127.0.0.1:{port}/api/list",
                "expected": {
                    "status": 200,
                    "order": {"list": "data", "field": "code", "expected": ["A", "B"]},
                },
            }],
        })["result"]
        assert bad_run["passed"] is False and bad_run["ports_released"] is True


def test_service_verify_init_profile():
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        write(project / "Demo.sln", "Microsoft Visual Studio Solution File")
        write(project / "Demo.Host/Demo.Host.csproj",
              '<Project Sdk="Microsoft.NET.Sdk.Web"><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>')
        write(project / "Demo.Host/appsettings.json",
              '\ufeff{\n  "Urls": "http://*:15019;https://*:17019",\n'
              '  "pgsqlConns": [{"connectionString": "Host=10.0.0.1;Password=topsecret;", "schemas": ["mold_schema", //默认\n  ]}]\n}\n')
        write(project / "Demo.Host/Properties/launchSettings.json",
              '{"iisSettings":{"iisExpress":{"applicationUrl":"http://localhost:28846"}}}')
        init_res = service_verify(["init-profile", "--root", str(project)])["result"]
        prof = init_res["profile"]
        assert prof["stack"] == "dotnet"
        assert 'dotnet build Demo.sln --nologo -v q "-clp:Summary;ErrorsOnly"' == prof["commands"]["build"]
        assert prof["commands"]["start"] == "dotnet Demo.Host/bin/Debug/net8.0/Demo.Host.dll"
        assert prof["ports"] == [15019, 17019]
        assert prof["config_sources"] == ["Demo.Host/appsettings.json"]
        assert "topsecret" not in json.dumps(prof, ensure_ascii=False)
        # 生成的草案可直接被 checkpoint.py profile --write 校验并落盘
        saved = checkpoint(project, "profile", payload={"user_confirmed": True, "profile": prof}, extra=["--write"])["result"]
        assert saved["present"] is True and saved["stale"] is False
        # 多项目 .NET dll 存在输出目录时，--profile 自动将 cwd 收敛至 dll 目录，同时辅助/清理命令保持项目根
        import service_verify as sv_mod
        dll_dir = project / "Demo.Host/bin/Debug/net8.0"
        dll_dir.mkdir(parents=True)
        spec_auto = {"root": str(project)}
        sv_mod._apply_profile_defaults(spec_auto)
        assert Path(spec_auto["cwd"]).resolve() == dll_dir.resolve() and spec_auto["cmd"] == ["dotnet", "Demo.Host.dll"]
        assert all(Path(spec_auto[k]).resolve() == project.resolve() for k in ("setup_cwd", "verify_cwd", "cleanup_cwd"))


def test_profile_multiple_hosts():
    from lxl_checkpoint import profile
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        launch = "A/Properties/launchSettings.json"
        for name in ("A", "B"):
            write(root / name / (name + ".csproj"), '<Project Sdk="Microsoft.NET.Sdk.Web"/>')
        write(root / launch, '{"profiles":{"A":{"applicationUrl":"http://localhost:8881"}}}')
        write(root / "B/appsettings.json", '{"Urls":"http://localhost:8882"}')
        cmd = ["init-profile", "--root", str(root)]
        options = service_verify(cmd)["result"]
        assert options["host_candidates"] == ["A/A.csproj", "B/B.csproj"] and "ports" not in options["profile"]
        draft = service_verify(cmd + ["--host", "A/A.csproj"])["result"]["profile"]
        assert draft["ports"] == [8881] and draft["config_sources"] == [launch]
        assert '--urls "http://localhost:8881"' in draft["commands"]["start"], draft
        draft_b = service_verify(cmd + ["--host", "B/B.csproj"])["result"]["profile"]
        assert draft_b["ports"] == [8882] and "--urls" not in draft_b["commands"]["start"], draft_b
        assert "A/A.csproj" in draft["commands"]["build"]
        for raw_host in ("A\\A.csproj", ".\\A\\A.csproj", "./A/A.csproj"):
            win_draft = service_verify(cmd + ["--host", raw_host])["result"]["profile"]
            assert win_draft["startup_project"] == "A/A.csproj" and win_draft["ports"] == [8881]
        write(root / ".lxl-skills/profile.json", json.dumps(draft))
        old = profile.read_profile(root)
        assert old["stale"] and launch in old["unverified_configs"] and not old["changed_configs"]
        profile.write_profile(root, dict(user_confirmed=True, profile=draft))
        write(root / launch, '{"profiles":{"A":{"applicationUrl":"http://localhost:8883"}}}')
        assert profile.read_profile(root)["changed_configs"] == [launch]


def test_service_verify_encoding_and_python_env():
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    server_code = (
        "import json, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "port = int(sys.argv[1])\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def log_message(self, *a): pass\n"
        "    def do_GET(self):\n"
        "        body = json.dumps({'ok': True}).encode()\n"
        "        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(body)\n"
        "HTTPServer(('127.0.0.1', port), H).serve_forever()\n"
    )
    with tempfile.TemporaryDirectory() as temp:
        tmp = Path(temp)
        srv = tmp / "mini_enc.py"
        srv.write_text(server_code, encoding="utf-8")
        spec = {
            "cmd": [sys.executable, "-B", str(srv), str(port)],
            "cwd": str(tmp),
            "ports": [port],
            "data_writes": False,
            "setup_cmd": [
                "python", "-c",
                "import sys; sys.stdout.buffer.write(b'\\xb3\\xc9\\xb9\\xa6\\xff|' + sys.executable.encode('utf-8'))",
            ],
            "cases": [{'acceptance_id':'ok', 'name':'ok', 'mode':'read_only', "id": "ok", "method": "GET", "url": f"http://127.0.0.1:{port}/", "expected": {"status": 200, "json_equals": {"ok": True}}}],
        }
        # 在模拟 Windows 默认 GBK 控制台编码下运行，确认不再因 \\ufffd 报 UnicodeEncodeError。
        gbk_env = {**os.environ, "PYTHONIOENCODING": "gbk"}
        gbk_env.pop("PYTHONUTF8", None)
        proc = subprocess.run(
            [sys.executable, "-B", str(SERVICE_SCRIPT), "run", "--input", "-"],
            input=json.dumps(spec).encode("utf-8"),
            env=gbk_env,
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert b"UnicodeDecodeError" not in proc.stderr and b"UnicodeEncodeError" not in proc.stdout
        out = json.loads(proc.stdout.decode("utf-8"))["result"]
        assert out["passed"] is True
        assert Path(out["setup"]["stdout"].split("|", 1)[1]).resolve() == Path(sys.executable).resolve()

        # 在 PYTHONUTF8=1 下确认 taskkill 中文 GBK 输出不再触发 _readerthread UnicodeDecodeError。
        utf8_env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        proc2 = subprocess.run(
            [sys.executable, "-B", str(SERVICE_SCRIPT), "run", "--input", "-"],
            input=json.dumps(spec).encode("utf-8"),
            env=utf8_env,
            capture_output=True,
            check=False,
        )
        assert proc2.returncode == 0, proc2.stdout + proc2.stderr
        assert b"UnicodeDecodeError" not in proc2.stderr
        assert json.loads(proc2.stdout.decode("utf-8"))["result"]["passed"] is True


def test_service_verify_redact_strict_exit_and_unified_schema():
    """验证命令输出/响应预览脱敏、普通 key 不误伤、--strict-exit 与统一用例 Schema 别名。"""
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        srv = project / "srv.py"
        srv.write_text(
            "import json, sys\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "port = int(sys.argv[1])\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def log_message(self, *a): pass\n"
            "    def do_GET(self):\n"
            "        if self.path == '/health':\n"
            "            body = json.dumps({'ok': True, 'sortKey': 'asc', 'primaryKey': 7, 'jwtKey': 'jwt_secret_abc'})\n"
            "            self.send_response(200)\n"
            "            self.send_header('Content-Type', 'application/json')\n"
            "            self.end_headers()\n"
            "            self.wfile.write(body.encode('utf-8'))\n"
            "        elif self.path == '/list':\n"
            "            body = json.dumps({'ok': True, 'items': [{'id': '1', 'status': 'ok'}, {'id': '2', 'status': 'ok'}]})\n"
            "            self.send_response(200)\n"
            "            self.send_header('Content-Type', 'application/json')\n"
            "            self.end_headers()\n"
            "            self.wfile.write(body.encode('utf-8'))\n"
            "        else:\n"
            "            print('DB_ERR Password=db_leak_999; Bearer tok_log_888888', file=sys.stderr, flush=True)\n"
            "            self.send_response(500)\n"
            "            self.end_headers()\n"
            "            self.wfile.write(b'{\"token\":\"resp_tok_777\"}')\n"
            "HTTPServer(('127.0.0.1', port), H).serve_forever()\n",
            encoding="utf-8",
        )
        # 1) 统一 schema 别名 + 正常 key 不被脱敏 + jwtKey 被脱敏 + setup_cmd 脱敏
        ok_spec = {
            "cmd": [sys.executable, "-B", str(srv), str(port)],
            "cwd": str(project),
            "ports": [port],
            "redact": ["manual_secret_xyz"],
            "ready": {"tcp_port": port, "http_url": f"http://127.0.0.1:{port}/health", "http_timeout": 10},
            "data_writes": False,
            "setup_cmd": [sys.executable, "-c", "print('Host=127.0.0.1;Password=aux_pwd_123;val=manual_secret_xyz')"],
            "cases": [
                {'acceptance_id':'unified_health', 'name':'unified_health', 'mode':'read_only',
                    "id": "unified_health",
                    "method": "GET",
                    "path": "/health",
                    "include_body": True,
                    "expected": {"status": 200, "json_equals": {"ok": True, "jwtKey": "jwt_secret_abc"}},
                    "select": ["sortKey", "primaryKey", "jwtKey"],
                },
                {'acceptance_id':'unified_list', 'name':'unified_list', 'mode':'read_only',
                    "id": "unified_list",
                    "method": "GET",
                    "path": "/list",
                    "expected": {
                        "status": 200,
                        "lists": {"items": {"count": 2, "all": {"status": "ok"}, "unique": "id"}},
                    },
                },
            ],
        }
        ok_res = service_verify(["run", "--input", "-", "--strict-exit"], payload=ok_spec)["result"]
        assert ok_res["passed"] is True, ok_res
        assert "aux_pwd_123" not in ok_res["setup"]["stdout"]
        assert "manual_secret_xyz" not in ok_res["setup"]["stdout"]
        h_case = ok_res["cases"][0]
        assert h_case["selected"]["sortKey"] == "asc"
        assert h_case["selected"]["primaryKey"] == 7
        assert h_case["selected"]["jwtKey"] == "***"
        assert "jwt_secret_abc" not in h_case["body_preview"]

        # 2) --strict-exit 在失败时返回 exit_code=1，同时保留 ok:true 与脱敏日志
        fail_spec = {
            "cmd": [sys.executable, "-B", str(srv), str(port)],
            "cwd": str(project),
            "ports": [port],
            "ready": {"tcp_port": port, "http_url": f"http://127.0.0.1:{port}/health", "http_timeout": 10},
            "cases": [{'acceptance_id':'fail_500', 'name':'fail_500', 'mode':'read_only', "id": "fail_500", "method": "GET", "path": "/fail", "expected": {"status": 200, "text_contains": ["ok"]}}],
        }
        proc = subprocess.run(
            [sys.executable, "-B", str(SERVICE_SCRIPT), "run", "--input", "-", "--strict-exit"],
            input=json.dumps(fail_spec).encode("utf-8"),
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 1, proc.returncode
        parsed = json.loads(proc.stdout.decode("utf-8"))
        assert parsed["ok"] is True and parsed["result"]["passed"] is False
        assert parsed["result"]["ports_released"] is True
        assert "resp_tok_777" not in parsed["result"]["cases"][0]["body_preview"]
        assert "db_leak_999" not in parsed["result"].get("service_err_tail", "")
        assert "tok_log_888888" not in parsed["result"].get("service_err_tail", "")


def test_http_suite_config_noproxy_extracted_cleanup_and_incremental_cleanup():
    """验证多技术栈 config_source、loopback 默认 noproxy、run_if_extracted 与增量清理记录保留。"""
    import http_suite as http
    assert http.is_allowed_config_source("application.yml")
    assert http.is_allowed_config_source("backend/config.yaml")
    assert http.is_allowed_config_source(".env.local")
    assert http.is_allowed_config_source("settings.py")
    assert not http.is_allowed_config_source("src/app.py")

    cmd_auto = http.curl_command(
        "curl", {"base_url": "http://127.0.0.1:8080"},
        {"id": "c1", "method": "GET", "path": "/ok"}, None,
    )
    assert "--noproxy" in cmd_auto
    cmd_opt_out = http.curl_command(
        "curl", {"base_url": "http://127.0.0.1:8080", "noproxy": False},
        {"id": "c1", "method": "GET", "path": "/ok"}, None,
    )
    assert "--noproxy" not in cmd_opt_out

    deleted = []
    remaining = set()
    entered, release = threading.Event(), threading.Event()
    allow_delete = True
    pretend_deleted = False
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, payload):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            # 模拟创建已落库并返回 ID，但次要业务字段与预期不符
            remaining.add("ext-77")
            self._send(201, {"ok": True, "status": "wrong", "data": {"id": "ext-77"}})

        def do_GET(self):
            if self.path == "/slow":
                entered.set()
                release.wait(10)
            if self.path == "/huge":
                raw = b'{"ok":' + b'1' * 5000 + b'}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self._send(200, {"ok": True, "code": 0, "remaining": len(remaining)})

        def do_DELETE(self):
            item_id = self.path.split("/")[-1]
            if not allow_delete:
                return self._send(500, {"ok": False})
            if not pretend_deleted:
                remaining.discard(item_id)
            deleted.append(item_id)
            self._send(200, {"ok": True, "deleted": item_id})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve()
            write(project / "application.yml", "server:\n  port: 8080\n")
            suite = {
                "suite": {
                    "task_id": "inc-clean",
                    "requirement_revision": 1,
                    "base_url": base_url,
                    "config_source": "application.yml",
                    "report": ".lxl-skills/deliveries/inc-clean.md",
                    "cases": [
                        {
                            "id": "create_partial", "acceptance_id": "AC-1", "name": "部分断言失败创建",
                            "method": "POST", "path": "/items", "mode": "write_isolated",
                            "extract": {"id": "data.id"},
                            "expected": {"status": 201, "json_equals": {"status": "expected"}},
                        },
                        {
                            "id": "ping", "acceptance_id": "AC-2", "name": "探活",
                            "method": "GET", "path": "/ping", "mode": "read_only",
                            "expected": {"status": 200, "json_equals": {"ok": True}},
                        },
                    ],
                    "cleanup": [
                        {
                            "id": "clean_ext", "acceptance_id": "CL-1", "name": "按提取ID清理",
                            "method": "DELETE", "path": "/items/{{create_partial.id}}", "mode": "write_isolated",
                            "run_if_extracted": ["create_partial.id"],
                            "cleanup_contract": {"verify_path":"/items?name={id}", "count_path":"remaining"},
                            "expected": {"status": 200, "json_equals": {"ok": True}},
                        }
                    ],
                }
            }
            for cleanup in ([], [dict(suite["suite"]["cleanup"][0], path="/items/fixed-id")]):
                try:
                    http.execute(project, {"suite": dict(suite["suite"], cleanup=cleanup)})
                except http.SuiteError as exc:
                    assert exc.code == "CLEANUP_REQUIRED" and not remaining, exc
                else:
                    raise AssertionError("缺少归属或回查时不能执行写入")
            r1 = http.execute(project, suite, details=True)
            assert r1["result"] == "failed"
            assert r1["cleanup"] == {"passed": 1, "failed": 0, "skipped": 0}
            assert deleted == ["ext-77"]

            # 增量只重验 ping（无本轮 cleanup），历史 ## 清理结果 必须完整保留
            inc_suite = {
                "suite": {
                    "task_id": "inc-clean",
                    "requirement_revision": 1,
                    "base_url": base_url,
                    "config_source": "application.yml",
                    "report": ".lxl-skills/deliveries/inc-clean.md",
                    "incremental": True,
                    "report_sha256": r1["report_sha256"],
                    "cases": [suite["suite"]["cases"][1]],
                }
            }
            http.execute(project, inc_suite, details=True)
            text = (project / ".lxl-skills/deliveries/inc-clean.md").read_text(encoding="utf-8")
            assert "## 清理结果" in text and "clean_ext" in text and "ext-77" in text

            # 上一轮真实写入成功而删除失败；重验探活和全量重跑都不能替它销账。
            from concurrent.futures import ThreadPoolExecutor
            base = suite["suite"]
            ping = base["cases"][1]
            with ThreadPoolExecutor(1) as pool:
                slow = dict(base, task_id="slow", report=".lxl-skills/deliveries/slow.md",
                            cases=[dict(ping, path="/slow")], cleanup=[])
                future = pool.submit(http.execute, project, {"suite": slow})
                try:
                    assert entered.wait(5)
                    try:
                        http.execute(project, {"suite": slow})
                    except http.SuiteError as exc:
                        assert exc.code in ("LOCK_EXISTS", "LOCK_CREATE_FAILED")
                    else:
                        raise AssertionError("并发写入未阻断")
                    assert not remaining
                finally:
                    release.set()
                assert future.result()["result"] == "passed"
            # 强制响应解析失败，已创建的数据仍须清掉，不能沿用旧成功报告。
            create = dict(base["cases"][0], expected={"status": 201, "json_equals": {"ok": True}})
            huge = dict(ping, path="/huge", mode="dependent", depends_on=[create["id"]])
            failed = http.execute(project, {"suite": dict(base, task_id="huge", report=".lxl-skills/deliveries/huge.md", cases=[create, huge])})
            assert failed["result"] == "failed" and not remaining and deleted == ["ext-77", "ext-77"]
            assert failed["cleanup"]["passed"] == 1 and failed["failed"] == 1
            allow_delete = False
            suite["suite"]["cases"][0]["expected"]["json_equals"] = {"ok": True}
            base.update(task_id="retry-clean", report=".lxl-skills/deliveries/retry-clean.md")
            base["cleanup"][0]["cleanup_contract"] = {"verify_path": "/items?name={id}", "count_path": "remaining"}
            inc_suite["suite"].update(task_id=base["task_id"], report=base["report"])
            first = http.execute(project, suite)
            assert first["result"] == "failed" and first["passed"] == 2 and remaining == {"ext-77"}
            pending, = first["cleanup_pending"]
            inc = inc_suite["suite"]
            inc["report_sha256"] = first["report_sha256"]
            for incremental in (True, False):
                inc["incremental"] = incremental
                if not incremental:
                    try:
                        http.execute(project, inc_suite)
                    except http.SuiteError as exc:
                        assert exc.code == "COVERAGE_MISSING"
                    else:
                        raise AssertionError("全量验收遗漏创建用例")
                    inc["incremental"] = True
                rerun = http.execute(project, inc_suite)
                assert rerun["result"] == "failed" and rerun["cleanup_pending"] == [pending]
                inc["report_sha256"] = rerun["report_sha256"]
            finish = dict(cleanup="passed", processes="none", ports=[], report_sha256=rerun["report_sha256"])
            assert checkpoint(project, "finish-test", "retry-clean", finish, expect_ok=False)["error"]["code"] == "INVALID_REPORT"
            verify = dict(inc["cases"][0], id="verify_ext", path="/items?name=ext-77", resolves_cleanup=pending,
                          residual_check={"owner": "ext-77", "count_path": "remaining"},
                          expected={"status": 200, "json_equals": {"remaining": 0}})
            for invalid in (dict(verify, residual_check={"owner": "ext-77", "count_path": "pageIndex"},
                                 expected={"status": 200, "json_equals": {"pageIndex": 0}}),
                            dict(verify, expected={"status": 200, "json_equals": {"code": 0}},
                                 residual_check={"owner": "ext-77", "count_path": "code"}),
                            dict(verify, path="/items?name=ext-78",
                                 residual_check={"owner": "ext-78", "count_path": "remaining"})):
                try:
                    http.execute(project, {"suite": dict(inc, cleanup=[invalid])})
                except http.SuiteError as exc:
                    assert exc.code == "INVALID_CASE" and remaining == {"ext-77"}
                else:
                    raise AssertionError("错误归属或业务码被当成零残留")
            inc["cleanup"] = [verify]
            dirty = http.execute(project, inc_suite)
            assert dirty["cleanup"]["failed"] == 1 and dirty["cleanup_pending"] == [pending]
            allow_delete = True
            cleanup = dict(suite["suite"]["cleanup"][0], path="/items/ext-77", run_if_extracted=[])
            cleanup.pop("cleanup_contract")
            cleanup["retry_cleanup"] = pending
            try:
                http.execute(project, {"suite": dict(inc, report_sha256=dirty["report_sha256"],
                                                     cleanup=[dict(cleanup, path="/items/ext-78")])})
            except http.SuiteError as exc:
                assert exc.code == "INVALID_CASE" and remaining == {"ext-77"}
            else:
                raise AssertionError("重试删除不能更换原对象")
            inc.update(cleanup=[cleanup], report_sha256=dirty["report_sha256"])
            removed = http.execute(project, inc_suite)
            assert not remaining and removed["cleanup"]["passed"] == 1 and removed["result"] == "failed"
            inc.update(cleanup=[verify], report_sha256=removed["report_sha256"])
            clean = http.execute(project, inc_suite, export_suite=".lxl-skills/suites/verified.json")
            exported = json.loads((project / clean["exported_suite"]).read_text(encoding="utf-8"))
            assert "resolves_cleanup" not in exported["cleanup"][0]
            assert exported["cleanup"][0]["expected"]["json_equals"] == {"remaining": 0}
            assert clean["result"] == "passed" and not clean.get("cleanup_pending")
            finish["report_sha256"] = clean["report_sha256"]
            assert checkpoint(project, "finish-test", "retry-clean", finish)["result"]["status"] == "completed"
            pretend_deleted = True
            fake = dict(base, task_id="residual", report=".lxl-skills/deliveries/residual.md")
            dirty = http.execute(project, {"suite": fake})
            assert dirty["cleanup_pending"] and dirty["cleanup"]["failed"] == 1 and remaining == {"ext-77"}
            remaining.clear()
    finally:
        server.shutdown()
        server.server_close()


def test_evolve_draft_notice_and_merge():
    """验证静默存草案、敏感拦截、阈值顺带提醒、自动合并绿灯、冲突检测与禁改技能自身。"""
    from datetime import datetime, timedelta, timezone
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        write(project / "src/a.cs", "ok\n")

        # 1) 拒绝明文敏感信息落盘
        bad_sec = checkpoint(
            project, "evolve",
            payload={"action": "record", "kind": "knowledge", "id": "sec-bad",
                     "title": "含密钥", "body": "Password=super_secret_pwd"},
            expect_ok=False,
        )
        assert bad_sec["error"]["code"] == "SECRET_DETECTED"

        # 2) 记录 1 条纯新增 suite 草案 + 1 条 knowledge 草案（未达阈值 3）
        r_s1 = checkpoint(
            project, "evolve",
            payload={
                "action": "record", "kind": "suite", "id": "ord-add", "module": "orders",
                "title": "orders 新增查询用例", "task_id": "t1", "config_source": "appsettings.json",
                "cases": [{"id": "c_new", "acceptance_id": "AC-1", "name": "查询",
                           "mode": "read_only", "method": "GET", "path": "/orders",
                           "expected": {"status": 200, "json_equals": {"ok": True}}}],
            },
        )["result"]
        assert r_s1["kind"] == "suite"
        checkpoint(
            project, "evolve",
            payload={"action": "record", "kind": "knowledge", "id": "k1",
                     "title": "枚举落库口径", "scope": "orders", "task_id": "t2",
                     "evidence": "fix-1", "body": "SqlSugar 枚举写入须核对底层数值。"},
        )
        ov2 = checkpoint(project, "status")["result"]
        assert ov2["pending_evolution"]["count"] == 2
        assert ov2["pending_evolution"]["threshold_reached"] is False

        # 3) 第 3 条（improvement）触发阈值提醒，并验证 finish 也带 evolution_notice
        checkpoint(
            project, "evolve",
            payload={"action": "record", "kind": "improvement", "id": "imp1",
                     "title": "建议调整技能默认超时", "task_id": "t3", "body": "改为 20s"},
        )
        ov3 = checkpoint(project, "status")["result"]
        assert ov3["pending_evolution"]["count"] == 3
        assert ov3["pending_evolution"]["threshold_reached"] is True
        assert "hint" in ov3["pending_evolution"]

        started = checkpoint(
            project, "start",
            payload={"state": {"task_id": "ev-fin", "route": "L1",
                               "authorization_scope": {"files": ["src/a.cs"]},
                               "authorization_text": "test"}},
        )["result"]
        write(project / "src/a.cs", "ok2\n")
        finished = checkpoint(
            project, "finish", "ev-fin",
            payload={"expected_generation": started["generation"], "test_code_changed": False,
                     "evidence": {"implementing": "ok",
                                  "reviewing": {"result": "passed", "quality": "passed", "basis": ["src/a.cs"], "summary": "ok"},
                                  "verifying": "ok"},
                     "cleanup": "passed", "processes": "none", "ports": []},
        )["result"]
        assert finished["evolution_notice"]["threshold_reached"] is True

        # 4) 增加 1 条 >30 天过期草案，auto-merge-low 只合并纯新增 suite 并归档过期项
        old_ts = (datetime.now(timezone.utc) - timedelta(days=35)).isoformat(timespec="seconds")
        checkpoint(
            project, "evolve",
            payload={"action": "record", "kind": "knowledge", "id": "k-old",
                     "title": "过期经验", "created_at": old_ts, "body": "old"},
        )
        auto = checkpoint(project, "evolve", payload={"action": "auto-merge-low"})["result"]
        actions = {row["id"]: row["action"] for row in auto["processed"]}
        assert actions == {"ord-add": "merged_suite", "k-old": "archived_expired"}, actions
        merged_suite = json.loads((project / ".lxl-skills/suites/orders.json").read_text(encoding="utf-8"))
        assert [c["id"] for c in merged_suite["cases"]] == ["c_new"]

        # 5) 拒绝自动合并 skill_high (improvement)，且 review_medium 未确认也被拒
        denied_self = checkpoint(
            project, "evolve",
            payload={"action": "apply", "merge_ids": ["imp1"], "user_confirmed": True},
            expect_ok=False,
        )
        assert denied_self["error"]["code"] == "SKILL_SELF_EDIT_FORBIDDEN"
        denied_unconf = checkpoint(
            project, "evolve",
            payload={"action": "apply", "merge_ids": ["k1"]},
            expect_ok=False,
        )
        assert denied_unconf["error"]["code"] == "USER_CONFIRMATION_REQUIRED"

        # 6) 经确认后合入 knowledge 并丢弃/归档 imp1；同时验证套件 ID 冲突检测
        applied = checkpoint(
            project, "evolve",
            payload={"action": "apply", "merge_ids": ["k1"], "discard_ids": ["imp1"], "user_confirmed": True},
        )["result"]
        assert {r["id"]: r["action"] for r in applied["processed"]} == {"k1": "merged_knowledge", "imp1": "archived"}
        assert "枚举落库口径" in (project / ".lxl-skills/knowledge.md").read_text(encoding="utf-8")

        checkpoint(
            project, "evolve",
            payload={"action": "record", "kind": "suite", "id": "ord-dup", "module": "orders",
                     "cases": [{"id": "c_new", "acceptance_id": "AC-1", "name": "重复",
                                "mode": "read_only", "method": "GET", "path": "/orders",
                                "expected": {"status": 200, "json_equals": {"ok": True}}}]},
        )
        dup_status = checkpoint(project, "evolve", payload={"action": "status"})["result"]
        assert dup_status["items"][0]["conflict"] == "case_id_exists:c_new"
        assert dup_status["items"][0]["risk"] == "review_medium"
        # 未授权覆盖必须被拒
        denied_cov = checkpoint(
            project, "evolve",
            payload={"action": "apply", "merge_ids": ["ord-dup"], "user_confirmed": True},
            expect_ok=False,
        )
        assert denied_cov["error"]["code"] == "SUITE_CONFLICT"


def test_l1_handoff_review_scope():
    import hashlib
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        write(root / "user.txt", "用户原有改动")
        write(root / "a.cs", "已编辑")
        write(root / "new.cs", "新增")
        sha = lambda s: hashlib.sha256(s.encode()).hexdigest()
        files = {"a.cs": dict(before=sha("原版"), after=sha("已编辑")),
                 "new.cs": dict(before=None, after=sha("新增")),
                 "old.cs": dict(before=sha("已删除"), after=None)}
        state = dict(task_id="promote", route="L2", verification_goal="artifact", review_risk="normal", authorization_text="确认升级",
                     authorization_scope=dict(files=["a.cs"]))
        payload = dict(state=state, evidence=dict(requirement_reviewing="核对移交范围"), l1_handoff=dict(head=None, files=files))
        denied = checkpoint(root, "start", payload=payload, expect_ok=False)
        assert denied["error"]["code"] == "AUTHORIZATION_SCOPE_VIOLATION", denied
        state["authorization_scope"]["files"] = list(files) + ["b.cs"]
        write(root / "a.cs", "外部改动")
        stale = checkpoint(root, "start", payload=payload, expect_ok=False)
        assert stale["error"]["code"] == "STALE_HANDOFF", stale
        write(root / "a.cs", "已编辑")
        start = checkpoint(root, "start", payload=payload)["result"]
        assert start["changed_files"] == sorted(files) == start["l1_files"]
        write(root / "b.cs", "后续修改")
        row = dict(result="passed", quality="passed", review_mode="self", basis=["b.cs"], summary="审查")
        review = dict(expected_generation=start["generation"], test_code_changed=False,
                      evidence=dict(implementing=file_implementation("实现"), reviewing=row))
        missing = checkpoint(root, "review", "promote", review, expect_ok=False)
        assert missing["error"]["code"] == "INCOMPLETE_REVIEW_SCOPE", missing
        row["basis"].extend(files)
        reviewed = checkpoint(root, "review", "promote", review)["result"]
        assert reviewed["changed_files"] == sorted(row["basis"])
        assert (root / "user.txt").read_text(encoding="utf8") == "用户原有改动"


def test_cancel_cleanup_tracking():
    from lxl_checkpoint import evidence
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        init_task(root, "cancel-me", ["a.cs"])
        write(root / "a.cs", "保留")
        cancelled = transition(root, "cancel-me", 0, "cancelled", "cancelled")["result"]
        assert cancelled["cancel_cleanup"]["status"] == "pending"
        assert checkpoint(root, "status")["result"]["tasks"][0]["cancel_cleanup"] == "pending"
        payload = dict(expected_generation=1, summary="已回查", cleanup="passed", processes="none", ports=[])
        def settle(ok=False):
            return checkpoint(root, "settle-cancel", "cancel-me", payload, expect_ok=ok)
        assert settle()["error"]["code"] == "CLEANUP_PENDING"
        payload["data_cleanup"] = "verified_zero"
        evidence.write(root, dict(schema=1, task="cancel-me", pending=["initial:delete"]))
        assert settle()["error"]["code"] == "CLEANUP_PENDING"
        payload["resolutions"] = {"initial:delete": "按测试编号回查为 0"}
        payload["expected_generation"] = 0
        assert settle()["error"]["code"] == "STALE_GENERATION"
        payload["expected_generation"] = 1
        final = settle(True)["result"]
        assert final["status"] == "cancelled" and final["cancel_cleanup"]["status"] == "passed"
        assert settle()["error"]["code"] == "INVALID_TRANSITION"
        overview = checkpoint(root, "status")["result"]
        assert overview["count"] == 0 and overview["settled_cancelled"] == ["cancel-me"]
        assert (root / "a.cs").read_text(encoding="utf8") == "保留"


def test_service_evidence_coverage():
    from lxl_checkpoint import delivery, common
    service = dict(passed=True, failures=[], cases=[], ports_released=True,
                   process=dict(exited=True, ports=[8080], tcp_ready_s=0.02, stop_method="terminate"),
                   ports_final=[dict(port=8080, released=True)])
    def reject(result, code):
        try:
            delivery.reconcile(dict(service_verify=result), "business")
        except common.StateError as exc:
            assert exc.code == code, exc
        else:
            raise AssertionError("错误接受验收结果")
    reject(service, "COVERAGE_MISSING")
    reject(dict(service, ports_final=[]), "CLEANUP_PENDING")
    reject(dict(service, data_writes=True, data_cleanup="pending"), "CLEANUP_PENDING")
    reject(dict(service, data_writes=True, data_cleanup="verified_zero", cleanup=dict(ok=True, exit_code=0, remaining=False)),
           "CLEANUP_PENDING")
    assert delivery.reconcile(dict(service_verify=service), "probe")["cleanup"] == "passed"
    assert delivery.reconcile(dict(service_verify=dict(service, verify_cmd=dict(ok=True, exit_code=0))),
                              "business")["processes"] == "exited"
    totals = dict(passed=3, failed=0, skipped=0, cases=[], result="passed", report_sha256="a" * 64)
    suite = dict(service, http_suite=dict(ok=True, result=totals))
    assert delivery.reconcile(dict(service_verify=suite), "business")["report_sha256"] == "a" * 64
    totals["passed"] = 0
    reject(suite, "VERIFICATION_FAILED")
    reject(dict(service, cases=[dict(passed=False)]), "VERIFICATION_FAILED")
    # 未走 http_suite 时，顶层 cases 渲染进 ## 测试结果且 url/preview/report 均脱敏、非串 preview 不报错
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        (root / ".lxl-skills").mkdir()
        case1 = dict(id="c1", acceptance_id="AC1", method="POST",
                     url="http://u:urlpwd@127.0.0.1:8080/api/list?token=tk999",
                     status=200, elapsed_ms=12.5, passed=True, errors=[], body_preview='{"ok":true,"k":"`v`"}')
        case2 = dict(id="c2", acceptance_id="AC1", method="GET", url="http://127.0.0.1:8080/h",
                     status=200, passed=True, errors=[], body_preview=12345)
        req = dict(processes="exited", ports=[8080], report="# 综合报告\nPassword=topsecret_1",
                   service_verify=dict(service, cases=[case1, case2], data_cleanup="verified_zero"))
        data = dict(task_id="lite-sv", requirement_revision=1, generation=4, delivery_id="d1",
                    evidence_version=1, verification_goal="business", acceptance_ids=["AC1"],
                    authorization_scope=dict(files=["a.cs"]), stage_evidence=[],
                    manifest_meta=dict(current=dict(sha256="b" * 64, entries={})))
        out = Path(delivery.deliver(root, data, req)).read_text(encoding="utf8")
        assert "## 测试结果" in out and "`AC1`" in out and "HTTP 状态码：`200`" in out, out
        assert all(s not in out for s in ("topsecret_1", "urlpwd", "tk999")) and "'v'" in out, out
        # 正文已含 ## 测试结果时不重复追加
        req2 = dict(req, report="# 综合报告\n\n## 测试结果\n已有自述")
        out2 = Path(delivery.deliver(root, dict(data, task_id="lite-sv2"), req2)).read_text(encoding="utf8")
        assert out2.count("## 测试结果") == 1, out2


def test_business_finish_requires_results():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        state = dict(task_id="business", route="L2", verification_goal="business", acceptance_ids=["AC1"], review_risk="normal",
                     authorization_text="确认", authorization_scope=dict(files=["a.cs"]))
        assert checkpoint(root, "start", payload=dict(state=state), expect_ok=False)["error"]["code"] == "INVALID_EVIDENCE"
        checkpoint(root, "start", payload=dict(state=state, evidence=dict(requirement_reviewing="核对总数")))
        write(root / "a.cs", "新增")
        row = dict(result="passed", quality="passed", review_mode="self", basis=["a.cs"], summary="审查")
        impl = dict(result="passed", summary="修改计数", build=dict(command="fixture", errors=1, exit_code=0))
        request = dict(expected_generation=2, test_code_changed=False, evidence=dict(implementing=impl, reviewing=row))
        assert checkpoint(root, "review", "business", request, False)["error"]["code"] == "INVALID_EVIDENCE"
        impl["build"]["errors"] = 0
        checkpoint(root, "review", "business", request)
        payload = dict(expected_generation=4, cleanup="passed", processes="none", ports=[], report="验收",
                       evidence=dict(verifying=dict(result="passed", review_mode="automated", summary="通过")))
        missing = checkpoint(root, "finish", "business", payload, expect_ok=False)
        assert missing["error"]["code"] == "COVERAGE_MISSING", missing
        payload["business_checks"] = [dict(actual="总数为 3，预期 3", passed=True)]
        assert checkpoint(root, "finish", "business", payload, False)["error"]["code"] == "COVERAGE_MISSING"
        payload["business_checks"][0].update(expected="3", source="本地测试输出", acceptance_id="AC2")
        assert checkpoint(root, "finish", "business", payload, False)["error"]["code"] == "COVERAGE_MISSING"
        payload["business_checks"][0]["acceptance_id"] = "AC1"
        result = checkpoint(root, "finish", "business", payload)["result"]
        assert "总数为 3" in Path(result["report"]).read_text(encoding="utf8")


def test_l2_tracked_and_ignored():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        run_git(root, "init", "-q")
        write(root / ".gitignore", "private/\n")
        write(root / "src/build/rules.py", "original")
        write(root / "private/app.txt", "initial")
        run_git(root, "add", ".gitignore", "src")
        state = dict(task_id="hidden", route="L2", review_risk="normal", authorization_text="配置",
                     authorization_scope=dict(files=["private/app.txt"]))
        payload = dict(state=state, evidence=dict(requirement_reviewing="只修改配置"))
        for fields in ({}, dict(verification_goal="business"), dict(verification_goal="business", acceptance_ids=["A", "A"])):
            error = checkpoint(root, "start", payload=dict(payload, state=dict(state, **fields)), expect_ok=False)
            assert error["error"]["code"] == "INVALID_INPUT"
        state["verification_goal"] = "artifact"
        checkpoint(root, "start", payload=payload)
        write(root / "private/app.txt", "new")
        write(root / "src/build/rules.py", "changed")
        review = dict(result="passed", summary="检查", basis=["private/app.txt"], quality="passed", review_mode="self")
        request = dict(expected_generation=2, test_code_changed=False,
                       evidence=dict(implementing=file_implementation("配置"), reviewing=review))
        error = checkpoint(root, "review", "hidden", request, False)
        assert error["error"]["code"] == "AUTHORIZATION_SCOPE_VIOLATION"
        write(root / "src/build/rules.py", "original")
        assert checkpoint(root, "review", "hidden", request)["result"]["changed_files"] == ["private/app.txt"]


def test_draft_batch_preflight():
    from unittest.mock import patch
    from lxl_checkpoint import common, evolve
    import http_suite as http
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        folder = root / ".lxl-skills/suites"
        case = dict(id="query", name="查询", method="GET", acceptance_id="AC", path="/items",
                    mode="read_only", expected=dict(status=200, json_equals=dict(ok=True)))
        def record(key, row, **opts):
            evolve.op_evolve(root, dict(action="record", kind="suite", module="orders", id=key, cases=[row], **opts))
        for i in range(10):
            record(f"d{i}", dict(case, id=f"q{i}"))
        (folder / "_drafts/bad.json").write_bytes(bytes([255]))
        with patch.object(evolve, "_load_existing_suite_ids", wraps=evolve._load_existing_suite_ids) as reads:
            summary = evolve.pending_summary(root)
            assert reads.call_count == 1 and summary["by_risk"]["auto_low"] == 10, summary
        record("dup", dict(case, id="q1"))
        for req in [dict(action="apply", merge_ids=["d0", "d1", "dup"]), dict(action="auto-merge-low")]:
            try:
                evolve.op_evolve(root, req)
            except common.StateError as exc:
                assert exc.code == "SUITE_CONFLICT", exc
            else:
                raise AssertionError("批内冲突未拦截")
            assert not (folder / "orders.json").exists() and len(list((folder / "_drafts").glob("*.json"))) == 12
        record("external", dict(case, id="add", method="POST", mode="write_isolated"), requires_external_cleanup=True)
        evolve.op_evolve(root, dict(action="apply", merge_ids=["d0", "d1", "external"], user_confirmed=True))
        target = ".lxl-skills/suites/orders.json"
        assert len(http.load_base_suite(root, target, external=True)[0]) == 3
        try:
            http.load_base_suite(root, target)
        except http.SuiteError as exc:
            assert exc.code == "CLEANUP_REQUIRED"
        else:
            raise AssertionError("未绑定清理的外层套件应被拒绝")


def test_draft_cleanup_conflicts():
    from lxl_checkpoint import common, evolve
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        suite = root / ".lxl-skills/suites/orders.json"
        case = dict(id="old", name="查询", method="GET", acceptance_id="AC", path="/items", mode="read_only",
                    expected=dict(status=200, json_equals=dict(ok=True)))
        write(suite, json.dumps(dict(cases=[case], cleanup=[dict(case, id="clean")])))
        before = suite.read_bytes()
        for invalid in (dict(cases=[case, case]), dict(cases=[case], cleanup=[case]), dict(cases=[case], cleanup={})):
            try:
                evolve.op_evolve(root, dict(action="record", kind="suite", module="orders", id="dup", **invalid))
            except common.StateError as exc:
                assert exc.code == "INVALID_DRAFT"
            else:
                raise AssertionError("损坏草案不应落盘")
        for key, cases, cleanup in (("cross", [dict(case, id="clean")], []),
                ("cleanup", [dict(case, id="new")], [dict(case, id="clean")]),
                ("write", [dict(case, id="create", mode="write_isolated", method="POST")], [])):
            draft = evolve.op_evolve(root, dict(action="record", kind="suite", module="orders", id=key,
                                                cases=cases, cleanup=cleanup))
            assert not evolve.op_evolve(root, dict(action="auto-merge-low"))["processed"]
            try:
                evolve.op_evolve(root, dict(action="apply", merge_ids=[key], user_confirmed=True, allow_overwrite=True))
            except common.StateError as exc:
                assert exc.code in ("INVALID_DRAFT", "SUITE_CONFLICT", "INVALID_SUITE", "CLEANUP_REQUIRED"), exc
            else:
                raise AssertionError("无效草案进入正式套件")
            assert suite.read_bytes() == before and (root / draft["path"]).exists()


def test_side_effects_authorization_guard():
    import http_suite as http
    from lxl_checkpoint import common, delivery
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        write(root / "appsettings.json", "{}")
        write(root / "a.txt", "v1")
        base_state = dict(task_id="ro-task", route="L2", verification_goal="artifact", review_risk="normal",
                          authorization_text="只读验证", authorization_scope=dict(files=["a.txt"]))
        for bad_effects in ([], ["unknown"], ["build", "build"], ["readonly_only", "db_write"],
                            ["readonly_only", "service_start"]):
            state = dict(base_state, authorization_scope=dict(files=["a.txt"], side_effects=bad_effects))
            err = checkpoint(root, "start", payload=dict(state=state, evidence=dict(requirement_reviewing="核对范围")),
                             expect_ok=False)
            assert err["error"]["code"] == "INVALID_STATE", (bad_effects, err)

        ro_state = dict(base_state, authorization_scope=dict(files=["a.txt"], side_effects=["readonly_only"]))
        start = checkpoint(root, "start", payload=dict(state=ro_state, evidence=dict(requirement_reviewing="只读检查")))["result"]
        write(root / "a.txt", "v2")
        review = dict(result="passed", quality="passed", review_mode="self", basis=["a.txt"], summary="自检")
        checkpoint(root, "review", "ro-task", dict(expected_generation=start["generation"], test_code_changed=False,
                   evidence=dict(implementing=file_implementation("更新文件"), reviewing=review)))

        # 1) http_suite 前置拦截未授权写入
        write_suite = dict(
            task_id="ro-task", requirement_revision=1, base_url="http://127.0.0.1:9",
            config_source="appsettings.json", report=".lxl-skills/deliveries/ro-task.md",
            cases=[dict(id="create", acceptance_id="AC1", name="写", mode="write_isolated", method="POST",
                        path="/items", extract=dict(id="id"), expected=dict(status=200, json_equals=dict(ok=True)))],
            cleanup=[dict(id="clean", acceptance_id="CL1", name="删", mode="write_isolated", method="DELETE",
                          path="/items/{{create.id}}", run_if_extracted=["create.id"],
                          cleanup_contract=dict(verify_path="/items/{id}", count_path="remaining"),
                          expected=dict(status=200, json_equals=dict(ok=True)))],
        )
        try:
            http.execute(root, {"suite": write_suite})
        except http.SuiteError as exc:
            assert exc.code == "AUTHORIZATION_SCOPE_VIOLATION", exc
        else:
            raise AssertionError("只读任务不应执行写入套件")

        # 2) service_verify 前置拦截未授权启服
        sv_err = service_verify(["run", "--input", "-"], dict(
            task_id="ro-task", root=str(root), cmd=[sys.executable, "-c", "pass"], cwd=str(root), ports=[18080],
            cases=[dict(acceptance_id='ping', name='ping', mode='read_only', method='GET', id="ping", path="/ping", expected=dict(status=200, json_equals=dict(ok=True)))]), False)
        assert sv_err["error"]["code"] == "AUTHORIZATION_SCOPE_VIOLATION", sv_err

        # 3) finish 拦截未授权服务进程，允许纯静态交付
        finish = dict(expected_generation=4, cleanup="passed", processes="exited", ports=[18080], report="只读核对",
                      evidence=dict(verifying=dict(result="passed", review_mode="automated", summary="通过")))
        assert checkpoint(root, "finish", "ro-task", finish, False)["error"]["code"] == "AUTHORIZATION_SCOPE_VIOLATION"
        finish.update(processes="none", ports=[])
        assert checkpoint(root, "finish", "ro-task", finish)["result"]["status"] == "completed"

        # 4) 允许启服但未授权写库时，service_verify 与 delivery.reconcile 均拦截写入
        svc_state = dict(base_state, task_id="svc-only",
                         authorization_scope=dict(files=["a.txt"], side_effects=["build", "service_start"]))
        checkpoint(root, "start", payload=dict(state=svc_state, evidence=dict(requirement_reviewing="仅启服只读")))
        sv_write_err = service_verify(["run", "--input", "-"], dict(
            task_id="svc-only", root=str(root), cmd=[sys.executable, "-c", "pass"], cwd=str(root), ports=[18080],
            data_writes=True, cleanup_cmd=[sys.executable, "-c", "print('{\"remaining\":0}')"],
            cases=[dict(acceptance_id='ping', name='ping', mode='read_only', method='GET', id="ping", path="/ping", expected=dict(status=200, json_equals=dict(ok=True)))]), False)
        assert sv_write_err["error"]["code"] == "AUTHORIZATION_SCOPE_VIOLATION", sv_write_err
        fake_sv = dict(passed=True, failures=[], ports_released=True, data_writes=True, data_cleanup="verified_zero",
                       cleanup=dict(ok=True, exit_code=0, remaining=0),
                       process=dict(exited=True, stop_method="terminated", ports=[8080], tcp_ready_s=0.1),
                       ports_final=[dict(port=8080, released=True)], cases=[])
        try:
            delivery.reconcile(dict(service_verify=fake_sv), "probe", svc_state["authorization_scope"])
        except common.StateError as exc:
            assert exc.code == "AUTHORIZATION_SCOPE_VIOLATION", exc
        else:
            raise AssertionError("未授权写库时 reconcile 不应放行 data_writes")


def test_install_antigravity_sync_and_doctor():
    """验证 install.ps1 对 Antigravity 副本的安装、Doctor 体检、变更检测与 Sync 同步。"""
    if os.name != "nt":
        print("SKIP Windows Antigravity 安装测试：当前宿主不是 Windows")
        return
    installer = SCRIPT.with_name("install.ps1")
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        claude = project / "claude-skills"
        codex = project / "codex-skills"
        agy = project / "antigravity-skills"
        base = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(installer),
                "-ClaudeDir", str(claude), "-CodexDir", str(codex), "-AntigravityDir", str(agy)]
        inst = subprocess.run(base, capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert inst.returncode == 0, inst.stdout + inst.stderr
        assert "antigravity | 安装" in inst.stdout
        assert (agy / "lxl-skills" / ".lxl-skills-install").is_file()
        assert "disable-model-invocation:" not in (agy / "lxl-skills" / "SKILL.md").read_text(encoding="utf-8")
        doc = subprocess.run(base + ["-Doctor"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert doc.returncode == 0 and "antigravity | 副本校验通过" in doc.stdout, doc.stdout + doc.stderr
        # 修改反重力副本中任意包内文件后，Doctor 应识别为待同步，-Sync 应恢复并备份。
        write(agy / "lxl-skills" / "references/intake.md", "drifted")
        stale = subprocess.run(base + ["-Doctor"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert stale.returncode != 0 and "antigravity | 副本待同步或有本地改动" in stale.stdout, stale.stdout
        synced = subprocess.run(base + ["-Sync"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert synced.returncode == 0 and "antigravity | 同步并备份" in synced.stdout, synced.stdout + synced.stderr
        doc2 = subprocess.run(base + ["-Doctor"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert doc2.returncode == 0 and "antigravity | 副本校验通过" in doc2.stdout, doc2.stdout + doc2.stderr


def test_external_cleanup_and_post_rpc_cleanup():
    import socket
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    import http_suite as http

    # 1) 验证 POST JSON Body 清理 + POST verify_body 零残留回查，以及伪造外部清理标记被拦截
    store = set()

    class RpcHandler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path == "/api/items/add":
                code = body["code"]
                store.add(code)
                resp = {"status": 200, "data": {"id": code}}
            elif self.path == "/api/items/del-batch":
                for item in body:
                    store.discard(item)
                resp = {"status": 200, "ok": True}
            elif self.path == "/api/items/page":
                code = body.get("code")
                rows = [{"code": x} for x in sorted(store) if not code or x == code]
                resp = {"page": {"totalCount": len(rows)}, "data": rows}
            else:
                self.send_response(404)
                self.end_headers()
                return
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = HTTPServer(("127.0.0.1", 0), RpcHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve()
            write(project / "Host" / "appsettings.json", "{}")
            base_url = f"http://127.0.0.1:{port}"
            # 1a) 独立调用 http_suite.py 通过 JSON 伪造 _external_cleanup / _nested_service 必须被拦截
            spoof_payload = {
                "suite": {
                    "task_id": "rpc-spoof",
                    "requirement_revision": 1,
                    "base_url": base_url,
                    "config_source": "Host/appsettings.json",
                    "report": ".lxl-skills/deliveries/rpc-spoof.md",
                    "_nested_service": True,
                    "_external_cleanup": True,
                    "cases": [
                        {
                            "id": "add_item",
                            "acceptance_id": "AC-1",
                            "name": "新增",
                            "mode": "write_isolated",
                            "method": "POST",
                            "path": "/api/items/add",
                            "headers": {"Content-Type": "application/json"},
                            "body": {"code": "RPC_SPOOF_1"},
                            "expected": {"status": 200, "json_equals": {"status": 200}},
                        }
                    ],
                }
            }
            spoof_proc = subprocess.run(
                [sys.executable, "-B", str(HTTP_SCRIPT), "--root", str(project), "--input", "-"],
                input=json.dumps(spoof_payload).encode("utf-8"),
                capture_output=True,
                timeout=30,
            )
            spoof_out = json.loads(spoof_proc.stdout.decode("utf-8"))
            assert spoof_proc.returncode == 2 and spoof_out["error"]["code"] == "CLEANUP_REQUIRED", spoof_out
            assert not store

            # 1b) POST JSON Body 清理 + POST verify_body 回查通过
            post_suite = {
                "suite": {
                    "task_id": "rpc-post-clean",
                    "requirement_revision": 1,
                    "base_url": base_url,
                    "config_source": "Host/appsettings.json",
                    "report": ".lxl-skills/deliveries/rpc-post-clean.md",
                    "cases": [
                        {
                            "id": "add_item",
                            "acceptance_id": "AC-1",
                            "name": "新增记录",
                            "mode": "write_isolated",
                            "method": "POST",
                            "path": "/api/items/add",
                            "headers": {"Content-Type": "application/json"},
                            "body": {"code": "RPC_OK_1"},
                            "extract": {"id": "data.id"},
                            "expected": {"status": 200, "json_equals": {"status": 200}},
                        }
                    ],
                    "cleanup": [
                        {
                            "id": "del_item",
                            "acceptance_id": "CL-1",
                            "name": "POST JSON Body 清理",
                            "mode": "write_isolated",
                            "method": "POST",
                            "path": "/api/items/del-batch",
                            "headers": {"Content-Type": "application/json"},
                            "body": ["{{add_item.id}}"],
                            "run_if_extracted": ["add_item.id"],
                            "cleanup_contract": {
                                "verify_method": "POST",
                                "verify_path": "/api/items/page",
                                "verify_body": {"code": "{id}"},
                                "count_path": "page.totalCount",
                            },
                            "expected": {"status": 200, "json_equals": {"ok": True}},
                        }
                    ],
                }
            }
            res = http.execute(project, post_suite, details=True)
            assert res["result"] == "passed" and res["cleanup"] == {"passed": 1, "failed": 0, "skipped": 0}, res
            assert not store
    finally:
        server.shutdown()
        server.server_close()

    # 2) 验证 service_verify.py 外层 cleanup_cmd 托管嵌套 http_suite 写用例（remaining=0 通过，remaining=1 拦截）
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        svc_port = s.getsockname()[1]

    svc_code = (
        "import json, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "port = int(sys.argv[1])\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def log_message(self, *a): pass\n"
        "    def do_POST(self):\n"
        "        n = int(self.headers.get('Content-Length') or 0)\n"
        "        if n: self.rfile.read(n)\n"
        "        body = json.dumps({'status': 200, 'data': {'id': 'EXT_1'}}).encode()\n"
        "        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(body)\n"
        "HTTPServer(('127.0.0.1', port), H).serve_forever()\n"
    )
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        write(project / "Host" / "appsettings.json", "{}")
        spec = {
            "cmd": [sys.executable, "-c", svc_code, str(svc_port)],
            "cwd": str(project),
            "ports": [svc_port],
            "ready": {
                "tcp_port": svc_port,
                "http_url": f"http://127.0.0.1:{svc_port}/api/ready",
                "http_method": "POST",
                "mode": "read_only",
                "http_body": {},
                "http_timeout": 10,
            },
            "http_suite": {
                "root": str(project),
                "payload": {
                    "suite": {
                        "task_id": "ext-clean-1",
                        "requirement_revision": 1,
                        "base_url": f"http://127.0.0.1:{svc_port}",
                        "config_source": "Host/appsettings.json",
                        "report": ".lxl-skills/deliveries/ext-clean-1.md",
                        "cases": [
                            {
                                "id": "add_only",
                                "acceptance_id": "AC-1",
                                "name": "写接口无HTTP删除",
                                "mode": "write_isolated",
                                "method": "POST",
                                "path": "/api/add",
                                "headers": {"Content-Type": "application/json"},
                                "body": {"code": "EXT_1"},
                                "expected": {"status": 200, "json_equals": {"status": 200}},
                            }
                        ],
                    }
                },
            },
            "cleanup_cmd": [sys.executable, "-c", "print('{\"remaining\": 0}')"],
        }
        import hashlib
        export = ".lxl-skills/suites/outer.json"
        spec["http_suite"]["export_suite"] = export
        ok_res = service_verify(["run", "--input", "-"], payload=spec)["result"]
        ok_suite = ok_res["http_suite"]["result"]
        assert ok_suite["exported_suite"] == export and "_deferred_export" not in ok_suite
        assert hashlib.sha256((project / ok_suite["report"]).read_bytes()).hexdigest() == ok_suite["report_sha256"]
        assert json.loads((project / export).read_text(encoding="utf8"))["requires_external_cleanup"]
        # 升版缺旧摘要时不启动、不导入、不写备份。
        marker = project / "unexpected"
        verify = [sys.executable, "-c", "from pathlib import Path; Path('unexpected').touch()"]
        raw = spec["http_suite"]["payload"]["suite"]
        for patch, code in [({"requirement_revision": 2}, "INVALID_REPORT"),
                            ({"cases": [dict(raw["cases"][0], path="/new")]}, "PLAN_CHANGED")]:
            invalid = dict(spec, cmd=verify, data_writes=True, verify_cmd=verify,
                           http_suite=dict(spec["http_suite"], payload={"suite": dict(raw, **patch)}))
            error = service_verify(["run", "--input", "-"], invalid, False)["error"]
            assert error["code"] == code and not marker.exists(), error
            assert error["recovery"]["report_sha256"] == ok_suite["report_sha256"]
            assert error["recovery"]["previous_revision"] == 1
        assert not list((project / ".lxl-skills/deliveries").glob("*.r*.md"))
        assert ok_res["passed"] is True and ok_res["data_writes"] is True and ok_res["data_cleanup"] == "verified_zero", ok_res
        assert ok_res["http_suite"]["ok"] is True and ok_res["http_suite"]["result"]["result"] == "passed", ok_res
        report_text = (project / ".lxl-skills/deliveries/ext-clean-1.md").read_text(encoding="utf-8")
        assert "cleanup_cmd" in report_text

        bad_spec = dict(spec, cleanup_cmd=[sys.executable, "-c", "print('{\"remaining\": 1}')"])
        bad_spec["http_suite"] = {
            "root": str(project),
            "payload": {
                "suite": dict(
                    spec["http_suite"]["payload"]["suite"],
                    task_id="ext-clean-2",
                    report=".lxl-skills/deliveries/ext-clean-2.md",
                )
            },
        }
        bad_spec["http_suite"]["export_suite"] = export
        write(project / export, "previous")
        fail_res = service_verify(["run", "--input", "-"], payload=bad_spec)["result"]
        assert fail_res["passed"] is False and fail_res["data_cleanup"] == "pending", fail_res
        failed = fail_res["http_suite"]["result"]
        report = (project / failed["report"]).read_text(encoding="utf8")
        assert "result: failed" in report and "未确认零残留" in report and "已核验残留为 0" not in report
        assert failed["final_result"] == "failed" and failed["exported_suite"] is None
        assert (project / export).read_text(encoding="utf8") == "previous"
        assert checkpoint(project, "status", "ext-clean-2")["result"]["status"] == "verification_pending"
        dirty = bad_spec["http_suite"]["payload"]["suite"]
        moved = dict(dirty, base_url="http://127.0.0.1:1", requirement_revision=2)
        invalid = dict(bad_spec, http_suite=dict(bad_spec["http_suite"], payload=dict(suite=moved)))
        assert service_verify(["run", "--input", "-"], invalid, False)["error"]["code"] == "CLEANUP_PENDING"
        fixed = dict(bad_spec, cleanup_cmd=spec["cleanup_cmd"])
        assert service_verify(["run", "--input", "-"], fixed)["result"]["passed"]
        assert checkpoint(project, "status")["result"]["status"] == "no_active_task"

        # 业务用例失败时跳过 verify_cmd，不继续执行无意义的辅助验证。
        fail_suite = dict(
            spec["http_suite"]["payload"]["suite"],
            task_id="ext-clean-3",
            report=".lxl-skills/deliveries/ext-clean-3.md",
            cases=[dict(spec["http_suite"]["payload"]["suite"]["cases"][0],
                        expected={"status": 200, "json_equals": {"ok": False}})],
        )
        biz_fail_spec = dict(spec, data_writes=True, verify_cmd=verify,
                             http_suite={"root": str(project), "payload": {"suite": fail_suite}})
        biz_fail = service_verify(["run", "--input", "-"], biz_fail_spec)["result"]
        assert biz_fail["passed"] is False and biz_fail["verify_cmd"] is None and not marker.exists(), biz_fail

        # 纯只读 base_suite + 外层非 JSON cleanup_cmd 不得误判为写操作。
        ro_suite_path = ".lxl-skills/suites/ro-base.json"
        write(project / ro_suite_path, json.dumps({
            "schema_version": 1,
            "cases": [{
                "id": "ro-ping", "acceptance_id": "AC-RO", "name": "只读查询",
                "mode": "read_only", "method": "POST", "path": "/query",
                "headers": {"Content-Type": "application/json"}, "body": {"page": 1},
                "expected": {"status": 200, "json_equals": {"status": 200}},
            }],
        }))
        ro_spec = dict(spec, data_writes=False, cleanup_cmd=[sys.executable, "-c", "print('cleaned temp')"])
        ro_spec["http_suite"] = {
            "root": str(project),
            "base_suite": ro_suite_path,
            "payload": {
                "suite": {
                    "task_id": "ro-base-1",
                    "requirement_revision": 1,
                    "base_url": f"http://127.0.0.1:{svc_port}",
                    "config_source": spec["http_suite"]["payload"]["suite"]["config_source"],
                    "report": ".lxl-skills/deliveries/ro-base-1.md",
                    "cases": [],
                }
            },
        }
        ro_res = service_verify(["run", "--input", "-"], ro_spec)["result"]
        assert ro_res["passed"] is True and ro_res["data_writes"] is False and ro_res["data_cleanup"] == "none", ro_res


def test_temporary_file_ownership():
    from lxl_checkpoint import evidence, common, delivery
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        folder = root / ".lxl-skills/evidence/demo"
        write(folder / "run.py", "original")
        write(folder / "other.py", "unknown")
        write(folder.parent / "other/run.py", "other")
        names = evidence.temporary_files(root, "demo", ["run.py"])
        def clean(task, files):
            request = dict(service_verify=dict(temporary_evidence=dict(task=task, files=files)))
            delivery.cleanup_evidence(root, "demo", None, request)
        write(folder / "run.py", "changed")
        for task, files in [("other", names), ("demo", {"../other/run.py": ""}), ("demo", names)]:
            try:
                clean(task, files)
            except common.StateError:
                continue
            raise AssertionError("归属或内容不符时必须拒绝清理")
        assert (folder / "run.py").read_text() == "changed"
        write(folder / "run.py", "original")
        clean("demo", names)
        assert not (folder / "run.py").exists() and (folder / "other.py").exists()
        assert (folder.parent / "other/run.py").exists()


def test_post_residual_recheck():
    import http_suite as http
    from lxl_checkpoint import evidence
    item = dict(id="check", name="回查", acceptance_id="CL-1", method="POST", path="/page",
                mode="read_only", headers={"Content-Type": "application/json"},
                body={"code": "EXT_1"}, resolves_cleanup="r1:del",
                residual_check=dict(owner="EXT_1", count_path="page.totalCount"),
                expected=dict(status=200, json_equals={"page.totalCount": 0}))
    suite = dict(cases=[dict(id="query", name="查询", acceptance_id="AC-1", mode="read_only",
                             method="GET", path="/ping", expected=dict(status=200, text_contains=["ok"]))],
                 cleanup=[item], report_sha256="abc", _prior_sha="abc", _pending=["r1:del"],
                 _contracts={"r1:del": evidence.digest(["POST", "/page", item["body"], "count_path", "page.totalCount"])})
    http.validate_plan(suite)
    http.validate_rechecks(suite)
    for patch in [dict(path="/other"), dict(mode="write_isolated"), dict(body={"code": "EXT_2"}),
                  dict(expected=dict(status=200, json_equals={"page.totalCount": 1}))]:
        changed = dict(suite, cleanup=[dict(item, **patch)])
        try:
            http.validate_plan(changed)
            http.validate_rechecks(changed)
        except http.SuiteError:
            continue
        raise AssertionError(patch)


def test_profile_auto_inject_and_auto_finish():
    import socket
    from lxl_checkpoint import evidence, profile
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp).resolve()
        write(project / "appsettings.json", '{"Urls":"http://127.0.0.1:0"}')
        write(project / "app.py", "print('v1')\n")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        srv = project / "srv.py"
        write(srv, (
            "import json, sys\nfrom http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def log_message(self, *a): pass\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.send_header('Content-Type','application/json'); self.end_headers()\n"
            "        self.wfile.write(json.dumps({'ok': True, 'items': [1, 2]}).encode())\n"
            "HTTPServer(('127.0.0.1', int(sys.argv[1])), H).serve_forever()\n"
        ))
        # 1) 启动 L2-normal 任务并推进至 verifying
        start = checkpoint(project, "start", payload={
            "state": {
                "task_id": "auto-fin-1", "route": "L2", "review_risk": "normal",
                "verification_goal": "business", "acceptance_ids": ["AC-01"],
                "authorization_scope": {"files": ["app.py"], "summary": "自动衔接测试"},
                "authorization_text": "确认按方案执行",
            },
            "evidence": {"requirement_reviewing": {"result": "passed", "summary": "需求核对通过"}},
        })["result"]
        write(project / "app.py", "print('v2')\n")
        rev = checkpoint(project, "review", "auto-fin-1", payload={
            "expected_generation": start["generation"],
            "test_code_changed": False,
            "evidence": {
                "implementing": {"result": "passed", "summary": "完成修改", "build": {"not_applicable": "脚本"}},
                "reviewing": {"result": "passed", "review_mode": "self", "quality": "passed",
                              "summary": "自检通过", "basis": ["app.py"]},
            },
        })["result"]
        # 2) 画像不存在时 --profile 应拦截
        miss = service_verify(["run", "--profile", "--input", "-"], payload={
            "root": str(project), "task_id": "auto-fin-1", "cases": [],
        }, expect_ok=False)
        assert miss["error"]["code"] == "PROFILE_NOT_FOUND", miss
        # 3) 保存画像并改配置制造过期，--profile 应拦截
        profile.write_profile(project, {
            "user_confirmed": True,
            "profile": {
                "schema_version": 1, "stack": "python",
                "commands": {"start": f'"{sys.executable}" -B "{srv}" {port}'},
                "config_sources": ["appsettings.json"],
                "ports": [port], "ready_url": f"http://127.0.0.1:{port}/health",
            },
        })
        write(project / "appsettings.json", '{"Urls":"http://127.0.0.1:1"}')
        stale = service_verify(["run", "--profile", "--input", "-"], payload={
            "root": str(project), "task_id": "auto-fin-1", "cases": [],
        }, expect_ok=False)
        assert stale["error"]["code"] == "PROFILE_STALE", stale
        # 4) 恢复配置文件并重新确认画像后，极简入参（免写 cmd/ports/ready/base_url/config_source）直接验收
        write(project / "appsettings.json", '{"Urls":"http://127.0.0.1:0"}')
        profile.write_profile(project, {
            "user_confirmed": True,
            "profile": {
                "schema_version": 1, "stack": "python",
                "commands": {"start": f'"{sys.executable}" -B "{srv}" {port}'},
                "config_sources": ["appsettings.json"],
                "ports": [port], "ready_url": f"http://127.0.0.1:{port}/health",
            },
        })
        run_res = service_verify(["run", "--profile", "--input", "-"], payload={
            "root": str(project),
            "http_suite": {
                "payload": {
                    "suite": {
                        "task_id": "auto-fin-1",
                        "requirement_revision": 1,
                        "report": ".lxl-skills/deliveries/auto-fin-1.md",
                        "cases": [{
                            "id": "c1", "acceptance_id": "AC-01", "name": "健康与数据",
                            "mode": "read_only", "method": "GET", "path": "/items",
                            "expected": {"status": 200, "json_equals": {"ok": True}},
                        }],
                    }
                }
            },
        })["result"]
        assert run_res["passed"] is True and run_res["profile_applied"]["ports"] == [port], run_res
        assert evidence.service_location(project, "auto-fin-1").is_file()
        # 5) finish 无需手抄 service_verify / report_sha256 / cleanup / processes / ports
        fin = checkpoint(project, "finish", "auto-fin-1", payload={
            "expected_generation": rev["generation"],
            "evidence": {"verifying": {"result": "passed", "review_mode": "automated", "summary": "自动衔接通过"}},
        })["result"]
        assert fin["status"] == "completed" and fin["report"].endswith("auto-fin-1.md"), fin
        assert not evidence.service_location(project, "auto-fin-1").exists()
        # 5b) L2-normal 轻路径端到端：仅顶层 cases（免 http_suite）+ root/task_id 自动缓存 → finish 免手抄生成 ## 测试结果
        start2 = checkpoint(project, "start", payload={
            "state": {
                "task_id": "auto-fin-lite", "route": "L2", "review_risk": "normal",
                "verification_goal": "business", "acceptance_ids": ["AC-LITE"],
                "authorization_scope": {"files": ["app.py"]},
                "authorization_text": "轻路径验证",
            },
            "evidence": {"requirement_reviewing": "复核通过"},
        })["result"]
        write(project / "app.py", "print('v3')\n")
        rev2 = checkpoint(project, "review", "auto-fin-lite", payload={
            "expected_generation": start2["generation"], "test_code_changed": False,
            "evidence": {
                "implementing": {"result": "passed", "summary": "修改", "build": {"not_applicable": "脚本"}},
                "reviewing": {"result": "passed", "review_mode": "self", "quality": "passed",
                              "summary": "自检", "basis": ["app.py"]},
            },
        })["result"]
        lite_sv = service_verify(["run", "--profile", "--input", "-"], payload={
            "root": str(project), "task_id": "auto-fin-lite",
            "cases": [{'name':'c_lite', 'mode':'read_only', "id": "c_lite", "acceptance_id": "AC-LITE", "method": "GET", "path": "/items",
                       "include_body": True, "expected": {"status": 200, "json_equals": {"ok": True}}}],
        })["result"]
        assert lite_sv["passed"] is True and evidence.service_location(project, "auto-fin-lite").is_file()
        fin2 = checkpoint(project, "finish", "auto-fin-lite", payload={
            "expected_generation": rev2["generation"],
            "evidence": {"verifying": {"result": "passed", "review_mode": "automated", "summary": "轻路径通过"}},
            "report": "# 综合报告\n\n## 改动说明\n轻路径验收完成",
        })["result"]
        lite_md = Path(fin2["report"]).read_text(encoding="utf-8")
        assert "## 测试结果" in lite_md and "`AC-LITE`" in lite_md and "HTTP 状态码：`200`" in lite_md and "items" in lite_md, lite_md
        # 6) 无 L2 检查点的 L1 运行即使传 task_id 也不应残留 .service.json
        l1_res = service_verify(["run", "--profile", "--input", "-"], payload={
            "root": str(project), "task_id": "l1-no-state",
            "cases": [{'acceptance_id':'c1', 'name':'c1', 'mode':'read_only', "id": "c1", "method": "GET", "path": "/items",
                       "expected": {"status": 200, "json_equals": {"ok": True}}}],
        })["result"]
        assert l1_res["passed"] is True and not evidence.service_location(project, "l1-no-state").exists()
        # 7) http_suite 同样拦截顶层旧字段与非整数 exit_code
        import http_suite as http
        for bad_case in (
            dict(id="c1", acceptance_id="AC-1", name="旧字段", mode="read_only", method="GET", path="/items",
                 assert_len={"items": 2}, expected={"status": 200, "json_equals": {"ok": True}}),
            dict(id="c2", acceptance_id="AC-1", name="非法退出码", mode="read_only", method="GET", path="/items",
                 expected={"status": 200, "exit_code": "0", "json_equals": {"ok": True}}),
        ):
            try:
                http.validate_case(bad_case, set())
            except http.SuiteError as exc:
                assert exc.code == "INVALID_CASE", exc
            else:
                raise AssertionError(f"应拒绝非法用例：{bad_case}")


def test_git_bash_install_arguments():
    import shutil
    git = shutil.which("git")
    if os.name != "nt" or not git:
        return
    bash = Path(git).parent.parent / "bin/bash.exe"
    if not bash.is_file():
        print("SKIP 未定位 Git Bash")
        return
    # 截获转交参数，使用真实 cygpath，不运行安装器。
    capture = 'function exec() { printf "%s\n" "$@"; exit 0; }; source scripts/install.sh --doctor "$@"'
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        env = dict(os.environ, CLAUDE_CONFIG_DIR=str(root / "C"), CODEX_HOME=str(root / "X"))
        a, b = str(root / "A custom"), str(root / "B custom")
        for args, expected in [([], {}), ([a], {"-ClaudeDir": a}), (["", b], {"-CodexDir": b}),
                               ([a, b], {"-ClaudeDir": a, "-CodexDir": b})]:
            output = subprocess.check_output([str(bash), "-c", capture, "bash", *args], env=env,
                                             cwd=SCRIPT.parent.parent).decode("utf-8").splitlines()
            assert "-Doctor" in output, output
            actual = {arg: output[i+1] for i, arg in enumerate(output) if arg in ("-ClaudeDir", "-CodexDir")}
            assert actual == expected, output
        empty = subprocess.run([str(bash), "-c", capture, "bash", "", ""], env=env,
                               cwd=SCRIPT.parent.parent, capture_output=True)
        assert empty.returncode == 1 and not empty.stdout


def test_launch_profile_endpoints():
    from argparse import Namespace
    import service_verify as svc
    from lxl_checkpoint import profile
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        write(root / "Host.csproj", '<Project Sdk="Microsoft.NET.Sdk.Web"/>')
        write(root / "appsettings.json", '{}')

        def draft(*urls):
            profiles = {"iis": dict(commandName="IISExpress", applicationUrl="http://localhost:9000"),
                        "other": dict(commandName="Executable", applicationUrl="http://localhost:9001")}
            profiles.update({str(i): dict(commandName="Project", applicationUrl=url) for i, url in enumerate(urls)})
            write(root / "Properties/launchSettings.json", json.dumps(dict(profiles=profiles)))
            return svc.op_init_profile(Namespace(root=root))["profile"]

        single = draft("https://localhost:7010", "http://localhost:5010", "http://localhost:5020")
        assert single["ports"] == [5010] and single["commands"]["start"].endswith('--urls "http://localhost:5010"')
        assert svc._profile_endpoint(svc._split_cmd(single["commands"]["start"]), 5010) == "http://127.0.0.1:5010"
        multi = draft("https://localhost:7010;http://localhost:5010;http://localhost:5010")
        assert multi["ports"] == [5010, 7010] and multi["commands"]["start"].endswith(
            '--urls "http://localhost:5010;https://localhost:7010"')
        for wildcard in ("0.0.0.0", "*", "+", "[::]"):
            local = draft(f"http://{wildcard}:8010")
            host = "[::1]" if wildcard == "[::]" else "127.0.0.1"
            assert local["notes"] and local["commands"]["start"].endswith(f'--urls "http://{host}:8010"')
        remote = draft("http://example.test:8080", "http://192.168.1.10:9090", "http://localhost:65536")
        assert "ports" not in remote and "--urls" not in remote["commands"]["start"] and len(remote["notes"]) == 2
        for url in ("https://localhost:7010", "http://[::1]:7010"):
            profile.write_profile(root, dict(user_confirmed=True, profile=draft(url)))
            suite = {}
            spec = dict(root=str(root), http_suite=dict(payload=dict(suite=suite)))
            svc._apply_profile_defaults(spec)
            assert spec["base_url"] == suite["base_url"] == url and spec["ready"] == {"tcp_port": 7010}
            manual = dict(root=str(root), cmd=["dotnet", "Manual.dll"], ports=[9456],
                          base_url="http://localhost:9456", ready=dict(tcp_port=9456))
            original = manual.copy()
            svc._apply_profile_defaults(manual)
            assert all(manual[k] == v for k, v in original.items())


def test_dotnet_launch_options():
    import service_verify as svc
    cmd = ["dotnet", "run", "--", "--launch-profile", "app-argument"]
    svc._service_environment(cmd, {})
    assert cmd == ["dotnet", "run", "--no-launch-profile", "--", "--launch-profile", "app-argument"]
    for options in (["--no-launch-profile"], ["-lp", "Custom"], ["--launch-profile=Custom"]):
        cmd = ["dotnet.exe", "run", *options]
        svc._service_environment(cmd, {})
        assert cmd[2:] == options
    cmd = ["dotnet", "run"]
    svc._service_environment(cmd, {"inherit_dotnet_env": True})
    assert cmd == ["dotnet", "run"]
    assert svc._service_environment(["python", "run"], {})[1] is None
    try:
        svc._service_environment(cmd, {"inherit_dotnet_env": "false"})
        raise AssertionError("invalid inherit_dotnet_env")
    except svc.VerifyError as exc:
        assert exc.code == "INVALID_INPUT"


def test_dotnet_env_and_junction_guards():
    import socket
    import http_suite
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp).resolve()
        outside = base / "outside"
        outside.mkdir()
        write(outside / "appsettings.json", '{"secret":"outside"}')
        project = base / "proj"
        project.mkdir()
        link_dir = project / "linked"
        if os.name == "nt":
            res = subprocess.run(["cmd", "/c", "mklink", "/J", str(link_dir), str(outside)],
                                 capture_output=True, text=True, check=False)
            assert res.returncode == 0, res.stderr
        else:
            os.symlink(outside, link_dir)
        try:
            http_suite.project_path(project, "linked/appsettings.json", "config_source")
            raise AssertionError("http_suite.project_path must reject Windows junction / symlink")
        except http_suite.SuiteError as exc:
            assert exc.code == "UNSAFE_PATH", exc

        # dotnet 启动默认不继承宿主残留的 ASPNETCORE_ENVIRONMENT，显式传入 env 时保留。
        fake_bin = base / "fakebin"
        fake_bin.mkdir()
        srv = project / "env_srv.py"
        write(srv, (
            "import json, os, sys\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def log_message(self, *a): pass\n"
            "    def do_GET(self):\n"
            "        body = json.dumps({'asp': os.environ.get('ASPNETCORE_ENVIRONMENT', ''), 'dot': os.environ.get('DOTNET_ENVIRONMENT', '')}).encode()\n"
            "        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)\n"
            "HTTPServer(('127.0.0.1', int(sys.argv[1])), H).serve_forever()\n"
        ))
        if os.name == "nt":
            wrapper = fake_bin / "dotnet.cmd"
            write(wrapper, f'@echo off\r\n"{sys.executable}" -B "{srv}" %*\r\n')
        else:
            wrapper = fake_bin / "dotnet"
            write(wrapper, f'#!/bin/sh\nexec "{sys.executable}" -B "{srv}" "$@"\n')
            wrapper.chmod(0o755)
        def _free_port():
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return s.getsockname()[1]

        old_asp = os.environ.get("ASPNETCORE_ENVIRONMENT")
        old_dot = os.environ.get("DOTNET_ENVIRONMENT")
        os.environ["ASPNETCORE_ENVIRONMENT"] = "Development"
        os.environ["DOTNET_ENVIRONMENT"] = "Development"
        try:
            probe = [sys.executable, "-B", "-c", "import os,json; print(json.dumps([os.getenv(k,'') for k in "
                     "('ASPNETCORE_ENVIRONMENT','DOTNET_ENVIRONMENT','LXL_SELFTEST_SERVICE_ONLY')]))"]
            for options, asp, dot in [({}, "", ""), ({"env": {"ASPNETCORE_ENVIRONMENT": "Development"}}, "Development", ""),
                                      ({"inherit_dotnet_env": True}, "Development", "Development"),
                                      ({"inherit_dotnet_env": True, "env": {"DOTNET_ENVIRONMENT": "Test"}}, "Development", "Test")]:
                port = _free_port()
                options.setdefault("env", {})["LXL_SELFTEST_SERVICE_ONLY"] = "isolated"
                result = service_verify(["run", "--input", "-"], payload={
                    **options, "cmd": [str(wrapper), str(port)], "cwd": str(project), "ports": [port],
                    "data_writes": False, "setup_cmd": probe, "verify_cmd": probe, "cleanup_cmd": probe,
                    "cases": [{'acceptance_id':'env', 'name':'env', 'mode':'read_only', "id": "env", "method": "GET", "path": "/",
                               "expected": {"status": 200, "json_equals": {"asp": asp, "dot": dot}}}],
                })["result"]
                assert result["passed"] and result["ports_released"], result
                for stage in ("setup", "verify_cmd", "cleanup"):
                    assert json.loads(result[stage]["stdout"]) == [asp, dot, ""], result[stage]
        finally:
            if old_asp is None:
                os.environ.pop("ASPNETCORE_ENVIRONMENT", None)
            else:
                os.environ["ASPNETCORE_ENVIRONMENT"] = old_asp
            if old_dot is None:
                os.environ.pop("DOTNET_ENVIRONMENT", None)
            else:
                os.environ["DOTNET_ENVIRONMENT"] = old_dot


def test_stdin_windows_encoding_and_check_ports_formats():
    import socket
    from unittest.mock import patch
    from lxl_checkpoint import common as ck_common

    sample = json.dumps({"note": "模具台账订单编号"}, ensure_ascii=False)
    assert ck_common.decode_stdin_bytes(sample.encode("utf-8-sig")) == sample
    gbk_bytes = sample.encode("gbk")
    with (patch.object(ck_common.os, "name", "nt"),
          patch.object(ck_common.locale, "getencoding", return_value="cp936"),
          patch.object(ck_common.locale, "getpreferredencoding", return_value="utf-8")):
        assert ck_common.decode_stdin_bytes(gbk_bytes) == sample
        assert ck_common.decode_stdin_bytes(sample.encode("utf-8")) == sample
    with (patch.object(ck_common.os, "name", "nt"),
          patch.object(ck_common.locale, "getencoding", return_value="utf-8")):
        try:
            ck_common.decode_stdin_bytes(gbk_bytes)
        except UnicodeDecodeError:
            pass
        else:
            raise AssertionError("系统代码页为 UTF-8 时不能猜测 GBK 编码")
    with patch.object(ck_common.os, "name", "posix"):
        try:
            ck_common.decode_stdin_bytes(gbk_bytes)
        except UnicodeDecodeError:
            pass
        else:
            raise AssertionError("非 Windows 环境不应回退 GBK 解码")

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s1, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s2:
        s1.bind(("127.0.0.1", 0))
        s2.bind(("127.0.0.1", 0))
        p1, p2 = s1.getsockname()[1], s2.getsockname()[1]

    for argv in (
        ["check-ports", "--ports", f"{p1},{p2}"],
        ["check-ports", "--ports", str(p1), str(p2)],
        ["check-ports", str(p1), str(p2)],
    ):
        res = service_verify(argv)["result"]
        assert res["ports"] == [p1, p2] and res["all_released"] is True, (argv, res)

    err = service_verify(["check-ports"], expect_ok=False)
    assert err["error"]["code"] == "INVALID_PORTS", err


def test_preflight_paths_and_secret_exits():
    import service_verify as sv
    from lxl_checkpoint import configuration, common, evidence
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        write(root / "Host/bin/demo.dll", "fixture")
        write(root / "verify.py", "print('ok')")
        init_task(root, "preflight", ["verify.py"])
        for options in ({}, {"cwd": "Host"}, {"cwd": str(root / "Host")}):
            command = "bin/demo.dll" if options else "Host/bin/demo.dll"
            spec = dict(root=str(root), cmd=["dotnet", command], **options)
            sv._normalize_paths(spec)
            expected = root / ("Host" if options else "Host/bin")
            assert Path(spec["cwd"]) == expected
            assert all(Path(spec[k]) == root for k in ("setup_cwd", "verify_cwd", "cleanup_cwd"))
            with patch.object(sv.shutil, "which", return_value="dotnet"):
                sv._preflight_command(spec["cmd"], spec["cwd"], "cmd")
        missing = dict(root=str(root), task_id="preflight", cmd=[sys.executable, "missing.py"], ports=[12345])
        error = service_verify(["run", "--input", "-"], missing, False)["error"]
        assert error["code"] == "ENTRY_NOT_FOUND", error
        record = evidence.load_service(root, "preflight")
        assert len(record["history"]) == 1 and not record["history"][0]["passed"]
        for _ in range(2):
            error = service_verify(["run", "--input", "-"], missing, False)["error"]
        assert error["code"] == "NO_PROGRESS", error
        assert len(evidence.load_service(root, "preflight")["history"]) == 3
        from argparse import Namespace
        write(root / "missing.py", "print('fixed entry')")
        with patch.object(sv, "load_json_input", return_value=dict(missing)), patch.object(
                sv, "_run_spec", side_effect=sv.VerifyError("FIXTURE_REACHED", "fixed input accepted")):
            try:
                sv.op_run(Namespace(input="-", profile=False, diagnostics=False))
            except sv.VerifyError as exc:
                assert exc.code == "FIXTURE_REACHED", exc
        with evidence.service_guard(root, "PREFLIGHT"), patch.object(sv, "load_json_input", return_value=dict(missing)):
            try:
                sv.op_run(Namespace(input="-", profile=False, diagnostics=False))
            except common.StateError as exc:
                assert exc.code == "LOCK_EXISTS"
            else:
                raise AssertionError("concurrent service accepted")
        # 缺失辅助脚本在 start_service 前拒绝，不能启服或执行清理探测。
        from argparse import Namespace
        payload = dict(root=str(root), cmd=[sys.executable, "-c", "pass"], ports=[12345],
                       data_writes=False, cleanup_cmd=[sys.executable, "missing_aux.py"])
        with patch.object(sv, "load_json_input", return_value=payload), patch.object(sv, "start_service") as start:
            try:
                sv.op_run(Namespace(input="-", profile=False, diagnostics=False))
            except sv.VerifyError as exc:
                assert exc.code == "ENTRY_NOT_FOUND"
            else:
                raise AssertionError("missing auxiliary script accepted")
            start.assert_not_called()
        secret = "fake-config-value-983"
        config = root / "config.json"
        write(config, json.dumps({"Password": secret, "Connection": "Host=local;Password='with space';",
                                  "Token": 12345}))
        value = configuration.read_jsonc(config)
        try:
            assert value["Password"] == secret
            masked = configuration.mask_value(value)
            assert masked["Token"] == "***" and secret not in json.dumps(masked)
            assert "with space" not in common.redact_text("Password='with space';")
            assert secret not in common.redact_text("unexpected: " + secret)
        finally:
            common.RUNTIME_SECRETS.clear()
        # 后续带引号字段不能被并入密码；双引号/单引号的重复转义须还原。
        for connection, secret in (
            ('Password="fixture secret";User ID="fixture-user";', "fixture secret"),
            ("Password='fixture secret';User ID='fixture-user';", "fixture secret"),
            ('Password="fixture""secret";User ID="fixture-user";', 'fixture"secret'),
            ("Password='fixture''secret';User ID='fixture-user';", "fixture'secret"),
        ):
            common.register_secrets({"ConnectionString": connection})
            try:
                assert secret not in common.redact_text("unlabelled echo: " + secret)
                assert "fixture-user" in common.mask_string(connection)
            finally:
                common.RUNTIME_SECRETS.clear()
        malformed = dict(root=str(root), cmd=[sys.executable, "-c", "pass"], ports=[12345],
                         ready={"tcp_timeout": "Password=error-secret"})
        error = service_verify(["run", "--input", "-"], malformed, False)["error"]
        assert error["code"] == "INTERNAL_ERROR" and "error-secret" not in json.dumps(error), error


def test_profile_retry_tracks_startup_files():
    from argparse import Namespace
    from unittest.mock import patch
    import service_verify as sv
    from lxl_checkpoint import evidence, profile
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        write(root / "appsettings.json", "{}")
        dll = root / "Host/bin/demo.dll"
        write(dll, "before")
        init_task(root, "profile-retry", ["appsettings.json"])
        profile.write_profile(root, dict(user_confirmed=True, profile=dict(schema_version=1,
            stack="dotnet", commands=dict(start="dotnet Host/bin/demo.dll"),
            config_sources=["appsettings.json"], ports=[12345])))
        args = Namespace(input="-", profile=True, diagnostics=False)
        for index, expected in enumerate(("FIXTURE_REACHED", "FIXTURE_REACHED", "NO_PROGRESS", "FIXTURE_REACHED")):
            if index == 3:
                write(dll, "fixed binary with changed size")
            spec = dict(root=str(root), task_id="profile-retry")
            with patch.object(sv, "load_json_input", return_value=spec), patch.object(sv, "_run_spec",
                    side_effect=sv.VerifyError("FIXTURE_REACHED", "simulated verification failure")):
                try:
                    sv.op_run(args)
                except sv.VerifyError as exc:
                    assert exc.code == expected, exc
                else:
                    raise AssertionError("fixture failure was not recorded")
        history = evidence.load_service(root, "profile-retry")["history"]
        assert len(history) == 4 and history[0]["execution"]["input_digest"] != history[-1]["execution"]["input_digest"]
        # 修改 .mjs/.cjs/.ts 辅助验证脚本也应计入 input_digest，避免误报 NO_PROGRESS
        mjs = root / "verify_ui.mjs"
        write(mjs, "console.log('v1');")
        init_task(root, "mjs-retry", ["verify_ui.mjs"])
        mjs_args = Namespace(input="-", profile=False, diagnostics=False)
        for index, expected in enumerate(("FIXTURE_REACHED", "FIXTURE_REACHED", "NO_PROGRESS", "FIXTURE_REACHED")):
            if index == 3:
                write(mjs, "console.log('v2 with updated logic');")
            spec = dict(root=str(root), task_id="mjs-retry", cmd=[sys.executable, "-c", "pass"],
                        ports=[12345], data_writes=False, verify_cmd=["node", "verify_ui.mjs"])
            with patch.object(sv, "load_json_input", return_value=spec), patch.object(sv, "_run_spec",
                    side_effect=sv.VerifyError("FIXTURE_REACHED", "simulated mjs failure")):
                try:
                    sv.op_run(mjs_args)
                except sv.VerifyError as exc:
                    assert exc.code == expected, exc
                else:
                    raise AssertionError("mjs fixture failure was not recorded")
        mjs_history = evidence.load_service(root, "mjs-retry")["history"]
        assert len(mjs_history) == 4 and mjs_history[0]["execution"]["input_digest"] != mjs_history[-1]["execution"]["input_digest"]
        # 空端口让真实 CLI 停在预检，不执行夹具 EXE。只有入口发生变化才允许重试。
        entries = [("FixtureHost.exe", str(root / "Host/bin/FixtureHost.exe"))]
        if os.name == "nt":
            entries.append(("FixturePathHost.exe", "FixturePathHost"))
        with patch.dict(os.environ, PATH=str(dll.parent) + os.pathsep + os.environ.get("PATH", "")):
            for filename, command in entries:
                exe = dll.parent / filename
                init_task(root, exe.stem, [exe.relative_to(root).as_posix()])
                spec = dict(root=str(root), task_id=exe.stem, cmd=[command], runtime="dotnet", ports=[])
                for index, expected in enumerate(("COMMAND_NOT_FOUND", "COMMAND_NOT_FOUND", "NO_PROGRESS",
                                                  "INVALID_INPUT", "INVALID_INPUT", "NO_PROGRESS", "INVALID_INPUT")):
                    if index in (3, 6):
                        write(exe, "entry" if index == 3 else "updated entry")
                    error = service_verify(["run", "--input", "-"], spec, False)["error"]
                    assert error["code"] == expected, error
                    if expected == "INVALID_INPUT":
                        assert "ports" in error["message"], error
        explicit = dict(root=str(root), cwd="Host")
        sv._apply_profile_defaults(explicit)
        assert Path(explicit["cwd"]) == root / "Host" and Path(explicit["cmd"][1]) == dll


def test_project_requirement_checkpoint_gate():
    from lxl_checkpoint import evidence
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        write(root / "a.txt", "before")
        rules = [dict(id="warnings", source="AGENTS.md:10", method="build-warnings", expected=0),
                 dict(id="swagger", source="AGENTS.md:11", method="swagger-ui", expected=True)]
        start = checkpoint(root, "start", payload={"state": dict(task_id="required", route="L2",
            verification_goal="artifact", review_risk="normal", project_requirements=rules,
            authorization_scope=dict(files=["a.txt"]), authorization_text="approved"),
            "evidence": dict(requirement_reviewing="checked")})["result"]
        write(root / "a.txt", "after")
        review = checkpoint(root, "review", "required", dict(expected_generation=start["generation"],
            test_code_changed=False, evidence=dict(implementing=file_implementation("done"),
            reviewing=dict(result="passed", quality="passed", summary="reviewed", review_mode="self", basis=["a.txt"]))))["result"]
        finish = dict(expected_generation=review["generation"], cleanup="passed", processes="none", ports=[],
            report="checked", evidence=dict(verifying=dict(result="passed", review_mode="automated", summary="verified")))
        for checks in ([], [dict(id="warnings", method="build-warnings", source="build.log", actual=1465, passed=True)],
                       [dict(id="warnings", method="build-warnings", source="build.log", actual=0, passed=True),
                        dict(id="swagger", method="curl", source="http.log", actual=True, passed=True)]):
            denied = checkpoint(root, "finish", "required", dict(finish, project_checks=checks), False)
            assert denied["error"]["code"] == "PROJECT_REQUIREMENT_MISSING", denied
            assert checkpoint(root, "status", "required")["result"]["generation"] == review["generation"]
        checks = [dict(id=r["id"], method=r["method"], actual=r["expected"], source="captured evidence", passed=True) for r in rules]
        temporary = root / ".lxl-skills/evidence/required/verify.py"
        write(temporary, "original")
        evidence.save_service(root, "required", dict(passed=True, failures=[], execution=dict(id="fixture"),
            temporary_evidence=dict(task="required", files=evidence.temporary_files(root, "required", ["verify.py"]))),
            expected_binding=evidence.binding(root, "required"))
        write(temporary, "changed")
        denied = checkpoint(root, "finish", "required", dict(finish, project_checks=checks), False)
        assert denied["error"]["code"] == "CLEANUP_PENDING" and temporary.read_text() == "changed", denied
        assert evidence.load_service(root, "required") and (root / ".lxl-skills/state/required.md").exists()
        write(temporary, "original")
        done = checkpoint(root, "finish", "required", dict(finish, project_checks=checks))["result"]
        assert done["status"] == "completed" and not (root / ".lxl-skills/state").exists()
        assert not temporary.exists() and evidence.load_service(root, "required") is None
        assert "AGENTS.md:10" in Path(done["report"]).read_text(encoding="utf8")


def test_service_round_history_and_cleanup_scope():
    import socket
    from lxl_checkpoint import common, evidence
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        secret = "round-runtime-secret-83761"
        write(root / "appsettings.json", json.dumps(dict(password=secret, Token=1)))
        write(root / ".lxl-skills/profile.json", "keep profile")
        write(root / ".lxl-skills/knowledge.md", "keep knowledge")
        write(root / ".lxl-skills/improvements/note.md", "keep experience")
        write(root / ".lxl-skills/evidence/rounds/verify.py",
              "from lxl_checkpoint.configuration import read_jsonc\nprint(read_jsonc('appsettings.json')['password'])\n")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        spec = dict(root=str(root), task_id="rounds", cmd=[sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
            ports=[port], data_writes=True, temporary_files=["verify.py"],
            secret_config_files=["appsettings.json"],
            verify_cmd=[sys.executable, ".lxl-skills/evidence/rounds/verify.py"],
            cleanup_scope=[dict(id="remote", target="remote-check-record/" + secret)],
            cleanup_cmd=[sys.executable, "-c", "print('{\"remaining\":0}')"],
            http_suite=dict(payload=dict(suite=dict(task_id="rounds", requirement_revision=1,
                config_source="appsettings.json", base_url=f"http://127.0.0.1:{port}",
                report=".lxl-skills/deliveries/rounds.md", cases=[dict(id="ping", name="ping",
                    acceptance_id="AC1", mode="read_only", method="GET", path="/appsettings.json",
                    expected=dict(status=200, json_equals=dict(password=secret)))]))))
        first = service_verify(["run", "--input", "-"], spec)["result"]
        assert not first["passed"] and first["data_cleanup"] == "verified_zero" and first["ports_released"]
        assert first["cleanup_scope"][0]["status"] == "pending"
        del spec["cleanup_scope"]
        del spec["temporary_files"]
        second = service_verify(["run", "--input", "-"], spec)["result"]
        assert not second["passed"] and second["cleanup_scope"][0]["status"] == "pending"
        counts = dict(remaining=0, scopes=[dict(id="remote", target="remote-check-record/" + secret, remaining=0, source="remote readback")])
        spec["cleanup_cmd"] = [sys.executable, "-c", "print(" + repr(json.dumps(counts)) + ")"]
        spec["retry_note"] = "added remote readback"
        third = service_verify(["run", "--input", "-"], spec)["result"]
        assert third["passed"] and third["execution_round"] == 3, third
        assert third["verify_cmd"]["ok"] and secret not in json.dumps(third), third
        saved = evidence.load_service(root, "rounds")
        assert [r["passed"] for r in saved["history"]] == [False, False, True]
        assert common.SHA.fullmatch(third["execution"]["input_digest"])
        assert common.SHA.fullmatch(third["http_suite"]["result"]["report_sha256"])
        assert saved["result"]["temporary_evidence"]["files"] == evidence.temporary_files(root, "rounds", ["verify.py"])
        assert secret not in evidence.service_location(root, "rounds").read_text(encoding="utf8")
        try:
            common.register_secrets(dict(Token=1))
            metadata = dict(id="run1", input_digest="1" * 64, result="passed", report="task1.md",
                            selected=dict(id="value1"), message="value1")
            safe = common.safe_value(metadata, protocol=True)
            assert all(safe[key] == metadata[key] for key in ("id", "input_digest", "result", "report"))
            assert "1" not in safe["selected"]["id"] and "1" not in safe["message"]
            assert "1" not in common.safe_value(dict(id="value1"))["id"]
        finally:
            common.RUNTIME_SECRETS.clear()
        final = checkpoint(root, "finish-test", "rounds")["result"]
        report = Path(final["report"]).read_text(encoding="utf8")
        assert "第 1 轮" in report and "第 3 轮" in report and "added remote readback" in report
        assert "remote-check-record" in report and "remote readback" in report
        assert secret not in report
        assert not (root / ".lxl-skills/evidence").exists()
        assert not (root / ".lxl-skills/state").exists()
        assert (root / ".lxl-skills/profile.json").read_text() == "keep profile"
        assert (root / ".lxl-skills/knowledge.md").exists() and (root / ".lxl-skills/improvements/note.md").exists()


def test_overlapping_redaction_and_scope_identity():
    from lxl_checkpoint import common, evidence
    try:
        common.register_secrets(dict(Password="fixture.key", Token="fixture.key-private-tail"))
        assert common.redact_text("fixture.key-private-tail fixture.key") == "*** ***"
        assert common.redact_text("fixture.key-private-tail-extra", ["fixture.key-private-tail-extra"]) == "***"
        assert common.redact_secrets("a+b-tail", ["a+b", "a+b-tail"], replacement="x\\y") == "x\\y"
        rows = evidence.cleanup_scope([dict(id="remote", target="fixture.key-private-tail")])
        safe = common.safe_value(dict(cleanup_scope=rows, target="fixture.key-private-tail"), protocol=True)
        assert "fixture.key" not in json.dumps(safe) and safe["cleanup_scope"][0]["target"] == "***"
        inherited = evidence.cleanup_scope([], safe["cleanup_scope"])
        assert evidence.verify_scope(inherited, dict(scopes=[dict(id="remote", target="fixture.key-private-tail",
            remaining=0, source="readback")]))
        try:
            evidence.cleanup_scope([dict(id="remote", target="different")], inherited)
        except common.StateError as exc:
            assert exc.code == "CLEANUP_PENDING"
        else:
            raise AssertionError("redacted target can be replaced")
        legacy = evidence.cleanup_scope([], [dict(id="old", target="legacy-target", status="verified_zero")])
        assert evidence.verify_scope(legacy, dict(scopes=[dict(id="old", target="legacy-target", remaining=0, source="readback")]))
    finally:
        common.RUNTIME_SECRETS.clear()


def test_service_binding_changes_reject_old_results():
    from argparse import Namespace
    from unittest.mock import patch
    import service_verify as sv
    from lxl_checkpoint import evidence
    for change in ("unchanged", "updated", "deleted", "created"):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            state = root / ".lxl-skills/state/binding.md"
            if change != "created":
                write(state, "state-before")
            before = evidence.binding(root, "binding")
            spec = dict(root=str(root), task_id="binding", http_suite=dict(payload=dict(suite=dict(task_id="binding"))))
            def run(args, prepared, profile):
                if change == "deleted":
                    state.unlink()
                elif change != "unchanged":
                    write(state, "state-after")
                return dict(passed=True, failures=[], execution=prepared["_execution"])
            with patch.object(sv, "load_json_input", return_value=spec), patch.object(sv, "_run_spec", side_effect=run):
                result = sv.op_run(Namespace(input="-", profile=False, diagnostics=False))
            saved = evidence.load_service(root, "binding")
            assert result["passed"] is (change == "unchanged"), (change, result)
            assert saved["binding"] == before and saved["history"][-1]["passed"] == result["passed"]
            assert bool(result["failures"]) is (change != "unchanged")


def test_benchmark_detects_full_workflow_regressions():
    from benchmark import regressions
    baseline = dict(curl=dict(median_ms=100, p95_ms=200), python_peak_bytes=1000,
                    workflow=dict(normal=dict(median_ms=1000, p95_ms=2000)))
    assert regressions(baseline, baseline) == []
    for result, expected in ((dict(baseline, curl=dict(median_ms=126, p95_ms=200)), "curl.median_ms"),
            (dict(baseline, workflow=dict(normal=dict(median_ms=1000, p95_ms=3001))), "workflow.normal.p95_ms"),
            (dict(baseline, python_peak_bytes=1101), "python_peak_bytes"),
            (dict(baseline, workflow={}), "workflow.normal")):
        assert any(expected in row for row in regressions(result, baseline))


def test_credentials_redaction_preserves_raw_assertions():
    from lxl_checkpoint import common, configuration, verification
    saved = set(common.RUNTIME_SECRETS)
    common.RUNTIME_SECRETS.clear()
    secret = "trace-user:fake-trace-pass-0142"
    try:
        # 未登记的 JSON/连接串回显也须识别 credential；原始值只用于本进程断言。
        for key in (*common.SENSITIVE_KEY_HINTS, "Credentials", "CLIENT_CREDENTIALS"):
            text = json.dumps({key: secret, "orderNo": "SO-0142"})
            assert secret not in common.redact_text(text)
            assert "SO-0142" in common.redact_text(text)
        assert secret not in common.redact_text("Credentials=" + secret + ";Host=localhost")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "appsettings.json"
            raw = dict(OtlpTracing=dict(Credentials=secret),
                       nested=[dict(CREDENTIAL=[secret, "other-fake-secret"])],
                       orderNo="SO-0142", sortKey="asc", key="public")
            write(path, json.dumps(raw))
            original = path.read_bytes()
            config = configuration.read_jsonc(path)
            assert config == raw and path.read_bytes() == original
            masked = configuration.mask_value(config)
            assert masked["OtlpTracing"]["Credentials"] == "***"
            assert masked["nested"][0]["CREDENTIAL"] == "***"
            assert masked["key"] == "public" and masked["sortKey"] == "asc"
            assert secret not in common.redact_text("driver rejected " + secret)
            checks, errors = verification.evaluate_expected(
                {"status": 200, "json_equals": {"Credentials": secret}}, 200,
                json.dumps({"Credentials": secret}))
            assert not errors and all(row["passed"] for row in checks)
            protocol = dict(id=secret, report_sha256="a" * 64, selected=dict(id=secret))
            safe = common.safe_value(protocol, protocol=True)
            assert safe["id"] == secret and safe["report_sha256"] == "a" * 64
            assert secret not in safe["selected"]["id"]
            cli = service_verify(["parse-config", "--file", str(path)])
            assert secret not in json.dumps(cli) and "SO-0142" in json.dumps(cli)
            selected = service_verify(["parse-config", "--file", str(path), "--key", "OtlpTracing.Credentials"])
            assert selected["result"]["value"] == "***"
    finally:
        common.RUNTIME_SECRETS.clear()
        common.RUNTIME_SECRETS.update(saved)


def test_precise_contract_diagnostics_keep_strictness():
    import http_suite as http
    from lxl_checkpoint import common, delivery, flow, verification
    case = dict(id="c1", acceptance_id="AC1", name="contract", method="GET", path="/items", mode="read_only")
    for name in ("text_contains", "text_not_contains", "not_null"):
        for value in ("private-assertion-value", None, {}, [""], [False]):
            expected = {"status": 200, name: value}
            try:
                http.validate_case(dict(case, expected=expected), {"c1"})
            except http.SuiteError as exc:
                message = str(exc)
                assert exc.code == "INVALID_CASE" and "cases[c1]" in message and "expected." + name in message
                assert "private-assertion-value" not in message
            else:
                raise AssertionError("无效数组断言被接受")
        verification.validate_expected({"status": 200, name: [], "json_equals": {"ok": True}}, case_id="c1")
    verification.validate_expected({"status": 200, "text_contains": ["ok"]})
    verification.validate_expected({"status": 204, "empty_body": True})
    build = dict(command="fixture build", exit_code=0, errors=0)
    for value, wanted in ((dict(build, warnings=1465), "warnings"),
                          ({"exit_code": 0, "errors": 0}, "command"),
                          (dict(build, command=""), "command"),
                          (dict(build, errors=True), "errors"),
                          (dict(build, exit_code=1), "exit_code")):
        try:
            flow.validate_execution({"status": "implementing"}, {"build": value})
        except common.StateError as exc:
            assert exc.code == "INVALID_EVIDENCE" and wanted in str(exc)
        else:
            raise AssertionError("无效构建证据被接受")
    flow.validate_execution({"status": "implementing"}, {"build": build})
    flow.validate_execution({"status": "implementing"}, {"build": {"not_applicable": "无构建项目"}})
    data = dict(evidence_version=1, verification_goal="business", acceptance_ids=["AC1", "AC-CLEANUP"])
    try:
        delivery.coverage(data, {}, None)
    except common.StateError as exc:
        assert exc.code == "COVERAGE_MISSING"
        assert all(key in str(exc) for key in ("AC1", "AC-CLEANUP", "business_checks", "source", "actual"))
    else:
        raise AssertionError("缺失验收证据仍签发")
    checks = [dict(acceptance_id=key, expected="0", actual="0", source="实测", passed=True)
              for key in data["acceptance_ids"]]
    assert delivery.coverage(data, {"business_checks": checks}, None) == []


def test_validate_only_has_no_side_effects():
    import hashlib
    import socket
    from unittest.mock import patch
    import http_suite as http

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        write(root / "appsettings.json", "{}")
        case = dict(id="c1", acceptance_id="AC1", name="只读校验", method="GET", path="/items",
                    mode="read_only", expected={"status": 200, "text_contains": ["ok"]})
        suite = dict(task_id="validate", requirement_revision=1, base_url="http://127.0.0.1:1",
                     config_source="appsettings.json", report=".lxl-skills/deliveries/validate.md", cases=[case])
        path = root / "suite.json"
        argv = [str(HTTP_SCRIPT), "--root", str(root), "--input", str(path), "--validate-only",
                "--export-suite", ".lxl-skills/suites/validated.json"]
        def snapshot():
            return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}
        def validate(value, error=None):
            write(path, json.dumps({"suite": value}))
            before = snapshot()
            with patch.object(sys, "argv", argv), \
                    patch.object(http, "execute", side_effect=AssertionError("不可执行正式套件")), \
                    patch.object(subprocess, "run", side_effect=AssertionError("不可执行外部命令")), \
                    patch.object(subprocess, "Popen", side_effect=AssertionError("不可创建子进程")), \
                    patch.object(socket, "create_connection", side_effect=AssertionError("不可请求网络")):
                try:
                    result = http.main()
                except http.SuiteError as exc:
                    assert error and exc.code == error, exc
                else:
                    assert error is None and result == {"result": "validated", "executed": False}
            assert snapshot() == before, "预检改变了文件或目录"
        validate(suite)
        validate(dict(suite, cases=[dict(case, expected={"status": 200, "text_contains": "ok"})]), "INVALID_CASE")
        validate(dict(suite, report="probe.md"), "INVALID_REPORT")
        spoofed = dict(suite, _nested_service=True, _external_cleanup=True,
                       cases=[dict(case, method="POST", mode="write_isolated", extract={"id": "data.id"})])
        validate(spoofed, "CLEANUP_REQUIRED")
        # 跨版本预检只核实旧报告，不提前归档或写入新版状态。
        old = "---\nartifact: test_report\ntask_id: validate\nrequirement_revision: 1\n---\n# 测试结果\n"
        (root / suite["report"]).parent.mkdir(parents=True, exist_ok=True)
        (root / suite["report"]).write_bytes(old.encode())
        validate(dict(suite, requirement_revision=2, report_sha256=hashlib.sha256(old.encode()).hexdigest()))
        # 真实 CLI 也必须使用独立的 validated 结果和原错误退出码。
        write(path, json.dumps({"suite": dict(suite, requirement_revision=2, report_sha256=hashlib.sha256(old.encode()).hexdigest())}))
        before = snapshot()
        result = subprocess.run([sys.executable, "-B", *argv], capture_output=True, check=False)
        assert result.returncode == 0 and json.loads(result.stdout)["result"]["executed"] is False
        assert snapshot() == before
        write(path, json.dumps({"suite": dict(suite, cases=[dict(case, expected={"status": 200, "not_null": "data.id"})])}))
        before = snapshot()
        result = subprocess.run([sys.executable, "-B", *argv], capture_output=True, check=False)
        assert result.returncode == 2 and json.loads(result.stdout)["error"]["code"] == "INVALID_CASE"
        assert snapshot() == before
        # 已冻结的真实计划仍拒绝断言变化；校验不能覆盖报告或解除冻结。
        requests = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                requests.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            frozen = dict(suite, task_id="frozen", report=".lxl-skills/deliveries/frozen.md",
                          base_url=f"http://127.0.0.1:{server.server_port}")
            assert http.execute(root, {"suite": frozen})["result"] == "passed"
            assert len(requests) == 1
            validate(frozen)
            validate(dict(frozen, cases=[dict(case, expected={"status": 200, "text_contains": ["changed"]})]), "PLAN_CHANGED")
            assert len(requests) == 1
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        assert not thread.is_alive()


def test_http_suite_cross_origin_auth_and_env_redaction():
    """suite.auth 支持跨端口独立认证端点与 ${ENV:VAR} 内存凭据，自动脱敏且无需 depends_on。"""
    import http_suite
    auth_secret_pwd = "MySuperSecretPwd_2026!"
    issued_token = "cross_origin_jwt_token_998877"

    class AuthHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else ""
            if self.path == "/connect/token" and f"password={auth_secret_pwd}" in raw and "username=tester" in raw:
                body = json.dumps({"access_token": issued_token, "token_type": "Bearer"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                body = b'{"error":"invalid_grant"}'
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

    class ApiHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/api/me" and self.headers.get("Authorization") == f"Bearer {issued_token}":
                body = json.dumps({"ok": True, "user": "tester"}).encode("utf-8")
                self.send_response(200)
            else:
                body = b'{"ok":false}'
                self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    auth_server = ThreadingHTTPServer(("127.0.0.1", 0), AuthHandler)
    api_server = ThreadingHTTPServer(("127.0.0.1", 0), ApiHandler)
    threading.Thread(target=auth_server.serve_forever, daemon=True).start()
    threading.Thread(target=api_server.serve_forever, daemon=True).start()
    try:
        auth_url = f"http://127.0.0.1:{auth_server.server_port}/connect/token"
        api_url = f"http://127.0.0.1:{api_server.server_port}"
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve()
            write(project / "appsettings.json", "{}")
            payload = {
                "suite": {
                    "base_url": api_url,
                    "config_source": "appsettings.json",
                    "report": ".lxl-skills/deliveries/cross-auth.md",
                    "noproxy": True,
                    "auth": {
                        "url": auth_url,
                        "method": "POST",
                        "headers": {"Content-Type": "application/x-www-form-urlencoded"},
                        "body": "grant_type=password&username=${ENV:LXL_TEST_AUTH_USER}&password=${ENV:LXL_TEST_AUTH_PWD}",
                        "extract": {"access_token": "access_token"},
                        "noproxy": True,
                    },
                    "cases": [
                        {
                            "id": "me", "acceptance_id": "AC-1", "name": "并发只读携带跨端点令牌",
                            "method": "GET", "path": "/api/me", "mode": "read_only",
                            "headers": {"Authorization": "Bearer {{auth.access_token}}"},
                            "expected": {"status": 200, "json_equals": {"ok": True, "user": "tester"}},
                        }
                    ],
                }
            }
            os.environ["LXL_TEST_AUTH_USER"] = "tester"
            os.environ["LXL_TEST_AUTH_PWD"] = auth_secret_pwd
            try:
                res = http_suite.execute(project, payload)
                assert res["result"] == "passed" and res["passed"] == 1, res
                report_text = (project / ".lxl-skills/deliveries/cross-auth.md").read_text(encoding="utf-8")
                assert auth_secret_pwd not in report_text, "password leaked to report"
                assert issued_token not in report_text, "token leaked to report"
                # 缺失环境变量时报错 AUTH_ENV_MISSING 且不留 .running 标记
                os.environ.pop("LXL_TEST_AUTH_PWD", None)
                payload["suite"]["report"] = ".lxl-skills/deliveries/cross-auth-missing.md"
                try:
                    http_suite.execute(project, payload)
                    raise AssertionError("expected AUTH_ENV_MISSING")
                except http_suite.SuiteError as exc:
                    assert exc.code == "AUTH_ENV_MISSING", exc.code
                markers = list((project / ".lxl-skills/deliveries").glob(".suite-*.running"))
                assert not markers, f"unexpected leftover marker: {markers}"
            finally:
                os.environ.pop("LXL_TEST_AUTH_USER", None)
                os.environ.pop("LXL_TEST_AUTH_PWD", None)
    finally:
        auth_server.shutdown()
        auth_server.server_close()
        api_server.shutdown()
        api_server.server_close()


def test_http_suite_fixture_fix_reason_guards():
    """仅允许修正上轮 failed 用例的测试请求输入且不改断言；改断言或已通过用例仍触发 PLAN_CHANGED。"""
    import http_suite

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path == "/api/check" and data.get("hasMain") is True:
                body = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
            else:
                body = json.dumps({"ok": False, "detail": "missing main"}).encode("utf-8")
                self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve()
            write(project / "appsettings.json", "{}")

            def build_payload(bad_has_main, *, bad_path="/api/check", bad_expect=200, ok_extra=None, fix_reason=None, ok_fix_reason=None):
                c_ok = {
                    "id": "c_ok", "acceptance_id": "AC-1", "name": "正常用例",
                    "method": "POST", "path": "/api/check", "mode": "read_only",
                    "headers": {"Content-Type": "application/json"},
                    "body": {"hasMain": True, **({"extra": ok_extra} if ok_extra else {})},
                    "expected": {"status": 200, "json_equals": {"ok": True}},
                }
                if ok_fix_reason:
                    c_ok["fixture_fix_reason"] = ok_fix_reason
                c_bad = {
                    "id": "c_bad", "acceptance_id": "AC-2", "name": "待修正夹具用例",
                    "method": "POST", "path": bad_path, "mode": "read_only",
                    "headers": {"Content-Type": "application/json"},
                    "body": {"hasMain": bad_has_main},
                    "expected": {"status": bad_expect, "json_equals": {"ok": bad_expect == 200}},
                }
                if fix_reason:
                    c_bad["fixture_fix_reason"] = fix_reason
                return {
                    "suite": {
                        "task_id": "fix-guard-20261231",
                        "requirement_revision": 1,
                        "base_url": base_url,
                        "config_source": "appsettings.json",
                        "report": ".lxl-skills/deliveries/fix-guard-20261231.md",
                        "noproxy": True,
                        "cases": [c_ok, c_bad],
                    }
                }

            # 第 1 轮：c_ok 通过，c_bad 因请求体漏主料失败
            r1 = http_suite.execute(project, build_payload(False))
            assert r1["result"] == "failed" and r1["passed"] == 1 and r1["failed"] == 1, r1

            # 1) 改 c_bad 请求体但不提供 fixture_fix_reason -> PLAN_CHANGED
            try:
                http_suite.execute(project, build_payload(True))
                raise AssertionError("expected PLAN_CHANGED without fixture_fix_reason")
            except http_suite.SuiteError as exc:
                assert exc.code == "PLAN_CHANGED", exc.code

            # 2) 改 c_bad 断言且提供 fixture_fix_reason -> PLAN_CHANGED（防降级断言作弊）
            try:
                http_suite.execute(project, build_payload(False, bad_expect=400, fix_reason="试图改断言"))
                raise AssertionError("expected PLAN_CHANGED on assertion change")
            except http_suite.SuiteError as exc:
                assert exc.code == "PLAN_CHANGED", exc.code

            # 3) 改已 passed 的 c_ok 请求体 -> PLAN_CHANGED
            try:
                http_suite.execute(project, build_payload(False, ok_extra="v2", ok_fix_reason="试图改已通过用例"))
                raise AssertionError("expected PLAN_CHANGED on passed case change")
            except http_suite.SuiteError as exc:
                assert exc.code == "PLAN_CHANGED", exc.code

            # 3.5) 偷换接口路径（即使带 fixture_fix_reason）-> PLAN_CHANGED
            try:
                http_suite.execute(project, build_payload(True, bad_path="/api/other", fix_reason="试图偷换接口路径"))
                raise AssertionError("expected PLAN_CHANGED on path change")
            except http_suite.SuiteError as exc:
                assert exc.code == "PLAN_CHANGED", exc.code

            # 4) 仅修正上轮 failed 的 c_bad 请求体（断言与路径段不变）+ 提供 fixture_fix_reason -> 放行并通过且留痕
            r2 = http_suite.execute(project, build_payload(True, fix_reason="补齐 c_bad 请求体中的主料字段 hasMain=true"))
            assert r2["result"] == "passed" and r2["passed"] == 2 and r2["failed"] == 0, r2
            report_text = (project / ".lxl-skills/deliveries/fix-guard-20261231.md").read_text(encoding="utf-8")
            assert "上轮失败用例输入修正留痕" in report_text, report_text
            assert "补齐 c_bad 请求体中的主料字段 hasMain=true" in report_text, report_text

            # 5) 同版本再次重跑（不带 fixture_fix_reason）仍保留历史修正留痕
            r3 = http_suite.execute(project, build_payload(True))
            assert r3["result"] == "passed", r3
            report_text_3 = (project / ".lxl-skills/deliveries/fix-guard-20261231.md").read_text(encoding="utf-8")
            assert "补齐 c_bad 请求体中的主料字段 hasMain=true" in report_text_3, report_text_3
    finally:
        server.shutdown()
        server.server_close()


def main():
    from consistency_tests import (test_confirmation_contracts, test_independent_execution_receipts,
        test_native_question_card_parity, test_reply_cli_and_real_powershell_utf8, test_shared_http_contract_and_evidence,
        test_explicit_dotnet_runtime_contract, test_release_record_gate, test_installer_single_codex_entry)
    # Windows CI 默认 cp1252，打印中文失败信息会二次崩溃并掩盖真因。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    tests = [
        test_confirmation_contracts,
        test_independent_execution_receipts,
        test_native_question_card_parity,
        test_reply_cli_and_real_powershell_utf8,
        test_shared_http_contract_and_evidence,
        test_explicit_dotnet_runtime_contract,
        test_release_record_gate,
        test_installer_single_codex_entry,
        test_install_source_aliases_preserve_guards,
        test_credentials_redaction_preserves_raw_assertions,
        test_precise_contract_diagnostics_keep_strictness,
        test_validate_only_has_no_side_effects,
        test_overlapping_redaction_and_scope_identity,
        test_service_binding_changes_reject_old_results,
        test_benchmark_detects_full_workflow_regressions,
        test_preflight_paths_and_secret_exits,
        test_profile_retry_tracks_startup_files,
        test_project_requirement_checkpoint_gate,
        test_service_round_history_and_cleanup_scope,
        test_legacy_stage_rules_history,
        test_stdin_windows_encoding_and_check_ports_formats,
        test_git_bash_install_arguments,
        test_launch_profile_endpoints,
        test_dotnet_launch_options,
        test_dotnet_env_and_junction_guards,
        test_profile_auto_inject_and_auto_finish,
        test_temporary_file_ownership,
        test_post_residual_recheck,
        test_external_cleanup_and_post_rpc_cleanup,
        test_install_antigravity_sync_and_doctor,
        test_side_effects_authorization_guard,
        test_l2_tracked_and_ignored,
        test_draft_batch_preflight,
        test_draft_cleanup_conflicts,
        test_l1_handoff_review_scope,
        test_cancel_cleanup_tracking,
        test_service_evidence_coverage,
        test_business_finish_requires_results,
        test_service_verify_parse_config,
        test_service_verify_run_and_ports,
        test_request_deadline_and_chain,
        test_tree_and_incomplete_scan,
        test_service_crash_and_conflict,
        test_port_unknown_and_suite_timeout,
        test_optional_diagnostics_compatibility,
        test_service_verify_assertions_template_and_bridge,
        test_service_verify_init_profile,
        test_service_verify_encoding_and_python_env,
        test_service_verify_redact_strict_exit_and_unified_schema,
        test_http_suite_config_noproxy_extracted_cleanup_and_incremental_cleanup,
        test_evolve_draft_notice_and_merge,
        test_profile_multiple_hosts,
        test_profile_ports_and_start_defaults,
        test_http_malformed_structures,
        test_shadow_detection_compatibility,
        test_install_recovery_diagnostics,
        test_install_backup_folding_and_prune,
        test_http_extract_and_cleanup,
        test_http_base_suite_and_export,
        test_status_overview_and_profile,
        test_unsupported_state_version_rejected,
        test_lock_recovery,
        test_changed_verification,
        test_reauthorization,
        test_resume_and_escalate,
        test_batch_limits,
        test_review_risk,
        test_business_assertions,
        test_http_required_fields,
        test_compact_flow,
        test_non_git_flow_with_authorization_guard,
        test_l2_test_branch,
        test_non_git_change_detection,
        test_git_incremental_change_detection,
        test_git_clean_status_after_restore,
        test_git_untracked_delete_and_rule_modes,
        test_confirmed_baseline_deletion_repair,
        test_confirmed_baseline_deletion_guards,
        test_git_rename_detection,
        test_lite_storage,
        test_manifest_tamper_is_rejected,
        test_report_version_matches_skill,
        test_auto_transport_and_interrupted_delivery,
        test_curl_suite_and_report,
        test_http_suite_cross_origin_auth_and_env_redaction,
        test_http_suite_fixture_fix_reason_guards,
    ]
    failed = 0
    for test in tests:
        try:
            test()
            print(f"PASS {test.__name__}")
        except Exception as exc:
            failed += 1
            print(f"FAIL {test.__name__}: {exc}")
    if failed:
        raise SystemExit(1)
    print(f"PASS {len(tests)} tests")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
