"""提问答复与实施授权契约；不替代宿主对真实用户答复的核实。"""
import re

from .common import bad


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def validate_confirmation(data, *, ready=False):
    value = data.get("confirmation")
    if not isinstance(value, dict) or not nonempty(value.get("plan_source")):
        bad("CONFIRMATION_REQUIRED", "须记录完整方案的实际答复来源 confirmation.plan_source")
    decisions = value.get("decisions")
    if not isinstance(decisions, list):
        bad("CONFIRMATION_REQUIRED", "须逐项记录 decisions；无未决业务项时可为空列表")
    seen = set()
    for row in decisions:
        if not isinstance(row, dict) or not nonempty(row.get("id")) or row["id"] in seen:
            bad("INVALID_CONFIRMATION", "业务决定须有唯一 id")
        seen.add(row["id"])
        status = row.get("status")
        if status not in ("confirmed", "evidenced", "pending"):
            bad("INVALID_CONFIRMATION", "决定状态仅支持 confirmed、evidenced、pending")
        if status != "pending" and not all(nonempty(row.get(k)) for k in ("value", "source")):
            bad("INVALID_CONFIRMATION", "已确认或证据唯一确定的决定须给出 value 和真实 source")
        if ready and status == "pending":
            bad("UNRESOLVED_DECISION", f"业务决定 {row['id']} 尚未确认")
    ddl = value.get("ddl")
    if not isinstance(ddl, dict) or ddl.get("mode") not in ("none", "manual", "execute"):
        bad("INVALID_CONFIRMATION", "须单列 ddl.mode：none、manual 或 execute")
    allowed = "ddl" in data.get("authorization_scope", {}).get("side_effects", [])
    if allowed != (ddl["mode"] == "execute"):
        bad("DDL_AUTHORIZATION_MISMATCH", "仅 ddl.mode=execute 可授权 ddl 副作用，二者须一致")
    if ddl["mode"] != "none":
        target = ddl.get("target")
        if (not isinstance(target, dict) or set(target) != {"server", "database"}
                or not all(nonempty(target[k]) for k in target) or not nonempty(ddl.get("source"))):
            bad("DDL_AUTHORIZATION_REQUIRED", "DDL 选择须记录答复来源及脱敏的唯一 server、database")
        if ddl["mode"] == "execute" and ddl["source"].strip() == value["plan_source"].strip():
            bad("DDL_AUTHORIZATION_REQUIRED", "DDL 代执行须有单独选择的答复引用，可用同条消息的不同题号")
    return value


def parse_reply(request):
    """只解析明确的题号选项与推荐快捷语，未知自然语言留给当前会话确认。"""
    questions, reply = request.get("questions"), request.get("reply")
    if not isinstance(questions, list) or not questions or not isinstance(reply, str):
        bad("INVALID_INPUT", "reply 需要 questions 列表和 reply 文本")
    choices, recommended = {}, {}
    for row in questions:
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                or not re.fullmatch(r"[1-9][0-9]*", row["id"]) or row["id"] in choices):
            bad("INVALID_INPUT", "题号须为唯一正整数字符串")
        options = row.get("options")
        if (not isinstance(options, list) or len(options) < 2
                or any(not isinstance(x, str) or not re.fullmatch(r"[A-Z]", x) for x in options)
                or len(set(options)) != len(options)):
            bad("INVALID_INPUT", "options 须为不重复的大写单字母列表")
        choices[row["id"]] = options
        if row.get("recommended") is not None:
            if row["recommended"] not in options:
                bad("INVALID_INPUT", "推荐项须属于本题选项")
            recommended[row["id"]] = row["recommended"]
    selections, use_recommended, recognized = {}, False, True
    for token in filter(None, re.split(r"[\s,，;；、]+", reply.strip())):
        if token in ("全部按推荐", "其余按推荐"):
            use_recommended = True
            continue
        match = re.fullmatch(r"([1-9][0-9]*)[:：=]?([A-Za-z])", token)
        if not match and len(choices) == 1 and re.fullmatch(r"[A-Za-z]", token):
            key, option = next(iter(choices)), token.upper()
        elif match:
            key, option = match[1], match[2].upper()
        else:
            recognized = False
            break
        if key not in choices or option not in choices[key] or (key in selections and selections[key] != option):
            recognized = False
            break
        selections[key] = option
    if not reply.strip():
        recognized = False
    if not recognized:
        selections = {}
    elif use_recommended:
        selections = {**recommended, **selections}
    pending = [key for key in choices if key not in selections]
    return {"recognized": recognized, "selections": selections, "pending": pending,
            "complete": not pending, "authorization": "decisions_only"}
