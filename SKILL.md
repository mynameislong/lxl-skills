---
name: lxl-skills
description: 仅在用户显式调用时，分析当前目录的 Markdown、图片与软件需求，并按授权闭环推进实现、审查、自动 curl 验收与交付。
metadata:
  short-description: 显式触发的开发任务闭环
  version: "3.1.0"
  schema-version: "3"
---

# lxl-skills

只在显式调用 `$lxl-skills` 或 `/lxl-skills`（覆盖 Codex、Claude Code、Antigravity 及 T3 Code，四端执行同一流程、提问边界、授权与验收标准）时启用；普通聊天、材料提及和相似请求不触发。用中文交流，提问优先使用当前可用的原生单选卡，卡内用文字与状态灯，不画流程图；`analyze` 解释复杂调用链或状态机时可附简短文本树或 Mermaid 图。提问与风险输出统一用状态灯语义（`🟢` 推荐/通过、`🟡` 待确认/风险、`🔴` 阻塞/高风险、`🔵` 现状/建议），不用 HTML 颜色标签。

**首句必复**：收到显式调用和需求后，必须在调用任何工具前先输出一句简短确认，说明当前要核实的业务、代码或环境范围（确认语不代替方案或授权）。

**模式入口**：开头指定模式优先，省略时按结果只读核实后选择（识别意图不授予写权限）：
- 只读：`analyze`（分析/方案）、`review`（查已有差异）、`status`（查任务进度），三者不改文件、不启服。
- 实施/验证：`dev`（新功能）、`fix`（修缺陷）、`refactor`（保行为重构）、`test`（独立验收，缺陷交用户定是否修）。
- 控制：`resume [taskId]`（续办）、`cancel [taskId]`（取消）、`evolve`（审阅合并待审经验/回归草案）。

## L1 / L2 定级标准（先查直接代码与调用链再定级）

| 级别 | 判定条件 | 流程特征 |
| --- | --- | --- |
| **L1 轻量** | 单模块、影响明确、低风险的局部改动，含配套新增的隔离回归测试 | 会话基线、精简方案、按验收条件验证、会话交付 |
| **L2-normal** | 影响明确的新接口、跨模块常规 CRUD、向后兼容的常规新增可空列（仅 `ADD COLUMN IF NOT EXISTS` 可空列/常量默认值，不改删既有列/约束/索引、不刷存量数据且不涉核心计算与权限）、改动已有测试断言或共享测试设施 | `checkpoint.py`（`start`→`review`→`finish`），主 Agent 自检与自动验收，写综合报告 |
| **L2-high** | 建表、删改列、收窄类型、加非空/唯一约束、数据迁移等高风险 DDL、金额/库存/寿命等核心计算、权限/审批/隔离、事务/并发/MQ 或影响不明 | 走 `checkpoint.py`，派发独立 Reviewer 与 Verifier，写综合报告 |

定级前，新增实体属性先核对持久化需求与已有列。建表、改表、持久化映射变更及相关 SQL 审查按[建表与改表规则](references/database-schema.md)调查。分析与审查保持只读；向后兼容的常规新增可空列可走 L2-normal，其余实施 DDL 走 L2-high（执行 DDL 均须单独明确授权）。

优先判高风险。按业务影响、可恢复性和验证难度定级，文件数量只作线索。L1 发现跨模块或风险升高按 [L1 交接](workflows/l1-lite.md) 转 L2，L2-normal 发现高风险立即升 L2-high。

## 按需组合执行能力

任务围绕五步主干运行：**① 需求理解 → ② 授权与验收定义（文件、副作用、必验项）→ ③ 实施与审查 → ④ 结果验证（构建、业务、回归、清理、资源释放）→ ⑤ 交付判断**。先按风险选路，再按实际副作用选择能力：只分析不启服；改文件做范围基线；改接口验契约；写数据核实归属与清理；谁启动资源谁回收。无服务的工具用实际命令、文件和退出码验收。高风险即使只改一个文件也须独立审查和验收；能力组合不能降低原路由要求。

复用任务事实：按需求版本记决定、授权范围、已定位方法及行段、响应与鉴权约定、配置依据、完成动作及证据、最后阶段、下一步和失效条件。L1 留会话，L2 复用检查点正文及阶段证据；不另建强制交接文件。说“继续”只核对未确认副作用和已变化的依据，禁止重复提问或启动同一在途工作。无新事实时不重复简报。

## 核心执行边界

- **首次提问前必读** [`references/questions.md`](references/questions.md)，L1/L2 均适用。先把同一业务规则归为完整选项，独立题同卡提交，前置决定单问。优先使用能分开呈现标题与说明的原生单选，只有字符串选项时也保留点击和完整说明。用户未答不得推进依赖该答复的实施。L2 的业务决定、完整方案答复来源和单独 DDL 选择记入 `state.confirmation`，不得以部分答题代替完整授权。
- **代码质量（硬性）**：简单明了、易维护，沿用项目现有约定，禁止过度抽象、顺带重构和无用注释；核心业务补简短准确的中文原因注释。有适用构建流程的代码修改必须构建。
- **提问与方案授权**：提问卡格式与分流规则按 [`references/questions.md`](references/questions.md) 执行。完整方案单独确认一次；**方案确认后，默认授权按 `appsettings.json` 本地构建、本任务服务启停、写入带唯一前缀的物理测试数据并物理清理（残留=0）**（用户要求“只读验证”或缺少 `appsettings.json`/生产环境除外；L2 可在 `authorization_scope.side_effects` 显式声明副作用边界供工具前置拦截）。扩大文件范围、改/删已有业务数据、改生产配置、DDL、部署发布、新增依赖、git commit/push/merge 须单独明确授权。
- **验收与收尾** 按必验项核对实际结果。构建、探活、业务和清理分别判定，必验项缺证据则报受阻。成功、失败、超时或取消时，按授权清理归属明确的本任务测试数据，关闭本任务启动的进程树并核实端口释放。归属不明保留并记录，取消按[任务控制](references/task-control.md)收尾。同一根因最多修复 3 次，严重安全或数据风险立即停止。
- **长任务简报**：首轮定位后、构建转审查、开始真实验收及遇阻塞时简短同步进度；常规读写编辑静默推进。低频场景（中途重授权、`ack-baseline-deletion`、独立角色降级与等待协议）见 [低频边界](references/edge-cases.md)。

## 当前阶段读取（严格按需，不预读无关文档）

| 当前动作 | 必读资源 |
| --- | --- |
| **L1 局部小改** | [L1 速查](workflows/l1-lite.md)，按需查提问卡和相关专项规范 |
| `status` / `resume` / `cancel` | [任务控制](references/task-control.md) |
| L2 调查需求、文档与图片 | [需求调查](references/intake.md)；查 `.lxl-skills/profile.json` 与 `.lxl-skills/knowledge.md`，需保存画像或经验时读 [经验与画像](references/learning.md) |
| L2 存在业务阻塞 | [提问卡](references/questions.md) |
| L2 方案与检查点 | [L2](workflows/l2-full.md)、[状态与交付](references/templates.md)、[验证策略](references/platform-adapters.md) |
| L2 实施 / 审查 / 验收 | 实施与审查读 [审查与编码规范](agents/reviewer.md)（变更检测见 [状态与交付](references/templates.md#变更集与测试检测)）；验收读 [验收规则](agents/verifier.md)、[测试结果](references/test-report.md) |

## 减少无效往返与 Windows 纪律

1. **原生只读工具优先**：读文件、搜代码、列目录/找文件一律优先用宿主原生 `Read`、`Grep`、`Glob`（缺少时用 `rg`），**严禁用 Bash 跑 `ls`/`find`/`grep`/`cat`/`head`/`tail`**（Windows 子进程启动开销大）。先定位目标方法或属性再读相邻行段，证据不足才扩读；不设机械行数上限。无依赖的只读检查批量提交，复用已核实路径与结论，不默认翻查全仓历史或 CI。Edit 复用已读原文，匹配失败只补读目标附近。
2. **复用内置脚手架，禁手写大脚本**：
   - 解析含 BOM/行尾 `//` 注释的配置文件（如 `appsettings.json`）：统一用 `python scripts/service_verify.py parse-config --file <路径> [--key <字段> ...]`（可一次重复传多个 `--key` 合并读取；Windows 无 `python` 3.11+ 时用 `py -3.11`），勿手写 `re.sub` 正则。含连接串、令牌或密钥的配置禁止直接 `Read`/`Grep` 输出；局部看只用于已确认不含凭据的内容。脚手架不能拦截宿主直接读取，执行者必须遵守此边界。
   - 一键启服验收与端口释放：优先用 `python scripts/service_verify.py run --strict-exit --input -`（支持 `--profile` 从未过期的 `.lxl-skills/profile.json` 自动注入启服与配置参数；规范调用必须带 `--strict-exit`；`template --mode l1|l2` 取模板，写后查询用 `--mode l2 --scenario write-read`；L1/L2 统一使用 `expected.*` 断言；结果自动落盘供 `checkpoint.py finish` 免手抄衔接），不要拆成多轮独立启停或手写大段启停脚本。**HTTP 接口验收必须走顶层 `cases`（≤5 独立用例）或内置 `http_suite`（多用例/有依赖），严禁手写 `http_verify.py`/`urllib`/`fetch` 等临时 HTTP 客户端脚本塞入 `verify_cmd`**（`verify_cmd` 仅限非 HTTP 工具或 DB 辅助核验）。
   - 探测项目画像草案：`python scripts/service_verify.py init-profile --root <项目>`（只读）。
3. **单次完整构建**：禁止用 `| tail -N` 截断构建错误/汇总导致重复构建（如 `.NET` 用 `dotnet build <目标> --nologo -v q "-clp:Summary;ErrorsOnly"`）。
4. **零无效重试**：工具失败先按错误定位字段，有输入变化或新证据再重试；相同输入连续失败两轮后停止空跑（服务工具返回 `NO_PROGRESS`，新依据记 `retry_note`）。禁止循环执行正式套件猜测参数格式；自定义独立套件排查可选只读 `--validate-only`，正常 run 已含预检，不额外跑一遍。仅修正路径、命令或清理脚本时保留需求版本；需求、授权或验收标准变化才重新确认。严禁 `sleep` 轮询或空转等待。调查结束、实施完成、验收/补救阶段各给一句进展。
