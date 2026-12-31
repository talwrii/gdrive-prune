import contextlib
import io
import json
import os
import unittest
from datetime import timedelta
from pathlib import Path

from gdrive_prune import cli, config, interactive
from gdrive_prune.drive import SCOPE
from tests.helpers import NOW, FakeDrive, WithBackups, item


def text(state, now=NOW):
    return "\n".join(interactive.describe(state))


class Summary(WithBackups):
    def state(self, **kwargs):
        return interactive.gather(self.config, NOW + timedelta(hours=kwargs.pop("hours", 1)))

    def test_a_fresh_start_says_what_to_do_first(self):
        said = text(self.state())
        self.assertIn("not signed in", said)
        self.assertIn("0 configured", said)
        self.assertIn("add a backup", said)
        self.assertIn("deleted  nothing yet", said)

    def test_login_is_recognised_by_its_scope_alone(self):
        self.config.mkdir()
        (self.config / "google-token.json").write_text(json.dumps({"scopes": [SCOPE]}))
        self.assertTrue(self.state().signed_in)
        (self.config / "google-token.json").write_text(json.dumps({"scopes": [SCOPE, "other"]}))
        self.assertFalse(self.state().signed_in)
        self.assertIn("wrong scopes", text(self.state()))

    def test_each_backup_is_shown_found_or_not(self):
        self.store("a", b"1")
        config.add_backup(self.config, "local", str(self.roots["local"]))
        config.add_backup(self.config, "ghost", str(self.directory / "ghost"))
        said = text(self.state())
        self.assertIn("local", said)
        self.assertRegex(said, r"found, 1 entries at the top")
        self.assertRegex(said, r"ghost\s+.*NOT FOUND")
        self.assertIn("make ghost reachable first", said)

    def test_a_writable_backup_is_called_out(self):
        config.add_backup(self.config, "local", str(self.roots["local"]))
        self.assertIn("WRITABLE from here", text(self.state()))

    def test_backups_on_one_filesystem_are_a_warning(self):
        for name, root in self.roots.items():
            config.add_backup(self.config, name, str(root))
        self.assertIn("WARNING  local and gulv and router are on the same filesystem", text(self.state()))

    def test_the_journal_is_counted(self):
        self.config.mkdir()
        (self.config / "deleted.jsonl").write_text(
            json.dumps({"time": "2026-12-31T10:00:00+00:00", "mode": "trash"}) + "\n"
            + json.dumps({"time": "2026-12-31T11:30:00+00:00", "mode": "permanent"}) + "\n")
        self.assertIn("2 so far; the last was 2026-12-31 11:30 (permanent)", text(self.state()))

    def test_a_broken_config_is_reported_not_raised(self):
        self.config.mkdir()
        (self.config / "config.json").write_text("{nope")
        self.assertIn("PROBLEM", text(self.state()))

    def test_gathering_changes_nothing(self):
        config.add_backup(self.config, "local", str(self.roots["local"]))
        before = sorted(p.name for p in self.config.iterdir())
        self.state()
        self.assertEqual(sorted(p.name for p in self.config.iterdir()), before)


class Menu(WithBackups):
    def setUp(self):
        super().setUp()
        self.drive = FakeDrive([item("d", "code"), item("a", "a.txt", "d", b"aa"), item("b", "b.txt", "d", b"bb")])
        for name, data in (("a.txt", b"aa"), ("b.txt", b"bb")):
            self.store(f"code/{name}", data)
        for name, path in self.backups:
            config.add_backup(self.config, name, path)
        self.said, self.made = [], []

    def session(self, *answers):
        answers = list(answers)
        asked = []

        def ask(prompt):
            asked.append(prompt)
            if not answers:
                raise EOFError
            return answers.pop(0)

        def make_drive():
            self.made.append(1)
            return self.drive

        self.asked = asked
        return interactive.Session(self.config, make_drive, ask=ask, say=self.said.append, now=NOW + timedelta(hours=1))

    def output(self):
        return "\n".join(self.said)

    # answers to a delete of "code": the path, the choice, the limit, "go on anyway" (one disk)
    def delete_answers(self, choice, sentence=None, limit=""):
        return ["d", "code", choice, limit, "y"] + ([sentence] if sentence else []) + ["q"]

    def test_it_shows_the_summary_before_the_first_prompt_and_quits(self):
        self.assertEqual(self.session("q").run(), 0)
        self.assertIn("where things stand", self.said[1])
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(self.made, [])      # nothing needed Drive, so Drive was never opened

    def test_there_is_no_plan_on_the_menu(self):
        self.assertNotIn("plan", interactive.MENU)
        self.session("p", "q").run()
        self.assertIn("'p' is not on the menu", self.output())

    def test_end_of_input_quits(self):
        self.assertEqual(self.session().run(), 0)

    def test_an_unknown_choice_is_said_and_asked_again(self):
        self.session("zzz", "q").run()
        self.assertIn("'zzz' is not on the menu", self.output())

    def test_delete_a_folder_to_the_trash(self):
        self.session(*self.delete_answers("t", "trash 2 files")).run()
        self.assertIn("2 of 2 files pass every check", self.output())
        self.assertEqual(sorted(self.drive.calls), [("trash", "a"), ("trash", "b")])
        self.assertIn("deleted  2 so far", self.output())      # the summary after the delete

    def test_the_first_delete_suggests_a_small_batch_and_later_ones_all(self):
        self.session(*self.delete_answers("d")).run()
        self.assertTrue(any("at most how many files [5]" in prompt for prompt in self.asked))
        (self.config / "deleted.jsonl").write_text(json.dumps({"time": "2026-12-31T10:00:00+00:00", "mode": "trash"}) + "\n")
        self.session(*self.delete_answers("d")).run()
        self.assertTrue(any("at most how many files [all]" in prompt for prompt in self.asked))

    def test_a_dry_run_changes_nothing_and_asks_no_sentence(self):
        self.session(*self.delete_answers("d")).run()
        self.assertEqual(self.drive.calls, [])
        self.assertFalse(any("Type exactly" in prompt for prompt in self.asked))
        self.assertIn("dry run: 2 would be", self.output())

    def test_a_choice_other_than_t_p_or_d_does_nothing(self):
        self.session("d", "code", "yes", "q").run()
        self.assertIn("not t, p or d: nothing done", self.output())
        self.assertEqual(self.drive.calls, [])

    def test_the_permanent_sentence_must_be_typed_exactly(self):
        self.session(*self.delete_answers("p", "yes")).run()
        self.assertEqual(self.drive.calls, [])
        self.assertIn("not confirmed: nothing was changed", self.output())
        self.session(*self.delete_answers("p", "trash 2 files")).run()
        self.assertEqual(self.drive.calls, [])

    def test_permanent_with_the_right_sentence_deletes(self):
        self.session(*self.delete_answers("p", "permanently delete 2 files")).run()
        self.assertEqual(sorted(self.drive.calls), [("delete", "a"), ("delete", "b")])

    def test_a_file_missing_from_a_backup_is_kept(self):
        (self.roots["router"] / "code" / "b.txt").unlink()
        self.session(*self.delete_answers("p", "permanently delete 1 files")).run()
        self.assertEqual(self.drive.calls, [("delete", "a")])

    def test_delete_with_no_backups_is_refused_without_opening_drive(self):
        config.save(self.config, [])
        self.session("d", "q").run()
        self.assertIn("no backups yet", self.output())
        self.assertEqual(self.made, [])

    def test_a_bad_number_is_a_message_not_a_crash(self):
        self.session("d", "code", "t", "three", "q").run()
        self.assertIn("'three' is not a number", self.output())

    def test_a_path_that_is_not_in_drive_is_a_message(self):
        self.session("d", "nope/nothing", "t", "", "y", "q").run()
        self.assertIn("nothing at 'nope/nothing'", self.output())

    def test_explain_a_file(self):
        self.session("x", "code/a.txt", "q").run()
        self.assertIn("pass  copy-md5:local", self.output())

    def test_add_and_remove_a_backup(self):
        self.session("b", "a", "extra", "/srv/extra", "b", "r", "extra", "q").run()
        self.assertIn("added extra: /srv/extra", self.output())
        self.assertNotIn("extra", [name for name, _ in config.load(self.config)])
        self.assertIn("pip-vm generate-policy gdrive-prune", self.output())

    def test_errors_in_an_action_do_not_end_the_session(self):
        self.session("b", "r", "nonesuch", "s", "q").run()
        self.assertIn("no backup called nonesuch", self.output())


class Commands(WithBackups):
    def run_cli(self, *words):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            status = cli.main(["--config-directory", str(self.config), *words])
        return status, out.getvalue()

    def test_status_prints_the_summary_without_any_login(self):
        status, out = self.run_cli("status")
        self.assertEqual(status, 0)
        self.assertIn("where things stand", out)
        self.assertIn("not signed in", out)

    def test_no_command_outside_a_terminal_prints_help(self):
        status, out = self.run_cli()
        self.assertEqual(status, 2)
        self.assertIn("usage:", out)


if __name__ == "__main__":
    unittest.main()
