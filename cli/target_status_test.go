package main

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Подставной docker намеренно игнорирует фильтр и показывает всех соседей.
// Журнал фиксирует каждый внешний вызов, включая читающие цели.
func TestStatusOnlyProbesRequestedGuest(t *testing.T) {
	root, log := fakeProject(t, 0)
	state := t.TempDir()
	t.Setenv("V2_STATE_DIR", state)
	t.Setenv("V2_PROJECT_PREFIX", "stand")
	t.Setenv("TRACE", log)
	t.Setenv("PATH", root+string(os.PathListSeparator)+os.Getenv("PATH"))
	for i := 1; i <= 8; i++ {
		writeVM(t, state, fmt.Sprintf("vm-%02d", i), "2 4096 12\n", "")
	}
	for path, script := range map[string]string{
		"docker": `#!/bin/bash
printf '%s\n' "$*" >> "$TRACE"
case "$SCENARIO" in
  offline) exit 1 ;;
  replaced) mv "$V2_STATE_DIR/vm-03" "$V2_STATE_DIR/old"; mkdir "$V2_STATE_DIR/vm-03" ;;
esac
for n in {01..08}; do
  status="Up 5 minutes"
  if [[ $n = 03 && $SCENARIO = stopped ]]; then status=Exited; fi
  printf 'stand-vm-%s\tvm\t%s\n' "$n" "$status"
done
`,
		marker: `#!/bin/bash
printf '%s %s\n' "$1" "$VM" >> "$TRACE"
case "$1" in
  vm-sessions-check) echo '{"api":1,"state":"empty","hint":"fresh"}' ;;
  vm-shell-check) echo '{"api":1,"shell":"ready"}' ;;
  vm-session-direct-check)
    if [[ $SCENARIO = removed ]]; then touch "$V2_STATE_DIR/$VM/removed"; fi
    echo '{"api":1,"direct":"ready"}' ;;
esac
`,
	} {
		if err := os.WriteFile(filepath.Join(root, path), []byte(script), 0700); err != nil {
			t.Fatal(err)
		}
	}
	for _, tc := range []struct {
		scenario, guest, want string
		calls, code           int
	}{
		{"missing", "vm-11", "не найдена", 0, 1},
		{"active", "vm-03", "fresh", 4, 0},
		{"refresh", "vm-03", "fresh", 4, 0},
		{"stopped", "vm-03", "остановлена", 1, 0},
		{"offline", "vm-03", "неизвестно", 1, 0},
		{"removed", "vm-07", "изменилась", 4, 1},
		{"deleted", "vm-07", "не найдена", 0, 1},
		{"replaced", "vm-03", "изменилась", 1, 1},
	} {
		t.Run(tc.scenario, func(t *testing.T) {
			t.Setenv("SCENARIO", tc.scenario)
			if tc.scenario == "deleted" {
				if err := os.WriteFile(filepath.Join(state, tc.guest, "removed"), nil, 0600); err != nil {
					t.Fatal(err)
				}
			}
			if err := os.WriteFile(log, nil, 0600); err != nil {
				t.Fatal(err)
			}
			console, out, stderr := quietStreams("")
			code := execute([]string{"--root", root, "status", tc.guest}, console)
			raw, err := os.ReadFile(log)
			if err != nil || code != tc.code || !strings.Contains(out.String()+stderr.String(), tc.want) {
				t.Fatalf("code=%d output=%s errors=%s trace=%s err=%v", code, out, stderr, raw, err)
			}
			calls := strings.SplitAfter(string(raw), "\n")
			if len(calls)-1 != tc.calls {
				t.Fatalf("внешние вызовы: %s", raw)
			}
			if tc.calls > 0 && !strings.Contains(calls[0], "--filter label=com.docker.compose.project=stand-"+tc.guest+"\n") {
				t.Fatalf("нет фильтра цели: %s", raw)
			}
			if tc.calls == 4 {
				expected := fmt.Sprintf("vm-sessions-check %[1]s\nvm-shell-check %[1]s\nvm-session-direct-check %[1]s\n", tc.guest)
				if strings.Join(calls[1:], "") != expected {
					t.Fatalf("неверная цель: %s", raw)
				}
			}
		})
	}
}
