"""The home page's feed, below your week: what's happening with your shows and what's coming.

  Airing for you      episodes of shows on your list that air in the next seven days, soonest first
  From your list      new seasons announced or starting, premieres on your Plan to Watch, finales
  Coming next season  the most anticipated anime of next season (AniList), with your list marked
Everything is read from the library and the window's background checks (announcements, the
season list); nothing here waits on the network. Times count down while the page is open.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QPushButton, QScrollArea, QWidget

from ..i18n import N_, _, _n, strftime
from ..models import DROPPED, NOT_YET_AIRED, PLAN_TO_WATCH, WATCHING, Anime
from . import theme
from .common import ElidedLabel, badge, card, hbox, label, vbox
from .images import Cover

if TYPE_CHECKING:
    from .window import MainWindow

SEASON_NAMES = {"WINTER": N_("Winter"), "SPRING": N_("Spring"), "SUMMER": N_("Summer"), "FALL": N_("Autumn")}


def until(when: datetime, now: datetime) -> str:
    """'in 3 h', 'in 2 days', 'aired 20 min ago'."""
    secs = (when - now).total_seconds()
    if secs < 0:
        mins = int(-secs // 60)
        return (_("aired {n} min ago").format(n=mins) if mins < 60
                else _n("aired {n} hour ago", "aired {n} hours ago", mins // 60))
    if secs < 3600:
        return _("in {n} min").format(n=max(1, int(secs // 60)))
    if secs < 86400:
        return _n("in {n} hour", "in {n} hours", int(secs // 3600))
    return _n("in {n} day", "in {n} days", int(secs // 86400))


def _heading(text: str, sub: str = "") -> QWidget:
    w = QWidget()
    lay = hbox(w, 10)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.addWidget(label(text, "h2"))
    if sub:
        lay.addWidget(label(sub, "muted"), alignment=Qt.AlignBottom)
    lay.addStretch()
    return w


def _strip(widgets: list[QWidget], height: int) -> QWidget:
    """A horizontal row that scrolls sideways when it doesn't fit."""
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.NoFrame)
    area.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    inner = QWidget()
    inner.setObjectName("page")
    inner.setStyleSheet("QWidget#page { background: transparent; }")
    row = hbox(inner, 12)
    for w in widgets:
        row.addWidget(w)
    row.addStretch()
    area.setWidget(inner)
    area.setFixedHeight(theme.px(height))
    area.setStyleSheet("QScrollArea { background: transparent; }")
    return area


def _poster(win: MainWindow, a: Anime, top: str, bottom: str, kind: str = "badge",
            action: tuple[str, object] | None = None) -> QWidget:
    """A cover with a line above it (when) and below it (the title), and an optional button."""
    w = QWidget()
    w.setFixedWidth(theme.px(132))
    lay = vbox(w, 4)
    top_row = QWidget()
    top_row.setFixedHeight(theme.px(24))  # the same for every badge, so the covers line up
    hbox(top_row, 0).addWidget(badge(top, kind), alignment=Qt.AlignLeft | Qt.AlignVCenter)
    lay.addWidget(top_row)
    cov = Cover(a.image_url, a.name, 132, 186, 10)
    cov.setCursor(Qt.PointingHandCursor)
    cov.mousePressEvent = lambda _e, a=a: win.open_profile(a)
    cov.setToolTip(a.name)
    lay.addWidget(cov)
    lay.addWidget(ElidedLabel(a.name, "cardTitle"))
    if bottom:
        lay.addWidget(label(bottom, "muted", wrap=True))
    if action:
        b = QPushButton(action[0])
        b.setObjectName("ghost")
        b.clicked.connect(action[1])
        lay.addWidget(b)
    lay.addStretch()
    return w


# --------------------------------------------------------------------------- the sections


def airing_for_you(win: MainWindow, now: datetime) -> QWidget | None:
    soon = []
    for a in win.state.library.values():
        if a.status == DROPPED or a.excluded or not a.next_airing:
            continue
        try:
            when = datetime.fromisoformat(a.next_airing)
        except ValueError:
            continue
        if now - timedelta(hours=12) <= when <= now + timedelta(days=7):
            soon.append((when, a))
    if not soon:
        return None
    soon.sort(key=lambda x: x[0])
    tiles = []
    for when, a in soon[:20]:
        final = a.episodes_total and a.next_episode == a.episodes_total
        top = until(when, now)
        bottom = (_("Episode {ep}").format(ep=a.next_episode) + (" · " + _("Finale") if final else "")
                  + " · " + strftime(when, "%a %H:%M"))
        mine = a.status == WATCHING
        tiles.append(_poster(win, a, top, bottom, "badgeGreen" if when <= now else "badge"))
    box, lay = card("card", 18, 10)
    lay.addWidget(_heading(_("Airing for you"), _n("{n} episode in the next 7 days", "{n} episodes in the next 7 days", len(soon))))
    lay.addWidget(_strip(tiles, 290))
    return box


def list_news(win: MainWindow, today: date) -> QWidget | None:
    """Seasons announced or starting, premieres on Plan to Watch, finales coming up."""
    items: list[tuple[int, QWidget]] = []
    for r in getattr(win, "announcements", None) or []:
        node = r["node"]
        after = r["after"]
        title = ((node.get("title") or {}).get("english") or (node.get("title") or {}).get("romaji") or "?")
        if node.get("status") == "RELEASING":
            text = _("<b>{title}</b> is airing now: the next part of {after}, which you've watched.")
            prio = 0
        else:
            sd = node.get("startDate") or {}
            when = (f"{sd['year']}-{sd.get('month') or 1:02d}-{sd.get('day') or 1:02d}" if sd.get("year") else "")
            text = (_("<b>{title}</b> is announced, after {after}.")
                    + (" " + _("Starts {when}.").format(when=_date_text(when)) if when else ""))
            prio = 2
        row = _news_row(win, (node.get("coverImage") or {}).get("large") or "", title,
                        text.format(title=title, after=after.name),
                        (_("Add to Plan to Watch"), lambda _c=False, m=r["mal_id"]: win.add_sequel(m)))
        items.append((prio, row))
    for a in win.state.library.values():
        if a.status == PLAN_TO_WATCH and a.airing_status == NOT_YET_AIRED and a.aired_from:
            try:
                start = date.fromisoformat(a.aired_from)
            except ValueError:
                continue
            days = (start - today).days
            if 0 <= days <= 60:
                text = (_("<b>{title}</b> on your Plan to Watch premieres today.").format(title=a.name) if days == 0 else
                        _n("<b>{title}</b> on your Plan to Watch premieres in {n} day.",
                           "<b>{title}</b> on your Plan to Watch premieres in {n} days.", days, title=a.name))
                items.append((1, _news_row(win, a.image_url, a.name, text, anime=a)))
        if a.status == WATCHING and a.next_airing and a.episodes_total and a.next_episode == a.episodes_total:
            try:
                when = datetime.fromisoformat(a.next_airing)
            except ValueError:
                continue
            if 0 <= (when.date() - today).days <= 7:  # not a stale date that has passed
                items.append((0, _news_row(win, a.image_url, a.name,
                                           _("The finale of <b>{title}</b> airs {day}.").format(
                                               title=a.name, day=strftime(when, "%A %H:%M")), anime=a)))
    if not items:
        return None
    items.sort(key=lambda x: x[0])
    box, lay = card("card", 18, 10)
    lay.addWidget(_heading(_("From your list"), _("New seasons, premieres and finales")))
    grid = QWidget()
    from PySide6.QtWidgets import QGridLayout
    g = QGridLayout(grid)
    g.setContentsMargins(0, 0, 0, 0)
    g.setSpacing(theme.px(10))
    cols = 1 if theme.COMPACT else 2
    for n, (_p, row) in enumerate(items[:6]):
        g.addWidget(row, n // cols, n % cols)
    lay.addWidget(grid)
    if len(items) > 6:
        lay.addWidget(label(_n("…and {n} more", "…and {n} more", len(items) - 6), "muted"))
    return box


def _date_text(iso: str) -> str:
    try:
        return strftime(date.fromisoformat(iso), "%d %B %Y").lstrip("0")
    except ValueError:
        return iso


def _news_row(win: MainWindow, image: str, title: str, html: str,
              action: tuple[str, object] | None = None, anime: Anime | None = None) -> QWidget:
    frame, lay = card("newsRow", 10, 12, horizontal=True)
    frame.setStyleSheet(f"QFrame#newsRow {{ background: {theme.SURFACE_2}; border-radius: {theme.px(12)}px; }}")
    cov = Cover(image, title, 54, 76, 8)
    if anime is not None:
        cov.setCursor(Qt.PointingHandCursor)
        cov.mousePressEvent = lambda _e, a=anime: win.open_profile(a)
    lay.addWidget(cov)
    lay.addWidget(label(html, "body", wrap=True, rich=True), 1)
    if action:
        b = QPushButton(action[0])
        b.setObjectName("ghost")
        b.clicked.connect(action[1])
        lay.addWidget(b, alignment=Qt.AlignVCenter)
    return frame


def next_season(win: MainWindow) -> QWidget | None:
    data = getattr(win, "season_preview", None)
    if not data:
        return None
    season, year, shows = data
    lib = win.state.library
    tiles = []
    for a in shows:
        mine = lib.get(a.mal_id)
        when = _date_text(a.aired_from) if a.aired_from else _("Date to be announced")
        if mine is not None:
            top, kind, action = _("On your list"), "badgeGreen", None
            a = mine
        else:
            top, kind = (f"★ {a.mean_score:.1f}" if a.mean_score else _("New")), "badge"
            action = (_("+ Plan to Watch"), lambda _c=False, a=a: win.add_recommended(a))
        tiles.append(_poster(win, a, top, when, kind, action))
    box, lay = card("card", 18, 10)
    lay.addWidget(_heading(_("Coming next season"),
                           _("{season} {year} · most anticipated on AniList").format(
                               season=_(SEASON_NAMES.get(season, season)), year=year)))
    lay.addWidget(_strip(tiles, 330))
    return box


def build(win: MainWindow, body) -> None:
    """Add the feed's sections to a page's layout (those with nothing to show are left out)."""
    now = datetime.now()
    for section in (airing_for_you(win, now), list_news(win, now.date()), next_season(win)):
        if section is not None:
            body.addWidget(section)
    if getattr(win, "season_preview", None) is None:
        win.fetch_season_preview()
