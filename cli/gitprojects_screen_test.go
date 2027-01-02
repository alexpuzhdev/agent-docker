package main

import (
	"bufio"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// gitProjectsBranchFixture - проекты с веткой записи, базой и ветками
// чтения; поле token в ответ контракта не входит и показано быть не может.
const gitProjectsBranchFixture = `{"limit": 16, "projects": [
 {"alias": "backend", "provider": "gitlab", "origin": "https://gitlab.example.invalid", "repository": "group/core-api",
  "write": true, "writeBranch": "agent/pilot", "baseBranch": "main",
  "readBranches": {"reference": "release/test", "docs": "docs/main"},
  "guestUrl": "http://git.agent-docker.test/backend.git", "state": "ok", "served": true, "writeOpen": true,
  "lastSuccess": "2026-12-01T09:00:00Z", "lastAttempt": "2026-12-01T09:00:00Z", "reason": null,
  "ca": false, "syncRequired": false},
 {"alias": "frontend", "provider": "github", "origin": "https://github.example.invalid", "repository": "owner/web-ui",
  "write": false, "writeBranch": "", "readBranches": {}, "guestUrl": "http://git.agent-docker.test/frontend.git",
  "state": "revoked", "served": false, "writeOpen": false, "lastSuccess": null, "lastAttempt": "2026-12-01T10:00:00Z",
  "reason": "denied", "ca": false, "syncRequired": false}]}`

// Ветки проекта: запись, база и чтение по алфавиту имени; у проекта только
// для чтения без веток строки веток нет.
func TestGitProjectLinesShowBranches(t *testing.T) {
	list, err := parseGitProjects([]byte(gitProjectsBranchFixture))
	if err != nil {
		t.Fatal(err)
	}
	text := strings.Join(gitProjectLines(list), "\n")
	expected := "  ветки: запись agent/pilot · база main · чтение docs=docs/main, reference=release/test"
	if !strings.Contains(text, expected) {
		t.Fatalf("нет строки веток %q в\n%s", expected, text)
	}
	if strings.Count(text, "ветки:") != 1 {
		t.Fatalf("строка веток у проекта без веток:\n%s", text)
	}
	for _, expected := range []string{"доступ отозван провайдером", "гостю: не выдаётся",
		"причина: провайдер подтвердил отказ", "последняя проверенная копия: нет"} {
		if !strings.Contains(text, expected) {
			t.Fatalf("нет %q в\n%s", expected, text)
		}
	}
	// Ветка записи без включённой записи не показывается: гость в неё не пишет.
	project := list.Projects[0]
	project.Write = false
	if branches := gitProjectBranches(project); strings.Contains(branches, "agent/pilot") {
		t.Fatalf("ветка записи при выключенной записи: %q", branches)
	}
}

// projectsMenu - меню с работающей vm-01. multi переводит ВМ в
// многопроектный режим; answer - ответ vm-git-projects list (пустой -
// отказ с сообщением в stderr). Возвращает проход и журнал вызовов каталога.
func projectsMenu(t *testing.T, multi bool, answer string, presses ...string) (menuRun, string) {
	t.Helper()
	root, log := runningGuest(t, liveFixture(liveLive, liveSessionFixture))
	if multi {
		private := filepath.Join(os.Getenv("V2_STATE_DIR"), "vm-01", "git-host-private")
		if err := os.MkdirAll(private, 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(private, "projects.json"), []byte("[]\n"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	calls := filepath.Join(root, "projects-calls.log")
	answerFile := filepath.Join(root, "projects.json")
	if answer != "" {
		if err := os.WriteFile(answerFile, []byte(answer), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	// Цель каталога читающая: отвечает файлом и пишет свой журнал, не
	// затирая журнал меняющих целей.
	script := filepath.Join(root, manageScript)
	original, err := os.ReadFile(script)
	if err != nil {
		t.Fatal(err)
	}
	handler := "if test \"$1\" = vm-git-projects; then\n" +
		"  printf '%s VM=%s\\n' \"$*\" \"$VM\" >> " + calls + "\n" +
		"  cat " + answerFile + " 2>/dev/null && exit 0\n" +
		"  printf 'Каталог проектов vm-01 не прочитан.\\n' >&2\n  exit 1\n" +
		"fi\n"
	body := strings.Replace(string(original), "\n", "\n"+handler, 1)
	if err := os.WriteFile(script, []byte(body), 0o700); err != nil {
		t.Fatal(err)
	}
	typeMenu(t, presses...)
	output := &lockedBuffer{}
	console := streams{input: bufio.NewReader(strings.NewReader("")), output: output, errors: io.Discard}
	screen := &fakeTerminal{}
	code := menuLoop(root, console, screen)
	recorded, _ := os.ReadFile(log)
	called, _ := os.ReadFile(calls)
	return menuRun{code: code, targets: screen.targets, output: output.String(), log: string(recorded)}, string(called)
}

// toGitItem - /settings и пункт Git-шлюз, второй после Прокси.
func toGitItem() []string {
	return []string{"/", "settings\r", "\x1b[B", "\r"}
}

// Многопроектный режим: /settings / Git-шлюз сразу показывает список
// проектов с состоянием и ветками, без формы одиночного режима; Esc
// возвращает в /settings на тот же пункт.
func TestSettingsGitOpensProjectListInMultiMode(t *testing.T) {
	run, calls := projectsMenu(t, true, gitProjectsBranchFixture, append(toGitItem(), "\x1b")...)
	screen := run.output
	if !strings.Contains(screen, "Git-проекты") {
		t.Fatal("список Git-проектов не открылся")
	}
	for _, expected := range []string{"vm-01: Git-проекты", "Проектов: 2 из 16", "backend", "frontend", "синхронизирован",
		"GitLab https://gitlab.example.invalid: group/core-api", "чтение и запись в work",
		"ветки: запись agent/pilot · база main", "доступ отозван провайдером", "Esc назад"} {
		if !strings.Contains(screen, expected) {
			t.Fatalf("в списке нет %q:\n%s", expected, run.lastFrame())
		}
	}
	if strings.Contains(run.output, "Сохранить") || strings.Contains(run.output, "vm-01: Git-шлюз") {
		t.Fatalf("в многопроектном режиме открылась форма одиночного:\n%s", run.lastFrame())
	}
	if calls != "vm-git-projects list VM=vm-01\n" {
		t.Fatalf("вызовы каталога: %q", calls)
	}
	if frame := run.lastFrame(); !strings.Contains(frame, ": настройки") || !strings.Contains(frame, "> Git-шлюз") {
		t.Fatalf("Esc из списка не вернул в /settings на Git-шлюз:\n%s", frame)
	}
	if run.log != "" || len(run.targets) != 0 || run.code != 0 {
		t.Fatalf("список запустил %v, журнал %q, код %d", run.targets, run.log, run.code)
	}
	// /git ведёт туда же, Enter перечитывает список.
	run, calls = projectsMenu(t, true, gitProjectsBranchFixture, "/", "git\r", "\r")
	if !strings.Contains(run.output, "vm-01: Git-проекты") || strings.Count(calls, "vm-git-projects list") != 2 {
		t.Fatalf("/git и Enter: вызовы %q:\n%s", calls, run.lastFrame())
	}
}

// Отказ каталога остаётся на экране списка с причиной, а не уводит в форму
// одиночного режима.
func TestSettingsGitProjectListShowsRefusal(t *testing.T) {
	run, _ := projectsMenu(t, true, "", append(toGitItem(), "x")...)
	frame := run.lastFrame()
	if !strings.Contains(frame, "vm-01: Git-проекты") ||
		!strings.Contains(frame, "Список проектов не получен: Каталог проектов vm-01 не прочитан.") {
		t.Fatalf("отказ не показан:\n%s", frame)
	}
	run, _ = projectsMenu(t, true, `{"limit": 16, "projects": [{"alias": "p1", "state": "maybe"}]}`,
		append(toGitItem(), "x")...)
	if !strings.Contains(run.lastFrame(), "ответ каталога Git-проектов некорректен") {
		t.Fatalf("непонятный ответ не отклонён:\n%s", run.lastFrame())
	}
}

// Одиночный режим не изменился: пункт открывает прежний экран со статусом и
// формой, каталог проектов не спрашивается.
func TestSettingsGitKeepsSingleScreen(t *testing.T) {
	run, calls := projectsMenu(t, false, gitProjectsBranchFixture, toGitItem()...)
	if !strings.Contains(run.output, "vm-01: Git-шлюз") || strings.Contains(run.output, "Git-проекты") {
		t.Fatalf("одиночный режим открыл не прежний экран:\n%s", run.lastFrame())
	}
	if calls != "" {
		t.Fatalf("в одиночном режиме спрошен каталог: %q", calls)
	}
}

// Кадр списка не выше и не шире окна; длинный список листается стрелками до
// последней строки и не дальше.
func TestGitProjectsViewFitsAndScrolls(t *testing.T) {
	list, err := parseGitProjects([]byte(gitProjectsBranchFixture))
	if err != nil {
		t.Fatal(err)
	}
	view := gitProjectsView{vm: VM{Name: "vm-01"}, lines: gitProjectLines(list)}
	frame := view.render(40, 8)
	rows := strings.Split(frame, "\r\n")
	if len(rows) > 8 {
		t.Fatalf("кадр из %d строк:\n%s", len(rows), frame)
	}
	for _, row := range rows {
		if visibleWidth(row) > 40 {
			t.Fatalf("строка шире окна: %q", row)
		}
	}
	if !strings.Contains(frame, "Стрелки листать") {
		t.Fatalf("у длинного списка нет подсказки листания:\n%s", frame)
	}
	view.offset = len(view.lines) - view.space(8)
	if last := view.lines[len(view.lines)-1]; !strings.Contains(view.render(200, 8), strings.TrimSpace(last)) {
		t.Fatalf("последняя строка недостижима:\n%s", view.render(200, 8))
	}
}

func TestGitProjectsLongBranchesRemainReadable(t *testing.T) {
	list, err := parseGitProjects([]byte(gitProjectsBranchFixture))
	if err != nil {
		t.Fatal(err)
	}
	view := gitProjectsView{lines: gitProjectLines(list)}
	view.offset = 1000
	if frame := view.render(40, 40); !strings.Contains(frame, "reference=release/test") || view.offset != 0 {
		t.Fatalf("Ветка чтения недоступна на узком экране:\n%s", frame)
	}
}

func TestGitProjectsOpenAndAddWithHiddenToken(t *testing.T) {
	token := strings.Repeat("x", 24)
	keys := append(toGitItem(), "\x10", "\t", "\r", "api", "\r", "\r", "owner/orders", "\r",
		"team", "\r", "\r", "release/*", "\r", "feat/*, fix/*", "\r", token, "\r", "\x1b[B", "\r", "\x1b")
	run, calls := projectsMenu(t, false, `{"limit":16,"projects":[]}`, keys...)
	if !strings.Contains(calls, "vm-git-projects add VM=vm-01") ||
		!strings.Contains(run.output, "Сохранить проект api") || strings.Contains(run.output+calls, token) {
		t.Fatalf("Проект не отправлен через форму или токен попал в вывод, вызовы %q", calls)
	}
}

func TestGitProjectHiddenReplacement(t *testing.T) {
	start := append(toGitItem(), "\t")
	for i := 0; i < 8; i++ {
		start = append(start, "\x1b[B")
	}
	start = append(start, "\r", "\r", "private-fragment", "\r")
	keys := append(start, "safe-fragment", "\r", "\x1b[B", "\r", "\x1b")
	run, calls := projectsMenu(t, true, gitProjectsBranchFixture, keys...)
	if !strings.Contains(calls, "vm-git-projects rules backend replace VM=vm-01") ||
		strings.Contains(run.output+calls, "private-fragment") || strings.Contains(run.output+calls, "safe-fragment") {
		t.Fatal("Проверьте выбор проекта и скрытый ввод замены")
	}
	run, calls = projectsMenu(t, true, gitProjectsBranchFixture, append(start, "private-fragment", "\r", "\x1b")...)
	if strings.Contains(calls, " rules ") || !strings.Contains(run.output, "Замена не должна содержать") {
		t.Fatal("Одинаковые значения должны отклоняться до записи")
	}
	answer := strings.Replace(gitProjectsBranchFixture, `"alias": "backend"`, `"alias": "backend", "replacementCount": 2`, 1)
	run, _ = projectsMenu(t, true, answer, append(toGitItem(), "\x1b")...)
	if !strings.Contains(run.output, "замен в фильтре: 2") {
		t.Fatal("При повторном открытии не видно числа замен")
	}
}

func TestGitWorkspaceAndReviewMenu(t *testing.T) {
	keys := append(toGitItem(), "\t")
	keys = append(keys, repeatKey("\x1b[B", 9)...)
	save := append(keys, "\r", "\r", "suite", "\r", "work", "\r", "\x1b[B", "\r", "\x1b")
	run, calls := projectsMenu(t, true, gitProjectsBranchFixture, save...)
	if !strings.Contains(calls, "vm-git-projects update backend VM=vm-01") ||
		!strings.Contains(run.output, "atrice workspace backend") {
		t.Fatal("Папка не сохранена для выбранного проекта")
	}
	stored := strings.Replace(gitProjectsBranchFixture, `"alias": "backend"`,
		`"alias": "backend", "workspace": "suite", "taskBranch": "work"`, 1)
	review := append(keys, "\x1b[B", "\r", "\r", "\r", "\x1b")
	run, calls = projectsMenu(t, true, stored, review...)
	if !strings.Contains(run.output, "~/tasks/suite/work/backend") ||
		!strings.Contains(calls, "vm-git-projects review backend work VM=vm-01") {
		t.Fatal("Проверка должна использовать сохранённую ветку проекта")
	}
}

func TestGitProjectEditRemoveAndCancel(t *testing.T) {
	start := append(toGitItem(), "\t", "\x1b[B")
	edit := append(start, "\r", "\r", "\r", "\r", "\r", "\r", "\r", "\r", "\r", "\r", "\r", "\x1b[B", "\r", "\x1b")
	run, calls := projectsMenu(t, true, gitProjectsBranchFixture, edit...)
	if !strings.Contains(calls, "vm-git-projects update backend") || !strings.Contains(run.output, "Имена веток заменят прежние алиасы") {
		t.Fatalf("Не подтверждён переход на имена веток, вызовы %q", calls)
	}
	remove := append(start, "\x1b[B", "\r", "\r")
	_, calls = projectsMenu(t, true, gitProjectsBranchFixture, append(remove, "\r", "\x1b")...)
	if strings.Contains(calls, " remove ") {
		t.Fatal("Удаление по умолчанию")
	}
	_, calls = projectsMenu(t, true, gitProjectsBranchFixture, append(remove, "\x1b[B", "\r", "\x1b")...)
	if !strings.Contains(calls, "vm-git-projects remove backend") {
		t.Fatalf("Не удалён выбранный проект, вызовы %q", calls)
	}
}

func TestGitProjectRulesShowAccessOnlyWithWriter(t *testing.T) {
	list, err := parseGitProjects([]byte(`{"limit":16,"writerRunning":false,"projects":[
        {"alias":"api","profile":"team","state":"ok","baseBranch":"test",
         "served":true,"write":true,"writeOpen":true,
         "branchRules":{"read":["release/*"],"write":["feat/*","fix/*"]}}]}`))
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Join(gitProjectLines(list), "\n")
	for _, want := range []string{"только чтение", "профиль team", "база test", "запись feat/*, fix/*", "чтение release/*",
		"Ветки записи видны и при отключённом push"} {
		if !strings.Contains(lines, want) {
			t.Fatalf("нет %q в %s", want, lines)
		}
	}
	*list.WriterRunning = true
	if !strings.Contains(strings.Join(gitProjectLines(list), "\n"), "чтение и запись по правилам") {
		t.Fatal("Нет доступа к записи")
	}
}

func TestSettingsGitProjectionGate(t *testing.T) {
	keys := append(toGitItem(), "\t")
	keys = append(keys, repeatKey("\x1b[B", 11)...)
	keys = append(keys, "\r", "\r")
	run, calls := projectsMenu(t, true, gitProjectsBranchFixture, append(keys, "\r", "\x1b")...)
	if !strings.Contains(run.output, "Включить проверку проекции для backend") || strings.Contains(calls, " update ") {
		t.Fatal("Проверку нельзя менять без подтверждения")
	}
	save := append(keys, "\x1b[B", "\r", "\x1b")
	run, calls = projectsMenu(t, true, gitProjectsBranchFixture, save...)
	if strings.Count(calls, "vm-git-projects update backend VM=vm-01") != 1 ||
		!strings.Contains(run.output, "Синхронизируйте зеркала для применения проверки") {
		t.Fatal("Не сохранён явный выбор проекта")
	}
	stored := strings.Replace(gitProjectsBranchFixture, "\"alias\": \"backend\"",
		"\"alias\": \"backend\", \"projectionGate\": true", 1)
	run, calls = projectsMenu(t, true, stored, append(keys, "\x1b", "\x1b")...)
	if !strings.Contains(run.output, "проверка проекции: обязательна") ||
		!strings.Contains(run.output, "Отключить проверку проекции для backend") || strings.Contains(calls, " update ") {
		t.Fatal("Не видно сохранённого состояния или не работает отмена отключения")
	}
	list, err := parseGitProjects([]byte(stored))
	if err != nil {
		t.Fatal(err)
	}
	stopped := false
	list.WriterRunning = &stopped
	lines := strings.Join(gitProjectLines(list), "\n")
	if !strings.Contains(lines, "для чтения нужен обработчик хоста") || strings.Contains(lines, "гостю: только чтение") {
		t.Fatal("Остановленный обработчик не даёт доступ к проверяемому проекту")
	}
}
