"""Desktop integration for the main window: tray icon, notifications, Discord Rich Presence."""

from __future__ import annotations

import os
import shutil
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from PySide6.QtCore import QProcess, QTimer
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from .. import DISPLAY_NAME, scheduler
from ..discord_rpc import DiscordRPC, build_activity
from ..i18n import _, _n
from ..logs import log
from ..models import CURRENTLY_AIRING, WATCHING


def app_icon() -> QIcon:
    from .common import asset
    icon = QIcon()
    for n in (16, 24, 32, 48, 64, 128, 256, 512):
        icon.addFile(asset(f"icon-{n}.png"))
    return icon


class DesktopMixin:
    """Mixed into MainWindow; relies on self.state, self.save(), self.statusBar()."""

    def _init_desktop(self) -> None:
        self._quitting = False
        self._tray: QSystemTrayIcon | None = None
        self._tray_next: QAction | None = None
        self._rpc: DiscordRPC | None = None
        self._rpc_last: dict | None = None
        self._rpc_sent_at = 0.0
        self._started_at = time.time()
        if QSystemTrayIcon.isSystemTrayAvailable():
            self._tray = QSystemTrayIcon(app_icon(), self)
            self._tray.setToolTip(DISPLAY_NAME)
            menu = QMenu()
            menu.addAction(_("Open {DISPLAY_NAME}").format(DISPLAY_NAME=DISPLAY_NAME), self.show_window)
            self._tray_next = menu.addAction(_("Nothing planned today"))
            self._tray_next.setEnabled(False)
            menu.addSeparator()
            menu.addAction(_("Quit"), self.quit_app)
            self._tray.setContextMenu(menu)
            self._tray.activated.connect(self._tray_activated)
            self._tray_menu = menu
        self.update_tray()
        # Coalesce bursts of changes (e.g. ticking several episodes) into one Discord update.
        self._presence_timer = QTimer(self, singleShot=True, interval=2000, timeout=self.update_presence)
        self._desk_timer = QTimer(self, interval=60 * 1000, timeout=self._desktop_tick)
        self._desk_timer.start()
        QTimer.singleShot(2000, self._desktop_tick)

    # ------------------------------------------------------------------ tray / window

    def tray_available(self) -> bool:
        return self._tray is not None

    def close_keeps_running(self) -> bool:
        return self._tray is not None and self.state.settings.close_to_tray

    def update_tray(self) -> None:
        if self._tray is None:
            return
        s = self.state.settings
        self._tray.setVisible(s.close_to_tray or s.start_minimized)
        nxt = self.next_up()
        if self._tray_next is not None:
            self._tray_next.setText(_("Up next: {name} — ep {value}").format(name=nxt[0].name, value=nxt[1]) if nxt else _("All caught up today"))

    def should_start_hidden(self) -> bool:
        return self._tray is not None and self.state.settings.start_minimized

    def show_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()
        from .welcome_back import show_if_due
        show_if_due(self)  # back from the tray on a new day

    def _tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            if self.isVisible() and not self.isMinimized():
                self.hide()
            else:
                self.show_window()

    def quit_app(self) -> None:
        self._quitting = True
        self.close()
        QApplication.instance().quit()

    # ------------------------------------------------------------------ desktop icon

    def refresh_installed_icons(self) -> None:
        """install.sh copies the app icon into your desktop's icon folder. After an update with a new
        icon those copies go stale, so the menu and taskbar keep the old one; refresh them."""
        if not sys.platform.startswith("linux"):
            return
        from .common import asset
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "icons" / "hicolor"
        changed = False
        for size in (16, 24, 32, 48, 64, 128, 256, 512):
            installed = base / f"{size}x{size}" / "apps" / "rinne.png"
            ours = Path(asset(f"icon-{size}.png"))
            try:
                if installed.exists() and ours.exists() and installed.read_bytes() != ours.read_bytes():
                    shutil.copyfile(ours, installed)
                    changed = True
            except OSError as e:
                log.warning("Couldn't refresh the installed icon %s: %s", installed, e)
        if changed:
            log.info("Refreshed the installed app icons")
            os.utime(base)  # icon themes notice a changed folder
            for tool, args in (("gtk-update-icon-cache", ["-f", "-t", str(base)]),
                               ("kbuildsycoca6", []), ("kbuildsycoca5", [])):
                if shutil.which(tool):
                    QProcess.startDetached(tool, args)

    # ------------------------------------------------------------------ notifications

    def notify(self, title: str, body: str) -> None:
        from .common import asset
        if shutil.which("notify-send"):
            QProcess.startDetached("notify-send", ["-a", DISPLAY_NAME, "-i", asset("icon-256.png"), title, body])
        elif self._tray is not None:
            self._tray.show()
            self._tray.showMessage(title, body, app_icon(), 8000)
        else:
            self.statusBar().showMessage(f"{title} — {body}", 10000)

    def test_notification(self) -> None:
        nxt = self.next_up()
        self.notify(DISPLAY_NAME, _("Notifications work! Up next: {name}, episode {value}.").format(name=nxt[0].name, value=nxt[1])
                    if nxt else _("Notifications work!"))

    def next_up(self):
        """(anime, episode) of today's first unwatched planned episode, or None."""
        week, start = self.state.week, scheduler.plan_start(self.state)
        if not week or not start:
            return None
        offset = (date.today() - start).days
        for it in week.items:
            if it.day == offset and not it.done and it.mal_id in self.state.library:
                return self.state.library[it.mal_id], it.episode
        return None

    def _today_items(self):
        week, start = self.state.week, scheduler.plan_start(self.state)
        if not week or not start:
            return []
        offset = (date.today() - start).days
        return [i for i in week.items if i.day == offset]

    def _desktop_tick(self) -> None:
        s = self.state.settings
        now = datetime.now()
        changed = False
        if s.notify_new_episodes:
            for a in self.state.library.values():
                if a.status != WATCHING or a.airing_status != CURRENTLY_AIRING or not a.next_airing:
                    continue
                try:
                    aired_at = datetime.fromisoformat(a.next_airing)
                except ValueError:
                    continue
                # Only announce recent releases, so a first run doesn't flood you.
                if aired_at <= now <= aired_at + timedelta(hours=12) and \
                        self.state.notified.get(a.mal_id, 0) < a.next_episode:
                    self.state.notified[a.mal_id] = a.next_episode
                    self.notify(_("New episode: {name}").format(name=a.name), _("Episode {next_episode} is out.").format(next_episode=a.next_episode))
                    changed = True
        if s.daily_reminder and self.state.last_reminder != date.today().isoformat():
            hh, mm = (int(x) for x in (s.reminder_time or "19:00").split(":"))
            if (now.hour, now.minute) >= (hh, mm):
                items = self._today_items()
                todo = [i for i in items if not i.done]
                if todo:
                    names = []
                    for i in todo:
                        a = self.state.library.get(i.mal_id)
                        if a and a.name not in names:
                            names.append(a.name)
                    self.notify(_("Today's plan"), _n("{n} episode to go: {shows}", "{n} episodes to go: {shows}",
                                                      len(todo), shows=", ".join(names[:4])
                                                      + ("…" if len(names) > 4 else "")))
                self.state.last_reminder = date.today().isoformat()
                changed = True
        if s.notify_goals and now.weekday() == 5 and now.hour >= 20 and self.state.week:
            week = self.state.week
            if week.calendar and self.state.last_goal_reminder != week.week_start:
                start = date.fromisoformat(week.week_start)
                left = [d for d in range(7) if week.for_day(d) and not week.day_complete(d)
                        and not scheduler.day_failed(self.state, d)
                        and start + timedelta(days=d) <= now.date()]
                earned = any(scheduler.day_done(self.state, d) for d in range(7))
                if left and earned:
                    self.notify(_("Your week ends at midnight"),
                                _n("{n} day is unfinished. You completed a day this week, so you get Overtime: "
                                   "all of tomorrow to finish it.",
                                   "{n} days are unfinished. You completed a day this week, so you get Overtime: "
                                   "all of tomorrow to finish them.", len(left)))
                elif left:
                    self.notify(_("Your week ends at midnight"),
                                _n("{n} unfinished day will count as failed when the new week starts.",
                                   "{n} unfinished days will count as failed when the new week starts.",
                                   len(left)))
                self.state.last_goal_reminder = week.week_start
                changed = True
        if s.weekly_recap and now.weekday() == 5 and now.hour >= 19:  # Saturday evening: the week's last day
            week = f"{now.isocalendar().year}-W{now.isocalendar().week:02d}"
            if self.state.last_recap != week:
                from ..stats import compute, recap_text
                stats = compute(self.state)
                if stats.week_episodes:
                    self.notify(_("Your week in anime"), recap_text(stats))
                self.state.last_recap = week
                changed = True
        if changed:
            self.save()
        self.update_tray()
        self.update_presence()

    # ------------------------------------------------------------------ Discord

    def _presence_activity(self) -> dict:
        s = self.state.settings
        items = self._today_items()
        done = sum(i.done for i in items)
        nxt = self.next_up()
        progress = _n("{done} of {n} episode watched today", "{done} of {n} episodes watched today", len(items), done=done) if items else _("No episodes planned today")
        if s.discord_private:
            return build_activity(None, _("Planning the week") if items else _("Taking a day off"), progress,
                                  buttons=False, started=self._started_at)
        if nxt:
            anime, ep = nxt
            total = _(" of {episodes_total}").format(episodes_total=anime.episodes_total) if anime.episodes_total else ""
            return build_activity(anime.name, anime.name, _("Up next: episode {ep}{total} · {progress}").format(ep=ep, total=total, progress=progress),
                                  anime.image_url if s.discord_show_cover else "", anime.mal_id,
                                  s.discord_buttons, self._started_at)
        return build_activity(None, _("All caught up today ✓") if items else _("Planning the week"),
                              _n("{n} episode in this week's plan", "{n} episodes in this week's plan",
                  len(self.state.week.items) if self.state.week else 0),
                              buttons=s.discord_buttons, started=self._started_at)

    def schedule_presence(self) -> None:
        if getattr(self, "_presence_timer", None) is not None and self.state.settings.discord_enabled:
            self._presence_timer.start()

    def _discord(self, fn, wait: bool = False):
        """Run a Discord call on its own thread, one at a time and in order: connecting waits on
        Discord's socket (seconds when Discord is slow), which froze the window when done here."""
        if getattr(self, "_rpc_pool", None) is None:
            from concurrent.futures import ThreadPoolExecutor
            self._rpc_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="discord")
        future = self._rpc_pool.submit(fn)
        if wait:
            try:
                return future.result(timeout=6)
            except Exception:  # noqa: BLE001 — a timeout or a socket error: not connected
                return None
        return future

    def update_presence(self, force: bool = False, wait: bool = False) -> None:
        s = self.state.settings
        client_id = s.discord_client_id()
        if not s.discord_enabled:
            if self._rpc is not None:
                self._discord(self._rpc.close, wait)
                self._rpc = None
                self._rpc_last = None
            return
        if self._rpc is None or self._rpc.client_id != client_id:
            if self._rpc is not None:
                self._discord(self._rpc.close)
            self._rpc = DiscordRPC(client_id)
            self._rpc_last = None
        activity = self._presence_activity()
        # Discord rate-limits updates; only resend on change (or every 15 min as a keep-alive).
        if not force and activity == self._rpc_last and time.time() - self._rpc_sent_at < 900:
            return
        self._rpc_last, self._rpc_sent_at = activity, time.time()  # don't queue the same one twice
        rpc = self._rpc

        def send() -> bool:
            ok = rpc.set_activity(activity)
            if not ok and self._rpc is rpc:
                self._rpc_last = None  # try again on the next update
            return ok
        self._discord(send, wait)

    def discord_status(self) -> str:
        s = self.state.settings
        if not s.discord_enabled:
            return _("Rich Presence is off.")
        if self._rpc is not None and self._rpc.connected:
            return _("Connected — your status is showing on Discord.")
        return self._rpc.last_error if self._rpc and self._rpc.last_error else _("Not connected yet.")

    def test_discord(self) -> str:
        enabled = self.state.settings.discord_enabled
        self.state.settings.discord_enabled = True
        self.update_presence(force=True, wait=True)  # you're waiting for the answer
        self.state.settings.discord_enabled = enabled
        ok = self._rpc is not None and self._rpc.connected
        if not enabled:
            self.update_presence()  # turn it back off
        return (_("Connected! Check your Discord profile.") + ("" if enabled else _(" (Enable it to keep it on.)"))
                if ok else f"Couldn't connect: {self._rpc.last_error if self._rpc else _('unknown error')}")

    def shutdown_desktop(self) -> None:
        if self._rpc is not None:
            self._discord(self._rpc.close, wait=True)
        if getattr(self, "_rpc_pool", None) is not None:
            self._rpc_pool.shutdown(wait=False, cancel_futures=True)
        if self._tray is not None:
            self._tray.hide()
