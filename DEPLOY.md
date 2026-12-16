# Deploying for HR testing (Docker)

This is a test deployment for HR. Everyone signs in (Admin / HR / Viewer); keeping it on the office network / VPN
or allowing only office IPs is still recommended for a prototype.

## Server

- Linux with Docker and Docker Compose v2.
- 2–4 vCPU, 4 GB RAM (8 GB comfortable), 15 GB free disk. No GPU needed.
- Outbound HTTPS to `generativelanguage.googleapis.com` (Google Gemini API) while running, and internet while
  building the image. A Gemini API key (`GEMINI_API_KEY`).
- Only if the local model is used instead (`LLM_PROVIDER=ollama`): 4 GB more RAM and `--profile ollama` below.

## 1. Get the code

```bash
git clone https://github.com/gourav-pmc/resume-search-prototype.git
cd resume-search-prototype
```

## 2. Set the public address

Create `.env` next to `docker-compose.yml` with the address HR's browser will use for the API
(used for the "Open CV" buttons):

```bash
cat > .env <<EOF
BACKEND_PUBLIC_URL=http://<server-ip-or-name>:8001
DEFAULT_USERS=gourav:admin,admin:admin
GOURAV_PASSWORD=<a long password for gourav>
ADMIN_PASSWORD=<a long password for admin>
AUTH_SECRET=$(openssl rand -hex 32)
LLM_PROVIDER=gemini
GEMINI_API_KEY=<key from Gourav>
GEMINI_MODEL=gemini-3.5-flash-lite
LLM_MASK_PERSONAL=1
EOF
chmod 600 .env
```

Sign in as that admin and add HR users in the **Users** tab (or
`python -m backend.cli user pankhuri --role hr --name "Pankhuri"` in the project folder).

## 3. Build and start

```bash
docker compose up -d --build                                   # first build ~10 min
docker compose ps                                              # api should be "healthy"
```

- HR screen: `http://<server>:8501`
- API health: `http://<server>:8001/health` → `{"status":"ok"}`

Local model instead of Gemini (only with `LLM_PROVIDER=ollama` or `LLM_FALLBACK=ollama` in `.env`):
`docker compose --profile ollama up -d --build`, then `docker compose exec ollama ollama pull qwen2.5:3b-instruct`.

## 4. Load the CVs

Pick one.

**A. Copy the already-processed data (recommended; HR sees exactly what was checked on the laptop).**
Gourav sends `resume-data.tgz` (database, search index and the 47 CV files; not in Git because it holds personal
data, so share it privately and delete it from the server after loading). On the server, in the project folder:

```bash
docker compose stop api ui
docker run --rm -v resume-search_resume-data:/data -v "$PWD":/in alpine \
  sh -c "rm -rf /data/* && tar -xzf /in/resume-data.tgz -C /data"
docker compose start api ui
```

(The volume is named `resume-search_resume-data`; check with `docker volume ls`.) On first start the API
re-checks the loaded profiles with the current review rules; `docker compose logs api` shows "Re-checked 47 profiles".

**B. Start empty and let HR upload.** HR uploads CVs from the screen. Each CV takes a few seconds with
Gemini (1–2 minutes with the local model on CPU). Or bulk load a folder of CVs copied to the server:

```bash
docker compose cp ./cvs api:/data/incoming
docker compose exec api python -m backend.cli ingest /data/incoming                      # potential candidates
docker compose exec api python -m backend.cli ingest /data/staff --category employee      # PMC's own employees
```

The sample CVs in the image can be loaded with `docker compose exec api python -m backend.cli ingest data/samples`.

## Check it works

- `http://<server>:8501` shows the sign-in page; after signing in, the tiles show 16 internal resources and
  31 external candidates (47 CVs).
- Search `government policy` → results; click a result's details → **Open CV** opens the PDF in a new tab.
- System (for admins), at the bottom of **Upload CVs**, says "AI ready: gemini gemini-3.5-flash-lite".

## Operations

| Task | Command |
|---|---|
| Logs | `docker compose logs -f api` (or `ui`); Gemini calls log as "Gemini call took …" |
| Restart | `docker compose restart` |
| Update code | `git pull && docker compose up -d --build` |
| Back up data | `docker run --rm -v resume-search_resume-data:/data -v "$PWD":/out alpine tar -czf /out/backup.tgz -C /data .` |
| Status | `docker compose exec api python -m backend.cli status` |

All data (SQLite database, Chroma index, uploaded CVs) is in the `resume-data` volume; the AI model is in
`ollama-models`. Rebuilding or restarting the containers keeps both.

## Behind nginx (optional)

If the screen is served through nginx, the proxy must pass WebSockets for Streamlit:

```nginx
location / {
    proxy_pass http://127.0.0.1:8501;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_read_timeout 300;
    client_max_body_size 50m;
}
```

and `BACKEND_PUBLIC_URL` must point at wherever port 8001 is published. To publish only port 80, also proxy the
API (every call needs a signed-in token or a signed CV link, so it is safe to expose):

```nginx
location /api/ {
    proxy_pass http://127.0.0.1:8001;
    client_max_body_size 50m;
}
```

with `BACKEND_PUBLIC_URL=http://<server>` in `.env`.
