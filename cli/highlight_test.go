package main

import (
	"strings"
	"testing"
	"time"
)

// Выбор во всех списках оформлен как в /settings: акцентом выделены маркер
// «>» и текст выбранного пункта, без фона, инверсии и добивки пробелами до
// края. Маркер остаётся и без цвета.

// goodText и accentText — начало текста в зелёном цвете статусов и в
// акценте, без сброса: сам текст может продолжаться в том же цвете.
func goodText(text string) string {
	return strings.TrimSuffix(colors.good(text), "\x1b[0m")
}

func accentText(text string) string {
	return strings.TrimSuffix(colors.accent(text), "\x1b[0m")
}

// lineWith — строка кадра, видимый текст которой содержит key.
func lineWith(t *testing.T, frame, key string) string {
	t.Helper()
	for _, line := range strings.Split(frame, "\r\n") {
		if strings.Contains(stripEscapes(line), key) {
			return line
		}
	}
	t.Fatalf("в кадре нет строки с %q:\n%s", key, stripEscapes(frame))
	return ""
}

// assertSelectedAs проверяет выбранную строку: она начинается с маркера и
// текста пункта в акценте, без фона и инверсии, а её видимый текст после
// маркера тот же, что у этой строки без выбора, — ни пробелов до края, ни
// других добавок.
func assertSelectedAs(t *testing.T, selected, unselected, accented string) {
	t.Helper()
	if !strings.HasPrefix(selected, accentText("> ")) {
		t.Fatalf("нет маркера в акценте: %q", selected)
	}
	if strings.Contains(selected, "\x1b[48;") || strings.Contains(selected, "\x1b[7m") {
		t.Fatalf("у выбранной строки фон или инверсия: %q", selected)
	}
	if accented != "" {
		if !strings.Contains(selected, colors.accent(accented)) {
			t.Fatalf("текст %q выбранного пункта не в акценте: %q", accented, selected)
		}
		if strings.Contains(unselected, colors.accent(accented)) {
			t.Fatalf("акцент на невыбранной строке: %q", unselected)
		}
	}
	if !strings.HasPrefix(stripEscapes(unselected), "  ") ||
		stripEscapes(selected)[2:] != stripEscapes(unselected)[2:] {
		t.Fatalf("выбор изменил текст строки:\n%q\n%q", stripEscapes(selected), stripEscapes(unselected))
	}
}

// /settings — эталон: выбранная подпись вместе с маркером в акценте,
// пояснение без раскраски; невыбранные подписи — обычным текстом.
func TestSettingsSelectionIsAccentedLabel(t *testing.T) {
	withColors(t)
	items := vmActions(VM{Name: "vm-01", Resources: &Resources{2, 4096, 12}, Proxy: true})
	for _, width := range []int{80, 24} {
		for cursor, item := range items {
			other := (cursor + 1) % len(items)
			selected := lineWith(t, renderChoice("настройки", items, cursor, "", width, 30), item.label)
			unselected := lineWith(t, renderChoice("настройки", items, other, "", width, 30), item.label)
			if !strings.HasPrefix(selected, accentText("> "+item.label)) ||
				strings.Contains(unselected, accentText(item.label)) {
				t.Fatalf("ширина %d: подпись %q не в акценте вместе с маркером: %q", width, item.label, selected)
			}
			// Подпись в акценте проверена выше вместе с маркером; пояснение у
			// выбранного пункта без раскраски, у невыбранного — приглушённое,
			// поэтому дальше сравнивается видимый текст.
			assertSelectedAs(t, selected, unselected, "")
		}
	}
}

// Список ВМ: маркер и имя выбранной ВМ в акценте, имена остальных —
// обычным текстом, статус выбранной в своём цвете. Обычная и узкая ширина.
func TestVMListSelectionAccentsName(t *testing.T) {
	withColors(t)
	vms := []VM{
		{Name: "vm-01", StatusKnown: true, Proxy: true, GuestStatus: "Up 1 hour", Resources: &Resources{2, 4096, 12}},
		{Name: "vm-02", Alias: "Проверка Git", StatusKnown: true, Proxy: true, Resources: &Resources{2, 4096, 12}},
	}
	for cursor, vm := range vms {
		for _, width := range []int{100, 30} {
			selected := lineWith(t, renderMenuWith(vms, cursor, width, 24, "/root", "", commandPrompt{}, time.Now()),
				vm.Name)
			unselected := lineWith(t, renderMenuWith(vms, 1-cursor, width, 24, "/root", "", commandPrompt{},
				time.Now()), vm.Name)
			assertSelectedAs(t, selected, unselected, vmLabel(vm))
			if cursor == 0 && width == 100 && !strings.Contains(selected, goodText("работает")) {
				t.Fatalf("статус выбранной ВМ потерял цвет: %q", selected)
			}
		}
	}
}

// Список сессий: то же оформление; статус online остаётся зелёным.
func TestSessionListSelectionAccentsName(t *testing.T) {
	withColors(t)
	vm := VM{Name: "vm-02", StatusKnown: true, GuestStatus: "Up 1 hour", Resources: &Resources{2, 4096, 12},
		Proxy: true, Live: &Live{State: liveLive, Sessions: []LiveSession{
			{Name: "first", Created: 1764000000, Attached: true, Command: "claude"},
			{Name: "second", Created: 1764000000, Command: "claude"}}}}
	now := time.Unix(1764003600, 0).UTC()
	for cursor, name := range []string{"first", "second"} {
		for _, width := range []int{80, 30} {
			selected := lineWith(t, renderSessions(vm, cursor, "", width, 24, now), name)
			unselected := lineWith(t, renderSessions(vm, 1-cursor, "", width, 24, now), name)
			assertSelectedAs(t, selected, unselected, name)
			if !strings.Contains(selected, goodText("online")) {
				t.Fatalf("статус выбранной сессии потерял цвет: %q", selected)
			}
		}
	}
}

// NO_COLOR: управляющих последовательностей нет, выбранный пункт отмечает
// маркер «>» во всех трёх списках.
func TestSelectionMarkerWithoutColors(t *testing.T) {
	vms := []VM{{Name: "vm-01", StatusKnown: true, Proxy: true, Resources: &Resources{2, 4096, 12}}}
	vm := VM{Name: "vm-02", StatusKnown: true, GuestStatus: "Up 1 hour", Live: &Live{State: liveLive,
		Sessions: []LiveSession{{Name: "first", Created: 1, Command: "claude"}}}}
	frames := map[string]string{
		"/settings": renderChoice("atrice — vm-01: настройки", vmActions(VM{Name: "vm-01"}), 1, "", 60, 20),
		"ВМ":        renderMenuWith(vms, 0, 60, 24, "/root", "", commandPrompt{}, time.Now()),
		"сессии":    renderSessions(vm, 0, "", 60, 24, time.Now()),
	}
	keys := map[string]string{"/settings": "> Имя в списке", "ВМ": "> vm-01", "сессии": "> online"}
	for name, frame := range frames {
		if strings.Contains(frame, "\x1b[") || !strings.Contains(frame, keys[name]) {
			t.Fatalf("%s без цвета:\n%s", name, frame)
		}
	}
}
