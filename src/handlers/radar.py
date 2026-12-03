"""Optional integration with an external search tool: ``/buscar``, ``/radar`` and a daily run.

The tool is a black box deployed OUTSIDE this repository (inside the image, under ``extras/``). Only one
process may poll a Telegram bot, so this bot is the natural trigger: it launches ``python -m radar ...``
on demand (admin only) and once a day, and the tool sends its own messages through the same token.

Enabled only when ``RADAR_DIR`` contains a ``radar`` package (see :func:`radar_enabled`); otherwise
:func:`setup_radar` registers nothing and the bot starts exactly as before.

  /buscar <params>   run an on-demand search, e.g. ``/buscar umbral=55 top=5 foco=ia,wordpress``
  /buscar            open an inline wizard (one message, edited in place)
  /radar             status: enabled, running, last run and exit code, daily schedule

Every command and button is admin-only (same strict check as the decision buttons: empty list = nobody).
Searches run as background tasks: PTB handles updates one at a time, so awaiting a multi-minute child
inside a handler would freeze the whole bot.

Part of the josembot project, original work by Jose Miguel Gómez Lozano
(github.com/josemygel/telegram-cv-bot) — see AUTHORS.md and LICENSE.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram.ext import CallbackQueryHandler, CommandHandler

from ..radar_runner import RadarResult, RadarRunner
from .decisions import is_admin
from .radar_params import (
    CALLBACK_PREFIX, DEFAULT_STATE, build_params, check_params, decode, extract_args, valid_params,
    wizard_markup, wizard_text,
)
from .util import safe_edit

log = logging.getLogger(__name__)

TZ_NAME = "Europe/Madrid"
TZ = ZoneInfo(TZ_NAME)
DEFAULT_DAILY = dtime(8, 5)
STARTUP_DELAY_S = 60       # covers a restart after the daily time (the tool refuses a second run per day)
RETRY_DELAY_S = 120        # a scheduled run that finds a search in progress tries again shortly...
MAX_ATTEMPTS = 3           # ...but only a few times
DAILY_JOB, STARTUP_JOB, RETRY_JOB = "radar-daily", "radar-startup", "radar-retry"
CALLBACK_PATTERN = "^" + CALLBACK_PREFIX

BUSY = "⏳ Ya hay una búsqueda en marcha. Espera a que termine."
INVALID = ("⚠️ Parámetros no válidos: solo letras, números y = , - . _ y espacios (máx. 120).\n"
           "Ejemplo: /buscar umbral=55 top=5 foco=ia,wordpress")
SEARCHING = "🔎 Buscando… te aviso al terminar."
CANCELLED = "✖️ Búsqueda cancelada."
INTERNAL = "❌ Error interno. Mira el log del bot."


def radar_enabled(radar_dir: str | None) -> bool:
    """True only if ``radar_dir`` holds a ``radar`` package (``__main__.py`` or ``__init__.py``).

    A public checkout ships an empty ``extras/``, so the template must start with the feature off.
    """
    if not radar_dir:
        return False
    pkg = Path(radar_dir) / "radar"
    return (pkg / "__main__.py").is_file() or (pkg / "__init__.py").is_file()


def parse_daily_time(value: str) -> dtime:
    m = re.fullmatch(r"\s*([0-9]{1,2}):([0-9]{2})\s*", value or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError(f"expected HH:MM, got {value!r}")
    return dtime(int(m.group(1)), int(m.group(2)))


def search_args(params: str) -> list[str]:
    """argv after ``-m radar``. The params string is ONE element; the child never goes through a shell."""
    return ["search", "--params", params]


def result_text(result: RadarResult, timeout_s: float) -> str:
    """One distinct, short Spanish reply per outcome (exit code 0 / 2 / 3 / other / timeout / error / busy)."""
    if result.status == "busy":
        return BUSY
    if result.status == "timeout":
        return f"⏱️ Tiempo agotado ({int(timeout_s)} s): detuve la búsqueda."
    if result.status == "error":
        return "❌ Error. No pude lanzar la herramienta externa (mira el log del bot)."
    rc = result.returncode
    if rc == 0:
        return "✅ Búsqueda terminada. Las ofertas llegan en mensajes aparte."
    if rc == 2:
        return "⚠️ La herramienta rechazó los parámetros o la configuración.\n" + (result.paro or "")
    if rc == 3:
        return "📡 La búsqueda terminó, pero falló el envío a Telegram."
    return f"❌ La herramienta terminó con error (código {rc}). Mira el log del bot."


def _last_run_text(runner: RadarRunner) -> str:
    last = runner.last
    if last is None:
        return "ninguna desde el arranque"
    when = last.finished_at.astimezone(TZ).strftime("%Y-%m-%d %H:%M")
    outcome = {"done": f"código {last.returncode}", "timeout": "tiempo agotado", "error": "error al lanzar"}.get(
        last.status, last.status)
    return f"{when} ({TZ_NAME}) · {last.label or 'sin etiqueta'} · {outcome}"


def make_radar_handlers(deps, runner: RadarRunner, admin_ids, schedule_label: str) -> dict:
    lang_store, t = deps["lang_store"], deps["i18n"].t
    tasks: set[asyncio.Task] = set()  # strong references: a bare create_task() can be garbage-collected

    def _spawn(coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _search_and_report(edit, params: str) -> None:
        try:
            result = await runner.run(search_args(params), label="manual")
            text = result_text(result, runner.timeout_s)
        except Exception:  # noqa: BLE001 - never lose a failure inside a background task
            log.exception("radar: unexpected error running a search")
            text = INTERNAL
        try:
            await edit(text)
        except Exception:  # noqa: BLE001 - the message may be gone; the search itself already ran
            log.warning("radar: could not deliver the result to the chat", exc_info=True)

    async def _deny(update) -> None:
        await update.message.reply_text(t("not_admin", lang_store.get(update.effective_user.id)))

    async def buscar(update, context):
        if update.effective_user is None:
            return
        if not is_admin(update.effective_user.id, admin_ids):
            await _deny(update)
            return
        args = extract_args(update.message.text)
        if not args:
            await update.message.reply_text(wizard_text(DEFAULT_STATE), reply_markup=wizard_markup(DEFAULT_STATE))
            return
        if not valid_params(args):  # rejected BEFORE anything can be spawned
            await update.message.reply_text(INVALID)
            return
        problem = check_params(args)  # a typo answers at once, naming the field, without launching a process
        if problem:
            await update.message.reply_text(problem)
            return
        if runner.running:
            await update.message.reply_text(BUSY)
            return
        sent = await update.message.reply_text(SEARCHING)
        _spawn(_search_and_report(sent.edit_text, args))

    async def status(update, context):
        if update.effective_user is None:
            return
        if not is_admin(update.effective_user.id, admin_ids):
            await _deny(update)
            return
        await update.message.reply_text("\n".join([
            "📡 Radar de ofertas",
            "Integración: activa",
            f"Búsqueda en marcha: {'sí' if runner.running else 'no'}",
            f"Última ejecución: {_last_run_text(runner)}",
            f"Programación diaria: {schedule_label}",
        ]))

    async def callback(update, context):
        q = update.callback_query
        decoded = decode(q.data) if is_admin(q.from_user.id, admin_ids) else None
        if decoded is None:  # not an admin, or forged/stale data: silent, like the decision buttons
            await q.answer()
            return
        state, action = decoded
        if action == "s":
            await q.answer()
            await safe_edit(q, wizard_text(state), reply_markup=wizard_markup(state))
        elif action == "x":
            await q.answer()
            await safe_edit(q, CANCELLED)
        else:  # go
            if runner.running:
                await q.answer(BUSY.replace("⏳ ", ""), show_alert=True)
                return
            await q.answer()
            await safe_edit(q, SEARCHING)
            _spawn(_search_and_report(lambda text: safe_edit(q, text), build_params(state)))

    return {"buscar": buscar, "radar": status, "callback": callback, "tasks": tasks}


def schedule_radar(job_queue, runner: RadarRunner, daily_time: dtime) -> bool:
    """Daily ``python -m radar run`` plus one run shortly after startup. False if there is no JobQueue.

    The tool refuses to run before its own earliest hour and twice on the same day, so the startup run
    (and any retry) is harmless; it only covers a bot restart after the daily time.
    """
    if job_queue is None:
        return False

    def make_job(label: str):
        async def job(context):
            attempt = context.job.data or 1
            result = await runner.run(["run"], label=label)
            if result.status == "busy":
                if attempt < MAX_ATTEMPTS:
                    log.info("radar %s: a search is running, retrying in %ss", label, RETRY_DELAY_S)
                    context.job_queue.run_once(job, when=RETRY_DELAY_S, data=attempt + 1, name=RETRY_JOB)
                else:
                    log.warning("radar %s: still busy after %s attempts, skipped", label, attempt)
            elif result.status != "done" or result.returncode != 0:
                log.warning("radar %s: did not finish cleanly (%s, code %s)", label, result.status, result.returncode)
        return job

    job_queue.run_daily(make_job("diaria"), time=daily_time.replace(tzinfo=TZ), name=DAILY_JOB)
    job_queue.run_once(make_job("arranque"), when=STARTUP_DELAY_S, name=STARTUP_JOB)
    return True


def setup_radar(app, deps, *, radar_dir, timeout_s, daily_time, admin_ids) -> bool:
    """Register everything iff the tool is present. Returns whether the integration is on."""
    if not radar_enabled(radar_dir):
        if radar_dir:
            log.info("Radar integration off: no `radar` package under %s", radar_dir)
        return False
    try:
        at = parse_daily_time(daily_time)
    except ValueError:
        log.warning("RADAR_DAILY_TIME=%r is not HH:MM; using %s", daily_time, DEFAULT_DAILY.strftime("%H:%M"))
        at = DEFAULT_DAILY
    runner = RadarRunner(radar_dir, timeout_s)
    if schedule_radar(app.job_queue, runner, at):
        label = f"{at.strftime('%H:%M')} ({TZ_NAME})"
    else:
        label = "desactivada (falta python-telegram-bot[job-queue])"
        log.warning("Radar daily run off: JobQueue unavailable (install python-telegram-bot[job-queue]). "
                    "/buscar and /radar still work.")
    h = make_radar_handlers(deps, runner, admin_ids, label)
    app.add_handler(CommandHandler("buscar", h["buscar"]))
    app.add_handler(CommandHandler("radar", h["radar"]))
    app.add_handler(CallbackQueryHandler(h["callback"], pattern=CALLBACK_PATTERN))
    app.bot_data["radar_enabled"] = True
    log.info("Radar integration on (dir=%s, timeout=%ss, daily=%s)", radar_dir, timeout_s, label)
    return True
