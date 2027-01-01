import fcntl
import json
import os
import stat
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import handoff
from consent import Consent, decode, suitable, target
from handoff import Handoff, POINTER
from notebook import Invalid, MAX_TEXT, Store

PEER = {"port": 8787, "instance": "bot_" + "a" * 32, "epoch": 1,
        "revision": "rev_" + "b" * 32, "build": "0.1.33"}


class Temporary(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)


class Projects(Temporary):
    def setUp(self):
        super().setUp()
        self.data = self.root / "notebook"
        self.file = self.data / "projects.json"

    def notebook(self):
        book = Store(self.data)
        self.addCleanup(book.close)
        return book

    def test_local_navigation_and_reopen(self):
        book = Store(self.data)
        try:
            self.assertIsNone(book.project)
            book.change("project", "Работа")
            book.change("save", draft="Первый\nчерновик")
            book.change("dialog", "Проектирование", draft="Второй")
            book.change("project", "Дом", draft="Второй диалог")
            book.change("rename_project", "Другое")
            book.change("rename_dialog", "Диалог")
            book.change("pick_project", 0, draft="Другой проект")
        finally:
            book.close()
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.data.stat().st_mode), 0o700)
        book = self.notebook()
        self.assertEqual(book.dialog["draft"], "Второй диалог")
        book.change("pick_dialog", 0)
        self.assertEqual(book.dialog["entries"][0]["text"], "Первый\nчерновик")
        self.assertEqual(book.dialog["draft"], "Второй")
        book.change("pick_project", 1)
        self.assertEqual(book.project["name"], "Другое")
        self.assertEqual(book.dialog["name"], "Диалог")
        self.assertEqual(book.dialog["draft"], "Другой проект")
        book.change("remove_dialog")
        self.assertEqual(book.dialog["entries"], [])
        book.change("remove_project")
        self.assertEqual(book.project["name"], "Работа")
        book.change("remove_project")
        self.assertIsNone(book.dialog)

    def test_invalid_change_preserves_committed_data(self):
        book = self.notebook()
        book.change("project", "Atlas")
        book.change("edit", draft="Keep this")
        saved = self.file.read_bytes()
        for name in ("atlas", "", "a" * 61, "Bad\nName", "\u202eSpoof", " x "):
            with self.subTest(name=name), self.assertRaises(Invalid):
                book.change("project", name)
        for text in ("", "\x1b[0m", "ё" * (MAX_TEXT // 2 + 1), "\t", "\u202a"):
            with self.subTest(size=len(text)), self.assertRaises(Invalid):
                book.change("save", draft=text)
        with patch("notebook.MAX_FILE", 1), self.assertRaises(Invalid):
            book.change("project", "Other")
        with patch("os.replace", side_effect=OSError), self.assertRaises(OSError):
            book.change("dialog", "Other")
        self.assertEqual(book.dialog["draft"], "Keep this")
        self.assertEqual(self.file.read_bytes(), saved)
        self.assertEqual(list(self.data.iterdir()), [self.file])

    def test_no_two_writers_or_external_overwrite(self):
        book = self.notebook()
        book.change("project", "One")
        with self.assertRaises(BlockingIOError):
            Store(self.data)
        self.file.write_text("external")
        with self.assertRaises(Invalid):
            book.change("dialog", "Two")
        self.assertEqual(self.file.read_text(), "external")

    def test_unsafe_and_damaged_archives(self):
        self.data.mkdir(mode=0o700)
        for raw in (b'{"schema":1,"schema":1}', b'{"schema":2,"active":-1,"projects":[]}',
                    b'{"schema":1,"active":0,"projects":[]}', b"broken"):
            self.file.write_bytes(raw)
            self.file.chmod(0o600)
            with self.assertRaises(ValueError):
                Store(self.data)
            self.assertEqual(self.file.read_bytes(), raw)
        self.file.chmod(0o644)
        with self.assertRaises(Invalid):
            Store(self.data)
        self.file.unlink()
        os.mkfifo(self.file, 0o600)
        with self.assertRaises(Invalid):
            Store(self.data)
        self.file.unlink()
        self.file.symlink_to(self.root / "missing")
        with self.assertRaises(Invalid):
            Store(self.data)

    def test_no_implicit_access(self):
        book = self.notebook()
        with patch("os.listdir", side_effect=AssertionError), patch("os.scandir", side_effect=AssertionError), \
                patch("socket.socket", side_effect=AssertionError), patch("subprocess.Popen", side_effect=AssertionError):
            book.change("project", "/tmp/example")
            book.change("save", draft="local")
        self.assertEqual(set(json.loads(self.file.read_bytes())), {"schema", "projects", "active"})


class HandoffChecks(Temporary):
    def setUp(self):
        super().setUp()
        self.vm = self.root / "vm-01"
        self.vm.mkdir(mode=0o700)
        (self.vm / "resources").write_text("2 4096 12\n")
        (self.vm / "resources").chmod(0o600)
        self.ptr = self.vm / POINTER
        self.id = str(uuid.uuid4())
        self.draft = self.vm / ("draft-claude-" + self.id)

    def prepare(self, text="Draft", path=None):
        draft = Handoff(str(path or self.vm), text)
        self.addCleanup(draft.close)
        return draft

    def existing(self):
        self.ptr.write_text(self.id)
        self.ptr.chmod(0o600)

    def test_new_draft_only_in_selected_guest(self):
        (self.root / "vm-02").symlink_to(self.vm)
        with patch("os.listdir", side_effect=AssertionError), patch("os.scandir", side_effect=AssertionError), \
                patch("subprocess.Popen", side_effect=AssertionError):
            item = self.prepare("Привет\nМир")
            item.deliver()
        self.assertEqual(self.ptr.read_text(), item.chat)
        self.assertEqual(uuid.UUID(item.chat).version, 4)
        self.assertEqual((self.vm / item.draft).read_text(), "Привет\nМир")
        self.assertEqual({p.name for p in self.vm.iterdir()},
                         {POINTER, item.draft, item.draft + ".lock", "resources"})
        for p in self.vm.iterdir():
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        with self.assertRaises(Invalid):
            self.prepare()

    def test_idle_pointer_and_cli_lock(self):
        self.existing()
        inode = self.ptr.stat().st_ino
        with Path(str(self.draft) + ".lock").open("w") as fd:
            os.fchmod(fd.fileno(), 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaises(Invalid):
                self.prepare().deliver()
        self.assertFalse(self.draft.exists())
        self.prepare().deliver()
        self.assertEqual(self.draft.read_text(), "Draft")
        self.assertEqual(self.ptr.stat().st_ino, inode)

    def test_queue_or_raced_draft_is_never_changed(self):
        self.existing()
        for suffix in (".json", ""):
            item = self.prepare()
            other = Path(str(self.draft) + suffix)
            other.write_text("other")
            with self.assertRaises(Invalid):
                item.deliver()
            with self.assertRaises(Invalid):
                self.prepare()
            self.assertEqual(other.read_text(), "other")
            other.unlink()

    def test_publish_race_cleans_only_our_uncommitted_draft(self):
        item = self.prepare()
        normal = handoff._publish

        def race(fd, name, raw):
            if name == POINTER:
                self.existing()
            return normal(fd, name, raw)

        with patch("handoff._publish", side_effect=race), self.assertRaises(FileExistsError):
            item.deliver()
        self.assertEqual(self.ptr.read_text(), self.id)
        self.assertFalse((self.vm / item.draft).exists())

    def test_changed_pointer_marker_and_instance(self):
        self.existing()
        item = self.prepare()
        self.ptr.write_text(str(uuid.uuid4()))
        with self.assertRaises(Invalid):
            item.deliver()
        item = self.prepare()
        (self.vm / "resources").unlink()
        (self.vm / "resources").write_text("2 4096 20")
        with self.assertRaises(Invalid):
            item.deliver()
        item = self.prepare()
        old = self.root / "previous"
        self.vm.rename(old)
        self.vm.mkdir()
        (self.vm / "resources").touch()
        with self.assertRaises(Invalid):
            item.deliver()
        for folder in (self.vm, old):
            self.assertEqual(list(folder.glob("draft-*")), [])

    def test_unsafe_text_and_paths(self):
        for text in ("/team", "\n /bot", "", "x" * (MAX_TEXT+1), "bad\x9b", "cmd\u202e"):
            with self.assertRaises(Invalid):
                self.prepare(text)
        for path in (".", "../vm-01", "/tmp/../vm-01", "/tmp//vm-01", "/tmp/vm-00", "/tmp/vm-255"):
            with self.assertRaises(Invalid):
                self.prepare(path=path)
        self.vm.chmod(0o777)
        with self.assertRaises(Invalid):
            self.prepare()
        self.vm.chmod(0o700)
        (self.vm / "removed").touch()
        with self.assertRaises(Invalid):
            self.prepare()

    def test_links_and_nonregular_files(self):
        alias = self.root / "link"
        alias.symlink_to(self.root)
        with self.assertRaises(OSError):
            self.prepare(path=alias / self.vm.name)
        self.ptr.symlink_to(self.vm / "resources")
        with self.assertRaises(Invalid):
            self.prepare()
        self.ptr.unlink()
        os.mkfifo(self.ptr)
        with self.assertRaises(Invalid):
            self.prepare()
        self.ptr.unlink()
        self.existing()
        Path(str(self.draft) + ".lock").symlink_to(self.ptr)
        with self.assertRaises(OSError):
            self.prepare().deliver()
        self.assertFalse(self.draft.exists())


class Permissions(unittest.TestCase):
    def setUp(self):
        self.link = Consent()
        self.link.receive({"status": "ready", "target": dict(PEER)}, None)

    def test_each_transfer_is_explicit_and_unique(self):
        req = self.link.request("Alpha")
        self.assertEqual(set(req), {"op", "nonce", "alias"})
        answer = {"status": "confirm", "nonce": req["nonce"]}
        self.assertEqual(self.link.receive(answer, "Alpha"), {"op": "permit", "nonce": req["nonce"]})
        with self.assertRaises(ValueError):
            self.link.project_changed()
        with self.assertRaises(ValueError):
            self.link.receive(answer, "Alpha")
        self.link.receive({"status": "saved"}, "Alpha")
        self.link.project_changed()
        self.assertNotEqual(self.link.request("Beta")["nonce"], req["nonce"])
        self.assertIsNone(self.link.receive(answer, "Beta"))
        self.assertEqual(self.link.phase, "stopped")

    def test_switch_cancels_even_after_switching_back(self):
        req = self.link.request("Alpha")
        self.link.project_changed()
        self.link.project_changed()
        with self.assertRaises(ValueError):
            self.link.receive({"status": "confirm", "nonce": req["nonce"]}, "Alpha")
        self.assertIsNone(self.link.peer)

    def test_stale_or_mismatched_context(self):
        req = self.link.request("Alpha")
        self.assertIsNone(self.link.receive({"status": "confirm", "nonce": req["nonce"]}, "Beta"))
        self.assertEqual(self.link.phase, "stopped")

    def test_unexpected_reply_never_confers_permission(self):
        for data in ({"status": "confirm"}, {"status": "ready", "target": PEER},
                     {"status": "shell", "cmd": "command"}, {"status": "saved"}):
            with self.assertRaises(ValueError):
                self.link.receive(data, "A")
        with self.assertRaises(Invalid):
            decode(b'{"status":"ready","status":"saved"}')
        for field, value in [("port", 0), ("revision", "a"), ("epoch", True), ("instance", "other"),
                             ("build", "bogus"), ("url", "file:///")]:
            with self.assertRaises(ValueError):
                target({**PEER, field: value})

    def test_status_and_disconnect(self):
        self.assertEqual(self.link.request(), {"op": "check"})
        self.link.receive({"status": "ready"}, "A")
        req = self.link.request("A")
        self.link.receive({"status": "confirm", "nonce": req["nonce"]}, "A")
        self.link.stop("offline")
        self.assertIn("Нет квитанции", self.link.status)
        self.assertIsNone(self.link.peer)

    def test_alias(self):
        for label in ("Проект 2", "A.B", "ёж-14", "local (1)", "C++"):
            self.assertTrue(suitable(label))
        for label in ("", "/tmp/repo", "a\u202ex", "b\n", "a" * 61, "a@b", "-name"):
            self.assertFalse(suitable(label))
