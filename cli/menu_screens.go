package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// readMenuInput читает очередную порцию ввода для экранов с полями ввода:
// строке команд и форме нужны сами байты, а не одна клавиша. Отдельная
// переменная нужна тестам: они подают ввод без tty.
var readMenuInput = readBytes

// Экраны ниже рисуются целиком в альтернативном экране и в
// неформатированном режиме: каждый кадр начинается с очистки, поэтому форма
// не дописывается поверх прежнего вывода и не копится в прокрутке.
const clearFrame = "\x1b[2J\x1b[H"

// choiceItem — пункт списка выбора: подпись, пояснение и цель.
type choiceItem struct {
	label  string
	detail string
	target string
}

// vmActions — пункты /settings. Ненастроенной ВМ доступны только настройка,
// имя и удаление: остальное без настройки всё равно откажет. Запуск стоит
// первым, а остановка — последней: курсор приходит к ней только намеренно, и
// повторный Enter на входе в /settings ВМ не выключает. Сама остановка ещё и
// спрашивает отдельное подтверждение.
func vmActions(vm VM) []choiceItem {
	if !vm.Configured() {
		return []choiceItem{
			{"Настроить", "ресурсы, upstream-прокси и подготовка образа", "vm-setup"},
			{"Имя в списке", "подпись рядом с " + vm.Name, "alias"},
			{"Убрать из списка", "контейнеры удаляются, диск и настройки остаются", "vm-remove"},
		}
	}
	items := []choiceItem{}
	if !vm.Running() {
		items = append(items, choiceItem{"Запустить", "поднять ВМ и шлюз", "vm-up"})
	}
	items = append(items,
		choiceItem{"Прокси", "статус, проверка и смена upstream-прокси", "vm-proxy"},
		choiceItem{"Git-шлюз", "статус, режим и настройка репозитория", "vm-git-status"},
		choiceItem{"Имя в списке", "подпись рядом с " + vm.Name, "alias"},
		choiceItem{"Вход Claude Code", "авторизация агента внутри ВМ", "claude-auth"},
		choiceItem{"Логи", "последние 50 строк журналов ВМ и шлюза", "vm-logs"},
		choiceItem{"Профиль", "идентификаторы запущенной ВМ", "vm-profile"},
		choiceItem{"Kaiten", "общий профиль хоста и предпросмотр карточки", "tracker"},
		choiceItem{"Экспорт ВМ", "зашифрованный архив выключенной ВМ с историей и входом Claude", "vm-export"},
		choiceItem{"Убрать из списка", "контейнеры удаляются, диск и настройки остаются", "vm-remove"},
	)
	if vm.Running() {
		items = append(items, choiceItem{"Остановить", "штатно выключить ВМ и шлюз, с подтверждением", "vm-stop"})
	}
	return items
}

// choiceIndex — номер первого пункта с одной из целей или -1.
func choiceIndex(items []choiceItem, targets ...string) int {
	for index, item := range items {
		for _, target := range targets {
			if item.target == target {
				return index
			}
		}
	}
	return -1
}

// choiceScreen — список выбора: заголовок, пункты, подсвеченный пункт и
// строка сообщения под списком.
type choiceScreen struct {
	title string
	// header — необязательные строки состояния между заголовком и пунктами.
	header []string
	items  []choiceItem
	cursor int
	notice string
}

// chooseScreen показывает список пунктов с курсором на первом и возвращает
// номер подтверждённого или -1, если пользователь вернулся назад.
func chooseScreen(title string, items []choiceItem, console streams) (int, error) {
	return choiceScreen{title: title, items: items}.choose(newKeyFeed(runeKeys), console)
}

// choose ведёт список до выбора. Enter только подтверждает подсвеченный
// пункт; стрелки — выбор с остановкой на краях, Esc и Ctrl+] — назад. Буквы,
// в том числе русские, ничего не делают. Клавиши берутся из feed: экран сессий отдаёт сюда отложенные во
// время опроса нажатия.
func (screen choiceScreen) choose(feed *keyFeed, console streams) (int, error) {
	cursor := moveCursor(screen.cursor, 0, len(screen.items))
	notice := screen.notice
	for {
		height, width := terminalSize()
		fmt.Fprint(console.output, clearFrame+renderChoiceWith(screen.title, screen.header, screen.items, cursor, notice,
			width, height))
		event := feed.next()
		if event.err != nil {
			return -1, event.err
		}
		notice = ""
		switch event.key {
		case keyEscape, keyDetach, keyInterrupt, keyEndOfStream:
			return -1, nil
		case keyUp:
			cursor = moveCursor(cursor, -1, len(screen.items))
		case keyDown:
			cursor = moveCursor(cursor, 1, len(screen.items))
		case keyEnter:
			if len(screen.items) > 0 {
				return cursor, nil
			}
		}
	}
}

// renderChoice рисует список выбора с пояснением под подсвеченным пунктом.
func renderChoice(title string, items []choiceItem, cursor int, notice string, width, height int) string {
	return renderChoiceWith(title, nil, items, cursor, notice, width, height)
}

// renderChoiceWith — то же со строками состояния над пунктами.
func renderChoiceWith(title string, header []string, items []choiceItem, cursor int, notice string,
	width, height int) string {
	if width < 20 {
		width = 20
	}
	lines := []string{truncate(colors.accent(title), width), ""}
	for _, row := range header {
		lines = append(lines, truncate(row, width))
	}
	if len(header) > 0 {
		lines = append(lines, "")
	}
	labelWidth := 0
	for _, item := range items {
		if visibleWidth(item.label) > labelWidth {
			labelWidth = visibleWidth(item.label)
		}
	}
	for index, item := range items {
		label := item.label + strings.Repeat(" ", labelWidth-visibleWidth(item.label))
		if index == cursor {
			lines = append(lines, truncate(colors.accent("> "+label)+"  "+item.detail, width))
		} else {
			lines = append(lines, truncate("  "+label+"  "+colors.muted(item.detail), width))
		}
	}
	lines = append(lines, "", truncate(colors.muted("↑↓ выбор   Enter открыть   Esc назад"), width),
		truncate(notice, width))
	if height > 0 && len(lines) > height {
		lines = lines[:height]
	}
	return strings.Join(lines, "\r\n")
}

// stopConfirmation — отдельное подтверждение остановки ВМ. Фокус сначала на
// «Отмене»: повторный Enter, Esc, Ctrl+C, Ctrl+D, Ctrl+], конец ввода и
// любые буквы ВМ не выключают; буквы и фокус не переводят. Остановить
// можно, только переведя фокус на «Остановить» стрелкой или Tab и нажав Enter.
type stopConfirmation struct {
	vm VM
	// stop — фокус на кнопке «Остановить».
	stop bool
}

// ask показывает подтверждение и сообщает, решено ли остановить ВМ. Ошибка
// чтения — тоже отказ: она возвращается, чтобы меню закрылось как обычно.
func (confirmation stopConfirmation) ask(console streams) (bool, error) {
	confirmation.stop = false
	for {
		height, width := terminalSize()
		fmt.Fprint(console.output, clearFrame+confirmation.render(width, height))
		key, err := readMenuKey()
		if err != nil {
			return false, err
		}
		switch key {
		case keyEnter:
			return confirmation.stop, nil
		case keyLeft, keyRight, keyTab, keyUp, keyDown:
			confirmation.stop = !confirmation.stop
		case keyEscape, keyDetach, keyInterrupt, keyEndOfStream:
			return false, nil
		}
	}
}

// render рисует подтверждение: что произойдёт и две кнопки.
func (confirmation stopConfirmation) render(width, height int) string {
	if width < 20 {
		width = 20
	}
	vm := confirmation.vm
	name := vm.Name
	if vm.Alias != "" {
		name += " («" + clean(vm.Alias) + "»)"
	}
	cancel, stop := colors.accent("> [ Отмена ]"), "  [ Остановить ]"
	if confirmation.stop {
		cancel, stop = "  [ Отмена ]", colors.bad("> [ Остановить ]")
	}
	lines := []string{
		truncate(colors.accent("atrice "+version+" — "+vm.Name+": остановить ВМ?"), width), "",
		truncate(name+" выключится штатно вместе со шлюзом.", width),
		truncate("Сессии в госте завершатся; диск и настройки сохранятся.", width), "",
		truncate("  "+cancel+"   "+stop, width), "",
		truncate(colors.muted("←→ выбор   Enter подтвердить   Esc отмена"), width),
	}
	if height > 0 && len(lines) > height {
		lines = lines[:height]
	}
	return strings.Join(lines, "\r\n")
}

// aliasScreen спрашивает имя ВМ для списка прямо в кадре меню. Ошибка
// показывается под полем, и экран не уходит, пока имя не годится или
// пользователь не вернулся назад.
func aliasScreen(vm VM, console streams) (string, bool, error) {
	state := line{}.replace(vm.Alias)
	problem := ""
	for {
		height, width := terminalSize()
		lines := []string{
			truncate(colors.accent("atrice "+version+" — "+vm.Name+": имя в списке"), width), "",
			truncate("Имя  "+fieldText(state, width-6, false, true), width),
		}
		if problem != "" {
			lines = append(lines, truncate("     "+colors.bad(problem), width))
		} else {
			lines = append(lines, truncate(colors.muted("     до 32 символов, например «Проверка Git»; пустое имя убирает подпись"), width))
		}
		lines = append(lines, "", truncate(colors.muted("Enter сохранить   Esc назад"), width))
		if len(lines) > height {
			lines = lines[:height]
		}
		fmt.Fprint(console.output, clearFrame+strings.Join(lines, "\r\n"))
		data, err := readMenuInput()
		if err != nil {
			return "", false, err
		}
		switch decodeKey(data) {
		case keyEscape, keyDetach, keyInterrupt:
			return "", false, nil
		}
		updated, event := state.apply(data)
		state = updated
		problem = ""
		if event != eventSubmit {
			continue
		}
		alias := strings.TrimSpace(state.text())
		if !validAlias(alias) {
			problem = "имя длиннее 32 символов или содержит непечатаемые символы"
			continue
		}
		return alias, true, nil
	}
}

// nameScreen — строка ввода имени сессии. Enter сохраняет (пустое имя —
// «без имени»), Esc отменяет и ничего не меняет. Возвращает имя и признак
// подтверждения.
func nameScreen(title, purpose, initial string, console streams) (string, bool, error) {
	state := line{}.replace(initial)
	problem := ""
	for {
		height, width := terminalSize()
		lines := []string{
			truncate(colors.accent("atrice "+version+" — "+title), width), "",
			truncate(purpose, width), "",
			truncate("Имя  "+fieldText(state, width-6, false, true), width),
		}
		if problem != "" {
			lines = append(lines, truncate("     "+colors.bad(problem), width))
		} else {
			lines = append(lines, truncate(colors.muted("     до 48 символов, например «Аудит Git-шлюза»; пустое — без имени"), width))
		}
		lines = append(lines, "", truncate(colors.muted("Enter сохранить   Esc отмена"), width))
		if len(lines) > height {
			lines = lines[:height]
		}
		fmt.Fprint(console.output, clearFrame+strings.Join(lines, "\r\n"))
		data, err := readMenuInput()
		if err != nil {
			return "", false, err
		}
		switch decodeKey(data) {
		case keyEscape, keyDetach, keyInterrupt:
			return "", false, nil
		}
		updated, event := state.apply(data)
		state = updated
		problem = ""
		if event != eventSubmit {
			continue
		}
		name := trimName(state.text())
		if !validSessionName(name) {
			problem = "имя длиннее 48 символов или содержит непечатаемые символы"
			continue
		}
		return name, true, nil
	}
}

// saveAlias записывает имя ВМ для списка.
func saveAlias(vm VM, alias string) error {
	return os.WriteFile(filepath.Join(vm.Dir, "alias"), []byte(alias+"\n"), 0600)
}

// gitStatusLines спрашивает manage.sh о назначении и режиме шлюза: экран
// показывает ровно то, что печатает atrice git status, без токена.
func gitStatusLines(ctx context.Context, root, name string) []string {
	output, err := captureManageContext(ctx, root, "vm-git-status", map[string]string{"VM": name}, 60*time.Second)
	var lines []string
	for _, row := range strings.Split(strings.TrimRight(string(output), "\n"), "\n") {
		if row = strings.TrimSpace(clean(row)); row != "" {
			lines = append(lines, row)
		}
	}
	if err != nil {
		lines = append(lines, colors.bad("Статус не получен: "+clean(err.Error())))
	}
	return lines
}

// mirrorPublished сообщает, опубликовано ли зеркало хоста: пока оно есть,
// manage.sh не меняет назначение репозитория.
func mirrorPublished(vm VM) bool {
	_, err := os.Stat(filepath.Join(vm.Dir, "git-host-public", "current"))
	return err == nil
}

// gitScreen — экран /git: сверху статус и режим шлюза, ниже форма новой
// настройки или, при опубликованном зеркале, проверка того, что видит
// агент. Возвращает цель для запуска вне экрана или пустую строку.
func gitScreen(root string, vm VM, console streams) (string, error) {
	view := gitView{vm: vm, published: mirrorPublished(vm), form: newGitForm(vm.Git), feed: newKeyFeed(byteKeys)}
	// Статус читается с индикатором и прерывается Esc: это только чтение, и
	// ждать его до минуты без возможности уйти незачем.
	if err := runActivity(view.feed, console.output, func(line string) string {
		_, width := terminalSize()
		return truncate(colors.accent("atrice "+version+" — "+vm.Name+": Git-шлюз"), width) + "\r\n\r\n" +
			truncate(line, width) + "\r\n\r\n" + truncate(colors.muted("Esc — прервать и вернуться"), width)
	}, true, []string{"читается статус шлюза", "проверяется зеркало", "сверяется режим доступа"},
		func(ctx context.Context) error {
			view.status = gitStatusLines(ctx, root, vm.Name)
			return nil
		}); err != nil {
		return "", nil
	}
	for {
		height, width := terminalSize()
		fmt.Fprint(console.output, clearFrame+renderGitScreen(view, width, height))
		pressed := view.feed.next()
		data, err := pressed.data, pressed.err
		if err != nil {
			return "", err
		}
		if pressed.key == keyGitProjects {
			return "git-projects", nil
		}
		view.notice, view.outcome = "", nil
		if view.published {
			switch decodeKey(data) {
			case keyEscape, keyDetach, keyInterrupt, keyEndOfStream:
				return "", nil
			case keyUp:
				view.choice = moveCursor(view.choice, -1, 2)
			case keyDown:
				view.choice = moveCursor(view.choice, 1, 2)
			case keyEnter:
				if view.choice == 0 {
					return "vm-git-audit", nil
				}
				return "", nil
			}
			continue
		}
		var event formEvent
		view.form, event = view.form.apply(data)
		switch event {
		case formCancel:
			return "", nil
		case formSave:
			view = saveGit(root, view, console)
		}
	}
}

// gitView — всё, что рисует экран /git.
type gitView struct {
	vm        VM
	status    []string
	published bool
	choice    int
	form      gitForm
	notice    string
	// outcome — последние строки ответа manage.sh после попытки сохранить.
	outcome []string
	// feed — клавиши экрана: во время записи они читаются в фоне.
	feed *keyFeed
}

// saveGit проверяет форму и отдаёт настройку manage.sh. Токен уходит через
// отдельный дескриптор и после попытки забывается: при повторе его вводят
// заново, как и в atrice git.
func saveGit(root string, view gitView, console streams) gitView {
	form, ok := view.form.validate()
	view.form = form
	if !ok {
		view.notice = colors.bad("Не сохранено: исправьте поле, отмеченное красным.")
		return view
	}
	if !view.vm.Configured() {
		view.notice = colors.bad("Сначала настройте ВМ: /settings, пункт «Настроить».")
		return view
	}
	parsed, err := parseGit(form.options(view.vm.Name))
	if err != nil {
		view.notice = colors.bad("Не сохранено: " + err.Error())
		return view
	}
	// Запись идёт с индикатором поверх формы. Прервать её нельзя: manage.sh
	// меняет настройку шлюза, и оборванная на середине запись хуже долгой.
	draw := func(line string) string {
		height, width := terminalSize()
		shown := view
		shown.notice = line
		return renderGitScreen(shown, width, height)
	}
	var output []byte
	err = runActivity(view.feed, console.output, draw, false,
		[]string{"записывается настройка", "проверяется доступ к репозиторию", "перезапускается шлюз"},
		func(context.Context) error {
			var failure error
			output, failure = runManageSecret(root, parsed.target, parsed.environment, form.token.text(), 3*time.Minute)
			return failure
		})
	view.form.token = line{}
	view.outcome = tailLines(output, 4)
	if err != nil {
		view.notice = activity{}.finish("", errors.New("Не сохранено: "+clean(err.Error()))).line(time.Now())
		view.form.focus = fieldToken
		return view
	}
	// Новый статус — только чтение: его можно прервать, тогда на экране
	// остаётся прежний с пометкой.
	// Работа пишет в свою переменную: кадр индикатора читает view в это же
	// время, и общий срез был бы гонкой.
	var status []string
	if runActivity(view.feed, console.output, draw, true, []string{"читается новый статус шлюза"},
		func(ctx context.Context) error {
			status = gitStatusLines(ctx, root, view.vm.Name)
			return nil
		}) != nil {
		view.status = append(view.status, colors.muted("(статус не перечитан: проверка прервана)"))
	} else {
		view.status = status
	}
	view.notice = activity{}.finish("Сохранено.", nil).line(time.Now()) + " Esc — назад в настройки."
	view.form.focus = fieldCancel
	return view
}

// tailLines возвращает последние непустые строки вывода без управляющих
// символов.
func tailLines(output []byte, count int) []string {
	var lines []string
	for _, row := range strings.Split(string(output), "\n") {
		if row = strings.TrimSpace(clean(row)); row != "" {
			lines = append(lines, row)
		}
	}
	if len(lines) > count {
		lines = lines[len(lines)-count:]
	}
	return lines
}

// fieldText показывает значение поля в отведённой ширине. Токен заменяется
// точками, курсор у поля в фокусе виден инверсией.
func fieldText(state line, space int, mask, focused bool) string {
	runes := state.runes
	if mask {
		runes = []rune(strings.Repeat("•", len(state.runes)))
	}
	if space < 4 {
		space = 4
	}
	start := 0
	if state.cursor >= space {
		start = state.cursor - space + 1
	}
	end := start + space
	if end > len(runes) {
		end = len(runes)
	}
	if !focused {
		return string(runes[start:end])
	}
	before := string(runes[start:state.cursor])
	under, after := " ", ""
	if state.cursor < end {
		under = string(runes[state.cursor])
		after = string(runes[state.cursor+1 : end])
	}
	return before + "\x1b[7m" + under + "\x1b[27m" + after
}

// wrapped переносит пояснение по словам под поле: пример в конце подсказки
// не должен теряться за краем узкого окна.
func wrapped(indent, text string, width int, paint func(string) string) []string {
	space := width - visibleWidth(indent)
	if space < 10 {
		return []string{truncate(indent+paint(text), width)}
	}
	var lines []string
	current := ""
	for _, word := range strings.Fields(text) {
		if current != "" && visibleWidth(current)+1+visibleWidth(word) > space {
			lines = append(lines, truncate(indent+paint(current), width))
			current = ""
		}
		if current != "" {
			current += " "
		}
		current += word
	}
	if current != "" {
		lines = append(lines, truncate(indent+paint(current), width))
	}
	return lines
}

// gitHint — пример и пояснение к полю; показывается под полем в фокусе.
func gitHint(form gitForm, field gitField) string {
	switch field {
	case fieldProvider:
		return "←→ или пробел — выбрать; GitLab — для собственного сервера"
	case fieldOrigin:
		return "адрес сервера, например https://gitlab.example.com"
	case fieldRepository:
		if form.gitlab {
			return "группа/проект, например group/subgroup/project — без https:// и .git"
		}
		return "владелец/имя, например owner/name — без https:// и .git"
	case fieldAccess:
		return "чтение — агент только читает; запись — агент пушит в одну отдельную ветку"
	case fieldWriteBranch:
		return "ветка, куда пишет агент, например agent/task-1; main и master нельзя"
	case fieldReadBranches:
		return "необязательно: имя=ветка через запятую, например reference=release/test, docs=docs/main; " +
			"в госте ветка видна под именем слева"
	case fieldToken:
		return "отдельный токен только для этого репозитория; ввод скрыт, CLI его не сохраняет"
	}
	return ""
}

// gitLabel — подпись поля.
func gitLabel(form gitForm, field gitField) string {
	switch field {
	case fieldProvider:
		return "Провайдер"
	case fieldOrigin:
		return "Адрес GitLab"
	case fieldRepository:
		if form.gitlab {
			return "Проект"
		}
		return "Репозиторий"
	case fieldAccess:
		return "Доступ агента"
	case fieldWriteBranch:
		return "Ветка записи"
	case fieldReadBranches:
		return "Ветки чтения"
	case fieldToken:
		if form.gitlab {
			return "Токен GitLab"
		}
		return "Токен GitHub"
	}
	return ""
}

// pair рисует выбор из двух вариантов, отмечая выбранный скобками.
func pair(first, second string, secondChosen bool) string {
	if secondChosen {
		return "  " + first + "    " + colors.accent("["+second+"]")
	}
	return colors.accent("["+first+"]") + "    " + second + "  "
}

// renderGitScreen рисует экран /git целиком. Кадр не выше окна: при нехватке
// места сокращается статус, а не форма.
func renderGitScreen(view gitView, width, height int) string {
	if width < 20 {
		width = 20
	}
	form := view.form
	var body []string
	if view.published {
		body = append(body,
			truncate("Зеркало хоста опубликовано: пока оно включено, назначение репозитория не меняется.", width),
			truncate(colors.muted("Отключить зеркало: atrice git host-disable "+view.vm.Name), width), "")
		for index, label := range []string{"Проверить, что видно агенту (аудит зеркала)", "Назад в список"} {
			prefix := "  "
			if index == view.choice {
				prefix = colors.accent("> ")
			}
			body = append(body, truncate(prefix+label, width))
		}
		body = append(body, "", truncate(colors.muted("↑↓ выбор   Enter подтвердить   Esc назад"), width))
	} else {
		title := "Новая настройка"
		if view.vm.Git != nil {
			title = "Новая настройка (заменит текущую; токен нужно ввести заново)"
		}
		body = append(body, truncate(colors.accent(title), width))
		labelWidth := 14
		for _, field := range form.visibleFields() {
			if field == fieldSave || field == fieldCancel {
				continue
			}
			focused := field == form.focus
			marker := "  "
			if focused {
				marker = colors.accent("> ")
			}
			label := gitLabel(form, field)
			label += strings.Repeat(" ", labelWidth-visibleWidth(label))
			value := ""
			switch field {
			case fieldProvider:
				value = pair("github", "gitlab", form.gitlab)
			case fieldAccess:
				value = pair("только чтение", "чтение и запись", form.write)
			default:
				value = fieldText(*form.text(field), width-labelWidth-3, field == fieldToken, focused)
			}
			body = append(body, truncate(marker+label+value, width))
			indent := strings.Repeat(" ", labelWidth+2)
			if problem := form.problems[field]; problem != "" {
				body = append(body, wrapped(indent, problem, width, colors.bad)...)
			} else if focused {
				body = append(body, wrapped(indent, gitHint(form, field), width, colors.muted)...)
			}
		}
		save, cancel := "  [ Сохранить ]", "   [ Отмена ]"
		if form.focus == fieldSave {
			save = colors.accent("> [ Сохранить ]")
		}
		if form.focus == fieldCancel {
			cancel = colors.accent(" > [ Отмена ]")
		}
		body = append(body, "", truncate(save+cancel, width), "",
			truncate(colors.muted("↑↓ или Tab — поле   ←→ — вариант   Enter — дальше или подтвердить   Esc — назад"), width))
	}
	for _, row := range view.outcome {
		body = append(body, truncate(colors.muted(row), width))
	}
	body = append(body, truncate(view.notice, width))
	header := []string{truncate(colors.accent("atrice "+version+" — "+view.vm.Name+": Git-шлюз"), width), "",
		truncate(colors.accent("Сейчас    Ctrl+P проекты и ветки"), width)}
	room := height - len(header) - len(body) - 1
	status := view.status
	if room < 1 {
		room = 1
	}
	if len(status) > room {
		status = append(append([]string{}, status[:room-1]...), "…")
		if room == 1 {
			status = []string{"…"}
		}
	}
	lines := header
	for _, row := range status {
		lines = append(lines, truncate("  "+row, width))
	}
	lines = append(lines, "")
	lines = append(lines, body...)
	if height > 0 && len(lines) > height {
		lines = lines[:height]
	}
	return strings.Join(lines, "\r\n")
}

// menuHelp — справка меню: клавиши и команды строки со слешем.
func menuHelp() []string {
	lines := []string{
		"Список: ↑↓ — выбор ВМ, Enter — сессии ВМ, /quit или Ctrl+D — выход, Esc — назад.",
		"Enter только подтверждает подсвеченный пункт; одиночные буквы ничего не запускают.",
		"Вниз с последней ВМ открывает ввод в чате. Вверх возвращает к ВМ без отмены ответа.",
		"Из консоли, сессии и агента возвращает Ctrl+].",
		"",
		"/ открывает команды: начало имени сужает подсказки, Enter выполняет, Tab дописывает.",
		"Имя ВМ после команды выбирает другую ВМ: /settings vm-02.",
		"В русской раскладке слеш — та же клавиша (точка).",
		"",
	}
	nameWidth := 0
	for _, command := range menuCommands {
		if !command.hidden && len(command.name) > nameWidth {
			nameWidth = len(command.name)
		}
	}
	for _, command := range menuCommands {
		if !command.hidden {
			lines = append(lines, "  "+command.name+strings.Repeat(" ", nameWidth+2-len(command.name))+command.summary)
		}
	}
	lines = append(lines, "",
		"/settings: Enter открывает пункт, Esc возвращает к нему же. Остановка — последний",
		"пункт и спрашивает подтверждение; фокус на «Отмене».",
		"Сессии: / открывает действия — новая сессия, переименование, консоль, обновление.",
		"Прежние /git, /vm и /proxy работают в "+version+" и уйдут в следующей версии.")
	return lines
}

// helpScreen показывает справку меню до любой клавиши.
func helpScreen(console streams) error {
	height, width := terminalSize()
	lines := []string{truncate(colors.accent("atrice "+version+" — справка меню"), width), ""}
	for _, row := range menuHelp() {
		lines = append(lines, truncate(row, width))
	}
	lines = append(lines, "", truncate(colors.muted("Любая клавиша — назад"), width))
	if len(lines) > height {
		lines = lines[:height]
	}
	fmt.Fprint(console.output, clearFrame+strings.Join(lines, "\r\n"))
	_, err := readMenuKey()
	return err
}

// vmIndex находит ВМ по имени или подписи из списка.
func vmIndex(vms []VM, name string) int {
	for index, vm := range vms {
		if vm.Name == name {
			return index
		}
	}
	for index, vm := range vms {
		if vm.Alias != "" && vm.Alias == name {
			return index
		}
	}
	return -1
}

// vmNames — имена ВМ для дополнения аргумента команды.
func vmNames(vms []VM) []string {
	names := make([]string, 0, len(vms))
	for _, vm := range vms {
		names = append(names, vm.Name)
	}
	return names
}

// settingsEntry сообщает, открывает ли команда /settings, и с каких пунктов
// он начинается. Прежние имена — псевдонимы: /git и /proxy открывают
// /settings сразу на своём пункте (у ненастроенной ВМ прокси задаёт
// «Настроить»), и Esc из пункта возвращает в /settings.
func settingsEntry(name string) ([]string, bool) {
	switch name {
	case "/settings", "/vm":
		return nil, true
	case "/git":
		return []string{"vm-git-status"}, true
	case "/proxy":
		return []string{"vm-proxy", "vm-setup"}, true
	}
	return nil, false
}

// commandTarget — цель списка для команды строки.
func commandTarget(name string) string {
	switch name {
	case "/settings", "/vm":
		return "vm-settings"
	case "/git":
		return "vm-git-status"
	case "/proxy":
		return "vm-setup"
	case "/shell":
		return "vm-console"
	case "/claude":
		return "claude"
	case "/auth":
		return "claude-auth"
	}
	return ""
}
