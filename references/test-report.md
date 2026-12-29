# Markdown 测试结果与 HTTP 验收

会话先给结论，再列改动、构建与业务验证、限制和清理结果；关键验证受阻时写明未验证项、原因与恢复条件。L1 会话保留必要证据，L2 与独立测试将明细合并为一份综合报告（`.lxl-skills/deliveries/<taskId>.md`）。

## HTTP 验收

- **优先入口**：需启停服务并生成 L2 交付报告时，在 `scripts/service_verify.py run --input -` 中配置 `http_suite` 一站式闭环（`service_verify.py template --mode l2` 或 `--scenario write-read` 取模板，**禁止通读 `scripts/*.py` 源码猜字段**）；服务已在运行时直接调 `python scripts/http_suite.py --root <项目> --input -` 传 `{"suite":{...}}`。至少 3 个用例优先批跑，1～2 个独立请求可直接用已授权 curl。
- **核心字段**：`task_id`、`requirement_revision`、`base_url`、`config_source`（支持 `appsettings*.json`、`application*.yml/yaml/properties`、`config*.json/yaml/toml`、`.env*`、`settings.py`、`pyproject.toml`、`package.json`）、`report`、`cases`、`redact`、`delivery`（可选）。单用例必填唯一 `id`、`acceptance_id`、`name`、`mode`（`read_only`/`write_isolated`/`shared_fixture`/`dependent`）、`method`、`path`、`expected`；有依赖填 `depends_on`。超过 8192 字符响应展示节选，断言用完整正文。本机回环默认启用 `--noproxy *`（`noproxy: false` 可关）。
- **用例规模与预检**：按必验项设计（15～25 个仅供参考，默认上限 30，超限需 `--base-suite` 或 `allow_large_suite: true`）。批跑前预检一个代表性请求（写接口须含 JSON 写预检）；JSON `body` 须显式设置 `Content-Type`。预检失败先修输入，写请求可能已生效时先查实际状态。
- **预算与并发**：`suite.batch_timeout_seconds` 默认 300 秒；嵌套 `http_suite.timeout` 至少为 `batch_timeout_seconds + min(30, batch_timeout_seconds) + 15`（默认 345）。独立只读用例并发，写入/共享夹具/依赖用例串行；连续 3 次连接/解析失败（curl 6/7）停止派发；前置失败或跳过时逐层跳过依赖项。
- **嵌套与重验规则**：嵌套执行中报告暂存于 `.lxl-skills/evidence/`，待外层清理与端口释放确认后一次性渲染最终报告；同版本已用嵌套批测的后续须用 `service_verify` 完整重验，传给 `finish` 的 `service_verify` 须为执行器原始 `result`。服务内置用例须声明状态码与断言，查询 POST 标 `mode=read_only`，使用 `setup_cmd`/`verify_cmd` 须声明布尔 `data_writes`，有写入必须配 `cleanup_cmd`（末行输出实测 JSON `{"remaining":0}`）。

```markdown
---
artifact: test_report
task_id: <taskId>
requirement_revision: <版本>
http_status_required: true
result: passed|failed
passed: <数量>
failed: <数量>
skipped: <数量>
---
# 测试结果
任务、需求版本、时间、环境、配置路径、启动与运行证据、通过/失败/未验证数及影响

## 用例编号和功能
- 稳定验收编号（如 AC-01）、前置数据来源、脱敏请求/响应、预期与实际逐项对比、结论与依据
```

## 业务断言与增量重验

- **统一 `expected` 契约**：`expected.status` 必填（100～599 整数或非空列表）；除 `{"status":204,"empty_body":true}` 外，须至少一项非空业务断言：`json_equals`、`text_contains`、`text_not_contains`、`lists`（如 `{"data.items":{"count":2,"all":{"status":"approved"},"unique":"id"}}`，空列表写 `count:0`）、`lengths`、`order`、`not_null`。
- **增量与跨版本重验**：增量重验设 `suite.incremental=true` 与上轮 `suite.report_sha256`，提交受影响用例及 `depends_on` 上下游，合并已有清理与不可删除残留记录；默认仅列失败/跳过项，`--details` 列全量摘要。变更标准或新需求版本须用新版本号 + 上轮摘要全量重验（保留 `<taskId>.r<旧版本>.md`），不可复用旧版通过结论。
- **套件沉淀**：`--export-suite .lxl-skills/suites/<模块>.json` 在全量通过后原子导出脱敏用例；`--base-suite` 合并历史回归套件。

## 清理记录

- **写用例与清理绑定**：写用例须 `extract` 本次记录 ID，在顶层 `cleanup` 中用 `run_if_extracted` 或 `run_if_passed` 关联（`{{caseId.varName}}`，命中 `extract_secret`/敏感名/认证头自动脱敏），即使中间断言失败仍按序执行清理；并绑定 `cleanup_contract`（默认 GET `{"verify_path":"/items?name={id}","count_path":"remaining"}`，列表用 `list_path`；POST-RPC 追加 `"verify_method":"POST","verify_body":{...}`）。无 HTTP 物理删除接口时，外层 `service_verify.py` 配 `cleanup_cmd`（末行输出 `{"remaining":0}`）即可托管嵌套写用例清理。
- **互斥与中断现场**：同任务批测/交付互斥；发现 `.lxl-skills/deliveries/.suite-*.running` 时先核实执行器已退出、核对目标与残留，经授权清理并归档标记后再全量验收，禁止移动活动锁或直接签发旧报告。
- **待核实残留核销**：清理失败或归属未确认时进入 `cleanup_pending`（跨增量/全量/版本保留）。核清后提交最新 `suite.report_sha256`，在 `cleanup` 中用只读回查关联 `"resolves_cleanup":"<编号>"` 与 `"residual_check":{"owner":"<标识>","count_path":"remaining"}`（或 `list_path`）断言数量为 0；获准重试无请求体 DELETE 时填 `retry_cleanup` 后仍须独立回查。
- **收尾核验**：报告须累计本轮及历次重验的测试数据清理与不可删除残留，分别记录进程、子进程、监听端口（`check-ports` 核实 IPv4/IPv6 回环 TCP，`unknown` 不视为已释放）和临时文件状态。

## 独立 HTTP 验收

仅适用于无开发检查点的独立 `/lxl-skills test` 任务：全量 `result=passed` 且清理完成后执行 `python scripts/checkpoint.py finish-test --root <项目> --task-id <taskId>`（stdin 传 `requirement_revision`、`report_sha256` 及清理字段）。**L2 开发任务（含 L2-high 独立 Verifier）严禁调用 `finish-test`，统一由主 Agent 调 `checkpoint.py finish` 收尾。**
