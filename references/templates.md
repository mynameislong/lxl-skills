# 方案、状态与交付（L2 检查点协议）

> L1 默认无状态免检查点，见 [L1 速查](../workflows/l1-lite.md)。本协议用于 L2 任务与跨会话断点恢复；低频边界（中途重新授权、`ack-baseline-deletion`、暂停恢复与降级）见 [低频边界](edge-cases.md)。

## 方案与授权要点

完整方案按实际适用项写明需求、证据与假设、改动范围及排除项、备选与取舍、数据/SQL 草案、风险、逐项验收标准与清理边界。可选「A 按方案执行、B 调整方案、C 只保留分析」。建表、改表或新增持久化字段时按[建表与改表规则](database-schema.md)列出参考表、目标库现状与差异。需要 DDL 时写明 SQL、目标库、可重复方式与存量影响，并与测试数据清理分别确认授权。

## 检查点工具

在技能目录执行 `python scripts/checkpoint.py <操作> --root <项目绝对路径>`（**禁止**用 `python -c "import lxl_checkpoint"` 直接导入内部模块），除 `start`/`init`/`status`/`profile` 外加 `--task-id <ID>`；除 `status` 外经 stdin 传单个 JSON 对象（推荐 UTF-8）。仅退出码 0 且 `ok=true` 才继续；失败保留现场不猜成功。

- 临时验收脚本放在 `.lxl-skills/evidence/<task_id>/`，在 `service_verify.py run` 顶层传 `"temporary_files":["verify.py"]`。运行前记录文件摘要，交付时由 `finish` 自动衔接（或透传 `service_verify` 结果），只清理登记且未变化的文件和空目录。
- `start` 传 `state` 的任务 ID、路线、授权文件及授权摘要，另传 `evidence.requirement_reviewing` 实际复核结论。`authorization_scope.side_effects` 可选声明允许的副作用枚举（`build`、`service_start`、`db_write`、`ddl`、`readonly_only`，缺省沿用默认授权；`readonly_only` 与启服/写库/DDL 互斥，执行器与 `finish` 前置拦截越权副作用）。默认需求版本 1，风险 high，自动采集基线和具体计划路径。后续用返回的 `generation`，`--full-rules` 可取规则全文。
- 新 L2（含 `init`）须在 `state.verification_goal` 选 `business`（另填非空唯一 `acceptance_ids`）、`probe`（仅启服）或 `artifact`（仅文件）。更改目标或编号须随重新授权递增版本。已有检查点沿用原流程。
- `review` 同批传测试变更布尔值、实现和审查。`implementing.build` 复用原命令、退出码和错误数，确实无需构建时填 `{"not_applicable":"原因"}`。审查须 `quality=passed` 且 `basis` 覆盖全部变更，改测试时附 `test_preparation` 和 `test_reviewing`。普通任务自审和自动验收，高风险用 `independent` 并分别填不同的 `executor` 和 `source`（执行者与结果出处）。
- `finish` 传验收结论、报告正文，禁止提前手写同名报告。已跑 `service_verify.py run` 的任务直接省略 `service_verify`/`cleanup`/`processes`/`ports`/`report_sha256`（工具自动衔接缓存）；无服务任务手填 `cleanup`/`processes`/`ports`。同时存在 `http_suite` 报告与 `report` 时会自动合并到 `# 综合交付报告` 与 `## 测试结果` 之间；仅用 `service_verify` 顶层 `cases` 时自动生成 `## 测试结果`。成功后清状态和临时证据，保留全部报告。
- 业务逐项覆盖必验编号，用 HTTP 或内置用例的 `acceptance_id`（内置默认用例 ID），项目测试、验证命令等按下例交 `business_checks`。纯启服交服务结果，文件交付核对实际变更。命令与证据均须脱敏。
- `status` / `check`：`status` 省略 `--task-id` 返回多任务与锁总览；`check` 只读重算变更并校验授权范围（`--diagnostics` 附耗时与边界提示）。
- `init` / `transition`：兼容旧任务单步推进；修复退回用 `result=repair_required` 并提供稳定 `cause`（同根因最多 3 次）。

精简检查点最小输入示例（无需翻查脚本源码）：

```json
// start（无需 --task-id）
{"state":{"task_id":"demo-20261217","route":"L2","verification_goal":"business","acceptance_ids":["AC1"],"review_risk":"normal","authorization_scope":{"files":["src/a.cs"]},"authorization_text":"授权修复分页"},"evidence":{"requirement_reviewing":"核对分页口径和测试范围"}}
// review（--task-id demo-20261217）
{"expected_generation":2,"test_code_changed":false,"evidence":{"implementing":{"result":"passed","summary":"修复计数","build":{"command":"dotnet build","exit_code":0,"errors":0}},"reviewing":{"result":"passed","quality":"passed","review_mode":"self","basis":["src/a.cs"],"summary":"自检通过"}}}
// finish（--task-id demo-20261217；已跑 service_verify.py run 时免手抄，自动衔接缓存结果与清理/端口/摘要）
{"expected_generation":4,"evidence":{"verifying":{"result":"passed","review_mode":"automated","summary":"验收通过"}},"report":"# 综合报告\n..."}
// finish 无服务任务（手动填 business_checks 与 cleanup/processes/ports）
{"expected_generation":4,"evidence":{"verifying":{"result":"passed","review_mode":"automated","summary":"验收通过"}},"business_checks":[{"acceptance_id":"AC1","passed":true,"expected":"3","actual":"总数 3","source":"单测输出"}],"cleanup":"passed","processes":"none","ports":[],"report":"# 综合报告\n..."}
```

## 项目强制验收要求

读取项目约定时，将适用的强制验收要求登记进 `state.project_requirements`，每项填写唯一 `id`、规则位置 `source`、验证方法 `method` 和精确预期 `expected`。`finish.project_checks` 用同一 `id`/`method` 提交 `actual`、证据出处 `source`、`passed:true`；缺证据、方法不符或实测不等于预期均拒绝签发。

规则要求 Swagger 页面操作就填 `method:swagger-ui`，curl 不能替代；零警告填 `expected:0`，历史警告不能默认豁免。工具不自动解释任意项目 Markdown，登记完整性由执行者核对。旧任务未登记时兼容原流程；修改登记要求须重新授权并递增需求版本。复用本轮构建汇总，不为补证据重复构建。

```json
// start.state
{"project_requirements":[{"id":"warnings","source":"AGENTS.md:42","method":"build-warnings","expected":0}]}
// finish 顶层
{"project_checks":[{"id":"warnings","method":"build-warnings","actual":0,"source":"本轮构建完整汇总","passed":true}]}
```

## L1 升级交接

有改动时在 `start` 顶层传 `l1_handoff`。`head` 取 L1 开始时的 Git HEAD，无提交或非 Git 用 null。`files` 覆盖本次已改路径，重命名列两端。每条用 `before`、`after` 表示改动前后的原始文件 SHA-256 小写值，文件不存在用 null。保留用户原有改动，先按会话记录核对归属及范围，再交接。工具校验当前摘要和授权范围。升级后核对 `l1_files` 与 `changed_files`，复审全部差异。缺原始摘要或发生冲突时暂停，报告覆盖缺口。

## 状态目录隔离

`.lxl-skills/state/<taskId>.md` 使用排他 `<taskId>.lock` 与原子替换，拒绝越界与符号链接。预授权路径并入 `authorization_scope.files` 并在 `summary` 记录扩展原因。L2 交付合并写入 `.lxl-skills/deliveries/<taskId>.md`，保留本轮及历次重验的清理与不可删除残留记录；关键验收受阻或清理未确认时保留现场并暂停。

## 变更集与测试检测

- **变更基线**：Git 基线纳入扫描范围内已跟踪文件与初始未跟踪文件，Git HEAD 变化时停止；非 Git 按路径和 SHA-256 比较（跳过依赖/缓存/产物与工具内部目录）。状态文件内联保存基线与当前清单并校验数量与摘要。`checkpoint.py check --root <项目> --task-id <任务> --diagnostics` 可只读附加耗时与 `shadow_detection.paths`。
- **基线未跟踪文件删除**：任务开始前已有的未跟踪文件若被用户明确删除且不在授权范围，用 `ack-baseline-deletion` 校正基线并留审计记录；已跟踪或授权范围内文件必须走正常变更审查。
- **测试代码变更判定**：只看本任务改动，线索含 `test/`、`tests/`、`spec/`、`__tests__/`、`fixtures/`、`snapshots/`、`*.test.*`、`*.spec.*`、`*_test.*`、`test_*.*` 及测试运行/覆盖配置。L2 有测试变更 `true` 走 `test_preparation`/`test_reviewing`，无变更 `false` 直接正式验收，归属不明 `unknown` 先核实后放行。
