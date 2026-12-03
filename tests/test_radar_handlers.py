"""/buscar, /radar and the wizard callbacks: admin vs non-admin, params, outcomes. Subprocess is faked."""
import asyncio
import re

import pytest

from radar_fakes import FakeSpawn
from src.handlers.radar import make_radar_handlers
from src.handlers.radar_params import FOCI, WizardState, decode, wizard_markup
from src.i18n import I18n
from src.lang_store import InMemoryLangStore
from src.radar_runner import RadarRunner

ADMIN, STRANGER = 7, 99
SCHEDULE = "08:05 (Europe/Madrid)"
NOT_ADMIN = I18n("content/i18n", default="es").t("not_admin", "es")


class Sent:
    def __init__(self):
        self.edits = []

    async def edit_text(self, text, **kw):
        self.edits.append((text, kw))


class Msg:
    def __init__(self, text):
        self.text, self.replies, self.sent = text, [], []

    async def reply_text(self, text, **kw):
        self.replies.append((text, kw))
        s = Sent()
        self.sent.append(s)
        return s


class Update:
    def __init__(self, uid, text=""):
        self.message = Msg(text)
        self.effective_user = type("U", (), {"id": uid, "language_code": "es"})()
        self.callback_query = None


class Query:
    def __init__(self, data, uid, markup=None):
        self.data, self.from_user = data, type("U", (), {"id": uid})()
        self.answers, self.edits, self.markup = [], [], markup

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text, reply_markup=None, parse_mode=None):
        self.edits.append((text, reply_markup))
        self.markup = reply_markup


def cb_update(q):
    return type("Up", (), {"callback_query": q, "effective_user": q.from_user})()


class Ctx:
    args = []


def setup(spawn, admins=(ADMIN,), timeout=5.0):
    deps = {"i18n": I18n("content/i18n", default="es"), "lang_store": InMemoryLangStore(default="es")}
    runner = RadarRunner("/radar-dir", timeout_s=timeout, python="py", spawn=spawn)
    return make_radar_handlers(deps, runner, set(admins), SCHEDULE), runner


async def drain(h):
    await asyncio.gather(*list(h["tasks"]))


def run(coro):
    return asyncio.run(coro)


def final_text(update):
    """Text of the last thing the user sees: the last edit of the 'Buscando…' message."""
    return update.message.sent[0].edits[-1][0]


def params_of(spawn):
    argv = spawn.calls[0][0]
    assert argv[:5] == ("py", "-m", "radar", "search", "--params") and len(argv) == 6
    return argv[5]


# ---------------------------------------------------------------- /buscar <params>

def test_admin_search_spawns_once_with_params_as_one_argv_element_and_reports_ok():
    async def main():
        sp = FakeSpawn({"out": b"sent 3\n"})
        h, _ = setup(sp)
        up = Update(ADMIN, "/buscar umbral=55 top=5 foco=ia,wordpress")
        await h["buscar"](up, Ctx())
        assert "Buscando" in up.message.replies[0][0]
        await drain(h)
        assert len(sp.calls) == 1 and params_of(sp) == "umbral=55 top=5 foco=ia,wordpress"
        assert sp.calls[0][1]["cwd"] == "/radar-dir"
        assert "Búsqueda terminada" in final_text(up)
    run(main())


def test_handler_returns_before_the_search_finishes():
    async def main():
        sp = FakeSpawn({"mode": "hold"})
        h, r = setup(sp)
        up = Update(ADMIN, "/buscar top=1")
        await asyncio.wait_for(h["buscar"](up, Ctx()), 1)  # would hang if it awaited the 300 s search
        await asyncio.sleep(0.01)
        assert r.running and up.message.sent[0].edits == []
        sp.procs[0].release.set()
        await drain(h)
        assert up.message.sent[0].edits
    run(main())


@pytest.mark.parametrize("spec,expect", [
    ({"rc": 0}, "Búsqueda terminada"),
    ({"rc": 2, "out": b"PARO: umbral fuera de rango\n"}, "PARO: umbral fuera de rango"),
    ({"rc": 3}, "falló el envío a Telegram"),
    ({"rc": 1}, "código 1"),
    ({"mode": "hang"}, "Tiempo agotado"),
    ({"mode": "boom"}, "Error"),
])
def test_exit_codes_and_failures_map_to_distinct_replies(spec, expect):
    async def main():
        sp = FakeSpawn(spec)
        h, _ = setup(sp, timeout=0.05)
        up = Update(ADMIN, "/buscar top=1")
        await h["buscar"](up, Ctx())
        await drain(h)
        return final_text(up)
    text = run(main())
    assert expect in text


def test_each_outcome_has_its_own_text():
    texts = set()
    for spec in ({"rc": 0}, {"rc": 2, "out": b"PARO: x\n"}, {"rc": 3}, {"rc": 1}, {"mode": "hang"}):
        async def main(spec=spec):
            h, _ = setup(FakeSpawn(spec), timeout=0.05)
            up = Update(ADMIN, "/buscar top=1")
            await h["buscar"](up, Ctx())
            await drain(h)
            return final_text(up)
        texts.add(run(main()))
    assert len(texts) == 5


def test_spawn_error_is_reported_and_search_can_be_retried():
    async def main():
        sp = FakeSpawn({}, raises=FileNotFoundError("x"))
        h, r = setup(sp)
        up = Update(ADMIN, "/buscar top=1")
        await h["buscar"](up, Ctx())
        await drain(h)
        assert "No pude lanzar" in final_text(up) and not r.running
    run(main())


def test_unexpected_exception_in_task_is_reported_not_lost(caplog):
    async def main():
        h, r = setup(FakeSpawn({"rc": 0}))

        async def boom(*a, **k):
            raise RuntimeError("kaboom")
        r.run = boom
        up = Update(ADMIN, "/buscar top=1")
        await h["buscar"](up, Ctx())
        await drain(h)
        assert "Error interno" in final_text(up)
    run(main())
    assert "kaboom" in caplog.text


def test_second_request_is_refused_while_one_runs():
    async def main():
        sp = FakeSpawn({"mode": "hold"}, {"out": b"x"})
        h, r = setup(sp)
        await h["buscar"](Update(ADMIN, "/buscar top=1"), Ctx())
        await asyncio.sleep(0.01)
        up2 = Update(ADMIN, "/buscar top=3")
        await h["buscar"](up2, Ctx())
        assert "ya hay una búsqueda en marcha" in up2.message.replies[0][0].lower()
        assert len(sp.calls) == 1
        sp.procs[0].release.set()
        await drain(h)
        up3 = Update(ADMIN, "/buscar top=3")
        await h["buscar"](up3, Ctx())
        await drain(h)
        assert len(sp.calls) == 2  # lock released after the first finished
    run(main())


# ---------------------------------------------------------------- hostile input

PAYLOADS = [
    "umbral=1; rm -rf /",
    "umbral=1 && rm -rf /",
    "umbral=1 | nc evil 1",
    "`rm -rf /`",
    "$(rm -rf /)",
    "${IFS}rm",
    "umbral=1\nrm -rf /",
    "umbral=1\r\nrm -rf /",
    "x\n$(id)",
    "foco=ia > /tmp/x",
    "-m evil",
    "--params=x",
    "umbral='1'",
    "a" * 121,
]


@pytest.mark.parametrize("payload", PAYLOADS)
def test_malicious_params_never_reach_a_process(payload):
    async def main():
        sp = FakeSpawn({"out": b"should never run"})
        h, r = setup(sp)
        up = Update(ADMIN, "/buscar " + payload)
        await h["buscar"](up, Ctx())
        await drain(h)
        assert sp.calls == []  # rejected BEFORE any process was spawned
        assert not r.running and r.last is None
        assert "Parámetros no válidos" in up.message.replies[0][0]
        assert len(up.message.replies) == 1  # no 'Buscando…' either
    run(main())


# ---------------------------------------------------------------- admin gate

@pytest.mark.parametrize("text", ["/buscar umbral=55 top=5", "/buscar", "/buscar `id`"])
def test_non_admin_is_refused_for_every_buscar_form(text):
    async def main():
        sp = FakeSpawn({"out": b"x"})
        h, _ = setup(sp)
        up = Update(STRANGER, text)
        await h["buscar"](up, Ctx())
        await drain(h)
        assert [r[0] for r in up.message.replies] == [NOT_ADMIN]
        assert "reply_markup" not in up.message.replies[0][1]  # no wizard for strangers
        assert sp.calls == []
    run(main())


def test_empty_admin_list_means_nobody():
    async def main():
        sp = FakeSpawn({"out": b"x"})
        h, _ = setup(sp, admins=())
        for handler, text in (("buscar", "/buscar top=1"), ("buscar", "/buscar"), ("radar", "/radar")):
            up = Update(ADMIN, text)
            await h[handler](up, Ctx())
            assert [r[0] for r in up.message.replies] == [NOT_ADMIN]
        q = Query("rb:50:5:0:go", ADMIN)
        await h["callback"](cb_update(q), Ctx())
        assert q.edits == [] and sp.calls == []
    run(main())


# ---------------------------------------------------------------- wizard

def test_buscar_without_args_opens_one_wizard_message():
    async def main():
        sp = FakeSpawn({"out": b"x"})
        h, _ = setup(sp)
        up = Update(ADMIN, "/buscar")
        await h["buscar"](up, Ctx())
        assert len(up.message.replies) == 1
        text, kw = up.message.replies[0]
        assert kw["reply_markup"].inline_keyboard == wizard_markup(WizardState(50, 5, 0)).inline_keyboard
        assert "Umbral" in text and sp.calls == []
    run(main())


def press(h, q):
    return h["callback"](cb_update(q), Ctx())


def find(markup, label):
    for row in markup.inline_keyboard:
        for b in row:
            if b.text.replace("✅ ", "").replace("✅", "") == label:
                return b.callback_data
    raise AssertionError(label)


def test_wizard_edits_in_place_across_several_presses_then_searches():
    async def main():
        sp = FakeSpawn({"out": b"sent\n"})
        h, _ = setup(sp)
        up = Update(ADMIN, "/buscar")
        await h["buscar"](up, Ctx())
        markup = up.message.replies[0][1]["reply_markup"]
        for label in ("≥60", "Top 10", "ia", "wordpress", "ia"):
            q = Query(find(markup, label), ADMIN, markup)
            await press(h, q)
            assert q.answers[-1] == (None, False)
            markup = q.edits[-1][1]  # the same message is edited, its new keyboard drives the next press
        assert sp.calls == []
        q = Query(find(markup, "🔎 Buscar ahora"), ADMIN, markup)
        await press(h, q)
        await drain(h)
        assert params_of(sp) == "umbral=60 top=10 foco=wordpress"
        assert "Buscando" in q.edits[0][0]
        assert "Búsqueda terminada" in q.edits[-1][0] and q.edits[-1][1] is None  # keyboard removed at the end
    run(main())


def test_wizard_go_reports_failures_in_the_same_message():
    async def main():
        sp = FakeSpawn({"rc": 2, "out": b"PARO: sin clave\n"})
        h, _ = setup(sp)
        markup = wizard_markup(WizardState(50, 5, 0))
        q = Query(find(markup, "🔎 Buscar ahora"), ADMIN, markup)
        await press(h, q)
        await drain(h)
        assert "PARO: sin clave" in q.edits[-1][0]
    run(main())


def test_go_while_busy_alerts_and_keeps_the_wizard():
    async def main():
        sp = FakeSpawn({"mode": "hold"})
        h, _ = setup(sp)
        await h["buscar"](Update(ADMIN, "/buscar top=1"), Ctx())
        await asyncio.sleep(0.01)
        markup = wizard_markup(WizardState(50, 5, 0))
        q = Query(find(markup, "🔎 Buscar ahora"), ADMIN, markup)
        await press(h, q)
        assert q.edits == [] and len(sp.calls) == 1
        text, alert = q.answers[-1]
        assert "ya hay una búsqueda en marcha" in text.lower() and alert is True
        sp.procs[0].release.set()
        await drain(h)
    run(main())


def test_cancel_closes_wizard_without_searching():
    async def main():
        sp = FakeSpawn({"out": b"x"})
        h, _ = setup(sp)
        markup = wizard_markup(WizardState(50, 5, 0))
        q = Query(find(markup, "✖️ Cancelar"), ADMIN, markup)
        await press(h, q)
        assert "cancelada" in q.edits[-1][0].lower() and q.edits[-1][1] is None and sp.calls == []
    run(main())


@pytest.mark.parametrize("label", ["≥60", "Top 3", "php", "🔎 Buscar ahora", "✖️ Cancelar"])
def test_non_admin_pressing_any_wizard_button_changes_nothing(label):
    async def main():
        sp = FakeSpawn({"out": b"x"})
        h, _ = setup(sp)
        markup = wizard_markup(WizardState(50, 5, 0))
        q = Query(find(markup, label), STRANGER, markup)
        await press(h, q)
        await drain(h)
        assert q.edits == [] and sp.calls == []
        assert q.answers == [(None, False)]  # silent, like the decision buttons
    run(main())


@pytest.mark.parametrize("data", ["rb:50:5:0:go;rm", "rb:99:5:0:go", "rb:50:5:0:go\n", "rb:", "rb:50:5:999:s"])
def test_forged_callback_data_is_ignored_even_for_admin(data):
    async def main():
        sp = FakeSpawn({"out": b"x"})
        h, _ = setup(sp)
        q = Query(data, ADMIN)
        await press(h, q)
        await drain(h)
        assert q.edits == [] and sp.calls == [] and q.answers == [(None, False)]
    run(main())


def test_repeated_identical_press_does_not_crash_on_not_modified():
    from telegram.error import BadRequest

    class NotModified(Query):
        async def edit_message_text(self, *a, **k):
            raise BadRequest("Message is not modified")

    async def main():
        h, _ = setup(FakeSpawn({"out": b"x"}))
        markup = wizard_markup(WizardState(50, 5, 0))
        q = NotModified(find(markup, "≥50"), ADMIN, markup)
        await press(h, q)  # selecting what is already selected
        assert q.answers
    run(main())


def test_callback_prefix_pattern_matches_only_wizard_data():
    from src.handlers.radar import CALLBACK_PATTERN
    assert re.match(CALLBACK_PATTERN, "rb:50:5:0:s")
    for other in ("jr:a:abc", "cv:ask", "hist:list:0", "act:x", "proj:list:0", "noop"):
        assert not re.match(CALLBACK_PATTERN, other)


# ---------------------------------------------------------------- /radar status

def test_status_for_admin_shows_enabled_idle_schedule_and_no_last_run():
    async def main():
        h, _ = setup(FakeSpawn({"out": b"x"}))
        up = Update(ADMIN, "/radar")
        await h["radar"](up, Ctx())
        t = up.message.replies[0][0]
        assert "activa" in t.lower() and "en marcha: no" in t.lower()
        assert SCHEDULE in t and "ninguna" in t.lower()
    run(main())


def test_status_shows_running_then_last_run_code():
    async def main():
        sp = FakeSpawn({"mode": "hold"})
        h, _ = setup(sp)
        await h["buscar"](Update(ADMIN, "/buscar top=1"), Ctx())
        await asyncio.sleep(0.01)
        up = Update(ADMIN, "/radar")
        await h["radar"](up, Ctx())
        assert "en marcha: sí" in up.message.replies[0][0].lower()
        sp.procs[0].release.set()
        await drain(h)
        up = Update(ADMIN, "/radar")
        await h["radar"](up, Ctx())
        t = up.message.replies[0][0]
        assert "en marcha: no" in t.lower() and "código 0" in t and "manual" in t.lower()
    run(main())


def test_status_shows_nonzero_code_and_timeout():
    async def main():
        h, _ = setup(FakeSpawn({"rc": 3}))
        await h["buscar"](Update(ADMIN, "/buscar top=1"), Ctx())
        await drain(h)
        up = Update(ADMIN, "/radar")
        await h["radar"](up, Ctx())
        assert "código 3" in up.message.replies[0][0]

        h, _ = setup(FakeSpawn({"mode": "hang"}), timeout=0.05)
        await h["buscar"](Update(ADMIN, "/buscar top=1"), Ctx())
        await drain(h)
        up = Update(ADMIN, "/radar")
        await h["radar"](up, Ctx())
        assert "tiempo agotado" in up.message.replies[0][0].lower()
    run(main())


def test_status_refused_for_non_admin():
    async def main():
        h, _ = setup(FakeSpawn({"out": b"x"}))
        up = Update(STRANGER, "/radar")
        await h["radar"](up, Ctx())
        assert [r[0] for r in up.message.replies] == [NOT_ADMIN]
    run(main())


def test_all_foci_are_offered_in_the_wizard():
    labels = {b.text.replace("✅ ", "") for r in wizard_markup(WizardState(50, 5, 0)).inline_keyboard for b in r}
    assert set(FOCI) <= labels
    assert decode(find(wizard_markup(WizardState(50, 5, 0)), "ia"))[0].foci == 1


# ---------------------------------------------------------------- semantic errors name the field, before any spawn

@pytest.mark.parametrize("text,field", [
    ("/buscar umbral=101", "umbral"), ("/buscar top=11", "top"), ("/buscar umbral=50 top=0", "top"),
    ("/buscar colour=red", "colour"), ("/buscar top=1 top=2", "top"),
])
def test_admin_with_a_bad_field_gets_the_field_named_and_nothing_runs(text, field):
    async def main():
        sp = FakeSpawn({"out": b"x"})
        h, r = setup(sp)
        up = Update(ADMIN, text)
        await h["buscar"](up, Ctx())
        await drain(h)
        assert sp.calls == [] and not r.running and r.last is None
        assert len(up.message.replies) == 1 and field in up.message.replies[0][0]
        assert "Buscando" not in up.message.replies[0][0]
    run(main())


def test_non_admin_with_a_bad_field_still_gets_only_the_refusal():
    # Owner vs non-owner in both directions: a stranger must not learn anything about the parameters.
    async def main():
        sp = FakeSpawn({"out": b"x"})
        h, _ = setup(sp)
        up = Update(STRANGER, "/buscar umbral=101")
        await h["buscar"](up, Ctx())
        assert [x[0] for x in up.message.replies] == [NOT_ADMIN] and sp.calls == []
    run(main())


def test_admin_with_valid_params_still_runs():
    async def main():
        sp = FakeSpawn({"out": b"x"})
        h, _ = setup(sp)
        up = Update(ADMIN, "/buscar umbral=0 top=10 foco=ia,wp")
        await h["buscar"](up, Ctx())
        await drain(h)
        assert params_of(sp) == "umbral=0 top=10 foco=ia,wp"
    run(main())
