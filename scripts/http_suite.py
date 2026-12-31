#!/usr/bin/env python3
"""Run an authorized curl test suite and write a Markdown evidence report."""
from __future__ import annotations

import argparse
import uuid
import hashlib
import heapq
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from queue import SimpleQueue
from pathlib import Path
from urllib.parse import urlsplit, parse_qsl, unquote

if __package__:
    from .lxl_checkpoint import common, configuration, evidence, schemas
    from .lxl_checkpoint.verification import evaluate_expected, json_equal, json_path, pending_cleanup, render_case_details, validate_expected
else:
    from lxl_checkpoint import common, configuration, evidence, schemas
    from lxl_checkpoint.verification import evaluate_expected, json_equal, json_path, pending_cleanup, render_case_details, validate_expected

MODES = {"read_only", "write_isolated", "shared_fixture", "dependent"}
ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
TEMPLATE = re.compile(r"\{\{([A-Za-z0-9_-]{1,80})\.([A-Za-z0-9_-]{1,80})\}\}")
ENV_TEMPLATE = re.compile(r"\$\{ENV:([A-Za-z_][A-Za-z0-9_]*)\}")
SECRET_HEADERS = common.SECRET_HEADERS
SECRET_VAR_HINTS = ("token", "secret", "password", "passwd", "cookie", "apikey", "api_key", "authorization")
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
AUTH_ALLOWED_HOSTS_ENV = "LXL_AUTH_ALLOWED_HOSTS"
CONFIG_NAME_RE = re.compile(
    r"^(?:"
    r"appsettings(?:\.[^/]+)?\.json"
    r"|application(?:-[^/]+)?\.(?:yml|yaml|properties)"
    r"|config(?:\.[^/]+)?\.(?:json|yml|yaml|toml)"
    r"|\.env(?:\.[^/]+)?"
    r"|settings\.py"
    r"|pyproject\.toml"
    r"|package\.json"
    r")$",
    re.IGNORECASE,
)


def is_allowed_config_source(rel_path):
    name = rel_path.rsplit("/", 1)[-1]
    return bool(CONFIG_NAME_RE.fullmatch(name))


class SuiteError(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def bad(code, message):
    raise SuiteError(code, message)


def load_input(path):
    try:
        text = common.decode_stdin_bytes(sys.stdin.buffer.read()) if path == "-" else Path(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        bad("INPUT_READ_FAILED", str(exc))
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        bad("INVALID_JSON", str(exc))
    if not isinstance(value, dict):
        bad("INVALID_INPUT", "Suite input must be an object")
    return value


def project_root(value):
    try:
        root = Path(value).resolve(strict=True)
    except OSError as exc:
        bad("INVALID_ROOT", str(exc))
    if not root.is_dir():
        bad("INVALID_ROOT", "Project root is not a directory")
    return root


def safe_relative(value, field):
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value:
        bad("INVALID_PATH", f"{field} must be a POSIX project-relative path")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts) or "\x00" in value:
        bad("INVALID_PATH", f"Unsafe {field}: {value!r}")
    return value


def project_path(root, value, field, allow_missing=False):
    relative = safe_relative(value, field)
    current = root
    missing = False
    for part in relative.split("/"):
        current /= part
        if missing:
            continue
        try:
            info = current.lstat()
            if common.is_link(info):
                bad("UNSAFE_PATH", f"{field} crosses a link: {value}")
        except FileNotFoundError:
            if not allow_missing:
                bad("PATH_NOT_FOUND", f"{field} does not exist: {value}")
            missing = True
        except OSError as exc:
            bad("PATH_ERROR", str(exc))
    return current


def redact(text, secrets):
    return common.redact_text(common.redact_secrets(text, secrets))


def _validate_http_url(url, code, message):
    if not isinstance(url, str) or not url.strip() or "\r" in url or "\n" in url:
        bad(code, message)
    try:
        parsed = urlsplit(url)
    except ValueError:
        bad(code, message)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        bad(code, message)


def _collect_header_secrets(headers):
    found = []
    for name, value in headers:
        if name.lower() in SECRET_HEADERS and value.strip():
            found.append(value)
            if match := common.AUTH_SCHEME_RE.search(value):
                found.append(match[2])
    return found


def render_env_value(value, collected_secrets):
    """在内存中解析 ${ENV:VAR} 占位符；所有解析值立即记入敏感集合，禁止落盘或回显。"""
    if isinstance(value, str):
        missing = []

        def replace(match):
            name = match.group(1)
            val = os.environ.get(name)
            if not val:
                missing.append(name)
                return match.group(0)
            collected_secrets.append(val)
            return val

        rendered = ENV_TEMPLATE.sub(replace, value)
        if missing:
            bad("AUTH_ENV_MISSING", f"认证配置引用的环境变量缺失或为空：{missing[0]}")
        return rendered
    if isinstance(value, dict):
        return {k: render_env_value(v, collected_secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [render_env_value(item, collected_secrets) for item in value]
    return value


def validate_auth_config(auth: schemas.AuthConfig, default_timeout: int = 15) -> set[str]:
    if not isinstance(auth, dict):
        bad("INVALID_SUITE", "suite.auth 必须是对象")
    _validate_http_url(auth.get("url"), "INVALID_SUITE", "suite.auth.url 必须是有效的 HTTP(S) 地址")
    if str(auth.get("method", "POST")).upper() not in ("GET", "POST"):
        bad("INVALID_SUITE", "suite.auth.method 仅支持 GET 或 POST")
    header_rows(auth.get("headers"))
    request_body({"id": "auth", "headers": auth.get("headers"), "body": auth.get("body")})
    extract = auth.get("extract")
    if not isinstance(extract, dict) or not extract or any(
            not isinstance(k, str) or not ID.fullmatch(k) or not isinstance(v, str) or not v.strip()
            for k, v in extract.items()):
        bad("INVALID_SUITE", "suite.auth.extract 须为非空的变量名到 JSON 路径映射")
    timeout = auth.get("timeout_seconds", default_timeout)
    if type(timeout) is not int or not 1 <= timeout <= 300:
        bad("INVALID_SUITE", "suite.auth.timeout_seconds 须为 1 到 300 的整数")
    if "noproxy" in auth and not isinstance(auth["noproxy"], bool):
        bad("INVALID_SUITE", "suite.auth.noproxy 必须为布尔值")
    return set(extract.keys())


def _effective_origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    port = parts.port if parts.port is not None else (443 if scheme == "https" else 80)
    return scheme, host, port


def _parse_allowed_auth_hosts() -> set[str]:
    raw = os.environ.get(AUTH_ALLOWED_HOSTS_ENV, "")
    allowed: set[str] = set()
    for item in raw.split(","):
        entry = item.strip().lower()
        if not entry:
            continue
        if "*" in entry:
            bad(
                "AUTH_HOST_FORBIDDEN",
                f"环境变量 {AUTH_ALLOWED_HOSTS_ENV} 禁止通配符（{entry}），须配置精确 host 或 host:port",
            )
        allowed.add(entry)
    return allowed


def validate_auth_host(auth_url: str, base_url: str) -> None:
    """校验 suite.auth.url 主机边界：默认仅允许回环或与 base_url 严格同源，外部主机须命中环境变量白名单。"""
    scheme, host, port = _effective_origin(auth_url)
    if host in LOOPBACK_HOSTS:
        return
    if (scheme, host, port) == _effective_origin(base_url):
        return
    allowed = _parse_allowed_auth_hosts()
    host_port = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    if host in allowed or host_port in allowed:
        return
    bad(
        "AUTH_HOST_FORBIDDEN",
        f"suite.auth.url 主机 {host_port} 未获授权；非回环且非同源认证端点须在环境变量 {AUTH_ALLOWED_HOSTS_ENV} 中配置精确 host 或 host:port",
    )


def template_refs(value):
    """递归收集 path/headers/body 中的 {{caseId.varName}} 引用。"""
    refs = []
    if isinstance(value, str):
        refs.extend(TEMPLATE.findall(value))
    elif isinstance(value, dict):
        for item in value.values():
            refs.extend(template_refs(item))
    elif isinstance(value, list):
        for item in value:
            refs.extend(template_refs(item))
    return refs


def render_value(value, store, extra_secrets=None, is_secret_context=False):
    """用已提取的变量替换占位符；缺少变量时返回 (False, missing_key)。"""
    if isinstance(value, str):
        missing = []

        def replace(match):
            cid, var = match.group(1), match.group(2)
            bucket = store.get(cid)
            if not bucket or var not in bucket:
                missing.append(f"{cid}.{var}")
                return match.group(0)
            resolved = bucket[var]
            if is_secret_context and extra_secrets is not None and resolved:
                extra_secrets.append(resolved)
            return resolved

        rendered = TEMPLATE.sub(replace, value)
        if missing:
            return False, missing[0]
        return True, rendered
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            ok, rendered = render_value(v, store, extra_secrets, is_secret_context)
            if not ok:
                return False, rendered
            out[k] = rendered
        return True, out
    if isinstance(value, list):
        out = []
        for item in value:
            ok, rendered = render_value(item, store, extra_secrets, is_secret_context)
            if not ok:
                return False, rendered
            out.append(rendered)
        return True, out
    return True, value


def resolve_case_templates(case, store):
    """解析单个用例的 path、headers 和 body 模板，返回 (resolved_case, secret_values) 或 (None, reason)。"""
    extra_secrets = []
    ok, path = render_value(case["path"], store, extra_secrets)
    if not ok:
        return None, f"前置变量未提取：{path}"
    headers = case.get("headers")
    if headers is not None:
        resolved_headers = {}
        for name, val in headers.items():
            ok, rendered = render_value(val, store, extra_secrets,
                                        is_secret_context=name.lower() in SECRET_HEADERS)
            if not ok:
                return None, f"前置变量未提取：{rendered}"
            resolved_headers[name] = rendered
    else:
        resolved_headers = None
    body = case.get("body")
    if body is not None:
        ok, resolved_body = render_value(body, store, extra_secrets)
        if not ok:
            return None, f"前置变量未提取：{resolved_body}"
    else:
        resolved_body = None
    resolved = dict(case, path=path)
    if resolved_headers is not None:
        resolved["headers"] = resolved_headers
    if resolved_body is not None:
        resolved["body"] = resolved_body
    return resolved, extra_secrets


def validate_case(case, known_ids, *, is_cleanup=False, business_ids=None):
    if not isinstance(case, dict):
        bad("INVALID_CASE", "Each case must be an object")
    for key in ("id", "acceptance_id", "name", "method", "path", "expected"):
        if key not in case:
            bad("INVALID_CASE", f"Case is missing {key}")
    if not isinstance(case["id"], str) or not ID.fullmatch(case["id"]):
        bad("INVALID_CASE", f"Invalid case id: {case['id']!r}")
    if not isinstance(case["acceptance_id"], str) or not case["acceptance_id"].strip():
        bad("INVALID_CASE", f"Case {case['id']} requires acceptance_id")
    if not isinstance(case["name"], str) or not case["name"].strip():
        bad("INVALID_CASE", f"Case {case['id']} requires name")
    if not isinstance(case["method"], str) or not case["method"]:
        bad("INVALID_CASE", f"Case {case['id']} requires method")
    if not isinstance(case["path"], str) or not case["path"].startswith("/"):
        bad("INVALID_CASE", f"Case {case['id']} path must start with /")
    if "select" in case and (not isinstance(case["select"], list) or any(
            not isinstance(path, str) or not path.strip() for path in case["select"])):
        bad("INVALID_CASE", "select must be a list of JSON paths")
    # 缺失模式的写请求不能混入并发只读队列，整批校验通过后才允许发请求。
    mode = case.get("mode")
    if not isinstance(mode, str) or mode not in MODES:
        bad("INVALID_CASE", f"{case['id']} 必须明确指定有效的 mode")
    depends = case.get("depends_on", [])
    if not isinstance(depends, list) or any(
            not isinstance(item, str) or item not in known_ids for item in depends):
        bad("INVALID_CASE", f"Case {case['id']} has unknown dependency")
    if case["id"] in depends:
        bad("INVALID_CASE", f"Case {case['id']} cannot depend on itself")
    if "run_if_passed" in case:
        if not is_cleanup:
            bad("INVALID_CASE", f"Case {case['id']} 的 run_if_passed 仅用于 cleanup 用例")
        triggers = case["run_if_passed"]
        valid_triggers = business_ids or set()
        if not isinstance(triggers, list) or any(not isinstance(item, str) or item not in valid_triggers for item in triggers):
            bad("INVALID_CASE", f"Cleanup case {case['id']} 的 run_if_passed 包含未知业务用例")
    if "run_if_extracted" in case:
        if not is_cleanup:
            bad("INVALID_CASE", f"Case {case['id']} 的 run_if_extracted 仅用于 cleanup 用例")
        ext_triggers = case["run_if_extracted"]
        if not isinstance(ext_triggers, list) or any(
                not isinstance(item, str) or item.count(".") != 1 or not all(ID.fullmatch(p) for p in item.split("."))
                for item in ext_triggers):
            bad("INVALID_CASE", f"Cleanup case {case['id']} 的 run_if_extracted 须为 caseId.varName 字符串列表")
    extract = case.get("extract")
    if extract is not None:
        if not isinstance(extract, dict) or not extract or any(
                not isinstance(k, str) or not ID.fullmatch(k) or not isinstance(v, str) or not v.strip()
                for k, v in extract.items()):
            bad("INVALID_CASE", f"Case {case['id']} 的 extract 须为有效变量名到 JSON 路径的映射")
    extract_secret = case.get("extract_secret")
    if extract_secret is not None:
        declared = set((extract or {}).keys())
        if not isinstance(extract_secret, list) or any(
                not isinstance(item, str) or item not in declared for item in extract_secret):
            bad("INVALID_CASE", f"Case {case['id']} 的 extract_secret 必须引用已声明的 extract 变量")
    legacy = sorted(key for key in case if key == "expect_status" or key.startswith("assert_"))
    if legacy:
        bad("INVALID_CASE", f"3.0.0 已统一使用 expected.* 断言，请移除旧字段 {legacy}")
    if "fixture_fix_reason" in case:
        reason = case["fixture_fix_reason"]
        if not isinstance(reason, str) or not reason.strip():
            bad("INVALID_CASE", f"Case {case['id']} 的 fixture_fix_reason 必须是非空字符串")
    expected = case["expected"]
    validate_expected(expected, case_id=case["id"], allow_exit_code=True, on_error=lambda msg: bad("INVALID_CASE", msg))
    return case


def serial_order(cases):
    """独立只读先并发；其余按原输入优先级弹出就绪节点，保持原有写入顺序。"""
    positions = {case["id"]: i for i, case in enumerate(cases)}
    remaining = [len(case.get("depends_on", [])) for case in cases]
    outgoing = [[] for _ in cases]
    reads, ready = [], []
    for i, case in enumerate(cases):
        for dep in case.get("depends_on", []):
            outgoing[positions[dep]].append(i)
        if not remaining[i]:
            (reads if case["mode"] == "read_only" else ready).append(i)
    order = []
    while reads or ready:
        i = reads.pop() if reads else heapq.heappop(ready)
        order.append(cases[i]["id"])
        for j in outgoing[i]:
            remaining[j] -= 1
            if not remaining[j]:
                heapq.heappush(ready, j)
    if len(order) != len(cases):
        bad("INVALID_SUITE", "用例存在循环依赖")
    return order


def validate_suite(root, payload):
    """对外只返回通过校验的套件，不把执行计划混入用户配置。"""
    suite, _ = _prepare_suite(root, payload)
    return suite


def _prepare_suite(root, payload, *, allow_large=False):
    if not isinstance(payload, dict):
        bad("INVALID_INPUT", "验收输入必须是对象")
    suite = payload.get("suite")
    if not isinstance(suite, dict):
        bad("INVALID_SUITE", "suite object is required")
    base_url = suite.get("base_url", "")
    if not isinstance(base_url, str):
        bad("INVALID_SUITE", "base_url 必须是 HTTP(S) 地址字符串")
    try:
        parse = urlsplit(base_url)
    except ValueError:
        bad("INVALID_SUITE", "base_url 不是有效地址")
    if parse.scheme not in ("http", "https") or not parse.netloc:
        bad("INVALID_SUITE", "suite.base_url must be an HTTP(S) URL")
    config = safe_relative(suite.get("config_source"), "config_source")
    if not is_allowed_config_source(config):
        bad("INVALID_CONFIG",
            "config_source 须为常见配置文件（如 appsettings*.json、application*.yml/yaml/properties、config*.json/yaml/toml、.env*、settings.py、pyproject.toml、package.json）")
    if not project_path(root, config, "config_source").is_file():
        bad("INVALID_CONFIG", "config_source must be an existing config file")
    report = safe_relative(suite.get("report"), "report")
    if not report.startswith(".lxl-skills/deliveries/"):
        bad("INVALID_REPORT", "report must be under .lxl-skills/deliveries/")
    if not report.endswith(".md"):
        bad("INVALID_REPORT", "报告必须使用 .md 扩展名")
    return suite, validate_plan(suite, allow_large=allow_large)


def is_write_case(case):
    method = case["method"].upper()
    return case["mode"] == "write_isolated" or (
        method not in ("GET", "HEAD", "OPTIONS")
        and not (method == "POST" and case["mode"] == "read_only")
    )


def _check_auth_ref(label: str, ref_var: str, auth_vars: set[str]) -> None:
    if not auth_vars:
        bad("INVALID_CASE", f"{label} 引用了 {{{{auth.{ref_var}}}}}，但未配置 suite.auth")
    if ref_var not in auth_vars:
        bad("INVALID_CASE", f"{label} 引用了 suite.auth.extract 中未声明的变量 {{{{auth.{ref_var}}}}}")


def _validate_case_template_refs(cases, dep_map, extract_map, auth_vars: set[str]) -> None:
    def ancestors(cid):
        seen, stack = set(), list(dep_map.get(cid, ()))
        while stack:
            item = stack.pop()
            if item not in seen:
                seen.add(item)
                stack.extend(dep_map.get(item, ()))
        return seen

    for case in cases:
        refs = TEMPLATE.findall(case["path"])
        if "headers" in case:
            refs.extend(template_refs(case["headers"]))
        if "body" in case:
            refs.extend(template_refs(case["body"]))
        if not refs:
            continue
        # 直接上游通常仅一项，跨级引用才追溯祖先，宽依赖只建一次索引。
        direct = dep_map[case["id"]]
        allowed_sources = set(direct) if len(direct) > 8 else direct
        indirect = False
        for ref_id, ref_var in refs:
            if ref_id == "auth":
                _check_auth_ref(f"Case {case['id']}", ref_var, auth_vars)
                continue
            if not indirect and ref_id not in allowed_sources:
                allowed_sources = ancestors(case["id"])
                indirect = True
            if ref_id not in allowed_sources:
                bad("INVALID_CASE", f"Case {case['id']} 引用了非前置依赖变量 {{{{{ref_id}.{ref_var}}}}}")
            if ref_var not in extract_map.get(ref_id, ()):
                bad("INVALID_CASE", f"Case {case['id']} 引用了未声明的提取变量 {{{{{ref_id}.{ref_var}}}}}")


def _validate_cleanup_contract(contract) -> None:
    if not isinstance(contract, dict):
        bad("INVALID_CASE", "清理契约须为对象")
    vmethod = str(contract.get("verify_method", "GET")).upper()
    if vmethod not in ("GET", "POST"):
        bad("INVALID_CASE", "清理契约 verify_method 仅支持 GET 或 POST")
    c_keys = set(contract)
    if vmethod == "GET":
        valid_keys = c_keys in (
            {"verify_path", "count_path"},
            {"verify_path", "list_path"},
            {"verify_path", "verify_method", "count_path"},
            {"verify_path", "verify_method", "list_path"},
        )
        if (not valid_keys
                or not all(isinstance(x, str) and x.strip() for x in contract.values())
                or not contract["verify_path"].startswith("/") or contract["verify_path"].startswith("//")
                or "{id}" not in owner_values(contract["verify_path"])):
            bad("INVALID_CASE", "清理契约须预先指定含 {id} 的 verify_path 和数量或列表字段")
        return
    valid_keys = c_keys in (
        {"verify_path", "verify_method", "verify_body", "count_path"},
        {"verify_path", "verify_method", "verify_body", "list_path"},
    )
    field_key = "count_path" if "count_path" in contract else "list_path"
    if (not valid_keys
            or not isinstance(contract.get("verify_path"), str) or not contract["verify_path"].strip()
            or not contract["verify_path"].startswith("/") or contract["verify_path"].startswith("//")
            or not isinstance(contract.get(field_key), str) or not contract[field_key].strip()
            or ("{id}" not in owner_values(contract["verify_path"])
                and "{id}" not in body_owner_values(contract.get("verify_body")))):
        bad("INVALID_CASE", "POST 清理契约须指定 verify_path、verify_body（路径或正文含精确 {id}）及数量或列表字段")


def _validate_cleanup_plan(suite, known: set[str], writes: set[str], extract_map: dict, auth_vars: set[str]) -> set[str]:
    covered: set[str] = set()
    cleanup = suite.get("cleanup", [])
    if not isinstance(cleanup, list):
        bad("INVALID_SUITE", "suite.cleanup 必须是列表")
    if not cleanup:
        return covered
    cleanup_ids = []
    for item in cleanup:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not ID.fullmatch(item["id"]):
            bad("INVALID_CASE", "清理用例必须是对象，且 id 为有效字符串")
        if item["id"] in known:
            bad("INVALID_SUITE", f"清理用例 id 与业务用例冲突：{item['id']}")
        cleanup_ids.append(item["id"])
    if len(cleanup_ids) != len(set(cleanup_ids)):
        bad("INVALID_SUITE", "cleanup 用例 id 必须唯一")
    seen_cleanup: set[str] = set()
    for item in cleanup:
        validate_case(item, seen_cleanup, is_cleanup=True, business_ids=known)
        if "cleanup_contract" in item:
            _validate_cleanup_contract(item["cleanup_contract"])
        header_rows(item.get("headers"))
        request_body(item)
        timeout = item.get("timeout_seconds", suite.get("timeout_seconds", 15))
        if type(timeout) is not int or not 1 <= timeout <= 300:
            bad("INVALID_CASE", "超时必须为 1～300 秒")
        extract_map[item["id"]] = set((item.get("extract") or {}).keys())
        triggers = set(item.get("run_if_passed", []))
        ext_trigger_refs = []
        for expr in item.get("run_if_extracted", []):
            ref_id, ref_var = expr.split(".", 1)
            if ref_id not in known and ref_id not in seen_cleanup:
                bad("INVALID_CASE", f"Cleanup {item['id']} 的 run_if_extracted 引用了未知前置用例 {ref_id}")
            if ref_var not in extract_map.get(ref_id, ()):
                bad("INVALID_CASE", f"Cleanup {item['id']} 的 run_if_extracted 引用了未声明的提取变量 {expr}")
            ext_trigger_refs.append(ref_id)
        allowed_refs = triggers | seen_cleanup | set(ext_trigger_refs)
        for ref_id, ref_var in template_refs([item["path"], item.get("headers"), item.get("body")]):
            if ref_id == "auth":
                _check_auth_ref(f"Cleanup {item['id']}", ref_var, auth_vars)
                continue
            if ref_id not in allowed_refs:
                bad("INVALID_CASE", f"Cleanup {item['id']} 引用了未声明归属前置的变量 {{{{{ref_id}.{ref_var}}}}}")
            if ref_var not in extract_map.get(ref_id, ()):
                bad("INVALID_CASE", f"Cleanup {item['id']} 引用了未声明的提取变量 {{{{{ref_id}.{ref_var}}}}}")
        linked = (triggers | set(ext_trigger_refs)) & writes
        if linked:
            if "retry_cleanup" in item:
                bad("INVALID_CASE", "历史重试不能兼作本轮清理")
            rule = item.get("cleanup_contract")
            if not rule or "resolves_cleanup" in item or item["method"].upper() not in ("DELETE", "POST", "PATCH", "PUT"):
                bad("CLEANUP_REQUIRED", "写入须关联清理请求和零残留回查契约")
            field = rule.get("count_path", rule.get("list_path"))
            if field.split(".")[-1].lower() in ("code", "errcode", "status"):
                bad("INVALID_CASE", "回查字段必须代表剩余数量或列表")
            path_refs = template_refs(item["path"])
            body_refs = template_refs(item.get("body"))
            path_ok = (len(path_refs) == 1 and linked == {path_refs[0][0]}
                       and "{{" + ".".join(path_refs[0]) + "}}" in owner_values(item["path"]))
            body_ok = (len(body_refs) == 1 and linked == {body_refs[0][0]}
                       and "{{" + ".".join(body_refs[0]) + "}}" in body_owner_values(item.get("body")))
            if not (path_ok or body_ok):
                bad("CLEANUP_REQUIRED", "按原写入提取的唯一标识关联清理路径或请求体精确字段（无 HTTP 删除接口时可在 service_verify.py 外层配置 cleanup_cmd）")
            covered.update(linked)
        elif "cleanup_contract" in item:
            bad("CLEANUP_REQUIRED", "清理契约须绑定本轮写入")
        elif item["method"].upper() == "POST" and "resolves_cleanup" in item:
            # 原任务的摘要、归属、查询契约和零值断言由 validate_rechecks 继续核对。
            if item["mode"] != "read_only" or not isinstance(item.get("residual_check"), dict):
                bad("INVALID_CASE", "POST 核销须声明只读查询与残留条件")
        elif item["method"].upper() not in ("GET", "HEAD", "OPTIONS"):
            if item["method"].upper() != "DELETE" or not item.get("retry_cleanup"):
                bad("CLEANUP_REQUIRED", "独立删除须关联历史残留编号 retry_cleanup")
        seen_cleanup.add(item["id"])
    return covered


def validate_plan(suite: schemas.SuiteSpec, *, allow_large: bool = False) -> list[schemas.HttpCaseSpec]:
    """执行与草案合并共用无副作用的计划校验。"""
    cases = suite.get("cases")
    if not isinstance(cases, list) or not cases:
        bad("INVALID_SUITE", "suite.cases must be a non-empty list")
    allow_large_opt = suite.get("allow_large_suite", False)
    if not isinstance(allow_large_opt, bool):
        bad("INVALID_SUITE", "allow_large_suite 必须为布尔值")
    if len(cases) > 30 and not allow_large and not allow_large_opt:
        bad("INVALID_SUITE",
            f"单次业务用例数（{len(cases)}）超过默认上限 30：请合并同类 400 参数反例与冗余回查，控制在 15～25 个高覆盖核心用例内；确需大型回归或压测时请使用 --base-suite 或显式设置 allow_large_suite=true")
    # 先检查标识类型，避免集合运算把可修正的输入错误变成未处理异常。
    ids = []
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get("id"), str) or not ID.fullmatch(case["id"]):
            bad("INVALID_CASE", "用例必须是对象，且 id 为有效字符串")
        ids.append(case["id"])
    if len(ids) != len(set(ids)):
        bad("INVALID_SUITE", "case ids must be unique")
    auth_vars: set[str] = set()
    if suite.get("auth") is not None:
        auth_vars = validate_auth_config(suite["auth"], suite.get("timeout_seconds", 15))
        if "auth" in ids:
            bad("INVALID_SUITE", "配置 suite.auth 时业务用例 id 不能命名为 auth")
    if "fixture_fix_reason" in suite:
        reason = suite["fixture_fix_reason"]
        if not isinstance(reason, str) or not reason.strip():
            bad("INVALID_SUITE", "suite.fixture_fix_reason 必须是非空字符串")
    known = set(ids)
    writes: set[str] = set()
    extract_map, dep_map = {}, {}
    for case in cases:
        validate_case(case, known)
        extract_map[case["id"]] = case.get("extract") or ()
        dep_map[case["id"]] = case.get("depends_on", ())
        validate_request(case, suite.get("timeout_seconds", 15))
        if is_write_case(case):
            writes.add(case["id"])
    # 整批先排除循环依赖，避免已执行写入后才发现计划不可执行。
    if suite.get("transport", "curl") != "curl":
        bad("INVALID_SUITE", "transport 仅支持 curl")
    order = serial_order(cases)
    _validate_case_template_refs(cases, dep_map, extract_map, auth_vars)
    covered = _validate_cleanup_plan(suite, known, writes, extract_map, auth_vars)
    if writes - covered:
        if not (suite.get("_nested_service") is True and suite.get("_external_cleanup") is True):
            bad("CLEANUP_REQUIRED",
                f"缺少写入对应的清理和回查：{sorted(writes - covered)}（可配置 cleanup + cleanup_contract，或在 service_verify.py 外层配置 cleanup_cmd 托管 SQL 清理）")
    parallel = suite.get("max_parallel", 4)
    if type(parallel) is not int or not 1 <= parallel <= 16:
        bad("INVALID_SUITE", "max_parallel must be 1..16")
    if "task_id" in suite and (not isinstance(suite["task_id"], str) or not common.TASK.fullmatch(suite["task_id"])):
        bad("INVALID_SUITE", "无效任务编号")
    if "requirement_revision" in suite and (type(suite["requirement_revision"]) is not int or suite["requirement_revision"] < 1):
        bad("INVALID_SUITE", "需求版本须为正整数")
    secrets = suite.get("redact", [])
    if not isinstance(secrets, list) or any(not isinstance(item, str) for item in secrets):
        bad("INVALID_SUITE", "redact must be a string list")
    return order


def validate_request(case, default_timeout=15):
    header_rows(case.get("headers"))
    request_body(case)
    if is_write_case(case) and case["mode"] == "read_only":
        bad("INVALID_CASE", "Write requests cannot use read_only mode")
    timeout = case.get("timeout_seconds", default_timeout)
    if type(timeout) is not int or not 1 <= timeout <= 300:
        bad("INVALID_CASE", "timeout_seconds must be an integer from 1 to 300")


def header_rows(headers):
    if headers is None:
        return []
    if not isinstance(headers, dict):
        bad("INVALID_CASE", "headers must be an object")
    rows = []
    for name, value in headers.items():
        if not isinstance(name, str) or not isinstance(value, str):
            bad("INVALID_CASE", "header names and values must be strings")
        rows.append((name, value))
    return rows


def request_body(case):
    # 请求体通过管道交给 curl，避免为每个用例落盘。
    body = case.get("body")
    body_text = None
    if body is not None:
        if isinstance(body, (dict, list)):
            headers = case.get("headers") or {}
            if not any(name.lower() == "content-type" for name in headers):
                bad("INVALID_CASE", f"Case {case['id']} 使用 JSON 对象/数组请求体时必须显式设置 Content-Type 请求头（如 application/json）")
            body_text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        elif isinstance(body, str):
            body_text = body
        else:
            bad("INVALID_CASE", f"Case {case['id']} body must be an object, list or string")
    return body_text


def curl_executable():
    for name in ("curl.exe", "curl"):
        value = shutil.which(name)
        if value:
            return value
    bad("CURL_NOT_FOUND", "curl is not available")


def curl_command(executable, suite, case, body_text, *, override_url=None, override_noproxy=None):
    url = override_url if override_url is not None else (suite["base_url"].rstrip("/") + case["path"])
    timeout = case.get("timeout_seconds", suite.get("timeout_seconds", 15))
    if type(timeout) is not int or not 1 <= timeout <= 300:
        bad("INVALID_CASE", f"Case {case['id']} has invalid timeout")
    method = case["method"].upper()
    command = [executable, "--globoff", "--silent", "--show-error", "--max-time", str(timeout),
               "--request", method, "--url", url,
               "--write-out", "\n%{http_code}"]
    noproxy_opt = override_noproxy if override_noproxy is not None else suite.get("noproxy")
    if noproxy_opt is True:
        command.extend(["--noproxy", "*"])
    elif noproxy_opt is None:
        host = (urlsplit(url).hostname or "").lower()
        if host in LOOPBACK_HOSTS:
            command.extend(["--noproxy", "*"])
    for name, value in header_rows(case.get("headers")):
        command.extend(["--header", f"{name}: {value}"])
    if method == "HEAD":
        if body_text is None:
            command.extend(["--head", "--no-include"])
        else:
            # --head 与 --data-binary 互斥；按连接结束读取，不等待 HEAD 声明的正文长度。
            command.extend(["--ignore-content-length", "--header", "Connection: close"])
    if body_text is not None:
        command.extend(["--data-binary", "@-"])
    return command


def display_command(command, secrets, headers):
    safe_headers = []
    for name, value in headers:
        shown = "[REDACTED]" if name.lower() in SECRET_HEADERS else redact(value, secrets)
        safe_headers.append(f"{name}: {shown}")
    display = list(command)
    header_indexes = [index for index, item in enumerate(display) if item == "--header"]
    for offset, value in enumerate(safe_headers):
        display[header_indexes[offset] + 1] = value
    return redact(shlex.join(display), secrets)


def parse_response(body):
    try:
        return True, json.loads(body)
    except (ValueError, RecursionError):
        return False, None


def evaluate(case, status, body, exit_code, stderr, parsed_body=None):
    expected = case["expected"]
    checks, _ = evaluate_expected(expected, status, body, parsed_body)
    if expected.get("exit_code") is not None:
        expected_exit = expected["exit_code"]
        checks.append({
            "name": "curl exit code",
            "expected": expected_exit,
            "actual": exit_code,
            "passed": exit_code == expected_exit,
        })
    if exit_code != 0:
        checks.append({
            "name": "curl stderr",
            "expected": "",
            "actual": stderr,
            "passed": False,
        })
    return checks


def skipped_case(case, reason):
    return dict(case_id=case["id"], acceptance_id=case["acceptance_id"], name=case["name"],
                result="skipped", reason=reason, checks=[], response="", elapsed_ms=0)


def run_case(executable, suite, case, deadline, extra_secrets=None):
    # 单个请求解析异常必须转成失败证据，不能使后续独立清理短路。
    try:
        return _execute_case(executable, suite, case, deadline, extra_secrets)
    except Exception as exc:
        reason = f"用例执行异常：{type(exc).__name__}"
        row = skipped_case(case, reason)
        row.update(result="failed", status=None, exit_code=-1, stderr=reason,
                   checks=[dict(name="执行", expected="正常完成", actual=reason, passed=False)])
        return row


def _invoke_curl_case(command: list[str], body_text: str | None, timeout: int, deadline: float):
    remaining = deadline - time.monotonic()
    try:
        result = subprocess.run(command, capture_output=True, check=False,
                                input=body_text.encode("utf-8") if body_text is not None else None,
                                timeout=min(timeout + 5, remaining))
        exit_code = result.returncode
        # 最后一行由 curl 写入，保留响应正文自身的换行和空白。
        raw, separator, code = result.stdout.rpartition(b"\n")
        status = int(code) if separator and code.isdigit() else None
        raw_body = (raw if separator else result.stdout).decode("utf-8", errors="replace")
        stderr = common.decode_output_bytes(result.stderr).strip()
        # 完整正文仍供断言；进入 JSON 解析前释放 curl 字节及切片副本。
        del raw, result
    except subprocess.TimeoutExpired:
        return -1, None, "", ("整批超时" if time.monotonic() >= deadline else "curl 执行超时")
    except OSError as exc:
        return (7 if isinstance(exc, ConnectionRefusedError) else -1), None, "", str(exc)
    return exit_code, status, raw_body, stderr


def _extract_case_vars(case: dict, parsed_body, checks: list[dict], secrets: set[str]) -> tuple[dict[str, str], list[str]]:
    extracted: dict[str, str] = {}
    extracted_secrets: list[str] = []
    if not case.get("extract"):
        return extracted, extracted_secrets
    _, parsed = parsed_body
    secret_names = set(case.get("extract_secret", []))
    for var_name, expr in case["extract"].items():
        found, val = json_path(parsed, expr) if parsed is not None else (False, None)
        if not found or isinstance(val, bool) or not isinstance(val, (str, int, float)):
            checks.append({
                "name": f"extract {var_name} ({expr})",
                "expected": "标量值",
                "actual": "缺失或非标量",
                "passed": False,
            })
        else:
            text_val = str(val)
            extracted[var_name] = text_val
            if (var_name in secret_names or any(h in var_name.lower() for h in SECRET_VAR_HINTS)
                    or any(h in expr.lower() for h in common.SENSITIVE_KEY_HINTS)):
                extracted_secrets.append(text_val)
                secrets.add(text_val)
                text_val = "[REDACTED]"
            checks.append({
                "name": f"extract {var_name}",
                "expected": "已提取",
                "actual": text_val,
                "passed": True,
            })
    return extracted, extracted_secrets


def _safe_redact_value(value, secrets: set[str], path: str = "", budget: list[int] | None = None):
    if path and any(hint in path.lower() for hint in common.SENSITIVE_KEY_HINTS):
        return "***"
    if isinstance(value, (dict, list)):
        obj = isinstance(value, dict)
        masked = {} if obj else []
        for key, item in (value.items() if obj else enumerate(value)):
            # 按序列化长度下界扣减，预览已满就停止复制；断言、选取和请求不设上限。
            if budget is not None:
                if budget[0] <= 0:
                    break
                budget[0] -= len(key) + 3 if obj else 1
            if obj:
                shown = common.redact_secrets(key, secrets, replacement="***") if secrets else key
                masked[shown.encode("utf8", "backslashreplace").decode()] = _safe_redact_value(item, secrets, key, budget)
            else:
                masked.append(_safe_redact_value(item, secrets, budget=budget))
        return masked
    if isinstance(value, str):
        value = common.redact_secrets(value, secrets, replacement="***")
        value = value.encode("utf8", "backslashreplace").decode()
    elif type(value) in (int, float) and str(value) in secrets:
        return "***"
    masked = configuration.mask_value(value)
    if budget is not None and isinstance(masked, str):
        budget[0] -= len(masked)
    return masked


def _redact_case_checks(checks: list[dict], secrets: set[str]) -> None:
    for check in checks:
        check["actual"] = _safe_redact_value(check["actual"], secrets, check["name"])
        if check["name"] in ("response contains", "response not contains"):
            prefix = "不含 " if check["name"] == "response not contains" else ""
            fragment = check["expected"][len(prefix):]
            _, value = parse_response(fragment)
            if isinstance(value, (dict, list)):
                check["expected"] = prefix + json.dumps(_safe_redact_value(value, secrets), ensure_ascii=False, separators=(",", ":"))
            elif any(hint in key for key in re.findall(r'"([^"\n]+)"\s*:', fragment.lower())
                     for hint in common.SENSITIVE_KEY_HINTS):
                # 断言可只截取 JSON 的一部分，无法从片段确定敏感值的结束位置。
                check["expected"] = prefix + "***"
        if not check["name"].startswith("not_null "):
            check["expected"] = _safe_redact_value(check["expected"], secrets, check["name"])
        check["name"] = common.redact_text(check["name"], secrets)


def _execute_case(executable: str, suite: schemas.SuiteSpec, case: schemas.HttpCaseSpec, deadline: float, extra_secrets=None) -> schemas.HttpCaseRow:
    started = time.perf_counter()
    body_text = request_body(case)
    headers = header_rows(case.get("headers"))
    if case["method"].upper() == "HEAD" and body_text is not None:
        # 不让调用方的 keep-alive 与 curl_command 追加的 close 冲突；报告使用实际上送的头。
        headers = [(name, value) for name, value in headers if name.lower() != "connection"]
        case = dict(case, headers=dict(headers))
    command = curl_command(executable, suite, case, body_text)
    if deadline - time.monotonic() <= 0:
        return skipped_case(case, "整批超时")
    timeout = case.get("timeout_seconds", suite.get("timeout_seconds", 15))
    exit_code, status, raw_body, stderr = _invoke_curl_case(command, body_text, timeout, deadline)
    elapsed = round((time.perf_counter() - started) * 1000)
    # 先合并全局、套件和本次请求的凭据，避免短值先替换后泄露长值尾部。
    secrets = common.RUNTIME_SECRETS.union(suite.get("redact", []), extra_secrets or ())
    secrets.update(_collect_header_secrets(headers))
    # 先识别需要按字段脱敏的 JSON，和断言、提取共用解析结果。
    lower = raw_body[:8193].lower()
    mask_body = bool(secrets) or "\\" in lower or any(hint in lower for hint in common.SENSITIVE_KEY_HINTS)
    parsed_body = parse_response(raw_body) if case.get("extract") or case.get("select") or mask_body else None
    checks = evaluate(case, status, raw_body, exit_code, stderr, parsed_body)
    extracted, extracted_secrets = _extract_case_vars(case, parsed_body, checks, secrets)
    _redact_case_checks(checks, secrets)

    # 按完整字段遮盖再截断。文本中连续替换会缩短前文，有凭据时不能预先切断原文。
    if (mask_body or extracted_secrets) and isinstance(parsed_body[1], (dict, list)):
        budget = [8193]
        preview = json.dumps(_safe_redact_value(parsed_body[1], secrets, budget=budget), ensure_ascii=False, separators=(",", ":"))
        truncated = budget[0] <= 0
    else:
        preview = raw_body if secrets else raw_body[:8193]
        truncated = len(preview) < len(raw_body)
    safe_body = redact(preview, secrets)
    if truncated or len(safe_body) > 8192:
        safe_body = safe_body[:8192] + "\n[响应已节选，断言使用完整正文]"
    request = case.get("body")
    if isinstance(request, str):
        _, request = parse_response(request)
    if isinstance(request, (dict, list)):
        body_text = json.dumps(_safe_redact_value(request, secrets), ensure_ascii=False, separators=(",", ":"))
    safe_request = redact(body_text or "", secrets)
    safe_stderr = redact(stderr, secrets)
    passed = bool(checks) and all(check["passed"] for check in checks)
    metadata = {
        "case_id": case["id"],
        "mode": case["mode"],
        "transport": "curl",
        "command": display_command(command, secrets, headers),
        "request_body": safe_request,
        "status": status,
        "exit_code": exit_code,
        "stderr": safe_stderr,
        "elapsed_ms": elapsed,
        "checks": checks,
        "result": "passed" if passed else "failed",
    }
    row = {
        **metadata,
        "acceptance_id": case["acceptance_id"],
        "name": case["name"],
        "response": safe_body,
    }
    if case.get("select"):
        _, parsed = parsed_body
        selected = {}
        for path in case["select"]:
            found, value = json_path(parsed, path)
            selected[common.redact_secrets(path, secrets, replacement="***")] = _safe_redact_value(value, secrets, path) if found else "<MISSING>"
        row["selected"] = selected
    if extracted:
        row["_extracted"] = extracted
    if extracted_secrets:
        row["_secrets"] = extracted_secrets
    return row


def verify_removal(executable, suite, item, row, owner, deadline, secrets):
    rule = item["cleanup_contract"]
    field = "count_path" if "count_path" in rule else "list_path"
    key = rule[field]
    vmethod = str(rule.get("verify_method", "GET")).upper()
    path = rule["verify_path"].replace("{id}", owner)
    expected = {"json_equals": {key: 0}} if field == "count_path" else {"lists": {key: {"count": 0}}}
    if vmethod == "POST":
        vbody = replace_id_placeholder(rule["verify_body"], owner)
        row["_contract"] = evidence.digest([vmethod, path, vbody, field, key])
        if row["result"] != "passed":
            return
        vheaders = dict(item.get("headers") or {})
        if isinstance(vbody, (dict, list)) and not any(k.lower() == "content-type" for k in vheaders):
            vheaders["Content-Type"] = "application/json"
        probe = dict(id=item["id"], mode="read_only", name="清理回查", method="POST", path=path, body=vbody,
                     acceptance_id=item["acceptance_id"], headers=vheaders, expected=dict(status=200, **expected))
    else:
        row["_contract"] = evidence.digest([path, field, key])
        if row["result"] != "passed":
            return
        probe = dict(id=item["id"], mode="read_only", name="清理回查", method="GET", path=path,
                     acceptance_id=item["acceptance_id"], headers=item.get("headers"), expected=dict(status=200, **expected))
    check = run_case(executable, suite, probe, deadline, secrets)
    row["checks"].append(dict(name=f"清理回查 {vmethod} " + redact(path, secrets), expected="HTTP 200 且残留为零",
                              actual="已核零" if check["result"] == "passed" else "未核零", passed=check["result"] == "passed"))
    if check["result"] != "passed":
        row["result"] = "failed"


def run_auth(executable: str, suite: schemas.SuiteSpec, deadline: float) -> tuple[dict[str, str], list[str]]:
    """在执行业务用例前按 suite.auth 向独立认证端点获取令牌；所有凭据与提取值仅驻留内存并强制脱敏。"""
    auth = suite["auth"]
    auth_secrets = []
    url = render_env_value(auth["url"], auth_secrets)
    _validate_http_url(url, "AUTH_FAILED", "解析环境变量后的认证地址必须是合法 HTTP(S) URL")
    validate_auth_host(url, suite["base_url"])
    headers = render_env_value(auth.get("headers"), auth_secrets) if auth.get("headers") is not None else None
    auth_secrets.extend(_collect_header_secrets(header_rows(headers)))
    body = render_env_value(auth.get("body"), auth_secrets) if "body" in auth else None
    method = str(auth.get("method", "POST")).upper()
    timeout = auth.get("timeout_seconds", suite.get("timeout_seconds", 15))
    synthetic = {"id": "auth", "method": method, "headers": headers, "timeout_seconds": timeout}
    if body is not None:
        synthetic["body"] = body
    body_text = request_body(synthetic)
    command = curl_command(
        executable, suite, synthetic, body_text,
        override_url=url, override_noproxy=auth.get("noproxy"),
    )
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        bad("AUTH_FAILED", "认证请求前已超出整批超时预算")
    try:
        result = subprocess.run(
            command, capture_output=True, check=False,
            input=body_text.encode("utf-8") if body_text is not None else None,
            timeout=min(timeout + 5, remaining),
        )
    except subprocess.TimeoutExpired:
        bad("AUTH_FAILED", "认证请求超时")
    except OSError as exc:
        bad("AUTH_FAILED", f"认证请求执行失败：{type(exc).__name__}")
    raw, separator, code = result.stdout.rpartition(b"\n")
    status = int(code) if separator and code.isdigit() else None
    raw_body = (raw if separator else result.stdout).decode("utf-8", errors="replace")
    stderr = common.decode_output_bytes(result.stderr).strip()
    if result.returncode != 0 or status is None or not 200 <= status < 300:
        detail = redact(stderr or raw_body[:200], auth_secrets)
        bad("AUTH_FAILED", f"认证端点返回异常（HTTP {status}，curl={result.returncode}）：{detail}")
    ok_json, parsed = parse_response(raw_body)
    if not ok_json or parsed is None:
        bad("AUTH_FAILED", "认证端点响应不是有效 JSON，无法提取令牌")
    extracted = {}
    for var_name, expr in auth["extract"].items():
        found, val = json_path(parsed, expr)
        if not found or isinstance(val, bool) or not isinstance(val, (str, int, float)) or not str(val):
            bad("AUTH_FAILED", f"认证响应缺少提取字段 {var_name} ({expr})")
        text_val = str(val)
        extracted[var_name] = text_val
        auth_secrets.append(text_val)
    return extracted, auth_secrets


def run_suite(
    executable: str,
    suite: schemas.SuiteSpec,
    *,
    prefetched_auth: tuple[dict[str, str], list[str]] | None = None,
) -> tuple[list[schemas.HttpCaseRow], list[schemas.HttpCaseRow]]:
    cases = suite["cases"]
    pending = {case["id"]: case for case in cases}
    results = {}
    extracted_store = {}
    runtime_secrets = []
    budget = suite.get("batch_timeout_seconds", 300)
    if type(budget) is not int or budget <= 0:
        bad("INVALID_SUITE", "整批超时秒数须为正整数")
    deadline = time.monotonic() + budget
    if suite.get("auth") is not None:
        auth_extracted, auth_secrets = prefetched_auth if prefetched_auth is not None else run_auth(executable, suite, deadline)
        extracted_store["auth"] = auth_extracted
        runtime_secrets.extend(auth_secrets)
    connection_errors = 0
    parallel = suite.get("max_parallel", 4)
    # 独立只读请求按完成进度补位，写入和依赖用例等在途请求结束后串行跑。
    reads = iter(case for case in cases if case["mode"] == "read_only"
                 and not case.get("depends_on"))
    running = {}
    completed = SimpleQueue()
    order = iter(suite.get("_order") or serial_order(cases))

    def record_extracted(cid, row):
        if "_extracted" in row:
            extracted_store[cid] = row.pop("_extracted")
        if "_secrets" in row:
            runtime_secrets.extend(row.pop("_secrets"))

    try:
        with ThreadPoolExecutor(max_workers=parallel) as pool:
            while pending or running:
                if time.monotonic() >= deadline or connection_errors >= 3:
                    reason = "连续连接失败" if connection_errors >= 3 else "整批超时"
                    for key, case in pending.items():
                        results[key] = skipped_case(case, reason)
                    for future, key in running.items():
                        results[key] = future.result()
                        record_extracted(key, results[key])
                    break
                while len(running) < parallel:
                    case = next(reads, None)
                    if case is None:
                        break
                    resolved_case, secret_vals = resolve_case_templates(case, extracted_store)
                    del pending[case["id"]]
                    if resolved_case is None:
                        results[case["id"]] = skipped_case(case, secret_vals)
                        continue
                    future = pool.submit(run_case, executable, suite, resolved_case, deadline, list(runtime_secrets) + secret_vals)
                    running[future] = case["id"]
                    future.add_done_callback(completed.put)
                if running:
                    while running:
                        future = completed.get()
                        key = running.pop(future)
                        results[key] = future.result()
                        record_extracted(key, results[key])
                        connection_errors = connection_errors + 1 if results[key].get("exit_code") in (6, 7) else 0
                        if connection_errors >= 3 or completed.empty():
                            break
                    continue
                key = next(k for k in order if k in pending)
                case = pending.pop(key)
                deps = case.get("depends_on", [])
                if any(results[dep]["result"] != "passed" for dep in deps):
                    results[key] = skipped_case(case, "依赖用例未通过")
                    continue
                resolved_case, secret_vals = resolve_case_templates(case, extracted_store)
                if resolved_case is None:
                    results[key] = skipped_case(case, secret_vals)
                    continue
                row = run_case(executable, suite, resolved_case, deadline, runtime_secrets + secret_vals)
                record_extracted(key, row)
                results[key] = row
                connection_errors = connection_errors + 1 if results[key].get("exit_code") in (6, 7) else 0

    finally:
        # 调度异常也应收尾；未取得响应的写入不能当成未发出。
        for case in cases:
            if case["id"] not in results:
                results[case["id"]] = dict(skipped_case(case, "调度中断"), result="failed")
        cleanup_results = []
        cleanup_cases = suite.get("cleanup", [])
        if cleanup_cases:
            cleanup_map = {}
            # 即使主批次接近超时，只要服务连接未熔断，仍为收尾清理保留独立短预算。
            cleanup_deadline = max(deadline, time.monotonic() + min(30, budget))
            for item in cleanup_cases:
                missing_ext = [
                    expr for expr in item.get("run_if_extracted", [])
                    if expr.split(".", 1)[1] not in extracted_store.get(expr.split(".", 1)[0], {})
                ]
                if connection_errors >= 3:
                    row = skipped_case(item, "连续连接失败")
                elif any(results[cid]["result"] != "passed" for cid in item.get("run_if_passed", [])):
                    row = skipped_case(item, "创建未成功或无需清理")
                    # 只有明确没发出创建请求才可免清理；失败或超时仍可能已落库。
                    row["not_needed"] = all(results[cid]["result"] == "skipped" for cid in item["run_if_passed"])
                elif missing_ext:
                    row = skipped_case(item, f"前置变量未提取：{missing_ext[0]}")
                elif any(cleanup_map[dep]["result"] != "passed" for dep in item.get("depends_on", [])):
                    row = skipped_case(item, "依赖清理用例未通过")
                else:
                    resolved_item, secret_vals = resolve_case_templates(item, extracted_store)
                    if resolved_item is None:
                        row = skipped_case(item, secret_vals)
                    else:
                        values = owner_values(resolved_item["path"]) + body_owner_values(resolved_item.get("body"))
                        linked_ids = set(item.get("run_if_passed", [])) | {
                            expr.split(".", 1)[0] for expr in item.get("run_if_extracted", [])
                        }
                        path_refs = [r for r in template_refs(item["path"]) if not linked_ids or r[0] in linked_ids]
                        body_refs = [r for r in template_refs(item.get("body")) if not linked_ids or r[0] in linked_ids]
                        refs = path_refs if len(path_refs) == 1 else (body_refs if len(body_refs) == 1 else [])
                        owner = str(extracted_store[refs[0][0]][refs[0][1]]) if len(refs) == 1 else None
                        if item.get("cleanup_contract") and (
                                not owner or owner not in values or not re.fullmatch(r"[\w.-]+", owner)
                                or owner in (".", "..")):
                            row = skipped_case(item, "未核实清理归属")
                        else:
                            secrets = runtime_secrets + secret_vals
                            row = run_case(executable, suite, resolved_item, cleanup_deadline, secrets)
                            row["_owners"] = [hashlib.sha256(x.encode()).hexdigest() for x in ([owner] if owner else values[-1:])]
                            if item.get("cleanup_contract"):
                                if item["method"].upper() == "DELETE" and resolved_item.get("body") is None:
                                    row["_delete_path"] = evidence.digest(resolved_item["path"])
                                verify_removal(executable, suite, resolved_item, row, owner, cleanup_deadline, secrets)
                        record_extracted(item["id"], row)
                        connection_errors = connection_errors + 1 if row.get("exit_code") in (6, 7) else 0
                cleanup_map[item["id"]] = row
                cleanup_results.append(row)

    if runtime_secrets:
        suite["_runtime_secrets"] = runtime_secrets
    return [results[case["id"]] for case in cases], cleanup_results


def inherit_cleanup(raw, suite):
    """全量与增量都延续同一任务的清理责任，切换环境前必须处理原目标的残留。"""
    text = raw.decode("utf-8")
    try:
        pending = pending_cleanup(text)
    except ValueError:
        bad("INVALID_REPORT", "清理记录无法核实")
    target = f"- 配置来源：`{suite['config_source']}`\n- 目标：`{suite['base_url']}`\n"
    if pending and target not in text:
        bad("INVALID_REPORT", "请先在原目标核清历史残留")
    meta = text.partition("\n---\n")[0].splitlines()
    owners = next((x.partition(": ")[2] for x in meta if x.startswith("cleanup_owners: ")), "{}")
    suite["_owners"] = json.loads(owners)
    suite["_pending"] = pending
    suite["_prior_sha"] = hashlib.sha256(raw).hexdigest()
    suite["_previous_cleanup_raw"] = text.partition("\n## 清理结果\n")[2].strip()


def owner_values(path):
    """只比较完整路径段或查询参数值，防止将相似编号误认成原数据。"""
    url = urlsplit(path)
    return [unquote(x) for x in url.path.split("/") if x] + [v for _, v in parse_qsl(url.query) if v]


def body_owner_values(value):
    """收集请求体中的精确标量值（字符串/整数），不拆分子串，防止将相似编号误认成原数据。"""
    if isinstance(value, bool) or value is None:
        return []
    if isinstance(value, (str, int)):
        return [str(value)]
    if isinstance(value, list):
        out = []
        for item in value:
            out.extend(body_owner_values(item))
        return out
    if isinstance(value, dict):
        out = []
        for item in value.values():
            out.extend(body_owner_values(item))
        return out
    return []


def replace_id_placeholder(value, owner):
    """将 {id} 占位符替换为提取到的记录标识，保持其余 JSON 字段与类型不变。"""
    if isinstance(value, str):
        return owner if value == "{id}" else value.replace("{id}", owner)
    if isinstance(value, list):
        return [replace_id_placeholder(item, owner) for item in value]
    if isinstance(value, dict):
        return {k: replace_id_placeholder(v, owner) for k, v in value.items()}
    return value


def validate_rechecks(suite):
    """只有显式关联旧报告的只读零残留断言能销账，重跑同名删除不能替代核实。"""
    for case in suite.get("cleanup", []):
        if "retry_cleanup" in case:
            retry = case["retry_cleanup"]
            if (not isinstance(retry, str) or retry not in suite.get("_pending", [])
                    or suite.get("report_sha256") != suite.get("_prior_sha")
                    or case["method"].upper() != "DELETE" or case.get("body") is not None
                    or template_refs(case["path"]) or "resolves_cleanup" in case
                    or suite.get("_deletions", {}).get(retry) != evidence.digest(case["path"])):
                bad("INVALID_CASE", "重试删除须匹配原始清理路径、编号和上轮摘要")
        if "resolves_cleanup" not in case:
            continue
        key = case["resolves_cleanup"]
        if not isinstance(key, str):
            bad("INVALID_CASE", "待核实编号须为字符串")
        expected = case["expected"]
        rule = case.get("residual_check")
        if not isinstance(rule, dict):
            bad("INVALID_CASE", "核销须声明 residual_check 和原记录标识")
        owner = rule.get("owner")
        field = rule.get("count_path") or rule.get("list_path")
        method = case["method"].upper()
        is_get_recheck = method == "GET" and case.get("body") is None and isinstance(owner, str) and owner in owner_values(case["path"])
        is_post_recheck = (method == "POST" and case.get("body") is not None and isinstance(owner, str)
                           and (owner in owner_values(case["path"]) or owner in body_owner_values(case.get("body"))))
        if (not isinstance(owner, str) or not owner or not (is_get_recheck or is_post_recheck)
                or not isinstance(field, str) or not field or field.split(".")[-1].lower() in {"code", "status", "errcode"}
                or key not in suite.get("_pending", []) or suite.get("report_sha256") != suite.get("_prior_sha")
                or case["mode"] != "read_only"):
            bad("INVALID_CASE", "核销须关联原摘要、待清理编号及只读原记录查询")
        contract = suite["_contracts"].get(key)
        kind = "count_path" if "count_path" in rule else "list_path"
        if method == "POST" and not contract:
            bad("INVALID_CASE", "POST 核销须匹配原先登记的查询契约")
        if contract:
            actual_contract = (evidence.digest([case["path"], kind, field]) if method == "GET"
                               else evidence.digest([method, case["path"], case.get("body"), kind, field]))
            if contract != actual_contract:
                bad("INVALID_CASE", "核销查询或数量字段与原清理契约不符")
        elif field.split(".")[-1] not in ("remaining", "remainingCount", "residualCount") or kind != "count_path":
            bad("INVALID_CASE", "旧记录仅允许明确的剩余数量字段，不能以分页或业务码核销")
        prior = suite.get("_owners", {}).get(key)
        if prior and hashlib.sha256(owner.encode()).hexdigest() not in prior:
            bad("INVALID_CASE", "核销对象与原清理请求不符")
        if set(rule) == {"owner", "count_path"}:
            zero = json_equal(expected.get("json_equals", {}).get(field), 0)
        elif set(rule) == {"owner", "list_path"}:
            zero = expected.get("lists", {}).get(field, {}).get("count") == 0
        else:
            zero = False
        if not zero:
            bad("INVALID_CASE", "请为指定残留数量或列表长度断言整数零")



def markdown_report(suite, results, cleanup_results=None):
    cleanup_results = cleanup_results or []
    dependencies = dict(suite.get("_previous_dependencies", {}))
    for case in suite["cases"]:
        dependencies.pop(case["id"], None)
        if case.get("depends_on"):
            dependencies[case["id"]] = case["depends_on"]
    passed = sum(item["result"] == "passed" for item in results)
    failed = sum(item["result"] == "failed" for item in results)
    skipped = sum(item["result"] == "skipped" for item in results)
    c_passed = sum(item["result"] == "passed" for item in cleanup_results)
    c_failed = sum(item["result"] == "failed" for item in cleanup_results)
    c_skipped = sum(item["result"] == "skipped" for item in cleanup_results)
    owners = dict(suite.get("_owners", {}))
    pending = set(suite.get("_pending", []))
    for case, row in zip(suite.get("cleanup", []), cleanup_results, strict=True):
        if "resolves_cleanup" in case:
            if row["result"] == "passed":
                owners.pop(case["resolves_cleanup"], None)
                pending.discard(case["resolves_cleanup"])
                suite["_deletions"].pop(case["resolves_cleanup"], None)
                row["resolved"] = case["resolves_cleanup"]
        elif "retry_cleanup" in case:
            # 重试不会新增写入，原责任一直保留至独立回查通过。
            continue
        elif row["result"] != "passed" and not row.get("not_needed"):
            # 以原报告摘要标识批次，同一清理编号可跨轮积累多项残留。
            row["pending"] = suite.get("_prior_sha", "initial")[:16] + ":" + case["id"]
            pending.add(row["pending"])
            if row.get("_contract"):
                suite["_contracts"][row["pending"]] = row["_contract"]
            if row.get("_delete_path"):
                suite["_deletions"][row["pending"]] = row["_delete_path"]
            if row.get("_owners"):
                owners[row["pending"]] = row["_owners"]
    overall = "passed" if not (failed or skipped or c_failed or pending) else "failed"
    all_secrets = common.RUNTIME_SECRETS.union(suite.get("redact", []), suite.get("_runtime_secrets", []))
    delivery = redact(suite.get("delivery", ""), all_secrets)
    lines = [
        "---",
        "artifact: test_report",
        f"task_id: {suite.get('task_id', 'null')}",
        f"requirement_revision: {suite.get('requirement_revision', 'null')}",
        f"result: {overall}",
        f"passed: {passed}",
        f"failed: {failed}",
        f"skipped: {skipped}",
        "http_status_required: true",
        "verification_run: " + suite["_run"]["run"],
        "cleanup_pending: " + json.dumps(sorted(pending)),
        "cleanup_owners: " + json.dumps(owners, sort_keys=True),
        "dependencies: " + json.dumps(dependencies, separators=(",", ":")),
        "---",
        "",
        "# 综合交付报告",
        "",
        delivery,
        "",
        "## 测试结果",
        "",
        f"- 配置来源：`{redact(suite['config_source'], all_secrets)}`",
        f"- 目标：`{redact(suite['base_url'], all_secrets)}`",
        f"- 通过：{passed}，失败：{failed}，未执行：{skipped}",
        "",
    ]
    fixture_fixes = suite.get("_fixture_fixes") or {}
    if fixture_fixes:
        lines.append("- 上轮失败用例输入修正留痕（仅修正测试请求输入，断言未变更）：")
        for cid, reason in sorted(fixture_fixes.items()):
            lines.append(f"  - `{cid}`：{redact(reason, all_secrets)}")
        lines.append("")
    # 历史业务和清理明细只保存了文本。只保留工具生成的标题前缀和协议行，
    # 用例名、请求、响应及断言按本轮新增的凭据重新脱敏。
    history = {item["case_id"]: item["saved"] for item in results if "saved" in item}
    history[None] = suite.get("_previous_cleanup_raw", "")
    for key, text in history.items():
        if not text or not all_secrets:
            continue
        fields = re.split(
            r"^(<details><summary>[A-Za-z0-9_-]+ )([^\n]*)"
            r"( · (?:passed|failed|skipped)</summary>\n\n- 验收标准：`[^`\n]+`\n- 结果：\*\*(?:passed|failed|skipped)\*\*"
            r"(?:\n- (?:待核实编号|已核实零残留)：(?:`[^`\n]+`|[A-Za-z0-9_-]+:[A-Za-z0-9_-]+))*"
            rf"(?:\n- 执行方式：`(?:{'|'.join(MODES)})`，传输：curl)?)$", text, flags=re.M)
        fields[::2] = [redact(part, all_secrets) for part in fields[::2]]
        history[key] = "".join(fields)
    previous_cleanup = history.pop(None)
    report_fields = common.PROTOCOL_FIELDS | {"pending", "resolved"}
    details = []
    for item in (*results, *cleanup_results):
        if "saved" in item:
            details.append(history[item["case_id"]])
            continue
        shown = {k: v if k in report_fields else sanitize_value(v, all_secrets) for k, v in item.items()}
        rendered = []
        render_case_details(rendered, shown)
        details.append("\n".join(rendered).strip())
    saved_rows = []
    for item, detail in zip(results, details):
        lines.extend([detail, ""])
        saved_rows.append(dict(case_id=item["case_id"], acceptance_id=item.get("acceptance_id"), result=item["result"],
                               saved=detail))
    history_start = len(lines)
    if cleanup_results:
        lines.extend([
            "## 清理结果",
            "",
            f"- 通过：{c_passed}，失败：{c_failed}，未执行：{c_skipped}",
            "",
        ])
        for detail in details[len(results):]:
            lines.extend([detail, ""])
        if previous_cleanup:
            cleaned_prev = previous_cleanup.replace("### 历次清理记录\n\n", "").strip()
            if cleaned_prev:
                lines.extend(["### 历次清理记录", "", cleaned_prev, ""])
    elif previous_cleanup:
        lines.extend(["## 清理结果", "", previous_cleanup, ""])
    suite["_run"].update(rows=saved_rows, dependencies=dependencies, owners=owners,
                         pending=sorted(pending), contracts=suite["_contracts"], deletions=suite["_deletions"],
                         history="\n".join(lines[history_start + 1:]).strip(), delivery=delivery)
    totals = {
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "result": overall,
    }
    if pending:
        totals["cleanup_pending"] = sorted(pending)
    if cleanup_results:
        totals["cleanup"] = {"passed": c_passed, "failed": c_failed, "skipped": c_skipped}
    return "\n".join(lines).rstrip() + "\n", totals


def preserve_previous_revision(path, suite, *, dry_run=False):
    """重新授权后的全量验收保留旧证据，拒绝覆盖其他任务或未经核实的报告。"""
    raw = path.read_bytes()
    task = suite.get("task_id", "null")
    revision = suite.get("requirement_revision", "null")
    prefix = f"---\nartifact: test_report\ntask_id: {task}\nrequirement_revision: ".encode()
    if raw.startswith(prefix):
        inherit_cleanup(raw, suite)
    if raw.startswith(prefix + f"{revision}\n".encode()):
        return
    previous = raw[len(prefix):].partition(b"\n")[0]
    if (not raw.startswith(prefix) or path.name != f"{task}.md" or type(revision) is not int
            or not previous.isdigit() or not 0 < int(previous) < revision
            or suite.get("report_sha256") != hashlib.sha256(raw).hexdigest()):
        bad("INVALID_REPORT", "请核实同名报告的任务、需求版本与上轮摘要")
    backup = path.with_suffix(f".r{int(previous)}.md")
    if dry_run:
        if common.link(backup) or (backup.exists() and (not backup.is_file() or backup.read_bytes() != raw)):
            bad("INVALID_REPORT", "历史版本报告已存在且内容不符，请核实归属")
        return
    try:
        with backup.open("xb") as stream:
            stream.write(raw)
    except FileExistsError:
        if common.link(backup) or not backup.is_file() or backup.read_bytes() != raw:
            bad("INVALID_REPORT", "历史版本报告已存在且内容不符，请核实归属")


def suite_file_path(root, value, field, allow_missing=False):
    relative = safe_relative(value, field)
    if not relative.startswith(".lxl-skills/suites/") or not relative.endswith(".json"):
        bad("INVALID_SUITE_PATH", f"{field} 必须位于 .lxl-skills/suites/ 且使用 .json 扩展名")
    return project_path(root, relative, field, allow_missing=allow_missing)


def load_base_suite(root, relative_path, *, external=False):
    path = suite_file_path(root, relative_path, "base_suite", allow_missing=False)
    if not path.is_file():
        bad("PATH_NOT_FOUND", f"base_suite 不存在：{relative_path}")
    data = load_input(str(path))
    if data.get("requires_external_cleanup") and not external:
        bad("CLEANUP_REQUIRED", "该回归套件依赖外层 cleanup_cmd，须重新授权并配置实测核零")
    if not isinstance(data.get("cases"), list) or not data["cases"]:
        bad("INVALID_SUITE", "base_suite.cases 必须是非空列表")
    cleanup = data.get("cleanup", [])
    if not isinstance(cleanup, list):
        bad("INVALID_SUITE", "base_suite.cleanup 必须是列表")
    return data["cases"], cleanup


def sanitize_value(value, secrets):
    if isinstance(value, str):
        return redact(value, secrets)
    if isinstance(value, dict):
        return {k: sanitize_value(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_value(item, secrets) for item in value]
    return value


def sanitize_case_for_export(case, secrets):
    cleaned = {}
    for key, val in case.items():
        # 核销编号只属于原任务；通用回归可保留只读断言，但不能跨任务销账。
        if key in ("resolves_cleanup", "residual_check", "fixture_fix_reason"):
            continue
        if key == "headers" and isinstance(val, dict):
            safe_headers = {}
            for hname, hval in val.items():
                if hname.lower() in SECRET_HEADERS and not (isinstance(hval, str) and TEMPLATE.search(hval)):
                    safe_headers[hname] = "[REDACTED]"
                else:
                    safe_headers[hname] = redact(hval, secrets) if isinstance(hval, str) else hval
            cleaned[key] = safe_headers
        else:
            cleaned[key] = sanitize_value(val, secrets)
    return cleaned


def sanitized_suite(suite):
    secrets = list(suite.get("redact", [])) + list(suite.get("_runtime_secrets", []))
    exported = {
        "schema_version": 1,
        "config_source": suite["config_source"],
        "cases": [sanitize_case_for_export(c, secrets) for c in suite["cases"]],
    }
    if suite.get("cleanup"):
        cleaned = [sanitize_case_for_export(c, secrets) for c in suite["cleanup"]
                   if "retry_cleanup" not in c and not (
                       "resolves_cleanup" in c and c["method"].upper() == "POST")]
        if cleaned:
            exported["cleanup"] = cleaned
    if suite.get("incremental"):
        exported["incremental"] = True
    if suite.get("_external_cleanup") and any(is_write_case(c) for c in suite["cases"]):
        exported["requires_external_cleanup"] = True
    return exported


def write_export(root, relative_path, exported):
    path = suite_file_path(root, relative_path, "export_suite", allow_missing=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(exported, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if exported.get("incremental"):
        # 允许显式另存增量，原子独占创建，避免覆盖已有文件且不依赖硬链接权限。
        try:
            stream = path.open("xb")
        except FileExistsError:
            return None
        try:
            with stream:
                stream.write(raw)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return path.relative_to(root).as_posix()
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".suite-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    return path.relative_to(root).as_posix()


def prepare_input(root, payload, base_suite, export_suite, diagnostics=False):
    if base_suite:
        if not isinstance(payload, dict) or not isinstance(payload.get("suite"), dict):
            bad("INVALID_SUITE", "suite object is required")
        external = payload["suite"].get("_nested_service") is True and payload["suite"].get("_external_cleanup") is True
        base_cases, base_cleanup = load_base_suite(root, base_suite, external=external)
        merged_suite = dict(payload["suite"])
        current_cases = merged_suite.get("cases", [])
        if not isinstance(current_cases, list):
            bad("INVALID_SUITE", "suite.cases 必须是列表")
        current_cleanup = merged_suite.get("cleanup", [])
        if not isinstance(current_cleanup, list):
            bad("INVALID_SUITE", "suite.cleanup 必须是列表")
        merged_suite["cases"] = list(base_cases) + list(current_cases)
        if base_cleanup or current_cleanup:
            merged_suite["cleanup"] = list(base_cleanup) + list(current_cleanup)
        payload = {**payload, "suite": merged_suite}
    prepared = time.perf_counter() if diagnostics else None
    config, order = _prepare_suite(root, payload, allow_large=bool(base_suite))
    suite = dict(config, _order=order)
    suite["_cleanup_ids"] = {c["id"] for c in suite.get("cleanup", [])}
    if type(suite.get("batch_timeout_seconds", 300)) is not int or suite.get("batch_timeout_seconds", 300) <= 0:
        bad("INVALID_SUITE", "整批超时须为正整数")
    suite.pop("_owners", None)
    suite.pop("_pending", None)
    suite.pop("_prior_sha", None)
    report_path = project_path(root, suite["report"], "report", allow_missing=True)
    if export_suite:
        target = suite_file_path(root, export_suite, "export_suite", allow_missing=True)
        if target.exists() and not target.is_file():
            bad("INVALID_SUITE_PATH", "导出目标必须是文件")
    return suite, report_path, prepared


def preflight(
    root: str | Path,
    payload: dict,
    base_suite: str | None = None,
    export_suite: str | None = None,
) -> dict:
    """只读预检；正式执行仍会在报告锁内核实可变状态。"""
    suite, path, _ = prepare_input(root, payload, base_suite, export_suite)
    check_run(root, suite, path, dry_run=True)


def execute(
    root: str | Path,
    payload: dict,
    *,
    details: bool = False,
    base_suite: str | None = None,
    export_suite: str | None = None,
    diagnostics: bool = False,
) -> schemas.HttpSuiteResult:
    started = time.perf_counter() if diagnostics else None
    suite, report_path, prepared = prepare_input(root, payload, base_suite, export_suite, diagnostics)
    folder = root / ".lxl-skills" / "deliveries"
    folder.mkdir(parents=True, exist_ok=True)
    try:
        with common.report_guard(folder, suite.get("task_id", report_path.stem), report_path) as marker:
            return _execute_locked(root, suite, report_path, marker, details, export_suite,
                                   diagnostics, started, prepared)
    except common.StateError as exc:
        bad(exc.code, str(exc))


def _case_plan_hash(case: dict, legacy: bool = False) -> str:
    fields = [case["acceptance_id"], case["method"], case["path"], case["expected"],
              case.get("depends_on", []), case.get("extract", {})]
    if not legacy:
        fields.extend([case["mode"], case.get("headers"), case.get("body"), "body" in case])
    return evidence.digest(fields)


def _case_assertion_hash(case: dict) -> str:
    return evidence.digest([
        case["acceptance_id"], case["method"], urlsplit(case["path"]).path, case["mode"], case["expected"],
        case.get("depends_on", []), case.get("extract", {}),
    ])


def _reconcile_prior_run(
    suite: schemas.SuiteSpec,
    path: Path,
    prior: dict,
    task: str,
    revision,
    target: str,
    config_sha: str,
    environment: str,
    binding,
    plan: dict[str, str],
    assertion_plan: dict[str, str],
    case_by_id: dict[str, dict],
    *,
    dry_run: bool,
) -> tuple[dict[str, str], dict[str, str], dict[str, str], list[schemas.HttpCaseRow]]:
    fixture_fixes: dict[str, str] = {}
    prior_rows: list[schemas.HttpCaseRow] = []
    interrupted_service = bool(prior.get("service_pending") and prior.get("pending_sha256"))
    if prior["report"] != suite["report"] or (not interrupted_service and not path.is_file()):
        bad("INVALID_REPORT", "任务已绑定报告路径，不能另起同编号报告")
    digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    if not interrupted_service and digest != prior["sha256"]:
        bad("INVALID_REPORT", "当前报告已变更，不能覆盖或复用")
    if prior["target"] != target and (prior["pending"] or revision == prior["revision"]):
        bad("INVALID_REPORT", "验收目标不符，请先核清原任务")
    if prior.get("service_pending"):
        if (prior["target"] != target or prior.get("config_sha256") != config_sha
                or not suite.get("_nested_service") or suite.get("incremental")):
            bad("CLEANUP_PENDING", "外层验收待处理，请核对原服务及资源后在原目标全量重验")
        if prior.get("external_pending") and not suite.get("_external_cleanup"):
            bad("CLEANUP_PENDING", "上轮外层清理未核零，须配置原任务的 cleanup_cmd")
    if prior["target"] == target and digest:
        suite["_verified_prior"] = dict(task_id=task, previous_revision=prior["revision"], report_sha256=digest)
    legacy = "config_sha256" not in prior
    if (suite.get("incremental") or (prior["pending"] and not legacy)) and (
            prior.get("config_sha256") != config_sha or prior.get("environment") != environment):
        bad("INVALID_REPORT", "配置或环境变化，先核清原目标残留后全量重验")
    if revision != prior["revision"]:
        if suite.get("incremental"):
            bad("INVALID_REPORT", "需求变更须全量重验")
        preserve_previous_revision(path, suite, dry_run=dry_run)
    elif suite.get("task_id"):
        # 服务级验收绑定整个需求版本。仅重跑内层会遗漏辅助核查和停服结果。
        if prior.get("service_required") and suite.get("_nested_service") is not True:
            bad("SERVICE_REQUIRED", "本版本已绑定服务验收，请用 service_verify 重验完整流程")
        original = prior["plan"]
        if suite.get("incremental"):
            if suite.get("report_sha256") != digest or binding != prior["binding"]:
                bad("INVALID_REPORT", "增量重验缺少匹配的摘要或检查点")
            for key, deps in prior["dependencies"].items():
                if key not in plan and plan.keys() & set(deps):
                    bad("INVALID_SUITE", f"请同时重验关联用例 {key}")
            prior_rows = prior["rows"]
            suite["_previous_dependencies"] = prior["dependencies"]
            suite.setdefault("delivery", prior["delivery"])
        elif original.keys() - plan.keys():
            bad("COVERAGE_MISSING", f"缺失必验项：{sorted(original.keys() - plan.keys())}")
        compare = {x["id"]: _case_plan_hash(x, True) for x in suite["cases"]} if legacy else plan
        changed = sorted(x for x in original.keys() & plan.keys()
                         if original[x] is not None and original[x] != compare[x])
        if changed:
            prior_status = {r.get("case_id"): r.get("result") for r in prior.get("rows", []) if isinstance(r, dict)}
            prior_assertions = prior.get("assertion_plan") or {}
            suite_fix_reason = suite.get("fixture_fix_reason")
            disallowed = []
            for cid in changed:
                reason = case_by_id[cid].get("fixture_fix_reason") or suite_fix_reason
                can_fix = (
                    not suite.get("incremental")
                    and prior_status.get(cid) == "failed"
                    and cid in prior_assertions
                    and prior_assertions[cid] == assertion_plan[cid]
                    and isinstance(reason, str) and reason.strip()
                )
                if can_fix:
                    fixture_fixes[cid] = reason.strip()
                else:
                    disallowed.append(cid)
            if disallowed:
                bad("PLAN_CHANGED", f"用例 {disallowed} 的依赖、请求或断言变化，恢复原计划或重新确认后升版全量重验")
        plan = {**original, **plan}
        assertion_plan = {**(prior.get("assertion_plan") or {}), **assertion_plan}
        fixture_fixes = {**(prior.get("fixture_fixes") or {}), **fixture_fixes}
    suite.update(_pending=prior["pending"], _owners=prior["owners"], _prior_sha=digest,
                 _previous_cleanup_raw=prior["history"], _contracts=prior["contracts"])
    return plan, assertion_plan, fixture_fixes, prior_rows


def _validate_fresh_run(suite: schemas.SuiteSpec, path: Path, revision, plan: dict[str, str], *, dry_run: bool) -> None:
    if path.exists() and b"verification_run: " in path.read_bytes().partition(b"---" + bytes([10]) + b"#")[0][:1024]:
        bad("INVALID_REPORT", "缺少结构化验收记录，禁止回退旧报告")
    if path.exists() and not suite.get("incremental"):
        preserve_previous_revision(path, suite, dry_run=dry_run)
    if suite.get("incremental"):
        bad("INVALID_REPORT", "缺少可复用的请求和配置摘要，请全量重验")
    if path.exists() and suite.get("task_id"):
        # 旧版没有请求摘要，按原报告中所有必验编号全量迁移。
        old = path.read_text(encoding="utf8")
        if f"requirement_revision: {revision}" in old.splitlines()[:5]:
            body = old.partition(chr(10) + "## 测试结果" + chr(10))[2]
            business = body.partition(chr(10) + "## 清理结果" + chr(10))[0]
            ids = {line.split(" ", 1)[0].removeprefix("<details><summary>")
                   for line in business.splitlines() if line.startswith("<details><summary>")}
            if ids - plan.keys():
                bad("COVERAGE_MISSING", "迁移旧报告须覆盖已有业务用例")


def _freeze_cleanup_contracts(suite: schemas.SuiteSpec, prior: dict | None, revision) -> dict[str, str]:
    # 预先登记核销契约，避免同版本重跑时临时更换计数含义。
    frozen = dict(prior.get("cleanup_plan", {})) if prior and prior["revision"] == revision else {}
    for item in suite.get("cleanup", []):
        if "resolves_cleanup" in item:
            continue
        key = item["id"]
        contract = item.get("cleanup_contract")
        if contract and key in frozen and frozen[key] != evidence.digest(contract):
            bad("PLAN_CHANGED", "清理契约变化须重新确认")
        if contract:
            frozen[key] = evidence.digest(contract)
        elif key in frozen and any(item.get(x) for x in ("run_if_passed", "run_if_extracted")):
            bad("PLAN_CHANGED", "创建关联的清理不能移除原回查契约")
    return frozen


def prepare_run(
    root: Path,
    suite: schemas.SuiteSpec,
    path: Path,
    *,
    dry_run: bool = False,
) -> list[schemas.HttpCaseRow]:
    """验收范围按版本冻结。无任务编号的临时套件不得作为正式交付凭证。"""
    task = suite.get("task_id") or path.stem
    revision = suite.get("requirement_revision")
    has_writes = any(is_write_case(c) for c in suite["cases"])
    if has_writes and suite.get("task_id"):
        allowed = evidence.task_side_effects(root, task)
        if allowed is not None and "db_write" not in allowed:
            bad("AUTHORIZATION_SCOPE_VIOLATION", "当前任务未授权写入测试数据")
    prior = evidence.load(root, task)
    suite["_deletions"] = dict((prior or {}).get("deletions", {}))
    binding = evidence.binding(root, task)
    if binding and suite["report"] != f".lxl-skills/deliveries/{task}.md":
        bad("INVALID_REPORT", f"活跃开发任务 report 须为 .lxl-skills/deliveries/{task}.md；只读探测请用 service_verify 顶层 cases 配 include_body=true")
    target = evidence.digest([suite["config_source"], suite["base_url"]])
    config_sha = evidence.config_digest(root, suite["config_source"])
    environment = evidence.digest([suite.get("environment_id"), suite.get("_service_context"), suite.get("noproxy")])

    plan = {x["id"]: _case_plan_hash(x) for x in suite["cases"]}
    assertion_plan = {x["id"]: _case_assertion_hash(x) for x in suite["cases"]}
    case_by_id = {x["id"]: x for x in suite["cases"]}
    fixture_fixes: dict[str, str] = {}
    prior_rows: list[schemas.HttpCaseRow] = []
    if suite.get("incremental") and (not suite.get("task_id") or not revision):
        bad("INVALID_REPORT", "增量重验须指定任务和需求版本")
    if prior:
        plan, assertion_plan, fixture_fixes, prior_rows = _reconcile_prior_run(
            suite, path, prior, task, revision, target, config_sha, environment,
            binding, plan, assertion_plan, case_by_id, dry_run=dry_run,
        )
    else:
        _validate_fresh_run(suite, path, revision, plan, dry_run=dry_run)
    frozen = _freeze_cleanup_contracts(suite, prior, revision)
    suite["_fixture_fixes"] = fixture_fixes
    suite["_run"] = dict(schema=1, task=task, revision=revision, run=uuid.uuid4().hex,
                         config_source=suite["config_source"], config_sha256=config_sha, environment=environment,
                         cleanup_plan=frozen, service_required=suite.get("_nested_service") is True,
                         has_writes=has_writes or bool(suite.get("incremental") and prior and prior.get("has_writes")),
                         parent=prior["run"] if prior else None, target=target, binding=binding,
                         report=suite["report"], plan=plan, assertion_plan=assertion_plan,
                         fixture_fixes=fixture_fixes)
    return prior_rows


def check_run(
    root: Path,
    suite: schemas.SuiteSpec,
    report_path: Path,
    *,
    dry_run: bool = False,
) -> list[schemas.HttpCaseRow]:
    if not isinstance(suite.get("delivery", ""), str):
        bad("INVALID_SUITE", "delivery 必须是 Markdown 文本")
    suite.pop("_previous_dependencies", None)
    suite.pop("_previous_cleanup_raw", None)
    suite.pop("_runtime_secrets", None)
    suite.pop("_fixture_fixes", None)
    suite["_contracts"] = {}
    suite.pop("_verified_prior", None)
    try:
        previous = prepare_run(root, suite, report_path, dry_run=dry_run)
        if suite.get("auth") is not None and not ENV_TEMPLATE.search(suite["auth"]["url"]):
            validate_auth_host(suite["auth"]["url"], suite["base_url"])
        validate_rechecks(suite)
    except SuiteError as exc:
        if "_verified_prior" in suite:
            exc.recovery = suite["_verified_prior"]
        raise
    return previous


def _execute_locked(root, suite, report_path, marker, details, export_suite, diagnostics, started, prepared):
    previous = check_run(root, suite, report_path)
    validated = time.perf_counter() if diagnostics else None
    executable = curl_executable()
    prefetched_auth = None
    if suite.get("auth") is not None:
        auth_budget = suite.get("batch_timeout_seconds", 300)
        prefetched_auth = run_auth(executable, suite, time.monotonic() + auth_budget)
    # 标记不包含请求内容；成功写入新结论后才清除，强杀或磁盘故障时拒绝沿用旧通过证据。
    with marker.open("x", encoding="utf8") as stream:
        json.dump(dict(pid=os.getpid(), task=suite["_run"]["task"], report=suite["report"],
                       run=suite["_run"]["run"], phase="executing", cleanup=[x["id"] for x in suite.get("cleanup", [])],
                       cases=[case["id"] for case in suite["cases"]]), stream)
    results, cleanup_results = run_suite(executable, suite, prefetched_auth=prefetched_auth)
    # 只记录编号和结论，崩溃恢复不依赖旧成功报告，也不落盘原始请求。
    with marker.open("a", encoding="utf8") as stream:
        stream.write(chr(10) + json.dumps(dict(phase="reporting", results={row["case_id"]: row["result"]
                                                           for row in results + cleanup_results})))
    executed = time.perf_counter() if diagnostics else None
    # 同编号以重验为准，未重跑的失败项仍须计入整体结论。
    merged = {row["case_id"]: row for row in previous}
    merged.update((row["case_id"], row) for row in results)
    report, totals = markdown_report(suite, list(merged.values()), cleanup_results)
    reported = time.perf_counter() if diagnostics else None
    # 嵌套服务模式暂存报告草稿于结构化 evidence，待外层清理与停服确认后一次性单向渲染最终 Markdown。
    report_path.parent.mkdir(parents=True, exist_ok=True)
    raw = report.encode("utf-8")
    raw_sha = hashlib.sha256(raw).hexdigest()
    current = hashlib.sha256(report_path.read_bytes()).hexdigest() if report_path.exists() else None
    if current != suite.get("_prior_sha") or common.link(report_path):
        bad("REPORT_CHANGED", "验收期间报告被修改，已保留中断标记")
    record = suite["_run"]
    if record["config_sha256"] != evidence.config_digest(root, record["config_source"]):
        bad("INVALID_REPORT", "执行期间配置变化，请核实本轮写入后全量重验")
    if record["binding"] != evidence.binding(root, record["task"]):
        bad("STALE_GENERATION", "执行期间检查点发生变化，需核实本轮写入")
    if record["service_required"]:
        record.update(sha256=current, result="pending", service_pending=True,
                      pending_report=report, pending_sha256=raw_sha,
                      external_pending=bool(suite.get("_external_cleanup") and record["has_writes"]))
        evidence.write(root, record)
        marker.unlink()
    else:
        fd, name = tempfile.mkstemp(dir=report_path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
            record.update(sha256=raw_sha, result=totals["result"])
            os.replace(name, report_path)
            evidence.write(root, record)
            marker.unlink()
        finally:
            Path(name).unlink(missing_ok=True)
    written = time.perf_counter() if diagnostics else None
    response = {
        "report": report_path.relative_to(root).as_posix(),
        "report_sha256": raw_sha,
        **totals,
        "cases": [{"id": item["case_id"], "acceptance_id": item.get("acceptance_id"),
                   "result": item["result"], "elapsed_ms": item.get("elapsed_ms"),
                   **({"reason": item["reason"]} if "reason" in item else {})}
                  for item in (results if details else merged.values())
                  if details or item["result"] != "passed"],
    }
    if cleanup_results:
        response["cleanup_cases"] = [
            {"id": item["case_id"], "acceptance_id": item.get("acceptance_id"),
             "result": item["result"], "elapsed_ms": item.get("elapsed_ms"),
             **({"reason": item["reason"]} if "reason" in item else {})}
            for item in cleanup_results
            if details or item["result"] != "passed"
        ]
    if export_suite:
        response["exported_suite"] = None
        if totals["result"] != "passed":
            response["export_skipped"] = "仅在全部通过时导出套件"
        elif suite.get("incremental") and suite_file_path(root, export_suite, "export_suite", True).exists():
            response["export_skipped"] = "增量重验保留原套件，请另存或全量验收"
        elif suite.get("_nested_service"):
            response["_deferred_export"] = sanitized_suite(suite)
        else:
            exported = write_export(root, export_suite, sanitized_suite(suite))
            response["exported_suite"] = exported
            if exported is None:
                response["export_skipped"] = "增量重验保留原套件，请另存或全量验收"
    if diagnostics:
        from collections import Counter
        transport = Counter(row.get("transport", "unavailable") for row in results + cleanup_results)
        response["diagnostics"] = {
            "transport": dict(transport),
            "timing_ms": {
                "preparation": round((prepared - started) * 1000, 3),
                "validation": round((validated - prepared) * 1000, 3),
                "case_execution": round((executed - validated) * 1000, 3),
                "report_generation": round((reported - executed) * 1000, 3),
                "report_write": round((written - reported) * 1000, 3),
                "response_and_export": round((time.perf_counter() - written) * 1000, 3),
                "total": round((time.perf_counter() - started) * 1000, 3),
            }
        }
    return response


def main():
    parser = argparse.ArgumentParser(description="Run an lxl-skills curl suite")
    parser.add_argument("--root", required=True)
    parser.add_argument("--input", required=True)
    parser.add_argument("--strict-exit", action="store_true", help="Exit 1 when executed acceptance fails")
    parser.add_argument("--details", action="store_true", help="返回本轮全部用例摘要")
    parser.add_argument("--diagnostics", action="store_true", help="附加只读阶段耗时，不改变验收判定")
    parser.add_argument("--validate-only", action="store_true", help="仅复用只读预检；不发请求、不落盘，不代表验收通过")
    parser.add_argument("--base-suite", help="合并运行 .lxl-skills/suites/ 下的基础回归套件")
    parser.add_argument("--export-suite", help="全部通过后导出脱敏回归套件到 .lxl-skills/suites/")
    parser.add_argument("--nested-service", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--external-cleanup", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = project_root(args.root)
    payload = load_input(args.input)
    # 拒绝从原始 JSON 伪造嵌套服务与外部清理标记，仅接受 service_verify.py 内部参数。
    if isinstance(payload, dict) and isinstance(payload.get("suite"), dict):
        suite_obj = dict(payload["suite"])
        suite_obj.pop("_external_cleanup", None)
        if args.nested_service:
            suite_obj["_nested_service"] = True
            if args.external_cleanup:
                suite_obj["_external_cleanup"] = True
        else:
            suite_obj.pop("_nested_service", None)
        payload = {**payload, "suite": suite_obj}
    if args.validate_only:
        preflight(root, payload, args.base_suite, args.export_suite)
        return {"result": "validated", "executed": False}
    result = execute(root, payload, details=args.details,
                   base_suite=args.base_suite, export_suite=args.export_suite,
                   diagnostics=args.diagnostics)
    return result


if __name__ == "__main__":
    try:
        result = main()
        print(json.dumps({"ok": True, "result": result}, ensure_ascii=True,
                         separators=(",", ":")))
        if "--strict-exit" in sys.argv[1:] and result.get("result") == "failed":
            raise SystemExit(1)
    except SuiteError as exc:
        error = {"code": exc.code, "message": common.redact_text(str(exc))}
        if getattr(exc, "recovery", None):
            error["recovery"] = common.safe_value(exc.recovery, protocol=True)
        print(json.dumps({"ok": False, "error": error}, ensure_ascii=True, separators=(",", ":")))
        raise SystemExit(2)
    except Exception:
        print(json.dumps({"ok": False, "error": {
            "code": "INTERNAL_ERROR",
            "message": "Unexpected failure; no successful result is reported."}},
            ensure_ascii=True, separators=(",", ":")))
        raise SystemExit(2)
