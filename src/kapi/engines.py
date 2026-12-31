"""Review 引擎抽象与具体实现。

为何抽象：``kapi review run`` 历史上硬编码 ``codex exec --output-schema`` 子进程；
现在希望同样的 review 管线支持用 ``claude -p`` 跑同一份 focus prompt。

两种引擎的差异：

- **Codex**：原生支持 ``--output-schema``，把符合 schema 的 JSON 直接写到 ``-o`` 指定文件，
  stdout/stderr 流到 events 文件。
- **Claude**：``claude -p`` 没有 schema 强约束，需要把 schema 内联进 prompt 末尾，
  从 stdout 提取 balanced JSON 对象后再写到 ``review_out``。stderr / stdout 原文落 events。

两种引擎的契约共享同一份 :class:`ReviewRunInputs`，返回 exit code（0 成功）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import tomllib
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .config import ReviewEngineConfig


# Claude 引擎自定义 exit code：表示 claude 子进程返回 0、但 stdout 里
# 没法提取出合法 JSON 对象。选 65 是为了避开 codex 常见的 0/1/124/127 与
# shell 通用范围。
CLAUDE_JSON_EXTRACT_FAILED_RC = 65


class EngineError(Exception):
    """引擎构造或可执行文件查找失败。"""


@dataclass(frozen=True)
class ReviewRunInputs:
    """单次 review 调用的输入。"""

    repo_root: Path
    schema_path: Path
    focus_text: str
    review_out: Path
    events_out: Path
    timeout_sec: int
    portable_timeout: Path
    extra_dirs: tuple[Path, ...] = ()
    readonly: bool = False
    empirical_scratch: Path | None = None
    readonly_runtime: dict[str, object] | None = None
    mounted_candidates: tuple[tuple[str, Path, str, str], ...] = ()


class ReviewEngine(ABC):
    """review 引擎抽象。"""

    name: str

    @abstractmethod
    def run(self, inputs: ReviewRunInputs) -> int:
        """执行一次 review；副作用：写 ``review_out`` + ``events_out``，返回 exit code。"""


# ============================================================
# Codex
# ============================================================


# codex exec 的 agent-loop 语义：模型一旦发出一条**不含任何工具调用的纯文本消息**，
# 本次 exec 立即结束，并把该文本写入 --output-last-message 文件。实测中模型常在"准备下一步"
# 时发一句旁白（如"让我去读 X"），exec 因此在产出终判 JSON 之前就收尾，落盘的是散文而非 JSON。
# 下面这段约束显式告知模型该机制，要求过程一律走工具调用、唯一文本消息必须是最终 JSON。
_CODEX_LOOP_GUARD = (
    "\n\n---\n\n"
    "**【codex exec 运行机制 — 必须遵守】**\n"
    "你运行在非交互的 codex exec 模式。一旦你发出一条**不包含任何工具调用的纯文本消息**，"
    "本次运行会立即结束、不再继续。因此：\n"
    "- 在你准备好输出最终 JSON 之前，**绝不要**单独发出旁白文本（例如"
    "“让我去读 X”“接下来运行测试”“我已收集完信息，现在开始分析”）。\n"
    "- 需要执行命令时，**直接在该步发起工具调用**，不要先用文本宣告你的计划。\n"
    "- 命令输出被截断时，直接用更精确的命令（缩小范围 / 分段）重新取，**不要**用文本描述你要做什么。\n"
    "- 你**只能发出一条文本消息**，且它必须是符合上方 output-schema 的最终 JSON 对象，"
    "不含 markdown 围栏、不含任何解释性文字。\n"
)


def codex_disable_mcp_args(
    env: Mapping[str, str] | None = None,
    *,
    allow_env_allowlist: bool = False,
) -> list[str]:
    """Return `-c` flags that disable global MCP servers & apps inside sandboxed `codex exec`.

    Prevents multi-minute cold-start timeouts from user-global MCP servers (e.g. OAuth
    servers in `~/.codex/config.toml`) while preserving user auth, proxy, and model_provider.
    Set `KAPI_CODEX_KEEP_MCP=1` to keep all MCP servers.
    When `allow_env_allowlist=True` (Worker dispatches only — NEVER read-only Verifiers),
    `KAPI_CODEX_ALLOW_MCP=name1,name2` selectively keeps fast local tool MCPs enabled.
    """
    src = os.environ if env is None else env
    if allow_env_allowlist and (src.get("KAPI_CODEX_KEEP_MCP") or "").strip().lower() in ("1", "true", "yes"):
        return []
    allow_raw = (src.get("KAPI_CODEX_ALLOW_MCP") or "").strip() if allow_env_allowlist else ""
    allowed_mcp = {item.strip() for item in allow_raw.split(",") if item.strip()} if allow_raw else set()
    args: list[str] = ["-c", "features.apps=false"]
    if not allow_env_allowlist:
        # Step-0 Verifier isolation: disable the kapi@kapi plugin (and its bundled .mcp.json).
        # Never synthesize mcp_servers.kapi.enabled=false unless [mcp_servers.kapi] exists in config.toml
        # (codex-cli 0.179+ rejects a transport-less mcp_servers.<name> stub table on startup).
        args.extend(["-c", 'plugins."kapi@kapi".enabled=false'])
    codex_home = (src.get("CODEX_HOME") or "").strip()
    cfg_path = (Path(codex_home).expanduser() if codex_home else (Path.home() / ".codex")) / "config.toml"
    if not cfg_path.is_file():
        return args
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return args
    mcp = data.get("mcp_servers")
    if isinstance(mcp, dict):
        for name in sorted(mcp):
            if (
                isinstance(name, str)
                and name
                and name not in allowed_mcp
                and "." not in name
                and not any(ch.isspace() or ch in "=\"'" for ch in name)
            ):
                args.extend(["-c", f"mcp_servers.{name}.enabled=false"])
    return args


def _scrubbed_review_env(
    engine_name: str,
    *,
    empirical_scratch: Path | None = None,
    readonly_runtime: dict[str, object] | None = None,
) -> dict[str, str]:
    """Minimal scrubbed env for review/verifier engines (no KAPI_* or unrelated host secrets)."""
    safe_keys = (
        "PATH",
        "HOME",
        "USER",
        "LANG",
        "LC_ALL",
        "TERM",
        "TMPDIR",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "UV_CACHE_DIR",
        "NPM_CONFIG_CACHE",
        "GOMODCACHE",
        "XDG_CACHE_HOME",
    )
    if engine_name == "codex":
        engine_keys: tuple[str, ...] = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_HOME")
    elif engine_name == "agy":
        engine_keys = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_HOME")
    else:
        engine_keys = ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR")
    env = {k: os.environ[k] for k in (*safe_keys, *engine_keys) if k in os.environ}
    env["KAPI_INTERNAL_SUBPROCESS"] = "verifier"
    if empirical_scratch is not None:
        es = str(empirical_scratch.resolve())
        env["KAPI_VERIFIER_SCRATCH_DIR"] = es
        env["TMPDIR"] = es
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if isinstance(readonly_runtime, dict):
            py_parts: list[str] = []
            co = str(readonly_runtime.get("checkout_dir") or "").strip()
            if co:
                src_d = Path(co) / "src"
                if src_d.is_dir():
                    py_parts.append(str(src_d))
                py_parts.append(co)
            sp = str(readonly_runtime.get("python_site_packages") or "").strip()
            if sp:
                py_parts.append(sp)
            if py_parts:
                env["PYTHONPATH"] = os.pathsep.join(py_parts)
            np = str(readonly_runtime.get("node_path") or "").strip()
            if np:
                env["NODE_PATH"] = np
    return env


class CodexEngine(ReviewEngine):
    """``codex exec`` 子进程封装（保留 ``--output-schema`` 强约束）。"""

    name = "codex"

    def __init__(
        self,
        codex_bin: str,
        *,
        model: str | None = None,
        reasoning_effort: str = "high",
    ):
        self.codex_bin = codex_bin
        self.model = model
        self.reasoning_effort = reasoning_effort

    def run(self, inputs: ReviewRunInputs) -> int:
        empirical_scratch = inputs.empirical_scratch.resolve() if inputs.empirical_scratch is not None else None
        if empirical_scratch is not None:
            # L2 Empirical Verifier Mode: ONLY empirical_scratch is writable (--cd under workspace-write).
            # Candidate checkouts and frozen OpenSpec dirs are NEVER passed to --add-dir (which grants write access);
            # they remain OS a-w + pre/post SHA-256 verified and readable by absolute path.
            cd_dir = empirical_scratch
            sandbox_mode = "workspace-write"
            add_dirs: tuple[Path, ...] = ()
        else:
            cd_dir = inputs.repo_root
            sandbox_mode = "read-only"
            add_dirs = inputs.extra_dirs
        cmd = [
            str(inputs.portable_timeout),
            str(inputs.timeout_sec),
            self.codex_bin,
            "exec",
            "--cd",
            str(cd_dir),
            "--sandbox",
            sandbox_mode,
            "--skip-git-repo-check",
            "-c",
            f"model_reasoning_effort={self.reasoning_effort}",
            "--output-schema",
            str(inputs.schema_path),
            "-o",
            str(inputs.review_out),
            "--json",
        ]
        if self.model:
            cmd += ["--model", self.model]
        # Read-only Verifiers NEVER inherit worker KAPI_CODEX_ALLOW_MCP allowlist
        cmd += codex_disable_mcp_args(allow_env_allowlist=False)
        for extra_dir in add_dirs:
            cmd += ["--add-dir", str(extra_dir)]
        cmd.append("-")
        inputs.review_out.parent.mkdir(parents=True, exist_ok=True)
        inputs.events_out.parent.mkdir(parents=True, exist_ok=True)
        stdin_text = inputs.focus_text + _CODEX_LOOP_GUARD
        run_env = _scrubbed_review_env(
            "codex",
            empirical_scratch=empirical_scratch,
            readonly_runtime=inputs.readonly_runtime,
        )
        with inputs.events_out.open("wb") as ev:
            proc = subprocess.run(
                cmd,
                input=stdin_text.encode("utf-8"),
                stdout=ev,
                stderr=subprocess.STDOUT,
                env=run_env,
                check=False,
            )
        return proc.returncode


# ============================================================
# Claude
# ============================================================


_CLAUDE_OUTPUT_HINT = (
    "\n\n---\n\n"
    "**输出格式硬约束（claude -p 模式）**：\n"
    "- 不要使用 markdown 围栏（不要 ```json）。\n"
    "- 不要写任何解释、致歉、前后缀文字。\n"
    "- 输出消息的第一个字符必须是 `{`，最后一个字符必须是 `}`。\n"
    "- JSON 必须严格符合上方 Schema；多余字段会被拒绝。\n"
)


class ClaudeEngine(ReviewEngine):
    """``claude -p`` 子进程封装。

    Prompt 拼装：focus_text + Schema 内联块 + 严格输出指令。
    输出处理：从 stdout 提取 balanced JSON 对象后写到 ``review_out``。
    """

    name = "claude"

    def __init__(
        self,
        claude_bin: str,
        *,
        model: str | None = None,
        extra_args: tuple[str, ...] = (),
    ):
        self.claude_bin = claude_bin
        self.model = model
        self.extra_args = tuple(extra_args)

    def run(self, inputs: ReviewRunInputs) -> int:
        prompt = self._compose_prompt(inputs.focus_text, inputs.schema_path)

        cmd: list[str] = [
            str(inputs.portable_timeout),
            str(inputs.timeout_sec),
            self.claude_bin,
            "-p",
            "--output-format",
            "text",
        ]
        empirical_scratch = inputs.empirical_scratch.resolve() if inputs.empirical_scratch is not None else None
        if self.model:
            cmd += ["--model", self.model]
        if inputs.readonly:
            # Always keep Bash disabled & isolate external MCPs/skills for Claude readonly reviews.
            cmd += [
                "--permission-mode",
                "plan",
                "--disallowedTools",
                "Edit,Write,NotebookEdit,Bash",
                "--strict-mcp-config",
                "--disable-slash-commands",
            ]
        for extra_dir in inputs.extra_dirs:
            cmd += ["--add-dir", str(extra_dir)]
        cmd += list(self.extra_args)

        inputs.review_out.parent.mkdir(parents=True, exist_ok=True)
        inputs.events_out.parent.mkdir(parents=True, exist_ok=True)

        run_env = _scrubbed_review_env("claude", empirical_scratch=empirical_scratch)

        with inputs.events_out.open("wb") as ev:
            ev.write(b"# claude -p invocation\n")
            ev.write(("# cmd: " + " ".join(cmd) + "\n").encode("utf-8"))
            ev.write(b"# --- prompt below ---\n")
            ev.write(prompt.encode("utf-8"))
            ev.write(b"\n# --- claude stdout below ---\n")
            ev.flush()

            proc = subprocess.run(
                cmd,
                cwd=str(inputs.repo_root),
                input=prompt.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=ev,
                env=run_env,
                check=False,
            )
            stdout_bytes = proc.stdout or b""
            ev.write(stdout_bytes)

        if proc.returncode != 0:
            return proc.returncode

        text = stdout_bytes.decode("utf-8", errors="replace")
        block = extract_json_object(text)
        if block is None:
            with inputs.events_out.open("ab") as ev:
                ev.write(
                    b"\n# ERROR: failed to extract JSON object from claude stdout\n"
                )
            return CLAUDE_JSON_EXTRACT_FAILED_RC
        try:
            parsed = json.loads(block)
        except json.JSONDecodeError as e:
            with inputs.events_out.open("ab") as ev:
                ev.write(
                    f"\n# ERROR: json.loads failed on extracted block: {e}\n".encode(
                        "utf-8"
                    )
                )
            return CLAUDE_JSON_EXTRACT_FAILED_RC
        inputs.review_out.write_text(
            json.dumps(parsed, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return 0

    @staticmethod
    def _compose_prompt(focus_text: str, schema_path: Path) -> str:
        schema_block = ""
        try:
            schema_text = schema_path.read_text(encoding="utf-8")
        except OSError:
            schema_text = ""
        if schema_text:
            schema_block = (
                "\n\n---\n\n## 输出必须匹配的 JSON Schema\n\n"
                "```\n" + schema_text.strip() + "\n```\n"
            )
        return focus_text + schema_block + _CLAUDE_OUTPUT_HINT


# ============================================================
# Antigravity (agy) Read-Only Verifier Engine
# ============================================================

_AGY_READONLY_GUARD = (
    "\n\n---\n\n"
    "**【Antigravity (`agy --print`) Read-Only Headless Constraints — MANDATORY】**\n"
    "You are running in non-interactive headless read-only `--mode plan --print` mode:\n"
    "- Shell/terminal `command` (`Bash`) execution cannot prompt for approval in headless mode and WILL BE AUTO-DENIED.\n"
    "- **NEVER** call any shell, terminal, or Bash command tool (`git`, `rg`, `pytest`, `python`, etc.).\n"
    "- Inspect the mounted read-only checkout files exclusively using your built-in read-only file & search tools "
    "(`read_file`, `grep_search`, `find_by_name`, `list_dir`) together with any unified diff context included below.\n"
    "- Return your final structured verdict matching the JSON schema.\n"
)

_AGY_TIERED_MODEL_RE = re.compile(r"-(?:none|low|medium|high|xhigh|max)$", re.IGNORECASE)
_SHA_HEX_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")


def _render_agy_diff_context(
    mounted_candidates: tuple[tuple[str, Path, str, str], ...],
    *,
    allowed_roots: set[Path],
    max_chars: int = 48_000,
) -> str:
    """Pre-compute unified git diff context strictly from trusted mounted checkouts.

    Never parses untrusted prompt text (`focus_text`) for filesystem paths or git revisions,
    preventing prompt-injected commit messages from leaking diffs of unrelated local repositories.
    """
    if not mounted_candidates:
        return ""
    per_repo_budget = max(8_000, max_chars // max(1, len(mounted_candidates)))
    sections: list[str] = []
    for repo_key, raw_checkout, raw_base, raw_cand in mounted_candidates:
        base_sha = str(raw_base or "").strip()
        cand_sha = str(raw_cand or "").strip()
        if not base_sha or not cand_sha or base_sha == cand_sha:
            continue
        if not (_SHA_HEX_RE.fullmatch(base_sha) and _SHA_HEX_RE.fullmatch(cand_sha)):
            continue
        try:
            checkout_res = Path(raw_checkout).resolve()
        except OSError:
            continue
        if checkout_res not in allowed_roots or not checkout_res.is_dir():
            continue
        try:
            proc = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "-C",
                    str(checkout_res),
                    "diff",
                    "--no-ext-diff",
                    "--unified=3",
                    f"{base_sha}..{cand_sha}",
                ],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            continue
        diff_txt = proc.stdout
        truncated_note = ""
        if len(diff_txt) > per_repo_budget:
            diff_txt = diff_txt[:per_repo_budget]
            truncated_note = (
                f"\n... [diff truncated at {per_repo_budget} chars; use `read_file` / `grep_search` on `{checkout_res}` for full file context]"
            )
        sections.append(
            f"### Unified Diff (`{repo_key}` @ `{checkout_res}`, `{base_sha[:12]}..{cand_sha[:12]}`)\n"
            f"```diff\n{diff_txt.rstrip()}{truncated_note}\n```"
        )
    if not sections:
        return ""
    return "\n\n## Pre-Computed Unified Diff (Read-Only Reference)\n\n" + "\n\n".join(sections)


def _unwrap_agy_json_output(raw_text: str) -> tuple[dict[str, object] | None, str | None]:
    """Unwrap `agy --output-format json` envelope (`structured_output` / `response`) or direct review JSON."""
    block = extract_json_object(raw_text)
    if block is None:
        return None, "failed to extract JSON object from agy stdout"
    try:
        parsed = json.loads(block)
    except json.JSONDecodeError as exc:
        return None, f"json.loads failed on agy block: {exc}"
    if not isinstance(parsed, dict):
        return None, "agy JSON output is not an object"
    if "verdict" in parsed:
        return parsed, None
    # Real `agy --output-format json --json-schema` envelope
    structured = parsed.get("structured_output")
    if isinstance(structured, dict) and "verdict" in structured:
        return structured, None
    resp_text = parsed.get("response")
    if isinstance(resp_text, str) and resp_text.strip():
        inner_block = extract_json_object(resp_text)
        if inner_block is not None:
            try:
                inner_obj = json.loads(inner_block)
                if isinstance(inner_obj, dict) and "verdict" in inner_obj:
                    return inner_obj, None
            except json.JSONDecodeError:
                pass
    denied = parsed.get("denied_actions")
    status = parsed.get("status")
    return None, f"Missing AGY structured output (status={status!r}, denied_actions={denied!r})"


_SAFE_CONV_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,128}$")


def _extract_agy_denied_conversation_id(raw_text: str) -> str | None:
    """Return `conversation_id` when headless `agy` exited 0 with `denied_actions` and no verdict."""
    block = extract_json_object(raw_text)
    if block is None:
        return None
    try:
        parsed = json.loads(block)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or not parsed.get("denied_actions"):
        return None
    cid = str(parsed.get("conversation_id") or "").strip()
    if cid and _SAFE_CONV_ID_RE.fullmatch(cid):
        return cid
    return None


class AgyEngine(ReviewEngine):
    """``agy --mode plan --sandbox --output-format json --print <prompt>`` read-only verifier engine."""

    name = "agy"

    def __init__(
        self,
        agy_bin: str,
        *,
        model: str | None = None,
        reasoning_effort: str = "medium",
    ):
        self.agy_bin = agy_bin
        self.model = model
        self.reasoning_effort = reasoning_effort

    def run(self, inputs: ReviewRunInputs) -> int:
        allowed_roots = {Path(inputs.repo_root).resolve(), *(Path(d).resolve() for d in inputs.extra_dirs)}
        diff_block = _render_agy_diff_context(inputs.mounted_candidates, allowed_roots=allowed_roots)
        base_prompt = ClaudeEngine._compose_prompt(inputs.focus_text + diff_block, inputs.schema_path)
        guard_top = _AGY_READONLY_GUARD.lstrip("- \n")
        full_prompt = guard_top + "\n" + base_prompt + _AGY_READONLY_GUARD
        effort = self.reasoning_effort if self.reasoning_effort in ("low", "medium", "high") else "medium"

        inputs.review_out.parent.mkdir(parents=True, exist_ok=True)
        inputs.events_out.parent.mkdir(parents=True, exist_ok=True)

        extra_dirs = list(inputs.extra_dirs)
        prompt_file: Path | None = None
        if len(full_prompt.encode("utf-8", errors="replace")) > 96_000:
            # Avoid Linux 128 KiB MAX_ARG_STRLEN E2BIG on large prompts by staging in review_out.parent
            prompt_file = (inputs.review_out.parent / f"{inputs.review_out.stem}.agy-prompt.md").resolve()
            prompt_file.write_text(full_prompt, encoding="utf-8")
            if prompt_file.parent not in extra_dirs:
                extra_dirs.append(prompt_file.parent)
            cli_prompt = (
                f"{guard_top}\n"
                f"Read the complete review instructions and pre-computed diff context from `{prompt_file}` using `read_file` "
                "(NEVER invoke any shell/terminal/Bash `command` tool), inspect the mounted read-only checkout files "
                "exclusively with `read_file` / `grep_search` / `find_by_name` / `list_dir`, "
                "and output ONLY the final JSON verdict matching `--json-schema`."
            )
        else:
            cli_prompt = full_prompt

        def _build_base_cmd(timeout_s: int) -> list[str]:
            c: list[str] = [
                str(inputs.portable_timeout),
                str(max(1, int(timeout_s))),
                self.agy_bin,
                "--mode",
                "plan",
                "--sandbox",
                "--disable-slash-commands",
            ]
            # Tiered AGY model IDs (e.g. `gemini-4-neon-high`, `claude-opus-5-5-high`) embed their
            # effort level and fail with `rc=1: --model ... conflicts with --effort=...` if `--effort` is passed.
            if not (self.model and _AGY_TIERED_MODEL_RE.search(self.model.strip())):
                c += ["--effort", effort]
            c += [
                "--output-format",
                "json",
                "--json-schema",
                str(inputs.schema_path),
            ]
            if self.model:
                c += ["--model", self.model]
            for extra_dir in extra_dirs:
                c += ["--add-dir", str(extra_dir)]
            return c

        cmd = [*_build_base_cmd(inputs.timeout_sec), "--print", cli_prompt]

        empirical_scratch = inputs.empirical_scratch.resolve() if inputs.empirical_scratch is not None else None
        run_env = _scrubbed_review_env(
            "agy",
            empirical_scratch=empirical_scratch,
            readonly_runtime=inputs.readonly_runtime,
        )

        t0 = time.monotonic()
        try:
            with inputs.events_out.open("wb") as ev:
                ev.write(b"# agy --mode plan --print invocation\n")
                ev.write(("# cmd: " + " ".join(cmd[:-1]) + " <prompt>\n").encode("utf-8"))
                ev.flush()
                proc = subprocess.run(
                    cmd,
                    cwd=str(inputs.repo_root),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=ev,
                    env=run_env,
                    check=False,
                )
                stdout_bytes = proc.stdout or b""
                ev.write(stdout_bytes)

            if proc.returncode != 0:
                return proc.returncode

            text = stdout_bytes.decode("utf-8", errors="replace")
            unwrapped, err_detail = _unwrap_agy_json_output(text)
            if unwrapped is None:
                denied_cid = _extract_agy_denied_conversation_id(text)
                rem_sec = int(inputs.timeout_sec - (time.monotonic() - t0))
                if denied_cid and rem_sec >= 15:
                    resume_prompt = (
                        "Shell/Bash `command` execution is disabled in headless `--mode plan`. "
                        "Do NOT call any `command`/Bash tool. Using ONLY `read_file`, `grep_search`, "
                        "`find_by_name`, `list_dir`, and the pre-computed unified diff already provided, "
                        "complete your review now and emit the structured JSON verdict matching `--json-schema`."
                    )
                    resume_cmd = [*_build_base_cmd(rem_sec), "--resume", denied_cid, "--print", resume_prompt]
                    with inputs.events_out.open("ab") as ev:
                        ev.write(f"\n# agy denied_actions recovery --resume {denied_cid}\n".encode("utf-8"))
                        ev.flush()
                        proc2 = subprocess.run(
                            resume_cmd,
                            cwd=str(inputs.repo_root),
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE,
                            stderr=ev,
                            env=run_env,
                            check=False,
                        )
                        out2 = proc2.stdout or b""
                        ev.write(out2)
                    if proc2.returncode == 0:
                        unwrapped, err_detail = _unwrap_agy_json_output(out2.decode("utf-8", errors="replace"))
        finally:
            if prompt_file is not None:
                prompt_file.unlink(missing_ok=True)

        if unwrapped is None:
            with inputs.events_out.open("ab") as ev:
                ev.write(f"\n# ERROR: {err_detail}\n".encode("utf-8"))
            return CLAUDE_JSON_EXTRACT_FAILED_RC
        inputs.review_out.write_text(
            json.dumps(unwrapped, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return 0


# ============================================================
# JSON 提取
# ============================================================


_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n\s*```", re.DOTALL | re.IGNORECASE)


def extract_json_object(text: str) -> str | None:
    """从任意文本里抽出第一个 balanced JSON 对象字面量。

    顺序：

    1. 整段 strip 后已经是 ``{...}`` → 直接返回。
    2. 出现 ```` ```json ... ``` ```` 围栏 → 返回围栏内文本。
    3. 用栈匹配第一个 ``{...}``（识别字符串与转义，不会被 ``}`` in string 干扰）。

    全部失败返回 ``None``。
    """
    if not text:
        return None
    s = text.strip()
    if s.startswith("{") and s.endswith("}"):
        return s

    m = _FENCE_RE.search(s)
    if m:
        candidate = m.group(1).strip()
        if candidate.startswith("{") and candidate.endswith("}"):
            return candidate

    depth = 0
    start_idx = -1
    in_string = False
    escape = False
    for i, ch in enumerate(s):
        if in_string:
            if escape:
                escape = False
                continue
            if ch == "\\":
                escape = True
                continue
            if ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch == "{":
            if depth == 0:
                start_idx = i
            depth += 1
        elif ch == "}":
            if depth == 0:
                continue
            depth -= 1
            if depth == 0 and start_idx >= 0:
                return s[start_idx : i + 1]
    return None


# ============================================================
# 工厂
# ============================================================


def get_engine(
    cfg: ReviewEngineConfig,
    *,
    name_override: str | None = None,
    codex_bin_override: str | None = None,
) -> ReviewEngine:
    """根据配置 + 可选 CLI 覆盖返回引擎实例。"""
    name = (name_override or cfg.engine or "codex").lower()
    if name == "codex":
        bin_path = codex_bin_override or cfg.codex_bin or shutil.which("codex")
        if not bin_path:
            raise EngineError(
                "未找到 codex 命令；请安装或在配置 [review.codex] bin = ... 指定"
            )
        return CodexEngine(bin_path)
    if name == "claude":
        bin_path = cfg.claude_bin or shutil.which("claude")
        if not bin_path:
            raise EngineError(
                "未找到 claude 命令；请安装 Claude Code CLI 或在配置 [review.claude] bin = ... 指定"
            )
        return ClaudeEngine(
            bin_path, model=cfg.claude_model, extra_args=cfg.claude_extra_args
        )
    raise EngineError(f"未知 review engine：{name!r}（仅支持 codex / claude）")
