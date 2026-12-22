"""The job queue, in a process of its own.

Separate from the listing workers so a stalled transfer cannot take the window
down, and so a transfer is never competing with the listing of the folder it is
writing into.

Four kinds of job go through it: copy, move, recycle and erase. The two deletes
joined the queue in 0.14 for a reason that has nothing to do with copying and
everything to do with how long they take. A recycle of 30,000 files on a share
is minutes of work, and on the worker path it was a single request against a
deadline -- so the deadline expired, the pane reported that the delete had not
finished, and the shell carried on deleting anyway. Here it is a job like any
other: it is in the list, it says how far through it is, and it can be taken out
of the queue before it starts.

What the two deletes do *not* share is how they run, and the queue does not
pretend otherwise:

  * **Recycle** is one `SHFileOperation` for the whole selection, in the worker
    module's own handler, because one call is what makes one undo. It cannot be
    paused, cancelled or reported on part way through, and the event that starts
    it says so, so the window can grey the buttons rather than offer something
    that will not happen.
  * **Erase** is this application walking the tree and unlinking, item by item,
    with the same checkpoint between items that a copy has between chunks. So it
    pauses, it cancels, it retries a locked file, and it says which file it is
    on. Cancelling leaves the rest of the tree where it was -- which is the
    honest outcome, and the reason erase is not simply a recycle with a flag.

The hard part is not the copying. It is the queue around it, and this is where
most hobby file managers fall over, so it was designed before the copy loop was
written:

  * pause and resume;
  * per-file and total progress, on a byte count established up front;
  * conflict rules -- skip, overwrite, newer only, auto-rename -- decided per
    item, with an answer that can be applied to the rest of the queue;
  * locked-file retry with a bounded backoff, not an indefinite one;
  * timestamps and attributes preserved on the destination;
  * a confirmed destination before a single byte moves. The application never
    picks a target on its own and never reports where something went after the
    fact.

Three decisions are worth stating because the alternatives all look reasonable
until they are tried.

**One job at a time.** Two transfers to the same disk are slower than the same
two run in order, and two transfers to the same *folder* can produce a name
collision that neither of them was asked about. The queue is a queue. What 0.14
added on top is control over the order rather than an escape from it: a job that
has not started can be moved up, moved down or held, and the queue takes the
first one that is not being held.

0.64 loosened one thing inside a job, not between jobs: when either end is a
share, the small files of a copy or move go several at a time
(`Job.lanes`, `_SmallFiles`). Over SMB a small file is round trips, not bytes,
and waiting them out one file after another is what made a folder of drawings
slower here than in Explorer. Conflicts, counts, progress and the removal of
a moved source stay on the main thread; a lane only writes one file beside
its target and renames it, through the same `_write` as everything else.

**Scan before copying.** A byte total that grows while the bar moves is not a
progress bar. The walk costs one pass over the tree and buys a total that means
something, and it is where an unreadable source is found -- before anything has
been written rather than half way through.

**A move within a volume is a rename.** It is attempted first, per source, and
only falls back to copy-then-delete when the rename is refused because the
destination is elsewhere. Moving 40GB between two folders on one disk has to be
instant, because it is.

**The bytes move by `CopyFileEx`, not by a Python loop.** Until 0.29.14 each
file was read and written a megabyte at a time, one request in flight, and on
an SMB link every one of those was a round trip waited out in full -- plus the
separate stat, utime and chmod calls that `copystat` makes afterwards. Windows'
own copy keeps several requests in flight, carries the timestamps and
attributes on the handle it already has open, and hands a copy within one
server to the server itself, so the bytes never cross the wire twice. The
progress routine it calls between chunks is where the checkpoint now lives, so
pause and cancel behave as before. The loop is kept for where pywin32 is not,
which is the tests.

The process is killable at any point. What that costs is bounded on purpose: a
file is written beside its target and renamed onto it, so a kill mid-file
leaves a stray partial rather than a short file under the real name, and a move
deletes its source only after the copy of that item has been verified by size.
Nothing is deleted that was not first written somewhere else.
"""

from __future__ import annotations

import datetime
import errno
import fnmatch
import multiprocessing as mp
import os
import queue
import re
import shutil
import signal
import stat
import threading
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Iterable

#: Set by `harness copy --loop` to copy with the Python loop on Windows too,
#: so the two can be timed against each other on the same share. Not a
#: setting: nothing in the window reads or writes it.
COPY_LOOP_ENV = "FILEMANAGER_COPY_LOOP"

try:
    import pywintypes
    import win32file
except ImportError:  # pragma: no cover - everywhere but Windows
    pywintypes = None
    win32file = None
if os.environ.get(COPY_LOOP_ENV):  # pragma: no cover - the harness's switch
    win32file = None

from app.io import archive, dates, history, holders, paths
from app.io.protocol import (
    CHUNK,
    PROGRESS_INTERVAL,
    Answer,
    Conflict,
    Event,
    Job,
    JobKind,
    Progress,
    destination_of,
)

#: Waits between attempts on a file something else has open. Bounded, and
#: short: a file locked by an application is usually locked for as long as that
#: application is running, and retrying for a minute only delays telling the
#: user something they need to act on.
RETRY_DELAYS = (0.5, 1.5, 3.0)

#: Seconds between a recycle that left files behind and the one attempt made
#: at what it left (0.58.1). A preview's read or a scanner's look at a file
#: just touched is over in well under this; something holding a file for
#: longer is a program with it open, and waiting longer would not help.
RECYCLE_SETTLE = 1.0

#: Files at least this big are copied past the system cache. A multi-gigabyte
#: file pushed through the cache evicts everything else in it and then gets
#: written twice, which is what Microsoft's own guidance on `CopyFileEx` says
#: to avoid; below this the cache is a help rather than a cost.
UNBUFFERED_FROM = 256 * 1024 * 1024

#: A destination folder receiving at least this many files is listed once,
#: rather than asked about each name in turn. Below it the listing costs more
#: than the questions: a folder of 50,000 files listed to copy three into it
#: is the wrong trade.
LIST_DESTINATION_FROM = 16

#: 0.64: files smaller than this may be copied several at a time (`Job.lanes`)
#: when either end is on a share. A small file over SMB is almost all waiting
#: -- open, create, a few writes, set the times, close, rename, each a round
#: trip -- and one file at a time waits those out end to end, which is why a
#: folder of two thousand drawings took minutes. Several in flight wait at the
#: same time. A large file is not latency-bound, already has `CopyFileEx`
#: keeping requests in flight, and goes alone as before.
PARALLEL_BELOW = 16 * 1024 * 1024

_COPY_FILE_FAIL_IF_EXISTS = 0x1
_COPY_FILE_NO_BUFFERING = 0x1000
_ERROR_FILE_EXISTS = (80, 183)

#: Windows sharing violation. A file that is open elsewhere, which is the case
#: worth retrying -- as opposed to access denied, which is a permission and
#: will be denied just as firmly in three seconds.
_SHARING_VIOLATION = 32


@dataclass
class Item:
    """One thing to copy: a file, or a directory that has to exist first."""

    source: str
    target: str
    size: int = 0
    is_dir: bool = False
    #: 0.41: `(archive, inner)` when the source is inside an archive, which
    #: makes copying it an extraction.
    member: tuple[str, str] | None = None


@dataclass
class Totals:
    copied: int = 0
    skipped: int = 0
    failed: int = 0
    bytes: int = 0
    cancelled: bool = False
    #: 0.59: files a skip pattern kept out of the copy, and names the copy
    #: was written under with a new date. Counted apart from `skipped`, which
    #: is a conflict answered "skip" -- a person deciding not to replace
    #: something -- and which the undo reads as "this copy is not whole".
    left_out: int = 0
    redated: int = 0


class _Cancelled(Exception):
    """This job was withdrawn. The next one still runs."""


class _Stopped(Exception):
    """The process is going away. Nothing else runs."""


# --------------------------------------------------------------------------
# The process.
# --------------------------------------------------------------------------


def run(inbox: Any, outbox: Any, history_path: str = "") -> None:
    """Process entry point."""
    try:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    except (ValueError, OSError):
        pass
    # 0.66.1: and end with the window's process even when it was ended rather
    # than exiting -- End task, a crash, a window frozen until it was killed.
    # The workers have done this since 0.56.5; this process was left out, so
    # a force-close left one `FileManager.exe` behind, holding files in the
    # install folder and, when a copy was running, still copying with nothing
    # on screen to show it or stop it. Ending it mid-copy is what closing the
    # window already does (see `TransferQueue.shutdown`), so nothing new is
    # lost.
    from app.io.orphans import follow_parent

    follow_parent()
    # 0.41: temp copies of archive members from earlier sessions. Here because
    # this process starts once per session, off the window's thread, and a
    # few stale folders in %TEMP% are not worth a thread of their own.
    archive.clear_temp()
    Runner(inbox, outbox, history_path=history_path).loop()


class Runner:
    """The queue, and the copy loop under it."""

    def __init__(self, inbox: Any, outbox: Any, *, history_path: str = "") -> None:
        self.inbox = inbox
        self.outbox = outbox
        #: Where finished jobs are recorded, or empty for nowhere -- which is
        #: what every test gets, so no test writes into somebody's profile.
        self.history_path = history_path
        #: The jobs that have started: the job, when (wall clock and
        #: monotonic), and the first failures, for the history entry its DONE
        #: completes. A job cancelled before it starts never ran and is not here.
        self._running: dict[int, tuple[Job, float, float, list[str]]] = {}
        self.jobs: list[Job] = []
        self.cancelled: set[int] = set()
        #: Jobs the user has held. A held job that has not started is skipped
        #: over; a held job that is running waits at its next checkpoint. One
        #: set for both, because "held" is one idea to the person who clicked
        #: it and the difference is only where the job happens to be.
        self.held: set[int] = set()
        self.answers: dict[int, Answer] = {}
        self.rules: dict[int, Conflict] = {}
        self.paused = False
        self.stopping = False
        self._last_tick = 0.0

    # ------------------------------------------------------------- the loop

    def loop(self) -> None:
        while not self.stopping:
            job = self._next()
            if job is None:
                # Nothing runnable. Either the queue is empty or everything in
                # it is held, and both mean the same thing here: block until
                # something arrives or something is released.
                try:
                    message = self.inbox.get()
                except (EOFError, OSError):  # the parent went away
                    return
                if message is None:
                    return
                self._control(message)
                continue

            self.jobs.remove(job)
            if job.id in self.cancelled:
                self.cancelled.discard(job.id)
                self._emit(job.id, Progress.DONE, {"cancelled": True})
                continue
            try:
                self._run(job)
            except _Stopped:
                return
            except _Cancelled:
                self.cancelled.discard(job.id)
                self._emit(job.id, Progress.DONE, {"cancelled": True})
            except Exception as exc:  # noqa: BLE001 - a job must always end
                self._emit(job.id, Progress.DONE, {"failed": 1},
                           message=_describe(exc))
            finally:
                self.answers.pop(job.id, None)
                self.rules.pop(job.id, None)
                self.held.discard(job.id)

    def _next(self) -> Job | None:
        """The first job in the queue that is not being held.

        Held jobs keep their place rather than going to the back: holding one
        is a way of saying "not yet", and a job that lost its position every
        time it was held would be a different thing entirely.
        """
        for job in self.jobs:
            if job.id not in self.held:
                return job
        return None

    def _control(self, message: Any) -> None:
        kind, payload = message
        if kind == "enqueue":
            self.jobs.append(payload)
            self._emit(payload.id, Progress.QUEUED, {"position": len(self.jobs) - 1})
        elif kind == "cancel":
            self.cancelled.add(payload)
        elif kind == "answer":
            self.answers[payload.job] = payload
        elif kind == "hold":
            if payload not in self.held:
                self.held.add(payload)
                self._emit(payload, Progress.HELD)
        elif kind == "release":
            if payload in self.held:
                self.held.discard(payload)
                self._emit(payload, Progress.RELEASED)
        elif kind == "reorder":
            self._reorder(*payload)
        elif kind == "pause":
            if not self.paused:
                self.paused = True
                self._emit(0, Progress.PAUSED)
        elif kind == "resume":
            if self.paused:
                self.paused = False
                self._emit(0, Progress.RESUMED)
        elif kind == "stop":
            self.stopping = True

    def _reorder(self, job_id: int, delta: int) -> None:
        """Move a waiting job up or down. A running job is not in this list.

        The running job has left `self.jobs` by the time it starts, so there is
        no case here where reordering could move the thing currently writing
        files -- which is the one reorder that would have to mean something
        complicated.
        """
        for index, job in enumerate(self.jobs):
            if job.id != job_id:
                continue
            target = max(0, min(len(self.jobs) - 1, index + delta))
            if target == index:
                return
            self.jobs.insert(target, self.jobs.pop(index))
            self._emit(job_id, Progress.QUEUED, {"position": target})
            return

    def _pump(self, timeout: float | None = None) -> None:
        """Take control messages. Without a timeout, only what is already waiting.

        This is what makes a pause or a cancel land between chunks rather than
        at the end of a file: the loop calls it often, and it never blocks
        unless it is asked to.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            try:
                if deadline is None:
                    message = self.inbox.get_nowait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return
                    message = self.inbox.get(timeout=remaining)
            except queue.Empty:
                return
            except (EOFError, OSError):
                self.stopping = True
                return
            if message is None:
                self.stopping = True
                return
            self._control(message)
            if deadline is not None:
                return

    def _checkpoint(self, job: Job) -> None:
        """Between chunks: stop, cancel, or wait out a pause or a hold.

        A hold on the running job and a pause of the whole queue wait in the
        same loop. They are different commands to the user -- one stops
        everything, one stops this -- but from inside a copy loop they are the
        same instruction, and writing them as one place to wait is what keeps a
        cancel answerable while either is in force.
        """
        self._pump()
        if self.stopping:
            raise _Stopped()
        if job.id in self.cancelled:
            raise _Cancelled()
        while self.paused or job.id in self.held:
            self._pump(timeout=0.2)
            if self.stopping:
                raise _Stopped()
            if job.id in self.cancelled:
                raise _Cancelled()

    def _emit(self, job: int, kind: Progress, payload: dict | None = None,
              message: str = "") -> None:
        payload = payload or {}
        running = self._running.get(job)
        if running is not None and kind is Progress.FAILED_ITEM:
            failures = running[3]
            if len(failures) < history.PROBLEMS:
                name = payload.get("name", "")
                failures.append(f"{name}: {message}" if name else message)
        if running is not None and kind is Progress.DONE:
            # Carried on the DONE itself as well as written, so the window's
            # list of this session's jobs is the same entry the file holds
            # rather than a second account of the job built on the other side.
            done_job, started, began, failures = self._running.pop(job)
            payload = {**payload, "history": history.entry(
                done_job.kind.value, done_job.sources, done_job.destination,
                started=started, seconds=time.monotonic() - began,
                payload=payload, message=message, problems=failures,
                only=done_job.only)}
            if self.history_path:
                history.record(self.history_path, payload["history"])
        try:
            self.outbox.put(Event(job=job, kind=kind, payload=payload,
                                  message=message))
        except (OSError, ValueError):  # the parent closed the queue
            self.stopping = True

    # ------------------------------------------------------------- one job

    def _run(self, job: Job) -> None:
        self._running[job.id] = (job, time.time(), time.monotonic(), [])
        self._emit(job.id, Progress.STARTED, {
            "kind": job.kind.value, "destination": job.destination,
            "sources": len(job.sources),
        })
        if job.kind in (JobKind.RECYCLE, JobKind.ERASE) and any(
                _inside_archive(source) for source in job.sources):
            # 0.41: nothing inside an archive is deleted here; see READ_ONLY.
            self._emit(job.id, Progress.FAILED_ITEM, {"name": ""}, message=archive.READ_ONLY)
            self._emit(job.id, Progress.DONE, {"failed": len(job.sources)},
                       message=archive.READ_ONLY)
            return
        if job.kind in (JobKind.SPLIT, JobKind.JOIN):
            self._split_or_join(job)
            return
        if job.kind is JobKind.RECYCLE:
            self._recycle(job)
            return
        if job.kind is JobKind.ERASE:
            self._erase(job)
            return
        self._move_or_copy(job)

    def _move_or_copy(self, job: Job) -> None:
        totals = Totals()
        sources = list(job.sources)
        # 0.41: an archive is read-only here. Copying out of one is allowed --
        # that is extraction -- and nothing else: a move out would have to
        # rewrite the archive to remove the source, and a copy or move into
        # one would have to rewrite it to add. Refused per source, with the
        # reason, before anything is scanned.
        refused = self._archive_refusals(job, sources)
        if refused:
            for source in refused:
                totals.failed += 1
                self._emit(job.id, Progress.FAILED_ITEM,
                           {"name": _leaf(source)}, message=archive.READ_ONLY)
            sources = [source for source in sources if source not in refused]

        # A cancel is caught here rather than by the loop, so that the job can
        # still say what it managed before it was stopped. "Cancelled" on its
        # own tells the user nothing about what is now in the destination.
        try:
            if job.rename:
                problem = _duplicate_problem(job)
                if problem:
                    totals.failed += len(job.sources) or 1
                    self._emit(job.id, Progress.FAILED_ITEM,
                               {"name": job.rename}, message=problem)
                    sources = []

            if job.kind is JobKind.MOVE:
                sources = self._rename_what_can_be_renamed(job, sources, totals)

            if sources:
                self._emit(job.id, Progress.SCANNING)
                items, unreadable = self._scan(job, sources, totals=totals)
                totals.failed += len(unreadable)
                for source, problem, folder in unreadable:
                    self._emit(job.id, Progress.FAILED_ITEM,
                               _retryable(source, folder), message=problem)
                total_bytes = sum(item.size for item in items if not item.is_dir)
                files = sum(1 for item in items if not item.is_dir)
                self._emit(job.id, Progress.SCANNED,
                           {"files": files, "bytes": total_bytes})
                short = self._room_for(job, total_bytes)
                if short is not None:
                    needed, free = short
                    totals.failed += files
                    self._emit(job.id, Progress.REFUSED, {
                        "destination": job.destination,
                        "needed": needed, "free": free,
                    })
                else:
                    self._transfer(job, items, totals, total_bytes)
                    if job.kind is JobKind.MOVE:
                        self._prune(job, items, totals)
        except _Cancelled:
            totals.cancelled = True
            self.cancelled.discard(job.id)

        self._emit(job.id, Progress.DONE, {
            "copied": totals.copied, "skipped": totals.skipped,
            "failed": totals.failed, "bytes": totals.bytes,
            "cancelled": totals.cancelled,
            "left_out": totals.left_out, "redated": totals.redated,
        })

    def _archive_refusals(self, job: Job, sources: list[str]) -> list[str]:
        into_archive = _inside_archive(job.destination) or any(
            _inside_archive(folder) for folder in (job.into or ()))
        if into_archive:
            return list(sources)
        if job.kind is JobKind.MOVE:
            return [source for source in sources if _inside_archive(source)]
        return []

    # ---------------------------------------------------------------- deletes

    def _recycle(self, job: Job) -> None:
        """The Recycle Bin, in one shell call, and nothing pretending otherwise.

        `worker._delete` is the handler rather than a copy of it here. The same
        call has to serve the elevated retry, and a second implementation of a
        destructive operation is a second implementation that only gets tested
        half the time.

        The `interruptible: False` on the first event is the important part of
        this method. The shell call is atomic and gives nothing back until it
        has finished, so pause, hold and cancel do not apply to it -- and a
        queue that showed those buttons anyway would be lying about what
        clicking them does. Cancelling before it starts still works; that is
        what the queue is for.
        """
        sources = list(job.sources)
        unreadable = 0
        if job.only:
            found = self._backups(job)
            if found is None:
                return
            sources, unreadable = found
        self._emit(job.id, Progress.REMOVING, {
            "name": "", "done": 0, "total": len(sources),
            "interruptible": False,
        })
        if not sources:
            self._emit(job.id, Progress.DONE, {
                "copied": 0, "skipped": 0, "failed": unreadable, "bytes": 0,
                "cancelled": False})
            return
        try:
            from app.io import worker  # deferred: it imports pywin32 on Windows
            _deleted, problem, code = worker.recycle(sources)
            if problem and code == 0:
                # Not the shell refusing -- the shell was never asked (no
                # pywin32). Nothing was touched, so there is nothing to look at.
                self._emit(job.id, Progress.FAILED_ITEM, {"name": ""}, message=problem)
                self._emit(job.id, Progress.DONE, {
                    "copied": 0, "skipped": 0, "failed": len(sources),
                    "bytes": 0, "cancelled": False})
                return
            # 0.58.1: what is still there, looked at rather than inferred. The
            # shell takes the list as one operation and stops at the first file
            # it cannot move -- one somebody has open, most often -- so a
            # refusal can mean "the first eleven went and the last four did
            # not", and the old account of it was "0 deleted" with nothing
            # named. Whatever is left gets one more attempt after a pause long
            # enough for a preview or a virus scanner to let go of it.
            left = _still_there(sources)
            if left:
                time.sleep(RECYCLE_SETTLE)
                _again, later, later_code = worker.recycle(left)
                if later:
                    problem, code = later, later_code
                left = _still_there(left)
        except Exception as exc:  # noqa: BLE001 - a job must always end
            self._emit(job.id, Progress.DONE, {"failed": len(sources)},
                       message=_describe(exc))
            return
        for source in left:
            reason = problem or "still there after the delete"
            self._emit(job.id, Progress.FAILED_ITEM, {
                **_retryable(source, ""), "path": source,
                "denied": code in _DENIED_CODES,
            }, message=reason + holders.note(paths.api(source)))
        self._emit(job.id, Progress.DONE, {
            "copied": len(sources) - len(left), "skipped": 0,
            "failed": len(left) + unreadable, "bytes": 0, "cancelled": False,
        })

    def _backups(self, job: Job) -> tuple[list[str], int] | None:
        """0.60: the files a clean-up recycles -- those under its folders whose
        names match `job.only` -- and how many places could not be read; or
        None when the job has already ended.

        The same walk a copy makes, so a link is not followed out of the
        folder and an unreadable folder is reported rather than skipped
        silently. Walked here, in the ops process, rather than listed by the
        window: the window never touches the filesystem, and a day folder of
        site folders on a share is exactly the walk that can hang.

        Before the shell call, so a cancel during the walk still stops it
        with nothing removed.
        """
        self._emit(job.id, Progress.SCANNING)
        try:
            items, unreadable = self._scan(job, job.sources, destination="")
        except _Cancelled:
            self.cancelled.discard(job.id)
            self._emit(job.id, Progress.DONE, {
                "copied": 0, "skipped": 0, "failed": 0, "bytes": 0,
                "cancelled": True})
            return None
        for source, problem, _folder in unreadable:
            self._emit(job.id, Progress.FAILED_ITEM,
                       _retryable(source, ""), message=problem)
        return ([item.source for item in items
                 if not item.is_dir and _matches(_leaf(item.source), job.only)],
                len(unreadable))

    def _erase(self, job: Job) -> None:
        """Delete permanently, item by item, so it can be watched and stopped.

        The walk is the same one a copy does, and the deletion runs it
        backwards: files first, then the folders that held them, deepest first.
        `os.rmdir` rather than a recursive remove for the reason `_prune` gives
        -- a folder that still holds something refuses to go, and after a
        cancel or a skipped file that refusal is the correct outcome rather
        than a fault.

        A cancel leaves what has not been reached alone. There is no way to put
        back what has, and none is offered: an erase that could be half undone
        would be a recycle, and that is the other command.
        """
        totals = Totals()
        try:
            items, unreadable = self._scan(job, job.sources, destination="")
            totals.failed += len(unreadable)
            for source, problem, _folder in unreadable:
                self._emit(job.id, Progress.FAILED_ITEM,
                           _retryable(source, ""), message=problem)
            files = [item for item in items if not item.is_dir]
            self._emit(job.id, Progress.SCANNED,
                       {"files": len(files), "bytes": sum(i.size for i in files)})

            for index, item in enumerate(files):
                self._checkpoint(job)
                try:
                    self._unlink(job, item.source)
                except OSError as exc:
                    totals.failed += 1
                    # `denied` is what lets the window offer to run this one
                    # item as administrator, the same offer the worker path
                    # makes when it is refused. Nothing else in the payload
                    # tells the difference between "you may not" and "it is
                    # gone", and only one of those is worth a consent prompt.
                    self._emit(job.id, Progress.FAILED_ITEM,
                               {**_retryable(item.source, ""),
                                "path": item.source, "denied": _is_denied(exc)},
                               message=_describe(exc))
                    continue
                totals.copied += 1
                totals.bytes += item.size
                self._removed(job, os.path.basename(item.source),
                              index + 1, len(files))
            if files:
                self._removed(job, "", len(files), len(files), force=True)
            self._prune(job, items, totals)
        except _Cancelled:
            totals.cancelled = True
            self.cancelled.discard(job.id)

        self._emit(job.id, Progress.DONE, {
            "copied": totals.copied, "skipped": totals.skipped,
            "failed": totals.failed, "bytes": totals.bytes,
            "cancelled": totals.cancelled,
        })

    def _unlink(self, job: Job, path: str) -> None:
        """Remove one file, retrying the same lock a copy would retry.

        A file somebody has open refuses to be deleted exactly as it refuses to
        be overwritten, and it is worth the same short wait for the same reason.
        A read-only attribute is cleared first: the shell does that silently on
        a recycle, and an erase that stopped on it would be the one delete in
        the application that failed on files Explorer removes without comment.
        """
        cleared = False
        for attempt, delay in enumerate((0.0,) + RETRY_DELAYS):
            if delay:
                self._wait(job, delay)
            try:
                os.remove(paths.api(path))
                return
            except OSError as exc:
                if isinstance(exc, PermissionError) and not cleared:
                    # A read-only file and a file this account may not touch
                    # both arrive as a PermissionError, so the attribute is
                    # cleared once and the delete tried again. If that changed
                    # nothing it was the second kind.
                    cleared = True
                    try:
                        os.chmod(paths.api(path), 0o600)
                        os.remove(paths.api(path))
                        return
                    except OSError:
                        pass
                # A refusal is not worth waiting out. Windows reports "you may
                # not" and "somebody has it open" with the same errno, so the
                # winerror is what separates them -- and three seconds spent
                # per file on a folder of denied ones is minutes of waiting for
                # an answer that was known immediately.
                if (_is_denied(exc) or not _worth_retrying(exc)
                        or attempt == len(RETRY_DELAYS)):
                    raise

    def _removed(self, job: Job, name: str, done: int, total: int, *,
                 force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_tick < PROGRESS_INTERVAL:
            return
        self._last_tick = now
        self._emit(job.id, Progress.REMOVING, {
            "name": name, "done": done, "total": total, "interruptible": True,
        })

    # ------------------------------------------------------------ copy and move

    def _rename_what_can_be_renamed(self, job: Job, sources: list[str],
                                    totals: Totals) -> list[str]:
        """Move by rename where the destination allows it, before scanning.

        Before, not after, because the scan is the expensive part and a move
        within one volume does not need it. What comes back is the sources that
        have to be copied instead.
        """
        remaining: list[str] = []
        for source in sources:
            self._checkpoint(job)
            target = os.path.join(destination_of(job, source),
                                  _target_name(job, source))
            if os.path.exists(paths.api(target)):
                remaining.append(source)   # a conflict is decided in the copy path
                continue
            try:
                os.rename(paths.api(source), paths.api(target))
            except OSError:
                # Cross-volume, in-use, or anything else: the copy path will
                # attempt it properly and report what actually went wrong.
                remaining.append(source)
                continue
            totals.copied += 1
            self._emit(job.id, Progress.COPYING, {
                "name": os.path.basename(source), "instant": True,
                "done": totals.bytes, "total": totals.bytes,
            })
        return remaining

    def _room_for(self, job: Job, needed: int) -> tuple[int, int] | None:
        return room_for(job.destination, needed)

    def _scan(self, job: Job, sources: Iterable[str], *,
              destination: str | None = None, totals: Totals | None = None):
        """Walk the sources into a flat list of items, directories first.

        Directories come before their contents so that creating them is just
        another item rather than a special case inside the copy loop.

        `destination` is the job's unless it is given, and an erase gives `""`:
        it has no destination, so every item's target is empty and only
        `source` is ever read. One walk rather than two, because the walk is
        the part with the awkward cases in it -- a symlink that must not be
        followed, a folder that cannot be opened -- and those are worth having
        in one place whatever is going to be done with the result.

        `totals`, when given, is where a Duplicate Logix's files left out and
        names redated are counted (0.59); the walk is where both are decided.
        """
        items: list[Item] = []
        # (the path, what went wrong, the folder it was going into), the last
        # so a retry can put it where the first run would have.
        unreadable: list[tuple[str, str, str]] = []
        for source in sources:
            self._checkpoint(job)
            folder = (destination_of(job, source) if destination is None
                      else destination)
            target = (os.path.join(folder, _target_name(job, source))
                      if folder else "")
            member = _inside_archive(source)
            if member is not None:
                self._scan_archive(job, source, member, target, items, unreadable, folder)
                continue
            try:
                if (os.path.isdir(paths.api(source))
                        and not os.path.islink(paths.api(source))):
                    if target and _beside_itself(job, target):
                        target = _unique(target, whole=True)
                    items.append(Item(source, target, is_dir=True))
                    self._walk(job, source, target, items, unreadable, totals)
                else:
                    items.append(Item(source, target,
                                      size=os.path.getsize(paths.api(source))))
            except OSError as exc:
                unreadable.append((source, _describe(exc), folder))
        return items, unreadable

    def _scan_archive(self, job: Job, source: str, member: tuple[str, str],
                      target: str, items: list[Item],
                      unreadable: list[tuple[str, str, str]], folder: str) -> None:
        """A source inside an archive: its files and folders from the index."""
        arc, inner = member
        try:
            index = archive.index_for(arc, time.monotonic() + 600)
        except (OSError, archive.BadArchive, TimeoutError) as exc:
            unreadable.append((source, _describe(exc), folder))
            return
        entry = index.entry(inner) if inner else None
        is_folder = not inner or (entry is not None and entry.is_dir)
        if entry is None and inner:
            unreadable.append((source, f"{inner} is not in {os.path.basename(arc)}", folder))
            return
        if not is_folder:
            items.append(Item(source, target, size=entry.size, member=(arc, inner)))
            return
        items.append(Item(source, target, is_dir=True))
        base = inner.strip("\\")
        for path, child in index.files_under(inner):
            self._checkpoint(job)
            relative = path[len(base):].lstrip("\\") if base else path
            child_target = os.path.join(target, *relative.split("\\")) if target else ""
            child_source = f"{arc}\\{path}"
            if child.is_dir:
                items.append(Item(child_source, child_target, is_dir=True))
            else:
                items.append(Item(child_source, child_target, size=child.size,
                                  member=(arc, path)))

    def _walk(self, job: Job, source: str, target: str, items: list[Item],
              unreadable: list[tuple[str, str, str]],
              totals: Totals | None = None) -> None:
        try:
            scanner = os.scandir(paths.api(source))
        except OSError as exc:
            unreadable.append((source, _describe(exc), os.path.dirname(target)))
            return
        with scanner:
            for entry in scanner:
                self._checkpoint(job)
                # Joined here rather than taken from `entry.path`. The scan was
                # of `paths.api(source)`, so on Windows `entry.path` comes back
                # wearing the `\\?\` prefix -- and an item's source travels on
                # into failure reports, retries and erase's refusal offer, which
                # are exactly the places the prefix must never reach.
                child = os.path.join(source, entry.name)
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError as exc:
                    unreadable.append((child, _describe(exc), target))
                    continue
                if not is_dir and _left_out(job, entry.name):
                    if totals is not None:
                        totals.left_out += 1
                    continue
                name = _redated(job, entry.name)
                if name != entry.name and totals is not None:
                    totals.redated += 1
                child_target = os.path.join(target, name) if target else ""
                try:
                    if is_dir:
                        items.append(Item(child, child_target, is_dir=True))
                        self._walk(job, child, child_target, items, unreadable, totals)
                    else:
                        items.append(Item(child, child_target,
                                          size=entry.stat(follow_symlinks=False).st_size))
                except OSError as exc:
                    unreadable.append((child, _describe(exc), target))

    def _transfer(self, job: Job, items: list[Item], totals: Totals,
                  total_bytes: int) -> None:
        present = _Destination(items)
        lanes = _lanes_for(job, items)
        small = _SmallFiles(self, job, totals, total_bytes, present, lanes) \
            if lanes > 1 else None
        try:
            for item in items:
                self._checkpoint(job)
                if small is not None:
                    small.reap()
                if item.is_dir:
                    try:
                        os.makedirs(paths.api(item.target), exist_ok=True)
                    except OSError as exc:
                        totals.failed += 1
                        self._emit(job.id, Progress.FAILED_ITEM,
                                   _retryable(item.source, os.path.dirname(item.target)),
                                   message=_describe(exc))
                    continue

                target = item.target
                if small is not None and small.writing(target):
                    # Two sources landing on one name -- case, on a share a
                    # POSIX client wrote to. The first has to be on disk, and
                    # in `present`, before the second can be asked about.
                    small.drain()
                if present.has(target):
                    if small is not None:
                        # A conflict is settled with nothing in flight: a
                        # rename counts names on disk, and a name still being
                        # written is not on disk yet.
                        small.drain()
                    action = self._decide(job, item)
                    if action is Conflict.SKIP:
                        totals.skipped += 1
                        continue
                    if action is Conflict.RENAME:
                        target = _unique(target)

                if small is not None:
                    if small.takes(item):
                        small.submit(item, target)
                        continue
                    small.drain()

                try:
                    self._copy_file(job, item, target, totals, total_bytes)
                except _Cancelled:
                    raise
                except OSError as exc:
                    totals.failed += 1
                    self._emit(job.id, Progress.FAILED_ITEM,
                               _retryable(item.source, os.path.dirname(item.target)),
                               message=_describe(exc))
                    continue
                totals.copied += 1
                present.add(target)
                if job.kind is JobKind.MOVE:
                    self._remove_source(job, item, totals, target)
            if small is not None:
                small.drain()
        finally:
            if small is not None:
                small.close()

    def _copy_file(self, job: Job, item: Item, target: str, totals: Totals,
                   total_bytes: int) -> None:
        """Copy one file, in chunks, checking for pause and cancel between them.

        Not `shutil.copyfile`: that would copy a 4GB file with no way to stop
        and nothing to report while it ran.
        """
        # Where the byte count stood before the first attempt. A retry rewrites
        # the file from the start, so the count has to go back with it or a
        # locked file that succeeds on the third try reports three times its
        # size and the total stops meaning anything.
        started_at = totals.bytes
        self._copy_with_retries(
            job, item, target,
            attempt=lambda: self._stream(job, item, target, totals, total_bytes),
            before=lambda: setattr(totals, "bytes", started_at),
            wait=lambda seconds: self._wait(job, seconds))

    def _copy_with_retries(self, job: Job, item: Item, target: str, *,
                           attempt: Callable[[], None], before: Callable[[], None],
                           wait: Callable[[float], None]) -> None:
        """The bounded retry on a locked file, for one file however it is copied."""
        last_error: OSError | None = None
        for number, delay in enumerate((0.0,) + RETRY_DELAYS):
            if delay:
                wait(delay)
            before()
            try:
                attempt()
                return
            except (_Cancelled, _Stopped):
                raise
            except OSError as exc:
                last_error = exc
                if not _worth_retrying(exc) or number == len(RETRY_DELAYS):
                    raise
        if last_error is not None:  # pragma: no cover - the loop always raises
            raise last_error

    def _stream(self, job: Job, item: Item, target: str, totals: Totals,
                total_bytes: int) -> None:
        """Write beside the target, then rename onto it.

        Nothing half-written ever wears the real name. That matters twice: a
        cancel or a kill leaves no truncated file for someone to open next
        week and wonder about, and an overwrite either happens or does not --
        without this, cancelling half way through overwriting a file destroys
        the original and leaves a fragment in its place.

        The rename is within one folder, so it is a metadata operation even on
        a share, and it is the last thing that happens.
        """
        name = os.path.basename(item.source)
        done_before = totals.bytes

        def progress(done: int) -> None:
            totals.bytes = done_before + done
            self._tick(job, name, done, item.size, totals.bytes, total_bytes)

        self._write(job, item, target, progress, lambda: self._checkpoint(job))
        self._tick(job, name, item.size, item.size, totals.bytes, total_bytes,
                   force=True)

    def _write(self, job: Job, item: Item, target: str,
               progress: Callable[[int], None],
               checkpoint: Callable[[], None]) -> None:
        """The bytes of one file onto a partial beside `target`, then the rename.

        Shared by the one-at-a-time path and the small-file lanes (0.64), so
        there is one implementation of the write-beside-and-rename however
        many files are in flight. `checkpoint` is the only thing that differs:
        the queue's own on the main thread, which also takes control messages,
        and a lane's, which only reads what the main thread took.
        """
        # Set only once a partial of ours exists, so a failure never removes
        # somebody else's file that happened to have the partial's name.
        partial: str | None = None
        try:
            if item.member is not None:
                # 0.41: out of an archive. The same write-beside-and-rename;
                # only where the bytes come from differs.
                partial = _partial_name(target)
                archive.extract(item.member[0], item.member[1], partial,
                                progress=progress, checkpoint=checkpoint)
            elif win32file is not None:
                partial = self._copy_native(job, item, target, progress,
                                            checkpoint=checkpoint)
            else:
                partial = _partial_name(target)
                self._copy_portable(job, item, partial, progress,
                                    checkpoint=checkpoint)
            _replace_onto(partial, target)
        except BaseException:
            if partial is not None:
                _discard(partial)
            raise

    def _copy_native(self, job: Job, item: Item, target: str,
                     progress: Callable[[int], None], *,
                     checkpoint: Callable[[], None] | None = None) -> str:
        """`CopyFileEx` onto a partial name, which is returned once written.

        The partial is created with fail-if-exists rather than looked for
        first: the look is one more round trip per file, and a stale partial
        is rare enough that paying for it only when one is there is the right
        way round.
        """
        flags = _COPY_FILE_FAIL_IF_EXISTS
        if item.size >= UNBUFFERED_FROM:
            flags |= _COPY_FILE_NO_BUFFERING
        partial = target + PARTIAL_SUFFIX
        try:
            self._copy_file_ex(job, item.source, partial, flags, progress,
                               checkpoint=checkpoint)
        except FileExistsError:
            partial = _partial_name(target)
            self._copy_file_ex(job, item.source, partial, flags, progress,
                               checkpoint=checkpoint)
        return partial

    def _copy_file_ex(self, job: Job, source: str, partial: str, flags: int,
                      progress: Callable[[int], None], *,
                      checkpoint: Callable[[], None] | None = None) -> None:
        """One `CopyFileEx`, with the checkpoint in its progress routine.

        The routine cannot raise into Windows, so a cancel is carried out of it
        by hand: it answers PROGRESS_CANCEL, Windows stops and removes what it
        wrote, and the exception that asked for the stop is raised here. A
        pause simply does not return from the routine until it is over, which
        holds the two handles open for the length of the pause.

        A copy the server does itself -- both ends on one server -- may call
        the routine only at the start and the end. It is also over in a
        fraction of the time, which is the trade.
        """
        stopped: list[BaseException] = []
        check = checkpoint or (lambda: self._checkpoint(job))

        def routine(total: int, transferred: int, *_rest: Any) -> int:
            try:
                check()
                progress(transferred)
            except BaseException as exc:  # noqa: BLE001 - carried out below
                stopped.append(exc)
                return win32file.PROGRESS_CANCEL
            return win32file.PROGRESS_CONTINUE

        try:
            win32file.CopyFileEx(paths.api(source), paths.api(partial), routine,
                                 None, False, flags)
        except pywintypes.error as exc:
            if stopped:
                _discard(partial)
                raise stopped[0] from None
            if exc.winerror in _ERROR_FILE_EXISTS:
                # Not ours: nothing was written, so nothing is discarded.
                raise FileExistsError(0, exc.strerror, partial, exc.winerror) from None
            _discard(partial)
            # An OSError carrying the Win32 code, so the retry rule and the
            # elevation offer read it exactly as they read one from `open`.
            raise OSError(0, exc.strerror, source, exc.winerror) from None
        if stopped:  # pragma: no cover - a cancel always fails the call
            _discard(partial)
            raise stopped[0]

    def _copy_portable(self, job: Job, item: Item, partial: str,
                       progress: Callable[[int], None], *,
                       checkpoint: Callable[[], None] | None = None) -> None:
        """The loop that ran everywhere until 0.29.14, kept for off Windows."""
        check = checkpoint or (lambda: self._checkpoint(job))
        with (open(paths.api(item.source), "rb") as source,
              open(paths.api(partial), "wb") as sink):
            done = 0
            while True:
                check()
                chunk = source.read(CHUNK)
                if not chunk:
                    break
                sink.write(chunk)
                done += len(chunk)
                progress(done)
        shutil.copystat(paths.api(item.source), paths.api(partial))

    def _remove_source(self, job: Job, item: Item, totals: Totals,
                       written: str) -> None:
        """Delete a moved file, and only once its copy is the right size.

        The check is cheap and the failure it guards against is not: a move
        that deleted the original after a truncated copy is the one bug in a
        file manager that cannot be apologised for.
        """
        try:
            if os.path.getsize(paths.api(written)) != item.size:
                raise OSError(f"{os.path.basename(written)} is not the "
                              f"size it should be; the original was kept")
            os.remove(paths.api(item.source))
        except OSError as exc:
            totals.failed += 1
            self._emit(job.id, Progress.FAILED_ITEM,
                       {"name": os.path.basename(item.source)},
                       message=_describe(exc))

    def _prune(self, job: Job, items: list[Item], totals: Totals) -> None:
        """After a move, remove the source folders, deepest first.

        `os.rmdir` rather than a recursive delete, and that is the safety in
        it: a folder that still holds something -- a file that was skipped,
        one that failed -- refuses to go, which is exactly right.
        """
        for item in sorted((i for i in items if i.is_dir),
                           key=lambda i: len(i.source), reverse=True):
            try:
                os.rmdir(paths.api(item.source))
            except OSError:
                pass  # not empty, and that is information rather than a fault

    # ------------------------------------------------------------ conflicts

    def _decide(self, job: Job, item: Item) -> Conflict:
        """What to do about a target that already exists.

        The rule for the job can be set once and applied to everything after
        it; until then every collision is a question, and the job waits.
        """
        rule = self.rules.get(job.id, job.conflict)
        if rule is Conflict.ASK:
            rule = self._ask(job, item)
        if rule is Conflict.NEWER:
            try:
                newer = (os.path.getmtime(paths.api(item.source))
                         > os.path.getmtime(paths.api(item.target)))
            except OSError:
                newer = True
            return Conflict.OVERWRITE if newer else Conflict.SKIP
        return rule

    def _ask(self, job: Job, item: Item) -> Conflict:
        self._emit(job.id, Progress.CONFLICT, {
            "name": os.path.basename(item.source),
            "source": _describe_file(item.source),
            "target": _describe_file(item.target),
        })
        while True:
            answer = self.answers.pop(job.id, None)
            if answer is not None:
                if answer.apply_to_all:
                    self.rules[job.id] = answer.action
                return answer.action
            self._checkpoint(job)
            self._pump(timeout=0.2)

    # -------------------------------------------------------------- plumbing

    def _wait(self, job: Job, seconds: float) -> None:
        """Sleep, but stay answerable while doing it."""
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            self._checkpoint(job)
            time.sleep(min(0.1, max(0.0, until - time.monotonic())))

    # ------------------------------------------------------ 0.44 split, join

    def _split_or_join(self, job: Job) -> None:
        """One file into parts, or parts into one file.

        Both keep the copy's two promises: each output is written beside its
        name and renamed onto it, so a cancel leaves no truncated part or file
        wearing a real name; and nothing already there is overwritten -- a
        split whose part names are taken, or a join whose file exists, is
        refused before anything is written, with the name that is in the way.
        """
        totals = Totals()
        try:
            if job.kind is JobKind.SPLIT:
                plan, problem = _split_plan(job)
            else:
                plan, problem = _join_plan(job)
            if problem:
                totals.failed += 1
                self._emit(job.id, Progress.FAILED_ITEM,
                           {"name": _leaf(job.sources[0]) if job.sources else ""},
                           message=problem)
            else:
                total = sum(size for _path, _offset, size, _target in plan)
                outputs = sorted({target for *_rest, target in plan})
                self._emit(job.id, Progress.SCANNED, {"files": len(outputs), "bytes": total})
                self._write_plan(job, plan, totals, total)
        except _Cancelled:
            totals.cancelled = True
            self.cancelled.discard(job.id)
        except OSError as exc:
            totals.failed += 1
            self._emit(job.id, Progress.FAILED_ITEM, {"name": ""}, message=_describe(exc))
        self._emit(job.id, Progress.DONE, {
            "copied": totals.copied, "skipped": 0, "failed": totals.failed,
            "bytes": totals.bytes, "cancelled": totals.cancelled,
        })

    def _write_plan(self, job: Job, plan, totals: Totals, total: int) -> None:
        """`plan` is (source, offset, length, target) pieces, in order; each
        target is written from its pieces to a partial and then renamed."""
        by_target: dict[str, list] = {}
        order: list[str] = []
        for piece in plan:
            if piece[3] not in by_target:
                order.append(piece[3])
            by_target.setdefault(piece[3], []).append(piece)
        for target in order:
            partial = _partial_name(target)
            name = os.path.basename(target)
            written = 0
            try:
                with open(paths.api(partial), "xb") as sink:
                    for source, offset, length, _target in by_target[target]:
                        with open(paths.api(source), "rb") as handle:
                            handle.seek(offset)
                            left = length
                            while left > 0:
                                self._checkpoint(job)
                                block = handle.read(min(CHUNK, left))
                                if not block:
                                    raise OSError(f"{os.path.basename(source)} ended early")
                                sink.write(block)
                                left -= len(block)
                                written += len(block)
                                totals.bytes += len(block)
                                self._tick(job, name, written, written + left,
                                           totals.bytes, total)
                os.replace(paths.api(partial), paths.api(target))
            except BaseException:
                _discard(partial)
                raise
            totals.copied += 1
            self._tick(job, name, written, written, totals.bytes, total, force=True)

    def _tick(self, job: Job, name: str, item_done: int, item_total: int,
              done: int, total: int, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_tick < PROGRESS_INTERVAL:
            return
        self._last_tick = now
        self._emit(job.id, Progress.COPYING, {
            "name": name, "item_done": item_done, "item_total": item_total,
            "done": done, "total": total,
        })


def _lanes_for(job: Job, items: list[Item]) -> int:
    """How many files this job may have in flight: `Job.lanes` when either end
    is on a share and there is more than one small file, otherwise one.

    Local to local stays one at a time. Two writes at once on one spinning
    disk is the seek storm the queue's one-job-at-a-time rule exists to avoid,
    and on a local SSD a small file is over before a second one would help.
    """
    if job.lanes <= 1:
        return 1
    ends = {paths.volume_key(job.destination)}
    ends.update(paths.volume_key(source) for source in job.sources)
    if ends == {paths.LOCAL_VOLUME_KEY}:
        return 1
    small = 0
    for item in items:
        if not item.is_dir and item.member is None and item.size < PARALLEL_BELOW:
            small += 1
            if small > 1:
                return job.lanes
    return 1


class _Lane:
    """A lane's view of the job's state: read-only, because only the main
    thread takes control messages off the queue."""

    def __init__(self, runner: "Runner", job: Job) -> None:
        self._runner = runner
        self._job = job

    def check(self) -> None:
        runner, job = self._runner, self._job
        while True:
            if runner.stopping:
                raise _Stopped()
            if job.id in runner.cancelled:
                raise _Cancelled()
            if not (runner.paused or job.id in runner.held):
                return
            time.sleep(0.1)

    def wait(self, seconds: float) -> None:
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            self.check()
            time.sleep(min(0.1, max(0.0, until - time.monotonic())))


class _SmallFiles:
    """0.64: the small files of one job, several at a time, on threads.

    Everything that decides anything stays on the main thread: conflicts and
    the questions they raise, the counts, the progress events, the removal of
    a moved source. A lane only runs `_write` -- the same write beside and
    rename onto the target as one file at a time -- so both invariants of the
    engine hold exactly as they did, for each file: nothing half written ever
    wears the real name, and a move deletes a source only once its copy has
    been checked by size, which happens here, on the main thread, after the
    lane has finished.

    Threads rather than processes: each one spends its time inside
    `CopyFileEx` or a read, which let go of the GIL, and a cancel has to
    reach them through the runner's state rather than across another queue.
    """

    def __init__(self, runner: "Runner", job: Job, totals: Totals, total_bytes: int,
                 present: "_Destination", lanes: int) -> None:
        from concurrent.futures import ThreadPoolExecutor

        self._runner = runner
        self._job = job
        self._totals = totals
        self._total_bytes = total_bytes
        self._present = present
        self._lanes = lanes
        self._lane = _Lane(runner, job)
        self._pool = ThreadPoolExecutor(max_workers=lanes,
                                        thread_name_prefix="fm-ops-lane")
        #: future -> (item, target, the bytes it has written so far as [n])
        self._flight: dict[Any, tuple[Item, str, list[int]]] = {}
        self._targets: set[str] = set()
        self._finished_bytes = totals.bytes
        self._last_name = ""

    def takes(self, item: Item) -> bool:
        return item.member is None and item.size < PARALLEL_BELOW

    def writing(self, target: str) -> bool:
        return target.casefold() in self._targets

    def submit(self, item: Item, target: str) -> None:
        while len(self._flight) >= self._lanes:
            self._wait_for_one()
        if not self._flight:
            # A large file may have gone alone since the last small one, and
            # its bytes are in the totals but not in this count.
            self._finished_bytes = self._totals.bytes
        done = [0]

        def progress(written: int) -> None:
            done[0] = written

        def run() -> None:
            self._runner._copy_with_retries(
                self._job, item, target,
                attempt=lambda: self._runner._write(self._job, item, target,
                                                    progress, self._lane.check),
                before=lambda: progress(0),
                wait=self._lane.wait)

        future = self._pool.submit(run)
        self._flight[future] = (item, target, done)
        self._targets.add(target.casefold())
        self._last_name = os.path.basename(item.source)

    def reap(self) -> None:
        """Settle the files that have finished, on the main thread."""
        if not self._flight:
            return          # the totals are the one-at-a-time path's just now
        stop: BaseException | None = None
        for future in [f for f in self._flight if f.done()]:
            item, target, _done = self._flight.pop(future)
            self._targets.discard(target.casefold())
            error = future.exception()
            runner, job, totals = self._runner, self._job, self._totals
            if isinstance(error, (_Cancelled, _Stopped)):
                stop = stop or error
                continue
            if error is not None and not isinstance(error, OSError):
                stop = stop or error
                continue
            if isinstance(error, OSError):
                totals.failed += 1
                runner._emit(job.id, Progress.FAILED_ITEM,
                             _retryable(item.source, os.path.dirname(item.target)),
                             message=_describe(error))
                continue
            self._finished_bytes += item.size
            totals.copied += 1
            self._present.add(target)
            if job.kind is JobKind.MOVE:
                runner._remove_source(job, item, totals, target)
        self._count()
        if stop is not None:
            raise stop

    def drain(self) -> None:
        """Wait until nothing is in flight, staying answerable meanwhile."""
        while self._flight:
            self._wait_for_one()
        self.reap()

    def close(self) -> None:
        """Let every lane end -- on a cancel they stop at their next check and
        remove their partials -- before the job reports anything."""
        from concurrent.futures import wait

        if self._flight:
            wait(list(self._flight))
            try:
                self.reap()
            except (_Cancelled, _Stopped):
                pass
        self._pool.shutdown(wait=True)

    def _wait_for_one(self) -> None:
        from concurrent.futures import FIRST_COMPLETED, wait

        self._runner._checkpoint(self._job)
        wait(list(self._flight), timeout=0.1, return_when=FIRST_COMPLETED)
        self.reap()

    def _count(self) -> None:
        totals = self._totals
        totals.bytes = self._finished_bytes + sum(done[0] for _i, _t, done
                                                  in self._flight.values())
        self._runner._tick(self._job, self._last_name, 0, 0, totals.bytes,
                           self._total_bytes)


# --------------------------------------------------------------------------
# The parent side.
# --------------------------------------------------------------------------


class Transfers:
    """Owns the ops process and delivers its events to one handler.

    The handler runs on this object's reader thread, exactly like the pool's
    reply handlers, and for the same reason nothing in `ui` may be touched from
    it. `core` marshals onto the UI thread.

    The process is started on the first job rather than at launch. Someone who
    never copies anything never pays for a second process.
    """

    def __init__(self, on_event: Callable[[Event], None], *, context: Any = None,
                 history_path: str = "") -> None:
        self._history_path = history_path
        self._ctx = context or mp.get_context("spawn")
        self._on_event = on_event
        self._lock = threading.RLock()
        self._process: Any = None
        self._inbox: Any = None
        self._outbox: Any = None
        self._reader: threading.Thread | None = None
        self._stopping = False
        self._ids = iter(range(1, 1 << 30))

    # ------------------------------------------------------------- commands

    def submit(self, kind: JobKind, sources: Iterable[str], destination: str = "", *,
               conflict: Conflict = Conflict.ASK, rename: str = "",
               into: Iterable[str] = (), part_size: int = 0,
               redate: tuple[str, str] = (), skip: Iterable[str] = (),
               only: Iterable[str] = (), lanes: int = 1) -> int:
        job = Job(id=next(self._ids), kind=kind, sources=tuple(sources),
                  destination=destination, conflict=conflict, rename=rename,
                  into=tuple(into), part_size=int(part_size),
                  redate=tuple(redate), skip=tuple(skip), only=tuple(only),
                  lanes=max(1, int(lanes)))
        with self._lock:
            self._ensure()
            self._inbox.put(("enqueue", job))
        return job.id

    def cancel(self, job_id: int) -> None:
        self._send(("cancel", job_id))

    def hold(self, job_id: int) -> None:
        self._send(("hold", job_id))

    def release(self, job_id: int) -> None:
        self._send(("release", job_id))

    def reorder(self, job_id: int, delta: int) -> None:
        """Move a waiting job `delta` places. Negative is towards the front."""
        self._send(("reorder", (job_id, delta)))

    def pause(self) -> None:
        self._send(("pause", None))

    def resume(self) -> None:
        self._send(("resume", None))

    def answer(self, job_id: int, action: Conflict, *, apply_to_all: bool = False) -> None:
        self._send(("answer", Answer(job=job_id, action=action,
                                     apply_to_all=apply_to_all)))

    @property
    def running(self) -> bool:
        with self._lock:
            return self._process is not None and self._process.is_alive()

    def shutdown(self, timeout: float = 2.0) -> None:
        """Ask the process to stop, then insist.

        Whatever was in flight is abandoned rather than finished: a transfer
        that outlives its window needs a process that is not this one's child,
        and until that exists the honest thing is for the window to say what is
        still running before it closes.
        """
        with self._lock:
            self._stopping = True
            process, inbox = self._process, self._inbox
            self._process = self._inbox = None
        if process is None:
            return
        try:
            inbox.put(("stop", None))
        except (OSError, ValueError):
            pass
        process.join(timeout)
        if process.is_alive():
            process.terminate()
            process.join(1.0)

    # -------------------------------------------------------------- internals

    def _send(self, message: tuple) -> None:
        with self._lock:
            if self._inbox is None:
                return
            try:
                self._inbox.put(message)
            except (OSError, ValueError):
                pass

    def _ensure(self) -> None:
        if self._process is not None and self._process.is_alive():
            return
        self._stopping = False
        self._inbox = self._ctx.Queue()
        self._outbox = self._ctx.Queue()
        self._process = self._ctx.Process(
            target=run, args=(self._inbox, self._outbox, self._history_path),
            name="fm-ops", daemon=True,
        )
        self._process.start()
        self._reader = threading.Thread(target=self._read, args=(self._outbox,),
                                        name="fm-ops-reader", daemon=True)
        self._reader.start()

    def _read(self, outbox: Any) -> None:
        while True:
            try:
                event = outbox.get(timeout=0.2)
            except queue.Empty:
                with self._lock:
                    if self._stopping or self._outbox is not outbox:
                        return
                continue
            except (EOFError, OSError, ValueError):
                return
            try:
                self._on_event(event)
            except Exception:  # noqa: BLE001 - a bad handler must not end the reader
                pass


# --------------------------------------------------------------------------
# Helpers.
# --------------------------------------------------------------------------


class _Destination:
    """Whether a target exists, asked once per busy folder rather than per file.

    A copy of 5,000 small files into a folder used to ask the share about each
    name before writing it -- 5,000 round trips spent on a question that one
    listing answers. Folders receiving only a few files are still asked name by
    name; see `LIST_DESTINATION_FROM`.

    Two cases go back to asking the file system even in a listed folder,
    because a name comparison would answer them wrongly: a listing that failed,
    and a name with a `~` in it, which Windows may resolve to another file's
    short 8.3 alias -- and replacing that would overwrite a file no conflict
    prompt ever named.
    """

    def __init__(self, items: Iterable[Item]) -> None:
        self._counts = Counter(os.path.dirname(i.target) for i in items
                               if not i.is_dir)
        self._names: dict[str, set[str] | None] = {}

    def has(self, target: str) -> bool:
        folder, name = os.path.split(target)
        names = self._listed(folder) if "~" not in name else None
        if names is None:
            return os.path.exists(paths.api(target))
        return name.casefold() in names

    def add(self, target: str) -> None:
        """A file this job wrote. Two source names differing only in case --
        a share a POSIX client wrote to -- land on one Windows name, and the
        second must be asked about rather than silently written over the first.
        """
        folder, name = os.path.split(target)
        names = self._names.get(folder)
        if names is not None:
            names.add(name.casefold())

    def _listed(self, folder: str) -> set[str] | None:
        if self._counts.get(folder, 0) < LIST_DESTINATION_FROM:
            return None
        if folder not in self._names:
            try:
                with os.scandir(paths.api(folder)) as entries:
                    self._names[folder] = {e.name.casefold() for e in entries}
            except OSError:
                self._names[folder] = None
        return self._names[folder]


def _still_there(sources: Iterable[str]) -> list[str]:
    """The sources a delete did not remove, in their order.

    Gone means the name is not there. A path that cannot be asked about -- the
    share stopped answering between the delete and the look -- is counted as
    still there: claiming a file was deleted because nobody could check is the
    wrong way round to be wrong.
    """
    left = []
    for source in sources:
        try:
            os.lstat(paths.api(source))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            pass
        left.append(source)
    return left


def _retryable(source: str, into: str) -> dict:
    """A failure payload that says what to run again, and where it was going.

    Only failures where running the same item again is the whole remedy carry
    `source`. A move whose copy landed but whose original would not go is the
    case left out on purpose: retrying it would copy a second time onto the
    file that is already there, and the question it would raise is not the one
    anybody pressed Retry to be asked.
    """
    return {"name": os.path.basename(source), "source": source, "into": into}


def _left_out(job: Job, name: str) -> bool:
    """0.59: whether a file of this name is one the job's skip patterns keep
    out of the copy. Case-blind, as Windows is: Logix writes `.BAK000.acd`
    and a person typing the pattern writes `*.bak*.ACD`."""
    return _matches(name, job.skip)


def _matches(name: str, patterns: Iterable[str]) -> bool:
    """Whether a file name matches any of these wildcard patterns, ignoring
    case. Empty patterns match nothing."""
    lowered = name.lower()
    return any(fnmatch.fnmatchcase(lowered, pattern.lower())
               for pattern in patterns if pattern)


def _redated(job: Job, name: str) -> str:
    """0.59: the name an item inside a Duplicate Logix is written under.

    Its own unless it carries the day being duplicated from, which becomes
    the day being duplicated to; see `dates.redated`. A job without `redate`,
    or with one that does not read as two dates, changes nothing.
    """
    if len(job.redate) != 2:
        return name
    try:
        old, new = (datetime.date.fromisoformat(day) for day in job.redate)
    except ValueError:
        return name
    return dates.redated(name, old, new)


def _beside_itself(job: Job, target: str) -> bool:
    """0.59: a folder copied, keep-both, onto a name that is already there.

    What a folder copied and pasted into the folder it is in comes to: its
    target is itself. Before 0.59 the folder was "created" with `exist_ok`
    and every file in it then collided with itself, so the copy landed
    *inside the original* as `a (2).txt`, `b (2).txt` -- a mess in the very
    folder the copy was made to protect. Keep-both for a folder means a
    second folder, which is what Explorer does and what the paste meant.

    Only for keep-both set on the job. A folder copied onto one of the same
    name with the question still to ask is a merge somebody may well want,
    and a duplicate already refuses a name that is taken.
    """
    return (not job.rename and job.conflict is Conflict.RENAME
            and os.path.lexists(paths.api(target)))


def _target_name(job: Job, source: str) -> str:
    """The name a source takes at the destination: its own, or a duplicate's.

    A path inside an archive is joined with backslashes whatever the platform,
    so its last part is found with both separators in mind.

    A Duplicate Logix's retry (0.59) has no `rename` but does have `redate`,
    so a file that failed under its old day lands under the new one.
    """
    return job.rename or _redated(job, _leaf(source))


def _split_plan(job: Job):
    """The pieces of a split, or why it cannot run."""
    if len(job.sources) != 1 or job.part_size <= 0:
        return [], "a split is one file and a part size"
    source = job.sources[0]
    if os.path.isdir(paths.api(source)):
        return [], "folders are not split -- pack them into a zip first"
    size = os.path.getsize(paths.api(source))
    if size <= job.part_size:
        return [], "the file is no larger than one part"
    count = -(-size // job.part_size)
    width = max(3, len(str(count)))
    name = _leaf(source)
    plan = []
    for index in range(count):
        target = os.path.join(job.destination, f"{name}.{index + 1:0{width}d}")
        if os.path.lexists(paths.api(target)):
            return [], f"{os.path.basename(target)} is already there"
        offset = index * job.part_size
        plan.append((source, offset, min(job.part_size, size - offset), target))
    return plan, ""


def _join_plan(job: Job):
    """The pieces of a join: every numbered part after the first one given,
    in order, until one is missing."""
    if len(job.sources) != 1:
        return [], "a join starts from one part"
    first = job.sources[0]
    stem, dot, number = first.rpartition(".")
    if not dot or not number.isdigit() or int(number) != 1:
        return [], "start from the first part, the one ending in .001"
    width = len(number)
    parts = []
    index = 1
    while True:
        candidate = f"{stem}.{index:0{width}d}"
        if not os.path.isfile(paths.api(candidate)):
            break
        parts.append(candidate)
        index += 1
    if len(parts) < 2:
        return [], "there is only one part"
    target = os.path.join(job.destination, job.rename or _leaf(stem))
    if os.path.lexists(paths.api(target)):
        return [], f"{os.path.basename(target)} is already there"
    return [(part, 0, os.path.getsize(paths.api(part)), target) for part in parts], ""


def _leaf(path: str) -> str:
    return re.split(r"[\\/]", path.rstrip("\\/"))[-1]


def _inside_archive(path: str) -> tuple[str, str] | None:
    """`(archive, inner)` for a path inside an archive file, else None.

    Inside means past the archive's name: `a.zip\\x` is a member and
    `a.zip\\` -- trailing separator -- is all of it, which is how an
    "extract everything" job is written. `a.zip` alone is the file, and
    copying it copies the file.
    """
    if not path or not archive.inside(path):
        return None
    found = archive.split(path)
    if found is None or not archive.is_archive_file(found[0]):
        return None
    return found


def _duplicate_problem(job: Job) -> str:
    """Why a duplicate cannot run, or empty when it can.

    Refused here as well as in the dialog, for the reason every destructive
    check in this application is made at both ends. A duplicate whose name has
    been taken since the listing was read must **not** become a merge: the
    folders are created with `exist_ok`, so a copy into an existing folder of
    that name would quietly mix yesterday's files into it -- the one outcome
    somebody keeping a folder per day as a backup cannot have.
    """
    if job.kind is not JobKind.COPY or len(job.sources) != 1:
        return "a duplicate is a copy of exactly one item"
    if any(ch in job.rename for ch in '\\/:*?"<>|') or job.rename in (".", ".."):
        return f"{job.rename} is not a usable name"
    target = os.path.join(job.destination, job.rename)
    if os.path.lexists(paths.api(target)):
        return f"{job.rename} already exists"
    return ""


def room_for(destination: str, needed: int) -> tuple[int, int] | None:
    """`(needed, free)` when the destination cannot hold that many bytes, else
    None.

    The totals are known the moment the scan ends and the destination is one
    call away from saying how much room it has, so the cheap thing is to ask
    here: a refusal before anything is written leaves nothing half-done,
    nothing to clean up afterwards, and a number somebody can act on -- rather
    than a failure at ninety per cent with the folder already half full and no
    obvious way to tell what landed.

    Two imprecisions, both deliberate. A file that overwrites another frees
    what it replaces, and this does not know which items will: finding out is
    one `exists` per file, which on a share is the fifty thousand round trips
    the listing path exists to avoid. So the total is what would be written
    into an empty folder -- the arithmetic Explorer does, and it can refuse a
    copy that would in fact have fitted. And a destination that will not say
    how much room it has **proceeds**: an unknown is not a refusal, and a
    share that reports nothing is not a share with nothing left on it.

    A module function rather than a method because the harness asks the same
    question, and a second copy of this comparison would be a second answer.
    """
    if needed <= 0 or not destination:
        return None
    try:
        free = shutil.disk_usage(paths.api(destination)).free
    except (OSError, ValueError):
        return None
    return None if free >= needed else (needed, int(free))


def _unique(target: str, *, whole: bool = False) -> str:
    """`report.pdf` -> `report (2).pdf`, the way Windows names a second copy.

    Counts up rather than using a timestamp or a uuid: the point of keeping
    both files is that a person is going to look at them. `whole` (0.59) is
    for a folder, whose name has no extension to keep at the end however
    many dots it has: `Line.3` becomes `Line.3 (2)`, not `Line (2).3`.
    """
    folder, name = os.path.split(target)
    stem, dot, suffix = name.rpartition(".")
    if whole or not dot or not stem:
        stem, suffix = name, ""
    index = 2
    while True:
        candidate = f"{stem} ({index})" + (f".{suffix}" if suffix else "")
        full = os.path.join(folder, candidate)
        if not os.path.exists(paths.api(full)):
            return full
        index += 1


#: Suffix for a file still being written. Beside the target rather than in a
#: temp folder, because the rename onto the target has to stay within one
#: volume to be instant -- and on a share, a temp folder is a second network
#: location that may not exist.
PARTIAL_SUFFIX = ".fm-part"


def _partial_name(target: str) -> str:
    candidate = target + PARTIAL_SUFFIX
    index = 2
    while os.path.exists(paths.api(candidate)):
        candidate = f"{target}{PARTIAL_SUFFIX}{index}"
        index += 1
    return candidate


def _discard(path: str) -> None:
    """Remove a partial write. A failure here is not worth reporting: the file
    it could not remove is one nothing refers to.
    """
    try:
        os.remove(paths.api(path))
    except OSError:
        pass


def _replace_onto(partial: str, target: str) -> None:
    """Rename a finished partial onto its target, read-only or not.

    Windows refuses to rename over a read-only file with ERROR_ACCESS_DENIED,
    and until 0.56.6 that refusal reached the person as "access denied" on a
    copy they had already said should overwrite. Explorer clears the attribute
    without asking, and so does an erase here (`_unlink`), so an overwrite
    does too. The attribute is cleared only after the new file is complete --
    a cancel or a failed copy never touches the original -- and is put back
    if the rename still fails, so a refusal for any other reason leaves the
    old file exactly as it was. The new file carries the source's own
    attributes, which `CopyFileEx` copied onto the partial.
    """
    try:
        os.replace(paths.api(partial), paths.api(target))
        return
    except PermissionError:
        try:
            mode = os.stat(paths.api(target)).st_mode
        except OSError:
            mode = None
        if mode is None or mode & stat.S_IWRITE:
            raise           # not read-only: a real refusal, or somebody has it
    os.chmod(paths.api(target), mode | stat.S_IWRITE)
    try:
        os.replace(paths.api(partial), paths.api(target))
    except OSError:
        try:
            os.chmod(paths.api(target), mode)
        except OSError:
            pass
        raise


#: What `SHFileOperation` returns when it was not allowed: the Win32 code, and
#: the shell's own "access denied on the source". Named because a number in a
#: comparison says nothing about why that number is interesting.
_DENIED_CODES = (5, 0x78)


def _is_denied(exc: BaseException) -> bool:
    """Whether Windows refused this on permissions rather than failing at it.

    The distinction is the whole basis of the elevation offer: retrying as
    administrator is worth a consent prompt for a refusal and is worth nothing
    at all for a file that has already gone.
    """
    if isinstance(exc, PermissionError):
        return True
    return getattr(exc, "winerror", None) == 5


def _worth_retrying(exc: OSError) -> bool:
    """A file somebody else has open is worth waiting for. A permission is not."""
    if getattr(exc, "winerror", None) == _SHARING_VIOLATION:
        return True
    return exc.errno in (errno.EACCES, errno.EBUSY) and os.name == "nt"


def _describe_file(path: str) -> dict:
    """Enough about a file to choose between two of them."""
    try:
        stat = os.stat(paths.api(path))
    except OSError:
        return {"path": path, "size": None, "mtime": None}
    return {"path": path, "size": stat.st_size, "mtime": stat.st_mtime}


def _describe(exc: BaseException) -> str:
    winerror = getattr(exc, "winerror", None)
    detail = f" (winerror {winerror})" if winerror else ""
    # 0.37: a locked file says who has it. Asked only now, after the failure.
    return f"{type(exc).__name__}: {exc}{detail}{holders.describe(exc)}"
