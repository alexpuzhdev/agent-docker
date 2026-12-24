package main

import (
	"bufio"
	"io"
	"os"
	"strings"
	"sync"
	"testing"
	"time"
)

// fakeTerminal — терминал меню без tty: действие вне кадра выполняется сразу,
// а его цель запоминается.
type fakeTerminal struct{ targets []string }

func (screen *fakeTerminal) outside(console streams, target string, body func() bool) error {
	screen.targets = append(screen.targets, target)
	body()
	return nil
}

// typeMenu подаёт одну последовательность нажатий всем экранам меню сразу:
// списку и строке команд (байты), спискам выбора и подтверждению (клавиши),
// полям ввода. Так тест проходит меню так же, как пользователь, — одним
// потоком клавиш. После последнего нажатия ввод закрыт (EOF).
func typeMenu(t *testing.T, presses ...string) {
	t.Helper()
	var mutex sync.Mutex
	position := 0
	next := func() ([]byte, error) {
		mutex.Lock()
		defer mutex.Unlock()
		if position >= len(presses) {
			return nil, io.EOF
		}
		position++
		return []byte(presses[position-1]), nil
	}
	savedInput, savedKey, savedReady := readMenuInput, readMenuKey, inputReady
	readMenuInput = next
	readMenuKey = func() (rune, error) {
		data, err := next()
		if err != nil {
			return 0, err
		}
		return decodeKey(data), nil
	}
	inputReady = func(time.Duration) bool { time.Sleep(time.Millisecond); return false }
	t.Cleanup(func() { readMenuInput, readMenuKey, inputReady = savedInput, savedKey, savedReady })
}

// menuRun — итог прохода по меню: код выхода, цели вне кадра, весь вывод и
// журнал меняющих целей подставного manage.sh.
type menuRun struct {
	code    int
	targets []string
	output  string
	log     string
}

// lastFrame — последний кадр, нарисованный меню.
func (run menuRun) lastFrame() string {
	return run.output[strings.LastIndex(run.output, clearFrame):]
}

// driveMenu проходит меню с одной работающей ВМ vm-01 заданными нажатиями.
func driveMenu(t *testing.T, presses ...string) menuRun {
	t.Helper()
	root, log := runningGuest(t, liveFixture(liveLive, liveSessionFixture))
	typeMenu(t, presses...)
	output := &lockedBuffer{}
	console := streams{input: bufio.NewReader(strings.NewReader("")), output: output, errors: io.Discard}
	screen := &fakeTerminal{}
	code := menuLoop(root, console, screen)
	recorded, _ := os.ReadFile(log)
	return menuRun{code: code, targets: screen.targets, output: output.String(), log: string(recorded)}
}

// toStop — путь к пункту «Остановить»: /settings и вниз до конца списка.
// Лишние нажатия вниз курсор не переносят: он останавливается на краю.
func toStop() []string {
	return append([]string{"/", "settings\r"}, append(repeatKey("\x1b[B", 20), "\r")...)
}

// Буквы в списке ВМ — латинские и русские, включая прежние q, j, k и их
// русские й, о, л — ничего не запускают, не закрывают список и не двигают
// курсор. Что список не закрылся, видно по тому, что следующая команда
// /settings открылась; что курсор не сдвинулся — по первому пункту на нём.
func TestVMListLettersDoNothing(t *testing.T) {
	presses := append(keyboardLetters(), "/", "settings\r")
	run := driveMenu(t, presses...)
	frame := run.lastFrame()
	if !strings.Contains(frame, "vm-01: настройки") || !strings.Contains(frame, "> Прокси") {
		t.Fatalf("после букв список закрылся или курсор ушёл:\n%s", frame)
	}
	if run.code != 0 || len(run.targets) != 0 || run.log != "" {
		t.Fatalf("буквы запустили цели %v, журнал %q, код %d", run.targets, run.log, run.code)
	}
	// Выход остаётся командой: /quit закрывает список сразу, без конца ввода.
	run = driveMenu(t, "q", "й", "/", "quit\r", "/", "settings\r")
	if strings.Contains(run.output, ": настройки") || run.code != 0 || len(run.targets) != 0 {
		t.Fatalf("/quit не закрыл список: код %d, цели %v", run.code, run.targets)
	}
}

// Оба прежних пути случайной остановки. Первый: буква s (или «ы» в русской
// раскладке — та же клавиша) в списке ВМ сразу выполняла vm-stop без
// вопросов. Второй: /vm открывал действия с «Остановить» первым пунктом, и
// повторный Enter после Enter команды выключал ВМ. Теперь ни буквы, ни
// повторные Enter не доходят до manage.sh vm-stop.
func TestAccidentalStopPaths(t *testing.T) {
	t.Run("буквы списка ничего не запускают", func(t *testing.T) {
		run := driveMenu(t, "s", "ы", "S", "d", "в", "u", "c", "a", "e", "g", "m", "i", "l", "p", "r", "n")
		if run.code != 0 || len(run.targets) != 0 || run.log != "" {
			t.Fatalf("буквы запустили цели %v, журнал %q, код %d", run.targets, run.log, run.code)
		}
	})
	for _, command := range []string{"vm\r", "settings\r"} {
		t.Run("повторный Enter после /"+strings.TrimSpace(command), func(t *testing.T) {
			run := driveMenu(t, "/", command, "\r", "\r", "\r")
			if strings.Contains(run.log, "vm-stop") {
				t.Fatalf("повторный Enter остановил ВМ: %q", run.log)
			}
			for _, target := range run.targets {
				if target != "vm-proxy" {
					t.Fatalf("повторный Enter открыл %v, ожидался только первый пункт «Прокси»", run.targets)
				}
			}
			if run.code != 0 {
				t.Fatalf("код %d", run.code)
			}
		})
	}
}

// Подтверждение остановки: фокус на «Отмене». Повторный Enter, Esc, буквы,
// Ctrl+C, Ctrl+D, Ctrl+] и конец ввода ВМ не выключают; остановка — только
// после перевода фокуса на «Остановить» и Enter. После отмены /settings
// стоит на том же пункте.
func TestStopNeedsSeparateConfirmation(t *testing.T) {
	cases := []struct {
		name  string
		keys  []string
		stops bool
	}{
		{"Enter на «Отмене»", []string{"\r"}, false},
		{"Enter снова и снова", []string{"\r", "\r", "\r", "\r"}, false},
		{"Esc", []string{"\x1b"}, false},
		{"конец ввода", nil, false},
		{"Ctrl+C", []string{"\x03"}, false},
		{"Ctrl+D", []string{"\x04"}, false},
		{"Ctrl+]", []string{"\x1d"}, false},
		// Буквы не закрывают подтверждение и не переводят фокус: прежние h, l,
		// j, k (и русские р, д, о, л) переводили, и Enter после них выключал ВМ.
		{"буквы и Enter", []string{"h", "l", "j", "k", "р", "д", "о", "л", "q", "й", "\r"}, false},
		{"все буквы и Enter снова и снова", append(keyboardLetters(), "\r", "\r", "\r", "\r"), false},
		{"туда и обратно", []string{"\x1b[C", "\x1b[D", "\r"}, false},
		{"стрелка вправо и Enter", []string{"\x1b[C", "\r"}, true},
		{"Tab и Enter", []string{"\t", "\r"}, true},
	}
	for _, test := range cases {
		t.Run(test.name, func(t *testing.T) {
			run := driveMenu(t, append(toStop(), test.keys...)...)
			if !strings.Contains(run.output, "остановить ВМ?") || !strings.Contains(run.output, "> [ Отмена ]") {
				t.Fatalf("подтверждение не показано или фокус не на «Отмене»:\n%s", run.lastFrame())
			}
			stopped := strings.Contains(run.log, "target=vm-stop\n")
			if stopped != test.stops {
				t.Fatalf("остановлена %v, ожидалось %v; цели %v, журнал %q", stopped, test.stops, run.targets, run.log)
			}
			if test.stops && (len(run.targets) != 1 || run.targets[0] != "vm-stop" ||
				!strings.Contains(run.log, "VM=vm-01\n")) {
				t.Fatalf("остановка ушла не той целью: %v %q", run.targets, run.log)
			}
			if !test.stops && len(run.targets) != 0 {
				t.Fatalf("отмена запустила %v", run.targets)
			}
			if run.code != 0 {
				t.Fatalf("код %d", run.code)
			}
		})
	}
	// После отмены экран — снова /settings, курсор на том же пункте.
	for _, keys := range [][]string{{"\r"}, {"\x1b"}} {
		run := driveMenu(t, append(toStop(), keys...)...)
		frame := run.lastFrame()
		if !strings.Contains(frame, ": настройки") || !strings.Contains(frame, "> Остановить") ||
			!strings.Contains(frame, "остановка отменена") {
			t.Fatalf("после отмены %q:\n%s", keys, frame)
		}
	}
}

// Навигация /settings: стрелки выбирают, Enter открывает, Esc из пункта
// возвращает на тот же пункт, Esc из /settings — в список на ту же ВМ.
// Прежние /git и /proxy открывают /settings сразу на своём пункте.
func TestSettingsNavigation(t *testing.T) {
	cases := []struct {
		name    string
		presses []string
		frame   []string
	}{
		{"Esc из имени — на «Имя в списке»", []string{"/", "settings\r", "\x1b[B", "\x1b[B", "\r", "\x1b"},
			[]string{": настройки", "> Имя в списке"}},
		{"стрелка вверх у края", []string{"/", "settings\r", "\x1b[A", "\x1b[A"},
			[]string{": настройки", "> Прокси"}},
		// Буквы в /settings не двигают курсор и не закрывают экран.
		{"буквы в /settings", append([]string{"/", "settings\r"}, keyboardLetters()...),
			[]string{": настройки", "> Прокси"}},
		{"Esc из /settings — в список", []string{"/", "settings\r", "\x1b"},
			[]string{"agent-docker", "> vm-01"}},
		{"/git — сразу Git-шлюз, Esc на его пункт", []string{"/", "git\r", "\x1b"},
			[]string{": настройки", "> Git-шлюз"}},
		{"имя ВМ аргументом", []string{"/", "settings vm-01\r"},
			[]string{"vm-01: настройки", "> Прокси"}},
	}
	for _, test := range cases {
		t.Run(test.name, func(t *testing.T) {
			run := driveMenu(t, test.presses...)
			frame := run.lastFrame()
			for _, expected := range test.frame {
				if !strings.Contains(frame, expected) {
					t.Fatalf("в последнем кадре нет %q:\n%s", expected, frame)
				}
			}
			if strings.Contains(run.log, "vm-stop") || run.code != 0 {
				t.Fatalf("навигация остановила ВМ или упала: %q, код %d", run.log, run.code)
			}
		})
	}
	// /proxy открывает пункт «Прокси» сразу: его экран в кадре меню, а не
	// первую попавшуюся цель вне кадра.
	run := driveMenu(t, "/", "proxy\r")
	if frame := run.lastFrame(); len(run.targets) != 0 || !strings.Contains(frame, "vm-01: прокси") ||
		!strings.Contains(frame, "upstream: proxy.invalid:3128 · без авторизации") {
		t.Fatalf("/proxy открыл %v:\n%s", run.targets, frame)
	}
}

// Кадры /settings и подтверждения не выше и не шире окна: в прокрутку
// терминала ничего не уходит.
func TestSettingsFramesFitTerminal(t *testing.T) {
	vm := VM{Name: "vm-01", Alias: "Очень длинное имя для проверки ширины", Resources: &Resources{2, 4096, 12},
		Proxy: true, GuestStatus: "Up 1 minute"}
	frames := []string{
		renderChoice("atrice — vm-01: настройки", vmActions(vm), 3, "остановка отменена", 40, 10),
		stopConfirmation{vm: vm}.render(40, 10),
		stopConfirmation{vm: vm}.render(40, 4),
	}
	for _, frame := range frames {
		lines := strings.Split(frame, "\r\n")
		if len(lines) > 10 {
			t.Fatalf("кадр из %d строк:\n%s", len(lines), frame)
		}
		for _, row := range lines {
			if visibleWidth(row) > 40 {
				t.Fatalf("строка шире окна: %q", row)
			}
		}
	}
	if lines := strings.Split(frames[2], "\r\n"); len(lines) > 4 {
		t.Fatalf("низкое окно: %d строк", len(lines))
	}
}

func menuLoop(root string, console streams, screen menuTerminal) int {
	return startMenu(root, console, screen, false)
}
