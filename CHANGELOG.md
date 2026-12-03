# Changelog

Formato [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/).

## [1.5.2] - 2026-12-03

### Added
- **`/buscar` now names the bad field before launching anything.** Until now the bot only checked the
  characters; a typo such as `umbral=101` or `colour=red` launched the tool, waited for it and relayed its
  exit-code-2 message. Now `check_params` answers at once ("⚠️ umbral: 101 está fuera de rango, debe estar
  entre 0 y 100.") and no process is spawned. It checks only what is certain: known keys (umbral, top, foco),
  no repeated key, integer ranges (umbral 0-100, top 1-10). The focus NAMES are deliberately not checked
  here: the tool owns that vocabulary (aliases such as `wp` or `ai` included) and copying the list would
  drift; an unknown focus is still rejected by the tool and its message relayed. The owner-only gate is
  unchanged and runs first, so a stranger sending a bad field gets the refusal and learns nothing.

## [1.5.1] - 2026-11-29

### 🔒 Security
- **`/buscar`, `/radar` and the search wizard now answer the owner only** (`OWNER_USER_ID`), not every id in
  `ADMIN_USER_IDS`. In 1.5.0 they reused the admin list, which is correct for one-admin setups but wrong
  in principle: the tool acts on the owner's behalf and reports to the owner's chat, so an admin added
  later for `/history` or training could have launched searches (and spent the tool's daily AI budget)
  without being the person who receives the results. With no owner configured nobody can use them.
  The menu entries are likewise shown only in the owner's chat. The decision buttons keep the admin
  list on purpose: they only record a press, and the tool applies it for its single configured chat.
  Found by the owner asking "do these answer ONLY me?" before the first production deploy; the answer
  was "only while you are the sole admin", which is not the same thing.

## [1.5.0] - 2026-11-29

### ✨ Added
- **Optional external search tool: `/buscar`, `/radar` and a daily run** (off unless `RADAR_DIR`, default
  `/app/extras/job-radar`, contains a `radar` package, so the public template with an empty `extras/`
  starts exactly as before). The tool is a black box started as `python -m radar ...`; it sends its own
  messages through this bot's token. Only ONE process may poll a Telegram bot, so the bot is the natural
  trigger for it, instead of a second poller or an external scheduler that would have to reach in.
  - `/buscar <params>` runs a search (`/buscar umbral=55 top=5 foco=ia,wordpress`); `/buscar` alone opens a
    wizard (umbral, top, multi-select focus) in ONE message edited in place; `/radar` shows whether it is
    enabled, whether a search is running, the last run with its exit code, and the daily time.
  - Daily run at `RADAR_DAILY_TIME` (default `08:05`, Europe/Madrid) plus one ~60 s after each start, which
    covers a restart after the daily time. The tool refuses to run twice the same day, so repeating is harmless.
  - Admin only, with the same strict check as the decision buttons (an empty `ADMIN_USER_IDS` means nobody).
  - New variables: `RADAR_DIR`, `RADAR_TIMEOUT_S`, `RADAR_DAILY_TIME`; the tool's own `JOB_RADAR_*` are
    documented in `.env.example` and simply inherited by the child.
  - `Dockerfile` copies `extras/` to `/app/extras/`. No new volume or port: the container stays read-only
    and the tool keeps its SQLite in `/app/data` (`JOB_RADAR_DB`).
  - `python-telegram-bot[job-queue]` (APScheduler) and `tzdata` are now in `requirements.txt`; without the
    extra the commands still work and only the daily run is skipped, with a warning. `anthropic` was already
    there; the bundled tool imports it too, so its comment now says so.

### 🔒 Security
- **Argv, never a shell.** The params go to `asyncio.create_subprocess_exec` as ONE argv element after
  `--params`. A shell string was rejected because user text would then be interpreted (`;`, `$()`, backticks).
  On top of that, a strict whitelist (letters, digits, `= , - . _` and spaces, max 120 chars, first character
  alphanumeric so it can never be read as an option) runs BEFORE any process is spawned. It is applied to the
  RAW message text: `context.args` splits on any whitespace, so a payload with a newline would have looked
  like two harmless words. The semantics (ranges, focus names) stay with the tool.
- Wizard buttons carry state in `callback_data` (`rb:<umbral>:<top>:<focus mask>:<s|go|x>`, about 20 bytes,
  decoded against constant sets), so no user text can reach the command line from a button either.
- The child runs with `PYTHONDONTWRITEBYTECODE=1` and `PYTHONUNBUFFERED=1` and inherits the container
  environment (that is how it gets its token); the environment is never logged and the bot writes no files.

### 🐛 Fixed (while shaping the feature)
- **A search must not freeze the bot.** PTB handles updates one at a time, so awaiting a 5-minute child inside
  a handler would have stalled every other chat (and a second `/buscar` would never even reach the lock). The
  search runs as a background task; the handler returns at once and edits its status message when done.
- **A lock, not a queue.** One run at a time (the tool owns a SQLite file and Telegram rate limits are shared).
  A second request answers "ya hay una búsqueda en marcha" instead of waiting; a scheduled run that finds a
  search in progress retries after 2 minutes, at most 3 times, so a manual search at 08:05 cannot silently
  lose the day's run.
- **Timeout kills the child** and reaps it; the lock is released after success, failure, timeout, exception
  and cancellation. A long `PARO:` line is looked up in a larger buffer than the 1500-char log tail: my first
  version cut its prefix and reported no reason (caught by a test).
- Buttons carry the RESULTING state, not "toggle X": a redelivered or double-tapped update gives the same
  state instead of flipping a toggle back.

### Discarded
- A host mount (`./radar:/radar`): production runs a read-only image built from a private repo with only
  `./data` and `./cv` writable, so the tool ships inside the image instead.
- Server-side wizard state in `context.user_data`: lost on restart and wrong with two wizards open.
- Running the tool in-process (import): a black box behind a command keeps this public repo free of anything
  personal and keeps the tool's dependencies and crashes out of the bot.

## [1.4.0] - 2026-11-28

### ✨ Added
- **Decision buttons** (optional, off while `DECISIONS_TOKEN` is empty). An external tool can send
  messages through this bot's token with two inline buttons, `jr:a:<id>` and `jr:d:<id>`. Only one
  process may poll a Telegram bot, so this bot receives the press, stores it in SQLite
  (`DECISIONS_DB_PATH`, default `data/decisions.db`, which is inside the persisted `./data` volume)
  and exposes it on a read-only `GET /decisions?since=<ts>` endpoint behind a bearer token. Only
  `ADMIN_USER_IDS` can press (an empty list means nobody). Nothing is executed because of a press.

### 🐛 Fixed (while shaping the feature)
- **The message is no longer rewritten after a press.** The first version called
  `edit_message_text(text_html + label)`. Re-rendering `text_html` can lose formatting
  (`<blockquote expandable>`, `<s>`, links) and re-enable link previews. Now only the keyboard is
  replaced (`edit_message_reply_markup`) by ONE status button, `jr:x:<id>`, which is answered quietly
  and records nothing. The old "Aplicar" label read as if the offer had already been sent, so it is now
  "Aprobada · pendiente de enviar" (the consumer sends it later).
- **The endpoint was unreachable in Docker.** It bound to `127.0.0.1` inside the container and
  compose published no port. Compose now publishes `127.0.0.1:${DECISIONS_PORT:-47613}` on the HOST
  loopback only and sets `DECISIONS_HOST=0.0.0.0` inside the container. Publishing on the host
  loopback (not `0.0.0.0:PORT`) means only a reverse proxy on the host can reach it, so the bearer
  token never travels over plain HTTP across the network. The rest of the hardening is untouched.
- **A bind failure no longer prevents the bot from starting.** If the port is taken, a warning is logged
  and presses are still recorded; only the pull endpoint is off.
- **Timestamps were naive local time with second precision**, so two presses in the same second tied
  and a consumer using `since=<max ts>` could skip one, and DST could reorder rows. They are now UTC
  ISO-8601 with microseconds and fixed width (`2026-11-28T22:45:01.123456Z`), so string order is
  chronological, and each new `ts` is forced strictly above the previous one. `since` stays
  strictly-greater and the JSON shape (`id`, `action`, `ts`) is unchanged.
- **Duplicate presses** on one id (for example from a second device before the keyboard updates) are
  kept as history and returned in order, so a consumer that folds rows in order ends on the latest.

## [1.3.3] - 2026-10-13

### 🐛 Corregido
- **Las notas de voz fallaban todas en producción** con `TypeError: open() got an unexpected keyword
  argument 'metadata_errors'`. faster-whisper 1.2.1 llama a `av.open(..., metadata_errors="ignore")`
  y PyAV 19 eliminó ese argumento; como `requirements.txt` no fijaba PyAV, la imagen instaló la 19.
  Se fija `av==17.1.0` (comprobado: la 17 lo acepta, la 19 no) y un test de regresión
  (`tests/test_pyav_compat.py`) abre un WAV con ese argumento para que el CI lo detecte.
  La prueba de banco del 13/10 en el VPS no lo vio porque usaba otro paquete (whisper-ctranslate2).

## [1.3.2] - 2026-10-13

### 🐛 Corregido
- **Fotos y PDF del dueño se analizan como asistente personal.** Con el prompt público del CV,
  Haiku se negaba a leer los datos de una factura del propio dueño («no voy a detallar los datos
  bancarios…») y desviaba la conversación hacia su experiencia. Ahora, si quien envía es
  `OWNER_USER_ID`, se usa un prompt de asistente personal, sin perfil ni historial (más barato,
  y el contenido privado no entra en el historial público). Para el resto no cambia nada.
- **La respuesta a una foto salía con `**asteriscos**` literales**: no pasaba por la conversión de
  Markdown a HTML que ya usan el texto y los PDF.
- **Los fallos de audio, foto y PDF ahora dejan traza en el log.** El manejador se tragaba la
  excepción y en producción solo se veía «Ups, algo ha fallado», sin forma de saber la causa.

## [1.3.1] - 2026-10-13

### 🐛 Corregido
- **El log ya dice POR QUÉ Anthropic rechaza una petición.** En producción solo aparecía
  `POST /v1/messages "HTTP/1.1 400 Bad Request"`: imposible distinguir saldo agotado
  («credit balance is too low»), un modelo inexistente o un parámetro no admitido. Ahora cada
  error del SDK se registra con su tipo y el mensaje de la API (nunca contiene la clave, que viaja
  en la cabecera).

## [1.3.0] - 2026-10-13

### ✨ Añadido
- **Transcripción local con faster-whisper `large-v3-turbo`** (int8, 6 hilos, `vad_filter`) y un
  `initial_prompt` con el vocabulario técnico del perfil (`profile/projects.yaml`; lista por
  defecto si no existe) para que acierte siglas y nombres propios. El modelo se carga una vez y
  la transcripción corre en un hilo detrás de una **cola de un solo trabajador**: quien espera ve
  `⏳ En cola (N.º)…` y el bot sigue respondiendo. Elegimos turbo por calidad aun sabiendo que en
  el VPS (2 CPUs) un clip de 11 s tarda ~39 s frente a ~11 s con `small`: el dueño lo acepta.
- **Burbuja de estado única**: se responde al audio y ese mensaje se edita (`🎙️ Transcribiendo…
  m:ss / m:ss` con ediciones de ≥ 2 s para no chocar con los límites de Telegram → `💭 Pensando…`
  → resultado). Cualquier fallo la deja en un mensaje de error corto, nunca en silencio. Las
  transcripciones largas se parten por texto (cada trozo con su propio `<pre>`), porque partir
  HTML ya renderizado rompería las etiquetas.
- **Topes antes de descargar** con lo que informa Telegram: audio ≤ 60 s (≤ 5 min el dueño) y
  ≤ 20 MB. El dueño puede enviar o reenviar archivos de audio; el resto, solo notas de voz.
- **Botones del dueño** `💬 Responder` · `📝 Resumir` · `🌐 Traducir` bajo cada transcripción (sin
  llamada al LLM hasta que pulsa uno, así reenviar audios no gasta tokens). Se verifica
  `from_user.id` en cada callback y el texto fuente vive en SQLite 48 h (`callback_data` admite
  64 bytes). Traducir a Español, Català (también valenciano), English UK/US, Deutsch y Français.
  Cada llamada se apunta en el ledger con su etiqueta (`answer`/`summary`/`translate`/`pdf`/`inline`).
- **PDF** para todos (≤ 5 MB y ≤ 5 páginas con pypdf), enviado nativo a Claude como bloque
  `document`. No se guarda en el historial: reenviar el base64 en cada turno multiplicaría el coste.
- **Modo inline solo del dueño** (`@bot texto `): seis traducciones, con antirrebote (solo si acaba
  en espacio o ≥ 3 palabras), caché de 10 min y tope de 500 caracteres. Activar con
  `/setinline` en @BotFather.
- **Endurecimiento Docker**: usuario sin privilegios, raíz de solo lectura con `tmpfs` en `/tmp`,
  `cap_drop: ALL`, `no-new-privileges`, `cpus: 6`, `cpu_shares: 256`, `mem_limit: 5g`, sin puertos,
  volúmenes para `data/`, `cv/` y la caché del modelo, y `LABEL com.josembot.image=bot`.
  No hace falta ffmpeg: faster-whisper decodifica con PyAV.
- DEPLOY.md documenta el flujo real de producción (repo público → repo privado → Plesk).

### 🔒 Seguridad
- Del contenido de audios de terceros solo se guarda en `/history` la duración; los ficheros
  descargados se borran justo después de procesarse.

### 💥 Cambios incompatibles
- Se retira el flujo «voz entra → voz sale» (`handlers/voice.py`): las notas de voz ahora devuelven
  la transcripción (TTS queda fuera de esta fase). `WHISPER_MODEL` pasa de `base` a `large-v3-turbo`
  y `WHISPER_DEVICE` de `auto` a `cpu`. `faster-whisper` y `pypdf` entran en `requirements.txt`.

### Pendiente
- `🌐 Traducir` bajo las respuestas automáticas a mensajes de texto del dueño: se omite (traduciría
  la respuesta del bot, no un texto suyo, y complica el flujo).

## [1.2.0] - 2026-10-13

### ✨ Añadido
- **Backend nativo de Anthropic** (`LLM_BACKEND=anthropic`, `src/llm_anthropic.py`) con el SDK
  oficial, modelo por defecto `claude-haiku-5-5`. El perfil se envía como `system` con
  `cache_control` en el último bloque (es el prefijo grande y estable, así se reutiliza).
  Las fotos viajan como bloques `image` base64 nativos; la visión queda activa siempre con
  este backend.
- **Contabilidad de tokens por usuario** (`src/token_ledger.py`, SQLite en `USAGE_DB_PATH`):
  entrada, salida y caché (lectura/escritura) de cada llamada, con coste estimado a tarifas de
  Haiku 5.5 (0,10 / 0,50 USD por MTok; lectura de caché 0,1x y escritura 1,25x de la entrada).
- **Regla anti-abuso**: más de 200k tokens en 1 h o 1M en 24 h bloquea al usuario 24 h, avisa
  una sola vez a los admins y le responde con un mensaje amable (es/en). El dueño cuenta pero
  nunca se bloquea. Comandos solo del dueño: `/coste` (hoy y mes, por usuario) y
  `/desbloquear <id>`.
- **Topes de entrada antes de llamar o descargar**: texto > 2000 caracteres se rechaza (no se
  trunca); foto > 5 MB se rechaza mirando el `file_size` que informa Telegram, sin descargarla;
  vídeo, notas de vídeo, documentos, animaciones y audio se ignoran sin descargar (el PDF
  llegará en la fase B). Salida limitada con `ANTHROPIC_MAX_TOKENS` (800).
- El bot abandona cualquier grupo al que no lo haya añadido el dueño (`my_chat_member`).
- Nuevas variables: `ANTHROPIC_*`, `OWNER_USER_ID` (por defecto, el primer `ADMIN_USER_IDS`),
  `TOKEN_LIMIT_HOUR/DAY`, `MAX_INPUT_CHARS`, `MAX_PHOTO_BYTES`, `USAGE_DB_PATH`.

### 🐛 Corregido
- El tope de texto pasa de 1500 a 2000 caracteres y ahora es configurable.

### 📝 Por qué un backend propio y no apuntar `OPENAI_BASE_URL` a Anthropic
- `OpenAICompatLLM` envía siempre `temperature`, y **Haiku 5.5 devuelve 400 ante cualquier
  valor de muestreo distinto del de por defecto**: con el shim cada mensaje habría fallado.
  El backend nuevo nunca envía `temperature` ni `thinking` (omitir `thinking` = adaptativo;
  `budget_tokens` también da 400).
- El razonamiento adaptativo se factura como salida; para preguntas sobre un CV basta
  `effort: "low"`.
- La visión usa bloques `image` base64, no `image_url`.
- No verificado sin clave real: que `claude-haiku-5-5` acepte imágenes y `output_config.effort`
  en la cuenta de Sugo Labs. Las pruebas usan un SDK simulado (sin red).
