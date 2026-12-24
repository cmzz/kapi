"""Workspace command launchers for the HTTP tool loop.

A CWD alone offers no filesystem isolation. Only local Git staging/commit has a
shell-free fallback when the OS cannot provide a confined command process.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from pathlib import Path


def _git(argv: list[str], root: Path) -> list[str] | None:
    if argv[:1] != ["git"]:
        return None
    args = argv[1:]
    if args[:2] == ["-c", "commit.gpgsign=false"]:
        args = args[2:]
    options = [
        "git",
        "--literal-pathspecs",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "commit.gpgsign=false",
    ]
    if args[:2] == ["commit", "-m"] and len(args) == 3:
        return [*options, *args]
    if args[:1] == ["add"] and len(args) > 1:
        names = args[2:] if args[1] == "--" else args[1:]
        if not names:
            return None
        for name in names:
            path = (root / name).resolve()
            if (
                name.startswith("-")
                or not path.is_relative_to(root)
                or any(
                    part.casefold() == ".git" for part in path.relative_to(root).parts
                )
            ):
                return None
        return [*options, "add", "--", *names]
    return None


def commands(
    command: str,
    cwd: Path,
    *,
    scratch_dir: Path | None = None,
) -> list[list[str]]:
    root = cwd.resolve()
    scratch = scratch_dir.resolve() if scratch_dir is not None else None
    git_chain = [_git(shlex.split(c), root) for c in command.split("&&")]
    if all(git_chain):
        return git_chain
    shell = ["/bin/sh", "-c", command]
    system = [
        "/usr",
        "/bin",
        "/lib",
        "/lib64",
        "/opt/homebrew",
        "/opt/local",
        "/System",
        "/Library",
    ]
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        paths = " ".join(f'(subpath "{p}")' for p in system)
        path = json.dumps(str(root), ensure_ascii=False)
        scratch_rule_r = ""
        scratch_rule_w = ""
        meta_literals: set[str] = {"/", "/private", "/private/var", "/private/tmp", "/tmp", "/var", "/opt"}
        for anchor in [root, *( [scratch] if scratch is not None else [] )]:
            cur_a = anchor
            while True:
                meta_literals.add(str(cur_a))
                if cur_a.parent == cur_a:
                    break
                cur_a = cur_a.parent
        meta_rules = " ".join(f"(literal {json.dumps(m, ensure_ascii=False)})" for m in sorted(meta_literals))
        if scratch is not None:
            sp = json.dumps(str(scratch), ensure_ascii=False)
            scratch_rule_r = f" (subpath {sp})"
            scratch_rule_w = f" (subpath {sp})"
        policy = f"""(version 1)
          (deny default)
          (allow process-fork process-exec sysctl-read mach-lookup)
          (allow network-bind (local ip "localhost:*"))
          (allow network-inbound (local ip "localhost:*"))
          (allow network-outbound (remote ip "localhost:*"))
          (allow file-read-metadata {meta_rules} {paths} (subpath {path}){scratch_rule_r})
          (allow file-read* (literal "/") {paths} (subpath {path}){scratch_rule_r} (subpath "/dev") (subpath "/private/var/db/dyld"))
          (allow file-write* (subpath {path}){scratch_rule_w} (literal "/dev/null"))
          (deny file-write* (subpath {json.dumps(str(root / ".git"), ensure_ascii=False)}))"""
        return [["/usr/bin/sandbox-exec", "-p", policy, *shell]]
    bwrap = shutil.which("bwrap")
    if sys.platform.startswith("linux") and bwrap:
        bind = [arg for p in system if os.path.isdir(p) for arg in ("--ro-bind", p, p)]
        metadata = (
            ["--ro-bind", str(root / ".git"), "/workspace/.git"]
            if (root / ".git").exists()
            else []
        )
        scratch_bind = ["--bind", str(scratch), str(scratch)] if scratch is not None else []
        return [
            [
                bwrap,
                "--die-with-parent",
                "--unshare-all",
                *bind,
                "--dev",
                "/dev",
                "--proc",
                "/proc",
                "--tmpfs",
                "/tmp",
                "--bind",
                str(root),
                "/workspace",
                *scratch_bind,
                *metadata,
                "--chdir",
                "/workspace",
                *shell,
            ]
        ]
    raise ValueError("workspace command isolation unavailable")
