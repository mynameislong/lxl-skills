"""两种执行器共享的业务断言与清理证据读取规则。"""
import json
import re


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
