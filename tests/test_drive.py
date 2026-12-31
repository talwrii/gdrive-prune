import unittest

from gdrive_prune.drive import Drive, DriveError, build_files
from tests.helpers import ROOT, item


class Response:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self.body, self.headers = status, body, headers or {}
        self.content = b"x" if body is not None else b""

    def json(self):
        if self.body is None:
            raise ValueError
        return self.body


class Session:
    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []

    def request(self, method, url, **kwargs):
        self.requests.append((method, url.split("/drive/v3/")[1], kwargs))
        return self.responses.pop(0)


class Requests(unittest.TestCase):
    def drive(self, *responses):
        self.session = Session(*responses)
        self.slept = []
        return Drive(self.session, sleep=self.slept.append)

    def test_trash_only_sets_the_trashed_flag(self):
        drive = self.drive(Response(200, {"id": "a", "trashed": True}))
        drive.trash("a")
        method, path, kwargs = self.session.requests[0]
        self.assertEqual((method, path, kwargs["json"]), ("PATCH", "files/a", {"trashed": True}))

    def test_delete_is_a_delete_of_one_id(self):
        drive = self.drive(Response(204))
        self.assertEqual(drive.delete("a"), {})
        self.assertEqual(self.session.requests[0][:2], ("DELETE", "files/a"))

    def test_a_missing_file_is_none(self):
        self.assertIsNone(self.drive(Response(404, {})).get("a"))

    def test_a_rate_limit_is_retried_with_backoff(self):
        limited = Response(403, {"error": {"errors": [{"reason": "rateLimitExceeded"}], "message": "slow"}})
        drive = self.drive(limited, limited, Response(200, {"id": "a"}))
        self.assertEqual(drive.get("a"), {"id": "a"})
        self.assertEqual(self.slept, [1, 2])

    def test_other_403s_are_not_retried(self):
        forbidden = Response(403, {"error": {"errors": [{"reason": "insufficientFilePermissions"}], "message": "no"}})
        with self.assertRaisesRegex(DriveError, "insufficientFilePermissions"):
            self.drive(forbidden).delete("a")
        self.assertEqual(len(self.session.requests), 1)

    def test_it_gives_up_after_the_attempts(self):
        down = [Response(503, {})] * 20
        with self.assertRaisesRegex(DriveError, "after 10 attempts"):
            self.drive(*down).get("a")

    def test_nothing_but_the_four_calls_exist(self):
        source = open(__import__("gdrive_prune.drive", fromlist=["x"]).__file__).read()
        self.assertEqual(sorted({m for m in ("GET", "PATCH", "DELETE", "POST", "PUT")
                                 if f'"{m}"' in source}), ["DELETE", "GET", "PATCH"])


class FindPath(unittest.TestCase):
    def drive(self, *pages):
        self.session = Session(Response(200, {"id": "root"}), *pages)
        return Drive(self.session, sleep=lambda s: None)

    def queries(self):
        return [kwargs["params"]["q"] for _, path, kwargs in self.session.requests if path == "files"]

    def test_one_request_per_name_and_never_a_full_listing(self):
        drive = self.drive(Response(200, {"files": [{"id": "d1"}]}), Response(200, {"files": [{"id": "d2"}]}),
                           Response(200, {"files": [{"id": "f", "name": "LICENSE"}]}))
        self.assertEqual(drive.find_path(["code", "sub", "LICENSE"]), [{"id": "f", "name": "LICENSE"}])
        self.assertEqual(self.queries(), [
            "'root' in parents and name = 'code' and trashed = false and mimeType = 'application/vnd.google-apps.folder'",
            "'d1' in parents and name = 'sub' and trashed = false and mimeType = 'application/vnd.google-apps.folder'",
            "'d2' in parents and name = 'LICENSE' and trashed = false"])
        self.assertEqual(len(self.session.requests), 4)        # the root, then three names

    def test_a_name_with_quotes_or_backslashes_cannot_break_out_of_the_query(self):
        drive = self.drive(Response(200, {"files": [{"id": "f"}]}))
        drive.find_path(["it's a \\ name' or 'x' = 'x"])
        self.assertEqual(self.queries(), ["'root' in parents and name = 'it\\'s a \\\\ name\\' or \\'x\\' = \\'x' and trashed = false"])

    def test_a_missing_name_stops_at_once(self):
        drive = self.drive(Response(200, {"files": []}))
        self.assertEqual(drive.find_path(["nope", "deeper", "file"]), [])
        self.assertEqual(len(self.queries()), 1)

    def test_twins_are_all_returned(self):
        drive = self.drive(Response(200, {"files": [{"id": "a"}, {"id": "b"}]}))
        self.assertEqual([i["id"] for i in drive.find_path(["same.txt"])], ["a", "b"])

    def test_a_second_page_is_followed(self):
        drive = self.drive(Response(200, {"files": [{"id": "a"}], "nextPageToken": "t"}),
                           Response(200, {"files": [{"id": "b"}]}))
        self.assertEqual([i["id"] for i in drive.find_path(["x"])], ["a", "b"])
        self.assertEqual(self.session.requests[2][2]["params"]["pageToken"], "t")

    def test_twin_folders_are_both_searched(self):
        drive = self.drive(Response(200, {"files": [{"id": "d1"}, {"id": "d2"}]}),
                           Response(200, {"files": [{"id": "f1"}]}), Response(200, {"files": [{"id": "f2"}]}))
        self.assertEqual([i["id"] for i in drive.find_path(["dir", "x"])], ["f1", "f2"])


class Children(unittest.TestCase):
    def test_lists_a_folder_by_its_id_and_follows_pages(self):
        session = Session(Response(200, {"files": [{"id": "a"}], "nextPageToken": "t"}),
                          Response(200, {"files": [{"id": "b"}]}))
        drive = Drive(session, sleep=lambda s: None)
        self.assertEqual([i["id"] for i in drive.children("fold'er")], ["a", "b"])
        self.assertEqual(session.requests[0][2]["params"]["q"], "'fold\\'er' in parents and trashed = false")
        self.assertEqual(session.requests[1][2]["params"]["pageToken"], "t")


class Paths(unittest.TestCase):
    def build(self, *items):
        files, folders = build_files(list(items), ROOT)
        return {f.id: f for f in files}, folders

    def test_paths_run_from_the_root_and_folders_are_counted(self):
        files, folders = self.build(item("d", "code"), item("e", "sub", "d"), item("f", "a.txt", "e", b"x"),
                                    item("g", "top.txt", ROOT, b"y"))
        self.assertEqual(files["f"].parts, ("code", "sub", "a.txt"))
        self.assertEqual(files["g"].parts, ("top.txt",))
        self.assertEqual(folders, 2)

    def test_twins_are_both_marked(self):
        files, _ = self.build(item("a", "same.txt", ROOT, b"1"), item("b", "same.txt", ROOT, b"2"),
                              item("c", "other.txt", ROOT, b"3"))
        self.assertEqual([files[i].duplicate for i in "abc"], [True, True, False])

    def test_a_file_and_a_folder_with_one_name_collide_too(self):
        files, _ = self.build(item("a", "x", ROOT, b"1"), item("b", "x"))
        self.assertTrue(files["a"].duplicate)

    def test_shared_with_me_and_orphans_have_no_path(self):
        files, _ = self.build(item("a", "shared.txt", None, b"1"), item("b", "lost.txt", "unknown-folder", b"2"))
        self.assertEqual((files["a"].parts, files["b"].parts), ((), ()))

    def test_a_parent_loop_has_no_path_and_does_not_hang(self):
        files, _ = self.build(item("d1", "a", "d2"), item("d2", "b", "d1"), item("f", "x.txt", "d1", b"1"))
        self.assertEqual(files["f"].parts, ())

    def test_native_docs_have_no_checksum_or_size(self):
        files, _ = self.build(item("a", "doc", ROOT, b"", mime="application/vnd.google-apps.document"))
        self.assertEqual((files["a"].md5, files["a"].size), (None, None))


if __name__ == "__main__":
    unittest.main()
