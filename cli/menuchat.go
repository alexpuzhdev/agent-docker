package main

import (
	"context"
	"errors"
	"strings"
	"time"
)

// Ввод и отрисовка принадлежат циклу меню. Мост и запрос модели
// возвращают результат через каналы и не читают клавиши терминала.
type menuChat struct {
	root         string
	profile      orchestratorProfile
	problem      string
	focused      bool
	view         chatView
	opening      <-chan *chatTools
	submitOnOpen bool
	done         <-chan error
	cancel       context.CancelFunc
	canceled     bool
}

func (chat *menuChat) load(root string) {
	store := newOrchestratorStore(root)
	profile, state, err := store.load()
	problem := chatProfileProblem(profile, state, err)
	if problem == "" && chat.view.session != nil && profile == chat.profile {
		if key, err := store.keyFor(profile); err == nil && key == chat.view.session.connection.key {
			if tools := chat.view.session.tools; tools.available() {
				go func() {
					reply, err := tools.bridge.request(context.Background(), "grants", nil)
					if err == nil && reply["ok"] == true {
						tools.setGrants(decodeGrants(reply["grants"]))
					}
				}()
			}
			return
		}
	}
	chat.close()
	*chat = menuChat{root: root, profile: profile, problem: problem}
}

func (chat *menuChat) focus() {
	if chat.problem != "" {
		return
	}
	if chat.view.session == nil {
		key, err := newOrchestratorStore(chat.root).keyFor(chat.profile)
		if err != nil {
			chat.problem = "Не удалось прочитать ключ. Откройте /orchestrator."
			return
		}
		connection, err := newModelConnection(chat.profile, key)
		if err != nil {
			chat.problem = "Чат недоступен. " + clean(err.Error())
			return
		}
		chat.view = chatView{model: chat.profile.Model, session: newChatSession(connection), notice: "Подключается сервис задач"}
		ready := make(chan *chatTools, 1)
		chat.opening = ready
		root := chat.root
		open := openTaskTools
		go func() { ready <- open(root) }()
	}
	chat.focused = true
	chat.view.decisionShown = time.Time{}
}

func (chat *menuChat) close() {
	if chat.opening != nil {
		ready := chat.opening
		go func() { (<-ready).close() }()
		return
	}
	if chat.done != nil {
		chat.cancel()
		done, tools := chat.done, chat.view.session.tools
		go func() { <-done; tools.close() }()
		return
	}
	if chat.view.session != nil {
		chat.view.session.tools.close()
	}
}

func (chat *menuChat) start(phrase string, work func(context.Context) error) {
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	chat.done, chat.cancel = done, cancel
	chat.view.notice = phrase + " (Esc отменяет ожидание)"
	go func() { done <- work(ctx) }()
}

func (chat *menuChat) finish(err error) {
	view := &chat.view
	chatCanceled := chat.canceled
	chat.canceled = false
	chat.cancel()
	chat.done, chat.cancel = nil, nil
	switch {
	case errors.Is(err, errTurnWaits):
		view.scroll = 0
		view.input = view.input.reset()
		view.decisionShown = time.Time{}
		view.notice = colors.accent("Ждёт вашего решения.")
	case errors.Is(err, context.Canceled) || chatCanceled:
		view.session.interrupt("ход прерван оператором")
		view.notice = colors.muted("Прервано.")
	case err != nil:
		view.notice = colors.bad("Ответ не получен.")
	default:
		view.notice = colors.good("Ответ получен.")
	}
}

func (chat *menuChat) frame(vms []VM, cursor, width, height int, notice string, prompt commandPrompt) string {
	menu := func(rows int) string {
		return renderMenuWith(vms, cursor, width, rows, chat.root, notice, prompt, time.Now())
	}
	if prompt.open {
		return menu(height)
	}
	if !chat.focused {
		if chat.problem != "" {
			return menu(height-1) + "\r\n" + truncate(colors.muted(chat.problem), width)
		}
		title := "  Чат · " + plainText(chat.profile.Model)
		hint := "Вниз с последней ВМ: выбрать чат"
		if len(vms) == 0 {
			hint = "Вниз: выбрать чат"
		}
		preview := ""
		if draft := chat.view.input.text(); draft != "" {
			preview = "Черновик: " + plainText(draft)
		}
		switch {
		case chat.done != nil || chat.submitOnOpen:
			preview = "Выполняется запрос"
		case chat.view.session != nil && chat.view.session.waiting():
			preview = "Ждёт вашего решения."
		case chat.view.notice != "":
			entries := chat.view.session.view()
			if len(entries) > 0 && chat.view.input.text() == "" {
				last := entries[len(entries)-1]
				if last.role == "assistant" && last.text != "" {
					preview = "● " + plainText(last.text)
				} else {
					preview = chat.view.notice
				}
			}
		}
		if height < 10 {
			return menu(height-1) + "\r\n" + truncate(colors.muted("Чат · "+hint), width)
		}
		heading := truncate(colors.muted(title), width)
		if preview == "" {
			preview = "  " + hint
		} else {
			heading = truncate(colors.muted("  Вниз: выбрать чат · "+plainText(chat.profile.Model)), width)
		}
		return strings.Join([]string{menu(height - 3), "", heading, truncate(colors.muted(preview), width)}, "\r\n")
	}
	view := &chat.view
	if chat.done == nil && view.session.waiting() && view.decisionShown.IsZero() {
		view.decisionShown = time.Now()
	}
	return view.render(width, height)
}

func (chat *menuChat) handle(pressed menuKey, console streams) error {
	view := &chat.view
	if pressed.key == keyUp {
		chat.focused = false
		if view.session.waiting() {
			view.input = view.input.reset()
		}
		return nil
	}
	if !view.session.waiting() {
		switch string(pressed.data) {
		case "\x1b[5~":
			view.scroll += max(1, view.height-8)
			return nil
		case "\x1b[6~":
			view.scroll = max(0, view.scroll-max(1, view.height-8))
			return nil
		case "\t":
			view.details = !view.details
			return nil
		case "\x1b[F", "\x1b[4~":
			if view.scroll > 0 {
				view.scroll = 0
				return nil
			}
		}
		view.scroll = 0
		if !chat.submitOnOpen && len(pressed.data) > 1 && pressed.data[0] != 27 && strings.ContainsAny(string(pressed.data), "\r\n") {
			pasted := strings.ReplaceAll(string(pressed.data), "\r\n", "\n")
			pasted = strings.ReplaceAll(pasted, "\r", "\n")
			view.input = view.input.insert(strings.Join(displayText(pasted), "\n"))
			return nil
		}
		if string(pressed.data) == "\x1b\r" && !chat.submitOnOpen {
			view.input = view.input.insert("\n")
			return nil
		}
	}
	if chat.done != nil || chat.opening != nil {
		switch pressed.key {
		case keyEscape, keyInterrupt, keyDetach:
			if chat.done != nil {
				chat.canceled = true
				chat.cancel()
			} else {
				chat.focused = false
				chat.submitOnOpen = false
			}
		default:
			if !chat.submitOnOpen {
				updated, event := view.input.apply(pressed.data)
				view.input = updated
				chat.submitOnOpen = chat.opening != nil && event == eventSubmit && strings.TrimSpace(updated.text()) != ""
			}
		}
		return nil
	}
	session := view.session
	decision, ask := session.mode()
	if (decision != nil || ask != nil) && time.Since(view.decisionShown) < decisionGuard {
		// Клавиша пришла раньше, чем человек мог прочесть карточку.
		return nil
	}
	if decision != nil {
		// Одиночная клавиша без Enter ничего не подтверждает.
		reject := cancelKey(decodeKey(pressed.data))
		answer := ""
		if !reject {
			updated, event := view.input.apply(pressed.data)
			view.input = updated
			if event != eventSubmit {
				return nil
			}
			answer = strings.ToLower(strings.TrimSpace(view.input.text()))
			view.input = view.input.reset()
		}
		switch {
		case reject || answer == "n" || answer == "н" || answer == "нет" || answer == "no":
			chat.start("Отказ записывается", func(ctx context.Context) error { return session.decide(ctx, false) })
		case answer == "v" || answer == "м":
			if err := instructionsPager(decision, newKeyFeed(byteKeys), console); err != nil {
				return err
			}
		case (answer == "y" || answer == "д" || answer == "да" || answer == "yes") && !view.cardReadable(decision):
			view.notice = colors.bad("Назначение не видно целиком: сначала прочитайте его через v и Enter, затем нажмите y и Enter.")
		case answer == "y" || answer == "д" || answer == "да" || answer == "yes":
			chat.start("Atrice доставляет поручение и ждёт итог", func(ctx context.Context) error {
				return session.decide(ctx, true)
			})
		default:
			view.notice = colors.bad("Введите y (подтвердить), n (отклонить) или v (прочитать целиком), затем Enter.")
		}
		return nil
	}
	if ask != nil {
		if cancelKey(decodeKey(pressed.data)) {
			view.input = view.input.reset()
			chat.start("Модель получает отказ", func(ctx context.Context) error { return session.answerGrant(ctx, "") })
			return nil
		}
		updated, event := view.input.apply(pressed.data)
		view.input = updated
		if event == eventSubmit && strings.TrimSpace(view.input.text()) != "" {
			answer := strings.TrimSpace(view.input.text())
			view.input = view.input.reset()
			chat.start("Atrice записывает разрешение", func(ctx context.Context) error {
				return session.answerGrant(ctx, answer)
			})
		}
		return nil
	}
	switch decodeKey(pressed.data) {
	case keyEscape, keyInterrupt, keyDetach:
		chat.focused = false
		return nil
	}
	if len(pressed.data) == 1 && pressed.data[0] == 12 {
		session.clear()
		view.notice = colors.muted("История очищена: следующая реплика уйдёт без прежнего контекста.")
		return nil
	}
	updated, event := view.input.apply(pressed.data)
	view.input = updated
	if event != eventSubmit {
		return nil
	}
	chat.submit()
	return nil
}

func (chat *menuChat) submit() {
	view := &chat.view
	session := view.session
	text := strings.TrimSpace(view.input.text())
	if text == "" {
		return
	}
	view.input = view.input.reset()
	view.notice = ""
	if strings.HasPrefix(text, "/") {
		chat.start("Atrice выполняет команду", func(ctx context.Context) error { return session.command(ctx, text) })
		return
	}
	chat.start("Ожидаю ответ", func(ctx context.Context) error {
		return session.send(ctx, text)
	})
}
