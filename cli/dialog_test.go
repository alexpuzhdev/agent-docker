package main

import (
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func dialogFixture(t *testing.T) (string, VM, os.FileInfo) {
	t.Helper()
	root := t.TempDir()
	if err := os.Mkdir(filepath.Join(root, "v2"), 0700); err != nil {
		t.Fatal(err)
	}
	vm := VM{Name: "vm-01", Dir: filepath.Join(root, "vm-01")}
	if err := os.Mkdir(vm.Dir, 0700); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(vm.Dir)
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", root+":"+os.Getenv("PATH"))
	const bridge = `#!/bin/bash
case "$5" in
 v2.host.tracker)
 case "$6" in
 catalog) echo '["task-a","task-b"]';;
 binding) test ! -f denied || exit 1; printf '{"id":"%s","status":"ready","title":"Только на хосте","binding":"%064d"}\n' "$8" 1;;
 esac;;
 taskd.dialog)
 cd ..
 read -r message || :
 printf '%s\n' "$message" >> wire
 case "$message" in
 *'"action":"history"'*) echo '{"messages":[{"role":"assistant","text":"прошлый ответ"}]}';;
 *'"action":"status"'*) echo '{"state":"done","text":"восстановленный ответ"}';;
 *'"action":"allow"'*) echo '{"state":"done","text":"разрешено"}';;
 *'"prompt":"инструмент"'*) echo '{"state":"permission","text":"Read fixture","ticket":"11111111111111111111111111111111"}';;
 *) echo '{"state":"unknown","reason":"ответ потерян"}';;
 esac;;
 *) exit 3;;
esac
`
	if err = os.WriteFile(filepath.Join(root, "python3"), []byte(bridge), 0700); err != nil {
		t.Fatal(err)
	}
	return root, vm, info
}

func dialogKeys(t *testing.T, root string, vm VM, info os.FileInfo, id string, fresh bool, keys ...string) string {
	t.Helper()
	item := sessionItem{conversation: &Conversation{ID: id, Dir: "/home/agent"}}
	if fresh {
		item = sessionItem{labelID: id}
	}
	output := &lockedBuffer{}
	typeMenu(t, keys...)
	_, err := editDialog(root, vm, item, newKeyFeed(byteKeys), streams{output: output, errors: io.Discard}, info, fresh)
	if err != nil {
		t.Fatal(err)
	}
	return output.String()
}

func TestDialogRecoverWithoutSecondSend(t *testing.T) {
	root, vm, info := dialogFixture(t)
	id, err := newDialogID(vm.Dir, info)
	if err != nil {
		t.Fatal(err)
	}
	got := dialogKeys(t, root, vm, info, id, true, "сообщение", "\x13", "\x13", "\x1b")
	if !strings.Contains(got, "ответ потерян") {
		t.Fatalf("нет состояния доставки: %s", got)
	}
	again, err := newDialogID(vm.Dir, info)
	if err != nil || again != id {
		t.Fatal("не восстановлен черновик")
	}
	got = dialogKeys(t, root, vm, info, id, true, "\x1b")
	if !strings.Contains(got, "восстановленный ответ") {
		t.Fatalf("нет ответа: %s", got)
	}
	data, err := os.ReadFile(filepath.Join(root, "wire"))
	lines := strings.Split(strings.TrimSpace(string(data)), "\n")
	if err != nil || len(lines) != 2 {
		t.Fatalf("повторная отправка: %s", data)
	}
	var first, second dialogRequest
	if json.Unmarshal([]byte(lines[0]), &first) != nil || json.Unmarshal([]byte(lines[1]), &second) != nil || first.Action != "new" || first.Prompt != "сообщение" || second.Prompt != "" || second.Action != "status" || first.Turn != second.Turn || first.Turn == "" || second.Conversation != id {
		t.Fatalf("неверный адрес или повтор: %s", data)
	}
	other, err := newDialogID(vm.Dir, info)
	if err != nil || other == id {
		t.Fatal("новый чат получил прежний ID")
	}
}

func TestDialogKaitenBindingStaysLocal(t *testing.T) {
	root, vm, info := dialogFixture(t)
	id, err := newDialogID(vm.Dir, info)
	if err != nil {
		t.Fatal(err)
	}
	const down = "\x1b[B"
	run := func(keys ...string) string { return dialogKeys(t, root, vm, info, id, true, keys...) }
	got := run("/kaiten", "\r", "\r", "\r", down, "\r", "\x1b")
	if !strings.Contains(got, "Прикреплена task-a") {
		t.Fatal(got)
	}
	if !strings.Contains(run("\x1b"), "task-a") {
		t.Fatal("нет привязки после повторного входа")
	}
	if strings.Contains(dialogKeys(t, root, vm, info, firstAudit, true, "\x1b"), "task-a") {
		t.Fatal("карточка другого диалога")
	}
	if err = os.WriteFile(filepath.Join(root, "denied"), nil, 0600); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(run("\x0b", "\r", down, "\r", "\x1b"), "недоступна") {
		t.Fatal("недоступная привязка показана как действующая")
	}
	if err = os.Remove(filepath.Join(root, "denied")); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(run("\x1b"), "task-a") {
		t.Fatal("ошибка чтения затёрла привязку")
	}
	got = run("\x0b", "\r", down, "\r", down, "\r", "\x1b")
	if !strings.Contains(got, "Прикреплена task-b") {
		t.Fatal(got)
	}
	if _, err = os.Stat(filepath.Join(root, "wire")); !os.IsNotExist(err) {
		t.Fatal("в гостя переданы данные при привязке")
	}
	file := filepath.Join(vm.Dir, "draft-claude-"+id+".json")
	data, err := os.ReadFile(file)
	stat, statErr := os.Stat(file)
	if err != nil || statErr != nil || stat.Mode().Perm() != 0600 || strings.Contains(string(data), "Только на хосте") {
		t.Fatal("небезопасное хранение привязки")
	}
	got = run("вопрос", "\x13", "\x1b")
	wire, err := os.ReadFile(filepath.Join(root, "wire"))
	if err != nil || !strings.Contains(string(wire), "вопрос") || strings.Contains(string(wire), "task-b") || strings.Contains(string(wire), "Только на хосте") {
		t.Fatal("карточка попала в канал или нет доставки")
	}
	run("\x0b", down, "\r", "\x1b")
	if strings.Contains(run("\x1b"), "task-b") {
		t.Fatal("после открепления карточка осталась")
	}
}

func TestDialogPermissionRequiresExplicitDecision(t *testing.T) {
	root, vm, info := dialogFixture(t)
	got := dialogKeys(t, root, vm, info, firstAudit, false, "инструмент", "\x13", "\x10", "y", "\r", "\x10", "y", "\x1b[B", "\r", "\x1b")
	data, _ := os.ReadFile(filepath.Join(root, "wire"))
	if !strings.Contains(got, "прошлый ответ") || !strings.Contains(got, "Read fixture") || !strings.Contains(got, "разрешено") || strings.Count(string(data), `"action":"allow"`) != 1 || !strings.Contains(string(data), `"ticket":"11111111111111111111111111111111"`) {
		t.Fatalf("неверное подтверждение: %s\n%s", data, got)
	}
}

func TestDialogWriterExclusive(t *testing.T) {
	root, vm, info := dialogFixture(t)
	chat := inlineDialog{dialogDraft: dialogDraft{vm.Dir, info, firstAudit}}
	lock, err := chat.open()
	if err != nil {
		t.Fatal(err)
	}
	defer lock.Close()
	got, err := editDialog(root, vm, sessionItem{labelID: firstAudit}, newKeyFeed(byteKeys), streams{output: io.Discard}, info, false)
	if err != nil || !strings.Contains(got, "другом окне") {
		t.Fatal(got, err)
	}
}

func TestDialogRunningTurnMatchesHistory(t *testing.T) {
	vm := VM{History: &History{Entries: []Conversation{{ID: firstAudit, Dir: "/home/agent", Status: conversationFinished}}}, Live: &Live{State: liveLive, Sessions: []LiveSession{{Name: "chat-" + firstAudit}}}}
	items := sessionItems(vm)
	if len(items) != 1 || items[0].itemID() != firstAudit || items[0].live == nil || items[0].conversation == nil {
		t.Fatalf("активный ход отделён от истории: %+v", items)
	}
}

func TestDialogEditorPasteCRLFDraft(t *testing.T) {
	root, vm, info := dialogFixture(t)
	id, err := newDialogID(vm.Dir, info)
	if err != nil {
		t.Fatalf("не удалось создать id: %v", err)
	}
	wire := filepath.Join(root, "wire")
	dialogKeys(t, root, vm, info, id, true, "\x1b[200~Первая строка\r\n漢字", "テスト\r\nтретья\x1b[201~", "\x1b")
	if _, err := os.Stat(wire); !os.IsNotExist(err) {
		t.Fatalf("wire появился до отправки: %v", err)
	}
	dialogKeys(t, root, vm, info, id, true, "\r", "\x1b")
	data, err := os.ReadFile(wire)
	if err != nil {
		t.Fatalf("wire не прочитан: %v", err)
	}
	lines := strings.Split(strings.TrimSpace(string(data)), "\n")
	if len(lines) != 1 {
		t.Fatalf("ожидался один запрос, получено %d", len(lines))
	}
	var req dialogRequest
	if err := json.Unmarshal([]byte(lines[0]), &req); err != nil {
		t.Fatalf("запрос не разобран: %v", err)
	}
	if want := "Первая строка\n漢字テスト\nтретья"; req.Action != "new" || req.Prompt != want {
		t.Fatalf("запрос %+v, ожидалось new %q", req, want)
	}
}

func TestDialogEditorCursorKeys(t *testing.T) {
	root, vm, info := dialogFixture(t)
	id, err := newDialogID(vm.Dir, info)
	if err != nil {
		t.Fatalf("не удалось создать id: %v", err)
	}
	dialogKeys(t, root, vm, info, id, true, "Привет мир", "\x1b[H", "\x1b[3~", "п", "\x1b[F", "漢字", "\x1b[D", "\x7f", "\r", "\x1b")
	data, err := os.ReadFile(filepath.Join(root, "wire"))
	if err != nil {
		t.Fatalf("wire не прочитан: %v", err)
	}
	var req dialogRequest
	if err := json.Unmarshal([]byte(strings.TrimSpace(string(data))), &req); err != nil {
		t.Fatalf("ожидался один разборный запрос: %v", err)
	}
	if want := "привет мир字"; req.Action != "new" || req.Prompt != want {
		t.Fatalf("запрос %+v, ожидалось new %q", req, want)
	}
}

func TestDialogEditorHistoryAndFilter(t *testing.T) {
	root, vm, info := dialogFixture(t)
	chat := inlineDialog{dialogDraft: dialogDraft{vm.Dir, info, firstAudit}, root: root, guest: vm.Name}
	chat.messages = []dialogMessage{{Role: "user", Text: "первый"}, {Role: "assistant", Text: "второй"}, {Role: "user", Text: "третий"}}
	chat.view.input = line{}.replace("черновик")
	chat.recallHistory()
	for _, step := range []struct{ key, want string }{{"\x1b[A", "третий"}, {"\x1b[A", "первый"}, {"\x1b[B", "третий"}, {"\x1b[B", "черновик"}} {
		if err := chat.edit(menuKey{data: []byte(step.key)}, nil); err != nil || chat.view.input.text() != step.want {
			t.Fatal(step, err, chat.view.input.text())
		}
	}
	chat.view.input = chat.view.input.replace("/search ВТОР")
	if err := chat.command(nil, streams{}); err != nil {
		t.Fatal(err)
	}
	frame := chat.frame(40, 12)
	if strings.Contains(frame, "первый") || !strings.Contains(frame, "второй") {
		t.Fatal(frame)
	}
	chat.handle(menuKey{key: keyEscape}, nil, streams{})
	chat.handle(menuKey{key: keyTab}, nil, streams{})
	if !strings.Contains(chat.frame(80, 24), "Диалог "+firstAudit) {
		t.Fatal("нет деталей")
	}
}

func TestDialogStreamRetainsNextDraft(t *testing.T) {
	_, vm, info := dialogFixture(t)
	chat := inlineDialog{dialogDraft: dialogDraft{vm.Dir, info, firstAudit}, guest: vm.Name, record: dialogRecord{Mode: "resume", Turn: strings.Repeat("a", 32), Digest: digestPrompt("повтор")}}
	chat.view.input = line{}.replace("повтор")
	for _, text := range []string{"Начало", "Начало продолжение"} {
		if err := chat.accept(dialogReply{State: "running", Text: text}); err != nil {
			t.Fatal(err)
		}
		for _, size := range [][2]int{{40, 12}, {80, 24}, {120, 36}, {160, 50}} {
			frame := chat.frame(size[0], size[1])
			if !strings.Contains(frame, text+"▍") || strings.Count(frame, "Начало") != 1 || strings.Count(frame, "\r\n") != size[1]-1 {
				t.Fatal(frame)
			}
		}
		if chat.view.input.text() == "" {
			if err := chat.updateInput(chat.view.input.replace("повтор")); err != nil {
				t.Fatal(err)
			}
		}
	}
	if err := chat.accept(dialogReply{State: "done", Text: "Начало и конец"}); err != nil {
		t.Fatal(err)
	}
	draft, err := chat.load()
	frame := chat.frame(80, 24)
	if err != nil || draft != "повтор" || strings.Count(frame, "Начало") != 1 || strings.Contains(frame, "продолжение") {
		t.Fatal(err, frame, draft)
	}
}

func TestDialogResumePreservesIdenticalDraft(t *testing.T) {
	root, vm, info := dialogFixture(t)
	id, err := newDialogID(vm.Dir, info)
	if err != nil {
		t.Fatal(err)
	}
	dialogKeys(t, root, vm, info, id, true, "инструмент", "\r", "инструмент", "\x1b")
	dialogKeys(t, root, vm, info, id, true, "\x1b")
	draft, err := (dialogDraft{vm.Dir, info, id}).load()
	if err != nil || draft != "инструмент" {
		t.Fatalf("потерян повторный черновик после восстановления ответа, получено %q, ошибка %v", draft, err)
	}
}
