"""The tool's own settings: the backup copies it checks against. Plain JSON in ~/.config/gdrive-prune/.

A backup is a name and the directory that mirrors the root of My Drive (what `rclone copy gdrive: DIR` makes).
The paths are host paths: pip-vm shares each one into the jail read-only, at the same path, once you have
installed the policy that `gdrive-prune --generate-policy` prints.
"""
import json
import os
import re
import tempfile
from pathlib import Path

DEFAULT_DIRECTORY = Path.home() / ".config" / "gdrive-prune"
CONFIG_FILE = "config.json"
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")


class ConfigError(Exception):
    pass


def write_private(path, text):
    """Replace a file atomically, mode 600."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(handle, "w") as out:
            out.write(text)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load(directory):
    """[(name, path string)] in the order they were added."""
    file = Path(directory) / CONFIG_FILE
    if not file.exists():
        return []
    try:
        data = json.loads(file.read_text())
        return [(item["name"], item["path"]) for item in data["backups"]]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ConfigError(f"cannot read {file}: {error}") from None


def save(directory, backups):
    text = json.dumps({"backups": [{"name": n, "path": p} for n, p in backups]}, indent=2) + "\n"
    write_private(Path(directory) / CONFIG_FILE, text)


def check_path(text):
    """The path as it will be written in the policy: absolute, no .. parts, not your home directory or above."""
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise ConfigError(f"{text}: the path must be absolute (or start with ~/)")
    if ".." in path.parts or "\0" in text or "\n" in text:
        raise ConfigError(f"{text}: not a plain path")
    home = Path.home()
    if path == home or path in home.parents:
        raise ConfigError(f"{text}: that is your home directory or above it; name the directory inside it that "
                          f"holds the backup")
    return str(path)


def add_backup(directory, name, text):
    if not NAME.fullmatch(name):
        raise ConfigError(f"{name!r}: a backup's name is lowercase letters, digits and -")
    path = check_path(text)
    backups = load(directory)
    for other_name, other_path in backups:
        if other_name == name:
            raise ConfigError(f"there is already a backup called {name} ({other_path})")
        a, b = Path(path), Path(other_path)
        if a == b or a in b.parents or b in a.parents:
            raise ConfigError(f"{path} is the same as, or inside, or around {other_name} ({other_path}): two "
                              f"backups must be separate directories")
    save(directory, backups + [(name, path)])
    return path


def remove_backup(directory, name):
    backups = load(directory)
    kept = [item for item in backups if item[0] != name]
    if len(kept) == len(backups):
        raise ConfigError(f"there is no backup called {name}")
    save(directory, kept)
