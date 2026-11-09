"""Your Week: the Sunday–Saturday plan, with a card per show each day."""

from __future__ import annotations

import math
import random
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from PySide6.QtCore import (
    QEasingCurve, QMimeData, QPoint, QPointF, QPropertyAnimation, QRectF, Qt, QTimer, QVariantAnimation, Signal,
)
from PySide6.QtGui import QColor, QDrag, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication, QFrame, QGraphicsOpacityEffect, QGridLayout, QPushButton, QScrollArea, QSizePolicy, QToolButton,
    QWidget,
)

from .. import artwork, models, scheduler
from ..i18n import _, month_name, _n, strftime, weekday_name
from ..models import EPISODES, Anime
from . import theme
from .common import (
    ElidedLabel, FlowLayout, airing_text, badge, button_row, card, clear, fmt_minutes, hbox, label,
    page_margin, progress, progress_text, scroll_page, set_margins, two_line_label, vbox, watch_button,
)
from .images import Cover
from .share import share_menu, week_share_menu

if TYPE_CHECKING:
    from .window import MainWindow

CELEBRATION_MS = 1700  # check + confetti, before the finished day folds away
FOLD_MS = 380


def open_slot(n: int) -> QFrame:
    """A slot of the day's amount with nothing planned in it (yet)."""
    frame = QFrame()
    frame.setObjectName("openSlot")
    frame.setStyleSheet(f"QFrame#openSlot {{ border: 1px dashed {theme.BORDER}; border-radius: {theme.px(12)}px; }}")
    lay = vbox(frame, 2, 12)
    lay.addWidget(label(_("Slot {n}").format(n=n), "small"))
    lay.addWidget(label(_("Open"), "faint"))
    frame.setToolTip(_("Nothing is planned here yet. It fills when the plan is refreshed, or when "
                       "one of your shows has a new episode out."))
    frame.setMinimumWidth(theme.px(140))
    return frame


class ShowDayCard(QFrame):
    """One show's episodes for one day, stacked in a single card."""

    toggled = Signal(int)  # index into state.week.items
    opened = Signal()

    def __init__(self, anime: Anime | None, entries: list[tuple[int, object]], missed: bool, parent=None,
                 first_slot: int = 0):
        super().__init__(parent)
        self.setObjectName("episode")
        if theme.COMPACT:
            # Take the column's width rather than the content's, so wider fonts (Windows) can't
            # push a phone layout sideways; titles elide and lines wrap instead.
            self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        else:
            self.setFixedWidth(theme.px(300))
        mal_id = entries[0][1].mal_id
        details = artwork.episodes(anime) if anime else {}
        title = anime.name if anime else f"#{mal_id}"
        total = anime.episodes_total if anime else 0
        all_done = all(it.done for _, it in entries)
        self.setProperty("missed", missed and not all_done)
        self.setProperty("finale", any(total and it.episode == total and not it.done for _, it in entries))

        lay = hbox(self, 12, 10)
        lay.addWidget(Cover(anime.image_url if anime else "", title, 46, 66, 7), alignment=Qt.AlignTop)
        col = vbox(spacing=4)
        if theme.COMPACT:
            col.addWidget(ElidedLabel(title, "cardTitle"))
        else:
            col.addWidget(two_line_label(title, theme.px(300 - 46 - 24 - 20)))
        eps = [it.episode for _, it in entries]
        if len(eps) > 1:
            span = _("Episodes {value}–{value2}").format(value=eps[0], value2=eps[-1]) if eps == list(range(eps[0], eps[-1] + 1)) \
                else "Episodes " + ", ".join(map(str, eps))
            col.addWidget(label(span, "faint", wrap=True))

        for k, (idx, it) in enumerate(entries):
            row_w = QWidget()
            row = hbox(row_w, 8)
            ep = details.get(str(it.episode)) or {}
            ep_title = artwork.episode_title(ep, models.title_language) if ep else ""
            if ep.get("image"):
                row.addWidget(Cover(ep["image"], str(it.episode), 52, 30, 4))
            text = vbox(spacing=0)
            head = hbox(spacing=6)
            if first_slot:  # a day of 2+ episodes: which of its slots this is
                head.addWidget(badge(_("Slot {n}").format(n=first_slot + k), "badge"))
            head.addWidget(label(_("Episode {episode}").format(episode=it.episode), "small"))
            if total and it.episode == total:
                head.addWidget(badge(_("Finale")))
            elif it.episode == 1:
                head.addWidget(badge(_("New"), "badgeGreen"))
            head.addStretch()
            text.addLayout(head)
            if ep_title:
                text.addWidget(ElidedLabel(ep_title, "epTitle"))
            row.addLayout(text, 1)
            check = QToolButton()
            check.setObjectName("check")
            check.setCheckable(True)
            check.setChecked(it.done)
            check.setText("✓" if it.done else "")
            check.setCursor(Qt.PointingHandCursor)
            check.setToolTip((_("Mark as unwatched") if it.done else _("Mark as watched")) + _(" — episode {episode}").format(episode=it.episode))
            check.clicked.connect(lambda _=False, i=idx: self.toggled.emit(i))
            row.addWidget(check)
            tips = [_("{title} — episode {episode}").format(title=title, episode=it.episode) + (f": {ep_title}" if ep_title else "")]
            if ep.get("airdate"):
                tips.append(_("Aired {airdate}").format(airdate=ep['airdate']))
            if ep.get("overview"):
                tips.append(ep["overview"][:220] + ("…" if len(ep["overview"]) > 220 else ""))
            if it.note:
                tips.append(it.note)
            if missed and not it.done:
                tips.append(_("Missed — tick it if you watched it; the day counts as failed if it's unfinished when the week ends"))
            row_w.setToolTip("\n".join(tips))
            if it.done and not all_done:
                fx = QGraphicsOpacityEffect(row_w)
                fx.setOpacity(0.45)
                row_w.setGraphicsEffect(fx)
            col.addWidget(row_w)
        watch = watch_button(anime) if anime else None
        if watch is not None and not all_done:
            col.addWidget(watch, alignment=Qt.AlignLeft)
        col.addStretch()
        lay.addLayout(col, 1)

        if anime and anime.genres:
            self.setToolTip(f"{title}\n{', '.join(anime.genres[:5])}")
        if all_done:
            fx = QGraphicsOpacityEffect(self)
            fx.setOpacity(0.45)
            self.setGraphicsEffect(fx)
        self.setCursor(Qt.PointingHandCursor)
        self.mal_id = mal_id
        self.on: date | None = None  # set by the week page; enables dragging
        self._press = None
        self._dragged = False

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._press, self._dragged = event.position().toPoint(), False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if (self._press is not None and self.on is not None and event.buttons() & Qt.LeftButton
                and (event.position().toPoint() - self._press).manhattanLength() >= QApplication.startDragDistance()):
            self._dragged = True
            self._press = None
            drag = QDrag(self)
            mime = QMimeData()
            mime.setData(DRAG_MIME, f"{self.mal_id}|{self.on.isoformat()}".encode())
            drag.setMimeData(mime)
            pix = self.grab()
            drag.setPixmap(pix.scaledToWidth(max(1, pix.width() * 3 // 4), Qt.SmoothTransformation))
            drag.setHotSpot(QPoint(theme.px(20), theme.px(20)))
            drag.exec(Qt.MoveAction)
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and not self._dragged:
            self.opened.emit()
        self._press = None
        super().mouseReleaseEvent(event)


DRAG_MIME = "application/x-rinne-show"


class DayRow(QFrame):
    """One day of the agenda: date and daily amount on the left, episode cards flowing right."""

    amount_changed = Signal(int, int)  # day, delta
    moved = Signal(int, object, object)  # mal_id, from date, to date
    reordered = Signal(object, list)  # date, mal_ids in the new order

    folded = Signal()  # a completed day was unfolded and wants to fold again

    def __init__(self, day: int, on: date, today: date, amount: int, by_episodes: bool,
                 minutes: int, count: int, parent=None, status: str = ""):
        super().__init__(parent)
        self.setObjectName("day")
        self.setProperty("today", on == today)
        self.setProperty("past", on < today)

        step = 1 if by_episodes else 15
        minus = QToolButton(text="−")
        plus = QToolButton(text="+")
        for b, d, tip in ((minus, -step, _("Watch less this day")), (plus, step, _("Watch more this day"))):
            b.setObjectName("stepper")
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip(tip)
            b.clicked.connect(lambda _=False, d=d: self.amount_changed.emit(day, d))
        if amount == 0:
            text = _("Day off")
        elif by_episodes:
            text = _n("{n} episode", "{n} episodes", amount)
        else:
            text = _("{n} min").format(n=amount)
        value = label(text, "small")
        value.setAlignment(Qt.AlignCenter)
        summary = _("{n} ep · {time}").format(n=count, time=fmt_minutes(minutes)) if count else ""

        if theme.COMPACT:
            # Phone: day header on top, then one card per line.
            col = vbox(self, 8, 12)
            head = hbox(spacing=8)
            head.addWidget(label(weekday_name(on.weekday()), "h2"))
            if on == today:
                head.addWidget(badge(_("Today")))
            self._status_badge(head, status)
            head.addStretch()
            col.addLayout(head)
            sub = hbox(spacing=6)
            sub.addWidget(label(f"{on.day} {month_name(on.month, short=True)}" + (f" · {summary}" if summary else ""),
                                "faint"), 1)
            sub.addWidget(minus)
            value.setMinimumWidth(theme.px(64))
            sub.addWidget(value)
            sub.addWidget(plus)
            col.addLayout(sub)
            self.cards = QWidget()
            self.flow = vbox(self.cards, 8)
            col.addWidget(self.cards)
            return

        row = hbox(self, 18, 14)
        side = vbox(spacing=6)
        head = hbox(spacing=8)
        head.addWidget(label(weekday_name(on.weekday()), "h2"))
        if on == today:
            head.addWidget(badge(_("Today")))
        head.addStretch()
        side.addLayout(head)
        status_line = hbox(spacing=6)
        self._status_badge(status_line, status)
        status_line.addStretch()
        if status:
            side.addLayout(status_line)
        side.addWidget(label(strftime(on, "%d %B").lstrip("0"), "faint"))
        amt = hbox(spacing=6)
        amt.addWidget(minus)
        amt.addWidget(value, 1)
        amt.addWidget(plus)
        side.addLayout(amt)
        side.addWidget(label(summary, "faint"))
        side.addStretch()
        side_w = QWidget()
        side_w.setLayout(side)
        side_w.setFixedWidth(theme.px(176))
        row.addWidget(side_w)

        self.cards = QWidget()
        self.flow = FlowLayout(self.cards, 10)
        row.addWidget(self.cards, 1)

    def _status_badge(self, lay, status: str) -> None:
        if status == "unfinished":
            b = badge(_("Unfinished"), "badgeAmber")
            b.setToolTip(_("Still waiting to be finished. Days left unfinished when the week ends "
                         "count as failed in Stats."))
            lay.addWidget(b)
        elif status == "failed":
            b = badge(_("Rescheduled"), "badgeRed")
            b.setToolTip(_("Its unwatched episodes were moved to later days. The day counts as failed."))
            lay.addWidget(b)
        elif status == "complete":
            lay.addWidget(badge(_("✓ Complete"), "badgeGreen"))
            fold = QToolButton(text=_("Fold"))
            fold.setObjectName("linkButton")
            fold.setCursor(Qt.PointingHandCursor)
            fold.clicked.connect(self.folded.emit)
            lay.addWidget(fold)

    def add(self, w: QWidget) -> None:
        self.flow.addWidget(w)

    # ---- drag & drop: move a show here from another day, or reorder within this day
    def enable_drops(self, on: date) -> None:
        self.on = on
        self.setAcceptDrops(True)

    def _cards(self) -> list:
        return [c for c in self.cards.findChildren(ShowDayCard, options=Qt.FindDirectChildrenOnly)]

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasFormat(DRAG_MIME):
            event.acceptProposedAction()
            self.setProperty("dropTarget", True)
            self.style().unpolish(self)
            self.style().polish(self)

    def dragLeaveEvent(self, event) -> None:
        self.setProperty("dropTarget", False)
        self.style().unpolish(self)
        self.style().polish(self)

    def dropEvent(self, event) -> None:
        self.dragLeaveEvent(event)
        try:
            mal_s, from_s = bytes(event.mimeData().data(DRAG_MIME)).decode().split("|")
            mal_id, from_date = int(mal_s), date.fromisoformat(from_s)
        except ValueError:
            return
        event.acceptProposedAction()
        if from_date != self.on:
            self.moved.emit(mal_id, from_date, self.on)
            return
        # Same day: put the dragged show before the card it was dropped on.
        pos = self.cards.mapFrom(self, event.position().toPoint())
        order = [c.mal_id for c in self._cards()]
        target = next((c.mal_id for c in self._cards() if c.geometry().contains(pos)), None)
        if mal_id in order:
            order.remove(mal_id)
        order.insert(order.index(target) if target in order else len(order), mal_id)
        self.reordered.emit(self.on, order)

    def finish(self, empty_text: str) -> None:
        if self.flow.count() == 0:
            self.flow.addWidget(label(empty_text, "muted"))


class WatchingCard(QFrame):
    opened = Signal()

    def __init__(self, anime: Anime, parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        self.setProperty("clickable", True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedWidth(theme.px(156))
        lay = vbox(self, 8, 10)
        lay.addWidget(Cover(anime.image_url, anime.name, 134, 190, 10), alignment=Qt.AlignHCenter)
        lay.addWidget(two_line_label(anime.name, theme.px(134)))
        lay.addWidget(progress(anime))
        meta = hbox(spacing=6)
        meta.addWidget(label(progress_text(anime), "small"))
        meta.addStretch()
        if air := airing_text(anime):
            meta.addWidget(badge(air, "badgeAmber"))
        lay.addLayout(meta)
        flags = [badge(_("Paused"), "chipLabel")] if anime.paused else []
        if anime.pinned:
            flags.append(badge(_("📌 Pinned")))
        if anime.pace:
            flags.append(badge(_("{pace}/day").format(pace=anime.pace), "chipLabel"))
        if flags:
            lay.addWidget(button_row(*flags, spacing=4))
        if anime.paused:
            fx = QGraphicsOpacityEffect(self)
            fx.setOpacity(0.55)
            self.setGraphicsEffect(fx)
        lay.addStretch()
        self.setToolTip(", ".join(anime.genres[:6]))

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.opened.emit()
        super().mouseReleaseEvent(event)


def stat(value: str, caption: str) -> QFrame:
    frame, lay = card("stat", 14, 2)
    lay.addWidget(label(value, "statValue"))
    lay.addWidget(label(caption, "statLabel", wrap=True))  # wraps rather than widening a phone layout
    return frame


class CompletedDay(QFrame):
    """A finished day, folded to one line. "Show" unfolds it, e.g. to untick a mistake."""

    unfold = Signal()

    def __init__(self, on: date, today: date, count: int, minutes: int, shows: int, parent=None):
        super().__init__(parent)
        self.setObjectName("dayDone")
        row = hbox(self, 12, 12)
        check = label("✓", "doneCheck")
        check.setAlignment(Qt.AlignCenter)
        check.setFixedSize(theme.px(30), theme.px(30))
        row.addWidget(check)
        when = _("Today") if on == today else weekday_name(on.weekday())
        title = label(f"{when} · {on.day} {month_name(on.month, short=True)}", "cardTitle")
        detail = label(_n("Day complete · {n} episode", "Day complete · {n} episodes", count)
                       + f" · {fmt_minutes(minutes)}"
                       + (" · " + _n("{n} show", "{n} shows", shows) if shows > 1 else ""), "faint", wrap=True)
        if theme.COMPACT:
            col = vbox(spacing=0)
            col.addWidget(title)
            col.addWidget(detail)
            row.addLayout(col, 1)
        else:
            row.addWidget(title)
            row.addWidget(detail, 1)
        show = QPushButton(_("Show"))
        show.setObjectName("ghost")
        show.setCursor(Qt.PointingHandCursor)
        show.clicked.connect(self.unfold.emit)
        row.addWidget(show)


class Celebration(QWidget):
    """Plays over a day that was just completed: the day dims, a check pops in with a burst
    of confetti, then `finished` fires so the page can fold the day away."""

    finished = Signal()

    def __init__(self, parent: QWidget, title: str, subtitle: str):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.title, self.subtitle = title, subtitle
        self.t = 0.0
        colors = [theme.SUCCESS, theme.ACCENT, theme.ACCENT_2, theme.WARN]
        rnd = random.Random()
        self.bits = [(rnd.uniform(0, 2 * math.pi), rnd.uniform(0.35, 1.0), rnd.choice(colors),
                      rnd.uniform(3, 6.5), rnd.uniform(-6, 6)) for _ in range(46)]
        self.anim = QVariantAnimation(self, startValue=0.0, endValue=1.0, duration=CELEBRATION_MS)
        self.anim.valueChanged.connect(self._step)
        self.anim.finished.connect(self.finished.emit)
        self.setGeometry(parent.rect())
        self.raise_()
        self.show()
        self.anim.start()

    def _step(self, v) -> None:
        self.t = float(v)
        self.setGeometry(self.parentWidget().rect())
        self.update()

    def paintEvent(self, event) -> None:
        t = self.t
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect())
        # Dim the day.
        veil = QColor(theme.SURFACE)
        veil.setAlphaF(0.9 * min(1.0, t / 0.18))
        p.setPen(Qt.NoPen)
        p.setBrush(veil)
        p.drawRoundedRect(r.adjusted(1, 1, -1, -1), theme.px(14), theme.px(14))
        cx, cy = r.center().x(), r.center().y() - theme.px(10)
        # Confetti: shoots out from the check, then falls and fades.
        if t > 0.08:
            k = (t - 0.08) / 0.92
            reach = min(r.width(), r.height() * 2.2) * 0.42
            for angle, speed, color, size, spin in self.bits:
                d = reach * speed * (1 - (1 - min(1.0, k * 1.6)) ** 3)
                x = cx + math.cos(angle) * d
                y = cy + math.sin(angle) * d * 0.62 + theme.px(70) * k * k
                c = QColor(color)
                c.setAlphaF(max(0.0, 1.0 - max(0.0, k - 0.55) / 0.45))
                p.save()
                p.translate(x, y)
                p.rotate(spin * 60 * k)
                p.setBrush(c)
                p.drawRoundedRect(QRectF(-size, -size / 2.4, size * 2, size / 1.2), 1.5, 1.5)
                p.restore()
        # The check pops in with a little overshoot.
        if t > 0.05:
            k = min(1.0, (t - 0.05) / 0.3)
            scale = 1 + 2.4 * (k - 1) ** 3 + 1.4 * (k - 1) ** 2  # ease-out-back
            rad = theme.px(26) * scale
            p.setBrush(QColor(theme.SUCCESS))
            p.drawEllipse(QPointF(cx, cy), rad, rad)
            pen = QPen(QColor(theme.SURFACE), max(2.5, rad / 6.5))
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            p.setPen(pen)
            u = rad / 26
            p.drawPolyline([QPointF(cx - 11 * u, cy + 1 * u), QPointF(cx - 3 * u, cy + 9 * u),
                            QPointF(cx + 12 * u, cy - 8 * u)])
            p.setPen(Qt.NoPen)
        # Text fades in under the check.
        if t > 0.2:
            a = min(1.0, (t - 0.2) / 0.2)
            f = QFont(self.font())
            f.setPixelSize(theme.px(18))
            f.setWeight(QFont.Bold)
            p.setFont(f)
            c = QColor(theme.TEXT)
            c.setAlphaF(a)
            p.setPen(c)
            top = cy + theme.px(34)
            p.drawText(QRectF(r.left(), top, r.width(), theme.px(26)), Qt.AlignCenter, self.title)
            f.setPixelSize(theme.px(13))
            f.setWeight(QFont.Normal)
            p.setFont(f)
            c = QColor(theme.MUTED)
            c.setAlphaF(a)
            p.setPen(c)
            p.drawText(QRectF(r.left(), top + theme.px(26), r.width(), theme.px(20)), Qt.AlignCenter,
                       self.subtitle)
        p.end()


def week_strip(state, start: date, today: date) -> QWidget:
    """Sun–Sat at a glance: complete, unfinished (still waiting), today, upcoming, day off."""
    host = QWidget()
    row = hbox(host, 3 if theme.COMPACT else 6)
    week = state.week
    for day in range(scheduler.PLAN_DAYS):
        on = start + timedelta(days=day)
        items = week.for_day(day) if week else []
        if week and scheduler.day_failed(state, day):
            kind, mark, tip = "failed", "✕", _("Rescheduled: counts as failed")
        elif week and scheduler.day_done(state, day):
            kind, mark, tip = "done", "✓", _("Complete")
        elif on < today and items:
            kind, mark, tip = "unfinished", "!", _("Unfinished: still waiting")
        elif on == today:
            kind, mark, tip = "today", f"{sum(i.done for i in items)}/{len(items)}", _("Today")
        elif not items:
            kind, mark, tip = "off", "–", _("Nothing planned")
        else:
            kind, mark, tip = "upcoming", str(len(items)), _("{n} planned").format(n=len(items))
        chip = QFrame()
        chip.setObjectName("weekDay")
        chip.setProperty("state", kind)
        col = vbox(chip, 0, 2 if theme.COMPACT else 6)
        name = label(weekday_name(on.weekday(), short=True), "weekDayName")
        name.setAlignment(Qt.AlignCenter)
        value = label(mark, "weekDayMark")
        value.setAlignment(Qt.AlignCenter)
        col.addWidget(name)
        col.addWidget(value)
        chip.setToolTip(f"{weekday_name(on.weekday())} {on.day} {month_name(on.month, short=True)}: {tip}")
        chip.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)  # seven equal shares, never wider
        chip.setMinimumHeight(chip.sizeHint().height())
        row.addWidget(chip, 1)
    return host


class WeekPage(QWidget):
    def __init__(self, win: MainWindow):
        super().__init__()
        self.win = win
        outer = vbox(self)
        self.area, inner = scroll_page()
        outer.addWidget(self.area)
        self.body = vbox(inner, 18, 28)
        self.celebrate: str | None = None  # ISO date of a day just completed: play the animation
        self._expanded: set[str] = set()  # completed days unfolded by hand
        self.overtime = self.overtime_left = None
        QTimer(self, interval=60_000, timeout=self._tick_overtime).start()  # overtime countdown

    def _overtime_card(self, state) -> QWidget:
        ot = state.overtime
        start = date.fromisoformat(ot.week_start)
        until = datetime.fromisoformat(state.overtime_until)
        frame, lay = card("overtime", margins=18, spacing=10)
        head = hbox(spacing=10)
        head.addWidget(label(_("Overtime"), "h2"))
        self.overtime_left = badge("", "badgeAmber")
        head.addWidget(self.overtime_left)
        head.addStretch()
        lay.addLayout(head)
        lay.addWidget(label(_("Last week isn't finished, but you completed a day, so you've earned some extra "
                              "time. Finish these days by the end of {day} to save them; this week's plan is below.").format(
                                  day=weekday_name((until - timedelta(minutes=1)).weekday())), "muted", wrap=True))
        done = sum(i.done for i in ot.items)
        head.insertWidget(2, badge(_n("{done} / {n} episode", "{done} / {n} episodes", len(ot.items), done=done), "badge"))
        open_days = set(scheduler.overtime_days(state))
        for day in sorted({i.day for i in ot.items}):
            on = start + timedelta(days=day)
            day_items = [(n, it) for n, it in enumerate(ot.items) if it.day == day]
            row = hbox(spacing=10)
            row.addWidget(label(strftime(on, "%A, %d %B"), "cardTitle"))
            if day not in open_days:
                logged = state.day_log.get(on.isoformat())
                tag, kind = {"saved": (_("Saved"), "badgeAmber"),
                             "failed": (_("Failed"), "badgeRed")}.get(logged, (_("Complete"), "badgeGreen"))
                row.addWidget(badge(tag, kind))
                row.addWidget(label(_n("{n} episode", "{n} episodes", len(day_items)), "faint"))
                row.addStretch()
                lay.addLayout(row)
                continue
            row.addStretch()
            lay.addLayout(row)
            flow_host = QWidget()
            flow = FlowLayout(flow_host, spacing=10)
            groups: dict[int, list] = {}
            for n, it in day_items:
                groups.setdefault(it.mal_id, []).append((n, it))
            for mal_id, entries in groups.items():
                anime = state.library.get(mal_id)
                show_card = ShowDayCard(anime, entries, True)
                show_card.toggled.connect(self.win.toggle_overtime)
                if anime:
                    show_card.opened.connect(lambda a=anime: self.win.open_profile(a))
                flow.addWidget(show_card)
            lay.addWidget(flow_host)
        self._tick_overtime()
        return frame

    def _tick_overtime(self) -> None:
        """Keep the countdown current (called every minute while overtime runs)."""
        state = self.win.state
        if not state.overtime_until or self.overtime_left is None:
            return
        left = datetime.fromisoformat(state.overtime_until) - datetime.now()
        mins_left = max(0, int(left.total_seconds() // 60))
        h, m = divmod(mins_left, 60)
        self.overtime_left.setText(_("{h}h {m:02d}m left").format(h=h, m=m) if h
                                   else _n("{n} minute left", "{n} minutes left", m))

    def _add_share_menu(self, widget: QWidget, anime: Anime) -> None:
        """Right-click a card: share the show, or copy its title."""
        def show_menu(pos) -> None:
            menu = share_menu(self.win, anime, widget)
            menu.insertAction(menu.actions()[0], menu.addAction(_("Open its profile"), lambda: self.win.open_profile(anime)))
            menu.exec(widget.mapToGlobal(pos))
        widget.setContextMenuPolicy(Qt.CustomContextMenu)
        widget.customContextMenuRequested.connect(show_menu)

    def _unfold(self, iso: str) -> None:
        self._expanded.add(iso)
        self.refresh()

    def _fold(self, iso: str) -> None:
        self._expanded.discard(iso)
        self.refresh()

    def _play_celebration(self, row: QWidget, title: str, subtitle: str) -> None:
        """Check and confetti over the day, then fold it down to its one-line summary."""
        def fold() -> None:
            anim = QPropertyAnimation(row, b"maximumHeight", row)
            anim.setDuration(FOLD_MS)
            anim.setStartValue(row.height())
            anim.setEndValue(theme.px(58))
            anim.setEasingCurve(QEasingCurve.InOutCubic)
            anim.valueChanged.connect(lambda _v: overlay.setGeometry(row.rect()))
            anim.finished.connect(self.refresh)
            anim.start()

        overlay = Celebration(row, title, subtitle)
        overlay.finished.connect(fold)

    def refresh(self) -> None:
        state, today = self.win.state, date.today()
        scroll = self.area.verticalScrollBar().value()
        clear(self.body)
        set_margins(self.body, page_margin())
        s = state.settings
        week = state.week
        start = date.fromisoformat(week.week_start) if week else today
        end = start + timedelta(days=6)

        # Header.
        head = hbox()
        titles = vbox(spacing=2)
        titles.addWidget(label(_("Your Week"), "h1"))
        titles.addWidget(label(f"{strftime(start, '%d %b')} – {strftime(end, '%d %b %Y')}", "muted"))
        head.addLayout(titles)
        head.addStretch()
        settings_btn = QPushButton(_("Customize days"))
        settings_btn.setObjectName("ghost")
        settings_btn.clicked.connect(lambda: self.win.open_settings("schedule"))
        share_btn = QPushButton(_("Share week ▾"))
        share_btn.setObjectName("ghost")
        share_btn.setToolTip(_("A card of your week: the days you completed, episodes and time"))
        share_btn.setMenu(week_share_menu(self.win, share_btn))
        if theme.COMPACT:  # buttons on their own (wrapping) row below the title
            self.body.addLayout(head)
            self.body.addWidget(button_row(share_btn, settings_btn))
        else:
            head.addWidget(share_btn)
            head.addWidget(settings_btn)
            self.body.addLayout(head)

        items = week.items if week else []
        rotation = scheduler.current_rotation(state.library)

        # Overtime: last week, above this week's plan, for all of Sunday.
        self.overtime = self.overtime_left = None
        if scheduler.overtime_days(state):
            self.overtime = self._overtime_card(state)
            self.body.addWidget(self.overtime)

        # Stats.
        def mins(its):
            return sum(state.library[i.mal_id].minutes_per_episode for i in its if i.mal_id in state.library)
        todays = [i for i in items if i.day == (today - start).days] if start <= today <= end else []
        tiles = [stat(f"{sum(i.done for i in todays)} / {len(todays)}", _("Watched today")),
                 stat(f"{sum(i.done for i in items)} / {len(items)}", _("Episodes this week")),
                 stat(fmt_minutes(mins(items)), _("Planned watch time")),
                 stat(str(len(rotation)), _("Shows watching"))]
        stats = QGridLayout()
        stats.setSpacing(theme.px(10 if theme.COMPACT else 12))
        for n, tile in enumerate(tiles):
            if theme.COMPACT:
                stats.addWidget(tile, n // 2, n % 2)  # 2 × 2 on phones
            else:
                stats.addWidget(tile, 0, n)
        self.body.addLayout(stats)
        self.strip = week_strip(state, start, today) if week else None
        if self.strip:
            self.body.addWidget(self.strip)

        # Now watching (paused shows too, so they can be found and resumed).
        head = QWidget()
        # Phones: the button goes on its own line under the heading, or the row is too wide.
        head_row = (vbox if theme.COMPACT else hbox)(head, 8)
        head_row.addWidget(label(_("Now watching"), "h2"))
        if not theme.COMPACT:
            head_row.addStretch()
        if state.library:
            # Phones get a shorter label: the full one is wider than the screen with some fonts.
            build = QPushButton(_("Build my list") if theme.COMPACT else _("Build my Watching list"))
            build.setObjectName("ghost")
            build.setCursor(Qt.PointingHandCursor)
            build.setToolTip(_("Pick the shows to watch now from your whole list"))
            build.clicked.connect(self.win.build_lineup)
            if theme.COMPACT:
                head_row.addWidget(build, alignment=Qt.AlignLeft)
            else:
                head_row.addWidget(build)
        self.body.addWidget(head)
        watching_all = scheduler.current_rotation(state.library, include_paused=True)
        if watching_all:
            strip_area = QScrollArea()
            strip_area.setWidgetResizable(True)
            strip_area.setFrameShape(QFrame.NoFrame)
            strip_area.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            strip = QWidget()
            strip.setObjectName("page")
            row = hbox(strip, 12)
            for a in watching_all:
                wc = WatchingCard(a)
                self._add_share_menu(wc, a)
                wc.opened.connect(lambda a=a: self.win.open_profile(a))
                row.addWidget(wc)
            row.addStretch()
            strip_area.setWidget(strip)
            strip_area.setFixedHeight(strip.sizeHint().height() + theme.px(14))
            self.body.addWidget(strip_area)
        else:
            frame, lay = card(margins=22)
            lay.addWidget(label(_("Your Watching list is empty"), "cardTitle"))
            lay.addWidget(label(_("Only shows on your Watching list are scheduled. Connect your MyAnimeList "
                                "or AniList account (Connect in the sidebar), "
                                "or open Library, right-click a show and set it to Watching."),
                                "muted", wrap=True))
            self.body.addWidget(frame)

        # Days.
        sched_head = hbox()
        sched_head.addWidget(label(_("Schedule"), "h2"))
        sched_head.addStretch()
        if not theme.COMPACT:  # too long for a phone header; the − / + are self-explanatory there
            hint = (_("Planning by episodes per day · use − / + on a day to adjust") if s.plan_by == EPISODES
                    else _("Planning by minutes per day · use − / + on a day to adjust"))
            sched_head.addWidget(label(hint, "faint"))
        self.body.addLayout(sched_head)
        self.first_day = None
        celebrate, self.celebrate = self.celebrate, None
        for day in range(scheduler.PLAN_DAYS):
            on = start + timedelta(days=day)
            iso = on.isoformat()
            day_items = [(n, i) for n, i in enumerate(items) if i.day == day]
            if on < today and not day_items:
                continue  # nothing happened that day; keep today near the top
            complete = scheduler.day_done(state, day)
            failed = scheduler.day_failed(state, day)
            day_minutes = mins(i for _idx, i in day_items)
            day_shows = len({i.mal_id for _idx, i in day_items})
            if complete and iso not in self._expanded and iso != celebrate:
                done = CompletedDay(on, today, len(day_items), day_minutes, day_shows)
                done.unfold.connect(lambda iso=iso: self._unfold(iso))
                self.body.addWidget(done)
                continue
            status = "complete" if complete else ("failed" if failed else ("unfinished" if on < today else ""))
            row = DayRow(on.weekday(), on, today, s.day_amount(on.weekday()), s.plan_by == EPISODES,
                         day_minutes, len(day_items), status=status)
            if complete:
                row.folded.connect(lambda iso=iso: self._fold(iso))
            row.amount_changed.connect(self.win.change_day_amount)
            if on >= today:
                row.enable_drops(on)
                row.moved.connect(self.win.move_show)
                row.reordered.connect(self.win.reorder_day)
            # One card per show, in the plan's order (fewest episodes left first). A day of 2+
            # episodes numbers its slots, and shows the ones nothing is planned in yet.
            target = s.day_amount(on.weekday()) if s.plan_by == EPISODES else 0
            slot = 1 if target >= 2 else 0
            groups: dict[int, list] = {}
            for n, it in day_items:
                groups.setdefault(it.mal_id, []).append((n, it))
            for mal_id, entries in groups.items():
                anime = state.library.get(mal_id)
                show_card = ShowDayCard(anime, entries, on < today, first_slot=slot)
                if slot:
                    slot += len(entries)
                if anime:
                    self._add_share_menu(show_card, anime)
                if on >= today:
                    show_card.on = on  # draggable
                show_card.toggled.connect(self.win.toggle_item)
                if anime:
                    show_card.opened.connect(lambda a=anime: self.win.open_profile(a))
                row.add(show_card)
            if slot and on >= today:
                for n in range(slot, target + 1):
                    row.add(open_slot(n))
            if on < today:
                empty = "—"
            elif s.day_amount(on.weekday()) == 0:
                empty = _("Day off — enjoy!")
            elif not rotation:
                empty = _("Nothing to watch — add a show to your Watching list")
            else:
                empty = _("All caught up — nothing new has aired yet")
            row.finish(empty)
            self.body.addWidget(row)
            if self.first_day is None:
                self.first_day = row
            if iso == celebrate and complete:
                week_done = all(scheduler.day_done(state, d) for d in range(scheduler.PLAN_DAYS) if week.for_day(d))
                title = _("Week complete!") if week_done else _("Day complete!")
                sub = _n("{n} episode", "{n} episodes", len(day_items)) + f" · {fmt_minutes(day_minutes)}"
                self._play_celebration(row, title, sub)
        self.body.addStretch()
        self.area.verticalScrollBar().setValue(scroll)


# =========================================================================== Up Next
