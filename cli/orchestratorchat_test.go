package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"reflect"
	"strings"
	"testing"
	"time"
)

func chatSessionFor(t *testing.T, fake *scriptedLiteLLM) *chatSession {
	t.Helper()
	return newChatSession(fake.connection(t))
}

func lastEntry(session *chatSession) chatEntry {
	entries := session.view()
	if len(entries) == 0 {
		return chatEntry{}
	}
	return entries[len(entries)-1]
}

// Второй ход несёт контекст первого: реплика, ответ модели, новая реплика.
// Запросы идут потоком и всегда с лимитом вывода.
func TestChatSecondTurnCarriesContext(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamChunks = []string{"При", "вет"}
	session := chatSessionFor(t, fake)
	if err := session.send(context.Background(), "Здравствуй"); err != nil {
		t.Fatal(err)
	}
	fake.behavior.Lock()
	fake.streamChunks = []string{"Помню"}
	fake.behavior.Unlock()
	if err := session.send(context.Background(), "Что я сказал?"); err != nil {
		t.Fatal(err)
	}
	_, posts := fake.recorded()
	if len(posts) != 2 {
		t.Fatalf("запросов %d", len(posts))
	}
	encoded, _ := json.Marshal(posts[1]["messages"])
	var messages []chatMessage
	json.Unmarshal(encoded, &messages)
	expected := []chatMessage{{"user", "Здравствуй"}, {"assistant", "Привет"}, {"user", "Что я сказал?"}}
	if !reflect.DeepEqual(messages, expected) {
		t.Fatalf("контекст второго хода: %v", messages)
	}
	for _, body := range posts {
		if body["stream"] != true || body["max_completion_tokens"] != float64(chatOutputTokens) {
			t.Fatalf("тело запроса чата: %v", body)
		}
	}
	if entry := lastEntry(session); entry.text != "Помню" || !strings.Contains(entry.note, "до первого текста") {
		t.Fatalf("ответ: %+v", entry)
	}
}

// Медленный поток виден по мере поступления: пока ответ идёт, на экране уже
// есть его начало.
func TestChatSlowStreamIsShownProgressively(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamChunks = []string{"Первая ", "часть, ", "вторая ", "часть."}
	fake.streamPause = 250 * time.Millisecond
	session := chatSessionFor(t, fake)
	done := make(chan error, 1)
	started := time.Now()
	go func() { done <- session.send(context.Background(), "Расскажи") }()
	var partial chatEntry
	for time.Since(started) < 3*time.Second {
		entry := lastEntry(session)
		if entry.pending && entry.text != "" {
			partial = entry
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if partial.text == "" || partial.text == "Первая часть, вторая часть." {
		t.Fatalf("начало ответа не было видно до конца потока: %+v", partial)
	}
	frame := renderChatScreen(chatView{model: fixtureModel, session: &chatSession{entries: []chatEntry{
		{role: "user", text: "Расскажи"}, partial}}}, 80, 30)
	if !strings.Contains(frame, partial.text+"▍") {
		t.Fatal("частичный ответ рисуется без признака продолжения")
	}
	if lastEntry(session).text != "Первая часть, вторая часть." {
		t.Fatalf("итог: %q", lastEntry(session).text)
	}
}

// Сроки потока: модель не начала отвечать и модель замолчала посреди ответа.
// Неудачный ход в контекст не входит.
func TestChatStreamDeadlines(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.chatDelay = 3 * time.Second
	session := chatSessionFor(t, fake)
	session.connection.firstByte = 200 * time.Millisecond
	started := time.Now()
	if err := session.send(context.Background(), "Ау"); err == nil || !strings.Contains(err.Error(), "не начала отвечать") ||
		time.Since(started) > 2*time.Second {
		t.Fatalf("срок начала ответа: %v за %v", err, time.Since(started))
	}
	fake.behavior.Lock()
	fake.chatDelay = 0
	fake.streamChunks = []string{"Начал ", "и замолк"}
	fake.streamStallAt = 1
	fake.behavior.Unlock()
	session.connection.streamIdle = 200 * time.Millisecond
	if err := session.send(context.Background(), "Ещё"); err == nil || !strings.Contains(err.Error(), "замолчала") {
		t.Fatalf("простой потока: %v", err)
	}
	if entry := lastEntry(session); entry.text != "Начал " || !entry.failed || !strings.Contains(entry.note, "не войдёт в контекст") {
		t.Fatalf("прерванный ответ: %+v", entry)
	}
	if len(session.context) != 0 {
		t.Fatalf("неудачные ходы попали в контекст: %v", session.context)
	}
}

// Поток, оборванный сервером без конца ответа, — неполный ответ, а не успех:
// в контекст он не входит.
func TestChatTruncatedStreamIsNotSuccess(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamChunks = []string{"Половина "}
	fake.streamTruncate = true
	session := chatSessionFor(t, fake)
	err := session.send(context.Background(), "Ау")
	if err == nil || !strings.Contains(err.Error(), "оборвался до конца") || len(session.context) != 0 {
		t.Fatalf("оборванный поток: %v, контекст %v", err, session.context)
	}
	if entry := lastEntry(session); entry.text != "Половина " || !entry.failed {
		t.Fatalf("оборванный ответ на экране: %+v", entry)
	}
}

// Отмена посреди ответа: частичный ответ остаётся с пометкой, контекст
// чистый, следующий ход отправляет только новую реплику.
func TestChatCancelKeepsContextClean(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamChunks = []string{"Долгий ", "ответ ", "идёт"}
	fake.streamPause = 300 * time.Millisecond
	session := chatSessionFor(t, fake)
	ctx, cancel := context.WithCancel(context.Background())
	time.AfterFunc(400*time.Millisecond, cancel)
	err := session.send(ctx, "Длинно")
	entry := lastEntry(session)
	if err == nil || !strings.Contains(entry.note, "прервано (Esc)") || entry.text == "" || len(session.context) != 0 {
		t.Fatalf("отмена: %v %+v %v", err, entry, session.context)
	}
	fake.behavior.Lock()
	fake.streamPause, fake.streamChunks = 0, []string{"Коротко"}
	fake.behavior.Unlock()
	if err := session.send(context.Background(), "Короче"); err != nil {
		t.Fatal(err)
	}
	_, posts := fake.recorded()
	if messages := posts[len(posts)-1]["messages"].([]any); len(messages) != 1 {
		t.Fatalf("после отмены в контексте лишнее: %v", messages)
	}
}

// Ключ не показывается в ошибках чата, даже если сервер его повторяет.
func TestChatMasksKeyInErrors(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.chatStatus, fake.chatMessage = http.StatusForbidden, "Key "+fixtureKey+" is blocked"
	session := chatSessionFor(t, fake)
	session.send(context.Background(), "Ау")
	frame := renderChatScreen(chatView{model: fixtureModel, session: session}, 100, 40)
	if strings.Contains(frame, fixtureKey) || strings.Contains(frame, "Orchestrator-7f3a9c") ||
		!strings.Contains(frame, "Доступ запрещён (403)") {
		t.Fatalf("ошибка чата:\n%s", frame)
	}
	// Ошибка TLS: без доверенного CA — понятная причина, без ключа.
	profile := fake.profile()
	profile.CAFile = ""
	connection, _ := newModelConnection(profile, fixtureKey)
	untrusted := newChatSession(connection)
	untrusted.send(context.Background(), "Ау")
	if note := lastEntry(untrusted).note; !strings.Contains(note, "не подтверждён доверенной цепочкой") || strings.Contains(note, fixtureKey) {
		t.Fatalf("ошибка TLS: %q", note)
	}
}

// Управляющие последовательности из ответа не доходят до терминала.
func TestChatDisplayStripsControlSequences(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamChunks = []string{"Ответ\x1b[2J\x1b]0;pwn\x07 и ‮перевёрнутый​ текст\r\nвторая\tстрока"}
	session := chatSessionFor(t, fake)
	if err := session.send(context.Background(), "Ау\x1b[31m"); err != nil {
		t.Fatal(err)
	}
	frame := renderChatScreen(chatView{model: fixtureModel, session: session}, 100, 40)
	for _, forbidden := range []string{"\x1b[2J", "\x1b]", "\x07", "‮", "​", "\x1b[31m"} {
		if strings.Contains(frame, forbidden) {
			t.Fatalf("на экран попало %q", forbidden)
		}
	}
	if !strings.Contains(frame, "вторая    строка") {
		t.Fatal("перевод строки или табуляция ответа потеряны")
	}
}

// Сервер без потока: ответ приходит целиком и тоже показывается.
func TestChatWithoutStreamSupport(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.content = "Целиком"
	session := chatSessionFor(t, fake)
	if err := session.send(context.Background(), "Ау"); err != nil {
		t.Fatal(err)
	}
	if entry := lastEntry(session); entry.text != "Целиком" ||
		!strings.Contains(entry.note, "без потока: время до первого токена не измерено") ||
		strings.Contains(entry.note, "до первого текста") || strings.Contains(entry.note, "до первого фрагмента") {
		t.Fatalf("ответ без потока: %+v", entry)
	}
}

// Без профиля или ключа чат ведёт в /orchestrator и не отправляет запросов.
func TestChatScreenRequiresSavedProfile(t *testing.T) {
	root, store := orchestratorRoot(t)
	typeInput(t, "x")
	output := &strings.Builder{}
	chatScreen(root, store, newKeyFeed(byteKeys), streams{output: output, errors: io.Discard})
	if !strings.Contains(output.String(), "откройте /orchestrator") {
		t.Fatalf("нет подсказки про /orchestrator:\n%s", output.String())
	}
	fake := newScriptedLiteLLM(t)
	store.save(fake.profile(), "")
	typeInput(t, "x")
	output.Reset()
	chatScreen(root, store, newKeyFeed(byteKeys), streams{output: output, errors: io.Discard})
	if !strings.Contains(output.String(), "нет ключа") {
		t.Fatal("нет подсказки о ключе")
	}
	if gets, posts := fake.recorded(); gets+len(posts) != 0 {
		t.Fatal("без ключа ушёл запрос")
	}
}

// Вход из /orchestrator: два хода с контекстом, Esc — назад, профиль не
// меняется, ключ на экране не появляется.
func TestChatScreenFromOrchestrator(t *testing.T) {
	root, store := orchestratorRoot(t)
	fake := newScriptedLiteLLM(t)
	fake.streamChunks = []string{"Ответ модели"}
	store.save(fake.profile(), fixtureKey)
	profileBefore := readFile(t, store.profilePath())
	// Фокус на поле ключа; Tab ×3 — «Чат с моделью».
	typeInput(t, "\t", "\t", "\t", "\r", "Первый вопрос", "\r", "Второй вопрос", "\r", "\x1b", "\x1b")
	output := &strings.Builder{}
	if err := orchestratorScreen(root, streams{output: output, errors: io.Discard}); err != nil {
		t.Fatal(err)
	}
	screen := output.String()
	for _, expected := range []string{"чат с моделью " + fixtureModel, "Вы:     Второй вопрос", "Модель: Ответ модели",
		"POST /v1/chat/completions, поток ответа"} {
		if !strings.Contains(screen, expected) {
			t.Fatalf("на экране нет %q", expected)
		}
	}
	_, posts := fake.recorded()
	if len(posts) != 2 || len(posts[1]["messages"].([]any)) != 3 {
		t.Fatalf("запросы чата: %d", len(posts))
	}
	if strings.Contains(screen, fixtureKey) || readFile(t, store.profilePath()) != profileBefore {
		t.Fatal("чат показал ключ или изменил профиль")
	}
}

// --- Замечания независимого ревью 0005. ---

// Во время ответа q и Ctrl+D — ввод, а не отмена; Esc и Ctrl+C отменяют.
func TestChatKeysOnlyEscapeCancels(t *testing.T) {
	typed := []string{"q", "\x04", "\x1b", "\x03", "й"}
	position := 0
	source := newKeyFeed(func() menuKey {
		data := []byte(typed[position])
		position++
		return menuKey{key: decodeKey(data), data: data}
	})
	keys := chatKeys(source)
	var cancels []bool
	var data []string
	for range typed {
		pressed := keys.next()
		cancels = append(cancels, cancelKey(pressed.key))
		data = append(data, string(pressed.data))
	}
	if !reflect.DeepEqual(cancels, []bool{false, false, true, true, false}) || !reflect.DeepEqual(data, typed) {
		t.Fatalf("отмена %v, ввод %q", cancels, data)
	}
}

// Ctrl+L очищает историю: следующая реплика уходит без прежнего контекста.
func TestChatCtrlLClearsHistory(t *testing.T) {
	root, store := orchestratorRoot(t)
	fake := newScriptedLiteLLM(t)
	fake.streamChunks = []string{"Ответ"}
	store.save(fake.profile(), fixtureKey)
	typeInput(t, "\t", "\t", "\t", "\r", "Первый", "\r", "\x0c", "Второй", "\r", "\x1b", "\x1b")
	output := &strings.Builder{}
	orchestratorScreen(root, streams{output: output, errors: io.Discard})
	_, posts := fake.recorded()
	if len(posts) != 2 || len(posts[1]["messages"].([]any)) != 1 || !strings.Contains(output.String(), "История очищена") {
		t.Fatalf("после Ctrl+L: %d запросов", len(posts))
	}
}

// Переполнение контекста объясняется и подсказывает Ctrl+L.
func TestChatContextOverflowHint(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.chatStatus, fake.chatMessage = http.StatusBadRequest, "This model's maximum context length is 8192 tokens"
	session := chatSessionFor(t, fake)
	session.send(context.Background(), "Ау")
	if note := lastEntry(session).note; !strings.Contains(note, "Ctrl+L") {
		t.Fatalf("нет подсказки: %q", note)
	}
}

// Модели уходят только последние 40 реплик и новая.
func TestChatHistoryIsTrimmed(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamChunks = []string{"ок"}
	session := chatSessionFor(t, fake)
	for index := 0; index < 30; index++ {
		session.context = append(session.context, chatMessage{"user", "в"}, chatMessage{"assistant", "о"})
	}
	session.send(context.Background(), "Новая")
	_, posts := fake.recorded()
	if messages := posts[0]["messages"].([]any); len(messages) != chatHistoryLimit+1 {
		t.Fatalf("реплик в запросе: %d", len(messages))
	}
}

// Ответ, обрезанный лимитом, помечается.
func TestChatMarksAnswerCutByLimit(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.content, fake.finish = "Длинный ответ", "length"
	session := chatSessionFor(t, fake)
	session.send(context.Background(), "Ау")
	if note := lastEntry(session).note; !strings.Contains(note, "обрезан лимитом 2048") {
		t.Fatalf("пометка: %q", note)
	}
}

// Перенос по ячейкам терминала: широкие символы и эмодзи не выходят за край,
// комбинирующий знак не отрывается от основы.
func TestChatWrapUsesTerminalCells(t *testing.T) {
	rows := wrapText([]string{strings.Repeat("漢字", 30), strings.Repeat("🙂", 30), strings.Repeat("е́", 40)}, 20)
	for _, row := range rows {
		cells := 0
		for _, symbol := range row {
			cells += cellWidth(symbol)
		}
		if cells > 20 || strings.HasPrefix(row, "́") {
			t.Fatalf("строка %q: %d ячеек", row, cells)
		}
	}
}
