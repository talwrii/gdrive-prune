import contextlib
import hashlib
import io
import sys
import unittest
from argparse import Namespace
from pathlib import Path

from gdrive_prune import cli, config, policygen
from gdrive_prune.config import ConfigError
from tests.helpers import FakeDrive, WithBackups, item

PIPVM = Path(__file__).resolve().parents[2] / "pip-vm"


class Config(WithBackups):
    def test_add_list_remove(self):
        config.add_backup(self.config, "gulv", "/mnt/gulv-drive")
        config.add_backup(self.config, "local", "/srv/drive-backup")
        self.assertEqual(config.load(self.config), [("gulv", "/mnt/gulv-drive"), ("local", "/srv/drive-backup")])
        config.remove_backup(self.config, "gulv")
        self.assertEqual(config.load(self.config), [("local", "/srv/drive-backup")])

    def test_the_config_file_is_private(self):
        config.add_backup(self.config, "a", "/srv/a")
        self.assertEqual((self.config / "config.json").stat().st_mode & 0o777, 0o600)

    def test_mistakes_are_refused(self):
        config.add_backup(self.config, "a", "/srv/a")
        for name, path, message in (("A", "/srv/b", "lowercase"), ("a", "/srv/b", "already a backup called a"),
                                    ("b", "relative/dir", "absolute"), ("b", "/srv/../etc", "not a plain path"),
                                    ("b", str(Path.home()), "your home directory"), ("b", "/home", "your home"),
                                    ("b", "/srv/a", "same as, or inside, or around"),
                                    ("b", "/srv/a/inner", "same as, or inside, or around"),
                                    ("b", "/srv", "same as, or inside, or around")):
            with self.subTest(name=name, path=path), self.assertRaisesRegex(ConfigError, message):
                config.add_backup(self.config, name, path)

    def test_removing_a_backup_that_is_not_there_is_an_error(self):
        with self.assertRaisesRegex(ConfigError, "no backup called"):
            config.remove_backup(self.config, "zzz")

    def test_a_broken_file_is_an_error_not_an_empty_list(self):
        self.config.mkdir()
        (self.config / "config.json").write_text("{not json")
        with self.assertRaisesRegex(ConfigError, "cannot read"):
            config.load(self.config)


class Policy(WithBackups):
    def test_no_backups_gives_the_starting_policy_without_shares(self):
        text = policygen.generate(self.config)
        self.assertIn("net hosts\n", text)
        self.assertFalse(any(line.startswith(("share-", "enable-")) for line in text.splitlines()))

    def test_every_backup_is_a_read_only_share_and_nothing_is_read_write(self):
        config.add_backup(self.config, "local", "/srv/local")
        config.add_backup(self.config, "gulv", "/mnt/gulv")
        lines = policygen.generate(self.config).splitlines()
        self.assertEqual([l for l in lines if l.startswith("share-")], ["share-ro /srv/local", "share-ro /mnt/gulv"])
        self.assertIn("enable-ro-share", lines)
        self.assertNotIn("enable-rw-share", lines)
        self.assertFalse(any("rw" in l and not l.startswith("#") for l in lines))

    def test_the_enabling_lines_come_first_and_only_google_is_reachable(self):
        text = policygen.generate(self.config)
        code = [l for l in text.splitlines() if l and not l.startswith("#")]
        self.assertEqual(code[:3], ["requires-pip-vm >=2.0,<3", "net hosts", "hostserve"])
        self.assertEqual([l for l in code if l.startswith("host ")], ["host www.googleapis.com",
                                                                      "host oauth2.googleapis.com"])

    @unittest.skipUnless((PIPVM / "pipvm" / "policy.py").exists(), "pip-vm's source is not next to this project")
    def test_pip_vm_itself_accepts_the_generated_and_the_shipped_policy(self):
        sys.path.insert(0, str(PIPVM))
        sys.path.insert(0, str(PIPVM / "hostserve"))
        self.addCleanup(lambda: [sys.path.remove(p) for p in (str(PIPVM), str(PIPVM / "hostserve"))])
        from pipvm import policy as pipvm_policy
        config.add_backup(self.config, "local", "/srv/local")
        config.add_backup(self.config, "gulv", "/mnt/gulv")
        found = pipvm_policy.parse(policygen.generate(self.config))
        self.assertEqual(found.shares, (("/srv/local", True), ("/mnt/gulv", True)))
        self.assertEqual((found.net, found.hostserve), ("hosts", True))
        bare = pipvm_policy.parse(policygen.generate(self.directory / "no-backups-yet"))
        self.assertEqual((bare.net, bare.hostserve, bare.shares), ("hosts", True, ()))


class Cli(WithBackups):
    def run_cli(self, *words):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = cli.main(["--config-directory", str(self.config), *words])
        return status, out.getvalue(), err.getvalue()

    def test_add_backup_then_generate_policy(self):
        status, out, _ = self.run_cli("--add-backup", "local", "/srv/local")
        self.assertEqual(status, 0)
        self.assertIn("pip-vm generate-policy", out)
        self.assertIn("share-ro /srv/local", self.run_cli("--generate-policy")[1])
        self.assertEqual(self.run_cli("--list-backups")[1], "local\t/srv/local\n")

    def test_a_mistake_is_a_message_and_status_1(self):
        status, _, err = self.run_cli("--add-backup", "Bad", "/srv/x")
        self.assertEqual(status, 1)
        self.assertIn("gdrive-prune: ", err)

    def test_delete_without_a_mode_is_a_usage_error(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cli.build_parser().parse_args(["delete"])

    def test_delete_with_both_modes_is_a_usage_error(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cli.build_parser().parse_args(["delete", "--trash", "--permanent"])


class NoBackups(WithBackups):
    def test_explain_refuses_when_no_backups_are_configured(self):
        from gdrive_prune.verify import CheckError
        args = Namespace(path="a", min_backups=3, min_age=24.0, allow_same_device=False)
        with self.assertRaisesRegex(CheckError, "no backups are configured"):
            cli.explain(FakeDrive([item("a", "a", data=b"x")]), [], args)


class Explain(WithBackups):
    def test_it_shows_every_check_with_its_evidence_and_the_verdict(self):
        drive = FakeDrive([item("d", "code"), item("a", "a.txt", "d", b"aa")])
        self.store("code/a.txt", b"aa", to=("local", "gulv"))
        self.store("code/a.txt", b"zz", to=("router",))
        args = Namespace(path="code/a.txt", min_backups=3, min_age=24.0, allow_same_device=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.explain(drive, self.backups, args)
        text = out.getvalue()
        self.assertIn("pass  copy-md5:local", text)
        self.assertIn("FAIL  copy-md5:router", text)
        self.assertIn(f"backup {hashlib.md5(b'zz').hexdigest()}, Drive {hashlib.md5(b'aa').hexdigest()}", text)
        self.assertIn("=> KEPT: copy-md5:router", text)
        self.assertEqual(drive.lookups, 1)      # found by path: Drive was not listed

    def test_a_missing_or_malformed_path_is_refused_without_listing_drive(self):
        from gdrive_prune.verify import CheckError
        drive = FakeDrive([item("a", "a.txt", data=b"x")])
        self.store("a.txt", b"x")
        for path, message in (("nope.txt", "nothing at"), ("", "is not a path"), ("a//b", "is not a path")):
            with self.subTest(path=path), self.assertRaisesRegex(CheckError, message):
                cli.explain(drive, self.backups, Namespace(path=path, min_backups=3, min_age=24.0, allow_same_device=True))

    def test_twins_in_drive_are_both_shown_and_both_kept(self):
        drive = FakeDrive([item("a", "same.txt", data=b"1"), item("b", "same.txt", data=b"2")])
        self.store("same.txt", b"1")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.explain(drive, self.backups, Namespace(path="same.txt", min_backups=3, min_age=24.0, allow_same_device=True))
        self.assertEqual(out.getvalue().count("FAIL  unique-path"), 2)
        self.assertEqual(out.getvalue().count("=> KEPT"), 2)


if __name__ == "__main__":
    unittest.main()
