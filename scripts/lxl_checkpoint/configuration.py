# Shared JSONC configuration reader. Raw values stay inside the calling process.
import json
from pathlib import Path
from . import common


def read_jsonc(path):
    """供验证脚本在进程内读取；禁止直接打印返回值。"""
    value = json.loads(strip_jsonc(Path(path).read_text(encoding="utf-8-sig")))
    common.register_secrets(value)
    return value


def mask_value(value, key=""):
    if key and any(hint in key.lower() for hint in common.SENSITIVE_KEY_HINTS):
        return "***"
    if isinstance(value, dict):
        return {k: mask_value(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_value(v, key) for v in value]
    return common.redact_text(value) if isinstance(value, str) else value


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


