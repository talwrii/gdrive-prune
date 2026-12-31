"""The Google Drive v3 calls this tool makes: list, get, move to trash, delete. Nothing else."""
import time

from gdrive_prune.checks import FOLDER, DriveFile

API = "https://www.googleapis.com/drive/v3/"
SCOPE = "https://www.googleapis.com/auth/drive"
RETRY_STATUS = {429, 500, 502, 503, 504}
RATE_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "sharingRateLimitExceeded"}
FIELDS = "id,name,mimeType,md5Checksum,size,modifiedTime,parents,ownedByMe,trashed,capabilities(canDelete)"
MAX_ATTEMPTS = 10
MAX_DELAY = 120


class DriveError(RuntimeError):
    pass


def _reason(response):
    try:
        error = response.json()["error"]
        reasons = ",".join(item.get("reason", "?") for item in error.get("errors", [])) or error.get("status", "")
        return f"{reasons}: {error.get('message', '')}".strip(": ")[:600]
    except (ValueError, KeyError, TypeError, AttributeError):
        return ""


def _rate_limited(response):
    try:
        return any(item.get("reason") in RATE_REASONS for item in response.json()["error"]["errors"])
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def _quote(text):
    """A string inside a Drive search query's quotes."""
    return text.replace("\\", "\\\\").replace("'", "\\'")


class Drive:
    def __init__(self, session, sleep=time.sleep, log=None):
        self.session, self.sleep = session, sleep
        self.log = log or (lambda text: None)

    def request(self, method, path, *, params=None, body=None):
        """The decoded JSON ({} for an empty success); None if Drive says 404."""
        for attempt in range(MAX_ATTEMPTS):
            response = self.session.request(method, API + path, params=params, json=body, timeout=60,
                                            allow_redirects=False)
            status = response.status_code
            if status in (200, 204):
                return response.json() if response.content else {}
            if status == 404:
                return None
            reason = _reason(response)
            what = f"HTTP {status} for {method} {path.split('?')[0]}" + (f" ({reason})" if reason else "")
            if not (status in RETRY_STATUS or (status == 403 and _rate_limited(response))):
                raise DriveError(f"Drive returned {what}")
            if attempt == MAX_ATTEMPTS - 1:
                raise DriveError(f"Drive returned {what}, after {MAX_ATTEMPTS} attempts")
            try:
                delay = float(response.headers.get("Retry-After", ""))
            except (TypeError, ValueError):
                delay = min(MAX_DELAY, 2 ** attempt)
            self.log(f"{what}; retry {attempt + 1}/{MAX_ATTEMPTS - 1} in {delay:g}s")
            self.sleep(delay)

    def root_id(self):
        return self.request("GET", "files/root", params={"fields": "id"})["id"]

    def list_items(self):
        """Every item in your My Drive and shared with you that is not in the trash, as Drive's own dicts."""
        page = None
        while True:
            params = {"q": "trashed = false", "pageSize": 1000, "fields": f"nextPageToken,files({FIELDS})",
                      "corpora": "user", "spaces": "drive"}
            if page:
                params["pageToken"] = page
            data = self.request("GET", "files", params=params) or {}
            yield from data.get("files", [])
            page = data.get("nextPageToken")
            if not page:
                return

    def children(self, folder_id):
        """Every item directly in a folder (not trashed), as Drive's own dicts."""
        page = None
        while True:
            params = {"q": f"'{_quote(folder_id)}' in parents and trashed = false", "pageSize": 1000,
                      "fields": f"nextPageToken,files({FIELDS})"}
            if page:
                params["pageToken"] = page
            data = self.request("GET", "files", params=params) or {}
            yield from data.get("files", [])
            page = data.get("nextPageToken")
            if not page:
                return

    def find_path(self, parts):
        """The items at this path from the root of My Drive, found by looking each name up in its folder in turn:
        about one request per name, not a listing of everything. Twins give more than one item; none gives []."""
        folders = [self.root_id()]
        for number, name in enumerate(parts, 1):
            last = number == len(parts)
            found = []
            for parent in folders:
                query = f"'{_quote(parent)}' in parents and name = '{_quote(name)}' and trashed = false"
                if not last:
                    query += f" and mimeType = '{FOLDER}'"
                page = None
                while True:
                    params = {"q": query, "pageSize": 100, "fields": f"nextPageToken,files({FIELDS})"}
                    if page:
                        params["pageToken"] = page
                    data = self.request("GET", "files", params=params) or {}
                    found += data.get("files", [])
                    page = data.get("nextPageToken")
                    if not page:
                        break
            if not found:
                return []
            folders = [item["id"] for item in found]
        return found

    def get(self, file_id):
        return self.request("GET", f"files/{file_id}", params={"fields": FIELDS})

    def trash(self, file_id):
        """Move to the trash (recoverable). Never touches anything but this one file's `trashed` flag."""
        return self.request("PATCH", f"files/{file_id}", params={"fields": "id,trashed"}, body={"trashed": True})

    def delete(self, file_id):
        """Delete for good, bypassing the trash."""
        return self.request("DELETE", f"files/{file_id}")


def as_drive_file(item, parts, duplicate=False):
    size = item.get("size")
    return DriveFile(
        id=item["id"], parts=tuple(parts) if parts else (), mime=item.get("mimeType", ""),
        size=int(size) if isinstance(size, str) and size.isdigit() else None, md5=item.get("md5Checksum"),
        modified=item.get("modifiedTime", ""), owned=bool(item.get("ownedByMe")),
        can_delete=bool(item.get("capabilities", {}).get("canDelete")), trashed=bool(item.get("trashed")),
        parents=tuple(item.get("parents", [])), duplicate=duplicate)


def build_files(items, root_id):
    """(files, folder count): a DriveFile for every item that is not a folder, with its path from My Drive's root
    (empty if the parent chain never reaches it) and whether another item shares that path."""
    by_id = {item["id"]: item for item in items}

    def parts_of(item):
        names, seen, current = [item["name"]], {item["id"]}, item
        while True:
            parents = current.get("parents") or []
            if len(parents) != 1:
                return None
            parent = parents[0]
            if parent == root_id:
                return list(reversed(names))
            if parent in seen or parent not in by_id or len(names) > 200:
                return None
            seen.add(parent)
            current = by_id[parent]
            names.append(current["name"])

    paths = {item["id"]: parts_of(item) for item in items}
    counts = {}
    for parts in paths.values():
        if parts:
            counts[tuple(parts)] = counts.get(tuple(parts), 0) + 1
    files, folders = [], 0
    for item in items:
        if item.get("mimeType") == FOLDER:
            folders += 1
            continue
        parts = paths[item["id"]]
        files.append(as_drive_file(item, parts, duplicate=bool(parts) and counts[tuple(parts)] > 1))
    return files, folders
