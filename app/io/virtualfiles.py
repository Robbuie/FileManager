"""Files on the clipboard that have no path: what they are called and where
they go.

A Remote Desktop session offers the files copied inside it to this machine as
`FileGroupDescriptorW` -- a table of names, sizes and dates -- and one
`FileContents` stream per file, fetched across the connection only when it is
asked for. Outlook attachments arrive the same way. There is no `CF_HDROP` and
no path, so the queue, which copies from paths, cannot take them; the worker
reads the streams instead (`Op.PASTE_VIRTUAL`).

This module is the half of that which needs no Windows: reading the table and
deciding whether a name is safe to write. It is separate so both are tested
everywhere. The names come from another machine, and a name in that table is
joined onto a real folder here -- the archive rule applies for the archive's
reason: a name that is absolute, has a drive or climbs with `..` is refused,
because `os.path.join` would otherwise write it somewhere else entirely.
"""

from __future__ import annotations

import queue
import struct
import threading
from dataclasses import dataclass
from typing import Any, BinaryIO, Callable

#: Bytes in one `FILEDESCRIPTORW`: flags, CLSID, SIZEL, POINTL, attributes,
#: three FILETIMEs, the size as two words, and a 260-character name.
DESCRIPTOR_SIZE = 592
_LAYOUT = struct.Struct("<I16s8s8sIQQQII520s")

FD_ATTRIBUTES = 0x0004
FD_CREATETIME = 0x0008
FD_WRITESTIME = 0x0020
FD_FILESIZE = 0x0040
FILE_ATTRIBUTE_DIRECTORY = 0x10

#: 0.64: bytes asked of a `FileContents` stream at a time. Every `Read` is a
#: request across the Remote Desktop channel and an answer back, so a bigger
#: one is fewer round trips; 1 MB was 0.62's figure.
READ_BLOCK = 4 * 1024 * 1024

#: Blocks read ahead of the writer. Bounded so a destination slower than the
#: session holds at most this many blocks in memory, not the whole file.
WRITE_DEPTH = 4

#: FILETIME counts 100 ns from 1601; this is 1970 in those units.
_EPOCH_AS_FILETIME = 116444736000000000


@dataclass(frozen=True, slots=True)
class Described:
    """One entry of the table, in this application's terms."""

    index: int          # the `lindex` its contents are asked for with
    name: str           # relative, backslash-separated, as sent
    is_dir: bool
    size: int | None    # None when the sender did not say
    mtime: float | None
    ctime: float | None


def _seconds(filetime: int) -> float | None:
    if filetime <= 0:
        return None
    return (filetime - _EPOCH_AS_FILETIME) / 10_000_000


def parse(raw: bytes) -> list[Described]:
    """The table, or an empty list for one too short to hold what it claims."""
    data = bytes(raw or b"")
    if len(data) < 4:
        return []
    (count,) = struct.unpack_from("<I", data, 0)
    found: list[Described] = []
    for index in range(count):
        offset = 4 + index * DESCRIPTOR_SIZE
        if offset + DESCRIPTOR_SIZE > len(data):
            break
        (flags, _clsid, _sizel, _pointl, attributes, created, _accessed, written,
         high, low, name) = _LAYOUT.unpack_from(data, offset)
        text = name.decode("utf-16-le", errors="replace").split("\x00", 1)[0]
        is_dir = bool(flags & FD_ATTRIBUTES and attributes & FILE_ATTRIBUTE_DIRECTORY)
        found.append(Described(
            index=index,
            name=text.replace("/", "\\"),
            is_dir=is_dir,
            size=((high << 32) | low) if flags & FD_FILESIZE and not is_dir else None,
            mtime=_seconds(written) if flags & FD_WRITESTIME else None,
            ctime=_seconds(created) if flags & FD_CREATETIME else None,
        ))
    return found


def safe_parts(name: str) -> list[str] | None:
    """The folders and name a relative entry writes, or None to refuse it."""
    if not name or name.startswith("\\") or ":" in name:
        return None
    parts = [part for part in name.split("\\") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    if any(any(c in part for c in '<>"|?*') or ord(min(part)) < 32 for part in parts):
        return None
    return parts


class BlockWriter:
    """0.64: writes a file on a thread of its own while the next block is read.

    Until 0.64 the paste read a block across the session, then wrote it to the
    folder, then read the next: the two waits added up, and on a share the
    write is a network round trip of its own. With the write here, the read of
    block n+1 overlaps the write of block n, which is the pipelining
    `CopyFileEx` gives the queue for nothing.

    The reads stay on the caller's thread on purpose. The stream is a COM
    object belonging to the thread that took it off the clipboard, and that
    thread is also the one sending heartbeats and taking a cancel -- so `put`
    keeps calling `beat` while it waits for room, rather than blocking where
    the watchdog would hear silence.
    """

    def __init__(self, handle: BinaryIO, *, depth: int = WRITE_DEPTH) -> None:
        self._handle = handle
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=max(1, depth))
        self._error: BaseException | None = None
        self._abandoned = False
        self.written = 0
        self._thread = threading.Thread(target=self._run, name="fm-paste-writer",
                                        daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while True:
            block = self._queue.get()
            if block is None:
                return
            if self._error is not None or self._abandoned:
                continue            # draining after a failure, so `put` never blocks
            try:
                self._handle.write(block)
                self.written += len(block)
            except BaseException as exc:  # noqa: BLE001 - handed back to the reader
                self._error = exc

    def put(self, block: bytes, beat: Callable[[], Any] = lambda: None) -> None:
        """Queue a block, raising the writer's failure if it has had one."""
        while True:
            if self._error is not None:
                raise self._error
            try:
                self._queue.put(block, timeout=0.25)
                return
            except queue.Full:
                beat()

    def finish(self, beat: Callable[[], Any] = lambda: None) -> None:
        """Wait for every block to be written; raise if any write failed."""
        self.put_end(beat)
        while self._thread.is_alive():
            self._thread.join(0.25)
            if self._thread.is_alive():
                beat()
        if self._error is not None:
            raise self._error

    def abandon(self) -> None:
        """Stop writing after a cancel or a failed read. Returns once the
        thread has let go of the handle, so the caller can close and remove it."""
        self._abandoned = True
        self.put_end()
        self._thread.join()

    def put_end(self, beat: Callable[[], Any] = lambda: None) -> None:
        while self._thread.is_alive():
            try:
                self._queue.put(None, timeout=0.25)
                return
            except queue.Full:
                beat()
