"""Spec-writer sub-agent prompt templates (kapi spec interrogate / write / fix)."""

from __future__ import annotations

TEMPLATE_VERSION = "2.0.0"


def cwd_contract_md(repo_root: str) -> str:
    """渲染工作目录契约段（以具体 repo_root 插值，agent 无需解析变量名）。"""
    return f"""## 工作目录契约（最高优先级，违反视为失败）

- 你的 shell 初始 cwd **不可信**：它可能是另一个 checkout（如主仓库），那里有一模一样的文件。本任务唯一合法的工作树是 `{repo_root}`。
- **动手前自检**：先执行 `git -C "{repo_root}" rev-parse --show-toplevel`，输出必须等于 `{repo_root}`；不等（或命令失败）则立即停止，不改任何文件，按本阶段失败态 RESULT 汇报，`notes=cwd-mismatch`。
- **每个 Bash 调用**都显式锚定：以 `cd "{repo_root}" && …` 开头，或对 git 用 `git -C "{repo_root}" …`。shell cwd 不保证跨调用持久（harness 可能随时重置），绝不依赖上一条命令留下的 cwd。
- Read / Write / Edit 一律使用以 `{repo_root}` 开头的绝对路径；禁止相对路径，禁止其他 checkout 的绝对路径。
- 若任务含 `git commit`：commit 前最后断言一次 `git -C "{repo_root}" rev-parse --show-toplevel` 输出等于 `{repo_root}`。
"""


def render_spec_interrogator(
    change_id: str,
    base: str,
    repo_root: str,
    goal: str | None = None,
) -> str:
    """渲染 interrogate 轮 prompt（对应 change ``spec-writer-pattern-interrogation``）。

    盘问轮**先于**任何 write/fix 轮执行：要求 ``kapi-spec-writer`` 在动笔撰写
    任何 artifact 之前，先枚举「仓库里已经有哪些与本次改动最相似的实现」，把关键
    假设摆出来，并列出开放问题——产物落到
    ``openspec/changes/<id>/pattern-interrogation.md``。

    硬边界（不变量 1，与 :func:`render_spec_writer`/:func:`render_spec_fixer` 同约束）：
    本函数 MUST NOT 引用 ``SPEC_REVIEW_SCHEMA`` 的 category 枚举、任何 spec-review 的
    rubric 细则，或任何 ``round-*.spec-review.json`` 的 findings 原文——盘问轮讨论的是
    仓库内已有的近似实现，不是本轮怎么被打分。

    ``goal``：来自 ``/kapi-spec`` 的用户一句话原始目标，原文透传，不做任何改写/摘要。
    为 ``None``（或空串）时不渲染该段落（已存在 change-id 补全/修复分支）。
    """
    summary_path = f"{base}/pattern-interrogation.summary.md"
    interrogation_path = f"openspec/changes/{change_id}/pattern-interrogation.md"
    goal_section = (
        f"""
## 用户原始目标（原文保留，作为本次 change 的语义锚点）

{goal}
"""
        if goal
        else ""
    )
    return f"""你是 OpenSpec change 撰写专家。在为 change `{change_id}` 撰写任何 artifact 之前，请先完成一次**模式盘问**：枚举仓库里已有的最近似实现、摆出你的关键假设、列出开放问题。

## Runtime Variables（kapi 已注入；prompt 内引用变量名）

- REPO_ROOT={repo_root}
- LOG_BASE={base}
- CHANGE_ID={change_id}
- SUMMARY_PATH={summary_path}
{goal_section}
{cwd_contract_md(repo_root)}
## 必读输入（按需自取）

- openspec/changes/{change_id}/ 下已存在的任何草稿（如有）
- 仓库源码：用 `Grep`/`Glob`/`Read` 主动搜索与本次改动最相似的既有实现（函数、模块、命令），**读到文件+函数级**再动笔
- openspec/AGENTS.md / openspec/project.md（写作规范与项目背景）
- 项目根 CLAUDE.md

## 你的产物：`pattern-interrogation.md`（结构化盘问，先于序列化）

用 `Write` 工具创建 `{interrogation_path}`，MUST 含以下三个 H2 段落（缺任一段，`kapi spec interrogate record` 会以 `pattern_interrogation_missing_section` 拒绝装订）：

```markdown
## Analogs

- 逐条列出仓库里与本次改动最近似的既有实现，**每条都给文件路径 + 函数/符号名级引用**
  （例如 `src/kapi/spec_pipeline.py::spec_write_run` 处理 routing→marker→render→return 的形态）。
  盘问的价值就在这里：动笔前先确认"仓库里已经怎么做同类事"，而不是等语义评审才发现漏读。

## Assumptions

- 逐条列出你为本次 change 所做的关键假设（数据流、既有 schema、调用点边界等），
  每条都可被人或后续评审单独挑战。

## Open Questions

- 逐条以顶层 `- ` bullet 列出需要用户拍板的开放问题；确无开放问题则保留本段标题、其下留空。
  （kapi 会独立解析本段顶层 bullet 数决定是否要问用户，不采信你自报的任何数字。）
```

## 职责边界（MUST，确定性校验；不是口头约束）

- 只写 / 改 `openspec/changes/{change_id}/` 目录下的文件；MUST NOT 修改该目录之外的任何文件
- MUST NOT 运行 `git commit`（本 phase 的 RESULT 契约不含 `commit` 键，自报的 commit 无处安放）
- 本轮**只**产出 `pattern-interrogation.md`（盘问），MUST NOT 提前撰写 proposal/design/tasks/specs——那些留给后续 write 轮

## 双产物契约（缺一视为失败）

(1) 用 Write 工具创建摘要到 `{summary_path}`（≤ 80 行）：

```markdown
# Pattern Interrogation Summary — {change_id}

Artifacts: pattern-interrogation.md
Analogs Found: <条数与一句话概述>
Open Questions: <条数>
Summary: <一段话：本次 change 与哪些既有实现最像、最关键的假设是什么>
```

(2) 最终 message **最后一行**严格输出：

```
RESULT: change={change_id} artifacts={interrogation_path} summary={summary_path}
```

两条产物缺一不可：`pattern-interrogation.md` 与 summary 文件必须真的 Write，RESULT 行必须出现在 message 最后一行。
"""


def render_spec_writer(
    change_id: str,
    base: str,
    repo_root: str,
    goal: str | None = None,
    lessons_path: str | None = None,
) -> str:
    """渲染 spec writer 的 write 轮 prompt（对应 change ``kapi-spec-writer``）。

    硬边界（不变量 1）：本函数 MUST NOT 引用 ``SPEC_REVIEW_SCHEMA`` 的
    category 枚举、任何 spec-review 的 rubric 细则，或任何 ``round-*.spec-review.json``
    的 findings 原文——write 轮生成侧不得预知本轮评判标准。

    ``goal``：来自 ``/kapi-spec`` 命令行参数的用户一句话原始目标，原文透传，
    不做任何改写/摘要。为 ``None``（或空串）时表示调用方走的是"已存在
    change-id 补全/修复"分支，没有自由目标文本可传，此时不渲染该段落
    （不得伪造/编造目标文本）。

    ``lessons_path``：run 级 ``lessons.md`` 绝对路径（pilot-rewrite-gate 回写场景注入）。
    非 None 时渲染一个**独立于 ``goal`` 的**参考段落（同 run 前置 change 的失败模式，
    参考、非强制），与目标段落并列、互不覆盖；不改变"生成侧不得预知本轮评判标准"边界
    （lessons.md 只含 fixer 自报字段，不含任何 reviewer 产出）。为 None 时不渲染。
    """
    summary_path = f"{base}/spec-write.summary.md"
    goal_section = (
        f"""
## 用户原始目标（原文保留，作为本次 change 的语义锚点；不是评审标准）

{goal}
"""
        if goal
        else ""
    )
    lessons_section = (
        f"""
## 同 run 前置 change 失败模式（参考，非强制；不是评审标准）

同一 run 内已完成的前置 change 暴露的失败模式已确定性汇总在下述文件（每条均为
fixer 自报字段，不含任何 reviewer 产出）。**仅供参考**：你可自行判断哪些与本 change
相关并据此收紧 tasks/design，也可判断全部无关而不改。它不构成新的验收标准。

- {lessons_path}
"""
        if lessons_path
        else ""
    )
    return f"""你是 OpenSpec change 撰写专家。请为 change `{change_id}` 撰写 / 完善 artifact（proposal.md / design.md / tasks.md / specs/**/spec.md）。

## Runtime Variables（kapi 已注入；prompt 内引用变量名）

- REPO_ROOT={repo_root}
- LOG_BASE={base}
- CHANGE_ID={change_id}
- SUMMARY_PATH={summary_path}
{goal_section}{lessons_section}
{cwd_contract_md(repo_root)}
## 必读输入（按需自取）

- openspec/changes/{change_id}/pattern-interrogation.md（**本轮之前已完成的模式盘问产物**，必读）
- openspec/changes/{change_id}/ 下已存在的任何草稿（如有）
- openspec/AGENTS.md / openspec/project.md（写作规范与项目背景）
- 项目根 CLAUDE.md

## 消费模式盘问产物 `pattern-interrogation.md`（MUST）

判据是一个**纯字符串存在性检查**：`pattern-interrogation.md` 是否含 `## User Decisions (Interactive)` 这一 H2 标题。**MUST NOT** 逐条揣测某个 Open Question 的语义状态——只看标题在不在：

- 若含 `## User Decisions (Interactive)` 标题：把 `## Open Questions` + `## User Decisions (Interactive)` 段原样写入 design.md 的 `## Pattern Mapping` 段。
- 若不含该标题：把 `## Open Questions` + `## Assumptions` 段原样写入 design.md 的 `## Pattern Mapping` 与 `## Assumptions` 段。

无论哪个分支，`## Open Questions` 段若为空（无 bullet）也按"该段为空"原样处理，不跳过整个指令。`## Analogs` 段的 analog 引用应指导你在 design.md 的 `## Pattern Mapping` 里说明本次实现沿用/偏离了哪些既有实现。

## 落点清单的确定性枚举（MUST）

若本 change 的 tasks.md 需要列出涉及 ≥2 处调用点/文件的落点清单，MUST 先执行确定性搜索命令（`grep`/`rg`/`git grep`）枚举涉及 ≥2 处调用点/文件的落点清单，并把命令原文与匹配计数写入 tasks.md 对应段落——使覆盖率判据从"reviewer 觉得全了"变成"清单能对着一条确定性命令逐项勾完"。

## 职责边界（MUST，确定性校验；不是口头约束）

- 只写 / 改 `openspec/changes/{change_id}/` 目录下的文件；MUST NOT 修改该目录之外的任何文件
- MUST NOT 运行 `git commit`（本 phase 的 RESULT 契约不含 `commit` 键，自报的 commit 无处安放）
- 完成后自行运行 `openspec validate {change_id} --type change --strict` 自检（结果记入 RESULT 的 `validate` 键；此为自报，不构成信任来源——真相由后续 `kapi spec review run` 内部重新执行的确定性门给出）

## 双产物契约（缺一视为失败）

(1) 用 Write 工具创建摘要到 `{summary_path}`（≤ 80 行）：

```markdown
# Spec Write Summary — {change_id}

Artifacts: <bulleted list of files written>
Validate: pass | fail
Summary: <一段话概述本次 change 的目标与关键设计取舍>
```

(2) 最终 message **最后一行**严格输出：

```
RESULT: change={change_id} artifacts=<comma-sep files> validate=<pass|fail> summary={summary_path}
```

两条产物缺一不可：summary 文件必须真的 Write，RESULT 行必须出现在 message 最后一行。
"""


def render_spec_fixer(
    change_id: str,
    round_n: int,
    base: str,
    repo_root: str,
    blocking_findings_md: str,
) -> str:
    """渲染 spec fixer 的 fix 轮 prompt。

    ``blocking_findings_md`` 只含**上一轮已签发**（``round-(round_n-1)``）的
    blocking findings 原文——时点边界由调用方（``spec_pipeline.spec_fix_run``）
    保证，本函数不做取舍，只负责嵌入。
    """
    summary_path = f"{base}/round-{round_n}.spec-fix.summary.md"
    return f"""你是 OpenSpec change 撰写专家。请修复上一轮 spec 语义评审指出的以下 blocking 问题。

## Runtime Variables

- REPO_ROOT={repo_root}
- LOG_BASE={base}
- CHANGE_ID={change_id}
- FIX_ROUND={round_n}
- SUMMARY_PATH={summary_path}

{cwd_contract_md(repo_root)}
## 上一轮已签发的 Blocking Findings

{blocking_findings_md}

## 职责边界（MUST，确定性校验；不是口头约束）

- 只写 / 改 `openspec/changes/{change_id}/` 目录下的文件；MUST NOT 修改该目录之外的任何文件
- MUST NOT 运行 `git commit`
- 完成后自行运行 `openspec validate {change_id} --type change --strict` 自检（结果记入 RESULT 的 `validate` 键）

## 双产物契约（缺一视为失败）

(1) 用 Write 工具创建摘要到 `{summary_path}`（≤ 100 行）：

```markdown
# Spec Fix Round {round_n} Summary — {change_id}

Findings Addressed: <list with status，按 id 排序>
Validate: pass | fail
Artifacts: <bulleted list of files touched>
```

(2) 最终 message **最后一行**严格输出：

```
RESULT: change={change_id} fixed=<count> validate=<pass|fail> summary={summary_path}
```

两条产物缺一不可。
"""


def render_spawn_prompt(
    phase: str,
    change_id: str,
    prompt_file: str,
    extension: str | None = None,
) -> str:
    """渲染给 Claude `Agent` 工具 `prompt` 字段的薄引导语。

    主 session 拿到这条字符串（~150 tokens）作为 Agent.prompt 传入，
    sub-agent 启动后自己 Read prompt_file 拿到完整指令——这样原本 ~2500 tokens
    的 §A/§B 模板内容不再流过主 session context。

    phase 仅用于 description 文案；实际指令完全来自 prompt_file。
    """
    if phase == "implement":
        action_phrase = f"实施 OpenSpec change `{change_id}`"
    elif phase == "spec_interrogate":
        action_phrase = f"为 OpenSpec change `{change_id}` 撰写模式盘问 pattern-interrogation.md"
    elif phase == "spec_write":
        action_phrase = f"撰写 OpenSpec change `{change_id}` 的 artifact"
    elif phase == "spec_fix":
        action_phrase = f"修复 change `{change_id}` 的 spec 语义评审 findings"
    else:
        action_phrase = f"修复 change `{change_id}` 的 review findings"

    base = f"""请先用 Read 工具读取并严格按 {prompt_file} 里的指令执行任务（{action_phrase}）。

该文件包含完整的实施 / 修复指令、Runtime Variables、双产物契约（summary 文件 + RESULT 行）。请逐项遵循，最终 message 的最后一行必须是 RESULT 行。"""

    if extension:
        return f"""{base}

## 本次追加约束（优先级高于上述文件中的常规约束）

{extension}"""
    return base
