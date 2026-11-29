"""Fakes for the radar subprocess: no real process is ever started."""
import asyncio


class FakeStream:
    def __init__(self, proc):
        self.p, self.sent = proc, False

    async def read(self, n=-1):
        p = self.p
        if p.mode == "boom":
            raise RuntimeError("pipe broke")
        if p.mode in ("hang", "hold"):
            waits = [asyncio.ensure_future(p.killed.wait())]
            if p.mode == "hold":
                waits.append(asyncio.ensure_future(p.release.wait()))
            try:
                _, pending = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for w in waits:
                    w.cancel()
        if p.killed.is_set() or self.sent:
            return b""
        self.sent = True
        return p.out


class FakeProc:
    def __init__(self, rc=0, out=b"", mode="normal"):
        self.rc, self.out, self.mode = rc, out, mode
        self.returncode = None
        self.killed, self.release = asyncio.Event(), asyncio.Event()
        self.kill_calls = 0
        self.stdout = FakeStream(self)

    async def wait(self):
        if self.returncode is None:
            self.returncode = self.rc
        return self.returncode

    def kill(self):
        self.kill_calls += 1
        self.returncode = -9
        self.killed.set()


class FakeSpawn:
    """Stands in for asyncio.create_subprocess_exec; one scripted proc per call (the last one repeats)."""

    def __init__(self, *procs, raises=None):
        self.script, self.calls, self.procs, self.raises = list(procs), [], [], raises

    async def __call__(self, *argv, **kw):
        self.calls.append((argv, kw))
        if self.raises:
            raise self.raises
        spec = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        proc = FakeProc(**spec)
        self.procs.append(proc)
        return proc
