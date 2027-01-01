package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"unicode/utf8"

	"agent-docker/internal/botpanel"
)

var errBotArguments = errors.New("/bot открывается без параметров")

// Экран получает только клавиши и терминал. Корень проекта, ВМ, история,
// черновики и настройки команды остаются у вызвавшего экрана.
type botUI struct {
	ui     teamUI
	client *botpanel.Client
}

func runBot(console streams) int {
	if !interactive() || !sameBotTerminal(console.output) {
		fmt.Fprintln(console.errors, "Для atrice bot нужен интерактивный терминал без перенаправления.")
		return 2
	}
	screen, err := openTerminal()
	if err != nil {
		fmt.Fprintln(console.errors, err)
		return 1
	}
	defer screen.cooked()
	screen.screen = console.output
	screen.enterScreen()
	defer screen.leaveScreen()
	if err = botScreen(console); err != nil && !errors.Is(err, io.EOF) {
		fmt.Fprintln(console.errors, "Ввод Bot прерван.")
		return 1
	}
	return 0
}

func sameBotTerminal(output io.Writer) bool {
	f, ok := output.(*os.File)
	if !ok {
		return true // тестовый экран в памяти
	}
	out, err := f.Stat()
	in, inputErr := os.Stdin.Stat()
	return err == nil && inputErr == nil && out.Mode()&os.ModeCharDevice != 0 && os.SameFile(in, out)
}

// В чате режим вставки уже включён. Входам из списка ВМ и CLI нужен свой.
func botScreen(console streams) error {
	fmt.Fprint(console.output, "\x1b[?2004h")
	defer fmt.Fprint(console.output, "\x1b[?2004l")
	return openBot(newKeyFeed(byteKeys), console)
}

func openBot(feed *keyFeed, console streams) error {
	if !sameBotTerminal(console.output) {
		fmt.Fprintln(console.errors, "Откройте Bot в одном терминале без перенаправления вывода.")
		return nil
	}
	if _, tty := console.output.(*os.File); tty {
		defer (&terminal{}).drain()
	}
	feed.queue = nil
	b := botUI{ui: teamUI{console: console, feed: botKeys(feed.read)}}
	for {
		saved, err := botpanel.Load()
		if err != nil {
			return b.notice(err)
		}
		options := []string{"Настроить подключение · локальная панель", "Как подключить Bot"}
		if saved.Port != 0 {
			options = []string{"Подключиться · " + botAddress(saved), "Изменить подключение", "Забыть подключение", "Как подключить Bot"}
		}
		i, err := b.ui.pick("AtriceBot · личные диалоги", options)
		if errors.Is(err, errCanceled) {
			return nil
		}
		if err != nil {
			return err
		}
		switch {
		case i == len(options)-1:
			err = b.ui.pages("Подключение AtriceBot", []string{
				"Запустите локальную панель AtriceBot 0.1.32 на этом компьютере.",
				"Укажите порт панели и её закрытый каталог --state-dir. Код входа читается из login.code только после подтверждения.",
				"Не вводите ключи, код или адрес ядра. Нужна обычная сессия владельца.",
				"В Bot не передаются данные ВМ, проект, черновики или вывод терминала.",
			}, false)
		case i == 2:
			if err = b.ui.confirm("Забыть подключение?", []string{botAddress(saved), "Локальная привязка будет удалена. История и запуски останутся в Bot."}); err == nil {
				err = botpanel.Forget(saved)
			}
		default:
			err = b.connect(saved, i == 1 || saved.Port == 0)
		}
		if err != nil && !errors.Is(err, errCanceled) {
			if errors.Is(err, io.EOF) {
				return err
			}
			if e := b.notice(err); e != nil {
				return e
			}
		}
	}
}

func (b *botUI) notice(err error) error {
	line := plainText(err.Error())
	if errors.Is(err, context.DeadlineExceeded) {
		line = "Истекло время ожидания. Проверьте локальную панель."
	}
	err = b.ui.pages("AtriceBot", []string{line}, false)
	if errors.Is(err, errCanceled) {
		return nil
	}
	return err
}

func botAddress(t botpanel.Target) string {
	s := "127.0.0.1:" + strconv.Itoa(t.Port)
	if t.Instance != "" {
		s += " · " + t.Instance + " · " + strconv.FormatInt(t.Epoch, 10)
	}
	return s
}

func (b *botUI) work(label string, read bool, f func(context.Context) error) error {
	// Набранное во время обмена не может подтвердить следующий экран.
	defer func() { b.ui.feed.queue = nil }()
	return runActivity(b.ui.feed, b.ui.console.output, func(status string) string {
		return colors.accent("AtriceBot") + "\r\n\r\n" + status
	}, read, []string{label}, f)
}

func (b *botUI) connect(saved botpanel.Target, bind bool) error {
	port, dir := saved.Port, saved.Directory
	if bind {
		if port == 0 {
			port = 8787
		}
		input, err := b.field("Порт панели Bot", "Только 127.0.0.1 · Ctrl+U очистить. Не вводите ключи.", strconv.Itoa(port), botPort)
		if err != nil {
			return err
		}
		port, err = strconv.Atoi(input)
		if err != nil || port < 1 || port > 65535 || strconv.Itoa(port) != input {
			return errors.New("укажите порт панели от 1 до 65535")
		}
		dir, err = b.field("Закрытый каталог панели", "Полный путь --state-dir. Не вставляйте код или токен. Ctrl+U очистить.", dir, botDir)
		if err != nil {
			return err
		}
		if !filepath.IsAbs(dir) {
			return botpanel.ErrFiles
		}
		dir = filepath.Clean(dir)
		if err = b.ui.confirm("Войти в локальную панель?", []string{
			"Панель · 127.0.0.1:" + strconv.Itoa(port), "Каталог · " + dir,
			"Одноразовый код из login.code будет передан только этой службе. Проверьте порт и каталог.",
		}); err != nil {
			return err
		}
	}
	var client *botpanel.Client
	err := b.work("Проверяю локальную панель", true, func(ctx context.Context) error {
		var e error
		client, e = botpanel.Open(ctx, port, dir, saved, bind)
		return e
	})
	if client != nil {
		defer client.Close()
	}
	if err != nil {
		return err
	}
	t := client.Target()
	if bind {
		rights := []string{"история"}
		for _, pair := range [][2]string{{"run.start", "вопросы"}, {"run.answer", "выбор"}, {"run.cancel", "отмена"}} {
			if client.Can(pair[0]) {
				rights = append(rights, pair[1])
			}
		}
		if err = b.ui.confirm("Сохранить подключение Bot?", []string{
			"Версия " + client.Build() + " · " + botAddress(t), "Ревизия · " + t.Revision,
			"Доступ · " + strings.Join(rights, ", "), "История откроется после подтверждения. Секреты не сохраняются.",
		}); err != nil {
			return err
		}
		if err = b.work("Проверяю и сохраняю привязку", false, client.Confirm); err != nil {
			return err
		}
	}
	b.client = client
	defer func() { b.client = nil }()
	return b.history("")
}

// Склеиваем части вставки до разбора клавиш. Даже отдельные порции с y,
// Enter или Esc внутри вставки не должны управлять навигацией и подтверждением.
func botKeys(read func() menuKey) *keyFeed {
	var raw string
	overflow := false
	return newKeyFeed(func() menuKey {
		k := read()
		if k.err != nil {
			return k
		}
		data := string(k.data)
		if raw == "" && !strings.HasPrefix(data, pasteBegin) && !(len(data) > 1 && strings.HasPrefix(pasteBegin, data)) {
			return k
		}
		raw += string(k.data)
		if !overflow && !strings.HasPrefix(raw, pasteBegin) && !strings.HasPrefix(pasteBegin, raw) {
			buf := []byte(raw)
			raw = ""
			return menuKey{key: decodeKey(buf), data: buf}
		}
		if start, _, done := strings.Cut(raw, pasteEnd); done {
			if overflow || len(start) > draftLimit+len(pasteBegin) {
				start = pasteBegin + "\n"
			}
			raw, overflow = "", false
			return menuKey{key: keyOther, data: []byte(start + pasteEnd)}
		}
		if len(raw) > draftLimit+len(pasteBegin)+len(pasteEnd) {
			raw, overflow = raw[len(raw)-len(pasteEnd):], true
		}
		return menuKey{key: keyOther}
	})
}

type botField int

const (
	botPort botField = iota
	botDir
	botMessage
)

// Поля без истории, автодополнения и сохранения черновика на диск.
func (b *botUI) field(title, hint, initial string, kind botField) (string, error) {
	state := line{}.replace(initial)
	limit := [...]int{botPort: 5, botDir: 4096, botMessage: 1000}[kind]
	for {
		_, w := terminalSize()
		mask := kind == botPort && strings.Trim(state.text(), "0123456789") != "" ||
			kind == botDir && !strings.HasPrefix(state.text(), "/")
		fmt.Fprint(b.ui.console.output, clearFrame, colors.accent(truncate(title, w)), "\r\n\r\n",
			strings.Join(wrapText([]string{hint}, w), "\r\n"), "\r\n", fieldText(state, max(1, w-2), mask, true),
			"\r\n", truncate("Enter продолжить   Esc отменить", w))
		k := b.ui.feed.next()
		if k.err != nil {
			return "", k.err
		}
		if cancelKey(k.key) {
			return "", errCanceled
		}
		var op lineEvent
		if text := string(k.data); strings.HasPrefix(text, pasteBegin) {
			raw := strings.TrimSuffix(strings.TrimPrefix(text, pasteBegin), pasteEnd)
			if !utf8.ValidString(raw) || plainText(raw) != raw {
				return "", errors.New("введите одну строку")
			}
			state = state.insert(raw)
		} else {
			state, op = state.apply(k.data)
		}
		if len(state.runes) > limit || !utf8.ValidString(state.text()) || plainText(state.text()) != state.text() {
			return "", fmt.Errorf("допустимо до %d печатных символов", limit)
		}
		if op == eventSubmit {
			return strings.TrimSpace(state.text()), nil
		}
	}
}

func (b *botUI) submit(cmd botpanel.Intent) (botpanel.Receipt, error) {
	var got botpanel.Receipt
	for {
		err := b.work("Жду квитанцию Bot", false, func(ctx context.Context) error {
			var e error
			got, e = b.client.Execute(ctx, cmd)
			return e
		})
		if !errors.Is(err, botpanel.ErrUncertain) {
			return got, err
		}
		if e := b.ui.confirm("Нет квитанции · повторить ту же команду?", []string{
			"Результат неизвестен. Повтор использует исходные данные, ключ и версию.",
			"Esc оставит команду без повтора. Сверьте историю до новой отправки.",
		}); e != nil {
			return botpanel.Receipt{}, e
		}
	}
}

// Номер строки действует только на показанной странице. Запросы идут по UUID.
func (b *botUI) history(thread string) error {
	var cursor, view string
	for {
		var threads botpanel.Page[botpanel.Thread]
		var runs botpanel.Page[botpanel.Row]
		err := b.work("Читаю историю Bot", true, func(ctx context.Context) error {
			var e error
			if thread == "" {
				threads, e = b.client.Threads(ctx, cursor, view)
			} else {
				runs, e = b.client.Runs(ctx, thread, cursor, view)
			}
			return e
		})
		if errors.Is(err, botpanel.ErrExpired) && cursor != "" {
			cursor, view = "", ""
			if e := b.notice(err); e != nil {
				return e
			}
			continue
		}
		if err != nil {
			return err
		}
		title := "Диалоги Bot · " + botAddress(b.client.Target())
		labels := []string{}
		next, revision := threads.Cursor, threads.View
		if thread == "" {
			for _, t := range threads.Items {
				labels = append(labels, t.ID[:8]+"  "+plainText(t.Title)+" · "+botPhase(t.Phase))
			}
		} else {
			title = "Диалог Bot · " + thread
			next, revision = runs.Cursor, runs.View
			for _, r := range runs.Items {
				labels = append(labels, r.ID[:8]+"  "+botPhase(r.Phase)+"  "+plainText(r.Summary))
			}
		}
		n := len(labels)
		if n == 0 {
			title = "Пока пусто · " + title
		}
		write, more := -1, -1
		if b.client.Can("run.start") {
			write = len(labels)
			if thread == "" {
				labels = append(labels, "Новый диалог · мои заметки")
			} else {
				labels = append(labels, "Задать вопрос в этом диалоге")
			}
		}
		if next != "" {
			more = len(labels)
			labels = append(labels, "Дальше · более ранние записи")
		}
		labels = append(labels, "Обновить с начала")
		i, err := b.ui.pick(title, labels)
		if errors.Is(err, errCanceled) {
			return nil
		}
		if err != nil {
			return err
		}
		cursor, view = "", ""
		switch {
		case i == more:
			cursor, view = next, revision
			continue
		case i == write:
			err = b.compose(thread)
		case i < n && thread == "":
			err = b.history(threads.Items[i].ID)
		case i < n:
			err = b.detail(runs.Items[i].ID, "")
		}
		if err == nil || errors.Is(err, errCanceled) {
			continue
		}
		if errors.Is(err, botpanel.ErrMissing) || errors.Is(err, botpanel.ErrConflict) || errors.Is(err, botpanel.ErrRejected) {
			if e := b.notice(err); e != nil {
				return e
			}
			continue
		}
		return err
	}
}

func (b *botUI) compose(thread string) error {
	if thread == "" {
		if err := b.ui.confirm("Создать диалог по своим заметкам?", []string{
			botAddress(b.client.Target()), "Только новый диалог в Bot. Вопрос отправляется отдельно.",
		}); err != nil {
			return err
		}
		cmd, err := b.client.NewThread()
		if err != nil {
			return err
		}
		got, err := b.submit(cmd)
		if err != nil {
			return err
		}
		return b.history(got.Thread)
	}
	text, err := b.field("Вопрос · только в Bot", "До 1000 символов. Контекст Atrice не прикладывается.", "", botMessage)
	if err != nil || text == "" {
		return err
	}
	cmd, err := b.client.Message(thread, text)
	if err != nil {
		return err
	}
	if err = b.ui.confirm("Отправить вопрос в Bot?", []string{
		botAddress(b.client.Target()), "Диалог · " + thread,
		"Используется модель и тариф Bot. Проверьте текст.", "", text,
	}); err != nil {
		return err
	}
	got, err := b.submit(cmd)
	if err != nil {
		return err
	}
	return b.detail(got.Run.ID, "Вопрос принят")
}
