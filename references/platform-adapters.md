# 验证策略

方案前按需核对启动项目、构建与测试命令、配置、路由和清理范围。优先复用已有工具。授权统一依照[核心执行边界](../SKILL.md#核心执行边界)。

## 配置与环境

- **默认走目标服务 `appsettings.json`，除非用户明确指定走 `appsettings.Development.json`**。仅从已选定的配置文件提取必要配置；含 BOM 或 `//`、`/* */` 注释时，统一用 `python scripts/service_verify.py parse-config --file <路径>` 脱敏解析，禁止手写正则 `re.sub`。未获指定时禁止用环境变量或额外文件补齐覆盖，严禁输出明文凭据、连接串、Cookie 或 Token。
- **ASP.NET Core 等带 `Properties/launchSettings.json` 的项目**：默认走 `appsettings.json` 时，启动必须加 `--no-launch-profile`（避免默认走 `Development` 覆盖加载 `appsettings.Development.json`）；仅在用户明确指定走 `appsettings.Development.json` 时，才使用 `Development` 配置启动。缺配置、目标不明或生产环境时停止。发请求前以启动记录、进程与监听核实目标一致。
- **DDL 授权严格绑定已核对的唯一目标库**：若启动或核对过程中发现配置指向了另一套数据库，必须立即停止并请用户确认，严禁未经重新授权对第二个库顺手执行 DDL。

## Web API 与一键闭环验收

1. **优先用 `scripts/service_verify.py run --input -`**（`template --mode l1|l2` 查看最小模板，支持 `--profile` 自动注入未过期画像）：内置端口预检 → 启服（重定向日志，防 Windows Git Bash 句柄挂起）→ **TCP 优先 + 15s 默认 HTTP 探活** → 执行 `setup_cmd`/内置 `cases`（统一 `expected.*`：`json_equals`/`lists`/`lengths`/`order`/`not_null`/`text_contains`/`text_not_contains`）/`http_suite`/`verify_cmd` → `finally` 跑 `cleanup_cmd` + 强杀进程树（Windows `taskkill /T /F`）→ 轮询核实端口释放。严禁拆成“独立启服 + 多轮 curl + 独立停服”或用 3s 短超时轮询慢 Swagger。
2. 复用已有实例前须共同核实 PID、启动时间、工作目录、命令行与监听地址，缺一项或查询被拒则不得复用；目标端口已占用时先查归属，禁止覆盖 PID 或重复启服。
3. 业务断言须核对真实返回字段与持久化结果（HTTP 200 与编译通过不等于业务通过）。L2 多接口报告通过 `service_verify.py` 的 `http_suite` 字段或直接调用 `scripts/http_suite.py` 生成，详见 [测试结果](test-report.md)。

## 命令风险与其他技术栈

- R0 只读/版本/哈希直接执行；R1 本地构建/测试核对配置与副作用；R2 隔离写入/临时文件须清理；R3 外网、生产配置、DDL、修改/删除非本任务已有业务数据及不可逆操作须单独授权。
- 类库用已有测试，前端用 lint/typecheck/build/e2e，桌面验证构建与核心逻辑（无法自动验证的界面标人工验收）。

## 数据库授权与收尾核验

- 仅在已获授权的测试库或业务接口写入带唯一前缀的测试数据。结束时按前缀和实际归属物理清理，核实残留为 0。归属存疑保留现场。生产库禁止直连写入。
- 端口释放可通过 `service_verify.py run` 自动校验或 `service_verify.py check-ports --ports <列表>` 独立复核；需核对 UDP 时在 PowerShell 5.1 用 `[System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveUdpListeners()` 精确匹配。查询失败记为未核实，不得据此声称已释放。
