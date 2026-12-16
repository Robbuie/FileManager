"""Spawns, kills and restarts worker processes, one per volume.

The pool is where a hung share stops being everyone's problem. It owns three
things that only make sense together:

  * **Placement.** Workers are keyed on resolved server name, so `S:\\` and
    `\\\\server\\share\\` land on one process instead of two that hang
    independently. Every local disk shares one worker. Each volume has a
    second worker, its side lane, for the slow decorations of a listing
    (`SIDE_OPS`), so they never stand in front of the listing itself.
  * **The watchdog.** A worker cannot enforce its own deadline against a call
    that never returns, so the parent times requests instead. A *running*
    request whose deadline passes is not a late request, it is evidence the
    process is stuck, and the process is killed. A request still *waiting*
    behind another is not evidence of anything (0.66): it is answered as a
    timeout that waited, withdrawn at the worker, and the process is left
    alone -- see `_watch`.
  * **Settling what was outstanding.** Whatever restarts a worker also has to
    answer every request that was in flight on it. A reply that never comes is
    how a tab waits forever, so the pool fails them itself: TIMEOUT for the one
    that expired, GONE for the rest. They are re-issued by the caller, never
    resumed — the worker kept no state to resume from.

Deadlines measure time without progress. Each streamed batch pushes the
deadline out, so a 50,000-row listing that keeps delivering never trips it
while a share that goes quiet trips it within the timeout.

Reply handlers run on the pool's reader threads, not the caller's. Nothing in
`ui` may be touched from one; `core` marshals onto the UI thread with a Qt
signal, which is the only place that crossing happens.
"""

from __future__ import annotations

import itertools
import multiprocessing as mp
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from app.io import menu, paths, worker
from app.io.protocol import MENU_HOST, Op, Reply, Request, Status

ReplyHandler = Callable[[Reply], None]

#: How often the watchdog looks for expired requests. Fine enough that a hung
#: share is noticed promptly, coarse enough to be free.
WATCHDOG_INTERVAL = 0.25

#: Grace between asking a worker to stop and killing it outright.
KILL_GRACE = 1.0

#: 0.66: how long a worker may say nothing at all, while it has requests
#: waiting and none running, before the silence counts against it. A worker
#: between requests takes the next one off its queue at once and says so, so
#: anything past this is a process that is not reading its queue -- wedged,
#: or never started -- and is killed the way a stuck request is.
IDLE_GRACE = 2.0

#: How long a reader thread waits on its queue before checking whether the
#: worker it belongs to is still meant to exist.
READER_POLL = 0.2

#: A volume that needs restarting this often in this window is not recovering,
#: and restarting it forever would be a spin. It is marked unreachable and left
#: alone until something explicitly retries it — which is the "reconnecting,
#: with a retry" state the tab shows.
RESTART_LIMIT = 3
RESTART_WINDOW = 60.0

#: The requests that go to the shell host instead of to a volume's worker.
#: Placement lives here rather than in the caller for the same reason every
#: other placement decision does: the callers ask for a menu on a path, and
#: which process is the right one to load somebody else's DLL in is not their
#: question.
#:
#: The host is one process for every volume, not one per volume. A menu is
#: something a person opens one of at a time, and an extension wedged on a
#: share takes the menu down with it either way -- but only the menu, and only
#: until the watchdog kills it.
HOST_OPS = frozenset({Op.MENU, Op.MENU_INVOKE, Op.MENU_RELEASE})

#: The requests that decorate a listing rather than produce one, and so go to a
#: second worker for the same volume instead of queueing in front of the next
#: listing.
#:
#: A worker answers one request at a time, and every one of these can be slow
#: on a share for reasons that have nothing to do with the folder being asked
#: for: an overlay is a full `SHGetFileInfo` per row on screen, which on a
#: Hyper-V or Remote Desktop redirected drive (`\\tsclient\C`) is a round trip
#: through the redirector per file; a thumbnail or a preview reads the file;
#: a folder size walks a tree for up to two minutes. In one queue, the listing
#: of the folder somebody just opened waited behind the badges of the folder
#: they left -- and since a deadline runs from submission, a listing that
#: waited long enough was timed out, its worker killed, and after three of
#: those the volume was marked unreachable. That is "slow, and sometimes fails
#: to load", on a drive Explorer lists instantly.
#:
#: The side lane restarts and is marked unreachable on its own account, so a
#: shell extension that wedges on a share costs the badges and not the folder.
SIDE_OPS = frozenset({Op.OVERLAY, Op.FILE_ICON, Op.THUMBNAIL, Op.PREVIEW, Op.DIR_SIZE,
                      Op.GIT, Op.LOGIX})

#: Appended to a volume's key to name its side lane.
SIDE_SUFFIX = " +side"

#: 0.64: the requests that hold a worker for as long as a transfer takes, and
#: so get a third lane of their own.
#:
#: A paste from a Remote Desktop session is a write of however many megabytes
#: across the session's clipboard channel, and in the main lane every check
#: of the folder on screen queued behind it. A check's deadline runs from
#: submission, so twenty seconds into any paste the check expired, the
#: watchdog read the worker as wedged and killed it -- and the paste with it.
#: That was "the transfer cancels after about thirty seconds". In the side
#: lane it would do the same to previews and thumbnails instead. Its own lane
#: waits on nothing and nothing waits on it; its deadline is still measured
#: from its own last heartbeat.
LONG_OPS = frozenset({Op.PASTE_VIRTUAL})

#: Appended to a volume's key to name its long lane.
LONG_SUFFIX = " +long"

#: Every lane a volume can have, by suffix. `kill` and `retry` go through all.
LANE_SUFFIXES = ("", SIDE_SUFFIX, LONG_SUFFIX)


def lane_key(op: Op, path: str) -> str:
    """Which worker a request goes to: the shell host, or a volume's main,
    side or long lane."""
    if op in HOST_OPS:
        return MENU_HOST
    key = paths.volume_key(path)
    if op in SIDE_OPS:
        return key + SIDE_SUFFIX
    if op in LONG_OPS:
        return key + LONG_SUFFIX
    return key


@dataclass
class _Pending:
    request: Request
    handler: ReplyHandler
    deadline: float
    cancelled: bool = False
    #: 0.66: the worker has said it began this request.
    started: bool = False
    #: 0.66: the caller already has its answer -- a timeout that waited -- and
    #: the request stays here only until the worker has let go of it, so that
    #: a late start is still watched and a late reply is swallowed.
    answered: bool = False


@dataclass
class _Worker:
    key: str
    inbox: Any
    outbox: Any
    control: Any
    process: Any
    pending: dict[int, _Pending] = field(default_factory=dict)
    reader: threading.Thread | None = None
    alive: bool = True
    #: 0.66: whether this process says STARTED. The volume workers do; the
    #: shell host does not, and keeps the old rule that any expired request
    #: means a stuck process.
    announces: bool = True
    #: 0.66: the request the worker last said it began, until its last reply.
    running: int | None = None
    #: 0.66: when anything was last heard from this process, or when it was
    #: started.
    heard: float = 0.0


class WorkerPool:
    """The parent-side half of the io layer.

    Not thread safe by accident: it is used from the UI thread and from its own
    reader threads at once, so every mutation of the worker table happens under
    one lock and every handler is called outside it.
    """

    def __init__(self, *, context: Any = None) -> None:
        # Spawn rather than fork: it is the only start method on Windows, and
        # using it everywhere means the test machine exercises what ships.
        self._ctx = context or mp.get_context("spawn")
        self._lock = threading.RLock()
        self._workers: dict[str, _Worker] = {}
        self._restarts: dict[str, list[float]] = {}
        self._ids = itertools.count(1)
        self._stopping = False
        self._watchdog = threading.Thread(
            target=self._watch, name="fm-io-watchdog", daemon=True
        )
        self._watchdog.start()

    # ----------------------------------------------------------------- calls

    def submit(
        self,
        op: Op,
        path: str,
        *,
        timeout: float,
        handler: ReplyHandler,
        args: Mapping[str, Any] | None = None,
    ) -> int:
        """Queue a request and return its id. Never blocks on the filesystem.

        A volume already marked unreachable is answered immediately rather than
        queued, so a caller cannot pile requests onto a process that is not
        coming back.
        """
        resolved = paths.resolve(path)
        key = lane_key(op, resolved)
        request = Request(
            id=next(self._ids), op=op, path=resolved,
            timeout=timeout, args=dict(args or {}),
        )
        with self._lock:
            if self._stopping:
                handler(Reply(request.id, Status.GONE, message="pool is shutting down"))
                return request.id
            if self._unreachable(key):
                handler(Reply(request.id, Status.GONE,
                              message=f"{key} marked unreachable; retry to try again"))
                return request.id
            target = self._ensure(key)
            target.pending[request.id] = _Pending(
                request=request, handler=handler,
                deadline=time.monotonic() + timeout,
            )
            target.inbox.put(request)
        return request.id

    def cancel(self, request_id: int) -> None:
        """Withdraw a request. The reply still arrives, as CANCELLED.

        Settling on the reply rather than on the call keeps one request to one
        reply, which is what lets a late reply be dropped without a special
        case anywhere else.
        """
        with self._lock:
            for target in self._workers.values():
                pending = target.pending.get(request_id)
                if pending is None:
                    continue
                pending.cancelled = True
                pending.deadline = time.monotonic() + pending.request.timeout
                try:
                    target.control.put(("cancel", request_id))
                except (ValueError, OSError):
                    pass
                return

    def kill(self, path: str) -> bool:
        """Kill the worker serving a path and fail what was outstanding on it.

        The manual form of what the watchdog does, and the thing a "reconnect"
        button calls. Returns False when there was no worker to kill.
        """
        key = paths.volume_key(path)
        with self._lock:
            targets = [t for t in (self._workers.get(key + suffix)
                                   for suffix in LANE_SUFFIXES) if t is not None]
        for target in targets:
            self._restart(target, expired=set())
        return bool(targets)

    def retry(self, path: str) -> None:
        """Clear the unreachable mark on a volume so requests are accepted again."""
        key = paths.volume_key(path)
        with self._lock:
            for suffix in LANE_SUFFIXES:
                self._restarts.pop(key + suffix, None)

    def retry_host(self) -> None:
        """The same, for the shell host.

        Called before every menu rather than offered as a button. A volume
        that keeps dying is worth leaving alone until somebody says otherwise,
        because the requests behind it are a folder somebody is waiting for. A
        shell host that keeps dying costs one process per right-click and
        nothing else, and the alternative -- a menu that stops appearing until
        the application is restarted -- is the worse failure by some way.
        """
        with self._lock:
            self._restarts.pop(MENU_HOST, None)

    def host_pid(self) -> int | None:
        """The shell host's process id, or None when there is not one running.

        The window needs it to hand the host the right to put a dialog in
        front; see `core.menu`.
        """
        with self._lock:
            target = self._workers.get(MENU_HOST)
            process = target.process if target is not None else None
            if process is None or not process.is_alive():
                return None
            return getattr(process, "pid", None)

    def status(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {
                key: {
                    "pid": getattr(target.process, "pid", None),
                    "alive": bool(target.process and target.process.is_alive()),
                    "pending": len(target.pending),
                    "restarts": len(self._restarts.get(key, ())),
                }
                for key, target in self._workers.items()
            }

    def shutdown(self, *, timeout: float = 5.0) -> None:
        with self._lock:
            self._stopping = True
            targets = list(self._workers.values())
            self._workers.clear()
        for target in targets:
            self._stop(target, timeout=timeout)

    # -------------------------------------------------------------- internals

    def _unreachable(self, key: str) -> bool:
        recent = self._recent_restarts(key)
        return len(recent) >= RESTART_LIMIT

    def _recent_restarts(self, key: str) -> list[float]:
        cutoff = time.monotonic() - RESTART_WINDOW
        recent = [t for t in self._restarts.get(key, ()) if t >= cutoff]
        if recent:
            self._restarts[key] = recent
        else:
            self._restarts.pop(key, None)
        return recent

    def _ensure(self, key: str) -> _Worker:
        """Get the worker for a volume, spawning it if there is not one.

        Spawning is the only thing done eagerly, and it costs nothing: a fresh
        process that has not been asked for anything touches no volume.
        """
        target = self._workers.get(key)
        if target is not None and target.alive and target.process.is_alive():
            return target
        if target is not None:
            self._stop(target, timeout=KILL_GRACE)
        target = self._spawn(key)
        self._workers[key] = target
        return target

    def _spawn(self, key: str) -> _Worker:
        inbox = self._ctx.Queue()
        outbox = self._ctx.Queue()
        control = self._ctx.Queue()
        entry = menu.run if key == MENU_HOST else worker.run
        process = self._ctx.Process(
            target=entry, args=(inbox, outbox, control),
            name=f"fm-io {key.strip() or key}", daemon=True,
        )
        process.start()
        target = _Worker(key=key, inbox=inbox, outbox=outbox,
                         control=control, process=process,
                         announces=key != MENU_HOST, heard=time.monotonic())
        target.reader = threading.Thread(
            target=self._read, args=(target,),
            name=f"fm-io-reader {key}", daemon=True,
        )
        target.reader.start()
        return target

    def _read(self, target: _Worker) -> None:
        """Drain one worker's replies for as long as it lives.

        Polled rather than blocked on the queue, so that killing the worker
        ends this thread rather than stranding it on a `get` that will never
        return. A restart that leaked a thread each time would be a slow leak
        in exactly the situation the pool exists to survive.
        """
        while target.alive:
            try:
                reply = target.outbox.get(timeout=READER_POLL)
            except queue.Empty:
                continue
            except (EOFError, OSError, ValueError):
                return
            if reply is None:
                return
            self._dispatch(target, reply)

    def _dispatch(self, target: _Worker, reply: Reply) -> None:
        with self._lock:
            now = time.monotonic()
            target.heard = now
            if reply.status is Status.STARTED:
                target.running = reply.id
                pending = target.pending.get(reply.id)
                if pending is not None:
                    pending.started = True
                    pending.deadline = now + pending.request.timeout
                return  # the pool's business, never the caller's
            pending = target.pending.get(reply.id)
            if reply.status is not Status.PARTIAL and target.running == reply.id:
                target.running = None
            if pending is None:
                return  # already settled: a late batch after a restart or cancel
            if reply.status is Status.PARTIAL:
                pending.deadline = now + pending.request.timeout
            else:
                target.pending.pop(reply.id, None)
            if pending.answered:
                return  # the caller was told it waited; this is the worker letting go
        pending.handler(reply)

    def _watch(self) -> None:
        while not self._stopping:
            time.sleep(WATCHDOG_INTERVAL)
            now = time.monotonic()
            casualties: list[tuple[_Worker, set[int]]] = []
            waited: list[_Pending] = []
            with self._lock:
                for target in list(self._workers.values()):
                    if not target.alive:
                        continue
                    expired, late = self._expired(target, now)
                    waited.extend(late)
                    died = target.process is not None and not target.process.is_alive()
                    if expired or (died and target.pending):
                        casualties.append((target, expired))
            for pending in waited:
                pending.handler(Reply(
                    pending.request.id, Status.TIMEOUT, waited=True,
                    message=(f"did not start within {pending.request.timeout:g}s: "
                             "the volume was busy with earlier work")))
            for target, expired in casualties:
                self._restart(target, expired=expired)

    def _expired(self, target: _Worker, now: float) -> tuple[set[int], list[_Pending]]:
        """Which requests prove this worker stuck, and which only waited.

        Until 0.66 every expired request proved it, and a deadline runs from
        submission -- so a check of the folder on screen, or a five-second
        health ping, queued behind a listing or a walk that was making
        progress expired, and the watchdog killed a worker that was working.
        Three of those in a minute marked the volume unreachable, which is
        the folder vanishing in the middle of a copy. A request that has not
        started says nothing about the process unless the process is also not
        doing anything else, and the worker says when it starts one.

        Called with the lock held. Requests that only waited are marked
        answered, withdrawn at the worker, and returned for the caller to be
        told outside the lock.
        """
        expired: set[int] = set()
        late: list[_Pending] = []
        idle = target.running is None and now - target.heard >= IDLE_GRACE
        for p in target.pending.values():
            if p.deadline > now:
                continue
            if not target.announces or p.started or idle:
                expired.add(p.request.id)
                continue
            # Waiting behind something the worker is still doing. Give the
            # worker as long again to reach it and let go; a start in the
            # meantime makes it an ordinary running request.
            p.deadline = now + p.request.timeout
            if not p.answered:
                p.answered = True
                late.append(p)
                try:
                    target.control.put(("cancel", p.request.id))
                except (ValueError, OSError):
                    pass
        return expired, late

    def _restart(self, target: _Worker, *, expired: set[int]) -> None:
        """Kill a worker, answer everything it owed, and let the next request
        spawn a fresh one.

        Restarting lazily rather than here keeps the rule that nothing touches a
        volume until something asks for it: a volume nobody is looking at any
        more does not get a new process.
        """
        with self._lock:
            outstanding = target.pending
            target.pending = {}
            target.alive = False
            if self._workers.get(target.key) is target:
                del self._workers[target.key]
            self._restarts.setdefault(target.key, []).append(time.monotonic())
            unreachable = self._unreachable(target.key)

        self._stop(target, timeout=KILL_GRACE)

        note = (
            f"{target.key} stopped responding and was restarted; re-issue the request"
            if not unreachable else
            f"{target.key} is not recovering and is marked unreachable"
        )
        for request_id, pending in outstanding.items():
            if pending.answered:
                continue  # told already, when it was given up on
            status = Status.TIMEOUT if request_id in expired else Status.GONE
            pending.handler(Reply(request_id, status, message=note))

    def _stop(self, target: _Worker, *, timeout: float) -> None:
        """End a worker and let go of its queues.

        Asked first, insisted on second: a worker between requests exits on the
        sentinel and takes its buffered replies with it, and one blocked inside
        a syscall is terminated, which is the whole reason it is a process.
        """
        target.alive = False
        process = target.process
        if process is not None and process.is_alive():
            try:
                target.inbox.put(None)
            except (ValueError, OSError):
                pass
            process.join(timeout)
            if process.is_alive():
                process.terminate()
                process.join(KILL_GRACE)
            if process.is_alive():
                process.kill()
                process.join(KILL_GRACE)
        if target.reader is not None:
            target.reader.join(READER_POLL * 4)
        # `cancel_join_thread` matters here: without it the parent blocks at
        # exit trying to flush a queue whose reader has been killed.
        for q in (target.inbox, target.outbox, target.control):
            try:
                q.cancel_join_thread()
                q.close()
            except (ValueError, OSError, AssertionError):
                pass
