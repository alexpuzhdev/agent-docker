package main

// Слой меню для /settings → Git-шлюз → список проектов.
//
// Ядро — контракт manage.sh vm-git-projects (v2/host/GIT-PROJECTS.md): здесь
// только его вызов, разбор ответа и строки списка для экрана. Токен уходит
// цели только через дескриптор 3 (GIT_TOKEN_FD), PEM доверенного CA и JSON
// запроса — через stdin. Сам экран (курсор, клавиши, форма) подключается в
// базе с /settings: этот файл от кадра меню не зависит.

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"
)

type branchRules struct {
	Read  []string `json:"read"`
	Write []string `json:"write"`
}

// gitProject содержит данные ответа list без токена.
type gitProject struct {
	Dedicated        bool
	Assignment       string
	ProjectionGate   bool              `json:"projectionGate"`
	Workspace        string            `json:"workspace"`
	TaskBranch       string            `json:"taskBranch"`
	ReplacementCount int               `json:"replacementCount"`
	Profile          string            `json:"profile"`
	Rules            *branchRules      `json:"branchRules"`
	Alias            string            `json:"alias"`
	Provider         string            `json:"provider"`
	Origin           string            `json:"origin"`
	Repository       string            `json:"repository"`
	Write            bool              `json:"write"`
	WriteBranch      string            `json:"writeBranch"`
	ReadBranches     map[string]string `json:"readBranches"`
	BaseBranch       string            `json:"baseBranch"`
	GuestURL         string            `json:"guestUrl"`
	State            string            `json:"state"`
	Served           bool              `json:"served"`
	WriteOpen        bool              `json:"writeOpen"`
	LastSuccess      *string           `json:"lastSuccess"`
	LastAttempt      *string           `json:"lastAttempt"`
	Reason           *string           `json:"reason"`
	CA               bool              `json:"ca"`
	SyncRequired     bool              `json:"syncRequired"`
}

type gitProjectList struct {
	WriterRunning *bool        `json:"writerRunning"`
	Limit         int          `json:"limit"`
	Projects      []gitProject `json:"projects"`
}

// gitProjectRequest — запрос add и update. Пустые поля update не передаёт.
type gitProjectRequest struct {
	ProjectionGate *bool             `json:"projectionGate,omitempty"`
	Workspace      *string           `json:"workspace,omitempty"`
	TaskBranch     *string           `json:"taskBranch,omitempty"`
	Profile        *string           `json:"profile,omitempty"`
	Rules          *branchRules      `json:"branchRules,omitempty"`
	BaseBranch     string            `json:"baseBranch,omitempty"`
	Alias          string            `json:"alias,omitempty"`
	Provider       string            `json:"provider,omitempty"`
	Origin         string            `json:"origin,omitempty"`
	Repository     string            `json:"repository,omitempty"`
	Write          *bool             `json:"write,omitempty"`
	WriteBranch    string            `json:"writeBranch,omitempty"`
	ReadBranches   map[string]string `json:"readBranches,omitempty"`
}

var (
	gitProjectAlias = regexp.MustCompile(`^[a-z](?:[a-z0-9-]{0,30}[a-z0-9])?$`)
	gitProjectState = map[string]string{
		"pending": "ожидает первой синхронизации",
		"ok":      "синхронизирован",
		"stale":   "upstream недоступен, выдаётся последняя копия только для чтения",
		"failed":  "проверенной копии нет",
		"revoked": "доступ отозван провайдером, выдача выключена",
	}
	gitProjectReason = map[string]string{
		"network":    "сеть или ответ сервера",
		"timeout":    "тайм-аут",
		"tls":        "сертификат не прошёл проверку",
		"denied":     "провайдер подтвердил отказ",
		"publish":    "ошибка публикации на хосте",
		"branch":     "недоступна базовая ветка",
		"projection": "обязательная проверка проекции не пройдена",
	}
)

// parseGitProjects разбирает ответ list. Неизвестное состояние или чужой
// алиас — отказ: экран не показывает то, чего не понимает.
func parseGitProjects(data []byte) (gitProjectList, error) {
	var list gitProjectList
	if err := json.Unmarshal(data, &list); err != nil {
		return gitProjectList{}, errors.New("ответ каталога Git-проектов не читается")
	}
	if list.Limit <= 0 || len(list.Projects) > list.Limit {
		return gitProjectList{}, errors.New("ответ каталога Git-проектов некорректен")
	}
	for _, project := range list.Projects {
		if _, known := gitProjectState[project.State]; !known || !gitProjectAlias.MatchString(project.Alias) {
			return gitProjectList{}, errors.New("ответ каталога Git-проектов некорректен")
		}
	}
	return list, nil
}

// gitProjectsEnabled сообщает, переведена ли ВМ на каталог проектов.
func gitProjectsEnabled(vmDir string) bool {
	_, err := os.Stat(filepath.Join(vmDir, "git-host-private", "projects.json"))
	return err == nil
}

// gitProjectAccess — что видит гость: чтение, запись в work или ничего.
func gitProjectAccess(project gitProject) string {
	switch {
	case project.Dedicated && project.Served:
		return clean(project.Assignment) + " · права в /git"
	case !project.Served:
		return "не выдаётся"
	case project.WriteOpen && project.Rules != nil:
		return "чтение и запись по правилам"
	case project.WriteOpen:
		return "чтение и запись в work → " + project.WriteBranch
	default:
		return "только чтение"
	}
}

// gitProjectBranches сортирует ветки чтения по именам в госте.
func gitProjectBranches(project gitProject) string {
	var parts []string
	if project.Profile != "" {
		parts = append(parts, "профиль "+clean(project.Profile))
	}
	if rules := project.Rules; rules != nil {
		if project.Write && len(rules.Write) > 0 {
			parts = append(parts, "запись "+clean(strings.Join(rules.Write, ", ")))
		}
		if len(rules.Read) > 0 {
			parts = append(parts, "чтение "+clean(strings.Join(rules.Read, ", ")))
		}
	}
	if project.Write && project.WriteBranch != "" {
		parts = append(parts, "запись "+clean(project.WriteBranch))
	}
	if project.BaseBranch != "" {
		parts = append(parts, "база "+clean(project.BaseBranch))
	}
	if len(project.ReadBranches) > 0 {
		reads := make([]string, 0, len(project.ReadBranches))
		for alias, branch := range project.ReadBranches {
			reads = append(reads, clean(alias)+"="+clean(branch))
		}
		sort.Strings(reads)
		parts = append(parts, "чтение "+strings.Join(reads, ", "))
	}
	return strings.Join(parts, " · ")
}

// gitProjectLines — строки списка проектов для экрана: по проекту заголовок
// и подробности с отступом. Цвета и обрезку по ширине добавляет экран.
func gitProjectLines(list gitProjectList) []string {
	lines := []string{"Проектов: " + strconv.Itoa(len(list.Projects)) + " из " + strconv.Itoa(list.Limit)}
	if len(list.Projects) == 0 {
		return append(lines, "Проектов нет. Добавьте первый: провайдер, репозиторий, токен.")
	}
	if list.WriterRunning != nil && !*list.WriterRunning {
		lines = append(lines, "Обработчик push выключен. Для запуска откройте действия по Tab.")
		lines = append(lines, "Ветки записи видны и при отключённом push в доступных гостю проектах.")
	}
	for _, project := range list.Projects {
		if project.Dedicated {
			project.GuestURL = ""
		}
		if list.WriterRunning != nil && !*list.WriterRunning {
			project.WriteOpen = false
			if project.ProjectionGate {
				project.Served = false
			}
		}
		server := "GitHub"
		if project.Provider == "gitlab" {
			server = "GitLab " + project.Origin
		}
		lines = append(lines,
			clean(project.Alias)+" — "+gitProjectState[project.State],
			"  "+clean(server)+": "+clean(project.Repository),
			"  гостю: "+clean(gitProjectAccess(project))+", "+clean(project.GuestURL))
		if branches := gitProjectBranches(project); branches != "" {
			lines = append(lines, "  ветки: "+branches)
		}
		if project.ProjectionGate {
			lines = append(lines, "  проверка проекции: обязательна (Gitleaks, только текст до 2 МиБ)")
			if list.WriterRunning != nil && !*list.WriterRunning {
				lines = append(lines, "  для чтения нужен обработчик хоста. Выберите «Запустить в фоне».")
			}
		}
		if project.Dedicated {
			lines = append(lines, "  Профиль чата. Ветки и папка задаются в /git.")
			continue
		}
		group := ""
		if project.Workspace != "" {
			group = clean(project.Workspace) + "/"
		}
		lines = append(lines, "  папка: ~/projects/"+group+clean(project.Alias))
		if project.TaskBranch != "" {
			folder := strings.ReplaceAll(clean(project.TaskBranch), "/", "+")
			lines = append(lines, "  worktree: ~/tasks/"+group+folder+"/"+clean(project.Alias)+" ("+clean(project.TaskBranch)+")")
		}
		if project.Reason != nil && project.State != "ok" {
			if label, known := gitProjectReason[*project.Reason]; known {
				lines = append(lines, "  причина: "+label)
			}
		}
		if project.CA {
			lines = append(lines, "  TLS: доверенный CA проекта")
		}
		if project.ReplacementCount < 0 {
			lines = append(lines, "  фильтр проекта не прочитан")
		} else if project.ReplacementCount > 0 {
			lines = append(lines, "  замен в фильтре: "+strconv.Itoa(project.ReplacementCount))
		}
		if project.SyncRequired {
			lines = append(lines, "  настройка изменена: выдача выключена до синхронизации")
		}
		latest := "нет"
		if project.LastSuccess != nil {
			latest = *project.LastSuccess
		}
		lines = append(lines, "  последняя проверенная копия: "+clean(latest))
	}
	return lines
}

// gitProjectsCall вызывает контракт каталога для одной ВМ.
type gitProjectsCall struct {
	root  string
	vm    string
	limit time.Duration
}

// manage запускает цель manage.sh своей группой процессов. secret, если
// задан, уходит через дескриптор 3; в аргументах и окружении его нет.
func (call gitProjectsCall) manage(ctx context.Context, target string, arguments []string,
	extra map[string]string, stdin []byte, secret *string) ([]byte, error) {
	deadline, cancel := context.WithTimeout(ctx, call.limit)
	defer cancel()
	command := exec.CommandContext(deadline, "bash",
		append([]string{filepath.Join(call.root, manageScript), target}, arguments...)...)
	command.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	command.Cancel = func() error { return syscall.Kill(-command.Process.Pid, syscall.SIGKILL) }
	command.WaitDelay = 2 * time.Second
	command.Dir = call.root
	environment := []string{}
	for _, entry := range os.Environ() {
		name := entry[:strings.IndexByte(entry+"=", '=')]
		if name != "VM" && name != "ALIAS" && name != "GIT_TOKEN_FD" {
			environment = append(environment, entry)
		}
	}
	environment = append(environment, "VM="+call.vm)
	for key, value := range extra {
		environment = append(environment, key+"="+value)
	}
	if secret != nil {
		reader, writer, err := os.Pipe()
		if err != nil {
			return nil, err
		}
		defer reader.Close()
		_, err = writer.WriteString(*secret + "\n")
		writer.Close()
		if err != nil {
			return nil, err
		}
		command.ExtraFiles = []*os.File{reader}
		environment = append(environment, "GIT_TOKEN_FD=3")
	}
	command.Env = environment
	command.Stdin = bytes.NewReader(stdin)
	var output, failure bytes.Buffer
	command.Stdout = &output
	command.Stderr = &failure
	err := command.Run()
	if err == nil {
		return output.Bytes(), nil
	}
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if deadline.Err() != nil {
		return nil, errors.New("каталог Git-проектов не ответил в отведённый срок")
	}
	if reason := clean(lastLine(failure.Bytes())); reason != "" {
		return nil, errors.New(reason)
	}
	return nil, errors.New("каталог Git-проектов отказал")
}

func (call gitProjectsCall) replace(ctx context.Context, alias, before, after string) error {
	body, err := json.Marshal(map[string]string{"from": before, "to": after})
	if err != nil {
		return err
	}
	defer clear(body)
	_, err = call.manage(ctx, "vm-git-projects", []string{"rules", alias, "replace"}, nil, body, nil)
	return err
}

func (call gitProjectsCall) list(ctx context.Context) (gitProjectList, error) {
	data, err := call.manage(ctx, "vm-git-projects", []string{"list"}, nil, nil, nil)
	if err != nil {
		return gitProjectList{}, err
	}
	return parseGitProjects(data)
}

func (call gitProjectsCall) add(ctx context.Context, request gitProjectRequest, token string) error {
	body, err := json.Marshal(request)
	if err != nil {
		return err
	}
	var secret *string
	if token != "" {
		secret = &token
	}
	_, err = call.manage(ctx, "vm-git-projects", []string{"add"}, nil, body, secret)
	return err
}

// update меняет поля проекта. Новый токен нужен только при смене
// провайдера, сервера или репозитория; nil оставляет прежний.
func (call gitProjectsCall) update(ctx context.Context, alias string, request gitProjectRequest, token *string) error {
	body, err := json.Marshal(request)
	if err != nil {
		return err
	}
	_, err = call.manage(ctx, "vm-git-projects", []string{"update", alias}, nil, body, token)
	return err
}

func (call gitProjectsCall) remove(ctx context.Context, alias string) error {
	_, err := call.manage(ctx, "vm-git-projects", []string{"remove", alias}, nil, nil, nil)
	return err
}

// setCA задаёт доверенный CA проекта (PEM) или, при пустом pem, возвращает
// системный набор. Смена доверия снимает проект с выдачи до синхронизации.
func (call gitProjectsCall) setCA(ctx context.Context, alias string, pem []byte) error {
	action := "set"
	if len(pem) == 0 {
		action = "clear"
	}
	_, err := call.manage(ctx, "vm-git-projects", []string{"ca", alias, action}, nil, pem, nil)
	return err
}

// sync синхронизирует один проект или, при пустом alias, все.
func (call gitProjectsCall) sync(ctx context.Context, alias string) ([]byte, error) {
	extra := map[string]string{}
	if alias != "" {
		extra["ALIAS"] = alias
	}
	return call.manage(ctx, "vm-git-projects-sync", nil, extra, nil, nil)
}
