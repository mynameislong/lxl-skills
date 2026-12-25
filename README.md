# lxl-skills

**lxl-skills** 是一套面向 Codex 和 Claude Code 的中文软件开发技能。你可以让它结合需求文档、截图和项目代码定位问题，确认方案后再修改代码、运行测试并核对业务结果。

[使用手册](USAGE.md) · [技能规则](SKILL.md) · [更新记录](CHANGELOG.md) · [MIT 许可](LICENSE)

## 安装

准备好 Codex 或 Claude Code。内置检查点和验收脚本需要 **Python 3.11+**，批量接口验收默认使用 **curl**。构建和运行业务项目还需要该项目所用的开发环境。

先把仓库克隆到一个可以长期保留的目录。Codex 安装时优先链接到这个目录，Claude Code 使用独立副本。

```sh
git clone https://github.com/mynameislong/lxl-skills.git
cd lxl-skills
```

按操作系统选择一组命令。第一条安装技能，第二条检查安装路径和文件一致性。

**Windows PowerShell**

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1 -Doctor
```

**macOS 或 Linux（Bash）**

```bash
bash ./scripts/install.sh
bash ./scripts/install.sh --doctor
```

## 第一次使用

安装完成后，在**要开发的业务项目目录**打开新会话。技能需要显式调用。下面的示例使用只读分析模式，适合先熟悉项目。

**Codex**

```text
$lxl-skills analyze 找到项目中的一个分页接口，说明查询条件、总数计算和返回结构，标出相关代码位置。
```

**Claude Code**

```text
/lxl-skills analyze 找到项目中的一个分页接口，说明查询条件、总数计算和返回结构，标出相关代码位置。
```

如果你发现筛选后的总数有误，可以继续提出具体的修复要求。把示例中的物料列表换成你的实际接口。

```text
$lxl-skills fix 修复物料列表按供应商筛选后总数仍显示全部物料数量的问题。
请保留现有接口参数和返回结构，验证筛选结果、翻页和无匹配记录三种情况。
```

技能会先定位原因，列出改动范围与验收方法，等你确认方案后再实施。假设有 23 条匹配记录、每页 20 条，验收时应核对两页分别返回 20 条和 3 条，两次总数均为 23，且记录没有重复。

## 常用模式

在 `$lxl-skills` 或 `/lxl-skills` 后写模式和需求。也可以保留调用前缀，省略模式，让技能先只读调查，再选择模式。

| 模式 | 用途 | 示例 |
| --- | --- | --- |
| `analyze` | 只读分析需求或代码 | 对照需求文档和截图，列出与当前实现的差异 |
| `review` | 只读审查已有改动 | 检查本次改动对旧版调用方的影响 |
| `dev` | 开发新功能 | 给订单列表增加按供应商编码筛选的功能 |
| `fix` | 定位并修复缺陷 | 修复筛选后分页总数错误 |
| `refactor` | 保持现有行为，调整实现 | 合并列表和导出的重复筛选逻辑 |
| `test` | 独立验收 | 验证订单查询的日期边界和空结果 |
| `status`、`resume`、`cancel` | 查看、继续或取消任务 | 先用 `status` 查询，再用 `resume <taskId>` 续办 |

## 确认方案前需要了解的操作

- **先核对测试环境。** 确认方案后，技能默认可按目标服务的 `appsettings.json` 构建、启停本任务服务，写入带唯一前缀的测试数据，验收后物理删除这些数据并核对残留。若只允许读取数据，请在需求里注明“只读验证”。缺少该配置或目标为生产环境时，默认授权不适用。
- **建表、加列默认交付 SQL 脚本，供你手动执行。** 技能会先参考项目现有表结构和实体映射。委托 AI 执行结构变更或修改已有业务数据，各需单独明确授权。[建表与改表规则](references/database-schema.md) · [PostgreSQL 规范](references/database-postgresql.md)
- **扩大文件范围、修改生产配置、新增依赖、部署发布以及 Git 提交、推送和合并均需单独确认。** [授权边界](SKILL.md#核心执行边界)

## 在哪里查看结果

轻量任务（L1）直接在会话里汇报改动、验证结果和限制。常规或高风险任务（L2）在业务项目目录保存进度和交付报告。涉及库存、金额、权限、并发等高风险改动时，技能会安排独立审查和独立验收。

| 路径 | 内容 |
| --- | --- |
| `.lxl-skills/state/<taskId>.md` | 在办任务的检查点，用于中断后续办 |
| `.lxl-skills/deliveries/<taskId>.md` | 审查结论、验收证据、清理结果和已知限制 |

## 更新

回到克隆的 `lxl-skills` 目录，执行 `git pull --ff-only` 获取更新，再按平台同步安装副本。

| 平台 | 预览同步 | 执行同步 |
| --- | --- | --- |
| Windows PowerShell | `.\scripts\install.ps1 -Sync -DryRun` | `.\scripts\install.ps1 -Sync` |
| Bash | `bash ./scripts/install.sh --sync --dry-run` | `bash ./scripts/install.sh --sync` |

同步完成后，在业务项目中新开会话使用新版。自定义安装路径、备份和卸载步骤见[安装和查版本](USAGE.md#安装和查版本)。

## 许可

本项目采用 [MIT License](LICENSE)。
