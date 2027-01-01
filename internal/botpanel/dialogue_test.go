package botpanel

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func waitingRun() Run {
	return Run{
		Row:  Row{ID: runID, Version: 11, Generation: 3, Phase: "waiting_input"},
		Next: "answer", Question: &Question{ID: questionID, Prompt: "Где?", Choices: []Choice{{Ref: ref, Title: "Мой выбор"}}},
	}
}

func snapshot(w http.ResponseWriter, status int, version int, phase string) {
	w.Header().Set("ETag", tag(int64(version)))
	if status == 202 {
		w.Header().Set("Location", "/ui/runs/"+runID)
	}
	w.WriteHeader(status)
	fmt.Fprintf(w, `{"run_id":%q,"generation":3,"version":%d,"phase":%q}`, runID, version, phase)
}

func TestHistoryPagesKeepRevisionAndScope(t *testing.T) {
	ctx := context.Background()
	s := panelStand(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.Query().Get("limit") != "30" {
			t.Error("wrong page request")
		}
		switch r.URL.Path {
		case "/ui/threads":
			if r.URL.Query().Get("cursor") == pageKey {
				fmt.Fprintf(w, `{"items":[],"view_revision":"v1_%s","cursor":null}`, strings.Repeat("e", 32))
				return
			}
			fmt.Fprintf(w, `{"items":[{"thread_id":%q,"title":"Вчера","last_run":%q}],"cursor":%q,"view_revision":%q}`, threadID, runID, pageKey, viewKey)
		case "/ui/threads/" + threadID + "/runs":
			fmt.Fprintf(w, `{"items":[{"run_id":%q,"version":11,"generation":3,"phase":"answered","summary":"готово"}],"cursor":null,"view_revision":%q}`, runID, viewKey)
		default:
			t.Error("unexpected path")
		}
	})
	c := s.connect(t)
	page, err := c.Threads(ctx, "", "")
	if err != nil || len(page.Items) != 1 || page.Items[0].ID != threadID {
		t.Fatal(err)
	}
	rows, err := c.Runs(ctx, page.Items[0].ID, "", "")
	if err != nil || len(rows.Items) != 1 || rows.Items[0].ID != runID || rows.Items[0].Summary != "готово" {
		t.Fatal(err)
	}
	if _, err := c.Threads(ctx, page.Cursor, page.View); err != ErrExpired {
		t.Fatal("mixed two views")
	}
	before := s.hits.Load()
	if _, err := c.Threads(ctx, "/../../", page.View); err != ErrProtocol {
		t.Fatal(err)
	}
	if _, err := c.Runs(ctx, "x?bad=true", "", ""); err != ErrProtocol {
		t.Fatal(err)
	}
	if _, err := c.Run(ctx, "../login"); err != ErrProtocol {
		t.Fatal(err)
	}
	if _, err := c.Message(threadID, strings.Repeat("я", 1001)); err == nil {
		t.Fatal("long message accepted")
	}
	if before != s.hits.Load() {
		t.Fatal("invalid parameters sent")
	}
}

func TestUnknownOutcomeNeedsExplicitExactReplay(t *testing.T) {
	ctx := context.Background()
	var mu sync.Mutex
	var first string
	s := panelStand(t, func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		if r.URL.Path != "/ui/messages" || r.Method != "POST" || r.Header.Get("If-Match") != "" {
			t.Error("wrong operation")
		}
		var body map[string]string
		if json.Unmarshal(raw, &body) != nil || len(body) != 2 || body["text"] != "точно заданный текст" || body["thread_id"] != threadID {
			t.Error("extra or missing context")
		}
		replay := string(raw) + r.Header.Get("Idempotency-Key")
		mu.Lock()
		defer mu.Unlock()
		if first == "" {
			first = replay
			conn, _, err := w.(http.Hijacker).Hijack()
			if err != nil {
				t.Error(err)
				return
			}
			conn.Close()
			return
		}
		if replay != first {
			t.Error("replayed a different intent")
		}
		snapshot(w, 202, 1, "queued")
	})
	c := s.connect(t)
	intent, err := c.Message(threadID, "точно заданный текст")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := c.Execute(ctx, intent); err != ErrUncertain || s.posts.Load() != 1 {
		t.Fatal("automatic retry or false success", err)
	}
	rec, err := c.Execute(ctx, intent)
	if err != nil || rec.Run.ID != runID || rec.Run.Version != 1 || s.posts.Load() != 2 {
		t.Fatal("receipt", err)
	}
}

func TestDecisionUsesCheckedChoiceAndIndependentCancellation(t *testing.T) {
	ctx := context.Background()
	s := panelStand(t, func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if json.NewDecoder(r.Body).Decode(&body) != nil || r.Header.Get("If-Match") != `"11"` || body["generation"] != float64(3) {
			t.Error("lost precondition")
		}
		switch r.URL.Path {
		case "/ui/runs/" + runID + "/answers":
			if len(body) != 3 || body["choice_ref"] != ref || body["question_id"] != questionID {
				t.Error("wrong choice")
			}
			snapshot(w, 202, 12, "queued")
		case "/ui/runs/" + runID + "/cancel":
			if len(body) != 1 {
				t.Error("unexpected cancellation payload")
			}
			snapshot(w, 200, 12, "cancelled")
		default:
			t.Error("unknown operation")
		}
	})
	c := s.connect(t)
	answer, err := c.Answer(waitingRun(), 0)
	if err != nil {
		t.Fatal(err)
	}
	cancel, err := c.Cancel(waitingRun())
	if err != nil || answer.key == cancel.key {
		t.Fatal("not separate actions")
	}
	for _, intent := range []Intent{answer, cancel} {
		got, err := c.Execute(ctx, intent)
		if err != nil || got.Run.Version != 12 {
			t.Fatal(err)
		}
	}
	for _, kind := range []string{"phase", "action", "generation", "question", "reference", "unknown"} {
		r := waitingRun()
		switch kind {
		case "phase":
			r.Phase = "future"
		case "action":
			r.Next = "approve"
		case "generation":
			r.Generation = 0
		case "question":
			r.Question.ID = "invalid"
		case "reference":
			r.Question.Choices[0].Ref = "../other"
		case "unknown":
			r.Next = ""
		}
		if _, err := c.Answer(r, 0); err == nil {
			t.Fatal(kind)
		}
		if _, err := c.Cancel(r); err == nil {
			t.Fatal(kind)
		}
	}
	if s.posts.Load() != 2 {
		t.Fatal("unexpected operation")
	}
}

func TestStaleDecisionConflictAndMalformedReceipt(t *testing.T) {
	for _, tc := range []struct {
		status int
		code   string
		want   error
	}{
		{412, "stale_version", ErrStale}, {409, "question_closed", ErrStale}, {409, "stale_generation", ErrStale},
		{409, "request_conflict", ErrConflict}, {404, "not_found", ErrMissing}, {401, "x", ErrSession},
		{500, "x", ErrUncertain}, {202, "x", ErrUncertain},
	} {
		t.Run(fmt.Sprint(tc.status)+tc.code, func(t *testing.T) {
			s := panelStand(t, func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(tc.status)
				fmt.Fprintf(w, `{"code":%q,"detail":"secret-test-value"}`, tc.code)
			})
			c := s.connect(t)
			cmd, _ := c.Answer(waitingRun(), 0)
			if _, err := c.Execute(context.Background(), cmd); err != tc.want || strings.Contains(err.Error(), "secret-test-value") || s.posts.Load() != 1 {
				t.Fatal(err)
			}
		})
	}
}

func TestSnapshotRequiresIdentityAndUniqueETag(t *testing.T) {
	for _, name := range []string{"wrong_id", "missing_tag", "two_tags", "wrong_version", "duplicate_key", "wrong_case", "oversize", "echo_cookie", "echo_csrf"} {
		t.Run(name, func(t *testing.T) {
			s := panelStand(t, func(w http.ResponseWriter, r *http.Request) {
				id := runID
				if name == "wrong_id" {
					id = threadID
				}
				if name != "missing_tag" {
					w.Header().Set("ETag", tag(3))
				}
				if name == "two_tags" {
					w.Header().Add("ETag", tag(3))
				}
				if name == "wrong_version" {
					w.Header().Set("ETag", tag(4))
				}
				extra := ""
				if name == "duplicate_key" {
					extra = `,"version":3`
				}
				if name == "wrong_case" {
					extra = `,"Version":3`
				}
				if name == "oversize" {
					extra = `,"unknown":"` + strings.Repeat("x", maxReply) + `"`
				}
				if name == "echo_cookie" {
					extra = `,"result":{"text":"` + sid + `"}`
				}
				if name == "echo_csrf" {
					extra = `,"tracker_result":{"card":{"title":"` + csrf + `"}}`
				}
				fmt.Fprintf(w, `{"run_id":%q,"version":3,"phase":"running"%s}`, id, extra)
			})
			if _, err := s.connect(t).Run(context.Background(), runID); err != ErrProtocol {
				t.Fatal(err)
			}
		})
	}
}

func TestStreamReconnectsOnlyFromSnapshot(t *testing.T) {
	var streams, reads atomic.Int32
	s := panelStand(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" {
			t.Error("stream caused a write")
		}
		switch r.URL.Path {
		case "/ui/runs/" + runID + "/events":
			w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
			if r.Header.Get("Accept") != "text/event-stream" {
				t.Error("no SSE negotiation")
			}
			n := streams.Add(1)
			if r.Header.Get("Last-Event-ID") != fmt.Sprint(n+10) {
				t.Error("reconnected from unchecked event")
			}
			switch n {
			case 1:
				fmt.Fprint(w, ": heartbeat\n\n") // lost connection
			case 2:
				fmt.Fprintf(w, "id: 888\nevent: change\ndata: {\"v\":1,\"run_id\":%q,\"seq\":888,\"generation\":3}\n\n", runID)
			case 3:
				fmt.Fprint(w, "event: reset\ndata: {}\n\n")
			case 4:
				fmt.Fprintf(w, "id: 15\nevent: change\ndata: {\"v\":1,\"run_id\":%q,\"seq\":15,\"generation\":8}\n\n", runID)
			case 5:
				fmt.Fprintf(w, "id: 16\r\nevent: change\r\ndata: {\"v\":1,\"run_id\":%q,\"seq\":16,\"generation\":3}\r\n\r\n", runID)
			default:
				t.Error("reconnected after completion")
			}
		case "/ui/runs/" + runID:
			n := reads.Add(1)
			if n == 5 {
				snapshot(w, 200, 16, "answered")
			} else {
				snapshot(w, 200, int(n)+11, "running")
			}
		default:
			t.Error("unexpected path")
		}
	})
	c := s.connect(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	var final Run
	var interrupted bool
	err := c.Follow(ctx, waitingRun(), func(r Run, err error) {
		if err != nil {
			interrupted = true
		} else {
			final = r
		}
	})
	if err != nil || !interrupted || streams.Load() != 5 || reads.Load() != 5 || final.Phase != "answered" || s.posts.Load() != 0 {
		t.Fatal("reconciliation failed", err)
	}
}

func TestStreamExitNeverCancelsAndRevocationClears(t *testing.T) {
	for _, mode := range []string{"detach", "reauth", "unavailable"} {
		t.Run(mode, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			s := panelStand(t, func(w http.ResponseWriter, r *http.Request) {
				if r.Method != "GET" || !strings.HasSuffix(r.URL.Path, "/events") {
					t.Error("unexpected request")
				}
				w.Header().Set("Content-Type", "text/event-stream")
				if mode == "detach" {
					w.(http.Flusher).Flush()
					cancel()
					<-r.Context().Done()
				} else {
					fmt.Fprintf(w, "event: %s\ndata: {}\n\n", mode)
				}
			})
			c := s.connect(t)
			err := c.Follow(ctx, waitingRun(), func(Run, error) { t.Error("updated after revocation") })
			want := map[string]error{"detach": context.Canceled, "reauth": ErrSession, "unavailable": ErrMissing}[mode]
			if !errors.Is(err, want) || s.posts.Load() != 0 {
				t.Fatal("unexpected result", err)
			}
		})
	}
}
