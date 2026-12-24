package main

import (
	"bufio"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestHistoryPagesResumeByID(t *testing.T) {
	root := twoAudits(t)
	token := "0000000001764000050:" + firstAudit
	first := historyFixture(conversationJSON(firstAudit, conversationFinished, "", "Аудит", 1764000050))
	last := historyFixture(conversationJSON(secondAudit, conversationFinished, "", "Аудит", 1764000010))
	fakeHistory(t, root, strings.Replace(first, "{", `{"cursor":"","nextCursor":"`+token+`","truncated":1,`, 1))
	path := filepath.Join(root, manageScript)
	script, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	extra := "if [[ $1 == vm-sessions-history && $HISTORY_CURSOR == " + token + " ]]; then echo '" + strings.Replace(last, "{", `{"cursor":"`+token+`",`, 1) + "'; exit; fi\n"
	if err = os.WriteFile(path, append([]byte(extra), script...), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("HISTORY_CURSOR", "untrusted")
	choice, screen := screenChoice(t, root, "\x1b[C", "\x1b[B", "\r")
	if choice.conversation != secondAudit || !strings.Contains(screen, "Страница 2") {
		t.Fatalf("нет следующей страницы: %+v\n%s", choice, screen)
	}
	choice, _ = screenChoice(t, root, "\x1b[C", "\x1b[D", "\x1b[B", "\r")
	if choice.conversation != firstAudit {
		t.Fatalf("возврат на первую страницу открыл %+v", choice)
	}
}

func TestWorkspaceDraftsStayWithGuestAndConversation(t *testing.T) {
	root := twoAudits(t)
	state := stateRoot(root)
	writeVM(t, state, "vm-02", "2 4096 12\n", "")
	fakeDocker(t, "стенд", "vm-01", "Up 1 minute\nстенд-vm-02\tvm\tUp 1 minute")
	run := func(keys ...string) string {
		t.Helper()
		typeMenu(t, keys...)
		output := &lockedBuffer{}
		console := streams{input: bufio.NewReader(strings.NewReader("")), output: output, errors: io.Discard}
		screen := &fakeTerminal{}
		if code := menuLoop(root, console, screen); code != 0 || len(screen.targets) > 0 {
			t.Fatalf("запущена команда при выборе чата: %d %v", code, screen.targets)
		}
		return output.String()
	}
	down := "\x1b[B"
	first := run("/", "chats\r", down, "\r", "первый", "\x1b", "\t", down, "\r", "второй", "\x1b", "\x1b")
	if !strings.Contains(first, "vm-02") || !strings.Contains(first, "Черновик сохранён") {
		t.Fatalf("вторая ВМ не выбрана:\n%s", first)
	}
	for _, test := range []struct {
		keys        []string
		want, avoid string
	}{
		{[]string{"\t", down, "\r"}, "первый", "второй"},
		{[]string{"\t", "\t", down, "\r"}, "второй", "первый"},
		{[]string{"\t", down, down, "\r", "третий"}, "третий", "первый"},
	} {
		got := run(test.keys...)
		frame := got[strings.LastIndex(got, clearFrame):]
		if !strings.Contains(frame, test.want) || strings.Contains(frame, test.avoid) {
			t.Fatalf("перепутан черновик %q:\n%s", test.want, frame)
		}
	}
}

func TestWorkspaceReturnsToExactConversationAfterTab(t *testing.T) {
	root := twoAudits(t)
	writeVM(t, stateRoot(root), "vm-02", "2 4096 12\n", "")
	fakeDocker(t, "стенд", "vm-01", "Up 1 minute\nстенд-vm-02\tvm\tUp 1 minute")
	typeMenu(t, "\x1b[B", "\x1b[B", "\t", "\t", "\x0f")
	console := streams{output: io.Discard, errors: io.Discard}
	panel := dialogPanel{guest: "vm-01", names: []string{"vm-01", "vm-02"}}
	chosen, err := panel.run(root, console, console)
	if err != nil || panel.guest != "vm-01" || chosen.conversation != secondAudit {
		t.Fatalf("после возврата выбрано %s %+v, ошибка %v", panel.guest, chosen, err)
	}
}

func TestWorkspaceRefusesDraftForReplacedGuest(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "vm-01")
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	original, err := os.Stat(dir)
	if err != nil {
		t.Fatal(err)
	}
	before := dialogDraft{dir, original, firstAudit}
	if err = before.save("до замены"); err != nil {
		t.Fatal(err)
	}
	if err = os.Rename(dir, dir+"-previous"); err != nil {
		t.Fatal(err)
	}
	if err = os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	if err = before.save("устаревшая запись"); err == nil {
		t.Fatal("черновик попал в новую ВМ")
	}
	replacement, err := os.Stat(dir)
	if err != nil {
		t.Fatal(err)
	}
	after := dialogDraft{dir, replacement, firstAudit}
	if value, err := after.load(); err != nil || value != "" {
		t.Fatalf("чужой черновик %q, ошибка %v", value, err)
	}
}

func TestWorkspaceRejectsRepeatedHistoryPage(t *testing.T) {
	root := twoAudits(t)
	token := "0000000001764000050:" + firstAudit
	first := historyFixture(conversationJSON(firstAudit, conversationFinished, "", "Аудит", 1764000050))
	fakeHistory(t, root, strings.Replace(first, "{", `{"cursor":"","nextCursor":"`+token+`","truncated":1,`, 1))
	choice, frame := screenChoice(t, root, "\x1b[C", "\x1b[B", "\r")
	if choice.conversation != "" || !strings.Contains(frame, "не подтвердил страницу") {
		t.Fatalf("устаревшая служба вернула другой диалог: %+v\n%s", choice, frame)
	}
}

func TestWorkspaceAgentAndLaunch(t *testing.T) {
	root := twoAudits(t)
	console := streams{output: io.Discard, errors: io.Discard}
	for _, tc := range []struct {
		keys   []string
		host   bool
		target string
	}{
		{[]string{"\x01", "\x1b[B", "\r"}, true, ""},
		{[]string{"\x01", "\r", "\x0f", "\x1b"}, false, ""},
		{[]string{"\x0e", "\x1b[B", "\r", "\r"}, false, "vm-session-new"},
	} {
		typeMenu(t, tc.keys...)
		panel := dialogPanel{guest: "vm-01", names: []string{"vm-01"}}
		choice, err := panel.run(root, console, console)
		if err != nil || panel.orchestrator != tc.host || choice.target != tc.target {
			t.Fatalf("выбор %q: %+v %+v %v", tc.keys, panel, choice, err)
		}
	}
}
