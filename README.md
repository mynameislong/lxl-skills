# lxl-skills

面向 **Codex** 和 **Claude Code** 的中文开发闭环技能：只读调研 → 方案确认 → 授权实施 → 审查与真实验收 → 自动清理交付。

[使用手册](USAGE.md) · [技能规则](SKILL.md) · [更新记录](CHANGELOG.md) · [MIT 许可](LICENSE)

## 做什么

让 AI 改代码从“黑盒直写”变成**可控、可验证、可恢复**的工程闭环：

1. **只读调研**：读代码、查调用链与表结构，自动判定风险级别（L1 / L2-normal / L2-high）。
2. **方案确认**：先用状态灯提问卡消除歧义，明确改动范围与验收标准，等你确认后再动手。
3. **实施构建**：严格在授权文件范围内修改并完成构建。
4. **审查验收**：高风险任务自动派发独立 Reviewer + Verifier，启服实测真实接口与落库结果。
5. **清理交付**：按唯一前缀物理清理测试数据（核对残留 = 0），释放进程与端口，输出交付报告。

## 核心亮点

- **显式触发，零误打扰**：仅在输入 `$lxl-skills`（Codex）或 `/lxl-skills`（Claude Code）时启用。
- **按风险分级路由**：低风险小改走 **L1**（会话内快速闭环）；跨模块或高风险（DDL、资金/库存、权限、并发）走 **L2**（检查点 + 独立审查 + 独立验收）。
- **真接口验收与自动清理**：内置 `service_verify.py` / `http_suite.py`，一键启服探活、批量 curl 断言、前置拦截缺 `Content-Type` 与用例膨胀，结束后自动物理清理数据并核验端口释放。
- **严格安全边界**：默认仅按 `appsettings.json` 本地验证（除非指定 `appsettings.Development.json`）；DDL、改删业务数据、改生产配置、新增依赖、Git 提交/推送均需单独授权。
- **断点续办与质量内建**：L2 任务自动留痕，支持 `status` / `resume` / `cancel`；内建反过度设计审查与数据库/PostgreSQL 规范。

## 快速开始

> 依赖：**Codex** 或 **Claude Code**、**Python 3.11+**、**curl**，以及目标项目自身的构建运行环境。

### 1. 安装

```bash
git clone https://github.com/mynameislong/lxl-skills.git
cd lxl-skills
```

**Windows（PowerShell）**

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1 -Doctor
```

**macOS / Linux（Bash）**

```bash
bash ./scripts/install.sh
bash ./scripts/install.sh --doctor
```

### 2. 使用

在**目标业务项目目录**打开新会话，显式调用技能（省略模式时自动先只读调查再定级）：

```text
# Codex
$lxl-skills analyze 梳理当前目录需求文档、截图和代码的差异
$lxl-skills dev 给订单列表增加按供应商编码筛选

# Claude Code
/lxl-skills fix 修复列表筛选后分页总数不准的问题
/lxl-skills review 检查当前未提交改动的风险与边界
```

### 3. 常用模式

| 模式 | 作用 |
| --- | --- |
| `analyze` / `review` | 只读分析需求与代码 / 审查已有改动（不改文件、不启服） |
| `dev` / `fix` / `refactor` | 开发新功能 / 修复缺陷 / 保行为重构 |
| `test` | 独立接口与业务验收（发现缺陷交由你决定是否修复） |
| `status` / `resume` / `cancel` | 查询进度 / 续办中断的 L2 任务 / 安全取消并清理资源 |
| `evolve` | 审阅并合并项目沉淀的待审经验与回归草案 |

## 授权边界与交付物

- **确认方案后默认授权**：仅限按 `appsettings.json`（除非指定 `appsettings.Development.json`）本地构建、本任务服务启停、写入带唯一前缀的测试数据并物理清理（残留 = 0）；只需静态检查请注明“只读验证”。
- **必须单独明确授权**：执行 DDL（默认仅交付 SQL）、改删已有业务数据、改生产配置、扩大文件范围、新增依赖、部署发布及 Git 提交/推送/合并。详见 [核心执行边界](SKILL.md#核心执行边界)、[建表与改表规则](references/database-schema.md)、[PostgreSQL 规范](references/database-postgresql.md)。
- **产物位置**：L1 直接在会话交付；L2 在业务项目目录生成检查点 `.lxl-skills/state/<taskId>.md` 与交付报告 `.lxl-skills/deliveries/<taskId>.md`。成功后保留全部报告、画像、经验和套件，只清理本任务状态、临时证据和空目录。

## 更新

在克隆目录拉取更新后同步即可（自定义路径与卸载见 [安装和查版本](USAGE.md#安装和查版本)）：

```bash
git pull --ff-only
```

- Windows：`.\scripts\install.ps1 -Sync`（加 `-DryRun` 预览）
- macOS / Linux：`bash ./scripts/install.sh --sync`（加 `--dry-run` 预览）

## 许可

[MIT License](LICENSE)
