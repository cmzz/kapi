#!/usr/bin/env bash
# Kapi one-line installer for humans and AI coding agents.
# Installs the `kapi` CLI via uv and optionally registers plugins for detected hosts.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/cmzz/kapi/main/scripts/install.sh | bash
#   bash scripts/install.sh --dry-run
#   bash scripts/install.sh --skip-plugins
set -euo pipefail

REPO_URL="${KAPI_REPO_URL:-https://github.com/cmzz/kapi.git}"
DRY_RUN=0
SKIP_PLUGINS=0

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --skip-plugins) SKIP_PLUGINS=1 ;;
    -h|--help)
      echo "Usage: install.sh [--dry-run] [--skip-plugins]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

run() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

echo "==> Checking prerequisites (git, uv)..."
command -v git >/dev/null 2>&1 || { echo "Error: git is required." >&2; exit 1; }
if ! command -v uv >/dev/null 2>&1; then
  echo "uv not found. Install uv first: https://docs.astral.sh/uv/getting-started/installation/" >&2
  exit 1
fi

echo "==> Installing kapi CLI via uv..."
if [ -f "pyproject.toml" ] && grep -q 'name = "kapi"' pyproject.toml 2>/dev/null; then
  SRC_DIR="$(pwd)"
  run uv tool install --reinstall --from . kapi
else
  run uv tool install --force "git+${REPO_URL}"
  SRC_DIR=""
fi

UV_BIN_DIR="$(uv tool dir --bin 2>/dev/null || echo "${HOME}/.local/bin")"
export PATH="${UV_BIN_DIR}:${HOME}/.local/bin:${PATH}"
KAPI_BIN="${UV_BIN_DIR}/kapi"
if [ ! -x "$KAPI_BIN" ]; then
  KAPI_BIN="kapi"
fi

if [ "$SKIP_PLUGINS" -eq 0 ]; then
  if [ -z "$SRC_DIR" ]; then
    TMP_CLONE="$(mktemp -d)"
    trap 'rm -rf "$TMP_CLONE"' EXIT
    echo "==> Cloning Kapi plugin bundle to temporary directory..."
    run git clone --depth 1 "$REPO_URL" "$TMP_CLONE"
    SRC_DIR="$TMP_CLONE"
  fi

  SYNCED=()
  WARNED=()

  if command -v claude >/dev/null 2>&1; then
    echo "==> Claude Code detected — registering plugin (with embedded kapi mcp)..."
    if run claude plugin marketplace add "$SRC_DIR" && run claude plugin install kapi@kapi --scope user; then
      SYNCED+=("claude")
    else
      WARNED+=("claude")
    fi
  fi

  if command -v codex >/dev/null 2>&1; then
    echo "==> Codex CLI detected — registering plugin (with embedded kapi mcp)..."
    if run codex plugin marketplace add "$SRC_DIR" && run codex plugin add kapi@kapi; then
      SYNCED+=("codex")
    else
      WARNED+=("codex")
    fi
  fi

  if command -v agy >/dev/null 2>&1; then
    echo "==> Antigravity (agy) detected — building & installing plugin (skills + mcp + rules)..."
    AGY_DIR="${HOME}/.kapi/plugins/agy-kapi-goal"
    run mkdir -p "${HOME}/.kapi/plugins"
    if run python3 "$SRC_DIR/scripts/build_goal_plugin.py" --out "$AGY_DIR" --force && run agy plugin install "$AGY_DIR"; then
      SYNCED+=("agy")
    else
      WARNED+=("agy")
    fi
  fi

  if command -v cursor-agent >/dev/null 2>&1 || command -v agent >/dev/null 2>&1 || [ -d "${HOME}/.cursor" ]; then
    echo "==> Cursor detected — wiring ~/.cursor/{skills,mcp.json,rules}..."
    if run "$KAPI_BIN" doctor --wire --hosts cursor --apply; then
      SYNCED+=("cursor")
    else
      WARNED+=("cursor")
    fi
  fi

  if command -v kimi >/dev/null 2>&1; then
    KIMI_DIR="${HOME}/.kapi/plugins/kimi-kapi"
    echo "==> Kimi Code detected — staging & installing persistent plugin bundle to $KIMI_DIR..."
    if [ "$DRY_RUN" -eq 1 ]; then
      echo "[dry-run] stage $SRC_DIR/plugins/kapi -> $KIMI_DIR (atomic swap)"
      SYNCED+=("kimi")
    elif python3 - "$SRC_DIR/plugins/kapi" "$KIMI_DIR" "$SRC_DIR/scripts/build_goal_plugin.py" <<'PY'
import importlib.util, json, shutil, sys, tempfile
from pathlib import Path
src, dst, mod_path = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
def _is_kimi_kapi(p: Path) -> bool:
    pj = p / ".kimi-plugin" / "plugin.json"
    if not pj.is_file():
        return False
    try:
        d = json.loads(pj.read_text(encoding="utf-8"))
        return isinstance(d, dict) and d.get("name") == "kapi"
    except Exception:
        return False
if not _is_kimi_kapi(src):
    raise SystemExit("invalid source .kimi-plugin/plugin.json")
if dst.exists() and not _is_kimi_kapi(dst):
    raise SystemExit(f"refusing to overwrite unmanaged directory: {dst}")
dst.parent.mkdir(parents=True, exist_ok=True)
stage = Path(tempfile.mkdtemp(prefix=".kimi-kapi-stage-", dir=str(dst.parent)))
try:
    shutil.copytree(src, stage, dirs_exist_ok=True)
    if dst.exists():
        spec = importlib.util.spec_from_file_location("bgp", mod_path)
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
        mod._atomic_swap_dirs(stage, dst)
        shutil.rmtree(stage, ignore_errors=True)
    else:
        stage.rename(dst)
except Exception:
    shutil.rmtree(stage, ignore_errors=True)
    raise
PY
    then
      SYNCED+=("kimi")
    else
      WARNED+=("kimi")
    fi
  fi

  if command -v t3 >/dev/null 2>&1 || [ -d "${HOME}/.t3" ]; then
    echo "==> T3Code detected — run 'kapi doctor --wire --hosts t3 --apply' inside a repo to add AGENTS.md routing."
    SYNCED+=("t3:ready")
  fi

  if command -v orca >/dev/null 2>&1; then
    echo "==> Orca detected — inherits Kapi discovery via hosted clients (AGY/Claude/Codex/Cursor)."
    SYNCED+=("orca:inherited")
  fi

  echo "==> Host sync summary: synced=[${SYNCED[*]:-none}] warned=[${WARNED[*]:-none}]"
fi

echo "==> Verifying installation..."
if [ "$DRY_RUN" -eq 1 ]; then
  echo "[dry-run] $KAPI_BIN --version && $KAPI_BIN doctor && $KAPI_BIN goal env"
else
  "$KAPI_BIN" --version
  "$KAPI_BIN" doctor || true
  "$KAPI_BIN" goal env || true
fi

echo "==> Done! Run '/kapi-goal' (Claude Code), '\$kapi:kapi-goal' (Codex), or 'kapi goal --help'."
