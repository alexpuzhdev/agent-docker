package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"
)

// Управление сессиями Claude из чата /orchestrator. Модель видит три
// инструмента сервиса задач (list_sessions, start_task, get_task) и их
// результаты; исполняет их хост. Решения принимает человек в этом же чате:
// каждое назначение показывается карточкой (ВМ, проект и каталог, сессия,
// поручение) и уходит в ВМ только после «y». Сервис задач — taskd на Python
// (права, лимиты, ключи повтора, аудит, доставка); TUI запускает его мост
// (taskd.chat_bridge) дочерним процессом. Ключ LiteLLM мосту не нужен и в
// его окружение, аргументы и запросы не попадает.

// taskBridgeCommand — команда моста, запускается из каталога v2.
var taskBridgeCommand = []string{"python3", "-E", "-s", "-m", "taskd.chat_bridge"}

// Сроки ответа моста: get_task сам ждёт до 30 с.
var (
	taskBridgeStart   = 20 * time.Second
	taskBridgeReply   = 20 * time.Second
	taskBridgeCall    = 50 * time.Second
	taskWatchInterval = 700 * time.Millisecond
)

// taskTools — сервис задач для чата: запрос к мосту и закрытие.
type taskTools interface {
	request(ctx context.Context, op string, fields map[string]any) (map[string]any, error)
	close()
}

// taskBridge — процесс taskd.chat_bridge: строки JSON на stdin/stdout.
type taskBridge struct {
	command *exec.Cmd
	input   io.WriteCloser
	write   sync.Mutex
	pending sync.Mutex
	waiting map[int]chan map[string]any
	next    int
	done    chan struct{}
	stderr  *tailBuffer
}

// tailBuffer — последние строки stderr моста для диагностики.
type tailBuffer struct {
	mutex sync.Mutex
	data  []byte
}

func (buffer *tailBuffer) Write(data []byte) (int, error) {
	buffer.mutex.Lock()
	defer buffer.mutex.Unlock()
	buffer.data = append(buffer.data, data...)
	if len(buffer.data) > 4096 {
		buffer.data = buffer.data[len(buffer.data)-4096:]
	}
	return len(data), nil
}

func (buffer *tailBuffer) last() string {
	buffer.mutex.Lock()
	defer buffer.mutex.Unlock()
	lines := strings.Split(strings.TrimSpace(string(buffer.data)), "\n")
	return plainText(lines[len(lines)-1])
}

// taskBridgeEnvironment — окружение моста: только то, что ему нужно. Ключа
// модели в окружении TUI нет, а если бы был — сюда бы не попал.
func taskBridgeEnvironment(root string) []string {
	environment := []string{"V2_STATE_DIR=" + stateRoot(root), "LANG=C.UTF-8", "PYTHONUNBUFFERED=1"}
	for _, name := range []string{"PATH", "HOME", "ATRICE_TASKD_STAND_ROOT"} {
		if value, ok := os.LookupEnv(name); ok {
			environment = append(environment, name+"="+value)
		}
	}
	return environment
}

// startTaskBridge запускает мост из v2 репозитория root.
func startTaskBridge(root string) (*taskBridge, error) {
	directory := filepath.Join(root, "v2")
	if _, err := os.Stat(filepath.Join(directory, "taskd", "chat_bridge.py")); err != nil {
		return nil, errors.New("в репозитории нет v2/taskd: сервис задач не установлен")
	}
	command := exec.Command(taskBridgeCommand[0], taskBridgeCommand[1:]...)
	command.Dir = directory
	command.Env = taskBridgeEnvironment(root)
	command.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	bridge := &taskBridge{command: command, waiting: map[int]chan map[string]any{}, done: make(chan struct{}),
		stderr: &tailBuffer{}}
	command.Stderr = bridge.stderr
	input, err := command.StdinPipe()
	if err != nil {
		return nil, err
	}
	output, err := command.StdoutPipe()
	if err != nil {
		return nil, err
	}
	if err := command.Start(); err != nil {
		return nil, fmt.Errorf("сервис задач не запустился (%s): %w", taskBridgeCommand[0], err)
	}
	bridge.input = input
	go bridge.read(output)
	return bridge, nil
}

// read раздаёт ответы по id; ответ на брошенный запрос отбрасывается.
func (bridge *taskBridge) read(output io.Reader) {
	defer close(bridge.done)
	scanner := bufio.NewScanner(output)
	scanner.Buffer(make([]byte, 64*1024), 4<<20)
	for scanner.Scan() {
		var reply map[string]any
		if json.Unmarshal(scanner.Bytes(), &reply) != nil {
			continue
		}
		identifier, _ := reply["id"].(float64)
		bridge.pending.Lock()
		channel := bridge.waiting[int(identifier)]
		delete(bridge.waiting, int(identifier))
		bridge.pending.Unlock()
		if channel != nil {
			channel <- reply
		}
	}
}

func (bridge *taskBridge) request(ctx context.Context, op string, fields map[string]any) (map[string]any, error) {
	limit := taskBridgeReply
	if op == "call" {
		limit = taskBridgeCall
	}
	message := map[string]any{"op": op}
	for key, value := range fields {
		message[key] = value
	}
	channel := make(chan map[string]any, 1)
	bridge.pending.Lock()
	bridge.next++
	identifier := bridge.next
	bridge.waiting[identifier] = channel
	bridge.pending.Unlock()
	forget := func() {
		bridge.pending.Lock()
		delete(bridge.waiting, identifier)
		bridge.pending.Unlock()
	}
	message["id"] = identifier
	encoded, err := json.Marshal(message)
	if err != nil {
		forget()
		return nil, err
	}
	bridge.write.Lock()
	_, err = bridge.input.Write(append(encoded, '\n'))
	bridge.write.Unlock()
	if err != nil {
		forget()
		return nil, errors.New("сервис задач не принимает запросы: " + bridge.stderr.last())
	}
	timer := time.NewTimer(limit)
	defer timer.Stop()
	select {
	case reply := <-channel:
		return reply, nil
	case <-ctx.Done():
		forget()
		return nil, ctx.Err()
	case <-timer.C:
		forget()
		return nil, fmt.Errorf("сервис задач не ответил за %s", spoken(limit))
	case <-bridge.done:
		forget()
		problem := bridge.stderr.last()
		if problem == "" {
			problem = "процесс завершился"
		}
		return nil, errors.New("сервис задач остановился: " + problem)
	}
}

func (bridge *taskBridge) close() {
	bridge.input.Close()
	select {
	case <-bridge.done:
	case <-time.After(5 * time.Second):
		syscall.Kill(-bridge.command.Process.Pid, syscall.SIGTERM)
	}
	bridge.command.Wait()
}

// chatTools — инструменты чата: мост, схемы для модели и разрешённые проекты.
// problem — почему управления сессиями нет (тогда чат отвечает текстом).
type chatTools struct {
	bridge  taskTools
	specs   []any
	mutex   sync.Mutex
	grants  []taskGrant
	problem string
}

// setGrants — новый список разрешений (экран читает его из другой горутины).
func (tools *chatTools) setGrants(grants []taskGrant) {
	tools.mutex.Lock()
	defer tools.mutex.Unlock()
	tools.grants = grants
}

// taskGrant — разрешённый чату проект в ВМ.
type taskGrant struct {
	VM          string `json:"vm"`
	Project     string `json:"project"`
	Folder      string `json:"folder"`
	MaxSessions int    `json:"max_sessions"`
}

// openChatTools запускает мост и получает схемы инструментов. Ошибка — не
// повод закрывать чат: он работает текстом, а причина видна в шапке.
func openChatTools(root string) *chatTools {
	bridge, err := startTaskBridge(root)
	if err != nil {
		return &chatTools{problem: err.Error()}
	}
	tools := &chatTools{bridge: bridge}
	ctx, cancel := context.WithTimeout(context.Background(), taskBridgeStart)
	defer cancel()
	if !tools.hello(ctx) {
		bridge.close()
		tools.bridge = nil
	}
	return tools
}

// hello — схемы инструментов и разрешённые проекты.
func (tools *chatTools) hello(ctx context.Context) bool {
	reply, err := tools.bridge.request(ctx, "hello", nil)
	if err != nil {
		tools.problem = err.Error()
		return false
	}
	if ok, _ := reply["ok"].(bool); !ok {
		tools.problem = "сервис задач отказал: " + plainText(fmt.Sprint(reply["message"]))
		return false
	}
	specs, _ := reply["tools"].([]any)
	tools.specs = specs
	tools.setGrants(decodeGrants(reply["grants"]))
	if problem, _ := reply["config_problem"].(string); problem != "" {
		tools.problem = plainText(problem)
	}
	return true
}

func decodeGrants(raw any) []taskGrant {
	encoded, _ := json.Marshal(raw)
	var grants []taskGrant
	json.Unmarshal(encoded, &grants)
	return grants
}

func (tools *chatTools) available() bool {
	return tools != nil && tools.bridge != nil && len(tools.specs) > 0
}

func (tools *chatTools) close() {
	if tools != nil && tools.bridge != nil {
		tools.bridge.close()
	}
}

// summary — строка шапки: что можно делать с сессиями.
func (tools *chatTools) summary() string {
	switch {
	case tools == nil:
		return "Управление сессиями выключено."
	case !tools.available():
		return "Управление сессиями недоступно: " + tools.problem + ". Чат отвечает только текстом."
	case tools.problem != "":
		return "Управление сессиями: " + tools.problem
	}
	tools.mutex.Lock()
	defer tools.mutex.Unlock()
	switch {
	case len(tools.grants) == 0:
		return "Управление сессиями: разрешённых проектов нет — добавьте в /orchestrator → «Проекты в ВМ» или ответьте на вопрос Atrice."
	}
	var places []string
	for _, grant := range tools.grants {
		places = append(places, grant.VM+"/"+grant.Project)
	}
	return "Управление сессиями: " + strings.Join(places, ", ") + "; каждое назначение подтверждаете вы."
}

// Карточки и состояния ----------------------------------------------------------

var taskStateWords = map[string]string{
	"awaiting_approval": "ждёт подтверждения", "approved": "подтверждена, ждёт доставки",
	"dispatching": "доставляется в ВМ", "running": "выполняется", "completed": "выполнена",
	"failed": "не выполнена", "rejected": "отклонена", "cancelled": "отменена", "cancelling": "отменяется",
	"timed_out": "срок истёк", "needs_attention": "нужно решение оператора",
}

func taskStateWord(state string) string {
	if word, ok := taskStateWords[state]; ok {
		return word + " (" + state + ")"
	}
	return plainText(state)
}

// text — строка поля ответа моста, безопасная для экрана.
func text(fields map[string]any, key string) string {
	value, _ := fields[key].(string)
	return plainText(value)
}

// Предел поручения в карточке: длиннее — показывается начало, а «y»
// принимается только после просмотра целиком (клавиша v).
const (
	cardInstructionLines = 12
	cardInstructionRunes = 900
)

// instructionLines — поручение строками для экрана: управляющие символы
// убраны, переводы строк сохранены.
func instructionLines(card map[string]any) []string {
	raw, _ := card["instructions"].(string)
	return displayText(strings.TrimSpace(raw))
}

// cardComplete — поручение помещается в карточку целиком.
func cardComplete(card map[string]any) bool {
	lines := instructionLines(card)
	return len(lines) <= cardInstructionLines && len([]rune(strings.Join(lines, "\n"))) <= cardInstructionRunes
}

// fullCard — карточка с поручением целиком: её показывает просмотр (v).
func fullCard(card map[string]any) []string {
	head := strings.Split(decisionCard(card), "\n")
	var lines []string
	for _, row := range head {
		if strings.HasPrefix(row, "  Поручение:") {
			break
		}
		lines = append(lines, row)
	}
	lines = append(lines, "  Поручение:")
	for _, row := range instructionLines(card) {
		lines = append(lines, "    "+row)
	}
	return lines
}

// cardFits — карточка целиком помещается в область истории окна чата.
func cardFits(card map[string]any, width, height int) bool {
	rows := wrapText(displayText(decisionCard(card)), max(width-8, 10))
	// шапка (до 5 строк) и подвал (3 строки) занимают своё место.
	return len(rows) <= height-8
}

// decisionCard — что человек видит перед подтверждением.
func decisionCard(card map[string]any) string {
	session := "существующая «" + text(card, "label") + "»"
	if created, _ := card["creates_session"].(bool); created {
		session = "новая «" + text(card, "label") + "»"
	}
	if revision := text(card, "revision_of"); revision != "" {
		session += ", доработка задачи " + revision
	}
	folder := text(card, "folder")
	if folder == "" {
		folder = "каталог не задан"
	}
	shown := instructionLines(card)
	complete := cardComplete(card)
	if !complete {
		shown = shown[:min(len(shown), cardInstructionLines)]
		preview := []rune(strings.Join(shown, "\n"))
		if len(preview) > cardInstructionRunes {
			preview = preview[:cardInstructionRunes]
		}
		shown = strings.Split(string(preview), "\n")
	}
	lines := []string{
		"Назначение ждёт вашего решения (задача " + text(card, "task_id") + "):",
		"  ВМ:        " + text(card, "vm"),
		"  Проект:    " + text(card, "project") + " — каталог в ВМ " + folder,
		"  Сессия:    " + session + ", tmux " + text(card, "session_name") + " (" + text(card, "session_id") + ")",
		"  Поручение: " + strings.Join(shown, "\n             "),
	}
	if complete {
		lines = append(lines, "y и Enter — подтвердить и запустить   n и Enter (или Esc) — отклонить")
	} else {
		lines = append(lines, fmt.Sprintf("  … показано начало: в поручении %d строк, %d символов.",
			len(instructionLines(card)), len([]rune(strings.Join(instructionLines(card), "\n")))),
			"v и Enter — прочитать целиком (до этого «y» не принимается)   n и Enter — отклонить")
	}
	return strings.Join(lines, "\n")
}

// statusCard — фактическое состояние задачи по сервису, не по словам модели.
func statusCard(status map[string]any, final bool) string {
	session, _ := status["session"].(map[string]any)
	head := "Задача " + text(status, "task_id") + ": " + taskStateWord(text(status, "state"))
	if !final {
		head = "Atrice исполняет. " + head
	}
	lines := []string{head}
	if session != nil {
		lines = append(lines, "  Сессия: «"+text(session, "label")+"», "+text(session, "session_id")+
			" (tmux "+text(session, "name")+"), состояние сессии "+text(session, "status"))
	}
	if attention := text(status, "attention"); attention != "" {
		lines = append(lines, "  Внимание: "+attention)
	}
	if reason := text(status, "reason"); reason != "" && final {
		lines = append(lines, "  Причина: "+reason)
	}
	if report, ok := status["report"].(map[string]any); ok {
		findings, _ := report["findings"].(float64)
		lines = append(lines, fmt.Sprintf("  Отчёт рабочего (данные рабочего, Atrice их не проверяет): outcome %s, находок %d",
			text(report, "outcome"), int(findings)))
		summary := []rune(text(report, "summary"))
		if len(summary) > 1200 {
			summary = append(summary[:1200], '…')
		}
		lines = append(lines, "  "+strings.ReplaceAll(string(summary), "\n", "\n  "))
	}
	if dispatcher := text(status, "dispatcher"); dispatcher == "external" && !final {
		lines = append(lines, "  Доставку ведёт отдельно запущенный исполнитель taskd.")
	}
	return strings.Join(lines, "\n")
}

// toolSummary — короткая строка Atrice о вызове, который не требует решения.
func toolSummary(name string, result map[string]any) string {
	if ok, _ := result["ok"].(bool); !ok {
		return "Atrice: " + name + " — отказ сервиса: " + text(result, "error") + " (" + text(result, "message") + ")"
	}
	switch name {
	case "list_sessions":
		sessions, _ := result["sessions"].([]any)
		places, _ := result["vms"].([]any)
		var names []string
		for _, place := range places {
			if entry, ok := place.(map[string]any); ok {
				projects, _ := entry["projects"].([]any)
				var list []string
				for _, project := range projects {
					list = append(list, plainText(fmt.Sprint(project)))
				}
				names = append(names, text(entry, "vm")+" ("+strings.Join(list, ", ")+")")
			}
		}
		where := "разрешённых ВМ нет"
		if len(names) > 0 {
			where = "разрешено: " + strings.Join(names, "; ")
		}
		return fmt.Sprintf("Atrice: list_sessions — управляемых сессий %d, %s", len(sessions), where)
	case "get_task":
		return "Atrice: get_task " + text(result, "task_id") + " — " + taskStateWord(text(result, "state"))
	}
	return "Atrice: " + name + " — выполнено"
}

// errTurnWaits — ход остановлен на решении человека; это не ошибка.
var errTurnWaits = errors.New("ход ждёт решения")

// errWatchFailed — состояние задачи не получить: мост молчит или отказывает.
var errWatchFailed = errors.New("состояние задачи не получено")

// taskWatchFailures — сколько неудачных опросов подряд терпит ожидание итога.
var taskWatchFailures = 5

// chatDecision — назначение, ждущее «y» или «n».
type chatDecision struct {
	call   toolCall
	result map[string]any
	card   map[string]any
	// viewed — поручение прочитано целиком (сразу true, если оно в карточке целиком).
	viewed bool
}

// chatGrantAsk — ВМ без разрешённого проекта: Atrice спрашивает каталог.
type chatGrantAsk struct {
	call    toolCall
	result  map[string]any
	vm      string
	project string
}

// chatTurn — ход с инструментами: реплики этого хода и вызовы, которые ещё
// не исполнены. В контекст разговора ход попадает только целиком.
type chatTurn struct {
	messages []any
	calls    []toolCall
	next     int
	rounds   int
}

// chatToolRounds — сколько раз за ход модель может вызывать инструменты.
var chatToolRounds = 8

// openTaskTools — как чат получает сервис задач (тесты подменяют).
var openTaskTools = openChatTools

// toolResult — результат вызова для модели: JSON без путей хоста и ключей.
func toolResult(call toolCall, content any) toolResultMessage {
	encoded, _ := json.Marshal(content)
	if len(encoded) > 16*1024 {
		encoded = append(encoded[:16*1024], []byte("…")...)
	}
	return toolResultMessage{Role: "tool", ToolCallID: call.ID, Content: string(encoded)}
}

// isTask — значение похоже на task_id (для команд чата).
func isTask(value string) bool {
	return strings.HasPrefix(value, "tsk_") && len(value) == 30
}
