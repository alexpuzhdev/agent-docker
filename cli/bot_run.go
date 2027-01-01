package main

import (
	"context"
	"errors"
	"fmt"
	"strings"

	"agent-docker/internal/botpanel"
)

func botPhase(phase string) string {
	switch phase {
	case "":
		return "нет запусков"
	case "queued":
		return "в очереди"
	case "leased", "running":
		return "в работе"
	case "verifying":
		return "проверка результата"
	case "pausing":
		return "приостановка"
	case "waiting_input":
		return "нужен выбор"
	case "answered":
		return "ответ готов"
	case "failed":
		return "ошибка"
	case "insufficient_evidence":
		return "недостаточно данных"
	case "cancelled":
		return "отменён"
	case "expired":
		return "истёк срок"
	case "rejected":
		return "отклонён"
	case "revoked":
		return "доступ отозван"
	case "paused":
		return "приостановлен"
	case "succeeded":
		return "завершён"
	default:
		return "неизвестное состояние"
	}
}

func botOption(c botpanel.Choice) string {
	if c.Key != "" {
		return plainText(c.Board + " · " + c.Key)
	}
	return plainText(fmt.Sprintf("%s · ред. %d · %s", c.Created, c.Revision, c.Title))
}

func (b *botUI) detail(id, notice string) error {
	listening := true
	for {
		var r botpanel.Run
		err := b.work("Сверяю состояние · "+id, true, func(ctx context.Context) error {
			var e error
			r, e = b.client.Run(ctx, id)
			return e
		})
		if err != nil {
			return err
		}
		key, r, err := b.observe(r, notice, listening)
		if err != nil {
			return err
		}
		notice = ""
		switch key {
		case 's':
			listening = !listening
		case 'a', 'c':
			err = b.decision(r, key)
			switch {
			case errors.Is(err, errCanceled):
				continue
			case errors.Is(err, botpanel.ErrStale):
				notice = "Состояние изменилось в другом окне · снимок обновлён"
			case err != nil:
				return err
			case key == 'c':
				notice = "Команда отмены принята · итог по состоянию Bot"
			default:
				notice = "Выбор принят"
			}
		}
	}
}

func (b *botUI) decision(r botpanel.Run, key rune) error {
	info := []string{botAddress(b.client.Target()), "Запуск · " + r.ID,
		fmt.Sprintf("Версия %d · поколение %d", r.Version, r.Generation)}
	var cmd botpanel.Intent
	var err error
	title := "Отменить запуск Bot?"
	if key == 'a' && r.CanAnswer() {
		var options []string
		for i, choice := range r.Question.Choices {
			options = append(options, fmt.Sprintf("%d · %s", i+1, botOption(choice)))
		}
		i, e := b.ui.pick("Выберите ответ · "+plainText(r.Question.Prompt), options)
		if e != nil {
			return e
		}
		cmd, err = b.client.Answer(r, i)
		title = "Ответить на уточнение Bot?"
		info = append(info, plainText(r.Question.Prompt), options[i])
	} else if key == 'c' {
		cmd, err = b.client.Cancel(r)
		info = append(info, "Отмена не откатит уже выполненные действия. Чтобы только выйти из просмотра, нажмите Esc.")
	} else {
		return botpanel.ErrDenied
	}
	if err != nil {
		return err
	}
	if err = b.ui.confirm(title, info); err != nil {
		return err
	}
	_, err = b.submit(cmd)
	return err
}

type botUpdate struct {
	run botpanel.Run
	err error
}

// У stdin один читатель. До выбора действия и выхода из экрана закрываем
// подписку и дожидаемся завершения сетевого обмена.
func (b *botUI) observe(r botpanel.Run, notice string, listening bool) (rune, botpanel.Run, error) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	var updates <-chan botUpdate
	if listening && r.Active() {
		ch := make(chan botUpdate, 1)
		updates = ch
		done := make(chan struct{})
		go func(start botpanel.Run) {
			defer close(done)
			send := func(run botpanel.Run, err error) {
				select {
				case ch <- botUpdate{run, err}:
				case <-ctx.Done():
				}
			}
			if err := b.client.Follow(ctx, start, send); err != nil && ctx.Err() == nil {
				send(botpanel.Run{}, err)
			}
		}(r)
		defer func() { cancel(); <-done }()
	}
	scroll := 0
	offline := false
	var fatal error
	var keys <-chan menuKey
	for {
		h, w := terminalSize()
		canAnswer := !offline && r.CanAnswer() && b.client.Can("run.answer")
		canCancel := !offline && r.CanCancel() && b.client.Can("run.cancel")
		if fatal != nil {
			fmt.Fprint(b.ui.console.output, clearFrame, plainText(fatal.Error()), "\r\nЛюбая клавиша · закрыть")
		} else {
			frame, top := botFrame(r, notice, listening, offline, canAnswer, canCancel, scroll, w, h)
			fmt.Fprint(b.ui.console.output, frame)
			scroll = top
		}
		if keys == nil {
			k := make(chan menuKey, 1)
			keys = k
			go func() { k <- b.ui.feed.next() }()
		}
		select {
		case next := <-updates:
			if next.err != nil && !errors.Is(next.err, botpanel.ErrOffline) {
				fatal = next.err
				r = botpanel.Run{}
				continue
			}
			offline = next.err != nil
			if next.run.Version != r.Version {
				scroll = 0
			}
			r = next.run
		case k := <-keys:
			keys = nil
			if k.err != nil {
				return 0, r, k.err
			}
			if fatal != nil {
				return 0, r, fatal
			}
			if cancelKey(k.key) {
				return 0, r, errCanceled
			}
			key := foldKey(k.key)
			switch {
			case key == 'r' || k.key == 18:
				return 'r', r, nil
			case key == 's' && r.Active():
				return 's', r, nil
			case key == 'a' && canAnswer, key == 'c' && canCancel:
				return key, r, nil
			case k.key == keyUp:
				scroll = max(0, scroll-1)
			case k.key == keyDown:
				scroll++
			case k.key == keyEnter:
				return 0, r, errCanceled
			}
		}
	}
}

func botFrame(r botpanel.Run, notice string, listening, offline, canAnswer, canCancel bool, scroll, w, h int) (string, int) {
	status := botPhase(r.Phase)
	if offline {
		status += " · нет связи, сверяю снимок"
	} else if r.Active() {
		if listening {
			status += " · SSE"
		} else {
			status += " · обновления выключены"
		}
	}
	header := []string{colors.accent(truncate("AtriceBot · "+status, w))}
	body := []string{"Запуск · " + r.ID, fmt.Sprintf("Версия %d · поколение %d", r.Version, r.Generation)}
	if notice != "" {
		body = append(body, notice)
	}
	switch {
	case r.Phase == "answered" && r.Result != nil:
		body = append(body, "")
		for _, line := range strings.Split(r.Result.Text, "\n") {
			body = append(body, plainText(line))
		}
	case r.Phase == "answered" && r.Tracker != nil:
		card := r.Tracker.Card
		body = append(body, "", plainText(card.Key+" · "+card.Status+" · "+card.Title))
	case r.CanAnswer():
		body = append(body, "", plainText(r.Question.Prompt))
		for i, c := range r.Question.Choices {
			body = append(body, fmt.Sprintf("%d · %s", i+1, botOption(c)))
		}
	case r.Phase == "failed":
		switch r.Error {
		case "model_not_configured":
			body = append(body, "Модель в Bot не настроена.")
		case "budget_exhausted":
			body = append(body, "Бюджет исчерпан.")
		default:
			body = append(body, "Проверьте подробности в Bot.")
		}
	case r.Phase == "answered" || r.Phase == "waiting_input" || r.Generation == 0:
		body = append(body, "Подробности доступны в приложении Bot.")
	}
	hints := "R обновить · Esc назад"
	if r.Active() {
		hints = "S подписка · " + hints
	}
	if canCancel {
		hints = "C отменить запуск · " + hints
	}
	if canAnswer {
		hints = "A ответить · " + hints
	}
	footer := wrapText([]string{hints}, w)
	if len(footer) > h-2 {
		footer = []string{truncate("Esc назад · R обновить", w)}
	}
	rows := wrapText(body, w)
	room := max(1, h-len(header)-len(footer))
	scroll = min(scroll, max(0, len(rows)-room))
	header = append(header, rows[scroll:min(scroll+room, len(rows))]...)
	for len(header) < h-len(footer) {
		header = append(header, "")
	}
	for _, line := range footer {
		header = append(header, colors.muted(line))
	}
	return clearFrame + strings.Join(header, "\r\n"), scroll
}
