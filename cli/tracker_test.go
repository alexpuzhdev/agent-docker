package main

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/pem"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestSettingsOpensTracker(t *testing.T) {
	keys := append([]string{"/", "settings\r"}, repeatKey("\x1b[B", 6)...)
	run := driveMenu(t, append(keys, "\r", "\x1b")...)
	if !strings.Contains(run.output, "Kaiten / только чтение") || !strings.Contains(run.lastFrame(), "> Kaiten") || len(run.targets) > 0 || run.log != "" {
		t.Fatal("Переход между настройками и Kaiten нарушен")
	}
}

func TestTrackerConfigureAndPreview(t *testing.T) {
	state := t.TempDir()
	t.Setenv("V2_STATE_DIR", state)
	raw := make([]byte, 24)
	if _, err := rand.Read(raw); err != nil {
		t.Fatal(err)
	}
	secret := hex.EncodeToString(raw)
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.Path != "/api/latest/cards/71" || r.Header.Get("Authorization") != "Bearer "+secret {
			t.Error("Неверный запрос Kaiten")
			w.WriteHeader(http.StatusForbidden)
			return
		}
		fmt.Fprint(w, `{"id":71,"board_id":3,"column_id":4,"title":"Сбой 500","description":"Данные Пример","archived":false,"extra":"private"}`)
	}))
	defer server.Close()
	ca := filepath.Join(state, "server.pem")
	cert := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw})
	if err := os.WriteFile(ca, cert, 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("SSL_CERT_FILE", ca)
	settings := filepath.Join(state, "settings.json")
	data := fmt.Sprintf(`{"origin":%q,"board_id":3,"columns":{"4":"review"},"cards":{"task-a":71},"aliases":{"Пример":"project-1"}}`, server.URL)
	if err := os.WriteFile(settings, []byte(data), 0600); err != nil {
		t.Fatal(err)
	}
	root, err := filepath.Abs("..")
	if err != nil {
		t.Fatal(err)
	}
	output := &lockedBuffer{}
	console := streams{output: output}
	typeMenu(t, "\r", settings+"\r", secret, "\r", "\x1b[B", "\r", "\r", "task-a\r", "\x1b", "\x1b")
	if _, err = trackerScreen(root, console); err != nil {
		t.Fatal(err)
	}
	transcript := output.String()
	for _, value := range []string{"Сохранить общий профиль", "Профиль сохранён", "task-a / review", "Сбой 500", "Данные project-1"} {
		if !strings.Contains(transcript, value) {
			t.Errorf("Нет ожидаемого фрагмента %q", value)
		}
	}
	for _, value := range []string{secret, "Пример", "private", server.URL} {
		if strings.Contains(transcript, value) {
			t.Fatal("Утечка данных профиля или ответа")
		}
	}
	typeMenu(t, "\r", "unknown\r", "\x1b")
	if _, err = trackerScreen(root, console); err != nil || !strings.Contains(output.String(), "Карточка не разрешена") {
		t.Fatal("Пользователь не получил причину отказа")
	}
}

func TestTrackerDefaultConfirmationCancels(t *testing.T) {
	state := t.TempDir()
	t.Setenv("V2_STATE_DIR", state)
	typeMenu(t, "\r", "/tmp/settings.json\r", "discard\r", "\r", "\x1b")
	output := &lockedBuffer{}
	if _, err := trackerScreen(state, streams{output: output}); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(output.String(), "> Отмена") || strings.Contains(output.String(), "сохранение профиля") {
		t.Fatal("Enter не должен подтверждать замену профиля")
	}
}
