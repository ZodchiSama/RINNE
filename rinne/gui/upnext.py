"""Up Next: what replaces each show you're watching, and new seasons."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QPushButton, QWidget

from .. import scheduler
from ..i18n import _, _n
from ..models import Anime
from ..recommender import SERIES
from . import theme
from .common import (
    format_label,
    Clickable, ElidedLabel, FlowLayout, badge, button_row, card, clear, hbox, label, page_margin, progress, progress_text,
    scroll_page, set_margins, vbox,
)
from .images import Cover

if TYPE_CHECKING:
    from .window import MainWindow



class UpNextPage(QWidget):
    def __init__(self, win: MainWindow):
        super().__init__()
        self.win = win
        outer = vbox(self)
        self.area, inner = scroll_page()
        outer.addWidget(self.area)
        self.body = vbox(inner, 16, 28)
        self.expanded: set[str] = set()  # priority levels opened with "Show all"

    def gallery(self) -> bool:
        return self.win.state.settings.ui_layout == "gallery" and not theme.COMPACT

    def refresh(self) -> None:
        if self.gallery():
            self._refresh_gallery()
            return
        state = self.win.state
        scroll = self.area.verticalScrollBar().value()
        clear(self.body)
        set_margins(self.body, page_margin())
        titles = vbox(spacing=2)
        titles.addWidget(label(_("Up Next"), "h1"))
        titles.addWidget(label(_("What takes over when each show finishes. The next season always "
                               "comes first — even if it isn't on your list yet."), "muted", wrap=True))
        self.body.addLayout(titles)

        news = getattr(self.win, "announcements", None) or []
        if news:
            self.body.addWidget(label(_("New seasons"), "h2"))
            self.body.addWidget(label(_("Sequels of shows you've watched that are airing or announced — and not on "
                                      "your list yet."), "muted", wrap=True))
            for entry in news[:8]:
                self.body.addWidget(self._announcement(entry))
            self.body.addSpacing(theme.px(8))

        rotation = scheduler.current_rotation(state.library)
        self.body.addWidget(label(_("When a show finishes"), "h2"))
        if not rotation:
            self.body.addWidget(label(_("Nothing on your Watching list yet."), "muted"))
        for a in sorted(rotation, key=lambda a: (a.episodes_total - a.episodes_watched)
                        if a.episodes_total else 10**6):
            self.body.addWidget(self._succession(a, scheduler.preview_next(state, a)))

        self._recommended()
        self._organized()
        self.body.addStretch()
        self.area.verticalScrollBar().setValue(scroll)

    def _succession(self, current: Anime, sug) -> QFrame:
        compact = theme.COMPACT
        frame, outer = card(margins=14, spacing=10 if compact else 16, horizontal=not compact)
        lay = hbox(spacing=12) if compact else outer
        if compact:
            outer.addLayout(lay)
        frame.setProperty("clickable", True)
        Clickable(frame).clicked.connect(lambda: self.win.open_profile(current))
        frame.setToolTip(_("Open {name}").format(name=current.name))
        lay.addWidget(Cover(current.image_url, current.name, 70, 100, 8))
        left = vbox(spacing=4)
        left.addWidget(label(_("WHEN THIS FINISHES"), "faint"))
        t = label(current.name, "cardTitle", wrap=True)
        left.addWidget(t)
        if current.episodes_total:
            n = current.episodes_total - current.episodes_watched
            left.addWidget(label(_n("{n} episode left", "{n} episodes left", n), "small"))
        else:
            left.addWidget(label(progress_text(current), "small"))
        left.addWidget(progress(current))
        left.addStretch()
        lw = QWidget()
        lw.setLayout(left)
        if compact:
            lay.addWidget(lw, 1)
            outer.addWidget(label("↓", "arrow"), alignment=Qt.AlignHCenter)
            lay = hbox(spacing=12)
            outer.addLayout(lay)
        else:
            lw.setFixedWidth(theme.px(230))
            lay.addWidget(lw)
            lay.addWidget(label("→", "arrow"), alignment=Qt.AlignVCenter)

        if sug is None:
            lay.addWidget(label(_("Nothing to follow it — no next season and your Plan to Watch "
                                "list is empty."), "muted", wrap=True), 1)
            return frame
        nxt = sug.anime
        image = nxt.image_url
        if not image:  # a season not on the list yet: the new-seasons check may have its cover
            node = next((r["node"] for r in getattr(self.win, "announcements", None) or []
                         if r["mal_id"] == nxt.mal_id), {})
            image = (node.get("coverImage") or {}).get("large", "")
        lay.addWidget(Cover(image, nxt.name, 70, 100, 8))
        right = vbox(spacing=4)
        if sug.kind == SERIES:
            kind = (_("Next season · will be added"), "badgeAmber") \
                if nxt.mal_id not in self.win.state.library else (_("Next season"), "badgeGreen")
        else:
            kind = (_("From Plan to Watch"), "badge")
        right.addWidget(badge(*kind), alignment=Qt.AlignLeft)
        right.addWidget(label(nxt.name, "bigTitle", wrap=True))
        for _points, text in sug.reasons[:3]:
            right.addWidget(label(text, "small", wrap=True))
        right.addStretch()
        lay.addLayout(right, 1)
        return frame

    def _announcement(self, entry: dict) -> QFrame:
        from .profile import pick_title, when_text  # (profile imports this module)
        node = entry["node"]
        title = pick_title(node.get("title"), node.get("idMal"))
        frame, lay = card(margins=12, spacing=14, horizontal=True)
        lay.addWidget(Cover((node.get("coverImage") or {}).get("large", ""), title, 58, 82, 8), alignment=Qt.AlignTop)
        col = vbox(spacing=4)
        airing = node.get("status") == "RELEASING"
        tags = [badge(_("Airing now"), "badgeGreen") if airing else badge(_("Announced"), "badgeAmber")]
        if node.get("format"):
            tags.append(badge(format_label(node["format"]), "chipLabel"))
        col.addWidget(button_row(*tags, spacing=6))
        col.addWidget(label(title, "cardTitle", wrap=True))
        col.addWidget(label(when_text(node), "small", wrap=True))
        col.addWidget(label(_("Follows {name}").format(name=entry['after'].name), "faint", wrap=True))
        add = QPushButton(_("Add to Plan to Watch"))
        add.setObjectName("ghost")
        add.clicked.connect(lambda: self.win.add_sequel(entry["mal_id"]))
        buttons = [add]
        if airing:
            start = QPushButton(_("Start watching"))
            start.setObjectName("primary")
            start.clicked.connect(lambda: self.win.add_sequel(entry["mal_id"], start=True))
            buttons.append(start)
        col.addWidget(button_row(*buttons))
        lay.addLayout(col, 1)
        return frame

    # ------------------------------------------------------------------ the organizer

    def _recommended(self) -> None:
        """New shows to add, recommended by fans of the shows you like (fetched in the background)."""
        self.body.addSpacing(theme.px(8))
        self.body.addWidget(label(_("Recommended for you"), "h2"))
        self.body.addWidget(label(_("Not on your list yet: recommended by fans of the shows you've been "
                                  "enjoying, and the kind of show you watch."), "muted", wrap=True))
        found = self.win.discoveries
        if found is None:
            self.body.addWidget(label(_("Looking for recommendations…"), "faint"))
            self.win.find_recommendations()
        elif not found:
            self.body.addWidget(label(_("Nothing to recommend yet — watch and rate a few shows, and "
                                      "Rinne learns what you like."), "faint", wrap=True))
        for sug in (found or [])[:6]:
            add = QPushButton(_("Add to Plan to Watch"))
            add.setObjectName("primary")
            add.clicked.connect(lambda _c=False, a=sug.anime: self.win.add_recommended(a))
            no = QPushButton(_("Not interested"))
            no.setObjectName("ghost")
            no.clicked.connect(lambda _c=False, a=sug.anime: self.win.dismiss_recommendation(a))
            self.body.addWidget(self._pick_row(None, sug, [no, add], open_profile=False))

    def _organized(self) -> None:
        """Your Plan to Watch list in priority levels, best first."""
        from .. import organizer
        state = self.win.state
        self.body.addSpacing(theme.px(8))
        self.body.addWidget(label(_("Your Plan to Watch, in order"), "h2"))
        self.body.addWidget(label(_("Ordered by what you actually watch: shows like the ones you've been "
                                  "watching come first, shows like the ones you skip sink to the bottom. "
                                  "When a series has no next season, the top pick takes over."),
                                  "muted", wrap=True))
        placed = organizer.organize(state)
        if not placed:
            self.body.addWidget(label(_("Your Plan to Watch list is empty."), "muted"))
            return
        shown = {"next": 5, "high": 5, "medium": 3, "low": 3, "bottom": 8, "unaired": 0}
        n = 0
        for key, _name in organizer.LEVELS + [organizer.NOT_OUT]:
            rows = [p for p in placed if p.level == key]
            if not rows:
                continue
            head = hbox(spacing=8)
            head.addWidget(label(organizer.level_name(key), "cardTitle"))
            head.addWidget(badge(str(len(rows)), "badgeAmber" if key == "bottom" else "badge"))
            head.addStretch()
            limit = len(rows) if key in self.expanded else shown[key]
            if len(rows) > limit or key in self.expanded and len(rows) > shown[key]:
                more = QPushButton(_("Show fewer") if key in self.expanded else
                                   _n("Show all {n}", "Show all {n}", len(rows)))
                more.setObjectName("ghost")
                more.clicked.connect(lambda _c=False, k=key: self._toggle(k))
                head.addWidget(more)
            self.body.addLayout(head)
            if key == "bottom":
                self.body.addWidget(label(_("These don't look like what you watch. Keep them, or take them "
                                          "off your list."), "faint", wrap=True))
            for p in rows[:limit]:
                n += 1
                if key == "bottom":
                    remove = QPushButton(_("Remove from list"))
                    remove.setObjectName("ghost")
                    remove.clicked.connect(lambda _c=False, p=p: self.win.remove_show(p.anime, p.why_remove))
                    buttons = [remove]
                elif key == "unaired":
                    buttons = []
                else:
                    start = QPushButton(_("Start watching"))
                    start.setObjectName("primary")
                    start.clicked.connect(lambda _c=False, a=p.anime: self.win.start_show(a))
                    never = QPushButton(_("Never suggest"))
                    never.setObjectName("ghost")
                    never.clicked.connect(lambda _c=False, a=p.anime: self.win.toggle_excluded(a))
                    buttons = [never, start]
                self.body.addWidget(self._pick_row(n, p.suggestion, buttons, against=p.why_remove or None))
            n += len(rows) - min(limit, len(rows))

    def _toggle(self, key: str) -> None:
        self.expanded ^= {key}
        self.refresh()

    def _pick_row(self, n: int | None, sug, buttons: list | None = None, open_profile: bool = True,
                  against: list[str] | None = None) -> QFrame:
        a = sug.anime
        frame, lay = card(margins=10, spacing=14, horizontal=True)
        if open_profile:  # (a recommended show isn't in your library, so it has no profile here)
            frame.setProperty("clickable", True)
            Clickable(frame).clicked.connect(lambda: self.win.open_profile(a))
        if n is not None and not theme.COMPACT:
            num = label(str(n), "h2")
            num.setFixedWidth(theme.px(26))
            num.setAlignment(Qt.AlignCenter)
            lay.addWidget(num)
        lay.addWidget(Cover(a.image_url, a.name, 48, 68, 6), alignment=Qt.AlignTop)
        mid = vbox(spacing=4)
        top = hbox(spacing=8)
        # A plain label can't shrink below its text width, which would push the page wider
        # than a phone screen; the elided one shrinks with "…".
        top.addWidget(ElidedLabel(a.name, "cardTitle") if theme.COMPACT else label(a.name, "cardTitle"),
                      1 if theme.COMPACT else 0)
        if a.mean_score:
            top.addWidget(badge(f"★ {a.mean_score:.2f}", "badgeAmber"))
        top.addWidget(label(_("{value} eps").format(value=a.episodes_total or '?'), "faint"))
        top.addStretch()
        mid.addLayout(top)
        good = [] if against else [t for p, t in sug.reasons if p > 0][:3]
        bad = against or [t for p, t in sug.reasons if p < 0][:2]
        text = "  ·  ".join(good)
        if bad:
            text += ("  ·  " if text else "") + "  ·  ".join(f"<span style='color:{theme.DANGER}'>{t}</span>" for t in bad)
        mid.addWidget(label(text, "small", wrap=True, rich=True))
        lay.addLayout(mid, 1)
        if not buttons:
            return frame
        if theme.COMPACT:  # buttons under the text on phones, wrapping if needed
            mid.addWidget(button_row(*buttons))
        else:
            for b in buttons:
                lay.addWidget(b)
        return frame


    # ------------------------------------------------------------------ Gallery

    def _refresh_gallery(self) -> None:
        """Up Next in the Gallery layout: each section on a card, shows as big posters."""
        from .. import organizer
        state = self.win.state
        scroll = self.area.verticalScrollBar().value()
        clear(self.body)
        set_margins(self.body, page_margin())
        self.body.setSpacing(theme.px(14))
        titles = vbox(spacing=2)
        titles.addWidget(label(_("Up Next"), "h1"))
        titles.addWidget(label(_("What takes over when each show finishes. The next season always "
                                 "comes first — even if it isn't on your list yet."), "muted", wrap=True))
        self.body.addLayout(titles)

        news = getattr(self.win, "announcements", None) or []
        if news:
            sec = self._g_section(_("New seasons"), _("Sequels of shows you've watched that are airing or announced"))
            sec.addWidget(self._g_flow([self._announcement(e) for e in news[:8]], uniform=True, min_w=420))

        rotation = scheduler.current_rotation(state.library)
        sec = self._g_section(_("When a show finishes"), _("This one, then what takes its place"))
        if not rotation:
            sec.addWidget(label(_("Nothing on your Watching list yet."), "muted"))
        pairs = [self._g_pair(a, scheduler.preview_next(state, a))
                 for a in sorted(rotation, key=lambda a: (a.episodes_total - a.episodes_watched)
                                 if a.episodes_total else 10**6)]
        if pairs:
            sec.addWidget(self._g_flow(pairs, uniform=True))

        sec = self._g_section(_("Recommended for you"), _("Not on your list yet: recommended by fans of the "
                                                         "shows you've been enjoying"))
        found = self.win.discoveries
        if found is None:
            sec.addWidget(label(_("Looking for recommendations…"), "muted"))
            self.win.find_recommendations()
        elif not found:
            sec.addWidget(label(_("Nothing to recommend yet — watch and rate a few shows, and "
                                  "Rinne learns what you like."), "muted", wrap=True))
        tiles = []
        for sug in (found or [])[:12]:
            add = QPushButton(_("Add to Plan to Watch"))
            add.setObjectName("primary")
            add.clicked.connect(lambda _c=False, a=sug.anime: self.win.add_recommended(a))
            no = QPushButton(_("Not interested"))
            no.setObjectName("ghost")
            no.clicked.connect(lambda _c=False, a=sug.anime: self.win.dismiss_recommendation(a))
            tiles.append(self._g_tile(sug, None, [add, no], open_profile=False))
        if tiles:
            sec.addWidget(self._g_flow(tiles))

        placed = organizer.organize(state)
        sec = self._g_section(_("Your Plan to Watch, in order"),
                              _("Shows like the ones you watch come first; the top pick takes over when a "
                                "series has no next season"))
        if not placed:
            sec.addWidget(label(_("Your Plan to Watch list is empty."), "muted"))
        shown = {"next": 6, "high": 6, "medium": 6, "low": 6, "bottom": 6, "unaired": 6}
        n = 0
        for key, _name in organizer.LEVELS + [organizer.NOT_OUT]:
            rows = [p for p in placed if p.level == key]
            if not rows:
                continue
            head = hbox(spacing=8)
            head.addWidget(label(organizer.level_name(key), "cardTitle"))
            head.addWidget(badge(str(len(rows)), "badgeAmber" if key == "bottom" else "badge"))
            if key == "bottom":
                head.addWidget(label(_("These don't look like what you watch. Keep them, or take them "
                                       "off your list."), "muted"))
            head.addStretch()
            limit = len(rows) if key in self.expanded else shown[key]
            if len(rows) > shown[key]:
                more = QPushButton(_("Show fewer") if key in self.expanded else
                                   _n("Show all {n}", "Show all {n}", len(rows)))
                more.setObjectName("ghost")
                more.clicked.connect(lambda _c=False, k=key: self._toggle(k))
                head.addWidget(more)
            sec.addLayout(head)
            tiles = []
            for p in rows[:limit]:
                n += 1
                if key == "bottom":
                    b = QPushButton(_("Remove from list"))
                    b.setObjectName("ghost")
                    b.clicked.connect(lambda _c=False, p=p: self.win.remove_show(p.anime, p.why_remove))
                    buttons = [b]
                elif key == "unaired":
                    buttons = []
                else:
                    b = QPushButton(_("Start watching"))
                    b.setObjectName("primary")
                    b.clicked.connect(lambda _c=False, a=p.anime: self.win.start_show(a))
                    buttons = [b]
                tiles.append(self._g_tile(p.suggestion, n, buttons, against=p.why_remove or None))
            n += len(rows) - min(limit, len(rows))
            sec.addWidget(self._g_flow(tiles))
        self.body.addStretch()
        self.area.verticalScrollBar().setValue(scroll)

    def _g_section(self, title: str, sub: str = ""):
        frame, lay = card("card", 18, 12)
        head = hbox(spacing=10)
        head.addWidget(label(title, "h2"))
        if sub:
            head.addWidget(label(sub, "muted"), alignment=Qt.AlignBottom)
        head.addStretch()
        lay.addLayout(head)
        self.body.addWidget(frame)
        return lay

    def _g_flow(self, widgets: list, uniform: bool = False, min_w: int = 0) -> QWidget:
        host = QWidget()
        flow = FlowLayout(host, spacing=14, uniform_rows=uniform)
        for w in widgets:
            if min_w:
                w.setMinimumWidth(theme.px(min_w))
                w.setMaximumWidth(theme.px(min_w + 160))
            flow.addWidget(w)
        return host

    def _g_tile(self, sug, n: int | None, buttons: list, open_profile: bool = True,
                against: list[str] | None = None) -> QWidget:
        """A show as a poster: rank, cover, title, score and its best reason, then its buttons."""
        a = sug.anime
        w = QWidget()
        w.setFixedWidth(theme.px(170))
        lay = vbox(w, 6)
        cov = Cover(a.image_url, a.name, 170, 240, 12)
        if open_profile:
            cov.setCursor(Qt.PointingHandCursor)
            cov.mousePressEvent = lambda _e, a=a: self.win.open_profile(a)
        top = hbox(spacing=6)
        if n is not None:
            top.addWidget(badge(f"#{n}", "badge"))
        if a.mean_score:
            top.addWidget(badge(f"★ {a.mean_score:.2f}", "badgeAmber"))
        top.addStretch()
        lay.addLayout(top)
        lay.addWidget(cov)
        lay.addWidget(label(a.name, "cardTitle", wrap=True))
        why = against or [t for p, t in sug.reasons if p > 0][:2]
        if why:
            reason = label(" · ".join(why), "muted", wrap=True)
            if against:
                reason.setStyleSheet(f"color: {theme.DANGER};")
            lay.addWidget(reason)
        lay.addStretch()
        for b in buttons:
            lay.addWidget(b)
        return w

    def _g_pair(self, current: Anime, sug) -> QWidget:
        """This show → what follows it, as two covers."""
        frame = QFrame()
        frame.setObjectName("newsRow")
        frame.setStyleSheet(f"QFrame#newsRow {{ background: {theme.SURFACE_2}; border-radius: {theme.px(14)}px; }}")
        frame.setCursor(Qt.PointingHandCursor)
        Clickable(frame).clicked.connect(lambda: self.win.open_profile(current))
        lay = hbox(frame, 12, 12)
        left = vbox(spacing=4)
        left.addWidget(Cover(current.image_url, current.name, 110, 156, 10))
        left.addWidget(ElidedLabel(current.name, "cardTitle"))
        left.addWidget(label(_n("{n} episode left", "{n} episodes left",
                                max(0, current.episodes_total - current.episodes_watched))
                             if current.episodes_total else progress_text(current), "muted"))
        lw = QWidget()
        lw.setLayout(left)
        lw.setFixedWidth(theme.px(140))
        lay.addWidget(lw)
        lay.addWidget(label("→", "arrow"), alignment=Qt.AlignVCenter)
        right = vbox(spacing=4)
        if sug is None:
            right.addWidget(label(_("Nothing to follow it yet"), "muted", wrap=True))
        else:
            nxt = sug.anime
            image = nxt.image_url or next(((r["node"].get("coverImage") or {}).get("large", "")
                                           for r in getattr(self.win, "announcements", None) or []
                                           if r["mal_id"] == nxt.mal_id), "")
            right.addWidget(Cover(image, nxt.name, 110, 156, 10))
            right.addWidget(ElidedLabel(nxt.name, "cardTitle"))
            if sug.kind == SERIES:
                tag = (_("Next season · will be added"), "badgeAmber") if nxt.mal_id not in self.win.state.library \
                    else (_("Next season"), "badgeGreen")
            else:
                tag = (_("From Plan to Watch"), "badge")
            right.addWidget(badge(*tag), alignment=Qt.AlignLeft)
        right.addStretch()
        rw = QWidget()
        rw.setLayout(right)
        rw.setFixedWidth(theme.px(140))
        lay.addWidget(rw)
        return frame


# =========================================================================== Library
