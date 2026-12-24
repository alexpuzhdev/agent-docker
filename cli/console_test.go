package main

import (
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func consoleKeys(t *testing.T, events ...string) string {
	t.Helper()
	root, vm, _ := dialogFixture(t)
	t.Setenv("V2_STATE_DIR", root)
	t.Setenv("V2_PROJECT_PREFIX", "стенд")
	sharedFixture(t, vm)
	if err := os.WriteFile(filepath.Join(root, "v2", "manage.sh"), []byte(`case "$1" in
vm-chat-git) echo '{"dedicated":false}';;
vm-git-projects) echo '{"limit":16,"projects":[{"alias":"p1","repository":"team/demo","state":"ok","served":true}]}';;
esac`), 0700); err != nil {
		t.Fatal(err)
	}
	fakeDocker(t, "стенд", vm.Name, "Up 1 minute")
	typeMenu(t, events...)
	output := &lockedBuffer{}
	terminal := &fakeTerminal{}
	if startMenu(root, streams{output: output, errors: io.Discard}, terminal, true) != 0 || len(terminal.targets) > 0 {
		t.Fatal(terminal.targets)
	}
	if _, err := os.Stat(filepath.Join(root, "wire")); !os.IsNotExist(err) {
		t.Fatal("Локальная команда попала к агенту")
	}
	return output.String()
}

func TestConsoleFirstKeystrokes(t *testing.T) {
	for cmd, want := range map[string]string{"/team": "Создать задачу", "/git": "Передать проверенные ветки в чат", "/kaiten": "Выбрать карточку", "/review": "Общий Git", "/xyz": "нет такой команды"} {
		t.Run(cmd, func(t *testing.T) {
			keys := strings.Split(cmd, "")
			got := consoleKeys(t, append(keys, "\r", "\x1b", "\x04", "\x04")...)
			if !strings.Contains(got, want) || strings.Contains(got, "действия с сессиями") {
				t.Fatalf("нет %s: %s", want, got[:min(1100, len(got))])
			}
		})
	}
}

func TestConsolePasteKeepsNextEvent(t *testing.T) {
	got := consoleKeys(t, pasteBegin+"/kaiten"+pasteEnd+"\r", "\x1b", "\x04")
	if !strings.Contains(got, "Выбрать карточку") {
		t.Fatal("потерян Enter после вставки")
	}
}

func TestConsoleTeamDraftsAndAddress(t *testing.T) {
	got := consoleKeys(t, "/team\r", "\r", "Демо", "\r", "Автор", "\r", "y", "\r", "/add\r", "\r", "Тесты", "\r", "y", "\r", "только для проверки", "\t", "\r", "только автору", "\t", "\x1b[B", "\r", "\x04")
	frame := got[strings.LastIndex(got, clearFrame):]
	if !strings.Contains(got, "Кому   Автор · vm-01") || !strings.Contains(frame, "Кому   Тесты · vm-01") || !strings.Contains(frame, "› только для проверки") || strings.Contains(frame, "только автору") {
		t.Fatal(frame)
	}
}

func TestConsoleOutboxPreservesIdenticalNextDraft(t *testing.T) {
	root, vm, info := dialogFixture(t)
	d := consoleDesk{teamUI: teamUI{root: root}, panel: &dialogPanel{}}
	if err := d.switchChat(vm, sessionItem{}, true, info); err != nil {
		t.Fatal(err)
	}
	defer d.close()
	for _, key := range []string{"повтор", "\r", "повтор"} {
		if err := d.key(menuKey{key: decodeKey([]byte(key)), data: []byte(key)}); err != nil {
			t.Fatal(err)
		}
	}
	deadline := time.Now().Add(5 * time.Second)
	for d.chat.record.Turn != "" && time.Now().Before(deadline) {
		if err := d.exchange.tick(d.chat); err != nil {
			t.Fatal(err)
		}
		time.Sleep(10 * time.Millisecond)
	}
	saved, err := d.chat.load()
	frame := d.frame(80, 24)
	wire, _ := os.ReadFile(filepath.Join(root, "wire"))
	if err != nil || saved != "повтор" || !strings.Contains(frame, "восстановленный ответ") || strings.Count(frame, "› повтор") != 2 || strings.Count(string(wire), `"prompt":"повтор"`) != 1 {
		t.Fatal(err, frame, string(wire))
	}
}

func TestConsoleViewport(t *testing.T) {
	c := &inlineDialog{guest: "vm-01", fresh: true}
	c.view.input = line{}.replace("две строки\nи ещё текст")
	d := consoleDesk{chat: c, title: "Новый чат"}
	for _, size := range [][2]int{{120, 32}, {80, 24}, {44, 15}, {32, 12}, {24, 7}} {
		w, h := size[0], size[1]
		rows := strings.Split(d.frame(w, h), "\r\n")
		if len(rows) != h || !strings.Contains(rows[h-3], "ещё текст") {
			t.Fatalf("%dx%d %v", w, h, rows)
		}
		for _, row := range rows {
			if visibleWidth(row) > w {
				t.Fatalf("%d: %s", w, row)
			}
		}
	}
}

func TestConsoleCommandSelection(t *testing.T) {
	got := consoleKeys(t, "/", "\x1b[B", "\r", "\x1b", "/kai", "\t", "\r", "\x1b", "\x04")
	if !strings.Contains(got, "Передать проверенные ветки в чат") || !strings.Contains(got, "Выбрать карточку") {
		t.Fatal("не сработал выбор команды стрелками или дополнение по Tab")
	}
}

func TestConsoleTeamSendsToBothVMsOnce(t *testing.T) {
	root, vm, info := dialogFixture(t)
	t.Setenv("V2_STATE_DIR", root)
	writeVM(t, root, "vm-02", "2 4096 12\n", "")
	if err := os.WriteFile(filepath.Join(root, "v2", "manage.sh"), []byte(`echo '{"api":1,"state":"no-history","history":[]}'`), 0700); err != nil {
		t.Fatal(err)
	}
	typeMenu(t, "\r", "Демо", "\r", "Автор", "\r", "y", "\r", "\x1b[B", "\r", "Тесты", "\r", "y", "\r", "\x1b[B", "\x1b[B", "\r", "y", "\r")
	d := consoleDesk{teamUI: teamUI{root: root, feed: newKeyFeed(byteKeys), console: streams{output: io.Discard}, store: orchestratorStore{dir: filepath.Join(root, ".discussions")}}, panel: &dialogPanel{}}
	if err := d.switchChat(vm, sessionItem{}, true, info); err != nil {
		t.Fatal(err)
	}
	defer d.close()
	for _, key := range []string{"/team", "\r", "/add", "\r", "/to", "\r", "проверка", "\r", "второй текст"} {
		if err := d.key(menuKey{key: decodeKey([]byte(key)), data: []byte(key)}); err != nil {
			t.Fatal(err)
		}
	}
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) && (d.team.busy() || len(d.team.screen.active()) > 0) {
		if err := d.team.tick(&d); err != nil {
			t.Fatal(err)
		}
		time.Sleep(10 * time.Millisecond)
	}
	frame := d.frame(90, 30)
	wire, err := os.ReadFile(filepath.Join(root, "wire"))
	if err != nil || strings.Count(frame, "восстановленный ответ") != 2 || !strings.Contains(frame, "› второй текст") || !strings.Contains(frame, "Кому   Все участники") || strings.Count(string(wire), `"prompt":"проверка"`) != 2 || strings.Contains(string(wire), "второй текст") {
		t.Fatal(frame, string(wire), err)
	}
	for _, member := range d.team.screen.room.Members {
		if strings.Count(string(wire), member.Conversation) != 2 {
			t.Fatal(member.VM, string(wire))
		}
	}
}
