package main

import (
	"agent-docker/internal/dialog"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestSharedTaskFromTwoDialogs(t *testing.T) {
	root, vm, info := dialogFixture(t)
	t.Setenv("V2_STATE_DIR", root)
	other := VM{Name: "vm-02", Dir: filepath.Join(root, "vm-02")}
	if err := os.Mkdir(other.Dir, 0700); err != nil {
		t.Fatal(err)
	}
	second, err := os.Stat(other.Dir)
	if err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(filepath.Join(root, "v2", "manage.sh"), []byte(`echo '{"api":1,"state":"no-history","history":[]}'`), 0700); err != nil {
		t.Fatal(err)
	}
	dialogKeys(t, root, vm, info, firstAudit, true, "/team", "\r", "\r", "Проверка", "\r", "Автор", "\r", "y", "\r", "\x1b", "\x1b")
	got := dialogKeys(t, root, other, second, firstAudit, true, "/team", "\r", "\x1b[B", "\r", "Проверка", "\r", "y", "\r", "\x1b[B", "\r", "\x1b[B", "\x1b[B", "\r", "задача", "\r", "y", "\r", "\x1b", "\x1b")
	data, err := os.ReadFile(filepath.Join(root, "wire"))
	if err != nil || strings.Count(string(data), `"prompt":"задача"`) != 2 {
		t.Fatalf("%v %s %s", err, data, got)
	}
	got = dialogKeys(t, root, vm, info, firstAudit, false, "/team", "\r", "\x1b[B", "\r", "\x1b[B", "\x1b[B", "\x1b[B", "\r", "\x1b", "\x1b", "\x1b")
	screen := roomScreen{teamUI: teamUI{store: orchestratorStore{dir: filepath.Join(root, ".discussions")}}}
	rooms, err := screen.rooms()
	if err != nil || len(rooms) != 1 || len(rooms[0].Members) != 2 || rooms[0].Members[0].Pending != nil || rooms[0].Members[1].Pending != nil {
		t.Fatal(err, rooms, got)
	}
	if !strings.Contains(got, "Автор · vm-01") || !strings.Contains(got, "Проверка · vm-02") {
		t.Fatal(got)
	}
}

func TestRoomRejectsReplacedInstance(t *testing.T) {
	root, vm, info := dialogFixture(t)
	t.Setenv("V2_STATE_DIR", root)
	chat := &inlineDialog{dialogDraft: dialogDraft{vm.Dir, info, firstAudit}, root: root, guest: vm.Name}
	screen := roomScreen{teamUI: teamUI{root: root}, chat: chat}
	member := dialog.Member{Address: chat.address()}
	if err := os.Rename(vm.Dir, vm.Dir+".old"); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(vm.Dir, 0700); err != nil {
		t.Fatal(err)
	}
	if _, _, err := screen.target(member); err == nil {
		t.Fatal("другой экземпляр ВМ принял поручение")
	}
}

func TestRoomRejectsReissuedGrant(t *testing.T) {
	root, vm, info := dialogFixture(t)
	t.Setenv("V2_STATE_DIR", root)
	chat := &inlineDialog{dialogDraft: dialogDraft{vm.Dir, info, firstAudit}, root: root, guest: vm.Name}
	screen := roomScreen{teamUI: teamUI{root: root, console: streams{output: io.Discard}, store: orchestratorStore{dir: root}}, chat: chat, room: dialog.Room{ID: "team-" + strings.Repeat("a", 32)}}
	dir := filepath.Join(vm.Dir, "git-host-private")
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	grant := func(serial string) {
		if err := os.WriteFile(filepath.Join(dir, "chat.json"), []byte(`{"owner":"`+firstAudit+`","serial":`+serial+`}`), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(root, "v2", "manage.sh"), []byte(`echo '{"dedicated":true,"projects":[{"origin":"a","repository":"b","assigned":"repo-01","active":true,"served":true,"refs":{"base":"main"}}]}'`), 0700); err != nil {
		t.Fatal(err)
	}
	grant("1")
	m := dialog.Member{Address: chat.address(), Role: "Автор"}
	screen.room.Members = []dialog.Member{m}
	scope, err := screen.scope([]int{0})
	if err != nil {
		t.Fatal(err)
	}
	if err = screen.room.Prepare([]int{0}, "проверка", scope[0]); err != nil {
		t.Fatal(err)
	}
	grant("2")
	if err = screen.dispatch([]int{0}, "send"); err != nil {
		t.Fatal(err)
	}
	if _, err = os.Stat(filepath.Join(root, "wire")); !os.IsNotExist(err) || !strings.Contains(screen.room.Entries[1].Text, "права изменились") {
		t.Fatal(err, screen.room.Entries)
	}
}

func TestRoomRejectsStaleWrite(t *testing.T) {
	dir := t.TempDir()
	id, err := newTeamID()
	if err != nil {
		t.Fatal(err)
	}
	s := roomScreen{teamUI: teamUI{store: orchestratorStore{dir: dir}}, room: dialog.Room{ID: id, Title: "Первая"}}
	if err = s.save(); err != nil {
		t.Fatal(err)
	}
	stale := s
	s.room.Title = "Вторая"
	if err = s.save(); err != nil {
		t.Fatal(err)
	}
	stale.room.Title = "Затёртая"
	if err = stale.save(); err == nil {
		t.Fatal("устаревшая запись заменила задачу")
	}
	rooms, err := s.rooms()
	if err != nil || len(rooms) != 1 || rooms[0].Title != "Вторая" {
		t.Fatal(rooms, err)
	}
}
