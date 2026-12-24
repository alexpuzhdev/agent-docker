package main

import (
	"context"
	"errors"
	"time"
)

// Один запрос принадлежит одному открытому диалогу. Смена диалога
// отсоединяет результат и отменяет только ожидание на хосте.
type consoleExchange struct {
	action, turn  string
	cancelPending bool
	restore       bool
	answer        <-chan dialogReply
	cancel        context.CancelFunc
	next          time.Time
	backoff       time.Duration
}

func (x *consoleExchange) stop() {
	if x.cancel != nil {
		x.cancel()
	}
	*x = consoleExchange{}
}

func (x *consoleExchange) start(c *inlineDialog, action, text string) error {
	if _, err := c.path(); err != nil {
		return err
	}
	if x.answer != nil {
		return errors.New("дождитесь подтверждения хода")
	}
	request := dialogRequest{Conversation: c.id, Action: action, Prompt: text, Dir: c.cwd}
	if action != "history" {
		request.Turn, request.Dir = c.record.Turn, c.record.Dir
	}
	ctx, cancel := context.WithCancel(context.Background())
	answer := make(chan dialogReply, 1)
	x.action, x.turn, x.cancel, x.answer = action, request.Turn, cancel, answer
	channel := c.channel()
	go func() { answer <- channel.Exchange(ctx, request) }()
	return nil
}

func (x *consoleExchange) send(c *inlineDialog) error {
	if x.answer != nil || c.blocked != "" {
		return errors.New("проверьте состояние чата · Ctrl+R")
	}
	c.enqueue = func() error {
		c.reply = dialogReply{State: "running"}
		c.notice = "Отправка"
		return x.start(c, c.record.Mode, c.record.Outbox)
	}
	defer func() { c.enqueue = nil }()
	return c.send()
}

func (x *consoleExchange) tick(c *inlineDialog) error {
	if x.answer != nil {
		select {
		case r := <-x.answer:
			x.cancel()
			x.answer = nil
			if _, err := c.path(); err != nil {
				return err
			}
			if x.action == "history" {
				c.blocked = plainText(r.Reason)
				if r.Messages != nil {
					c.messages = r.Messages
					c.recallHistory()
				}
				c.notice = c.blocked
				return nil
			}
			if c.record.Turn != x.turn {
				return nil
			}
			if r.State == "refused" && (x.action == "new" || x.action == "resume") {
				x.cancelPending = false
				text := c.record.Outbox
				if c.view.input.text() == "" {
					if err := c.updateInput(c.view.input.replace(text)); err != nil {
						return err
					}
				} else {
					c.messages = append(c.messages, dialogMessage{Role: "atrice", Text: "Не отправлено · " + text})
				}
				c.reply = r
				c.notice = plainText(r.Reason)
				return c.store(dialogRecord{Card: c.record.Card})
			}
			if err := c.accept(r); err != nil {
				return err
			}
			if x.restore && c.record.Turn == "" {
				x.restore = false
				return x.control(c, "status")
			}
			if r.State == "unknown" || r.State == "refused" {
				x.backoff = min(5*time.Second, max(time.Second, 2*x.backoff))
				c.notice = "Нет подтверждения · проверяю состояние"
			} else {
				x.backoff = 450 * time.Millisecond
			}
			x.next = time.Now().Add(x.backoff)
			if x.cancelPending {
				x.cancelPending = false
				if c.record.Turn != "" && r.State != "missing" {
					return x.control(c, "cancel")
				}
			}
		default:
		}
		return nil
	}
	if c.record.Turn == "" || time.Now().Before(x.next) || c.reply.State == "permission" || c.reply.State == "missing" {
		return nil
	}
	return x.start(c, "status", "")
}

func (x *consoleExchange) control(c *inlineDialog, action string) error {
	if x.answer != nil && x.action != "history" && x.action != "status" {
		if action == "cancel" && (x.action == "new" || x.action == "resume") {
			x.cancelPending = true
			return nil
		}
		return errors.New("запрос уже выполняется")
	}
	x.stop()
	if c.record.Turn == "" {
		if action == "cancel" {
			return errors.New("нет активного хода")
		}
		if c.fresh {
			return nil
		}
		action = "history"
		c.blocked = "Загружается история"
	}
	if action == "cancel" {
		c.notice = "Прерываю ход"
	}
	return x.start(c, action, "")
}

func (x *consoleExchange) retry(c *inlineDialog) error {
	r := c.record
	owner, err := gitChatOwner(c.dir)
	if err != nil || owner != "" && owner != c.id || r.Turn == "" || r.Review != nil || r.Mode != "resume" && r.Mode != "new" || r.Digest != digestPrompt(r.Outbox) || c.reply.State != "missing" {
		return errors.New("не удалось подтвердить адрес или текст отправки")
	}
	if err = x.start(c, r.Mode, r.Outbox); err != nil {
		return err
	}
	c.reply = dialogReply{State: "running"}
	return nil
}
