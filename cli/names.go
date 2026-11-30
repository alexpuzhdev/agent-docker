package main

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"unicode/utf8"
)

// Имена сессий Claude. При создании имя задаётся штатно, claude --name, и
// Claude Code хранит его в своём транскрипте. Переименовать сессию извне
// установленный Claude Code не даёт (только /rename внутри неё), а
// транскрипты Atrice не редактирует. Поэтому переименование из Atrice — это
// подпись на хосте, в каталоге ВМ, по точному идентификатору разговора. Гостю
// она не нужна: подключение и resume по-прежнему идут по идентификатору.
const (
	sessionNamesFile = "session-names.json"
	sessionNameLimit = 48
	// labelCreated — имя, заданное при создании: его же получил claude --name.
	// Если пользователь потом сменит имя внутри Claude (/rename), видно будет
	// штатное. labelRenamed — переименование из Atrice: оно главнее штатного.
	labelCreated = "create"
	labelRenamed = "rename"
)

// sessionLabel — подпись одного разговора.
type sessionLabel struct {
	Name   string `json:"name"`
	Origin string `json:"origin"`
	// Session — сессия tmux, в которой разговор создан. По ней подпись
	// находится, пока гость ещё не записал транскрипт и разговора нет в
	// истории.
	Session string `json:"session,omitempty"`
}

// validSessionName — до 48 печатных символов; пустое имя тоже допустимо и
// означает «без имени».
func validSessionName(name string) bool {
	return utf8.ValidString(name) && clean(name) == name && utf8.RuneCountInString(name) <= sessionNameLimit
}

// readSessionLabels читает подписи ВМ. Испорченный файл не роняет экран: он
// читается как отсутствие подписей, а следующая запись заменит его целиком.
func readSessionLabels(dir string) map[string]sessionLabel {
	labels := map[string]sessionLabel{}
	content, err := os.ReadFile(filepath.Join(dir, sessionNamesFile))
	if err != nil {
		return labels
	}
	var stored map[string]sessionLabel
	if json.Unmarshal(content, &stored) != nil {
		return labels
	}
	for id, label := range stored {
		if conversationID.MatchString(id) && validSessionName(label.Name) && label.Name != "" &&
			(label.Origin == labelCreated || label.Origin == labelRenamed) &&
			(label.Session == "" || tmuxSessionName.MatchString(label.Session)) {
			labels[id] = label
		}
	}
	return labels
}

// writeSessionLabel записывает или, при nil, снимает подпись разговора.
// Запись атомарная: временный файл рядом и переименование.
func writeSessionLabel(dir, id string, label *sessionLabel) error {
	if info, err := os.Stat(dir); err != nil || !info.IsDir() {
		return os.ErrNotExist
	}
	labels := readSessionLabels(dir)
	if label == nil {
		if _, known := labels[id]; !known {
			return nil
		}
		delete(labels, id)
	} else {
		labels[id] = *label
	}
	content, err := json.MarshalIndent(labels, "", "  ")
	if err != nil {
		return err
	}
	draft, err := os.CreateTemp(dir, "."+sessionNamesFile+".*")
	if err != nil {
		return err
	}
	defer os.Remove(draft.Name())
	if _, err := draft.Write(append(content, '\n')); err != nil {
		draft.Close()
		return err
	}
	if err := draft.Close(); err != nil {
		return err
	}
	return os.Rename(draft.Name(), filepath.Join(dir, sessionNamesFile))
}

// newConversationID — идентификатор нового разговора (UUID v4). Его получает
// claude --session-id, поэтому имя с первой секунды привязано к точному
// разговору, а не к порядковому номеру строки.
func newConversationID() (string, error) {
	raw := make([]byte, 16)
	if _, err := rand.Read(raw); err != nil {
		return "", err
	}
	raw[6] = raw[6]&0x0f | 0x40
	raw[8] = raw[8]&0x3f | 0x80
	text := hex.EncodeToString(raw)
	return text[:8] + "-" + text[8:12] + "-" + text[12:16] + "-" + text[16:20] + "-" + text[20:], nil
}

// newTmuxName — имя новой сессии tmux в формате manage.sh.
func newTmuxName() (string, error) {
	raw := make([]byte, 8)
	if _, err := rand.Read(raw); err != nil {
		return "", err
	}
	return "claude-" + hex.EncodeToString(raw), nil
}

// itemID — точный разговор строки: из истории или из подписи по сессии.
func (item sessionItem) itemID() string {
	if item.conversation != nil {
		return item.conversation.ID
	}
	return item.labelID
}

// itemName — имя строки и откуда оно: переименование Atrice главнее
// штатного имени Claude, а имя при создании уступает штатному, если его
// потом сменили внутри Claude.
func (item sessionItem) itemName(labels map[string]sessionLabel) (string, string) {
	label, labelled := labels[item.itemID()]
	native := ""
	if item.conversation != nil {
		native = item.conversation.Name
	}
	switch {
	case labelled && label.Origin == labelRenamed:
		return label.Name, "подпись Atrice"
	case native != "":
		return native, "имя Claude"
	case labelled:
		return label.Name, "имя при создании"
	}
	return "", ""
}

// trimName приводит набранное имя к виду хранения.
func trimName(text string) string {
	return strings.TrimSpace(text)
}
