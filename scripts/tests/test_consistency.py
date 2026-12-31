"""跨入口契约回归。角色与发布记录均为合成夹具，不是四宿主实跑证据。"""
import base64
import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
CP = ROOT / "scripts/checkpoint.py"


def cli(script, args, payload=None, code=0):
    proc = subprocess.run([sys.executable, "-B", str(script), *args],
        input=json.dumps(payload or {}, ensure_ascii=False).encode("utf-8"), capture_output=True)
    result = json.loads(proc.stdout)
    assert proc.returncode == code, (proc.returncode, result, proc.stderr)
    return result


def cp(root, op, payload=None, task="contract", code=0):
    return cli(CP, [op, "--root", str(root), "--task-id", task], payload, code)


def state():
    return dict(task_id="contract", route="L2", review_risk="normal", verification_goal="artifact",
        authorization_scope=dict(files=["a.txt"]), authorization_text="按已确认方案实施",
        confirmation=dict(plan_source="fixture-message#plan", decisions=[], ddl=dict(mode="none")))


def test_confirmation_contracts():
    from lxl_checkpoint import common, interaction
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        original = state()
        missing = copy.deepcopy(original)
        del missing["confirmation"]
        payload = dict(state=missing, evidence=dict(requirement_reviewing="已核对"))
        assert cp(root, "start", payload, code=2)["error"]["code"] == "CONFIRMATION_REQUIRED"
        pending = copy.deepcopy(original)
        pending["confirmation"]["decisions"] = [dict(id="copy", status="pending")]
        payload["state"] = pending
        assert cp(root, "start", payload, code=2)["error"]["code"] == "UNRESOLVED_DECISION"
        assert not (root / ".lxl-skills/state/contract.md").exists()
        pending["confirmation"]["decisions"][0].update(status="confirmed", value="留空", source="fixture-message#copy")
        start = cp(root, "start", payload)["result"]
        assert start["confirmation"] == pending["confirmation"] and start["evidence_version"] == 3
        wait = cp(root, "transition", dict(expected_generation=start["generation"], next_status="awaiting_confirmation",
            evidence=dict(completed_stage="implementing", result="needs_confirmation", summary="范围变化")))["result"]
        renewed = dict(requirement_revision=2, authorization_text="扩大文件范围",
            authorization_scope=dict(files=["a.txt", "b.txt"]))
        request = dict(expected_generation=wait["generation"], next_status="requirement_reviewing", changes=renewed,
            evidence=dict(completed_stage="awaiting_confirmation", result="confirmed", summary="新方案已确认"))
        assert cp(root, "transition", request, code=2)["error"]["code"] == "CONFIRMATION_REQUIRED"
        renewed["confirmation"] = dict(plan_source="fixture-message-2#plan", decisions=[], ddl=dict(mode="none"))
        current = cp(root, "transition", request)["result"]
        assert current["requirement_revision"] == 2
        header = json.loads((root / ".lxl-skills/state/contract.md").read_text(encoding="utf-8").split("---")[1])
        assert header["stage_evidence"][-1]["prior_authorization"]["confirmation"] == pending["confirmation"]
        # An old checkpoint still resumes under its original contract.
        header["evidence_version"] = 2
        del header["confirmation"]
        (root / ".lxl-skills/state/contract.md").write_text("---\n" + json.dumps(header) + "\n---\n", encoding="utf-8")
        assert cp(root, "status")["result"]["evidence_version"] == 2
    data = state()
    data["confirmation"]["ddl"] = dict(mode="execute", source="fixture-message#ddl",
        target=dict(server="fixture-only", database="fixture-db"))
    for kind in ("scope", "source", "target"):
        changed = copy.deepcopy(data)
        if kind != "scope":
            changed["authorization_scope"]["side_effects"] = ["ddl"]
        if kind == "source":
            changed["confirmation"]["ddl"]["source"] = changed["confirmation"]["plan_source"]
        if kind == "target":
            del changed["confirmation"]["ddl"]["target"]["database"]
        try:
            interaction.validate_confirmation(changed, ready=True)
        except common.StateError:
            pass
        else:
            raise AssertionError(kind)
    data["authorization_scope"]["side_effects"] = ["ddl"]
    interaction.validate_confirmation(data, ready=True)
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        reused = copy.deepcopy(data)
        reused["confirmation"]["plan_source"] = " msg#1"
        reused["confirmation"]["ddl"]["source"] = "msg#1 "
        payload = dict(state=reused, evidence=dict(requirement_reviewing="核对"))
        assert cp(root, "start", payload, code=2)["error"]["code"] == "DDL_AUTHORIZATION_REQUIRED"
        reused["confirmation"]["ddl"]["source"] = "msg#2"
        assert cp(root, "start", payload)["result"]["status"] == "implementing"
    data["confirmation"]["ddl"]["mode"] = "manual"
    data["authorization_scope"]["side_effects"] = ["build"]
    interaction.validate_confirmation(data, ready=True)

    # 从仅交付脚本升级为代执行，再切换目标，分别核对授权来源和历史方案。
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        current = cp(root, "start", dict(state=data, evidence=dict(requirement_reviewing="核对")))["result"]
        for revision, database in ((2, "fixture-db"), (3, "other-db"), (4, "other-db")):
            wait = cp(root, "transition", dict(expected_generation=current["generation"], next_status="awaiting_confirmation",
                evidence=dict(completed_stage="implementing", result="needs_confirmation", summary="实施范围变化")))["result"]
            confirmation = copy.deepcopy(current["confirmation"])
            confirmation["plan_source"] = f"r{revision}#plan"
            ddl = confirmation["ddl"]
            ddl["mode"] = "execute"
            ddl["target"]["database"] = database
            request = dict(expected_generation=wait["generation"], next_status="requirement_reviewing",
                changes=dict(requirement_revision=revision, authorization_text="确认新方案", confirmation=confirmation,
                             authorization_scope=dict(files=["a.txt"], side_effects=["ddl"])),
                evidence=dict(completed_stage="awaiting_confirmation", result="confirmed", summary="重新授权"))
            if revision < 4:
                assert cp(root, "transition", request, code=2)["error"]["code"] == "DDL_AUTHORIZATION_REQUIRED"
                ddl["source"] = f"r{revision}#ddl"
            else:
                # 未变的 DDL 选择可以沿用；完整方案不能复用隔代答复。
                expanded = copy.deepcopy(request)
                expanded["changes"]["authorization_scope"] = dict(files=["a.txt", "b.txt"])
                for source in ("r2#plan", "r3#ddl", " r2#ddl ", "fixture-message#ddl"):
                    expanded["changes"]["confirmation"] = dict(plan_source=source, decisions=[], ddl=dict(mode="none"))
                    assert cp(root, "transition", expanded, code=2)["error"]["code"] == "CONFIRMATION_REQUIRED"
                ddl["source"] = "r2#ddl"
                assert cp(root, "transition", request, code=2)["error"]["code"] == "DDL_AUTHORIZATION_REQUIRED"
                ddl["source"] = "r3#ddl"
            reviewed = cp(root, "transition", request)["result"]
            current = cp(root, "transition", dict(expected_generation=reviewed["generation"], next_status="implementing",
                evidence=dict(completed_stage="requirement_reviewing", result="passed", summary="核对")))["result"]
            assert current["confirmation"] == confirmation


def test_independent_execution_receipts():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        data = state()
        data["review_risk"] = "high"
        start = cp(root, "start", dict(state=data, evidence=dict(requirement_reviewing="核对")))["result"]
        (root / "a.txt").write_text("updated", encoding="utf-8")
        checked = cp(root, "check")["result"]
        digest = checked["current_manifest_sha256"]
        assert digest != checked["manifest_sha256"] == start["manifest_sha256"]
        execution = dict(agent_id="fixture-reviewer", task_id="fixture-review-task", status="completed", result="passed",
            summary="synthetic completed result", requirement_revision=1, manifest_sha256=digest)
        review = dict(result="passed", summary="审查", quality="passed", basis=["a.txt"], review_mode="independent",
            executor=execution["agent_id"], source="fixture-review-result")
        request = dict(expected_generation=start["generation"], test_code_changed=False, evidence=dict(
            implementing=dict(result="passed", summary="文件已改", build=dict(not_applicable="纯文本")), reviewing=review))
        assert cp(root, "review", request, code=2)["error"]["code"] == "INVALID_EVIDENCE"
        for patch in (dict(status="running"), dict(requirement_revision=2), dict(manifest_sha256=checked["manifest_sha256"])):
            review["execution"] = dict(execution, **patch)
            assert cp(root, "review", request, code=2)["error"]["code"] == "INVALID_EVIDENCE"
        review.update(review_mode="role_isolated", approval="fixture-user allows this review")
        assert cp(root, "review", request, code=2)["error"]["code"] == "INVALID_EVIDENCE"
        review.update(review_mode="independent", execution=execution)
        result = cp(root, "review", request)["result"]
        assert result["manifest_sha256"] == cp(root, "check")["result"]["current_manifest_sha256"] == digest
        verify = dict(result="passed", summary="核对输出", review_mode="independent", executor="fixture-verifier",
            source="fixture-verify-result", execution=dict(execution, agent_id="fixture-verifier"))
        finish = dict(expected_generation=result["generation"], evidence=dict(verifying=verify), cleanup="passed",
            processes="none", ports=[], report="synthetic artifact comparison")
        assert cp(root, "finish", finish, code=2)["error"]["code"] == "INVALID_EVIDENCE"
        verify["execution"]["task_id"] = " " + execution["task_id"] + " "
        assert cp(root, "finish", finish, code=2)["error"]["code"] == "INVALID_EVIDENCE"
        verify["execution"]["task_id"] = "fixture-verify-task"
        completed = cp(root, "finish", finish)["result"]
        assert completed["status"] == "completed"
        report = Path(completed["report"]).read_text(encoding="utf-8")
        assert all(value in report for value in ("fixture-review-task", "fixture-verify-task", digest, "fixture-message#plan"))

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        start = cp(root, "start", dict(state=data, evidence=dict(requirement_reviewing="核对")))["result"]
        (root / "a.txt").write_text("updated", encoding="utf-8")
        approval = dict(stage="reviewing", requirement_revision=1, source="reply#review")
        review = dict(result="passed", summary="审查", quality="passed", basis=["a.txt"],
                      review_mode="role_isolated", approval="仅同意审查降级", approval_record=approval)
        request["expected_generation"] = start["generation"]
        request["evidence"]["reviewing"] = review
        result = cp(root, "review", request)["result"]
        verify = dict(result="passed", summary="验收", review_mode="role_isolated", approval=review["approval"],
                      approval_record=dict(approval, stage="verifying"))
        finish.update(expected_generation=result["generation"], evidence=dict(verifying=verify))
        assert cp(root, "finish", finish, code=2)["error"]["code"] == "INVALID_EVIDENCE"
        assert cp(root, "status")["result"]["status"] == "verifying"
        assert not (root / ".lxl-skills/deliveries/contract.md").exists()
        verify["approval"] = "同意本阶段验收降级"
        verify["approval_record"]["source"] = "reply#verify"
        assert cp(root, "finish", finish)["result"]["status"] == "completed"


def test_native_question_card_parity():
    from lxl_checkpoint.interaction import parse_reply

    # 读取随技能安装的两套原生示例。同一点击位置应表达相同决定，不能在转为字符串时丢掉说明。
    rules = (ROOT / "references/questions.md").read_text(encoding="utf-8")
    cards = [json.loads(block.split("```", 1)[0])["questions"] for block in rules.split("```json\n")[1:]]
    structured, inline = cards
    assert 2 <= len(structured) == len(inline) <= 3
    assert len({q["header"] for q in structured}) == len(structured)
    numbered = []
    for index, (question, compact) in enumerate(zip(structured, inline), 1):
        assert question["multiSelect"] is False and question["question"] == compact["title"]
        assert compact["title"].startswith("🟡 【lxl-skills】" if index == 1 else "🟡 ")
        assert compact["title"].count("【lxl-skills】") == (1 if index == 1 else 0)
        options = question["options"]
        labels = [option["label"] for option in options]
        assert 2 <= len(set(labels)) == len(options) <= 3
        assert compact["options"] == [o["label"] + "\n" + o["description"] for o in options]
        letters = list("ABC"[:len(options)])
        recommended = None
        for letter, option in zip(letters, options):
            marked = option["label"].startswith("🟢")
            assert marked == option["label"].endswith("（推荐）")
            if marked:
                assert letter == "A"
                recommended = letter
            parts = [part.partition("：") for part in option["description"].split("｜")]
            assert [key for key, _, _ in parts] == (
                ["理由", "影响", "例"] if marked else ["影响", "例"])
            assert all(value.strip() for _, _, value in parts)
        numbered.append(dict(id=str(index), options=letters, recommended=recommended))
    assert len(numbered[0]["options"]) == 3
    answer = parse_reply(dict(questions=numbered, reply="1C"))
    assert answer["selections"] == {"1": "C"} and not answer["complete"]
    assert answer["pending"] == [row["id"] for row in numbered[1:]]


def test_reply_cli_and_real_powershell_utf8():
    questions = [dict(id=str(i), options=["A", "B"], recommended="A") for i in range(1, 4)]
    for reply, selected in (("3B", {"3": "B"}), ("3B，其余按推荐", {"1": "A", "2": "A", "3": "B"}),
            ("全部按推荐", {"1": "A", "2": "A", "3": "A"}), ("", {}), ("同意", {}),
            ("3A 3B", {}), ("全部按推荐，反对", {})):
        result = cli(CP, ["reply"], dict(questions=questions, reply=reply))["result"]
        assert result["selections"] == selected and result["complete"] == (len(selected) == 3), result
    # 快捷语只覆盖本次展示且有推荐的题。题号来自当前卡，不能假定推荐总在 A。
    four = [*questions, dict(id="4", options=["A", "B"], recommended="B")]
    for reply, selected, pending in (
            ("4A，其余按推荐", {"1": "A", "2": "A", "3": "A", "4": "A"}, []),
            ("4B", {"4": "B"}, ["1", "2", "3"])):
        result = cli(CP, ["reply"], dict(questions=four, reply=reply))["result"]
        assert result["selections"] == selected and result["pending"] == pending
        assert result["authorization"] == "decisions_only"
    batch = [dict(id="2", options=["A", "B"]), four[-1]]
    result = cli(CP, ["reply"], dict(questions=batch, reply="全部按推荐"))["result"]
    assert result["selections"] == {"4": "B"} and result["pending"] == ["2"] and not result["complete"]
    result = cli(CP, ["reply"], dict(questions=batch, reply="3B，其余按推荐"))["result"]
    assert not result["recognized"] and not result["selections"] and result["pending"] == ["2", "4"]
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        payload = dict(state=state(), evidence=dict(requirement_reviewing="中文原样保留"))
        path = root / "input.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8-sig")
        result = cli(CP, ["start", "--root", str(root), "--input", str(path)])["result"]
        assert result["confirmation"]["plan_source"] == payload["state"]["confirmation"]["plan_source"]
        assert "按已确认方案实施" in (root / ".lxl-skills/state/contract.md").read_text(encoding="utf-8")
    if os.name != "nt":
        return
    payload = json.dumps(dict(questions=questions, reply="全部按推荐"), ensure_ascii=False).replace("'", "''")
    command = f"'{payload}' | & '{sys.executable}' '{CP}' reply"
    for prefix, expected in (("$OutputEncoding = New-Object System.Text.ASCIIEncoding; ", False),
            ("$OutputEncoding = [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false); ", True)):
        encoded = base64.b64encode((prefix + command).encode("utf-16-le")).decode("ascii")
        proc = subprocess.run(["powershell.exe", "-NoProfile", "-EncodedCommand", encoded], capture_output=True)
        assert proc.returncode == 0, proc.stderr
        result = json.loads(proc.stdout)["result"]
        assert result["recognized"] is expected and result["complete"] is expected, result


def test_shared_http_contract_and_evidence():
    import http_suite as http
    import service_verify as service
    from lxl_checkpoint import common, delivery, evidence, verification
    from unittest.mock import patch
    workflow = (ROOT / "workflows/l1-lite.md").read_text(encoding="utf-8")
    example = json.loads(workflow.split("```json", 1)[1].split("```", 1)[0])
    service.normalize_case(example["cases"][0])
    case = dict(id="echo", acceptance_id="AC-01", name="回显", mode="read_only", method="POST", path="/echo",
        headers={"Content-Type": "application/json"}, body={"value": "中文"},
        expected=dict(status=200, json_equals={"value": "中文"}))
    bad_cases = [dict(case, mode="unknown"), dict(case, timeout_seconds=True), dict(case, timeout_seconds=0),
        dict(case, timeout_seconds=.5), dict(case, headers={}), dict(case, method="DELETE"), dict(case, select="value")]
    for key in ("name", "id", "acceptance_id", "mode"):
        missing = dict(case)
        del missing[key]
        bad_cases.append(missing)
    for invalid in bad_cases:
        for validate, error in ((lambda x: (http.validate_case(x, set()), http.validate_request(x)), http.SuiteError),
                (service.normalize_case, service.VerifyError)):
            try:
                validate(invalid)
            except error as exc:
                assert exc.code == "INVALID_CASE", exc
            else:
                raise AssertionError(invalid)
    token = "fixture-credential-987654"
    heads = []
    requests = []
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *args):
            pass
        def do_HEAD(self):
            size = self.headers.get("Content-Length")
            heads.append((size, self.rfile.read(int(size or 0))))
            self.send_response(200)
            self.send_header("Content-Length", self.path[1:])
            self.end_headers()
        def do_GET(self):
            requests.append(self.path)
            body = json.dumps(dict(access_token=token, remaining=0, id="business123", case_id="order123", result="private-marker",
                                   mode="read_data", transport="curl_data")).encode()
            self.send_response(404 if self.path in ("/items?q=[1-2]", "/items?q=1") else 200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_POST(self):
            requests.append(self.path)
            body = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        light = service._run_case(case, base)
        heavy = http.run_case(http.curl_executable(), dict(base_url=base), case, time.monotonic()+15)
        assert light["passed"] and heavy["result"] == "passed" and light["checks"] == heavy["checks"]
        lines = []
        verification.render_case_details(lines, light)
        assert "预期" in "".join(lines) and "实际" in "".join(lines) and light["transport"] == "curl"
        for body, length in ((None, 2), ("", 0), ("abc", 0), ("abc", 2)):
            heads.clear()
            head = dict(id="head", acceptance_id="AC-HEAD", name="空正文", mode="read_only", method="HEAD",
                        path=f"/{length}", body=body, timeout_seconds=3, expected=dict(status=200, empty_body=True))
            if body and length:
                head["headers"] = {"Connection": "keep-alive", "Authorization": "Bearer head-fixture"}
            for row in (service._run_case(head, base), http.run_case(http.curl_executable(), dict(base_url=base),
                                                                    head, time.monotonic() + 5)):
                assert row["result"] == "passed" and row["status"] == 200 and row["exit_code"] == 0, row
                assert row["response"] == ""
                assert "head-fixture" not in row["command"] and "keep-alive" not in row["command"]
            assert heads == [(None if body is None else str(len(body)), (body or "").encode())] * 2, heads
        query = dict(id="case123", acceptance_id="AC-123", name="查询", mode="read_only", method="GET",
                     path="/", select=["id", "case_id", "result", "mode", "transport"], expected=dict(status=200, not_null=["access_token"],
                     json_equals={"access_token": token}))
        for path in ("/items?q=[1-2]", "/items?filters[0]=ok", "/items?q={a,b}"):
            requests.clear()
            row = service._run_case(dict(query, path=path, expected=dict(status=200, text_contains=["business"])), base)
            assert requests == [path], requests
            assert row["passed"] == (path != "/items?q=[1-2]")
        requests.clear()
        alias = dict(query, base_url=base + "/api/", path="/items?q=1", url=base + "/api/items?q=1")
        assert service._run_case(alias, "http://127.0.0.1:1")["passed"] and requests == ["/api/items?q=1"]
        for conflict in (dict(query, url=base + "/", base_url="http://127.0.0.1:1"),
                         dict(alias, url=base + "/api/items?q=2"), dict(alias, base_url=base + "/wrong")):
            try:
                service.normalize_case(conflict)
            except service.VerifyError as exc:
                assert exc.code == "INVALID_CASE"
            else:
                raise AssertionError("冲突地址通过预检")
        with patch.object(common, "RUNTIME_SECRETS", {"123", "read", "curl"}):
            passed = service._run_case(query, base, ["private-marker"])
            assert passed["passed"] and passed["id"] == passed["case_id"] == "case123"
            assert passed["acceptance_id"] == "AC-123"
            assert passed["selected"] == {"id": "business***", "case_id": "order***", "result": "***",
                                          "mode": "***_data", "transport": "***_data"}
            # run 在写入缓存前会对整份结果再次脱敏。
            record = common.safe_value(dict(cases=[passed], passed=True), protocol=True)
            assert record["cases"][0]["mode"] == "read_only" and record["cases"][0]["transport"] == "curl"
            delivery.coverage(dict(evidence_version=3, verification_goal="business", acceptance_ids=["AC-123"]),
                              dict(service_verify=record), None)
        wrong = dict(query, expected=dict(status=200, json_equals={"access_token": "wrong-credential"}))
        mismatch = service._run_case(wrong, base)
        assert not mismatch["passed"] and mismatch["errors"]
        assert token not in json.dumps([passed, mismatch]) and "wrong-credential" not in json.dumps(mismatch)

        # 回显服务同时核验：请求原值到达、断言比较原值、展示副本不保留明文。
        credential = "fixture.key-private-tail"
        payload = dict(value=credential, credential={"value": "nested-demo"}, password=816253,
                       access_token=["array-demo"], items=None, public="keep")
        echo = dict(case, headers={**case["headers"], "Authorization": "Bearer " + credential}, body=payload,
                    select=["credential.value", "access_token.0", "value", "public"],
                    expected=dict(status=200, json_equals=payload))
        order = dict(list="items", field="access_token", expected=["order-demo"])
        invalid_order = dict(echo, expected=dict(status=200, order=order, json_equals={"value": "mismatch"}))
        long_body = dict(filler="x" * 8140, access_token="boundary-demo" + "z" * 120, pad="y" * 500, last="end")
        large = dict(case, id="large", body=long_body, expected=dict(status=200, json_equals={"last": "end"}))
        markers = ("-private-tail", "nested-demo", "816253", "array-demo", "boundary-demo", "order-demo")
        with patch.object(common, "RUNTIME_SECRETS", {"fixture.key"}):
            for example, ok in ((echo, True), (large, True), (invalid_order, False)):
                light = service._run_case(example, base)
                heavy = http.run_case(http.curl_executable(), dict(base_url=base), example, time.monotonic()+15)
                assert light["passed"] is ok and (heavy["result"] == "passed") is ok
                assert light["checks"] == heavy["checks"]
                visible = json.dumps([light, heavy])
                assert all(marker not in visible for marker in markers)
                if ok:
                    record["cases"].append(light)
                if example is echo:
                    assert light["selected"] == {"credential.value": "***", "access_token.0": "***",
                                                 "value": "***", "public": "keep"}
                elif example is large:
                    assert "响应已节选" in light["response"] and "end" not in light["response"]
                else:
                    assert any("order items(access_token)" in e for e in light["errors"])
        # 提取别名不能抹去敏感路径；依赖用例仍需收到原值。
        source = dict(echo, extract={"ref": "credential.value"})
        dependent = dict(case, id="next", depends_on=[source["id"]],
                         body={"value": "{{echo.ref}}"}, expected=dict(status=200, json_equals={"value": "nested-demo"}))
        chained = dict(base_url=base, cases=[source, dependent])
        http.validate_plan(chained)
        rows, _ = http.run_suite(http.curl_executable(), chained)
        assert all(row["result"] == "passed" for row in rows) and "nested-demo" not in json.dumps(rows)
        text = dict(echo, body=(credential * 4).ljust(8203, "x") + credential, expected=dict(status=200, text_contains=["xxx"]))
        shortened = service._run_case(text, base, ["fixture.key"])
        assert shortened["passed"] and "-private" not in shortened["response"]
        raw = json.dumps(payload)
        for check in ("text_contains", "text_not_contains"):
            row = service._run_case(dict(echo, body=raw, expected={"status": 200, check: [raw]}), base)
            assert row["passed"] is (check == "text_contains") and all(m not in json.dumps(row) for m in markers)
        numeric = dict(case, body={"value": 816253}, select=["value"], headers={**case["headers"], "Authorization": "Bearer 816253"},
                       expected=dict(status=200, json_equals={"value": 0}))
        row = service._run_case(numeric, base)
        assert not row["passed"] and row["selected"]["value"] == "***" and "816253" not in json.dumps(row)
        escaped = dict(case, body=r'{"ok":1,"comment":"\ud800"}', expected=dict(status=200, json_equals={"ok": 1}))
        row = service._run_case(escaped, base)
        assert row["passed"] and row["response"].encode("utf-8")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            evidence.save_service(root, "contract", record, expected_binding=None)
            cached = evidence.load_service(root, "contract")["result"]["cases"]
            report = delivery._render_service_cases(cached)
            assert "<summary>case123 查询 · passed</summary>" in report
            assert "执行方式：`read_only`，传输：curl" in report
            stored = json.dumps(cached) + report
            assert all(marker not in stored for marker in (*markers, token))
            assert "not_null access_token" in report and "非空" in report
            (root / "appsettings.json").write_text("{}", encoding="utf-8")
            marker = "fixture-omit-key-733"
            masked = dict(case, body={"data": {marker: 1}, "credential": 816253}, select=["data", "data." + marker],
                          expected=dict(status=200, not_null=["data"], text_contains=['"credential":816253'],
                                        text_not_contains=['"credential":234567']))
            visible = service._run_case(masked, base, [marker])
            assert visible["passed"] and marker not in json.dumps(visible)
            spec = dict(task_id="mask", requirement_revision=1, base_url=base, config_source="appsettings.json",
                        report=".lxl-skills/deliveries/mask.md", redact=[marker], cases=[masked])
            assert http.execute(root, dict(suite=spec))["result"] == "passed"
            for output in (json.dumps(visible), json.dumps(evidence.load(root, "mask")),
                           (root / spec["report"]).read_text(encoding="utf8")):
                assert all(secret not in output for secret in (marker, "816253", "234567")), output
            protocol = dict(task_id="protocol", requirement_revision=1, base_url=base, config_source="appsettings.json",
                            report=".lxl-skills/deliveries/protocol.md", redact=["read", "curl", "123", "private-marker"],
                            cases=[dict(query, name="order123 late-demo"), case],
                            cleanup=[dict(query, id="clean123", acceptance_id="CL-123", name="late-demo")])
            for incremental in (False, True):
                if incremental:
                    protocol.update(incremental=True, cases=[case], cleanup=[], report_sha256=result["report_sha256"])
                    protocol["redact"].append("late-demo")
                result = cli(ROOT / "scripts/http_suite.py", ["--root", str(root), "--input", "-", "--strict-exit"],
                             dict(suite=protocol))["result"]
                assert result["passed"] == 2
                stored = evidence.load(root, "protocol")
                main, _, history = (root / protocol["report"]).read_text(encoding="utf8").partition("## 清理结果")
                for rendered, cid, ac in ((main, "case123", "AC-123"), (stored["rows"][0]["saved"], "case123", "AC-123"),
                                          (history, "clean123", "CL-123"), (stored["history"], "clean123", "CL-123")):
                    assert f"<summary>{cid} " in rendered and ac in rendered
                    assert "执行方式：`read_only`，传输：curl" in rendered
                    assert all(value not in rendered for value in ("order123", "read_data", "curl_data", "private-marker", token))
                    assert ("late-demo" in rendered) is not incremental
            # 清理计划也要在首个请求前拒绝无效 select，不能产生虚假的待核实记录。
            clean = dict(query, id="clean123", path="/item/42", expected=dict(status=200, json_equals={"remaining": 1}))
            pending = dict(spec, task_id="pending", report=".lxl-skills/deliveries/pending.md",
                           redact=protocol["redact"], cases=[query], cleanup=[dict(clean, select=[1])])
            args = ["--root", str(root), "--input", "-", "--strict-exit"]
            requests.clear()
            for flags in (["--validate-only"], []):
                error = cli(ROOT / "scripts/http_suite.py", args + flags, dict(suite=pending), code=2)["error"]
                assert error["code"] == "INVALID_CASE" and not requests
            assert not (root / pending["report"]).exists() and evidence.load(root, "pending") is None
            key = "initial:clean123"
            resolve = dict(clean, id="verify123", resolves_cleanup=key, residual_check=dict(owner="42", count_path="remaining"),
                           expected=dict(status=200, json_equals={"remaining": 0}))
            for cleanup, unresolved in (([clean], True), ([], True), ([resolve], False), ([], False)):
                pending["cleanup"] = cleanup
                result = cli(ROOT / "scripts/http_suite.py", args, dict(suite=pending), code=int(unresolved))["result"]
                assert result.get("cleanup_pending", []) == ([key] if unresolved else [])
                history = evidence.load(root, "pending")["history"]
                assert history in (root / pending["report"]).read_text(encoding="utf8")
                assert "待核实编号：" + key in history
                assert ("已核实零残留：" + key in history) == (not unresolved)
                assert history.count("执行方式：`read_only`，传输：curl") == (1 if unresolved else 2)
                assert "business123" not in history
                pending.update(incremental=True, report_sha256=result["report_sha256"])
            suite = dict(base_url=base, config_source="appsettings.json", report=".lxl-skills/deliveries/strict.md",
                cases=[dict(case, expected=dict(status=200, json_equals={"value": "wrong"}))])
            failed = cli(ROOT / "scripts/http_suite.py", ["--root", str(root), "--input", "-", "--strict-exit"],
                dict(suite=suite), code=1)
            assert failed["ok"] and failed["result"]["result"] == "failed"
            sentinel = root / "must-not-start"
            spec = dict(cwd=str(root), cmd=[sys.executable, "-c", f"open({str(sentinel)!r},'w').close()"],
                ports=[server.server_port], base_url=base, cases=[case, case])
            assert cli(ROOT / "scripts/service_verify.py", ["run", "--input", "-", "--strict-exit"],
                spec, code=2)["error"]["code"] == "INVALID_CASE"
            requests.clear()
            template = "{{create.id}}"
            path = "/items?order=" + template
            url_case = dict(query, url=base + path)
            del url_case["path"]
            for invalid in (dict(query, path=path), url_case, dict(query, headers={"X-Order": template}),
                            dict(case, body={"items": [{"id": template}]})):
                error = cli(ROOT / "scripts/service_verify.py", ["run", "--input", "-", "--strict-exit"],
                            dict(spec, cases=[invalid]), code=2)["error"]
                assert error["code"] == "INVALID_CASE" and "http_suite" in error["message"], error
            assert not requests
            assert not sentinel.exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    assert not thread.is_alive()


def test_explicit_dotnet_runtime_contract():
    from unittest.mock import patch
    import service_verify as service
    with patch.dict(os.environ, dict(ASPNETCORE_ENVIRONMENT="fixture-asp", DOTNET_ENVIRONMENT="fixture-dot")):
        for cmd, options in ((["dotnet", "run"], {}), (["AppHost.exe", "run"], dict(runtime="dotnet"))):
            env, selected = service._service_environment(cmd, options)
            assert cmd == (["dotnet", "run", "--no-launch-profile"] if not options else ["AppHost.exe", "run"])
            assert not selected and all(key not in env for key in service.DOTNET_ENV_KEYS)
            aux = service._python_env(selected)
            assert all(key not in aux for key in service.DOTNET_ENV_KEYS)
        for cmd, options in ((["powershell.exe", "-Command", "dotnet run"], {}),
                (["cmd.exe", "/c", "dotnet run"], dict(runtime="other")), (["AppHost.exe"], {}),
                (["dotnet", "run"], dict(runtime="other"))):
            try:
                service._service_environment(cmd, options)
            except service.VerifyError as exc:
                assert exc.code == "INVALID_INPUT"
            else:
                raise AssertionError(cmd)
        if os.name == "nt":
            with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, PATH=temp):
                host = Path(temp) / "ExampleHost.exe"
                host.touch()
                for entry in ("ExampleHost", "ExampleHost.exe", str(host.with_suffix("")), str(host)):
                    try:
                        service._service_environment([entry], {})
                    except service.VerifyError as exc:
                        assert exc.code == "INVALID_INPUT", exc
                    else:
                        raise AssertionError(entry)
                    env, selected = service._service_environment([entry], dict(runtime="dotnet"))
                    assert selected == {} and all(key not in env for key in service.DOTNET_ENV_KEYS)
                    env, selected = service._service_environment([entry], dict(runtime="other"))
                    assert selected is None and env["DOTNET_ENVIRONMENT"] == "fixture-dot"


def test_release_record_gate():
    import release_check
    record = release_check.template(ROOT)
    assert not release_check.validate(ROOT, record)["ready"]
    with tempfile.TemporaryDirectory() as temp:
        trace = Path(temp).resolve() / "synthetic-trace.txt"
        trace.write_text("Synthetic schema fixture, not an actual host run", encoding="utf-8")
        # This tests the record validator only. It is never exported as a host acceptance record.
        for host in record["hosts"].values():
            host.update(client_version="fixture", provider="fixture", mode="fixture", tools=["fixture-tool"])
            for run in host["scenarios"].values():
                run.update(status="passed", sources=[dict(path=str(trace), sha256=release_check.file_digest(trace))], events=["fixture-event"])
                run["checks"] = dict.fromkeys(run["checks"], True)
        result = release_check.validate(ROOT, record)
        assert result["ready"] and result["evidence_check_only"]
        target = record["hosts"]["codex_desktop"]["scenarios"]["clarification"]
        for key in ("card_matches_tools", "independent_grouping", "single_skill_label", "option_details"):
            assert target["checks"].pop(key) is True, key
            missing = release_check.validate(ROOT, record)
            assert not missing["ready"] and len(missing["issues"]) == 1 and "clarification" in missing["issues"][0]
            target["checks"][key] = True
        target["kind"] = "fixture"
        assert not release_check.validate(ROOT, record)["ready"]
        target["kind"] = "host_run"
        trace.write_text("changed", encoding="utf-8")
        assert not release_check.validate(ROOT, record)["ready"]


def test_installer_single_codex_entry():
    import shutil
    bash = shutil.which("bash")
    if os.name == "nt":
        git = shutil.which("git")
        bash = Path(git).parent.parent / "bin/bash.exe" if git else None
    if bash and Path(bash).is_file():
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            source = root / "source"
            (source / "scripts").mkdir(parents=True)
            (source / "agents").mkdir()
            (source / "scripts/package.txt").write_text("SKILL.md\nagents/openai.yaml\nscripts/package.txt\n", encoding="utf-8")
            shutil.copyfile(ROOT / "agents/openai.yaml", source / "agents/openai.yaml")
            skill = source / "SKILL.md"
            skill.write_text('---\nname: lxl-skills\ndescription: fixture\nmetadata:\n  version: "1.0"\n---\n', encoding="utf-8")
            # Git Bash 默认转交 PowerShell。只在临时副本内执行原生 Bash 分支。
            script = (ROOT / "scripts/install.sh").read_text(encoding="utf-8")
            script = script.replace("if command -v cygpath >/dev/null 2>&1; then", "if false; then")
            (source / "scripts/install.sh").write_text(script, encoding="utf-8", newline="\n")
            alternate = root / ".agents/skills"
            alias = root / ".codex/skills"
            alias.parent.mkdir()
            alternate.mkdir(parents=True)
            if os.name == "nt":
                subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                    "New-Item -ItemType Junction -Path .codex/skills -Target (Resolve-Path .agents/skills) | Out-Null"],
                    cwd=root, check=True)
            else:
                alias.symlink_to(alternate, target_is_directory=True)
            assert alias.samefile(alternate)
            selected = 'export HOME="$PWD" CLAUDE_CONFIG_DIR="$PWD/claude" CODEX_HOME="$PWD/primary"\n' \
                       'exec bash source/scripts/install.sh "$@"'
            def run_bash(*args, code=0):
                proc = subprocess.run([str(bash), "-c", selected, "bash", *args], cwd=root, capture_output=True)
                assert proc.returncode == code, (args, proc.stdout, proc.stderr)
                return proc.stdout

            # 两个旧目录指向同一位置。迁移只备份一次，且保留旧内容。
            old_skill = skill.read_bytes()
            run_bash("--sync", "claude/skills", ".agents/skills")
            skill.write_bytes(old_skill + b"updated\n")
            run_bash(code=1)
            assert not (root / "primary/skills/lxl-skills").exists()
            assert "卸载并备份".encode() in run_bash("--sync", "--dry-run")
            assert (alternate / "lxl-skills/SKILL.md").read_bytes() == old_skill
            run_bash("--sync")
            primary = root / "primary/skills/lxl-skills"
            assert (primary / "SKILL.md").read_bytes() == skill.read_bytes()
            assert not (alternate / "lxl-skills").exists() and not (alias / "lxl-skills").exists()
            backups = root / ".agents/skills.lxl-skills-backups"
            assert [p.read_bytes() for p in backups.glob("*/previous/SKILL.md")] == [old_skill]
            assert run_bash("--sync").count(b"codex | ") == 1
            assert run_bash("--doctor").count(b"codex | ") == 1
            run_bash("--sync", "", ".agents/skills", code=1)
            assert not (alternate / "lxl-skills").exists()
            shutil.copytree(primary, alternate / "lxl-skills")
            assert "多余入口".encode() in run_bash("--doctor", code=1)
            run_bash("--sync")
            assert not (alternate / "lxl-skills").exists()
            for args, platform in ((["--doctor", "claude/skills"], b"claude"),
                                   (["--sync", "--dry-run", "", "primary/skills"], b"codex"),
                                   (["--prune-backups", "--dry-run", "claude/skills"], b"claude"),
                                   (["--uninstall", "", "primary/skills"], b"codex")):
                output = run_bash(*args)
                assert [line.split(b" | ")[0] for line in output.splitlines() if b" | " in line] == [platform], output
            assert not (root / "primary/skills/lxl-skills").exists()
            assert (root / "claude/skills/lxl-skills/SKILL.md").is_file()
            foreign = alternate / "lxl-skills/SKILL.md"
            foreign.parent.mkdir()
            foreign.write_bytes(b"not managed")
            run_bash("--sync", code=1)
            assert foreign.read_bytes() == b"not managed" and not primary.exists()
            # 同平台别名仍只同步一次；跨平台共用目录必须在预检时拒绝，不能等第二次取锁。
            (root / ".gemini/config/skills").mkdir(parents=True)
            for source_dir, shared_dir in (("claude", ".agents"), ("primary", ".gemini/config"),
                                           ("primary", ".gemini/config/skills/lxl-skills/project"),
                                           ("primary", ".gemini/config/skills.lxl-skills-backups/project")):
                conflict = selected.replace(f"$PWD/{source_dir}", f"$PWD/{shared_dir}")
                for args in (["--doctor"], ["--sync", "--dry-run"], ["--sync"]):
                    proc = subprocess.run([str(bash), "-c", conflict, "bash", *args], cwd=root, capture_output=True)
                    assert proc.returncode == 1 and "独立".encode() in proc.stderr, (proc.stdout, proc.stderr)
            assert not (root / ".gemini/config/skills.lxl-skills-backups").exists()
            assert not list(root.rglob("install.lock"))
    if os.name != "nt":
        return
    import release_check
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        source = root / "source"
        for name in (ROOT / "scripts/package.txt").read_text(encoding="utf-8").splitlines():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, path)
        ps = (ROOT / "scripts/install.ps1").read_text(encoding="utf-8-sig")
        def quote(value):
            return "'" + str(value).replace("'", "''") + "'"
        primary, alternate, antigravity = (root / name / "skills" for name in (".agents", ".codex", ".gemini/config"))
        ps = ps.replace("$HOME", quote(root))
        script = root / "fixture-install.ps1"
        script.write_text(ps, encoding="utf-8-sig")
        env = dict(os.environ, CLAUDE_CONFIG_DIR=str(root / "claude"))
        env.pop("CODEX_HOME", None)
        alternate.mkdir(parents=True)
        antigravity.mkdir(parents=True)
        proc = subprocess.run(["powershell.exe", "-NoProfile", "-Command", "New-Item -ItemType Junction -Path "
            + quote(alternate / "lxl-skills") + " -Target " + quote(source) + " | Out-Null"], capture_output=True)
        assert proc.returncode == 0, proc.stderr
        def install(*args, code=0):
            proc = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
                "-Source", str(source), *args], env=env, capture_output=True)
            assert proc.returncode == code, (proc.stdout, proc.stderr)
            return proc.stdout
        install(code=1)
        assert not primary.exists()
        assert "卸载并备份".encode() in install("-Sync", "-DryRun")
        assert (alternate / "lxl-skills").resolve() == source
        install("-Sync")
        backups = Path(str(alternate) + ".lxl-skills-backups")
        assert not (alternate / "lxl-skills").exists()
        assert [p.resolve() for p in backups.glob("*/previous")] == [source]
        targets = [root / "claude/skills/lxl-skills", primary / "lxl-skills", antigravity / "lxl-skills"]
        for target in targets:
            assert target.resolve() == target and (target / ".lxl-skills-install").is_file()
            assert release_check.release_digest(target) == release_check.release_digest(source)
        assert install("-Doctor").count(b"codex | ") == 1
        install("-Sync", "-CodexDir", str(alternate), code=1)
        assert not (alternate / "lxl-skills").exists()
        # 两份内容完全一致也算重复。预检和显式单平台操作不得移走其他目录。
        duplicate = alternate / "lxl-skills"
        shutil.copytree(targets[1], duplicate)
        assert "多余入口".encode() in install("-Doctor", code=1)
        install("-Sync", "-ClaudeDir", str(targets[0].parent))
        assert "卸载并备份".encode() in install("-Sync", "-DryRun")
        assert (duplicate / "SKILL.md").is_file()
        install("-Sync")
        assert not duplicate.exists() and len(list(backups.glob("*/previous"))) == 2
        assert install("-Sync").count(b"codex | ") == 1 and not duplicate.exists()
        assert install("-Doctor").count(b"codex | ") == 1
        for flag, directory in (("-ClaudeDir", targets[0].parent), ("-CodexDir", primary), ("-AntigravityDir", antigravity)):
            output = install("-Doctor", flag, str(directory))
            assert output.count(b" | ") == 2 and flag[1:-3].lower().encode() + b" | " in output, output
        install("-Sync", "-DryRun", "-CodexDir", "", code=1)
        custom = root / "custom/skills"
        for op in ("-Sync", "-Uninstall", "-PruneBackups"):
            preview = install(op, "-DryRun", "-AntigravityDir", str(custom))
            assert preview.count(b" | ") == 2 and b"antigravity | " in preview, preview
        install("-Sync", "-AntigravityDir", str(custom))
        assert (custom / "lxl-skills/.lxl-skills-install").is_file()
        install("-Uninstall", "-AntigravityDir", str(custom))
        assert not (custom / "lxl-skills").exists()
        assert all((target / ".lxl-skills-install").is_file() for target in targets)
        # 备用入口的历史备份不能包含其他活动目录，检查与入口顺序无关。
        nested = Path(str(alternate) + ".lxl-skills-backups") / "20260101T120000Z-00000000/previous/project/skills"
        nested.mkdir(parents=True)
        marker = nested / "keep.txt"
        marker.write_text("keep", encoding="utf8")
        for first, second in ((nested, alternate), (alternate, nested)):
            for op in ("-Sync", "-PruneBackups"):
                install(op, "-DryRun", "-ClaudeDir", str(first), "-CodexDir", str(second), code=1)
        assert marker.read_text(encoding="utf8") == "keep" and not list(root.rglob("install.lock"))
        name = "references/questions.md"
        original = (source / name).read_bytes()
        (source / name).write_bytes(original + b"\nsource changed\n")
        assert all((target / name).read_bytes() == original for target in targets)
        (source / name).write_bytes(original)
        (targets[1] / name).write_bytes(original + b"\nprimary drift\n")
        install("-Doctor", code=1)
        (targets[1] / name).write_bytes(original)
        install("-Doctor")
        duplicate.mkdir()
        (duplicate / "SKILL.md").write_bytes(b"not managed")
        install("-Sync", code=1)
        assert (duplicate / "SKILL.md").read_bytes() == b"not managed"
        assert (targets[1] / name).read_bytes() == original and not list(root.rglob("install.lock"))
        dev = root / "dev-skills"
        install("-DevLink", "-ClaudeDir", str(root / "claude/skills"), "-CodexDir", str(dev))
        assert (dev / "lxl-skills").resolve() == source
        install("-Doctor", "-DevLink", "-ClaudeDir", str(root / "claude/skills"), "-CodexDir", str(dev))


TESTS = [
    test_confirmation_contracts,
    test_independent_execution_receipts,
    test_native_question_card_parity,
    test_reply_cli_and_real_powershell_utf8,
    test_shared_http_contract_and_evidence,
    test_explicit_dotnet_runtime_contract,
    test_release_record_gate,
    test_installer_single_codex_entry,
]
