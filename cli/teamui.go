package main

import (
	"errors"
	"fmt"
	"io"
	"strings"
)

type teamUI struct {
	root    string
	store   orchestratorStore
	feed    *keyFeed
	console streams
}

func (ui teamUI) pick(title string, labels []string) (int, error) {
	if len(labels) == 0 {
		return -1, errors.New("нет доступных вариантов")
	}
	cursor := 0
	for {
		height, width := terminalSize()
		room := max(1, height-4)
		first := max(0, cursor-room+1)
		rows := []string{truncate(colors.accent(title), width), ""}
		for i := first; i < min(len(labels), first+room); i++ {
			value := truncate(clean(labels[i]), max(1, width-2))
			if i == cursor {
				value = colors.accent("> " + value)
			} else {
				value = "  " + value
			}
			rows = append(rows, value)
		}
		rows = append(rows, "", truncate(fmt.Sprintf("%d/%d   Enter выбрать   Esc назад", cursor+1, len(labels)), width))
		fmt.Fprint(ui.console.output, clearFrame, strings.Join(rows, "\r\n"))
		key := ui.feed.next()
		if key.err != nil {
			return -1, key.err
		}
		if cancelKey(key.key) {
			return -1, errCanceled
		}
		switch key.key {
		case keyUp:
			cursor = max(cursor-1, 0)
		case keyDown:
			cursor = min(cursor+1, len(labels)-1)
		case keyEnter:
			return cursor, nil
		}
	}
}

func (ui teamUI) input(label, hint, initial string) (string, error) {
	state := line{}.replace(initial)
	for {
		_, width := terminalSize()
		fmt.Fprint(ui.console.output, clearFrame, colors.accent(label), "\r\n\r\n",
			strings.Join(wrapText([]string{hint}, width), "\r\n"), "\r\n",
			fieldText(state, max(width-2, 1), false, true), "\r\nEnter продолжить   Esc отменить")
		key := ui.feed.next()
		if key.err != nil {
			return "", key.err
		}
		if cancelKey(key.key) {
			return "", errCanceled
		}
		var event lineEvent
		state, event = state.apply(key.data)
		if event == eventSubmit {
			return strings.TrimSpace(state.text()), nil
		}
	}
}

func (ui teamUI) confirm(title string, body []string) error {
	return ui.pages(title, body, true)
}

func (ui teamUI) pages(title string, body []string, confirm bool) error {
	top := 0
	accepted := false
	for {
		h, w := terminalSize()
		rows := wrapText(body, max(w-1, 1))
		room := max(1, h-4)
		top = min(top, max(0, len(rows)-1))
		end := min(len(rows), top+room)
		prompt := "Вниз или пробел для продолжения, Esc назад"
		if end == len(rows) {
			prompt = "Enter назад"
			if confirm {
				prompt = "y и Enter подтвердить, Esc отменить"
			}
			if accepted {
				prompt = "Enter подтвердить, Esc отменить"
			}
		}
		fmt.Fprint(ui.console.output, clearFrame, truncate(colors.accent(clean(title)), w), "\r\n\r\n", strings.Join(rows[top:end], "\r\n"), "\r\n\r\n", truncate(prompt, w))
		key := ui.feed.next()
		if key.err != nil {
			return key.err
		}
		if cancelKey(key.key) {
			return errCanceled
		}
		if key.key == keyEnter && end == len(rows) && (!confirm || accepted) {
			return nil
		}
		accepted = confirm && end == len(rows) && string(key.data) == "y"
		if key.key == keyUp {
			top = max(0, top-room)
		}
		if (key.key == keyDown || key.key == ' ') && end < len(rows) {
			top = end
		}
	}
}

func (ui teamUI) menu() error {
	title := "Команда и провайдеры"
	for {
		choice, err := ui.pick(title, []string{"Провайдеры и модели", "Исполнители и права", "Делегировать", "Последние поручения", "Сценарии"})
		if errors.Is(err, errCanceled) {
			return nil
		}
		if err != nil {
			return err
		}
		if choice == 0 {
			err = ui.providers()
		} else {
			err = ui.withTeam(choice)
		}
		title = "Команда и провайдеры"
		switch {
		case errors.Is(err, io.EOF):
			return err
		case errors.Is(err, errCanceled):
			continue
		case err != nil:
			if e := ui.pages("Операция прервана", displayText(err.Error()), false); e != nil && !errors.Is(e, errCanceled) {
				return e
			}
		case choice <= 2:
			title = "Сохранено. Команда и провайдеры"
		}
	}
}
