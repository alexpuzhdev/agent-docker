package main

import (
	"agent-docker/internal/dialog"
	"context"
	"encoding/json"
	"errors"
	"io"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"
)

type consoleTeam struct {
	screen  *roomScreen
	editor  *inlineDialog
	targets []int
	job     <-chan teamResult
	next    time.Time
}

type teamResult struct {
	worker roomScreen
	err    error
}

// Черновик привязан к отправителю и точному набору адресов. Новый участник
// не должен получить текст, набранный до его присоединения.
func (t *consoleTeam) selectTargets(indices []int) error {
	s := t.screen
	addrs := []dialog.Address{s.chat.address()}
	for _, i := range indices {
		addrs = append(addrs, s.room.Members[i].Address)
	}
	encoded, err := json.Marshal(addrs)
	if err != nil {
		return err
	}
	path := filepath.Join(s.store.dir, ".draft-"+digestPrompt(s.room.ID+string(encoded)))
	data, err := readRegular(path, draftLimit+1, true)
	if err != nil && !os.IsNotExist(err) {
		return err
	}
	if len(data) > draftLimit || draftText(string(data)) != string(data) {
		return errors.New("повреждён черновик задачи")
	}
	e := &inlineDialog{}
	e.view.input = line{}.replace(string(data))
	e.editSave = func(text string) error {
		if _, err := s.chat.path(); err != nil {
			return err
		}
		if len(text) > draftLimit {
			return errors.New("предел черновика 16 КиБ")
		}
		tmp, err := s.store.writeTemporary(".compose-*", []byte(text))
		if err != nil {
			return err
		}
		defer os.Remove(tmp)
		return os.Rename(tmp, path)
	}
	t.editor, t.targets = e, indices
	return nil
}

func (t *consoleTeam) busy() bool { return t.job != nil }

func (d *consoleDesk) teamAction(cmd string) error {
	if d.team != nil && d.team.busy() {
		return errors.New("выполняется запрос команды")
	}
	if cmd == "/private" {
		d.team = nil
		d.chat.notice = ""
		d.chat.scroll = 0
		return nil
	}
	if cmd == "/team" && d.team != nil {
		i, err := d.pick("Команда · "+plainText(d.team.screen.room.Title), []string{"Выбрать адресата", "Добавить участника", "План и решения", "Действия задачи", "Другая задача", "Личный чат"})
		if err != nil {
			return err
		}
		cmd = []string{"/to", "/add", "/mode", "/actions", "/team", "/private"}[i]
		if cmd == "/private" {
			return d.teamAction(cmd)
		}
	}
	if cmd == "/team" {
		if d.exchange.answer != nil {
			return errors.New("дождитесь подтверждения хода")
		}
		if err := d.store.ensureDir(); err != nil {
			return err
		}
		s := &roomScreen{teamUI: d.teamUI, chat: d.chat}
		if err := s.selectRoom(); err != nil {
			return err
		}
		t := &consoleTeam{screen: s}
		if err := t.selectTargets([]int{s.room.Find(d.chat.address())}); err != nil {
			return err
		}
		d.team = t
		d.chat.scroll, d.chat.help, d.chat.notice = 0, false, ""
		return nil
	}
	t := d.team
	if t == nil {
		return errors.New("сначала выберите задачу · /team")
	}
	s := t.screen
	switch cmd {
	case "/to":
		indices, err := s.recipients(true)
		if err != nil {
			return err
		}
		return t.selectTargets(indices)
	case "/add":
		return t.add()
	case "/mode":
		return s.planMenu()
	case "/actions":
		return s.menu()
	case "/stop":
		return s.control()
	case "/retry":
		return t.refresh()
	}
	if len(t.targets) != 1 {
		return errors.New("выберите одного участника · /to")
	}
	guest, release, err := s.target(s.room.Members[t.targets[0]])
	if err != nil {
		return err
	}
	defer release()
	err = guest.runTool(cmd, "", d.feed, d.console)
	if guest != d.chat && guest.notice != "" {
		d.chat.notice = guest.notice
	}
	return err
}

func (t *consoleTeam) add() error {
	s := t.screen
	vms, err := loadVMs(stateRoot(s.root))
	if err != nil {
		return err
	}
	i, err := s.pick("ВМ для нового чата · существующий чат подключается через /team", vmNames(vms))
	if err != nil {
		return err
	}
	vm := vms[i]
	info, err := os.Lstat(vm.Dir)
	if err != nil || !info.IsDir() {
		return errors.New("экземпляр ВМ изменился")
	}
	id, err := newConversationID()
	if err != nil {
		return err
	}
	c := inlineDialog{dialogDraft: dialogDraft{vm.Dir, info, id}, root: s.root, guest: vm.Name}
	role, err := s.input("Роль в задаче", "Например, тесты", "")
	if err != nil {
		return err
	}
	if len(role) > 120 {
		return errors.New("слишком длинная роль")
	}
	member := dialog.Member{Address: c.address(), Role: role, Fresh: true}
	if err = s.confirm("Добавить новый чат?", []string{s.room.Title, role + " · " + vm.Name + " · " + id}); err != nil {
		return err
	}
	_, release, err := s.target(member)
	if err != nil {
		return err
	}
	defer release()
	before := s.room
	if err = s.room.Join(member); err != nil {
		return err
	}
	if err = s.save(); err != nil {
		s.room = before
		return err
	}
	return t.selectTargets([]int{len(s.room.Members) - 1})
}

func (t *consoleTeam) reload() error {
	s := t.screen
	data, err := readRegular(filepath.Join(s.store.dir, s.room.ID+".json"), roomSize, true)
	if err != nil {
		return err
	}
	revision := digestPrompt(string(data))
	if s.revision == revision {
		return nil
	}
	var next dialog.Room
	if json.Unmarshal(data, &next) != nil || next.ID != s.room.ID || len(next.Members) < len(s.room.Members) {
		return errors.New("изменился состав задачи · откройте /team заново")
	}
	for i, m := range s.room.Members {
		if m.Address != next.Members[i].Address {
			return errors.New("изменился адрес участника · откройте /team заново")
		}
	}
	s.room, s.revision = next, revision
	return nil
}

func (t *consoleTeam) refresh() error {
	if t.busy() {
		return nil
	}
	t.next = time.Now().Add(2 * time.Second)
	if err := t.reload(); err != nil {
		return err
	}
	var indices []int
	for i, m := range t.screen.room.Members {
		if p := m.Pending; p != nil && p.State != "permission" && p.State != "missing" {
			indices = append(indices, i)
		}
	}
	if len(indices) == 0 {
		return nil
	}
	return t.launch(indices, "status")
}

// Копия исключает доступ фонового запроса к редактору, клавиатуре и
// терминалу. На экран результат попадает только в основном цикле.
func (t *consoleTeam) launch(indices []int, action string) error {
	s := t.screen
	data, err := json.Marshal(s.room)
	if err != nil {
		return err
	}
	c := *s.chat
	c.messages = slices.Clone(c.messages)
	worker := roomScreen{teamUI: teamUI{root: s.root, store: s.store, console: streams{output: io.Discard}}, chat: &c, revision: s.revision}
	if err = json.Unmarshal(data, &worker.room); err != nil {
		return err
	}
	job := make(chan teamResult, 1)
	t.job = job
	go func() {
		err := worker.dispatch(indices, action)
		job <- teamResult{worker, err}
	}()
	return nil
}

func (t *consoleTeam) tick(d *consoleDesk) error {
	if !t.busy() {
		if time.Now().After(t.next) {
			return t.refresh()
		}
		return nil
	}
	select {
	case result := <-t.job:
		t.job = nil
		t.next = time.Now().Add(time.Second)
		s := t.screen
		if _, err := s.chat.path(); err != nil {
			return err
		}
		w := result.worker
		d.chat.record, d.chat.fresh, d.chat.messages, d.chat.reply = w.chat.record, w.chat.fresh, w.chat.messages, w.chat.reply
		d.chat.notice = ""
		if result.err != nil {
			return result.err
		}
		s.room, s.revision = w.room, w.revision
	default:
	}
	return nil
}

func (t *consoleTeam) send() error {
	if t.busy() {
		return errors.New("дождитесь ответа команды")
	}
	s := t.screen
	indices := t.targets
	text := t.editor.view.input.text()
	scope, err := s.scope(indices)
	if err != nil {
		return err
	}
	rows := []string{"Будет передан только этот текст"}
	for _, i := range indices {
		rows = append(rows, s.label(i))
	}
	if err = s.confirm("Отправить участникам?", append(rows, displayText(text)...)); err != nil {
		return err
	}
	if len(indices) > 1 {
		err = runActivity(s.feed, s.console.output, func(line string) string { return line + " · Esc отменить" }, true, []string{"проверяю доступность участников"}, func(ctx context.Context) error { return s.checkContext(ctx, indices) })
	} else {
		err = s.check(indices)
	}
	if err != nil {
		return err
	}
	current, err := s.scope(indices)
	if err != nil || !maps.Equal(current, scope) {
		return errors.New("права участников изменились")
	}
	before := s.room
	s.room.Members = slices.Clone(before.Members)
	if err = s.room.Prepare(indices, text, scope[indices[0]]); err != nil {
		return err
	}
	for _, i := range indices {
		s.room.Members[i].Pending.Scope = scope[i]
	}
	if err = s.save(); err != nil {
		s.room = before
		return err
	}
	if err = t.editor.updateInput(t.editor.view.input.remember(text)); err != nil {
		return err
	}
	return t.launch(indices, "send")
}

func (t *consoleTeam) labels() (string, string, string, string) {
	s := t.screen
	mode := "Общая задача"
	if s.room.Plan != nil {
		mode = plainText(s.room.Plan.Mode)
	}
	var pending []string
	for _, m := range s.room.Members {
		if m.Pending == nil {
			continue
		}
		label := plainText(m.Role)
		switch m.Pending.State {
		case "permission":
			label += " ждёт решения · Ctrl+P"
		case "missing":
			label += " · ход не найден · /actions"
		case "unknown", "refused":
			label += " · нет подтверждения"
		case "prepared":
			label += " · отправка"
		default:
			label += " отвечает"
		}
		pending = append(pending, label)
	}
	member := s.room.Members[t.targets[0]]
	to := plainText(member.Role) + " · " + clean(member.VM)
	if len(t.targets) > 1 {
		to = "Все участники"
		if len(t.targets) != len(s.room.Members) {
			to = "Прежний состав · /to для смены"
		}
	}
	return plainText(s.room.Title), mode, strings.Join(pending, "    "), to
}

func (t *consoleTeam) rows(w, limit int) []string {
	r := t.screen.room
	var chunks [][]string
	for i := len(r.Entries) - 1; i >= 0 && limit > 0; i-- {
		event := r.Entries[i]
		if event.Member < 0 || event.Member >= len(r.Members) {
			continue
		}
		m := r.Members[event.Member]
		label := plainText(m.Role)
		role := "assistant"
		switch event.State {
		case "user":
			role = "user"
			label = "Вы · " + label
		case "done":
		case "failed":
			label += " · ошибка"
		case "cancelled":
			label += " · прервано"
		default:
			if m.Pending == nil || m.Pending.Turn != event.Turn || m.Pending.State != event.State || event.Text == "" {
				continue
			}
			role = "atrice"
		}
		text := label
		if event.Text != "" {
			text += "\n" + event.Text
		}
		rows := chatRows(chatEntry{role: role, text: text}, w, false)
		chunks = append(chunks, rows)
		limit -= len(rows)
	}
	var out []string
	for i := len(chunks) - 1; i >= 0; i-- {
		out = append(out, chunks[i]...)
	}
	return out
}
