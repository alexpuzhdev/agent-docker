package main

import (
	"context"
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
	role string // "user" | "assistant"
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
type chatSession struct {
	connection modelConnection
	context    []chatMessage
	mutex      sync.Mutex
	entries    []chatEntry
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
func (session *chatSession) request(text string) []chatMessage {
	messages := append([]chatMessage{}, session.context...)
	if len(messages) > chatHistoryLimit {
		messages = messages[len(messages)-chatHistoryLimit:]
	}
	return append(messages, chatMessage{Role: "user", Content: text})
}

// send отправляет реплику и дописывает ответ по мере поступления. Возвращает
// итог хода; контекст пополняется только при успехе.
func (session *chatSession) send(ctx context.Context, text string) error {
	messages := session.request(text)
	session.mutex.Lock()
	session.entries = append(session.entries, chatEntry{role: "user", text: text},
		chatEntry{role: "assistant", pending: true, started: time.Now()})
	answer := len(session.entries) - 1
	session.mutex.Unlock()
	result, err := session.connection.completeWith(ctx, generationRequest{messages: messages,
		tokens: chatOutputTokens, stream: true, usage: true, observer: streamObserver{
			content: func(delta string) {
				session.mutex.Lock()
				session.entries[answer].text += delta
				session.mutex.Unlock()
			},
			reasoning: func() {
				session.mutex.Lock()
				session.entries[answer].reasoning = true
				session.mutex.Unlock()
			},
		}})
	session.mutex.Lock()
	defer session.mutex.Unlock()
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
	session.context = append(messages, chatMessage{Role: "assistant", Content: result.text})
	return nil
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
}

// renderChatScreen рисует экран: история снизу вверх до высоты окна, строка
// статуса и строка ввода. Текст модели проходит через displayText.
func renderChatScreen(view chatView, width, height int) string {
	if width < 20 {
		width = 20
	}
	header := []string{
		truncate(colors.accent("atrice "+version+" — чат с моделью "+plainText(view.model)), width),
		truncate(colors.muted("Профиль оркестратора с хоста; без инструментов и доступа к ВМ; история только в памяти."), width),
		"",
	}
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
		if entry.role == "assistant" {
			label, paint = "Модель: ", func(text string) string { return text }
		}
		rows := wrapText(displayText(entry.text), width-len([]rune(label)))
		switch {
		case entry.pending && entry.text == "" && entry.reasoning:
			// Текст рассуждения не показывается: только факт и время ожидания.
			rows = []string{colors.muted("Модель рассуждает · ждём ответ " + seconds(time.Since(entry.started)))}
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
			if entry.failed {
				tone = colors.bad
			}
			for _, row := range wrapText(displayText(entry.note), width-8) {
				body = append(body, truncate("        "+tone(row), width))
			}
		}
		body = append(body, "")
	}
	footer := []string{
		truncate(view.notice, width),
		truncate(colors.muted("Enter — отправить   Esc — отменить ответ или вернуться   Ctrl+L — очистить историю"), width),
		promptLine(line{runes: append([]rune("> "), view.input.runes...), cursor: view.input.cursor + 2}, width),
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
func chatScreen(store orchestratorStore, feed *keyFeed, console streams) error {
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
	for {
		height, width := terminalSize()
		fmt.Fprint(console.output, clearFrame+renderChatScreen(view, width, height))
		pressed := feed.next()
		if pressed.err != nil {
			return pressed.err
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
		draw := func(status string) string {
			height, width := terminalSize()
			shown := view
			shown.notice = status
			return renderChatScreen(shown, width, height)
		}
		started := time.Now()
		var sendErr error
		err := runActivity(feed, console.output, draw, true,
			[]string{"POST /v1/chat/completions, поток ответа; Esc — отменить"},
			func(ctx context.Context) error {
				sendErr = view.session.send(ctx, text)
				return nil
			})
		switch {
		case err != nil && sendErr == nil:
			// Esc пришёл одновременно с концом ответа: ответ получен целиком.
			view.notice = activity{}.finish("Ответ за "+seconds(time.Since(started))+".", nil).line(time.Now())
		case err != nil:
			view.notice = colors.muted("Ответ отменён.")
		case sendErr != nil:
			view.notice = activity{}.finish("", errors.New("Ответ не получен.")).line(time.Now())
		default:
			view.notice = activity{}.finish("Ответ за "+seconds(time.Since(started))+".", nil).line(time.Now())
		}
	}
}
