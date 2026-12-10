package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"html"
	"io"
	"net"
	"net/http"
	"strings"
	"time"
	"unicode"
)

// modelConnection проверяет подключение к модели LiteLLM: видит ли ключ
// список моделей и отвечает ли выбранная модель на короткий запрос. Рабочих
// агентов проверка не запускает и в ВМ не обращается.
//
// Ключ уходит только в заголовок Authorization запроса к LiteLLM. Дочерних
// процессов нет, поэтому в аргументы и окружение он не попадает, а из
// любого текста ошибки сервера вычищается: LiteLLM может повторить ключ в
// отказе авторизации.
type modelConnection struct {
	base   string
	model  string
	key    string
	client *http.Client
	// streamIdle — сколько поток ответа может молчать; firstByte — сколько
	// ждать заголовков ответа на запрос генерации. Поля, а не константы:
	// тесты задают их короткими.
	streamIdle time.Duration
	firstByte  time.Duration
	// usageWait — сколько после finish_reason ждать финальный chunk с usage,
	// если он запрошен; срок не сдвигается keepalive-строками.
	usageWait time.Duration
	// limit — параметр лимита вывода, который принял сервер; общий для
	// копий соединения, чтобы чат не переспрашивал его на каждом ходе.
	limit *string
	// usageRefused — сервер явно отклонил stream_options: дальше в этом
	// сеансе usage не запрашивается.
	usageRefused *bool
	// toolsRefused — сервер явно отклонил tools: дальше в этом сеансе
	// инструменты не предлагаются, чат отвечает текстом.
	toolsRefused *bool
}

// modelCheck — итог проверки: state и строки для экрана.
type modelCheck struct {
	state checkState
	lines []string
}

// checkState — итог отдельной проверки.
type checkState int

const (
	checkFailed checkState = iota
	checkConfirmed
	// checkUnconfirmed — проверка не смогла ни подтвердить, ни опровергнуть:
	// например, список моделей закрыт ключу.
	checkUnconfirmed
)

func (result modelCheck) ok() bool { return result.state == checkConfirmed }

// Сроки — переменные пакета, чтобы тесты проверяли их за доли секунды.
var (
	// accessCheckLimit — срок быстрой проверки: один GET без генерации.
	accessCheckLimit = 10 * time.Second
	// probeLimit — срок пробного запроса целиком: медленная модель может
	// думать минуту, а прервать его можно Esc.
	probeLimit = 2 * time.Minute
)

const (
	// probeOutputTokens — лимит вывода пробного запроса.
	probeOutputTokens = 32
	// defaultStreamIdle и defaultFirstByte — сроки потока чата.
	defaultStreamIdle = 2 * time.Minute
	defaultFirstByte  = 3 * time.Minute
	// defaultUsageWait — сколько после finish_reason ждать chunk с usage.
	defaultUsageWait = 5 * time.Second
)

// outputLimitParameters — имена лимита вывода в порядке попыток. OpenAI и
// LiteLLM для новых моделей ждут max_completion_tokens (рассуждающие модели
// OpenAI max_tokens отклоняют), а часть бэкендов за LiteLLM знает только
// max_tokens. Без лимита запрос не отправляется никогда.
var outputLimitParameters = []string{"max_completion_tokens", "max_tokens"}

// newModelConnection готовит клиент: TLS проверяется всегда, к системному
// хранилищу добавляется доверенный CA, если он задан; перенаправления не
// выполняются, чтобы ключ не ушёл на другой хост. Корпоративный прокси
// берётся из HTTPS_PROXY/NO_PROXY, как у пилота.
func newModelConnection(profile orchestratorProfile, key string) (modelConnection, error) {
	roots, err := x509.SystemCertPool()
	if err != nil || roots == nil {
		roots = x509.NewCertPool()
	}
	if profile.CAFile != "" {
		certificates, problem := loadCertificates(profile.CAFile)
		if problem != "" {
			return modelConnection{}, errors.New(problem)
		}
		for _, certificate := range certificates {
			roots.AddCert(certificate)
		}
	}
	transport := &http.Transport{
		Proxy:               http.ProxyFromEnvironment,
		TLSClientConfig:     &tls.Config{RootCAs: roots, MinVersion: tls.VersionTLS12},
		TLSHandshakeTimeout: 20 * time.Second,
		ForceAttemptHTTP2:   true,
	}
	// Общего срока у клиента нет: у каждой операции свой — у быстрой
	// проверки 10 с, у пробного запроса 2 мин, у потока чата — срок простоя.
	client := &http.Client{Transport: transport,
		CheckRedirect: func(*http.Request, []*http.Request) error { return errRedirect }}
	return modelConnection{base: orchestratorAPIBase(profile.BaseURL), model: profile.Model, key: key,
		client: client, streamIdle: defaultStreamIdle, firstByte: defaultFirstByte, usageWait: defaultUsageWait,
		limit: new(string), usageRefused: new(bool), toolsRefused: new(bool)}, nil
}

var errRedirect = errors.New("перенаправление")

// keyFragment — длина куска ключа, по которому сообщение считается
// содержащим ключ.
const keyFragment = 8

// redacted готовит текст сервера для экрана. Сначала текст очищается от
// управляющих и невидимых символов: иначе ключ, разорванный ими, собрался бы
// обратно уже после поиска. Затем, если в тексте — с учётом HTML-экранирования
// и без всего, кроме печатного ASCII, — есть хоть кусок ключа длиной от 8
// символов, текст сервера не показывается вовсе: заменить кусок надёжно
// нельзя, а показать его — значит раскрыть часть ключа.
func (connection modelConnection) redacted(text string) string {
	text = strings.Map(func(symbol rune) rune {
		if unicode.Is(unicode.Cf, symbol) || unicode.IsControl(symbol) {
			return ' '
		}
		return symbol
	}, clean(text))
	text = strings.Join(strings.Fields(text), " ")
	if connection.containsKey(text) {
		return "<текст ответа скрыт: в нём часть ключа>"
	}
	if len([]rune(text)) > 200 {
		text = string([]rune(text)[:200]) + "…"
	}
	return text
}

// containsKey ищет в тексте кусок ключа: как есть, после HTML-разэкранирования
// и после удаления всего, что не входит в печатный ASCII (ключ из него и
// состоит, так что вставки между его символами не помогают).
func (connection modelConnection) containsKey(text string) bool {
	key := connection.key
	if len(key) < keyFragment {
		return key != "" && strings.Contains(text, key)
	}
	compact := func(value string) string {
		return strings.Map(func(symbol rune) rune {
			if symbol < 0x21 || symbol > 0x7e {
				return -1
			}
			return symbol
		}, value)
	}
	candidates := []string{text, html.UnescapeString(text), compact(text), compact(html.UnescapeString(text))}
	for start := 0; start+keyFragment <= len(key); start++ {
		piece := key[start : start+keyFragment]
		for _, candidate := range candidates {
			if strings.Contains(candidate, piece) {
				return true
			}
		}
	}
	return false
}

// exchange выполняет запрос и возвращает код и тело ответа.
func (connection modelConnection) exchange(ctx context.Context, method, path string, body any) (int, []byte, error) {
	var payload io.Reader
	if body != nil {
		encoded, err := json.Marshal(body)
		if err != nil {
			return 0, nil, err
		}
		payload = bytes.NewReader(encoded)
	}
	request, err := http.NewRequestWithContext(ctx, method, connection.base+path, payload)
	if err != nil {
		return 0, nil, err
	}
	request.Header.Set("Authorization", "Bearer "+connection.key)
	request.Header.Set("Accept", "application/json")
	if body != nil {
		request.Header.Set("Content-Type", "application/json")
	}
	response, err := connection.client.Do(request)
	if err != nil {
		return 0, nil, err
	}
	defer response.Body.Close()
	data, err := io.ReadAll(io.LimitReader(response.Body, 1<<20))
	return response.StatusCode, data, err
}

// serverMessage достаёт текст ошибки из {"error": {"message": …}} или {"error": "…"}.
func (connection modelConnection) serverMessage(data []byte) string {
	var envelope struct {
		Error json.RawMessage `json:"error"`
	}
	if json.Unmarshal(data, &envelope) == nil && len(envelope.Error) > 0 {
		var nested struct {
			Message string `json:"message"`
		}
		if json.Unmarshal(envelope.Error, &nested) == nil && nested.Message != "" {
			return connection.redacted(nested.Message)
		}
		var plain string
		if json.Unmarshal(envelope.Error, &plain) == nil {
			return connection.redacted(plain)
		}
	}
	return connection.redacted(string(data))
}

// transportProblem объясняет сетевую ошибку словами, понятными оператору.
// limit — срок операции, о котором говорит сообщение об истечении срока.
func (connection modelConnection) transportProblem(err error, limit time.Duration) string {
	var unknown x509.UnknownAuthorityError
	var hostname x509.HostnameError
	var invalid x509.CertificateInvalidError
	var dns *net.DNSError
	var dial *net.OpError
	var timeout interface{ Timeout() bool }
	switch {
	case errors.Is(err, errStreamStalled):
		return "модель замолчала: нет данных " + spoken(connection.streamIdle)
	case errors.Is(err, errStreamTruncated):
		return "поток ответа оборвался до конца: ответ неполный"
	case errors.Is(err, errFirstByte):
		return "модель не начала отвечать за " + spoken(connection.firstByte)
	case strings.Contains(err.Error(), "TLS handshake timeout"):
		return "TLS-рукопожатие с сервером не завершилось за 20 с: сервер или прокси не отвечает"
	case errors.As(err, &dial) && dial.Op == "dial" && dial.Timeout():
		return "соединение с сервером не установлено: истёк срок подключения"
	case errors.Is(err, context.DeadlineExceeded) && limit > 0:
		return "нет ответа за " + spoken(limit) + " — запрос прерван по сроку"
	case errors.Is(err, context.Canceled):
		return "прервано (Esc)"
	case errors.Is(err, errRedirect):
		return "сервер ответил перенаправлением: укажите конечный адрес LiteLLM (перенаправления не выполняются)"
	case errors.As(err, &unknown):
		return "сертификат сервера не подтверждён доверенной цепочкой: укажите путь к CA организации"
	case errors.As(err, &hostname):
		return "сертификат выдан другому имени: " + connection.redacted(hostname.Error())
	case errors.As(err, &invalid):
		return "сертификат сервера недействителен: " + connection.redacted(invalid.Error())
	case errors.As(err, &dns):
		return "имя сервера не найдено (DNS): " + connection.redacted(dns.Name)
	case errors.As(err, &timeout) && timeout.Timeout() && limit > 0:
		return "нет ответа за " + spoken(limit) + " — запрос прерван по сроку"
	case errors.As(err, &timeout) && timeout.Timeout():
		return "истёк срок ожидания сети: " + connection.redacted(err.Error())
	}
	return "нет соединения: " + connection.redacted(err.Error())
}

var (
	errStreamStalled = errors.New("поток ответа молчит")
	errFirstByte     = errors.New("нет начала ответа")
	// errUsageWait — после finish_reason финальный chunk с usage не пришёл
	// за usageWait: ответ полный, usage нет.
	errUsageWait = errors.New("usage не пришёл")
	// errStreamTruncated — поток закончился без [DONE] и без finish_reason:
	// ответ неполный, даже если соединение закрылось «чисто» (так бывает при
	// отмене и у прокси, обрывающих долгие ответы).
	errStreamTruncated = errors.New("поток ответа оборвался до конца")
)

// spoken — срок словами: «10 с», «2 мин».
func spoken(duration time.Duration) string {
	if duration >= time.Minute && duration%time.Minute == 0 {
		return fmt.Sprintf("%d мин", int(duration/time.Minute))
	}
	return fmt.Sprintf("%.0f с", duration.Seconds())
}

// seconds — время с десятыми: «4,2 с».
func seconds(duration time.Duration) string {
	return strings.Replace(fmt.Sprintf("%.1f с", duration.Seconds()), ".", ",", 1)
}

// statusProblem объясняет отказ сервера по коду и его собственному тексту.
// О бюджете говорит только сервер: 403 бывает и запретом модели для ключа,
// и неверным ID, поэтому причина берётся из ответа, а не придумывается.
func (connection modelConnection) statusProblem(status int, data []byte) string {
	message := connection.serverMessage(data)
	switch {
	case status == http.StatusUnauthorized:
		return "Ключ отклонён (401): проверьте или замените ключ."
	case status == http.StatusForbidden:
		return "Доступ запрещён (403), ответ сервера: " + message
	case status == http.StatusNotFound:
		return "Не найдено (404): проверьте адрес и точный ID модели. Ответ сервера: " + message
	case status == http.StatusTooManyRequests:
		return "Превышен лимит запросов (429): повторите позже. Ответ сервера: " + message
	case status >= 500:
		return fmt.Sprintf("Ошибка сервера (%d): %s", status, message)
	}
	return fmt.Sprintf("Запрос отклонён (%d): %s", status, message)
}

// checkAccess — быстрая проверка без генерации: принят ли ключ и есть ли
// точный ID модели в /v1/models. Только GET, срок 10 с.
func (connection modelConnection) checkAccess(parent context.Context) modelCheck {
	ctx, cancel := context.WithTimeout(parent, accessCheckLimit)
	defer cancel()
	started := time.Now()
	status, data, err := connection.exchange(ctx, http.MethodGet, "/models", nil)
	if err != nil {
		return modelCheck{lines: []string{"Список моделей не получен: " + connection.transportProblem(err, accessCheckLimit)}}
	}
	took := " (" + seconds(time.Since(started)) + ")"
	switch status {
	case http.StatusOK:
	case http.StatusUnauthorized:
		return modelCheck{lines: []string{"Ключ отклонён (401): проверьте или замените ключ."}}
	case http.StatusForbidden, http.StatusNotFound, http.StatusMethodNotAllowed:
		return modelCheck{state: checkUnconfirmed, lines: []string{
			fmt.Sprintf("Список моделей закрыт для ключа или недоступен (%d)%s.", status, took),
			"Доступ к модели этим шагом не подтверждён: проверьте его пробным запросом."}}
	default:
		return modelCheck{lines: []string{connection.statusProblem(status, data)}}
	}
	var listing struct {
		Data []struct {
			ID string `json:"id"`
		} `json:"data"`
	}
	if json.Unmarshal(data, &listing) != nil {
		return modelCheck{state: checkUnconfirmed, lines: []string{
			"Сервер ответил 200, но не списком моделей OpenAI" + took + ": доступ к модели не подтверждён."}}
	}
	if len(listing.Data) == 0 {
		return modelCheck{state: checkUnconfirmed, lines: []string{
			"Ключ принят, но список моделей пуст" + took + ": доступ к модели этим шагом не подтверждён, " +
				"проверьте его пробным запросом."}}
	}
	var similar []string
	wildcard := false
	for _, model := range listing.Data {
		wildcard = wildcard || strings.Contains(model.ID, "*")
		if model.ID == connection.model {
			return modelCheck{state: checkConfirmed, lines: []string{
				"Ключ принят, модель " + plainText(connection.model) + " есть в списке доступных ключу" + took + "."}}
		}
		if strings.EqualFold(model.ID, connection.model) || len(connection.model) >= 3 &&
			strings.Contains(strings.ToLower(model.ID), strings.ToLower(connection.model)) {
			similar = append(similar, plainText(model.ID))
		}
	}
	if wildcard {
		// Маршрут-маска LiteLLM (например openai/*) пропускает ID, которых нет
		// в списке: отсутствие ID здесь ничего не доказывает.
		return modelCheck{state: checkUnconfirmed, lines: []string{fmt.Sprintf(
			"Ключ принят; точного ID %s в списке нет, но в нём есть маршруты-маски (*)%s: "+
				"доступ к модели этим шагом не подтверждён, проверьте его пробным запросом.",
			plainText(connection.model), took)}}
	}
	lines := []string{fmt.Sprintf("Ключ принят, но модели %s нет среди %d доступных ключу%s: нужен точный ID.",
		plainText(connection.model), len(listing.Data), took)}
	if len(similar) > 0 {
		if len(similar) > 5 {
			similar = similar[:5]
		}
		lines = append(lines, "Похожие ID: "+strings.Join(similar, ", "))
	}
	return modelCheck{lines: lines}
}

// completion — итог одного запроса генерации.
type completion struct {
	text      string
	finish    string
	parameter string
	// headers — время до заголовков ответа. У ответа без потока это почти
	// вся генерация, поэтому за время до первого токена оно не выдаётся.
	headers time.Duration
	// firstFragment — первый содержательный фрагмент потока: непустой
	// reasoning_content или текст; keepalive и role-only не в счёт.
	firstFragment elapsed
	// firstContent — первый непустой delta.content.
	firstContent elapsed
	total        time.Duration
	streamed     bool
	// reasoning — модель присылала непустой reasoning_content. Сам текст
	// рассуждения не хранится и не показывается.
	reasoning bool
	usage     usageReport
	// usageRequested — в запросе был stream_options.include_usage;
	// usageRefused — сервер явно отклонил stream_options (ход ушёл без него);
	// usageLost — finish_reason пришёл, а usage не получен: истёк usageWait
	// (usageWait > 0) или поток после конца ответа прервался — ошибкой,
	// обрывом или Esc. Ответ при этом полный.
	usageRequested bool
	usageRefused   bool
	usageLost      bool
	usageWait      time.Duration
	// notes — что произошло по дороге, например отказ от параметра лимита.
	notes []string
	// toolCalls — вызовы инструментов, которые запросила модель (finish_reason
	// tool_calls); toolsRefused — сервер отклонил tools, ход ушёл без них.
	toolCalls    []toolCall
	toolsRefused bool
}

// toolCall — вызов инструмента из ответа модели: id, имя и аргументы как
// прислала модель (строка JSON; разбирает и проверяет исполнитель).
type toolCall struct {
	ID        string
	Name      string
	Arguments string
}

// wireToolCall — вызов инструмента в истории диалога (формат OpenAI).
type wireToolCall struct {
	ID       string `json:"id"`
	Type     string `json:"type"`
	Function struct {
		Name      string `json:"name"`
		Arguments string `json:"arguments"`
	} `json:"function"`
}

// toolRequestMessage — ход модели с вызовами инструментов; toolResultMessage —
// результат одного вызова. Обе — реплики истории диалога.
type toolRequestMessage struct {
	Role      string         `json:"role"`
	Content   string         `json:"content"`
	ToolCalls []wireToolCall `json:"tool_calls"`
}

type toolResultMessage struct {
	Role       string `json:"role"`
	ToolCallID string `json:"tool_call_id"`
	Content    string `json:"content"`
}

// toolCallsJSON — вызовы в ответе: arguments у одних серверов строка JSON, у
// других — объект; объект приводится к строке.
type toolCallsJSON []struct {
	Index    *int   `json:"index"`
	ID       string `json:"id"`
	Function struct {
		Name      string          `json:"name"`
		Arguments json.RawMessage `json:"arguments"`
	} `json:"function"`
}

// argumentsText — аргументы вызова строкой: строка JSON как есть, объект — его текст.
func argumentsText(raw json.RawMessage) string {
	var text string
	if json.Unmarshal(raw, &text) == nil {
		return text
	}
	trimmed := strings.TrimSpace(string(raw))
	if trimmed == "null" {
		return ""
	}
	return trimmed
}

// elapsed — измеренный момент от начала запроса; known=false — не измерен.
type elapsed struct {
	duration time.Duration
	known    bool
}

func (moment *elapsed) mark(started time.Time) {
	if !moment.known {
		*moment = elapsed{duration: time.Since(started), known: true}
	}
}

// usageReport — usage из ответа сервера. Указатели различают «не прислано»
// и ноль.
type usageReport struct {
	present          bool
	completionTokens *int
	reasoningTokens  *int
}

// parseUsage разбирает usage; null, пустое и неразборчивое — «нет usage»
// (ответ из-за этого не бракуется).
func parseUsage(raw json.RawMessage) (usageReport, bool) {
	text := strings.TrimSpace(string(raw))
	if text == "" || text == "null" {
		return usageReport{}, false
	}
	var usage struct {
		CompletionTokens *int `json:"completion_tokens"`
		Details          *struct {
			ReasoningTokens *int `json:"reasoning_tokens"`
		} `json:"completion_tokens_details"`
	}
	if json.Unmarshal(raw, &usage) != nil {
		return usageReport{}, false
	}
	report := usageReport{present: true, completionTokens: usage.CompletionTokens}
	if usage.Details != nil {
		report.reasoningTokens = usage.Details.ReasoningTokens
	}
	return report, true
}

// nonEmptyText — поле JSON содержит непустую строку (reasoning у разных
// серверов бывает и строкой, и объектом; объект здесь не в счёт).
func nonEmptyText(raw json.RawMessage) bool {
	var text string
	return json.Unmarshal(raw, &text) == nil && text != ""
}

// streamObserver — что поток сообщает по ходу ответа: видимый текст и сам
// факт рассуждения (без текста рассуждения).
type streamObserver struct {
	content   func(text string)
	reasoning func()
}

// generationFailure — отказ генерации: текст для экрана и признак отмены.
type generationFailure struct {
	message  string
	canceled bool
	// serverError — сырой JSON ошибки из потока (не показывается): по нему
	// узнаётся явный отказ от stream_options.
	serverError []byte
}

func (failure *generationFailure) Error() string { return failure.message }

// rejectsParameter — сервер явно отказался от параметра лимита. Решение
// принимается по сырому JSON ошибки (он не показывается): поле param или
// code unsupported_parameter, иначе полный текст с узкими формулировками
// неподдержки. Ошибка диапазона («above maximum value … instead») отказом от
// параметра не считается. Только явный отказ ведёт ко второй попытке.
func rejectsParameter(status int, data []byte, parameter string) bool {
	if status != http.StatusBadRequest && status != http.StatusUnprocessableEntity {
		return false
	}
	return refusesParameter(data, parameter)
}

// refusesParameter — текст ошибки явно отказывается от параметра; общий
// для ответа с кодом и для события ошибки в потоке.
func refusesParameter(data []byte, parameter string) bool {
	var envelope struct {
		Error struct {
			Message string `json:"message"`
			Param   string `json:"param"`
			Code    any    `json:"code"`
		} `json:"error"`
		Detail any `json:"detail"`
	}
	text := string(data)
	if json.Unmarshal(data, &envelope) == nil {
		if envelope.Error.Param == parameter && fmt.Sprint(envelope.Error.Code) == "unsupported_parameter" {
			return true
		}
		if envelope.Error.Message != "" {
			text = envelope.Error.Message + " " + envelope.Error.Param
		}
	}
	lower := strings.ToLower(text)
	if !strings.Contains(lower, parameter) {
		return false
	}
	for _, marker := range []string{"unsupported parameter", "unsupported_parameter", "not supported",
		"unrecognized request argument", "does not support parameters", "doesn't support parameters",
		"extra inputs are not permitted", "extra_forbidden", "unknown parameter", "unexpected keyword argument"} {
		if strings.Contains(lower, marker) {
			return true
		}
	}
	return false
}

// refusesTools — сервер явно отказался от инструментов (модель или прокси без
// function calling). Решение — по сырому JSON ошибки, как у параметров.
func refusesTools(data []byte) bool {
	if refusesParameter(data, "tools") || refusesParameter(data, "tool_choice") {
		return true
	}
	lower := strings.ToLower(string(data))
	for _, marker := range []string{"does not support tools", "doesn't support tools", "tools are not supported",
		"tool use is not supported", "function calling is not supported", "does not support function calling",
		"tool calling is not supported", "auto tool choice requires", "\"auto\" tool choice requires"} {
		if strings.Contains(lower, marker) {
			return true
		}
	}
	return false
}

// streamOptionsParameter — параметр запроса usage в потоке.
const streamOptionsParameter = "stream_options"

// generationRequest — один ход генерации. usage просит
// stream_options.include_usage (только для потока); limit — срок до конца
// ответа (0 — без общего срока, только сроки начала ответа и простоя потока).
type generationRequest struct {
	// messages — реплики: chatMessage, toolRequestMessage, toolResultMessage.
	messages []any
	// tools — схемы инструментов (формат OpenAI); пусто — ход без инструментов.
	tools    []any
	tokens   int
	stream   bool
	usage    bool
	limit    time.Duration
	observer streamObserver
}

// complete — ход без запроса usage; onDelta получает видимый текст.
func (connection modelConnection) complete(parent context.Context, messages []chatMessage, tokens int,
	stream bool, limit time.Duration, onDelta func(string)) (completion, error) {
	wire := make([]any, len(messages))
	for index, message := range messages {
		wire[index] = message
	}
	return connection.completeWith(parent, generationRequest{messages: wire, tokens: tokens, stream: stream,
		limit: limit, observer: streamObserver{content: onDelta}})
}

// completeWith отправляет диалог модели с лимитом вывода request.tokens.
// Параметр лимита выбирается по outputLimitParameters: при явном отказе от
// одного — одна попытка с другим; если отклонены оба, запрос без лимита не
// отправляется. Если сервер явно отклонил stream_options до начала ответа
// (кодом ошибки или событием ошибки до первого фрагмента), ход один раз
// повторяется без него с тем же лимитом; после частичного ответа повтора нет.
func (connection modelConnection) completeWith(parent context.Context, request generationRequest) (completion, error) {
	ctx, cancel := parent, context.CancelFunc(func() {})
	if request.limit > 0 {
		ctx, cancel = context.WithTimeout(parent, request.limit)
	}
	defer cancel()
	order := outputLimitParameters
	if *connection.limit == outputLimitParameters[1] {
		order = []string{outputLimitParameters[1], outputLimitParameters[0]}
	}
	var notes []string
	usageRetried, toolsRetried := false, false
	for attempt := 0; attempt < len(order); {
		parameter := order[attempt]
		body := map[string]any{"model": connection.model, "messages": request.messages, "stream": request.stream,
			parameter: request.tokens}
		withTools := len(request.tools) > 0 && !*connection.toolsRefused
		if withTools {
			body["tools"] = request.tools
			body["tool_choice"] = "auto"
		}
		withUsage := request.stream && request.usage && !*connection.usageRefused
		if withUsage {
			body[streamOptionsParameter] = map[string]any{"include_usage": true}
		}
		result, status, data, err := connection.generate(ctx, body, request.stream, withUsage, request.observer)
		result.usageRequested = withUsage
		result.usageRefused = request.stream && request.usage && *connection.usageRefused
		result.toolsRefused = len(request.tools) > 0 && *connection.toolsRefused
		if err != nil {
			var failure *generationFailure
			if errors.As(err, &failure) {
				if withUsage && !usageRetried && failure.serverError != nil && !result.firstFragment.known &&
					refusesParameter(failure.serverError, streamOptionsParameter) {
					notes = append(notes, "Сервер отклонил stream_options в потоке: "+
						connection.serverMessage(failure.serverError)+"; повтор без него, лимит прежний")
					*connection.usageRefused, usageRetried = true, true
					continue
				}
				result.notes = notes
				return result, err
			}
			result.notes = notes
			return result, &generationFailure{message: connection.transportProblem(err, request.limit),
				canceled: errors.Is(err, context.Canceled) && parent.Err() != nil}
		}
		if status == http.StatusOK {
			*connection.limit = parameter
			result.parameter = parameter
			result.notes = notes
			return result, nil
		}
		if withTools && !toolsRetried && (status == http.StatusBadRequest || status == http.StatusUnprocessableEntity) &&
			refusesTools(data) {
			notes = append(notes, "Сервер не принимает tools: "+connection.serverMessage(data)+
				"; ход повторён без инструментов, управление сессиями в этом чате недоступно")
			*connection.toolsRefused, toolsRetried = true, true
			continue
		}
		if withUsage && !usageRetried && rejectsParameter(status, data, streamOptionsParameter) {
			notes = append(notes, "Сервер отклонил stream_options: "+connection.serverMessage(data)+
				"; повтор без него, лимит прежний")
			*connection.usageRefused, usageRetried = true, true
			continue
		}
		if rejectsParameter(status, data, parameter) {
			notes = append(notes, "Сервер отклонил "+parameter+": "+connection.serverMessage(data))
			if attempt == 0 {
				attempt++
				continue
			}
			return completion{notes: notes}, &generationFailure{message: "Сервер отклонил и max_completion_tokens, и " +
				"max_tokens; запрос без лимита вывода не отправлялся."}
		}
		return completion{notes: notes}, &generationFailure{message: connection.statusProblem(status, data)}
	}
	return completion{}, &generationFailure{message: "запрос не выполнен"}
}

// chatMessage — реплика диалога в формате OpenAI.
type chatMessage struct {
	Role    string `json:"role"`
	Content string `json:"content"`
}

// generate выполняет один POST /chat/completions. Код не 200 возвращается
// вызывающему вместе с телом; ответ 200 разбирается как поток SSE или как
// обычный chat.completion. Сроки: начало ответа — firstByte, простой
// потока — streamIdle; оба обрывают запрос с понятной причиной. awaitUsage —
// после finish_reason ещё до usageWait ждать финальный chunk с usage.
func (connection modelConnection) generate(parent context.Context, body map[string]any, stream bool,
	awaitUsage bool, observer streamObserver) (completion, int, []byte, error) {
	ctx, cancel := context.WithCancelCause(parent)
	defer cancel(nil)
	encoded, err := json.Marshal(body)
	if err != nil {
		return completion{}, 0, nil, err
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, connection.base+"/chat/completions",
		bytes.NewReader(encoded))
	if err != nil {
		return completion{}, 0, nil, err
	}
	request.Header.Set("Authorization", "Bearer "+connection.key)
	request.Header.Set("Content-Type", "application/json")
	request.Header.Set("Accept", "application/json, text/event-stream")
	started := time.Now()
	watchdog := time.AfterFunc(connection.firstByte, func() { cancel(errFirstByte) })
	// Сторож меняется по ходу запроса: останавливается тот, что действует в конце.
	defer func() { watchdog.Stop() }()
	response, err := connection.client.Do(request)
	if err != nil {
		return completion{}, 0, nil, causeOf(ctx, err)
	}
	defer response.Body.Close()
	result := completion{headers: time.Since(started)}
	// Дальше сторож следит за простоем — и для тела ответа, и для тела
	// ошибки: каждый пришедший кусок его сдвигает. После finish_reason,
	// пока ждётся usage, действует короткий несдвигаемый срок usageWait.
	watchdog.Stop()
	watchdog = time.AfterFunc(connection.streamIdle, func() { cancel(errStreamStalled) })
	waitingUsage := false
	reader := &idleReader{source: response.Body, onData: func() {
		if !waitingUsage {
			watchdog.Reset(connection.streamIdle)
		}
	}}
	answerFinished := func() {
		watchdog.Stop()
		waitingUsage = true
		watchdog = time.AfterFunc(connection.usageWait, func() { cancel(errUsageWait) })
	}
	if response.StatusCode != http.StatusOK {
		data, err := io.ReadAll(io.LimitReader(reader, 1<<20))
		if err == nil && ctx.Err() != nil {
			// После отмены чтение может закончиться «чисто»: тело неполное.
			err = ctx.Err()
		}
		if err != nil {
			return result, 0, nil, causeOf(ctx, err)
		}
		return result, response.StatusCode, data, nil
	}
	if strings.HasPrefix(strings.ToLower(response.Header.Get("Content-Type")), "text/event-stream") {
		result.streamed = true
		err = connection.readStream(reader, &result, started, awaitUsage, observer, answerFinished)
	} else {
		err = connection.readWhole(reader, &result, observer)
	}
	if result.total == 0 {
		result.total = time.Since(started)
	}
	switch {
	case waitingUsage && (err != nil || ctx.Err() != nil):
		// Ответ полный (finish_reason пришёл), а usage не получен: истёк
		// срок ожидания, поток после ответа сломался или нажат Esc. Ответ
		// не выбрасывается.
		err, result.usageLost = nil, true
		if errors.Is(context.Cause(ctx), errUsageWait) {
			result.usageWait = connection.usageWait
		}
	case err == nil && ctx.Err() != nil:
		// Тело дочитано, но запрос уже отменён: ответ не считается полным.
		err = ctx.Err()
	}
	if err != nil {
		return result, 0, nil, causeOf(ctx, err)
	}
	return result, http.StatusOK, nil, nil
}

// causeOf заменяет ошибку чтения причиной отмены, если она известна.
func causeOf(ctx context.Context, err error) error {
	if cause := context.Cause(ctx); cause != nil && !errors.Is(cause, context.Canceled) {
		return cause
	}
	if ctx.Err() != nil {
		return ctx.Err()
	}
	return err
}

// idleReader сообщает о каждом прочитанном куске: по нему сдвигается срок простоя.
type idleReader struct {
	source io.Reader
	onData func()
}

func (reader *idleReader) Read(buffer []byte) (int, error) {
	count, err := reader.source.Read(buffer)
	if count > 0 {
		reader.onData()
	}
	return count, err
}

// readWhole разбирает обычный ответ chat.completion.
func (connection modelConnection) readWhole(reader io.Reader, result *completion, observer streamObserver) error {
	data, err := io.ReadAll(io.LimitReader(reader, 4<<20))
	if err != nil {
		return err
	}
	var reply struct {
		Choices []struct {
			Message struct {
				Content          string          `json:"content"`
				ReasoningContent json.RawMessage `json:"reasoning_content"`
				ToolCalls        toolCallsJSON   `json:"tool_calls"`
			} `json:"message"`
			FinishReason string `json:"finish_reason"`
		} `json:"choices"`
		Usage json.RawMessage `json:"usage"`
	}
	if json.Unmarshal(data, &reply) != nil || len(reply.Choices) == 0 {
		return &generationFailure{message: "Сервер ответил 200, но не в формате OpenAI chat.completion."}
	}
	result.text = reply.Choices[0].Message.Content
	result.finish = reply.Choices[0].FinishReason
	for _, call := range reply.Choices[0].Message.ToolCalls {
		result.toolCalls = append(result.toolCalls, toolCall{ID: call.ID, Name: call.Function.Name,
			Arguments: argumentsText(call.Function.Arguments)})
	}
	result.reasoning = nonEmptyText(reply.Choices[0].Message.ReasoningContent)
	result.usage, _ = parseUsage(reply.Usage)
	if observer.content != nil && result.text != "" {
		observer.content(result.text)
	}
	return nil
}

// streamLineLimit — предел одной строки потока: строка без перевода строки
// не растёт без конца.
const streamLineLimit = 1 << 20

// readStream разбирает поток SSE: события из строк data: до пустой строки
// (несколько строк data: одного события склеиваются через перевод строки),
// комментарии «:» пропускаются, конец — data: [DONE] или finish_reason.
// Если запрошен usage (awaitUsage), после finish_reason поток читается
// дальше до chunk с usage, [DONE] или конца тела; answerFinished включает
// короткий срок этого ожидания. Непустой reasoning_content отмечается через
// observer.reasoning, его текст никуда не сохраняется. Ошибка внутри потока
// ({"error": {...}}, но не "error": null) — отказ.
func (connection modelConnection) readStream(reader io.Reader, result *completion, started time.Time,
	awaitUsage bool, observer streamObserver, answerFinished func()) error {
	lines := bufio.NewReaderSize(reader, streamLineLimit)
	var text strings.Builder
	// Вызовы инструментов в потоке приходят кусками по index: id и имя —
	// в первом куске, аргументы — продолжениями строки.
	var calls []*toolCall
	callIndex := map[int]*toolCall{}
	defer func() {
		result.text = text.String()
		for _, call := range calls {
			result.toolCalls = append(result.toolCalls, *call)
		}
	}()
	var event []string
	finished, answered := false, false
	dispatch := func() error {
		if len(event) == 0 {
			return nil
		}
		payload := strings.TrimSpace(strings.Join(event, "\n"))
		event = event[:0]
		if payload == "[DONE]" {
			finished = true
			return nil
		}
		var chunk struct {
			Choices []struct {
				Delta struct {
					Content string `json:"content"`
					// reasoning_content — поле LiteLLM; reasoning — то же у
					// части OpenAI-совместимых серверов (vLLM).
					ReasoningContent json.RawMessage `json:"reasoning_content"`
					Reasoning        json.RawMessage `json:"reasoning"`
					ToolCalls        toolCallsJSON   `json:"tool_calls"`
				} `json:"delta"`
				FinishReason string `json:"finish_reason"`
			} `json:"choices"`
			Usage json.RawMessage `json:"usage"`
			Error json.RawMessage `json:"error"`
		}
		if json.Unmarshal([]byte(payload), &chunk) != nil {
			return &generationFailure{message: "Поток ответа не разобран: событие не JSON."}
		}
		if errorText := strings.TrimSpace(string(chunk.Error)); errorText != "" && errorText != "null" {
			raw := []byte(`{"error":` + errorText + `}`)
			return &generationFailure{message: "Ошибка в потоке ответа: " + connection.serverMessage(raw),
				serverError: raw}
		}
		if usage, present := parseUsage(chunk.Usage); present {
			result.usage = usage
		}
		for _, choice := range chunk.Choices {
			if nonEmptyText(choice.Delta.ReasoningContent) || nonEmptyText(choice.Delta.Reasoning) {
				result.firstFragment.mark(started)
				result.reasoning = true
				if observer.reasoning != nil {
					observer.reasoning()
				}
			}
			for position, piece := range choice.Delta.ToolCalls {
				index := position
				if piece.Index != nil {
					index = *piece.Index
				}
				call := callIndex[index]
				// Часть серверов (LiteLLM поверх Ollama) шлёт параллельные
				// вызовы с одним index: новый id — новый вызов.
				if call != nil && piece.ID != "" && call.ID != "" && piece.ID != call.ID {
					call = nil
				}
				if call == nil {
					if len(calls) >= 16 {
						return &generationFailure{message: "Модель запросила больше 16 вызовов инструментов за ход."}
					}
					call = &toolCall{}
					callIndex[index] = call
					calls = append(calls, call)
				}
				result.firstFragment.mark(started)
				if piece.ID != "" {
					call.ID = piece.ID
				}
				if piece.Function.Name != "" {
					call.Name = piece.Function.Name
				}
				call.Arguments += argumentsText(piece.Function.Arguments)
				if len(call.Arguments) > 64*1024 {
					return &generationFailure{message: "Аргументы вызова инструмента больше 64 КБ: поток прерван."}
				}
			}
			if choice.Delta.Content != "" {
				result.firstFragment.mark(started)
				result.firstContent.mark(started)
				text.WriteString(choice.Delta.Content)
				if observer.content != nil {
					observer.content(choice.Delta.Content)
				}
			}
			if choice.FinishReason != "" && !answered {
				result.finish = choice.FinishReason
				// Полное время — до конца ответа, без ожидания usage.
				result.total = time.Since(started)
				answered = true
			}
		}
		switch {
		case answered && (!awaitUsage || result.usage.present):
			finished = true
		case answered && !finished && answerFinished != nil:
			answerFinished()
			answerFinished = nil
		}
		if text.Len() > 4<<20 {
			return &generationFailure{message: "Ответ модели больше 4 МБ: поток прерван."}
		}
		return nil
	}
	for !finished {
		raw, err := lines.ReadSlice('\n')
		if errors.Is(err, bufio.ErrBufferFull) {
			return &generationFailure{message: "Строка потока длиннее 1 МБ: поток прерван."}
		}
		row := strings.TrimRight(string(raw), "\r\n")
		switch {
		case row == "":
			if dispatchErr := dispatch(); dispatchErr != nil {
				return dispatchErr
			}
		case strings.HasPrefix(row, ":"):
		case strings.HasPrefix(row, "data:"):
			event = append(event, strings.TrimPrefix(strings.TrimPrefix(row, "data:"), " "))
		}
		if err == io.EOF {
			if dispatchErr := dispatch(); dispatchErr != nil {
				return dispatchErr
			}
			break
		}
		if err != nil {
			return err
		}
	}
	if !finished && !answered {
		return errStreamTruncated
	}
	return nil
}

// plainText — строка сервера, безопасная для одной строки экрана: без
// управляющих и невидимых символов форматирования.
func plainText(text string) string {
	return strings.Map(func(symbol rune) rune {
		if control(symbol) || unicode.Is(unicode.Cf, symbol) {
			return -1
		}
		return symbol
	}, text)
}

// probe — пробный запрос к выбранной модели: одна короткая реплика, лимит
// вывода probeOutputTokens, без потока, срок probeLimit, отмена — Esc.
func (connection modelConnection) probe(ctx context.Context) modelCheck {
	messages := []chatMessage{{Role: "user", Content: "Ответь одним словом: готов."}}
	result, err := connection.complete(ctx, messages, probeOutputTokens, false, probeLimit, nil)
	lines := append([]string{}, result.notes...)
	if err != nil {
		var failure *generationFailure
		errors.As(err, &failure)
		if failure != nil && failure.canceled {
			return modelCheck{lines: append(lines, "Пробный запрос прерван (Esc).")}
		}
		return modelCheck{lines: append(lines, "Пробный запрос не выполнен: "+err.Error())}
	}
	summary := fmt.Sprintf("Пробный запрос: модель %s ответила за %s (%s=%d, finish_reason=%s, %d символов).",
		plainText(connection.model), seconds(result.total), result.parameter, probeOutputTokens, plainText(result.finish),
		len([]rune(result.text)))
	lines = append(lines, summary)
	if strings.TrimSpace(result.text) == "" && result.finish == "length" {
		lines = append(lines, "Ответ пуст: лимит вывода израсходован до текста (так бывает у рассуждающих "+
			"моделей). Связь с моделью подтверждена.")
	}
	return modelCheck{state: checkConfirmed, lines: lines}
}
