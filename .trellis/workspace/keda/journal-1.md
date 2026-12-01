# Journal - keda (Part 1)

> AI development session journal
> Started: 2026-11-26

---



## Session 1: 清理项目开发流程配置
<!-- trellis-session: v=3 fp=7e2d6d8e43f99773 -->

**Date**: 2026-11-26
**Task**: 清理项目开发流程配置
**Branch**: `main`

### Summary

按用户要求清理项目原开发流程集成章节及环境检查项，更新模型调用章节编号。项目现使用 mini-trellis 保存开发知识。此次仅作用于 D:/pa。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 2: 确认 M0 隔离门禁与本地分支交付
<!-- trellis-session: v=3 fp=0c02fe9fc6749778 -->

**Date**: 2026-11-26
**Task**: 确认 M0 隔离门禁与本地分支交付
**Branch**: `main`

### Summary

规划书已更新。Windows 提权后端启动预检未通过；Ubuntu 22.04 WSL2 已能启动，隔离仍待验收。临时 Git 仓库通过分支引用创建与冲突拒绝检查。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 3: M0 CSV 验收基线与隔离预检
<!-- trellis-session: v=3 fp=7fe7e0f2aa33765e -->

**Date**: 2026-11-26
**Task**: M0 CSV 验收基线与隔离预检
**Branch**: `main`

### Summary

独立 CSV 样例已验证基线恰好失败一项，临时修复后四项通过。桌面版 Windows 提权后端预配服务不可用，现有 WSL2 挂载宿主 D 盘，均未通过隔离门禁。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 4: M0 WSL2 运行时隔离复验
<!-- trellis-session: v=3 fp=1388ef2cf4a14f49 -->

**Date**: 2026-11-26
**Task**: M0 WSL2 运行时隔离复验
**Branch**: `main`

### Summary

Windows 提权沙箱仍无法启动。WSL2 Bubblewrap 原型通过样例读写、目录外假数据和宿主盘不可见、回环隔离；隔离内 CSV 基线预期失败一项，临时修复四项通过。真实 Codex 和审批链仍待验收。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 5: M0 进程清理与回执恢复原型复验
<!-- trellis-session: v=3 fp=40cb454feaf5893a -->

**Date**: 2026-11-26
**Task**: M0 进程清理与回执恢复原型复验
**Branch**: `main`

### Summary

WSL2 Bubblewrap 通过取消、超时、启动器被强制终止的合成进程清理检查。SQLite 加 Git 临时原型已复现回执补记。WSL2 Codex 0.147.0 的独立空配置未登录，真实模型与正式 Worker 仍待集成验收。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 6: M0 WSL2 Codex API 调用通过
<!-- trellis-session: v=3 fp=74179b6653ef2942 -->

**Date**: 2026-11-26
**Task**: M0 WSL2 Codex API 调用通过
**Branch**: `main`

### Summary

WSL2 Codex 0.172.0 通过现有 API 配置完成只读非交互固定提示，退出码 0、JSON 事件完成且无工具调用。独立 Worker 配置和命令子进程隔离仍待验收。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 7: M0 独立 Worker API 与命令隔离复验
<!-- trellis-session: v=3 fp=e5be96e39801360a -->

**Date**: 2026-11-27
**Task**: M0 独立 Worker API 与命令隔离复验
**Branch**: `main`

### Summary

临时独立配置使用现有 API 成功。真实 codex exec 的合成命令完成授权读写，外部假文件不可读且未继承合成凭据变量。命令沙箱脚本另证实宿主外部路径无落盘及回环隔离。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 8: M0 远端写入边界与真实 CSV 候选复验
<!-- trellis-session: v=3 fp=223e162b4ce29933 -->

**Date**: 2026-11-27
**Task**: M0 远端写入边界与真实 CSV 候选复验
**Branch**: `main`

### Summary

合成 Git 远端的宿主推送正对照成功，沙箱内可读本地提交但推送失败，远端引用不变。真实 Codex 仅修改样例导入器，独立运行时回归由一项预期失败变为四项全通过。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 9: 完成 M0 WSL2 样例集成验收
<!-- trellis-session: v=3 fp=dc8f62a70f330301 -->

**Date**: 2026-11-27
**Task**: 完成 M0 WSL2 样例集成验收
**Branch**: `main`

### Summary

同一 API 适配器通过 Chat、Main、Research 与 Review，真实独立 Codex Worker 修复合成 CSV，运行时四项回归通过。临时独立仓库演练拒绝与批准、分支回读与回执补记。真实 Worker 的取消、超时和启动器被强制终止均确认后代退出。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 10: Windows MXC 基础沙箱复验通过
<!-- trellis-session: v=3 fp=2161e4552aad98d0 -->

**Date**: 2026-11-27
**Task**: Windows MXC 基础沙箱复验通过
**Branch**: `main`

### Summary

Windows 11 25H2 构建 26200.9711，CLI 0.170.0 通过官方 MXC 启动检查。桌面版 CLI 在关闭命令网络和最小文件权限下通过授权读写、外部文件阻断及回环阻断。真实 Windows Worker 与运行时测试待验收，WSL2 已通过样例集成。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 11: 完成 M1 任务底座与重启验收
<!-- trellis-session: v=3 fp=dab00cffe683c120 -->

**Date**: 2026-11-27
**Task**: 完成 M1 任务底座与重启验收
**Branch**: `main`

### Summary

本机 API 和 SQLite 支持项目注册、幂等任务提交、事件补读及模拟 Worker 调度。五项测试通过，含 12 次并发提交、原子领取、暂停继续、取消、实际服务进程被强制终止后的租约恢复，以及旧版数据库迁移。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 12: 完成 M2 Agent 协作与审查验收
<!-- trellis-session: v=3 fp=d1e66b36cea40e27 -->

**Date**: 2026-11-27
**Task**: 完成 M2 Agent 协作与审查验收
**Branch**: `main`

### Summary

Chat/Main 通过本机 Responses 测试服务及真实 WSL API 合成提示验证。固定计划可纠错一次，越权或无效参数阻塞。模拟 Research、Coding、Review 保存产物，校验候选证据，审查退回达到上限阻塞。完整测试 8 项通过。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 13: 确认 M3 Windows 控制服务与专用 WSL2 Worker
<!-- trellis-session: v=3 fp=cd5ae78e746718b7 -->

**Date**: 2026-11-27
**Task**: 确认 M3 Windows 控制服务与专用 WSL2 Worker
**Branch**: `main`

### Summary

采纳跨边界执行优先验收，Windows 保管状态、审批及 Git，专用 WSL2 非 root Worker 使用字节流。首版直连 Codex，推迟 OpenHands，对第二种 Coding Agent 的实际需求再评估 ACP 客户端。规划已更新，环境与集成待验收。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 14: 修复 M2 模型断流与取消
<!-- trellis-session: v=3 fp=82cb36fdb9f8a43c -->

**Date**: 2026-11-27
**Task**: 修复 M2 模型断流与取消
**Branch**: `main`

### Summary

异步模型客户端施加 15 秒总时限，断流归入模型错误。Main 在取消和停机时先关闭请求，再确认取消或释放尝试。11 项回归测试通过。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 15: 升级为多 CLI Agent 统一调度架构
<!-- trellis-session: v=3 fp=51b0d33fcc1dbfaa -->

**Date**: 2026-11-30
**Task**: 升级为多 CLI Agent 统一调度架构
**Branch**: `main`

### Summary

将 Personal Agent 从 Codex 专用架构调整为多 CLI Agent 统一调度架构（支持 Codex、Claude Code、Pi、DSH、Qoder）。保留单写者状态机、租约恢复与 WSL2 隔离交付底座，新增 6 项核心 CLI Adapter 契约、通用 ACP/JSON 流驱动、受控模型代理隔离及异构交叉审查路由，其余四种 CLI 须先通过 6.6 同等沙箱门禁再入池。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 16: 定稿多 CLI 架构评审修订与 M3 分阶段基线
<!-- trellis-session: v=3 fp=de4d75a70aa07123 -->

**Date**: 2026-11-30
**Task**: 定稿多 CLI 架构评审修订与 M3 分阶段基线
**Branch**: `main`

### Summary

采纳交叉评审意见修订规划书：受控模型代理改为 CLI 主进程可达而项目/测试子进程不可达的成对验收门禁并按项目与尝试限流；租约续期保持由运行时单调时钟独立驱动并新增静默超租期测试夹具；将 M3 拆分为 M3a 单引擎真实开发闭环与 M3b 第二引擎路由及异构审查两个可独立验收增量，并消除 git diff --check 行尾空白。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 17: 补齐 M3a 最小 CLIAdapter、真实 Research 与全套 22 项回归测试
<!-- trellis-session: v=3 fp=d7a0fdf06a56fc41 -->

**Date**: 2026-11-30
**Task**: 补齐 M3a 最小 CLIAdapter、真实 Research 与全套 22 项回归测试
**Branch**: `main`

### Summary

抽离最小 CLIAdapter 契约（core/cli_adapter.py）并让 CodexAdapter 实现能力声明；在 worker_runtime.py 接入基于固定基线与模型授权的真实 Research 节点；补齐 CLI 长静默超租期续租与取消清理测试、真实 Research 测试及 HTTP 审批黑盒生命周期测试，全部 22 项 unittest 通过；同步规划书 M3a 实现与 CLAUDE.md。剩余唯一签收门禁为真实 Windows 服务身份下的专用 WSL2 发行版部署与端到端实测。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 18: 完成 M3a 专用 WSL2 部署与真实 Codex 端到端验收
<!-- trellis-session: v=3 fp=ea6da35787e580ca -->

**Date**: 2026-11-30
**Task**: 完成 M3a 专用 WSL2 部署与真实 Codex 端到端验收
**Branch**: `main`

### Summary

基于最小 ubuntu-base-22.04.5 创建专用隔离 WSL2 发行版 pa-worker（非 root paworker，关闭 automount/interop，安装 codex-cli 0.172.0、/opt/personal-agent/worker.pyz 与 pa_csv 禁网 codex.toml）。通过 check_m3_worker_deployment.py、check_m3_wsl_roundtrip.py（树一致 7594bb1c7f17cedf4a98845647e51ee99646a879）及新增脚本 verify_m3a_e2e.py 的真实批准交付与拒绝终止双路径验收；期间修复了 review_git_candidate 剥离 Markdown JSON 围栏及 wsl_codex_worker 落盘提示词。M3a 正式闭环完成。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 19: 完成 M3b 多引擎路由、ACP 客户端、受控模型代理与 Claude Code 适配
<!-- trellis-session: v=3 fp=6d07c79ed0bdf783 -->

**Date**: 2026-11-30
**Task**: 完成 M3b 多引擎路由、ACP 客户端、受控模型代理与 Claude Code 适配
**Branch**: `main`

### Summary

已将 M3a 提交至本地 Git（537d04a）。随后完成 M3b：实现通用 ACP Stdio 客户端（core/acp_client.py）、受控模型代理及成对访问门禁（core/model_proxy.py）、第二引擎 ClaudeCodeAdapter/wsl_claude_worker（Read/Edit 编码与无工具纯只读审查）及 AgentRouter（失败/额度自动降级与跨引擎异构审查）并接入运行时与 API。完整 27 项单元测试全部通过；pa-worker 双引擎 probe 通过，真实 Claude API 往返待配置可达的 Anthropic 兼容端点后经 scripts/verify_m3b_cross_review.py 复验。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

| Hash | Message |
|------|---------|
| `537d04a` | feat: complete M3a isolated WSL2 Codex delivery pipeline |


## Session 20: 推送 M3b 并完成 M4 统一记忆网关与 React 三页面工作台
<!-- trellis-session: v=3 fp=f4b6fcd044ce427b -->

**Date**: 2026-11-30
**Task**: 推送 M3b 并完成 M4 统一记忆网关与 React 三页面工作台
**Branch**: `main`

### Summary

已提交 M3b（736269b）并推送至 origin/main。随后完成 M4：新增 SQLite v8 统一记忆网关（core/memory_gateway.py，支持版本替代、归档、服务端项目作用域隔离与转义 LIKE 中文关键词检索）、6 个 /api/memory/* 接口、SSE 实时事件流与 Last-Event-ID 断线补读（/tasks/{id}/events/stream）、/approvals 列表与 React 19 + TypeScript 三页面工作台（frontend/：聊天中心、任务中心、审批中心）。后端 30 项 unittest 全部通过，前端零错误构建，且通过真实浏览器端到端验收三页面主流程与刷新持久化。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

| Hash | Message |
|------|---------|
| `736269b` | feat: complete M3b multi-CLI router, ACP client, and Claude Code adapter |


## Session 21: 完成 M5 V1.0 验收、备份恢复、性能观测与部署手册
<!-- trellis-session: v=3 fp=80aa30e9d1bc9fdf -->

**Date**: 2026-11-30
**Task**: 完成 M5 V1.0 验收、备份恢复、性能观测与部署手册
**Branch**: `main`

### Summary

完成 M5（V1.0 验收）：实现 SQLite 在线热备份与校验恢复工具（scripts/backup_restore.py + tests/test_backup_restore.py）、综合验收与性能观测脚本（scripts/run_m5_acceptance.py）、部署与运维手册（docs/12-部署与运维手册.md）及 V1.0 验收报告（docs/11-V1.0验收报告.md）。实测 31 项 unittest 全部通过（44.82s），pa-worker 双引擎 probe 与跨边界往返通过，前端构建通过，/health P50 3.44ms / P95 16.3ms，并发 20 任务 0.559s，在线热备份与损坏恢复校验通过。M0–M5 全里程碑收官。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 22: 完成 V1.1 通用本地 Git 仓库泛化与项目管理增强
<!-- trellis-session: v=3 fp=c4574de7f29516ad -->

**Date**: 2026-11-30
**Task**: 完成 V1.1 通用本地 Git 仓库泛化与项目管理增强
**Branch**: `main`

### Summary

已推送 M4+M5（82430e8）。随后完成 V1.1：SQLite 升至 v9 新增 project_configs 表（GET/PUT /projects/{id}/config），实现只读项目结构扫描（core/project_inspector.py 与 GET /projects/{id}/structure），在 orchestrator/worker_protocol 新增通用 repo_change 模板（严格校检 allowed_paths 与防路径穿越），实现通用多目录隔离编码与自定义断网回归测试（core/wsl_repo_worker.py、core/repo_execution.py，打包安装入 pa-worker）并接入 worker_runtime 与 React 工作台。实测非 CSV 多目录仓库在 pa-worker 断网回归通过，33 项 unittest 与前端构建全部通过。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

| Hash | Message |
|------|---------|
| `82430e8` | feat: complete M4 memory gateway, React workbench, and M5 V1.0 acceptance |


## Session 23: 完成 M3b 真实 Claude Code 异构审查实测验收
<!-- trellis-session: v=3 fp=5ddf5b1deecb467b -->

**Date**: 2026-12-01
**Task**: 完成 M3b 真实 Claude Code 异构审查实测验收
**Branch**: `main`

### Summary

在 core/wsl_claude_worker.py 白名单加入 ANTHROPIC_DEFAULT_OPUS_MODEL/SONNET/HAIKU 三个标准模型映射键并重装 worker.pyz；在 pa-worker 的 /etc/personal-agent/claude.json 配置 fast.nyro.lol（默认 claude-sonnet-5-5、claude-opus-5-5、claude-haiku-4.5），运行 scripts/verify_m3b_cross_review.py 实测通过双引擎 probe 与无工具隔离 Claude Code 异构审查（verdict=pass，input_tokens=352, output_tokens=723）。同时记录 claude-haiku-4.5 在上游返回 502。已同步规划书、验收报告与 CLAUDE.md。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 24: 保留可选云端记忆
<!-- trellis-session: v=3 fp=72e248394fa15d4f -->

**Date**: 2026-12-01
**Task**: 保留可选云端记忆
**Branch**: `main`

### Summary

用户确认保留云端记忆接入方向，AISoulKeeper 作为候选，待实现。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 25: 保留 Windows 原生 Worker
<!-- trellis-session: v=3 fp=b390decf676899b2 -->

**Date**: 2026-12-01
**Task**: 保留 Windows 原生 Worker
**Branch**: `main`

### Summary

用户确认保留 Windows 原生 Worker 实现方向，当前沿用专用 WSL2 验证。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 26: 确认云端记忆首轮验收范围
<!-- trellis-session: v=3 fp=248803bd4fdd7d74 -->

**Date**: 2026-12-01
**Task**: 确认云端记忆首轮验收范围
**Branch**: `main`

### Summary

用户确认 AISoulKeeper 首轮只用合成记忆验证双向同步。当前没有独立 Windows 主机或干净虚拟机用于全新部署复演。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)


## Session 27: 验证 AISoulKeeper 合成记忆往返
<!-- trellis-session: v=3 fp=9b00773aa4cd4a70 -->

**Date**: 2026-12-01
**Task**: 验证 AISoulKeeper 合成记忆往返
**Branch**: `main`

### Summary

验证官方 CLI 认证读取、合成记忆双向往返及清理，新增可选宿主连接器。自动同步和冲突处理待实现。
Topics: [docs/01-项目建设规划书.md](../../../docs/01-%E9%A1%B9%E7%9B%AE%E5%BB%BA%E8%AE%BE%E8%A7%84%E5%88%92%E4%B9%A6.md)

### Git Commits

(No associated commits)
