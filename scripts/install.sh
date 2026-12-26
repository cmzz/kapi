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
  run uv tool install --force --from . kapi
else
  run uv tool install --force "git+${REPO_URL}"
  SRC_DIR=""
fi

if [ "$SKIP_PLUGINS" -eq 0 ]; then
  if [ -z "$SRC_DIR" ]; then
    TMP_CLONE="$(mktemp -d)"
    trap 'rm -rf "$TMP_CLONE"' EXIT
    echo "==> Cloning Kapi plugin bundle to temporary directory..."
    run git clone --depth 1 "$REPO_URL" "$TMP_CLONE"
    SRC_DIR="$TMP_CLONE"
  fi

  if command -v claude >/dev/null 2>&1; then
    echo "==> Claude Code detected — registering plugin..."
    run claude plugin marketplace add "$SRC_DIR" || true
    run claude plugin install kapi@kapi --scope user || true
  fi

  if command -v codex >/dev/null 2>&1; then
    echo "==> Codex CLI detected — registering plugin..."
    run codex plugin marketplace add "$SRC_DIR" || true
    run codex plugin add kapi@kapi || true
  fi

  if command -v agy >/dev/null 2>&1; then
    echo "==> Antigravity (agy) detected — building & installing goal plugin..."
    AGY_DIR="${HOME}/.kapi/plugins/agy-kapi-goal"
    run mkdir -p "${HOME}/.kapi/plugins"
    run python3 "$SRC_DIR/scripts/build_goal_plugin.py" --out "$AGY_DIR" --force
    run agy plugin install "$AGY_DIR" || true
  fi
fi

echo "==> Verifying installation..."
if [ "$DRY_RUN" -eq 1 ]; then
  echo "[dry-run] kapi --version && kapi doctor && kapi goal env"
else
  export PATH="$HOME/.local/bin:$PATH"
  kapi --version
  kapi doctor || true
  kapi goal env || true
fi

echo "==> Done! Run '/kapi-goal' (Claude Code), '\$kapi:kapi-goal' (Codex), or 'kapi goal --help'."
