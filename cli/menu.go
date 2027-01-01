package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// terminal переключает режим ввода через stty: меню читает отдельные
// клавиши, а запущенные из него команды получают обычный терминал.
type terminal struct {
	saved     string
	screen    io.Writer
	alternate bool
}

// openTerminal запоминает режим терминала и включает неформатированный ввод.
func openTerminal() (*terminal, error) {
	saved, err := stty("-g")
	if err != nil {
		return nil, fmt.Errorf("не удалось прочитать режим терминала: %w", err)
	}
	console := &terminal{saved: saved}
	if err := console.raw(); err != nil {
		return nil, err
	}
	return console, nil
}

func (console *terminal) raw() error {
	if _, err := stty("raw", "-echo"); err != nil {
		return fmt.Errorf("не удалось переключить терминал: %w", err)
	}
	return nil
}

// drain выбрасывает ввод, накопившийся за время работы команды. Пока список
// ждал Enter, лишние клавиши доставались этому ожиданию; без паузы их никто
// не читает, и нажатое в консоли гостя после Ctrl+] сработало бы действием
// над гостем. Отказ stty здесь безвреден: тогда ввод просто остаётся как был.
func (console *terminal) drain() {
	if _, err := stty("min", "0", "time", "0"); err != nil {
		return
	}
	defer stty("min", "1", "time", "0")
	buffer := make([]byte, 4096)
	for {
		count, err := os.Stdin.Read(buffer)
		if err != nil || count == 0 {
			return
		}
	}
}

func (console *terminal) cooked() {
	if console.saved != "" {
		stty(strings.Fields(console.saved)...)
	}
}

func (console *terminal) enterScreen() {
	if console.screen != nil && !console.alternate {
		fmt.Fprint(console.screen, "\x1b[?1049h")
		console.alternate = true
	}
}

func (console *terminal) leaveScreen() {
	if console.alternate {
		fmt.Fprint(console.screen, "\x1b[?1049l")
		console.alternate = false
	}
}

// stty выполняет команду над текущим терминалом.
func stty(args ...string) (string, error) {
	command := exec.Command("stty", args...)
	command.Stdin = os.Stdin
	output, err := command.Output()
	return strings.TrimSpace(string(output)), err
}

// terminalSize возвращает размер окна, подставляя обычные 24x80 при отказе.
func terminalSize() (int, int) {
	output, err := stty("size")
	if err == nil {
		fields := strings.Fields(output)
		if len(fields) == 2 {
			height, heightErr := strconv.Atoi(fields[0])
			width, widthErr := strconv.Atoi(fields[1])
			if heightErr == nil && widthErr == nil && height > 4 && width > 20 {
				return height, width
			}
		}
	}
	return 24, 80
}

// interactive сообщает, подключён ли к вводу терминал. Признака символьного
// устройства мало: /dev/null тоже символьное, поэтому режим запрашивается у
// самого терминала, иначе atrice </dev/null падал бы вместо показа справки.
func interactive() bool {
	info, err := os.Stdin.Stat()
	if err != nil || info.Mode()&os.ModeCharDevice == 0 {
		return false
	}
	_, err = stty("-g")
	return err == nil
}

// readBytes читает очередную порцию ввода терминала.
func readBytes() ([]byte, error) {
	buffer := make([]byte, 4096)
	count, err := os.Stdin.Read(buffer)
	if err != nil {
		return nil, err
	}
	if count == 0 {
		return nil, io.EOF
	}
	return buffer[:count], nil
}

// readMenuKey читает очередную клавишу экранов списка и сессий. Отдельная
// переменная нужна тестам: они подают последовательность клавиш без tty.
var readMenuKey = readKey

// readKey читает одну клавишу. Разбор отдан decodeKey: клавиша приводится к
// руне, и русская буква не распадается на байты.
func readKey() (rune, error) {
	data, err := readBytes()
	if err != nil {
		return 0, err
	}
	return decodeKey(data), nil
}

// sessionTargets — цели, после которых список открывается сразу, без запроса
// Enter. Из консоли гостя и из агента выходят по Ctrl+], и ещё одно нажатие
// мешало бы сразу перейти к следующему гостю. Вывод читающих целей, наоборот,
// нужно успеть прочитать, поэтому для них пауза остаётся.
var sessionTargets = map[string]bool{"vm-console": true, "claude": true,
	"vm-session-open": true, "vm-session-claude": true,
	"vm-session-new": true, "vm-session-direct": true, "vm-session-resume": true}

type menuInventory struct {
	vms []VM
	err error
}

// menuKey — прочитанный ввод: клавиша для списка и сами байты для строки
// команд, которой нужна вставка целиком.
type menuKey struct {
	key  rune
	data []byte
	err  error
}

func fetchMenuInventory(root string, console streams) <-chan menuInventory {
	result := make(chan menuInventory, 1)
	go func() {
		vms, err := inventory(root, console)
		result <- menuInventory{vms: vms, err: err}
	}()
	return result
}

func fetchMenuKey() <-chan menuKey {
	result := make(chan menuKey, 1)
	go func() {
		data, err := readMenuInput()
		result <- menuKey{key: decodeKey(data), data: data, err: err}
	}()
	return result
}

// runMenu показывает список окружений и выполняет над ними действия.
// Без терминала меню открыть нельзя, поэтому печатается справка.
func runMenu(root string, console streams, chats bool) int {
	if !interactive() {
		fmt.Fprint(console.output, helpText)
		return 0
	}
	screen, err := openTerminal()
	if err != nil {
		fmt.Fprintln(console.errors, err)
		return 1
	}
	defer screen.cooked()
	if file, ok := console.output.(*os.File); ok && os.Getenv("TERM") != "dumb" {
		if info, err := file.Stat(); err == nil && info.Mode()&os.ModeCharDevice != 0 {
			screen.screen = file
		}
	}
	screen.enterScreen()
	defer screen.leaveScreen()
	// Анимация только в альтернативном экране: там тики перерисовывают кадр
	// на месте и ничего не оставляют в прокрутке терминала.
	screenMotion = screen.alternate
	defer func() { screenMotion = false }()
	return startMenu(root, console, screen, chats)
}

func startMenu(root string, console streams, screen menuTerminal, chats bool) int {
	// Пока открыто меню, сообщения о недоступном docker не портят кадр:
	// их место занимает строка состояния под списком.
	quiet := streams{input: console.input, output: console.output, errors: io.Discard}
	launcher := menuLauncher{root: root, console: console, quiet: quiet, screen: screen}
	settings := settingsScreen{launcher: launcher}
	cursor := 0
	chosen := ""
	notice := ""
	vms, err := loadVMs(stateRoot(root))
	if err != nil {
		notice = err.Error()
	}
	var starting <-chan menuInventory
	if chats && len(vms) > 0 {
		starting = consoleInventory(root, quiet)
		var deadline <-chan time.Time
		if interactive() {
			deadline = time.After(120 * time.Millisecond)
		}
		select {
		case list := <-starting:
			starting = nil
			if len(list.vms) > 0 {
				vms = list.vms
				for i, vm := range vms {
					if vm.Running() {
						cursor = i
						break
					}
				}
			}
		case <-deadline:
		}
	}
	chosen = selectedName(vms, cursor)
	refresh := true
	forceRefresh := false
	var pending <-chan menuInventory
	var input <-chan menuKey
	var prompt commandPrompt
	resize := make(chan os.Signal, 1)
	signal.Notify(resize, syscall.SIGWINCH)
	defer signal.Stop(resize)
	var chat menuChat
	chat.load(root)
	defer chat.close()
	// updating — индикатор фонового обновления статусов. Тик только
	// перерисовывает кадр: новых опросов docker он не начинает.
	var updating activity
	var tick <-chan time.Time
	ticker := time.NewTicker(activityFrame)
	defer ticker.Stop()
	if chats && chosen != "" {
		panel := dialogPanel{guest: chosen, names: vmNames(vms)}
		choice, err := panel.consoleHome(root, vms[cursor], console, quiet, starting)
		if errors.Is(err, io.EOF) {
			return 0
		}
		if err != nil {
			fmt.Fprintln(console.errors, err)
			return 1
		}
		chosen = panel.guest
		cursor = selectVM(vms, chosen, cursor)
		if panel.settings {
			notice, err = settings.open(chosen, nil)
			if errors.Is(err, io.EOF) {
				return 0
			}
			if err != nil {
				notice = plainText(err.Error())
			}
		}
		if panel.orchestrator {
			chat.focus()
			notice = chat.problem
		}
		if choice.target != "" {
			if vm, found := menuVM(root, chosen, quiet, false); found {
				notice, err = launcher.launch(vm, choice.target, choice.session, choice.environment())
				if err != nil {
					fmt.Fprintln(console.errors, err)
					return 1
				}
			}
		}
	}
	onlyRepaint := false
	for {
		if refresh && pending == nil {
			if forceRefresh {
				channelCache.clear()
				forceRefresh = false
			}
			pending = fetchMenuInventory(root, quiet)
			updating = startActivity(time.Now(), "обновляются статусы ВМ", "опрашиваются каналы сессий",
				"проверяются оболочки гостей")
			refresh = false
		}
		tick = nil
		if (pending != nil || chat.done != nil) && screenMotion {
			tick = ticker.C
		}
		height, width := terminalSize()
		status := notice
		if status == "" && pending != nil {
			status = updating.line(time.Now())
		}
		frame := chat.frame(vms, cursor, width, height, status, prompt)
		if onlyRepaint {
			repaint(console.output, frame)
		} else {
			fmt.Fprint(console.output, clearFrame+frame)
		}
		if chat.focused {
			fmt.Fprint(console.output, chat.view.cursorPosition())
		}
		onlyRepaint = false
		if input == nil {
			input = fetchMenuKey()
		}
		var key rune
		var data []byte
		select {
		case <-resize:
			continue
		case <-tick:
			onlyRepaint = true
			continue
		case tools := <-chat.opening:
			chat.opening = nil
			chat.view.session.tools = tools
			chat.view.notice = ""
			if chat.submitOnOpen {
				chat.submitOnOpen = false
				chat.submit()
			}
			continue
		case err := <-chat.done:
			chat.finish(err)
			continue
		case snapshot := <-pending:
			pending = nil
			if !refresh {
				if snapshot.err != nil {
					notice = updating.finish("", snapshot.err).line(time.Now())
				} else {
					if notice == "" {
						notice = updating.finish("статусы обновлены", nil).line(time.Now())
					}
					vms = snapshot.vms
					cursor = selectVM(vms, chosen, cursor)
					chosen = selectedName(vms, cursor)
				}
			}
			continue
		case event := <-input:
			input = nil
			if event.err != nil {
				return 0
			}
			key, data = event.key, event.data
		}
		if chat.focused {
			if err := chat.handle(menuKey{key: key, data: data}, console); err != nil {
				return 0
			}
			continue
		}
		notice = ""
		// Строка команд забирает ввод целиком, пока открыта: буквы в ней —
		// текст команды, а не сокращения списка. Набор ничего не спрашивает
		// у docker, поэтому кадр перерисовывается сразу.
		var request *commandRequest
		if prompt.open {
			prompt, request = prompt.apply(data, vmNames(vms))
			if request == nil {
				continue
			}
			if request.problem != "" {
				notice = request.problem
				continue
			}
		} else if key == '/' || key == '.' {
			// В русской раскладке клавиша слеша печатает точку.
			prompt = prompt.opened()
			continue
		}
		action := navigation(key)
		target := ""
		workspace := request == nil && key == keyTab || request != nil && request.command.name == "/chats"
		enter := key == keyEnter || workspace
		if request != nil {
			action, target, enter = actionNone, commandTarget(request.command.name), false
			switch request.command.name {
			case "/quit":
				action = actionQuit
			case "/refresh":
				action = actionRefresh
			case "/import":
				if err := screen.outside(console, "vm-import", func() bool { return portableTarget(root, "", console) }); err != nil {
					fmt.Fprintln(console.errors, err)
					return 1
				}
				refresh = true
				continue
			case "/new":
				action = actionCreate
			case "/help":
				action = actionHelp
			case "/orchestrator":
				action = actionOrchestrator
			case "/bot":
				if err := botScreen(console); err != nil {
					return 0
				}
				continue
			case "/sessions", "/chats":
				enter = true
			}
			if len(request.args) == 1 {
				index := vmIndex(vms, request.args[0])
				if index < 0 {
					notice = "ВМ " + clean(request.args[0]) + " нет в списке"
					continue
				}
				cursor = index
				chosen = selectedName(vms, cursor)
			}
		}
		switch action {
		case actionQuit:
			return 0
		case actionUp:
			cursor = moveCursor(cursor, -1, len(vms))
			chosen = selectedName(vms, cursor)
			continue
		case actionDown:
			if cursor >= len(vms)-1 {
				chat.focus()
				continue
			}
			cursor = moveCursor(cursor, 1, len(vms))
			chosen = selectedName(vms, cursor)
			continue
		case actionRefresh:
			// Обновление спрашивает канал заново, не дожидаясь срока.
			forceRefresh = true
			refresh = true
			continue
		case actionCreate:
			refresh = true
			if err := screen.outside(console, "", func() bool { createVM(root, console); return true }); err != nil {
				fmt.Fprintln(console.errors, err)
				return 1
			}
			continue
		case actionOrchestrator:
			if err := orchestratorScreen(root, console); err != nil {
				return 0
			}
			chat.load(root)
			continue
		case actionHelp:
			if err := helpScreen(console); err != nil {
				return 0
			}
			continue
		}
		if target == "" && !enter {
			continue
		}
		if len(vms) == 0 {
			notice = "сначала создайте ВМ: /new"
			continue
		}
		refresh = true
		selected := vms[cursor]
		chosen = selected.Name
		if !enter {
			fresh, found := menuVM(root, chosen, quiet, false)
			if !found {
				notice = chosen + " больше нет в списке"
				continue
			}
			selected = fresh
		}
		if request != nil {
			if start, opens := settingsEntry(request.command.name); opens {
				message, err := settings.open(selected.Name, start)
				if err != nil {
					var failure terminalFailure
					if errors.As(err, &failure) {
						fmt.Fprintln(console.errors, err)
						return 1
					}
					// Конец ввода внутри /settings закрывает меню, как и в
					// списке; ВМ при этом не трогается.
					return 0
				}
				notice = message
				continue
			}
		}
		session := ""
		var extra map[string]string
		if enter {
			// Enter — подтверждение подсвеченного пункта, и только оно: на
			// списке ВМ он выбирает ВМ и показывает её живые сессии. Ни ВМ,
			// ни агента Enter сам не запускает и оболочку не открывает —
			// вслепую запущенный агент получал отказ занятой оболочки, и
			// вход срывался именно так.
			panel := dialogPanel{guest: selected.Name}
			var choice sessionChoice
			if workspace {
				panel.names = vmNames(vms)
				choice, err = panel.chooseConsole(root, console, quiet)
			} else {
				choice, err = panel.run(root, console, quiet)
			}
			chosen = panel.guest
			cursor = selectVM(vms, chosen, cursor)
			selected = vms[cursor]
			if errors.Is(err, io.EOF) {
				return 0
			}
			if err != nil {
				fmt.Fprintln(console.errors, err)
				return 1
			}
			if panel.settings {
				notice, err = settings.open(chosen, nil)
				if errors.Is(err, io.EOF) {
					return 0
				}
				if err != nil {
					notice = plainText(err.Error())
				}
				continue
			}
			if panel.orchestrator {
				chat.focus()
				if chat.problem != "" {
					notice = chat.problem
				}
				continue
			}
			if choice.target == "" {
				continue
			}
			target, session, extra = choice.target, choice.session, choice.environment()
			if fresh, found := menuVM(root, selected.Name, quiet, false); found {
				selected = fresh
			}
		}
		message, err := launcher.launch(selected, target, session, extra)
		if err != nil {
			fmt.Fprintln(console.errors, err)
			return 1
		}
		notice = message
	}
}

// sessionsScreen показывает живые сессии выбранного гостя и возвращает цель
// manage.sh вместе с выбранной сессией, или пустую цель, если пользователь
// вернулся в список. Данные только из канала: экран перечитывает их при
// входе и по пункту «Обновить список».
//
// Enter здесь подтверждает подсвеченную сессию и подключается к ней целью
// vm-session-open, которая несёт имя сессии в RESUME. Пустой список
// подтверждать нечего, и Enter тогда не делает ничего: ни ВМ, ни агента он не
// запускает. Новая сессия, переименование, обычная консоль и обновление —
// пункты меню «/»; одиночные буквы на этом экране ничего не делают.
func sessionsScreen(root, name string, console, quiet streams) (string, string, error) {
	choice, err := sessionsScreenChoice(root, name, console, quiet)
	return choice.target, choice.session, err
}

// sessionChoice — что выбрано на экране сессий: цель manage.sh, имя живой
// сессии и, для возобновления, точный разговор с его каталогом.
type sessionChoice struct {
	target       string
	session      string
	conversation string
	dir          string
	// created и title — разговор новой сессии и его имя для claude
	// --session-id и --name.
	created string
	title   string
}

// environment — переменные выбора для цели manage.sh.
func (choice sessionChoice) environment() map[string]string {
	if choice.created != "" {
		return map[string]string{"SESSION_ID": choice.created, "SESSION_TITLE": choice.title}
	}
	if choice.conversation == "" {
		return nil
	}
	return map[string]string{"CONVERSATION": choice.conversation, "CONVERSATION_DIR": choice.dir}
}

// sessionsScreenChoice — экран живых сессий и истории разговоров гостя.
// Курсор держится за ключом строки: за именем сессии tmux или за точным
// идентификатором разговора, поэтому одинаковые имена не путаются, а
// закрытая сессия остаётся под курсором завершённым разговором.
func sessionsScreenChoice(root, name string, console, quiet streams) (sessionChoice, error) {
	panel := dialogPanel{guest: name}
	return panel.run(root, console, quiet)
}

func (panel *dialogPanel) run(root string, console, quiet streams) (sessionChoice, error) {
	name := panel.guest
	positions := make(map[string]dialogPosition)
	var pages []string
	var instance os.FileInfo
	cursor := 0
	chosen := ""
	notice := panel.notice
	panel.notice = ""
	var vm VM
	var items []sessionItem
	autoRefresh := !panel.picking && runtime.GOOS == "linux" && interactive()
	var nextProbe time.Time
	idle := false
	feed := newKeyFeed(runeKeys)
	if panel.active() {
		feed = newKeyFeed(byteKeys)
	}
	// probe перечитывает гостя с индикатором. Опрос канала — до трёх целей
	// manage.sh и история, и раньше экран всё это время стоял без движения и
	// без ответа на клавиши. Теперь Esc прерывает опрос и возвращает в
	// список, а прочие нажатия достаются экрану после опроса.
	probe := func(phrases ...string) (VM, bool, error) {
		var fresh VM
		found := false
		output := console.output
		if idle {
			output = io.Discard
		}
		err := runActivity(feed, output, func(line string) string {
			height, width := terminalSize()
			return renderSessionsProbe(vm, name, line, cursor, width, height)
		}, true, phrases, func(ctx context.Context) error {
			fresh, found = namedVMContext(ctx, root, name, quiet)
			if found && fresh.Running() && ctx.Err() == nil {
				mark := ""
				if len(pages) > 0 {
					mark = pages[len(pages)-1]
				}
				fresh.History = readHistoryPage(ctx, root, name, mark)
				fresh.History.Number = len(pages) + 1
			}
			if found {
				current, err := os.Stat(fresh.Dir)
				if err != nil || instance != nil && !os.SameFile(instance, current) {
					return errors.New("экземпляр ВМ изменился")
				}
				instance = current
				fresh.Labels = adoptLabels(fresh)
			}
			return nil
		})
		return fresh, found, err
	}
	refresh := true
	for {
		if refresh {
			fresh, found, err := probe("опрашивается канал сессий", "читается история разговоров",
				"проверяется прямой путь")
			if err != nil || !found {
				return sessionChoice{}, nil
			}
			vm = fresh
			idle = false
			nextProbe = time.Now().Add(liveTTL)
			items = sessionItems(vm)
			cursor = selectItem(items, chosen, cursor)
			if item, ok := selectedItem(items, cursor); ok {
				chosen = item.key()
			}
			refresh = false
		}
		height, width := terminalSize()
		var frame string
		if panel.active() {
			frame = panel.frame(vm, cursor, notice, width, height)
		} else {
			frame = renderSessions(vm, cursor, notice, width, height, time.Now())
		}
		fmt.Fprint(console.output, clearFrame+frame)
		if autoRefresh && vm.Running() && len(feed.queue) == 0 {
			for time.Now().Before(nextProbe) && !inputReady(time.Until(nextProbe)) {
			}
			if !time.Now().Before(nextProbe) && !inputReady(0) {
				idle, refresh = true, true
				continue
			}
		}
		event := feed.next()
		key, err := event.key, event.err
		if err != nil {
			return sessionChoice{}, err
		}
		notice = ""
		action := ""
		if panel.active() {
			switch key {
			case keyTab:
				positions[name] = dialogPosition{pages, instance, chosen, cursor}
				name = panel.next()
				position := positions[name]
				pages, instance, chosen, cursor = position.pages, position.instance, position.chosen, position.cursor
				vm, refresh = VM{}, true
				continue
			case keyEndOfStream, keyInterrupt:
				return sessionChoice{}, io.EOF
			case keyEnter, chatToolsKey:
				var tool string
				if key == chatToolsKey {
					tool, err = chooseChatTool(name, feed, console)
					if err != nil {
						return sessionChoice{}, err
					}
					if tool == "" {
						continue
					}
				}
				item, ok := selectedItem(items, cursor)
				if !ok || item.itemID() == "" {
					notice = "Выберите диалог с ID или нажмите Ctrl+N для нового чата"
					continue
				}
				if panel.picking {
					panel.selected = &consoleSelection{vm, item, instance, false, tool}
					return sessionChoice{}, nil
				}
				notice, err = openDialogTool(root, vm, item, feed, console, instance, false, tool)
				if err != nil {
					return sessionChoice{}, err
				}
				refresh = true
				continue
			case selectAgentKey:
				index, err := choiceScreen{title: "Выбор агента", items: []choiceItem{
					{"Claude Code · " + name, "История и запуски в выбранной ВМ", "claude"},
					{"Оркестратор · хост", "Чат с настроенной моделью на хосте", "orchestrator"},
				}}.choose(feed, console)
				if err != nil {
					return sessionChoice{}, err
				}
				if index == 1 {
					panel.orchestrator = true
					return sessionChoice{}, nil
				}
				continue
			case openAgentKey:
				key = keyEnter
			case newAgentKey:
				index, err := choiceScreen{title: "Новый чат · " + name, items: []choiceItem{
					{"В консоли Atrice", "новый диалог или незавершённый черновик", "inline"},
					{"В терминале", "открыть tmux", "terminal"},
				}}.choose(feed, console)
				if err != nil {
					return sessionChoice{}, err
				}
				if index < 0 {
					continue
				}
				if index == 0 {
					id, err := newDialogID(vm.Dir, instance)
					if err != nil {
						notice = plainText(err.Error())
						continue
					}
					if panel.picking {
						panel.selected = &consoleSelection{vm, sessionItem{labelID: id}, instance, true, ""}
						return sessionChoice{}, nil
					}
					notice, err = editDialog(root, vm, sessionItem{labelID: id}, feed, console, instance, true)
					if err != nil {
						return sessionChoice{}, err
					}
					chosen, refresh = "conversation:"+id, true
					continue
				}
				action = sessionCreate
			}
		}
		// Букв здесь нет: набранное случайно слово, в том числе в русской
		// раскладке, не закрывает экран и не двигает курсор.
		switch key {
		case keyRight:
			if vm.History != nil && vm.History.Next != "" {
				pages = append(pages, vm.History.Next)
				cursor, chosen, refresh = 0, "", true
			}
		case keyLeft:
			if len(pages) > 0 {
				pages = pages[:len(pages)-1]
				cursor, chosen, refresh = 0, "", true
			}
		case keyEscape, keyDetach, keyInterrupt, keyEndOfStream:
			return sessionChoice{}, nil
		case keyUp, keyDown:
			step := 1
			if key == keyUp {
				step = -1
			}
			cursor = moveCursor(cursor, step, len(items))
			if item, ok := selectedItem(items, cursor); ok {
				chosen = item.key()
			}
		case '/', '.':
			// Действия — меню, а не буквы: набранное случайно слово не
			// откроет консоль и не создаст сессию. В русской раскладке
			// клавиша слеша печатает точку.
			actions := sessionActions(vm)
			index, err := choiceScreen{title: "atrice " + version + " — " + vm.Name + ": действия с сессиями",
				items: actions}.choose(feed, console)
			if err != nil {
				return sessionChoice{}, err
			}
			if index >= 0 {
				action = actions[index].target
			}
		case keyEnter:
			if len(pages) > 0 && (vm.History == nil || !vm.History.Paged) {
				notice = "Не удалось проверить страницу. Вернитесь влево или обновите список."
				continue
			}
			if _, ok := selectedItem(items, cursor); !ok {
				notice = "сессий нет: / — новая сессия или обычная консоль"
				continue
			}
			// Перед входом список перечитывается: за время на экране сессия
			// могла закрыться, а завершённый разговор — снова пойти.
			fresh, found, err := probe("проверяется, жив ли выбранный разговор", "опрашивается канал сессий")
			if err != nil {
				notice = "проверка прервана, подключение отменено"
				continue
			}
			if !found {
				return sessionChoice{}, nil
			}
			vm = fresh
			before := chosen
			items = sessionItems(vm)
			cursor = selectItem(items, chosen, cursor)
			item, ok := selectedItem(items, cursor)
			if !ok || item.key() != before {
				notice = "выбранная сессия завершилась"
				if ok {
					chosen = item.key()
				}
				continue
			}
			if item.live == nil {
				choice, problem := resumeChoice(vm, item)
				if problem != "" {
					notice = problem
					continue
				}
				return choice, nil
			}
			if panel.active() {
				if item.live.Attached || !vm.Live.directWorks() || item.itemID() == "" || strings.HasPrefix(item.live.Name, "chat-") {
					notice = "Ввод недоступен · занят терминал или не подтверждён разговор"
					continue
				}
				return sessionChoice{target: "vm-session-direct", session: item.live.Name, conversation: item.itemID()}, nil
			}
			sessions := liveSessions(vm)
			// Подтверждение подсвеченной сессии. К уже подключённой сессии
			// возвращаются обычной консолью: её клиент tmux работает в консоли
			// гостя и занимает оболочку, поэтому attach в неё отправить нельзя
			// — байты ушли бы этому клиенту как нажатия. Так же выглядит и
			// возврат после Ctrl+] или закрытия терминала: клиент в госте
			// остался подключённым.
			// Прямым путём открывается ровно подсвеченная сессия, даже
			// подключённая: клиент tmux здесь свой, serial не затрагивается.
			if vm.Live.directWorks() {
				return sessionChoice{target: "vm-session-direct", session: item.live.Name}, nil
			}
			if attached(sessions, cursor) {
				return sessionChoice{target: "vm-console"}, nil
			}
			return sessionChoice{target: "vm-session-open", session: item.live.Name}, nil
		}
		switch action {
		case sessionRefresh:
			channelCache.clear()
			refresh = true
		case sessionConsole:
			return sessionChoice{target: "vm-console"}, nil
		case sessionCreate:
			// Новая сессия рядом с живыми, а не вход в существующую.
			// Прямым путём это работает и при занятой оболочке, и только там
			// можно задать имя: сессия создаётся с claude --session-id и
			// --name, а разговор с первой секунды известен точно. Через
			// консоль имя не передаётся, имя сессии tmux даёт manage.sh.
			if !vm.Live.directWorks() {
				return sessionChoice{target: "vm-session-claude"}, nil
			}
			choice, problem, err := newNamedSession(vm, console)
			if err != nil {
				return sessionChoice{}, err
			}
			if problem != "" {
				notice = problem
				continue
			}
			return choice, nil
		case sessionRename:
			item, ok := selectedItem(items, cursor)
			if !ok {
				notice = "переименовывать нечего: список пуст"
				continue
			}
			message, err := renameSession(vm, item, console)
			if err != nil {
				return sessionChoice{}, err
			}
			notice = message
			vm.Labels = readSessionLabels(vm.Dir)
		}
	}
}

// newNamedSession спрашивает имя новой сессии и готовит выбор. Esc
// отменяет создание целиком: ничего не запускается и не записывается.
func newNamedSession(vm VM, console streams) (sessionChoice, string, error) {
	title, ok, err := nameScreen(vm.Name+": новая сессия Claude",
		"Имя увидят список Atrice и сам Claude (--name). Сменить его: / → «Переименовать выбранную».", "", console)
	if err != nil {
		return sessionChoice{}, "", err
	}
	if !ok {
		return sessionChoice{}, "создание отменено", nil
	}
	id, idErr := newConversationID()
	session, nameErr := newTmuxName()
	if idErr != nil || nameErr != nil {
		return sessionChoice{}, "не удалось получить идентификатор новой сессии", nil
	}
	// Имя записывается и подписью: так оно видно в списке сразу, ещё до
	// первой записи транскрипта, и у гостя, чей Claude не знает --name.
	if title != "" {
		if err := writeSessionLabel(vm.Dir, id, &sessionLabel{Name: title, Origin: labelCreated,
			Session: session}); err != nil {
			return sessionChoice{}, "имя не записано: " + err.Error(), nil
		}
	}
	return sessionChoice{target: "vm-session-new", session: session, created: id, title: title}, "", nil
}

// renameSession переименовывает выбранную сессию подписью Atrice. Пустое имя
// снимает подпись, Esc ничего не меняет. Транскрипт Claude не трогается.
func renameSession(vm VM, item sessionItem, console streams) (string, error) {
	id := item.itemID()
	if id == "" {
		return "у этой сессии разговор ещё неизвестен: имя можно задать после первого сообщения", nil
	}
	current, _ := item.itemName(vm.Labels)
	name, ok, err := nameScreen(vm.Name+": переименовать сессию",
		"Разговор "+id+" · "+item.status()+". Имя хранит Atrice, подключение идёт по идентификатору.",
		current, console)
	if err != nil {
		return "", err
	}
	if !ok {
		return "переименование отменено", nil
	}
	var label *sessionLabel
	if name != "" {
		label = &sessionLabel{Name: name, Origin: labelRenamed}
		if item.live != nil {
			label.Session = item.live.Name
		}
	}
	if err := writeSessionLabel(vm.Dir, id, label); err != nil {
		return "имя не записано: " + err.Error(), nil
	}
	if name == "" {
		return "подпись снята", nil
	}
	return "сессия названа «" + name + "»", nil
}

// adoptLabels читает подписи ВМ и переносит имя при создании на настоящий
// разговор, если Claude в госте не принял --session-id и записал разговор под
// своим идентификатором: иначе после закрытия сессии имя потерялось бы.
func adoptLabels(vm VM) map[string]sessionLabel {
	labels := readSessionLabels(vm.Dir)
	for _, item := range sessionItems(VM{Live: vm.Live, History: vm.History}) {
		if item.live == nil || item.conversation == nil {
			continue
		}
		if _, known := labels[item.conversation.ID]; known {
			continue
		}
		for id, label := range labels {
			if label.Session == item.live.Name && id != item.conversation.ID {
				copied := label
				if writeSessionLabel(vm.Dir, item.conversation.ID, &copied) == nil &&
					writeSessionLabel(vm.Dir, id, nil) == nil {
					delete(labels, id)
					labels[item.conversation.ID] = copied
				}
				break
			}
		}
	}
	return labels
}

// resumeChoice решает, как продолжить разговор без живой сессии tmux.
// Разговор, который идёт или может идти, не возобновляется вторым claude
// --resume: идущий вне tmux Atrice и неподтверждённый объясняются, а не
// дублируются. Окончательно владение проверяет гость. Возобновление идёт только
// прямым путём: ему нужен свой клиент tmux и запуск в каталоге разговора.
func resumeChoice(vm VM, item sessionItem) (sessionChoice, string) {
	conversation := item.conversation
	switch conversation.Status {
	case conversationLive:
		return sessionChoice{}, "разговор " + shortID(conversation.ID) +
			" уже идёт вне сессий Atrice: дубль не запускается"
	case conversationUnknown:
		// Пустой список tmux не исключает разговор, идущий вне tmux Atrice:
		// без подтверждения живости второй claude не запускается.
		return sessionChoice{}, "живость разговора неизвестна (нет реестра Claude): дубль исключить нельзя"
	}
	if !vm.Live.directWorks() {
		return sessionChoice{}, "продолжить можно только прямым путём, а у гостя его нет (нужен новый образ)"
	}
	return sessionChoice{target: "vm-session-resume", conversation: conversation.ID, dir: conversation.Dir}, ""
}

// namedVM перечитывает состояние одного гостя вместе с отчётом канала.
func namedVM(root, name string, quiet streams) (VM, bool) {
	return namedVMContext(context.Background(), root, name, quiet)
}

func namedVMContext(ctx context.Context, root, name string, quiet streams) (VM, bool) {
	return menuVMContext(ctx, root, name, quiet, true)
}

func menuVM(root, name string, quiet streams, probe bool) (VM, bool) {
	return menuVMContext(context.Background(), root, name, quiet, probe)
}

func menuVMContext(ctx context.Context, root, name string, quiet streams, probe bool) (VM, bool) {
	// Для одной цели не читаем даже назначения Git у соседей. Сменившийся
	// каталог с тем же именем не должен получить результат прежнего опроса.
	if !validName(name) {
		return VM{}, false
	}
	dir := filepath.Join(stateRoot(root), name)
	info, err := os.Lstat(dir)
	if err != nil || !info.IsDir() {
		return VM{}, false
	}
	current := func() bool {
		check, err := os.Lstat(dir)
		_, removed := os.Lstat(filepath.Join(dir, "removed"))
		return ctx.Err() == nil && err == nil && os.SameFile(info, check) && os.IsNotExist(removed)
	}
	if !current() {
		return VM{}, false
	}
	vms := []VM{loadVM(dir, name)}
	found, err := statuses(ctx, projectPrefix(), name)
	if err != nil {
		fmt.Fprintln(quiet.errors, err)
	} else {
		applyStatuses(vms, found)
	}
	vm := vms[0]
	if !current() {
		return VM{}, false
	}
	if vm.Running() && probe {
		vm.Live = liveReport(ctx, root, name)
		if !current() {
			return VM{}, false
		}
		channelCache.remember(root, name, vm.Live, time.Now())
	} else if vm.Running() {
		vm.Live, _ = channelCache.lookup(root, name, time.Now())
	}
	return vm, true
}

// outside выполняет действие в обычном режиме терминала и возвращает меню
// в неформатированный режим. Если вернуть режим не удалось, меню закрывается:
// продолжать в построчном вводе означало бы не реагировать на клавиши.
// Решение о паузе принимается после работы body: до неё неизвестно, удалась
// цель или отказала, а отказ обязан остаться на экране.
func (screen *terminal) outside(console streams, target string, body func() bool) error {
	if target == "vm-proxy" && screen.alternate {
		// Смена прокси — один скрытый запрос и короткая проверка: они идут
		// на чистом экране меню, а не дописываются под прежний вывод.
		fmt.Fprint(screen.screen, clearFrame)
	} else {
		screen.leaveScreen()
	}
	screen.cooked()
	pause := pauseAfter(target, body())
	if pause {
		fmt.Fprint(console.output, "\nНажмите Enter, чтобы вернуться в меню. ")
		console.input.ReadString('\n')
	}
	if err := screen.raw(); err != nil {
		return err
	}
	if !pause {
		screen.drain()
	}
	screen.enterScreen()
	return nil
}

// menuTarget запускает выбранное действие над гостем и сообщает, удалось ли
// оно: от этого зависит, задержать ли экран с сообщением об отказе.
func menuTarget(root, target string, vm VM, project, session string, console streams) bool {
	return menuTargetWith(root, target, vm, project, session, nil, console)
}

// menuTargetWith — то же с дополнительными переменными цели: так уходит
// разговор для возобновления.
func menuTargetWith(root, target string, vm VM, project, session string, extra map[string]string,
	console streams) bool {
	environment := map[string]string{"VM": vm.Name}
	for key, value := range extra {
		environment[key] = value
	}
	if project != "" {
		environment["PROJECT"] = project
	}
	// Имя живой сессии идёт тем же RESUME, которым пользуется claude --resume:
	// другого канала для него в manage.sh нет.
	if session != "" {
		environment["RESUME"] = session
	}
	switch target {
	case "alias":
		alias, err := promptAlias(console, "Имя для списка (Enter сбрасывает имя) ")
		if err == nil {
			err = os.WriteFile(filepath.Join(vm.Dir, "alias"), []byte(alias+"\n"), 0600)
		}
		if err != nil {
			fmt.Fprintln(console.errors, err)
			return false
		}
		return true
	case "vm-setup":
		if vm.Configured() {
			target = "vm-proxy"
		}
	case "vm-export":
		return portableTarget(root, vm.Name, console)
	case "vm-logs":
		environment["LOG_TAIL"] = "50"
		environment["LOG_SERVICE"] = ""
	case "vm-remove":
		// Диск гостя из меню не удаляется: для этого есть atrice rm --delete-disk.
		environment["DISK_KEEP"] = "1"
		prompt := "Будут удалены контейнеры " + vm.Name + ". Диск и настройки сохранятся, ВМ исчезнет из списка."
		if !confirmed(prompt, vm.Name, console) {
			fmt.Fprintln(console.output, "Отменено.")
			return true
		}
	}
	if err := runManage(root, target, environment); err != nil {
		fmt.Fprintln(console.errors, err)
		return false
	}
	noteSession(root, vm.Name, target, project, console)
	return true
}

func promptAlias(console streams, prompt string) (string, error) {
	fmt.Fprint(console.output, prompt)
	answer, err := console.input.ReadString('\n')
	if err != nil {
		return "", err
	}
	alias := strings.TrimSpace(answer)
	if !validAlias(alias) {
		return "", fmt.Errorf("Имя должно содержать до 32 печатных символов.")
	}
	return alias, nil
}

// createVM спрашивает идентификатор, имя и бюджет нового гостя и запускает подготовку.
func createVM(root string, console streams) {
	reader := console.input
	fmt.Fprint(console.output, "Технический ID ВМ (Enter выберет свободный) ")
	name, err := reader.ReadString('\n')
	if err != nil && strings.TrimSpace(name) == "" {
		return
	}
	name = strings.TrimSpace(name)
	if name == "" {
		name, err = nextVMName(stateRoot(root))
		if err != nil {
			fmt.Fprintln(console.errors, err)
			return
		}
		fmt.Fprintln(console.output, name)
	}
	if !validName(name) {
		fmt.Fprintln(console.errors, "Имя VM задаётся как vm-01, номера от 01 до 254.")
		return
	}
	dir := filepath.Join(stateRoot(root), name)
	if _, err := os.Lstat(dir); !os.IsNotExist(err) {
		fmt.Fprintln(console.errors, "Идентификатор занят. Для настройки ВМ выберите её в списке и наберите /settings.")
		return
	}
	alias, err := promptAlias(console, "Имя для списка (Enter пропускает имя) ")
	if err != nil {
		fmt.Fprintln(console.errors, err)
		return
	}
	environment := map[string]string{"VM": name}
	for _, field := range []struct{ prompt, key string }{
		{"CPU", "VCPU"}, {"RAM, МиБ", "RAM_MB"}, {"Диск, ГиБ", "DISK_GB"},
	} {
		fmt.Fprintf(console.output, "%s (Enter — значение из .env): ", field.prompt)
		answer, _ := reader.ReadString('\n')
		answer = strings.TrimSpace(answer)
		if answer == "" {
			continue
		}
		value, err := strconv.Atoi(answer)
		if err != nil || value <= 0 {
			fmt.Fprintln(console.errors, "Ожидалось положительное число.")
			return
		}
		environment[field.key] = answer
	}
	setupErr := runManage(root, "vm-setup", environment)
	if alias != "" {
		if _, err := os.Stat(dir); err == nil {
			if err := os.WriteFile(filepath.Join(dir, "alias"), []byte(alias+"\n"), 0600); err != nil {
				fmt.Fprintln(console.errors, err)
			}
		}
	}
	if setupErr != nil {
		fmt.Fprintln(console.errors, setupErr)
	}
}

func portableTarget(root, name string, console streams) bool {
	command := "export"
	if name == "" {
		command = "import"
		fmt.Fprint(console.output, "Свободный ID ВМ, например vm-02: ")
		line, err := console.input.ReadString('\n')
		if err != nil {
			return false
		}
		name = strings.TrimSpace(line)
	}
	fmt.Fprintln(console.output, "Архив содержит переписку и авторизацию гостя. Используйте только свои архивы.")
	fmt.Fprint(console.output, "Абсолютный путь к архиву: ")
	line, err := console.input.ReadString('\n')
	if err != nil {
		return false
	}
	act, err := parseArgs([]string{command, name, strings.TrimSpace(line)})
	if err != nil {
		fmt.Fprintln(console.errors, err)
		return false
	}
	return performManage(root, act, console) == 0
}
