package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"time"
)

var snapshotAlias = regexp.MustCompile("^snap-[0-9a-f]{16}$")
var cleanCommit = regexp.MustCompile("^[0-9a-f]{40}$")

type mirrorProject struct {
	Project, Base string
	Branches      []string
}
type mirrorView struct {
	Projects        []mirrorProject
	Snapshots       []string
	Revision, Alias string
	Refs            map[string]string
}

type handoffMenu struct {
	teamUI
	guest   *inlineDialog
	forward func(string) error
}

func (m handoffMenu) request(mode string, params map[string]any) (mirrorView, error) {
	var view mirrorView
	if _, err := m.guest.path(); err != nil {
		return view, err
	}
	data, err := json.Marshal(params)
	if err != nil {
		return view, err
	}
	call := gitProjectsCall{m.root, m.guest.guest, 2 * time.Minute}
	output, err := call.manage(context.Background(), "vm-chat-snapshot", []string{mode}, nil, data, nil)
	if err != nil {
		return view, err
	}
	if json.Unmarshal(output, &view) != nil {
		return view, errors.New("не удалось прочитать ответ зеркала")
	}
	return view, nil
}

func (m handoffMenu) open() error {
	choices := []string{"Передать проверенные ветки в чат", "Снять снимок с выдачи", "Состояние локального обмена"}
	i, err := m.pick("Git · "+m.guest.guest+" · "+shortID(m.guest.id), choices)
	if err != nil {
		return err
	}
	if i == 2 {
		return m.service()
	}
	if i == 1 {
		return m.drop()
	}
	vms, err := loadVMs(stateRoot(m.root))
	if err != nil {
		return err
	}
	var sources []string
	for _, vm := range vms {
		if gitProjectsEnabled(vm.Dir) {
			sources = append(sources, vm.Name)
		}
	}
	if len(sources) == 0 {
		return errors.New("Esc до списка ВМ · /settings · Git-шлюз · подключите проект")
	}
	i, err = m.pick("Источник · зеркала на хосте", sources)
	if err != nil {
		return err
	}
	return m.transfer(sources[i])
}

func (m handoffMenu) service() error {
	call := gitProjectsCall{m.root, m.guest.guest, time.Minute}
	status, err := call.manage(context.Background(), "vm-chat-snapshot", []string{"status"}, nil, nil, nil)
	if err != nil {
		return err
	}
	return m.pages("Локальный обмен · "+m.guest.guest, displayText(string(status)), false)
}

func (m handoffMenu) drop() error {
	view, err := m.request("list", map[string]any{})
	if err != nil {
		return err
	}
	if len(view.Snapshots) == 0 {
		return errors.New("у этой ВМ нет снимков")
	}
	i, err := m.pick("Снять снимок · "+m.guest.guest, view.Snapshots)
	if err != nil {
		return err
	}
	alias := view.Snapshots[i]
	if err = m.confirm("Снять "+alias+"?", []string{"Получение и обмен закроются для всей ВМ. Клоны внутри неё сохранятся."}); err != nil {
		return err
	}
	_, err = m.request("drop", map[string]any{"alias": alias})
	if err == nil {
		m.guest.notice = "Снимок снят с выдачи"
	}
	return err
}

func (m handoffMenu) branches(p mirrorProject) ([]string, error) {
	var selected []string
	for {
		choices := []string{"Продолжить · база " + p.Base + " и выбранные ветки"}
		for _, ref := range p.Branches {
			mark := "[ ] "
			if slices.Contains(selected, ref) {
				mark = "[x] "
			}
			choices = append(choices, mark+ref)
		}
		i, err := m.pick("Ветки · Enter меняет выбор", choices)
		if err != nil {
			return nil, err
		}
		if i == 0 {
			slices.Sort(selected)
			return append([]string{}, selected...), nil
		}
		name := p.Branches[i-1]
		if k := slices.Index(selected, name); k >= 0 {
			selected = slices.Delete(selected, k, k+1)
		} else {
			selected = append(selected, name)
		}
	}
}

func (m handoffMenu) transfer(source string) error {
	if m.guest.record.Turn != "" || m.guest.blocked != "" || m.guest.view.input.text() != "" {
		return errors.New("у получателя есть активный ход, ограничение или черновик")
	}
	req := map[string]any{"source": source}
	catalog, err := m.request("list", req)
	if err != nil {
		return err
	}
	var labels []string
	for _, project := range catalog.Projects {
		label := project.Project + " · " + project.Base
		for _, ref := range project.Branches {
			if strings.HasPrefix(ref, "handoff/") {
				label += " · " + ref
			}
		}
		labels = append(labels, label)
	}
	if len(labels) == 0 {
		return errors.New("нет проверенных веток · синхронизируйте зеркала в /settings")
	}
	i, err := m.pick("Проект или снимок · "+source, labels)
	if err != nil {
		return err
	}
	project := catalog.Projects[i]
	branches, err := m.branches(project)
	if err != nil {
		return err
	}
	req["project"], req["branches"] = project.Project, branches
	view, err := m.request("preview", req)
	if err != nil {
		return err
	}
	if len(view.Refs) != len(branches)+1 || view.Revision == "" {
		return errors.New("неполный снимок")
	}
	rows := []string{"Источник · " + source + " · " + project.Project, "Получатель · " + m.guest.guest + " · " + shortID(m.guest.id)}
	for i, branch := range append([]string{project.Base}, branches...) {
		ref := "main"
		if i > 0 {
			ref = fmt.Sprintf("read-%02d", i)
		}
		if !cleanCommit.MatchString(view.Refs[ref]) {
			return errors.New("не подтверждена версия ветки")
		}
		rows = append(rows, clean(branch)+" = "+ref+" · "+view.Refs[ref][:12])
	}
	rows = append(rows, "Снимок доступен всем процессам ВМ. Токен и исходные имена останутся на хосте.",
		"Если обработчик Git выключен, запустится только локальный обмен. Первое подключение зеркал может прервать сеть ВМ.")
	if err = m.confirm("Разместить снимок в локальном зеркале?", rows); err != nil {
		return err
	}
	req["revision"] = view.Revision
	fmt.Fprint(m.console.output, clearFrame, "Копируются проверенные коммиты")
	sent, err := m.request("share", req)
	if err != nil {
		return err
	}
	if !snapshotAlias.MatchString(sent.Alias) || !maps.Equal(sent.Refs, view.Refs) {
		return errors.New("проверьте опубликованный снимок")
	}
	if _, err = m.request("connect", map[string]any{}); err != nil {
		return fmt.Errorf("%s размещён · %w", sent.Alias, err)
	}
	return m.deliver(sent)
}

func (m handoffMenu) deliver(sent mirrorView) error {
	chat := m.guest
	if chat.record.Turn != "" || chat.blocked != "" || chat.view.input.text() != "" {
		return fmt.Errorf("%s доступен · для отправки освободите чат и сохраните черновик", sent.Alias)
	}
	lines := []string{"Открой локальный снимок командой atrice workspace " + sent.Alias + ". Проверь origin и вершины веток."}
	names := make([]string, 0, len(sent.Refs))
	for name := range sent.Refs {
		names = append(names, name)
	}
	slices.Sort(names)
	for _, name := range names {
		lines = append(lines, name+" "+sent.Refs[name])
	}
	lines = append(lines, "Сохрани имеющиеся правки. Работай от указанной версии в отдельной рабочей копии. Пока только проверь доступность.",
		"Для обмена готовыми коммитами только по поручению используй в этом снимке git push origin HEAD:handoff/<ветка>, где <ветка> совпадает с исходной веткой снимка. Не публикуй в основной Git.")
	if err := m.confirm("Передать агенту · "+chat.guest+" · "+shortID(chat.id), lines); err != nil {
		if errors.Is(err, errCanceled) {
			return fmt.Errorf("%s размещён · сообщение отменено · снять через /git", sent.Alias)
		}
		return err
	}
	prompt := strings.Join(lines, "\n")
	if m.forward != nil {
		return m.forward(prompt)
	}
	if err := chat.updateInput(chat.view.input.replace(prompt)); err != nil {
		return err
	}
	return chat.send()
}

func (s *roomScreen) handoff() error {
	recipients, err := s.recipients(false)
	if err != nil {
		return err
	}
	target := s.room.Members[recipients[0]]
	if target.Pending != nil {
		return errors.New("сначала проверьте ответ участника")
	}
	guest, release, err := s.target(target)
	if err != nil {
		return err
	}
	release()
	menu := handoffMenu{teamUI: s.teamUI, guest: guest, forward: func(prompt string) error {
		scope, err := s.scope(recipients)
		if err != nil {
			return err
		}
		if err = s.check(recipients); err != nil {
			return err
		}
		if err = s.room.Prepare(recipients, prompt, scope[recipients[0]]); err != nil {
			return err
		}
		if err = s.save(); err != nil {
			return err
		}
		if err = s.dispatch(recipients, "send"); err != nil {
			return err
		}
		return s.timeline()
	}}
	return menu.transfer(s.chat.guest)
}

func sharedScope(dir string) (string, error) {
	data, err := readRegular(filepath.Join(dir, "git-host-public", "projects.json"), 1<<20, false)
	if err != nil {
		return "", errors.New("не удалось проверить общий каталог Git")
	}
	var manifest struct {
		Version  int
		Projects map[string]json.RawMessage
	}
	if json.Unmarshal(data, &manifest) != nil || manifest.Version != 1 || manifest.Projects == nil {
		return "", errors.New("не удалось проверить общий каталог Git")
	}
	return "shared-" + digestPrompt(dir+"\n"+string(data)), nil
}

func textPlan(rights string) bool { return rights == "empty" || strings.HasPrefix(rights, "shared-") }
