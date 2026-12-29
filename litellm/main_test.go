package main

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"regexp"
	"strings"
	"sync"
	"testing"
)

func TestNewUUIDv4(t *testing.T) {
	re := regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)
	a := newUUIDv4()
	b := newUUIDv4()
	if !re.MatchString(a) {
		t.Fatalf("invalid UUIDv4 format: %q", a)
	}
	if a == b {
		t.Fatalf("expected unique UUIDs, got duplicate %q", a)
	}
}

func TestExtractSessionID(t *testing.T) {
	h := http.Header{}
	h.Set("CommandCode-Session-Id", "conv-123")
	if got := extractSessionID(h); got != "conv-123" {
		t.Fatalf("got %q, want conv-123", got)
	}

	h2 := http.Header{}
	h2.Set("X-Session-Id", "fallback-456")
	if got := extractSessionID(h2); got != "fallback-456" {
		t.Fatalf("got %q, want fallback-456", got)
	}

	for _, bad := range []string{"", "null", "undefined", "bad\nnewline", strings.Repeat("a", 257)} {
		hb := http.Header{}
		hb.Set("CommandCode-Session-Id", bad)
		if got := extractSessionID(hb); got != "" {
			t.Fatalf("expected empty for invalid session ID %q, got %q", bad, got)
		}
	}
}

func TestCommandCodeSessionIDForwardingAndFallback(t *testing.T) {
	var mu sync.Mutex
	var seenHeaders []string
	var failFirst bool

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		seenHeaders = append(seenHeaders, r.Header.Get("CommandCode-Session-Id"))
		shouldFail := failFirst
		failFirst = false
		mu.Unlock()

		if shouldFail {
			w.WriteHeader(http.StatusBadGateway)
			_, _ = w.Write([]byte(`{"error":{"message":"transient"}}`))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"ok"}}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`))
	}))
	defer upstream.Close()

	makeProxy := func(apiBase string) *Proxy {
		return &Proxy{
			masterKey: "test-key",
			deployments: map[string][]*Deployment{
				"test-model": {
					{
						Alias:         "test-model",
						UpstreamModel: "deepseek-v4.1-flash",
						APIBase:       apiBase,
						APIKey:        "up-key",
						MaxTokens:     100,
					},
				},
			},
			orderedModels: []string{"test-model"},
			client:        upstream.Client(),
			numRetries:    1,
			usage:         newUsageStore(""),
		}
	}

	// 1. Client-supplied CommandCode-Session-Id is forwarded verbatim
	p := makeProxy(upstream.URL + "/commandcode")
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(`{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Authorization", "Bearer test-key")
	req.Header.Set("CommandCode-Session-Id", "my-stable-session")
	rec := httptest.NewRecorder()
	p.handleChatCompletions(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", rec.Code, rec.Body.String())
	}
	if len(seenHeaders) != 1 || seenHeaders[0] != "my-stable-session" {
		t.Fatalf("expected forwarded session ID, got %v", seenHeaders)
	}

	// 2. Missing header on CommandCode upstream auto-generates a UUID and reuses it across retries
	seenHeaders = nil
	failFirst = true
	req2 := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(`{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`))
	req2.Header.Set("Authorization", "Bearer test-key")
	rec2 := httptest.NewRecorder()
	p.handleChatCompletions(rec2, req2)
	if rec2.Code != http.StatusOK {
		t.Fatalf("expected 200 after retry, got %d: %s", rec2.Code, rec2.Body.String())
	}
	if len(seenHeaders) != 2 || seenHeaders[0] == "" || seenHeaders[0] != seenHeaders[1] {
		t.Fatalf("expected identical auto-generated session ID across retries, got %v", seenHeaders)
	}

	// 3. Non-CommandCode upstream does not get an unsolicited CommandCode-Session-Id
	seenHeaders = nil
	pOther := makeProxy(upstream.URL + "/openai")
	req3 := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(`{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`))
	req3.Header.Set("Authorization", "Bearer test-key")
	rec3 := httptest.NewRecorder()
	pOther.handleChatCompletions(rec3, req3)
	if rec3.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d", rec3.Code)
	}
	if len(seenHeaders) != 1 || seenHeaders[0] != "" {
		t.Fatalf("expected empty CommandCode-Session-Id for non-CommandCode upstream, got %v", seenHeaders)
	}
}
