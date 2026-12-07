package main

import (
	"bytes"
	"context"
	"encoding/json"
	"encoding/pem"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

const (
	fixtureKey      = "sk-fixture-Orchestrator-7f3a9c"
	fixtureOtherKey = "sk-fixture-Replacement-42b1"
	fixtureModel    = "corp-coder-large"
)

// fakeLiteLLM — подставной LiteLLM по HTTPS: /v1/models и /v1/chat/completions.
// В отказах 401 и 403 он повторяет полученный ключ, как иногда делает
// настоящий, чтобы проверить, что ключ вычищается из вывода.
type fakeLiteLLM struct {
	server   *httptest.Server
	caFile   string
	key      string
	requests []string
}

func newFakeLiteLLM(t *testing.T, key string) *fakeLiteLLM {
	t.Helper()
	fake := &fakeLiteLLM{key: key}
	fake.server = httptest.NewTLSServer(http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
		fake.requests = append(fake.requests, request.Method+" "+request.URL.Path)
		writer.Header().Set("Content-Type", "application/json")
		received := strings.TrimPrefix(request.Header.Get("Authorization"), "Bearer ")
		if received != fake.key {
			writer.WriteHeader(http.StatusUnauthorized)
			io.WriteString(writer, `{"error":{"message":"Authentication Error, Invalid proxy server token passed. `+
				`Received API Key = `+received+`","type":"auth_error","code":"401"}}`)
			return
		}
		switch request.URL.Path {
		case "/litellm/v1/models":
			io.WriteString(writer, `{"object":"list","data":[{"id":"`+fixtureModel+`"},{"id":"corp-general"}]}`)
		case "/litellm/v1/chat/completions":
			var body struct {
				Model  string `json:"model"`
				Stream bool   `json:"stream"`
			}
			json.NewDecoder(request.Body).Decode(&body)
			if body.Model == "budget-model" {
				writer.WriteHeader(http.StatusForbidden)
				io.WriteString(writer, `{"error":{"message":"Key `+received+` exceeded budget"}}`)
				return
			}
			if body.Model != fixtureModel && body.Model != "corp-general" || body.Stream {
				writer.WriteHeader(http.StatusBadRequest)
				io.WriteString(writer, `{"error":{"message":"Invalid model name passed in model=`+body.Model+`"}}`)
				return
			}
			io.WriteString(writer, `{"id":"chatcmpl-1","object":"chat.completion","model":"`+body.Model+
				`","choices":[{"index":0,"message":{"role":"assistant","content":"Готов."},"finish_reason":"stop"}]}`)
		case "/moved/v1/models":
			http.Redirect(writer, request, "https://example.invalid/steal", http.StatusFound)
		default:
			writer.WriteHeader(http.StatusNotFound)
			io.WriteString(writer, `{"error":"not found"}`)
		}
	}))
	t.Cleanup(fake.server.Close)
	fake.caFile = filepath.Join(t.TempDir(), "ca.pem")
	encoded := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: fake.server.Certificate().Raw})
	if err := os.WriteFile(fake.caFile, encoded, 0o644); err != nil {
		t.Fatal(err)
	}
	return fake
}

func (fake *fakeLiteLLM) url(prefix string) string {
	return fake.server.URL + prefix
}

// orchestratorRoot — проект во временном каталоге: состояние только там.
func orchestratorRoot(t *testing.T) (string, orchestratorStore) {
	t.Helper()
	t.Setenv("V2_STATE_DIR", "")
	root := t.TempDir()
	return root, newOrchestratorStore(root)
}

func fileMode(t *testing.T, path string) os.FileMode {
	t.Helper()
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	return info.Mode().Perm()
}

func readFile(t *testing.T, path string) string {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

// Сохранение: профиль в формате пилота, ключ отдельным файлом 0600, каталог
// 0700; пустой ключ оставляет прежний, новый заменяет.
func TestOrchestratorStoreSaveAndReplace(t *testing.T) {
	_, store := orchestratorRoot(t)
	profile := orchestratorProfile{BaseURL: "https://litellm.example.com/v1", Model: fixtureModel}
	if err := store.save(profile, fixtureKey); err != nil {
		t.Fatal(err)
	}
	if fileMode(t, store.dir) != 0o700 || fileMode(t, store.keyPath()) != 0o600 || fileMode(t, store.profilePath()) != 0o600 {
		t.Fatalf("права: каталог %o, ключ %o, профиль %o", fileMode(t, store.dir), fileMode(t, store.keyPath()),
			fileMode(t, store.profilePath()))
	}
	if readFile(t, store.keyPath()) != fixtureKey+"\n" {
		t.Fatal("ключ записан не одной строкой")
	}
	var settings map[string]any
	if err := json.Unmarshal([]byte(readFile(t, store.profilePath())), &settings); err != nil {
		t.Fatal(err)
	}
	expected := map[string]any{"provider": "litellm", "base_url": profile.BaseURL, "model": fixtureModel,
		"api_key_file": store.keyPath(), "ca_file": "", "structured_output": "json_schema", "timeout": float64(300)}
	for name, value := range expected {
		if settings[name] != value {
			t.Fatalf("поле %s = %v, ожидалось %v", name, settings[name], value)
		}
	}
	if len(settings) != len(expected) {
		t.Fatalf("лишние поля в профиле: %v", settings)
	}
	if strings.Contains(readFile(t, store.profilePath()), fixtureKey) {
		t.Fatal("ключ попал в файл профиля")
	}
	profile.Model = "corp-general"
	if err := store.save(profile, ""); err != nil {
		t.Fatal(err)
	}
	if readFile(t, store.keyPath()) != fixtureKey+"\n" {
		t.Fatal("пустое поле ключа должно оставлять сохранённый ключ")
	}
	if err := store.save(profile, fixtureOtherKey); err != nil {
		t.Fatal(err)
	}
	if readFile(t, store.keyPath()) != fixtureOtherKey+"\n" || fileMode(t, store.keyPath()) != 0o600 {
		t.Fatal("новый ключ должен заменить прежний с правами 0600")
	}
	loaded, present, err := store.load()
	if err != nil || present != keySaved || loaded.Model != "corp-general" {
		t.Fatalf("загружено %+v, ключ %v, ошибка %v", loaded, present, err)
	}
	leftovers, _ := filepath.Glob(filepath.Join(store.dir, ".*"))
	previous, _ := filepath.Glob(filepath.Join(store.dir, "*.previous"))
	if len(leftovers)+len(previous) != 0 {
		t.Fatalf("остались временные файлы: %v %v", leftovers, previous)
	}
}

// Неуспешное сохранение оставляет прежние настройки: сбой на любом
// переименовании откатывает ключ, профиль не меняется.
func TestOrchestratorStoreFailedSaveKeepsPrevious(t *testing.T) {
	_, store := orchestratorRoot(t)
	profile := orchestratorProfile{BaseURL: "https://litellm.example.com/v1", Model: fixtureModel}
	if err := store.save(profile, fixtureKey); err != nil {
		t.Fatal(err)
	}
	before := readFile(t, store.profilePath())
	for _, failing := range []string{orchestratorKeyName, orchestratorProfileName} {
		store.rename = func(from, to string) error {
			if filepath.Base(to) == failing {
				return errors.New("диск переполнен")
			}
			return os.Rename(from, to)
		}
		changed := profile
		changed.Model = "corp-general"
		if err := store.save(changed, fixtureOtherKey); err == nil {
			t.Fatalf("сбой на %s не дошёл до вызывающего", failing)
		}
		if readFile(t, store.keyPath()) != fixtureKey+"\n" || readFile(t, store.profilePath()) != before {
			t.Fatalf("после сбоя на %s настройки изменились", failing)
		}
		if fileMode(t, store.keyPath()) != 0o600 {
			t.Fatal("права ключа изменились после отката")
		}
	}
	// Первого ключа не было: при сбое записи профиля новый ключ не остаётся.
	_, fresh := orchestratorRoot(t)
	fresh.rename = func(from, to string) error {
		if filepath.Base(to) == orchestratorProfileName {
			return errors.New("диск переполнен")
		}
		return os.Rename(from, to)
	}
	if err := fresh.save(profile, fixtureKey); err == nil || fresh.keyPresent() {
		t.Fatal("после неуспешной первой записи ключ остался")
	}
	// Каталог без права записи: сохранение не проходит, файлы прежние.
	if os.Geteuid() != 0 {
		os.Chmod(store.dir, 0o500)
		defer os.Chmod(store.dir, 0o700)
		store.rename = os.Rename
		if err := store.save(profile, fixtureOtherKey); err == nil {
			t.Fatal("запись в закрытый каталог прошла")
		}
		if readFile(t, store.keyPath()) != fixtureKey+"\n" || readFile(t, store.profilePath()) != before {
			t.Fatal("закрытый каталог: настройки изменились")
		}
	}
}

// Существующий каталог с лишними правами сужается до владельца.
func TestOrchestratorStoreNarrowsOpenDirectory(t *testing.T) {
	_, store := orchestratorRoot(t)
	if err := os.MkdirAll(store.dir, 0o755); err != nil {
		t.Fatal(err)
	}
	os.Chmod(store.dir, 0o755)
	if err := store.save(orchestratorProfile{BaseURL: "https://litellm.example.com", Model: fixtureModel}, fixtureKey); err != nil {
		t.Fatal(err)
	}
	if fileMode(t, store.dir) != 0o700 {
		t.Fatalf("каталог %o, ожидалось 700", fileMode(t, store.dir))
	}
}

// Ключ читается только из файла владельца и не по символической ссылке.
func TestOrchestratorKeyFileMustBePrivate(t *testing.T) {
	_, store := orchestratorRoot(t)
	if err := store.save(orchestratorProfile{BaseURL: "https://litellm.example.com", Model: fixtureModel}, fixtureKey); err != nil {
		t.Fatal(err)
	}
	os.Chmod(store.keyPath(), 0o644)
	if _, err := store.readKey(); err == nil {
		t.Fatal("ключ с правами 0644 прочитан")
	}
	os.Chmod(store.keyPath(), 0o600)
	if key, err := store.readKey(); err != nil || key != fixtureKey {
		t.Fatalf("ключ 0600 не прочитан: %v", err)
	}
	target := filepath.Join(t.TempDir(), "elsewhere")
	os.WriteFile(target, []byte(fixtureKey+"\n"), 0o600)
	os.Remove(store.keyPath())
	os.Symlink(target, store.keyPath())
	if _, err := store.readKey(); err == nil {
		t.Fatal("ключ прочитан по символической ссылке")
	}
}

func TestOrchestratorFieldChecks(t *testing.T) {
	fake := newFakeLiteLLM(t, fixtureKey)
	notPEM := filepath.Join(t.TempDir(), "ca.txt")
	os.WriteFile(notPEM, []byte("не сертификат"), 0o600)
	cases := []struct {
		problem string
		want    string
	}{
		{checkOrchestratorURL("http://litellm.example.com"), "только https://"},
		{checkOrchestratorURL("https://user:pw@litellm.example.com"), "логин и пароль"},
		{checkOrchestratorURL("https://litellm.example.com/v1?x=1"), "без ? и #"},
		{checkOrchestratorURL(""), "укажите адрес"},
		{checkOrchestratorURL("https://litellm.example.com/v1/"), ""},
		{checkOrchestratorModel("corp coder"), "без пробелов"},
		{checkOrchestratorModel(fixtureModel), ""},
		{checkOrchestratorCA("ca.pem"), "абсолютный путь"},
		{checkOrchestratorCA(notPEM), "нет сертификата"},
		{checkOrchestratorCA("/nonexistent/ca.pem"), "файла CA нет"},
		{checkOrchestratorCA(fake.caFile), ""},
		{checkOrchestratorCA(""), ""},
		{checkOrchestratorKey("short"), "короче 8"},
		{checkOrchestratorKey("sk has spaces"), "пробелы"},
		{checkOrchestratorKey(strings.Repeat("k", 5000)), "пробелы или недопустимые"},
		{checkOrchestratorKey(""), ""},
		{checkOrchestratorKey(fixtureKey), ""},
	}
	for index, item := range cases {
		if item.want == "" && item.problem != "" || item.want != "" && !strings.Contains(item.problem, item.want) {
			t.Fatalf("случай %d: ошибка %q, ожидалось %q", index, item.problem, item.want)
		}
	}
	if orchestratorAPIBase("https://h/litellm/") != "https://h/litellm/v1" || orchestratorAPIBase("https://h/v1/") != "https://h/v1" {
		t.Fatal("база API должна получать /v1 ровно один раз")
	}
}

// Проверки подключения: TLS всегда проверяется, доверенный CA добавляется,
// ключ не попадает в текст итога даже когда сервер его повторяет.
func TestModelConnectionOutcomes(t *testing.T) {
	fake := newFakeLiteLLM(t, fixtureKey)
	connect := func(profile orchestratorProfile, key string) modelConnection {
		connection, err := newModelConnection(profile, key)
		if err != nil {
			t.Fatal(err)
		}
		return connection
	}
	trusted := orchestratorProfile{BaseURL: fake.url("/litellm"), Model: fixtureModel, CAFile: fake.caFile}
	access := connect(trusted, fixtureKey).checkAccess(context.Background())
	probe := connect(trusted, fixtureKey).probe(context.Background())
	text := strings.Join(append(access.lines, probe.lines...), "\n")
	if !access.ok() || !probe.ok() || !strings.Contains(text, "есть в списке доступных ключу") ||
		!strings.Contains(text, "ответила за") {
		t.Fatalf("успешные проверки: %v %v %q", access.state, probe.state, text)
	}
	cases := []struct {
		profile orchestratorProfile
		key     string
		probe   bool
		want    string
	}{
		{orchestratorProfile{BaseURL: fake.url("/litellm"), Model: fixtureModel}, fixtureKey, false, "не подтверждён доверенной цепочкой"},
		{orchestratorProfile{BaseURL: strings.Replace(fake.url("/litellm"), "127.0.0.1", "localhost", 1),
			Model: fixtureModel, CAFile: fake.caFile}, fixtureKey, false, "выдан другому имени"},
		{trusted, "sk-wrong-Key-0042", false, "Ключ отклонён (401)"},
		{trusted, "sk-wrong-Key-0042", true, "Ключ отклонён (401)"},
		{orchestratorProfile{BaseURL: trusted.BaseURL, Model: "missing-model", CAFile: fake.caFile}, fixtureKey, false, "нет среди 2"},
		{orchestratorProfile{BaseURL: trusted.BaseURL, Model: "missing-model", CAFile: fake.caFile}, fixtureKey, true, "Запрос отклонён (400)"},
		{orchestratorProfile{BaseURL: trusted.BaseURL, Model: "budget-model", CAFile: fake.caFile}, fixtureKey, true, "Доступ запрещён (403)"},
		{orchestratorProfile{BaseURL: fake.url("/moved"), Model: fixtureModel, CAFile: fake.caFile}, fixtureKey, false, "перенаправлением"},
	}
	for _, item := range cases {
		connection := connect(item.profile, item.key)
		result := connection.checkAccess(context.Background())
		if item.probe {
			result = connection.probe(context.Background())
		}
		text := strings.Join(result.lines, "\n")
		if result.ok() || !strings.Contains(text, item.want) {
			t.Fatalf("ожидался отказ %q, итог %v %q", item.want, result.state, text)
		}
		if strings.Contains(text, item.key) || strings.Contains(text, fixtureKey) {
			t.Fatalf("ключ в итоге проверки: %q", text)
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if result := connect(trusted, fixtureKey).probe(ctx); result.ok() ||
		!strings.Contains(strings.Join(result.lines, " "), "прерван") {
		t.Fatalf("отменённый пробный запрос: %v", result.lines)
	}
}

// Экран целиком через ввод: сохранение со скрытым ключом, ключ не выводится.
func TestOrchestratorScreenSavesWithHiddenKey(t *testing.T) {
	root, store := orchestratorRoot(t)
	fake := newFakeLiteLLM(t, fixtureKey)
	typeInput(t, fake.url("/litellm/v1"), "\r", fixtureModel, "\r", fake.caFile, "\r", fixtureKey, "\r",
		"\t", "\t", "\t", "\r", "\x1b")
	output := &strings.Builder{}
	if err := orchestratorScreen(root, streams{output: output, errors: io.Discard}); err != nil {
		t.Fatal(err)
	}
	screen := output.String()
	for _, expected := range []string{"профиль оркестратора (общий для всех ВМ)", "Сохранено, ключ записан.",
		"(введён новый ключ)", "сохранён", "0600"} {
		if !strings.Contains(screen, expected) {
			t.Fatalf("на экране нет %q", expected)
		}
	}
	if strings.Contains(screen, fixtureKey) {
		t.Fatal("ключ показан на экране")
	}
	if key, err := store.readKey(); err != nil || key != fixtureKey {
		t.Fatalf("ключ не сохранён: %v", err)
	}
	if loaded, _, _ := store.load(); loaded.CAFile != fake.caFile || loaded.BaseURL != fake.url("/litellm/v1") {
		t.Fatalf("профиль %+v", loaded)
	}
}

// Отмена ничего не записывает, даже если поля изменены и введён новый ключ.
func TestOrchestratorScreenCancelKeepsSettings(t *testing.T) {
	root, store := orchestratorRoot(t)
	profile := orchestratorProfile{BaseURL: "https://litellm.example.com/v1", Model: fixtureModel}
	if err := store.save(profile, fixtureKey); err != nil {
		t.Fatal(err)
	}
	profileBefore, keyBefore := readFile(t, store.profilePath()), readFile(t, store.keyPath())
	// Фокус открывается на ключе: ↑↑↑ к адресу, правка, новый ключ — и Esc.
	typeInput(t, "\x1b[A", "\x1b[A", "\x1b[A", "\x15", "https://other.example.com", "\x1b[B", "\x1b[B", "\x1b[B",
		fixtureOtherKey, "\x1b")
	if err := orchestratorScreen(root, streams{output: io.Discard, errors: io.Discard}); err != nil {
		t.Fatal(err)
	}
	if readFile(t, store.profilePath()) != profileBefore || readFile(t, store.keyPath()) != keyBefore {
		t.Fatal("отмена изменила настройки")
	}
	// Кнопка «Отмена» — то же самое (последняя, после «Проекты в ВМ»).
	typeInput(t, "\x1b[A", "\x1b[A", "\x1b[A", "\x15", "https://other.example.com", "\t", "\t", "\t", "\t",
		"\t", "\t", "\t", "\t", "\t", "\t", "\r")
	if err := orchestratorScreen(root, streams{output: io.Discard, errors: io.Discard}); err != nil {
		t.Fatal(err)
	}
	if readFile(t, store.profilePath()) != profileBefore {
		t.Fatal("кнопка «Отмена» изменила настройки")
	}
}

// Неверное поле не даёт сохранить: прежние настройки остаются.
func TestOrchestratorScreenInvalidSaveKeepsSettings(t *testing.T) {
	root, store := orchestratorRoot(t)
	profile := orchestratorProfile{BaseURL: "https://litellm.example.com/v1", Model: fixtureModel}
	store.save(profile, fixtureKey)
	before := readFile(t, store.profilePath())
	typeInput(t, "\x1b[A", "\x1b[A", "\x1b[A", "\x15", "http://plain.example.com", "\t", "\t", "\t", "\t", "\t", "\t", "\t", "\r", "\x1b")
	output := &strings.Builder{}
	orchestratorScreen(root, streams{output: output, errors: io.Discard})
	if readFile(t, store.profilePath()) != before || !strings.Contains(output.String(), "только https://") ||
		!strings.Contains(output.String(), "Прежние настройки не менялись") {
		t.Fatal("неверный адрес должен оставлять прежние настройки и объяснять причину")
	}
}

// Удаление ключа — отдельное действие с подтверждением; отказ его сохраняет.
func TestOrchestratorScreenClearKeyNeedsConfirmation(t *testing.T) {
	root, store := orchestratorRoot(t)
	store.save(orchestratorProfile{BaseURL: "https://litellm.example.com/v1", Model: fixtureModel}, fixtureKey)
	profileBefore := readFile(t, store.profilePath())
	// Фокус на ключе; три Tab — к «Удалить ключ».
	typeInput(t, "\t", "\t", "\t", "\t", "\t", "\r", "n", "\x1b")
	output := &strings.Builder{}
	orchestratorScreen(root, streams{output: output, errors: io.Discard})
	if !store.keyPresent() || !strings.Contains(output.String(), "Удалить сохранённый ключ?") ||
		!strings.Contains(output.String(), "Ключ оставлен.") {
		t.Fatal("без подтверждения ключ должен остаться")
	}
	typeInput(t, "\t", "\t", "\t", "\t", "\t", "\r", "y", "\x1b")
	output.Reset()
	orchestratorScreen(root, streams{output: output, errors: io.Discard})
	if store.keyPresent() || !strings.Contains(output.String(), "Ключ удалён.") {
		t.Fatal("подтверждённое удаление не удалило ключ")
	}
	if readFile(t, store.profilePath()) != profileBefore {
		t.Fatal("удаление ключа изменило профиль")
	}
	if !strings.Contains(output.String(), "Ключ:   "+colors.bad("нет")) {
		t.Fatal("экран должен показать, что ключа нет")
	}
}

// Кнопки проверки: по значениям формы и сохранённому ключу, без записи.
func TestOrchestratorScreenCheckUsesSavedKeyAndWritesNothing(t *testing.T) {
	root, store := orchestratorRoot(t)
	fake := newFakeLiteLLM(t, fixtureKey)
	store.save(orchestratorProfile{BaseURL: fake.url("/litellm/v1"), Model: fixtureModel, CAFile: fake.caFile}, fixtureKey)
	profileBefore := readFile(t, store.profilePath())
	// Фокус на пустом поле ключа; Tab — «Проверить ключ и модель», ещё Tab —
	// «Пробный запрос».
	typeInput(t, "\t", "\r", "\t", "\r", "\x1b")
	output := &strings.Builder{}
	orchestratorScreen(root, streams{output: output, errors: io.Discard})
	screen := output.String()
	if !strings.Contains(screen, "Ключ и модель подтверждены списком моделей.") ||
		!strings.Contains(screen, "Модель отвечает.") || !strings.Contains(screen, "ответила за") {
		t.Fatalf("проверка не прошла:\n%s", screen[max(0, len(screen)-1500):])
	}
	if strings.Contains(screen, fixtureKey) || readFile(t, store.profilePath()) != profileBefore {
		t.Fatal("проверка показала ключ или изменила профиль")
	}
	// Неверный новый ключ в поле: проверка его, а не сохранённого; ключ не выводится.
	typeInput(t, "sk-wrong-Key-0042", "\t", "\r", "\x1b")
	output.Reset()
	orchestratorScreen(root, streams{output: output, errors: io.Discard})
	screen = output.String()
	if !strings.Contains(screen, "Ключ отклонён (401)") || strings.Contains(screen, "sk-wrong-Key-0042") {
		t.Fatal("неверный ключ: нужен отказ 401 без самого ключа")
	}
	if key, _ := store.readKey(); key != fixtureKey {
		t.Fatal("проверка заменила сохранённый ключ")
	}
}

// /orchestrator — глобальная команда: подсказывается строкой, не берёт ВМ,
// есть в справке меню и CLI.
func TestOrchestratorCommandIsGlobal(t *testing.T) {
	matches := commandMatches("/orch")
	if len(matches) != 1 || matches[0].name != "/orchestrator" || matches[0].vm {
		t.Fatalf("подсказки: %v", matches)
	}
	prompt := commandPrompt{}.opened()
	prompt.input = prompt.input.replace("/orchestrator vm-01")
	if _, request := prompt.submit(); request == nil || !strings.Contains(request.problem, "не принимает аргументы") {
		t.Fatal("/orchestrator не должен принимать имя ВМ")
	}
	if !strings.Contains(strings.Join(menuHelp(), "\n"), "/orchestrator") || !strings.Contains(helpText, "/orchestrator") {
		t.Fatal("в справке нет /orchestrator")
	}
}

// Профиль читается пилотом без изменений: ProviderSettings.from_file и
// сборка провайдера дают тот же адрес, модель и ключ.
func TestOrchestratorProfileReadableByPilot(t *testing.T) {
	python, err := exec.LookPath("python3")
	pilot, _ := filepath.Abs(filepath.Join("..", "v2", "pilot", "provider_settings.py"))
	if err != nil {
		t.Skip("нет python3")
	}
	if _, err := os.Stat(pilot); err != nil {
		t.Skip("нет пилота v2/pilot")
	}
	_, store := orchestratorRoot(t)
	fake := newFakeLiteLLM(t, fixtureKey)
	profile := orchestratorProfile{BaseURL: "https://litellm.example.com/litellm", Model: fixtureModel, CAFile: fake.caFile}
	if err := store.save(profile, fixtureKey); err != nil {
		t.Fatal(err)
	}
	script := `import sys
sys.path.insert(0, sys.argv[1])
from pilot.provider_settings import ProviderSettings
provider = ProviderSettings.from_file(sys.argv[2]).build_provider()
expected = sys.stdin.read().strip()
print(provider.name, provider.model, provider.endpoint.base_url, provider.endpoint.api_key.header() == 'Bearer ' + expected)`
	// Ключ — только во входном потоке теста, не в аргументах.
	command := exec.Command(python, "-I", "-c", script, filepath.Dir(filepath.Dir(pilot)), store.profilePath())
	command.Stdin = strings.NewReader(fixtureKey)
	var output, failure bytes.Buffer
	command.Stdout, command.Stderr = &output, &failure
	if err := command.Run(); err != nil {
		t.Fatalf("пилот не прочитал профиль: %v %s", err, failure.String())
	}
	if got := strings.TrimSpace(output.String()); got != "litellm "+fixtureModel+" https://litellm.example.com/litellm/v1 True" {
		t.Fatalf("пилот прочитал: %q", got)
	}
}

// --- Воспроизведения замечаний независимого ревью патча 0003. ---

// Ключ, разорванный сервером управляющим символом или экранированный в HTML,
// не собирается обратно на экране.
func TestModelConnectionRedactsMangledKey(t *testing.T) {
	connection := modelConnection{key: fixtureKey}
	for _, message := range []string{
		"key sk-fixtur\x1be-Orchestrator-7f3a9c over budget",
		"key sk-fixture-Orch\nestrator-7f3a9c",
		"key sk-fixture-Orchestr\u0085ator-7f3a9c",
		"Bearer " + fixtureKey,
		"tail …Orchestrator-7f3a9c only",
		"<b>sk-fixture-Orchestrator-7f3a9c</b>",
	} {
		shown := connection.redacted(message)
		compact := strings.Map(func(symbol rune) rune {
			if symbol < 0x21 || symbol > 0x7e {
				return -1
			}
			return symbol
		}, shown)
		if strings.Contains(compact, "Orchestrator-7f3a9c") || strings.Contains(compact, "fixture-Orch") {
			t.Fatalf("часть ключа на экране: %q -> %q", message, shown)
		}
		if strings.ContainsAny(shown, "\x1b\n\u0085") {
			t.Fatalf("управляющий символ на экране: %q", shown)
		}
	}
	if connection.redacted("обычная ошибка: model not found") != "обычная ошибка: model not found" {
		t.Fatal("текст без ключа должен оставаться как есть")
	}
}

// Сбой посреди замены не оставляет старый ключ вне litellm.key, а удаление
// ключа убирает и резервную копию, и временные файлы прерванной записи.
func TestOrchestratorClearRemovesLeftoverSecrets(t *testing.T) {
	_, store := orchestratorRoot(t)
	store.save(orchestratorProfile{BaseURL: "https://litellm.example.com", Model: fixtureModel}, fixtureKey)
	// Прерванная запись: резервная копия и временные файлы с ключом.
	os.WriteFile(filepath.Join(store.dir, orchestratorKeyPrevious), []byte(fixtureKey+"\n"), 0o600)
	os.WriteFile(filepath.Join(store.dir, ".litellm.key.123"), []byte(fixtureOtherKey+"\n"), 0o600)
	os.WriteFile(filepath.Join(store.dir, ".litellm.json.456"), []byte("{}"), 0o600)
	if err := store.clearKey(); err != nil {
		t.Fatal(err)
	}
	entries, _ := os.ReadDir(store.dir)
	for _, entry := range entries {
		if entry.Name() != orchestratorProfileName && entry.Name() != orchestratorLockName {
			t.Fatalf("после удаления ключа остался %s", entry.Name())
		}
	}
	// Во время замены litellm.key не пропадает: сбой между шагами виден как
	// прежний ключ, а не как «ключа нет».
	store.save(orchestratorProfile{BaseURL: "https://litellm.example.com", Model: fixtureModel}, fixtureKey)
	store.rename = func(from, to string) error {
		if filepath.Base(to) == orchestratorKeyName {
			if !store.keyPresent() {
				t.Fatal("во время замены litellm.key отсутствует")
			}
			return errors.New("сбой")
		}
		return os.Rename(from, to)
	}
	store.save(orchestratorProfile{BaseURL: "https://litellm.example.com", Model: fixtureModel}, fixtureOtherKey)
	if readFile(t, store.keyPath()) != fixtureKey+"\n" {
		t.Fatal("после сбоя ключ не прежний")
	}
	// Следующее сохранение убирает остатки прерванной записи.
	os.WriteFile(filepath.Join(store.dir, ".litellm.key.789"), []byte(fixtureOtherKey+"\n"), 0o600)
	store.rename = os.Rename
	store.save(orchestratorProfile{BaseURL: "https://litellm.example.com", Model: fixtureModel}, "")
	if leftovers, _ := filepath.Glob(filepath.Join(store.dir, ".litellm.*")); len(leftovers) != 0 {
		t.Fatalf("остались временные файлы: %v", leftovers)
	}
}

// Второй экземпляр не пишет одновременно с первым, а неудавшийся откат
// не выдаётся за «прежние настройки остались».
func TestOrchestratorStoreLockAndRollbackFailure(t *testing.T) {
	_, store := orchestratorRoot(t)
	profile := orchestratorProfile{BaseURL: "https://litellm.example.com", Model: fixtureModel}
	store.save(profile, fixtureKey)
	release, err := store.lock()
	if err != nil {
		t.Fatal(err)
	}
	if err := store.save(profile, fixtureOtherKey); err == nil || !strings.Contains(err.Error(), "другой экземпляр") {
		t.Fatalf("сохранение под чужой блокировкой: %v", err)
	}
	if err := store.clearKey(); err == nil || !store.keyPresent() {
		t.Fatal("удаление под чужой блокировкой прошло")
	}
	release()
	store.rename = func(from, to string) error {
		if filepath.Base(to) == orchestratorProfileName {
			return errors.New("диск переполнен")
		}
		if filepath.Base(to) == orchestratorKeyName && strings.Contains(filepath.Base(from), "previous") {
			return errors.New("откат не удался")
		}
		return os.Rename(from, to)
	}
	err = store.save(profile, fixtureOtherKey)
	if !errors.Is(err, errRollbackFailed) {
		t.Fatalf("неудавшийся откат должен быть отдельной ошибкой, получено %v", err)
	}
}

// Сохранение из TUI не сбрасывает поля пилота, которые форма не показывает.
func TestOrchestratorSaveKeepsPilotTuning(t *testing.T) {
	_, store := orchestratorRoot(t)
	store.ensureDir()
	os.WriteFile(store.profilePath(), []byte(`{"provider":"litellm","base_url":"https://litellm.example.com/v1",`+
		`"model":"`+fixtureModel+`","api_key_file":"x","ca_file":"","structured_output":"prompt","timeout":900}`), 0o644)
	loaded, _, err := store.load()
	if err != nil || loaded.Model != fixtureModel {
		t.Fatalf("профиль 0644 без секрета должен читаться: %+v %v", loaded, err)
	}
	loaded.Model = "corp-general"
	if err := store.save(loaded, fixtureKey); err != nil {
		t.Fatal(err)
	}
	var settings pilotSettings
	json.Unmarshal([]byte(readFile(t, store.profilePath())), &settings)
	if settings.StructuredOutput != "prompt" || settings.Timeout != 900 || fileMode(t, store.profilePath()) != 0o600 {
		t.Fatalf("сохранение сбросило настройки пилота: %+v, права %o", settings, fileMode(t, store.profilePath()))
	}
}

// Ключ с лишними правами не выдаётся за 0600, а сохранение их сужает.
func TestOrchestratorLooseKeyIsReportedAndTightened(t *testing.T) {
	root, store := orchestratorRoot(t)
	store.save(orchestratorProfile{BaseURL: "https://litellm.example.com", Model: fixtureModel}, fixtureKey)
	os.Chmod(store.keyPath(), 0o644)
	if store.keyState() != keyLoose {
		t.Fatal("ключ 0644 должен считаться ключом с лишними правами")
	}
	view := orchestratorView{store: store, keyState: store.keyState()}
	if status := view.keyStatus(); strings.Contains(status, "0600)") || !strings.Contains(status, "шире 0600") {
		t.Fatalf("статус ключа: %q", status)
	}
	_ = root
	if err := store.save(orchestratorProfile{BaseURL: "https://litellm.example.com", Model: fixtureModel}, ""); err != nil {
		t.Fatal(err)
	}
	if fileMode(t, store.keyPath()) != 0o600 || store.keyState() != keySaved {
		t.Fatal("сохранение должно сузить права ключа до 0600")
	}
}

// Адрес с пустыми ? или #, невидимыми символами и испорченные значения файла
// не принимаются.
func TestOrchestratorRejectsTrickyValues(t *testing.T) {
	for _, value := range []string{"https://h#", "https://h?", "https://h/‮v1", "https://h/v1​"} {
		if checkOrchestratorURL(value) == "" {
			t.Fatalf("адрес %q принят", value)
		}
	}
	if checkOrchestratorModel("corp‮model") == "" || checkOrchestratorCA("/etc/\x1b[2Jca.pem") == "" {
		t.Fatal("невидимые и управляющие символы в модели или пути CA приняты")
	}
	_, store := orchestratorRoot(t)
	store.ensureDir()
	for _, body := range []string{
		`{"provider":"ollama","base_url":"https://h","model":"m"}`,
		`{"provider":"litellm","base_url":"https://h","model":"m\u001b[2J"}`,
		`{"provider":"litellm","base_url":"http://h","model":"m"}`,
	} {
		os.WriteFile(store.profilePath(), []byte(body), 0o600)
		if _, _, err := store.load(); !errors.Is(err, errProfileDamaged) {
			t.Fatalf("испорченный профиль принят: %s", body)
		}
	}
}

// В скрытом поле ключа стрелки не двигают невидимый курсор: ввод всегда в
// конец; после сохранения введённый ключ забывается.
func TestOrchestratorKeyFieldAndForget(t *testing.T) {
	form := newOrchestratorForm(orchestratorProfile{})
	form.focus = orchestratorKey
	for _, key := range []string{"abcd", "\x1b[D", "\x1b[D", "\x01", "efgh"} {
		form, _ = form.apply([]byte(key))
	}
	if form.key.text() != "abcdefgh" {
		t.Fatalf("ввод после стрелок попал в середину ключа: %q", form.key.text())
	}
	root, store := orchestratorRoot(t)
	view := orchestratorView{store: store}
	view.form = newOrchestratorForm(orchestratorProfile{})
	view.form.url = view.form.url.replace("https://litellm.example.com")
	view.form.model = view.form.model.replace(fixtureModel)
	view.form.key = view.form.key.replace(fixtureKey)
	view = saveOrchestrator(view)
	if view.form.key.text() != "" {
		t.Fatal("ключ остался в форме после сохранения")
	}
	_ = root
	// Узкий терминал: кнопка в фокусе видна.
	view.form.focus = orchestratorCancel
	frame := renderOrchestratorScreen(view, 50, 60)
	if !strings.Contains(frame, "> [ Отмена ]") {
		t.Fatal("в узком окне кнопка «Отмена» в фокусе не видна")
	}
}
