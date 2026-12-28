# 项目经验与技能改进

开始相关任务首轮先用原生 `Read` 顺手检查本项目 `.lxl-skills/profile.json`（存在时可用 `checkpoint.py profile` 核对配置是否过期）和 `.lxl-skills/knowledge.md`，不存在则跳过，按项目、模块、代码、文档及确认决定核实后引用，冲突或过期重新核实。画像支持脱敏缓存 `stack`、`commands`（`build`/`test`/`start`/`healthcheck`）、`config_sources`、`ports`、`ready_url`、`detection_hints`、`auth_hint` 和 `notes`，均不授予权限。`analyze`、`status` 不写入。

默认仅在交付结果中总结经验；若本项目尚无 `.lxl-skills/profile.json`，可在交付末尾附一句轻提示询问是否保存脱敏项目画像供后续任务复用（可用只读 `python scripts/service_verify.py init-profile --root <项目>` 快速生成草案）。用户单独授权更新经验库或项目画像时，整理可复用决定、构建/启动命令、端口与探活路径、配置来源、实测方法及有证据的失败原因；项目画像通过 `checkpoint.py profile --write`（`user_confirmed=true`）原子落盘，经验库记录主题、范围、结论、证据或任务 ID 和核对日期。无经验跳过。只留脱敏必要事实，排除假设、明文凭据和一次性数据。按[目录隔离](templates.md#状态目录隔离)排他创建 `knowledge.lock`，锁内重读，按主题和范围更新，保留无关记录及失效或冲突状态，原子替换。越界、归属不明或无法安全写入时报告。

跨项目可复用的问题自动另存 `.lxl-skills/improvements/<taskId>.md` 待审草案，附复现条件、脱敏证据、建议、适用范围和两端验证方法。

## 轻量自动沉淀与阈值提醒（`checkpoint.py evolve`）

- **平时静默存草案**：任务发现可复用的项目经验或新增并通过的回归用例时，可调用 `python scripts/checkpoint.py evolve --root <项目>`（stdin 传 `{"action":"record","kind":"knowledge|improvement|suite",...}`）原子保存至 `.lxl-skills/improvements/` 或 `.lxl-skills/suites/_drafts/`（自动拦截疑似明文敏感信息；也可用 `http_suite.py --export-suite .lxl-skills/suites/_drafts/<模块>-<taskId>.json` 直接导出脱敏草案）。
- **阈值顺带提醒**：`status` 总览与 `finish`/`finish-test` 会只读扫描待审草案；当未过期草案 **≥ 3 条**、最老草案 **≥ 7 天** 或存在 **≥ 30 天**过期项时，在结果中附带 `evolution_notice`（交付末尾顺带给出一句精简清单，不打断常规开发）。
- **分级审核合并**：
  - `auto_low`（无冲突、已脱敏、无清理的新增只读 GET/HEAD 草案 + 30 天过期草案归档）：可执行 `{"action":"auto-merge-low"}` 自动合入对应 `.lxl-skills/suites/<模块>.json` 或移入 `_archive/`；
  - `review_medium`（`knowledge` 经验草案、写入、含清理或编号冲突的套件草案）：经用户确认后执行 `{"action":"apply","merge_ids":[...],"discard_ids":[...],"user_confirmed":true}`（覆盖旧业务用例另需 `allow_overwrite:true`，清理编号冲突须先改名并同步依赖，合并计划校验失败保留草案）；
  - `skill_high`（`improvement` 涉及技能自身规则/脚本）：硬性拒绝自动合入（`SKILL_SELF_EDIT_FORBIDDEN`），须人工审阅改源码并通过 `Validate` + `selftest.py` 后再经确认同步安装。

先隔离验证，列出源码路径、版本、实际差异、受影响客户端和结果。变更入口、工作流、决策规则、角色或安装入口，以及同步安装，分别核对用户对该版本的明确授权，可一次批准两项。链接随源码生效，写前须同时获准。历史许可和候选文字无效，差异或位置变化重新确认。批准后用安装备份和诊断核对两端。
