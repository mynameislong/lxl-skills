# 任务控制

`status` 只读，无任务直说。多个活动任务列 ID、阶段和更新时间，用[提问卡](questions.md)选一个。`resume`、`cancel` 只处理指定有效 ID 或唯一活动任务。损坏、未知版本、项目不符或锁冲突时保留原件并报告。

- v3 调用[状态工具](templates.md#检查点工具)的 `status`（省略 `--task-id` 返回多任务、残留锁与项目画像总览）。恢复先 `check`，无需再传完整清单；工具会自动重算 Git 状态候选或非 Git 全量清单。核对项目、扫描根、需求版本、授权、分支、HEAD、generation、文件与执行证据。核实差异和归属，新增范围或用户改动冲突先确认。缺本版需求复审先补做，匹配才按 `next_action` 继续。
- 任务开始前已有的未跟踪文件在任务中被用户明确删除时，先确认路径属于用户且删除是有意操作，再按状态工具执行 `ack-baseline-deletion`。`check` 用 `acknowledged_since_checkpoint` 单列该变化，`changed_since_checkpoint` 只保留仍需处理的业务变化；不得用此流程隐藏已跟踪代码删除或授权范围内删除。
- 恢复时按[检查点协议](templates.md#检查点工具)核对阶段规则。`pending_renewal=true` 表示仍在等待[重新授权](edge-cases.md#中途重新授权)，恢复任务不会替代用户确认。
- v3 取消按当前 `generation` 用 `transition` 进入 `cancelled`，结果 `cancelled`。保留代码、状态和日志。`cancel_cleanup.status=pending` 表示收尾待核实。停止派发，等待在途写入结束，按已有授权清理归属明确的测试数据、关闭本任务启动的进程树并核实端口。无法确认时保留待办，后续只处理清理。
- 清理后执行 `checkpoint.py settle-cancel --root <项目> --task-id <ID>`。输入 `expected_generation`、`summary`（脱敏核实依据）、`cleanup=passed`、`data_cleanup=none`（未写）或 `verified_zero`（回查为零）、`processes=none|exited`、`ports` 数组。若原 HTTP 记录有未清理项，另传 `resolutions`，逐个原标识记录回查结果。工具核对证据和端口并登记结果，保留取消终态。历史取消记录缺少清理字段时人工核实。
- `legacy_state` 由宿主按 v1 YAML 原格式查询、恢复和取消，写入遵守原有锁、备份、原子替换。工具不迁移或重写。不能安全持久化时留会话并说明限制。

## 结构化摘要

分析、状态与交付可共用 `task_id`（无则 null）、`route`、`status`（含 `analysis_complete`、`no_active_task`）、`authorization`（`not_required`、`pending`、`granted`）、`scan_root`、`changed_files`、`test_code_changed`（布尔或 `unknown`）及 `next_action`。

## 继续与无进展处理

先查 `status` 的 `verification` 和任务级 `verification_runs`，再看 `facts` 中的授权、最近阶段和重复根因。中断未核实先按验收规则回查，PID 和锁只作线索。只补缺失事实；对同一动作记录输入、结果和新依据，连续两次没有变化即换方法或报告阻塞。检查点的 `NO_PROGRESS` 要求补具体 `new_evidence` 或转阻塞；旧重试次数上限仍生效。用户只需决定新增业务分歧、扩围或超出授权的动作。
