package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"
)

func (s *forgeScreen) answerDraft(view forgeView, index int) string {
	report, err := s.report()
	if err != nil || report.Binding.Revision != view.Revision {
		return ""
	}
	for _, draft := range report.Drafts {
		if draft.Index == index {
			return draft.Reply
		}
	}
	return ""
}

func (s *forgeScreen) publish(view forgeView, resolve bool) error {
	if view.Partial || !strings.HasPrefix(s.target.Ref, "work-") || view.State != "open" && view.State != "opened" {
		return errors.New("нужны открытый запрос, полный снимок и ветка записи")
	}
	var choices []string
	var indices []int
	for i, c := range view.Entries {
		if c.Outdated || c.Closed || c.Text == "" {
			continue
		}
		choices = append(choices, c.label(i))
		indices = append(indices, i)
	}
	action := "Опубликовать ответ"
	if resolve {
		action = "Закрыть обсуждение"
	}
	i, err := s.pick(action, choices)
	if err != nil {
		return err
	}
	n := indices[i] + 1
	rows := []string{s.destination + " · №" + s.target.Number, view.status(), choices[i]}
	rows = append(rows, displayText(view.Entries[n-1].Text)...)
	text := ""
	if !resolve {
		text, err = s.input("Ответ провайдеру", "Отредактируйте ответ без ссылок и секретов", s.answerDraft(view, n))
		if err != nil {
			return err
		}
		if text == "" || len(text) > 3000 || privateReviewData.MatchString(text) {
			return errors.New("проверьте ответ, предел 3000 байт")
		}
		rows = append(rows, "Будет опубликован только ответ")
		rows = append(rows, displayText(text)...)
	}
	if err = s.confirm(action+" у провайдера?", rows); err != nil {
		return err
	}
	if _, err = s.chat.path(); err != nil {
		return err
	}
	request, err := json.Marshal(map[string]any{"revision": view.Revision, "index": n, "text": text, "resolve": resolve})
	if err != nil {
		return err
	}
	call := gitProjectsCall{s.root, s.chat.guest, 50 * time.Second}
	args := []string{s.chat.id, s.target.Project, s.target.Ref, s.target.Number, "publish"}
	data, err := call.manage(context.Background(), "vm-chat-review", args, nil, request, nil)
	if err != nil {
		return err
	}
	var result struct{ Notice string }
	if json.Unmarshal(data, &result) != nil || result.Notice == "" {
		return errors.New("проверьте результат у провайдера")
	}
	s.chat.notice = plainText(result.Notice)
	return nil
}

func (s *forgeScreen) watch(view forgeView, interval time.Duration) error {
	fmt.Fprint(s.console.output, clearFrame, plainText(s.destination), " · №", s.target.Number, "\r\n", view.status(), "\r\nЧтение CI и обсуждений · Esc выйти · r проверить сейчас")
	next := time.Now().Add(interval)
	for {
		if inputReady(max(0, time.Until(next))) {
			key := s.feed.next()
			if key.err != nil {
				return key.err
			}
			if cancelKey(key.key) {
				return errCanceled
			}
			if string(key.data) != "r" {
				continue
			}
		}
		fresh, err := s.read()
		if err != nil {
			return err
		}
		if fresh.Revision != view.Revision {
			return s.pages("Изменения CI или обсуждений", fresh.rows(), false)
		}
		next = time.Now().Add(interval)
	}
}
