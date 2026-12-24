package main

import (
	"agent-docker/internal/dialog"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"syscall"
	"time"
)

const roomSize = 8 << 20

var roomName = regexp.MustCompile("^team-[a-f0-9]{32}$")

type roomScreen struct {
	teamUI
	chat     *inlineDialog
	room     dialog.Room
	revision string
}

func (chat *inlineDialog) address() dialog.Address {
	cwd := chat.cwd
	if cwd == "" {
		cwd = "/home/agent"
	}
	stat := chat.instance.Sys().(*syscall.Stat_t)
	return dialog.Address{VM: chat.guest, Instance: fmt.Sprintf("%d-%d", stat.Dev, stat.Ino), Conversation: chat.id, Dir: cwd}
}

func (screen *roomScreen) save() error {
	data, err := json.Marshal(screen.room)
	if err != nil {
		return err
	}
	if len(data) >= roomSize || !roomName.MatchString(screen.room.ID) {
		return errors.New("проверьте размер и адрес задачи")
	}
	release, err := screen.store.lock()
	if err != nil {
		return err
	}
	defer release()
	path := filepath.Join(screen.store.dir, screen.room.ID+".json")
	current, err := readRegular(path, roomSize, true)
	if err != nil && !os.IsNotExist(err) {
		return err
	}
	if err == nil && digestPrompt(string(current)) != screen.revision || err != nil && screen.revision != "" {
		return errors.New("задача изменилась в другом окне · откройте /team заново")
	}
	tmp, err := screen.store.writeTemporary(".discussion-*", data)
	if err != nil {
		return err
	}
	defer os.Remove(tmp)
	if err = os.Rename(tmp, path); err != nil {
		return err
	}
	screen.revision = digestPrompt(string(data))
	return nil
}

func (screen *roomScreen) rooms() ([]dialog.Room, error) {
	entries, err := os.ReadDir(screen.store.dir)
	if err != nil {
		return nil, err
	}
	var rooms []dialog.Room
	for _, item := range entries {
		id, ok := strings.CutSuffix(item.Name(), ".json")
		if !ok || !roomName.MatchString(id) {
			continue
		}
		data, err := readRegular(filepath.Join(screen.store.dir, item.Name()), roomSize, true)
		var room dialog.Room
		if err != nil || len(data) >= roomSize || json.Unmarshal(data, &room) != nil || room.ID != id {
			return nil, errors.New("повреждена запись задачи")
		}
		rooms = append(rooms, room)
	}
	return rooms, nil
}

func (screen *roomScreen) selectRoom() error {
	rooms, err := screen.rooms()
	if err != nil {
		return err
	}
	current := screen.chat.address()
	labels := []string{"Создать задачу"}
	for _, room := range rooms {
		prefix := "Присоединить чат · "
		if room.Find(current) >= 0 {
			prefix = "Открыть · "
		}
		labels = append(labels, prefix+room.Title+" · "+room.ID[5:13])
	}
	choice, err := screen.pick("Задачи чата · "+current.VM, labels)
	if err != nil {
		return err
	}
	if choice == 0 {
		title, err := screen.input("Название задачи", "Остаётся на хосте", "")
		if err != nil {
			return err
		}
		if title == "" || len(title) > 256 {
			return errors.New("проверьте название задачи")
		}
		id, err := newTeamID()
		if err != nil {
			return err
		}
		screen.room = dialog.Room{ID: id, Title: title}
	} else {
		screen.room = rooms[choice-1]
		data, err := json.Marshal(screen.room)
		if err != nil {
			return err
		}
		screen.revision = digestPrompt(string(data))
	}
	if i := screen.room.Find(current); i >= 0 {
		if !screen.chat.fresh {
			screen.room.Members[i].Fresh = false
		}
		return nil
	}
	role, err := screen.input("Роль в задаче", "Например, разработка или тесты", "")
	if err != nil {
		return err
	}
	if len(role) > 120 {
		return errors.New("слишком длинная роль")
	}
	if err = screen.confirm("Добавить чат к задаче?", []string{screen.room.Title, role + " · " + current.VM + " · " + current.Conversation, "Сохраняются сообщения задачи на хосте. Другим участникам история чата не передаётся."}); err != nil {
		return err
	}
	if err = screen.room.Join(dialog.Member{Address: current, Role: role, Fresh: screen.chat.fresh}); err != nil {
		return err
	}
	return screen.save()
}

func (screen *roomScreen) target(member dialog.Member) (*inlineDialog, func(), error) {
	none := func() {}
	if !validName(member.VM) || !conversationID.MatchString(member.Conversation) {
		return nil, none, errors.New("неверный адрес участника")
	}
	dir := filepath.Join(stateRoot(screen.root), member.VM)
	info, err := os.Lstat(dir)
	if err != nil || !info.IsDir() {
		return nil, none, errors.New("экземпляр ВМ недоступен")
	}
	guest := &inlineDialog{dialogDraft: dialogDraft{dir, info, member.Conversation}, guest: member.VM, root: screen.root, cwd: member.Dir, fresh: member.Fresh}
	if guest.address() != member.Address {
		return nil, none, errors.New("экземпляр ВМ изменился")
	}
	owner, err := gitChatOwner(dir)
	if err != nil || owner != "" && owner != member.Conversation {
		return nil, none, errors.New("нет доступа к Git этой ВМ")
	}
	if screen.chat.address() == member.Address {
		return screen.chat, none, nil
	}
	lock, err := guest.open()
	if err != nil {
		return nil, none, err
	}
	return guest, func() { lock.Close() }, nil
}

func (screen *roomScreen) access(m dialog.Member) (string, error) {
	dir := filepath.Join(stateRoot(screen.root), m.VM)
	owner, err := gitChatOwner(dir)
	if err != nil {
		return "", err
	}
	if owner == "" {
		if gitProjectsEnabled(dir) {
			return sharedScope(dir)
		}
		if _, err := os.Lstat(filepath.Join(dir, "git", "repository.json")); !os.IsNotExist(err) {
			return "", errors.New("не подтверждены границы доступа Git")
		}
		return "empty", nil
	}
	menu := chatGitMenu{screen.teamUI, gitProjectsCall{screen.root, m.VM, 10 * time.Second}, m.Conversation}
	state, err := menu.run("list", nil)
	if err != nil || !state.Dedicated {
		return "", errors.New("назначение Git недоступно")
	}
	var visible []string
	for _, p := range state.Projects {
		if p.Assigned == "" {
			continue
		}
		if !p.Active || !p.Served {
			return "", errors.New("синхронизируйте назначение Git")
		}
		for branch := range p.Refs {
			visible = append(visible, p.Origin+"/"+p.Repository+"#"+branch)
		}
	}
	if len(visible) == 0 {
		return "empty", nil
	}
	sort.Strings(visible)
	return digestPrompt(strings.Join(visible, "\n")), nil
}

func (screen *roomScreen) stamp(m dialog.Member, rights string) (string, error) {
	data, err := readRegular(filepath.Join(stateRoot(screen.root), m.VM, "git-host-private", "chat.json"), 1024*1024, true)
	if os.IsNotExist(err) && textPlan(rights) {
		return rights, nil
	}
	if err != nil {
		return "", err
	}
	return digestPrompt(rights + "\n" + string(data)), nil
}

func (screen *roomScreen) scope(indices []int) (map[int]string, error) {
	stamps := map[int]string{}
	common := ""
	for _, i := range indices {
		member := screen.room.Members[i]
		rights, err := screen.access(member)
		if err != nil {
			return nil, err
		}
		if common != "" && common != rights {
			return nil, errors.New("права на проекты различаются. Выберите одного получателя")
		}
		common = rights
		stamps[i], err = screen.stamp(member, rights)
		if err != nil {
			return nil, err
		}
	}
	return stamps, nil
}

func (screen *roomScreen) exchange(ctx context.Context, m dialog.Member, req dialogRequest) dialogReply {
	refuse := func(message string) dialogReply { return dialogReply{State: "unknown", Reason: message} }
	guest, release, err := screen.target(m)
	if err != nil {
		return refuse(err.Error())
	}
	defer release()
	if guest.record.Turn != "" && guest.record.Turn != req.Turn {
		return refuse("в чате есть другой активный ход")
	}
	if req.Prompt != "" || req.Action == "allow" {
		access, err := screen.access(m)
		stamp, problem := screen.stamp(m, access)
		if err != nil || problem != nil || stamp != m.Pending.Scope {
			return refuse("права изменились после подтверждения")
		}
	}
	if req.Prompt != "" && guest.record.Turn == "" {
		record := dialogRecord{Card: guest.record.Card, Turn: req.Turn, Mode: req.Action, Dir: req.Dir}
		if err := guest.store(record); err != nil {
			return refuse(err.Error())
		}
	}
	reply := guest.channel().Exchange(ctx, req)
	if req.Prompt != "" && reply.State == "refused" {
		reply.State = "failed"
	}
	if guest.record.Turn == req.Turn {
		if err := guest.accept(reply); err != nil {
			return refuse(err.Error())
		}
	}
	return reply
}

func (screen *roomScreen) dispatch(indices []int, action string) error {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	results, err := screen.room.Dispatch(ctx, indices, action, screen.exchange)
	if err != nil {
		return err
	}
	var problem error
	for range indices {
		res := <-results
		if screen.room.Apply(res) {
			fmt.Fprint(screen.console.output, "\r\n", screen.label(res.Index))
			if err := screen.save(); err != nil {
				problem = err
			}
		}
	}
	return problem
}
