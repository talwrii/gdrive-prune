import argparse
import sys
from pathlib import Path

from gdrive_prune import config, interactive, policygen
from gdrive_prune.config import ConfigError, DEFAULT_DIRECTORY
from gdrive_prune.delete import DeleteError, run_delete
from gdrive_prune.drive import Drive, DriveError
from gdrive_prune.verify import CheckError, explain_file

DESCRIPTION = "Delete Google Drive files, but only ones that have a matching copy on disk in every backup."

EPILOG = """\
How it works:
  gdrive-prune                                         # in a terminal: where things stand, then a menu
  gdrive-prune status                                  # just the summary (no network)
  gdrive-prune --add-backup local ~/drive-backup       # directories that mirror Drive's root
  gdrive-prune --add-backup gulv  ~/mnt/gulv-drive
  gdrive-prune --add-backup router ~/mnt/router-drive
  pip-vm generate-policy gdrive-prune                  # shares each one read-only; then
  pip-vm install-policy gdrive-prune                   # review the diff and install it
  gdrive-prune auth                                    # once: Google login (full Drive scope)
  gdrive-prune explain 'code/notes.txt'                # every check for one file, with the evidence
  gdrive-prune delete code/old --dry-run               # what would go from that folder: nothing is changed
  gdrive-prune delete code/old --trash --limit 5       # the first few, to the Drive trash
  gdrive-prune delete code/old --permanent             # for good: you must type a sentence

A file is only deleted if every check passes, for every backup (see gdrive_prune/checks.py): a copy exists on disk
at the same path, with the same size and MD5 as Drive. That is all the checks look at; they cannot know the backup
itself is safe. They are run when you ask, on the paths you name, with every copy read and hashed then. The backups are
mounted read-only: this tool cannot change them. Folders, Google Docs/Sheets/Slides and shortcuts are never deleted
(they have no checksum to compare); a folder path means every file under it.
"""


def at_least_one(text):
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1: a file is never deleted with no backup to compare")
    return number


def add_check_options(command):
    command.add_argument("--min-backups", type=at_least_one, default=1,
                         help="refuse unless at least this many backups are configured. Every configured backup must "
                              "have a matching copy anyway; this only guards against one having been dropped from the "
                              "config (default: %(default)s)")
    command.add_argument("--min-age", type=float, default=24.0, metavar="HOURS",
                         help="keep files modified more recently than this (default: %(default)s)")
    command.add_argument("--allow-same-device", action="store_true", help="allow two backups on one filesystem")


def build_parser():
    parser = argparse.ArgumentParser(prog="gdrive-prune", description=DESCRIPTION, epilog=EPILOG,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config-directory", type=Path, default=DEFAULT_DIRECTORY,
                        help="settings, login and journal (default: %(default)s)")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--add-backup", nargs=2, metavar=("NAME", "PATH"),
                         help="remember a backup: the directory PATH mirrors the root of My Drive")
    actions.add_argument("--remove-backup", metavar="NAME")
    actions.add_argument("--list-backups", action="store_true")
    actions.add_argument("--generate-policy", action="store_true",
                         help="print the pip-vm policy these settings need (used by `pip-vm generate-policy`)")
    sub = parser.add_subparsers(dest="command")
    login = sub.add_parser("auth", help="sign in to Google (prints a link to open)")
    login.add_argument("--credentials", type=Path, help="the Desktop app OAuth client JSON (default: "
                       "oauth-client.json in the config directory); the Drive API must be enabled in its project")
    explainer = sub.add_parser("explain", help="show every check for one Drive file, with the evidence")
    add_check_options(explainer)
    explainer.add_argument("path", help="the file's path in Drive, from the root of My Drive")
    sub.add_parser("status", help="say where things stand (login, backups, what was deleted); no network")
    sub.add_parser("interactive", help="the same summary, then a menu (this is what no command does in a terminal)")
    delete = sub.add_parser("delete", help="check the files at these paths, then delete the ones that pass")
    delete.add_argument("paths", nargs="+", metavar="PATH",
                        help="a file, or a folder (every file under it), by its path from the root of My Drive")
    mode = delete.add_mutually_exclusive_group()
    mode.add_argument("--trash", action="store_true", help="move them to the Drive trash (recoverable)")
    mode.add_argument("--permanent", action="store_true", help="delete them for good, bypassing the trash")
    delete.add_argument("--dry-run", action="store_true", help="only say which would be deleted; change nothing")
    delete.add_argument("--limit", type=int, help="only the first N files that pass")
    add_check_options(delete)
    return parser


def log(text):
    print(text, file=sys.stderr)


def explain(drive, backups, args):
    explain_file(drive, backups, args.path, min_backups=args.min_backups, min_age_hours=args.min_age,
                 allow_same_device=args.allow_same_device)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    directory = args.config_directory
    if args.command == "delete" and not (args.trash or args.permanent or args.dry_run):
        parser.error("delete needs --trash or --permanent (or --dry-run, to only look): there is no default")
    try:
        if args.generate_policy:
            sys.stdout.write(policygen.generate(directory))
            return 0
        if args.add_backup:
            path = config.add_backup(directory, *args.add_backup)
            print(f"added {args.add_backup[0]}: {path}")
            print("to share it, read-only: pip-vm generate-policy gdrive-prune && pip-vm install-policy gdrive-prune")
            return 0
        if args.remove_backup:
            config.remove_backup(directory, args.remove_backup)
            print(f"removed {args.remove_backup}")
            return 0
        if args.list_backups:
            for name, path in config.load(directory):
                print(f"{name}\t{path}")
            return 0
        if args.command == "status":
            for line in interactive.describe(interactive.gather(directory)):
                print(line)
            return 0
        if args.command is None and not sys.stdin.isatty():
            parser.print_help()
            return 2
        if args.command in (None, "interactive"):
            from gdrive_prune.auth import default_session
            return interactive.Session(directory, lambda: Drive(default_session(directory), log=log)).run()
        if args.command == "auth":
            from gdrive_prune.auth import login
            token = login(directory, args.credentials, show=log)
            log(f"saved the login in {token}")
            return 0
        from gdrive_prune.auth import default_session
        drive = Drive(default_session(directory), log=log)
        backups = config.load(directory)
        if args.command == "explain":
            explain(drive, backups, args)
            return 0
        run_delete(drive, directory, backups, args.paths, "permanent" if args.permanent else
                   "trash" if args.trash else None, min_backups=args.min_backups, min_age_hours=args.min_age,
                   allow_same_device=args.allow_same_device, limit=args.limit, dry_run=args.dry_run, log=log)
        return 0
    except (ConfigError, CheckError, DeleteError, DriveError) as error:
        print(f"gdrive-prune: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
