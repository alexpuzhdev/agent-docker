"""Linux Desktop state boundary tests, no Gtk or display required."""

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from desk_demo import Demo
from desk_git import EXAMPLES
from desk_local import Local
from desk_model import Fragment, Phase, Reading, Scope, can_queue, can_submit
from desk_view import age, changes, gauge, new_title, overview, prompt_hint, review_text, scope_status, timeline
from notebook import Invalid, Store


class Temp(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)


class LocalTests(Temp):
    def test_direct_project_and_chat_selection_is_atomic(self):
        store = Store(self.root)
        self.addCleanup(store.close)
        store.change("project", "А")
        store.change("dialog", "Другой")
        store.change("project", "Б")
        local = Local(store)
        first = local.read().projects[0].chats[0].scope
        current = local.read().current.scope
        local.select(first, "Незаконченный текст")
        self.assertEqual(local.read().current.scope, first)
        local.rename(first, "Новый заголовок", "Здесь")
        self.assertEqual(local.read().current.name, "Новый заголовок")
        with self.assertRaises(Invalid):
            local.select(Scope("1", "12"), "Не применять")
        self.assertEqual(local.read().draft, "Здесь")
        local.select(current, local.read().draft)
        self.assertEqual(local.read().draft, "Незаконченный текст")

    def test_existing_schema_round_trip_no_guest_or_bot(self):
        store = Store(self.root)
        store.change("project", "Личные")
        store.change("save", draft="Локальный текст")
        store.change("project", "Работа")
        store.change("dialog", "Вопрос")
        store.close()
        archive = self.root / "projects.json"
        saved = archive.read_bytes()
        with patch("subprocess.Popen", side_effect=AssertionError), patch("socket.socket", side_effect=AssertionError):
            store = Store(self.root)
            self.addCleanup(store.close)
            local = Local(store)
            desk = local.read()
            self.assertEqual(desk.current.name, "Вопрос")
            self.assertIsNone(desk.session)
            self.assertFalse(can_submit(desk))
            self.assertEqual(saved, archive.read_bytes())
            local.select(desk.projects[0].selected, "Черновик")
            self.assertEqual(local.read().messages[0].text, "Локальный текст")
            local.save(local.read().current.scope, "Ещё")
            with self.assertRaises(Invalid):
                local.edit(desk.current.scope, "Чужой")
            local.select(desk.current.scope, "")
            self.assertEqual(local.read().draft, "Черновик")
            self.assertEqual(json.loads(archive.read_bytes())["schema"], 1)

    def test_unknown_stale_and_zero_are_distinct(self):
        reading = Reading("Context", 0, "source", 100, 5, 200)
        self.assertEqual(gauge(reading, 104).fraction, 0)
        self.assertTrue(gauge(reading, 105).stale)
        self.assertIsNone(gauge(reading, 105).fraction)
        for other in (replace(reading, sampled=106), replace(reading, total=0),
                      replace(reading, value=None), replace(reading, value=201)):
            self.assertEqual(gauge(other, 105).value, "Нет данных")
            self.assertEqual(gauge(other, 105).detail, "source")


class Fixtures(Temp):
    def setUp(self):
        super().setUp()
        self.db = Demo(self.root)
        self.addCleanup(lambda: self.db and self.db.close())
        self.first = self.db.read()
        self.task = Path(self.first.tree.location)
        self.owner = self.task.parent / "owner"

    def reopen(self):
        self.db.close()
        self.db = Demo(self.root)

    def test_manual_waiting_request_does_not_start_on_release_or_restart(self):
        self.db.new_chat(new_title(self.first), "Мой текст")
        ready = self.db.read()
        self.assertEqual(new_title(ready), "Новая задача 2")
        self.assertTrue(can_queue(ready))
        self.assertFalse(can_submit(ready))
        self.db.enqueue(ready.session, "Подождать")
        waiting = self.db.read()
        self.assertEqual(waiting.task.phase, Phase.WAITING)
        self.assertEqual(waiting.metrics[0].value, 1)
        self.assertTrue(all(row.value is None for row in waiting.metrics[1:]))
        self.assertFalse(can_queue(waiting))
        self.assertFalse(can_submit(waiting))
        with self.assertRaises(Invalid):
            self.db.start(waiting.task.review)
        self.db.select(self.first.current.scope, "")
        self.assertEqual(self.db.read().task, self.first.task)
        self.db.reject(self.first.task.review)
        self.db.select(ready.current.scope, "Мой текст")
        self.reopen()
        self.assertEqual(self.db.read().task, waiting.task)
        self.db.start(waiting.task.review)
        started = self.db.read()
        self.assertEqual(started.task.phase, Phase.RUNNING)
        self.assertEqual(started.task.review, waiting.task.review)
        self.assertEqual(started.metrics[0].value, 0)
        with self.assertRaises(Invalid):
            self.db.start(waiting.task.review)

    def test_waiting_request_can_be_withdrawn_and_never_runs_on_changed_tree(self):
        self.db.select(self.first.projects[0].chats[1].scope, "")
        session = self.db.read().session
        self.db.enqueue(session, "Первый")
        key = self.db.read().task.review
        self.db.withdraw(key)
        self.assertEqual(self.db.read().task.phase, Phase.CANCELLED)
        self.db.enqueue(session, "Второй")
        new_key = self.db.read().task.review
        (self.task / EXAMPLES[0].filename).write_text("# другая версия")
        with self.assertRaises(Invalid):
            self.db.start(new_key)
        self.assertEqual(self.db.read().task.phase, Phase.STALE)
        self.assertEqual(self.db.read().projects[0].chats[0].phase, Phase.STALE)

    def test_summary_shows_fresh_stale_and_unknown_with_units(self):
        now = self.first.metrics[2].sampled
        self.assertIn("Контекст 14%", overview(self.first, now))
        self.assertIn("Лимит 36%", overview(self.first, now))
        self.assertIn("устарел", overview(self.first, now + 300))
        self.assertIn("5 мин", age(self.first.metrics[2], now + 300))
        self.assertIn("неизвестно", scope_status(replace(self.first, snapshot=None)))
        self.db.select(self.first.projects[1].selected, "")
        self.assertIn("Лимит —", overview(self.db.read(), now))
        self.assertEqual(age(self.db.read().metrics[1], now), "нет замера")
        self.assertEqual(self.db.read().projects[0].agent, "Codex")

    def test_review_plan_and_editor_hints_follow_the_verified_snapshot(self):
        self.assertTrue(self.first.task.plan)
        self.assertIn("проверки", prompt_hint(self.first, False))
        self.assertIn("заметку", prompt_hint(self.first, True))
        (self.task / EXAMPLES[0].filename).write_text("Внешние изменения")
        state = self.db.read()
        self.assertEqual(state.task.phase, Phase.STALE)
        self.assertFalse(state.task.checks)
        self.assertFalse(state.task.plan)
        self.assertIn("Уточните", prompt_hint(state, False))
        self.assertIn("недоступны", prompt_hint(replace(state, snapshot=None), False))

    def test_compact_stand_events_preserve_every_turn_and_latest_decision(self):
        self.db.approve(self.first.task.review)
        self.db.revoke(self.first.task.review)
        self.db.save(self.first.current.scope, "Моя заметка")
        messages = self.db.read().messages
        turns = timeline(messages)
        self.assertEqual([t.author for t in turns], ["Вы", "Codex", "Стенд", "Вы"])
        self.assertEqual(len(turns[1].visible), 2)
        self.assertEqual(turns[1].events, ())
        self.assertIn("Одобрен", turns[2].events[0].text)
        self.assertIn("отозвано", turns[2].visible[0].text)
        self.assertEqual(tuple(item for turn in turns for item in (*turn.events, *turn.visible)), messages)

    def test_two_projects_twenty_switches_four_chats_ten_restarts(self):
        self.assertEqual(len(self.first.projects), 2)
        scopes = [chat.scope for p in self.first.projects for chat in p.chats]
        self.assertEqual(len(set(scopes)), 4)
        ids = {}
        for i in range(20):
            scope = scopes[(0, 2, 1, 3)[i % 4]]
            self.db.select(scope, self.db.read().draft)
            state = self.db.read()
            self.assertEqual(state.current.scope, scope)
            key = f"{scope.project}/{scope.chat}"
            if i < 4:
                self.db.save(scope, key)
                self.db.edit(scope, key + " draft")
                ids[scope] = (state.session, state.task)
            else:
                self.assertEqual(state.draft, key + " draft")
                self.assertEqual(state.messages[-1].text, key)
                self.assertEqual((state.session, state.task), ids[scope])
            if i % 2:
                self.reopen()
                self.assertEqual(self.db.read().current.scope, scope)
        self.assertEqual(len({s.session_id for s, _ in ids.values()}), 4)

    def test_owner_never_touched_and_diff_matches_task_base(self):
        def git(folder, *args):
            return subprocess.check_output(["/usr/bin/git", "-C", str(folder), *args],
                                           env={"PATH": "/usr/bin:/bin", "GIT_OPTIONAL_LOCKS": "0"}).decode()
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.owner.iterdir() if p.is_file()}
        self.assertIn(" M invoice.py", git(self.owner, "status", "--porcelain"))
        self.assertIn("?? draft.txt", git(self.owner, "status", "--porcelain"))
        self.assertEqual(git(self.task, "rev-parse", "HEAD").strip(), self.first.tree.base)
        self.assertEqual(git(self.task, "show", self.first.tree.base + ":invoice.py"), EXAMPLES[0].original)
        self.assertFalse((self.task / "private.txt").exists())
        self.assertFalse((self.task / "draft.txt").exists())
        self.assertEqual(changes(self.first.snapshot.files[0].patch), (2, 1))
        self.assertNotIn("владельца", self.first.snapshot.files[0].patch)
        self.assertTrue(self.first.snapshot.files[1].untracked)
        extra = self.task / "mine.txt"
        extra.write_text("Моя правка")
        with patch("subprocess.Popen", side_effect=AssertionError), patch("os.listdir", side_effect=AssertionError):
            self.db.reject(self.first.task.review)
            self.reopen()
            self.db.read()
        self.assertEqual({p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.owner.iterdir()
                          if p.is_file()}, before)
        self.assertEqual(extra.read_text(), "Моя правка")
        self.assertIn("?? test_invoice.py", git(self.task, "status", "--porcelain"))

    def test_exact_review_binding_revocation_and_no_inferred_consent(self):
        key = self.first.task.review
        self.assertIn(key.digest, review_text(key))
        with self.assertRaises(TypeError):
            replace(key.session, generation=True)
        for changed in (replace(key, task_id="other"), replace(key, digest="f"*64),
                        replace(key, base="f"*40), replace(key, alias="other"),
                        replace(key, executor="other"), replace(key, session=replace(key.session, generation=2))):
            with self.assertRaises(Invalid):
                self.db.approve(changed)
        self.db.reject(key)
        with self.assertRaises(Invalid):
            self.db.approve(key)
        self.db.submit(self.first.session, "Снова")
        second = self.db.read().task.review
        self.assertNotEqual(second, key)
        self.assertEqual(second.digest, key.digest)
        self.db.collect(second)
        with self.assertRaises(Invalid):
            self.db.approve(key)
        self.db.approve(second)
        self.reopen()
        self.assertEqual(self.db.handoff(second), second)
        self.db.revoke(second)
        with self.assertRaises(Invalid):
            self.db.handoff(second)
        self.assertEqual(self.db.read().task.phase, Phase.REVOKED)

    def test_sha_rechecked_at_confirmation_and_handoff(self):
        key = self.first.task.review
        example = self.task / EXAMPLES[0].testname
        old = example.read_bytes()
        example.write_bytes(old + b"# change\n")
        with self.assertRaises(Invalid):
            self.db.approve(key)
        self.assertEqual(self.db.read().task.phase, Phase.STALE)
        example.write_bytes(old)
        self.reopen()
        with self.assertRaises(Invalid):
            self.db.approve(key)
        self.db.submit(self.first.session, "Повтор")
        key = self.db.read().task.review
        self.db.collect(key)
        self.db.approve(key)
        example.write_bytes(old + b"# change\n")
        with self.assertRaises(Invalid):
            self.db.handoff(key)
        self.assertEqual(self.db.read().task.checks, ())

    def test_missing_unsafe_and_binary_files_fail_closed(self):
        name = self.task / EXAMPLES[0].testname
        key = self.first.task.review
        for contents in (b"\x00", b"a"*65537, b"\n"*513, b"\x1b]52;evil", b"\xfe"):
            name.write_bytes(contents)
            self.assertIsNone(self.db.read().snapshot)
        name.unlink()
        self.assertIsNone(self.db.read().snapshot)
        os.mkfifo(name)
        self.assertIsNone(self.db.read().snapshot)
        name.unlink()
        name.symlink_to(self.owner / "private.txt")
        self.assertIsNone(self.db.read().snapshot)
        self.assertFalse(can_submit(self.db.read()))
        with self.assertRaises(Invalid):
            self.db.approve(key)

    def test_observed_change_expires_approval_even_from_a_sibling_chat(self):
        key = self.first.task.review
        self.db.approve(key)
        other = self.first.projects[0].chats[1].scope
        self.db.select(other, "")
        messages = self.db.read().messages
        file = self.task / EXAMPLES[0].testname
        old = file.read_bytes()
        file.write_bytes(old + b"# change\n")
        self.assertEqual(self.db.read().messages, messages)
        file.write_bytes(old)
        self.db.select(self.first.current.scope, "")
        self.reopen()
        self.assertEqual(self.db.read().task.phase, Phase.STALE)
        with self.assertRaises(Invalid):
            self.db.handoff(key)

    def test_one_writer_cancel_is_not_confirmation(self):
        other = self.first.projects[0].chats[1].scope
        self.db.select(other, "draft")
        state = self.db.read()
        self.assertEqual(self.first.current.name, state.blocked_by)
        with self.assertRaises(Invalid):
            self.db.submit(state.session, "Не допустить")
        self.db.select(self.first.projects[1].selected, "")
        state = self.db.read()
        key = state.task.review
        self.db.cancel(key)
        self.reopen()
        self.assertEqual(self.db.read().task.phase, Phase.CANCEL_REQUESTED)
        self.assertFalse(can_submit(self.db.read()))
        self.db.collect(key)
        self.assertEqual(self.db.read().task.phase, Phase.CANCELLED)
        self.assertTrue(can_submit(self.db.read()))
        self.db.select(self.first.current.scope, "")
        self.assertEqual(self.db.read().draft, "draft")
        self.assertEqual(self.db.read().task, self.first.task)

    def test_fragment_one_use_scoped_and_forgotten(self):
        bot = self.db.bot
        fragment = Fragment(self.first.session, "Только этот фрагмент")
        bot.preview(fragment)
        self.db.select(self.first.projects[1].selected, "")
        self.db.select(self.first.current.scope, "")
        with self.assertRaises(Invalid):
            bot.allow_once(fragment)
        bot.preview(fragment)
        with self.assertRaises(Invalid):
            bot.allow_once(replace(fragment, text="Изменён"))
        bot.preview(fragment)
        bot.allow_once(fragment)
        with self.assertRaises(Invalid):
            bot.allow_once(fragment)
        self.assertEqual(bot.history(self.first.session)[0].text, fragment.text)
        self.assertTrue(bot.history(self.first.session)[0].from_selection)
        bot.ask(self.first.session, "Только мой вопрос")
        self.assertFalse(bot.history(self.first.session)[1].from_selection)
        self.assertNotIn("Только мой вопрос", (self.root / "demo.json").read_text())
        self.assertNotIn(fragment.text, (self.root / "demo.json").read_text())
        self.db.select(self.first.projects[1].selected, "")
        self.assertFalse(bot.history(self.db.read().session))
        with self.assertRaises(Invalid):
            bot.history(self.first.session)
        self.db.select(self.first.current.scope, "")
        bot.revoke()
        self.assertFalse(bot.history(self.first.session))

    def test_atomic_private_storage_and_no_fallback_to_real_archive(self):
        self.assertEqual((self.root / "demo.json").stat().st_mode & 0o777, 0o600)
        with self.assertRaises(BlockingIOError):
            Demo(self.root)
        with patch("os.replace", side_effect=OSError), self.assertRaises(OSError):
            self.db.reject(self.first.task.review)
        self.assertEqual(self.first, self.db.read())
        self.assertFalse((self.root / "projects.json").exists())
        with self.assertRaises(Invalid):
            self.db.select(Scope("mayak", "spaces"), "")
        self.assertEqual(self.first, self.db.read())

    def test_missing_or_damaged_record_never_replaces_existing_trees(self):
        record = self.root / "demo.json"
        draft = self.task / EXAMPLES[0].testname
        draft.write_text("Мои изменения")
        previous = self.owner / "draft.txt"
        before = previous.read_bytes()
        self.db.close()
        self.db = None
        with patch("subprocess.Popen", side_effect=AssertionError):
            for content in (b"{}", b"{", b'{"active":1,"active":2}'):
                record.write_bytes(content)
                with self.assertRaises(ValueError):
                    Demo(self.root)
                self.assertEqual(record.read_bytes(), content)
            record.unlink()
            # Even a partial profile containing only the second fixture
            # must fail before Git is invoked for the first one.
            moved = self.root / "moved"
            (self.root / "mayak").rename(moved)
            with self.assertRaises(Invalid):
                Demo(self.root)
            self.assertFalse((self.root / "mayak").exists())
            self.assertFalse(record.exists())
            self.assertEqual((moved / "owner/draft.txt").read_bytes(), before)
            self.assertEqual((moved / "pay-42" / draft.name).read_text(), "Мои изменения")
