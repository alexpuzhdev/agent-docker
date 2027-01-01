package botpanel

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"
)

// Соединение существует только между окном согласия и его дочерним
// процессом. Никаких путей, URL, команд CLI и доступа к истории через IPC.
type noteTarget struct {
	Port     int    `json:"port"`
	Instance string `json:"instance"`
	Epoch    int64  `json:"epoch"`
	Revision string `json:"revision"`
	Build    string `json:"build"`
}

type noteRequest struct {
	Op     string     `json:"op"`
	Port   int        `json:"port"`
	Code   string     `json:"code"`
	Target noteTarget `json:"target"`
	Label  string     `json:"label"`
}

type noteReply struct {
	Status string      `json:"status"`
	Target *noteTarget `json:"target,omitempty"`
}

func noteInput(raw []byte, q *noteRequest) bool {
	// В локальном IPC обе стороны поставляются вместе. В отличие от
	// расширяемого ответа панели здесь отклоняем и неизвестные поля.
	d := json.NewDecoder(bytes.NewReader(raw))
	d.DisallowUnknownFields()
	return decode(raw, q) == nil && d.Decode(q) == nil
}

var shortName = regexp.MustCompile(`^[\p{L}\p{N}][\p{L}\p{N} ._()+-]*$`)

func (c *Client) saveLabel(ctx context.Context, name string) error {
	if !shortName.MatchString(name) || strings.TrimSpace(name) != name || utf8.RuneCountInString(name) > 60 {
		return ErrRejected
	}
	intent, err := c.intent("run.start", "notes", Run{}, map[string]string{"text": "Проект: " + name})
	if err != nil {
		return err
	}
	if err := c.verify(ctx, intent.action); err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(ctx, 12*time.Second)
	defer cancel()
	res, err := c.exchange(ctx, http.MethodPost, intent.path, &intent, 0)
	if err != nil {
		return ErrUncertain
	}
	defer res.Body.Close()
	if res.StatusCode >= 400 && res.StatusCode < 500 && res.StatusCode != 408 {
		return rejection(res)
	}
	var receipt struct {
		ID       string `json:"note_id"`
		Revision int64  `json:"revision"`
	}
	if res.StatusCode != 201 || jsonBody(res, &receipt) != nil || !uuid.MatchString(receipt.ID) || !validVersion(receipt.Revision) {
		return ErrUncertain
	}
	return nil
}

func noteStatus(err error) string {
	switch {
	case errors.Is(err, ErrOffline), errors.Is(err, context.DeadlineExceeded):
		return "offline"
	case errors.Is(err, ErrChanged), errors.Is(err, ErrSession):
		return "stale"
	case errors.Is(err, ErrDenied), errors.Is(err, ErrRejected):
		return "denied"
	case errors.Is(err, ErrUncertain), errors.Is(err, ErrConflict):
		return "unknown"
	default:
		return "incompatible"
	}
}

// ServeNotes обслуживает один порт и одну сессию. Вход показывает цель,
// выбор закрепляет её, каждый запрос заново проверяет сессию. Любая ошибка
// завершает канал. После обрыва доставки нет автоматических повторов.
func ServeNotes(in io.Reader, out io.Writer) {
	ctx := context.Background()
	sc := bufio.NewScanner(in)
	sc.Buffer(make([]byte, 2048), 2048)
	encoder := json.NewEncoder(out)
	fail := func(err error) { _ = encoder.Encode(noteReply{Status: noteStatus(err)}) }
	var first noteRequest
	if !sc.Scan() || !noteInput(sc.Bytes(), &first) || first.Op != "open" || first.Label != "" ||
		first.Target != (noteTarget{}) || first.Port < 1 || first.Port > 65535 ||
		len(first.Code) != 24 || !loginCode.MatchString(first.Code) {
		fail(ErrProtocol)
		return
	}
	c, err := login(ctx, Target{Port: first.Port}, Target{}, true, first.Code)
	first = noteRequest{}
	if err != nil {
		fail(err)
		return
	}
	defer c.Close()
	if !c.Can("run.start") {
		fail(ErrDenied)
		return
	}
	t := c.target
	view := noteTarget{t.Port, t.Instance, t.Epoch, t.Revision, c.Build()}
	if encoder.Encode(noteReply{"offer", &view}) != nil {
		return
	}
	for sc.Scan() {
		var q noteRequest
		if !noteInput(sc.Bytes(), &q) || q.Port != 0 || q.Code != "" || q.Target != view ||
			(q.Op != "save" && q.Label != "") || c.pending != (q.Op == "select") {
			fail(ErrProtocol)
			return
		}
		status := "ready"
		switch q.Op {
		case "select", "check":
			err = c.verify(ctx, "run.start")
			if err == nil {
				c.saved, c.pending = t, false
			}
		case "save":
			err = c.saveLabel(ctx, q.Label)
			status = "saved"
		default:
			err = ErrDenied
		}
		if err != nil {
			fail(err)
			return
		}
		if encoder.Encode(noteReply{Status: status}) != nil {
			return
		}
	}
}
