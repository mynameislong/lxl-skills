"""轻量经验与回归草案管理：静默记录、阈值提醒、冲突检测与分级合并。"""
from __future__ import annotations

import json
import os
import re
import tempfile
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import common

DEFAULT_NOTICE_COUNT = 3
DEFAULT_NOTICE_DAYS = 7
EXPIRE_DAYS = 30
DRAFT_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
MODULE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SECRET_PATTERNS = (
    re.compile(r"(?i)\b(?:password|passwd|pwd|secret|token|apikey|api_key|requirepass|accountkey)\s*=\s*(?!\*\*\*|\[REDACTED\])[^;,\s\"']{3,}"),
    re.compile(r"(?i)\b(?:bearer|basic)\s+(?!\*\*\*|\[REDACTED\])[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)([a-zA-Z][a-zA-Z0-9+.-]*://[^:/@\s]+:)(?!\*\*\*|\[REDACTED\])[^@\s]{3,}@"),
)


def _ensure_safe_dir(project: Path, *parts: str, create: bool = False) -> Path:
    current = project
    for part in parts:
        current /= part
        if current.exists() or current.is_symlink():
            if common.link(current) or not current.is_dir():
                common.bad("UNSAFE_EVOLVE_PATH", str(current))
        elif create:
            try:
                current.mkdir()
            except FileExistsError:
                if common.link(current) or not current.is_dir():
                    common.bad("UNSAFE_EVOLVE_PATH", str(current))
            except OSError as exc:
                common.bad("EVOLVE_WRITE_FAILED", str(exc))
        else:
            continue
        if current.exists():
            try:
                if not current.resolve(strict=True).is_relative_to(project):
                    common.bad("UNSAFE_EVOLVE_PATH", "Evolve directory escapes project root")
            except OSError as exc:
                common.bad("UNSAFE_EVOLVE_PATH", str(exc))
    return current


def _atomic_write_text(folder: Path, filename: str, text: str) -> Path:
    path = folder / filename
    if path.is_symlink() or (path.exists() and not path.is_file()):
        common.bad("UNSAFE_EVOLVE_PATH", str(path))
    fd, name = tempfile.mkstemp(dir=folder, prefix=".evolve-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(text.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    return path


def _has_obvious_secret(value) -> bool:
    if isinstance(value, str):
        return any(p.search(value) for p in SECRET_PATTERNS)
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str) and k.lower() in ("authorization", "proxy-authorization", "cookie", "set-cookie"):
                if isinstance(v, str) and v.strip() and v.strip() not in ("***", "[REDACTED]") and "{{" not in v:
                    return True
            if _has_obvious_secret(v):
                return True
        return False
    if isinstance(value, list):
        return any(_has_obvious_secret(item) for item in value)
    return False


def _parse_ts(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _parse_md_draft(path: Path) -> dict:
    raw = common.read_regular(path, "INVALID_DRAFT").decode("utf-8", errors="replace")
    meta = {}
    body = raw
    m = re.match(r"\A---\r?\n(.*?)\r?\n---\r?\n?", raw, re.S)
    if m:
        body = raw[m.end():].strip()
        try:
            loaded = json.loads(m.group(1))
            if isinstance(loaded, dict):
                meta = loaded
        except json.JSONDecodeError:
            meta = {}
    draft_id = str(meta.get("id") or path.stem)
    kind = str(meta.get("kind") or "improvement")
    if kind not in ("knowledge", "improvement"):
        kind = "improvement"
    risk = str(meta.get("risk") or ("skill_high" if kind == "improvement" else "review_medium"))
    if risk not in ("auto_low", "review_medium", "skill_high"):
        risk = "skill_high" if kind == "improvement" else "review_medium"
    created_dt = _parse_ts(meta.get("created_at"))
    if created_dt is None:
        created_dt = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    return {
        "id": draft_id,
        "kind": kind,
        "risk": risk,
        "title": str(meta.get("title") or draft_id),
        "scope": str(meta.get("scope") or "project"),
        "task_id": meta.get("task_id"),
        "evidence": meta.get("evidence") or "",
        "created_at": created_dt.isoformat(timespec="seconds"),
        "path": path,
        "body": body,
    }


def check_draft_ids(cases, cleanup):
    if not isinstance(cleanup, list):
        common.bad("INVALID_DRAFT", "cleanup 必须是数组")
    seen = set()
    for row in cases + cleanup:
        key = row.get("id") if isinstance(row, dict) else None
        if not isinstance(key, str) or not DRAFT_ID.fullmatch(key) or key in seen:
            common.bad("INVALID_DRAFT", "业务和清理用例须有有效、唯一的编号")
        seen.add(key)


def _parse_suite_draft(path: Path) -> dict:
    raw = common.read_regular(path, "INVALID_DRAFT").decode("utf-8")
    data = common.loads(raw)
    if not isinstance(data, dict):
        common.bad("INVALID_DRAFT", f"套件草案必须是 JSON 对象：{path.name}")
    module = data.get("module")
    if not isinstance(module, str) or not MODULE_NAME.fullmatch(module):
        module = path.stem.split("-", 1)[0]
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        common.bad("INVALID_DRAFT", f"套件草案缺少非空 cases：{path.name}")
    if not MODULE_NAME.fullmatch(module):
        common.bad("INVALID_DRAFT", "无效模块")
    cleanup = data.get("cleanup", [])
    check_draft_ids(cases, cleanup)
    created_dt = _parse_ts(data.get("created_at"))
    if created_dt is None:
        created_dt = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    return {
        "id": str(data.get("id") or path.stem),
        "kind": "suite",
        "requires_external_cleanup": data.get("requires_external_cleanup") is True,
        "risk": "review_medium" if data.get("requires_external_cleanup") or data.get("cleanup") or any(
            not isinstance(c, dict) or c.get("mode") != "read_only" or c.get("method") not in ("GET", "HEAD")
            for c in cases) else "auto_low",
        "module": module,
        "title": str(data.get("title") or f"{module} 新增 {len(cases)} 条回归用例"),
        "task_id": data.get("task_id"),
        "config_source": data.get("config_source"),
        "cases": cases,
        "cleanup": cleanup,
        "created_at": created_dt.isoformat(timespec="seconds"),
        "path": path,
    }


def _load_existing_suite_ids(project: Path, module: str) -> set[str]:
    suite_path = project / ".lxl-skills" / "suites" / f"{module}.json"
    if not suite_path.exists() or common.link(suite_path) or not suite_path.is_file():
        return set()
    try:
        data = common.loads(suite_path.read_bytes().decode("utf-8"))
        return {
            c["id"] for c in (data.get("cases") or []) + (data.get("cleanup") or [])
            if isinstance(c, dict) and isinstance(c.get("id"), str)
        }
    except Exception:
        return set()


def _load_knowledge_text(project: Path) -> str:
    path = project / ".lxl-skills" / "knowledge.md"
    if not path.exists() or common.link(path) or not path.is_file():
        return ""
    try:
        return path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _scan_drafts(project: Path, *, now: datetime | None = None,
                 notice_count: int = DEFAULT_NOTICE_COUNT,
                 notice_days: int = DEFAULT_NOTICE_DAYS) -> dict:
    now = now or datetime.now(timezone.utc)
    items = []
    imp_dir = project / ".lxl-skills" / "improvements"
    if imp_dir.exists() and not common.link(imp_dir) and imp_dir.is_dir():
        knowledge_text = _load_knowledge_text(project)
        for p in sorted(imp_dir.glob("*.md"), key=lambda x: x.name):
            if common.link(p) or not p.is_file():
                continue
            item = _parse_md_draft(p)
            item["rel_path"] = p.relative_to(project).as_posix()
            created = _parse_ts(item["created_at"]) or now
            age_days = max(0, (now - created).days)
            item["age_days"] = age_days
            item["expired"] = age_days >= EXPIRE_DAYS
            item["conflict"] = None
            if item["kind"] == "knowledge" and f"<!-- draft:{item['id']} -->" in knowledge_text:
                item["conflict"] = "duplicate_id"
            elif item["kind"] == "knowledge" and item["title"] and f"### {item['title']}" in knowledge_text:
                item["conflict"] = "duplicate_title"
            items.append(item)

    module_ids = {}
    draft_dir = project / ".lxl-skills" / "suites" / "_drafts"
    if draft_dir.exists() and not common.link(draft_dir) and draft_dir.is_dir():
        for p in sorted(draft_dir.glob("*.json"), key=lambda x: x.name):
            if common.link(p) or not p.is_file():
                continue
            try:
                item = _parse_suite_draft(p)
            except (common.StateError, UnicodeError, OSError) as exc:
                items.append({
                    "id": p.stem,
                    "kind": "suite",
                    "risk": "review_medium",
                    "title": f"损坏草案：{p.name}",
                    "rel_path": p.relative_to(project).as_posix(),
                    "created_at": now.isoformat(timespec="seconds"),
                    "age_days": 0,
                    "expired": False,
                    "conflict": getattr(exc, "code", "INVALID_DRAFT"),
                    "path": p,
                })
                continue
            item["rel_path"] = p.relative_to(project).as_posix()
            created = _parse_ts(item["created_at"]) or now
            age_days = max(0, (now - created).days)
            item["age_days"] = age_days
            item["expired"] = age_days >= EXPIRE_DAYS
            module = item["module"]
            if module not in module_ids:
                module_ids[module] = _load_existing_suite_ids(project, module)
            existing_ids = module_ids[module]
            overlap = sorted({
                c["id"] for c in item["cases"] + item["cleanup"]
                if isinstance(c, dict) and isinstance(c.get("id"), str) and c["id"] in existing_ids
            })
            if overlap:
                item["conflict"] = f"case_id_exists:{','.join(overlap)}"
                item["risk"] = "review_medium"
            else:
                item["conflict"] = None
            items.append(item)

    active = [i for i in items if not i["expired"]]
    expired = [i for i in items if i["expired"]]
    oldest_days = max((i["age_days"] for i in active), default=0)
    count = len(items)
    threshold_reached = len(active) >= notice_count or oldest_days >= notice_days or len(expired) > 0
    return {
        "items": items,
        "count": count,
        "active_count": len(active),
        "expired_count": len(expired),
        "oldest_age_days": oldest_days,
        "notice_count_threshold": notice_count,
        "notice_days_threshold": notice_days,
        "threshold_reached": threshold_reached,
    }


def _public_item(item: dict) -> dict:
    return {
        k: v for k, v in item.items()
        if k not in ("path", "cases", "cleanup")
    } | ({"case_count": len(item["cases"])} if "cases" in item else {})


def pending_summary(project: Path) -> dict:
    """供 status / finish 复用的轻量只读待审统计，避免阻塞主流程。"""
    try:
        scan = _scan_drafts(project)
    except Exception:
        return {"count": 0, "threshold_reached": False}
    counts = {
        "auto_low": sum(1 for i in scan["items"] if not i["expired"] and i["risk"] == "auto_low"),
        "review_medium": sum(1 for i in scan["items"] if not i["expired"] and i["risk"] == "review_medium"),
        "skill_high": sum(1 for i in scan["items"] if not i["expired"] and i["risk"] == "skill_high"),
        "expired": scan["expired_count"],
    }
    out = {
        "count": scan["count"],
        "oldest_age_days": scan["oldest_age_days"],
        "threshold_reached": scan["threshold_reached"],
        "by_risk": counts,
    }
    if scan["threshold_reached"]:
        out["hint"] = (
            f"检测到 {scan['count']} 份待审经验/回归草案（绿灯 {counts['auto_low']} / "
            f"待确认 {counts['review_medium']} / 技能自身 {counts['skill_high']} / "
            f"过期 {counts['expired']}），可运行 checkpoint.py evolve --root <项目> 查看清单"
        )
    return out


def _archive_draft(project: Path, item: dict) -> str:
    src: Path = item["path"]
    base_dir = _ensure_safe_dir(project, ".lxl-skills", "improvements", "_archive", create=True)
    dest = base_dir / f"{item['kind']}-{src.name}"
    if dest.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest = base_dir / f"{item['kind']}-{stamp}-{src.name}"
    os.replace(src, dest)
    return dest.relative_to(project).as_posix()


def _plan_module(target, items, allow_overwrite):
    if __package__ and "." in __package__:
        from .. import http_suite
    else:
        import http_suite
    existing = {"schema_version": 1, "cases": []}
    if target.exists() or common.link(target):
        existing = common.loads(common.read_regular(target, "INVALID_SUITE").decode("utf-8"))
        if not isinstance(existing, dict) or not isinstance(existing.get("cases"), list):
            common.bad("INVALID_SUITE", f"现有套件格式无效：{target.name}")
        check_draft_ids(existing["cases"], existing.get("cleanup", []))
    existing_map = {row["id"]: idx for idx, row in enumerate(existing["cases"])}
    clean_ids = {row["id"] for row in existing.get("cleanup", [])}
    seen, results = set(), []
    for item in items:
        ids = {c["id"] for c in item["cases"] + item["cleanup"]}
        if seen & ids:
            common.bad("SUITE_CONFLICT", f"{target.name} 批内编号冲突：{sorted(seen & ids)}")
        seen.update(ids)
        if item.get("config_source"):
            if existing.get("config_source") and existing["config_source"] != item["config_source"]:
                common.bad("SUITE_CONFLICT", f"{target.name} 配置来源不同，须先核实所属服务")
            existing["config_source"] = item["config_source"]
        if item.get("requires_external_cleanup"):
            existing["requires_external_cleanup"] = True
        if any("retry_cleanup" in row or "resolves_cleanup" in row for row in item["cleanup"]):
            common.bad("INVALID_DRAFT", "历史核销或重试删除不可合入回归套件")
        if _has_obvious_secret(item):
            common.bad("SECRET_DETECTED", "回归草案未脱敏")
        added = 0
        updated = 0
        for case in item["cases"]:
            cid = case.get("id")
            if cid in existing_map:
                if not allow_overwrite:
                    common.bad("SUITE_CONFLICT", f"用例 {cid} 已存在于 {target.name}，覆盖需 user_confirmed 与 allow_overwrite=true")
                existing["cases"][existing_map[cid]] = case
                updated += 1
            else:
                existing_map[cid] = len(existing["cases"])
                existing["cases"].append(case)
                added += 1
        if item.get("cleanup"):
            cur_cleanup = existing.setdefault("cleanup", [])
            for citem in item["cleanup"]:
                if not isinstance(citem, dict) or citem.get("id") in clean_ids:
                    common.bad("SUITE_CONFLICT", "清理编号冲突，须先改名并同步依赖")
                cur_cleanup.append(citem)
                clean_ids.add(citem.get("id"))
        results.append(dict(id=item["id"], action="merged_suite", added=added, updated=updated))
    external = existing.get("requires_external_cleanup") is True
    try:
        http_suite.validate_plan(dict(existing, _nested_service=external, _external_cleanup=external), allow_large=True)
    except http_suite.SuiteError as exc:
        common.bad(exc.code, str(exc))
    return json.dumps(existing, ensure_ascii=False, indent=2) + "\n", results


def _merge_suites(project, items, *, allow_overwrite=False):
    """所有模块先预演再按模块原子写入，保持锁顺序一致。"""
    if not items:
        return {}
    folder = _ensure_safe_dir(project, ".lxl-skills", "suites", create=True)
    groups = {}
    for item in items:
        groups.setdefault(folder / (item["module"] + ".json"), []).append(item)
    results = {}
    written = []
    with ExitStack() as locks:
        plans = {}
        for target in sorted(groups):
            locks.enter_context(common.lock(folder, f"suite-{target.stem}"))
            plans[target] = _plan_module(target, groups[target], allow_overwrite)
        try:
            for target, (text, rows) in plans.items():
                _atomic_write_text(folder, target.name, text)
                written.append(target.name)
                for item, row in zip(groups[target], rows, strict=True):
                    row.update(target=target.relative_to(project).as_posix(), archived=_archive_draft(project, item))
                    results[item["id"]] = row
        except (OSError, common.StateError) as exc:
            remaining = [item["id"] for item in items if item["id"] not in results]
            common.bad("MERGE_INCOMPLETE", f"已写入 {written}，尚未归档 {remaining}，请核对后继续：{exc}")
    return results


def _merge_knowledge_item(project: Path, item: dict) -> dict:
    lxl_dir = _ensure_safe_dir(project, ".lxl-skills", create=True)
    target = lxl_dir / "knowledge.md"
    with common.lock(lxl_dir, "knowledge"):
        current = _load_knowledge_text(project)
        marker = f"<!-- draft:{item['id']} -->"
        if marker in current:
            archived = _archive_draft(project, item)
            return {
                "id": item["id"],
                "action": "skipped_duplicate",
                "target": ".lxl-skills/knowledge.md",
                "archived": archived,
            }
        date_str = item["created_at"][:10]
        section_lines = [
            marker,
            f"### {item['title']}",
            f"- 范围：`{item['scope']}` ｜ 来源任务：`{item.get('task_id') or 'manual'}` ｜ 记录日期：`{date_str}`",
        ]
        if item.get("evidence"):
            section_lines.append(f"- 依据：{item['evidence']}")
        if item.get("body"):
            section_lines.extend(["", item["body"]])
        block = "\n".join(section_lines).rstrip() + "\n"
        if not current.strip():
            merged = "# 项目经验库\n\n" + block
        else:
            merged = current.rstrip() + "\n\n" + block
        _atomic_write_text(lxl_dir, "knowledge.md", merged)
    archived = _archive_draft(project, item)
    return {
        "id": item["id"],
        "action": "merged_knowledge",
        "target": ".lxl-skills/knowledge.md",
        "archived": archived,
    }


def op_evolve(project: Path, request: dict) -> dict:
    action = request.get("action") or "status"
    if action == "status":
        notice_count = request.get("notice_count", DEFAULT_NOTICE_COUNT)
        notice_days = request.get("notice_days", DEFAULT_NOTICE_DAYS)
        if type(notice_count) is not int or notice_count < 1:
            common.bad("INVALID_INPUT", "notice_count 须为正整数")
        if type(notice_days) is not int or notice_days < 1:
            common.bad("INVALID_INPUT", "notice_days 须为正整数")
        scan = _scan_drafts(project, notice_count=notice_count, notice_days=notice_days)
        return {
            "action": "status",
            "count": scan["count"],
            "active_count": scan["active_count"],
            "expired_count": scan["expired_count"],
            "oldest_age_days": scan["oldest_age_days"],
            "threshold_reached": scan["threshold_reached"],
            "items": [_public_item(i) for i in scan["items"]],
        }

    if action == "record":
        kind = request.get("kind")
        draft_id = request.get("id")
        if kind not in ("knowledge", "improvement", "suite"):
            common.bad("INVALID_INPUT", "record.kind 仅支持 knowledge / improvement / suite")
        if not isinstance(draft_id, str) or not DRAFT_ID.fullmatch(draft_id):
            common.bad("INVALID_INPUT", "record.id 须匹配 [A-Za-z0-9_-]{1,80}")
        if _has_obvious_secret(request):
            common.bad("SECRET_DETECTED", "草案包含疑似明文敏感信息，已拒绝落盘，请脱敏后重试")
        created_at = request.get("created_at") or common.timestamp()
        common.time_ok(created_at, "created_at")
        if kind == "suite":
            module = request.get("module")
            if not isinstance(module, str) or not MODULE_NAME.fullmatch(module):
                common.bad("INVALID_INPUT", "suite 草案需要合法 module 名")
            cases = request.get("cases")
            if not isinstance(cases, list) or not cases:
                common.bad("INVALID_INPUT", "suite 草案需要非空 cases 数组")
            folder = _ensure_safe_dir(project, ".lxl-skills", "suites", "_drafts", create=True)
            payload = {
                "schema_version": 1,
                "id": draft_id,
                "module": module,
                "title": str(request.get("title") or f"{module} 新增 {len(cases)} 条回归用例"),
                "task_id": request.get("task_id"),
                "config_source": request.get("config_source"),
                "created_at": created_at,
                "cases": cases,
            }
            check_draft_ids(cases, request.get("cleanup", []))
            if request.get("requires_external_cleanup") is True:
                payload["requires_external_cleanup"] = True
            if request.get("cleanup"):
                payload["cleanup"] = request["cleanup"]
            path = _atomic_write_text(folder, f"{module}-{draft_id}.json", json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            return {"action": "record", "kind": kind, "id": draft_id, "path": path.relative_to(project).as_posix()}
        title = request.get("title")
        if not isinstance(title, str) or not title.strip():
            common.bad("INVALID_INPUT", "草案需要非空 title")
        body = request.get("body") or ""
        if not isinstance(body, str):
            common.bad("INVALID_INPUT", "草案 body 须为字符串")
        risk = "skill_high" if kind == "improvement" else "review_medium"
        folder = _ensure_safe_dir(project, ".lxl-skills", "improvements", create=True)
        header = {
            "id": draft_id,
            "kind": kind,
            "risk": risk,
            "title": title.strip(),
            "scope": str(request.get("scope") or "project"),
            "task_id": request.get("task_id"),
            "evidence": str(request.get("evidence") or ""),
            "created_at": created_at,
        }
        text = "---\n" + json.dumps(header, ensure_ascii=False, indent=2) + "\n---\n\n" + body.strip() + "\n"
        path = _atomic_write_text(folder, f"{draft_id}.md", text)
        return {"action": "record", "kind": kind, "id": draft_id, "risk": risk, "path": path.relative_to(project).as_posix()}

    if action == "auto-merge-low":
        scan = _scan_drafts(project)
        candidates = [item for item in scan["items"] if not item["expired"] and item["kind"] == "suite"
                      and item["risk"] == "auto_low" and not item["conflict"]]
        if len({item["id"] for item in candidates}) != len(candidates):
            common.bad("SUITE_CONFLICT", "自动合并草案编号重复")
        results = list(_merge_suites(project, candidates).values())
        for item in scan["items"]:
            if item["expired"]:
                archived = _archive_draft(project, item)
                results.append({"id": item["id"], "action": "archived_expired", "archived": archived})
        return {"action": "auto-merge-low", "processed": results, "remaining": pending_summary(project)}

    if action == "apply":
        merge_ids = request.get("merge_ids") or []
        discard_ids = request.get("discard_ids") or []
        if not isinstance(merge_ids, list) or not isinstance(discard_ids, list):
            common.bad("INVALID_INPUT", "merge_ids 和 discard_ids 须为字符串数组")
        if not merge_ids and not discard_ids:
            common.bad("INVALID_INPUT", "至少指定一个 merge_ids 或 discard_ids")
        scan = _scan_drafts(project)
        by_id = {i["id"]: i for i in scan["items"]}
        selected = merge_ids + discard_ids
        if any(not isinstance(key, str) for key in selected):
            common.bad("INVALID_INPUT", "草案编号须为字符串")
        if len(selected) != len(set(selected)) or any(
                sum(row["id"] == key for row in scan["items"]) > 1 for key in selected):
            common.bad("SUITE_CONFLICT", "草案编号重复，须先核对归属")
        missing = [x for x in (*merge_ids, *discard_ids) if x not in by_id]
        if missing:
            common.bad("DRAFT_NOT_FOUND", f"未找到草案：{missing}")
        confirmed = request.get("user_confirmed") is True
        allow_overwrite = request.get("allow_overwrite") is True
        # 先整批预检，避免部分合并后才因高风险或未确认报错。
        for did in merge_ids:
            item = by_id[did]
            if item["kind"] == "suite" and "cases" not in item:
                common.bad("INVALID_DRAFT", "请先修复损坏的回归草案")
            if item["risk"] == "skill_high" or item["kind"] == "improvement":
                common.bad(
                    "SKILL_SELF_EDIT_FORBIDDEN",
                    f"草案 {did} 涉及技能自身规则或脚本，禁止自动合入；请人工审核后修改源码并运行 Validate + selftest.py",
                )
            if item["risk"] != "auto_low" and not confirmed:
                common.bad("USER_CONFIRMATION_REQUIRED", f"合并 {did}（{item['risk']}）需要 user_confirmed=true")
            if item.get("conflict") and item["kind"] == "suite" and (not confirmed or not allow_overwrite):
                common.bad("SUITE_CONFLICT", f"套件草案 {did} 存在冲突（{item['conflict']}），需 user_confirmed=true 且 allow_overwrite=true")
        suites = [by_id[did] for did in merge_ids if by_id[did]["kind"] == "suite"]
        merged = _merge_suites(project, suites, allow_overwrite=confirmed and allow_overwrite)
        processed = []
        for did in merge_ids:
            item = by_id[did]
            if item["kind"] == "suite":
                processed.append(merged[did])
            elif item["kind"] == "knowledge":
                processed.append(_merge_knowledge_item(project, item))
        for did in discard_ids:
            archived = _archive_draft(project, by_id[did])
            processed.append({"id": did, "action": "archived", "archived": archived})
        return {"action": "apply", "processed": processed, "remaining": pending_summary(project)}

    common.bad("INVALID_INPUT", f"不支持的 evolve action：{action!r}")
