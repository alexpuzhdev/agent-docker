package main

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"time"
)

// orchestratorField — поле формы профиля оркестратора в порядке на экране.
type orchestratorField int

const (
	orchestratorURL orchestratorField = iota
	orchestratorModel
	orchestratorCA
	orchestratorKey
	// orchestratorCheck — быстрая проверка ключа и ID модели (/v1/models),
	// orchestratorProbe — пробный запрос к модели (/v1/chat/completions).
	orchestratorCheck
	orchestratorProbe
	orchestratorSave
	orchestratorClear
	// orchestratorProjects — проекты в ВМ, разрешённые чату.
	orchestratorProjects
	orchestratorCancel
	orchestratorTeam
)

var orchestratorFields = []orchestratorField{orchestratorURL, orchestratorModel, orchestratorCA, orchestratorKey,
	orchestratorCheck, orchestratorProbe, orchestratorSave, orchestratorClear, orchestratorProjects,
	orchestratorCancel, orchestratorTeam}

// formProbe — кнопка «Пробный запрос». События формы Git общие; новое
// объявлено здесь, чтобы не менять файлы чужих форм.
const formProbe = formClear + 1

// formProjects — кнопка «Проекты в ВМ».
const formProjects = formClear + 2
const formTeam = formClear + 3

// orchestratorForm — форма профиля. Новый ключ живёт только здесь и только
// до сохранения или проверки; на экран выводится лишь признак, что он введён.
type orchestratorForm struct {
	url      line
	model    line
	ca       line
	key      line
	focus    orchestratorField
	problems map[orchestratorField]string
}

func newOrchestratorForm(saved orchestratorProfile) orchestratorForm {
	form := orchestratorForm{problems: map[orchestratorField]string{}}
	form.url = form.url.replace(saved.BaseURL)
	form.model = form.model.replace(saved.Model)
	form.ca = form.ca.replace(saved.CAFile)
	if saved.BaseURL != "" && saved.Model != "" {
		form.focus = orchestratorKey
	}
	return form
}

func (form *orchestratorForm) text(field orchestratorField) *line {
	switch field {
	case orchestratorURL:
		return &form.url
	case orchestratorModel:
		return &form.model
	case orchestratorCA:
		return &form.ca
	case orchestratorKey:
		return &form.key
	}
	return nil
}

func (form orchestratorForm) move(step int) orchestratorForm {
	position := int(form.focus)
	form.focus = orchestratorFields[moveCursor(position, step, len(orchestratorFields))]
	return form
}

func (form orchestratorForm) button() bool {
	return form.focus >= orchestratorCheck
}

// apply обрабатывает клавишу так же, как форма Git: ↑↓ и Tab — поля, Enter
// проверяет поле и идёт дальше, на кнопке подтверждает её, Esc — назад.
func (form orchestratorForm) apply(data []byte) (orchestratorForm, formEvent) {
	if len(data) == 0 {
		return form, formNone
	}
	problems := make(map[orchestratorField]string, len(form.problems))
	for field, problem := range form.problems {
		problems[field] = problem
	}
	form.problems = problems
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
	if form.focus == orchestratorKey && !keyFieldInput(data) {
		// Курсор в скрытом поле не виден: стрелки и Home/End его не двигают,
		// иначе ввод незаметно попадал бы в середину ключа.
		return form, formNone
	}
	if editor == nil {
		if string(data) == "\x1b[C" || string(data) == "\x1bOC" {
			return form.move(1), formNone
		}
		if string(data) == "\x1b[D" || string(data) == "\x1bOD" {
			return form.move(-1), formNone
		}
		return form, formNone
	}
	updated, event := editor.apply(data)
	*editor = updated
	delete(form.problems, form.focus)
	if event == eventSubmit {
		return form.confirm()
	}
	return form, formNone
}

// keyFieldInput — допустимый ввод в скрытое поле ключа: текст, Backspace,
// Ctrl+U (стереть) и Enter. Перемещения курсора отбрасываются.
func keyFieldInput(data []byte) bool {
	switch data[0] {
	case 27, 1, 2, 5, 6, 11, 23:
		return false
	}
	return true
}

func (form orchestratorForm) confirm() (orchestratorForm, formEvent) {
	switch form.focus {
	case orchestratorCheck:
		return form, formCheck
	case orchestratorProbe:
		return form, formProbe
	case orchestratorSave:
		return form, formSave
	case orchestratorClear:
		return form, formClear
	case orchestratorProjects:
		return form, formProjects
	case orchestratorTeam:
		return form, formTeam
	case orchestratorCancel:
		return form, formCancel
	}
	if problem := form.check(form.focus); problem != "" {
		form.problems[form.focus] = problem
		return form, formNone
	}
	return form.move(1), formNone
}

func (form orchestratorForm) check(field orchestratorField) string {
	switch field {
	case orchestratorURL:
		return checkOrchestratorURL(form.url.text())
	case orchestratorModel:
		return checkOrchestratorModel(form.model.text())
	case orchestratorCA:
		return checkOrchestratorCA(form.ca.text())
	case orchestratorKey:
		return checkOrchestratorKey(form.key.text())
	}
	return ""
}

// validate проверяет поля и ставит фокус на первое с ошибкой.
func (form orchestratorForm) validate() (orchestratorForm, bool) {
	form.problems = map[orchestratorField]string{}
	for _, field := range []orchestratorField{orchestratorURL, orchestratorModel, orchestratorCA, orchestratorKey} {
		if problem := form.check(field); problem != "" {
			form.problems[field] = problem
		}
	}
	for _, field := range orchestratorFields {
		if form.problems[field] != "" {
			form.focus = field
			return form, false
		}
	}
	return form, true
}

// profile — профиль из полей формы. Поля пилота, которых форма не
// показывает, берутся из сохранённого профиля без изменений.
func (form orchestratorForm) profile(saved orchestratorProfile) orchestratorProfile {
	return orchestratorProfile{BaseURL: normalizedOrchestratorURL(form.url.text()),
		Model: strings.TrimSpace(form.model.text()), CAFile: strings.TrimSpace(form.ca.text()),
		StructuredOutput: saved.StructuredOutput, Timeout: saved.Timeout}
}

// orchestratorView — всё, что рисует экран /orchestrator.
type orchestratorView struct {
	store    orchestratorStore
	saved    orchestratorProfile
	keyState keyState
	form     orchestratorForm
	notice   string
	outcome  []string
	// confirmClear — ждём подтверждения удаления ключа.
	confirmClear bool
	feed         *keyFeed
}

// orchestratorScreen — экран /orchestrator: профиль модели оркестратора,
// общий для всех ВМ. Отмена ничего не записывает; запись идёт только по
// кнопке «Сохранить», удаление ключа — отдельной кнопкой с подтверждением.
func orchestratorScreen(root string, console streams) error {
	view := orchestratorView{store: newOrchestratorStore(root), feed: newKeyFeed(byteKeys)}
	saved, state, err := view.store.load()
	if err != nil {
		view.notice = colors.bad("Профиль не прочитан: " + clean(err.Error()) + ". Сохранение запишет его заново.")
	}
	view.saved, view.keyState = saved, state
	view.form = newOrchestratorForm(saved)
	for {
		height, width := terminalSize()
		fmt.Fprint(console.output, clearFrame+renderOrchestratorScreen(view, width, height))
		pressed := view.feed.next()
		if pressed.err != nil {
			return pressed.err
		}
		if view.confirmClear {
			view.confirmClear = false
			if pressed.key == 'y' {
				view = clearOrchestratorKey(view)
			} else {
				view.notice = "Ключ оставлен."
			}
			continue
		}
		view.notice, view.outcome = "", nil
		var event formEvent
		view.form, event = view.form.apply(pressed.data)
		switch event {
		case formCancel:
			view.form.key = line{}
			return nil
		case formSave:
			view = saveOrchestrator(view)
		case formCheck:
			view = checkOrchestrator(view, console, false)
		case formProbe:
			view = checkOrchestrator(view, console, true)
		case formProjects:
			if err := projectsScreen(root, view.feed, console); err != nil {
				return err
			}
		case formTeam:
			if view.form.key.text() != "" || view.form.profile(view.saved) != view.saved {
				view.notice = colors.bad("Сохраните изменения профиля или отмените их перед входом в команду.")
				continue
			}
			ui := teamUI{root: root, store: view.store, feed: view.feed, console: console}
			if err := ui.menu(); err != nil {
				return err
			}
			view.saved, view.keyState, err = view.store.load()
			if err != nil {
				view.notice = colors.bad(clean(err.Error()))
			}
			view.form = newOrchestratorForm(view.saved)
			view.form.focus = orchestratorTeam
		case formClear:
			if view.keyState == keyMissing {
				view.notice = "Сохранённого ключа нет."
				continue
			}
			view.confirmClear = true
			view.notice = colors.bad("Удалить сохранённый ключ? y — удалить, любая другая клавиша — оставить.")
		}
	}
}

// saveOrchestrator проверяет форму и записывает профиль. Пустое поле ключа
// оставляет сохранённый ключ; введённый ключ после попытки забывается.
func saveOrchestrator(view orchestratorView) orchestratorView {
	form, ok := view.form.validate()
	view.form = form
	if !ok {
		view.notice = colors.bad("Не сохранено: исправьте поле, отмеченное красным. Прежние настройки не менялись.")
		return view
	}
	newKey := form.key.text()
	profile := form.profile(view.saved)
	err := view.store.save(profile, newKey)
	view.form.key = line{}
	view.keyState = view.store.keyState()
	switch {
	case errors.Is(err, errRollbackFailed):
		view.notice = colors.bad("Не сохранено, и прежний ключ вернуть не удалось: " + clean(err.Error()))
		return view
	case errors.Is(err, errProfileBusy):
		view.notice = colors.bad("Не сохранено: " + errProfileBusy.Error() + ". Прежние настройки не менялись.")
		return view
	case err != nil:
		view.notice = colors.bad("Не сохранено, прежние настройки остались: " + clean(err.Error()))
		return view
	}
	view.saved = profile
	switch {
	case newKey != "":
		view.notice = colors.good("Сохранено, ключ записан.")
	case view.keyState != keyMissing:
		view.notice = colors.good("Сохранено, прежний ключ оставлен.")
	default:
		view.notice = colors.bad("Сохранено без ключа: модель не будет доступна, пока ключ не введён.")
	}
	view.form.focus = orchestratorCancel
	return view
}

func clearOrchestratorKey(view orchestratorView) orchestratorView {
	if err := view.store.clearKey(); err != nil {
		view.notice = colors.bad("Ключ не удалён: " + clean(err.Error()))
		return view
	}
	view.keyState = view.store.keyState()
	view.notice = colors.good("Ключ удалён. Адрес и модель сохранены.")
	return view
}

// checkOrchestrator проверяет подключение по значениям формы, ещё не
// сохраняя их: ключ — введённый или, если поле пустое, сохранённый.
func checkOrchestrator(view orchestratorView, console streams, probe bool) orchestratorView {
	form, ok := view.form.validate()
	view.form = form
	if !ok {
		view.notice = colors.bad("Проверка не запущена: исправьте поле, отмеченное красным.")
		return view
	}
	key := form.key.text()
	if key == "" {
		if view.keyState == keyMissing {
			view.form.focus = orchestratorKey
			view.notice = colors.bad("Нет ключа: введите ключ LiteLLM для проверки.")
			return view
		}
		saved, err := view.store.keyFor(form.profile(view.saved))
		if err != nil {
			view.notice = colors.bad("Сохранённый ключ не прочитан: " + clean(err.Error()))
			return view
		}
		key = saved
	}
	connection, err := newModelConnection(form.profile(view.saved), key)
	if err != nil {
		view.notice = colors.bad("Проверка не запущена: " + clean(err.Error()))
		return view
	}
	var result modelCheck
	draw := func(status string) string {
		height, width := terminalSize()
		shown := view
		shown.notice = status
		return renderOrchestratorScreen(shown, width, height)
	}
	// Подпись — сама выполняемая операция и её срок, без сменяющихся фаз:
	// индикатор добавляет к ней прошедшие секунды.
	operation := "GET /v1/models: ключ и ID модели, без генерации, срок " + spoken(accessCheckLimit)
	run := connection.checkAccess
	view.form.focus = orchestratorCheck
	if probe {
		operation = fmt.Sprintf("POST /v1/chat/completions: пробный запрос, лимит вывода %d токенов, срок %s; Esc — отменить",
			probeOutputTokens, spoken(probeLimit))
		run = connection.probe
		view.form.focus = orchestratorProbe
	}
	err = runActivity(view.feed, console.output, draw, true, []string{operation},
		func(ctx context.Context) error {
			result = run(ctx)
			return nil
		})
	if err != nil {
		view.notice = colors.muted("Проверка прервана (Esc).")
		return view
	}
	view.outcome = result.lines
	switch {
	case result.state == checkConfirmed && probe:
		view.notice = activity{}.finish("Модель отвечает.", nil).line(time.Now())
	case result.state == checkConfirmed:
		view.notice = activity{}.finish("Ключ и модель подтверждены списком моделей.", nil).line(time.Now()) +
			" Ответ модели проверяет «Пробный запрос»."
	case result.state == checkUnconfirmed:
		view.notice = colors.muted("? Доступ к модели не подтверждён и не опровергнут: нужен «Пробный запрос».")
	case probe:
		view.notice = activity{}.finish("", fmt.Errorf("Модель не ответила.")).line(time.Now())
	default:
		view.notice = activity{}.finish("", fmt.Errorf("Ключ или модель не подтверждены.")).line(time.Now())
	}
	return view
}

func orchestratorLabel(field orchestratorField) string {
	switch field {
	case orchestratorURL:
		return "Адрес LiteLLM"
	case orchestratorModel:
		return "Модель"
	case orchestratorCA:
		return "CA (путь)"
	case orchestratorKey:
		return "API-ключ"
	}
	return ""
}

func orchestratorHint(view orchestratorView, field orchestratorField) string {
	switch field {
	case orchestratorURL:
		return "HTTPS-адрес LiteLLM, например https://litellm.example.com/v1; /v1 допишется, если его нет"
	case orchestratorModel:
		return "имя модели так, как оно задано в LiteLLM (видно в /v1/models)"
	case orchestratorCA:
		return "необязательно: путь на хосте к PEM корпоративного CA; TLS проверяется всегда"
	case orchestratorKey:
		if view.keyState != keyMissing {
			return "ввод скрыт. Для другого адреса или CA введите новый ключ"
		}
		return "ввод скрыт; ключ хранится только на хосте в файле с правами 0600"
	}
	return ""
}

// keyStatus — что известно о ключе, без самого ключа.
func (view orchestratorView) keyStatus() string {
	switch view.keyState {
	case keySaved:
		return colors.good("сохранён") + colors.muted("  ("+view.store.keyPath()+", 0600)")
	case keyLoose:
		return colors.bad("сохранён, но права файла шире 0600") +
			colors.muted("  (пилот его не примет; «Сохранить» сузит права)")
	}
	return colors.bad("нет")
}

// renderOrchestratorScreen рисует экран профиля. Значение ключа на экран не
// выводится никогда: только признак, что новый ключ введён.
func renderOrchestratorScreen(view orchestratorView, width, height int) string {
	if width < 20 {
		width = 20
	}
	saved := view.saved
	shown := func(value string) string {
		if value == "" {
			return colors.muted("не задано")
		}
		return clean(value)
	}
	lines := []string{
		truncate(colors.accent("atrice "+version+" — профиль оркестратора (общий для всех ВМ)"), width), "",
		truncate(colors.accent("Сейчас"), width),
		truncate("  Адрес:  "+shown(saved.BaseURL), width),
		truncate("  Модель: "+shown(saved.Model), width),
		truncate("  CA:     "+shown(saved.CAFile), width),
		truncate("  Ключ:   "+view.keyStatus(), width),
		truncate(colors.muted("  Профиль хранится только на хосте и в ВМ не передаётся: "+view.store.profilePath()), width),
		"",
		truncate(colors.accent("Изменить"), width),
	}
	labelWidth := 15
	form := view.form
	for _, field := range []orchestratorField{orchestratorURL, orchestratorModel, orchestratorCA, orchestratorKey} {
		focused := field == form.focus
		marker := "  "
		if focused {
			marker = colors.accent("> ")
		}
		label := orchestratorLabel(field)
		label += strings.Repeat(" ", labelWidth-visibleWidth(label))
		var value string
		if field == orchestratorKey {
			switch {
			case form.key.text() != "":
				value = "•••••• " + colors.muted("(введён новый ключ)")
			case view.keyState != keyMissing:
				value = colors.muted("(пусто — оставить сохранённый)")
			default:
				value = colors.muted("(не задан)")
			}
			if focused {
				value += "\x1b[7m \x1b[27m"
			}
		} else {
			value = fieldText(*form.text(field), width-labelWidth-3, false, focused)
		}
		lines = append(lines, truncate(marker+label+value, width))
		indent := strings.Repeat(" ", labelWidth+2)
		if problem := form.problems[field]; problem != "" {
			lines = append(lines, wrapped(indent, problem, width, colors.bad)...)
		} else if focused {
			lines = append(lines, wrapped(indent, orchestratorHint(view, field), width, colors.muted)...)
		}
	}
	buttons := []struct {
		field orchestratorField
		label string
	}{{orchestratorCheck, "Проверить ключ и модель"}, {orchestratorProbe, "Пробный запрос"}, {orchestratorSave, "Сохранить"},
		{orchestratorClear, "Удалить ключ"}, {orchestratorProjects, "Проекты в ВМ"}, {orchestratorCancel, "Отмена"},
		{orchestratorTeam, "Команда и провайдеры"}}
	// Кнопки двумя рядами — действия с моделью и действия с профилем, а в
	// узком окне по одной в строке: кнопка в фокусе не уходит за край.
	var rows []string
	row := ""
	for _, button := range buttons {
		text := "  [ " + button.label + " ] "
		if button.field == form.focus {
			text = colors.accent("> [ "+button.label+" ]") + " "
		}
		if width < 80 {
			rows = append(rows, truncate(text, width))
			continue
		}
		if row != "" && (button.field == orchestratorSave || visibleWidth(row)+visibleWidth(text) > width) {
			rows = append(rows, truncate(row, width))
			row = ""
		}
		row += text
	}
	if row != "" {
		rows = append(rows, truncate(row, width))
	}
	lines = append(lines, "")
	lines = append(lines, rows...)
	lines = append(lines, "",
		truncate(colors.muted("↑↓ или Tab — поле   Enter — дальше или подтвердить   Esc — назад без сохранения"), width))
	for _, row := range view.outcome {
		lines = append(lines, truncate("  "+row, width))
	}
	lines = append(lines, truncate(view.notice, width))
	if height > 0 && len(lines) > height {
		lines = lines[len(lines)-height:]
	}
	return strings.Join(lines, "\r\n")
}
