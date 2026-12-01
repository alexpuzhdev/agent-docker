package main

import (
	"errors"
	"net"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
)

// Upstream-прокси ВМ хранится в каталоге ВМ файлом upstream одной строкой
// http://хост:порт, при необходимости с «логин:пароль@» перед хостом. Его читает шлюз (readUpstream в
// v2/upstream.cjs), поэтому правила разбора здесь повторяют readUpstream:
// только http, хост обязателен, без пути, параметров и якоря, логин и пароль
// только вместе. Окончательное решение остаётся за проверкой manage.sh.

// proxyEndpoint — точка подключения к прокси без учётных данных: по ней
// сравниваются настройки разных ВМ.
type proxyEndpoint struct {
	host string
	port int
}

// String — хост и порт, у IPv6 хост в скобках.
func (endpoint proxyEndpoint) String() string {
	return net.JoinHostPort(endpoint.host, strconv.Itoa(endpoint.port))
}

// proxySettings — разобранный адрес прокси вместе с учётными данными. Живёт
// только в памяти формы до сохранения; на экран выводится лишь endpoint.
type proxySettings struct {
	endpoint proxyEndpoint
	login    string
	password string
}

// authorized сообщает, есть ли у прокси логин и пароль.
func (settings proxySettings) authorized() bool {
	return settings.login != ""
}

// address собирает строку для файла upstream. Логин и пароль кодируются, так
// что @, :, / и % в них не ломают разбор шлюза.
func (settings proxySettings) address() string {
	address := url.URL{Scheme: "http", Host: settings.endpoint.String()}
	if settings.authorized() {
		address.User = url.UserPassword(settings.login, settings.password)
	}
	return address.String()
}

// summary — описание для экрана без учётных данных.
func (settings proxySettings) summary() string {
	if settings.authorized() {
		return settings.endpoint.String() + " · с авторизацией"
	}
	return settings.endpoint.String() + " · без авторизации"
}

// proxyAddressLimit — предел длины адреса: строка файла upstream и кадр
// дескриптора manage.sh.
const proxyAddressLimit = 2048

// normalizedHost приводит хост к виду для сравнения: нижний регистр, без
// завершающей точки и скобок IPv6. DNS не опрашивается: имя и его IP —
// разные точки подключения.
func normalizedHost(host string) string {
	host = strings.TrimSuffix(strings.TrimPrefix(host, "["), "]")
	return strings.TrimSuffix(strings.ToLower(host), ".")
}

// parseProxyAddress разбирает полный адрес прокси. Схему можно не писать:
// без неё подставляется http://, как и в manage.sh. Порт обязателен —
// ошибиться с ним легче, чем с умолчанием. Вторым значением возвращается
// текст ошибки для показа у поля.
func parseProxyAddress(text string) (proxySettings, string) {
	text = strings.TrimSpace(text)
	switch {
	case text == "":
		return proxySettings{}, "укажите адрес, например http://proxy.example:3128 (логин и пароль — перед хостом: логин:пароль@)"
	case len(text) > proxyAddressLimit:
		return proxySettings{}, "адрес длиннее " + strconv.Itoa(proxyAddressLimit) + " символов"
	}
	if !strings.Contains(text, "://") {
		text = "http://" + text
	}
	parsed, err := url.Parse(text)
	if err != nil {
		return proxySettings{}, "адрес не разобрать: спецсимволы в пароле удобнее вводить по полям"
	}
	settings, problem := proxyFromURL(parsed, true)
	return settings, problem
}

// proxyFromURL проверяет разобранный адрес по правилам readUpstream. Без
// requirePort отсутствующий порт считается 80, как в шлюзе: так читаются уже
// сохранённые настройки.
func proxyFromURL(parsed *url.URL, requirePort bool) (proxySettings, string) {
	switch {
	case parsed.Scheme != "http":
		return proxySettings{}, "поддерживается только http://; https:// и socks шлюз не принимает"
	case parsed.Opaque != "" || (parsed.Path != "" && parsed.Path != "/") || parsed.RawQuery != "" ||
		parsed.ForceQuery || parsed.Fragment != "":
		return proxySettings{}, "только хост и порт, без пути и параметров; спецсимволы в пароле — по полям"
	}
	host := normalizedHost(parsed.Hostname())
	if host == "" {
		return proxySettings{}, "укажите хост прокси, например proxy.example"
	}
	port := 80
	if text := parsed.Port(); text != "" {
		value, problem := proxyPort(text)
		if problem != "" {
			return proxySettings{}, problem
		}
		port = value
	} else if requirePort {
		return proxySettings{}, "укажите порт после двоеточия, например proxy.example:3128"
	}
	settings := proxySettings{endpoint: proxyEndpoint{host: host, port: port}}
	if parsed.User != nil {
		password, _ := parsed.User.Password()
		settings.login, settings.password = parsed.User.Username(), password
	}
	if (settings.login == "") != (settings.password == "") {
		return proxySettings{}, "логин и пароль указываются вместе"
	}
	return settings, ""
}

// proxyPort проверяет порт: число от 1 до 65535.
func proxyPort(text string) (int, string) {
	value, err := strconv.Atoi(strings.TrimSpace(text))
	if err != nil || value < 1 || value > 65535 || strings.TrimSpace(text) != strconv.Itoa(value) {
		return 0, "порт — число от 1 до 65535, например 3128"
	}
	return value, ""
}

// readSavedProxy читает файл upstream ВМ. Учётные данные возвращаются вместе
// с адресом, но вызывающий код показывает только endpoint.
func readSavedProxy(dir string) (proxySettings, error) {
	content, err := os.ReadFile(filepath.Join(dir, "upstream"))
	if err != nil {
		return proxySettings{}, err
	}
	parsed, err := url.Parse(strings.TrimSpace(string(content)))
	if err != nil {
		return proxySettings{}, errors.New("файл upstream не разобрать")
	}
	settings, problem := proxyFromURL(parsed, false)
	if problem != "" {
		return proxySettings{}, errors.New("файл upstream не разобрать")
	}
	return settings, nil
}

// proxyUse — другая ВМ, у которой настроен тот же прокси.
type proxyUse struct {
	name string
	// removed — ВМ убрана из списка, но её настройки сохранены.
	removed bool
	// unreadable — файл ВМ не прочитан, совпадение проверить нельзя.
	unreadable bool
}

// label — как ВМ называется в сообщении о совпадении.
func (use proxyUse) label() string {
	if use.removed {
		return use.name + " (убрана из списка)"
	}
	return use.name
}

// proxyUses ищет другие ВМ с той же точкой подключения. Сравниваются только
// нормализованные хост и порт: учётные данные других ВМ не сравниваются и в
// результат не попадают. ВМ без файла upstream пропускаются молча.
func proxyUses(state, current string, endpoint proxyEndpoint) []proxyUse {
	entries, err := os.ReadDir(state)
	if err != nil {
		return nil
	}
	var uses []proxyUse
	for _, entry := range entries {
		if !entry.IsDir() || !validName(entry.Name()) || entry.Name() == current {
			continue
		}
		dir := filepath.Join(state, entry.Name())
		_, removedErr := os.Stat(filepath.Join(dir, "removed"))
		use := proxyUse{name: entry.Name(), removed: removedErr == nil}
		saved, err := readSavedProxy(dir)
		switch {
		case errors.Is(err, os.ErrNotExist):
			continue
		case err != nil:
			use.unreadable = true
		case saved.endpoint != endpoint:
			continue
		}
		uses = append(uses, use)
	}
	sort.Slice(uses, func(first, second int) bool {
		return vmNumber(uses[first].name) < vmNumber(uses[second].name)
	})
	return uses
}

// usesMessage — строки о совпадении: где прокси уже используется и где это
// проверить не удалось. Пустой результат — совпадений нет.
func usesMessage(uses []proxyUse) []string {
	var matched, unknown []string
	for _, use := range uses {
		if use.unreadable {
			unknown = append(unknown, use.name)
		} else {
			matched = append(matched, use.label())
		}
	}
	var lines []string
	if len(matched) > 0 {
		lines = append(lines, "Прокси уже используется в "+strings.Join(matched, ", ")+".")
	}
	if len(unknown) > 0 {
		lines = append(lines, "Не удалось проверить: "+strings.Join(unknown, ", ")+".")
	}
	return lines
}

// proxyField — поле формы прокси. Порядок констант — порядок на экране.
type proxyField int

const (
	proxyFieldMode proxyField = iota
	proxyFieldLine
	proxyFieldHost
	proxyFieldPort
	proxyFieldLogin
	proxyFieldPassword
	proxyFieldSubmit
	proxyFieldCancel
)

// proxyForm — форма нового прокси. Значения видны при наборе, как решил
// пользователь; после закрытия формы их стирает wipe. Два способа ввода:
// одной строкой или по полям — переключение переносит заполненное.
type proxyForm struct {
	byFields bool
	full     line
	host     line
	port     line
	login    line
	password line
	focus    proxyField
	problems map[proxyField]string
	// notice — сообщение формы целиком, например о неразобранной строке;
	// noticeBad — это отказ, его показывают красным.
	notice    string
	noticeBad bool
}

func newProxyForm() proxyForm {
	return proxyForm{focus: proxyFieldLine, problems: map[proxyField]string{}}
}

// visibleFields — поля текущего способа ввода и кнопки.
func (form proxyForm) visibleFields() []proxyField {
	if form.byFields {
		return []proxyField{proxyFieldMode, proxyFieldHost, proxyFieldPort, proxyFieldLogin, proxyFieldPassword,
			proxyFieldSubmit, proxyFieldCancel}
	}
	return []proxyField{proxyFieldMode, proxyFieldLine, proxyFieldSubmit, proxyFieldCancel}
}

// text — редактор текстового поля или nil у переключателя и кнопок.
func (form *proxyForm) text(field proxyField) *line {
	switch field {
	case proxyFieldLine:
		return &form.full
	case proxyFieldHost:
		return &form.host
	case proxyFieldPort:
		return &form.port
	case proxyFieldLogin:
		return &form.login
	case proxyFieldPassword:
		return &form.password
	}
	return nil
}

// move переводит фокус на соседнее видимое поле, не выходя за края.
func (form proxyForm) move(step int) proxyForm {
	visible := form.visibleFields()
	position := 0
	for index, field := range visible {
		if field == form.focus {
			position = index
		}
	}
	form.focus = visible[moveCursor(position, step, len(visible))]
	return form
}

// toggle меняет способ ввода и переносит заполненное: строка разбирается на
// поля, поля собираются в строку. Неразобранное не теряется — прежние
// значения другого способа остаются, а форма объясняет почему.
func (form proxyForm) toggle() proxyForm {
	form.problems = map[proxyField]string{}
	form.notice, form.noticeBad = "", false
	if form.byFields {
		if settings, problem := form.fromFields(); problem == "" {
			form.full = form.full.replace(settings.address())
		} else if !form.fieldsEmpty() {
			form.notice = "поля не собраны в строку: " + problem
		}
	} else if strings.TrimSpace(form.full.text()) != "" {
		if settings, problem := parseProxyAddress(form.full.text()); problem == "" {
			form.host = form.host.replace(settings.endpoint.host) // IPv6 без скобок: их добавит сборка адреса
			form.port = form.port.replace(strconv.Itoa(settings.endpoint.port))
			form.login = form.login.replace(settings.login)
			form.password = form.password.replace(settings.password)
		} else {
			form.notice = "строка не разобрана на поля: " + problem
		}
	}
	form.byFields = !form.byFields
	return form
}

// fieldsEmpty сообщает, что в полях ничего не введено.
func (form proxyForm) fieldsEmpty() bool {
	for _, editor := range []line{form.host, form.port, form.login, form.password} {
		if strings.TrimSpace(editor.text()) != "" {
			return false
		}
	}
	return true
}

// fromFields собирает настройки из полей и проверяет их тем же разбором, что
// и строку: правила у обоих способов одни.
func (form proxyForm) fromFields() (proxySettings, string) {
	if _, problem := form.checkField(proxyFieldHost); problem != "" {
		return proxySettings{}, problem
	}
	if _, problem := form.checkField(proxyFieldPort); problem != "" {
		return proxySettings{}, problem
	}
	if _, problem := form.checkField(proxyFieldPassword); problem != "" {
		return proxySettings{}, problem
	}
	host := normalizedHost(strings.TrimSpace(form.host.text()))
	port, _ := proxyPort(form.port.text())
	settings := proxySettings{endpoint: proxyEndpoint{host: host, port: port},
		login: form.login.text(), password: form.password.text()}
	// Сборка и повторный разбор ловят хост, который url не примет.
	parsed, problem := parseProxyAddress(settings.address())
	if problem != "" {
		return proxySettings{}, problem
	}
	return parsed, ""
}

// checkField проверяет одно поле. Первое значение — поле, у которого
// показать ошибку (логин и пароль проверяются парой).
func (form proxyForm) checkField(field proxyField) (proxyField, string) {
	switch field {
	case proxyFieldLine:
		_, problem := parseProxyAddress(form.full.text())
		return field, problem
	case proxyFieldHost:
		host := strings.TrimSpace(form.host.text())
		switch {
		case host == "":
			return field, "укажите хост, например proxy.example или 10.0.0.5"
		case strings.Contains(host, "://") || strings.Contains(host, "@"):
			return field, "только хост; полный адрес вставляется способом «Одной строкой»"
		case strings.ContainsAny(host, " /?#"):
			return field, "в хосте не бывает пробелов и символов / ? #"
		case strings.Count(host, ":") == 1:
			return field, "порт — в отдельном поле ниже"
		}
	case proxyFieldPort:
		_, problem := proxyPort(form.port.text())
		return field, problem
	case proxyFieldPassword:
		// Пара проверяется на пароле и при сохранении: на логине пароль
		// ещё не введён.
		if (form.login.text() == "") != (form.password.text() == "") {
			if form.login.text() == "" {
				return proxyFieldLogin, "логин и пароль указываются вместе: введите логин"
			}
			return proxyFieldPassword, "логин и пароль указываются вместе: введите пароль"
		}
	}
	return field, ""
}

// settings проверяет форму целиком. При ошибке фокус встаёт на поле с ней.
func (form proxyForm) settings() (proxyForm, proxySettings, bool) {
	form.problems = map[proxyField]string{}
	form.notice, form.noticeBad = "", false
	if !form.byFields {
		settings, problem := parseProxyAddress(form.full.text())
		if problem != "" {
			form.problems[proxyFieldLine], form.focus = problem, proxyFieldLine
			return form, proxySettings{}, false
		}
		return form, settings, true
	}
	for _, field := range []proxyField{proxyFieldHost, proxyFieldPort, proxyFieldPassword} {
		if shown, problem := form.checkField(field); problem != "" {
			form.problems[shown], form.focus = problem, shown
			return form, proxySettings{}, false
		}
	}
	settings, problem := form.fromFields()
	if problem != "" {
		form.problems[proxyFieldHost], form.focus = problem, proxyFieldHost
		return form, proxySettings{}, false
	}
	return form, settings, true
}

// apply обрабатывает клавишу. Стрелки вверх и вниз и Tab ходят по полям,
// ←→ или пробел на переключателе меняют способ ввода, Enter проверяет поле
// и переходит дальше, а на кнопке подтверждает её. Esc — назад без
// сохранения. Буквы — только текст полей.
func (form proxyForm) apply(data []byte) (proxyForm, formEvent) {
	if len(data) == 0 {
		return form, formNone
	}
	form.problems = copyProxyProblems(form.problems)
	switch {
	case string(data) == "\x1b[Z":
		return form.move(-1), formNone
	case data[0] == 9:
		return form.move(1), formNone
	}
	switch decodeKey(data) {
	case keyUp:
		return form.move(-1), formNone
	case keyDown:
		return form.move(1), formNone
	case keyEscape, keyInterrupt, keyDetach:
		return form, formCancel
	case keyEnter:
		return form.confirm()
	}
	editor := form.text(form.focus)
	if editor == nil {
		arrow := decodeKey(data)
		if form.focus == proxyFieldMode {
			if string(data) == " " || arrow == keyLeft || arrow == keyRight {
				return form.toggle(), formNone
			}
			return form, formNone
		}
		if arrow == keyRight {
			return form.move(1), formNone
		}
		if arrow == keyLeft {
			return form.move(-1), formNone
		}
		return form, formNone
	}
	updated, event := editor.apply(data)
	*editor = updated
	delete(form.problems, form.focus)
	form.notice, form.noticeBad = "", false
	if event == eventSubmit {
		return form.confirm()
	}
	return form, formNone
}

// confirm — Enter: на кнопке подтверждает её, на поле проверяет его и
// переводит фокус дальше. Переключатель Enter не меняет — только ←→.
func (form proxyForm) confirm() (proxyForm, formEvent) {
	switch form.focus {
	case proxyFieldSubmit:
		return form, formSave
	case proxyFieldCancel:
		return form, formCancel
	case proxyFieldMode:
		return form.move(1), formNone
	}
	if shown, problem := form.checkField(form.focus); problem != "" {
		form.problems[shown] = problem
		return form, formNone
	}
	delete(form.problems, form.focus)
	return form.move(1), formNone
}

func copyProxyProblems(problems map[proxyField]string) map[proxyField]string {
	copied := make(map[proxyField]string, len(problems))
	for field, problem := range problems {
		copied[field] = problem
	}
	return copied
}

// wipe стирает введённое: руны редакторов затираются, а не только
// отпускаются. Строки, уже собранные из них, Go не даёт затереть — они
// живут до сборки мусора, но ни на экран, ни в журналы не выводятся.
func (form proxyForm) wipe() proxyForm {
	for _, editor := range []*line{&form.full, &form.host, &form.port, &form.login, &form.password} {
		for index := range editor.runes {
			editor.runes[index] = 0
		}
		*editor = line{}
	}
	form.problems = map[proxyField]string{}
	form.notice, form.noticeBad = "", false
	return form
}

// redactProxy убирает из текста manage.sh всё, что может повторить секрет:
// полный адрес, логин и пароль в обычном и закодированном виде. Короткие
// значения не заменяются, чтобы не испортить сообщение целиком.
func redactProxy(text string, settings proxySettings) string {
	var secrets []string
	for _, value := range []string{settings.address(), settings.login, settings.password} {
		if len([]rune(value)) >= 3 {
			secrets = append(secrets, value, url.PathEscape(value), url.QueryEscape(value))
		}
	}
	if settings.authorized() {
		// Кодировка userinfo, как в файле upstream: логин и пароль по
		// отдельности и вместе.
		secrets = append(secrets, url.UserPassword(settings.login, settings.password).String(),
			url.User(settings.login).String(),
			strings.TrimPrefix(url.UserPassword("x", settings.password).String(), "x:"))
	}
	sort.Slice(secrets, func(first, second int) bool { return len(secrets[first]) > len(secrets[second]) })
	for _, secret := range secrets {
		if secret != "" {
			text = strings.ReplaceAll(text, secret, "•••")
		}
	}
	return text
}
