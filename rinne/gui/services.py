"""Window features that talk to the outside world: update check, new seasons, account sync, imports."""

from __future__ import annotations

import copy
from datetime import date

from PySide6.QtCore import QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog, QInputDialog, QMessageBox

from .. import HOMEPAGE_URL, anilist, announcements, mal, models, net, scheduler, shikimori, sync, updates
from .profile import pick_title
from ..i18n import _, _n
from ..logs import log
from ..models import WATCHING, Anime


SERVICE_NAMES = {"mal": "MyAnimeList", "anilist": "AniList", "shikimori": "Shikimori"}


class ServicesMixin:
    """Mixed into MainWindow; uses its state, _run, save, refresh and notify."""

    # ------------------------------------------------------------------ updates

    def check_for_updates(self, manual: bool = False, on_result=None) -> None:
        """Ask GitHub for a newer release (daily on startup, or from the About page)."""
        s = self.state.settings

        def done(rel) -> None:
            s.last_update_check = date.today().isoformat()
            self.save()
            manager = updates.managed_by()
            self.update_info = None if manager else rel  # packaged copies update through their manager
            if rel:
                log.info("Update available: %s", rel["version"])
                self.statusBar().showMessage(_("Rinne {version} is available").format(version=rel['version'])
                                             + (_(": update it with {manager}").format(manager=manager) if manager else ""), 10000)
            self._show_update_chip()
            if rel and not manager and s.update_alerted != rel["version"]:
                s.update_alerted = rel["version"]  # one popup and one notification per release
                self.save()
                if s.notify_updates:
                    self.notify(_("Rinne {version} is available").format(version=rel['version']), _("Open Rinne to see what's new."))
                if not manual:
                    from .dialogs import UpdateDialog
                    UpdateDialog(rel, self.install_update, self,
                                 in_place=bool(updates.pick_asset(rel, updates.install_kind()))).exec()
            if on_result:
                on_result(rel, None)

        def failed(msg: str) -> None:
            log.info("Update check failed: %s", msg)
            if on_result:
                on_result(None, msg)

        self._run(updates.check, (), done, with_progress=False, exclusive=False, on_error=failed)

    def _auto_update_check(self) -> None:
        s = self.state.settings
        if updates.managed_by():
            return  # Flatpak or the distro package manager handles updates
        if s.check_updates and s.last_update_check != date.today().isoformat():
            self.check_for_updates()

    def _show_update_chip(self) -> None:
        info = getattr(self, "update_info", None)
        if hasattr(self, "update_btn"):
            self.update_btn.setVisible(bool(info))
            if info:
                self.update_btn.setText(_("⬆  Update to {version}").format(version=info['version']))
                self.update_btn.setToolTip(_("Open the download page"))
            self._sync_chips()

    def open_update_page(self) -> None:
        info = getattr(self, "update_info", None)
        QDesktopServices.openUrl(QUrl(info["url"] if info else HOMEPAGE_URL))

    def install_update(self) -> None:
        """Download the new version, check it, put it in place and restart into it. Copies that
        can't update themselves (source installs) open the release page instead."""
        rel = getattr(self, "update_info", None)
        kind = updates.install_kind()
        asset = updates.pick_asset(rel, kind) if rel else None
        if not asset:
            self.open_update_page()
            return

        def done(path) -> None:
            if kind == "windows-installer":
                ok = QMessageBox.question(self, _("Update ready"), _("Rinne {version} is downloaded. Install it now? "
                                          "Rinne closes and opens again when it's done.").format(version=rel["version"]))
            else:
                ok = QMessageBox.question(self, _("Update ready"), _("Rinne {version} is installed. Restart now to "
                                          "use it?").format(version=rel["version"]))
            if kind != "windows-installer" or ok == QMessageBox.Yes:
                try:
                    command = updates.apply_update(kind, path)
                except OSError as e:
                    log.warning("Update failed: %s", e)
                    QMessageBox.warning(self, _("Update failed"), str(e))
                    return
                log.info("Updated to %s (%s)", rel["version"], kind)
                if ok == QMessageBox.Yes:
                    updates.launch(command)
                    self.quit_app()

        def failed(msg: str) -> None:
            log.warning("Update download failed: %s", msg)
            QMessageBox.warning(self, _("Update failed"),
                                _("The update couldn't be downloaded: {error}").format(error=msg))

        self.statusBar().showMessage(_("Downloading Rinne {version}…").format(version=rel["version"]))
        self._run(updates.download, (asset,), done, cancellable=True, on_error=failed)

    # ------------------------------------------------------------------ new seasons

    def check_announcements(self) -> None:
        """Daily: announced/airing sequels of your shows that aren't on your list."""
        def done(results: list) -> None:
            self.announcements = results
            s = self.state.settings
            for r in announcements.premiered(results, self.state.announced):
                title = pick_title(r["node"].get("title"), r["node"].get("idMal"))
                if s.auto_add_sequels:
                    self.add_sequel(r["mal_id"], start=False, quiet=True)
                if s.notify_premieres and self.state.announced.get(r["mal_id"]):  # skip first sighting
                    self.notify(_("New season out now"),
                                _("{title} (after {name}) has started airing.").format(title=title, name=r['after'].name)
                                + (_(" Added to Plan to Watch.") if s.auto_add_sequels else ""))
            self.state.announced = {r["mal_id"]: r["node"]["status"] for r in results}
            self.save()
            if self.stack.currentWidget() is self.next_page:
                self.next_page.refresh()

        self._run(announcements.check, (self.state.library,), done, with_progress=False,
                  exclusive=False, on_error=lambda msg: log.info("Announcement check failed: %s", msg))

    def find_recommendations(self, force: bool = False) -> None:
        """Ask AniList what fans of your favourite shows recommend (in the background); Up Next
        shows them under "Recommended for you"."""
        if getattr(self, "_finding_recs", False) or (self.discoveries is not None and not force):
            return
        self._finding_recs = True
        from .. import organizer

        def done(found) -> None:
            self._finding_recs = False
            self.discoveries = found
            if self.stack.currentWidget() is self.next_page:
                self.next_page.refresh()
            else:
                self.refresh_pages()

        def failed(msg: str) -> None:
            self._finding_recs = False
            self.discoveries = []
            log.info("Recommendations: %s", msg)

        self._run(organizer.discover, (self.state, anilist.recommendations), done,
                  with_progress=False, exclusive=False, on_error=failed)

    def add_recommended(self, anime) -> None:
        """Put a recommended show on your Plan to Watch list (and on your accounts at the next sync)."""
        if anime.mal_id not in self.state.library:
            anime.status = "plan_to_watch"
            self.state.library[anime.mal_id] = anime
        self.discoveries = [s for s in (self.discoveries or []) if s.anime.mal_id != anime.mal_id]
        self.save()
        self.refresh()
        self.toast.show_message(_("Added {name} to Plan to Watch").format(name=anime.name), ms=4000)

    def dismiss_recommendation(self, anime) -> None:
        self.state.settings.dismissed_recs.append(anime.mal_id)
        self.discoveries = [s for s in (self.discoveries or []) if s.anime.mal_id != anime.mal_id]
        self.save()
        self.next_page.refresh()

    def add_sequel(self, mal_id: int, start: bool = False, quiet: bool = False) -> None:
        """Add an announced/airing sequel to the library (Plan to Watch, or start watching)."""
        if mal_id in self.state.library:
            if start:
                self.start_show(self.state.library[mal_id])
            return

        def done(anime) -> None:
            if anime is None:
                return
            anime.status, anime.added_by_app = "plan_to_watch", True
            self.state.library[anime.mal_id] = anime
            self.announcements = [r for r in getattr(self, "announcements", []) if r["mal_id"] != mal_id]
            if start:
                self.start_show(anime)
            else:
                self.save()
                self.refresh()
            if not quiet:
                self.statusBar().showMessage(_("Added {name} to Plan to Watch").format(name=anime.name), 6000)

        self._run(anilist.lookup, (mal_id,), done, with_progress=False, exclusive=False,
                  on_error=lambda msg: QMessageBox.warning(self, _("Couldn't add the season"), msg))

    # ------------------------------------------------------------------ account sync

    def _sync_targets(self) -> tuple[dict | None, str | None, dict | None]:
        s = self.state.settings
        mal_tokens = s.mal_token if (s.mal_token and s.sync_mal) else None
        al_token = s.anilist_token if (s.anilist_token and s.sync_anilist) else None
        shiki = None
        if s.shikimori_token and s.sync_shikimori:
            from .. import SHIKIMORI_CLIENT_ID, SHIKIMORI_CLIENT_SECRET
            shiki = {"client_id": SHIKIMORI_CLIENT_ID, "client_secret": SHIKIMORI_CLIENT_SECRET,
                     "tokens": s.shikimori_token, "user_id": s.shikimori_user_id}
        return mal_tokens, al_token, shiki

    def schedule_sync(self) -> None:
        if not hasattr(self, "_sync_timer"):
            self._sync_timer = QTimer(self, singleShot=True, interval=4000, timeout=self.sync_now)
        if any(self._sync_targets()):
            self._sync_timer.start()

    def sync_now(self, on_result=None) -> None:
        """Push status / episodes / score changes to the connected accounts."""
        mal_tokens, al_token, shiki = self._sync_targets()
        if not (mal_tokens or al_token or shiki) or getattr(self, "_syncing", False):
            return
        lib, synced = self.state.library, self.state.synced
        active = {"mal": mal_tokens, "anilist": al_token, "shikimori": shiki}
        changes = {a.mal_id: a for svc, on in active.items() if on
                   for a in sync.pending_changes(lib, synced.get(svc, {}))}
        # A show added back before its removal was sent stays on the account: drop the removal.
        self.state.removals = {svc: kept for svc, r in self.state.removals.items()
                               if (kept := [x for x in r if x["mal_id"] not in lib])}
        removals = {svc: list(r) for svc, r in self.state.removals.items() if active.get(svc)}
        if not changes and not removals:
            if on_result:
                on_result(_("Everything is already in sync."))
            return
        batch = [copy.copy(a) for a in changes.values()]
        self._syncing = True

        def done(res: dict) -> None:
            self._syncing = False
            s = self.state.settings
            for svc in ("mal", "anilist", "shikimori"):
                done_ids = set(res[svc])
                if done_ids:
                    target = self.state.synced.setdefault(svc, {})
                    for a in batch:
                        if a.mal_id in done_ids:
                            target[a.mal_id] = sync.snapshot(a)
            for svc, ids in res.get("removed", {}).items():
                gone = set(ids)
                self.state.removals[svc] = [r for r in self.state.removals.get(svc, []) if r["mal_id"] not in gone]
                for mal_id in gone:
                    self.state.synced.get(svc, {}).pop(mal_id, None)
            self.state.removals = {k: v for k, v in self.state.removals.items() if v}
            if res["mal_tokens"]:
                s.mal_token = res["mal_tokens"]
            if res.get("shikimori_tokens"):
                s.shikimori_token = res["shikimori_tokens"]
            for svc in res["expired"]:
                self._account_expired(svc)
            for err in res["errors"][:5]:
                log.warning("Sync: %s", err)
            self.save()
            msg = _n("Synced {n} change", "Synced {n} changes", len(batch) + sum(len(r) for r in removals.values())) + \
                (" · " + _("{n} failed (see log)").format(n=len(res["errors"])) if res["errors"] else "")
            self.statusBar().showMessage(msg, 6000)
            if on_result:
                on_result(msg)
            if self.stack.currentWidget() is self.settings_page:
                self.settings_page.refresh()

        def failed(msg: str) -> None:
            self._syncing = False
            if on_result:
                on_result(_("Sync failed: {msg}").format(msg=msg))

        self._run(sync.push_all, (batch, self.state.settings.mal_api_client_id(), mal_tokens, al_token, shiki,
                                  removals),
                  done, with_progress=False, exclusive=False, on_error=failed)

    def connect_mal(self, on_result=None) -> None:
        s = self.state.settings

        def job(client_id):
            tokens = sync.mal_authorize(client_id)
            return tokens, sync.mal_username(tokens)

        def done(result) -> None:
            tokens, name = result
            s.mal_token, s.mal_user, s.sync_mal = tokens, name, True
            self._keep_or_reset_baseline("mal", name)
            self.save()
            self.statusBar().showMessage(_("Connected to MyAnimeList as {name}").format(name=name), 6000)
            if on_result:
                on_result(None)
            self.pull_account("mal")

        def failed(msg: str) -> None:
            if on_result:
                on_result(msg)

        self.statusBar().showMessage(_("Waiting for you to approve Rinne on MyAnimeList (in your browser)…"))
        self._run(job, (s.mal_api_client_id(),), done, with_progress=False, exclusive=False, on_error=failed)

    def connect_anilist(self, on_result=None) -> None:
        s = self.state.settings
        try:
            sync.anilist_open_signin()
        except sync.SyncError as e:
            QMessageBox.information(self, _("AniList"), str(e))
            return
        token, ok = QInputDialog.getText(
            self, _("Connect AniList"), _("Approve Rinne in your browser, then paste the code AniList shows here:"))
        if not ok or not token.strip():
            return
        token = token.strip()

        def done(name: str) -> None:
            s.anilist_token, s.anilist_user, s.sync_anilist = token, name, True
            if not s.anilist_username:
                s.anilist_username = name
            self._keep_or_reset_baseline("anilist", name)
            self.save()
            self.statusBar().showMessage(_("Connected to AniList as {name}").format(name=name), 6000)
            if on_result:
                on_result(None)
            self.pull_account("anilist")

        self._run(sync.anilist_viewer, (token,), done, with_progress=False, exclusive=False,
                  on_error=lambda msg: (on_result or (lambda m: QMessageBox.warning(self, _("AniList"), m)))(msg))

    def check_online(self) -> None:
        """Notice going offline (and coming back): every 2 minutes while offline, else every 15."""
        def done(ok: bool) -> None:
            was_offline, self.offline = self.offline, not ok
            if hasattr(self, "offline_btn"):
                self.offline_btn.setVisible(self.offline)
                self._sync_chips()
            if self.offline and not was_offline:
                log.info("Offline")
                self.toast.show_message(_("You're offline. Rinne shows your saved data and catches up "
                                        "when you're back online."), ms=8000)
            elif was_offline and ok:
                log.info("Back online")
                self.toast.show_message(_("Back online"), ms=3000)
                self.pull_accounts()
                self.schedule_sync()
                if any(a.needs_enrichment for a in self.state.library.values()):
                    self.run_enrich()
            self._online_timer.start((2 if self.offline else 15) * 60 * 1000)

        self._run(net.online, (), done, with_progress=False, exclusive=False, on_error=lambda _m: done(False))

    def pull_accounts(self) -> None:
        """Quietly bring in changes made on MyAnimeList / AniList / Shikimori (on startup and every few hours),
        so watching or editing there shows up here too."""
        s = self.state.settings
        if s.mal_token:
            self.pull_account("mal", quiet=True)
        if s.anilist_token:
            self.pull_account("anilist", quiet=True)
        if s.shikimori_token:
            self.pull_account("shikimori", quiet=True)

    def pull_account(self, service: str, quiet: bool = False) -> None:
        """Bring in the list of a connected account (private entries too). `quiet`: in the
        background, saying something only if anything changed."""
        s = self.state.settings
        name = SERVICE_NAMES[service]

        def job(progress=None):
            try:
                return fetch(progress)
            except (sync.AuthExpired, mal.SignInRejected):
                return "expired", None

        def fetch(progress):
            if service == "mal":
                tokens = sync.mal_valid_token(s.mal_api_client_id(), s.mal_token)
                return tokens, mal.fetch_mal_list("@me", s.mal_api_client_id(), progress,
                                                  token=tokens["access_token"])
            if service == "shikimori":
                from .. import SHIKIMORI_CLIENT_ID, SHIKIMORI_CLIENT_SECRET
                tokens = sync.shikimori_valid_token(SHIKIMORI_CLIENT_ID, SHIKIMORI_CLIENT_SECRET, s.shikimori_token)
                return tokens, shikimori.fetch_user_list(s.shikimori_user, progress, token=tokens["access_token"])
            return None, anilist.fetch_user_list(s.anilist_user, progress, token=s.anilist_token)[0]

        def done(result) -> None:
            tokens, entries = result
            if tokens == "expired":
                self._account_expired(service)
                return
            if tokens and service == "shikimori":
                s.shikimori_token = tokens
            elif tokens:
                s.mal_token = tokens
            lib = self.state.library
            before = {k: sync.snapshot(a) for k, a in lib.items()}
            previous = self.state.synced.get(service, {})
            removing = {r["mal_id"] for r in self.state.removals.get(service, [])}
            entries = [a for a in entries if a.mal_id not in removing]  # still to be taken off there
            fresh = sync.changed_on_account(entries, previous)
            fresh_ids = {a.mal_id for a in fresh}
            for a in entries:  # untouched there: keep Rinne's values, but take a Russian title along
                if a.mal_id not in fresh_ids and a.title_ru and a.mal_id in lib:
                    lib[a.mal_id].title_ru = a.title_ru
            if quiet:
                added, _updated = mal.merge_import(lib, fresh)
                if added:
                    self.run_enrich()
            else:
                self._finish_import(fresh)
            # What the account holds is now the starting point for sync: the import isn't sent
            # back, but anything newer in Rinne still is.
            self.state.synced[service] = sync.after_pull(lib, entries, previous)
            changed = sum(1 for k, a in lib.items() if before.get(k) != sync.snapshot(a))
            if changed:
                scheduler.replan(self.state)  # ticks episodes watched elsewhere; today stays put
                if quiet:
                    self.statusBar().showMessage(
                        _n("Updated from {name}: {n} show", "Updated from {name}: {n} shows", changed, name=name),
                        8000)
            self.save()
            self.refresh()

        def failed(msg: str) -> None:
            log.info("Pulling from %s failed: %s", name, msg)
            if not quiet:
                QMessageBox.warning(self, name, msg)

        if quiet:
            self._run(job, (), done, with_progress=False, exclusive=False, on_error=failed)
        else:
            self._run(job, (), done, on_error=failed)

    def disconnect_account(self, service: str) -> None:
        self._forget_account(service)
        self.state.synced.pop(service, None)
        self.save()

    def _account_expired(self, service: str) -> None:
        """The sign-in stopped working: drop it, remember whose it was, and say so where it's seen."""
        s = self.state.settings
        user = {"mal": s.mal_user, "anilist": s.anilist_user, "shikimori": s.shikimori_user}[service]
        s.expired_accounts[service] = user
        self._forget_account(service)
        self.save()
        name = SERVICE_NAMES[service]
        self.notify(_("Reconnect {name}").format(name=name), _("Rinne's sign-in to {name} expired. Connect again in Settings → Accounts to keep syncing.").format(name=name))
        self.remind_expired()

    def remind_expired(self) -> None:
        """An in-app message while a sign-in is expired (on startup, and when it happens)."""
        expired = self.state.settings.expired_accounts
        if not expired:
            return
        name = SERVICE_NAMES[next(iter(expired))]
        self.toast.show_message(
            _("Your {name} sign-in expired, so it isn't being updated. Nothing is lost: reconnect and "
              "Rinne sends what changed.").format(name=name),
            _("Reconnect"), lambda: self.open_settings("accounts"), ms=15000)

    def _keep_or_reset_baseline(self, service: str, name: str) -> None:
        """Connecting: start from the current list, unless it's the same account coming back after an
        expired sign-in. Then keep what it last received, so changes made meanwhile are sent.
        (Disconnect deletes the baseline, so one left without a sign-in means it expired; versions
        before 1.1.5 didn't record whose account it was.)"""
        s = self.state.settings
        prev = s.expired_accounts.pop(service, None)
        same = not prev or prev.lower() == name.lower()
        if not (same and self.state.synced.get(service)):
            self.state.synced[service] = sync.baseline(self.state.library)

    def _forget_account(self, service: str) -> None:
        s = self.state.settings
        if service == "mal":
            s.mal_token, s.mal_user = {}, ""
        elif service == "shikimori":
            s.shikimori_token, s.shikimori_user, s.shikimori_user_id = {}, "", 0
        else:
            s.anilist_token, s.anilist_user = "", ""

    def connect_shikimori(self, on_result=None) -> None:
        """Sign in to Shikimori in the browser (local redirect, like MAL), then bring the list in."""
        from .. import SHIKIMORI_CLIENT_ID, SHIKIMORI_CLIENT_SECRET
        s = self.state.settings

        def job():
            tokens = sync.shikimori_authorize(SHIKIMORI_CLIENT_ID, SHIKIMORI_CLIENT_SECRET)
            return tokens, sync.shikimori_whoami(tokens)

        def done(result) -> None:
            tokens, (user_id, name) = result
            s.shikimori_token, s.shikimori_user, s.shikimori_user_id, s.sync_shikimori = tokens, name, user_id, True
            if not s.shikimori_username:
                s.shikimori_username = name
            self._keep_or_reset_baseline("shikimori", name)
            self.save()
            self.statusBar().showMessage(_("Connected to Shikimori as {name}").format(name=name), 6000)
            if on_result:
                on_result(None)
            self.pull_account("shikimori")

        def failed(msg: str) -> None:
            if on_result:
                on_result(msg)

        self.statusBar().showMessage(_("Waiting for you to approve Rinne on Shikimori (in your browser)…"))
        self._run(job, (), done, with_progress=False, exclusive=False, on_error=failed)

    # ------------------------------------------------------------------ import

    def import_file(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(
            self, _("Open MAL export"), "", "MAL export (*.xml *.xml.gz *.gz);;All files (*)")
        if not path:
            return
        try:
            entries = mal.parse_mal_export(path)
        except (mal.ImportError_, OSError) as e:
            QMessageBox.warning(self, _("Import failed"), str(e))
            return
        self._finish_import(entries)

    def import_anilist(self, username: str | None = None) -> None:
        """Import a public AniList list by username (no account or key needed)."""
        s = self.state.settings
        if username is None:
            name, ok = QInputDialog.getText(self, _("Import from AniList"), _("AniList username:"),
                                            text=s.anilist_username)
            if not ok or not name.strip():
                return
            username = name
        s.anilist_username = username.strip()
        self.save()

        def done(result) -> None:
            entries, skipped = result
            self._finish_import(entries)
            if skipped:
                self.statusBar().showMessage(
                    _n("Imported {n} show from AniList · {skipped} without a MyAnimeList entry couldn't be added",
                       "Imported {n} shows from AniList · {skipped} without a MyAnimeList entry couldn't be added",
                       len(entries), skipped=skipped), 10000)

        self._run(anilist.fetch_user_list, (s.anilist_username,), done)

    def import_username(self) -> None:
        s = self.state.settings
        if not s.mal_api_client_id():
            QMessageBox.information(
                self, _("Client ID needed"),
                _("Importing by username uses the official MAL API, which needs a free Client ID "
                "(myanimelist.net/apiconfig → Create ID, app type “other”).<br><br>"
                "Paste it in Settings, or use <b>From MAL export file</b> instead."))
            self.open_settings("data")
            return
        name, ok = QInputDialog.getText(self, _("Import from MAL"), _("MAL username:"), text=s.mal_username)
        if not ok or not name.strip():
            return
        s.mal_username = name.strip()
        self._run(mal.fetch_mal_list, (s.mal_username, s.mal_api_client_id()), self._finish_import)

    def _finish_import(self, entries: list[Anime]) -> None:
        added, updated = mal.merge_import(self.state.library, entries)
        self.save()
        self.statusBar().showMessage(_("Imported: {added} new, {updated} updated").format(added=added, updated=updated), 8000)
        self.run_enrich()
        if models.title_language == models.RUSSIAN:
            self.fetch_russian_titles()

    def import_shikimori(self, username: str | None = None) -> None:
        """Import a public Shikimori list by nickname. Russian titles come with it."""
        s = self.state.settings
        if username is None:
            name, ok = QInputDialog.getText(self, _("Import from Shikimori"), _("Shikimori nickname:"),
                                            text=s.shikimori_username)
            if not ok or not name.strip():
                return
            username = name
        s.shikimori_username = username.strip()
        self.save()

        def done(entries) -> None:
            self._finish_import(entries)
            if s.title_language != models.RUSSIAN and QMessageBox.question(
                    self, _("Russian titles"), _("Show titles in Russian? You can change this any time in "
                    "Settings → General → Titles.")) == QMessageBox.Yes:
                self.set_title_language(models.RUSSIAN)

        self._run(shikimori.fetch_user_list, (s.shikimori_username,), done)

    def fetch_russian_titles(self) -> None:
        """Russian titles (from Shikimori) for every show that doesn't have one yet."""
        missing = [a.mal_id for a in self.state.library.values() if not a.title_ru]
        if not missing:
            return

        def done(titles) -> None:
            changed = shikimori.apply_russian(self.state.library, titles)
            if changed:
                self.save()
                self.refresh()
                self.statusBar().showMessage(
                    _n("Russian titles added for {n} show", "Russian titles added for {n} shows", changed), 5000)
            elif self.statusBar().currentMessage().startswith("Fetching Russian titles"):
                self.statusBar().clearMessage()

        self._run(shikimori.russian_titles, (missing,), done, exclusive=False)

    def _startup_enrich(self) -> None:
        # Episode titles/thumbnails for the shows being watched (airing ones refresh every 2 days).
        self.fetch_artwork(scheduler.current_rotation(self.state.library), refresh=True)
        # Retry anything a previous session couldn't look up (and backfill new fields).
        if any(a.needs_enrichment for a in self.state.library.values()):
            self.run_enrich()
        if models.title_language == models.RUSSIAN:
            self.fetch_russian_titles()  # cached, so only new shows are looked up
        if self.state.settings.refresh_on_startup:
            airing = [a for a in self.state.library.values()
                      if a.status == WATCHING and a.airing_status == "currently_airing"]
            if airing:
                cid = self.state.settings.mal_api_client_id()

                def job(entries, progress, should_stop):
                    return mal.enrich(entries, cid, progress, should_stop, force=True)

                self._run(job, (airing,), self._enriched, cancellable=True)

    def run_enrich(self, force: bool = False) -> None:
        wanted = list(self.state.library.values())
        if not force and not any(a.needs_enrichment for a in wanted):
            self.replan()
            return

        def job(entries, cid, progress, should_stop):
            return mal.enrich(entries, cid, progress, should_stop, force=force)

        def failed(msg: str) -> None:
            # Runs in the background: no dialog. Shows it couldn't reach are retried next time.
            log.info("Updating show details stopped: %s", msg)
            self.statusBar().showMessage(_("Couldn't update every show's details — Rinne tries again later"), 8000)
            self.replan()

        self._run(job, (wanted, self.state.settings.mal_api_client_id()), self._enriched,
                  cancellable=True, on_error=failed)

    def _enriched(self, count: int) -> None:
        self.statusBar().showMessage(_n("Updated details for {n} show", "Updated details for {n} shows", count), 8000)
        self.replan()
