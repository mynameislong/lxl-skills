"""一项任务一份当前验收记录；报告只展示，不能改变用例结论。"""
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from . import common

WAITING = "- 等待外层服务验收、清理及资源释放确认。"


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def location(project, task):
    folder = project / ".lxl-skills" / "evidence"
    if common.link(folder):
        common.bad("UNSAFE_PATH", "验收记录目录不能是链接")
    return folder / (digest(str(task).casefold()) + ".json")


def temporary_files(project, task, names, *, cleanup=False):
    """只识别本任务专属目录下显式登记的普通文件，绝不递归删除。"""
    if (not isinstance(task, str) or not common.TASK.fullmatch(task)
            or not isinstance(names, dict if cleanup else list)):
        common.bad("INVALID_INPUT", "临时证据须提供有效任务编号和文件清单")
    base = project / ".lxl-skills"
    folder = base / "evidence" / task
    if any(common.link(p) for p in (base, folder.parent, folder)):
        common.bad("UNSAFE_PATH", "临时证据不能经过链接")
    registered = {}
    for name in names:
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,150}[A-Za-z0-9_]", name):
            common.bad("UNSAFE_PATH", "临时证据仅接受任务目录内的文件名")
        path = folder / name
        if cleanup and not path.exists() and not common.link(path):
            continue
        sha = hashlib.sha256(common.read_regular(path, "UNSAFE_PATH")).hexdigest()
        if cleanup and sha != names[name]:
            common.bad("CLEANUP_PENDING", f"临时文件已变化，已保留：{name}")
        registered[name] = sha
    if cleanup:
        for name in registered:
            try:
                (folder / name).unlink(missing_ok=True)
            except OSError as exc:
                common.bad("CLEANUP_PENDING", f"临时文件清理失败，可按原输入重试：{exc}")
        common.remove_empty(folder)
        common.remove_empty(folder.parent)
    return registered


def load(project, task):
    path = location(project, task)
    if not common.link(path) and not path.exists():
        return None
    record = common.loads(common.read_regular(path, "INVALID_REPORT").decode("utf8"))
    if (not isinstance(record, dict) or record.get("schema") != 1 or record.get("task") != task
            or record.pop("checksum", None) != digest(record)):
        common.bad("INVALID_REPORT", "验收记录归属或摘要不匹配")
    return record


def write(project, record):
    path = location(project, record["task"])
    path.parent.mkdir(exist_ok=True)
    try:
        fd, tmp = tempfile.mkstemp(dir=path.parent)
    except FileNotFoundError:
        # 另一个任务刚结束，可能已移走空目录。
        path = location(project, record["task"])
        path.parent.mkdir(exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as stream:
            json.dump(dict(record, checksum=digest(record)), stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def binding(project, task):
    """让 L2 报告失效于任何新一轮审查，独立验收没有开发检查点。"""
    if not isinstance(task, str) or not common.TASK.fullmatch(task):
        return None
    folder = project / ".lxl-skills" / "state"
    if common.link(folder):
        common.bad("UNSAFE_PATH", "检查点目录不能是链接")
    path = folder / (task + ".md")
    if path.exists() or common.link(path):
        return hashlib.sha256(common.read_regular(path, "INVALID_STATE")).hexdigest()
    return None


def task_side_effects(project, task):
    """读取关联检查点显式声明的副作用授权；无检查点或未显式声明返回 None。"""
    if not isinstance(task, str) or not common.TASK.fullmatch(task):
        return None
    folder = project / ".lxl-skills" / "state"
    if common.link(folder):
        common.bad("UNSAFE_PATH", "检查点目录不能是链接")
    path = folder / (task + ".md")
    if not common.link(path) and not path.exists():
        return None
    text = common.read_regular(path, "INVALID_STATE").decode("utf8")
    if not text.startswith("---\n"):
        return None
    header = text[4:].partition("\n---\n")[0]
    try:
        data = common.loads(header)
    except common.StateError:
        return None
    scope = data.get("authorization_scope") if isinstance(data, dict) else None
    if isinstance(scope, dict) and isinstance(scope.get("side_effects"), list):
        return frozenset(scope["side_effects"])
    return None


def config_digest(project, source):
    from .manifest import digest_file
    result = digest_file(project, source)
    if not result:
        common.bad("INVALID_CONFIG", "配置文件不存在")
    return result


def require_latest(project, task, path, revision, request):
    record = load(project, task)
    if not record:
        return None
    if (not record.get("config_source") or record.get("config_sha256") !=
            config_digest(project, record["config_source"])):
        common.bad("INVALID_REPORT", "配置变化或缺少配置摘要，须全量重验")
    if record.get("service_required") and record.get("service_passed") is not True:
        common.bad("VERIFICATION_FAILED", "外层服务验收及清理尚未全部通过")
    if (record["report"] != path.relative_to(project).as_posix() or record["revision"] != revision
            or record["result"] != "passed" or record["pending"] or not path.is_file()
            or record["sha256"] != request.get("report_sha256")
            or record["binding"] != binding(project, task)):
        common.bad("INVALID_REPORT", "只允许交付当前检查点对应的最新完整通过轮次")
    return record


def incomplete_runs(project, task=None):
    """总览覆盖独立验收；PID 或锁存在都不足以授权清理，不自动删除标记。"""
    folder = project / ".lxl-skills" / "deliveries"
    if common.link(folder):
        common.bad("UNSAFE_PATH", "报告目录不能是链接")
    rows = []
    for marker in folder.glob(".suite-*.running"):
        row = {"marker": marker.name, "next_action": "核对进程、目标和写入归属，再按授权回查"}
        try:
            data = {}
            for line in common.read_regular(marker, "INVALID_REPORT").decode("utf8").splitlines():
                data.update(common.loads(line))
            row["results"] = data.get("results", {})
            row.update({k: data.get(k) for k in ("pid", "task", "report", "cases", "run", "phase", "cleanup")})
            row["state"] = "lock_present" if marker.with_suffix(".lock").exists() else "interrupted"
        except (common.StateError, OSError, ValueError, AttributeError):
            row["state"] = "unknown"
        rows.append(row)
    # 内层已完成时运行标记已移除，外层仍可能中断或清理失败。
    records = project / ".lxl-skills" / "evidence"
    if common.link(records):
        common.bad("UNSAFE_PATH", "验收记录目录不能是链接")
    pattern = digest(str(task).casefold()) if task else "?" * 64
    for path in records.glob(pattern + ".json"):
        try:
            data = common.loads(common.read_regular(path, "INVALID_REPORT").decode("utf8"))
            if not isinstance(data, dict) or not data.get("service_pending"):
                continue
            if path != location(project, data.get("task")) or data.pop("checksum", None) != digest(data):
                common.bad("INVALID_REPORT", "无效的服务验收记录")
            rows.append(dict(task=data["task"], report=data["report"], state="service_pending",
                             next_action="核对本轮清理与资源释放，按原任务重新验收"))
        except (common.StateError, OSError, ValueError, KeyError):
            rows.append(dict(state="unknown", marker=path.name, next_action="核实验收记录"))
    return rows


def finalize_service(project, suite, result, publish=None):
    """仅结束本次嵌套轮次；若已有下一轮，不得用迟到的旧结果覆盖。"""
    nested = (result.get("http_suite") or {}).get("result") or {}
    if not nested.get("report_sha256"):
        return
    path = project / nested["report"]
    task = suite.get("task_id") or path.stem
    with common.report_guard(project / ".lxl-skills" / "deliveries", task, path):
        record = load(project, task)
        if not record or record["sha256"] != nested["report_sha256"]:
            common.bad("STALE_GENERATION", "服务验收对应的批测轮次已变更")
        raw = common.read_regular(path, "INVALID_REPORT")
        if (not record.get("service_pending") or record["report"] != nested["report"]
                or hashlib.sha256(raw).hexdigest() != record["sha256"]
                or record["binding"] != binding(project, task)
                or record["config_sha256"] != config_digest(project, record["config_source"])):
            common.bad("STALE_GENERATION", "外层验收期间报告、检查点或配置已变化")
        passed = result["passed"] and nested["result"] == "passed"
        verdict = "passed" if passed else "failed"
        note = "- 外层验收、清理和资源释放已通过。" if passed else "- 外层验收未通过，请核实失败步骤和资源状态。"
        if result.get("data_cleanup") == "verified_zero":
            note += " cleanup_cmd 已核验残留为 0。"
        elif result.get("data_cleanup") == "pending":
            note += " cleanup_cmd 未确认零残留。"
        header, sep, body = raw.decode("utf8").partition("\n---\n")
        if not sep or "\nresult: pending\n" not in header or not body.endswith(WAITING + "\n"):
            common.bad("INVALID_REPORT", "缺少外层待确认标记")
        # 发布失败保留待核验状态，不能让旧摘要成为通过凭证。
        if passed and publish:
            exported = publish()
            nested["exported_suite"] = exported
            if exported is None:
                nested["export_skipped"] = "增量重验保留原套件，请另存或全量验收"
        header = header.replace("\nresult: pending\n", f"\nresult: {verdict}\n", 1)
        raw = (header + sep + body.removesuffix(WAITING + "\n") + note + "\n").encode("utf8")
        fd, name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)
        record.update(service_passed=passed, result=verdict, sha256=hashlib.sha256(raw).hexdigest(),
                      external_pending=result.get("data_cleanup") == "pending",
                      service_pending=not passed and (result.get("data_cleanup") == "pending"
                          or not result["process"]["exited"] or not result["ports_released"]
                          or bool(result.get("cleanup") and not result["cleanup"].get("ok"))))
        write(project, record)
        nested.update(report_sha256=record["sha256"], final_result=verdict)
