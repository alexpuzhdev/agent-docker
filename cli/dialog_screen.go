package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strings"
	"time"
)

func (chat *inlineDialog) frame(width, height int) string {
	width, height = max(20, width), max(1, height)
	title := "Claude · " + chat.guest + " · " + shortID(chat.id)
	if chat.record.Card.ID != "" {
		title += " · " + chat.record.Card.ID
		if chat.cardUnavailable {
			title += " (недоступна)"
		}
	}
	box := chat.view.editor("› ", width, height)
	help := "Enter отправить   Alt+Enter строка   /help   Ctrl+K карточка   Esc назад"
	notice := chat.notice
	if chat.record.Turn != "" {
		help = "Ctrl+R проверить   Ctrl+C прервать   Esc назад"
		switch chat.reply.State {
		case "permission":
			help = "Ctrl+P разрешение   Ctrl+C прервать   Esc назад"
			notice = "Claude ждёт решения по инструменту"
		case "running":
			notice = "Claude отвечает"
		case "missing":
			help = "Ctrl+S повторить   Ctrl+R проверить   Esc назад"
		}
	}
	if chat.query != "" || chat.searching {
		notice = "Поиск · " + chat.query
		help = "Esc сбросить поиск   Enter оставить фильтр"
	}
	footer := []string{truncate(notice, width), chatRule(width, "Черновик")}
	footer = append(footer, box...)
	footer = append(footer, chatRule(width, ""), truncate(help, width))
	rows := []string{colors.accent(truncate(title, width))}
	if height >= 12 && width >= 32 {
		rows = append(rows, colors.muted(truncate("Ctrl+T /team /git /review /kaiten", width)))
	}
	room := max(0, height-len(rows)-len(footer))
	body := chat.body(width)
	chat.scroll = min(chat.scroll, max(0, len(body)-room))
	end := len(body) - chat.scroll
	rows = append(rows, body[max(0, end-room):end]...)
	for len(rows) < height-len(footer) {
		rows = append(rows, "")
	}
	rows = append(rows, footer...)
	return clearFrame + strings.Join(rows[len(rows)-height:], "\r\n") + chat.view.cursorPosition()
}

func (chat *inlineDialog) permission(feed *keyFeed, console streams) error {
	ticket := chat.reply.Ticket
	if !turnPattern.MatchString(ticket) || chat.reply.Text == "" {
		return errors.New("нет действующего запроса")
	}
	top := 0
	for {
		height, width := terminalSize()
		lines := wrapText(displayText(chat.reply.Text), max(12, width-2))
		room := max(1, height-4)
		top = min(top, max(0, len(lines)-room))
		end := min(len(lines), top+room)
		footer := "Вниз читать   n отказать   Esc назад"
		if end == len(lines) {
			footer = "y разрешить один раз   n отказать   Esc назад"
		}
		fmt.Fprint(console.output, clearFrame, truncate("Разрешение · "+chat.guest+" · "+shortID(chat.id), width), "\r\n\r\n", strings.Join(lines[top:end], "\r\n"), "\r\n\r\n", truncate(footer, width))
		event := feed.next()
		if event.err != nil || cancelKey(event.key) {
			return event.err
		}
		switch event.key {
		case keyUp:
			top = max(0, top-1)
		case keyDown:
			top++
		case 'n':
			return chat.accept(chat.request("deny", ""))
		case 'y':
			if end == len(lines) {
				index, err := choiceScreen{title: "Разрешить это действие один раз?", items: []choiceItem{
					{"Отмена", "вернуться к запросу", "cancel"}, {"Разрешить", chat.guest + " · " + shortID(chat.id), "allow"},
				}}.choose(feed, console)
				if err != nil || index != 1 {
					return err
				}
				return chat.accept(chat.request("allow", ""))
			}
		}
	}
}

func (chat *inlineDialog) link(feed *keyFeed, console streams) error {
	items := []choiceItem{{"Выбрать карточку", "из разрешённого списка", "choose"}}
	if chat.record.Card.ID != "" {
		items = append(items, choiceItem{"Открепить", chat.record.Card.ID, "detach"}, choiceItem{"Сводка в Kaiten", "Черновик и подтверждение комментария", "summary"})
	}
	index, err := choiceScreen{title: "Kaiten · " + chat.guest + " · " + shortID(chat.id), header: []string{"Только на хосте. Агент не получит карточку."}, items: items}.choose(feed, console)
	if err != nil || index < 0 {
		return err
	}
	if index == 2 {
		return chat.summary(feed, console)
	}
	record := chat.record
	if index == 1 {
		record.Card = cardLink{}
		if err = chat.store(record); err == nil {
			chat.notice = "Карточка откреплена"
		}
		return err
	}
	data, err := runTracker(chat.root, console, feed, "catalog", "", "")
	if err != nil {
		return err
	}
	var aliases []string
	if json.Unmarshal(data, &aliases) != nil || len(aliases) == 0 {
		return errors.New("нет доступных карточек")
	}
	cursor := 0
	for {
		height, width := terminalSize()
		count := max(1, height-5)
		start := windowStart(cursor, count, len(aliases))
		rows := []string{"Kaiten · разрешённые карточки", ""}
		for i := start; i < min(start+count, len(aliases)); i++ {
			if !cardPattern.MatchString(aliases[i]) {
				return errors.New("некорректный алиас")
			}
			label := "  " + aliases[i]
			if i == cursor {
				label = "> " + aliases[i]
			}
			rows = append(rows, truncate(label, width))
		}
		fmt.Fprint(console.output, clearFrame, strings.Join(rows, "\r\n"), "\r\n\r\n", truncate("Enter проверить   Esc назад", width))
		pressed := feed.next()
		if pressed.err != nil || cancelKey(pressed.key) {
			return pressed.err
		}
		switch pressed.key {
		case keyDown:
			cursor = moveCursor(cursor, 1, len(aliases))
		case keyUp:
			cursor = moveCursor(cursor, -1, len(aliases))
		case keyEnter:
			card, err := chat.card(aliases[cursor], feed, console)
			if err != nil {
				return err
			}
			index, err := choiceScreen{title: "Прикрепить " + card.ID + "?", header: []string{plainText(card.Title), plainText(card.Status)}, items: []choiceItem{
				{"Отмена", "сохранить прежнюю привязку", "cancel"}, {"Прикрепить", "только к этому чату на хосте", "confirm"},
			}}.choose(feed, console)
			if err != nil || index != 1 {
				return err
			}
			record.Card = cardLink{card.ID, card.Binding}
			if err = chat.store(record); err == nil {
				chat.cardUnavailable = false
				chat.notice = "Прикреплена " + card.ID + " · только на хосте"
			}
			return err
		}
	}
}

func (chat *inlineDialog) card(alias string, feed *keyFeed, console streams) (trackerCard, error) {
	data, err := runTracker(chat.root, console, feed, "binding", alias, "")
	var card trackerCard
	if err != nil {
		return card, err
	}
	if json.Unmarshal(data, &card) != nil || card.ID != alias || card.Title == "" || card.Status == "" || len(card.Binding) != 64 {
		return card, errors.New("ответ Kaiten не прошёл проверку")
	}
	return card, nil
}

func (chat *inlineDialog) handle(event menuKey, feed *keyFeed, console streams) (bool, error) {
	if event.key == keyEscape && (chat.searching || chat.query != "" || chat.help) {
		chat.searching = false
		chat.query = ""
		chat.help = false
		chat.scroll = 0
		return false, nil
	}
	if chat.searching {
		if event.key == keyEnter {
			chat.searching = false
			return false, nil
		}
		q, _ := line{}.replace(chat.query).apply(event.data)
		chat.query = strings.ToLower(q.text())
		chat.scroll = 0
		return false, nil
	}
	switch event.key {
	case keyEscape, keyDetach, keyEndOfStream:
		return true, nil
	case keyInterrupt:
		if chat.record.Turn == "" {
			return true, nil
		}
		return false, chat.accept(chat.request("cancel", ""))
	case 6:
		chat.searching = true
		chat.query = ""
		return false, nil
	case chatToolsKey:
		tool, err := chooseChatTool(chat.guest, feed, console)
		if err != nil || tool == "" {
			return false, err
		}
		return false, chat.runTool(tool, "", feed, console)
	case keyTab:
		chat.view.details = !chat.view.details
		return false, nil
	case keyEnter, 19:
		return false, chat.command(feed, console)
	case 18:
		if chat.record.Turn != "" {
			return false, chat.accept(chat.request("status", ""))
		}
		chat.history()
		return false, nil
	case 16:
		if chat.reply.State == "permission" {
			return false, chat.permission(feed, console)
		}
		return false, nil
	case 11:
		return false, chat.link(feed, console)
	}
	switch string(event.data) {
	case "\x1b[5~":
		chat.scroll += 5
		return false, nil
	case "\x1b[6~":
		chat.scroll = max(0, chat.scroll-5)
		return false, nil
	}
	return false, chat.edit(event, feed)
}

func editDialog(root string, vm VM, item sessionItem, feed *keyFeed, console streams, instance os.FileInfo, fresh bool) (string, error) {
	return openDialogTool(root, vm, item, feed, console, instance, fresh, "")
}

func openDialogTool(root string, vm VM, item sessionItem, feed *keyFeed, console streams, instance os.FileInfo, fresh bool, tool string) (string, error) {
	draft := dialogDraft{vm.Dir, instance, item.itemID()}
	chat := inlineDialog{dialogDraft: draft, root: root, guest: vm.Name, fresh: fresh}
	if item.conversation != nil {
		chat.cwd = item.conversation.Dir
	}
	lock, err := chat.open()
	if err != nil {
		return "Не удалось открыть чат · " + plainText(err.Error()), nil
	}
	defer lock.Close()
	fmt.Fprint(console.output, "\x1b[?2004h")
	defer fmt.Fprint(console.output, "\x1b[?2004l")
	fmt.Fprint(console.output, clearFrame, "Открывается чат · ", vm.Name)
	if chat.record.Turn == "" {
		chat.history()
	} else {
		reply := chat.request("status", "")
		if err = chat.accept(reply); err != nil {
			chat.notice = plainText(err.Error())
		}
		if item.conversation != nil {
			prior := chat.notice
			messages := chat.messages
			chat.history()
			if len(chat.messages) == 0 {
				chat.messages = messages
			}
			if prior != "" {
				chat.notice = prior
			}
		}
	}
	chat.recallHistory()
	if alias := chat.record.Card.ID; alias != "" {
		card, err := chat.card(alias, feed, console)
		if err != nil || card.Binding != chat.record.Card.Binding {
			chat.cardUnavailable = true
			chat.notice = "Карточка недоступна или алиас изменился · привязка сохранена"
		}
	}
	if tool != "" {
		if err = chat.runTool(tool, "", feed, console); err != nil && !errors.Is(err, errCanceled) {
			chat.notice = plainText(err.Error())
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var polling <-chan dialogReply
	var pollTurn string
	nextPoll := time.Now().Add(400 * time.Millisecond)
	tty := interactive()
	last := ""
	for {
		height, width := terminalSize()
		frame := chat.frame(width, height)
		if frame != last {
			fmt.Fprint(console.output, frame)
			last = frame
		}
		if tty && len(feed.queue) == 0 {
			select {
			case reply := <-polling:
				polling = nil
				if chat.record.Turn == pollTurn && chat.reply.State == "running" {
					if err = chat.accept(reply); err != nil {
						chat.notice = plainText(err.Error())
					}
				}
				nextPoll = time.Now().Add(300 * time.Millisecond)
				continue
			default:
			}
			if chat.reply.State == "running" && polling == nil && !time.Now().Before(nextPoll) {
				if _, err := chat.path(); err != nil {
					return "", err
				}
				pollTurn = chat.record.Turn
				polling = chat.channel().Poll(ctx, dialogRequest{Conversation: chat.id, Turn: pollTurn, Dir: chat.record.Dir})
			}
			if !inputReady(180 * time.Millisecond) {
				continue
			}
		}
		event := feed.next()
		if event.err != nil {
			return "", event.err
		}
		if polling != nil && (event.key == keyInterrupt || event.key == 18 || event.key == keyEnter) {
			reply := <-polling
			polling = nil
			if chat.record.Turn == pollTurn && chat.reply.State == "running" {
				if err = chat.accept(reply); err != nil {
					chat.notice = plainText(err.Error())
				}
			}
			if event.key == keyInterrupt && chat.record.Turn == "" {
				continue
			}
		}
		exit, err := chat.handle(event, feed, console)
		if event.key == 11 || event.key == 16 || event.key == keyEnter || event.key == chatToolsKey {
			last = ""
		}
		if exit {
			return "Черновик сохранён на хосте", nil
		}
		if err != nil && err != errCanceled {
			chat.notice = plainText(err.Error())
		}
	}
}
