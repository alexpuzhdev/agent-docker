package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

type issueResult struct {
	Target                 reviewTarget
	Revision, Status       string
	Open, Closed, Outdated int
}

type cardSummary struct {
	Link   cardLink
	Result string
	Issues []issueResult
}

type summaryPreview struct {
	Title, Status, Text, Revision string
	Confirmed                     bool
}

type summaryScreen struct {
	teamUI
	chat  *inlineDialog
	draft cardSummary
}

func (chat *inlineDialog) summary(feed *keyFeed, console streams) error {
	ui := summaryScreen{teamUI: teamUI{root: chat.root, feed: feed, console: console}, chat: chat}
	if err := ui.restore(); err != nil {
		return err
	}
	return ui.menu()
}

func (s *summaryScreen) path() (string, error) {
	path, err := s.chat.path()
	return path + "-summary-" + digestPrompt(s.chat.record.Card.Binding) + ".json", err
}

func (s *summaryScreen) restore() error {
	path, err := s.path()
	if err != nil {
		return err
	}
	link := s.chat.record.Card
	if !cardPattern.MatchString(link.ID) || len(link.Binding) != 64 {
		return errors.New("сначала прикрепите карточку")
	}
	s.draft = cardSummary{Link: link}
	data, err := readRegular(path, 65536, true)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil || json.Unmarshal(data, &s.draft) != nil || s.draft.Link != link || len(s.draft.Issues) > 32 {
		return errors.New("проверьте черновик сводки")
	}
	return nil
}

func (s *summaryScreen) save(next cardSummary) error {
	path, err := s.path()
	if err != nil {
		return err
	}
	data, err := json.Marshal(next)
	if err != nil || len(data) >= 65536 || len(next.Issues) > 32 {
		return errors.New("предел сводки 32 запроса и 64 КиБ")
	}
	tmp, err := (orchestratorStore{dir: filepath.Dir(path)}).writeTemporary(".summary-*", data)
	if err != nil {
		return err
	}
	defer os.Remove(tmp)
	if err = os.Rename(tmp, path); err != nil {
		return err
	}
	s.draft = next
	return nil
}

func (s *summaryScreen) issue(target reviewTarget) (issueResult, error) {
	screen := forgeScreen{teamUI: s.teamUI, chat: s.chat, target: target}
	view, err := screen.read()
	if err != nil {
		return issueResult{}, err
	}
	if view.Partial {
		return issueResult{}, errors.New("не все обсуждения доступны, проверьте запрос")
	}
	row := issueResult{Target: target, Revision: view.Revision, Status: view.status()}
	for _, e := range view.Entries {
		switch {
		case e.Closed:
			row.Closed++
		case e.Outdated:
			row.Outdated++
		default:
			row.Open++
		}
	}
	return row, nil
}

func (s *summaryScreen) add() error {
	screen := forgeScreen{teamUI: s.teamUI, chat: s.chat}
	if err := screen.selectReview(); err != nil {
		return err
	}
	row, err := s.issue(screen.target)
	if err != nil {
		return err
	}
	next := s.draft
	next.Issues = append([]issueResult{}, s.draft.Issues...)
	for i, other := range next.Issues {
		if other.Target == screen.target {
			next.Issues[i] = row
			return s.save(next)
		}
	}
	next.Issues = append(next.Issues, row)
	return s.save(next)
}

func (s *summaryScreen) check() error {
	if _, err := s.path(); err != nil || s.chat.record.Card != s.draft.Link {
		return errors.New("привязка изменилась")
	}
	for _, row := range s.draft.Issues {
		fresh, err := s.issue(row.Target)
		if err != nil || fresh != row {
			return errors.New("обсуждения или права изменились. Обновите " + row.Target.Project + " и проверьте сводку")
		}
	}
	return nil
}

func (draft cardSummary) text() string {
	rows := []string{draft.Result}
	for _, r := range draft.Issues {
		rows = append(rows, fmt.Sprintf("%s · %s · %s · открыто %d, закрыто %d, устарело %d", r.Target.Project, r.Target.Ref, r.Status, r.Open, r.Closed, r.Outdated))
	}
	return strings.Join(rows, "\n")
}

func (s *summaryScreen) request(action, revision string) (summaryPreview, error) {
	var view summaryPreview
	if err := s.check(); err != nil {
		return view, err
	}
	data, err := json.Marshal(map[string]string{"alias": s.draft.Link.ID, "binding": s.draft.Link.Binding, "message": s.draft.text(), "revision": revision})
	if err != nil {
		return view, err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 36*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "python3", "-E", "-s", "-B", "-m", "v2.host.tracker_comment", action)
	cmd.Dir = s.root
	cmd.Stdin = strings.NewReader(string(data))
	out, err := cmd.Output()
	if err != nil {
		if exit, ok := err.(*exec.ExitError); ok && exit.ExitCode() == 1 && len(exit.Stderr) > 0 {
			return view, errors.New(plainText(lastLine(exit.Stderr)))
		}
		return view, errors.New("результат неизвестен. Проверьте карточку Kaiten")
	}
	if json.Unmarshal(out, &view) != nil {
		return view, errors.New("ответ не прошёл проверку")
	}
	return view, nil
}

func (s *summaryScreen) submit() error {
	if s.draft.Result == "" {
		return errors.New("введите итог работы")
	}
	view, err := s.request("preview", "")
	if err != nil {
		return err
	}
	if len(view.Revision) != 64 || view.Text == "" {
		return errors.New("нет проверенной сводки")
	}
	rows := []string{s.draft.Link.ID + " · " + plainText(view.Title) + " · " + plainText(view.Status), "Внешний комментарий без изменения статуса"}
	rows = append(rows, displayText(view.Text)...)
	if err = s.confirm("Добавить комментарий в Kaiten?", rows); err != nil {
		return err
	}
	result, err := s.request("publish", view.Revision)
	if err != nil {
		return err
	}
	if !result.Confirmed {
		return errors.New("проверьте результат у провайдера")
	}
	s.chat.notice = "Сводка отправлена в Kaiten"
	return nil
}

func (s *summaryScreen) menu() error {
	for {
		labels := []string{"Итог работы · " + s.draft.Result, "Добавить или обновить PR или MR", "Проверить и отправить"}
		for _, i := range s.draft.Issues {
			labels = append(labels, "Удалить · "+i.Target.Project+" · "+i.Target.Ref+" · №"+i.Target.Number)
		}
		choice, err := s.pick("Сводка Kaiten · "+s.draft.Link.ID, labels)
		if err != nil {
			return err
		}
		next := s.draft
		switch choice {
		case 0:
			next.Result, err = s.input("Итог работы", "В комментарий попадёт только проверенный текст и выбранные статусы", next.Result)
			if err == nil {
				if next.Result == "" || len(next.Result) > 4096 || privateReviewData.MatchString(next.Result) {
					return errors.New("проверьте итог, предел 4 КиБ")
				}
				err = s.save(next)
			}
		case 1:
			err = s.add()
		case 2:
			return s.submit()
		default:
			i := choice - 3
			next.Issues = append(append([]issueResult(nil), next.Issues[:i]...), next.Issues[i+1:]...)
			err = s.save(next)
		}
		if err != nil && err != errCanceled {
			return err
		}
	}
}
