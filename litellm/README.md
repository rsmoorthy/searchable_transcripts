# Generic Lightweight Go LLM Proxy

A minimal, reusable **Go** OpenAI-compatible LLM proxy (~10–15 MiB RAM idle vs. ~800 MiB for Python LiteLLM) that exposes a restricted model allowlist with `max_tokens`, RPM/TPM rate limits, and persistent daily/monthly token caps across **CommandCode.ai** and **OpenCode.ai**.

It uses the same `config.yaml` and `.env` layout and speaks standard OpenAI endpoints (`/v1/models`, `/v1/chat/completions`, plus `/health` and `/usage`) at `http://litellm:4000/v1` on the Compose network without exposing any host ports.

---

## Setup

1. Copy the example environment file and add your keys:
   ```bash
   cd litellm
   cp .env.example .env
   ```
2. Configure allowed models and limits in `config.yaml`:
   - `max_tokens`: clamps every request's output tokens.
   - `rpm` / `tpm`: sliding 1-minute request & token limits per deployment.
   - `daily_token_limit` / `monthly_token_limit`: persistent token caps stored in `/data/usage.json`.
   - Multiple entries with the same `model_name` automatically round-robin with failover.
3. Build & start via the root project (`docker compose up -d --build`) or standalone inside `litellm/`.

## Checking Usage & Health (from inside the Docker network)

```bash
docker exec mt-app python3 -c "import urllib.request; print(urllib.request.urlopen('http://litellm:4000/health').read().decode())"
```
