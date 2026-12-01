"""Entry point. Builds the three layers in the only order they can go together.

The pool is started before the window and shut down after it, so a transfer or
a listing in flight is settled rather than orphaned when the window closes. The
worker processes are children of this process; leaving them behind would leave
a hung share's process running with nothing to answer to.

A staged update is the last thing that happens, after the window has gone and
the pool with it. An installer started any earlier would be replacing files
that this process still has open.
"""

from __future__ import annotations

import multiprocessing
import sys

#: The switch that makes this an elevated helper rather than the application.
#: Spelled out here rather than imported, because recognising it has to happen
#: before `app.io` is imported at all.
ELEVATED = "--elevated"


def main() -> int:
    # The elevated helper, before anything else and before Qt. A process
    # started with the `runas` verb to make one change in a protected folder
    # has no window, no pool and no settings: it does the one operation named
    # in its plan and exits. See `app/io/elevate.py` for why it is a second
    # process at all.
    if len(sys.argv) > 2 and sys.argv[1] == ELEVATED:
        from app.io.elevate import perform

        return perform(sys.argv[2])

    from PySide6.QtWidgets import QApplication

    from app import __version__

    from app.core.bridge import Bridge
    from app.core.capacity import Capacity
    from app.core.config import Config
    from app.core.favorites import Favorites
    from app.core.fileicons import FileIcons
    from app.core.icons import Icons
    from app.core.menu import ShellMenu
    from app.core.overlays import Overlays
    from app.core.pane import Pane
    from app.core.previews import Previews
    from app.core.textedit import TextFiles
    from app.core.siblings import Siblings
    from app.core.sizes import FolderSizes
    from app.core.thumbnails import Thumbnails
    from app.core.clipboard import Clipboard
    from app.core.commands import Commands
    from app.core.network import Network
    from app.core.transfers import TransferQueue
    from app.core.updates import Updates
    from app.core.volumes import Volumes
    from app.io.pool import WorkerPool
    from app.io import paths
    from app.theme import sheet
    from app.ui.window import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("File Manager")

    config = Config.load()

    # 0.41: one window. A folder named on the command line -- which is how
    # Explorer's "Open in File Manager" arrives -- goes to the window already
    # running, and this process ends before it has built anything. See
    # `app/io/instance.py`.
    from app.io.instance import clean_folder

    # 0.46: `--queue <file>` is File Compare handing over jobs for the queue
    # (`core/handoff.py`). It is taken out of the arguments first, so the
    # file's path is never mistaken for a folder to open.
    arguments, queue_file = _queue_argument(sys.argv[1:])
    folder = clean_folder(next((arg for arg in arguments if not arg.startswith("-")), ""))
    listener_handle = None
    if config.get("general.single_instance"):
        from app.io import instance

        first, listener_handle = instance.claim()
        if not first:
            message = instance.encode_queue(queue_file) if queue_file else None
            if instance.send(folder, message=message):
                return 0
    # First, before anything that could freeze. See `app/core/hangs.py`.
    from app.core.hangs import HangRecorder, default_path as hangs_path

    hangs = HangRecorder(hangs_path(config.path), version=__version__)
    hangs.start()
    # Before the sheet and before the window: a translucent window has to be
    # made translucent, and the sheet has to know whether to paint the
    # backdrop at all.
    from app.core.backdrop import choose
    from app.ui.winframe import probe

    backdrop, _why = choose(config.get("window.backdrop"), probe())
    if config.get("window.frame") == "system":
        # Mica behind a system title bar and a menu bar is a different
        # window from the one glass was designed for. Solid there.
        backdrop = "solid"
    from app.core import themeswitch

    sheet.apply(
        app,
        theme=themeswitch.current(config),
        accent=config.get("accent"),
        density=config.get("density"),
        backdrop=backdrop,
        font=config.get("look.font"),
        corners=config.get("look.corners"),
    )

    problem = paths.win32_problem()
    if problem:
        print(f"warning: {problem}", file=sys.stderr)

    pool = WorkerPool()
    bridge = Bridge(pool)
    icons = Icons(bridge, config)
    overlays = Overlays(bridge, config)
    # The pictures inside executables and shortcuts. One cache for the window
    # like the other two: what an .exe looks like does not depend on which
    # pane is looking at it, and the cache is what stops the second pane
    # reading the file again.
    file_icons = FileIcons(bridge, config)
    # One shell menu for the window, not one per pane: there is one shell host
    # behind it and one menu on screen at a time whichever pane it belongs to.
    shell_menu = ShellMenu(bridge, config)
    # One queue for the window: a folder walk holds that volume's worker, so
    # running one at a time has to mean one at a time across every tab.
    sizes = FolderSizes(bridge, config)
    # One scan for the window, for the shell menu's reason: one breadcrumb
    # dropdown is open at a time whichever pane it hangs off.
    siblings = Siblings(bridge, config)
    # Before the panes, because a pane holds it: there is one queue in the
    # application and a delete goes into it the same way a copy does.
    from app.io import history

    history_path = history.default_path(config.path)
    transfers = TransferQueue(history_path=history_path,
                              past=history.load(history_path),
                              lanes=lambda: config.get("transfers.parallel"))
    # Before the panes for the queue's reason and one of its own: there is one
    # system clipboard, so a file cut in one pane has to be greyed in the
    # other, and both panes paste from the same place.
    clipboard = Clipboard()
    # One decode outstanding for the window, for the siblings' reason: an
    # abandoned read still holds the volume the next one wants, so moving the
    # cursor in one pane has to cancel the other pane's read rather than queue
    # behind it.
    previews = Previews(bridge, config)
    # One picture cache for the window, for the icons' reason: what a photograph
    # looks like at 128 pixels does not depend on which pane is looking at it.
    thumbnails = Thumbnails(bridge, config)
    # One memory of what share folders held, for both panes: going back to a
    # folder on a share that has stopped answering shows what was there
    # whichever side of the window goes back to it.
    from app.core.remembered import Remembered

    remembered = Remembered()
    left = Pane(bridge, config, "left", icons, overlays, shell_menu, sizes,
                siblings, file_icons=file_icons, transfers=transfers,
                clipboard=clipboard, previews=previews, thumbnails=thumbnails,
                remembered=remembered)
    right = Pane(bridge, config, "right", icons, overlays, shell_menu, sizes,
                 siblings, file_icons=file_icons, transfers=transfers,
                 clipboard=clipboard, previews=previews, thumbnails=thumbnails,
                 remembered=remembered)
    volumes = Volumes(bridge, config)
    # The drive meters in the rail. It measures local fixed disks only unless
    # somebody asks for more, which is what keeps a rail from probing a server.
    capacity = Capacity(bridge, config)
    updates = Updates(config, __version__)
    # One list for the window, not one per pane: a favourite is a place rather
    # than a side of the window.
    favorites = Favorites(config)
    # One table for the window: a command is a program and a key, not a
    # property of a side. Which pane `%P` means is decided when the key is
    # pressed, by the pane that answered it.
    commands = Commands(bridge, config)
    # What this session can reach that has no drive letter. One for the window
    # like the drive list, and asked for the same way: the table it reads is
    # local, so this costs nothing and touches no server.
    network = Network(bridge, config)
    from app.core.eject import Ejector

    ejector = Ejector(bridge, config)

    from app.core.sync import SyncScan

    from app.core.accent import AccentSource
    from app.core.health import ShareHealth
    from app.core.gitmarks import GitMarks
    from app.core.foldermap import FolderMap

    window = MainWindow(config, left, right, volumes, transfers, updates,
                        favorites, capacity, commands, network, backdrop=backdrop,
                        ejector=ejector, sync=SyncScan(bridge, config),
                        accent_source=AccentSource(bridge, config),
                        health=ShareHealth(bridge, config),
                        git=GitMarks(bridge, config),
                        folder_map=FolderMap(bridge, config),
                        texts=TextFiles(bridge, config))
    # 0.50.5: maximised by Windows, not by being made the size of the screen,
    # so that Restore has a smaller size to go back to.
    if queue_file and not folder and not config.get("transfers.ask_outside"):
        # 0.58: started only to take File Compare's jobs. The person is in
        # File Compare; a window opening over it is the interruption the
        # handoff no longer makes. It runs on the taskbar, where the button
        # fills while the copy runs.
        from PySide6.QtCore import Qt

        state = Qt.WindowMinimized
        if config.get("window.maximized"):
            state |= Qt.WindowMaximized         # restored, it comes back maximised
        window.setWindowState(state)
        window.show()
    elif config.get("window.maximized"):
        window.showMaximized()
    else:
        window.show()

    from PySide6.QtCore import QObject, Signal

    class Relay(QObject):
        #: Emitted on the pipe's thread (or the request reader's), received
        #: on this one: the connection is queued because the window lives
        #: here.
        arrived = Signal(str)
        queued = Signal(object)          # a handoff.Request, or a Refused

    relay = Relay()
    relay.arrived.connect(window.open_from_outside)
    relay.queued.connect(window.queue_from_outside)

    def read_request(path: str) -> None:
        """On a thread of its own: the request is a file, and reading a file
        is never the UI thread's job, however small and local it is."""
        from app.core import handoff

        try:
            relay.queued.emit(handoff.read(path))
        except handoff.Refused as refusal:
            # Answered in writing as well, when the path is one File Compare
            # could be waiting on, so it stops waiting and says why.
            handoff.write_result(path, handoff.refused(str(refusal)))
            relay.queued.emit(refusal)

    def deliver(message: dict) -> None:
        if "queue" in message:
            read_request(message["queue"])      # already off the UI thread
        else:
            relay.arrived.emit(message.get("open", ""))

    if listener_handle is not None:
        from app.io import instance

        instance.Listener(listener_handle, deliver).start()

    # Both panes list only once there is a window to paint into. Nothing has
    # touched a volume before this line.
    left.refresh()
    right.refresh()
    # And from then on, keep the folders on screen current. See `Pane.check`.
    left.start_checks()
    right.start_checks()
    volumes.refresh()
    network.refresh()
    # The screen is only knowable once there is one. A scaled display gets the
    # 32-pixel icons, which draw at the same size in the row and are the
    # difference between a crisp listing and a soft one.
    icons.start(scale=float(app.devicePixelRatio()))
    overlays.start(scale=float(app.devicePixelRatio()))
    file_icons.start(scale=float(app.devicePixelRatio()))
    updates.start_if_wanted()
    if folder:
        window.open_from_outside(folder)
    if queue_file:
        import threading

        threading.Thread(target=read_request, args=(queue_file,),
                         name="handoff-read", daemon=True).start()

    try:
        return app.exec()
    finally:
        hangs.stop()
        transfers.shutdown()
        pool.shutdown()
        updates.install_staged()


def _queue_argument(arguments: list[str]) -> tuple[list[str], str]:
    """The arguments without `--queue <file>`, and the file ("" for none)."""
    rest: list[str] = []
    found = ""
    items = iter(arguments)
    for argument in items:
        if argument == "--queue":
            found = next(items, "") or ""
        elif argument.startswith("--queue="):
            found = argument.partition("=")[2]
        else:
            rest.append(argument)
    return rest, found.strip().strip('"')


if __name__ == "__main__":
    # The worker and ops processes are spawned, which re-runs this file. In a
    # frozen build that would re-run the application instead of the child;
    # `packaging/entry.py` calls this first there, and it is repeated here so
    # `python -m app` behaves the same way.
    multiprocessing.freeze_support()
    sys.exit(main())
