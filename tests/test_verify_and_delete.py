"""find by path -> check -> delete, as one step. The properties that matter most: a file that fails any check is never
touched, whatever is named; and a change between the checks and the delete stops that file."""
import json
import os
import shutil
import unittest
from datetime import timedelta

from gdrive_prune import delete as deleting
from gdrive_prune import verify as verifying
from gdrive_prune.delete import DeleteError, run_delete
from gdrive_prune.drive import DriveError
from gdrive_prune.verify import CheckError, find_files, verify
from tests.helpers import NOW, FakeDrive, WithBackups, item


class Finding(WithBackups):
    def setUp(self):
        super().setUp()
        self.drive = FakeDrive([
            item("d", "code"), item("a", "a.txt", "d", b"aa"), item("s", "sub", "d"),
            item("c", "c.txt", "s", b"cc"), item("e", "deep", "s"), item("f", "f.txt", "e", b"ff"),
            item("t1", "twin.txt", "d", b"t1"), item("t2", "twin.txt", "d", b"t2"),
            item("top", "top.txt", "root", b"tt")])

    def paths(self, *given, **kwargs):
        return sorted(f.path for f in find_files(self.drive, list(given), **kwargs))

    def test_a_file_is_found_by_its_path(self):
        self.assertEqual(self.paths("code/a.txt"), ["code/a.txt"])
        self.assertEqual(self.paths("top.txt"), ["top.txt"])

    def test_a_folder_means_every_file_under_it_at_any_depth(self):
        self.assertEqual(self.paths("code/sub"), ["code/sub/c.txt", "code/sub/deep/f.txt"])

    def test_drive_is_never_listed_only_looked_up(self):
        self.paths("code/sub")
        self.assertEqual(getattr(self.drive, "listed", 0), 0)

    def test_naming_a_file_twice_or_inside_a_folder_you_named_gives_it_once(self):
        self.assertEqual(self.paths("code/sub/c.txt", "code/sub", "code/sub/c.txt"),
                         ["code/sub/c.txt", "code/sub/deep/f.txt"])

    def test_twins_in_drive_are_both_found_and_marked(self):
        files = find_files(self.drive, ["code/twin.txt"])
        self.assertEqual([f.duplicate for f in files], [True, True])
        folder = find_files(self.drive, ["code"])
        self.assertTrue(all(f.duplicate for f in folder if f.parts[-1] == "twin.txt"))
        self.assertFalse(any(f.duplicate for f in folder if f.parts[-1] == "a.txt"))

    def test_explain_style_lookup_gives_the_folder_itself(self):
        files = find_files(self.drive, ["code/sub"], expand=False)
        self.assertEqual([f.parts for f in files], [("code", "sub")])

    def test_a_missing_or_malformed_path_is_an_error(self):
        with self.assertRaisesRegex(CheckError, "nothing at 'code/nope'"):
            find_files(self.drive, ["code/nope"])
        for path in ("", "/", "a//b"):
            with self.subTest(path=path), self.assertRaisesRegex(CheckError, "is not a path"):
                find_files(self.drive, [path])

    def test_one_bad_path_among_good_ones_refuses_the_lot(self):
        with self.assertRaisesRegex(CheckError, "nothing at 'nope'"):
            find_files(self.drive, ["code/a.txt", "nope"])


class Verifying(WithBackups):
    def setUp(self):
        super().setUp()
        self.drive = FakeDrive([item("d", "code"), item("a", "a.txt", "d", b"aa"), item("b", "b.txt", "d", b"bb")])
        self.store("code/a.txt", b"aa")
        self.store("code/b.txt", b"bb", to=("local", "gulv"))

    def run_verify(self, paths=("code",), **options):
        options = {"min_backups": 3, "min_age_hours": 24, "allow_same_device": True, "now": NOW,
                   "log": lambda t: None, **options}
        return verify(self.drive, self.backups, list(paths), **options)

    def test_a_file_in_every_backup_passes_and_one_short_of_a_backup_is_kept(self):
        results = {v.file.path: v for v, _ in self.run_verify()}
        self.assertTrue(results["code/a.txt"].deletable)
        self.assertEqual({r.check for r in results["code/b.txt"].failures},
                         {"copy-present:router", "copy-size:router", "copy-md5:router"})

    def test_no_backups_is_refused(self):
        with self.assertRaisesRegex(CheckError, "no backups are configured"):
            verify(self.drive, [], ["code"], min_backups=3, min_age_hours=24, now=NOW)

    def test_a_missing_backup_directory_is_refused(self):
        with self.assertRaisesRegex(CheckError, "backup ghost"):
            verify(self.drive, [("ghost", str(self.directory / "ghost"))], ["code"], min_backups=1,
                   min_age_hours=24, now=NOW)

    def test_backups_on_one_filesystem_are_refused_unless_you_say_so(self):
        with self.assertRaisesRegex(CheckError, "same filesystem"):
            self.run_verify(allow_same_device=False)

    def test_fewer_backups_than_the_minimum_keeps_everything(self):
        results = verify(self.drive, self.backups[:2], ["code"], min_backups=3, min_age_hours=24,
                         allow_same_device=True, now=NOW, log=lambda t: None)
        self.assertFalse(any(v.deletable for v, _ in results))
        self.assertTrue(all("enough-backups" in {r.check for r in v.failures} for v, _ in results))

    def test_the_summary_counts_and_names_the_reasons(self):
        text = "\n".join(verifying.summarise(self.run_verify()))
        self.assertIn("1 of 2 files pass every check", text)
        self.assertIn("copy-md5:router", text)
        self.assertIn("code/b.txt", text)


class Deleting(WithBackups):
    def setUp(self):
        super().setUp()
        self.drive = FakeDrive([
            item("d", "code"), item("a", "a.txt", "d", b"aa"), item("b", "b.txt", "d", b"bb"),
            item("s", "sub", "d"), item("c", "c.txt", "s", b"cc"),
            item("x", "unbacked.txt", "d", b"xx")])        # in Drive only: it must never be touched
        for name, data in (("a.txt", b"aa"), ("b.txt", b"bb"), ("sub/c.txt", b"cc")):
            self.store(f"code/{name}", data)
        self.said = []

    def delete(self, mode="trash", paths=("code",), answer=None, expected=3, before_confirm=None, **options):
        """run_delete with a confirm that types the right sentence for `expected` files, after running
        `before_confirm` (a change made between the checks and the delete), unless `answer` is given."""
        options = {"min_backups": 3, "allow_same_device": True, "now": NOW, "log": self.said.append, **options}
        self.asked = []

        def confirm(prompt):
            self.asked.append(prompt)
            if before_confirm:
                before_confirm()
            return answer if answer is not None else deleting.sentence(mode, expected)

        return run_delete(self.drive, self.config, self.backups, list(paths), mode, confirm=confirm, **options)

    def test_trash_moves_exactly_the_files_that_passed_to_the_trash(self):
        self.assertEqual(self.delete("trash"), (3, 0))
        self.assertEqual(sorted(self.drive.calls), [("trash", "a"), ("trash", "b"), ("trash", "c")])
        self.assertFalse(self.drive.items["x"]["trashed"])

    def test_permanent_deletes_and_the_trash_is_not_used(self):
        self.assertEqual(self.delete("permanent"), (3, 0))
        self.assertEqual(sorted(self.drive.calls), [("delete", "a"), ("delete", "b"), ("delete", "c")])
        self.assertIn("x", self.drive.items)

    def test_a_file_that_fails_a_check_is_never_touched_even_if_named_directly(self):
        self.assertEqual(self.delete("permanent", paths=["code/unbacked.txt"]), (0, 0))
        self.assertEqual(self.drive.calls, [])
        self.assertEqual(self.asked, [])                       # nothing passed, so nothing was even asked
        self.assertIn("nothing passes every check", "\n".join(self.said))

    def test_a_file_missing_from_one_backup_is_kept_while_the_others_go(self):
        os.unlink(self.roots["router"] / "code" / "b.txt")
        self.assertEqual(self.delete("trash", expected=2), (2, 0))
        self.assertEqual(sorted(i for _, i in self.drive.calls), ["a", "c"])

    def test_a_wrong_sentence_changes_nothing(self):
        for answer in ("", "yes", "trash 2 files", "permanently delete 3 files", "TRASH 3 FILES"):
            with self.subTest(answer=answer):
                self.assertEqual(self.delete("trash", answer=answer), (0, 0))
        self.assertEqual(self.drive.calls, [])

    def test_the_permanent_sentence_is_a_different_sentence(self):
        self.assertEqual(self.delete("permanent", answer="trash 3 files"), (0, 0))
        self.assertEqual(self.drive.calls, [])

    def test_a_mode_must_be_chosen_unless_it_is_a_dry_run(self):
        with self.assertRaisesRegex(DeleteError, "choose --trash or --permanent"):
            self.delete(None)
        self.assertEqual(self.drive.calls, [])

    def test_a_dry_run_changes_nothing_and_asks_nothing(self):
        self.assertEqual(self.delete(None, dry_run=True), (0, 0))
        self.assertEqual(self.drive.calls, [])
        self.assertEqual(self.asked, [])
        self.assertIn("3 would be", "\n".join(self.said))

    def test_limit_takes_only_the_first_few(self):
        self.assertEqual(self.delete("trash", limit=1, expected=1), (1, 0))
        self.assertEqual(len(self.drive.calls), 1)

    def test_two_backups_are_enough_by_default_when_both_have_the_file(self):
        self.backups = self.backups[:2]
        self.assertEqual(run_delete(self.drive, self.config, self.backups, ["code"], "trash", now=NOW,
                                    allow_same_device=True, log=self.said.append,
                                    confirm=lambda p: deleting.sentence("trash", 3)), (3, 0))

    def test_fewer_backups_than_the_minimum_deletes_nothing(self):
        self.backups = self.backups[:2]
        self.assertEqual(self.delete("permanent"), (0, 0))
        self.assertEqual(self.drive.calls, [])

    def test_no_backups_at_all_is_an_error(self):
        self.backups = []
        with self.assertRaisesRegex(CheckError, "no backups are configured"):
            self.delete("permanent")
        self.assertEqual(self.drive.calls, [])

    def test_a_file_changed_in_drive_after_the_checks_is_skipped(self):
        for key, value in (("md5Checksum", "0" * 32), ("size", "99"), ("modifiedTime", "2026-12-31T11:59:00Z"),
                           ("trashed", True), ("ownedByMe", False), ("parents", ["elsewhere"])):
            with self.subTest(key=key):
                self.setUp()
                done = self.delete("trash", before_confirm=lambda: self.drive.items["a"].update({key: value}))
                self.assertEqual(done, (2, 1))
                self.assertNotIn(("trash", "a"), self.drive.calls)

    def test_a_file_that_can_no_longer_be_deleted_is_skipped(self):
        self.assertEqual(self.delete("trash", before_confirm=lambda: self.drive.items["a"].update(
            {"capabilities": {"canDelete": False}})), (2, 1))

    def test_a_file_that_vanished_from_drive_is_skipped(self):
        self.assertEqual(self.delete("trash", before_confirm=lambda: self.drive.items.pop("a")), (2, 1))

    def test_a_backup_copy_touched_after_the_checks_stops_that_file_only(self):
        path = self.roots["gulv"] / "code" / "a.txt"

        def touch():
            stat = path.stat()
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5))

        self.assertEqual(self.delete("trash", before_confirm=touch), (2, 1))
        self.assertNotIn(("trash", "a"), self.drive.calls)

    def test_a_backup_copy_deleted_after_the_checks_stops_that_file(self):
        self.assertEqual(self.delete("permanent", before_confirm=lambda: os.unlink(
            self.roots["router"] / "code" / "b.txt")), (2, 1))
        self.assertNotIn(("delete", "b"), self.drive.calls)

    def test_a_backup_directory_that_goes_away_after_the_checks_stops_every_file(self):
        self.assertEqual(self.delete("permanent", before_confirm=lambda: shutil.rmtree(self.roots["gulv"])), (0, 3))
        self.assertEqual(self.drive.calls, [])

    def test_two_errors_are_reported_and_skipped_over(self):
        self.drive.fail = {"a", "b"}
        self.assertEqual(self.delete("trash"), (1, 0))
        self.assertTrue(any(line.startswith("error on code/a.txt") for line in self.said))

    def test_five_errors_in_a_row_stop_the_run(self):
        names = [f"n{i}.txt" for i in range(8)]
        self.drive = FakeDrive([item("d", "code")] + [item(f"id{i}", n, "d", b"z") for i, n in enumerate(names)])
        for n in names:
            self.store(f"code/{n}", b"z")
        self.drive.fail = {f"id{i}" for i in range(8)}
        with self.assertRaisesRegex(DeleteError, "5 errors in a row"):
            self.delete("trash", expected=8)
        self.assertEqual(len(self.drive.calls), 5)

    def test_every_deletion_is_journalled_with_its_evidence(self):
        self.delete("permanent")
        lines = [json.loads(line) for line in (self.config / "deleted.jsonl").read_text().splitlines()]
        self.assertEqual(sorted(line["path"] for line in lines), ["code/a.txt", "code/b.txt", "code/sub/c.txt"])
        self.assertTrue(all(line["mode"] == "permanent" and set(line["copies"]) == {"local", "gulv", "router"}
                            for line in lines))

    def test_nothing_is_journalled_when_nothing_is_deleted(self):
        self.delete("permanent", answer="no")
        self.assertFalse((self.config / "deleted.jsonl").exists())

    def test_only_checked_files_are_ever_touched(self):
        self.delete("permanent", paths=["code"])
        self.assertTrue({file_id for _, file_id in self.drive.calls} <= {"a", "b", "c"})

    def test_the_old_plan_machinery_is_gone(self):
        import gdrive_prune
        from pathlib import Path
        self.assertFalse((Path(gdrive_prune.__file__).parent / "plan.py").exists())
        self.assertFalse(hasattr(deleting, "load_plan"))


class Cli(WithBackups):
    def parse(self, *words):
        import contextlib
        import io
        from gdrive_prune.cli import build_parser
        with contextlib.redirect_stderr(io.StringIO()):
            return build_parser().parse_args(list(words))

    def test_delete_takes_paths_and_a_mode(self):
        args = self.parse("delete", "code/a", "code/b", "--trash", "--limit", "5")
        self.assertEqual((args.paths, args.trash, args.permanent, args.limit), (["code/a", "code/b"], True, False, 5))

    def test_delete_needs_at_least_one_path(self):
        with self.assertRaises(SystemExit):
            self.parse("delete", "--trash")

    def test_trash_and_permanent_are_exclusive(self):
        with self.assertRaises(SystemExit):
            self.parse("delete", "x", "--trash", "--permanent")

    def test_the_default_minimum_is_one_so_two_backups_need_no_flag(self):
        for command in (("delete", "x", "--trash"), ("explain", "x")):
            self.assertEqual(self.parse(*command).min_backups, 1)

    def test_there_is_no_plan_command(self):
        with self.assertRaises(SystemExit):
            self.parse("plan")

    def test_delete_without_a_mode_is_refused_unless_it_is_a_dry_run(self):
        import contextlib
        import io
        from gdrive_prune import cli
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as err:
            cli.main(["--config-directory", str(self.config), "delete", "code"])
        self.assertIn("there is no default", err.getvalue())

    def test_min_backups_below_one_is_refused_before_anything_else(self):
        with self.assertRaises(SystemExit):
            self.parse("delete", "x", "--trash", "--min-backups", "0")


if __name__ == "__main__":
    unittest.main()
