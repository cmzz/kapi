"""Spec-writer sub-agent prompt templates (kapi spec interrogate / write / fix)."""

from __future__ import annotations

from pathlib import Path

TEMPLATE_VERSION = "2.0.0"
_PROMPTS_DIR = Path(__file__).resolve().parent / "v3" / "static" / "prompts"


def _load(name: str, subs: dict[str, str]) -> str:
    txt = (_PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
    for k, v in subs.items():
        txt = txt.replace(k, v)
    return txt


def cwd_contract_md(repo_root: str) -> str:
    """渲染工作目录契约段（以具体 repo_root 插值，agent 无需解析变量名）。"""
    return _load("cwd_contract", {"__REPO_ROOT__": repo_root})


def render_spec_interrogator(
    change_id: str, base: str, repo_root: str, goal: str | None = None
) -> str:
    """渲染 interrogate 轮 prompt（对应 change ``spec-writer-pattern-interrogation``）。"""
    goal_section = (
        f"\n## 用户原始目标（原文保留，作为本次 change 的语义锚点）\n\n{goal}\n"
        if goal else ""
    )
    return _load(
        "spec_interrogator",
        {
            "__CWD_CONTRACT__": cwd_contract_md(repo_root),
            "__GOAL_SECTION__": goal_section,
            "__REPO_ROOT__": repo_root,
            "__BASE__": base,
            "__CHANGE_ID__": change_id,
        },
    )


def render_spec_writer(
    change_id: str,
    base: str,
    repo_root: str,
    goal: str | None = None,
    lessons_path: str | None = None,
) -> str:
    """渲染 spec writer 的 write 轮 prompt（对应 change ``kapi-spec-writer``）。"""
    goal_section = (
        f"\n## 用户原始目标（原文保留，作为本次 change 的语义锚点；不是评审标准）\n\n{goal}\n"
        if goal else ""
    )
    lessons_section = (
        f"\n## 同 run 前置 change 失败模式（参考，非强制；不是评审标准）\n\n"
        f"同一 run 内已完成的前置 change 暴露的失败模式已确定性汇总在下述文件（每条均为\n"
        f"fixer 自报字段，不含任何 reviewer 产出）。**仅供参考**：你可自行判断哪些与本 change\n"
        f"相关并据此收紧 tasks/design，也可判断全部无关而不改。它不构成新的验收标准。\n\n"
        f"- {lessons_path}\n"
        if lessons_path else ""
    )
    return _load(
        "spec_writer",
        {
            "__CWD_CONTRACT__": cwd_contract_md(repo_root),
            "__GOAL_SECTION__": goal_section,
            "__LESSONS_SECTION__": lessons_section,
            "__REPO_ROOT__": repo_root,
            "__BASE__": base,
            "__CHANGE_ID__": change_id,
        },
    )


def render_spec_fixer(
    change_id: str, round_n: int, base: str, repo_root: str, blocking_findings_md: str
) -> str:
    """渲染 spec fixer 的 fix 轮 prompt。"""
    return _load(
        "spec_fixer",
        {
            "__CWD_CONTRACT__": cwd_contract_md(repo_root),
            "__BLOCKING_FINDINGS_MD__": blocking_findings_md,
            "__ROUND_N__": str(round_n),
            "__REPO_ROOT__": repo_root,
            "__BASE__": base,
            "__CHANGE_ID__": change_id,
        },
    )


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
