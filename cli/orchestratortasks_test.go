package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"testing"
	"time"

	"encoding/pem"
)

// toolLiteLLM — подставной LiteLLM, который отвечает по сценарию: каждый
// запрос чата получает следующий ответ — текст или вызовы инструментов.
// Журнал тел запросов — для проверки, что видела модель.
type toolLiteLLM struct {
	server  *httptest.Server
	caFile  string
	mutex   sync.Mutex
	posts   []map[string]any
	replies []toolReply
	// refuseTools — отказ 400 на любой запрос с tools.
	refuseTools bool
	// sameIndex — все вызовы потока с index 0 (так шлёт LiteLLM поверх Ollama).
	sameIndex bool
	// delay — пауза перед ответом.
	delay time.Duration
}

// toolReply — ответ модели: текст или вызовы (имя и аргументы JSON).
type toolReply struct {
	text  string
	calls [][2]string
}

func newToolLiteLLM(t *testing.T, replies ...toolReply) *toolLiteLLM {
	t.Helper()
	fake := &toolLiteLLM{replies: replies}
	fake.server = httptest.NewTLSServer(http.HandlerFunc(fake.serve))
	t.Cleanup(fake.server.Close)
	fake.caFile = filepath.Join(t.TempDir(), "ca.pem")
	os.WriteFile(fake.caFile, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: fake.server.Certificate().Raw}), 0o600)
	return fake
}

func (fake *toolLiteLLM) profile() orchestratorProfile {
	return orchestratorProfile{BaseURL: fake.server.URL + "/v1", Model: fixtureModel, CAFile: fake.caFile}
}

func (fake *toolLiteLLM) connection(t *testing.T) modelConnection {
	t.Helper()
	connection, err := newModelConnection(fake.profile(), fixtureKey)
	if err != nil {
		t.Fatal(err)
	}
	return connection
}

func (fake *toolLiteLLM) recorded() []map[string]any {
	fake.mutex.Lock()
	defer fake.mutex.Unlock()
	return append([]map[string]any{}, fake.posts...)
}

func (fake *toolLiteLLM) serve(writer http.ResponseWriter, request *http.Request) {
	writer.Header().Set("Content-Type", "application/json")
	if request.Header.Get("Authorization") != "Bearer "+fixtureKey {
		writer.WriteHeader(http.StatusUnauthorized)
		return
	}
	var body map[string]any
	json.NewDecoder(request.Body).Decode(&body)
	fake.mutex.Lock()
	fake.posts = append(fake.posts, body)
	var reply toolReply
	if _, withTools := body["tools"]; withTools && fake.refuseTools {
		fake.mutex.Unlock()
		writer.WriteHeader(http.StatusBadRequest)
		io.WriteString(writer, `{"error":{"message":"litellm.BadRequestError: model does not support tools"}}`)
		return
	}
	if len(fake.replies) > 0 {
		reply, fake.replies = fake.replies[0], fake.replies[1:]
	} else {
		reply = toolReply{text: "Больше нечего сказать."}
	}
	fake.mutex.Unlock()
	time.Sleep(fake.delay)
	writer.Header().Set("Content-Type", "text/event-stream")
	writer.WriteHeader(http.StatusOK)
	flusher := writer.(http.Flusher)
	if reply.text != "" {
		encoded, _ := json.Marshal(reply.text)
		fmt.Fprintf(writer, "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":%s}}]}\n\n", encoded)
	}
	for position, call := range reply.calls {
		index := position
		if fake.sameIndex {
			index = 0
		}
		name, _ := json.Marshal(call[0])
		// Аргументы приходят двумя кусками, как у настоящего потока.
		runes := []rune(call[1])
		first, _ := json.Marshal(string(runes[:len(runes)/2]))
		second, _ := json.Marshal(string(runes[len(runes)/2:]))
		fmt.Fprintf(writer, "data: {\"choices\":[{\"index\":0,\"delta\":{\"tool_calls\":[{\"index\":%d,\"id\":\"call_%d\","+
			"\"type\":\"function\",\"function\":{\"name\":%s,\"arguments\":%s}}]}}]}\n\n", index, position, name, first)
		fmt.Fprintf(writer, "data: {\"choices\":[{\"index\":0,\"delta\":{\"tool_calls\":[{\"index\":%d,"+
			"\"function\":{\"arguments\":%s}}]}}]}\n\n", index, second)
	}
	finish := "stop"
	if len(reply.calls) > 0 {
		finish = "tool_calls"
	}
	fmt.Fprintf(writer, "data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":%q}]}\n\ndata: [DONE]\n\n", finish)
	flusher.Flush()
}

// fakeTasks — сервис задач без процесса: ответы по операциям и журнал вызовов.
type fakeTasks struct {
	mutex    sync.Mutex
	calls    []string
	requests []map[string]any
	answer   func(op string, fields map[string]any) (map[string]any, error)
}

func (tasks *fakeTasks) request(ctx context.Context, op string, fields map[string]any) (map[string]any, error) {
	tasks.mutex.Lock()
	tasks.calls = append(tasks.calls, op)
	tasks.requests = append(tasks.requests, fields)
	tasks.mutex.Unlock()
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	return tasks.answer(op, fields)
}

func (tasks *fakeTasks) close() {}

func (tasks *fakeTasks) ops() []string {
	tasks.mutex.Lock()
	defer tasks.mutex.Unlock()
	return append([]string{}, tasks.calls...)
}

const fakeTaskID = "tsk_01M8V14JJ0E1Z4KF6D4GG1S2AV"

func fakeCard() map[string]any {
	return map[string]any{"task_id": fakeTaskID, "state": "awaiting_approval", "vm": "vm-05", "project": "atrice",
		"folder": "/home/agent/atrice", "label": "проверка оркестратора", "session_id": "vm-05:atr-0123456789abcdef",
		"session_name": "atr-0123456789abcdef", "creates_session": true, "instructions": "Ответь «Готов к работе»"}
}

func fakeStatus(state string) map[string]any {
	status := map[string]any{"ok": true, "task_id": fakeTaskID, "state": state,
		"final": state == "completed" || state == "rejected" || state == "failed" || state == "cancelled",
		"session": map[string]any{"session_id": "vm-05:atr-0123456789abcdef", "name": "atr-0123456789abcdef",
			"label": "проверка оркестратора", "status": "live"}}
	if state == "completed" {
		status["report"] = map[string]any{"outcome": "done", "summary": "Готов к работе", "findings": 0.0, "untrusted": true}
	}
	return status
}

// standardTasks — сервис задач, который принимает назначение, подтверждение
// и через два опроса сообщает о завершении.
func standardTasks() *fakeTasks {
	polls := 0
	tasks := &fakeTasks{}
	tasks.answer = func(op string, fields map[string]any) (map[string]any, error) {
		switch op {
		case "call":
			if fields["name"] == "get_task" {
				return map[string]any{"ok": true, "result": map[string]any{"ok": true, "task_id": fakeTaskID,
					"state": "completed", "report": map[string]any{"summary": "Готов к работе", "untrusted": true}}}, nil
			}
			if fields["name"] != "start_task" {
				return map[string]any{"ok": true, "result": map[string]any{"ok": false, "error": "unknown-tool"}}, nil
			}
			return map[string]any{"ok": true, "result": map[string]any{"ok": true, "task_id": fakeTaskID,
				"state": "awaiting_approval", "duplicate": false}, "ui": fakeCard()}, nil
		case "approve":
			return map[string]any{"ok": true, "task_id": fakeTaskID, "state": "approved", "dispatcher": "running"}, nil
		case "reject":
			return map[string]any{"ok": true, "task_id": fakeTaskID, "state": "rejected"}, nil
		case "status":
			polls++
			if polls < 3 {
				return fakeStatus("running"), nil
			}
			return fakeStatus("completed"), nil
		}
		return map[string]any{"ok": false, "error": "unknown-op"}, nil
	}
	return tasks
}

func toolSession(t *testing.T, fake *toolLiteLLM, tasks taskTools) *chatSession {
	t.Helper()
	session := newChatSession(fake.connection(t))
	session.tools = &chatTools{bridge: tasks, specs: []any{map[string]any{"type": "function",
		"function": map[string]any{"name": "start_task", "parameters": map[string]any{"type": "object"}}}},
		grants: []taskGrant{{VM: "vm-05", Project: "atrice", Folder: "/home/agent/atrice"}}}
	return session
}

func allText(session *chatSession) string {
	var parts []string
	for _, entry := range session.view() {
		parts = append(parts, entry.text, entry.note)
	}
	return strings.Join(parts, "\n")
}

const startArguments = `{"request_id":"req-check-0001","vm":"vm-05","label":"проверка оркестратора","instructions":"Ответь «Готов к работе»"}`

// Основной сценарий на уровне хода: модель просит start_task, Atrice
// показывает карточку и ждёт; после «y» задача доставляется, Atrice
// показывает факт, модель получает результат сервиса и отвечает текстом.
func TestChatToolCallNeedsDecisionThenReportsFacts(t *testing.T) {
	taskWatchInterval = 10 * time.Millisecond
	fake := newToolLiteLLM(t, toolReply{calls: [][2]string{{"start_task", startArguments}}},
		toolReply{text: "Сессия создана, Claude ответил: Готов к работе."})
	tasks := standardTasks()
	session := toolSession(t, fake, tasks)
	if err := session.send(context.Background(), "Создай в vm-05 новую сессию"); !errors.Is(err, errTurnWaits) {
		t.Fatalf("ход должен ждать решения: %v", err)
	}
	if session.decision == nil || !strings.Contains(allText(session), "ВМ:        vm-05") ||
		!strings.Contains(allText(session), "каталог в ВМ /home/agent/atrice") ||
		!strings.Contains(allText(session), "новая «проверка оркестратора», tmux atr-0123456789abcdef") {
		t.Fatalf("карточка решения:\n%s", allText(session))
	}
	frame := renderChatScreen(chatView{model: fixtureModel, session: session}, 120, 60)
	if !strings.Contains(frame, "y и Enter — подтвердить и запустить") || !strings.Contains(frame, "решение (y/n)") {
		t.Fatalf("экран решения:\n%s", frame)
	}
	if contains(tasks.ops(), "approve") {
		t.Fatal("подтверждение ушло без решения человека")
	}
	if err := session.decide(context.Background(), true); err != nil {
		t.Fatal(err)
	}
	screen := allText(session)
	for _, expected := range []string{"подтверждено вами", "Задача " + fakeTaskID + ": выполнена (completed)",
		"Сессия: «проверка оркестратора», vm-05:atr-0123456789abcdef (tmux atr-0123456789abcdef)",
		"Отчёт рабочего (данные рабочего, Atrice их не проверяет)", "Готов к работе",
		"Сессия создана, Claude ответил"} {
		if !strings.Contains(screen, expected) {
			t.Fatalf("нет %q:\n%s", expected, screen)
		}
	}
	posts := fake.recorded()
	if len(posts) != 2 || posts[0]["tool_choice"] != "auto" || posts[0]["tools"] == nil {
		t.Fatalf("запросы модели: %d %v", len(posts), posts[0]["tool_choice"])
	}
	encoded, _ := json.Marshal(posts[1]["messages"])
	messages := string(encoded)
	if !strings.Contains(messages, `"role":"tool"`) || !strings.Contains(messages, `"tool_call_id":"call_0"`) ||
		!strings.Contains(messages, "оператор подтвердил назначение") || strings.Contains(messages, "/home/agent/atrice") {
		t.Fatalf("результат инструмента для модели: %s", messages)
	}
	// Ход целиком в контексте: вопрос, вызов, результат, ответ.
	if len(session.context) != 4 || session.turn != nil {
		t.Fatalf("контекст: %d", len(session.context))
	}
}

func contains(values []string, wanted string) bool {
	for _, value := range values {
		if value == wanted {
			return true
		}
	}
	return false
}

// Отказ: в ВМ ничего не уходит, модель узнаёт об отказе от оператора.
func TestChatDecisionRejected(t *testing.T) {
	fake := newToolLiteLLM(t, toolReply{calls: [][2]string{{"start_task", startArguments}}},
		toolReply{text: "Понял, не создаю."})
	tasks := standardTasks()
	session := toolSession(t, fake, tasks)
	session.send(context.Background(), "Создай сессию")
	if err := session.decide(context.Background(), false); err != nil {
		t.Fatal(err)
	}
	if contains(tasks.ops(), "approve") || contains(tasks.ops(), "status") || !contains(tasks.ops(), "reject") {
		t.Fatalf("операции после отказа: %v", tasks.ops())
	}
	encoded, _ := json.Marshal(fake.recorded()[1]["messages"])
	if !strings.Contains(string(encoded), "оператор отклонил назначение") ||
		!strings.Contains(allText(session), "отклонено вами") {
		t.Fatalf("отказ: %s", encoded)
	}
}

// Повтор подтверждения: задача уже решена — Atrice говорит об этом и не
// подтверждает второй раз, а показывает состояние.
func TestChatRepeatedApprovalIsHarmless(t *testing.T) {
	taskWatchInterval = 10 * time.Millisecond
	fake := newToolLiteLLM(t, toolReply{calls: [][2]string{{"start_task", startArguments}}}, toolReply{text: "Готово."})
	tasks := standardTasks()
	inner := tasks.answer
	tasks.answer = func(op string, fields map[string]any) (map[string]any, error) {
		if op == "approve" {
			return map[string]any{"ok": false, "error": "wrong-state",
				"message": "задача в состоянии running: approve невозможно"}, nil
		}
		return inner(op, fields)
	}
	session := toolSession(t, fake, tasks)
	session.send(context.Background(), "Создай")
	if err := session.decide(context.Background(), true); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(allText(session), "уже решена раньше") || !strings.Contains(allText(session), "выполнена (completed)") {
		t.Fatalf("повтор подтверждения:\n%s", allText(session))
	}
	// Повтор того же назначения моделью (тот же request_id) не спрашивает снова.
	fake2 := newToolLiteLLM(t, toolReply{calls: [][2]string{{"start_task", startArguments}}}, toolReply{text: "Уже было."})
	repeated := standardTasks()
	inner2 := repeated.answer
	repeated.answer = func(op string, fields map[string]any) (map[string]any, error) {
		if op == "call" && fields["name"] == "start_task" {
			return map[string]any{"ok": true, "result": map[string]any{"ok": true, "task_id": fakeTaskID,
				"state": "running", "duplicate": true}, "ui": fakeCard()}, nil
		}
		return inner2(op, fields)
	}
	again := toolSession(t, fake2, repeated)
	if err := again.send(context.Background(), "Создай ещё раз"); err != nil {
		t.Fatal(err)
	}
	if contains(repeated.ops(), "approve") || !strings.Contains(allText(again), "повторного подтверждения не нужно") {
		t.Fatalf("дубликат назначения: %v\n%s", repeated.ops(), allText(again))
	}
}

// Esc во время ожидания итога: задача продолжается, ход завершается, а
// вызов и его результат остаются в контексте парой.
func TestChatEscWhileWatchingKeepsTaskAndPairs(t *testing.T) {
	taskWatchInterval = 20 * time.Millisecond
	fake := newToolLiteLLM(t, toolReply{calls: [][2]string{{"start_task", startArguments}}})
	tasks := standardTasks()
	inner := tasks.answer
	tasks.answer = func(op string, fields map[string]any) (map[string]any, error) {
		if op == "status" {
			return fakeStatus("running"), nil
		}
		return inner(op, fields)
	}
	session := toolSession(t, fake, tasks)
	session.send(context.Background(), "Создай")
	ctx, cancel := context.WithCancel(context.Background())
	time.AfterFunc(150*time.Millisecond, cancel)
	if err := session.decide(ctx, true); !errors.Is(err, context.Canceled) {
		t.Fatalf("Esc во время ожидания: %v", err)
	}
	if contains(tasks.ops(), "cancel") || !strings.Contains(allText(session), "ожидание прервано (Esc): задача продолжается") {
		t.Fatalf("после Esc: %v\n%s", tasks.ops(), allText(session))
	}
	if session.turn != nil || len(session.context) != 3 {
		t.Fatalf("контекст после Esc: %d", len(session.context))
	}
	if _, ok := session.context[2].(toolResultMessage); !ok {
		t.Fatalf("последняя реплика контекста — не результат вызова: %T", session.context[2])
	}
}

// Отмена задачи командой чата.
func TestChatCancelCommand(t *testing.T) {
	fake := newToolLiteLLM(t)
	tasks := &fakeTasks{answer: func(op string, fields map[string]any) (map[string]any, error) {
		return map[string]any{"ok": true, "task_id": fields["task_id"], "state": "cancelling"}, nil
	}}
	session := toolSession(t, fake, tasks)
	session.command(context.Background(), "/cancel "+fakeTaskID)
	if !contains(tasks.ops(), "cancel") || !strings.Contains(allText(session), "Atrice прерывает задачу") {
		t.Fatalf("отмена: %v\n%s", tasks.ops(), allText(session))
	}
	if len(fake.recorded()) != 0 {
		t.Fatal("команда ушла модели")
	}
}

// Неподдерживаемые инструменты: сервер отклонил tools — ход один раз
// повторяется без них, чат отвечает текстом и больше tools не шлёт.
func TestChatServerWithoutToolsFallsBackToText(t *testing.T) {
	fake := newToolLiteLLM(t, toolReply{text: "Только текст."}, toolReply{text: "Снова текст."})
	fake.refuseTools = true
	session := toolSession(t, fake, standardTasks())
	if err := session.send(context.Background(), "Создай сессию"); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(lastEntry(session).note, "Сервер не принимает tools") || lastEntry(session).text != "Только текст." {
		t.Fatalf("ответ без инструментов: %+v", lastEntry(session))
	}
	session.send(context.Background(), "Ещё")
	posts := fake.recorded()
	if len(posts) != 3 || posts[1]["tools"] != nil || posts[2]["tools"] != nil {
		t.Fatalf("запросы: %d", len(posts))
	}
}

// Неизвестный инструмент и негодные аргументы: отказ модели, ничего не исполняется.
func TestChatUnknownToolAndBadArguments(t *testing.T) {
	fake := newToolLiteLLM(t, toolReply{calls: [][2]string{{"run_shell", `{"cmd":"id"}`}, {"start_task", `не json`}}},
		toolReply{text: "Не вышло."})
	tasks := &fakeTasks{answer: func(op string, fields map[string]any) (map[string]any, error) {
		return map[string]any{"ok": true, "result": map[string]any{"ok": false, "error": "unknown-tool",
			"message": "такого инструмента нет"}}, nil
	}}
	session := toolSession(t, fake, tasks)
	if err := session.send(context.Background(), "Сделай"); err != nil {
		t.Fatal(err)
	}
	if strings.Count(strings.Join(tasks.ops(), ","), "call") != 1 {
		t.Fatalf("исполнено: %v", tasks.ops())
	}
	encoded, _ := json.Marshal(fake.recorded()[1]["messages"])
	if !strings.Contains(string(encoded), "unknown-tool") || !strings.Contains(string(encoded), "bad-arguments") ||
		!strings.Contains(allText(session), "не JSON-объект") {
		t.Fatalf("отказы: %s", encoded)
	}
}

// Ключ модели в аргументах не уходит в сервис задач.
func TestChatKeyInArgumentsIsNotExecuted(t *testing.T) {
	arguments := `{"request_id":"req-key-00001","vm":"vm-05","label":"x","instructions":"ключ ` + fixtureKey + `"}`
	fake := newToolLiteLLM(t, toolReply{calls: [][2]string{{"start_task", arguments}}}, toolReply{text: "Ок."})
	tasks := standardTasks()
	session := toolSession(t, fake, tasks)
	session.send(context.Background(), "Сделай")
	if len(tasks.ops()) != 0 || strings.Contains(allText(session), fixtureKey) {
		t.Fatalf("ключ: %v", tasks.ops())
	}
}

// Нет разрешённого проекта: Atrice спрашивает каталог в чате; после ответа
// вызов повторяется и доходит до карточки решения. Пустой ответ — отказ модели.
func TestChatAsksForProjectWhenMissing(t *testing.T) {
	for _, answer := range []string{"/home/agent/atrice", ""} {
		fake := newToolLiteLLM(t, toolReply{calls: [][2]string{{"start_task", startArguments}}}, toolReply{text: "Ок."})
		granted := false
		tasks := standardTasks()
		inner := tasks.answer
		tasks.answer = func(op string, fields map[string]any) (map[string]any, error) {
			switch {
			case op == "call" && !granted:
				return map[string]any{"ok": true, "result": map[string]any{"ok": false, "error": "forbidden",
					"message": "в этой ВМ нет разрешённых проектов"},
					"ui": map[string]any{"missing_grant": map[string]any{"vm": "vm-05", "project": nil}}}, nil
			case op == "grant":
				granted = true
				return map[string]any{"ok": true, "vm": fields["vm"], "project": "atrice", "folder": fields["folder"],
					"grants": []any{map[string]any{"vm": "vm-05", "project": "atrice", "folder": fields["folder"]}}}, nil
			}
			return inner(op, fields)
		}
		session := toolSession(t, fake, tasks)
		session.tools.grants = nil
		if err := session.send(context.Background(), "Создай"); !errors.Is(err, errTurnWaits) || session.grantAsk == nil {
			t.Fatalf("нет вопроса о проекте: %v", err)
		}
		frame := renderChatScreen(chatView{model: fixtureModel, session: session}, 120, 60)
		if !strings.Contains(frame, "каталог в ВМ: ") || !strings.Contains(frame, "нет разрешённого проекта") {
			t.Fatalf("экран вопроса:\n%s", frame)
		}
		err := session.answerGrant(context.Background(), answer)
		if answer == "" {
			if err != nil || contains(tasks.ops(), "grant") || !strings.Contains(allText(session), "не разрешён") {
				t.Fatalf("отказ разрешать: %v %v", err, tasks.ops())
			}
			continue
		}
		if !errors.Is(err, errTurnWaits) || session.decision == nil || len(session.tools.grants) != 1 {
			t.Fatalf("после разрешения нет карточки: %v", err)
		}
		if request := tasks.requests[len(tasks.requests)-2]; request["folder"] != answer || request["vm"] != "vm-05" {
			t.Fatalf("разрешение: %v", request)
		}
	}
}

// Без сервиса задач (нет v2 или python) чат работает текстом и объясняет почему.
func TestChatWithoutTaskServiceExplainsAndSendsNoTools(t *testing.T) {
	root := t.TempDir()
	tools := openChatTools(root)
	if tools.available() || !strings.Contains(tools.summary(), "недоступно: в репозитории нет v2/taskd") {
		t.Fatalf("без сервиса: %q", tools.summary())
	}
	fake := newToolLiteLLM(t, toolReply{text: "Просто ответ."})
	session := newChatSession(fake.connection(t))
	session.tools = tools
	if err := session.send(context.Background(), "Создай сессию"); err != nil {
		t.Fatal(err)
	}
	if fake.recorded()[0]["tools"] != nil || lastEntry(session).text != "Просто ответ." {
		t.Fatal("без сервиса задач ушли tools или потерян ответ")
	}
	frame := renderChatScreen(chatView{model: fixtureModel, session: session}, 160, 40)
	if !strings.Contains(frame, "Управление сессиями недоступно") {
		t.Fatalf("шапка:\n%s", frame)
	}
}

// --- Сквозной сценарий: настоящий мост taskd, гость стенда, подставной LiteLLM. ---

// syncBuffer — вывод экрана, в который пишут несколько горутин.
type syncBuffer struct {
	mutex sync.Mutex
	data  strings.Builder
}

func (buffer *syncBuffer) Write(data []byte) (int, error) {
	buffer.mutex.Lock()
	defer buffer.mutex.Unlock()
	return buffer.data.Write(data)
}

func (buffer *syncBuffer) String() string {
	buffer.mutex.Lock()
	defer buffer.mutex.Unlock()
	return buffer.data.String()
}

// scriptStep — клавиша, которая нажимается, когда на экране появился текст.
type scriptStep struct {
	waitFor string
	keys    string
	// delay — пауза после появления текста: решение принимается только
	// после защитной паузы decisionGuard.
	delay time.Duration
}

// scriptInput подаёт клавиши, дожидаясь нужного текста на экране.
func scriptInput(t *testing.T, output *syncBuffer, steps []scriptStep) {
	t.Helper()
	saved, savedReady := readMenuInput, inputReady
	position := 0
	readMenuInput = func() ([]byte, error) {
		if position >= len(steps) {
			time.Sleep(50 * time.Millisecond)
			return nil, io.EOF
		}
		step := steps[position]
		deadline := time.Now().Add(60 * time.Second)
		for step.waitFor != "" && !strings.Contains(output.String(), step.waitFor) {
			if time.Now().After(deadline) {
				return nil, fmt.Errorf("на экране не появилось %q", step.waitFor)
			}
			time.Sleep(50 * time.Millisecond)
		}
		time.Sleep(step.delay)
		position++
		return []byte(step.keys), nil
	}
	inputReady = func(time.Duration) bool { time.Sleep(time.Millisecond); return false }
	t.Cleanup(func() { readMenuInput = saved; inputReady = savedReady })
}

func TestOrchestratorChatCreatesSessionEndToEnd(t *testing.T) {
	runChatAssignment(t, "start_task", "")
}

func TestOrchestratorChatSubmitsTaskEndToEnd(t *testing.T) {
	runChatAssignment(t, "submit_task", `"project":"atrice",`)
}

func runChatAssignment(t *testing.T, name, projectField string) {
	t.Helper()
	for _, tool := range []string{"python3", "tmux"} {
		if _, err := exec.LookPath(tool); err != nil {
			t.Skip("нужен " + tool)
		}
	}
	repository, _ := filepath.Abs("..")
	root, store := orchestratorRoot(t)
	if err := os.Symlink(filepath.Join(repository, "v2"), filepath.Join(root, "v2")); err != nil {
		t.Fatal(err)
	}
	stand := filepath.Join(t.TempDir(), "stand")
	t.Setenv("ATRICE_TASKD_STAND_ROOT", stand)
	project := filepath.Join(stand, "home", "atrice") // каталог проекта в «госте» стенда
	fake := newToolLiteLLM(t,
		toolReply{calls: [][2]string{{name, `{"request_id":"req-e2e-00001","vm":"vm-05",` + projectField +
			`"label":"проверка оркестратора","instructions":"Ответь «Готов к работе»"}`}}},
		toolReply{text: "Сессия проверка оркестратора создана, Claude ответил: Готов к работе."})
	if err := store.save(fake.profile(), fixtureKey); err != nil {
		t.Fatal(err)
	}
	output := &syncBuffer{}
	scriptInput(t, output, []scriptStep{
		{"", "\x1b[B", 0},
		{"Управление сессиями: разрешённых проектов нет", "Создай в vm-05 новую сессию Claude с именем проверка " +
			"оркестратора. Попроси Claude ответить Готов к работе", 0},
		{"", "\r", 0},
		{"Ждёт вашего решения.", project, 500 * time.Millisecond},
		{"", "\r", 0},
		{"решение (y/n)", "y", 500 * time.Millisecond},
		{"", "\r", 0},
		{"● Сессия проверка оркестратора создана", "\x1b", 0},
		{"", "\x1b", 0},
	})
	done := make(chan error, 1)
	go func() { menuLoop(root, streams{output: output, errors: io.Discard}, &fakeTerminal{}); done <- nil }()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("%v\n%s", err, tail(output.String()))
		}
	case <-time.After(120 * time.Second):
		t.Fatalf("сценарий не завершился:\n%s", tail(output.String()))
	}
	screen := output.String()
	// Длинные строки на экране переносятся (путь — и посреди слова):
	// сравнение без пробельных символов.
	squeeze := func(value string) string { return strings.Join(strings.Fields(value), "") }
	flat := squeeze(ansiSequence.ReplaceAllString(screen, ""))
	for _, expected := range []string{
		"ВМ: vm-05", "Проект: atrice — каталог в ВМ " + project, "Сессия: новая «проверка оркестратора», tmux atr-",
		"Поручение: Ответь «Готов к работе»", "подтверждено вами", ": выполнена (completed)",
		"Сессия: «проверка оркестратора», vm-05:atr-",
		"Отчёт рабочего (данные рабочего, Atrice их не проверяет): outcome done", "Готов к работе",
	} {
		if !strings.Contains(flat, squeeze(expected)) {
			t.Fatalf("на экране нет %q:\n%s", expected, tail(screen))
		}
	}
	if strings.Contains(screen, fixtureKey) {
		t.Fatal("ключ на экране")
	}
	// Модель видела результат сервиса, но не каталог проекта и не ключ.
	posts := fake.recorded()
	if len(posts) != 2 {
		t.Fatalf("запросов модели %d (ожидались вызов инструмента и итог)", len(posts))
	}
	specs, _ := json.Marshal(posts[0]["tools"])
	if !strings.Contains(string(specs), `"name":"`+name+`"`) || strings.Contains(string(specs), project) {
		t.Fatalf("Неверные инструменты чата %s", specs)
	}
	encoded, _ := json.Marshal(posts[len(posts)-1]["messages"])
	if !strings.Contains(string(encoded), `\"state\":\"completed\"`) || strings.Contains(string(encoded), project) {
		t.Fatalf("результат для модели: %s", encoded)
	}
	// В «госте»: каталог задачи с поручением, доставкой и отчётом.
	reports, _ := filepath.Glob(filepath.Join(stand, "spool", "tsk_*", "report.json"))
	delivered, _ := filepath.Glob(filepath.Join(stand, "spool", "tsk_*", "delivered.json"))
	if len(reports) != 1 || len(delivered) != 1 {
		t.Fatalf("в госте: отчётов %d, доставок %d", len(reports), len(delivered))
	}
	// Разрешение записано человеком, аудит — в базе сервиса.
	principals := readFile(t, filepath.Join(stateRoot(root), "orchestrator", "principals.json"))
	if !strings.Contains(principals, `"tui-chat"`) || !strings.Contains(principals, project) {
		t.Fatalf("principals.json: %s", principals)
	}
	if mode := fileMode(t, filepath.Join(stateRoot(root), "orchestrator", "principals.json")); mode != 0o600 {
		t.Fatalf("права principals.json: %o", mode)
	}
}

// Экран «Проекты в ВМ»: разрешить и убрать проект без ручной правки файла.
func TestProjectsScreenGrantsAndRevokes(t *testing.T) {
	if _, err := exec.LookPath("python3"); err != nil {
		t.Skip("нужен python3")
	}
	repository, _ := filepath.Abs("..")
	root, _ := orchestratorRoot(t)
	os.Symlink(filepath.Join(repository, "v2"), filepath.Join(root, "v2"))
	output := &syncBuffer{}
	scriptInput(t, output, []scriptStep{
		{"ничего — по умолчанию", "vm-05", 0}, {"", "\r", 0}, {"", "atrice", 0}, {"", "\r", 0}, {"", "relative", 0}, {"", "\r", 0},
		{"", "\r", 0},
		{"Не записано: каталог проекта", "\x1b[A", 0}, {"", "\x15", 0}, {"", "/home/agent/atrice", 0},
		{"", "\t", 0}, {"", "\r", 0},
		{"Разрешено: vm-05 / atrice", "\t", 0}, {"", "\r", 0},
		{"Проект убран", "\x1b", 0},
	})
	if err := projectsScreen(root, newKeyFeed(byteKeys), streams{output: output, errors: io.Discard}); err != nil {
		t.Fatalf("%v\n%s", err, tail(output.String()))
	}
	principals := readFile(t, filepath.Join(stateRoot(root), "orchestrator", "principals.json"))
	if strings.Contains(principals, "/home/agent/atrice") {
		t.Fatalf("проект не убран: %s", principals)
	}
}

var ansiSequence = regexp.MustCompile(`\x1b\[[0-9;?]*[A-Za-z]`)

func tail(screen string) string {
	if len(screen) > 6000 {
		return screen[len(screen)-6000:]
	}
	return screen
}

// --- Находки ревью 0011. ---

// Клавиша, нажатая до появления карточки, решением не считается.
func TestTypeAheadDoesNotDecide(t *testing.T) {
	root, store := orchestratorRoot(t)
	fake := newToolLiteLLM(t, toolReply{calls: [][2]string{{"start_task", startArguments}}}, toolReply{text: "Ок."})
	fake.delay = 700 * time.Millisecond
	store.save(fake.profile(), fixtureKey)
	tasks := standardTasks()
	saved := openTaskTools
	openTaskTools = func(string) *chatTools {
		return &chatTools{bridge: tasks, specs: []any{map[string]any{"type": "function"}},
			grants: []taskGrant{{VM: "vm-05", Project: "atrice"}}}
	}
	t.Cleanup(func() { openTaskTools = saved })
	output := &syncBuffer{}
	scriptInput(t, output, []scriptStep{
		{"", "\x1b[B", 0}, {"", "Создай", 0}, {"", "\r", 0},
		{"", "д", 0}, {"", "y", 0}, {"", "\r", 0}, // набрано, пока модель отвечает
		{"Ждёт вашего решения.", "y", 0}, {"", "\r", 0}, // сразу после показа — в защитной паузе
		{"", "y", 600 * time.Millisecond}, {"", "e", 0}, {"", "s", 0}, {"", "!", 0}, {"", "\r", 0}, // не решение
		{"Введите y (подтвердить)", "n", 0}, {"", "\r", 0},
		{"отклонено вами", "\x1b", 0},
	})
	menuLoop(root, streams{output: output, errors: io.Discard}, &fakeTerminal{})
	if contains(tasks.ops(), "approve") || !contains(tasks.ops(), "reject") {
		t.Fatalf("решение по набранному заранее: %v", tasks.ops())
	}
}

// Карточка сохраняет строки поручения; длинное поручение нельзя
// подтвердить, не прочитав целиком.
func TestCardKeepsLinesAndRequiresFullView(t *testing.T) {
	card := fakeCard()
	card["instructions"] = "не удаляй\nничего"
	if shown := decisionCard(card); !strings.Contains(shown, "Поручение: не удаляй\n             ничего") {
		t.Fatalf("строки поручения склеены:\n%s", shown)
	}
	long := strings.Repeat("строка поручения\n", 30) + "ХВОСТ"
	card["instructions"] = long
	shown := decisionCard(card)
	if cardComplete(card) || strings.Contains(shown, "ХВОСТ") || !strings.Contains(shown, "v и Enter — прочитать целиком") ||
		strings.Contains(shown, "y — подтвердить") {
		t.Fatalf("длинное поручение:\n%s", shown)
	}
	decision := &chatDecision{card: card, viewed: cardComplete(card)}
	typed := []string{" ", " ", " ", " ", " ", "\x1b"}
	position := 0
	feed := newKeyFeed(func() menuKey {
		data := []byte(typed[position])
		position++
		return menuKey{key: decodeKey(data), data: data}
	})
	output := &strings.Builder{}
	if err := instructionsPager(decision, feed, streams{output: output}); err != nil {
		t.Fatal(err)
	}
	if !decision.viewed || !strings.Contains(output.String(), "ХВОСТ") || !strings.Contains(output.String(), "ВМ:") {
		t.Fatal("пролистанное до конца назначение не считается прочитанным")
	}
	// Одна длинная строка (меньше предела символов) в окне 80×24 не помещается:
	// без просмотра «y» не принимается.
	card["instructions"] = strings.Repeat("слово ", 140)
	if !cardComplete(card) || cardFits(card, 80, 24) || !cardFits(card, 200, 60) {
		t.Fatal("помещаемость карточки считается не по строкам экрана")
	}
	if (chatView{}).cardReadable(&chatDecision{card: card}) {
		t.Fatal("карточку, не видную целиком, можно подтвердить")
	}
}

// Esc во время start_task: вызов доводится до конца, карточка появляется,
// висящей задачи без карточки нет.
func TestEscDuringStartTaskStillShowsCard(t *testing.T) {
	fake := newToolLiteLLM(t, toolReply{calls: [][2]string{{"start_task", startArguments}}})
	tasks := standardTasks()
	inner := tasks.answer
	tasks.answer = func(op string, fields map[string]any) (map[string]any, error) {
		if op == "call" {
			time.Sleep(300 * time.Millisecond)
		}
		return inner(op, fields)
	}
	slow := &slowTasks{fakeTasks: tasks}
	session := toolSession(t, fake, slow)
	ctx, cancel := context.WithCancel(context.Background())
	slow.onCall = cancel // Esc сразу после отправки вызова
	if err := session.send(ctx, "Создай"); !errors.Is(err, errTurnWaits) {
		t.Fatalf("ход: %v", err)
	}
	if decision, _ := session.mode(); decision == nil {
		t.Fatal("карточка потеряна")
	}
}

// slowTasks вызывает onCall при отправке вызова инструмента.
type slowTasks struct {
	*fakeTasks
	onCall func()
}

func (tasks *slowTasks) request(ctx context.Context, op string, fields map[string]any) (map[string]any, error) {
	if op == "call" && tasks.onCall != nil {
		tasks.onCall()
	}
	return tasks.fakeTasks.request(ctx, op, fields)
}

// Параллельные вызовы с одним index и разными id — разные вызовы.
func TestParallelToolCallsWithSameIndex(t *testing.T) {
	fake := newToolLiteLLM(t, toolReply{calls: [][2]string{{"get_task", `{"task_id":"` + fakeTaskID + `"}`},
		{"list_sessions", `{}`}}}, toolReply{text: "Ок."})
	fake.sameIndex = true
	tasks := standardTasks()
	session := toolSession(t, fake, tasks)
	if err := session.send(context.Background(), "Что с задачами?"); err != nil {
		t.Fatal(err)
	}
	var names []any
	for _, request := range tasks.requests {
		names = append(names, request["name"])
	}
	if fmt.Sprint(names) != "[get_task list_sessions]" {
		t.Fatalf("вызовы: %v", names)
	}
}

// Ошибка связи при подтверждении: исход берётся у сервиса. Задача ещё ждёт —
// карточка остаётся; состояние неизвестно — так и сказано, без выдумки.
func TestDecisionTransportFailureAsksService(t *testing.T) {
	for _, state := range []string{"awaiting_approval", ""} {
		fake := newToolLiteLLM(t, toolReply{calls: [][2]string{{"start_task", startArguments}}}, toolReply{text: "Ок."})
		tasks := standardTasks()
		inner := tasks.answer
		tasks.answer = func(op string, fields map[string]any) (map[string]any, error) {
			switch op {
			case "approve":
				return nil, errors.New("сервис задач не ответил за 20 с")
			case "status":
				if state == "" {
					return nil, errors.New("сервис задач остановился")
				}
				return fakeStatus(state), nil
			}
			return inner(op, fields)
		}
		session := toolSession(t, fake, tasks)
		session.send(context.Background(), "Создай")
		err := session.decide(context.Background(), true)
		decision, _ := session.mode()
		if state != "" && (!errors.Is(err, errTurnWaits) || decision == nil ||
			!strings.Contains(allText(session), "по-прежнему ждёт вашего решения")) {
			t.Fatalf("ждёт решения: %v\n%s", err, allText(session))
		}
		if state == "" && (err != nil || decision != nil || !strings.Contains(allText(session), "исход решения") ||
			strings.Contains(allText(session), "не отправлялась")) {
			t.Fatalf("неизвестный исход: %v\n%s", err, allText(session))
		}
	}
}

// Мост перестал отвечать во время ожидания: Atrice объясняет и отдаёт ход модели.
func TestWatchGivesUpWithDiagnosis(t *testing.T) {
	taskWatchInterval = 5 * time.Millisecond
	fake := newToolLiteLLM(t, toolReply{calls: [][2]string{{"start_task", startArguments}}}, toolReply{text: "Не знаю итога."})
	tasks := standardTasks()
	inner := tasks.answer
	tasks.answer = func(op string, fields map[string]any) (map[string]any, error) {
		if op == "status" {
			return map[string]any{"ok": false, "error": "bridge-error", "message": "OperationalError"}, nil
		}
		return inner(op, fields)
	}
	session := toolSession(t, fake, tasks)
	session.send(context.Background(), "Создай")
	if err := session.decide(context.Background(), true); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(allText(session), "состояние задачи "+fakeTaskID+" не получено: OperationalError") ||
		lastEntry(session).text != "Не знаю итога." {
		t.Fatalf("диагностика:\n%s", allText(session))
	}
}

// Ключ модели, записанный в JSON через \uXXXX, тоже не уходит в сервис.
func TestEscapedKeyInArgumentsIsNotExecuted(t *testing.T) {
	escaped := ""
	for _, symbol := range fixtureKey {
		escaped += fmt.Sprintf("\\u%04x", symbol)
	}
	arguments := `{"request_id":"req-key-00002","vm":"vm-05","label":"x","instructions":"` + escaped + `"}`
	fake := newToolLiteLLM(t, toolReply{calls: [][2]string{{"start_task", arguments}}}, toolReply{text: "Ок."})
	tasks := standardTasks()
	session := toolSession(t, fake, tasks)
	session.send(context.Background(), "Сделай")
	if len(tasks.ops()) != 0 {
		t.Fatalf("ключ ушёл в сервис: %v", tasks.ops())
	}
}

// После предела раундов вызовы модели не исполняются.
func TestToolRoundsLimit(t *testing.T) {
	saved := chatToolRounds
	chatToolRounds = 1
	t.Cleanup(func() { chatToolRounds = saved })
	fake := newToolLiteLLM(t, toolReply{calls: [][2]string{{"list_sessions", `{}`}}},
		toolReply{calls: [][2]string{{"list_sessions", `{}`}}})
	tasks := standardTasks()
	session := toolSession(t, fake, tasks)
	if err := session.send(context.Background(), "Сколько сессий?"); err != nil {
		t.Fatal(err)
	}
	if len(tasks.requests) != 1 || fake.recorded()[1]["tools"] != nil ||
		!strings.Contains(lastEntry(session).note, "не исполнено") {
		t.Fatalf("после предела: %d вызовов", len(tasks.requests))
	}
}
