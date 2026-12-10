package main

import (
	"context"
	"fmt"
	"strconv"
	"strings"
)

// Экран «Проекты в ВМ» (/orchestrator): какие проекты чат может
// использовать для сессий Claude. По умолчанию ничего не разрешено. Запись
// идёт через сервис задач (taskd.chat_bridge): он проверяет ВМ, имя и
// каталог теми же правилами, что при чтении principals.json, пишет файл
// атомарно с правами 0600 и заносит решение в аудит. Остальные принципалы
// файла не меняются. Модель этих операций не видит.

type projectsField int

const (
	projectsVM projectsField = iota
	projectsName
	projectsFolder
	projectsSessions
	projectsAllow
	projectsRevoke
	projectsBack
)

var projectsFields = []projectsField{projectsVM, projectsName, projectsFolder, projectsSessions, projectsAllow,
	projectsRevoke, projectsBack}

// projectsView — всё, что рисует экран проектов.
type projectsView struct {
	vm, name, folder, sessions line
	focus                      projectsField
	grants                     []taskGrant
	notice                     string
	problem                    string
}

func (view *projectsView) text(field projectsField) *line {
	switch field {
	case projectsVM:
		return &view.vm
	case projectsName:
		return &view.name
	case projectsFolder:
		return &view.folder
	case projectsSessions:
		return &view.sessions
	}
	return nil
}

// projectRequest — поля формы запросом к мосту; ошибка — понятной строкой.
func (view projectsView) projectRequest(withFolder bool) (map[string]any, string) {
	request := map[string]any{"vm": strings.TrimSpace(view.vm.text())}
	if name := strings.TrimSpace(view.name.text()); name != "" {
		request["project"] = name
	}
	if !withFolder {
		if request["project"] == nil {
			return nil, "Для «Убрать» укажите ВМ и имя проекта."
		}
		return request, ""
	}
	request["folder"] = strings.TrimSpace(view.folder.text())
	if count := strings.TrimSpace(view.sessions.text()); count != "" {
		number, err := strconv.Atoi(count)
		if err != nil {
			return nil, "Сессий в ВМ — число от 1 до 8."
		}
		request["max_sessions"] = number
	}
	return request, ""
}

// projectsScreen — экран проектов; Esc или «Назад» возвращают в /orchestrator.
func projectsScreen(root string, feed *keyFeed, console streams) error {
	view := projectsView{}
	bridge, err := startTaskBridge(root)
	if err != nil {
		view.problem = "Сервис задач недоступен: " + plainText(err.Error())
	} else {
		defer bridge.close()
		view.load(bridge)
	}
	for {
		height, width := terminalSize()
		fmt.Fprint(console.output, clearFrame+renderProjectsScreen(view, width, height))
		pressed := feed.next()
		if pressed.err != nil {
			return pressed.err
		}
		switch decodeKey(pressed.data) {
		case keyEscape, keyInterrupt, keyDetach:
			return nil
		case keyUp:
			view.focus = projectsFields[moveCursor(int(view.focus), -1, len(projectsFields))]
			continue
		case keyDown:
			view.focus = projectsFields[moveCursor(int(view.focus), 1, len(projectsFields))]
			continue
		}
		if string(pressed.data) == "\t" {
			view.focus = projectsFields[moveCursor(int(view.focus), 1, len(projectsFields))]
			continue
		}
		if string(pressed.data) == "\x1b[Z" {
			view.focus = projectsFields[moveCursor(int(view.focus), -1, len(projectsFields))]
			continue
		}
		editor := view.text(view.focus)
		if editor != nil {
			updated, event := editor.apply(pressed.data)
			*editor = updated
			if event == eventSubmit {
				view.focus = projectsFields[moveCursor(int(view.focus), 1, len(projectsFields))]
			}
			continue
		}
		if decodeKey(pressed.data) != keyEnter {
			continue
		}
		switch view.focus {
		case projectsBack:
			return nil
		case projectsAllow, projectsRevoke:
			if bridge == nil {
				continue
			}
			allow := view.focus == projectsAllow
			request, problem := view.projectRequest(allow)
			if problem != "" {
				view.notice = colors.bad(problem)
				continue
			}
			operation := "revoke"
			if allow {
				operation = "grant"
			}
			ctx, cancel := context.WithTimeout(context.Background(), taskBridgeReply)
			reply, err := bridge.request(ctx, operation, request)
			cancel()
			switch {
			case err != nil:
				view.notice = colors.bad("Не записано: " + plainText(err.Error()))
			case reply["ok"] != true:
				view.notice = colors.bad("Не записано: " + text(reply, "message"))
			case allow:
				view.grants = decodeGrants(reply["grants"])
				view.notice = colors.good("Разрешено: " + text(reply, "vm") + " / " + text(reply, "project") +
					" (каталог в ВМ " + text(reply, "folder") + ").")
			case reply["removed"] == true:
				view.grants = decodeGrants(reply["grants"])
				view.notice = colors.good("Проект убран: новые сессии в нём чат создавать не может.")
			default:
				view.notice = "Такого разрешения нет."
			}
		}
	}
}

func (view *projectsView) load(bridge taskTools) {
	ctx, cancel := context.WithTimeout(context.Background(), taskBridgeStart)
	defer cancel()
	reply, err := bridge.request(ctx, "grants", nil)
	if err != nil {
		view.problem = "Сервис задач не ответил: " + plainText(err.Error())
		return
	}
	view.grants = decodeGrants(reply["grants"])
	if problem := text(reply, "config_problem"); problem != "" {
		view.problem = problem
	}
}

func projectsLabel(field projectsField) string {
	switch field {
	case projectsVM:
		return "ВМ"
	case projectsName:
		return "Имя проекта"
	case projectsFolder:
		return "Каталог в ВМ"
	case projectsSessions:
		return "Сессий в ВМ"
	}
	return ""
}

func projectsHint(field projectsField) string {
	switch field {
	case projectsVM:
		return "например vm-05"
	case projectsName:
		return "латиницей, как модель будет его называть; пусто — по имени каталога"
	case projectsFolder:
		return "абсолютный путь внутри ВМ, например /home/agent/atrice; в нём запускаются новые сессии Claude"
	case projectsSessions:
		return "сколько управляемых сессий чат может держать в этой ВМ, 1–8; пусто — 2"
	}
	return ""
}

func renderProjectsScreen(view projectsView, width, height int) string {
	if width < 20 {
		width = 20
	}
	lines := []string{truncate(colors.accent("atrice "+version+" — проекты в ВМ для чата оркестратора"), width), "",
		truncate(colors.muted("Чат создаёт сессии Claude только здесь перечисленных проектов; каждое назначение всё равно подтверждаете вы."), width),
		"", truncate(colors.accent("Разрешено"), width)}
	if view.problem != "" {
		lines = append(lines, wrapped("  ", view.problem, width, colors.bad)...)
	}
	if len(view.grants) == 0 {
		lines = append(lines, truncate(colors.muted("  ничего — по умолчанию чат не может создавать сессии"), width))
	}
	for _, grant := range view.grants {
		lines = append(lines, truncate(fmt.Sprintf("  %s / %s — каталог %s, сессий до %d", plainText(grant.VM),
			plainText(grant.Project), plainText(grant.Folder), grant.MaxSessions), width))
	}
	lines = append(lines, "", truncate(colors.accent("Изменить"), width))
	labelWidth := 15
	for _, field := range []projectsField{projectsVM, projectsName, projectsFolder, projectsSessions} {
		focused := field == view.focus
		marker := "  "
		if focused {
			marker = colors.accent("> ")
		}
		label := projectsLabel(field)
		label += strings.Repeat(" ", labelWidth-visibleWidth(label))
		lines = append(lines, truncate(marker+label+fieldText(*view.text(field), width-labelWidth-3, false, focused), width))
		if focused {
			lines = append(lines, wrapped(strings.Repeat(" ", labelWidth+2), projectsHint(field), width, colors.muted)...)
		}
	}
	row := ""
	for _, button := range []struct {
		field projectsField
		label string
	}{{projectsAllow, "Разрешить"}, {projectsRevoke, "Убрать"}, {projectsBack, "Назад"}} {
		if button.field == view.focus {
			row += colors.accent("> [ "+button.label+" ]") + " "
		} else {
			row += "  [ " + button.label + " ] "
		}
	}
	lines = append(lines, "", truncate(row, width), "",
		truncate(colors.muted("↑↓ или Tab — поле   Enter — дальше или нажать кнопку   Esc — назад"), width),
		truncate(view.notice, width))
	if height > 0 && len(lines) > height {
		lines = lines[len(lines)-height:]
	}
	return strings.Join(lines, "\r\n")
}
