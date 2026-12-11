"""One pane (0.65): the inactive pane hidden, Tab showing it in its place.

The parts that can go wrong without a screen: which pane is hidden, that
Tab still reaches the other one, that the widths come back when both
return, and that the overlays which are drawn over the other pane get it
back while they are open.
"""

from __future__ import annotations

import pytest

from tests.test_options import window  # noqa: F401 - the fixture


def _shown(window):  # noqa: F811
    return [w.isVisible() for w in window._widgets]


def test_one_pane_hides_the_inactive_pane(window) -> None:  # noqa: F811
    assert _shown(window) == [True, True]
    window.apply_setting("panes.single", True)
    assert _shown(window) == [True, False]
    assert window._bound["panes.single"].isChecked()


def test_tab_shows_the_other_pane_in_its_place(window) -> None:  # noqa: F811
    window.apply_setting("panes.single", True)
    window._switch_pane()
    assert window._active == 1
    assert _shown(window) == [False, True]
    window._switch_pane()
    assert _shown(window) == [True, False]


def test_turning_it_off_puts_the_widths_back(window) -> None:  # noqa: F811
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    sizes = window._splitter.sizes()
    sizes[-2:] = [sizes[-2] + sizes[-1] - 300, 300]
    window._splitter.setSizes(sizes)
    QApplication.processEvents()
    before = window._splitter.sizes()
    window.apply_setting("panes.single", True)
    QApplication.processEvents()
    window.apply_setting("panes.single", False)
    QApplication.processEvents()
    assert _shown(window) == [True, True]
    assert window._splitter.sizes() == before


def test_an_overlay_gets_the_other_pane_back(window) -> None:  # noqa: F811
    window.apply_setting("panes.single", True)
    window._sync_single(both=True)
    assert _shown(window) == [True, True]
    window._sync_single()
    assert _shown(window) == [True, False]


def test_the_key_is_reserved_from_the_command_table() -> None:
    from app.core.commands import RESERVED

    assert "Ctrl+Shift+O" in RESERVED
