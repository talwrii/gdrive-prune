"""`gdrive-prune` with no command, in a terminal (or `status`, which only prints the first part).

It looks at everything first (login, backups, what was deleted before), says where things stand and what the sensible
next step is, and then offers a menu. Nothing here is new power: each choice runs the same code as the command of that
name, and `delete` still checks every file and asks you to type its sentence.
"""
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from gdrive_prune import config
from gdrive_prune.config import ConfigError
from gdrive_prune.delete import LOG_FILE, DeleteError, run_delete
from gdrive_prune.drive import SCOPE, DriveError
from gdrive_prune.verify import CheckError, explain_file

FIRST_RUN_LIMIT = 5


@dataclass
class BackupState:
    name: str
    path: str
    found: bool = False
    entries: int | None = None
    read_only: bool | None = None
    device: int | None = None
    problem: str = ""


@dataclass
class State:
    directory: Path
    config_error: str = ""
    signed_in: bool = False
    login_note: str = ""
    backups: list = field(default_factory=list)
    twins: list = field(default_factory=list)
    deleted: int = 0
    last_deleted: str = ""
    last_mode: str = ""


def gather(directory, now=None):
    """Everything the summary says, read without the network and without changing anything."""
    directory = Path(directory)
    state = State(directory)
    token = directory / "google-token.json"
    if not token.is_file():
        state.login_note = "not signed in"
    else:
        try:
            scopes = set(json.loads(token.read_text()).get("scopes", []))
            state.signed_in = scopes == {SCOPE}
            state.login_note = "signed in (Drive scope)" if state.signed_in else "a login with the wrong scopes"
        except (OSError, ValueError):
            state.login_note = "the login file cannot be read"
    try:
        listed = config.load(directory)
    except ConfigError as error:
        state.config_error, listed = str(error), []
    devices = {}
    for name, path in listed:
        backup = BackupState(name, path)
        try:
            status = os.stat(path)
            backup.found = Path(path).is_dir()
            backup.device = status.st_dev
            if backup.found:
                backup.entries = len(os.listdir(path))
                backup.read_only = not os.access(path, os.W_OK)
            else:
                backup.problem = "is not a directory"
        except OSError as error:
            backup.problem = error.strerror or str(error)
        if backup.device is not None and backup.found:
            devices.setdefault(backup.device, []).append(name)
        state.backups.append(backup)
    state.twins = [names for names in devices.values() if len(names) > 1]
    journal = directory / LOG_FILE
    if journal.is_file():
        try:
            lines = [json.loads(line) for line in journal.read_text().splitlines() if line.strip()]
            state.deleted = len(lines)
            if lines:
                state.last_deleted, state.last_mode = lines[-1]["time"][:16].replace("T", " "), lines[-1]["mode"]
        except (OSError, ValueError, KeyError, TypeError):
            state.deleted = -1
    return state


def describe(state):
    """The lines of the summary, then what to do next."""
    lines = ["", f"gdrive-prune: where things stand   (settings in {state.directory})", ""]
    lines.append(f"  login    {state.login_note}" + ("" if state.signed_in else "   -> auth"))
    if state.config_error:
        lines.append(f"  config   PROBLEM: {state.config_error}")
    lines.append(f"  backups  {len(state.backups)} configured (a file is only deleted if EVERY one has a matching copy)")
    for backup in state.backups:
        if backup.found:
            mode = {True: "read-only from here", False: "WRITABLE from here (share it read-only)",
                    None: "?"}[backup.read_only]
            where = f"found, {backup.entries} entries at the top, {mode}"
        else:
            where = f"NOT FOUND ({backup.problem or 'missing'}): is it mounted, and shared in the policy?"
        lines.append(f"             {backup.name:10s} {backup.path}   {where}")
    for names in state.twins:
        lines.append(f"  WARNING  {' and '.join(names)} are on the same filesystem: one disk failure loses both")
    if state.deleted > 0:
        lines.append(f"  deleted  {state.deleted} so far; the last was {state.last_deleted} ({state.last_mode})")
    elif state.deleted == 0:
        lines.append("  deleted  nothing yet")
    else:
        lines.append("  deleted  deleted.jsonl cannot be read")
    lines += ["", "  next:"] + [f"    {text}" for text in next_steps(state)] + [""]
    return lines


def next_steps(state):
    missing = [b.name for b in state.backups if not b.found]
    steps = []
    if not state.backups:
        steps.append("add a backup: the directory that mirrors Drive's root (menu b)")
    elif missing:
        steps.append(f"make {', '.join(missing)} reachable first (mounted, and listed in the policy: "
                     f"pip-vm generate-policy, then install-policy)")
    if not state.signed_in:
        steps.append("sign in (menu l)")
    if state.backups and not missing and state.signed_in:
        steps.append("look at one file with explain (menu x), then delete a folder or file (menu d): it checks "
                     "everything first and shows what would go before you confirm"
                     + (f"; {FIRST_RUN_LIMIT} files is a good first run" if not state.deleted else ""))
    return steps or ["nothing: quit (q)"]


MENU = "[d] delete   [x] explain a file   [b] backups   [l] sign in   [s] status   [q] quit"


class Session:
    def __init__(self, directory, make_drive, ask=input, say=print, now=None):
        self.directory, self.make_drive, self.ask, self.say, self._now = directory, make_drive, ask, say, now
        self._drive = None

    def drive(self):
        if self._drive is None:
            self._drive = self.make_drive()
        return self._drive

    def now(self):
        return self._now or datetime.now(timezone.utc)

    def show(self):
        for line in describe(gather(self.directory, self.now())):
            self.say(line)

    def explain(self):
        backups = config.load(self.directory)
        path = self.ask("path of the file in Drive, from the root of My Drive: ").strip()
        if path:
            explain_file(self.drive(), backups, path, min_backups=1, min_age_hours=24.0,
                         allow_same_device=True, out=self.say, now=self.now())

    def delete(self):
        backups = config.load(self.directory)
        if not backups:
            raise CheckError("no backups yet: add one first (menu b)")
        state = gather(self.directory, self.now())
        path = self.ask("path in Drive, a file or a folder (everything under it), from the root of My Drive: ").strip()
        if not path:
            return
        choice = self.ask("[t]rash (recoverable ~30 days), [p]ermanent (no way back), or [d]ry run (change nothing)? "
                          ).strip().lower()
        mode = {"t": "trash", "p": "permanent", "d": None}.get(choice[:1] if choice else "", False)
        if mode is False:
            self.say("not t, p or d: nothing done")
            return
        default = FIRST_RUN_LIMIT if not state.deleted else None
        text = self.ask(f"at most how many files [{default or 'all'}]: ").strip()
        try:
            limit = int(text) if text else default
        except ValueError:
            raise CheckError(f"{text!r} is not a number") from None
        same = False
        if state.twins:
            same = self.ask("some backups share a filesystem: go on anyway? [y/N]: ").strip().lower() == "y"
        run_delete(self.drive(), self.directory, backups, [path], mode, limit=limit,
                   allow_same_device=same, dry_run=mode is None, confirm=self.ask, now=self.now(), log=self.say)

    def backups(self):
        choice = self.ask("[a]dd or [r]emove a backup: ").strip().lower()
        if choice == "a":
            name = self.ask("a name for it (lowercase letters, digits, -): ").strip()
            path = self.ask("the directory that mirrors Drive's root: ").strip()
            added = config.add_backup(self.directory, name, path)
            self.say(f"added {name}: {added}\nnow share it read-only: pip-vm generate-policy gdrive-prune, "
                     f"then pip-vm install-policy gdrive-prune")
        elif choice == "r":
            config.remove_backup(self.directory, self.ask("which one: ").strip())
        else:
            self.say("not a or r: nothing done")

    def sign_in(self):
        from gdrive_prune.auth import login
        self.say(f"saved the login in {login(self.directory, None, show=self.say)}")

    def run(self):
        actions = {"d": self.delete, "x": self.explain, "b": self.backups, "l": self.sign_in, "s": self.show}
        self.show()
        while True:
            try:
                choice = self.ask(MENU + "\n> ").strip().lower()
            except EOFError:
                return 0
            if choice in ("q", "quit", "exit"):
                return 0
            action = actions.get(choice)
            if action is None:
                self.say(f"{choice!r} is not on the menu")
                continue
            try:
                action()
            except (ConfigError, CheckError, DeleteError, DriveError) as error:
                self.say(f"gdrive-prune: {error}")
            if choice != "s":
                self.show()
