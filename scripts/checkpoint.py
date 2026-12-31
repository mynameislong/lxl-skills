#!/usr/bin/env python3
"""lxl-skills v3 检查点命令入口与状态持久化。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

if __package__:
    from .lxl_checkpoint import common, delivery, evolve, flow, interaction, manifest, profile, schemas, verification, evidence as audit
else:
    from lxl_checkpoint import common, delivery, evolve, flow, interaction, manifest, profile, schemas, verification, evidence as audit

# 保留宿主与自测使用的公共入口。
StateError = common.StateError
bad = common.bad
lock = common.lock
REPORT_VERSION = delivery.REPORT_VERSION
check_cleanup = delivery.check_cleanup
transition_allowed = flow.transition_allowed

V = 3
INPUT_PATH = None
REQ = {"state_version", "task_id", "status", "route", "project_root", "scan_root",
       "baseline_type", "branch", "baseline_head", "baseline_dirty_files",
       "untracked_files", "manifest_meta", "requirement_revision", "planned_files", "changed_files",
       "test_code_changed", "authorization_scope", "authorization_text",
       "authorization_time", "retry_counts", "updated_at", "last_checkpoint",
       "next_action", "generation", "stage_evidence", "blocked_from"}
def validate_baseline_acknowledgements(value):
    if value is None:
        return
    if not isinstance(value, list):
        bad("INVALID_STATE", "baseline_acknowledgements must be a list")
    paths = set()
    expected = {"path", "sha256", "reason", "confirmed_at", "generation", "confirmed_by"}
    for row in value:
        if not isinstance(row, dict) or set(row) != expected:
            bad("INVALID_STATE", "Invalid baseline acknowledgement")
        path = common.relative(row["path"])
        if path in paths:
            bad("INVALID_STATE", "Duplicate baseline acknowledgement")
        paths.add(path)
        if not isinstance(row["sha256"], str) or not common.SHA.fullmatch(row["sha256"]):
            bad("INVALID_STATE", "Invalid acknowledged file digest")
        if not isinstance(row["reason"], str) or not row["reason"].strip():
            bad("INVALID_STATE", "Baseline acknowledgement reason is required")
        if row["confirmed_by"] != "user":
            bad("INVALID_STATE", "Baseline acknowledgement must be user-confirmed")
        if type(row["generation"]) is not int or row["generation"] < 0:
            bad("INVALID_STATE", "Invalid baseline acknowledgement generation")
        common.time_ok(row["confirmed_at"], "baseline_acknowledgements.confirmed_at")


def validate(data: schemas.StateDict, project: str | Path, verify_sidecars: bool = True) -> None:
    if not isinstance(data, dict) or REQ - data.keys():
        bad("INVALID_STATE", "Required state fields are missing")
    common.controls(data)
    if data["state_version"] != V:
        bad("UNSUPPORTED_VERSION", f"Expected state_version {V}")
    if (not isinstance(data["task_id"], str) or not common.TASK.fullmatch(data["task_id"])
            or not isinstance(data["status"], str) or data["status"] not in flow.STAGES
            or data["route"] not in ("L1", "L2")):
        bad("INVALID_STATE", "Invalid task identity or stage")
    try:
        if Path(data["project_root"]).resolve(strict=True) != Path(project).resolve():
            bad("PROJECT_MISMATCH", "State belongs to another project")
        if manifest.normalize_scan_root(project, data["scan_root"]) != data["scan_root"]:
            bad("INVALID_STATE", "scan_root is not normalized")
    except (TypeError, OSError) as exc:
        bad("INVALID_STATE", str(exc))
    if data["baseline_type"] not in ("git", "non_git"):
        bad("INVALID_STATE", "Invalid baseline_type")
    if data["branch"] is not None and not isinstance(data["branch"], str):
        bad("INVALID_STATE", "Invalid branch")
    if data["baseline_head"] is not None and not isinstance(data["baseline_head"], str):
        bad("INVALID_STATE", "Invalid baseline_head")
    for key in ("baseline_dirty_files", "untracked_files", "planned_files", "changed_files"):
        if not isinstance(data[key], list) or any(not isinstance(item, str) for item in data[key]):
            bad("INVALID_STATE", f"Invalid {key}")
        if len(data[key]) != len(set(data[key])):
            bad("INVALID_STATE", f"Duplicate path in {key}")
        for item in data[key]:
            common.relative(item)
    manifests = data["manifest_meta"]
    if not isinstance(manifests, dict) or set(manifests) != {"baseline", "current"}:
        bad("INVALID_MANIFEST_META", "manifest_meta requires baseline and current")
    manifest.manifest_meta(manifests["baseline"], "baseline")
    manifest.manifest_meta(manifests["current"], "current")
    if verify_sidecars:
        manifest.verify_manifest_file(manifests["baseline"], "baseline")
        manifest.verify_manifest_file(manifests["current"], "current")
    if type(data["requirement_revision"]) is not int or data["requirement_revision"] < 1:
        bad("INVALID_STATE", "Invalid requirement_revision")
    if not (data["test_code_changed"] is True or data["test_code_changed"] is False
            or data["test_code_changed"] == "unknown"):
        bad("INVALID_STATE", "test_code_changed must be true, false or unknown")
    flow.validate_authorization_scope(data["authorization_scope"])
    if "verification_goal" in data and data["verification_goal"] not in ("business", "probe", "artifact"):
        bad("INVALID_STATE", "验收目标仅支持 business、probe、artifact")
    if data.get("evidence_version"):
        if type(data["evidence_version"]) is not int or not 1 <= data["evidence_version"] <= 3:
            bad("UNSUPPORTED_VERSION", "不支持的 evidence_version")
        flow.validate_goal(data)
    if data.get("evidence_version", 0) >= 3:
        interaction.validate_confirmation(data, ready=data["status"] in (
            "implementing", "reviewing", "test_preparation", "test_reviewing", "verifying", "completed"))
    verification.validate_requirements(data.get("project_requirements", []))
    if "cancel_cleanup" in data:
        cleanup = data["cancel_cleanup"]
        if (data["status"] != "cancelled" or not isinstance(cleanup, dict)
                or cleanup.get("status") not in ("pending", "passed")):
            bad("INVALID_STATE", "取消清理状态无效")
    validate_baseline_acknowledgements(data.get("baseline_acknowledgements"))
    for key in ("authorization_text", "last_checkpoint", "next_action"):
        if not isinstance(data[key], str) or not data[key].strip():
            bad("INVALID_STATE", f"Missing {key}")
    common.time_ok(data["authorization_time"], "authorization_time")
    common.time_ok(data["updated_at"], "updated_at")
    if (type(data["generation"]) is not int or data["generation"] < 0
            or not isinstance(data["retry_counts"], dict)):
        bad("INVALID_STATE", "Invalid generation or retry_counts")
    if any(type(x) is not int or not 0 <= x <= 3 for x in data["retry_counts"].values()):
        bad("INVALID_STATE", "Retry count must be 0..3")
    rows = data["stage_evidence"]
    if not isinstance(rows, list) or len(rows) != data["generation"] + 1:
        bad("INVALID_STATE", "Invalid stage_evidence count")
    for index, row in enumerate(rows):
        if (not isinstance(row, dict) or row.get("sequence") != index
                or not isinstance(row.get("to"), str) or row.get("to") not in flow.STAGES
                or (row.get("from") is not None and
                    (not isinstance(row.get("from"), str) or row.get("from") not in flow.STAGES))):
            bad("INVALID_STATE", "Invalid stage evidence")
        if index and row.get("from") != rows[index - 1].get("to"):
            bad("INVALID_STATE", "Stage evidence is discontinuous")
        if (not isinstance(row.get("result"), str) or not isinstance(row.get("summary"), str)
                or not row["summary"].strip()):
            bad("INVALID_STATE", "Stage evidence has no result or summary")
        if (type(row.get("requirement_revision")) is not int
                or not common.SHA.fullmatch(row.get("manifest_sha256", ""))):
            bad("INVALID_STATE", "Invalid stage evidence revision or manifest")
        if not isinstance(row.get("basis"), list) or any(
                not isinstance(x, str) for x in row["basis"]):
            bad("INVALID_STATE", "Invalid stage evidence basis")
        if "rules_read" in row:
            flow.stage_rules(row["to"], row["rules_read"], historical=True)
        if row.get("review_mode") in ("self", "automated"):
            if not flow.local_mode_allowed(data, row.get("from"), row["review_mode"], index):
                bad("INVALID_STATE", "审查记录与任务风险或阶段不符")
        elif row.get("review_mode") not in (None, "independent", "role_isolated"):
            bad("INVALID_STATE", "Invalid stage evidence review_mode")
        for item in row["basis"]:
            common.relative(item)
        common.time_ok(row.get("at"), "stage_evidence.at")
        if data.get("evidence_version", 0) >= 3 and row["result"] == "passed":
            flow.validate_execution({**data, "status": row["from"],
                "requirement_revision": row["requirement_revision"], "stage_evidence": rows[:index],
                "manifest_meta": {"current": {"sha256": row["manifest_sha256"]}}}, row)
    last = rows[-1]
    if last["to"] != data["status"] or last["requirement_revision"] != data["requirement_revision"]:
        bad("INVALID_STATE", "Latest evidence does not match state")
    if last["manifest_sha256"] != manifests["current"]["sha256"]:
        bad("INVALID_STATE", "Latest evidence does not match current manifest")
    if data["blocked_from"] is not None and data["blocked_from"] not in flow.STAGES - flow.TERMINAL - {"blocked"}:
        bad("INVALID_STATE", "Invalid blocked_from")
    if (data["status"] == "blocked") != (data["blocked_from"] is not None):
        bad("INVALID_STATE", "blocked_from is inconsistent")
    if (data["status"] in ("verifying", "completed") and data["route"] == "L2"
            and data["test_code_changed"] == "unknown"):
        bad("INVALID_STATE", "L2 cannot verify with unresolved test-code status")
    flow.history_ok(data)


def parse(raw: bytes, task, project, verify_sidecars=True):
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        bad("INVALID_UTF8", str(exc))
    match = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", text, re.S)
    if not match:
        bad("INVALID_STATE_FILE", "Frontmatter is missing or unclosed")
    header = match.group(1)
    legacy = re.search(r"(?m)^state_version:\s*(\d+)\s*$", header)
    if legacy:
        bad("UNSUPPORTED_VERSION", f"Unsupported state version: {legacy.group(1)}")
    data = common.loads(header)
    validate(data, project, verify_sidecars=verify_sidecars)
    if data["task_id"] != task:
        bad("TASK_ID_MISMATCH", "Filename and task_id differ")
    return data, "v3", text[match.end():]


def snapshot(path: Path, task, project, verify_sidecars=True):
    if common.link(path):
        bad("UNSAFE_STATE_PATH", "State file is a link")
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        bad("NOT_FOUND", "Task state was not found")
    except OSError as exc:
        bad("STATE_READ_FAILED", str(exc))
    return (*parse(raw, task, project, verify_sidecars=verify_sidecars), raw)


def read_state(path, task, project, verify_sidecars=True):
    data, kind, _, raw = snapshot(path, task, project,
                                  verify_sidecars=verify_sidecars)
    return data, kind, hashlib.sha256(raw).hexdigest()


def save(path: Path, data, body, project):
    if not isinstance(body, str):
        bad("INVALID_STATE", "Markdown body must be text")
    common.controls(body)
    data["next_action"] = flow.next_action(data)
    raw = ("---\n" + json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)
           + "\n---\n" + body).encode("utf-8")
    temp = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        written = temp.read_bytes()
        if written != raw:
            bad("TEMP_WRITE_MISMATCH", "Temporary bytes differ")
        parse(written, data["task_id"], project, verify_sidecars=False)
        os.replace(temp, path)
        if path.read_bytes() != raw:
            bad("POST_WRITE_MISMATCH", "Saved bytes differ after replacement")
        return hashlib.sha256(raw).hexdigest()
    except StateError:
        raise
    except OSError as exc:
        bad("ATOMIC_WRITE_FAILED", str(exc))
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def summary(data, digest):
    manifests = data["manifest_meta"]
    return {
        "kind": "v3",
        **{k: data[k] for k in ("verification_goal", "acceptance_ids", "project_requirements", "cancel_cleanup", "l1_files", "confirmation", "evidence_version") if k in data},
        "task_id": data["task_id"],
        "state_version": V,
        "generation": data["generation"],
        "status": data["status"],
        "requirement_revision": data["requirement_revision"],
        "pending_renewal": data.get("pending_renewal", False),
        "test_code_changed": data["test_code_changed"],
        "changed_files": data["changed_files"],
        "manifest_files": manifests["current"]["count"],
        "manifest_sha256": manifests["current"]["sha256"],
        "next_action": flow.next_action(data),
        "route": data["route"],
        "code_review": "self" if flow.local_mode_allowed(data, "reviewing", "self") else "independent",
        "verification": "automated" if data["route"] == "L1" or data.get("review_risk") == "normal" else "independent",
        "sha256": digest,
    }


def input_json(empty=False):
    if INPUT_PATH and INPUT_PATH != "-":
        try:
            raw = Path(INPUT_PATH).read_bytes()
            text = raw.decode("utf-8-sig")
        except (OSError, UnicodeError) as exc:
            bad("INVALID_INPUT_FILE", f"须使用可读 UTF-8 JSON 文件：{exc}")
    else:
        raw = sys.stdin.buffer.read()
        text = None
    if empty and not raw.strip():
        return {}
    try:
        value = common.loads(text if text is not None else common.decode_stdin_bytes(raw))
    except UnicodeDecodeError as exc:
        bad("INVALID_UTF8", str(exc))
    if not isinstance(value, dict):
        bad("INVALID_INPUT", "Input must be an object")
    return value


def op_status(args: argparse.Namespace) -> dict:
    project = common.root(args.root)
    folder = common.directory(project)
    runs = audit.incomplete_runs(project, args.task_id)
    if args.task_id:
        matching = [r for r in runs if r.get("task") == args.task_id]
        if matching and not common.state_path(folder, args.task_id).exists():
            return {"status": "verification_pending", "verification": matching}
        data, kind, digest = read_state(common.state_path(folder, args.task_id),
                                        args.task_id, project)
        facts = {"scope": data["authorization_scope"], "last_stage": data["stage_evidence"][-1:] or [],
                 "repeated_causes": [key for key, count in data["retry_counts"].items() if count >= 2]}
        return {**summary(data, digest), "verification_runs": matching, "facts": facts}
    # 未指定 task_id 时，只读扫描状态目录返回多任务与残留锁总览。
    tasks = []
    settled = []
    locks = []
    if folder.exists():
        for item in sorted(folder.iterdir(), key=lambda p: p.name):
            if item.suffix == ".lock":
                locks.append(item.name)
                continue
            if item.suffix != ".md":
                continue
            task_id = item.stem
            if common.link(item) or not item.is_file() or not common.TASK.fullmatch(task_id):
                tasks.append({
                    "task_id": task_id,
                    "format": "corrupted",
                    "error": "UNSAFE_STATE_PATH",
                    "updated_at": "",
                })
                continue
            try:
                raw = item.read_bytes()
                data, kind, _ = parse(raw, task_id, project, folder)
                if data["status"] == "cancelled" and flow.next_action(data) == "结束":
                    settled.append(task_id)
                    continue
                tasks.append({
                    "task_id": data["task_id"],
                    "format": kind,
                    "route": data["route"],
                    "status": data["status"],
                    **({"cancel_cleanup": data["cancel_cleanup"]["status"]} if "cancel_cleanup" in data else {}),
                    "next_action": flow.next_action(data),
                    "requirement_revision": data["requirement_revision"],
                    "pending_renewal": data.get("pending_renewal", False),
                    "changed_files": len(data.get("changed_files", [])),
                    "updated_at": data.get("updated_at", ""),
                })
            except StateError as exc:
                tasks.append({
                    "task_id": task_id,
                    "format": "corrupted",
                    "error": exc.code,
                    "updated_at": "",
                })
            except OSError as exc:
                tasks.append({
                    "task_id": task_id,
                    "format": "corrupted",
                    "error": str(exc),
                    "updated_at": "",
                })
    tasks.sort(key=lambda row: (row.get("updated_at") or "", row["task_id"]), reverse=True)
    for idx, row in enumerate(tasks, 1):
        row["index"] = idx
    try:
        prof = profile.read_profile(project)
        profile_info = {"present": prof["present"], "stale": prof["stale"]}
    except StateError as exc:
        profile_info = {"present": True, "stale": True, "error": exc.code}
    return {
        "kind": "overview",
        "status": "verification_pending" if runs else ("active_tasks" if tasks else "no_active_task"),
        "verification": runs,
        "count": len(tasks),
        "settled_cancelled": settled,
        "tasks": tasks,
        "locks": locks,
        "profile": profile_info,
        "pending_evolution": evolve.pending_summary(project),
    }


def op_evolve(args):
    project = common.root(args.root)
    request = input_json(empty=True)
    return evolve.op_evolve(project, request)


def op_profile(args):
    project = common.root(args.root)
    if args.write:
        request = input_json()
        return profile.write_profile(project, request)
    input_json(empty=True)
    return profile.read_profile(project)


def op_init(args: argparse.Namespace) -> dict:
    project = common.root(args.root)
    request = input_json()
    data = request.get("state")
    body = request.get("body", "")
    if not isinstance(data, dict) or not isinstance(data.get("task_id"), str):
        bad("INVALID_INPUT", "init requires state.task_id")
    if args.operation == "start":
        data.setdefault("status", "authorized")
        data.setdefault("test_code_changed", "unknown")
        data.setdefault("requirement_revision", 1)
        if "planned_files" not in data:
            scope = data.get("authorization_scope")
            if isinstance(scope, dict) and isinstance(scope.get("files"), list):
                # 仅自动带入具体文件路径，通配符模式保留在 authorization_scope 中。
                data["planned_files"] = [
                    item for item in scope["files"]
                    if isinstance(item, str) and not any(ch in item for ch in "*?[")
                ]
    if data.get("status") != "authorized" or data.get("test_code_changed") != "unknown":
        bad("INVALID_INITIAL_STATE", "A new task starts authorized with unknown test-code status")
    task = data["task_id"]
    handoff = request.get("l1_handoff")
    if "l1_handoff" in request and (args.operation != "start" or data.get("route") != "L2" or not handoff):
        bad("INVALID_HANDOFF", "L1 交接仅用于启动 L2，必须提供原始基线")
    if not common.TASK.fullmatch(task):
        bad("INVALID_TASK_ID", "Task ID contains an invalid character")
    folder = common.directory(project, True)
    path = common.state_path(folder, task)
    scan_root = manifest.normalize_scan_root(project, data.get("scan_root", "."))
    git_check = manifest.git_run(project, "rev-parse", "--is-inside-work-tree", check=False)
    is_git = git_check.returncode == 0 and git_check.stdout.strip() == b"true"
    baseline_type = data.get("baseline_type") or ("git" if is_git else "non_git")
    if baseline_type not in ("git", "non_git") or (baseline_type == "git" and not is_git):
        bad("INVALID_INITIAL_STATE", "baseline_type does not match the project")
    branch, head = manifest.git_branch_head(project) if is_git else (None, None)
    if is_git:
        repo_root = manifest.git_repo_root(project)
        raw_paths, raw_untracked = manifest.git_status_snapshot(repo_root)
        initial_untracked = sorted(manifest.filtered_git_paths(project, repo_root, scan_root, raw_untracked))
        dirty = manifest.filtered_git_paths(project, repo_root, scan_root, raw_paths - raw_untracked, tracked=True)
        baseline_dirty = sorted(dirty.union(initial_untracked))
    else:
        baseline_dirty = []
        initial_untracked = []
    generated = {
        "state_version": V,
        "task_id": task,
        "status": "authorized",
        "route": data.get("route"),
        "project_root": str(project),
        "scan_root": scan_root,
        "baseline_type": baseline_type,
        "scan_version": 2,
        "branch": branch if baseline_type == "git" else None,
        "baseline_head": head if baseline_type == "git" else None,
        "baseline_dirty_files": baseline_dirty,
        "untracked_files": initial_untracked,
        "requirement_revision": data.get("requirement_revision"),
        "planned_files": data.get("planned_files", []),
        "changed_files": [],
        "test_code_changed": "unknown",
        "authorization_scope": data.get("authorization_scope"),
        "authorization_text": data.get("authorization_text"),
        "authorization_time": common.timestamp(),
        "retry_counts": data.get("retry_counts", {}),
        "updated_at": common.timestamp(),
        "last_checkpoint": "authorized",
        "next_action": "requirement_reviewing",
        "generation": 0,
        "blocked_from": None,
    }
    if "verification_goal" in data:
        generated["verification_goal"] = data["verification_goal"]
    if "project_requirements" in data:
        generated["project_requirements"] = verification.validate_requirements(data["project_requirements"])
    if generated["route"] == "L2":
        flow.validate_goal(data)
        flow.validate_authorization_scope(generated["authorization_scope"])
        if not generated["authorization_scope"].get("files"):
            bad("INVALID_INPUT", "请提供授权文件范围")
        generated["confirmation"] = data.get("confirmation")
        interaction.validate_confirmation(generated)
        generated.update(evidence_version=3, acceptance_ids=data.get("acceptance_ids", []),
                         compact=True, delivery_id=uuid.uuid4().hex)
    with lock(folder, task):
        if path.exists() or path.is_symlink():
            bad("ALREADY_EXISTS", "Refusing to replace an existing state")
        current = manifest.build_baseline_manifest(project, generated, repo_root if is_git else None)
        baseline = current
        if handoff:
            baseline = manifest.inherit_l1(project, scan_root, current, handoff, head)
            generated["changed_files"] = manifest.changed(baseline, current)
            if flow.authorization_violations(generated["changed_files"], generated["authorization_scope"]):
                bad("AUTHORIZATION_SCOPE_VIOLATION", "L2 授权必须覆盖升级前的改动")
            generated["l1_files"] = generated["changed_files"]
        meta = manifest.inline_manifest(current)
        generated["manifest_meta"] = {"baseline": manifest.inline_manifest(baseline) if handoff else meta,
                                      "current": {**meta, "generation": 0}}
        generated["stage_evidence"] = [{
            "sequence": 0,
            "from": None,
            "to": "authorized",
            "result": "granted",
            "summary": generated["authorization_text"],
            "basis": [],
            "requirement_revision": generated["requirement_revision"],
            "manifest_sha256": generated["manifest_meta"]["current"]["sha256"],
            "at": common.timestamp(),
            "review_mode": None,
        }]
        validate(generated, project, folder)
        if args.operation == "start":
            if not generated["authorization_scope"].get("files"):
                bad("INVALID_INPUT", "请提供授权文件范围")
            if generated["route"] == "L2":
                risk = data.get("review_risk", "high")
                if risk not in ("normal", "high"):
                    bad("INVALID_INPUT", "review_risk 仅支持 normal 或 high")
                generated["review_risk"] = risk
            generated["compact"] = True
            if generated["route"] == "L1":
                generated["delivery_id"] = uuid.uuid4().hex
            ev = dict(request.get("evidence")) if isinstance(request.get("evidence"), dict) else {}
            ev.setdefault("authorized", f"已确认授权：{generated['authorization_text'][:80]}")
            if generated["route"] == "L1":
                ev.setdefault("requirement_reviewing", "沿用已确认的轻量任务范围")
            request = {**request, "evidence": ev}
            scan = (baseline, current, current, initial_untracked)
            rules = flow.batch(args, generated, request, scan, "implementing")
            digest = save(path, generated, body, project)
            return stage_result(generated, digest, rules)
        digest = save(path, generated, body, project)
    return summary(generated, digest)


def op_ack_baseline_deletion(args):
    project = common.root(args.root)
    request = input_json()
    allowed = {"expected_generation", "path", "reason", "user_confirmed"}
    if request.keys() - allowed:
        bad("INVALID_INPUT", "Unsupported baseline deletion fields")
    if request.get("user_confirmed") is not True:
        bad("USER_CONFIRMATION_REQUIRED", "Baseline deletion requires explicit user confirmation")
    reason = request.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        bad("INVALID_INPUT", "Baseline deletion reason is required")
    ack_path = common.relative(request.get("path"))
    folder = common.directory(project)
    state_path_ = common.state_path(folder, args.task_id)
    with lock(folder, args.task_id):
        data, _, body, _ = snapshot(
            state_path_, args.task_id, project, verify_sidecars=False)
        if (type(request.get("expected_generation")) is not int
                or request["expected_generation"] != data["generation"]):
            bad("STALE_GENERATION", "Read status again before writing")
        if data["status"] in flow.TERMINAL:
            bad("TERMINAL_STATE", "Terminal task cannot change")
        acknowledgements = data.get("baseline_acknowledgements", [])
        if not isinstance(acknowledgements, list):
            bad("INVALID_STATE", "baseline_acknowledgements must be a list")
        if any(row.get("path") == ack_path for row in acknowledgements):
            bad("BASELINE_ALREADY_ACKNOWLEDGED", "Path is already acknowledged")
        if ack_path not in data["untracked_files"] or ack_path not in data["baseline_dirty_files"]:
            bad("BASELINE_NOT_USER_OWNED",
                "Only a pre-existing untracked file can be acknowledged")
        baseline, current = manifest.load_manifests(data)
        if ack_path not in baseline or ack_path not in current:
            bad("BASELINE_PATH_NOT_FOUND", "Path is not in the task baseline")
        if not flow.authorization_violations([ack_path], data["authorization_scope"]):
            bad("BASELINE_PATH_AUTHORIZED",
                "An authorized deletion must go through normal review")
        if manifest.digest_file(project, ack_path) is not None:
            bad("BASELINE_FILE_STILL_EXISTS", "Path still exists; deletion was not observed")

        manifests = data["manifest_meta"]
        new_baseline = dict(baseline)
        acknowledged_digest = new_baseline.pop(ack_path)
        manifests["baseline"] = manifest.inline_manifest(new_baseline)
        manifests["current"] = manifest.inline_manifest(current, data["generation"])
        data["baseline_dirty_files"] = [
            item for item in data["baseline_dirty_files"] if item != ack_path
        ]
        data["untracked_files"] = [
            item for item in data["untracked_files"] if item != ack_path
        ]
        acknowledgements.append({
            "path": ack_path,
            "sha256": acknowledged_digest,
            "reason": reason.strip(),
            "confirmed_at": common.timestamp(),
            "generation": data["generation"],
            "confirmed_by": "user",
        })
        data["baseline_acknowledgements"] = acknowledgements
        data["updated_at"] = common.timestamp()
        validate(data, project, folder)
        digest = save(state_path_, data, body, project)

    _, _, refreshed, _ = manifest.refresh_current_manifest(project, folder, data)
    return {
        **summary(data, digest),
        "acknowledged_path": ack_path,
        "acknowledged_sha256": acknowledged_digest,
        "baseline_files": len(new_baseline),
        "remaining_changes": manifest.changed(new_baseline, refreshed),
        "current_snapshot": state_path_.name,
    }


def settle_cancel(project, data, request):
    """取消后只登记已核实的清理结果，保留终态和原始变更。"""
    if data["status"] != "cancelled" or data.get("cancel_cleanup", {}).get("status") != "pending":
        bad("INVALID_TRANSITION", "仅可核销取消后待清理的任务")
    if type(request.get("expected_generation")) is not int or request["expected_generation"] != data["generation"]:
        bad("STALE_GENERATION", "请核对取消时的任务版本")
    summary_text = request.get("summary")
    if not isinstance(summary_text, str) or not summary_text.strip():
        bad("CLEANUP_PENDING", "须说明测试数据归属、回查及资源释放依据")
    task = data["task_id"]
    record = audit.load(project, task)
    pending = sorted(record.get("pending", [])) if record else []
    # 取消后禁止重新执行业务用例。按原残留标识逐项登记人工回查，保留原报告。
    resolutions = request.get("resolutions", {})
    if (not isinstance(resolutions, dict) or sorted(resolutions) != pending
            or any(not isinstance(v, str) or not v.strip() for v in resolutions.values())
            or (pending and request.get("data_cleanup") != "verified_zero")):
        bad("CLEANUP_PENDING", f"须按原标识逐项提供回查证据：{pending}")
    if request.get("data_cleanup") not in ("none", "verified_zero"):
        bad("CLEANUP_PENDING", "请核实未写入数据或已回查残留为零")
    check_cleanup(request)
    data["updated_at"] = common.timestamp()
    data["cancel_cleanup"] = {"status": "passed", "at": data["updated_at"], "summary": summary_text,
                              "data_cleanup": request["data_cleanup"], "processes": request["processes"],
                              "ports": request["ports"], "resolutions": resolutions}


def op_transition(args: argparse.Namespace) -> dict:
    project = common.root(args.root)
    request = input_json()
    folder = common.directory(project)
    path = common.state_path(folder, args.task_id)
    with lock(folder, args.task_id):
        data, _, body, _ = snapshot(path, args.task_id, project, verify_sidecars=False)
        if args.operation == "settle-cancel":
            reports = project / ".lxl-skills" / "deliveries"
            if common.link(reports):
                bad("UNSAFE_PATH", "交付目录必须是普通目录")
            reports.mkdir(exist_ok=True)
            with common.report_guard(reports, args.task_id, reports / (args.task_id + ".md")):
                manifest.load_manifests(data)
                settle_cancel(project, data, request)
                return summary(data, save(path, data, body, project))
        if args.operation == "transition" and request.get("next_status") in ("blocked", "cancelled"):
            # 暂停和取消保留上次可信快照，避免把外部变化当成已审查内容。
            baseline, previous = manifest.load_manifests(data)
            scan = baseline, previous, previous, data["untracked_files"]
        else:
            scan = manifest.refresh_current_manifest(project, folder, data)
        if args.operation == "transition":
            if data.get("compact") and request.get("next_status", flow.next_action(data)) == "completed":
                bad("INVALID_TRANSITION", "精简任务使用 finish 核对交付")
            rules = flow.advance(args, data, request, scan)
            if data["status"] == "completed":
                verification.check_requirements(data.get("project_requirements", []), request.get("project_checks", []))
            if data["status"] == "cancelled":
                data["cancel_cleanup"] = {"status": "pending"}
        else:
            return compact_step(args, request, data, scan, path, project, body)
        digest = save(path, data, body, project)
        return stage_result(data, digest, rules)


def stage_result(data, digest, rules):
    return {**summary(data, digest), "stage_contract": rules["contract"],
            "required_rules": rules["files"], "rules_sha256": rules["sha256"]}


def finish_test(args):
    """独立验收只接收已有的通过报告，沿用开发任务的清理和保留规则。"""
    project = common.root(args.root)
    request = input_json()
    folder = common.directory(project, True)
    state = common.state_path(folder, args.task_id)
    if not ({"service_verify", "report_sha256", "cleanup", "ports"} & set(request)):
        saved_sv = audit.load_service(project, args.task_id)
        if saved_sv and saved_sv.get("binding") is None:
            request = dict(request, service_verify=saved_sv["result"])
    request = delivery.reconcile(request)
    digest = request.get("report_sha256")
    revision = request.get("requirement_revision", 1)
    if not isinstance(digest, str) or not common.SHA.fullmatch(digest) or type(revision) is not int or revision < 1:
        bad("INVALID_REPORT", "请提供测试报告摘要和有效需求版本")
    with lock(folder, args.task_id):
        if state.exists() or common.link(state) or "report" in request:
            bad("INVALID_REPORT", "独立验收须使用独立任务编号和原始测试报告")
        check_cleanup(request)
        data = {"task_id": args.task_id, "requirement_revision": revision, "delivery_id": digest,
                "generation": 0, "manifest_meta": {"current": {"sha256": digest}}, "stage_evidence": []}
        if "project_requirements" in request:
            data["project_requirements"] = request["project_requirements"]
        report = delivery.deliver(project, data, request)
        out = {"task_id": args.task_id, "status": "completed", "report": report}
        pending = evolve.pending_summary(project)
        if pending.get("threshold_reached"):
            out["evolution_notice"] = pending
        return out


def compact_step(args, request, data, scan, path, project, body):
    if not data.get("compact") or request.get("expected_generation") != data["generation"]:
        bad("STALE_GENERATION", "请核对任务及版本")
    reviewing = args.operation == "review"
    if reviewing and data["status"] not in ("implementing", "reviewing", "test_preparation", "test_reviewing"):
        bad("INVALID_TRANSITION", "当前阶段无法提交审查")
    if "escalate_reason" in request:
        reason = request["escalate_reason"]
        if data["route"] != "L2" or not isinstance(reason, str) or not reason.strip():
            bad("INVALID_INPUT", "请提供 L2 风险升级原因")
        if data.get("review_risk") == "normal":
            data.update(review_risk="high", normal_until=data["generation"], escalate_reason=reason.strip())
            if data["status"] in ("verifying", "test_preparation", "test_reviewing"):
                # 风险变化使原审查失效，返回实施重新提交独立审查。
                step = {"expected_generation": data["generation"], "next_status": "implementing",
                        "evidence": {"completed_stage": data["status"], "result": "repair_required",
                                     "cause": "风险升级", "summary": reason.strip()}}
                rules = flow.advance(args, data, step, scan, risk_escalation=True)
                return stage_result(data, save(path, data, body, project), rules)
    if not reviewing and data["status"] != "verifying" and not (
            data["route"] == "L1" and data["status"] == "implementing"):
        bad("INVALID_TRANSITION", "请先完成审查")
    end = "verifying" if reviewing else "completed"
    rules = flow.batch(args, data, request, scan, end)
    if data["status"] != "completed":
        return stage_result(data, save(path, data, body, project), rules)
    if not ({"service_verify", "report_sha256", "cleanup", "ports"} & set(request)):
        saved_sv = audit.load_service(project, args.task_id)
        if saved_sv and saved_sv.get("binding") == audit.binding(project, args.task_id):
            request = dict(request, service_verify=saved_sv["result"])
    request = delivery.reconcile(request, data.get("verification_goal"), data["authorization_scope"])
    if data["route"] == "L1":
        verification.check_requirements(data.get("project_requirements", []), request.get("project_checks", []))
    check_cleanup(request)
    validate(data, project, path.parent)
    if "delivery_id" not in data:
        data["delivery_id"] = hashlib.sha256(path.read_bytes()).hexdigest()
    report = delivery.deliver(project, data, request) if data["route"] == "L2" else None
    try:
        path.unlink()
    except OSError as exc:
        bad("CLEANUP_PENDING", f"请按原输入重试清理检查点：{exc}")
    out = {"task_id": args.task_id, "status": "completed", "report": report}
    pending = evolve.pending_summary(project)
    if pending.get("threshold_reached"):
        out["evolution_notice"] = pending
    return out


def op_check(args):
    diagnostics = getattr(args, "diagnostics", False)
    started = time.perf_counter() if diagnostics else None
    project = common.root(args.root)
    input_json(empty=True)
    input_done = time.perf_counter() if diagnostics else None
    folder = common.directory(project)
    data, _, digest = read_state(common.state_path(folder, args.task_id), args.task_id, project,
                                 verify_sidecars=False)
    state_loaded = time.perf_counter() if diagnostics else None
    baseline, checkpoint, current, current_untracked = manifest.refresh_current_manifest(
        project, folder, data)
    scanned = time.perf_counter() if diagnostics else None
    difference = manifest.changed(checkpoint, current)
    acknowledged = {
        row["path"] for row in data.get("baseline_acknowledgements", [])
    }
    actionable_difference = [path for path in difference if path not in acknowledged]
    acknowledged_difference = [path for path in difference if path in acknowledged]
    violations = flow.authorization_violations(manifest.changed(baseline, current),
                                          data["authorization_scope"])
    decision_ready = time.perf_counter() if diagnostics else None
    result = {
        **summary(data, digest),
        "current_manifest_sha256": (manifest.manifest_digest(current) if difference
                                    else data["manifest_meta"]["current"]["sha256"]),
        "manifest_matches_checkpoint": not actionable_difference,
        "changed_since_checkpoint": actionable_difference,
        "acknowledged_since_checkpoint": acknowledged_difference,
        "untracked_files": current_untracked,
        "authorization_violations": violations,
    }
    if diagnostics:
        shadow_started = time.perf_counter()
        shadow_detection = manifest.shadow_paths(project, data, current)
        shadow_finished = time.perf_counter()
        result["diagnostics"] = {
            "shadow_detection": shadow_detection,
            "cleanup_contract": {
                "process_exit": "caller_evidence_required",
                "legacy_ports": "tcp_bind_probe_only",
                "udp": "caller_evidence_required",
            },
            "timing_ms": {
                # 保留旧字段，新增阶段字段只在显式诊断时返回，不改变普通判定。
                "input": round((input_done - started) * 1000, 3),
                "state_read": round((state_loaded - input_done) * 1000, 3),
                "manifest_refresh": round((scanned - state_loaded) * 1000, 3),
                "decision": round((decision_ready - scanned) * 1000, 3),
                "shadow_detection": round((shadow_finished - shadow_started) * 1000, 3),
                "read_and_scan": round((scanned - started) * 1000, 3),
                "total": round((time.perf_counter() - started) * 1000, 3),
            },
        }
    return result


# Stable narrow aliases used by existing tests and host adapters.
state_dir = common.directory
state_file = common.state_path
safe_relative = common.relative
decode_json = common.loads
atomic_save = save


def parse_state_bytes(raw, task, project):
    data, kind, body = parse(raw, task, project)
    return ((data, body), kind)


def main():
    global INPUT_PATH
    if sys.version_info < (3, 11):
        bad("PYTHON_VERSION", "Python 3.11 or newer is required")
    parser = argparse.ArgumentParser(
        description="Validate lxl-skills v3 checkpoints",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Minimal stdin JSON examples:\n"
            "  start (--root <dir>):\n"
            '    {"state":{"task_id":"demo-1","route":"L1","authorization_scope":{"files":["a.cs"]},"authorization_text":"..."},'
            '"evidence":{"authorized":"已获授权","requirement_reviewing":"已复核"}}\n'
            "  finish L1 (--root <dir> --task-id demo-1):\n"
            '    {"expected_generation":2,"test_code_changed":false,"evidence":{"implementing":"已构建","reviewing":{"result":"passed","quality":"passed","basis":["a.cs"],"summary":"自检通过"},"verifying":"验收通过"},'
            '"cleanup":"passed","processes":"exited","ports":[8080]}\n'
            "  finish L2 (--root <dir> --task-id demo-1; use report_sha256 if http_suite.py wrote report):\n"
            '    {"expected_generation":4,"evidence":{"verifying":{"result":"passed","review_mode":"automated","summary":"验收通过"}},'
            '"cleanup":"passed","processes":"exited","ports":[8080],'
            '"business_checks":[{"acceptance_id":"AC-01","expected":"3","actual":"3","source":"实测输出","passed":true}],'
            '"report":"# 交付报告\\n..."}\n'
        ),
    )
    parser.add_argument("operation", choices=(
        "start", "review", "finish", "finish-test", "status", "init", "transition", "check",
        "ack-baseline-deletion", "settle-cancel", "profile", "evolve", "reply"))
    parser.add_argument("--root")
    parser.add_argument("--input", default="-", help="UTF-8 JSON 文件，或 - 从 stdin 读取；Windows 优先文件输入")
    parser.add_argument("--task-id")
    parser.add_argument("--full-rules", action="store_true")
    parser.add_argument("--diagnostics", action="store_true", help="附加命令耗时；check 另含只读影子检测与阶段耗时，不改变判定")
    parser.add_argument("--write", action="store_true", help="profile 授权后写入项目画像")
    args = parser.parse_args()
    INPUT_PATH = args.input
    if args.operation != "reply" and not args.root:
        bad("INVALID_INPUT", "--root is required")
    if args.write and args.operation != "profile":
        bad("INVALID_INPUT", "--write 仅用于 profile")
    if args.operation not in ("init", "start", "status", "profile", "evolve", "reply") and not args.task_id:
        bad("INVALID_INPUT", "--task-id is required")
    operation_started = time.perf_counter() if args.diagnostics else None
    result = {
        "status": op_status,
        "init": op_init,
        "start": op_init,
        "review": op_transition,
        "finish": op_transition,
        "finish-test": finish_test,
        "transition": op_transition,
        "settle-cancel": op_transition,
        "check": op_check,
        "ack-baseline-deletion": op_ack_baseline_deletion,
        "profile": op_profile,
        "evolve": op_evolve,
        "reply": lambda _: interaction.parse_reply(input_json()),
    }[args.operation](args)
    if args.operation in ("finish", "finish-test") and result["status"] == "completed":
        common.remove_empty(common.root(args.root) / ".lxl-skills" / "state")
    if args.diagnostics and args.operation != "check":
        # 耗时仅附加到返回值，不写入检查点，避免干扰状态摘要和旧报告。
        result["diagnostics"] = {"timing_ms": {
            "operation": round((time.perf_counter() - operation_started) * 1000, 3),
        }}
    return result


if __name__ == "__main__":
    try:
        print(json.dumps({"ok": True, "result": main()}, ensure_ascii=True,
                         separators=(",", ":")))
    except StateError as exc:
        print(json.dumps({"ok": False, "error": {"code": exc.code, "message": str(exc)}},
                         ensure_ascii=True, separators=(",", ":")))
        raise SystemExit(2)
    except Exception:
        print(json.dumps({"ok": False, "error": {
            "code": "INTERNAL_ERROR",
            "message": "Unexpected failure; state was not reported as saved."}},
            ensure_ascii=True, separators=(",", ":")))
        raise SystemExit(2)
