import asyncio
import subprocess
import sys
import threading
import time

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from phonectl import cli, ocr, server
from phonectl.device import WIFI_HELP

# What Vision answered after the cache files were deleted, and another failure of the same runtime.
CACHE_LOST = ('TextRecognition.CRImageReaderError.e5rtError("e5rt_execution_stream_operation_create_precompiled_'
              'compute_operation_with_options call failed", 13)')
ENGINE_BUSY = 'TextRecognition.CRImageReaderError.e5rtError("e5rt_execution_stream_execute_sync call failed", 11)'


@pytest.mark.parametrize("error, lost", [(CACHE_LOST, True), (ENGINE_BUSY, False), ("bad image", False)])
def test_only_a_lost_cache_counts_as_one(error, lost):
    failure = ocr._failure(error)
    assert isinstance(failure, ocr.ModelCacheError) is lost
    assert error in str(failure)


@pytest.mark.parametrize("code, stderr, said", [
    (1, b"Traceback\nRuntimeError: disk full\n}", r"exit status 1\): Traceback\nRuntimeError: disk full"),
    (-9, b"", r"exit status -9\): no output"),
])
def test_failed_rebuild_says_why(monkeypatch, code, stderr, said):
    monkeypatch.setattr(ocr.subprocess, "run", lambda args, **k: subprocess.CompletedProcess(args, code, b"", stderr))
    with pytest.raises(RuntimeError, match=said):
        ocr.rebuild_model_cache(b"png")


def test_rebuild_runs_under_the_same_executable_name(monkeypatch):
    """The cache is per executable name."""
    calls = []

    def run(args, input, **kwargs):
        calls.append((args, input))
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(ocr.subprocess, "run", run)
    ocr.rebuild_model_cache(b"png")
    assert calls == [([sys.executable, "-m", "phonectl.ocr"], b"png")]


@pytest.fixture
def phone(monkeypatch):
    """A phone whose screen changes during the rebuild, on a server that has lost its model cache."""

    class Phone:
        screen = "before"
        lost = True
        rebuilds = 0
        finish = threading.Event()  # the rebuild takes until this is set

    async def shot():
        return Phone.screen, 300, 300

    def recognize(png, w, h, find=""):
        if Phone.lost:
            raise ocr.ModelCacheError("lost")
        return [{"t": png, "x": 150, "y": 150, "w": 30, "h": 30}] if find in png else []

    def rebuild(png):
        Phone.rebuilds += 1
        assert Phone.finish.wait(10)
        Phone.screen, Phone.lost = "after", False

    monkeypatch.setattr(server, "_native_png", shot)
    monkeypatch.setattr(server, "recognize", recognize)
    monkeypatch.setattr(server, "rebuild_model_cache", rebuild)
    monkeypatch.setattr(server, "_rebuild", None)
    return Phone


def test_after_a_rebuild_the_screen_is_read_afresh(phone):
    phone.finish.set()
    assert [l["t"] for l in asyncio.run(server._read_lines())] == ["after"]


def test_wait_for_text_to_go_judges_the_screen_after_the_rebuild(phone):
    phone.finish.set()
    assert asyncio.run(server._wait_lines("before", 0, gone=True)) == []


def test_call_that_waited_in_line_answers_in_time_and_the_next_joins_the_rebuild(phone):
    async def calls():
        server._asked.set(time.monotonic() - server.REBUILD_ANSWER_S)  # all its time went by in line
        with pytest.raises(RuntimeError, match="being rebuilt.*Call again"):
            await server._read_lines()
        server._asked.set(time.monotonic())
        asyncio.get_running_loop().call_later(0.1, phone.finish.set)
        return await server._read_lines()

    assert [l["t"] for l in asyncio.run(calls())] == ["after"]
    assert phone.rebuilds == 1


def test_nothing_is_tapped_after_a_rebuild(phone, monkeypatch):
    taps = []

    async def tap(*a):
        taps.append(a)

    monkeypatch.setattr(server, "_do_tap", tap)
    phone.finish.set()
    with pytest.raises(ToolError, match="nothing was tapped"):
        asyncio.run(server.mcp.call_tool("tap_text", {"text": "after", "screenshot": False}))
    assert taps == []
    asyncio.run(server.mcp.call_tool("tap_text", {"text": "after", "screenshot": False}))
    assert len(taps) == 1


def test_failure_after_the_call_answered_reaches_the_next_call(phone, monkeypatch):
    def fail(png):
        phone.rebuilds += 1
        raise RuntimeError(f"exit status 37 ({phone.rebuilds})")

    monkeypatch.setattr(server, "rebuild_model_cache", fail)

    async def calls():
        server._asked.set(time.monotonic() - server.REBUILD_ANSWER_S)
        with pytest.raises(RuntimeError, match="being rebuilt"):
            await server._read_lines()
        await asyncio.wait({server._rebuild})
        for n in (1, 2):  # the one it missed, then one of its own
            server._asked.set(time.monotonic())
            with pytest.raises(RuntimeError, match=rf"exit status 37 \({n}\)"):
                await server._read_lines()

    asyncio.run(calls())


def test_call_gets_the_result_of_the_rebuild_it_waited_for(phone, monkeypatch):
    def fail(png):
        phone.finish.wait(10)
        raise RuntimeError("exit status 37")

    monkeypatch.setattr(server, "rebuild_model_cache", fail)

    async def calls():
        first = asyncio.create_task(server._read_lines())
        while server._rebuild is None:
            await asyncio.sleep(0.01)
        # Another call replaces the rebuild in the moment between its end and first going on.
        newer = asyncio.get_running_loop().create_future()
        server._rebuild.add_done_callback(lambda _: setattr(server, "_rebuild", newer))
        phone.finish.set()
        with pytest.raises(RuntimeError, match="exit status 37"):
            await first
        assert server._rebuild is newer

    asyncio.run(calls())


@pytest.mark.parametrize("status, headline, help_shown", [
    ("use: in use by phone: connected\nphone: unavailable (timed out)", "neither on USB nor reachable", 1),
    ("server: x\nphone: unavailable (timed out)", "neither on USB nor reachable", 1),
    (f"server: x\nphone: unavailable (phone not found. {WIFI_HELP})", "neither on USB nor reachable", 1),
    ("FileNotFoundError: lsof", "the server did not report the phone", 0),
])
def test_doctor_gives_the_wifi_help_once(monkeypatch, tmp_path, capsys, status, headline, help_shown):
    async def nothing():
        return []

    async def answer(srv, url):
        return status

    token = tmp_path / "token"
    token.write_text("t")
    monkeypatch.setattr("pymobiledevice3.usbmux.list_devices", nothing)
    monkeypatch.setattr(cli, "_port_open", lambda *a: True)
    monkeypatch.setattr(cli, "_use_service_env", lambda: None)
    monkeypatch.setattr(server, "TOKEN_PATH", token)
    monkeypatch.setattr(cli, "_server_settings", lambda: server)
    monkeypatch.setattr(cli, "_server_status", answer)
    asyncio.run(cli._doctor(False))
    out = capsys.readouterr().out
    assert headline in out
    assert out.count(WIFI_HELP) == help_shown
