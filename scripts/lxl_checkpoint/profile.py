"""项目画像（.lxl-skills/profile.json）只读校验与授权后原子保存。"""
import json
import os
import tempfile
from pathlib import Path

from . import common, manifest

PROFILE_KEYS = {
    "startup_project", "config_digests", "schema_version", "stack", "commands", "config_sources", "ports", "ready_url",
    "detection_hints", "auth_hint", "updated_at", "verified_at", "notes",
}
COMMAND_KEYS = {"build", "test", "start", "healthcheck"}
HINT_KEYS = {"tracked_source_dirs", "watch_ignored_files"}


def _lxl_dir(project: Path, create=False):
    folder = project / ".lxl-skills"
    if folder.exists() or folder.is_symlink():
        if common.link(folder) or not folder.is_dir():
            common.bad("UNSAFE_PROFILE_PATH", str(folder))
    elif create:
        try:
            folder.mkdir()
        except FileExistsError:
            if common.link(folder) or not folder.is_dir():
                common.bad("UNSAFE_PROFILE_PATH", str(folder))
        except OSError as exc:
            common.bad("PROFILE_WRITE_FAILED", str(exc))
    if folder.exists():
        try:
            if not folder.resolve(strict=True).is_relative_to(project):
                common.bad("UNSAFE_PROFILE_PATH", "Profile directory escapes project root")
        except OSError as exc:
            common.bad("UNSAFE_PROFILE_PATH", str(exc))
    return folder


def profile_path(project: Path, create_dir=False):
    return _lxl_dir(project, create=create_dir) / "profile.json"


def validate_profile(data):
    if not isinstance(data, dict):
        common.bad("INVALID_PROFILE", "profile 必须是 JSON 对象")
    unknown = set(data) - PROFILE_KEYS
    if unknown:
        common.bad("INVALID_PROFILE", f"profile 包含未知字段：{sorted(unknown)}")
    if data.get("schema_version") != 1:
        common.bad("INVALID_PROFILE", "profile.schema_version 必须为 1")
    for text_field in ("stack", "auth_hint", "ready_url"):
        if text_field in data:
            val = data[text_field]
            if not isinstance(val, str) or not val.strip():
                common.bad("INVALID_PROFILE", f"profile.{text_field} 必须是非空字符串")
    if "ports" in data:
        ports = data["ports"]
        if (not isinstance(ports, list) or not ports
                or any(type(p) is not int or not 1 <= p <= 65535 for p in ports)):
            common.bad("INVALID_PROFILE", "profile.ports 必须是非空有效端口整数列表")
    if "commands" in data:
        cmds = data["commands"]
        if not isinstance(cmds, dict) or set(cmds) - COMMAND_KEYS:
            common.bad("INVALID_PROFILE", "profile.commands 仅支持 build/test/start/healthcheck")
        for key, val in cmds.items():
            if not isinstance(val, str) or not val.strip():
                common.bad("INVALID_PROFILE", f"profile.commands.{key} 必须是非空字符串")
    if "startup_project" in data:
        common.relative(data["startup_project"])
    if "config_sources" in data:
        sources = data["config_sources"]
        if not isinstance(sources, list):
            common.bad("INVALID_PROFILE", "profile.config_sources 必须是相对路径列表")
        for item in sources:
            common.relative(item)
    if "detection_hints" in data:
        hints = data["detection_hints"]
        if not isinstance(hints, dict) or set(hints) - HINT_KEYS:
            common.bad("INVALID_PROFILE", "profile.detection_hints 仅支持 tracked_source_dirs/watch_ignored_files")
        for key, paths in hints.items():
            if not isinstance(paths, list):
                common.bad("INVALID_PROFILE", f"profile.detection_hints.{key} 必须是相对路径列表")
            for item in paths:
                common.relative(item)
    if "notes" in data:
        notes = data["notes"]
        if not isinstance(notes, list) or any(not isinstance(x, str) or not x.strip() for x in notes):
            common.bad("INVALID_PROFILE", "profile.notes 必须是非空字符串列表")
    for ts_field in ("updated_at", "verified_at"):
        if ts_field in data:
            common.time_ok(data[ts_field], f"profile.{ts_field}")
    common.controls(data)
    return data


def source_digests(project, data):
    sources = list(data.get("config_sources", []))
    if data.get("startup_project"):
        sources.append(data["startup_project"])
    return {rel: manifest.digest_file(project, rel) for rel in sources}


def read_profile(project: Path):
    """只读加载项目画像并核对引用的配置文件是否仍存在。"""
    path = profile_path(project, create_dir=False)
    if not path.exists() and not path.is_symlink():
        return {"present": False, "stale": False, "missing_configs": [], "profile": None}
    if common.link(path) or not path.is_file():
        common.bad("UNSAFE_PROFILE_PATH", str(path))
    try:
        raw = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        common.bad("INVALID_PROFILE", str(exc))
    data = validate_profile(common.loads(raw))
    # 仅缓存配置摘要；旧画像无摘要时不可把“文件存在”当成目标未变化。
    saved = data.get("config_digests", {})
    if not isinstance(saved, dict):
        common.bad("INVALID_PROFILE", "配置摘要无效")
    current = source_digests(project, data)
    missing = [rel for rel, value in current.items() if value is None]
    unverified = [rel for rel, value in current.items() if value and not saved.get(rel)]
    changed = [rel for rel, value in current.items() if value and saved.get(rel) and saved[rel] != value]
    stale = bool(missing or changed or unverified)
    return {
        "present": True,
        "stale": stale,
        "unverified_configs": unverified,
        "changed_configs": changed,
        "recheck": ["ports", "ready_url", "commands"] if stale else [],
        "missing_configs": missing,
        "profile": data,
    }


def write_profile(project: Path, request):
    """经用户明确授权后原子写入项目画像；画像不授予任何执行或写入权限。"""
    if request.get("user_confirmed") is not True:
        common.bad("USER_CONFIRMATION_REQUIRED", "更新项目画像需要用户明确确认（user_confirmed=true）")
    raw_profile = request.get("profile")
    if not isinstance(raw_profile, dict):
        common.bad("INVALID_PROFILE", "请求缺少 profile 对象")
    now = common.timestamp()
    data = dict(raw_profile)
    data.setdefault("schema_version", 1)
    data["updated_at"] = now
    data.setdefault("verified_at", now)
    validate_profile(data)
    data["config_digests"] = source_digests(project, data)
    folder = _lxl_dir(project, create=True)
    path = folder / "profile.json"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        common.bad("UNSAFE_PROFILE_PATH", str(path))
    with common.lock(folder, "profile"):
        text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        fd, name = tempfile.mkstemp(dir=folder, prefix=".profile-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(text.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
        finally:
            try:
                Path(name).unlink(missing_ok=True)
            except OSError:
                pass
    return read_profile(project)
