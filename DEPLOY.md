# Hosting josembot 24/7 (free)

Because the bot now uses **Groq** (a hosted LLM), the bot process is **lightweight** — just an
async polling loop + HTTP calls. **No GPU needed.** It fits any tiny always-on host.

Two rules that apply to every option:
- **Run in TEXT mode** in the cloud (`BOT_MODE=text`, `LLM_BACKEND=openai` → Groq). Voice
  (faster-whisper) is heavy; keep voice for your local/GPU machine.
- **Only ONE poller may run at a time** (Telegram returns 409 with two). If you move to the
  cloud, **delete the local auto-start** `…\Start Menu\Programs\Startup\josembot.vbs`.

Provide secrets as the host's **env vars / secrets** (never commit `.env`):
`TELEGRAM_TOKEN`, `OPENAI_BASE_URL=https://api.groq.com/openai/v1`, `OPENAI_API_KEY`,
`OPENAI_MODEL=llama-3.3-70b-versatile`, `BOT_MODE=text`, `LLM_BACKEND=openai`.

**No DNS, subdomain or reverse proxy is needed for any of this.** The bot uses *polling*
(`getUpdates`): it always connects out to Telegram, Telegram never connects in to your host. A
subdomain/Caddy/Nginx setup is only needed for *webhooks* (Telegram calling *you*), which this
bot doesn't use — see [Polling vs webhook](#polling-vs-webhook) below.

---

## Option A — Your own VPS ⭐ (if you already have one)

### A1 — Docker (recommended if you're already comfortable with Docker)
```bash
# One-time, on the VPS:
git clone <your-private-repo-url> ~/apps/telegram-voice-bot
cd ~/apps/telegram-voice-bot
cp .env.example .env   # fill TELEGRAM_TOKEN + Groq OPENAI_* + BOT_MODE=text + ADMIN_USER_IDS
docker compose up -d --build
docker compose logs -f   # confirm it connected to Telegram cleanly, then Ctrl+C
```
`docker-compose.yml` already sets `restart: unless-stopped` (survives crashes and VPS reboots,
as long as Docker itself is enabled on boot — check with `systemctl is-enabled docker`; the
official `apt` install enables it automatically on Ubuntu/Debian) and mounts `./data` and `./cv`
as volumes so `/history`'s log and your generated CVs **survive rebuilds** — without that
volume, every redeploy would wipe them.

**To deploy an update**, from the VPS:
```bash
git pull
docker compose up -d --build
```
(A fancier `git push`-to-deploy setup — a bare repo + a `post-receive` hook that rebuilds
automatically — is overkill for a solo-maintainer, low-traffic bot: one more moving part to
maintain for a convenience you won't feel deploying occasionally. Ask if you ever want it.)

### A2 — Plain Python + systemd (no Docker)
```bash
git clone <your-private-repo-url> /opt/telegram-voice-bot && cd /opt/telegram-voice-bot
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill TELEGRAM_TOKEN + Groq OPENAI_* + BOT_MODE=text
# Run as a service (edit paths/user in the unit first):
sudo cp deploy/josembot.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now josembot
journalctl -u josembot -f
```
(If the unit uses a venv, point `ExecStart` at `/opt/telegram-voice-bot/.venv/bin/python`.)

## Option B — Free container hosts: mostly dead as of mid-2026 ❌
- **Koyeb**: its free Instance now scales to zero after **1 hour without traffic** (a polling
  bot generates no inbound "traffic", so it would sleep and never wake) — and since Koyeb's
  acquisition by Mistral AI (Feb 2026), **new users can no longer sign up for the free tier**
  at all. Not usable for this.
- **Fly.io**: no longer has a permanent free tier for new accounts (only a 2-hour trial); a
  minimal always-on app now costs a few dollars a month.
- ❌ **Render / Railway free tiers**: unchanged and still bad — spin down after ~15 min idle,
  which kills the polling loop.

If you don't have your own VPS, **Option C (Oracle)** is the real free always-on alternative.

## Option C — Oracle Cloud **Always Free** VM (genuinely free, genuinely 24/7)
A free-forever Linux VM: ARM Ampere A1 (2 OCPU / 12 GB as of mid-2026 — reduced from 4/24 in
June 2026, still far more than this bot needs) or an AMD micro instance. Create the instance,
then follow **Option A** (Docker or systemd). Real caveats: Ampere capacity is often "out of
capacity" in popular regions (may need a few retries), sign-up requires a credit card for
verification (not charged if you stay in the free tier), and the cloud-level firewall (Security
List) is closed by default — but note **this bot needs zero inbound ports open**, since it only
polls outward (the optional decision-buttons endpoint is loopback-only, see below).

---

## Security note for this project specifically
Your **real** data (`profile/profile.md`, `profile/projects.yaml`, `profile/knowledge.md`,
`.env`, and now `data/` if `/history` is enabled) must live in a **private** repository or be
copied to the VPS out-of-band — never in the public `telegram-cv-bot` template repo. Clone the
public template for the code, keep your real config/data in a separate private git repo (or
just `scp` them once) on top of it.

### Polling vs webhook
This bot uses **polling** (`run_polling`), which needs no inbound network path at all and works
on any host that can make outbound HTTPS calls (VPS, Oracle, your laptop). You'd only need a
webhook (and therefore a domain + TLS + reverse proxy) if you went fully serverless (Cloudflare
Workers / Vercel / Deno Deploy) — that would require restructuring the bot as a webhook handler,
which is not necessary for a personal, low-traffic bot like this one.

## Production flow with Plesk (Docker stack + private prod repo)

Production does **not** deploy from this public repo. Plesk Git pulls a **private** repo
(`telegram-cv-bot-prod`, branch `master`) that holds this template's code plus the private
`profile/*`, `cv/*.pdf`, its own `.gitignore` and `docker-compose.prod.yaml`. Releases are:

1. Merge the PR into `main` of this public repo.
2. Sync the code into `telegram-cv-bot-prod` `master`: overlay the new files from `main`, and
   **keep** `profile/`, `cv/`, `.gitignore` and `docker-compose.prod.yaml` untouched.
3. Push `master`: Plesk Git auto-pulls the files into the site directory.
4. In Plesk → Docker → the stack: **Destroy → Deploy** (rebuilds the image from the pulled files).
5. Check the log for `josembot v<version> starting`, and `/info` as owner.

### One-time host preparation (phase B)

The container runs as uid 61001 with a read-only root filesystem, so the host folders mounted
for it must be writable by that uid (otherwise `/app/data` and `/app/cv` fail with permission errors):

```
mkdir -p data cv
chown -R 61001:61001 data cv
```

The Whisper model (~1.6 GB for `large-v3-turbo`) is downloaded on first use into the
`whisper-models` volume and survives redeploys; the first voice note is therefore slow.

### Enabling the decision buttons (optional)

External tools can send messages through the bot with inline buttons (`jr:a:<id>` approve,
`jr:d:<id>` discard) and pull the presses later. The feature is **off** while `DECISIONS_TOKEN` is empty.

1. Set a long random token in `.env` (e.g. `openssl rand -hex 32`): `DECISIONS_TOKEN=<value>`.
   Only `ADMIN_USER_IDS` can press the buttons.
2. `docker-compose.yml` already publishes the endpoint on the **host loopback only**
   (`127.0.0.1:${DECISIONS_PORT:-47613}`, default port 47613) and sets `DECISIONS_HOST=0.0.0.0` inside
   the container. The SQLite file defaults to `data/decisions.db`, i.e. the persisted `./data` volume.
3. Put an **HTTPS reverse proxy on the host** in front of it, forwarding a path or a subdomain to
   `127.0.0.1:47613`. Never expose the port directly over plain HTTP: the bearer token would travel
   in the clear.
4. Check it: `curl -H "Authorization: Bearer <token>" "https://<your-proxy-url>/decisions?since="`
   should return a JSON list of `{"id","action","ts"}` (`[]` at first); a missing or wrong token gives 401.

If the port is already taken the bot still starts: a warning is logged, presses are still recorded
and only the endpoint stays off. The `since` parameter is strictly-greater and `ts` values are UTC
ISO-8601 strings that sort chronologically.

### Herramienta de búsqueda externa opcional (`/buscar`, `/radar`) — en español

Un complemento privado puede viajar **dentro de la imagen**, en `extras/job-radar/` (una carpeta con un
paquete Python `radar`, que se lanza como `python -m radar`). El repo público trae `extras/` vacío y el
bot arranca igual; la integración solo se activa si existe `extras/job-radar/radar/__main__.py` o
`radar/__init__.py`. **No hay volumen nuevo ni puerto nuevo**: el contenedor sigue con el sistema de
ficheros de solo lectura y solo escribe en `./data` y `./cv`. Por eso la herramienta debe guardar su SQLite
en `/app/data` (variable `JOB_RADAR_DB`). Los pasos los haces tú; van uno a uno y cada uno dice si lee o
escribe y qué debe salir.

1. **Escribe (en tu PC, repo privado).** Copia la herramienta a `extras/job-radar/` de `telegram-cv-bot-prod`
   (rama `master`), con `radar/__init__.py` o `radar/__main__.py` dentro, y haz push. Debe quedar
   `extras/job-radar/radar/...`. Para comprobarlo (lee): `git ls-files extras/job-radar/radar | head -3`
   debe listar al menos un `.py`.
2. **Escribe (en el servidor).** Edita el `.env` del sitio y añade estas líneas (sin comillas; los valores
   entre `<>` son tuyos). `TELEGRAM_TOKEN` y `ANTHROPIC_API_KEY` ya están en ese fichero y la herramienta
   los hereda:

   ```
   JOB_RADAR_DB=/app/data/radar.db
   JOB_RADAR_DECISIONS_URL=http://127.0.0.1:47613/decisions
   JOB_RADAR_DECISIONS_TOKEN=<el mismo valor que DECISIONS_TOKEN>
   JOB_RADAR_AI=<opcional>
   JOB_RADAR_AI_DAILY_BUDGET_EUR=<opcional>
   RADAR_TIMEOUT_S=300
   RADAR_DAILY_TIME=08:05
   ```

   Si cambiaste `DECISIONS_PORT`, usa ese puerto en la URL. Va por el loopback del propio contenedor:
   no hace falta proxy ni publicar nada. `RADAR_DIR` no hace falta (por defecto `/app/extras/job-radar`);
   `RADAR_DIR=` vacío la apaga.
3. **Escribe (en Plesk, lo haces tú).** Sincroniza el repo privado y, en Docker, pulsa **Destroy → Deploy**
   del stack para reconstruir la imagen (lleva `extras/` y las dependencias nuevas).
4. **Lee.** Comprueba el log de arranque:

   ```
   docker logs josembot-prod --tail 60 2>&1 | grep -E "josembot v|Radar"
   ```

   Debe salir `josembot v1.5.0 starting ...` y `Radar integration on (dir=/app/extras/job-radar,
   timeout=300s, daily=08:05 (Europe/Madrid))`. Si sale `Radar integration off: no radar package under ...`,
   la carpeta no está en la imagen o su estructura no es `extras/job-radar/radar/`. Si sale `Radar daily
   run off: JobQueue unavailable`, la imagen no se reconstruyó con el `requirements.txt` nuevo.
5. **Lee.** Comprueba que la herramienta y su dependencia están en la imagen:

   ```
   docker exec -w /app/extras/job-radar josembot-prod python -c "import radar, anthropic; print('ok')"
   ```

   Debe imprimir `ok`.
6. **Prueba en Telegram (solo con tu cuenta de admin).** Envía `/radar`: debe responder con
   `Integración: activa`, `Búsqueda en marcha: no`, la última ejecución y
   `Programación diaria: 08:05 (Europe/Madrid)`. Después `/buscar umbral=90 top=1`: debe contestar
   `Buscando…` y, al terminar, `Búsqueda terminada`, o una línea `PARO: ...` si la herramienta rechaza algo.
   Con otra cuenta, cualquiera de los dos comandos responde `Solo el dueño puede usar este comando.`
7. **Lee (tras la primera ejecución).** Comprueba que su base de datos persiste fuera de la imagen:

   ```
   ls -l data/radar.db
   ```

   Debe aparecer el fichero, propiedad de `61001`. Se conserva entre redeploys.

La búsqueda diaria corre a `RADAR_DAILY_TIME` (Europe/Madrid) y ~60 s después de cada arranque; la propia
herramienta se niega a ejecutarse antes de su hora o dos veces el mismo día, así que repetir es inocuo.
Solo corre un proceso a la vez: una segunda petición responde «Ya hay una búsqueda en marcha».

### Hardening snippet for `docker-compose.prod.yaml`

Same as `docker-compose.yml` in this repo. Merge these keys into the `bot` service (keep the
prod `name`, `container_name: josembot-prod`, `build: .`, `env_file`, and **no `ports`** unless you
enable the decision buttons, in which case only the host-loopback mapping shown above; the optional
search tool needs no extra volume or port):

```yaml
    image: josembot-bot:latest   # junto a `build: .`: una sola imagen viva
    environment:
      BOT_MODE: voice
      WHISPER_CPU_THREADS: "6"
      # DECISIONS_HOST: 0.0.0.0   # only with decision buttons, plus the loopback-only `ports:` mapping
    user: "61001:61001"
    read_only: true
    tmpfs:
      - /tmp
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    cpus: "6"
    cpu_shares: 256
    mem_limit: 5g
    volumes:
      - ./data:/app/data
      - ./cv:/app/cv
      - whisper-models:/models
volumes:
  whisper-models:
```

Notes: `cpu_shares: 256` only matters under contention (default is 1024), so other services on
the VPS win CPU when both are busy. The `Dockerfile` carries `LABEL com.josembot.image=bot`, so
orphaned images can be pruned with `docker image prune -f --filter "label=com.josembot.image=bot"`.
