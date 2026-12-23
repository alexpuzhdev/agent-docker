package main

import (
	"context"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestTeamProviderChangeRequiresNewKey(t *testing.T) {
	root, store := orchestratorRoot(t)
	a, b := newFakeLiteLLM(t, fixtureKey), newFakeLiteLLM(t, fixtureOtherKey)
	original := orchestratorProfile{BaseURL: a.url("/litellm/v1"), CAFile: a.caFile, Model: fixtureModel}
	if err := store.save(original, fixtureKey); err != nil {
		t.Fatal(err)
	}
	typeInput(t, "\x1b[A", "\x1b[A", "\x1b[A", "\x15", b.url("/litellm/v1"), "\t", "\t", "\x15", b.caFile, "\t", "\t", "\r", "\x1b")
	out := &strings.Builder{}
	if err := orchestratorScreen(root, streams{output: out, errors: io.Discard}); err != nil {
		t.Fatal(err)
	}
	if len(b.requests) != 0 {
		t.Fatal("запрос к другому провайдеру с прежним ключом", b.requests)
	}
	if !strings.Contains(out.String(), "новый ключ") {
		t.Fatal("нет подсказки для смены ключа")
	}
}

func TestTeamProfileRoundTrip(t *testing.T) {
	root, store := orchestratorRoot(t)
	a, b := newFakeLiteLLM(t, fixtureKey), newFakeLiteLLM(t, fixtureOtherKey)
	configure := func(server *fakeLiteLLM, key string) {
		if err := store.save(orchestratorProfile{BaseURL: server.url("/litellm/v1"), CAFile: server.caFile, Model: fixtureModel}, key); err != nil {
			t.Fatal(err)
		}
	}
	configure(a, fixtureKey)
	enter, down, esc := "\r", "\x1b[B", "\x1b"
	run := func(keys ...string) string {
		typeInput(t, append([]string{"\t", "\t", "\t", "\t", "\t", "\t", "\t", enter}, keys...)...)
		out := &strings.Builder{}
		if err := orchestratorScreen(root, streams{output: out, errors: io.Discard}); err != nil {
			t.Fatal(err, tail(out.String()))
		}
		if strings.Contains(out.String(), fixtureKey) || strings.Contains(out.String(), fixtureOtherKey) {
			t.Fatal("ключ на экране")
		}
		return out.String()
	}
	run(enter, enter, "first", enter, "y", enter, esc, esc)
	configure(b, fixtureOtherKey)
	run(enter, enter, "../../bad", enter, enter, esc, esc)
	if err := store.save(orchestratorProfile{BaseURL: a.server.URL, Model: fixtureModel}, ""); err == nil {
		t.Fatal("смена адреса со старым ключом")
	}
	if key, _ := store.readKey(); key != fixtureOtherKey {
		t.Fatal("потерян действующий ключ")
	}
	screen := run(enter, down, enter, enter, "y", enter, esc, "\x1b[A", "\x1b[A", "\x1b[A", "\x1b[A", "\x1b[A", "\x1b[A", enter, esc)
	if !strings.Contains(screen, "Ключ и модель подтверждены") || len(a.requests) != 1 || len(b.requests) != 0 {
		t.Fatal(tail(screen))
	}
	if fileMode(t, store.child("provider-first").keyPath()) != 0600 {
		t.Fatal("права ключа")
	}
}

func standTeam(t *testing.T) (*team, *strings.Builder, string) {
	t.Helper()
	if _, err := exec.LookPath("tmux"); err != nil {
		t.Skip("нужен tmux")
	}
	root, store := orchestratorRoot(t)
	repo, err := filepath.Abs("..")
	if err != nil {
		t.Fatal(err)
	}
	if err = os.Symlink(filepath.Join(repo, "v2"), filepath.Join(root, "v2")); err != nil {
		t.Fatal(err)
	}
	stand := filepath.Join(t.TempDir(), "stand")
	t.Setenv("ATRICE_TASKD_STAND_ROOT", stand)
	out := &strings.Builder{}
	ui := teamUI{root, store, newKeyFeed(byteKeys), streams{output: out, errors: io.Discard}}
	bridge, err := startTaskBridge(root)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(bridge.close)
	group := &team{teamUI: ui, bridge: bridge, disk: store.child("team")}
	if err := group.disk.ensureDir(); err != nil {
		t.Fatal(err)
	}
	if _, err = group.request(context.Background(), "grant", map[string]any{"vm": "vm-05", "project": "atrice", "folder": filepath.Join(stand, "home", "atrice")}); err != nil {
		t.Fatal(err)
	}
	return group, out, stand
}

func addTestTeam(t *testing.T, group *team) {
	t.Helper()
	for _, name := range []string{"dev", "review"} {
		keys := []string{"\r", name, "\r", "\r", "\x1b[B"}
		if name == "dev" {
			keys = append(keys, "\x1b[B")
		}
		typeInput(t, append(keys, "\r", "\x1b[B", "\r", "y", "\r")...)
		if err := group.members(); err != nil {
			t.Fatal(err)
		}
	}
	group.state = teamState{}
	if err := group.load(); err != nil || len(group.state.Members) != 2 {
		t.Fatal(err, group.state)
	}
}

func TestTeamParallelAndPermissions(t *testing.T) {
	group, out, stand := standTeam(t)
	addTestTeam(t, group)
	typeInput(t, "\r", "bad/name", "\r")
	if !errors.Is(group.members(), invalidTeamName) {
		t.Fatal("недопустимое имя принято")
	}
	if err := group.load(); err != nil || len(group.state.Members) != 2 {
		t.Fatal(err)
	}
	typeInput(t, "\r", "Задача A [stand:slow=3]", "\r", "\r", "Задача B", "\r", "\r", "y", "\r", "y", "\r", "\r")
	if err := group.delegate(); err != nil {
		t.Fatal(err, tail(out.String()))
	}
	if !strings.Contains(out.String(), "Проведи ревью") || strings.Count(out.String(), "outcome done") != 2 {
		t.Fatal(tail(out.String()))
	}
	jobs := group.state.Jobs
	stamp := func(i int, file string) time.Time {
		info, err := os.Stat(filepath.Join(stand, "spool", jobs[i].Task, file+".json"))
		if err != nil {
			t.Fatal(err)
		}
		return info.ModTime()
	}
	if !stamp(0, "delivered").Before(stamp(1, "report")) {
		t.Fatal("запуски не пересеклись")
	}
	if _, err := group.request(context.Background(), "revoke", map[string]any{"vm": "vm-05", "project": "atrice"}); err != nil {
		t.Fatal(err)
	}
	if err := group.launch([]assignment{{Worker: jobs[0].Worker, Instructions: "Отказ"}}); err == nil || len(group.state.Jobs) != 2 {
		t.Fatal("отозванный проект")
	}
}

func TestTeamRejectAndReplay(t *testing.T) {
	group, _, stand := standTeam(t)
	addTestTeam(t, group)
	a := assignment{Worker: group.state.Members[0], Instructions: "Подтверждение"}
	typeInput(t, "\x1b")
	job, err := group.dispatch(a, "team-test-00001")
	if !errors.Is(err, errCanceled) {
		t.Fatal(err)
	}
	card, err := group.register(a, "team-test-00001")
	if err != nil || card["state"] != "rejected" || card["task_id"] != job.Task {
		t.Fatal(card, err)
	}
	if paths, _ := filepath.Glob(filepath.Join(stand, "spool", "tsk_*", "assignment.md")); len(paths) > 0 {
		t.Fatal("отклонённое задание доставлено")
	}
}
