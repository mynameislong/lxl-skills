"""核实资源释放，签发并保留可核对归属的交付报告。"""
import hashlib
import json
import os
import socket
import time
import uuid

from . import evidence, verification
from .common import bad, link, read_regular, redact_text, remove_empty, report_guard
from .flow import allowed_side_effects, nonempty

REPORT_VERSION = "3.1.0"
REPORT_VERSIONS = ("2.8.2", "3.0.0", "3.0.1", REPORT_VERSION)


def reconcile(request, goal=None, scope=None):
    """自动执行的事实优先；不允许显式失败与手填成功同时进入交付。"""
    allowed = allowed_side_effects(scope)
    if "business_checks" in request or (goal == "business" and "service_verify" not in request
                                        and not request.get("report_sha256")):
        checks = request.get("business_checks")
        if not isinstance(checks, list) or not checks or any(
                not isinstance(row, dict) or row.get("passed") is not True
                or not isinstance(row.get("actual"), str) or not row["actual"].strip() for row in checks):
            bad("COVERAGE_MISSING", "business_checks 缺少已通过的业务检查及实际结果；"
                "每项须有 acceptance_id、expected、actual、source、passed:true，复用已有实测证据")
    if "service_verify" not in request:
        if goal == "probe":
            bad("COVERAGE_MISSING", "纯启服任务缺少服务执行结果")
        if (request.get("processes") == "exited" or request.get("ports")) and "service_start" not in allowed:
            bad("AUTHORIZATION_SCOPE_VIOLATION", "当前任务未授权启动服务")
        return request
    if "service_start" not in allowed:
        bad("AUTHORIZATION_SCOPE_VIOLATION", "当前任务未授权启动服务")
    sv = request["service_verify"]
    if not isinstance(sv, dict) or sv.get("passed") is not True or sv.get("failures"):
        bad("VERIFICATION_FAILED", "服务验收未通过，保留检查点")
    if any(row.get("status") != "verified_zero" for row in sv.get("cleanup_scope", [])):
        bad("CLEANUP_PENDING", "仍有未核实的外部或本地清理范围")
    proc = sv.get("process")
    final = sv.get("ports_final")
    if (not isinstance(proc, dict) or proc.get("exited") is not True or sv.get("ports_released") is not True
            or not nonempty(proc.get("stop_method")) or proc["stop_method"] in ("already_exited", "unconfirmed")
            or not isinstance(proc.get("ports"), list) or not proc["ports"] or not isinstance(final, list)
            or any(type(p) is not int for p in proc["ports"])
            or any(not isinstance(r, dict) or r.get("released") is not True or type(r.get("port")) is not int for r in final)
            or sorted(proc["ports"]) != sorted(r["port"] for r in final)):
        bad("CLEANUP_PENDING", "进程或端口证据不完整")
    if goal == "probe" and (type(proc.get("tcp_ready_s")) not in (float, int) or proc["tcp_ready_s"] < 0):
        bad("COVERAGE_MISSING", "缺少成功的探活记录")
    if sv.get("data_writes") is True or sv.get("data_cleanup", "none") != "none":
        if "db_write" not in allowed:
            bad("AUTHORIZATION_SCOPE_VIOLATION", "当前任务未授权写入测试数据")
        cleanup = sv.get("cleanup")
        if (sv.get("data_cleanup") != "verified_zero" or not isinstance(cleanup, dict)
                or type(cleanup.get("remaining")) is not int or cleanup["remaining"] != 0):
            bad("CLEANUP_PENDING", "测试数据未核实零残留")
    for name in ("setup", "cleanup", "verify_cmd"):
        command = sv.get(name)
        if command is not None and (not isinstance(command, dict) or command.get("ok") is not True
                                    or type(command.get("exit_code")) is not int or command["exit_code"] != 0):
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
                or result.get("result") != "passed" or result.get("final_result", "passed") != "passed"
                or result.get("cleanup_pending")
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
                        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                        elif os.name != "nt":
                            # 同 service_verify：TIME_WAIT 不是监听残留，真监听仍绑不上。
                            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                        probe.bind(("", port))
                        probe.listen()
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        bad("CLEANUP_PENDING", f"端口 {port} 释放未确认，{exc}")
                    time.sleep(0.1)


def coverage(data, request, latest):
    if not data.get("evidence_version"):
        return []
    goal = data["verification_goal"]
    service = request.get("service_verify", {})
    if goal == "probe":
        return [f"- TCP 探活成功 · {service['process']['tcp_ready_s']} 秒"]
    if goal == "artifact":
        if not data["changed_files"]:
            bad("COVERAGE_MISSING", "文件交付未发现相对基线的实际变更")
        entries = data["manifest_meta"]["current"]["entries"]
        return [f"- 文件 · {name} · {entries.get(name, '已删除')}" for name in data["changed_files"]]
    if request.get("report_sha256") and not latest:
        bad("INVALID_REPORT", "未找到可核对的业务验收记录")
    covered = {r.get("acceptance_id") for r in (latest or {}).get("rows", []) if r["result"] == "passed"}
    rows = []
    for row in service.get("cases", []):
        key = row.get("acceptance_id")
        if (not nonempty(key) or not nonempty(row.get("id")) or type(row.get("status")) is not int
                or not 100 <= row["status"] <= 599 or row.get("errors") != []):
            bad("COVERAGE_MISSING", "服务用例缺少验收编号或实际执行结果")
        covered.add(key)
        rows.append(f"- {key} · 服务用例 {row['id']} · HTTP {row['status']} · 断言通过")
    for row in request.get("business_checks", []):
        if not all(nonempty(row.get(k)) for k in ("acceptance_id", "expected", "source")):
            bad("COVERAGE_MISSING", "业务检查须列明验收编号、预期、实测和来源")
        covered.add(row["acceptance_id"])
    missing = set(data["acceptance_ids"]) - covered
    if missing:
        bad("COVERAGE_MISSING", f"缺少通过证据的验收项 {sorted(missing)}；"
            "HTTP 用例用 acceptance_id 对应，非 HTTP 项（含清理）提交 business_checks："
            "acceptance_id、expected、actual、source、passed:true；仅补交已有实测证据时无需重跑服务")
    return rows


def cleanup_evidence(project, task, record, request, service_record=None):
    # 锁内已读取的缓存是清单依据，手填清理字段不能丢掉历史登记。
    registered = (service_record["result"] if service_record else request.get("service_verify", {})).get("temporary_evidence")
    if registered is not None:
        if not isinstance(registered, dict) or registered.get("task") != task:
            bad("CLEANUP_PENDING", "临时证据不属于本任务")
        evidence.temporary_files(project, task, registered.get("files"), cleanup=True)
    evidence.clear_service(project, task)
    if record:
        path = evidence.location(project, task)
        try:
            path.unlink()
        except OSError as exc:
            bad("CLEANUP_PENDING", f"报告已签发，保留状态供重试清理：{exc}")
        remove_empty(path.parent)


def _merge_report(base, extra):
    """将 finish 传入的综合正文脱敏后合并进 http_suite 报告，避免静默丢失。"""
    if not extra or not extra.strip():
        return base
    body = redact_text(extra.strip())
    head, _, rest = body.partition("\n")
    if head.startswith("# "):
        body = rest.strip() if head[2:].strip().startswith(("综合报告", "综合交付报告")) else f"#{head}\n{rest}".strip()
    if not body:
        return base
    fm, sep, content = base.partition("\n---\n")
    if not sep:
        return base.rstrip() + "\n\n" + body + "\n"
    marker = "\n# 综合交付报告\n"
    i = content.find(marker)
    j = content.find("\n## 测试结果\n\n- 配置来源：", i + len(marker)) if i != -1 else -1
    if j == -1 and i != -1:
        j = content.find("\n## 测试结果\n", i + len(marker))
    if i == -1 or j == -1:
        return base.rstrip() + "\n\n" + body + "\n"
    mid = content[i + len(marker):j].strip()
    merged = mid if body == mid else (f"{mid}\n\n{body}" if mid else body)
    return fm + sep + content[:i + len(marker)] + "\n" + merged + "\n" + content[j:]


def _render_service_cases(cases):
    """未走 http_suite 时，将 service_verify 顶层 cases 脱敏并渲染为交付报告的测试结果节。"""
    if not cases:
        return ""
    lines = ["## 测试结果", "", f"- 通过：{len(cases)}，失败：0（来源：`service_verify` 顶层 cases）", ""]
    for row in cases:
        preview = row.get("body_preview")
        legacy_response = redact_text(preview).replace("`", "'") if isinstance(preview, str) else ""
        verification.render_case_details(lines, dict(row, case_id=row.get("case_id", row.get("id", "")),
            name=row.get("name", ""), result="passed" if row.get("passed") else "failed",
            command=row.get("command", f"{row.get('method', '')} {redact_text(str(row.get('url', '')))}"),
            response=row.get("response", legacy_response)))
    return "\n".join(lines)


def deliver(project, data, request):
    with evidence.service_guard(project, data["task_id"]):
        return _deliver_locked(project, data, request)


def _deliver_locked(project, data, request):
    task = data["task_id"]
    mandatory_rows = verification.check_requirements(data.get("project_requirements", []), request.get("project_checks", []))
    service_record = evidence.load_service(project, task)
    if service_record:
        saved_service = service_record["result"]
        supplied_id = request.get("service_verify", {}).get("execution", {}).get("id")
        if supplied_id and supplied_id != saved_service.get("execution", {}).get("id"):
            bad("STALE_GENERATION", "服务轮次已更新，请使用最新执行结果")
        if any(r.get("status") != "verified_zero" for r in saved_service.get("cleanup_scope", [])):
            bad("CLEANUP_PENDING", "历史登记的清理范围尚未核实，不能用手填成功覆盖")
        if saved_service.get("passed") is not True or service_record.get("binding") != evidence.binding(project, task):
            history = service_record.get("history", [])
            since_pass = history[max((i for i, r in enumerate(history) if r.get("passed")), default=-1) + 1:]
            if not (data.get("verification_goal") == "artifact" and "service_verify" not in request
                    and not saved_service.get("cleanup_scope")
                    and not any(r.get("process", {}).get("started_at") for r in since_pass)):
                bad("VERIFICATION_FAILED", "最新服务轮次未通过或已失效，请重新验收")
    folder = project / ".lxl-skills" / "deliveries"
    if link(folder):
        bad("UNSAFE_PATH", "交付目录必须是普通目录")
    folder.mkdir(exist_ok=True)
    path = folder / f"{task}.md"
    with report_guard(folder, task, path):
        if request.get("report_sha256") and not path.is_file():
            bad("INVALID_REPORT", "缺少与摘要对应的验收报告")
        narrative = request.get("report")
        if narrative is not None and not isinstance(narrative, str):
            bad("INVALID_REPORT", "report 必须是字符串")
        report = narrative
        # 报告已写入但状态删除失败时，只续办同一次交付。
        receipt = f"<!-- delivery {data['delivery_id']} {data['requirement_revision']} {data['generation']} {data['manifest_meta']['current']['sha256']} -->\n"
        raw = None
        if path.exists() or link(path):
            raw = read_regular(path, "INVALID_REPORT")
            first, _, saved = raw.partition(b"\n")
            saved_sha = hashlib.sha256(saved).hexdigest()
            retry_markers = {
                f"<!-- lxl-{version} {task} {saved_sha} -->".encode()
                for version in REPORT_VERSIONS
            }
            if (data.get("delivery_id") and saved.endswith(receipt.encode()) and
                    first in retry_markers):
                remaining = evidence.load(project, task)
                if remaining and (remaining.get("sha256") != request.get("report_sha256")
                                  or remaining.get("pending") or remaining.get("result") != "passed"
                                  or remaining.get("revision") != data["requirement_revision"]
                                  or remaining.get("report") != path.relative_to(project).as_posix()):
                    bad("INVALID_REPORT", "重试清理时验收记录不匹配")
                cleanup_evidence(project, task, remaining, request, service_record)
                return str(path)
        latest = evidence.require_latest(project, task, path, data["requirement_revision"], request)
        if (latest and latest.get("has_writes")
                and "db_write" not in allowed_side_effects(data.get("authorization_scope"))):
            bad("AUTHORIZATION_SCOPE_VIOLATION", "当前任务未授权写入测试数据")
        if raw is not None:
            header = (f"---\nartifact: test_report\ntask_id: {task}\n"
                      f"requirement_revision: {data['requirement_revision']}\nresult: passed\n")
            if not raw.startswith(header.encode()) or request.get("report_sha256") != hashlib.sha256(raw).hexdigest():
                bad("INVALID_REPORT",
                    "请核实测试报告的归属、通过结果与摘要（同名报告已存在时须由 http_suite.py 生成且传 report_sha256；否则勿提前手写交付文件，直接传 report）")
            if not latest:
                bad("INVALID_REPORT", "缺少当前验收记录")
            if latest.get("pending"):
                bad("CLEANUP_PENDING", "存在尚未核实的历史清理项")
            report = _merge_report(raw.decode("utf-8"), narrative)
        elif isinstance(report, str) and report.strip():
            report = redact_text(report.strip())
            cases_md = _render_service_cases((request.get("service_verify") or {}).get("cases"))
            if cases_md and "\n## 测试结果" not in f"\n{report}":
                report = f"{report}\n\n{cases_md}"
        if not isinstance(report, str) or not report.strip():
            bad("INVALID_REPORT", "缺少综合报告（请传非空 report 字符串，或对已生成的 http_suite.py 报告传 report_sha256）")
        rows = [f"- {r['from'] or '授权'} · {r.get('review_mode') or ''} {r['summary']}" for r in data["stage_evidence"]]
        rows.extend(mandatory_rows)
        confirmations = [(data["requirement_revision"], data.get("confirmation"))]
        confirmations.extend((row["requirement_revision"] - 1, row.get("prior_authorization", {}).get("confirmation"))
                             for row in data["stage_evidence"] if row.get("prior_authorization"))
        for revision, confirmation in confirmations:
            if confirmation:
                rows.append(f"- 需求版本 {revision} 决定与授权：" + json.dumps(confirmation, ensure_ascii=False))
        if service_record:
            rows.append("\n### 服务执行历史\n")
            for index, run in enumerate(service_record.get("history", []), 1):
                execution = run.get("execution", {})
                verdict = "通过" if run.get("passed") else "失败"
                rows.append(f"- 第 {index} 轮 · {execution.get('at', '')} · {execution.get('id', '')} · {verdict}")
                if execution.get("retry_note"):
                    rows.append(f"  - 补救：{execution['retry_note']}")
                if run.get("failures"):
                    rows.append("  - 原因：" + "；".join(run["failures"]))
                rows.append(f"  - 数据清理 {run.get('data_cleanup', 'none')}；端口释放 {run.get('ports_released', False)}")
            for scope in saved_service.get("cleanup_scope", []):
                rows.append(f"- 清理范围 {scope['id']} · {scope['target']} · {scope['status']} · {scope.get('source', '')}")
        rows.extend(coverage(data, request, latest))
        for row in data["stage_evidence"]:
            if row.get("executor"):
                rows.append(f"- {row['from']} · {row['executor']} · {row['source']}")
            if row.get("execution"):
                rows.append("  - 独立执行凭证：" + json.dumps(row["execution"], ensure_ascii=False))
            if row.get("approval_record"):
                rows.append("  - 本阶段降级授权：" + json.dumps(row["approval_record"], ensure_ascii=False))
            if row.get("build"):
                build = row["build"]
                rows.append("- 构建 · " + (build.get("not_applicable") or f"{build['command']} · 退出码 0 · 0 错误"))
        for row in request.get("business_checks", []):
            rows.append(f"- {row.get('acceptance_id', '业务实测')} · {row.get('source', '')} · "
                        f"预期 {row.get('expected', '')} · 实测 {row['actual']}")
        if request.get("service_verify", {}).get("data_cleanup") == "verified_zero":
            rows.append("- 清理命令在其声明的回查范围内核实数据残留为 0；未声明的外部副作用未验证")
        rows = [redact_text(row) for row in rows]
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
        cleanup_evidence(project, task, latest, request, service_record)
    return str(path)
