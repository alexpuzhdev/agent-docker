package main

import (
	"bufio"
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestTaskSubmitCLI(t *testing.T) {
	for _, tool := range []string{"python3", "tmux"} {
		if _, err := exec.LookPath(tool); err != nil {
			t.Skip("нужен " + tool)
		}
	}
	repository, _ := filepath.Abs("..")
	root, _ := orchestratorRoot(t)
	if err := os.Symlink(filepath.Join(repository, "v2"), filepath.Join(root, "v2")); err != nil {
		t.Fatal(err)
	}
	stand := filepath.Join(t.TempDir(), "stand")
	t.Setenv("ATRICE_TASKD_STAND_ROOT", stand)
	bridge, err := startTaskBridge(root)
	if err != nil {
		t.Fatal(err)
	}
	reply, err := bridge.request(context.Background(), "grant", map[string]any{"vm": "vm-05", "project": "atrice", "folder": filepath.Join(stand, "home", "atrice")})
	bridge.close()
	if err != nil || reply["ok"] != true {
		t.Fatalf("grant %v %v", reply, err)
	}
	run := func(key, input string, code int, want string) string {
		t.Helper()
		var output strings.Builder
		console := streams{input: bufio.NewReader(strings.NewReader(input)), output: &output, errors: &output}
		exit := execute([]string{"--root", root, "task", "submit", "vm-05", "--project", "atrice", "--label", "проверка", "--request-id", key, "--deadline-minutes", "5"}, console)
		if exit != code || !strings.Contains(output.String(), want) {
			t.Fatalf("код %d, ожидали %d и %q, получили %s", exit, code, want, output.String())
		}
		return output.String()
	}
	const instruction = "Ответь Готов к работе\n"
	run("cli-decline", instruction, 1, "rejected")
	first := run("cli-approve", instruction+"y\n", 0, "completed")
	if !strings.Contains(first, "Запустить задачу?") || !strings.Contains(first, "outcome done") {
		t.Fatal(first)
	}
	again := run("cli-approve", instruction, 0, "completed")
	if strings.Contains(again, "Запустить задачу?") {
		t.Fatal(again)
	}
	run("cli-approve", "Другое поручение\ny\n", 1, "request-conflict")
	deliveries, _ := filepath.Glob(filepath.Join(stand, "spool", "tsk_*", "delivered.json"))
	if len(deliveries) != 1 {
		t.Fatalf("доставок %d", len(deliveries))
	}
}
