"""`delete PATH...`: check the files at these paths, then delete the ones that pass, and nothing else.

Every file at the paths (a folder means everything under it) gets every check in checks.py, with a fresh read and hash
of every backup's copy, so nothing here depends on a file written earlier. What passes is listed, you type a sentence
with the count, and just before each file is touched, Drive is asked about it again and each backup's copy is looked at
again: anything that has changed since is skipped. You must choose --trash or --permanent: there is no default. A file
that fails a check is never deleted, whatever else is asked.
"""
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from gdrive_prune import hashing
from gdrive_prune.drive import DriveError
from gdrive_prune.verify import summarise, verify

LOG_FILE = "deleted.jsonl"
MAX_CONSECUTIVE_ERRORS = 5


class DeleteError(Exception):
    pass


def still_matches(file, current):
    """Why a file is no longer what was checked, or None if it is."""
    if current is None:
        return "gone from Drive"
    expected = {"md5Checksum": file.md5, "size": str(file.size), "modifiedTime": file.modified}
    for key, value in expected.items():
        if current.get(key) != value:
            return f"{key} is now {current.get(key)!r}, it was {value!r}"
    if current.get("trashed"):
        return "now in the trash"
    if not current.get("ownedByMe") or not current.get("capabilities", {}).get("canDelete"):
        return "no longer yours to delete"
    if sorted(current.get("parents", [])) != sorted(file.parents):
        return "moved to another folder"
    return None


def copies_unchanged(file, copies, backups):
    """Why a backup's copy is no longer what was checked, or None. Every configured backup must still have it."""
    if not backups:      # a loop over nothing would pass: so say no
        return "no backups are configured"
    for name, root in backups:
        copy = copies.get(name)
        if copy is None or copy.state != "ok" or copy.md5 != file.md5:
            return f"the copy in {name} is not a matching copy"
        if not hashing.unchanged(root, file.parts, {"size": copy.size, "mtime_ns": copy.mtime_ns}):
            return f"the copy in {name} is not as it was"
    return None


def sentence(mode, count):
    return f"permanently delete {count} files" if mode == "permanent" else f"trash {count} files"


def run_delete(drive, directory, backups, paths, mode, *, min_backups=1, min_age_hours=24.0, allow_same_device=False,
               limit=None, dry_run=False, confirm=input, now=None, log=print, inspect=hashing.inspect_copy):
    """Returns (done, skipped). mode is "trash" or "permanent" (None only with dry_run). `confirm` is asked for the
    typed sentence."""
    if mode not in ("trash", "permanent") and not dry_run:
        raise DeleteError("choose --trash or --permanent")
    results = verify(drive, backups, paths, min_backups=min_backups, min_age_hours=min_age_hours,
                     allow_same_device=allow_same_device, now=now, log=log, inspect=inspect)
    for line in summarise(results):
        log(line)
    chosen = [(verdict.file, copies) for verdict, copies in results if verdict.deletable]
    if limit:
        chosen = chosen[:limit]
    if not chosen:
        log("nothing passes every check: nothing was changed")
        return 0, 0
    if dry_run:
        log(f"dry run: {len(chosen)} would be {'moved to the trash' if mode == 'trash' else 'deleted'}"
            f"{'' if mode else ' (with --trash or --permanent)'}; nothing was changed")
        return 0, 0
    log(f"{len(chosen)} files, {sum(file.size for file, _ in chosen) / 1e6:.1f} MB, each with a matching copy in every "
        f"backup ({', '.join(name for name, _ in backups)}). The first few:")
    for file, _ in chosen[:10]:
        log(f"  {file.path}  md5 {file.md5}")
    log("Each is confirmed again with Drive and with every backup just before it is touched. This will "
        + ("PERMANENTLY DELETE them from Google Drive: there is no trash to go back to." if mode == "permanent"
           else "move them to the Drive trash (recoverable for about 30 days)."))
    wanted = sentence(mode, len(chosen))
    if confirm(f"Type exactly '{wanted}' to go ahead: ").strip() != wanted:
        log("not confirmed: nothing was changed")
        return 0, 0
    done = skipped = errors = 0
    journal = Path(directory) / LOG_FILE
    for file, copies in chosen:
        why = None
        try:
            why = still_matches(file, drive.get(file.id)) or copies_unchanged(file, copies, backups)
            if why is None:
                (drive.delete if mode == "permanent" else drive.trash)(file.id)
        except DriveError as error:
            errors += 1
            log(f"error on {file.path}: {error}")
            if errors >= MAX_CONSECUTIVE_ERRORS:
                raise DeleteError(f"{errors} errors in a row: stopping ({done} done, {skipped} skipped)") from None
            continue
        errors = 0
        if why:
            skipped += 1
            log(f"skipped {file.path}: {why}")
            continue
        done += 1
        record = {"time": datetime.now(timezone.utc).isoformat(), "mode": mode, "id": file.id, "path": file.path,
                  "md5": file.md5, "size": file.size,
                  "copies": {name: {"md5": c.md5, "size": c.size, "mtime_ns": c.mtime_ns}
                             for name, c in copies.items()}}
        journal.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with os.fdopen(os.open(journal, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a") as handle:
            handle.write(json.dumps(record) + "\n")
        if done % 100 == 0:
            log(f"{done} done")
    log(f"{done} {'deleted for good' if mode == 'permanent' else 'moved to the trash'}, {skipped} skipped "
        f"(each deletion is recorded in {journal})")
    return done, skipped
