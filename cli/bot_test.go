package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"agent-docker/internal/botpanel"
)

func TestBotIsOptionalAndLocal(t *testing.T) {
	base := t.TempDir()
	t.Setenv("XDG_CONFIG_HOME", base)
	const panel = "Настроить подключение"
	t.Run("без параметров", func(t *testing.T) {
		act, err := parseArgs([]string{"bot"})
		if err != nil || act.kind != kindBot || act.vm != "" || act.target != "" || len(act.environment) != 0 {
			t.Fatal("команда привязана к гостю")
		}
		console, out, stderr := quietStreams("")
		if execute([]string{"bot", "не-печатать"}, console) != 2 || out.Len() != 0 ||
			strings.Contains(stderr.String(), "не-печатать") {
			t.Fatal("аргумент попал в вывод")
		}
	})
	t.Run("личный чат", func(t *testing.T) {
		frame := consoleKeys(t, "/bot\r", "\x1b", "/team\r", "\x1b", "\x04")
		if !strings.Contains(frame, panel) || !strings.Contains(frame, "Создать задачу") {
			t.Fatal("после Bot недоступна команда /team")
		}
	})
	t.Run("команда", func(t *testing.T) {
		frames := consoleKeys(t, "/team\r", "\r", "Демо", "\r", "Автор", "\r", "y", "\r",
			"/bot\r", "\x1b", "\x04")
		if !strings.Contains(frames, panel) || !strings.Contains(frames[strings.LastIndex(frames, clearFrame):], "Кому   Автор · vm-01") {
			t.Fatal("потерян получатель команды")
		}
	})
	t.Run("инструменты и черновик", func(t *testing.T) {
		keys := append([]string{"черновик стенда", "\x14"}, repeatKey("\x1b[B", len(chatToolsMenu)-1)...)
		frames := consoleKeys(t, append(keys, "\r", "\x1b", "\x04")...)
		_, rest, ok := strings.Cut(frames, panel)
		settings, _, _ := strings.Cut(rest, clearFrame)
		if !ok || strings.Contains(settings, "черновик стенда") ||
			!strings.Contains(frames[strings.LastIndex(frames, clearFrame):], "› черновик стенда") {
			t.Fatal("черновик перенесён в Bot или потерян")
		}
	})
	t.Run("список", func(t *testing.T) {
		result := driveMenu(t, "/", "bot\r", "\x1b", "/", "quit\r")
		if result.code != 0 || len(result.targets) != 0 || result.log != "" || !strings.Contains(result.output, panel) {
			t.Fatal("команда недоступна из списка или ушла гостю")
		}
	})
	t.Run("ошибочные аргументы", func(t *testing.T) {
		frame := consoleKeys(t, "/bot vm-01\r", "\x04")
		if !strings.Contains(frame, errBotArguments.Error()) || strings.Contains(frame, panel) {
			t.Fatal("аргументу разрешено выбрать цель")
		}
	})
	if _, err := os.Stat(filepath.Join(base, "agent-docker", "bot")); !os.IsNotExist(err) {
		t.Fatal("просмотр создал привязку")
	}
}

func TestBotRefusesRedirectAndCrossScreenKeys(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	console, out, stderr := quietStreams("")
	file, err := os.CreateTemp(t.TempDir(), "redirect")
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	redirect := console
	redirect.output = file
	feed := newKeyFeed(func() menuKey { t.Fatal("запрошен ввод"); return menuKey{} })
	if err := openBot(feed, redirect); err != nil || stderr.Len() == 0 {
		t.Fatal("перенаправление разрешено")
	}
	info, _ := file.Stat()
	if info.Size() != 0 {
		t.Fatal("данные записаны в перенаправленный stdout")
	}
	feed = newKeyFeed(func() menuKey { return menuKey{key: keyEscape} })
	feed.queue = []menuKey{{key: keyEnter}, {key: 'y'}, {key: keyEnter}}
	if err := openBot(feed, console); err != nil || strings.Contains(out.String(), "Порт панели Bot") || len(feed.queue) != 0 {
		t.Fatal("нажатия перешли между экранами")
	}
}

func TestBotFieldsAreEphemeral(t *testing.T) {
	for _, tc := range []struct {
		name string
		keys []string
		want string
	}{
		{"обычный ввод", []string{"Вопрос\r"}, "Вопрос"},
		{"вставка", []string{pasteBegin + "Воп", "рос" + pasteEnd + "y\r", "\r"}, "Вопрос"},
		{"части маркера", []string{"\x1b[", "200~Воп", "рос\x1b[20", "1~", "\r"}, "Вопрос"},
		{"несколько строк", []string{pasteBegin, "Текст\r", "строка", pasteEnd}, ""},
		{"длинная строка", []string{strings.Repeat("я", 1001)}, ""},
		{"переполнение", []string{pasteBegin, strings.Repeat("а", draftLimit), "y\r", pasteEnd}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			typeMenu(t, tc.keys...)
			console, _, _ := quietStreams("")
			b := botUI{ui: teamUI{feed: botKeys(byteKeys), console: console}}
			got, err := b.field("Тест", "Поле", "", botMessage)
			if (err == nil) != (tc.want != "") || got != tc.want {
				t.Fatal("поле приняло неправильный ввод")
			}
		})
	}
	typeMenu(t, pasteBegin, "y", "\r", pasteEnd, "\x1b")
	console, _, _ := quietStreams("")
	ui := teamUI{feed: botKeys(byteKeys), console: console}
	if err := ui.confirm("Согласие", []string{"Проверьте данные"}); !errors.Is(err, errCanceled) {
		t.Fatal("вставка подтвердила действие")
	}
}

func TestBotFramesAreBounded(t *testing.T) {
	var r botpanel.Run
	if err := json.Unmarshal([]byte(`{"phase":"answered","version":12,"generation":2,"result":{"text":"Добро\u001b]52;hello\u0007\u202e\nконец"}}`), &r); err != nil {
		t.Fatal(err)
	}
	for _, size := range [][2]int{{21, 5}, {40, 10}, {100, 14}} {
		w, h := size[0], size[1]
		view, _ := botFrame(r, "", false, false, false, false, 50, w, h)
		if strings.ContainsAny(view, "\a\u202e") || strings.Contains(view, "\x1b]") || !strings.Contains(view, "конец") {
			t.Fatal("некорректный вывод Bot")
		}
		rows := strings.Split(strings.TrimPrefix(view, clearFrame), "\r\n")
		if len(rows) != h {
			t.Fatal("высота экрана")
		}
		for _, row := range rows {
			if visibleWidth(row) > w {
				t.Fatalf("строка не поместилась: %q", row)
			}
		}
	}
	r.Phase = "unexpected"
	view, _ := botFrame(r, "", false, false, false, false, 0, 80, 12)
	if r.CanAnswer() || r.CanCancel() || strings.Contains(view, "конец") || !strings.Contains(view, "неизвестное состояние") {
		t.Fatal("неизвестная фаза раскрыла детали или дала права")
	}
}

func TestBotActivityEOFDoesNotHang(t *testing.T) {
	previous := inputReady
	inputReady = func(time.Duration) bool { return true }
	t.Cleanup(func() { inputReady = previous })
	read := make(chan struct{})
	feed := botKeys(func() menuKey {
		close(read)
		return menuKey{err: io.EOF}
	})
	console, _, _ := quietStreams("")
	b := botUI{ui: teamUI{feed: feed, console: console}}
	done := make(chan error, 1)
	go func() {
		done <- b.work("Проверка", false, func(ctx context.Context) error {
			<-read
			time.Sleep(20 * time.Millisecond)
			return ctx.Err()
		})
	}()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("выход из терминала во время запроса заблокировал завершение")
	}
}
