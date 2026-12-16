"""What a tab dragged out of its strip looks like on the way (0.65.1).

Until this the only sign of a tab being carried to the other pane was a
sentence in front of that pane's status line. The strip's own drag keeps the
tab pinned inside the strip, so once the pointer left it the tab seemed to
vanish, and whether letting go would move it, copy it, or do nothing at all
was a matter of reading the bottom of the window. Two pieces answer that:

- `TabGhost`, a small card that follows the pointer naming the tab and what
  letting go there would do -- including "nothing", when the pointer is over
  neither pane, which is the case the old sentence could not show at all.
- `TabDropOverlay`, laid over the pane that would receive it: an accent edge
  round the pane and a bar in its tab strip at the place the tab would land.

Both are input-transparent. The strip that started the drag holds the mouse
grab and has to go on seeing every move and the release; nothing here may
take an event from it. Neither touches the filesystem -- everything they draw
is a name and a verb handed to them by the window.
"""

from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter, QPen
from PySide6.QtWidgets import QWidget

from app.ui.rows import parse_colour

#: The card's offset from the pointer. Below and to the right, the way a
#: cursor's own drag image sits, so it never covers the spot being aimed at.
GHOST_OFFSET = QPoint(14, 16)

#: Width of the insertion bar in the target strip. Three pixels reads as a
#: place; one reads as a tab border.
BAR = 3


def _px(value: str | None, default: int) -> int:
    try:
        return int(str(value).replace("px", "").strip())
    except (TypeError, ValueError):
        return default


class TabGhost(QWidget):
    """The card under the pointer. A window of its own rather than a child
    drawn inside the main one, so it can follow the pointer over the rail, the
    splitter, or out of the window altogether -- but owned by the main window,
    so it goes when that does."""

    def __init__(self, owner: QWidget | None = None) -> None:
        super().__init__(owner, Qt.ToolTip | Qt.FramelessWindowHint
                         | Qt.WindowTransparentForInput
                         | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.NoFocus)
        self._name = ""
        self._action = ""
        self._live = False
        self._icon: QIcon | None = None
        self._colours: dict[str, QColor] = {}
        self._radius = 7

    def apply_tokens(self, tokens: dict[str, str]) -> None:
        self._colours = {name: parse_colour(tokens.get(name)) for name in (
            "bg_3", "line", "txt_0", "txt_2", "accent", "accent_line",
            "accent_text")}
        self._radius = _px(tokens.get("radius"), 7)
        self.update()

    def show_at(self, where: QPoint, name: str, action: str, live: bool,
                icon: QIcon | None = None) -> None:
        """Put the card beside `where` on screen. `live` is whether letting go
        there would do something; when it would not, the card is drawn faint
        and says so."""
        changed = (name, action, live) != (self._name, self._action, self._live)
        self._name, self._action, self._live = name, action, live
        self._icon = icon
        if changed or not self.isVisible():
            self.ensurePolished()
            self.resize(self.sizeHint())
            self.update()
        self.move(where + GHOST_OFFSET)
        if not self.isVisible():
            self.show()
            self.raise_()

    def _fonts(self) -> tuple[QFont, QFont]:
        bold = QFont(self.font())
        bold.setWeight(QFont.DemiBold)
        small = QFont(self.font())
        # The sheet sets the font in pixels, so pointSizeF() is -1 there.
        if small.pixelSize() > 0:
            small.setPixelSize(max(9, round(small.pixelSize() * 0.92)))
        elif small.pointSizeF() > 0:
            small.setPointSizeF(small.pointSizeF() * 0.92)
        return bold, small

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt naming
        bold, small = self._fonts()
        top, bottom = QFontMetrics(bold), QFontMetrics(small)
        width = max(top.horizontalAdvance(self._name) + 22,
                    bottom.horizontalAdvance(self._action))
        # A few pixels of slack: advances are rounded, and a card one pixel
        # short elides its last word.
        width = min(width + 6, 360)
        return QSize(width + 24, top.height() + bottom.height() + 18)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        c = self._colours
        if not c:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setOpacity(1.0 if self._live else 0.72)
        box = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(c["accent_line"] if self._live else c["line"], 1))
        painter.setBrush(c["bg_3"])
        painter.drawRoundedRect(box, self._radius, self._radius)

        bold, small = self._fonts()
        top, bottom = QFontMetrics(bold), QFontMetrics(small)
        x, y = 12, 8
        if self._icon is not None and not self._icon.isNull():
            size = min(16, top.height())
            self._icon.paint(painter, QRect(x, y + (top.height() - size) // 2,
                                            size, size))
        painter.setFont(bold)
        painter.setPen(c["txt_0"])
        name_width = self.width() - x - 22 - 12
        painter.drawText(QRect(x + 22, y, name_width, top.height()),
                         Qt.AlignVCenter | Qt.AlignLeft,
                         top.elidedText(self._name, Qt.ElideRight, name_width))
        painter.setFont(small)
        painter.setPen(c["accent_text"] if self._live else c["txt_2"])
        y += top.height() + 2
        painter.drawText(QRect(x, y, self.width() - 2 * x, bottom.height()),
                         Qt.AlignVCenter | Qt.AlignLeft,
                         bottom.elidedText(self._action, Qt.ElideRight,
                                           self.width() - 2 * x))


class TabDropOverlay(QWidget):
    """The receiving pane, lit: its edge in the accent, a faint wash over it,
    and a bar in its strip where the tab would go. A child of the pane, sized
    to it, and hidden whenever no tab is held over it."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.NoFocus)
        self._bar: QRect | None = None
        self._colours: dict[str, QColor] = {}
        self._radius = 7
        self.hide()

    def apply_tokens(self, tokens: dict[str, str]) -> None:
        self._colours = {name: parse_colour(tokens.get(name)) for name in (
            "accent", "accent_glow", "accent_soft")}
        self._radius = _px(tokens.get("radius"), 7)
        self.update()

    def show_bar(self, bar: QRect | None) -> None:
        """Light the pane, with the insertion bar at `bar` (in the pane's own
        coordinates) or without one."""
        parent = self.parentWidget()
        if parent is not None and self.geometry() != parent.rect():
            self.setGeometry(parent.rect())
        if bar != self._bar or not self.isVisible():
            self._bar = bar
            self.update()
        if not self.isVisible():
            self.show()
        self.raise_()

    def clear(self) -> None:
        if self.isVisible():
            self.hide()
        self._bar = None

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        c = self._colours
        if not c:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        box = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        painter.setBrush(c["accent_soft"])
        painter.setPen(QPen(c["accent_glow"], 2))
        painter.drawRoundedRect(box, self._radius, self._radius)
        if self._bar is not None:
            painter.setPen(Qt.NoPen)
            painter.setBrush(c["accent"])
            painter.drawRoundedRect(QRectF(self._bar), BAR / 2, BAR / 2)
