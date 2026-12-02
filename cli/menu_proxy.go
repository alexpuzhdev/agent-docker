package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// Экран /settings → «Прокси»: статус сохранённого upstream-прокси, его
// проверка и смена. Новый адрес вводится в кадре меню одной строкой или по
// полям, значения видны при наборе. Прежде чем что-то записать, Atrice
// проверяет адрес целью vm-proxy-check, сообщает, в каких ещё ВМ используется
// тот же прокси, и спрашивает подтверждение — всегда, при любом состоянии
// ВМ. Адрес уходит в manage.sh только дескриптором PROXY_URL_FD: в аргументы,
// окружение, журналы и следующие кадры он не попадает.

// Действия экрана «Прокси».
const (
	proxyChange = "change"
	proxyVerify = "verify"
	proxyBack   = "back"
)

// proxyCheckFile — итог последней проверки сохранённого прокси в каталоге
// ВМ. Учётных данных в нём нет: только время, итог и точка подключения.
const proxyCheckFile = "proxy-check.json"

// Сроки целей: проверка ходит в сеть до трёх раз, замена ещё пересоздаёт шлюз.
const (
	proxyCheckLimit = 3 * time.Minute
	proxySaveLimit  = 5 * time.Minute
)

// proxyCheck — запись о последней проверке сохранённого прокси.
type proxyCheck struct {
	Checked  int64  `json:"checked"`
	OK       bool   `json:"ok"`
	Endpoint string `json:"endpoint"`
}

// readProxyCheck читает запись о проверке; испорченная читается как отсутствие.
func readProxyCheck(dir string) (proxyCheck, bool) {
	content, err := os.ReadFile(filepath.Join(dir, proxyCheckFile))
	if err != nil {
		return proxyCheck{}, false
	}
	var check proxyCheck
	if json.Unmarshal(content, &check) != nil || check.Checked <= 0 {
		return proxyCheck{}, false
	}
	return check, true
}

// writeProxyCheck записывает итог проверки атомарно: временный файл рядом и
// переименование. Ошибка записи не мешает работе — пропадает только строка
// статуса.
func writeProxyCheck(dir string, endpoint proxyEndpoint, ok bool, now time.Time) {
	content, err := json.Marshal(proxyCheck{Checked: now.Unix(), OK: ok, Endpoint: endpoint.String()})
	if err != nil {
		return
	}
	temporary, err := os.CreateTemp(dir, ".proxy-check.*")
	if err != nil {
		return
	}
	name := temporary.Name()
	_, writeErr := temporary.Write(append(content, '\n'))
	closeErr := temporary.Close()
	if writeErr != nil || closeErr != nil || os.Rename(name, filepath.Join(dir, proxyCheckFile)) != nil {
		os.Remove(name)
	}
}

// proxyStatusLines — состояние прокси для шапки экрана, без учётных данных.
func proxyStatusLines(vm VM, now time.Time) []string {
	var lines []string
	saved, err := readSavedProxy(vm.Dir)
	switch {
	case errors.Is(err, os.ErrNotExist):
		lines = append(lines, "upstream: не настроен")
	case err != nil:
		lines = append(lines, colors.bad("upstream: файл не разобрать — задайте адрес заново"))
	default:
		lines = append(lines, "upstream: "+saved.summary())
	}
	if check, found := readProxyCheck(vm.Dir); found && err == nil && check.Endpoint == saved.endpoint.String() {
		when := humanAge(time.Unix(check.Checked, 0), now)
		if check.OK {
			lines = append(lines, colors.muted("проверка: пройдена, "+when))
		} else {
			lines = append(lines, colors.bad("проверка: не пройдена, "+when))
		}
	} else {
		lines = append(lines, colors.muted("проверка: ещё не проводилась"))
	}
	if strings.HasPrefix(vm.ProxyStatus, "Up") {
		lines = append(lines, "шлюз: работает")
	} else {
		lines = append(lines, colors.muted("шлюз: не запущен"))
	}
	return lines
}

// proxyScreen ведёт экран «Прокси» выбранной ВМ.
type proxyScreen struct {
	launcher menuLauncher
}

// open показывает экран и возвращает итог последнего действия для строки
// /settings. Esc и «Назад» возвращают в /settings.
func (screen proxyScreen) open(vm VM) (string, error) {
	launcher := screen.launcher
	feed := newKeyFeed(byteKeys)
	cursor, notice, result := 0, "", ""
	for {
		if fresh, found := menuVM(launcher.root, vm.Name, launcher.quiet, false); found {
			vm = fresh
		}
		items := []choiceItem{
			{"Сменить прокси", "новый адрес одной строкой или по полям, с проверкой", proxyChange},
			{"Проверить текущий", "доступен ли сохранённый прокси; шлюз не трогается", proxyVerify},
			{"Назад", "в /settings", proxyBack},
		}
		chosen, err := choiceScreen{title: proxyTitle(vm, "прокси"), header: proxyStatusLines(vm, time.Now()),
			items: items, cursor: cursor, notice: notice}.choose(feed, launcher.console)
		if err != nil {
			return "", err
		}
		if chosen < 0 || items[chosen].target == proxyBack {
			return result, nil
		}
		cursor = chosen
		switch items[chosen].target {
		case proxyVerify:
			notice = screen.verifySaved(vm, feed)
		case proxyChange:
			message, err := screen.change(vm, feed)
			if err != nil {
				return "", err
			}
			notice = message
		}
		if notice != "" {
			result = clean(notice)
		}
	}
}

func proxyTitle(vm VM, what string) string {
	return "atrice " + version + " — " + vm.Name + ": " + what
}

// proxyActivityFrame рисует кадр долгого действия: заголовок, строки и индикатор.
func proxyActivityFrame(title string, lines []string, hint string) func(string) string {
	return func(indicator string) string {
		_, width := terminalSize()
		frame := []string{truncate(colors.accent(title), width), ""}
		for _, row := range lines {
			frame = append(frame, truncate(row, width))
		}
		return strings.Join(append(frame, "", truncate(indicator, width), "",
			truncate(colors.muted(hint), width)), "\r\n")
	}
}

// verifySaved проверяет сохранённый прокси. Это только чтение: Esc прерывает.
func (screen proxyScreen) verifySaved(vm VM, feed *keyFeed) string {
	saved, err := readSavedProxy(vm.Dir)
	if err != nil {
		return "проверять нечего: сохранённый прокси не прочитан"
	}
	err = runActivity(feed, screen.launcher.console.output,
		proxyActivityFrame(proxyTitle(vm, "проверка прокси"), []string{"upstream: " + saved.summary()},
			"Esc — прервать"), true,
		[]string{"проверяется доступ через прокси", "ждём ответ сервера Claude"},
		func(ctx context.Context) error {
			_, failure := captureManageContext(ctx, screen.launcher.root, "vm-proxy-check",
				map[string]string{"VM": vm.Name}, proxyCheckLimit)
			return failure
		})
	switch {
	case errors.Is(err, errCanceled):
		return "проверка прервана"
	case err != nil:
		writeProxyCheck(vm.Dir, saved.endpoint, false, time.Now())
		return "проверка не пройдена: " + redactProxy(clean(err.Error()), saved)
	}
	writeProxyCheck(vm.Dir, saved.endpoint, true, time.Now())
	return "прокси отвечает"
}

// change ведёт смену прокси: форма, совпадения с другими ВМ, проверка,
// подтверждение и запись. Что бы ни случилось, введённое стирается перед
// возвратом. Возвращает итог для строки экрана «Прокси».
func (screen proxyScreen) change(vm VM, feed *keyFeed) (string, error) {
	console := screen.launcher.console
	form := newProxyForm()
	defer func() { form.wipe() }()
	for {
		height, width := terminalSize()
		fmt.Fprint(console.output, clearFrame+renderProxyForm(vm, form, width, height))
		pressed := feed.next()
		if pressed.err != nil {
			return "", pressed.err
		}
		var event formEvent
		form, event = form.apply(pressed.data)
		switch event {
		case formCancel:
			return "смена отменена, прокси прежний", nil
		case formSave:
			checked, settings, ok := form.settings()
			form = checked
			if !ok {
				continue
			}
			shared := usesMessage(proxyUses(stateRoot(screen.launcher.root), vm.Name, settings.endpoint))
			if len(shared) > 0 {
				keep, err := askSharedProxy(vm, shared, feed, console)
				if err != nil {
					return "", err
				}
				if !keep {
					form.notice, form.noticeBad = "измените адрес и снова выберите «Проверить и сохранить»", false
					continue
				}
			}
			if problem := screen.check(vm, settings, feed); problem != "" {
				form.notice, form.noticeBad = problem, true
				continue
			}
			confirmed, err := proxyConfirmation{vm: vm, settings: settings, shared: shared}.ask(feed, console)
			if err != nil {
				return "", err
			}
			if !confirmed {
				return "замена отменена, прокси прежний", nil
			}
			return screen.save(vm, settings, feed), nil
		}
	}
}

// check проверяет новый адрес до записи. Пустая строка — проверка пройдена.
func (screen proxyScreen) check(vm VM, settings proxySettings, feed *keyFeed) string {
	err := runActivity(feed, screen.launcher.console.output,
		proxyActivityFrame(proxyTitle(vm, "проверка нового прокси"), []string{"новый: " + settings.summary(),
			"ничего не записано: сохранённый прокси и шлюз не меняются"}, "Esc — прервать и вернуться к форме"),
		true, []string{"проверяется доступ через прокси", "ждём ответ сервера Claude"},
		func(ctx context.Context) error {
			_, failure := runManageChannel(ctx, screen.launcher.root, "vm-proxy-check",
				map[string]string{"VM": vm.Name}, "PROXY_URL_FD", settings.address(), proxyCheckLimit)
			return failure
		})
	switch {
	case errors.Is(err, errCanceled):
		return "проверка прервана, ничего не сохранено"
	case err != nil:
		return "проверка не пройдена, ничего не сохранено: " + redactProxy(clean(err.Error()), settings)
	}
	return ""
}

// save записывает прокси целью vm-proxy. Прервать запись нельзя: оборванная
// замена хуже долгой. При отказе manage.sh возвращает прежнюю настройку
// сам — об этом говорит его последняя строка.
func (screen proxyScreen) save(vm VM, settings proxySettings, feed *keyFeed) string {
	var output []byte
	err := runActivity(feed, screen.launcher.console.output,
		proxyActivityFrame(proxyTitle(vm, "замена прокси"), []string{"новый: " + settings.summary()},
			"запись нельзя прервать, дождитесь итога"),
		false, []string{"записывается настройка", "перезапускается шлюз", "проверяется шлюз"},
		func(context.Context) error {
			var failure error
			output, failure = runManageChannel(context.Background(), screen.launcher.root, "vm-proxy",
				map[string]string{"VM": vm.Name}, "PROXY_URL_FD", settings.address(), proxySaveLimit)
			return failure
		})
	if err != nil {
		return "прокси не сменён: " + redactProxy(clean(err.Error()), settings)
	}
	writeProxyCheck(vm.Dir, settings.endpoint, true, time.Now())
	if reason := redactProxy(clean(lastLine(output)), settings); reason != "" {
		return reason
	}
	return "прокси сохранён"
}

// askSharedProxy сообщает, что тот же прокси настроен в других ВМ, и
// предлагает изменить адрес или оставить его. Фокус на «Изменить адрес»;
// Esc — тоже к форме. Настройки других ВМ не меняются ни при каком выборе.
func askSharedProxy(vm VM, shared []string, feed *keyFeed, console streams) (bool, error) {
	items := []choiceItem{
		{"Изменить адрес", "вернуться к форме с введёнными значениями", "edit"},
		{"Оставить и продолжить", "проверка и подтверждение замены", "keep"},
	}
	header := append(append([]string{}, shared...), colors.muted("Настройки других ВМ не меняются."))
	chosen, err := choiceScreen{title: proxyTitle(vm, "тот же прокси в других ВМ"), header: header,
		items: items}.choose(feed, console)
	if err != nil {
		return false, err
	}
	return chosen >= 0 && items[chosen].target == "keep", nil
}

// proxyConfirmation — подтверждение замены прокси. Фокус сначала на
// «Отмене»: повторный Enter, Esc, Ctrl+C, Ctrl+D, Ctrl+] и любые буквы
// прокси не меняют. Заменить можно, только переведя фокус стрелкой или Tab
// на «Заменить» и нажав Enter.
type proxyConfirmation struct {
	vm       VM
	settings proxySettings
	shared   []string
	replace  bool
}

// ask показывает подтверждение и сообщает, решено ли заменить прокси.
func (confirmation proxyConfirmation) ask(feed *keyFeed, console streams) (bool, error) {
	confirmation.replace = false
	for {
		height, width := terminalSize()
		fmt.Fprint(console.output, clearFrame+confirmation.render(width, height))
		event := feed.next()
		if event.err != nil {
			return false, event.err
		}
		switch event.key {
		case keyEnter:
			return confirmation.replace, nil
		case keyLeft, keyRight, keyTab, keyUp, keyDown:
			confirmation.replace = !confirmation.replace
		case keyEscape, keyDetach, keyInterrupt, keyEndOfStream:
			return false, nil
		}
	}
}

// render рисует подтверждение: что изменится и две кнопки.
func (confirmation proxyConfirmation) render(width, height int) string {
	if width < 20 {
		width = 20
	}
	vm := confirmation.vm
	lines := []string{truncate(colors.accent(proxyTitle(vm, "заменить прокси?")), width), "",
		truncate("Новый прокси: "+confirmation.settings.summary()+". Проверка пройдена.", width)}
	for _, row := range confirmation.shared {
		lines = append(lines, truncate(row, width))
	}
	if strings.HasPrefix(vm.ProxyStatus, "Up") {
		lines = append(lines, truncate("Шлюз перезапустится: текущие запросы Claude и git оборвутся,", width),
			truncate("ВМ и сессии продолжат работу.", width))
	} else {
		lines = append(lines, truncate("Шлюз не запущен: настройка вступит в силу при запуске.", width))
	}
	lines = append(lines, truncate(colors.muted("Если шлюз не поднимется, вернётся прежняя настройка."), width))
	cancel, replace := colors.accent("> [ Отмена ]"), "  [ Заменить ]"
	if confirmation.replace {
		cancel, replace = "  [ Отмена ]", colors.bad("> [ Заменить ]")
	}
	lines = append(lines, "", truncate("  "+cancel+"   "+replace, width), "",
		truncate(colors.muted("←→ выбор   Enter подтвердить   Esc отмена"), width))
	if height > 0 && len(lines) > height {
		lines = lines[:height]
	}
	return strings.Join(lines, "\r\n")
}

// proxyLabel — подпись поля формы.
func proxyLabel(field proxyField) string {
	switch field {
	case proxyFieldMode:
		return "Способ"
	case proxyFieldLine:
		return "Адрес"
	case proxyFieldHost:
		return "Хост"
	case proxyFieldPort:
		return "Порт"
	case proxyFieldLogin:
		return "Логин"
	case proxyFieldPassword:
		return "Пароль"
	}
	return ""
}

// proxyHint — пояснение под полем в фокусе.
func proxyHint(field proxyField) string {
	switch field {
	case proxyFieldMode:
		return "←→ или пробел — способ ввода; заполненное переносится"
	case proxyFieldLine:
		return "например http://proxy.example:3128 или логин:пароль@proxy.example:3128; схему можно не писать"
	case proxyFieldHost:
		return "proxy.example или IP-адрес; IPv6 без скобок"
	case proxyFieldPort:
		return "например 3128"
	case proxyFieldLogin:
		return "необязательно; указывается вместе с паролем"
	case proxyFieldPassword:
		return "спецсимволы допустимы: при сохранении они кодируются"
	}
	return ""
}

// renderProxyForm рисует форму. Значения видны, как решил пользователь;
// кадр формы — единственный, где они показываются.
func renderProxyForm(vm VM, form proxyForm, width, height int) string {
	if width < 20 {
		width = 20
	}
	lines := []string{truncate(colors.accent(proxyTitle(vm, "новый прокси")), width), ""}
	labelWidth := 8
	for _, field := range form.visibleFields() {
		if field == proxyFieldSubmit || field == proxyFieldCancel {
			continue
		}
		focused := field == form.focus
		marker := "  "
		if focused {
			marker = colors.accent("> ")
		}
		label := proxyLabel(field)
		label += strings.Repeat(" ", labelWidth-visibleWidth(label))
		value := ""
		if field == proxyFieldMode {
			value = pair("одной строкой", "по полям", form.byFields)
		} else {
			value = fieldText(*form.text(field), width-labelWidth-3, false, focused)
		}
		lines = append(lines, truncate(marker+label+value, width))
		indent := strings.Repeat(" ", labelWidth+2)
		if problem := form.problems[field]; problem != "" {
			lines = append(lines, wrapped(indent, problem, width, colors.bad)...)
		} else if focused {
			lines = append(lines, wrapped(indent, proxyHint(field), width, colors.muted)...)
		}
	}
	submit, cancel := "  [ Проверить и сохранить ]", "   [ Отмена ]"
	if form.focus == proxyFieldSubmit {
		submit = colors.accent("> [ Проверить и сохранить ]")
	}
	if form.focus == proxyFieldCancel {
		cancel = colors.accent(" > [ Отмена ]")
	}
	lines = append(lines, "", truncate(submit+cancel, width))
	// Сообщение переносится по словам: причина отказа в конце не теряется.
	paint := func(text string) string { return text }
	if form.noticeBad {
		paint = colors.bad
	}
	lines = append(lines, wrapped("", form.notice, width, paint)...)
	lines = append(lines, "",
		truncate(colors.muted("↑↓ или Tab — поле   Enter — дальше или подтвердить   Esc — назад"), width))
	if height > 0 && len(lines) > height {
		lines = lines[:height]
	}
	return strings.Join(lines, "\r\n")
}
