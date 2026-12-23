package main

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"
)

type worker struct {
	Name     string
	Target   taskGrant
	Role     string
	Parallel bool
}

const (
	workRole   = "Работа"
	reviewRole = "Ревью"
	reviseRole = "Работа и доработка"
)

func (w worker) description() string {
	mode := "отдельно"
	if w.Parallel {
		mode = "можно параллельно"
	}
	return fmt.Sprintf("%s / %s / %s / %s / %s / %s", w.Name, w.Target.VM, w.Target.Project, w.Role, mode, w.Target.Folder)
}

type teamJob struct {
	Worker worker
	Task   string
}

type teamState struct {
	Members []worker
	Jobs    []teamJob
	Plans   []scenario
	Active  *scenarioRun
}

type team struct {
	teamUI
	disk   orchestratorStore
	bridge taskTools
	state  teamState
}

func (t *team) load() error {
	data, err := readRegular(filepath.Join(t.disk.dir, "team.json"), 1<<20, true)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	var state teamState
	if len(data) >= 1<<20 || json.Unmarshal(data, &state) != nil {
		return errors.New("повреждены настройки команды")
	}
	t.state = state
	return nil
}

func (t *team) save(next teamState) error {
	data, err := json.Marshal(next)
	if err != nil {
		return err
	}
	if len(data) >= 1<<20 {
		return errors.New("слишком большой список команды")
	}
	name, err := t.disk.writeTemporary(".team-*", data)
	if err != nil {
		return err
	}
	defer os.Remove(name)
	if err = t.disk.rename(name, filepath.Join(t.disk.dir, "team.json")); err != nil {
		return err
	}
	syncDir(t.disk.dir)
	t.state = next
	return nil
}

func (ui teamUI) withTeam(action int) error {
	if err := ui.store.ensureDir(); err != nil {
		return err
	}
	t := team{teamUI: ui, disk: ui.store.child("team")}
	unlock, err := t.disk.lock()
	if err != nil {
		return err
	}
	defer unlock()
	if err = t.load(); err != nil {
		return err
	}
	bridge, err := startTaskBridge(ui.root)
	if err != nil {
		return err
	}
	defer bridge.close()
	t.bridge = bridge
	switch action {
	case 1:
		return t.members()
	case 2:
		return t.delegate()
	case 3:
		return t.history()
	case 4:
		return t.scenarios()
	}
	return errors.New("неизвестное действие команды")
}

func (t *team) request(ctx context.Context, op string, fields map[string]any) (map[string]any, error) {
	reply, err := t.bridge.request(ctx, op, fields)
	if err != nil {
		return nil, err
	}
	if reply["ok"] != true {
		return nil, errors.New(toolSummary(op, reply))
	}
	if op == "call" {
		result, _ := reply["result"].(map[string]any)
		if result["ok"] != true {
			return nil, errors.New(toolSummary(text(fields, "name"), result))
		}
	}
	return reply, nil
}

func (t *team) grants() ([]taskGrant, error) {
	reply, err := t.request(context.Background(), "grants", nil)
	if err != nil {
		return nil, err
	}
	grants := decodeGrants(reply["grants"])
	if len(grants) == 0 {
		return nil, errors.New("разрешите проект в /orchestrator, Проекты в ВМ")
	}
	return grants, nil
}

func (t *team) members() error {
	options := []string{"Добавить исполнителя"}
	for _, w := range t.state.Members {
		options = append(options, w.description())
	}
	index, err := t.pick("Исполнители и права назначения", options)
	if err != nil {
		return err
	}
	next := t.state
	next.Members = slices.Clone(next.Members)
	var w worker
	if index > 0 {
		w = next.Members[index-1]
		action, err := t.pick(w.Name, []string{"Изменить проект или права", "Убрать из команды"})
		if err != nil {
			return err
		}
		if action == 1 {
			if err = t.confirm("Убрать из команды?", []string{w.description(), "Уже начатая работа продолжится."}); err != nil {
				return err
			}
			next.Members = slices.Delete(next.Members, index-1, index)
			return t.save(next)
		}
	} else {
		w.Name, err = t.input("Исполнитель", "Уникальное имя, латиница и цифры", "")
		if err != nil {
			return err
		}
		if !teamName.MatchString(w.Name) {
			return invalidTeamName
		}
		for _, other := range next.Members {
			if other.Name == w.Name {
				return errors.New("имя уже занято")
			}
		}
	}
	grants, err := t.grants()
	if err != nil {
		return err
	}
	var projects []string
	for _, g := range grants {
		projects = append(projects, g.VM+" / "+g.Project+" / "+g.Folder)
	}
	target, err := t.pick("Разрешённый проект", projects)
	if err != nil {
		return err
	}
	w.Target = grants[target]
	roles := []string{workRole, reviewRole, reviseRole}
	role, err := t.pick("Допустимые поручения", roles)
	if err != nil {
		return err
	}
	w.Role = roles[role]
	parallel, err := t.pick("Групповой запуск", []string{"Только отдельно", "Разрешить параллельно"})
	if err != nil {
		return err
	}
	w.Parallel = parallel == 1
	if err = t.confirm("Сохранить исполнителя?", []string{w.description(), "Ограничения действуют в меню команды. Права пользователя ВМ остаются прежними."}); err != nil {
		return err
	}
	if index == 0 {
		next.Members = append(next.Members, w)
	} else {
		next.Members[index-1] = w
	}
	return t.save(next)
}

type assignment struct {
	Worker       worker
	Instructions string
	Revision     string
}

func (t *team) check(a assignment) error {
	w := a.Worker
	if !slices.Contains(t.state.Members, w) || !teamName.MatchString(w.Name) || !slices.Contains([]string{workRole, reviseRole, reviewRole}, w.Role) {
		return errors.New("исполнитель или его права изменились")
	}
	if a.Revision != "" && (!isTask(a.Revision) || w.Role != reviseRole) {
		return errors.New("доработка запрещена")
	}
	grants, err := t.grants()
	if err != nil {
		return err
	}
	if !slices.Contains(grants, w.Target) {
		return errors.New("изменился доступ к проекту, проверьте исполнителя " + w.Name)
	}
	return nil
}

func (t *team) register(a assignment, id string) (map[string]any, error) {
	if len(id) < 12 {
		return nil, errors.New("слишком короткий ключ поручения")
	}
	if err := t.check(a); err != nil {
		return nil, err
	}
	w := a.Worker
	args := map[string]any{"instructions": a.Instructions, "request_id": id, "deadline_minutes": 30}
	if a.Revision == "" {
		args["vm"], args["project"], args["label"] = w.Target.VM, w.Target.Project, w.Name+"-"+id[len(id)-12:]
	} else {
		args["revision_of"] = a.Revision
	}
	reply, err := t.request(context.Background(), "call", map[string]any{"name": "start_task", "arguments": args})
	if err != nil {
		return nil, err
	}
	result, _ := reply["result"].(map[string]any)
	card, _ := reply["ui"].(map[string]any)
	taskID := text(result, "task_id")
	if !isTask(taskID) || card["task_id"] != taskID || card["vm"] != w.Target.VM || card["project"] != w.Target.Project ||
		card["folder"] != w.Target.Folder || card["instructions"] != a.Instructions || text(card, "revision_of") != a.Revision ||
		card["state"] != result["state"] || (a.Revision == "" && card["label"] != args["label"]) {
		if isTask(taskID) && result["state"] == "awaiting_approval" {
			t.request(context.Background(), "reject", map[string]any{"task_id": taskID})
		}
		return nil, errors.New("карточка задачи не совпала с назначением")
	}
	return card, nil
}

func (t *team) dispatch(a assignment, id string) (teamJob, error) {
	return t.startStage(a, id, nil)
}

func (t *team) startStage(a assignment, id string, run *scenarioRun) (teamJob, error) {
	card, err := t.register(a, id)
	if err != nil {
		return teamJob{}, err
	}
	job := teamJob{a.Worker, text(card, "task_id")}
	ref := map[string]any{"task_id": job.Task}
	pending := card["state"] == "awaiting_approval"
	if !slices.Contains(t.state.Jobs, job) || run != nil {
		next := t.state
		if !slices.Contains(next.Jobs, job) {
			next.Jobs = append([]teamJob{job}, next.Jobs[:min(len(next.Jobs), 99)]...)
		}
		if run != nil {
			next.Active = run.record(job)
		}
		if err = t.save(next); err != nil {
			if pending {
				t.request(context.Background(), "reject", ref)
			}
			return teamJob{}, err
		}
	}
	if !pending {
		return job, nil
	}
	rows := fullCard(card)
	if run != nil && run.Work == "" {
		rows = append(rows, run.Plan.summary(a.Instructions)...)
	}
	if run == nil || !run.automatic(a) {
		err = t.confirm("Запустить? "+a.Worker.Name, rows)
	}
	if err == nil {
		err = t.check(a)
	}
	if err == nil && run != nil && run.Work == "" && !run.Plan.Checkpoint {
		next := t.state
		confirmed := *next.Active
		confirmed.Consent = confirmed.reviewConsent(reviewPrompt(a.Instructions))
		next.Active = &confirmed
		err = t.save(next)
	}
	if err != nil {
		if _, rejectErr := t.request(context.Background(), "reject", ref); rejectErr != nil {
			return job, rejectErr
		}
		return job, err
	}
	_, err = t.request(context.Background(), "approve", ref)
	return job, err
}

func newTeamID() (string, error) {
	var nonce [16]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return "", err
	}
	return fmt.Sprintf("team-%x", nonce), nil
}

func (t *team) delegate() error {
	var batch []assignment
	for {
		var options []string
		var available []worker
		for _, w := range t.state.Members {
			if len(batch) > 0 && (!w.Parallel || slices.ContainsFunc(batch, func(a assignment) bool { return a.Worker.Name == w.Name })) {
				continue
			}
			available = append(available, w)
			options = append(options, w.description())
		}
		if len(batch) > 0 {
			options = append(options, "Перейти к подтверждениям")
		}
		if len(options) == 0 {
			return errors.New("добавьте исполнителя в команду")
		}
		i, err := t.pick("Кому поручить? Отдельная сессия на каждого", options)
		if err != nil {
			return err
		}
		if i == len(available) {
			break
		}
		w := available[i]
		task, err := t.input(w.Name+" / "+w.Role, "Поручение одной строкой. Разделяйте файлы между исполнителями.", "")
		if err != nil {
			return err
		}
		if task == "" {
			return errors.New("пустое поручение")
		}
		if w.Role == reviewRole {
			task = "Проведи ревью без правок. Запиши замечания в findings. " + task
		}
		batch = append(batch, assignment{Worker: w, Instructions: task})
		if !w.Parallel {
			break
		}
	}
	return t.launch(batch)
}

func (t *team) launch(batch []assignment) error {
	for _, a := range batch {
		if len(batch) > 1 && !a.Worker.Parallel {
			return errors.New("исполнитель допускает только отдельный запуск")
		}
		if err := t.check(a); err != nil {
			return err
		}
	}
	var jobs []teamJob
	var issue error
	for _, a := range batch {
		id, err := newTeamID()
		if err != nil {
			return err
		}
		job, err := t.dispatch(a, id)
		if err != nil {
			issue = err
			break
		}
		jobs = append(jobs, job)
	}
	if len(jobs) > 0 {
		if err := t.watch(jobs); err != nil {
			return err
		}
	}
	return issue
}

func (t *team) wait(ctx context.Context, jobs []teamJob) ([]map[string]any, error) {
	states := make([]map[string]any, len(jobs))
	for {
		done := true
		for i, job := range jobs {
			if states[i]["final"] == true {
				continue
			}
			status, err := t.request(ctx, "status", map[string]any{"task_id": job.Task})
			if err != nil {
				return nil, err
			}
			states[i] = status
			if status["final"] != true && status["state"] != "needs_attention" &&
				status["state"] != "awaiting_approval" && text(status, "attention") == "" {
				done = false
			}
		}
		if done {
			return states, nil
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(taskWatchInterval):
		}
	}
}

func (t *team) watch(jobs []teamJob) error {
	states, err := t.waitScreen(jobs)
	if err != nil {
		return err
	}
	var lines []string
	for _, status := range states {
		lines = append(lines, displayText(statusCard(status, true))...)
	}
	return t.pages("Результаты поручений", lines, false)
}

func (t *team) waitScreen(jobs []teamJob) ([]map[string]any, error) {
	var lines []string
	for _, job := range jobs {
		lines = append(lines, job.Worker.Name+" / "+job.Task)
	}
	var states []map[string]any
	err := runActivity(t.feed, t.console.output, func(line string) string {
		return strings.Join(lines, "\r\n") + "\r\n" + line + "\r\nEsc выйти из ожидания и сохранить этап."
	}, true, []string{"Ожидание отчётов"}, func(ctx context.Context) error {
		var err error
		states, err = t.wait(ctx, jobs)
		return err
	})
	return states, err
}

func (t *team) history() error {
	var labels []string
	for _, job := range t.state.Jobs {
		labels = append(labels, job.Worker.Name+" / "+job.Worker.Target.Project+" / "+job.Task)
	}
	i, err := t.pick("Последние поручения", labels)
	if err != nil {
		return err
	}
	job := t.state.Jobs[i]
	ref := map[string]any{"task_id": job.Task}
	status, err := t.request(context.Background(), "status", ref)
	if err != nil {
		return err
	}
	if status["final"] == true {
		return t.pages("Результат", displayText(statusCard(status, true)), false)
	}
	action, err := t.pick(taskStateWord(text(status, "state")), []string{"Дождаться отчёта", "Отменить поручение"})
	if err != nil {
		return err
	}
	if action == 0 {
		return t.watch([]teamJob{job})
	}
	if err = t.confirm("Отменить поручение?", []string{labels[i]}); err != nil {
		return err
	}
	_, err = t.request(context.Background(), "cancel", ref)
	return err
}
