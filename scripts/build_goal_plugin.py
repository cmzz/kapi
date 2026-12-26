"""Build a goal-only native Antigravity plugin from the canonical workflow."""

import argparse
import ctypes
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path


def _atomic_swap_dirs(stage: Path, target: Path) -> None:
    """Atomically exchange ``stage`` and ``target`` with zero missing-directory window."""
    src_b = os.fsencode(stage)
    dst_b = os.fsencode(target)
    if sys.platform == "darwin":
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libc.renameatx_np.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        libc.renameatx_np.restype = ctypes.c_int
        rc = libc.renameatx_np(-2, src_b, -2, dst_b, 0x00000002)  # AT_FDCWD=-2, RENAME_SWAP=2
        if rc != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(stage), None, str(target))
        return
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        libc.renameat2.restype = ctypes.c_int
        rc = libc.renameat2(-100, src_b, -100, dst_b, 2)  # AT_FDCWD=-100, RENAME_EXCHANGE=2
        if rc != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(stage), None, str(target))
        return
    raise OSError(f"Atomic directory exchange is unsupported on platform {sys.platform!r}")


def _is_kapi_plugin_dir(path: Path) -> bool:
    pj = path / ".antigravity-plugin" / "plugin.json"
    if not pj.is_file():
        return False
    try:
        return json.loads(pj.read_text(encoding="utf-8")).get("name") == "kapi"
    except Exception:
        return False


def build(out: Path, *, force: bool = False) -> None:
    root = Path(__file__).resolve().parents[1] / "plugins" / "kapi"
    manifest = json.loads((root / ".claude-plugin/plugin.json").read_text())
    logo = Path(__file__).resolve().parents[1] / "docs" / "assets" / "kapi-logo.png"
    source = (root / "skills/kapi-goal/SKILL.md").read_text()
    goal_cmd_bytes = (root / "commands/kapi-goal.md").read_bytes()
    logo_bytes = logo.read_bytes()

    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        if not force:
            raise ValueError("Use a new or empty output directory")
        if not out.is_dir() or not _is_kapi_plugin_dir(out):
            raise ValueError(f"Refusing to overwrite non-kapi directory: {out}")

    out.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{out.name}-stage-", dir=str(out.parent)))
    try:
        (stage / ".antigravity-plugin").mkdir()
        (stage / "assets").mkdir()
        (stage / "assets/logo.png").write_bytes(logo_bytes)
        (stage / ".antigravity-plugin/plugin.json").write_text(json.dumps({
            "name": manifest["name"], "version": manifest["version"],
            "description": "OpenSpec goals with independent verification.",
            "logo": "./assets/logo.png",
            "skills": ["./skills/kapi-goal"],
        }, indent=2) + "\n")
        target = stage / "skills/kapi-goal"
        (target / "references").mkdir(parents=True)
        (target / "SKILL.md").write_text(source.replace("../../commands/", "references/"))
        (target / "references/kapi-goal.md").write_bytes(goal_cmd_bytes)
        if out.exists():
            _atomic_swap_dirs(stage, out)
            shutil.rmtree(stage, ignore_errors=True)
        else:
            stage.rename(out)
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--force", action="store_true", help="Atomically replace an existing kapi plugin directory")
    args = parser.parse_args()
    build(args.out, force=args.force)
