"""Inline decision buttons (jr:<a|d>:<id>): admin-only, stored, keyboard swapped, read-only endpoint."""
import asyncio
import json
import re
import socket
import urllib.error
import urllib.request

from src.handlers.decisions import DecisionStore, make_decision_handler, serve, try_serve


class FakeQuery:
    def __init__(self, data, user_id, html="<b>Oferta</b>"):
        self.data = data
        self.from_user = type("U", (), {"id": user_id})()
        self.message = type("M", (), {"text_html": html})()
        self.markups, self.edits, self.answers = [], [], []

    async def answer(self, text=None, show_alert=False):
        self.answers.append(text)

    async def edit_message_reply_markup(self, reply_markup=None):
        self.markups.append(reply_markup)

    async def edit_message_text(self, text, **kw):  # must never be used: it would re-render the text
        self.edits.append((text, kw))


def _update(q):
    return type("Up", (), {"callback_query": q})()


def _buttons(markup):
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def test_admin_press_stores_and_replaces_keyboard_only(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    q = FakeQuery("jr:a:abc123", 7)
    asyncio.run(make_decision_handler(store, admin_ids={7})(_update(q), None))
    assert [d["action"] for d in store.since("")] == ["a"]
    assert q.edits == []  # the message text is left untouched
    assert _buttons(q.markups[0]) == [("🆗 Aprobada · pendiente de enviar", "jr:x:abc123")]


def test_discard_status_button(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    q = FakeQuery("jr:d:abc123", 7)
    asyncio.run(make_decision_handler(store, {7})(_update(q), None))
    assert q.edits == []
    assert _buttons(q.markups[0]) == [("🗑️ Descartada", "jr:x:abc123")]


def test_no_post_press_state_reads_as_sent():
    import inspect
    from src.handlers import decisions
    assert "Aplicar" not in inspect.getsource(decisions).replace("jr:a", "")


def test_status_button_press_is_quiet_and_records_nothing(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    for uid in (7, 99):
        q = FakeQuery("jr:x:abc123", uid)
        asyncio.run(make_decision_handler(store, {7})(_update(q), None))
        assert store.since("") == [] and q.markups == [] and q.edits == []
        assert q.answers == [None]


def test_non_admin_and_empty_admin_list_are_rejected(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    for admins in ({7}, set()):
        q = FakeQuery("jr:a:abc123", 99)
        asyncio.run(make_decision_handler(store, admins)(_update(q), None))
        assert store.since("") == [] and q.edits == [] and q.markups == []


def test_malformed_callback_is_ignored(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    for data in ("jr:q:abc", "jr:a:", "jr:a:" + "z" * 40, "jr:a:ab c"):
        q = FakeQuery(data, 7)
        asyncio.run(make_decision_handler(store, {7})(_update(q), None))
    assert store.since("") == []


def test_since_filters_by_timestamp(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    store.add("a1", "a", "2026-11-27T09:00:00")
    store.add("b2", "d", "2026-11-27T10:00:00")
    assert [d["id"] for d in store.since("2026-11-27T09:00:00")] == ["b2"]


def _get(url, token=None):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    return urllib.request.urlopen(req, timeout=5)


def test_endpoint_requires_token_and_returns_decisions(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    store.add("a1", "a", "2026-11-27T09:00:00")
    server = serve(store, "127.0.0.1", 0, token="s3cret")
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        for tok in (None, "wrong"):
            try:
                _get(f"{base}/decisions?since=", tok)
                assert False, "must reject"
            except urllib.error.HTTPError as e:
                assert e.code == 401
        body = json.loads(_get(f"{base}/decisions?since=", "s3cret").read())
        assert body == [{"id": "a1", "action": "a", "ts": "2026-11-27T09:00:00"}]
        try:
            _get(f"{base}/other", "s3cret")
            assert False
        except urllib.error.HTTPError as e:
            assert e.code == 404
    finally:
        server.shutdown()


def test_serve_refuses_empty_token(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    try:
        serve(store, "127.0.0.1", 0, token="")
        assert False
    except ValueError:
        pass


_TS = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z$")


def test_timestamps_are_fixed_width_utc_with_microseconds(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    store.add("a1", "a")
    assert _TS.match(store.since("")[0]["ts"])


def test_same_second_decisions_are_both_returned_in_order(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    for i in range(5):
        store.add(f"id{i}", "a")
    rows = store.since("")
    assert [r["id"] for r in rows] == [f"id{i}" for i in range(5)]
    assert len({r["ts"] for r in rows}) == 5 and [r["ts"] for r in rows] == sorted(r["ts"] for r in rows)
    # A consumer that remembers the max ts it saw receives only newer rows, strictly greater.
    assert store.since(rows[2]["ts"]) == rows[3:]
    assert store.since(rows[-1]["ts"]) == []


def test_duplicate_press_is_recorded_and_latest_comes_last(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    handler = make_decision_handler(store, {7})
    asyncio.run(handler(_update(FakeQuery("jr:a:abc123", 7)), None))
    asyncio.run(handler(_update(FakeQuery("jr:d:abc123", 7)), None))  # e.g. second device
    rows = store.since("")
    assert [(r["id"], r["action"]) for r in rows] == [("abc123", "a"), ("abc123", "d")]
    # A consumer folding rows in order ends on the latest decision.
    final = {r["id"]: r["action"] for r in rows}
    assert final == {"abc123": "d"}


def test_try_serve_survives_port_in_use(tmp_path, caplog):
    store = DecisionStore(tmp_path / "d.db")
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    try:
        with caplog.at_level("WARNING"):
            assert try_serve(store, "127.0.0.1", busy.getsockname()[1], "tok") is None
        assert "decisions" in caplog.text.lower()
    finally:
        busy.close()
    # Presses are still recorded with the endpoint off.
    q = FakeQuery("jr:a:abc123", 7)
    asyncio.run(make_decision_handler(store, {7})(_update(q), None))
    assert len(store.since("")) == 1


def test_try_serve_is_off_without_token(tmp_path):
    assert try_serve(DecisionStore(tmp_path / "d.db"), "127.0.0.1", 0, "") is None


def test_endpoint_since_filters_and_returns_list(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    store.add("a1", "a")
    first = store.since("")[0]["ts"]
    store.add("b2", "d")
    server = serve(store, "127.0.0.1", 0, token="s3cret")
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert [d["id"] for d in json.loads(_get(f"{base}/decisions?since={first}", "s3cret").read())] == ["b2"]
        assert [d["id"] for d in json.loads(_get(f"{base}/decisions", "s3cret").read())] == ["a1", "b2"]
    finally:
        server.shutdown()
