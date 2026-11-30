package main

import (
	"testing"
	"unicode"
)

// keyboardLetters — все буквы обеих раскладок в обоих регистрах: латиница и
// ЙЦУКЕН, включая ё. Ими проверяется, что ни одна буква в списках ничего не
// делает.
func keyboardLetters() []string {
	letters := []string{}
	for latin := 'a'; latin <= 'z'; latin++ {
		letters = append(letters, string(latin), string(unicode.ToUpper(latin)))
	}
	for russian := 'а'; russian <= 'я'; russian++ {
		letters = append(letters, string(russian), string(unicode.ToUpper(russian)))
	}
	return append(letters, "ё", "Ё")
}

// Русская буква — одна руна, а не два байта: разбор по первому байту сводил
// всю раскладку к 0xD0 и 0xD1. Раскладка при этом не сворачивается: буква
// приходит как есть и не совпадает ни со стрелкой, ни с Enter, ни со слешем.
func TestDecodeKeyKeepsLettersAsTyped(t *testing.T) {
	for _, typed := range keyboardLetters() {
		expected := []rune(typed)[0]
		if got := decodeKey([]byte(typed)); got != expected {
			t.Fatalf("клавиша %q дала %q, ожидалось %q", typed, got, expected)
		}
	}
	// «ю» печатает та же клавиша, что и точку; свёрнутая, она открывала бы
	// строку команд в списке.
	if decodeKey([]byte("ю")) == '.' || decodeKey([]byte("Ю")) == '.' {
		t.Fatal("русская ю совпала с точкой — клавишей строки команд")
	}
}

// Строка команд по-прежнему понимает русскую раскладку: набранное слово
// сворачивается по расположению клавиш, заглавные — к строчным.
func TestFoldKeyFollowsRussianLayout(t *testing.T) {
	cases := map[rune]rune{
		'с': 'c', 'ф': 'a', 'г': 'u', 'ы': 's', 'п': 'g', 'д': 'l',
		'з': 'p', 'в': 'd', 'т': 'n', 'к': 'r', 'й': 'q', 'о': 'j', 'л': 'k',
		'С': 'c', 'Й': 'q', 'C': 'c', 'Q': 'q',
	}
	for typed, expected := range cases {
		if got := foldKey(typed); got != expected {
			t.Fatalf("буква %q дала %q, ожидалось %q", typed, got, expected)
		}
	}
}

// Ни одна буква обеих раскладок не становится навигацией списка ВМ: ни
// курсором, ни выходом.
func TestLettersNeverNavigate(t *testing.T) {
	for _, letter := range keyboardLetters() {
		if action := navigation(decodeKey([]byte(letter))); action != actionNone {
			t.Fatalf("буква %q вызывает %q", letter, action)
		}
	}
}

// Раскладка свёрнута по расположению клавиш, поэтому разные русские буквы не
// должны попадать на одну латинскую: иначе одно действие отняло бы клавишу у
// другого.
func TestLayoutIsOneToOne(t *testing.T) {
	seen := make(map[rune]rune, len(layout))
	for russian, latin := range layout {
		if previous, busy := seen[latin]; busy {
			t.Fatalf("латинская %q занята и буквой %q, и буквой %q", latin, previous, russian)
		}
		seen[latin] = russian
	}
}

func TestDecodeKeySpecialKeys(t *testing.T) {
	cases := []struct {
		name     string
		data     []byte
		expected rune
	}{
		{"Enter", []byte{13}, keyEnter},
		{"стрелка вверх", []byte{27, '[', 'A'}, keyUp},
		{"стрелка вниз", []byte{27, '[', 'B'}, keyDown},
		{"стрелка вправо", []byte{27, '[', 'C'}, keyRight},
		{"стрелка влево SS3", []byte{27, 'O', 'D'}, keyLeft},
		{"стрелка Home", []byte{27, '[', 'H'}, keyOther},
		{"Tab", []byte{9}, keyTab},
		{"Esc", []byte{27}, keyEscape},
		{"Ctrl+]", []byte{29}, keyDetach},
		{"Ctrl+C", []byte{3}, keyInterrupt},
		{"Ctrl+D", []byte{4}, keyEndOfStream},
		{"пустое чтение", nil, keyOther},
		{"не UTF-8", []byte{0xD1}, keyOther},
	}
	for _, test := range cases {
		if got := decodeKey(test.data); got != test.expected {
			t.Fatalf("%s: получено %q, ожидалось %q", test.name, got, test.expected)
		}
	}
	// Ctrl+] и Esc не должны оказаться действиями над гостем: ими возвращают.
	for _, key := range []rune{keyDetach, keyEscape, keyOther, keyLeft, keyRight, keyTab} {
		if action := navigation(key); action != actionNone {
			t.Fatalf("клавиша %q стала действием %q", key, action)
		}
	}
}
