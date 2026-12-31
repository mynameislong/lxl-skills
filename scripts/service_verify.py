#!/usr/bin/env python3
"""lxl-skills 轻量服务验收脚手架：JSONC 脱敏解析、端口检测、一键启服→探活→验收→清理→停服闭环。"""
from __future__ import annotations

import argparse
import errno
import math
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
import urllib.error
import urllib.request
from pathlib import Path

if __package__:
    from .lxl_checkpoint import deadlines, evidence, common, configuration, schemas
    from .lxl_checkpoint.process_tree import start_service, stop_service, run_managed
    from .lxl_checkpoint.verification import json_equal, json_path as dot_lookup
else:
    from lxl_checkpoint import deadlines, evidence, common, configuration, schemas
    from lxl_checkpoint.process_tree import start_service, stop_service, run_managed
    from lxl_checkpoint.verification import json_equal, json_path as dot_lookup

SECRET_HEADERS = common.SECRET_HEADERS
SENSITIVE_KEY_HINTS = common.SENSITIVE_KEY_HINTS
AUTH_SCHEME_RE = common.AUTH_SCHEME_RE
mask_string = common.mask_string
redact_text = common.redact_text
strip_jsonc = configuration.strip_jsonc
mask_value = configuration.mask_value


class VerifyError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def bad(code: str, message: str):
    raise VerifyError(code, message)


def _collect_secret_headers(headers: dict | None) -> list[str]:
    secrets = []
    for k, v in (headers or {}).items():
        if isinstance(k, str) and isinstance(v, str) and k.lower() in SECRET_HEADERS and v.strip():
            secrets.append(v)
            m = AUTH_SCHEME_RE.search(v)
            if m:
                secrets.append(m.group(2))
    return secrets


def op_parse_config(args):
    path = Path(args.file)
    if not path.is_file():
        bad("FILE_NOT_FOUND", f"配置文件不存在：{args.file}")
    try:
        data = configuration.read_jsonc(path)
    except json.JSONDecodeError as exc:
        bad("INVALID_JSONC", f"解析配置失败：{exc}")
    except (OSError, UnicodeError) as exc:
        bad("CONFIG_READ_FAILED", str(exc))
    masked = mask_value(data)
    keys = [k for k in (args.key or []) if k]
    if len(keys) == 1:
        found, val = dot_lookup(masked, keys[0])
        if not found:
            bad("KEY_NOT_FOUND", f"未找到配置键：{keys[0]}")
        return {"file": str(path), "key": keys[0], "value": val}
    if len(keys) > 1:
        values = {}
        missing = []
        for k in keys:
            found, val = dot_lookup(masked, k)
            if found:
                values[k] = val
            else:
                values[k] = None
                missing.append(k)
        return {"file": str(path), "values": values, "missing": missing}
    return {"file": str(path), "config": masked}


def _tcp_connect_open(port: int, host: str, family: int, timeout: float = 0.25) -> bool:
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            return sock.connect_ex((host, port)) == 0
    except OSError:
        return False


def _tcp_bind_free(port: int, host: str, family: int) -> bool | None:
    """尝试独占绑定以确认本机无残留监听；协议族不可用时返回 None。"""
    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
    except OSError:
        return None
    try:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        elif os.name != "nt":
            # POSIX 下刚关闭的连接处于 TIME_WAIT，不设 REUSEADDR 会误判端口未释放；
            # 真有监听者时 bind 仍会 EADDRINUSE，不影响判定。
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        return True
    except OSError as exc:
        # 权限不足、地址族不可用等均不能证明端口空闲或确有监听者。
        return False if exc.errno == errno.EADDRINUSE else None
    finally:
        sock.close()


def inspect_port(port: int) -> dict:
    # 空闲端口的连接失败在 Windows 每族会等待 250ms；独占绑定已证明空闲时无需再等。
    v4_bind_free = _tcp_bind_free(port, "127.0.0.1", socket.AF_INET)
    v6_bind_free = _tcp_bind_free(port, "::1", socket.AF_INET6) if socket.has_ipv6 else None
    v4_open = v4_bind_free is not True and _tcp_connect_open(port, "127.0.0.1", socket.AF_INET)
    v6_open = socket.has_ipv6 and v6_bind_free is not True and _tcp_connect_open(port, "::1", socket.AF_INET6)
    listening = v4_open or v6_open or v4_bind_free is False or v6_bind_free is False
    released = not listening and v4_bind_free is True and (not socket.has_ipv6 or v6_bind_free is True)
    return {
        "port": port,
        "listening": listening,
        "ipv4_open": v4_open,
        "ipv6_open": v6_open,
        "ipv4_bind_free": v4_bind_free,
        "ipv6_bind_free": v6_bind_free,
        "released": released,
    }


def parse_ports(raw_ports) -> list[int]:
    if isinstance(raw_ports, str):
        items = [x.strip() for x in raw_ports.split(",") if x.strip()]
    elif isinstance(raw_ports, list):
        items = []
        for elem in raw_ports:
            if isinstance(elem, str):
                items.extend(x.strip() for x in elem.split(",") if x.strip())
            else:
                items.append(elem)
    else:
        bad("INVALID_PORTS", "ports 必须是整数列表或逗号分隔字符串")
    ports = []
    for item in items:
        try:
            port = int(item)
        except (TypeError, ValueError):
            bad("INVALID_PORTS", f"非法端口：{item!r}")
        if not 1 <= port <= 65535:
            bad("INVALID_PORTS", f"端口超出范围：{port}")
        if port not in ports:
            ports.append(port)
    return ports


def op_check_ports(args):
    combined = []
    if getattr(args, "ports", None) is not None:
        if isinstance(args.ports, list):
            combined.extend(args.ports)
        else:
            combined.append(args.ports)
    if getattr(args, "port_args", None):
        combined.extend(args.port_args)
    if not combined:
        bad("INVALID_PORTS", "必须通过 --ports 或位置参数提供端口，如 --ports 15019,17019")
    ports = parse_ports(combined)
    if not ports:
        bad("INVALID_PORTS", "ports 不能为空")
    statuses = [inspect_port(p) for p in ports]
    occupied = [s["port"] for s in statuses if s["listening"]]
    return {
        "ports": ports,
        "occupied": occupied,
        "unknown": [s["port"] for s in statuses if not s["listening"] and not s["released"]],
        "all_released": all(s["released"] for s in statuses),
        "details": statuses,
    }


def load_json_input(path: str) -> dict:
    try:
        raw = common.decode_stdin_bytes(sys.stdin.buffer.read()) if path == "-" else Path(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        bad("INPUT_READ_FAILED", str(exc))
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        bad("INVALID_JSON", str(exc))
    if not isinstance(data, dict):
        bad("INVALID_INPUT", "输入必须是 JSON 对象")
    return data


def _http_request(url: str, method: str = "GET", headers: dict | None = None,
                  body=None, timeout: float = 15.0) -> tuple[int, str, str]:
    req_headers = dict(headers or {})
    data_bytes = None
    if body is not None:
        if isinstance(body, (dict, list)):
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            if not any(k.lower() == "content-type" for k in req_headers):
                req_headers["Content-Type"] = "application/json; charset=utf-8"
        elif isinstance(body, str):
            data_bytes = body.encode("utf-8")
        else:
            data_bytes = str(body).encode("utf-8")
    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method.upper())
    # 避免本机 127.0.0.1 请求被系统代理劫持导致超时或 502。
    try:
        with deadlines.deadline(timeout) as register:
            try:
                response = deadlines.opener(register).open(req, timeout=timeout)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                return int(response.getcode()), response.read().decode("utf-8", errors="replace"), ""
    except Exception as exc:
        return 0, "", str(exc)


DOTNET_ENV_KEYS = ("ASPNETCORE_ENVIRONMENT", "DOTNET_ENVIRONMENT")


def _command_path(exe, cwd):
    """预检、运行时判断和重试摘要使用同一入口路径。"""
    path = Path(cwd) / exe
    if path.is_file():
        return path
    if os.name == "nt" and not path.suffix:
        app = path.with_suffix(".exe")
        if app.is_file():
            return app
    found = shutil.which(exe)
    return Path(found) if found else None


def _service_environment(cmd, spec):
    """只向辅助进程共享 .NET 环境选择，不传递服务专用变量。"""
    env = os.environ.copy()
    overrides = spec.get("env")
    if overrides is None:
        overrides = {}
    if not isinstance(overrides, dict):
        bad("INVALID_INPUT", "env 必须是对象")
    executable = Path(cmd[0]).stem.lower()
    runtime = spec.get("runtime", "auto")
    if runtime not in ("auto", "dotnet", "other"):
        bad("INVALID_INPUT", "runtime 仅支持 auto、dotnet、other")
    wrappers = {"powershell", "pwsh", "cmd", "bash", "sh", "zsh", "wsl"}
    if executable in wrappers:
        if runtime != "other" or re.search(r"\bdotnet(?:\.exe)?\b", " ".join(cmd[1:]), re.I):
            bad("INVALID_INPUT", ".NET 服务须使用直接命令数组，拒绝 shell 包装；其他脚本显式 runtime=other")
    if runtime == "auto" and executable not in {"dotnet", "python", "python3", "node", "java"}:
        entry = Path(cmd[0])
        if os.name == "nt" and entry.suffix.lower() != ".exe":
            entry = _command_path(cmd[0], spec.get("cwd") or ".") or entry
        if entry.suffix.lower() == ".exe":
            bad("INVALID_INPUT", "应用 EXE 须显式声明 runtime=dotnet 或 other，以确定环境隔离")
    if runtime == "other" and executable == "dotnet":
        bad("INVALID_INPUT", "直接 dotnet 命令不能声明 runtime=other")
    dotnet = runtime == "dotnet" or executable == "dotnet"
    if dotnet:
        inherit = spec.get("inherit_dotnet_env", False)
        if type(inherit) is not bool:
            bad("INVALID_INPUT", "inherit_dotnet_env 必须是布尔值")
        if not inherit:
            for key in DOTNET_ENV_KEYS:
                env.pop(key, None)
            if executable == "dotnet" and cmd[1:2] == ["run"]:
                end = cmd.index("--") if "--" in cmd else len(cmd)
                if not any(arg.split("=", 1)[0] in ("--launch-profile", "-lp", "--no-launch-profile")
                           for arg in cmd[2:end]):
                    cmd.insert(2, "--no-launch-profile")
    for key, value in overrides.items():
        if dotnet and os.name == "nt" and key.upper() in DOTNET_ENV_KEYS:
            key = key.upper()
        env[key] = str(value)
    selected = {key: env[key] for key in DOTNET_ENV_KEYS if key in env} if dotnet else None
    return env, selected


def _python_env(dotnet_env=None) -> dict[str, str]:
    """确保 shell/子进程优先继承当前运行 service_verify.py 的 Python 解释器目录。"""
    env = os.environ.copy()
    if dotnet_env is not None:
        for key in DOTNET_ENV_KEYS:
            env.pop(key, None)
        env.update(dotnet_env)
    py_dir = str(Path(sys.executable).resolve().parent)
    path_key = next((k for k in env if k.upper() == "PATH"), "PATH")
    cur_path = env.get(path_key, "")
    parts = [p for p in cur_path.split(os.pathsep) if p] if cur_path else []
    if not parts or os.path.normcase(parts[0]) != os.path.normcase(py_dir):
        env[path_key] = py_dir + (os.pathsep + cur_path if cur_path else "")
    module_dir = str(Path(__file__).resolve().parent)
    env["PYTHONPATH"] = module_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def _run_aux_cmd(cmd, cwd: str | None, *, env, timeout: float = 60.0,
                 redact_secrets: list[str] | None = None, capture_json=False) -> dict:
    if isinstance(cmd, str):
        # 信任边界：此处仅执行用户/受控配置提供的 setup_cmd/verify_cmd/cleanup_cmd；
        # 必须保留 shell=True 以兼容管道、重定向及 && 复合命令，无 shell 语法需求时优先传数组形式。
        proc = run_managed(cmd, shell=True, cwd=cwd, env=env, timeout=timeout)
    elif isinstance(cmd, list) and cmd:
        args = [str(x) for x in cmd]
        if args[0].lower() in ("python", "python3", "python.exe", "python3.exe"):
            args[0] = sys.executable
        proc = run_managed(args, cwd=cwd, env=env, timeout=timeout)
    else:
        bad("INVALID_INPUT", "命令必须是非空数组或字符串")
    stdout = common.decode_output_bytes(proc.stdout)
    result = {
        "exit_code": proc.returncode,
        "ok": proc.returncode == 0,
        "stdout": redact_text(stdout, redact_secrets)[-2000:],
        "stderr": redact_text(common.decode_output_bytes(proc.stderr), redact_secrets)[-2000:],
    }
    if capture_json:
        lines = stdout.strip().splitlines()
        try:
            result["_json"] = json.loads(lines[-1]) if lines else None
        except json.JSONDecodeError:
            result["_json"] = None
    return result


def _tail_file(path: Path, max_lines: int) -> str:
    if not path.is_file() or max_lines <= 0:
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-max_lines:])


def _suite_api():
    if __package__:
        from . import http_suite
    else:
        import http_suite
    return http_suite


def normalize_case(case):
    if not isinstance(case, dict):
        bad("INVALID_CASE", "Case must be an object")
    case = dict(case)
    unsupported = set(case) & {"depends_on", "extract", "extract_secret", "cleanup_contract",
                               "run_if_passed", "run_if_extracted", "resolves_cleanup", "retry_cleanup"}
    if unsupported or case.get("mode") in ("dependent", "shared_fixture"):
        bad("INVALID_CASE", "Dependent cases require http_suite")
    if "timeout" in case:
        if "timeout_seconds" in case and case["timeout_seconds"] != case["timeout"]:
            bad("INVALID_CASE", "Conflicting timeout and timeout_seconds")
        case["timeout_seconds"] = case.pop("timeout")
    if "url" in case:
        from urllib.parse import urlsplit, urlunsplit
        if not isinstance(case["url"], str) or not case["url"].strip():
            bad("INVALID_CASE", "url must be a non-empty HTTP(S) URL")
        try:
            url = urlsplit(case["url"])
            if url.scheme not in ("http", "https") or not url.netloc or url.fragment:
                raise ValueError("Invalid HTTP(S) URL")
            prefix = ""
            if "base_url" in case:
                _validate_base_url(case["base_url"])
                base = urlsplit(case["base_url"])
                default_port = 443 if url.scheme == "https" else 80
                if (base.scheme != url.scheme or base.hostname != url.hostname or base.query
                        or base.username != url.username or base.password != url.password
                        or (base.port if base.port is not None else default_port)
                        != (url.port if url.port is not None else default_port)):
                    raise ValueError("Conflicting url and base_url")
                prefix = base.path.rstrip("/")
                if url.path != prefix and not url.path.startswith(prefix + "/"):
                    raise ValueError("Conflicting url and base_url")
        except (TypeError, ValueError) as exc:
            bad("INVALID_CASE", str(exc))
        path = urlunsplit(("", "", url.path or "/", url.query, ""))
        if "path" in case and (not isinstance(case["path"], str) or not case["path"].startswith("/")
                               or prefix + case["path"] != path):
            bad("INVALID_CASE", "Conflicting url and path")
        case.update(path=path, base_url=urlunsplit((url.scheme, url.netloc, "", "", "")))
    api = _suite_api()
    try:
        api.validate_case(case, set())
        api.validate_request(case)
    except api.SuiteError as exc:
        raise VerifyError(exc.code, str(exc)) from exc
    if api.template_refs([case["path"], case.get("headers"), case.get("body")]):
        bad("INVALID_CASE", "Template references require http_suite")
    return case


def _run_case(case: dict, base_url: str | None = None,
              redact_secrets: list[str] | None = None, *, deadline=None) -> dict:
    case = normalize_case(case)
    api = _suite_api()
    effective_base = case.get("base_url") or base_url
    _validate_base_url(effective_base)
    suite = dict(base_url=effective_base, redact=redact_secrets or [])
    timeout = case.get("timeout_seconds", 15)
    request_deadline = time.monotonic() + timeout + 5
    row = api.run_case(api.curl_executable(), suite, case,
                       min(request_deadline, deadline) if deadline is not None else request_deadline)
    # 两条路径共用已脱敏的断言，轻路径只补充自己的展示字段。
    secrets = list(redact_secrets or ()) + _collect_secret_headers(case.get("headers"))
    row.update(id=case["id"], method=case["method"].upper(),
               url=redact_text(effective_base.rstrip("/") + case["path"], secrets), passed=row["result"] == "passed",
               name=redact_text(row["name"], secrets),
               errors=[f"{x['name']} 不符: got={x.get('actual')!r} expect={x.get('expected')!r}"
                       for x in row.get("checks", []) if not x["passed"]])
    if row.get("result") == "failed" or case.get("include_body"):
        row["body_preview"] = row.get("response", "")[:600]
    return row


def _validate_base_url(value):
    from urllib.parse import urlsplit
    try:
        parsed = urlsplit(value) if isinstance(value, str) else None
        if parsed is None or parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.fragment:
            raise ValueError("A valid HTTP(S) base_url is required")
    except ValueError as exc:
        bad("INVALID_CASE", str(exc))


def suite_timeout(cfg):
    """子进程需要独立的清理窗口和启动、序列化、写报告余量。启动服务前拒绝矛盾预算。"""
    if not isinstance(cfg, dict) or not isinstance(cfg.get("payload"), dict):
        bad("INVALID_INPUT", "http_suite 需要 payload 对象")
    suite = cfg["payload"].get("suite")
    if not isinstance(suite, dict):
        bad("INVALID_INPUT", "http_suite.payload.suite 必须是对象")
    budget = suite.get("batch_timeout_seconds", 300)
    if type(budget) is not int or budget <= 0:
        bad("INVALID_INPUT", "整批超时秒数须为正整数")
    minimum = budget + min(30, budget) + 15
    try:
        timeout = float(cfg.get("timeout", minimum))
    except (TypeError, ValueError, OverflowError):
        bad("INVALID_INPUT", "http_suite.timeout 必须为有限秒数")
    if not math.isfinite(timeout) or timeout < minimum:
        bad("INVALID_INPUT", f"http_suite.timeout 至少需要 {minimum} 秒（含清理和报告余量）")
    return timeout


def _split_cmd(value):
    if isinstance(value, list):
        return [str(x) for x in value]
    if isinstance(value, str) and value.strip():
        parts = shlex.split(value, posix=(os.name != "nt"))
        return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"') else p for p in parts]
    return []


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
WILDCARD_HOSTS = {"0.0.0.0", "*", "+", "[::]"}
LOCAL_ENDPOINT = re.compile(r"(https?)://([a-z0-9._+-]+|\[::1?\]|[*]):([0-9]{1,5})/?")


def _profile_endpoint(cmd, port):
    """从画像的本地 --urls 还原请求协议与主机，不额外开启 HTTP 探活。"""
    if not cmd or "--urls" not in cmd or Path(cmd[0]).stem.lower() != "dotnet":
        return None
    index = cmd.index("--urls") + 1
    if index >= len(cmd):
        return None
    for url in cmd[index].split(";"):
        match = LOCAL_ENDPOINT.fullmatch(url)
        if match and int(match[3]) == port and match[2] in LOOPBACK_HOSTS:
            # 保留 HTTP 的数字回环快速路径，HTTPS 仍用证书对应的主机名。
            if match[1] == "http" and match[2] == "localhost":
                return f"http://127.0.0.1:{port}"
            return url.rstrip("/")
    return None


def _apply_profile_defaults(spec):
    """仅当项目画像有效且未过期时自动注入缺省启服与配置参数；显式入参优先。"""
    if __package__:
        from .lxl_checkpoint import profile as profile_mod
    else:
        from lxl_checkpoint import profile as profile_mod
    http_suite_cfg = spec.get("http_suite") if isinstance(spec.get("http_suite"), dict) else None
    raw_root = spec.get("root") or (http_suite_cfg.get("root") if http_suite_cfg else None) or spec.get("cwd")
    if not raw_root:
        bad("INVALID_INPUT", "使用项目画像需要提供 root 或 cwd")
    project = Path(raw_root).resolve()
    spec.setdefault("root", str(project))
    info = profile_mod.read_profile(project)
    if not info.get("present"):
        bad("PROFILE_NOT_FOUND", "项目画像不存在，请先运行 init-profile 并确认保存")
    if info.get("stale"):
        bad("PROFILE_STALE", f"项目画像已过期，请先重新核实并更新（changed={info.get('changed_configs')}, "
                             f"missing={info.get('missing_configs')}, unverified={info.get('unverified_configs')}）")
    prof = info["profile"]
    start_cmd = None
    if not spec.get("cmd"):
        start_cmd = _split_cmd((prof.get("commands") or {}).get("start"))
        if start_cmd:
            # 画像中的 DLL 路径以项目根为准，显式服务 cwd 也不能改变其归属。
            if (len(start_cmd) >= 2 and Path(start_cmd[0]).stem.lower() == "dotnet"
                    and start_cmd[1].lower().endswith(".dll") and not Path(start_cmd[1]).is_absolute()):
                start_cmd[1] = str(project / start_cmd[1])
            spec["cmd"] = start_cmd
    _normalize_paths(spec)
    if not spec.get("ports") and prof.get("ports"):
        spec["ports"] = list(prof["ports"])
    ports = spec.get("ports") or []
    if isinstance(ports, str):
        ports = spec["ports"] = parse_ports(ports)
    ready = dict(spec.get("ready") or {})
    if ports and "tcp_port" not in ready:
        ready["tcp_port"] = ports[0]
    endpoint = _profile_endpoint(start_cmd, int(ready["tcp_port"])) if ports and start_cmd else None
    if endpoint:
        spec.setdefault("base_url", endpoint)
    if prof.get("ready_url") and "http_url" not in ready:
        ready["http_url"] = prof["ready_url"]
    if ready:
        spec["ready"] = ready
    sources = prof.get("config_sources") or []
    default_cfg = next((s for s in sources if "appsettings" in s.lower()), sources[0] if sources else None)
    if http_suite_cfg is not None:
        if not http_suite_cfg.get("root"):
            http_suite_cfg["root"] = str(project)
        payload = http_suite_cfg.get("payload")
        if isinstance(payload, dict) and isinstance(payload.get("suite"), dict):
            suite = payload["suite"]
            if default_cfg and not suite.get("config_source"):
                suite["config_source"] = default_cfg
            if ports and not suite.get("base_url"):
                suite["base_url"] = endpoint or f"http://127.0.0.1:{ports[0]}"
    return {
        "root": str(project),
        "startup_project": prof.get("startup_project"),
        "config_source": default_cfg,
        "ports": list(ports),
        "ready_url": ready.get("http_url"),
    }


def _normalize_paths(spec):
    """只规范已声明目录和入口，不查找父项目、不执行命令。"""
    nested = spec.get("http_suite")
    raw_root = spec.get("root") or (nested.get("root") if isinstance(nested, dict) else None)
    project = Path(raw_root).resolve() if raw_root else None
    if project and not project.is_dir():
        bad("INVALID_ROOT", f"项目根目录不存在：{project}")
    if project:
        spec["root"] = str(project)
    raw_cwd = spec.get("cwd")
    cwd = Path(raw_cwd) if raw_cwd else (project or Path.cwd())
    if not cwd.is_absolute():
        cwd = (project or Path.cwd()) / cwd
    cmd = spec.get("cmd")
    if (not raw_cwd and isinstance(cmd, list) and len(cmd) > 1
            and Path(str(cmd[0])).stem.lower() == "dotnet" and str(cmd[1]).lower().endswith(".dll")):
        dll = Path(str(cmd[1]))
        dll = dll if dll.is_absolute() else cwd / dll
        cwd = dll.parent
        spec["cmd"] = [cmd[0], dll.name, *cmd[2:]]
    spec["cwd"] = str(cwd.resolve())
    for stage in ("setup", "verify", "cleanup"):
        key = stage + "_cwd"
        raw = spec.get(key)
        aux = Path(raw) if raw else (project or cwd)
        spec[key] = str((aux if aux.is_absolute() else (project or cwd) / aux).resolve())
    return spec


def _preflight_command(cmd, cwd, label):
    if not Path(cwd).is_dir():
        bad("INVALID_CWD", f"{label} 工作目录不存在：{cwd}")
    if cmd is None:
        return
    if not isinstance(cmd, (list, str)) or not cmd:
        bad("INVALID_INPUT", f"{label} 必须是非空命令")
    # 复合 shell 表达式不能当成文件路径；这种情况只检查明确的 cwd。
    if isinstance(cmd, str) and any(x in cmd for x in ("|", ";", "&&", "$", "%", "`")):
        return
    parts = _split_cmd(cmd)
    if not parts:
        bad("INVALID_INPUT", f"{label} 命令为空")
    exe = parts[0]
    name = Path(exe).stem.lower()
    if name not in ("python", "python3") and not _command_path(exe, cwd):
        bad("COMMAND_NOT_FOUND", f"{label} 可执行文件不存在：{exe}")
    entry = None
    if name.startswith("python"):
        if "-c" not in parts and "-m" not in parts:
            skip = False
            for item in parts[1:]:
                if skip:
                    skip = False
                elif item in ("-X", "-W"):
                    skip = True
                elif not item.startswith("-"):
                    entry = item
                    break
    elif name == "dotnet":
        if len(parts) > 1 and parts[1].lower().endswith(".dll"):
            entry = parts[1]
        elif "--project" in parts:
            index = parts.index("--project") + 1
            entry = parts[index] if index < len(parts) else None
    elif name in ("pwsh", "powershell"):
        flags = [p.lower() for p in parts]
        if "-file" in flags and flags.index("-file") + 1 < len(parts):
            entry = parts[flags.index("-file") + 1]
    elif name in ("node", "bash", "sh") and len(parts) > 1 and not parts[1].startswith("-"):
        entry = parts[1]
    if entry and not (Path(cwd) / entry).exists():
        bad("ENTRY_NOT_FOUND", f"{label} 入口不存在：{Path(cwd) / entry}")


def op_run(args):
    spec = load_json_input(args.input)
    nested = spec.get("http_suite") or {}
    if not isinstance(nested, dict):
        bad("INVALID_INPUT", "http_suite 必须是对象")
    suite = (nested.get("payload") or {}).get("suite") or {}
    task = spec.get("task_id") or suite.get("task_id")
    if task is not None and (not isinstance(task, str) or not common.TASK.fullmatch(task)):
        bad("INVALID_TASK_ID", "任务编号无效")
    if spec.get("task_id") and suite.get("task_id") and spec["task_id"] != suite["task_id"]:
        bad("INVALID_INPUT", "外层与嵌套批测任务编号不一致")
    raw_root = spec.get("root") or nested.get("root") or spec.get("cwd")
    project = Path(raw_root).resolve() if raw_root else None
    if spec.get("root") and nested.get("root") and project != Path(nested["root"]).resolve():
        bad("INVALID_ROOT", "外层与嵌套批测项目根不一致")
    bound = evidence.binding(project, task) if project and project.is_dir() and task else None
    if project and project.is_dir() and task and (suite or bound is not None):
        with evidence.service_guard(project, task):
            return _run_recorded(args, spec, suite, task, project, bound)
    return _run_recorded(args, spec, suite, task, project, bound)


def _run_recorded(args, spec, suite, task, project, bound):
    previous = evidence.load_service(project, task) if project and task else None
    profile_applied = preparation_error = None
    try:
        if getattr(args, "profile", False) or spec.get("use_profile") is True:
            profile_applied = _apply_profile_defaults(spec)
        else:
            _normalize_paths(spec)
    except Exception as exc:
        preparation_error = exc  # 解析失败同样保留轮次，不能执行服务。
    common.register_secrets(spec.get("env", {}))
    for name in ("cmd", "setup_cmd", "verify_cmd", "cleanup_cmd"):
        parts = _split_cmd(spec.get(name))
        for index, part in enumerate(parts[:-1]):
            if part.lstrip("-").lower() in common.SENSITIVE_KEY_HINTS:
                common.RUNTIME_SECRETS.add(parts[index + 1])
    common.RUNTIME_SECRETS.update(x for x in spec.get("redact", []) if isinstance(x, str) and x)
    # 只 stat 已声明的入口/配置，使原路径脚本修复、画像更新也属于输入变化。
    inputs = []
    if project:
        files = [project / source for source in spec.get("secret_config_files", []) if isinstance(source, str)]
        if suite.get("config_source"):
            files.append(project / suite["config_source"])
        if getattr(args, "profile", False) or spec.get("use_profile"):
            files.append(project / ".lxl-skills/profile.json")
        for name in ("cmd", "setup_cmd", "verify_cmd", "cleanup_cmd"):
            raw_cwd = spec.get("cwd") if name == "cmd" else spec.get(name.replace("_cmd", "_cwd"))
            directory = project / raw_cwd if raw_cwd else project
            for index, part in enumerate(_split_cmd(spec.get(name))):
                path = directory / part
                if index == 0 and (os.name == "nt" or path.suffix.lower() == ".exe"):
                    path = _command_path(part, directory) or path
                if path.suffix.lower() in (".py", ".ps1", ".sh", ".js", ".mjs", ".cjs", ".ts", ".dll", ".exe", ".csproj"):
                    files.append(path)
        for path in files:
            try:
                stat = path.stat()
                inputs.append((str(path), stat.st_mtime_ns, stat.st_size))
            except OSError:
                inputs.append((str(path), None, None))
    execution = dict(id=uuid.uuid4().hex, at=common.timestamp(), input_digest=evidence.digest([spec, inputs]),
                     retry_note=spec.get("retry_note", ""))
    result = None
    try:
        history = (previous or {}).get("history", [])
        if len(history) >= 2 and all(not r.get("passed") and
                r.get("execution", {}).get("input_digest") == execution["input_digest"] for r in history[-2:]):
            bad("NO_PROGRESS", "连续两轮相同输入失败，请核实根因并改变输入或补充 retry_note 新依据")
        if preparation_error:
            raise preparation_error
        prior_scopes = (previous or {}).get("result", {}).get("cleanup_scope", [])
        spec["_cleanup_scope"] = evidence.cleanup_scope(spec.get("cleanup_scope", []), prior_scopes)
        spec["_execution"] = execution
        result = _run_spec(args, spec, profile_applied)
        return result
    except Exception as exc:
        result = dict(passed=False, failures=[str(exc)], execution=execution,
                      cleanup_scope=spec.get("_cleanup_scope", (previous or {}).get("result", {}).get("cleanup_scope", [])))
        if isinstance(exc, common.StateError):
            raise VerifyError(exc.code, str(exc)) from exc
        raise
    finally:
        if result is not None:
            execution["directories"] = {k: spec[k] for k in ("root", "cwd", "setup_cwd", "verify_cwd", "cleanup_cwd") if k in spec}
            execution["command"] = spec.get("cmd")
            result.update(common.safe_value(result, protocol=True))
            if project and project.is_dir() and task and (suite or previous or bound is not None):
                try:
                    saved = evidence.save_service(project, task, result, previous, expected_binding=bound)
                    if saved:
                        result["execution_round"] = len(saved["history"])
                except (common.StateError, OSError) as exc:
                    result["passed"] = False
                    result["failures"].append(common.redact_text(f"服务验收缓存写入失败：{exc}"))


def _preflight_nested_suite(
    spec: schemas.ServiceVerifySpec,
    cmd: list[str],
    cwd: str,
    ports: list[int],
    ready: dict,
    writes: bool,
    has_cleanup_cmd: bool,
    dotnet_env: dict[str, str] | None,
):
    http_suite_cfg = spec.get("http_suite")
    if not http_suite_cfg:
        return None, None, None, 0.0, False, writes
    outer_timeout = suite_timeout(http_suite_cfg)
    suite_root = http_suite_cfg.get("root") or spec.get("root") or cwd
    suite_payload = dict(http_suite_cfg["payload"])
    raw_suite = dict(suite_payload["suite"])
    raw_suite["redact"] = list(raw_suite.get("redact", [])) + sorted(common.RUNTIME_SECRETS)
    suite_cases = raw_suite.get("cases") if isinstance(raw_suite.get("cases"), list) else []
    suite_has_writes = any(
        isinstance(c, dict) and (
            c.get("mode") == "write_isolated"
            or (str(c.get("method") or "GET").upper() not in ("GET", "HEAD", "OPTIONS")
                and not (str(c.get("method") or "GET").upper() == "POST" and c.get("mode") == "read_only"))
        )
        for c in suite_cases
    )
    if not suite_root:
        bad("INVALID_INPUT", "http_suite 需要 root 或 cwd")
    http_suite = _suite_api()
    base_has_writes = False
    base_has_http_cleanup = False
    if http_suite_cfg.get("base_suite"):
        try:
            base_cases, base_cleanup = http_suite.load_base_suite(
                http_suite.project_root(suite_root), http_suite_cfg["base_suite"], external=has_cleanup_cmd)
        except (http_suite.SuiteError, common.StateError) as exc:
            raise VerifyError(exc.code, str(exc)) from exc
        base_has_writes = any(isinstance(c, dict) and http_suite.is_write_case(c) for c in base_cases)
        base_has_http_cleanup = bool(base_cleanup)
    # 仅当外层配置了 cleanup_cmd，且内层未自配 HTTP cleanup（或显式声明 data_writes=True）时，
    # 才由外层托管嵌套 http_suite 写用例清理并强制核验 remaining=0，避免影响既有“内层 HTTP 清理 + 外层临时文件清理”用法。
    raw_has_http_cleanup = (isinstance(raw_suite.get("cleanup"), list) and bool(raw_suite.get("cleanup"))) or base_has_http_cleanup
    suite_external_cleanup = False
    if has_cleanup_cmd and (not raw_has_http_cleanup or writes):
        if suite_has_writes or base_has_writes:
            writes = True
        # 只做临时文件清理时，不能代替上轮的数据核零。
        suite_external_cleanup = writes
    context_fields = [cmd, cwd, ports, ready, writes, spec.get("env"), spec.get("environment_id"),
                      *[spec.get(k) for k in ("setup_cmd", "verify_cmd", "cleanup_cmd",
                                             "setup_cwd", "verify_cwd", "cleanup_cwd")]]
    if dotnet_env is not None:
        context_fields.append(dotnet_env)
    context = evidence.digest(context_fields)
    suite_payload["suite"] = dict(raw_suite, _nested_service=True, _service_context=context)
    suite_payload["suite"]["_external_cleanup"] = suite_external_cleanup
    try:
        http_suite.preflight(http_suite.project_root(suite_root), suite_payload,
                             http_suite_cfg.get("base_suite"), http_suite_cfg.get("export_suite"))
    except (http_suite.SuiteError, common.StateError) as exc:
        error = VerifyError(exc.code, str(exc))
        error.recovery = getattr(exc, "recovery", None)
        raise error from exc
    return http_suite, suite_root, suite_payload, outer_timeout, suite_external_cleanup, writes


def _probe_service_ready(
    proc,
    tcp_port: int,
    tcp_timeout: float,
    http_url: str | None,
    http_method: str,
    http_headers: dict,
    http_body,
    http_expect: list[int],
    http_timeout: float,
    http_retries: int,
    retry_interval: float,
    result: dict,
    remaining,
    t0: float,
    process_started: float | None,
    diagnostics: bool,
    timing: dict | None,
) -> tuple[bool, bool]:
    # 2. 第一阶段：快速 TCP 端口就绪探测。
    tcp_deadline = time.perf_counter() + remaining(tcp_timeout)
    tcp_ok = False
    while time.perf_counter() < tcp_deadline:
        if proc.poll() is not None:
            result["failures"].append(f"服务在 TCP 就绪前提前退出，exit_code={proc.returncode}")
            break
        if _tcp_connect_open(tcp_port, "127.0.0.1", socket.AF_INET, timeout=0.25) or (
            socket.has_ipv6 and _tcp_connect_open(tcp_port, "::1", socket.AF_INET6, timeout=0.25)
        ):
            tcp_ok = True
            result["process"]["tcp_ready_s"] = round(time.perf_counter() - t0, 2)
            break
        time.sleep(0.25)

    if not tcp_ok and not result["failures"]:
        result["failures"].append(f"TCP 端口 {tcp_port} 在 {tcp_timeout}s 内未就绪")
    if diagnostics:
        timing["tcp_probe"] = round((time.perf_counter() - process_started) * 1000, 3)

    # 3. 第二阶段：可选 HTTP 探活（默认单次超时 15s，失败时记录真实原因）。
    if diagnostics:
        http_probe_started = time.perf_counter()
    http_ok = True
    if tcp_ok and http_url:
        http_ok = False
        last_probe = ""
        for attempt in range(1, max(1, http_retries) + 1):
            if proc.poll() is not None:
                result["failures"].append(f"服务在 HTTP 探活阶段退出，exit_code={proc.returncode}")
                break
            code, _, err = _http_request(
                http_url, method=http_method, headers=http_headers,
                body=http_body, timeout=remaining(http_timeout),
            )
            if not err and code in http_expect:
                http_ok = True
                result["process"]["http_ready_s"] = round(time.perf_counter() - t0, 2)
                break
            last_probe = f"attempt={attempt} status={code} err={err or 'unexpected_status'}"
            if attempt < http_retries:
                time.sleep(remaining(retry_interval))
        if not http_ok and not result["failures"]:
            result["failures"].append(f"HTTP 探活失败 ({http_url}): {last_probe}")
    if diagnostics:
        timing["http_probe"] = round((time.perf_counter() - http_probe_started) * 1000, 3)
    return tcp_ok, http_ok


def _run_nested_http_suite(
    args: argparse.Namespace,
    http_suite_cfg: dict,
    suite_root: str,
    suite_payload: dict,
    outer_timeout: float,
    suite_external_cleanup: bool,
    aux_env: dict[str, str] | None,
    redact_secrets: list[str],
    remaining,
    result: dict,
) -> None:
    suite_script = Path(__file__).with_name("http_suite.py")
    suite_cmd = [sys.executable, "-B", str(suite_script), "--root", str(suite_root), "--input", "-", "--nested-service"]
    if suite_external_cleanup:
        suite_cmd.append("--external-cleanup")
    if http_suite_cfg.get("details"):
        suite_cmd.append("--details")
    if getattr(args, "diagnostics", False) or http_suite_cfg.get("diagnostics"):
        suite_cmd.append("--diagnostics")
    if http_suite_cfg.get("base_suite"):
        suite_cmd.extend(["--base-suite", str(http_suite_cfg["base_suite"])])
    if http_suite_cfg.get("export_suite"):
        suite_cmd.extend(["--export-suite", str(http_suite_cfg["export_suite"])])
    if remaining(outer_timeout) < outer_timeout:
        raise TimeoutError("剩余预算不足以完成嵌套批测和清理，未启动批测")
    sproc = run_managed(
        suite_cmd,
        input=json.dumps(suite_payload, ensure_ascii=False).encode("utf-8"),
        env=aux_env,
        timeout=outer_timeout,
    )
    decoded_out = common.decode_output_bytes(sproc.stdout)
    try:
        sjson = json.loads(decoded_out)
    except json.JSONDecodeError:
        sjson = {
            "ok": False,
            "raw_stdout": redact_text(decoded_out[-1000:], redact_secrets),
            "raw_stderr": redact_text(common.decode_output_bytes(sproc.stderr)[-1000:], redact_secrets),
        }
    result["http_suite"] = sjson
    if sproc.returncode != 0 or not sjson.get("ok") or (
        isinstance(sjson.get("result"), dict) and sjson["result"].get("result") != "passed"
    ):
        result["failures"].append("http_suite 验收未通过")


def _run_verification_phase(
    args: argparse.Namespace,
    spec: schemas.ServiceVerifySpec,
    http_suite_cfg: dict | None,
    suite_root: str | None,
    suite_payload: dict | None,
    outer_timeout: float,
    suite_external_cleanup: bool,
    default_base_url: str,
    aux_env: dict[str, str] | None,
    redact_secrets: list[str],
    end: float,
    remaining,
    result: dict,
    diagnostics: bool,
    timing: dict | None,
) -> None:
    if diagnostics:
        verification_started = time.perf_counter()
        setup_started = time.perf_counter()
    setup_cmd = spec.get("setup_cmd")
    setup_ok = True
    if setup_cmd:
        setup_res = _run_aux_cmd(setup_cmd, cwd=spec["setup_cwd"], env=aux_env,
                                 timeout=remaining(spec.get("setup_timeout", 60.0)),
                                 redact_secrets=redact_secrets)
        result["setup"] = setup_res
        if not setup_res["ok"]:
            setup_ok = False
            result["failures"].append(f"setup_cmd 失败，exit_code={setup_res['exit_code']}")
    if diagnostics:
        timing["setup"] = round((time.perf_counter() - setup_started) * 1000, 3)

    if setup_ok:
        if diagnostics:
            cases_started = time.perf_counter()
        for case in spec.get("cases") or []:
            remaining(1)
            cres = _run_case(case, base_url=default_base_url, redact_secrets=redact_secrets, deadline=end)
            result["cases"].append(cres)
            if not cres["passed"]:
                result["failures"].append(f"case[{cres['id']}]: {'; '.join(cres['errors'])}")
        if diagnostics:
            timing["cases"] = round((time.perf_counter() - cases_started) * 1000, 3)

        if diagnostics:
            suite_started = time.perf_counter()
        if http_suite_cfg:
            _run_nested_http_suite(
                args, http_suite_cfg, suite_root, suite_payload, outer_timeout,
                suite_external_cleanup, aux_env, redact_secrets, remaining, result,
            )
        if diagnostics:
            timing["http_suite"] = round((time.perf_counter() - suite_started) * 1000, 3)

        if diagnostics:
            verify_started = time.perf_counter()
        verify_cmd = spec.get("verify_cmd")
        if verify_cmd and (not http_suite_cfg or (
                result["http_suite"].get("ok")
                and (result["http_suite"].get("result") or {}).get("result") == "passed")):
            vres = _run_aux_cmd(verify_cmd, cwd=spec["verify_cwd"], env=aux_env,
                                timeout=remaining(spec.get("verify_timeout", 120.0)),
                                redact_secrets=redact_secrets)
            result["verify_cmd"] = vres
            if not vres["ok"]:
                result["failures"].append(f"verify_cmd 失败，exit_code={vres['exit_code']}")
        if diagnostics:
            timing["verify_command"] = round((time.perf_counter() - verify_started) * 1000, 3)
    if diagnostics:
        timing["verification"] = round((time.perf_counter() - verification_started) * 1000, 3)


def _cleanup_and_stop_service(
    spec: schemas.ServiceVerifySpec,
    proc,
    ports: list[int],
    stop_timeout: float,
    writes: bool,
    aux_env: dict[str, str] | None,
    redact_secrets: list[str],
    out_fh,
    err_fh,
    out_log: Path,
    err_log: Path,
    log_tail_lines: int,
    result: dict,
    diagnostics: bool,
    timing: dict | None,
) -> None:
    # 5. 先清理业务测试数据，再终止进程树，最后核实所有端口释放。
    if diagnostics:
        cleanup_started = time.perf_counter()
    cleanup_cmd = spec.get("cleanup_cmd")
    if cleanup_cmd:
        try:
            cres = _run_aux_cmd(cleanup_cmd, cwd=spec["cleanup_cwd"], env=aux_env,
                                timeout=float(spec.get("cleanup_timeout", 60.0)),
                                redact_secrets=redact_secrets, capture_json=True)
            counts = cres.pop("_json", None)
            result["cleanup"] = cres
            if (writes or result["cleanup_scope"]) and cres["ok"]:
                if writes and (not isinstance(counts, dict) or not json_equal(counts.get("remaining"), 0)):
                    result["failures"].append("未取得实测零残留证据")
                elif writes:
                    result["data_cleanup"] = "verified_zero"
                    cres["remaining"] = 0
                if not evidence.verify_scope(result["cleanup_scope"], counts):
                    result["failures"].append("仍有未回查的清理范围，不能以本地核零代替")
            if not cres["ok"]:
                result["failures"].append(f"cleanup_cmd 失败，exit_code={cres['exit_code']}")
        except Exception as exc:
            result["cleanup"] = {"ok": False, "error": redact_text(str(exc), redact_secrets)}
            result["failures"].append(f"cleanup_cmd 异常: {redact_text(str(exc), redact_secrets)}")
    if diagnostics:
        timing["cleanup"] = round((time.perf_counter() - cleanup_started) * 1000, 3)

    if diagnostics:
        stop_started = time.perf_counter()
    if proc is not None:
        try:
            stop_info = stop_service(proc, stop_timeout)
        except Exception as exc:
            result["failures"].append(f"进程树停止异常：{type(exc).__name__}")
            stop_info = dict(exited=False, exit_code=proc.poll(), method="unconfirmed")
        if stop_info["method"] == "already_exited":
            result["failures"].append(f"主动停服前服务已退出，exit_code={stop_info['exit_code']}")
        result["process"]["exited"] = stop_info["exited"]
        result["process"]["exit_code"] = stop_info["exit_code"]
        result["process"]["stop_method"] = stop_info["method"]
        if not stop_info["exited"]:
            result["failures"].append("服务进程未能确认退出")
    if diagnostics:
        timing["process_stop"] = round((time.perf_counter() - stop_started) * 1000, 3)

    for stream in (out_fh, err_fh):
        try:
            stream.close()
        except OSError:
            result["failures"].append("日志句柄关闭失败")

    release_started = time.perf_counter()
    release_deadline = release_started + stop_timeout
    final_ports = []
    while True:
        final_ports = [inspect_port(p) for p in ports]
        if all(s["released"] for s in final_ports) or time.perf_counter() >= release_deadline:
            break
        time.sleep(0.25)
    result["ports_final"] = final_ports
    result["ports_released"] = all(s["released"] for s in final_ports)
    if not result["ports_released"]:
        still = [s["port"] for s in final_ports if not s["released"]]
        result["failures"].append(f"端口未确认释放: {still}")
    if diagnostics:
        timing["port_release"] = round((time.perf_counter() - release_started) * 1000, 3)

    if result["failures"]:
        result["service_out_tail"] = redact_text(_tail_file(out_log, log_tail_lines), redact_secrets)
        result["service_err_tail"] = redact_text(_tail_file(err_log, log_tail_lines), redact_secrets)


def _finalize_service_result(
    result: dict,
    http_suite_cfg: dict | None,
    http_suite_mod,
    suite_root: str | None,
    suite_payload: dict | None,
    profile_applied: dict | None,
    registered,
    bound_task: str | None,
    diagnostics: bool,
    run_started: float | None,
    timing: dict | None,
) -> schemas.ServiceVerifyResult:
    if profile_applied:
        result["profile_applied"] = profile_applied
    if registered:
        result["temporary_evidence"] = {"task": bound_task, "files": registered}
    # 纯探活仍可成功，调用者可单独识别业务验证是否实际执行。
    result["verification_sources"] = [key for key in ("cases", "http_suite", "verify_cmd") if result[key]]
    result["passed"] = (
        len(result["failures"]) == 0
        and result["process"]["exited"]
        and result["ports_released"]
    )
    if http_suite_cfg:
        nested = (result.get("http_suite") or {}).get("result") or {}
        deferred = nested.pop("_deferred_export", None)
        root = Path(suite_root).resolve()
        publish = None
        if deferred and result["passed"]:
            def publish():
                return http_suite_mod.write_export(root, http_suite_cfg["export_suite"], deferred)
        elif deferred:
            nested["export_skipped"] = "外层验收未通过，保留原套件"
        try:
            evidence.finalize_service(root, suite_payload["suite"], result, publish)
        except (common.StateError, http_suite_mod.SuiteError, OSError) as exc:
            result["passed"] = False
            result["failures"].append(f"服务验收记录未确认：{exc}")
    if diagnostics:
        timing["total"] = round((time.perf_counter() - run_started) * 1000, 3)
        result["diagnostics"] = {"timing_ms": timing}
    return result


def _prepare_run_context(
    spec: schemas.ServiceVerifySpec,
    diagnostics: bool,
    run_started: float | None,
    timing: dict | None,
) -> dict:
    if not isinstance(spec.get("cases", []), list):
        bad("INVALID_CASE", "cases 必须是数组")
    spec["cases"] = [normalize_case(case) for case in spec.get("cases", [])]
    if len(spec["cases"]) > 5:
        bad("INVALID_CASE", "More than five cases require http_suite")
    ids = [case["id"] for case in spec["cases"]]
    if len(ids) != len(set(ids)):
        bad("INVALID_CASE", "Case ids must be unique")
    if spec.get("transport", "curl") != "curl":
        bad("INVALID_INPUT", "transport only supports curl")
    cmd = spec.get("cmd")
    if not isinstance(cmd, list) or not cmd:
        bad("INVALID_INPUT", "run 需要非空数组 cmd")
    cmd = [str(x) for x in cmd]
    for name in ("cmd", "setup_cmd", "verify_cmd", "cleanup_cmd"):
        if name == "cmd" or spec.get(name) is not None:
            _preflight_command(spec.get(name), spec["cwd" if name == "cmd" else name.replace("_cmd", "_cwd")], name)
    config_files = spec.get("secret_config_files", [])
    if not isinstance(config_files, list):
        bad("INVALID_INPUT", "secret_config_files 必须是路径数组")
    for source in config_files:
        try:
            configuration.read_jsonc(Path(spec.get("root") or spec["cwd"]) / source)
        except (ValueError, OSError) as exc:
            bad("CONFIG_READ_FAILED", str(exc))
    env, dotnet_env = _service_environment(cmd, spec)
    cwd = spec["cwd"]
    ports = parse_ports(spec.get("ports") or [])
    if not ports:
        bad("INVALID_INPUT", "run 至少需要声明一个监听端口 ports")
    ready = spec.get("ready") or {}
    tcp_port = int(ready.get("tcp_port", ports[0]))
    for case in spec["cases"]:
        _validate_base_url(case.get("base_url") or spec.get("base_url") or f"http://127.0.0.1:{tcp_port}")
    if spec["cases"]:
        _suite_api().curl_executable()
    tcp_timeout = float(ready.get("tcp_timeout", 30.0))
    http_url = ready.get("http_url")
    http_method = str(ready.get("http_method", "GET"))
    if http_url and http_method.upper() not in ("GET", "HEAD", "OPTIONS") and not (
            http_method.upper() == "POST" and ready.get("mode") == "read_only"):
        bad("INVALID_INPUT", "探活只能使用只读请求，查询 POST 须声明 mode=read_only")
    writes = spec.get("data_writes", False)
    if type(writes) is not bool or ((spec.get("setup_cmd") or spec.get("verify_cmd")) and "data_writes" not in spec):
        bad("INVALID_INPUT", "使用辅助命令须声明 data_writes 布尔值")
    for case in spec["cases"]:
        method = str(case.get("method") or "GET").upper()
        if case.get("mode") == "write_isolated" or (method not in ("GET", "HEAD", "OPTIONS") and
                not (method == "POST" and case.get("mode") == "read_only")):
            writes = True
    cleanup = spec.get("cleanup_cmd")
    has_cleanup_cmd = (isinstance(cleanup, list) and bool(cleanup) and bool(str(cleanup[0]).strip())) or (
        isinstance(cleanup, str) and bool(cleanup.strip())
    )
    if writes and not has_cleanup_cmd:
        bad("CLEANUP_REQUIRED", "业务写入须配置 cleanup_cmd 并返回实际残留数量（末行 JSON {\"remaining\":0}）")
    if any(r["status"] != "verified_zero" for r in spec["_cleanup_scope"]) and not has_cleanup_cmd:
        bad("CLEANUP_REQUIRED", "存在未回查的清理范围，须配置 cleanup_cmd 逐项核实（仅校验残留归零，勿将业务断言失败混入退出码）")
    http_headers = ready.get("http_headers") or {}
    http_expect = ready.get("http_expect_status", [200])
    if not isinstance(http_expect, list):
        http_expect = [int(http_expect)]
    http_timeout = float(ready.get("http_timeout", 15.0))
    http_retries = int(ready.get("http_retries", 5))
    retry_interval = float(ready.get("retry_interval", 1.0))
    stop_timeout = float(spec.get("stop_timeout", 10.0))

    http_suite_cfg = spec.get("http_suite")
    http_suite_mod, suite_root, suite_payload, outer_timeout, suite_external_cleanup, writes = (
        _preflight_nested_suite(spec, cmd, cwd, ports, ready, writes, has_cleanup_cmd, dotnet_env)
    )

    bound_task = spec.get("task_id") or (suite_payload["suite"].get("task_id") if suite_payload else None)
    bound_root = spec.get("root") or suite_root or cwd
    if bound_task and bound_root:
        allowed = evidence.task_side_effects(Path(bound_root).resolve(), bound_task)
        if allowed is not None:
            if "service_start" not in allowed:
                bad("AUTHORIZATION_SCOPE_VIOLATION", "当前任务未授权启动服务")
            if writes and "db_write" not in allowed:
                bad("AUTHORIZATION_SCOPE_VIOLATION", "当前任务未授权写入测试数据")

    registered = None
    if "temporary_files" in spec:
        temp_files = spec["temporary_files"]
        if not isinstance(temp_files, list):
            bad("INVALID_INPUT", "temporary_files 必须是数组")
        if temp_files:
            if not bound_root or not bound_task:
                bad("INVALID_INPUT", "登记临时文件需要 root 和 task_id")
            try:
                registered = evidence.temporary_files(Path(bound_root).resolve(), bound_task, temp_files)
            except common.StateError as exc:
                bad(exc.code, str(exc))

    # 允许显式收紧整轮预算，默认按原各阶段限额估算，清理始终另计。
    budget = float(spec.get("run_timeout", tcp_timeout + max(1, http_retries) * (http_timeout + retry_interval)
                        + sum(float(x.get("timeout", x.get("timeout_seconds", 20))) for x in spec["cases"])
                        + (outer_timeout if http_suite_cfg else 0) + float(spec.get("setup_timeout", 60))
                        + float(spec.get("verify_timeout", 120)) + 15))
    if any(not math.isfinite(x) or x <= 0 for x in (budget, tcp_timeout, http_timeout, stop_timeout)):
        bad("INVALID_INPUT", "超时必须是有限正数")
    if http_suite_cfg and budget <= outer_timeout:
        bad("INVALID_INPUT", "run_timeout 不足以完成嵌套套件及服务启动")

    # 1. 启动前先核实端口空闲，避免误撞已有实例。
    pre_status = [inspect_port(p) for p in ports]
    busy = [s["port"] for s in pre_status if s["listening"]]
    if busy:
        bad("PORT_IN_USE", f"目标端口已被占用，拒绝启动新实例：{busy}")
    unknown = [s["port"] for s in pre_status if not s["released"]]
    if unknown:
        bad("PORT_UNKNOWN", f"无法确认端口空闲，拒绝启动新实例：{unknown}")
    if diagnostics:
        timing["preflight"] = round((time.perf_counter() - run_started) * 1000, 3)

    needs_aux = http_suite_cfg or spec.get("setup_cmd") or spec.get("verify_cmd") or cleanup
    redact_secrets = [s for s in (spec.get("redact") or []) if isinstance(s, str) and s]
    redact_secrets.extend(_collect_secret_headers(http_headers))
    return {
        "cmd": cmd, "env": env, "dotnet_env": dotnet_env, "cwd": cwd, "ports": ports,
        "tcp_port": tcp_port, "tcp_timeout": tcp_timeout, "http_url": http_url,
        "http_method": http_method, "http_headers": http_headers, "http_body": ready.get("http_body"),
        "http_expect": http_expect, "http_timeout": http_timeout, "http_retries": http_retries,
        "retry_interval": retry_interval, "stop_timeout": stop_timeout,
        "log_tail_lines": int(spec.get("log_tail_lines", 30)), "writes": writes,
        "http_suite_cfg": http_suite_cfg, "http_suite_mod": http_suite_mod,
        "suite_root": suite_root, "suite_payload": suite_payload,
        "outer_timeout": outer_timeout, "suite_external_cleanup": suite_external_cleanup,
        "bound_task": bound_task, "registered": registered, "end": time.monotonic() + budget,
        "aux_env": _python_env(dotnet_env) if needs_aux else None,
        "redact_secrets": redact_secrets,
        "default_base_url": spec.get("base_url") or f"http://127.0.0.1:{tcp_port}",
    }


def _run_spec(
    args: argparse.Namespace,
    spec: schemas.ServiceVerifySpec,
    profile_applied: dict | None = None,
) -> schemas.ServiceVerifyResult:
    diagnostics = getattr(args, "diagnostics", False)
    run_started = time.perf_counter() if diagnostics else None
    timing = {} if diagnostics else None
    ctx = _prepare_run_context(spec, diagnostics, run_started, timing)
    end = ctx["end"]

    def remaining(limit):
        left = end - time.monotonic()
        if left <= 0:
            raise TimeoutError("整轮服务验收预算耗尽")
        return min(float(limit), left)

    result = {
        "passed": False,
        "execution": spec["_execution"],
        "cleanup_scope": spec["_cleanup_scope"],
        "process": {
            "cmd": ctx["cmd"],
            "runtime": "dotnet" if ctx["dotnet_env"] is not None else "other",
            "dotnet_environment": ctx["dotnet_env"],
            "cwd": ctx["cwd"],
            "ports": ctx["ports"],
            "started_at": None,
            "pid": None,
            "tcp_ready_s": None,
            "http_ready_s": None,
            "exited": False,
            "exit_code": None,
        },
        "setup": None,
        "cases": [],
        "http_suite": None,
        "verify_cmd": None,
        "cleanup": None,
        "data_writes": ctx["writes"],
        "data_cleanup": "pending" if ctx["writes"] else "none",
        "ports_released": False,
        "ports_final": [],
        "failures": [],
    }

    with tempfile.TemporaryDirectory(prefix="lxl_svc_", ignore_cleanup_errors=True) as tmp_dir:
        tmp_path = Path(tmp_dir)
        out_log = tmp_path / "service_out.log"
        err_log = tmp_path / "service_err.log"
        proc = None
        out_fh = out_log.open("w", encoding="utf-8", errors="replace")
        err_fh = err_log.open("w", encoding="utf-8", errors="replace")
        try:
            popen_kwargs = {
                "cwd": ctx["cwd"],
                "env": ctx["env"],
                "stdin": subprocess.DEVNULL,
                "stdout": out_fh,
                "stderr": err_fh,
            }
            t0 = time.perf_counter()
            result["process"]["started_at"] = common.timestamp()
            proc = start_service(ctx["cmd"], **popen_kwargs)
            result["process"]["pid"] = proc.pid
            process_started = time.perf_counter() if diagnostics else None
            if diagnostics:
                timing["process_start"] = round((process_started - t0) * 1000, 3)

            tcp_ok, http_ok = _probe_service_ready(
                proc, ctx["tcp_port"], ctx["tcp_timeout"], ctx["http_url"], ctx["http_method"],
                ctx["http_headers"], ctx["http_body"], ctx["http_expect"], ctx["http_timeout"],
                ctx["http_retries"], ctx["retry_interval"],
                result, remaining, t0, process_started, diagnostics, timing,
            )

            # 4. 执行 setup_cmd、内置 cases 与 verify_cmd。
            if tcp_ok and http_ok:
                _run_verification_phase(
                    args, spec, ctx["http_suite_cfg"], ctx["suite_root"], ctx["suite_payload"],
                    ctx["outer_timeout"], ctx["suite_external_cleanup"], ctx["default_base_url"],
                    ctx["aux_env"], ctx["redact_secrets"], end, remaining, result, diagnostics, timing,
                )
            elif diagnostics:
                timing["verification"] = 0.0
        except subprocess.TimeoutExpired as exc:
            result["failures"].append(f"执行超时（{exc.timeout} 秒），已转入清理")
        except Exception as exc:
            result["failures"].append(f"验收中断：{type(exc).__name__}：{redact_text(str(exc), ctx['redact_secrets'])}")
        finally:
            _cleanup_and_stop_service(
                spec, proc, ctx["ports"], ctx["stop_timeout"], ctx["writes"], ctx["aux_env"],
                ctx["redact_secrets"], out_fh, err_fh, out_log, err_log, ctx["log_tail_lines"],
                result, diagnostics, timing,
            )

    return _finalize_service_result(
        result, ctx["http_suite_cfg"], ctx["http_suite_mod"], ctx["suite_root"], ctx["suite_payload"],
        profile_applied, ctx["registered"], ctx["bound_task"], diagnostics, run_started, timing,
    )


def op_template(args: argparse.Namespace) -> dict:
    if args.mode == "l2":
        result = {
            "mode": "l2",
            "template": {
                "root": "<项目根目录绝对路径>",
                "cmd": ["<启动命令>", "<入口参数>"],
                "cwd": "<项目启动目录绝对路径>",
                "ports": [8080],
                "ready": {
                    "tcp_port": 8080,
                    "http_url": "http://127.0.0.1:8080/api/health",
                    "http_method": "GET",
                    "mode": "read_only",
                    "http_timeout": 15,
                },
                "data_writes": False,
                "secret_config_files": [],
                "cleanup_scope": [],
                "setup_cmd": None,
                "http_suite": {
                    "root": "<项目绝对路径>",
                    "payload": {
                        "suite": {
                            "task_id": "demo-20261221",
                            "requirement_revision": 1,
                            "base_url": "http://127.0.0.1:8080",
                            "config_source": "<HostDir>/appsettings.json",
                            "report": ".lxl-skills/deliveries/demo-20261221.md",
                            "cases": [
                                {
                                    "id": "c1",
                                    "acceptance_id": "AC-01",
                                    "name": "示例只读用例",
                                    "mode": "read_only",
                                    "method": "GET",
                                    "path": "/api/health",
                                    "expected": {"status": 200, "text_contains": ["ok"]},
                                },
                            ],
                        }
                    },
                },
                "verify_cmd": None,
                "cleanup_cmd": None,
            },
            "notes": [
                "root 固定项目根；cwd 为服务目录；辅助目录缺省为 root，显式 setup_cwd/verify_cwd/cleanup_cwd 优先",
                "secret_config_files 填已核实的敏感 JSONC 配置相对路径，仅进程内读取并脱敏输出",
                "cleanup_scope 按 id/target 登记实际副作用；cleanup_cmd 末行 scopes 须逐项返回 id/target/remaining=0/source",
                "查询型 POST 探活须显式设置 ready.http_method='POST' 与 ready.mode='read_only'",
                "config_source 须相对 http_suite.root（多项目仓库写 <HostDir>/appsettings.json）",
                "只读预检回看响应结构用顶层 cases 配 include_body=true，勿用正式 task_id 跑临时 http_suite",
                'text_contains、text_not_contains、not_null 均为数组（元素须为非空字符串），如 ["ok"]，不能传单个字符串',
                "run 结果已自动缓存，finish 复用摘要；非 HTTP 必验项（含 AC-CLEANUP）仍需按实际验收编号补交 business_checks",
                "temporary_files 仅登记已存在且不再变化的本任务文件；无需另存 run-result.json/run-error.txt 或重复读结果",
                "含写用例且无 HTTP 物理删除接口时，配置外层 cleanup_cmd（末行输出 JSON {\"remaining\":0}）即可托管嵌套 http_suite 清理",
                "纯 HTTP 清理除 RESTful GET 回查外，也支持 body 传 {{case.id}} 与 cleanup_contract.verify_method='POST' + verify_body",
                "跨服务取 Token 在 http_suite.payload.suite.auth 配独立 url 与 ${ENV:VAR}，用例以 {{auth.<var>}} 引用；setup_cmd 退出即回收子进程，不可拉起常驻后台代理",
                "仅修正上轮 failed 用例请求输入且不改 expected 断言时，可加 fixture_fix_reason 同版本全量重跑并自动留痕",
            ],
            "checkpoint_examples": {
                "build": {"command": "<本轮实际构建命令>", "exit_code": 0, "errors": 0},
                "business_check": {"acceptance_id": "<非 HTTP 必验编号，如 AC-CLEANUP>",
                                   "expected": "<已确认预期>", "actual": "<已有实测结果>",
                                   "source": "<实测出处>", "passed": True},
                "note": "仅以真实结果替换占位符；build 不接受 warnings 等额外字段，项目警告要求使用 project_checks",
            },
        }
        if getattr(args, "scenario", None) == "write-read":
            spec = result["template"]
            spec["data_writes"] = True
            spec["cleanup_cmd"] = ["<本任务清理并实测核零的命令>"]
            suite = spec["http_suite"]["payload"]["suite"]
            suite["cases"] = [
                dict(id="create", acceptance_id="AC-01", name="创建本任务记录", mode="write_isolated",
                     method="POST", path="/api/items", headers={"Content-Type": "application/json"},
                     body={"code": "<本任务唯一编号>"}, extract={"id": "data.id"},
                     expected={"status": 200, "json_equals": {"ok": True}}),
                dict(id="lookup", acceptance_id="AC-02", name="按创建结果查询", mode="dependent",
                     method="GET", path="/api/items/{{create.id}}", depends_on=["create"],
                     expected={"status": 200, "json_equals": {"data.code": "<本任务唯一编号>"}}),
            ]
            result["notes"].insert(0, "按已确认场景替换占位符和断言；depends_on 仅表达实际数据依赖，独立记录不串链，写入仍串行。")
            result["acceptance_matrix"] = {
                "write": ["写入后查询回显", "未传字段", "显式空值", "已确认的长度上下界", "旧能力回归"],
                "query": ["精确命中", "子串命中（需求要求时）", "不命中", "原有筛选排序分页"],
                "note": "按适用项合并并复用夹具；长度上限 N 验 N/N+1，核实省略与显式空值；不为测试修改业务语义",
            }
        return result
    if getattr(args, "scenario", None) == "write-read":
        bad("INVALID_INPUT", "写后查询模板请使用 --mode l2")
    return {
        "mode": "l1",
        "template": {
            "cmd": ["<启动命令>", "<入口参数>"],
            "cwd": "<项目启动目录绝对路径>",
            "ports": [8080],
            "ready": {
                "tcp_port": 8080,
                "http_url": "http://127.0.0.1:8080/api/items",
                "http_method": "POST",
                "mode": "read_only",
                "http_body": {"pageIndex": 1, "pageSize": 1},
                "http_timeout": 15,
            },
            "cases": [
                {
                    "id": "sort_asc",
                    "acceptance_id": "AC-01",
                    "name": "按编号升序查询",
                    "mode": "read_only",
                    "method": "POST",
                    "path": "/api/items",
                    "include_body": True,
                    "headers": {"Content-Type": "application/json"},
                    "body": {"pageIndex": 1, "pageSize": 10, "sortOrder": 1},
                    "expected": {
                        "status": 200,
                        "json_equals": {"page.pageIndex": 1},
                        "lengths": {"data": {"min": 1}},
                        "order": {"list": "data", "field": "code", "expected": ["A", "B"]},
                    },
                }
            ],
        },
    }


def _launch_endpoints(profiles, notes):
    """按 profile 分组，只生成已核实格式的本机监听地址。"""
    for item in profiles.values():
        if not isinstance(item, dict) or item.get("commandName", "Project") != "Project":
            continue
        raw = item.get("applicationUrl")
        if not isinstance(raw, str):
            continue
        endpoints = {}
        narrowed = False
        for part in raw.split(";"):
            match = LOCAL_ENDPOINT.fullmatch(part.strip().lower())
            if not match or not 1 <= int(match[3]) <= 65535:
                continue
            scheme, host, port = match.groups()
            if host in WILDCARD_HOSTS:
                host = "[::1]" if host == "[::]" else "127.0.0.1"
                narrowed = True
            elif host not in LOOPBACK_HOSTS:
                notes.append(f"候选 {scheme}://{host}:{port} 非回环地址，核实后可显式指定，未自动绑定")
                continue
            endpoints[f"{scheme}://{host}:{int(port)}"] = int(port)
        if endpoints:
            # 同一配置内优先 HTTP，其他端口仍需做占用与释放检查。
            urls = sorted(endpoints, key=lambda url: url.startswith("https:"))
            yield urls, list(dict.fromkeys(endpoints[url] for url in urls)), narrowed


def _extract_ports_from_urls(text: str) -> list[int]:
    found = []
    for match in re.finditer(r"https?://[^/:\s\"']+:(\d{2,5})", text):
        port = int(match.group(1))
        if 1 <= port <= 65535 and port not in found:
            found.append(port)
    return found


def _walk_project_files(root: Path, max_depth: int = 3) -> list[Path]:
    ignore = {".git", ".lxl-skills", "node_modules", "bin", "obj", ".vs", "__pycache__", "dist", "build"}
    collected = []
    root_depth = len(root.parts)
    for dp, dns, fns in os.walk(root):
        cur = Path(dp)
        if len(cur.parts) - root_depth >= max_depth:
            dns[:] = []
        else:
            dns[:] = [d for d in dns if d not in ignore and not d.startswith(".")]
        for fn in fns:
            collected.append(cur / fn)
    return collected


def _detect_profile_stack(root: Path, files: list[Path], requested: str | None):
    slns = sorted(p for p in files if p.suffix.lower() == ".sln")
    csprojs = sorted(p for p in files if p.suffix.lower() == ".csproj")
    pkg_jsons = sorted(p for p in files if p.name == "package.json")
    appsettings = sorted(p for p in files if p.name.lower() == "appsettings.json")
    launch_settings = sorted(p for p in files if p.name.lower() == "launchsettings.json")

    if requested and not csprojs:
        bad("INVALID_INPUT", "未找到指定启动项目")
    hosts: dict[str, tuple[Path, str]] = {}
    commands: dict[str, str] = {}
    stack = "unknown"
    selected_proj: Path | None = None

    if slns or csprojs:
        stack = "dotnet"
        build_target = slns[0].relative_to(root).as_posix() if slns else csprojs[0].relative_to(root).as_posix()
        for proj in csprojs:
            try:
                xml = proj.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue
            if "Microsoft.NET.Sdk.Web" in xml or (proj.parent / "appsettings.json").is_file():
                hosts[proj.relative_to(root).as_posix()] = (proj, xml)
        if requested and requested not in hosts:
            bad("INVALID_INPUT", f"请用 --host 指定候选项目：{list(hosts)}")
        if len(hosts) > 1 and not requested:
            return {
                "early": {
                    "root": str(root),
                    "host_candidates": list(hosts),
                    "profile": {"schema_version": 1, "stack": stack},
                    "hint": "存在多个启动项目，用 --host <项目相对路径.csproj> 指定后再生成画像",
                }
            }
        if hosts:
            selected_proj, xml = hosts[requested] if requested else next(iter(hosts.values()))
            appsettings = [p for p in appsettings if p.parent == selected_proj.parent]
            launch_settings = [p for p in launch_settings if p.parent in
                               (selected_proj.parent, selected_proj.parent / "Properties")]
            if not slns:
                build_target = selected_proj.relative_to(root).as_posix()
            tfm_m = re.search(r"<TargetFramework>([^<]+)</TargetFramework>", xml)
            asm_m = re.search(r"<AssemblyName>([^<]+)</AssemblyName>", xml)
            tfm = tfm_m.group(1).strip() if tfm_m else "net8.0"
            asm = asm_m.group(1).strip() if asm_m else selected_proj.stem
            host_rel = selected_proj.parent.relative_to(root).as_posix()
            dll_rel = f"{host_rel}/bin/Debug/{tfm}/{asm}.dll" if host_rel != "." else f"bin/Debug/{tfm}/{asm}.dll"
            commands["start"] = f"dotnet {dll_rel}"
        commands["build"] = f'dotnet build {build_target} --nologo -v q "-clp:Summary;ErrorsOnly"'
    elif pkg_jsons:
        stack = "node"
        try:
            pkg = json.loads(pkg_jsons[0].read_text(encoding="utf-8-sig"))
            scripts = pkg.get("scripts") or {}
            if "build" in scripts:
                commands["build"] = "npm run build"
            if "test" in scripts:
                commands["test"] = "npm test"
            if "dev" in scripts:
                commands["start"] = "npm run dev"
            elif "start" in scripts:
                commands["start"] = "npm start"
        except (OSError, json.JSONDecodeError):
            pass
    elif any(p.name in ("pyproject.toml", "requirements.txt") for p in files):
        stack = "python"

    return {
        "stack": stack,
        "hosts": hosts,
        "selected_proj": selected_proj,
        "commands": commands,
        "appsettings": appsettings,
        "launch_settings": launch_settings,
    }


def _scan_profile_configs(
    root: Path,
    appsettings: list[Path],
    launch_settings: list[Path],
    commands: dict[str, str],
) -> tuple[list[int], list[str], list[str]]:
    ports: list[int] = []
    config_sources: list[str] = []
    notes: list[str] = []
    for cfg_path in appsettings[:3]:
        rel = cfg_path.relative_to(root).as_posix()
        config_sources.append(rel)
        try:
            raw = cfg_path.read_text(encoding="utf-8-sig")
        except OSError:
            continue
        cleaned = strip_jsonc(raw)
        if cleaned != raw:
            note = f"{rel} 含 JSONC 注释/尾逗号，解析请用 scripts/service_verify.py parse-config"
            if note not in notes:
                notes.append(note)
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError:
            continue
        masked = mask_value(parsed)
        # 从脱敏后的配置中提取监听端口（Urls / Kestrel）与数据库 schema 名称。
        for key_candidate in ("Urls", "urls"):
            val = masked.get(key_candidate)
            if isinstance(val, str):
                for p in _extract_ports_from_urls(val):
                    if p not in ports:
                        ports.append(p)
        kestrel = masked.get("Kestrel") or masked.get("kestrel")
        if isinstance(kestrel, dict):
            for p in _extract_ports_from_urls(json.dumps(kestrel)):
                if p not in ports:
                    ports.append(p)
        pgsql = masked.get("pgsqlConns")
        if isinstance(pgsql, list):
            pg_schemas = []
            for item in pgsql:
                if isinstance(item, dict) and isinstance(item.get("schemas"), list):
                    for s in item["schemas"]:
                        if isinstance(s, str) and s not in pg_schemas:
                            pg_schemas.append(s)
            if pg_schemas:
                notes.append(f"PostgreSQL schemas: {', '.join(pg_schemas)}")

    # 仅在 appsettings.json 未配置监听端口时才回退扫描 launchSettings.json（忽略 IIS Express 端口）。
    candidates = []
    if not ports:
        for ls_path in launch_settings[:2]:
            try:
                ls_data = json.loads(strip_jsonc(ls_path.read_text(encoding="utf-8-sig")))
                config_sources.append(ls_path.relative_to(root).as_posix())
                profiles = ls_data.get("profiles") if isinstance(ls_data, dict) else None
                if not isinstance(profiles, dict):
                    continue
                if commands.get("start", "").startswith("dotnet "):
                    candidates.extend(_launch_endpoints(profiles, notes))
                else:
                    # 无可生成的 .NET 启动命令时，保留原有端口探测行为。
                    for item in profiles.values():
                        if (isinstance(item, dict) and item.get("commandName") != "IISExpress"
                                and isinstance(item.get("applicationUrl"), str)):
                            for port in _extract_ports_from_urls(item["applicationUrl"]):
                                if port not in ports:
                                    ports.append(port)
            except (OSError, json.JSONDecodeError):
                continue
    if candidates:
        urls, ports, narrowed = min(candidates, key=lambda c: (c[0][0].startswith("https:"), c[2]))
        commands["start"] += f' --urls "{";".join(urls)}"'
        if narrowed:
            notes.append("已将 launchSettings.json 中的通配监听地址限制为本机回环地址")
    return ports, config_sources, notes


def op_init_profile(args: argparse.Namespace) -> dict:
    """只读探测项目技术栈、构建/启动命令、脱敏配置与端口，输出 profile.json 建议草案。"""
    root = Path(args.root).resolve()
    if not root.is_dir():
        bad("INVALID_ROOT", f"项目目录不存在：{args.root}")

    files = _walk_project_files(root, max_depth=3)
    requested = getattr(args, "host", None)
    if requested:
        requested = requested.replace("\\", "/").removeprefix("./")

    detected = _detect_profile_stack(root, files, requested)
    if "early" in detected:
        return detected["early"]

    commands = detected["commands"]
    ports, config_sources, notes = _scan_profile_configs(
        root, detected["appsettings"], detected["launch_settings"], commands
    )

    profile_draft = {"schema_version": 1, "stack": detected["stack"]}
    if detected["hosts"] and detected["selected_proj"] is not None:
        profile_draft["startup_project"] = detected["selected_proj"].relative_to(root).as_posix()
    if commands:
        profile_draft["commands"] = commands
    if config_sources:
        profile_draft["config_sources"] = config_sources
    if ports:
        profile_draft["ports"] = ports
    if notes:
        profile_draft["notes"] = notes

    return {
        "root": str(root),
        "profile": profile_draft,
        "hint": "核对无误且经用户确认后，可通过 checkpoint.py profile --root <项目> --write（user_confirmed=true）原子落盘",
    }


def main():
    if sys.version_info < (3, 11):
        bad("PYTHON_VERSION", "Python 3.11 or newer is required")
    parser = argparse.ArgumentParser(description="lxl-skills service verification helper")
    sub = parser.add_subparsers(dest="command", required=True)

    p_cfg = sub.add_parser("parse-config", help="脱敏解析含注释/BOM 的 JSONC 配置文件")
    p_cfg.add_argument("--file", required=True)
    p_cfg.add_argument("--key", action="append", help="点分路径提取局部字段，可重复传多个 --key（如 --key Urls --key Kestrel）")

    p_ports = sub.add_parser("check-ports", help="检查本机 TCP 端口占用与释放状态")
    p_ports.add_argument("port_args", nargs="*", help="端口列表，支持空格或逗号分隔，如 15019 17019 或 15019,17019")
    p_ports.add_argument("--ports", nargs="+", help="端口列表，支持逗号或空格分隔，如 15019,17019 或 15019 17019")

    p_run = sub.add_parser("run", help="一站式启服、探活、验收、清理、停服与端口释放核验")
    p_run.add_argument("--input", required=True, help="JSON 文件路径或 -（stdin）")
    p_run.add_argument("--strict-exit", action="store_true",
                       help="验收未通过（result.passed=false）时以退出码 1 结束（仍输出完整 JSON）")
    p_run.add_argument("--diagnostics", action="store_true",
                       help="附加只读阶段耗时，不改变验收判定")
    p_run.add_argument("--profile", action="store_true",
                       help="自动从有效且未过期的 .lxl-skills/profile.json 填充缺省启服与配置参数")

    p_tpl = sub.add_parser("template", help="输出最小可运行验收 JSON 模板")
    p_tpl.add_argument("--mode", choices=("l1", "l2"), default="l1")
    p_tpl.add_argument("--scenario", choices=("write-read",), help="L2 写后查询及外层核零模板")

    p_init = sub.add_parser("init-profile", help="只读探测项目环境并生成脱敏 profile.json 草案")
    p_init.add_argument("--root", required=True)
    p_init.add_argument("--host", help="多启动项目时指定候选 .csproj 相对路径")

    args = parser.parse_args()
    result = {
        "parse-config": op_parse_config,
        "check-ports": op_check_ports,
        "run": op_run,
        "template": op_template,
        "init-profile": op_init_profile,
    }[args.command](args)
    return result, bool(getattr(args, "strict_exit", False))


if __name__ == "__main__":
    try:
        _res, _strict_exit = main()
        print(json.dumps({"ok": True, "result": _res}, ensure_ascii=True, separators=(",", ":")))
        if _strict_exit and isinstance(_res, dict) and _res.get("passed") is False:
            raise SystemExit(1)
    except (VerifyError, common.StateError) as exc:
        error = {"code": exc.code, "message": redact_text(str(exc))}
        if getattr(exc, "recovery", None):
            error["recovery"] = common.safe_value(exc.recovery, protocol=True)
        print(json.dumps({"ok": False, "error": error}, ensure_ascii=True, separators=(",", ":")))
        raise SystemExit(2)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": {"code": "INTERNAL_ERROR", "message": redact_text(str(exc))}},
                         ensure_ascii=True, separators=(",", ":")))
        raise SystemExit(2)
