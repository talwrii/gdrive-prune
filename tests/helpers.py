import hashlib
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
ROOT = "root"


def md5(data):
    return hashlib.md5(data).hexdigest()


def item(id, name, parent=ROOT, data=None, mime=None, owned=True, can_delete=True,
         modified="2026-01-01T00:00:00.000Z", **extra):
    """A Drive API file resource. data=None is a folder."""
    result = {"id": id, "name": name, "parents": [parent] if parent else [], "ownedByMe": owned,
              "trashed": False, "modifiedTime": modified, "capabilities": {"canDelete": can_delete},
              "mimeType": mime or ("application/vnd.google-apps.folder" if data is None else "text/plain")}
    if data is not None and not result["mimeType"].startswith("application/vnd.google-apps."):
        result.update(md5Checksum=md5(data), size=str(len(data)))
    result.update(extra)
    return result


class FakeDrive:
    """Stands in for gdrive_prune.drive.Drive, and records every call that changes anything."""

    def __init__(self, items):
        self.items = {i["id"]: dict(i) for i in items}
        self.calls = []
        self.fail = set()

    def root_id(self):
        return ROOT

    def list_items(self):
        self.listed = getattr(self, "listed", 0) + 1
        return iter([dict(i) for i in self.items.values() if not i.get("trashed")])

    def children(self, folder_id):
        self.child_listings = getattr(self, "child_listings", 0) + 1
        return iter([dict(i) for i in self.items.values() if folder_id in i.get("parents", [])
                     and not i.get("trashed")])

    def find_path(self, parts):
        self.lookups = getattr(self, "lookups", 0) + 1
        level = [ROOT]
        for number, name in enumerate(parts, 1):
            last = number == len(parts)
            found = [i for i in self.items.values() if i["parents"] and i["parents"][0] in level
                     and i["name"] == name and not i.get("trashed")
                     and (last or i["mimeType"] == "application/vnd.google-apps.folder")]
            if not found:
                return []
            level = [i["id"] for i in found]
        return [dict(i) for i in found]

    def get(self, file_id):
        found = self.items.get(file_id)
        return dict(found) if found else None

    def _act(self, what, file_id):
        from gdrive_prune.drive import DriveError
        self.calls.append((what, file_id))
        if file_id in self.fail:
            raise DriveError("boom")
        return {}

    def trash(self, file_id):
        self._act("trash", file_id)
        self.items[file_id]["trashed"] = True

    def delete(self, file_id):
        self._act("delete", file_id)
        del self.items[file_id]


class WithBackups(unittest.TestCase):
    """Three backup directories and a config directory in a temp dir."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.config = self.directory / "config"
        self.roots = {name: self.directory / name for name in ("local", "gulv", "router")}
        for root in self.roots.values():
            root.mkdir()
        self.backups = [(name, str(root)) for name, root in self.roots.items()]

    def store(self, relative, data, to=("local", "gulv", "router")):
        for name in to:
            path = self.roots[name] / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
