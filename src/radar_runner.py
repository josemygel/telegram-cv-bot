"""Run an external search tool (``python -m radar ...``) as a child process, one at a time.

The tool is a black box that lives OUTSIDE this repository (it is deployed inside the image under
``extras/``). This module only knows how to launch it safely:

* argv list, never a shell string: user text can never be interpreted by a shell;
* ``cwd`` = the tool's folder, the container environment inherited (that is how the tool gets its
  token and settings; the environment is never logged);
* ``PYTHONDONTWRITEBYTECODE=1`` / ``PYTHONUNBUFFERED=1`` so a read-only root filesystem never breaks
  the child and its output is not held back;
* a hard timeout (the child is killed), a lock so only ONE child runs at a time, and output captured
  through a bounded tail so a chatty child cannot grow memory.

Nothing here writes to disk: no log files, only the standard logger.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone

log = logging.getLogger(__name__)

TAIL_CHARS = 1500       # what is kept for logs
_TAIL_BYTES = 8192      # raw bytes kept while reading (enough to find a PARO line near the end)
PARO_MAX_CHARS = 300
_READ_CHUNK = 4096


@dataclass(frozen=True)
class RadarResult:
    """status: done (the child exited, see returncode) | timeout | error | busy."""
    status: str
    returncode: int | None = None
    tail: str = ""
    paro: str | None = None


@dataclass(frozen=True)
class RunRecord:
    label: str
    status: str
    returncode: int | None
    finished_at: datetime


def _find_paro(text: str) -> str | None:
    """Last line starting with ``PARO:`` (the tool's own one-line explanation of why it stopped)."""
    for line in reversed(text.splitlines()):
        if line.startswith("PARO:"):
            return line[:PARO_MAX_CHARS]
    return None


class RadarRunner:
    def __init__(self, radar_dir: str, timeout_s: float = 300, python: str | None = None, spawn=None):
        self.radar_dir = radar_dir
        self.timeout_s = timeout_s
        self.python = python or sys.executable
        self._spawn = spawn or asyncio.create_subprocess_exec  # injectable: tests never start a process
        self._lock = asyncio.Lock()
        self.last: RunRecord | None = None

    @property
    def running(self) -> bool:
        return self._lock.locked()

    def _child_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        return env

    async def run(self, args: list[str], label: str = "") -> RadarResult:
        """Run ``python -m radar <args>``. Returns a ``busy`` result at once if a child is running."""
        # No await between the check and the acquire: in a single event loop this is atomic.
        if self._lock.locked():
            return RadarResult("busy")
        async with self._lock:
            result = await self._run_locked(args, label)
            self.last = RunRecord(label, result.status, result.returncode, datetime.now(timezone.utc))
            return result

    async def _run_locked(self, args: list[str], label: str) -> RadarResult:
        argv = [self.python, "-m", "radar", *args]
        proc = None
        try:
            proc = await self._spawn(
                *argv, cwd=self.radar_dir, env=self._child_env(),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            buf = bytearray()
            try:
                rc = await asyncio.wait_for(self._collect(proc, buf), self.timeout_s)
            except asyncio.TimeoutError:
                text = self._decode(buf)
                log.warning("radar %s: timeout after %ss, killing the child. tail=%r",
                            label, self.timeout_s, text[-TAIL_CHARS:])
                return RadarResult("timeout", None, text[-TAIL_CHARS:], _find_paro(text))
            text = self._decode(buf)
            log.info("radar %s: exit code %s. tail=%r", label, rc, text[-TAIL_CHARS:])
            # PARO is searched in the larger buffer: a long line must not lose its prefix to the log tail.
            return RadarResult("done", rc, text[-TAIL_CHARS:], _find_paro(text))
        except asyncio.CancelledError:
            raise  # the finally below still kills the child
        except Exception as exc:  # noqa: BLE001 - spawn failure, broken pipe...: report, never crash the bot
            log.warning("radar %s: could not run (%s: %s)", label, type(exc).__name__, exc)
            return RadarResult("error", None, "")
        finally:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass  # already gone
                except Exception:  # noqa: BLE001
                    log.exception("radar %s: could not kill the child", label)
                try:  # reap it so no zombie is left behind; bounded so a stuck child cannot hold the lock
                    await asyncio.wait_for(proc.wait(), 5)
                except Exception:  # noqa: BLE001
                    pass

    async def _collect(self, proc, buf: bytearray) -> int:
        """Drain stdout keeping only the last bytes, then reap the child."""
        while True:
            chunk = await proc.stdout.read(_READ_CHUNK)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > _TAIL_BYTES:
                del buf[:-_TAIL_BYTES]
        return await proc.wait()

    @staticmethod
    def _decode(buf: bytearray) -> str:
        return bytes(buf).decode("utf-8", errors="replace")
