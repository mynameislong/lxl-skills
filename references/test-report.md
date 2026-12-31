# Markdown 测试结果与 HTTP 验收

会话先给结论，再列改动、构建与业务验证、限制和清理结果；关键验证受阻时写明未验证项、原因与恢复条件。L1 会话保留必要证据，L2 与独立测试将明细合并为一份综合报告（`.lxl-skills/deliveries/<taskId>.md`）。

## HTTP 验收

- 两条路径共用用例预检、curl 请求、逐项 expected/actual 断言及明细渲染，均须显式 `id/acceptance_id/name/mode/method/path/expected`、不重复 ID 和 1～300 整数秒 `timeout_seconds`，JSON 请求体显式声明 Content-Type。轻路径保留 `url`（转 base_url+path）和 `timeout` 别名，冲突时报错，不补缺省业务决定；依赖、提取和 HTTP 清理契约走套件路径。每次规范调用加 `--strict-exit`，再查业务通过字段。
- **优先入口**：启停服务验收统一用 `scripts/service_verify.py run --strict-exit --input -`（加 `--profile` 复用未过期画像；`template --mode l1|l2` 取骨架，**禁止通读 `scripts/*.py` 源码**）：
  - **轻路径（`L2-normal` ≤5 个独立用例，不含 `depends_on`/`extract`）**：传顶层 `root`、`task_id`、`cases`（带 `acceptance_id` + `expected`）和外层 `cleanup_cmd`，无需嵌套 `http_suite`；`checkpoint.py finish` 自动衔接缓存并渲染 `## 测试结果`。
  - **重路径（需跨用例 `extract`/`{{case.id}}` 或大批量报告）**：在 `service_verify.py run` 内配置 `http_suite`；服务已在运行时直接调 `python scripts/http_suite.py --root <项目> --strict-exit --input -`。
  - **禁手写临时 HTTP 脚本**：HTTP 接口验收严禁手写 `http_verify.py`/`urllib`/`fetch` 等客户端脚本塞入 `verify_cmd` 替代 `cases` 或 `http_suite`（`verify_cmd` 仅用于非 HTTP 工具或 DB 辅助回查）。
- **核心字段**：`http_suite` 传 `task_id`、`requirement_revision`、`base_url`、`config_source`（支持 `appsettings*.json`/`application*.yml`等常见配置）、`report`、`cases`、`redact`。跨服务鉴权可配顶层 `auth`（`url`/`method`/`headers`/`body`/`extract`，支持 `${ENV:VAR}` 内存读取环境变量不落盘、自动脱敏；默认仅允许回环或与 `base_url` 严格同源，跨外部主机须在环境变量 `LXL_AUTH_ALLOWED_HOSTS` 中配置逗号分隔的精确 `host` 或 `host:port`，禁止 `*` 通配），任意用例和清理可直接引用 `{{auth.<var>}}` 无需写入 `depends_on`。单用例必填 `id`、`acceptance_id`、`name`、`mode`（`read_only`/`write_isolated`/`shared_fixture`/`dependent`）、`method`、`path`、`expected`；有依赖填 `depends_on`。回环默认 `--noproxy *`（`noproxy: false` 可关）。
- **用例规模与预检**：默认上限 30（超限需 `--base-suite` 或 `allow_large_suite: true`）。批跑前预检代表性请求；只读预检回看响应配顶层 `cases` 的 `"include_body": true`，勿用正式 `task_id` 走 `http_suite` 探测；JSON `body` 须显式 `Content-Type`。独立套件配置排查可选 `python scripts/http_suite.py --root <项目> --input <配置> --validate-only`，复用只读预检，不请求、不落盘，返回 `validated` 不代表验收通过；正常 run 已预检，无需多跑一次。
- **预算与嵌套规则**：`suite.batch_timeout_seconds` 默认 300s，嵌套 `http_suite.timeout` 至少 `batch_timeout_seconds + min(30, batch_timeout_seconds) + 15`。只读并发、写入/依赖串行，连续 3 次 curl 6/7 停发。嵌套报告外层清理后单向渲染；服务内置查询 POST 标 `mode=read_only`，用 `setup_cmd`/`verify_cmd` 声明 `data_writes`，有写必配 `cleanup_cmd`（末行输出 `{"remaining":0}`；退出码仅以残留归零判定，严禁混入业务断言失败导致 `pending` 连锁阻塞）。

```markdown
---
artifact: test_report
task_id: <taskId>
requirement_revision: <版本>
http_status_required: true
result: passed|failed
passed: <数量>
failed: <数量>
skipped: <数量>
---
# 测试结果
任务、需求版本、时间、环境、配置路径、启动与运行证据、通过/失败/未验证数及影响

## 用例编号和功能
- 稳定验收编号（如 AC-01）、前置数据来源、脱敏请求/响应、预期与实际逐项对比、结论与依据
```

## 业务断言与增量重验

- **按变更选最小矩阵**：新增/编辑字段核实写后查询回显、未传字段、显式空值、已确认长度边界和旧能力；筛选变更核实命中、子串（仅需求要求时）、不命中及原有分页排序。按适用项合并用例，不固定凑数量；不得为满足测试擅自改变空值、长度或匹配语义。`template --mode l2 --scenario write-read` 附矩阵说明。
- **项目必验项**：逐项完成 `state.project_requirements`，证据随 `finish.project_checks` 提交，格式见[检查点协议](templates.md)。Swagger、LSP 等指定方法缺失时标未验证并报告阻塞；只构建成功不能替代。

- **统一 `expected` 契约**：`expected.status` 必填（100～599 整数或非空列表）；除 `{"status":204,"empty_body":true}` 外，须至少一项非空业务断言。`text_contains`、`text_not_contains`、`not_null` 均须为数组且元素是非空字符串，如 `{"status":200,"text_contains":["订单号"],"text_not_contains":["失败"],"not_null":["data.id"]}`，禁止传单个字符串。`json_equals`、`lists`、`lengths` 为字段路径映射对象；`lists` 如 `{"data.items":{"count":2,"all":{"status":"approved"},"unique":"id"}}`，空列表写 `count:0`；另支持 `order`。
- **增量与跨版本重验**：增量重验设 `suite.incremental=true` 与上轮 `suite.report_sha256`，提交受影响用例及 `depends_on` 上下游，合并已有清理与不可删除残留记录；默认仅列失败/跳过项，`--details` 列全量摘要。若仅修正上轮 `failed` 用例的测试请求输入且未改动 `expected` 断言，可为该用例提供 `fixture_fix_reason` 在同版本全量重跑（报告自动记录修正留痕）；改动断言或已通过用例仍触发 `PLAN_CHANGED`。变更标准或新需求版本须用新版本号 + 上轮摘要全量重验（保留 `<taskId>.r<旧版本>.md`），不可复用旧版通过结论。
- **套件沉淀**：`--export-suite .lxl-skills/suites/<模块>.json` 在全量通过后原子导出脱敏用例；`--base-suite` 合并历史回归套件。

## 清理记录

- **目录与预检**：`run.root` 固定项目根；`cwd` 是服务工作目录。相对目录以 root 解析；显式 `cwd` 优先，未指定时 .NET DLL 采用 DLL 目录。`setup_cwd`/`verify_cwd`/`cleanup_cwd` 缺省用 root。启服前只静态检查目录、常见入口和辅助脚本，不运行清理命令试探路径；复合 shell 命令只检查明确目录，优先数组命令。
- **敏感配置**：查看用 `parse-config`（支持一次重复传多个 `--key` 合并读取）；临时 Python 验证脚本复用 `lxl_checkpoint.configuration.read_jsonc(path)`，仅在进程内使用原值。通过 `run.secret_config_files` 登记实际需要的 JSONC 配置相对路径，使无标签回显也能脱敏；不扫描其他配置。原始凭据禁止写入 JSON 参数、脚本、日志或报告。断言使用原值，仅展示脱敏。

  ```python
  import sys
  sys.path.insert(0, "<技能目录>/scripts")
  from lxl_checkpoint.configuration import read_jsonc
  config = read_jsonc("<已核实配置绝对路径>")
  # 仅在本进程把配置原值传给数据库驱动；禁止打印 config 或把凭据回传宿主。
  ```

- **服务轮次**：关联开发检查点或批测任务的每次 `run` 记录独立编号、输入摘要、目录、失败及清理结果，预检失败也留痕；补救填写 `retry_note`。执行结果绑定启动前的检查点，期间发生变化则须重验。`finish`/`finish-test` 将摘要并入最终 Markdown 后，按锁内服务缓存的登记清单清理临时证据，画像、经验及 deliveries 下报告保留。无检查点且无批测的 L1 保持免状态，轮次信息随会话输出留存。
- **外部副作用范围**：调用会写其他服务、消息或远程库时，顶层 `cleanup_scope` 按 `id`/`target` 登记实际目标。`cleanup_cmd` 末行的 `scopes` 数组逐项回传同一 `id`/`target`、整数 `remaining:0` 和实际回查结果出处 `source`。内部以 `target_sha256` 核对归属，展示与缓存中的 `target` 脱敏，不用脱敏文本替代原目标。每轮重新核实，历史目标省略后仍待核实；本地 remaining=0 不能替代外部回查。目标归属不明或无清理权限时保留阻塞，不能自动扩大删除范围。工具只能核对显式登记的范围及命令回传，未声明外部副作用应注明未验证。

```json
// run 顶层声明
{"cleanup_scope":[{"id":"remote-check","target":"远程点检/本任务唯一前缀"}]}
// cleanup_cmd 末行输出（remaining 仅代表命令回查范围）
{"remaining":0,"scopes":[{"id":"remote-check","target":"远程点检/本任务唯一前缀","remaining":0,"source":"实际回查结果出处"}]}
```

- **写用例与清理绑定**：写用例须 `extract` 本次记录 ID，在顶层 `cleanup` 中用 `run_if_extracted` 或 `run_if_passed` 关联（`{{caseId.varName}}`，命中 `extract_secret`/敏感名/认证头自动脱敏），即使中间断言失败仍按序执行清理；并绑定 `cleanup_contract`（默认 GET `{"verify_path":"/items?name={id}","count_path":"remaining"}`，列表用 `list_path`；POST-RPC 追加 `"verify_method":"POST","verify_body":{...}`）。无 HTTP 物理删除接口时，外层 `service_verify.py` 配 `cleanup_cmd`（末行输出 `{"remaining":0}`）即可托管嵌套写用例清理。
- **互斥与中断现场**：同任务批测/交付互斥；发现 `.lxl-skills/deliveries/.suite-*.running` 时先核实执行器已退出、核对目标与残留，经授权清理并归档标记后再全量验收，禁止移动活动锁或直接签发旧报告。
- **待核实残留核销**：清理失败或归属未确认时进入 `cleanup_pending`（跨增量/全量/版本保留）。核清后提交最新 `suite.report_sha256`，在 `cleanup` 中用只读回查关联 `"resolves_cleanup":"<编号>"` 与 `"residual_check":{"owner":"<标识>","count_path":"remaining"}`（或 `list_path`）断言数量为 0；获准重试无请求体 DELETE 时填 `retry_cleanup` 后仍须独立回查。
- **收尾核验**：报告须累计本轮及历次重验的测试数据清理与不可删除残留，分别记录进程、子进程、监听端口（`check-ports` 核实 IPv4/IPv6 回环 TCP，`unknown` 不视为已释放）和临时文件状态。

## 独立 HTTP 验收

仅适用于无开发检查点的独立 `/lxl-skills test` 任务：全量 `result=passed` 且清理完成后执行 `python scripts/checkpoint.py finish-test --root <项目> --task-id <taskId>`（stdin 传 `requirement_revision`、`report_sha256` 及清理字段）。**L2 开发任务（含 L2-high 独立 Verifier）严禁调用 `finish-test`，统一由主 Agent 调 `checkpoint.py finish` 收尾。**
