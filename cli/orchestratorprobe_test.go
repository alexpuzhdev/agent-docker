package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"encoding/pem"
)

// scriptedLiteLLM — подставной LiteLLM с журналом тел запросов и настраиваемым
// поведением: задержки, отказ от параметров лимита, закрытый список моделей,
// поток SSE с паузами. Ключ в отказах он повторяет нарочно.
type scriptedLiteLLM struct {
	server   *httptest.Server
	caFile   string
	mutex    sync.Mutex
	behavior sync.Mutex
	posts    []map[string]any
	gets     int
	// Поведение.
	modelsStatus  int
	modelsDelay   time.Duration
	chatDelay     time.Duration
	rejects       map[string]string // параметр -> текст отказа
	chatStatus    int
	chatMessage   string
	content       string
	finish        string
	streamChunks  []string
	streamPause   time.Duration
	streamStallAt int // после стольких кусков поток замолкает
	// streamTruncate — поток закрывается без finish_reason и [DONE].
	streamTruncate bool
	// modelsBody — тело ответа /models вместо стандартного списка.
	modelsBody string
	// streamRaw — строки потока как есть (вместо streamChunks).
	streamRaw []string
	// errorBodyStall — заголовки 400 приходят, а тело ошибки не приходит.
	errorBodyStall bool
	// rawPauses — пауза перед строкой streamRaw с этим номером; rawHold —
	// после streamRaw соединение остаётся открытым до отмены запроса.
	rawPauses map[int]time.Duration
	rawHold   bool
	// streamOptionsError — на запрос со stream_options сервер отвечает 200
	// и событием ошибки в потоке с этим текстом.
	streamOptionsError string
}

func newScriptedLiteLLM(t *testing.T) *scriptedLiteLLM {
	t.Helper()
	fake := &scriptedLiteLLM{modelsStatus: http.StatusOK, content: "Готов.", finish: "stop", rejects: map[string]string{}}
	fake.server = httptest.NewTLSServer(http.HandlerFunc(fake.serve))
	t.Cleanup(fake.server.Close)
	fake.caFile = filepath.Join(t.TempDir(), "ca.pem")
	os.WriteFile(fake.caFile, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: fake.server.Certificate().Raw}), 0o600)
	return fake
}

func (fake *scriptedLiteLLM) profile() orchestratorProfile {
	return orchestratorProfile{BaseURL: fake.server.URL + "/litellm/v1", Model: fixtureModel, CAFile: fake.caFile}
}

func (fake *scriptedLiteLLM) connection(t *testing.T) modelConnection {
	t.Helper()
	connection, err := newModelConnection(fake.profile(), fixtureKey)
	if err != nil {
		t.Fatal(err)
	}
	return connection
}

func (fake *scriptedLiteLLM) recorded() (int, []map[string]any) {
	fake.mutex.Lock()
	defer fake.mutex.Unlock()
	return fake.gets, append([]map[string]any{}, fake.posts...)
}

func (fake *scriptedLiteLLM) serve(writer http.ResponseWriter, request *http.Request) {
	fake.behavior.Lock()
	defer fake.behavior.Unlock()
	writer.Header().Set("Content-Type", "application/json")
	if request.Header.Get("Authorization") != "Bearer "+fixtureKey {
		writer.WriteHeader(http.StatusUnauthorized)
		io.WriteString(writer, `{"error":{"message":"Invalid key `+request.Header.Get("Authorization")+`"}}`)
		return
	}
	if request.Method == http.MethodGet && strings.HasSuffix(request.URL.Path, "/models") {
		fake.mutex.Lock()
		fake.gets++
		fake.mutex.Unlock()
		time.Sleep(fake.modelsDelay)
		if fake.modelsStatus != http.StatusOK {
			writer.WriteHeader(fake.modelsStatus)
			io.WriteString(writer, `{"error":{"message":"listing models is not allowed for this key"}}`)
			return
		}
		if fake.modelsBody != "" {
			io.WriteString(writer, fake.modelsBody)
			return
		}
		io.WriteString(writer, `{"data":[{"id":"`+fixtureModel+`"},{"id":"corp-coder-large-2025"},{"id":"other"}]}`)
		return
	}
	var body map[string]any
	json.NewDecoder(request.Body).Decode(&body)
	fake.mutex.Lock()
	fake.posts = append(fake.posts, body)
	fake.mutex.Unlock()
	for parameter, message := range fake.rejects {
		if _, sent := body[parameter]; sent {
			writer.WriteHeader(http.StatusBadRequest)
			io.WriteString(writer, `{"error":{"message":"`+message+`"}}`)
			return
		}
	}
	select {
	case <-time.After(fake.chatDelay):
	case <-request.Context().Done():
		return
	}
	if fake.errorBodyStall {
		writer.WriteHeader(http.StatusBadRequest)
		writer.(http.Flusher).Flush()
		<-request.Context().Done()
		return
	}
	if _, sent := body["stream_options"]; sent && fake.streamOptionsError != "" {
		writer.Header().Set("Content-Type", "text/event-stream")
		writer.WriteHeader(http.StatusOK)
		encoded, _ := json.Marshal(fake.streamOptionsError)
		// role-only chunk до ошибки: он не считается началом ответа.
		io.WriteString(writer, "data: {\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"\"}}]}\n\n")
		fmt.Fprintf(writer, "data: {\"error\":{\"message\":%s,\"code\":400}}\n\n", encoded)
		return
	}
	if body["stream"] == true && fake.streamRaw != nil {
		writer.Header().Set("Content-Type", "Text/Event-Stream; charset=utf-8")
		writer.WriteHeader(http.StatusOK)
		for index, row := range fake.streamRaw {
			select {
			case <-time.After(fake.rawPauses[index]):
			case <-request.Context().Done():
				return
			}
			io.WriteString(writer, row)
			writer.(http.Flusher).Flush()
		}
		if fake.rawHold {
			<-request.Context().Done()
		}
		return
	}
	if fake.chatStatus != 0 {
		writer.WriteHeader(fake.chatStatus)
		io.WriteString(writer, `{"error":{"message":"`+fake.chatMessage+`"}}`)
		return
	}
	if body["stream"] == true && fake.streamChunks != nil {
		writer.Header().Set("Content-Type", "text/event-stream")
		writer.WriteHeader(http.StatusOK)
		flusher := writer.(http.Flusher)
		for index, chunk := range fake.streamChunks {
			if fake.streamStallAt > 0 && index == fake.streamStallAt {
				<-request.Context().Done()
				return
			}
			encoded, _ := json.Marshal(chunk)
			fmt.Fprintf(writer, "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":%s}}]}\n\n", encoded)
			flusher.Flush()
			select {
			case <-time.After(fake.streamPause):
			case <-request.Context().Done():
				return
			}
		}
		if fake.streamTruncate {
			return
		}
		io.WriteString(writer, "data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
		flusher.Flush()
		return
	}
	encoded, _ := json.Marshal(fake.content)
	fmt.Fprintf(writer, `{"object":"chat.completion","choices":[{"index":0,"message":{"role":"assistant","content":%s},"finish_reason":%q}]}`,
		encoded, fake.finish)
}

// Быстрая проверка — только GET /v1/models: генерации нет, и медленная
// модель её не замедляет (так «модель отвечает 63 с» и появлялось).
func TestAccessCheckDoesNotGenerate(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.chatDelay = 3 * time.Second
	started := time.Now()
	result := fake.connection(t).checkAccess(context.Background())
	gets, posts := fake.recorded()
	if !result.ok() || gets != 1 || len(posts) != 0 {
		t.Fatalf("итог %v, GET %d, POST %d: %v", result.state, gets, len(posts), result.lines)
	}
	if time.Since(started) > time.Second {
		t.Fatal("быстрая проверка ждала генерацию")
	}
}

func TestAccessCheckOutcomes(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	connection := fake.connection(t)
	connection.model = "corp-coder"
	result := connection.checkAccess(context.Background())
	text := strings.Join(result.lines, "\n")
	if result.state != checkFailed || !strings.Contains(text, "нужен точный ID") || !strings.Contains(text, "corp-coder-large-2025") {
		t.Fatalf("неточный ID: %v %q", result.state, text)
	}
	fake.behavior.Lock()
	fake.modelsStatus = http.StatusForbidden
	fake.behavior.Unlock()
	result = fake.connection(t).checkAccess(context.Background())
	text = strings.Join(result.lines, "\n")
	if result.state != checkUnconfirmed || !strings.Contains(text, "не подтверждён") {
		t.Fatalf("закрытый список: %v %q", result.state, text)
	}
	if _, posts := fake.recorded(); len(posts) != 0 {
		t.Fatal("быстрая проверка отправила POST")
	}
}

func TestAccessCheckTimeout(t *testing.T) {
	saved := accessCheckLimit
	accessCheckLimit = 200 * time.Millisecond
	defer func() { accessCheckLimit = saved }()
	fake := newScriptedLiteLLM(t)
	fake.modelsDelay = time.Second
	started := time.Now()
	result := fake.connection(t).checkAccess(context.Background())
	if result.ok() || !strings.Contains(strings.Join(result.lines, " "), "прерван по сроку") ||
		time.Since(started) > 800*time.Millisecond {
		t.Fatalf("срок быстрой проверки не соблюдён: %v за %v", result.lines, time.Since(started))
	}
}

// Сверяем десятые доли секунды с измеренным интервалом. Время локального
// HTTP и TLS под -race нельзя приравнять к нулю.
func containsReportedTime(text, before, after string, low, high time.Duration) bool {
	const step = 100 * time.Millisecond
	for d := low.Round(step); d <= high.Round(step); d += step {
		if strings.Contains(text, before+seconds(d)+after) {
			return true
		}
	}
	return false
}

// Пробный запрос: лимит вывода всегда передаётся, время измеряется отдельно.
func TestProbeSendsOutputLimit(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.chatDelay = 300 * time.Millisecond
	started := time.Now()
	result := fake.connection(t).probe(context.Background())
	elapsed := time.Since(started)
	gets, posts := fake.recorded()
	if !result.ok() || gets != 0 || len(posts) != 1 {
		t.Fatalf("итог %v, GET %d, POST %d", result.state, gets, len(posts))
	}
	if posts[0]["max_completion_tokens"] != float64(probeOutputTokens) || posts[0]["max_tokens"] != nil ||
		posts[0]["stream"] != false {
		t.Fatalf("тело пробного запроса: %v", posts[0])
	}
	if text := strings.Join(result.lines, " "); !containsReportedTime(text, "ответила за ", " (", fake.chatDelay, elapsed) ||
		!strings.Contains(text, "max_completion_tokens=32") {
		t.Fatalf("итог: %q", text)
	}
}

// Явный отказ от max_completion_tokens — одна попытка с max_tokens; отказ
// от обоих — остановка без запроса без лимита; прочие 400 не повторяются.
func TestProbeOutputLimitCompatibility(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.rejects["max_completion_tokens"] = "Unrecognized request argument supplied: max_completion_tokens"
	result := fake.connection(t).probe(context.Background())
	_, posts := fake.recorded()
	text := strings.Join(result.lines, " ")
	if !result.ok() || len(posts) != 2 || posts[1]["max_tokens"] != float64(probeOutputTokens) ||
		posts[1]["max_completion_tokens"] != nil || !strings.Contains(text, "Сервер отклонил max_completion_tokens") {
		t.Fatalf("переход на max_tokens: %v %q %v", result.state, text, posts)
	}
	fake = newScriptedLiteLLM(t)
	fake.rejects["max_completion_tokens"] = "Unsupported parameter: 'max_completion_tokens'"
	fake.rejects["max_tokens"] = "Unsupported parameter: 'max_tokens' is not supported with this model."
	result = fake.connection(t).probe(context.Background())
	_, posts = fake.recorded()
	if result.ok() || len(posts) != 2 || !strings.Contains(strings.Join(result.lines, " "), "без лимита вывода не отправлялся") {
		t.Fatalf("отказ от обоих: %v %v", result.lines, len(posts))
	}
	for _, body := range posts {
		if body["max_tokens"] == nil && body["max_completion_tokens"] == nil {
			t.Fatal("отправлен запрос без лимита вывода")
		}
	}
	fake = newScriptedLiteLLM(t)
	fake.chatStatus, fake.chatMessage = http.StatusBadRequest, "Invalid model name passed in model=x"
	fake.connection(t).probe(context.Background())
	if _, posts = fake.recorded(); len(posts) != 1 {
		t.Fatalf("отказ не из-за параметра повторён: %d запросов", len(posts))
	}
}

// 403 описывается словами сервера: бюджет не придумывается.
func TestProbeForbiddenIsNotBudget(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.chatStatus, fake.chatMessage = http.StatusForbidden, "key not allowed to access model=corp-coder-large"
	result := fake.connection(t).probe(context.Background())
	text := strings.Join(result.lines, " ")
	if !strings.Contains(text, "Доступ запрещён (403)") || !strings.Contains(text, "not allowed") ||
		strings.Contains(strings.ToLower(text), "бюджет") {
		t.Fatalf("403: %q", text)
	}
}

func TestProbeTimeoutAndCancel(t *testing.T) {
	saved := probeLimit
	probeLimit = 300 * time.Millisecond
	defer func() { probeLimit = saved }()
	fake := newScriptedLiteLLM(t)
	fake.chatDelay = 5 * time.Second
	started := time.Now()
	result := fake.connection(t).probe(context.Background())
	if result.ok() || !strings.Contains(strings.Join(result.lines, " "), "прерван по сроку") || time.Since(started) > 2*time.Second {
		t.Fatalf("срок пробы: %v за %v", result.lines, time.Since(started))
	}
	probeLimit = saved
	ctx, cancel := context.WithCancel(context.Background())
	time.AfterFunc(200*time.Millisecond, cancel)
	started = time.Now()
	result = fake.connection(t).probe(ctx)
	if result.ok() || !strings.Contains(strings.Join(result.lines, " "), "прерван (Esc)") || time.Since(started) > 2*time.Second {
		t.Fatalf("отмена пробы: %v за %v", result.lines, time.Since(started))
	}
}

// Рассуждающая модель расходует лимит до текста: пустой ответ с
// finish_reason=length — связь есть, а не отказ.
func TestProbeEmptyAnswerAtLimit(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.content, fake.finish = "", "length"
	result := fake.connection(t).probe(context.Background())
	if !result.ok() || !strings.Contains(strings.Join(result.lines, " "), "лимит вывода израсходован") {
		t.Fatalf("пустой ответ у лимита: %v", result.lines)
	}
}

// Экран: две отдельные кнопки, подпись — реальная операция, без сменяющихся
// выдуманных фаз.
func TestOrchestratorScreenSeparateChecks(t *testing.T) {
	root, store := orchestratorRoot(t)
	fake := newScriptedLiteLLM(t)
	store.save(fake.profile(), fixtureKey)
	typeInput(t, "\t", "\r", "\t", "\r", "\x1b")
	output := &strings.Builder{}
	orchestratorScreen(root, streams{output: output, errors: io.Discard})
	screen := output.String()
	for _, expected := range []string{"[ Проверить ключ и модель ]", "[ Пробный запрос ]",
		"GET /v1/models: ключ и ID модели, без генерации", "POST /v1/chat/completions: пробный запрос, лимит вывода 32"} {
		if !strings.Contains(screen, expected) {
			t.Fatalf("на экране нет %q", expected)
		}
	}
	for _, invented := range []string{"проверяется TLS", "подключается к LiteLLM", "модель отвечает"} {
		if strings.Contains(screen, invented) {
			t.Fatalf("выдуманная фаза %q на экране", invented)
		}
	}
	gets, posts := fake.recorded()
	if gets != 1 || len(posts) != 1 {
		t.Fatalf("GET %d, POST %d", gets, len(posts))
	}
}

// --- Замечания независимого ревью 0004. ---

// Сроки по умолчанию — те, что обещаны в интерфейсе и README.
func TestDefaultCheckLimits(t *testing.T) {
	if accessCheckLimit != 10*time.Second || probeLimit != 2*time.Minute || probeOutputTokens != 32 {
		t.Fatalf("сроки %v %v, лимит %d", accessCheckLimit, probeLimit, probeOutputTokens)
	}
}

// Отказ от параметра распознаётся по сырому ответу, а не по обрезанному
// тексту на экране; ошибка диапазона — не отказ.
func TestRejectsParameterClassification(t *testing.T) {
	long := strings.Repeat("litellm.BadRequestError: AzureException - ", 8) +
		"Unsupported parameter: 'max_tokens' is not supported with this model."
	cases := []struct {
		body      string
		parameter string
		want      bool
	}{
		{`{"error":{"message":"` + long + `"}}`, "max_tokens", true},
		{`{"error":{"message":"x","param":"max_tokens","code":"unsupported_parameter"}}`, "max_tokens", true},
		{`{"error":{"message":"Unrecognized request argument supplied: max_completion_tokens"}}`, "max_completion_tokens", true},
		{`{"detail":[{"type":"extra_forbidden","loc":["body","max_completion_tokens"],"msg":"Extra inputs are not permitted"}]}`, "max_completion_tokens", true},
		{`{"error":{"message":"Invalid 'max_completion_tokens': integer above maximum value. Expected a value <= 1024, but got 2048 instead."}}`, "max_completion_tokens", false},
		{`{"error":{"message":"Invalid model name passed in model=x"}}`, "max_tokens", false},
		{`{"error":{"message":"Unsupported parameter: 'max_tokens'"}}`, "max_completion_tokens", false},
	}
	for index, item := range cases {
		if got := rejectsParameter(http.StatusBadRequest, []byte(item.body), item.parameter); got != item.want {
			t.Fatalf("случай %d: %v, ожидалось %v", index, got, item.want)
		}
	}
	if rejectsParameter(http.StatusForbidden, []byte(`{"error":{"message":"max_tokens not supported"}}`), "max_tokens") {
		t.Fatal("403 не отказ от параметра")
	}
}

// Принятый параметр лимита запоминается: второй запрос не переспрашивает.
func TestAcceptedLimitIsRemembered(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.rejects["max_completion_tokens"] = "Unsupported parameter: 'max_completion_tokens'"
	connection := fake.connection(t)
	connection.probe(context.Background())
	connection.probe(context.Background())
	_, posts := fake.recorded()
	if len(posts) != 3 || posts[2]["max_tokens"] == nil {
		t.Fatalf("второй запрос переспросил параметр: %d запросов", len(posts))
	}
}

// Поток: "error": null — не ошибка; событие ошибки посреди потока — ошибка;
// многострочное событие и комментарии разбираются; строка длиннее 1 МБ
// обрывает поток.
func TestStreamParsingEdgeCases(t *testing.T) {
	stream := func(rows ...string) (completion, error) {
		fake := newScriptedLiteLLM(t)
		fake.streamRaw = rows
		return fake.connection(t).complete(context.Background(), []chatMessage{{"user", "Ау"}}, 16, true, 0, nil)
	}
	result, err := stream(": keep-alive\n\n",
		"data: {\"choices\":[{\"delta\":{\"content\":\"При\"}}],\"error\":null}\r\n\r\n",
		"data: {\"choices\":[{\"delta\":\n", "data: {\"content\":\"вет\"}}]}\n\n",
		"data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n", "data: [DONE]\n\n")
	if err != nil || result.text != "Привет" || !result.streamed {
		t.Fatalf("поток: %q %v", result.text, err)
	}
	_, err = stream("data: {\"choices\":[{\"delta\":{\"content\":\"a\"}}]}\n\n",
		"data: {\"error\":{\"message\":\"model overloaded\"}}\n\n")
	if err == nil || !strings.Contains(err.Error(), "Ошибка в потоке ответа: model overloaded") {
		t.Fatalf("событие ошибки: %v", err)
	}
	_, err = stream("data: " + strings.Repeat("x", streamLineLimit+10))
	if err == nil || !strings.Contains(err.Error(), "длиннее 1 МБ") {
		t.Fatalf("длинная строка: %v", err)
	}
}

// Медленный, но живой поток длиннее срока простоя не обрывается: срок
// сдвигается каждым куском.
func TestSlowAliveStreamOutlivesIdleLimit(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamChunks = []string{"a", "b", "c", "d", "e", "f"}
	fake.streamPause = 150 * time.Millisecond
	connection := fake.connection(t)
	connection.streamIdle = 300 * time.Millisecond
	result, err := connection.complete(context.Background(), []chatMessage{{"user", "Ау"}}, 16, true, 0, nil)
	if err != nil || result.text != "abcdef" || result.total < 600*time.Millisecond {
		t.Fatalf("живой поток оборван: %q %v за %v", result.text, err, result.total)
	}
}

// Тело ошибки тоже под сроком простоя: зависший сервер не держит экран.
func TestErrorBodyHasDeadline(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.errorBodyStall = true
	connection := fake.connection(t)
	connection.streamIdle = 200 * time.Millisecond
	started := time.Now()
	_, err := connection.complete(context.Background(), []chatMessage{{"user", "Ау"}}, 16, true, 0, nil)
	if err == nil || !strings.Contains(err.Error(), "замолчала") || time.Since(started) > 2*time.Second {
		t.Fatalf("зависшее тело ошибки: %v за %v", err, time.Since(started))
	}
}

type fakeTimeout struct{ text string }

func (failure fakeTimeout) Error() string { return failure.text }
func (fakeTimeout) Timeout() bool         { return true }
func (fakeTimeout) Temporary() bool       { return true }

// Формулировки сроков: рукопожатие TLS отдельно, без «за 0 с» у чата.
func TestTransportTimeoutWording(t *testing.T) {
	connection := modelConnection{key: fixtureKey}
	if text := connection.transportProblem(fakeTimeout{"net/http: TLS handshake timeout"}, probeLimit); !strings.Contains(text, "TLS-рукопожатие") {
		t.Fatalf("рукопожатие: %q", text)
	}
	if text := connection.transportProblem(fakeTimeout{"read: i/o timeout"}, 0); strings.Contains(text, "0 с") ||
		!strings.Contains(text, "истёк срок ожидания сети") {
		t.Fatalf("срок без общего лимита: %q", text)
	}
	if text := connection.transportProblem(context.DeadlineExceeded, probeLimit); !strings.Contains(text, "нет ответа за 2 мин") {
		t.Fatalf("срок пробы: %q", text)
	}
}

// Пустой список и маршруты-маски ничего не доказывают: «не подтверждено».
func TestAccessCheckEmptyOrWildcardList(t *testing.T) {
	for _, body := range []string{`{"object":"list"}`, `{"data":[]}`, `{"data":[{"id":"openai/*"},{"id":"other"}]}`} {
		fake := newScriptedLiteLLM(t)
		fake.modelsBody = body
		result := fake.connection(t).checkAccess(context.Background())
		if result.state != checkUnconfirmed || !strings.Contains(strings.Join(result.lines, " "), "не подтверждён") {
			t.Fatalf("%s: %v %v", body, result.state, result.lines)
		}
	}
}
