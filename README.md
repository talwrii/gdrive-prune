# gdrive-prune
Delete Google Drive files, but only ones that have a matching copy on disk in every backup you name.
I use sshfs to backup on other machines

AI-generated and unreviewed.

You don't want to use this. If it goes wrong it will can delete your files. No warranty. 
And yet... I needed this, nothing similar exists, and I would like to save future MEs time, so I 
am sharing this. I suggest you carefully review this before use.

```
gdrive-prune delete code/old --dry-run               # what would go: nothing is changed
gdrive-prune delete code/old --trash --limit 5       # the first few, to the Drive trash
gdrive-prune delete code/old --permanent             # for good: you type a sentence first
gdrive-prune explain code/old/notes.txt              # every check for one file, with the evidence
```

There is no plan step. `delete` takes the paths you name (a file, or a folder meaning every file under it), looks them up
in Drive by name, reads and hashes every backup's copy there and then, runs every check, shows you what passes and why
the rest are kept, and asks you to type a sentence with the count. Just before each file is touched, it asks Drive about
the file again and looks at each backup's copy again, and anything that has changed since is skipped. You must choose
`--trash` (recoverable for about 30 days) or `--permanent`; there is no default. Every deletion is appended to
`deleted.jsonl` with what was seen.

A file is deleted only if **every check** in [`gdrive_prune/checks.py`](gdrive_prune/checks.py) passes for it, for
**every** configured backup. All the checks run every time, and every report names them:

| check | passes when |
|---|---|
| `under-my-drive-root` | the file sits in My Drive's folder tree, so it has a path to look for |
| `regular-file` | not a folder, shortcut or Google Doc/Sheet/Slide (those have no checksum to compare) |
| `owned-by-you` | you own it and Drive says you may delete it |
| `not-trashed` | not already in the Drive trash |
| `drive-md5-and-size` | Drive reports an MD5 and a size for it |
| `unique-path` | no other Drive item has the same path |
| `safe-path` | no empty, `.` or `..` name in the path |
| `old-enough` | not modified in the last `--min-age` hours (default 24) |
| `enough-backups` | at least `--min-backups` backups are configured (default 1: every configured backup must match anyway, so this only guards against one having been dropped from the config) |
| `copy-present:NAME` | the backup NAME has a file on disk at that path (a regular file, no symlink on the way) |
| `copy-size:NAME` | its size is Drive's size |
| `copy-md5:NAME` | the MD5 this tool computed from the copy's bytes is the MD5 Drive reports |

That is everything the checks look at. They check that a copy exists on disk and matches; they cannot tell you the
backup itself is safe, or that it will still be there tomorrow. A file that fails a check is never deleted, whatever
else you ask. Folders, Google-native files and shortcuts are never deleted.

At least one backup must exist at every step: `delete` and `explain` refuse with none configured or reachable, and a
file is kept unless every configured backup has it.

## Interactive mode

`gdrive-prune` with no command, in a terminal, first says where things stand, without the network: whether you are signed
in, each backup (found or not, read-only from here or writable, and any two on one filesystem), and what has been
deleted so far. It ends with what to do next, then offers a menu: delete, explain a file, backups, sign in. The summary
shows again after every action. `gdrive-prune status` prints just the summary. A first delete suggests a small batch (5
files), and offers a dry run; `--trash` and `--permanent` both still ask you to type their sentence.

## Setup (pip-vm, podman)

The project ships no policy. It writes its own from its settings, so there is nothing to keep in step.

```
pip-vm install --podman ~/mine/gdrive-prune          # no policy yet: no network, only its own config directory

pip-vm run gdrive-prune -- --add-backup local  /home/me/drive-backup      # directories that mirror Drive's root
pip-vm run gdrive-prune -- --add-backup gulv   /home/me/mnt/gulv-drive    # e.g. sshfs -o ro,allow_other mounts
pip-vm run gdrive-prune -- --add-backup router /home/me/mnt/router-drive
pip-vm generate-policy gdrive-prune                  # the tool proposes: Google's hosts, the login callback, and
pip-vm install-policy --show gdrive-prune            # each backup as a read-only share. Read the diff,
pip-vm install-policy gdrive-prune                   # then install it
pip-vm set gdrive-prune net policy

cp client.json ~/.config/gdrive-prune/oauth-client.json   # a Desktop OAuth client, Drive API enabled (crete in gcloud)
pip-vm run gdrive-prune -- auth

pip-vm run gdrive-prune -- delete code/old --dry-run
```

Use absolute paths for the backups: they are host paths, and `~` would expand inside the container to a different home.
Add or remove a backup later the same way, then `pip-vm generate-policy` and `install-policy` again: the new share only
takes effect when you have read the diff.

The backups are mounted read-only into the jail, so the tool cannot change them. A FUSE mount (sshfs) needs
`allow_other` for a container to read it, which needs `user_allow_other` in `/etc/fuse.conf`. Two backups on one
filesystem are refused (three directories on one disk are one copy), unless you pass `--allow-same-device`.

A copy is looked for at the file's Drive path under each backup's root. A `/` inside a Drive name is looked for as `／`
(U+FF0F), which is how rclone writes it. A name written any other way is not found, and the file is then kept.

## Tests

`python -m pytest`. `tests/test_checks.py` starts from a file that passes everything and breaks one thing at a time,
checking that exactly the right checks fail. `tests/test_verify_and_delete.py` checks that a file that fails any check is
never touched, whatever is named, and that a change between the checks and the delete stops that file.
