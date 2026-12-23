package main

import (
	"math"
	"os"
	"strconv"
	"strings"
)

// Собственная палитра вывода: приглушённый коралловый акцент, серый для
// второстепенного текста, спокойный шалфейно-зелёный для успеха и статуса
// online и малиновый для ошибок — он уходит в холодную сторону, чтобы ошибка
// не сливалась с акцентом. Акцент и зелёный одинаково приглушены и потому
// сочетаются; на тёмном фоне (#1E1E1E) их контраст по WCAG не ниже 4,5:1,
// на светлом акцент держит 3:1.
var (
	toneAccent = tone{0xCF, 0x7A, 0x68, 173}
	toneMuted  = tone{0x8A, 0x85, 0x78, 102}
	toneGood   = tone{0x79, 0xA9, 0x8A, 108}
	toneBad    = tone{0xC9, 0x4F, 0x7C, 168}
)

// tone — цвет палитры: точное значение и ближайший индекс 256-цветного
// режима для терминалов без поддержки 24 бит.
type tone struct {
	red, green, blue int
	indexed          int
}

// Режимы вывода цвета.
const (
	colorNone = iota
	colorIndexed
	colorTrue
)

// colors — палитра вывода. По умолчанию выключена, поэтому тесты и любой
// неинтерактивный вызов получают чистый текст.
var colors palette

// palette хранит выбранный режим раскраски.
type palette struct {
	mode int
}

// newPalette выбирает режим: цвет уместен только в терминале и только если
// пользователь его не запретил.
func newPalette() palette {
	if os.Getenv("NO_COLOR") != "" {
		return palette{}
	}
	if term := os.Getenv("TERM"); term == "" || term == "dumb" {
		return palette{}
	}
	info, err := os.Stdout.Stat()
	if err != nil || info.Mode()&os.ModeCharDevice == 0 {
		return palette{}
	}
	colorTerm := strings.ToLower(os.Getenv("COLORTERM"))
	if strings.Contains(colorTerm, "truecolor") || strings.Contains(colorTerm, "24bit") {
		return palette{mode: colorTrue}
	}
	return palette{mode: colorIndexed}
}

// enabled сообщает, красится ли вывод.
func (colors palette) enabled() bool {
	return colors.mode != colorNone
}

// paint оборачивает текст в цвет палитры.
func (colors palette) paint(shade tone, text string) string {
	if colors.mode == colorNone || text == "" {
		return text
	}
	var code string
	if colors.mode == colorTrue {
		code = "38;2;" + strconv.Itoa(shade.red) + ";" +
			strconv.Itoa(shade.green) + ";" + strconv.Itoa(shade.blue)
	} else {
		code = "38;5;" + strconv.Itoa(shade.indexed)
	}
	return "\x1b[" + code + "m" + text + "\x1b[0m"
}

// mix смешивает два цвета: weight 0 даёт shade, 1 — other. Индекс 256-цветного
// режима берётся из цветового куба по смешанному значению.
func (shade tone) mix(other tone, weight float64) tone {
	blend := func(from, to int) int { return from + int(math.Round(float64(to-from)*weight)) }
	mixed := tone{red: blend(shade.red, other.red), green: blend(shade.green, other.green),
		blue: blend(shade.blue, other.blue)}
	mixed.indexed = 16 + 36*cubeLevel(mixed.red) + 6*cubeLevel(mixed.green) + cubeLevel(mixed.blue)
	return mixed
}

// cubeLevel — ближайшая ступень канала в кубе 6×6×6 палитры из 256 цветов.
func cubeLevel(value int) int {
	levels := []int{0, 95, 135, 175, 215, 255}
	best := 0
	for index, level := range levels {
		if abs(value-level) < abs(value-levels[best]) {
			best = index
		}
	}
	return best
}

func abs(value int) int {
	if value < 0 {
		return -value
	}
	return value
}

// shimmerReach — на сколько символов в стороны от гребня расходится перелив.
const shimmerReach = 2

// shimmer красит подпись мягким переливом: подпись приглушённая, а по ней
// бежит гребень акцентного цвета, который плавно гаснет к краям. crest —
// позиция гребня в символах; вне подписи гребня не видно, и она ровно
// приглушённая. Без палитры текст не меняется, поэтому NO_COLOR и вывод не в
// терминал получают чистую строку.
func (colors palette) shimmer(text string, crest int) string {
	if colors.mode == colorNone || text == "" {
		return text
	}
	var builder strings.Builder
	var run []rune
	current := -1
	flush := func() {
		if len(run) > 0 {
			builder.WriteString(colors.paint(toneMuted.mix(toneAccent, float64(current)/shimmerReach), string(run)))
			run = run[:0]
		}
	}
	for index, symbol := range []rune(text) {
		// strength — близость к гребню: shimmerReach на гребне, 0 вдали.
		strength := shimmerReach - abs(index-crest)
		if strength < 0 {
			strength = 0
		}
		if strength != current {
			flush()
			current = strength
		}
		run = append(run, symbol)
	}
	flush()
	return builder.String()
}

func (colors palette) accent(text string) string { return colors.paint(toneAccent, text) }
func (colors palette) muted(text string) string  { return colors.paint(toneMuted, text) }
func (colors palette) good(text string) string   { return colors.paint(toneGood, text) }
func (colors palette) bad(text string) string    { return colors.paint(toneBad, text) }

// clean убирает управляющие символы из строк, пришедших извне: имя проекта,
// статус docker и имя репозитория попадают на экран, и escape-последовательность
// оттуда выполнилась бы терминалом, а перевод строки сломал бы разметку.
func clean(text string) string {
	if strings.IndexFunc(text, control) < 0 {
		return text
	}
	return strings.Map(func(symbol rune) rune {
		if control(symbol) {
			return -1
		}
		return symbol
	}, text)
}

// control опознаёт управляющий символ, включая запись вне диапазона печати.
func control(symbol rune) bool {
	return symbol < 0x20 || symbol == 0x7f || (symbol >= 0x80 && symbol <= 0x9f) || symbol == 0xfeff
}

// visibleWidth считает ширину строки в ячейках, пропуская управляющие
// последовательности: от них на экране ничего не видно.
func visibleWidth(text string) int {
	width, escape := 0, false
	for _, symbol := range text {
		switch {
		case escape:
			if (symbol >= 'a' && symbol <= 'z') || (symbol >= 'A' && symbol <= 'Z') {
				escape = false
			}
		case symbol == 27:
			escape = true
		default:
			width += cellWidth(symbol)
		}
	}
	return width
}

// truncate обрезает строку по видимым символам, сохраняя раскраску и закрывая
// её сбросом, чтобы цвет не растекался на остальной экран.
func truncate(text string, width int) string {
	if visibleWidth(text) <= width {
		return text
	}
	var builder strings.Builder
	visible, escape, painted := 0, false, false
	for _, symbol := range text {
		switch {
		case escape:
			builder.WriteRune(symbol)
			if (symbol >= 'a' && symbol <= 'z') || (symbol >= 'A' && symbol <= 'Z') {
				escape = false
			}
			continue
		case symbol == 27:
			escape, painted = true, true
			builder.WriteRune(symbol)
			continue
		}
		if visible+cellWidth(symbol) > width-1 {
			break
		}
		builder.WriteRune(symbol)
		visible += cellWidth(symbol)
	}
	if width > 0 {
		builder.WriteString("…")
	}
	if painted {
		builder.WriteString("\x1b[0m")
	}
	return builder.String()
}
