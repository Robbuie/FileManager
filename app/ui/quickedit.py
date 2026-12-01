"""Quick edit (0.64): the other pane becomes an editor for the text file under
the cursor.

Quick view's sibling, and laid over the other pane for quick view's reason
(see `app/ui/quickview.py`): the covered pane keeps its tabs, folder and
cursor, and the active-pane rule is never confused by a click in the editor.

Two things differ, and both follow from typing.

  * **The keyboard goes into the editor when it opens.** Quick view leaves it
    in the listing because arrowing through files is the point; here typing
    is. Esc gives it back to the listing, where the arrows walk the folder
    and the editor follows -- and Tab goes back in.
  * **It stops following once there is something to lose.** With unsaved
    changes the editor stays on its file whatever the cursor does, and says
    so in its header, rather than throwing the changes away because somebody
    pressed Down. Closing it, or switching to quick view, asks first.

The widget reads and writes nothing. The window asks `core.textedit` and
hands the answers in, as quick view's do.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFontMetricsF, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

#: What the header says about a file's encoding and line ending, in words.
_ENCODINGS = {"utf-8": "UTF-8", "utf-16-le": "UTF-16 LE", "utf-16-be": "UTF-16 BE",
              "cp1252": "Windows-1252", "latin-1": "Latin-1"}
_NEWLINES = {"\r\n": "CRLF", "\n": "LF", "\r": "CR"}


def describe_form(form: dict) -> str:
    """`UTF-8 BOM · CRLF`, and `(mixed)` when the file had more than one
    ending -- which a save evens out, and somebody may want to know that."""
    encoding = _ENCODINGS.get(str(form.get("encoding", "")), str(form.get("encoding", "")))
    if form.get("bom") and encoding == "UTF-8":
        encoding += " BOM"
    newline = _NEWLINES.get(form.get("newline", ""), "")
    if form.get("mixed"):
        newline += " (mixed)"
    return "  ·  ".join(part for part in (encoding, newline) if part)


class QuickEdit(QFrame):
    """The panel laid over the other pane, with an editor in it."""

    #: Esc: give the keyboard back to the listing.
    backRequested = Signal()
    #: Ctrl+S, or the Save button.
    saveRequested = Signal()
    #: The View button: go back to quick view.
    viewRequested = Signal()
    #: The close button.
    closeRequested = Signal()
    #: The text went from saved to changed or back.
    dirtyChanged = Signal(bool)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        # The same frame as quick view, so the two read as one feature in two
        # modes; the editor inside has its own role.
        self.setProperty("role", "quickview")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFocusPolicy(Qt.NoFocus)
        self._path = ""
        self._opened = None
        self._saving = False

        tag = QLabel("Quick edit")
        tag.setProperty("role", "quicktag")
        self._name = QLabel("")
        self._name.setProperty("role", "quickname")
        self._name.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._state = QLabel("")
        self._state.setProperty("role", "quickstate")
        self._where = QLabel("")
        self._where.setProperty("role", "note")
        self._save = self._tool("Save", "Save (Ctrl+S)", self.saveRequested.emit)
        self._view = self._tool("View", "Back to quick view (Ctrl+Q)",
                                self.viewRequested.emit)
        self._close = self._tool("Close", "Close quick edit (Shift+F4)",
                                 self.closeRequested.emit)
        head = QHBoxLayout()
        head.setContentsMargins(4, 0, 4, 0)
        head.setSpacing(10)
        head.addWidget(tag)
        head.addWidget(self._name, 1)
        head.addWidget(self._state)
        head.addWidget(self._save)
        head.addWidget(self._view)
        head.addWidget(self._close)

        self._editor = QPlainTextEdit()
        self._editor.setProperty("role", "quickedit")
        self._editor.setLineWrapMode(QPlainTextEdit.NoWrap)
        self._editor.setTabChangesFocus(False)
        self._editor.document().modificationChanged.connect(self._on_modified)
        self._editor.installEventFilter(self)
        self._note = QLabel("")
        self._note.setProperty("role", "note")
        self._note.setAlignment(Qt.AlignCenter)
        self._note.setWordWrap(True)
        self._stack = QStackedWidget()
        self._stack.setProperty("role", "quickbody")
        self._stack.addWidget(self._editor)
        self._stack.addWidget(self._note)

        # Ctrl+S on the editor itself rather than as a window shortcut: it
        # means something only while this panel has the keyboard, and a
        # window-wide Ctrl+S would be a key the listing then answers too.
        save = QShortcut(QKeySequence.Save, self._editor)
        save.setContext(Qt.WidgetShortcut)
        save.activated.connect(self.saveRequested.emit)

        self._about = QLabel("")
        self._about.setProperty("role", "space")
        self._about.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._keys = QLabel("")
        self._keys.setProperty("role", "note")
        foot = QHBoxLayout()
        foot.setContentsMargins(4, 0, 4, 0)
        foot.setSpacing(12)
        foot.addWidget(self._about, 1)
        foot.addWidget(self._where)
        foot.addWidget(self._keys)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 8)
        layout.setSpacing(8)
        layout.addLayout(head)
        layout.addWidget(self._stack, 1)
        layout.addLayout(foot)
        self._sync_chrome()
        self.hide()

    def _tool(self, text: str, tip: str, slot) -> QToolButton:
        button = QToolButton()
        button.setProperty("role", "quickbutton")
        button.setText(text)
        button.setToolTip(tip)
        button.setFocusPolicy(Qt.NoFocus)
        button.clicked.connect(slot)
        return button

    # ------------------------------------------------------------ chrome

    def apply_tokens(self, tokens: dict[str, str]) -> None:
        mono = tokens.get("mono", "monospace")
        font = self._editor.font()
        font.setFamilies([part.strip().strip('"') for part in mono.split(",")])
        self._editor.setFont(font)
        self._editor.setTabStopDistance(QFontMetricsF(font).horizontalAdvance(" ") * 4)

    def set_side(self, reading: str) -> None:
        self._where.setText(f"{reading} pane")

    def set_wrap(self, wrap: bool) -> None:
        self._editor.setLineWrapMode(QPlainTextEdit.WidgetWidth if wrap
                                     else QPlainTextEdit.NoWrap)

    # ------------------------------------------------------------ content

    @property
    def path(self) -> str:
        return self._path

    @property
    def opened(self):
        return self._opened

    @property
    def dirty(self) -> bool:
        return self._opened is not None and self._editor.document().isModified()

    @property
    def editor(self) -> QPlainTextEdit:
        return self._editor

    def text(self) -> str:
        return self._editor.toPlainText()

    def waiting(self, path: str, name: str) -> None:
        self._path = path
        self._opened = None
        self._name.setText(name)
        self._say("reading...")

    def show_file(self, opened, name: str) -> None:
        """A file arrived. Its text replaces whatever was there, the undo
        history with it -- undoing into another file's text is no undo."""
        if opened.path != self._path:
            return
        self._opened = opened
        self._name.setText(name)
        self._editor.setPlainText(opened.text)
        self._editor.document().setModified(False)
        self._editor.setReadOnly(bool(opened.readonly))
        self._stack.setCurrentWidget(self._editor)
        self._about.setText(describe_form(opened.form))
        self._sync_chrome()

    def problem(self, path: str, why: str) -> None:
        if path == self._path:
            self._opened = None
            self._say(why)

    def not_a_file(self, name: str) -> None:
        self._path = ""
        self._opened = None
        self._name.setText(name)
        self._say("a folder" if name and name != ".." else "nothing to edit")

    def saving(self) -> None:
        self._saving = True
        self._sync_chrome()

    def saved(self, opened, converted: bool) -> None:
        """The save landed. What was saved is now the unmodified state; text
        typed while the save was on its way stays marked as changed."""
        self._saving = False
        if opened.path != self._path:
            return
        still = self._editor.toPlainText() != opened.text
        self._opened = opened
        self._editor.document().setModified(still)
        self._about.setText(describe_form(opened.form)
                            + ("  ·  saved as UTF-8: the text has characters the "
                               "old encoding cannot hold" if converted else ""))
        self._sync_chrome(flash="saved")

    def save_failed(self) -> None:
        self._saving = False
        self._sync_chrome()

    def _say(self, why: str) -> None:
        self._note.setText(why)
        self._stack.setCurrentWidget(self._note)
        self._about.setText("")
        self._editor.document().setModified(False)
        self._sync_chrome()

    def _on_modified(self, modified: bool) -> None:
        self._sync_chrome()
        self.dirtyChanged.emit(bool(modified))

    def _sync_chrome(self, flash: str = "") -> None:
        opened = self._opened
        if opened is None:
            state = ""
        elif self._saving:
            state = "saving..."
        elif opened.readonly:
            state = "read-only"
        elif self.dirty:
            state = "unsaved"
        else:
            state = flash
        self._state.setText(state)
        self._state.setToolTip("Not saved yet. Until it is, moving the cursor in "
                               "the list leaves this file open here."
                               if state == "unsaved" else "")
        self._save.setEnabled(opened is not None and not opened.readonly
                              and not self._saving)
        if self._editor.hasFocus():
            self._keys.setText("Ctrl+S save   Esc back to the list")
        else:
            self._keys.setText("Tab edit   Shift+F4 close")

    # ------------------------------------------------------------ keys

    def focus_editor(self) -> None:
        if self._stack.currentWidget() is self._editor:
            self._editor.setFocus(Qt.TabFocusReason)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt naming
        if watched is self._editor:
            kind = event.type()
            if kind == event.Type.KeyPress and event.key() == Qt.Key_Escape \
                    and not event.modifiers():
                self.backRequested.emit()
                return True
            if kind in (event.Type.FocusIn, event.Type.FocusOut):
                self.setProperty("focused", "true" if kind == event.Type.FocusIn
                                 else "false")
                self.style().unpolish(self)
                self.style().polish(self)
                self._sync_chrome()
        return super().eventFilter(watched, event)
