"""0.66: a request that waited is not a worker that hung.

Until 0.66 the watchdog killed a worker whenever any request on it passed its
deadline, and a deadline runs from submission -- so a health ping or a check
of the folder on screen, queued behind a listing or a walk that was working,
killed the worker that was doing the work. Three of those in a minute marked
the volume unreachable, which was the folder vanishing in the middle of a
copy. These hold the new line: the worker says when it starts a request; one
that never started is answered as having waited, and only a running request
that goes quiet, or a worker that is not reading its queue at all, ends the
process.
"""

from __future__ import annotations

import time

import pytest

from app.io.pool import WorkerPool
from app.io.protocol import Op, Reply, Status
from tests.test_io import Sink


@pytest.fixture
def pool():
    instance = WorkerPool()
    try:
        yield instance
    finally:
        instance.shutdown()


def pid_of(pool, path) -> int:
    sink = Sink()
    pool.submit(Op.PING, path, timeout=10, handler=sink)
    reply = sink.settle()
    assert reply.status is Status.OK
    return reply.payload["pid"]


def test_a_request_queued_behind_working_one_waits_and_kills_nothing(pool, tmp_path):
    before = pid_of(pool, str(tmp_path))

    working = Sink()
    pool.submit(Op.STALL, str(tmp_path), timeout=30, handler=working,
                args={"seconds": 2.5})
    time.sleep(0.3)
    behind = Sink()
    started = time.monotonic()
    pool.submit(Op.PING, str(tmp_path), timeout=0.5, handler=behind)

    reply = behind.settle(timeout=10)
    assert reply.status is Status.TIMEOUT
    assert reply.waited, "a request that never started was reported as a hang"
    assert time.monotonic() - started < 2.0

    # The request it waited behind is untouched and finishes ...
    assert working.settle(timeout=15).status is Status.OK
    # ... in the same process, which nobody killed.
    assert pid_of(pool, str(tmp_path)) == before


def test_the_withdrawn_request_is_answered_exactly_once(pool, tmp_path):
    working = Sink()
    pool.submit(Op.STALL, str(tmp_path), timeout=30, handler=working,
                args={"seconds": 1.5})
    time.sleep(0.2)
    behind = Sink()
    pool.submit(Op.PING, str(tmp_path), timeout=0.3, handler=behind)
    assert behind.settle(timeout=10).waited
    assert working.settle(timeout=15).status is Status.OK
    time.sleep(0.5)   # the worker reaches it, finds it withdrawn, says so
    assert behind.replies.empty(), "the caller heard about it a second time"


def test_a_running_request_that_goes_quiet_is_still_a_hang(pool, tmp_path):
    before = pid_of(pool, str(tmp_path))
    wedged = Sink()
    pool.submit(Op.STALL, str(tmp_path), timeout=0.5, handler=wedged)
    reply = wedged.settle(timeout=15)
    assert reply.status is Status.TIMEOUT and not reply.waited
    assert pid_of(pool, str(tmp_path)) != before


def test_many_waits_never_mark_the_volume_unreachable(pool, tmp_path):
    """The RESTART_LIMIT path: three kills in a minute used to be three
    checks that waited."""
    working = Sink()
    pool.submit(Op.STALL, str(tmp_path), timeout=30, handler=working,
                args={"seconds": 3})
    time.sleep(0.2)
    waits = [Sink() for _ in range(5)]
    for sink in waits:
        pool.submit(Op.LIST, str(tmp_path), timeout=0.3, handler=sink)
    for sink in waits:
        assert sink.settle(timeout=10).waited
    assert working.settle(timeout=15).status is Status.OK
    after = Sink()
    pool.submit(Op.LIST, str(tmp_path), timeout=10, handler=after)
    assert after.settle().status is Status.OK


# ------------------------------------------------------------------ callers

def test_health_reads_a_wait_as_slow_not_down():
    pytest.importorskip("PySide6")
    from app.core import health
    from app.core.config import Config
    from tests.test_health import DRIVES, Bridge

    bridge = Bridge()
    watcher = health.ShareHealth(bridge, Config({}))
    watcher.watch("S:\\Jobs", DRIVES)
    _op, _path, on_reply = bridge.sent[-1]
    on_reply(Reply(1, Status.TIMEOUT, waited=True))
    reading = watcher.reading("S:")
    assert reading.latest is not None
    assert reading.last_down is None


def _share_pane():
    pytest.importorskip("PySide6")
    from app.core.config import Config
    from app.core.pane import Pane
    from tests.test_live import FakeBridge, row

    bridge = FakeBridge()
    core = Pane(bridge, Config({"left.path": r"\\server\share\Jobs"}), "left")
    core.refresh()
    bridge.answer(bridge.listings()[-1], [row("a.dwg"), row("b.dwg")])
    return core, bridge


def test_a_check_that_waited_does_not_draw_the_rows_as_old():
    core, bridge = _share_pane()
    assert core.check(now=core.current.check_after + 1)
    request_id = bridge.listings()[-1]
    bridge.sent[request_id - 1]["handler"](
        Reply(request_id, Status.TIMEOUT, waited=True))
    assert not core.current.stale
    assert len(core.current.model.everything()) == 2


def test_a_listing_somebody_asked_for_that_waited_says_busy():
    core, bridge = _share_pane()
    core.refresh()
    request_id = bridge.listings()[-1]
    bridge.sent[request_id - 1]["handler"](
        Reply(request_id, Status.TIMEOUT, waited=True))
    assert not core.current.stale
    assert "busy" in core.current.status_text


def test_coming_back_to_the_window_keeps_a_failure_back_off():
    core, _bridge = _share_pane()
    core.current.check_failures = 2
    core.current.check_after = time.monotonic() + 100
    core.check_soon()
    assert core.current.check_after > time.monotonic() + 50
    core.current.check_failures = 0
    core.check_soon()
    # Due at once, so the check went out and the next one is scheduled from it.
    assert core.current.request_id is not None


# ---------------------------------------------------------------- clipboard

def test_no_paths_on_the_clipboard_means_the_data_is_never_opened(monkeypatch):
    pytest.importorskip("PySide6")
    from types import SimpleNamespace

    from app.core import clipboard as module

    asked = []

    class Board:
        dataChanged = SimpleNamespace(connect=lambda handler: None)

        def mimeData(self):  # noqa: N802 - Qt naming
            asked.append(1)
            return None

    board = Board()
    monkeypatch.setattr(module, "QGuiApplication",
                        SimpleNamespace(clipboard=lambda: board))
    monkeypatch.setattr(module, "available",
                        lambda name: name == module.VIRTUAL_FILES_NAME)
    made = module.Clipboard()
    assert made.contents() == ([], False)
    assert made.has_files() is True
    assert made.has_virtual() is True
    assert asked == [], "Remote Desktop's helper would have been asked"



def test_an_empty_windows_list_is_not_believed(monkeypatch):
    """The release runner: no interactive desktop, so Windows' list of formats
    says nothing while Qt holds what was just set. A no from Windows must fall
    back to Qt, or a copy made here reads back as nothing."""
    pytest.importorskip("PySide6")
    from types import SimpleNamespace

    from app.core import clipboard as module
    from PySide6.QtCore import QMimeData, QUrl

    class Board:
        dataChanged = SimpleNamespace(connect=lambda handler: None)

        def __init__(self):
            self.data = QMimeData()
            self.data.setUrls([QUrl.fromLocalFile("C:\\Jobs\\one.txt")])

        def mimeData(self):  # noqa: N802 - Qt naming
            return self.data

    board = Board()
    monkeypatch.setattr(module, "QGuiApplication",
                        SimpleNamespace(clipboard=lambda: board))
    monkeypatch.setattr(module, "available", lambda name: False)
    made = module.Clipboard()
    found, _cut = made.contents()
    assert [item.lower() for item in found] == ["c:\\jobs\\one.txt"]
    assert made.has_files() is True
    assert made.has_virtual() is False
