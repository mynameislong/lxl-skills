# 方案、状态与交付（L2 检查点协议）

> L1 默认无状态免检查点，见 [L1 速查](../workflows/l1-lite.md)。本协议用于 L2 任务与跨会话断点恢复；低频边界（中途重新授权、`ack-baseline-deletion`、暂停恢复与降级）见 [低频边界](edge-cases.md)。

## 方案与授权要点

完整方案按实际适用项写明需求、证据与假设、改动范围及排除项、备选与取舍、数据/SQL 草案、风险、逐项验收标准与清理边界。可选「A 按方案执行、B 调整方案、C 只保留分析」。建表、改表或新增持久化字段时按[建表与改表规则](database-schema.md)列出参考表、目标库现状与差异。需要 DDL 时写明 SQL、目标库、可重复方式与存量影响，并与测试数据清理分别确认授权。

## 检查点工具

在技能目录执行 `python scripts/checkpoint.py <操作> --root <项目绝对路径>`，除 `start`/`init`/`status`/`profile` 外加 `--task-id <ID>`；除 `status` 外经 stdin 传单个 UTF-8 JSON 对象。仅退出码 0 且 `ok=true` 才继续；失败保留现场不猜成功。

- `start`：L2 推荐入口，传 `state`（必填 `task_id`、`route`、`authorization_scope.files`、`authorization_text`；L2 填 `review_risk: "normal"|"high"`；`scan_root`、`requirement_revision=1`、`retry_counts`、具体文件路径 `planned_files` 及缺省 `evidence.authorized`/`requirement_reviewing` 由工具自动补齐）。工具自动采集基线与脏文件，并返回最新 `generation`、`next_action` 与规则元数据（`--full-rules` 取全文）。
- 新任务在 `state.verification_goal` 记录方案目标。业务功能填 `business`，单纯启服检查填 `probe`，仅交付文档、脚本等填 `artifact`。缺省沿用旧版兼容路径。
- `review`：传 `expected_generation`、`test_code_changed`（布尔）、`evidence.implementing` 与 `evidence.reviewing`（含 `quality=passed`、覆盖全部变更的 `basis` 及 `review_mode`：普通 L2 为 `self`，高风险为 `independent`）。改测试时同批附 `test_preparation`/`test_reviewing`。
- `finish`：传 `expected_generation`、`evidence.verifying`（含 `review_mode`: `automated`/`independent`）、`cleanup=passed`、`processes=exited`（无进程填 `none`）、`ports` 数组及综合 Markdown `report`（由工具写入 `.lxl-skills/deliveries/<taskId>.md`，**禁止先手工写该文件**；若 `http_suite.py` 已落盘同名报告则改传 `report_sha256`）。**若直接传 `service_verify`（`service_verify.py run` 返回的 `result`），工具自动补齐 `cleanup`/`processes`/`ports` 及内嵌 `http_suite` 的 `report_sha256`**。成功后自动清理状态，每项目保留最近 10 份成功报告。
- 业务验收按实际来源提交内置用例、HTTP 批测报告或验证命令结果。直接 curl、项目自带测试等单独提交 `business_checks`，逐项记录 `passed` 和脱敏 `actual`。按已确认标准复核预期与实测。纯启服传 `service_verify`，仅交付脚本写明执行状态。
- `status` / `check`：`status` 省略 `--task-id` 返回多任务与锁总览；`check` 只读重算变更并校验授权范围（`--diagnostics` 附耗时与边界提示）。
- `init` / `transition`：兼容旧任务单步推进；修复退回用 `result=repair_required` 并提供稳定 `cause`（同根因最多 3 次）。

精简检查点最小输入示例（无需翻查脚本源码）：

```json
// start（无需 --task-id；evidence 可省略自动按 authorization_text 补齐）
{"state":{"task_id":"demo-20261217","route":"L2","verification_goal":"business","review_risk":"normal","authorization_scope":{"files":["src/a.cs"]},"authorization_text":"用户授权摘要"}}
// review（--task-id demo-20261217）
{"expected_generation":2,"test_code_changed":false,"evidence":{"implementing":"已实现并构建0错误","reviewing":{"result":"passed","quality":"passed","review_mode":"self","basis":["src/a.cs"],"summary":"自检通过"}}}
// finish（--task-id demo-20261217；传 service_verify 可自动带入清理/进程/端口/report_sha256）
{"expected_generation":4,"evidence":{"verifying":{"result":"passed","review_mode":"automated","summary":"验收通过"}},"business_checks":[{"passed":true,"actual":"分页总数与预期均为 3"}],"cleanup":"passed","processes":"exited","ports":[8080],"report":"# 综合报告\n..."}
```

## L1 升级交接

有改动时在 `start` 顶层传 `l1_handoff`。`head` 取 L1 开始时的 Git HEAD，无提交或非 Git 用 null。`files` 覆盖本次已改路径，重命名列两端。每条用 `before`、`after` 表示改动前后的原始文件 SHA-256 小写值，文件不存在用 null。保留用户原有改动，先按会话记录核对归属及范围，再交接。工具校验当前摘要和授权范围。升级后核对 `l1_files` 与 `changed_files`，复审全部差异。缺原始摘要或发生冲突时暂停，报告覆盖缺口。

## 状态目录隔离

`.lxl-skills/state/<taskId>.md` 使用排他 `<taskId>.lock` 与原子替换，拒绝越界与符号链接。预授权路径并入 `authorization_scope.files` 并在 `summary` 记录扩展原因。L2 交付合并写入 `.lxl-skills/deliveries/<taskId>.md`，保留本轮及历次重验的清理与不可删除残留记录；关键验收受阻或清理未确认时保留现场并暂停。
