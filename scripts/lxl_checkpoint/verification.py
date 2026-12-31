"""两种执行器共享的统一业务断言与清理证据读取规则。"""
import json
import math
import re

EXPECTED_KEYS = frozenset({
    "status", "text_contains", "text_not_contains", "empty_body",
    "json_equals", "lists", "lengths", "order", "not_null",
})


def validate_expected(expected, *, case_id="", allow_exit_code=False, on_error=None):
    """统一校验 L1/L2 HTTP 用例的 expected 断言结构。"""
    def fail(message):
        if case_id:
            message = f"cases[{case_id}]: {message}"
        if on_error:
            on_error(message)
        raise ValueError(message)

    allowed = EXPECTED_KEYS | ({"exit_code"} if allow_exit_code else set())
    if not isinstance(expected, dict) or expected.keys() - allowed:
        if not isinstance(expected, dict):
            fail("expected 须为对象")
        unknown = sorted(str(key) for key in expected.keys() - allowed)
        fail(f"expected 含未知断言 {unknown}")
    if "exit_code" in expected and type(expected["exit_code"]) is not int:
        fail("expected.exit_code 须为整数")
    statuses = expected.get("status")
    if not isinstance(statuses, list):
        statuses = [statuses]
    if not statuses or any(type(code) is not int or not 100 <= code <= 599 for code in statuses):
        fail("expected.status 须为 100～599 的整数或非空整数列表")
    texts = expected.get("text_contains", [])
    not_texts = expected.get("text_not_contains", [])
    not_null = expected.get("not_null", [])
    fields = expected.get("json_equals", {})
    lists = expected.get("lists", {})
    lengths = expected.get("lengths", {})
    if (not isinstance(texts, list) or any(not isinstance(t, str) or not t.strip() for t in texts)
            or not isinstance(not_texts, list) or any(not isinstance(t, str) or not t.strip() for t in not_texts)
            or not isinstance(not_null, list) or any(not isinstance(t, str) or not t.strip() for t in not_null)
            or not isinstance(fields, dict) or not isinstance(lists, dict) or not isinstance(lengths, dict)
            or any(not isinstance(key, str) or not key.strip() for key in (*fields, *lists, *lengths))):
        # 成功路径沿用原校验；失败时定位具体字段且不回显原始值。
        for name, value in (("text_contains", texts), ("text_not_contains", not_texts), ("not_null", not_null)):
            if not isinstance(value, list):
                fail(f'expected.{name} 须为数组，元素须为非空字符串；实际类型 {type(value).__name__}；示例 ["ok"]')
            for index, item in enumerate(value):
                if not isinstance(item, str) or not item.strip():
                    fail(f"expected.{name}[{index}] 须为非空字符串；实际类型 {type(item).__name__}")
        for name, value in (("json_equals", fields), ("lists", lists), ("lengths", lengths)):
            if not isinstance(value, dict):
                fail(f"expected.{name} 须为对象；实际类型 {type(value).__name__}")
            if any(not isinstance(key, str) or not key.strip() for key in value):
                fail(f"expected.{name} 的字段路径须为非空字符串")
    for rule in lists.values():
        if (not isinstance(rule, dict) or not rule or rule.keys() - {"count", "all", "unique"}
                or ("count" in rule and (type(rule["count"]) is not int or rule["count"] < 0))
                or ("all" in rule and (not isinstance(rule["all"], dict) or not rule["all"]))
                or ("unique" in rule and (not isinstance(rule["unique"], str) or not rule["unique"].strip()))):
            fail("expected.lists 的列表断言需要有效的 count、all 或 unique")
    for rule in lengths.values():
        if type(rule) is int and rule >= 0:
            continue
        if (not isinstance(rule, dict) or not rule or rule.keys() - {"min", "max"}
                or any(type(v) is not int or v < 0 for v in rule.values())
                or rule.get("min", 0) > rule.get("max", math.inf)):
            fail("expected.lengths 须为非负整数或 min<=max 对象")
    order = expected.get("order")
    if order is not None:
        rules = order if isinstance(order, list) else [order]
        if not rules:
            fail("expected.order 不能为空")
        for rule in rules:
            if (not isinstance(rule, dict) or not isinstance(rule.get("list"), str) or not rule["list"].strip()
                    or not isinstance(rule.get("expected"), list)
                    or ("field" in rule and (not isinstance(rule["field"], str) or not rule["field"].strip()))):
                fail("expected.order 需要 list 路径、expected 数组及可选的 field 字段")
    has_assertions = bool(texts or not_texts or not_null or fields or lists or lengths or order is not None)
    if "empty_body" in expected:
        if expected["empty_body"] is not True or type(expected.get("status")) is not int or has_assertions:
            fail("空响应契约需要明确状态码和 empty_body=true")
    elif not has_assertions:
        fail("expected 缺少业务断言")


def evaluate_expected(expected, status, body, parsed_body=None):
    """统一执行 L1/L2 HTTP 用例的 expected 断言，返回 (checks, errors)。"""
    expected_status = expected.get("status")
    statuses = expected_status if isinstance(expected_status, list) else [expected_status]
    status_ok = status is not None and status in statuses
    checks = [{"name": "HTTP status", "expected": statuses, "actual": status, "passed": status_ok}]
    errors = []
    if not status_ok:
        errors.append(f"状态码不符: got={status} expect={statuses}")
    for value in expected.get("text_contains", []):
        ok = value in body
        checks.append({"name": "response contains", "expected": value, "actual": ok, "passed": ok})
        if not ok:
            errors.append(f"响应未包含: {value}")
    for value in expected.get("text_not_contains", []):
        ok = value not in body
        checks.append({"name": "response not contains", "expected": f"不含 {value}", "actual": not ok, "passed": ok})
        if not ok:
            errors.append(f"响应意外包含: {value}")
    if expected.get("empty_body") is True:
        ok = not body
        checks.append({"name": "响应长度", "expected": 0, "actual": len(body), "passed": ok})
        if not ok:
            errors.append(f"预期空响应体，实际长度={len(body)}")

    need_json = any(expected.get(k) for k in ("json_equals", "lists", "lengths", "order", "not_null"))
    if need_json:
        if parsed_body is not None:
            parse_ok, parsed = parsed_body
        else:
            try:
                parsed = json.loads(body) if body else None
                parse_ok = parsed is not None
            except (ValueError, RecursionError):
                parse_ok, parsed = False, None
        for expr, expected_value in expected.get("json_equals", {}).items():
            found, actual = json_path(parsed, expr) if parse_ok else (False, None)
            ok = found and json_equal(actual, expected_value)
            checks.append({"name": f"JSON {expr}", "expected": expected_value, "actual": actual, "passed": ok})
            if not ok:
                errors.append(f"响应不是有效 JSON，无法校验 {expr}" if not parse_ok else (
                    f"缺少字段 {expr}" if not found else f"字段 {expr} 不符: got={actual!r} expect={expected_value!r}"))
        for path, rule in expected.get("lists", {}).items():
            for check in list_checks(parsed, path, rule):
                checks.append(check)
                if not check["passed"]:
                    errors.append(f"列表 {check['name']} 不符: got={check['actual']!r} expect={check['expected']!r}")
        for expr, rule in expected.get("lengths", {}).items():
            found, actual_val = json_path(parsed, expr) if parse_ok else (False, None)
            if not found or not isinstance(actual_val, (list, dict, str)):
                checks.append({"name": f"length {expr}", "expected": rule, "actual": "缺失或不可测长", "passed": False})
                errors.append(f"字段 {expr} 缺失或不支持长度校验")
                continue
            actual_len = len(actual_val)
            ok = (actual_len == rule) if isinstance(rule, int) else (
                ("min" not in rule or actual_len >= rule["min"]) and ("max" not in rule or actual_len <= rule["max"]))
            checks.append({"name": f"length {expr}", "expected": rule, "actual": actual_len, "passed": ok})
            if not ok:
                errors.append(f"长度 {expr} 不符: got={actual_len} expect={rule}")
        order = expected.get("order")
        if order is not None:
            for rule in (order if isinstance(order, list) else [order]):
                list_key, field_key, expected_seq = rule["list"], rule.get("field"), rule["expected"]
                name = f"order {list_key}({field_key or 'item'})"
                found, arr = json_path(parsed, list_key) if parse_ok else (False, None)
                if not found or not isinstance(arr, list):
                    checks.append({"name": name, "expected": expected_seq, "actual": "缺失或非数组", "passed": False})
                    errors.append(f"顺序校验目标 {list_key} 缺失或非数组")
                    continue
                actual_seq = [json_path(item, field_key)[1] if field_key else item for item in arr]
                ok = json_equal(actual_seq, expected_seq)
                checks.append({"name": name, "expected": expected_seq, "actual": actual_seq, "passed": ok})
                if not ok:
                    errors.append(f"顺序 {list_key}({field_key or 'item'}) 不符: got={actual_seq!r} expect={expected_seq!r}")
        for expr in expected.get("not_null", []):
            found, actual_val = json_path(parsed, expr) if parse_ok else (False, None)
            ok = found and actual_val is not None
            checks.append({"name": f"not_null {expr}", "expected": "非空", "actual": actual_val if found else "缺失", "passed": ok})
            if not ok:
                errors.append(f"字段 {expr} 缺失或为 null")
    return checks, errors


def json_equal(actual, expected):
    """Python 的布尔值等于 0/1；嵌套数组和对象也要按 JSON 类型逐层核对。"""
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(json_equal(actual[k], v) for k, v in expected.items())
    if isinstance(actual, list):
        return len(actual) == len(expected) and all(json_equal(x, y) for x, y in zip(actual, expected))
    return actual == expected


def json_path(value, expression):
    current = value
    for part in expression.split("."):
        if isinstance(current, dict):
            if part not in current:
                return False, None
            current = current[part]
        elif isinstance(current, list):
            try:
                index = int(part)
            except ValueError:
                return False, None
            if not 0 <= index < len(current):
                return False, None
            current = current[index]
        else:
            return False, None
    return True, current


def list_checks(parsed, path, rule):
    """逐条核对筛选和唯一性，失败时只展示首个反例。"""
    _, items = json_path(parsed, path)
    if not isinstance(items, list):
        yield dict(name=path, expected="列表", actual="缺失或类型错误", passed=False)
        return
    if "count" in rule:
        yield dict(name=path, expected=rule["count"], actual=len(items), passed=json_equal(len(items), rule["count"]))
    if not items and rule.get("count") != 0:
        yield dict(name=path, expected="非空", actual=0, passed=False)
        return
    for field, expected in rule.get("all", {}).items():
        for i, item in enumerate(items):
            found, value = json_path(item, field)
            if not found or not json_equal(value, expected):
                yield dict(name=f"{path}.{i}.{field}", expected=expected, actual=value if found else "缺失", passed=False)
                break
        else:
            yield dict(name=f"{path} 全部 {field}", expected=expected, actual=f"匹配 {len(items)} 条", passed=True)
    if "unique" in rule:
        field = rule["unique"]
        seen = set()
        for i, item in enumerate(items):
            _, value = json_path(item, field)
            if not isinstance(value, (str, int, float)) or value in seen:
                yield dict(name=f"{path}.{i}.{field}", expected="唯一标识", actual=value, passed=False)
                break
            seen.add(value)
        else:
            yield dict(name=f"{path}.{field} 去重数", expected=len(items), actual=len(seen), passed=True)


def pending_cleanup(report):
    """新报告按批次编号区分同名清理；旧报告从历次明细恢复，不能只相信总结果。"""
    header, _, body = report.partition("\n---\n")
    entries = [line[17:] for line in header.splitlines() if line.startswith("cleanup_pending: ")]
    if entries:
        ids = json.loads(entries[0])
        if len(entries) != 1 or not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
            raise ValueError("清理记录格式错误")
        return ids
    history = body.partition("\n## 清理结果\n")[2]
    rows = re.findall(r"^<details><summary>(\S+) .* · (failed|skipped)</summary>", history, re.M)
    return [f"legacy-{i}:{key}" for i, (key, _) in enumerate(rows, 1)]


def validate_requirements(rows):
    """显式登记项目必验要求；只核对证据，不猜测或改写项目规则。"""
    from .common import bad
    if not isinstance(rows, list):
        bad("INVALID_REQUIREMENTS", "project_requirements 必须是数组")
    ids = set()
    for row in rows:
        if (not isinstance(row, dict) or any(not isinstance(row.get(k), str) or not row[k].strip()
                for k in ("id", "source", "method")) or "expected" not in row
                or row["id"] in ids):
            bad("INVALID_REQUIREMENTS", "项目要求须有唯一 id、规则 source、method 和 expected")
        ids.add(row["id"])
    return rows


def check_requirements(required, checks):
    from .common import bad
    validate_requirements(required)
    if not isinstance(checks, list) or any(not isinstance(r, dict) for r in checks):
        bad("PROJECT_REQUIREMENT_MISSING", "project_checks 必须是证据数组")
    by_id = {}
    for row in checks:
        key = row.get("id")
        if not isinstance(key, str) or key in by_id:
            bad("INVALID_REQUIREMENTS", "项目必验项证据编号缺失或重复")
        by_id[key] = row
    rendered = []
    for rule in required:
        row = by_id.get(rule["id"], {})
        if (row.get("passed") is not True or row.get("method") != rule["method"]
                or not isinstance(row.get("source"), str) or not row["source"].strip()
                or "actual" not in row or not json_equal(row["actual"], rule["expected"])):
            bad("PROJECT_REQUIREMENT_MISSING", f"项目必验项 {rule['id']} 缺证据、方法不符或实测未达标")
        rendered.append(f"- {rule['id']} · 规则 {rule['source']} · {rule['method']} · "
                        f"预期 {rule['expected']} · 实测 {row['actual']} · 证据 {row['source']}")
    return rendered


def render_case_details(lines, item):
    if "saved" in item:
        lines.extend([item["saved"], ""])
        return
    lines.extend([
        f"<details><summary>{item['case_id']} {item['name']} · {item['result']}</summary>",
        "",
        f"- 验收标准：`{item['acceptance_id']}`",
        f"- 结果：**{item['result']}**",
    ])
    if "pending" in item:
        lines.append(f"- 待核实编号：{item['pending']}")
    if "resolved" in item:
        lines.append(f"- 已核实零残留：{item['resolved']}")
    if item["result"] == "skipped":
        lines.extend([f"- 原因：{item['reason']}", "", "</details>", ""])
        return
    lines.extend([
        f"- 执行方式：`{item.get('mode', '')}`，传输：{item.get('transport', '未确认')}",
        f"- HTTP 状态码：`{item['status'] if item['status'] is not None else '未取得'}`",
        f"- 耗时：{item.get('elapsed_ms', 0)} ms",
        "",
        "请求示例：",
        "",
        "```text",
        item.get("command", ""),
        "```",
    ])
    if item.get("request_body"):
        lines.extend(["", "请求体：", "", "```text", item["request_body"], "```"])
    lines.extend([
        "",
        "返回结果：",
        "",
        "```text",
        item.get("response", ""),
        "```",
        "",
        "断言：",
        "",
    ])
    for check in item.get("checks", []):
        lines.append(
            f"- {check['name']}：预期 `{check['expected']}`，实际 `{check['actual']}`，"
            f"{'通过' if check['passed'] else '失败'}")
    lines.extend(["", "</details>", ""])
