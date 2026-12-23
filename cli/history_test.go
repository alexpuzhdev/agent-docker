package main

import (
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

// Разговоры для тестов истории: у первых двух одинаковые имя и каталог, и
// различает их только идентификатор.
const (
	firstAudit  = "aaaaaaaa-1111-4111-8111-111111111111"
	secondAudit = "bbbbbbbb-2222-4222-8222-222222222222"
	liveTalk    = "cccccccc-3333-4333-8333-333333333333"
	auditDir    = "/home/agent/projects/atrice"
)

func conversationJSON(id, status, session, name string, updated int) string {
	return `{"id":"` + id + `","cwd":"` + auditDir + `","updated":` + strconv.Itoa(updated) +
		`,"status":"` + status + `","session":"` + session + `","name":"` + name + `"}`
}

func historyFixture(entries ...string) string {
	return `{"api":1,"state":"history","liveKnown":true,"history":[` + strings.Join(entries, ",") + `]}`
}

// fakeHistory подкладывает ответ цели vm-sessions-history.
func fakeHistory(t *testing.T, root, report string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(root, "history.json"), []byte(report+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
}

// twoAudits — гость с прямым путём, одной живой сессией и двумя завершёнными
// разговорами с одинаковым именем «Аудит Git-шлюза».
func twoAudits(t *testing.T) string {
	t.Helper()
	root, _ := runningGuest(t, liveFixture(liveLive, liveSessionFixture))
	fakeDirect(t, root, directReady)
	fakeHistory(t, root, historyFixture(
		conversationJSON(liveTalk, conversationLive, "20261123T0915-9f3c", "", 1764000100),
		conversationJSON(firstAudit, conversationFinished, "", "Аудит Git-шлюза", 1764000050),
		conversationJSON(secondAudit, conversationFinished, "", "Аудит Git-шлюза", 1764000010),
	))
	return root
}

func screenChoice(t *testing.T, root string, keys ...string) (sessionChoice, string) {
	t.Helper()
	typeKeys(t, keys...)
	output := &strings.Builder{}
	console := streams{output: output, errors: io.Discard}
	choice, err := sessionsScreenChoice(root, "vm-01", console, console)
	if err != nil && err != io.EOF {
		t.Fatal(err)
	}
	return choice, output.String()
}

// Живая сессия и оба завершённых разговора видны с явным статусом; у
// одинаковых имён разные короткие идентификаторы, а Enter возобновляет ровно
// подсвеченный разговор по полному идентификатору и с его каталогом.
func TestHistoryTwoSameNamesResumeExactConversation(t *testing.T) {
	root := twoAudits(t)
	choice, screen := screenChoice(t, root, "\x1b[B", "\x1b[B", "\r")
	for _, expected := range []string{"online, подключена", "offline", "Аудит Git-шлюза",
		shortID(firstAudit), shortID(secondAudit), "~/projects/atrice"} {
		if !strings.Contains(screen, expected) {
			t.Fatalf("на экране нет %q:\n%s", expected, screen)
		}
	}
	// Живая сессия занимает одну строку: идущий в ней разговор не повторён
	// завершённой строкой.
	if strings.Count(screen, shortID(liveTalk)) == 0 || strings.Contains(screen, "вне tmux") {
		t.Fatalf("живой разговор показан неверно:\n%s", screen)
	}
	expected := sessionChoice{target: "vm-session-resume", conversation: secondAudit, dir: auditDir}
	if choice != expected {
		t.Fatalf("выбрано %+v, ожидалось %+v", choice, expected)
	}
	first, _ := screenChoice(t, root, "\x1b[B", "\r")
	if first.conversation != firstAudit {
		t.Fatalf("первый из одинаковых: %+v", first)
	}
}

// Разговор уходит в manage.sh только точным идентификатором и каталогом.
func TestResumeTargetCarriesExactConversation(t *testing.T) {
	root, log := fakeProject(t, 0)
	choice := sessionChoice{target: "vm-session-resume", conversation: secondAudit, dir: auditDir}
	console, _, errorsOutput := quietStreams("")
	if !menuTargetWith(root, choice.target, VM{Name: "vm-01"}, "", "", choice.environment(), console) {
		t.Fatalf("цель отказала: %s", errorsOutput)
	}
	recorded, err := os.ReadFile(log)
	if err != nil {
		t.Fatal(err)
	}
	expected := "target=vm-session-resume\nVM=vm-01\nCONVERSATION=" + secondAudit +
		"\nCONVERSATION_DIR=" + auditDir + "\n"
	if string(recorded) != expected {
		t.Fatalf("manage.sh получил:\n%s\nожидалось:\n%s", recorded, expected)
	}
	if !sessionTargets["vm-session-resume"] {
		t.Fatal("после возобновления список должен открываться без паузы")
	}
}

// Отказ возобновления (например, гость не подтвердил каталог) остаётся
// отказом цели, и экран задержится с сообщением.
func TestResumeFailureIsReported(t *testing.T) {
	root, _ := fakeProject(t, 1)
	console, _, _ := quietStreams("")
	choice := sessionChoice{target: "vm-session-resume", conversation: firstAudit, dir: auditDir}
	if menuTargetWith(root, choice.target, VM{Name: "vm-01"}, "", "", choice.environment(), console) {
		t.Fatal("отказ цели должен вернуться отказом")
	}
	if !pauseAfter(choice.target, false) {
		t.Fatal("отказ возобновления должен остаться на экране")
	}
}

// keysWithChange — клавиши, перед последней из которых гость меняется: так
// проверяется, что Enter опирается на свежий список, а не на старый кадр.
func keysWithChange(t *testing.T, change func(), keys ...string) {
	t.Helper()
	typeKeys(t, keys...)
	inner := readMenuKey
	count := 0
	readMenuKey = func() (rune, error) {
		count++
		if count == len(keys) {
			change()
		}
		return inner()
	}
}

// Закрытие: сессия закрылась, пока экран был открыт. Курсор держится за
// разговором, и Enter предлагает возобновить его, а не подключиться к
// несуществующей сессии.
func TestHistoryClosedSessionBecomesResumable(t *testing.T) {
	root := twoAudits(t)
	keysWithChange(t, func() {
		fakeChannel(t, root, liveFixture(liveEmpty, ""))
		fakeHistory(t, root, historyFixture(
			conversationJSON(liveTalk, conversationFinished, "", "", 1764000200),
			conversationJSON(firstAudit, conversationFinished, "", "Аудит Git-шлюза", 1764000050),
		))
	}, "\r")
	console := streams{output: io.Discard, errors: io.Discard}
	choice, err := sessionsScreenChoice(root, "vm-01", console, console)
	if err != nil {
		t.Fatal(err)
	}
	expected := sessionChoice{target: "vm-session-resume", conversation: liveTalk, dir: auditDir}
	if choice != expected {
		t.Fatalf("выбрано %+v, ожидалось %+v", choice, expected)
	}
}

// Повторный вход: завершённый разговор, который тем временем возобновили,
// не запускается вторым claude --resume — Enter подключается к его сессии.
func TestHistoryReentryAttachesInsteadOfDuplicate(t *testing.T) {
	root := twoAudits(t)
	keysWithChange(t, func() {
		fakeChannel(t, root, liveFixture(liveLive, liveSessionFixture+
			`,{"name":"resume-`+firstAudit+`","created":1764000300,"attached":false,"command":"claude"}`))
		fakeHistory(t, root, historyFixture(
			conversationJSON(liveTalk, conversationLive, "20261123T0915-9f3c", "", 1764000100),
			conversationJSON(firstAudit, conversationLive, "resume-"+firstAudit, "Аудит Git-шлюза", 1764000300),
			conversationJSON(secondAudit, conversationFinished, "", "Аудит Git-шлюза", 1764000010),
		))
	}, "\x1b[B", "\r")
	console := streams{output: io.Discard, errors: io.Discard}
	choice, err := sessionsScreenChoice(root, "vm-01", console, console)
	if err != nil {
		t.Fatal(err)
	}
	expected := sessionChoice{target: "vm-session-direct", session: "resume-" + firstAudit}
	if choice != expected {
		t.Fatalf("выбрано %+v, ожидалось %+v", choice, expected)
	}
}

// Разговор, идущий вне tmux Atrice, не возобновляется вторым запуском, а
// неизвестный статус при живых сессиях — тоже.
func TestHistoryRefusesPossibleDuplicates(t *testing.T) {
	root := twoAudits(t)
	fakeHistory(t, root, historyFixture(
		conversationJSON(firstAudit, conversationLive, "", "Аудит Git-шлюза", 1764000050)))
	choice, screen := screenChoice(t, root, "\x1b[B", "\r")
	if choice.target != "" || !strings.Contains(screen, "уже идёт вне сессий Atrice") ||
		!strings.Contains(screen, "online, вне tmux") {
		t.Fatalf("выбрано %+v:\n%s", choice, screen)
	}
	fakeHistory(t, root, `{"api":1,"state":"history","liveKnown":false,"history":[`+
		conversationJSON(firstAudit, conversationUnknown, "", "", 1764000050)+`]}`)
	choice, screen = screenChoice(t, root, "\x1b[B", "\r")
	if choice.target != "" || !strings.Contains(screen, "дубль исключить нельзя") ||
		!strings.Contains(screen, "· unknown") {
		t.Fatalf("выбрано %+v:\n%s", choice, screen)
	}
}

// Без прямого пути продолжить разговор нечем: это объясняется, ничего не
// запускается, а живые сессии работают как прежде.
func TestHistoryResumeNeedsDirectPath(t *testing.T) {
	root := twoAudits(t)
	fakeDirect(t, root, directAbsent)
	choice, screen := screenChoice(t, root, "\x1b[B", "\r")
	if choice.target != "" || !strings.Contains(screen, "только прямым путём") {
		t.Fatalf("выбрано %+v:\n%s", choice, screen)
	}
}

// Отмена: Esc во время проверки перед входом ничего не запускает и
// оставляет экран; следующий Esc закрывает его.
func TestHistoryEnterCheckCanBeCanceled(t *testing.T) {
	root := twoAudits(t)
	script, err := os.ReadFile(filepath.Join(root, marker))
	if err != nil {
		t.Fatal(err)
	}
	flag := filepath.Join(root, "slow")
	slow := strings.Replace(string(script), "if test \"$1\" = vm-sessions-history; then\n",
		"if test \"$1\" = vm-sessions-history; then\n  test -f "+flag+" && sleep 30\n", 1)
	if err := os.WriteFile(filepath.Join(root, marker), []byte(slow), 0o700); err != nil {
		t.Fatal(err)
	}
	typeKeys(t, "\x1b[B", "\r")
	inner := readMenuKey
	count := 0
	readMenuKey = func() (rune, error) {
		count++
		if count == 2 {
			// Перед Enter история начинает отвечать медленно, а ввод — Esc.
			os.WriteFile(flag, nil, 0o600)
			inputReady = func(time.Duration) bool { time.Sleep(20 * time.Millisecond); return count == 2 }
		}
		if count == 3 {
			return keyEscape, nil
		}
		if count == 4 {
			return keyEscape, nil
		}
		return inner()
	}
	output := &strings.Builder{}
	console := streams{output: output, errors: io.Discard}
	started := time.Now()
	choice, err := sessionsScreenChoice(root, "vm-01", console, console)
	if err != nil || choice.target != "" || time.Since(started) > 10*time.Second {
		t.Fatalf("выбрано %+v, ошибка %v за %v", choice, err, time.Since(started))
	}
	if !strings.Contains(output.String(), "проверка прервана, подключение отменено") {
		t.Fatalf("нет сообщения об отмене:\n%s", output)
	}
}

// Старый гость и отсутствующая история: живые сессии видны, а состояние
// истории названо своими словами и не выглядит пустым списком.
func TestHistoryStatesForOldGuestsAndMissingHistory(t *testing.T) {
	cases := map[string]string{
		`{"api":1,"state":"unsupported","history":[]}`:                 "гость прежней сборки не отдаёт историю",
		`{"api":1,"state":"no-history","history":[],"liveKnown":true}`: "истории разговоров в госте ещё нет",
		`{"api":1,"state":"old-image","history":[]}`:                   "образ гостя без канала сессий",
		`не JSON`: "история не получена",
		`{"api":2,"state":"history","history":[]}`: "история не получена",
	}
	for report, expected := range cases {
		root, _ := runningGuest(t, liveFixture(liveLive, liveSessionFixture))
		fakeHistory(t, root, report)
		_, screen := screenChoice(t, root, "\x1b")
		if !strings.Contains(screen, expected) || !strings.Contains(screen, "20261123T0915-9f3c") {
			t.Fatalf("%s: нет %q или живой сессии:\n%s", report, expected, screen)
		}
	}
}

// Отчёт гостя проверяется: неподходящие записи отбрасываются и считаются,
// а лишние поля — например текст переписки — до экрана не доходят.
func TestParseHistoryRejectsUnsafeEntries(t *testing.T) {
	report, err := parseHistory([]byte("шум compose\n" + historyFixture(
		conversationJSON(firstAudit, conversationFinished, "", "Аудит\\u001b[31m", 5),
		`{"id":"not-an-id","cwd":"/x","updated":1,"status":"finished"}`,
		`{"id":"`+secondAudit+`","cwd":"relative","updated":1,"status":"finished"}`,
		`{"id":"`+secondAudit+`","cwd":"/a\u001b","updated":1,"status":"finished"}`,
		`{"id":"`+secondAudit+`","cwd":"/a","updated":1,"status":"strange"}`,
		`{"id":"`+liveTalk+`","cwd":"/a","updated":1,"status":"live","session":"bad name"}`,
		`{"id":"`+liveTalk+`","cwd":"/b","updated":1,"status":"finished","message":"секрет переписки","token":"sk-test"}`,
	) + "\n"))
	if err != nil {
		t.Fatal(err)
	}
	if len(report.Entries) != 2 || report.Skipped != 5 {
		t.Fatalf("записей %d, пропущено %d: %+v", len(report.Entries), report.Skipped, report.Entries)
	}
	if strings.Contains(report.Entries[0].Name, "\x1b") {
		t.Fatalf("имя не очищено: %q", report.Entries[0].Name)
	}
	vm := VM{Name: "vm-01", History: report, Live: &Live{State: liveEmpty}}
	frame := renderSessions(vm, 0, "", 120, 40, time.Now())
	if strings.Contains(frame, "секрет") || strings.Contains(frame, "sk-test") {
		t.Fatalf("лишние поля попали на экран:\n%s", frame)
	}
}

// История читается только экраном сессий: список гостей ради неё docker
// не опрашивает.
func TestInventoryDoesNotReadHistory(t *testing.T) {
	root, _ := runningGuest(t, liveFixture(liveLive, liveSessionFixture))
	touched := filepath.Join(root, "history-read")
	script, _ := os.ReadFile(filepath.Join(root, marker))
	patched := strings.Replace(string(script), "if test \"$1\" = vm-sessions-history; then\n",
		"if test \"$1\" = vm-sessions-history; then\n  touch "+touched+"\n", 1)
	os.WriteFile(filepath.Join(root, marker), []byte(patched), 0o700)
	if _, err := inventory(root, streams{output: io.Discard, errors: io.Discard}); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(touched); err == nil {
		t.Fatal("список гостей прочитал историю")
	}
}

func TestSessionEnterIgnoresCachedEmptyReport(t *testing.T) {
	root := twoAudits(t)
	channelCache.remember(root, "vm-01", &Live{State: liveEmpty}, time.Now())
	choice, screen := screenChoice(t, root, "\r")
	if choice.session != "20261123T0915-9f3c" || strings.Contains(screen, "вне tmux") {
		t.Fatalf("ожидалось подключение к живой сессии, получено %+v", choice)
	}
}

func TestSessionHistoryDoesNotDuplicateLiveID(t *testing.T) {
	for _, name := range []string{"resume-" + firstAudit, "claude-test"} {
		vm := VM{Live: &Live{State: liveLive, Sessions: []LiveSession{{Name: name}}},
			History: &History{Entries: []Conversation{{ID: firstAudit, Dir: auditDir, Status: conversationFinished}}}}
		if name == "claude-test" {
			vm.Labels = map[string]sessionLabel{firstAudit: {Session: name}}
		}
		rows := sessionRows(vm, time.Now())
		if len(rows) != 1 || rows[0][0] != statusOnline || rows[0][3] != shortID(firstAudit) || rows[0][2] != "~/projects/atrice" {
			t.Errorf("%s: %v", name, rows)
		}
	}
}
