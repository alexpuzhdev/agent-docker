package main

import (
	"context"
	"errors"
	"os"
	"strings"
	"testing"
)

func TestScenarioMenuReviewAndRevision(t *testing.T) {
	group, out, _ := standTeam(t)
	addTestTeam(t, group)
	e, d := "\r", "\x1b[B"
	typeInput(t, e, "pipeline", e, e, e, e, d, e, d, d, d, e, "y", e)
	if err := group.scenarios(); err != nil {
		t.Fatal(err, tail(out.String()))
	}
	group.state = teamState{}
	if err := group.load(); err != nil || len(group.state.Plans) != 1 || group.state.Plans[0].ReturnAt != "medium" || group.state.Plans[0].Checkpoint {
		t.Fatal(err, group.state)
	}
	typeInput(t, e, "bad/name", e)
	if !errors.Is(group.scenarios(), invalidTeamName) {
		t.Fatal("не отклонено недопустимое имя")
	}
	if err := group.load(); err != nil || len(group.state.Plans) != 1 {
		t.Fatal(err)
	}
	typeInput(t, d, e, d, e, "Проверить сборку", e, "y", e, e, "y", e, e)
	if err := group.scenarios(); err != nil {
		t.Fatal(err, tail(out.String()))
	}
	jobs := group.state.Jobs
	if group.state.Active != nil || len(jobs) != 3 || !strings.Contains(out.String(), "Доработка выполнена") {
		t.Fatal(jobs, tail(out.String()))
	}
	cards := []map[string]any{}
	for _, job := range jobs {
		card, err := group.request(context.Background(), "describe", map[string]any{"task_id": job.Task})
		if err != nil {
			t.Fatal(err)
		}
		cards = append(cards, card)
	}
	if cards[0]["revision_of"] != jobs[2].Task || cards[0]["session_id"] != cards[2]["session_id"] || cards[1]["session_id"] == cards[2]["session_id"] || !strings.Contains(text(cards[0], "instructions"), "Замечание стенда") {
		t.Fatal(cards)
	}
	if cards[1]["instructions"] != reviewPrompt("Проверить сборку") {
		t.Fatal(cards[1])
	}
}

func TestScenarioCheckpointResume(t *testing.T) {
	group, out, _ := standTeam(t)
	addTestTeam(t, group)
	p := scenario{"pause", group.state.Members[0], group.state.Members[1], true, true, "high"}
	run := &scenarioRun{Plan: p, Key: "team-0000011111"}
	typeInput(t, "y", "\r", "\x1b")
	if _, err := group.startStage(assignment{Worker: p.Author, Instructions: "Задание"}, run.Key+"-work", run); err != nil {
		t.Fatal(err)
	}
	if err := group.advance(); !errors.Is(err, errCanceled) {
		t.Fatal(err, tail(out.String()))
	}
	group.state = teamState{}
	if err := group.load(); err != nil || group.state.Active == nil || len(group.state.Jobs) != 1 {
		t.Fatal(err, group.state)
	}
	typeInput(t, "\r", "\r", "y", "\r", "\r")
	if err := group.scenarios(); err != nil {
		t.Fatal(err, tail(out.String()))
	}
	if group.state.Active != nil || len(group.state.Jobs) != 2 || !strings.Contains(out.String(), "Ревью завершено") {
		t.Fatal(tail(out.String()))
	}
}

func TestScenarioStoppedOnFailure(t *testing.T) {
	group, out, _ := standTeam(t)
	addTestTeam(t, group)
	p := scenario{Name: "stop", Author: group.state.Members[0], Reviewer: group.state.Members[1]}
	run := &scenarioRun{Plan: p, Key: "team-0000011111"}
	typeInput(t, "y", "\r", "\r")
	if _, err := group.startStage(assignment{Worker: p.Author, Instructions: "Тест [stand:bad-report]"}, run.Key+"-work", run); err != nil {
		t.Fatal(err)
	}
	if err := group.advance(); err != nil {
		t.Fatal(err, tail(out.String()))
	}
	if len(group.state.Jobs) != 1 {
		t.Fatal("ревью после невалидного отчёта")
	}
	if !strings.Contains(out.String(), "Сценарий остановлен") && !strings.Contains(out.String(), "Сценарий приостановлен") {
		t.Fatal(tail(out.String()))
	}
}

func TestScenarioRoleAndTarget(t *testing.T) {
	group, _, stand := standTeam(t)
	addTestTeam(t, group)
	valid := scenario{Name: "rights", Author: group.state.Members[0], Reviewer: group.state.Members[1], ReturnAt: "low"}
	if err := group.validatePlan(valid); err != nil {
		t.Fatal(err)
	}
	invalid := valid
	invalid.Reviewer = valid.Author
	if group.validatePlan(invalid) == nil {
		t.Fatal("автор назначен ревьюером")
	}
	invalid = valid
	invalid.ReturnAt = "unknown"
	if group.validatePlan(invalid) == nil {
		t.Fatal("недопустимый порог принят")
	}
	folder := stand + "/home/changed"
	if err := os.Mkdir(folder, 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := group.request(context.Background(), "grant", map[string]any{"vm": "vm-05", "project": "atrice", "folder": folder}); err != nil {
		t.Fatal(err)
	}
	if group.validatePlan(valid) == nil {
		t.Fatal("подмена каталога принята")
	}
}

func TestScenarioChangedReviewNeedsConsent(t *testing.T) {
	group, out, stand := standTeam(t)
	addTestTeam(t, group)
	p := scenario{Name: "review", Author: group.state.Members[0], Reviewer: group.state.Members[1]}
	run := &scenarioRun{Plan: p, Key: "team-0000011111"}
	typeInput(t, "y", "\r")
	if _, err := group.startStage(assignment{Worker: p.Author, Instructions: "Задание"}, run.Key+"-work", run); err != nil {
		t.Fatal(err)
	}
	group.state = teamState{}
	if err := group.load(); err != nil {
		t.Fatal(err)
	}
	group.state.Active.Consent = ""
	typeInput(t, "\x1b")
	if err := group.advance(); err != nil {
		t.Fatal(err, tail(out.String()))
	}
	if len(group.state.Jobs) != 2 || group.state.Active != nil {
		t.Fatal(group.state)
	}
	if _, err := os.Stat(stand + "/spool/" + group.state.Jobs[0].Task + "/assignment.md"); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("ревью доставлено без согласия")
	}
	if !strings.Contains(out.String(), "Запустить? review") {
		t.Fatal(tail(out.String()))
	}
}
