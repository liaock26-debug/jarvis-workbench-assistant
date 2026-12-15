"""Per-user Jarvis speech capture settings, independent of speaker ID and wake words."""
import json
import math
import os
from pathlib import Path
import tempfile

DEFAULTS = dict(pause_seconds=1.5, max_seconds=25, start_seconds=0.3, floor_dbfs=-54)
LIMITS = dict(pause_seconds=(0.4, 4, 10), max_seconds=(5, 60, 1),
              start_seconds=(0.1, 1, 10), floor_dbfs=(-75, -15, 1))


def settings_path():
    root = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
    return root / "project_a" / "voice_capture.json"


def validate(settings):
    if not isinstance(settings, dict) or settings.keys() != LIMITS.keys():
        raise ValueError("請提供完整的四項收音設定")
    for key, (low, high, scale) in LIMITS.items():
        value = settings[key]
        if (type(value) not in (int, float) or not low <= value <= high
                or not float(value * scale).is_integer()):
            raise ValueError(f"{key} 請輸入 {low} 至 {high}，間距 {1 / scale:g}")
    return dict(settings)


def load_settings():
    try:
        return validate(json.loads(settings_path().read_text(encoding="utf-8")))
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        return DEFAULTS.copy()
    settings = DEFAULTS.copy()
    try:
        if "PROJECT_A_SILENCE_FRAMES" in os.environ:
            settings["pause_seconds"] = int(os.environ["PROJECT_A_SILENCE_FRAMES"]) / 10
        if "PROJECT_A_MAX_UTTERANCE_SECONDS" in os.environ:
            settings["max_seconds"] = float(os.environ["PROJECT_A_MAX_UTTERANCE_SECONDS"])
        if "PROJECT_A_VOICE_RMS" in os.environ:
            settings["floor_dbfs"] = round(20 * math.log10(float(os.environ["PROJECT_A_VOICE_RMS"])))
        return validate(settings)
    except (ValueError, OverflowError):
        return DEFAULTS.copy()


def save_settings(settings):
    values = validate(settings)
    path = settings_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as f:
            tmp = Path(f.name)
            try:
                json.dump(values, f, indent=2)
                f.close()
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)
    except OSError as exc:
        raise RuntimeError(f"無法儲存收音設定 {exc}") from exc
    return values
