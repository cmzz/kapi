"""Build a goal-only native Antigravity plugin from the canonical workflow."""

import argparse
import json
import shutil
import tempfile
from pathlib import Path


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
            backup = Path(tempfile.mkdtemp(prefix=f".{out.name}-bak-", dir=str(out.parent)))
            backup.rmdir()
            out.rename(backup)
            try:
                stage.rename(out)
            except Exception:
                backup.rename(out)
                raise
            shutil.rmtree(backup, ignore_errors=True)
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
