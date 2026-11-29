"""Radar wiring: enablement rules, handler registration, daily schedule, bot startup when disabled."""
import asyncio
import logging
from datetime import time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from telegram.ext import CallbackQueryHandler, CommandHandler

from radar_fakes import FakeSpawn
from src.handlers.radar import (
    DAILY_JOB, STARTUP_JOB, parse_daily_time, radar_enabled, schedule_radar, setup_radar,
)
from src.i18n import I18n
from src.lang_store import InMemoryLangStore
from src.radar_runner import RadarRunner

MADRID = ZoneInfo("Europe/Madrid")


def make_tool(tmp_path, marker="__init__.py"):
    pkg = tmp_path / "radar"
    pkg.mkdir()
    (pkg / marker).write_text("")
    return tmp_path


class FakeJobQueue:
    def __init__(self):
        self.daily, self.once = [], []

    def run_daily(self, callback, time, **kw):
        self.daily.append((callback, time, kw))

    def run_once(self, callback, when, **kw):
        self.once.append((callback, when, kw))


class FakeApp:
    def __init__(self, job_queue="default"):
        self.handlers, self.bot_data = [], {}
        self.job_queue = FakeJobQueue() if job_queue == "default" else job_queue

    def add_handler(self, h, group=0):
        self.handlers.append(h)


DEPS = {"i18n": I18n("content/i18n", default="es"), "lang_store": InMemoryLangStore(default="es")}


def setup(app, radar_dir, daily="08:05", admins=frozenset({7})):
    return setup_radar(app, DEPS, radar_dir=None if radar_dir is None else str(radar_dir), timeout_s=300,
                       daily_time=daily, admin_ids=set(admins))


# ---------------------------------------------------------------- enablement

def test_enabled_with_package_init_or_main(tmp_path):
    assert radar_enabled(str(make_tool(tmp_path)))
    other = tmp_path / "b"
    other.mkdir()
    assert radar_enabled(str(make_tool(other, "__main__.py")))


def test_disabled_when_unset_missing_empty_or_not_a_package(tmp_path):
    assert not radar_enabled("")
    assert not radar_enabled(None)
    assert not radar_enabled(str(tmp_path / "does-not-exist"))
    assert not radar_enabled(str(tmp_path))                       # empty extras/job-radar
    (tmp_path / "radar.py").write_text("")                        # a loose module is not `python -m radar` package
    assert not radar_enabled(str(tmp_path))
    (tmp_path / "radar").mkdir()                                  # a package folder without __init__/__main__
    assert not radar_enabled(str(tmp_path))
    f = tmp_path / "afile"
    f.write_text("x")
    assert not radar_enabled(str(f))


def test_config_defaults(monkeypatch):
    import importlib
    from src import config
    for var in ("RADAR_DIR", "RADAR_TIMEOUT_S", "RADAR_DAILY_TIME"):
        monkeypatch.delenv(var, raising=False)
    try:
        importlib.reload(config)
        assert config.RADAR_DIR == "/app/extras/job-radar"  # inside the image, never a host mount
        assert config.RADAR_TIMEOUT_S == 300 and config.RADAR_DAILY_TIME == "08:05"
        monkeypatch.setenv("RADAR_DIR", "")
        importlib.reload(config)
        assert config.RADAR_DIR == ""  # an explicit empty value switches the feature off
    finally:
        monkeypatch.undo()
        importlib.reload(config)


def test_unset_radar_dir_registers_nothing():
    for unset in ("", None):
        app = FakeApp()
        assert setup(app, unset) is False
        assert app.handlers == [] and app.job_queue.daily == [] and app.job_queue.once == []
        assert not app.bot_data.get("radar_enabled")


def test_missing_and_empty_dirs_register_nothing(tmp_path):
    for d in (tmp_path / "nope", tmp_path):
        app = FakeApp()
        assert setup(app, d) is False
        assert app.handlers == [] and app.job_queue.daily == [] and app.job_queue.once == []


# ---------------------------------------------------------------- registration + schedule

def test_enabled_registers_commands_callback_and_schedule(tmp_path):
    app = FakeApp()
    assert setup(app, make_tool(tmp_path)) is True
    cmds = [h for h in app.handlers if isinstance(h, CommandHandler)]
    assert {c for h in cmds for c in h.commands} == {"buscar", "radar"}
    cbs = [h for h in app.handlers if isinstance(h, CallbackQueryHandler)]
    assert len(cbs) == 1 and cbs[0].pattern.pattern.startswith("^rb:")
    assert app.bot_data["radar_enabled"] is True


def test_daily_time_and_timezone(tmp_path):
    app = FakeApp()
    setup(app, make_tool(tmp_path))
    (cb, t, kw), = app.job_queue.daily
    assert t == dtime(8, 5, tzinfo=MADRID) and t.tzinfo.key == "Europe/Madrid"
    assert kw["name"] == DAILY_JOB
    (cb2, when, kw2), = app.job_queue.once
    assert when == 60 and kw2["name"] == STARTUP_JOB


def test_custom_daily_time(tmp_path):
    app = FakeApp()
    setup(app, make_tool(tmp_path), daily="07:30")
    assert app.job_queue.daily[0][1] == dtime(7, 30, tzinfo=MADRID)


def test_invalid_daily_time_falls_back_to_default_with_a_warning(tmp_path, caplog):
    app = FakeApp()
    with caplog.at_level(logging.WARNING):
        setup(app, make_tool(tmp_path), daily="25:99")
    assert app.job_queue.daily[0][1] == dtime(8, 5, tzinfo=MADRID)
    assert "RADAR_DAILY_TIME" in caplog.text


def test_parse_daily_time():
    assert parse_daily_time("08:05") == dtime(8, 5)
    assert parse_daily_time(" 7:30 ") == dtime(7, 30)
    for bad in ("", "24:00", "12:60", "ab:cd", "1230"):
        with pytest.raises(ValueError):
            parse_daily_time(bad)


def test_missing_job_queue_still_registers_commands_but_not_the_schedule(tmp_path, caplog):
    app = FakeApp(job_queue=None)
    with caplog.at_level(logging.WARNING):
        assert setup(app, make_tool(tmp_path)) is True
    assert len([h for h in app.handlers if isinstance(h, CommandHandler)]) == 2
    assert "job-queue" in caplog.text.lower()


def test_scheduled_run_calls_run_with_daily_label():
    async def main():
        sp = FakeSpawn({"rc": 0})
        runner = RadarRunner("/d", python="py", spawn=sp)
        jq = FakeJobQueue()
        assert schedule_radar(jq, runner, dtime(8, 5)) is True
        cb = jq.daily[0][0]
        ctx = type("C", (), {"job": type("J", (), {"data": None})(), "job_queue": jq})()
        await cb(ctx)
        assert sp.calls[0][0] == ("py", "-m", "radar", "run")
        assert runner.last.label == "diaria"
    asyncio.run(main())


def test_startup_run_uses_the_same_command():
    async def main():
        sp = FakeSpawn({"rc": 0})
        runner = RadarRunner("/d", python="py", spawn=sp)
        jq = FakeJobQueue()
        schedule_radar(jq, runner, dtime(8, 5))
        ctx = type("C", (), {"job": type("J", (), {"data": None})(), "job_queue": jq})()
        await jq.once[0][0](ctx)
        assert sp.calls[0][0] == ("py", "-m", "radar", "run") and runner.last.label == "arranque"
    asyncio.run(main())


def test_scheduled_run_retries_when_a_search_is_running_but_gives_up_after_3():
    async def main():
        sp = FakeSpawn({"mode": "hold"})
        runner = RadarRunner("/d", python="py", spawn=sp)
        jq = FakeJobQueue()
        schedule_radar(jq, runner, dtime(8, 5))
        busy = asyncio.ensure_future(runner.run(["search"], label="manual"))
        await asyncio.sleep(0.01)
        cb = jq.daily[0][0]
        for attempt in (None, 2, 3):
            jq.once.clear()
            await cb(type("C", (), {"job": type("J", (), {"data": attempt})(), "job_queue": jq})())
            assert len(sp.calls) == 1  # never a second process
            if attempt == 3:
                assert jq.once == []
            else:
                (c, when, kw), = jq.once
                assert when == 120 and kw["data"] == (2 if attempt is None else 3)
        sp.procs[0].release.set()
        await busy
    asyncio.run(main())


def test_scheduled_failure_is_swallowed_and_logged(caplog):
    async def main():
        runner = RadarRunner("/d", python="py", spawn=FakeSpawn({}, raises=OSError("nope")))
        jq = FakeJobQueue()
        schedule_radar(jq, runner, dtime(8, 5))
        await jq.daily[0][0](type("C", (), {"job": type("J", (), {"data": None})(), "job_queue": jq})())
    with caplog.at_level(logging.WARNING):
        asyncio.run(main())
    assert "diaria" in caplog.text


def test_schedule_returns_false_without_job_queue():
    assert schedule_radar(None, RadarRunner("/d"), dtime(8, 5)) is False


# ---------------------------------------------------------------- real PTB objects

def test_real_application_gets_handlers_only_when_enabled(tmp_path):
    from telegram.ext import Application
    on = Application.builder().token("123:abc").build()
    assert setup(on, make_tool(tmp_path)) is True
    assert any(isinstance(h, CommandHandler) and "buscar" in h.commands for h in on.handlers[0])
    off = Application.builder().token("123:abc").build()
    assert setup(off, tmp_path / "nope") is False
    assert off.handlers.get(0, []) == []


def test_real_job_queue_fires_at_0805_madrid(tmp_path):
    pytest.importorskip("apscheduler")
    from telegram.ext import Application

    async def main():
        app = Application.builder().token("123:abc").build()
        setup(app, make_tool(tmp_path))
        app.job_queue.scheduler.start()
        try:
            job = app.job_queue.get_jobs_by_name(DAILY_JOB)[0]
            local = job.next_t.astimezone(MADRID)
            assert (local.hour, local.minute) == (8, 5)
            assert app.job_queue.get_jobs_by_name(STARTUP_JOB)[0].next_t is not None
        finally:
            app.job_queue.scheduler.shutdown(wait=False)
    asyncio.run(main())


def test_bot_registers_no_radar_handlers_when_disabled_and_starts_normally(monkeypatch, tmp_path):
    """The public template (empty extras/) must start exactly as before."""
    from telegram.ext import Application
    import src.bot as bot
    monkeypatch.setattr(bot, "RADAR_DIR", str(tmp_path / "empty-extras"))
    app = Application.builder().token("123:abc").build()
    deps = bot.build_dependencies()
    bot._register_handlers(app, deps)
    flat = [h for hs in app.handlers.values() for h in hs]
    assert not any(isinstance(h, CommandHandler) and ({"buscar", "radar"} & set(h.commands)) for h in flat)
    assert not any(isinstance(h, CallbackQueryHandler) and h.pattern.pattern.startswith("^rb:") for h in flat)
    assert any(isinstance(h, CommandHandler) and "start" in h.commands for h in flat)  # the rest is intact


def test_bot_registers_radar_handlers_when_enabled(monkeypatch, tmp_path):
    from telegram.ext import Application
    import src.bot as bot
    monkeypatch.setattr(bot, "RADAR_DIR", str(make_tool(tmp_path)))
    app = Application.builder().token("123:abc").build()
    bot._register_handlers(app, bot.build_dependencies())
    flat = [h for hs in app.handlers.values() for h in hs]
    assert any(isinstance(h, CommandHandler) and "buscar" in h.commands for h in flat)
    assert any(isinstance(h, CallbackQueryHandler) and h.pattern.pattern.startswith("^rb:") for h in flat)


def test_radar_commands_are_added_to_the_owner_menu_only_when_enabled():
    import src.bot as bot
    assert [c for c, _ in bot.radar_menu_commands(False, is_owner=True)] == []
    assert [c for c, _ in bot.radar_menu_commands(True, is_owner=True)] == ["buscar", "radar"]
    i18n = I18n("content/i18n", default="es")
    for lang in ("es", "en"):
        for _, key in bot.radar_menu_commands(True, is_owner=True):
            assert i18n.t(f"cmd_{key}", lang) != f"cmd_{key}"


# ---------------------------------------------------------------- owner only

def test_another_admin_does_not_get_the_radar_commands_in_their_menu():
    import src.bot as bot
    assert bot.radar_menu_commands(True, is_owner=False) == []


def test_radar_owner_ids_is_the_owner_alone_and_nobody_when_unset():
    import src.bot as bot
    assert bot.radar_owner_ids(7) == {7}
    assert bot.radar_owner_ids(0) == set()        # no owner configured: nobody, never "everybody"


@pytest.mark.parametrize("owner, expected", [(7, {7}), (0, set())])
def test_bot_hands_the_radar_only_the_owner_even_with_more_admins(monkeypatch, tmp_path, owner, expected):
    """The search tool acts on the owner's behalf and reports to the owner's chat: a second admin in
    ADMIN_USER_IDS must not be able to trigger it."""
    from telegram.ext import Application
    import src.bot as bot
    seen = {}
    monkeypatch.setattr(bot, "ADMIN_USER_IDS", {7, 8})
    monkeypatch.setattr(bot, "OWNER_USER_ID", owner)
    monkeypatch.setattr(bot, "setup_radar", lambda app, deps, **kw: seen.update(kw) or False)
    bot._register_handlers(Application.builder().token("123:abc").build(), bot.build_dependencies())
    assert set(seen["admin_ids"]) == expected


def test_a_second_admin_is_refused_by_the_real_handlers(tmp_path):
    """End to end through setup_radar with the owner-only set: admin 8 is not the owner 7."""
    import src.bot as bot
    from src.handlers.radar import make_radar_handlers
    spawned = []

    async def spawn(*argv, **kw):
        spawned.append(argv)
        raise AssertionError("a non-owner must never start a process")

    runner = RadarRunner(str(make_tool(tmp_path)), spawn=spawn)
    handlers = make_radar_handlers(DEPS, runner, bot.radar_owner_ids(7), "08:05")

    class Msg:
        text = "/buscar umbral=40 top=3"
        replies = []

        async def reply_text(self, text, **kw):
            self.replies.append(text)

    class Upd:
        message = Msg()
        effective_message = message

        class effective_user:
            id = 8

        class effective_chat:
            id = 8

    class Ctx:
        args = ["umbral=40", "top=3"]

    asyncio.run(handlers["buscar"](Upd(), Ctx()))
    asyncio.run(handlers["radar"](Upd(), Ctx()))
    assert len(Msg.replies) == 2                # both commands answered "not admin"...
    assert spawned == [] and runner.last is None   # ...and nothing was ever launched
