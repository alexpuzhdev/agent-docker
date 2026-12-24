package main

import (
	"io"
	"strings"
	"testing"
)

func TestHomeShowsActionsAndFits(t *testing.T) {
	vm := VM{Name: "vm-05", StatusKnown: true, GuestStatus: "Up 2 minutes", Dir: t.TempDir()}
	panel := dialogPanel{guest: vm.Name, names: []string{"vm-01", "vm-05"}}
	for _, size := range [][2]int{{120, 32}, {80, 24}, {44, 15}, {32, 12}, {24, 7}} {
		width, height := size[0], size[1]
		frame := panel.frame(vm, 0, "", width, height)
		rows := strings.Split(frame, "\r\n")
		if len(rows) > height {
			t.Fatalf("выход за высоту %d: %s", height, frame)
		}
		for _, row := range rows {
			if visibleWidth(row) > width {
				t.Fatal(row)
			}
		}
		if height >= 12 {
			for _, hint := range []string{"vm-05", "/git", "/team", "/review", "/kaiten", "Ctrl+N", "Esc"} {
				if !strings.Contains(frame, hint) {
					t.Fatalf("нет %s: %s", hint, frame)
				}
			}
		}
	}
}

func TestHomeActionOpensKaitenAndKeepsDraft(t *testing.T) {
	root, vm, info := dialogFixture(t)
	got := dialogKeys(t, root, vm, info, firstAudit, true, "черновик", "\x14", "\x1b[B", "\x1b[B", "\x1b[B", "\r", "\x1b", "\x1b")
	if !strings.Contains(got, "Выбрать карточку") || !strings.Contains(got[strings.LastIndex(got, clearFrame):], "черновик") {
		t.Fatal(got)
	}
}

func TestHomeDirectActionOnSelectedChat(t *testing.T) {
	root := twoAudits(t)
	typeMenu(t, "\x1b[B", "\x14", "\x1b[B", "\x1b[B", "\x1b[B", "\r", "\x1b", "\x1b", "\x1b")
	output := &lockedBuffer{}
	console := streams{output: output, errors: io.Discard}
	panel := dialogPanel{guest: "vm-01", names: []string{"vm-01"}}
	choice, err := panel.run(root, console, console)
	if err != nil || choice.target != "" || !strings.Contains(output.String(), "Kaiten · vm-01 · "+shortID(firstAudit)) {
		t.Fatal(choice, err, output.String())
	}
}

func TestHomeStartsWithRunningGuestAndEscShowsVMs(t *testing.T) {
	root := twoAudits(t)
	writeVM(t, stateRoot(root), "vm-02", "2 4096 12\n", "")
	fakeDocker(t, "стенд", "vm-02", "Up 1 minute")
	typeMenu(t, "\x1b", "\x04")
	output := &lockedBuffer{}
	terminal := &fakeTerminal{}
	if startMenu(root, streams{output: output, errors: io.Discard}, terminal, true) != 0 || len(terminal.targets) > 0 {
		t.Fatal(terminal.targets)
	}
	shown := output.String()
	if !strings.Contains(shown, "Чаты · vm-02") || !strings.Contains(shown[strings.LastIndex(shown, clearFrame):], "Tab чаты") {
		t.Fatal(shown)
	}
}

func TestHomeWithoutGuestOffersSetup(t *testing.T) {
	root := t.TempDir()
	t.Setenv("V2_STATE_DIR", root)
	typeMenu(t, "\x04")
	output := &lockedBuffer{}
	terminal := &fakeTerminal{}
	if startMenu(root, streams{output: output, errors: io.Discard}, terminal, true) != 0 || len(terminal.targets) > 0 || !strings.Contains(output.String(), "/new") {
		t.Fatal(output.String())
	}
}
