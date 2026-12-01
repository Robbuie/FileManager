"""The job queue as the window sees it.

The same job `app/core/bridge.py` does for workers: events arrive on the ops
process's reader thread, cross to the UI thread through a queued signal, and
nothing in `ui` ever touches anything that came off that thread directly.

What this adds on top is memory. The ops process reports what is happening
right now; a status bar and a queue panel need to know what has happened so
far -- which job, how far through, what it is called, what has already failed.
That state lives here, in one place, so the status bar and the panel cannot
disagree about it.

Since 0.14 it also holds the *order*, and the order is the reason this file is
not simply a mirror. The ops process owns the real queue -- it is the thing that
decides what runs next -- but a reorder or a hold has to show on screen the
instant it is clicked rather than a round trip later, and the two must not then
drift. So `order` is kept here and moved here, the same command is sent to the
process, and every event that names a position is applied on arrival. The
process is still the authority: if the two ever disagree, the event wins.
"""

from __future__ import annotations

import ntpath
import os.path
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from PySide6.QtCore import QObject, Signal

from app.core.listing import format_size
from app.io import history, holders, ops
from app.io.protocol import Conflict, Event, JobKind, Progress


#: Longest file name shown in a one-line readout. Past this the middle goes,
#: because the start says what it is and the end says what kind.
NAME_LIMIT = 34


def shorten(name: str, limit: int = NAME_LIMIT) -> str:
    if len(name) <= limit:
        return name
    head = (limit - 3) // 2
    return f"{name[:head]}...{name[-(limit - 3 - head):]}"


#: What each kind is called while it runs, and what it is called in a list.
#: One table rather than a chain of conditionals in four places, because every
#: one of those places was getting the same four cases slightly differently.
VERBS: dict[JobKind, tuple[str, str]] = {
    JobKind.COPY: ("Copying", "Copy"),
    JobKind.MOVE: ("Moving", "Move"),
    JobKind.RECYCLE: ("Recycling", "Recycle"),
    JobKind.ERASE: ("Erasing", "Erase"),
    JobKind.SPLIT: ("Splitting", "Split"),
    JobKind.JOIN: ("Joining", "Join"),
}


@dataclass
class JobState:
    """One job, as much as is known about it."""

    id: int
    kind: JobKind
    destination: str
    sources: tuple[str, ...] = ()
    state: str = "queued"       # queued, scanning, running, waiting, done
    files: int = 0
    total: int = 0              # bytes to move, or items to remove
    done: int = 0               # bytes moved, or items removed
    current: str = ""           # the file being written or removed
    copied: int = 0
    skipped: int = 0
    failed: int = 0
    cancelled: bool = False
    held: bool = False
    #: Why the job was turned away before anything moved -- today, the
    #: destination not having room for it. Kept as its own field rather than
    #: as one more line in `problems` because it is the *whole* outcome: the
    #: status bar says this instead of "0 copied, 0 skipped", which is what a
    #: refusal would otherwise read as.
    refused: str = ""
    #: Whether pause, hold and cancel can reach this job *now*. A recycle is one
    #: shell call, so once it has started nothing can interrupt it, and a panel
    #: that offered the buttons anyway would be describing a queue that does not
    #: exist. False only while such a step is actually running.
    interruptible: bool = True
    problems: list[str] = field(default_factory=list)
    #: 0.37: `(pid, program)` for each failure the engine could say was a
    #: file held open by a program on this machine, first one first.
    holders: list[tuple[int, str]] = field(default_factory=list)
    #: Names Windows refused rather than failed at. Kept apart from `problems`
    #: because only these are worth offering to retry as administrator, and an
    #: offer made about a file that has simply gone would be a consent prompt
    #: that could not have helped.
    denied: list[str] = field(default_factory=list)
    #: 0.30: what failed, as (full path, folder it was going into), for Retry.
    #: Only failures the engine marked as worth running again are here; see
    #: `ops._retryable` for the one it leaves out and why.
    retry: list[tuple[str, str]] = field(default_factory=list)
    #: The recycle's shell call refuses as a whole, and a refusal for room
    #: refuses the whole job, so for those Retry is the job again.
    retry_all: bool = False
    #: 0.29: the file being written, as far as it has got, for the row that is
    #: filling up in the pane. And the names already written, so a finished
    #: row reads as finished rather than empty.
    item_done: int = 0
    item_total: int = 0
    finished_names: set[str] = field(default_factory=set)
    #: `(monotonic seconds, bytes done)`, the last few seconds of them, for the
    #: speed; and one speed per second for the pill's sparkline.
    samples: list[tuple[float, int]] = field(default_factory=list)
    speeds: list[float] = field(default_factory=list)
    spark_at: float = 0.0
    #: Monotonic seconds when the process started this job, and when it
    #: ended; 0 until each happens. What decides whether it was long enough
    #: to be worth a notification.
    started_at: float = 0.0
    ended_at: float = 0.0
    #: 0.44: what undo needs to know it is safe -- the rule for names already
    #: taken, how many times one was met, and where each source was going.
    conflict: str = "ask"
    conflicts: int = 0
    rename: str = ""
    into: tuple[str, ...] = ()
    #: 0.59: Duplicate Logix -- the dates its names move between and the
    #: patterns it leaves out, kept so a Retry runs the same rules; and, once
    #: it ends, how many files were left out and how many names redated.
    redate: tuple[str, str] = ()
    skip: tuple[str, ...] = ()
    #: 0.60: a clean-up's patterns; see `clean`.
    only: tuple[str, ...] = ()
    left_out: int = 0
    redated: int = 0

    @property
    def speed(self) -> float:
        """Bytes a second over the last few seconds, or 0 when not known."""
        return speed(self.samples)

    @property
    def retryable(self) -> bool:
        """Whether a finished job has anything Retry would run again."""
        return (self.state == "done" and not self.cancelled
                and bool(self.retry or self.retry_all))

    @property
    def remaining_seconds(self) -> float | None:
        rate = self.speed
        if rate <= 0 or self.total <= 0 or self.counts_items:
            return None
        return max(0.0, (self.total - self.done) / rate)

    @property
    def percent(self) -> int:
        if self.total <= 0:
            return 0
        return min(100, int(self.done * 100 / self.total))

    @property
    def counts_items(self) -> bool:
        """Whether `done` and `total` are items rather than bytes.

        A delete's cost is the number of files, not their size: 40,000 tiny
        files take far longer than one big one, and a bar drawn from bytes
        would sit still and then jump.
        """
        return self.kind.removes

    @property
    def folders(self) -> set[str]:
        """The folders this job changes, for whoever has to re-list them.

        The destination, and the folder each source came out of. A copy leaves
        its sources alone, but working that out per kind here would put the
        knowledge in two places -- and a pane showing a folder that did not
        change is re-listed for nothing, which costs one listing and no
        correctness.
        """
        touched = {os.path.dirname(source) for source in self.sources}
        if self.only:
            # 0.60: a clean-up changes what is inside its folders, not the
            # folders' own parent.
            touched.update(self.sources)
        if self.destination:
            touched.add(self.destination)
        return {folder for folder in touched if folder}

    @property
    def brief(self) -> str:
        """The same line with the file name shortened rather than the line.

        Eliding the whole string is what takes the numbers off the end -- and
        the numbers are the half a person actually reads while a copy runs. A
        long file name is the part that can afford to lose its middle.
        """
        return self._label(shorten(self.current))

    @property
    def label(self) -> str:
        return self._label(self.current)

    def _label(self, current: str) -> str:
        verb = "Clearing backups" if self.only else VERBS[self.kind][0]
        if self.state == "done":
            return "Finished"
        if self.held:
            return f"{verb}: held"
        if self.state == "scanning":
            return f"{verb}: counting what is there"
        if self.state == "waiting":
            return f"{verb} {current} — waiting for an answer"
        if self.state == "queued":
            return f"{verb}: waiting its turn"
        return f"{verb} {current}" if current else verb


#: How far back the speed looks. Long enough to smooth over one slow file on a
#: share, short enough that a copy that has stalled stops claiming a speed.
SPEED_WINDOW = 3.0
#: Sparkline length: one speed per second, this many seconds.
SPARK_POINTS = 60


def _duration(seconds: float) -> str:
    """How long a job took: `45s`, `3:07`, `1:02:30`."""
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}:{seconds:02d}"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}"


def logix_counts(redated: int, left_out: int) -> str:
    """0.59: what a Duplicate Logix did besides copy, as a tail for the
    outcome line -- ", 3 renamed to the new date, 12 left out" -- or
    nothing for every other job. Said in so many words because both are
    things the copy did on purpose that a person would otherwise have to open
    the folder to confirm."""
    out = ""
    if redated:
        out += f", {redated:,} renamed to the new date"
    if left_out:
        out += f", {left_out:,} left out"
    return out


def describe_entry(item: dict) -> tuple[str, str, str, str]:
    """A history entry as the four columns the history list shows.

    When, what, where, and how it went -- written here rather than in the
    dialog because "how it went" is the same sentence the status bar says at
    the end of a job, and the two should not drift into different words.
    """
    try:
        kind = JobKind(item.get("kind", ""))
    except ValueError:
        kind = None
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(item.get("at", 0) or 0)))
    count = int(item.get("count", 0) or 0)
    noun = "item" if count == 1 else "items"
    sources = item.get("sources") or []
    first = ntpath.basename(sources[0]) if sources else ""
    what = f"{VERBS[kind][1] if kind else '?'} {first}" if count == 1 and first \
        else f"{VERBS[kind][1] if kind else '?'} {count:,} {noun}"
    if item.get("only"):
        what = (f"Clear backups from {first}" if count == 1 and first
                else f"Clear backups from {count:,} folders")
    where = item.get("destination") or (ntpath.dirname(sources[0]) if sources else "")
    verb = "removed" if kind is not None and kind.removes else "copied"
    if item.get("cancelled"):
        outcome = f"cancelled after {int(item.get('copied', 0)):,}"
    elif item.get("failed"):
        outcome = (f"{int(item['failed']):,} failed, "
                   f"{int(item.get('copied', 0)):,} {verb}")
    else:
        outcome = f"{int(item.get('copied', 0)):,} {verb}"
        if item.get("skipped"):
            outcome += f", {int(item['skipped']):,} skipped"
    outcome += logix_counts(int(item.get("redated", 0) or 0),
                             int(item.get("left_out", 0) or 0))
    if item.get("bytes") and not (kind is not None and kind.removes):
        outcome += f", {format_size(int(item['bytes']))}"
    seconds = float(item.get("seconds", 0) or 0)
    if seconds >= 1:
        outcome += f" in {_duration(seconds)}"
    return when, what, where, outcome


def worth_notifying(job: "JobState", *, window_active: bool,
                    threshold: float) -> bool:
    """Whether a finished job should flash the taskbar and raise a notification.

    Only when somebody is likely to have looked away: the job ran for a while,
    and this window is not the one in front. A notification about a copy the
    person is watching finish is noise, and one for every two-second job would
    train them to dismiss the lot. A cancel is something they did themselves,
    so it says nothing.
    """
    if threshold <= 0 or window_active or job.cancelled:
        return False
    if not job.started_at or not job.ended_at:
        return False
    return job.ended_at - job.started_at >= threshold


def speed(samples: list[tuple[float, int]], now: float | None = None,
          window: float = SPEED_WINDOW) -> float:
    """Bytes per second across the samples inside the window. Pure."""
    if len(samples) < 2:
        return 0.0
    end_time, end_bytes = samples[-1]
    if now is not None and now - end_time > window:
        return 0.0
    start_time, start_bytes = samples[0]
    for when, done in samples:
        if end_time - when <= window:
            start_time, start_bytes = when, done
            break
    elapsed = end_time - start_time
    if elapsed <= 0:
        return 0.0
    return max(0.0, (end_bytes - start_bytes) / elapsed)


def format_eta(seconds: float | None) -> str:
    if seconds is None:
        return ""
    seconds = int(round(seconds))
    if seconds < 60:
        return f"0:{seconds:02d} left"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}:{seconds:02d} left"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d} left"


def _same_folder(a: str, b: str) -> bool:
    return (a or "").rstrip("\\/").lower() == (b or "").rstrip("\\/").lower()


class TransferQueue(QObject):
    """Owns the ops process and holds what it has said."""

    _arrived = Signal(object)

    changed = Signal()                  # any state moved; redraw the readouts
    conflict = Signal(int, dict)        # job id, what collided
    finished = Signal(object)           # JobState, when a job ends
    history_changed = Signal()          # an entry was added to `history`
    #: 0.58.1: the paths a recycle or an erase is about to remove, sent before
    #: the job is submitted. For whatever is reading one of them -- the preview
    #: under the cursor, most often -- to let go first.
    removing = Signal(tuple)

    def __init__(self, parent: QObject | None = None, *, history_path: str = "",
                 past: list[dict] | None = None,
                 lanes: Callable[[], int] | None = None) -> None:
        super().__init__(parent)
        #: 0.64: how many small files a copy or move to or from a share may
        #: have in flight (`transfers.parallel`), read as each job starts so
        #: a change in Options applies to the next job without an applier.
        self._lanes = lanes or (lambda: 1)
        self.jobs: dict[int, JobState] = {}
        self.order: list[int] = []
        self.paused = False
        #: 0.30: every finished job, oldest first -- those read from the file
        #: at startup and then this session's as they end. The same entries
        #: the ops process writes, carried on each DONE.
        self.history: list[dict] = list(past or [])
        extra = {"history_path": history_path} if history_path else {}
        self._transfers = ops.Transfers(self._arrived.emit, **extra)
        # Auto-connection across threads means queued, which is the point: the
        # emit happens on the ops reader thread and `_deliver` on this one.
        self._arrived.connect(self._deliver)

    # -------------------------------------------------------------- commands

    def copy(self, sources: Iterable[str], destination: str, *,
             conflict: Conflict = Conflict.ASK) -> int:
        return self._start(JobKind.COPY, sources, destination, conflict=conflict)

    def move(self, sources: Iterable[str], destination: str, *,
             conflict: Conflict = Conflict.ASK) -> int:
        return self._start(JobKind.MOVE, sources, destination, conflict=conflict)

    def copy_into(self, sources: Iterable[str], destination: str,
                  into: Iterable[str], *, conflict: Conflict = Conflict.ASK) -> int:
        """A copy whose sources each go into their own folder (0.32, sync).

        `destination` is the root they all sit under, which is what the room
        check measures; `into` names the folder for each source, in order.
        """
        return self._start(JobKind.COPY, sources, destination,
                           conflict=conflict, into=tuple(into))

    def move_into(self, sources: Iterable[str], destination: str,
                  into: Iterable[str]) -> int:
        """0.44: a move whose sources each go to their own folder -- undo of a
        move, putting each item back where it came from."""
        return self._start(JobKind.MOVE, sources, destination, into=tuple(into))

    def duplicate(self, source: str, folder: str, name: str, *,
                  redate: tuple[str, str] = (), skip: Iterable[str] = ()) -> int:
        """A copy of one item beside itself, under a new name.

        A copy job like any other -- the queue, the progress, the cancel, the
        write-beside-and-rename -- with one difference the engine enforces: it
        will not land on a name that is already taken. Merging into an existing
        folder is exactly wrong for a folder-per-day backup.

        `redate` and `skip` are Duplicate Logix (0.59): the names inside that
        carry the old day take the new one, and the files matching `skip` --
        Logix Designer's backups -- are not copied at all.
        """
        return self._start(JobKind.COPY, [source], folder, rename=name,
                           redate=redate, skip=skip)

    def extract(self, source: str, destination: str, name: str) -> int:
        """0.41: all of an archive into `destination\\name`. `source` ends in a
        separator, which is how the engine knows to read the archive rather
        than copy the file; the rename is what makes the folder."""
        return self._start(JobKind.COPY, [source], destination, rename=name)

    def split(self, source: str, destination: str, part_size: int) -> int:
        """0.44: one file into numbered parts in `destination`."""
        return self._start(JobKind.SPLIT, [source], destination, part_size=part_size)

    def join(self, first_part: str, destination: str, name: str = "") -> int:
        """0.44: `name.001` and the parts after it, back into one file."""
        return self._start(JobKind.JOIN, [first_part], destination, rename=name)

    def recycle(self, sources: Iterable[str]) -> int:
        """To the Recycle Bin. No destination: the shell knows where that is."""
        sources = tuple(sources)
        self.removing.emit(sources)
        return self._start(JobKind.RECYCLE, sources, "")

    def clean(self, folders: Iterable[str], patterns: Iterable[str]) -> int:
        """0.60: to the Recycle Bin, the files under `folders` whose names match
        `patterns` -- Logix Designer's backups -- and nothing else.

        A recycle job, so it has the queue, the check of what is still there
        afterwards, and Retry. It does not say `removing` about the folders,
        unlike `recycle`: the folders stay, and a pane that took their rows
        away on that word would be showing a folder as gone that is not.
        """
        return self._start(JobKind.RECYCLE, tuple(folders), "", only=patterns)

    def erase(self, sources: Iterable[str]) -> int:
        """Permanently, item by item."""
        sources = tuple(sources)
        self.removing.emit(sources)
        return self._start(JobKind.ERASE, sources, "")

    def retry(self, job_id: int) -> int | None:
        """Run again what a finished job failed at, as a new job. None if nothing.

        A new job rather than the old one restarted: the old one's numbers are
        an account of what happened, and a retry that rewrote them would leave
        no record that the first attempt failed at all. The conflict rule goes
        back to asking -- the files that failed never reached their names, so
        a collision now is something that changed in between, and that is worth
        a question.
        """
        job = self.jobs.get(job_id)
        if job is None or not job.retryable:
            return None
        # 0.59: a Duplicate Logix's rules go with its retry, so a file that
        # failed is written under the new date like the ones that did not.
        # 0.60: and a clean-up's patterns with its own, so a retry of one
        # still recycles only the backups.
        rules = {"redate": job.redate, "skip": job.skip, "only": job.only}
        if job.retry_all:
            return self._start(job.kind, job.sources, job.destination, **rules)
        pairs = list(dict.fromkeys(job.retry))
        sources = [source for source, _ in pairs]
        if job.kind.removes:
            return self._start(job.kind, sources, "", only=job.only)
        folders = [folder for _, folder in pairs]
        if len(set(folders)) == 1:
            return self._start(job.kind, sources, folders[0], **rules)
        return self._start(job.kind, sources, folders[0], into=folders, **rules)

    def hold(self, job_id: int) -> None:
        """Keep a job where it is in the queue but do not let it run.

        Optimistic, like `move_job`: the flag goes up here and the command goes
        to the process, because a button that only responded once a message had
        crossed a process boundary and come back would feel broken on a busy
        queue. The HELD event that follows sets the same flag again.
        """
        job = self.jobs.get(job_id)
        if job is None or job.state == "done":
            return
        job.held = True
        self._transfers.hold(job_id)
        self.changed.emit()

    def release(self, job_id: int) -> None:
        job = self.jobs.get(job_id)
        if job is None:
            return
        job.held = False
        self._transfers.release(job_id)
        self.changed.emit()

    def move_job(self, job_id: int, delta: int) -> None:
        """Move a waiting job up or down the queue.

        Refused for the job that is running, and for a finished one. The
        running job has already left the process's own list, so a reorder
        there would silently do nothing and the two lists would disagree from
        then on -- which is exactly the drift this class exists to avoid.
        """
        job = self.jobs.get(job_id)
        if job is None or job.state != "queued":
            return
        self._reorder_locally(job_id, delta)
        self._transfers.reorder(job_id, delta)
        self.changed.emit()

    def pause(self) -> None:
        self.paused = True
        self._transfers.pause()
        self.changed.emit()

    def resume(self) -> None:
        self.paused = False
        self._transfers.resume()
        self.changed.emit()

    def cancel(self, job_id: int) -> None:
        self._transfers.cancel(job_id)

    def answer(self, job_id: int, action: Conflict, *, apply_to_all: bool = False) -> None:
        job = self.jobs.get(job_id)
        if job is not None and job.state == "waiting":
            job.state = "running"
        self._transfers.answer(job_id, action, apply_to_all=apply_to_all)
        self.changed.emit()

    def shutdown(self) -> None:
        self._transfers.shutdown()

    # ----------------------------------------------------------------- state

    @property
    def active(self) -> list[JobState]:
        return [self.jobs[i] for i in self.order if self.jobs[i].state != "done"]

    @property
    def busy(self) -> bool:
        return bool(self.active)

    def current(self) -> JobState | None:
        """The job a one-line readout should be about.

        The one that is actually running, not merely the first that has not
        finished: with holds in the queue those are no longer the same job, and
        a status bar that named a held one while another was copying would be
        pointing at the wrong thing.
        """
        running = [job for job in self.active if job.state not in ("queued",)]
        if running:
            return running[0]
        waiting = self.active
        return waiting[0] if waiting else None

    def totals(self) -> tuple[int, int]:
        """Bytes done and bytes to do, across the transfers still running.

        Transfers only. A delete counts items, and adding items to bytes gives
        a number that is not a quantity of anything.
        """
        running = [job for job in self.active if not job.counts_items]
        return (sum(job.done for job in running), sum(job.total for job in running))

    def _sample(self, job: JobState, done: int, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        job.samples.append((now, done))
        while len(job.samples) > 2 and now - job.samples[0][0] > SPEED_WINDOW * 2:
            job.samples.pop(0)
        if now - job.spark_at >= 1.0:
            job.spark_at = now
            job.speeds.append(job.speed)
            del job.speeds[:-SPARK_POINTS]

    def row_progress(self, folder: str, name: str) -> float | None:
        """How far a row has got, for a row a running transfer is writing.

        A row is one of the job's own top-level items: in the folder it came
        from, or in the destination. A file that is being written fills by its
        own bytes; one already written is full; a folder -- whose inside is
        what is being written -- fills by the whole job. None for any other
        row, which is almost every row.
        """
        wanted = name.lower()
        for job in self.active:
            if job.state != "running" or job.counts_items:
                continue
            tops = {ntpath.basename(source.rstrip("\\")).lower(): source
                    for source in job.sources}
            source = tops.get(wanted)
            if source is None:
                continue
            here = _same_folder(folder, job.destination) or \
                _same_folder(folder, ntpath.dirname(source.rstrip("\\")))
            if not here:
                continue
            if job.current.lower() == wanted and job.item_total:
                return min(1.0, job.item_done / job.item_total)
            if wanted in job.finished_names:
                return 1.0
            if job.current and job.current.lower() not in tops and job.total:
                # Something inside a folder is being written: the folder rows
                # fill with the job.
                return min(1.0, job.done / job.total)
            return 0.0
        return None

    def forget_finished(self) -> None:
        for job_id in [i for i in self.order if self.jobs[i].state == "done"]:
            self.order.remove(job_id)
            self.jobs.pop(job_id, None)
        self.changed.emit()

    # -------------------------------------------------------------- internals

    def _place(self, job_id: int, position: int) -> None:
        """Put an id at the process's idea of its position among the waiting.

        The process's positions count only what is still in its own list, so
        they are offsets into the waiting jobs rather than into `order`, which
        also holds the running one and everything already finished. Translating
        rather than trusting the number outright is what keeps a finished job in
        the list from pushing a waiting one to the wrong place.
        """
        if job_id not in self.order:
            return
        waiting = [i for i in self.order
                   if self.jobs[i].state == "queued" and i != job_id]
        position = max(0, min(len(waiting), position))
        self.order.remove(job_id)
        if position < len(waiting):
            self.order.insert(self.order.index(waiting[position]), job_id)
        else:
            self.order.append(job_id)

    def _reorder_locally(self, job_id: int, delta: int) -> None:
        """Move an id within `order`, clamped, and only among the waiting.

        The clamp is against the whole list rather than against the waiting
        part of it, and that is on purpose: `move_job` has already refused
        anything that is not waiting, and the running job is at the front, so
        an "up" from the first waiting job lands back where it started rather
        than in front of the thing writing files.
        """
        if job_id not in self.order:
            return
        index = self.order.index(job_id)
        first_waiting = min(
            (i for i, j in enumerate(self.order) if self.jobs[j].state == "queued"),
            default=index,
        )
        target = max(first_waiting, min(len(self.order) - 1, index + delta))
        if target == index:
            return
        self.order.insert(target, self.order.pop(index))

    def _start(self, kind: JobKind, sources: Iterable[str], destination: str, *,
               conflict: Conflict = Conflict.ASK, rename: str = "",
               into: Iterable[str] = (), part_size: int = 0,
               redate: tuple[str, str] = (), skip: Iterable[str] = (),
               only: Iterable[str] = ()) -> int:
        """Start a job. `conflict` is the rule the process applies without
        asking; `ASK` is the default and the only one that stops.

        Carried here rather than left to the process's own default because of
        one case: a copy pasted into the folder it came from collides with
        every name, and asking about each of them is a dialog the user has
        already answered by pressing Ctrl+V in that folder.
        """
        sources = tuple(sources)
        # `rename` only when there is one, so everything that is not a
        # duplicate is submitted exactly as it was before duplicates existed.
        extra = {"rename": rename} if rename else {}
        if into:
            extra["into"] = tuple(into)
        if part_size:
            extra["part_size"] = int(part_size)
        redate, skip = tuple(redate), tuple(skip)
        if redate:
            extra["redate"] = redate
        if skip:
            extra["skip"] = skip
        only = tuple(only)
        if only:
            extra["only"] = only
        if kind in (JobKind.COPY, JobKind.MOVE):
            try:
                lanes = int(self._lanes())
            except (TypeError, ValueError):
                lanes = 1
            if lanes > 1:
                extra["lanes"] = lanes
        job_id = self._transfers.submit(kind, sources, destination,
                                        conflict=conflict, **extra)
        self.jobs[job_id] = JobState(id=job_id, kind=kind, destination=destination,
                                     sources=sources, files=len(sources),
                                     total=len(sources) if kind.removes else 0,
                                     conflict=Conflict(conflict).value, rename=rename,
                                     into=tuple(into), redate=redate, skip=skip,
                                     only=only)
        self.order.append(job_id)
        self.changed.emit()
        return job_id

    def _deliver(self, event: Event) -> None:
        if event.kind is Progress.PAUSED or event.kind is Progress.RESUMED:
            self.paused = event.kind is Progress.PAUSED
            self.changed.emit()
            return

        job = self.jobs.get(event.job)
        if job is None:
            return

        if event.kind is Progress.QUEUED:
            # The process's own position, which is the authority. It only ever
            # differs from this side's after a reorder that crossed one in
            # flight, and applying it here is what stops that becoming
            # permanent.
            job.state = "queued"
            self._place(event.job, int(event.payload.get("position", 0)))
        elif event.kind is Progress.HELD:
            job.held = True
        elif event.kind is Progress.RELEASED:
            job.held = False
        elif event.kind is Progress.STARTED:
            job.started_at = job.started_at or time.monotonic()
            job.state = "running"
            job.held = False
        elif event.kind is Progress.SCANNING:
            job.state = "scanning"
        elif event.kind is Progress.SCANNED:
            job.files = int(event.payload.get("files", 0))
            job.state = "running"
            if job.counts_items:
                job.total = job.files
            else:
                job.total = int(event.payload.get("bytes", 0))
        elif event.kind is Progress.REMOVING:
            job.state = "running"
            job.current = str(event.payload.get("name", ""))
            job.done = int(event.payload.get("done", job.done))
            job.total = max(job.total, int(event.payload.get("total", 0)))
            job.interruptible = bool(event.payload.get("interruptible", True))
        elif event.kind is Progress.COPYING:
            job.state = "running"
            name = str(event.payload.get("name", ""))
            if job.current and name != job.current:
                job.finished_names.add(job.current.lower())
            job.current = name
            job.item_total = int(event.payload.get("item_total", 0) or 0)
            job.item_done = int(event.payload.get("item_done", job.item_total if
                                                  event.payload.get("instant") else 0) or 0)
            if job.item_total and job.item_done >= job.item_total:
                job.finished_names.add(name.lower())
            job.done = int(event.payload.get("done", job.done))
            self._sample(job, job.done)
            if event.payload.get("total"):
                job.total = max(job.total, int(event.payload["total"]))
        elif event.kind is Progress.CONFLICT:
            job.conflicts += 1
            job.state = "waiting"
            self.changed.emit()
            self.conflict.emit(job.id, dict(event.payload))
            return
        elif event.kind is Progress.FAILED_ITEM:
            job.failed += 1
            name = event.payload.get("name", "")
            job.problems.append(f"{name}: {event.message}" if name else event.message)
            held = holders.parse(event.message or "")
            if held is not None and held not in job.holders:
                job.holders.append(held)
            if event.payload.get("source"):
                job.retry.append((str(event.payload["source"]),
                                  str(event.payload.get("into", ""))))
            elif not name and job.kind is JobKind.RECYCLE:
                job.retry_all = True
            if event.payload.get("denied"):
                # A recycle refuses as a whole and names nothing, so the job's
                # own sources are what an elevated retry would be about.
                job.denied.extend([name] if name
                                  else [os.path.basename(s) for s in job.sources])
        elif event.kind is Progress.REFUSED:
            # Written here rather than in the ops process because this is the
            # side that knows how the application writes a size, and a sentence
            # composed there would be a second answer to that question.
            needed = int(event.payload.get("needed", 0))
            free = int(event.payload.get("free", 0))
            where = str(event.payload.get("destination", ""))
            job.refused = (f"not enough room in {where}: "
                           f"{format_size(needed)} to write, "
                           f"{format_size(free)} free")
            job.problems.append(job.refused)
            job.retry_all = True
        elif event.kind is Progress.DONE:
            job.state = "done"
            job.ended_at = time.monotonic()
            job.held = False
            job.interruptible = True
            job.copied = int(event.payload.get("copied", 0))
            job.skipped = int(event.payload.get("skipped", 0))
            job.left_out = int(event.payload.get("left_out", 0))
            job.redated = int(event.payload.get("redated", 0))
            job.failed = max(job.failed, int(event.payload.get("failed", 0)))
            job.cancelled = bool(event.payload.get("cancelled"))
            if isinstance(event.payload.get("history"), dict):
                self.history.append(event.payload["history"])
                del self.history[:-history.KEEP]
                self.history_changed.emit()
            if job.failed and not job.retry and job.kind is JobKind.RECYCLE:
                job.retry_all = True   # the shell call itself did not run
            job.current = ""
            self.changed.emit()
            self.finished.emit(job)
            return

        self.changed.emit()
