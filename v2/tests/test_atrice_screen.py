import errno
import os
from pathlib import Path
import pty
import select
import shutil
import subprocess
import tempfile
import termios
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]
ENTER_SCREEN = b"\x1b[?1049h"
LEAVE_SCREEN = b"\x1b[?1049l"
CLEAR_FRAME = b"\x1b[2J\x1b[H"
# Акцент палитры и сброс цвета (cli/color.go): выбранный пункт — маркер «>»
# и имя в акценте.
ACCENT = b"\x1b[38;2;207;122;104m"
RESET = b"\x1b[0m"
# Кадры пульсирующей звёздочки индикатора (activityIcon в cli/activity.go).
STAR_FRAMES = ("⋅", "∗", "✢", "✻")
SETTINGS_TITLE = "vm-09: настройки".encode()
# Фоновые опросы канала сессий запущенной ВМ: они идут сами, без нажатий.
PROBE_TARGETS = frozenset({"vm-sessions-check", "vm-shell-check", "vm-session-direct-check",
                           "vm-sessions-history"})
# Пункты /settings по порядку (vmActions): настроенная остановленная ВМ и
# настроенная запущенная.
CONFIGURED_ITEMS = ("Запустить", "Прокси", "Git-шлюз", "Имя в списке", "Вход Claude Code",
                    "Логи", "Профиль", "Kaiten", "Экспорт ВМ", "Убрать из списка")
RUNNING_ITEMS = ("Прокси", "Git-шлюз", "Имя в списке", "Вход Claude Code",
                 "Логи", "Профиль", "Kaiten", "Экспорт ВМ", "Убрать из списка", "Остановить")
# Одиночные буквы обеих раскладок, в том числе прежние действия списков:
# q j k l g e m i r a c и те же клавиши в русской раскладке, плюс «ю» —
# точка, которая раньше открывала строку команд.
STRAY_LETTERS = ("q", "Q", "j", "k", "l", "g", "e", "m", "i", "r", "a", "c", "s", "d", "p",
                 "й", "Й", "о", "л", "д", "п", "у", "ь", "ш", "к", "ф", "с", "ы", "в", "з", "ю")


@unittest.skipUnless(shutil.which("go") and shutil.which("stty"), "нужны go и stty")
class AtriceScreenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.root = Path(directory.name)
        cls.binary = cls.root / "atrice"
        subprocess.run(
            ["go", "build", "-buildvcs=false", "-o", str(cls.binary), "./cli"],
            cwd=ROOT, check=True, capture_output=True, timeout=90,
        )
        (cls.root / "v2").mkdir()
        (cls.root / "v2/manage.sh").write_text(
            # Журнал целей: по нему видно, что буквы и повторный Enter
            # ничего не запустили, а остановка ВМ так и не вызывалась.
            'test -z "$ATRICE_TEST_MANAGE_LOG" || printf "%s\\n" "$1" >> "$ATRICE_TEST_MANAGE_LOG"\n'
            'case "$1" in\n'
            '  vm-setup) mkdir -p ".v2-state/$VM"; printf "2 4096 12\\n" > ".v2-state/$VM/resources";\n'
            '    touch ".v2-state/$VM/upstream"; printf "FIXTURE_SETUP %s\\n" "$VM";;\n'
            '  claude-auth) printf "FIXTURE_ROUTE %s %s\\n" "$1" "$VM";;\n'
            # Цели прокси получают адрес только дескриптором PROXY_URL_FD;
            # секрет в окружении отмечается в журнале как утечка.
            '  vm-proxy-check|vm-proxy) url=; test -z "$PROXY_URL_FD" || IFS= read -r url <&"$PROXY_URL_FD";\n'
            '    if env | grep -q pty-secret; then printf "FIXTURE_LEAK\\n" >> "$ATRICE_TEST_MANAGE_LOG"; fi;\n'
            '    if test "$1" = vm-proxy; then printf "%s\\n" "$url" > ".v2-state/$VM/upstream"; fi;\n'
            '    printf "FIXTURE_PROXY %s\\n" "$1";;\n'
            '  vm-git-audit) printf "FIXTURE_AUDIT %s\\n" "$VM";;\n'
            '  vm-git-status) printf "FIXTURE_GIT_STATUS\\n";;\n'
            '  vm-git) IFS= read -r token <&"$GIT_TOKEN_FD";\n'
            '    test "$token" = fixture_token_hidden || { echo "FIXTURE_BAD_TOKEN" >&2; exit 1; };\n'
            '    if env | grep -q fixture_token_hidden; then echo FIXTURE_TOKEN_IN_ENV; exit 1; fi;\n'
            '    printf "FIXTURE_GIT_SAVED %s %s %s %s\\n" "$REPO" "$GIT_PROVIDER" "$GIT_READ_BRANCHES" "$GIT_WRITE_BRANCH";;\n'
            '  *) printf "ACTION_ON_PRIMARY\\n";;\n'
            'esac\n'
        )
        (cls.root / ".v2-state/vm-09").mkdir(parents=True)
        fake = cls.root / "docker"
        fake.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$1" >> "$ATRICE_TEST_DOCKER_LOG"\n'
            'if test -n "$ATRICE_TEST_WAIT_FILE"; then\n'
            '  while test ! -f "$ATRICE_TEST_WAIT_FILE"; do sleep .05; done\n'
            'fi\n'
            # Запущенная vm-09: строка docker ps в формате statusFormat.
            'if test -n "$ATRICE_TEST_RUNNING" && test "$1" = ps; then\n'
            '  printf "%s-vm-09\\tvm\\tUp 1 minute\\n" "$V2_PROJECT_PREFIX"\n'
            'fi\n'
        )
        fake.chmod(0o755)

    def read_until(self, descriptor: int, wanted: bytes) -> bytes:
        deadline = time.monotonic() + 6
        output = bytearray()
        while wanted not in output:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([descriptor], [], [], remaining)[0]:
                self.fail(f"Нет последовательности {wanted!r}: {bytes(output)[-1000:]!r}")
            try:
                output.extend(os.read(descriptor, 65536))
            except OSError as error:
                if error.errno == errno.EIO:
                    self.fail(f"Терминал завершился до {wanted!r}: {bytes(output)[-1000:]!r}")
                raise
        return bytes(output)

    def open_menu(
        self, wait_file: Path | None = None, running: bool = False, colored: bool = False, *, chats: bool = False,
    ) -> int:
        manage_log = self.root / "manage-calls"
        manage_log.write_text("")
        pid, descriptor = pty.fork()
        if pid == 0:
            env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}", TERM="xterm-256color")
            env.pop("V2_STATE_DIR", None)
            env.pop("ATRICE_TEST_RUNNING", None)
            env.update(NO_COLOR="1", ATRICE_TEST_DOCKER_LOG=str(self.root / "docker-calls"),
                       ATRICE_TEST_MANAGE_LOG=str(manage_log), V2_PROJECT_PREFIX="atrice-fixture")
            if wait_file is not None:
                env["ATRICE_TEST_WAIT_FILE"] = str(wait_file)
            if running:
                env["ATRICE_TEST_RUNNING"] = "1"
            if colored:
                env.pop("NO_COLOR")
                env["COLORTERM"] = "truecolor"
            args = [str(self.binary), "--root", str(self.root)]
            if not chats:
                args.append("menu")
            os.execve(self.binary, args, env)
        self.addCleanup(self.close_menu, pid, descriptor)
        return descriptor

    @staticmethod
    def close_menu(pid: int, descriptor: int) -> None:
        os.close(descriptor)
        os.waitpid(pid, 0)

    def open_settings(self, descriptor: int, first: str) -> bytes:
        """Открывает /settings подсвеченной ВМ и ждёт кадр с курсором на пункте first."""
        self.command(descriptor, b"settings\r")
        frame = self.read_until(descriptor, SETTINGS_TITLE)
        if ("> " + first).encode() not in frame:
            frame += self.read_until(descriptor, ("> " + first).encode())
        return frame

    def choose_setting(self, descriptor: int, items: tuple[str, ...], current: str, wanted: str) -> None:
        """Ведёт курсор /settings стрелкой вниз от пункта current к wanted.

        Каждое нажатие ждёт своего кадра: меню разбирает одну клавишу из
        порции ввода, поэтому стрелки одной записью потерялись бы.
        """
        for label in items[items.index(current) + 1:items.index(wanted) + 1]:
            os.write(descriptor, b"\x1b[B")
            self.read_until(descriptor, ("> " + label).encode())

    def back_to_list(self, descriptor: int) -> bytes:
        """Esc из /settings возвращает в список ВМ."""
        os.write(descriptor, b"\x1b")
        return self.read_until(descriptor, b"> vm-09")

    def run_menu(self, quit_key: bytes, open_action: bool) -> None:
        if open_action:
            self.configure_vm()
        descriptor = self.open_menu()
        first = self.read_until(descriptor, b"vm-09")
        self.assertIn(ENTER_SCREEN, first)
        if open_action:
            # Действие вне кадра — «Логи» из /settings вместо прежней буквы l.
            self.open_settings(descriptor, "Запустить")
            self.choose_setting(descriptor, CONFIGURED_ITEMS, "Запустить", "Логи")
            os.write(descriptor, b"\r")
            action = self.read_until(descriptor, "Нажмите Enter".encode())
            self.assertLess(action.index(LEAVE_SCREEN), action.index(b"ACTION_ON_PRIMARY"))
            os.write(descriptor, b"\r")
            # После действия меню возвращается в /settings на тот же пункт.
            back = self.read_until(descriptor, "> Логи".encode())
            self.assertIn(ENTER_SCREEN, back)
            self.back_to_list(descriptor)
        os.write(descriptor, quit_key)
        self.assertIn(LEAVE_SCREEN, self.read_until(descriptor, LEAVE_SCREEN))

    def test_menu_returns_to_primary_screen(self) -> None:
        self.run_menu(b"\x03", True)

    def test_letters_do_not_close_vm_list(self) -> None:
        # Одиночные буквы — прежние q, j, k и русские й, о, л на тех же
        # клавишах — список не закрывают и docker не спрашивают; выходит
        # только /quit или Ctrl+C и Ctrl+D.
        calls = self.root / "docker-calls"
        descriptor = self.open_menu()
        self.read_until(descriptor, "не настроена".encode())
        before = calls.read_text()
        for letter in ("q", "Q", "j", "k", "й", "о", "л", "ю"):
            os.write(descriptor, letter.encode())
        drawn = self.collect(descriptor, 0.5)
        self.assertNotIn(LEAVE_SCREEN, drawn)
        self.assertNotIn("Enter выполнить".encode(), drawn)
        self.assertEqual(calls.read_text(), before)
        self.command(descriptor, b"quit\r")
        self.read_until(descriptor, LEAVE_SCREEN)

    def test_cursor_movement_does_not_requery_docker(self) -> None:
        second = self.root / ".v2-state/vm-10"
        second.mkdir()
        self.addCleanup(second.rmdir)
        calls = self.root / "docker-calls"
        descriptor = self.open_menu()
        self.read_until(descriptor, "не настроена".encode())
        before = calls.read_text()
        os.write(descriptor, b"\x1b[B")
        self.read_until(descriptor, b"> vm-10")
        os.write(descriptor, b"\x1b[A")
        self.read_until(descriptor, b"> vm-09")
        self.assertEqual(calls.read_text(), before)
        third = self.root / ".v2-state/vm-11"
        third.mkdir()
        self.addCleanup(third.rmdir)
        # Обновление — команда /refresh вместо прежней буквы r.
        self.command(descriptor, b"refresh\r")
        self.read_until(descriptor, b"vm-11")
        self.assertEqual(calls.read_text(), before + "ps\n")
        os.write(descriptor, b"\x04")
        self.read_until(descriptor, LEAVE_SCREEN)

    def test_chats_open_first_and_escape_shows_inventory(self) -> None:
        descriptor = self.open_menu(chats=True, running=True)
        first = self.read_until(descriptor, "Ctrl+D выход".encode())
        self.assertIn("Чаты · vm-09".encode(), first)
        for command in (b"/git", b"/team", b"/review", b"/kaiten"):
            self.assertIn(command, first)
        os.write(descriptor, b"\x14")
        self.read_until(descriptor, b"/kaiten")
        os.write(descriptor, b"\x1b")
        self.read_until(descriptor, "Ctrl+D выход".encode())
        os.write(descriptor, b"\x1b")
        self.read_until(descriptor, b"> vm-09")
        os.write(descriptor, b"\x04")
        self.read_until(descriptor, LEAVE_SCREEN)

    def test_menu_can_exit_while_docker_is_waiting(self) -> None:
        release = self.root / "docker-release"
        descriptor = self.open_menu(release)
        try:
            self.read_until(descriptor, b"> vm-09")
            os.write(descriptor, b"\x04")
            self.read_until(descriptor, LEAVE_SCREEN)
        finally:
            release.touch()

    def test_selection_accent_follows_arrows(self) -> None:
        # С цветом выбранная ВМ отмечена, как пункт /settings: маркер «>» и
        # имя в акценте, без фона и добивки до края. Стрелка сразу переносит
        # акцент на соседнюю ВМ — в следующем кадре, без опроса docker.
        second = self.root / ".v2-state/vm-10"
        second.mkdir()
        self.addCleanup(second.rmdir)
        calls = self.root / "docker-calls"
        descriptor = self.open_menu(colored=True)
        self.read_until(descriptor, b"vm-10")
        self.collect(descriptor, 0.5)
        before = calls.read_text()
        for arrow, name, other in ((b"\x1b[B", b"vm-10", b"vm-09"), (b"\x1b[A", b"vm-09", b"vm-10")):
            os.write(descriptor, arrow)
            marked = ACCENT + b"> " + RESET + ACCENT + name
            # Читаем кадр целиком: один read может захватить строку и подвал.
            output = self.read_until(descriptor, b"/quit")
            frame = self.last_frame(output)
            self.assertIn(marked, frame)
            self.assertNotIn(ACCENT + other, frame)
            self.assertNotIn(b"\x1b[48;", frame)
            self.assertEqual(frame.count(ACCENT + b"> "), 1, frame)
        self.assertEqual(calls.read_text(), before)
        os.write(descriptor, b"\x04")
        self.read_until(descriptor, LEAVE_SCREEN)

    def collect(self, descriptor: int, seconds: float) -> bytes:
        """Читает всё, что меню напечатает за отведённое время."""
        deadline = time.monotonic() + seconds
        output = bytearray()
        while (remaining := deadline - time.monotonic()) > 0:
            if select.select([descriptor], [], [], remaining)[0]:
                output.extend(os.read(descriptor, 65536))
        return bytes(output)

    def test_long_refresh_animates_until_done(self) -> None:
        # Долгое обновление: docker ps висит, пока нет файла release. Иконка
        # движется только в это время, тик не очищает экран и не спрашивает
        # docker, стрелки работают, а по завершении остаётся неподвижный итог.
        second = self.root / ".v2-state/vm-10"
        second.mkdir()
        self.addCleanup(second.rmdir)
        calls = self.root / "docker-calls"
        release = self.root / "docker-release-animate"
        self.addCleanup(lambda: release.unlink(missing_ok=True))
        start = calls.read_text() if calls.exists() else ""
        descriptor = self.open_menu(release)
        try:
            self.read_until(descriptor, "обновляются статусы".encode())
            moving = self.collect(descriptor, 1.2)
            frames = {icon for icon in STAR_FRAMES if icon.encode() in moving}
            self.assertGreaterEqual(len(frames), 2, moving[-600:])
            self.assertNotIn(b"\x1b[2J", moving)
            # Обновление спрашивает docker по разу на ВМ, и процессы
            # стартуют параллельно; тики за 1,2 с не добавили ни одного.
            during = calls.read_text()[len(start):].splitlines()
            self.assertLessEqual(len(during), 2, during)
            before = calls.read_text()
            os.write(descriptor, b"\x1b[B")
            self.read_until(descriptor, b"> vm-10")
            self.collect(descriptor, 0.3)
            self.assertEqual(calls.read_text(), before)
        finally:
            release.touch()
        self.read_until(descriptor, "✓ статусы обновлены".encode())
        still = self.collect(descriptor, 0.6)
        for icon in STAR_FRAMES:
            self.assertNotIn(icon.encode(), still)
        os.write(descriptor, b"\x04")
        self.read_until(descriptor, LEAVE_SCREEN)

    def test_end_of_input_restores_screen(self) -> None:
        self.run_menu(b"\x04", False)

    def test_git_menu_audits_published_host_mirror(self) -> None:
        publication = self.root / ".v2-state/vm-09/git-host-public"
        publication.mkdir()
        self.addCleanup(publication.rmdir)
        marker = publication / "current"
        marker.write_text("view-abcdefgh12\n")
        self.addCleanup(marker.unlink)
        # Git-шлюз есть в /settings только у настроенной ВМ.
        self.configure_vm()
        descriptor = self.open_menu()
        self.read_until(descriptor, b"vm-09")
        self.open_settings(descriptor, "Запустить")
        self.choose_setting(descriptor, CONFIGURED_ITEMS, "Запустить", "Git-шлюз")
        os.write(descriptor, b"\r")
        status = self.read_until(descriptor, "Проверить, что видно агенту".encode())
        self.assertIn(b"FIXTURE_GIT_STATUS", status)
        self.assertIn(b"host-disable vm-09", status)
        self.assertNotIn(LEAVE_SCREEN, status)
        os.write(descriptor, b"\r")
        result = self.read_until(descriptor, "Нажмите Enter".encode())
        self.assertIn(b"FIXTURE_AUDIT vm-09", result)
        os.write(descriptor, b"\r")
        self.read_until(descriptor, "> Git-шлюз".encode())
        self.back_to_list(descriptor)
        os.write(descriptor, b"\x04")
        self.read_until(descriptor, LEAVE_SCREEN)

    def command(self, descriptor: int, text: bytes) -> None:
        # Слеш открывает строку отдельным нажатием: остаток той же порции
        # ввода список не разбирает, как и остальные клавиши.
        os.write(descriptor, b"/")
        self.read_until(descriptor, "Enter выполнить".encode())
        os.write(descriptor, text)

    def configure_vm(self) -> None:
        state = self.root / ".v2-state/vm-09"
        (state / "resources").write_text("2 4096 12\n")
        (state / "upstream").touch()
        for name in ("resources", "upstream", "alias"):
            self.addCleanup((state / name).unlink, missing_ok=True)

    def test_git_errors_stay_in_place_on_a_clean_alternate_screen(self) -> None:
        # Git-шлюз — пункт /settings настроенной ВМ.
        self.configure_vm()
        descriptor = self.open_menu()
        self.read_until(descriptor, b"vm-09")
        for attempt in range(2):
            # Первый раз — прежняя команда /git, второй — /settings и стрелки
            # вместо удалённой буквы g.
            if attempt == 0:
                self.command(descriptor, b"git\r")
            else:
                self.open_settings(descriptor, "Запустить")
                self.choose_setting(descriptor, CONFIGURED_ITEMS, "Запустить", "Git-шлюз")
                os.write(descriptor, b"\r")
            status = self.read_until(descriptor, "Новая настройка".encode())
            self.assertNotIn(LEAVE_SCREEN, status)
            self.assertIn(b"FIXTURE_GIT_STATUS", status)
            os.write(descriptor, b"\r")
            self.read_until(descriptor, "например owner/name".encode())
            # Ошибка показывается у поля, и экран никуда не уходит.
            os.write(descriptor, b"https://github.com/owner/project\r")
            error = self.read_until(descriptor, "без адреса: owner/name".encode())
            self.assertNotIn(LEAVE_SCREEN, error)
            self.assertNotIn("Нажмите Enter".encode(), error)
            # Каждый кадр начинается с очистки: форма не ложится поверх старого.
            self.assertIn(b"\x1b[2J\x1b[H", error)
            # Esc из формы возвращает в /settings на тот же пункт, не уходя
            # с альтернативного экрана; второй Esc — в список.
            os.write(descriptor, b"\x1b")
            settings = self.read_until(descriptor, "> Git-шлюз".encode())
            self.assertNotIn(ENTER_SCREEN, settings)
            self.assertNotIn(LEAVE_SCREEN, settings)
            menu = self.back_to_list(descriptor)
            self.assertNotIn(LEAVE_SCREEN, menu)
        os.write(descriptor, b"\x04")
        self.read_until(descriptor, LEAVE_SCREEN)

    def test_git_configuration_routes_to_host_and_keeps_token_hidden(self) -> None:
        self.configure_vm()
        descriptor = self.open_menu()
        self.read_until(descriptor, b"vm-09")
        self.command(descriptor, b"git\r")
        status = self.read_until(descriptor, "Новая настройка".encode())
        self.assertIn(b"FIXTURE_GIT_STATUS", status)
        for value, shown in (
            (b"\x1b[C", "Адрес GitLab"),
            (b"\r", "https://gitlab.example.com"),
            (b"https://gitlab.fixture.invalid\r", "group/subgroup/project"),
            (b"group/project\r", "Доступ агента"),
            (b" ", "Ветка записи"),
            (b"\r", "например agent/task-1"),
            (b"agent/task\r", "reference=release/test"),
            (b"reference=release/test\r", "ввод скрыт"),
        ):
            os.write(descriptor, value)
            self.read_until(descriptor, shown.encode())
        os.write(descriptor, b"fixture_token_hidden")
        typed = self.read_until(descriptor, "•".encode() * 20)
        self.assertNotIn(b"fixture_token_hidden", typed)
        os.write(descriptor, b"\r")
        self.read_until(descriptor, "> [ Сохранить ]".encode())
        os.write(descriptor, b"\r")
        result = self.read_until(descriptor, "Сохранено.".encode())
        self.assertIn(b"FIXTURE_GIT_SAVED group/project gitlab reference=release/test agent/task", result)
        self.assertNotIn(b"fixture_token_hidden", result)
        self.assertNotIn(LEAVE_SCREEN, result)
        # Esc из Git-шлюза — в /settings на тот же пункт, оттуда — в список.
        os.write(descriptor, b"\x1b")
        settings = self.read_until(descriptor, "> Git-шлюз".encode())
        self.assertNotIn(b"fixture_token_hidden", settings)
        self.back_to_list(descriptor)
        os.write(descriptor, b"\x04")
        self.read_until(descriptor, LEAVE_SCREEN)

    def test_slash_commands_reach_settings_without_letter_keys(self) -> None:
        calls = self.root / "docker-calls"
        descriptor = self.open_menu()
        self.read_until(descriptor, "не настроена".encode())
        before = calls.read_text()
        # Набор в строке команд не спрашивает docker и не ждёт его. Первой
        # подсказкой идёт /settings; прежнее /vm скрыто, пока не набрано
        # целиком, и тогда подписано как прежнее имя.
        os.write(descriptor, b"/")
        suggestions = self.read_until(descriptor, "настройки ВМ".encode())
        self.assertIn(b"> /settings", suggestions)
        self.assertNotIn(b"/proxy", suggestions)
        os.write(descriptor, b"v")
        self.read_until(descriptor, "нет такой команды".encode())
        os.write(descriptor, b"m")
        self.read_until(descriptor, "прежнее имя /settings".encode())
        self.assertEqual(calls.read_text(), before)
        os.write(descriptor, b"\r")
        self.read_until(descriptor, "> Настроить".encode())
        state = self.root / ".v2-state/vm-09"
        for name in ("resources", "upstream", "alias"):
            self.addCleanup((state / name).unlink, missing_ok=True)
        os.write(descriptor, b"\r")
        result = self.read_until(descriptor, "Нажмите Enter".encode())
        self.assertIn(b"FIXTURE_SETUP vm-09", result)
        os.write(descriptor, b"\r")
        # После настройки /settings показывает пункты настроенной ВМ.
        self.read_until(descriptor, "> Запустить".encode())
        self.back_to_list(descriptor)
        # Настроенной ВМ /proxy открывает экран «Прокси» в кадре меню; Esc
        # возвращает в /settings на его пункт.
        self.command(descriptor, b"proxy vm-09\r")
        result = self.read_until(descriptor, "> Сменить прокси".encode())
        self.assertIn("vm-09: прокси".encode(), result)
        self.assertNotIn(LEAVE_SCREEN, result)
        os.write(descriptor, b"\x1b")
        self.read_until(descriptor, "> Прокси".encode())
        self.back_to_list(descriptor)
        # Esc закрывает строку без действия, /quit выходит.
        os.write(descriptor, b"/")
        self.read_until(descriptor, "Enter выполнить".encode())
        os.write(descriptor, b"\x1b")
        self.read_until(descriptor, "/ команды и /settings".encode())
        self.command(descriptor, b"quit\r")
        self.read_until(descriptor, LEAVE_SCREEN)

    def test_vm_menu_repairs_setup_and_opens_claude_auth(self) -> None:
        state = self.root / ".v2-state/vm-09"
        for name in ("resources", "upstream", "alias"):
            self.addCleanup((state / name).unlink, missing_ok=True)
        descriptor = self.open_menu()
        self.read_until(descriptor, b"vm-09")
        # Настройка — первый пункт /settings ненастроенной ВМ (прежде буква e).
        self.open_settings(descriptor, "Настроить")
        os.write(descriptor, b"\r")
        result = self.read_until(descriptor, "Нажмите Enter".encode())
        self.assertIn(b"FIXTURE_SETUP vm-09", result)
        os.write(descriptor, b"\r")
        self.read_until(descriptor, "> Запустить".encode())
        # Имя вводится в кадре меню (прежде буква m) и видно в списке.
        self.choose_setting(descriptor, CONFIGURED_ITEMS, "Запустить", "Имя в списке")
        os.write(descriptor, b"\r")
        prompt = self.read_until(descriptor, "имя в списке".encode())
        self.assertNotIn(LEAVE_SCREEN, prompt)
        os.write(descriptor, "Проверка Git\r".encode())
        saved = self.read_until(descriptor, "имя сохранено".encode())
        self.assertNotIn("Нажмите Enter".encode(), saved)
        os.write(descriptor, b"\x1b")
        self.read_until(descriptor, "vm-09 (Проверка Git)".encode())
        # Прокси и вход Claude Code — пункты /settings (прежде e и i).
        self.open_settings(descriptor, "Запустить")
        current = "Запустить"
        # «Прокси» открывает свой экран в кадре меню, вход — цель вне кадра.
        self.choose_setting(descriptor, CONFIGURED_ITEMS, current, "Прокси")
        os.write(descriptor, b"\r")
        proxy = self.read_until(descriptor, "> Сменить прокси".encode())
        self.assertNotIn(LEAVE_SCREEN, proxy)
        os.write(descriptor, b"\x1b")
        self.read_until(descriptor, "> Прокси".encode())
        self.choose_setting(descriptor, CONFIGURED_ITEMS, "Прокси", "Вход Claude Code")
        os.write(descriptor, b"\r")
        result = self.read_until(descriptor, "Нажмите Enter".encode())
        self.assertIn(b"FIXTURE_ROUTE claude-auth vm-09", result)
        os.write(descriptor, b"\r")
        self.read_until(descriptor, "> Вход Claude Code".encode())
        self.back_to_list(descriptor)
        os.write(descriptor, b"\x04")
        self.read_until(descriptor, LEAVE_SCREEN)

    def manage_actions(self) -> list[str]:
        """Цели manage.sh, вызванные меню, без фоновых опросов канала сессий."""
        calls = (self.root / "manage-calls").read_text().splitlines()
        return [call for call in calls if call not in PROBE_TARGETS]

    @staticmethod
    def last_frame(output: bytes) -> bytes:
        return output.rsplit(CLEAR_FRAME, 1)[-1]

    def confirm_stop_and_cancel(self, descriptor: int, cancel: bytes, letters: bool = False) -> None:
        """Enter на «Остановить» открывает подтверждение, cancel его закрывает.

        Подтверждение открыто с фокусом на «Отмене»; после отмены /settings
        стоит на «Остановить», и следующий Enter снова только спрашивает.
        """
        os.write(descriptor, b"\r")
        asked = self.read_until(descriptor, "> [ Отмена ]".encode())
        self.assertIn("vm-09: остановить ВМ?".encode(), asked)
        if letters:
            # Буквы обеих раскладок не закрывают подтверждение и не переводят
            # фокус: прежние h, l, j, k и русские р, д, о, л переводили его.
            for letter in STRAY_LETTERS + ("h", "р"):
                os.write(descriptor, letter.encode())
                time.sleep(0.02)
            frame = self.last_frame(self.collect(descriptor, 0.5))
            self.assertIn("> [ Отмена ]".encode(), frame)
            self.assertNotIn("> [ Остановить ]".encode(), frame)
        os.write(descriptor, cancel)
        cancelled = self.read_until(descriptor, "остановка отменена, vm-09 работает".encode())
        self.assertIn("> Остановить".encode(), self.last_frame(cancelled))

    def test_accidental_stop_paths_keep_running_vm(self) -> None:
        # Оба прежних пути случайной остановки на запущенной vm-09. Первый:
        # буква s (русская «ы») в списке ВМ сразу выполняла vm-stop. Второй:
        # /vm открывал действия с «Остановить» первым пунктом, и повторный
        # Enter после Enter команды выключал ВМ. Теперь manage.sh vm-stop не
        # вызывается ни буквами, ни повторными Enter, в том числе в уже
        # открытом подтверждении.
        self.configure_vm()
        descriptor = self.open_menu(running=True)
        self.read_until(descriptor, b"> vm-09")
        self.collect(descriptor, 0.5)

        # Путь 1: буквы в списке ВМ ничего не запускают и список не закрывают.
        before = self.manage_actions()
        for letter in STRAY_LETTERS:
            os.write(descriptor, letter.encode())
            time.sleep(0.02)
        drawn = self.collect(descriptor, 0.5)
        self.assertNotIn(LEAVE_SCREEN, drawn)
        self.assertNotIn("Enter выполнить".encode(), drawn)
        self.assertEqual(self.manage_actions(), before)

        # Путь 2: Enter команды и повторные Enter. Первый пункт запущенной
        # ВМ — «Прокси»: повторный Enter открывает его экран, затем форму, а
        # в пустой форме только показывает ошибку у поля. Ни одной цели.
        for command in (b"vm\r", b"settings\r"):
            self.command(descriptor, command)
            self.read_until(descriptor, "> Прокси".encode())
            os.write(descriptor, b"\r")
            self.read_until(descriptor, "> Сменить прокси".encode())
            os.write(descriptor, b"\r")
            self.read_until(descriptor, ": новый прокси".encode())
            for _ in range(2):
                os.write(descriptor, b"\r")
                self.read_until(descriptor, "укажите адрес".encode())
            os.write(descriptor, b"\x1b")
            self.read_until(descriptor, "> Сменить прокси".encode())
            os.write(descriptor, b"\x1b")
            self.read_until(descriptor, "> Прокси".encode())
            self.back_to_list(descriptor)
        self.assertNotIn("vm-stop", self.manage_actions())
        self.assertEqual(self.manage_actions(), before)

        # Буквы в /settings не двигают курсор и не закрывают экран.
        self.open_settings(descriptor, "Прокси")
        for letter in STRAY_LETTERS:
            os.write(descriptor, letter.encode())
            time.sleep(0.02)
        frame = self.last_frame(self.collect(descriptor, 0.5))
        self.assertIn(SETTINGS_TITLE, frame)
        self.assertIn("> Прокси".encode(), frame)

        # «Остановить» — последний пункт; лишние стрелки вниз курсор не
        # переносят по кругу.
        self.choose_setting(descriptor, RUNNING_ITEMS, "Прокси", "Остановить")
        for _ in range(3):
            os.write(descriptor, b"\x1b[B")
            self.assertIn("> Остановить".encode(), self.last_frame(
                self.read_until(descriptor, "> Остановить".encode())))
        # Повторный Enter после открытия подтверждения отменяет его, а не
        # выключает ВМ; так же Esc, Ctrl+C, Ctrl+D, Ctrl+] и буквы с Enter.
        for _ in range(3):
            self.confirm_stop_and_cancel(descriptor, b"\r")
        self.confirm_stop_and_cancel(descriptor, b"\r", letters=True)
        for key in (b"\x1b", b"\x03", b"\x04", b"\x1d"):
            self.confirm_stop_and_cancel(descriptor, key)
        self.assertNotIn("vm-stop", self.manage_actions())

        # Явный выбор: фокус стрелкой на «Остановить» и Enter — и только
        # тогда manage.sh vm-stop вызывается, ровно один раз.
        os.write(descriptor, b"\r")
        self.read_until(descriptor, "> [ Отмена ]".encode())
        os.write(descriptor, b"\x1b[C")
        self.read_until(descriptor, "> [ Остановить ]".encode())
        os.write(descriptor, b"\r")
        self.read_until(descriptor, "Нажмите Enter".encode())
        self.assertEqual(self.manage_actions().count("vm-stop"), 1)
        os.write(descriptor, b"\r")
        self.read_until(descriptor, SETTINGS_TITLE)
        self.back_to_list(descriptor)
        os.write(descriptor, b"\x04")
        self.read_until(descriptor, LEAVE_SCREEN)
        self.assertEqual(self.manage_actions().count("vm-stop"), 1)

    def type_proxy(self, descriptor: int, address: str) -> None:
        """Набирает адрес в форме прокси и доходит до подтверждения."""
        os.write(descriptor, address.encode())
        # Значение видно при наборе: так решил пользователь.
        self.read_until(descriptor, address.split("@")[0].encode())
        os.write(descriptor, b"\r")
        self.read_until(descriptor, "> [ Проверить и сохранить ]".encode())
        os.write(descriptor, b"\r")

    def test_proxy_form_checks_confirms_and_hides_secret(self) -> None:
        # Экран «Прокси»: новый адрес проверяется до записи, замена всегда
        # идёт через подтверждение с фокусом на «Отмене», а секрет виден
        # только в кадре формы — не в подтверждении, статусе и окружении.
        self.configure_vm()
        state = self.root / ".v2-state/vm-09"
        (state / "upstream").write_text("http://proxy.invalid:3128\n")
        self.addCleanup((state / "proxy-check.json").unlink, missing_ok=True)
        address = "pty-user:pty-secret@proxy.pty.test:3128"
        descriptor = self.open_menu()
        self.read_until(descriptor, b"> vm-09")
        self.open_settings(descriptor, "Запустить")
        self.choose_setting(descriptor, CONFIGURED_ITEMS, "Запустить", "Прокси")
        os.write(descriptor, b"\r")
        status = self.read_until(descriptor, "> Сменить прокси".encode())
        self.assertIn("upstream: proxy.invalid:3128 · без авторизации".encode(), status)
        self.assertNotIn(LEAVE_SCREEN, status)

        # Enter в подтверждении — «Отмена»: проверка была, записи нет.
        os.write(descriptor, b"\r")
        self.read_until(descriptor, ": новый прокси".encode())
        self.type_proxy(descriptor, address)
        after = self.read_until(descriptor, "> [ Отмена ]".encode())
        self.assertIn(": заменить прокси?".encode(), after)
        self.assertIn("proxy.pty.test:3128 · с авторизацией".encode(), after)
        os.write(descriptor, b"\r")
        after += self.read_until(descriptor, "замена отменена".encode())
        self.assertEqual((state / "upstream").read_text(), "http://proxy.invalid:3128\n")
        self.assertEqual(self.manage_actions(), ["vm-proxy-check"])

        # Явный выбор: стрелкой на «Заменить» и Enter.
        os.write(descriptor, b"\r")
        self.read_until(descriptor, ": новый прокси".encode())
        self.type_proxy(descriptor, address)
        after += self.read_until(descriptor, "> [ Отмена ]".encode())
        os.write(descriptor, b"\x1b[C")
        after += self.read_until(descriptor, "> [ Заменить ]".encode())
        os.write(descriptor, b"\r")
        # Итог — строка под пунктами экрана «Прокси»: шапка со статусом в том
        # же кадре выше.
        after += self.read_until(descriptor, "FIXTURE_PROXY vm-proxy".encode())
        self.assertIn("upstream: proxy.pty.test:3128 · с авторизацией".encode(), self.last_frame(after))
        self.assertEqual((state / "upstream").read_text(), "http://" + address + "\n")
        self.assertEqual(self.manage_actions(), ["vm-proxy-check", "vm-proxy-check", "vm-proxy"])
        os.write(descriptor, b"\x1b")
        after += self.read_until(descriptor, "> Прокси".encode())
        after += self.back_to_list(descriptor)
        os.write(descriptor, b"\x04")
        self.read_until(descriptor, LEAVE_SCREEN)
        # Вне кадров формы секрета нет нигде: ни в подтверждении, ни в
        # статусе, ни в /settings и списке.
        for frame in after.split(CLEAR_FRAME):
            if ": новый прокси".encode() not in frame:
                self.assertNotIn(b"pty-secret", frame)
                self.assertNotIn(b"pty-user", frame)

    @unittest.skipUnless(shutil.which("node"), "нужен node для проверки адреса прокси")
    def test_proxy_setup_accepts_copy_pasted_credentials(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        project = Path(directory.name)
        (project / "v2").mkdir()
        for name in ("manage.sh", "upstream.cjs"):
            shutil.copyfile(ROOT / "v2" / name, project / "v2" / name)
        shutil.copyfile(ROOT / ".env.example", project / ".env.example")
        fake = project / "docker"
        fake.write_text(
            '#!/bin/bash\n'
            'if [[ $* == *check-upstream.cjs* ]]; then\n'
            '  for arg in "$@"; do\n'
            '    if [[ $arg == type=bind,src=*,dst=/upstream,readonly ]]; then\n'
            '      file=${arg#type=bind,src=}\n'
            '      file=${file%,dst=/upstream,readonly}\n'
            '      node -e \'require(process.argv[1]).readUpstream(process.argv[2])\' '
            '"$FIXTURE_PROJECT/v2/upstream.cjs" "$file" || exit 1\n'
            '      test "${REJECT_PROXY:-}" != 1; exit $?\n'
            '    fi\n'
            '  done\n'
            '  exit 1\n'
            'fi\n'
        )
        fake.chmod(0o755)
        state = project / "state"
        supplied = b"fixture-user:fixture-password@proxy.fixture.invalid:3128"

        for reject in ("1", "0"):
            pid, descriptor = pty.fork()
            if pid == 0:
                env = dict(os.environ, PATH=f"{project}:{os.environ['PATH']}", VM="vm-23",
                           V2_STATE_DIR=str(state), FIXTURE_PROJECT=str(project), REJECT_PROXY=reject)
                os.execvpe("bash", ["bash", str(project / "v2/manage.sh"), "vm-proxy"], env)
            try:
                self.read_until(descriptor, "HTTP-прокси".encode())
                deadline = time.monotonic() + 2
                while termios.tcgetattr(descriptor)[3] & termios.ECHO:
                    if time.monotonic() >= deadline:
                        self.fail("Ввод прокси остался видимым")
                    time.sleep(0.01)
                os.write(descriptor, supplied + b"\r")
                _, status = os.waitpid(pid, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), int(reject))
            finally:
                os.close(descriptor)
            guest = state / "vm-23"
            if reject == "1":
                self.assertFalse(guest.exists())
            else:
                self.assertEqual((guest / "upstream").read_bytes(), b"http://" + supplied + b"\n")
