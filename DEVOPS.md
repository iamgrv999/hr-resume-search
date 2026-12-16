# Resume Search: server requirements for DevOps

This note covers what the server needs. The step-by-step commands are in [DEPLOY.md](DEPLOY.md).

- **Repository:** `https://github.com/positivemantra/Resume-prototype`
- **Branch to deploy:** `gemini-llm`. It adds Google Gemini as the AI, with the local model as an optional fallback.
- **Contact for the API key, the CV data package and questions:** Gourav

## 1. What runs

Docker Compose starts two containers from one image (`resume-search:latest`, built from the `Dockerfile`):

| Service | Port | What it is |
|---|---|---|
| `api` | 8001 | FastAPI backend: sign-in, CV upload and processing queue, search, CV files and PDFs |
| `ui` | 8501 | Streamlit screen used by HR (browser) |
| `ollama` | (internal 11434) | Optional local AI, **off by default**. Starts only with `--profile ollama` |

The UI talks to the API inside Docker (`http://api:8001`). The user's **browser** also calls the API directly to open
CV files. That is why port 8001, or a proxied path to it, must be reachable from users' machines.

## 2. Server sizing

| | Minimum | Recommended |
|---|---|---|
| OS | Linux x86_64 (Ubuntu 22.04/24.04 or similar) | |
| CPU | 2 vCPU | 4 vCPU |
| RAM | 4 GB | 8 GB (+4 GB if the local `ollama` model is used) |
| Disk | 15 GB free | 25 GB (image ~5 GB, data grows ~1–2 MB per CV) |
| GPU | Not needed | |
| Software | Docker Engine 24+ and Docker Compose v2 (`docker compose`) | |

## 3. Network

| Direction | What | When |
|---|---|---|
| Inbound | TCP **8501** (HR screen) | Always. Restrict to office network / VPN / office IPs |
| Inbound | TCP **8001** (API, CV links) | Always, unless it is proxied behind 80/443 (see §6) |
| Outbound | HTTPS 443 to `generativelanguage.googleapis.com` | At runtime (Google Gemini API) |
| Outbound | Internet (PyPI, `download.pytorch.org`, Hugging Face, Debian mirrors, Docker Hub) | While building the image only |

Every API call needs a signed-in token or a signed, time-limited CV link. Even so, this is a prototype holding
personal data (CVs), so keep it off the public internet if possible.

## 4. Configuration (`.env` next to `docker-compose.yml`)

Create the file with `chmod 600` permissions. **Never commit it to Git.** Values in bold are required.

| Variable | Example / default | Purpose |
|---|---|---|
| **`BACKEND_PUBLIC_URL`** | `http://<server-ip>:8001` or `https://resume.pmc.local` | Address users' browsers use to reach the API (CV "Open" buttons). Must not be `localhost` on a server |
| **`GEMINI_API_KEY`** | *(from Gourav)* | Google Gemini API key. Treat as a secret |
| `LLM_PROVIDER` | `gemini` | `gemini` (default when a key is set) or `ollama` |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Gemini model name |
| `LLM_MASK_PERSONAL` | `1` | `1` = remove email, phone, address, date of birth and ID numbers from CV text before sending it to Gemini. Keep `1` |
| `LLM_FALLBACK` | *(empty)* | `ollama` = use the local model when Gemini fails (needs the `ollama` profile). Empty = rule-based fallback only |
| `DEFAULT_USERS` | `gourav:admin,admin:admin` | Users created on start if missing (`user:role`, comma separated). Others are added in the Users tab |
| **`GOURAV_PASSWORD`** | *(long password, 8+ characters)* | Password for `gourav`. Applied on **every** start: change it here and restart to reset it |
| **`ADMIN_PASSWORD`** | *(long password, 8+ characters)* | Password for `admin`, same rule. If a password is empty, a new user gets a random one written to `/data/initial-admin-password.txt` inside the volume |
| **`AUTH_SECRET`** | output of `openssl rand -hex 32` | Signs sign-in tokens and CV links. If you change it, everyone has to sign in again |
| `SESSION_HOURS` | `12` | Hours before users must sign in again |
| `IDLE_MINUTES` | `30` | Sign out after this many minutes without activity |
| `OLLAMA_MODEL` | `qwen2.5:3b-instruct` | Only with the `ollama` profile |
| `OLLAMA_TIMEOUT` / `QUERY_LLM_TIMEOUT` | `900` / `120` | Seconds; only matter for the local model |

Example:

```bash
cat > .env <<EOF
BACKEND_PUBLIC_URL=http://<server-ip-or-name>:8001
GEMINI_API_KEY=<key from Gourav>
LLM_PROVIDER=gemini
GEMINI_MODEL=gemini-3.5-flash-lite
LLM_MASK_PERSONAL=1
DEFAULT_USERS=gourav:admin,admin:admin
GOURAV_PASSWORD=<long password>
ADMIN_PASSWORD=<long password>
AUTH_SECRET=$(openssl rand -hex 32)
EOF
chmod 600 .env
```

`docker-compose.yml` already sets the internal values: `DATA_DIR=/data`, `BACKEND_BASE_URL=http://api:8001`,
`OLLAMA_HOST=http://ollama:11434` and `START_WORKER=1`. Do not set these in `.env`.

## 5. Deploy and update

```bash
git clone -b gemini-llm https://github.com/positivemantra/Resume-prototype.git resume-search
cd resume-search
# create .env as above
docker compose up -d --build        # first build ~10 min
docker compose ps                   # api must show "healthy"
```

- Health check: `GET http://<server>:8001/health` → `{"status":"ok"}`. Compose also uses this endpoint for the container healthcheck.
- HR screen: `http://<server>:8501`. After signing in, an admin sees "AI ready: gemini gemini-3.5-flash-lite" under **Upload CVs → System**.
- To update: `git pull && docker compose up -d --build`. Data is kept.

## 6. Reverse proxy / HTTPS (recommended)

If nginx (or another proxy) serves the app on 80/443:

- Proxy `/` to `127.0.0.1:8501` **with WebSocket upgrade** (Streamlit needs it), `proxy_read_timeout 300`.
- Proxy `/api/` to `127.0.0.1:8001`.
- Set `client_max_body_size 50m` (CV uploads).
- Set `BACKEND_PUBLIC_URL=https://<host>` (no port) and close 8001/8501 on the firewall.

DEPLOY.md has the exact nginx blocks.

## 7. Data, backup and secrets

- All application data is in the Docker volume **`resume-search_resume-data`**, mounted at `/data`. It holds the SQLite
  database, the Chroma search index, uploaded CV files and generated PDFs. It survives rebuilds and restarts.
- The volume holds **personal data (CVs)**. Back it up daily and keep backups access-controlled:
  `docker run --rm -v resume-search_resume-data:/data -v "$PWD":/out alpine tar -czf /out/backup-$(date +%F).tgz -C /data .`
- Restore: stop `api` and `ui`, extract the archive into the volume, then start them again (DEPLOY.md §4A).
- The initial CV data package (`resume-data.tgz`) comes from Gourav through a private channel. It is not in Git.
  Delete it from the server after loading.
- Secrets: `GEMINI_API_KEY`, `ADMIN_PASSWORD` and `AUTH_SECRET` live only in `.env` and are never logged. Rotate the
  Gemini key in Google AI Studio if it is exposed.

## 8. Monitoring and operations

| Task | Command |
|---|---|
| Container status | `docker compose ps` |
| Logs | `docker compose logs -f api` / `docker compose logs -f ui` |
| App status (queue, counts, AI) | `docker compose exec api python -m backend.cli status` |
| Restart | `docker compose restart` |
| Add a user | Users tab in the screen, or `docker compose exec api python -m backend.cli user <name> --role hr --name "<Full Name>"` |
| Reset `gourav` / `admin` password | Edit `GOURAV_PASSWORD` / `ADMIN_PASSWORD` in `.env`, then `docker compose up -d` (a plain `restart` does not re-read `.env`) |
| Read a generated first password | `docker compose exec api cat /data/initial-admin-password.txt` |

Things to alert on: `api` not healthy, disk usage above 80%, and repeated "Gemini" errors in the `api` logs
(a wrong or expired key, or blocked outbound HTTPS).

## 9. Costs and external services

- **Google Gemini API:** pay-per-use on the PMC key, roughly one short call per CV processed and per search.
  Set a budget alert in Google Cloud / AI Studio.
- Everything else (embeddings, OCR, PDF conversion with LibreOffice) runs inside the container, with no other external calls.
