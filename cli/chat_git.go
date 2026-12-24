package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

type chatGitProject struct {
	gitProject
	Assigned, Task  string
	Refs            map[string]string
	Read, WriteRefs []string
	Active          bool
}
type chatGitReply struct {
	Dedicated                                           bool
	Projects                                            []chatGitProject
	Assigned, Revision, Repository, Profile, Task, Base string
	Refs                                                map[string]string
	WriteRefs                                           []string
}

type chatGitMenu struct {
	ui    teamUI
	call  gitProjectsCall
	owner string
}

func (menu chatGitMenu) run(action string, request map[string]any) (chatGitReply, error) {
	var reply chatGitReply
	data, err := json.Marshal(request)
	if err != nil {
		return reply, err
	}
	out, err := menu.call.manage(context.Background(), "vm-chat-git", []string{action, menu.owner}, nil, data, nil)
	if err != nil {
		return reply, err
	}
	if json.Unmarshal(out, &reply) != nil {
		return reply, errors.New("ответ Git не читается")
	}
	return reply, nil
}

func (menu chatGitMenu) title() string {
	return "Git · " + menu.call.vm + " · " + shortID(menu.owner)
}

func (menu chatGitMenu) open(offline bool) (string, error) {
	state, err := menu.run("list", nil)
	if err != nil {
		return "", err
	}
	if !state.Dedicated {
		if offline {
			return "", errors.New("у ВМ нет назначений из чата")
		}
		if err := menu.ui.confirm(menu.title(), []string{"Выделить ВМ этому чату? Требуется новая ВМ без проектов, копий Git и других сессий.", "Все процессы внутри ВМ смогут читать выданные файлы. Другим участникам нужны отдельные ВМ.", "В /settings сохраняются профили, выдача веток только через /git."}); err != nil {
			return "", err
		}
		if _, err = menu.run("initialize", nil); err != nil {
			return "", err
		}
		return "ВМ закреплена. Добавьте профиль в /settings · Git-шлюз · Проекты.", nil
	}
	var projects []chatGitProject
	var labels []string
	for _, project := range state.Projects {
		if offline && project.Assigned == "" {
			continue
		}
		status := "нет доступа"
		if project.Assigned != "" {
			status = project.Assigned + " · требуется проверка"
		}
		if project.Served && project.Active {
			status = project.Assigned + " · доступен"
		}
		projects = append(projects, project)
		labels = append(labels, project.Alias+" · "+project.Repository+" · "+status)
	}
	if len(projects) == 0 {
		return "Проверьте профили в /settings · Git-шлюз · Проекты", nil
	}
	index, err := menu.ui.pick(menu.title(), labels)
	if err != nil {
		return "", err
	}
	project := projects[index]
	if offline {
		return menu.change(project, true)
	}
	actions := []string{"Выбрать ветки и рабочую копию"}
	if project.Assigned != "" {
		actions = append(actions, "Отозвать доступ", "Показать права и путь", "Проверить push", "Отклонить push")
	}
	action, err := menu.ui.pick(project.Alias+" · "+menu.title(), actions)
	if err != nil {
		return "", err
	}
	if action == 3 || action == 4 {
		return menu.review(project, action == 3)
	}
	if action == 2 {
		reply := chatGitReply{Assigned: project.Assigned, Profile: project.Profile, Repository: project.Repository, Base: project.BaseBranch, Refs: project.Refs, Task: project.Task, WriteRefs: project.WriteRefs}
		return "", menu.ui.pages(labels[index], reply.summary(), false)
	}
	return menu.change(project, action == 1)
}

func (reply chatGitReply) summary() []string {
	rows := []string{"Проект " + clean(reply.Repository) + " · профиль " + clean(reply.Profile), "База " + clean(reply.Base) + " · только чтение"}
	if reply.Assigned == "" {
		return append(rows, "Новые операции будут закрыты. Копии в госте останутся.")
	}
	var refs []string
	for source, alias := range reply.Refs {
		rule := "чтение"
		for _, writable := range reply.WriteRefs {
			if writable == source {
				rule = "чтение и push с проверкой на хосте"
			}
		}
		refs = append(refs, clean(source)+" = "+clean(alias)+" · "+rule)
	}
	sort.Strings(refs)
	rows = append(rows, refs...)
	path := "~/projects/" + reply.Assigned
	if reply.Task != "" {
		path = "~/tasks/" + reply.Refs[reply.Task] + "/" + reply.Assigned
	}
	return append(rows, "В госте выполните atrice workspace "+clean(reply.Assigned), clean(path), "Прежние копии не удаляются. Для изоляции от них нужна чистая ВМ.")
}

func (menu chatGitMenu) change(project chatGitProject, revoke bool) (string, error) {
	request := map[string]any{"project": project.Alias}
	preview, apply := "remove", "revoke"
	if !revoke {
		preview, apply = "preview", "apply"
		allowed := gitProjectBranches(project.gitProject)
		for _, field := range []struct{ name, title, initial string }{
			{"read", "Ветки чтения без базы", strings.Join(project.Read, ", ")},
			{"write", "Ветки записи, включая новые", strings.Join(project.WriteRefs, ", ")},
			{"task", "Ветка worktree из списка записи", project.Task},
		} {
			value, err := menu.ui.input(field.title, allowed+" · точные имена через запятую, пусто для пропуска", field.initial)
			if err != nil {
				return "", err
			}
			request[field.name] = splitBranches(value)
			if field.name == "task" {
				request[field.name] = strings.TrimSpace(value)
			}
		}
	}
	view, err := menu.run(preview, request)
	if err != nil {
		return "", err
	}
	if err = menu.ui.confirm(menu.title(), view.summary()); err != nil {
		return "", err
	}
	request["revision"] = view.Revision
	result, err := menu.run(apply, request)
	if err != nil {
		return "", err
	}
	if revoke {
		return "Доступ отозван. Копии в госте сохранены.", nil
	}
	fmt.Fprint(menu.ui.console.output, clearFrame, "Проверяются ветки и история Git")
	if _, err = menu.call.sync(context.Background(), result.Assigned); err != nil {
		return "", fmt.Errorf("назначение записано, синхронизация не завершена: %w", err)
	}
	return "Зеркало проверено · " + result.Assigned + " · проверьте шлюз и фоновую службу в /settings", nil
}

func (chat *inlineDialog) git(feed *keyFeed, console streams) error {
	if _, err := chat.path(); err != nil {
		return err
	}
	menu := chatGitMenu{teamUI{root: chat.root, feed: feed, console: console}, gitProjectsCall{chat.root, chat.guest, 12 * time.Minute}, chat.id}
	notice, err := menu.open(false)
	chat.notice = notice
	return err
}

func gitChatOwner(dir string) (string, error) {
	data, err := readRegular(filepath.Join(dir, "git-host-private", "chat.json"), 1024*1024, true)
	if os.IsNotExist(err) {
		return "", nil
	}
	var state struct{ Owner string }
	if err != nil || json.Unmarshal(data, &state) != nil || !conversationID.MatchString(state.Owner) {
		return "", errors.New("владелец ВМ не подтверждён")
	}
	return state.Owner, nil
}

func (menu chatGitMenu) review(project chatGitProject, publish bool) (string, error) {
	var change struct{ Revision, Commit, Branch, Diff string }
	args := []string{"show", menu.owner, project.Assigned}
	data, err := menu.call.manage(context.Background(), "vm-chat-git", args, nil, nil, nil)
	if err != nil {
		return "", err
	}
	if json.Unmarshal(data, &change) != nil || change.Diff == "" || len(change.Revision) != 64 || len(change.Commit) != 40 {
		return "", errors.New("нет проверенного диффа")
	}
	title, action, notice := "Отклонить push", "decline", "Запрос отклонён"
	if publish {
		title, action, notice = "Опубликовать push", "approve", "Ветка обновлена"
	}
	rows := []string{menu.title(), clean(project.Repository) + " · " + clean(change.Branch), clean(change.Commit)}
	rows = append(rows, displayText(change.Diff)...)
	if err = menu.ui.confirm(title, rows); err != nil {
		return "", err
	}
	args = []string{action, menu.owner, project.Assigned, change.Revision}
	if _, err = menu.call.manage(context.Background(), "vm-chat-git", args, nil, nil, nil); err != nil {
		return "", err
	}
	return notice, nil
}
