"""One worker process. Every real filesystem call for one volume happens here.

Why a process rather than a thread: an SMB call against a share that has gone
away blocks in the kernel for 30 to 45 seconds and cannot be interrupted. A
thread in that state can only be waited on. A process can be killed, which is
what the pool does, and why nothing in here holds state worth keeping — being
killed mid-operation is a normal thing to happen to this process, not a fault.

Two consequences shape the code below.

  * The loop handles one request at a time. Overlapping them would let one hung
    call strand the others, and the pool could not tell which of them to fail.
  * The deadline on a request is enforced here only between syscalls, so it
    catches the slow case: a share that answers, badly. The hard case, where a
    single call never returns, cannot be caught from inside this process at all
    and is the pool's job.

The deadline measures time without progress rather than total time. A listing
that keeps delivering batches is not late however long it runs; one that stops
delivering is late even if it started a moment ago.
"""

from __future__ import annotations

import hashlib
import ntpath
import os
import queue
import shutil
import signal
import subprocess
import time
from dataclasses import replace
from typing import Any

from app.io import archive, decode, elevate, gdi, gitstatus, holders, paths, search
from app.io import textfile, virtualfiles
from app.io.protocol import (
    BATCH_SIZE,
    HASH_ALGORITHMS,
    WALK_HEARTBEAT,
    ICON_FILE,
    ICON_FOLDER,
    LIST_FILE,
    MAX_LIST_PATHS,
    PICTURE_FAMILIES,
    PREVIEW_TEXT_BYTES,
    Entry,
    Op,
    Preview,
    PreviewForm,
    Reply,
    Request,
    Status,
    own_icon_kind,
    preview_family,
)

#: The shell, for opening a file the way Explorer does. Optional at import so
#: the module still loads where pywin32 does not; `_open` says so rather than
#: guessing when it is missing.
try:
    import pythoncom
    import win32con
    import win32event
    import win32gui
    import win32process
    from win32com.shell import shell as win32shell, shellcon
except Exception:  # noqa: BLE001 - reported by _open, like paths.win32_problem
    pythoncom = None
    win32con = None
    win32event = None
    win32gui = None
    win32process = None
    win32shell = None
    shellcon = None

#: 0.43: attributes and file times. Separate from the block above so a
#: machine with half of pywin32 still gets whichever half it has.
try:
    import win32file
except Exception:  # noqa: BLE001
    win32file = None

#: Whether this process has initialised COM. Done once, lazily, and only for
#: the shell: `ShellExecuteEx` hands the work to shell extensions, and most of
#: them require a single-threaded apartment. Without it the association can
#: resolve differently -- or not at all -- which looks from the outside like a
#: file manager that cannot open its own files.
_com_ready = False

#: Rows between checks of the clock and the control queue. Checking on every
#: row costs more than the enumeration itself at 50,000 rows; this keeps a
#: cancel responsive to roughly a millisecond of work.
CHECK_INTERVAL = 128

#: How many subfolder names a FOLDERS request returns before it stops looking.
#: A dropdown is a way of getting somewhere quickly, and a menu past about this
#: length has stopped being one -- so the cap is on the scan rather than on the
#: drawing, and the folder is never enumerated past it.
FOLDER_LIMIT = 200

#: Windows error numbers that mean the path or the server is no longer there.
#: They are answered with GONE rather than ERROR because the difference matters
#: to the caller: GONE is what puts a tab into "reconnecting" instead of
#: showing an error nobody can act on.
_GONE_WINERRORS = frozenset({51, 53, 54, 55, 59, 64, 67, 121, 1222, 1231, 1232})

#: Characters that would turn an icon key into something path-shaped. The
#: guarantee an ICON request makes is that it never touches a path, and the
#: way that guarantee gets lost is by someone handing it one.
_SEPARATORS = ("\\", "/", ":")


def run(inbox: Any, outbox: Any, control: Any) -> None:
    """Process entry point.

    Answers every request it takes, including the ones it fails. A request that
    produces no reply is a tab waiting forever, so the failure paths below are
    all explicit and the loop's own exception handler is the backstop.
    """
    # Ctrl-C in the console goes to every process in the group, this one
    # included, and a worker that dies on it leaves the parent waiting on
    # replies that are never coming. When this process ends is the pool's
    # decision and nobody else's, so the signal is ignored here and the pool's
    # sentinel and terminate are the only ways out.
    try:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    except (ValueError, OSError):  # not the main thread, or no such signal
        pass

    # 0.56.5: and end with the window's process even when it crashed rather
    # than exiting. See `app/io/orphans.py`.
    from app.io.orphans import follow_parent

    follow_parent()

    cancelled: set[int] = set()
    while True:
        try:
            request = inbox.get()
        except (EOFError, OSError):  # the parent went away
            return
        except KeyboardInterrupt:  # raced the handler being installed
            continue
        if request is None:
            return
        _drain_control(control, cancelled)
        if request.id in cancelled:
            cancelled.discard(request.id)
            outbox.put(Reply(request.id, Status.CANCELLED))
            continue
        # 0.66: tell the pool this one is running. Until this arrives the
        # pool counts the request as waiting, and a request that waits too
        # long is answered as such rather than taken as proof this process
        # is stuck.
        outbox.put(Reply(request.id, Status.STARTED))
        try:
            _handle(request, outbox, control, cancelled)
        except Exception as exc:  # noqa: BLE001 - see the docstring
            outbox.put(Reply(request.id, Status.ERROR, message=_describe(exc)))


#: 0.41: what may not happen inside an archive, which is read-only here.
_ARCHIVE_WRITES = frozenset({Op.MKDIR, Op.RENAME, Op.RENAME_MANY, Op.DELETE,
                             Op.ATTRIBUTES, Op.LINK, Op.PASTE_VIRTUAL,
                             Op.WRITE_TEXT})
#: Reads that ask Windows about a real file, which a name inside an archive is
#: not. Answered with a plain refusal; the callers already treat a failure as
#: "no badge", "no icon", "no marks".
_ARCHIVE_UNKNOWN = frozenset({Op.OVERLAY, Op.FILE_ICON, Op.GIT, Op.LOGIX,
                              Op.READ_TEXT})
#: Reads about the place rather than the file, answered for the folder the
#: archive is in: how much room there is, where a terminal opens.
_ARCHIVE_HOST = frozenset({Op.FREE_SPACE, Op.RUN})


def _in_archive(path: str) -> tuple[str, str] | None:
    """`(archive, inner)` when `path` is inside an archive file, else None.

    Name first, then one `isfile` -- a folder that is merely called
    `backup.zip` is a folder, and is listed as one.
    """
    found = archive.split(path)
    if found is None or not archive.is_archive_file(found[0]):
        return None
    return found


def _handle(request: Request, outbox: Any, control: Any, cancelled: set[int]) -> None:
    if request.op in _ARCHIVE_WRITES or request.op in _ARCHIVE_UNKNOWN \
            or request.op in _ARCHIVE_HOST or request.op in _ARCHIVE_READS:
        found = _in_archive(request.path)
        if found is not None:
            if request.op in _ARCHIVE_WRITES:
                outbox.put(Reply(request.id, Status.ERROR, message=archive.READ_ONLY))
                return
            if request.op in _ARCHIVE_UNKNOWN:
                outbox.put(Reply(request.id, Status.ERROR,
                                 message="not available inside an archive"))
                return
            if request.op in _ARCHIVE_HOST:
                request = replace(request, path=os.path.dirname(found[0]) or found[0])
            else:
                _ARCHIVE_READS[request.op](request, outbox, control, cancelled, *found)
                return
    if request.op is Op.LIST:
        _list(request, outbox, control, cancelled)
    elif request.op is Op.STAT:
        _stat(request, outbox)
    elif request.op is Op.DIR_SIZE:
        _dir_size(request, outbox, control, cancelled)
    elif request.op is Op.RESOLVE:
        _resolve(request, outbox)
    elif request.op is Op.OPEN:
        _open(request, outbox)
    elif request.op is Op.NETWORK:
        _network(request, outbox)
    elif request.op is Op.CONNECT:
        _connect(request, outbox)
    elif request.op is Op.RUN:
        _run(request, outbox)
    elif request.op is Op.ELEVATE:
        _elevate(request, outbox)
    elif request.op is Op.OVERLAY:
        _overlays(request, outbox)
    elif request.op is Op.FOLDERS:
        _folders(request, outbox, control, cancelled)
    elif request.op is Op.GIT:
        outbox.put(Reply(request.id, Status.OK,
                         payload=gitstatus.status(request.path, request.timeout)))
    elif request.op is Op.WALK:
        _walk(request, outbox, control, cancelled)
    elif request.op is Op.DRIVES:
        _drives(request, outbox)
    elif request.op is Op.EJECT:
        _eject(request, outbox)
    elif request.op is Op.FREE_SPACE:
        _free_space(request, outbox)
    elif request.op is Op.MKDIR:
        _mkdir(request, outbox)
    elif request.op is Op.RENAME:
        _rename(request, outbox)
    elif request.op is Op.RENAME_MANY:
        _rename_many(request, outbox)
    elif request.op is Op.HASH:
        _hash(request, outbox, control, cancelled)
    elif request.op is Op.ATTRIBUTES:
        _attributes(request, outbox, control, cancelled)
    elif request.op is Op.LINK:
        _link(request, outbox)
    elif request.op is Op.LINK_TARGET:
        _link_target(request, outbox)
    elif request.op is Op.PASTE_VIRTUAL:
        _paste_virtual(request, outbox, control, cancelled)
    elif request.op is Op.READ_TEXT:
        _read_text(request, outbox)
    elif request.op is Op.WRITE_TEXT:
        _write_text(request, outbox)
    elif request.op is Op.DELETE:
        _delete(request, outbox)
    elif request.op is Op.PING:
        outbox.put(Reply(request.id, Status.OK, payload={"time": time.time(), "pid": os.getpid()}))
    elif request.op is Op.STALL:
        # Deliberately ignores the deadline and the control queue. Anything
        # less is not the failure being imitated: a worker that can still
        # notice a cancel is a worker that is answering.
        limit = float(request.args.get("seconds", 0)) or None
        started = time.monotonic()
        while limit is None or time.monotonic() - started < limit:
            time.sleep(0.25)
        outbox.put(Reply(request.id, Status.OK, payload={"stalled": limit}))
    elif request.op is Op.ICON:
        _icon(request, outbox)
    elif request.op is Op.FILE_ICON:
        _file_icons(request, outbox)
    elif request.op is Op.PREVIEW:
        _preview(request, outbox)
    elif request.op is Op.THUMBNAIL:
        _thumbnails(request, outbox)
    elif request.op is Op.LOGIX:
        _logix(request, outbox)
    else:
        outbox.put(Reply(request.id, Status.ERROR, message=f"unknown op {request.op!r}"))


# --------------------------------------------------------------------------
# Operations.
# --------------------------------------------------------------------------


def _list(request: Request, outbox: Any, control: Any, cancelled: set[int]) -> None:
    """Stream a directory listing in batches, never accumulating the whole of it.

    `os.scandir` and nothing else: on Windows the `DirEntry` carries size, mtime
    and attributes from the directory enumeration itself, so a 50,000-row
    listing with every column is one pass and no extra syscalls. A per-row
    `os.stat` here would be 50,000 SMB round trips.
    """
    if paths.server_of(request.path):
        _list_shares(request, outbox)
        return
    deadline = time.monotonic() + request.timeout
    batch: list[Entry] = []
    seq = 0
    seen = 0

    try:
        scanner = os.scandir(paths.api(request.path))
    except OSError as exc:
        outbox.put(_failure(request, exc))
        return

    with scanner:
        while True:
            if seen % CHECK_INTERVAL == 0:
                _drain_control(control, cancelled)
                if request.id in cancelled:
                    cancelled.discard(request.id)
                    outbox.put(Reply(request.id, Status.CANCELLED, seq=seq))
                    return
                if time.monotonic() > deadline:
                    outbox.put(Reply(request.id, Status.TIMEOUT, seq=seq,
                                     message="no progress within the deadline"))
                    return
            try:
                entry = next(scanner)
            except StopIteration:
                break
            except OSError as exc:
                outbox.put(_failure(request, exc, seq=seq))
                return
            seen += 1
            row = _row(entry)
            if row is not None:
                batch.append(row)
            if len(batch) >= BATCH_SIZE:
                outbox.put(Reply(request.id, Status.PARTIAL, payload=batch, seq=seq))
                seq += 1
                batch = []
                deadline = time.monotonic() + request.timeout

    outbox.put(Reply(request.id, Status.OK, payload=batch, seq=seq))


#: What a share row carries as its attributes: a folder, nothing else known.
_SHARE_ATTRIBUTES = 0x10


def _list_shares(request: Request, outbox: Any) -> None:
    r"""0.61: the listing of a bare `\\server` is its shares, as folders.

    One call and a short answer, so it is sent whole rather than streamed. A
    share has no size or date of its own to report, and none is invented: the
    row says zero rather than a time that would be read as a modification.
    """
    try:
        names = paths.shares(request.path)
    except OSError as exc:
        outbox.put(_failure(request, exc))
        return
    outbox.put(Reply(request.id, Status.OK, payload=[
        Entry(name=name, is_dir=True, size=0, mtime=0.0,
              attributes=_SHARE_ATTRIBUTES)
        for name in names
    ]))


def _walk(request: Request, outbox: Any, control: Any, cancelled: set[int]) -> None:
    """Every file under a folder, streamed, with names relative to it.

    Depth first with an explicit stack rather than `os.walk`: `os.walk` builds
    each folder's whole list before yielding it, and it cannot be stopped in
    the middle of a 50,000-file folder. This is `_list`'s loop, run once per
    folder. See `Op.WALK` for the contract.
    """
    if request.args.get("duplicates"):
        _duplicates(request, outbox, control, cancelled)
        return
    limit = max(1, int(request.args.get("limit", 50_000)))
    with_folders = bool(request.args.get("folders"))
    # 0.42: a search is this walk with a filter. `keep` is None for a plain
    # walk, which is then exactly what it was.
    spec = search.spec_from(request.args.get("search"))
    if spec is not None and search.check(spec):
        outbox.put(Reply(request.id, Status.ERROR, message=search.check(spec)))
        return
    keep = search.matcher(spec) if spec is not None else None
    folder_results = with_folders or bool(spec is not None and spec.folders)
    batch: list[Entry] = []
    seq = 0
    seen = 0
    files = 0
    skipped = 0
    last_sent = time.monotonic()
    stack: list[tuple[str, str]] = [(request.path, "")]
    first = True

    def send(status: Status, message: str = "") -> None:
        nonlocal seq, batch, last_sent
        outbox.put(Reply(request.id, status, payload=batch, seq=seq, message=message))
        seq += 1
        batch = []
        last_sent = time.monotonic()

    def beat() -> None:
        """Between blocks of a file being read for its contents: a cancel
        reaches the middle of a large file, and the watchdog hears that the
        worker is busy rather than stuck."""
        _drain_control(control, cancelled)
        if request.id in cancelled:
            raise _WalkCancelled
        if time.monotonic() - last_sent >= WALK_HEARTBEAT:
            send(Status.PARTIAL)


    while stack:
        folder, relative = stack.pop()
        try:
            scanner = os.scandir(paths.api(folder))
        except OSError as exc:
            if first:
                # The folder asked about is not a subfolder that could not be
                # read; it is the walk failing, and says so like a listing.
                outbox.put(_failure(request, exc))
                return
            skipped += 1
            continue
        first = False
        subfolders: list[tuple[str, str]] = []
        with scanner:
            while True:
                if seen % CHECK_INTERVAL == 0:
                    _drain_control(control, cancelled)
                    if request.id in cancelled:
                        cancelled.discard(request.id)
                        outbox.put(Reply(request.id, Status.CANCELLED, seq=seq))
                        return
                try:
                    entry = next(scanner)
                except StopIteration:
                    break
                except OSError:
                    skipped += 1
                    break
                seen += 1
                row = _row(entry)
                if row is None:
                    continue
                name = entry.name if not relative else relative + "\\" + entry.name
                if row.is_dir:
                    if folder_results and (keep is None or keep(name, row, None)):
                        if not row.is_link and _is_junction(entry):
                            row = replace(row, is_link=True)
                        batch.append(replace(row, name=name))
                        files += 1
                        if files >= limit:
                            send(Status.OK, f"limit skipped={skipped}")
                            return
                    if not row.is_link:
                        # The real path for the next scandir; `name` is the one the
                        # UI sees. `entry.path` is already joined by the OS.
                        subfolders.append((entry.path, name))
                    continue
                if keep is not None:
                    try:
                        wanted = keep(name, row, lambda p=entry.path: paths.open_shared(p, "rb"),
                                      beat)
                    except _WalkCancelled:
                        cancelled.discard(request.id)
                        outbox.put(Reply(request.id, Status.CANCELLED, seq=seq))
                        return
                    if not wanted:
                        if time.monotonic() - last_sent >= WALK_HEARTBEAT:
                            send(Status.PARTIAL)
                        continue
                batch.append(replace(row, name=name))
                files += 1
                if files >= limit:
                    note = f"limit skipped={skipped}"
                    send(Status.OK, note)
                    return
                if len(batch) >= BATCH_SIZE:
                    send(Status.PARTIAL)
                if time.monotonic() - last_sent >= WALK_HEARTBEAT:
                    send(Status.PARTIAL)
        # Reversed so the stack hands them back in the order they were read.
        stack.extend(reversed(subfolders))
        if time.monotonic() - last_sent >= WALK_HEARTBEAT:
            send(Status.PARTIAL)

    send(Status.OK, f"skipped={skipped}")


def _folders(request: Request, outbox: Any, control: Any, cancelled: set[int]) -> None:
    """The subfolder names of one folder, and whether there were more.

    The cap is the whole point. This answers a dropdown, and a dropdown of two
    hundred entries is already past being a way of getting anywhere -- so the
    scan stops at the limit rather than enumerating a 50,000-row folder to
    show the first twenty of it. `more` is what lets the menu say so instead
    of quietly lying about what is in the folder.

    Sorted here rather than by the caller, because here is where the whole
    list exists and it is never longer than the cap.
    """
    limit = max(1, int(request.args.get("limit", FOLDER_LIMIT)))
    deadline = time.monotonic() + request.timeout
    names: list[str] = []
    seen = 0
    more = False

    try:
        scanner = os.scandir(paths.api(request.path))
    except OSError as exc:
        outbox.put(_failure(request, exc))
        return

    with scanner:
        while True:
            if seen % CHECK_INTERVAL == 0:
                _drain_control(control, cancelled)
                if request.id in cancelled:
                    cancelled.discard(request.id)
                    outbox.put(Reply(request.id, Status.CANCELLED))
                    return
                if time.monotonic() > deadline:
                    # A partial answer, not a failure. Some of the siblings is
                    # a usable menu; nothing at all is a menu that says the
                    # folder is empty, which it is not.
                    outbox.put(Reply(request.id, Status.TIMEOUT, payload={
                        "names": sorted(names, key=str.lower), "more": True,
                    }, message="partial; the scan exceeded its deadline"))
                    return
            try:
                entry = next(scanner)
            except StopIteration:
                break
            except OSError as exc:
                outbox.put(_failure(request, exc))
                return
            seen += 1
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if len(names) >= limit:
                more = True
                break
            names.append(entry.name)

    outbox.put(Reply(request.id, Status.OK, payload={
        "names": sorted(names, key=str.lower), "more": more,
    }))


def _is_junction(entry: os.DirEntry) -> bool:
    """A junction, which `is_symlink` does not report. 3.12 can say so; before
    that, `False` -- the walk then treats it as it always has."""
    check = getattr(entry, "is_junction", None)
    try:
        return bool(check()) if check is not None else False
    except OSError:
        return False


def _row(entry: os.DirEntry) -> Entry | None:
    """One row from a `DirEntry`, or None if it disappeared mid-enumeration.

    A file deleted while the directory is being read is not a failed listing,
    it is a row that is no longer there. Everything read here is served from
    the enumeration on Windows and costs nothing.
    """
    try:
        stat = entry.stat(follow_symlinks=False)
        is_dir = entry.is_dir(follow_symlinks=False)
        is_link = entry.is_symlink()
    except OSError:
        return None
    return Entry(
        name=entry.name,
        is_dir=is_dir,
        size=0 if is_dir else stat.st_size,
        mtime=stat.st_mtime,
        attributes=getattr(stat, "st_file_attributes", 0),
        is_link=is_link,
    )


def _stat(request: Request, outbox: Any) -> None:
    try:
        stat = os.stat(paths.api(request.path), follow_symlinks=False)
    except OSError as exc:
        outbox.put(_failure(request, exc))
        return
    outbox.put(Reply(request.id, Status.OK, payload=Entry(
        name=os.path.basename(request.path.rstrip("\\")) or request.path,
        is_dir=os.path.isdir(paths.api(request.path)),
        size=stat.st_size,
        mtime=stat.st_mtime,
        attributes=getattr(stat, "st_file_attributes", 0),
        is_link=os.path.islink(paths.api(request.path)),
    )))


def _dir_size(request: Request, outbox: Any, control: Any, cancelled: set[int]) -> None:
    """Recursive size of a folder. Lazy by definition — this is only ever asked
    for on demand, never to fill a column.
    """
    deadline = time.monotonic() + request.timeout
    total = 0
    files = 0
    folders = 0
    stack = [request.path]
    seen = 0

    while stack:
        current = stack.pop()
        try:
            scanner = os.scandir(paths.api(current))
        except OSError as exc:
            if current == request.path:
                outbox.put(_failure(request, exc))
                return
            continue  # an unreadable subfolder is skipped, not fatal
        with scanner:
            for entry in scanner:
                seen += 1
                if seen % CHECK_INTERVAL == 0:
                    _drain_control(control, cancelled)
                    if request.id in cancelled:
                        cancelled.discard(request.id)
                        outbox.put(Reply(request.id, Status.CANCELLED))
                        return
                    if time.monotonic() > deadline:
                        outbox.put(Reply(request.id, Status.TIMEOUT, payload={
                            "bytes": total, "files": files, "folders": folders,
                        }, message="partial total; the walk exceeded its deadline"))
                        return
                try:
                    if entry.is_dir(follow_symlinks=False):
                        folders += 1
                        stack.append(entry.path)
                    else:
                        files += 1
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue

    outbox.put(Reply(request.id, Status.OK, payload={
        "bytes": total, "files": files, "folders": folders,
    }))


def _open(request: Request, outbox: Any) -> None:
    """Open a path the way Explorer opens it.

    `ShellExecuteEx` with `SEE_MASK_INVOKEIDLIST` rather than `os.startfile`,
    and the difference is not cosmetic. `os.startfile` is `ShellExecuteW` on a
    path string, which resolves the association from the extension alone; the
    IDLIST form builds the shell item first and invokes the default verb from
    its context menu, which is the same path Explorer takes. Where the two
    differ, the string form is the one that ends up asking which application to
    use for a file that already has one -- per-user choices set through Open
    With and the modern association store live on the item, not on the
    extension.

    `SEE_MASK_FLAG_NO_UI` suppresses the shell's own error boxes: this is a
    background process with no window, and a modal dialog it owns is one nobody
    can be sure of finding. Failures come back as a reply and land in the
    pane's status line instead. The picker for a file type that genuinely has
    no default is not an error box and still appears, exactly as it does in
    Explorer.

    The call returns as soon as the shell has taken the request rather than
    when the application exits. It can still block -- the association lookup
    reads the file, and on a share that has stopped answering that read blocks
    like any other -- which is the reason this is in a worker rather than three
    lines in a slot.

    A verb is accepted because the ones Windows already knows -- edit, print,
    properties -- cost nothing to pass through and save inventing a mechanism
    for them later. Empty means the default, which is not the same as "open":
    a folder's default is explore, and a shortcut's is whatever it points at.
    """
    verb = str(request.args.get("verb", "") or "")
    answer = {"path": request.path, "verb": verb}

    if win32shell is not None:
        _ensure_com()
        # `lpVerb` is omitted rather than passed as None, because omitting it is
        # what asks for the item's default verb.
        options = {
            "fMask": shellcon.SEE_MASK_INVOKEIDLIST | shellcon.SEE_MASK_FLAG_NO_UI,
            "lpFile": request.path,
            "nShow": win32con.SW_SHOWNORMAL,
        }
        if verb:
            options["lpVerb"] = verb
        try:
            win32shell.ShellExecuteEx(**options)
        except Exception as exc:  # noqa: BLE001 - pywintypes.error is not an OSError
            outbox.put(Reply(request.id, _shell_status(exc), message=_describe(exc)))
            return
        outbox.put(Reply(request.id, Status.OK, payload=answer))
        return

    # Without pywin32 there is still `os.startfile`, which opens most things
    # correctly. It is the fallback rather than the implementation because the
    # cases where it differs are the ones a file manager gets complained about.
    opener = getattr(os, "startfile", None)
    if opener is None:
        outbox.put(Reply(request.id, Status.ERROR,
                         message="opening a file with the shell needs Windows"))
        return
    try:
        opener(request.path, verb) if verb else opener(request.path)
    except OSError as exc:
        outbox.put(_failure(request, exc))
        return
    outbox.put(Reply(request.id, Status.OK, payload=answer))


#: Where a program that is not on `PATH` is looked for, by the bare name the
#: table holds. Two entries rather than a search: walking Program Files for
#: something called `BCompare.exe` is thousands of reads for a menu entry, and
#: an installer that put it somewhere else is a case for typing the full path
#: into the table, which the table already allows.
#:
#: The versioned folders are listed oldest last so a machine with two installs
#: gets the newer one. Adding a tool here is a convenience, never a dependency:
#: nothing in this application stops working when none of these exist.
KNOWN_PROGRAMS: dict[str, tuple[str, ...]] = {
    "bcompare.exe": (
        r"Beyond Compare 5\BCompare.exe",
        r"Beyond Compare 4\BCompare.exe",
        r"Beyond Compare 3\BCompare.exe",
    ),
    "winmergeu.exe": (r"WinMerge\WinMergeU.exe",),
    # 0.50.1: File Compare's per-user install (`%LOCALAPPDATA%\Programs`).
    # Its installer puts it on PATH, but a File Manager already running when
    # it was installed still has the old PATH -- and without this, Ctrl+F2
    # quietly went to Beyond Compare until File Manager was restarted.
    "filecompare.exe": (r"FileCompare\FileCompare.exe",),
    "code.exe": (r"Microsoft VS Code\Code.exe",),
    "notepad++.exe": (r"Notepad++\notepad++.exe",),
    "wt.exe": (r"WindowsApps\wt.exe",),
}


def _program_roots() -> list[str]:
    """The folders `KNOWN_PROGRAMS` is relative to, most likely first.

    Read from the environment rather than hardcoded: `ProgramFiles` is where
    Windows says it is, which on a 32-bit process is not the same folder as on
    a 64-bit one, and a machine can have it somewhere else entirely.
    """
    names = ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
    roots: list[str] = []
    for name in names:
        value = os.environ.get(name)
        if not value:
            continue
        roots.append(value)
        if name == "LOCALAPPDATA":
            roots.append(os.path.join(value, "Programs"))
    return roots


def locate(program: str) -> str:
    """Where a program is on this machine, or "" if it is not here.

    Three places in order, and the order is the answer to "which one did the
    user mean": a path they typed, then `PATH`, then the handful of install
    folders `KNOWN_PROGRAMS` knows about. A bare name that `PATH` answers is
    always the one Windows itself would start.

    A filesystem call, which is why it is here and not in the table.
    """
    if not program:
        return ""
    if os.path.isabs(program) or os.sep in program or "/" in program:
        expanded = os.path.expandvars(program)
        return expanded if os.path.exists(expanded) else ""
    found = shutil.which(program)
    if found:
        return found
    for relative in KNOWN_PROGRAMS.get(program.lower(), ()):
        for root in _program_roots():
            candidate = os.path.join(root, relative)
            if os.path.exists(candidate):
                return candidate
    return ""


def _write_list(paths_to_write: list[str]) -> str:
    """Write the selection to a file and return its path, for `%L`.

    UTF-8 with a BOM, and the BOM is not optional: a list of file names is
    exactly the content that carries accented characters, and the Windows
    programs most likely to be handed one read a file with no BOM as the system
    code page. The file is left in `%TEMP%` rather than deleted, because the
    program that was started is still reading it and nothing here knows when it
    has finished -- `%TEMP%` is the place whose contents are somebody else's
    problem, which is the whole reason it exists.
    """
    import tempfile

    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8-sig", suffix=".txt",
        prefix="filemanager-", delete=False, newline="\r\n")
    with handle:
        for line in paths_to_write:
            handle.write(line + "\n")
    return handle.name


def _run(request: Request, outbox: Any) -> None:
    """Start a program, in a folder, and say that it started.

    With a console of its own, and not waited for. `CREATE_NEW_CONSOLE` is
    what puts PowerShell and cmd on the screen: until 0.63 this was
    `DETACHED_PROCESS`, which for a console program means *no* console, so
    the terminal started, found nothing to read and exited without a window
    ever appearing -- while the status line said "started". A program with a
    window of its own ignores the flag. A console of its own also means a
    Ctrl+C anywhere else never reaches it, and nothing here holds the child,
    so closing this application leaves it running. No new process group:
    that flag switches Ctrl+C off inside the child, which in a terminal is the
    key that stops a command.

    The reply comes back as soon as the process exists: waiting for it would
    hold this worker -- and therefore every listing on this volume -- for as
    long as somebody left an editor open.

    The working directory is the reason this is worth a worker rather than
    three lines in a slot. A child inherits it, and a handle to a folder keeps
    that folder open: a terminal started by the window process would pin the
    window's own folder for the life of the terminal, which is how an
    application ends up unable to eject a drive it is not using.
    """
    program = str(request.args.get("program", "") or "")
    alternatives = [str(item) for item in (request.args.get("alternatives") or ())]
    arguments = [str(item) for item in (request.args.get("arguments") or ())]
    wanted = [str(item) for item in (request.args.get("list") or ())]

    found = ""
    tried: list[str] = []
    for candidate in [program, *alternatives]:
        if not candidate:
            continue
        tried.append(candidate)
        found = locate(candidate)
        if found:
            break
    if not found:
        names = " or ".join(tried) or "nothing"
        outbox.put(Reply(request.id, Status.ERROR,
                         message=f"{names} is not installed on this machine"))
        return

    written = ""
    if any(item == LIST_FILE for item in arguments):
        if len(wanted) > MAX_LIST_PATHS:
            outbox.put(Reply(request.id, Status.ERROR,
                             message=f"{len(wanted)} files is too many to list"))
            return
        try:
            written = _write_list(wanted)
        except OSError as exc:
            outbox.put(_failure(request, exc))
            return
        arguments = [written if item == LIST_FILE else item for item in arguments]

    working = str(request.args.get("working", "") or "") or None
    if working and not os.path.isdir(working):
        # Refused rather than started in whatever the parent's folder is. A
        # terminal that opens somewhere other than where it was asked for is
        # worse than one that does not open: the next command runs in the wrong
        # place and nothing says so.
        outbox.put(Reply(request.id, Status.GONE,
                         message="that folder is not there any more"))
        return

    if request.args.get("admin"):
        _run_elevated(request, outbox, found, arguments, working, written)
        return

    options: dict[str, Any] = {"cwd": working, "close_fds": True}
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    if flags:
        options["creationflags"] = flags

    try:
        started = subprocess.Popen([found, *arguments], **options)  # noqa: S603
    except OSError as exc:
        outbox.put(_failure(request, exc))
        return

    outbox.put(Reply(request.id, Status.OK, payload={
        "program": found,
        "arguments": arguments,
        "pid": started.pid,
        "list": written,
        "admin": False,
    }))


#: Shells that are told their folder in their arguments when elevated, because
#: the working directory alone does not get them there. Keyed on the file name
#: without its extension, lower case.
_POWERSHELLS = frozenset({"powershell", "pwsh"})
_CMD = "cmd"
_TERMINAL = "wt"


def elevated_command(program: str, arguments: list[str],
                     working: str) -> tuple[str, str]:
    """The parameter string and folder for starting `program` elevated.

    Two things go wrong with an elevated program that do not go wrong with an
    ordinary one, and both are about the folder. An elevated process runs in
    a different logon session, where a drive letter mapped in this one does
    not exist -- so the folder goes over as UNC. And the folder handed to the
    shell is not reliably the one the program starts in: an elevated cmd
    opens in System32 whatever it was given. So the three terminals this
    application ships rows for are told the folder in their arguments as
    well, and only when the row gave them no arguments of its own -- a
    template somebody wrote is theirs. cmd gets `pushd` rather than `cd`
    because `cd` refuses a UNC path and `pushd` maps it to a letter.

    Pure, so the quoting is tested off Windows.
    """
    folder = paths.resolve(working) if working else ""
    # ntpath rather than os.path: a Windows path on every platform, so the
    # tests mean what they say off Windows.
    stem = ntpath.splitext(ntpath.basename(program))[0].lower()
    if folder and not arguments:
        if stem in _POWERSHELLS:
            literal = folder.replace("'", "''")
            arguments = ["-NoExit", "-Command", f"Set-Location -LiteralPath '{literal}'"]
        elif stem == _CMD:
            # cmd does not parse its command line the way every other program
            # does, so it is written by hand: `/k` takes the rest of the line,
            # and a folder name cannot contain a double quote.
            return f'/k pushd "{folder}"', folder
        elif stem == _TERMINAL:
            arguments = ["-d", folder]
    return subprocess.list2cmdline(arguments), folder


def _run_elevated(request: Request, outbox: Any, found: str,
                  arguments: list[str], working: str | None, written: str) -> None:
    """Start the program as administrator: the shell's `runas`, as Explorer's
    "Run as administrator" does.

    The program is elevated and this application is not. Nothing of ours runs
    with the elevated token, so `elevate.ACTIONS` -- which is about this
    application making a change as administrator -- has nothing to say here;
    what stands in for its rule is the consent prompt, which Windows shows
    every time and which a person answers.

    `ShellExecuteEx` returns once the prompt is answered, which is why the
    request's deadline carries `elevate.CONSENT_GRACE` (`Commands.run`). A No
    comes back as error 1223 and is answered CANCELLED, so the status line
    can say it was declined rather than that something failed.
    """
    if win32shell is None:
        outbox.put(Reply(request.id, Status.ERROR,
                         message="running as administrator needs pywin32 on Windows"))
        return
    parameters, folder = elevated_command(found, arguments, working or "")
    _ensure_com()
    options: dict[str, Any] = {
        # The mask `_elevate` uses, which is known to raise the prompt;
        # FLAG_NO_UI is left off rather than tested against consent.
        "fMask": shellcon.SEE_MASK_NOCLOSEPROCESS,
        "lpVerb": "runas",
        "lpFile": found,
        "lpParameters": parameters,
        "nShow": win32con.SW_SHOWNORMAL,
    }
    if folder:
        options["lpDirectory"] = folder
    try:
        started = win32shell.ShellExecuteEx(**options)
    except Exception as exc:  # noqa: BLE001 - pywintypes.error is not an OSError
        number = exc.args[0] if getattr(exc, "args", None) and \
            isinstance(exc.args[0], int) else getattr(exc, "winerror", None)
        if number == 1223:  # ERROR_CANCELLED: the prompt was answered No
            outbox.put(Reply(request.id, Status.CANCELLED,
                             message="administrator was declined"))
            return
        outbox.put(Reply(request.id, _shell_status(exc), message=_describe(exc)))
        return

    pid = None
    process = started.get("hProcess") if isinstance(started, dict) else None
    if process:
        try:
            pid = win32process.GetProcessId(process) if win32process is not None else None
        except Exception:  # noqa: BLE001 - the pid is a courtesy
            pid = None
        try:
            win32api_close(process)
        except Exception:  # noqa: BLE001
            pass
    outbox.put(Reply(request.id, Status.OK, payload={
        "program": found,
        "arguments": parameters,
        "pid": pid,
        "list": written,
        "admin": True,
    }))


def _network(request: Request, outbox: Any) -> None:
    """The network locations this session holds, as plain dicts.

    `_drives`' sibling and its complement. That one reads a bitmask of letters;
    this one reads the redirector's table of connections, which is where a
    share with no letter lives -- and a share with no letter is the whole
    reason this op exists. Neither touches a server.
    """
    found, problem = paths.connections()
    outbox.put(Reply(request.id, Status.OK, payload={
        "connections": [
            {"remote": item.remote, "local": item.local,
             "provider": item.provider, "label": item.label}
            for item in found
        ],
        # Carried rather than folded into the status, because a machine with
        # nothing mapped is a success and so is a machine with four shares.
        # What this distinguishes is those two from "the call failed", which
        # looked exactly like the first one until it was asked to say so.
        "problem": problem,
    }))


def _connect(request: Request, outbox: Any) -> None:
    """Attach to a share again. The one op here that is a network call by
    nature, which is why it has a deadline of its own and why nothing sends it
    without being asked.
    """
    why = paths.connect(request.path,
                        remember=bool(request.args.get("remember")),
                        user=str(request.args.get("user") or ""),
                        password=str(request.args.get("password") or ""),
                        save_credential=bool(request.args.get("save")))
    if why:
        outbox.put(Reply(request.id, Status.ERROR, message=why))
        return
    outbox.put(Reply(request.id, Status.OK, payload={"path": request.path}))


def _drives(request: Request, outbox: Any) -> None:
    """The drive letters, as plain dicts.

    `paths.drives` reads the session table and the drive-type bitmask and
    probes nothing, so a mapped drive whose server is down is listed as fast as
    a local disk -- which is the whole point, since a picker that hangs on open
    is worse than no picker.
    """
    refresh = bool(request.args.get("refresh", False))
    listed = paths.drives(refresh=refresh)
    outbox.put(Reply(request.id, Status.OK, payload=[
        {"letter": d.letter, "type": d.type, "unc": d.unc, "ejectable": d.ejectable}
        for d in listed
    ]))


def _eject(request: Request, outbox: Any) -> None:
    """Ask Windows to remove a USB drive. See `app/io/eject.py`."""
    from app.io.eject import eject

    outcome = eject(str(request.args.get("letter", "")))
    if outcome.ok:
        outbox.put(Reply(request.id, Status.OK, payload={"message": outcome.message}))
    else:
        outbox.put(Reply(request.id, Status.ERROR, message=outcome.message))


def _free_space(request: Request, outbox: Any) -> None:
    try:
        usage = shutil.disk_usage(paths.api(request.path))
    except (OSError, ValueError) as exc:
        outbox.put(_failure(request, exc if isinstance(exc, OSError) else OSError(str(exc))))
        return
    outbox.put(Reply(request.id, Status.OK, payload={
        "total": usage.total, "used": usage.used, "free": usage.free,
    }))


def _icon(request: Request, outbox: Any) -> None:
    """Shell icons for a set of kinds, without going near a volume.

    `SHGFI_USEFILEATTRIBUTES` is what makes this safe to ask for while a
    listing of 50,000 rows is still painting: it tells the shell to answer
    from the extension and the attributes handed in and not to look at the
    path at all. The names below are invented for that reason. Nothing called
    `file.pdf` needs to exist, and on a share that has stopped answering it
    must not be looked for -- the icon for a PDF is a fact about this machine,
    not about the folder being listed.

    The cost of that is a file with an icon of its own -- an executable, a
    shortcut, an .ico -- showing the generic icon for its type. Reading the
    real one means opening the file, which is a per-path request against that
    file's own volume and is deliberately not this call.

    Missing keys rather than null ones: a kind the shell had nothing for is
    left out of the answer, so a caller can tell "no icon" from "not asked".
    """
    keys = [str(key) for key in (request.args.get("keys") or [])]
    size = 32 if int(request.args.get("size", 16) or 16) > 16 else 16
    if not keys:
        outbox.put(Reply(request.id, Status.OK, payload={"size": size, "icons": {}}))
        return
    if win32shell is None or win32gui is None or not gdi.available() or shellcon is None:
        outbox.put(Reply(request.id, Status.ERROR, payload={"size": size, "icons": {}},
                         message="shell icons need pywin32 on Windows"))
        return

    _ensure_com()
    deadline = time.monotonic() + request.timeout
    icons: dict[str, bytes] = {}
    # Why nothing came back, for the reply to carry. An empty answer that does
    # not say why is a diagnostic dead end: an extension the shell genuinely
    # has no icon for and a call that is not there at all look identical from
    # the outside, and one of those is a bug in this file.
    problems: list[str] = []
    for key in keys:
        if time.monotonic() > deadline:
            outbox.put(Reply(request.id, Status.TIMEOUT,
                             payload={"size": size, "icons": icons},
                             message="the shell did not answer within the deadline"))
            return
        pixels = _shell_icon(key, size, problems)
        if pixels is not None:
            icons[key] = pixels
    outbox.put(Reply(request.id, Status.OK, payload={"size": size, "icons": icons},
                     message="" if icons else (problems[0] if problems else
                                               "the shell had no icon for any of these")))


def _file_icons(request: Request, outbox: Any) -> None:
    """The icons a few files carry inside themselves.

    `_icon` above answers from the extension and never opens anything, which
    is what makes it safe to ask for while a share is being listed. The cost
    of that is the row a person actually recognises: an executable, a
    shortcut, an icon file. Their picture is in the file, so it has to be
    read, and this is the request that reads it.

    What keeps that affordable is not this function -- it is the caller asking
    only about the rows on screen, and only about the kinds in
    `SELF_ICON_KINDS`. What this function adds is the last two bounds:

      * **the deadline is checked between files**, so a share that goes quiet
        costs the pictures it had not reached and nothing else;
      * **the answer is a picture per distinct picture**, keyed on a digest of
        the pixels, so a Start-menu folder of forty shortcuts to the same
        program comes back as one image rather than forty.
    """
    names = [str(name) for name in (request.args.get("names") or [])]
    size = 32 if int(request.args.get("size", 16) or 16) > 16 else 16
    empty = {"size": size, "rows": {}, "images": {}}
    if not names:
        outbox.put(Reply(request.id, Status.OK, payload=empty))
        return
    if win32shell is None or win32gui is None or not gdi.available() or shellcon is None:
        outbox.put(Reply(request.id, Status.ERROR, payload=empty,
                         message="file icons need pywin32 on Windows"))
        return

    _ensure_com()
    deadline = time.monotonic() + request.timeout
    rows: dict[str, str] = {}
    images: dict[str, bytes] = {}
    problems: list[str] = []

    for name in names:
        if time.monotonic() > deadline:
            outbox.put(Reply(request.id, Status.TIMEOUT,
                             payload={"size": size, "rows": rows, "images": images},
                             message="the shell did not answer within the deadline"))
            return
        # Both guards, and both matter. The kind is checked here as well as in
        # the caller because a bound only one end enforces is a bound a later
        # caller can lose; the separators because a name here comes from a
        # listing and is joined onto the folder, so anything path-shaped is
        # refused rather than followed.
        if any(ch in name for ch in _SEPARATORS) or not own_icon_kind(name):
            continue
        pixels = _path_icon(paths.join(request.path, name), size, problems)
        if pixels is None:
            continue
        key = hashlib.sha1(pixels).hexdigest()[:16]
        rows[name] = key
        images.setdefault(key, pixels)
    outbox.put(Reply(request.id, Status.OK,
                     payload={"size": size, "rows": rows, "images": images},
                     message=problems[0] if problems and not images else ""))


def _path_icon(path: str, size: int, problems: list[str]) -> bytes | None:
    """One file's own icon, as premultiplied BGRA.

    `SHGetFileInfo` again, and the difference from `_shell_icon` is the one
    flag that is not there: without `SHGFI_USEFILEATTRIBUTES` the shell opens
    the path and reads what is inside it. That is the whole point here and the
    reason this request goes to the volume the file is on rather than to the
    local worker.

    A shortcut is why the shell is asked at all rather than the icon being
    pulled out with `ExtractIconEx`: a `.lnk` holds a target and possibly an
    icon location, resolving it is the shell's job, and doing it here would
    mean reimplementing that badly for the one case it matters.
    """
    flags = shellcon.SHGFI_ICON
    flags |= shellcon.SHGFI_LARGEICON if size > 16 else shellcon.SHGFI_SMALLICON
    try:
        answer = win32shell.SHGetFileInfo(path, 0, flags)
    except Exception as exc:  # noqa: BLE001 - a file that has just gone is not an error
        problems.append(f"{path}: {_describe(exc)}")
        return None
    handle = _icon_handle(answer)
    if not handle:
        return None
    try:
        return _icon_pixels(handle, size, problems)
    finally:
        try:
            win32gui.DestroyIcon(handle)
        except Exception:  # noqa: BLE001 - already gone is the outcome wanted
            pass


def _preview(request: Request, outbox: Any) -> None:
    """What one file looks like, at the size the caller asked for.

    Thin on purpose. Every decision about what a file is and which decoder gets
    it lives in `app/io/decode.py`, because the viewer, the preview pane and the
    grid all have to agree about it and two of them come through
    `_thumbnails` below. What this function adds is the three things that are
    about being a worker rather than about decoding:

      * the deadline, turned from a duration into a moment so every rung of the
        ladder can check the same one;
      * the size refusal, which is a policy about somebody's bandwidth rather
        than about decoding -- a 400 MB video is not read to make a picture,
        and the reply says so in a sentence rather than coming back empty;
      * the envelope, so a file that cannot be opened is a `Preview` with a
        note on it and not an exception the caller has to catch.

    The reply status is OK even for a preview that came to nothing, and that is
    deliberate: "this file has no preview" is an answer, not a failure, and a
    caller that had to tell the two apart would need the same branch twice.
    Only a file that could not be reached at all is an error.
    """
    box = max(0, int(request.args.get("box") or 0))
    text_bytes = int(request.args.get("text_bytes", PREVIEW_TEXT_BYTES))
    allow_shell = bool(request.args.get("shell", True))
    page = max(0, int(request.args.get("page") or 0))
    deadline = time.monotonic() + request.timeout

    try:
        size = os.path.getsize(paths.api(request.path))
    except OSError as exc:
        outbox.put(_failure(request, exc))
        return
    if size > decode.MAX_DECODE_BYTES:
        outbox.put(Reply(request.id, Status.OK, payload=Preview(
            form=PreviewForm.NONE, size=size,
            note=f"{size / (1024 * 1024):,.0f} MB is too large to read for a "
                 f"preview")))
        return

    answer = decode.preview(request.path, box=box, deadline=deadline,
                            text_bytes=text_bytes, allow_shell=allow_shell,
                            page=page, logix=bool(request.args.get("logix")),
                            details=bool(request.args.get("details")))
    outbox.put(Reply(request.id, Status.OK, payload=answer))


def _logix(request: Request, outbox: Any) -> None:
    """0.55: the F3 browser's questions about one Logix export.

    The export is loaded whole the first time and kept (`logix.load`), so the
    deadline matters on that first request and hardly at all after it.
    """
    from app.io import logix

    deadline = time.monotonic() + request.timeout
    what = str(request.args.get("what") or "outline")
    try:
        project = logix.load(request.path, deadline)
    except TimeoutError as exc:
        outbox.put(Reply(request.id, Status.TIMEOUT, message=str(exc)))
        return
    except logix.NotAnExport as exc:
        outbox.put(Reply(request.id, Status.ERROR, message=str(exc)))
        return
    except OSError as exc:
        outbox.put(_failure(request, exc))
        return
    if what == "routine":
        payload = project.routine(str(request.args.get("program") or ""),
                                  str(request.args.get("routine") or ""))
    elif what == "search":
        payload = project.search(str(request.args.get("text") or ""))
    else:
        payload = project.outline()
    outbox.put(Reply(request.id, Status.OK, payload=payload))


def _thumbnails(request: Request, outbox: Any) -> None:
    """Small pictures for a screenful of the grid, in one reply.

    `_file_icons` above with a decoder behind it instead of the shell's icon
    call, and every bound it has for the same reasons: the kind is checked here
    as well as in the caller, because a bound only one end enforces is a bound a
    later caller can lose; anything path-shaped in a name is refused rather than
    followed; the deadline is checked between files, so a share that goes quiet
    costs the cells it had not reached and nothing else; and the pictures are
    keyed on a digest, so a folder holding forty copies of one drawing is one
    image rather than forty.

    A name that produced nothing is simply absent from `rows`, which the caller
    reads as "draw the icon for its kind" -- the thing it was drawing before
    this request existed.
    """
    names = [str(name) for name in (request.args.get("names") or [])]
    size = max(16, int(request.args.get("size") or 128))
    allow_shell = bool(request.args.get("shell", True))
    empty = {"size": size, "rows": {}, "images": {}}
    if not names:
        outbox.put(Reply(request.id, Status.OK, payload=empty))
        return

    deadline = time.monotonic() + request.timeout
    rows: dict[str, str] = {}
    images: dict[str, bytes] = {}

    for name in names:
        if time.monotonic() > deadline:
            outbox.put(Reply(request.id, Status.TIMEOUT,
                             payload={"size": size, "rows": rows,
                                      "images": images},
                             message="the decoder did not reach every file "
                                     "within the deadline"))
            return
        if any(ch in name for ch in _SEPARATORS):
            continue
        if preview_family(name) not in PICTURE_FAMILIES:
            # The caller's bound, restated. Text is not a thumbnail: ninety
            # cells of grey lines at 128 pixels are ninety identical squares,
            # and the icon for the kind says more in less space.
            continue
        try:
            picture = decode.thumbnail(paths.join(request.path, name), size,
                                       deadline=deadline,
                                       allow_shell=allow_shell)
        except Exception:  # noqa: BLE001 - one unreadable file is not a failed request
            continue
        if not picture:
            continue
        key = hashlib.sha1(picture).hexdigest()[:16]
        rows[name] = key
        images.setdefault(key, picture)
    outbox.put(Reply(request.id, Status.OK,
                     payload={"size": size, "rows": rows, "images": images}))


#: `SHGFI_OVERLAYINDEX` and the image list flags that go with it. Not in
#: `shellcon`, which stops short of the overlay flags, so they are written out
#: here with their values from `shellapi.h` and `commctrl.h`.
SHGFI_OVERLAYINDEX = 0x00000040
ILD_TRANSPARENT = 0x00000001

#: An overlay index lives in the top byte of the system icon index, and the
#: image list wants it back in the second byte. Both shifts are the API's,
#: not a convention of this file.
_OVERLAY_SHIFT = 24
_OVERLAY_MASK = 0x0F
_INDEX_MASK = 0x00FFFFFF
_TO_OVERLAY_MASK = 8


def _overlays(request: Request, outbox: Any) -> None:
    """Which of these files carry a badge, and what the badge looks like.

    This is the one icon request that goes near a path, and everything about
    its shape is an attempt to keep that affordable. An overlay is a fact
    about the file rather than about its type -- whether this folder is
    shared, whether this file is in OneDrive, what source control thinks of
    it -- so the handler has to be asked about the file by name, and there is
    no version of this that answers from the extension alone.

    What keeps it bounded:

      * the caller asks about the rows on screen, not the folder;
      * the answer is a picture per *kind of badge on a kind of file* rather
        than per file, keyed on the system icon index and the overlay index,
        so a working copy of 400 modified `.cs` files is one image;
      * the deadline is checked between files, so a share that goes quiet
        costs the badges and nothing else.

    A file with no overlay is left out of the answer rather than carrying a
    null. The caller draws its normal icon for those, which is what it was
    already drawing while this was in flight.
    """
    names = [str(name) for name in (request.args.get("names") or [])]
    size = 32 if int(request.args.get("size", 16) or 16) > 16 else 16
    empty = {"size": size, "rows": {}, "images": {}}
    if not names:
        outbox.put(Reply(request.id, Status.OK, payload=empty))
        return
    if win32shell is None or win32gui is None or shellcon is None:
        outbox.put(Reply(request.id, Status.ERROR, payload=empty,
                         message="icon overlays need pywin32 on Windows"))
        return

    _ensure_com()
    deadline = time.monotonic() + request.timeout
    flags = (shellcon.SHGFI_SYSICONINDEX | SHGFI_OVERLAYINDEX
             | (shellcon.SHGFI_LARGEICON if size > 16 else shellcon.SHGFI_SMALLICON))
    rows: dict[str, str] = {}
    wanted: dict[str, tuple[int, int]] = {}
    image_list = 0

    for name in names:
        if time.monotonic() > deadline:
            outbox.put(Reply(request.id, Status.TIMEOUT,
                             payload={"size": size, "rows": rows, "images": {}},
                             message="the shell did not answer within the deadline"))
            return
        try:
            answer = win32shell.SHGetFileInfo(paths.join(request.path, name), 0, flags)
        except Exception:  # noqa: BLE001 - a file that has just gone is not an error
            continue
        handle, index = _overlay_answer(answer)
        overlay = (index >> _OVERLAY_SHIFT) & _OVERLAY_MASK
        if not overlay:
            continue
        image_list = image_list or handle
        key = f"{index & _INDEX_MASK}:{overlay}"
        rows[name] = key
        wanted.setdefault(key, (index & _INDEX_MASK, overlay))

    images: dict[str, bytes] = {}
    problems: list[str] = []
    for key, (index, overlay) in wanted.items():
        if time.monotonic() > deadline:
            break
        pixels = _overlay_image(image_list, index, overlay, size, problems)
        if pixels is not None:
            images[key] = pixels
    outbox.put(Reply(request.id, Status.OK,
                     payload={"size": size, "rows": rows, "images": images},
                     message=problems[0] if problems and not images else ""))


def _overlay_answer(answer: Any) -> tuple[int, int]:
    """The system image list and the icon index out of what pywin32 returned.

    Asked for with `SHGFI_SYSICONINDEX`, the call's own return value is the
    handle of the shell's image list and the index is in the info structure.
    Read defensively for the same reason `_icon_handle` is: guessing the shape
    wrong here does not draw the wrong picture, it draws nothing, quietly.
    """
    handle = index = 0
    if isinstance(answer, (tuple, list)) and answer:
        if isinstance(answer[0], int):
            handle = int(answer[0])
        for part in answer:
            if isinstance(part, (tuple, list)) and len(part) > 1:
                index = int(part[1] or 0)
                break
    return handle, index


def _overlay_image(image_list: int, index: int, overlay: int, size: int,
                   problems: list[str]) -> bytes | None:
    """The badge drawn onto its file's icon, as one picture.

    Composited by the shell rather than by this application: the image list
    draws the icon and its overlay together when asked, and where an overlay
    sits on an icon is the shell's business. Drawing them separately would
    mean deciding that here, and getting it slightly wrong on every row.
    """
    if not image_list:
        return None
    try:
        handle = win32gui.ImageList_GetIcon(
            image_list, index, ILD_TRANSPARENT | (overlay << _TO_OVERLAY_MASK))
    except Exception as exc:  # noqa: BLE001
        problems.append(f"the image list refused an overlay: {_describe(exc)}")
        return None
    if not handle:
        return None
    try:
        return _icon_pixels(handle, size, problems)
    finally:
        try:
            win32gui.DestroyIcon(handle)
        except Exception:  # noqa: BLE001
            pass


def _shell_icon(key: str, size: int, problems: list[str] | None = None) -> bytes | None:
    """One icon, by kind, as premultiplied BGRA.

    A key is an extension with its dot, or one of the two names for the kinds
    that are not extensions. Anything else is refused rather than passed
    through to the shell.

    `SHGetFileInfo` comes from `win32com.shell.shell` and not from `win32gui`,
    which has most of the rest of this. Worth stating because getting it wrong
    is not a loud failure: the attribute is simply absent, the call raises, and
    every key comes back empty -- which is exactly what an unusual folder full
    of unregistered extensions would also look like. That is what `problems`
    is for.
    """
    if not key or any(ch in key for ch in _SEPARATORS):
        return None
    if key == ICON_FOLDER:
        name, attributes = "folder", win32con.FILE_ATTRIBUTE_DIRECTORY
    elif key == ICON_FILE:
        name, attributes = "file", win32con.FILE_ATTRIBUTE_NORMAL
    elif key.startswith("."):
        name, attributes = "file" + key, win32con.FILE_ATTRIBUTE_NORMAL
    else:
        return None

    flags = shellcon.SHGFI_ICON | shellcon.SHGFI_USEFILEATTRIBUTES
    flags |= shellcon.SHGFI_LARGEICON if size > 16 else shellcon.SHGFI_SMALLICON
    try:
        answer = win32shell.SHGetFileInfo(name, attributes, flags)
    except Exception as exc:  # noqa: BLE001 - a missing association is not an error
        if problems is not None:
            problems.append(f"{key}: {_describe(exc)}")
        return None
    handle = _icon_handle(answer)
    if not handle:
        if problems is not None:
            problems.append(f"{key}: the shell returned no icon handle")
        return None
    try:
        pixels = _icon_pixels(handle, size, problems)
    finally:
        try:
            win32gui.DestroyIcon(handle)
        except Exception:  # noqa: BLE001 - already gone is the outcome wanted
            pass
    return pixels


def _icon_handle(answer: Any) -> int:
    """The HICON out of whatever shape pywin32 handed back.

    Documented as a two-tuple of the API's own result and an SHFILEINFO, and
    the SHFILEINFO starts with the handle -- so the usual shape is
    `(result, (hIcon, ...))`. The others are read too rather than asserted
    against, because the cost of guessing wrong is not a wrong picture: it is
    an icon handle leaked per row, and GDI runs out quietly.
    """
    if isinstance(answer, int):
        return answer
    if isinstance(answer, (tuple, list)) and answer:
        for part in answer:
            if isinstance(part, (tuple, list)) and part:
                return int(part[0] or 0)
        handle = getattr(answer[-1], "hIcon", None)
        if handle is not None:
            return int(handle or 0)
        if len(answer) == 1 and isinstance(answer[0], int):
            return int(answer[0])
    return int(getattr(answer, "hIcon", 0) or 0)


#: The two backgrounds an icon is composited against to recover its alpha.
_ON_BLACK = 0x000000
_ON_WHITE = 0xFFFFFF


def _icon_pixels(hicon: int, size: int, problems: list[str] | None = None) -> bytes | None:
    """An icon as premultiplied BGRA, drawn twice to work out its alpha.

    `DrawIconEx` composites correctly onto whatever is already there, both for
    a modern 32-bit icon and for a legacy one carrying only a mask. What it
    leaves in the fourth byte afterwards is not dependable: a device bitmap
    has no alpha channel to speak of, and reading one back gives zeroes for
    icons that are plainly visible on screen. Deriving the alpha from a mask
    means asking for the mask and handling both icon formats; drawing twice
    handles both without knowing which one this is.

    So the same icon is drawn once on black and once on white. A pixel that
    came out the same on both is opaque, one that differs by the full range
    was never painted, and everything between is the partial coverage at the
    edges. The black pass is by definition the colour already multiplied by
    that alpha, which is the form Qt wants to be handed.
    """
    expected = size * size * 4
    on_black = _draw_icon(hicon, size, _ON_BLACK, problems)
    on_white = _draw_icon(hicon, size, _ON_WHITE, problems)
    if on_black is None or on_white is None:
        return None
    if len(on_black) != expected or len(on_white) != expected:
        # Not the 32-bit surface this assumes. Better nothing than a picture
        # made of the wrong bytes, and said out loud rather than guessed at.
        if problems is not None:
            problems.append(f"a {size}x{size} icon came back as {len(on_black)} "
                            f"bytes rather than {expected}; the desktop may not "
                            f"be 32-bit")
        return None

    pixels = bytearray(on_black)
    for index in range(0, expected, 4):
        # Any channel answers the question and red is as good as the others:
        # the difference between the two passes is exactly what the icon did
        # not cover.
        alpha = 255 - (on_white[index + 2] - on_black[index + 2])
        pixels[index + 3] = 0 if alpha < 0 else (255 if alpha > 255 else alpha)
    return bytes(pixels)


def _draw_icon(hicon: int, size: int, fill: int,
               problems: list[str] | None = None) -> bytes | None:
    """Draw one icon onto a solid background and read the pixels back.

    Every handle taken is given back in the same call -- a worker that leaks
    one GDI object per icon stops being able to draw anything after a few
    thousand, and presents as a window gone blank. 0.39: the drawing itself
    is `io/gdi.py`, plain ctypes, rather than pywin32's MFC wrapper.
    """
    return gdi.draw_icon(hicon, size, fill, problems)


# --------------------------------------------------------------------------
# The ops that change something. Every one of them reports what it did rather
# than only whether it worked, because a caller that has to re-list to find out
# is a caller that will sometimes not bother.
# --------------------------------------------------------------------------


def _mkdir(request: Request, outbox: Any) -> None:
    """One folder, not a tree.

    `os.mkdir` rather than `makedirs`: a typo in a name should fail, not
    quietly build the two folders it implies.
    """
    try:
        os.mkdir(paths.api(request.path))
    except OSError as exc:
        outbox.put(_failure(request, exc))
        return
    outbox.put(Reply(request.id, Status.OK, payload={"path": request.path}))


def _rename(request: Request, outbox: Any) -> None:
    """Rename within the folder, refusing to overwrite anything.

    `os.rename` on Windows already fails when the target exists, which is the
    behaviour wanted -- but only for a different name. A rename that differs
    only in case is the same file to Windows and must still be allowed, since
    fixing the case of a name is a thing people do.
    """
    name = str(request.args.get("name", ""))
    if not name or any(ch in name for ch in '\\/:*?"<>|'):
        outbox.put(Reply(request.id, Status.ERROR,
                         message=f"{name!r} is not a usable file name"))
        return
    target = os.path.join(os.path.dirname(request.path), name)
    if (os.path.normcase(target) != os.path.normcase(request.path)
            and os.path.exists(paths.api(target))):
        outbox.put(Reply(request.id, Status.ERROR,
                         message=f"{name} already exists in this folder"))
        return
    try:
        os.rename(paths.api(request.path), paths.api(target))
    except OSError as exc:
        outbox.put(_failure(request, exc))
        return
    outbox.put(Reply(request.id, Status.OK, payload={"path": target, "name": name}))


def _rename_many(request: Request, outbox: Any) -> None:
    """0.41: a planned series of renames in one folder, all or nothing.

    Every name is checked before anything moves -- a bare name, and a usable
    one -- so a bad plan is refused whole rather than half run. Then each step
    is one `os.rename`, which on Windows refuses to overwrite; a target that
    exists is refused here first all the same, for the reason `_rename` gives,
    with the same allowance for a change of case only. On a failure the steps
    already done are reversed, newest first, and the reply says whether that
    worked, so a person is never left guessing which files have which names.
    """
    folder = request.path
    raw = request.args.get("steps") or []
    steps: list[tuple[str, str]] = []
    for pair in raw:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            outbox.put(Reply(request.id, Status.ERROR, message="a malformed rename plan"))
            return
        old, new = str(pair[0]), str(pair[1])
        if not paths.is_bare_name(old) or not paths.is_bare_name(new) \
                or any(ch in new for ch in '\\/:*?"<>|'):
            outbox.put(Reply(request.id, Status.ERROR,
                             message=f"{new!r} is not a usable file name"))
            return
        steps.append((old, new))
    if not steps:
        outbox.put(Reply(request.id, Status.OK, payload={"done": 0, "undone": True}))
        return

    done: list[tuple[str, str]] = []
    problem = ""
    for old, new in steps:
        source = os.path.join(folder, old)
        target = os.path.join(folder, new)
        if (os.path.normcase(source) != os.path.normcase(target)
                and os.path.exists(paths.api(target))):
            problem = f"{new} already exists in this folder"
            break
        try:
            os.rename(paths.api(source), paths.api(target))
        except OSError as exc:
            problem = f"{old}: {_describe(exc)}"
            break
        done.append((old, new))
    if not problem:
        outbox.put(Reply(request.id, Status.OK,
                         payload={"done": len(done), "undone": False}))
        return

    undone = True
    for old, new in reversed(done):
        try:
            os.rename(paths.api(os.path.join(folder, new)),
                      paths.api(os.path.join(folder, old)))
        except OSError:
            undone = False
    outbox.put(Reply(request.id, Status.ERROR, message=problem,
                     payload={"done": len(done), "undone": undone}))


def _delete(request: Request, outbox: Any) -> None:
    """Delete through the shell, so it lands in the Recycle Bin.

    The shell rather than `os.remove` and `shutil.rmtree`, and the difference
    is the whole point: the Recycle Bin is the undo for the one operation in
    this application that has no other undo. It also gets the cases that are
    tedious to get right by hand -- a read-only attribute, a long path, a
    junction that must not be followed into.

    Without pywin32 a recycle is **refused** rather than performed
    permanently. Quietly turning "delete" into "delete forever" because a
    library is missing is the kind of helpfulness that loses somebody's work.
    A permanent delete the user actually asked for still works, because that
    is what they asked for.
    """
    names = [str(name) for name in (request.args.get("names") or [])]
    permanent = bool(request.args.get("permanent", False))
    if not names:
        outbox.put(Reply(request.id, Status.ERROR, message="nothing to delete"))
        return
    # Checked here rather than trusted from the caller, because this handler is
    # also what the elevated process runs and its request comes from a file on
    # disk. `paths.is_bare_name` explains what a name that is not a name does
    # to the join below.
    stray = paths.bare_names(names)
    if stray:
        outbox.put(Reply(request.id, Status.ERROR,
                         message=f"{stray[0]!r} is not a name in this folder"))
        return
    targets = [os.path.join(request.path, name) for name in names]

    if win32shell is not None:
        try:
            deleted, aborted, problem, _code = shell_delete(targets,
                                                            permanent=permanent)
        except Exception as exc:  # noqa: BLE001 - pywintypes.error is not an OSError
            outbox.put(Reply(request.id, _shell_status(exc), message=_describe(exc)))
            return
        if problem:
            outbox.put(Reply(request.id, Status.ERROR, message=problem))
            return
        outbox.put(Reply(request.id, Status.OK, payload={
            "deleted": deleted, "permanent": permanent, "aborted": aborted,
        }))
        return

    if not permanent:
        outbox.put(Reply(request.id, Status.ERROR, message=RECYCLE_NEEDS_PYWIN32))
        return

    removed = 0
    for target in targets:
        try:
            if (os.path.isdir(paths.api(target))
                    and not os.path.islink(paths.api(target))):
                shutil.rmtree(paths.api(target))
            else:
                os.remove(paths.api(target))
        except OSError as exc:
            outbox.put(Reply(request.id, _status_for(exc), payload={"deleted": removed},
                             message=f"{os.path.basename(target)}: {_describe(exc)}"))
            return
        removed += 1
    outbox.put(Reply(request.id, Status.OK, payload={
        "deleted": removed, "permanent": True, "aborted": False,
    }))


#: Said in one place because two callers say it: the worker's own handler and
#: the queue's recycle job. Turning a recycle into a permanent delete because a
#: library is missing is the kind of helpfulness that loses somebody's work, so
#: neither of them does it.
RECYCLE_NEEDS_PYWIN32 = (
    "the Recycle Bin needs pywin32, which is not importable here. "
    "Nothing was deleted; a permanent delete is still available and "
    "says so before it runs."
)


def shell_delete(targets: list[str], *, permanent: bool = False):
    """One `SHFileOperation` for the whole list.

    Returns (deleted, aborted, problem, code).

    Full paths rather than a folder and names, because the queue's jobs carry
    paths and the worker's requests carry names, and the thing they have in
    common is the paths. One call for the list rather than one per item, which
    is not an optimisation: the shell treats one call as one operation, and
    that is what makes a recycle of forty files a single undo in Explorer.
    """
    _ensure_com()
    flags = (shellcon.FOF_NOCONFIRMATION | shellcon.FOF_NOERRORUI
             | shellcon.FOF_SILENT | shellcon.FOF_NOCONFIRMMKDIR)
    if not permanent:
        flags |= shellcon.FOF_ALLOWUNDO
    result, aborted = _shell_delete(targets, flags)
    if result:
        return 0, bool(aborted), f"the shell refused the delete (code {result})", int(result)
    return len(targets), bool(aborted), "", 0


def recycle(targets: list[str]):
    """To the Recycle Bin. Returns (deleted, problem, code), for the queue's job.

    The queue calls this rather than carrying its own copy, so that the
    destructive path the elevated retry runs and the one an ordinary delete
    runs are the same lines of code. The code comes back with the message
    because the queue has to tell a refusal from a failure: only the first is
    worth offering to run as administrator.
    """
    if win32shell is None:
        return 0, RECYCLE_NEEDS_PYWIN32, 0
    deleted, _aborted, problem, code = shell_delete(targets, permanent=False)
    return deleted, problem, code


def _shell_delete(targets: list[str], flags: int):
    """`SHFileOperation`, whichever spelling of the source list pywin32 wants.

    The source is a double-null-terminated list of paths in the API, and
    pywin32 has accepted both a sequence and a joined string across versions.
    Trying both here beats finding out on somebody's machine which one this
    install wanted.
    """
    operation = (0, shellcon.FO_DELETE, tuple(targets), None, flags, None, None)
    try:
        return win32shell.SHFileOperation(operation)
    except TypeError:
        joined = "\0".join(targets) + "\0\0"
        return win32shell.SHFileOperation(
            (0, shellcon.FO_DELETE, joined, None, flags, None, None)
        )


def _elevate(request: Request, outbox: Any) -> None:
    """Run one refused operation again, as administrator.

    In a worker because it is a shell call and because it blocks: the consent
    prompt is a person reading a dialog, and the wait for it is exactly the
    kind of wait the UI thread never does. The deadline is the operation's own
    plus a grace for the prompt, and a worker killed while waiting leaves the
    elevated process to finish on its own -- it is not a child of this one, so
    nothing this application does can interrupt a delete that is already
    running with administrator rights. That is the right way round.

    Nothing is elevated that `elevate.ACTIONS` does not name, and the check is
    made here as well as in the elevated process. One of those two is
    redundant and neither is the one to leave out.
    """
    plan = request.args.get("plan")
    if not isinstance(plan, dict) or str(plan.get("action") or "") not in elevate.ACTIONS:
        outbox.put(Reply(request.id, Status.ERROR,
                         message="that operation cannot be run as administrator"))
        return
    if win32shell is None or win32event is None or win32process is None:
        outbox.put(Reply(request.id, Status.ERROR,
                         message="running as administrator needs pywin32 on Windows"))
        return

    _ensure_com()
    plan_path = elevate.write_plan(plan, request.timeout)
    executable, prefix, directory = elevate.command()
    try:
        started = win32shell.ShellExecuteEx(
            fMask=shellcon.SEE_MASK_NOCLOSEPROCESS,
            lpVerb="runas",
            lpFile=executable,
            lpParameters=f'{prefix}{elevate.FLAG} "{plan_path}"',
            lpDirectory=directory,
            nShow=win32con.SW_HIDE,
        )
    except Exception as exc:  # noqa: BLE001 - the prompt was refused, or worse
        elevate.clean_up(plan_path)
        status = _shell_status(exc)
        message = ("the request to run as administrator was refused"
                   if status is Status.DENIED else _describe(exc))
        outbox.put(Reply(request.id, status, message=message))
        return

    process = started.get("hProcess") if isinstance(started, dict) else None
    if not process:
        elevate.clean_up(plan_path)
        outbox.put(Reply(request.id, Status.ERROR,
                         message="the elevated process did not start"))
        return

    limit = int((request.timeout + elevate.CONSENT_GRACE) * 1000)
    try:
        waited = win32event.WaitForSingleObject(process, limit)
        if waited != win32event.WAIT_OBJECT_0:
            outbox.put(Reply(request.id, Status.TIMEOUT,
                             message="the elevated operation did not finish in time; "
                                     "it may still be running"))
            return
        code = win32process.GetExitCodeProcess(process)
    except Exception as exc:  # noqa: BLE001
        outbox.put(Reply(request.id, Status.ERROR, message=_describe(exc)))
        return
    finally:
        result = elevate.read_result(plan_path)
        elevate.clean_up(plan_path)
        try:
            win32api_close(process)
        except Exception:  # noqa: BLE001
            pass

    status = _status_named(result.get("status"), code)
    outbox.put(Reply(request.id, status, payload=result.get("payload"),
                     message=str(result.get("message") or
                                 ("" if status is Status.OK else
                                  f"the elevated operation exited with {code}"))))


def win32api_close(handle: Any) -> None:
    """Close a handle from `ShellExecuteEx`. Named rather than inlined because
    forgetting it leaks a process handle per elevation, and a leak that only
    happens when somebody is deleting from Program Files is a leak nobody
    finds.
    """
    import win32api

    win32api.CloseHandle(handle)


def _status_named(name: Any, code: int) -> Status:
    """The status the elevated process reported, or one derived from its exit code."""
    try:
        return Status(str(name))
    except ValueError:
        return Status.OK if code == 0 else Status.ERROR


def _resolve(request: Request, outbox: Any) -> None:
    """Resolution in the worker, so the caller's answer reflects the session
    table as the process that will do the work sees it.
    """
    outbox.put(Reply(request.id, Status.OK, payload={
        "normalized": paths.normalize(request.path),
        "resolved": paths.resolve(request.path),
        "volume_key": paths.volume_key(request.path),
    }))


# --------------------------------------------------------------------------
# Plumbing.
# --------------------------------------------------------------------------


def _drain_control(control: Any, cancelled: set[int]) -> None:
    """Take everything waiting on the control queue without blocking.

    Cancellation arrives here rather than on the inbound queue because the
    inbound queue is only read between requests, and a cancel that has to wait
    for the request it cancels is not a cancel.
    """
    while True:
        try:
            message = control.get_nowait()
        except (queue.Empty, OSError):
            return
        if not message:
            continue
        kind, value = message
        if kind == "cancel":
            cancelled.add(value)


def _failure(request: Request, exc: OSError, *, seq: int = 0) -> Reply:
    return Reply(request.id, _status_for(exc), message=_describe(exc), seq=seq)


def _ensure_com() -> None:
    """Initialise COM for this process, once, before the shell is asked anything.

    An apartment that is already initialised, in either mode, is not a failure
    worth reporting: the call that matters is the one after this, and it will
    say for itself whether it worked.
    """
    global _com_ready
    if _com_ready or pythoncom is None:
        return
    try:
        pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
    except Exception:  # noqa: BLE001 - see the docstring
        pass
    _com_ready = True


def _shell_status(exc: BaseException) -> Status:
    """A shell failure in the same vocabulary as a filesystem one.

    `pywintypes.error` is not an `OSError` and carries its number in `args[0]`
    rather than in `winerror`, so it cannot go through `_status_for`. The
    distinction worth keeping is the same one: whether retrying is sensible.
    """
    number = getattr(exc, "winerror", None)
    if number is None and getattr(exc, "args", None):
        number = exc.args[0] if isinstance(exc.args[0], int) else None
    if number in _GONE_WINERRORS or number in (2, 3):
        return Status.GONE
    if number == 5:
        return Status.DENIED
    return Status.ERROR


def _status_for(exc: OSError) -> Status:
    if isinstance(exc, PermissionError):
        return Status.DENIED
    if isinstance(exc, FileNotFoundError):
        return Status.GONE
    winerror = getattr(exc, "winerror", None)
    if winerror in _GONE_WINERRORS:
        return Status.GONE
    return Status.ERROR


def _describe(exc: BaseException) -> str:
    winerror = getattr(exc, "winerror", None)
    detail = f" (winerror {winerror})" if winerror else ""
    # 0.37: a locked file says who has it. Asked only now, after the failure.
    return f"{type(exc).__name__}: {exc}{detail}{holders.describe(exc)}"


# --------------------------------------------------------------------------
# 0.41: archives. The reads that understand them, dispatched from `_handle`
# with the archive and the part inside it already split out.
# --------------------------------------------------------------------------

#: The largest member extracted to draw one cell of the thumbnail grid. The
#: preview pane and the viewer use `decode.MAX_DECODE_BYTES`, as for any file.
ARCHIVE_THUMB_BYTES = 32 * 1024 * 1024


def _archive_index(request: Request, outbox: Any, found: tuple[str, str],
                   deadline: float):
    """The archive's index, or None after replying with why there is none."""
    try:
        return archive.index_for(found[0], deadline)
    except archive.BadArchive as exc:
        outbox.put(Reply(request.id, Status.ERROR, message=str(exc)))
    except TimeoutError as exc:
        outbox.put(Reply(request.id, Status.TIMEOUT, message=str(exc)))
    except OSError as exc:
        outbox.put(_failure(request, exc))
    return None


def _archive_note(index) -> str:
    note = f"archive {index.kind}"
    if index.skipped:
        note += f" skipped={index.skipped}"
    return note


def _archive_list(request: Request, outbox: Any, control: Any, cancelled: set[int],
                  arc: str, inner: str) -> None:
    index = _archive_index(request, outbox, (arc, inner), time.monotonic() + request.timeout)
    if index is None:
        return
    rows = index.listing(inner)
    if rows is None:
        outbox.put(Reply(request.id, Status.GONE,
                         message=f"{inner} is not a folder in {os.path.basename(arc)}"))
        return
    seq = 0
    for start in range(0, len(rows), BATCH_SIZE):
        chunk = rows[start:start + BATCH_SIZE]
        if start + BATCH_SIZE < len(rows):
            outbox.put(Reply(request.id, Status.PARTIAL, payload=chunk, seq=seq))
            seq += 1
        else:
            outbox.put(Reply(request.id, Status.OK, payload=chunk, seq=seq,
                             message=_archive_note(index)))
            return
    outbox.put(Reply(request.id, Status.OK, payload=[], seq=seq,
                     message=_archive_note(index)))


def _archive_folders(request: Request, outbox: Any, control: Any, cancelled: set[int],
                     arc: str, inner: str) -> None:
    limit = max(1, int(request.args.get("limit", FOLDER_LIMIT)))
    index = _archive_index(request, outbox, (arc, inner), time.monotonic() + request.timeout)
    if index is None:
        return
    rows = index.listing(inner) or []
    names = sorted((row.name for row in rows if row.is_dir), key=str.lower)
    outbox.put(Reply(request.id, Status.OK, payload={
        "names": names[:limit], "more": len(names) > limit,
    }))


def _archive_size(request: Request, outbox: Any, control: Any, cancelled: set[int],
                  arc: str, inner: str) -> None:
    index = _archive_index(request, outbox, (arc, inner), time.monotonic() + request.timeout)
    if index is None:
        return
    total, files, folders = index.size_under(inner)
    outbox.put(Reply(request.id, Status.OK, payload={
        "bytes": total, "files": files, "folders": folders,
    }))


def _archive_walk(request: Request, outbox: Any, control: Any, cancelled: set[int],
                  arc: str, inner: str) -> None:
    """Flat view, and search, inside an archive: `_walk`'s contract, from the index."""
    limit = max(1, int(request.args.get("limit", 50_000)))
    with_folders = bool(request.args.get("folders"))
    index = _archive_index(request, outbox, (arc, inner), time.monotonic() + request.timeout)
    if index is None:
        return
    if index.listing(inner) is None:
        outbox.put(Reply(request.id, Status.GONE,
                         message=f"{inner} is not a folder in {os.path.basename(arc)}"))
        return
    prefix = inner.strip("\\")
    batch: list[Entry] = []
    seq = 0
    count = 0
    spec = search.spec_from(request.args.get("search"))
    if spec is not None and search.check(spec):
        outbox.put(Reply(request.id, Status.ERROR, message=search.check(spec)))
        return
    matcher = _walk_matcher(request)
    folder_results = with_folders or bool(spec is not None and spec.folders)
    for path, entry in index.files_under(inner):
        relative = path[len(prefix):].lstrip("\\") if prefix else path
        if entry.is_dir and not folder_results:
            continue
        if matcher is not None:
            member = index.member(path)
            opener = None if entry.is_dir or member is None else (
                lambda m=member: archive._open_member(arc, index.kind, m))  # noqa: SLF001
            if not matcher(relative, entry, opener):
                continue
        batch.append(replace(entry, name=relative))
        count += 1
        if count >= limit:
            outbox.put(Reply(request.id, Status.OK, payload=batch, seq=seq,
                             message="limit skipped=0"))
            return
        if len(batch) >= BATCH_SIZE:
            outbox.put(Reply(request.id, Status.PARTIAL, payload=batch, seq=seq))
            seq += 1
            batch = []
    outbox.put(Reply(request.id, Status.OK, payload=batch, seq=seq,
                     message="skipped=0"))


def _archive_temp(request: Request, outbox: Any, arc: str, inner: str,
                  limit: int | None) -> str | None:
    try:
        return archive.temp_copy(arc, inner, limit=limit)
    except ValueError as exc:
        outbox.put(Reply(request.id, Status.OK, payload=Preview(
            form=PreviewForm.NONE, note=str(exc))))
    except archive.BadArchive as exc:
        outbox.put(Reply(request.id, Status.ERROR, message=str(exc)))
    except OSError as exc:
        outbox.put(_failure(request, exc))
    return None


def _archive_preview(request: Request, outbox: Any, control: Any, cancelled: set[int],
                     arc: str, inner: str) -> None:
    copy = _archive_temp(request, outbox, arc, inner, decode.MAX_DECODE_BYTES)
    if copy is not None:
        _preview(replace(request, path=copy), outbox)


def _archive_open(request: Request, outbox: Any, control: Any, cancelled: set[int],
                  arc: str, inner: str) -> None:
    """Open a member in its program, from a read-only temp copy."""
    try:
        copy = archive.temp_copy(arc, inner)
    except (OSError, archive.BadArchive) as exc:
        outbox.put(Reply(request.id, Status.ERROR, message=_describe(exc)))
        return
    _open(replace(request, path=copy), outbox)


def _archive_thumbnails(request: Request, outbox: Any, control: Any, cancelled: set[int],
                        arc: str, inner: str) -> None:
    names = [str(name) for name in (request.args.get("names") or [])]
    size = max(16, int(request.args.get("size") or 128))
    deadline = time.monotonic() + request.timeout
    rows: dict[str, str] = {}
    images: dict[str, bytes] = {}
    for name in names:
        if time.monotonic() > deadline:
            break
        if any(ch in name for ch in _SEPARATORS):
            continue
        if preview_family(name) not in PICTURE_FAMILIES:
            continue
        member = f"{inner}\\{name}" if inner else name
        try:
            copy = archive.temp_copy(arc, member, limit=ARCHIVE_THUMB_BYTES)
            picture = decode.thumbnail(copy, size, deadline=deadline, allow_shell=False)
        except Exception:  # noqa: BLE001 - one unreadable member is one plain cell
            continue
        if not picture:
            continue
        key = hashlib.sha1(picture).hexdigest()[:16]
        rows[name] = key
        images.setdefault(key, picture)
    outbox.put(Reply(request.id, Status.OK,
                     payload={"size": size, "rows": rows, "images": images}))


def _archive_stat(request: Request, outbox: Any, control: Any, cancelled: set[int],
                  arc: str, inner: str) -> None:
    index = _archive_index(request, outbox, (arc, inner), time.monotonic() + request.timeout)
    if index is None:
        return
    if not inner:
        _stat(replace(request, path=arc), outbox)
        return
    entry = index.entry(inner)
    if entry is None:
        outbox.put(Reply(request.id, Status.GONE, message=f"{inner} is not in the archive"))
        return
    outbox.put(Reply(request.id, Status.OK, payload=entry))


def _archive_hash(request: Request, outbox: Any, control: Any, cancelled: set[int],
                  arc: str, inner: str) -> None:
    """Checksums of members, read through the archive."""
    index = _archive_index(request, outbox, (arc, inner), time.monotonic() + request.timeout)
    if index is None:
        return

    def opener(name: str):
        member = index.member(f"{inner}\\{name}" if inner else name)
        if member is None or member.is_dir:
            raise FileNotFoundError(f"{name} is not a file in the archive")
        return archive._open_member(arc, index.kind, member)  # noqa: SLF001

    _hash(request, outbox, control, cancelled, opener=opener)


_ARCHIVE_READS = {
    Op.HASH: _archive_hash,
    Op.LIST: _archive_list,
    Op.FOLDERS: _archive_folders,
    Op.DIR_SIZE: _archive_size,
    Op.WALK: _archive_walk,
    Op.PREVIEW: _archive_preview,
    Op.THUMBNAIL: _archive_thumbnails,
    Op.OPEN: _archive_open,
    Op.STAT: _archive_stat,
}


class _WalkCancelled(Exception):
    """Raised by a walk's heartbeat when its request has been cancelled."""


def _walk_matcher(request: Request):
    """0.42: the search filter for an archive walk, or None for everything.
    Contents are read through the archive; see `_archive_walk`."""
    spec = search.spec_from(request.args.get("search"))
    return search.matcher(spec) if spec is not None else None


def _duplicates(request: Request, outbox: Any, control: Any, cancelled: set[int]) -> None:
    """0.42: the files under a folder that have an identical twin somewhere
    under it, as a walk's rows -- `Op.WALK` with `args["duplicates"]`.

    Three passes, each cheaper to fail than the next. Every file is listed
    (the search's name, date and size filters apply; empty files and links are
    left out); only files that share a size with another go on; of those, the
    first 64 KB are hashed, and only files whose first 64 KB match are read
    whole. So a folder of a thousand drawings of different sizes costs one
    walk, and reading is spent only where there is a real chance of a match.

    Each confirmed group goes out as soon as it is known, largest first. The
    final message is `duplicates groups=N wasted=BYTES skipped=K`: the room
    the extra copies take is the number somebody running this wants.
    """
    limit = max(1, int(request.args.get("limit", 50_000)))
    spec = search.spec_from(request.args.get("search")) or search.Spec()
    seq = 0
    last_sent = time.monotonic()
    skipped = 0

    def send(status: Status, rows: list[Entry], message: str = "") -> None:
        nonlocal seq, last_sent
        outbox.put(Reply(request.id, status, payload=rows, seq=seq, message=message))
        seq += 1
        last_sent = time.monotonic()

    def beat() -> None:
        _drain_control(control, cancelled)
        if request.id in cancelled:
            raise _WalkCancelled
        if time.monotonic() - last_sent >= WALK_HEARTBEAT:
            send(Status.PARTIAL, [])

    by_size: dict[int, list[tuple[str, Entry]]] = {}
    count = 0
    stack: list[tuple[str, str]] = [(request.path, "")]
    first = True
    try:
        while stack:
            folder, relative = stack.pop()
            try:
                scanner = os.scandir(paths.api(folder))
            except OSError as exc:
                if first:
                    outbox.put(_failure(request, exc))
                    return
                skipped += 1
                continue
            first = False
            with scanner:
                for entry in scanner:
                    if count % CHECK_INTERVAL == 0:
                        beat()
                    row = _row(entry)
                    if row is None or row.is_link:
                        continue
                    name = entry.name if not relative else relative + "\\" + entry.name
                    if row.is_dir:
                        if not _is_junction(entry):
                            stack.append((os.path.join(folder, entry.name), name))
                        continue
                    if row.size == 0 or not search.cheap_matches(
                            replace(spec, text=""), entry.name, False, row.size, row.mtime):
                        continue
                    by_size.setdefault(row.size, []).append(
                        (os.path.join(folder, entry.name), replace(row, name=name)))
                    count += 1
                    if count >= limit:
                        stack.clear()
                        break

        groups = 0
        wasted = 0
        for size in sorted((s for s, rows in by_size.items() if len(rows) > 1), reverse=True):
            candidates = by_size[size]
            for twins in _same_content(candidates, beat):
                groups += 1
                wasted += size * (len(twins) - 1)
                send(Status.PARTIAL, [row for _path, row in twins])
        send(Status.OK, [], f"duplicates groups={groups} wasted={wasted} skipped={skipped}"
                            + (" limit" if count >= limit else ""))
    except _WalkCancelled:
        cancelled.discard(request.id)
        outbox.put(Reply(request.id, Status.CANCELLED, seq=seq))


def _digest(path: str, beat, *, head: int | None = None) -> str | None:
    hasher = hashlib.sha256()
    try:
        with paths.open_shared(path, "rb") as handle:
            if head is not None:
                hasher.update(handle.read(head))
            else:
                while True:
                    beat()
                    block = handle.read(1 << 20)
                    if not block:
                        break
                    hasher.update(block)
    except OSError:
        return None
    return hasher.hexdigest()


def _same_content(candidates: list[tuple[str, Entry]], beat) -> list[list[tuple[str, Entry]]]:
    """The groups of two or more among same-sized files whose bytes match."""
    by_head: dict[str, list[tuple[str, Entry]]] = {}
    for path, row in candidates:
        beat()
        key = _digest(path, beat, head=64 * 1024)
        if key is not None:
            by_head.setdefault(key, []).append((path, row))
    groups = []
    for rows in by_head.values():
        if len(rows) < 2:
            continue
        if rows[0][1].size <= 64 * 1024:
            groups.append(rows)          # the head was the whole file
            continue
        by_whole: dict[str, list[tuple[str, Entry]]] = {}
        for path, row in rows:
            key = _digest(path, beat)
            if key is not None:
                by_whole.setdefault(key, []).append((path, row))
        groups.extend(group for group in by_whole.values() if len(group) > 1)
    return groups


def _hash(request: Request, outbox: Any, control: Any, cancelled: set[int], *,
          opener=None) -> None:
    """0.43: checksums of named files in one folder. See `Op.HASH`.

    Read in 1 MB blocks with the walk's heartbeat between them, so a 4 GB
    image on a share neither trips the watchdog nor ignores a cancel. A file
    that cannot be read is reported by name and the rest go on.
    """
    algorithm = str(request.args.get("algorithm") or "sha256").lower()
    if algorithm not in HASH_ALGORITHMS:
        outbox.put(Reply(request.id, Status.ERROR, message=f"unknown checksum {algorithm}"))
        return
    names = [str(name) for name in (request.args.get("names") or [])]
    sums: dict[str, str] = {}
    failed: dict[str, str] = {}
    last_sent = time.monotonic()
    seq = 0

    def beat() -> None:
        nonlocal last_sent, seq
        _drain_control(control, cancelled)
        if request.id in cancelled:
            raise _WalkCancelled
        if time.monotonic() - last_sent >= WALK_HEARTBEAT:
            outbox.put(Reply(request.id, Status.PARTIAL, payload=None, seq=seq))
            seq += 1
            last_sent = time.monotonic()

    try:
        for name in names:
            if not paths.is_bare_name(name.replace("\\", "/").split("/")[-1]) or ".." in name:
                failed[name] = "not a name in this folder"
                continue
            hasher = hashlib.new(algorithm)
            try:
                stream = opener(name) if opener is not None else \
                    paths.open_shared(os.path.join(request.path, name), "rb")
                with stream:
                    while True:
                        beat()
                        block = stream.read(1 << 20)
                        if not block:
                            break
                        hasher.update(block)
            except OSError as exc:
                failed[name] = _describe(exc)
                continue
            sums[name] = hasher.hexdigest()
    except _WalkCancelled:
        cancelled.discard(request.id)
        outbox.put(Reply(request.id, Status.CANCELLED, seq=seq))
        return
    outbox.put(Reply(request.id, Status.OK, seq=seq,
                     payload={"algorithm": algorithm, "sums": sums, "failed": failed}))


#: The attribute bits `Op.ATTRIBUTES` may change. Everything else --
#: directory, compressed, encrypted, reparse point -- is the filesystem's.
SETTABLE_ATTRIBUTES = 0x1 | 0x2 | 0x4 | 0x20


def _attributes(request: Request, outbox: Any, control: Any, cancelled: set[int]) -> None:
    """0.43: attributes and dates for named items, and optionally everything
    inside named folders. See `Op.ATTRIBUTES`.

    One item failing -- locked, denied -- is reported by name and the rest go
    on; the reply says how many changed. A folder's own dates are set with
    backup semantics, which is what Windows needs to open a directory for
    writing its times.
    """
    names = [str(name) for name in (request.args.get("names") or [])]
    to_set = int(request.args.get("set") or 0) & SETTABLE_ATTRIBUTES
    to_clear = int(request.args.get("clear") or 0) & SETTABLE_ATTRIBUTES
    mtime = request.args.get("mtime")
    ctime = request.args.get("ctime")
    recursive = bool(request.args.get("recursive"))
    changed = 0
    failed: dict[str, str] = {}
    seen = 0

    def one(path: str, label: str) -> None:
        nonlocal changed
        try:
            # Read-only means nothing useful on a folder in Windows -- it is
            # how Explorer marks a customised one -- so folders keep theirs,
            # as Explorer's own "apply to subfolders" does.
            folder = os.path.isdir(paths.api(path))
            mask = ~0x1 if folder else ~0
            _set_attributes(path, to_set & mask, to_clear & mask)
            _set_times(path, mtime, ctime)
            changed += 1
        except OSError as exc:
            failed[label] = _describe(exc)

    for name in names:
        if not paths.is_bare_name(name.replace("\\", "/").split("/")[-1]) or ".." in name.split("\\"):
            failed[name] = "not a name in this folder"
            continue
        full = os.path.join(request.path, name)
        one(full, name)
        if recursive and os.path.isdir(paths.api(full)) and not os.path.islink(paths.api(full)):
            for folder, dirs, files in os.walk(paths.api(full)):
                for child in dirs + files:
                    seen += 1
                    if seen % CHECK_INTERVAL == 0:
                        _drain_control(control, cancelled)
                        if request.id in cancelled:
                            cancelled.discard(request.id)
                            outbox.put(Reply(request.id, Status.CANCELLED))
                            return
                    child_path = os.path.join(folder, child)
                    one(child_path, os.path.relpath(child_path, paths.api(request.path)))
    outbox.put(Reply(request.id, Status.OK if not failed or changed else Status.ERROR,
                     payload={"changed": changed, "failed": failed},
                     message=next(iter(failed.values()), "")))


def _set_attributes(path: str, to_set: int, to_clear: int) -> None:
    if not (to_set or to_clear):
        return
    target = paths.api(path)
    if win32file is not None:
        try:
            current = win32file.GetFileAttributes(target)
            wanted = (current | to_set) & ~to_clear
            # FILE_ATTRIBUTE_NORMAL is only valid alone.
            if wanted & ~0x80 == 0:
                wanted = 0x80
            else:
                wanted &= ~0x80
            if wanted != current:
                win32file.SetFileAttributes(target, wanted)
            return
        except Exception as exc:  # noqa: BLE001 - pywintypes.error is not an OSError
            raise OSError(getattr(exc, "winerror", 0), getattr(exc, "strerror", str(exc))) from exc
    # Off Windows only read-only means anything, as the write bits.
    import stat as stat_module

    mode = os.stat(target).st_mode
    if to_set & 0x1:
        os.chmod(target, mode & ~(stat_module.S_IWUSR | stat_module.S_IWGRP | stat_module.S_IWOTH))
    elif to_clear & 0x1:
        os.chmod(target, mode | stat_module.S_IWUSR)


def _set_times(path: str, mtime, ctime) -> None:
    if mtime is None and ctime is None:
        return
    target = paths.api(path)
    if win32file is not None:
        import pywintypes

        try:
            handle = win32file.CreateFile(
                target, 0x100,                      # FILE_WRITE_ATTRIBUTES
                win32file.FILE_SHARE_READ | win32file.FILE_SHARE_WRITE
                | win32file.FILE_SHARE_DELETE, None, win32file.OPEN_EXISTING,
                0x02000000, None)                   # FILE_FLAG_BACKUP_SEMANTICS
            try:
                created = pywintypes.Time(float(ctime)) if ctime is not None else None
                modified = pywintypes.Time(float(mtime)) if mtime is not None else None
                win32file.SetFileTime(handle, created, None, modified)
            finally:
                handle.Close()
            return
        except Exception as exc:  # noqa: BLE001
            raise OSError(getattr(exc, "winerror", 0), getattr(exc, "strerror", str(exc))) from exc
    if mtime is not None:
        stat = os.stat(target)
        os.utime(target, (stat.st_atime, float(mtime)))


#: Windows' "a required privilege is not held" -- what a symbolic link without
#: Developer Mode or elevation comes back with.
_NO_PRIVILEGE = 1314


def _link(request: Request, outbox: Any) -> None:
    """0.45: make a junction, symbolic link or hard link. See `Op.LINK`.

    The name is checked like every other name that lands in a folder, and a
    name already there is refused rather than replaced -- a link is not worth
    losing a file over.
    """
    name = str(request.args.get("name") or "")
    target = str(request.args.get("target") or "")
    kind = str(request.args.get("kind") or "")
    if not paths.is_bare_name(name) or any(ch in name for ch in '\\/:*?"<>|'):
        outbox.put(Reply(request.id, Status.ERROR, message=f"{name!r} is not a usable name"))
        return
    if not target:
        outbox.put(Reply(request.id, Status.ERROR, message="the link has nothing to point to"))
        return
    link = os.path.join(request.path, name)
    if os.path.lexists(paths.api(link)):
        outbox.put(Reply(request.id, Status.ERROR, message=f"{name} already exists here"))
        return
    try:
        if kind == "junction":
            import _winapi  # noqa: PLC0415 - Windows only, and only here

            if not os.path.isdir(paths.api(target)):
                raise OSError(f"a junction points at a folder, and {target} is not one")
            _winapi.CreateJunction(target, link)
        elif kind == "symbolic":
            os.symlink(target, link, target_is_directory=os.path.isdir(paths.api(target)))
        elif kind == "hard":
            if os.path.isdir(paths.api(target)):
                raise OSError("a hard link is to a file -- use a junction for a folder")
            os.link(paths.api(target), paths.api(link))
        else:
            raise OSError(f"unknown kind of link {kind!r}")
    except ImportError:
        outbox.put(Reply(request.id, Status.ERROR, message="junctions are made on Windows only"))
        return
    except OSError as exc:
        if getattr(exc, "winerror", None) == _NO_PRIVILEGE:
            outbox.put(Reply(request.id, Status.DENIED,
                             message="Windows allows symbolic links only in Developer "
                                     "Mode or as administrator -- a junction needs neither"))
            return
        outbox.put(_failure(request, exc))
        return
    outbox.put(Reply(request.id, Status.OK, payload={"path": link}))


def _link_target(request: Request, outbox: Any) -> None:
    """0.45: where a link or junction points, read from the link itself.

    0.62: a `.lnk` shortcut is answered too, from the shortcut file rather
    than from the filesystem, and `args["check"]` adds `is_dir` -- whether the
    target is a folder -- so that double-clicking a link to a folder can go
    into it here instead of handing it to the shell, whose answer for a folder
    is to open Explorer. The check is one stat of the target, made here in the
    worker because a link's target is often on a share.
    """
    if request.path.lower().endswith(".lnk"):
        try:
            target = _shortcut_target(request.path)
        except Exception as exc:  # noqa: BLE001 - pywintypes.error is not an OSError
            outbox.put(Reply(request.id, _shell_status(exc), message=_describe(exc)))
            return
        if not target:
            outbox.put(Reply(request.id, Status.ERROR,
                             message="the shortcut does not point at a file or folder"))
            return
        answer = {"target": target}
        if request.args.get("check"):
            answer["is_dir"] = os.path.isdir(paths.api(target))
        outbox.put(Reply(request.id, Status.OK, payload=answer))
        return
    try:
        target = os.readlink(paths.api(request.path))
    except (OSError, ValueError) as exc:
        outbox.put(_failure(request, exc if isinstance(exc, OSError) else OSError(str(exc))))
        return
    if target.startswith("\\\\?\\UNC\\"):
        target = "\\\\" + target[8:]
    elif target.startswith("\\\\?\\") or target.startswith("\\??\\"):
        target = target[4:]
    if not os.path.isabs(target):
        target = os.path.normpath(os.path.join(os.path.dirname(request.path), target))
    answer = {"target": target}
    if request.args.get("check"):
        answer["is_dir"] = os.path.isdir(paths.api(request.path))
    outbox.put(Reply(request.id, Status.OK, payload=answer))


def _read_text(request: Request, outbox: Any) -> None:
    """0.64: a text file whole, for quick edit. See `app/io/textfile.py`."""
    try:
        payload = textfile.read(request.path)
    except textfile.NotText as exc:
        outbox.put(Reply(request.id, Status.ERROR, message=str(exc)))
        return
    except OSError as exc:
        outbox.put(_failure(request, exc))
        return
    outbox.put(Reply(request.id, Status.OK, payload=payload))


#: Hidden, system and archive: the attributes a save carries from the old file
#: to the new one. Read-only is refused before writing, and the rest are
#: Windows' to decide for a new file.
_KEPT_ATTRIBUTES = 0x2 | 0x4 | 0x20


def _write_text(request: Request, outbox: Any) -> None:
    """0.64: quick edit's save. Beside and renamed, refused over a file that
    changed since it was read; then the old file's creation date and its
    hidden, system and archive attributes go onto the new one, so a save
    looks like an edit rather than a new file to anything that sorts by them."""
    args = request.args
    try:
        answer = textfile.write(
            request.path, str(args.get("text", "")),
            textfile.Form.from_dict(args.get("form")),
            expect_mtime=args.get("mtime"), expect_size=args.get("size"),
            force=bool(args.get("force")))
    except textfile.Changed as exc:
        outbox.put(Reply(request.id, Status.ERROR, message=exc.strerror or str(exc),
                         payload={"changed": True}))
        return
    except OSError as exc:
        outbox.put(_failure(request, exc))
        return
    try:
        _set_times(request.path, None, answer.pop("created", None))
    except OSError:
        pass  # the text is saved; its creation date is a nicety
    kept = int(answer.pop("attributes", 0)) & _KEPT_ATTRIBUTES
    if kept and win32file is not None:
        try:
            win32file.SetFileAttributes(paths.api(request.path), kept)
        except Exception:  # noqa: BLE001 - as above
            pass
    try:
        answer["mtime"] = os.stat(paths.api(request.path)).st_mtime
    except OSError:
        pass
    outbox.put(Reply(request.id, Status.OK, payload=answer))


def _paste_virtual(request: Request, outbox: Any, control: Any, cancelled: set[int]) -> None:
    """0.62.2: the clipboard's path-less files, written into a folder.

    Replaces 0.62.0's hand-off to Explorer's Paste, which took the command and
    did nothing, with no way to see why. Reading the streams here is the
    route every file manager that handles a Remote Desktop paste takes, and a
    failure arrives as a reason rather than as silence.

    Three rules from the queue are kept, because these are writes:

      * **Written beside, then renamed.** Each file goes to a temporary name
        next to its target and takes the real name only when every byte has
        arrived -- a connection dropped part way leaves no half file wearing a
        real name.
      * **Nothing replaced.** A name already in the folder is skipped and
        listed in the reply. Asking is the queue's job and this is not the
        queue; skipping loses nothing, and the rest can be pasted again.
      * **The heartbeat between blocks**, so a large file over a slow session
        neither trips the watchdog nor ignores a cancel.

    `OleInitialize` rather than the worker's `CoInitializeEx`: the OLE
    clipboard refuses a thread that only has the second, which is also what
    sank 0.62.0's route through the shell host.
    """
    if pythoncom is None:
        outbox.put(Reply(request.id, Status.ERROR,
                         message="pasting from a remote session needs pywin32 on Windows"))
        return
    try:
        import win32clipboard
    except Exception:  # noqa: BLE001
        outbox.put(Reply(request.id, Status.ERROR, message="win32clipboard is missing"))
        return

    _ensure_com()
    try:
        pythoncom.OleInitialize()
    except Exception:  # noqa: BLE001 - already initialised is fine
        pass

    folder = request.path
    files = folders = written_bytes = 0
    skipped: list[str] = []
    failed: dict[str, str] = {}
    last_sent = time.monotonic()
    seq = 0

    def beat() -> None:
        nonlocal last_sent, seq
        _drain_control(control, cancelled)
        if request.id in cancelled:
            raise _WalkCancelled
        if time.monotonic() - last_sent >= WALK_HEARTBEAT:
            outbox.put(Reply(request.id, Status.PARTIAL, seq=seq,
                             payload={"files": files, "bytes": written_bytes}))
            seq += 1
            last_sent = time.monotonic()

    try:
        data = pythoncom.OleGetClipboard()
        table_format = win32clipboard.RegisterClipboardFormat("FileGroupDescriptorW")
        contents_format = win32clipboard.RegisterClipboardFormat("FileContents")
        medium = data.GetData((table_format, None, pythoncom.DVASPECT_CONTENT, -1,
                               pythoncom.TYMED_HGLOBAL))
        table = virtualfiles.parse(medium.data)
    except Exception as exc:  # noqa: BLE001 - pywintypes.com_error is not an OSError
        outbox.put(Reply(request.id, Status.ERROR,
                         message=f"could not read the clipboard: {_describe(exc)}"))
        return
    if not table:
        outbox.put(Reply(request.id, Status.ERROR,
                         message="the clipboard holds no files from a remote session"))
        return

    temp = ""
    try:
        for entry in table:
            beat()
            parts = virtualfiles.safe_parts(entry.name)
            if parts is None:
                failed[entry.name or f"#{entry.index}"] = "not a name that stays in this folder"
                continue
            target = os.path.join(folder, *parts)
            if entry.is_dir:
                try:
                    if not os.path.isdir(paths.api(target)):
                        os.makedirs(paths.api(target), exist_ok=True)
                        folders += 1
                except OSError as exc:
                    failed[entry.name] = _describe(exc)
                continue
            if os.path.lexists(paths.api(target)):
                skipped.append(entry.name)
                continue
            try:
                os.makedirs(paths.api(os.path.dirname(target)), exist_ok=True)
                content = data.GetData((contents_format, None, pythoncom.DVASPECT_CONTENT,
                                        entry.index,
                                        pythoncom.TYMED_ISTREAM | pythoncom.TYMED_HGLOBAL))
                temp = f"{target}.~fm{os.getpid()}"
                # Plain `open`, not `paths.open_shared`: this writes, and a
                # file that could be deleted while it is written is a paste
                # that reports success into a name that is gone. "xb" so a
                # leftover temporary of the same name is refused, not reused.
                with open(paths.api(temp), "xb") as out:
                    if content.tymed == pythoncom.TYMED_ISTREAM:
                        stream = content.data
                        # 0.64: the write on its own thread, so reading the
                        # next block across the session overlaps it.
                        writer = virtualfiles.BlockWriter(out)
                        try:
                            while True:
                                beat()
                                block = stream.Read(virtualfiles.READ_BLOCK)
                                if not block:
                                    break
                                writer.put(block, beat)
                                written_bytes += len(block)
                            writer.finish(beat)
                        except BaseException:
                            writer.abandon()
                            raise
                    else:
                        block = bytes(content.data or b"")
                        if entry.size is not None:
                            block = block[:entry.size]
                        out.write(block)
                        written_bytes += len(block)
                if entry.size is not None and os.path.getsize(paths.api(temp)) != entry.size:
                    raise OSError(f"{os.path.getsize(paths.api(temp)):,} of "
                                  f"{entry.size:,} bytes arrived")
                # `os.rename` and not `os.replace`: on Windows it refuses a
                # name that appeared meanwhile rather than writing over it.
                os.rename(paths.api(temp), paths.api(target))
                temp = ""
                try:
                    _set_times(target, entry.mtime, entry.ctime)
                except OSError:
                    pass  # the file is there; its date is a nicety
                files += 1
            except _WalkCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - com_error included
                failed[entry.name] = _describe(exc)
            finally:
                if temp:
                    try:
                        os.remove(paths.api(temp))
                    except OSError:
                        pass
                    temp = ""
    except _WalkCancelled:
        cancelled.discard(request.id)
        outbox.put(Reply(request.id, Status.CANCELLED, seq=seq,
                         payload={"files": files, "bytes": written_bytes}))
        return
    outbox.put(Reply(request.id, Status.OK, seq=seq, payload={
        "files": files, "folders": folders, "bytes": written_bytes,
        "skipped": skipped, "failed": failed,
    }))


def _shortcut_target(path: str) -> str:
    """The path a `.lnk` file points at, or empty for one that has none.

    Read with `IShellLink` and not resolved: `Resolve` goes looking for a
    target that has moved, which on a share that has stopped answering is a
    search with no end. The path stored in the shortcut is what Explorer opens
    first too. A shortcut to something that is not a file at all -- Control
    Panel, a printer -- has no path, and says so by returning empty.
    """
    if win32shell is None or pythoncom is None:
        raise OSError("reading a shortcut needs pywin32 on Windows")
    _ensure_com()
    link = pythoncom.CoCreateInstance(win32shell.CLSID_ShellLink, None,
                                      pythoncom.CLSCTX_INPROC_SERVER,
                                      win32shell.IID_IShellLink)
    link.QueryInterface(pythoncom.IID_IPersistFile).Load(paths.api(path), 0)
    target = ""
    try:
        target = str(link.GetPath(shellcon.SLGP_RAWPATH, 32768)[0] or "")
    except Exception:  # noqa: BLE001 - a shortcut to a shell item has no path
        target = ""
    if target:
        target = os.path.expandvars(target)
    else:
        try:
            target = str(win32shell.SHGetPathFromIDList(link.GetIDList()) or "")
        except Exception:  # noqa: BLE001
            target = ""
    if target.startswith("\\\\?\\UNC\\"):
        target = "\\\\" + target[8:]
    elif target.startswith("\\\\?\\"):
        target = target[4:]
    return target
