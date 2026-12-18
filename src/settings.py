"""Where NovaStream keeps its files, and the user's saved GUI settings."""

import json
import logging
import os
import re

logger = logging.getLogger(__name__)

THEME_MODES = ("system", "light", "dark")
GEOMETRY_PATTERN = re.compile(r"^\d{2,5}x\d{2,5}([+-]-?\d{1,5}[+-]-?\d{1,5})?$")

DEFAULT_SETTINGS = {
    "theme": "system",
    "output": "downloads",
    "workers": 4,
    "retries": 3,
    "geometry": "",
}


def app_data_dir():
    """Folder for NovaStream's own files (queue, settings)."""
    if os.name == "nt":
        base = os.environ.get("APPDATA", os.path.expanduser("~"))
        return os.path.join(base, "NovaStream")
    return os.path.join(os.path.expanduser("~"), ".novastream")


def settings_file_path():
    return os.path.join(app_data_dir(), "settings.json")


def _int_between(value, low, high, default):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def normalize_settings(raw, max_workers=16):
    """Return a complete, safe settings dict from whatever was saved."""
    raw = raw if isinstance(raw, dict) else {}
    settings = dict(DEFAULT_SETTINGS)

    theme = str(raw.get("theme", "")).lower()
    if theme in THEME_MODES:
        settings["theme"] = theme

    output = raw.get("output")
    if isinstance(output, str) and output.strip():
        settings["output"] = output.strip()

    settings["workers"] = _int_between(
        raw.get("workers"), 1, max_workers, min(DEFAULT_SETTINGS["workers"], max_workers)
    )
    settings["retries"] = _int_between(raw.get("retries"), 0, 10, DEFAULT_SETTINGS["retries"])

    geometry = raw.get("geometry")
    if isinstance(geometry, str) and GEOMETRY_PATTERN.match(geometry):
        settings["geometry"] = geometry
    return settings


def load_settings(path, max_workers=16):
    """Read saved settings; missing or broken files give the defaults."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError, TypeError) as e:
        logger.warning("Failed to load settings: %s", e)
        raw = {}
    return normalize_settings(raw, max_workers)


def save_settings(path, settings):
    """Write settings as JSON. Returns False (and logs) when it can't."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(settings, handle, indent=2)
    except OSError as e:
        logger.warning("Failed to save settings: %s", e)
        return False
    return True
