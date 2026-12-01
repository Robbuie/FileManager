"""The QSS template and the one function that applies it.

The template is the whole stylesheet. It is written once, with `{token}`
placeholders, and rendered by substitution -- which is why there is not a
colour literal in it and must never be. Braces are doubled because the render
is a `str.format`.

Three things QSS cannot do are done elsewhere instead:

  * **Row height.** `QTableView` takes it from the vertical header's default
    section size, not from a style rule, so `metrics()` hands the density's
    number to the view.
  * **Selection colour.** Qt draws selection from the platform palette, not the
    sheet, so the palette is set explicitly. Without this the Windows blue
    appears in a themed window, which is the single most obvious way a port of
    a design system looks half done.
  * **Anything rounded or measured inside a row** -- the selected row's
    corners, the size bar, the age chip. `QTableView::item` takes no radius and
    QSS has no way to draw a second shape in a cell, so `app/ui/rows.py` paints
    those from the same tokens this sheet is rendered from.

On the weight of borders, since it is the thing this sheet is mostly about: a
line is spent where it separates two things that behave differently, and
nowhere else. The pane has one because the two panes take keystrokes
separately. The listing header has one under it because the rows below it
scroll and it does not. A button does not, because a button that is only ever
inside a pane is not a separate surface -- it is a target, and a target says so
by lighting up under the mouse. Every border removed here was removed on that
test, not for being square.
"""

from __future__ import annotations

from typing import Any

from app.theme import qss
from app.theme.tokens import DENSITIES, DEFAULTS

TEMPLATE = """
QWidget {{
    background: {backdrop};
    color: {txt_0};
    font-family: {font};
    font-size: {ui_font};
    selection-background-color: {accent};
    selection-color: {bg_0};
}}

QMainWindow {{ background: {backdrop}; }}
QDialog {{ background: {bg_0}; }}
QToolTip {{
    background: {bg_2};
    color: {txt_0};
    border: 1px solid {line};
    border-radius: {radius_sm};
    padding: 4px 7px;
}}

/* ------------------------------------------------------------------ chrome */

QToolBar {{
    background: {bg_1};
    border: none;
    padding: 3px 6px;
    spacing: 4px;
    min-height: {toolbar_h};
}}
QMenuBar {{ background: {bg_1}; border: none; padding: 3px 4px; }}
QMenuBar::item {{
    padding: 4px 11px;
    background: transparent;
    border-radius: {radius};
}}
QMenuBar::item:selected {{ background: {accent_soft}; color: {accent_text}; }}
QMenu {{
    background: {bg_2};
    border: 1px solid {line};
    border-radius: {radius};
    padding: 5px;
}}
QMenu::item {{ padding: 5px 22px 5px 22px; border-radius: {radius_sm}; }}
QMenu::item:selected {{ background: {accent_soft}; color: {accent_text}; }}
QMenu::separator {{ height: 1px; background: {line_soft}; margin: 4px 8px; }}
QStatusBar {{
    background: {backdrop};
    border: none;
    color: {txt_2};
    min-height: {status_h};
}}
QStatusBar::item {{ border: none; }}

/* ----------------------------------------------------------------- buttons */

/* The bordered button is now the dialog button and nothing else. Inside a
   pane a control gets `role="nav"` below and no border at all. */
QToolButton, QPushButton {{
    background: {bg_2};
    border: 1px solid {line};
    border-radius: {radius_sm};
    color: {txt_0};
    padding: 3px 10px;
    min-height: {button_h};
}}
QToolButton:hover, QPushButton:hover {{ background: {bg_3}; }}
QToolButton:pressed, QPushButton:pressed {{ background: {bg_4}; }}
QToolButton:disabled, QPushButton:disabled {{ color: {txt_2}; background: {bg_1}; }}
QToolButton:focus, QPushButton:focus {{ border: 1px solid {accent_line}; }}

/* Back, forward, up, refresh, filter. Square, borderless, and lit by the
   mouse rather than outlined at rest. Four buttons in a row were four boxes;
   they are now four icons with somewhere to land. */
QToolButton[role="nav"] {{
    background: transparent;
    border: none;
    border-radius: {radius};
    color: {txt_1};
    padding: 0px;
    min-width: {button_h};
    max-width: {button_h};
    min-height: {button_h};
    max-height: {button_h};
}}
QToolButton[role="nav"]:hover {{ background: {bg_3}; color: {txt_0}; }}
QToolButton[role="nav"]:pressed {{ background: {bg_4}; }}
QToolButton[role="nav"]:disabled {{ color: {txt_2}; background: transparent; }}
QToolButton[role="nav"]:focus {{ background: {bg_3}; }}
QToolButton[role="nav"][state="on"] {{ background: {accent_soft}; color: {accent_text}; }}

/* ------------------------------------------------------------- the path bar */

/* Two widgets share this slot: the breadcrumb, which is what is normally
   there, and this field, which Ctrl+L swaps in. They are drawn the same so the
   swap is a change of contents rather than a change of furniture. */
QLineEdit {{
    background: {bg_1};
    border: 1px solid {line_soft};
    border-radius: {radius};
    color: {txt_0};
    padding: 3px 8px;
    min-height: {button_h};
    selection-background-color: {accent};
    selection-color: {bg_0};
}}
QLineEdit:focus {{ border: 1px solid {accent_line}; background: {bg_1}; }}
QLineEdit[state="stale"] {{ color: {txt_2}; }}
/* 0.31: over rows that are out of date because the share stopped answering.
   The warn colour carries the meaning; the box only separates it from the
   listing it is about. */
QWidget[role="stalebar"] {{
    background: {bg_1};
    border: 1px solid {line};
    border-radius: {radius_sm};
}}
QWidget[role="stalebar"] QLabel {{ background: transparent; }}
QToolButton[role="staleretry"] {{
    background: transparent;
    border: 1px solid {line};
    border-radius: {radius_sm};
    color: {txt_0};
    padding: 2px 10px;
}}
QToolButton[role="staleretry"]:hover {{ background: {bg_3}; }}
QToolButton[role="staleretry"]:pressed {{ background: {bg_4}; }}

QWidget[role="crumbbar"] {{
    background: {bg_1};
    border: 1px solid transparent;
    border-radius: {radius};
}}
/* The drive, at the front of the path. Looks like the crumbs beside it until
   the mouse is on it. */
QToolButton[role="crumbdrive"] {{
    background: transparent;
    border: none;
    border-radius: {radius_sm};
    padding: 2px 4px;
    margin-right: 1px;
}}
QToolButton[role="crumbdrive"]:hover {{ background: {bg_3}; }}
QToolButton[role="crumbdrive"]:pressed {{ background: {bg_4}; }}
QWidget[role="crumbbar"][state="hot"] {{ border: 1px solid {accent_line}; }}
/* A segment. The whole bar is a path, so the segments are not separate
   objects and are not drawn as any -- until the mouse is on one, which is the
   moment it becomes a place to go. */
QToolButton[role="crumb"] {{
    background: transparent;
    border: none;
    border-radius: {radius_sm};
    color: {txt_1};
    padding: 2px 7px;
    min-height: 20px;
}}
QToolButton[role="crumb"]:hover {{ background: {bg_3}; color: {txt_0}; }}
QToolButton[role="crumb"]:pressed {{ background: {bg_4}; }}
QToolButton[role="crumb"][state="last"] {{ color: {txt_0}; font-weight: 600; }}
QToolButton[role="crumb"][state="root"] {{ font-family: {mono}; font-weight: 600; }}
QLabel[role="crumbsep"] {{
    background: transparent;
    color: {txt_2};
    padding: 0px 1px;
}}
/* The same chevron, when there is a folder behind it to drop down. It draws
   exactly like the label above at rest -- a separator is what it is most of
   the time -- and becomes a target under the mouse, which is the same way a
   crumb announces itself. */
QToolButton[role="crumbsep"] {{
    background: transparent;
    border: none;
    border-radius: {radius_sm};
    color: {txt_2};
    padding: 2px 2px;
    min-width: 13px;
    min-height: 20px;
}}
QToolButton[role="crumbsep"]:hover {{ background: {bg_3}; color: {txt_0}; }}
QToolButton[role="crumbsep"]:pressed {{ background: {bg_4}; }}
/* The rest of the bar. Clicking the empty space edits the path, which is why
   it is a button and not a spacer. */
QToolButton[role="crumbrest"] {{
    background: transparent;
    border: none;
    min-height: 20px;
}}

/* The filter. Marked with the accent down its left edge, because a listing
   that is hiding rows has to say so from across the room. */
QLineEdit[role="filter"] {{
    background: {bg_1};
    border: 1px solid {line_soft};
    border-left: 3px solid {accent};
}}

/* The drive picker. A quiet chip rather than a combo box: it carries one or
   two characters and the platform's own arrow is drawn from the platform's own
   palette, which on a dark sheet is a dark arrow on dark chrome. */
QComboBox {{
    background: {bg_3};
    border: 1px solid transparent;
    border-radius: {radius};
    color: {txt_0};
    font-weight: 600;
    padding: 3px 9px;
    min-height: {button_h};
    min-width: 44px;
    max-width: 170px;
}}
QComboBox:hover {{ background: {bg_4}; }}
QComboBox:on {{ border: 1px solid {accent_line}; }}
QComboBox::drop-down {{ width: 0px; border: none; }}
QComboBox QAbstractItemView {{
    background: {bg_2};
    border: 1px solid {line};
    border-radius: {radius_sm};
    color: {txt_0};
    outline: none;
    padding: 4px;
    selection-background-color: {accent_soft};
    selection-color: {accent_text};
}}

/* -------------------------------------------------------------------- tabs */

/* No trapezoids and no boxes. A tab is a pill that fills in when it is the
   one in front, with the accent as a rule under it -- which is the one place
   the eye goes back to after looking at a listing. */
QTabBar {{ background: transparent; qproperty-drawBase: 0; }}
/* 0.24: browser tabs. The strip is a band a step darker than the pane, and
   the current tab is cut from the pane's own colour, so it reads as the top
   edge of the listing it belongs to rather than as a button above it. */
QWidget[role="tabstrip"] {{
    background: {bg_1};
    border-top-left-radius: {radius_lg};
    border-top-right-radius: {radius_lg};
}}
QTabBar::tab {{
    background: transparent;
    color: {txt_2};
    border: none;
    border-top-left-radius: {radius};
    border-top-right-radius: {radius};
    padding: 3px 8px 3px 10px;
    min-height: {tab_h};
    max-width: 190px;
    margin-right: 2px;
}}
QTabBar::tab:hover {{ background: {bg_3}; color: {txt_1}; }}
QTabBar::tab:selected {{
    background: {bg_2};
    color: {txt_0};
}}
QToolButton[role="tabclose"] {{
    background: transparent;
    border: none;
    color: {txt_2};
    padding: 0px;
    margin: 0px 0px 0px 4px;
    min-width: 14px;
    max-width: 14px;
    min-height: 14px;
    max-height: 14px;
}}
QToolButton[role="tabclose"][shown="false"] {{ color: transparent; }}
QToolButton[role="tabclose"]:hover {{
    color: {txt_0};
    background: {bg_4};
    border-radius: 3px;
}}

/* The favorites bar. Quieter than the chrome around it on purpose: it is a row
   of places that is always on screen, and a row of places that draws like a
   toolbar competes with the listing it sits above. The accent arrives on
   hover, which is where a target the mouse is on wants it. */
QToolButton[role="favorite"] {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: {radius};
    color: {txt_1};
    padding: 1px 10px;
    min-height: 21px;
}}
QToolButton[role="favorite"]:hover {{
    background: {accent_soft};
    border: 1px solid {accent_line};
    color: {txt_0};
}}
QToolButton[role="favorite"]:pressed {{ background: {bg_4}; }}

/* -------------------------------------------------------------------- rail */

/* The rail is chrome, so it takes the chrome grey and the panes beside it keep
   the raised one -- which is what makes two panes read as two surfaces on a
   backdrop rather than three panels in a row. It carries no border of its own:
   the splitter handle is already the line between it and the panes, and a
   second one there would be two rules doing one job. */
QFrame[role="rail"] {{
    background: {backdrop};
    border: none;
}}
QWidget[role="railbody"] {{ background: {backdrop}; }}
QFrame[role="rail"] QScrollArea {{ background: {backdrop}; border: none; }}
QFrame[role="rail"] QScrollArea > QWidget > QWidget {{ background: {backdrop}; }}

/* A heading. Small, upper case and muted -- the same treatment the listing's
   column headers get, because they are the same kind of thing: a label on a
   group of rows that is not itself a row. */
QPushButton[role="railhead"] {{
    background: transparent;
    border: none;
    color: {txt_2};
    font-size: {head_font};
    font-weight: 600;
    padding: 7px 6px 3px 6px;
    text-align: left;
    min-height: 0px;
}}
QPushButton[role="railhead"]:hover {{ color: {txt_1}; }}

/* A place, a favourite. Borderless like everything else inside chrome, lit by
   the mouse, and marked with the accent when a pane is standing on it -- which
   is the one thing a rail can say that a menu cannot. */
QPushButton[role="railrow"] {{
    background: transparent;
    border: none;
    border-radius: {radius_sm};
    color: {txt_1};
    padding: 3px 8px;
    text-align: left;
    min-height: 22px;
}}
QPushButton[role="railrow"]:hover {{ background: {bg_3}; color: {txt_0}; }}
QPushButton[role="railrow"]:pressed {{ background: {bg_4}; }}
QPushButton[role="railrow"][state="current"] {{
    background: {accent_soft};
    color: {accent_text};
}}

/* ---------------------------------------------------------------- previews */

/* The grid is the listing in another shape, so it takes the listing's surface
   and none of its own chrome. The selection band is painted in `app/ui/grid.py`
   for the reason the rows' is painted in `app/ui/rows.py`: a rounded shape
   around a picture and two lines of text is not something `::item` can be asked
   for. */
QListView[role="grid"] {{
    background: {bg_2};
    color: {txt_0};
    border: none;
    outline: none;
}}

/* The preview panel sits inside a pane, so it takes the chrome grey rather than
   the pane's raised one -- the same relationship the rail has to the panes, and
   what makes the panel read as a surface beside the listing rather than as part
   of it. */
QFrame[role="previewpanel"] {{
    background: {bg_1};
    border: none;
    border-radius: {radius_sm};
}}
/* 0.38: the basket's tray, over the bottom left of the window. */
QFrame[role="basket"] {{
    background: {bg_2};
    border: 1px solid {line};
    border-radius: 14px;
}}
QFrame[role="basket"] QLabel {{ background: transparent; }}
QLabel[role="baskettitle"] {{ font-weight: 600; }}
QListWidget[role="basketlist"] {{ background: {bg_1}; border: none; }}

/* 0.36: the peek card, floating over the window. */
QFrame[role="peek"] {{
    background: {bg_2};
    border: 1px solid {line};
    border-radius: 16px;
}}
QFrame[role="peekbody"] {{
    background: {bg_1};
    border: none;
    border-radius: {radius};
}}
QFrame[role="peek"] QLabel[role="previewname"] {{ font-size: 15px; padding: 4px 4px; }}
/* 0.52: quick view, laid over the other pane. The border is the accent's
   faint line until the panel has the keyboard, then its full glow -- the same
   language as the active pane, because Tab moving into it is the same act. */
QFrame[role="quickview"] {{
    background: {bg_2};
    border: 1px solid {line};
    border-radius: 12px;
}}
QFrame[role="quickview"][focused="true"] {{ border: 1px solid {accent_glow}; }}
QFrame[role="quickview"] QLabel {{ background: transparent; }}
QFrame[role="quickview"] QLabel[role="quicktag"] {{
    color: {accent_text};
    background: {accent_wash};
    border-radius: 4px;
    padding: 2px 8px;
    font-weight: 600;
}}
QLabel[role="quickname"] {{ color: {txt_0}; font-weight: 600; }}
/* 0.64: the small buttons in the quick view and quick edit headers --
   Edit, Save, View, Close. The stale bar's retry, at the header's size. */
QToolButton[role="quickbutton"] {{
    background: transparent;
    border: 1px solid {line};
    border-radius: {radius_sm};
    color: {txt_1};
    padding: 1px 10px;
}}
QToolButton[role="quickbutton"]:hover {{ background: {bg_3}; color: {txt_0}; }}
QToolButton[role="quickbutton"]:pressed {{ background: {bg_4}; }}
QToolButton[role="quickbutton"]:disabled {{ color: {txt_2}; border-color: {line_soft}; }}
QLabel[role="quickstate"] {{ color: {warn}; }}

/* 0.53: the Logix card. Drawn on the panel's own ground; tiles, boxes and
   slots one step up, chips one step further, the controller's slot and the
   processor chip in the accent. */
QScrollArea[role="lxcard"], QWidget[role="lxcontent"] {{ background: transparent; border: none; }}
QWidget[role="lxcontent"] QLabel {{ background: transparent; }}
QLabel[role="lxname"] {{ color: {txt_0}; font-size: 22px; font-weight: 600; }}
QLabel[role="lxsub"] {{ color: {txt_2}; font-size: 11.5px; }}
QLabel[role="lxfact"] {{ color: {txt_1}; font-size: 12px; }}
QLabel[role="lxhead"] {{ color: {txt_2}; font-size: 11px; font-weight: 600; letter-spacing: 1px; }}
QLabel[role="lxstrong"] {{ color: {txt_0}; font-weight: 600; }}
QLabel[role="lxrow"] {{ color: {txt_1}; }}
QLabel[role="lxmono"] {{ color: {txt_1}; font-family: {mono}; font-size: 11.5px; }}
QLabel[role="lxwarn"] {{ color: {warn}; font-size: 12px; }}
QLabel[role="lxnumber"] {{ color: {txt_0}; font-size: 19px; font-weight: 600; }}
QWidget[role="lxcontent"] QLabel[role="lxchip"] {{
    color: {txt_1};
    background: {bg_3};
    border: 1px solid {bg_4};
    border-radius: {radius_sm};
    padding: 2px 8px;
    font-size: 12px;
}}
QWidget[role="lxcontent"] QLabel[role="lxchip"][tone="accent"] {{
    color: {accent_text}; background: {accent_wash}; border: 1px solid {accent_line};
}}
QWidget[role="lxcontent"] QLabel[role="lxchip"][tone="warn"] {{ color: {warn}; }}
QFrame[role="lxtile"], QFrame[role="lxbox"] {{
    background: {bg_2};
    border: 1px solid {line};
    border-radius: {radius};
}}
QFrame[role="lxslot"] {{
    background: {bg_2};
    border: 1px solid {bg_4};
    border-radius: {radius_sm};
}}
QFrame[role="lxslot"][tone="accent"] {{ border: 1px solid {accent_line}; }}
QFrame[role="lxslot"][tone="empty"] {{ background: transparent; border: 1px dashed {line}; }}

/* 0.54: photo details. */
QFrame[role="photoinfo"] {{ background: transparent; border: none; }}
QFrame[role="photoinfo"] QLabel {{ background: transparent; }}
QLabel[role="photokey"] {{ color: {txt_2}; font-size: 12px; }}
QLabel[role="photovalue"] {{ color: {txt_0}; font-size: 12px; }}
QFrame[role="peek"] QLabel {{ background: transparent; }}
QLabel[role="previewname"] {{
    background: transparent;
    color: {txt_0};
    font-weight: 600;
    padding: 1px 2px;
}}

/* Text and hex, in both the panel and the viewer. No border and no focus ring:
   in the panel it cannot be focused at all, and in the viewer the window is
   already the frame. */
QPlainTextEdit[role="preview"] {{
    background: {bg_1};
    color: {txt_1};
    border: none;
    padding: 2px 4px;
    selection-background-color: {accent_soft};
    selection-color: {accent_text};
}}

/* 0.64: quick edit. The preview's ground with the primary text colour --
   this is text being written, not text being glanced at -- and a border that
   lights with the accent while it has the keyboard, as the panel does. */
QPlainTextEdit[role="quickedit"] {{
    background: {bg_1};
    color: {txt_0};
    border: 1px solid {line_soft};
    border-radius: {radius_sm};
    padding: 2px 4px;
    selection-background-color: {accent_soft};
    selection-color: {accent_text};
}}
QPlainTextEdit[role="quickedit"]:focus {{ border: 1px solid {accent_line}; }}

/* The viewer. `bg_0`, the darkest surface in every set, because the thing in
   the middle of it is a photograph and everything around one should be quieter
   than it is. The picture's own backdrop is painted by the widget for the same
   reason the rows are. */
QDialog[role="viewer"] {{ background: {bg_0}; }}
QDialog[role="viewer"] QPlainTextEdit[role="preview"] {{ background: {bg_0}; }}
QLabel[role="viewername"] {{
    background: transparent;
    color: {txt_0};
    font-weight: 600;
    padding: 1px 2px;
}}
QLabel[role="viewerwhere"] {{
    background: transparent;
    color: {txt_2};
    font-family: {mono};
    padding: 1px 2px;
}}

/* ----------------------------------------------------------------- listing */

/* Everything above exists to frame this, so this is where the borders are
   not. No grid, no stripes, no outline -- the pane is already a container and
   drawing a second one inside it is the box grid this sheet is getting rid of.
   The one line kept is under the header, which separates a thing that scrolls
   from a thing that does not.

   Selection is painted in `app/ui/rows.py`, not here: a rounded row is not
   something `QTableView::item` can be asked for. */
QTableView {{
    background: {bg_2};
    alternate-background-color: {bg_2};
    color: {txt_0};
    border: none;
    gridline-color: transparent;
    outline: none;
    selection-background-color: {accent_row};
    selection-color: {txt_0};
}}
QTableView::item {{ padding: 0px 6px; border: none; }}
QTableView::item:focus {{ border: none; }}
QHeaderView {{ background: {bg_2}; }}
QHeaderView::section {{
    background: transparent;
    color: {txt_2};
    border: none;
    border-bottom: 1px solid {line_soft};
    padding: 5px 7px;
    font-size: {head_font};
    font-weight: 600;
}}
QHeaderView::section:hover {{ color: {txt_0}; }}
QHeaderView::up-arrow, QHeaderView::down-arrow {{ width: 0px; height: 0px; }}

/* ------------------------------------------------------------- the pane */

/* The active pane is the one the accent is on -- with two panes and one
   keyboard there is no other way to know where a keystroke lands. It is a bar
   down the left edge rather than a rectangle around everything, because a
   rectangle competes with the listing inside it and a bar does not. Both
   states declare the same widths so nothing shifts by a pixel when focus
   moves. */
QFrame[pane="true"] {{
    background: {pane_bg};
    border: 1px solid {line_soft};
    border-radius: {radius_lg};
}}
/* 0.26: the pane is a card on the backdrop, and the active one is edged in the
   accent. The glow around it is painted by `app/ui/deck.py`, behind the card,
   because an effect on a widget that scrolls 50,000 rows would re-render all
   of it on every step. Both states are one pixel so nothing moves. */
QFrame[pane="true"][active="true"] {{
    border: 1px solid {accent_line};
}}
/* And the other pane steps back: its rows are faded by the delegates (see
   IDLE_OPACITY in app/ui/rows.py) and its header labels go one grey quieter. */
QFrame[pane="true"][active="false"] QHeaderView::section {{ color: {line}; }}
/* 0.49: where the pane is standing -- a share, or a folder marked live. The
   warn amber and the semantic "down" red, not the accent: these have to mean
   the same thing whatever colour somebody picked. */
QFrame[role="location-stripe"][kind="server"] {{ background: {warn}; border: none; }}
QFrame[role="location-stripe"][kind="live"] {{ background: {down}; border: none; }}
QLabel[role="location-tag"] {{
    border-radius: 5px;
    padding: 1px 7px;
    font-family: {mono};
    font-size: {head_font};
    font-weight: 700;
}}
QLabel[role="location-tag"][kind="server"] {{ background: {warn_soft}; color: {warn_text}; }}
QLabel[role="location-tag"][kind="live"] {{ background: {down_soft}; color: {down_text}; }}
/* 0.49: the selection pill over the bottom of the listing. */
QFrame[role="selection-pill"] {{
    background: {bg_4};
    border: 1px solid {accent_line};
    border-radius: 15px;
}}
QLabel[role="pill-text"] {{ background: transparent; color: {txt_0}; font-weight: 600; }}
QToolButton[role="pill-button"] {{
    background: transparent;
    color: {txt_0};
    border: 1px solid {accent_line};
    border-radius: 11px;
    padding: 3px 9px;
}}
QToolButton[role="pill-button"]:hover {{ background: {accent_soft}; color: {txt_0}; }}
/* 0.47: the line down the listing at the column edge being hovered or
   dragged, and the width beside it while dragging. */
QFrame[role="column-guide"] {{ background: {accent}; border: none; }}
QLabel[role="column-readout"] {{
    background: {bg_1};
    color: {txt_0};
    border: 1px solid {accent};
    border-radius: 8px;
    padding: 1px 8px;
    font-size: {head_font};
    font-weight: 600;
}}
QLabel[role="status"] {{ background: transparent; color: {txt_1}; padding: 2px 6px; }}
QLabel[role="status"][state="busy"] {{ color: {accent_text}; }}
QLabel[role="status"][state="bad"] {{ color: {warn}; }}
QLabel[role="space"] {{ background: transparent; color: {txt_2}; padding: 2px 6px; }}

/* 0.27: Back and Forward carry the tab's history as a held-down menu. The
   arrow Qt draws for a button with a menu is not wanted: the button already
   says what it does, and the menu is for the second look. */
QToolButton[role="nav"]::menu-indicator {{ image: none; width: 0px; }}

/* --------------------------------------------------------------- title bar */

/* 0.26: the row that replaces the system title bar and the menu bar. It sits
   on the backdrop like the rail does, so under glass it is Mica and under
   solid it is the darkest grey, and in both it reads as part of the window
   rather than as a bar across it. */
QWidget[role="titlebar"] {{ background: {backdrop}; }}
QToolButton[role="mark"] {{
    background: {accent};
    border: none;
    border-radius: {radius};
    min-width: 24px; max-width: 24px;
    min-height: 24px; max-height: 24px;
    padding: 0px;
}}
QToolButton[role="mark"]:hover {{ background: {accent_lift}; }}
QToolButton[role="caption"] {{
    background: transparent;
    border: none;
    border-radius: 0px;
    padding: 0px;
}}
QToolButton[role="caption"]:hover, QToolButton[role="caption"][hot="true"] {{
    background: {bg_3};
}}
QToolButton[role="caption"]:pressed {{ background: {bg_4}; }}
QToolButton[role="caption"][kind="close"]:hover {{ background: {close_hover}; }}
QToolButton[role="caption"][kind="close"]:pressed {{ background: {close_press}; }}
QPushButton[role="gobox"] {{
    background: {bg_2};
    border: 1px solid {line};
    border-radius: 9px;
    min-height: 28px; max-height: 28px;
    padding: 0px;
    text-align: left;
}}
QPushButton[role="gobox"]:hover {{ border: 1px solid {accent_line}; }}
QLabel[role="goicon"] {{ background: transparent; }}
QLabel[role="gotext"] {{ background: transparent; color: {txt_2}; }}
QLabel[role="keycap"] {{
    background: transparent;
    color: {txt_1};
    font-family: {mono};
    font-size: 10px;
    border: 1px solid {line};
    border-bottom: 2px solid {line};
    border-radius: 4px;
    padding: 0px 5px;
}}

/* 0.29: the transfer pill's two round buttons. */
QToolButton[role="pillbutton"] {{
    background: {bg_4};
    border: none;
    border-radius: 16px;
    padding: 0px;
}}
QToolButton[role="pillbutton"]:hover {{ background: {accent_soft}; }}
QToolButton[role="pillbutton"]:disabled {{ background: transparent; }}

/* 0.28: the command palette, over the window. */
QFrame[role="palette"] {{
    background: {bg_2};
    border: 1px solid {line};
    border-radius: 14px;
}}
QLineEdit[role="palettefield"] {{
    background: transparent;
    border: none;
    border-bottom: 1px solid {line_soft};
    border-radius: 0px;
    color: {txt_0};
    font-size: 17px;
    padding: 10px 12px;
}}
QLineEdit[role="palettefield"]:focus {{ border: none; border-bottom: 1px solid {accent_line}; background: transparent; }}

/* ----------------------------------------------------------------- dialogs */

QDialog QLabel {{ background: transparent; color: {txt_0}; }}
QLabel[role="note"] {{ color: {txt_1}; }}
QLabel[role="warn"] {{ color: {warn}; }}
QListWidget {{
    background: {bg_1};
    border: 1px solid {line_soft};
    border-radius: {radius_sm};
    color: {txt_1};
    padding: 3px;
}}
QListWidget::item {{ padding: 3px 5px; border-radius: {radius_sm}; }}
QListWidget::item:selected {{ background: {accent_soft}; color: {accent_text}; }}
QDialogButtonBox QPushButton {{ min-width: 92px; }}

/* 0.33: the Options dialog. */
QListWidget[role="optionsnav"] {{
    background: transparent;
    border: none;
    color: {txt_1};
    padding: 0px;
}}
QListWidget[role="optionsnav"]::item {{ padding: 8px 10px; border-radius: {radius}; }}
QListWidget[role="optionsnav"]::item:hover {{ background: {bg_3}; color: {txt_0}; }}
QListWidget[role="optionsnav"]::item:selected {{ background: {accent_soft}; color: {accent_text}; }}
QLineEdit[role="optionsfind"] {{ padding: 5px 8px; }}
QWidget[role="optionsbody"] {{ background: {bg_0}; }}
QWidget[role="optionrow"] {{ background: transparent; border-bottom: 1px solid {line_soft}; }}
QLabel[role="optionpage"] {{ font-size: 17px; font-weight: 600; padding: 2px 0px 6px 0px; }}
QLabel[role="optionhead"] {{
    color: {txt_2};
    font-size: {head_font};
    font-weight: 600;
    letter-spacing: 1px;
    padding: 16px 0px 2px 0px;
}}
QLabel[role="optionlabel"] {{ font-weight: 500; }}
QLabel[role="newtag"] {{
    background: {accent_soft};
    color: {accent_text};
    border-radius: 6px;
    font-family: {mono};
    font-size: 10px;
    padding: 0px 6px;
}}
QLabel[role="restarttag"] {{
    background: {bg_3};
    color: {txt_1};
    border-radius: 6px;
    font-size: 10px;
    padding: 0px 6px;
}}
QWidget[role="segments"] {{
    background: {bg_1};
    border: 1px solid {line};
    border-radius: {radius};
}}
QPushButton[role="segment"] {{
    background: transparent;
    border: none;
    border-radius: {radius_sm};
    color: {txt_1};
    padding: 3px 11px;
    min-height: 22px;
}}
QPushButton[role="segment"]:hover {{ background: {bg_3}; color: {txt_0}; }}
QPushButton[role="segment"]:checked {{ background: {accent_soft}; color: {accent_text}; }}
QPushButton[role="segment"]:focus {{ border: 1px solid {accent_line}; }}

QLabel[role="transfer"] {{ background: transparent; color: {txt_1}; }}
QToolButton[role="status"] {{
    background: transparent;
    border: none;
    min-height: 16px;
    max-height: 18px;
    padding: 0px 8px;
    color: {txt_1};
}}
QToolButton[role="status"]:hover {{ color: {txt_0}; background: {bg_3}; }}

QCheckBox {{ background: transparent; color: {txt_0}; spacing: 8px; }}
QCheckBox::indicator {{
    width: 14px;
    height: 14px;
    border: 1px solid {line};
    border-radius: 4px;
    background: {bg_2};
}}
QCheckBox::indicator:hover {{ border: 1px solid {accent_line}; }}
QCheckBox::indicator:checked {{ background: {accent}; border: 1px solid {accent}; }}
QProgressBar {{
    background: {bg_1};
    border: none;
    border-radius: 4px;
    height: 6px;
    text-align: center;
}}
QProgressBar::chunk {{ background: {accent}; border-radius: 4px; }}

/* ------------------------------------------------------- splitter, scrollbars */

QSplitter::handle {{ background: transparent; }}
QSplitter::handle:horizontal {{ width: 10px; }}
QSplitter::handle:hover {{ background: {accent_soft}; }}

/* Thin, and no trough. A scrollbar is a position readout most of the time and
   a target only occasionally, so it is drawn as the former and grows into the
   latter under the mouse. */
QScrollBar:vertical {{
    background: transparent;
    width: 11px;
    margin: 2px 2px 2px 0px;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 11px;
    margin: 0px 2px 2px 2px;
}}
QScrollBar::handle {{
    background: {bg_4};
    border-radius: 4px;
    min-height: 28px;
    min-width: 28px;
}}
QScrollBar::handle:hover {{ background: {accent_dim}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
"""


def metrics(density: str | None = None) -> dict[str, int]:
    """Density numbers a widget has to apply itself, as ints."""
    values = DENSITIES.get(density or DEFAULTS["density"], DENSITIES[DEFAULTS["density"]])
    return {key: int(value) for key, value in values.items()}


def tokens(
    theme: str | None = None,
    accent: str | None = None,
    density: str | None = None,
    backdrop: str = "solid",
    accent_rgb=None,
    font: str | None = None,
    corners: str | None = None,
) -> dict[str, str]:
    """The rendered token set, for a caller that paints rather than styles.

    `app/ui/rows.py` needs the same greens and greys the sheet was built from,
    and the alternative -- letting it read the theme dictionaries itself --
    would be a second place that knows how a tint is derived.
    """
    return qss.build(theme, accent, density, backdrop, accent_rgb, font, corners)


def apply(
    app: Any,
    *,
    theme: str | None = None,
    accent: str | None = None,
    density: str | None = None,
    backdrop: str = "solid",
    accent_rgb=None,
    font: str | None = None,
    corners: str | None = None,
) -> dict[str, str]:
    """Render the sheet for one combination and put it on the application.

    Returns the tokens, because a caller that has to set a metric or paint a
    cell itself needs to know which density it actually got -- an unknown name
    falls back rather than raising, so what was asked for and what was applied
    can differ.
    """
    from PySide6.QtGui import QColor, QPalette

    values = qss.build(theme, accent, density, backdrop, accent_rgb, font, corners)
    app.setStyleSheet(qss.render(TEMPLATE, values))

    palette = QPalette()
    palette.setColor(QPalette.Window, QColor(values["bg_0"]))
    palette.setColor(QPalette.WindowText, QColor(values["txt_0"]))
    palette.setColor(QPalette.Base, QColor(values["bg_2"]))
    palette.setColor(QPalette.AlternateBase, QColor(values["bg_2"]))
    palette.setColor(QPalette.Text, QColor(values["txt_0"]))
    palette.setColor(QPalette.Button, QColor(values["bg_2"]))
    palette.setColor(QPalette.ButtonText, QColor(values["txt_0"]))
    palette.setColor(QPalette.Highlight, QColor(values["accent_row"]))
    palette.setColor(QPalette.HighlightedText, QColor(values["txt_0"]))
    palette.setColor(QPalette.ToolTipBase, QColor(values["bg_2"]))
    palette.setColor(QPalette.ToolTipText, QColor(values["txt_0"]))
    palette.setColor(QPalette.PlaceholderText, QColor(values["txt_2"]))
    app.setPalette(palette)
    return values
