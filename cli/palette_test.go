package main

import (
	"strings"
	"testing"
	"time"
	"unicode/utf8"
)

// press подаёт строке команд нажатия по одному и возвращает последнюю
// запрошенную команду.
func press(t *testing.T, prompt commandPrompt, names []string, keys ...string) (commandPrompt, *commandRequest) {
	t.Helper()
	var request *commandRequest
	for _, key := range keys {
		prompt, request = prompt.apply([]byte(key), names)
	}
	return prompt, request
}

// Строка команд как в Claude Code: слеш открывает подсказки, начало имени
// сужает их, Enter выполняет подсвеченную. Настройка доступна без букв.
func TestCommandPromptRunsHighlightedCommand(t *testing.T) {
	names := []string{"vm-01", "vm-02"}
	cases := []struct {
		name    string
		keys    []string
		command string
		args    []string
	}{
		{"первая подсказка — /settings", []string{"\r"}, "/settings", nil},
		{"начало имени и подсвеченная", []string{"s", "\r"}, "/settings", nil},
		{"стрелка выбирает следующую", []string{"\x1b[B", "\r"}, "/sessions", nil},
		{"SS3-стрелка тоже", []string{"\x1bOB", "\x1bOB", "\r"}, "/shell", nil},
		{"стрелка вверх не уходит за край", []string{"\x1b[A", "\r"}, "/settings", nil},
		{"Tab дописывает команду и ВМ", []string{"s", "e", "\t", "v", "m", "-", "0", "1", "\r"}, "/settings", []string{"vm-01"}},
		{"русская раскладка", []string{"ы", "у", "е", "\r"}, "/settings", nil},
		// Прежние имена скрыты из подсказок, но набранные целиком работают.
		{"прежнее /git", []string{"g", "i", "t", "\r"}, "/git", nil},
		{"прежнее /vm по LF", []string{"v", "m", "\n"}, "/vm", nil},
		{"прежнее /proxy с ВМ", []string{"p", "r", "o", "x", "y", " ", "v", "m", "-", "0", "2", "\r"}, "/proxy", []string{"vm-02"}},
		{"прежнее /git в русской раскладке", []string{"п", "ш", "е", "\r"}, "/git", nil},
		{"вставка целиком", []string{"vm vm-01\r"}, "/vm", []string{"vm-01"}},
	}
	for _, test := range cases {
		t.Run(test.name, func(t *testing.T) {
			prompt := commandPrompt{}.opened()
			prompt, request := press(t, prompt, names, test.keys...)
			if request == nil || request.problem != "" {
				t.Fatalf("команда не выполнена: %+v", request)
			}
			if request.command.name != test.command || strings.Join(request.args, " ") != strings.Join(test.args, " ") {
				t.Fatalf("выполнена %s %v, ожидалась %s %v", request.command.name, request.args, test.command, test.args)
			}
			if prompt.open {
				t.Fatal("после выполнения строка должна закрыться")
			}
		})
	}
}

// Ошибки показываются на месте, а строка остаётся открытой для исправления.
func TestCommandPromptExplainsMistakes(t *testing.T) {
	prompt, request := press(t, commandPrompt{}.opened(), nil, "x", "y", "z", "\r")
	if request == nil || !strings.Contains(request.problem, "нет команды /xyz") || !prompt.open {
		t.Fatalf("неизвестная команда: %+v, открыта %v", request, prompt.open)
	}
	prompt, request = press(t, commandPrompt{}.opened(), nil, "h", "e", "l", "p", " ", "x", "\r")
	if request == nil || !strings.Contains(request.problem, "не принимает аргументы") || !prompt.open {
		t.Fatalf("лишний аргумент: %+v", request)
	}
	_, request = press(t, commandPrompt{}.opened(), nil, "git a b\r")
	if request == nil || !strings.Contains(request.problem, "одно имя ВМ") {
		t.Fatalf("два аргумента: %+v", request)
	}
}

// Esc, Ctrl+C, Ctrl+D и стёртый слеш закрывают строку и ничего не выполняют.
func TestCommandPromptCloses(t *testing.T) {
	for _, keys := range [][]string{{"\x1b"}, {"\x03"}, {"\x04"}, {"\x7f"}, {"g", "\x7f", "\x7f"}} {
		prompt, request := press(t, commandPrompt{}.opened(), nil, keys...)
		if prompt.open || request != nil {
			t.Fatalf("клавиши %q: открыта %v, команда %+v", keys, prompt.open, request)
		}
	}
	// Стёртая буква оставляет строку открытой со слешем.
	prompt, _ := press(t, commandPrompt{}.opened(), nil, "g", "\x7f")
	if !prompt.open || prompt.input.text() != "/" {
		t.Fatalf("после стирания буквы: %q, открыта %v", prompt.input.text(), prompt.open)
	}
}

func TestCommandMatchesNarrowByPrefix(t *testing.T) {
	visible := 0
	for _, command := range menuCommands {
		if !command.hidden {
			visible++
		}
	}
	if got := commandMatches("/"); len(got) != visible || got[0].name != "/settings" {
		t.Fatalf("на слеш показано %d подсказок из %d: %+v", len(got), visible, got)
	}
	matches := commandMatches("/s")
	if len(matches) != 3 || matches[0].name != "/settings" || matches[1].name != "/sessions" ||
		matches[2].name != "/shell" {
		t.Fatalf("на /s: %+v", matches)
	}
	// Прежние имена по началу не подсказываются.
	if matches := commandMatches("/g"); len(matches) != 0 {
		t.Fatalf("на /g подсказан скрытый /git: %+v", matches)
	}
	if matches := commandMatches("/git vm"); len(matches) != 1 || matches[0].name != "/git" {
		t.Fatalf("после пробела остаётся одна команда: %+v", matches)
	}
	for _, required := range []string{"/git", "/vm", "/proxy"} {
		if matches := commandMatches(required); len(matches) == 0 || matches[0].name != required {
			t.Fatalf("команды %s нет среди подсказок", required)
		}
	}
}

// Кадр с открытой строкой не выше окна, строка ввода — последняя и не
// обрезается даже в низком окне; подсказки названы вместе с пояснениями.
func TestRenderMenuWithPromptFitsTerminal(t *testing.T) {
	vms := []VM{{Name: "vm-01", StatusKnown: true, Proxy: true, Resources: &Resources{2, 4096, 12}}}
	for _, height := range []int{24, 12, 6} {
		prompt, _ := press(t, commandPrompt{}.opened(), nil, "g")
		frame := renderMenuWith(vms, 0, 60, height, "/root", "", prompt, time.Now())
		lines := strings.Split(frame, "\r\n")
		if len(lines) > height {
			t.Fatalf("высота %d: кадр из %d строк", height, len(lines))
		}
		if lines[len(lines)-1] != "/g" {
			t.Fatalf("высота %d: последняя строка %q", height, lines[len(lines)-1])
		}
		for _, row := range lines {
			if utf8.RuneCountInString(row) > 60 {
				t.Fatalf("строка шире окна: %q", row)
			}
		}
	}
	prompt := commandPrompt{}.opened()
	frame := renderMenuWith(vms, 0, 100, 40, "/root", "", prompt, time.Now())
	for _, expected := range []string{"> /settings", "настройки ВМ", "/sessions", "Enter выполнить"} {
		if !strings.Contains(frame, expected) {
			t.Fatalf("в кадре нет %q:\n%s", expected, frame)
		}
	}
	for _, hidden := range []string{"/git ", "/vm ", "/proxy "} {
		if strings.Contains(frame, hidden) {
			t.Fatalf("скрытое прежнее имя %q в подсказках:\n%s", hidden, frame)
		}
	}
	// Закрытая строка не меняет прежний кадр, а подсказка одна и короткая.
	closed := renderMenu(vms, 0, 100, 24, "/root", "", time.Now())
	if !strings.Contains(closed, "/ команды и /settings") || strings.Contains(closed, "Enter выполнить") ||
		strings.Contains(closed, "c оболочка") {
		t.Fatalf("подсказки закрытой строки:\n%s", closed)
	}
}

// Курсор в середине строки ставится на место, а не остаётся в конце.
func TestPromptLineRestoresCursor(t *testing.T) {
	state := line{}.replace("/git vm-01")
	state.cursor = 4
	if got := promptLine(state, 80); got != "/git vm-01\x1b[6D" {
		t.Fatalf("получено %q", got)
	}
}

// Каждой команде над ВМ соответствует цель списка.
func TestCommandTargets(t *testing.T) {
	for _, command := range menuCommands {
		if command.vm && command.name != "/sessions" && commandTarget(command.name) == "" {
			t.Fatalf("у %s нет цели", command.name)
		}
	}
	if commandTarget("/git") != "vm-git-status" || commandTarget("/proxy") != "vm-setup" {
		t.Fatal("цели /git и /proxy изменились")
	}
	// /settings и все прежние имена открывают /settings; прежние — на своём пункте.
	for name, start := range map[string]string{"/settings": "", "/vm": "", "/git": "vm-git-status",
		"/proxy": "vm-proxy"} {
		targets, opens := settingsEntry(name)
		first := ""
		if len(targets) > 0 {
			first = targets[0]
		}
		if !opens || first != start {
			t.Fatalf("%s: открывает %v с %v", name, opens, targets)
		}
	}
	if _, opens := settingsEntry("/shell"); opens {
		t.Fatal("/shell не открывает /settings")
	}
}
