package main

import (
	"errors"
	"strings"
	"unicode/utf8"
)

const pasteBegin = "\x1b[200~"
const pasteEnd = "\x1b[201~"

func draftText(text string) string {
	text = strings.ReplaceAll(strings.ReplaceAll(text, "\r\n", "\n"), "\r", "\n")
	return strings.Join(displayText(strings.ToValidUTF8(text, "")), "\n")
}

func (chat *inlineDialog) updateInput(next line) error {
	if next.text() != chat.view.input.text() {
		save := chat.save
		if chat.editSave != nil {
			save = chat.editSave
		}
		if err := save(next.text()); err != nil {
			return err
		}
	}
	chat.view.input = next
	return nil
}

func (chat *inlineDialog) paste(raw string, feed *keyFeed) error {
	content := strings.TrimPrefix(raw, pasteBegin)
	overflow := false
	for {
		before, tail, done := strings.Cut(content, pasteEnd)
		if done {
			if tail != "" {
				feed.queue = append([]menuKey{{key: decodeKey([]byte(tail)), data: []byte(tail)}}, feed.queue...)
			}
			if overflow || len(before) > draftLimit {
				return errors.New("вставка больше 16 КиБ")
			}
			return chat.updateInput(chat.view.input.insert(draftText(before)))
		}
		if len(content) > draftLimit+len(pasteEnd) {
			overflow = true
			content = content[len(content)-len(pasteEnd):]
		}
		part := feed.next()
		if part.err != nil {
			return errors.New("вставка прервана")
		}
		content += string(part.data)
	}
}

func (chat *inlineDialog) recallHistory() {
	l := line{}
	for _, msg := range chat.messages {
		if msg.Role == "user" && len(msg.Text) <= draftLimit {
			l = l.remember(draftText(msg.Text))
		}
	}
	chat.view.input = l.replace(chat.view.input.text())
}

func (chat *inlineDialog) command(feed *keyFeed, console streams) error {
	text := strings.TrimSpace(chat.view.input.text())
	if !strings.HasPrefix(text, "/") {
		return chat.send()
	}
	cmd, arg, _ := strings.Cut(text, " ")
	switch cmd {
	case "/review", "/team", "/git", "/kaiten", "/help", "/details", "/retry", "/stop", "/search", "/bot":
	default:
		return errors.New("нет такой команды · /help")
	}
	if err := chat.updateInput(chat.view.input.reset()); err != nil {
		return err
	}
	return chat.runTool(cmd, arg, feed, console)
}

func (chat *inlineDialog) runTool(cmd, arg string, feed *keyFeed, console streams) error {
	switch cmd {
	case "/bot":
		if arg != "" {
			return errBotArguments
		}
		return openBot(feed, console)
	case "/review":
		return chat.review(feed, console)
	case "/team":
		return chat.team(feed, console)
	case "/git":
		return chat.git(feed, console)
	case "/kaiten":
		return chat.link(feed, console)
	case "/details":
		chat.view.details = !chat.view.details
	case "/search":
		chat.query = strings.ToLower(strings.TrimSpace(arg))
		chat.scroll = 0
	case "/retry":
		if chat.record.Turn != "" {
			return chat.accept(chat.request("status", ""))
		}
		chat.history()
	case "/stop":
		if chat.record.Turn == "" {
			return errors.New("нет активного ответа")
		}
		return chat.accept(chat.request("cancel", ""))
	case "/help":
		chat.help = !chat.help
	}
	return nil
}

func (chat *inlineDialog) body(width int) []string {
	var body []string
	if chat.help {
		return wrapText([]string{"Enter или Ctrl+S отправить", "Alt+Enter новая строка", "Вверх и вниз история ввода", "Ctrl+F поиск · Esc закрыть", "Tab или /details детали", "/team общая задача", "/review обсуждения и CI", "/git репозитории и ветки", "/kaiten карточка", "/retry проверить ответ", "/stop прервать", "/help или Esc закрыть справку"}, width)
	}
	for _, msg := range chat.messages {
		if chat.query != "" && !strings.Contains(strings.ToLower(msg.Text), chat.query) {
			continue
		}
		body = append(body, chatRows(chatEntry{role: msg.Role, text: msg.Text}, width, false)...)
	}
	if chat.query != "" && len(body) == 0 {
		body = append(body, "Совпадений нет")
	}
	if text := chat.reply.Partial(); text != "" {
		body = append(body, chatRows(chatEntry{role: "assistant", text: text, pending: true}, width, false)...)
	}
	if chat.view.details {
		body = append(body, wrapText([]string{"Диалог " + chat.id, "Каталог " + plainText(chat.cwd), "Ход " + chat.record.Turn + " " + plainText(chat.reply.State)}, width)...)
	}
	return body
}

func (chat *inlineDialog) edit(event menuKey, feed *keyFeed) error {
	data := string(event.data)
	if strings.HasPrefix(data, pasteBegin) {
		return chat.paste(data, feed)
	}
	if data == "\x1b\r" || data == "\x1b\n" {
		return chat.updateInput(chat.view.input.insert("\n"))
	}
	if len(data) > 1 && strings.ContainsAny(data, "\r\n") {
		return chat.updateInput(chat.view.input.insert(draftText(data)))
	}
	if len(data) > 0 && data[0] >= 32 && !utf8.ValidString(data) {
		return errors.New("неполный символ, повторите ввод")
	}
	next, _ := chat.view.input.apply(event.data)
	return chat.updateInput(next)
}
