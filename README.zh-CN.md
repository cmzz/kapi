<div align="center">

<img src="docs/assets/kapi-logo.png" alt="Kapi" width="108">

# Kapi

**把目标交给编程 Agent，用独立验收证明它真的做完了。**

Kapi 是面向 AI 编程 Agent 的开源控制面与执行底座：写代码前先审规格，写代码时隔离工作树，交付前在干净检出上独立验收，只有经 A/B/C 试验证明有效的经验才进入自我进化。

<p>
  <a href="https://github.com/cmzz/kapi/actions/workflows/ci.yml"><img src="https://github.com/cmzz/kapi/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="docs/release-1.0.1.md"><img src="https://img.shields.io/badge/version-1.0.1-2563eb" alt="Version"></a>
  <a href="#完整原生支持-orca"><img src="https://img.shields.io/badge/Orca-完整支持-0ea5e9" alt="Orca Support"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB" alt="Python"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-16a34a" alt="License"></a>
</p>

<p>
  <a href="#60-秒零密钥体验">60 秒演示</a> &nbsp;&nbsp;
  <a href="#完整原生支持-orca">Orca 支持</a> &nbsp;&nbsp;
  <a href="#自动探测-6-类环境与适配路线">6 类环境适配</a> &nbsp;&nbsp;
  <a href="#嵌套双层循环与-7-阶段闭环">系统架构</a> &nbsp;&nbsp;
  <a href="#带对照组的自我进化">自我进化</a> &nbsp;&nbsp;
  <a href="README.md">English</a>
</p>

<br>

<img src="docs/assets/hero-dual-loop.gif" alt="Kapi 嵌套双层循环、7 阶段持久交付与证据门控自我进化" width="940">

<br><br>

<table>
  <tr>
    <td align="left" width="25%" valign="top">
      <b>嵌套双层循环</b><br>
      <sub>外层由 Kapi 执掌 7 阶段控制面，内层由专业编程 Agent 在隔离工作树内运行原生编码环。</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>完整支持 Orca</b><br>
      <sub>Claude、Codex、MiMo、OpenCode 隔离并行开发，经串行合并队列安全合入。</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>7 阶段持久引擎</b><br>
      <sub>SQLite 单写者状态机、三故障点崩溃恢复、硬/软预算账本与可选自我进化闭环。</sub>
    </td>
    <td align="left" width="25%" valign="top">
      <b>A/B/C 自我进化</b><br>
      <sub>自动合成 SKILL.md 与 tool.json 规则，跑赢等长噪声对照组才放量。</sub>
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
| **长循环烧钱失控** | 跑到触发限流才停 | 派发前没有预留与对账 | 派发前预留预算，结束后从原生用量流结算；费用不明按预留记账，绝不当免费。 |
| **玄学自我进化** | 把原始日志塞进 Prompt 碰运气 | 未验证记忆注入导致退化 | 默认关闭的证据门控学习：只从已验结果起草 `SKILL.md` + `tool.json`，经 A/B/C 对照与灰度方才上线。 |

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
| **Claude Code** | `claude plugin marketplace add "$(pwd)"` && `claude plugin install kapi@kapi --scope user` | `/kapi-goal`、`/kapi-run`、`/kapi-spec`、`/kapi-analyze` |
| **Codex** | `codex plugin marketplace add "$(pwd)"` && `codex plugin add kapi@kapi` | `$kapi:kapi-goal`、`$kapi:kapi-run`、`$kapi:kapi-spec` |
| **Antigravity** | `python3 scripts/build_goal_plugin.py --out "$DIR" && agy plugin install "$DIR"` | `kapi-goal` 技能 |
| **Kimi Code** | `/plugins` -> 选择 `plugins/kapi` | `kapi-goal`、`kapi-run`、`kapi-spec` |
| **Orca** | `kapi goal create --host orca --runtime orca --budget-policy soft ...` | 多 Harness 可视化工作台与 `kapi goal attach --host orca` |

<details>
<summary><b>底层 CLI 协议完整步骤（预览、摘要确认、启动、守护进程）</b></summary>

每一项承诺、预算变更和执行端切换都先预览再按摘要确认。付费 CLI（如 `codex`、`claude`）无法事前封顶供应商账单，需显式传入 `--budget-policy soft`：

```bash
kapi router list

kapi goal create --host cli --change add-export --request-id export-1 \
  --title "CSV export" --objective "Users can export reports as CSV" \
  --write-scope src/export --verifier-cmd "python3 judge.py" --protected-path judge.py \
  --generator codex --verifier deepseek --budget-policy soft \
  --total-budget-usd 10 --daily-budget-usd 2 --preview

kapi goal create --host cli --change add-export --request-id export-1 \
  --title "CSV export" --objective "Users can export reports as CSV" \
  --write-scope src/export --verifier-cmd "python3 judge.py" --protected-path judge.py \
  --generator codex --verifier deepseek --budget-policy soft \
  --total-budget-usd 10 --daily-budget-usd 2 --expect-digest "$DIGEST"

kapi goal add-task --host cli --goal-id "$GOAL_ID" --task-key export \
  --subject "Implement CSV export" --description "RFC 4180 escaping in src/export"
kapi goal start --host cli --goal-id "$GOAL_ID" --plan-digest "$PLAN_DIGEST" --start-key "$START_KEY"
kapi daemon run --goal-id "$GOAL_ID"

kapi goal digest --host cli --goal-id "$GOAL_ID" --format markdown
kapi goal dashboard
```

</details>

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
| **1** | **Orca 编排终端**（可叠加识别内层 `inner_host`，如在 Orca 里跑 Claude/Codex） | `ORCA_TERMINAL_HANDLE` + 本机 `orca` / `orca-dev` / `orca-ide` CLI 可用性 | `--runtime orca`（外部异步多 Harness）：按任务路由不同 Agent（Claude/Codex/MiMo/OpenCode 等）、不相交 `write_scopes` 并行、串行 Merge Queue、结构化消息桥、Decision Gate 镜像、断线 `attach` 接管（强要求 `--budget-policy soft` 显式确认） | Phase 3 多仓 Goal Manifest、远端 `--on <server>` 集群派发 |
| **2** | **AGY（Antigravity）** | `ANTIGRAVITY_CONVERSATION_ID` / `ANTIGRAVITY_SESSION_ID` / `ANTIGRAVITY_AGENT` / `AGY_CONVERSATION_ID` / `AGY_SESSION_ID` | `--host agy --runtime local`：AGY 做交互式预览、强 `--revision` 门禁审批与结果回传；Kapi 守护进程独立执行与验收（显式禁止 `automatic_swarm`） | AGY Native Swarm Backend：用户显式授权后，将 Kapi 的 DAG/预算/验收挂接到 AGY `/swarm` 共享消息板与独立工作副本 |
| **3** | **Claude Code** | `CLAUDECODE` / `CLAUDE_CODE_ENTRYPOINT` | `--host claude --runtime local`：接入审批门禁；若套在 Orca 内则自动识别 `detected_host=orca, inner_host=claude` 并推荐 `--runtime orca` | 受控 Claude Agent Teams / Subagent（仅做受限生成或只读探索，不自审） |
| **4** | **Codex CLI** | `CODEX_THREAD_ID` / `CODEX_CI` / `CODEX_SANDBOX` | `--host codex --runtime local`：原生支持 Codex 子进程 + JSONL 事件流解析（`cli_events.py`）；在 Orca 内也可作协调者或 Worker | 远端/沙箱 Codex Runner 后端 |
| **5** | **Kimi CLI** | `KIMI_CLI` / `KIMI_SESSION_ID` | `--host kimi --runtime local`：Kapi 调度执行 + Kimi 宿主审批交互 | 视 Kimi 后续多代理协议接入 |
| **6** | **普通终端 / CI / 桌面（`cli`）** | 无上述宿主信号 | 两条已落地路线：`--runtime local`（严格 `hard` 预算封顶，适合 HTTP API/本地模型）与 `handoff` / `t3`（桌面手动交接 ZCode，或 T3 Code 外部线程恢复） | 无头 CI / 定时守护巡检（`kapi daemon run`） |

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
3. **Dispatch（派发）**：在 SQLite 账本预留预算，并在隔离工作树中派发内层 Agent 执行。
4. **Settle（封印与结算）**：由 Kapi 封印工作树改动为候选提交，并按 Agent 原生用量流结算实际费用（无论验收通过与否均真实扣账，费用不明绝不当免费）。
5. **Verify（独立验收）**：在干净检出上跑独立 Oracle（可选启用跨厂商复审）。篡改受保护文件、删除或跳过 Python 测试（`test_tampering.py`）、越界写入或过期回执一律拒收，记录 `falsified_route` 并打回第 3 阶段重试（重试耗尽时触发重规划或人工升级）。
6. **Deliver（签收交付）**：只有带匹配验收回执的提交才经 `ff-only CAS` 晋升。Kapi 绝不偷偷 push 或合并。
7. **Evolve（自我进化 · 默认关闭）**：将已验终态沉淀为项目私有结构化记忆，起草成对 `SKILL.md` + `tool.json`，经 A/B/C 三组对照与 `shadow -> canary -> active` 灰度后回流赋能后续 `Plan` 与 `Dispatch`。

---

## 接入任意 Agent Harness

Kapi 内置 **20 个执行端配置**，覆盖主流编程 CLI、托管桌面端、直连模型 API 与本地推理，并在经典 `/kapi-run` 与 Orca 路由中由代码强校验成本分层与跨厂商隔离（便宜模型负责执行，强模型负责编排与验收）。

| 类型 | 内置配置（`kapi router list`） |
| --- | --- |
| **编程 Agent CLI** | `claude`（`cc`）、`codex`、`opencode`、`agy`、`qwen-code`、`kimi-code`、`qoder`、`aider`、`dsh` |
| **托管与桌面运行时** | `t3code`、`zcode`（另可通过 `--runtime orca` 异步并行编排上述 CLI Harness） |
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

## 带对照组的自我进化

大多数“自我进化”只是把历史对话塞回 Prompt 碰运气。Kapi 坚持一条底线：**没经过对照试验证明有效的经验，绝不进正式调度。**

`Remember + Improve`（`kapi learn`，默认关闭、按需开启）：
1. **结构化记忆**：每个终态目标留下项目私有记忆（目标、路径、失败尝试、有效修复、验收证据、费用），原始不可信日志绝不进技能正文。
2. **成对合成**：多个独立已验任务共同支持同一方法时，起草成对的 `SKILL.md` 与确定性 `tool.json` 检查规则。
3. **A/B/C 三组对照（`kapi learn evaluate`）**：同模型同预算对比基线、基线加技能、基线加等长无关文本，排除安慰剂效应。
4. **灰度放量与退步降级（`kapi learn rollout`）**：胜出者走 `shadow -> canary (10% / 25% / 50%) -> active`，出现回归或来源撤回立即自动降级。

> **如实说明**：目前首次真实试验尚未测出统计显著增益。团队长期使用 Kapi 是否更快、更省、更稳，我们用公开、可复现的试验数据来回答。详见 [docs/learning.md](docs/learning.md) 与 [docs/skill-trial.md](docs/skill-trial.md)。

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
| **双侧独立评审环（规格 + 代码）** | 稳定 | `/kapi-spec` 盲评语义评审 + `/kapi-goal` 与 `/kapi-run` 代码验收 |
| **7 阶段持久目标、崩溃恢复、独立 Oracle、账本** | 稳定 | SQLite 单写者守护进程、三故障点恢复、SHA 锁定防篡改（第 7 阶段 Evolve 默认关闭） |
| **Orca 异构多 Harness 并行与 v3 Merge Queue** | 就绪 | 按任务路由、不相交写范围并行、串行 rebase/Oracle 队列、会话接管 |
| **6 类环境自动探测与 20 个内置配置** | 稳定 | 只读 `kapi goal env` 探测；各执行端真实中断恢复建议按环境实测 |
| **版本接续与外置复测** | 稳定 | 跨变更持续回归与非破坏性历史复测 |
| **Remember + Improve（A/B/C 自我进化）** | 按需开启 | 默认关闭；A/B/C 与灰度机制完备，真实项目收益持续实证中 |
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
| 发布说明与路线图 | [docs/release-1.0.1.md](docs/release-1.0.1.md) · [docs/roadmap.md](docs/roadmap.md) |

## 开发与贡献

```bash
uv sync --locked
uv run pytest -q
bash scripts/check-doc-refs.sh
```

行为变更走 OpenSpec（`openspec/changes/`）并附带隔离测试（`tmp_path` + 假子进程）。详见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 致谢与许可证

Kapi 起源于 [winewei/agent-spine](https://github.com/winewei/agent-spine)，此后独立演进。[MIT](LICENSE)。
