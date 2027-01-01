package main

import "strings"

type consoleCommand struct{ name, hint string }

var consoleCommands = []consoleCommand{
	{"/team", "Создать или выбрать задачу"}, {"/git", "Репозитории и ветки"}, {"/review", "Замечания и CI"}, {"/kaiten", "Привязать карточку"},
	{"/chats", "Выбрать диалог"}, {"/new", "Новый чат"}, {"/vm", "Выбрать ВМ"}, {"/to", "Кому отправить"}, {"/add", "Новый участник"},
	{"/bot", "Личные диалоги AtriceBot на хосте"},
	{"/mode", "Разделение, сравнение или ревью"}, {"/actions", "Действия задачи и передача коммитов"}, {"/private", "Личный чат"},
	{"/settings", "Настройки ВМ"}, {"/help", "Справка"}, {"/details", "Сведения о диалоге"}, {"/search", "Поиск по сообщениям"},
	{"/stop", "Прервать ход"}, {"/retry", "Проверить состояние"}, {"/quit", "Выйти из Atrice"},
}

func consoleSuggestions(prefix string) []consoleCommand {
	if !strings.HasPrefix(prefix, "/") {
		return nil
	}
	var options []consoleCommand
	for _, cmd := range consoleCommands {
		if strings.HasPrefix(cmd.name, prefix) {
			options = append(options, cmd)
		}
	}
	return options
}

func (d *consoleDesk) frame(w, h int) string {
	c := d.chat
	w, h = max(w, 20), max(h, 5)
	state := "статус неизвестен"
	if d.vm.StatusKnown {
		state = "выключена"
		if d.vm.Running() {
			state = "запущена"
		}
	}
	name := plainText(d.title)
	if !c.fresh && name == "Новый чат" {
		name = "Диалог"
	}
	title := "Чаты · " + c.guest
	if w >= 55 {
		title = "✳ atrice " + version + "   " + title + " · " + state
	}
	recipient := "Claude · " + c.guest
	mode := "Один агент"
	pending := ""
	if d.team != nil {
		name, mode, pending, recipient = d.team.labels()
	}
	if d.team == nil && c.record.Card.ID != "" {
		name += " · " + c.record.Card.ID
	}
	header := []string{colors.accent(truncate(title, w))}
	if h >= 9 {
		header = append(header, truncate("Задача   "+name+"   ·   "+mode, w))
	}
	if h >= 12 {
		tools := "/team  /git  /review  /kaiten  /chats  /bot"
		if w >= 75 {
			tools = "/team команда   /git ветки   /review ревью   /kaiten карточка   /bot"
		}
		if d.team != nil {
			tools = "/add  /mode  /actions  /git  /kaiten"
			if w >= 75 {
				tools = "/add участник   /mode режим   /actions действия   /git ветки   /kaiten карта"
			}
		}
		header = append(header, colors.muted(truncate(tools, w)))
		if h >= 15 {
			header = append(header, chatRule(w, ""))
		}
	}
	edit := d.editor()
	box := edit.view.editor("› ", w, h)
	note := c.notice
	if note == "" {
		note = pending
	}
	if d.team == nil {
		switch c.reply.State {
		case "running":
			note = "Claude отвечает · Ctrl+C прервать"
			if d.exchange.action == "cancel" || d.exchange.cancelPending {
				note = "Прерываю ход"
			}
		case "permission":
			note = "Claude ждёт решения · Ctrl+P разрешения"
		case "missing":
			note = "Ход не найден · Ctrl+S повторить"
		}
	}
	if c.searching {
		note = "Поиск · " + c.query
	}
	options := consoleSuggestions(edit.view.input.text())
	if len(options) > 0 {
		note = "Вверх и вниз выбрать   Tab дополнить   Enter открыть   Esc отменить"
	} else if strings.HasPrefix(edit.view.input.text(), "/") && !strings.HasPrefix(edit.view.input.text(), "/search ") {
		note = "Нет такой команды · /help"
	}
	footer := []string{}
	if note != "" && h >= 9 {
		footer = append(footer, truncate(note, w))
	}
	footer = append(footer, colors.accent(truncate("Кому   "+recipient, w)))
	if h >= 10 {
		footer = append(footer, chatRule(w, ""))
	}
	footer = append(footer, box...)
	keys := "/ команды   Ctrl+N новый   Ctrl+L чаты   Tab кому   Esc назад   Ctrl+D выход"

	if w < 78 {
		keys = "/ команды   Ctrl+N чат   Ctrl+L список   Esc назад"
	}
	if w < 50 {
		keys = "/ команды   Ctrl+N чат   Esc"
	}
	footer = append(footer, chatRule(w, ""), colors.muted(truncate(keys, w)))
	room := max(0, h-len(header)-len(footer))
	var body []string
	switch {
	case len(options) > 0:
		cursor := min(d.suggestion, len(options)-1)
		size := min(room, 6)
		start := max(0, cursor-size+1)
		for i := start; i < min(start+size, len(options)); i++ {
			opt := options[i]
			label := truncate(opt.name+"   "+opt.hint, w-2)
			if i == cursor {
				body = append(body, colors.accent("> "+label))
			} else {
				body = append(body, "  "+label)
			}
		}
	case c.help:
		body = wrapText([]string{"/chats выбор диалога · /new новый чат · /vm смена ВМ · /settings управление ВМ",
			"/bot личные диалоги AtriceBot на хосте, без передачи контекста",
			"/team задача · /add участник · /to адресат · /mode план · /actions действия · /private личный чат",
			"/git ветки · /kaiten карточка · /review PR и CI · /details сведения · /search поиск",
			"Enter отправить · Alt+Enter строка · Ctrl+T инструменты · Ctrl+R обновить · Ctrl+P разрешения · Esc назад"}, w)
	case d.team != nil:
		body = d.team.rows(w, room+c.scroll)
	default:
		body = c.body(w)
		if c.record.Outbox != "" {
			body = append(body, chatRows(chatEntry{role: "user", text: c.record.Outbox}, w, false)...)
		}
	}
	if len(body) == 0 && room > 0 {
		tip := "Напишите сообщение и нажмите Enter. Для выбора команды введите /."
		if d.team != nil {
			tip = "Общая лента · /add добавить участника · /to выбрать получателя"
		}
		if c.blocked != "" {
			tip = c.blocked
		}
		body = wrapText([]string{tip}, w)
	}
	c.scroll = min(c.scroll, max(0, len(body)-room))
	end := len(body) - c.scroll
	rows := header
	if len(options) > 0 {
		for len(rows) < h-len(footer)-len(body) {
			rows = append(rows, "")
		}
	}
	rows = append(rows, body[max(0, end-room):end]...)
	for len(rows) < h-len(footer) {
		rows = append(rows, "")
	}
	rows = append(rows, footer...)
	return clearFrame + strings.Join(rows[len(rows)-h:], "\r\n") + edit.view.cursorPosition()
}
