# 验证策略

方案前按需核对启动项目、构建与测试命令、配置、路由和清理范围。优先复用已有工具。授权统一依照[核心执行边界](../SKILL.md#核心执行边界)。

## 配置与环境

- 服务启动用直接命令数组。`runtime` 默认 auto，直接 dotnet 自动识别；应用 EXE 须明确 `runtime:"dotnet"` 或 `"other"`，前者与 DLL 执行相同环境隔离。shell 包装的 dotnet 启动在预检拒绝；其他 shell 脚本须显式 other。不要靠套 PowerShell/cmd 绕过隔离，也不要猜 EXE 运行时。
- **默认走目标服务 `appsettings.json`，除非用户明确指定走 `appsettings.Development.json`**。仅从已选定的配置文件提取必要配置；含 BOM 或 `//`、`/* */` 注释时，统一用 `python scripts/service_verify.py parse-config --file <路径>` 脱敏解析，禁止手写正则 `re.sub`。未获指定时禁止用环境变量或额外文件补齐覆盖，严禁输出明文凭据、连接串、Cookie 或 Token。
- **ASP.NET Core 启动**默认不继承终端的 `ASPNETCORE_ENVIRONMENT` 和 `DOTNET_ENVIRONMENT`。未指定启动配置时，`dotnet run` 自动加 `--no-launch-profile`，直接运行 DLL 无需该参数。仅在用户明确指定时使用 `Development` 或以 `inherit_dotnet_env: true` 保留宿主环境和原启动行为。显式 `env` 优先，辅助命令及嵌套套件同步这两个变量的取值或缺省状态。
- **核对实际目标**。未设置环境变量时，默认宿主仍可能加载 `appsettings.Production.json`。显式启动配置或应用自身也可能覆盖进程环境。发请求前核实启动记录、进程、监听和实际数据目标。缺配置、目标不明或生产环境时停止。
- **生成画像**时，仅当主配置没有端口才从 `launchSettings.json` 选取一个项目配置。优先本地 HTTP，保留同组其他有效本机端口。通配地址限为回环，非本机地址只作核实提示。仅有 HTTPS 时保留协议和证书校验。
- **DDL 授权严格绑定已核对的唯一目标库**：若启动或核对过程中发现配置指向了另一套数据库，必须立即停止并请用户确认，严禁未经重新授权对第二个库顺手执行 DDL。

## Web API 与一键闭环验收

技能调用 `service_verify.py run` 和 `http_suite.py` 必须加 `--strict-exit`；同时核对退出码 0、`ok=true`，服务 `result.passed=true`／套件 `result.result=passed`。退出 0 或只返回 ok 均不能单独视为业务通过。Windows 优先 `--input <UTF-8文件>`，管道编码约定见[检查点协议](templates.md)。

1. **优先用 `scripts/service_verify.py run --strict-exit --input -`**（`template --mode l1|l2` 查看最小模板，支持 `--profile` 自动注入未过期画像）：内置端口预检 → 启服（重定向日志，防 Windows Git Bash 句柄挂起）→ **TCP 优先 + 15s 默认 HTTP 探活** → 执行 `setup_cmd`/内置 `cases`（统一 `expected.*`：`json_equals`/`lists`/`lengths`/`order`/`not_null`/`text_contains`/`text_not_contains`）/`http_suite`/`verify_cmd` → `finally` 跑 `cleanup_cmd` + 终止受管进程树（Windows Job Object / POSIX 进程组）→ 轮询核实端口释放。严禁拆成“独立启服 + 多轮 curl + 独立停服”或用 3s 短超时轮询慢 Swagger。
2. 复用已有实例前须共同核实 PID、启动时间、工作目录、命令行与监听地址，缺一项或查询被拒则不得复用；目标端口已占用时先查归属，禁止覆盖 PID 或重复启服。
3. 业务断言须核对真实返回字段与持久化结果（HTTP 200 与编译通过不等于业务通过）。L2 多接口报告通过 `service_verify.py` 的 `http_suite` 字段或直接调用 `scripts/http_suite.py` 生成，详见 [测试结果](test-report.md)。

## 命令风险与其他技术栈

- R0 只读/版本/哈希直接执行；R1 本地构建/测试核对配置与副作用；R2 隔离写入/临时文件须清理；R3 外网、生产配置、DDL、修改/删除非本任务已有业务数据及不可逆操作须单独授权。
- 类库用已有测试，前端用 lint/typecheck/build/e2e，桌面验证构建与核心逻辑（无法自动验证的界面标人工验收）。

## 数据库授权与收尾核验

- 仅在已获授权的测试库或业务接口写入带唯一前缀的测试数据。结束时按前缀和实际归属物理清理，核实残留为 0。归属存疑保留现场。生产库禁止直连写入。
- 端口释放可通过 `service_verify.py run` 自动校验或 `service_verify.py check-ports --ports <列表>` 独立复核；需核对 UDP 时在 PowerShell 5.1 用 `[System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveUdpListeners()` 精确匹配。查询失败记为未核实，不得据此声称已释放。
