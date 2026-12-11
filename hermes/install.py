"""Install the Northstar desk into a Hermes home folder.

    python hermes/install.py                 # uses HERMES_HOME, else ~/.hermes (Windows: %LOCALAPPDATA%/hermes)
    python hermes/install.py --home /path    # somewhere else (a container image, a test folder)

What it does, and nothing more:
  1. copies hermes/plugins/northstar-desk into <home>/plugins/northstar-desk
     (Hermes's gateway only loads plugins from there, not from a project folder);
  2. writes the repo path next to it (repo_path.txt), so the plugin can find the pilot;
  3. merges hermes/config.template.yaml into <home>/config.yaml: lists are joined, other keys
     are set. Your other settings are kept, and the old file is saved as config.yaml.bak.
It never writes keys. Put ANTHROPIC_API_KEY in <home>/.env and the pilot's keys in the repo's .env.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
PLUGIN_SRC = HERE / "plugins" / "northstar-desk"


def default_home() -> Path:
    if os.environ.get("HERMES_HOME"):
        return Path(os.environ["HERMES_HOME"])
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "hermes"
    return Path.home() / ".hermes"


def merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        elif isinstance(value, list) and isinstance(out.get(key), list):
            out[key] = out[key] + [v for v in value if v not in out[key]]
        else:
            out[key] = value
    return out


def install(home: Path, repo: Path = REPO, *, copy_plugin: bool = True, keep_model: bool = False) -> Path:
    """copy_plugin=False when the plugin is already installed as a package (the Agent37 image);
    keep_model=True to leave the model block alone (Agent37 wires its managed model at boot)."""
    target = home / "plugins" / "northstar-desk"
    if copy_plugin:
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(PLUGIN_SRC, target, ignore=shutil.ignore_patterns("__pycache__", "repo_path.txt"))
        (target / "repo_path.txt").write_text(str(repo.resolve()), encoding="utf-8")

    config_path = home / "config.yaml"
    current = {}
    if config_path.exists():
        current = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        shutil.copy2(config_path, config_path.with_suffix(".yaml.bak"))
    template = yaml.safe_load((HERE / "config.template.yaml").read_text(encoding="utf-8"))
    if keep_model:
        template.pop("model", None)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.safe_dump(merge(current, template), sort_keys=False), encoding="utf-8")
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--home", type=Path, default=None)
    parser.add_argument("--config-only", action="store_true", help="merge settings only; the plugin is a package")
    parser.add_argument("--keep-model", action="store_true", help="leave the model block as it is")
    args = parser.parse_args()
    home = args.home or default_home()
    where = install(home, copy_plugin=not args.config_only, keep_model=args.keep_model)
    if not args.config_only:
        print(f"Installed the plugin at {where}")
    print(f"Merged settings into {home / 'config.yaml'}")
    if not args.config_only:
        print("Next: hermes plugins validate " + str(where) + "   then   hermes chat")
