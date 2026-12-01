"""0.64: a tab dragged from one pane's strip onto the other pane goes there --
moved, or copied with Ctrl -- with its folder, its history and its lock."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app.core.config import Config  # noqa: E402
from app.core.pane import Pane  # noqa: E402
from tests.test_tabs import FakeBridge  # noqa: E402
from tests.test_window import LEFT, RIGHT, window  # noqa: E402,F401


@pytest.fixture
def two():
    bridge = FakeBridge()
    config = Config({"left.path": "C:\\Jobs", "right.path": "D:\\Archive"})
    return Pane(bridge, config, "left"), Pane(bridge, config, "right"), bridge


def test_a_taken_tab_arrives_with_its_history_and_lock(two):
    left, right, _bridge = two
    left.navigate("C:\\Jobs\\A")
    left.navigate("C:\\Jobs\\A\\B")
    left.go_back()
    left.open_tab("C:\\Other")
    left.set_locked(0, True)
    state = left.take_tab(0)
    assert state is not None and len(left.tabs) == 1
    assert left.current.path == "C:\\Other"
    assert right.receive_tab(state, 0)
    arrived = right.tabs[0]
    assert right.current is arrived
    assert arrived.path == "C:\\Jobs\\A"
    assert arrived.locked
    assert arrived.history[-1] == "C:\\Jobs\\A\\B" and arrived.can_go_forward is False


def test_the_last_tab_is_never_taken(two):
    left, _right, _bridge = two
    assert left.take_tab(0) is None
    assert len(left.tabs) == 1


def test_taking_a_tab_before_the_current_one_keeps_the_current_one(two):
    left, _right, _bridge = two
    left.open_tab("C:\\B")
    left.open_tab("C:\\C")
    assert left.current.path == "C:\\C"
    left.take_tab(0)
    assert left.current.path == "C:\\C"


def test_a_taken_tab_stops_its_listing(two):
    left, _right, bridge = two
    left.open_tab("C:\\Slow")
    in_flight = left.current.request_id
    assert in_flight is not None
    left.take_tab(1)
    assert in_flight in bridge.cancelled


def _mouse(widget, kind, point, buttons, modifiers=Qt.NoModifier):
    local = QPointF(point)
    glob = QPointF(widget.mapToGlobal(point))
    button = Qt.LeftButton
    event = QMouseEvent(kind, local, glob, button, buttons, modifiers)
    QApplication.sendEvent(widget, event)


def _drag_tab(window, index, onto, modifiers=Qt.NoModifier):
    """Press a tab in the left strip and let go over a point on the right
    pane, through the same events Qt delivers."""
    from PySide6.QtCore import QEvent

    strip = window._widgets[0]._tabs
    start = strip.tabRect(index).center()
    _mouse(strip, QEvent.MouseButtonPress, start, Qt.LeftButton, modifiers)
    target = window._widgets[1]
    glob = target.mapToGlobal(onto)
    end = strip.mapFromGlobal(glob)
    _mouse(strip, QEvent.MouseMove, end, Qt.LeftButton, modifiers)
    _mouse(strip, QEvent.MouseButtonRelease, end, Qt.NoButton, modifiers)
    QApplication.processEvents()


def test_dragging_a_tab_onto_the_other_pane_moves_it(window):  # noqa: F811
    left, right = window._panes
    left.open_tab("C:\\Jobs\\Second")
    QApplication.processEvents()
    window._widgets[0]._tabs.setCurrentIndex(1)
    QApplication.processEvents()
    middle = window._widgets[1].rect().center()
    _drag_tab(window, 1, middle)
    assert [tab.path for tab in left.tabs] == [LEFT]
    assert [tab.path for tab in right.tabs] == [RIGHT, "C:\\Jobs\\Second"]
    assert right.current.path == "C:\\Jobs\\Second"
    assert window._current_pane() is right


def test_ctrl_leaves_a_copy_behind(window):  # noqa: F811
    left, right = window._panes
    left.open_tab("C:\\Jobs\\Second")
    QApplication.processEvents()
    window._widgets[0]._tabs.setCurrentIndex(1)
    QApplication.processEvents()
    _drag_tab(window, 1, window._widgets[1].rect().center(), Qt.ControlModifier)
    assert len(left.tabs) == 2
    assert right.tabs[-1].path == "C:\\Jobs\\Second"


def test_the_only_tab_is_copied_not_moved(window):  # noqa: F811
    left, right = window._panes
    _drag_tab(window, 0, window._widgets[1].rect().center())
    assert [tab.path for tab in left.tabs] == [LEFT]
    assert [tab.path for tab in right.tabs] == [RIGHT, LEFT]


def test_letting_go_on_its_own_pane_does_nothing(window):  # noqa: F811
    from PySide6.QtCore import QEvent

    left, right = window._panes
    left.open_tab("C:\\Jobs\\Second")
    QApplication.processEvents()
    strip = window._widgets[0]._tabs
    start = strip.tabRect(1).center()
    below = QPoint(start.x(), start.y() + 200)
    _mouse(strip, QEvent.MouseButtonPress, start, Qt.LeftButton)
    _mouse(strip, QEvent.MouseMove, below, Qt.LeftButton)
    _mouse(strip, QEvent.MouseButtonRelease, below, Qt.NoButton)
    QApplication.processEvents()
    assert len(left.tabs) == 2 and len(right.tabs) == 1
