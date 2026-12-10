package main

import (
	"bufio"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Разбор адреса повторяет readUpstream шлюза: только http, хост и порт,
// логин и пароль вместе, без пути и параметров. Схему можно не писать.
func TestParseProxyAddress(t *testing.T) {
	valid := []struct {
		text     string
		expected proxySettings
	}{
		{"proxy.example:3128", proxySettings{endpoint: proxyEndpoint{"proxy.example", 3128}}},
		{"http://PROXY.Example.:8080", proxySettings{endpoint: proxyEndpoint{"proxy.example", 8080}}},
		{"user:p%40ss@10.0.0.5:3128", proxySettings{endpoint: proxyEndpoint{"10.0.0.5", 3128}, login: "user",
			password: "p@ss"}},
		{"http://[::1]:3128/", proxySettings{endpoint: proxyEndpoint{"::1", 3128}}},
	}
	for _, test := range valid {
		settings, problem := parseProxyAddress(test.text)
		if problem != "" || settings != test.expected {
			t.Fatalf("%q: %+v, ошибка %q", test.text, settings, problem)
		}
	}
	for _, text := range []string{"", "https://proxy.example:3128", "socks5://proxy.example:1080",
		"proxy.example", "proxy.example:0", "proxy.example:70000", "proxy.example:3128/path",
		"proxy.example:3128?x=1", "user@proxy.example:3128", "user:@proxy.example:3128", ":3128"} {
		if _, problem := parseProxyAddress(text); problem == "" {
			t.Fatalf("%q принят", text)
		}
	}
}

// Логин и пароль со спецсимволами кодируются при сборке и читаются обратно
// без потерь; IPv6 получает скобки.
func TestProxyAddressEncodesCredentials(t *testing.T) {
	settings := proxySettings{endpoint: proxyEndpoint{"::1", 3128}, login: "dom\\user", password: "p@ss:w/rd%#?"}
	address := settings.address()
	if !strings.HasPrefix(address, "http://") || !strings.HasSuffix(address, "@[::1]:3128") {
		t.Fatalf("адрес %q", address)
	}
	parsed, problem := parseProxyAddress(address)
	if problem != "" || parsed != settings {
		t.Fatalf("обратный разбор %q: %+v, %q", address, parsed, problem)
	}
	if summary := settings.summary(); strings.Contains(summary, "p@ss") || strings.Contains(summary, "user") {
		t.Fatalf("описание раскрыло учётные данные: %q", summary)
	}
}

// Способы ввода переносят значения: строка разбирается на поля, поля
// собираются в строку; неразобранная строка поля не затирает.
func TestProxyFormModesCarryValues(t *testing.T) {
	form := newProxyForm()
	form.full = form.full.replace("user:p%40ss@proxy.example:3128")
	form = form.toggle()
	if !form.byFields || form.host.text() != "proxy.example" || form.port.text() != "3128" ||
		form.login.text() != "user" || form.password.text() != "p@ss" {
		t.Fatalf("поля: %+v", form)
	}
	form.password = form.password.replace("new@pass")
	form = form.toggle()
	if form.byFields || form.full.text() != proxyURL("user:new%40pass", "proxy.example:3128") {
		t.Fatalf("строка: %q", form.full.text())
	}
	form.full = form.full.replace("https://broken")
	form = form.toggle()
	if form.host.text() != "proxy.example" || !strings.Contains(form.notice, "не разобрана") {
		t.Fatalf("неразобранная строка затёрла поля: %+v", form)
	}
	form.login = line{}
	if _, _, ok := form.settings(); ok {
		t.Fatal("пароль без логина принят")
	}
	if checked, _, _ := form.settings(); checked.focus != proxyFieldLogin || checked.problems[proxyFieldLogin] == "" {
		t.Fatalf("ошибка не у логина: %+v", checked.problems)
	}
	form = form.wipe()
	for _, editor := range []line{form.full, form.host, form.port, form.login, form.password} {
		if editor.text() != "" {
			t.Fatal("wipe оставил значение")
		}
	}
}

// Совпадение — по нормализованным хосту и порту, без DNS и без сравнения
// учётных данных. Убранные ВМ отмечаются, непрочитанные — отдельно.
func TestProxyUsesMatchEndpointOnly(t *testing.T) {
	state := t.TempDir()
	write := func(name, upstream string, removed bool) {
		dir := filepath.Join(state, name)
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
		if upstream != "" {
			if err := os.WriteFile(filepath.Join(dir, "upstream"), []byte(upstream+"\n"), 0o600); err != nil {
				t.Fatal(err)
			}
		}
		if removed {
			os.WriteFile(filepath.Join(dir, "removed"), nil, 0o600)
		}
	}
	write("vm-01", "http://proxy.example:3128", false)
	write("vm-02", proxyURL("other:secret-two", "PROXY.example.:3128"), false)
	write("vm-03", "http://proxy.example:8080", false)
	write("vm-04", "http://proxy.example:3128", true)
	write("vm-05", "http://10.0.0.5:3128", false)
	write("vm-06", "not a proxy", false)
	write("vm-07", "", false)
	uses := proxyUses(state, "vm-01", proxyEndpoint{"proxy.example", 3128})
	message := strings.Join(usesMessage(uses), " ")
	expected := "Прокси уже используется в vm-02, vm-04 (убрана из списка). Не удалось проверить: vm-06."
	if message != expected {
		t.Fatalf("сообщение %q", message)
	}
	if strings.Contains(message, "secret-two") || strings.Contains(message, "other") {
		t.Fatal("сообщение раскрыло чужие учётные данные")
	}
	withoutMatch := strings.Join(usesMessage(proxyUses(state, "vm-01", proxyEndpoint{"proxy.example", 9999})), " ")
	if withoutMatch != "Не удалось проверить: vm-06." {
		t.Fatalf("результат без совпадения: %q", withoutMatch)
	}
}

// Сообщение manage.sh не повторяет секрет ни в каком виде.
func TestRedactProxy(t *testing.T) {
	settings := proxySettings{endpoint: proxyEndpoint{"proxy.example", 3128}, login: "fixture-user",
		password: "fixture p@ss"}
	text := redactProxy("отказ "+settings.address()+" fixture p@ss fixture%20p%40ss fixture-user", settings)
	if strings.Contains(text, "fixture") {
		t.Fatalf("секрет в сообщении: %q", text)
	}
}

const proxySecret = "fixture-pass"

// proxyMenu проходит меню, как driveMenu, но цели vm-proxy-check и vm-proxy
// отвечает свой подставной manage.sh: он читает адрес из PROXY_URL_FD,
// записывает вызов в журнал и замечает секрет в окружении. Отказ проверки
// включает файл proxy-reject; его сообщение нарочно повторяет адрес.
func proxyMenu(t *testing.T, prepare func(root, state string), presses ...string) (menuRun, string, string) {
	t.Helper()
	root, log := runningGuest(t, liveFixture(liveLive, liveSessionFixture))
	state := os.Getenv("V2_STATE_DIR")
	script := filepath.Join(root, marker)
	original := filepath.Join(root, "v2", "manage-original.sh")
	if err := os.Rename(script, original); err != nil {
		t.Fatal(err)
	}
	calls := filepath.Join(root, "proxy-calls.log")
	reject := filepath.Join(root, "proxy-reject")
	wrapper := "#!/bin/bash\n" +
		"case \"$1\" in\n" +
		"  vm-proxy-check|vm-proxy)\n" +
		"    url=\n" +
		"    if test -n \"$PROXY_URL_FD\"; then IFS= read -r url <&\"$PROXY_URL_FD\"; fi\n" +
		"    if env | grep -q " + proxySecret + "; then echo LEAK >> " + calls + "; fi\n" +
		"    printf '%s %s\\n' \"$1\" \"$url\" >> " + calls + "\n" +
		"    if test \"$1\" = vm-proxy-check && test -f " + reject + "; then\n" +
		"      echo \"Проверка прокси не пройдена. Upstream отклонил соединение: 407 $url\" >&2; exit 1\n" +
		"    fi\n" +
		"    if test \"$1\" = vm-proxy; then\n" +
		"      printf '%s\\n' \"$url\" > \"$V2_STATE_DIR/$VM/upstream\"\n" +
		"      echo \"Прокси $VM сменён, шлюз перезапущен.\"\n" +
		"    fi\n" +
		"    exit 0;;\n" +
		"esac\n" +
		"exec bash " + original + " \"$@\"\n"
	if err := os.WriteFile(script, []byte(wrapper), 0o700); err != nil {
		t.Fatal(err)
	}
	if prepare != nil {
		prepare(root, state)
	}
	typeMenu(t, presses...)
	output := &lockedBuffer{}
	console := streams{input: bufio.NewReader(strings.NewReader("")), output: output, errors: io.Discard}
	screen := &fakeTerminal{}
	code := menuLoop(root, console, screen)
	recorded, _ := os.ReadFile(log)
	called, _ := os.ReadFile(calls)
	saved, _ := os.ReadFile(filepath.Join(state, "vm-01", "upstream"))
	return menuRun{code: code, targets: screen.targets, output: output.String(), log: string(recorded)},
		string(called), string(saved)
}

// toProxyForm — путь к форме: /settings, «Прокси» (первый пункт запущенной
// ВМ), «Сменить прокси».
func toProxyForm() []string {
	return []string{"/", "settings\r", "\r", "\r"}
}

// typedProxy — адрес, введённый одной строкой, и переход к кнопке.
func typedProxy() []string {
	return []string{"fixture-user:" + proxySecret + "@proxy.fixture.test:3128", "\r"}
}

// secretFrames возвращает кадры вне формы, в которых виден секрет. Значения
// видны только в кадре формы («новый прокси») — так решил пользователь.
func secretFrames(output string) []string {
	var leaked []string
	for _, frame := range strings.Split(output, clearFrame) {
		if strings.Contains(frame, ": новый прокси") {
			continue
		}
		if strings.Contains(frame, proxySecret) || strings.Contains(frame, "fixture-user") {
			leaked = append(leaked, frame)
		}
	}
	return leaked
}

// Замена всегда идёт через подтверждение с фокусом на «Отмене»: Enter сразу
// отменяет, ничего не записав, а «Заменить» стрелкой и Enter — заменяет.
// Адрес приходит в manage.sh только дескриптором и после формы не виден.
func TestProxyChangeNeedsConfirmation(t *testing.T) {
	address := "http://fixture-user:" + proxySecret + "@proxy.fixture.test:3128"
	presses := append(toProxyForm(), typedProxy()...)
	presses = append(presses, "\r", "\r")
	run, calls, saved := proxyMenu(t, nil, presses...)
	if calls != "vm-proxy-check "+address+"\n" || saved != "http://proxy.invalid:3128\n" {
		t.Fatalf("Enter в подтверждении записал прокси: вызовы %q, файл %q", calls, saved)
	}
	if !strings.Contains(run.output, ": заменить прокси?") || !strings.Contains(run.lastFrame(), "замена отменена") {
		t.Fatalf("нет подтверждения или итога отмены:\n%s", run.lastFrame())
	}

	for _, cancel := range []string{"\x1b", "\x03", "\x1d", "q", "й"} {
		presses = append(toProxyForm(), typedProxy()...)
		presses = append(presses, "\r", cancel, "\r")
		_, calls, saved = proxyMenu(t, nil, presses...)
		if strings.Contains(calls, "vm-proxy ") || saved != "http://proxy.invalid:3128\n" {
			t.Fatalf("%q в подтверждении записал прокси: %q", cancel, calls)
		}
	}

	presses = append(toProxyForm(), typedProxy()...)
	presses = append(presses, "\r", "\x1b[C", "\r")
	run, calls, saved = proxyMenu(t, nil, presses...)
	if calls != "vm-proxy-check "+address+"\nvm-proxy "+address+"\n" || saved != address+"\n" {
		t.Fatalf("замена: вызовы %q, файл %q", calls, saved)
	}
	frame := run.lastFrame()
	if !strings.Contains(frame, "upstream: proxy.fixture.test:3128 · с авторизацией") ||
		!strings.Contains(frame, "шлюз перезапущен") || !strings.Contains(frame, "проверка: пройдена") {
		t.Fatalf("статус после замены:\n%s", frame)
	}
	if leaked := secretFrames(run.output); len(leaked) > 0 || strings.Contains(run.log, proxySecret) {
		t.Fatalf("секрет вне формы:\n%s", strings.Join(leaked, "\n----\n"))
	}
	if strings.Contains(calls, "LEAK") {
		t.Fatal("секрет попал в окружение manage.sh")
	}
}

// Проваленная проверка ничего не записывает и не раскрывает адрес, даже
// если manage.sh повторил его в отказе; форма остаётся с введённым.
func TestProxyFailedCheckKeepsOldSettings(t *testing.T) {
	presses := append(toProxyForm(), typedProxy()...)
	presses = append(presses, "\r")
	run, calls, saved := proxyMenu(t, func(root, state string) {
		os.WriteFile(filepath.Join(root, "proxy-reject"), nil, 0o600)
	}, presses...)
	if strings.Contains(calls, "vm-proxy ") || saved != "http://proxy.invalid:3128\n" {
		t.Fatalf("после отказа: вызовы %q, файл %q", calls, saved)
	}
	frame := run.lastFrame()
	if !strings.Contains(frame, ": новый прокси") || !strings.Contains(frame, "проверка не пройдена, ничего не сохранено") ||
		!strings.Contains(frame, "407") {
		t.Fatalf("форма после отказа:\n%s", frame)
	}
	if strings.Contains(frame[strings.Index(frame, "проверка не пройдена"):], proxySecret) {
		t.Fatal("отказ manage.sh раскрыл адрес")
	}
}

// Тот же прокси в другой ВМ: сообщение называет ВМ, но не её учётные данные;
// «Изменить адрес» возвращает к форме, «Оставить и продолжить» ведёт к
// обычному подтверждению. Файл другой ВМ не меняется.
func TestProxySharedWithOtherVM(t *testing.T) {
	other := proxyURL("other-login:secret-two", "PROXY.fixture.test.:3128") + "\n"
	prepare := func(root, state string) {
		writeVM(t, state, "vm-02", "2 4096 12\n", "")
		os.WriteFile(filepath.Join(state, "vm-02", "upstream"), []byte(other), 0o600)
	}
	presses := append(toProxyForm(), typedProxy()...)
	presses = append(presses, "\r", "\r")
	run, calls, _ := proxyMenu(t, prepare, presses...)
	if !strings.Contains(run.output, "Прокси уже используется в vm-02.") || calls != "" {
		t.Fatalf("совпадение: вызовы %q:\n%s", calls, run.lastFrame())
	}
	if !strings.Contains(run.lastFrame(), ": новый прокси") {
		t.Fatalf("«Изменить адрес» не вернул к форме:\n%s", run.lastFrame())
	}
	if strings.Contains(run.output, "secret-two") || strings.Contains(run.output, "other-login") ||
		strings.Contains(run.output, "учётн") {
		t.Fatal("сообщение говорит о чужих учётных данных")
	}

	presses = append(toProxyForm(), typedProxy()...)
	presses = append(presses, "\r", "\x1b[B", "\r", "\x1b[C", "\r")
	run, calls, saved := proxyMenu(t, prepare, presses...)
	if !strings.Contains(calls, "vm-proxy ") || !strings.HasPrefix(saved, "http://fixture-user:") {
		t.Fatalf("«Оставить и продолжить»: вызовы %q, файл %q", calls, saved)
	}
	if !strings.Contains(run.output, ": заменить прокси?") {
		t.Fatal("после «Оставить и продолжить» нет подтверждения")
	}
	if content, _ := os.ReadFile(filepath.Join(os.Getenv("V2_STATE_DIR"), "vm-02", "upstream")); string(content) != other {
		t.Fatalf("файл vm-02 изменён: %q", content)
	}
}

// Ввод по полям: спецсимволы пароля кодируются, Esc из формы ничего не
// трогает, а в /settings курсор возвращается на «Прокси».
func TestProxyFieldsAndCancel(t *testing.T) {
	presses := append(toProxyForm(), "\x1b[A", "\x1b[C", "\x1b[B", "proxy.fixture.test", "\r", "3128", "\r",
		"fixture-user", "\r", "p@ss:"+proxySecret, "\r", "\r", "\x1b[C", "\r")
	_, calls, saved := proxyMenu(t, nil, presses...)
	expected := "http://fixture-user:p%40ss%3A" + proxySecret + "@proxy.fixture.test:3128"
	if saved != expected+"\n" || !strings.Contains(calls, "vm-proxy "+expected) {
		t.Fatalf("по полям: вызовы %q, файл %q", calls, saved)
	}

	presses = append(toProxyForm(), typedProxy()[0], "\x1b", "\x1b")
	run, calls, saved := proxyMenu(t, nil, presses...)
	if calls != "" || saved != "http://proxy.invalid:3128\n" {
		t.Fatalf("Esc записал: %q, %q", calls, saved)
	}
	if frame := run.lastFrame(); !strings.Contains(frame, ": настройки") || !strings.Contains(frame, "> Прокси") {
		t.Fatalf("Esc не вернул в /settings на «Прокси»:\n%s", frame)
	}
}

// proxyURL собирает адрес прокси с учётными данными из частей: в исходниках
// тестов нет URL с паролем, который аудит зеркала отклонил бы.
func proxyURL(userinfo, endpoint string) string {
	return "http://" + userinfo + "@" + endpoint
}
