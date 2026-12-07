package main

import (
	"regexp"
	"sort"
	"strings"
)

// gitField — поле формы Git. Порядок констант — порядок полей на экране.
type gitField int

const (
	fieldProvider gitField = iota
	fieldOrigin
	fieldRepository
	fieldAccess
	fieldWriteBranch
	fieldReadBranches
	fieldToken
	fieldSave
	fieldCancel
)

// Проверки повторяют git_settings и git_read_mapping в manage.sh: ошибка
// показывается у поля сразу, а не после запроса токена. Решение всё равно
// остаётся за manage.sh — если правила разойдутся, его отказ покажет форма.
var (
	githubRepository = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$`)
	// RE2 не принимает вложенный повтор {0,254}{1,19} (больше 1000), поэтому
	// правило manage.sh проверяется по сегментам: от 2 до 20 сегментов.
	gitlabSegment = regexp.MustCompile(`^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,254}$`)
	gitlabOrigin  = regexp.MustCompile(`^https://([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z]([a-z0-9-]{0,61}[a-z0-9])?` +
		`(:([1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5]))?` +
		`(/[a-zA-Z0-9_~-][a-zA-Z0-9_.~-]*)*$`)
	// Имя ветки upstream: тот же шаблон, что UPSTREAM_BRANCH в git-mirror.py.
	// В RE2 нет просмотра вперёд, поэтому «..» и суффикс .lock проверяет
	// validBranchName.
	branchName  = regexp.MustCompile(`^([a-zA-Z0-9]([a-zA-Z0-9_.-]*[a-zA-Z0-9_-])?/)*[a-zA-Z0-9]([a-zA-Z0-9_.-]*[a-zA-Z0-9_-])?$`)
	branchLock  = regexp.MustCompile(`\.lock(/|$)`)
	branchAlias = regexp.MustCompile(`^[a-z][a-z0-9-]{0,31}$`)
	githubToken = regexp.MustCompile(`^[a-zA-Z0-9_-]{10,512}$`)
	gitlabToken = regexp.MustCompile(`^[a-zA-Z0-9_.-]{10,512}$`)
)

// validBranchName проверяет имя ветки upstream: части через /, каждая с буквы
// или цифры, точка внутри части допустима, но не «..», не в конце части и не .lock.
func validBranchName(branch string) bool {
	return branchName.MatchString(branch) && !strings.Contains(branch, "..") && !branchLock.MatchString(branch)
}

// gitlabProjectValid повторяет проверку проекта GitLab из git_settings.
func gitlabProjectValid(project string) bool {
	segments := strings.Split(project, "/")
	if len(segments) < 2 || len(segments) > 20 {
		return false
	}
	for _, segment := range segments {
		if !gitlabSegment.MatchString(segment) {
			return false
		}
	}
	return true
}

// gitForm — состояние формы новой настройки Git-шлюза. Токен хранится только
// здесь и только до отправки: на экран выводятся точки, в окружение и
// аргументы он не попадает.
type gitForm struct {
	gitlab   bool
	write    bool
	origin   line
	repo     line
	branch   line
	reads    line
	token    line
	focus    gitField
	problems map[gitField]string
}

// formEvent — что форма просит сделать после клавиши.
type formEvent int

const (
	formNone formEvent = iota
	formSave
	formCancel
	// formCheck и formClear — кнопки формы профиля оркестратора: проверка
	// подключения и удаление сохранённого ключа.
	formCheck
	formClear
)

// newGitForm заполняет форму сохранённой настройкой, кроме токена: его
// нужно ввести заново, сохранённый CLI не читает.
func newGitForm(saved *Git) gitForm {
	form := gitForm{focus: fieldProvider, problems: map[gitField]string{}}
	if saved == nil {
		return form
	}
	form.gitlab = saved.Provider == "gitlab"
	if form.gitlab {
		form.origin = form.origin.replace(saved.Origin)
	}
	form.repo = form.repo.replace(saved.Repository)
	form.write = saved.Write && saved.Branch != ""
	if form.write {
		form.branch = form.branch.replace(saved.Branch)
	}
	form.reads = form.reads.replace(strings.Join(saved.ReadBranches, ", "))
	form.focus = fieldRepository
	return form
}

// visibleFields возвращает видимые поля: адрес нужен только GitLab, ветка
// записи — только режиму записи.
func (form gitForm) visibleFields() []gitField {
	visible := []gitField{fieldProvider}
	if form.gitlab {
		visible = append(visible, fieldOrigin)
	}
	visible = append(visible, fieldRepository, fieldAccess)
	if form.write {
		visible = append(visible, fieldWriteBranch)
	}
	return append(visible, fieldReadBranches, fieldToken, fieldSave, fieldCancel)
}

// text возвращает редактор текстового поля или nil у выбора и кнопок.
func (form *gitForm) text(field gitField) *line {
	switch field {
	case fieldOrigin:
		return &form.origin
	case fieldRepository:
		return &form.repo
	case fieldWriteBranch:
		return &form.branch
	case fieldReadBranches:
		return &form.reads
	case fieldToken:
		return &form.token
	}
	return nil
}

// move переводит фокус на соседнее видимое поле, не выходя за края.
func (form gitForm) move(step int) gitForm {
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

// toggle переключает выбор провайдера или режима доступа.
func (form gitForm) toggle() gitForm {
	switch form.focus {
	case fieldProvider:
		form.gitlab = !form.gitlab
		delete(form.problems, fieldOrigin)
		delete(form.problems, fieldRepository)
		delete(form.problems, fieldToken)
	case fieldAccess:
		form.write = !form.write
		delete(form.problems, fieldWriteBranch)
	}
	return form
}

// apply обрабатывает клавишу. Стрелки вверх и вниз и Tab ходят по полям,
// влево и вправо или пробел переключают выбор, Enter проверяет поле и
// переходит к следующему, а на кнопке подтверждает её. Esc — назад без
// сохранения.
func (form gitForm) apply(data []byte) (gitForm, formEvent) {
	if len(data) == 0 {
		return form, formNone
	}
	form.problems = copyProblems(form.problems)
	choice := form.focus == fieldProvider || form.focus == fieldAccess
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
	if choice {
		if string(data) == " " || string(data) == "\x1b[C" || string(data) == "\x1b[D" ||
			string(data) == "\x1bOC" || string(data) == "\x1bOD" {
			return form.toggle(), formNone
		}
		return form, formNone
	}
	editor := form.text(form.focus)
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

// confirm — Enter: на кнопке подтверждает её, на поле проверяет его.
func (form gitForm) confirm() (gitForm, formEvent) {
	switch form.focus {
	case fieldSave:
		return form, formSave
	case fieldCancel:
		return form, formCancel
	}
	if problem := form.check(form.focus); problem != "" {
		form.problems[form.focus] = problem
		return form, formNone
	}
	delete(form.problems, form.focus)
	return form.move(1), formNone
}

func copyProblems(problems map[gitField]string) map[gitField]string {
	copied := make(map[gitField]string, len(problems))
	for field, problem := range problems {
		copied[field] = problem
	}
	return copied
}

// check проверяет одно поле и возвращает текст ошибки для показа под ним.
func (form gitForm) check(field gitField) string {
	switch field {
	case fieldOrigin:
		if !form.gitlab {
			return ""
		}
		origin := strings.TrimRight(strings.TrimSpace(form.origin.text()), "/")
		host := strings.TrimPrefix(origin, "https://")
		if index := strings.IndexAny(host, ":/"); index >= 0 {
			host = host[:index]
		}
		switch {
		case origin == "":
			return "укажите адрес сервера GitLab, например https://gitlab.example.com"
		case !strings.HasPrefix(origin, "https://"):
			return "адрес начинается с https://, например https://gitlab.example.com"
		case host == "github.com" || strings.HasSuffix(host, ".github.com"):
			return "это адрес GitHub: выберите провайдера github выше"
		case len(origin) > 512 || !gitlabOrigin.MatchString(origin):
			return "нужно DNS-имя сервера строчными буквами, например https://gitlab.example.com"
		}
	case fieldRepository:
		repository := strings.TrimSpace(form.repo.text())
		if form.gitlab {
			switch {
			case repository == "":
				return "укажите проект, например group/project или group/subgroup/project"
			case strings.HasSuffix(repository, ".git") || strings.HasSuffix(repository, ".atom"):
				return "без окончания .git: group/project"
			case len(repository) > 1024 || !gitlabProjectValid(repository):
				return "проект пишется как group/project, без https:// и пробелов"
			}
			return ""
		}
		switch {
		case repository == "":
			return "укажите репозиторий, например owner/name"
		case strings.HasPrefix(repository, "https://") || strings.HasPrefix(repository, "git@"):
			return "только владелец и имя, без адреса: owner/name"
		case strings.HasSuffix(repository, ".git"):
			return "без окончания .git: owner/name"
		case !githubRepository.MatchString(repository):
			return "репозиторий GitHub пишется как owner/name"
		}
	case fieldWriteBranch:
		if !form.write {
			return ""
		}
		branch := strings.TrimSpace(form.branch.text())
		switch {
		case branch == "":
			return "укажите отдельную ветку для записи, например agent/task-1"
		case branch == "main" || branch == "master":
			return "в main и master агент не пишет: возьмите отдельную ветку, например agent/task-1"
		case len(branch) > 120 || !validBranchName(branch):
			return "латиница, цифры, -, _ и точка, части через /, например agent/task-1"
		}
	case fieldReadBranches:
		_, problem := form.readBranches()
		return problem
	case fieldToken:
		token := form.token.text()
		pattern := githubToken
		if form.gitlab {
			pattern = gitlabToken
		}
		switch {
		case token == "":
			return "введите отдельный токен для этого репозитория"
		case len(token) < 10:
			return "токен короче 10 символов — похоже, он скопирован не целиком"
		case !pattern.MatchString(token):
			return "в токене недопустимые символы — скопируйте его заново без пробелов"
		}
	}
	return ""
}

// readBranches разбирает поле веток чтения: пары имя=ветка через запятую.
func (form gitForm) readBranches() ([]string, string) {
	text := strings.TrimSpace(form.reads.text())
	if text == "" {
		return nil, ""
	}
	seen := map[string]bool{}
	var entries []string
	for _, part := range strings.Split(text, ",") {
		entry := strings.TrimSpace(part)
		alias, branch, found := strings.Cut(entry, "=")
		alias, branch = strings.TrimSpace(alias), strings.TrimSpace(branch)
		switch {
		case entry == "":
			return nil, "лишняя запятая: пары пишутся как имя=ветка, имя=ветка"
		case !found:
			return nil, "«" + entry + "»: нужна пара имя=ветка, например reference=" + entry
		case alias == "main" || alias == "work":
			return nil, "имена main и work заняты шлюзом: назовите ветку иначе, например reference"
		case !branchAlias.MatchString(alias):
			return nil, "«" + alias + "»: имя — строчная латиница, цифры и -, с буквы, например reference"
		case len(branch) > 120 || !validBranchName(branch):
			return nil, "«" + branch + "»: ветка пишется как в репозитории, например release/test"
		case seen[alias]:
			return nil, "имя «" + alias + "» повторяется"
		}
		seen[alias] = true
		entries = append(entries, alias+"="+branch)
	}
	sort.Strings(entries)
	return entries, ""
}

// validate проверяет все видимые поля и переводит фокус на первое с ошибкой.
func (form gitForm) validate() (gitForm, bool) {
	form.problems = map[gitField]string{}
	visible := form.visibleFields()
	for _, field := range visible {
		if problem := form.check(field); problem != "" {
			form.problems[field] = problem
		}
	}
	for _, field := range visible {
		if form.problems[field] != "" {
			form.focus = field
			return form, false
		}
	}
	return form, true
}

// options собирает аргументы atrice git: форма идёт тем же разбором, что и
// командная строка, поэтому окружение manage.sh у них одинаковое.
func (form gitForm) options(vm string) []string {
	options := []string{vm, "--repo", strings.TrimSpace(form.repo.text())}
	if form.gitlab {
		options = append(options, "--provider", "gitlab",
			"--url", strings.TrimRight(strings.TrimSpace(form.origin.text()), "/"))
	}
	if form.write {
		options = append(options, "--write", strings.TrimSpace(form.branch.text()))
	}
	entries, _ := form.readBranches()
	for _, entry := range entries {
		options = append(options, "--read-branch", entry)
	}
	return options
}
