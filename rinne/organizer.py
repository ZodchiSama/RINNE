"""Your taste, read from what you actually do, and your Plan to Watch list put in that order.

Every show you've touched says something:
  * watched lately (scheduler.habits)       — you like this kind of show
  * completed, by your score                — liked if you scored it above your average
  * on Watching but untouched for weeks     — you're avoiding it
  * dropped                                 — you didn't like it
Each show passes that on to its genres (AniList tags included), so a Plan to Watch show is scored
by how much it looks like what you watch and unlike what you skip. The recommender uses it as one
more signal (see recommender.score_candidate), and organize() sorts the list into priority levels.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

from .i18n import N_, _
from .models import COMPLETED, DROPPED, NOT_YET_AIRED, ON_HOLD, PLAN_TO_WATCH, WATCHING, Anime
from .recommender import Suggestion, rank
from .storage import State

STALE_DAYS = 21  # on Watching this long without an episode watched: you're not watching it


@dataclass
class Taste:
    genres: dict[str, float] = field(default_factory=dict)  # -1 (avoid) … +1 (love)
    liked: list[tuple[Anime, float]] = field(default_factory=list)  # strongest first
    avoided: list[tuple[Anime, float]] = field(default_factory=list)  # strongest first

    def __bool__(self) -> bool:
        return bool(self.genres)

    def match(self, show: Anime) -> float:
        """How well a show fits: about -1 … +1 (0 when nothing is known)."""
        vals = [self.genres[g] for g in show.genres if g in self.genres]
        return sum(vals) / len(vals) if vals else 0.0

    def closest(self, show: Anime, liked: bool) -> Anime | None:
        """The show you like (or avoid) that this one is most like, if any is close."""
        best, best_sim = None, 0.0
        mine = set(show.genres)
        for other, _signal in (self.liked if liked else self.avoided):
            if other.mal_id == show.mal_id or not other.genres or not mine:
                continue
            theirs = set(other.genres)
            sim = len(mine & theirs) / len(mine | theirs)
            if sim > best_sim:
                best, best_sim = other, sim
        return best if best_sim >= 0.34 else None


def _signals(state: State, today: date) -> dict[int, float]:
    """What each show says about your taste: -1 … +1."""
    from .scheduler import habits
    habit = habits(state, today)
    lib = state.library
    scored = [a.user_score for a in lib.values() if a.status == COMPLETED and a.user_score]
    avg = sum(scored) / len(scored) if scored else 7.0
    watched_lately = {h["m"] for h in state.history if _age(h.get("d", ""), today) < STALE_DAYS}
    out: dict[int, float] = {}
    for a in lib.values():
        if a.mal_id in habit:
            out[a.mal_id] = min(1.0, 0.35 + 0.65 * habit[a.mal_id])
        elif a.status == COMPLETED:
            out[a.mal_id] = max(-1.0, min(1.0, (a.user_score - avg) / 2.5)) if a.user_score else 0.25
        elif a.status == DROPPED:
            out[a.mal_id] = -1.0
        elif a.status == WATCHING and not a.paused and a.mal_id not in watched_lately \
                and _age(a.started_on, today) >= STALE_DAYS:
            out[a.mal_id] = -0.8 if a.episodes_watched == 0 else -0.6
        elif a.status == ON_HOLD and a.episodes_watched:
            out[a.mal_id] = -0.25
    return out


def _age(iso: str, today: date) -> int:
    try:
        return (today - date.fromisoformat(iso)).days
    except (TypeError, ValueError):
        return 10**6  # unknown: long ago


def taste(state: State, today: date | None = None) -> Taste:
    today = today or date.today()
    signals = _signals(state, today)
    total: dict[str, float] = defaultdict(float)
    count: dict[str, int] = defaultdict(int)
    for mal_id, s in signals.items():
        for g in state.library[mal_id].genres:
            total[g] += s
            count[g] += 1
    # Averaged per genre, and shrunk toward 0 when only a show or two says anything about it.
    genres = {g: total[g] / count[g] * count[g] / (count[g] + 2) for g in total}
    lib = state.library
    liked = sorted(((lib[m], s) for m, s in signals.items() if s >= 0.5), key=lambda x: -x[1])
    avoided = sorted(((lib[m], s) for m, s in signals.items() if s <= -0.5), key=lambda x: x[1])
    return Taste(genres, liked, avoided)


# --------------------------------------------------------------------------- the ordered list

# Priority levels, best first. The last is where removal is suggested.
LEVELS = [
    ("next", N_("Watch next")),
    ("high", N_("High priority")),
    ("medium", N_("Medium priority")),
    ("low", N_("Low priority")),
    ("bottom", N_("Probably not for you")),
]
NOT_OUT = ("unaired", N_("Not out yet"))


@dataclass
class Placed:
    suggestion: Suggestion
    level: str  # a LEVELS key, or "unaired"
    why_remove: list[str] = field(default_factory=list)  # bottom level: why it might go

    @property
    def anime(self) -> Anime:
        return self.suggestion.anime


def organize(state: State, today: date | None = None) -> list[Placed]:
    """Your whole Plan to Watch list, best first, each in a priority level."""
    from .scheduler import current_rotation
    today = today or date.today()
    t = taste(state, today)
    ranked = rank(state.library, None, current_rotation(state.library), today, taste=t)
    out: list[Placed] = []
    n = len(ranked)
    for i, sug in enumerate(ranked):
        share = i / max(1, n)
        against = _reasons_against(sug.anime, t)
        if i < 5:
            level = "next"
        elif share < 0.25:
            level = "high"
        elif share >= 0.5 and against:
            level = "bottom"  # the lower half, and not your kind of show (or not a good one)
        elif share < 0.6:
            level = "medium"
        else:
            level = "low"
        out.append(Placed(sug, level, against if level == "bottom" else []))
    placed = {p.anime.mal_id for p in out}
    for a in sorted(state.library.values(), key=lambda a: a.name.lower()):
        if a.status == PLAN_TO_WATCH and not a.excluded and a.mal_id not in placed:
            reason = _("Hasn't aired yet") if a.airing_status == NOT_YET_AIRED else _("No episodes out yet")
            out.append(Placed(Suggestion(a, 0.0, reasons=[(0.0, reason)]), NOT_OUT[0]))
    return out


def _reasons_against(show: Anime, t: Taste) -> list[str]:
    """Why a show might not belong on your list: it's unlike what you watch, or rated poorly.
    (Not variety or an unfinished prequel: those only change when to watch it.)"""
    out = []
    if t.match(show) <= -0.1:
        avoid = t.closest(show, liked=False)
        out.append(_("Like {name}, which you haven't been watching").format(name=avoid.name) if avoid
                   else _("Not the kind of show you've been watching"))
    if show.mean_score and show.mean_score < 6.5:
        out.append(_("Rated low by others (MAL {score:.2f})").format(score=show.mean_score))
    return out


def level_name(key: str) -> str:
    for k, name in LEVELS + [NOT_OUT]:
        if k == key:
            return _(name)
    return key


# --------------------------------------------------------------------------- new shows to add

def discover(state: State, fetch, today: date | None = None, limit: int = 10) -> list[Suggestion]:
    """Shows that aren't on your list yet, recommended by fans of the shows you like most and
    scored by your taste. `fetch` is anilist.recommendations (a stand-in in tests); it goes online,
    so call this from a worker thread."""
    today = today or date.today()
    t = taste(state, today)
    sources = [a for a, _s in t.liked[:6]]
    if not sources:
        return []
    signal = {a.mal_id: s for a, s in t.liked}
    lib = state.library
    found: dict[int, Suggestion] = {}
    votes: dict[int, list[tuple[float, Anime]]] = defaultdict(list)
    for src_id, recs in fetch([a.mal_id for a in sources]).items():
        src = lib.get(src_id)
        if src is None:
            continue
        for rating, cand in recs:
            if (cand.mal_id in lib or cand.airing_status == NOT_YET_AIRED
                    or cand.mal_id in state.settings.dismissed_recs):
                continue
            prequels = cand.relations.get("prequel", [])
            if any(p not in lib or lib[p].status != COMPLETED for p in prequels):
                continue  # a later season of something you haven't seen: not a place to start
            votes[cand.mal_id].append((min(rating, 200) / 200 * signal.get(src_id, 0.5), src))
            found.setdefault(cand.mal_id, Suggestion(cand, 0.0))
    for mal_id, sug in found.items():
        cand = sug.anime
        backers = sorted(votes[mal_id], key=lambda v: -v[0])

        def add(points: float, reason: str, s: Suggestion = sug) -> None:
            s.score += points
            if reason:
                s.reasons.append((points, reason))
        names = [b.name for _v, b in backers[:2]]
        add(sum(v for v, _b in backers) * 40,
            _("Recommended by fans of {names}").format(names=_(" and ").join(names)))
        fit = t.match(cand)
        if abs(fit) > 0.05:
            add(fit * 30, _("The kind of show you've been watching") if fit > 0
                else _("Not the kind of show you've been watching"))
        if cand.mean_score:
            add((cand.mean_score - 7.0) * 8, _("MAL score {mean_score:.2f}").format(mean_score=cand.mean_score))
        if cand.episodes_total and cand.episodes_total > 50:
            add(-min(20, (cand.episodes_total - 50) / 10),
                _("Long commitment ({total} episodes)").format(total=cand.episodes_total))
        sug.reasons.sort(key=lambda r: -r[0])
    return sorted(found.values(), key=lambda s: -s.score)[:limit]
