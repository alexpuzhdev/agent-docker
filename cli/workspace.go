package main

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"
)

const (
	selectAgentKey = 1  // Ctrl+A
	newAgentKey    = 14 // Ctrl+N
	openAgentKey   = 15 // Ctrl+O
)

type dialogPosition struct {
	pages    []string
	instance os.FileInfo
	chosen   string
	cursor   int
}

// Пустой список ВМ сохраняет привычный экран /sessions.
type dialogPanel struct {
	guest        string
	names        []string
	orchestrator bool
}

func (panel dialogPanel) active() bool { return len(panel.names) > 0 }

func (panel *dialogPanel) next() string {
	panel.guest = panel.names[(slices.Index(panel.names, panel.guest)+1)%len(panel.names)]
	return panel.guest
}

func (panel dialogPanel) frame(vm VM, cursor int, notice string, width, height int) string {
	width = max(width, 20)
	heading := "atrice " + version + " · Чаты · " + vm.Name
	if len(panel.names) > 1 {
		heading += fmt.Sprintf(" (%d/%d) · Tab сменить ВМ", slices.Index(panel.names, vm.Name)+1, len(panel.names))
	}
	rows := []string{colors.accent(truncate(heading, width))}
	status := liveStateLine(vm)
	if !vm.Running() {
		status = "ВМ выключена · для чтения истории запустите её через /settings"
		if !vm.StatusKnown {
			status = "Состояние ВМ неизвестно"
		}
	}
	rows = append(rows, truncate(status, width))
	if h := historyLine(vm); h != "" {
		rows = append(rows, truncate(h, width))
	}
	footer := []string{chatRule(width, ""), "Выберите диалог или создайте новый"}
	if item, ok := selectedItem(sessionItems(vm), cursor); ok {
		name, _ := item.itemName(vm.Labels)
		if name == "" {
			name = "Без имени"
		}
		agent := "Claude · " + shortID(item.itemID())
		if item.itemID() == "" && item.live != nil {
			agent = "tmux · " + item.live.Name
		}
		footer[1] = agent + " · " + item.status() + " · " + name
	}
	footer = append(footer, "Enter черновик   Ctrl+O открыть   Ctrl+N новый чат", "Ctrl+A агент   Влево / вправо страницы   / действия   Esc назад")
	if notice != "" {
		footer = append(footer, notice)
	}
	rows = append(rows, sessionTable(vm, cursor, true, width, max(2, height-len(rows)-len(footer)), time.Now())...)
	for _, row := range footer {
		rows = append(rows, truncate(row, width))
	}
	return strings.Join(rows, "\r\n")
}

const draftLimit = 16 * 1024

// В архив гостя каталог хоста не входит. У двух копий одного разговора
// разные каталоги состояния, даже если совпадают все идентификаторы Claude.
type dialogDraft struct {
	dir      string
	instance os.FileInfo
	id       string
}

func (d dialogDraft) path() (string, error) {
	info, err := os.Stat(d.dir)
	if err != nil || !os.SameFile(info, d.instance) || !conversationID.MatchString(d.id) {
		return "", errors.New("экземпляр ВМ или диалог изменился")
	}
	return filepath.Join(d.dir, "draft-claude-"+d.id), nil
}

func (d dialogDraft) load() (string, error) {
	path, err := d.path()
	if err != nil {
		return "", err
	}
	info, err := os.Lstat(path)
	if os.IsNotExist(err) {
		return "", nil
	}
	if err != nil || !info.Mode().IsRegular() || info.Size() > draftLimit {
		return "", errors.New("недоступный черновик")
	}
	data, err := readRegular(path, draftLimit+1, true)
	if err != nil || len(data) > draftLimit || printable(string(data)) != string(data) {
		return "", errors.New("повреждённый черновик")
	}
	return string(data), nil
}

func (d dialogDraft) save(value string) error {
	path, err := d.path()
	if err != nil {
		return err
	}
	if len(value) > draftLimit {
		return errors.New("предел черновика 16 КиБ")
	}
	if value == "" {
		if err := os.Remove(path); err != nil && !os.IsNotExist(err) {
			return err
		}
		return nil
	}
	tmp, err := os.CreateTemp(d.dir, ".draft-*")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	_, err = tmp.WriteString(value)
	closeErr := tmp.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	return os.Rename(tmp.Name(), path)
}

func editDraft(vm VM, item sessionItem, cursor int, feed *keyFeed, console streams, instance os.FileInfo) (string, error) {
	draft := dialogDraft{vm.Dir, instance, item.itemID()}
	value, err := draft.load()
	if err != nil {
		return "Не удалось открыть черновик · " + clean(err.Error()), nil
	}
	view := chatView{input: line{}.replace(value)}
	name, _ := item.itemName(vm.Labels)
	notice := "Сохраняется на хосте · Enter назад · без отправки"
	for {
		height, width := terminalSize()
		box := view.editor("› ", width, height)
		rows := []string{colors.accent(truncate("atrice · "+vm.Name+" · Claude · "+shortID(draft.id)+" · "+name, width)), truncate(draft.id, width)}
		if room := height - 4 - len(box) - len(rows); room >= 3 {
			rows = append(rows, sessionTable(vm, cursor, true, width, room, time.Now())...)
		}
		for len(rows) < height-3-len(box) {
			rows = append(rows, "")
		}
		rows = append(rows, chatRule(width, "Черновик"))
		rows = append(rows, box...)
		rows = append(rows, chatRule(width, ""), truncate(notice, width))
		fmt.Fprint(console.output, clearFrame+strings.Join(rows[len(rows)-height:], "\r\n")+view.cursorPosition())
		event := feed.next()
		if event.err != nil {
			return "", event.err
		}
		if event.key == keyEscape || event.key == keyInterrupt || event.key == keyDetach || event.key == keyEnter {
			return "Черновик сохранён на хосте", nil
		}
		next, action := view.input.apply(event.data)
		if action == eventQuit {
			return "", nil
		}
		if text := next.text(); text != value {
			if err := draft.save(text); err != nil {
				notice = "Изменение не сохранено · " + clean(err.Error())
				continue
			}
			value = text
			notice = "Сохранено на хосте · Enter назад · без отправки"
		}
		view.input = next
	}
}
