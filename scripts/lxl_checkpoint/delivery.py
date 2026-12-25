"""核实资源释放，签发并保留可核对归属的交付报告。"""
import hashlib
import os
import socket
import time
import uuid

from . import evidence
from .verification import pending_cleanup
from .common import TASK, bad, link, lock, read_regular, report_guard

REPORT_VERSION = "2.7.0"
REPORT_VERSIONS = ("2.6.1", "2.6.2", "2.6.7", "2.6.8", "2.6.9", "2.6.10", "2.6.11", "2.6.12", "2.6.13", "2.6.14", "2.6.15", "2.6.16", REPORT_VERSION)


def reconcile(request, goal=None):
    """自动执行的事实优先；不允许显式失败与手填成功同时进入交付。"""
    if "business_checks" in request or (goal == "business" and "service_verify" not in request
                                        and not request.get("report_sha256")):
        checks = request.get("business_checks")
        if not isinstance(checks, list) or not checks or any(
                not isinstance(row, dict) or row.get("passed") is not True
                or not isinstance(row.get("actual"), str) or not row["actual"].strip() for row in checks):
            bad("COVERAGE_MISSING", "缺少已通过的业务检查及实际结果")
    if "service_verify" not in request:
        if goal == "probe":
            bad("COVERAGE_MISSING", "纯启服任务缺少服务执行结果")
        return request
    sv = request["service_verify"]
    if not isinstance(sv, dict) or sv.get("passed") is not True or sv.get("failures"):
        bad("VERIFICATION_FAILED", "服务验收未通过，保留检查点")
    proc = sv.get("process")
    if (not isinstance(proc, dict) or proc.get("exited") is not True or sv.get("ports_released") is not True
            or proc.get("stop_method") in ("already_exited", "unconfirmed") or not isinstance(proc.get("ports"), list)
            or any(r.get("released") is not True for r in sv.get("ports_final", []))):
        bad("CLEANUP_PENDING", "进程或端口证据不完整")
    if any(sv.get(k) is not None and (not isinstance(sv[k], dict) or sv[k].get("ok") is not True
                                    or sv[k].get("exit_code") != 0) for k in ("setup", "cleanup", "verify_cmd")):
        bad("VERIFICATION_FAILED", "辅助命令未通过")
    cases = sv.get("cases", [])
    if not isinstance(cases, list) or any(not isinstance(r, dict) or r.get("passed") is not True for r in cases):
        bad("VERIFICATION_FAILED", "存在失败的业务用例")
    facts = dict(cleanup="passed", processes="exited", ports=proc["ports"])
    nested = sv.get("http_suite")
    if nested is not None:
        result = nested.get("result") if isinstance(nested, dict) else None
        # 默认精简报告会省略成功用例明细，核对汇总数及最新报告摘要。
        if (not isinstance(result, dict) or nested.get("ok") is not True
                or result.get("result") != "passed" or result.get("cleanup_pending")
                or type(result.get("passed")) is not int or result["passed"] < 1
                or result.get("failed") != 0 or result.get("skipped") != 0
                or not result.get("report_sha256")):
            bad("VERIFICATION_FAILED", "嵌套验收缺失或未通过")
        facts["report_sha256"] = result["report_sha256"]
    if not cases and nested is None and sv.get("verify_cmd") is None:
        if proc.get("tcp_ready_s") is None or (goal != "probe" and not request.get("business_checks")):
            bad("COVERAGE_MISSING", "仅有服务启停证据，缺少业务用例、批测或验证命令")
    for key, value in facts.items():
        if key in request and request[key] != value:
            bad("EVIDENCE_CONFLICT", f"{key} 与服务证据不符")
    return {**request, **facts}


def check_cleanup(request):
    """由启动者核实进程退出，额外检查本机测试端口能否重新绑定。"""
    ports = request.get("ports")
    if request.get("cleanup") != "passed" or not isinstance(ports, list):
        bad("CLEANUP_PENDING", "缺少资源清理结果或端口清单")
    if request.get("processes") not in ("exited", "none") or (ports and request["processes"] != "exited"):
        bad("CLEANUP_PENDING", "测试进程退出情况未核实")
    for port in ports:
        if type(port) is not int or not 1 <= port <= 65535:
            bad("INVALID_INPUT", "测试端口无效")
        families = [socket.AF_INET, socket.AF_INET6] if socket.has_ipv6 else [socket.AF_INET]
        for family in families:
            # 进程退出后，系统可能仍在回收 TCP 连接。
            deadline = time.monotonic() + 3
            while True:
                try:
                    with socket.socket(family) as probe:
                        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                        probe.bind(("", port))
                        probe.listen()
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        bad("CLEANUP_PENDING", f"端口 {port} 释放未确认，{exc}")
                    time.sleep(0.1)


def prune_reports(folder, current):
    # 只清理工具签发且内容未被编辑的成功报告。
    owned = []
    for path in folder.glob("*.md"):
        if path == current or not TASK.fullmatch(path.stem) or link(path) or not path.is_file():
            continue
        raw = path.read_bytes()
        marker, _, body = raw.partition(b"\n")
        digest = hashlib.sha256(body).hexdigest()
        markers = {
            f"<!-- lxl-{version} {path.stem} {digest} -->".encode()
            for version in REPORT_VERSIONS
        }
        if marker in markers and not (folder.parent / "state" / path.name).exists():
            owned.append((path.stat().st_mtime_ns, path, hashlib.sha256(raw).digest()))
    for _, path, digest in sorted(owned)[:-9]:
        if not link(path) and hashlib.sha256(path.read_bytes()).digest() == digest:
            path.unlink()


def deliver(project, data, request):
    task = data["task_id"]
    folder = project / ".lxl-skills" / "deliveries"
    if link(folder):
        bad("UNSAFE_PATH", "交付目录必须是普通目录")
    folder.mkdir(exist_ok=True)
    path = folder / f"{task}.md"
    with report_guard(folder, task, path), lock(folder, "retention"):
        latest = evidence.require_latest(project, task, path, data["requirement_revision"], request)
        if request.get("report_sha256") and not path.is_file():
            bad("INVALID_REPORT", "缺少与摘要对应的验收报告")
        report = request.get("report")
        # 报告已写入但状态删除失败时，只续办同一次交付。
        receipt = f"<!-- delivery {data['delivery_id']} {data['requirement_revision']} {data['generation']} {data['manifest_meta']['current']['sha256']} -->\n"
        if path.exists() or link(path):
            raw = read_regular(path, "INVALID_REPORT")
            first, _, saved = raw.partition(b"\n")
            retry_markers = {
                f"<!-- lxl-{version} {task} {hashlib.sha256(saved).hexdigest()} -->".encode()
                for version in REPORT_VERSIONS
            }
            if (data.get("delivery_id") and saved.endswith(receipt.encode()) and
                    first in retry_markers):
                prune_reports(folder, path)
                return str(path)
            header = (f"---\nartifact: test_report\ntask_id: {task}\n"
                      f"requirement_revision: {data['requirement_revision']}\nresult: passed\n")
            if not raw.startswith(header.encode()) or request.get("report_sha256") != hashlib.sha256(raw).hexdigest():
                bad("INVALID_REPORT",
                    "请核实测试报告的归属、通过结果与摘要（同名报告已存在时须由 http_suite.py 生成且传 report_sha256；否则勿提前手写交付文件，直接传 report）")
            if not latest and b"verification_run: " in raw.partition(b"\n---\n")[0]:
                bad("INVALID_REPORT", "缺少当前验收记录")
            report = raw.decode("utf-8")
            try:
                outstanding = pending_cleanup(report)
            except ValueError:
                bad("INVALID_REPORT", "清理记录无法核实")
            if outstanding:
                bad("CLEANUP_PENDING", "存在尚未核实的历史清理项")
        if not isinstance(report, str) or not report.strip():
            bad("INVALID_REPORT", "缺少综合报告（请传非空 report 字符串，或对已生成的 http_suite.py 报告传 report_sha256）")
        rows = [f"- {r['from'] or '授权'} · {r.get('review_mode') or ''} {r['summary']}" for r in data["stage_evidence"]]
        rows.extend(f"- 业务实测 · {row['actual']}" for row in request.get("business_checks", []))
        body = (report.rstrip() + "\n\n## 交付记录\n\n" + "\n".join(rows)
                + f"\n- 测试进程 {request['processes']}，已核实端口 {request['ports']}\n").encode()
        body += receipt.encode()
        marker = f"<!-- lxl-{REPORT_VERSION} {task} {hashlib.sha256(body).hexdigest()} -->\n"
        temp = folder / f".{uuid.uuid4().hex}.tmp"
        try:
            temp.write_bytes(marker.encode() + body)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
        prune_reports(folder, path)
    return str(path)
