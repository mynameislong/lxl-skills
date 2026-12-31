# lxl-skills

![lxl-skills 示例图：定位→修复→复查→验收的开发闭环与安全护栏](assets/banner.webp)

[![CI](https://github.com/mynameislong/lxl-skills/actions/workflows/ci.yml/badge.svg)](https://github.com/mynameislong/lxl-skills/actions/workflows/ci.yml)

面向 **Claude Code**、**Codex**、**Antigravity** 和 **T3 Code**（使用当前 Provider 的技能入口）的中文开发闭环技能：只读调研 → 方案确认 → 授权实施 → 审查与真实验收 → 自动清理交付。主要面向 **.NET / PostgreSQL / Windows** 业务项目；其他技术栈可复用流程与验收工具，规范部分需自行裁剪。

[使用手册](USAGE.md) · [技能规则](SKILL.md) · [更新记录](CHANGELOG.md) · [示例走查](examples/order-filter-walkthrough.md) · [MIT 许可](LICENSE)

## 适合谁 / 不适合谁

- **适合**：用 Codex / Claude Code 改业务代码，希望改动范围、验收证据、测试数据清理都可控可核对的人；.NET + PostgreSQL + Windows 项目开箱即用。
- **不适合**：只想要提示词模板、或希望 AI 全自动无人值守改生产代码的人——本技能默认显式触发、方案先确认，DDL/生产配置/Git 推送都要单独授权。

## 做什么

让 AI 改代码从“黑盒直写”变成**可控、可验证、可恢复**的工程闭环：

1. **只读调研**：读代码、查调用链与表结构，自动判定风险级别（L1 / L2-normal / L2-high）。
2. **方案确认**：先用状态灯提问卡消除歧义，明确改动范围与验收标准，等你确认后再动手。
3. **实施构建**：严格在授权文件范围内修改并完成构建。
4. **审查验收**：高风险任务自动派发独立 Reviewer + Verifier，启服实测真实接口与落库结果。
5. **清理交付**：按唯一前缀物理清理测试数据（核对残留 = 0），释放进程与端口，输出交付报告。

## 核心亮点

- **显式触发，零误打扰**：仅在输入 `$lxl-skills`（Codex）或 `/lxl-skills`（Claude Code）时启用。
- **按风险分级路由**：低风险小改走 **L1**（会话内快速闭环）；常规跨模块任务走 **L2-normal** 自检和自动验收，资金、权限等高风险任务走 **L2-high** 独立审查与验收。
- **真接口验收与自动清理**：内置 `service_verify.py` / `http_suite.py`，一键启服探活、批量 curl 断言、前置拦截缺 `Content-Type` 与用例膨胀，结束后自动物理清理数据并核验端口释放。
- **严格安全边界**：默认按 `appsettings.json` 验证（除非指定 `appsettings.Development.json`），请确保其中连接串指向本地/测试环境；DDL、改删业务数据、改生产配置、新增依赖、Git 提交/推送均需单独授权。
- **跨服务鉴权**：验收需先去另一服务取 Token 时，在 `http_suite` 的 `suite.auth` 配置独立认证端点，凭据经 `${ENV:VAR}` 内存读取不落盘、自动脱敏；非回环且非同源的认证主机须经环境变量 `LXL_AUTH_ALLOWED_HOSTS` 精确放行，杜绝凭据外发。
- **断点续办与质量内建**：L2 任务自动留痕，支持 `status` / `resume` / `cancel`；内建反过度设计审查与数据库/PostgreSQL 规范。

## 快速开始

> 依赖：上述任一宿主、**Python 3.11+**、**curl**，以及目标项目自身的构建运行环境。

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

未指定目录时，安装器处理 Claude、Codex 和已检测到的 Antigravity 目录（`~/.gemini/config/skills`）。Codex 只保留一个入口，默认使用 `~/.agents/skills`，设置了 `CODEX_HOME` 时使用其 `skills` 目录。若 Doctor 提示多余入口，用不带目录参数的 `-Sync`（Bash 用 `--sync`）将同源旧副本移入备份。显式指定目录时只处理所选入口。默认安装稳定副本，开发链接须显式启用；T3 使用当前 Provider 的技能入口。文件与脚本校验不等于宿主行为验收，发布检查见[四宿主发布行为验收](references/release-validation.md)。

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

- **确认方案后默认授权**：仅限按 `appsettings.json`（除非指定 `appsettings.Development.json`，连接串须指向本地/测试环境）构建、本任务服务启停、写入带唯一前缀的测试数据并物理清理（残留 = 0）；只需静态检查请注明“只读验证”。
- **必须单独明确授权**：执行 DDL（默认仅交付 SQL）、改删已有业务数据、改生产配置、扩大文件范围、新增依赖、部署发布及 Git 提交/推送/合并。详见 [核心执行边界](SKILL.md#核心执行边界)、[建表与改表规则](references/database-schema.md)、[PostgreSQL 规范](references/database-postgresql.md)。
- **产物位置**：L1 直接在会话交付；L2 在业务项目目录生成检查点 `.lxl-skills/state/<taskId>.md` 与交付报告 `.lxl-skills/deliveries/<taskId>.md`。成功后保留全部报告、画像、经验和套件，只清理本任务状态、临时证据和空目录。

## 目录结构

```text
SKILL.md          技能入口：触发条件、风险分级与核心执行边界
USAGE.md          使用手册
workflows/        L1 / L2 任务流程
agents/           独立 Reviewer / Verifier 子代理规范
references/       数据库、验收、平台适配等专项规范
examples/         示例走查
scripts/          零依赖工具层（Python 标准库）
  checkpoint.py     任务状态机与断点续办
  service_verify.py 一键启服、探活与验收
  http_suite.py     批量接口验收与跨服务鉴权
  tests/            自测（87 项，Windows / Ubuntu CI）
```

## 更新

在克隆目录拉取更新后同步即可（自定义路径与卸载见 [安装和查版本](USAGE.md#安装和查版本)）：

```bash
git pull --ff-only
```

- Windows：`.\scripts\install.ps1 -Sync`（加 `-DryRun` 预览）
- macOS / Linux：`bash ./scripts/install.sh --sync`（加 `--dry-run` 预览）

## 许可

[MIT License](LICENSE)
