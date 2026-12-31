"""Read a backup's copy of a Drive file and hash it ourselves. Nothing here ever writes.

The copy is found at the Drive path under the backup's root, with a "/" inside a Drive name written as "／" (U+FF0F),
as rclone does. A name that is written some other way is simply not found, and the file is then not deletable.
"""
import hashlib
import os
from pathlib import Path

from gdrive_prune.checks import Copy

SLASH = "\uff0f"
CHUNK = 1 << 20


def local_parts(parts):
    return [part.replace("/", SLASH) for part in parts]


def inspect_copy(backup, root, parts):
    """The Copy for the file at `parts` under `root`: refuses a symlink anywhere on the way, and anything that
    resolves outside the root."""
    root = Path(root)
    try:
        resolved_root = root.resolve(strict=True)
    except OSError as error:
        return Copy(backup, "unreadable", detail=f"the backup directory {root}: {error.strerror or error}")
    current = root
    for part in local_parts(parts):
        current = current / part
        if current.is_symlink():
            return Copy(backup, "symlink", detail=f"{current} is a symlink")
    try:
        if not current.resolve(strict=False).is_relative_to(resolved_root):
            return Copy(backup, "outside", detail=f"{current} is outside {root}")
        if not current.exists():
            return Copy(backup, "missing", detail=f"no file at {current}")
        if not current.is_file():
            return Copy(backup, "not-a-file", detail=f"{current} is not a regular file")
        descriptor = os.open(current, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        return Copy(backup, "unreadable", detail=f"{current}: {error.strerror or error}")
    try:
        with os.fdopen(descriptor, "rb") as handle:
            before = os.fstat(handle.fileno())
            digest, total = hashlib.md5(), 0
            while chunk := handle.read(CHUNK):
                digest.update(chunk)
                total += len(chunk)
            after = os.fstat(handle.fileno())
    except OSError as error:
        return Copy(backup, "unreadable", detail=f"{current}: {error.strerror or error}")
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or total != after.st_size:
        return Copy(backup, "unreadable", detail=f"{current} changed while it was being read")
    return Copy(backup, "ok", size=total, md5=digest.hexdigest(), mtime_ns=after.st_mtime_ns)


def unchanged(root, parts, copy):
    """Cheap re-check at delete time: the copy still has the size and modification time that were hashed when it was checked."""
    try:
        status = os.stat(Path(root).joinpath(*local_parts(parts)), follow_symlinks=False)
    except OSError:
        return False
    return status.st_size == copy["size"] and status.st_mtime_ns == copy["mtime_ns"]
