package main

// Экран /settings / Git-шлюз для ВМ в многопроектном режиме: список проектов
// с состоянием и ветками. Данные и строки даёт адаптер gitprojects.go; здесь
// только кадр, чтение с индикатором и клавиши. Одиночный режим по-прежнему
// ведёт gitScreen.

import (
	"context"
	"fmt"
	"strings"
	"time"
)

// gitProjectsListLimit - сколько ждать ответа list: это только чтение, его
// можно прервать Esc.
const gitProjectsListLimit = 60 * time.Second

// gitProjectsView - всё, что рисует экран списка проектов.
type gitProjectsView struct {
	vm   VM
	list gitProjectList
	// lines - строки адаптера или объяснение отказа.
	lines []string
	// failed - список не получен: lines содержат причину.
	failed bool
	// offset - первая показанная строка, если список выше окна.
	offset int
}

// gitProjectsScreen ведёт список проектов одной ВМ.
type gitProjectsScreen struct {
	launcher menuLauncher
	// call - контракт каталога; тесты подставляют свой manage.sh через root.
	call gitProjectsCall
}

// newGitProjectsScreen готовит экран для ВМ vm.
func newGitProjectsScreen(launcher menuLauncher, vm VM) gitProjectsScreen {
	return gitProjectsScreen{launcher: launcher,
		call: gitProjectsCall{root: launcher.root, vm: vm.Name, limit: gitProjectsListLimit}}
}

// open показывает список и возвращает сообщение для строки /settings. Esc,
// Ctrl+], Ctrl+C и конец ввода возвращают назад, стрелки листают длинный список,
// Enter перечитывает его. Ошибка - только ошибка чтения клавиш.
func (screen gitProjectsScreen) open(vm VM) (string, error) {
	console := screen.launcher.console
	feed := newKeyFeed(byteKeys)
	view := gitProjectsView{vm: vm}
	if !screen.load(feed, &view) {
		return "", nil
	}
	for {
		height, width := terminalSize()
		fmt.Fprint(console.output, clearFrame+view.render(width, height))
		event := feed.next()
		if event.err != nil {
			return "", event.err
		}
		switch event.key {
		case keyEscape, keyDetach, keyInterrupt, keyEndOfStream:
			return "", nil
		case keyUp:
			view.offset = max(view.offset-1, 0)
		case keyDown:
			view.offset++
		case keyTab:
			if view.failed {
				continue
			}
			notice, err := screen.actions(feed, view)
			if err != nil {
				return "", err
			}
			if notice != "" {
				previous := view
				if !screen.load(feed, &view) {
					view = previous
				}
				view.lines = append([]string{plainText(notice)}, view.lines...)
				view.offset = 0
			}
		case keyEnter:
			previous := view
			if !screen.load(feed, &view) {
				// Перечитывание прервано: остаётся прежний список.
				view = previous
			}
		}
	}
}

// load читает список с индикатором. false - чтение прервано Esc.
func (screen gitProjectsScreen) load(feed *keyFeed, view *gitProjectsView) bool {
	console := screen.launcher.console
	title := view.title()
	var list gitProjectList
	err := runActivity(feed, console.output, func(line string) string {
		_, width := terminalSize()
		return truncate(colors.accent(title), width) + "\r\n\r\n" + truncate(line, width) + "\r\n\r\n" +
			truncate(colors.muted("Esc прервать и вернуться"), width)
	}, true, []string{"читается каталог проектов", "сверяются состояния"},
		func(ctx context.Context) error {
			var failure error
			list, failure = screen.call.list(ctx)
			return failure
		})
	if err == errCanceled {
		return false
	}
	view.offset = 0
	if err != nil {
		view.failed = true
		view.lines = []string{"Список проектов не получен: " + plainText(err.Error()),
			"Enter повторить, Esc назад в настройки."}
		return true
	}
	view.failed = false
	view.list = list
	view.lines = gitProjectLines(list)
	return true
}

func (view gitProjectsView) title() string {
	return "atrice " + version + " - " + view.vm.Name + ": Git-проекты"
}

// space - сколько строк списка помещается: заголовок с пустой строкой
// сверху, пустая строка и подсказка снизу.
func (view gitProjectsView) space(height int) int {
	return max(height-4, 1)
}

func (view *gitProjectsView) render(width, height int) string {
	width = max(width, 20)
	room := view.space(height)
	rows := wrapText(view.lines, width)
	view.offset = min(view.offset, max(len(rows)-room, 0))
	lines := []string{truncate(colors.accent(view.title()), width), ""}
	for _, row := range rows[view.offset:min(view.offset+room, len(rows))] {
		if view.failed {
			row = colors.bad(row)
		} else if strings.HasPrefix(row, " ") {
			row = colors.muted(row)
		}
		lines = append(lines, row)
	}
	hint := "Tab действия   Enter обновить   Esc назад"
	if len(rows) > room {
		hint = "Стрелки листать   " + hint
	}
	lines = append(lines, "", truncate(colors.muted(hint), width))
	return strings.Join(lines, "\r\n")
}
