package main

import (
	"agent-docker/internal/dialog"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
)

type dialogRequest = dialog.Request
type dialogReply = dialog.Reply
type dialogMessage = dialog.Message

type cardLink struct{ ID, Binding string }
type dialogRecord struct {
	Outbox                  string `json:",omitempty"`
	Review                  *reviewBinding
	Card                    cardLink
	Turn, Digest, Mode, Dir string
}

type inlineDialog struct {
	enqueue  func() error
	editSave func(string) error
	dialogDraft
	record           dialogRecord
	blocked          string
	cardUnavailable  bool
	root, guest, cwd string
	fresh            bool
	notice           string
	messages         []dialogMessage
	reply            dialogReply
	view             chatView
	scroll           int
	query            string
	help, searching  bool
}

var errChatBusy = errors.New("чат уже открыт в другом окне")

var turnPattern = regexp.MustCompile(`^[a-f0-9]{32}$`)
var cardPattern = regexp.MustCompile(`^task-[a-z0-9-]{1,48}$`)

func (chat *inlineDialog) store(record dialogRecord) error {
	path, err := chat.path()
	if err != nil {
		return err
	}
	data, err := json.Marshal(record)
	if err != nil {
		return err
	}
	tmp, err := (orchestratorStore{dir: chat.dir}).writeTemporary(".chat-*", data)
	if err != nil {
		return err
	}
	defer os.Remove(tmp)
	if err = os.Rename(tmp, path+".json"); err != nil {
		return err
	}
	chat.record = record
	return nil
}

func (chat *inlineDialog) open() (*os.File, error) {
	path, err := chat.path()
	if err != nil {
		return nil, err
	}
	lock, err := os.OpenFile(path+".lock", os.O_CREATE|os.O_RDWR|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return nil, err
	}
	failed := func(e error) (*os.File, error) { lock.Close(); return nil, e }
	if syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB) != nil {
		return failed(errChatBusy)
	}
	data, err := readRegular(path+".json", 128<<10, true)
	if err == nil {
		if json.Unmarshal(data, &chat.record) != nil || (chat.record.Turn != "" && !turnPattern.MatchString(chat.record.Turn)) || (chat.record.Card.ID != "" && !cardPattern.MatchString(chat.record.Card.ID)) {
			return failed(errors.New("повреждена запись чата"))
		}
	} else if !os.IsNotExist(err) {
		return failed(err)
	}
	value, err := chat.load()
	if err != nil {
		return failed(err)
	}
	chat.view.input = line{}.replace(value)
	return lock, nil
}

func newDialogID(dir string, instance os.FileInfo) (string, error) {
	info, err := os.Stat(dir)
	if err != nil || !os.SameFile(info, instance) {
		return "", errors.New("экземпляр ВМ изменился")
	}
	path := filepath.Join(dir, "new-claude-chat")
	existing, err := readRegular(path, 64, true)
	if err == nil && conversationID.Match(existing) {
		return string(existing), nil
	}
	if !os.IsNotExist(err) {
		return "", errors.New("не удалось восстановить новый чат")
	}
	id, err := newConversationID()
	if err != nil {
		return "", err
	}
	tmp, err := (orchestratorStore{dir: dir}).writeTemporary(".new-chat-*", []byte(id))
	if err != nil {
		return "", err
	}
	defer os.Remove(tmp)
	if err = os.Link(tmp, path); err != nil {
		return "", err
	}
	return id, nil
}

func (chat *inlineDialog) request(action, text string) dialogReply {
	if _, err := chat.path(); err != nil {
		return dialogReply{State: "refused", Reason: err.Error()}
	}
	req := dialogRequest{Action: action, Conversation: chat.id, Dir: chat.cwd, Prompt: text}
	if action != "history" {
		req.Turn = chat.record.Turn
		req.Dir = chat.record.Dir
	}
	if action == "allow" || action == "deny" {
		req.Ticket = chat.reply.Ticket
	}
	return chat.channel().Exchange(context.Background(), req)
}

func (chat *inlineDialog) channel() dialog.Channel {
	return dialog.Channel{Root: chat.root, VM: chat.guest}
}

func (chat *inlineDialog) history() {
	if chat.fresh {
		return
	}
	result := chat.request("history", "")
	if result.Messages != nil {
		chat.messages = result.Messages
	}
	chat.notice = plainText(result.Reason)
	chat.blocked = chat.notice
}

func digestPrompt(text string) string { return fmt.Sprintf("%x", sha256.Sum256([]byte(text))) }

func (chat *inlineDialog) send() error { return chat.submit(nil) }

func (chat *inlineDialog) submit(binding *reviewBinding) error {
	owner, err := gitChatOwner(chat.dir)
	if err != nil {
		return err
	}
	if owner != "" && owner != chat.id {
		return errors.New("ВМ закреплена за другим диалогом Git")
	}
	text := chat.view.input.text()
	if strings.TrimSpace(text) == "" {
		return errors.New("пустое сообщение")
	}
	if strings.HasPrefix(strings.TrimSpace(text), "/") {
		return errors.New("локальные команды не отправляются агенту")
	}
	record := chat.record
	if record.Turn == "" {
		if chat.blocked != "" {
			return errors.New(chat.blocked + " · Ctrl+R обновить")
		}
		id, err := newConversationID()
		if err != nil {
			return err
		}
		record.Review = binding
		record.Turn, record.Digest, record.Dir = strings.ReplaceAll(id, "-", ""), digestPrompt(text), chat.cwd
		if chat.enqueue != nil {
			record.Outbox = text
		}
		record.Mode = "resume"
		if chat.fresh {
			record.Mode = "new"
		}
		if err = chat.store(record); err != nil {
			return err
		}
	} else if chat.reply.State != "missing" || record.Digest != digestPrompt(text) {
		return errors.New("сначала проверьте предыдущий ход")
	}
	if record.Review != nil && binding == nil {
		screen := forgeScreen{teamUI: teamUI{root: chat.root}, chat: chat, target: record.Review.Target}
		view, err := screen.read()
		if err != nil || record.Review.valid(chat, view) != nil {
			if err = chat.store(dialogRecord{Card: record.Card}); err != nil {
				return err
			}
			if err = chat.updateInput(chat.view.input.reset()); err != nil {
				return err
			}
			return errors.New("повтор отменён, откройте /review заново")
		}
	}
	if chat.enqueue != nil {
		if err := chat.updateInput(chat.view.input.remember(text)); err != nil {
			return err
		}
		return chat.enqueue()
	}
	result := chat.request(record.Mode, text)
	if result.State == "refused" {
		if err := chat.store(dialogRecord{Card: record.Card}); err != nil {
			return err
		}
		chat.reply = result
		chat.notice = plainText(result.Reason)
		chat.blocked = chat.notice
		return nil
	}
	return chat.accept(result)
}

func (chat *inlineDialog) accept(reply dialogReply) error {
	if _, err := chat.path(); err != nil {
		return err
	}
	chat.reply = reply
	chat.notice = plainText(reply.Reason)
	switch reply.State {
	case "missing":
		chat.notice = "Ход не найден · Ctrl+S повторить с тем же ID"
		return nil
	case "refused", "unknown":
		return nil
	case "running", "permission", "done", "failed", "cancelled":
	default:
		return errors.New("гость не подтвердил состояние хода")
	}
	if reply.State == "permission" && (!turnPattern.MatchString(reply.Ticket) || reply.Text == "") {
		return errors.New("некорректный запрос разрешения")
	}
	text := chat.view.input.text()
	if chat.record.Outbox != "" {
		chat.messages = append(chat.messages, dialogMessage{Role: "user", Text: chat.record.Outbox})
	} else if digestPrompt(text) == chat.record.Digest && text != "" && reply.State != "failed" {
		if err := chat.save(""); err != nil {
			return err
		}
		chat.view.input = chat.view.input.remember(text)
		chat.messages = append(chat.messages, dialogMessage{Role: "user", Text: text})
	}
	if reply.State == "permission" || reply.State == "running" {
		if chat.record.Digest != "" {
			// После подтверждения доставки даже совпадающий текст уже относится к следующему ходу.
			record := chat.record
			record.Digest = ""
			record.Outbox = ""
			return chat.store(record)
		}
		return nil
	}
	if chat.record.Mode == "new" && reply.State != "failed" {
		path := filepath.Join(chat.dir, "new-claude-chat")
		if id, err := readRegular(path, 64, true); err == nil && string(id) == chat.id {
			if err = os.Remove(path); err != nil {
				return err
			}
		}
		chat.fresh = false
	}
	switch reply.State {
	case "done":
		if binding := chat.record.Review; binding != nil && binding.Clean != "" {
			if err := binding.save(chat, reply.Text); err != nil {
				return err
			}
		}
		chat.messages = append(chat.messages, dialogMessage{Role: "assistant", Text: reply.Text})
		if len(chat.messages) > 40 {
			chat.messages = chat.messages[len(chat.messages)-40:]
		}
	case "cancelled":
		chat.notice = "Ход прерван"
	}
	chat.scroll = 0
	chat.blocked = ""
	return chat.store(dialogRecord{Card: chat.record.Card})
}
