"""Build a goal-only native Antigravity plugin from the canonical workflow."""

import argparse
import json
from pathlib import Path


def build(out: Path) -> None:
    root = Path(__file__).resolve().parents[1] / "plugins" / "kapi"
    manifest = json.loads((root / ".claude-plugin/plugin.json").read_text())
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError("Use a new or empty output directory")
    out.mkdir(parents=True, exist_ok=True)
    (out / ".antigravity-plugin").mkdir()
    (out / "assets").mkdir()
    logo = Path(__file__).resolve().parents[1] / "docs" / "assets" / "kapi-logo.png"
    (out / "assets/logo.png").write_bytes(logo.read_bytes())
    (out / ".antigravity-plugin/plugin.json").write_text(json.dumps({
        "name": manifest["name"], "version": manifest["version"],
        "description": "OpenSpec goals with independent verification.",
        "logo": "./assets/logo.png",
        "skills": ["./skills/kapi-goal"],
    }, indent=2) + "\n")
    target = out / "skills/kapi-goal"
    (target / "references").mkdir(parents=True)
    source = (root / "skills/kapi-goal/SKILL.md").read_text()
    (target / "SKILL.md").write_text(source.replace("../../commands/", "references/"))
    (target / "references/kapi-goal.md").write_bytes((root / "commands/kapi-goal.md").read_bytes())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    build(parser.parse_args().out)
