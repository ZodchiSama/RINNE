"""Experimental: other ways to lay out Rinne, switchable live (Layout button, or Ctrl+L).

Each layout has its own navigation and its own Your Week page; the other pages are shared:
  classic   the sidebar and the day-by-day agenda (Rinne as it is)
  timeline  an icon rail; tonight's episode as a hero; the week as seven columns of slots
  gallery   a top bar; tonight as a wide banner, the week as seven columns of big posters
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

LAYOUTS = [("classic", N_("Classic")), ("timeline", N_("Timeline")), ("gallery", N_("Gallery"))]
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


# =========================================================================== Gallery


class PosterTile(QWidget):
    """A planned episode as a big poster that fills its column: the art, the title and episode
    over a shade at the bottom, and a tick in the corner. Click the tick to mark it watched,
    anywhere else to open the show."""

    RATIO = 1.42

    def __init__(self, win: MainWindow, idx: int, it, anime):
        super().__init__()
        self.win, self.idx, self.it, self.a = win, idx, it, anime
        self.setCursor(Qt.PointingHandCursor)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setMinimumWidth(theme.px(90))
        self._hover = False
        self.setToolTip(f"{anime.name} — " + _("Episode {ep}").format(ep=it.episode))
        from .images import cache
        cache().loaded.connect(self._loaded)  # a bound slot: dropped when the tile is deleted

    def _loaded(self, url: str) -> None:
        if url == self.a.image_url:
            self.update()

    def resizeEvent(self, e) -> None:
        h = int(self.width() * self.RATIO)
        if self.height() != h:
            self.setFixedHeight(h)
        super().resizeEvent(e)

    def _tick_rect(self):
        from PySide6.QtCore import QRectF
        s = theme.px(30)
        return QRectF(self.width() - s - theme.px(8), theme.px(8), s, s)

    def enterEvent(self, e) -> None:
        self._hover = True
        self.update()

    def leaveEvent(self, e) -> None:
        self._hover = False
        self.update()

    def mousePressEvent(self, e) -> None:
        if self._tick_rect().adjusted(-6, -6, 6, 6).contains(e.position()):
            self.win.toggle_item(self.idx)
        else:
            self.win.open_profile(self.a)

    def paintEvent(self, _e) -> None:
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QColor, QFont, QFontMetrics, QLinearGradient, QPainter, QPainterPath, QPen
        from .images import cache
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect())
        radius = theme.px(12)
        clip = QPainterPath()
        clip.addRoundedRect(r, radius, radius)
        p.setClipPath(clip)
        dpr = self.devicePixelRatioF() or 1.0
        p.drawPixmap(0, 0, cache().cover(self.a.image_url, self.a.name, self.width(), self.height(), 0, dpr))
        shade = QLinearGradient(0, r.height() * 0.45, 0, r.height())
        shade.setColorAt(0, QColor(0, 0, 0, 0))
        shade.setColorAt(1, QColor(0, 0, 0, 225))
        p.fillRect(r, shade)
        if self.it.done:
            p.fillRect(r, QColor(10, 12, 18, 140))
        pad = theme.px(10)
        f = QFont(self.font())
        f.setPixelSize(theme.px(13))
        f.setBold(True)
        p.setFont(f)
        fm = QFontMetrics(f)
        text_w = int(r.width() - 2 * pad)
        words = self.a.name.split()
        lines, line = [], ""
        for w in words:
            trial = (line + " " + w).strip()
            if fm.horizontalAdvance(trial) <= text_w or not line:
                line = trial
            else:
                lines.append(line)
                line = w
        lines.append(line)
        if len(lines) > 2:
            lines = [lines[0], fm.elidedText(" ".join(lines[1:]), Qt.ElideRight, text_w)]
        lines = [fm.elidedText(x, Qt.ElideRight, text_w) for x in lines]
        f2 = QFont(f)
        f2.setBold(False)
        f2.setPixelSize(theme.px(11))
        y = r.height() - pad - QFontMetrics(f2).height()
        p.setFont(f2)
        p.setPen(QColor(235, 235, 245, 200))
        total = f" / {self.a.episodes_total}" if self.a.episodes_total else ""
        p.drawText(QRectF(pad, y, text_w, QFontMetrics(f2).height()), Qt.AlignLeft,
                   _("Episode {ep}").format(ep=self.it.episode) + total)
        p.setFont(f)
        p.setPen(QColor(255, 255, 255))
        for i, ln in enumerate(reversed(lines)):
            y -= fm.height()
            p.drawText(QRectF(pad, y, text_w, fm.height()), Qt.AlignLeft, ln)
        p.setClipping(False)
        t = self._tick_rect()
        if self.it.done:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(theme.SUCCESS))
            p.drawEllipse(t)
            p.setPen(QPen(QColor(255, 255, 255), theme.px(2.4)))
            p.drawLine(t.left() + t.width() * .28, t.top() + t.height() * .52, t.left() + t.width() * .44, t.top() + t.height() * .68)
            p.drawLine(t.left() + t.width() * .44, t.top() + t.height() * .68, t.left() + t.width() * .74, t.top() + t.height() * .34)
        else:
            p.setBrush(QColor(0, 0, 0, 120))
            p.setPen(QPen(QColor(255, 255, 255, 230 if self._hover else 160), theme.px(2)))
            p.drawEllipse(t)
        border = QColor(theme.ACCENT) if self._hover else QColor(255, 255, 255, 18)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(border, theme.px(2 if self._hover else 1)))
        p.drawRoundedRect(r.adjusted(1, 1, -1, -1), radius, radius)
        p.end()


class Banner(QFrame):
    """Tonight's episode across the top: the show's banner art (or cover), shaded on the left
    for the text and buttons laid over it."""

    def __init__(self, url: str, title: str):
        super().__init__()
        self.url, self.title = url, title
        self.setObjectName("banner")
        self.setFixedHeight(theme.px(210))
        from .images import cache
        if url:
            cache().loaded.connect(self._loaded)

    def _loaded(self, url: str) -> None:
        if url == self.url:
            self.update()

    def paintEvent(self, e) -> None:
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath
        from .images import cache
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect())
        clip = QPainterPath()
        clip.addRoundedRect(r, theme.px(16), theme.px(16))
        p.setClipPath(clip)
        p.fillRect(r, QColor(theme.SURFACE or "#1b1d2a"))
        if self.url:
            p.drawPixmap(0, 0, cache().cover(self.url, self.title, self.width(), self.height(), 0,
                                             self.devicePixelRatioF() or 1.0))
        g = QLinearGradient(0, 0, r.width(), 0)
        g.setColorAt(0, QColor(8, 9, 14, 240))
        g.setColorAt(0.45, QColor(8, 9, 14, 170))
        g.setColorAt(1, QColor(8, 9, 14, 40))
        p.fillRect(r, g)
        p.end()
        super().paintEvent(e)


class GalleryWeek(_Page):
    """Big art, no gaps: tonight as a banner, then the whole week as seven columns of posters."""

    def build(self, w: _Week) -> None:
        self.body.setSpacing(theme.px(14))
        if (ot := _overtime_note(self.win)) is not None:
            self.body.addWidget(ot)
        self.body.addWidget(self._banner(w))
        grid = QGridLayout()
        grid.setHorizontalSpacing(theme.px(10))
        grid.setVerticalSpacing(theme.px(10))
        for d in range(7):
            status = w.status(d)
            head = QWidget()
            hl = hbox(head, 6)
            day = label(strftime(w.on(d), "%a"), "h2")
            if d == w.now:
                day.setStyleSheet(f"color: {theme.ACCENT};")
            hl.addWidget(day)
            hl.addWidget(label(str(w.on(d).day), "faint"), alignment=Qt.AlignBottom)
            hl.addStretch()
            if status == "done":
                hl.addWidget(label("✓", "badgeGreen"))
            elif status == "failed":
                hl.addWidget(label("✕", "badgeRed"))
            entries = w.day(d)
            if entries:
                done = sum(i.done for _n, i in entries)
                hl.addWidget(label(f"{done}/{len(entries)}", "faint"))
            grid.addWidget(head, 0, d)
            col = QWidget()
            cl = vbox(col, theme.px(10))
            for idx, it in entries:
                a = w.lib.get(it.mal_id)
                if a is not None:
                    cl.addWidget(PosterTile(self.win, idx, it, a))
            if not entries:
                off = w.state.settings.day_amount(w.on(d).weekday()) == 0
                cl.addWidget(label(_("Day off") if off else "—", "faint"), alignment=Qt.AlignHCenter)
            cl.addStretch()
            col.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            grid.addWidget(col, 1, d, alignment=Qt.AlignTop)
            grid.setColumnStretch(d, 1)
        holder = QWidget()
        holder.setLayout(grid)
        self.body.addWidget(holder)

    def _banner(self, w: _Week) -> QWidget:
        nxt = w.next_up()
        a = w.lib[nxt[1].mal_id] if nxt else None
        b = Banner((a.banner_url or a.image_url) if a else "", a.name if a else "")
        lay = hbox(b, 18)
        lay.setContentsMargins(theme.px(24), theme.px(20), theme.px(24), theme.px(20))
        if a is None:
            todays = w.day(w.now)
            lay.addWidget(label(_("All caught up today ✓") if todays else _("Nothing planned today"), "h1"))
            lay.addStretch()
            return b
        idx, it = nxt
        lay.addWidget(Cover(a.image_url, a.name, 118, 168, 10), alignment=Qt.AlignVCenter)
        col = vbox(spacing=4)
        col.addStretch()
        col.addWidget(label(_("Up next tonight"), "faint"))
        title = _clickable_title(self.win, a, "h1", elide=True)
        col.addWidget(title)
        total = f" / {a.episodes_total}" if a.episodes_total else ""
        left = sum(1 for _n, i in w.day(w.now) if not i.done)
        col.addWidget(label(_("Episode {ep}").format(ep=it.episode) + total + "  ·  "
                            + _n("{n} episode left today", "{n} episodes left today", left), "muted"))
        col.addSpacing(theme.px(6))
        row = hbox(spacing=10)
        mark = QPushButton(_("Mark watched"))
        mark.setObjectName("primary")
        mark.clicked.connect(lambda: self.win.toggle_item(idx))
        row.addWidget(mark)
        if (wb := watch_button(a)) is not None:
            row.addWidget(wb)
        row.addStretch()
        col.addLayout(row)
        col.addStretch()
        lay.addLayout(col, 1)
        return b


# =========================================================================== the host and the chrome


class WeekHost(QStackedWidget):
    """Page 0: shows the Your Week page of the current layout."""

    def __init__(self, win: MainWindow, classic: QWidget):
        super().__init__()
        self.win = win
        self.views = {"classic": classic, "timeline": TimelineWeek(win), "gallery": GalleryWeek(win)}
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
    """Gallery: name and tabs across the top."""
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
