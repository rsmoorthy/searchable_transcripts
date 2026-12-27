# MaunaYogam Searchable Transcripts

A Dockerized searchable Web UI for transcribed sessions synced from Google Drive, with click-to-timestamp audio/video streaming, multilingual (English / Sanskrit / Hindi / Tamil) synonym search, Google Sign-In RBAC, community tagging, and a Human ↔ LLM classification loop via LiteLLM.

All three containers (`mt-app`, `meili`, and `litellm`) are wired into a single Compose-managed Docker bridge network via `include: [./litellm/docker-compose.yml]` and communicate internally at `http://meili:7700` and `http://litellm:4000/v1` with no internal ports exposed on the host.

## Documentation
- [Architecture & Decisions](docs/architecture.md)
- [Google Drive Service Account Setup](docs/google-drive-setup.md)
- [Google Sign-In (OAuth 2.0) Setup](docs/google-auth-setup.md)
- [Standalone LiteLLM Proxy Setup](litellm/README.md)

## Quick Start (Docker Compose)

1. Place your Google Drive service account key at `secrets/gdrive-service-account.json` (see [docs/google-drive-setup.md](docs/google-drive-setup.md)).
2. Copy `.env.example` to `.env` and fill in:
   - `SESSION_SECRET` & `MEILI_MASTER_KEY`
   - `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, and `BOOTSTRAP_ADMIN_EMAILS` (see [docs/google-auth-setup.md](docs/google-auth-setup.md))
   - `LITELLM_API_KEY` (matching `litellm/.env`)
3. Copy `litellm/.env.example` to `litellm/.env` and add your CommandCode.ai / OpenCode.ai API keys & `LITELLM_MASTER_KEY`.
4. Start all 3 containers (`mt-app`, `meili`, `litellm`) on the Compose-managed network in one command:
   ```bash
   docker compose up -d --build
   ```
   *(To run without `litellm` while setting up keys, use `docker compose up -d --build app meili`.)*
5. Open `http://localhost:8000`, sign in with your Bootstrap Admin Google account, go to **Admin**, and click **Sync New / Updated from Google Drive**.

## Local Development (Without Docker)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
# Optional CLI sync:
.venv/bin/python scripts/sync_now.py
# Run dev server:
.venv/bin/uvicorn app.main:app --reload --port 8000
```
