# 低频边界场景（按需读取）

> 常规 L1/L2 任务无需预读本文件，仅在触发以下特殊情形时查阅。

## 中途重新授权

1. 实施、审查、测试准备、测试复审或验收中发现范围/需求实质变化，先停止相关操作。用 `checkpoint.py transition` 提交当前 `expected_generation`、`next_status=awaiting_confirmation` 及当前阶段 `evidence`（`result=needs_confirmation`，摘要说明原因）；已改文件须仍在原授权范围内。
2. `pending_renewal=true` 期间等待用户确认，保持文件不变。确认后用 `transition` 转 `requirement_reviewing`（`result=confirmed`），并在 `changes` 同时提交递增一版的 `requirement_revision`、完整 `authorization_text`、覆盖已改文件的新 `authorization_scope` 和新 `confirmation`，重新说明验证副作用与 DDL 选择。
3. 保留原基线与授权历史；复审通过后回到 `implementing`，重新判定测试变更、复审差异并全量重验。旧版 HTTP 报告自动留存为 `<taskId>.r<旧版本>.md`。

## 基线未跟踪文件删除校正（`ack-baseline-deletion`）

基线中**任务开始前已有、当前磁盘已删除、未跟踪且不在 `authorization_scope.files` 中**的用户文件，先核对路径、基线摘要和归属并获用户明确确认，再用 `checkpoint.py ack-baseline-deletion --root <项目> --task-id <ID>` 传入 `expected_generation`、`path`、`reason`、`user_confirmed=true` 留痕并从基线移除。已跟踪文件或授权范围内文件删除仍按正常变更审查，不得绕过。

## 独立角色等待与降级

- 派发独立 Reviewer / Verifier 前先核对当次宿主协议；可继续准备不依赖结果的工作。原生 spawn→wait 按工具等待，T3 delegate 按返回的 next 等待或交回；不得一律结束回合，也不得把 accepted/running 当完成。禁止 sleep、循环查列表、新建角色催促或猜测临时报告。
- 宿主支持等待上限时，到期只核实一次；宿主丢失通知且用户要求进度时，只核实一次，仍无进展则记录缺口并暂停。
- 复审/复验遵守宿主协议：支持复用时联系原角色，要求新任务时附已有发现、修复差异和待核实项。
- 独立角色不可用时记录 blocked；只有用户对当前阶段明确同意，才可用 `review_mode=role_isolated`，在 `evidence.approval` 写授权与原因，并给出 `approval_record:{source,stage,requirement_revision}`，不得沿用其他阶段授权。独立执行凭证格式见 [状态协议](templates.md)。

## 暂停恢复、风险升级与兼容说明

- `blocked` 经 `transition` 提交 `resumed` 后，若恢复至 `reviewing`/`test_preparation`/`test_reviewing`，调用 `review` 仅补当前及后续证据；文件未变可直接恢复至 `verifying`。审查或验收期间文件变化，先 `check` 核实归属与范围。
- L2 在 `review` 或 `finish` 顶层传非空 `escalate_reason` 升级为 `high`；若已进入测试或验收阶段，自动返回 `implementing` 重新提交独立审查，升级本身不计入 3 次修复上限。
- `checkpoint.py` 兼容读取旧版外置清单与被格式化为 YAML 的 v3 状态头；拒绝旧版 v2 状态及越界/符号链接路径。无 Python 3.11+ 时不安装运行时，直接说明检查点不能落盘并人工严守授权范围。
