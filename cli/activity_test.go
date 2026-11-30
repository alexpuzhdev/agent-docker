package main

import (
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
	"unicode/utf8"
)

// Иконка движется только пока действие идёт: кадры в разные моменты
// различаются, а итог неподвижен и называет успех или ошибку.
func TestActivityMovesOnlyWhileRunning(t *testing.T) {
	start := time.Unix(1000, 0)
	state := startActivity(start, "первая", "вторая")
	frames := map[string]bool{}
	for step := 0; step < len(activityIcon); step++ {
		frames[state.line(start.Add(time.Duration(step)*activityFrame))] = true
	}
	if len(frames) < 3 {
		t.Fatalf("иконка не движется: %v", frames)
	}
	if !strings.Contains(state.line(start), "первая") ||
		!strings.Contains(state.line(start.Add(activityPhrase)), "вторая") {
		t.Fatal("короткие тексты не сменяются")
	}
	if !strings.Contains(state.line(start.Add(3*time.Second)), "3 с") {
		t.Fatal("нет прошедшего времени")
	}
	done := state.finish("готово", nil)
	if done.line(start) != done.line(start.Add(time.Hour)) || !strings.Contains(done.line(start), "✓ готово") {
		t.Fatalf("итог должен быть неподвижным: %q", done.line(start))
	}
	failed := state.finish("", errors.New("нет\x1b[31m ответа"))
	if line := failed.line(start); !strings.Contains(line, "✗ нет") || strings.Contains(line, "\x1b[31m") {
		t.Fatalf("ошибка показана неверно: %q", line)
	}
}

// Звёздочка пульсирует: из маленькой точки раскрывается до полной и тем же
// путём сжимается. Каждый кадр — один символ, поэтому строка индикатора не
// меняет ширину ни в цвете, ни без него, и подпись после иконки не прыгает.
func TestActivityStarPulsesWithoutWidthJump(t *testing.T) {
	count := len(activityIcon)
	distinct := map[string]bool{}
	for index, icon := range activityIcon {
		if utf8.RuneCountInString(icon) != 1 || visibleWidth(icon) != 1 {
			t.Fatalf("кадр %d %q шире одного символа", index, icon)
		}
		distinct[icon] = true
		if index > 0 && activityIcon[count-index] != icon {
			t.Fatalf("пульсация несимметрична: кадр %d %q, зеркальный %q", index, icon, activityIcon[count-index])
		}
	}
	if len(distinct) < 4 || activityIcon[0] == activityIcon[count/2] {
		t.Fatalf("звёздочка не раскрывается: %v", activityIcon)
	}
	for _, colored := range []bool{false, true} {
		if colored {
			withColors(t)
			screenMotion = true
			t.Cleanup(func() { screenMotion = false })
		}
		start := time.Unix(1000, 0)
		state := startActivity(start, "опрашивается канал")
		width := -1
		for step := 0; step < count; step++ {
			line := state.line(start.Add(time.Duration(step) * activityFrame))
			if width >= 0 && visibleWidth(line) != width {
				t.Fatalf("ширина строки скачет: %d и %d (%q)", width, visibleWidth(line), line)
			}
			width = visibleWidth(line)
		}
	}
}

// Перелив подписи идёт только пока действие выполняется и только там, где
// кадры перерисовываются на месте. Итог после действия неподвижен и без
// перелива; в обычном экране подпись — ровный текст, чтобы прокрутка
// оставалась чистой.
func TestCaptionShimmersOnlyWhileRunning(t *testing.T) {
	withColors(t)
	start := time.Unix(1000, 0)
	state := startActivity(start, "опрашивается канал")
	if line := state.line(start.Add(3 * activityFrame)); !strings.Contains(line, " опрашивается канал") {
		t.Fatalf("без движения подпись должна быть ровной: %q", line)
	}
	screenMotion = true
	t.Cleanup(func() { screenMotion = false })
	frames := map[string]bool{}
	for step := 0; step < 12; step++ {
		line := state.line(start.Add(time.Duration(step) * activityFrame))
		if !strings.Contains(stripEscapes(line), "опрашивается канал") {
			t.Fatalf("перелив исказил подпись: %q", line)
		}
		frames[line] = true
	}
	if len(frames) < 6 {
		t.Fatalf("перелив не бежит: %d разных кадров", len(frames))
	}
	done := state.finish("статусы обновлены", nil)
	if done.line(start) != done.line(start.Add(time.Hour)) || done.line(start) != colors.good("✓ статусы обновлены") {
		t.Fatalf("итог должен быть неподвижным и без перелива: %q", done.line(start))
	}
	// NO_COLOR: палитра выключена — ни иконка, ни подпись не красятся.
	colors = palette{}
	if line := state.line(start.Add(5 * activityFrame)); line != stripEscapes(line) {
		t.Fatalf("без палитры в строке есть управляющие последовательности: %q", line)
	}
}

// fakeFeed — клавиши для runActivity: ввод считается пришедшим сразу.
// Счётчик показывает, сколько чтений начато: висящих после действия быть не
// должно.
func fakeFeed(t *testing.T, keys ...string) (*keyFeed, *atomic.Int32) {
	t.Helper()
	saved := inputReady
	position := 0
	reads := &atomic.Int32{}
	inputReady = func(time.Duration) bool {
		time.Sleep(time.Millisecond)
		return position < len(keys)
	}
	t.Cleanup(func() { inputReady = saved })
	return newKeyFeed(func() menuKey {
		reads.Add(1)
		if position >= len(keys) {
			return menuKey{err: io.EOF}
		}
		position++
		return menuKey{key: decodeKey([]byte(keys[position-1]))}
	}), reads
}

// Esc прерывает отменяемое действие: контекст работы отменён, итог — отмена,
// а обычные клавиши, нажатые до неё, не теряются и достаются экрану.
func TestActivityCancelStopsWorkAndKeepsTypedKeys(t *testing.T) {
	feed, reads := fakeFeed(t, "j", "\x1b")
	stopped := make(chan struct{})
	err := runActivity(feed, io.Discard, func(line string) string { return line }, true, []string{"ждём"},
		func(ctx context.Context) error {
			<-ctx.Done()
			close(stopped)
			return nil
		})
	if !errors.Is(err, errCanceled) {
		t.Fatalf("ожидалась отмена, получено %v", err)
	}
	select {
	case <-stopped:
	case <-time.After(time.Second):
		t.Fatal("работа не получила отмену")
	}
	if event := feed.next(); event.key != 'j' {
		t.Fatalf("набранная клавиша потерялась: %q", event.key)
	}
	if reads.Load() != 2 {
		t.Fatalf("после действия осталось лишнее чтение: %d", reads.Load())
	}
}

// Буквы опрос не прерывают: прежняя q (и русская й на той же клавише)
// отменяла действие. Теперь работа доходит до конца, а буквы в том же
// порядке достаются экрану, где тоже ничего не делают.
func TestActivityLettersDoNotCancel(t *testing.T) {
	letters := []string{"q", "й", "Q", "Й", "j", "о"}
	feed, reads := fakeFeed(t, letters...)
	err := runActivity(feed, io.Discard, func(line string) string { return line }, true, []string{"ждём"},
		func(ctx context.Context) error {
			deadline := time.Now().Add(time.Second)
			for reads.Load() < int32(len(letters)) && time.Now().Before(deadline) && ctx.Err() == nil {
				time.Sleep(time.Millisecond)
			}
			return ctx.Err()
		})
	if err != nil {
		t.Fatalf("буквы прервали действие: %v", err)
	}
	for _, letter := range letters {
		if event := feed.next(); event.key != []rune(letter)[0] {
			t.Fatalf("буква %q потерялась или пришла не по порядку: %q", letter, event.key)
		}
	}
}

// Запись настройки не прерывается: Esc объясняется в строке индикатора, а
// итогом остаётся ответ самой работы — здесь её ошибка.
func TestActivityNotCancelableFinishesWork(t *testing.T) {
	feed, _ := fakeFeed(t, "\x1b")
	output := &lockedBuffer{}
	release := make(chan struct{})
	go func() {
		for !strings.Contains(output.String(), "нельзя прервать") {
			time.Sleep(time.Millisecond)
		}
		close(release)
	}()
	err := runActivity(feed, output, func(line string) string { return line }, false, []string{"пишем"},
		func(ctx context.Context) error {
			select {
			case <-release:
			case <-time.After(3 * time.Second):
			}
			if ctx.Err() != nil {
				return ctx.Err()
			}
			return errors.New("отказ шлюза")
		})
	if err == nil || err.Error() != "отказ шлюза" {
		t.Fatalf("ожидался итог работы, получено %v", err)
	}
}

// Тики перерисовывают кадр на месте: без очистки экрана, а значит без
// мигания и без кадров в прокрутке. Без альтернативного экрана тиков нет.
func TestActivityTicksRepaintInPlace(t *testing.T) {
	feed, _ := fakeFeed(t)
	for _, motion := range []bool{false, true} {
		screenMotion = motion
		output := &lockedBuffer{}
		runActivity(feed, output, func(line string) string { return "заголовок\r\n" + line }, true, nil,
			func(context.Context) error { time.Sleep(4 * activityFrame); return nil })
		text := output.String()
		if strings.Count(text, "\x1b[2J") != 1 {
			t.Fatalf("очистка экрана должна быть одна, первым кадром: %q", text)
		}
		ticks := strings.Count(text, "\x1b[H") - 1
		if motion && ticks < 2 || !motion && ticks != 0 {
			t.Fatalf("анимация %v: тиков %d", motion, ticks)
		}
	}
	screenMotion = false
}

// Отмена опроса останавливает всю цель вместе с её дочерними процессами:
// раньше завершался бы только bash, а docker compose exec под ним — нет.
func TestCaptureCancelKillsWholeTarget(t *testing.T) {
	root := t.TempDir()
	if err := os.MkdirAll(filepath.Join(root, "v2"), 0o700); err != nil {
		t.Fatal(err)
	}
	pidFile := filepath.Join(root, "child.pid")
	script := "#!/bin/bash\nsleep 30 &\necho $! > " + pidFile + "\nwait\n"
	if err := os.WriteFile(filepath.Join(root, marker), []byte(script), 0o700); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	go func() {
		for {
			if _, err := os.Stat(pidFile); err == nil {
				cancel()
				return
			}
			time.Sleep(5 * time.Millisecond)
		}
	}()
	started := time.Now()
	_, err := captureManageContext(ctx, root, "vm-sessions-check", map[string]string{"VM": "vm-01"}, time.Minute)
	if !errors.Is(err, errCanceled) || time.Since(started) > 5*time.Second {
		t.Fatalf("отмена не сработала: %v за %v", err, time.Since(started))
	}
	data, _ := os.ReadFile(pidFile)
	pid, _ := strconv.Atoi(strings.TrimSpace(string(data)))
	deadline := time.Now().Add(2 * time.Second)
	for syscall.Kill(pid, 0) == nil {
		if time.Now().After(deadline) {
			t.Fatalf("дочерний процесс цели %d пережил отмену", pid)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// Esc во время опроса экрана сессий возвращает в список, не дожидаясь
// канала, а прерванный опрос не попадает в кэш.
func TestSessionsProbeCanBeCanceled(t *testing.T) {
	root, _ := runningGuest(t, liveFixture(liveLive, liveTwoSessions))
	script, err := os.ReadFile(filepath.Join(root, marker))
	if err != nil {
		t.Fatal(err)
	}
	slow := strings.Replace(string(script), "if test \"$1\" = vm-sessions-check; then\n",
		"if test \"$1\" = vm-sessions-check; then\n  sleep 30\n", 1)
	if err := os.WriteFile(filepath.Join(root, marker), []byte(slow), 0o700); err != nil {
		t.Fatal(err)
	}
	savedReady, savedKey := inputReady, readMenuKey
	inputReady = func(time.Duration) bool { time.Sleep(50 * time.Millisecond); return true }
	readMenuKey = func() (rune, error) { return keyEscape, nil }
	t.Cleanup(func() { inputReady, readMenuKey = savedReady, savedKey })
	quiet := streams{errors: io.Discard, output: io.Discard}
	started := time.Now()
	target, _, err := sessionsScreen(root, "vm-01", streams{output: io.Discard, errors: io.Discard}, quiet)
	if err != nil || target != "" || time.Since(started) > 10*time.Second {
		t.Fatalf("цель %q, ошибка %v, за %v", target, err, time.Since(started))
	}
	if _, cached := channelCache.lookup(root, "vm-01", time.Now()); cached {
		t.Fatal("прерванный опрос попал в кэш")
	}
}

// lockedBuffer — вывод, который тест читает, пока действие в него пишет.
type lockedBuffer struct {
	mutex sync.Mutex
	data  strings.Builder
}

func (buffer *lockedBuffer) Write(data []byte) (int, error) {
	buffer.mutex.Lock()
	defer buffer.mutex.Unlock()
	return buffer.data.Write(data)
}

func (buffer *lockedBuffer) String() string {
	buffer.mutex.Lock()
	defer buffer.mutex.Unlock()
	return buffer.data.String()
}
