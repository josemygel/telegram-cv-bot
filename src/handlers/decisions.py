"""Generic "decision buttons": record what the owner pressed, expose it read-only.

A message sent by an external tool carries two inline buttons with callback data
``jr:a:<id>`` (accept) / ``jr:d:<id>`` (discard). Only ONE process may poll a Telegram bot, so
this bot receives the press, stores it in SQLite and swaps the keyboard for one status button
(the message text is never rewritten, so its formatting and link previews stay as sent).
The external tool later PULLS the decisions from a tiny read-only HTTP endpoint (bearer token).
Nothing is ever executed because of a press: it is only recorded.
"""
from __future__ import annotations

import hmac
import json
import logging
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

log = logging.getLogger(__name__)

_DATA = re.compile(r"^jr:([ad]):([A-Za-z0-9]{1,32})$")
# Status shown after a press. "Aprobada" must not read as already sent: the tool pulls it later.
_LABEL = {"a": "🆗 Aprobada · pendiente de enviar", "d": "🗑️ Descartada"}
_TS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"  # fixed width, so string order == chronological order


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class DecisionStore:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("CREATE TABLE IF NOT EXISTS decisions (id TEXT, action TEXT, ts TEXT)")

    def add(self, item_id: str, action: str, ts: str | None = None) -> None:
        with self._lock:
            if ts is None:
                ts = self._next_ts()
            self._db.execute("INSERT INTO decisions VALUES (?,?,?)", (item_id, action, ts))
            self._db.commit()

    def _next_ts(self) -> str:
        """UTC now, forced strictly above the newest stored ts so ties never reorder or hide rows."""
        now = _utc_now()
        last = self._db.execute("SELECT MAX(ts) FROM decisions").fetchone()[0]
        if last:
            try:
                prev = datetime.strptime(last, _TS_FORMAT).replace(tzinfo=timezone.utc)
                if now <= prev:
                    now = prev + timedelta(microseconds=1)
            except ValueError:
                pass  # a legacy/foreign ts format: just use the clock
        return now.strftime(_TS_FORMAT)

    def since(self, ts: str) -> list[dict]:
        """Rows with ts strictly greater than `ts`, oldest first. A repeated press on the same id is
        kept as history; because rows are ordered, a consumer folding them ends on the latest one."""
        with self._lock:
            rows = self._db.execute(
                "SELECT id, action, ts FROM decisions WHERE ts>? ORDER BY ts, rowid", (ts,)).fetchall()
        return [{"id": r[0], "action": r[1], "ts": r[2]} for r in rows]


def is_admin(user_id: int, admin_ids) -> bool:
    """Strict admin check shared by the owner-only features: an EMPTY set means nobody.

    Unlike the open-when-empty check used by the training commands, here a missing configuration must
    never grant access (the decision buttons and the radar commands act on the owner's behalf).
    """
    return user_id in admin_ids


def make_decision_handler(store: DecisionStore, admin_ids: set[int]):
    async def on_decision(update, context):
        q = update.callback_query
        if (q.data or "").startswith("jr:x:"):  # the status button itself: nothing to record
            await q.answer()
            return
        m = _DATA.match(q.data or "")
        if not m or not is_admin(q.from_user.id, admin_ids):
            await q.answer()
            return
        action, item_id = m.groups()
        store.add(item_id, action)
        await q.answer("Registrado")
        # Only the keyboard changes; re-rendering the text could drop formatting or re-enable previews.
        status = InlineKeyboardMarkup([[InlineKeyboardButton(_LABEL[action], callback_data=f"jr:x:{item_id}")]])
        await q.edit_message_reply_markup(reply_markup=status)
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


def try_serve(store: DecisionStore, host: str, port: int, token: str) -> ThreadingHTTPServer | None:
    """Start the endpoint without ever blocking bot startup.

    Returns None when disabled (empty token) or when the bind fails (e.g. port in use); in the
    latter case presses are still recorded, only the pull endpoint is off.
    """
    if not token:
        return None
    try:
        return serve(store, host, port, token)
    except OSError as e:
        log.warning("Decisions endpoint disabled: could not bind %s:%s (%s). Presses are still recorded.",
                    host, port, e)
        return None
