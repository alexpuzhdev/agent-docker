package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"
	"unicode"
)

// Чат с моделью оркестратора — минимальный диалог из TUI по сохранённому
// хостовому профилю. Первый этап: без инструментов и без доступа к рабочим
// ВМ — запросы идут только к LiteLLM, тем же клиентом, что и проверки
// /orchestrator. История живёт в памяти, пока открыт экран, и никуда не
// пишется.

const (
	// chatOutputTokens — лимит вывода одного ответа. Без лимита запрос не
	// отправляется (см. modelConnection.complete).
	chatOutputTokens = 2048
	// chatHistoryLimit — сколько последних реплик уходит модели как контекст.
	chatHistoryLimit = 40
)

// chatEntry — строка истории на экране.
type chatEntry struct {
	role string // "user" | "assistant" | "atrice"
	text string
	// note — пометка под репликой: время ответа, отмена, ошибка.
	note    string
	failed  bool
	pending bool
	// started — когда ушёл запрос; reasoning — поток уже прислал непустой
	// reasoning_content. Нужны только индикатору «Модель рассуждает»: текст
	// рассуждения не показывается, не хранится и в контекст не входит.
	started   time.Time
	reasoning bool
}

// chatSession — диалог: контекст для модели и то, что видно на экране.
// Контекст содержит только завершённые ходы: прерванный или неудачный ход
// модели не отправляется, а на экране остаётся с пометкой.
//
// Реплики Atrice (role "atrice") — факты исполнения: что вернул сервис
// задач, что решил человек, в каком состоянии задача. Текст модели в них не
// попадает и за результат исполнения не выдаётся.
type chatSession struct {
	connection modelConnection
	context    []any
	mutex      sync.Mutex
	entries    []chatEntry
	tools      *chatTools
	turn       *chatTurn
	decision   *chatDecision
	grantAsk   *chatGrantAsk
}

func newChatSession(connection modelConnection) *chatSession {
	return &chatSession{connection: connection}
}

// view — копия истории для отрисовки: поток дописывает её из другой горутины.
func (session *chatSession) view() []chatEntry {
	session.mutex.Lock()
	defer session.mutex.Unlock()
	return append([]chatEntry{}, session.entries...)
}

// request — сообщения для модели: последние ходы и новая реплика.
func (session *chatSession) request(text string) []any {
	messages := append([]any{}, session.context...)
	if len(messages) > chatHistoryLimit {
		messages = messages[len(messages)-chatHistoryLimit:]
		// История не начинается с результата инструмента без его вызова.
		for len(messages) > 0 {
			if _, orphan := messages[0].(toolResultMessage); !orphan {
				break
			}
			messages = messages[1:]
		}
	}
	return append(messages, chatMessage{Role: "user", Content: text})
}

// add дописывает реплику и возвращает её номер.
func (session *chatSession) add(entry chatEntry) int {
	session.mutex.Lock()
	defer session.mutex.Unlock()
	session.entries = append(session.entries, entry)
	return len(session.entries) - 1
}

// update меняет реплику под блокировкой.
func (session *chatSession) update(index int, change func(*chatEntry)) {
	session.mutex.Lock()
	defer session.mutex.Unlock()
	change(&session.entries[index])
}

// say — реплика Atrice.
func (session *chatSession) say(text string, failed bool) int {
	return session.add(chatEntry{role: "atrice", text: text, failed: failed})
}

// waiting — ход остановлен на решении человека.
func (session *chatSession) waiting() bool {
	decision, ask := session.mode()
	return decision != nil || ask != nil
}

// mode — чего ждёт ход: решения по назначению или ответа о проекте. Экран
// читает это, пока ход идёт в другой горутине, поэтому — под блокировкой.
func (session *chatSession) mode() (*chatDecision, *chatGrantAsk) {
	session.mutex.Lock()
	defer session.mutex.Unlock()
	return session.decision, session.grantAsk
}

func (session *chatSession) setMode(decision *chatDecision, ask *chatGrantAsk) {
	session.mutex.Lock()
	defer session.mutex.Unlock()
	session.decision, session.grantAsk = decision, ask
}

// send отправляет реплику и ведёт ход: ответ модели, вызовы инструментов,
// снова модель — пока модель не ответит текстом или ход не остановится на
// решении человека (errTurnWaits). Контекст пополняется только при успехе.
func (session *chatSession) send(ctx context.Context, text string) error {
	session.turn = &chatTurn{messages: session.request(text)}
	session.add(chatEntry{role: "user", text: text})
	return session.run(ctx)
}

// run продолжает ход с того места, где он остановился.
func (session *chatSession) run(ctx context.Context) error {
	for {
		turn := session.turn
		if turn == nil {
			return nil
		}
		if turn.next < len(turn.calls) {
			if err := session.execute(ctx, turn.calls[turn.next]); err != nil {
				if !errors.Is(err, errTurnWaits) {
					session.interrupt("ход прерван до исполнения")
				}
				return err
			}
			continue
		}
		if err := session.generate(ctx); err != nil {
			return err
		}
	}
}

// generate — один запрос к модели в рамках хода.
func (session *chatSession) generate(ctx context.Context) error {
	turn := session.turn
	var tools []any
	if session.tools.available() && turn.rounds < chatToolRounds {
		tools = session.tools.specs
	}
	answer := session.add(chatEntry{role: "assistant", pending: true, started: time.Now()})
	result, err := session.connection.completeWith(ctx, generationRequest{messages: turn.messages, tools: tools,
		tokens: chatOutputTokens, stream: true, usage: true, observer: streamObserver{
			content: func(delta string) {
				session.update(answer, func(entry *chatEntry) { entry.text += delta })
			},
			reasoning: func() {
				session.update(answer, func(entry *chatEntry) { entry.reasoning = true })
			},
		}})
	session.mutex.Lock()
	entry := &session.entries[answer]
	entry.pending = false
	if err != nil {
		var failure *generationFailure
		entry.failed = true
		switch {
		case errors.As(err, &failure) && failure.canceled:
			entry.note = "прервано (Esc); этот ход не войдёт в контекст"
		case contextOverflow(err.Error()):
			entry.note = err.Error() + "; похоже, история не помещается в контекст модели: Ctrl+L — очистить историю"
		default:
			entry.note = err.Error() + "; этот ход не войдёт в контекст"
		}
		session.mutex.Unlock()
		session.interrupt("")
		return err
	}
	entry.text = result.text
	entry.note = chatMetrics(result)
	if result.finish == "length" {
		entry.note += fmt.Sprintf("; ответ обрезан лимитом %d токенов", chatOutputTokens)
	}
	if len(result.notes) > 0 {
		entry.note += "; " + strings.Join(result.notes, "; ")
	}
	if len(result.toolCalls) > 0 && len(tools) == 0 {
		// Инструменты не предлагались (предел раундов или их нет): вызовы не исполняются.
		entry.note += "; модель запросила инструменты, когда их не предлагали — не исполнено"
		if strings.TrimSpace(entry.text) == "" {
			entry.text = "(модель не ответила текстом)"
		}
		result.toolCalls = nil
	}
	if len(result.toolCalls) == 0 {
		session.mutex.Unlock()
		session.context = append(turn.messages, chatMessage{Role: "assistant", Content: result.text})
		session.turn = nil
		return nil
	}
	var names []string
	wire := make([]wireToolCall, len(result.toolCalls))
	for index := range result.toolCalls {
		call := &result.toolCalls[index]
		if call.ID == "" {
			call.ID = fmt.Sprintf("call_%d_%d", turn.rounds, index)
		}
		names = append(names, plainText(call.Name))
		wire[index].ID, wire[index].Type = call.ID, "function"
		wire[index].Function.Name, wire[index].Function.Arguments = call.Name, call.Arguments
	}
	if strings.TrimSpace(entry.text) == "" {
		entry.text = "(запрашивает инструменты: " + strings.Join(names, ", ") + ")"
	}
	entry.note = "запрос инструментов " + strings.Join(names, ", ") + "; " + entry.note
	session.mutex.Unlock()
	turn.messages = append(turn.messages, toolRequestMessage{Role: "assistant", Content: result.text, ToolCalls: wire})
	turn.calls, turn.next = result.toolCalls, 0
	turn.rounds++
	return nil
}

// complete записывает результат текущего вызова и переходит к следующему.
func (session *chatSession) complete(content any) {
	turn := session.turn
	turn.messages = append(turn.messages, toolResult(turn.calls[turn.next], content))
	turn.next++
}

// interrupt завершает ход досрочно. Если инструменты уже исполнялись, их
// вызовы и результаты остаются в контексте (неисполненные — с пометкой):
// модель должна знать, что назначено. Иначе ход в контекст не входит.
func (session *chatSession) interrupt(reason string) {
	turn := session.turn
	session.turn = nil
	session.setMode(nil, nil)
	if turn == nil || turn.rounds == 0 || len(turn.calls) == 0 {
		return
	}
	if reason == "" {
		reason = "ход прерван"
	}
	for turn.next < len(turn.calls) {
		turn.messages = append(turn.messages, toolResult(turn.calls[turn.next],
			map[string]any{"ok": false, "error": "not-executed", "message": reason}))
		turn.next++
	}
	session.context = turn.messages
}

// execute исполняет вызов инструмента через сервис задач.
func (session *chatSession) execute(ctx context.Context, call toolCall) error {
	if !session.tools.available() {
		session.say("Atrice: модель вызвала "+plainText(call.Name)+", но управление сессиями недоступно — отказано.", true)
		session.complete(map[string]any{"ok": false, "error": "unavailable", "message": "управление сессиями недоступно"})
		return nil
	}
	var arguments map[string]any
	if strings.TrimSpace(call.Arguments) == "" {
		arguments = map[string]any{}
	} else if json.Unmarshal([]byte(call.Arguments), &arguments) != nil || arguments == nil {
		session.say("Atrice: аргументы вызова "+plainText(call.Name)+" не JSON-объект — отказано.", true)
		session.complete(map[string]any{"ok": false, "error": "bad-arguments", "message": "аргументы — объект JSON"})
		return nil
	}
	if session.connection.containsKey(call.Arguments) || containsKeyIn(session.connection, arguments) {
		session.say("Atrice: в аргументах "+plainText(call.Name)+" ключ модели — вызов не исполнен.", true)
		session.complete(map[string]any{"ok": false, "error": "instructions-rejected",
			"message": "в аргументах учётные данные модели"})
		return nil
	}
	// start_task меняет состояние сервиса: его исход нужен целиком, поэтому
	// Esc его не обрывает (иначе задача осталась бы без карточки).
	callContext := ctx
	if call.Name == "start_task" {
		callContext = context.WithoutCancel(ctx)
	}
	reply, err := session.tools.bridge.request(callContext, "call", map[string]any{"name": call.Name, "arguments": arguments})
	if err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if call.Name == "start_task" {
			// Запрос мог дойти до сервиса позже: задача тогда ждёт решения без карточки.
			session.say("Atrice: сервис задач не ответил на назначение ("+plainText(err.Error())+"): исход "+
				"неизвестен. Если задача появилась (/tasks, «ждёт подтверждения»), отмените её: /cancel tsk_….", true)
			session.complete(map[string]any{"ok": false, "error": "unknown-outcome",
				"message": "сервис задач не подтвердил назначение; оператор проверит"})
			return nil
		}
		session.say("Atrice: сервис задач недоступен ("+plainText(err.Error())+"); вызов "+plainText(call.Name)+
			" не исполнен.", true)
		session.complete(map[string]any{"ok": false, "error": "unavailable", "message": "сервис задач недоступен"})
		return nil
	}
	result, _ := reply["result"].(map[string]any)
	ui, _ := reply["ui"].(map[string]any)
	if result == nil {
		result = map[string]any{"ok": false, "error": text(reply, "error"), "message": text(reply, "message")}
	}
	ok, _ := result["ok"].(bool)
	switch {
	case call.Name == "start_task" && ok && text(result, "state") == "awaiting_approval" && ui != nil:
		session.setMode(&chatDecision{call: call, result: result, card: ui}, nil)
		session.say(decisionCard(ui), false)
		return errTurnWaits
	case call.Name == "start_task" && ok:
		// Тот же request_id: назначение уже решено раньше — повторно не спрашиваем.
		session.say("Atrice: это назначение уже было (задача "+text(result, "task_id")+", "+
			taskStateWord(text(result, "state"))+"): повторного подтверждения не нужно.", false)
		return session.follow(ctx, result, "решено ранее")
	case call.Name == "start_task" && text(result, "error") == "forbidden" && ui["missing_grant"] != nil:
		missing, _ := ui["missing_grant"].(map[string]any)
		ask := &chatGrantAsk{call: call, result: result, vm: text(missing, "vm"), project: text(missing, "project")}
		session.setMode(nil, ask)
		project := "проекта"
		if ask.project != "" {
			project = "проекта " + ask.project
		}
		session.say("Atrice: в "+ask.vm+" нет разрешённого "+project+" для чата. Чтобы разрешить, "+
			"введите каталог проекта внутри ВМ (например /home/agent/atrice) или «имя каталог» и нажмите Enter; "+
			"Esc — не разрешать (модель получит отказ).", false)
		return errTurnWaits
	}
	session.say(toolSummary(plainText(call.Name), result), !ok)
	session.complete(result)
	return nil
}

// decide — решение человека по назначению: подтвердить или отклонить.
// Запрос решения Esc не обрывает: его исход должен быть известен. Если
// мост не ответил, состояние задачи спрашивается у сервиса, а не
// придумывается; пока задача ждёт решения, карточка остаётся.
func (session *chatSession) decide(ctx context.Context, approve bool) error {
	decision, _ := session.mode()
	if decision == nil {
		return nil
	}
	session.setMode(nil, nil)
	taskID := text(decision.result, "task_id")
	operation := "approve"
	if !approve {
		operation = "reject"
	}
	reply, err := session.tools.bridge.request(context.WithoutCancel(ctx), operation, map[string]any{"task_id": taskID})
	ok, _ := reply["ok"].(bool)
	if err != nil {
		status, statusErr := session.tools.bridge.request(context.WithoutCancel(ctx), "status",
			map[string]any{"task_id": taskID})
		state := text(status, "state")
		switch {
		case statusErr != nil || status["ok"] != true:
			session.say("Atrice: исход решения по задаче "+taskID+" неизвестен ("+plainText(err.Error())+
				"); проверьте /status "+taskID+".", true)
			session.complete(map[string]any{"ok": false, "error": "unknown-outcome", "task_id": taskID,
				"message": "решение оператора не подтверждено сервисом"})
			return session.run(ctx)
		case state == "awaiting_approval":
			session.setMode(decision, nil)
			session.say("Atrice: решение не записано ("+plainText(err.Error())+"); задача "+taskID+
				" по-прежнему ждёт вашего решения.", true)
			return errTurnWaits
		}
		reply, ok = map[string]any{"error": "wrong-state", "message": "состояние " + state}, false
	}
	if !approve {
		if !ok && text(reply, "error") != "wrong-state" {
			session.setMode(decision, nil)
			session.say("Atrice: отказ не принят: "+text(reply, "message")+"; задача ждёт решения.", true)
			return errTurnWaits
		}
		if ok {
			session.say("Atrice: отклонено вами — задача "+taskID+" в ВМ не отправлялась.", false)
			session.complete(map[string]any{"ok": true, "task_id": taskID, "state": "rejected",
				"operator_decision": "оператор отклонил назначение"})
			return session.run(ctx)
		}
		session.say("Atrice: задача "+taskID+" уже решена раньше ("+text(reply, "message")+").", false)
		return session.follow(ctx, decision.result, "решено ранее")
	}
	switch {
	case !ok && text(reply, "error") == "wrong-state":
		session.say("Atrice: задача "+taskID+" уже решена раньше ("+text(reply, "message")+"): повторное "+
			"подтверждение ничего не меняет.", false)
	case !ok:
		session.say("Atrice: подтверждение не принято: "+text(reply, "message"), true)
		session.complete(map[string]any{"ok": false, "error": text(reply, "error"), "task_id": taskID})
		return session.run(ctx)
	default:
		session.say("Atrice: подтверждено вами. Atrice доставляет поручение в "+text(decision.card, "vm")+".", false)
	}
	return session.follow(ctx, decision.result, "оператор подтвердил назначение")
}

// containsKeyIn — ключ модели в разобранных значениях аргументов (в сыром
// JSON он мог быть записан через \uXXXX).
func containsKeyIn(connection modelConnection, value any) bool {
	switch typed := value.(type) {
	case string:
		return connection.containsKey(typed)
	case map[string]any:
		for key, field := range typed {
			if connection.containsKey(key) || containsKeyIn(connection, field) {
				return true
			}
		}
	case []any:
		for _, field := range typed {
			if containsKeyIn(connection, field) {
				return true
			}
		}
	}
	return false
}

// follow ждёт итога задачи и отдаёт модели фактическое состояние из сервиса.
func (session *chatSession) follow(ctx context.Context, result map[string]any, decision string) error {
	taskID := text(result, "task_id")
	if err := session.watch(ctx, taskID); errors.Is(err, errWatchFailed) {
		session.complete(map[string]any{"ok": false, "error": "unavailable", "task_id": taskID,
			"operator_decision": decision, "message": "состояние задачи не получено"})
		return session.run(ctx)
	} else if err != nil {
		session.complete(map[string]any{"ok": true, "task_id": taskID, "operator_decision": decision,
			"note": "оператор прервал ожидание; задача продолжается в ВМ"})
		session.interrupt("ход прерван оператором")
		return err
	}
	reply, err := session.tools.bridge.request(ctx, "call", map[string]any{"name": "get_task",
		"arguments": map[string]any{"task_id": taskID}})
	view, _ := reply["result"].(map[string]any)
	if err != nil || view == nil {
		view = map[string]any{"ok": false, "error": "unavailable", "task_id": taskID}
	}
	view["operator_decision"] = decision
	session.complete(view)
	return session.run(ctx)
}

// watch показывает состояние задачи по сервису, пока она не завершится или
// не потребует решения; Esc прерывает ожидание, но не задачу.
func (session *chatSession) watch(ctx context.Context, taskID string) error {
	entry := session.add(chatEntry{role: "atrice", text: "Atrice: задача " + taskID + " — проверяю состояние…",
		pending: true, started: time.Now()})
	failures := 0
	for {
		status, err := session.tools.bridge.request(ctx, "status", map[string]any{"task_id": taskID})
		if err != nil && ctx.Err() == nil || err == nil && status["ok"] != true {
			failures++
			if failures >= taskWatchFailures {
				problem := text(status, "message")
				if err != nil {
					problem = plainText(err.Error())
				}
				session.update(entry, func(shown *chatEntry) {
					shown.pending, shown.failed = false, true
					shown.text = "Atrice: состояние задачи " + taskID + " не получено: " + problem +
						". Задача в сервисе не менялась; /status " + taskID + " — проверить позже."
				})
				return errWatchFailed
			}
		} else if err == nil {
			failures = 0
			if ok, _ := status["ok"].(bool); ok {
				done, _ := status["final"].(bool)
				done = done || text(status, "state") == "needs_attention"
				session.update(entry, func(shown *chatEntry) {
					shown.text = statusCard(status, done)
					shown.pending = !done
					shown.failed = done && text(status, "state") != "completed"
				})
				if done {
					return nil
				}
			}
		}
		select {
		case <-ctx.Done():
			session.update(entry, func(shown *chatEntry) {
				shown.pending = false
				shown.note = "ожидание прервано (Esc): задача продолжается; /status " + taskID +
					" — состояние, /cancel " + taskID + " — отменить"
			})
			return ctx.Err()
		case <-time.After(taskWatchInterval):
		}
	}
}

// answerGrant — ответ человека на вопрос о проекте: каталог или «имя каталог».
// Пустой ответ (или Esc) — не разрешать.
func (session *chatSession) answerGrant(ctx context.Context, answer string) error {
	_, ask := session.mode()
	if ask == nil {
		return nil
	}
	fields := strings.Fields(answer)
	if len(fields) == 0 {
		session.setMode(nil, nil)
		session.say("Atrice: проект в "+ask.vm+" не разрешён — модель получила отказ.", false)
		session.complete(dict(ask.result, "operator", "оператор не разрешил проект в этой ВМ"))
		return session.run(ctx)
	}
	request := map[string]any{"vm": ask.vm, "folder": fields[len(fields)-1]}
	switch {
	case len(fields) == 2:
		request["project"] = fields[0]
	case len(fields) > 2:
		session.say("Atrice: ответ — каталог или «имя каталог»; попробуйте ещё раз или Esc.", true)
		return errTurnWaits
	case ask.project != "":
		request["project"] = ask.project
	}
	reply, err := session.tools.bridge.request(ctx, "grant", request)
	if err != nil {
		session.say("Atrice: разрешение не записано: "+plainText(err.Error()), true)
		return errTurnWaits
	}
	if ok, _ := reply["ok"].(bool); !ok {
		session.say("Atrice: разрешение не записано: "+text(reply, "message")+". Попробуйте ещё раз или Esc.", true)
		return errTurnWaits
	}
	session.setMode(nil, nil)
	session.tools.setGrants(decodeGrants(reply["grants"]))
	session.say("Atrice: разрешено вами — проект "+text(reply, "project")+" в "+text(reply, "vm")+
		" (каталог "+text(reply, "folder")+"). Повторяю вызов модели.", false)
	// Тот же вызов исполняется заново, теперь с разрешением.
	return session.run(ctx)
}

// dict — копия ответа с добавленным полем.
func dict(source map[string]any, key string, value any) map[string]any {
	copied := make(map[string]any, len(source)+1)
	for name, field := range source {
		copied[name] = field
	}
	copied[key] = value
	return copied
}

// command — команды чата для человека, без модели: /tasks, /status, /cancel.
func (session *chatSession) command(ctx context.Context, line string) error {
	session.add(chatEntry{role: "user", text: line})
	if !session.tools.available() {
		session.say("Atrice: команды задач недоступны — "+session.tools.summary(), true)
		return nil
	}
	fields := strings.Fields(line)
	name := strings.ToLower(fields[0])
	argument := ""
	if len(fields) > 1 {
		argument = fields[1]
	}
	switch {
	case name == "/tasks" || name == "/задачи":
		reply, err := session.tools.bridge.request(ctx, "tasks", nil)
		if err != nil {
			session.say("Atrice: "+plainText(err.Error()), true)
			return nil
		}
		tasks, _ := reply["tasks"].([]any)
		lines := []string{"Atrice: задачи чата (последние 10):"}
		for _, raw := range tasks {
			if task, ok := raw.(map[string]any); ok {
				lines = append(lines, "  "+text(task, "task_id")+"  "+text(task, "vm")+"  «"+text(task, "label")+"»  "+
					taskStateWord(text(task, "state")))
			}
		}
		if len(tasks) == 0 {
			lines = append(lines, "  нет")
		}
		session.say(strings.Join(lines, "\n"), false)
	case (name == "/status" || name == "/статус") && isTask(argument):
		status, err := session.tools.bridge.request(ctx, "status", map[string]any{"task_id": argument})
		if err != nil || status["ok"] != true {
			session.say("Atrice: состояние не получено: "+text(status, "message")+errorText(err), true)
			return nil
		}
		final, _ := status["final"].(bool)
		session.say(statusCard(status, final || text(status, "state") == "needs_attention"), false)
	case (name == "/cancel" || name == "/отмена") && isTask(argument):
		reply, err := session.tools.bridge.request(ctx, "cancel", map[string]any{"task_id": argument})
		switch {
		case err != nil:
			session.say("Atrice: отмена не записана: "+plainText(err.Error()), true)
		case reply["ok"] != true:
			session.say("Atrice: отмена не принята: "+text(reply, "message"), true)
		case text(reply, "state") == "cancelled":
			session.say("Atrice: задача "+argument+" отменена до доставки — в ВМ ничего не отправлялось.", false)
		default:
			session.say("Atrice: отмена записана — Atrice прерывает задачу "+argument+" в ВМ (Escape в её сессии); "+
				"/status "+argument+" — проверить.", false)
		}
	case (name == "/resolve" || name == "/сбой") && isTask(argument):
		reply, err := session.tools.bridge.request(ctx, "resolve", map[string]any{"task_id": argument})
		switch {
		case err != nil:
			session.say("Atrice: решение не записано: "+plainText(err.Error()), true)
		case reply["ok"] != true:
			session.say("Atrice: решение не принято: "+text(reply, "message"), true)
		default:
			session.say("Atrice: задача "+argument+" закрыта как failed по вашему решению. Если сессия больше не "+
				"нужна, освободите место: /release <session_id из /status>.", false)
		}
	case (name == "/release" || name == "/освободить") && strings.HasPrefix(argument, "vm-"):
		reply, err := session.tools.bridge.request(ctx, "release", map[string]any{"session_id": argument})
		switch {
		case err != nil:
			session.say("Atrice: место не освобождено: "+plainText(err.Error()), true)
		case reply["ok"] != true:
			session.say("Atrice: место не освобождено: "+text(reply, "message"), true)
		default:
			session.say("Atrice: место сессии "+argument+" освобождено; саму сессию в ВМ Atrice не закрывает.", false)
		}
	default:
		session.say("Atrice: команды — /tasks, /status tsk_…, /cancel tsk_…, /resolve tsk_… (задачу, ждущую "+
			"оператора, — в failed), /release vm-NN:atr-… (освободить место сессии)", true)
	}
	return nil
}

func errorText(err error) string {
	if err == nil {
		return ""
	}
	return plainText(err.Error())
}

// chatMetrics — пометка под ответом: время до первого содержательного
// фрагмента потока, до первого видимого текста, полное время и usage. Для
// ответа без потока время до первого токена не измерено и не выдаётся.
func chatMetrics(result completion) string {
	var parts []string
	if result.streamed {
		parts = append(parts, moment(result.firstFragment, "до первого фрагмента", "фрагментов не было"),
			moment(result.firstContent, "до первого текста", "видимого текста не было"))
	} else {
		parts = append(parts, "ответ без потока: время до первого токена не измерено")
	}
	note := strings.Join(append(parts, seconds(result.total)+" всего"), ", ")
	switch usage := result.usage; {
	case usage.present:
		var counts []string
		if usage.reasoningTokens != nil {
			counts = append(counts, fmt.Sprintf("reasoning_tokens %d", *usage.reasoningTokens))
		} else {
			counts = append(counts, "в usage нет reasoning_tokens")
		}
		if usage.completionTokens != nil {
			counts = append(counts, fmt.Sprintf("completion_tokens %d", *usage.completionTokens))
		}
		note += "; " + strings.Join(counts, ", ")
	case result.usageRefused:
		note += "; usage не запрошен: сервер отклонил stream_options"
	case result.usageLost && result.usageWait > 0:
		note += "; usage не пришёл за " + seconds(result.usageWait) + " после конца ответа"
	case result.usageLost:
		note += "; usage не получен: поток прервался после конца ответа"
	default:
		note += "; сервер не прислал usage"
	}
	if result.reasoning && result.usage.reasoningTokens == nil {
		note += "; модель рассуждала"
	}
	return note
}

// moment — измеренный момент словами или пометка, что его не было.
func moment(value elapsed, label, absent string) string {
	if !value.known {
		return absent
	}
	return seconds(value.duration) + " " + label
}

// contextOverflow — отказ сервера из-за длины контекста.
func contextOverflow(message string) bool {
	lower := strings.ToLower(message)
	for _, marker := range []string{"context length", "context_length", "maximum context", "context window",
		"too many tokens", "prompt is too long", "reduce the length"} {
		if strings.Contains(lower, marker) {
			return true
		}
	}
	return false
}

// clear забывает историю: и контекст для модели, и то, что на экране.
func (session *chatSession) clear() {
	session.mutex.Lock()
	defer session.mutex.Unlock()
	session.context, session.entries = nil, nil
	session.turn, session.decision, session.grantAsk = nil, nil, nil
}

// displayText делает текст модели безопасным для терминала: убирает
// управляющие символы (escape-последовательности, BEL, C1) и невидимые
// символы форматирования, сохраняя переводы строк; табуляция — пробелы.
func displayText(text string) []string {
	var lines []string
	for _, row := range strings.Split(strings.ReplaceAll(text, "\r\n", "\n"), "\n") {
		row = strings.ReplaceAll(row, "\t", "    ")
		row = strings.Map(func(symbol rune) rune {
			if control(symbol) || unicode.Is(unicode.Cf, symbol) {
				return -1
			}
			return symbol
		}, row)
		lines = append(lines, row)
	}
	return lines
}

// cellWidth — сколько ячеек терминала занимает символ: комбинирующие —
// ноль, широкие (CJK, полноширинные, эмодзи) — две, прочие — одну.
func cellWidth(symbol rune) int {
	switch {
	case unicode.In(symbol, unicode.Mn, unicode.Me):
		return 0
	case symbol >= 0x1100 && symbol <= 0x115f, symbol >= 0x2e80 && symbol <= 0xa4cf && symbol != 0x303f,
		symbol >= 0xac00 && symbol <= 0xd7a3, symbol >= 0xf900 && symbol <= 0xfaff, symbol >= 0xfe30 && symbol <= 0xfe4f,
		symbol >= 0xff00 && symbol <= 0xff60, symbol >= 0xffe0 && symbol <= 0xffe6,
		symbol >= 0x1f300 && symbol <= 0x1faff, symbol >= 0x20000 && symbol <= 0x3fffd:
		return 2
	}
	return 1
}

// wrapText переносит строки по ширине в ячейках терминала, предпочитая
// границы слов и не отрывая комбинирующие символы от основы.
func wrapText(rows []string, width int) []string {
	if width < 10 {
		width = 10
	}
	var wrapped []string
	for _, row := range rows {
		runes := []rune(row)
		for start := 0; ; {
			cells, end, lastSpace := 0, start, -1
			for end < len(runes) && cells+cellWidth(runes[end]) <= width {
				cells += cellWidth(runes[end])
				if runes[end] == ' ' {
					lastSpace = end
				}
				end++
			}
			for end < len(runes) && cellWidth(runes[end]) == 0 {
				end++
			}
			if end >= len(runes) {
				wrapped = append(wrapped, string(runes[start:]))
				break
			}
			if lastSpace > start+(end-start)/2 {
				end = lastSpace
			}
			if end == start {
				end = start + 1
			}
			wrapped = append(wrapped, string(runes[start:end]))
			start = end
			for start < len(runes) && runes[start] == ' ' {
				start++
			}
			if start >= len(runes) {
				break
			}
		}
	}
	return wrapped
}

// chatView — всё, что рисует экран чата.
type chatView struct {
	model   string
	session *chatSession
	input   line
	notice  string
	feed    *keyFeed
	// decisionShown — когда экран впервые показал карточку решения.
	decisionShown time.Time
}

// cardReadable — человек видел назначение целиком: оно помещается в окно
// карточкой или прочитано просмотром (v).
func (view chatView) cardReadable(decision *chatDecision) bool {
	height, width := terminalSize()
	return decision.viewed || cardComplete(decision.card) && cardFits(decision.card, width, height)
}

// decisionGuard — сколько после показа карточки клавиши не принимаются как
// решение: случайное нажатие в момент появления карточки ничего не решает.
var decisionGuard = 400 * time.Millisecond

// instructionsPager показывает поручение целиком, страницами. Дочитанное до
// конца поручение можно подтверждать.
func instructionsPager(decision *chatDecision, feed *keyFeed, console streams) error {
	top := 0
	for {
		height, width := terminalSize()
		rows := wrapText(fullCard(decision.card), max(width-2, 10))
		room := max(height-4, 3)
		if top+room >= len(rows) {
			decision.viewed = true
		}
		end := min(top+room, len(rows))
		lines := []string{truncate(colors.accent("Назначение "+text(decision.card, "task_id")+" целиком"), width), ""}
		for _, row := range rows[top:end] {
			lines = append(lines, truncate("  "+row, width))
		}
		footer := fmt.Sprintf("строки %d–%d из %d   ↓/пробел — дальше   ↑ — назад   Esc — к карточке", top+1, end, len(rows))
		lines = append(lines, "", truncate(colors.muted(footer), width))
		fmt.Fprint(console.output, clearFrame+strings.Join(lines, "\r\n"))
		pressed := feed.next()
		if pressed.err != nil {
			return pressed.err
		}
		switch {
		case cancelKey(decodeKey(pressed.data)) || string(pressed.data) == "q":
			return nil
		case decodeKey(pressed.data) == keyUp:
			top = max(top-room, 0)
		case decodeKey(pressed.data) == keyDown || string(pressed.data) == " ":
			if end < len(rows) {
				top = end
			}
		}
	}
}

// renderChatScreen рисует экран: история снизу вверх до высоты окна, строка
// статуса и строка ввода. Текст модели проходит через displayText.
func renderChatScreen(view chatView, width, height int) string {
	if width < 20 {
		width = 20
	}
	header := []string{
		truncate(colors.accent("atrice "+version+" — чат с моделью "+plainText(view.model)), width),
		truncate(colors.muted("Профиль оркестратора с хоста; история только в памяти."), width),
	}
	for _, row := range wrapText(displayText(view.session.tools.summary()), width) {
		header = append(header, truncate(colors.muted(row), width))
	}
	header = append(header, "")
	room := height - len(header) - 3
	if room < 1 {
		room = 1
	}
	// Рисуется только видимый хвост истории: длинный разговор не
	// переносится целиком на каждом кадре индикатора.
	var body []string
	entries := view.session.view()
	first := len(entries)
	for lines := 0; first > 0 && lines < room; first-- {
		lines += 2 + strings.Count(entries[first-1].text, "\n") + len([]rune(entries[first-1].text))/max(width/2, 1)
	}
	for _, entry := range entries[first:] {
		label, paint := "Вы:     ", colors.accent
		switch entry.role {
		case "assistant":
			label, paint = "Модель: ", func(text string) string { return text }
		case "atrice":
			label, paint = "        ", colors.good
			if entry.failed {
				paint = colors.bad
			}
		}
		rows := wrapText(displayText(entry.text), width-len([]rune(label)))
		switch {
		case entry.pending && entry.text == "" && entry.reasoning:
			// Текст рассуждения не показывается: только факт и время ожидания.
			rows = []string{colors.muted("Модель рассуждает · ждём ответ " + seconds(time.Since(entry.started)))}
		case entry.pending && entry.role == "atrice":
			rows[len(rows)-1] += colors.muted(" · " + seconds(time.Since(entry.started)))
		case entry.pending:
			rows[len(rows)-1] += "▍"
		}
		for index, row := range rows {
			prefix := strings.Repeat(" ", len([]rune(label)))
			if index == 0 {
				prefix = label
			}
			body = append(body, truncate(paint(prefix)+row, width))
		}
		if entry.note != "" {
			tone := colors.muted
			if entry.failed && entry.role != "atrice" {
				tone = colors.bad
			}
			for _, row := range wrapText(displayText(entry.note), width-8) {
				body = append(body, truncate("        "+tone(row), width))
			}
		}
		body = append(body, "")
	}
	keys := "Enter — отправить   Esc — отменить ответ или вернуться   Ctrl+L — очистить историю   /tasks /status /cancel"
	prompt := "> "
	decision, ask := view.session.mode()
	switch {
	case decision != nil && !view.cardReadable(decision):
		keys, prompt = "v и Enter — прочитать назначение целиком   n и Enter или Esc — отклонить", "решение (v/n): "
	case decision != nil:
		keys, prompt = "y и Enter — подтвердить и запустить   v — целиком   n и Enter или Esc — отклонить", "решение (y/n): "
	case ask != nil:
		keys, prompt = "Enter — разрешить проект   Esc — не разрешать", "каталог в ВМ: "
	}
	footer := []string{
		truncate(view.notice, width),
		truncate(colors.muted(keys), width),
		promptLine(line{runes: append([]rune(prompt), view.input.runes...), cursor: view.input.cursor + len([]rune(prompt))}, width),
	}
	if len(body) > room {
		body = body[len(body)-room:]
	}
	lines := append(append(header, body...), footer...)
	return strings.Join(lines, "\r\n")
}

// chatProfileProblem — почему чат не может начаться, словами для оператора.
func chatProfileProblem(profile orchestratorProfile, state keyState, loadErr error) string {
	switch {
	case loadErr != nil:
		return "Профиль оркестратора не прочитан (" + clean(loadErr.Error()) + "). Откройте /orchestrator и сохраните его заново."
	case profile.BaseURL == "" || profile.Model == "":
		return "Профиль оркестратора не настроен: откройте /orchestrator, заполните адрес LiteLLM и модель и нажмите «Сохранить»."
	case state == keyMissing:
		return "В профиле нет ключа: введите его в /orchestrator и нажмите «Сохранить»."
	case state == keyLoose:
		return "Файл ключа доступен не только владельцу: нажмите «Сохранить» в /orchestrator, права станут 0600."
	}
	return ""
}

// chatKeys — клавиши экрана чата. Пока идёт ответ, набранное откладывается
// в строку ввода, и отменять ответ должны только Esc, Ctrl+C и выход в меню:
// буква q и Ctrl+D здесь — обычный ввод, а не отмена (так их понимает
// общий индикатор действий).
func chatKeys(feed *keyFeed) *keyFeed {
	return newKeyFeed(func() menuKey {
		pressed := feed.next()
		if pressed.err == nil && (pressed.key == 'q' || pressed.key == keyEndOfStream) {
			pressed.key = keyOther
		}
		return pressed
	})
}

// chatScreen — экран чата по сохранённому профилю. Возвращается Esc без
// идущего ответа; Esc во время ответа его отменяет.
func chatScreen(root string, store orchestratorStore, feed *keyFeed, console streams) error {
	profile, state, loadErr := store.load()
	problem := chatProfileProblem(profile, state, loadErr)
	var connection modelConnection
	if problem == "" {
		key, err := store.readKey()
		if err == nil {
			connection, err = newModelConnection(profile, key)
		}
		if err != nil {
			problem = "Чат не запущен: " + clean(err.Error())
		}
	}
	if problem != "" {
		height, width := terminalSize()
		lines := []string{truncate(colors.accent("atrice "+version+" — чат с моделью"), width), ""}
		lines = append(lines, wrapped("", problem, width, colors.bad)...)
		lines = append(lines, "", truncate(colors.muted("Любая клавиша — назад"), width))
		if len(lines) > height && height > 0 {
			lines = lines[:height]
		}
		fmt.Fprint(console.output, clearFrame+strings.Join(lines, "\r\n"))
		pressed := feed.next()
		return pressed.err
	}
	feed = chatKeys(feed)
	view := chatView{model: profile.Model, session: newChatSession(connection), feed: feed}
	view.session.tools = openTaskTools(root)
	defer view.session.tools.close()
	// act — шаг хода под индикатором: Esc отменяет ответ модели или
	// ожидание итога задачи (сама задача при этом не отменяется).
	act := func(phrase string, work func(context.Context) error) {
		draw := func(status string) string {
			height, width := terminalSize()
			shown := view
			shown.notice = status
			return renderChatScreen(shown, width, height)
		}
		started := time.Now()
		var workErr error
		err := runActivity(feed, console.output, draw, true, []string{phrase + "; Esc — прервать"},
			func(ctx context.Context) error {
				workErr = work(ctx)
				return nil
			})
		if view.session.waiting() {
			// Набранное, пока шёл ход, не может стать решением: карточку
			// человек ещё не видел. Решение — только вводом после показа.
			feed.queue = nil
			view.input = view.input.reset()
			view.decisionShown = time.Time{}
		}
		switch {
		case errors.Is(workErr, errTurnWaits):
			// Ход дошёл до решения человека, даже если Esc нажат в тот же миг.
			view.notice = colors.accent("Ждёт вашего решения.")
		case err != nil && workErr == nil:
			view.notice = activity{}.finish("Готово за "+seconds(time.Since(started))+".", nil).line(time.Now())
		case err != nil:
			view.session.interrupt("ход прерван оператором")
			view.notice = colors.muted("Прервано.")
		case workErr != nil:
			view.notice = activity{}.finish("", errors.New("Ответ не получен.")).line(time.Now())
		default:
			view.notice = activity{}.finish("Готово за "+seconds(time.Since(started))+".", nil).line(time.Now())
		}
	}
	for {
		height, width := terminalSize()
		fmt.Fprint(console.output, clearFrame+renderChatScreen(view, width, height))
		if view.session.waiting() && view.decisionShown.IsZero() {
			view.decisionShown = time.Now()
		}
		pressed := feed.next()
		if pressed.err != nil {
			return pressed.err
		}
		decision, ask := view.session.mode()
		if (decision != nil || ask != nil) && time.Since(view.decisionShown) < decisionGuard {
			// Клавиша пришла раньше, чем человек мог прочесть карточку.
			continue
		}
		if decision != nil {
			// Решение — словом и Enter: одиночная клавиша в начале новой реплики
			// ничего не подтверждает.
			reject := cancelKey(decodeKey(pressed.data))
			answer := ""
			if !reject {
				updated, event := view.input.apply(pressed.data)
				view.input = updated
				if event != eventSubmit {
					continue
				}
				answer = strings.ToLower(strings.TrimSpace(view.input.text()))
				view.input = view.input.reset()
			}
			switch {
			case reject || answer == "n" || answer == "н" || answer == "нет" || answer == "no":
				act("Отказ записывается", func(ctx context.Context) error { return view.session.decide(ctx, false) })
			case answer == "v" || answer == "м":
				if err := instructionsPager(decision, feed, console); err != nil {
					return err
				}
			case (answer == "y" || answer == "д" || answer == "да" || answer == "yes") && !view.cardReadable(decision):
				view.notice = colors.bad("Назначение не видно целиком: сначала v и Enter — прочитать, затем y и Enter.")
			case answer == "y" || answer == "д" || answer == "да" || answer == "yes":
				act("Atrice доставляет поручение и ждёт итог", func(ctx context.Context) error {
					return view.session.decide(ctx, true)
				})
			default:
				view.notice = colors.bad("Ответ — y (подтвердить), n (отклонить) или v (прочитать целиком), затем Enter.")
			}
			continue
		}
		if ask != nil {
			if cancelKey(decodeKey(pressed.data)) {
				view.input = view.input.reset()
				act("Модель получает отказ", func(ctx context.Context) error { return view.session.answerGrant(ctx, "") })
				continue
			}
			updated, event := view.input.apply(pressed.data)
			view.input = updated
			if event == eventSubmit && strings.TrimSpace(view.input.text()) != "" {
				answer := strings.TrimSpace(view.input.text())
				view.input = view.input.reset()
				act("Atrice записывает разрешение", func(ctx context.Context) error {
					return view.session.answerGrant(ctx, answer)
				})
			}
			continue
		}
		switch decodeKey(pressed.data) {
		case keyEscape, keyInterrupt, keyDetach:
			return nil
		}
		if len(pressed.data) == 1 && pressed.data[0] == 12 {
			view.session.clear()
			view.notice = colors.muted("История очищена: следующая реплика уйдёт без прежнего контекста.")
			continue
		}
		updated, event := view.input.apply(pressed.data)
		view.input = updated
		if event != eventSubmit {
			continue
		}
		text := strings.TrimSpace(view.input.text())
		if text == "" {
			continue
		}
		view.input = view.input.reset()
		view.notice = ""
		if strings.HasPrefix(text, "/") {
			act("Atrice выполняет команду", func(ctx context.Context) error { return view.session.command(ctx, text) })
			continue
		}
		act("POST /v1/chat/completions, поток ответа", func(ctx context.Context) error {
			return view.session.send(ctx, text)
		})
	}
}
