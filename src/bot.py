"""Telegram bot: a personal assistant grounded on a profile + structured projects.

Original project by Jose Miguel Gómez Lozano (github.com/josemygel/telegram-cv-bot).
Not a fork or derivative of any other project — see AUTHORS.md and LICENSE.

This module is thin WIRING only: build dependencies, build the Application and
register handlers (which live in src/handlers/). Modes (set BOT_MODE):
- voice: voice in -> voice out (faster-whisper -> LLM -> Piper)
- text:  text chat only (LLM)              [no GPU / voice runtime needed]
- auto:  voice if a GPU is detected, else text

Run:  python -m src.bot
"""
from __future__ import annotations

import logging
import socket
from datetime import datetime, timezone

from telegram import BotCommand, BotCommandScopeChat
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    InlineQueryHandler,
    MessageHandler,
    filters,
)

from .config import (
    ADMIN_USER_IDS, ANTHROPIC_MODEL, ASSISTANT_NAME, BOT_MODE, DECISIONS_DB_PATH, DECISIONS_HOST, DECISIONS_PORT,
    DECISIONS_TOKEN, HISTORY_DB_PATH, RADAR_DAILY_TIME, RADAR_DIR, RADAR_TIMEOUT_S, LLM_BACKEND, LLM_MODEL, LLM_VISION,
    OPENAI_MODEL, OWNER_USER_ID, ACTIONS_DB_PATH, ACTIONS_TTL_HOURS, PROFILE_PATH, TOKEN_LIMIT_DAY, TOKEN_LIMIT_HOUR, USAGE_DB_PATH, TELEGRAM_TOKEN, TTS_BACKEND, CONTACT_EMAIL, CONTACT_GITHUB,
    CONTACT_LINKEDIN, CONTACT_PHONE, CONTACT_TELEGRAM, CONTACT_WHATSAPP,
)
from .cv_service import CvService
from .grounding import build_grounded_prompt
from .handlers.actions import make_action_handler
from .handlers.audio import make_audio_handler
from .handlers.decisions import DecisionStore, make_decision_handler, try_serve
from .handlers.callbacks import make_callback_handlers
from .handlers.commands import make_command_handlers
from .handlers.cost import make_cost_handlers
from .handlers.errors import make_error_handler
from .handlers.guard import make_group_guard, make_ignored_media_handler
from .handlers.history import make_history_handlers
from .handlers.info import make_info_handler
from .handlers.inline import make_inline_handler
from .handlers.pdf import make_pdf_handler
from .handlers.photo import make_photo_handler
from .handlers.radar import setup_radar
from .handlers.sticker import make_sticker_handler
from .handlers.text import make_text_handler
from .handlers.training import make_training_handlers
from .action_store import ActionStore
from .history_store import HistoryStore
from .job_queue import SingleWorkerQueue
from .vocab import build_initial_prompt
from .i18n import I18n
from .lang_store import InMemoryLangStore
from .pipeline import Pipeline
from .projects import ProjectsRepository
from .token_ledger import TokenLedger, call_context
from .runtime import get_llm, gpu_available, resolve_mode
from .version import __version__

log = logging.getLogger("josembot")

MODE = resolve_mode(BOT_MODE, gpu_available())

# (telegram command, i18n key suffix) — both /proyectos and /projects map here.
_COMMANDS = [
    ("start", "start"), ("menu", "menu"), ("proyectos", "projects"), ("cv", "cv"),
    ("contacto", "contact"), ("idioma", "language"), ("voz", "voice"), ("help", "help"),
]
# Extra commands appended ONLY to the admin's own chat menu (cosmetic UX scoping via
# BotCommandScopeChat -- NOT a security boundary; see handlers/history.py docstring).
_ADMIN_COMMANDS = [("history", "history"), ("info", "info"), ("coste", "cost")]


def radar_owner_ids(owner_id: int) -> set[int]:
    """Who may drive the radar: the owner alone, or nobody when no owner is configured.

    Not ADMIN_USER_IDS: the tool acts on the owner's behalf and reports to the owner's chat, so a
    second admin added later for /history or training must not be able to launch searches.
    """
    return {owner_id} if owner_id else set()


def radar_menu_commands(enabled: bool, is_owner: bool) -> list[tuple[str, str]]:
    """Menu entries for the optional radar integration: only when it is on, and only in the owner's chat."""
    return [("buscar", "radar_search"), ("radar", "radar")] if enabled and is_owner else []


def build_dependencies() -> dict:
    """Instantiate repositories, services and the pipeline once, for injection."""
    projects = ProjectsRepository()
    i18n = I18n()
    cv = CvService()
    lang_store = InMemoryLangStore()
    llm = get_llm(LLM_BACKEND)
    # Contabilidad de tokens: solo para el backend de pago. El LLM no conoce usuarios;
    # el handler fija call_context y aqui se apunta el gasto a ese usuario.
    ledger = None
    if LLM_BACKEND.lower() == "anthropic":
        ledger = TokenLedger(USAGE_DB_PATH, owner_id=OWNER_USER_ID,
                             hour_limit=TOKEN_LIMIT_HOUR, day_limit=TOKEN_LIMIT_DAY)

        def _record(usage) -> None:
            ctx = call_context.get()
            if ctx is not None:
                ledger.record(ctx[0], usage, ANTHROPIC_MODEL, ctx[1])

        llm.on_usage = _record
    system_prompt = build_grounded_prompt(ASSISTANT_NAME, PROFILE_PATH, projects.list_projects())
    pipeline = Pipeline(llm=llm, system_prompt=system_prompt)

    # Voice (STT/TTS) is enabled unless BOT_MODE=text. Built lazily and guarded so a
    # missing dependency degrades to text-only instead of crashing the bot.
    # STT local y TTS se construyen por separado y con guarda: que falte edge-tts (TTS) no
    # debe tumbar la transcripcion, y viceversa.
    stt = tts = None
    voice_enabled = MODE == "voice"
    if voice_enabled:
        try:
            from .stt import WhisperSTT

            stt = WhisperSTT(initial_prompt=build_initial_prompt(projects.list_projects()))
        except Exception as exc:  # noqa: BLE001
            log.warning("Transcription disabled (faster-whisper unavailable): %s", exc)
        try:
            from .tts import get_tts

            tts = get_tts(TTS_BACKEND)
        except Exception as exc:  # noqa: BLE001
            log.info("TTS unavailable (audio replies off): %s", exc)
        voice_enabled = tts is not None and stt is not None

    contact = {
        "email": CONTACT_EMAIL, "phone": CONTACT_PHONE, "whatsapp": CONTACT_WHATSAPP,
        "linkedin": CONTACT_LINKEDIN, "github": CONTACT_GITHUB, "telegram": CONTACT_TELEGRAM,
    }
    history_store = HistoryStore(HISTORY_DB_PATH) if HISTORY_DB_PATH else None
    # Vision only implemented for the OpenAI-compatible transport (image_url content
    # parts); Ollama's image format differs and isn't implemented -- fall back to the
    # graceful decline in handlers/photo.py rather than sending a request it can't use.
    # Claude (Haiku 5.5) acepta imagenes de forma nativa: vision siempre activa con anthropic.
    vision_enabled = (LLM_VISION and LLM_BACKEND.lower() == "openai") or LLM_BACKEND.lower() == "anthropic"
    # Surfaced by the owner-only /info command to verify WHICH build is answering.
    runtime_info = {
        "version": __version__,
        "mode": MODE,
        "llm_backend": LLM_BACKEND,
        "llm_model": {"openai": OPENAI_MODEL, "anthropic": ANTHROPIC_MODEL}.get(LLM_BACKEND.lower(), LLM_MODEL),
        "started_at": datetime.now(timezone.utc),
    }
    return {
        "i18n": i18n, "projects": projects, "cv": cv, "lang_store": lang_store,
        "name": ASSISTANT_NAME, "pipeline": pipeline, "contact": contact,
        "stt": stt, "tts": tts, "voice_enabled": voice_enabled, "voice_pref": set(),
        "history_store": history_store, "vision_enabled": vision_enabled,
        "runtime_info": runtime_info, "ledger": ledger,
        "queue": SingleWorkerQueue(), "action_store": ActionStore(ACTIONS_DB_PATH, ACTIONS_TTL_HOURS),
        "pdf_enabled": LLM_BACKEND.lower() == "anthropic",
        "owner_id": OWNER_USER_ID, "admin_ids": set(ADMIN_USER_IDS) | ({OWNER_USER_ID} - {0}),
    }


def _register_handlers(app: Application, deps: dict) -> None:
    cmd = make_command_handlers(deps)
    cb = make_callback_handlers(deps)
    app.add_handler(CommandHandler("start", cmd["start"]))
    app.add_handler(CommandHandler("menu", cmd["menu"]))
    app.add_handler(CommandHandler(["proyectos", "projects"], cmd["projects"]))
    app.add_handler(CommandHandler(["cv", "resume"], cmd["cv"]))
    app.add_handler(CommandHandler(["contacto", "contact"], cmd["contact"]))
    app.add_handler(CommandHandler(["idioma", "language"], cmd["language"]))
    app.add_handler(CommandHandler("help", cmd["help"]))
    app.add_handler(CommandHandler(["voz", "voice"], cmd["voice"]))
    # Owner 'training' commands (not in the public menu).
    tr = make_training_handlers(deps)
    app.add_handler(CommandHandler("whoami", tr["whoami"]))
    app.add_handler(CommandHandler(["aprende", "learn"], tr["aprende"]))
    app.add_handler(CommandHandler(["reload", "recargar"], tr["reload"]))
    # /claim: one-time admin bootstrap. Deliberately never added to ANY command menu
    # (public or admin-scoped) -- see handlers/training.py.
    app.add_handler(CommandHandler("claim", tr["claim"]))
    # Owner-only conversation history (not in the public menu; see handlers/history.py).
    hist = make_history_handlers(deps)
    app.add_handler(CommandHandler("history", hist["history"]))
    app.add_handler(CallbackQueryHandler(hist["history_callback"], pattern=r"^hist:"))
    # Owner-only build/instance info (version, host, uptime; see handlers/info.py).
    app.add_handler(CommandHandler("info", make_info_handler(deps)))
    # Owner-only consumo y desbloqueo (ver handlers/cost.py).
    cost = make_cost_handlers(deps)
    app.add_handler(CommandHandler(["coste", "cost"], cost["coste"]))
    app.add_handler(CommandHandler(["desbloquear", "unblock"], cost["unblock"]))
    # El bot solo permanece en grupos a los que lo anade el dueno.
    app.add_handler(ChatMemberHandler(make_group_guard(deps), ChatMemberHandler.MY_CHAT_MEMBER))
    if DECISIONS_TOKEN:
        store = DecisionStore(DECISIONS_DB_PATH)
        app.add_handler(CallbackQueryHandler(make_decision_handler(store, ADMIN_USER_IDS), pattern=r"^jr:"))
        try_serve(store, DECISIONS_HOST, DECISIONS_PORT, DECISIONS_TOKEN)
    # Optional external search tool: registers nothing unless RADAR_DIR holds a `radar` package.
    setup_radar(app, deps, radar_dir=RADAR_DIR, timeout_s=RADAR_TIMEOUT_S, daily_time=RADAR_DAILY_TIME,
                admin_ids=radar_owner_ids(OWNER_USER_ID))
    app.add_handler(CallbackQueryHandler(cb["cv"], pattern=r"^cv:"))
    app.add_handler(CallbackQueryHandler(cb["contact"], pattern=r"^contact:"))
    app.add_handler(CallbackQueryHandler(cb["projects"], pattern=r"^proj:"))
    app.add_handler(CallbackQueryHandler(cb["lang"], pattern=r"^lang:"))
    app.add_handler(CallbackQueryHandler(cb["nav"], pattern=r"^nav:"))
    app.add_handler(CallbackQueryHandler(cb["noop"], pattern=r"^noop$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, make_text_handler(deps)))
    app.add_handler(CallbackQueryHandler(make_action_handler(deps), pattern=r"^act:"))
    app.add_handler(InlineQueryHandler(make_inline_handler(deps)))
    # Voz + audios + archivos de audio (los no-voz solo los atiende el dueno, ver handlers/audio.py).
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO | filters.Document.AUDIO,
                                   make_audio_handler(deps)))
    app.add_handler(MessageHandler(filters.Document.PDF, make_pdf_handler(deps)))
    app.add_handler(MessageHandler(filters.PHOTO, make_photo_handler(deps)))
    app.add_handler(MessageHandler(filters.Sticker.ALL, make_sticker_handler(deps)))
    # Video / notas de video / documentos / animaciones / audio: ignorados sin descargar.
    app.add_handler(MessageHandler(
        filters.VIDEO | filters.VIDEO_NOTE | filters.Document.ALL | filters.ANIMATION,
        make_ignored_media_handler(deps)))
    app.add_error_handler(make_error_handler(deps))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Don't log Telegram request URLs (they embed the bot token) — keep httpx quiet.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if not TELEGRAM_TOKEN:
        raise SystemExit("Set TELEGRAM_TOKEN (see .env.example).")
    if not ADMIN_USER_IDS:
        # /aprende, /reload and /history let a caller inject grounding text or read back
        # everyone's conversations. Empty ADMIN_USER_IDS means ANYONE can use them — fine
        # while testing, dangerous once the bot is reachable by strangers. Loud by design;
        # see README -> Security.
        log.warning(
            "ADMIN_USER_IDS is empty: /aprende, /reload and /history are open to ANY Telegram "
            "user (including reading back OTHER people's conversations via /history). "
            "Send /whoami to the bot and set ADMIN_USER_IDS in .env before going public."
        )
    deps = build_dependencies()
    t = deps["i18n"].t

    async def post_init(app: Application) -> None:
        # Localized persistent command menus (run once at startup, no per-message cost).
        for lang in ("es", "en"):
            await app.bot.set_my_commands(
                [BotCommand(c, t(f"cmd_{key}", lang)) for c, key in _COMMANDS], language_code=lang
            )
        await app.bot.set_my_commands([BotCommand(c, t(f"cmd_{key}", "es")) for c, key in _COMMANDS])
        # Admin-only extras (e.g. /history), visible ONLY in that admin's own chat menu.
        # Cosmetic scoping only -- see handlers/history.py for why this is not the real gate.
        radar_on = bool(app.bot_data.get("radar_enabled"))
        for admin_id in ADMIN_USER_IDS:
            extra = radar_menu_commands(radar_on, is_owner=admin_id == OWNER_USER_ID)
            await app.bot.set_my_commands(
                [BotCommand(c, t(f"cmd_{key}", "es")) for c, key in _COMMANDS + _ADMIN_COMMANDS + extra],
                scope=BotCommandScopeChat(chat_id=admin_id),
            )

    app = Application.builder().token(TELEGRAM_TOKEN).post_init(post_init).build()
    _register_handlers(app, deps)
    # Version + host in the startup log so `docker logs` (or the Plesk console) shows
    # at a glance WHICH build came up and where — pairs with the owner's /info command.
    log.info("josembot v%s starting (mode=%s, host=%s, llm=%s)",
             __version__, MODE, socket.gethostname(), LLM_BACKEND)
    print(f"josembot v{__version__} running in {MODE.upper()} mode. Press Ctrl+C to stop.")
    app.run_polling()


if __name__ == "__main__":
    main()
