package dialog

import (
	"errors"
	"sort"
	"strings"
)

const (
	Split   = "Разделить работу"
	Compare = "Сравнить решения"
	Review  = "Код и ревью"
)

type Brief struct {
	Index                                                    int
	Project, Branch, Part, Profile, Generation, Access, Turn string
}

type Plan struct {
	Mode, Goal, Tests, Base string
	Briefs                  []Brief
	Snapshot, ReviewTurn    string
}

type Solution struct {
	Base, Profile, Generation, Revision, Branch, Diff string
	Files                                             []string
}

func (p Plan) Check(solutions []Solution) error {
	if len(p.Briefs) < 2 || len(p.Briefs) != len(solutions) || p.Goal == "" || p.Tests == "" || p.Base == "" {
		return errors.New("проверьте участников, задание и тесты")
	}
	if p.Mode != Compare && p.Mode != Split && (p.Mode != Review || len(p.Briefs) != 2) {
		return errors.New("неизвестный сценарий")
	}
	seen := map[int]bool{}
	for i, b := range p.Briefs {
		s := solutions[i]
		if seen[b.Index] || b.Index < 0 || b.Access == "" || s.Base != p.Base || s.Profile != b.Profile || s.Generation != b.Generation {
			return errors.New("проверьте участников, общую базу и доступ")
		}
		if s.Revision != "" && (s.Branch != b.Branch || s.Diff == "" || len(s.Files) == 0) {
			return errors.New("проверяемый дифф не соответствует выбранной ветке")
		}
		if p.Mode == Split && strings.TrimSpace(b.Part) == "" {
			return errors.New("укажите границы работы каждого участника")
		}
		seen[b.Index] = true
	}
	return nil
}

func (p Plan) Instructions(i int) string {
	b := p.Briefs[i]
	rows := []string{p.Goal, "Проверки для всех: " + p.Tests, "Сообщи, какие проверки прошли, какие упали и что не запускалось."}
	if p.Mode == Split {
		rows = append(rows, "Твоя часть: "+b.Part)
	}
	if b.Project != "" {
		rows = append(rows, "Проект "+b.Project+". Работай от main в отдельной ветке "+b.Branch+". Передай коммиты на проверку через git push origin HEAD:"+b.Branch+". Ожидай решения владельца.")
	}
	return strings.Join(rows, "\n")
}

func Overlap(solutions []Solution) []string {
	seen := map[string]int{}
	conflicts := map[string]bool{}
	for i, s := range solutions {
		for _, file := range s.Files {
			if other, ok := seen[file]; ok && other != i {
				conflicts[file] = true
			}
			seen[file] = i
		}
	}
	var files []string
	for path := range conflicts {
		files = append(files, path)
	}
	sort.Strings(files)
	return files
}

func (room *Room) Answer(i int, turn string) (string, error) {
	for _, e := range room.Entries {
		if e.Member == i && e.Turn == turn && e.State == "done" && e.Text != "" {
			return e.Text, nil
		}
	}
	return "", errors.New("ответ ещё не получен. Проверьте ленту")
}

func (room *Room) Assign(p Plan, solutions []Solution) ([]int, error) {
	if err := p.Check(solutions); err != nil {
		return nil, err
	}
	var recipients []int
	jobs := map[int]string{}
	for j, b := range p.Briefs {
		if b.Index >= len(room.Members) || room.Members[b.Index].Pending != nil {
			return nil, errors.New("участник недоступен или занят")
		}
		if j > 0 && p.Mode == Review {
			continue
		}
		recipients = append(recipients, b.Index)
		jobs[b.Index] = p.Instructions(j)
	}
	if err := room.prepare(recipients, jobs, p.Briefs[0].Access); err != nil {
		return nil, err
	}
	for j, i := range recipients {
		pending := room.Members[i].Pending
		pending.Scope = p.Briefs[j].Access
		pending.Planned = true
		p.Briefs[j].Turn = pending.Turn
	}
	room.Plan = &p
	return recipients, nil
}
