"""Welcome back: the first time Rinne opens each day, a friendly look at today before the app.

A greeting for the time of day, today's episodes (covers), what airs today from your list, your
streak, and Overtime's clock if it's running. Dismiss with the button, Esc, or a click outside.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QFrame, QPushButton, QWidget

from .. import scheduler
from ..i18n import _, _n, strftime
from ..models import DROPPED
from . import theme
from .common import ElidedLabel, badge, card, hbox, label, vbox
from .images import Cover

if TYPE_CHECKING:
    from .window import MainWindow


def greeting(now: datetime, name: str = "") -> str:
    h = now.hour
    text = (_("Good morning") if 5 <= h < 12 else _("Good afternoon") if 12 <= h < 18
            else _("Good evening") if 18 <= h < 23 else _("Up late"))
    return f"{text}, {name}" if name else text


def user_name(win: MainWindow) -> str:
    s = win.state.settings
    return s.mal_username or s.anilist_username or s.shikimori_username or ""


def should_show(win: MainWindow, today: date | None = None) -> bool:
    s = win.state.settings
    return bool(win.state.onboarded and win.state.week and s.welcome_back
                and s.last_welcome != (today or date.today()).isoformat())


class WelcomeBack(QWidget):
    """Covers the window; the card in the middle holds today."""

    def __init__(self, win: MainWindow):
        super().__init__(win.centralWidget())
        self.win = win
        self.setAttribute(Qt.WA_StyledBackground, False)
        outer = vbox(self)
        outer.addStretch()
        row = hbox()
        row.addStretch()
        self.card, lay = card("card", 28, 14)
        self.card.setMaximumWidth(theme.px(760))
        self.card.setStyleSheet(f"QFrame#card {{ background: {theme.SURFACE}; border: 1px solid {theme.BORDER}; }}")
        row.addWidget(self.card, 1)
        row.addStretch()
        outer.addLayout(row)
        outer.addStretch()
        self._fill(lay)
        parent = self.parentWidget()
        parent.installEventFilter(self)
        self.setGeometry(parent.rect())
        self.setFocusPolicy(Qt.StrongFocus)

    def _fill(self, lay) -> None:
        win, st = self.win, self.win.state
        now = datetime.now()
        lay.addWidget(label(greeting(now, user_name(win)), "h1"))
        lay.addWidget(label(strftime(now.date(), "%A, %d %B").replace(" 0", " "), "muted"))

        todays = win._today_items()
        left = [i for i in todays if not i.done]
        if not todays:
            line = _("Nothing planned today. A day off, or a good day to start something new.")
        elif not left:
            line = _("You've watched everything planned for today. Nice work!")
        else:
            line = _n("{n} episode planned today.", "{n} episodes planned today.", len(left))
        lay.addWidget(label(line, "body", wrap=True))
        if todays:
            strip = hbox(spacing=12)
            for it in todays[:6]:
                a = st.library.get(it.mal_id)
                if a is None:
                    continue
                col = vbox(spacing=4)
                cov = Cover(a.image_url, a.name, 96, 136, 10)
                if it.done:
                    from PySide6.QtWidgets import QGraphicsOpacityEffect
                    fx = QGraphicsOpacityEffect(cov)
                    fx.setOpacity(0.45)
                    cov.setGraphicsEffect(fx)
                col.addWidget(cov)
                t = ElidedLabel(a.name, "small")
                t.setFixedWidth(theme.px(96))
                col.addWidget(t)
                col.addWidget(label(("✓ " if it.done else "") + _("Episode {ep}").format(ep=it.episode), "muted"))
                strip.addLayout(col)
            strip.addStretch()
            lay.addLayout(strip)

        facts = hbox(spacing=8)
        if scheduler.overtime_days(st) and st.overtime_until:
            mins = max(0, int((datetime.fromisoformat(st.overtime_until) - now).total_seconds() // 60))
            h, m = divmod(mins, 60)
            days = len(scheduler.overtime_days(st))
            facts.addWidget(badge(_n("Overtime: {n} day to save", "Overtime: {n} days to save", days)
                                  + " · " + (_("{h}h {m:02d}m left").format(h=h, m=m) if h
                                             else _n("{n} minute left", "{n} minutes left", m)), "badgeAmber"))
        airing = []
        for a in st.library.values():
            if a.status == DROPPED or a.excluded or not a.next_airing:
                continue
            try:
                when = datetime.fromisoformat(a.next_airing)
            except ValueError:
                continue
            if when.date() == now.date():
                airing.append((when, a))
        for when, a in sorted(airing, key=lambda x: x[0])[:3]:
            facts.addWidget(badge(_("{name} ep {ep} airs {time}").format(
                name=a.name if len(a.name) <= 28 else a.name[:27] + "…", ep=a.next_episode,
                time=strftime(when, "%H:%M")), "badge"))
        from ..stats import compute
        streak = compute(st).goal_streak
        if streak >= 2:
            facts.addWidget(badge(_n("{n} day streak", "{n} day streak", streak) + " 🔥", "badgeGreen"))
        facts.addStretch()
        lay.addLayout(facts)

        lay.addSpacing(theme.px(6))
        buttons = hbox(spacing=10)
        buttons.addStretch()
        never = QPushButton(_("Don't show this again"))
        never.setObjectName("ghost")
        never.clicked.connect(self._never)
        buttons.addWidget(never)
        go = QPushButton(_("Let's go") if left else _("Open Rinne"))
        go.setObjectName("primary")
        go.clicked.connect(self.close_it)
        buttons.addWidget(go)
        lay.addLayout(buttons)
        go.setFocus()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0, 150))
        p.end()

    def eventFilter(self, obj, event) -> bool:
        if obj is self.parentWidget() and event.type() == QEvent.Resize:
            self.setGeometry(obj.rect())
        return False

    def mousePressEvent(self, e) -> None:
        if not self.card.geometry().contains(e.position().toPoint()):
            self.close_it()

    def keyPressEvent(self, e) -> None:
        if e.key() in (Qt.Key_Escape, Qt.Key_Return, Qt.Key_Enter):
            self.close_it()

    def close_it(self) -> None:
        self.win.state.settings.last_welcome = date.today().isoformat()
        self.win.save()
        self.hide()
        self.deleteLater()

    def _never(self) -> None:
        self.win.state.settings.welcome_back = False
        self.close_it()


def show_if_due(win: MainWindow) -> WelcomeBack | None:
    if not should_show(win):
        return None
    w = WelcomeBack(win)
    w.show()
    w.raise_()
    w.setFocus()
    return w
