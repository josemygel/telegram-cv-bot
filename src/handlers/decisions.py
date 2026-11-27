"""Generic "decision buttons": record what the owner pressed, expose it read-only.

A message sent by an external tool carries two inline buttons with callback data
``jr:a:<id>`` (accept) / ``jr:d:<id>`` (discard). Only ONE process may poll a Telegram bot, so
this bot receives the press, stores it in SQLite and edits the message to show the new state.
The external tool later PULLS the decisions from a tiny read-only HTTP endpoint (bearer token).
Nothing is ever executed because of a press: it is only recorded.
"""
from __future__ import annotations

import hmac
import json
import re
import sqlite3
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

_DATA = re.compile(r"^jr:([ad]):([A-Za-z0-9]{1,32})$")
_LABEL = {"a": "✅ Aplicar", "d": "🗑️ Descartada"}


class DecisionStore:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("CREATE TABLE IF NOT EXISTS decisions (id TEXT, action TEXT, ts TEXT)")

    def add(self, item_id: str, action: str, ts: str | None = None) -> None:
        with self._lock:
            self._db.execute("INSERT INTO decisions VALUES (?,?,?)",
                             (item_id, action, ts or datetime.now().isoformat(timespec="seconds")))
            self._db.commit()

    def since(self, ts: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT id, action, ts FROM decisions WHERE ts>? ORDER BY ts", (ts,)).fetchall()
        return [{"id": r[0], "action": r[1], "ts": r[2]} for r in rows]


def make_decision_handler(store: DecisionStore, admin_ids: set[int]):
    async def on_decision(update, context):
        q = update.callback_query
        m = _DATA.match(q.data or "")
        # Unlike the open-when-empty admin check used elsewhere, an empty list means NOBODY here.
        if not m or q.from_user.id not in admin_ids:
            await q.answer()
            return
        action, item_id = m.groups()
        store.add(item_id, action)
        await q.answer("Registrado")
        await q.edit_message_text(f"{q.message.text_html}\n\n{_LABEL[action]}", parse_mode="HTML", reply_markup=None)
    return on_decision


def serve(store: DecisionStore, host: str, port: int, token: str) -> ThreadingHTTPServer:
    """GET /decisions?since=<iso ts> with 'Authorization: Bearer <token>'. Runs in a daemon thread."""
    if not token:
        raise ValueError("a non-empty token is required to expose decisions")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            sent = self.headers.get("Authorization", "")
            if not hmac.compare_digest(sent, f"Bearer {token}"):
                return self._reply(401, {"error": "unauthorized"})
            url = urlparse(self.path)
            if url.path != "/decisions":
                return self._reply(404, {"error": "not found"})
            since = parse_qs(url.query).get("since", [""])[0]
            self._reply(200, store.since(since))

        def _reply(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):  # keep tokens/paths out of the logs
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
