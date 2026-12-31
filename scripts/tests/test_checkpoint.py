"""Checkpoint state machine, manifest, delivery, and evolve tests."""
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

from tests.helpers import (
    HTTP_SCRIPT,
    SCRIPT,
    SCRIPTS_DIR,
    SERVICE_SCRIPT,
    advance_to_review,
    checkpoint,
    file_implementation,
    finish_artifact,
    fixture_confirmation,
    fixture_request,
    init_task,
    run_git,
    service_verify,
    transition,
    write,
)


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
    version = (SCRIPTS_DIR.parent / "SKILL.md").read_text(
        encoding="utf8").split('version: "', 1)[1].split('"', 1)[0]
    assert cp.REPORT_VERSION == version.split("-", 1)[0], (cp.REPORT_VERSION, version)
    root = SCRIPT.resolve().parents[1]
    changes = (root / "CHANGELOG.md").read_text(encoding="utf8").splitlines()
    latest = next(line for line in changes if line.startswith("| ") and line[2:3].isdigit())
    assert latest.split("|")[1].strip() == version, (latest, version)
    package = set((root / "scripts/package.txt").read_text(encoding="utf8").splitlines())
    for module in (root / "scripts/lxl_checkpoint").glob("*.py"):
        assert module.relative_to(root).as_posix() in package, module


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

TESTS = [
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
    test_legacy_stage_rules_history,
    test_manifest_tamper_is_rejected,
    test_auto_transport_and_interrupted_delivery,
    test_review_risk,
    test_resume_and_escalate,
    test_lock_recovery,
    test_changed_verification,
    test_reauthorization,
    test_batch_limits,
    test_compact_flow,
    test_report_version_matches_skill,
    test_status_overview_and_profile,
    test_unsupported_state_version_rejected,
    test_evolve_draft_notice_and_merge,
    test_l1_handoff_review_scope,
    test_cancel_cleanup_tracking,
    test_business_finish_requires_results,
    test_l2_tracked_and_ignored,
    test_draft_batch_preflight,
    test_draft_cleanup_conflicts,
    test_side_effects_authorization_guard,
    test_project_requirement_checkpoint_gate,
    test_benchmark_detects_full_workflow_regressions,
]
