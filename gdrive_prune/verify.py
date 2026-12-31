"""Find Drive files by path, read every backup's copy of each, and run every check. Nothing is changed.

Paths are looked up one name at a time, so the rest of Drive is never read. A path that is a folder means every file
under it.
"""
import os
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from gdrive_prune import hashing
from gdrive_prune.checks import FOLDER, NATIVE_PREFIX, Context, evaluate
from gdrive_prune.drive import as_drive_file


class CheckError(Exception):
    pass


def check_backups(backups, allow_same_device):
    """Each backup root is a directory, and no two share a disk: three directories on one disk are one copy."""
    if not backups:
        raise CheckError("no backups are configured: gdrive-prune --add-backup NAME PATH")
    devices = {}
    for name, path in backups:
        try:
            status = os.stat(path)
        except OSError as error:
            raise CheckError(f"backup {name}: {path}: {error.strerror or error} (is it mounted, and shared into "
                             f"this jail? see `gdrive-prune --generate-policy`)") from None
        if not Path(path).is_dir():
            raise CheckError(f"backup {name}: {path} is not a directory")
        devices[name] = status.st_dev
    shared = {}
    for name, device in devices.items():
        shared.setdefault(device, []).append(name)
    twins = [names for names in shared.values() if len(names) > 1]
    if twins and not allow_same_device:
        raise CheckError("these backups are on the same filesystem, so one disk failure would lose them all: "
                         + "; ".join(" and ".join(names) for names in twins)
                         + " (--allow-same-device if you know better, for instance two directories on one big disk)")
    return devices


def split_path(path):
    """The names in a path from the root of My Drive, or a CheckError."""
    parts = path.strip("/").split("/")
    if not path.strip("/") or "" in parts:
        raise CheckError(f"{path!r} is not a path from the root of My Drive, such as code/notes.txt")
    return parts


def _under(drive, folder, parts, log):
    """The DriveFiles in a folder and everything below it."""
    visited, stack = {folder["id"]}, [(folder["id"], list(parts))]
    while stack:
        folder_id, base = stack.pop()
        children = list(drive.children(folder_id))
        names = Counter(child["name"] for child in children)
        for child in children:
            child_parts = base + [child["name"]]
            if child.get("mimeType") == FOLDER:
                if child["id"] not in visited:
                    visited.add(child["id"])
                    stack.append((child["id"], child_parts))
            else:
                yield as_drive_file(child, child_parts, duplicate=names[child["name"]] > 1)
        log(f"  read {'/'.join(base) or '/'}: {len(children)} items")


def find_files(drive, paths, *, expand=True, log=lambda text: None):
    """DriveFiles for these paths. A folder gives every file under it (unless expand is False, which gives the folder
    itself, for `explain`). A path with twins in Drive gives them all, marked as twins."""
    files, seen = [], set()
    for path in paths:
        parts = split_path(path)
        items = drive.find_path(parts)
        if not items:
            raise CheckError(f"nothing at {path!r} in Drive (a path from the root of My Drive, no leading /)")
        for item in items:
            found = (_under(drive, item, parts, log) if expand and item.get("mimeType") == FOLDER
                     else [as_drive_file(item, parts, duplicate=len(items) > 1)])
            for file in found:
                if file.id not in seen:
                    seen.add(file.id)
                    files.append(file)
    counts = Counter(file.parts for file in files)
    return [replace(file, duplicate=file.duplicate or counts[file.parts] > 1) for file in files]


def verify(drive, backups, paths, *, min_backups, min_age_hours, allow_same_device=False, now=None, log=print,
           inspect=hashing.inspect_copy):
    """[(Verdict, copies)] for every file at these paths: each backup's copy is read and hashed here and now, and
    every check is run."""
    check_backups(backups, allow_same_device)
    files = find_files(drive, paths, log=log)
    ctx = Context(now=now or datetime.now(timezone.utc), min_age_hours=min_age_hours, min_backups=min_backups,
                  backups=tuple(name for name, _ in backups))
    results = []
    for number, file in enumerate(files, 1):
        copies = {}
        if file.parts and not file.mime.startswith(NATIVE_PREFIX):
            copies = {name: inspect(name, root, file.parts) for name, root in backups}
        results.append((evaluate(file, copies, ctx), copies))
        if number % 500 == 0:
            log(f"checked {number}/{len(files)}")
    return results


def summarise(results, shown=10):
    """Lines for the terminal: how many pass every check, and why the others are kept."""
    deletable = [verdict for verdict, _ in results if verdict.deletable]
    lines = [f"{len(deletable)} of {len(results)} files pass every check "
             f"({sum(v.file.size or 0 for v in deletable) / 1e6:.1f} MB)."]
    kept = [verdict for verdict, _ in results if not verdict.deletable]
    if kept:
        counts = {}
        for verdict in kept:
            for result in verdict.failures:
                counts[result.check] = counts.get(result.check, 0) + 1
        lines.append(f"{len(kept)} are kept. Checks that failed (a file can fail several):")
        lines += [f"  {count:7d}  {check}" for check, count in sorted(counts.items(), key=lambda item: -item[1])[:12]]
        lines.append("the first few kept, with their first reason:")
        for verdict in kept[:shown]:
            first = verdict.failures[0]
            lines.append(f"  {verdict.file.path}: {first.check} ({first.detail[:90]})")
    return lines


def explain_file(drive, backups, path, *, min_backups, min_age_hours, allow_same_device=False, now=None, out=print):
    """Print every check for the one Drive item at `path`, with the evidence (nothing under a folder)."""
    check_backups(backups, allow_same_device)
    matches = find_files(drive, [path], expand=False)
    ctx = Context(now=now or datetime.now(timezone.utc), min_age_hours=min_age_hours, min_backups=min_backups,
                  backups=tuple(name for name, _ in backups))
    for file in matches:
        verdict = evaluate(file, {name: hashing.inspect_copy(name, root, file.parts) for name, root in backups}, ctx)
        out(f"{file.path}  (id {file.id})")
        for result in verdict.results:
            out(f"  {'pass' if result.ok else 'FAIL'}  {result.check:28s} {result.detail}")
        out("  => " + ("DELETABLE: every check passes" if verdict.deletable
                       else "KEPT: " + ", ".join(r.check for r in verdict.failures)))
