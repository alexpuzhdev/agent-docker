package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestGitMenuPreviewThenRevoke(t *testing.T) {
	root, vm, info := dialogFixture(t)
	id, err := newDialogID(vm.Dir, info)
	if err != nil {
		t.Fatal(err)
	}
	script := `#!/bin/bash
set -eu
test "$1" = vm-chat-git
echo "$2" >> operations
case "$2" in
list) echo '{"dedicated":true,"projects":[{"alias":"p1","repository":"org/demo","served":true,"active":true,"assigned":"repo-01","baseBranch":"main"}]}' ;;
remove) echo '{"revision":"v1","repository":"org/demo","base":"main"}' ;;
revoke) grep -q '"revision":"v1"' || exit 1; echo '{}' ;;
*) exit 1 ;;
esac
`
	if err = os.WriteFile(filepath.Join(root, "v2", "manage.sh"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	got := dialogKeys(t, root, vm, info, id, true, "/git", "\r", "\r", "\x1b[B", "\r", "\x1b", "\x1b")
	if !strings.Contains(got, "Копии в госте останутся") {
		t.Fatal(got)
	}
	got = dialogKeys(t, root, vm, info, id, true, "/git", "\r", "\r", "\x1b[B", "\r", "y", "\r", "\x1b")
	data, err := os.ReadFile(filepath.Join(root, "operations"))
	if err != nil || string(data) != "list\nremove\nlist\nremove\nrevoke\n" || !strings.Contains(got, "Доступ отозван") {
		t.Fatal(err, string(data), got)
	}
	if _, err = os.Stat(filepath.Join(root, "wire")); !os.IsNotExist(err) {
		t.Fatal("команда ушла в чат")
	}
}

func TestGitChatRefusesAnotherDialog(t *testing.T) {
	root, vm, info := dialogFixture(t)
	id, err := newDialogID(vm.Dir, info)
	if err != nil {
		t.Fatal(err)
	}
	private := filepath.Join(vm.Dir, "git-host-private")
	if err = os.Mkdir(private, 0700); err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(filepath.Join(private, "chat.json"), []byte(`{"owner":"`+firstAudit+`"}`), 0600); err != nil {
		t.Fatal(err)
	}
	got := dialogKeys(t, root, vm, info, id, true, "сообщение", "\r", "\x1b")
	if !strings.Contains(got, "закреплена за другим диалогом") {
		t.Fatal(got)
	}
	if _, err = os.Stat(filepath.Join(root, "wire")); !os.IsNotExist(err) {
		t.Fatal("чужой диалог получил ход")
	}
}
