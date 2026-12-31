import hashlib
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from gdrive_prune import hashing


class Inspect(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.root = self.directory / "backup"
        (self.root / "code").mkdir(parents=True)

    def put(self, relative, data=b"hello"):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_a_regular_file_is_hashed_by_us(self):
        self.put("code/a.txt", b"some bytes")
        copy = hashing.inspect_copy("b", self.root, ("code", "a.txt"))
        self.assertEqual((copy.state, copy.size, copy.md5), ("ok", 10, hashlib.md5(b"some bytes").hexdigest()))

    def test_an_empty_file(self):
        self.put("e", b"")
        self.assertEqual(hashing.inspect_copy("b", self.root, ("e",)).md5, hashlib.md5(b"").hexdigest())

    def test_large_files_are_read_in_chunks(self):
        data = os.urandom(hashing.CHUNK * 2 + 5)
        self.put("big", data)
        self.assertEqual(hashing.inspect_copy("b", self.root, ("big",)).md5, hashlib.md5(data).hexdigest())

    def test_missing(self):
        self.assertEqual(hashing.inspect_copy("b", self.root, ("code", "nope")).state, "missing")

    def test_a_directory_is_not_a_file(self):
        self.assertEqual(hashing.inspect_copy("b", self.root, ("code",)).state, "not-a-file")

    def test_a_symlinked_file_is_refused(self):
        target = self.put("real.txt")
        (self.root / "link.txt").symlink_to(target)
        self.assertEqual(hashing.inspect_copy("b", self.root, ("link.txt",)).state, "symlink")

    def test_a_symlinked_folder_on_the_way_is_refused_even_if_it_stays_inside(self):
        self.put("real/a.txt")
        (self.root / "alias").symlink_to(self.root / "real")
        self.assertEqual(hashing.inspect_copy("b", self.root, ("alias", "a.txt")).state, "symlink")

    def test_a_symlink_out_of_the_backup_is_never_followed(self):
        outside = self.directory / "outside"
        outside.mkdir()
        (outside / "secret").write_bytes(b"x")
        (self.root / "out").symlink_to(outside)
        self.assertEqual(hashing.inspect_copy("b", self.root, ("out", "secret")).state, "symlink")

    def test_dotdot_cannot_climb_out(self):
        (self.directory / "secret").write_bytes(b"x")
        self.assertEqual(hashing.inspect_copy("b", self.root, ("..", "secret")).state, "outside")

    def test_a_slash_in_a_drive_name_is_written_as_fullwidth_slash_like_rclone(self):
        self.put("code/a\uff0fb.txt", b"v")
        copy = hashing.inspect_copy("b", self.root, ("code", "a/b.txt"))
        self.assertEqual(copy.state, "ok")

    def test_a_missing_backup_directory_is_unreadable_not_missing_file(self):
        self.assertEqual(hashing.inspect_copy("b", self.directory / "gone", ("a",)).state, "unreadable")

    def test_unchanged_compares_size_and_mtime(self):
        path = self.put("a")
        copy = hashing.inspect_copy("b", self.root, ("a",))
        entry = {"size": copy.size, "mtime_ns": copy.mtime_ns}
        self.assertTrue(hashing.unchanged(self.root, ("a",), entry))
        os.utime(path, ns=(copy.mtime_ns + 1, copy.mtime_ns + 1))
        self.assertFalse(hashing.unchanged(self.root, ("a",), entry))
        path.write_bytes(b"longer than before")
        self.assertFalse(hashing.unchanged(self.root, ("a",), entry))
        path.unlink()
        self.assertFalse(hashing.unchanged(self.root, ("a",), entry))

    def test_nothing_in_the_module_writes(self):
        source = Path(hashing.__file__).read_text()
        for word in ("write", "unlink", "rename", "remove", "chmod", "O_WRONLY", "O_RDWR", "O_CREAT", "'wb'", '"wb"'):
            self.assertNotIn(word, source.replace("Nothing here ever writes.", ""), word)


if __name__ == "__main__":
    unittest.main()
