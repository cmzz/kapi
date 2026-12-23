"""kapi init：路径计算 / 目录创建 / schema 与 portable-timeout 自举 / session 识别 / 续跑探测。

模块命名为 init_cmd 而非 init，避免与 __init__.py 冲突。
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

from . import _io, _legacy, paths as _paths, schema, session, resume, git_chain as _git_chain, state as _state
from . import doctor as _doctor
from . import owner as _owner
from . import settings_auth as _settings_auth
from . import git_ops as _git_ops


PORTABLE_TIMEOUT_REL = ".local/bin/portable-timeout"

PORTABLE_TIMEOUT_SCRIPT = r"""#!/usr/bin/env bash
# portable-timeout: 跨平台 timeout（GNU timeout / gtimeout / perl alarm 三级回退）
# 用法: portable-timeout SECONDS COMMAND [ARGS...]
# 退出码：透传子命令；超时 124；用法错误 2；命令不存在 127
set -u
if [ "$#" -lt 2 ]; then
  echo "usage: portable-timeout SECONDS COMMAND [ARGS...]" >&2
  exit 2
fi
if command -v timeout >/dev/null 2>&1; then
  exec timeout --kill-after=10 "$@"
elif command -v gtimeout >/dev/null 2>&1; then
  exec gtimeout --kill-after=10 "$@"
else
  exec perl -e '
    use strict; use warnings;
    use POSIX ":sys_wait_h";
    my $secs = shift @ARGV;
    my $pid = fork;
    die "fork: $!" unless defined $pid;
    if ($pid == 0) { exec { $ARGV[0] } @ARGV; exit 127; }
    my $timed_out = 0;
    local $SIG{ALRM} = sub {
      $timed_out = 1;
      kill "TERM", $pid;
      for (1..10) { sleep 1; last if waitpid($pid, WNOHANG) > 0; }
      if (waitpid($pid, WNOHANG) == 0) {
        kill "KILL", $pid;
        waitpid($pid, 0);
      }
      exit 124;
    };
    alarm $secs;
    waitpid $pid, 0;
    my $rc = $?;
    alarm 0;
    exit 124 if $timed_out;
    if ($rc & 127) { exit 128 + ($rc & 127); }
    exit ($rc >> 8);
  ' "$@"
fi
"""


def ensure_portable_timeout(home: Path | None = None) -> tuple[Path, bool]:
    """写 portable-timeout wrapper 到 ~/.local/bin/portable-timeout（若不存在）。

    返回 (path, created)。
    """
    h = home or Path.home()
    target = h / PORTABLE_TIMEOUT_REL
    if target.exists() and os.access(target, os.X_OK):
        return target, False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(PORTABLE_TIMEOUT_SCRIPT, encoding="utf-8")
    mode = target.stat().st_mode
    target.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return target, True


def _emit_shell_exports(payload: dict) -> None:
    """[Deprecated since v0.2] 以 shell export 行格式输出关键字段到 stdout。

    v0.2 起子命令默认通过 ``run.json`` + ``active.json`` 自包含 resolve，
    无需 ``eval "$(kapi init --shell-exports)"``。保留此分支仅为向后兼容。
    """
    # 单引号包裹值（值不含单引号；路径里不可能）
    key_map = [
        ("KAPI_REPO_ROOT", payload["repo_root"]),
        ("KAPI_PROJ_KEY", payload["proj_key"]),
        ("KAPI_TASK_LOG_DIR", payload["task_log_dir"]),
        ("KAPI_RUN_TS", payload["run_ts"]),
        ("KAPI_RUN_DIR", payload["run_dir"]),
        ("KAPI_STATE_JSON", payload["state_json"]),
        ("KAPI_STATE_MD", payload["state_md"]),
        ("KAPI_INDEX_FILE", payload["index_file"]),
        ("KAPI_SCHEMA_PATH", payload["schema_path"]),
        ("KAPI_RUN_EVENTS", payload["run_events"]),
        ("KAPI_SESSION_ID", payload["session_id"]),
        ("KAPI_TRANSCRIPT_PATH", payload["transcript_path"]),
        ("KAPI_SESSION_SOURCE", payload["session_source"]),
        ("KAPI_NEEDS_RESUME", "true" if payload["needs_resume"] else "false"),
        ("KAPI_RESUME_STATE_JSON", payload.get("resume_state_json") or ""),
        ("KAPI_MODE", payload["mode"]),
        ("KAPI_RUNTIME_HOST", payload["runtime_host"]),
        ("KAPI_FRESH", "true" if payload["fresh"] else "false"),
    ]
    out_lines = [f"export {k}='{v}'" for k, v in key_map]
    # Compatibility (until 2.0): scripts written for the pre-1.0 CLI read the legacy prefix.
    out_lines += [
        f"export {_legacy.LEGACY_ENV_PREFIX}{k[len(_legacy.ENV_PREFIX):]}='{v}'" for k, v in key_map
    ]
    sys.stdout.write("\n".join(out_lines) + "\n")


def _get_current_branch(repo_root: Path, runner=subprocess.run) -> str:
    """获取当前分支名（detached HEAD 时返回空字符串）。"""
    import os as _os
    env = dict(_os.environ)
    env["LC_ALL"] = "C"
    proc = runner(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        env=env,
    )
    val = (proc.stdout or "").strip()
    return "" if val == "HEAD" else val


def _mark_initializing_skeleton_orphan(init_file: Path) -> None:
    """将 initializing 骨架文件的 status 更新为 'orphan'。

    worktree 缺失/残破时调用，使 clean 命令可以发现并回收该记录。
    写入失败时静默忽略（保守：不因孤儿标记失败而中断 init）。
    """
    try:
        data = json.loads(init_file.read_text(encoding="utf-8"))
        data["status"] = "orphan"
        init_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (OSError, json.JSONDecodeError):
        pass


def _owner_alive_for_state_file(state_file: Path) -> bool:
    """读取 state/骨架 JSON 并做 owner 存活判定。

    读取失败（OSError / json.JSONDecodeError）时保守视为不存活——允许进入
    续跑候选池，与既有"缺信息即孤儿候选"的宽松向后兼容语义一致。
    """
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    return _owner.owner_alive(data)


def _scan_kapi_worktrees_for_resume(
    canonical_repo_root: Path,
    home: Path,
    runner=subprocess.run,
    takeover: bool = False,
) -> tuple[bool, Path | None, bool]:
    """扫描 kapi/* worktree，查找有 in-progress 或 initializing state 的悬空 worktree。

    返回 (needs_resume, worktree_root_or_None, is_initializing)。
    - needs_resume=True + is_initializing=False：in-progress 续跑，worktree_root 已有 plan state。
    - needs_resume=True + is_initializing=True：initializing 崩溃恢复，worktree 完好但
      init-run 未执行，调用方应复用该 worktree_root 重新走 init 流程（跳过 worktree 创建）。
    多个命中取 state mtime 最新（in-progress 优先于 initializing）。

    owner 存活门槛：in-progress 与 initializing 两类候选在进入候选池前 MUST 先过
    ``owner.owner_alive()`` 判定——owner 仍存活的 worktree 一律跳过（视为他人活跃
    run），只有 owner 已死（或无 owner 信息的旧 schema 文件）的候选才计入。
    ``takeover=True``（``kapi init --takeover``）时跳过该门槛，显式接管 owner 判定
    仍存活的候选（崩溃后心跳未过期时的手动恢复通道）；孤儿标记的 owner 门槛
    **不受** takeover 影响——接管是续跑语义，不是把他人骨架判残骸的许可。

    副作用：发现 worktree 缺失/残破的 initializing 记录时，将骨架文件的 status 更新为
    'orphan'（记录在案），以便后续 clean 命令可以发现并回收，同时 init 继续新建 worktree。
    孤儿标记同样过 owner 存活门槛：骨架 owner 仍存活（并发 init 的「骨架已落盘、
    worktree add 未完成」窗口）时跳过标记，避免把他人活跃 run 误判为残骸。
    """
    try:
        worktrees = _git_ops.list_worktrees(canonical_repo_root, runner=runner)
    except _git_ops.WorktreeError:
        return False, None, False

    in_progress_candidates: list[tuple[float, Path]] = []
    initializing_candidates: list[tuple[float, Path]] = []

    # 构建 git worktree 路径集合，用于反向扫描
    known_wt_dirs: set[Path] = set()

    for wt in worktrees:
        branch = wt.get("branch", "")
        # branch 形如 refs/heads/kapi/<run_ts>（兼容 1.0.0 及更早的 legacy 前缀）
        if not _legacy.is_run_branch_ref(branch):
            continue
        wt_path = Path(wt["path"])
        known_wt_dirs.add(wt_path)
        if not wt_path.is_dir():
            # Task 2.2: worktree 在 git 列表中但目录已缺失/残破 →
            # 检查 task_log 里是否有对应 initializing 骨架，标记孤儿
            try:
                wt_proj_key = _paths.proj_key_for(wt_path)
            except _paths.PathsError:
                continue
            wt_task_log_dir = home / "task_log" / wt_proj_key
            init_file = resume.find_latest_initializing(wt_task_log_dir)
            if init_file is not None:
                # owner 存活门槛：骨架 owner 仍存活时不得标孤儿（目录缺失可能是
                # 并发窗口/瞬态，标孤儿会把活跃 run 误判为可回收残骸）。
                if _owner_alive_for_state_file(init_file):
                    continue
                _mark_initializing_skeleton_orphan(init_file)
            continue
        # 按 worktree 路径推 task_log_dir
        try:
            wt_proj_key = _paths.proj_key_for(wt_path)
        except _paths.PathsError:
            continue
        wt_task_log_dir = home / "task_log" / wt_proj_key

        # 先检查 in-progress（优先级高于 initializing）
        state_file = resume.find_latest_in_progress(wt_task_log_dir)
        if state_file is not None:
            # owner 存活判定：owner 仍存活 → 他人活跃 run，不进候选池
            # （--takeover 显式接管时豁免）
            if not takeover and _owner_alive_for_state_file(state_file):
                continue
            try:
                mtime = state_file.stat().st_mtime
            except OSError:
                mtime = 0.0
            in_progress_candidates.append((mtime, wt_path))
            continue

        # 再检查 initializing（崩溃窗口中间态）
        init_file = resume.find_latest_initializing(wt_task_log_dir)
        if init_file is not None:
            # owner 存活判定：owner 仍存活 → 他人正在初始化，不进候选池
            # （--takeover 显式接管时豁免）
            if not takeover and _owner_alive_for_state_file(init_file):
                continue
            try:
                mtime = init_file.stat().st_mtime
            except OSError:
                mtime = 0.0
            initializing_candidates.append((mtime, wt_path))

    # Task 2.2 反向扫描：遍历 home/task_log/* 找 initializing 骨架，
    # 若骨架的 worktree_root 不在 git 列表中（骨架在 worktree add 之前/之后写入
    # 但 worktree add 从未完成），标记为孤儿。
    task_log_root = home / "task_log"
    if task_log_root.is_dir():
        for tl_dir in task_log_root.iterdir():
            if not tl_dir.is_dir():
                continue
            init_file = resume.find_latest_initializing(tl_dir)
            if init_file is None:
                continue
            try:
                skel = json.loads(init_file.read_text(encoding="utf-8"))
                wt_root_str = skel.get("worktree_root")
            except (OSError, json.JSONDecodeError):
                continue
            if not wt_root_str:
                continue
            wt_root = Path(wt_root_str)
            # 如果 worktree 不在 git 列表里且目录不存在 → 标记孤儿
            if wt_root not in known_wt_dirs and not wt_root.is_dir():
                # owner 存活门槛：骨架 owner 仍存活时不得标孤儿——并发 init 场景下
                # 对方可能正处于「骨架已落盘、git worktree add 尚未完成」的窗口，
                # 此时标孤儿会把活跃 run 误判为可回收残骸。
                if _owner_alive_for_state_file(init_file):
                    continue
                _mark_initializing_skeleton_orphan(init_file)

    # in-progress 优先
    if in_progress_candidates:
        in_progress_candidates.sort(reverse=True)
        return True, in_progress_candidates[0][1], False

    if initializing_candidates:
        initializing_candidates.sort(reverse=True)
        return True, initializing_candidates[0][1], True

    return False, None, False


def _provision_worktree(worktree_dir: Path, runner=subprocess.run) -> dict:
    """按 ``[worktree].provision_cmd`` 在新建 worktree 内执行一次性预备命令。

    尽力而为（仿 auto_auth 惯例）：未配置返回 ``{"ran": False}``；失败/超时仅
    ``[kapi:warn]`` 并置 ``ok=False``，绝不使 init 失败——provision 只是降低
    coder 在 worktree 内无法跑测试的概率，正确性硬轨仍是 record 的 rerun-tests。
    """
    import shlex

    from .config import Config, ConfigError, load_config

    try:
        cfg = load_config(worktree_dir)
    except ConfigError:
        cfg = Config()
    cmd = (cfg.worktree.provision_cmd or "").strip()
    if not cmd:
        return {"ran": False}
    argv = shlex.split(cmd)
    try:
        proc = runner(
            argv,
            cwd=worktree_dir,
            capture_output=True,
            text=True,
            timeout=600,
        )
        rc = proc.returncode
        tail = ((proc.stderr or "") + (proc.stdout or ""))[-500:]
    except subprocess.TimeoutExpired:
        rc = -1
        tail = "timeout(600s)"
    except OSError as e:
        rc = -1
        tail = str(e)
    ok = rc == 0
    if not ok:
        _io.warn(f"worktree provision 失败（rc={rc}），不阻塞 init：{cmd}")
    return {"ran": True, "ok": ok, "rc": rc, "cmd": cmd, "tail": tail if not ok else ""}


def run(args: argparse.Namespace, runner=subprocess.run) -> None:
    """init 主入口。"""
    home = Path.home()
    no_worktree: bool = getattr(args, "no_worktree", False)
    provision_info: dict = {"ran": False}

    # 1. 探测 git repo（canonical repo root，init 从主 checkout 运行）
    try:
        canonical_repo_root = _paths.detect_repo_root()
    except _paths.PathsError as e:
        _io.emit_error("not_git_repo", str(e), exit_code=3)
        return

    canonical_proj_key = _paths.proj_key_for(canonical_repo_root)

    # 2. worktree 模式：建新 worktree 前先续跑扫描
    worktree_root: Path | None = None
    kapi_branch: str | None = None
    base_branch: str | None = None
    run_ts_for_branch: str | None = None  # worktree 模式下与 kapi_branch 一致
    repo_root: Path = canonical_repo_root  # 默认值，step 4 可能覆盖

    if not no_worktree and not args.fresh:
        needs_resume_wt, resume_wt_path, is_initializing = _scan_kapi_worktrees_for_resume(
            canonical_repo_root, home, runner=runner,
            takeover=bool(getattr(args, "takeover", False)),
        )
        if needs_resume_wt and resume_wt_path is not None:
            if not is_initializing:
                # 命中悬空 in-progress kapi worktree → 续跑，不新建
                _io.emit({
                    "needs_resume": True,
                    "worktree_root": str(resume_wt_path),
                    "canonical_proj_key": canonical_proj_key,
                })
                return
            else:
                # 命中 initializing 崩溃中间态 → 复用该 worktree，跳过创建步骤
                worktree_root = resume_wt_path
                repo_root = worktree_root
                # 从骨架文件读回 kapi_branch / run_ts_for_branch
                _recovered = False
                try:
                    wt_proj_key_tmp = _paths.proj_key_for(resume_wt_path)
                    wt_task_log_tmp = home / "task_log" / wt_proj_key_tmp
                    init_file = resume.find_latest_initializing(wt_task_log_tmp)
                    if init_file is not None:
                        skel = json.loads(init_file.read_text(encoding="utf-8"))
                        run_ts_for_branch = skel.get("run_ts") or ""
                        kapi_branch = _legacy.get_branch(skel) or (
                            f"{_legacy.BRANCH_PREFIX}{run_ts_for_branch}" if run_ts_for_branch else None
                        )
                        base_branch = skel.get("base_branch")
                        _recovered = True
                except (OSError, json.JSONDecodeError, _paths.PathsError):
                    pass
                if not _recovered:
                    # 骨架不可读时回退：从 git worktree list 推断
                    try:
                        for wt_entry in _git_ops.list_worktrees(canonical_repo_root, runner=runner):
                            if Path(wt_entry["path"]) == resume_wt_path:
                                branch_ref = wt_entry.get("branch", "")
                                if _legacy.is_run_branch_ref(branch_ref):
                                    kapi_branch = branch_ref[len("refs/heads/"):]
                                    run_ts_for_branch = _legacy.strip_run_branch_prefix(kapi_branch)
                                break
                    except _git_ops.WorktreeError:
                        pass

    # 3. 续跑探测：仅 --no-worktree 时检查 canonical task_log。
    #    worktree 模式下悬空扫描（步骤 2）若未命中，直接建新 worktree + needs_resume=false；
    #    不能用 canonical task_log 的旧 run_ts 来键入新 worktree，否则 state 路径错位。
    task_log_dir_for_resume = home / "task_log" / canonical_proj_key
    resume_state_json: Path | None = None
    needs_resume = False
    if not args.fresh and no_worktree:
        if task_log_dir_for_resume.is_dir():
            candidate = resume.find_latest_in_progress(task_log_dir_for_resume)
            _takeover = bool(getattr(args, "takeover", False))
            if candidate is not None and (
                _takeover or not _owner_alive_for_state_file(candidate)
            ):
                resume_state_json = candidate
                needs_resume = True
            # owner 存活且未 --takeover → resume_state_json 保持 None，
            # needs_resume 保持 False，步骤 5 走"新生成 run_ts"分支，等价于"未发现候选"。

    # 4. worktree 模式：创建 worktree + 分支（跳过条件：已从 initializing 恢复）
    if not no_worktree and worktree_root is None:
        run_ts_for_branch = _paths.make_run_ts()
        kapi_branch = f"{_legacy.BRANCH_PREFIX}{run_ts_for_branch}"
        base_branch = _get_current_branch(canonical_repo_root, runner=runner)
        worktree_dir = _legacy.home_dir(home) / "worktrees" / canonical_proj_key / run_ts_for_branch

        # 意向落盘（骨架）：在建 worktree 前写 plan-state skeleton（status=initializing），
        # 使「worktree 已建但 init-run 未执行」的崩溃窗口有可被续跑扫描发现的记录。
        _wt_proj_key = _paths.proj_key_for(worktree_dir)
        _wt_task_log = home / "task_log" / _wt_proj_key
        _wt_task_log.mkdir(parents=True, exist_ok=True)
        _skeleton_path = _wt_task_log / f"{run_ts_for_branch}-plan-state.json"
        _skeleton: dict = {
            "schema_version": 2,
            "run_ts": run_ts_for_branch,
            "status": "initializing",
            "worktree_root": str(worktree_dir),
            "kapi_branch": kapi_branch,
            "base_branch": base_branch,
            "plan_order": [],
            "progress": [],
            # owner 存活信息：owner_pid + 心跳在骨架落盘时写入；
            # owner_session_id 先置 None（session 探测发生在骨架写入之后）。
            "owner_session_id": None,
            **_owner.capture_owner_fields(),
        }
        # 原子替换写（tmp + os.replace）：与 write_state() 落盘出口共享同一机制，
        # 失败整体向上抛出，不留缺 owner 字段的半态新文件。
        _state._atomic_write_text(
            _skeleton_path,
            json.dumps(_skeleton, ensure_ascii=False, indent=2) + "\n",
        )

        try:
            _git_ops.add_worktree(
                canonical_repo_root,
                path=worktree_dir,
                branch=kapi_branch,
                base_ref="HEAD",
                runner=runner,
            )
        except _git_ops.WorktreeError as e:
            _io.emit_error("worktree_create_failed", str(e), exit_code=3)
            return
        worktree_root = worktree_dir
        repo_root = worktree_root
        provision_info = _provision_worktree(worktree_dir)
    elif not no_worktree and worktree_root is not None:
        # initializing 恢复：repo_root 和 worktree_root 已在 step 2 设置
        pass
    else:
        repo_root = canonical_repo_root

    # 5. 决定本次使用的 run_ts / paths
    if needs_resume and resume_state_json is not None:
        # 复用旧 run 的 ts
        try:
            old = json.loads(resume_state_json.read_text(encoding="utf-8"))
            old_run_ts = old.get("run_ts") or resume_state_json.name.replace("-plan-state.json", "")
        except (OSError, json.JSONDecodeError):
            old_run_ts = resume_state_json.name.replace("-plan-state.json", "")
        p = _paths.compute_paths(repo_root, run_ts=old_run_ts, home=home)
    else:
        if not no_worktree:
            # worktree 模式用已生成的 run_ts（与 kapi_branch 一致）；
            # run_ts_for_branch 在 step 2（initializing 恢复）或 step 4（新建）时赋值。
            # 若两者均未设置（不应发生），generate_ts 作为保底。
            p = _paths.compute_paths(repo_root, run_ts=run_ts_for_branch or None, home=home)
        else:
            p = _paths.compute_paths(repo_root, home=home)

    # 如有 worktree 回指字段，构造带回指的 Paths
    from dataclasses import replace as _dc_replace
    if not no_worktree and worktree_root is not None:
        p = _dc_replace(
            p,
            canonical_repo_root=canonical_repo_root,
            canonical_proj_key=canonical_proj_key,
            base_branch=base_branch,
            kapi_branch=kapi_branch,
        )

    # 5b. 把 mode 落入 Paths（run.json 持久化后 record 阶段可读，无需 KAPI_MODE env）
    _init_mode = "auto" if args.auto else "interactive"
    _runtime_host = getattr(args, "runtime_host", "claude")
    p = _dc_replace(p, mode=_init_mode, runtime_host=_runtime_host)

    # 6. 确保目录
    _paths.ensure_dirs(p)

    # 6b. 落 run.json + active.json（v0.2 起作为子命令默认 resolve 入口）
    run_json_path = _paths.write_run_json(p)
    _paths.set_active(p.task_log_dir, p.run_ts)

    # 7. 自举 schema
    schema_created = schema.ensure_schema(p.schema_path)

    # 8. 自举 portable-timeout
    pt_path, pt_created = ensure_portable_timeout(home)

    # 9. session 识别
    sid, tx, src = session.detect_session(p.proj_key, home=home)

    # 10. sanity check：cc projects 目录
    if not (home / ".claude" / "projects" / p.proj_key).is_dir():
        _io.warn(
            f"cc projects 目录不存在：{home / '.claude' / 'projects' / p.proj_key}，"
            "session 串联可能受限"
        )

    if schema_created:
        _io.info(f"已写入 review schema：{p.schema_path}")
    if pt_created:
        _io.info(f"已写入 portable-timeout wrapper：{pt_path}")

    mode = _init_mode  # 已在步骤 5b 计算并落入 run.json

    # 10b. auto 授权：仅 --auto 时把项目授权写到主 checkout（live session 真正读取
    #      settings 的位置），而非 worktree（其 settings.json 不被 cwd 会话加载）。
    #      两处落盘：
    #      - settings.json：defaultMode=acceptEdits + harness Bash 白名单（可共享）。
    #      - settings.local.json：worktree 根 / task_log 等 cwd 外受信目录（机器专属
    #        绝对路径，gitignore，绝不污染可提交的 settings.json）。
    #      不阻塞 init。
    auto_auth: dict | None = None
    auto_local: dict | None = None
    if args.auto:
        try:
            auto_auth = _settings_auth.grant_auto_permissions(canonical_repo_root)
            if auto_auth.get("ok"):
                _io.info(f"已为 auto 模式授权：{auto_auth['path']}")
            else:
                _io.warn(f"auto 授权跳过（{auto_auth.get('skipped')}）：{auto_auth.get('path')}")
        except OSError as e:
            _io.warn(f"auto 授权失败（不阻塞 init）：{e}")
            auto_auth = {"ok": False, "error": str(e)}
        try:
            auto_local = _settings_auth.grant_auto_local_dirs(canonical_repo_root, home=home)
            if auto_local.get("ok"):
                _io.info(f"已授信 cwd 外目录（本地）：{auto_local['path']}")
            else:
                _io.warn(
                    f"cwd 外目录授信跳过（{auto_local.get('skipped')}）：{auto_local.get('path')}"
                )
        except OSError as e:
            _io.warn(f"cwd 外目录授信失败（不阻塞 init）：{e}")
            auto_local = {"ok": False, "error": str(e)}

    # 11. state_drift 扫描（仅 needs_resume 时执行）
    state_drift: dict | None = None
    if needs_resume and resume_state_json is not None:
        try:
            old_state = _state.read_state(resume_state_json)
            state_drift = _git_chain.scan_state_drift(p.repo_root, old_state)
        except (OSError, json.JSONDecodeError) as e:
            _io.warn(f"state_drift 扫描跳过：旧 state 不可读 ({e})")
            state_drift = None
        except RuntimeError as e:
            # git 缺失等：不阻塞 init
            _io.warn(f"state_drift 扫描失败：{e}")
            state_drift = None

    # 11b. 共读上下文体检（openspec/project.md）：复用 doctor 的同一检查函数，
    #      避免两处逻辑漂移。ok → null；warn → detail 字符串。该字段纯观察性、
    #      非阻断；检查函数内部已捕获 OSError 降级 warn，不会抛未捕获异常。
    _sc_check = _doctor._check_shared_context(repo_root=p.repo_root)
    shared_context_warning = (
        None if _sc_check["status"] == "ok" else _sc_check["detail"]
    )

    payload = {
        "repo_root": str(p.repo_root),
        "proj_key": p.proj_key,
        "task_log_dir": str(p.task_log_dir),
        "run_ts": p.run_ts,
        "run_dir": str(p.run_dir),
        "state_json": str(p.state_json),
        "state_md": str(p.state_md),
        "index_file": str(p.index_file),
        "schema_path": str(p.schema_path),
        "run_events": str(p.run_events),
        "run_json": str(run_json_path),
        "active_json": str(_paths.active_json_path_for(p.task_log_dir)),
        "session_id": sid,
        "transcript_path": tx,
        "session_source": src,
        "needs_resume": needs_resume,
        "resume_state_json": str(resume_state_json) if resume_state_json else None,
        "state_drift": state_drift,
        "shared_context_warning": shared_context_warning,
        "mode": mode,
        "runtime_host": p.runtime_host,
        "fresh": bool(args.fresh),
        "takeover": bool(getattr(args, "takeover", False)),
        "auto_auth": auto_auth,
        "auto_local_dirs": auto_local,
        "provision": provision_info,
        # worktree 回指字段（--no-worktree 时为 null）
        "worktree_root": str(worktree_root) if worktree_root else None,
        "kapi_branch": kapi_branch,
        "canonical_proj_key": canonical_proj_key,
        "canonical_repo_root": str(canonical_repo_root) if not no_worktree else None,
    }

    if args.shell_exports:
        _io.warn(
            "--shell-exports 已 deprecated（v0.2）；"
            "子命令现已自包含，无需再 eval 导出环境变量。"
        )
        _emit_shell_exports(payload)
    else:
        _io.emit(payload)
