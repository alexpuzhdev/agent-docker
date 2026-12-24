package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestReviewExternalActions(t *testing.T) {
	root, vm, info := dialogFixture(t)
	script := `set -eu
test "$1" = vm-chat-review
data=$(cat)
if [[ -n $data ]];then
test "$6" = publish
printf '%s\n' "$data" >> writes
echo '{"notice":"Проверено"}'
else
echo read >>reads
printf '{"revision":"%064d","state":"open","checks":["success"]}\n' "$(wc -l <reads)"
fi`
	if err := os.WriteFile(filepath.Join(root, "v2", "manage.sh"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	chat := &inlineDialog{dialogDraft: dialogDraft{vm.Dir, info, firstAudit}, root: root, guest: vm.Name}
	var out bytes.Buffer
	s := forgeScreen{teamUI: teamUI{root: root, console: streams{output: &out}}, chat: chat, target: reviewTarget{Project: "repo-01", Ref: "work-01", Number: "3"}}
	view := forgeView{State: "open", Revision: strings.Repeat("0", 63) + "1", Entries: []forgeComment{{Closed: true}, {Text: "вопрос"}}}
	keys := func(events ...string) { typeMenu(t, events...); s.feed = newKeyFeed(byteKeys) }
	keys("\r", "нет", "\r", "\x1b")
	if err := s.publish(view, false); err != errCanceled {
		t.Fatal(err)
	}
	keys("\r", "ответ", "\r", "y", "\r")
	if err := s.publish(view, false); err != nil {
		t.Fatal(err)
	}
	keys("\r", "y", "\r")
	if err := s.publish(view, true); err != nil {
		t.Fatal(err)
	}
	keys("r", "r", "\r")
	if err := s.watch(view, time.Second); err != nil || !strings.Contains(out.String(), "CI success") {
		t.Fatal(err, out.String())
	}
	path := filepath.Join(root, "writes")
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	records := strings.Split(strings.TrimSpace(string(data)), "\n")
	if len(records) != 2 {
		t.Fatal(records)
	}
	for i, line := range records {
		var write struct {
			Revision, Text string
			Index          int
			Resolve        bool
		}
		if json.Unmarshal([]byte(line), &write) != nil || write.Index != 2 || write.Revision != view.Revision || write.Resolve != (i == 1) || write.Text != []string{"ответ", ""}[i] {
			t.Fatal(line)
		}
	}
	reads, err := os.ReadFile(filepath.Join(root, "reads"))
	if err != nil || string(reads) != "read\nread\n" {
		t.Fatal(err, string(reads))
	}
}
