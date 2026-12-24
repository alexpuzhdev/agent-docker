package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestReviewTransfer(t *testing.T) {
	for _, mode := range []string{"same", "updated", "partial"} {
		t.Run(mode, func(t *testing.T) {
			root, vm, info := dialogFixture(t)
			t.Setenv("FORGE_TEST", mode)
			script := `set -eu
case "$1" in
vm-chat-git)
echo '{"dedicated":true,"projects":[{"assigned":"repo-01","repository":"org/demo","served":true,"active":true,"refs":{"dev":"work-01","base":"main"}}]}'
;;
vm-chat-review)
test "$3/$4/$5" = repo-01/work-01/7
n=1
if [[ -f seen && $FORGE_TEST = updated ]];then n=2;fi
touch seen
partial=false
if [[ $FORGE_TEST = partial ]];then partial=true;fi
printf '{"revision":"%064d","partial":%s,"state":"open","checks":["failure"],"conflicts":true,"entries":[{"text":"замечание"},{"closed":true,"text":"закрытое"},{"outdated":true,"text":"устаревшее"}]}\n' "$n" "$partial"
;;
*) exit 2;;
esac`
			if err := os.WriteFile(filepath.Join(root, "v2", "manage.sh"), []byte(script), 0700); err != nil {
				t.Fatal(err)
			}
			down := "\x1b[B"
			got := dialogKeys(t, root, vm, info, firstAudit, true, "/review", "\r", "\r", "7", "\r", "\r", down, down, "\r", "y", "\r", "\x1b")
			if !strings.Contains(got, "CI failure") || !strings.Contains(got, "устаревшее") {
				t.Fatal(got)
			}
			data, err := os.ReadFile(filepath.Join(root, "wire"))
			if mode != "same" {
				if err == nil && strings.Contains(string(data), "замечание") {
					t.Fatal("устаревший снимок доставлен")
				}
				return
			}
			if err != nil || !strings.Contains(string(data), "замечание") || strings.Contains(string(data), "закрытое") || strings.Contains(string(data), "устаревшее") {
				t.Fatal(err, string(data), got)
			}
		})
	}
}
