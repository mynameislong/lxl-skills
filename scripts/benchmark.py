"""隔离性能基准：同负载计时，结果错误时禁止计入性能样本。"""
import argparse
import json
import math
import socket
import statistics
import sys
import tempfile
import threading
import time
import tracemalloc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import http_suite as http
import service_verify as service


def sample(n, operation):
    values = []
    for _ in range(n):
        start = time.perf_counter()
        operation()
        values.append((time.perf_counter() - start) * 1000)
    values.sort()
    return dict(median_ms=round(statistics.median(values), 3), p95_ms=round(values[math.ceil(n*.95)-1], 3))


def regressions(current, baseline, path=""):
    """显著退化报警线：中位数增 25%、p95 增 50%、Python 峰值增 10%；通过不代表零开销。"""
    failures = []
    for key, prior in baseline.items():
        name = f"{path}.{key}" if path else key
        actual = current.get(key)
        if isinstance(prior, dict):
            failures.extend(regressions(actual if isinstance(actual, dict) else {}, prior, name))
        elif key in ("median_ms", "p95_ms", "python_peak_bytes"):
            limit = prior * {"median_ms": 1.25, "p95_ms": 1.5, "python_peak_bytes": 1.1}[key]
            if type(actual) not in (int, float) or not math.isfinite(actual) or actual > limit:
                failures.append(f"{name}: {actual}，对照上限 {limit:.3f}")
    return failures


def workflow_sample(root, port, case, samples):
    """仅开发时使用。覆盖预检、真实启停、嵌套请求、签发与错误恢复。"""
    (root / "items.json").write_text('{"items":[{"orderNo":"SO-0142"}]}', encoding="utf8")
    suite = dict(task_id="flow", requirement_revision=1, base_url=f"http://127.0.0.1:{port}",
                 config_source="appsettings.json", report=".lxl-skills/deliveries/flow.md",
                 cases=[dict(case, id="order", path="/items.json")])
    spec = dict(cmd=[sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
                cwd=str(root), ports=[port], http_suite=dict(root=str(root), payload=dict(suite=suite)))
    path = root / "benchmark.json"
    args = argparse.Namespace(input=str(path), diagnostics=True)
    def run():
        result = service.op_run(args)
        if not result["passed"] or not result["ports_released"] or result["http_suite"]["result"]["passed"] != 1:
            raise RuntimeError(result["failures"])
    path.write_text(json.dumps(spec), encoding="utf8")
    normal = sample(samples, run)
    suite["incremental"] = True  # 故意缺少上一轮摘要
    path.write_text(json.dumps(spec), encoding="utf8")
    def reject():
        # 各样本是独立的无效计划，避免重复失败保护改变被测路径。
        suite["task_id"] = "invalid-" + str(time.perf_counter_ns())
        suite["report"] = ".lxl-skills/deliveries/" + suite["task_id"] + ".md"
        path.write_text(json.dumps(spec), encoding="utf8")
        try:
            service.op_run(args)
        except service.VerifyError as exc:
            if exc.code == "INVALID_REPORT":
                return
            raise
        raise RuntimeError("无效计划未在启动前拦截")
    return dict(normal=normal, invalid_plan=sample(samples, reject))


def contract_sample(root, samples):
    """按需测既有合法脱敏与真实 CLI 错误恢复；新凭据类型由回归测试验证。"""
    import subprocess
    from lxl_checkpoint import common, configuration, verification

    config = dict(Urls="http://127.0.0.1:8080", Password="benchmark-fake-pass",
                  features={f"feature{i}": "enabled" for i in range(50)})
    path = root / "contracts.json"
    path.write_text(json.dumps(config), encoding="utf8")
    text = json.dumps(config)
    def parse():
        for _ in range(100):
            masked = configuration.mask_value(configuration.read_jsonc(path))
            if masked["Password"] != "***" or masked["Urls"] != config["Urls"]:
                raise RuntimeError("配置脱敏结果不符")
    def redact():
        for _ in range(100):
            masked = common.redact_text(text)
            if config["Password"] in masked or "feature49" not in masked:
                raise RuntimeError("文本脱敏结果不符")
    expected = dict(status=200, text_contains=["ok"], not_null=["data.id"], json_equals={"ok": True})
    def valid():
        for _ in range(100):
            verification.validate_expected(expected, case_id="c1")
    suite = dict(base_url="http://127.0.0.1:1", config_source="appsettings.json",
                 report=".lxl-skills/deliveries/contracts.md", cases=[dict(
                     id="c1", acceptance_id="AC1", name="invalid", mode="read_only", method="GET", path="/items",
                     expected={"status": 200, "text_contains": "ok"})])
    invalid_path = root / "invalid-contract.json"
    invalid_path.write_text(json.dumps({"suite": suite}), encoding="utf8")
    def reject():
        run = subprocess.run([sys.executable, "-B", str(Path(http.__file__)), "--root", str(root),
                              "--input", str(invalid_path)], capture_output=True, check=False)
        result = json.loads(run.stdout)
        if run.returncode != 2 or result.get("ok") is not False or result.get("error", {}).get("code") != "INVALID_CASE":
            raise RuntimeError("无效断言未按原错误码拒绝")
    return dict(operations_per_sample=100, parse_config=sample(samples, parse),
                redact_json=sample(samples, redact), valid_expected=sample(samples, valid),
                invalid_cli=sample(samples, reject))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--gate", action="store_true")
    parser.add_argument("--baseline", help="同环境基准 JSON；逐项比较耗时与 Python 峰值，退化超限时失败")
    parser.add_argument("--workflow", action="store_true", help="另测完整服务验收与错误计划拦截")
    parser.add_argument("--contracts", action="store_true", help="另测配置脱敏、合法断言与真实 CLI 错误拒绝")
    n = (args := parser.parse_args()).samples
    if n < 1 or ((args.gate or args.baseline) and n < 20):
        parser.error("门槛模式至少采样 20 次")
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf8")) if args.baseline else None
    if args.baseline and (not isinstance(baseline, dict)
            or not {"chain", "ports", "curl", "python_peak_bytes"}.issubset(baseline)
            or baseline.get("samples", 0) < 20 or baseline.get("python") != sys.version.split()[0]
            or baseline.get("python_executable") != sys.executable or args.workflow != ("workflow" in baseline)
            or args.contracts != ("contracts" in baseline)):
        parser.error("对照须为同一 Python、相同 workflow/contracts 模式及至少 20 次采样的完整基准")
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        (root / "appsettings.json").write_text("{}")
        case = dict(name="订单号", acceptance_id="AC-01", method="GET", path="/items", mode="read_only",
                    expected={"status": 200, "json_equals": {"items.0.orderNo": "SO-0142"}})
        chain = [dict(case, id=f"c{i}", mode="dependent", extract={"id": "data.id"},
                      path="/items/{{c" + str(i-1) + ".id}}" if i else "/items",
                      depends_on=[f"c{i-1}"] if i else []) for i in range(2000)]
        suite = dict(task_id="orders", requirement_revision=1, base_url="http://127.0.0.1:8080",
                     report=".lxl-skills/deliveries/orders.md", config_source="appsettings.json", cases=chain, allow_large_suite=True)
        result = dict(samples=n, python=sys.version.split()[0], python_executable=sys.executable,
                      chain=sample(n, lambda: http.validate_suite(root, {"suite": suite})))
        sockets = [socket.socket() for _ in range(4)]
        try:
            for sock in sockets:
                sock.bind(("127.0.0.1", 0))
            ports = [sock.getsockname()[1] for sock in sockets]
        finally:
            for sock in sockets:
                sock.close()

        def probe():
            if not all(service.inspect_port(port)["released"] for port in ports):
                raise RuntimeError("空闲端口已被占用或无法核实")
        result["ports"] = sample(n, probe)
        body = json.dumps({"items": [{"orderNo": "SO-0142"}]*30000, "data": {"id": "ext-77"}}).encode()
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                payload = body if self.path == "/large" else b'{"items":[{"orderNo":"SO-0142"}]}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            suite.update(base_url=f"http://127.0.0.1:{server.server_port}", max_parallel=4,
                         cases=[dict(case, id=f"order{i}") for i in range(32)])
            def batch():
                out = http.execute(root, {"suite": suite}, diagnostics=True)
                if out["result"] != "passed" or out["passed"] != len(suite["cases"]):
                    raise RuntimeError(out)
                return out["diagnostics"]["transport"]
            suite["transport"] = "curl"
            result["curl"] = sample(n, batch)
            suite.update(task_id="large", report=".lxl-skills/deliveries/large.md",
                         cases=[dict(case, id="large", path="/large", extract={"id": "data.id"},
                                     expected={"status": 200, "json_equals": {"items.29999.orderNo": "SO-0142"}})])
            tracemalloc.start()
            try:
                batch()
                result["python_peak_bytes"] = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        if thread.is_alive() or not service.inspect_port(server.server_port)["released"]:
            raise RuntimeError("回环服务未完整回收")
        if args.workflow:
            result["workflow"] = workflow_sample(root, ports[0], case, n)
        if args.contracts:
            result["contracts"] = contract_sample(root, n)
        failures = regressions(result, baseline) if baseline is not None else []
        result["regressions"] = failures
        print(json.dumps(result))
        if failures:
            raise SystemExit(1)
        if args.gate and (result["chain"]["p95_ms"] >= 100 or result["ports"]["p95_ms"] >= 20):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
