"""Read named local settings without exporting secrets into child processes."""

import os
from pathlib import Path


ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


def setting(*names: str) -> str:
    """Prefer explicit process settings, including an empty override to disable a key."""
    for name in names:
        if name in os.environ:
            return os.environ[name].strip()
    return file_setting(*names)


def file_setting(*names: str) -> str:
    """From the .env file alone: a process variable neither sets nor hides the value."""
    try:
        lines = ENV_FILE.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return ""
    values = {}
    for line in lines:
        name, separator, value = line.strip().removeprefix("export ").partition("=")
        if separator and name.strip() in names:
            value = value.strip()
            if value.startswith(("'", '"')) and value[0] in value[1:]:
                value = value[1:value.index(value[0], 1)]
            else:
                value = value.partition(" #")[0].strip()
            values[name.strip()] = value
    return next((values[name] for name in names if values.get(name)), "")
