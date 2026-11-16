"""Main window: sidebar navigation, background tasks, zoom, and user actions."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QSize, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QFrame, QInputDialog, QLabel, QMainWindow, QMessageBox, QProgressBar,
    QPushButton, QSizePolicy, QStackedWidget, QToolButton, QWidget,
)

from .. import DISPLAY_NAME, EXPERIMENTAL_BUILD, __version__, artwork, build_name, i18n, mal, models, scheduler, updates
from ..i18n import _, _n, strftime
from ..logs import log
from ..models import COMPLETED, WATCHING, Anime
from ..storage import load_state, save_state
from . import icons, theme
from .common import brand_pixmap, clear, Clickable, ElidedLabel, hbox, label, Toast, vbox
from .images import Cover
from .backdrop import Backdrop
from .desktop import DesktopMixin, app_icon
from .dialogs import ReplacementDialog
from .library import LibraryPage
from .profile import ProfilePage
from .services import ServicesMixin
from .settings import SettingsPage
from .stats_page import StatsPage
from .tour import Step, TourOverlay
from .upnext import UpNextPage
from .welcome import WelcomePage
from .week import WeekPage


class Worker(QObject):
    progress = Signal(int, int, str)
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, fn: Callable, args: tuple, with_progress: bool, cancellable: bool):
        super().__init__()
        self.fn, self.args = fn, args
        self.with_progress, self.cancellable = with_progress, cancellable
        self.stop_requested = False
        self.on_done: Callable = lambda result: None
        self.on_error: Callable[[str], None] | None = None

    def run(self) -> None:
        kwargs = {}
        if self.with_progress:
            kwargs["progress"] = self.progress.emit
        if self.cancellable:
            kwargs["should_stop"] = lambda: self.stop_requested
        try:
            self.done.emit(self.fn(*self.args, **kwargs))
        except mal.ImportError_ as e:
            log.warning("%s failed: %s", getattr(self.fn, "__name__", "task"), e)
            self.failed.emit(str(e))
        except Exception as e:  # surface anything unexpected instead of dying silently
            log.exception("%s crashed", getattr(self.fn, "__name__", "task"))
            self.failed.emit(f"{type(e).__name__}: {e}")


class MainWindow(ServicesMixin, DesktopMixin, QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{DISPLAY_NAME} — {build_name()}" if EXPERIMENTAL_BUILD else DISPLAY_NAME)
        self.setWindowIcon(app_icon())
        self.resize(1480, 900)
        self.state = load_state()
        i18n.set_language(self.state.settings.language)  # before any widget is built
        models.title_language = self.state.settings.title_language
        s = self.state.settings
        theme.seasonal_switch(s)  # Halloween in October; your own theme back in November
        # A sync baseline without a sign-in means it expired (Disconnect deletes the baseline);
        # before 1.1.5 that wasn't recorded, so nothing reminded you to reconnect.
        tokens = {"mal": s.mal_token, "anilist": s.anilist_token, "shikimori": s.shikimori_token}
        for svc, token in tokens.items():
            if self.state.synced.get(svc) and not token:
                s.expired_accounts.setdefault(svc, "")
        theme.apply(QApplication.instance(), s.zoom, s.theme, s.backdrop)
        self._jobs: list[tuple[QThread, Worker]] = []
        self._exclusive: tuple[QThread, Worker] | None = None
        self._queue: list[tuple] = []

        self.backdrop = Backdrop()
        self.setCentralWidget(self.backdrop)
        # The shell switches between the welcome hub and the app itself.
        self.shell = QStackedWidget()
        vbox(self.backdrop, 0).addWidget(self.shell)
        self.main_view = QWidget()
        main_col = vbox(self.main_view, 0)
        self.root = hbox(spacing=0)
        main_col.addLayout(self.root, 1)
        # Phones / narrow windows: a bottom navigation bar replaces the sidebar.
        self.bottom_bar = QFrame()
        self.bottom_bar.setObjectName("bottomBar")
        self.bottom_bar.hide()
        main_col.addWidget(self.bottom_bar)
        self._compact: bool | None = None
        self.shell.addWidget(self.main_view)
        self.sidebar = QFrame()
        self.sidebar.setObjectName("sidebar")
        self.root.addWidget(self.sidebar)
        self.stack = QStackedWidget()
        # Experimental layouts (gui/layouts.py): Gallery's top bar, shown instead of the sidebar.
        from .layouts import WeekHost, build_topbar
        self.root.addWidget(self.stack, 1)
        self.topbar = build_topbar(self)
        main_col.insertWidget(0, self.topbar)

        self.week_page = WeekPage(self)
        self.week_host = WeekHost(self, self.week_page)
        self.next_page = UpNextPage(self)
        self.lib_page = LibraryPage(self)
        self.profile_page = ProfilePage(self)
        self.settings_page = SettingsPage(self)
        self.stats_page = StatsPage(self)
        # Indexes 0–3 match the navigation buttons (Your Week, Up Next, Library, Stats).
        self.pages = [self.week_host, self.next_page, self.lib_page, self.stats_page,
                      self.profile_page, self.settings_page]
        for p in self.pages:
            self.stack.addWidget(p)
        self._stale: set[int] = set(range(len(self.pages)))
        self.stack.currentChanged.connect(self._page_shown)
        self._back_to = 0
        self._art_requested: set[int] = set()
        self.discoveries = None  # recommended new shows (organizer.discover), fetched when Up Next opens
        self.welcome = WelcomePage(self)
        self.shell.addWidget(self.welcome)
        self._build_sidebar()
        self._build_bottom_bar()
        if theme.COMPACT:
            self.sidebar.hide()

        self.busy = QProgressBar()
        self.busy.setObjectName("busy")
        self.busy.setMaximumWidth(theme.px(220))
        self.busy.setTextVisible(False)
        self.busy.hide()
        self.cancel_btn = QPushButton(_("Cancel"))
        self.cancel_btn.setObjectName("ghost")
        self.cancel_btn.hide()
        self.cancel_btn.clicked.connect(self._cancel_worker)
        self.statusBar().addPermanentWidget(self.busy)
        self.statusBar().addPermanentWidget(self.cancel_btn)

        self._shortcuts()
        QApplication.instance().installEventFilter(self)

        self._midnight = QTimer(self, singleShot=True, timeout=self._check_rollover)
        self._overtime_end = QTimer(self, singleShot=True, timeout=self._check_rollover)
        self._timer = QTimer(self, interval=15 * 60 * 1000, timeout=self._check_rollover)
        self._timer.start()
        scheduler.extend_overtime(self.state)  # before anything decides it's over
        if s.plan_version < 2 and self.state.library and self.state.week:
            # 1.1.8 plans around what you watch: re-plan the current week once, today included.
            scheduler.replan(self.state, rebuild_today=True)
        s.plan_version = 2
        self._check_rollover(refresh=False)
        if scheduler.needs_refill(self.state):
            scheduler.replan(self.state)  # e.g. a show paused before this version: refill its days
        if self.state.overtime:
            # Overtime runs across a restart: replan so copies of overtime's episodes in this week
            # (saved by older experimental builds) are dropped. Today's own plan stays put.
            scheduler.replan(self.state)
            self.save()
        self._configure_backdrop()
        self._init_desktop()
        start = {"week": 0, "next": 1, "library": 2}.get(s.start_page, 0)
        self._nav_to(start)
        if not self.state.onboarded:
            self.show_welcome()
        self.refresh()
        self.backdrop.set_enabled(self.state.settings.backdrop)
        self.toast = Toast(self.centralWidget())
        from .layouts import layout_name
        self.layout_btn = QPushButton()
        self.layout_btn.setObjectName("ghost")
        self.layout_btn.setCursor(Qt.PointingHandCursor)
        self.layout_btn.setToolTip(_("Try another layout (Ctrl+L)"))
        self.layout_btn.clicked.connect(self.next_layout)
        self.statusBar().addPermanentWidget(self.layout_btn)
        self._apply_layout_chrome()
        QTimer.singleShot(300, self._startup_enrich)
        QTimer.singleShot(5000, self._auto_update_check)
        QTimer.singleShot(8000, self.check_announcements)
        QTimer.singleShot(6000, self.pull_accounts)
        self.offline = False
        self._online_timer = QTimer(self, singleShot=True, timeout=self.check_online)
        QTimer.singleShot(2000, self.check_online)
        self._pull_timer = QTimer(self, interval=3 * 60 * 60 * 1000, timeout=self.pull_accounts)
        self._pull_timer.start()
        QTimer.singleShot(1200, self._maybe_whats_new)
        from .welcome_back import show_if_due
        QTimer.singleShot(700, lambda: show_if_due(self))
        QTimer.singleShot(5000, self.remind_expired)  # a sign-in that stopped working
        QTimer.singleShot(3000, self.refresh_installed_icons)
        QTimer.singleShot(4000, updates.cleanup_old_portable)

    def _maybe_whats_new(self) -> None:
        """Once after an update: this version's notes, front and centre."""
        s = self.state.settings
        if not self.state.onboarded or s.last_seen_version == __version__:
            return  # a fresh install learns about Rinne from the welcome screen instead
        s.last_seen_version = __version__
        self.save()
        from .dialogs import WhatsNewDialog
        WhatsNewDialog(self).exec()

    # ------------------------------------------------------------------ layout

    def _build_sidebar(self) -> None:
        self.sidebar.setFixedWidth(theme.px(240))
        lay = vbox(self.sidebar, 2, 14)
        lay.addSpacing(theme.px(4))

        # Brand
        brand = hbox(spacing=10)
        logo = QLabel()
        logo.setPixmap(brand_pixmap("mark", theme.px(44), self))
        brand.addWidget(logo)
        names = vbox(spacing=0)
        names.addWidget(label(DISPLAY_NAME, "brand"))
        names.addWidget(label(_("輪廻 · anime planner"), "brandSub"))
        brand.addLayout(names, 1)
        lay.addLayout(brand)
        lay.addSpacing(theme.px(16))

        # Navigation
        self.nav = QButtonGroup(self)
        self.nav_badges: dict[int, QLabel] = {}

        def nav_button(text: str, icon_name: str) -> QPushButton:
            b = QPushButton(text)
            b.setObjectName("nav")
            b.setIcon(icons.icon(icon_name))
            b.setIconSize(QSize(theme.px(19), theme.px(19)))
            b.setCursor(Qt.PointingHandCursor)
            return b

        lay.addWidget(label(_("PLAN"), "sideSection"))
        for n, (text, icon_name) in enumerate([(_("Your Week"), "week"), (_("Up Next"), "next"),
                                               (_("Library"), "library"), (_("Stats"), "stats")]):
            if n == 2:
                lay.addWidget(label(_("COLLECTION"), "sideSection"))
            b = nav_button(text, icon_name)
            b.setCheckable(True)
            inner = hbox(b, 0)
            inner.setContentsMargins(0, 0, theme.px(10), 0)
            inner.addStretch()
            count = label("", "navBadge")
            count.hide()
            inner.addWidget(count, alignment=Qt.AlignVCenter)
            self.nav_badges[n] = count
            self.nav.addButton(b, n)
            lay.addWidget(b)
        self.nav.button(0).setChecked(True)
        self.nav.idClicked.connect(self._go)

        imp = nav_button(_("Connect"), "import")
        imp.clicked.connect(self.open_connect)
        imp.setToolTip(_("Connect MyAnimeList or AniList (or import your list by hand)"))
        self.import_btn = imp
        lay.addWidget(imp)

        lay.addStretch()

        # Up next mini card (filled by _update_sidebar_live)
        self.up_next_host = QWidget()
        self.up_next_lay = vbox(self.up_next_host, 0)
        lay.addWidget(self.up_next_host)
        lay.addSpacing(theme.px(10))

        line = QFrame()
        line.setObjectName("divider")
        lay.addWidget(line)
        lay.addSpacing(theme.px(6))
        self.settings_btn = nav_button(_("Settings"), "settings")
        self.settings_btn.setCheckable(True)
        self.settings_btn.clicked.connect(lambda: self.open_settings())
        lay.addWidget(self.settings_btn)

        self.update_btn = QPushButton("")
        self.update_btn.setObjectName("updateChip")
        self.update_btn.setCursor(Qt.PointingHandCursor)
        self.update_btn.clicked.connect(self.install_update)
        self.update_btn.setVisible(bool(getattr(self, "update_info", None)))
        lay.addWidget(self.update_btn)
        self.offline_btn = QPushButton(_("Offline · showing saved data"))
        self.offline_btn.setObjectName("offlineChip")
        self.offline_btn.setCursor(Qt.PointingHandCursor)
        self.offline_btn.setToolTip(_("No internet connection. Your plan and list work as usual; new details, "
                                    "sync and updates resume when you're back online. Click to check again."))
        self.offline_btn.clicked.connect(self.check_online)
        self.offline_btn.setVisible(getattr(self, "offline", False))
        lay.addWidget(self.offline_btn)
        if EXPERIMENTAL_BUILD:
            foot = label(f"<span style='color:{theme.WARN}; font-weight:700'>{build_name()}</span><br>"
                         + _("by <span style='color:{ACCENT}; font-weight:700'>Zodchi</span>").format(ACCENT=theme.ACCENT),
                         "faint", rich=True)
        else:
            foot = label(_("v{version}  ·  by <span style='color:{ACCENT}; font-weight:700'>Zodchi</span>").format(version=__version__, ACCENT=theme.ACCENT),
                         "faint", rich=True)
        foot.setAlignment(Qt.AlignCenter)
        lay.addSpacing(theme.px(4))
        lay.addWidget(foot)
        self._update_sidebar_live()

    def _update_sidebar_live(self) -> None:
        """Refresh the parts of the sidebar that change with your plan."""
        if not hasattr(self, "up_next_lay"):
            return
        items = self._today_items()
        left = sum(not i.done for i in items)
        badge_w = self.nav_badges.get(0)
        if badge_w is not None:
            badge_w.setText(str(left))
            badge_w.setVisible(left > 0)
            badge_w.setToolTip(_n("{n} episode left today", "{n} episodes left today", left))
        watching = len(scheduler.current_rotation(self.state.library))
        b1 = self.nav_badges.get(1)
        if b1 is not None:
            b1.hide()
        clear(self.up_next_lay)
        frame = QFrame()
        frame.setObjectName("upNextCard")
        fl = hbox(frame, 10, 10)
        nxt = self.next_up()
        if nxt:
            anime, ep = nxt
            fl.addWidget(Cover(anime.image_url, anime.name, 36, 52, 6))
            col = vbox(spacing=1)
            col.addWidget(label(_("UP NEXT TODAY"), "sideSection"))
            t = ElidedLabel(anime.name, "cardTitle")
            col.addWidget(t)
            col.addWidget(label(_("Episode {ep}").format(ep=ep) + (_(" of {episodes_total}").format(episodes_total=anime.episodes_total) if anime.episodes_total else ""),
                                "small"))
            fl.addLayout(col, 1)
            frame.setCursor(Qt.PointingHandCursor)
            Clickable(frame).clicked.connect(lambda a=anime: self.open_profile(a))
            frame.setToolTip(_("Open {name}").format(name=anime.name))
        else:
            col = vbox(spacing=1)
            col.addWidget(label(_("TODAY"), "sideSection"))
            col.addWidget(label(_("All caught up ✓") if items else
                                (_("Day off") if watching else _("Nothing planned")), "cardTitle"))
            col.addWidget(label(_n("{n} show in rotation", "{n} shows in rotation", watching), "small"))
            fl.addLayout(col, 1)
        self.up_next_lay.addWidget(frame)

    def _rebuild_sidebar(self) -> None:
        current = self.stack.currentIndex()
        old = self.sidebar
        self.sidebar = QFrame()
        self.sidebar.setObjectName("sidebar")
        self.root.replaceWidget(old, self.sidebar)
        old.hide()  # deletion is deferred; don't let it show through a translucent sidebar
        old.deleteLater()
        self._build_sidebar()
        self._apply_layout_chrome()
        if self.nav.button(current) is not None:
            self.nav.button(current).setChecked(True)
        else:  # on the profile page, which has no nav button
            self._clear_nav()

    def open_connect(self) -> None:
        from .connect import ConnectDialog
        ConnectDialog(self).exec()

    def import_manually(self, kind: str = "") -> None:
        from .connect import import_manually
        import_manually(self, kind)

    def _go(self, n: int) -> None:
        # Opening a profile or Settings turns exclusivity off to clear the highlight (an exclusive
        # group can't have nothing checked); turn it back on so only this page is highlighted.
        if self.nav.button(n) is not None:
            self.nav.setExclusive(True)
            self.nav.button(n).setChecked(True)
        self.stack.setCurrentIndex(n)
        self.settings_btn.setChecked(False)
        self._sync_bottom_bar()
        self._page_shown(n)  # no-op if currentChanged already refreshed it

    def refresh_pages(self, skip=None) -> None:
        """Refresh the visible page now; the others are marked stale and refresh when opened.

        Rebuilding every page on each tick gets slow with thousands of shows."""
        current = self.stack.currentIndex()
        for i, p in enumerate(self.pages):
            if p is skip:
                continue
            if i == current:
                with self.building():
                    p.refresh()
            else:
                self._stale.add(i)

    def _page_shown(self, n: int) -> None:
        if n in self._stale:
            self._stale.discard(n)
            with self.building():
                self.pages[n].refresh()

    def open_profile(self, anime: Anime) -> None:
        if self.stack.currentWidget() is not self.profile_page:
            self._back_to = self.stack.currentIndex()
        self.stack.setCurrentWidget(self.profile_page)
        self._clear_nav()  # after switching, so the top bar and bottom bar see the new page
        self.profile_page.show_anime(anime)

    def _clear_nav(self) -> None:
        self.nav.setExclusive(False)
        for b in self.nav.buttons():
            b.setChecked(False)
        self.settings_btn.setChecked(self.stack.currentWidget() is self.settings_page)
        self._sync_bottom_bar()

    # ------------------------------------------------------------------ phone layout

    def _build_bottom_bar(self) -> None:
        lay = hbox(self.bottom_bar, 0)
        lay.setContentsMargins(theme.px(6), theme.px(4), theme.px(6), theme.px(6))
        self.bnav: list[QToolButton] = []
        for n, (text, icon_name) in enumerate([(_("Week"), "week"), (_("Up Next"), "next"), (_("Library"), "library"),
                                               (_("Stats"), "stats"), (_("Settings"), "settings")]):
            b = QToolButton()
            b.setObjectName("bnav")
            b.setText(text)
            b.setIcon(icons.icon(icon_name))
            b.setIconSize(QSize(theme.px(22), theme.px(22)))
            b.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
            b.setCheckable(True)
            # Ignored: share the width equally instead of insisting on the full label width
            # (wider fonts, e.g. on Windows, would otherwise stop the window going phone-narrow).
            b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            b.setMinimumHeight(b.sizeHint().height())
            b.clicked.connect(lambda _=False, n=n: self.open_settings() if n == 4 else self._nav_to(n))
            lay.addWidget(b)
            self.bnav.append(b)

    def _sync_bottom_bar(self) -> None:
        current = self.stack.currentIndex()
        on_settings = self.stack.currentWidget() is self.settings_page
        for buttons in (getattr(self, "bnav", []), getattr(self, "top_buttons", [])):
            for n, b in enumerate(buttons):
                b.setChecked(n == current if n < 4 else on_settings)

    # ------------------------------------------------------------------ experimental layouts

    def _apply_layout_chrome(self) -> None:
        """Show the navigation of the current layout (the phone layout always uses the bottom bar)."""
        from .layouts import LAYOUTS
        if self.state.settings.ui_layout not in dict(LAYOUTS):
            self.state.settings.ui_layout = "gallery"  # a layout that's since been retired
        key = self.state.settings.ui_layout
        compact = bool(self._compact)
        self.sidebar.setVisible(not compact and key == "classic")
        self.topbar.setVisible(not compact and key == "gallery")
        self.bottom_bar.setVisible(compact)
        self._sync_chips()
        if hasattr(self, "layout_btn"):
            from .layouts import layout_name
            self.layout_btn.setText(_("Layout: {name}  ▸").format(name=layout_name(key)))
        self._sync_bottom_bar()

    def _sync_chips(self) -> None:
        """The top bar's offline and update chips mirror the sidebar's."""
        if not hasattr(self, "top_offline"):
            return
        self.top_offline.setVisible(bool(getattr(self, "offline", False)))
        self.top_update.setVisible(bool(getattr(self, "update_info", None)))
        self.top_update.setText(self.update_btn.text())

    def set_layout(self, key: str) -> None:
        self.state.settings.ui_layout = key
        self.save()
        self._apply_layout_chrome()
        self._nav_to(0)
        self.week_host.refresh(now=True)
        from .layouts import layout_name
        self.statusBar().showMessage(_("Layout: {name}").format(name=layout_name(key)), 3000)

    def fetch_season_preview(self) -> None:
        """Next season's most anticipated anime for the home page (AniList, cached a day)."""
        if getattr(self, "_season_busy", False):
            return
        self._season_busy = True

        def done(result) -> None:
            self._season_busy = False
            self.season_preview = result
            if self.stack.currentWidget() is self.week_host:
                self.week_host.refresh()

        def failed(msg: str) -> None:
            self._season_busy = False
            self.season_preview = ()  # nothing to show; tried again next start
            log.info("Next season's anime: %s", msg)

        from .. import anilist
        self._run(anilist.upcoming_season, (), done, with_progress=False, exclusive=False, on_error=failed)

    def next_layout(self) -> None:
        from .layouts import LAYOUTS
        keys = [k for k, _n in LAYOUTS]
        cur = self.state.settings.ui_layout
        self.set_layout(keys[(keys.index(cur) + 1) % len(keys)] if cur in keys else keys[0])

    def _apply_compact(self) -> None:
        """Switch between the desktop layout and the phone layout."""
        compact = self.width() < theme.px(820)
        if compact == self._compact:
            return
        self._compact = compact
        theme.COMPACT = compact
        self._apply_layout_chrome()
        self.statusBar().setVisible(not compact and self.shell.currentWidget() is self.main_view)
        self._sync_bottom_bar()
        if compact:
            self.setMinimumWidth(0)
            QTimer.singleShot(0, self._fit_screen)
        QTimer.singleShot(0, self._refresh_all)

    def _fit_screen(self) -> None:
        """Never be wider than the screen (the window may have been sized for the desktop layout)."""
        screen = self.screen().availableGeometry() if self.screen() else None
        if screen is None:
            return
        if self.width() > screen.width():
            self.resize(screen.width(), self.height())

    def _refresh_all(self) -> None:
        self.refresh_pages()
        if self.shell.currentWidget() is self.welcome:
            self.welcome.refresh()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "toast") and self.toast.isVisible():
            self.toast.place()
        if hasattr(self, "bottom_bar"):
            self._apply_compact()

    def nav_target(self, n: int):
        """The navigation button for page n in whichever layout is showing (for the tour)."""
        if theme.COMPACT:
            return self.bnav[n]
        return self.settings_btn if n == 4 else self.nav.button(n)

    def go_back(self) -> None:
        self._nav_to(self._back_to)

    def set_theme(self, name: str) -> None:
        if not name or name == theme.current or name not in theme.available_themes():
            return  # (a seasonal theme outside its month, e.g. from a card left open past midnight)
        self.state.settings.theme = name
        self._restyle()

    def _restyle(self) -> None:
        s = self.state.settings
        theme.apply(QApplication.instance(), theme.zoom(), s.theme, s.backdrop)
        self._rebuild_sidebar()
        self.backdrop.set_enabled(s.backdrop)
        self._update_backdrop()
        self.refresh_pages()
        if self.stack.currentWidget() is self.profile_page:
            self._clear_nav()
        self.save()

    def _update_backdrop(self) -> None:
        """Slides come from today's planned shows, or everything you're watching on a day off."""
        lib, week = self.state.library, self.state.week
        start = scheduler.plan_start(self.state)
        ids: list[int] = []
        if week and start:
            offset = (date.today() - start).days
            ids = [i.mal_id for i in week.items if i.day == offset]
        if not ids:
            ids = [a.mal_id for a in scheduler.current_rotation(lib)]
        shows = [lib[i] for i in dict.fromkeys(ids) if i in lib]
        # Full-HD fan art when we have it; banners/covers (blurred) as a fallback.
        self.backdrop.set_slides([(a.fanart_url, True) if a.fanart_url
                                  else (a.banner_url or a.image_url, False) for a in shows])
        if self.state.settings.backdrop:
            self.fetch_artwork(shows)

    def fetch_artwork(self, shows: list[Anime], refresh: bool = False) -> None:
        """Look up HD artwork and episode details (once per session per show). With refresh,
        already-checked shows are included too (the on-disk cache decides what's re-fetched)."""
        todo = [a for a in shows if (refresh or not a.artwork_checked) and a.mal_id not in self._art_requested]
        if not todo:
            return
        self._art_requested.update(a.mal_id for a in todo)

        def done(result: dict) -> None:
            changed = False
            for mal_id, art in result.items():
                if art and mal_id in self.state.library:
                    artwork.apply(self.state.library[mal_id], art)
                    changed = True
            if changed:
                self.save()
                self._update_backdrop()
                if self.stack.currentWidget() is self.profile_page:
                    self.profile_page.refresh()
                elif self.stack.currentWidget() is self.week_host:
                    self.week_host.refresh()  # episode titles and thumbnails

        self._run(artwork.fetch_many, (todo,), done, with_progress=False, exclusive=False,
                  on_error=lambda _msg: None)

    def set_title_language(self, lang: str) -> None:
        models.title_language = self.state.settings.title_language = lang
        self.save()
        self.refresh_pages()
        if lang == models.RUSSIAN:
            self.fetch_russian_titles()

    def _shortcuts(self) -> None:
        for keys, fn in [
            (("Ctrl++", "Ctrl+=", QKeySequence.ZoomIn), lambda: self.set_zoom(theme.zoom() + 0.1)),
            (("Ctrl+-", QKeySequence.ZoomOut), lambda: self.set_zoom(theme.zoom() - 0.1)),
            (("Ctrl+0",), lambda: self.set_zoom(1.0)),
            (("Ctrl+O",), lambda: self.import_manually("file")),
            (("Ctrl+I",), lambda: self.import_manually("mal")),
            (("Ctrl+,",), lambda: self.open_settings()),
            (("Ctrl+Q",), self.quit_app),
            (("Ctrl+1",), lambda: self._nav_to(0)),
            (("Ctrl+2",), lambda: self._nav_to(1)),
            (("Ctrl+3",), lambda: self._nav_to(2)),
            (("Ctrl+4",), lambda: self._nav_to(3)),
            (("Ctrl+L",), self.next_layout),
        ]:
            seen = set()
            for k in keys:
                seq = QKeySequence(k)
                if seq.isEmpty() or seq.toString() in seen:
                    continue
                seen.add(seq.toString())
                QShortcut(seq, self, activated=fn, context=Qt.ApplicationShortcut)

    def _nav_to(self, n: int) -> None:
        self._go(n)

    def building(self):
        """While a page builds (thousands of widgets, each with a stream of events), take the
        Ctrl+scroll zoom filter off the application: every event through it is a call into Python."""
        from contextlib import contextmanager

        @contextmanager
        def ctx():
            app = QApplication.instance()
            app.removeEventFilter(self)
            try:
                yield
            finally:
                app.installEventFilter(self)
        return ctx()

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Wheel and event.modifiers() & Qt.ControlModifier:
            step = 0.1 if event.angleDelta().y() > 0 else -0.1
            self.set_zoom(theme.zoom() + step)
            return True
        return False

    def set_zoom(self, z: float) -> None:
        z = round(min(theme.MAX_ZOOM, max(theme.MIN_ZOOM, z)), 2)
        if abs(z - theme.zoom()) < 1e-6:
            return
        theme.apply(QApplication.instance(), z)
        self.state.settings.zoom = z
        self.busy.setMaximumWidth(theme.px(220))
        self._rebuild_sidebar()
        self.refresh_pages()
        if self.stack.currentWidget() is self.profile_page:
            self._clear_nav()
        self.statusBar().showMessage(_("Zoom {value}%").format(value=round(z * 100)), 1500)
        self.save()

    # ------------------------------------------------------------------ state

    def save(self) -> None:
        save_state(self.state)

    def _write_calendar(self) -> None:
        if self.state.settings.calendar_file:
            from ..calendar_export import write
            try:
                write(self.state)
            except OSError as e:
                log.warning("Couldn't write the calendar file: %s", e)

    def refresh(self) -> None:
        self.schedule_sync()
        self._write_calendar()
        self._update_backdrop()
        self.schedule_presence()
        self._update_sidebar_live()
        if self.shell.currentWidget() is self.welcome:
            self.welcome.refresh()
        self.refresh_pages()

    def replan(self, rebuild_today: bool = False) -> None:
        scheduler.replan(self.state, rebuild_today=rebuild_today)
        self.save()
        self.refresh()

    def _check_rollover(self, refresh: bool = True) -> None:
        """A new day can change the plan; a new week (Sunday 00:00) settles the old one."""
        if theme.seasonal_switch(self.state.settings) and refresh:
            # A seasonal theme starts or ends at midnight, even with Rinne left running.
            name = theme.PALETTES[self.state.settings.theme]["label"]
            self._restyle()
            self.toast.show_message(_("Theme changed to {name} for the new season").format(name=name), ms=6000)
        self._schedule_overtime_end()
        if self.state.overtime and scheduler.settle_overtime(self.state):
            # Time's up: what wasn't saved fails, and its episodes go back into this week's plan.
            scheduler.replan(self.state, rebuild_today=True)
            self.save()
            if refresh:
                self.statusBar().showMessage(_("Overtime is over"), 8000)
                self.refresh()
        if self.state.library and scheduler.plan_expired(self.state):
            old = self.state.week
            scheduler.replan(self.state)
            self.save()
            if old and old.calendar and refresh:
                start = date.fromisoformat(old.week_start)
                days = [self.state.day_log.get((start + timedelta(days=d)).isoformat()) for d in range(7)]
                done, failed = days.count("done"), days.count("failed")
                pending = len(scheduler.overtime_days(self.state))
                if pending:
                    self._schedule_overtime_end()
                    if self.state.settings.notify_goals:
                        self.notify(_("Overtime!"), _n(
                            "Last week has {n} unfinished day. You completed a day, so you have all of today to "
                            "finish it and save it.",
                            "Last week has {n} unfinished days. You completed a day, so you have all of today to "
                            "finish them and save them.", pending))
                elif done or failed:
                    summary = _n("Last week: {n} day complete, {failed} failed.",
                                 "Last week: {n} days complete, {failed} failed.", done, failed=failed)
                    self.statusBar().showMessage(_("New week! {summary}").format(summary=summary), 15000)
                    if self.state.settings.notify_goals:
                        planned = len(self.state.week.items) if self.state.week else 0
                        self.notify(_("A new week begins"), summary + " " + _n(
                            "{n} episode planned this week.", "{n} episodes planned this week.", planned))
            if refresh:
                self.refresh()
        self._schedule_midnight()

    def _schedule_overtime_end(self) -> None:
        """Settle overtime right at its deadline (00:00 Monday)."""
        if not self.state.overtime_until:
            return
        left = datetime.fromisoformat(self.state.overtime_until) - datetime.now()
        self._overtime_end.start(max(1000, int(left.total_seconds() * 1000) + 2000))

    def _schedule_midnight(self) -> None:
        """Check again just after midnight, so a new week starts right at Sunday 00:00."""
        now = datetime.now()
        midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time())
        self._midnight.start(int((midnight - now).total_seconds() * 1000) + 2000)

    # ------------------------------------------------------------------ actions

    def toggle_item(self, idx: int) -> None:
        week = self.state.week
        item = week.items[idx]
        day, was_complete = item.day, scheduler.day_done(self.state, item.day)
        mal_id, episode, ticked = item.mal_id, item.episode, not item.done
        event = scheduler.toggle_item(self.state, item)
        week = self.state.week
        week_done = False
        if not was_complete and week and scheduler.day_done(self.state, day):
            on = date.fromisoformat(week.week_start) + timedelta(days=day)
            self.week_page.celebrate = on.isoformat()
            self.statusBar().showMessage(_("{on} complete!").format(on=strftime(on, '%A')), 5000)
            week_done = all(scheduler.day_done(self.state, d) for d in range(7) if week.for_day(d))
        self.save()
        self.refresh()
        if event.finished:
            self._on_finished(event.finished)  # a finale moves the series on; no undo for that
            return
        if week_done:
            from .share import render_week_card
            self.toast.show_message(_("Week complete! Share it?"), _("Copy card"), lambda: (
                QApplication.clipboard().setPixmap(render_week_card(self.state)),
                self.toast.show_message(_("Card copied — paste it into Discord or anywhere else"), ms=3500)),
                ms=9000)
            return
        anime = self.state.library.get(mal_id)
        self.toast.show_message(_("{value} · episode {episode} {value2}").format(value=anime.name if anime else 'Episode', episode=episode, value2='watched' if ticked else 'unticked'), _("Undo"),
                                lambda: self._untoggle(mal_id, episode))

    def toggle_overtime(self, idx: int) -> None:
        """Tick an episode of last week's overtime; finishing a day there saves it."""
        ot = self.state.overtime
        if not ot or idx >= len(ot.items):
            return
        item = ot.items[idx]
        start = date.fromisoformat(ot.week_start)
        before = set(scheduler.overtime_days(self.state))
        event = scheduler.toggle_item(self.state, item)
        saved = sorted(before - set(scheduler.overtime_days(self.state)))
        self.save()
        self.refresh()
        if event.finished:
            self._on_finished(event.finished)
        elif not self.state.overtime and saved:
            self.toast.show_message(_("Last week saved! Every unfinished day is complete."), ms=6000)
        elif saved:
            names = ", ".join(strftime(start + timedelta(days=d), "%A") for d in saved)
            self.toast.show_message(_("{days} saved!").format(days=names), ms=5000)

    def _untoggle(self, mal_id: int, episode: int) -> None:
        """Undo a tick (or an untick). The plan may have been rebuilt, so find the episode again."""
        week = self.state.week
        idx = next((n for n, it in enumerate(week.items) if it.mal_id == mal_id and it.episode == episode), None)
        if idx is None:
            return
        self.toggle_item(idx)
        self.toast.hide()

    def move_show(self, mal_id: int, from_date, to_date) -> None:
        """Drag & drop: move a show's episodes from one day to another."""
        scheduler.move_show(self.state, mal_id, from_date, to_date)
        self.save()
        self.refresh()
        a = self.state.library.get(mal_id)
        self.statusBar().showMessage(_("Moved {value} to {to_date}").format(value=a.name if a else 'show', to_date=strftime(to_date, '%A')), 5000)

    def reorder_day(self, on, mal_ids: list) -> None:
        scheduler.reorder_day(self.state, on, mal_ids)
        self.save()
        self.refresh()

    def set_show_option(self, anime: Anime, **values) -> None:
        """Per-show planning controls: paused / pinned / pace."""
        for key, value in values.items():
            setattr(anime, key, value)
        self.replan(rebuild_today=True)

    def change_day_amount(self, day: int, delta: int) -> None:
        s = self.state.settings
        s.set_day_amount(day, max(0, s.day_amount(day) + delta))
        self.replan(rebuild_today=True)

    def edit_progress(self, anime: Anime) -> None:
        maximum = anime.episodes_total or 9999
        n, ok = QInputDialog.getInt(self, _("Episodes watched"), anime.name,
                                    anime.episodes_watched, 0, maximum)
        if ok:
            self.apply_progress(anime, n)

    def apply_progress(self, anime: Anime, watched: int) -> None:
        event = scheduler.set_progress(self.state, anime, watched)
        self.replan()
        if event.finished:
            self._on_finished(event.finished)

    def set_status(self, anime: Anime, status: str) -> None:
        if status == COMPLETED and anime.episodes_total:
            self.apply_progress(anime, anime.episodes_total)
            return
        anime.status = status
        if status == WATCHING and not anime.started_on:
            anime.started_on = date.today().isoformat()
        self.replan()

    def start_show(self, anime: Anime) -> None:
        from ..recommender import rank
        rotation = scheduler.current_rotation(self.state.library)
        sug = next((s for s in rank(self.state.library, None, rotation, taste=scheduler._taste(self.state))
                    if s.anime is anime), None)
        anime.origin = {"date": date.today().isoformat(), "kind": "manual",
                        "reasons": [t for p, t in sug.reasons if p > 0][:4] if sug else []}
        anime.status = WATCHING
        anime.started_on = date.today().isoformat()
        self.replan(rebuild_today=True)
        self._nav_to(0)
        self.statusBar().showMessage(_("Started {name}").format(name=anime.name), 5000)

    def build_lineup(self) -> None:
        from .lineup_dialog import LineupDialog
        dlg = LineupDialog(self)
        if not dlg.exec():
            self.save()
            return
        lu = dlg.result
        self.replan(rebuild_today=True)
        self._nav_to(0)
        self.toast.show_message(_("Watching list rebuilt: {start} started, {hold} put On Hold").format(
            start=len(lu.start), hold=len(lu.hold)), ms=5000)

    def remove_show(self, anime: Anime, reasons: list[str] | None = None) -> bool:
        """Take a show off your list entirely, here and on your connected accounts (after asking)."""
        mal_tokens, al_token, shiki = self._sync_targets()
        accounts = [name for name, on in (("MyAnimeList", mal_tokens), ("AniList", al_token),
                                          ("Shikimori", shiki)) if on]
        if not self._confirm_remove(anime, reasons, accounts):
            return False
        entry = {"mal_id": anime.mal_id, "anilist_id": anime.anilist_id, "title": anime.name}
        for svc, on in (("mal", mal_tokens), ("anilist", al_token), ("shikimori", shiki)):
            if on and anime.mal_id in self.state.synced.get(svc, {}):  # only where it is on the list
                self.state.removals.setdefault(svc, []).append(entry)
        self.state.library.pop(anime.mal_id, None)
        for plan in (self.state.week, self.state.overtime):
            if plan:
                plan.items = [i for i in plan.items if i.mal_id != anime.mal_id or i.done]
        self.replan(rebuild_today=True)
        self.toast.show_message(_("Removed {name} from your list").format(name=anime.name), ms=5000)
        self.schedule_sync()
        return True

    def _confirm_remove(self, anime: Anime, reasons: list[str] | None, accounts: list[str]) -> bool:
        text = _("Remove {name} from your list?").format(name=anime.name)
        if reasons:
            text += "\n\n" + "\n".join(f"•  {r}" for r in reasons)
        text += "\n\n" + (_("It's also removed from {accounts}.").format(accounts=", ".join(accounts)) if accounts
                           else _("Your history with it (episodes watched, stats) is kept."))
        box = QMessageBox(QMessageBox.Question, _("Remove from list"), text, parent=self)
        remove = box.addButton(_("Remove"), QMessageBox.DestructiveRole)
        box.addButton(_("Keep it"), QMessageBox.RejectRole)
        box.exec()
        return box.clickedButton() is remove

    def toggle_excluded(self, anime: Anime) -> None:
        anime.excluded = not anime.excluded
        self.replan()

    def open_mal(self, anime: Anime) -> None:
        QDesktopServices.openUrl(QUrl(f"https://myanimelist.net/anime/{anime.mal_id}"))

    def _on_finished(self, finished: Anime) -> None:
        if not self.state.settings.auto_replace:
            self.statusBar().showMessage(_("Finished {name}!").format(name=finished.name), 8000)
            return
        cid = self.state.settings.mal_api_client_id()
        self.statusBar().showMessage(_("Finished {name} — finding what comes next…").format(name=finished.name))

        def find(state, show):
            return scheduler.find_replacement(state, show, lambda i: mal.lookup(i, cid))

        def done(result):
            sug, fetched = result
            added = []
            if sug:
                added = scheduler.apply_replacement(self.state, sug, fetched, finished=finished).added
            scheduler.replan(self.state)
            self.save()
            self.refresh()
            self.statusBar().clearMessage()
            ReplacementDialog(finished, sug, added, self).exec()
            if any(a.needs_enrichment for a in added):
                self.run_enrich()  # couldn't fetch details just now; retry in the background

        self._run(find, (self.state, finished), done, with_progress=False, exclusive=False)

    def open_settings(self, section: str | None = None) -> None:
        if self.stack.currentWidget() not in (self.profile_page, self.settings_page):
            self._back_to = self.stack.currentIndex()
        self.stack.setCurrentWidget(self.settings_page)
        self._clear_nav()
        self.settings_page.show_section(section or self.settings_page.section)

    # ------------------------------------------------------------------ welcome & tour

    def show_welcome(self) -> None:
        self.statusBar().hide()
        self.shell.setCurrentWidget(self.welcome)
        self.welcome.go(0)

    def finish_welcome(self, tour: bool) -> None:
        self.state.onboarded = True
        self.state.settings.last_seen_version = __version__
        scheduler.replan(self.state, rebuild_today=True)
        self.save()
        self.shell.setCurrentWidget(self.main_view)
        self.statusBar().setVisible(not theme.COMPACT)
        self._nav_to(0)
        self.refresh()
        if tour:
            QTimer.singleShot(250, self.start_tour)

    def start_tour(self) -> None:
        if self.shell.currentWidget() is not self.main_view:
            self.shell.setCurrentWidget(self.main_view)
        week = lambda: self._nav_to(0)  # noqa: E731
        steps = [
            Step(_("Your Week"), _("Your plan for this week, Sunday to Saturday, built from the shows on your "
                 "Watching list. A new week is planned at 00:00 every Sunday."), lambda: self.nav_target(0), week),
            Step(_("Your week at a glance"), _("Each day of the week: ✓ when it's complete, ! when an earlier day is "
                 "still unfinished. Unfinished days count as failed once the week restarts."),
                 lambda: getattr(self.week_page, "strip", None), week),
            Step(_("Tick as you watch"), _("Click the circle on an episode when you've watched it. Finish all of a "
                 "day's episodes and the day is checked off. Use − / + to watch more or less on a day, drag a "
                 "show to another day, and click any card to open the show's profile."),
                 lambda: getattr(self.week_page, "first_day", None), week),
            Step(_("Up Next"), _("What takes over when each show ends. The next season always comes first — "
                 "even if it isn't on your list yet — otherwise the best pick from Plan to Watch."),
                 lambda: self.nav_target(1)),
            Step(_("Library"), _("Your whole list as posters. Click any show for its profile: why it's on your "
                 "list, cast & voice actors, and new seasons coming up."), lambda: self.nav_target(2)),
            Step(_("Stats"), _("Your daily goals (days complete and failed), episodes per week and per day, "
                 "streaks, top genres and all-time totals."), lambda: self.nav_target(3)),
            Step(_("Connect"), _("Connect MyAnimeList or AniList: your list comes in and your progress is "
                 "saved there as you watch. You can also import a file or username by hand."),
                 lambda: getattr(self.lib_page, "import_btn", None) if theme.COMPACT else self.import_btn,
                 (lambda: self._nav_to(2)) if theme.COMPACT else None),
            Step(_("Up next today"), _("Today's next episode, always one click away."),
                 lambda: None if theme.COMPACT else self.up_next_host),
            Step(_("Settings"), _("Themes, the background slideshow, notifications, Discord and more. "
                 "That's the tour — enjoy Rinne!"), lambda: self.nav_target(4)),
        ]
        self._tour = TourOverlay(self.centralWidget(), steps)
        self._tour.finished.connect(lambda: self._nav_to(0))
        self._tour.start()

    def settings_changed(self, kind: str = "save") -> None:
        """Called by the Settings page after it changes a setting."""
        s = self.state.settings
        if kind == "replan":
            scheduler.replan(self.state, rebuild_today=True)
            self.save()
            self.refresh_pages(skip=self.settings_page)
            return
        if kind == "backdrop":
            self._configure_backdrop()
            if s.backdrop != theme.BACKDROP:
                self._restyle()
        elif kind == "discord":
            self.update_presence(force=True)
            if self.stack.currentWidget() is self.settings_page:
                QTimer.singleShot(1200, self.settings_page.refresh)
        elif kind == "tray":
            self.update_tray()
        elif kind == "calendar":
            self._write_calendar()
        self.save()

    def _configure_backdrop(self) -> None:
        s = self.state.settings
        self.backdrop.configure(s.slide_seconds, s.backdrop_dim)

    def restore_backup(self, path: str) -> None:
        import json

        from ..storage import State
        try:
            state = State.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, TypeError) as e:
            QMessageBox.warning(self, _("Restore failed"), _("That file isn't a valid backup: {e}").format(e=e))
            return
        self.state = state
        models.title_language = state.settings.title_language
        self.save()
        self._restyle()
        self.replan(rebuild_today=True)
        self.statusBar().showMessage(_("Backup restored"), 6000)

    def reset_settings(self) -> None:
        from ..models import Settings
        old = self.state.settings
        fresh = Settings()
        # Keep account details: they're data, not preferences.
        fresh.mal_username, fresh.mal_client_id = old.mal_username, old.mal_client_id
        fresh.discord_app_id = old.discord_app_id
        self.state.settings = fresh
        models.title_language = fresh.title_language
        self.save()
        self._restyle()
        self.replan(rebuild_today=True)

    # ------------------------------------------------------------------ background work

    def _run(self, fn: Callable, args: tuple, on_done: Callable, with_progress: bool = True,
             cancellable: bool = False, exclusive: bool = True,
             on_error: Callable[[str], None] | None = None) -> None:
        """Run `fn` on a worker thread. Exclusive jobs (imports, metadata refresh) run one at a
        time; non-exclusive ones (a finale's replacement lookup) start immediately."""
        if exclusive and self._exclusive is not None:
            self._queue.append((fn, args, on_done, with_progress, cancellable, on_error))
            return
        thread = QThread(self)
        worker = Worker(fn, args, with_progress, cancellable)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.on_done = on_done
        worker.on_error = on_error
        # Connect to bound methods of this window so results are delivered on the GUI thread
        # (a plain function or lambda would run on the worker thread).
        worker.progress.connect(self._on_progress)
        worker.done.connect(self._on_job_done)
        worker.failed.connect(self._on_job_failed)
        for sig in (worker.done, worker.failed):
            sig.connect(thread.quit)
        job = (thread, worker)
        thread.finished.connect(lambda job=job: self._job_finished(job))
        self._jobs.append(job)
        if exclusive:
            self._exclusive = job
        self.busy.setRange(0, 0)
        self.busy.show()
        self.cancel_btn.setVisible(any(w.cancellable for _, w in self._jobs))
        thread.start()

    def _on_job_done(self, result) -> None:
        worker = self.sender()
        if isinstance(worker, Worker):
            worker.on_done(result)

    def _on_job_failed(self, message: str) -> None:
        log.warning("Background task failed: %s", message)
        worker = self.sender()
        if isinstance(worker, Worker) and worker.on_error:
            worker.on_error(message)
        else:
            QMessageBox.warning(self, _("Something went wrong"), message)

    def _on_progress(self, n: int, total: int, text: str) -> None:
        self.busy.setRange(0, total)
        self.busy.setValue(n)
        self._progress_text = text
        self.statusBar().showMessage(text)

    def _cancel_worker(self) -> None:
        for _job, worker in self._jobs:
            if worker.cancellable:
                worker.stop_requested = True

    def _job_finished(self, job: tuple) -> None:
        thread, worker = job
        self._jobs.remove(job)
        worker.deleteLater()
        thread.deleteLater()
        if job is self._exclusive:
            self._exclusive = None
        self.save()
        if not self._jobs:
            self.busy.hide()
            # A job's last progress line ("Looking up …") would otherwise stay for good when it
            # failed or finished without a message of its own.
            if self.statusBar().currentMessage() == getattr(self, "_progress_text", None):
                self.statusBar().clearMessage()
        self.cancel_btn.setVisible(any(w.cancellable for _, w in self._jobs))
        if self._queue and self._exclusive is None:
            fn, args, on_done, wp, c, err = self._queue.pop(0)
            self._run(fn, args, on_done, wp, c, on_error=err)

    def closeEvent(self, event) -> None:
        if not self._quitting and self.close_keeps_running():
            self.save()
            self.hide()
            event.ignore()
            if not getattr(self, "_told_tray", False):
                self._told_tray = True
                self.notify(DISPLAY_NAME, _("Still running in the tray. Quit from the tray menu."))
            return
        self.shutdown_desktop()
        self._queue.clear()
        for thread, worker in list(self._jobs):
            worker.stop_requested = True
            thread.quit()
            if not thread.wait(3000):
                # Stuck in a slow network retry; nothing it holds needs cleaning up.
                thread.terminate()
                thread.wait()
        self.save()
        super().closeEvent(event)
