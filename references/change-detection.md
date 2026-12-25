# 变更集和测试代码检测

兼容阶段可执行 `checkpoint.py check --root <项目> --task-id <任务> --diagnostics`：仅附加 `diagnostics`，默认输出、快照、generation 和阻断条件不变。`shadow_detection.paths` 列出具体计划/授权路径及 Git 已跟踪路径中未进入当前清单的文件，遵守扫描根、不穿越链接、不展开通配符、不扫描整个忽略目录。`present_without_baseline` 表示当前存在但没有可用清单基线，不能据此断言本次修改；`missing_without_baseline` 也不能证明本次删除。核实归属和生成物后再制定启用检测的方案，不自动升级阻断。`timing_ms` 提供读取扫描和总耗时，仅供定位瓶颈。

L1/L2 审查全部当前变更。检查点 v3 自动生成基线快照；Git 项目只重算状态候选和上轮变化文件，非 Git 项目全量扫描兜底。Git 命令由工具按 NUL 解析，普通 diff 会漏暂存和未跟踪文件。

```text
git --no-optional-locks status --porcelain=v1 -z --untracked-files=all --renames
git diff --name-status -z --find-renames
git diff --cached --name-status -z --find-renames
git ls-files -z --others --exclude-standard
```

保留路径、暂存与工作区差异、新增、删除、重命名两端、未跟踪及任务写入的忽略文件。按启动分支、HEAD、内容哈希和任务清单区分用户已有与本次修改，两者均审查。Git HEAD 在任务期间变化时停止；切换分支通常会同时改变 HEAD。非 Git 用启动与当前同范围清单，按相对路径排序，比较路径和 SHA-256，跳过 `.lxl-skills`、依赖、缓存、构建产物及目录链接。不可仅凭大小和时间判断。

任务开始前已有的未跟踪文件若被用户明确删除，且不属于本任务授权范围，按[状态工具](templates.md)使用 `ack-baseline-deletion` 校正基线并保留审计记录。该路径只进入 `acknowledged_since_checkpoint`，不再作为待审查业务变化；已跟踪文件或授权范围内文件必须走正常变更审查。

新任务在同一状态文件中保存基线和当前清单，每次校验数量与摘要。历史外部清单按原路径读取，实际变更由工具计算。

测试分支只看本任务。按测试项目、运行器配置和引用关系判断。线索包括 `test/`、`tests/`、`spec/`、`__tests__/`、`fixtures/`、`snapshots/`、`*.test.*`、`*.spec.*`、`*_test.*`、`test_*.*`。新增未跟踪测试、删除用例、夹具、快照、测试数据、辅助类、改变覆盖、执行或断言的配置均算，样例和生产配置按用途核实。

记录路径、变更类型和依据。L2 有测试变更 `true` 走额外两关，核实无变更 `false` 直接正式验证，缺基线或归属不明 `unknown` 先补查或逐个提问，未核实前不得正式测试。
