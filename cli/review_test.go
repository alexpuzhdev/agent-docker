package main

import (
	"strings"
	"testing"
)

// Неизвестная живость разговора — не повод продолжать: пустой список tmux не
// исключает разговор, идущий вне tmux Atrice.
func TestUnknownStatusIsNeverResumed(t *testing.T) {
	root, _ := runningGuest(t, liveFixture(liveEmpty, ""))
	fakeDirect(t, root, directReady)
	fakeHistory(t, root, `{"api":1,"state":"history","liveKnown":false,"history":[`+
		conversationJSON(firstAudit, conversationUnknown, "", "", 5)+`]}`)
	choice, screen := screenChoice(t, root, "\r")
	if choice.target != "" || !strings.Contains(screen, "дубль исключить нельзя") {
		t.Fatalf("выбрано %+v:\n%s", choice, screen)
	}
}

// Неполный список назван неполным, а не выдан за всю историю.
func TestTruncatedHistoryIsShown(t *testing.T) {
	report, err := parseHistory([]byte(`{"api":1,"state":"history","liveKnown":true,"truncated":7,"history":[` +
		conversationJSON(firstAudit, conversationFinished, "", "", 5) + `]}` + "\n"))
	if err != nil {
		t.Fatal(err)
	}
	line := historyLine(VM{History: report})
	if !strings.Contains(line, "показаны не все: ещё 7") {
		t.Fatalf("строка истории: %q", line)
	}
}

// Путь длиннее предела протокола отбрасывается и считается пропущенным.
func TestHistoryPathLimitMatchesProtocol(t *testing.T) {
	long := `{"id":"` + secondAudit + `","cwd":"/` + strings.Repeat("d", pathLimit) +
		`","updated":1,"status":"finished"}`
	report, err := parseHistory([]byte(historyFixture(long) + "\n"))
	if err != nil || len(report.Entries) != 0 || report.Skipped != 1 {
		t.Fatalf("длинный путь: %+v %v", report, err)
	}
}

// Сессия создана с именем и закрыта до первого опроса: живой её список не
// видел, но имя находится по точному идентификатору.
func TestNameSurvivesCloseBeforeFirstPoll(t *testing.T) {
	root, _ := runningGuest(t, liveFixture(liveEmpty, ""))
	fakeDirect(t, root, directReady)
	writeSessionLabel(vmDir(t), firstAudit, &sessionLabel{Name: "Аудит Git-шлюза", Origin: labelCreated,
		Session: "claude-0123456789abcdef"})
	fakeHistory(t, root, historyFixture(conversationJSON(firstAudit, conversationFinished, "", "", 5)))
	_, screen := namedChoice(t, root, []string{"\x1b"})
	if !strings.Contains(screen, "«Аудит Git-шлюза» (имя при создании) · завершена") {
		t.Fatalf("имя потерялось:\n%s", screen)
	}
}

// Предел пути считается в байтах UTF-8: 600 кириллических символов — 1200
// байт, такой путь в resume не передать.
func TestHistoryPathLimitCountsBytes(t *testing.T) {
	report, err := parseHistory([]byte(historyFixture(
		`{"id":"`+firstAudit+`","cwd":"/`+strings.Repeat("ж", 600)+`","updated":1,"status":"finished"}`,
		`{"id":"`+secondAudit+`","cwd":"/`+strings.Repeat("ж", 500)+`","updated":1,"status":"finished"}`) + "\n"))
	if err != nil || len(report.Entries) != 1 || report.Entries[0].ID != secondAudit || report.Skipped != 1 {
		t.Fatalf("предел в байтах: %+v %v", report, err)
	}
}
