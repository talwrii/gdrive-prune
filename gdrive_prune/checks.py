"""Every check a Drive file must pass before it may be deleted, written out one by one.

A file is deletable only if EVERY check passes. All of them always run, so a report can show each one with the
evidence it looked at, and a file that fails three checks says so, not just the first. The names below are what
reports, `explain` and `delete` print, so a failure always says which check, and what it saw.

    under-my-drive-root   the file sits in My Drive's folder tree, so it has a path to look for in the backups
    regular-file          not a folder, shortcut or Google Doc/Sheet/Slide (those have no checksum to compare)
    owned-by-you          you own it, and Drive says you may delete it
    not-trashed           it is not in the Drive trash already
    drive-md5-and-size    Drive gives it a checksum and a size
    unique-path           no other item in Drive has the same path (Drive allows twins; a copy cannot tell them apart)
    safe-path             no empty, "." or ".." name in the path
    old-enough            not modified in the last --min-age hours (it may still be changing, or still be copied)
    enough-backups        at least --min-backups backups are configured
    copy-present:NAME     the backup NAME has a file on disk at the same path (a regular file, reached without a symlink)
    copy-size:NAME        and its size is Drive's size
    copy-md5:NAME         and the MD5 this tool computed from the copy's bytes is the MD5 Drive reports

The per-backup checks run for every configured backup, so ALL of them must hold, not just some.
"""
import re
from dataclasses import dataclass
from datetime import datetime, timezone

FOLDER = "application/vnd.google-apps.folder"
NATIVE_PREFIX = "application/vnd.google-apps."
MD5 = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class DriveFile:
    id: str
    parts: tuple             # names from the root of My Drive down to this item; () if it is not under that root
    mime: str
    size: int | None
    md5: str | None
    modified: str            # RFC 3339, as Drive gives it
    owned: bool
    can_delete: bool
    trashed: bool
    parents: tuple = ()
    duplicate: bool = False  # another item has the same path

    @property
    def path(self):
        return "/".join(self.parts)


@dataclass(frozen=True)
class Copy:
    """What reading one backup's copy of a file showed. state is ok, missing, symlink, outside, not-a-file or
    unreadable; size and md5 are only set for ok."""
    backup: str
    state: str
    size: int | None = None
    md5: str | None = None
    mtime_ns: int | None = None
    detail: str = ""


@dataclass(frozen=True)
class Context:
    now: datetime
    min_age_hours: float
    min_backups: int
    backups: tuple           # the names of the configured backups


@dataclass(frozen=True)
class Result:
    check: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class Verdict:
    file: DriveFile
    results: tuple

    @property
    def deletable(self):
        return bool(self.results) and all(result.ok for result in self.results)

    @property
    def failures(self):
        return [result for result in self.results if not result.ok]


def under_my_drive_root(file, ctx):
    return bool(file.parts), "in My Drive's folder tree" if file.parts else "not under My Drive's root (shared with you, or an orphan)"


def regular_file(file, ctx):
    if file.mime == FOLDER:
        return False, "a folder"
    if file.mime.startswith(NATIVE_PREFIX):
        return False, f"a Google-native item ({file.mime}): no checksum, and a copy is only an export"
    return True, file.mime


def owned_by_you(file, ctx):
    ok = file.owned and file.can_delete
    return ok, f"owned={file.owned} can_delete={file.can_delete}"


def not_trashed(file, ctx):
    return not file.trashed, f"trashed={file.trashed}"


def drive_md5_and_size(file, ctx):
    ok = bool(file.md5 and MD5.fullmatch(file.md5)) and isinstance(file.size, int) and file.size >= 0
    return ok, f"md5={file.md5} size={file.size}"


def unique_path(file, ctx):
    return not file.duplicate, "no other item has this path" if not file.duplicate else "another item in Drive has this exact path"


def safe_path(file, ctx):
    bad = [part for part in file.parts if part in ("", ".", "..") or "\0" in part]
    return bool(file.parts) and not bad, "plain names all the way down" if not bad and file.parts else f"unsafe name(s): {bad!r}"


def old_enough(file, ctx):
    try:
        modified = datetime.fromisoformat(file.modified)
    except (TypeError, ValueError):
        return False, f"modified time {file.modified!r} is not a date"
    if modified.tzinfo is None:
        modified = modified.replace(tzinfo=timezone.utc)
    hours = (ctx.now - modified).total_seconds() / 3600
    return hours >= ctx.min_age_hours, f"modified {hours:.1f} h ago, the minimum is {ctx.min_age_hours:g} h"


def enough_backups(file, ctx):
    needed = max(1, ctx.min_backups)      # never zero: a file with no backup read must never pass
    return len(ctx.backups) >= needed, f"{len(ctx.backups)} configured, at least {needed} needed"


def copy_present(file, copy):
    if copy is None:
        return False, "this backup was not read"
    return copy.state == "ok", copy.state + (f": {copy.detail}" if copy.detail else "")


def copy_size(file, copy):
    if copy is None or copy.state != "ok":
        return False, "no readable copy"
    return copy.size == file.size, f"backup {copy.size}, Drive {file.size}"


def copy_md5(file, copy):
    if copy is None or copy.state != "ok" or not copy.md5:
        return False, "no readable copy"
    return bool(file.md5) and copy.md5 == file.md5, f"backup {copy.md5}, Drive {file.md5}"


GENERAL = (("under-my-drive-root", under_my_drive_root), ("regular-file", regular_file),
           ("owned-by-you", owned_by_you), ("not-trashed", not_trashed),
           ("drive-md5-and-size", drive_md5_and_size), ("unique-path", unique_path), ("safe-path", safe_path),
           ("old-enough", old_enough), ("enough-backups", enough_backups))
PER_BACKUP = (("copy-present", copy_present), ("copy-size", copy_size), ("copy-md5", copy_md5))


def evaluate(file, copies, ctx):
    """The Verdict for one file: every check, in order, none skipped. copies maps a backup's name to its Copy."""
    results = [Result(name, *check(file, ctx)) for name, check in GENERAL]
    for backup in ctx.backups:
        for name, check in PER_BACKUP:
            results.append(Result(f"{name}:{backup}", *check(file, copies.get(backup))))
    return Verdict(file, tuple(results))
