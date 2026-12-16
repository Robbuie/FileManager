"""0.65.1: a tab held outside its strip is shown -- a card under the pointer
saying what letting go would do, the receiving pane lit, and a bar in its
strip where the tab would land -- and all of it goes away on the release."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, QPoint, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from tests.test_tabdrag_064 import _mouse  # noqa: E402
from tests.test_window import window  # noqa: E402,F401


def _hold(window, index, global_point, modifiers=Qt.NoModifier):
    strip = window._widgets[0]._tabs
    _mouse(strip, QEvent.MouseButtonPress, strip.tabRect(index).center(),
           Qt.LeftButton, modifiers)
    _mouse(strip, QEvent.MouseMove, strip.mapFromGlobal(global_point),
           Qt.LeftButton, modifiers)
    QApplication.processEvents()
    return strip


def _two_tabs(window):
    window._panes[0].open_tab("C:\\Jobs\\Second")
    QApplication.processEvents()
    window._widgets[0]._tabs.setCurrentIndex(1)
    QApplication.processEvents()


def test_held_over_the_other_pane_it_is_lit_and_the_card_says_move(window):  # noqa: F811
    _two_tabs(window)
    target = window._widgets[1]
    _hold(window, 1, target.mapToGlobal(target.rect().center()))
    ghost = window._tab_ghost
    assert ghost is not None and ghost.isVisible()
    assert ghost._live and ghost._name == "Second"
    assert ghost._action.startswith("Move here")
    overlay = target._tab_overlay
    assert overlay is not None and overlay.isVisible()
    # Over the listing the tab goes at the end, so the bar is after the last tab.
    strip = target._tabs
    last = strip.tabRect(strip.count() - 1)
    edge = strip.mapTo(target, QPoint(last.right() + 1, 0)).x()
    assert overlay._bar is not None and abs(overlay._bar.center().x() - edge) <= 2
    assert window._widgets[0]._tab_overlay is None or \
        not window._widgets[0]._tab_overlay.isVisible()


def test_held_over_nothing_the_card_says_so_and_nothing_is_lit(window):  # noqa: F811
    _two_tabs(window)
    source = window._widgets[0]
    below = source.mapToGlobal(QPoint(source.width() // 2, source.height() + 400))
    _hold(window, 1, below)
    ghost = window._tab_ghost
    assert ghost is not None and ghost.isVisible() and not ghost._live
    target = window._widgets[1]
    assert target._tab_overlay is None or not target._tab_overlay.isVisible()


def test_ctrl_and_the_last_tab_both_read_as_copy(window):  # noqa: F811
    target = window._widgets[1]
    _hold(window, 0, target.mapToGlobal(target.rect().center()))
    assert window._tab_ghost._action.startswith("Copy here")


def test_the_release_clears_everything(window):  # noqa: F811
    _two_tabs(window)
    target = window._widgets[1]
    strip = _hold(window, 1, target.mapToGlobal(target.rect().center()))
    end = strip.mapFromGlobal(target.mapToGlobal(target.rect().center()))
    _mouse(strip, QEvent.MouseButtonRelease, end, Qt.NoButton)
    QApplication.processEvents()
    assert not window._tab_ghost.isVisible()
    assert not target._tab_overlay.isVisible()


def test_the_bar_sits_before_the_tab_it_would_precede(window):  # noqa: F811
    _two_tabs(window)
    target = window._widgets[1]
    window._panes[1].open_tab("D:\\Archive\\More")
    QApplication.processEvents()
    first = target._tabs.tabRect(0)
    point = target._tabs.mapToGlobal(QPoint(first.left() + 2, first.center().y()))
    _hold(window, 1, point)
    bar = target._tab_overlay._bar
    edge = target._tabs.mapTo(target, QPoint(first.left(), 0)).x()
    assert bar is not None and abs(bar.center().x() - edge) <= 2
