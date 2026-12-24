package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestReviewFixFromChat(t *testing.T) {
	root, vm, info := dialogFixture(t)
	script := `set -eu
case "$1/$2" in
vm-chat-git/list)
echo '{"dedicated":true,"projects":[{"assigned":"repo-01","repository":"org/demo","served":true,"active":true,"refs":{"dev":"work-01","base":"main"}}]}' ;;
vm-chat-git/show)
test "$5" = baseline
printf '{"tips":{"work-01":{"source":"%064d","clean":"%040d"}}}\n' 7 11 ;;
vm-chat-review/*)
test "$3/$4/$5" = repo-01/work-01/7
printf '{"head":"%064d","revision":"%064d","state":"open","entries":[{"text":"True","closed":true},{"text":"включить максимум"},{"text":"принимать ноль"}]}\n' "$HEAD_ID" 9 ;;
*) exit 7;;
esac`
	if err := os.WriteFile(filepath.Join(root, "v2", "manage.sh"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	answer := `[{"index":2,"status":"fixed","test":"100 до False после True","reply":"Исправил максимум"},{"index":3,"status":"disputed","test":"0 недопустим","reply":"Нужна новая спецификация"}]`
	reply, _ := json.Marshal(dialogReply{State: "done", Text: answer})
	bridge := "#!/bin/bash\ncd ..\ncat >>wire\nprintf '%s\\n' '" + string(reply) + "'\n"
	if err := os.WriteFile(filepath.Join(root, "python3"), []byte(bridge), 0700); err != nil {
		t.Fatal(err)
	}
	down := "\x1b[B"
	keys := []string{"/review", "\r", "\r", "7", "\r", "\r", down, down, down, "\r", " ", " ", "y", "\r", "\x1b"}
	t.Setenv("HEAD_ID", "8")
	dialogKeys(t, root, vm, info, firstAudit, true, append(keys[:10:10], "\x1b")...)
	if _, err := os.Stat(filepath.Join(root, "wire")); !os.IsNotExist(err) {
		payload, _ := os.ReadFile(filepath.Join(root, "wire"))
		t.Fatal("устаревшая ветка", string(payload))
	}
	t.Setenv("HEAD_ID", "7")
	got := dialogKeys(t, root, vm, info, firstAudit, true, keys...)
	data, err := os.ReadFile(filepath.Join(root, "wire"))
	if err != nil || strings.Contains(string(data), "True") || !strings.Contains(string(data), "включить максимум") || !strings.Contains(string(data), "принимать ноль") {
		t.Fatal(err, string(data), got)
	}
	got = dialogKeys(t, root, vm, info, firstAudit, true, "/review", "\r", "\r", "7", "\r", "\r", down, down, down, down, "\r", "\r", "\x1b")
	if !strings.Contains(got, "Черновик · Исправил максимум") || !strings.Contains(got, "Пункт 3 · disputed") {
		t.Fatal(got)
	}
}

func TestReviewFixIgnoresUnverifiedDrafts(t *testing.T) {
	b := reviewBinding{Entries: []int{2}}
	for _, text := range []string{`[{"index":1,"test":"t","status":"fixed","reply":"bad"}]`, `[{"index":2,"test":"t","status":"fixed","reply":"TOKEN=value"}]`, "ошибка"} {
		if len(b.drafts(text)) > 0 {
			t.Fatal(text)
		}
	}
}
