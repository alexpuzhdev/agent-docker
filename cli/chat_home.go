package main

import (
	"errors"
	"strings"
	"time"
)

const chatToolsKey = 20 // Ctrl+T

var chatToolsMenu = []choiceItem{
	{"/team", "Команда, план и решения", "/team"},
	{"/git", "Проекты и ветки", "/git"},
	{"/review", "PR, MR, замечания и CI", "/review"},
	{"/kaiten", "Карточка и сводка", "/kaiten"},
	{"/help", "Команды чата", "/help"},
	{"/bot", "Личные диалоги AtriceBot", "/bot"},
}

func chooseChatTool(vm string, feed *keyFeed, console streams) (string, error) {
	items := make([]string, len(chatToolsMenu))
	for i, item := range chatToolsMenu {
		items[i] = item.label + "  " + item.detail
	}
	ui := teamUI{feed: feed, console: console}
	i, err := ui.pick("Инструменты чата · "+vm, items)
	if errors.Is(err, errCanceled) {
		return "", nil
	}
	if err != nil {
		return "", err
	}
	return chatToolsMenu[i].target, nil
}

func toolHints(width int) []string {
	if width >= 67 {
		return []string{"/team команда   /git ветки   /review PR и CI   /kaiten карточка"}
	}
	if width >= 32 {
		return []string{"/team   /git   /review   /kaiten"}
	}
	return []string{"/team   /git", "/review   /kaiten"}
}

func (panel dialogPanel) homeFooter(width int) []string {
	keys := []string{"Enter чат   Ctrl+N новый чат   Ctrl+O терминал   Ctrl+A агент", "Ctrl+T инструменты   / действия   Esc список ВМ   Ctrl+D выход"}
	if width < 64 {
		keys = []string{"Enter чат   Ctrl+N новый", "Ctrl+T инструменты   / меню", "Tab смена ВМ   Esc список ВМ"}
	}
	if width < 28 {
		keys = []string{"Enter чат   Ctrl+N новый", "Ctrl+T инструменты", "Tab ВМ   Esc список"}
	}
	if width >= 64 {
		keys = append(keys, "Влево / вправо страницы   Esc и /settings настройки ВМ")
		if len(panel.names) > 1 {
			keys[2] = "Tab смена ВМ   Влево / вправо страницы   Esc и /settings"
		}
	}
	return keys
}

func (panel dialogPanel) frame(vm VM, cursor int, notice string, width, height int) string {
	width, height = max(20, width), max(1, height)
	header := "Чаты · " + vm.Name
	if panel.picking {
		header = "Выбор чата · " + vm.Name
	}
	if width >= 40 {
		header = "atrice " + version + " · " + header
	}
	if vm.Alias != "" {
		header += " · " + vm.Alias
	}
	rows := []string{colors.accent(truncate(header, width))}
	keys := panel.homeFooter(width)
	if panel.picking {
		keys = []string{"Enter открыть   Esc назад   Tab сменить ВМ", "Ctrl+N новый   Ctrl+O терминал   Ctrl+A агент", "Ctrl+T инструменты   / действия сессии"}
	}
	if height < 10 {
		keys = []string{"Ctrl+N чат   Esc ВМ", "Ctrl+T инструменты"}
	}
	footer := []string{}
	if height >= 16 {
		if item, ok := selectedItem(sessionItems(vm), cursor); ok {
			name, _ := item.itemName(vm.Labels)
			id := shortID(item.itemID())
			if item.itemID() == "" && item.live != nil {
				id = item.live.Name
			}
			footer = append(footer, truncate("Выбран · "+id+" · "+item.status()+" · "+name, width))
		}
	}
	if notice != "" {
		footer = append(footer, notice)
	}
	if height >= 11 && !panel.picking {
		footer = append(footer, chatRule(width, "Инструменты чата"))
		for _, row := range toolHints(width) {
			footer = append(footer, colors.accent(row))
		}
	}
	footer = append(footer, keys...)
	status := liveStateLine(vm)
	if !vm.Running() {
		status = "ВМ выключена · Esc и /settings для запуска"
		if !vm.StatusKnown {
			status = "Состояние ВМ неизвестно"
		}
	}
	if len(rows)+len(footer)+3 < height {
		rows = append(rows, truncate(status, width))
	}
	if h := historyLine(vm); h != "" && len(rows)+len(footer)+3 < height {
		rows = append(rows, truncate(h, width))
	}
	space := height - len(rows) - len(footer)
	if space > 0 {
		if len(sessionItems(vm)) == 0 && vm.Running() && vm.History != nil && vm.History.State == historyEmpty {
			rows = append(rows, truncate("Нет диалогов · Ctrl+N открыть новый чат", width))
		} else {
			table := sessionTable(vm, cursor, true, width, max(3, space), time.Now())
			if len(table) > space {
				table = table[1:]
			}
			rows = append(rows, table[:min(len(table), space)]...)
		}
	}
	for len(rows)+len(footer) < height {
		rows = append(rows, "")
	}
	for _, row := range footer {
		rows = append(rows, truncate(row, width))
	}
	return strings.Join(rows[:min(height, len(rows))], "\r\n")
}
