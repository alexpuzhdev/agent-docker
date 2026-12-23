package main

import (
	"io"
	"strings"
	"testing"
)

func TestMenuChatAllowsSessionsWhileModelBusy(t *testing.T) {
	root, _ := runningGuest(t, liveFixture(liveLive, liveSessionFixture))
	writeVM(t, stateRoot(root), "vm-02", "2 4096 12\n", "")
	fake := newScriptedLiteLLM(t)
	fake.streamChunks = []string{"Ответ после возврата"}
	if err := newOrchestratorStore(root).save(fake.profile(), fixtureKey); err != nil {
		t.Fatal(err)
	}
	fake.behavior.Lock()
	released := false
	defer func() {
		if !released {
			fake.behavior.Unlock()
		}
	}()
	saved := readMenuKey
	t.Cleanup(func() { readMenuKey = saved })
	output := &syncBuffer{}
	readMenuKey = func() (rune, error) {
		if !released {
			released = true
			fake.behavior.Unlock()
		}
		return keyEscape, nil
	}
	scriptInput(t, output, []scriptStep{
		{"Чат · " + fixtureModel, "\x1b[B", 0}, {"", "\x1b[B", 0},
		{"Чат с моделью", "Проверь проект", 0}, {"", "\r", 0},
		{"Ожидаю ответ", "q", 0}, {"", "\x04", 0}, {"", "\x1b[A", 0},
		{"Выполняется запрос", "\r", 0},
		{"vm-02: живые сессии и история", "\x1b[B", 0},
		{"● Ответ после возврата", "\x1b[A", 0}, {"", "\x03", 0},
	})
	menuLoop(root, streams{output: output, errors: io.Discard}, &fakeTerminal{})
	screen := output.String()
	opened := strings.Index(screen, "vm-02: живые сессии и история")
	if opened < 0 || strings.Index(screen, "● Ответ после возврата") < opened || strings.Contains(screen, fixtureKey) {
		t.Fatalf("Сессии недоступны до ответа или потерян ответ: %s", tail(screen))
	}
	_, posts := fake.recorded()
	if len(posts) != 1 {
		t.Fatalf("запросов %d", len(posts))
	}
}

func TestMenuWithoutChatKeepsLastVM(t *testing.T) {
	run := driveMenu(t, "\x1b[B", "\r", "\x1b", "\x03")
	if !strings.Contains(run.output, "Оркестратор не настроен") || !strings.Contains(run.output, "vm-01: живые сессии и история") {
		t.Fatal(tail(run.output))
	}
}

func TestMenuChatConfigReload(t *testing.T) {
	root, _ := orchestratorRoot(t)
	fake := newScriptedLiteLLM(t)
	output := &syncBuffer{}
	scriptInput(t, output, []scriptStep{
		{"Оркестратор не настроен", "/", 0}, {"", "orchestrator\r", 0},
		{"профиль оркестратора", fake.profile().BaseURL, 0}, {"", "\r", 0}, {"", fixtureModel, 0}, {"", "\r", 0},
		{"", fake.caFile, 0}, {"", "\r", 0}, {"", fixtureKey, 0}, {"", "\r", 0}, {"", "\t", 0}, {"", "\t", 0}, {"", "\r", 0},
		{"Сохранено, ключ записан.", "\x1b", 0}, {"Чат · " + fixtureModel, "\x03", 0},
	})
	menuLoop(root, streams{output: output, errors: io.Discard}, &fakeTerminal{})
	screen := output.String()
	if !strings.Contains(screen, "Чат · "+fixtureModel) || strings.Contains(screen, fixtureKey) || strings.Contains(screen, "Чат с моделью") {
		t.Fatal(tail(screen))
	}
	if gets, posts := fake.recorded(); gets != 0 || len(posts) != 0 {
		t.Fatal("Отображение чата вызвало запрос к модели")
	}
}

func TestConsoleChatEditorAndHistory(t *testing.T) {
	session := newChatSession(modelConnection{})
	session.add(chatEntry{role: "user", text: "Проверь проект"})
	session.add(chatEntry{role: "assistant", text: "Проверил", brief: "2 с", note: "подробное время"})
	chat := menuChat{focused: true, view: chatView{model: "test-model", session: session}}
	key := func(input string) {
		data := []byte(input)
		if err := chat.handle(menuKey{key: decodeKey(data), data: data}, streams{}); err != nil {
			t.Fatal(err)
		}
	}
	render := func() string { return chat.frame(nil, 0, 42, 18, "", commandPrompt{}) }
	key("первая строка\r\nвторая строка")
	screen := render()
	if !strings.Contains(screen, "› Проверь проект") || !strings.Contains(screen, "● Проверил") || strings.Contains(screen, "подробное время") || chat.done != nil {
		t.Fatal(screen)
	}
	rows := strings.Split(screen, "\r\n")
	if len(rows) != 18 || !strings.Contains(rows[14], "первая строка") || !strings.Contains(rows[15], "вторая строка") || !strings.Contains(rows[17], "test-model") || chat.view.cursorLine != 15 {
		t.Fatal(screen, chat.view.cursorLine)
	}
	key("\t")
	if !strings.Contains(render(), "подробное время") {
		t.Fatal("нет метрик")
	}
	key("\x1b[D")
	render()
	if chat.view.cursorColumn != chatWidth("  вторая строк") {
		t.Fatal(chat.view.cursorColumn)
	}
	for i := 0; i < 24; i++ {
		session.add(chatEntry{role: "assistant", text: "следующий ответ"})
	}
	session.add(chatEntry{role: "assistant", text: "конец"})
	key("\x1b[5~")
	if strings.Contains(render(), "● конец") {
		t.Fatal("история не прокрутилась")
	}
	key("\x1b[F")
	if !strings.Contains(render(), "● конец") {
		t.Fatal("не вернулись к ответу")
	}
}

func TestChatPanelFitsShortTerminal(t *testing.T) {
	session := newChatSession(modelConnection{})
	session.add(chatEntry{role: "assistant", text: strings.Repeat("宽", 40)})
	view := chatView{model: "model", session: session, input: line{}.replace(strings.Repeat("ввод", 90))}
	for _, h := range []int{5, 9, 24} {
		frame := view.render(25, h)
		if strings.Count(frame, "\n") != h-1 || view.cursorLine < 1 || view.cursorLine > h || view.cursorColumn >= 25 {
			t.Fatal(frame)
		}
		for _, row := range strings.Split(frame, "\r\n") {
			if chatWidth(row) > 25 {
				t.Fatalf("выход за границу %q", row)
			}
		}
	}
}

func TestChatEditorWrapsWordsAndKeepsCursor(t *testing.T) {
	view := chatView{input: line{}.replace("Нужно проверить вычисление")}
	rows := view.editor("› ", 22, 24)
	if len(rows) != 2 || rows[1] != "  вычисление" {
		t.Fatal(rows)
	}
	view.input.cursor = len([]rune("Нужно проверить "))
	view.editor("› ", 22, 24)
	if view.cursorLine != 21 || view.cursorColumn != 2 {
		t.Fatal(view.cursorLine, view.cursorColumn)
	}
}

func TestChatFocusAndPhysicalCursor(t *testing.T) {
	chat := menuChat{view: chatView{model: "test-model", session: newChatSession(modelConnection{}), input: line{}.replace("первая\n末尾")}}
	preview := chat.frame(nil, 0, 38, 12, "", commandPrompt{})
	if !strings.Contains(preview, "Вниз") || strings.Contains(preview, "› ") {
		t.Error("приглашение ввода при выборе ВМ", preview)
	}
	chat.focused = true
	for _, size := range [][2]int{{38, 12}, {80, 24}, {25, 7}} {
		screen := chat.frame(nil, 0, size[0], size[1], "", commandPrompt{})
		rows := strings.Split(screen, "\r\n")
		if !strings.Contains(rows[chat.view.cursorLine], "末尾") || chat.view.cursorColumn != 6 || !strings.Contains(screen, "Чат выбран") {
			t.Errorf("курсор %q в строке %q, ожидается поле ввода и выбранный чат", chat.view.cursorPosition(), rows[chat.view.cursorLine])
		}
	}
}

func TestChatWideModelFitsScreen(t *testing.T) {
	view := chatView{model: strings.Repeat("宽", 16), session: newChatSession(modelConnection{})}
	for _, row := range strings.Split(view.render(23, 10), "\r\n") {
		if chatWidth(row) > 23 {
			t.Errorf("перенос за правую границу: %s", row)
		}
	}
}
