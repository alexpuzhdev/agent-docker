package main

import (
	"fmt"
	"strings"
	"time"
)

func chatWidth(text string) int {
	n := 0
	for _, r := range text {
		n += cellWidth(r)
	}
	return n
}

func chatRule(width int, label string) string {
	if label != "" && chatWidth(label)+6 <= width {
		return colors.muted(strings.Repeat("─", width-chatWidth(label)-4) + " " + label + " ──")
	}
	return colors.muted(strings.Repeat("─", width))
}

// Перенос редактора сохраняет пробелы и позицию курсора в ячейках терминала.
func (view *chatView) editor(prompt string, width, height int) []string {
	indent := chatWidth(prompt)
	if indent >= width-2 {
		prompt = "› "
		indent = 2
	}
	var rows []string
	text := view.input.runes
	for start := 0; start <= len(text); {
		end, col, space := start, indent, -1
		for end < len(text) && text[end] != '\n' && col+cellWidth(text[end]) < width {
			col += cellWidth(text[end])
			if text[end] == ' ' {
				space = end
			}
			end++
		}
		next := end
		if end < len(text) && text[end] == '\n' {
			next++
		} else if end < len(text) && space > start {
			end = space + 1
			next = end
		}
		prefix := strings.Repeat(" ", indent)
		if start == 0 {
			prefix = colors.accent(prompt)
		}
		if view.input.cursor >= start && view.input.cursor <= end {
			view.cursorLine = len(rows)
			view.cursorColumn = indent + chatWidth(string(text[start:view.input.cursor]))
		}
		rows = append(rows, prefix+string(text[start:end]))
		if end == len(text) {
			break
		}
		start = next
	}
	limit := max(1, min(6, height/4))
	start := windowStart(view.cursorLine, limit, len(rows))
	rows = rows[start:min(start+limit, len(rows))]
	view.cursorLine = height - 2 - len(rows) + view.cursorLine - start
	return rows
}

func chatRows(entry chatEntry, width int, details bool) []string {
	marker := "● "
	paint := func(s string) string { return s }
	switch entry.role {
	case "user":
		marker = "› "
		if colors.enabled() {
			paint = func(row string) string {
				return "\x1b[48;5;237;38;5;255m" + row + strings.Repeat(" ", max(0, width-chatWidth(row))) + "\x1b[0m"
			}
		}
	case "atrice":
		marker = "· "
		paint = colors.good
		if entry.failed {
			paint = colors.bad
		}
	}
	text := entry.text
	if entry.pending {
		switch {
		case entry.reasoning && text == "":
			text = "Модель рассуждает · ждём ответ " + seconds(time.Since(entry.started))
		case entry.role == "atrice":
			text += " · " + seconds(time.Since(entry.started))
		default:
			text += "▍"
		}
	}
	var lines []string
	if text != "" {
		for _, row := range wrapText(displayText(text), width-2) {
			lines = append(lines, paint(marker+row))
			marker = "  "
		}
	}
	note := entry.note
	if !details && entry.brief != "" {
		note = entry.brief
	}
	if note != "" {
		tone := colors.muted
		if entry.failed {
			tone = colors.bad
		}
		for _, row := range wrapText(displayText(note), width-2) {
			lines = append(lines, tone("  "+row))
		}
	}
	return append(lines, "")
}

func renderChatScreen(view chatView, width, height int) string {
	return view.render(width, height)
}

func (view *chatView) render(width, height int) string {
	width = max(width, 20)
	height = max(height, 1)
	view.height, view.width = height, width
	decision, ask := view.session.mode()
	prompt, keys := "› ", "Enter отправить   Вверх к ВМ   Tab детали   PgUp/PgDn история"
	switch {
	case decision != nil && !view.cardReadable(decision):
		keys, prompt = "v прочитать целиком   n отклонить   Enter принять выбор", "решение (v/n): "
	case decision != nil:
		keys, prompt = "y подтвердить   n отклонить   v прочитать   Enter принять выбор", "решение (y/n): "
	case ask != nil:
		keys, prompt = "Enter разрешить проект   Esc отказаться", "каталог в ВМ: "
	case view.scroll > 0:
		keys = "PgUp/PgDn история   End к последнему сообщению"
	}
	input := view.editor(prompt, width, height)
	footer := []string{}
	if view.notice != "" && height >= 7 {
		footer = append(footer, truncate(view.notice, width))
	}
	label := "Чат выбран · Оркестратор"
	if width < chatWidth(label)+6 {
		label = "Чат выбран"
	}
	footer = append(footer, chatRule(width, label))
	footer = append(footer, input...)
	model := plainText(view.model)
	if view.session.tools != nil && !view.session.tools.available() {
		model += " · только текст"
	}
	footer = append(footer, chatRule(width, ""), truncate(colors.accent(model)+"   "+colors.muted(keys), width))
	room := max(0, height-len(footer))
	entries := view.session.view()
	var groups [][]string
	total := 0
	for i := len(entries) - 1; i >= 0 && total < room+view.scroll; i-- {
		rows := chatRows(entries[i], width, view.details)
		groups = append(groups, rows)
		total += len(rows)
	}
	var body []string
	if len(entries) == 0 || view.details || view.session.tools != nil && !view.session.tools.available() {
		body = append(body, colors.accent(truncate("Чат с моделью "+plainText(view.model), width)))
		if view.session.tools != nil {
			for _, row := range wrapText(displayText(view.session.tools.summary()), width) {
				body = append(body, colors.muted(row))
			}
		}
		body = append(body, "")
	}
	for i := len(groups) - 1; i >= 0; i-- {
		body = append(body, groups[i]...)
	}
	view.scroll = min(view.scroll, max(0, len(body)-room))
	end := len(body) - view.scroll
	body = body[max(0, end-room):end]
	for len(body) < room {
		body = append(body, "")
	}
	lines := append(body, footer...)
	return strings.Join(lines[len(lines)-height:], "\r\n")
}

func (view chatView) cursorPosition() string {
	return fmt.Sprintf("\x1b[%d;%dH", view.cursorLine+1, view.cursorColumn+1)
}
