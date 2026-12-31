# lxl-skills 使用说明

在项目目录打开新会话，Codex 用 `$lxl-skills`，Claude Code 用 `/lxl-skills`。显式调用后直接说需求，或使用下列命令。

- `$lxl-skills 只分析分页数量异常的原因`
- `/lxl-skills 给模具列表增加物料名称查询`
- `/lxl-skills 继续上次未完成的任务`

```text
$lxl-skills analyze 比对当前目录全部 Markdown 和附件图片，列出冲突与建议
/lxl-skills dev 给物料列表增加订单号筛选
```

## 一页式速查（最常用的 5 句话）

- `/lxl-skills analyze 梳理当前目录需求和代码差异，列出冲突与建议`（只读）
- `/lxl-skills fix 修复列表分页总数不准的问题`（L1 通常仅确认 1~2 次）
- `/lxl-skills dev 给列表接口增加按状态筛选`（L2 通常确认 2~3 次）
- `/lxl-skills review 检查当前未提交改动的风险与边界`（只读审查）
- `/lxl-skills resume`（续办上次未完成的 L2 任务）

> **前置环境**：脚本工具需要 **Python 3.11+**（Windows 若 `python` 指向微软商店占位符或旧版本，可改用 `py -3.11`）。从目标业务项目调用脚本时请使用技能安装目录绝对路径 `<skill>/scripts/...`。

| 入口后的参数 | 用途 |
| --- | --- |
| `analyze [需求]` | 只读调查。默认当前目录，可指定 `scope=git-root` 或 `scope="docs"`。详见[材料与图片](references/intake.md) |
| `fix <需求>` | 定位并修复问题 |
| `dev <需求>` | 开发新功能 |
| `refactor <需求>` | 按风险选择工作流 |
| `review <范围>` | 只读审查已有代码及关联业务 |
| `test <范围>` | 独立验收，先确认目标和副作用 |
| `status [taskId]` | 只读查询 |
| `resume [taskId]`、`cancel [taskId]` | 按[任务控制](references/task-control.md)续办或取消。多个任务先选 ID，取消保留代码和记录，清理本任务资源 |
| `evolve` | 审阅、合并或归档待审经验与回归用例草案（详见[经验与画像](references/learning.md)） |

指定模式优先，省略时先只读调查。提问、确认和分流按唯一规则[提问卡](references/questions.md)执行；L1/L2 的流程细节见 [L1](workflows/l1-lite.md) 与 [L2](workflows/l2-full.md)。完整方案确认后再实施。L1 默认免检查点，会话记录基线、验收与交付证据。L2-normal 与 L2-high 在 `.lxl-skills/state/<taskId>.md` 保存检查点并维护内联清单，综合交付报告写入 `.lxl-skills/deliveries/<taskId>.md`；L2-high 另需独立审查和独立验收。实质变化按[中途重新授权](references/edge-cases.md#中途重新授权)处理。详见[检查点](references/templates.md)及[验收输入](references/test-report.md)。

## 建表与加字段

显式调用技能后，涉及表结构的任务会按需读取[建表与改表规则](references/database-schema.md)。只看方案可用 `$lxl-skills analyze 参考同模块现有明细表，给出退货明细表的建表 SQL 草案`。

日常加字段可以在普通对话里直接指定规则文件。希望项目内持续复用时，可将下面一行写入业务项目的 `AGENTS.md`，把 `<skill>` 换成当前环境可读的技能目录绝对路径。

> 建表、改表、调整索引或约束、变更持久化映射及生成或审查相关 SQL 时，读取 `<skill>/references/database-schema.md` 并按指引加载专项规范。

单独引用时按任务范围处理，执行 DDL 仍需单独明确授权。

### 数据库规则回归场景

在新会话中逐项模拟左列请求，按右列核对结果。模拟仅输出草案和下一步，跳过实际启服和写库。

| 假设场景 | 预期行为 |
| --- | --- |
| PostgreSQL 新建物料表，含附件、表内有效编码唯一 | 10 个公共列含 UUID 主键、中文注释、附件元数据 jsonb、部分唯一索引 |
| 旧表缺创建人名称，只加可空备注 | 只加备注及注释。列或迁移已有相同定义时复用 |
| 租户内物料编码分版本，逻辑删除后可复用 | 按租户、编码、版本联合约束有效记录，恢复时检查冲突 |
| 历史快照允许重复编码 | 保留重复记录的写入能力 |
| 存量表新增必填列，历史值来源未知 | 确认回填依据及旧版写入兼容性 |
| 批量更新漏填修改人，逻辑删除记录仍可查 | 按实测写入和查询结果报告验收失败 |
| 生成加列 SQL 供用户手动执行 | 交付脚本和待验证项，执行状态标为待用户执行 |

## 一键启服验收与环境探测（`service_verify.py`）

```text
python <skill>/scripts/service_verify.py parse-config --file <配置文件路径>
python <skill>/scripts/service_verify.py init-profile --root <项目绝对路径> [--host <启动项目相对路径.csproj>]
python <skill>/scripts/service_verify.py template --mode l1|l2
python <skill>/scripts/service_verify.py template --mode l2 --scenario write-read
python <skill>/scripts/service_verify.py run --strict-exit --input <input.json> [--profile] [--diagnostics]
python <skill>/scripts/service_verify.py check-ports --ports 8080,8081
```

`run` 内置端口预检、启服、TCP 优先 + 15s HTTP 探活、统一脱敏（命令输出、日志尾部与响应预览）、`finally` 清理/强杀进程树与端口释放核验。`--strict-exit` 可在 `result.passed=false` 时返回退出码 `1`（仍输出完整 JSON）；`--diagnostics` 只读返回预检、启服、探活、验收、清理、停服和端口释放耗时，不改变验收判定。默认保持退出码 `0` 以兼容旧脚本。

直接以 `dotnet` 启动时，默认清除宿主的 `ASPNETCORE_ENVIRONMENT` 和 `DOTNET_ENVIRONMENT`。未显式选择启动配置的 `dotnet run` 自动加 `--no-launch-profile`。旧调用确需继承时，在 `run` 输入顶层加 `"inherit_dotnet_env": true`。显式 `env` 优先，只有这两个变量同步给准备、验证、清理和嵌套套件。环境选择参与增量验收核对，切换后先核清旧环境残留再全量重验。清除变量不保证只加载主配置，启动时须核实实际目标，详见[配置与环境](references/platform-adapters.md#配置与环境)。

生成 .NET 画像时优先使用主配置端口。回退到 `launchSettings.json` 时只选一个项目配置，优先本机 HTTP，通配监听收窄到回环。画像生成的 `--urls` 同时提供默认请求协议和地址，不新增探活请求。已保存的画像不会自动改写。

多启动项目先根据 `host_candidates` 选定服务。`unverified_configs` 表示旧画像缺少摘要，`changed_configs` 表示内容已变化，两者都须重新核实。更新画像仍需确认。

批测预检失败时不会启动服务。写后查询模板提供创建、提取、依赖和清理占位符，应按业务替换。用 `--workflow` 运行 `scripts/benchmark.py` 可在临时目录测量本机服务验收耗时，不会在日常任务中自动运行。

## 批量接口验收

多个 API 用例已获授权、目标已核实且配置文件可用时，从标准输入传入 UTF-8 JSON 批跑：

```text
python <skill>/scripts/http_suite.py --root <项目绝对路径> --strict-exit --input <input.json> [--diagnostics]
```

统一使用 `curl` 执行 HTTP 批测，报告标明实际传输与脱敏示例命令供复现。L1 与 L2 服务验收统一使用 `expected.*` 断言，拒绝旧式 `expect_status` 与 `assert_*` 字段；历史清理核销和中断恢复见[清理记录](references/test-report.md#清理记录)。

每个用例显式填写 `mode`、`expected.status` 和业务断言；`config_source` 支持常见配置文件（如 `<HostDir>/appsettings*.json`、`application*.yml/yaml/properties`、`config*.json/yaml/toml`、`.env*`、`settings.py`、`pyproject.toml`、`package.json`）。对 `127.0.0.1` / `localhost` / `::1` 默认启用 `--noproxy *`（显式传 `noproxy: false` 可关闭）。支持 `extract` 提取响应变量并在后续用例用 `{{caseId.varName}}` 引用（敏感变量自动脱敏），支持顶层 `cleanup` 阶段按 `run_if_passed` 或 `run_if_extracted` 独立收尾（兼容 URL 路径与 POST JSON Body 删除/回查）；无 HTTP 物理删除接口时，在 `service_verify.py` 外层配置 `cleanup_cmd`（末行输出 `{"remaining":0}`）即可托管嵌套 `http_suite` 写用例清理。可用 `--base-suite .lxl-skills/suites/<模块>.json` 合并历史回归套件，全部通过时可用 `--export-suite` 导出脱敏套件。`--diagnostics` 只读返回准备、校验、用例执行、报告生成、报告写入、响应组装与套件导出的耗时，不改变断言或清理判定；`service_verify.py run --diagnostics` 会同时透传到嵌入的 `http_suite`。完整字段、依赖调度与增量重验（合并保留历次清理记录）见[接口验收](references/test-report.md#http-验收)。

跨服务取 Token 时，在套件顶层配置 `auth`（`url`/`method`/`headers`/`body`/`extract`），凭据用 `${ENV:VAR}` 占位符从环境变量内存读取、不落盘并自动脱敏，用例与清理以 `{{auth.<var>}}` 引用，无需写入 `depends_on`。认证地址默认只允许回环（`127.0.0.1` / `localhost` / `::1`）或与 `base_url` 同源；非回环且非同源的主机须在环境变量 `LXL_AUTH_ALLOWED_HOSTS` 中精确放行（逗号分隔的 `host` 或 `host:port`），未放行时套件在发请求前即被拦截。上轮失败用例仅因请求输入笔误、且不改 `expected` 断言时，可为该用例加 `fixture_fix_reason` 同版本全量重跑，报告自动留痕；改动断言或已通过用例仍触发 `PLAN_CHANGED`。

## 安装和查版本

只读诊断检查点：`python scripts/checkpoint.py check --root <项目绝对路径> --task-id <任务> --diagnostics`。额外展示未覆盖文件、清理能力边界和分阶段耗时，不写状态、不改变通过条件。计时字段有包含关系：`read_and_scan` 包含 `input/state_read/manifest_refresh`，`verification` 包含 `setup/cases/http_suite/verify_command`；这些汇总项和子项不能重复相加。其他检查点命令可追加 `--diagnostics` 查看总耗时。文件没有基线时只表示覆盖缺口，不能当作已确认的新增、修改或删除。`service_verify.py run --diagnostics` 与 `http_suite.py --diagnostics` 同样只增加耗时字段，不改变普通输出、业务断言或清理结果。

多任务总览、项目画像与经验沉淀：`python scripts/checkpoint.py status --root <项目绝对路径>`（省略 `--task-id`）列出全部活动任务、残留锁、画像状态与待审草案提醒；`python scripts/checkpoint.py profile --root <项目绝对路径>` 只读核对 `.lxl-skills/profile.json`（加 `--write` 且 `user_confirmed=true` 可授权更新）；`python scripts/checkpoint.py evolve --root <项目绝对路径>` 查看待审草案（支持 stdin JSON `action`: `status` / `record` / `auto-merge-low` / `apply`，默认满 3 条或超 7 天在交付末尾顺带提醒）。

安装 `Doctor` 展示全部安装锁和 `new` 暂存路径，历史 `previous` 备份默认只展示最近 3 条（加 `-VerboseBackups` / `--verbose-backups` 展开全部）。备份存在本身不代表故障；先核实安装进程、目标归属和现场，再按原备份恢复规则处理。诊断不删除锁、不自动恢复目录；需清理旧备份时显式执行 `-PruneBackups -Keep 5 -DryRun`（Bash 用 `--prune-backups --keep 5 --dry-run`）先预览，仅清理合规纯 `previous` 批次。

在技能源码目录运行相应命令，追加下表参数选择操作。首次安装省略参数。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1
```

```bash
bash ./scripts/install.sh
```

| 操作 | PowerShell | Bash |
| --- | --- | --- |
| 校验源码 | `-Validate` | `--validate` |
| 查实际路径及副本一致性 | `-Doctor` | `--doctor` |
| 预览同步 | `-Sync -DryRun` | `--sync --dry-run` |
| 同步 | `-Sync` | `--sync` |
| 预览/清理历史备份 | `-PruneBackups -Keep 5 -DryRun` | `--prune-backups --keep 5 --dry-run` |
| 卸载并备份 | `-Uninstall` | `--uninstall` |

在诊断列出的各安装目录查看 `SKILL.md` 的 `metadata.version`，对照[更新记录](CHANGELOG.md)。各端默认安装经摘要校验的稳定副本；Codex 默认 `~/.agents/skills`，设有 `CODEX_HOME` 时用其 `skills`，Claude 默认 `~/.claude/skills`（可设 CLAUDE_CONFIG_DIR）。默认操作同时纳入已检测到的 Antigravity 目录。显式自定义目录时只操作所选目录。T3 使用当前 Provider 的技能入口。PowerShell 支持 `-Source`、`-ClaudeDir`、`-CodexDir`、`-AntigravityDir`，Bash 按 Claude、Codex 顺序传目录，Git Bash 转用 PowerShell。

Codex 只保留一个入口。默认 Doctor 检查 `~/.agents/skills`、`~/.codex/skills` 和已配置的 `$CODEX_HOME/skills`，发现多余入口时返回失败。先用不带目录的 `-Sync -DryRun` 预览，再执行 `-Sync`，Bash 对应 `--sync --dry-run` 和 `--sync`。同步只向主入口发布，将同源旧副本或指向当前源码的旧链接移到原目录同级备份。来源不明时停止。显式指定另一已知目录创建重复入口时会被拒绝。

Bash 只传第一个目录时仅操作 Claude。用空字符串跳过 Claude，例如 `bash scripts/install.sh --doctor "" "../codex-skills"` 仅检查指定的 Codex 目录。显式传入的目录不能全部为空。PowerShell 只传 `-AntigravityDir <路径>` 时仅操作 Antigravity。

`.lxl-skills-install` 核对副本归属和指纹，遇未知目录先核实。更新或卸载的旧版位于同级 `skills.lxl-skills-backups/<批次>/previous`。恢复前核对路径、类型和入口空闲情况，链接只移动链接本身。自定义或未检测到的入口须显式指定目录诊断。安装后新开会话验证。

诊断显示源码版本。旧链接指向当前源码时，先预览同步，再同步备份链接目录项并改为稳定副本（Claude 另含专属调用设置）；不会移动链接目标。指向其他源码的链接和来源不明目录拒绝覆盖。需要开发链接时，仅新装 Codex 可显式 `-DevLink`／`--dev-link`，诊断也带同一参数，开发源变化会即时生效；常规使用保持副本。

3.1.0 新 L2 须记录 `state.confirmation` 和高风险独立执行凭证，旧 evidence_version≤2 状态保持兼容。输入优先 `--input <UTF-8文件>`；PowerShell 5.1 管道与字段示例见[检查点协议](references/templates.md)。轻重 HTTP 用例现共用必填字段和 JSON 请求头校验，规范调用必须用 `--strict-exit` 并查业务结果；旧 CLI 默认退出行为仍兼容。应用 EXE 和包装命令的运行时约定见[配置与环境](references/platform-adapters.md#配置与环境)。

维护发布时按[四宿主行为验收](references/release-validation.md)记录同版本真实运行。`python scripts/release_check.py --template` 生成待验模板，`--input <记录文件>` 检查完整性及日志摘要；脚本回归和安装同步不能替代四端 UI/业务实跑。

各版本变化见[更新记录](CHANGELOG.md)。独立 HTTP 验收通过并完成清理后执行 `finish-test`，详见[验收收尾](references/test-report.md#独立-http-验收)。

## 2.8.0 升级与基准

L1 按影响选择验收项，中途升级时交接已改文件及前后摘要。新 L2 任务声明验收目标、复核和构建结果，业务验收按必验编号提供实测证据。写入须清理并核零。成功交付保留所有 Markdown 报告。取消后用 `status` 核对清理状态，完成后用 `settle-cancel` 登记。详见[检查点协议](references/templates.md)及[任务控制](references/task-control.md)。

服务业务用例必填状态码及断言；旧画像首次复用前核对配置，确认后重存摘要。正式验收范围、历史核销、异常恢复见[清理记录](references/test-report.md#清理记录)。诊断字段 `transport` 统计实际执行器；不根据方法名猜测读写安全性。

`python -B scripts/benchmark.py --gate` 在临时项目和回环服务执行 20 次采样，返回中位数、P95、完整正文末项断言的 Python 内存峰值。4 个空闲端口 P95 应低于 20ms，2,000 条直接变量依赖校验 P95 应低于 100ms；门槛用于同机回归，不代表模型、构建或业务服务端到端提速。
