package main

import (
	"strconv"
	"strings"
	"unicode"
)

// menuCommand — команда строки со слешем в меню. Строка открывается клавишей
// «/», как в Claude Code: под ней появляются подсказки, стрелки выбирают одну,
// Tab дописывает её, Enter выполняет. Это единственный путь к действиям из
// списка: одиночных буквенных действий в нём нет.
type menuCommand struct {
	name    string
	summary string
	// vm — команда действует на ВМ: подсвеченную или названную аргументом.
	vm bool
	// hidden — прежнее имя, оставленное на одну версию: команда выполняется,
	// но в подсказках видна, только когда набрана целиком.
	hidden bool
}

// menuCommands — команды в порядке подсказок. Первым стоит /settings —
// единый вход в настройки ВМ.
var menuCommands = []menuCommand{
	{name: "/settings", summary: "настройки ВМ: питание, прокси, Git, имя, вход, логи", vm: true},
	{name: "/sessions", summary: "сессии ВМ — то же, что Enter", vm: true},
	{name: "/shell", summary: "обычная консоль ВМ", vm: true},
	{name: "/claude", summary: "запустить Claude в ВМ", vm: true},
	{name: "/chats", summary: "диалоги и черновики на всех ВМ (Tab)"},
	{name: "/auth", summary: "вход Claude Code в ВМ", vm: true},
	{name: "/orchestrator", summary: "профиль LiteLLM на хосте для всех ВМ"},
	{name: "/bot", summary: "личные диалоги локального AtriceBot"},
	{name: "/new", summary: "создать ВМ"},
	{name: "/import", summary: "восстановить ВМ из зашифрованного архива"},
	{name: "/refresh", summary: "обновить статусы"},
	{name: "/help", summary: "клавиши и команды"},
	{name: "/quit", summary: "выйти"},
	// Прежние команды открывают /settings сразу на своём пункте.
	{name: "/git", summary: "прежнее имя: /settings → Git-шлюз", vm: true, hidden: true},
	{name: "/vm", summary: "прежнее имя /settings", vm: true, hidden: true},
	{name: "/proxy", summary: "прежнее имя: /settings → Прокси", vm: true, hidden: true},
}

// paletteLimit — сколько подсказок показывается под строкой одновременно.
const paletteLimit = 6

// commandPrompt — состояние строки команд меню. Строка хранит введённый текст
// вместе с ведущим слешем: стерев слеш, пользователь закрывает строку.
type commandPrompt struct {
	open     bool
	input    line
	selected int
}

// commandRequest — команда, которую строка просит выполнить.
type commandRequest struct {
	command menuCommand
	args    []string
	// problem — почему выполнить нельзя; показывается строкой сообщения.
	problem string
}

// opened открывает строку с одним слешем.
func (prompt commandPrompt) opened() commandPrompt {
	prompt.open = true
	prompt.input = prompt.input.reset().replace("/")
	prompt.selected = 0
	return prompt
}

// closed закрывает строку, сохраняя историю команд.
func (prompt commandPrompt) closed() commandPrompt {
	prompt.open = false
	prompt.input = prompt.input.reset()
	prompt.selected = 0
	return prompt
}

// commandWord возвращает первое слово строки — имя команды. Набранное в
// русской раскладке приводится по расположению клавиш, как и буквы списка:
// «/пше» — это те же клавиши, что «/git».
func commandWord(text string) string {
	words := fields(text)
	if len(words) == 0 {
		return ""
	}
	return foldWord(words[0])
}

// foldWord приводит слово к латинским буквам по расположению клавиш.
// Клавиша слеша в ЙЦУКЕН печатает точку, поэтому точка в начале — тот же слеш.
func foldWord(word string) string {
	folded := strings.Map(func(symbol rune) rune {
		if symbol < 0x80 {
			return unicode.ToLower(symbol)
		}
		return foldKey(symbol)
	}, word)
	if strings.HasPrefix(folded, ".") {
		folded = "/" + folded[1:]
	}
	return folded
}

// commandMatches подбирает команды по началу первого слова. Пока введено
// только имя команды, подсказки сужаются; после пробела остаётся одна —
// та, чьи аргументы набираются. Скрытые прежние имена подсказываются только
// набранными целиком.
func commandMatches(text string) []menuCommand {
	word := commandWord(text)
	if word == "" {
		word = "/"
	}
	if !strings.HasPrefix(word, "/") {
		return nil
	}
	finished := strings.ContainsRune(strings.TrimLeft(text, " "), ' ')
	var found []menuCommand
	for _, command := range menuCommands {
		if finished && command.name == word {
			return []menuCommand{command}
		}
		if !finished && strings.HasPrefix(command.name, word) && (!command.hidden || command.name == word) {
			found = append(found, command)
		}
	}
	return found
}

// apply обрабатывает прочитанные байты. Стрелки вверх и вниз выбирают
// подсказку, Tab дописывает выбранную, Enter выполняет, Esc закрывает строку.
// Имена ВМ нужны для дополнения аргумента.
func (prompt commandPrompt) apply(data []byte, names []string) (commandPrompt, *commandRequest) {
	if len(data) == 0 {
		return prompt, nil
	}
	matches := commandMatches(prompt.input.text())
	switch decodeKey(data) {
	case keyUp:
		prompt.selected = moveCursor(prompt.selected, -1, len(matches))
		return prompt, nil
	case keyDown:
		prompt.selected = moveCursor(prompt.selected, 1, len(matches))
		return prompt, nil
	case keyEscape, keyInterrupt:
		return prompt.closed(), nil
	}
	if data[0] == 9 {
		return prompt.complete(matches, names), nil
	}
	if data[0] == 4 {
		// Ctrl+D в строке команд закрывает строку, а не меню: выход из меню
		// по ошибочному нажатию в середине ввода был бы неожиданным.
		return prompt.closed(), nil
	}
	updated, event := prompt.input.apply(data)
	if event == eventSubmit {
		prompt.input = updated
		return prompt.submit()
	}
	if updated.text() == "" {
		return prompt.closed(), nil
	}
	if updated.text() != prompt.input.text() {
		prompt.selected = 0
	}
	prompt.input = updated
	return prompt, nil
}

// complete дописывает выбранную команду или имя ВМ в её аргументе.
func (prompt commandPrompt) complete(matches []menuCommand, names []string) commandPrompt {
	text := prompt.input.text()
	if prompt.input.cursor != len(prompt.input.runes) {
		return prompt
	}
	if !strings.ContainsRune(text, ' ') {
		if len(matches) == 0 {
			return prompt
		}
		chosen := matches[moveCursor(prompt.selected, 0, len(matches))]
		prompt.input = prompt.input.replace(chosen.name + " ")
		prompt.selected = 0
		return prompt
	}
	completed, _ := completions(text, vmNamesAsVMs(names))
	prompt.input = prompt.input.replace(completed)
	return prompt
}

// vmNamesAsVMs приводит имена к виду, который принимает completions.
func vmNamesAsVMs(names []string) []VM {
	vms := make([]VM, 0, len(names))
	for _, name := range names {
		vms = append(vms, VM{Name: name})
	}
	return vms
}

// submit превращает строку в команду. Enter подтверждает подсвеченную
// подсказку: введённое начало «/g» выполняет выделенную «/git». Точное имя
// команды важнее выделения, чтобы набранное целиком делало ровно это.
func (prompt commandPrompt) submit() (commandPrompt, *commandRequest) {
	text := strings.TrimSpace(prompt.input.text())
	words := fields(text)
	matches := commandMatches(prompt.input.text())
	request := &commandRequest{}
	if len(words) > 0 {
		request.args = words[1:]
	}
	exact := false
	word := commandWord(text)
	for _, command := range menuCommands {
		if command.name == word {
			request.command, exact = command, true
			break
		}
	}
	if !exact {
		if len(matches) == 0 {
			// Строка остаётся открытой: опечатку проще поправить, чем набирать
			// команду заново.
			request.problem = "нет команды " + commandWord(text) + ": подсказки показывают доступные"
			return prompt, request
		}
		request.command = matches[moveCursor(prompt.selected, 0, len(matches))]
	}
	if !request.command.vm && len(request.args) > 0 {
		request.problem = request.command.name + " не принимает аргументы"
		return prompt, request
	}
	if len(request.args) > 1 {
		request.problem = request.command.name + " принимает одно имя ВМ, например " +
			request.command.name + " vm-01"
		return prompt, request
	}
	prompt.input = prompt.input.remember(request.command.name + argumentText(request.args))
	prompt.open = false
	prompt.selected = 0
	return prompt, request
}

func argumentText(args []string) string {
	if len(args) == 0 {
		return ""
	}
	return " " + strings.Join(args, " ")
}

// commandFooter — подсказки и строка ввода под списком. Последней идёт сама
// строка: курсор терминала остаётся в её конце, и ставить его на место
// приходится только при правке в середине.
func commandFooter(prompt commandPrompt, notice string, width int) []string {
	matches := commandMatches(prompt.input.text())
	selected := moveCursor(prompt.selected, 0, len(matches))
	start := windowStart(selected, paletteLimit, len(matches))
	var lines []string
	nameWidth := 0
	for _, command := range menuCommands {
		if visibleWidth(command.name) > nameWidth {
			nameWidth = visibleWidth(command.name)
		}
	}
	for index := start; index < len(matches) && index < start+paletteLimit; index++ {
		command := matches[index]
		name := command.name + strings.Repeat(" ", nameWidth-visibleWidth(command.name))
		summary := command.summary
		if command.vm {
			summary += colors.muted("  [ВМ]")
		}
		if index == selected {
			lines = append(lines, truncate(colors.accent("> "+name)+"  "+summary, width))
		} else {
			lines = append(lines, truncate("  "+name+"  "+colors.muted(summary), width))
		}
	}
	if len(matches) == 0 {
		lines = append(lines, truncate(colors.muted("  нет такой команды; Backspace — исправить, Esc — закрыть"), width))
	}
	lines = append(lines, truncate(colors.muted("Enter выполнить   Tab дописать   Esc закрыть"), width))
	lines = append(lines, truncate(notice, width))
	lines = append(lines, promptLine(prompt.input, width))
	return lines
}

// promptLine рисует строку ввода без возврата каретки и очистки: она идёт
// последней строкой кадра. Если курсор не в конце, он возвращается на место.
func promptLine(state line, width int) string {
	space := width - 1
	if space < 1 {
		space = 1
	}
	start := 0
	if state.cursor >= space {
		start = state.cursor - space + 1
	}
	end := start + space
	if end > len(state.runes) {
		end = len(state.runes)
	}
	text := colors.accent(string(state.runes[start:end]))
	if tail := end - state.cursor; tail > 0 {
		text += "\x1b[" + strconv.Itoa(tail) + "D"
	}
	return text
}
