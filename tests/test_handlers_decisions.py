"""Inline decision buttons (jr:<a|d>:<id>): admin-only, stored, message edited, read-only endpoint."""
import asyncio
import json
import urllib.error
import urllib.request

from src.handlers.decisions import DecisionStore, make_decision_handler, serve


class FakeQuery:
    def __init__(self, data, user_id, html="<b>Oferta</b>"):
        self.data = data
        self.from_user = type("U", (), {"id": user_id})()
        self.message = type("M", (), {"text_html": html})()
        self.edits, self.answers = [], []

    async def answer(self, text=None, show_alert=False):
        self.answers.append(text)

    async def edit_message_text(self, text, **kw):
        self.edits.append((text, kw))


def _update(q):
    return type("Up", (), {"callback_query": q})()


def test_admin_press_stores_and_edits(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    handler = make_decision_handler(store, admin_ids={7})
    q = FakeQuery("jr:a:abc123", 7)
    asyncio.run(handler(_update(q), None))
    assert [d["action"] for d in store.since("")] == ["a"]
    text, kw = q.edits[0]
    assert text.startswith("<b>Oferta</b>") and "Aplicar" in text.splitlines()[-1]
    assert kw["parse_mode"] == "HTML" and kw["reply_markup"] is None


def test_discard_label(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    q = FakeQuery("jr:d:abc123", 7)
    asyncio.run(make_decision_handler(store, {7})(_update(q), None))
    assert "Descartada" in q.edits[0][0].splitlines()[-1]


def test_non_admin_and_empty_admin_list_are_rejected(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    for admins in ({7}, set()):
        q = FakeQuery("jr:a:abc123", 99)
        asyncio.run(make_decision_handler(store, admins)(_update(q), None))
        assert store.since("") == [] and q.edits == []


def test_malformed_callback_is_ignored(tmp_path):
    store = DecisionStore(tmp_path / "d.db")
    for data in ("jr:x:abc", "jr:a:", "jr:a:" + "z" * 40, "jr:a:ab c"):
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
