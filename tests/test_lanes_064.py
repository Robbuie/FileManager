"""0.64: small files copied several at a time when an end is on a share.

The lanes change how many files are in flight and nothing about what happens
to each one, so these check the two invariants per file under concurrency --
nothing half written under a real name, a moved source removed only after its
copy -- and that a conflict, a failure and a cancel still come out the way
they do one at a time. The share is pretended: `_lanes_for` is what decides,
and it is tested on its own with paths that look like one.
"""

from __future__ import annotations

import os
import queue
import threading

import pytest

from app.io import ops
from app.io.ops import Runner, _lanes_for, Item
from app.io.protocol import Conflict, Job, JobKind, Progress
from tests.test_queue import Inbox, drain, kinds


def job(kind, sources, destination, *, conflict=Conflict.SKIP, lanes=4, job_id=1):
    return Job(id=job_id, kind=kind, sources=tuple(map(str, sources)),
               destination=str(destination), conflict=conflict, lanes=lanes)


@pytest.fixture
def lanes(monkeypatch):
    """Every job runs with its lanes, as though its destination were a share."""
    monkeypatch.setattr(ops, "_lanes_for", lambda job, items: job.lanes)


@pytest.fixture
def many(tmp_path):
    source = tmp_path / "src"
    (source / "sub").mkdir(parents=True)
    for n in range(40):
        (source / f"f{n:02}.txt").write_text(f"file {n}" * (n + 1))
        (source / "sub" / f"g{n:02}.txt").write_text(f"deep {n}")
    (source / "big.bin").write_bytes(b"z" * 300_000)
    out = tmp_path / "out"
    out.mkdir()
    return source, out


def tree(root):
    found = {}
    for folder, _dirs, files in os.walk(root):
        for name in files:
            full = os.path.join(folder, name)
            found[os.path.relpath(full, root)] = open(full, "rb").read()
    return found


def test_every_file_arrives_and_no_partial_is_left(many, lanes, monkeypatch):
    monkeypatch.setattr(ops, "PARALLEL_BELOW", 100_000)   # big.bin goes alone
    source, out = many
    runner = Runner(Inbox(), queue.Queue())
    runner._move_or_copy(job(JobKind.COPY, [source], out))
    done = kinds(drain(runner), Progress.DONE)[0].payload
    assert done["copied"] == 81 and done["failed"] == 0
    assert tree(out / "src") == tree(source)
    assert not [name for name in tree(out) if ops.PARTIAL_SUFFIX in name]
    assert done["bytes"] == sum(len(v) for v in tree(source).values())


def test_files_really_are_in_flight_together(many, lanes, monkeypatch):
    source, out = many
    real = Runner._write
    inside, most = [0], [0]
    lock = threading.Lock()
    gate = threading.Barrier(3, timeout=5)

    def slow(self, job, item, target, progress, checkpoint):
        with lock:
            inside[0] += 1
            most[0] = max(most[0], inside[0])
        try:
            if most[0] < 3:
                try:
                    gate.wait()
                except threading.BrokenBarrierError:
                    pass
            return real(self, job, item, target, progress, checkpoint)
        finally:
            with lock:
                inside[0] -= 1

    monkeypatch.setattr(Runner, "_write", slow)
    runner = Runner(Inbox(), queue.Queue())
    runner._move_or_copy(job(JobKind.COPY, [source], out, lanes=3))
    assert most[0] == 3
    assert tree(out / "src") == tree(source)


def test_a_move_removes_each_source_after_its_copy(many, lanes):
    source, out = many
    expected = tree(source)
    runner = Runner(Inbox(), queue.Queue())
    runner._move_or_copy(job(JobKind.MOVE, [source], out))
    # Different folders on one disk would be a rename; make it copy and delete.
    assert tree(out / "src") == expected
    assert not source.exists() or not tree(source)


def test_a_move_across_volumes_copies_then_deletes(many, lanes, monkeypatch):
    source, out = many
    expected = tree(source)
    monkeypatch.setattr(Runner, "_rename_what_can_be_renamed",
                        lambda self, job, sources, totals: sources)
    runner = Runner(Inbox(), queue.Queue())
    runner._move_or_copy(job(JobKind.MOVE, [source], out))
    done = kinds(drain(runner), Progress.DONE)[0].payload
    assert done["failed"] == 0
    assert tree(out / "src") == expected
    assert not source.exists()


def test_a_short_copy_keeps_its_source(many, lanes, monkeypatch):
    """Verify-before-delete, under the lanes: a copy that came out the wrong
    size must leave the original where it was."""
    source, out = many
    monkeypatch.setattr(Runner, "_rename_what_can_be_renamed",
                        lambda self, job, sources, totals: sources)
    real = Runner._write

    def truncating(self, job, item, target, progress, checkpoint):
        real(self, job, item, target, progress, checkpoint)
        if item.source.endswith("f05.txt"):
            with open(target, "r+b") as handle:
                handle.truncate(1)

    monkeypatch.setattr(Runner, "_write", truncating)
    runner = Runner(Inbox(), queue.Queue())
    runner._move_or_copy(job(JobKind.MOVE, [source], out))
    assert (source / "f05.txt").exists(), "a source was removed after a short copy"
    assert not (source / "f06.txt").exists()


def test_a_failure_in_a_lane_is_reported_with_where_it_was_going(many, lanes, monkeypatch):
    source, out = many
    real = Runner._write

    def flaky(self, job, item, target, progress, checkpoint):
        if item.source.endswith("g07.txt"):
            raise PermissionError(13, "denied")
        return real(self, job, item, target, progress, checkpoint)

    monkeypatch.setattr(Runner, "_write", flaky)
    runner = Runner(Inbox(), queue.Queue())
    runner._move_or_copy(job(JobKind.COPY, [source], out))
    events = drain(runner)
    failed = kinds(events, Progress.FAILED_ITEM)
    assert len(failed) == 1
    assert failed[0].payload["source"] == str(source / "sub" / "g07.txt")
    assert failed[0].payload["into"] == str(out / "src" / "sub")
    assert kinds(events, Progress.DONE)[0].payload["copied"] == 80


def test_a_conflict_is_settled_the_same_way(many, lanes):
    source, out = many
    (out / "src").mkdir()
    (out / "src" / "f03.txt").write_text("keep me")
    runner = Runner(Inbox(), queue.Queue())
    runner._move_or_copy(job(JobKind.COPY, [source], out, conflict=Conflict.SKIP))
    done = kinds(drain(runner), Progress.DONE)[0].payload
    assert (out / "src" / "f03.txt").read_text() == "keep me"
    assert done["skipped"] == 1 and done["copied"] == 80


def test_a_rename_conflict_does_not_land_on_a_name_in_flight(tmp_path, lanes):
    """`x.txt` renamed to `x (2).txt` while the source's own `x (2).txt` is
    on its way: the second must be asked about, never written over the first."""
    source = tmp_path / "src"
    source.mkdir()
    (source / "x.txt").write_text("one")
    (source / "x (2).txt").write_text("two")
    for n in range(10):
        (source / f"pad{n}.txt").write_text("p")
    out = tmp_path / "out"
    out.mkdir()
    (out / "x.txt").write_text("there already")
    files = sorted(source.iterdir())
    runner = Runner(Inbox(), queue.Queue())
    runner._move_or_copy(job(JobKind.COPY, files, out, conflict=Conflict.RENAME))
    contents = sorted(p.read_text() for p in out.iterdir()
                      if p.name.startswith("x"))
    assert contents == ["one", "there already", "two"]


def test_a_cancel_leaves_no_partials_and_reports_what_was_done(many, lanes, monkeypatch):
    source, out = many
    real = Runner._write
    count = [0]
    runner = Runner(Inbox(), queue.Queue())

    def cancelling(self, job, item, target, progress, checkpoint):
        count[0] += 1
        if count[0] == 10:
            runner.cancelled.add(job.id)
        return real(self, job, item, target, progress, checkpoint)

    monkeypatch.setattr(Runner, "_write", cancelling)
    runner._move_or_copy(job(JobKind.COPY, [source], out))
    done = kinds(drain(runner), Progress.DONE)[0].payload
    assert done["cancelled"]
    written = tree(out)
    assert not [name for name in written if ops.PARTIAL_SUFFIX in name]
    for name, data in written.items():
        assert data == (source.parent / name).read_bytes(), "a file arrived short"
    assert done["copied"] == len(written)


def test_lanes_only_where_an_end_is_a_share(monkeypatch):
    from app.io import paths

    small = [Item("a", "b", size=10), Item("c", "d", size=10)]
    local = Job(id=1, kind=JobKind.COPY, sources=("/x/a",), destination="/y", lanes=4)
    assert _lanes_for(local, small) == 1

    monkeypatch.setattr(paths, "volume_key",
                        lambda p, **_k: "server" if p.startswith("\\\\") else
                        paths.LOCAL_VOLUME_KEY)
    share = Job(id=1, kind=JobKind.COPY, sources=("/x/a",),
                destination="\\\\server\\share", lanes=4)
    assert _lanes_for(share, small) == 4
    assert _lanes_for(share, small[:1]) == 1, "one file has nothing to overlap"
    assert _lanes_for(share, [Item("a", "b", size=ops.PARALLEL_BELOW)] * 3) == 1
    off = Job(id=1, kind=JobKind.COPY, sources=("/x/a",),
              destination="\\\\server\\share", lanes=1)
    assert _lanes_for(off, small) == 1
