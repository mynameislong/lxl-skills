# L2 完整开发

方案中说明风险依据，`start` 传 `state.review_risk`，并将已读项目约定中的适用强制验收项登记到 `state.project_requirements`（见[检查点协议](../references/templates.md#项目强制验收要求)）。按实际影响判断，文件数量和模块名称只作线索。

- `normal` 适用于范围明确、沿用既有权限与业务规则的查询、筛选、常规增删改查，以及向后兼容的常规新增可空列（不改删既有结构/索引/约束、不刷存量数据、不涉核心计算与权限）。主 Agent 按审查规范集中自检，直接提交 `review`，由主 Agent 组织自动验收。
- `high` 依入口高风险条件判定。独立 Reviewer 与 Verifier 分别审查和验收。旧任务缺少分级时走此路径。
- 提交前按实际差异复核。发现高风险时提交 `escalate_reason`，按返回阶段继续独立审查与验收。独立角色一次接收用户原始需求、已确认决定、需求版本、变更位置及关联方法精确行号范围、调用关系、验收条件、待核实风险及已核实的接口契约/配置文件相对路径/表结构/清理前缀/`service_verify.py` 用法，自行核对实际证据（禁止子代理通读大文件或用 Bash 跑只读搜索）。L2 开发任务的独立 Verifier 只执行验收并回传结果摘要与 `report_sha256`，不得调用 `checkpoint.py finish-test`，统一由主 Agent 调 `checkpoint.py finish` 收尾。独立角色按本次宿主的派发与等待协议执行，记录真实完成事件和 execution 凭证，不以 `sleep` 或查角色列表轮询。复审和复验按宿主协议复用原角色或新建任务，附已有发现、修复差异和待核实项；独立性和证据要求不变，禁止新建角色催促。

1. 结合代码及实际调用链调查，按[提问卡](../references/questions.md)处理业务分歧。一次提交方案、文件与预授权扩展、环境、验收及清理范围。按[检查点协议](../references/templates.md)获准后快速核对，实质变化重新确认，通过后 `start`。同一授权内连续推进各阶段，直接沿用检查点返回的版本和下一步。
2. 主执行者在 `implementing` 实施。转 `reviewing` 时按[变更集与测试检测](../references/templates.md#变更集与测试检测)提交 `test_code_changed`，未知先查清。
3. 按[审查规范](../agents/reviewer.md)集中检查全部变化及关联业务。改测试时将数据准备和测试复审合并进本轮，依次在 `test_preparation` 和 `test_reviewing` 记录证据，合并到 `review` 提交，通过后才运行测试。
4. `verifying` 按风险指定执行者，统一遵守[验收规范](../agents/verifier.md)。`L2-normal` 若仅需 ≤5 个独立用例（不含 `depends_on`/`extract`），优先直接用 `service_verify.py run --strict-exit --profile` 传顶层 `root`、`task_id`、`cases`（带 `acceptance_id`）和外层 `cleanup_cmd` 一步闭环；需跨用例 `extract`/`depends_on` 或大批量报告时再嵌 `http_suite`。独立执行受阻时记 `blocked`，恢复用 `resumed`，仅用户同意才按本阶段降级。授权内本次缺陷以 `repair_required` 返回实施，复用有效结论，只复审修复差异和受影响逻辑，重验失败及关联用例。历史问题另报。
5. 清理后调用 `finish` 收尾（已跑 `service_verify.py run` 时免手抄，自动衔接缓存结果与综合报告合并，写入同一份[综合报告](../references/test-report.md)；若项目尚无 `.lxl-skills/profile.json` 或缺少本轮已核实的 `auth_hint`/`ports`/`ready_url`/启动命令，在已获授权收尾时用 `checkpoint.py profile --write --root <项目> --input -` 沉淀脱敏项目画像供后续任务复用；有可复用经验或回归用例可先静默 `evolve record` 存草案；若 `finish` 返回 `evolution_notice`，交付末尾顺带提示合并）。会话仅给结论和路径。
