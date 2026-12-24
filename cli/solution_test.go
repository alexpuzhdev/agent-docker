package main

import (
	"agent-docker/internal/dialog"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestSolutionMenuAndReview(t *testing.T) {
	for _, name := range []string{"vm-01", "vm-02"} {
		t.Run(name, func(t *testing.T) {
			root, vm, info := dialogFixture(t)
			if name == vm.Name {
				sharedFixture(t, vm)
			}
			t.Setenv("V2_STATE_DIR", root)
			if name != vm.Name {
				if err := os.Mkdir(filepath.Join(root, name), 0700); err != nil {
					t.Fatal(err)
				}
			}
			if err := os.WriteFile(filepath.Join(root, "v2", "manage.sh"), []byte(`echo '{"api":1,"state":"no-history","history":[]}'`), 0700); err != nil {
				t.Fatal(err)
			}
			chat := &inlineDialog{dialogDraft: dialogDraft{vm.Dir, info, firstAudit}, root: root, guest: vm.Name}
			id, _ := newTeamID()
			s := roomScreen{chat: chat, room: dialog.Room{ID: id}, teamUI: teamUI{root: root, console: streams{output: io.Discard}, store: orchestratorStore{dir: root}}}
			otherInfo, err := os.Stat(filepath.Join(root, name))
			if err != nil {
				t.Fatal(err)
			}
			other := &inlineDialog{dialogDraft: dialogDraft{filepath.Join(root, name), otherInfo, strings.Replace(firstAudit, "aaaa", "bbbb", 1)}, root: root, guest: name}
			s.room.Members = []dialog.Member{{Address: chat.address(), Role: "Автор"}, {Address: other.address(), Role: "Проверка"}}
			keys := func(events ...string) { typeMenu(t, events...); s.feed = newKeyFeed(byteKeys) }
			down := "\x1b[B"
			keys(down, down, "\r", "\r", down, "\r", "цель", "\r", "check", "\r", "y", "\r")
			if err = s.planMenu(); err != nil {
				t.Fatal(err)
			}
			if err = s.dispatch(s.active(), "status"); err != nil {
				t.Fatal(err)
			}
			if s.room.Plan == nil || s.room.Plan.Mode != dialog.Review || s.room.Members[1].Pending != nil {
				t.Fatal(s.room)
			}
			for _, back := range []bool{false, true} {
				keys("y", "\r")
				if err = s.reviewStep(*s.room.Plan, back); err != nil {
					t.Fatal(err)
				}
				if err = s.dispatch(s.active(), "status"); err != nil {
					t.Fatal(err)
				}
			}
			rooms, err := s.rooms()
			if err != nil || len(rooms) != 1 || rooms[0].Plan.Snapshot == "" || rooms[0].Plan.ReviewTurn == "" {
				t.Fatal(err, rooms)
			}
			data, err := os.ReadFile(filepath.Join(root, "wire"))
			if err != nil || strings.Count(string(data), `"prompt":`) != 3 || !strings.Contains(string(data), "Проверь замечания") {
				t.Fatal(err, string(data))
			}
		})
	}
}

func TestSolutionReviewPrivateData(t *testing.T) {
	for _, part := range []string{"test@sample.invalid", "/home/name/key", "TOKEN: value", "https://sample.invalid/path", "glpat-example"} {
		if !privateReviewData.MatchString(part) {
			t.Fatal(part)
		}
	}
}
