package main

import (
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func vmDir(t *testing.T) string {
	t.Helper()
	return filepath.Join(os.Getenv("V2_STATE_DIR"), "vm-01")
}

// Подписи хранятся по точному идентификатору; испорченные записи и файл
// не роняют экран, снятие подписи удаляет её, файл закрыт от других.
func TestSessionLabelsStore(t *testing.T) {
	dir := t.TempDir()
	if err := writeSessionLabel(dir, firstAudit, &sessionLabel{Name: "Аудит Git-шлюза", Origin: labelRenamed}); err != nil {
		t.Fatal(err)
	}
	if got := readSessionLabels(dir)[firstAudit].Name; got != "Аудит Git-шлюза" {
		t.Fatalf("подпись не прочитана: %q", got)
	}
	info, err := os.Stat(filepath.Join(dir, sessionNamesFile))
	if err != nil || info.Mode().Perm() != 0o600 {
		t.Fatalf("права файла подписей: %v %v", info.Mode(), err)
	}
	if err := writeSessionLabel(dir, firstAudit, nil); err != nil || len(readSessionLabels(dir)) != 0 {
		t.Fatalf("подпись не снята: %v %v", readSessionLabels(dir), err)
	}
	os.WriteFile(filepath.Join(dir, sessionNamesFile), []byte(`{"not-an-id":{"name":"x","origin":"rename"},`+
		`"`+secondAudit+`":{"name":"a\u001b","origin":"rename"}}`), 0o600)
	if len(readSessionLabels(dir)) != 0 {
		t.Fatal("неподходящие подписи прочитаны")
	}
	os.WriteFile(filepath.Join(dir, sessionNamesFile), []byte("испорчено"), 0o600)
	if len(readSessionLabels(dir)) != 0 {
		t.Fatal("испорченный файл должен читаться как пустой")
	}
	for name, valid := range map[string]bool{"": true, "Аудит Git-шлюза": true,
		strings.Repeat("я", 48): true, strings.Repeat("я", 49): false, "a\tb": false} {
		if validSessionName(name) != valid {
			t.Fatalf("%q: ожидалось %v", name, valid)
		}
	}
	id, err := newConversationID()
	if err != nil || !conversationID.MatchString(id) {
		t.Fatalf("идентификатор нового разговора: %q %v", id, err)
	}
}

func namedChoice(t *testing.T, root string, keys []string, input ...string) (sessionChoice, string) {
	t.Helper()
	typeKeys(t, keys...)
	typeInput(t, input...)
	output := &strings.Builder{}
	console := streams{output: output, errors: io.Discard}
	choice, err := sessionsScreenChoice(root, "vm-01", console, console)
	if err != nil && err != io.EOF {
		t.Fatal(err)
	}
	return choice, output.String()
}

// Создание с именем: имя уходит штатно (--name через SESSION_TITLE) вместе с
// заранее известным идентификатором разговора, а подпись при создании
// показывает имя в списке сразу.
func TestCreateSessionWithName(t *testing.T) {
	root := twoAudits(t)
	choice, screen := namedChoice(t, root, []string{"/", "\r"}, "Аудит Git-шлюза\r")
	if !strings.Contains(screen, "новая сессия Claude") || !strings.Contains(screen, "Esc отмена") {
		t.Fatalf("строка имени не показана:\n%s", screen)
	}
	if choice.target != "vm-session-new" || choice.title != "Аудит Git-шлюза" ||
		!conversationID.MatchString(choice.created) || !strings.HasPrefix(choice.session, "claude-") {
		t.Fatalf("выбрано %+v", choice)
	}
	label := readSessionLabels(vmDir(t))[choice.created]
	if label.Name != "Аудит Git-шлюза" || label.Origin != labelCreated || label.Session != choice.session {
		t.Fatalf("подпись при создании: %+v", label)
	}
	project, log := fakeProject(t, 0)
	console, _, _ := quietStreams("")
	if !menuTargetWith(project, choice.target, VM{Name: "vm-01"}, "", choice.session, choice.environment(), console) {
		t.Fatal("цель отказала")
	}
	recorded, _ := os.ReadFile(log)
	for _, expected := range []string{"target=vm-session-new\n", "RESUME=" + choice.session + "\n",
		"SESSION_ID=" + choice.created + "\n", "SESSION_TITLE=Аудит Git-шлюза\n"} {
		if !strings.Contains(string(recorded), expected) {
			t.Fatalf("manage.sh не получил %q:\n%s", expected, recorded)
		}
	}
}

// Esc отменяет создание целиком, пустое имя создаёт сессию без имени и без
// подписи.
func TestCreateSessionCancelAndEmptyName(t *testing.T) {
	root := twoAudits(t)
	choice, screen := namedChoice(t, root, []string{"/", "\r", "\x1b"}, "Черновик", "\x1b")
	if choice.target != "" || !strings.Contains(screen, "создание отменено") {
		t.Fatalf("отмена не сработала: %+v\n%s", choice, screen)
	}
	if _, err := os.Stat(filepath.Join(vmDir(t), sessionNamesFile)); err == nil {
		t.Fatal("отменённое создание записало подпись")
	}
	choice, _ = namedChoice(t, root, []string{"/", "\r"}, "   \r")
	if choice.target != "vm-session-new" || choice.title != "" || choice.created == "" {
		t.Fatalf("пустое имя: %+v", choice)
	}
	if len(readSessionLabels(vmDir(t))) != 0 {
		t.Fatal("пустое имя не должно записывать подпись")
	}
}

// Переименование завершённой сессии: подпись Atrice по точному ID, видна в
// строке и в описании выбранной; Esc ничего не меняет; пустое имя снимает
// подпись, и снова видно штатное имя Claude.
func TestRenameFinishedSession(t *testing.T) {
	root := twoAudits(t)
	_, screen := namedChoice(t, root, []string{"\x1b[B", "/", "\x1b[B", "\r", "\x1b"}, "\x15", "Ревью шлюза\r")
	if !strings.Contains(screen, "переименовать сессию") || !strings.Contains(screen, "Переименовать выбранную") ||
		!strings.Contains(screen, "/ действия") {
		t.Fatalf("переименование не видно в интерфейсе:\n%s", screen)
	}
	label := readSessionLabels(vmDir(t))[firstAudit]
	if label.Name != "Ревью шлюза" || label.Origin != labelRenamed {
		t.Fatalf("подпись: %+v", label)
	}
	if !strings.Contains(screen, "«Ревью шлюза» (подпись Atrice) · завершена\r\n  разговор "+firstAudit) {
		t.Fatalf("новое имя не показано:\n%s", screen)
	}
	namedChoice(t, root, []string{"\x1b[B", "/", "\x1b[B", "\r", "\x1b"}, "\x15", "Другое", "\x1b")
	if readSessionLabels(vmDir(t))[firstAudit].Name != "Ревью шлюза" {
		t.Fatal("отмена переименования изменила имя")
	}
	_, screen = namedChoice(t, root, []string{"\x1b[B", "/", "\x1b[B", "\r", "\x1b"}, "\x15", "\r")
	if _, known := readSessionLabels(vmDir(t))[firstAudit]; known || !strings.Contains(screen, "подпись снята") ||
		!strings.Contains(screen, "«Аудит Git-шлюза» (имя Claude)") {
		t.Fatalf("пустое имя не сняло подпись:\n%s", screen)
	}
}

// Одинаковые имена: оба разговора названы одинаково и различаются полным
// идентификатором; Enter продолжает ровно выбранный.
func TestSameNamesStayDistinct(t *testing.T) {
	root := twoAudits(t)
	writeSessionLabel(vmDir(t), secondAudit, &sessionLabel{Name: "Ревью", Origin: labelRenamed})
	writeSessionLabel(vmDir(t), firstAudit, &sessionLabel{Name: "Ревью", Origin: labelRenamed})
	choice, screen := namedChoice(t, root, []string{"\x1b[B", "\x1b[B", "\r"})
	if strings.Count(screen, "Ревью") < 2 || !strings.Contains(screen, "разговор "+secondAudit) {
		t.Fatalf("одинаковые имена не различимы:\n%s", screen)
	}
	if choice.conversation != secondAudit || choice.target != "vm-session-resume" {
		t.Fatalf("выбрано %+v", choice)
	}
}

// Старая сессия без имени: «без имени», но с каталогом и идентификатором.
func TestOldSessionWithoutName(t *testing.T) {
	root, _ := runningGuest(t, liveFixture(liveEmpty, ""))
	fakeDirect(t, root, directReady)
	fakeHistory(t, root, historyFixture(conversationJSON(firstAudit, conversationFinished, "", "", 1)))
	_, screen := namedChoice(t, root, []string{"\x1b"})
	if !strings.Contains(screen, "без имени") || !strings.Contains(screen, "выбрано: без имени · завершена\r\n  разговор "+firstAudit) {
		t.Fatalf("старая сессия:\n%s", screen)
	}
}

// Имя сохраняется после закрытия: пока транскрипта нет, живая сессия
// узнаётся по подписи при создании, а после закрытия тот же разговор в
// истории показан тем же именем и продолжается по своему идентификатору.
func TestNameSurvivesClose(t *testing.T) {
	root, _ := runningGuest(t, liveFixture(liveLive, `{"name":"claude-0123456789abcdef","created":1,`+
		`"attached":false,"command":"claude"}`))
	fakeDirect(t, root, directReady)
	writeSessionLabel(vmDir(t), firstAudit, &sessionLabel{Name: "Аудит Git-шлюза", Origin: labelCreated,
		Session: "claude-0123456789abcdef"})
	_, screen := namedChoice(t, root, []string{"\x1b"})
	if !strings.Contains(screen, "«Аудит Git-шлюза» (имя при создании) · живая\r\n  разговор "+firstAudit) {
		t.Fatalf("живая сессия без транскрипта:\n%s", screen)
	}
	fakeChannel(t, root, liveFixture(liveEmpty, ""))
	fakeHistory(t, root, historyFixture(conversationJSON(firstAudit, conversationFinished, "", "", 5)))
	choice, screen := namedChoice(t, root, []string{"\r"})
	if !strings.Contains(screen, "«Аудит Git-шлюза» (имя при создании) · завершена") {
		t.Fatalf("имя потерялось после закрытия:\n%s", screen)
	}
	if choice.conversation != firstAudit {
		t.Fatalf("после закрытия выбрано %+v", choice)
	}
}

// Смена имени внутри Claude (/rename) видна вместо имени при создании, а
// переименование из Atrice главнее штатного.
func TestNamePrecedence(t *testing.T) {
	item := sessionItem{conversation: &Conversation{ID: firstAudit, Name: "Из Claude"}}
	labels := map[string]sessionLabel{firstAudit: {Name: "При создании", Origin: labelCreated}}
	if name, _ := item.itemName(labels); name != "Из Claude" {
		t.Fatalf("штатное имя должно сменить имя при создании: %q", name)
	}
	labels[firstAudit] = sessionLabel{Name: "Из Atrice", Origin: labelRenamed}
	if name, _ := item.itemName(labels); name != "Из Atrice" {
		t.Fatalf("переименование Atrice главнее: %q", name)
	}
}

// Claude в госте не принял --session-id: разговор записан под своим ID.
// Подпись при создании переезжает на него по сессии tmux, чтобы имя пережило
// закрытие.
func TestLabelFollowsRealConversation(t *testing.T) {
	root, _ := runningGuest(t, liveFixture(liveLive, `{"name":"claude-0123456789abcdef","created":1,`+
		`"attached":false,"command":"claude"}`))
	fakeDirect(t, root, directReady)
	writeSessionLabel(vmDir(t), secondAudit, &sessionLabel{Name: "Аудит", Origin: labelCreated,
		Session: "claude-0123456789abcdef"})
	fakeHistory(t, root, historyFixture(
		conversationJSON(firstAudit, conversationLive, "claude-0123456789abcdef", "", 5)))
	namedChoice(t, root, []string{"\x1b"})
	labels := readSessionLabels(vmDir(t))
	if labels[firstAudit].Name != "Аудит" || len(labels) != 1 {
		t.Fatalf("подпись не перенесена: %+v", labels)
	}
}

// Живую сессию, чей разговор ещё неизвестен, переименовать нечем: это
// объясняется, ничего не записывается.
func TestRenameLiveWithoutConversation(t *testing.T) {
	root, _ := runningGuest(t, liveFixture(liveLive, liveSessionFixture))
	_, screen := namedChoice(t, root, []string{"/", "\x1b[B", "\r", "\x1b"})
	if !strings.Contains(screen, "разговор ещё неизвестен") {
		t.Fatalf("нет объяснения:\n%s", screen)
	}
	if _, err := os.Stat(filepath.Join(vmDir(t), sessionNamesFile)); err == nil {
		t.Fatal("подпись записана без разговора")
	}
}

// Живую сессию с известным разговором переименовывают так же, по ID.
func TestRenameLiveSession(t *testing.T) {
	root := twoAudits(t)
	namedChoice(t, root, []string{"/", "\x1b[B", "\r", "\x1b"}, "Живой аудит\r")
	label := readSessionLabels(vmDir(t))[liveTalk]
	if label.Name != "Живой аудит" || label.Session != "20261123T0915-9f3c" {
		t.Fatalf("подпись живой: %+v", label)
	}
}

// Подпись Atrice переживает resume: разговор продолжен в новой сессии tmux,
// а подпись записана ещё с прежней, и строка показывает то же имя уже живой.
// Рядом три статуса — «живая» (Online), «завершена» (Offline) и «статус
// неизвестен» (Unknown) — различимы текстом. Enter на живой подключается к
// её сессии tmux, а не к одноимённому завершённому разговору.
func TestRenamedNameSurvivesResumeAndStatusesDiffer(t *testing.T) {
	const resumed = "claude-0123456789abcdef"
	root, _ := runningGuest(t, liveFixture(liveLive, `{"name":"`+resumed+`","created":1764000200,`+
		`"attached":false,"command":"claude"}`))
	fakeDirect(t, root, directReady)
	fakeHistory(t, root, historyFixture(
		conversationJSON(firstAudit, conversationLive, resumed, "Аудит Git-шлюза", 1764000300),
		conversationJSON(secondAudit, conversationFinished, "", "Аудит Git-шлюза", 1764000010),
		conversationJSON(liveTalk, conversationUnknown, "", "", 1764000005),
	))
	writeSessionLabel(vmDir(t), firstAudit, &sessionLabel{Name: "Ревью шлюза", Origin: labelRenamed,
		Session: "20261123T0915-9f3c"})
	_, screen := namedChoice(t, root, []string{"\x1b[B", "\x1b[B", "\x1b"})
	for _, selected := range []string{
		"выбрано: «Ревью шлюза» (подпись Atrice) · живая\r\n  разговор " + firstAudit,
		"выбрано: «Аудит Git-шлюза» (имя Claude) · завершена\r\n  разговор " + secondAudit,
		"выбрано: без имени · статус неизвестен\r\n  разговор " + liveTalk,
	} {
		if !strings.Contains(screen, selected) {
			t.Fatalf("нет строки %q:\n%s", selected, screen)
		}
	}
	choice, _ := namedChoice(t, root, []string{"\r"})
	expected := sessionChoice{target: "vm-session-direct", session: resumed}
	if choice != expected {
		t.Fatalf("выбрано %+v, ожидалось %+v", choice, expected)
	}
}
