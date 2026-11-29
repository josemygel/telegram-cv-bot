"""RadarRunner with the subprocess faked: no real process, no network."""
import asyncio
import logging
import sys
from datetime import timezone

import pytest

from radar_fakes import FakeSpawn
from src.radar_runner import RadarRunner


def runner(spawn, timeout=5.0):
    return RadarRunner("/some/dir", timeout_s=timeout, python="py", spawn=spawn)


def run(coro):
    return asyncio.run(coro)


def test_spawns_argv_list_with_cwd_and_hardened_env(monkeypatch):
    monkeypatch.setenv("JOB_RADAR_PASS", "visible-to-child")
    for var in ("PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED"):  # the host may already export them
        monkeypatch.delenv(var, raising=False)
    sp = FakeSpawn({"out": b"ok\n"})
    res = run(runner(sp).run(["search", "--params", "umbral=55 top=5"], label="manual"))
    (argv, kw), = sp.calls
    assert argv == ("py", "-m", "radar", "search", "--params", "umbral=55 top=5")  # params = ONE element
    assert kw["cwd"] == "/some/dir"
    assert "shell" not in kw
    assert kw["stdin"] == asyncio.subprocess.DEVNULL
    assert kw["stdout"] == asyncio.subprocess.PIPE and kw["stderr"] == asyncio.subprocess.STDOUT
    assert kw["env"]["PYTHONDONTWRITEBYTECODE"] == "1" and kw["env"]["PYTHONUNBUFFERED"] == "1"
    assert kw["env"]["JOB_RADAR_PASS"] == "visible-to-child"  # inherits the container environment
    assert (res.status, res.returncode) == ("done", 0)


def test_default_python_is_the_running_interpreter():
    assert RadarRunner("/d").python == sys.executable


@pytest.mark.parametrize("rc", [0, 1, 2, 3])
def test_exit_codes_are_reported(rc):
    res = run(runner(FakeSpawn({"rc": rc})).run(["run"]))
    assert (res.status, res.returncode) == ("done", rc)


def test_paro_line_is_extracted_from_output():
    out = b"loading\nPARO: umbral fuera de rango (0-100)\nbye\n"
    res = run(runner(FakeSpawn({"rc": 2, "out": out})).run(["search"]))
    assert res.paro == "PARO: umbral fuera de rango (0-100)"
    assert run(runner(FakeSpawn({"rc": 0, "out": b"fine\n"})).run(["run"])).paro is None


def test_paro_line_is_capped():
    res = run(runner(FakeSpawn({"rc": 2, "out": b"PARO: " + b"x" * 5000 + b"\n"})).run(["run"]))
    assert 0 < len(res.paro) <= 300


def test_output_tail_keeps_only_the_last_1500_chars():
    out = b"A" * 20000 + b"THE-END"
    res = run(runner(FakeSpawn({"out": out})).run(["run"]))
    assert len(res.tail) <= 1500 and res.tail.endswith("THE-END") and "A" in res.tail


def test_undecodable_output_does_not_crash():
    res = run(runner(FakeSpawn({"out": b"\xff\xfe broken \xc3"})).run(["run"]))
    assert res.status == "done"


def test_timeout_kills_the_child_and_frees_the_lock():
    async def main():
        sp = FakeSpawn({"mode": "hang"}, {"out": b"again"})
        r = runner(sp, timeout=0.05)
        res = await r.run(["run"])
        assert res.status == "timeout" and res.returncode is None
        assert sp.procs[0].kill_calls == 1
        assert not r.running
        assert (await r.run(["run"])).status == "done"
    run(main())


def test_spawn_failure_is_an_error_and_frees_the_lock():
    async def main():
        sp = FakeSpawn({}, raises=FileNotFoundError("no python"))
        r = runner(sp)
        res = await r.run(["run"])
        assert res.status == "error" and not r.running
        sp.raises = None
        assert (await r.run(["run"])).status == "done"
    run(main())


def test_read_failure_kills_child_and_frees_the_lock():
    async def main():
        sp = FakeSpawn({"mode": "boom"})
        r = runner(sp)
        res = await r.run(["run"])
        assert res.status == "error" and sp.procs[0].kill_calls == 1 and not r.running
    run(main())


def test_only_one_process_at_a_time():
    async def main():
        sp = FakeSpawn({"mode": "hold"}, {"out": b"x"})
        r = runner(sp)
        first = asyncio.ensure_future(r.run(["run"]))
        await asyncio.sleep(0.01)
        assert r.running
        second = await r.run(["search"])
        assert second.status == "busy" and len(sp.calls) == 1  # refused without spawning
        sp.procs[0].release.set()
        assert (await first).status == "done"
        assert not r.running
        assert (await r.run(["run"])).status == "done" and len(sp.calls) == 2
    run(main())


@pytest.mark.parametrize("first_spec,first_status", [
    ({"rc": 0}, "done"), ({"rc": 2}, "done"), ({"mode": "boom"}, "error"), ({"mode": "hang"}, "timeout"),
])
def test_lock_is_released_after_every_outcome(first_spec, first_status):
    async def main():
        sp = FakeSpawn(first_spec, {"out": b"next"})
        r = runner(sp, timeout=0.05)
        assert (await r.run(["run"])).status == first_status
        assert not r.running
        assert (await r.run(["run"])).status == "done"
    run(main())


def test_cancellation_kills_child_and_releases_lock():
    async def main():
        sp = FakeSpawn({"mode": "hold"})
        r = runner(sp)
        task = asyncio.ensure_future(r.run(["run"]))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert sp.procs[0].kill_calls == 1 and not r.running
    run(main())


def test_event_loop_keeps_running_while_child_is_busy():
    async def main():
        sp = FakeSpawn({"mode": "hang"})
        r = runner(sp, timeout=0.15)
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        t = asyncio.ensure_future(ticker())
        await r.run(["run"])
        t.cancel()
        assert ticks >= 5
    run(main())


def test_last_record_tracks_label_status_and_code():
    async def main():
        r = runner(FakeSpawn({"rc": 3}))
        assert r.last is None
        await r.run(["run"], label="diaria")
        assert (r.last.label, r.last.status, r.last.returncode) == ("diaria", "done", 3)
        assert r.last.finished_at.tzinfo is timezone.utc
        await r.run(["run"], label="x")  # sequential: the record is replaced
        assert r.last.label == "x"
    run(main())


def test_busy_attempt_does_not_overwrite_last():
    async def main():
        sp = FakeSpawn({"mode": "hold"})
        r = runner(sp)
        t = asyncio.ensure_future(r.run(["run"], label="first"))
        await asyncio.sleep(0.01)
        await r.run(["run"], label="second")
        assert r.last is None  # first still running, busy attempt left no trace
        sp.procs[0].release.set()
        await t
        assert r.last.label == "first"
    run(main())


def test_tail_is_logged_but_the_environment_never_is(monkeypatch, caplog):
    monkeypatch.setenv("JOB_RADAR_SECRET_X", "supersecret-123")
    with caplog.at_level(logging.DEBUG):
        run(runner(FakeSpawn({"rc": 2, "out": b"PARO: bad thing\n"})).run(["run"], label="diaria"))
    assert "PARO: bad thing" in caplog.text
    assert "supersecret-123" not in caplog.text and "JOB_RADAR_SECRET_X" not in caplog.text
