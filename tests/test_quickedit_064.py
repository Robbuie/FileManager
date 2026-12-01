"""0.64: quick edit -- the other pane edits the text file under the cursor.

Two halves. `app/io/textfile.py` is the part that can lose somebody's work, so
it is tested on real files: what it reads it must write back byte for byte
when nothing changed, in the file's own encoding and line endings, beside
and renamed, and never over a file that changed since it was read. The
window half is tested over fake io: the panel follows the cursor until there
is something unsaved, and nothing unsaved is let go of without asking.
"""

from __future__ import annotations

import codecs
import os

import pytest

from app.io import textfile
from app.io.textfile import Changed, Form, NotText, decode, encode


# ------------------------------------------------------------- the file

@pytest.mark.parametrize("raw", [
    b"plain ascii\r\nsecond line\r\n",
    b"unix\nlines\n",
    b"old mac\rlines\r",
    "caf\u00e9 utf-8\r\n".encode("utf-8"),
    codecs.BOM_UTF8 + "bom \u2713\r\n".encode("utf-8"),
    codecs.BOM_UTF16_LE + "wide \u00e9\r\n".encode("utf-16-le"),
    codecs.BOM_UTF16_BE + "big \u00e9\n".encode("utf-16-be"),
    "caf\u00e9 cp1252 \u2014 dash\r\n".encode("cp1252"),
    b"undefined in cp1252 \x81\x8d\r\n",
    b"no ending at all",
    b"",
])
def test_an_unchanged_file_writes_back_byte_for_byte(raw):
    text, form = decode(raw)
    assert "\r" not in text
    data, used = encode(text, form)
    assert data == raw
    assert used == form


def test_the_form_is_what_the_file_had():
    _text, form = decode("caf\u00e9\r\n".encode("cp1252"))
    assert form.encoding == "cp1252" and form.newline == "\r\n" and not form.bom
    _text, form = decode(codecs.BOM_UTF8 + b"x\n")
    assert form.encoding == "utf-8" and form.bom and form.newline == "\n"


def test_mixed_endings_are_evened_out_to_the_commonest():
    text, form = decode(b"a\r\nb\r\nc\nd\r\n")
    assert form.mixed and form.newline == "\r\n"
    assert encode(text, form)[0] == b"a\r\nb\r\nc\r\nd\r\n"


def test_a_binary_file_is_refused():
    with pytest.raises(NotText):
        decode(b"MZ\x90\x00\x03\x00\x00\x00")


def test_text_the_encoding_cannot_hold_is_written_as_utf8_with_a_mark():
    _text, form = decode("caf\u00e9\r\n".encode("cp1252"))
    data, used = encode("arrow \u2192\n", form)
    assert used.encoding == "utf-8" and used.bom
    assert data == codecs.BOM_UTF8 + "arrow \u2192\r\n".encode("utf-8")


def test_read_and_write_round_trip(tmp_path):
    target = tmp_path / "config.ini"
    target.write_bytes(b"[a]\r\nx=1\r\n")
    got = textfile.read(str(target))
    assert got["text"] == "[a]\nx=1\n" and got["size"] == 10
    answer = textfile.write(str(target), got["text"] + "y=2\n",
                            Form.from_dict(got["form"]),
                            expect_mtime=got["mtime"], expect_size=got["size"])
    assert target.read_bytes() == b"[a]\r\nx=1\r\ny=2\r\n"
    assert answer["size"] == len(b"[a]\r\nx=1\r\ny=2\r\n")
    assert sorted(os.listdir(tmp_path)) == ["config.ini"], "a temporary was left"


def test_a_file_changed_since_it_was_read_is_not_written_over(tmp_path):
    target = tmp_path / "notes.txt"
    target.write_text("first")
    got = textfile.read(str(target))
    target.write_text("somebody else's save")
    with pytest.raises(Changed):
        textfile.write(str(target), "mine", Form.from_dict(got["form"]),
                       expect_mtime=got["mtime"], expect_size=got["size"])
    assert target.read_text() == "somebody else's save"
    textfile.write(str(target), "mine", Form.from_dict(got["form"]),
                   expect_mtime=got["mtime"], expect_size=got["size"], force=True)
    assert target.read_text() == "mine"


def test_a_file_that_went_is_a_change_too(tmp_path):
    target = tmp_path / "gone.txt"
    target.write_text("x")
    got = textfile.read(str(target))
    target.unlink()
    with pytest.raises(Changed):
        textfile.write(str(target), "x", Form(), expect_mtime=got["mtime"],
                       expect_size=got["size"])
    assert not target.exists()


def test_a_read_only_file_is_refused(tmp_path):
    target = tmp_path / "locked.txt"
    target.write_text("keep")
    got = textfile.read(str(target))
    os.chmod(target, 0o444)
    try:
        assert got["readonly"] is False
        assert textfile.read(str(target))["readonly"] is True
        with pytest.raises(PermissionError):
            textfile.write(str(target), "x", Form(), expect_mtime=None, expect_size=None)
        assert target.read_text() == "keep"
    finally:
        os.chmod(target, 0o644)


def test_a_failed_write_leaves_the_file_whole(tmp_path, monkeypatch):
    target = tmp_path / "plc.L5K"
    target.write_text("original")
    got = textfile.read(str(target))

    def refuse(*_args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(textfile.os, "replace", refuse)
    with pytest.raises(OSError):
        textfile.write(str(target), "new", Form.from_dict(got["form"]),
                       expect_mtime=got["mtime"], expect_size=got["size"])
    assert target.read_text() == "original"
    assert sorted(os.listdir(tmp_path)) == ["plc.L5K"]


def test_a_file_too_large_is_refused_with_its_size(tmp_path):
    target = tmp_path / "big.log"
    target.write_bytes(b"x" * 2048)
    with pytest.raises(NotText) as caught:
        textfile.read(str(target), limit=1024)
    assert "MB" in str(caught.value)


def test_the_worker_answers_both_ops(tmp_path):
    import queue

    from app.io import worker
    from app.io.protocol import Op, Request, Status

    target = tmp_path / "a.txt"
    target.write_bytes(b"one\r\n")
    out: "queue.Queue" = queue.Queue()
    worker._handle(Request(1, Op.READ_TEXT, str(target), 5.0, {}), out, queue.Queue(), set())
    read = out.get_nowait()
    assert read.status is Status.OK and read.payload["text"] == "one\n"
    worker._handle(Request(2, Op.WRITE_TEXT, str(target), 5.0, {
        "text": "two lines\n", "form": read.payload["form"],
        "mtime": read.payload["mtime"], "size": read.payload["size"]}),
        out, queue.Queue(), set())
    wrote = out.get_nowait()
    assert wrote.status is Status.OK
    assert target.read_bytes() == b"two lines\r\n"
    worker._handle(Request(3, Op.WRITE_TEXT, str(target), 5.0, {
        "text": "three\n", "form": read.payload["form"],
        "mtime": read.payload["mtime"], "size": read.payload["size"]}),
        out, queue.Queue(), set())
    refused = out.get_nowait()
    assert refused.status is Status.ERROR and refused.payload == {"changed": True}
    assert target.read_bytes() == b"two lines\r\n"


def test_nothing_inside_an_archive_is_edited(tmp_path):
    import queue
    import zipfile

    from app.io import worker
    from app.io.protocol import Op, Request, Status

    target = tmp_path / "jobs.zip"
    with zipfile.ZipFile(target, "w") as handle:
        handle.writestr("a.txt", "x")
    out: "queue.Queue" = queue.Queue()
    for number, op in enumerate((Op.READ_TEXT, Op.WRITE_TEXT), 1):
        worker._handle(Request(number, op, str(target / "a.txt"), 5.0, {"text": "y"}),
                       out, queue.Queue(), set())
        assert out.get_nowait().status is Status.ERROR


# ------------------------------------------------------------ the window

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from app.core.config import Config  # noqa: E402
from app.core.textedit import TextFiles  # noqa: E402
from app.io.protocol import Op, Status  # noqa: E402
from tests.test_previews import FakeBridge, fill  # noqa: E402


@pytest.fixture
def window(tmp_path):
    from PySide6.QtCore import QObject, Signal

    from app.core.capacity import Capacity
    from app.core.favorites import Favorites
    from app.core.pane import Pane
    from app.core.previews import Previews
    from app.core.thumbnails import Thumbnails
    from app.core.transfers import TransferQueue
    from app.ui.window import MainWindow

    class Volumes(QObject):
        changed = Signal()
        drives = []

        def letter_for(self, path):
            return None

        def refresh(self, *, rescan=False):
            pass

    config = Config({"left.path": "C:\\Jobs", "right.path": "D:\\Archive"},
                    str(tmp_path / "config.json"))
    bridge = FakeBridge()
    previews = Previews(bridge, config)
    thumbnails = Thumbnails(bridge, config)
    made = MainWindow(
        config,
        Pane(bridge, config, "left", previews=previews, thumbnails=thumbnails),
        Pane(bridge, config, "right", previews=previews, thumbnails=thumbnails),
        Volumes(), TransferQueue(), None, Favorites(config),
        Capacity(bridge, config), texts=TextFiles(bridge, config))
    made.resize(1200, 600)
    made.show()
    QApplication.processEvents()
    made.bridge = bridge
    yield made
    made._edit_close_after_save = False
    if made._edit is not None:
        made._edit.editor.document().setModified(False)
    made.hide()


def _reads(window):
    return [(i, sent) for i, sent in enumerate(window.bridge.sent)
            if sent["op"] is Op.READ_TEXT]


def _answer_read(window, text="hello\n"):
    index, sent = _reads(window)[-1]
    window.bridge.answer(index, {"text": text, "form": {"encoding": "utf-8",
                                                        "newline": "\r\n"},
                                 "mtime": 5.0, "size": len(text), "readonly": False})
    QApplication.processEvents()
    return sent["path"]


def _ready(window, names=("a.txt", "b.txt")):
    fill(window._panes[0], list(names))
    widget = window._widgets[0]
    widget._view.setModel(window._panes[0].current.model)
    window._set_active(0)
    widget._go_to(0)
    return widget


def test_shift_f4_opens_the_file_under_the_cursor_over_the_other_pane(window):
    _ready(window)
    window.toggle_quick_edit()
    QApplication.processEvents()
    assert window.quick_edit_on and window._edit_over == 1
    assert _answer_read(window).endswith("a.txt")
    assert window._edit.text() == "hello\n"
    assert window._edit.editor.hasFocus() or not window.isActiveWindow()


def test_it_follows_the_cursor_until_something_is_typed(window):
    widget = _ready(window)
    window.toggle_quick_edit()
    _answer_read(window)
    widget._go_to(1)
    assert _reads(window)[-1][1]["path"].endswith("b.txt")
    _answer_read(window, "bee\n")
    window._edit.editor.insertPlainText("typed ")
    assert window._edit.dirty
    before = len(_reads(window))
    widget._go_to(0)
    assert len(_reads(window)) == before, "unsaved text was thrown away"
    assert window._edit.path.endswith("b.txt")


def test_ctrl_s_saves_in_the_files_own_form_and_it_is_clean_after(window):
    _ready(window)
    window.toggle_quick_edit()
    _answer_read(window)
    window._edit.editor.selectAll()
    window._edit.editor.insertPlainText("changed\n")
    window._edit.saveRequested.emit()
    writes = [(i, s) for i, s in enumerate(window.bridge.sent) if s["op"] is Op.WRITE_TEXT]
    assert len(writes) == 1
    index, sent = writes[0]
    assert sent["args"]["text"] == "changed\n"
    assert sent["args"]["form"]["newline"] == "\r\n"
    assert sent["args"]["mtime"] == 5.0 and not sent["args"]["force"]
    window.bridge.answer(index, {"mtime": 6.0, "size": 9, "form": sent["args"]["form"],
                                 "converted": False})
    QApplication.processEvents()
    assert not window._edit.dirty
    assert window._edit.opened.mtime == 6.0


def test_closing_with_unsaved_changes_asks_and_keep_editing_keeps_it(window, monkeypatch):
    from app.ui import dialogs

    _ready(window)
    window.toggle_quick_edit()
    _answer_read(window)
    window._edit.editor.insertPlainText("x")
    asked = []
    monkeypatch.setattr(dialogs, "choose",
                        lambda *a, **k: asked.append(k["title"]) or "keep")
    window.toggle_quick_edit()
    assert asked == ["Unsaved changes"]
    assert window.quick_edit_on and window._edit.dirty

    monkeypatch.setattr(dialogs, "choose", lambda *a, **k: "discard")
    window.toggle_quick_edit()
    assert not window.quick_edit_on


def test_save_then_close_closes_once_the_save_lands(window, monkeypatch):
    from app.ui import dialogs

    _ready(window)
    window.toggle_quick_edit()
    _answer_read(window)
    window._edit.editor.insertPlainText("x")
    monkeypatch.setattr(dialogs, "choose", lambda *a, **k: "save")
    window.toggle_quick_edit()
    assert window.quick_edit_on, "closed before the save was on disk"
    index, sent = [(i, s) for i, s in enumerate(window.bridge.sent)
                   if s["op"] is Op.WRITE_TEXT][-1]
    window.bridge.answer(index, {"mtime": 7.0, "size": 1, "form": {}, "converted": False})
    QApplication.processEvents()
    assert not window.quick_edit_on


def test_a_file_changed_on_disk_is_asked_about_and_can_be_saved_over(window, monkeypatch):
    from app.ui import dialogs

    _ready(window)
    window.toggle_quick_edit()
    _answer_read(window)
    window._edit.editor.insertPlainText("mine ")
    window._edit.saveRequested.emit()
    index, _sent = [(i, s) for i, s in enumerate(window.bridge.sent)
                    if s["op"] is Op.WRITE_TEXT][-1]
    asked = []
    monkeypatch.setattr(dialogs, "choose",
                        lambda *a, **k: asked.append(k["title"]) or "overwrite")
    window.bridge.answer(index, {"changed": True}, status=Status.ERROR)
    QApplication.processEvents()
    assert asked == ["Changed on disk"]
    forced = [s for s in window.bridge.sent if s["op"] is Op.WRITE_TEXT][-1]
    assert forced["args"]["force"] is True


def test_quick_view_and_quick_edit_switch_into_each_other(window, monkeypatch):
    _ready(window)
    window.toggle_quick_view()
    assert window.quick_view_on
    window.toggle_quick_edit()
    assert window.quick_edit_on and not window.quick_view_on
    _answer_read(window)
    window.toggle_quick_view()
    assert window.quick_view_on and not window.quick_edit_on


def test_shift_f4_is_reserved_for_quick_edit():
    from app.core.commands import RESERVED

    assert "Shift+F4" in RESERVED
