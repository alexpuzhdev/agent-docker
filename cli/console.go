package main

import (
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// consoleDesk хранит фокус ввода. Ответы фоновых запросов разбирает только
// цикл терминала, до следующего чтения клавиш.
type consoleDesk struct {
	teamUI
	panel      *dialogPanel
	quiet      streams
	vm         VM
	chat       *inlineDialog
	lock       *os.File
	exchange   consoleExchange
	team       *consoleTeam
	title      string
	status     <-chan menuInventory
	refresh    time.Time
	back       bool
	choice     sessionChoice
	suggestion int
}

func (d *consoleDesk) close() {
	d.exchange.stop()
	if d.team != nil && d.team.busy() && d.lock != nil {
		lock, job := d.lock, d.team.job
		d.lock = nil
		go func() { <-job; lock.Close() }()
	}
	if d.lock != nil {
		d.lock.Close()
		d.lock = nil
	}
}

func (d *consoleDesk) switchChat(vm VM, item sessionItem, fresh bool, info os.FileInfo) error {
	if d.team != nil && d.team.busy() {
		return errors.New("дождитесь подтверждения операции команды")
	}
	current, err := os.Lstat(vm.Dir)
	if err != nil || !current.IsDir() || info != nil && !os.SameFile(info, current) {
		return errors.New("экземпляр ВМ изменился")
	}
	id := item.itemID()
	if id == "" && fresh {
		id, err = newDialogID(vm.Dir, current)
		if err != nil {
			return err
		}
	}
	if d.chat != nil && d.chat.id == id && d.vm.Name == vm.Name && os.SameFile(current, d.chat.instance) {
		d.team = nil
		return nil
	}
	c := &inlineDialog{dialogDraft: dialogDraft{vm.Dir, current, id}, guest: vm.Name, root: d.root, fresh: fresh}
	if item.conversation != nil {
		c.cwd = item.conversation.Dir
	}
	lock, err := c.open()
	if err != nil {
		return err
	}
	d.close()
	d.vm, d.chat, d.lock, d.team = vm, c, lock, nil
	d.title = "Новый чат"
	if !fresh {
		d.title, _ = item.itemName(vm.Labels)
		if d.title == "" {
			d.title = "Чат"
		}
	}
	d.panel.guest = vm.Name
	if c.record.Turn != "" {
		d.exchange.restore = !fresh
		c.notice = "Восстанавливаю ход"
		return d.exchange.start(c, "status", "")
	}
	if !fresh {
		return d.exchange.control(c, "status")
	}
	return nil
}

func (d *consoleDesk) newChat() error {
	if d.chat.fresh && d.chat.record.Turn == "" && d.chat.view.input.text() == "" && d.team == nil && d.chat.record.Card.ID == "" {
		return nil
	}
	if d.team != nil && d.team.busy() {
		return errors.New("дождитесь ответа команды")
	}
	if _, err := d.chat.path(); err != nil {
		return err
	}
	if d.chat.fresh && d.chat.record.Turn != "" {
		return errors.New("сначала дождитесь первого ответа или прервите ход")
	}
	id, err := newConversationID()
	if err != nil {
		return err
	}
	// Не заменяем указатель на ещё не отправленный черновик.
	if d.chat.fresh && d.chat.record.Turn == "" && d.chat.view.input.text() != "" {
		return errors.New("сохранён черновик нового чата · отправьте его или очистите Ctrl+U")
	}
	if !d.chat.fresh {
		return d.switchChat(d.vm, sessionItem{}, true, d.chat.instance)
	}
	if err = d.switchChat(d.vm, sessionItem{labelID: id}, true, d.chat.instance); err != nil {
		return err
	}
	path, err := (orchestratorStore{dir: d.vm.Dir}).writeTemporary(".new-chat-*", []byte(id))
	if err != nil {
		return err
	}
	defer os.Remove(path)
	return os.Rename(path, filepath.Join(d.vm.Dir, "new-claude-chat"))
}

func (d *consoleDesk) picker() error {
	p := dialogPanel{guest: d.vm.Name, names: d.panel.names, picking: true}
	choice, err := p.run(d.root, d.console, d.quiet)
	if err != nil {
		return err
	}
	if choice.target != "" || p.orchestrator {
		d.panel.guest, d.panel.orchestrator = p.guest, p.orchestrator
		d.back, d.choice = true, choice
		return nil
	}
	if p.selected == nil {
		return nil
	}
	if err = d.switchChat(p.selected.vm, p.selected.item, p.selected.fresh, p.selected.instance); err != nil {
		return err
	}
	if p.selected.tool != "" {
		return d.tool(p.selected.tool)
	}
	return nil
}

type consoleSelection struct {
	vm       VM
	item     sessionItem
	instance os.FileInfo
	fresh    bool
	tool     string
}

func (d *consoleDesk) machine() error {
	vms, err := loadVMs(stateRoot(d.root))
	if err != nil {
		return err
	}
	i, err := d.pick("ВМ · чаты и черновики", vmNames(vms))
	if err != nil {
		return err
	}
	if vms[i].Name == d.vm.Name {
		return nil
	}
	d.refresh = time.Time{}
	return d.switchChat(vms[i], sessionItem{}, true, nil)
}

func consoleInventory(root string, quiet streams) <-chan menuInventory {
	ch := make(chan menuInventory, 1)
	go func() { vms, err := inventoryStates(root, quiet); ch <- menuInventory{vms, err} }()
	return ch
}

func (d *consoleDesk) tick() {
	if d.status == nil && time.Now().After(d.refresh) {
		d.status = consoleInventory(d.root, d.quiet)
	}
	select {
	case list := <-d.status:
		d.status = nil
		d.refresh = time.Now().Add(liveTTL)
		d.vm.StatusKnown = false
		for _, vm := range list.vms {
			if vm.Name == d.vm.Name {
				d.vm = vm
				break
			}
		}
	default:
	}
	if d.team != nil {
		if err := d.team.tick(d); err != nil {
			d.chat.notice = plainText(err.Error())
		}
	} else if err := d.exchange.tick(d.chat); err != nil {
		d.chat.notice = plainText(err.Error())
		d.exchange.next = time.Now().Add(liveTTL)
	}
}

func (d *consoleDesk) tool(cmd string) error {
	c := d.chat
	if d.team != nil && (cmd == "/stop" || cmd == "/retry") {
		return d.teamAction(cmd)
	}
	switch cmd {
	case "/bot":
		return openBot(d.feed, d.console)
	case "/chats":
		return d.picker()
	case "/vm":
		return d.machine()
	case "/new":
		return d.newChat()
	case "/settings":
		d.back = true
		d.panel.settings = true
		return nil
	case "/quit":
		return io.EOF
	case "/team", "/mode", "/to", "/private", "/actions", "/add":
		return d.teamAction(cmd)
	case "/stop":
		return d.exchange.control(c, "cancel")
	case "/retry":
		return d.exchange.control(c, "status")
	case "/help":
		c.help = !c.help
		return nil
	case "/git", "/review", "/kaiten", "/details", "/search":
		if d.team != nil && (cmd == "/search" || cmd == "/details") {
			return errors.New("поиск и сведения доступны в /private")
		}
		if d.team != nil {
			return d.teamAction(cmd)
		}
		return c.runTool(cmd, "", d.feed, d.console)
	default:
		return errors.New("нет такой команды · /help")
	}
}

func (d *consoleDesk) enter() error {
	c := d.editor()
	text := strings.TrimSpace(c.view.input.text())
	if strings.HasPrefix(text, "/") {
		cmd, arg, _ := strings.Cut(text, " ")
		if err := c.updateInput(c.view.input.reset()); err != nil {
			return err
		}
		if cmd == "/search" && d.team == nil {
			return d.chat.runTool(cmd, arg, d.feed, d.console)
		}
		if cmd == "/bot" && arg != "" {
			return errBotArguments
		}
		return d.tool(cmd)
	}
	if text == "" {
		return nil
	}
	if d.team != nil {
		return d.team.send()
	}
	if d.vm.StatusKnown && !d.vm.Running() {
		return errors.New("ВМ выключена · /settings")
	}
	if d.chat.reply.State == "missing" && d.chat.record.Outbox != "" {
		return errors.New("предыдущий ход не найден · /retry для проверки")
	}
	return d.exchange.send(d.chat)
}

func (d *consoleDesk) editor() *inlineDialog {
	if d.team != nil {
		return d.team.editor
	}
	return d.chat
}

func (d *consoleDesk) key(event menuKey) error {
	c := d.chat
	if c.searching && event.key != keyEndOfStream && event.key != keyDetach {
		_, err := c.handle(event, d.feed, d.console)
		return err
	}
	e := d.editor()
	if options := consoleSuggestions(e.view.input.text()); len(options) > 0 {
		d.suggestion = min(d.suggestion, len(options)-1)
		switch event.key {
		case keyDown:
			d.suggestion = (d.suggestion + 1) % len(options)
			return nil
		case keyUp:
			d.suggestion = (d.suggestion + len(options) - 1) % len(options)
			return nil
		case keyTab, keyEnter:
			cmd := options[d.suggestion].name
			d.suggestion = 0
			if event.key == keyTab {
				return e.updateInput(e.view.input.replace(cmd))
			}
			if err := e.updateInput(e.view.input.reset()); err != nil {
				return err
			}
			return d.tool(cmd)
		}
	}
	d.suggestion = 0
	switch event.key {
	case keyEndOfStream, keyDetach:
		return io.EOF
	case keyEscape:
		switch {
		case c.help || c.query != "":
			c.help = false
			c.query = ""
		case strings.HasPrefix(e.view.input.text(), "/"):
			return e.updateInput(e.view.input.reset())
		case d.team != nil:
			return d.teamAction("/private")
		default:
			d.back = true
		}
		return nil
	case keyTab:
		if strings.HasPrefix(e.view.input.text(), "/") {
			return nil
		}
		if d.team != nil {
			return d.teamAction("/to")
		}
		return d.machine()
	case chatToolsKey:
		if d.team != nil {
			return d.teamAction("/team")
		}
		cmd, err := chooseChatTool(c.guest, d.feed, d.console)
		if err != nil || cmd == "" {
			return err
		}
		return d.tool(cmd)
	case newAgentKey:
		return d.newChat()
	case 12:
		return d.picker()
	case 11:
		return d.tool("/kaiten")
	case keyEnter, 19:
		if event.key == 19 && d.team == nil && c.reply.State == "missing" && c.record.Outbox != "" {
			return d.exchange.retry(c)
		}
		return d.enter()
	case keyInterrupt:
		if d.team != nil {
			return d.teamAction("/stop")
		}
		if c.record.Turn != "" {
			return d.exchange.control(c, "cancel")
		}
		return e.updateInput(e.view.input.reset())
	case 18:
		if d.team != nil {
			return d.team.refresh()
		}
		return d.exchange.control(c, "status")
	case 6, 16:
		if d.team != nil {
			if event.key == 16 {
				return d.teamAction("/stop")
			}
			return d.teamAction("/actions")
		}
		_, err := c.handle(event, d.feed, d.console)
		return err
	}
	switch string(event.data) {
	case "\x1b[5~":
		c.scroll += 5
		return nil
	case "\x1b[6~":
		c.scroll = max(0, c.scroll-5)
		return nil
	}
	c.scroll = 0
	return e.edit(event, d.feed)
}

func (d *consoleDesk) run(vm VM) (sessionChoice, error) {
	selected := d.panel.selected
	if selected == nil {
		selected = &consoleSelection{vm: vm, fresh: true}
	}
	if err := d.switchChat(selected.vm, selected.item, selected.fresh, selected.instance); err != nil {
		return sessionChoice{}, err
	}
	defer d.close()
	if selected.tool != "" {
		if err := d.tool(selected.tool); err != nil && !errors.Is(err, errCanceled) {
			d.chat.notice = plainText(err.Error())
		}
	}
	fmt.Fprint(d.console.output, "\x1b[?2004h")
	defer fmt.Fprint(d.console.output, "\x1b[?2004l")
	tty := interactive()
	last := ""
	height, width := terminalSize()
	resize := time.Now()
	var reading <-chan menuKey
	ticker := time.NewTicker(60 * time.Millisecond)
	defer ticker.Stop()
	for !d.back {
		dirty := false
		if tty {
			dirty = d.status != nil || d.exchange.answer != nil || d.team != nil && (d.team.busy() || time.Now().After(d.team.next))
			d.tick()
		}
		if time.Since(resize) > 350*time.Millisecond {
			h, w := terminalSize()
			dirty = dirty || height != h || width != w
			height, width = h, w
			resize = time.Now()
		}
		if last == "" || dirty {
			frame := d.frame(width, height)
			if last != frame {
				fmt.Fprint(d.console.output, frame)
				last = frame
			}
		}
		var event menuKey
		if tty && len(d.feed.queue) == 0 {
			if reading == nil {
				ch := make(chan menuKey, 1)
				reading = ch
				go func() { ch <- byteKeys() }()
			}
			select {
			case event = <-reading:
				reading = nil
			case <-ticker.C:
				continue
			}
		} else {
			event = d.feed.next()
		}
		if event.err != nil {
			return sessionChoice{}, event.err
		}
		// В одной порции могут прийти сразу локальная команда и Enter.
		if len(event.data) > 1 && event.key == '/' && strings.HasSuffix(string(event.data), "\r") && !strings.ContainsAny(string(event.data[:len(event.data)-1]), "\r\n") {
			event.data = event.data[:len(event.data)-1]
			d.feed.queue = append([]menuKey{{key: keyEnter, data: []byte{'\r'}}}, d.feed.queue...)
		}
		last = ""
		if err := d.key(event); err != nil {
			if errors.Is(err, io.EOF) {
				return sessionChoice{}, io.EOF
			}
			if !errors.Is(err, errCanceled) {
				d.chat.notice = plainText(err.Error())
			}
		}
	}
	if d.chat.view.input.text() != "" {
		d.panel.notice = "Черновик сохранён"
	}
	return d.choice, nil
}

func (p *dialogPanel) consoleHome(root string, vm VM, console, quiet streams, starting <-chan menuInventory) (sessionChoice, error) {
	d := consoleDesk{panel: p, status: starting, quiet: quiet, teamUI: teamUI{root: root, feed: newKeyFeed(byteKeys), console: console, store: orchestratorStore{dir: filepath.Join(stateRoot(root), ".discussions")}}, refresh: time.Now().Add(liveTTL)}
	choice, err := d.run(vm)
	if errors.Is(err, errChatBusy) && !p.picking {
		p.notice = "Новый чат уже открыт · выберите другой диалог"
		return p.chooseConsole(root, console, quiet)
	}
	return choice, err
}

func (p *dialogPanel) chooseConsole(root string, console, quiet streams) (sessionChoice, error) {
	p.picking = true
	for {
		p.selected = nil
		choice, err := p.run(root, console, quiet)
		if err != nil || p.selected == nil {
			return choice, err
		}
		choice, err = p.consoleHome(root, p.selected.vm, console, quiet, nil)
		if errors.Is(err, errChatBusy) {
			p.notice = err.Error()
			continue
		}
		if err != nil || choice.target != "" || p.settings || p.orchestrator {
			return choice, err
		}
	}
}
