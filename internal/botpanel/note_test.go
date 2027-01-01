package botpanel

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func noteStand(t *testing.T, route http.HandlerFunc) (*stand, noteTarget, noteRequest) {
	t.Helper()
	s := panelStand(t, route)
	// If the adapter consults the terminal binding it cannot log in.
	bad := filepath.Join(t.TempDir(), "blocked")
	if err := os.WriteFile(bad, []byte("not a directory"), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("XDG_CONFIG_HOME", bad)
	return s, noteTarget{s.port, testInstance, 7, testRevision, "0.1.32"},
		noteRequest{Op: "open", Port: s.port, Code: oneTime}
}

func noteExchange(t *testing.T, requests ...noteRequest) []noteReply {
	t.Helper()
	var input, output bytes.Buffer
	for _, q := range requests {
		if err := json.NewEncoder(&input).Encode(q); err != nil {
			t.Fatal(err)
		}
	}
	ServeNotes(&input, &output)
	for _, forbidden := range []string{sid, csrf, oneTime, "private", "Atlas", "directory", "note_id"} {
		if strings.Contains(output.String(), forbidden) {
			t.Fatal("unexpected data in reply")
		}
	}
	var replies []noteReply
	d := json.NewDecoder(&output)
	for d.More() {
		var r noteReply
		if err := d.Decode(&r); err != nil {
			t.Fatal(err)
		}
		replies = append(replies, r)
	}
	return replies
}

func TestIndependentNote(t *testing.T) {
	keys := make(map[string]bool)
	s, target, open := noteStand(t, func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		if r.Method+" "+r.URL.Path != "POST /ui/notes" ||
			string(raw) != `{"text":"Проект: Atlas"}` || r.Header.Get("If-Match") != "" {
			t.Error("only the explicit label is allowed")
		}
		key := r.Header.Get("Idempotency-Key")
		if keys[key] {
			t.Error("two distinct confirmations must have different keys")
		}
		keys[key] = true
		w.WriteHeader(201)
		fmt.Fprintf(w, `{"note_id":%q,"revision":1}`, threadID)
	})
	save := noteRequest{Op: "save", Target: target, Label: "Atlas"}
	replies := noteExchange(t, open, noteRequest{Op: "select", Target: target},
		noteRequest{Op: "check", Target: target}, save, save)
	if len(replies) != 5 || replies[0].Status != "offer" || *replies[0].Target != target ||
		replies[1].Status != "ready" || replies[2].Status != "ready" ||
		replies[3].Status != "saved" || replies[4].Status != "saved" || s.posts.Load() != 2 {
		t.Fatalf("bad confirmation flow: %+v", replies)
	}
}

func TestNoteConsentRequired(t *testing.T) {
	for _, kind := range []string{"before", "change", "version", "port", "history", "run", "shell", "privileged",
		"missing", "bad", "revoked", "readonly", "long", "path", "newline", "bidi", "empty", "different"} {
		t.Run(kind, func(t *testing.T) {
			s, target, open := noteStand(t, nil)
			save := noteRequest{Op: "save", Target: target, Label: "Atlas"}
			req := []noteRequest{open, {Op: "select", Target: target}}
			switch kind {
			case "before":
				req = req[:1]
			case "change":
				save.Target.Epoch++
			case "version":
				save.Target.Build = "1.0.1"
			case "port":
				save.Target.Port++
			case "history", "run", "shell":
				save.Op, save.Label = kind, ""
			case "long":
				save.Label = strings.Repeat("я", 61)
			case "path":
				save.Label = "file/home"
			case "newline":
				save.Label = "go\nprivate"
			case "bidi":
				save.Label = "go\u202eprivate"
			case "empty":
				save.Label = ""
			case "different":
				save.Target.Instance = "bot_" + strings.Repeat("0", 32)
			default:
				s.kind.Store(kind)
			}
			replies := noteExchange(t, append(req, save)...)
			if len(replies) == 0 || replies[len(replies)-1].Status == "saved" || s.posts.Load() != 0 {
				t.Error("unexpected access")
			}
		})
	}
}

func TestNoteLocalProtocol(t *testing.T) {
	for _, line := range []string{
		`{"op":"open","op":"select"}`, `{"op":"open","port":1,"history":true}`,
		`{"Op":"open"}`, `{"op":"open","port":0,"code":"bad"}`, strings.Repeat("a", 2100),
	} {
		var out bytes.Buffer
		ServeNotes(strings.NewReader(line+"\n"), &out)
		if out.String() != "{\"status\":\"incompatible\"}\n" {
			t.Fatal("expected a single local failure")
		}
	}
}

func TestNoteStaleSession(t *testing.T) {
	for _, kind := range []string{"changed", "epoch", "revision", "upgraded", "readonly", "revoked", "missing"} {
		t.Run(kind, func(t *testing.T) {
			s, target, open := noteStand(t, nil)
			in, ask := io.Pipe()
			replies, out := io.Pipe()
			defer replies.Close()
			defer ask.Close()
			go func() {
				defer out.Close()
				defer in.Close()
				ServeNotes(in, out)
			}()
			var reply noteReply
			req, resp := json.NewEncoder(ask), json.NewDecoder(replies)
			for _, msg := range []noteRequest{open, {Op: "select", Target: target}} {
				if req.Encode(msg) != nil || resp.Decode(&reply) != nil {
					t.Fatal("startup failed")
				}
			}
			s.kind.Store(kind)
			if req.Encode(noteRequest{Op: "save", Target: target, Label: "Atlas"}) != nil ||
				resp.Decode(&reply) != nil || s.posts.Load() != 0 ||
				(reply.Status != "stale" && reply.Status != "incompatible" && reply.Status != "denied") {
				t.Fatal("did not check the current session before sending")
			}
		})
	}
}

func TestNoteNoReplay(t *testing.T) {
	for _, code := range []int{201, 200, 307, 500, 503} {
		t.Run(fmt.Sprint(code), func(t *testing.T) {
			s, target, open := noteStand(t, func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(code)
				fmt.Fprint(w, `{"note_id":"private","revision":1}`)
			})
			save := noteRequest{Op: "save", Target: target, Label: "Atlas"}
			replies := noteExchange(t, open, noteRequest{Op: "select", Target: target}, save, save)
			if len(replies) != 3 || replies[2].Status != "unknown" || s.posts.Load() != 1 {
				t.Fatal("a write with a lost receipt must end the channel")
			}
		})
	}
}
