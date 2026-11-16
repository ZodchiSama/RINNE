"""Experimental: other ways to lay out Rinne, switchable live (Layout button, or Ctrl+L).

Each layout has its own navigation and its own Your Week page; the other pages are shared:
  classic   the sidebar and the day-by-day agenda (Rinne as it is)
  timeline  an icon rail; tonight's episode as a hero; the week as seven columns of slots
  poster    a top bar; big cover art, "continue watching", a row of posters per day
  agenda    tabs along the bottom; calm and text-first: today open, other days one line each
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QToolButton, QWidget,
)

from .. import scheduler
from ..i18n import N_, _, _n, strftime
from . import icons, theme
from .common import ElidedLabel, badge, card, clear, hbox, label, page_margin, scroll_page, set_margins, vbox, watch_button
from .images import Cover

if TYPE_CHECKING:
    from .window import MainWindow

LAYOUTS = [("classic", N_("Classic")), ("timeline", N_("Timeline")), ("poster", N_("Poster wall")),
           ("agenda", N_("Minimal agenda"))]
NAV = [(N_("Your Week"), "week"), (N_("Up Next"), "next"), (N_("Library"), "library"), (N_("Stats"), "stats")]


def layout_name(key: str) -> str:
    return _(dict(LAYOUTS).get(key, key))


# =========================================================================== shared bits


class _Week:
    """This week, read once per refresh."""

    def __init__(self, win: MainWindow):
        st = win.state
        self.state, self.lib = st, st.library
        self.week = st.week
        self.today = date.today()
        self.start = date.fromisoformat(self.week.week_start) if self.week else self.today
        self.now = (self.today - self.start).days
        self.items = self.week.items if self.week else []

    def day(self, d: int) -> list[tuple[int, object]]:
        return [(n, i) for n, i in enumerate(self.items) if i.day == d]

    def on(self, d: int) -> date:
        return self.start + timedelta(days=d)

    def status(self, d: int) -> str:
        if scheduler.day_done(self.state, d):
            return "done"
        if scheduler.day_failed(self.state, d):
            return "failed"
        return "missed" if d < self.now and self.day(d) else ""

    def next_up(self):
        for n, it in self.day(self.now):
            if not it.done and it.mal_id in self.lib:
                return n, it
        return None


def tick_button(win: MainWindow, idx: int, done: bool, big: bool = False) -> QPushButton:
    b = QPushButton("✓" if done else "")
    b.setObjectName("layoutTick")
    side = theme.px(34 if big else 26)
    b.setFixedSize(side, side)
    b.setCursor(Qt.PointingHandCursor)
    b.setToolTip(_("Untick") if done else _("Mark watched"))
    b.setStyleSheet(
        f"QPushButton#layoutTick {{ border-radius: {side // 2}px; border: 2px solid "
        f"{theme.SUCCESS if done else theme.BORDER}; background: {theme.SUCCESS if done else 'transparent'};"
        f" color: {theme.ON_ACCENT}; font-weight: 800; }}"
        f" QPushButton#layoutTick:hover {{ border-color: {theme.ACCENT}; }}")
    b.clicked.connect(lambda: win.toggle_item(idx))
    return b


def _clickable_title(win: MainWindow, anime, name: str = "cardTitle", elide: bool = True) -> QWidget:
    t = ElidedLabel(anime.name, name) if elide else label(anime.name, name, wrap=True)
    t.setCursor(Qt.PointingHandCursor)
    t.mousePressEvent = lambda _e, a=anime: win.open_profile(a)
    return t


def _overtime_note(win: MainWindow) -> QWidget | None:
    days = scheduler.overtime_days(win.state)
    if not days:
        return None
    frame, lay = card("card", 12, 6, horizontal=True)
    frame.setStyleSheet(f"QFrame#card {{ border: 1px solid {theme.WARN}; }}")
    lay.addWidget(label(_n("Overtime: {n} day of last week is still open until tonight.",
                           "Overtime: {n} days of last week are still open until tonight.", len(days)),
                        "body", wrap=True), 1)
    b = QPushButton(_("Open in Classic"))
    b.setObjectName("ghost")
    b.clicked.connect(lambda: win.set_layout("classic"))
    lay.addWidget(b)
    return frame


def _hero(win: MainWindow, w: _Week, poster: bool) -> QWidget:
    """Tonight's next episode, big."""
    nxt = w.next_up()
    frame, lay = card("card", 22 if poster else 18, 18, horizontal=True)
    if nxt is None:
        todays = w.day(w.now)
        lay.addWidget(label(_("All caught up today ✓") if todays else _("Nothing planned today"), "h1", wrap=True))
        return frame
    idx, it = nxt
    a = w.lib[it.mal_id]
    if poster and a.cover_color:
        frame.setStyleSheet(f"QFrame#card {{ border: 1px solid {a.cover_color}; }}")
    lay.addWidget(Cover(a.image_url, a.name, 150 if poster else 96, 212 if poster else 136, 12), alignment=Qt.AlignTop)
    col = vbox(spacing=6)
    col.addWidget(label(_("Continue watching") if poster else _("Tonight"), "faint"))
    col.addWidget(_clickable_title(win, a, "h1", elide=False))
    total = f" / {a.episodes_total}" if a.episodes_total else ""
    col.addWidget(label(_("Episode {ep}").format(ep=it.episode) + total, "muted"))
    left = sum(1 for _n, i in w.day(w.now) if not i.done)
    col.addWidget(label(_n("{n} episode left today", "{n} episodes left today", left), "faint"))
    col.addStretch()
    row = hbox(spacing=10)
    mark = QPushButton(_("Mark watched"))
    mark.setObjectName("primary")
    mark.clicked.connect(lambda: win.toggle_item(idx))
    row.addWidget(mark)
    if (wb := watch_button(a)) is not None:
        row.addWidget(wb)
    row.addStretch()
    col.addLayout(row)
    lay.addLayout(col, 1)
    return frame


class _Page(QWidget):
    def __init__(self, win: MainWindow):
        super().__init__()
        self.win = win
        outer = vbox(self)
        self.area, inner = scroll_page()
        outer.addWidget(self.area)
        self.body = vbox(inner, 16)

    def refresh(self) -> None:
        scroll = self.area.verticalScrollBar().value()
        clear(self.body)
        set_margins(self.body, page_margin())
        self.build(_Week(self.win))
        self.body.addStretch()
        self.area.verticalScrollBar().setValue(scroll)

    def build(self, w: _Week) -> None:
        raise NotImplementedError


# =========================================================================== Timeline


class TimelineWeek(_Page):
    def build(self, w: _Week) -> None:
        head = hbox()
        head.addWidget(label(_("This week"), "h1"))
        head.addWidget(label(f"{strftime(w.start, '%d %b')} – {strftime(w.on(6), '%d %b')}", "muted"),
                       alignment=Qt.AlignBottom)
        head.addStretch()
        done = sum(i.done for i in w.items)
        head.addWidget(label(_("{done} / {n} watched").format(done=done, n=len(w.items)), "muted"))
        self.body.addLayout(head)
        if (ot := _overtime_note(self.win)) is not None:
            self.body.addWidget(ot)
        self.body.addWidget(_hero(self.win, w, poster=False))
        grid = QGridLayout()
        grid.setSpacing(theme.px(8))
        for d in range(7):
            col = QFrame()
            col.setObjectName("card")
            status = w.status(d)
            edge = {"done": theme.SUCCESS, "failed": theme.DANGER}.get(status, theme.ACCENT if d == w.now else "")
            if edge:
                col.setStyleSheet(f"QFrame#card {{ border: 2px solid {edge}; }}")
            if d < w.now and status != "done":
                col.setStyleSheet(col.styleSheet() + "QFrame#card { background: transparent; }")
            cl = vbox(col, 6, 8)
            top = hbox(spacing=4)
            top.addWidget(label(strftime(w.on(d), "%a"), "settingTitle"))
            top.addStretch()
            top.addWidget(label(str(w.on(d).day), "faint"))
            cl.addLayout(top)
            if status == "done":
                cl.addWidget(badge(_("Complete"), "badgeGreen"))
            elif status == "failed":
                cl.addWidget(badge(_("Failed"), "badgeRed"))
            elif d == w.now:
                cl.addWidget(badge(_("Today")))
            for idx, it in w.day(d):
                a = w.lib.get(it.mal_id)
                if a is None:
                    continue
                tile = QFrame()
                tl = vbox(tile, 4)
                tl.addWidget(Cover(a.image_url, a.name, 96, 54, 6), alignment=Qt.AlignHCenter)
                t = _clickable_title(self.win, a, "small")
                tl.addWidget(t)
                r = hbox(spacing=4)
                r.addWidget(label(_("Ep {ep}").format(ep=it.episode), "faint"))
                r.addStretch()
                r.addWidget(tick_button(self.win, idx, it.done))
                tl.addLayout(r)
                if it.done:
                    tile.setStyleSheet("QFrame { background: transparent; }")
                cl.addWidget(tile)
            if not w.day(d):
                cl.addWidget(label(_("Day off") if w.state.settings.day_amount(w.on(d).weekday()) == 0 else "—", "faint"))
            cl.addStretch()
            col.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            grid.addWidget(col, 0, d)
            grid.setColumnStretch(d, 1)
        holder = QWidget()
        holder.setLayout(grid)
        self.body.addWidget(holder)


# =========================================================================== Poster wall


class PosterWeek(_Page):
    def build(self, w: _Week) -> None:
        if (ot := _overtime_note(self.win)) is not None:
            self.body.addWidget(ot)
        self.body.addWidget(_hero(self.win, w, poster=True))
        for d in range(max(0, w.now), 7):
            entries = w.day(d)
            title = (_("Today") if d == w.now else _("Tomorrow") if d == w.now + 1
                     else strftime(w.on(d), "%A"))
            head = hbox(spacing=10)
            head.addWidget(label(title, "h2"))
            if w.status(d) == "done":
                head.addWidget(badge(_("Complete"), "badgeGreen"))
            head.addStretch()
            self.body.addLayout(head)
            if not entries:
                self.body.addWidget(label(_("Nothing planned"), "faint"))
                continue
            strip = QScrollArea()
            strip.setWidgetResizable(True)
            strip.setFrameShape(QFrame.NoFrame)
            strip.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            inner = QWidget()
            inner.setObjectName("page")
            row = hbox(inner, 14)
            for idx, it in entries:
                a = w.lib.get(it.mal_id)
                if a is None:
                    continue
                tile = QWidget()
                tl = vbox(tile, 6)
                cov = Cover(a.image_url, a.name, 150, 212, 12)
                cov.setCursor(Qt.PointingHandCursor)
                cov.mousePressEvent = lambda _e, a=a: self.win.open_profile(a)
                tl.addWidget(cov)
                tl.addWidget(ElidedLabel(a.name, "cardTitle"))
                r = hbox(spacing=6)
                r.addWidget(label(_("Episode {ep}").format(ep=it.episode), "faint"))
                r.addStretch()
                r.addWidget(tick_button(self.win, idx, it.done))
                tl.addLayout(r)
                tl.addStretch()
                tile.setFixedWidth(theme.px(150))
                row.addWidget(tile)
            row.addStretch()
            strip.setWidget(inner)
            strip.setFixedHeight(theme.px(290))
            self.body.addWidget(strip)


# =========================================================================== Minimal agenda


class AgendaWeek(_Page):
    def __init__(self, win: MainWindow):
        super().__init__(win)
        self.open_days: set[int] = set()

    def build(self, w: _Week) -> None:
        self.body.setSpacing(theme.px(4))
        if (ot := _overtime_note(self.win)) is not None:
            self.body.addWidget(ot)
        self.body.addWidget(label(_("Today · {date}").format(date=strftime(w.today, "%A %d")), "h1"))
        self.body.addSpacing(theme.px(6))
        todays = w.day(w.now)
        if not todays:
            self.body.addWidget(label(_("Nothing planned today."), "muted"))
        for idx, it in todays:
            self.body.addWidget(self._line(w, idx, it, big=True))
        self.body.addSpacing(theme.px(22))
        for d in range(7):
            if d == w.now:
                continue
            entries = w.day(d)
            row = QPushButton()
            row.setObjectName("agendaDay")
            row.setCursor(Qt.PointingHandCursor)
            row.setStyleSheet(f"QPushButton#agendaDay {{ text-align: left; border: none; padding: {theme.px(8)}px 0;"
                              f" color: {theme.MUTED if d < w.now else theme.TEXT}; background: transparent; }}"
                              f" QPushButton#agendaDay:hover {{ color: {theme.ACCENT}; }}")
            mark = {"done": "✓ ", "failed": "✕ "}.get(w.status(d), "")
            shows = " · ".join(f"{w.lib[i.mal_id].name} {i.episode}{' ✓' if i.done else ''}"
                               for _n, i in entries if i.mal_id in w.lib) or "—"
            row.setText(f"{mark}{strftime(w.on(d), '%a %d')}     {shows}")
            row.clicked.connect(lambda _c=False, d=d: self._toggle_day(d))
            self.body.addWidget(row)
            if d in self.open_days:
                for idx, it in entries:
                    self.body.addWidget(self._line(w, idx, it, big=False))

    def _line(self, w: _Week, idx: int, it, big: bool) -> QWidget:
        a = w.lib.get(it.mal_id)
        row = QWidget()
        lay = hbox(row, 12)
        lay.setContentsMargins(0 if big else theme.px(28), theme.px(4), 0, theme.px(4))
        lay.addWidget(tick_button(self.win, idx, it.done, big=big))
        if a is None:
            return row
        title = _clickable_title(self.win, a, "h2" if big else "body")
        lay.addWidget(title, 1)
        lay.addWidget(label(_("Episode {ep}").format(ep=it.episode), "muted"))
        if big and not it.done and (wb := watch_button(a)) is not None:
            lay.addWidget(wb)
        return row

    def _toggle_day(self, d: int) -> None:
        self.open_days ^= {d}
        self.refresh()


# =========================================================================== the host and the chrome


class WeekHost(QStackedWidget):
    """Page 0: shows the Your Week page of the current layout."""

    def __init__(self, win: MainWindow, classic: QWidget):
        super().__init__()
        self.win = win
        self.views = {"classic": classic, "timeline": TimelineWeek(win), "poster": PosterWeek(win),
                      "agenda": AgendaWeek(win)}
        for v in self.views.values():
            self.addWidget(v)

    def current(self) -> QWidget:
        return self.views.get(self.win.state.settings.ui_layout, self.views["classic"])

    def refresh(self) -> None:
        self.setCurrentWidget(self.current())
        self.current().refresh()


def build_rail(win: MainWindow) -> QFrame:
    """Timeline: icons only, down the left edge."""
    rail = QFrame()
    rail.setObjectName("sidebar")
    rail.setFixedWidth(theme.px(64))
    lay = vbox(rail, 6, 10)
    win.rail_buttons = []
    for n, (text, icon_name) in enumerate(NAV + [(N_("Settings"), "settings")]):
        if n == len(NAV):
            lay.addStretch()
        b = QToolButton()
        b.setObjectName("bnav")
        b.setIcon(icons.icon(icon_name))
        b.setIconSize(QSize(theme.px(22), theme.px(22)))
        b.setToolTip(_(text))
        b.setCheckable(True)
        b.setFixedSize(theme.px(44), theme.px(44))
        b.clicked.connect(lambda _c=False, n=n: win.open_settings() if n == len(NAV) else win._nav_to(n))
        lay.addWidget(b, alignment=Qt.AlignHCenter)
        win.rail_buttons.append(b)
    return rail


def build_topbar(win: MainWindow) -> QFrame:
    """Poster wall: name and tabs across the top."""
    bar = QFrame()
    bar.setObjectName("sidebar")
    lay = hbox(bar, 6)
    lay.setContentsMargins(theme.px(20), theme.px(8), theme.px(20), theme.px(8))
    from .. import DISPLAY_NAME
    lay.addWidget(label(DISPLAY_NAME, "brand"))
    lay.addSpacing(theme.px(24))
    win.top_buttons = []
    for n, (text, icon_name) in enumerate(NAV):
        b = QPushButton(_(text))
        b.setObjectName("nav")
        b.setCheckable(True)
        b.setCursor(Qt.PointingHandCursor)
        b.clicked.connect(lambda _c=False, n=n: win._nav_to(n))
        lay.addWidget(b)
        win.top_buttons.append(b)
    lay.addStretch()
    s = QPushButton(_("Settings"))
    s.setObjectName("nav")
    s.setCheckable(True)
    s.clicked.connect(lambda: win.open_settings())
    lay.addWidget(s)
    win.top_buttons.append(s)
    return bar
