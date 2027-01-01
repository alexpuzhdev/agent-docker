package main

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"
)

// Тесты индикации и метрик потока чата: reasoning_content, время до первого
// фрагмента и до первого текста, usage через stream_options.

// reasoningSecret — текст рассуждения в моках: он не должен появляться ни на
// экране, ни в пометках, ни в контексте.
const reasoningSecret = "скрытое-рассуждение-Q7"

func sse(payload string) string { return "data: " + payload + "\n\n" }

// reasoningStream — role-only и keepalive, рассуждение, видимый текст,
// finish_reason без usage, затем usage-only chunk и [DONE].
func reasoningStream(usage string) []string {
	return []string{
		sse(`{"choices":[{"index":0,"delta":{"role":"assistant","content":""}}]}`),
		": keepalive\n\n",
		sse(`{"choices":[{"index":0,"delta":{"reasoning_content":"` + reasoningSecret + ` часть 1"}}]}`),
		sse(`{"choices":[{"index":0,"delta":{"reasoning_content":" часть 2","content":null}}]}`),
		sse(`{"choices":[{"index":0,"delta":{"content":"Отв"}}]}`),
		sse(`{"choices":[{"index":0,"delta":{"content":"ет"}}]}`),
		sse(`{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}`),
		sse(`{"choices":[],"usage":` + usage + `}`),
		sse("[DONE]"),
	}
}

func assertNoSecrets(t *testing.T, session *chatSession, extra ...string) {
	t.Helper()
	texts := append([]string{}, extra...)
	for _, entry := range session.view() {
		texts = append(texts, entry.text, entry.note)
	}
	for _, message := range session.context {
		encoded, _ := json.Marshal(message)
		texts = append(texts, string(encoded))
	}
	for _, text := range texts {
		if strings.Contains(text, reasoningSecret) || strings.Contains(text, fixtureKey) {
			t.Fatalf("утечка рассуждения или ключа: %q", text)
		}
	}
}

// reasoning → текст → usage: индикатор «Модель рассуждает» без текста
// рассуждения, три времени по отдельности, reasoning_tokens из usage-only
// chunk, в запросе stream_options.include_usage и прежний лимит.
func TestChatReasoningThenTextThenUsage(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamRaw = reasoningStream(`{"prompt_tokens":62,"completion_tokens":40,"completion_tokens_details":{"reasoning_tokens":31}}`)
	fake.rawPauses = map[int]time.Duration{2: 150 * time.Millisecond, 4: 400 * time.Millisecond}
	session := chatSessionFor(t, fake)
	done := make(chan error, 1)
	go func() { done <- session.send(context.Background(), "Привет") }()
	var frame string
	for deadline := time.Now().Add(2 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		if entry := lastEntry(session); entry.reasoning && entry.text == "" {
			frame = renderChatScreen(chatView{model: fixtureModel, session: session}, 100, 30)
			break
		}
	}
	if !strings.Contains(frame, "Модель рассуждает") || !strings.Contains(frame, "ждём ответ") ||
		strings.Contains(frame, reasoningSecret) {
		t.Fatalf("индикатор рассуждения: %q", frame)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	entry := lastEntry(session)
	if entry.text != "Ответ" || !strings.Contains(entry.note, "reasoning_tokens 31") ||
		!strings.Contains(entry.note, "completion_tokens 40") || !strings.Contains(entry.note, "до первого фрагмента") ||
		!strings.Contains(entry.note, "до первого текста") {
		t.Fatalf("ответ и метрики: %+v", entry)
	}
	if len(session.context) != 2 || session.context[1].(chatMessage).Content != "Ответ" {
		t.Fatalf("контекст: %+v", session.context)
	}
	assertNoSecrets(t, session, renderChatScreen(chatView{model: fixtureModel, session: session}, 100, 30))
	_, posts := fake.recorded()
	options, _ := posts[0]["stream_options"].(map[string]any)
	if len(posts) != 1 || options["include_usage"] != true || posts[0]["max_completion_tokens"] != float64(chatOutputTokens) ||
		posts[0]["temperature"] != nil || posts[0]["reasoning_effort"] != nil {
		t.Fatalf("запрос: %+v", posts)
	}
}

// Времена: role-only и keepalive не считаются фрагментом; первый текст
// позже первого фрагмента на время рассуждения.
func TestStreamTimingsSeparateReasoningFromText(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamRaw = reasoningStream(`{"completion_tokens":5,"completion_tokens_details":{"reasoning_tokens":3}}`)
	fake.rawPauses = map[int]time.Duration{2: 200 * time.Millisecond, 4: 300 * time.Millisecond}
	connection := fake.connection(t)
	result, err := connection.completeWith(context.Background(), generationRequest{
		messages: []any{chatMessage{"user", "Ау"}}, tokens: 16, stream: true, usage: true})
	if err != nil || !result.reasoning || !result.firstFragment.known || !result.firstContent.known {
		t.Fatalf("итог: %+v %v", result, err)
	}
	if result.firstFragment.duration < 200*time.Millisecond {
		t.Fatalf("role-only или keepalive засчитан фрагментом: %v", result.firstFragment.duration)
	}
	if result.firstContent.duration-result.firstFragment.duration < 250*time.Millisecond ||
		result.total < result.firstContent.duration {
		t.Fatalf("времена: фрагмент %v, текст %v, всего %v", result.firstFragment.duration,
			result.firstContent.duration, result.total)
	}
	if result.text != "Ответ" || !result.usage.present || *result.usage.reasoningTokens != 3 {
		t.Fatalf("текст и usage: %+v", result)
	}
}

// usage с reasoning_tokens=0 показывается как ноль; usage без
// reasoning_tokens и отсутствие usage различаются.
func TestChatUsageZeroMissingAndAbsent(t *testing.T) {
	cases := []struct {
		rows []string
		want string
	}{
		{[]string{sse(`{"choices":[{"delta":{"content":"ок"},"finish_reason":"stop"}],"usage":{"completion_tokens":1,"completion_tokens_details":{"reasoning_tokens":0}}}`), sse("[DONE]")},
			"reasoning_tokens 0, completion_tokens 1"},
		{[]string{sse(`{"choices":[{"delta":{"content":"ок"}}]}`), sse(`{"choices":[{"delta":{},"finish_reason":"stop"}]}`),
			sse(`{"choices":[],"usage":{"completion_tokens":1}}`), sse("[DONE]")},
			"в usage нет reasoning_tokens, completion_tokens 1"},
		{[]string{sse(`{"choices":[{"delta":{"content":"ок"}}]}`), sse(`{"choices":[{"delta":{},"finish_reason":"stop"}],"usage":null}`), sse("[DONE]")},
			"сервер не прислал usage"},
		// Конец тела после finish_reason без usage и без [DONE] — ответ полный.
		{[]string{sse(`{"choices":[{"delta":{"content":"ок"}}]}`), sse(`{"choices":[{"delta":{},"finish_reason":"stop"}]}`)},
			"сервер не прислал usage"},
	}
	for index, testCase := range cases {
		fake := newScriptedLiteLLM(t)
		fake.streamRaw = testCase.rows
		session := chatSessionFor(t, fake)
		if err := session.send(context.Background(), "Ау"); err != nil {
			t.Fatalf("случай %d: %v", index, err)
		}
		if entry := lastEntry(session); entry.text != "ок" || !strings.Contains(entry.note, testCase.want) {
			t.Fatalf("случай %d: %+v", index, entry)
		}
	}
}

// Обычный поток без рассуждения: индикатора нет, отсутствие usage не ломает ход.
func TestChatPlainStreamWithoutUsage(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamChunks = []string{"Просто ", "текст"}
	fake.streamPause = 50 * time.Millisecond
	session := chatSessionFor(t, fake)
	if err := session.send(context.Background(), "Ау"); err != nil {
		t.Fatal(err)
	}
	entry := lastEntry(session)
	if entry.text != "Просто текст" || entry.reasoning || strings.Contains(entry.note, "рассужда") ||
		!strings.Contains(entry.note, "сервер не прислал usage") {
		t.Fatalf("обычный поток: %+v", entry)
	}
}

// После finish_reason usage ждётся недолго и несдвигаемо: keepalive позже
// срока его не продлевают, ответ полный, а «всего» — время до конца ответа,
// без ожидания usage.
func TestUsageWaitIsBoundedAfterFinish(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamRaw = []string{sse(`{"choices":[{"delta":{"content":"Готово"}}]}`),
		sse(`{"choices":[{"delta":{},"finish_reason":"stop"}]}`), ": keepalive\n\n", ": keepalive\n\n", ": keepalive\n\n"}
	fake.rawPauses = map[int]time.Duration{2: 200 * time.Millisecond, 3: 200 * time.Millisecond, 4: 200 * time.Millisecond}
	fake.rawHold = true
	session := chatSessionFor(t, fake)
	session.connection.usageWait = 300 * time.Millisecond
	started := time.Now()
	if err := session.send(context.Background(), "Ау"); err != nil {
		t.Fatal(err)
	}
	// Если бы keepalive сдвигали срок, ход закончился бы не раньше 600+300 мс.
	spent := time.Since(started)
	if spent > 750*time.Millisecond {
		t.Fatalf("keepalive продлили ожидание usage: %v", spent)
	}
	entry := lastEntry(session)
	if entry.text != "Готово" || !strings.Contains(entry.note, "usage не пришёл за 0,3 с") ||
		!containsReportedTime(entry.note, ", ", " всего", 0, spent-session.connection.usageWait) {
		t.Fatalf("ожидание usage: %+v", entry)
	}
	if len(session.context) != 2 {
		t.Fatal("полный ответ не вошёл в контекст")
	}
}

// Ошибка, мусор или обрыв после finish_reason (пока ждётся usage) не
// выбрасывают полный ответ.
func TestFailureAfterFinishKeepsAnswer(t *testing.T) {
	for index, tail := range []string{sse(`{"error":{"message":"proxy hiccup"}}`), sse("not json"), "data: {\"choices\":["} {
		fake := newScriptedLiteLLM(t)
		fake.streamRaw = []string{sse(`{"choices":[{"delta":{"content":"Готово"}}]}`),
			sse(`{"choices":[{"delta":{},"finish_reason":"stop"}]}`), tail}
		session := chatSessionFor(t, fake)
		if err := session.send(context.Background(), "Ау"); err != nil {
			t.Fatalf("случай %d: %v", index, err)
		}
		if entry := lastEntry(session); entry.text != "Готово" || entry.failed ||
			!strings.Contains(entry.note, "usage не получен") || len(session.context) != 2 {
			t.Fatalf("случай %d: %+v", index, entry)
		}
	}
}

// Esc во время ожидания usage: ответ уже полный и остаётся в контексте.
func TestEscDuringUsageWaitKeepsAnswer(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamRaw = []string{sse(`{"choices":[{"delta":{"content":"Готово"}}]}`),
		sse(`{"choices":[{"delta":{},"finish_reason":"stop"}]}`)}
	fake.rawHold = true
	session := chatSessionFor(t, fake)
	session.connection.usageWait = 10 * time.Second
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- session.send(ctx, "Ау") }()
	for deadline := time.Now().Add(2 * time.Second); lastEntry(session).text != "Готово" && time.Now().Before(deadline); {
		time.Sleep(10 * time.Millisecond)
	}
	time.Sleep(50 * time.Millisecond)
	cancel()
	if err := <-done; err != nil {
		t.Fatalf("Esc после полного ответа: %v", err)
	}
	if entry := lastEntry(session); entry.failed || len(session.context) != 2 {
		t.Fatalf("после Esc: %+v", entry)
	}
}

// Отказ от stream_options и от max_completion_tokens в одном ходе: оба
// повтора по одному разу, лимит 2048 сохраняется, без лимита запроса нет.
func TestStreamOptionsAndLimitRefusedTogether(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.rejects["stream_options"] = "Unsupported parameter: stream_options"
	fake.rejects["max_completion_tokens"] = "Unsupported parameter: max_completion_tokens"
	fake.streamChunks = []string{"Ответ"}
	session := chatSessionFor(t, fake)
	if err := session.send(context.Background(), "Ау"); err != nil {
		t.Fatal(err)
	}
	_, posts := fake.recorded()
	last := posts[len(posts)-1]
	if len(posts) != 3 || last["stream_options"] != nil || last["max_tokens"] != float64(chatOutputTokens) {
		t.Fatalf("повторы: %+v", posts)
	}
	for _, post := range posts {
		if post["max_tokens"] == nil && post["max_completion_tokens"] == nil {
			t.Fatalf("запрос без лимита: %+v", post)
		}
	}
}

// Поле reasoning (vLLM) в потоке и reasoning_content в ответе без потока
// отмечаются, но текст рассуждения не показывается.
func TestReasoningFieldVariants(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamRaw = []string{sse(`{"choices":[{"delta":{"reasoning":"` + reasoningSecret + `"}}]}`),
		sse(`{"choices":[{"delta":{"content":"ок"},"finish_reason":"stop"}]}`), sse("[DONE]")}
	session := chatSessionFor(t, fake)
	if err := session.send(context.Background(), "Ау"); err != nil {
		t.Fatal(err)
	}
	if entry := lastEntry(session); !entry.reasoning || !strings.Contains(entry.note, "модель рассуждала") {
		t.Fatalf("поле reasoning: %+v", entry)
	}
	assertNoSecrets(t, session)

	fake = newScriptedLiteLLM(t)
	fake.content = "Целиком"
	connection := fake.connection(t)
	result, err := connection.completeWith(context.Background(), generationRequest{
		messages: []any{chatMessage{"user", "Ау"}}, tokens: 16, stream: false})
	if err != nil || result.reasoning || result.firstContent.known || result.firstFragment.known {
		t.Fatalf("без потока: %+v %v", result, err)
	}
}

// Esc во время рассуждения: ход прерван, в контекст не входит, текста
// рассуждения нигде нет.
func TestChatCancelDuringReasoning(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamRaw = reasoningStream(`{}`)[:3]
	fake.rawHold = true
	session := chatSessionFor(t, fake)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- session.send(ctx, "Ау") }()
	for deadline := time.Now().Add(2 * time.Second); !lastEntry(session).reasoning && time.Now().Before(deadline); {
		time.Sleep(10 * time.Millisecond)
	}
	cancel()
	err := <-done
	var failure *generationFailure
	if !errors.As(err, &failure) || !failure.canceled {
		t.Fatalf("отмена: %v", err)
	}
	if entry := lastEntry(session); !entry.failed || !strings.Contains(entry.note, "прервано (Esc)") || len(session.context) != 0 {
		t.Fatalf("после отмены: %+v, контекст %d", entry, len(session.context))
	}
	assertNoSecrets(t, session)
}

// Явный отказ от stream_options кодом 400: один повтор без него с тем же
// лимитом; следующий ход уже без stream_options; ключ из текста отказа не
// показывается.
func TestStreamOptionsRefusedRetriesOnceWithSameLimit(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.rejects["stream_options"] = "litellm.UnsupportedParamsError: stream_options is not supported. key " + fixtureKey
	fake.streamChunks = []string{"Ответ"}
	session := chatSessionFor(t, fake)
	if err := session.send(context.Background(), "Ау"); err != nil {
		t.Fatal(err)
	}
	_, posts := fake.recorded()
	if len(posts) != 2 || posts[0]["stream_options"] == nil || posts[1]["stream_options"] != nil ||
		posts[0]["max_completion_tokens"] != posts[1]["max_completion_tokens"] || posts[1]["max_tokens"] != nil {
		t.Fatalf("повтор: %+v", posts)
	}
	entry := lastEntry(session)
	if entry.text != "Ответ" || !strings.Contains(entry.note, "usage не запрошен: сервер отклонил stream_options") ||
		!strings.Contains(entry.note, "повтор без него, лимит прежний") {
		t.Fatalf("пометка: %+v", entry)
	}
	assertNoSecrets(t, session)
	if err := session.send(context.Background(), "Ещё"); err != nil {
		t.Fatal(err)
	}
	if _, posts = fake.recorded(); len(posts) != 3 || posts[2]["stream_options"] != nil {
		t.Fatalf("второй ход снова спросил stream_options: %+v", posts)
	}
}

// Отказ от stream_options событием ошибки в потоке до первого фрагмента —
// тоже один повтор без него.
func TestStreamOptionsRefusedInsideStreamBeforeAnswer(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamOptionsError = "Unsupported parameter: stream_options"
	fake.streamChunks = []string{"Ответ"}
	session := chatSessionFor(t, fake)
	if err := session.send(context.Background(), "Ау"); err != nil {
		t.Fatal(err)
	}
	if _, posts := fake.recorded(); len(posts) != 2 || posts[1]["stream_options"] != nil {
		t.Fatalf("повтор: %+v", posts)
	}
	if entry := lastEntry(session); entry.text != "Ответ" || !strings.Contains(entry.note, "stream_options в потоке") {
		t.Fatalf("пометка: %+v", entry)
	}
}

// После частичного ответа повтора нет, даже если ошибка упоминает
// stream_options; другой отказ (не stream_options) тоже не повторяется.
func TestNoRetryAfterPartialAnswerOrOtherErrors(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.streamRaw = []string{sse(`{"choices":[{"delta":{"reasoning_content":"` + reasoningSecret + `"}}]}`),
		sse(`{"error":{"message":"Unsupported parameter: stream_options"}}`)}
	session := chatSessionFor(t, fake)
	if err := session.send(context.Background(), "Ау"); err == nil {
		t.Fatal("ошибка в потоке после фрагмента принята за успех")
	}
	if _, posts := fake.recorded(); len(posts) != 1 {
		t.Fatalf("повтор после частичного ответа: %d запросов", len(posts))
	}
	assertNoSecrets(t, session)

	fake = newScriptedLiteLLM(t)
	fake.chatStatus, fake.chatMessage = 400, "temperature is not supported"
	session = chatSessionFor(t, fake)
	if err := session.send(context.Background(), "Ау"); err == nil {
		t.Fatal("отказ принят за успех")
	}
	if _, posts := fake.recorded(); len(posts) != 1 {
		t.Fatalf("повтор при чужом отказе: %d запросов", len(posts))
	}
}

// Пробный запрос /orchestrator не меняется: без потока, без stream_options.
func TestProbePayloadUnchanged(t *testing.T) {
	fake := newScriptedLiteLLM(t)
	fake.connection(t).probe(context.Background())
	_, posts := fake.recorded()
	if len(posts) != 1 || len(posts[0]) != 4 || posts[0]["stream"] != false ||
		posts[0]["max_completion_tokens"] != float64(probeOutputTokens) {
		t.Fatalf("пробный запрос: %+v", posts)
	}
}
