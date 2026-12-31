"""阶段规则、授权边界及历史一致性校验。"""
from __future__ import annotations

import hashlib
import stat
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any

from .common import bad, is_link, relative, timestamp
from .manifest import changed, inline_manifest
from .interaction import validate_confirmation
from . import schemas

SKILL_ROOT = Path(__file__).resolve().parents[2]
STAGES = {"authorized", "requirement_reviewing", "awaiting_confirmation", "implementing",
          "reviewing", "test_preparation", "test_reviewing", "verifying", "blocked",
          "completed", "cancelled"}
TERMINAL = {"completed", "cancelled"}
FLOW = {("authorized", "requirement_reviewing"): "passed",
        ("requirement_reviewing", "implementing"): "passed",
        ("requirement_reviewing", "awaiting_confirmation"): "needs_confirmation",
        ("awaiting_confirmation", "requirement_reviewing"): "confirmed",
        ("implementing", "reviewing"): "passed",
        ("reviewing", "implementing"): "repair_required",
        ("reviewing", "test_preparation"): "passed",
        ("reviewing", "verifying"): "passed",
        ("test_preparation", "implementing"): "repair_required",
        ("test_preparation", "test_reviewing"): "passed",
        ("test_reviewing", "implementing"): "repair_required",
        ("test_reviewing", "verifying"): "passed",
        ("verifying", "implementing"): "repair_required",
        ("verifying", "completed"): "passed"}
# 已开工后发现范围变化时保留原基线，先冻结本轮已获授权的变更。
RECONFIRM_STAGES = {"implementing", "reviewing", "test_preparation", "test_reviewing", "verifying"}
for stage in RECONFIRM_STAGES:
    FLOW[stage, "awaiting_confirmation"] = "needs_confirmation"
REQUIRED_RULES = {
    "requirement_reviewing": {"references/intake.md", "references/templates.md", "references/questions.md"},
    "awaiting_confirmation": {"references/questions.md"},
    "implementing": {"agents/reviewer.md"},
    "reviewing": {"agents/reviewer.md", "references/templates.md"},
    "test_preparation": {"agents/reviewer.md", "references/test-report.md"},
    "test_reviewing": {"agents/reviewer.md", "references/test-report.md"},
    "verifying": {"agents/verifier.md", "references/platform-adapters.md",
                  "references/test-report.md"},
    "completed": {"references/templates.md", "references/test-report.md",
                  "references/learning.md"},
}
# 文档合并前已落盘的完整规则集合，仅用于读取历史阶段记录。
LEGACY_REQUIRED_RULES = {
    "requirement_reviewing": {"references/intake.md", "references/templates.md"},
    "awaiting_confirmation": set(),
    "implementing": {"references/code-quality.md"},
    "reviewing": {"agents/reviewer.md", "references/change-detection.md",
                  "references/code-quality.md", "references/review-tables.md"},
    "completed": {"references/templates.md", "references/review-tables.md",
                  "references/test-report.md", "references/learning.md"},
}
STAGE_CONTRACTS = {
    "cancelled": "保留代码和日志。按授权清理本任务测试数据、进程和端口，回查后用 settle-cancel 登记结果。",
    "authorized": "确认授权文本、需求版本、文件和副作用一致后才可开始需求复审。",
    "requirement_reviewing": "按同一需求版本核对答复、代码、数据、接口、权限和验收可行性；实质问题回 awaiting_confirmation，确认后必须再次复审。",
    "awaiting_confirmation": "等待用户明确确认；不得修改文件或推进实施。",
    "implementing": "只修改授权范围；代码简单直接，沿用项目术语，补必要且有业务含义的中文注释，不顺带重构或新增依赖。",
    "reviewing": "首次只读审查全部变更，修复后复用仍有效的结论并复审差异和关联影响，汇总覆盖全部 changed_files。",
    "test_preparation": "仅 L2 测试代码变更适用；执行前检查真实数据、隔离、夹具、覆盖、边界、断言、失败行为、清理和命令副作用。",
    "test_reviewing": "复用集中审查的测试代码与计划核验结论；通过前不得执行变更后的测试。",
    "verifying": "按 appsettings.json 核对目标，复用或启动本任务实例，自动执行获准命令和真实 curl；HTTP 200 不等于业务通过。",
    "completed": "核对审查表、测试结果、未验证项、风险和清理结果，L1 会话交付，L2 合并为一份综合报告；关键验收受阻不得完成。",
}
def stage_rules(target, value, required=False, *, historical=False):
    expected = REQUIRED_RULES.get(target, set())
    if value is None:
        if required and expected:
            bad("MISSING_REQUIRED_RULES", f"Entering {target} requires: {sorted(expected)}")
        return []
    if (not isinstance(value, list) or any(not isinstance(item, str) for item in value)
            or len(value) != len(set(value))):
        bad("INVALID_RULES_READ", "rules_read must be a unique string list")
    actual = set(value)
    if historical and actual == LEGACY_REQUIRED_RULES.get(target):
        return value
    if actual - expected:
        bad("INVALID_RULES_READ", f"Unrecognized required rules: {sorted(actual - expected)}")
    if expected - actual:
        bad("MISSING_REQUIRED_RULES", f"Entering {target} requires: {sorted(expected - actual)}")
    return value


def rule_payload(paths, include_content=False):
    rows = []
    bundle = hashlib.sha256()
    for name in sorted(paths):
        path = SKILL_ROOT / name
        try:
            info = path.lstat()
            if is_link(info) or not stat.S_ISREG(info.st_mode):
                bad("RULE_FILE_UNAVAILABLE", f"Required rule is not a regular file: {name}")
            raw = path.read_bytes()
            content = raw.decode("utf-8")
        except (OSError, UnicodeError) as exc:
            bad("RULE_FILE_UNAVAILABLE", f"Cannot read required rule {name}: {exc}")
        if not content.strip():
            bad("RULE_FILE_UNAVAILABLE", f"Required rule is empty: {name}")
        digest = hashlib.sha256(raw).hexdigest()
        bundle.update(name.encode("utf-8"))
        bundle.update(b"\0")
        bundle.update(digest.encode("ascii"))
        bundle.update(b"\n")
        row = {"path": name, "sha256": digest, "bytes": len(raw)}
        if include_content:
            row["content"] = content
        rows.append(row)
    return {"sha256": bundle.hexdigest(), "contract": "", "files": rows}


def rules_result(target, include_content=False):
    paths = sorted(REQUIRED_RULES.get(target, set()))
    payload = rule_payload(paths, include_content)
    payload["contract"] = STAGE_CONTRACTS.get(target, "")
    return paths, payload


def history_ok(data):
    rows = data["stage_evidence"]
    blocked = None
    classification = "unknown"
    pending_renewal = False
    for index, row in enumerate(rows):
        source, target, result = row.get("from"), row.get("to"), row["result"]
        if index == 0:
            if (source, target, result) != (None, "authorized", "granted"):
                bad("INVALID_STATE", "History must start at authorized")
            continue
        if (source, target) == ("implementing", "reviewing"):
            classification = row.get("test_code_changed", data["test_code_changed"])
            if type(classification) is not bool and classification != "unknown":
                bad("INVALID_STATE", "Invalid historical test classification")
        transition_allowed({"status": source, "blocked_from": blocked, "route": data["route"],
                            "test_code_changed": classification}, target, result)
        blocked = source if target == "blocked" else None
        if (source == "blocked" and target != "implementing"
                and row["manifest_sha256"] != rows[index - 1]["manifest_sha256"]):
            bad("STALE_STAGE_EVIDENCE", "Blocked task content changed")
        before = rows[index - 1]["requirement_revision"]
        if source in RECONFIRM_STAGES and target == "awaiting_confirmation":
            classification = "unknown"
            pending_renewal = True
        if pending_renewal and result == "confirmed":
            if row["requirement_revision"] != before + 1:
                bad("INVALID_STATE", "中途重新授权须递增需求版本")
            pending_renewal = False
        if row["requirement_revision"] != before and not (
                row["requirement_revision"] == before + 1 and source == "awaiting_confirmation"
                and target == "requirement_reviewing" and result == "confirmed"):
            bad("INVALID_STATE", "Revision changed without confirmation")
    if pending_renewal != data.get("pending_renewal", False):
        bad("INVALID_STATE", "等待重新授权的标记与阶段记录不符")
    if classification != data["test_code_changed"]:
        bad("INVALID_STATE", "Test classification differs from review history")
    if blocked != data["blocked_from"]:
        bad("INVALID_STATE", "blocked_from disagrees with history")


SIDE_EFFECTS = ("build", "service_start", "db_write", "ddl", "readonly_only")
DEFAULT_SIDE_EFFECTS = frozenset(("build", "service_start", "db_write"))


def allowed_side_effects(scope):
    if isinstance(scope, dict) and "side_effects" in scope:
        return frozenset(scope["side_effects"])
    return DEFAULT_SIDE_EFFECTS


def validate_authorization_scope(value: schemas.AuthorizationScope | Any) -> None:
    if not isinstance(value, dict) or not value:
        bad("INVALID_STATE", "authorization_scope is empty")
    if "files" in value:
        files = value["files"]
        if (not isinstance(files, list) or not files
                or any(not isinstance(item, str) for item in files)
                or len(files) != len(set(files))):
            bad("INVALID_STATE", "authorization_scope.files must be a non-empty unique string list")
        for item in files:
            if not item or item.startswith("/") or "\\" in item or ".." in PurePosixPath(item).parts:
                bad("INVALID_STATE", f"Invalid authorization pattern: {item!r}")
    if "side_effects" in value:
        effects = value["side_effects"]
        if (not isinstance(effects, list) or not effects
                or any(not isinstance(item, str) or item not in SIDE_EFFECTS for item in effects)
                or len(effects) != len(set(effects))):
            bad("INVALID_STATE", f"authorization_scope.side_effects 须为非空唯一枚举：{list(SIDE_EFFECTS)}")
        if "readonly_only" in effects and set(effects) & {"service_start", "db_write", "ddl"}:
            bad("INVALID_STATE", "readonly_only 不能与启服、写库或 DDL 副作用并存")


def next_action(data):
    # 从同一份转换表推导正常路径，异常分支由执行结果决定。
    stage = data["status"]
    if stage == "blocked":
        return data["blocked_from"]
    if stage == "cancelled" and data.get("cancel_cleanup", {}).get("status") == "pending":
        return "核实测试数据和资源释放后执行 settle-cancel"
    if stage in TERMINAL:
        return "结束"
    if stage == "reviewing" and data["route"] == "L2":
        if data["test_code_changed"] == "unknown":
            return "确认测试代码变更"
        return "test_preparation" if data["test_code_changed"] else "verifying"
    return next(target for (source, target), result in FLOW.items()
                if source == stage and result in ("passed", "confirmed") and target != "test_preparation")


def local_mode_allowed(data, stage, mode, sequence=None):
    # 升级前的历史记录按当时风险校验，后续修复沿用高风险要求。
    normal = data.get("review_risk") == "normal"
    if sequence is not None and sequence <= data.get("normal_until", -1):
        normal = True
    if mode == "automated":
        return stage == "verifying" and normal
    return stage in ("reviewing", "test_reviewing") and (data["route"] == "L1" or normal)


def transition_allowed(data, target, result):
    source = data["status"]
    if source in TERMINAL:
        bad("TERMINAL_STATE", "Terminal task cannot change")
    if target == "cancelled" and result == "cancelled":
        return
    if target == "blocked" and result == "blocked" and source != "blocked":
        return
    if source == "blocked" and result == "resumed":
        origin = data["blocked_from"]
        if target == origin or (target == "implementing" and (origin, target) in FLOW):
            return
    if FLOW.get((source, target)) != result:
        bad("INVALID_TRANSITION", f"Invalid transition: {source}->{target}")
    if (source, target) == ("reviewing", "test_preparation") and not (
            data["route"] == "L2" and data["test_code_changed"] is True):
        bad("TEST_BRANCH_MISMATCH", "Test preparation requires L2 test changes")
    if ((source, target) == ("reviewing", "verifying") and data["route"] == "L2"
            and data["test_code_changed"] is not False):
        bad("TEST_BRANCH_UNRESOLVED", "Resolve L2 test-code classification first")


def authorization_violations(paths, scope):
    patterns = scope.get("files")
    if not patterns:
        return []
    return [path for path in paths if not any(fnmatchcase(path, pattern) for pattern in patterns)]


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def validate_goal(data):
    goal = data.get("verification_goal")
    ids = data.get("acceptance_ids", [])
    if goal not in ("business", "probe", "artifact"):
        bad("INVALID_INPUT", "L2 须声明业务、探活或文件交付目标")
    if (not isinstance(ids, list) or any(not nonempty(x) or x != x.strip() for x in ids)
            or len(set(ids)) != len(ids) or bool(ids) != (goal == "business")):
        bad("INVALID_INPUT", "仅业务目标须给出非空、不重复的 acceptance_ids")


def validate_execution(data: schemas.StateDict, row: dict[str, Any]) -> None:
    stage = data["status"]
    if row.get("review_mode") == "role_isolated" and data.get("evidence_version", 0) >= 3:
        approval = row.get("approval_record")
        if (not nonempty(row.get("approval")) or not isinstance(approval, dict)
                or not nonempty(approval.get("source")) or approval.get("stage") != stage
                or type(approval.get("requirement_revision")) is not int
                or approval["requirement_revision"] != data["requirement_revision"]):
            bad("INVALID_EVIDENCE", "降级授权须记录当前阶段、需求版本及真实用户答复来源")
        for prior in data["stage_evidence"]:
            previous = prior.get("approval_record")
            if (previous and previous["source"].strip() == approval["source"].strip()
                    and (prior["from"] != stage or prior["requirement_revision"] != data["requirement_revision"])):
                bad("INVALID_EVIDENCE", "不能跨阶段或需求版本复用降级授权答复")
    if stage == "implementing":
        build = row.get("build")
        if not isinstance(build, dict):
            bad("INVALID_EVIDENCE", "请复用已有构建结果或说明不适用的原因")
        if set(build) == {"not_applicable"} and nonempty(build["not_applicable"]):
            return
        if (set(build) != {"command", "exit_code", "errors"} or not nonempty(build.get("command"))
                or any(type(build[k]) is not int or build[k] != 0 for k in ("exit_code", "errors"))):
            # 仅在拒绝分支解释契约，不改变成功路径或自动修正证据。
            required = {"command", "exit_code", "errors"}
            if set(build) != required:
                missing = sorted(required - build.keys())
                extra = sorted(str(key) for key in build.keys() - required)
                bad("INVALID_EVIDENCE", f"implementing.build 字段不符：缺少 {missing}；多余 {extra}；"
                    "仅接受 command、exit_code、errors（无需构建则仅填 not_applicable）")
            if not nonempty(build.get("command")):
                bad("INVALID_EVIDENCE", "implementing.build.command 须为非空字符串")
            invalid = [key for key in ("exit_code", "errors") if type(build[key]) is not int or build[key] != 0]
            bad("INVALID_EVIDENCE", f"implementing.build 的 {invalid} 须为整数 0（不接受布尔值）")
    if row.get("review_mode") == "independent" and stage in ("reviewing", "test_reviewing", "verifying"):
        if not all(nonempty(row.get(k)) for k in ("executor", "source")):
            bad("INVALID_EVIDENCE", "独立执行须记录执行者和结果来源")
        if data.get("evidence_version", 0) >= 3:
            execution = row.get("execution")
            if (not isinstance(execution, dict) or not all(nonempty(execution.get(k)) for k in (
                    "agent_id", "task_id", "summary")) or execution.get("status") != "completed"
                    or execution.get("result") != "passed" or execution["agent_id"] != row["executor"]
                    or type(execution.get("requirement_revision")) is not int
                    or execution["requirement_revision"] != data["requirement_revision"]
                    or execution.get("manifest_sha256") != data["manifest_meta"]["current"]["sha256"]):
                bad("INVALID_EVIDENCE", "独立角色须有真实 agent/task 标识、完成结果及当前需求版本和变更摘要；不可用时报告 blocked")
        if stage == "verifying":
            for prior in reversed(data["stage_evidence"]):
                if prior["from"] == "implementing":
                    break
                if prior.get("review_mode") == "independent" and any(
                        prior.get(k, "").strip().casefold() == row[k].strip().casefold() for k in ("executor", "source")):
                    bad("INVALID_EVIDENCE", "独立审查和验收不能复用同一执行者或结果来源")
                if (data.get("evidence_version", 0) >= 3 and prior.get("review_mode") == "independent"
                        and prior.get("execution", {}).get("task_id", "").strip() == row["execution"]["task_id"].strip()):
                    bad("INVALID_EVIDENCE", "独立审查和验收须使用不同的执行任务")


def _validate_stage_evidence(
    data: schemas.StateDict,
    target: str,
    evidence: dict[str, Any],
    scan: tuple[dict[str, str], dict[str, str], dict[str, str], list[str]],
    risk_escalation: bool,
) -> tuple[str, list[str], str | None]:
    result = evidence.get("result")
    if not isinstance(result, str):
        bad("INVALID_EVIDENCE", "Evidence result is required")
    transition_allowed(data, target, result)
    if "rules_read" in evidence:
        bad("INVALID_EVIDENCE", "rules_read is generated by the checkpoint tool")
    if (evidence.get("completed_stage") != data["status"]
            or not isinstance(evidence.get("summary"), str)
            or not evidence["summary"].strip()):
        bad("INVALID_EVIDENCE", "Evidence must name and summarize the current stage")
    basis = evidence.get("basis", [])
    if not isinstance(basis, list):
        bad("INVALID_EVIDENCE", "Evidence basis must be a list")
    for item in basis:
        relative(item)
    if data.get("compact") and data["status"] == "reviewing" and result == "passed":
        if evidence.get("quality") != "passed":
            bad("QUALITY_REQUIRED", "须核实实现简明可维护、抽象必要、注释简短准确")
    mode = evidence.get("review_mode")
    if mode in ("self", "automated") and not local_mode_allowed(data, data["status"], mode):
        bad("INVALID_EVIDENCE", "执行方式与当前风险或阶段不符")
    if (data["route"] == "L2" and result == "passed"
            and data["status"] in ("reviewing", "test_reviewing", "verifying")
            and mode not in ("self", "automated", "independent", "role_isolated")):
        bad("INVALID_EVIDENCE", "须记录实际审查或验收方式")
    if data.get("evidence_version") and result == "passed":
        validate_execution(data, evidence)
    if mode == "role_isolated" and not (isinstance(evidence.get("approval"), str)
                                        and evidence["approval"].strip()):
        bad("INVALID_EVIDENCE", "降级须提供本阶段用户授权")
    if result == "repair_required" and not risk_escalation:
        cause = evidence.get("cause")
        if not isinstance(cause, str) or not cause.strip():
            bad("INVALID_EVIDENCE", "修复须记录触发条件、错误及根因")
        # 同一版本、相同代码、相同根因的第三次空转不再接受。新证据需具体说明。
        failures = [row for row in data["stage_evidence"] if row["result"] == "repair_required"
                    and row["requirement_revision"] == data["requirement_revision"]]
        if (len(failures) >= 2 and scan[1] == scan[2] and all(
                row.get("cause") == cause and row["manifest_sha256"] == data["manifest_meta"]["current"]["sha256"]
                for row in failures[-2:]) and not str(evidence.get("new_evidence") or "").strip()):
            bad("NO_PROGRESS", "同一根因已连续两轮无代码变化，请换验证方法、补充新证据或报告阻塞")
        count = data["retry_counts"].get(cause, 0)
        if count >= 3:
            bad("RETRY_LIMIT", "同一根因已修复三次，请暂停并报告")
        data["retry_counts"][cause] = count + 1
    return result, basis, mode


def _validate_change_scope(
    data: schemas.StateDict,
    target: str,
    result: str,
    basis: list[str],
    changes: dict[str, Any],
    scan: tuple[dict[str, str], dict[str, str], dict[str, str], list[str]],
    reuse_changes: bool,
) -> tuple[dict[str, str], list[str], list[str]]:
    allowed = {"test_code_changed", "planned_files", "next_action",
               "requirement_revision", "authorization_text", "authorization_scope", "project_requirements"}
    if data.get("evidence_version"):
        allowed.update(("acceptance_ids", "verification_goal"))
    if data.get("evidence_version", 0) >= 3:
        allowed.add("confirmation")
    if changes.keys() - allowed:
        bad("INVALID_INPUT", "Unsupported state changes")
    baseline, previous, new, current_untracked = scan
    if target in ("blocked", "cancelled"):
        new, current_untracked = previous, data["untracked_files"]
    # 首次确认时快照等于基线，中途确认时快照还包含旧范围内的已完成修改。
    if (data["status"] in ("authorized", "requirement_reviewing", "awaiting_confirmation")
            and new != previous):
        bad("UNEXPECTED_EARLY_CHANGE", "确认及复审期间文件发生变化")
    if (data["status"] in ("reviewing", "test_preparation", "test_reviewing",
                           "verifying", "blocked") and new != previous and target != "implementing"):
        bad("STALE_STAGE_EVIDENCE", "Files changed after this stage began")
    new_changed = data["changed_files"] if reuse_changes else changed(baseline, new)
    violations = authorization_violations(new_changed, data["authorization_scope"])
    if violations:
        bad("AUTHORIZATION_SCOPE_VIOLATION",
            f"Changed paths are outside authorization: {violations}")
    if (data["status"] in ("reviewing", "test_reviewing") and result == "passed"
            and not set(new_changed).issubset(basis)):
        bad("INCOMPLETE_REVIEW_SCOPE", "Review evidence must cover every changed path")
    if "test_code_changed" in changes and (data["status"], target) != ("implementing", "reviewing"):
        bad("TEST_CLASSIFICATION_LOCKED", "Classify test changes at review entry")
    if set(basis) - (set(new) | set(new_changed)):
        bad("INVALID_EVIDENCE", "Evidence basis is outside the manifest")
    return new, current_untracked, new_changed


def _validate_and_apply_renewal(
    data: schemas.StateDict,
    target: str,
    result: str,
    changes: dict[str, Any],
    new_changed: list[str],
) -> tuple[int, dict[str, Any] | None]:
    revision = changes.get("requirement_revision", data["requirement_revision"])
    auth = {"authorization_text", "authorization_scope"}
    renewed = (data["status"], target, result) == (
        "awaiting_confirmation", "requirement_reviewing", "confirmed")
    if renewed and data.get("pending_renewal") and not auth.issubset(changes):
        bad("AUTHORIZATION_REQUIRED", "中途重新授权需要完整授权文本、文件范围及递增一版的需求版本")
    if (changes.keys() & auth) and not (
            renewed and auth.issubset(changes)
            and revision == data["requirement_revision"] + 1):
        bad("AUTHORIZATION_IMMUTABLE",
            "Authorization changes require renewed confirmation")
    if revision != data["requirement_revision"] and not (
            renewed and revision == data["requirement_revision"] + 1
            and auth.issubset(changes)):
        bad("IMMUTABLE_REVISION", "Requirement revision requires renewed authorization")
    if changes.keys() & {"verification_goal", "acceptance_ids", "project_requirements", "confirmation"}:
        if not renewed or not auth.issubset(changes) or revision != data["requirement_revision"] + 1:
            bad("AUTHORIZATION_IMMUTABLE", "变更验收范围须随需求版本重新授权")
        if data.get("evidence_version"):
            validate_goal({**data, **changes})
        if "project_requirements" in changes:
            from .verification import validate_requirements
            validate_requirements(changes["project_requirements"])
    if data.get("evidence_version", 0) >= 3:
        if renewed and auth.issubset(changes) and "confirmation" not in changes:
            bad("CONFIRMATION_REQUIRED", "重授权须重新记录完整方案答复、业务决定和 DDL 选择")
        confirmation = validate_confirmation({**data, **changes}, ready=target == "implementing")
        if renewed and "confirmation" in changes:
            history = [data["confirmation"]]
            history.extend(row["prior_authorization"]["confirmation"] for row in data["stage_evidence"]
                           if "prior_authorization" in row)
            used_sources = {old["plan_source"].strip() for old in history}
            used_sources.update(old["ddl"]["source"].strip() for old in history if old["ddl"]["mode"] != "none")
            if confirmation["plan_source"].strip() in used_sources:
                bad("CONFIRMATION_REQUIRED", "新需求版本须有新的完整方案答复来源，不能复用旧回复")
            # 仅可原样沿用当前选择，不能把更早版本的答复换到当前目标上。
            ddl = confirmation["ddl"]
            previous_ddl = data["confirmation"]["ddl"]
            if (ddl["mode"] != "none" and any(ddl[k] != previous_ddl.get(k) for k in ("mode", "target", "source"))
                    and ddl["source"].strip() in used_sources):
                bad("DDL_AUTHORIZATION_REQUIRED", "变更 DDL 选择须提供新的答复来源")
    old = data["status"]
    prior = None
    if old in RECONFIRM_STAGES and target == "awaiting_confirmation":
        data["pending_renewal"] = True
        data["test_code_changed"] = "unknown"
    if renewed and auth.issubset(changes):
        scope = changes["authorization_scope"]
        validate_authorization_scope(scope)
        text = changes["authorization_text"]
        if not scope.get("files") or not isinstance(text, str) or not text.strip():
            bad("AUTHORIZATION_REQUIRED", "重新授权须明确授权文本与文件范围")
        if authorization_violations(new_changed, scope):
            bad("AUTHORIZATION_SCOPE_VIOLATION", "新范围须覆盖已完成的实际变更")
        prior = {key: data[key] for key in ("authorization_scope", "authorization_text", "authorization_time")}
        if "project_requirements" in data:
            prior["project_requirements"] = data["project_requirements"]
        if data.get("evidence_version"):
            prior.update(verification_goal=data["verification_goal"], acceptance_ids=data["acceptance_ids"])
        if "confirmation" in data:
            prior["confirmation"] = data["confirmation"]
        data["authorization_time"] = timestamp()
        data.pop("pending_renewal", None)
    return revision, prior


def _record_stage_transition(
    data: schemas.StateDict,
    old: str,
    target: str,
    result: str,
    evidence: dict[str, Any],
    basis: list[str],
    mode: str | None,
    rules_read: list[str],
    rules_payload: dict[str, Any],
    revision: int,
    changes: dict[str, Any],
    new: dict[str, str],
    previous: dict[str, str],
    new_changed: list[str],
    current_untracked: list[str],
    prior: dict[str, Any] | None,
) -> None:
    if (old, target) == ("implementing", "reviewing"):
        changes.setdefault("test_code_changed", "unknown")
    new_meta = data["manifest_meta"]["current"]
    if new != previous:
        new_meta = inline_manifest(new, data["generation"] + 1)
    data.update(changes, status=target, generation=data["generation"] + 1,
                updated_at=timestamp(), last_checkpoint=target, changed_files=new_changed,
                untracked_files=current_untracked,
                manifest_meta={**data["manifest_meta"], "current": new_meta})
    data["blocked_from"] = old if target == "blocked" else (
        None if old == "blocked" else data["blocked_from"])
    data["stage_evidence"].append({
        "sequence": data["generation"],
        "from": old,
        "to": target,
        "result": result,
        "summary": evidence["summary"],
        "basis": basis,
        "rules_read": rules_read,
        "rules_sha256": rules_payload["sha256"],
        "requirement_revision": revision,
        "manifest_sha256": new_meta["sha256"],
        "at": data["updated_at"],
        "review_mode": mode,
        "approval": evidence.get("approval"),
        "cause": evidence.get("cause"),
    })
    if data.get("evidence_version") and result == "passed":
        saved = data["stage_evidence"][-1]
        if old == "implementing":
            saved["build"] = evidence["build"]
        if mode == "independent" and old in ("reviewing", "test_reviewing", "verifying"):
            saved.update(executor=evidence["executor"], source=evidence["source"])
            if "execution" in evidence:
                saved["execution"] = evidence["execution"]
        if mode == "role_isolated" and "approval_record" in evidence:
            saved["approval_record"] = evidence["approval_record"]
    if prior:
        data["stage_evidence"][-1]["prior_authorization"] = prior
    if (old, target) == ("implementing", "reviewing"):
        data["stage_evidence"][-1]["test_code_changed"] = data["test_code_changed"]


def advance(
    args: Any,
    data: schemas.StateDict,
    request: dict[str, Any],
    scan: tuple[dict[str, str], dict[str, str], dict[str, str], list[str]],
    *,
    risk_escalation: bool = False,
    reuse_changes: bool = False,
) -> dict[str, Any]:
    """同一批次共享扫描结果，每一步仍按原有状态机核对证据。"""
    if (type(request.get("expected_generation")) is not int
            or request["expected_generation"] != data["generation"]):
        bad("STALE_GENERATION", "Read status again before writing")
    target = request.get("next_status", next_action(data))
    evidence = request.get("evidence")
    changes = request.get("changes", {})
    if (not isinstance(target, str) or target not in STAGES
            or not isinstance(evidence, dict) or not isinstance(changes, dict)):
        bad("INVALID_INPUT", "transition requires next_status, evidence and changes")
    result, basis, mode = _validate_stage_evidence(data, target, evidence, scan, risk_escalation)
    rules_read, rules_payload = rules_result(target, args.full_rules)
    new, current_untracked, new_changed = _validate_change_scope(
        data, target, result, basis, changes, scan, reuse_changes
    )
    old = data["status"]
    revision, prior = _validate_and_apply_renewal(data, target, result, changes, new_changed)
    _record_stage_transition(
        data, old, target, result, evidence, basis, mode,
        rules_read, rules_payload, revision, changes,
        new, scan[1], new_changed, current_untracked, prior,
    )
    return rules_payload


def batch(args, data, request, scan, end):
    """每个阶段单独核对证据，整批通过后才保存。"""
    evidence = request.get("evidence")
    if not isinstance(evidence, dict):
        bad("INVALID_EVIDENCE", "缺少阶段证据")
    reuse_changes = False
    while data["status"] != end:
        stage = data["status"]
        row = evidence.get(stage)
        if isinstance(row, str):
            row = {"summary": row, "result": "passed"}
        if not isinstance(row, dict):
            bad("INVALID_EVIDENCE", f"缺少 {stage} 证据")
        step = {"expected_generation": data["generation"],
                "evidence": {**row, "completed_stage": stage}}
        if stage == "implementing" and row.get("result") == "passed":
            changed_test = request.get("test_code_changed")
            if type(changed_test) is not bool:
                bad("TEST_BRANCH_UNRESOLVED", "请判定测试代码是否变化")
            step["changes"] = {"test_code_changed": changed_test}
        outcome = row.get("result")
        if outcome == "blocked":
            step["next_status"] = "blocked"
        elif outcome == "repair_required":
            step["next_status"] = "implementing"
        rules = advance(args, data, step, scan, reuse_changes=reuse_changes)
        reuse_changes = True
        if outcome in ("blocked", "repair_required"):
            break
        baseline, _, current, untracked = scan
        scan = baseline, current, current, untracked
    return rules
