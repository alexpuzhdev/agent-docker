package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestTrackerSummary(t *testing.T) {
	root, vm, info := dialogFixture(t)
	write := func(name, body string) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(root, name), []byte(body), 0700); err != nil {
			t.Fatal(err)
		}
	}
	write("v2/manage.sh", `set -eu
case "$1" in
vm-chat-git)
echo '{"dedicated":true,"projects":[{"assigned":"repo-01","repository":"org/one","served":true,"active":true,"refs":{"dev":"work-01"}},{"assigned":"repo-02","repository":"org/two","served":true,"active":true,"refs":{"dev":"work-02"}}]}'
;;
vm-chat-review)
case "$3/$4/$5" in
repo-01/work-01/7|repo-02/work-02/8) ;;
*) exit 1;;
esac
n=1
if [[ -f changed && $3 = repo-02 ]];then n=2;fi
printf '{"revision":"%064d","state":"open","checks":["success"],"entries":[{"text":"внутреннее замечание"},{"closed":true},{"outdated":true}]}\n' "$n"
;;
*) exit 2;;
esac`)
	write("python3", `#!/bin/bash
set -eu
test "$5" = v2.host.tracker_comment
cat >> trace
echo >> trace
case "$6" in
preview) printf '{"revision":"%064d","title":"Карточка","text":"Проверенный текст"}\n' 5;;
publish) echo '{"confirmed":true}';;
*) exit 1;;
esac`)
	chat := inlineDialog{root: root, guest: vm.Name, dialogDraft: dialogDraft{vm.Dir, info, firstAudit}, record: dialogRecord{Card: cardLink{"task-a", strings.Repeat("a", 64)}}}
	out := &lockedBuffer{}
	down := "\x1b[B"
	open := func(presses ...string) error {
		typeMenu(t, append([]string{down, down, "\r"}, presses...)...)
		return chat.link(newKeyFeed(byteKeys), streams{output: out})
	}
	if err := open("\r", "результат", "\r", down, "\r", "\r", "7", "\r", down, "\r", down, "\r", "8", "\r", "\x1b"); err != errCanceled {
		t.Fatal(err, out.String())
	}
	if err := open("\r", " /home/private", "\r"); err == nil || !strings.Contains(err.Error(), "проверьте итог") {
		t.Fatal(err)
	}
	send := func(confirm ...string) error { return open(append([]string{down, down, "\r"}, confirm...)...) }
	if err := send("\x1b"); err != errCanceled || !strings.Contains(out.String(), "Проверенный текст") {
		t.Fatal(err, out.String())
	}
	if err := send("y", "\r"); err != nil || chat.notice != "Сводка отправлена в Kaiten" {
		t.Fatal(err, chat.notice)
	}
	write("changed", "")
	if err := send("y", "\r"); err == nil || !strings.Contains(err.Error(), "repo-02") {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(root, "trace"))
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(data)), "\n")
	if len(lines) != 3 || !strings.Contains(lines[2], strings.Repeat("0", 63)+"5") {
		t.Fatal(lines)
	}
	for _, line := range lines {
		if !strings.Contains(line, "результат") || !strings.Contains(line, "repo-01 · work-01") || !strings.Contains(line, "repo-02 · work-02") || strings.Count(line, "открыто 1, закрыто 1, устарело 1") != 2 || strings.Contains(line, "замечание") || strings.Contains(line, "private") {
			t.Fatal(line)
		}
	}
}
