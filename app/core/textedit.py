"""Quick edit's half in the core (0.64): one file open for editing, read and
saved through its volume's worker.

The editor is a widget and may not open a file, so it asks this. There is one
file at a time -- the one the panel shows -- and so one read outstanding: a
new `load` withdraws the last at the worker, the breadcrumb chevron's rule,
because an abandoned read of a large file still holds the volume.

A save is never withdrawn. Cancelling a write part way is exactly what the
write-beside-and-rename exists to make harmless, but a save somebody asked
for and then lost track of is the worse outcome; it runs to its answer.

What the file was when it was read -- its date, size and form -- is kept
here, so the save can refuse to write over a file somebody else has changed
since (`textfile.write`), and the panel can ask what to do about it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from PySide6.QtCore import QObject, Signal

from app.io.protocol import Op, Reply, Status


@dataclass
class Opened:
    """The file in the editor, as it was when it was read or last saved."""

    path: str
    text: str
    form: dict = field(default_factory=dict)
    mtime: float | None = None
    size: int | None = None
    readonly: bool = False


class TextFiles(QObject):
    """Reads and saves the one file quick edit has open."""

    #: The file was read: its path and the `Opened`.
    loaded = Signal(str, object)
    #: It could not be: the path and why, said in words.
    unavailable = Signal(str, str)
    #: A save finished: the path, the new `Opened` (its text is what was
    #: saved), and whether the encoding had to change to hold the text.
    saved = Signal(str, object, bool)
    #: A save was refused or failed: the path, why, and whether the reason is
    #: that the file changed on disk -- which the panel asks about.
    saveFailed = Signal(str, str, bool)

    def __init__(self, bridge, config, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._bridge = bridge
        self._config = config
        self._reading: int | None = None
        self._reading_path = ""
        self.saving: set[str] = set()

    @property
    def pending(self) -> str:
        return self._reading_path if self._reading is not None else ""

    def load(self, path: str) -> None:
        self.cancel()
        self._reading_path = path

        def handle(reply: Reply) -> None:
            if self._reading != request:
                return
            self._reading = None
            if reply.status is Status.OK and isinstance(reply.payload, dict):
                answer = reply.payload
                self.loaded.emit(path, Opened(
                    path=path, text=str(answer.get("text", "")),
                    form=dict(answer.get("form") or {}),
                    mtime=answer.get("mtime"), size=answer.get("size"),
                    readonly=bool(answer.get("readonly"))))
                return
            if reply.status is not Status.CANCELLED:
                self.unavailable.emit(path, _why(reply))

        request = self._bridge.submit(Op.READ_TEXT, path,
                                      timeout=self._timeout(), on_reply=handle)
        self._reading = request

    def cancel(self) -> None:
        if self._reading is not None:
            self._bridge.cancel(self._reading)
            self._bridge.forget(self._reading)
            self._reading = None

    def save(self, opened: Opened, text: str, *, force: bool = False) -> None:
        path = opened.path
        if path in self.saving:
            return
        self.saving.add(path)

        def handle(reply: Reply) -> None:
            self.saving.discard(path)
            payload = reply.payload if isinstance(reply.payload, dict) else {}
            if reply.status is Status.OK:
                self.saved.emit(path, Opened(
                    path=path, text=text, form=dict(payload.get("form") or opened.form),
                    mtime=payload.get("mtime"), size=payload.get("size"),
                    readonly=False), bool(payload.get("converted")))
                return
            self.saveFailed.emit(path, _why(reply), bool(payload.get("changed")))

        self._bridge.submit(Op.WRITE_TEXT, path, timeout=self._timeout(),
                            on_reply=handle,
                            args={"text": text, "form": opened.form,
                                  "mtime": opened.mtime, "size": opened.size,
                                  "force": force})

    def _timeout(self) -> float:
        try:
            return float(self._config.get("timeout.text") or 30.0)
        except (TypeError, ValueError):
            return 30.0


def _why(reply: Reply) -> str:
    message = (reply.message or "").strip()
    if reply.status is Status.TIMEOUT:
        return "the file took too long to answer"
    if reply.status is Status.DENIED:
        return "access was refused" + (f" ({message})" if message else "")
    if reply.status is Status.GONE:
        return "the file or its share is not there"
    return message or reply.status.value
