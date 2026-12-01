"""Quick edit (0.64): a text file read whole, and written back the way it was.

Reading for an editor is not reading for a preview. A preview takes the first
screenful, decodes what it can and replaces what it cannot; an editor that did
that would save a file with its tail cut off or its accents turned into
question marks. So this reads all of the file or refuses it, says which
encoding and which line ending it found, and writes back in the same ones --
a CRLF file written back as LF is a file every diff tool then calls changed
on every line, and a cp1252 file written back as UTF-8 is a file the program
that reads it no longer understands.

The write keeps the queue's first rule: **the new text is written beside the
file and renamed onto it**, so a save that fails half way -- a full disk, a
share that drops -- leaves the old file whole rather than a fragment under its
name. And it refuses to write over a file that changed on disk since it was
read, unless told to: somebody else's save is not something to lose quietly.

Everything that touches the disk is here and runs in the volume's worker
(`Op.READ_TEXT`, `Op.WRITE_TEXT`); the decoding and encoding are pure so they
are tested everywhere.
"""

from __future__ import annotations

import codecs
import os
import stat as stat_module
from dataclasses import dataclass

from app.io import paths

#: The largest file quick edit opens. A text editor in a pane is for a config
#: file, a script, a CSV of a few thousand rows -- and the whole file crosses
#: the process boundary as one string, so a log of a few hundred megabytes is
#: refused with a reason rather than frozen on.
MAX_EDIT_BYTES = 8 * 1024 * 1024

#: How much of the start is looked at for a NUL byte, which no text file in an
#: 8-bit encoding or UTF-8 contains and every executable, image and archive
#: does within its first few hundred bytes.
SNIFF_BYTES = 8192

#: Suffix of the file a save is written to before it is renamed into place.
TEMP_SUFFIX = ".~fm-edit"


class NotText(ValueError):
    """The file is binary, or too large to edit here."""


class Changed(OSError):
    """The file on disk is not the one that was read."""


@dataclass(frozen=True)
class Form:
    """How a file's text is written: the encoding, a byte order mark, and the
    line ending. `mixed` says the file had more than one ending; it is
    written back with the one it had most of."""

    encoding: str = "utf-8"
    bom: bool = False
    newline: str = "\r\n"
    mixed: bool = False

    def as_dict(self) -> dict:
        return {"encoding": self.encoding, "bom": self.bom,
                "newline": self.newline, "mixed": self.mixed}

    @classmethod
    def from_dict(cls, raw: dict | None) -> "Form":
        raw = raw or {}
        newline = raw.get("newline", "\r\n")
        return cls(encoding=str(raw.get("encoding") or "utf-8"),
                   bom=bool(raw.get("bom")),
                   newline=newline if newline in ("\r\n", "\n", "\r") else "\r\n",
                   mixed=bool(raw.get("mixed")))


_BOMS = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)


def decode(raw: bytes) -> tuple[str, Form]:
    """The text of a file, with `\\n` for every line ending, and its form.

    A byte order mark decides the encoding outright. Without one, UTF-8 if
    the bytes are valid UTF-8 (plain ASCII is), then cp1252 -- what Notepad
    wrote for twenty years on an English Windows -- and Latin-1 for the five
    bytes cp1252 leaves undefined, because Latin-1 decodes anything and
    writes the same bytes back.
    """
    data = bytes(raw or b"")
    bom = False
    encoding = ""
    for mark, name in _BOMS:
        if data.startswith(mark):
            data, encoding, bom = data[len(mark):], name, True
            break
    if not encoding:
        if b"\x00" in data[:SNIFF_BYTES]:
            raise NotText("not a text file")
        for candidate in ("utf-8", "cp1252", "latin-1"):
            try:
                data.decode(candidate)
            except UnicodeDecodeError:
                continue
            encoding = candidate
            break
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError as exc:   # a BOM followed by something else
        raise NotText(f"not valid {encoding}") from exc
    crlf = text.count("\r\n")
    lone_cr = text.count("\r") - crlf
    lone_lf = text.count("\n") - crlf
    kinds = {"\r\n": crlf, "\n": lone_lf, "\r": lone_cr}
    present = [ending for ending, count in kinds.items() if count]
    # A file with no line ending at all is written with CRLF if it ever gets
    # one: this is a Windows application editing files on Windows shares.
    newline = max(kinds, key=lambda ending: (kinds[ending], ending == "\r\n")) \
        if present else "\r\n"
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text, Form(encoding, bom, newline, len(present) > 1)


def encode(text: str, form: Form) -> tuple[bytes, Form]:
    """The bytes to write, and the form they are in -- which is `form`
    unless the text holds a character its encoding cannot write, and then
    UTF-8 with a byte order mark, so the program reading it next can tell."""
    body = text.replace("\r\n", "\n").replace("\r", "\n")
    if form.newline != "\n":
        body = body.replace("\n", form.newline)
    try:
        data = body.encode(form.encoding)
        used = form
    except (UnicodeEncodeError, LookupError):
        data = body.encode("utf-8")
        used = Form("utf-8", True, form.newline, form.mixed)
    if used.bom:
        mark = {"utf-8": codecs.BOM_UTF8, "utf-16-le": codecs.BOM_UTF16_LE,
                "utf-16-be": codecs.BOM_UTF16_BE}.get(used.encoding, b"")
        data = mark + data
    return data, used


def _birth(info: os.stat_result) -> float:
    return float(getattr(info, "st_birthtime", info.st_ctime))


def read(path: str, limit: int = MAX_EDIT_BYTES) -> dict:
    """The whole of a text file and what is needed to write it back."""
    info = os.stat(paths.api(path))
    if stat_module.S_ISDIR(info.st_mode):
        raise NotText("a folder, not a file")
    if info.st_size > limit:
        raise NotText(f"{info.st_size / (1024 * 1024):.1f} MB is more than quick "
                      f"edit opens ({limit // (1024 * 1024)} MB)")
    with paths.open_shared(path, "rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise NotText("the file grew past what quick edit opens while it was read")
    text, form = decode(raw)
    return {"text": text, "form": form.as_dict(), "mtime": info.st_mtime,
            "size": info.st_size,
            "readonly": not info.st_mode & stat_module.S_IWRITE}


def write(path: str, text: str, form: Form, *, expect_mtime: float | None,
          expect_size: int | None, force: bool = False) -> dict:
    """Write `text` over the file at `path`, beside and renamed.

    Refuses with `Changed` when the file is no longer the size and date it
    had when it was read, unless `force`. A file that has gone is the same
    kind of change: saving would make it again, which is for a person to say.
    The reply carries the creation time and attributes the old file had, so
    the worker can put them back on the new one.
    """
    target = paths.api(path)
    try:
        before = os.stat(target)
    except FileNotFoundError:
        if not force:
            raise Changed(2, "the file is no longer there") from None
        before = None
    if before is not None and not force and (
            expect_size is not None and before.st_size != expect_size
            or expect_mtime is not None and abs(before.st_mtime - expect_mtime) > 1e-6):
        raise Changed(0, "the file changed on disk after it was opened")
    if before is not None and not before.st_mode & stat_module.S_IWRITE:
        raise PermissionError(13, "the file is read-only")

    data, used = encode(text, form)
    temp = f"{path}{TEMP_SUFFIX}{os.getpid()}"
    try:
        # "xb": a leftover temporary of the same name is refused, not reused.
        with open(paths.api(temp), "xb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if os.path.getsize(paths.api(temp)) != len(data):
            raise OSError(0, "the saved copy came out the wrong size; "
                             "the file was left as it was")
        os.replace(paths.api(temp), target)
        temp = ""
    finally:
        if temp:
            try:
                os.remove(paths.api(temp))
            except OSError:
                pass
    after = os.stat(target)
    return {"mtime": after.st_mtime, "size": after.st_size, "form": used.as_dict(),
            "converted": used.encoding != form.encoding,
            "created": _birth(before) if before is not None else None,
            "attributes": int(getattr(before, "st_file_attributes", 0) or 0)
            if before is not None else 0}
