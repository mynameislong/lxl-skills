#!/usr/bin/env python3
"""lxl-skills 轻量服务验收脚手架：JSONC 脱敏解析、端口检测、一键启服→探活→验收→清理→停服闭环。"""
from __future__ import annotations

import argparse
import errno
import math
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from .lxl_checkpoint import deadlines, evidence, common
    from .lxl_checkpoint.process_tree import start_service, stop_service, run_managed
    from .lxl_checkpoint.verification import json_equal, json_path as dot_lookup, list_checks
else:
    from lxl_checkpoint import deadlines, evidence, common
    from lxl_checkpoint.process_tree import start_service, stop_service, run_managed
    from lxl_checkpoint.verification import json_equal, json_path as dot_lookup, list_checks

SENSITIVE_KEY_HINTS = (
    "password", "passwd", "pwd", "secret", "token", "apikey", "api_key",
    "authorization", "cookie", "accesskey", "privatekey", "clientsecret",
    "jwtkey", "signingkey", "certpass", "encryptkey", "refreshtoken",
    "refresh_token",
)
SECRET_HEADERS = {"authorization", "proxy-authorization", "cookie", "set-cookie"}
CONN_SECRET_RE = re.compile(
    r"(?i)(\b(?:password|pwd|secret|token|apikey|api_key|requirepass|accountkey|accesskey)\s*=\s*)([^;,\s\"']+)"
)
URI_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:/@\s]+:)([^@\s]+)(@)")
AUTH_SCHEME_RE = re.compile(r"(?i)\b(bearer|basic)\s+([A-Za-z0-9._~+/=-]{6,})")
JSON_SECRET_RE = re.compile(
    r'(?i)("([^"]*(?:password|passwd|pwd|secret|token|apikey|api_key|authorization|cookie|accesskey|privatekey|clientsecret|jwtkey|signingkey|certpass|encryptkey|refreshtoken|refresh_token)[^"]*)"\s*:\s*")((?:\\.|[^"\\])*)(")'
)


class VerifyError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def bad(code: str, message: str):
    raise VerifyError(code, message)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def strip_jsonc(text: str) -> str:
    """按字符扫描移除 JSONC 中的 //、/* */ 注释及尾逗号，避免误伤字符串内的 http:// 等内容。"""
    out = []
    n = len(text)
    i = 0
    in_string = False
    escaped = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in ("\r", "\n"):
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i = i + 2 if i + 1 < n else n
            continue
        out.append(ch)
        i += 1

    cleaned = "".join(out)
    # 再次按字符串边界移除对象/数组末尾多余逗号。
    res = []
    m = len(cleaned)
    j = 0
    in_string = False
    escaped = False
    while j < m:
        ch = cleaned[j]
        if in_string:
            res.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            j += 1
            continue
        if ch == '"':
            in_string = True
            res.append(ch)
            j += 1
            continue
        if ch == ",":
            k = j + 1
            while k < m and cleaned[k] in " \t\r\n":
                k += 1
            if k < m and cleaned[k] in "}]":
                j += 1
                continue
        res.append(ch)
        j += 1
    return "".join(res)


def mask_string(value: str, key: str = "") -> str:
    low = key.lower()
    if any(hint in low for hint in SENSITIVE_KEY_HINTS):
        return "***"
    masked = CONN_SECRET_RE.sub(r"\1***", value)
    masked = URI_CRED_RE.sub(r"\1***\3", masked)
    masked = AUTH_SCHEME_RE.sub(r"\1 ***", masked)
    return masked


def redact_text(text: str, extra_secrets: list[str] | None = None) -> str:
    """对命令输出、日志尾部与响应预览做统一脱敏（仅用于展示，不改变断言原文）。"""
    if not text:
        return text
    masked = text
    for secret in extra_secrets or ():
        if secret and len(secret) >= 2:
            masked = masked.replace(secret, "***")
    masked = JSON_SECRET_RE.sub(r"\1***\4", masked)
    masked = mask_string(masked)
    return masked


def _collect_secret_headers(headers: dict | None) -> list[str]:
    secrets = []
    for k, v in (headers or {}).items():
        if isinstance(k, str) and isinstance(v, str) and k.lower() in SECRET_HEADERS and v.strip():
            secrets.append(v)
            m = AUTH_SCHEME_RE.search(v)
            if m:
                secrets.append(m.group(2))
    return secrets


def mask_value(value, key: str = ""):
    if isinstance(value, dict):
        return {k: mask_value(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_value(v, key) for v in value]
    if isinstance(value, str):
        return mask_string(value, key)
    return value


def op_parse_config(args):
    path = Path(args.file)
    if not path.is_file():
        bad("FILE_NOT_FOUND", f"配置文件不存在：{args.file}")
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        bad("CONFIG_READ_FAILED", str(exc))
    try:
        data = json.loads(strip_jsonc(raw))
    except json.JSONDecodeError as exc:
        bad("INVALID_JSONC", f"解析配置失败：{exc}")
    masked = mask_value(data)
    if args.key:
        found, val = dot_lookup(masked, args.key)
        if not found:
            bad("KEY_NOT_FOUND", f"未找到配置键：{args.key}")
        return {"file": str(path), "key": args.key, "value": val}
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
        items = raw_ports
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
    ports = parse_ports(args.ports)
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
        raw = sys.stdin.buffer.read().decode("utf-8-sig") if path == "-" else Path(path).read_text(encoding="utf-8-sig")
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


def _decode_output(raw: bytes | None) -> str:
    """按 utf-8 -> gbk 顺序容错解码子进程字节输出，避免 Windows 中文输出解码崩溃。"""
    if not raw:
        return ""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _python_env() -> dict[str, str]:
    """确保 shell/子进程优先继承当前运行 service_verify.py 的 Python 解释器目录。"""
    env = os.environ.copy()
    py_dir = str(Path(sys.executable).resolve().parent)
    path_key = next((k for k in env if k.upper() == "PATH"), "PATH")
    cur_path = env.get(path_key, "")
    parts = [p for p in cur_path.split(os.pathsep) if p] if cur_path else []
    if not parts or os.path.normcase(parts[0]) != os.path.normcase(py_dir):
        env[path_key] = py_dir + (os.pathsep + cur_path if cur_path else "")
    return env


def _run_aux_cmd(cmd, cwd: str | None, timeout: float = 60.0,
                 redact_secrets: list[str] | None = None) -> dict:
    env = _python_env()
    if isinstance(cmd, str):
        proc = run_managed(cmd, shell=True, cwd=cwd, env=env, timeout=timeout)
    elif isinstance(cmd, list) and cmd:
        args = [str(x) for x in cmd]
        if args[0].lower() in ("python", "python3", "python.exe", "python3.exe"):
            args[0] = sys.executable
        proc = run_managed(args, cwd=cwd, env=env, timeout=timeout)
    else:
        bad("INVALID_INPUT", "命令必须是非空数组或字符串")
    return {
        "exit_code": proc.returncode,
        "ok": proc.returncode == 0,
        "stdout": redact_text(_decode_output(proc.stdout)[-2000:], redact_secrets),
        "stderr": redact_text(_decode_output(proc.stderr)[-2000:], redact_secrets),
    }


def _tail_file(path: Path, max_lines: int) -> str:
    if not path.is_file() or max_lines <= 0:
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-max_lines:])


def normalize_case(case):
    """在启动前合并新旧断言，禁止拼写错误或后写字段悄悄改变验收标准。"""
    if not isinstance(case, dict):
        bad("INVALID_CASE", "用例必须是对象")
    unsupported = set(case) & {"depends_on", "extract", "extract_secret", "cleanup_contract",
                               "run_if_passed", "run_if_extracted", "resolves_cleanup", "retry_cleanup"}
    if unsupported or case.get("mode") in ("dependent", "shared_fixture"):
        bad("INVALID_CASE", f"顶层 cases 不支持依赖或提取 {sorted(unsupported)}，请使用 http_suite.payload.suite")
    allowed = {"assert_contains", "assert_not_contains", "assert_json", "assert_len", "assert_order", "assert_not_null"}
    unknown = [key for key in case if key.startswith("assert_") and key not in allowed]
    expected = case.get("expected", {})
    if unknown or not isinstance(expected, dict) or expected.keys() - {"status", "text_contains", "empty_body", "json_equals", "lists"}:
        bad("INVALID_CASE", f"未知或非法断言 {unknown}，文本包含请用 assert_contains")
    merged = dict(expected)
    fields = expected.get("json_equals", {})
    old = case.get("assert_json", {})
    if not isinstance(fields, dict) or not isinstance(old, dict):
        bad("INVALID_CASE", "JSON 字段断言必须为对象")
    for key in fields.keys() & old.keys():
        if not json_equal(fields[key], old[key]):
            bad("INVALID_CASE", f"新旧断言冲突：{key}")
    merged["json_equals"] = {**fields, **old}
    for key in ("assert_contains", "assert_not_contains", "assert_not_null"):
        if not isinstance(case.get(key, []), list):
            bad("INVALID_CASE", f"{key} 必须为列表")
    if not isinstance(expected.get("text_contains", []), list) or not isinstance(expected.get("lists", {}), dict):
        bad("INVALID_CASE", "文本或列表断言格式无效")
    for rule in expected.get("lists", {}).values():
        if (not isinstance(rule, dict) or not rule or rule.keys() - {"count", "all", "unique"}
                or ("count" in rule and (type(rule["count"]) is not int or rule["count"] < 0))
                or ("all" in rule and (not isinstance(rule["all"], dict) or not rule["all"]))
                or ("unique" in rule and (not isinstance(rule["unique"], str) or not rule["unique"]))):
            bad("INVALID_CASE", "列表断言格式无效")
    if not isinstance(case.get("assert_len", {}), dict):
        bad("INVALID_CASE", "长度断言必须为对象")
    for rule in case.get("assert_len", {}).values():
        if type(rule) is int and rule >= 0:
            continue
        if (not isinstance(rule, dict) or not rule or rule.keys() - {"min", "max"}
                or any(type(v) is not int or v < 0 for v in rule.values())
                or rule.get("min", 0) > rule.get("max", math.inf)):
            bad("INVALID_CASE", "长度须为非负整数，min 不得大于 max")
    order = case.get("assert_order", [])
    for rule in order if isinstance(order, list) else [order]:
        if (not isinstance(rule, dict) or not isinstance(rule.get("list"), str)
                or not isinstance(rule.get("expected"), list)
                or ("field" in rule and not isinstance(rule["field"], str))):
            bad("INVALID_CASE", "assert_order 需要 list 路径、expected 数组及可选的 field 字段")
    for status in (expected.get("status"), case.get("expect_status")):
        if status is None:
            continue
        values = status if isinstance(status, list) else [status]
        if not values or any(type(x) is not int or not 100 <= x <= 599 for x in values):
            bad("INVALID_CASE", "HTTP 状态断言无效")
        if "status" in merged:
            prior = merged["status"]
            if set(values) != set(prior if isinstance(prior, list) else [prior]):
                bad("INVALID_CASE", "新旧状态码断言冲突")
        merged["status"] = status
    if not merged.get("status"):
        bad("INVALID_CASE", "业务用例须声明 expected.status 或 expect_status")
    if not (merged["json_equals"] or merged.get("lists") or merged.get("text_contains")
            or merged.get("empty_body") is True or any(case.get(k) for k in allowed)):
        bad("INVALID_CASE", "业务用例缺少业务断言；仅探活请使用 ready")
    for values in (merged.get("text_contains", []), case.get("assert_contains", []),
                   case.get("assert_not_contains", []), case.get("assert_not_null", [])):
        if any(not isinstance(x, str) or not x.strip() for x in values):
            bad("INVALID_CASE", "文本及字段断言必须为非空字符串")
    return {key: val for key, val in case.items() if key not in ("assert_json", "expect_status")} | {"expected": merged}


def _run_case(case: dict, base_url: str | None = None,
              redact_secrets: list[str] | None = None) -> dict:
    case = normalize_case(case)
    cid = str(case.get("id") or "case")
    # 兼容两套用例格式：旧式 url/expect_status/assert_* 与统一式 path+base_url/expected.*
    url = case.get("url")
    if (not isinstance(url, str) or not url.strip()) and isinstance(case.get("path"), str):
        effective_base = case.get("base_url") or base_url
        if isinstance(effective_base, str) and effective_base.strip():
            url = effective_base.rstrip("/") + case["path"]
    if not isinstance(url, str) or not url.strip():
        bad("INVALID_CASE", f"用例 {cid} 缺少 url（或 base_url + path）")
    method = str(case.get("method") or "GET").upper()
    headers = case.get("headers") or {}
    case_secrets = list(redact_secrets or ()) + _collect_secret_headers(headers)
    body = case.get("body")
    timeout = float(case.get("timeout", case.get("timeout_seconds", 20.0)))
    started = time.perf_counter()
    status, text, err = _http_request(url, method=method, headers=headers, body=body, timeout=timeout)
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)

    expected = case.get("expected") if isinstance(case.get("expected"), dict) else {}
    errors = []
    if err:
        errors.append(f"请求失败: {redact_text(err, case_secrets)}")
    expect_status = expected.get("status")
    if expect_status is not None:
        allowed = expect_status if isinstance(expect_status, list) else [expect_status]
        if status not in allowed:
            errors.append(f"状态码不符: got={status} expect={allowed}")

    parsed = None
    if text:
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None

    if expected.get("empty_body") is True and text:
        errors.append(f"预期空响应体，实际长度={len(text)}")

    assert_json = expected["json_equals"]
    if assert_json:
        if parsed is None:
            errors.append("响应不是有效 JSON，无法执行 assert_json")
        else:
            for dot_key, expected_val in assert_json.items():
                found, actual_val = dot_lookup(parsed, dot_key)
                if not found:
                    errors.append(f"缺少字段 {dot_key}")
                elif not json_equal(actual_val, expected_val):
                    errors.append(f"字段 {dot_key} 不符: got={actual_val!r} expect={expected_val!r}")

    expected_lists = expected.get("lists") or {}
    if expected_lists:
        if parsed is None:
            errors.append("响应不是有效 JSON，无法执行 expected.lists")
        else:
            for list_key, rule in expected_lists.items():
                for check in list_checks(parsed, list_key, rule):
                    if not check["passed"]:
                        errors.append(f"列表 {check['name']} 不符: got={check['actual']!r} expect={check['expected']!r}")

    assert_len = case.get("assert_len") or {}
    if assert_len:
        if parsed is None:
            errors.append("响应不是有效 JSON，无法执行 assert_len")
        else:
            for dot_key, rule in assert_len.items():
                found, actual_val = dot_lookup(parsed, dot_key)
                if not found or not isinstance(actual_val, (list, dict, str)):
                    errors.append(f"字段 {dot_key} 缺失或不支持长度校验")
                    continue
                actual_len = len(actual_val)
                if isinstance(rule, int):
                    if actual_len != rule:
                        errors.append(f"长度 {dot_key} 不符: got={actual_len} expect={rule}")
                elif isinstance(rule, dict):
                    if "min" in rule and actual_len < int(rule["min"]):
                        errors.append(f"长度 {dot_key} 过小: got={actual_len} min={rule['min']}")
                    if "max" in rule and actual_len > int(rule["max"]):
                        errors.append(f"长度 {dot_key} 过大: got={actual_len} max={rule['max']}")

    assert_order = case.get("assert_order")
    if assert_order:
        rules = assert_order if isinstance(assert_order, list) else [assert_order]
        if parsed is None:
            errors.append("响应不是有效 JSON，无法执行 assert_order")
        else:
            for rule in rules:
                list_key = rule.get("list")
                field_key = rule.get("field")
                expected_seq = rule.get("expected")
                if not isinstance(list_key, str) or not isinstance(expected_seq, list):
                    errors.append("assert_order 需要 list 字符串和 expected 数组")
                    continue
                found, arr = dot_lookup(parsed, list_key)
                if not found or not isinstance(arr, list):
                    errors.append(f"顺序校验目标 {list_key} 缺失或非数组")
                    continue
                actual_seq = []
                for item in arr:
                    if field_key:
                        _, fv = dot_lookup(item, field_key)
                        actual_seq.append(fv)
                    else:
                        actual_seq.append(item)
                if not json_equal(actual_seq, expected_seq):
                    errors.append(f"顺序 {list_key}({field_key or 'item'}) 不符: got={actual_seq!r} expect={expected_seq!r}")

    assert_not_null = case.get("assert_not_null") or []
    if assert_not_null:
        if parsed is None:
            errors.append("响应不是有效 JSON，无法执行 assert_not_null")
        else:
            for dot_key in assert_not_null:
                found, actual_val = dot_lookup(parsed, dot_key)
                if not found or actual_val is None:
                    errors.append(f"字段 {dot_key} 缺失或为 null")

    contains_list = list(expected.get("text_contains") or []) + list(case.get("assert_contains") or [])
    for needle in contains_list:
        if str(needle) not in text:
            errors.append(f"响应未包含: {needle}")
    for needle in case.get("assert_not_contains") or []:
        if str(needle) in text:
            errors.append(f"响应意外包含: {needle}")

    selected = {}
    for dot_key in case.get("select") or []:
        if parsed is not None:
            found, actual_val = dot_lookup(parsed, dot_key)
            selected[dot_key] = mask_value(actual_val, dot_key.split(".")[-1]) if found else "<MISSING>"

    entry = {
        "id": cid,
        "acceptance_id": case.get("acceptance_id", cid),
        "method": method,
        "url": url,
        "status": status,
        "elapsed_ms": elapsed_ms,
        "passed": len(errors) == 0,
        "errors": [redact_text(e, case_secrets) for e in errors],
    }
    if selected:
        entry["selected"] = selected
    if errors or case.get("include_body"):
        entry["body_preview"] = redact_text(text[:600], case_secrets)
    return entry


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


def op_run(args):
    diagnostics = getattr(args, "diagnostics", False)
    run_started = time.perf_counter() if diagnostics else None
    timing = {} if diagnostics else None
    spec = load_json_input(args.input)
    if not isinstance(spec.get("cases", []), list):
        bad("INVALID_CASE", "cases 必须是数组")
    spec["cases"] = [normalize_case(case) for case in spec.get("cases", [])]
    cmd = spec.get("cmd")
    if not isinstance(cmd, list) or not cmd:
        bad("INVALID_INPUT", "run 需要非空数组 cmd")
    cmd = [str(x) for x in cmd]
    cwd = spec.get("cwd")
    if cwd is not None and not Path(cwd).is_dir():
        bad("INVALID_CWD", f"工作目录不存在：{cwd}")
    ports = parse_ports(spec.get("ports") or [])
    if not ports:
        bad("INVALID_INPUT", "run 至少需要声明一个监听端口 ports")
    ready = spec.get("ready") or {}
    tcp_port = int(ready.get("tcp_port", ports[0]))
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
    http_headers = ready.get("http_headers") or {}
    http_body = ready.get("http_body")
    http_expect = ready.get("http_expect_status", [200])
    if not isinstance(http_expect, list):
        http_expect = [int(http_expect)]
    http_timeout = float(ready.get("http_timeout", 15.0))
    http_retries = int(ready.get("http_retries", 5))
    retry_interval = float(ready.get("retry_interval", 1.0))
    stop_timeout = float(spec.get("stop_timeout", 10.0))
    log_tail_lines = int(spec.get("log_tail_lines", 30))

    http_suite_cfg = spec.get("http_suite")
    suite_root = None
    suite_payload = None
    suite_external_cleanup = False
    if http_suite_cfg:
        outer_timeout = suite_timeout(http_suite_cfg)
        suite_root = http_suite_cfg.get("root") or cwd
        suite_payload = dict(http_suite_cfg["payload"])
        raw_suite = suite_payload["suite"]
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
        if __package__:
            from . import http_suite
        else:
            import http_suite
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
        if has_cleanup_cmd and (not raw_has_http_cleanup or writes):
            if suite_has_writes or base_has_writes:
                writes = True
            # 只做临时文件清理时，不能代替上轮的数据核零。
            suite_external_cleanup = writes
        context = evidence.digest([cmd, cwd, ports, ready, writes, spec.get("env"), spec.get("environment_id"),
                                   *[spec.get(k) for k in ("setup_cmd", "verify_cmd", "cleanup_cmd",
                                                          "setup_cwd", "verify_cwd", "cleanup_cwd")]])
        suite_payload["suite"] = dict(raw_suite, _nested_service=True, _service_context=context)
        suite_payload["suite"]["_external_cleanup"] = suite_external_cleanup
        try:
            http_suite.preflight(http_suite.project_root(suite_root), suite_payload,
                                 http_suite_cfg.get("base_suite"), http_suite_cfg.get("export_suite"))
        except (http_suite.SuiteError, common.StateError) as exc:
            error = VerifyError(exc.code, str(exc))
            error.recovery = getattr(exc, "recovery", None)
            raise error from exc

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
        if not bound_root or not bound_task:
            bad("INVALID_INPUT", "登记临时文件需要 root 和 task_id")
        try:
            registered = evidence.temporary_files(Path(bound_root).resolve(), bound_task, spec["temporary_files"])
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
    end = time.monotonic() + budget

    def remaining(limit):
        left = end - time.monotonic()
        if left <= 0:
            raise TimeoutError("整轮服务验收预算耗尽")
        return min(float(limit), left)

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

    env = os.environ.copy()
    for k, v in (spec.get("env") or {}).items():
        env[str(k)] = str(v)

    redact_secrets = [s for s in (spec.get("redact") or []) if isinstance(s, str) and s]
    redact_secrets.extend(_collect_secret_headers(http_headers))
    default_base_url = spec.get("base_url") or f"http://127.0.0.1:{tcp_port}"

    result = {
        "passed": False,
        "process": {
            "cmd": cmd,
            "cwd": cwd,
            "ports": ports,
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
        "data_writes": writes,
        "data_cleanup": "pending" if writes else "none",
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
                "cwd": cwd,
                "env": env,
                "stdin": subprocess.DEVNULL,
                "stdout": out_fh,
                "stderr": err_fh,
            }
            t0 = time.perf_counter()
            result["process"]["started_at"] = utc_now()
            proc = start_service(cmd, **popen_kwargs)
            result["process"]["pid"] = proc.pid
            if diagnostics:
                process_started = time.perf_counter()
                timing["process_start"] = round((process_started - t0) * 1000, 3)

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

            # 4. 执行 setup_cmd、内置 cases 与 verify_cmd。
            if diagnostics:
                verification_started = time.perf_counter()
            if tcp_ok and http_ok:
                if diagnostics:
                    setup_started = time.perf_counter()
                setup_cmd = spec.get("setup_cmd")
                setup_ok = True
                if setup_cmd:
                    setup_res = _run_aux_cmd(setup_cmd, cwd=spec.get("setup_cwd") or cwd,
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
                        case = dict(case, timeout=remaining(case.get("timeout", case.get("timeout_seconds", 20))))
                        cres = _run_case(case, base_url=default_base_url, redact_secrets=redact_secrets)
                        result["cases"].append(cres)
                        if not cres["passed"]:
                            result["failures"].append(f"case[{cres['id']}]: {'; '.join(cres['errors'])}")
                    if diagnostics:
                        timing["cases"] = round((time.perf_counter() - cases_started) * 1000, 3)

                    if diagnostics:
                        suite_started = time.perf_counter()
                    if http_suite_cfg:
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
                            env=_python_env(),
                            timeout=outer_timeout,
                        )
                        decoded_out = _decode_output(sproc.stdout)
                        try:
                            sjson = json.loads(decoded_out)
                        except json.JSONDecodeError:
                            sjson = {
                                "ok": False,
                                "raw_stdout": redact_text(decoded_out[-1000:], redact_secrets),
                                "raw_stderr": redact_text(_decode_output(sproc.stderr)[-1000:], redact_secrets),
                            }
                        result["http_suite"] = sjson
                        if sproc.returncode != 0 or not sjson.get("ok") or (
                            isinstance(sjson.get("result"), dict) and sjson["result"].get("result") != "passed"
                        ):
                            result["failures"].append("http_suite 验收未通过")
                    if diagnostics:
                        timing["http_suite"] = round((time.perf_counter() - suite_started) * 1000, 3)

                    if diagnostics:
                        verify_started = time.perf_counter()
                    verify_cmd = spec.get("verify_cmd")
                    if verify_cmd and (not http_suite_cfg or (
                            result["http_suite"].get("ok")
                            and (result["http_suite"].get("result") or {}).get("result") == "passed")):
                        vres = _run_aux_cmd(verify_cmd, cwd=spec.get("verify_cwd") or cwd,
                                            timeout=remaining(spec.get("verify_timeout", 120.0)),
                                            redact_secrets=redact_secrets)
                        result["verify_cmd"] = vres
                        if not vres["ok"]:
                            result["failures"].append(f"verify_cmd 失败，exit_code={vres['exit_code']}")
                    if diagnostics:
                        timing["verify_command"] = round((time.perf_counter() - verify_started) * 1000, 3)
                if diagnostics:
                    timing["verification"] = round((time.perf_counter() - verification_started) * 1000, 3)
            elif diagnostics:
                timing["verification"] = 0.0
        except subprocess.TimeoutExpired as exc:
            result["failures"].append(f"执行超时（{exc.timeout} 秒），已转入清理")
        except Exception as exc:
            result["failures"].append(f"验收中断：{type(exc).__name__}：{redact_text(str(exc), redact_secrets)}")
        finally:
            # 5. 先清理业务测试数据，再终止进程树，最后核实所有端口释放。
            if diagnostics:
                cleanup_started = time.perf_counter()
            cleanup_cmd = spec.get("cleanup_cmd")
            if cleanup_cmd:
                try:
                    cres = _run_aux_cmd(cleanup_cmd, cwd=spec.get("cleanup_cwd") or cwd,
                                        timeout=float(spec.get("cleanup_timeout", 60.0)),
                                        redact_secrets=redact_secrets)
                    result["cleanup"] = cres
                    if writes and cres["ok"]:
                        last = cres["stdout"].strip().splitlines()
                        try:
                            counts = json.loads(last[-1]) if last else {}
                        except json.JSONDecodeError:
                            counts = None
                        if not isinstance(counts, dict) or not json_equal(counts.get("remaining"), 0):
                            result["failures"].append("未取得实测零残留证据")
                        else:
                            result["data_cleanup"] = "verified_zero"
                            cres["remaining"] = 0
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
                return http_suite.write_export(root, http_suite_cfg["export_suite"], deferred)
        elif deferred:
            nested["export_skipped"] = "外层验收未通过，保留原套件"
        try:
            evidence.finalize_service(root, suite_payload["suite"], result, publish)
        except (common.StateError, http_suite.SuiteError, OSError) as exc:
            result["passed"] = False
            result["failures"].append(f"服务验收记录未确认：{exc}")
    if diagnostics:
        timing["total"] = round((time.perf_counter() - run_started) * 1000, 3)
        result["diagnostics"] = {"timing_ms": timing}
    return result


def op_template(args):
    if args.mode == "l2":
        result = {
            "mode": "l2",
            "template": {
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
                "查询型 POST 探活须显式设置 ready.http_method='POST' 与 ready.mode='read_only'",
                "config_source 须相对 http_suite.root（多项目仓库写 <HostDir>/appsettings.json）",
                "含写用例且无 HTTP 物理删除接口时，配置外层 cleanup_cmd（末行输出 JSON {\"remaining\":0}）即可托管嵌套 http_suite 清理",
                "纯 HTTP 清理除 RESTful GET 回查外，也支持 body 传 {{case.id}} 与 cleanup_contract.verify_method='POST' + verify_body",
            ],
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
            result["notes"].insert(0, "按已确认场景替换占位符和断言。同一编号的查询也要明确 depends_on。")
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
                    "mode": "read_only",
                    "method": "POST",
                    "path": "/api/items",
                    "body": {"pageIndex": 1, "pageSize": 10, "sortOrder": 1},
                    "expected": {
                        "status": 200,
                        "json_equals": {"page.pageIndex": 1},
                    },
                    "assert_len": {"data": {"min": 1}},
                    "assert_order": {"list": "data", "field": "code", "expected": ["A", "B"]},
                }
            ],
        },
    }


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


def op_init_profile(args):
    """只读探测项目技术栈、构建/启动命令、脱敏配置与端口，输出 profile.json 建议草案。"""
    root = Path(args.root).resolve()
    if not root.is_dir():
        bad("INVALID_ROOT", f"项目目录不存在：{args.root}")

    files = _walk_project_files(root, max_depth=3)
    slns = sorted(p for p in files if p.suffix.lower() == ".sln")
    csprojs = sorted(p for p in files if p.suffix.lower() == ".csproj")
    pkg_jsons = sorted(p for p in files if p.name == "package.json")
    appsettings = sorted(p for p in files if p.name.lower() == "appsettings.json")
    launch_settings = sorted(p for p in files if p.name.lower() == "launchsettings.json")

    requested = getattr(args, "host", None)
    if requested:
        requested = requested.replace("\\", "/").removeprefix("./")
    if requested and not csprojs:
        bad("INVALID_INPUT", "未找到指定启动项目")
    hosts = {}
    commands = {}
    notes = []
    ports = []
    config_sources = []
    stack = "unknown"

    if slns or csprojs:
        stack = "dotnet"
        build_target = slns[0].relative_to(root).as_posix() if slns else csprojs[0].relative_to(root).as_posix()
        commands["build"] = f"dotnet build {build_target} --nologo -v q -clp:Summary;ErrorsOnly"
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
            return {"root": str(root), "host_candidates": list(hosts),
                    "profile": {"schema_version": 1, "stack": stack},
                    "hint": "存在多个启动项目，用 --host <项目相对路径.csproj> 指定后再生成画像"}
        if hosts:
            proj_path, xml = hosts[requested] if requested else next(iter(hosts.values()))
            appsettings = [p for p in appsettings if p.parent == proj_path.parent]
            launch_settings = [p for p in launch_settings if p.parent in
                               (proj_path.parent, proj_path.parent / "Properties")]
            if not slns:
                build_target = proj_path.relative_to(root).as_posix()
                commands["build"] = f"dotnet build {build_target} --nologo -v q -clp:Summary;ErrorsOnly"
            tfm_m = re.search(r"<TargetFramework>([^<]+)</TargetFramework>", xml)
            asm_m = re.search(r"<AssemblyName>([^<]+)</AssemblyName>", xml)
            tfm = tfm_m.group(1).strip() if tfm_m else "net8.0"
            asm = asm_m.group(1).strip() if asm_m else proj_path.stem
            host_rel = proj_path.parent.relative_to(root).as_posix()
            dll_rel = f"{host_rel}/bin/Debug/{tfm}/{asm}.dll" if host_rel != "." else f"bin/Debug/{tfm}/{asm}.dll"
            commands["start"] = f"dotnet {dll_rel}"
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
            schemas = []
            for item in pgsql:
                if isinstance(item, dict) and isinstance(item.get("schemas"), list):
                    for s in item["schemas"]:
                        if isinstance(s, str) and s not in schemas:
                            schemas.append(s)
            if schemas:
                notes.append(f"PostgreSQL schemas: {', '.join(schemas)}")

    # 仅在 appsettings.json 未配置监听端口时才回退扫描 launchSettings.json（忽略 IIS Express 端口）。
    if not ports:
        for ls_path in launch_settings[:2]:
            try:
                ls_data = json.loads(strip_jsonc(ls_path.read_text(encoding="utf-8-sig")))
                config_sources.append(ls_path.relative_to(root).as_posix())
                for prof_val in (ls_data.get("profiles") or {}).values():
                    if isinstance(prof_val, dict) and prof_val.get("commandName") == "IISExpress":
                        continue
                    if isinstance(prof_val, dict) and isinstance(prof_val.get("applicationUrl"), str):
                        for p in _extract_ports_from_urls(prof_val["applicationUrl"]):
                            if p not in ports:
                                ports.append(p)
            except (OSError, json.JSONDecodeError):
                continue

    profile_draft = {"schema_version": 1, "stack": stack}
    if hosts:
        profile_draft["startup_project"] = proj_path.relative_to(root).as_posix()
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
    p_cfg.add_argument("--key", help="点分路径提取局部字段，如 pgsqlConns.0.schemas")

    p_ports = sub.add_parser("check-ports", help="检查本机 TCP 端口占用与释放状态")
    p_ports.add_argument("--ports", required=True, help="逗号分隔端口，如 15019,17019")

    p_run = sub.add_parser("run", help="一站式启服、探活、验收、清理、停服与端口释放核验")
    p_run.add_argument("--input", required=True, help="JSON 文件路径或 -（stdin）")
    p_run.add_argument("--strict-exit", action="store_true",
                       help="验收未通过（result.passed=false）时以退出码 1 结束（仍输出完整 JSON）")
    p_run.add_argument("--diagnostics", action="store_true",
                       help="附加只读阶段耗时，不改变验收判定")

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
    except VerifyError as exc:
        error = {"code": exc.code, "message": str(exc)}
        if getattr(exc, "recovery", None):
            error["recovery"] = exc.recovery
        print(json.dumps({"ok": False, "error": error}, ensure_ascii=True, separators=(",", ":")))
        raise SystemExit(2)
    except Exception as exc:
        if os.environ.get("LXL_DEBUG") == "1":
            raise
        print(json.dumps({"ok": False, "error": {"code": "INTERNAL_ERROR", "message": str(exc)}},
                         ensure_ascii=True, separators=(",", ":")))
        raise SystemExit(2)
