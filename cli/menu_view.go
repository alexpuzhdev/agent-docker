package main

import (
	"strconv"
	"strings"
	"time"
)

// hints — подсказки под списком. Одиночные буквы ничего не запускают:
// случайно набранная буква, в том числе в русской раскладке, не должна
// останавливать ВМ или открывать консоль. Действия — в строке команд «/», как
// в Claude Code, настройки ВМ — в /settings.
var hints = []string{
	"↑↓ выбор   Enter сессии   Tab чаты   / команды и /settings   /quit выход",
}

// sessionHints — подсказки экрана сессий одного гостя. Enter только
// подтверждает подсвеченную сессию; новая сессия, переименование, обычная
// консоль и обновление — в меню действий «/».
var sessionHints = []string{
	"↑↓ выбор   Enter подключиться или продолжить   / действия   Esc назад",
}

// selectedLine описывает выбранную строку целиком: имя с его источником,
// статус и полный идентификатор — по нему, а не по имени, идут подключение
// и resume, и одинаковые имена так тоже различимы.
func selectedLine(vm VM, item sessionItem) string {
	name, source := item.itemName(vm.Labels)
	text := "выбрано: "
	if name == "" {
		text += "без имени"
	} else {
		text += "«" + name + "» (" + source + ")"
	}
	text += " · " + item.status() + "\n"
	if id := item.itemID(); id != "" {
		text += "  разговор " + id
	} else {
		text += "  разговор ещё неизвестен"
	}
	return text
}

// sessionAttachNote объясняет, почему к подключённой сессии возвращаются
// консолью: её клиент работает в консоли гостя и оболочку не отпускает.
const sessionAttachNote = "подсвеченная сессия уже подключена: Enter вернёт в неё консолью"

// menuAction — действие, выбранное клавишей в меню.
type menuAction string

const (
	actionNone         menuAction = ""
	actionQuit         menuAction = "quit"
	actionUp           menuAction = "up"
	actionDown         menuAction = "down"
	actionRefresh      menuAction = "refresh"
	actionCreate       menuAction = "create"
	actionHelp         menuAction = "help"
	actionOrchestrator menuAction = "orchestrator"
)

// navigation переводит нажатую клавишу в действие навигации. Букв здесь нет
// вовсе: прежние буквенные действия (s останавливала ВМ, d удаляла, c
// открывала консоль, q закрывала список, j и k двигали курсор) срабатывали
// от случайного нажатия, а в русской раскладке — от любого набранного слова.
// Курсор двигают стрелки, выход — /quit или системные Ctrl+C и Ctrl+D,
// обновление и создание — команды /refresh и /new.
func navigation(key rune) menuAction {
	switch key {
	case keyInterrupt, keyEndOfStream:
		return actionQuit
	case keyUp:
		return actionUp
	case keyDown:
		return actionDown
	}
	return actionNone
}

// moveCursor сдвигает курсор, останавливаясь на границах списка.
func moveCursor(current, delta, count int) int {
	if count == 0 {
		return 0
	}
	next := current + delta
	if next < 0 {
		return 0
	}
	if next >= count {
		return count - 1
	}
	return next
}

// selectVM находит строку гостя по имени. Выбор держится за имя, а не за
// номер строки: после создания, удаления или переименования гостя тот же
// номер указывал бы на другого, и возврат из консоли терял бы выбор.
func selectVM(vms []VM, name string, fallback int) int {
	for index, vm := range vms {
		if vm.Name == name {
			return index
		}
	}
	// Выбранного гостя в списке больше нет: курсор остаётся на том же месте,
	// прижатый к границам нового списка.
	return moveCursor(fallback, 0, len(vms))
}

// selectedName возвращает имя гостя под курсором; у пустого списка имени нет.
func selectedName(vms []VM, cursor int) string {
	if cursor < 0 || cursor >= len(vms) {
		return ""
	}
	return vms[cursor].Name
}

// consoleTrouble объясняет, почему обычную serial-консоль гостя сейчас
// открыть нельзя, или возвращает пустую строку, если открывать можно.
// Проверяются только настройка и запуск: консоль обязана работать и на
// старом образе, поэтому ни tmux, ни канал сессий, ни наличие агента здесь
// не учитываются. Неизвестное состояние контейнеров попыткой не считается
// запретом: отказ придёт от manage.sh и останется на экране.
func consoleTrouble(vm VM) string {
	if !vm.Configured() {
		return vm.Name + " ещё не настроена: atrice new " + vm.Name
	}
	if vm.StatusKnown && !vm.Running() {
		return vm.Name + " остановлена: сначала atrice up " + vm.Name
	}
	return ""
}

// claudeTrouble объясняет, почему запуск агента сейчас не пройдёт, или
// возвращает пустую строку. Решение принимается только по тому, что хост
// знает точно: настройка гостя и занятость консоли из отчёта канала.
// Живые сессии запуску не мешают — отсоединённый tmux консоль не занимает, —
// поэтому по ним ничего не запрещается: отказ придёт от гостя и останется
// на экране.
func claudeTrouble(vm VM) string {
	if !vm.Configured() {
		return vm.Name + " ещё не настроена: atrice new " + vm.Name
	}
	if vm.Live.consoleBusy() {
		return vm.Name + ": консоль гостя уже открыта, сначала выйдите из неё по Ctrl+]"
	}
	if trouble := shellTrouble(vm); trouble != "" {
		return trouble
	}
	return ""
}

// newSessionTrouble объясняет, почему новую сессию сейчас не создать, или
// возвращает пустую строку. Создание отправляет команду в оболочку гостя,
// поэтому занятая консоль — запрет: иначе команда ушла бы работающему в ней
// процессу как нажатия клавиш. Живые сессии сами по себе не мешают —
// отсоединённый tmux оболочку не занимает.
func newSessionTrouble(vm VM) string {
	if !vm.Configured() {
		return vm.Name + " ещё не настроена: atrice new " + vm.Name
	}
	if vm.StatusKnown && !vm.Running() {
		return vm.Name + " остановлена: сначала atrice up " + vm.Name
	}
	if vm.Live.consoleBusy() {
		return vm.Name + ": консоль гостя занята, выйдите из сессии в ней и повторите"
	}
	if trouble := shellTrouble(vm); trouble != "" {
		return trouble
	}
	return ""
}

// shellTrouble объясняет занятую serial-оболочку гостя и называет безопасный
// выход. Так выглядит гость, в котором приложение запустили прямо в консоли:
// консоль свободна, живых сессий канал не видит, но оболочка занята, и
// отправить в неё команду нельзя — она ушла бы приложению как нажатия.
// Завершать его за пользователя нельзя, поэтому путь один: войти обычной
// консолью и выйти из приложения штатно.
func shellTrouble(vm VM) string {
	if !vm.Live.shellWorking() {
		return ""
	}
	return vm.Name + ": на serial-оболочке работает приложение — войдите обычной консолью (/shell), " +
		"завершите его штатно, и оболочка вернёт приглашение"
}

// liveStateLine — строка состояния канала для экрана сессий. Состояние и
// подсказка показываются как есть: подсказку пишет сам канал, и у каждого
// состояния она своя.
func liveStateLine(vm VM) string {
	if vm.Live == nil {
		if vm.StatusKnown && !vm.Running() {
			return "канал не спрашивали: " + vm.Name + " остановлена, живых сессий нет"
		}
		return "канал не спрашивали"
	}
	line := "состояние канала: " + vm.Live.State
	// Пустой список — не доказательство того, что в госте ничего нет: агент,
	// запущенный прямо в serial-оболочке, сессией tmux не является и каналу не
	// виден. Состояние оболочки приходит отдельной читающей целью и говорит об
	// этом прямо, не выдумывая сессий.
	switch {
	case vm.Live.shellWorking():
		line += "; на serial-оболочке работает приложение"
	case vm.Live.Shell == shellReady:
		line += "; оболочка гостя ждёт ввод"
	}
	if vm.Live.directWorks() {
		// Прямой путь независим от serial: Enter и новая сессия работают и при занятой
		// оболочке, поэтому про это стоит сказать прямо.
		line += "; прямой вход в сессии доступен"
	}
	return line
}

// liveSessions — живые сессии гостя из отчёта канала. Пустой список значит,
// что подтверждать Enter нечего: ни ВМ, ни Claude он сам не запускает.
func liveSessions(vm VM) []LiveSession {
	if vm.Live == nil {
		return nil
	}
	return vm.Live.Sessions
}

// selectSession держит выбор за именем сессии: список перечитывается из
// канала, и после обновления тот же номер строки указывал бы на другую
// сессию, а подтверждение Enter открывало бы не ту.
func selectSession(sessions []LiveSession, name string, fallback int) int {
	for index, session := range sessions {
		if session.Name == name {
			return index
		}
	}
	return moveCursor(fallback, 0, len(sessions))
}

// attached сообщает, подключён ли к подсвеченной сессии клиент. Подключённая
// сессия занимает оболочку гостя, и вернуться в неё можно только консолью.
func attached(sessions []LiveSession, cursor int) bool {
	return cursor >= 0 && cursor < len(sessions) && sessions[cursor].Attached
}

// selectedSession возвращает имя подсвеченной сессии; у пустого списка
// подсвечивать нечего, и имени нет.
func selectedSession(sessions []LiveSession, cursor int) string {
	if cursor < 0 || cursor >= len(sessions) {
		return ""
	}
	return sessions[cursor].Name
}

// sessionRows собирает таблицу экрана сессий: живые сессии и завершённые
// разговоры с явным статусом. Имя — заданное пользователем, иначе имя
// сессии tmux; разговоры с одинаковым именем различает колонка РАЗГОВОР.
func sessionRows(vm VM, now time.Time) [][]string {
	items := sessionItems(vm)
	rows := make([][]string, 0, len(items))
	for _, item := range items {
		status := item.status()
		if item.live != nil {
			status = colors.good(status)
		} else {
			status = colors.muted(status)
		}
		name, place, conversation, age := "без имени", "—", "—", "—"
		if item.live != nil {
			name = item.live.Name
			if item.live.Command != "" {
				place = item.live.Command
			}
			if item.live.Created != 0 {
				age = humanAge(time.Unix(item.live.Created, 0).UTC(), now)
			}
		}
		if given, _ := item.itemName(vm.Labels); given != "" {
			name = given
		}
		if id := item.itemID(); id != "" {
			conversation = shortID(id)
		}
		if item.conversation != nil {
			place = homeDir(item.conversation.Dir)
			if item.live == nil && item.conversation.Updated != 0 {
				age = humanAge(time.Unix(item.conversation.Updated, 0).UTC(), now)
			}
		}
		rows = append(rows, []string{status, name, place, conversation, age})
	}
	return rows
}

// sessionHeaders — заголовки таблицы экрана сессий.
var sessionHeaders = []string{"СТАТУС", "ИМЯ", "КАТАЛОГ", "РАЗГОВОР", "ВРЕМЯ"}

// sessionWindowLimit — сколько строк сессий видно одновременно. Это предел
// только показа: загруженная история и выбор не урезаются, окно прокручивается
// вслед за курсором. В низком окне строк меньше.
const sessionWindowLimit = 10

// renderSessions рисует экран живых сессий одного гостя. Всё на нём приходит
// из канала: состояние и подсказка — как есть, список — таблицей с курсором.
// Старый образ, пустой список и отказ канала различаются текстом состояния, а
// не одинаково пустой таблицей.
func renderSessions(vm VM, cursor int, notice string, width, height int, now time.Time) string {
	return renderSessionsFrame(vm, cursor, true, notice, width, height, now)
}

// renderSessionsFrame — кадр экрана сессий. Окно таблицы стоит там, где
// курсор; highlight показывает выбранную строку и её карточку — во время
// опроса их нет, но окно не прыгает к началу списка.
func renderSessionsFrame(vm VM, cursor int, highlight bool, notice string, width, height int,
	now time.Time) string {
	if width < 20 {
		width = 20
	}
	top := []string{
		truncate(colors.accent("atrice "+version+" — "+vm.Name+": живые сессии и история"), width),
		truncate(colors.muted(liveStateLine(vm)), width),
	}
	if text := historyLine(vm); text != "" {
		top = append(top, truncate(colors.muted(text), width))
	}
	if vm.Live != nil && vm.Live.Hint != "" {
		top = append(top, truncate(colors.muted(vm.Live.Hint), width))
	}
	if vm.Live != nil && vm.Live.Detail != "" {
		top = append(top, truncate(colors.muted(vm.Live.Detail), width))
	}
	top = append(top, "")
	var bottom []string
	if item, ok := selectedItem(sessionItems(vm), cursor); ok && highlight {
		bottom = append(bottom, "")
		for _, row := range strings.Split(selectedLine(vm, item), "\n") {
			bottom = append(bottom, truncate(colors.muted(row), width))
		}
	}
	if highlight && attached(liveSessions(vm), cursor) {
		bottom = append(bottom, "", truncate(colors.muted(sessionAttachNote), width))
	}
	if vm.Live != nil && vm.Live.consoleBusy() {
		bottom = append(bottom, "", truncate(colors.muted("консоль гостя сейчас занята"), width))
	}
	bottom = append(bottom, "")
	for _, hint := range sessionHints {
		if item, ok := selectedItem(sessionItems(vm), cursor); ok && item.status() == statusOffline && vm.Live.directWorks() {
			hint = "Enter возобновить разговор в новой сессии   / действия   Esc назад"
		}
		bottom = append(bottom, truncate(colors.muted(hint), width))
	}
	bottom = append(bottom, truncate(notice, width))
	// room — строки кадра под таблицу; 0 — высота окна неизвестна и место не
	// ограничено. В очень низком окне под таблицу остаются хотя бы шапка и
	// строка курсора.
	room := 0
	if height > 0 {
		room = height - len(top) - len(bottom)
		if room < 2 {
			room = 2
		}
	}
	lines := append(top, sessionTable(vm, cursor, highlight, width, room, now)...)
	lines = append(lines, bottom...)
	// Низкое окно обрезается: прокрутка сдвинула бы состояние канала за край.
	if height > 0 && len(lines) > height {
		lines = lines[:height]
	}
	return strings.Join(lines, "\r\n")
}

// sessionTable — шапка таблицы сессий и видимое окно её строк: не больше
// sessionWindowLimit и не больше, чем помещается в room строк кадра. Если
// видны не все сессии, под окном стоит строка с номерами видимых.
func sessionTable(vm VM, cursor int, highlight bool, width, room int, now time.Time) []string {
	rows := sessionRows(vm, now)
	if len(rows) == 0 {
		return []string{truncate("  "+liveText(vm), width)}
	}
	// Как в /settings: акцентом выделены маркер «>» и имя выбранной сессии,
	// остальные имена — обычным текстом; статусы сохраняют свои цвета.
	if highlight && cursor >= 0 && cursor < len(rows) {
		rows[cursor][1] = colors.accent(rows[cursor][1])
	}
	table := strings.Split(strings.TrimRight(renderTable(sessionHeaders, rows), "\n"), "\n")
	body := table[1:]
	visible := len(body)
	if visible > sessionWindowLimit {
		visible = sessionWindowLimit
	}
	// room — место под шапку, строки и, если нужна, строку номеров; без
	// высоты окна (height 0) место не ограничено.
	if room > 0 {
		if space := room - 1; space < visible {
			visible = space
		}
	}
	if visible < len(body) && room > 0 && visible > room-2 {
		visible = room - 2
	}
	if visible < 1 {
		visible = 1
	}
	start := windowStart(cursor, visible, len(body))
	lines := []string{truncate("  "+table[0], width)}
	for index := start; index < len(body) && index < start+visible; index++ {
		prefix := "  "
		if highlight && index == cursor {
			prefix = colors.accent("> ")
		}
		lines = append(lines, truncate(prefix+body[index], width))
	}
	if visible < len(body) {
		last := start + visible
		if last > len(body) {
			last = len(body)
		}
		lines = append(lines, truncate(colors.muted("  сессии "+strconv.Itoa(start+1)+"–"+strconv.Itoa(last)+
			" из "+strconv.Itoa(len(body))+" · ↑↓ прокручивают список"), width))
	}
	return lines
}

// renderSessionsProbe — кадр экрана сессий во время опроса. Если список уже
// был показан, он остаётся на месте, а индикатор занимает строку сообщения;
// при первом входе под заголовком стоит только индикатор. Подсказка отмены
// видна всегда: опрос может идти долго.
func renderSessionsProbe(vm VM, name, line string, cursor, width, height int) string {
	if vm.Name != "" {
		return renderSessionsFrame(vm, cursor, false, line+colors.muted("  · Esc — прервать"), width, height,
			time.Now())
	}
	if width < 20 {
		width = 20
	}
	lines := []string{
		truncate(colors.accent("atrice "+version+" — "+name+": живые сессии"), width),
		"",
		truncate(line, width),
		"",
		truncate(colors.muted("Esc — прервать и вернуться в список"), width),
	}
	if height > 0 && len(lines) > height {
		lines = lines[:height]
	}
	return strings.Join(lines, "\r\n")
}

// pauseAfter решает, задержать ли экран после выполнения цели. Удачную
// сессию задерживать нечем: из неё выходят по Ctrl+], и список открывается
// сразу. Отказ, наоборот, остаётся на экране — иначе сообщение о занятой
// консоли или несовместимом образе исчезло бы вместе с кадром списка.
func pauseAfter(target string, ok bool) bool {
	return !sessionTargets[target] || !ok
}

// windowStart выбирает начало видимого окна так, чтобы курсор оставался внутри.
func windowStart(cursor, visible, count int) int {
	if visible <= 0 || count <= visible {
		return 0
	}
	start := cursor - visible/2
	if start < 0 {
		start = 0
	}
	if start > count-visible {
		start = count - visible
	}
	return start
}

// renderMenu строит кадр меню. Строки разделяются \r\n: терминал находится в
// неформатированном режиме и сам каретку не возвращает.
func renderMenu(vms []VM, cursor, width, height int, root, notice string, now time.Time) string {
	return renderMenuWith(vms, cursor, width, height, root, notice, commandPrompt{}, now)
}

// renderMenuWith строит кадр меню вместе со строкой команд. Открытая строка
// заменяет подсказки клавиш своими подсказками и стоит последней строкой
// кадра; кадр по-прежнему не выше окна, поэтому прокрутка его не копит.
func renderMenuWith(vms []VM, cursor, width, height int, root, notice string,
	prompt commandPrompt, now time.Time) string {
	if width < 20 {
		width = 20
	}
	footer := make([]string, 0, len(hints)+1)
	if prompt.open {
		footer = commandFooter(prompt, notice, width)
	} else {
		for _, hint := range hints {
			footer = append(footer, truncate(colors.muted(hint), width))
		}
		footer = append(footer, truncate(notice, width))
	}
	// Как в /settings: акцентом выделены маркер «>» и имя выбранной ВМ,
	// остальные имена — обычным текстом; статусы сохраняют свои цвета.
	rows := make([][]string, 0, len(vms))
	for index, vm := range vms {
		row := vmRow(vm, now)
		if index != cursor {
			row[0] = vmLabel(vm)
		}
		rows = append(rows, row)
	}
	table := strings.Split(strings.TrimRight(renderTable(listHeaders, rows), "\n"), "\n")
	header := table[0]
	body := table[1:]
	if len(vms) == 0 {
		body = []string{"гостей нет, создайте первого: /new"}
	}
	// Кадр занимает ровно height строк: заголовок, корень, пустая строка,
	// шапка таблицы, список, пустая строка и подвал — подсказки со строкой
	// сообщения или открытая строка команд.
	visible := height - (5 + len(footer))
	if visible < 1 {
		visible = 1
	}
	start := windowStart(cursor, visible, len(body))
	lines := []string{
		truncate(colors.accent("atrice "+version+" — agent-docker"), width),
		truncate(colors.muted(root), width),
		"",
		truncate("  "+header, width),
	}
	for index := start; index < len(body) && index < start+visible; index++ {
		prefix := "  "
		if index == cursor && len(vms) > 0 {
			prefix = colors.accent("> ")
		}
		lines = append(lines, truncate(prefix+body[index], width))
	}
	lines = append(lines, "")
	lines = append(lines, footer...)
	// В очень низком окне кадр обрезается: прокрутка терминала сдвинула бы
	// верх списка за край экрана. Строку команд обрезка не трогает — без неё
	// нельзя ни набрать команду, ни закрыть строку.
	if len(lines) > height {
		if prompt.open && height > 0 {
			lines = append(lines[:height-1], lines[len(lines)-1])
		} else {
			lines = lines[:height]
		}
	}
	return strings.Join(lines, "\r\n")
}
