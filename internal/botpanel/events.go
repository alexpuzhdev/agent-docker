package botpanel

import (
	"bufio"
	"context"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"time"
)

// Событие означает, что пора перечитать снимок. Доступные действия и
// Last-Event-ID для следующего подключения определяет только свежий снимок.
func (c *Client) signal(ctx context.Context, r Run) error {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	res, err := c.exchange(ctx, http.MethodGet, "runs/"+r.ID+"/events", nil, r.Version)
	if err != nil {
		return err
	}
	defer res.Body.Close()
	if res.StatusCode == 204 {
		return nil
	}
	if res.StatusCode != 200 {
		return rejection(res)
	}
	if media(res) != "text/event-stream" {
		return ErrProtocol
	}
	scan := bufio.NewScanner(res.Body)
	scan.Buffer(make([]byte, 2048), 16384)
	var kind, id, payload string
	for scan.Scan() {
		if err := c.local(); err != nil {
			return err
		}
		line := scan.Text()
		if strings.HasPrefix(line, ":") {
			continue
		}
		if line == "" {
			switch kind {
			case "":
				if id != "" || payload != "" {
					return ErrProtocol
				}
				continue
			case "reauth":
				return ErrSession
			case "unavailable":
				return ErrMissing
			case "offline":
				return ErrOffline
			case "reset":
				return nil
			case "change":
				var event struct {
					V               int
					ID              string `json:"run_id"`
					Seq, Generation int64
				}
				if decode([]byte(payload), &event) != nil || event.V != 1 || event.ID != r.ID || !validVersion(event.Seq) ||
					id != strconv.FormatInt(event.Seq, 10) {
					return ErrProtocol
				}
				if event.Seq != r.Version+1 || event.Generation != r.Generation {
					return ErrStale
				}
				return nil
			default:
				return ErrProtocol
			}
		}
		key, value, ok := strings.Cut(line, ":")
		if !ok {
			return ErrProtocol
		}
		value = strings.TrimPrefix(value, " ")
		switch {
		case key == "event" && kind == "":
			kind = value
		case key == "id" && id == "":
			id = value
		case key == "data" && payload == "":
			payload = value
		default:
			return ErrProtocol
		}
	}
	// Периодическое обновление даже молчащего потока не является обрывом.
	if errors.Is(ctx.Err(), context.DeadlineExceeded) {
		return nil
	}
	return ErrOffline
}

func temporary(err error) bool {
	return errors.Is(err, ErrOffline) || errors.Is(err, context.DeadlineExceeded)
}

// Follow только читает. При обрыве увеличивает паузу, перед переподключением
// всегда сверяет состояние через GET, включая reset, разрыв версий и 204.
func (c *Client) Follow(ctx context.Context, r Run, notify func(Run, error)) error {
	if !r.valid() {
		return ErrProtocol
	}
	delay := 250 * time.Millisecond
	for r.Active() {
		err := c.signal(ctx, r)
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if err != nil && !temporary(err) && err != ErrStale && err != ErrProtocol {
			return err
		}
		if err != nil {
			notify(r, ErrOffline)
		}
		var fresh Run
		for {
			current, readErr := c.Run(ctx, r.ID)
			if ctx.Err() != nil {
				return ctx.Err()
			}
			if readErr == nil {
				if current.Version < r.Version || current.Generation < r.Generation {
					return ErrProtocol
				}
				fresh = current
				break
			}
			if !temporary(readErr) {
				return readErr
			}
			notify(r, ErrOffline)
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After(delay):
			}
			delay = min(5*time.Second, 2*delay)
		}
		notify(fresh, nil)
		if fresh.Version == r.Version && fresh.Active() {
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After(delay):
			}
			delay = min(5*time.Second, 2*delay)
		} else {
			delay = 250 * time.Millisecond
		}
		r = fresh
	}
	return nil
}
