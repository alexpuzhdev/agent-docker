package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

type trackerCard struct {
	Binding     string
	ID          string
	Status      string
	Title       string
	Description string
}

func trackerScreen(root string, console streams) (string, error) {
	feed := newKeyFeed(byteKeys)
	notice := ""
	for {
		_, err := os.Stat(filepath.Join(stateRoot(root), "tracker", "kaiten.json"))
		items := []choiceItem{{"Настроить профиль", "JSON на хосте и скрытый ввод токена", "configure"}}
		if err == nil {
			items = append([]choiceItem{{"Предпросмотр", "прочитать одну карточку по алиасу", "preview"}}, items...)
		}
		screen := choiceScreen{title: "Kaiten / только чтение", header: []string{"Профиль хоста общий для всех ВМ. Карточка остаётся на хосте."}, items: items, notice: notice}
		index, err := screen.choose(feed, console)
		if err != nil || index < 0 {
			return "", err
		}
		notice = ""
		if items[index].target == "configure" {
			notice, err = configureTracker(root, console, feed)
		} else {
			notice, err = previewTracker(root, console, feed)
		}
		if err != nil {
			return "", err
		}
	}
}

func trackerInput(feed *keyFeed, console streams, label, hint string, hidden bool) (string, error) {
	state := line{}
	defer func() { clear(state.runes) }()
	for {
		_, width := terminalSize()
		fmt.Fprint(console.output, clearFrame, colors.accent("Kaiten / "+label), "\r\n\r\n",
			strings.Join(wrapText([]string{hint}, width), "\r\n"), "\r\n\r\n",
			fieldText(state, width-2, hidden, true), "\r\n\r\n", colors.muted("Enter продолжить   Esc назад"))
		pressed := feed.next()
		if pressed.err != nil || cancelKey(pressed.key) {
			return "", pressed.err
		}
		var event lineEvent
		state, event = state.apply(pressed.data)
		if event == eventSubmit {
			return strings.TrimSpace(state.text()), nil
		}
	}
}

func configureTracker(root string, console streams, feed *keyFeed) (string, error) {
	path, err := trackerInput(feed, console, "Файл настроек", "Абсолютный путь к JSON без токена. Формат указан в GUIDE.md.", false)
	if err != nil || path == "" {
		return "", err
	}
	if !filepath.IsAbs(path) {
		return "Укажите абсолютный путь к JSON.", nil
	}
	token, err := trackerInput(feed, console, "Токен", "Ввод скрыт. Токен хранится только на хосте.", true)
	if err != nil || token == "" {
		return "", err
	}
	confirm := choiceScreen{title: "Сохранить общий профиль Kaiten?", header: []string{clean(path), "Предыдущий профиль и токен будут заменены."}, items: []choiceItem{
		{"Отмена", "оставить прежние настройки", "cancel"},
		{"Сохранить", "записать профиль на хосте", "save"},
	}}
	index, err := confirm.choose(feed, console)
	if err != nil || index != 1 {
		return "", err
	}
	_, err = runTracker(root, console, feed, "configure", path, token)
	if err != nil {
		return err.Error(), nil
	}
	return "Профиль сохранён. Проверьте карточку по алиасу.", nil
}

func runTracker(root string, console streams, feed *keyFeed, operation, value, token string) ([]byte, error) {
	var output []byte
	read := operation != "configure"
	message := "сохранение профиля"
	if read {
		message = "чтение карточки"
	}
	err := runActivity(feed, console.output, func(line string) string { return "Kaiten / " + line }, read, []string{message}, func(ctx context.Context) error {
		deadline, cancel := context.WithTimeout(ctx, 25*time.Second)
		defer cancel()
		args := []string{"-E", "-s", "-B", "-m", "v2.host.tracker", operation}
		if !read {
			args = append(args, "--token-fd", "0")
		}
		if operation != "catalog" {
			args = append(args, "--", value)
		}
		cmd := exec.CommandContext(deadline, "python3", args...)
		cmd.Dir = root
		if !read {
			cmd.Stdin = strings.NewReader(token + "\n")
		}
		var err error
		output, err = cmd.Output()
		if deadline.Err() != nil {
			return errors.New("Истекло время ожидания шлюза Kaiten.")
		}
		if err != nil {
			if !read {
				return errors.New("Не удалось сохранить профиль. Проверьте JSON, токен и права на каталог.")
			}
			if exit, ok := err.(*exec.ExitError); ok && exit.ExitCode() == 1 {
				if reason := plainText(lastLine(exit.Stderr)); reason != "" {
					return errors.New(reason)
				}
			}
			return errors.New("Не удалось запустить шлюз Kaiten.")
		}
		return nil
	})
	return output, err
}

func previewTracker(root string, console streams, feed *keyFeed) (string, error) {
	alias, err := trackerInput(feed, console, "Предпросмотр", "Алиас из профиля, например task-1", false)
	if err != nil || alias == "" {
		return "", err
	}
	data, err := runTracker(root, console, feed, "preview", alias, "")
	if err == errCanceled {
		return "", nil
	}
	if err != nil {
		return err.Error(), nil
	}
	var card trackerCard
	if json.Unmarshal(data, &card) != nil || card.ID != alias || card.Status == "" || card.Title == "" {
		return "Ответ Kaiten не прошёл проверку.", nil
	}
	top := 0
	for {
		height, width := terminalSize()
		rows := wrapText(displayText(card.Title+"\n\n"+card.Description), width-1)
		room := height - 4
		top = min(max(0, len(rows)-room), top)
		heading := "Kaiten / " + plainText(card.ID) + " / " + plainText(card.Status)
		lines := []string{truncate(colors.accent(heading), width), ""}
		lines = append(lines, rows[top:min(top+room, len(rows))]...)
		lines = append(lines, "", truncate(colors.muted("Стрелки для прокрутки   Esc назад   Проверьте текст перед передачей."), width))
		fmt.Fprint(console.output, clearFrame+strings.Join(lines, "\r\n"))
		pressed := feed.next()
		if pressed.err != nil || cancelKey(pressed.key) {
			return "", pressed.err
		}
		switch pressed.key {
		case keyUp:
			top = max(0, top-1)
		case keyDown:
			top++
		}
	}
}
