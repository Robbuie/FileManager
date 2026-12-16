# CLAUDE.md

Guidance for Claude Code when working in this repository.

## What this is

A **Windows dual-pane file manager**, Python + PySide6, built to replace Double
Commander. Personal use, offline, single user. Repo:
[Robbuie/FileManager](https://github.com/Robbuie/FileManager) (public, and it
stays public — see Packaging). `PROJECT-CONTEXT.md` holds the
reasoning behind the architecture and is the document to read first; this file
is the working agreement on top of it. Where the two disagree,
`PROJECT-CONTEXT.md` wins on *what* and this file wins on *how*.

It is the third app in a family: **Redline PDF** (Electron, PDF markup) and
**DWG Viewer** (Python/PyQt6, drawing viewer). They are meant to read as one
suite. See "Look and feel" below — that is not a nice-to-have, it is a spec.

## Working agreement

- **No emojis.** Not in the UI, not in code, not in comments, not in commit
  messages, not in `CHANGELOG.md`, not in chat responses about this project.
  Status is conveyed by text and colour. Icons are SVG or real shell icons,
  never emoji glyphs. This is a technical tool for a technical user and it
  should look like one.
- **No decorative output.** No banner comments made of box-drawing characters,
  no ASCII art, no "Done!" flourishes. Comments explain *why* something exists,
  in prose, the way the existing files do.
- **Claude cannot test this app, with one exception.** No network shares to
  reach, no 50,000-file folder to enumerate, no clicking anything. The user is
  the test loop for all of that. The exception is the *look*: `tools/preview.py`
  renders the real window offscreen to a PNG, so a theme that did not apply or a
  column that collapsed is visible without a screen. Use it before saying a
  layout is right. It says nothing about whether the app behaves. So: keep
  changes small enough to be verified in one sitting, say plainly what needs to
  be tried, and never report a UI change as working.
  "This should now do X — worth checking against a live share" is honest;
  "fixed" is not.
- **Claude has direct read/write access to `C:\Users\rjokr\Projects\FileManager`
  in Cowork sessions.** Edit files in place there. Pushing is the user's job —
  the session has no GitHub credentials and no `gh`.
- **Ask before adding a dependency.** The dependency list is short on purpose
  and every addition ships inside the installer.
- Every user-visible change gets a `CHANGELOG.md` entry and a version bump.

## Commands

```
python -m venv .venv                    # once
.venv\Scripts\activate
pip install -r requirements.txt
pip install pytest                      # tests only, not shipped
pip install -r packaging/requirements-build.txt   # building an installer

pytest                                  # path, worker and pool checks
python -m app.io.harness --help
python -m app                           # the window

python tools/preview.py --path C:\Windows\System32 --out preview.png
python tools/preview.py --all-themes --out-dir previews
python tools/preview.py --queue --out queue.png       # the queue panel alone
python tools/preview.py --preview-pane --out pane.png # the preview panel, both shapes
python tools/preview.py --grid --cell 128 --out grid.png
python tools/preview.py --viewer image --out viewer.png   # also text, hex
python tools/preview.py --commands --out commands.png    # the commands editor
python tools/preview.py --stale --out stale.png          # a share that stopped answering
python tools/preview.py --type pump --out filter.png     # typing in the listing filters it
python tools/preview.py --tabs 3 --tab-drag --out drag.png  # a tab held over the other pane
python tools/diagnose_network.py        # where Windows keeps a network location

python packaging/build.py               # dist/: the folder, the setup exe, latest.json
python packaging/build.py --skip-installer   # freeze only, no Inno Setup
python packaging/icon.py                # only when the icon itself changes
```

Verifying the io layer against a real share — the four things that matter, in
the order worth trying them:

```
python -m app.io.harness drives                          # enumerate, no probe
python -m app.io.harness resolve S:\Jobs                 # letter, UNC, worker key
python -m app.io.harness list S:\Jobs --timeout 20       # rows, first batch, rate
python -m app.io.harness list S:\Jobs --kill-after 2000  # kill mid-listing
python -m app.io.harness soak S:\Jobs --count 40 --interval 3 --retry
python -m app.io.harness icons S:\Jobs                    # kinds in a folder, and their icons
python -m app.io.harness fileicons "C:\Program Files"     # the icons files carry themselves
python -m app.io.harness folders S:\Jobs --limit 200      # what a chevron drops down
python -m app.io.harness copy S:\Jobs\big D:\scratch --conflict rename
python -m app.io.harness move S:\Jobs\big D:\scratch --cancel-after 50000000
python -m app.io.harness erase S:\Jobs\scratch --cancel-after 200
python -m app.io.harness recycle S:\Jobs\scratch\one.txt
python -m app.io.harness run S:\Jobs compare --other D:\Archive --dry-run
python -m app.io.harness run S:\Jobs terminal            # which program, and where
python -m app.io.harness network                         # connections, letters or not
python -m app.io.harness connect \\tsclient\C            # attach to a share again
python -m app.io.harness space D:\scratch --need 8e9    # would a copy fit
python -m app.io.harness eject E: --check              # is it a USB drive; drop --check to eject
```

The transfer commands run the real engine: the queue, the scan, the conflict
rule and the cancel. `--cancel-after` is the one worth running against a share
-- a cancel part way through a large file must leave the destination without a
partial and the original untouched, and that is not something a screenshot can
show.

Without a share to hand, `stall` covers everything except the network itself by
wedging a worker on purpose. It is the acceptance test for the architecture and
runs anywhere:

```
python -m app.io.harness stall C:\Windows --timeout 3
```

What to look at rather than what to run:

- `list` reports **first batch** separately from **elapsed**. If the two are
  close on a 50k folder the listing is not streaming, whatever the total says.
- `--kill-after` must end in a settled status within a second or two. A hang
  there is the defect this application exists to fix, reproduced in miniature.
- `soak` is the pull-the-cable test: start it, pull the network, watch the
  status go GONE and the volume get marked unreachable, plug back in, and see
  `--retry` bring it back without restarting anything.
- `stall` must report five passes. A failure there is the architecture not
  working, not a flaky test, and nothing downstream is worth building until it
  is green again.

`pytest` bare and `python -m pytest` have to behave the same, and by default
they do not: the interpreter puts the working directory on the path and pytest
does not, so a bare run cannot import `app` at all. `pythonpath = ["."]` in
`pyproject.toml` is what makes the two agree, and the release workflow runs
pytest through `pytest.main` (`tools/run_tests.py`), which reads the same
setting -- so removing that line breaks the build and nothing else.

The workflow goes through `tools/run_tests.py` rather than a bare `pytest`
because on the Windows runner the suite passes and the interpreter then crashes
in DLL teardown on the way out (found in 0.56.2: "pytest returned 0", then an
access violation). The script prints pytest's code and ends the process with
`TerminateProcess`, which runs no teardown. Do not "simplify" it back to
`pytest -q` or `os._exit`; both still run the teardown that crashes.

The tests run anywhere, including off Windows — the session table is injected
rather than read, and a hung worker is reproduced with SIGSTOP. That makes them
the one part of this project that can be checked without the user watching a
window, which is reason enough to keep them passing.

## The rule everything else follows from

**The UI thread never touches the filesystem.** Not for listings, not for sizes,
not for icons, not for drive enumeration, not for a "quick" existence check in a
dialog. Every one of those is a call that a dead SMB share can block for 30-45
seconds, and that block is the single defect this app exists to fix.

Practically, in review terms: if a diff puts `os.`, `pathlib`, `shutil`, or
`win32file` anywhere under `app/ui/`, it is wrong regardless of how harmless the
call looks. The UI asks a worker and renders what comes back.

## Architecture

Three layers, and the boundary between them is the point.

**`app/ui/`** — panes, tabs, dialogs, the widgets. Pure presentation and input.
Talks to `core`, never to `io` directly, never to the filesystem at all.

**`app/core/`** — the custom item model, view state, config, the tab and pane
model. Holds the data the UI renders and mediates between UI and `io`.

**`app/io/`** — every real filesystem call, in separate processes.

- `worker.py` — one process, all real I/O for one volume.
- `pool.py` — spawns, kills and restarts workers, **keyed on resolved server
  name** so `S:\` and `\\server\share\` share a worker rather than hanging
  independently.
- `ops.py` — the copy/move queue, in a process of its own so a stalled transfer
  cannot take the window down and survives the window closing.

Rules that hold across the boundary:

- **One worker process per volume.** Local disks share one; each network server
  gets its own. A hung share means killing that one process: the affected tab
  shows "reconnecting" with a retry, every other tab keeps working.
- **Listings stream.** Rows paint as they arrive, in batches of roughly 1000.
  Nothing waits on a full enumeration.
- **Every operation carries a timeout and a cancel.** No exceptions. An
  operation without one is an incomplete operation, not a simpler one.
- **Drive enumeration is lazy and local.** Never probe drives at startup.
  `WNetGetConnection` reads local session state and does not touch the network.
- **Folders are polled, not watched.** SMB change notification is
  unreliable. `Pane.check` lists the folder in front again on an interval per
  kind of volume, stretched for a slow folder and backed off on failure, and
  reconciles the answer into the model.
- **Qt's view is used; `QFileSystemModel` is not.** The stock model has its own
  network hang behaviour, which is the thing being escaped. Custom model, fed by
  the workers. The view is kept because its virtualisation is free and good.

## Path handling

The environment uses both mapped drive letters and UNC paths, and they are not
interchangeable.

**Resolve internally, display externally.** `WNetGetConnection` maps `S:` to
`\\server\share`. All real work happens in UNC; the display form is a per-tab
preference. This is what lets a reconnect succeed after the drive letter's
session has died — the UNC was retained, so there is still something to
reconnect to.

Anything that keys on a path — the worker pool, caches, the operation queue —
keys on the **resolved** form. Keying on the displayed form gives two entries
for one server that then hang separately.

## Performance

The worst case is 5,000 to 50,000 files in one folder, over SMB.

- **`os.scandir`, never `os.stat`.** On Windows, `DirEntry` carries size, mtime
  and attributes from the directory enumeration itself, so a full 50k listing
  with every column is one pass and zero extra syscalls. A per-row `stat()` is
  50,000 SMB round trips — under a second becomes over a minute. Treat an
  introduced `stat()` in a listing path as a bug, not a style question.
- **Icons, folder sizes, and anything requiring the file to be opened stay
  lazy.** They are requested for visible rows and cached.
- **Sort and filter run on a plain Python list in the model.** That stays under
  100ms at 50k. Do not reach for a proxy model that re-queries.

## Look and feel

The three apps share a design system. Redline PDF is the source of truth
(`src/css/app.css` in that repo); DWG Viewer ported it to Qt; this app ports the
same thing. The goal is that someone who uses two of them recognises the third.

**Three independent axes: theme, accent, density.** They are kept independent on
purpose. A theme sets the greys. The accent sets one colour. The density sets the
chrome metrics. Anything that mixes them — a theme that hardcodes a colour, a
density that also shifts a hue — multiplies the combinations and half of them
look wrong.

**Default: dark theme, Drafting blue accent, normal density.** Redline PDF
defaults to its redline red; the blue is this family's non-markup accent and
matches DWG Viewer.

### Tokens

Dark theme (the default set):

```
bg_0   #101216   app backdrop
bg_1   #171a20   chrome (toolbar, tab strip, status bar)
bg_2   #1d2128   raised chrome (pane background, dialogs)
bg_3   #252a33   hover
bg_4   #2f3540   active / strong borders
line   #2a2f38
line_soft #22262d
txt_0  #e7ebf2   primary text
txt_1  #aab3c0   secondary
txt_2  #79828f   muted
info   #4aa8ff    good #46c98b    warn #f2c14e    sel #4aa8ff
radius 7px        radius_sm 5px
font   "Segoe UI", Inter, system-ui, sans-serif
mono   "Cascadia Mono", Consolas, monospace
```

The other four themes — **light**, **warm paper**, **blueprint**, **high
contrast** — restate the greys only, exactly as in Redline PDF's `app.css`. Port
those values verbatim rather than re-deriving them; the family look depends on
them being the same numbers.

0.48 added six themes of this application's own -- graphite, control room,
phosphor, dusk, frost, ink -- which also restate the greys and nothing else;
`LIGHT_THEMES` says which are light. Font (`FONTS`) and corners (`CORNERS`)
are choices beside the three axes, not part of a theme: Phosphor does not set
a monospace font and Ink does not set square corners, they are only suggested
in Options. `core/themeswitch.py` decides the theme actually drawn when it
follows Windows or the clock; anything that needs "the current theme" asks
the window's `_theme_shown`, never `config["theme"]` directly. The glass looks
(0.50, `window.glass`) change the DWM material and, for frosted, the panes'
own ground (`pane_bg`); the solid fallback rules in `core/backdrop.py` still
decide whether there is glass at all.

Accents are **channel triples, not hex**, because every tint is derived from
them:

```
redline  255, 91, 74      amber  242, 165, 60     field green  70, 201, 139
cyan      54, 191, 210    drafting blue  74, 145, 255    violet  154, 122, 255
```

Derived tints: `soft` at alpha .14, `wash` at .17, `line` at .45, `glow` at .8.
`dim` is the accent mixed 70% with black, `text` mixed 74% with white.

Density metrics, sized for a file list rather than a document canvas:

```
             compact   normal   large
ui_font        12px    13px     14.5px
toolbar_h      30px    34px     38px
row_h          20px    22px     26px      list row
tab_h          26px    30px     34px
status_h       22px    26px     30px
sidebar_w     238px   268px    304px
button_h       26px    30px     34px
```

Row height matters more here than anywhere in the other two apps: this is the
thing being looked at 50,000 times.

### Porting the system to Qt

QSS has no custom properties and no `color-mix`. Do not try to fake them.

- **`app/theme/` owns a token dictionary in Python** — one dict per theme, one
  triple per accent, one dict per density — and renders a QSS **template** by
  substitution. Derived tints are computed in Python (`rgba(74, 145, 255, 0.14)`
  written out literally into the generated sheet).
- **Changing theme, accent or density re-renders the sheet and re-applies it**
  to the app. That is the whole mechanism; there is no partial update path.
- **No literal colour anywhere outside `app/theme/`.** A hardcoded `#1d2128` in
  a widget is a spot that stops following the theme, which reads to the user as
  a picker that half works. If a check script gets written, this is the first
  thing it should check — Redline PDF's `test/verify.js` fails the build on a
  literal accent, and that rule has earned its keep.
- **Selection, hover and focus come from the accent**, not from Qt's platform
  palette. Set the palette explicitly; the default Windows blue does not belong
  here.
- Semantic colours that must agree with something else (a conflict marker, a
  diff colour in a future compare view) do **not** follow the accent. They stay
  fixed and stay named, so nobody tidies them into the accent later.

## Keys

The Norton keymap, which is what Double Commander uses and what the user's
hands already know. They are handled by the pane rather than as window
shortcuts, because a window shortcut on Delete takes the key away from the path
bar and the filter box -- and backspacing over a typo would start deleting
files.

```
F2   rename                F5   copy to the other pane
F7   new folder            F6   move to the other pane
F8   delete (Recycle Bin)  Del  the same; Shift+Del is permanent
Ins  mark and move down    Tab  the other pane
Ctrl+R  refresh            Ctrl+Shift+R  reconnect the share, then re-list
Ctrl+F  filter             Ctrl+L  edit the path
Ctrl+J  the job queue     Ctrl+D  save this folder as a favourite
Ctrl+U  swap panes         Ctrl+Shift+M  other pane comes here
Ctrl+Shift+O  one pane: the inactive one hidden, Tab shows it (0.65)
Ctrl+K  the command palette: every menu command, saved and recent folders,
the folders here, or a typed path (0.28)
Ctrl+,  Options: every setting, applied as it is changed (0.33)
Alt+Ins  the marked files into the basket (0.38)
Ctrl+Alt+1 .. Ctrl+Alt+9  open a saved workspace (0.38)
Ctrl+Alt+C  copy the path under the cursor as UNC (0.40)
Ctrl+M  rename the marked rows by a rule, previewed (0.40)
Alt+F7  search, and Find duplicates beside it on the Tools menu (0.42)
Ctrl+Z  undo the last rename, new folder, copy or move (0.44)
Shift+F5  duplicate the row here, named for today
Ctrl+Shift+F5  Duplicate Logix: the same, and inside the copy the names with
        the old day take the new one and `.BAK` backups are left out (0.59)
Alt+Left / Alt+Right  back, forward -- and the two side buttons on the mouse,
which walk the history of the tab in the pane the pointer is over (0.17)
Ctrl+B  the navigation rail
F3   view the file under the cursor
Ctrl+P  the preview pane      Ctrl+Shift+P  the thumbnail grid
Ctrl+Q  quick view: the other pane shows the file under the cursor (0.52);
        Tab into it to zoom, Tab or Esc back. Quit is Alt+F4
Shift+F4  quick edit: the other pane edits the text file under the cursor
        (0.64); Ctrl+S saves, Esc back to the list, Tab back in. From quick
        view it switches over; Ctrl+Q switches back

External commands, which are a table rather than code (0.17)
F9   PowerShell here       Shift+F9  Command prompt here
Ctrl+F9  Windows Terminal  F4        Edit
Ctrl+Shift+F9  PowerShell here as administrator (0.63); Shift on a Tools
        menu entry runs any row as administrator once
Ctrl+F2  compare the two panes with the tool  Alt+F2  compare the marked files
-- one marked in each pane, or two in this one (`%C`, 0.29.13)
Ctrl+Shift+F2  compare the panes here, marking what differs
Every one of those is a row in `commands` and can be re-keyed or removed. The
keys are the pane's, matched against the table before the built-in function
keys -- which is what lets Ctrl+F2 be a command while F2 stays rename.

The listing's header (0.18)
drag any divider  including the name's, and it is remembered per pane
double click a divider  fit that column to the rows on screen, not to all of
them -- `ResizeToContents` measures every row and this application does not
right click the header  fit them all, reset the widths, hide a column
since 0.47 a drag or double click is taken `GRAB_ZONE` pixels either side of
an edge -- `SortHeader` moves the event onto the edge before Qt sees it, and
carries the same shift through the drag so the column does not jump

The rail and the path bar
click a place, a drive, a network location, a saved folder  the pane that has
the keyboard goes
middle click  the same, in a tab behind
click a heading  fold that section     right click a drive  measure it,
reconnect it
right click the Network heading  add a location, refresh the list
right click a network location  reconnect it, save it as a favourite, or
remove a saved one
click a chevron in the path bar  the folders inside the crumb on its left

Tabs
Ctrl+T  new                Ctrl+W  close
Ctrl+Shift+T  duplicate    Ctrl+Shift+W  close the others
Ctrl+Tab / Ctrl+Shift+Tab  next, previous
Alt+1 .. Alt+9  by number  Ctrl+Shift+L  lock this one
Ctrl+Enter  the folder under the cursor, in a new tab
middle click  a folder in a tab behind; a tab in the strip, closed
double click  the empty part of the strip, a new tab
drag a tab onto the other pane  it moves there; Ctrl leaves a copy (0.64)

Dragging (0.29.13)
drag rows onto the other pane or a folder  copy there, after the F5 prompt
hold Ctrl when letting go  move instead -- the reverse of Explorer, on purpose
onto `..`  into the folder above

Favorites
Ctrl+D  save this folder    Ctrl+1 .. Ctrl+9  go to the first nine
click a bar button  go there     middle click  go there in a new tab
right click one in the rail  move it to a group, reorder it, remove it

In the viewer
arrows  the next file, the previous one   Home / End  the first, the last
+ / -  zoom      0 or 1  one to one      F  fit      Esc  close
PgUp / PgDn  the pages of a document

Finding and marking
type a name  filter the listing to names containing it (0.57); the keyboard
stays on the rows and the cursor goes to the first match. Space joins once
something is typed. Backspace shortens it and closes it when empty, never
going up a folder while it is open. Esc clears it with the cursor left on the
same file; leaving the folder clears it too. Jump-to-name and Ctrl+G went in
0.57
Space   count what is under the marked folders -- or, with Space set to
        peek (0.36, off by default), open the peek card on a file under the
        cursor; Up/Down step it, Space/Esc close, Enter opens, F3 the viewer
Ctrl+Shift+Space  count every folder in the listing
Num +   select a group     Num -   unselect a group     Num *  invert
Alt+Num +/-  the rest of the files of this kind
Ctrl+A / Ctrl+Shift+A  all, none
Ctrl+= / Ctrl+- / Ctrl+8  the group keys on a keyboard with no pad
```

The selection and search keys are the pane's for the same reason the function
keys are. `Ctrl+A` as a window shortcut takes select-all away from the path bar
and the filter box; a bare `+` is either the keypad key or a character being
typed into the filter, and only the widget holding the filter can tell
those apart -- it does it by insisting the keypad ones carry `KeypadModifier`.
Two of them have to be intercepted *before* the view rather than allowed to
bubble to the pane: `QAbstractItemView` answers a printable key with its own
`keyboardSearch` and `Space` by toggling the selection.

## Conventions

- Python 3.11+, 4-space indent, type hints on anything crossing a module
  boundary. A short module docstring at the top of each file explaining *why* it
  exists, not what it contains.
- **UI and IO never share objects.** Everything crossing the process boundary is
  a plain picklable dataclass or dict. No `Path`, no Qt types, no open handles.
- **Worker replies carry a request id and are idempotent.** A tab that navigated
  away must be able to drop a late reply without special-casing.
- **Every worker call returns an envelope**, success or failure both — the caller
  never gets a bare value it has to guess about, and a timeout is a normal result
  rather than an exception path.
- **Qt signals for UI-to-core, queues for core-to-IO.** Do not let a Qt signal
  cross the process boundary.
- New settings go through the config module with a default; never read a raw key.
- **A setting somebody would change goes in `core/options.py` as well** (0.33),
  and anything that changes how the window looks or behaves on its own arrives
  with a row there -- the user's rule: a lot of this should be a choice, not
  forced on. `MainWindow.apply_setting` is the one place a change is applied,
  for the Options dialog and the View menu alike; a key whose change has to
  reach something already on screen gets an entry in `_appliers`, and one read
  where it is used needs nothing. `options.check()` is what the test runs, so
  a row naming a key that does not exist fails the build rather than the
  dialog.

## Things that will bite you

- **A killed worker leaves in-flight operations orphaned.** Whatever restarts the
  worker also has to fail the outstanding requests, or a tab waits forever on a
  reply that will never come. Restart and re-request; do not resume.
- **A delete is a job, not a request.** Del and Shift+Del go into the queue in
  `app/io/ops.py`, not to a worker, and the reason is the deadline: a recycle
  of 30,000 files on a share ran past `timeout.delete`, so the pane reported a
  failure while the shell carried on deleting. `Op.DELETE` still exists and is
  still the worker's own handler -- it is what the elevated retry runs and what
  `harness delete` exercises -- and the queue's recycle calls that same handler
  rather than carrying a copy of it. **There must never be two implementations
  of a destructive operation**, which is also why `Pane.delete` does nothing at
  all when there is no queue rather than falling back to the worker.

  The two deletes are separate job kinds because they behave differently and
  the UI has to say so: a recycle is one uninterruptible shell call (one call
  is what makes one undo), and an erase is a walk this application drives, so
  it pauses, cancels and counts items. `JobState.interruptible` is what the
  panel greys its buttons off, and it is False only while such a step is
  actually running.
- **Copy/move is where hobby file managers fall over,** and the hard part was
  never the copying. `app/io/ops.py` has the queue -- pause, resume, cancel,
  conflict rules with an answer that applies to the rest, bounded retry on a
  locked file, timestamps and attributes preserved. Two invariants in there are
  not negotiable and are the reason it can be trusted with somebody's files:
  **every file is written beside its target and renamed onto it**, so nothing
  half-written ever wears the real name; and **a move deletes its source only
  after the copy is verified by size**. Anything added to that module keeps
  both. Since 0.29.14 the bytes move by `CopyFileEx`, with the checkpoint in
  its progress routine; the Python loop is what runs off Windows and under
  `harness copy --loop`. Anything that goes back to reading and writing in
  Python on Windows gives up the pipelining, and on a share that is most of
  the speed.
- **A failure the queue can retry says where it was going.** Since 0.30 a
  `FAILED_ITEM` from a copy or move carries `source` and `into` -- the full
  path and the folder it would have landed in -- and `Job.into` lets one job
  send each source to its own folder, which is how a retry puts a file back
  three folders down rather than at the top of the destination. Only failures
  where running the same item again is the whole remedy carry `source`
  (`ops._retryable`); anything added that reports a failure decides that
  first.
- **The job history is written by the ops process, not the window.** Each
  DONE carries its `history` entry and the runner appends it to
  `history.jsonl` beside the settings; the window reads the file once at
  startup, the settings file's exception for the settings file's reason. A
  `Runner` built without `history_path` writes nothing, which is what keeps
  the tests out of the user's profile.
- **Destructive operations need a confirmed target before anything moves.** The
  app never picks a destination on its own and never reports what it did after
  the fact.
- **The context menu runs somebody else's code, so it runs in its own
  process.** `app/io/menu.py` builds the `IContextMenu`, walks the `HMENU`
  into plain items and invokes by id; the window draws its own menu from
  those. Two rules in there are not negotiable: an id is only ever used with
  the token it arrived with, because the next menu numbers its commands the
  same way; and the menu is released after an invoke or a dismissal, because a
  live `IContextMenu` keeps a third-party DLL — and sometimes the folder —
  open. Never build one in the window's process, whatever it would simplify.
- **Do not queue anything behind an invoke.** A verb that opens a dialog holds
  the host until a person answers it. A menu request queued behind that dialog
  expires, the watchdog reads the host as wedged, and killing it closes their
  dialog. `core/menu.py` refuses to ask while a command is open, and
  `timeout.menu_invoke` is hours rather than seconds for the same reason.
- **Elevation is one operation, never the application.** `app/io/elevate.py`
  writes a plan, starts one process with the `runas` verb, and that process
  runs the *worker's own handler* and exits. Only `elevate.ACTIONS` may be
  elevated and the check is made on both sides. A copy of an operation that
  only runs when elevated is a copy that is only tested when elevated.
- **Overlays are the one exception to the rule below, and are bounded by
  hand.** A badge is a fact about a file, so `Op.OVERLAY` carries a path and
  goes to that file's own volume. What keeps it affordable is bookkeeping:
  the rows on screen rather than the folder, one request per folder, a short
  deadline, one picture per badge-on-a-kind, and the answers dropped when the
  folder is listed again. Anything added there keeps all five.
- **A mouse button nothing claims is a mouse button Qt drops.** The side
  buttons did nothing until 0.17 -- not because the history was missing, but
  because no widget in Qt answers `BackButton` by itself and nothing here was
  listening. Two things the fix has to keep: the **press** is swallowed as well
  as the release, because `QAbstractItemView` reads an unknown button as a
  click on a row and clears the selection; and the handler **claims the pane**,
  because a side button does not move the focus the way a click on a row does,
  so without it a thumb press over the inactive pane would walk that pane while
  every keystroke still went to the other one.
- **Qt places a popup once, and this application changes menus after showing
  them.** The context menu opens with the app's own verbs and the shell's
  arrive a moment later -- and a visible `QMenu` grows downwards from where it
  already is, with no second look at the screen, so one opened near the bottom
  had its new entries off the edge and unreachable. Anything here that adds to
  a menu, a tooltip or a popup *after* it is on screen has to place it again:
  `fit_popup` is the rule and `_place_menu` is the caller. The rule itself is a
  pure function on purpose -- showing a real popup needs a screen, a grab and a
  window manager, while deciding where it goes is four comparisons, and the
  four comparisons are where the bug was.
- **`Stretch` is not a column somebody can drag, and `ResizeToContents` is not
  a measurement this application can afford.** Both were in the listing's
  header until 0.18 and between them they made the columns unchangeable: the
  name had no handle, and the fallback everybody reaches for instead would
  measure all 50,000 rows for one double click. Every section is `Interactive`
  now, the name is given the slack only while nothing has been dragged, and
  fitting measures the rows on screen. **A width is view state, not model
  state** -- laying the columns out again on every `setModel` is what used to
  throw away every drag on a tab switch, and `_sync_current` now reapplies only
  which columns are hidden, because that part `setModel` really does reset.
- **A drop is a transfer, so it goes through the prompt.** Since 0.29.13
  both views are `DragDrop`, and the pane's filter on each viewport answers
  every drag event before the view sees one -- the view's own handling would
  call `dropMimeData` on the model, which is a file write decided with nothing
  confirmed. Only drags carrying `drops.DRAG_FORMAT` are taken, the drag still
  offers Qt a copy and nothing else (so Explorer cannot move files out from
  under a listing), and Ctrl is read by the pane rather than negotiated with
  Qt. A drop that skipped `TransferPrompt` would be the first path from a
  gesture to a written file that no dialog saw.
- **Name prompts are file-name prompts unless told otherwise.** `ask_name`
  refuses `\ / : * ? " < > |` by default, which is right for a folder and
  wrong for a favourite, a group or a typed `\\server\share` -- for which
  it made OK grey on the first keystroke until 0.29.13. Anything that is a
  label rather than a name on disk passes `filename=False`.
- **A control that takes no focus is invisible to the active-pane rule.**
  Every borderless control in a pane is `NoFocus` so the listing keeps the
  keyboard, and the window works out the active pane from
  `QApplication.focusChanged` -- so a control that never takes focus is a
  control the window cannot see being used, and clicking it in the *inactive*
  pane walks that pane while every keystroke still goes to the other one.
  `PaneWidget._claim` is what answers it, and **every control added to a pane
  from now on has to call it.** Since 0.29.13 the window also watches every
  mouse press at the application and makes the pane it lands in active, then
  moves the keyboard there unless the press focused something in that pane
  itself -- which is what finally covered the tab strip, where `_claim` was
  never wired. `_claim` stays: it is what a signal-driven test exercises.
  The navigation rail is the deliberate exception and inverts the rule: it is not in a pane, so it claims nothing,
  takes no focus anywhere, and goes to whichever pane already had the
  keyboard. A rail that took focus would leave the *next* click going wherever
  the last one left things.
- **Anything the rail can open is an opened volume, so it is asked for by
  hand.** A drive capacity meter is `disk_usage`, which on a mapped drive
  whose server has gone is the block this application exists to escape. Only
  local fixed disks are measured without somebody asking (`capacity.AUTOMATIC`
  is the whole filter), a failure is remembered as a failure rather than
  re-asked on every redraw, and no place in the rail is ever checked for
  existence -- five `isdir` calls at startup is the startup probe with a
  different name.
- **Share health pings only what a pane has been to.** Since 0.37
  `core/health.py` stats the root of each share a pane has shown this
  session, one request per share at a time, under a five-second deadline,
  on an interval that is a setting. It learns which shares exist *only*
  from `Pane.pathChanged` -- never from the rail, the saved locations or the
  drive list -- and that is what keeps it on the right side of the rule
  above. Anything added to it keeps both halves.
- **Labels live in the settings, not in the files.** 0.38's colour labels
  and notes are keyed by full path in `config["labels"]`. An alternate data
  stream would travel with the file, and was the first design -- but reading
  one per row is the per-row open the listing path forbids, and writing one
  bumps the file's modified time on the servers this is used against, which
  would make a labelled drawing newer to sync and to the Age column. A rename
  made here carries the label (`Labels.moved`); one made elsewhere does not.
- **One window is a named pipe, and the pipe is only a messenger.** Since
  0.40 the first process owns `\\.\pipe\FileManager.<user>`, claimed with
  FILE_FLAG_FIRST_PIPE_INSTANCE so exactly one can (`app/io/instance.py`); a
  later start writes the folder it was given and exits. The pipe is read on a
  daemon thread that does nothing but decode a message and emit a queued
  signal: it never touches the window or the filesystem, and the folder goes
  through `open_tab` like any other. The next pipe instance is created before
  the current one is closed, so a start arriving in between never finds no
  pipe and opens a second window. Explorer's command line splits `"C:\"` into
  `C:"`; `clean_folder` is why a drive right-clicked opens that drive.
- **An archive is a folder only for reading.** Since 0.41 a path such as
  `S:\Jobs\export.zip\HMI\a.mer` is inside an archive, found by name
  (`app/io/archive.py`, `split`) and confirmed with one `isfile` in the worker
  -- a folder called `backup.zip` stays a folder. The worker answers LIST,
  FOLDERS, DIR_SIZE, WALK, PREVIEW, THUMBNAIL, OPEN and STAT from the archive's
  index (read once, cached per process by path, size and mtime), refuses
  MKDIR, RENAME, RENAME_MANY and DELETE, and answers FREE_SPACE and RUN for
  the folder the archive is in. The engine copies *out* of one as extraction
  (`Item.member`, still written beside and renamed onto the target) and
  refuses every move out and every write in. Three rules to keep: **a member
  name that is absolute, has a drive or a `..` is never indexed**, because the
  engine joins these names onto a real destination; **`a.zip` is the file and
  `a.zip\` is its contents** (`archive.inside`), which is how F5 on the zip
  row still copies the zip; and the UI's read-only refusals are courtesy only
  -- `Pane.in_archive` is by name, and the worker and the engine are the rule.
  Since 0.51 `.7z` and `.rar` are read through the *installed* 7-Zip
  (`archive.seven_zip`), never a bundled one: `7z l -slt` builds the same
  index and `7z e -so` streams a member into the same `extract`. Every run
  closes stdin and passes `-p` (an encrypted archive must fail, never prompt
  where nobody can see), carries the caller's deadline, and passes `-spd` so
  a member name is never a wildcard. `extract` checks the byte count and the
  exit code before the partial can be renamed into place.
- **A search is a walk with a filter, and its results are a flat view.**
  Since 0.42 `Op.WALK` takes `args["search"]` (`app/io/search.py` reads it)
  and keeps only what matches, in the worker, so matches stream into a tab
  that is an ordinary flat view with `Tab.search` set -- which is why every
  operation already works on the results and no second results model exists.
  Reading contents keeps the walk's promises: `beat` is called between 1 MB
  blocks so a cancel reaches the middle of a file and the watchdog hears a
  busy worker rather than a stuck one, and files over `max_read` are not read.
  `args["duplicates"]` is the same walk in three passes -- size, the first
  64 KB, then the whole file only where the first two agree -- and sends each
  set as soon as it is confirmed.
- **The folder map is a walk and a layout, nothing else.** Since 0.42
  `core/foldermap.py` sends one `Op.WALK` to the folder's worker and keeps
  `(path, size)` per file; `core/treemap.py` (pure, tested) builds the tree
  once the walk ends and lays it out squarified; `ui/foldermap.py` paints it
  from the theme's `kind_*` tokens. No second scanner, and nothing in the
  worker knows the map exists.
- **Passwords pass through; they are never kept.** Since 0.43 a reconnect
  that fails for an account reason offers `ui/credentials.py`; the password
  travels in that one `Op.CONNECT` request's args to `paths.connect` and is
  gone. Remembering it is Windows' job (`win32cred.CredWrite`, only after the
  connection worked). It must never reach the settings, a status line, the
  diagnostics ring (`core/diagnostics.py`, which also reports the user's own
  folders and labels by count only) or a log.
- **Undo only what this application certainly made.** Since 0.44
  `core/undo.py` records renames, new folders and transfer jobs, and
  `for_job` refuses any job that skipped, failed, was cancelled, met a
  conflict (`JobState.conflicts`) or ran under a rule other than ask --
  after any of those, the names at the destination are not all copies made
  here, and undoing a copy recycles them. Every undo is an ordinary operation
  behind a confirmation, and jobs an undo starts are not recorded again.
- **Rename several is a plan, then one request.** `core/renamer.py` decides
  every new name and refuses the bad ones before anything runs; `plan` sends a
  name that another row is about to take through a temporary name first; and
  `Op.RENAME_MANY` runs the whole plan in the folder's worker, stopping at the
  first failure and **reversing what it had done**. Two rules to keep: the
  worker checks every name with `is_bare_name` before the first rename, so a
  bad plan is refused whole rather than half run; and nothing here renames by
  row -- the dialog is given names, and the pane checks they are all still in
  the folder after it closes.
- **A folder's sort is remembered from a click, never from code.** Since 0.40
  `core/sorts.py` keeps an order per folder, and it is recorded only on the
  header's `sectionClicked` -- `sortIndicatorChanged` also fires when a tab
  switch or a remembered order sets the indicator, and remembering those would
  pin every folder visited to whatever the last one was. The order is set on
  the model *before* the listing starts (`ListingModel.set_sort`), and the
  indicator is then moved with the header's signals blocked, so a folder is
  sorted once as its rows arrive rather than again on the way in.
- **Git is asked, never parsed.** `app/io/gitstatus.py` runs `git status
  --porcelain -z -b` in the volume's side lane, local volumes only, once per
  folder shown and at most every `REFRESH` seconds (`core/gitmarks.py`). The
  index format is git's business; reading `.git` here would be wrong on the
  next version of it.
- **A breadcrumb chevron is a scan, not chrome.** `Op.FOLDERS` is capped in
  the worker rather than sliced by the caller, so a chevron on a 50,000-row
  folder costs two hundred names -- which also means past the cap the names
  are the ones the folder handed over first and not the first alphabetically,
  and the menu says so. One is outstanding at a time and a second chevron
  cancels the first *at the worker*: an abandoned scan still holds the volume
  the next one wants.
- **Icons are asked for by kind, never by row.** `SHGFI_USEFILEATTRIBUTES` is
  what makes them safe: the shell answers from the extension alone and does
  not go near the path, so the request goes to the local worker and cannot be
  stuck behind the share being listed. An icon request that carries a path is
  a 50,000-round-trip listing waiting to happen, and `_shell_icon` refuses
  one. Reading the icon out of an executable or a shortcut is the exception,
  and has to be a per-path request against that file's own volume.
- **That exception is `Op.FILE_ICON`, and its bound is the kind list.**
  `SELF_ICON_KINDS` in `protocol.py` is what makes reading a file for its
  picture affordable: a folder of drawings matches none of it and sends
  nothing, so the ordinary case costs what it did before this existed. Both
  ends check it, for `elevate.ACTIONS`' reason. Everything else about it is
  the overlays' bookkeeping -- the rows on screen, one request per folder, a
  short deadline, one picture per distinct picture -- with one difference:
  the answers are keyed on the row's own mtime and size rather than dropped
  when the folder is listed again, because an icon cannot change unless the
  file does. Adding a kind to that set is a decision about cost, not a
  formatting change; `.dll` is left out deliberately and says why.
- **A preview opens a file, so the whole feature is off until somebody asks.**
  `app/io/decode.py` is one ladder read by three surfaces, and the only thing
  keeping it affordable is that nothing asks it anything by default: the
  preview pane is closed, the grid is a view somebody switches to, and F3 is a
  key somebody presses. A listing in the normal view sends nothing, so a folder
  of 50,000 drawings costs what it cost before this existed. **Anything that
  makes a preview happen without a person asking for it is the mistake to
  refuse**, however convenient -- a thumbnail in the listing's icon column, a
  preview on hover, a decode "warmed up" while the folder is idle.

  Past that, the three bounds are the ones the overlays and the file icons
  already use, plus one each of their own.

  - **The pictures are scaled in the worker, before the process boundary.** A
    6,000-pixel photograph is forty megabytes of pixels and about ninety
    kilobytes at the size a pane can show it, and `QImageReader.setScaledSize`
    before `read` means the large version never exists. This is most of the
    cost of the feature and it is one call; a change that scales after the
    boundary instead will pass every test and be thirty times slower.
  - **The preview pane is debounced and one outstanding at a time,** and the
    abandoned one is cancelled *at the worker* -- the breadcrumb chevron's
    rule, for the same reason: an abandoned decode still holds the volume the
    next row wants. One `Previews` for the window, not one per pane.
  - **The grid's bound is `draws_a_thumbnail`,** the way FILE_ICON's is
    `carries_own_icon`. Text is deliberately not a thumbnail: ninety cells of
    grey lines at 128 pixels are ninety identical squares, and the icon for the
    kind says more in less space.
  - **Qt is imported inside the functions that need it, never at module
    level.** `worker.py` imports `decode.py`, and `worker.py` is spawned once
    per volume -- an unconditional PySide6 import would put fifty megabytes and
    a fifth of a second into every worker including the ones that only list
    folders.
  - **The shell thumbnail rung runs in the volume's worker, not in a host.**
    Deliberately unlike the context menu, and the line is whether anything is
    held across a person's decision: a menu keeps a live `IContextMenu` and a
    third-party DLL loaded until somebody clicks, and a thumbnail provider is
    one call in and pixels out. `Op.OVERLAY` and `Op.FILE_ICON` already load
    third-party shell code in that process on exactly that reasoning. A host
    would buy isolation from a hang and cost a wedged file on one share taking
    thumbnails down for every volume, which for a grid of a hundred cells is
    the worse trade.
- **Logix exports are read twice, on purpose.** The preview's summary
  (`logix.summarise`, 0.36 and 0.53) keeps counters and a handful of names and
  throws the logic away, because it runs on every cursor move in quick view.
  The F3 browser (0.55) needs the logic, so `Op.LOGIX` loads every rung and
  structured-text line once (`logix.load`), keeps that one export in the
  worker, and answers outline, routine and search from it; it runs in the
  side lane like PREVIEW. `core/ladder.py` reads a rung's neutral text into
  series and branches and returns None for anything it does not understand,
  and `ui/ladderview.py` then shows the text rather than guess at a drawing.
  The card (`ui/logixcard.py`) draws only what `core/logixview.py` works out
  from the summary.
- **A command that starts a program is a worker op, and the working directory
  is why.** `Op.RUN` looks like something the window could do with three lines
  of `subprocess` -- and a child process inherits its parent's working
  directory, so a terminal opened in a folder on a share would hold that folder
  open for as long as somebody left the terminal running. Finding the
  executable is a read as well. Both belong in the volume's worker, and the
  reply says the process exists rather than waiting for it to finish: waiting
  would hold every listing on that volume for the life of an editor.
- **A started program gets a console of its own, and an elevated one is
  told its folder.** Until 0.63 `Op.RUN` used `DETACHED_PROCESS`, which gives
  a console program no console: PowerShell started, ran unseen and exited,
  and the status line said "started". It is `CREATE_NEW_CONSOLE` now, and no
  new process group, because that switches Ctrl+C off inside the terminal.
  A row with `admin` (or Shift on the Tools menu) goes through
  `ShellExecuteEx` with `runas` in the same worker -- the *program* is
  elevated, never this application, so `elevate.ACTIONS` does not apply and
  the consent prompt is the check. The request's deadline carries
  `CONSENT_GRACE` because the call returns only once the prompt is
  answered. `elevated_command` passes the folder as UNC (no mapped letters
  in the elevated session) and puts it into the arguments of the three
  shipped terminals when the row has none, because an elevated cmd opens in
  System32 whatever folder it is handed.
- **The command table is not allowed to take a key the pane already answers.**
  `commands.RESERVED` is that list and `shortcut_refusal` is where it is
  enforced, in the editor, while somebody can still see what they pressed. A
  row that took F5 would be a copy key that silently stopped copying, and
  nothing about pressing it once would say why. Adding a key to this
  application from now on means adding it to that set in the same commit.
- **A path past 260 characters needs the `\\?\` prefix, and the shell refuses
  that prefix.** Both halves are load-bearing. Without it the file calls fail
  on a folder that is plainly there -- `os.scandir` says "The system cannot
  find the path specified", so a length arrives disguised as a bug in whatever
  reached it first. With it in the wrong place, `SHFileOperation`,
  `SHGetFileInfo`, `IContextMenu`, `ShellExecuteEx` and the thumbnail provider
  fail or come back empty, and a delete that silently did nothing is the worst
  possible way to find that out. So `paths.api` is applied at the **file**
  calls -- scandir, stat, open, mkdir, rename, remove, disk_usage -- and
  nowhere else: never on the way to the shell, never on a worker key, never on
  anything the window draws. It is idempotent, so a path built out of one that
  has already been through it costs nothing to pass again.
  `paths.EXTENDED_PATHS` is what makes the whole of it testable off Windows.
- **A transfer that will not fit is refused before it starts, and the
  arithmetic is deliberately naive.** The total is what would be written into
  an empty folder: finding out which items merely overwrite something is one
  `exists` per file, which on a share is the fifty thousand round trips the
  listing path exists to avoid. So a copy onto files that are already there can
  be refused on a total it would not really have needed -- the same false
  positive Explorer has, for the same reason. The other half matters more: a
  destination that **will not say** how much room it has proceeds. An unknown
  is not a refusal.
- **A destructive op is a folder plus names, and a name that is not a name
  escapes it.** `Op.DELETE` and `Op.MENU` take `path` and `args["names"]`, and
  `os.path.join(folder, name)` **discards the folder** the moment the name is
  absolute -- so an unchecked name there is not the wrong file in that folder,
  it is a file somewhere else on the machine. In ordinary use the names come
  from a listing and this cannot happen; the request that does not come from a
  listing is the elevation plan, which is a file in `%TEMP%` that anything
  running as this user can rewrite between `write_plan` and the elevated read.
  `paths.is_bare_name` is the rule, both ends check it for `elevate.ACTIONS`'
  reason, and `plan_for` checks too so no consent prompt is ever raised for
  one -- a prompt saying "File Manager" is a prompt answered by reflex.
  It is deliberately **narrower** than the character list `rename` refuses:
  that one is asking whether Windows would accept a new name, this one is
  asking whether the folder is escaped, and a file a POSIX client put on a
  share under a name Windows would not allow still has to be deletable. Any
  new op taking a list of names makes the same check.
- **`excludes` in the spec keeps out modules; the plugins drag the libraries
  in behind them.** The two are collected by different routes, which is how a
  build whose spec excluded QtQuick and QtQml twice over still shipped 13 MB
  of QML runtime: `qtvirtualkeyboardplugin.dll` is collected because it lives
  in `plugins/platforminputcontexts`, and everything it links to comes with
  it. So dropping a Qt library means filtering `analysis.binaries` and
  `analysis.datas` after `Analysis`, and the entry that matters is usually the
  plugin rather than the library. `packaging/trim.py` is that filter, kept as
  a module rather than spec code so the string comparison -- which is where
  the mistake would be -- is tested without a four-minute Windows build.
  **Read what the application does, not what the spec excludes**, before
  adding to it: `QtPdf` is excluded as a module and `.pdf` is a previewable
  kind, so Qt6Pdf and its image plugin have to stay, and `ui/glyphs.py` saying
  it needs no QtSvg is about the chrome rather than about the previewer. Both
  were on the list while it was written and came off after a look. The test
  pins each kept file against the feature it is there for, which is what a
  later pass reading only the exclusions would otherwise remove again.
- **Replacing Explorer is only half supported by Windows.** Registering a
  Directory verb mostly works; Win+E needs a key remap. Do not promise more.
- **`GetLogicalDrives` reports letters, and not everything reachable has one.**
  A Hyper-V or Remote Desktop redirected share is `\\tsclient\C` with no
  letter anywhere, so a sidebar built from the drive bitmask cannot show it --
  which is exactly what was reported from a VM in 0.19, and the path layer was
  innocent the whole time. `Op.NETWORK` reads the redirector's table of
  *current connections* instead, which is local and probes nothing.
  **`RESOURCE_GLOBALNET` is the call to keep out of this application**: asking
  what exists on the network is a real round trip through the browser service,
  and it is how a file manager comes to hang while drawing its sidebar.
  `tools/diagnose_network.py` is allowed to make it, because a diagnostic
  somebody runs on purpose may wait where a sidebar may not.
- **An empty answer and a failed call are not the same answer.**
  `paths.connections()` originally swallowed every failure into an empty list,
  and the first run of 0.19 on the machine it was written for reported no
  connections -- with no way to tell whether the enumeration had even worked.
  Anything here that returns "nothing" from a call that can fail says *why* it
  is empty, and the surface that draws it shows the reason instead of the
  reassuring blank.
- **The folder is live, so a row number does not survive a wait.** Since
  0.22 the folder on screen is listed again every few seconds and the new
  listing is *reconciled* into the model -- a layout change with every
  persistent index moved to its name's new row -- rather than reset, which is
  the only reason marks, the cursor and the scroll position survive it. Two
  rules follow. **Never reset the model to refresh a folder already on
  screen**; `begin` is for a new folder. And **anything that holds a row
  across a dialog, a menu or any other event loop has to find it again by
  name afterwards** -- a check can land while the dialog is open and put a
  different file on that row, and renaming that file is the bug.
- **Old rows are allowed on screen only when they say they are old.** Since
  0.31 a listing of a share folder that fails with GONE or TIMEOUT keeps, or
  brings back from `core/remembered.py`, the rows of the last good listing,
  and sets `Tab.stale` -- which is what draws the line over them. Nothing
  shows remembered rows without that flag, a refusal (DENIED) never does,
  and local disks never do. The memory is in-process only on purpose: a copy
  of a server's folder structure written to this machine is a decision about
  data, not a cache.
- **A sync is a plan somebody saw, then ordinary jobs.** `core/sync.py`
  walks both trees (`Op.WALK` with `folders`), plans in pure Python, and hands
  the queue one copy job with `Conflict.NEWER` and `Job.into`, and for a
  mirror one recycle job. It never writes anything itself, and there is no
  second copy engine. Two rules in the planner are the reason it can be trusted
  with a mirror: **a walk that did not see everything never removes anything**
  (`Scan.complete`), and **links and junctions are never walked, copied or
  removed**. Anything added to the planner keeps both.
- **Another application's jobs are checked here, then are ordinary jobs.**
  Since 0.46 File Compare hands its folder sync to this queue rather than
  carrying a second copy engine: it writes a request file and starts
  `FileManager.exe --queue <file>`, which reaches a running window over the
  single-instance pipe as `{"queue": path}`. The path crosses the pipe, not
  the jobs -- a plan of ten thousand files is bigger than one message, and
  a window not yet running needs a file anyway. `core/handoff.py` reads the
  file off the UI thread (the pipe's own thread, or one started for a
  command line) and refuses the whole request unless it is in File Compare's
  handoff folder, names its `source_root` and `target_root`, and every part
  is a copy from strictly inside the source landing inside the target, or a
  recycle strictly inside the target -- never a root, a drive or a share.
  (0.46.0 had only the full-path check, and a review found a request could
  recycle anything; keep every one of these.) Nothing is added to the job
  kinds for it; a request never asks for a move or an erase. A request that
  removes or replaces is asked about here as well (`dialogs.confirm`),
  because this is the application doing it. Every request is answered beside
  itself -- `<name>.taken.json` when queued, `<name>.result.json` when its
  last job ends, when it is refused or declined, and when the window closes
  with its jobs unfinished -- and never at a path the request names.
- **The menus are short on purpose, and nothing on them is the only way in.**
  Since 0.50 the app menu is File, Edit, Go, View, Tools, Help and Options,
  and the on/off switches live in Options and in `_switches`, a menu that is
  never shown but is walked by `palette_sources` -- so Ctrl+K still finds
  each by name. A new switch goes in Options and `_switches`, not on View.
  On a right-click, the app's everyday verbs are top level, the rest under
  More, and Explorer's entries under one Explorer submenu with Properties
  beside it (`menu.shell_inline` puts them back inline).
- **A request that lasts as long as a transfer gets a lane of its own.**
  Deadlines run from submission, so anything queued behind a long request in
  a worker expires and the watchdog kills the worker -- and the long request
  with it. That is how the Remote Desktop paste died after about thirty
  seconds until 0.64: the folder checks queued behind it. `pool.LONG_OPS`
  goes to a third worker per volume (`LONG_SUFFIX`); anything added that
  holds a worker for minutes belongs there or in the queue, never in the
  main lane.
- **A request that waited is not a worker that hung.** Since 0.66 the worker
  sends `Status.STARTED` (swallowed by the pool, never seen by a caller) as
  it begins each request, and the watchdog kills only for a *running*
  request that went quiet, or a worker with requests waiting, none running
  and nothing said for `IDLE_GRACE`. A request that expires while still
  queued is answered TIMEOUT with `Reply.waited`, withdrawn at the worker,
  and kept in `pending` as answered so a late start is still watched and a
  late reply swallowed. Callers read `waited` as busy, never as the share
  going away -- no stale rows, no red dot. The shell host does not announce
  and keeps the old rule. A new process entry point that does not send
  STARTED must be marked `announces=False`, or every request on it reads as
  waiting.
- **Small files over a share go several at a time, and only the bytes are
  concurrent.** Since 0.64 `ops._SmallFiles` runs `_write` for files under
  `PARALLEL_BELOW` on `Job.lanes` threads when either end is not local.
  Everything that decides -- conflicts and their questions, counts, progress
  events, `_remove_source` -- stays on the main thread, and only the main
  thread takes control messages; a lane reads the runner's state through
  `_Lane.check`. Two rules: anything in flight is drained before a conflict
  is acted on (a rename counts names on disk, and a name still being written
  is not there yet), and a target already in flight drains before it is
  asked about. A large file drains the lanes and goes alone.
- **Quick edit writes, so it keeps the queue's write rule.** `io/textfile.py`
  reads the whole file or refuses it, keeps its encoding, BOM and line
  ending, writes beside and renames, and refuses to write over a file whose
  size or date moved since the read unless the person said to. The editor
  stops following the cursor while it holds unsaved text; nothing unsaved
  is let go of without `dialogs.choose`.
- **A drive letter can be present and dead at the same time.** Presence in
  `WNetGetConnection` is not reachability, and treating it as such reintroduces
  the startup hang.

## Build order

0. Done so far: the io layer (0.2), the window with panes, tabs and navigation
   (0.3), the chrome that makes it usable -- opening files, drives, filter,
   selection, free space (0.4), single-call operations: mkdir, rename and
   delete to the Recycle Bin (0.5), the copy/move engine with its queue (0.6),
   the installer and auto-update (0.7), shell icons in the listing (0.8), the
   Explorer context menu, overlays and elevation (0.9), and the working
   comforts -- tabs that persist and lock, favourites, quick search, folder
   sizes on demand, selecting a group (0.10), the restyle -- flat listing,
   breadcrumb path bar, age and size-bar columns (0.11), and the navigation
   rail with drive capacity meters, grouped favourites and sibling dropdowns
   on the breadcrumb chevrons (0.12), and the icons that live inside a file
   rather than in the association database -- programs, shortcuts, .ico files
   (0.13), the job queue with deletes in it (0.14), Windows clipboard interop
   (0.15), and the previewer -- one decoder behind an F3 viewer, a preview pane
   and a thumbnail grid (0.16), and the external commands with the pane
   compare beside them (0.17), and the listing's columns -- draggable,
   remembered, fitted to what is on screen (0.18), and the network locations
   that have no drive letter (0.19), and the io-layer correctness pass -- long
   paths, a copy refused before it starts when the destination has no room, and
   Ctrl+Shift+R actually reattaching to the share (0.20). What is left before
   this replaces Double Commander day to day: a transfer that outlives the
   window.

1. **`app/io/` first, headless, with a CLI harness. No UI at all.** Verified
   against real shares: a 50k listing over SMB, a connection yanked mid-listing,
   worker kill and restart, reconnect after a dead mapped drive. Nothing else
   starts until these hold.
2. Dual pane, tabs, navigation.
3. The copy/move engine with its queue.

Those three beat the current setup on their own. Multi-rename, archives (zip and
tar from the standard library since 0.41; 7z and rar through the installed
7-Zip since 0.51),
compare and sync, and preview panes bolt on cleanly afterwards —
and are out of scope until step 3 is solid.

## Packaging and releasing

Same shape as Redline PDF: **public GitHub repo, installer with auto-update from
GitHub releases, built iteratively across sessions.** PyInstaller spec and
installer config live in `packaging/`.

The repo (`Robbuie/FileManager`) stays public, because a shipped updater reading
a private release feed would need a token baked into the installer.

One lesson carried over from Redline PDF, honoured in
`.github/workflows/release.yml`: **the build tool builds and `gh` publishes,
never both.** Letting the packager publish once per target had two instances
race to create the same release, and the run still exited green while the
update metadata never arrived. `packaging/build.py` makes no network call at
all, and both it and the workflow fail outright if `latest.json` is missing or
names a file that is not in `dist/`.

How the pieces fit:

- `packaging/entry.py` is the frozen entry point and exists for one line,
  `multiprocessing.freeze_support()`. The pool and the transfer engine spawn
  processes, which re-launch the executable; without that call each one
  re-runs the application and opens another window.
- `packaging/filemanager.spec` freezes a **folder**, not a single file. A
  onefile build unpacks itself on every launch, and this is an application
  opened twenty times a day.
- `packaging/installer.iss` installs **per user**, into `%LOCALAPPDATA%`. A
  Program Files install would put a UAC prompt in front of every update, and an
  update that needs a password is an update that gets postponed.
- Output filenames carry no spaces. GitHub turns a space in an asset name into
  a dot on upload, so a manifest written before the upload would point at
  nothing -- which is exactly how it failed in Redline PDF, and only on
  machines running the older build.
- `app/core/updates.py` is the shipped half: it reads `latest.json` from
  `releases/latest/download/`, refuses any URL outside this repository's
  releases, and verifies size and SHA-256 before anything is run. Its threads
  are threads rather than processes because the timeout and the socket are ours
  to close -- but the rule still holds, and none of it runs on the UI thread.
- Bumping a version means three files: `app/__init__.py`, `pyproject.toml` and
  `CHANGELOG.md`. The release workflow refuses a tag that disagrees with the
  first of them.

## Scope

Offline, single-user, local-file desktop app. No accounts, no telemetry, no
analytics, no cloud anything. Nothing about the user's filesystem leaves the
machine.

**The one exception is the update check**, and it is narrow on purpose: one
request to the release feed shortly after launch, only when auto-update is
enabled, nothing downloaded without a prompt, nothing sent outward. A second
network call is a new decision, not an extension of this one.

This is not being built for Encore machines. Leave that environment out of
design decisions entirely.
