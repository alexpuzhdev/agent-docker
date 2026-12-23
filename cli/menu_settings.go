package main

// menuTerminal — что меню требует от терминала, кроме клавиш: выполнить
// действие вне кадра и вернуться в кадр. Настоящий терминал переключает
// режимы stty и альтернативный экран; тесты подставляют свой и проходят меню
// без tty.
type menuTerminal interface {
	outside(console streams, target string, body func() bool) error
}

// terminalFailure — терминал не вернулся в режим меню. Продолжать нельзя:
// список перестал бы отвечать на клавиши. Остальные ошибки экранов — конец
// ввода — закрывают меню молча.
type terminalFailure struct{ err error }

func (failure terminalFailure) Error() string { return failure.err.Error() }
func (failure terminalFailure) Unwrap() error { return failure.err }

// menuLauncher запускает цель manage.sh над ВМ из меню: сначала объясняет
// заведомый отказ, затем выполняет цель вне кадра. Им пользуются и список
// ВМ, и /settings.
type menuLauncher struct {
	root    string
	console streams
	quiet   streams
	screen  menuTerminal
}

// launch запускает цель и возвращает сообщение для строки состояния: отказ
// до запуска, отказ самой цели или пустую строку. Ошибка — только
// terminalFailure.
func (launcher menuLauncher) launch(vm VM, target, session string, extra map[string]string) (string, error) {
	// Прокси настроенной ВМ меняется отдельной целью, ненастроенной — первой
	// настройкой.
	if target == "vm-setup" && vm.Configured() {
		target = "vm-proxy"
	}
	// Консоль и агент запрашиваются явно, поэтому отказ лучше показать
	// строкой состояния, не уводя экран.
	if trouble := launchTrouble(vm, target); trouble != "" {
		return trouble, nil
	}
	ok := true
	if err := launcher.screen.outside(launcher.console, target, func() bool {
		ok = menuTargetWith(launcher.root, target, vm, "", session, extra, launcher.console)
		return ok
	}); err != nil {
		return "", terminalFailure{err}
	}
	if !ok {
		return "команда завершилась отказом, сообщение выше", nil
	}
	return "", nil
}

// launchTrouble объясняет, почему цель сейчас заведомо откажет, или
// возвращает пустую строку.
func launchTrouble(vm VM, target string) string {
	switch target {
	case "vm-export":
		if vm.Running() {
			return "для экспорта сначала остановите ВМ через /settings"
		}
	case "claude-auth":
		if !vm.Configured() {
			return "Сначала настройте ВМ: /settings, пункт «Настроить»."
		}
	case "vm-console", "vm-session-open":
		return consoleTrouble(vm)
	case "claude":
		return claudeTrouble(vm)
	case "vm-session-claude":
		return newSessionTrouble(vm)
	case "vm-session-new", "vm-session-direct", "vm-session-resume":
		// Прямой путь не касается serial-оболочки, поэтому её занятость
		// здесь ничего не запрещает: проверяются только настройка и запуск.
		return consoleTrouble(vm)
	}
	return ""
}

// settingsScreen — /settings: единый вход в настройки выбранной ВМ. Стрелки
// выбирают пункт, Enter открывает его, Esc из пункта возвращает в
// /settings на тот же пункт, Esc из самого /settings — в список ВМ.
type settingsScreen struct {
	launcher menuLauncher
}

// open ведёт /settings для ВМ name и возвращает сообщение для строки
// состояния списка. start — цели пункта, который открывается сразу: так
// работают прежние /git и /proxy. Пустой start показывает список пунктов.
func (settings settingsScreen) open(name string, start []string) (string, error) {
	launcher := settings.launcher
	feed := newKeyFeed(runeKeys)
	cursor, current, notice := 0, "", ""
	first := true
	for {
		// Состояние перечитывается перед каждым кадром: после запуска или
		// остановки набор пунктов меняется.
		vm, found := menuVM(launcher.root, name, launcher.quiet, false)
		if !found {
			return name + " больше нет в списке", nil
		}
		items := vmActions(vm)
		opened := -1
		if first {
			first = false
			if len(start) > 0 {
				if opened = choiceIndex(items, start...); opened < 0 {
					notice = "этот пункт появится после настройки ВМ"
				}
			}
		} else {
			// Курсор держится за целью пункта. После остановки он встаёт на
			// «Запустить»; после запуска на «Остановить» он не переходит: к
			// ней приходят только намеренно.
			candidates := []string{current}
			if current == "vm-stop" {
				candidates = append(candidates, "vm-up")
			}
			if index := choiceIndex(items, candidates...); index >= 0 {
				cursor = index
			}
		}
		if opened < 0 {
			screen := choiceScreen{title: "atrice " + version + " — " + vm.Name + ": настройки",
				items: items, cursor: cursor, notice: notice}
			chosen, err := screen.choose(feed, launcher.console)
			if err != nil || chosen < 0 {
				return "", err
			}
			opened = chosen
		}
		cursor, current = opened, items[opened].target
		message, err := settings.openItem(vm, items[opened])
		if err != nil {
			return "", err
		}
		notice = message
	}
}

// openItem открывает пункт /settings и возвращает сообщение для строки под
// списком. Git-шлюз, прокси, имя и подтверждение остановки живут в кадре меню,
// остальное — цели manage.sh вне кадра.
func (settings settingsScreen) openItem(vm VM, item choiceItem) (string, error) {
	launcher := settings.launcher
	switch item.target {
	case "tracker":
		return trackerScreen(launcher.root, launcher.console)
	case "vm-git-status":
		// Многопроектный режим: сразу список проектов с состоянием и
		// ветками. Для одного проекта остаётся прежняя форма.
		if gitProjectsEnabled(vm.Dir) {
			return newGitProjectsScreen(launcher, vm).open(vm)
		}
		// Наружу выходит только аудит зеркала с длинным отчётом.
		next, err := gitScreen(launcher.root, vm, launcher.console)
		if next == "git-projects" {
			return newGitProjectsScreen(launcher, vm).open(vm)
		}
		if err != nil || next == "" {
			return "", err
		}
		return launcher.launch(vm, next, "", nil)
	case "vm-proxy":
		// Смена прокси настроенной ВМ живёт в кадре меню: форма, проверка
		// и подтверждение. Первая настройка ненастроенной ВМ остаётся целью
		// vm-setup со своим запросом в терминале.
		return proxyScreen{launcher: launcher}.open(vm)
	case "alias":
		alias, ok, err := aliasScreen(vm, launcher.console)
		if err != nil || !ok {
			return "", err
		}
		if err := saveAlias(vm, alias); err != nil {
			return "имя не записано: " + err.Error(), nil
		}
		return "имя сохранено", nil
	case "vm-stop":
		stop, err := stopConfirmation{vm: vm}.ask(launcher.console)
		if err != nil {
			return "", err
		}
		if !stop {
			return "остановка отменена, " + vm.Name + " работает", nil
		}
	}
	return launcher.launch(vm, item.target, "", nil)
}

// Действия экрана сессий: их открывает «/», а не отдельные буквы.
const (
	sessionCreate  = "create"
	sessionRename  = "rename"
	sessionConsole = "console"
	sessionRefresh = "refresh"
)

// sessionActions — меню действий экрана сессий.
func sessionActions(vm VM) []choiceItem {
	create := "имя можно задать после первого сообщения"
	if vm.Live.directWorks() {
		// Имя при создании передаётся только прямым путём.
		create = "с необязательным именем (claude --name)"
	}
	return []choiceItem{
		{"Новая сессия Claude", create, sessionCreate},
		{"Переименовать выбранную", "имя хранит Atrice, подключение — по идентификатору", sessionRename},
		{"Обычная консоль", "serial-оболочка ВМ", sessionConsole},
		{"Обновить список", "заново спросить канал сессий", sessionRefresh},
	}
}
