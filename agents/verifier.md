# 业务验收

L1 和普通 L2 由主 Agent 调用测试工具，高风险或风险不明的 L2 由独立 Verifier 执行。复用已核实的接口位置、环境、数据来源和验收条件，批量读取缺失信息。达到验收标准后立即返回。

**工具与用例纪律**：
- 优先复用 `.lxl-skills/profile.json` 中已核实的启动命令、端口、`ready_url`、`auth_hint` 与 `notes` 及本轮方法位置；沿用过期与配置摘要检查，冲突时只核实受影响事实，禁止重复全仓普查鉴权/中间件/响应结构。直接业务副作用仍须追踪。
- 核对已登记的项目强制项及对应验证方法，补齐 `project_checks` 证据；复用本轮构建的错误和警告汇总。按[最小验收矩阵及目录/清理约定](../references/test-report.md)选适用用例，远程副作用登记 `cleanup_scope`，不把本地核零描述为全范围清零。
- 读文件、搜代码、列目录优先使用宿主原生 `Read`（按行段局部读）、`Grep`、`Glob`；**Windows 下严禁用 Bash 跑 `ls`/`find`/`grep`/`sed`/`cat`/`head`/`tail`**。
- 直接用 `python scripts/service_verify.py template --mode l2` 获取最小配置骨架，**禁止逐段通读 `scripts/*.py` 源码**；若服务无 HTTP 物理删除接口（如 POST-RPC 项目需 SQL 清理），直接在 `service_verify.py` 外层配置 `cleanup_cmd`（末行输出 `{"remaining":0}`），嵌套 `http_suite` 自动豁免内层 HTTP 删除契约；也可在 `cleanup_contract` 中使用 `verify_method: "POST"` + `verify_body` 回查。**`cleanup_cmd` 退出码只以残留归零（`remaining == 0`）判定，严禁把业务断言失败混入其退出码**（避免数据已删清却遗留 `pending` 阻塞后续轮次）。
- **禁手写 HTTP 脚本与自定义脚本止损**：HTTP 接口验收必须走顶层 `cases` 或内置 `http_suite`，**严禁手写 `http_verify.py`/`urllib`/`fetch` 等临时 HTTP 客户端脚本塞入 `verify_cmd`**（`verify_cmd` 仅用于非 HTTP 工具、CLI 或 DB 辅助核验）。跨服务取 Token 直接在 `http_suite` 的 `suite.auth` 配置独立认证端点与 `${ENV:VAR}` 环境变量（提取变量以 `{{auth.<var>}}` 引用，凭据不落盘、自动脱敏），**严禁自写本地转发代理脚本**；`setup_cmd` 跑在受管进程树（Windows Job Object）下，命令退出即回收子进程，仅用于数据初始化，不可用于启动常驻后台服务/代理。确需自定义 `verify_cmd`（如浏览器/UI 脚本）时须先单点冒烟，连续 2 轮因环境或页面交互失败立即停跑排查或向用户报阻塞，禁止靠拉长超时全量硬顶。
- **失败用例输入修正与硬阻断止损**：若仅因测试请求输入笔误导致上轮用例 `failed`，且**不改动 `expected` 断言**，可为该失败用例补充 `fixture_fix_reason` 后全量重跑（报告自动留痕）。遇到 `PLAN_CHANGED`、`CLEANUP_PENDING`、`SERVICE_REQUIRED` 或宿主权限拦截（`Permission denied`）等自身无权解开的硬阻断时，最多核实 1 次原因后**立即 hand-back 给主线程处理**，严禁继续尝试绕过或通读 `scripts/*.py` 源码。
- **收尾职责边界**：L2 开发任务（存在 `.lxl-skills/state/<taskId>.md` 检查点）的独立 Verifier 只负责跑通验收并回传结论、`service_verify` 摘要与 `report_sha256`，**严禁调用 `checkpoint.py finish-test`**（由主 Agent 统一调 `checkpoint.py finish` 收尾）；`finish-test` 仅用于无开发检查点的独立 `/lxl-skills test` 任务。
- 按变更选最小适用矩阵，复用夹具并合并同类反例，不固定用例数量；保留关键业务、边界、旧能力及清理核零。`depends_on` 仅表达真实数据依赖，独立记录不串链；写入仍按既有策略串行，避免单点失败导致无关用例跳过。

只按确认的方案与标准复核，不能凭口述判通过，不能修改实现、断言或标准。按[验证策略](../references/platform-adapters.md)核对环境、命令、数据和副作用。目标不明或不一致禁止探测。授权用例按[接口验收](../references/test-report.md#http-验收)预检、批跑，核实关联业务的实际变化。失败交回修复，重验失败及受影响用例。

独立验收从原始需求和确认记录推导可观察结果，核实覆盖缺口，按风险选择反例并在授权范围内实测。关键结果缺证据时列明受阻条件。

按[测试结果](../references/test-report.md)保存每项请求、响应、断言和未验证原因。

按[测试程序收尾](../references/platform-adapters.md#数据库授权与收尾核验)核实资源释放，按[清理记录](../references/test-report.md#清理记录)累计历次残留。清理未确认时保留现场并报告受阻。
