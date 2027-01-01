package botpanel

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

var (
	uuid     = regexp.MustCompile(`^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$`)
	cursorID = regexp.MustCompile(`^h1_[A-Za-z0-9_-]{32}$`)
	viewID   = regexp.MustCompile(`^v1_[A-Za-z0-9_-]{32}$`)
	choiceID = regexp.MustCompile(`^c[0-9a-f]{24}$`)
)

func validVersion(n int64) bool { return n > 0 && n < 1<<53 }
func tag(v int64) string        { return `"` + strconv.FormatInt(v, 10) + `"` }

type Thread struct {
	ID    string `json:"thread_id"`
	Title string `json:"title"`
	Last  string `json:"last_run"`
	Phase string `json:"phase"`
}

type Row struct {
	ID         string `json:"run_id"`
	Version    int64  `json:"version"`
	Generation int64  `json:"generation"`
	Phase      string `json:"phase"`
	Summary    string `json:"summary"`
}

type Page[T any] struct {
	Items  []T    `json:"items"`
	Cursor string `json:"cursor"`
	View   string `json:"view_revision"`
}

func page[T any](ctx context.Context, c *Client, path, cursor, view string, validate func(T) string) (Page[T], error) {
	var p Page[T]
	path += "?limit=30"
	if cursor != "" {
		if !cursorID.MatchString(cursor) || !viewID.MatchString(view) {
			return p, ErrProtocol
		}
		path += "&cursor=" + cursor
	}
	if err := c.verify(ctx, "run.read"); err != nil {
		return p, err
	}
	if _, err := c.get(ctx, path, &p); err != nil {
		return Page[T]{}, err
	}
	if !viewID.MatchString(p.View) || p.Items == nil || len(p.Items) > 30 || p.Cursor != "" && (!cursorID.MatchString(p.Cursor) || p.Cursor == cursor) {
		return Page[T]{}, ErrProtocol
	}
	if view != "" && p.View != view {
		return Page[T]{}, ErrExpired
	}
	seen := map[string]bool{}
	for _, item := range p.Items {
		id := validate(item)
		if !uuid.MatchString(id) || seen[id] {
			return Page[T]{}, ErrProtocol
		}
		seen[id] = true
	}
	return p, nil
}

func (c *Client) Threads(ctx context.Context, cursor, view string) (Page[Thread], error) {
	return page(ctx, c, "threads", cursor, view, func(t Thread) string {
		if len(t.Title) == 0 || utf8.RuneCountInString(t.Title) > 80 || t.Last != "" && !uuid.MatchString(t.Last) || c.reflected(t.Title) {
			return ""
		}
		return t.ID
	})
}

func (c *Client) Runs(ctx context.Context, thread, cursor, view string) (Page[Row], error) {
	if !uuid.MatchString(thread) {
		return Page[Row]{}, ErrProtocol
	}
	return page(ctx, c, "threads/"+thread+"/runs", cursor, view, func(r Row) string {
		if !validVersion(r.Version) || r.Phase == "" || utf8.RuneCountInString(r.Summary) > 160 || c.reflected(r.Summary) {
			return ""
		}
		return r.ID
	})
}

// Из снимка нужны только данные диалога. Команды инструментов, ссылки
// и запросы согласования не интерпретируются.
type Choice struct {
	Ref      string `json:"choice_ref"`
	Title    string `json:"title"`
	Key      string `json:"key"`
	Board    string `json:"board"`
	Revision int64  `json:"revision"`
	Created  string `json:"created_at"`
}

type Question struct {
	ID      string   `json:"question_id"`
	Prompt  string   `json:"prompt"`
	Choices []Choice `json:"choices"`
}

type Run struct {
	Row
	Next     string    `json:"next_action"`
	Question *Question `json:"question"`
	Result   *struct {
		Text string `json:"text"`
	} `json:"result"`
	Tracker *struct {
		Card struct{ Key, Title, Status string } `json:"card"`
	} `json:"tracker_result"`
	Error string `json:"error"`
}

func (r Run) Active() bool {
	if !validVersion(r.Generation) {
		return false
	}
	switch r.Phase {
	case "queued", "leased", "running", "verifying", "pausing", "waiting_input":
		return true
	}
	return false
}

func (r Run) CanAnswer() bool {
	return r.Active() && r.Phase == "waiting_input" && r.Next == "answer" && r.Question != nil
}
func (r Run) CanCancel() bool {
	return r.Active() && (r.Next == "cancel" || r.CanAnswer())
}

func (r Run) valid() bool {
	if !uuid.MatchString(r.ID) || !validVersion(r.Version) || r.Phase == "" || len(r.Phase) > 80 ||
		r.Generation != 0 && !validVersion(r.Generation) || r.Result != nil && utf8.RuneCountInString(r.Result.Text) > 8000 {
		return false
	}
	if q := r.Question; q != nil {
		if !uuid.MatchString(q.ID) || len(q.Choices) < 1 || len(q.Choices) > 50 || utf8.RuneCountInString(q.Prompt) > 256 {
			return false
		}
		seen := map[string]bool{}
		for _, opt := range q.Choices {
			if !choiceID.MatchString(opt.Ref) || seen[opt.Ref] || (opt.Title == "" && opt.Key == "") || utf8.RuneCountInString(opt.Title) > 8000 {
				return false
			}
			seen[opt.Ref] = true
		}
	}
	return true
}

func (c *Client) Run(ctx context.Context, id string) (Run, error) {
	if !uuid.MatchString(id) {
		return Run{}, ErrProtocol
	}
	if err := c.verify(ctx, "run.read"); err != nil {
		return Run{}, err
	}
	var r Run
	h, err := c.get(ctx, "runs/"+id, &r)
	if err != nil {
		return Run{}, err
	}
	if !r.valid() || r.ID != id || one(h, "ETag") != tag(r.Version) || len(h.Values("Location")) != 0 {
		return Run{}, ErrProtocol
	}
	if r.Result != nil && c.reflected(r.Result.Text) {
		return Run{}, ErrProtocol
	}
	if r.Tracker != nil {
		card := r.Tracker.Card
		if c.reflected(card.Key, card.Title, card.Status) {
			return Run{}, ErrProtocol
		}
	}
	if q := r.Question; q != nil {
		if c.reflected(q.Prompt) {
			return Run{}, ErrProtocol
		}
		for _, opt := range q.Choices {
			if c.reflected(opt.Created, opt.Title, opt.Key, opt.Board) {
				return Run{}, ErrProtocol
			}
		}
	}
	return r, nil
}

// Intent фиксирует содержимое одной команды. Повтор в той же сессии сохраняет
// точные байты запроса, ключ и предусловия.
type Intent struct {
	client                 *Client
	action, path, key, run string
	version, generation    int64
	body                   []byte
}

func (c *Client) intent(action, path string, run Run, body any) (Intent, error) {
	if !c.Can(action) {
		return Intent{}, ErrDenied
	}
	var key [16]byte
	if _, err := rand.Read(key[:]); err != nil {
		return Intent{}, ErrRejected
	}
	payload, err := json.Marshal(body)
	if err != nil {
		return Intent{}, ErrRejected
	}
	return Intent{client: c, action: action, path: path, key: hex.EncodeToString(key[:]), run: run.ID, version: run.Version, generation: run.Generation, body: payload}, nil
}

func (c *Client) NewThread() (Intent, error) {
	return c.intent("run.start", "threads", Run{}, map[string]string{"scope": "my_notes", "mode": "H1"})
}

func (c *Client) Message(thread, text string) (Intent, error) {
	if !uuid.MatchString(thread) || strings.TrimSpace(text) == "" || strings.ContainsRune(text, 0) ||
		!utf8.ValidString(text) || utf8.RuneCountInString(text) > 1000 {
		return Intent{}, ErrRejected
	}
	return c.intent("run.start", "messages", Run{}, map[string]string{"thread_id": thread, "text": text})
}

func (c *Client) Answer(r Run, index int) (Intent, error) {
	if !r.valid() || !r.CanAnswer() || index < 0 || index >= len(r.Question.Choices) {
		return Intent{}, ErrDenied
	}
	return c.intent("run.answer", "runs/"+r.ID+"/answers", r, map[string]any{
		"question_id": r.Question.ID, "choice_ref": r.Question.Choices[index].Ref, "generation": r.Generation,
	})
}

func (c *Client) Cancel(r Run) (Intent, error) {
	if !r.valid() || !r.CanCancel() {
		return Intent{}, ErrDenied
	}
	return c.intent("run.cancel", "runs/"+r.ID+"/cancel", r, map[string]int64{"generation": r.Generation})
}

type Receipt struct {
	Thread string
	Run    Run
}

func (c *Client) Execute(ctx context.Context, cmd Intent) (Receipt, error) {
	if cmd.client != c || cmd.key == "" {
		return Receipt{}, ErrDenied
	}
	if err := c.verify(ctx, cmd.action); err != nil {
		return Receipt{}, err
	}
	ctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	res, err := c.exchange(ctx, http.MethodPost, cmd.path, &cmd, 0)
	if err != nil {
		if err == ErrChanged {
			return Receipt{}, err
		}
		return Receipt{}, ErrUncertain
	}
	defer res.Body.Close()
	if res.StatusCode >= 400 && res.StatusCode < 500 && res.StatusCode != 408 {
		return Receipt{}, rejection(res)
	}
	if cmd.path == "threads" {
		var t Thread
		if res.StatusCode != 201 || jsonBody(res, &t) != nil || !uuid.MatchString(t.ID) {
			return Receipt{}, ErrUncertain
		}
		return Receipt{Thread: t.ID}, c.local()
	}
	var r Run
	accepted := res.StatusCode == 202
	if (!accepted && !(cmd.action == "run.cancel" && res.StatusCode == 200)) ||
		jsonBody(res, &r) != nil || !r.valid() || one(res.Header, "ETag") != tag(r.Version) ||
		(cmd.run != "" && (r.ID != cmd.run || r.Generation != cmd.generation || r.Version < cmd.version)) ||
		(accepted && one(res.Header, "Location") != "/ui/runs/"+r.ID) ||
		(!accepted && len(res.Header.Values("Location")) != 0) {
		return Receipt{}, ErrUncertain
	}
	return Receipt{Run: r}, c.local()
}
