"""检查点共用的输入、路径与锁校验。"""
import json
import locale
import os
import re
import stat
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

TASK = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
SHA = re.compile(r"^[0-9a-f]{64}$")
REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
SECRET_HEADERS = {"authorization", "proxy-authorization", "cookie", "set-cookie"}
SENSITIVE_KEY_HINTS = (
    "password", "passwd", "pwd", "secret", "token", "apikey", "api_key",
    "authorization", "cookie", "accesskey", "privatekey", "clientsecret",
    "jwtkey", "signingkey", "certpass", "encryptkey", "refreshtoken",
    "refresh_token", "credential",
)
CONNECTION_KEY_HINTS = SENSITIVE_KEY_HINTS + ("requirepass", "accountkey")
CONN_SECRET_RE = re.compile(
    r"(?ai)(\b(?:password|pwd|secret|token|apikey|api_key|requirepass|accountkey|accesskey|credentials?)\s*=\s*)"
    r'''(?:"(?:""|[^"\r\n])*"|'(?:''|[^'\r\n])*'|[^;,\r\n]+)'''
)
URI_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:/@\s]+:)([^@\s]+)(@)")
AUTH_SCHEME_RE = re.compile(r"(?ai)\b(bearer|basic)\s+([A-Za-z0-9._~+/=-]{6,})")
JSON_SECRET_RE = re.compile(
    # 子串识别中如 clientsecret 已被 secret 覆盖，编译时去掉等价分支。
    r'(?ai)("([^"]*(?:' + "|".join(re.escape(hint) for hint in SENSITIVE_KEY_HINTS
        if not any(other != hint and other in hint for other in SENSITIVE_KEY_HINTS))
    + r')[^"]*)"\s*:\s*")((?:\\.|[^"\\])*)(")'
)
RUNTIME_SECRETS = set()
# 工具协议字段参与后续匹配；展示脱敏不能改变编号、摘要、状态或清理归属。
PROTOCOL_FIELDS = frozenset((
    "id", "case_id", "acceptance_id", "task", "task_id", "input_digest", "report_sha256",
    "report", "result", "final_result", "data_cleanup", "stop_method", "status", "method", "target_sha256",
    "mode", "transport",
))


def register_secrets(value, key=""):
    """仅登记当前进程已读取的凭据，供无标签异常和回显脱敏。"""
    low = key.lower()
    if low and any(hint in low for hint in SENSITIVE_KEY_HINTS) and type(value) in (str, int, float):
        if str(value):
            RUNTIME_SECRETS.add(str(value))
    if isinstance(value, dict):
        for name, item in value.items():
            register_secrets(item, str(name))
    elif isinstance(value, list):
        for item in value:
            register_secrets(item, key)
    elif isinstance(value, str):
        for match in CONN_SECRET_RE.finditer(value):
            secret = match[0][len(match[1]):].strip()
            if len(secret) >= 2 and secret[0] == secret[-1] and secret[0] in "\"'":
                quote = secret[0]
                secret = secret[1:-1].replace(quote * 2, quote)
            if secret:
                RUNTIME_SECRETS.add(secret)
        for match in URI_CRED_RE.finditer(value):
            RUNTIME_SECRETS.add(match[2])


def safe_value(value, *, protocol=False):
    """脱敏展示内容；受控工具结果可保留协议字段，业务 selected 内容仍完整脱敏。"""
    if isinstance(value, dict):
        return {k: v if protocol and (k == "temporary_evidence" or (k in PROTOCOL_FIELDS and isinstance(v, str)))
                else safe_value(v, protocol=protocol and k != "selected") for k, v in value.items()}
    if isinstance(value, list):
        return [safe_value(v, protocol=protocol) for v in value]
    return redact_text(value) if isinstance(value, str) else value


def mask_string(value: str, key: str = "") -> str:
    low = key.lower()
    if low and any(hint in low for hint in SENSITIVE_KEY_HINTS):
        return "***"
    masked = value
    text_lower = value.lower()
    if "=" in value and any(hint in text_lower for hint in CONNECTION_KEY_HINTS):
        masked = CONN_SECRET_RE.sub(r"\1***", masked)
    if "://" in value and "@" in value:
        masked = URI_CRED_RE.sub(r"\1***\3", masked)
    if "bearer" in text_lower or "basic" in text_lower:
        masked = AUTH_SCHEME_RE.sub(r"\1 ***", masked)
    return masked


@lru_cache(maxsize=16)
def _secret_pattern(secrets):
    # 长值优先且单次替换，避免短值先遮掉长值前缀而泄漏尾部；同一组凭据复用编译结果。
    return re.compile("|".join(re.escape(s) for s in sorted(secrets, key=lambda s: (-len(s), s)))) if secrets else None


def redact_secrets(text: str, secrets, replacement: str = "[REDACTED]", min_len: int = 1) -> str:
    if not text:
        return text
    pattern = _secret_pattern(frozenset(s for s in secrets or () if s and len(s) >= min_len))
    return pattern.sub(lambda _: replacement, text) if pattern else text


def redact_text(text: str, extra_secrets=None) -> str:
    """对命令输出、日志尾部与响应预览做统一脱敏（仅用于展示，不改变断言原文）。"""
    if not text:
        return text
    secrets = RUNTIME_SECRETS.union(s for s in extra_secrets or () if s and len(s) >= 2)
    masked = redact_secrets(text, secrets, replacement="***")
    if '"' in masked and any(hint in masked.lower() for hint in SENSITIVE_KEY_HINTS):
        masked = JSON_SECRET_RE.sub(r"\1***\4", masked)
    return mask_string(masked)
class StateError(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def bad(code, message):
    raise StateError(code, message)


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def pairs(items):
    out = {}
    for key, value in items:
        if key in out:
            bad("DUPLICATE_KEY", f"Duplicate JSON key: {key}")
        out[key] = value
    return out


def loads(text):
    try:
        return json.loads(text, object_pairs_hook=pairs,
                          parse_constant=lambda x: bad("INVALID_NUMBER", f"Non-finite number: {x}"))
    except StateError:
        raise
    except (json.JSONDecodeError, UnicodeError) as exc:
        bad("INVALID_JSON", str(exc))


def decode_stdin_bytes(raw: bytes) -> str:
    """优先按 UTF-8（含 BOM）解码 stdin；Windows 非 UTF-8 管道输入回退系统代码页。"""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        if os.name != "nt":
            raise
        # getencoding 保留系统代码页，不受 PYTHONUTF8 或 -X utf8 影响。
        enc = locale.getencoding()
        if enc.lower().replace("_", "-") in ("utf-8", "utf8"):
            raise
        return raw.decode(enc)


def decode_output_bytes(raw: bytes | None) -> str:
    """按 utf-8 -> gbk 顺序容错解码子进程字节输出，避免 Windows 中文输出解码崩溃。"""
    if not raw:
        return ""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & REPARSE)


def link(path: Path) -> bool:
    try:
        return is_link(path.lstat())
    except FileNotFoundError:
        return False


def root(value):
    try:
        result = Path(value).resolve(strict=True)
    except (TypeError, OSError) as exc:
        bad("INVALID_ROOT", str(exc))
    if not result.is_dir():
        bad("INVALID_ROOT", "Project root is not a directory")
    return result


def remove_empty(folder):
    # 仅尝试删除空目录，其他任务的锁、文件和用户资料一律保留。
    try:
        if not link(folder):
            folder.rmdir()
    except OSError:
        pass


def directory(project: Path, create=False):
    current = project
    for part in (".lxl-skills", "state"):
        current /= part
        if current.exists() or current.is_symlink():
            if link(current) or not current.is_dir():
                bad("UNSAFE_STATE_PATH", str(current))
        elif create:
            try:
                current.mkdir()
            except FileExistsError:
                if link(current) or not current.is_dir():
                    bad("UNSAFE_STATE_PATH", str(current))
            except OSError as exc:
                bad("STATE_DIR_WRITE_FAILED", str(exc))
        else:
            continue
        if current.exists():
            try:
                if not current.resolve(strict=True).is_relative_to(project):
                    bad("UNSAFE_STATE_PATH", "State directory escapes project root")
            except FileNotFoundError:
                if part != "state":
                    raise
            except OSError as exc:
                bad("UNSAFE_STATE_PATH", str(exc))
    return project / ".lxl-skills" / "state"


def relative(value):
    if (not isinstance(value, str) or not value or value.startswith("/") or "\\" in value
            or ":" in value or "\x00" in value
            or any(x in ("", ".", "..") for x in value.split("/"))):
        bad("INVALID_PATH", f"Unsafe relative path: {value!r}")
    return value


def state_path(folder: Path, task):
    if not isinstance(task, str) or not TASK.fullmatch(task):
        bad("INVALID_TASK_ID", "Task ID contains an invalid character")
    return folder / f"{task}.md"


def time_ok(value, field):
    if not isinstance(value, str):
        bad("INVALID_STATE", f"{field} must be a timezone timestamp")
    try:
        if datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is None:
            raise ValueError
    except ValueError:
        bad("INVALID_STATE", f"{field} must include a timezone")


CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def controls(value):
    if isinstance(value, str):
        if CONTROL.search(value):
            bad("INVALID_STATE", "Control character in state")
    elif isinstance(value, dict):
        for key, item in value.items():
            controls(key)
            controls(item)
    elif isinstance(value, list):
        for item in value:
            controls(item)


def read_regular(path: Path, code):
    try:
        info = path.lstat()
    except FileNotFoundError:
        bad(code, f"File is missing: {path.name}")
    except OSError as exc:
        bad(code, str(exc))
    if is_link(info) or not stat.S_ISREG(info.st_mode):
        bad(code, f"File is not a safe regular file: {path.name}")
    try:
        return path.read_bytes()
    except OSError as exc:
        bad(code, str(exc))


@contextmanager
def lock(folder: Path, task):
    path = folder / f"{task}.lock"
    # Windows 由系统在最后一个句柄关闭时删除锁，异常退出同样生效。
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if os.name == "nt":
        flags |= os.O_TEMPORARY
    else:
        import fcntl
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    try:
        try:
            fd = os.open(path, flags, 0o600)
        except FileNotFoundError:
            if folder.name != "state":
                raise
            directory(folder.parent.parent, True)
            fd = os.open(path, flags, 0o600)
    except FileExistsError:
        bad("LOCK_EXISTS", f"Lock exists: {path.name}")
    except OSError as exc:
        bad("LOCK_CREATE_FAILED", str(exc))
    try:
        if os.name != "nt":
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                info = os.fstat(fd)
                if info.st_size or not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, path.lstat()):
                    bad("LOCK_EXISTS", "锁归属不明或路径已变更")
            except (BlockingIOError, FileNotFoundError):
                bad("LOCK_EXISTS", "任务正在更新")
        try:
            yield
        finally:
            if os.name != "nt" and os.path.samestat(info, path.lstat()):
                path.unlink()
    finally:
        os.close(fd)


@contextmanager
def report_guard(folder, task, path):
    """验收和交付按任务及实际报告路径互斥；中断标记只能在核实现场后人工恢复。"""
    import hashlib
    from contextlib import ExitStack
    keys = {str(task).casefold(), path.stem.casefold()}
    with ExitStack() as stack:
        for key in sorted(keys):
            name = hashlib.sha256(key.encode()).hexdigest()[:32]
            stack.enter_context(lock(folder, f".suite-{name}"))
        marker = folder / (".suite-" + hashlib.sha256(str(task).casefold().encode()).hexdigest()[:32] + ".running")
        if link(marker) or marker.exists():
            bad("CLEANUP_PENDING", f"上轮验收中断，核对进程和数据归属后恢复：{marker}")
        yield marker
