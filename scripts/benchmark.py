"""隔离性能基准：同负载计时，结果错误时禁止计入性能样本。"""
import argparse
import json
import math
import socket
import statistics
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--gate", action="store_true")
    n = (args := parser.parse_args()).samples
    if n < 1 or (args.gate and n < 20):
        parser.error("门槛模式至少采样 20 次")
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
        result = dict(samples=n, chain=sample(n, lambda: http.validate_suite(root, {"suite": suite})))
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
            for mode in ("curl", "auto"):
                suite["transport"] = mode
                result[mode] = sample(n, batch)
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
        print(json.dumps(result))
        if args.gate and (result["chain"]["p95_ms"] >= 100 or result["ports"]["p95_ms"] >= 20):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
