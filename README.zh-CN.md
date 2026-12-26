<div align="center">

<img src="docs/assets/kapi-logo.png" alt="Kapi" width="108">

# Kapi

**把目标交给编程 Agent，用独立验收证明它真的做完了。**

Kapi 是面向 AI 编程 Agent 的开源**零信任 Meta-Harness（外层工程质量控制面）**：内层编码完全放权给原生客户端（Antigravity、Codex、Claude Code、Orca、T3Code、MiniMax Code），外层由 Kapi 牢牢把住盲评规格、隔离工作树、干净检出独立验收、串行 Merge Queue、联邦人工决策中心与 0-Token 确定性检查棘轮。

<p>
  <a href="https://github.com/cmzz/kapi/actions/workflows/ci.yml"><img src="https://github.com/cmzz/kapi/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/cmzz/kapi/releases/tag/v2.0.0"><img src="https://img.shields.io/badge/version-2.0.0-2563eb" alt="Version"></a>
  <a href="#完整原生支持-orca"><img src="https://img.shields.io/badge/Orca-完整支持-0ea5e9" alt="Orca Support"></a>
  <a href="#双模式执行宿主原生-subagent--247-常驻抗合盖"><img src="https://img.shields.io/badge/Always--On-0%20外部依赖-0f766e" alt="Always-On 0 依赖"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB" alt="Python"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-16a34a" alt="License"></a>
</p>

<p>
  <a href="#60-秒零密钥体验">60 秒演示</a> &nbsp;&nbsp;
  <a href="#双模式执行宿主原生-subagent--247-常驻抗合盖">双模式与手机控制面</a> &nbsp;&nbsp;
  <a href="#完整原生支持-orca">Orca 支持</a> &nbsp;&nbsp;
  <a href="#自动探测-6-类环境与适配路线">6 类环境适配</a> &nbsp;&nbsp;
  <a href="#嵌套双层循环与-7-阶段闭环">系统架构</a> &nbsp;&nbsp;
  <a href="#确定性检查棘轮">确定性检查棘轮</a> &nbsp;&nbsp;
  <a href="README.md">English</a>
</p>

<br>

<img src="docs/assets/hero-dual-loop.gif" alt="Kapi 嵌套双层循环、7 阶段持久交付与证据门控自我进化" width="940">

<br><br>

<table>
  <tr>
    <td align="left" width="25%" valign="top">
      <b>双模式执行</b><br>
      <sub>会话内走 <code>kapi task</code> 驱动 AGY / Codex / Claude 原生并发子 Agent 卡片；无人值守走 Mac Mini 常驻 + 手机控制面。</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>Orca 与多仓工作区</b><br>
      <sub>单仓按任务路由 Claude/Codex/AGY 隔离并行与串行 Merge Queue；多仓虚拟项目走 <code>kapi workspace</code> 跨仓联验。</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>零信任 × 沙盒自由</b><br>
      <sub>仓库外 <code>$KAPI_SCRATCH_DIR</code> + localhost 回环验完自动销毁；默认 <code>observe</code> 只记账预算不卡订阅干活。</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>6 大原生客户端 × 7 模式</b><br>
      <sub>一等原生接入 AGY / Codex / Claude / Orca / T3Code / MiniMax Code（<code>mcode</code>），内置 Warm Retry、Git Checkpoint 与 0-Token <code>kapi checks</code>。</sub>
    </td>
  </tr>
</table>

</div>

---

## Kapi 解决什么问题

编程 Agent 写 diff 很快，但很难对一次真实交付负责。

| 常见翻车 | 裸用编程 Agent | 普通多 Agent 框架 | Kapi |
| --- | --- | --- | --- |
| **自己给自己打分** | 改坏或跳过失败测试，随后宣布“已完成” | 另一个 Prompt 口头回复 `LGTM` | 生成与验收彻底分离。受保护路径 SHA 锁定，拦下 Python 删/跳测试，独立 Oracle 在干净检出上验收。 |
| **需求没理清就开写** | 拿到模糊 Prompt 直接改仓库 | 串一堆 Prompt，没有规格闸门 | 独立规格环（`/kapi-spec`）先跑 `openspec validate` 和跨厂商语义评审，通过再进实现环。 |
| **关窗崩溃丢状态** | 关掉终端或换宿主，进度全丢 | 内存态任务图一崩清零 | 目标、任务、租约、预算与回执全落本地 SQLite，单写者守护进程跨重启、跨宿主续跑。 |
| **多端并行互相覆盖** | 手工来回切分支解冲突 | 并发写者静默引入回归 | 不相交 `write_scopes` 在独立工作树并行；合入段串行 rebase、复测并 CAS 晋升，冲突自动驱逐。 |
| **费用失控 vs 订阅误卡** | 跑到限流且无消费账本 | 派发前无记账与对账 | 三档预算策略：默认 **`observe`**（只记录 token/费用、绝不阻断 coding plan 订阅干活）、**`soft`**（事后结算）与 **`hard`**（事前硬封顶）。 |
| **玄学自我进化** | 把原始日志塞进 Prompt 碰运气 | 未验证记忆注入导致退化 | **项目检查棘轮（`kapi checks`）**把缺陷沉淀为 0-Token Red-Before-Green 机械检查；**Working-State 约束账本（`kapi goal constrain`）**尾注入 `<= 500` token 规则且不破坏 KV Prefix Cache。 |

Kapi 不是又一个编程 Agent，而是套在你现有工具外面的控制面与执行底座：Claude Code、Codex、OpenCode、Antigravity、Kimi Code、Qwen Code、Aider、Ollama 与 Orca 都能接入。

---

## 60 秒零密钥体验

不需要 API Key，零模型费用。直接运行本地演示，亲眼看 Kapi 在真实隔离 Git 工作树中拦下两次作弊（篡改 `judge.py`、删除失败测试），并在诚实修复后结算账本、签发回执：

```bash
git clone https://github.com/cmzz/kapi.git && cd kapi
uv run python examples/quickstart/run_demo.py
```

<div align="center">
<img src="docs/assets/quickstart-verify-demo.gif" alt="零凭据防作弊验证终端演示" width="860">
</div>

加上 `--keep` 可保留演示数据库，直接运行 `kapi goal --db <path> dashboard` 打开本地 **Mission Control** 面板。

### 快捷安装（Agent 一句话安装 / 脚本 / CLI）

**方式 A — 直接交给你的 Agent 安装**（复制粘贴给 Claude Code、Codex、Antigravity、Kimi Code 或 Orca）：

```text
请从 https://github.com/cmzz/kapi 安装 Kapi（运行 scripts/install.sh 或按 INSTALL.md 步骤），为当前宿主注册插件，并执行 `kapi doctor` 和 `kapi goal env` 确认环境就绪。
```

**方式 B — 一行全自动安装脚本**（自动安装 `kapi` CLI 并探测注册已安装的宿主插件）：

```bash
curl -fsSL https://raw.githubusercontent.com/cmzz/kapi/main/scripts/install.sh | bash
```

**方式 C — 仅安装 CLI**（需要 Python 3.11+、Git 和 [uv](https://docs.astral.sh/uv/)）：

```bash
uv tool install git+https://github.com/cmzz/kapi.git
kapi --version
kapi doctor
kapi goal env
```

### 直接在你的 Agent 里使用

所有宿主共用同一份 CLI 和 SQLite 目标库：可以在 Claude Code 发起目标，在 Codex 里查验审批，或交给 Orca 并行调度。

| 宿主 | 安装命令 | 入口 |
| --- | --- | --- |
| **Claude Code** | `claude plugin marketplace add "$(pwd)"` && `claude plugin install kapi@kapi --scope user` | `/kapi-goal`、`/kapi-spec`、`/kapi-analyze` |
| **Codex** | `codex plugin marketplace add "$(pwd)"` && `codex plugin add kapi@kapi` | `$kapi:kapi-goal`、`$kapi:kapi-spec`、`$kapi:kapi-analyze` |
| **Antigravity** | `python3 scripts/build_goal_plugin.py --out "$DIR" && agy plugin install "$DIR"` | `kapi-goal` 技能 + Host-Native `kapi task` 原生并发子 Agent |
| **Kimi Code** | `/plugins` -> 选择 `plugins/kapi` | `kapi-goal`、`kapi-spec`、`kapi-analyze` |
| **Orca** | `kapi goal from-spec --change <id> --yes`（自动激活 `orca` + `observe`） | 多 Harness 可视化工作台与 `kapi goal attach --host orca` |
| **手机 / Mac Mini** | `kapi serve --bind <Tailscale_IP> --port 8765 --init-token` | 认证移动控制面 + `kapi service install` 常驻守护 |

<details>
<summary><b>零摩擦 <code>from-spec</code>、多仓 <code>workspace</code> 与底层 CLI 完整步骤</b></summary>

**推荐 — 单命令 OpenSpec 启动**（自动编译 `tasks.md` DAG、SHA-256 锁定 `.kapi/verify.toml` 或自动探测测试栈，默认 `--budget-policy observe` 只记账不限流，绝不误卡 coding plan 订阅）：

```bash
# 单仓：先一屏预览，确认后一键启动
kapi goal from-spec --change add-export
kapi goal from-spec --change add-export --yes

# 多仓虚拟项目（非 Git 根目录包含多个子仓/软链仓）
kapi workspace init
kapi workspace goal --change add-export --yes
kapi workspace verify --ws-goal-id "$WS_GOAL_ID"

# 历史旧 Goal 若停在 paused_budget，一键切到 observe 放行恢复
kapi goal resume --goal-id "$GOAL_ID" --budget-policy observe
```

**底层显式 `goal create` 协议**（自定义独立 Oracle 或显式开启 `--budget-policy hard|soft` 封顶时使用）：

```bash
kapi router list

kapi goal create --host cli --change add-export --request-id export-1 \
  --title "CSV export" --objective "Users can export reports as CSV" \
  --write-scope src/export --verifier-cmd "python3 judge.py" --protected-path judge.py \
  --generator codex --verifier claude --budget-policy observe --preview

kapi goal create --host cli --change add-export --request-id export-1 \
  --title "CSV export" --objective "Users can export reports as CSV" \
  --write-scope src/export --verifier-cmd "python3 judge.py" --protected-path judge.py \
  --generator codex --verifier claude --budget-policy observe --expect-digest "$DIGEST"

kapi goal add-task --host cli --goal-id "$GOAL_ID" --task-key export \
  --subject "Implement CSV export" --description "RFC 4180 escaping in src/export"
kapi goal start --host cli --goal-id "$GOAL_ID" --plan-digest "$PLAN_DIGEST" --start-key "$START_KEY"
kapi daemon run --goal-id "$GOAL_ID" --exit-on-block

kapi goal digest --host cli --goal-id "$GOAL_ID" --format markdown
kapi goal dashboard
```

</details>

---

## 双模式执行：宿主原生 Subagent × 24×7 常驻抗合盖

Kapi `v1.3.x` 在 **0 新增外部依赖（纯 Python stdlib + SQLite WAL）** 下，同时解决「前台交互黑盒」与「笔记本合盖断链」两大痛点：

### 模式 1 · 宿主原生 Subagent / Swarm 驱动（前台交互会话强烈推荐）
在 Antigravity、Codex、Claude Code 里直接跑阻塞的 `kapi daemon run`，界面只会显示一条黑盒 `1 background command`。通过 **控制反转驱动（`kapi task`）**，宿主协调者在顶层用宿主原生并发工具拉起子 Agent 卡片，Kapi 继续 100% 掌管零信任边界：

```bash
# 1. 查看当前 DAG 就绪且 write_scopes 两两不相交可并发的任务
kapi task next --goal-id "$GOAL_ID"

# 2. 原子签出租约、创建隔离 worktree + $KAPI_SCRATCH_DIR + 只读 .kapi-spec/ 并生成 subagent_prompt
kapi task checkout --goal-id "$GOAL_ID" --host agy

# 3. 用当前宿主原生并发工具派发 subagent_prompt（AGY invoke_subagent/swarm、Codex subagents、Claude Code Agent）
#    界面 100% 呈现原生子 Agent 卡片、token 与实时进度

# 4. 完成后提交：自动销毁 scratch、校验范围与受保护路径、独立 Oracle + 跨厂商复审 + 串行 Merge Queue 晋升
kapi task submit --goal-id "$GOAL_ID" --attempt-id "$ATTEMPT_ID" --lease-token "$LEASE_TOKEN"
# 长任务续租/中断：kapi task heartbeat ... / kapi task abort ...
```

### 模式 2 · 零依赖常驻、联邦决策中心与超薄 MCP（`v1.5.0`）
在笔记本、Orca、Antigravity 与远端 Mac Mini / VPS 多机并行运行长程目标，在一个统一面板处理**全部**人工审批与交付，告别来回切窗口：

- **联邦人工决策中心（`kapi hub` / `kapi inbox`）**：聚合显式注册的本地库（`~/.kapi/hub.toml`，自动过滤 `/tmp` 与 `pytest-` 临时库）及远端节点（`~/.kapi/nodes.toml`），统一呈现 `NEEDS YOU` / `DELIVERED` / `RUNNING`。坚持**联邦只读、写回真源（Owner-Routed CAS）**：强校验 `expected_revision`、`facts_digest` 与 SQLite 事务级持久化 `command_digest` 幂等键，远端离线一律 Fail-Closed（`remote_node_offline`），彻底杜绝脑裂。
- **本地真异步并发与热路径提速（`v1.5.0`）**：`kapi daemon run` 默认启用有界异步线程池（`--max-goal-workers 4`，保留 `--sync` 回退），采用最小负载公平轮转、任务完成 `Condition` 毫秒级即时唤醒、启动 `reconcile` 异步准备，以及独立 Outbox 通知泵线程与选择性打扰策略（`immediate` / `digest` / `silent`）。`from-spec` 默认 `verifier_review="final"`（每步仅跑确定性 Oracle，最终终验跑一次跨厂商 LLM 复审）；Worker Prompt 固定不可变前缀以稳定 KV Prefix Cache；可选自进化钩子默认移出热路径（设置 `KAPI_ENABLE_SELF_EVOLUTION=1` 显式开启）。
- **超薄零依赖 Stdio MCP（`kapi mcp`）**：纯 Python stdlib JSON-RPC 2.0 MCP 服务，严格仅暴露 **5 个** 低税只读/提议工具（`kapi_inbox_list`、`kapi_decision_inspect`、`kapi_goal_status`、`kapi_task_next`、`kapi_task_submit`），返回严格截断 `<= 12k` 字符，**绝不暴露任何静默审批工具**（审批必须由人类在 `kapi hub` 或 `kapi inbox decide` 确认）。
- **Kapi `v2.0.0` Meta-Harness 架构转型与永久瘦身 41%**：彻底删除历史单终端流水线、内置 HTTP 编码工具循环、`series` 与实验性 A/B/C 自进化模块（核心源码 `101.7k -> 59.9k` LOC，由 `R-KAPI-4` 棘轮永久锁死）。完整落地 **6 大一等原生客户端**（`antigravity`、`codex`、`claude`、`orca`、`t3`、`mcode`）、**7 大三仓交叉验证模式**（被动版本化 `kapi router probe`、Warm Retry 9 字段门禁 + 冷启动对照组、纯 stdlib ACP stdio 与 Codex App-Server JSON-RPC 传输层、结构化 `usage_limit` 账号配额自动恢复、可打断 TurnLifecycle + 优先级 Outbox 通道、attempt 级隐藏 Git Checkpoint `refs/kapi/checkpoints/...` 与 RunawayGuard），以及 **MiniMax T1 控制面**（单任务局部阻断不冻死 DAG 兄弟分支、`<= 500` token `kapi goal constrain` 尾注入约束账本、CAS 保护的 `kapi hub` Shared DAG Workbench、单快照增量 `kapi goal digest --since` 与 `kapi bench run`）。
- **实战稳定性与可诊断性修复（`v1.5.1`）**：彻底消除 `readonly_review_blocking_findings` 黑盒拒审，在 `kapi task submit`、`kapi goal show`、`kapi goal digest`、`kapi mcp` 与重试 Prompt 中完整透出 `file:line` + `issue` + `fix`；修复 `command_gate` 多任务每 8 轮必误报 `stagnation_limit`；支持本地 `host_native` 租约无损续租（`heartbeat`/`submit` 自动重申）与超时/中止自动归档 WIP `.patch` 且不扣重试额度；`from-spec` 新增外部容器/Oracle 失配预检（`infra-oracle-gap`）以及 `depends_on: none` / `--no-section-barriers` 解锁跨节并行波次。
- **认证移动控制面（`kapi serve`）与常驻服务（`kapi service`）**：零 CDN 移动端 UI + JSON API，恒定时间 Bearer 鉴权、`X-Kapi-Action: 1` CSRF 防护、回环/RFC1918/Tailscale 绑定校验、事务 Outbox（`ntfy`/飞书/通用 HMAC）、`DaemonLock` 与无明文密钥 `launchd` / `systemd` 安装模板。

```bash
kapi hub --bind 127.0.0.1 --port 8765 --init-token --all-nodes
kapi inbox --all-nodes
kapi mcp
kapi serve --bind <Tailscale_IP> --port 8765 --init-token
kapi notify test && kapi notify status
kapi service install --label main --bind <Tailscale_IP> --port 8765
```

---

## 完整原生支持 Orca

正在使用 **Orca**？Kapi 将 Orca 作为一等宿主与异步多 Harness 执行运行时（`--host orca --runtime orca`）完整接入。**Kapi 掌握大脑、SQLite 状态真源、账本与独立裁判；Orca 负责多 Harness 可视化舞台与进程托管。** 详见 [Orca Runtime 规格](openspec/changes/orca-runtime/proposal.md)。

<div align="center">
<img src="docs/assets/orca-parallel-merge-queue.gif" alt="Orca 异构多 Harness 并行与 v3 串行 Merge Queue" width="920">
</div>

- **按任务异构路由**：不同子任务可指派不同 Harness（`goal add-task --generator claude|codex|mimo`），同时强制校验跨厂商隔离、预算策略、适配器兼容性与成本分层（`Transport ⊥ Vendor`）。
- **单仓安全并行**：并发任务的规整化 `write_scopes` 严格两两不相交时，放开单写者锁，在独立工作树中并行跑至 `--max-concurrency N` 并联合预留预算。
- **v3 串行合并队列**：候选提交逐个进入隔离 rebase 到 `goal_branch`、写入范围与受保护路径复核、独立 Oracle 复测、以及 `ff-only CAS` 晋升；冲突或回归自动驱逐，主线零污染。
- **崩溃零重发与断线接管**：派发前持久化 `request_id` 意图防重复拉起；Orca 终端断联后安全停在 `awaiting_coordinator`，新会话经 `kapi goal attach --host orca` 无损续跑。
- **结构化消息与 Gate 镜像**：Worker 间只传递结构化契约引用、提交号与证据路径（`send`、`poll`、`reply`），人工审批严格镜像 Kapi `human_approvals` 与 `--revision` 校验。

---

## 自动探测 6 类环境与适配路线

在任意终端运行 `kapi goal env`，Kapi 会以只读方式探测宿主信号（不落盘、不回显原值），匹配对应的运行时路径，并可通过 `src/kapi/v3/external_backend.py` 插件化扩展：

| 优先级 | 可探测环境 | 探测信号（只读，不落盘不回显原值） | 当前已落地的适配路线 | 未来可扩展路线（插件化进 `external_backend.py`） |
| --- | --- | --- | --- | --- |
| **1** | **Orca 编排终端**（可叠加识别内层 `inner_host`，如在 Orca 里跑 Claude/Codex） | `ORCA_TERMINAL_HANDLE` + 本机 `orca` / `orca-dev` / `orca-ide` CLI 可用性 | `--runtime orca`：`from-spec` 自动激活 `orca` + `budget_policy=observe` + `max_concurrency=2`；支持按任务路由不同 Agent、不相交 `write_scopes` 并行、串行 Merge Queue、结构化消息桥、Decision Gate 镜像与断线 `attach` 接管 | 远端 `--on <server>` 集群派发 |
| **2** | **AGY（Antigravity）** | `ANTIGRAVITY_CONVERSATION_ID` / `ANTIGRAVITY_SESSION_ID` / `ANTIGRAVITY_AGENT` / `AGY_CONVERSATION_ID` / `AGY_SESSION_ID` | **Host-Native Subagent / Swarm 驱动（`kapi task`）**原生拉起并行子 Agent 卡片 + `--host agy --runtime local` 守护兜底与强 `--revision` 审批门禁 | 更深度的消息板遥测同步 |
| **3** | **Claude Code** | `CLAUDECODE` / `CLAUDE_CODE_ENTRYPOINT` | **Host-Native Subagent 驱动（`kapi task`）**配合 Claude Code `Agent` / Agent Teams + `--host claude --runtime local`；套在 Orca 内自动激活 `--runtime orca` | 跨机 Worker 租约池（Tier 2） |
| **4** | **Codex CLI** | `CODEX_THREAD_ID` / `CODEX_CI` / `CODEX_SANDBOX` | **Host-Native Subagent 驱动（`kapi task`）** + 原生 Codex 子进程 JSONL 流解析、`codex 0.179+` 兼容与 Verifier L2 实证沙盒（`KAPI_VERIFIER_EMPIRICAL=1`） | 远端/沙箱 Codex Runner 后端 |
| **5** | **Kimi CLI** | `KIMI_CLI` / `KIMI_SESSION_ID` | `--host kimi --runtime local`：Kapi 调度执行 + Kimi 宿主审批交互 | 视 Kimi 后续多代理协议接入 |
| **6** | **普通终端 / Mac Mini / CI（`cli`、`mobile`）** | 无上述宿主信号 | `--runtime local`（`observe` / `soft` / `hard` 三档预算）、**Mac Mini 24×7 `kapi serve` + `kapi service`（`launchd`/`systemd`）**移动控制面，以及 `handoff` / `t3` 桌面恢复 | 按需演进 Tier 2 跨机租约 |

---

## 嵌套双层循环与 7 阶段闭环

Kapi 把**外层交付控制面**与**内层编码执行环**彻底解耦，各司其职、互不越界：

### 外层循环（Kapi）嵌套内层循环（外部编程 Agent）
- **外层循环（Kapi 7 阶段控制面）**：持有 SQLite 状态真源、美元账本、候选提交封印（Sealing）、受保护路径防篡改、干净检出独立 Oracle 验收、跨厂商无工具复审、版本接续与可选的 A/B/C 自我进化。Kapi **刻意不重复造内层轮子**（不写 context compaction、LSP 或 patch/shell 工具循环）。
- **内层循环（外部专业 Coding Agent）**：嵌套在第 3 阶段 `Dispatch` 之内。Claude Code、Codex、OpenCode、Kimi Code、Qwen Code、Aider 或 Orca 并行多 Worker 在隔离 Git 工作树与 `write_scope` 内自由运行各自的搜索、编辑、Shell 测试与上下文压缩，完成后交回候选改动，由外层 Kapi 封印并独立裁判。
- **前置规格盲评闸门（`/kapi-spec`）**：进入第 1 阶段 `Commit` 前，由 `kapi-spec-writer` 在盲评契约下起草 OpenSpec，依次通过 `openspec validate --strict`、确定性门禁与跨厂商语义评审。

### 外层 7 阶段持久演进生命周期
1. **Commit（承诺）**：预览并用摘要锁定基线提交、OpenSpec 场景、写入范围、验收程序、执行端和预算。
2. **Plan（规划）**：用稳定任务键登记 DAG 任务（可选按任务指定不同 Harness）并原子启动。
3. **Dispatch（派发）**：在 SQLite 账本登记状态，分配隔离 Git 工作树与仓库外 **`$KAPI_SCRATCH_DIR`**（放行 `localhost` 回环方便搭建零侵入临时代理/验证探针），派发内层 Agent 或宿主原生子 Agent 执行；遇鉴权/配额 0-token 秒挂立即熔断为 `needs_human` 不烧重试。
4. **Settle（清理、封印与记账）**：验收前 Fail-Closed 彻底销毁 `$KAPI_SCRATCH_DIR`，封印工作树改动为候选提交，并按原生用量流记账实际 token/费用（`observe` 只记账不阻断；`soft`/`hard` 按需封顶）。
5. **Verify（独立验收）**：在干净检出上跑独立 Oracle（可选启用跨厂商只读沙盒复审）。篡改受保护文件、未经批准删/跳测试（`test_tampering.py`；合理重构测试可声明 `Kapi-Test-Refactor: <原因>` 交由跨厂商 Verifier 语义裁决）、越界写入或过期回执一律拒收，记录 `falsified_route` 并打回重试（或经 `goal amend-task` 纠偏/重规划/人工升级）。
6. **Deliver（签收交付）**：只有带匹配验收回执的提交才经 `ff-only CAS` 晋升。Kapi 绝不偷偷 push 或合并。
7. **Evolve（自我进化 · 默认关闭）**：将已验终态沉淀为项目私有结构化记忆，起草成对 `SKILL.md` + `tool.json`，经 A/B/C 三组对照与 `shadow -> canary -> active` 灰度后回流赋能后续 `Plan` 与 `Dispatch`。

---

## 接入任意 Agent Harness

Kapi 内置 **20+ 执行端配置**，覆盖 6 大一等原生编程客户端、主流编程 CLI、直连无工具复审 API 与本地推理，并在所有目标与 Orca 路由中由代码强校验跨厂商隔离（`Transport ⊥ Vendor`）。

| 类型 | 内置配置（`kapi router list` / `kapi router probe`） |
| --- | --- |
| **一等原生编程客户端** | `agy`（Antigravity）、`codex`、`claude`（`cc`）、`orca`、`t3code`、`mcode`（MiniMax Code） |
| **更多编程 Agent CLI** | `opencode`、`qwen-code`、`kimi-code`、`qoder`、`aider`、`dsh`、`zcode` |
| **直连模型 API** | `deepseek`、`deepseek-r1`、`qwen`、`kimi`、`glm`、`minimax`、`mimo`、`gpt`（任意 OpenAI 兼容端点） |
| **本地推理** | `ollama`（零费用本地硬预算执行） |

在项目根目录 `.kapi/v3-router.toml` 配置默认参数（凭据只引用环境变量名）：

```toml
[goal]
generator = "codex"
verifier  = "deepseek"
daily_budget_usd = 2
total_budget_usd = 10

[changes.export]
oracle_cmd     = "python3 judge.py"
protected_path = ["judge.py"]
write_scope    = ["src/export"]
```

使用已支持流协议的新 CLI Agent，配置 `adapter = "cli"` 即可接入，无需改代码。

---

## 确定性检查棘轮

把每次 Code Review 揪出的真实工程缺陷直接固化为永久的 0-Token 本地机械检查，替代高噪声的玄学 Prompt 经验拼接：

- **`kapi checks init`**：在仓库内脚手架化 `.kapi/checks/manifest.toml` 与 `sgconfig.yml`。
- **`kapi checks prove`**：在隔离 detached worktree 中执行 **Red-Before-Green** 正向机械证伪（拦截恒绿假检查、`ImportError`/`SyntaxError` 假红、多次波动与耗时超预算），签发带 SHA-256 的 `prove-receipt.json`。
- **`kapi checks promote`**：核验凭据 SHA-256 与跨厂商复审通过后，经 WAL 事务原子追加至 `.kapi/checks/manifest.toml` 与 `.kapi/verify.toml` 的 `protect_paths`（失败自动回滚）。
- **`kapi checks run` / `retire` / `audit`**：0-Token 批量运行全仓检查，配合 Check-Tampering Gate v2 防止静默弱化规则，支持显式退役与健康审计。
- **`kapi goal constrain add|close|list`**：维护 `<= 500` token 的 Working-State 约束账本，尾注入至不可变前缀之后（零 KV Prefix Cache 失效），具备 CAS revision 保护。
- **`kapi bench run`**：一键运行双速 Meta-Harness 诊断基准（CLI 冷启动延迟、DAG 调度、干净检出 Oracle、约束账本与永久瘦身不变量），输出纯单行 JSON 报告。

### 受控协作对照（`kapi collaboration`）

多 Agent 讨论到底能不能赢过单 Agent，同样靠对照验证。`kapi collaboration` 提供只读三臂协议（`solo`、`relay`、`swarm`），统一预算、时限与裁判；当前支持本机 `local-probe` 离线验证及 `codex`/`agy` 事件流离线审计。详见 [docs/collaboration.md](docs/collaboration.md)。

---

## 版本接续、外置复测与 Mission Control

- **版本接续（`--continue-from`）**：从已验收版本继续下一项 OpenSpec 变更，自动继承全部仍有效的承诺并在新版本上全量复验。
- **外置复测（`kapi goal challenge`）**：用新发现的回归用例复测历史交付，不改写原始签收记录。
- **Mission Control（`kapi goal dashboard`）**：本地可视化面板，集中展示目标进度、逐场景证据、尝试记录、美元账本与待审批项。

<div align="center">
<img src="docs/assets/mission-control-dashboard.png" alt="Kapi Mission Control 本地作战台" width="900">
</div>

---

## 能力状态一览

| 模块 | 状态 | 说明 |
| --- | --- | --- |
| **双侧独立评审环（规格 + 代码）与 `from-spec`** | 稳定 | `/kapi-spec` 盲评语义评审 + 零摩擦 `kapi goal from-spec`（`.kapi/verify.toml` 锁定 + 默认 `observe` 预算） |
| **7 阶段持久目标、崩溃恢复、独立 Oracle、沙盒** | 稳定 | SQLite 单写者守护、三故障点恢复、`$KAPI_SCRATCH_DIR` 自动销毁、鉴权熔断与 `goal amend-task` |
| **宿主原生 Subagent / Swarm 驱动（`kapi task`）** | 稳定 | AGY / Codex / Claude Code / Orca 原生 4 路并发子 Agent 卡片（乐观通配符 Worktree 并发 + 失败 diff `.patch` 自动归档） |
| **跨节点远端目标执行（`kapi node` / `kapi remote`）** | 稳定 | 笔记本经 `orca_paired` / `ssh` / `http` 提单至 Mac Mini/VPS 24×7 自治执行，合盖离线，`kapi goal fetch` 精确 SHA 验签回拉 |
| **零依赖常驻控制面（`kapi serve` / `service` / `notify`）** | 稳定 | Mac Mini `launchd`/`systemd`、后台保活 `SchedulerHeartbeat`、事务 Outbox（`ntfy`/飞书/HMAC）、认证 Mobile Web UI |
| **多仓虚拟工作区（`kapi workspace`）** | 稳定 | 非 Git 目录协同多仓 Goal、跨仓只读契约联审与 Composite Checkpoint |
| **Orca 异构多 Harness 并行与 v3 Merge Queue** | 稳定 | Orca 终端自动激活（`observe` + 2 并发）、不相交写范围并行、串行 rebase/Oracle 队列、断线 `attach` |
| **项目检查棘轮（`kapi checks`）** | 稳定 | 0-Token Red-Before-Green 机械证伪、WAL 原子晋升进 `.kapi/verify.toml`、防弱化门禁 v2 |
| **6 大原生客户端、7 模式与 MiniMax T1 控制面** | 稳定（`v2.0.0`） | 一等接入 AGY/Codex/Claude/Orca/T3Code/MiniMax Code，内置 Warm Retry、Git Checkpoint、单任务局部阻断、`goal constrain`、Shared DAG Workbench 与 `kapi bench run` |
| **只读协作对照（`solo / relay / swarm`）** | 协议探针 | 支持本机 `local-probe` 与 Codex/AGY 事件审计；真模型派发待停止与计费证据补齐 |

---

## 文档导航

| 主题 | 链接 |
| --- | --- |
| 60 秒零密钥演示 | [examples/quickstart/README.md](examples/quickstart/README.md) |
| 系统架构与设计原则 | [docs/architecture.md](docs/architecture.md) · [docs/principles.md](docs/principles.md) |
| 安装、升级与回退 | [INSTALL.md](INSTALL.md) · [INSTALL.zh-CN.md](INSTALL.zh-CN.md) |
| 宿主插件与执行端配置 | [plugins/kapi/README.md](plugins/kapi/README.md) · [kapi-goal](plugins/kapi/commands/kapi-goal.md) |
| Orca 多 Harness 运行时规格 | [openspec/changes/orca-runtime/proposal.md](openspec/changes/orca-runtime/proposal.md) |
| 版本接续与外置复测 | [docs/series.md](docs/series.md) |
| 自我进化与对照试验 | [docs/learning.md](docs/learning.md) · [docs/skill-trial.md](docs/skill-trial.md) |
| 协作对照探针（`solo/relay/swarm`） | [docs/collaboration.md](docs/collaboration.md) |
| 经典运行流与 CLI 契约 | [docs/usage.md](docs/usage.md) · [docs/cli.md](docs/cli.md) |
| 发布说明与路线图 | [GitHub Releases (v2.0.0)](https://github.com/cmzz/kapi/releases/tag/v2.0.0) · [docs/roadmap.md](docs/roadmap.md) |

## 开发与贡献

```bash
uv sync --locked
uv run pytest -q
bash scripts/check-doc-refs.sh
```

行为变更走 OpenSpec（`openspec/changes/`）并附带隔离测试（`tmp_path` + 假子进程）。详见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 致谢与许可证

Kapi 起源于 [winewei/agent-spine](https://github.com/winewei/agent-spine)，此后独立演进。[MIT](LICENSE)。
