"""Settings, with a default for every key and no raw key reads anywhere.

The one place in the application outside `io` that touches a file. It is a
deliberate exception and a narrow one: `%APPDATA%` is by definition local, the
read happens once before the window exists, and the write happens on close.
Nothing here is ever given a path the user typed. If a setting ever needs to
live somewhere the user chooses, it goes through the worker like everything
else.

`get` raises on an unknown key rather than returning None. A typo that silently
reads as "off" is the kind of bug that gets found months later by someone
wondering why their preference never applied.
"""

from __future__ import annotations

import json
import os
from typing import Any

APP_FOLDER = "FileManager"
FILE_NAME = "config.json"


def _home() -> str:
    return os.environ.get("USERPROFILE") or os.path.expanduser("~")


#: Every setting the application has, and what it is when nobody has said.
DEFAULTS: dict[str, Any] = {
    "theme": "dark",
    "accent": "blue",
    # 0.35: where the accent comes from. "named" is `accent` above; "windows"
    # is the colour Windows is using; "wallpaper" is picked out of the desktop
    # picture. Either of the last two falls back to `accent` when it cannot be
    # found, and says why in the status line.
    "accent.source": "named",
    # 0.35: the light around the pane that has the keyboard (0.26).
    "look.pane_glow": True,
    # 0.35: a drafting grid on the backdrop, drawn only in the Blueprint theme.
    "look.blueprint_grid": True,
    "density": "normal",
    # 0.48: the theme can follow Windows' light or dark setting, or the time
    # of day ("off", "windows", "schedule"), choosing between `theme.light`
    # and `theme.dark`; `theme` is still the one used when following is off
    # or cannot be worked out. Hours are local, 0-23.
    "theme.follow": "off",
    "theme.light": "light",
    "theme.dark": "dark",
    "theme.day_from": 7,
    "theme.night_from": 19,
    # 0.48: the typeface ("ui", "variable", "mono") and the corners ("round",
    # "square") -- see `FONTS` and `CORNERS` in app/theme/tokens.py.
    "look.font": "ui",
    "look.corners": "round",
    # 0.48: an accent of its own for the right-hand pane, so a glance says
    # which side is which. "same" is the one accent for both.
    "accent.right": "same",

    # Where the panes open, and how paths are shown. Display is a preference
    # per pane; resolution is not a preference at all.
    "left.path": _home(),
    "right.path": _home(),
    "left.show_unc": False,
    "right.show_unc": False,

    # The tabs each pane had when the window last closed, and which of them
    # was in front. A list of `{"path": ..., "locked": ...}` rather than a
    # list of strings so a lock survives a restart with the tab it belongs to.
    # `left.path` above stays as the fallback for a first run and for a
    # session that comes back empty.
    "left.tabs": [],
    "right.tabs": [],
    "left.tab": 0,
    "right.tab": 0,

    # Saved locations. A list of `{"name": ..., "path": ...}` with an optional
    # `"group"`; the name is what the menu shows and the path is what it
    # navigates to. Shared by both panes, because a favourite is a place rather
    # than a side of the window. The group key is written only for entries
    # that have one, so a list nobody has grouped is byte for byte what an
    # earlier version wrote.
    "favorites": [],

    # Whether the favorites bar is drawn under each tab strip. On, and it
    # costs nothing until there is a favourite to put in it -- the bar hides
    # itself entirely while the list is empty.
    "favorites.bar": False,

    # Set once the 0.24 look has been applied to a settings file written by an
    # earlier version: the favorites bar off (the rail already lists them) and
    # the Ext column hidden, since the name now carries the extension.
    "look.024": False,

    # Flat view (Ctrl+B): every file under a folder in one list. "column" puts
    # the subfolder in a Location column; "groups" draws a heading per folder.
    # The limit stops a flat view of a whole server share running away.
    "flat.layout": "column",
    "flat.limit": 50000,

    # The navigation rail down the left of the window: places, drives with
    # capacity meters, and the favourites under their group headings. One rail
    # for the window rather than one per pane -- a click in it goes to the
    # pane that has the keyboard, which is the same rule Ctrl+1 already
    # follows. Ctrl+Shift+B collapses it; the width is what the splitter was left at.
    "rail.shown": True,
    "rail.width": 232,
    # Which sections are folded up, by heading. A list rather than a flag per
    # section so a group added later starts open without a migration.
    "rail.collapsed": [],
    # 0.34: a measured drive's free space as a ring where its glyph was,
    # the bar under it (0.12's), or neither.
    "rail.capacity": "rings",

    # Deadlines. Seconds without progress before a request is given up on and
    # its worker restarted.
    "timeout.listing": 20.0,
    "timeout.stat": 10.0,
    "timeout.dir_size": 120.0,
    "timeout.open": 30.0,
    # Starting a program, not waiting for it. What this deadline covers is
    # finding the executable and opening the folder it starts in -- both of
    # which are reads, and one of them can be against a share that has stopped
    # answering. It is short because nothing about a launch is slow when the
    # machine is well: a command that has not started in fifteen seconds is not
    # going to.
    "timeout.run": 15.0,
    "timeout.mkdir": 20.0,
    "timeout.rename": 20.0,
    # The ceiling on a delete run through a *worker* -- which since 0.14 is
    # the elevated retry and the harness's own `delete` command, and not the
    # Del key. An ordinary delete is a job in the queue now, and a job has no
    # deadline; it has a person watching it. This was the reason for the
    # change: a recycle of 30,000 files on a share took longer than any number
    # that could sensibly go here, so the pane reported a failure while the
    # shell carried on deleting.
    "timeout.delete": 300.0,
    # 0.62.2: the longest a paste from a Remote Desktop session may go without
    # a block arriving. Not the length of the paste: the worker beats between
    # blocks, and each beat starts this again.
    "timeout.paste_remote": 120.0,
    # 0.64: quick edit reading a whole text file, and writing it back.
    "timeout.text": 30.0,
    "timeout.drives": 10.0,
    "timeout.free_space": 10.0,
    # Eject waits for Windows to ask every program holding the drive, which is
    # how long a veto takes to come back.
    "timeout.eject": 30.0,
    # The subfolders behind a breadcrumb chevron. Short on purpose: nothing is
    # waiting on a dropdown, so a share that is answering slowly should lose it
    # rather than hold the volume. A timeout still delivers the names it got.
    "timeout.siblings": 8.0,
    # How many of them the worker looks for before it stops. The cap is on the
    # scan, not on the drawing, so a chevron on a 50,000-row folder costs this
    # many names rather than the folder.
    "siblings.limit": 200,
    # Association lookups against the local registry, in a batch. Generous
    # because a shell extension can be slow the first time it is loaded, and
    # short of a listing because nothing is waiting on the answer.
    "timeout.icon": 15.0,
    # The Explorer context menu. Building it loads whichever shell extensions
    # are installed, which is slow exactly once per extension per session and
    # then not at all.
    "timeout.menu": 15.0,
    # Running one of its commands. Long, and it is not a mistake: what this
    # waits for is a person answering a dialog somebody else's extension
    # opened. A deadline short enough to be tidy is a deadline that closes
    # their commit dialog for them.
    "timeout.menu_invoke": 28800.0,
    # Overlays, for the rows on screen. Short, because nothing waits on them
    # and a share that is answering slowly should lose the badges rather than
    # hold the worker.
    "timeout.overlay": 8.0,
    # A file's own icon, for the rows on screen. Short for the overlays'
    # reason and one of its own: this one opens the file, so a share that has
    # gone quiet has to lose the pictures quickly rather than hold its worker
    # while somebody scrolls.
    "timeout.file_icon": 8.0,
    # One refused operation, run again as administrator. It covers the
    # operation itself; the wait for the consent prompt is added on top of it
    # in the worker.
    "timeout.elevate": 300.0,
    # Decoding one file for the viewer or the preview pane. Longer than the
    # icon deadlines because this one is allowed to be a real read -- a 40 MB
    # photograph off a share is seconds, and losing it at the eight seconds an
    # overlay gets would mean the preview pane never works on the volume it is
    # most wanted on. Still bounded, because nothing is waiting on it.
    "timeout.preview": 20.0,
    # 0.55: the F3 browser's first read of a Logix export, which loads the
    # whole of its logic. Longer than a preview: a large export on a share is
    # tens of megabytes, and every question after the first is answered from
    # what that read kept.
    "timeout.logix": 90.0,
    # A screenful of grid cells in one request. Longer than a preview because
    # it is up to a hundred and sixty files rather than one, and a timeout
    # still delivers the cells it reached.
    "timeout.thumbnail": 30.0,

    # F3 and the preview pane. On: the decoder costs nothing until something
    # asks it for a file, and what asks is the pane being open or a key being
    # pressed.
    "preview.pane": False,
    # Width of the preview pane, in pixels, as the splitter was left. Per
    # window rather than per pane: it is the same panel whichever side has the
    # keyboard, so there is one width to remember.
    "preview.width": 280,
    # Pictures in the grid view. Off means the grid draws the icon for each
    # kind, which is still a grid and still useful for a folder of drawings --
    # and is the answer when a thumbnail handler misbehaves.
    "preview.thumbnails": True,
    # Cell size in the grid, one of `protocol.THUMB_SIZES`. Each step is a
    # fresh read of every file on screen, which is why it is four steps and not
    # a slider.
    "preview.thumb_size": 128,
    # Whether Windows is asked for a thumbnail of the kinds this application
    # cannot decode itself -- video frames, Office documents, .psd. Not .heic
    # since 0.29.11: libheif reads those here, above this rung, so turning this
    # off no longer costs a folder of photographs off a phone.
    # This is the switch that turns off the one rung of the decoder that runs
    # somebody else's code, for the reason `icons.overlays` is a switch: a
    # misbehaving handler should cost the pictures and nothing else.
    "preview.shell": True,
    # 0.36: an .L5X shown as what it is -- controller, firmware, counts,
    # tasks and I/O -- rather than as its first screen of XML.
    "preview.logix": True,
    # 0.54: a photograph's date, camera, exposure and location, and a
    # brightness histogram, beside the picture in the preview surfaces.
    "preview.photo_details": True,
    # 0.36: what Space does on a file. "size" counts, as Space always has
    # (on a folder it always does); "peek" opens a large preview over the
    # window. And whether that card grows out of the row or just appears.
    "listing.space": "size",
    "preview.peek_motion": True,
    # Which view each pane's tabs are in: "list" or "grid". Per pane rather
    # than per tab, deliberately. A view mode that varied by tab would mean
    # Ctrl+Tab changing the shape of the window, and the tabs in one pane are
    # usually one job being looked at one way.
    "left.view": "list",
    "right.view": "list",

    # What the listing's columns have been dragged to, per pane, as a list of
    # five widths in the order `listing.Column` declares them. Per pane rather
    # than per window because the two are rarely the same width -- a pane
    # squeezed narrow to make room for the other one wants a different set of
    # columns from the one that got the room.
    #
    # An empty list means nothing has been dragged and the pane works the
    # widths out for itself; a zero in any position means the same for that one
    # column, which is what makes adding a column later cost no migration.
    # Network locations the user has added by hand, as UNC paths. Kept apart
    # from the favourites because they are a different kind of thing: a
    # favourite is a folder somebody goes to often, and one of these is a
    # *place that exists* -- it is listed whether or not it is reachable, and
    # it carries a reconnect.
    #
    # It exists because not everything can be enumerated. `Op.NETWORK` finds
    # what this session is already attached to; a share nobody has connected to
    # yet is not in that table and has to be typed once.
    "network.saved": [],

    # 0.37: share health. Only shares a pane has been to this session are
    # measured -- one stat of the share's root at a time, every this many
    # seconds -- and a reading at or above `amber_ms` draws the dot amber.
    "network.ping": True,
    "network.ping_seconds": 15.0,
    "network.amber_ms": 100.0,

    # Seconds to wait for a share to answer while reconnecting to it. Long,
    # and deliberately: this is the one call in the application that is
    # *expected* to sit there, because what it is waiting for is a server
    # deciding whether it is awake. Nothing is blocked behind it.
    "timeout.connect": 45.0,

    "left.columns": [],
    "right.columns": [],

    # Which columns are hidden, by their index in the same enum. The name
    # cannot be hidden and is refused rather than guarded against, because a
    # listing with no names is not a listing.
    "left.columns_hidden": [1],
    "right.columns_hidden": [1],

    # Live folders: how often the folder on screen is listed again to pick up
    # a change made by another program. Polled on every kind of volume rather
    # than watched -- SMB change notification is not reliable enough to trust a
    # view to -- and reconciled into the listing, so the marks, the cursor and
    # the scroll position survive a check. Seconds; 0 turns checks off for
    # that kind of volume. A folder that is slow to list is checked less often
    # than this, never more.
    "refresh.local_seconds": 2.0,
    "refresh.network_seconds": 5.0,

    # 0.33: whether rows with the hidden and the system attribute are listed.
    # On, both, because that is what every version before this did -- a
    # setting that arrives with an update must not make files disappear. Two
    # switches rather than one because most of the files people mean are
    # both, and it is usually one of the two they want gone. Filtered in the
    # model rather than the worker, so turning either back on costs no
    # listing: the rows are already here.
    "listing.hidden": True,
    "listing.system": True,

    # 0.34: how the age of a row is shown. "chip" is the tinted age chip of
    # 0.11; "glow" adds a green edge to rows changed today, which is what the
    # folder-per-day habit wants to see at a glance; "off" leaves the age as
    # plain text. And how many days old a file has to be before its row steps
    # back, faded -- 0 for never.
    "listing.recency": "glow",
    "listing.fade_days": 0.0,
    # 0.34: ticks on the listing's scrollbar for the marked rows, today's
    # rows and the rows matching the name being looked for.
    "listing.scrollmap": True,
    # 0.34: a bar under a folder's size once it has been counted, against the
    # largest counted folder here -- never against the files, see rows.py.
    "listing.folder_bars": True,
    # 0.47: what marks where one column ends and the next begins -- "off",
    # "header" (a divider between headings), "ruled" (the dividers carried
    # down through the rows) or "banded" (every other column shaded) -- and
    # how a file's size is compared with the largest in the folder: "behind"
    # (a soft bar behind the figure), "under" (the 0.11 line under it), "off".
    "listing.column_edges": "header",
    "listing.size_bar": "behind",
    # 0.49: every other row shaded (off: air and a hover do that job), and a
    # chip behind the date in a folder's name, today's in the accent.
    "listing.stripes": False,
    # How a drag out of a listing is run (`app/ui/shelldrag.py`). "files" is
    # a data object carrying the file list and nothing else (0.56.2), "shell"
    # the shell's own, as Explorer's are (0.50.3), "qt" Qt's, which Outlook
    # takes as a link. Replaces 0.50.3's `listing.shell_drag`, which `load`
    # now drops like any unknown key.
    "listing.drag_out": "files",
    "listing.date_chips": True,
    # 0.49: what a pane says about where it is -- a stripe and a tag on the
    # folder header for a network folder, and a red one for a folder marked
    # live (`places.live`, a list of folders, each covering what is under it).
    "listing.location_stripe": True,
    "places.live": [],
    # 0.49: a pill over the bottom of the pane while rows are marked, with
    # the count, the total size and a copy to the other pane.
    "listing.selection_pill": True,
    # 0.49: placeholder rows while a folder is still arriving, instead of an
    # empty pane that looks stuck.
    "listing.placeholders": True,
    # 0.49: the app's taskbar button fills while a transfer runs.
    "transfers.taskbar": True,
    # 0.59: files Duplicate Logix leaves out of the copy, as wildcard
    # patterns matched against the file name without regard to case. Logix
    # Designer writes a `.BAKnnn.acd` beside the project every time it saves,
    # and a copy made to carry on working in has no use for yesterday's
    # dozen of them. Not in the Options dialog, which has no row for a list
    # of text; edit it here.
    #
    # 0.60: the same patterns are what Clean up Logix backups sends to the
    # Recycle Bin, and what Duplicate Logix clears out of the day it copied
    # when `duplicate.logix_clean_original` is on. And `.Sem` and `.Wrk`
    # with them: Logix Designer makes both beside a project while it is open
    # and removes them when it closes cleanly, so one left behind is from a
    # crash or a lost connection to the share, and copied into tomorrow's
    # folder it is a lock on a project nobody has open. A project that *is*
    # open holds its own, and Windows refuses to remove them; the queue names
    # them rather than anything being taken from under Logix.
    "duplicate.logix_skip": ["*.BAK*.acd", "*.Sem", "*.Wrk"],
    "duplicate.logix_clean_original": True,
    # 0.58: a sync File Compare sends goes into the queue without this window
    # coming forward to ask again; on, it asks before removing or replacing.
    "transfers.ask_outside": False,
    # 0.64: small files (under 16 MB) a copy or move to or from a share has
    # in flight at once. 1 is one at a time, as before 0.64. Local to local
    # is always one at a time.
    "transfers.parallel": 4,
    # 0.64: quick edit wraps long lines at the panel's edge.
    "quickedit.wrap": False,
    # 0.40: a folder sorted by clicking a heading keeps that order, and gets it
    # back the next time it is opened (`core/sorts.py`). `listing.sorts` is the
    # memory itself, by lower-cased path: [column, 0 ascending / 1 descending].
    "listing.remember_sort": True,
    "listing.sorts": {},
    # 0.41: a second start -- or Explorer's "Open in File Manager" -- hands its
    # folder to the window already open instead of opening another.
    "general.single_instance": True,
    # 0.41: Enter on a .zip or a tar goes into it like a folder, read-only,
    # rather than handing it to Windows.
    "archives.browse": True,
    # 0.42: the most results a search or the duplicate finder keeps -- files
    # walked, for the duplicate finder -- and the last search, as its dialog
    # left it.
    "search.limit": 20000,
    # 0.43: the most files the folder map walks before drawing what it has.
    "map.limit": 250000,
    # 0.43: the checksum the Checksums dialog opens on.
    "checksum.algorithm": "sha256",
    "search.last": {},
    # 0.41: the last rule Rename several was used with, as `renamer.Rule`'s
    # fields. Empty for the plain [N].[E].
    "rename.last": {},

    # The one network call the application makes, and the two things worth
    # remembering about it: whether to make it at all, and which version the
    # user has already said no to.
    # A job that ran at least this many seconds says so when it ends, if the
    # window is not the one in front: the taskbar button flashes and Windows
    # shows a notification. 0 turns both off. Twenty seconds is about where
    # somebody has gone to do something else rather than waited.
    "notify.after": 20.0,
    # 0.37: a line of the running job's speed inside the transfer pill.
    "transfers.speedline": True,
    # 0.38: the basket -- Alt+Ins gathers files from several folders to copy
    # or move as one. Off takes the key and the tray away.
    "basket.enabled": True,
    # 0.38: named arrangements of both panes' tabs. A list of
    # `{"name", "left": {"tabs", "tab"}, "right": {...}}`, the same shape the
    # window keeps for each side on close.
    "workspaces": [],
    # 0.38: colour labels and notes, keyed by full path, and whether the
    # listing draws them. See `core/labels.py` for why they live here rather
    # than in the files.
    "labels": {},
    "labels.shown": True,
    # 0.38: git's marks on the rows of a folder inside a repository, on local
    # disks only, and how long git may take to answer.
    "git.badges": True,
    "timeout.git": 10.0,

    "updates.check_on_launch": True,
    "updates.skip_version": "",

    # Real shell icons in the listing. On, because the point of them is that a
    # folder reads at a glance. Off is here for the day a shell extension
    # misbehaves: it costs the pictures and nothing else, and a file manager
    # that starts is worth more than one that looks right.
    # 0.27: "badges" draws a family-coloured tag with the extension where the
    # icon was; "icons" is the shell's pictures, as before.
    "icons.style": "badges",
    # 0.27: the folder's name and a bar of what it holds, above the listing.
    "pane.header": True,
    # 0.65: only the active pane on screen; Tab shows the other in its place.
    "panes.single": False,
    # 0.29: the fades, the glow's move and the transfer pill's slide.
    "look.motion": True,
    "icons.shell": True,

    # Overlay badges on those icons -- shared folders, OneDrive, source
    # control. The one icon request that carries a path, so it is bounded to
    # the rows on screen and this is the switch that turns it off entirely.
    "icons.overlays": True,

    # The icon an executable, a shortcut or an .ico carries inside itself. The
    # second request that opens a file, so it is bounded to the rows on screen
    # and to the handful of kinds that could answer differently from their
    # type -- and this is the switch that stops it entirely.
    "icons.per_file": True,

    # The real Explorer context menu. Off means the pane's own verbs and
    # nothing else, which is the answer when a shell extension misbehaves --
    # and the reason it is a setting rather than a rebuild.
    "menu.shell": True,
    # 0.50: Explorer's own entries on a right-click go under one Explorer
    # submenu; True puts them back inline at the bottom of the menu.
    "menu.shell_inline": False,

    # The external command table: a list of the dicts `commands.Command`
    # writes. Empty means the shipped defaults, which is not the same as "no
    # commands" -- a user who wants none of them hides or deletes the rows, and
    # that table is then saved and is no longer empty.
    #
    # It is one key rather than a key per command on purpose. The rows are
    # ordered, the order is what the Tools menu shows, and a flat store with a
    # key per row would have to invent one.
    "commands": [],

    # The ids of built-in commands this user has deleted. Kept apart from the
    # table above because the table cannot express an absence: a row that is
    # not there is indistinguishable from a row a newer version has just added,
    # and one of those has to come back while the other must not.
    "commands.removed": [],

    # Seconds two timestamps may differ by and still count as the same moment
    # when the panes are compared. Two, because FAT keeps mtime to two seconds
    # and a copy to a stick or a share lands on either side of the rounding;
    # an exact comparison calls half of those files newer every time.
    "compare.tolerance": 2.0,

    # 0.32: the most rows (files and folders) a sync walks on each side. A
    # walk that stops here has not seen everything, so it offers update only
    # and never mirror.
    "sync.limit": 200000,

    # 0.26. "custom" is the drawn title bar with the menus under the mark;
    # "system" is Windows' title bar and the menu bar, the way back if the
    # custom frame misbehaves. "auto" glass means Mica where it will look like
    # Mica -- see `core/backdrop.py`. Both are read once, at start.
    "window.frame": "custom",
    "window.backdrop": "auto",
    # 0.50: what the glass looks like when it is on -- "mica" (0.26), or
    # "acrylic" (the desktop blurred behind the chrome), "frosted" (the panes
    # translucent too) or "tinted" (acrylic washed with the accent). Ignored
    # when the backdrop is solid; takes effect at the next start.
    "window.glass": "mica",

    "window.width": 1280,
    "window.height": 760,
    # 0.50.5: whether it was closed maximised. The size above is then the
    # size it restores to, not the size of the screen.
    "window.maximized": False,
    "window.split": 0.5,
}


def _look_024(values: dict[str, Any]) -> dict[str, Any]:
    """Bring a settings file from before 0.24 onto the 0.24 look, once.

    Only keys somebody set are in the file, so the new defaults alone would
    leave anybody who ever touched these two settings on the old look. The
    flag makes it once: a bar turned back on afterwards stays on.
    """
    if values.get("look.024"):
        return values
    if "favorites.bar" in values:
        values["favorites.bar"] = False
    for side in ("left", "right"):
        key = f"{side}.columns_hidden"
        if key in values and 1 not in values[key]:
            values[key] = sorted([*values[key], 1])
    values["look.024"] = True
    return values


class Config:
    """A flat dotted-key store over `DEFAULTS`."""

    def __init__(self, values: dict[str, Any] | None = None, path: str | None = None):
        self._values = dict(values or {})
        self._path = path or self.default_path()

    @property
    def path(self) -> str:
        """Where this configuration is read from and saved to."""
        return self._path

    @staticmethod
    def default_path() -> str:
        base = os.environ.get("APPDATA") or os.path.join(_home(), ".config")
        return os.path.join(base, APP_FOLDER, FILE_NAME)

    @classmethod
    def load(cls, path: str | None = None) -> "Config":
        """Read the settings file, falling back to defaults on any problem.

        A corrupt settings file must not stop the application starting. The
        user loses their preferences, which is recoverable; a window that will
        not open is not.
        """
        target = path or cls.default_path()
        try:
            with open(target, "r", encoding="utf-8") as handle:
                values = json.load(handle)
            if not isinstance(values, dict):
                values = {}
        except (OSError, ValueError):
            values = {}
        return cls(_look_024({k: v for k, v in values.items() if k in DEFAULTS}),
                   target)

    def get(self, key: str) -> Any:
        if key not in DEFAULTS:
            raise KeyError(f"unknown setting {key!r}; add it to config.DEFAULTS")
        return self._values.get(key, DEFAULTS[key])

    def set(self, key: str, value: Any) -> None:
        if key not in DEFAULTS:
            raise KeyError(f"unknown setting {key!r}; add it to config.DEFAULTS")
        self._values[key] = value

    def values(self) -> dict[str, Any]:
        """0.43: every setting somebody set, as saved -- for a backup."""
        return dict(self._values)

    def replace_all(self, values: dict[str, Any]) -> None:
        """0.43: every setting at once, from a backup. Unknown keys -- from a
        later version, or not a settings file at all -- are dropped, the way
        `load` drops them."""
        self._values = _look_024({k: v for k, v in values.items() if k in DEFAULTS})

    def save(self) -> bool:
        """Write the settings out. Returns False rather than raising: failing
        to save a preference is not worth an error dialog on the way out.
        """
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            with open(self._path, "w", encoding="utf-8") as handle:
                json.dump(self._values, handle, indent=2, sort_keys=True)
            return True
        except OSError:
            return False
