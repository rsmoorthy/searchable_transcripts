package main

import (
	"bytes"
	"crypto/rand"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"gopkg.in/yaml.v3"
)

// Config matches LiteLLM-style config.yaml with optional hard daily/monthly token caps.
type Config struct {
	ModelList       []ModelEntry    `yaml:"model_list"`
	RouterSettings  RouterSettings  `yaml:"router_settings"`
	LitellmSettings LitellmSettings `yaml:"litellm_settings"`
	GeneralSettings GeneralSettings `yaml:"general_settings"`
}

type ModelEntry struct {
	ModelName     string        `yaml:"model_name"`
	LitellmParams LitellmParams `yaml:"litellm_params"`
}

type LitellmParams struct {
	Model             string `yaml:"model"`
	APIBase           string `yaml:"api_base"`
	APIKey            string `yaml:"api_key"`
	MaxTokens         int    `yaml:"max_tokens"`
	TPM               int    `yaml:"tpm"`
	RPM               int    `yaml:"rpm"`
	DailyTokenLimit   int64  `yaml:"daily_token_limit"`
	MonthlyTokenLimit int64  `yaml:"monthly_token_limit"`
}

type RouterSettings struct {
	NumRetries int `yaml:"num_retries"`
	Timeout    int `yaml:"timeout"`
}

type LitellmSettings struct {
	RequestTimeout    int   `yaml:"request_timeout"`
	DailyTokenLimit   int64 `yaml:"daily_token_limit"`
	MonthlyTokenLimit int64 `yaml:"monthly_token_limit"`
}

type GeneralSettings struct {
	MasterKey string `yaml:"master_key"`
}

type tokenEvent struct {
	ts     time.Time
	tokens int
}

type Deployment struct {
	Alias             string
	UpstreamModel     string
	APIBase           string
	APIKey            string
	MaxTokens         int
	RPM               int
	TPM               int
	DailyTokenLimit   int64
	MonthlyTokenLimit int64

	mu       sync.Mutex
	reqTimes []time.Time
	tokEvs   []tokenEvent
}

type UsageStore struct {
	mu           sync.Mutex
	path         string
	DailyTokens  map[string]int64 `json:"daily_tokens"`   // key: YYYY-MM-DD
	MonthlyToken map[string]int64 `json:"monthly_tokens"` // key: YYYY-MM
	ByModel      map[string]int64 `json:"by_model"`
}

func newUsageStore(path string) *UsageStore {
	u := &UsageStore{
		path:         path,
		DailyTokens:  make(map[string]int64),
		MonthlyToken: make(map[string]int64),
		ByModel:      make(map[string]int64),
	}
	if data, err := os.ReadFile(path); err == nil {
		_ = json.Unmarshal(data, u)
	}
	return u
}

func (u *UsageStore) checkLimits(dailyCap, monthlyCap int64) error {
	u.mu.Lock()
	defer u.mu.Unlock()
	now := time.Now().UTC()
	dayKey := now.Format("2006-01-02")
	monKey := now.Format("2006-01")
	if dailyCap > 0 && u.DailyTokens[dayKey] >= dailyCap {
		return fmt.Errorf("daily token limit reached (%d / %d)", u.DailyTokens[dayKey], dailyCap)
	}
	if monthlyCap > 0 && u.MonthlyToken[monKey] >= monthlyCap {
		return fmt.Errorf("monthly token limit reached (%d / %d)", u.MonthlyToken[monKey], monthlyCap)
	}
	return nil
}

func (u *UsageStore) record(model string, tokens int64) {
	if tokens <= 0 {
		return
	}
	u.mu.Lock()
	defer u.mu.Unlock()
	now := time.Now().UTC()
	u.DailyTokens[now.Format("2006-01-02")] += tokens
	u.MonthlyToken[now.Format("2006-01")] += tokens
	u.ByModel[model] += tokens

	if u.path != "" {
		_ = os.MkdirAll(filepath.Dir(u.path), 0o755)
		if data, err := json.MarshalIndent(u, "", "  "); err == nil {
			tmp := u.path + ".tmp"
			if os.WriteFile(tmp, data, 0o600) == nil {
				_ = os.Rename(tmp, u.path)
			}
		}
	}
}

func (u *UsageStore) snapshot() map[string]any {
	u.mu.Lock()
	defer u.mu.Unlock()
	now := time.Now().UTC()
	dayKey := now.Format("2006-01-02")
	monKey := now.Format("2006-01")
	byModelCopy := make(map[string]int64, len(u.ByModel))
	for k, v := range u.ByModel {
		byModelCopy[k] = v
	}
	return map[string]any{
		"date_utc":       dayKey,
		"today_tokens":   u.DailyTokens[dayKey],
		"month_utc":      monKey,
		"month_tokens":   u.MonthlyToken[monKey],
		"total_by_model": byModelCopy,
	}
}

func (d *Deployment) checkAndReserveRPMTPM(estTokens int) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	now := time.Now()
	cutoff := now.Add(-time.Minute)

	// Prune old request timestamps
	keptReqs := d.reqTimes[:0]
	for _, t := range d.reqTimes {
		if t.After(cutoff) {
			keptReqs = append(keptReqs, t)
		}
	}
	d.reqTimes = keptReqs

	if d.RPM > 0 && len(d.reqTimes) >= d.RPM {
		return fmt.Errorf("RPM limit exceeded (%d/%d per min)", len(d.reqTimes), d.RPM)
	}

	// Prune old token events
	keptToks := d.tokEvs[:0]
	usedTokens := 0
	for _, ev := range d.tokEvs {
		if ev.ts.After(cutoff) {
			keptToks = append(keptToks, ev)
			usedTokens += ev.tokens
		}
	}
	d.tokEvs = keptToks

	if d.TPM > 0 && usedTokens+estTokens > d.TPM {
		return fmt.Errorf("TPM limit exceeded (%d+%d > %d per min)", usedTokens, estTokens, d.TPM)
	}

	d.reqTimes = append(d.reqTimes, now)
	return nil
}

func (d *Deployment) addTokens(tokens int) {
	if tokens <= 0 {
		return
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	d.tokEvs = append(d.tokEvs, tokenEvent{ts: time.Now(), tokens: tokens})
}

func resolveEnvVal(raw string) string {
	raw = strings.TrimSpace(raw)
	if strings.HasPrefix(raw, "os.environ/") {
		return strings.TrimSpace(os.Getenv(strings.TrimPrefix(raw, "os.environ/")))
	}
	return raw
}

type Proxy struct {
	masterKey         string
	deployments       map[string][]*Deployment
	orderedModels     []string
	rrCounter         atomic.Uint64
	client            *http.Client
	numRetries        int
	globalDailyCap    int64
	globalMonthlyCap  int64
	usage             *UsageStore
}

func loadProxy(configPath, usagePath string) (*Proxy, error) {
	data, err := os.ReadFile(configPath)
	if err != nil {
		return nil, err
	}
	var cfg Config
	if err := yaml.Unmarshal(data, &cfg); err != nil {
		return nil, err
	}

	timeoutSec := cfg.RouterSettings.Timeout
	if timeoutSec <= 0 {
		timeoutSec = cfg.LitellmSettings.RequestTimeout
	}
	if timeoutSec <= 0 {
		timeoutSec = 90
	}
	retries := cfg.RouterSettings.NumRetries
	if retries < 0 {
		retries = 0
	}

	p := &Proxy{
		masterKey:        resolveEnvVal(cfg.GeneralSettings.MasterKey),
		deployments:      make(map[string][]*Deployment),
		client:           &http.Client{Timeout: time.Duration(timeoutSec) * time.Second},
		numRetries:       retries,
		globalDailyCap:   cfg.LitellmSettings.DailyTokenLimit,
		globalMonthlyCap: cfg.LitellmSettings.MonthlyTokenLimit,
		usage:            newUsageStore(usagePath),
	}

	seen := make(map[string]bool)
	for _, entry := range cfg.ModelList {
		alias := strings.TrimSpace(entry.ModelName)
		apiBase := strings.TrimRight(resolveEnvVal(entry.LitellmParams.APIBase), "/")
		apiKey := resolveEnvVal(entry.LitellmParams.APIKey)
		upstreamModel := strings.TrimPrefix(strings.TrimSpace(entry.LitellmParams.Model), "openai/")

		if alias == "" || apiBase == "" || upstreamModel == "" {
			log.Printf("Skipping incomplete model entry: %q", alias)
			continue
		}
		if apiKey == "" || strings.HasPrefix(apiKey, "replace-with-") {
			log.Printf("Skipping model %q (%s): API key not configured", alias, apiBase)
			continue
		}

		dep := &Deployment{
			Alias:             alias,
			UpstreamModel:     upstreamModel,
			APIBase:           apiBase,
			APIKey:            apiKey,
			MaxTokens:         entry.LitellmParams.MaxTokens,
			RPM:               entry.LitellmParams.RPM,
			TPM:               entry.LitellmParams.TPM,
			DailyTokenLimit:   entry.LitellmParams.DailyTokenLimit,
			MonthlyTokenLimit: entry.LitellmParams.MonthlyTokenLimit,
		}
		p.deployments[alias] = append(p.deployments[alias], dep)
		if !seen[alias] {
			seen[alias] = true
			p.orderedModels = append(p.orderedModels, alias)
		}
	}

	if len(p.deployments) == 0 {
		return nil, errors.New("no active model deployments configured in config.yaml")
	}
	return p, nil
}

func writeJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

func writeOpenAIError(w http.ResponseWriter, status int, msg, errType string) {
	writeJSON(w, status, map[string]any{
		"error": map[string]any{
			"message": msg,
			"type":    errType,
		},
	})
}

func (p *Proxy) authenticate(r *http.Request) bool {
	if p.masterKey == "" {
		return true
	}
	auth := r.Header.Get("Authorization")
	if !strings.HasPrefix(auth, "Bearer ") {
		return false
	}
	token := strings.TrimSpace(strings.TrimPrefix(auth, "Bearer "))
	return subtle.ConstantTimeCompare([]byte(token), []byte(p.masterKey)) == 1
}

func (p *Proxy) handleHealth(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{
		"status": "ok",
		"models": p.orderedModels,
	})
}

func (p *Proxy) handleUsage(w http.ResponseWriter, r *http.Request) {
	if !p.authenticate(r) {
		writeOpenAIError(w, http.StatusUnauthorized, "Invalid API key", "authentication_error")
		return
	}
	snap := p.usage.snapshot()
	snap["global_daily_token_limit"] = p.globalDailyCap
	snap["global_monthly_token_limit"] = p.globalMonthlyCap
	snap["allowed_models"] = p.orderedModels
	writeJSON(w, http.StatusOK, snap)
}

func (p *Proxy) handleModels(w http.ResponseWriter, r *http.Request) {
	if !p.authenticate(r) {
		writeOpenAIError(w, http.StatusUnauthorized, "Invalid API key", "authentication_error")
		return
	}
	now := time.Now().Unix()
	list := make([]map[string]any, 0, len(p.orderedModels))
	for _, m := range p.orderedModels {
		list = append(list, map[string]any{
			"id":       m,
			"object":   "model",
			"created":  now,
			"owned_by": "llm-proxy",
		})
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"object": "list",
		"data":   list,
	})
}

func clampIntField(body map[string]any, key string, limit int, setDefault bool) {
	if limit <= 0 {
		return
	}
	raw, exists := body[key]
	if !exists {
		if setDefault {
			body[key] = limit
		}
		return
	}
	if f, ok := raw.(float64); ok && int(f) > limit {
		body[key] = limit
	}
}

func newUUIDv4() string {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return fmt.Sprintf("session-%d", time.Now().UnixNano())
	}
	b[6] = (b[6] & 0x0f) | 0x40 // Version 4
	b[8] = (b[8] & 0x3f) | 0x80 // Variant 10
	return fmt.Sprintf("%08x-%04x-%04x-%04x-%012x", b[0:4], b[4:6], b[6:8], b[8:10], b[10:16])
}

func isValidSessionID(s string) bool {
	if len(s) == 0 || len(s) > 256 {
		return false
	}
	low := strings.ToLower(s)
	if low == "null" || low == "undefined" {
		return false
	}
	for i := 0; i < len(s); i++ {
		if s[i] < 0x20 || s[i] > 0x7e {
			return false
		}
	}
	return true
}

func extractSessionID(h http.Header) string {
	candidates := []string{
		"CommandCode-Session-Id",
		"X-Session-Id",
		"Session-Id",
		"X-Claude-Code-Session-Id",
		"Agent-Session-Id",
	}
	for _, name := range candidates {
		if val := strings.TrimSpace(h.Get(name)); isValidSessionID(val) {
			return val
		}
	}
	return ""
}

func (p *Proxy) handleChatCompletions(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeOpenAIError(w, http.StatusMethodNotAllowed, "POST required", "invalid_request_error")
		return
	}
	if !p.authenticate(r) {
		writeOpenAIError(w, http.StatusUnauthorized, "Invalid API key", "authentication_error")
		return
	}

	rawBytes, err := io.ReadAll(io.LimitReader(r.Body, 4<<20)) // 4 MiB max request body
	if err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "Failed reading request body", "invalid_request_error")
		return
	}
	var payload map[string]any
	if err := json.Unmarshal(rawBytes, &payload); err != nil {
		writeOpenAIError(w, http.StatusBadRequest, "Invalid JSON payload", "invalid_request_error")
		return
	}

	modelName, _ := payload["model"].(string)
	deps := p.deployments[modelName]
	if len(deps) == 0 {
		writeOpenAIError(
			w,
			http.StatusForbidden,
			fmt.Sprintf("Model %q is not in the proxy allowlist. Allowed: %v", modelName, p.orderedModels),
			"permission_error",
		)
		return
	}

	// Check global daily/monthly token limits
	if err := p.usage.checkLimits(p.globalDailyCap, p.globalMonthlyCap); err != nil {
		writeOpenAIError(w, http.StatusTooManyRequests, err.Error(), "rate_limit_error")
		return
	}

	// Rough prompt token estimate (~4 chars per token) for pre-flight TPM check
	estPromptTokens := len(rawBytes) / 4
	isStream, _ := payload["stream"].(bool)

	startIdx := int(p.rrCounter.Add(1)-1) % len(deps)
	maxAttempts := len(deps)
	if p.numRetries+1 > maxAttempts {
		maxAttempts = p.numRetries + 1
	}

	var lastErr string
	lastStatus := http.StatusBadGateway
	clientSessionID := extractSessionID(r.Header)
	generatedSessionID := ""

	for attempt := 0; attempt < maxAttempts; attempt++ {
		dep := deps[(startIdx+attempt)%len(deps)]

		if err := p.usage.checkLimits(dep.DailyTokenLimit, dep.MonthlyTokenLimit); err != nil {
			writeOpenAIError(w, http.StatusTooManyRequests, err.Error(), "rate_limit_error")
			return
		}
		if err := dep.checkAndReserveRPMTPM(estPromptTokens); err != nil {
			lastErr = err.Error()
			lastStatus = http.StatusTooManyRequests
			continue
		}

		// Clone top-level map so retries against another deployment stay clean
		reqBody := make(map[string]any, len(payload))
		for k, v := range payload {
			reqBody[k] = v
		}
		reqBody["model"] = dep.UpstreamModel
		clampIntField(reqBody, "max_tokens", dep.MaxTokens, true)
		clampIntField(reqBody, "max_completion_tokens", dep.MaxTokens, false)

		encoded, err := json.Marshal(reqBody)
		if err != nil {
			writeOpenAIError(w, http.StatusInternalServerError, "Failed encoding upstream payload", "server_error")
			return
		}

		upstreamURL := dep.APIBase + "/chat/completions"
		upReq, err := http.NewRequestWithContext(r.Context(), http.MethodPost, upstreamURL, bytes.NewReader(encoded))
		if err != nil {
			lastErr = err.Error()
			continue
		}
		upReq.Header.Set("Content-Type", "application/json")
		upReq.Header.Set("Authorization", "Bearer "+dep.APIKey)
		if clientSessionID != "" {
			upReq.Header.Set("CommandCode-Session-Id", clientSessionID)
		} else if strings.Contains(strings.ToLower(dep.APIBase), "commandcode") {
			if generatedSessionID == "" {
				generatedSessionID = newUUIDv4()
			}
			upReq.Header.Set("CommandCode-Session-Id", generatedSessionID)
		}

		upResp, err := p.client.Do(upReq)
		if err != nil {
			lastErr = err.Error()
			lastStatus = http.StatusBadGateway
			log.Printf("Upstream error [%s -> %s]: %v", modelName, dep.UpstreamModel, err)
			continue
		}

		if upResp.StatusCode >= 500 {
			errBody, _ := io.ReadAll(io.LimitReader(upResp.Body, 4096))
			upResp.Body.Close()
			lastStatus = upResp.StatusCode
			lastErr = string(errBody)
			log.Printf("Upstream %d [%s -> %s]: %s", upResp.StatusCode, modelName, dep.UpstreamModel, lastErr)
			continue
		}

		// Handle streaming SSE response directly
		if isStream && upResp.StatusCode == http.StatusOK {
			defer upResp.Body.Close()
			if ct := upResp.Header.Get("Content-Type"); ct != "" {
				w.Header().Set("Content-Type", ct)
			} else {
				w.Header().Set("Content-Type", "text/event-stream")
			}
			w.WriteHeader(upResp.StatusCode)
			flusher, _ := w.(http.Flusher)
			buf := make([]byte, 8192)
			var streamedBytes int64
			for {
				n, readErr := upResp.Body.Read(buf)
				if n > 0 {
					streamedBytes += int64(n)
					_, _ = w.Write(buf[:n])
					if flusher != nil {
						flusher.Flush()
					}
				}
				if readErr != nil {
					break
				}
			}
			approxTotal := int64(estPromptTokens) + streamedBytes/4
			dep.addTokens(int(approxTotal))
			p.usage.record(modelName, approxTotal)
			return
		}

		// Standard JSON response: inspect usage tokens and relay verbatim
		respBytes, readErr := io.ReadAll(upResp.Body)
		upResp.Body.Close()
		if readErr != nil {
			lastErr = readErr.Error()
			continue
		}

		if upResp.StatusCode == http.StatusOK {
			var parsed struct {
				Usage struct {
					PromptTokens     int `json:"prompt_tokens"`
					CompletionTokens int `json:"completion_tokens"`
					TotalTokens      int `json:"total_tokens"`
				} `json:"usage"`
			}
			if json.Unmarshal(respBytes, &parsed) == nil {
				total := parsed.Usage.TotalTokens
				if total <= 0 {
					total = parsed.Usage.PromptTokens + parsed.Usage.CompletionTokens
				}
				if total <= 0 {
					total = estPromptTokens + len(respBytes)/4
				}
				dep.addTokens(total)
				p.usage.record(modelName, int64(total))
				log.Printf("OK model=%s upstream=%s tokens=%d", modelName, dep.UpstreamModel, total)
			}
		}

		if ct := upResp.Header.Get("Content-Type"); ct != "" {
			w.Header().Set("Content-Type", ct)
		} else {
			w.Header().Set("Content-Type", "application/json")
		}
		w.WriteHeader(upResp.StatusCode)
		_, _ = w.Write(respBytes)
		return
	}

	writeOpenAIError(w, lastStatus, "Upstream request failed: "+lastErr, "upstream_error")
}

func main() {
	configPath := os.Getenv("PROXY_CONFIG")
	if configPath == "" {
		configPath = "/app/config.yaml"
	}
	usagePath := os.Getenv("PROXY_USAGE_FILE")
	if usagePath == "" {
		usagePath = "/data/usage.json"
	}
	port := os.Getenv("PROXY_PORT")
	if port == "" {
		port = "4000"
	}

	proxy, err := loadProxy(configPath, usagePath)
	if err != nil {
		log.Fatalf("Failed initializing LLM proxy: %v", err)
	}

	mux := http.NewServeMux()
	mux.HandleFunc("/health", proxy.handleHealth)
	mux.HandleFunc("/usage", proxy.handleUsage)
	mux.HandleFunc("/v1/models", proxy.handleModels)
	mux.HandleFunc("/v1/chat/completions", proxy.handleChatCompletions)

	addr := ":" + port
	log.Printf("Go LLM proxy listening on %s | models=%v | daily_cap=%d | monthly_cap=%d",
		addr, proxy.orderedModels, proxy.globalDailyCap, proxy.globalMonthlyCap)
	if err := http.ListenAndServe(addr, mux); err != nil {
		log.Fatalf("Server stopped: %v", err)
	}
}
