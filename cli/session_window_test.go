package main

import (
	"fmt"
	"strings"
	"testing"
	"time"
)

// manySessions — n живых сессий task-01 … task-NN в порядке канала.
func manySessions(count int) []LiveSession {
	sessions := make([]LiveSession, count)
	for index := range sessions {
		sessions[index] = LiveSession{Name: fmt.Sprintf("task-%02d", index+1), Created: 1764000000,
			Command: "claude"}
	}
	return sessions
}

// sessionRowsShown — видимый текст строк таблицы сессий в кадре и выбранные
// из них, вместе с исходной строкой выбранной: её проверяют на акцент.
func sessionRowsShown(frame string) (shown, selected, raw []string) {
	for _, line := range strings.Split(frame, "\r\n") {
		visible := stripEscapes(line)
		if !strings.Contains(visible, "task-") {
			continue
		}
		shown = append(shown, visible)
		if strings.HasPrefix(visible, "> ") {
			selected = append(selected, visible)
			raw = append(raw, line)
		}
	}
	return shown, selected, raw
}

// Окно списка сессий: не больше 10 строк, в низком окне меньше; выбранная
// строка всегда видна, её маркер «>» и имя в акценте, без фона; до любой
// сессии можно дойти, а строка под окном называет видимые номера.
func TestSessionWindowFollowsCursor(t *testing.T) {
	withColors(t)
	vm := VM{Name: "vm-02", StatusKnown: true, GuestStatus: "Up 1 hour", Resources: &Resources{2, 4096, 12},
		Proxy: true, Live: &Live{State: liveLive, Sessions: manySessions(15)}}
	now := time.Unix(1764003600, 0).UTC()
	// limit — сколько строк сессий допустимо: 10, а в низком окне меньше.
	for _, size := range []struct{ width, height, limit int }{{80, 40, 10}, {30, 40, 10}, {80, 18, 9}} {
		reached := map[string]bool{}
		for cursor := 0; cursor < 15; cursor++ {
			frame := renderSessions(vm, cursor, "", size.width, size.height, now)
			shown, selected, raw := sessionRowsShown(frame)
			name := fmt.Sprintf("task-%02d", cursor+1)
			if len(shown) > size.limit || len(shown) == 0 {
				t.Fatalf("%+v, курсор %d: видно %d строк сессий", size, cursor, len(shown))
			}
			if len(selected) != 1 || !strings.HasPrefix(selected[0], "> ") || !strings.Contains(selected[0], name) {
				t.Fatalf("%+v, курсор %d: подсвечено %q", size, cursor, selected)
			}
			if lines := strings.Split(frame, "\r\n"); len(lines) > size.height {
				t.Fatalf("%+v: кадр из %d строк", size, len(lines))
			}
			if !strings.HasPrefix(raw[0], accentText("> ")) || !strings.Contains(raw[0], colors.accent(name)) ||
				strings.Contains(frame, "\x1b[48;") {
				t.Fatalf("%+v, курсор %d: выбранная строка оформлена неверно: %q", size, cursor, raw[0])
			}
			if !strings.Contains(frame, " из 15") {
				t.Fatalf("%+v: нет строки с номерами видимых сессий:\n%s", size, stripEscapes(frame))
			}
			for _, row := range shown {
				reached[strings.Fields(strings.TrimPrefix(row, "> "))[1]] = true
			}
		}
		if len(reached) != 15 {
			t.Fatalf("%+v: показаны не все сессии: %v", size, reached)
		}
	}
	// Десять сессий и меньше видны целиком, без строки номеров.
	vm.Live.Sessions = manySessions(10)
	if frame := renderSessions(vm, 9, "", 80, 40, now); strings.Contains(frame, " из 10") {
		t.Fatalf("при 10 сессиях окно не нужно:\n%s", stripEscapes(frame))
	} else if shown, _, _ := sessionRowsShown(frame); len(shown) != 10 {
		t.Fatalf("видно %d из 10", len(shown))
	}
}

// Проход по 15 сессиям через границы окна вниз до конца и вверх до начала:
// каждый кадр показывает не больше 10 строк и подсвечивает выбранную, а
// Enter подключает ровно к выбранной сессии, а не к той, что видна первой.
func TestSessionWindowEnterActsOnSelected(t *testing.T) {
	withColors(t)
	report := make([]string, 15)
	for index, session := range manySessions(15) {
		report[index] = `{"name":"` + session.Name + `","created":1764000000,"attached":false,"command":"claude"}`
	}
	root, _ := runningGuest(t, liveFixture(liveLive, strings.Join(report, ",")))
	keys := append(repeatKey("\x1b[B", 16), repeatKey("\x1b[A", 16)...)
	keys = append(append(keys, repeatKey("\x1b[B", 11)...), "\r")
	choice, screen := namedChoice(t, root, keys)
	expected := sessionChoice{target: "vm-session-open", session: "task-12"}
	if choice != expected {
		t.Fatalf("Enter выбрал %+v, ожидалось %+v", choice, expected)
	}
	var visited []string
	for _, frame := range strings.Split(screen, clearFrame) {
		shown, selected, _ := sessionRowsShown(frame)
		if len(shown) > sessionWindowLimit {
			t.Fatalf("в кадре %d строк сессий:\n%s", len(shown), stripEscapes(frame))
		}
		if len(selected) > 1 {
			t.Fatalf("подсвечено несколько строк: %q", selected)
		}
		if len(selected) == 1 {
			visited = append(visited, strings.Fields(strings.TrimPrefix(selected[0], "> "))[1])
		}
	}
	seen := map[string]bool{}
	for _, name := range visited {
		seen[name] = true
	}
	if len(seen) != 15 || visited[0] != "task-01" || visited[len(visited)-1] != "task-12" {
		t.Fatalf("курсор прошёл %v", visited)
	}
}
