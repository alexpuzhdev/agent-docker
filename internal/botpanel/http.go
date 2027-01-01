package botpanel

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

var (
	ErrOffline   = errors.New("нет связи с панелью Bot")
	ErrProtocol  = errors.New("несовместимый ответ панели Bot")
	ErrSession   = errors.New("сеанс Bot недействителен · войдите заново")
	ErrDenied    = errors.New("действие недоступно в этой сессии Bot")
	ErrMissing   = errors.New("диалог или запуск недоступен")
	ErrExpired   = errors.New("страница устарела · список обновлён")
	ErrStale     = errors.New("вопрос или версия изменились · проверьте новый снимок")
	ErrConflict  = errors.New("конфликт ключа · проверьте историю без повторной отправки")
	ErrRejected  = errors.New("панель отклонила запрос")
	ErrUncertain = errors.New("нет подтверждения Bot · исход неизвестен")
)

// Новые поля допустимы, дубликаты и псевдонимы с другим регистром нет.
// Сам encoding/json при повторе ключа перезаписывает исходное значение.
func decode(data []byte, out any) error {
	if !utf8.Valid(data) {
		return ErrProtocol
	}
	d := json.NewDecoder(bytes.NewReader(data))
	d.UseNumber()
	var value func(int) bool
	value = func(depth int) bool {
		t, err := d.Token()
		if err != nil || depth > 32 {
			return false
		}
		switch t {
		case json.Delim('{'):
			keys := map[string]bool{}
			for d.More() {
				k, err := d.Token()
				name, ok := k.(string)
				if err != nil || !ok || name != strings.ToLower(name) || keys[name] || !value(depth+1) {
					return false
				}
				keys[name] = true
			}
		case json.Delim('['):
			for d.More() {
				if !value(depth + 1) {
					return false
				}
			}
		default:
			return true
		}
		_, err = d.Token()
		return err == nil
	}
	if !value(0) || json.Unmarshal(data, out) != nil {
		return ErrProtocol
	}
	return nil
}

const maxReply = 1 << 20

func one(h http.Header, name string) string {
	values := h.Values(name)
	if len(values) != 1 {
		return ""
	}
	return values[0]
}

func media(r *http.Response) string {
	typ, _, _ := mime.ParseMediaType(one(r.Header, "Content-Type"))
	return typ
}

func jsonBody(r *http.Response, out any) error {
	if media(r) != "application/json" || r.ContentLength > maxReply {
		return ErrProtocol
	}
	raw, err := io.ReadAll(io.LimitReader(r.Body, maxReply+1))
	if err != nil {
		return ErrOffline
	}
	if len(raw) > maxReply {
		return ErrProtocol
	}
	return decode(raw, out)
}

// В терминал допускаются только локальные сообщения об ошибках. Текст
// ответа, ошибки транспорта, адрес перенаправления и заголовки могут быть секретны.
func rejection(r *http.Response) error {
	var reply struct{ Code string }
	_ = jsonBody(r, &reply)
	switch r.StatusCode {
	case 401:
		return ErrSession
	case 403:
		return ErrDenied
	case 404:
		return ErrMissing
	case 412:
		return ErrStale
	case 409:
		switch reply.Code {
		case "history_cursor_expired":
			return ErrExpired
		case "question_closed", "question_expired", "stale_generation", "run_finished", "version_conflict":
			return ErrStale
		case "request_conflict":
			return ErrConflict
		}
	case 429, 502, 503, 504:
		return ErrOffline
	}
	return ErrRejected
}

type profile struct {
	Identity []json.RawMessage `json:"identity"`
	CSRF     string            `json:"csrf"`
	Build    string            `json:"build"`
	Writable *bool             `json:"writable"`
	Actions  []string          `json:"actions"`
	Features []string          `json:"features"`
}

var (
	buildID   = regexp.MustCompile(`^[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}$`)
	csrfID    = regexp.MustCompile(`^[A-Za-z0-9_-]{32}$`)
	sessionID = regexp.MustCompile(`^[A-Za-z0-9_-]{43}$`)
)

func has(values []string, name string) bool {
	for _, v := range values {
		if v == name {
			return true
		}
	}
	return false
}

func (p profile) identify(t Target) (Target, error) {
	// JSON null не должен оставлять значение из прежней привязки.
	t.Instance, t.Epoch, t.Revision = "", 0, ""
	if len(p.Identity) != 3 || json.Unmarshal(p.Identity[0], &t.Instance) != nil ||
		json.Unmarshal(p.Identity[1], &t.Epoch) != nil || json.Unmarshal(p.Identity[2], &t.Revision) != nil ||
		!t.validIdentity() || !buildID.MatchString(p.Build) || !csrfID.MatchString(p.CSRF) || p.Writable == nil ||
		!has(p.Actions, "run.read") || has(p.Actions, "approval.decide") || has(p.Features, "approval.decision.v1") ||
		!has(p.Features, "threads.list.v1") || !has(p.Features, "runs.list.v1") || !has(p.Features, "run.sse.v1") {
		return Target{}, ErrProtocol
	}
	return t, nil
}

func (p profile) permits(action string) bool {
	switch action {
	case "run.read":
		return has(p.Actions, action)
	case "run.answer", "run.start", "run.cancel":
		return p.Writable != nil && *p.Writable && has(p.Actions, action)
	}
	return false
}

type Client struct {
	target    Target
	saved     Target
	pending   bool
	origin    string
	transport *http.Transport
	cookie    *http.Cookie
	profile   profile
	noteOnly  bool
}

func (c *Client) Target() Target         { return c.target }
func (c *Client) Build() string          { return c.profile.Build }
func (c *Client) Can(action string) bool { return c.profile.permits(action) }

// Open обменивает одноразовый код на сессию в памяти. При новой привязке
// (bind) история и действия недоступны до подтверждения цели через Confirm.
func Open(ctx context.Context, port int, dir string, saved Target, bind bool) (*Client, error) {
	if port < 1 || port > 65535 || !validDir(dir) {
		return nil, ErrFiles
	}
	stat, err := directory(dir)
	if err != nil {
		return nil, err
	}
	t := Target{Port: port, Directory: dir, Device: uint64(stat.Dev), Inode: stat.Ino}
	if !bind && (!saved.valid() || port != saved.Port || dir != saved.Directory || !saved.sameDir()) {
		return nil, ErrChanged
	}
	return login(ctx, t, saved, bind, "")
}

// В CLI код читается после проверки каталога. Отдельное окно Desktop
// принимает код вручную и не получает доступ к привязке терминала.
func login(ctx context.Context, t, saved Target, bind bool, code string) (*Client, error) {
	port := t.Port
	c := &Client{
		target: t, saved: saved, pending: bind, noteOnly: code != "", origin: "http://127.0.0.1:" + strconv.Itoa(port),
		// Один RoundTrip, без перенаправлений, прокси, общих cookies,
		// автоматической распаковки и повторов на сохранённом соединении.
		transport: &http.Transport{
			DialContext:        (&net.Dialer{Timeout: 2 * time.Second}).DialContext,
			DisableCompression: true, DisableKeepAlives: true,
			ResponseHeaderTimeout: 8 * time.Second, MaxResponseHeaderBytes: 16384,
		},
	}
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	// Сначала проверяем ответ без авторизации, только затем открываем файл.
	res, err := c.exchange(ctx, http.MethodGet, "session", nil, 0)
	if err != nil {
		return nil, err
	}
	var probe struct{ Code string }
	err = jsonBody(res, &probe)
	res.Body.Close()
	if err != nil || res.StatusCode != 401 || probe.Code != "session_ended" {
		return nil, ErrProtocol
	}
	if !c.noteOnly {
		code, err = t.code()
		if err != nil {
			return nil, err
		}
	}
	body, _ := json.Marshal(map[string]string{"code": code})
	res, err = c.exchange(ctx, http.MethodPost, "login", &Intent{body: body}, 0)
	if err != nil {
		return nil, err
	}
	defer res.Body.Close()
	if res.StatusCode != 200 {
		return nil, rejection(res)
	}
	// При входе панель заменяет код именно в выбранном каталоге.
	// Предварительная проверка сама по себе не связывает порт и каталог.
	if !c.noteOnly {
		if next, e := t.code(); e != nil || next == code {
			return nil, ErrChanged
		}
	}
	cookies := res.Cookies()
	if len(cookies) != 1 || len(res.Header.Values("Set-Cookie")) != 1 ||
		cookies[0].Name != "atrice_panel_"+strconv.Itoa(port) || !sessionID.MatchString(cookies[0].Value) ||
		cookies[0].Path != "/ui" || cookies[0].Domain != "" || !cookies[0].HttpOnly || cookies[0].SameSite != http.SameSiteStrictMode {
		return nil, ErrProtocol
	}
	if err = jsonBody(res, &c.profile); err != nil {
		return nil, err
	}
	identity, err := c.profile.identify(t)
	if err != nil {
		if csrfID.MatchString(c.profile.CSRF) {
			c.cookie = cookies[0]
			c.Close()
		}
		return nil, err
	}
	c.target, c.cookie = identity, cookies[0]
	if !bind && c.target != saved {
		c.Close()
		return nil, ErrChanged
	}
	return c, nil
}

func (c *Client) Confirm(ctx context.Context) error {
	if err := c.verify(ctx, "run.read"); err != nil {
		return err
	}
	if err := replace(c.saved, c.target); err != nil {
		return err
	}
	c.saved = c.target
	c.pending = false
	return nil
}

// Close пытается завершить только сессию панели. Запуски остаются в Bot.
func (c *Client) Close() {
	if c.cookie == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if r, err := c.exchange(ctx, http.MethodDelete, "session", nil, 0); err == nil {
		r.Body.Close()
	}
	c.cookie = nil
	c.profile = profile{}
	c.transport.CloseIdleConnections()
}

func (c *Client) local() error {
	if c.noteOnly {
		return nil
	}
	if target, err := Load(); err != nil || target != c.saved || !c.target.sameDir() {
		return ErrChanged
	}
	return nil
}

// Не показываем в терминале ответы, в которые попали данные сессии.
func (c *Client) reflected(values ...string) bool {
	for _, text := range values {
		if c.cookie != nil && strings.Contains(text, c.cookie.Value) ||
			c.profile.CSRF != "" && strings.Contains(text, c.profile.CSRF) {
			return true
		}
	}
	return false
}

func (c *Client) exchange(ctx context.Context, method, path string, cmd *Intent, cursor int64) (*http.Response, error) {
	if c.noteOnly {
		switch method + " " + path {
		case "GET session", "DELETE session", "POST login", "POST notes":
		default:
			return nil, ErrDenied
		}
	}
	if err := c.local(); err != nil {
		return nil, err
	}
	if path != "session" && path != "login" && (c.pending || c.cookie == nil || c.target != c.saved) {
		return nil, ErrChanged
	}
	var body io.Reader
	if cmd != nil {
		body = bytes.NewReader(cmd.body)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.origin+"/ui/"+path, body)
	if err != nil {
		return nil, ErrProtocol
	}
	req.GetBody = nil
	req.Header.Set("X-Atrice-Web", "1")
	req.Header.Set("Origin", c.origin)
	req.Header.Set("Accept-Encoding", "identity")
	if c.cookie != nil {
		req.AddCookie(c.cookie)
		req.Header.Set("X-CSRF-Token", c.profile.CSRF)
	}
	if cmd != nil {
		req.Header.Set("Content-Type", "application/json")
		if cmd.key != "" {
			req.Header.Set("Idempotency-Key", cmd.key)
		}
		if cmd.version > 0 {
			req.Header.Set("If-Match", tag(cmd.version))
		}
	}
	if cursor > 0 {
		req.Header.Set("Last-Event-ID", strconv.FormatInt(cursor, 10))
		req.Header.Set("Accept", "text/event-stream")
	}
	res, err := c.transport.RoundTrip(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, ErrOffline
	}
	if err := c.local(); err != nil {
		res.Body.Close()
		return nil, err
	}
	if one(res.Header, "Cache-Control") != "no-store" || len(res.Header.Values("Content-Encoding")) > 0 ||
		(path != "login" && method != http.MethodDelete && len(res.Header.Values("Set-Cookie")) > 0) ||
		(res.StatusCode >= 300 && res.StatusCode < 400) {
		res.Body.Close()
		return nil, ErrProtocol
	}
	return res, nil
}

func (c *Client) get(ctx context.Context, path string, out any) (http.Header, error) {
	ctx, cancel := context.WithTimeout(ctx, 12*time.Second)
	defer cancel()
	res, err := c.exchange(ctx, http.MethodGet, path, nil, 0)
	if err != nil {
		return nil, err
	}
	defer res.Body.Close()
	if res.StatusCode != 200 {
		return nil, rejection(res)
	}
	if err := jsonBody(res, out); err != nil {
		return nil, err
	}
	return res.Header, c.local()
}

func (c *Client) verify(ctx context.Context, action string) error {
	if c.cookie == nil || !c.Can(action) {
		return ErrDenied
	}
	var p profile
	if _, err := c.get(ctx, "session", &p); err != nil {
		return err
	}
	t, err := p.identify(c.target)
	if err != nil {
		return err
	}
	if t != c.target || p.CSRF != c.profile.CSRF || (c.noteOnly && p.Build != c.profile.Build) {
		return ErrChanged
	}
	if !p.permits(action) {
		return ErrDenied
	}
	return nil
}
