"""The checks, one case each. The mutation test is the point: start from a file that passes everything, break one
thing at a time, and the verdict must flip to "keep" with exactly the right check named."""
import unittest
from dataclasses import replace
from datetime import datetime, timezone

from gdrive_prune.checks import Context, Copy, DriveFile, evaluate

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
MD5 = "d41d8cd98f00b204e9800998ecf8427e"
OTHER = "0" * 32
BACKUPS = ("local", "gulv", "router")


def good_file(**changes):
    return replace(DriveFile(id="f1", parts=("code", "notes.txt"), mime="text/plain", size=10, md5=MD5,
                             modified="2026-01-01T00:00:00.000Z", owned=True, can_delete=True, trashed=False,
                             parents=("p",), duplicate=False), **changes)


def good_copies(**changes):
    copies = {name: Copy(name, "ok", size=10, md5=MD5, mtime_ns=1) for name in BACKUPS}
    copies.update(changes)
    return copies


def context(**changes):
    return replace(Context(now=NOW, min_age_hours=24, min_backups=3, backups=BACKUPS), **changes)


def failed(file=None, copies=None, ctx=None):
    verdict = evaluate(file or good_file(), copies if copies is not None else good_copies(), ctx or context())
    return {result.check for result in verdict.failures}


class Baseline(unittest.TestCase):
    def test_a_file_that_meets_everything_is_deletable(self):
        verdict = evaluate(good_file(), good_copies(), context())
        self.assertTrue(verdict.deletable, verdict.failures)

    def test_every_check_is_listed_and_named(self):
        names = [result.check for result in evaluate(good_file(), good_copies(), context()).results]
        self.assertEqual(names[:9], ["under-my-drive-root", "regular-file", "owned-by-you", "not-trashed",
                                     "drive-md5-and-size", "unique-path", "safe-path", "old-enough",
                                     "enough-backups"])
        self.assertEqual(names[9:], [f"{check}:{backup}" for backup in BACKUPS
                                     for check in ("copy-present", "copy-size", "copy-md5")])

    def test_every_check_shows_its_evidence(self):
        for result in evaluate(good_file(), good_copies(), context()).results:
            self.assertTrue(result.detail, result.check)

    def test_all_checks_run_even_when_the_first_fails(self):
        everything = len(evaluate(good_file(), good_copies(), context()).results)
        verdict = evaluate(good_file(trashed=True, owned=False), good_copies(), context())
        self.assertEqual(len(verdict.results), everything)
        self.assertEqual({r.check for r in verdict.failures}, {"owned-by-you", "not-trashed"})


class BreakingOneThing(unittest.TestCase):
    """(what changed, the checks that must then fail, and no others)"""

    def test_each_single_fault_is_caught_by_exactly_its_check(self):
        for label, kwargs, expected in (
            ("not under the root", {"file": good_file(parts=())}, {"under-my-drive-root", "safe-path"}),
            ("a folder", {"file": good_file(mime="application/vnd.google-apps.folder")}, {"regular-file"}),
            ("a Google Doc", {"file": good_file(mime="application/vnd.google-apps.document")}, {"regular-file"}),
            ("a shortcut", {"file": good_file(mime="application/vnd.google-apps.shortcut")}, {"regular-file"}),
            ("shared with you", {"file": good_file(owned=False)}, {"owned-by-you"}),
            ("you may not delete it", {"file": good_file(can_delete=False)}, {"owned-by-you"}),
            ("already in the trash", {"file": good_file(trashed=True)}, {"not-trashed"}),
            ("no md5 in Drive", {"file": good_file(md5=None)},
             {"drive-md5-and-size", "copy-md5:local", "copy-md5:gulv", "copy-md5:router"}),
            ("a malformed md5", {"file": good_file(md5="XYZ")},
             {"drive-md5-and-size", "copy-md5:local", "copy-md5:gulv", "copy-md5:router"}),
            ("no size in Drive", {"file": good_file(size=None)},
             {"drive-md5-and-size", "copy-size:local", "copy-size:gulv", "copy-size:router"}),
            ("twin path in Drive", {"file": good_file(duplicate=True)}, {"unique-path"}),
            ("a .. in the path", {"file": good_file(parts=("code", "..", "notes.txt"))}, {"safe-path"}),
            ("an empty name", {"file": good_file(parts=("code", "", "notes.txt"))}, {"safe-path"}),
            ("modified an hour ago", {"file": good_file(modified="2026-12-31T11:00:00Z")}, {"old-enough"}),
            ("modified time is junk", {"file": good_file(modified="yesterday")}, {"old-enough"}),
            ("only two backups configured", {"ctx": context(backups=BACKUPS[:2])}, {"enough-backups"}),
            ("missing from gulv", {"copies": good_copies(gulv=Copy("gulv", "missing"))},
             {"copy-present:gulv", "copy-size:gulv", "copy-md5:gulv"}),
            ("a symlink in router", {"copies": good_copies(router=Copy("router", "symlink"))},
             {"copy-present:router", "copy-size:router", "copy-md5:router"}),
            ("outside the root", {"copies": good_copies(local=Copy("local", "outside"))},
             {"copy-present:local", "copy-size:local", "copy-md5:local"}),
            ("a directory in the copy", {"copies": good_copies(local=Copy("local", "not-a-file"))},
             {"copy-present:local", "copy-size:local", "copy-md5:local"}),
            ("unreadable copy", {"copies": good_copies(gulv=Copy("gulv", "unreadable"))},
             {"copy-present:gulv", "copy-size:gulv", "copy-md5:gulv"}),
            ("one backup was never read", {"copies": {k: v for k, v in good_copies().items() if k != "router"}},
             {"copy-present:router", "copy-size:router", "copy-md5:router"}),
            ("wrong size in one copy", {"copies": good_copies(gulv=Copy("gulv", "ok", size=11, md5=MD5))},
             {"copy-size:gulv"}),
            ("wrong content, same size", {"copies": good_copies(router=Copy("router", "ok", size=10, md5=OTHER))},
             {"copy-md5:router"}),
            ("an ok copy with no md5", {"copies": good_copies(local=Copy("local", "ok", size=10, md5=None))},
             {"copy-md5:local"}),
        ):
            with self.subTest(label):
                self.assertEqual(failed(**kwargs), expected)

    def test_any_one_bad_backup_out_of_three_is_enough_to_keep_the_file(self):
        for bad in BACKUPS:
            with self.subTest(bad=bad):
                copies = good_copies(**{bad: Copy(bad, "ok", size=10, md5=OTHER)})
                self.assertFalse(evaluate(good_file(), copies, context()).deletable)

    def test_the_boundary_of_old_enough(self):
        self.assertEqual(failed(good_file(modified="2026-12-30T12:00:00Z")), set())      # exactly 24 h
        self.assertEqual(failed(good_file(modified="2026-12-30T12:00:01Z")), {"old-enough"})

    def test_no_backups_at_all_is_never_deletable_even_if_zero_are_required(self):
        verdict = evaluate(good_file(), {}, context(backups=(), min_backups=0))
        self.assertFalse(verdict.deletable)
        self.assertIn("enough-backups", {r.check for r in verdict.failures})

    def test_an_empty_verdict_is_not_deletable(self):
        from gdrive_prune.checks import Verdict
        self.assertFalse(Verdict(good_file(), ()).deletable)

    def test_matching_content_is_decided_by_md5_alone_not_by_the_copys_own_claims(self):
        copies = good_copies(local=Copy("local", "ok", size=10, md5=OTHER, detail="matches Drive, trust me"))
        self.assertEqual(failed(copies=copies), {"copy-md5:local"})


if __name__ == "__main__":
    unittest.main()
