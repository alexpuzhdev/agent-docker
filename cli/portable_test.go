package main

import (
	"os"
	"strings"
	"testing"
)

func TestPortableTargetsFromMenu(t *testing.T) {
	for _, action := range []struct{ command, name, answer string }{
		{"export", "vm-02", "/tmp/ВМ 2.gpg\n"},
		{"import", "", "vm-02\n/tmp/ВМ 2.gpg\n"},
	} {
		root, log := fakeProject(t, 0)
		console, _, errOut := quietStreams(action.answer)
		if !portableTarget(root, action.name, console) {
			t.Fatal(errOut)
		}
		saved, err := os.ReadFile(log)
		if err != nil || string(saved) != "target=vm-"+action.command+"\nVM=vm-02\nARCHIVE=/tmp/ВМ 2.gpg\n" {
			t.Fatal(string(saved), err)
		}
		console, _, _ = quietStreams(strings.Replace(action.answer, "/tmp/", "", 1))
		if portableTarget(root, action.name, console) {
			t.Fatal("принят относительный путь")
		}
	}
}

func TestImportCommandIsAvailableWithoutVM(t *testing.T) {
	matches := commandMatches("/import")
	if len(matches) != 1 || matches[0].vm {
		t.Fatal(matches)
	}
	run := driveMenu(t, "/", "settings\r")
	if !strings.Contains(run.output, "Экспорт ВМ") {
		t.Fatal(tail(run.output))
	}
}
