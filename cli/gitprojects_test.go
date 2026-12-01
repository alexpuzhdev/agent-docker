package main

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const gitProjectsFixture = `{"limit": 16, "projects": [
 {"alias": "frontend", "provider": "github", "origin": "https://github.com", "repository": "owner/web-ui",
  "write": false, "writeBranch": "", "readBranches": {}, "guestUrl": "http://git.agent-docker.test/frontend.git",
  "state": "ok", "served": true, "writeOpen": false, "lastSuccess": "2026-12-01T10:00:00Z",
  "lastAttempt": "2026-12-01T10:00:00Z", "reason": null, "ca": true, "syncRequired": false},
 {"alias": "backend", "provider": "gitlab", "origin": "https://gitlab.example.invalid", "repository": "group/core-api",
  "write": true, "writeBranch": "agent/pilot", "readBranches": {}, "guestUrl": "http://git.agent-docker.test/backend.git",
  "state": "stale", "served": true, "writeOpen": false, "lastSuccess": "2026-12-01T09:00:00Z",
  "lastAttempt": "2026-12-01T10:00:00Z", "reason": "timeout", "ca": false, "syncRequired": false}]}`

// Список показывает состояние, причину, доступ гостя и время последней
// проверенной копии; запись при stale закрыта.
func TestGitProjectLinesShowStateAndAccess(t *testing.T) {
	list, err := parseGitProjects([]byte(gitProjectsFixture))
	if err != nil {
		t.Fatal(err)
	}
	text := strings.Join(gitProjectLines(list), "\n")
	for _, expected := range []string{
		"Проектов: 2 из 16",
		"frontend — синхронизирован",
		"GitHub: owner/web-ui",
		"TLS: доверенный CA проекта",
		"backend — upstream недоступен, выдаётся последняя копия только для чтения",
		"GitLab https://gitlab.example.invalid: group/core-api",
		"гостю: только чтение, http://git.agent-docker.test/backend.git",
		"причина: тайм-аут",
		"последняя проверенная копия: 2026-12-01T09:00:00Z",
	} {
		if !strings.Contains(text, expected) {
			t.Errorf("нет строки %q в\n%s", expected, text)
		}
	}
}

func TestParseGitProjectsRejectsUnknownAnswers(t *testing.T) {
	for _, broken := range []string{
		`{`, `{"limit": 0, "projects": []}`,
		`{"limit": 16, "projects": [{"alias": "../x", "state": "ok"}]}`,
		`{"limit": 16, "projects": [{"alias": "p1", "state": "maybe"}]}`,
	} {
		if _, err := parseGitProjects([]byte(broken)); err == nil {
			t.Errorf("ответ %s должен быть отклонён", broken)
		}
	}
}

// Токен уходит цели через дескриптор 3, а не через аргументы, окружение
// или stdin; запрос приходит в stdin.
func TestGitProjectsCallPassesTokenOnlyByDescriptor(t *testing.T) {
	root := t.TempDir()
	script := filepath.Join(root, manageScript)
	if err := os.MkdirAll(filepath.Dir(script), 0o755); err != nil {
		t.Fatal(err)
	}
	report := filepath.Join(root, "report")
	body := `#!/bin/bash
{ printf 'args=%s\n' "$*"; printf 'vm=%s fd=%s\n' "$VM" "$GIT_TOKEN_FD"; IFS= read -r token <&3; printf 'token=%s\n' "$token"
  printf 'stdin=%s\n' "$(cat)"; env | grep -c secret-token || true; } > "` + report + `"
`
	if err := os.WriteFile(script, []byte(body), 0o755); err != nil {
		t.Fatal(err)
	}
	call := gitProjectsCall{root: root, vm: "vm-05", limit: 10 * time.Second}
	write := false
	err := call.add(context.Background(), gitProjectRequest{Alias: "frontend", Provider: "github",
		Repository: "owner/web-ui", Write: &write}, "secret-token-0101")
	if err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(report)
	if err != nil {
		t.Fatal(err)
	}
	text := string(data)
	for _, expected := range []string{"args=vm-git-projects add\n", "vm=vm-05 fd=3\n", "token=secret-token-0101\n",
		`"alias":"frontend"`, "\n0\n"} {
		if !strings.Contains(text, expected) {
			t.Errorf("нет %q в\n%s", expected, text)
		}
	}
	if strings.Contains(strings.SplitN(text, "token=", 2)[0], "secret") {
		t.Errorf("токен попал в аргументы или окружение:\n%s", text)
	}
}

// Отказ цели возвращается последней строкой stderr без управляющих символов.
func TestGitProjectsCallReportsRefusal(t *testing.T) {
	root := t.TempDir()
	script := filepath.Join(root, manageScript)
	if err := os.MkdirAll(filepath.Dir(script), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(script, []byte("#!/bin/bash\nprintf 'Алиас p1 уже занят.\\033[31m\\n' >&2\nexit 1\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	err := gitProjectsCall{root: root, vm: "vm-05", limit: 10 * time.Second}.remove(context.Background(), "p1")
	if err == nil || strings.ContainsRune(err.Error(), '\033') || !strings.Contains(err.Error(), "уже занят") {
		t.Fatalf("ожидался понятный отказ, получено %v", err)
	}
}
