"""对比任务基线和磁盘内容，兼容内嵌清单与旧外置清单。"""
import hashlib
import json
import os
import stat
import subprocess
from pathlib import Path, PurePosixPath

from .common import SHA, StateError, bad, is_link, link, loads, read_regular, relative

INTERNAL = {".git", ".hg", ".svn", ".lxl-skills"}
SKIP_DIRS = {".git", ".hg", ".svn", ".lxl-skills", "node_modules", ".venv", "venv",
             "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "coverage",
             ".next", ".nuxt", "dist", "build", "bin", "obj", "target"}


def manifest(value, field="manifest"):
    if not isinstance(value, dict):
        bad("INVALID_STATE", f"{field} must map paths to SHA-256")
    for path, digest in value.items():
        relative(path)
        if not isinstance(digest, str) or not SHA.fullmatch(digest):
            bad("INVALID_STATE", f"Invalid SHA-256 at {path}")
    return value


def ordered_manifest(value):
    manifest(value)
    return {key: value[key] for key in sorted(value)}


def manifest_bytes(value):
    manifest(value)
    return _canonical_bytes(value)


def _canonical_bytes(value):
    """只用于已校验清单，序列化器一次排序即可生成稳定摘要。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def manifest_digest(value):
    return hashlib.sha256(manifest_bytes(value)).hexdigest()


def changed(old, new):
    return sorted(path for path in old.keys() | new.keys() if old.get(path) != new.get(path))


def expected_manifest_name(task, kind, generation=None):
    if kind == "baseline":
        return f"{task}.baseline.manifest.json"
    if kind == "current" and type(generation) is int and generation >= 0:
        return f"{task}.g{generation:06d}.manifest.json"
    bad("INVALID_MANIFEST_META", "Invalid manifest kind or generation")


def manifest_meta(value, task, kind):
    if (not isinstance(value, dict) or not {"sha256", "count"} <= value.keys()
            or ("entries" in value) == ("file" in value)):
        bad("INVALID_MANIFEST_META", f"Missing {kind} manifest metadata")
    if "entries" not in value:
        name = relative(value["file"])
        expected_name = (
            expected_manifest_name(task, "baseline")
            if kind == "current" and value.get("generation") == 0
            else expected_manifest_name(task, kind, value.get("generation"))
        )
        if "/" in name or name != expected_name:
            bad("INVALID_MANIFEST_META", f"Invalid {kind} manifest filename")
    if not isinstance(value["sha256"], str) or not SHA.fullmatch(value["sha256"]):
        bad("INVALID_MANIFEST_META", f"Invalid {kind} manifest digest")
    if type(value["count"]) is not int or value["count"] < 0:
        bad("INVALID_MANIFEST_META", f"Invalid {kind} manifest count")
    if kind == "current" and type(value.get("generation")) is not int:
        bad("INVALID_MANIFEST_META", "Current manifest generation is required")
    return value


def verify_manifest_file(folder, meta, task, kind, parse=False, cache=None):
    if "entries" in meta:
        value = manifest(meta["entries"], kind)
        if len(value) != meta["count"] or hashlib.sha256(_canonical_bytes(value)).hexdigest() != meta["sha256"]:
            bad("MANIFEST_TAMPERED", f"{kind} 清单校验失败")
        return value if parse else None
    path = folder / meta["file"]
    if cache is not None and path in cache:
        raw = cache[path]
    else:
        raw = read_regular(path, "MANIFEST_FILE_UNAVAILABLE")
        if cache is not None:
            cache[path] = raw
    if hashlib.sha256(raw).hexdigest() != meta["sha256"]:
        bad("MANIFEST_TAMPERED", f"{kind} manifest digest differs")
    if not parse:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        bad("MANIFEST_INVALID_UTF8", str(exc))
    value = manifest(loads(text), f"{kind}_manifest")
    if len(value) != meta["count"]:
        bad("MANIFEST_COUNT_MISMATCH", f"{kind} manifest count differs")
    if hashlib.sha256(_canonical_bytes(value)).hexdigest() != meta["sha256"]:
        bad("MANIFEST_TAMPERED", f"{kind} canonical digest differs")
    return value


def inline_manifest(value, generation=None):
    # 与阶段历史一次原子提交，避免清单和任务版本错位。
    meta = {"entries": value, "sha256": manifest_digest(value), "count": len(value)}
    if generation is not None:
        meta["generation"] = generation
    return meta


def safe_project_file(project: Path, value, allow_missing=False):
    current = project
    try:
        for part in relative(value).split("/"):
            current /= part
            if os.name == "nt" and (part.endswith((" ", ".")) or current.is_reserved()):
                bad("UNSAFE_MANIFEST_PATH", value)
            info = current.lstat()
            if is_link(info):
                bad("UNSAFE_MANIFEST_PATH", f"Path crosses a link: {value}")
    except FileNotFoundError:
        if allow_missing:
            return None
        bad("MANIFEST_MISMATCH", f"File is missing: {value}")
    except OSError as exc:
        bad("MANIFEST_MISMATCH", str(exc))
    if not stat.S_ISREG(info.st_mode):
        bad("MANIFEST_MISMATCH", f"Not a regular file: {value}")
    return current


def digest_file(project: Path, value):
    path = safe_project_file(project, value, allow_missing=True)
    if path is None:
        return None
    try:
        with path.open("rb") as stream:
            # 小文件无需每次分配 file_digest 的大缓冲；大文件仍按块读取到 EOF。
            digest = hashlib.sha256()
            for block in iter(lambda: stream.read(65536), b""):
                digest.update(block)
            return digest.hexdigest()
    except OSError as exc:
        bad("MANIFEST_MISMATCH", str(exc))


def normalize_scan_root(project, value):
    if value is None:
        value = "."
    try:
        candidate = Path(value)
        if candidate.is_absolute():
            resolved = candidate.resolve(strict=True)
        else:
            if any(part == ".." for part in candidate.parts):
                bad("INVALID_SCAN_ROOT", "scan_root cannot contain ..")
            resolved = (project / candidate).resolve(strict=True)
        if not resolved.is_relative_to(project) or not resolved.is_dir():
            bad("INVALID_SCAN_ROOT", "scan_root must be a project directory")
        relative_path = resolved.relative_to(project)
        return "." if not relative_path.parts else relative_path.as_posix()
    except StateError:
        raise
    except (TypeError, OSError) as exc:
        bad("INVALID_SCAN_ROOT", str(exc))


def scan_directory(project: Path, scan_root):
    if scan_root == ".":
        return project
    relative(scan_root)
    path = project / Path(scan_root)
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        bad("INVALID_SCAN_ROOT", str(exc))
    if not resolved.is_relative_to(project) or not resolved.is_dir() or link(resolved):
        bad("INVALID_SCAN_ROOT", "Invalid scan directory")
    return resolved


def git_run(project, *args, check=True):
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        result = subprocess.run(["git", "-C", str(project), *args], capture_output=True,
                                check=False, timeout=60, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        bad("GIT_COMMAND_FAILED", str(exc))
    if check and result.returncode != 0:
        text = result.stderr.decode("utf-8", errors="replace").strip()
        bad("GIT_COMMAND_FAILED", text or f"git exited {result.returncode}")
    return result


def git_repo_root(project):
    result = git_run(project, "rev-parse", "--show-toplevel")
    try:
        repo = Path(result.stdout.decode("utf-8").strip()).resolve(strict=True)
    except (UnicodeDecodeError, OSError) as exc:
        bad("GIT_COMMAND_FAILED", str(exc))
    if not project.is_relative_to(repo):
        bad("GIT_COMMAND_FAILED", "Project is outside the Git worktree")
    return repo


def git_branch_head(project):
    branch_result = git_run(project, "rev-parse", "--abbrev-ref", "HEAD", check=False)
    branch = branch_result.stdout.decode("utf-8", errors="strict").strip()
    if branch_result.returncode != 0 or branch == "HEAD":
        branch = None
    head_result = git_run(project, "rev-parse", "--verify", "HEAD", check=False)
    head = head_result.stdout.decode("utf-8", errors="strict").strip()
    if head_result.returncode != 0:
        head = None
    return branch, head


def git_root_head(project):
    result = git_run(project, "rev-parse", "--show-toplevel", "HEAD", check=False)
    lines = result.stdout.decode("utf-8", errors="strict").splitlines()
    if not lines:
        bad("GIT_COMMAND_FAILED", "Cannot resolve Git worktree")
    try:
        repo_root = Path(lines[0]).resolve(strict=True)
    except OSError as exc:
        bad("GIT_COMMAND_FAILED", str(exc))
    if not project.is_relative_to(repo_root):
        bad("GIT_COMMAND_FAILED", "Project is outside the Git worktree")
    head = lines[1].strip() if result.returncode == 0 and len(lines) > 1 else None
    return repo_root, head


def decode_git_path(raw):
    try:
        value = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        bad("GIT_PATH_ENCODING", str(exc))
    if "\n" in value or "\r" in value or "\x00" in value:
        bad("GIT_PATH_UNSAFE", "Unsupported Git path")
    return value.replace("\\", "/")


def git_status_snapshot(repo_root):
    result = git_run(repo_root, "--no-optional-locks", "status", "--porcelain=v1", "-z",
                     "--untracked-files=all", "--renames")
    records = [item for item in result.stdout.split(b"\x00") if item]
    paths = set()
    untracked = set()
    index = 0
    while index < len(records):
        record = records[index]
        if len(record) < 4 or record[2:3] != b" ":
            bad("GIT_STATUS_INVALID", "Unexpected porcelain record")
        status_code = record[:2].decode("ascii", errors="replace")
        path = decode_git_path(record[3:])
        paths.add(path)
        if status_code == "??":
            untracked.add(path)
        if "R" in status_code or "C" in status_code:
            index += 1
            if index >= len(records):
                bad("GIT_STATUS_INVALID", "Rename record has no source path")
            paths.add(decode_git_path(records[index]))
        index += 1
    return paths, untracked


def git_status_paths(repo_root):
    return git_status_snapshot(repo_root)[0]


def project_relative_from_repo(repo_root, project, value):
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        return None
    project_from_repo = PurePosixPath(project.relative_to(repo_root).as_posix())
    if project_from_repo != PurePosixPath(".") and not path.is_relative_to(project_from_repo):
        return None
    relative_path = path if project_from_repo == PurePosixPath(".") else path.relative_to(project_from_repo)
    return relative_path.as_posix()


def filtered_git_paths(project, repo_root, scan_root, values, *, tracked=False):
    # 仓库前缀一轮只算一次。Git 的 -z 输出使用斜杠，按完整路径段匹配子项目。
    prefix = project.relative_to(repo_root).as_posix()
    prefix = "" if prefix == "." else prefix + "/"
    out = set()
    for value in values:
        if not value.startswith(prefix):
            continue
        relative_path = value[len(prefix):]
        if scan_root != "." and relative_path != scan_root and not relative_path.startswith(scan_root + "/"):
            continue
        if (INTERNAL if tracked else SKIP_DIRS).isdisjoint(relative_path.split("/")):
            out.add(relative(relative_path))
    return out


def full_manifest(project, scan_root):
    scan = scan_directory(project, scan_root)
    files = {}
    def incomplete(exc):
        bad("SCAN_INCOMPLETE", f"无法完整读取项目，拒绝产生删除结论：{exc}")

    for current, directories, names in os.walk(scan, followlinks=False, onerror=incomplete):
        current_path = Path(current)
        directories[:] = sorted(
            name for name in directories
            if name not in SKIP_DIRS and not link(current_path / name))
        for name in sorted(names):
            path = current_path / name
            try:
                info = path.lstat()
            except OSError as exc:
                incomplete(exc)
            if is_link(info) or not stat.S_ISREG(info.st_mode):
                continue
            relative_path = path.relative_to(project).as_posix()
            if any(part in SKIP_DIRS for part in PurePosixPath(relative_path).parts):
                continue
            # 目录遍历已核实普通文件，仍在读取前检查父路径，避免穿越链接。
            digest = digest_file(project, relative_path)
            if digest is None:
                bad("SCAN_INCOMPLETE", f"扫描期间文件消失：{relative_path}")
            files[relative_path] = digest
    return ordered_manifest(files)


def explicit_files(data):
    scan_root = data["scan_root"]
    scope = data.get("authorization_scope")
    planned = data.get("planned_files", [])
    if (not isinstance(scope, dict) or not isinstance(scope.get("files", []), list)
            or not isinstance(planned, list) or any(not isinstance(x, str) for x in planned + scope.get("files", []))):
        bad("INVALID_STATE", "计划和授权路径须为字符串数组")
    names = set(planned) | set(scope.get("files", []))
    paths = set()
    for name in names:
        if any(x in name for x in "*?["):
            continue
        relative(name)
        if not INTERNAL.isdisjoint(name.split("/")) or (scan_root != "." and not name.startswith(scan_root + "/")):
            bad("INVALID_SCAN_ROOT", f"授权文件不在可检查范围内：{name}")
        paths.add(name)
    return paths


def update_files(project, files, paths):
    for name in paths:
        digest = digest_file(project, name)
        if digest is None:
            files.pop(name, None)
        else:
            files[name] = digest
    return files


def build_baseline_manifest(project, data, repo_root=None):
    # 已跟踪源码不按目录名排除。未跟踪项复用启动时的 status，避免再次遍历工作区。
    paths = explicit_files(data)
    if data["baseline_type"] == "git":
        result = git_run(repo_root, "ls-files", "-z", "--cached")
        tracked = (decode_git_path(item) for item in result.stdout.split(b"\x00") if item)
        paths.update(filtered_git_paths(project, repo_root, data["scan_root"], tracked, tracked=True))
        paths.update(data["untracked_files"])
        return ordered_manifest(update_files(project, {}, paths))
    files = full_manifest(project, data["scan_root"])
    return update_files(project, files, paths - files.keys())


def inherit_l1(project, scan_root, current, handoff, head):
    """仅还原已归因的 L1 增量。before 来自写入前的会话记录，after 必须与磁盘一致。"""
    if (not isinstance(handoff, dict) or "head" not in handoff or handoff["head"] != head
            or not isinstance(handoff.get("files"), dict) or not handoff["files"]):
        bad("INVALID_HANDOFF", "请核对 L1 初始 HEAD 和变更清单")
    original = dict(current)
    for name, row in handoff["files"].items():
        relative(name)
        if (not INTERNAL.isdisjoint(name.split("/"))
                or (scan_root != "." and not name.startswith(scan_root + "/"))
                or not isinstance(row, dict) or set(row) != {"before", "after"}):
            bad("INVALID_HANDOFF", f"无法继承路径或缺少前后摘要：{name}")
        before, after = row["before"], row["after"]
        if before == after or any(x is not None and (not isinstance(x, str) or not SHA.fullmatch(x))
                                  for x in (before, after)):
            bad("INVALID_HANDOFF", f"变更摘要无效：{name}")
        if after != current.get(name) or after != digest_file(project, name):
            bad("STALE_HANDOFF", f"L1 交接与当前文件不符：{name}")
        if before is None:
            original.pop(name, None)
        else:
            original[name] = before
    return ordered_manifest(original)


def dirty_git_files(project, scan_root):
    repo_root = git_repo_root(project)
    return sorted(filtered_git_paths(project, repo_root, scan_root, git_status_paths(repo_root)))


def load_manifests(folder, data):
    cache = {}
    return tuple(verify_manifest_file(folder, data["manifest_meta"][kind], data["task_id"],
                                      kind, parse=True, cache=cache)
                 for kind in ("baseline", "current"))


def refresh_current_manifest(project, folder, data):
    baseline, previous = load_manifests(folder, data)
    scan_root = data["scan_root"]
    # 旧任务沿用采集基线时的范围，避免把未曾纳入的既有文件误报为新增。
    expanded = data.get("scan_version") == 2
    if data["baseline_type"] == "non_git":
        current = build_baseline_manifest(project, data) if expanded else full_manifest(project, scan_root)
        return baseline, previous, current, []
    repo_root, head = git_root_head(project)
    if data["baseline_head"] != head:
        bad("GIT_HEAD_CHANGED", "Git HEAD changed during the task")
    status_paths, raw_untracked = git_status_snapshot(repo_root)
    # 未跟踪记录是 status 的子集；分区后只做一次子项目映射及路径校验。
    current_untracked = sorted(filtered_git_paths(project, repo_root, scan_root, raw_untracked))
    candidates = filtered_git_paths(project, repo_root, scan_root, status_paths - raw_untracked, tracked=expanded)
    if expanded:
        candidates.update(explicit_files(data))
    candidates.update(current_untracked)
    # 恢复原修改、撤销暂存新增等操作会让路径从 status 消失，但仍改变了用户的初始工作区。
    candidates.update(data["baseline_dirty_files"])
    # 当前未跟踪文件已包含在 status_paths 中；旧列表仍需兜底检测消失路径。
    candidates.update(data["untracked_files"])
    if baseline is not previous:
        candidates.update(changed(baseline, previous))
    current = update_files(project, dict(previous), candidates)
    # previous 已验签且候选路径逐项安全核对；只在写快照的边界再规范化排序。
    return baseline, previous, current, current_untracked


def shadow_paths(project, data, current):
    """只报告旧清单未覆盖的明确文件，不改变任务快照和授权判定。"""
    candidates = {}
    scan = PurePosixPath(data["scan_root"])
    explicit = set(data.get("planned_files", []))
    explicit.update(data["authorization_scope"].get("files", []))
    for value in explicit:
        if any(char in value for char in "*?["):
            continue
        relative(value)
        candidates[value] = "explicit_path"
    if data["baseline_type"] == "git":
        repo = git_repo_root(project)
        result = git_run(repo, "ls-files", "-z", "--cached")
        for raw in result.stdout.split(b"\x00"):
            if raw:
                value = project_relative_from_repo(repo, project, decode_git_path(raw))
                if value is not None:
                    candidates.setdefault(value, "tracked_path")
    rows = []
    for value, source in sorted(candidates.items()):
        path = PurePosixPath(value)
        if value in current or any(part in {".git", ".hg", ".svn", ".lxl-skills"} for part in path.parts):
            continue
        if data["scan_root"] != "." and not path.is_relative_to(scan):
            continue
        try:
            target = safe_project_file(project, value, allow_missing=True)
            if target is None:
                observation = "missing_without_baseline"
            else:
                observation = "present_without_baseline"
        except StateError as exc:
            observation = "unavailable"
            rows.append({"path": value, "source": source, "observation": observation, "error": exc.code})
            continue
        rows.append({"path": value, "source": source, "observation": observation})
    return {"mode": "shadow", "affects_decision": False, "paths": rows}
