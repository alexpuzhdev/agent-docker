package main

import (
	"agent-docker/internal/dialog"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func sharedFixture(t *testing.T, vm VM) {
	t.Helper()
	for dir, body := range map[string]string{"git-host-private": `{"version":1,"projects":[]}`, "git-host-public": `{"version":1,"projects":{"p1":{"store":"1111111111111111","write":false}}}`} {
		folder := filepath.Join(vm.Dir, dir)
		if err := os.MkdirAll(folder, 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(folder, "projects.json"), []byte(body), 0600); err != nil {
			t.Fatal(err)
		}
	}
}
func TestSharedGitForwardsOnlyAliases(t *testing.T) {
	root, vm, info := dialogFixture(t)
	t.Setenv("V2_STATE_DIR", root)
	sharedFixture(t, vm)
	handoffFixture(t, root)
	keys := []string{"/git", "\r", "\r", "\r", "\r", "\x1b[B", "\r", "\r", "y", "\r", "y", "\r", "\x1b"}
	got := dialogKeys(t, root, vm, info, firstAudit, true, keys...)
	data, _ := os.ReadFile(filepath.Join(root, "wire"))
	if !strings.Contains(string(data), "atrice workspace snap-aaaaaaaaaaaaaaaa") || !strings.Contains(string(data), "read-01") || strings.Contains(string(data), "confidential") || strings.Contains(string(data), "private-main") {
		t.Fatal(string(data), got)
	}
}

func handoffFixture(t *testing.T, root string) {
	t.Helper()
	const script = `case "$2" in
list) if [[ $1 = vm-chat-git ]]; then echo '{"dedicated":false}'; else echo '{"projects":[{"project":"p1","base":"private-main","branches":["confidential"]}]}'; fi;;
preview) echo '{"revision":"v1","refs":{"main":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","read-01":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}}';;
share) grep -q '"revision":"v1"' || exit 1; echo '{"alias":"snap-aaaaaaaaaaaaaaaa","refs":{"main":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","read-01":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}}';;
connect) echo '{}';;
*) exit 1 ;;
esac`
	if err := os.WriteFile(filepath.Join(root, "v2", "manage.sh"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
}

func TestTeamTransfersToOneChatOnSharedGuest(t *testing.T) {
	root, vm, info := dialogFixture(t)
	t.Setenv("V2_STATE_DIR", root)
	sharedFixture(t, vm)
	handoffFixture(t, root)
	sender := &inlineDialog{dialogDraft: dialogDraft{vm.Dir, info, firstAudit}, root: root, guest: vm.Name}
	receiver := &inlineDialog{dialogDraft: dialogDraft{vm.Dir, info, secondAudit}, root: root, guest: vm.Name}
	id, _ := newTeamID()
	output := &lockedBuffer{}
	ui := teamUI{root: root, console: streams{output: output, errors: io.Discard}, store: orchestratorStore{dir: root}}
	screen := roomScreen{chat: sender, teamUI: ui, room: dialog.Room{ID: id, Title: "Обмен", Members: []dialog.Member{
		{Address: sender.address(), Role: "Автор"}, {Address: receiver.address(), Role: "Получатель"},
	}}}
	down := "\x1b[B"
	typeMenu(t, down, down, down, down, down, down, "\r", down, "\r", "\r", down, "\r", "\r", "y", "\r", "y", "\r", "\r", "\x1b")
	screen.feed = newKeyFeed(byteKeys)
	err := screen.menu()
	if err != errCanceled {
		t.Fatal(err, output.String())
	}
	data, _ := os.ReadFile(filepath.Join(root, "wire"))
	if !strings.Contains(string(data), secondAudit) || strings.Contains(string(data), firstAudit) || strings.Contains(string(data), "confidential") || !strings.Contains(string(data), "handoff/") || len(screen.room.Entries) == 0 {
		t.Fatal(string(data), output.String())
	}
}

func TestSharedReviewIsReadOnly(t *testing.T) {
	root, vm, info := dialogFixture(t)
	sharedFixture(t, vm)
	script := `case "$1 $2" in
'vm-chat-git list') echo '{"dedicated":false}';;
'vm-git-projects list') echo '{"limit":16,"projects":[{"alias":"p1","repository":"team/demo","state":"ok","served":true}]}';;
'vm-git-projects review') test "$3" = p1 && test "$4" = main && echo 'CI fixture OK';;
*) exit 1;;
esac`
	if err := os.WriteFile(filepath.Join(root, "v2", "manage.sh"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	got := dialogKeys(t, root, vm, info, firstAudit, true, "/review", "\r", "\r", "\r", "\r", "\x1b")
	if !strings.Contains(got, "CI fixture OK") {
		t.Fatal(got)
	}
	if _, err := os.Stat(filepath.Join(root, "wire")); !os.IsNotExist(err) {
		t.Fatal("данные ушли в чат")
	}
}

func TestSharedGitCanCancelMessageAfterShare(t *testing.T) {
	root, vm, info := dialogFixture(t)
	t.Setenv("V2_STATE_DIR", root)
	sharedFixture(t, vm)
	handoffFixture(t, root)
	got := dialogKeys(t, root, vm, info, firstAudit, true, "/git", "\r", "\r", "\r", "\r", "\x1b[B", "\r", "\r", "y", "\r", "\x1b", "\x1b")
	if !strings.Contains(got, "snap-aaaaaaaaaaaaaaaa размещён") || !strings.Contains(got, "сообщение отменено") {
		t.Fatal(got)
	}
	if _, err := os.Stat(filepath.Join(root, "wire")); !os.IsNotExist(err) {
		t.Fatal("сообщение отправлено после отмены")
	}
}

func TestHandoffWorkerMenuWithoutUpstreamProjects(t *testing.T) {
	keys := append(toGitItem(), "\t")
	for _, target := range []string{"vm-chat-snapshot", "vm-git-host-background-stop"} {
		keys = append(keys, "\x1b[B")
		steps := append(keys, "\r", "\x1b[B", "\r", "\x1b")
		run, _ := projectsMenu(t, true, `{"limit":16,"writerRunning":true,"projects":[]}`, steps...)
		if !strings.Contains(run.log, "target="+target) || !strings.Contains(run.log, "VM=vm-01") {
			t.Fatalf("не сработало управление обменом %s: %s", target, run.log)
		}
	}
}
