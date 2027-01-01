package main

import (
	"io"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

// fill подаёт форме нажатия по одному и возвращает последнее событие.
func fill(form gitForm, keys ...string) (gitForm, formEvent) {
	event := formNone
	for _, key := range keys {
		form, event = form.apply([]byte(key))
	}
	return form, event
}

// Поля проверяются по месту: ошибка видна у поля сразу после Enter, фокус
// остаётся на нём, а исправленное значение ошибку снимает.
func TestGitFormReportsProblemsInPlace(t *testing.T) {
	form := newGitForm(nil)
	if form.focus != fieldProvider {
		t.Fatalf("первым должен быть провайдер, фокус на %d", form.focus)
	}
	form, _ = fill(form, "\r", "https://github.com/owner/name", "\r")
	if form.focus != fieldRepository || !strings.Contains(form.problems[fieldRepository], "owner/name") {
		t.Fatalf("адрес вместо owner/name: фокус %d, ошибка %q", form.focus, form.problems[fieldRepository])
	}
	form, _ = fill(form, "\x15", "owner/name", "\r")
	if form.focus != fieldAccess || form.problems[fieldRepository] != "" {
		t.Fatalf("после исправления: фокус %d, ошибка %q", form.focus, form.problems[fieldRepository])
	}
	form, _ = fill(form, " ", "\r", "main", "\r")
	if !form.write || form.focus != fieldWriteBranch || !strings.Contains(form.problems[fieldWriteBranch], "main и master") {
		t.Fatalf("ветка main: запись %v, фокус %d, ошибка %q", form.write, form.focus, form.problems[fieldWriteBranch])
	}
	form, _ = fill(form, "\x15", "agent/task-1", "\r", "reference", "\r")
	if form.focus != fieldReadBranches || !strings.Contains(form.problems[fieldReadBranches], "reference=") {
		t.Fatalf("ветка чтения без пары: %q", form.problems[fieldReadBranches])
	}
	form, _ = fill(form, "=release/test, docs=docs/main", "\r", "short", "\r")
	if form.focus != fieldToken || !strings.Contains(form.problems[fieldToken], "короче") {
		t.Fatalf("короткий токен: фокус %d, ошибка %q", form.focus, form.problems[fieldToken])
	}
	form, event := fill(form, "_fixture_token", "\r", "\r")
	if event != formSave {
		t.Fatalf("Enter на кнопке «Сохранить» дал %d", event)
	}
	form, ok := form.validate()
	if !ok {
		t.Fatalf("форма с верными полями не прошла проверку: %v", form.problems)
	}
	expected := []string{"vm-01", "--repo", "owner/name", "--write", "agent/task-1",
		"--read-branch", "docs=docs/main", "--read-branch", "reference=release/test"}
	if got := form.options("vm-01"); !reflect.DeepEqual(got, expected) {
		t.Fatalf("аргументы %v, ожидались %v", got, expected)
	}
	parsed, err := parseGit(form.options("vm-01"))
	if err != nil || parsed.environment["GIT_READ_BRANCHES"] != "docs=docs/main,reference=release/test" {
		t.Fatalf("разбор формы как atrice git: %+v %v", parsed, err)
	}
	for _, value := range parsed.environment {
		if strings.Contains(value, "fixture_token") {
			t.Fatal("токен попал в окружение manage.sh")
		}
	}
}

// GitLab добавляет поле адреса, проверяет адрес и проект по своим правилам.
func TestGitFormGitLab(t *testing.T) {
	form, _ := fill(newGitForm(nil), "\x1b[C")
	if !form.gitlab || !reflect.DeepEqual(form.visibleFields()[:3], []gitField{fieldProvider, fieldOrigin, fieldRepository}) {
		t.Fatalf("GitLab без поля адреса: %v", form.visibleFields())
	}
	for origin, problem := range map[string]string{
		"":                           "укажите адрес",
		"gitlab.example.com":         "https://",
		"https://github.com":         "это адрес GitHub",
		"https://GitLab.Example.com": "DNS-имя",
	} {
		probe := form
		probe.origin = line{}.replace(origin)
		if got := probe.check(fieldOrigin); !strings.Contains(got, problem) {
			t.Fatalf("адрес %q: %q, ожидалось %q", origin, got, problem)
		}
	}
	form.origin = line{}.replace("https://gitlab.example.com/")
	form.repo = line{}.replace("group/subgroup/project")
	form.token = line{}.replace("fixture.gitlab-token")
	form, ok := form.validate()
	if !ok {
		t.Fatalf("верная настройка GitLab: %v", form.problems)
	}
	parsed, err := parseGit(form.options("vm-03"))
	if err != nil || parsed.environment["GIT_URL"] != "https://gitlab.example.com" ||
		parsed.environment["GIT_PROVIDER"] != "gitlab" || parsed.environment["GIT_WRITE"] != "0" {
		t.Fatalf("разбор GitLab: %+v %v", parsed.environment, err)
	}
}

// Сохранить с ошибками нельзя: проверка ставит фокус на первое плохое поле.
func TestGitFormValidateFocusesFirstProblem(t *testing.T) {
	form := newGitForm(nil)
	form.focus = fieldSave
	form, ok := form.validate()
	if ok || form.focus != fieldRepository || form.problems[fieldToken] == "" {
		t.Fatalf("пустая форма прошла проверку: фокус %d, ошибки %v", form.focus, form.problems)
	}
}

// Сохранённая настройка подставляется в форму, кроме токена.
func TestGitFormPrefillsSavedAssignment(t *testing.T) {
	form := newGitForm(&Git{Provider: "github", Repository: "owner/name", Write: true, Branch: "agent/x",
		ReadBranches: []string{"docs=docs/main", "reference=release/test"}})
	if form.repo.text() != "owner/name" || !form.write || form.branch.text() != "agent/x" ||
		form.reads.text() != "docs=docs/main, reference=release/test" || form.token.text() != "" {
		t.Fatalf("форма заполнена так: %+v", form)
	}
}

// Ветки чтения читаются из настройки для формы, а повреждённое значение
// не делает всю настройку повреждённой.
func TestReadGitKeepsReadBranches(t *testing.T) {
	path := filepath.Join(t.TempDir(), "repository.json")
	write := func(content string) {
		if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	write(`{"repository":"owner/name","token":"fixture_token_0001","write":false,"readBranches":{"reference":"release/test","docs":"docs/main"}}`)
	git, err := readGit(path)
	if err != nil || !reflect.DeepEqual(git.ReadBranches, []string{"docs=docs/main", "reference=release/test"}) {
		t.Fatalf("ветки чтения: %+v %v", git, err)
	}
	write(`{"repository":"owner/name","token":"fixture_token_0001","write":false,"readBranches":["bad"]}`)
	if git, err = readGit(path); err != nil || git.ReadBranches != nil {
		t.Fatalf("необычное значение веток: %+v %v", git, err)
	}
}

// typeInput подменяет чтение ввода экранов с полями заданными порциями байтов.
func typeInput(t *testing.T, typed ...string) {
	t.Helper()
	saved := readMenuInput
	position := 0
	readMenuInput = func() ([]byte, error) {
		if position >= len(typed) {
			return nil, io.EOF
		}
		position++
		return []byte(typed[position-1]), nil
	}
	// Ввод приходит после чтения статуса, когда экран его уже ждёт.
	savedReady := inputReady
	inputReady = func(time.Duration) bool { time.Sleep(time.Millisecond); return false }
	t.Cleanup(func() { readMenuInput = saved; inputReady = savedReady })
}

// gitProject — проект с подставным manage.sh: статус печатает режим шлюза,
// а vm-git записывает окружение и токен, прочитанный из GIT_TOKEN_FD.
func gitProjectFixture(t *testing.T) (string, string) {
	t.Helper()
	root := t.TempDir()
	if err := os.MkdirAll(filepath.Join(root, "v2"), 0o700); err != nil {
		t.Fatal(err)
	}
	log := filepath.Join(root, "calls.log")
	script := "#!/bin/bash\n" +
		"case $1 in\n" +
		"  vm-git-status) printf 'Git-шлюз %s\\nРежим: только чтение\\n' \"$VM\" ;;\n" +
		"  vm-git)\n" +
		"    IFS= read -r token <&\"$GIT_TOKEN_FD\"\n" +
		"    { printf 'target=%s REPO=%s WRITE=%s BRANCH=%s READS=%s\\n' \"$1\" \"$REPO\" \"$GIT_WRITE\" \"$GIT_WRITE_BRANCH\" \"$GIT_READ_BRANCHES\"\n" +
		"      printf 'token=%s\\n' \"$token\"\n" +
		"      env | grep -c fixture_token_hidden || true; } >> " + log + "\n" +
		"    printf 'Git-шлюз настроен для %s.\\n' \"$VM\" ;;\n" +
		"esac\n"
	if err := os.WriteFile(filepath.Join(root, marker), []byte(script), 0o700); err != nil {
		t.Fatal(err)
	}
	return root, log
}

// /git: статус и режим сверху, форма с проверкой по месту, токен на экране
// не виден и уходит в manage.sh отдельным дескриптором, а не окружением.
func TestGitScreenSavesThroughDescriptor(t *testing.T) {
	root, log := gitProjectFixture(t)
	vm := VM{Name: "vm-01", Dir: t.TempDir(), Resources: &Resources{2, 4096, 12}, Proxy: true}
	typeInput(t, "\r", "owner/name", "\r", "\x1b[C", "\r", "main", "\r", "\x15", "agent/task-1", "\r",
		"reference=release/test", "\r", "fixture_token_hidden", "\r", "\r", "\x1b")
	output := &strings.Builder{}
	target, err := gitScreen(root, vm, streams{output: output, errors: io.Discard})
	if err != nil || target != "" {
		t.Fatalf("экран вернул %q %v", target, err)
	}
	screen := output.String()
	for _, expected := range []string{"Git-шлюз vm-01", "Режим: только чтение", "например owner/name",
		"в main и master", "имя=ветка через запятую", "Сохранено.", "•••"} {
		if !strings.Contains(screen, expected) {
			t.Fatalf("на экране нет %q", expected)
		}
	}
	if strings.Contains(screen, "fixture_token_hidden") {
		t.Fatal("токен показан на экране")
	}
	// Каждый кадр начинается с очистки: форма не дописывается поверх старого.
	if !strings.HasPrefix(screen, clearFrame) || strings.Count(screen, clearFrame) < 10 {
		t.Fatal("кадры формы должны начинаться с очистки экрана")
	}
	recorded, err := os.ReadFile(log)
	if err != nil {
		t.Fatal(err)
	}
	expected := "target=vm-git REPO=owner/name WRITE=1 BRANCH=agent/task-1 READS=reference=release/test\n" +
		"token=fixture_token_hidden\n0\n"
	if string(recorded) != expected {
		t.Fatalf("manage.sh получил:\n%s\nожидалось:\n%s", recorded, expected)
	}
}

// Опубликованное зеркало блокирует новую настройку: экран предлагает только
// проверку того, что видно агенту, и Enter подтверждает выделенный пункт.
func TestGitScreenWithPublishedMirror(t *testing.T) {
	root, log := gitProjectFixture(t)
	dir := t.TempDir()
	if err := os.MkdirAll(filepath.Join(dir, "git-host-public"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "git-host-public", "current"), []byte("view-abcdefgh12\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	vm := VM{Name: "vm-01", Dir: dir, Resources: &Resources{2, 4096, 12}, Proxy: true}
	for _, test := range []struct {
		keys     []string
		expected string
	}{
		{[]string{"\r"}, "vm-git-audit"},
		{[]string{"\x1b[B", "\r"}, ""},
		{[]string{"\x1b"}, ""},
	} {
		typeInput(t, test.keys...)
		output := &strings.Builder{}
		target, err := gitScreen(root, vm, streams{output: output, errors: io.Discard})
		if err != nil || target != test.expected {
			t.Fatalf("клавиши %q: цель %q %v", test.keys, target, err)
		}
		if !strings.Contains(output.String(), "host-disable vm-01") || strings.Contains(output.String(), "Сохранить") {
			t.Fatalf("экран зеркала:\n%s", output)
		}
	}
	if _, err := os.Stat(log); err == nil {
		t.Fatal("при опубликованном зеркале настройка не должна запускаться")
	}
}

// Кадр /git не выше и не шире окна: при нехватке места сокращается статус.
func TestRenderGitScreenFitsTerminal(t *testing.T) {
	status := make([]string, 30)
	for index := range status {
		status[index] = "строка статуса " + strings.Repeat("x", 90)
	}
	view := gitView{vm: VM{Name: "vm-01"}, status: status, form: newGitForm(nil)}
	view.form.focus = fieldReadBranches
	frame := renderGitScreen(view, 60, 24)
	lines := strings.Split(frame, "\r\n")
	if len(lines) > 24 {
		t.Fatalf("кадр из %d строк", len(lines))
	}
	for _, row := range lines {
		if visibleWidth(row) > 60 {
			t.Fatalf("строка шире окна: %q", row)
		}
	}
	if !strings.Contains(frame, "reference=release/test") || !strings.Contains(frame, "Сохранить") {
		t.Fatalf("пример ветки чтения и кнопка должны остаться в кадре:\n%s", frame)
	}
}

// /settings перечисляет настройку без букв, и Enter выбирает только
// подсвеченное. Остановка — последний пункт: первый Enter на входе её не
// достаёт. Запуск у остановленной ВМ — первым.
func TestVMActionsScreen(t *testing.T) {
	fresh := VM{Name: "vm-01"}
	if actions := vmActions(fresh); actions[0].target != "vm-setup" {
		t.Fatalf("у ненастроенной ВМ первой идёт настройка: %+v", actions)
	}
	running := VM{Name: "vm-01", Resources: &Resources{2, 4096, 12}, Proxy: true, StatusKnown: true,
		GuestStatus: "Up 1 minute"}
	targets := map[string]bool{}
	for _, action := range vmActions(running) {
		targets[action.target] = true
	}
	for _, target := range []string{"vm-stop", "vm-proxy", "vm-git-status", "alias", "claude-auth", "vm-logs", "vm-remove"} {
		if !targets[target] {
			t.Fatalf("в /settings нет %s", target)
		}
	}
	actions := vmActions(running)
	if actions[len(actions)-1].target != "vm-stop" || targets["vm-up"] {
		t.Fatalf("у работающей ВМ остановка должна быть последней, запуска нет: %+v", actions)
	}
	if choiceIndex(actions, "vm-stop") != len(actions)-1 {
		t.Fatal("остановка встречается раньше конца списка")
	}
	stopped := VM{Name: "vm-01", Resources: &Resources{2, 4096, 12}, Proxy: true, StatusKnown: true}
	if actions := vmActions(stopped); actions[0].target != "vm-up" || choiceIndex(actions, "vm-stop") >= 0 {
		t.Fatalf("у остановленной ВМ первым идёт запуск, остановки нет: %+v", actions)
	}
	cases := []struct {
		keys     []string
		expected int
	}{
		{[]string{"\r"}, 0},
		{[]string{"\x1b[B", "\x1b[B", "\r"}, 2},
		{[]string{"\x1b[B", "\x1b[A", "\n"}, 0},
		// Курсор останавливается на краях, а не перескакивает через них.
		{[]string{"\x1b[A", "\x1b[A", "\r"}, 0},
		{append(repeatKey("\x1b[B", 20), "\r"), len(actions) - 1},
		{[]string{"\x1b"}, -1},
		{[]string{"\x1d"}, -1},
		// Буквы не двигают курсор и не закрывают список: прежние j, k и q
		// (и русские о, л, й) больше ничего не делают.
		{[]string{"j", "о", "k", "л", "q", "й", "\r"}, 0},
		{append(keyboardLetters(), "\r"), 0},
		{[]string{"\x1b[B", "k", "л", "\r"}, 1},
	}
	for _, test := range cases {
		typeKeys(t, test.keys...)
		output := &strings.Builder{}
		index, err := chooseScreen("действия", vmActions(running), streams{output: output})
		if err != nil || index != test.expected {
			t.Fatalf("клавиши %q: пункт %d %v, ожидался %d", test.keys, index, err, test.expected)
		}
		if !strings.HasPrefix(output.String(), clearFrame) {
			t.Fatal("список действий должен рисоваться на чистом кадре")
		}
	}
}

// Имя ВМ вводится в кадре меню; ошибка показывается под полем.
func TestAliasScreen(t *testing.T) {
	vm := VM{Name: "vm-01", Alias: "старое"}
	typeInput(t, "\x15", strings.Repeat("я", 40), "\r", "\x15", "Проверка Git", "\r")
	output := &strings.Builder{}
	alias, ok, err := aliasScreen(vm, streams{output: output})
	if err != nil || !ok || alias != "Проверка Git" {
		t.Fatalf("имя %q %v %v", alias, ok, err)
	}
	if !strings.Contains(output.String(), "длиннее 32") {
		t.Fatal("ошибка длины должна быть видна под полем")
	}
	typeInput(t, "\x1b")
	if _, ok, err := aliasScreen(vm, streams{output: io.Discard}); ok || err != nil {
		t.Fatal("Esc не должен менять имя")
	}
}

// Справка меню называет /settings, прежние имена и то, что буквы ничего не
// запускают; прежних букв-сокращений в ней нет.
func TestMenuHelpListsCommands(t *testing.T) {
	text := strings.Join(menuHelp(), "\n")
	for _, expected := range []string{"/settings", "/git, /vm и /proxy", "Enter только подтверждает",
		"одиночные буквы ничего не запускают", "«Отмене»"} {
		if !strings.Contains(text, expected) {
			t.Fatalf("в справке нет %q", expected)
		}
	}
	if strings.Contains(text, "e прокси") || strings.Contains(text, "s остановить") {
		t.Fatalf("в справке остались буквы-сокращения:\n%s", text)
	}
	// Ни справка, ни подсказки не предлагают прежние j, k и q.
	shown := text + "\n" + helpText + "\n" + strings.Join(hints, "\n") + "\n" + strings.Join(sessionHints, "\n")
	for _, stale := range []string{"j k", "j и k", "q — выход", "q выход", "q или"} {
		if strings.Contains(shown, stale) {
			t.Fatalf("в справке или подсказках осталось %q", stale)
		}
	}
	if !strings.Contains(text, "/quit") || !strings.Contains(strings.Join(hints, "\n"), "/quit") {
		t.Fatal("выход должен называться командой /quit")
	}
	if !strings.Contains(helpText, "/settings [VM]") || !strings.Contains(helpText, "Прежние /git, /vm и /proxy") ||
		!strings.Contains(helpText, "atrice bot") || !strings.Contains(text, "/bot") || version != "0.1.25" {
		t.Fatal("справка CLI и версия должны описывать 0.1.25")
	}
}

// repeatKey — одно нажатие count раз подряд.
func repeatKey(key string, count int) []string {
	keys := make([]string, count)
	for index := range keys {
		keys[index] = key
	}
	return keys
}

// Правило проекта GitLab совпадает с manage.sh: 2–20 сегментов по 1–255
// символов. Прежняя одна регулярка не компилировалась в RE2 и роняла пакет
// при запуске.
func TestGitlabProjectMatchesManageRule(t *testing.T) {
	long := strings.Repeat("a", 255)
	cases := map[string]bool{
		"group/project":                true,
		"group/sub/project":            true,
		"_g/p.x-1":                     true,
		long + "/" + long:              true,
		"project":                      false,
		"group/":                       false,
		"/project":                     false,
		"group//project":               false,
		".group/project":               false,
		"group/" + long + "a":          false,
		strings.Repeat("a/", 19) + "a": true,
		strings.Repeat("a/", 20) + "a": false,
	}
	for project, want := range cases {
		if got := gitlabProjectValid(project); got != want {
			t.Errorf("%q: получили %v, ожидали %v", project, got, want)
		}
	}
}
