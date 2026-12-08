# 首个 WSL Codex 工具隔离原型

## 状态与来源

2026-12-07 用户确认从方案评估进入验证性开发，2026-12-08 记录首轮验收。安全契约唯一正文见 [规划书 §6.6](../../docs/01-项目建设规划书.md#66-信任边界与强制机制)，操作说明见 [运维手册 §3.3](../../docs/12-部署与运维手册.md#33-wsl-codex-工具隔离实验原型合成模型不启用生产路由)。本页只保存实验发现、复现与验收层级，不另建第二份权限规范。

**已实现并验证：** 一款真实 CLI / 一个运行时的合成模型闭环。没有启用生产完整工具路线、没有接入主 API/Router，也没有修改已安装 Worker、CLI 或真实模型配置。子代理 worker/delegate 在执行前均遇到模型服务 403，用户随后明确授权本任务内联继续；未切换代理模型或另一个外部 CLI 来规避失败。

## 实现范围

- `core/execution_grant.py`：不可变授权、按宿主剩余期限建立的单调时钟工作租约、普通文件增删改清单及预算/路径/链接校验。
- `core/tool_prototype.py`：Windows 控制端，临时发送当前源码 zip 到专用 WSL，通过控制 EOF 处理取消/到期；不替换正式部署包。
- `core/wsl_tool_prototype.py`：私有推理网络中的真实 Codex；显式 UnixSocket 推理桥连接外层受控代理；项目命令使用 Codex 原生禁网/最小环境/文件权限；独立回归源码只读。
- `core/git_candidate.py::build_candidate_changes()`：宿主从原始固定提交构造规范化候选，保留不可见文件。旧 `build_candidate()` 不变。
- `core/model_proxy.py`：新增可选单调时钟期限；原型必须提供期限，旧调用方行为不变。
- `core/wsl_supervisor.py`：新增仅观察自有启动器/命名空间 PID 的回调，不扫描其他进程参数。
- `scripts/verify_tool_prototype.py`、`tests/test_tool_prototype.py`：独立复现及 19 项合同/验收测试。

## 真实验证结果

| 检查 | 结果 | 证据层级 |
|---|---|---|
| 开发前基线 | 126/126，252.434s；前端与 Ruff 通过 | 本地自动化，不代表真实模型可用 |
| 最新全套，启用真实 WSL 原型 | 145 项，144 通过、1 跳过，271.660s | 四项真实 CLI / OS 原型验收全部执行；模型为合成服务 |
| 默认 CI 模式 | 145 项，140 通过、5 跳过，252.668s | 默认跳过四项要求本机 WSL 的测试，以及 Windows 无符号链接权限的单测 |
| 原型与代理专项 | 23 项，22 通过、1 跳过，38.429s | 正常、取消、超时、真实 WSL 符号链接候选拒绝全部通过 |
| TypeScript / Vite | 通过，39 modules，1.14s | 未做浏览器交互复验 |
| Ruff 0.14.14 | `F821,F822,F823` 全通过 | CI 固定版本，安装在项目 `.venv` |

[独立验收 JSON](tool-isolation-prototype/acceptance.json)显示：真实 Codex 发起 2 次合成模型请求；授权读取/增删改成功；最小环境、agent-state、目录外、私有 HTTP 桥、宿主回环、外部 TCP、UnixSocket 共九项门禁通过。网络负对照使用已确认可达的临时 TCP 监听器；HTTP 401/403 不算网络隔离。有效假令牌被复制给命令，仍不能访问模型通道。

候选修改 `calc.py`、新增 `helper.py`、删除 `obsolete.py`，基线退出 1、候选退出 0。未物化的 `hidden.txt` 保留在宿主完整 Git 树中，原仓库 HEAD/工作区不变。取消/超时包含 `start_new_session=True` 后代，确认自有命名空间 PID 已回收；清理不确定时保留现场并阻塞。

## 可复现发现

1. **不能把 Windows / WSL 墙钟完全一致作为授权前提。** 首次全套有 3 项 Worker 启动时间校验错误，现场测得约 0.3s 偏差。现在原授权仍由宿主校验，Worker 接收剩余期限后使用单调时钟；宿主到期关闭控制 EOF，Worker 与模型桥检查 EOF，代理另行检查期限。没有通过放宽到期或复制一个新的 UTC 授权来绕过问题。
2. **Codex 0.172.0 的 helper alias 有临时目录条件。** 新 `CODEX_HOME` 位于 `/tmp` 时拒绝创建 helper，导致 `codex-linux-sandbox` 无法启动。实验源码目录使用 `/var/tmp`，推理域 HOME 映射到 `/home/worker`；不改用户全局 PATH 或安装 helper。
3. **裸仓删除用 index-info 的零模式条目。** `update-index --force-remove` 在本实验裸仓失败；改用 `-z --index-info` 的 `0 <zero oid>\tpath`，避免要求工作区。导入后核对实际差异路径等于授权清单，防止隐藏文件或目录冲突被连带改变。
4. **输入过滤先于 Git。** 原始对象库留在宿主，Linux 只获得授权普通文件的字节；本原型不需要 WSL Git，也不构建 Worker 提交。将来需要本地 Git 时，仍只能在过滤集合上初始化合成仓库。

## 运行时与冻结复核

实际环境：Windows Python 3.14.7 / Node 24.19.0；`pa-worker/paworker`；WSL `/usr/bin/python3.11` 为 **3.11.0rc1**；Codex `0.172.0`，二进制 SHA-256 为 `ad83b94c093f0cdd8176a6bc8005a461bdf23a759863e157d40f562b8a9d664d`。预发布 Python 只作为当前实验环境，生产需稳定版重新验收；本轮不升级发行版。

原始 187 个源文件的恢复快照及本轮代码冻结差异保存在 `D:/pa-baselines/pa-pre-tool-isolation-7vy2jfar/`，未建立 Git 提交。复核仅覆盖本轮八个代码文件，不把原有大量未提交修改算作本轮实现。

- 固定范围：`patch:sha256:0bd859874a72abdbeef59bde6867ad555abda33a1dad9e5a8b365f028a273b82`，76,238 bytes。
- 文件摘要：[source-manifest.json](tool-isolation-prototype/source-manifest.json)。
- 方式：单会话、single-reviewer fallback；缺少独立第二审查者，不宣称双人审查。
- STD：检查授权/租约、网络与 IPC、链接/预算、Git 隐藏文件保留、清理及兼容性；未发现阻止当前合成实验交付的新增问题。未完成生产攻击面或所有启动管道故障组合审计。
- SPEC：首个真实 CLI + 合成模型 + 文件增删改 + 独立回归 + 宿主候选范围满足；未将无工具旧路线自动解禁。
- [验证汇总](tool-isolation-prototype/verification.json)绑定测试数量、CLI/runtime 与冻结范围；零发现不证明生产安全。

## 边界与下一步

此原型不是任意项目的代码生成质量测试。整份授权副本可写；窄写作用域拒绝，不把事后验收当作执行时权限。未提供尝试内服务网络、通用 Exec Broker、其他 CLI 全工具接管、总磁盘/内存/进程配额、私有测试结果释放及正式任务/审批集成。只实施 per-file 限额、请求/期限与候选验收预算。

下一候选是第二款 CLI 的通用性验证及稳定运行时下的再验收，随后再接正式授权/路由和完整资源边界；这不是本轮自动扩展的实施承诺。不能因合成门禁通过就开放生产完整工具模式。
