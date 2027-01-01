package main

import (
	"context"
	"io"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

// Индикатор долгого действия: своя иконка Atrice — пульсирующая звёздочка, —
// и короткие фразы о том, что сейчас происходит, по которым бежит мягкий
// перелив. Звёздочка из маленькой точки раскрывается до полной и снова
// сжимается. Каждый кадр — один символ шириной в одну клетку: в таблице East
// Asian Width они нейтральные (не «двусмысленные», которые в CJK-терминалах
// занимают две клетки) и без эмодзи-начертания, поэтому строка при пульсации
// не меняет ширину. Иконка и перелив движутся только пока действие идёт;
// завершённое показывает неподвижный итог: успех или ошибку. Индикатор ничего
// не опрашивает сам: кадры зависят только от времени, поэтому тик анимации не
// добавляет вызовов docker.
var activityIcon = []string{"⋅", "∗", "✢", "✻", "✢", "∗"}

const (
	// activityFrame — шаг иконки; activityPhrase — сколько держится фраза.
	activityFrame  = 150 * time.Millisecond
	activityPhrase = 2 * time.Second
)

// activity — состояние одного долгого действия.
type activity struct {
	phrases []string
	started time.Time
	done    bool
	// failure — текст ошибки; result — итог успеха. Показывается одно из них.
	failure string
	result  string
}

func startActivity(now time.Time, phrases ...string) activity {
	return activity{phrases: phrases, started: now}
}

// finish закрепляет итог: после него кадр больше не меняется.
func (state activity) finish(result string, err error) activity {
	state.done = true
	if err != nil {
		state.failure = clean(err.Error())
	} else {
		state.result = result
	}
	return state
}

// line — строка индикатора в момент now.
func (state activity) line(now time.Time) string {
	if state.done {
		if state.failure != "" {
			return colors.bad("✗ " + state.failure)
		}
		return colors.good("✓ " + state.result)
	}
	elapsed := now.Sub(state.started)
	if elapsed < 0 {
		elapsed = 0
	}
	frame := int(elapsed / activityFrame)
	icon := activityIcon[frame%len(activityIcon)]
	phrase := ""
	if len(state.phrases) > 0 {
		phrase = state.phrases[int(elapsed/activityPhrase)%len(state.phrases)]
	}
	text := colors.accent(icon) + " " + caption(phrase, frame)
	if seconds := int(elapsed / time.Second); seconds > 0 {
		text += colors.muted(" " + strconv.Itoa(seconds) + " с")
	}
	return text
}

// caption — подпись идущего действия. Перелив бежит по ней только там, где
// кадры перерисовываются на месте (screenMotion): в обычном экране и в
// прокрутке подпись остаётся ровным текстом. Гребень проходит подпись по
// символу за кадр и после неё делает паузу в shimmerPause кадров.
func caption(phrase string, frame int) string {
	if !screenMotion {
		return phrase
	}
	cycle := utf8.RuneCountInString(phrase) + 2*shimmerReach + shimmerPause
	return colors.shimmer(phrase, frame%cycle-shimmerReach)
}

// shimmerPause — сколько кадров гребня не видно между проходами.
const shimmerPause = 8

// screenMotion разрешает анимацию. Его включает меню, когда кадры рисуются в
// альтернативном экране: там перерисовка не уходит в прокрутку терминала. В
// обычном экране и в тестах индикатор показывается неподвижным.
var screenMotion = false

// repaint перерисовывает кадр поверх прежнего без очистки экрана: курсор
// уходит в начало, каждая строка дочищается до конца, остаток экрана
// стирается. Кадр не выше окна, поэтому ни одна строка не попадает в
// прокрутку, а очистки, от которой экран мигает, на тике нет.
func repaint(output io.Writer, frame string) {
	output.Write([]byte("\x1b[H" + strings.ReplaceAll(frame, "\r\n", "\x1b[K\r\n") + "\x1b[K\x1b[J"))
}

// inputReady ждёт ввода не дольше wait, не читая его. Отдельная переменная
// нужна тестам: они подают клавиши без терминала.
var inputReady = stdinReady

// keyFeed — клавиши одного экрана. Пока идёт действие, клавиши читаются,
// только когда ввод уже пришёл, и не нужная действию клавиша откладывается
// экрану. Висящего чтения после действия не остаётся: экран может сразу
// уйти в сессию, и такое чтение отняло бы её первое нажатие.
type keyFeed struct {
	read  func() menuKey
	queue []menuKey
}

func newKeyFeed(read func() menuKey) *keyFeed {
	return &keyFeed{read: read}
}

// runeKeys читает клавиши экранов списка: так их подменяют тесты.
func runeKeys() menuKey {
	key, err := readMenuKey()
	return menuKey{key: key, err: err}
}

// byteKeys читает ввод экранов с полями ввода вместе с байтами.
func byteKeys() menuKey {
	data, err := readMenuInput()
	return menuKey{key: decodeKey(data), data: data, err: err}
}

// next — следующая клавиша: сначала отложенные, затем из терминала.
func (feed *keyFeed) next() menuKey {
	if len(feed.queue) > 0 {
		event := feed.queue[0]
		feed.queue = feed.queue[1:]
		return event
	}
	return feed.read()
}

// watch читает клавиши, пока не закрыт stop. Закрытый ввод заканчивает
// чтение: повторять его бессмысленно, а экран получит ошибку в свой черёд.
func (feed *keyFeed) watch(stop <-chan struct{}, keys chan<- menuKey) {
	defer close(keys)
	for {
		select {
		case <-stop:
			return
		default:
		}
		if !inputReady(activityFrame) {
			continue
		}
		event := feed.read()
		select {
		case keys <- event:
		case <-stop:
			feed.queue = append(feed.queue, event)
			return
		}
		if event.err != nil {
			return
		}
	}
}

// cancelKey — клавиши, которыми прерывают действие: те же, что закрывают экран.
// Буквы действие не прерывают, а откладываются экрану.
func cancelKey(key rune) bool {
	switch key {
	case keyEscape, keyDetach, keyInterrupt, keyEndOfStream:
		return true
	}
	return false
}

// errCanceled — действие прервано пользователем.
var errCanceled = context.Canceled

// runActivity выполняет work, показывая индикатор строкой draw(line). Пока
// действие идёт, клавиши читаются: прерывающая отменяет контекст действия,
// если оно это допускает, остальные откладываются экрану. Возвращает итог
// work или errCanceled. Неотменяемое действие (запись настройки) доводится до
// конца, а нажатие отмены объясняется в строке индикатора.
func runActivity(feed *keyFeed, output io.Writer, draw func(string) string, cancelable bool,
	phrases []string, work func(context.Context) error) error {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	state := startActivity(time.Now(), phrases...)
	finished := make(chan error, 1)
	go func() { finished <- work(ctx) }()
	stop := make(chan struct{})
	keys := make(chan menuKey)
	go feed.watch(stop, keys)
	// Чтение клавиш останавливается до возврата: после действия ввод
	// принадлежит экрану целиком.
	defer func(remaining <-chan menuKey) {
		close(stop)
		for event := range remaining {
			feed.queue = append(feed.queue, event)
		}
	}(keys) // При EOF ветка select отключает чтение, присваивая keys = nil.
	output.Write([]byte(clearFrame + draw(state.line(time.Now()))))
	var tick <-chan time.Time
	if screenMotion {
		ticker := time.NewTicker(activityFrame)
		defer ticker.Stop()
		tick = ticker.C
	}
	canceled := false
	for {
		select {
		case err := <-finished:
			if canceled {
				return errCanceled
			}
			return err
		case <-tick:
			repaint(output, draw(state.line(time.Now())))
		case event, open := <-keys:
			if !open {
				keys = nil
				continue
			}
			if event.err != nil || canceled || !cancelKey(event.key) {
				// Закрытый ввод — не отмена: действие доводится до конца. Он,
				// как и обычная клавиша, откладывается экрану.
				feed.queue = append(feed.queue, event)
				continue
			}
			if !cancelable {
				state.phrases = []string{"запись нельзя прервать, дождитесь итога"}
				repaint(output, draw(state.line(time.Now())))
				continue
			}
			canceled = true
			cancel()
			state.phrases = []string{"отменяется…"}
			repaint(output, draw(state.line(time.Now())))
		}
	}
}
