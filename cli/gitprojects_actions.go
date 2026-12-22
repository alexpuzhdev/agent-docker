package main

import (
	"context"
	"fmt"
	"strings"
	"time"
)

const keyGitProjects rune = 16 // Ctrl+P

func (screen gitProjectsScreen) actions(feed *keyFeed, view gitProjectsView) (string, error) {
	items := []choiceItem{{"Добавить проект", "GitHub или GitLab", "add"}}
	if len(view.list.Projects) > 0 {
		items = append(items,
			choiceItem{"Изменить проект", "ветки, профиль и замена токена", "edit"},
			choiceItem{"Удалить проект", "снять с выдачи и убрать локальную копию", "remove"},
			choiceItem{"Синхронизировать", "обновить все проекты и включить выдачу", "sync"},
			choiceItem{"Подключить зеркала", "перезапустить только шлюз ВМ", "activate"},
			choiceItem{"Запустить в фоне", "обновлять зеркала и принимать push", "background"},
			choiceItem{"Остановить фон", "остановить обновление и обработчик push", "background-stop"},
			choiceItem{"Отключить выдачу", "закрыть доступ ко всем проектам ВМ", "disable"},
			choiceItem{"Заменить фрагмент", "скрыть текст во всей истории одного проекта", "replace"})
	} else if view.vm.Git != nil {
		items = append(items, choiceItem{"Перенести прежнее зеркало", "сохранить адрес project.git и историю", "migrate"})
	}
	console := screen.launcher.console
	index, err := (choiceScreen{title: view.title(), items: items}).choose(feed, console)
	if err != nil || index < 0 {
		return "", err
	}
	action := items[index]
	var project gitProject
	if action.target == "edit" || action.target == "remove" || action.target == "replace" {
		var choices []choiceItem
		for _, p := range view.list.Projects {
			choices = append(choices, choiceItem{clean(p.Alias), clean(p.Repository), p.Alias})
		}
		selected, err := (choiceScreen{title: action.label, items: choices}).choose(feed, console)
		if err != nil || selected < 0 {
			return "", err
		}
		project = view.list.Projects[selected]
	}
	if action.target == "edit" || action.target == "add" {
		return screen.edit(feed, project)
	}
	if action.target == "replace" {
		return screen.replace(feed, project.Alias)
	}
	title := action.label + " " + project.Alias
	if ok, err := screen.confirm(feed, title, []string{action.detail}); !ok || err != nil {
		return "", err
	}
	call := screen.call
	call.limit = 30 * time.Minute
	return screen.execute(feed, title, func(ctx context.Context) error {
		switch action.target {
		case "remove":
			return call.remove(ctx, project.Alias)
		case "sync":
			_, err := call.sync(ctx, "")
			return err
		case "migrate":
			_, err := call.manage(ctx, "vm-git-projects", []string{"migrate"}, nil, nil, nil)
			return err
		default:
			_, err := call.manage(ctx, "vm-git-host-"+action.target, nil, nil, nil, nil)
			return err
		}
	})
}

func (screen gitProjectsScreen) replace(feed *keyFeed, alias string) (string, error) {
	title := "Заменить фрагмент в " + clean(alias)
	before, err := screen.input(feed, title, "Исходный текст. Для изменения правила введите тот же фрагмент. Ввод скрыт.", "", true)
	if err == errCanceled {
		return "", nil
	}
	if err != nil {
		return "", err
	}
	after, err := screen.input(feed, title, "Нейтральный текст для гостя. Ввод скрыт.", "", true)
	if err == errCanceled {
		return "", nil
	}
	if err != nil {
		return "", err
	}
	if strings.TrimSpace(before) == "" || strings.TrimSpace(after) == "" || strings.Contains(after, before) {
		return "Нужны два непустых значения. Замена не должна содержать исходный фрагмент.", nil
	}
	header := []string{
		"Замена применяется ко всем текстовым файлам во всей выдаваемой истории.",
		"Выдача проекта остановится до синхронизации. Затем потребуется новый clone.",
	}
	if ok, err := screen.confirm(feed, title, header); err != nil || !ok {
		return "", err
	}
	return screen.execute(feed, "Синхронизируйте зеркала для применения фильтра.", func(ctx context.Context) error {
		return screen.call.replace(ctx, alias, before, after)
	})
}

func (screen gitProjectsScreen) confirm(feed *keyFeed, title string, header []string) (bool, error) {
	choices := choiceScreen{title: title, header: header, items: []choiceItem{
		{"Отмена", "оставить без изменений", "cancel"},
		{"Подтвердить", "применить к " + screen.call.vm, "apply"},
	}}
	index, err := choices.choose(feed, screen.launcher.console)
	return index == 1, err
}

func (screen gitProjectsScreen) execute(feed *keyFeed, title string, work func(context.Context) error) (string, error) {
	err := runActivity(feed, screen.launcher.console.output, func(line string) string {
		return clearFrame + colors.accent(title) + "\r\n\r\n" + line
	}, false, []string{"выполняется операция Git"}, work)
	if err != nil {
		return err.Error(), nil
	}
	return "Изменения применены. " + title, nil
}

func (screen gitProjectsScreen) input(feed *keyFeed, label, hint, initial string, hidden bool) (string, error) {
	state := line{}.replace(initial)
	defer func() { clear(state.runes) }()
	for {
		_, width := terminalSize()
		fmt.Fprint(screen.launcher.console.output, clearFrame, colors.accent("Git / "+label), "\r\n\r\n",
			strings.Join(wrapText([]string{hint}, width), "\r\n"), "\r\n\r\n",
			fieldText(state, max(width-2, 1), hidden, true), "\r\n\r\n", colors.muted("Enter продолжить   Esc отменить"))
		key := feed.next()
		if key.err != nil {
			return "", key.err
		}
		if cancelKey(key.key) {
			return "", errCanceled
		}
		var event lineEvent
		state, event = state.apply(key.data)
		if event == eventSubmit {
			return state.text(), nil
		}
	}
}

func splitBranches(text string) []string {
	names := strings.FieldsFunc(text, func(r rune) bool { return r == ',' || r == ' ' })
	return append([]string{}, names...)
}

func (screen gitProjectsScreen) edit(feed *keyFeed, p gitProject) (string, error) {
	old := p.Alias
	if p.Provider == "github" {
		p.Origin = ""
	}
	if p.Provider == "" {
		p.Provider = "github"
	}
	if p.BaseBranch == "" {
		p.BaseBranch = "main"
	}
	var read, write string
	if p.Rules != nil {
		read = strings.Join(p.Rules.Read, ", ")
		write = strings.Join(p.Rules.Write, ", ")
	} else if old != "" {
		var names []string
		for _, name := range p.ReadBranches {
			names = append(names, name)
		}
		read = strings.Join(names, ", ")
		write = p.WriteBranch
	}
	var token string
	fields := []struct {
		label, hint string
		value       *string
	}{
		{"Алиас", "Короткое имя для гостя, например api. Без названия репозитория.", &p.Alias},
		{"Провайдер", "github или gitlab", &p.Provider},
		{"Сервер", "Адрес GitLab с https и без имени репозитория.", &p.Origin},
		{"Репозиторий", "Владелец и имя через / без суффикса .git", &p.Repository},
		{"Профиль", "Имя общего профиля этой ВМ или пустая строка для личного токена проекта.", &p.Profile},
		{"Базовая ветка", "Ветка после clone. Доступна только для чтения.", &p.BaseBranch},
		{"Дополнительное чтение", "Имена и маски через запятую, например test, release/*", &read},
		{"Запись", "Имена и маски через запятую, например feat/*, fix/*. Пусто для режима чтения.", &write},
		{"Токен", "Ввод скрыт. Оставьте пустым для сохранения токена или подключения к существующему профилю.", &token},
	}
	for _, field := range fields {
		if field.value == &p.Origin && p.Provider == "github" {
			p.Origin = ""
			continue
		}
		value, err := screen.input(feed, field.label, field.hint, *field.value, field.value == &token)
		if err == errCanceled {
			return "", nil
		}
		if err != nil {
			return "", err
		}
		*field.value = strings.TrimSpace(value)
	}
	if p.Provider == "gitlab" && p.Origin == "" {
		return "Для GitLab укажите адрес сервера.", nil
	}
	if p.Alias == "" || p.Repository == "" || p.BaseBranch == "" {
		return "Нужны алиас, репозиторий и база.", nil
	}
	if len(token) > 512 {
		return "Слишком длинный токен.", nil
	}
	rules := branchRules{Read: splitBranches(read), Write: splitBranches(write)}
	writable := len(rules.Write) > 0
	req := gitProjectRequest{
		Alias: p.Alias, Provider: p.Provider, Origin: p.Origin, Repository: p.Repository,
		Profile: &p.Profile, BaseBranch: p.BaseBranch, Rules: &rules, Write: &writable,
	}
	title := "Сохранить проект " + clean(p.Alias)
	header := []string{
		clean(p.Provider + " " + p.Origin + " " + p.Repository),
		clean("База " + p.BaseBranch + "   Профиль " + p.Profile),
		clean("Чтение " + read), clean("Запись " + write),
	}
	if p.Rules == nil && old != "" {
		header = append(header, "Имена веток заменят прежние алиасы. Потребуется новый clone.")
	}
	if p.Profile != "" && token != "" {
		header = append(header, "Токен изменится для всех проектов профиля.")
	}
	if ok, err := screen.confirm(feed, title, header); err != nil || !ok {
		return "", err
	}
	return screen.execute(feed, "Синхронизируйте зеркала после изменения настроек.", func(ctx context.Context) error {
		if old == "" {
			return screen.call.add(ctx, req, token)
		}
		var secret *string
		if token != "" {
			secret = &token
		}
		return screen.call.update(ctx, old, req, secret)
	})
}
