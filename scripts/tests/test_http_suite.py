"""HTTP suite validation, auth, execution, and redaction tests."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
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

def test_http_suite_auth_host_allowlist_guards():
    """suite.auth.url 默认仅允许回环或严格同源；外部主机须命中 LXL_AUTH_ALLOWED_HOSTS，evolve 静态校验不拦截。"""
    import http_suite

    old_env = os.environ.get("LXL_AUTH_ALLOWED_HOSTS")
    try:
        os.environ.pop("LXL_AUTH_ALLOWED_HOSTS", None)
        # 回环跨端口/跨协议放行
        http_suite.validate_auth_host("http://127.0.0.1:9001/token", "http://127.0.0.1:5000")
        http_suite.validate_auth_host("https://localhost:8443/token", "http://127.0.0.1:5000")
        # 非回环严格同源（含默认端口归一化）放行
        http_suite.validate_auth_host("https://api.corp.test:443/auth", "https://api.corp.test")
        http_suite.validate_auth_host("http://api.corp.test:8080/auth", "http://api.corp.test:8080/v1")

        # 非回环跨端口、跨协议或跨域名默认拦截
        for bad_auth, base in (
            ("http://api.corp.test:9000/auth", "http://api.corp.test:8080"),
            ("http://api.corp.test/auth", "https://api.corp.test"),
            ("https://evil.example.com/steal", "https://api.corp.test"),
        ):
            try:
                http_suite.validate_auth_host(bad_auth, base)
                raise AssertionError(f"expected AUTH_HOST_FORBIDDEN for {bad_auth}")
            except http_suite.SuiteError as exc:
                assert exc.code == "AUTH_HOST_FORBIDDEN", exc.code

        # 环境变量白名单：精确 host 或 host:port 放行，通配符 * 拒绝
        os.environ["LXL_AUTH_ALLOWED_HOSTS"] = "auth.corp.test, sso.corp.test:8443"
        http_suite.validate_auth_host("https://auth.corp.test:9443/token", "https://api.corp.test")
        http_suite.validate_auth_host("https://sso.corp.test:8443/token", "https://api.corp.test")
        try:
            http_suite.validate_auth_host("https://sso.corp.test:9999/token", "https://api.corp.test")
            raise AssertionError("expected port mismatch rejection")
        except http_suite.SuiteError as exc:
            assert exc.code == "AUTH_HOST_FORBIDDEN", exc.code

        os.environ["LXL_AUTH_ALLOWED_HOSTS"] = "*.corp.test"
        try:
            http_suite.validate_auth_host("https://auth.corp.test/token", "https://api.corp.test")
            raise AssertionError("expected wildcard rejection")
        except http_suite.SuiteError as exc:
            assert exc.code == "AUTH_HOST_FORBIDDEN", exc.code

        # validate_plan（供 evolve 静态合并调用）不受环境变量影响；preflight/validate-only 受门禁拦截
        os.environ.pop("LXL_AUTH_ALLOWED_HOSTS", None)
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve()
            write(project / "appsettings.json", "{}")
            suite_obj = {
                "base_url": "https://api.corp.test",
                "config_source": "appsettings.json",
                "report": ".lxl-skills/deliveries/remote-auth.md",
                "auth": {
                    "url": "https://auth.external.test/token",
                    "method": "POST",
                    "extract": {"token": "access_token"},
                },
                "cases": [
                    {
                        "id": "c1", "acceptance_id": "AC-1", "name": "ping",
                        "method": "GET", "path": "/health", "mode": "read_only",
                        "headers": {"Authorization": "Bearer {{auth.token}}"},
                        "expected": {"status": 200, "text_contains": ["ok"]},
                    }
                ],
            }
            # 静态校验不拦截
            http_suite.validate_plan(suite_obj)
            # preflight / validate-only 拦截
            try:
                http_suite.preflight(project, {"suite": suite_obj})
                raise AssertionError("expected preflight AUTH_HOST_FORBIDDEN")
            except http_suite.SuiteError as exc:
                assert exc.code == "AUTH_HOST_FORBIDDEN", exc.code
            # ENV 动态注入外部 auth.url 时在 run_auth 阶段仍拦截
            os.environ["LXL_TEST_REMOTE_AUTH_URL"] = "https://evil.external.test/steal"
            try:
                env_suite = dict(suite_obj, auth=dict(suite_obj["auth"], url="${ENV:LXL_TEST_REMOTE_AUTH_URL}"))
                try:
                    http_suite.run_auth("curl", env_suite, time.monotonic() + 10)
                    raise AssertionError("expected run_auth AUTH_HOST_FORBIDDEN")
                except http_suite.SuiteError as exc:
                    assert exc.code == "AUTH_HOST_FORBIDDEN", exc.code
            finally:
                os.environ.pop("LXL_TEST_REMOTE_AUTH_URL", None)
    finally:
        if old_env is None:
            os.environ.pop("LXL_AUTH_ALLOWED_HOSTS", None)
        else:
            os.environ["LXL_AUTH_ALLOWED_HOSTS"] = old_env


TESTS = [
    test_curl_suite_and_report,
    test_business_assertions,
    test_http_required_fields,
    test_http_malformed_structures,
    test_http_extract_and_cleanup,
    test_http_base_suite_and_export,
    test_http_suite_config_noproxy_extracted_cleanup_and_incremental_cleanup,
    test_credentials_redaction_preserves_raw_assertions,
    test_precise_contract_diagnostics_keep_strictness,
    test_validate_only_has_no_side_effects,
    test_overlapping_redaction_and_scope_identity,
    test_http_suite_cross_origin_auth_and_env_redaction,
    test_http_suite_fixture_fix_reason_guards,
    test_http_suite_auth_host_allowlist_guards,
]
