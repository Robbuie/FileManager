"""0.62.2: the table a Remote Desktop session puts on the clipboard."""

import struct

import pytest

from app.io import virtualfiles as vf


def _descriptor(name, *, flags=0, attributes=0, size=0, written=0):
    return vf._LAYOUT.pack(flags, b"\0" * 16, b"\0" * 8, b"\0" * 8, attributes,
                           0, 0, written, size >> 32, size & 0xFFFFFFFF,
                           name.encode("utf-16-le").ljust(520, b"\0"))


def test_a_table_reads_back_names_sizes_and_folders():
    written = vf._EPOCH_AS_FILETIME + 10_000_000 * 1_700_000_000
    raw = struct.pack("<I", 2) \
        + _descriptor("Logix", flags=vf.FD_ATTRIBUTES,
                      attributes=vf.FILE_ATTRIBUTE_DIRECTORY) \
        + _descriptor("Logix\\Line 3.ACD", flags=vf.FD_FILESIZE | vf.FD_WRITESTIME,
                      size=5_000_000_000, written=written)
    folder, file = vf.parse(raw)
    assert folder.is_dir and folder.name == "Logix" and folder.size is None
    assert not file.is_dir and file.index == 1
    assert file.name == "Logix\\Line 3.ACD"
    assert file.size == 5_000_000_000
    assert file.mtime == 1_700_000_000


def test_a_short_table_stops_rather_than_inventing_rows():
    raw = struct.pack("<I", 3) + _descriptor("one.txt")
    assert [d.name for d in vf.parse(raw)] == ["one.txt"]
    assert vf.parse(b"") == []


def test_names_that_escape_the_folder_are_refused():
    assert vf.safe_parts("a\\b.txt") == ["a", "b.txt"]
    for bad in ("", "\\x", "C:\\x", "..\\x", "a\\..\\..\\x", "a|b", "\\\\server\\s"):
        assert vf.safe_parts(bad) is None, bad


# 0.64: the paste writes on a thread of its own and has a lane of its own.

def test_the_writer_writes_every_block_in_order(tmp_path) -> None:
    from app.io.virtualfiles import BlockWriter

    target = tmp_path / "out.bin"
    with open(target, "wb") as handle:
        writer = BlockWriter(handle, depth=2)
        for n in range(50):
            writer.put(bytes([n]) * 1000)
        writer.finish()
    data = target.read_bytes()
    assert len(data) == 50_000
    assert data[::1000] == bytes(range(50))


def test_a_failed_write_reaches_the_reader() -> None:
    from app.io.virtualfiles import BlockWriter

    class Full:
        def write(self, block):
            raise OSError(28, "No space left on device")

    writer = BlockWriter(Full(), depth=1)
    with pytest.raises(OSError):
        for _ in range(20):
            writer.put(b"x" * 10)
        writer.finish()


def test_a_waiting_reader_keeps_beating() -> None:
    """A slow destination must not make the worker go quiet: the watchdog
    reads silence as a wedged process."""
    import threading
    from app.io.virtualfiles import BlockWriter

    release = threading.Event()

    class Slow:
        def write(self, block):
            release.wait(5)

    beats = []

    def beat():
        beats.append(1)
        if len(beats) >= 3:
            release.set()

    writer = BlockWriter(Slow(), depth=1)
    for _ in range(4):
        writer.put(b"x", beat)
    writer.finish(beat)
    assert len(beats) >= 3


def test_abandon_lets_go_of_the_handle() -> None:
    from app.io.virtualfiles import BlockWriter

    class Sink:
        def write(self, block):
            pass

    writer = BlockWriter(Sink(), depth=1)
    writer.put(b"x")
    writer.abandon()
    assert not writer._thread.is_alive()


def test_the_paste_has_a_lane_of_its_own() -> None:
    """The cause of the paste that cancelled after about thirty seconds: in
    the main lane, the folder checks queued behind it and expired, and the
    watchdog killed the worker with the paste in it."""
    from app.io import paths
    from app.io.pool import LONG_SUFFIX, SIDE_SUFFIX, lane_key
    from app.io.protocol import Op

    folder = r"\\tsclient\C\Users"
    key = paths.volume_key(folder)
    assert lane_key(Op.PASTE_VIRTUAL, folder) == key + LONG_SUFFIX
    assert lane_key(Op.LIST, folder) == key
    assert lane_key(Op.PREVIEW, folder) == key + SIDE_SUFFIX
