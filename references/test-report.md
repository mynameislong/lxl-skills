# Markdown 测试结果

会话先给结论，再列改动、构建与业务验证、限制和清理结果。关键验证受阻时明确未验证项、原因与恢复条件。L1 会话保留必要证据，L2 与独立测试把明细合并到一份综合报告并给出路径。

## HTTP 验收

需要启停服务并生成 L2 交付报告时，优先在 `scripts/service_verify.py run --input -` 中配置 `http_suite` 字段一站式闭环（`service_verify.py template --mode l2` 可取模板）；目标服务已在运行时可直接执行 `python scripts/http_suite.py --root <项目> --input -` 从标准输入读取 `{"suite":{...}}`。填写 `task_id`、`requirement_revision`、`base_url`、`config_source`、`report`（`.lxl-skills/deliveries/<taskId>.md`）、`cases` 和 `redact`（需脱敏的值），可用 `delivery` 传入开发、审查、修复和清理摘要。超过 8192 字符的响应展示节选，完整正文用于断言。若用例依赖动态 ID 且需穿插数据库核对，优先用 `service_verify.py` 的 `setup_cmd`/`verify_cmd`/`cleanup_cmd` 一次执行并输出逐项证据，避免逐用例落盘 JSON 和串行多轮 `curl`。

至少 3 个 API 用例优先使用 `scripts/http_suite.py` 一次批跑。1～2 个独立请求可直接用已授权的 curl。独立只读用例并发，写入、共享夹具及依赖用例串行。禁止逐用例写文件再逐条执行，**禁止通读 `scripts/*.py` 源码猜字段**（统一用 `service_verify.py template --mode l2` 获取最小骨架）。按必验项确定用例，15～25 个仅作参考，同类 400 参数校验选代表性反例，避免把几十个用例串在同一条长 `depends_on` 链上；`http_suite.py` 默认拦截超过 30 个的新编排用例（大型回归请用 `--base-suite`，确需压测或超规批测时显式传 `allow_large_suite: true`）。

批量执行前先预检一个代表性请求（写接口验收须含 JSON 写请求预检），核对方法、路径、编码、认证和显式请求头。JSON 对象/数组 `body` 须显式设置 `Content-Type`（如 `application/json`，缺失会在 `validate_suite` 阶段被直接拦截）。读取型预检失败时先修正测试输入，写请求可能已生效时先查询实际状态，不能直接重跑或把请求格式错误判定为业务失败。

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
任务、需求版本、时间、环境、适用的 appsettings.json 相对路径、目标核对及差异
启动命令与运行证据、通过/失败/未验证数及影响

写后查询用 `service_verify.py template --mode l2 --scenario write-read` 生成骨架。按已确认的业务补齐场景和断言。即使用固定编号查询，也要在查询上声明 `depends_on`。顶层轻量 cases 不支持依赖或提取。预检报错时可从 `error.recovery` 获取已核对的上轮版本和报告摘要。修正计划仍须遵守版本和授权规则。

嵌套执行中报告暂存于结构化 `.lxl-skills/evidence/`，待外层清理与端口释放确认后一次性单向渲染最终 Markdown 报告。接口结论保留在内层 result，最终以外层 passed 和报告为准。外层清理或资源释放失败先查 status。增量导出仅可另存，完整套件须全量验收后更新。标有 requires_external_cleanup 的套件复用时必须重新配置并授权外层核零。L1 与 L2 用例统一使用 `expected` 对象（`status`/`json_equals`/`text_contains`/`text_not_contains`/`lists`/`lengths`/`order`/`not_null`/`empty_body`），3.0.0 已移除旧式 `expect_status` 与 `assert_*` 字段。

## 用例编号和功能
- 稳定验收标准编号（如 AC-01）、前置数据及真实来源
- 请求示例（实际方法、路径、参数、显式设置的请求头、请求体，或可复跑命令和输入；不把客户端默认头写成已设置）
- 实际返回结果（HTTP 状态、脱敏响应、业务字段及必要的持久化证据，或退出码与关键输出）
- 预期业务结果与实际逐项比较
- 测试结果（通过、失败或未验证，含依据。失败附证据和最小复现，未执行写明原因）
```

## 清理记录

普通 `depends_on` 在前置失败或跳过时会跳过后续用例，不适合作为必须执行的清理保障。`http_suite.py` 支持顶层 `cleanup` 数组与 `run_if_passed` / `run_if_extracted`：即使中间业务断言失败，只要对应创建用例已通过（`run_if_passed`）或所需归属变量已从响应提取到（`run_if_extracted: ["create.id"]`，适合创建已落库但次要断言失败的场景），仍按序执行收尾清理；若前置变量缺失则自动跳过，绝不无条件删除。业务用例与清理用例均支持 `extract` 提取标量字段并通过 `{{caseId.varName}}` 传递给后续请求，命中 `extract_secret`、敏感变量名或认证头的提取值自动脱敏。`config_source` 支持常见配置文件（`appsettings*.json`、`application*.yml/yaml/properties`、`config*.json/yaml/toml`、`.env*`、`settings.py`、`pyproject.toml`、`package.json`），对本机回环地址默认启用 `--noproxy *`（显式传 `noproxy: false` 可关闭）。

同一任务或报告的批测、交付互斥，冲突方停止，待对方结束后重新读取最新报告和摘要。发现 `.lxl-skills/deliveries/.suite-*.running` 时，按标记里的 PID、任务、用例与报告确认执行器已退出，核对目标、原始写入和残留；无法确认时保持阻断。经授权清理并记录回查证据后，将对应标记移至归档位置，再全量验收，禁止直接签发旧报告。不要移动活动锁。

清理失败或无法确认是否写入时，`cleanup_pending` 返回逐轮待核实编号；增量、全量及跨需求版本均保留，须先在原目标解决。核实原数据归属并按授权清理后，提交最新 `suite.report_sha256`，在 `cleanup` 中用只读 GET 或已登记原契约的只读 POST 案例关联 `"resolves_cleanup":"<待核实编号>"`，对原记录的剩余数量断言整数 0 或结果列表 `count: 0`。必须核对查询条件确实覆盖该编号对应的数据，工具无法推断业务归属；同名删除成功不能替代回查。获准重试原无请求体 DELETE 时，在清理用例填 `retry_cleanup` 为待核实编号，提供原完整路径与上轮摘要，之后仍须独立回查。旧报告中未核实的失败或跳过也需回查。

嵌套 `http_suite.timeout` 至少为 `batch_timeout_seconds + min(30, batch_timeout_seconds) + 15` 秒（默认 345），包含清理及启动、写报告余量。`check-ports` 核实 IPv4 和平台支持的 IPv6 回环 TCP；`unknown` 不视为已释放，其他网卡、UDP 和进程退出另核。交付时额外核实本机 TCP 通配绑定。

从 2.6.15 起，核销用例还须指定 `residual_check`。例如原记录为 `ext-77`，查询 `/items?name=ext-77`，给出 `"residual_check":{"owner":"ext-77","count_path":"remaining"}` 与 `"expected":{"status":200,"json_equals":{"remaining":0}}`。按列表回查则将 `count_path` 换为 `list_path`，对应 `expected.lists` 断言 `count: 0`。标识须完整出现在路径段、查询参数值或原 POST 查询的 JSON 字段中；有原清理标识摘要时必须匹配。旧记录没有摘要时须人工核对归属。业务成功码不能代替数量。导出套件不继承核销编号和规则。

在 `http_suite.py` 之外涉及写入时，启动者仍须在已授权的 `try/finally` 收尾中查询实际创建结果、核对唯一标识和归属，再按确认方式清理；不得假设失败或超时代表没有写入。

可复用套件沉淀：加 `--export-suite .lxl-skills/suites/<模块>.json` 在整批通过后原子导出脱敏用例（自动剥离明文敏感头与 `redact` 值，保留 `{{...}}` 模板）；后续可用 `--base-suite` 合并历史回归套件与本次新增用例统一校验执行。

报告固定说明本轮及同任务历次重验产生的测试数据。业务数据写清理数量和只读核对结果，接口无法删除的审计或履历记录单列累计残留。进程、子进程、监听端口和临时文件分别记录实际结果。存在未确认清理项时明确写受阻原因，不能只写“已清理”或只统计最后一轮。

每个用例须提供唯一 `id`、`acceptance_id`、`name`、`mode`、真实 `method` 和 `path`、`expected`。执行模式只允许 `read_only`、`write_isolated`、`shared_fixture`、`dependent`。有依赖时填写 `depends_on`。缺失或无效模式会使整批请求在发送前被拒绝。报告不得包含未脱敏授权头、Cookie、Token 或连接串。

## 业务断言与重验

`expected.status` 必填，可用 100～599 的整数或非空状态码列表。逐项展示实际 HTTP 状态码，未取得状态码判失败。除空正文契约外，还需至少一项非空业务断言（`json_equals`、`text_contains`、`text_not_contains`、`lists`、`lengths`、`order` 或 `not_null`）。按真实数据核实业务标识、列表数量、逐行条件与唯一键。

```json
{"status":200,"lists":{"data.items":{"count":2,"all":{"status":"approved"},"unique":"id"}}}
```

空列表明确写 `count=0`。无正文契约使用 `{"status":204,"empty_body":true}`，有业务写入时另查实际变化。

增量重验设置 `suite.incremental=true` 和上轮 `suite.report_sha256`，沿用任务、需求版本、目标、配置和编号。把受影响用例和 `depends_on` 的上下游一起提交。检查公共逻辑、权限和测试数据的间接影响，无法界定时全量重验。统计覆盖整份报告。覆盖报告时合并已有清理记录，保留历次不可删除残留的累计值。默认 `cases` 仅列失败和跳过项，含未重跑的异常。加 `--details` 列出本轮所有用例摘要。

旧报告缺少 `http_status_required: true` 或依赖记录时全量重验。重新授权后使用相同任务编号、新需求版本和原始报告的 `report_sha256` 全量重验，工具核对同任务旧报告后保留 `<taskId>.r<旧版本>.md`。新版本不能复用旧版通过结论。

## 独立 HTTP 验收

仅适用于用户直接发起的独立 `/lxl-skills test` 任务（无 `.lxl-skills/state/<taskId>.md` 开发检查点）：使用独立编号，输出 `.lxl-skills/deliveries/<taskId>.md`，整体 `result=passed` 且清理完成后运行 `python scripts/checkpoint.py finish-test --root <项目> --task-id <taskId>`，标准输入给出 `requirement_revision`、执行器返回的 `report_sha256` 和与 `finish` 相同的清理字段。重试沿用原摘要。**L2 开发任务（含 L2-high 独立 Verifier）严禁调用 `finish-test`，统一由主 Agent 调 `checkpoint.py finish` 收尾。**

`suite.batch_timeout_seconds` 为整批请求预算，默认 300 秒，可填正整数。到期时中断仍在等待的请求，保留已完成结果，剩余用例记为跳过。连续三次解析或连接失败（curl 6、7）后停止派发新请求。独立只读请求有空位即补，依赖和写入用例串行执行。前置失败或跳过时，逐层跳过依赖项。写请求超时先核实实际业务状态，再决定能否重试。

## 2.8.0 验收目标

逐项对照原始要求和确认记录。分别报告构建、服务就绪、业务、清理的适用性及结果。`service_verify` 的 `verification_sources` 表示执行来源，纯探活只证明服务可用。批测以汇总和当前报告核对，精简输出可省略通过用例。独立命令核对实际业务断言。直接验收按[交付协议](templates.md#检查点工具)提交脱敏证据。

## 2.6.16 验收规则

- 正式任务使用稳定的 task_id 和对应报告。首次执行前按确认的方案提交完整必验项；同版本不能从全量计划删项或改变编号、路径、请求体、请求头、模式、依赖和断言。配置内容、可选 `environment_id` 或嵌套启动参数变化时先在原环境核清残留，再全量重验。诊断换独立编号；局部修复用 incremental，换审查轮次需全量复验。改变标准须重新授权、升需求版本并提供上轮摘要。
- 新轮次的脱敏状态在 `.lxl-skills/evidence/`，报告按最新摘要和检查点核对。不要手工移动、修改记录。旧记录缺摘要时全量刷新。成功签发后只删除当前任务的临时记录和空目录。若报告和状态写入中断，先用 status 查现场；保存原始文件、核对写入归属并清理，经授权恢复匹配的一对上轮记录或归档不一致现场后再全量重验。
- 写用例须提取本次记录 ID，在 `cleanup` 中用 `run_if_extracted` 或 `run_if_passed` 关联，清理请求可在路径（如 `/items/{{create.id}}`）或 JSON `body` 精确字段/元素中引用该唯一标识。清理后自动回查核零，预先绑定 `cleanup_contract`：默认 `GET` 回查传 `{"verify_path":"/items?name={id}","count_path":"remaining"}`（列表核实用 `list_path`）；POST-RPC 查询接口可追加 `"verify_method":"POST","verify_body":{...}`（在 JSON 精确字段/元素中含 `{id}`）。无 HTTP 物理删除接口时，通过 `service_verify.py` 外层配置 `cleanup_cmd`（末行输出实测 JSON `{"remaining":0}`）即可托管嵌套 `http_suite` 的写用例清理，免配内层 HTTP `cleanup`，仍受 `service_passed=true` 交付门禁约束。回查按原目标、查询路径、字段和标识逐项核对。无预设契约的历史记录只接受 remaining、remainingCount 或 residualCount，需人工确认业务含义。复合标识或非路径/正文归属不得凭猜测自动销账。
- 服务内置用例须声明状态码与断言。查询 POST（含 ready）标 `mode=read_only`。使用 setup_cmd 或 verify_cmd 须声明布尔 `data_writes`。内置写入或辅助命令写入必须有 `cleanup_cmd`，按任务归属清理并回查，最后一行输出实测 JSON `{"remaining":0}`。同一版本已经使用嵌套批测时，后续须用 service_verify 完整重验，单跑内层会返回 SERVICE_REQUIRED。传给 finish 的 service_verify 须为执行器 result；失败证据不可通过手工字段改写。run_timeout 限定服务验收业务阶段，业务清理、进程回收、端口核实另计。HTTP 连接成功后按绝对时间中止慢速响应，系统解析地址和进程启动阶段仍可能有调度延迟。
