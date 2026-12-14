"""Interface tests: the real window, offscreen, with a temporary profile and no network."""

import os
import socket
import sys
import urllib.error
import urllib.request
from datetime import date

import pytest

# Always offscreen: desktops often set QT_QPA_PLATFORM themselves (e.g. "wayland;xcb"), and then
# test windows, and any dialog waiting for a click, appeared on screen and stalled the run.
os.environ["QT_QPA_PLATFORM"] = "offscreen"
QtWidgets = pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QEvent, QMimeData, QPointF, Qt, QThread  # noqa: E402
from PySide6.QtGui import QDropEvent  # noqa: E402
from PySide6.QtWidgets import QAbstractScrollArea, QApplication, QPushButton, QWidget  # noqa: E402

from rinne.models import FINISHED_AIRING, Anime, Settings  # noqa: E402
from rinne.storage import State, load_state, save_state  # noqa: E402


@pytest.fixture(autouse=True)
def no_waiting_popups(monkeypatch):
    """A popup that waits for a click fails the test at once instead of stalling the run.
    Tests that expect one patch its exec() themselves."""
    from PySide6.QtWidgets import QDialog, QMessageBox

    popups: list[str] = []  # opened from timers too, where raising wouldn't reach the test

    def opened(self, *a, **k):
        popups.append(self.windowTitle())
        return 0

    def box(parent, title, *a, **k):
        popups.append(title)
        return QMessageBox.StandardButton.NoButton
    monkeypatch.setattr(QDialog, "exec", opened)
    monkeypatch.setattr(QMessageBox, "exec", opened)
    for name in ("warning", "information", "question", "critical"):
        monkeypatch.setattr(QMessageBox, name, box)
    yield
    QApplication.processEvents()
    assert not popups, f"popups opened that would wait for a click: {popups}"


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def show(mal_id, title, **kw):
    kw.setdefault("episodes_total", 12)
    kw.setdefault("airing_status", FINISHED_AIRING)
    kw.setdefault("status", "watching")
    return Anime(mal_id=mal_id, title=title, enriched=True, artwork_checked=True, anilist_id=mal_id,
                 title_native="アニメ", meta_version=99, **kw)


@pytest.fixture
def win(app, tmp_path, monkeypatch, request):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    def offline(*_a, **_k):
        raise urllib.error.URLError(socket.gaierror(-3, "Temporary failure in name resolution"))
    monkeypatch.setattr(urllib.request, "urlopen", offline)
    from rinne import net
    monkeypatch.setattr(net, "online", lambda timeout=3.0: True)

    shows = [show(1, "Frieren", episodes_watched=3, episodes_total=28),
             show(2, "Dandadan", episodes_watched=10),
             show(3, "Ao no Hako", episodes_total=25),
             show(4, "Mushishi", status="plan_to_watch", episodes_total=26),
             show(5, "Ping Pong", status="completed", episodes_watched=11, episodes_total=11, user_score=9)]
    from rinne import __version__
    settings = Settings(check_updates=False, discord_enabled=False, notify_new_episodes=False,
                        last_seen_version=__version__,
                        notify_premieres=False, weekly_recap=False, sync_mal=False, sync_anilist=False)
    state = State(library={a.mal_id: a for a in shows}, settings=settings)
    state.settings.ui_layout = "classic"  # most tests are about Classic's Your Week; Gallery's pick it
    state.settings.welcome_back = False  # its own test turns it on
    state.onboarded = True
    catalog = getattr(request, "param", None)  # indirect parametrize: a language code, or a test catalog
    if isinstance(catalog, str):
        state.settings.language = catalog
    elif catalog:
        import json

        from rinne import i18n
        (tmp_path / "xx.json").write_text(json.dumps(catalog), encoding="utf-8")
        monkeypatch.setattr(i18n, "LOCALE_DIR", tmp_path)
        state.settings.language = "xx"
    save_state(state)

    from rinne.gui import window
    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *exc: errors.append(exc))
    w = window.MainWindow()
    w.notify = lambda *a: None
    w.resize(1400, 900)
    w.show()
    app.processEvents()
    w.errors = errors
    yield w
    w._quitting = True
    w.close()
    w.deleteLater()
    # processEvents() skips deferred deletes; without this every old window stays alive and
    # makes each later stylesheet change slower.
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()
    from rinne import i18n
    i18n.set_language("en")
    assert not errors, errors


def test_every_page_renders(win, app):
    for n, page in enumerate(win.pages[:4]):
        win._go(n)
        app.processEvents()
        assert win.stack.currentWidget() is page
        assert page.isVisible()
    win.open_profile(win.state.library[1])
    app.processEvents()
    assert win.stack.currentWidget() is win.profile_page
    win.open_settings()
    app.processEvents()
    assert win.stack.currentWidget() is win.settings_page


def test_ticking_an_episode_advances_progress_and_saves(win, app):
    items = win.state.week.items
    idx = next(i for i, it in enumerate(items) if it.mal_id == 2 and not it.done)
    win.toggle_item(idx)
    app.processEvents()
    assert win.state.library[2].episodes_watched == 11
    assert load_state().library[2].episodes_watched == 11  # written to disk


def test_stale_pages_refresh_when_opened(win, app):
    win._go(0)
    lib = win.lib_page
    win.state.library[4].status = "watching"
    win.refresh()  # library is hidden: marked stale, not rebuilt
    assert 2 in win._stale
    win._go(2)
    assert 2 not in win._stale
    assert "4 watching" in lib.count.text()


def test_dropping_a_show_on_another_day_moves_it(win, app):
    today = date.today()
    week = win.week_page
    rows = [r for r in week.findChildren(QWidget) if getattr(r, "on", None) and r.acceptDrops()]
    src = next(r for r in rows if r.on == today and r._cards())
    dst = next((r for r in rows if r.on > today), None)
    if dst is None:
        pytest.skip("Saturday: no later day this week to drop onto")
    mal_id = src._cards()[0].mal_id
    mime = QMimeData()
    mime.setData("application/x-rinne-show", f"{mal_id}|{today.isoformat()}".encode())
    event = QDropEvent(QPointF(5, 5), Qt.MoveAction, mime, Qt.LeftButton, Qt.NoModifier)
    dst.dropEvent(event)
    app.processEvents()
    start = date.fromisoformat(win.state.week.week_start)
    on_dst = [it.mal_id for it in win.state.week.items if it.day == (dst.on - start).days]
    on_src = [it.mal_id for it in win.state.week.items if it.day == (today - start).days]
    assert mal_id in on_dst
    assert mal_id not in on_src


def _widest(win: QWidget, limit: int = 330) -> list[str]:
    """The innermost visible widgets that need more than `limit` px (for failure messages)."""
    wide = [w for w in win.findChildren(QWidget) if w.isVisible() and w.minimumSizeHint().width() > limit]
    inner = [w for w in wide if not any(c in wide for c in w.findChildren(QWidget))]
    return [f"{type(w).__name__}#{w.objectName()} {w.minimumSizeHint().width()}px "
            f"{getattr(w, 'text', lambda: '')()!r:.40}" for w in inner][:8]


def _overflowing(page: QWidget, limit: int) -> list[str]:
    """Visible widgets whose right edge passes `limit`, ignoring ones inside sideways-scrolling areas."""
    bad = []
    for w in page.findChildren(QWidget):
        if not w.isVisible() or w.width() == 0:
            continue
        parent, sideways = w.parentWidget(), False
        while parent is not None and parent is not page:
            if isinstance(parent, QAbstractScrollArea) and (
                    parent.property("sideways") or parent.horizontalScrollBarPolicy() != Qt.ScrollBarAlwaysOff):
                sideways = True
                break
            parent = parent.parentWidget()
        if sideways:
            continue
        right = w.mapTo(page.window(), w.rect().topRight()).x()
        if right > limit + 1:
            bad.append(f"{type(w).__name__}#{w.objectName()} right={right}")
    return bad


def test_phone_width_has_no_sideways_overflow(win, app):
    import time
    # The first resize switches to the phone layout, which lowers the minimum width; some
    # platforms (Windows) deliver the resize events a little later, so keep trying briefly.
    end = time.time() + 5
    while time.time() < end and win.width() > 360:
        win.resize(320, 700)
        app.processEvents()
        time.sleep(0.02)
    assert win.width() <= 360, (win.minimumSizeHint(), _widest(win))
    for n in range(4):
        win._go(n)
        app.processEvents()
        assert not _overflowing(win.pages[n], win.width()), (n, _overflowing(win.pages[n], win.width())[:5],
                                                              _widest(win.pages[n], 250))


@pytest.mark.parametrize("win", [{"_language": "Test", "Library": "Bibliothek",
                                  "Appearance": "Aussehen", "Interface language": "Sprache"}], indirect=True)
def test_interface_uses_the_chosen_translation(win, app):
    from PySide6.QtWidgets import QLabel, QPushButton
    texts = {b.text() for b in win.findChildren(QPushButton)}
    assert "Bibliothek" in texts and "Library" not in texts
    assert "Up Next" in texts  # untranslated strings stay English
    win.open_settings()
    app.processEvents()
    assert "Aussehen" in {b.text() for b in win.settings_page.findChildren(QPushButton)}
    win.settings_page.show_section("general")
    app.processEvents()
    assert "Sprache" in {lbl.text() for lbl in win.settings_page.findChildren(QLabel)}


def test_finishing_today_celebrates_then_folds_the_day(win, app, monkeypatch):
    import time

    from rinne.gui import week as week_mod
    monkeypatch.setattr(week_mod, "CELEBRATION_MS", 60)
    monkeypatch.setattr(week_mod, "FOLD_MS", 40)
    win._on_finished = lambda *a: None  # a finale opens a "what's next" dialog
    win._go(0)
    today = (date.today() - date.fromisoformat(win.state.week.week_start)).days
    while not win.state.week.day_complete(today):
        idx = next(n for n, it in enumerate(win.state.week.items) if it.day == today and not it.done)
        before = [(it.mal_id, it.episode) for it in win.state.week.items if it.day == today]
        win.toggle_item(idx)
        app.processEvents()
        after = [(it.mal_id, it.episode) for it in win.state.week.items if it.day == today]
        assert sorted(before) == sorted(after)  # ticking doesn't reshuffle today's list
    assert win.state.day_log[date.today().isoformat()] == "done"
    assert win.week_page.findChildren(week_mod.Celebration)  # playing over today's row
    end = time.time() + 2
    while time.time() < end and not win.week_page.findChildren(week_mod.CompletedDay):
        app.processEvents()
        time.sleep(0.01)
    assert win.week_page.findChildren(week_mod.CompletedDay)  # folded to one line
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    assert not win.week_page.findChildren(week_mod.Celebration)


def test_manual_import_explains_what_connecting_gives_unless_connected(win, app, monkeypatch):
    from rinne.gui import connect
    asked = []
    monkeypatch.setattr(connect, "confirm_manual", lambda w: asked.append(1) or False)
    imported = []
    monkeypatch.setattr(win, "import_file", lambda: imported.append("file"))
    win.import_manually("file")
    assert asked == [1] and imported == []  # chose "Connect instead" / cancel
    win.state.settings.anilist_token = "t"
    win.import_manually("file")
    assert asked == [1] and imported == ["file"]  # connected: no nagging


def test_whats_new_shows_once_after_an_update(win, app, monkeypatch):
    from rinne.gui import dialogs
    shown = []
    monkeypatch.setattr(dialogs.WhatsNewDialog, "exec", lambda self: shown.append(1))
    win.state.settings.last_seen_version = "0.5.2"
    win._maybe_whats_new()
    win._maybe_whats_new()
    assert shown == [1]


def test_update_popup_and_notification_once_per_release(win, app, monkeypatch):
    from rinne import updates
    from rinne.gui import dialogs
    popups, notes = [], []
    monkeypatch.setattr(dialogs.UpdateDialog, "exec", lambda self: popups.append(1))
    monkeypatch.setattr(win, "notify", lambda title, body: notes.append(title))
    monkeypatch.setattr(updates, "managed_by", lambda: "")
    rel = {"version": "9.0.0", "url": "https://example.com", "name": "", "notes": "**Big** update"}
    monkeypatch.setattr(updates, "check", lambda: rel)
    import time
    for _ in range(2):  # the second check finds the same release
        win.update_info = None
        win.check_for_updates()
        end = time.time() + 3
        while time.time() < end and win.update_info is None:  # the check runs in a worker thread
            app.processEvents()
            time.sleep(0.01)
    assert popups == [1] and notes == ["Rinne 9.0.0 is available"]


def test_only_the_current_page_is_highlighted_in_the_sidebar(win, app):
    """After a profile or Settings (which clear the highlight), clicking pages must move it."""
    win.open_profile(win.state.library[1])
    app.processEvents()
    for n in (1, 2, 3, 0):
        win.nav.button(n).click()  # a real click, like the mouse
        app.processEvents()
        assert [b.isChecked() for b in win.nav.buttons()] == [i == n for i in range(4)]
    win.open_settings()
    app.processEvents()
    win.nav.button(2).click()
    app.processEvents()
    assert [b.isChecked() for b in win.nav.buttons()] == [False, False, True, False]
    assert not win.settings_btn.isChecked()


def test_background_pull_brings_in_progress_made_elsewhere(win, app, monkeypatch):
    import time

    from rinne import anilist
    from rinne.gui import services
    win.state.settings.anilist_token, win.state.settings.anilist_user = "tok", "me"
    win.state.synced["anilist"] = {}
    account = []
    for a in win.state.library.values():
        b = Anime(**{k: v for k, v in a.to_dict().items()})
        if a.mal_id == 2:
            b.episodes_watched = a.episodes_watched + 1  # watched one more on AniList's app
        account.append(b)
    monkeypatch.setattr(anilist, "fetch_user_list", lambda user, progress=None, token="": (account, 0))
    pushed = []
    monkeypatch.setattr(services.sync, "push_all", lambda *a, **k: pushed.append(a) or {})
    start = date.fromisoformat(win.state.week.week_start)
    today = (date.today() - start).days
    first = next(it for it in win.state.week.items if it.mal_id == 2 and it.day == today)
    win.pull_accounts()
    end = time.time() + 3
    while time.time() < end and win.state.library[2].episodes_watched != first.episode:
        app.processEvents()
        time.sleep(0.01)
    assert win.state.library[2].episodes_watched == first.episode
    ticked = next(it for it in win.state.week.items if it.mal_id == 2 and it.episode == first.episode)
    assert ticked.done  # the plan knows it was watched elsewhere
    assert "Updated from AniList: 1 show" in win.statusBar().currentMessage()
    assert sync_pending(win) == []  # nothing to send back


def sync_pending(win):
    from rinne import sync
    return sync.pending_changes(win.state.library, win.state.synced["anilist"])


def test_a_tick_can_be_undone(win, app):
    win._on_finished = lambda *a: None
    start = date.fromisoformat(win.state.week.week_start)
    today = (date.today() - start).days
    idx = next(n for n, it in enumerate(win.state.week.items) if it.day == today and it.mal_id == 1)
    before = win.state.library[1].episodes_watched
    win.toggle_item(idx)
    app.processEvents()
    assert win.state.library[1].episodes_watched == before + 1
    assert win.toast.isVisible() and "watched" in win.toast.text.text()
    win.toast.action.click()  # Undo
    app.processEvents()
    assert win.state.library[1].episodes_watched == before
    assert not win.toast.isVisible()
    assert not any(it.done for it in win.state.week.items if it.mal_id == 1 and it.day == today)


def test_offline_chip_and_catching_up_when_back(win, app, monkeypatch):
    import time

    from rinne import net
    state = {"up": False}
    monkeypatch.setattr(net, "online", lambda timeout=3.0: state["up"])
    pulled = []
    monkeypatch.setattr(win, "pull_accounts", lambda: pulled.append(1))

    def check():
        win.check_online()
        end = time.time() + 3
        while time.time() < end and win._online_timer.isActive() is False:
            app.processEvents()
            time.sleep(0.01)
        app.processEvents()

    win._online_timer.stop()
    check()
    assert win.offline and win.offline_btn.isVisible() and "offline" in win.toast.text.text()
    win._online_timer.stop()
    state["up"] = True
    check()
    assert not win.offline and not win.offline_btn.isVisible()
    assert pulled == [1] and win.toast.text.text() == "Back online"


ALLOWED_LATIN = {"Rinne", "MyAnimeList", "AniList", "MAL", "Shikimori", "Discord", "Zodchi", "OVA", "ONA", "Ctrl",
                 "Rich", "Presence", "GitHub", "Full", "HD", "API", "ID", "Client", "Application", "Google",
                 "Thunderbird", "GNOME", "ics", "Linux", "Windows", "TheTVDB", "ani", "zip", "Jikan", "Qt"}


def _latin_words(win, page):
    import re

    from PySide6.QtWidgets import QAbstractButton, QLabel
    titles = {w for a in win.state.library.values() for t in a.all_titles() for w in re.findall(r"[A-Za-z]+", t)}
    found = set()
    for w in page.findChildren(QLabel) + page.findChildren(QAbstractButton):
        if not w.isVisible():
            continue
        text = re.sub(r"<[^>]+>", " ", re.sub(r"(?s)<code>.*?</code>", " ", w.text()))  # paths stay as they are
        text = re.sub(r"[\w.-]+\.(?:net|com|co|io|me|org)\S*", " ", text)  # and so do web addresses
        for word in re.findall(r"[A-Za-z]{2,}", text):
            if not ({word, word.capitalize()} & ALLOWED_LATIN) and word.lower() not in {x.lower() for x in ALLOWED_LATIN} \
                    and word not in titles:
                found.add(f"{word} ({text.strip()[:40]!r})")
    return found


@pytest.mark.parametrize("win", ["ru"], indirect=True)
def test_russian_interface_has_no_leftover_english(win, app):
    """Every visible label and button on the main pages is translated (names and brands aside)."""
    for n in range(4):
        win._go(n)
        app.processEvents()
        assert not _latin_words(win, win.pages[n]), (n, sorted(_latin_words(win, win.pages[n]))[:10])
    win.open_profile(win.state.library[1])
    app.processEvents()
    assert not _latin_words(win, win.profile_page), sorted(_latin_words(win, win.profile_page))[:10]
    for section in ("general", "schedule", "notifications", "accounts", "data"):
        win.open_settings(section)
        app.processEvents()
        assert not _latin_words(win, win.settings_page), (section, sorted(_latin_words(win, win.settings_page))[:10])


def test_sharing_a_show(win, app):
    from PySide6.QtCore import Qt as _Qt
    from PySide6.QtGui import QKeySequence
    from PySide6.QtWidgets import QLabel

    from rinne.gui import share
    a = win.state.library[1]
    a.anilist_id, a.user_score = 154587, 9
    card = share.render_card(a)
    assert (card.width(), card.height()) == (1200, 630)
    sites = dict(share.links(a))
    assert sites == {"MyAnimeList": "https://myanimelist.net/anime/1", "AniList": "https://anilist.co/anime/154587",
                     "Shikimori": "https://shikimori.io/animes/1"}
    assert share.share_text(a) == "Frieren — Watching · episode 3 of 28 · ★ 9/10\nhttps://myanimelist.net/anime/1"

    share.copy_card(win, a)
    assert not QApplication.clipboard().pixmap().isNull()
    menu = share.share_menu(win, a)
    menu.actions()[-1].trigger()  # Copy title
    assert QApplication.clipboard().text() == "Frieren"

    # Ctrl C on a selected poster in the Library copies its title.
    win._go(2)
    app.processEvents()
    view = win.lib_page.view
    row = next(r for r in range(win.lib_page.proxy.rowCount())
               if win.lib_page.proxy.index(r, 0).data(_Qt.DisplayRole) == "Dandadan")
    view.setCurrentIndex(win.lib_page.proxy.index(row, 0))
    view.setFocus()
    QApplication.clipboard().clear()
    from PySide6.QtTest import QTest
    QTest.keySequence(view, QKeySequence.Copy)
    assert QApplication.clipboard().text() == "Dandadan"

    # The profile's title can be selected and copied by hand.
    win.open_profile(a)
    app.processEvents()
    titles = [w for w in win.profile_page.findChildren(QLabel) if w.text() == "Frieren"]
    assert titles and titles[0].textInteractionFlags() & _Qt.TextSelectableByMouse


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="desktop icon folders are a Linux thing")
def test_stale_installed_icons_are_refreshed(win, tmp_path, monkeypatch):
    """Icons install.sh copied into the desktop's icon folder are replaced when the app's icon changes;
    sizes that were never installed aren't created."""
    from rinne.gui.common import asset
    base = tmp_path / "data" / "icons" / "hicolor"
    old = base / "256x256" / "apps" / "rinne.png"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old icon")
    monkeypatch.setattr("rinne.gui.desktop.QProcess.startDetached", lambda *a: True)
    win.refresh_installed_icons()
    assert old.read_bytes() == open(asset("icon-256.png"), "rb").read()
    assert not (base / "48x48" / "apps" / "rinne.png").exists()


def test_week_card(win, app):
    from datetime import timedelta

    from rinne.gui import share
    from rinne.models import ScheduleItem
    start = date.fromisoformat(win.state.week.week_start)
    win.state.week.items = [ScheduleItem(d, m, 1, done=(d < 2 or (d == 2 and m == 1))) for d in range(7) for m in (1, 2)]
    w = share.week_summary(win.state, start + timedelta(days=3))
    assert w["days"] == ["done", "done", "open", "today", "upcoming", "upcoming", "upcoming"]
    assert (w["episodes"], w["complete"], w["planned"]) == (5, 2, 7)
    assert {a.mal_id for a in w["shows"]} == {1, 2}
    card = share.render_week_card(win.state, start + timedelta(days=3))
    assert (card.width(), card.height()) == (1200, 630)


def test_build_my_watching_list_previews_then_applies(win, app, monkeypatch):
    from rinne.gui import lineup_dialog
    shown = {}

    def run(dlg):
        shown["ok"] = dlg.ok.text()
        dlg.size.setValue(2)  # 3 watching → 2: the lowest-ranked one moves to On Hold
        app.processEvents()
        shown["hold"] = [a.title for a in dlg.result.hold]
        dlg.accept()
        return True
    monkeypatch.setattr(lineup_dialog.LineupDialog, "exec", run)
    win.build_lineup()
    app.processEvents()
    lib = win.state.library
    watching = [a for a in lib.values() if a.status == "watching"]
    assert len(watching) == 2 and shown["hold"] == ["Ao no Hako"]  # unstarted, so it goes first
    assert all(lib[i].status == "on_hold" for i, a in lib.items() if a.title in shown["hold"])
    assert win.state.settings.lineup_size == 2
    assert all(it.mal_id in {a.mal_id for a in watching} for it in win.state.week.items)


def test_expired_sign_in_is_shown_and_reconnecting_sends_what_changed(win, app, monkeypatch):
    """Oct 14: MAL's sign-in expired, Rinne dropped it with one easy-to-miss notification, and a
    reconnect would have reset the baseline, so the ticks made meanwhile were never sent."""
    from rinne import mal, sync
    s = win.state.settings
    s.mal_token, s.mal_user = {"access_token": "x", "refresh_token": "y", "expires_at": 9e12}, "Zodchi"
    win.state.synced["mal"] = sync.baseline(win.state.library)

    def rejected(*a, **k):
        raise mal.SignInRejected("expired")
    monkeypatch.setattr(mal, "fetch_mal_list", rejected)
    win.pull_account("mal", quiet=True)
    for _i in range(50):
        app.processEvents()
        if not s.mal_token:
            break
        QThread.msleep(20)
    assert not s.mal_token and s.expired_accounts == {"mal": "Zodchi"}
    assert win.toast.isVisible() and "MyAnimeList" in win.toast.text.text()

    win.state.library[1].episodes_watched += 1  # watched while disconnected
    win._keep_or_reset_baseline("mal", "zodchi")  # same account comes back
    assert [a.mal_id for a in sync.pending_changes(win.state.library, win.state.synced["mal"])] == [1]
    assert s.expired_accounts == {}

    s.expired_accounts = {"mal": "Zodchi"}
    win._keep_or_reset_baseline("mal", "someone_else")  # a different account starts fresh
    assert sync.pending_changes(win.state.library, win.state.synced["mal"]) == []

    win.state.library[1].episodes_watched += 1  # expired under 1.1.4: no record of whose it was
    win._keep_or_reset_baseline("mal", "zodchi")
    assert [a.mal_id for a in sync.pending_changes(win.state.library, win.state.synced["mal"])] == [1]
    win.disconnect_account("mal")  # Disconnect forgets the baseline: connecting again starts fresh
    win._keep_or_reset_baseline("mal", "zodchi")
    assert sync.pending_changes(win.state.library, win.state.synced["mal"]) == []


def test_overtime_section_saves_last_weeks_days(win, app):
    from datetime import datetime, timedelta as td

    from rinne import scheduler
    from rinne.models import ScheduleItem, WeekPlan
    st = win.state
    start = date.fromisoformat(st.week.week_start) - td(days=7)
    watched = st.library[2].episodes_watched
    # Last week: Monday left one episode of Dandadan unwatched; Sunday was completed.
    st.overtime = WeekPlan(start.isoformat(), [ScheduleItem(1, 2, watched + 1)], calendar=True)
    st.overtime_until = (datetime.now() + td(hours=3)).isoformat(timespec="minutes")
    st.day_log[start.isoformat()] = "done"
    win._go(0)
    win.refresh()
    app.processEvents()
    assert win.week_page.overtime is not None and "left" in win.week_page.overtime_left.text()
    win.toggle_overtime(0)
    app.processEvents()
    assert st.day_log[(start + td(days=1)).isoformat()] == "saved"
    assert st.overtime is None and win.week_page.overtime is None
    assert "saved" in win.toast.text.text()
    assert scheduler.overtime_days(st) == []


def test_a_second_launch_shows_the_running_window_instead(win, app):
    """Two copies (one hidden in the tray) saved over each other's ticks."""
    from rinne.gui import instance
    shown = []
    server = instance.claim(lambda: shown.append(True))
    assert server is not None
    assert instance.claim(lambda: None) is None  # the second launch steps aside…
    for _i in range(50):
        app.processEvents()
        if shown:
            break
        QThread.msleep(10)
    assert shown  # …and the first one comes forward
    server.close()


def test_copies_of_overtime_episodes_are_dropped_on_startup(app, tmp_path, monkeypatch):
    """Experimental builds v1.1.5.3–5 planned overtime's episodes into the new week too; a restart
    during overtime drops those copies and fills the room, leaving today's other episodes alone."""
    from datetime import datetime, timedelta as td

    from rinne import scheduler
    from rinne.gui import window
    from rinne.models import ScheduleItem, WeekPlan
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(urllib.error.URLError("x")))
    from rinne import __version__
    st = State(library={1: show(1, "Frieren", episodes_watched=3, episodes_total=28),
                        2: show(2, "Dandadan", episodes_watched=0, episodes_total=12)},
               settings=Settings(check_updates=False, discord_enabled=False, sync_anilist=False,
                                 daily_episodes=[2] * 7, last_seen_version=__version__))
    st.onboarded = True
    today = date.today()
    first = scheduler.week_start_of(today)
    d = (today - first).days
    st.week = WeekPlan(first.isoformat(), [ScheduleItem(d, 1, 4), ScheduleItem(d, 2, 1)], calendar=True)
    st.overtime = WeekPlan((first - td(days=7)).isoformat(), [ScheduleItem(1, 1, 4)], calendar=True)
    st.overtime_until = (datetime.now() + td(hours=2)).isoformat(timespec="minutes")
    save_state(st)
    w = window.MainWindow()
    try:
        todays = {(i.mal_id, i.episode) for i in w.state.week.items if i.day == d}
        assert (1, 4) not in todays  # the copy is gone (it's overtime's)…
        assert (2, 1) in todays  # …today's own episode stays put…
        assert len(todays) == 2  # …and the room is filled again
    finally:
        w._quitting = True
        w.close()


def test_halloween_ends_at_midnight_with_rinne_running(win, app, monkeypatch):
    from datetime import date as real_date

    from rinne.gui import theme
    win.state.settings.theme = "halloween"  # (set directly: set_theme refuses it outside October)
    win._restyle()
    win.state.settings.theme_before_season = "light"
    win.state.settings.seasonal_theme_shown = "2026-halloween"

    class November(real_date):
        @classmethod
        def today(cls):
            return real_date(2026, 11, 1)
    monkeypatch.setattr("datetime.date", November)
    win._check_rollover()
    app.processEvents()
    assert win.state.settings.theme == "light" and theme.current == "light"
    assert "Light" in win.toast.text.text()


def test_halloween_cant_be_picked_outside_october(win, app, monkeypatch):
    from datetime import date as real_date

    from rinne.gui import theme

    class November(real_date):
        @classmethod
        def today(cls):
            return real_date(2026, 11, 3)
    win.state.settings.theme = "midnight"  # (in October the window may have started on Halloween)
    win._restyle()
    monkeypatch.setattr("datetime.date", November)
    win.set_theme("halloween")  # e.g. a theme card left on screen past midnight
    assert theme.current == "midnight" and win.state.settings.theme == "midnight"
    win.open_settings("appearance")
    app.processEvents()
    from PySide6.QtWidgets import QLabel
    names = {lbl.text() for card in win.settings_page.findChildren(QWidget)
             if card.objectName() == "themeCard" and card.isVisible()
             for lbl in card.findChildren(QLabel)}
    assert "Midnight" in names and "Halloween" not in names


def test_removing_a_show_takes_it_off_your_list_and_your_accounts(win, app, monkeypatch):
    from rinne import sync
    st = win.state
    st.settings.anilist_token, st.settings.sync_anilist = "token", True
    st.synced["anilist"] = sync.baseline(st.library)
    mushishi = st.library[4]
    asked = []
    monkeypatch.setattr(type(win), "_confirm_remove", lambda self, a, reasons, accounts: asked.append(accounts) or True)
    monkeypatch.setattr(win, "schedule_sync", lambda: None)
    assert win.remove_show(mushishi, ["Not the kind of show you've been watching"])
    assert asked == [["AniList"]] and 4 not in st.library
    assert st.removals == {"anilist": [{"mal_id": 4, "anilist_id": 4, "title": "Mushishi"}]}
    # A background pull before the removal is sent doesn't bring it back.
    from rinne import anilist
    monkeypatch.setattr(anilist, "fetch_user_list", lambda *a, **k: ([show(4, "Mushishi", status="plan_to_watch")], []))
    win.pull_account("anilist", quiet=True)
    for _i in range(100):
        app.processEvents()
        QThread.msleep(10)
    assert 4 not in st.library
    # The sync sends it, and once AniList confirms, it's done.
    deleted = []
    monkeypatch.setattr(sync, "anilist_delete", lambda token, aid: deleted.append(aid))
    monkeypatch.setattr(sync, "anilist_push", lambda token, a: None)
    win.sync_now()
    for _i in range(100):
        app.processEvents()
        if not st.removals:
            break
        QThread.msleep(10)
    assert deleted == [4] and st.removals == {} and 4 not in st.synced["anilist"]


def test_up_next_shows_your_list_in_priority_levels_and_recommendations(win, app):
    from PySide6.QtWidgets import QLabel

    from rinne.recommender import Suggestion
    win.discoveries = [Suggestion(show(77, "Recommended show", status="plan_to_watch"), 10.0,
                                  reasons=[(10.0, "Recommended by fans of Frieren")])]
    win._go(1)
    win.refresh()
    app.processEvents()
    texts = {lbl.text() for lbl in win.next_page.findChildren(QLabel)}
    assert "Recommended for you" in texts and "Recommended show" in texts and "Watch next" in texts
    buttons = {b.text(): b for b in win.next_page.findChildren(QPushButton)}
    buttons["Add to Plan to Watch"].click()
    app.processEvents()
    assert win.state.library[77].status == "plan_to_watch" and win.discoveries == []


def test_spoiler_tags_are_blurred_until_clicked(win, app):
    from PySide6.QtWidgets import QGraphicsBlurEffect
    from rinne.gui.profile import tag_chip
    safe = tag_chip("Badminton", 91, "Theme", blurred=False)
    hidden = tag_chip("Unrequited Love", 70, "Theme", blurred=True)
    assert safe.graphicsEffect() is None and isinstance(hidden.graphicsEffect(), QGraphicsBlurEffect)
    hidden.mousePressEvent(None)
    assert hidden.graphicsEffect() is None and "70%" in hidden.toolTip()


def test_days_of_two_or_more_episodes_number_their_slots(win, app):
    """Slots are numbered on a day of 2+ episodes, and a slot with nothing planned shows as open."""
    from PySide6.QtWidgets import QFrame, QLabel
    from rinne import scheduler
    st = win.state
    st.settings.daily_episodes = [3] * 7
    scheduler.replan(st, rebuild_today=True)
    today = (date.today() - date.fromisoformat(st.week.week_start)).days
    for it in [i for i in st.week.items if i.day == today][1:]:
        st.week.items.remove(it)  # only one episode planned today, of three
    win.week_page.refresh()
    app.processEvents()
    texts = [w.text() for w in win.week_page.findChildren(QLabel)]
    assert "Slot 1" in texts and "Slot 3" in texts
    assert len([f for f in win.week_page.findChildren(QFrame) if f.objectName() == "openSlot"]) >= 2


def test_layouts_switch_and_tick(win, app):
    """Experimental layouts: each has its own navigation and Your Week, and ticks like Classic."""
    from rinne.gui.layouts import LAYOUTS
    for key, _name in LAYOUTS:
        win.set_layout(key)
        app.processEvents()
        assert win.state.settings.ui_layout == key
        assert win.week_host.currentWidget() is win.week_host.views[key]
        assert win.sidebar.isVisibleTo(win) == (key == "classic")
        assert win.topbar.isVisibleTo(win) == (key == "gallery")
    win.next_layout()
    assert win.state.settings.ui_layout == "gallery"  # wraps round
    nxt = win.next_up()
    if nxt:
        from rinne.gui.layouts import PosterTile
        page = win.week_host.views["gallery"]
        tile = next(t for t in page.findChildren(PosterTile) if not t.isHidden() and not t.it.done)
        tile.win.toggle_item(tile.idx)
        assert win.next_up() != nxt
    win.set_layout("classic")


def test_home_feed_shows_airing_news_and_next_season(win, app):
    """Gallery (the home page) lists what airs for you this week, news from your list, and next
    season's anime from AniList."""
    from datetime import datetime, timedelta
    from rinne.gui import home_feed
    from rinne.models import NOT_YET_AIRED
    from PySide6.QtWidgets import QLabel
    st = win.state
    soon = (datetime.now() + timedelta(hours=5)).replace(microsecond=0)
    frieren = st.library[1]
    frieren.next_airing, frieren.next_episode = soon.isoformat(timespec="minutes"), frieren.episodes_total
    later = show(77, "Big Sequel", status="plan_to_watch", airing_status=NOT_YET_AIRED,
                 aired_from=(date.today() + timedelta(days=10)).isoformat())
    st.library[77] = later
    win.season_preview = ("WINTER", 2027, [show(88, "Next Big Thing", status="plan_to_watch")])
    assert Settings().ui_layout == "gallery"  # the default
    win.set_layout("gallery")
    app.processEvents()
    texts = " | ".join(l.text() for l in win.week_host.views["gallery"].findChildren(QLabel) if not l.isHidden())
    assert "Airing for you" in texts and ("in 4 hours" in texts or "in 5 hours" in texts)
    assert "The finale of <b>Frieren</b>" in texts
    assert "premieres in 10 days" in texts
    assert "Coming next season" in texts and "Winter 2027" in texts
    assert home_feed.until(datetime(2026, 1, 1, 12), datetime(2026, 1, 1, 11, 30)) == "in 30 min"


def test_welcome_back_once_a_day(win, app):
    from datetime import datetime
    from rinne.gui import welcome_back
    from PySide6.QtWidgets import QLabel
    assert welcome_back.greeting(datetime(2026, 1, 1, 9), "Zodchi") == "Good morning, Zodchi"
    assert welcome_back.greeting(datetime(2026, 1, 1, 20)) == "Good evening"
    win.state.settings.welcome_back = True
    w = welcome_back.show_if_due(win)
    assert w is not None
    texts = " ".join(l.text() for l in w.findChildren(QLabel))
    assert "planned today" in texts or "watched everything" in texts or "Nothing planned" in texts
    w.close_it()
    assert welcome_back.show_if_due(win) is None  # once a day
    win.state.settings.last_welcome = ""
    win.state.settings.welcome_back = False
    assert welcome_back.show_if_due(win) is None  # turned off


def test_gallery_shows_overtime_and_ticks_it(win, app):
    from datetime import datetime, timedelta
    from rinne.gui.layouts import PosterTile
    from rinne.models import ScheduleItem, WeekPlan
    st = win.state
    last = date.fromisoformat(st.week.week_start) - timedelta(days=7)
    st.overtime = WeekPlan(last.isoformat(), [ScheduleItem(2, 1, 1), ScheduleItem(2, 2, 1, done=True)], calendar=True)
    st.overtime_until = (datetime.now() + timedelta(hours=3)).isoformat(timespec="minutes")
    win.set_layout("gallery")
    app.processEvents()
    page = win.week_host.views["gallery"]
    tiles = [t for t in page.findChildren(PosterTile) if not t.isHidden() and t.toggle == win.toggle_overtime]
    assert len(tiles) == 2
    tile = next(t for t in tiles if not t.it.done)
    tile.toggle(tile.idx)
    assert st.day_log.get((last + timedelta(days=2)).isoformat()) == "saved"


def test_up_next_in_gallery(win, app):
    from PySide6.QtWidgets import QLabel
    win.discoveries = []
    win.set_layout("gallery")
    win._nav_to(1)
    win.next_page.refresh()
    app.processEvents()
    texts = [l.text() for l in win.next_page.findChildren(QLabel) if not l.isHidden()]
    assert "When a show finishes" in texts and "Your Plan to Watch, in order" in texts
    win.open_profile(win.state.library[1])
    assert not any(b.isChecked() for b in win.top_buttons)  # no tab lit on a show's page
