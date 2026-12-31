# L1 轻量开发（无状态极速速查）

> 按入口定级与授权。L1 默认免检查点，按需读取相关专项规范。[核心执行边界](../SKILL.md#核心执行边界)

## 1. 快速调查与画像复用

- 查直接代码和调用方，足以确定改动范围及验收条件后结束调查。
- 首轮先用原生 `Read` 查 `.lxl-skills/profile.json`（不存在即跳过）：命中时用 `checkpoint.py profile` 只读核对配置摘要；只复用未失效且与当前目标一致的命令与地址。缺摘要、配置变更或目标不明先核实，不能直接启服。
- 需解析含 BOM/行尾 `//` 注释的 `appsettings.json` 时，运行 `python <skill>/scripts/service_verify.py parse-config --file <路径>`（自动去注释并脱敏），禁止手写正则。

## 2. 提问与精简方案

- **提问分流、选项与推荐**：按[提问卡](../references/questions.md)执行，独立小决策可合并，强耦合逐题问。
- 简述现状、变更路径、影响、验收方法和适用的清理范围。完整方案单独确认一次。

## 3. 实施、构建与范围自检

- 写入前记录项目范围与授权路径。Git 保存 HEAD（含未提交首版）、`git status --porcelain=v1 -uall`、`git diff`、`git diff --cached`，以及已有变更、未跟踪和授权文件的原始字节 SHA-256（小写）与存在状态；重命名保留两端。非 Git 对项目源文件用相对路径、存在状态和原始字节 SHA-256（小写）建立会话清单，明确排除项；被忽略的授权文件单独核对。无法可靠建立基线时先转 L2。
- 沿用项目命名与风格，保持改动直接简洁，核心逻辑补简短准确中文原因注释。 检查返回契约、数据范围和异常分支。新增隔离回归测试先核对夹具、断言和失败路径，确认隔离后运行。
- 单次构建拿完整错误与汇总（如 `.NET`：`dotnet build <目标> --nologo -v q "-clp:Summary;ErrorsOnly"`），禁止 `| tail -N` 截断汇总导致重跑。
- 交付前重取同一组证据，按前后路径并集逐项对照，含暂存、未暂存、未跟踪、消失的旧改动。仅归因本次增量，核查已有用户改动未被覆盖；HEAD 改变、范围外变化或归属不明立即停止并转 L2，保留原始证据，不重置用户文件。

### 中途升级

先停止新增修改，对照原始基线确认归属。已改动时保留原始差异、HEAD 和每个变更文件的前后摘要，按交接协议启动 L2。缺少可靠原始证据时报告缺口，暂停受影响的实施及交付。[交接协议](../references/templates.md#l1-升级交接)

## 4. 按实际影响验收

- 文档核对内容与差异，方法运行相关测试，接口验证真实请求与业务结果。覆盖正常路径、受影响的边界和异常分支，普通接口可参考 3～5 例。适用的必验项全部通过才交付。
- 需要启服时调用 `python <skill>/scripts/service_verify.py run --strict-exit --input -`（可加 `--profile` 从未过期画像自动注入启服与配置参数、`--strict-exit` 让验收失败返回退出码 `1`；`template --mode l1` 查看模板；Windows 无 `python` 3.11+ 时改用 `py -3.11`），内置统一脱敏 + TCP 优先 + 15s HTTP 探活 + 统一 `expected.*` 断言（`status`/`json_equals`/`text_contains`/`text_not_contains`/`lists`/`lengths`/`order`/`not_null`/`empty_body`）+ `finally` 清理/强杀进程树/核实端口释放：

```json
{"cmd":["<启动命令>","<入口参数>"],"cwd":"<项目启动目录绝对路径>","ports":[8080],"ready":{"tcp_port":8080,"http_url":"http://127.0.0.1:8080/api/items","http_method":"POST","mode":"read_only","http_body":{"pageIndex":1,"pageSize":1},"http_timeout":15},"cases":[{"id":"asc","acceptance_id":"AC-01","name":"升序查询","mode":"read_only","method":"POST","path":"/api/items","headers":{"Content-Type":"application/json"},"body":{"pageIndex":1,"pageSize":10,"sortOrder":1},"expected":{"status":200,"json_equals":{"page.pageIndex":1},"lengths":{"data":{"min":1}},"order":{"list":"data","field":"code","expected":["A","B"]}}}]}
```

## 5. 会话交付与画像沉淀

- 验收与清理全部通过后，直接在会话简洁汇报：改动文件、构建结果、核心用例与清理核对结果、进程/端口释放状态及已知限制。
- 重复环境调查有实际成本时再提示保存画像。可复用的经验和回归用例可按项目约定记录草案。[经验与画像](../references/learning.md)
