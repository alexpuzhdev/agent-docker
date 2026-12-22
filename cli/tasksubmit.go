package main

import (
	"context"
	"crypto/rand"
	"errors"
	"flag"
	"fmt"
	"strings"
	"time"
)

func parseSubmission(args []string) (action, error) {
	if len(args) == 0 || args[0] != "submit" {
		return action{}, errors.New("укажите task submit VM --project ИМЯ --label МЕТКА")
	}
	flags := newFlags("task submit")
	project := flags.String("project", "", "")
	label := flags.String("label", "", "")
	instructions := flags.String("instructions", "", "")
	requestID := flags.String("request-id", "", "")
	deadline := flags.Int("deadline-minutes", 0, "")
	rest, err := parse(flags, args[1:])
	if err != nil {
		return action{}, err
	}
	vm, err := takeVM("task submit", rest)
	if err != nil {
		return action{}, err
	}
	if *project == "" || *label == "" {
		return action{}, errors.New("для task submit нужны --project и --label")
	}
	fields := map[string]any{"vm": vm, "project": *project, "label": *label, "instructions": *instructions, "request_id": *requestID}
	flags.Visit(func(f *flag.Flag) {
		if f.Name == "deadline-minutes" {
			fields["deadline_minutes"] = *deadline
		}
	})
	return action{kind: kindSubmit, vm: vm, submission: fields}, nil
}

func runSubmission(root string, args map[string]any, console streams) int {
	if args["instructions"] == "" {
		fmt.Fprint(console.output, "Поручение одной строкой: ")
		line, err := console.input.ReadString('\n')
		if err != nil || strings.TrimSpace(line) == "" {
			fmt.Fprintln(console.errors, "Поручение не введено")
			return 2
		}
		args["instructions"] = strings.TrimSpace(line)
	}
	if args["request_id"] == "" {
		var id [16]byte
		rand.Read(id[:])
		args["request_id"] = fmt.Sprintf("cli-%x", id)
	}
	fmt.Fprintln(console.output, "request_id", text(args, "request_id"))
	bridge, err := startTaskBridge(root)
	if err != nil {
		fmt.Fprintln(console.errors, err)
		return 1
	}
	defer bridge.close()
	ctx := context.Background()
	reply, err := bridge.request(ctx, "call", map[string]any{"name": "submit_task", "arguments": args})
	if err != nil {
		fmt.Fprintln(console.errors, "Исход назначения неизвестен. Повторите с тем же request_id.", err)
		return 1
	}
	result, _ := reply["result"].(map[string]any)
	if result == nil {
		result = reply
	}
	if result["ok"] != true {
		fmt.Fprintln(console.errors, toolSummary("submit_task", result))
		if result["error"] == "forbidden" {
			fmt.Fprintln(console.errors, "Проверьте доступ к проекту в /orchestrator.")
		}
		return 1
	}
	id := text(result, "task_id")
	task := map[string]any{"task_id": id}
	if result["state"] == "awaiting_approval" {
		card, _ := reply["ui"].(map[string]any)
		if !isTask(id) || text(card, "task_id") != id || text(card, "instructions") == "" {
			fmt.Fprintln(console.errors, "Не получена карточка задачи", id)
			return 1
		}
		fmt.Fprintln(console.output, strings.Join(fullCard(card), "\n"))
		fmt.Fprint(console.output, "Запустить задачу? [y/n] ")
		answer, readErr := console.input.ReadString('\n')
		op := "reject"
		if readErr == nil && strings.TrimSpace(answer) == "y" {
			op = "approve"
		}
		decision, err := bridge.request(ctx, op, task)
		if err != nil {
			fmt.Fprintln(console.errors, "Решение не подтверждено сервисом", id, err)
			return 1
		}
		if decision["ok"] != true {
			fmt.Fprintln(console.errors, toolSummary(op, decision))
			return 1
		}
	}
	previous := ""
	for {
		status, err := bridge.request(ctx, "status", task)
		if err != nil {
			fmt.Fprintln(console.errors, "Не удалось получить состояние задачи", id, err)
			return 1
		}
		if status["ok"] != true {
			fmt.Fprintln(console.errors, toolSummary("status", status))
			return 1
		}
		state := text(status, "state")
		done := status["final"] == true || state == "needs_attention"
		if done || previous != state {
			fmt.Fprintln(console.output, statusCard(status, done))
		}
		if done {
			if state == "completed" {
				return 0
			}
			return 1
		}
		previous = state
		time.Sleep(taskWatchInterval)
	}
}
