"""Small JSON settings file (theme, output folder, LAN access), stored per user."""
from __future__ import annotations

import json
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_DIR = BASE_DIR / "output"


def config_path() -> Path:
    return Path.home() / ".config" / "resonance-lab" / "settings.json"


def default_settings() -> dict:
    return {"theme": "dark", "output_dir": str(DEFAULT_OUTPUT_DIR), "remote_access": False}


def load_settings() -> dict:
    data = default_settings()
    try:
        raw = json.loads(config_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            if raw.get("theme") in ("dark", "light"):
                data["theme"] = raw["theme"]
            if isinstance(raw.get("output_dir"), str) and raw["output_dir"].strip():
                data["output_dir"] = raw["output_dir"]
            if isinstance(raw.get("remote_access"), bool):
                data["remote_access"] = raw["remote_access"]
    except (OSError, ValueError):
        pass
    return data


def save_settings(data: dict) -> None:
    path = config_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass  # read-only home: settings just won't persist
