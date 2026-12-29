"""kapi CLI dispatcher。

每个子命令注册其 argparse parser，handler 路由到对应模块。
未实现的命令返回 not_implemented 错误，便于 stub 阶段验证整体结构。
"""

from __future__ import annotations

import argparse
import sys
from typing import Callable

from . import __version__
from . import _io


def _make_handler(module_name: str, func_name: str) -> Callable[[argparse.Namespace], None]:
    """惰性导入子模块的 handler，避免启动时全量 import。"""

    def handler(args: argparse.Namespace) -> None:
        from importlib import import_module

        try:
            mod = import_module(f"kapi.{module_name}")
        except ImportError as e:
            _io.emit_error("module_missing", f"无法导入 kapi.{module_name}：{e}", exit_code=1)
            return
        func = getattr(mod, func_name, None)
        if func is None:
            _io.emit_error("handler_missing", f"模块 {module_name} 缺少函数 {func_name}", exit_code=1)
            return
        func(args)

    return handler


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kapi",
        description="Kapi: Zero-trust Meta-Harness CLI for AI coding agents (durable goals, clean-checkout oracles, multi-harness orchestration, and OpenSpec verification).",
    )
    parser.add_argument("--version", action="version", version=f"kapi {__version__}")
    parser.add_argument("--state-json", default=None, help="Override state.json path for the current run")
    parser.add_argument("--run-ts", default=None, help="Explicitly specify run timestamp (skips active.json lookup)")
    parser.add_argument("--task-log-dir", default=None, help="Explicitly specify task_log_dir (skips cwd -> repo_root lookup)")

    sub = parser.add_subparsers(dest="cmd", required=True, metavar="<command>")

    # ===== init =====
    p_init = sub.add_parser("init", help="Initialize run environment, paths, and session metadata")
    p_init.add_argument("--auto", action="store_true", help="标记 auto 模式")
    _init_resume_mode = p_init.add_mutually_exclusive_group()
    _init_resume_mode.add_argument("--fresh", action="store_true", help="忽略 in-progress 旧 run")
    _init_resume_mode.add_argument("--takeover", action="store_true", help="显式接管 owner 判定仍存活的 in-progress 旧 run（崩溃后心跳未过期时的手动恢复通道）")
    from . import paths as _paths
    p_init.add_argument(
        "--runtime-host",
        choices=list(_paths.VALID_RUNTIME_HOSTS),
        default="claude",
        help="主 session 运行载体（默认 claude；支持 codex / kimi / agy / cursor / t3）",
    )
    p_init.add_argument("--shell-exports", action="store_true", help="输出 export KEY=VALUE 行供 eval 注入环境")
    p_init.add_argument("--no-worktree", action="store_true", help="跳过 worktree 创建，使用就地行为（调试 / 受信单 run）")
    p_init.set_defaults(handler=_make_handler("init_cmd", "run"), _cmd_path="init")

    # ===== resume detect =====
    p_resume = sub.add_parser("resume", help="Detect and resume interrupted classic runs")
    sub_resume = p_resume.add_subparsers(dest="resume_cmd", required=True)
    p_resume_detect = sub_resume.add_parser("detect", help="检测续跑断点")
    p_resume_detect.set_defaults(handler=_make_handler("resume", "detect"), _cmd_path="resume detect")

    # ===== state =====
    p_state = sub.add_parser("state", help="Read, update, and repair run state (STATE_JSON)")
    sub_state = p_state.add_subparsers(dest="state_cmd", required=True)

    p_state_init = sub_state.add_parser("init-run", help="首次创建 STATE_JSON")
    p_state_init.add_argument("--plan-order", required=True, help='JSON 数组字符串，如 \'["a","b"]\'')
    p_state_init.set_defaults(handler=_make_handler("state", "init_run"), _cmd_path="state init-run")

    p_state_get = sub_state.add_parser("get", help="按 jq 路径取值")
    p_state_get.add_argument("jq_path", help="jq 路径表达式")
    p_state_get.set_defaults(handler=_make_handler("state", "get"), _cmd_path="state get")

    p_state_add = sub_state.add_parser("add-change", help="向 progress 追加 change 条目")
    p_state_add.add_argument("seq", type=int)
    p_state_add.add_argument("change_id")
    p_state_add.add_argument("--base", default=None, help="覆盖 base 路径")
    p_state_add.set_defaults(handler=_make_handler("state", "add_change"), _cmd_path="state add-change")

    p_state_set = sub_state.add_parser("set-progress", help="更新 progress 条目字段")
    p_state_set.add_argument("seq", type=int)
    p_state_set.add_argument("--status", default=None)
    p_state_set.add_argument("--reason", default=None)
    p_state_set.add_argument("--implement-commit", default=None)
    p_state_set.add_argument("--archive-commit", default=None)
    p_state_set.add_argument("--total-rounds", type=int, default=None)
    p_state_set.add_argument("--stale-verdict", default=None)
    p_state_set.set_defaults(handler=_make_handler("state", "set_progress"), _cmd_path="state set-progress")

    p_state_pf = sub_state.add_parser("set-parallel-fields", help="设置 progress 条目的并行字段（dag_layer / change_branch / exec_worktree 等）")
    p_state_pf.add_argument("seq", type=int, help="progress 条目的 seq（1-based）")
    p_state_pf.add_argument("--dag-layer", type=int, default=None, dest="dag_layer", help="DAG 层编号（0-based）")
    p_state_pf.add_argument("--change-branch", default=None, dest="change_branch", help="per-change 分支名")
    p_state_pf.add_argument("--exec-worktree", default=None, dest="exec_worktree", help="per-change worktree 路径")
    p_state_pf.add_argument("--merge-status", default=None, dest="merge_status",
                             choices=["pending", "queued", "evicted", "merged"],
                             help="merge queue 状态")
    p_state_pf.add_argument("--skipped-reason", default=None, dest="skipped_reason", help="skipped 原因")
    p_state_pf.set_defaults(handler=_make_handler("state", "set_parallel_fields_cmd"), _cmd_path="state set-parallel-fields")

    p_state_fin = sub_state.add_parser("finalize", help="收尾：判定顶层 status")
    p_state_fin.set_defaults(handler=_make_handler("state", "finalize"), _cmd_path="state finalize")

    # ===== verify =====
    p_verify = sub.add_parser("verify", help="Verify quality gates and cross-vendor routing invariants")
    sub_verify = p_verify.add_subparsers(dest="verify_cmd", required=True)
    p_verify_tests = sub_verify.add_parser("tests", help="按 repo 清单探测并真实复跑测试（不裸信自报）")
    p_verify_tests.add_argument("--config", default=None, help="显式 TOML 配置路径")
    p_verify_tests.set_defaults(handler=_make_handler("verify", "run_tests"), _cmd_path="verify tests")
    p_verify_routing = sub_verify.add_parser("routing", help="校验 coder/review 路由不变量（生成⊥验证 + MiMo 只许执行）")
    p_verify_routing.add_argument("--config", default=None, help="显式 TOML 配置路径")
    p_verify_routing.set_defaults(handler=_make_handler("verify", "run_routing"), _cmd_path="verify routing")

    # ===== doctor =====
    p_doctor = sub.add_parser("doctor", help="Check environment prerequisites, OpenSpec updates, or wire IDE discovery")
    p_doctor.add_argument("--wire", action="store_true", help="Plan, apply, or undo bidirectional IDE discovery wiring (dry-run by default)")
    p_doctor.add_argument("--hosts", default="", help="Comma-separated hosts for --wire (agy,claude,codex,cursor,t3,orca,kimi)")
    p_doctor.add_argument("--apply", action="store_true", help="Apply planned --wire or --update-openspec changes idempotently")
    p_doctor.add_argument("--undo", action="store_true", help="Cleanly undo Kapi-managed --wire entries")
    p_doctor.add_argument("--check-updates", action="store_true", help="Query upstream OpenSpec version (cached 24h, offline non-blocking)")
    p_doctor.add_argument("--update-openspec", action="store_true", help="Preview or apply a compatibility-gated OpenSpec update")
    p_doctor.add_argument("--auto-update-openspec", action="store_true", help="Auto-update OpenSpec strictly within compatible same-major range")
    p_doctor.add_argument("--allow-major", action="store_true", help="Explicitly authorize a major-version OpenSpec upgrade")
    p_doctor.set_defaults(handler=_make_handler("doctor", "run"), _cmd_path="doctor")

    # ===== openspec =====
    p_os = sub.add_parser("openspec", help="Inspect OpenSpec CLI compatibility and run gated updates")
    sub_os = p_os.add_subparsers(dest="openspec_cmd", required=True)
    p_os_st = sub_os.add_parser("status", help="Show OpenSpec binary, version, compatibility range, and optional upstream latest")
    p_os_st.add_argument("--check-updates", action="store_true")
    p_os_st.add_argument("--force-refresh", action="store_true")
    p_os_st.set_defaults(handler=_make_handler("openspec_tool", "cli_openspec_status"), _cmd_path="openspec status")
    p_os_up = sub_os.add_parser("update", help="Preview or apply a pinned, file-locked OpenSpec update (dry-run by default)")
    p_os_up.add_argument("--version", dest="target_version", default=None, help="Explicit SemVer target (e.g. 2.4.2)")
    p_os_up.add_argument("--apply", "--yes", dest="apply", action="store_true", help="Execute the update after preview checks")
    p_os_up.add_argument("--auto", action="store_true", help="Auto-update only within the same major version")
    p_os_up.add_argument("--allow-major", action="store_true", help="Explicitly authorize a major-version transition")
    p_os_up.set_defaults(handler=_make_handler("openspec_tool", "cli_openspec_update"), _cmd_path="openspec update")

    # ===== spec =====
    p_spec = sub.add_parser("spec", help="Specification-side review loop and consistency analysis")
    sub_spec = p_spec.add_subparsers(dest="spec_cmd", required=True)
    p_spec_an = sub_spec.add_parser("analyze", help="spec↔tasks 漂移/覆盖检查（实现前闸门）")
    p_spec_an.add_argument("--change", required=True, help="change-id")
    p_spec_an.set_defaults(handler=_make_handler("spec_analyze", "run"), _cmd_path="spec analyze")

    # ----- spec write（change: kapi-spec-writer） -----
    p_spec_write = sub_spec.add_parser("write", help="spec write 阶段（渲染 prompt / 装订 RESULT）")
    sub_spec_write = p_spec_write.add_subparsers(dest="spec_write_cmd", required=True)
    p_sw_run = sub_spec_write.add_parser("run", help="渲染 spec write prompt，恒 in-session（deferred=true）")
    p_sw_run.add_argument("--change", dest="change_id", required=True)
    p_sw_run.add_argument("--goal", default=None, help=("用户一句话原始目标原文（来自 /kapi-spec 自由目标参数），原样嵌入 " "write prompt 作为语义锚点；已存在 change-id 补全/修复场景可省略"))
    p_sw_run.add_argument(
        "--lessons-path",
        dest="lessons_path",
        default=None,
        help=("run 级 lessons.md 绝对路径（pilot-rewrite-gate 回写场景）；注入独立于 --goal 的" "「同 run 前置 change 失败模式（参考，非强制）」段落，省略时 prompt 与现状逐字等价"),
    )
    p_sw_run.add_argument("--config", default=None, help="显式 TOML 配置路径")
    p_sw_run.set_defaults(handler=_make_handler("spec_pipeline", "cli_spec_write_run"), _cmd_path="spec write run")
    p_sw_rec = sub_spec_write.add_parser("record", help="装订 spec write 的 RESULT 行（含越界修改 / 意外 commit 的确定性拦截）")
    p_sw_rec.add_argument("--change", dest="change_id", required=True)
    p_sw_rec.add_argument("--result", required=True)
    p_sw_rec.set_defaults(handler=_make_handler("spec_pipeline", "cli_spec_write_record"), _cmd_path="spec write record")

    # ----- spec interrogate（change: spec-writer-pattern-interrogation） -----
    p_spec_int = sub_spec.add_parser("interrogate", help="模式盘问阶段（write 轮前的硬前置：枚举仓库内 analog + 假设 + 开放问题）")
    sub_spec_int = p_spec_int.add_subparsers(dest="spec_interrogate_cmd", required=True)
    p_si_run = sub_spec_int.add_parser("run", help="渲染 pattern-interrogation prompt，恒 in-session（deferred=true）")
    p_si_run.add_argument("--change", dest="change_id", required=True)
    p_si_run.add_argument("--goal", default=None, help="用户一句话原始目标原文（来自 /kapi-spec 自由目标参数），原样嵌入盘问 prompt；补全场景可省略")
    p_si_run.add_argument("--config", default=None, help="显式 TOML 配置路径")
    p_si_run.set_defaults(handler=_make_handler("spec_pipeline", "cli_spec_interrogate_run"), _cmd_path="spec interrogate run")
    p_si_rec = sub_spec_int.add_parser("record", help="装订 spec interrogate 的 RESULT 行，并独立解析 ## Open Questions 的 bullet 数")
    p_si_rec.add_argument("--change", dest="change_id", required=True)
    p_si_rec.add_argument("--result", required=True)
    p_si_rec.set_defaults(handler=_make_handler("spec_pipeline", "cli_spec_interrogate_record"), _cmd_path="spec interrogate record")
    p_si_dec = sub_spec_int.add_parser("decide", help="纯机械追加：把用户裁决原文追加进 pattern-interrogation.md 的 ## User Decisions (Interactive) 段")
    p_si_dec.add_argument("--change", dest="change_id", required=True)
    p_si_dec.add_argument("--decisions-md", dest="decisions_md", required=True)
    p_si_dec.set_defaults(handler=_make_handler("spec_pipeline", "cli_spec_interrogate_decide"), _cmd_path="spec interrogate decide")

    # ----- spec fix（change: kapi-spec-writer） -----
    p_spec_fix = sub_spec.add_parser("fix", help="spec fix 阶段（渲染 prompt / 装订 RESULT）")
    sub_spec_fix = p_spec_fix.add_subparsers(dest="spec_fix_cmd", required=True)
    p_sf_run = sub_spec_fix.add_parser("run", help="渲染 spec fix-rN prompt（只含上一轮已签发的 blocking findings）")
    p_sf_run.add_argument("--change", dest="change_id", required=True)
    p_sf_run.add_argument("--round", dest="round_n", type=int, required=True)
    p_sf_run.add_argument("--config", default=None, help="显式 TOML 配置路径")
    p_sf_run.set_defaults(handler=_make_handler("spec_pipeline", "cli_spec_fix_run"), _cmd_path="spec fix run")
    p_sf_rec = sub_spec_fix.add_parser("record", help="装订 spec fix-rN 的 RESULT 行")
    p_sf_rec.add_argument("--change", dest="change_id", required=True)
    p_sf_rec.add_argument("--round", dest="round_n", type=int, required=True)
    p_sf_rec.add_argument("--result", required=True)
    p_sf_rec.set_defaults(handler=_make_handler("spec_pipeline", "cli_spec_fix_record"), _cmd_path="spec fix record")

    # ----- spec review（change: kapi-spec-writer） -----
    p_spec_review = sub_spec.add_parser("review", help="独立的 spec 语义评审（openspec validate → gate_cmd → LLM）")
    sub_spec_review = p_spec_review.add_subparsers(dest="spec_review_cmd", required=True)
    p_sr_run = sub_spec_review.add_parser("run", help="跑完整一轮 spec review")
    p_sr_run.add_argument("--change", dest="change_id", required=True)
    p_sr_run.add_argument("--round", dest="round_n", type=int, required=True)
    p_sr_run.add_argument(
        "--engine",
        choices=["codex", "claude"],
        default=None,
        help=("覆盖 spec_review 引擎（优先级：本参数 > 配置文件 [spec_review].engine " "显式值 > 生成源 backend-aware 默认：codex 生成→claude，其它生成→codex）"),
    )
    p_sr_run.add_argument("--timeout", type=int, default=900, help="单次引擎调用超时秒数")
    p_sr_run.add_argument("--retries", type=int, default=0, help="引擎失败重试次数")
    p_sr_run.add_argument("--codex-bin", dest="codex_bin", default=None, help="覆盖 codex 路径")
    p_sr_run.add_argument("--config", default=None, help="显式 TOML 配置路径")
    p_sr_run.add_argument("--extra-repo", action="append", default=None, help="只读挂载的关联仓库路径（可重复；支持跨仓契约联审，评审前后强校验零修改）")
    p_sr_run.add_argument("--no-noise-filter", action="store_true", help="关闭确定性 Anchor+Noise 过滤门（保留全部 high 为阻断）")
    p_sr_run.set_defaults(handler=_make_handler("spec_pipeline", "cli_spec_review_run"), _cmd_path="spec review run")

    # ===== git =====
    p_git = sub.add_parser("git", help="Git hygiene checks (branch, worktree, commits)")
    sub_git = p_git.add_subparsers(dest="git_cmd", required=True)
    p_git_br = sub_git.add_parser("branch-for", help="为 change 切到确定性分支 change/<id>")
    p_git_br.add_argument("--change", required=True)
    p_git_br.set_defaults(handler=_make_handler("git_ops", "cli_branch_for"), _cmd_path="git branch-for")
    p_git_ec = sub_git.add_parser("ensure-clean", help="工作树脏则拒绝（exit 1）")
    p_git_ec.set_defaults(handler=_make_handler("git_ops", "cli_ensure_clean"), _cmd_path="git ensure-clean")
    p_git_ci = sub_git.add_parser("commit", help="git add -A + commit（消息可派生）")
    p_git_ci.add_argument("--message", default=None)
    p_git_ci.add_argument("--change", default=None)
    p_git_ci.add_argument("--phase", default=None)
    p_git_ci.set_defaults(handler=_make_handler("git_ops", "cli_commit"), _cmd_path="git commit")

    # ===== cost / clean / migrate-legacy =====
    p_cost = sub.add_parser("cost", help="Break down token spend by backend")
    p_cost.add_argument("--since", default=None, help="如 7d/24h/30m/ISO")
    p_cost.set_defaults(handler=_make_handler("cost", "run"), _cmd_path="cost")
    p_clean = sub.add_parser("clean", help="Clean stale or aborted run directories (dry-run by default)")
    p_clean.add_argument("--yes", action="store_true", help="Actually delete files (default: dry-run)")
    p_clean.add_argument("--keep-days", dest="keep_days", type=int, default=14)
    p_clean.set_defaults(handler=_make_handler("clean", "run"), _cmd_path="clean")
    p_migrate = sub.add_parser("migrate-legacy", help="Migrate pre-1.0.1 storage directories into ~/.kapi (dry-run by default, --apply to execute)")
    p_migrate.add_argument("--apply", action="store_true", help="Apply migration (default: print plan only)")
    p_migrate.add_argument("--home", default=None, help=argparse.SUPPRESS)
    p_migrate.set_defaults(handler=_make_handler("migrate_legacy", "run"), _cmd_path="migrate-legacy")

    # ===== telemetry =====
    p_tel = sub.add_parser("telemetry", help="Cross-run telemetry stream (~/task_log/_telemetry/events.ndjson) and aggregates")
    sub_tel = p_tel.add_subparsers(dest="telemetry_cmd", required=True)

    p_tel_emit = sub_tel.add_parser("emit", help="手动追加一条指标事件（排错用；正常由 pipeline/events/agent 自动 emit）")
    p_tel_emit.add_argument("--kind", required=True, help="事件类型，如 phase.exit / review.round")
    p_tel_emit.add_argument("--seq", type=int, default=None)
    p_tel_emit.add_argument("--change-id", default=None)
    p_tel_emit.add_argument("--phase", default=None)
    p_tel_emit.add_argument("--status", default=None, choices=["done", "failed", None])
    p_tel_emit.add_argument("--duration-ms", dest="duration_ms", type=int, default=None)
    p_tel_emit.add_argument("--proj-key", dest="proj_key", default=None)
    p_tel_emit.add_argument("--run-ts", dest="run_ts", default=None)
    p_tel_emit.add_argument("--extra", default=None, help="合并到 record 的 JSON 对象")
    p_tel_emit.set_defaults(handler=_make_handler("telemetry", "cli_emit"), _cmd_path="telemetry emit")

    p_tel_tail = sub_tel.add_parser("tail", help="看最近 N 条原始 telemetry 事件")
    p_tel_tail.add_argument("--kind", default=None, help="仅保留某 kind")
    p_tel_tail.add_argument("--last", type=int, default=20)
    p_tel_tail.set_defaults(handler=_make_handler("telemetry", "cli_tail"), _cmd_path="telemetry tail")

    p_tel_agg = sub_tel.add_parser("agg", help="按维度聚合并写 aggregates/by-<by>.json")
    p_tel_agg.add_argument("--by", choices=["phase", "change", "week"], default=None, help="省略则三个维度全跑")
    p_tel_agg.add_argument("--since", default=None, help="只统计该窗口内的事件，如 7d / 24h / 30m / ISO 8601")
    p_tel_agg.add_argument("--no-write", action="store_true", help="只在 stdout 输出，不写 aggregates/")
    p_tel_agg.set_defaults(handler=_make_handler("telemetry", "cli_agg"), _cmd_path="telemetry agg")

    p_tel_hot = sub_tel.add_parser("hotspots", help="按 (failure_rate × p50_duration × retries) 排序，给出最值得优化的前 N 个 phase")
    p_tel_hot.add_argument("--top", type=int, default=5)
    p_tel_hot.add_argument("--since", default=None)
    p_tel_hot.set_defaults(handler=_make_handler("telemetry", "cli_hotspots"), _cmd_path="telemetry hotspots")

    p_tel_est = sub_tel.add_parser("estimate-tokens", help="单文件 token 估算（bytes/4）")
    p_tel_est.add_argument("file")
    p_tel_est.set_defaults(handler=_make_handler("telemetry", "cli_estimate_tokens"), _cmd_path="telemetry estimate-tokens")

    p_tel_cages = sub_tel.add_parser("cages", help="统计各硬轨跨 run 触发次数；untriggered=0 触发（删除候选），no_data=计数不可信（未接线或观测面错配）")
    p_tel_cages.add_argument("--since", default=None, help="只统计该窗口内的触发计数，如 90d / 30d / ISO 8601")
    p_tel_cages.add_argument("--min-runs", dest="min_runs", type=int, default=None, help="runs_observed 达到该阈值才列出 deletion_candidates（默认 5）")
    p_tel_cages.set_defaults(handler=_make_handler("telemetry", "cli_cages"), _cmd_path="telemetry cages")

    # ===== spec-report =====
    p_spec_rep = sub.add_parser("spec-report", help="Generate post-archive agent performance receipt (md + json + telemetry)")
    sub_spec_rep = p_spec_rep.add_subparsers(dest="spec_report_cmd", required=True)
    p_spec_rep_render = sub_spec_rep.add_parser("render", help="从 STATE_JSON + _telemetry + git 派生三产物（仅限 archived 终态）")
    p_spec_rep_render.add_argument("--seq", type=int, required=True)
    p_spec_rep_render.set_defaults(handler=_make_handler("spec_report", "render"), _cmd_path="spec-report render")

    # ===== checks（Project Check Ratchet：项目级确定性检查自进化棘轮） =====
    p_checks = sub.add_parser("checks", help="Project-level deterministic check ratchet (init/prove/promote/run/retire/audit)")
    sub_checks = p_checks.add_subparsers(dest="checks_cmd", required=True)

    p_chk_init = sub_checks.add_parser("init", help="脚手架化目标仓库 .kapi/checks/ 目录与配置")
    p_chk_init.add_argument("--repo", default=None, help="目标仓库路径（默认当前 git 根）")
    p_chk_init.set_defaults(handler=_make_handler("ratchet", "cli_init"), _cmd_path="checks init")

    p_chk_prove = sub_checks.add_parser("prove", help="Red-Before-Green 正向机械证伪并生成 SHA-256 凭据")
    p_chk_prove.add_argument("--repo", default=None)
    p_chk_prove.add_argument("--base", required=True, help="修复前 commit ref")
    p_chk_prove.add_argument("--head", required=True, help="修复后 commit ref")
    p_chk_prove.add_argument("--id", dest="check_id", required=True, help="Check 唯一标识")
    p_chk_prove.add_argument("--files", required=True, help="逗号分隔的 check 相对文件路径")
    p_chk_prove.add_argument("--command-json", dest="command_json", required=True, help="JSON argv 数组")
    p_chk_prove.add_argument("--test-command-json", dest="test_command_json", default=None, help="可选 fixture 测试 JSON argv")
    p_chk_prove.add_argument("--engine", required=True, choices=["typecheck", "ast-grep", "ruff", "eslint", "semgrep", "invariant-test", "regression-test"])
    p_chk_prove.add_argument("--layer", default="L4", choices=["L1", "L2", "L3", "L4"])
    p_chk_prove.add_argument("--budget-ms", dest="budget_ms", type=int, default=5000)
    p_chk_prove.add_argument("--repeat", type=int, default=3)
    p_chk_prove.add_argument("--proof-mode", dest="proof_mode", default="base_red", choices=["base_red", "fixture_red"])
    p_chk_prove.add_argument("--expected-exception", dest="expected_exception", default="AssertionError")
    p_chk_prove.add_argument("--receipt-out", dest="receipt_out", default=None, help="输出 prove-receipt.json 路径")
    p_chk_prove.set_defaults(handler=_make_handler("ratchet", "cli_prove"), _cmd_path="checks prove")

    p_chk_promote = sub_checks.add_parser("promote", help="校验凭据与异源评审后经 WAL 原子晋升并锁定 protect_paths")
    p_chk_promote.add_argument("--repo", default=None)
    p_chk_promote.add_argument("--prove-receipt", dest="prove_receipt", required=True)
    p_chk_promote.add_argument("--review", required=True, help="异源 review.json 路径")
    p_chk_promote.add_argument("--origin-change", dest="origin_change", default="")
    p_chk_promote.add_argument("--origin-finding", dest="origin_finding", default="")
    p_chk_promote.set_defaults(handler=_make_handler("ratchet", "cli_promote"), _cmd_path="checks promote")

    p_chk_run = sub_checks.add_parser("run", help="0-Token 批量运行全部 active checks")
    p_chk_run.add_argument("--repo", default=None)
    p_chk_run.add_argument("--layer", default=None, choices=["L1", "L2", "L3", "L4"])
    p_chk_run.add_argument("--id", dest="check_id", default=None)
    p_chk_run.set_defaults(handler=_make_handler("ratchet", "cli_run"), _cmd_path="checks run")

    p_chk_retire = sub_checks.add_parser("retire", help="显式合并/升级/退役既有 check（保留台账历史）")
    p_chk_retire.add_argument("--repo", default=None)
    p_chk_retire.add_argument("--id", dest="check_id", required=True)
    p_chk_retire.add_argument("--reason", required=True)
    p_chk_retire.add_argument("--superseded-by", dest="superseded_by", default=None)
    p_chk_retire.set_defaults(handler=_make_handler("ratchet", "cli_retire"), _cmd_path="checks retire")

    p_chk_audit = sub_checks.add_parser("audit", help="审计项目棘轮健康度与缺失二进制")
    p_chk_audit.add_argument("--repo", default=None)
    p_chk_audit.set_defaults(handler=_make_handler("ratchet", "cli_audit"), _cmd_path="checks audit")

    p_chk_draft = sub_checks.add_parser("draft", help="从已证实的 Gate 阻塞缺陷自动起草 Red-Before-Green 棘轮检查")
    p_chk_draft.add_argument("--repo", default=None)
    p_chk_draft.add_argument("--session-id", dest="session_id", default=None, help="Gate session ID（默认取当前仓库最新会话）")
    p_chk_draft.add_argument("--finding-id", dest="finding_id", default=None, help="指定要棘轮化的 finding_id")
    p_chk_draft.add_argument("--finding-json", dest="finding_json", default=None, help="可选外部 finding JSON 文件路径")
    p_chk_draft.add_argument("--base", default=None, help="失败 commit SHA（默认取 Gate 会话 rejected_sha）")
    p_chk_draft.add_argument("--head", default=None, help="修复 commit SHA（默认取 Gate 会话 fixed_sha）")
    p_chk_draft.add_argument("--id", dest="check_id", default=None, help="自定义 check_id")
    p_chk_draft.add_argument("--write", action="store_true", help="将脚手架文件写入磁盘（默认仅预览）")
    p_chk_draft.add_argument("--overwrite", action="store_true", help="允许覆盖已有草稿文件")
    p_chk_draft.set_defaults(handler=_make_handler("ratchet", "cli_draft"), _cmd_path="checks draft")

    p_chk_harden = sub_checks.add_parser("harden", help="Diff 级变异测试探测薄弱测试并生成 Ratchet 加固草稿")
    p_chk_harden.add_argument("--repo", default=None, help="目标仓库路径（默认当前 git 根）")
    p_chk_harden.add_argument("--base", default=None, help="基线 commit/分支（默认 merge-base with main 或 HEAD~1）")
    p_chk_harden.add_argument("--head", default="HEAD", help="候选 commit（默认 HEAD）")
    p_chk_harden.add_argument("--mode", choices=["sampled", "full"], default="sampled")
    p_chk_harden.add_argument("--mutant-budget", dest="mutant_budget", type=int, default=12)
    p_chk_harden.add_argument("--test-cmd", dest="test_cmd", default=None, help="可选测试命令（空格分词，无 shell）")
    p_chk_harden.set_defaults(handler=_make_handler("ratchet", "cli_harden"), _cmd_path="checks harden")

    # ===== Kapi 3.0 =====
    from .v3.cli_v3 import register_v3_parsers

    register_v3_parsers(sub)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.error("未识别的命令")
    handler(args)


if __name__ == "__main__":
    main()
