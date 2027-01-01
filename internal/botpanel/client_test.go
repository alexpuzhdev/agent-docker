package botpanel

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
)

const (
	threadID   = "07070707-1111-4222-8333-444444444444"
	runID      = "08080808-1111-4222-8333-444444444444"
	questionID = "09090909-1111-4222-8333-444444444444"
	ref        = "c0123456789abcdef01234567"
	oneTime    = "test_code_1234567890abcd"
)

var (
	sid          = strings.Repeat("T", 43)
	csrf         = strings.Repeat("f", 32)
	testInstance = "bot_" + strings.Repeat("b", 32)
	testRevision = "rev_" + strings.Repeat("d", 32)
	viewKey      = "v1_" + strings.Repeat("v", 32)
	pageKey      = "h1_" + strings.Repeat("c", 32)
)

type stand struct {
	port    int
	dir     string
	address string
	kind    atomic.Value
	hits    atomic.Int32
	posts   atomic.Int32
}

func (s *stand) profile() map[string]any {
	record := map[string]any{
		"identity": []any{testInstance, 7, testRevision}, "csrf": csrf, "build": "0.1.32", "writable": true,
		"features": []string{"runs.list.v1", "threads.list.v1", "run.sse.v1", "future.export"},
		"actions":  []string{"run.read", "run.answer", "run.start", "run.cancel", "future.start"},
	}
	switch s.kind.Load() {
	case "changed":
		record["identity"] = []any{"bot_" + strings.Repeat("a", 32), 7, testRevision}
	case "epoch":
		record["identity"] = []any{testInstance, 8, testRevision}
	case "revision":
		record["identity"] = []any{testInstance, 7, "rev_" + strings.Repeat("2", 32)}
	case "null":
		record["identity"] = []any{testInstance, nil, testRevision}
	case "missing":
		record["features"] = []string{"runs.list.v1", "threads.list.v1", "run.sse.v2"}
	case "privileged":
		record["actions"] = []string{"approval.decide", "run.read"}
	case "bad":
		record["build"] = "other"
	case "upgraded":
		record["build"] = "0.1.33"
	case "readonly":
		record["writable"] = false
	case "revoked":
		record["actions"] = []string{"run.read"}
	case "csrf":
		record["csrf"] = strings.Repeat("e", 32)
	}
	return record
}

func panelStand(t *testing.T, route http.HandlerFunc) *stand {
	t.Helper()
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	t.Setenv("HTTP_PROXY", "http://127.0.0.1:1")
	s := &stand{dir: t.TempDir()}
	if err := os.Chmod(s.dir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(s.dir, "login.code"), []byte(oneTime+"\n"), 0600); err != nil {
		t.Fatal(err)
	}
	s.kind.Store("normal")
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.hits.Add(1)
		if r.Host != "127.0.0.1:"+fmt.Sprint(s.port) || r.Header.Get("Origin") != s.address ||
			r.Header.Get("X-Atrice-Web") != "1" || r.Header.Get("Authorization") != "" ||
			strings.Contains(r.URL.String(), oneTime) || strings.Contains(r.URL.String(), sid) {
			t.Error("unexpected target or credential")
		}
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Content-Type", "application/json")
		cookie, err := r.Cookie(fmt.Sprintf("atrice_panel_%d", s.port))
		if err != nil {
			if r.Header.Get("Cookie") != "" || r.Header.Get("X-CSRF-Token") != "" {
				t.Error("leaked previous session")
			}
			switch r.Method + " " + r.URL.Path {
			case "GET /ui/session":
				w.WriteHeader(401)
				fmt.Fprint(w, `{"code":"session_ended"}`)
				return
			case "POST /ui/login":
				raw, _ := io.ReadAll(r.Body)
				path := filepath.Join(s.dir, "login.code")
				current, err := os.ReadFile(path)
				if err != nil || string(raw) != `{"code":"`+strings.TrimSpace(string(current))+`"}` {
					t.Error("wrong login form")
				}
				if s.kind.Load() != "unrotated" {
					if err := os.WriteFile(path, []byte(fmt.Sprintf("%024d\n", s.hits.Load())), 0600); err != nil {
						t.Error(err)
					}
				}
				http.SetCookie(w, &http.Cookie{Name: fmt.Sprintf("atrice_panel_%d", s.port), Value: sid, Path: "/ui", HttpOnly: true, SameSite: http.SameSiteStrictMode})
				json.NewEncoder(w).Encode(s.profile())
				return
			}
			t.Error("request outside a session")
		} else if cookie.Value != sid || r.Header.Get("X-CSRF-Token") != csrf {
			t.Error("invalid session headers")
		}
		switch r.Method + " " + r.URL.Path {
		case "GET /ui/session":
			json.NewEncoder(w).Encode(s.profile())
		case "DELETE /ui/session":
			w.WriteHeader(204)
		default:
			if r.Method == "POST" {
				s.posts.Add(1)
				if len(r.Header.Get("Idempotency-Key")) != 32 || r.Header.Get("Content-Type") != "application/json" {
					t.Error("missing command headers")
				}
			}
			if route == nil {
				t.Errorf("unexpected request: %s %s", r.Method, r.URL.Path)
				w.WriteHeader(404)
				return
			}
			route(w, r)
		}
	}))
	t.Cleanup(server.Close)
	s.port = server.Listener.Addr().(*net.TCPAddr).Port
	s.address = "http://" + server.Listener.Addr().String()
	server.Start()
	return s
}

func (s *stand) connect(t *testing.T) *Client {
	t.Helper()
	c, err := Open(context.Background(), s.port, s.dir, Target{}, true)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(c.Close)
	if err := c.Confirm(context.Background()); err != nil {
		t.Fatal(err)
	}
	return c
}

func TestIdentitySettingsAndSessionScope(t *testing.T) {
	ctx := context.Background()
	s := panelStand(t, nil)
	c, err := Open(ctx, s.port, s.dir, Target{}, true)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = c.Threads(ctx, "", ""); err != ErrChanged {
		t.Fatalf("history before confirmation: %v", err)
	}
	if err = c.Confirm(ctx); err != nil {
		t.Fatal(err)
	}
	saved, err := Load()
	if err != nil || saved != c.Target() || saved.Instance != testInstance || saved.Epoch != 7 {
		t.Fatal("binding not saved")
	}
	base, _ := configDir()
	path := filepath.Join(base, "target.json")
	raw, _ := os.ReadFile(path)
	info, _ := os.Stat(path)
	if bytes.Contains(raw, []byte(oneTime)) || bytes.Contains(raw, []byte(csrf)) || bytes.Contains(raw, []byte(sid)) || info.Mode().Perm() != 0600 {
		t.Fatal("unexpected credentials or permissions")
	}
	if c.Can("future.start") || !c.Can("run.answer") {
		t.Fatal("capability escalation")
	}
	cmd, err := c.Message(threadID, "запрос")
	if err != nil {
		t.Fatal(err)
	}
	c.Close()
	candidate, err := Open(ctx, s.port, s.dir, saved, true)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = candidate.Threads(ctx, "", ""); err != ErrChanged {
		t.Fatal("rebinding gave access before confirmation")
	}
	candidate.Close()
	another, err := Open(ctx, s.port, s.dir, saved, false)
	if err != nil {
		t.Fatal(err)
	}
	defer another.Close()
	if _, err := another.Execute(ctx, cmd); err != ErrDenied {
		t.Fatal("intent crossed a session")
	}
	if _, err := Open(ctx, s.port+1, s.dir, saved, false); err != ErrChanged {
		t.Fatal("port change")
	}
	if err := replace(Target{}, saved); err != ErrChanged {
		t.Fatal("overwrote concurrent edit")
	}
	s.kind.Store("changed")
	if _, err := another.Threads(ctx, "", ""); err != ErrChanged {
		t.Fatal("history from a changed instance")
	}
	if _, err := Open(ctx, s.port, s.dir, saved, false); err != ErrChanged {
		t.Fatal("rebound silently")
	}
	if check, _ := Load(); check != saved {
		t.Fatal("saved target lost")
	}
	if err := Forget(saved); err != nil {
		t.Fatal(err)
	}
	if _, err := another.Threads(ctx, "", ""); err != ErrChanged {
		t.Fatal("stale session still works")
	}
}

func TestCheckTargetBeforeEveryCommand(t *testing.T) {
	s := panelStand(t, nil)
	c := s.connect(t)
	cmd, _ := c.Message(threadID, "selected")
	for _, change := range []string{"changed", "epoch", "revision", "null", "csrf", "missing", "privileged", "readonly", "revoked", "bad"} {
		t.Run(change, func(t *testing.T) {
			s.kind.Store(change)
			if _, err := c.Execute(context.Background(), cmd); err == nil {
				t.Fatal("changed profile accepted")
			}
		})
	}
	if s.posts.Load() != 0 {
		t.Fatal("posted to changed peer")
	}
}

func TestReadOnlyOrIncompatible(t *testing.T) {
	t.Run("unrotated", func(t *testing.T) {
		s := panelStand(t, nil)
		s.kind.Store("unrotated")
		if _, err := Open(context.Background(), s.port, s.dir, Target{}, true); err != ErrChanged {
			t.Fatal("server accepted a code outside the chosen directory")
		}
	})
	for _, kind := range []string{"missing", "privileged", "readonly", "bad", "null"} {
		t.Run(kind, func(t *testing.T) {
			s := panelStand(t, nil)
			s.kind.Store(kind)
			c, err := Open(context.Background(), s.port, s.dir, Target{}, true)
			if kind == "readonly" {
				if err != nil {
					t.Fatal(err)
				}
				defer c.Close()
				if c.Can("run.cancel") || !c.Can("run.read") {
					t.Fatal("wrong read-only profile")
				}
				return
			}
			if !errors.Is(err, ErrProtocol) {
				t.Fatal("accepted bad profile")
			}
		})
	}
}

func TestNoRedirectOrLoginToWrongService(t *testing.T) {
	var leaks atomic.Int32
	other := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { leaks.Add(1) }))
	defer other.Close()
	for _, status := range []int{200, 307, 401} {
		t.Run(fmt.Sprint(status), func(t *testing.T) {
			stand := panelStand(t, nil)
			service := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != "GET" || r.URL.Path != "/ui/session" || len(r.Cookies()) > 0 {
					leaks.Add(1)
				}
				w.Header().Set("Location", other.URL)
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Cache-Control", "no-store")
				w.WriteHeader(status)
				fmt.Fprint(w, `{"code":"wrong_service"}`)
			}))
			defer service.Close()
			port := service.Listener.Addr().(*net.TCPAddr).Port
			if _, err := Open(context.Background(), port, stand.dir, Target{}, true); err == nil {
				t.Fatal("wrong service accepted")
			}
		})
	}
	if leaks.Load() != 0 {
		t.Fatal("sent credentials or followed redirect")
	}
}

func TestCodeFileAndDirectoryChecks(t *testing.T) {
	for _, kind := range []string{"symbolic", "hard", "public", "public-directory", "directory-link", "oversized", "fifo", "invalid"} {
		t.Run(kind, func(t *testing.T) {
			s := panelStand(t, nil)
			file := filepath.Join(s.dir, "login.code")
			check := func(err error) {
				if err != nil {
					t.Fatal(err)
				}
			}
			switch kind {
			case "symbolic":
				check(os.Rename(file, file+".old"))
				check(os.Symlink(file+".old", file))
			case "hard":
				check(os.Link(file, file+".copy"))
			case "public":
				check(os.Chmod(file, 0644))
			case "public-directory":
				check(os.Chmod(s.dir, 0755))
			case "directory-link":
				link := filepath.Join(t.TempDir(), "dir")
				check(os.Symlink(s.dir, link))
				s.dir = link
			case "oversized":
				check(os.WriteFile(file, []byte(oneTime+"\nX"), 0600))
			case "fifo":
				check(os.Remove(file))
				check(syscall.Mkfifo(file, 0600))
			case "invalid":
				check(os.WriteFile(file, []byte("!"+oneTime[1:]), 0600))
			}
			if _, err := Open(context.Background(), s.port, s.dir, Target{}, true); err != ErrFiles || s.hits.Load() > 1 {
				t.Fatal("unsafe file accepted", err)
			}
		})
	}
}
