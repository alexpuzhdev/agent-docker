package main

import (
	"math"
	"strings"
	"testing"
)

// withColors включает палитру на время теста.
func withColors(t *testing.T) {
	t.Helper()
	previous := colors
	colors = palette{mode: colorTrue}
	t.Cleanup(func() { colors = previous })
}

// stripEscapes убирает управляющие последовательности, оставляя видимый текст.
func stripEscapes(text string) string {
	var builder strings.Builder
	escape := false
	for _, symbol := range text {
		switch {
		case escape:
			if (symbol >= 'a' && symbol <= 'z') || (symbol >= 'A' && symbol <= 'Z') {
				escape = false
			}
		case symbol == 27:
			escape = true
		default:
			builder.WriteRune(symbol)
		}
	}
	return builder.String()
}

func TestPaletteDisabledByDefault(t *testing.T) {
	if colors.accent("vm-01") != "vm-01" {
		t.Fatal("без включённой палитры текст не меняется")
	}
	t.Setenv("NO_COLOR", "1")
	t.Setenv("TERM", "xterm-256color")
	if newPalette().enabled() {
		t.Fatal("NO_COLOR запрещает раскраску")
	}
	t.Setenv("NO_COLOR", "")
	t.Setenv("TERM", "dumb")
	if newPalette().enabled() {
		t.Fatal("терминал dumb не поддерживает раскраску")
	}
}

func TestPaletteFallsBackToIndexedColors(t *testing.T) {
	// Терминал без поддержки 24 бит получает ближайший цвет из 256.
	indexed := palette{mode: colorIndexed}
	if got := indexed.accent("vm-01"); got != "\x1b[38;5;173mvm-01\x1b[0m" {
		t.Fatalf("получено %q", got)
	}
	if got := indexed.good("работает"); got != "\x1b[38;5;108mработает\x1b[0m" {
		t.Fatalf("получено %q", got)
	}
}

func TestPaintWrapsAndResets(t *testing.T) {
	withColors(t)
	painted := colors.good("работает")
	if painted != "\x1b[38;2;121;169;138mработает\x1b[0m" {
		t.Fatalf("получено %q", painted)
	}
	// Акцент — приглушённый коралловый: красный канал ведёт, синий ниже зелёного.
	if accent := colors.accent("vm-01"); accent != "\x1b[38;2;207;122;104mvm-01\x1b[0m" {
		t.Fatalf("получено %q", accent)
	}
	// Ошибка не сливается с акцентом: у неё другой цвет и в 256-цветном режиме.
	indexed := palette{mode: colorIndexed}
	if colors.bad("x") == colors.accent("x") || indexed.bad("x") == indexed.accent("x") {
		t.Fatal("ошибка и акцент должны различаться")
	}
	if colors.good("") != "" {
		t.Fatal("пустая строка не красится")
	}
}

// contrastRatio — отношение контраста по WCAG 2: от 1 до 21.
func contrastRatio(first, second tone) float64 {
	luminance := func(shade tone) float64 {
		channel := func(value int) float64 {
			linear := float64(value) / 255
			if linear <= 0.03928 {
				return linear / 12.92
			}
			return math.Pow((linear+0.055)/1.055, 2.4)
		}
		return 0.2126*channel(shade.red) + 0.7152*channel(shade.green) + 0.0722*channel(shade.blue)
	}
	lighter, darker := luminance(first), luminance(second)
	if lighter < darker {
		lighter, darker = darker, lighter
	}
	return (lighter + 0.05) / (darker + 0.05)
}

// Акцент, зелёный и ошибка читаются на тёмном фоне — и в 24 битах, и в
// ближайшем цвете 256-цветного режима; акцент держится и на светлом. Ошибка
// и акцент различаются оттенком, а индекс 256 цветов совпадает с ближайшим
// цветом куба, как у смешанных тонов перелива.
func TestPaletteReadableOnDarkBackground(t *testing.T) {
	dark, light := tone{red: 0x1E, green: 0x1E, blue: 0x1E}, tone{red: 0xFF, green: 0xFF, blue: 0xFF}
	levels := []int{0, 95, 135, 175, 215, 255}
	for name, shade := range map[string]tone{"акцент": toneAccent, "зелёный": toneGood, "ошибка": toneBad} {
		if ratio := contrastRatio(shade, dark); ratio < 3.5 || (name != "ошибка" && ratio < 4.5) {
			t.Fatalf("%s на тёмном фоне: контраст %.2f", name, ratio)
		}
		if nearest := shade.mix(shade, 0).indexed; nearest != shade.indexed {
			t.Fatalf("%s: индекс %d, ближайший в кубе %d", name, shade.indexed, nearest)
		}
		cube := tone{red: levels[(shade.indexed-16)/36], green: levels[(shade.indexed-16)/6%6],
			blue: levels[(shade.indexed-16)%6]}
		if ratio := contrastRatio(cube, dark); ratio < 3.5 {
			t.Fatalf("%s в 256 цветах на тёмном фоне: контраст %.2f", name, ratio)
		}
	}
	if ratio := contrastRatio(toneAccent, light); ratio < 3 {
		t.Fatalf("акцент на светлом фоне: контраст %.2f", ratio)
	}
	if toneAccent.indexed == toneBad.indexed || toneAccent.indexed == toneGood.indexed {
		t.Fatal("акцент совпал с ошибкой или успехом в 256 цветах")
	}
}

// Перелив: видимый текст и ширина не меняются, гребень — цвет акцента,
// вдали — приглушённый, а гребень за краем подписи красит её ровно. Без
// палитры (NO_COLOR, вывод не в терминал) текст остаётся чистым.
func TestShimmerKeepsTextAndFades(t *testing.T) {
	text := "читается история"
	if (palette{}).shimmer(text, 3) != text {
		t.Fatal("без палитры перелив не должен ничего добавлять")
	}
	withColors(t)
	painted := colors.shimmer(text, 3)
	if stripEscapes(painted) != text || visibleWidth(painted) != visibleWidth(text) {
		t.Fatalf("перелив исказил текст: %q", painted)
	}
	// Гребень на четвёртом символе «а»: он в цвете акцента, соседи — между
	// акцентом и приглушённым, дальше — приглушённый.
	if !strings.Contains(painted, colors.accent("а")) {
		t.Fatalf("на гребне нет цвета акцента: %q", painted)
	}
	if !strings.HasPrefix(painted, colors.muted("чи")) || !strings.HasSuffix(painted, colors.muted("тся история")) {
		t.Fatalf("вдали от гребня подпись должна быть приглушённой: %q", painted)
	}
	if outside := colors.shimmer(text, -10); outside != colors.muted(text) {
		t.Fatalf("гребень за краем: %q", outside)
	}
	if indexed := (palette{mode: colorIndexed}).shimmer(text, 3); stripEscapes(indexed) != text ||
		!strings.Contains(indexed, "\x1b[38;5;") {
		t.Fatalf("256 цветов: %q", indexed)
	}
}

func TestVisibleWidthIgnoresEscapes(t *testing.T) {
	withColors(t)
	if got := visibleWidth(colors.accent("vm-01")); got != 5 {
		t.Fatalf("ширина %d, ожидалось 5", got)
	}
	if got := visibleWidth("работает"); got != 8 {
		t.Fatalf("ширина %d, ожидалось 8", got)
	}
}

func TestTruncateKeepsColorAndClosesIt(t *testing.T) {
	withColors(t)
	short := truncate(colors.accent("vm-01"), 10)
	if short != colors.accent("vm-01") {
		t.Fatalf("короткая строка не меняется: %q", short)
	}
	long := truncate(colors.muted("очень длинная подсказка"), 10)
	if visibleWidth(long) != 10 {
		t.Fatalf("видимая ширина %d: %q", visibleWidth(long), long)
	}
	if !strings.HasSuffix(long, "\x1b[0m") {
		t.Fatalf("обрезанная строка должна закрывать цвет: %q", long)
	}
	if !strings.Contains(stripEscapes(long), "…") {
		t.Fatalf("обрезка отмечается многоточием: %q", long)
	}
}

func TestTableStaysAlignedWithColors(t *testing.T) {
	withColors(t)
	vms := []VM{
		{Name: "vm-01", StatusKnown: true, Proxy: true, GuestStatus: "Up 1 hour",
			Resources: &Resources{2, 4096, 12}},
		{Name: "vm-002", StatusKnown: true, Resources: &Resources{4, 8192, 40}},
	}
	table := renderList(vms)
	if !strings.Contains(table, "\x1b[") {
		t.Fatal("при включённой палитре таблица должна содержать цвет")
	}
	positions := make(map[int]bool)
	for _, line := range strings.Split(strings.TrimRight(table, "\n"), "\n") {
		positions[secondColumn(stripEscapes(line))] = true
	}
	if len(positions) != 1 {
		t.Fatalf("колонки разъехались из-за раскраски: %v", positions)
	}
}
