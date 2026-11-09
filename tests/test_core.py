import gzip
import sys
from collections import Counter
from datetime import date, timedelta

import pytest

from rinne import mal, recommender, scheduler
from rinne.models import (
    COMPLETED, CURRENTLY_AIRING, DROPPED, FINISHED_AIRING, NOT_YET_AIRED, ON_HOLD, PLAN_TO_WATCH, WATCHING,
    Anime, Settings,
)
from rinne.storage import State, load_state, save_state

WEEK_START = date(2026, 9, 20)  # a Sunday: weeks run Sunday–Saturday

EXPORT = b"""<?xml version="1.0" encoding="UTF-8" ?>
<myanimelist>
  <myinfo><user_name>tester</user_name></myinfo>
  <anime>
    <series_animedb_id>5114</series_animedb_id>
    <series_title><![CDATA[Fullmetal Alchemist: Brotherhood]]></series_title>
    <series_type>TV</series_type><series_episodes>64</series_episodes>
    <my_watched_episodes>10</my_watched_episodes><my_score>10</my_score>
    <my_status>Watching</my_status><my_priority>HIGH</my_priority>
  </anime>
  <anime>
    <series_animedb_id>9253</series_animedb_id>
    <series_title><![CDATA[Steins;Gate]]></series_title>
    <series_type>TV</series_type><series_episodes>24</series_episodes>
    <my_watched_episodes>0</my_watched_episodes><my_score>0</my_score>
    <my_status>Plan to Watch</my_status><my_priority>LOW</my_priority>
  </anime>
</myanimelist>
"""


def show(mal_id, title=None, **kw):
    kw.setdefault("episodes_total", 12)
    kw.setdefault("airing_status", FINISHED_AIRING)
    kw.setdefault("enriched", True)
    return Anime(mal_id=mal_id, title=title or f"Show {mal_id}", **kw)


def make_state(*shows, **settings):
    return State(library={a.mal_id: a for a in shows}, settings=Settings(**settings))


# --------------------------------------------------------------------------- import


@pytest.mark.parametrize("compress", [False, True])
def test_parse_export(tmp_path, compress):
    p = tmp_path / "list.xml"
    p.write_bytes(gzip.compress(EXPORT) if compress else EXPORT)
    entries = {a.mal_id: a for a in mal.parse_mal_export(p)}
    fma = entries[5114]
    assert fma.title == "Fullmetal Alchemist: Brotherhood"
    assert (fma.status, fma.episodes_watched, fma.episodes_total, fma.priority) == (WATCHING, 10, 64, 2)
    assert entries[9253].status == PLAN_TO_WATCH


def test_parse_rejects_garbage(tmp_path):
    p = tmp_path / "x.xml"
    p.write_text("not xml")
    with pytest.raises(mal.ImportError_):
        mal.parse_mal_export(p)


def test_merge_keeps_local_progress_but_respects_on_hold():
    lib = {1: show(1, status=WATCHING, episodes_watched=8, genres=["Action"])}
    mal.merge_import(lib, [Anime(1, "Show 1", status=PLAN_TO_WATCH, episodes_watched=3)])
    assert (lib[1].status, lib[1].episodes_watched, lib[1].genres) == (WATCHING, 8, ["Action"])
    mal.merge_import(lib, [Anime(1, "Show 1", status=ON_HOLD, episodes_watched=3)])
    assert lib[1].status == ON_HOLD


def test_jikan_parsing():
    a = Anime(1, "x")
    mal._apply_jikan(a, {
        "score": 8.5, "episodes": 25, "duration": "1 hr 2 min", "status": "Currently Airing",
        "broadcast": {"day": "Saturdays"}, "aired": {"from": "2026-07-04T00:00:00+00:00"},
        "genres": [{"name": "Action"}], "themes": [{"name": "Military"}],
        "relations": [{"relation": "Sequel", "entry": [{"mal_id": 2, "type": "anime"},
                                                        {"mal_id": 3, "type": "manga"}]}],
    })
    assert a.episode_minutes == 62 and a.broadcast_day == 5 and a.airing_status == CURRENTLY_AIRING
    assert a.genres == ["Action", "Military"] and a.relations == {"sequel": [2]}


# --------------------------------------------------------------------------- recommender


def lib_of(*shows):
    return {a.mal_id: a for a in shows}


def test_follows_series_over_higher_rated_show():
    s1 = show(1, status=COMPLETED, genres=["Action"], relations={"sequel": [2]})
    s2 = show(2, genres=["Action"], relations={"prequel": [1]}, mean_score=7.5)
    other = show(3, genres=["Romance"], mean_score=9.1, priority=2)
    sug = recommender.pick_replacement(lib_of(s1, s2, other), s1, [])
    assert sug.anime is s2 and sug.kind == recommender.SERIES
    assert "Next in the series" in sug.headline


def test_series_skips_completed_seasons_and_resumes_on_hold():
    s1 = show(1, status=COMPLETED, relations={"sequel": [2]})
    s2 = show(2, status=COMPLETED, relations={"sequel": [3]})
    s3 = show(3, status=ON_HOLD, episodes_watched=4)
    sug = recommender.pick_replacement(lib_of(s1, s2, s3, show(9, mean_score=9.9)), s1, [])
    assert sug.anime is s3
    assert any("Show 2" in r for _, r in sug.reasons)
    assert any("episode 5" in r for _, r in sug.reasons)


def test_unlisted_sequel_becomes_placeholder_offline():
    s1 = show(1, status=COMPLETED, relations={"sequel": [50]}, relation_titles={"50": "S1 Season 2"})
    sug = recommender.pick_replacement(lib_of(s1, show(9)), s1, [])
    assert sug.kind == recommender.SERIES and sug.anime.title == "S1 Season 2"


def test_unaired_sequel_falls_back_with_explanation():
    s1 = show(1, status=COMPLETED, relations={"sequel": [2]})
    s2 = show(2, airing_status=NOT_YET_AIRED)
    s3 = show(3)
    sug = recommender.pick_replacement(lib_of(s1, s2, s3), s1, [])
    assert sug.anime is s3 and sug.kind == recommender.PICK
    assert "hasn't aired" in sug.headline


def test_unwatched_prequel_is_pushed_down():
    s1 = show(1, status=PLAN_TO_WATCH, mean_score=7.0)
    s2 = show(2, relations={"prequel": [1]}, mean_score=8.0)
    ranked = recommender.rank({1: s1, 2: s2}, active=[])
    assert [s.anime.mal_id for s in ranked] == [1, 2]


def test_taste_profile_and_exclusions():
    lib = {
        1: show(1, status=COMPLETED, user_score=10, genres=["Mystery"]),
        2: show(2, status=COMPLETED, user_score=10, genres=["Mystery"]),
        3: show(3, status=COMPLETED, user_score=4, genres=["Sports"]),
        4: show(4, genres=["Sports"], mean_score=8.0),
        5: show(5, genres=["Mystery"], mean_score=8.0),
        6: show(6, genres=["Mystery"], mean_score=9.9, excluded=True),
        7: show(7, genres=["Mystery"], mean_score=9.9, airing_status=NOT_YET_AIRED),
    }
    ranked = recommender.rank(lib, active=[])
    assert [s.anime.mal_id for s in ranked] == [5, 4]


# --------------------------------------------------------------------------- scheduler


def test_only_watching_shows_are_scheduled():
    st = make_state(show(1, status=WATCHING), show(2, status=PLAN_TO_WATCH, priority=2),
                    daily_episodes=[3] * 7)
    plan = scheduler.build_week(st, WEEK_START)
    assert {i.mal_id for i in plan.items} == {1}


def test_episodes_per_day_mode_and_soft_cap():
    st = make_state(
        show(1, status=WATCHING, episodes_total=100), show(2, status=WATCHING, episodes_total=100),
        daily_episodes=[4, 0, 1, 1, 1, 6, 6], max_eps_per_show_per_day=2,
    )
    plan = scheduler.build_week(st, WEEK_START)
    assert [len(plan.for_day(d)) for d in range(7)] == [6, 4, 0, 1, 1, 1, 6]  # Sun … Sat
    monday = [i.mal_id for i in plan.for_day(1)]
    assert monday.count(1) == 2 and monday.count(2) == 2  # cap respected when possible
    assert st.library[1].episodes_watched == 0  # simulation doesn't touch real data


def test_minutes_mode_respects_budget():
    st = make_state(
        show(1, status=WATCHING, episodes_watched=2, episode_minutes=24),
        show(2, status=WATCHING, episode_minutes=45),
        plan_by="minutes", daily_minutes=[48, 48, 0, 70, 48, 96, 96],
    )
    plan = scheduler.build_week(st, WEEK_START)
    assert not plan.for_day(3)  # Wednesday (0 minutes); day 0 is Sunday
    for d in range(7):
        used = sum(st.library[i.mal_id].minutes_per_episode for i in plan.for_day(d))
        weekday = (d + 6) % 7
        assert used <= st.settings.daily_minutes[weekday] or len(plan.for_day(d)) == 1
    eps = [i.episode for i in plan.items if i.mal_id == 1]
    assert eps == list(range(3, 3 + len(eps)))


def test_finale_is_labelled_with_next_season_but_not_scheduled():
    st = make_state(
        show(1, status=WATCHING, episodes_watched=10, relations={"sequel": [2]}),
        show(2, relations={"prequel": [1]}, title="Season 2"),
        daily_episodes=[2] * 7,
    )
    plan = scheduler.build_week(st, WEEK_START)
    assert [(i.mal_id, i.episode) for i in plan.items] == [(1, 11), (1, 12)]
    assert plan.items[-1].note == "Finale — next up: Season 2"


def test_airing_show_paced_by_release():
    airing = show(1, status=WATCHING, episodes_total=12, episodes_watched=2,
                  airing_status=CURRENTLY_AIRING, aired_from="2026-09-03")  # a Thursday
    st = make_state(airing, daily_episodes=[3] * 7)
    plan = scheduler.build_week(st, WEEK_START)
    by_day = {i.episode: i.day for i in plan.items}
    # Eps 1-3 aired by Sep 17; ep 4 on Thursday Sep 24.
    assert by_day == {3: 0, 4: 4}  # Sunday, then Thursday


def test_finishing_fetches_and_adds_unlisted_sequel():
    s1 = show(1, status=WATCHING, episodes_watched=11, relations={"sequel": [2]})
    st = make_state(s1, show(3, mean_score=9.9), daily_episodes=[2] * 7)
    scheduler.replan(st, WEEK_START)
    finale = st.week.items[0]
    event = scheduler.toggle_item(st, finale, WEEK_START)
    assert event.finished is s1 and s1.status == COMPLETED

    calls = []

    def fetch(mal_id):
        calls.append(mal_id)
        return show(mal_id, title="Season 2", episodes_total=12, relations={"prequel": [1]})

    sug, fetched = scheduler.find_replacement(st, s1, fetch, WEEK_START)
    assert calls == [2] and sug.anime.title == "Season 2" and 2 not in st.library
    applied = scheduler.apply_replacement(st, sug, fetched, WEEK_START)
    s2 = st.library[2]
    assert s2.status == WATCHING and s2.added_by_app and applied.added == [s2]
    scheduler.replan(st, WEEK_START)
    assert any(i.mal_id == 2 for i in st.week.items)
    # Unchecking the finale reopens the first season.
    scheduler.toggle_item(st, finale, WEEK_START)
    assert s1.status == WATCHING and s1.episodes_watched == 11


def test_refetch_keeps_list_status():
    s1 = show(1, status=COMPLETED, episodes_watched=12, relations={"sequel": [2]})
    s2 = show(2, status=COMPLETED, enriched=False)
    st = make_state(s1, s2, show(3, relations={"prequel": [2]}, enriched=False, status=ON_HOLD))

    def fetch(mal_id):
        rel = {2: {"sequel": [3]}, 3: {"prequel": [2]}}[mal_id]
        return show(mal_id, relations=rel)  # fetched copies default to Plan to Watch

    sug, fetched = scheduler.find_replacement(st, s1, fetch, WEEK_START)
    assert sug.anime.mal_id == 3 and fetched[2].status == COMPLETED


def test_show_being_replaced_counts_as_finished_prequel():
    s1 = show(1, status=WATCHING, episodes_watched=10, genres=["Drama"])
    s2 = show(2, relations={"prequel": [1]}, genres=["Drama"])
    top = recommender.rank(lib_of(s1, s2), finished=s1, active=[s1])[0]
    assert top.anime is s2 and not any("first" in r for _, r in top.reasons)


def test_week_runs_sunday_to_saturday_from_today():
    thursday = date(2026, 9, 24)
    st = make_state(show(1, status=WATCHING, episodes_total=50),
                    daily_episodes=[1, 1, 1, 3, 1, 1, 2])  # Thursday = 3, Sunday = 2
    scheduler.replan(st, thursday)
    assert st.week.week_start == "2026-09-20" and st.week.calendar  # that week's Sunday
    assert [len(st.week.for_day(d)) for d in range(7)] == [0, 0, 0, 0, 3, 1, 1]  # Sun … Sat
    sunday = date(2026, 9, 27)
    scheduler.replan(st, sunday)  # 00:00 Sunday starts a new week
    assert st.week.week_start == sunday.isoformat() and len(st.week.for_day(0)) == 2


def test_unfinished_day_waits_and_its_episodes_are_not_planned_twice():
    st = make_state(show(1, status=WATCHING, episodes_total=50), daily_episodes=[2] * 7)
    scheduler.replan(st, WEEK_START)
    scheduler.toggle_item(st, st.week.for_day(0)[0], WEEK_START)  # Monday: 1 of 2 watched
    wednesday = WEEK_START + timedelta(days=2)
    scheduler.replan(st, wednesday)
    monday = st.week.for_day(0)
    assert [(i.episode, i.done) for i in monday] == [(1, True), (2, False)]  # still waiting
    assert st.week.for_day(1)  # Tuesday wasn't watched either; it waits too
    eps = [i.episode for i in st.week.items]
    assert len(eps) == len(set(eps))  # no episode planned twice
    assert st.day_log == {}  # nothing fails until the week is over



def test_completed_days_are_logged_and_unticking_forgets_them():
    st = make_state(show(1, status=WATCHING, episodes_total=50), daily_episodes=[2] * 7)
    scheduler.replan(st, WEEK_START)
    for it in list(st.week.for_day(0)):
        scheduler.toggle_item(st, next(i for i in st.week.for_day(0) if i.episode == it.episode), WEEK_START)
    assert st.week.day_complete(0) and st.day_log == {WEEK_START.isoformat(): "done"}
    scheduler.toggle_item(st, st.week.for_day(0)[1], WEEK_START)
    assert st.day_log == {}


def test_new_week_settles_the_old_one_on_sunday():
    st = make_state(show(1, status=WATCHING, episodes_total=50), daily_episodes=[1] * 7)
    scheduler.replan(st, WEEK_START)
    scheduler.toggle_item(st, st.week.for_day(0)[0], WEEK_START)  # only Monday done
    saturday = WEEK_START + timedelta(days=6)
    assert not scheduler.plan_expired(st, saturday)
    next_monday = WEEK_START + timedelta(days=7)  # the next Sunday
    assert scheduler.plan_expired(st, next_monday)
    from datetime import datetime
    # After Overtime (all of Sunday): with no day saved, the unfinished ones have failed.
    monday = next_monday + timedelta(days=1)
    scheduler.replan(st, monday, now=datetime.combine(monday, datetime.min.time()) + timedelta(hours=1))
    log = st.day_log
    assert log[WEEK_START.isoformat()] == "done"
    assert [log[(WEEK_START + timedelta(days=d)).isoformat()] for d in range(1, 7)] == ["failed"] * 6
    assert st.week.week_start == next_monday.isoformat()
    assert not any(i.done for i in st.week.items) and min(i.episode for i in st.week.items) == 2


def test_rolling_plan_from_before_1_0_becomes_a_calendar_week_without_failures():
    from rinne.models import ScheduleItem, WeekPlan
    st = make_state(show(1, status=WATCHING, episodes_total=50), daily_episodes=[1] * 7)
    wednesday = WEEK_START + timedelta(days=2)
    st.week = WeekPlan((WEEK_START - timedelta(days=3)).isoformat(), [ScheduleItem(0, 1, 1)])  # old rolling plan
    scheduler.replan(st, wednesday)
    assert st.week.calendar and st.week.week_start == WEEK_START.isoformat()
    assert st.day_log == {}


def test_episodes_watched_elsewhere_are_ticked():
    st = make_state(show(1, status=WATCHING, episodes_total=50), daily_episodes=[2] * 7)
    scheduler.replan(st, WEEK_START)
    st.library[1].episodes_watched = 2  # e.g. ticked on MAL
    scheduler.replan(st, WEEK_START)
    assert st.week.day_complete(0)


def test_anilist_parsing_and_exact_airing():
    from rinne import anilist
    a = Anime(1, "#1")
    anilist.apply_media(a, {
        "id": 99, "idMal": 1, "title": {"romaji": "Ao no Hako", "english": "Blue Box", "native": "アオのハコ"},
        "format": "TV", "episodes": 25, "duration": 23, "status": "RELEASING", "averageScore": 82,
        "genres": ["Romance", "Sports"], "tags": [{"name": "Basketball", "rank": 90, "isMediaSpoiler": False},
                                                  {"name": "Twist", "rank": 95, "isMediaSpoiler": True}],
        "startDate": {"year": 2026, "month": 7, "day": 2},
        "nextAiringEpisode": {"episode": 13, "airingAt": 1790000000},
        "coverImage": {"extraLarge": "http://x/c.jpg", "color": "#e4a150"}, "bannerImage": "http://x/b.jpg",
        "relations": {"edges": [
            {"relationType": "SEQUEL", "node": {"idMal": 2, "type": "ANIME", "title": {"romaji": "S2"}}},
            {"relationType": "ADAPTATION", "node": {"idMal": 3, "type": "MANGA", "title": {"romaji": "M"}}}]},
    })
    assert a.title == "Ao no Hako" and a.title_english == "Blue Box" and a.mean_score == 8.2
    assert a.genres == ["Romance", "Sports", "Basketball"] and a.relations == {"sequel": [2]}
    assert a.relation_titles == {"2": "S2"} and a.airing_status == CURRENTLY_AIRING
    nxt = date.fromisoformat(a.next_airing[:10])
    assert a.episodes_available(nxt - timedelta(days=1)) == 12
    assert a.episodes_available(nxt) == 13
    assert a.episodes_available(nxt + timedelta(days=7)) == 14


def test_title_language():
    from rinne import models
    a = Anime(1, "Sousou no Frieren", title_english="Frieren: Beyond Journey's End",
              title_native="葬送のフリーレン")
    b = Anime(2, "Monster")
    try:
        models.title_language = models.ENGLISH
        assert a.name == "Frieren: Beyond Journey's End" and b.name == "Monster"
        models.title_language = models.NATIVE
        assert a.name == "葬送のフリーレン"
    finally:
        models.title_language = models.ROMAJI
    assert a.name == "Sousou no Frieren"


def test_replacement_records_why():
    s1 = show(1, status=WATCHING, episodes_watched=12, relations={"sequel": [2]}, title="Season 1")
    s2 = show(2, relations={"prequel": [1]})
    st = make_state(s1, s2)
    sug, fetched = scheduler.find_replacement(st, s1, None, WEEK_START)
    scheduler.apply_replacement(st, sug, fetched, WEEK_START, finished=s1)
    assert s2.origin["replaced"] == "Season 1" and s2.origin["kind"] == "series"
    assert any("Next in the series" in r for r in s2.origin["reasons"])


def test_state_roundtrip(tmp_path):
    st = make_state(show(1, status=WATCHING, relations={"sequel": [2]},
                        relation_titles={"2": "S2"}), zoom=1.3)
    scheduler.replan(st, WEEK_START)
    save_state(st, tmp_path / "s.json")
    back = load_state(tmp_path / "s.json")
    assert back.library[1].relation_titles == {"2": "S2"}
    assert back.settings.zoom == 1.3 and back.week.to_dict() == st.week.to_dict()


def test_old_state_files_still_load():
    old = {"library": [], "settings": {"slots": 4, "daily_minutes": [30] * 7}, "week": None}
    st = State.from_dict(old)
    assert st.settings.daily_minutes == [30] * 7 and st.settings.plan_by == "episodes"


def test_explain_why_for_replacement_and_plan_to_watch():
    from rinne import explain
    s1 = show(1, status=WATCHING, episodes_watched=12, relations={"sequel": [2]}, title="Season 1")
    s2 = show(2, relations={"prequel": [1]}, title="Season 2")
    s3 = show(3, mean_score=8.5, title="Other")
    st = make_state(s1, s2, s3, daily_episodes=[2] * 7)
    sug, fetched = scheduler.find_replacement(st, s1, None, WEEK_START)
    scheduler.apply_replacement(st, sug, fetched, WEEK_START, finished=s1)
    scheduler.replan(st, WEEK_START)
    lines = explain.why(st, s2, WEEK_START)
    assert lines[0].startswith("Took over from Season 1") and "next season" in lines[0]
    assert any("next is episode 1, today" in line for line in lines)
    assert any("Ranked #1" in line for line in explain.why(st, s3, WEEK_START))


def test_old_jikan_entries_get_refetched_once():
    old = show(1, relations={"sequel": [2]}, relation_titles={"2": "S2"})  # enriched, no AniList data
    assert old.needs_enrichment
    old.anilist_id = 5
    from rinne.models import META_VERSION
    old.meta_version = META_VERSION
    assert not old.needs_enrichment


def test_when_text_formats():
    pytest.importorskip("PySide6")
    from rinne.gui.profile import when_text
    today = date(2026, 9, 27)
    assert when_text({"startDate": {"year": 2026, "month": 10, "day": 2}}, today) == \
        "Starts Fri 02 October 2026 (in 5 days)"
    assert when_text({"startDate": {"year": 2027, "month": 10}}, today) == "Expected October 2027"
    assert when_text({"startDate": {"year": 2027}, "season": "FALL", "seasonYear": 2027}, today) == \
        "Expected Fall 2027"
    assert when_text({"startDate": {}}, today) == "Release date not announced yet"


def test_upcoming_walks_finished_sequels(monkeypatch):
    from rinne import anilist
    def node(i, status, **kw):
        return {"id": i, "idMal": i, "type": "ANIME", "status": status, "title": {"romaji": f"S{i}"}, **kw}
    graph = {
        1: {**node(1, "FINISHED"), "relations": {"edges": [
            {"relationType": "SEQUEL", "node": node(2, "FINISHED")},
            {"relationType": "SUMMARY", "node": node(9, "NOT_YET_RELEASED")}]}},
        2: {**node(2, "FINISHED"), "relations": {"edges": [
            {"relationType": "PREQUEL", "node": node(1, "FINISHED")},
            {"relationType": "SEQUEL", "node": node(3, "NOT_YET_RELEASED", startDate={"year": 2027})},
            {"relationType": "SIDE_STORY", "node": node(4, "RELEASING", startDate={"year": 2026})}]}},
    }
    monkeypatch.setattr(anilist, "_chain_media", lambda i: graph.get(i, {}))
    ups = anilist.upcoming(1)
    assert [(u["node"]["id"], u["relation"]) for u in ups] == [(4, "SIDE_STORY"), (3, "SEQUEL")]
    assert ups[1]["via"] == {"romaji": "S2"}


def test_artwork_parsing_and_cache(monkeypatch, tmp_path):
    import io, json as _json
    from rinne import artwork
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    calls = []
    payload = {"images": [
        {"coverType": "Banner", "url": "http://tvdb/banner.jpg"},
        {"coverType": "Fanart", "url": "http://tvdb/fanart1080.jpg"},
        {"coverType": "Clearlogo", "url": "http://tvdb/logo.png"}]}

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        return io.BytesIO(_json.dumps(payload).encode())

    monkeypatch.setattr(artwork.urllib.request, "urlopen", fake_urlopen)
    a = Anime(1, "x", anilist_id=99)
    artwork.apply(a, artwork.fetch(a.anilist_id, a.mal_id))
    assert a.fanart_url.endswith("fanart1080.jpg") and a.logo_url.endswith("logo.png") and a.artwork_checked
    artwork.fetch(99)  # second call is served from the disk cache
    assert calls == ["https://api.ani.zip/mappings?anilist_id=99"]


def test_legacy_data_folder_is_migrated(monkeypatch, tmp_path):
    from rinne import storage
    old = tmp_path / "smart-watchlist"
    old.mkdir()
    (old / "state.json").write_text('{"library": [], "settings": {"slots": 4}}')
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert storage.data_dir() == tmp_path / "rinne"
    assert (tmp_path / "rinne" / "state.json").exists() and not old.exists()
    assert storage.load_state().settings.plan_by == "episodes"


def test_follow_extras_toggle_skips_movies():
    s1 = show(1, status=COMPLETED, relations={"sequel": [2]})
    movie = show(2, media_type="MOVIE", title="The Movie", relations={"sequel": [3]}, episodes_total=1)
    s2 = show(3, title="Season 2")
    lib = lib_of(s1, movie, s2)
    assert recommender.pick_replacement(lib, s1, []).anime is movie
    sug = recommender.pick_replacement(lib, s1, [], include_extras=False)
    assert sug.anime is s2 and any("The Movie (Movie)" in r for _, r in sug.reasons)


@pytest.mark.skipif(sys.platform == "win32", reason="uses a Unix socket; Windows uses named pipes")
def test_discord_rpc_handshake_and_activity(tmp_path, monkeypatch):
    import json as _json, socket, struct, threading
    from rinne import discord_rpc
    path = tmp_path / "discord-ipc-0"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    received = []

    def serve():
        conn, _ = server.accept()
        for _ in range(2):
            op, n = struct.unpack("<II", conn.recv(8))
            body = _json.loads(conn.recv(n))
            received.append((op, body))
            reply = _json.dumps({"cmd": "DISPATCH", "evt": "READY"} if op == 0
                                else {"cmd": "SET_ACTIVITY", "evt": None}).encode()
            conn.sendall(struct.pack("<II", 1, len(reply)) + reply)
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setattr(discord_rpc, "socket_paths", lambda: [path])
    rpc = discord_rpc.DiscordRPC("123456789")
    act = discord_rpc.build_activity("Frieren", "Frieren", "Episode 12", "https://x/c.jpg", 52991)
    assert rpc.set_activity(act)
    assert received[0] == (0, {"v": 1, "client_id": "123456789"})
    sent = received[1][1]["args"]["activity"]
    assert sent["type"] == 3 and sent["assets"]["large_image"] == "https://x/c.jpg"
    assert sent["buttons"][0]["url"].endswith("/52991") and sent["buttons"][1]["label"] == "Get Rinne"
    assert sent["assets"]["small_image"].startswith("https://")  # the logo needs no Discord-portal upload
    caught_up = discord_rpc.build_activity(None, "All caught up", "")
    assert caught_up["assets"]["large_image"] == discord_rpc.LOGO_URL
    assert not discord_rpc.DiscordRPC("not-a-number").connect()


def test_discord_uses_builtin_app_by_default():
    from rinne import DISCORD_APP_ID
    s = Settings()
    assert s.discord_enabled and s.discord_client_id() == DISCORD_APP_ID
    s.discord_app_id = " 42 "
    assert s.discord_client_id() == "42"
    assert Settings.from_dict({"discord_app_id": DISCORD_APP_ID}).discord_app_id == ""


def test_onboarded_flag_roundtrip(tmp_path):
    st = State()
    assert not st.onboarded
    st.onboarded = True
    save_state(st, tmp_path / "s.json")
    assert load_state(tmp_path / "s.json").onboarded
    assert not State.from_dict({"library": []}).onboarded  # older files show the welcome once


def test_windows_uses_discord_named_pipes(monkeypatch):
    from rinne import discord_rpc
    monkeypatch.setattr(discord_rpc.sys, "platform", "win32")
    where = [w for w, _ in discord_rpc._transports()]
    assert where[0] == r"\\.\pipe\discord-ipc-0" and len(where) == 10


def test_windows_data_folders(monkeypatch, tmp_path):
    from rinne import storage
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setattr(storage.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    assert storage.data_dir() == tmp_path / "Roaming" / "rinne"
    assert storage.cache_dir() == tmp_path / "Local" / "rinne"


def test_day_is_grouped_by_show_fewest_episodes_left_first():
    st = make_state(
        show(1, status=WATCHING, episodes_total=24, title="Long"),
        show(2, status=WATCHING, episodes_total=12, episodes_watched=10, title="Nearly done"),
        show(3, status=WATCHING, episodes_total=13, title="Short"),
        daily_episodes=[6] * 7, max_eps_per_show_per_day=2,
    )
    plan = scheduler.build_week(st, WEEK_START)
    monday = [(i.mal_id, i.episode) for i in plan.for_day(0)]
    # 2 left < 13 left < 24 left, each show's episodes together and in order
    assert monday == [(2, 11), (2, 12), (3, 1), (3, 2), (1, 1), (1, 2)]


def test_ordering_survives_ticking_and_replanning():
    st = make_state(
        show(1, status=WATCHING, episodes_total=24, title="Long"),
        show(2, status=WATCHING, episodes_total=12, episodes_watched=6, title="Half"),
        daily_episodes=[4] * 7, max_eps_per_show_per_day=2,
    )
    scheduler.replan(st, WEEK_START)
    first = st.week.for_day(0)[0]
    assert first.mal_id == 2  # 6 left beats 24 left
    scheduler.toggle_item(st, first, WEEK_START)
    monday = [(i.mal_id, i.episode, i.done) for i in st.week.for_day(0)]
    assert monday[0] == (2, 7, True) and [m for m, _, _ in monday] == [2, 2, 1, 1]


def test_version_comparison():
    from rinne import updates
    assert updates.parse_version("v1.2.3") == (1, 2, 3)
    assert updates.parse_version("1.0") == (1, 0, 0)
    assert updates.is_newer("1.0.0", "0.5.2") and updates.is_newer("v0.5.10", "0.5.2")
    assert not updates.is_newer("0.5.2", "0.5.2") and not updates.is_newer("0.4.9", "0.5.2")


def test_log_file_and_tail(monkeypatch, tmp_path):
    from rinne import logs
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(logs, "_path", None)
    path = logs.setup()
    logs.log.warning("hello from the test")
    for h in logs.log.handlers:
        h.flush()
    assert path.exists() and "hello from the test" in logs.tail(5)
    for h in list(logs.log.handlers):
        logs.log.removeHandler(h)


def test_episode_titles_and_streaming(monkeypatch, tmp_path):
    import io, json as _json
    from rinne import anilist, artwork
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    payload = {"images": [], "episodes": {
        "9": {"title": {"en": "I'll Be Rooting for You", "ja": "応援するよ", "x-jat": "Ouen Suru yo", "pl": "x"},
              "image": "http://tvdb/9.jpg", "airdate": "2024-11-22", "overview": "Taiki strives", "runtime": 24},
        "special": {"title": {"en": "skip me"}}}}
    monkeypatch.setattr(artwork.urllib.request, "urlopen", lambda req, timeout=0: io.BytesIO(_json.dumps(payload).encode()))
    a = Anime(1, "Ao no Hako", anilist_id=7)
    artwork.fetch(a.anilist_id)
    eps = artwork.episodes(a)
    assert list(eps) == ["9"] and eps["9"]["image"] == "http://tvdb/9.jpg"
    assert artwork.episode_title(eps["9"], "english") == "I'll Be Rooting for You"
    assert artwork.episode_title(eps["9"], "romaji") == "Ouen Suru yo"
    assert artwork.episode_title(eps["9"], "native") == "応援するよ"
    anilist.apply_media(a, {"externalLinks": [{"site": "Netflix", "url": "https://netflix.com/x", "type": "STREAMING"},
                                              {"site": "Twitter", "url": "https://x.com/y", "type": "SOCIAL"}]})
    assert a.streaming == [{"site": "Netflix", "url": "https://netflix.com/x"}]


def test_older_entries_refetch_once_for_new_fields():
    from rinne import anilist
    from rinne.models import META_VERSION
    a = show(1, anilist_id=5, title_native="x", meta_version=1)
    assert a.needs_enrichment
    anilist.apply_media(a, {"id": 5, "title": {"native": "x"}, "externalLinks": []})
    assert a.meta_version == META_VERSION and not a.needs_enrichment


def test_paused_show_is_not_scheduled():
    st = make_state(show(1, status=WATCHING, paused=True), show(2, status=WATCHING), daily_episodes=[2] * 7)
    plan = scheduler.build_week(st, WEEK_START)
    assert {i.mal_id for i in plan.items} == {2}
    assert [a.mal_id for a in scheduler.current_rotation(st.library, include_paused=True)] == [1, 2] or \
        {a.mal_id for a in scheduler.current_rotation(st.library, include_paused=True)} == {1, 2}


def test_pinned_show_gets_an_episode_every_day():
    st = make_state(*(show(i, status=WATCHING, episodes_total=50) for i in range(1, 5)),
                    show(9, status=WATCHING, episodes_total=50, pinned=True), daily_episodes=[1] * 7)
    plan = scheduler.build_week(st, WEEK_START)
    assert all([i.mal_id for i in plan.for_day(d)] == [9] for d in range(7))


def test_per_show_pace():
    st = make_state(show(1, status=WATCHING, episodes_total=50, pace=1), show(2, status=WATCHING, episodes_total=50),
                    daily_episodes=[6] * 7, max_eps_per_show_per_day=2)
    monday = [i.mal_id for i in scheduler.build_week(st, WEEK_START).for_day(0)]
    assert monday.count(1) == 1 and monday.count(2) == 5  # pace holds even when filling the day


def test_catch_up_prioritises_airing_show_you_are_behind_on():
    behind = show(1, status=WATCHING, episodes_total=12, episodes_watched=0,
                  airing_status=CURRENTLY_AIRING, aired_from="2026-08-01")  # ~8 episodes out
    st = make_state(show(2, status=WATCHING, episodes_total=50), show(3, status=WATCHING, episodes_total=50),
                    behind, daily_episodes=[3] * 7, max_eps_per_show_per_day=2)
    # Never watched: no catch-up, it just takes turns (it used to fill whole days).
    assert [i.mal_id for i in scheduler.build_week(st, WEEK_START).for_day(0)].count(1) <= 1
    st.history = [{"d": (WEEK_START - timedelta(days=3)).isoformat(), "m": 1, "e": 0, "min": 24}]
    monday = [i.mal_id for i in scheduler.build_week(st, WEEK_START).for_day(0)]
    assert monday.count(1) == 3  # watched lately: first in line, cap + 1
    st.settings.catch_up_airing = False
    assert [i.mal_id for i in scheduler.build_week(st, WEEK_START).for_day(0)].count(1) <= 2


def test_move_show_to_another_day_survives_replans():
    st = make_state(show(1, status=WATCHING, episodes_total=50, title="A"),
                    show(2, status=WATCHING, episodes_total=50, title="B"), daily_episodes=[2] * 7,
                    max_eps_per_show_per_day=1)
    scheduler.replan(st, WEEK_START)
    tue = WEEK_START + __import__("datetime").timedelta(days=1)
    wed = WEEK_START + __import__("datetime").timedelta(days=2)
    scheduler.move_show(st, 1, tue, wed, WEEK_START)
    assert [i.mal_id for i in st.week.for_day(1)] == [2, 2]  # B fills Tuesday
    assert [i.mal_id for i in st.week.for_day(2)].count(1) == 2  # A's Tuesday episode moved here
    scheduler.replan(st, WEEK_START)  # e.g. after ticking something
    assert 1 not in [i.mal_id for i in st.week.for_day(1)]


def test_manual_day_order_and_pruning():
    st = make_state(show(1, status=WATCHING, episodes_total=12, episodes_watched=10),  # fewest left
                    show(2, status=WATCHING, episodes_total=50), daily_episodes=[2] * 7, max_eps_per_show_per_day=1)
    scheduler.replan(st, WEEK_START)
    assert st.week.for_day(0)[0].mal_id == 1
    scheduler.reorder_day(st, WEEK_START, [2, 1], WEEK_START)
    assert [i.mal_id for i in st.week.for_day(0)] == [2, 1]
    later = WEEK_START + __import__("datetime").timedelta(days=3)
    scheduler.prune_overrides(st, later)
    assert st.day_order == {}


def test_calendar_export():
    from rinne import calendar_export
    st = make_state(show(1, status=WATCHING, title="Ao no Hako", episodes_total=50,
                         streaming=[{"site": "Netflix", "url": "https://n/x"}]),
                    daily_episodes=[2] * 7)
    scheduler.replan(st, WEEK_START)
    ics = calendar_export.build_ics(st)
    assert ics.startswith("BEGIN:VCALENDAR\r\n") and ics.endswith("END:VCALENDAR\r\n")
    assert ics.count("BEGIN:VEVENT") == 7 and "DTSTART;VALUE=DATE:20260921" in ics
    assert "SUMMARY:Ao no Hako — Ep 1–2" in ics and "UID:2026-09-21-1@rinne" in ics
    assert all(len(line.encode()) <= 75 for line in ics.split("\r\n"))
    assert "Netflix" in ics.replace("\r\n ", "")


def test_announced_sequels(monkeypatch):
    from rinne import anilist, announcements
    lib = lib_of(show(1, status=COMPLETED, relations={"sequel": [2]}), show(3, status=PLAN_TO_WATCH, relations={"sequel": [4]}),
                 show(5, status=COMPLETED, relations={"sequel": [6]}), show(6, status=PLAN_TO_WATCH))
    assert announcements.sequel_candidates(lib) == {2: lib[1]}  # PTW parents and listed sequels skipped
    monkeypatch.setattr(anilist, "_read_cache", lambda *a: None)
    monkeypatch.setattr(anilist, "_write_cache", lambda *a: None)
    monkeypatch.setattr(anilist, "query", lambda q, v: {"Page": {"media": [
        {"idMal": 2, "status": "RELEASING", "title": {"romaji": "S2"}, "startDate": {"year": 2026}}]}})
    res = announcements.check(lib)
    assert [r["mal_id"] for r in res] == [2] and res[0]["after"] is lib[1]
    assert announcements.premiered(res, {2: "NOT_YET_RELEASED"}) == res
    assert announcements.premiered(res, {2: "RELEASING"}) == []


def test_watch_history_and_stats():
    from datetime import timedelta as td
    from rinne import stats
    a = show(1, status=WATCHING, episodes_total=24, genres=["Drama", "Sports"], episode_minutes=24)
    b = show(2, status=COMPLETED, episodes_total=12, episodes_watched=12, genres=["Drama"], finished_on="2026-09-20")
    st = make_state(a, b, show(3, status=DROPPED))
    day = date(2026, 9, 21)  # a Monday
    for k, eps in enumerate([2, 1, 0, 3]):  # Mon, Tue, (Wed off), Thu
        scheduler.set_progress(st, a, a.episodes_watched + eps, day + td(days=k))
    assert len(st.history) == 6 and st.history[-1] == {"d": "2026-09-24", "m": 1, "e": 6, "min": 24}
    scheduler.set_progress(st, a, 5, day + td(days=3))  # unticked one
    assert len(st.history) == 5 and all(h["e"] <= 5 for h in st.history)
    s = stats.compute(st, day + td(days=3))
    assert s.week_episodes == 5 and s.week_minutes == 120
    assert s.streak == 1 and s.best_streak == 2  # Thu only (Wed was off); Mon–Tue best
    assert s.weekly[-1] == (WEEK_START, 5) and len(s.weekly) == 12 and len(s.daily) == 30
    assert s.genres[0] == ("Drama", 17) and s.completion_rate == 0.5
    assert s.total_episodes == 17 and s.finished_this_week == ["Show 2"]
    assert "5 episodes this week (2h 00m)" in stats.recap_text(s)


def test_anilist_user_list_import(monkeypatch):
    from rinne import anilist, mal
    monkeypatch.setattr(anilist, "_write_cache", lambda *a: None)
    def media(i, mal_id, title):
        return {"id": i, "idMal": mal_id, "title": {"romaji": title, "english": title + " EN"}, "episodes": 12}
    monkeypatch.setattr(anilist, "query", lambda q, v, **kw: {"MediaListCollection": {"lists": [
        {"entries": [{"status": "CURRENT", "progress": 4, "score": 8, "priority": 3, "media": media(10, 1, "A")},
                     {"status": "COMPLETED", "progress": 0, "score": 9, "priority": 0, "media": media(11, 2, "B")},
                     {"status": "PLANNING", "progress": 0, "score": 0, "priority": 0, "media": media(12, None, "No MAL")}]},
        {"entries": [{"status": "CURRENT", "progress": 4, "score": 8, "priority": 0, "media": media(10, 1, "A")}]},
    ]}})
    entries, skipped = anilist.fetch_user_list("someone")
    assert skipped == 1 and [(a.mal_id, a.status, a.episodes_watched) for a in entries] == \
        [(1, WATCHING, 4), (2, COMPLETED, 12)]
    assert entries[0].priority == 2 and entries[0].user_score == 8 and entries[0].enriched
    assert entries[0].title_english == "A EN" and entries[0].anilist_id == 10

    def private(q, v, **kw):
        raise anilist.AniListError("Private User")
    monkeypatch.setattr(anilist, "query", private)
    with pytest.raises(mal.ImportError_, match="private"):
        anilist.fetch_user_list("someone")


def test_sync_change_detection_and_push(monkeypatch):
    import time as _time
    from rinne import sync
    a, b = show(1, status=WATCHING, episodes_watched=3, anilist_id=11), show(2, status=COMPLETED, anilist_id=12)
    lib = lib_of(a, b)
    synced = sync.baseline(lib)
    assert sync.pending_changes(lib, synced) == []
    a.episodes_watched = 4
    assert sync.pending_changes(lib, synced) == [a]

    sent = []
    monkeypatch.setattr(sync, "mal_push", lambda tokens, x: sent.append(("mal", x.mal_id, tokens["access_token"])))
    monkeypatch.setattr(sync, "anilist_push", lambda token, x: sent.append(("anilist", x.mal_id, token)))
    monkeypatch.setattr(sync, "mal_refresh", lambda cid, t: {"access_token": "new", "refresh_token": "r",
                                                             "expires_at": _time.time() + 3600})
    res = sync.push_all([a], "cid", {"access_token": "old", "refresh_token": "r", "expires_at": 0}, "al-token")
    assert sent == [("mal", 1, "new"), ("anilist", 1, "al-token")]
    assert res["mal"] == [1] and res["anilist"] == [1] and res["mal_tokens"]["access_token"] == "new"

    def expired(*_):
        raise sync.AuthExpired("nope")
    monkeypatch.setattr(sync, "anilist_push", expired)
    res = sync.push_all([a], "cid", None, "bad")
    assert res["expired"] == ["anilist"] and res["anilist"] == []


def test_mal_signin_local_redirect(monkeypatch):
    """The local callback server captures the code; the token exchange uses the PKCE verifier."""
    import threading, urllib.parse, urllib.request as ur
    from rinne import sync
    seen = {}

    def fake_browser(url):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        seen["challenge"] = q["code_challenge"][0]
        cb = f"{q['redirect_uri'][0]}?code=abc&state={q['state'][0]}"
        threading.Timer(0.3, lambda: ur.urlopen(cb.replace("localhost", "127.0.0.1"), timeout=5).read()).start()
        return True

    def fake_request(url, data=None, method="GET", token=""):
        seen["exchange"] = data
        return {"access_token": "AT", "refresh_token": "RT", "expires_in": 3600}

    monkeypatch.setattr(sync, "_request", fake_request)
    tokens = sync.mal_authorize("cid", timeout=10, open_browser=fake_browser)
    assert tokens["access_token"] == "AT" and tokens["expires_at"] > 0
    assert seen["exchange"]["code"] == "abc" and seen["exchange"]["code_verifier"] == seen["challenge"]


# --------------------------------------------------------------------------- translations


def test_translations_load_fall_back_and_reset(tmp_path, monkeypatch):
    import json

    from rinne import i18n
    (tmp_path / "es.json").write_text(json.dumps({"_language": "Español", "Your Week": "Tu semana",
                                                  "Library": ""}), encoding="utf-8")
    monkeypatch.setattr(i18n, "LOCALE_DIR", tmp_path)
    try:
        assert i18n.available() == {"en": "English", "es": "Español"}
        assert i18n.set_language("es_MX") == "es"  # region falls back to the language
        assert i18n._("Your Week") == "Tu semana"
        assert i18n._("Library") == "Library"  # empty entry → English
        assert i18n._("Stats") == "Stats"  # missing entry → English
        monkeypatch.setenv("LC_ALL", "es_ES.UTF-8")
        assert i18n.set_language("auto") == "es"
        assert i18n.set_language("fr") == "en"
        assert i18n._("Your Week") == "Your Week"
    finally:
        i18n.set_language("en")


def test_translation_template_is_up_to_date():
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    result = subprocess.run([sys.executable, str(root / "tools" / "extract_strings.py"), "--check"],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout


def test_update_check_knows_who_updates_packaged_copies(monkeypatch):
    from rinne import updates
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.setattr(updates.Path, "exists", lambda self: False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert updates.managed_by() == ""  # AppImage / Windows exe: Rinne checks GitHub itself
    monkeypatch.setenv("FLATPAK_ID", "io.github.zodchisama.rinne")
    assert updates.managed_by() == "Flatpak"


def test_connected_mal_import_uses_the_sign_in_token(monkeypatch):
    seen = {}

    def fake_get(url, headers=None, retries=3):
        seen["url"], seen["headers"] = url, headers
        return {"data": [], "paging": {}}
    monkeypatch.setattr(mal, "_get_json", fake_get)
    mal.fetch_mal_list("@me", "cid", token="tok")
    assert "/users/%40me/animelist" in seen["url"] or "/users/@me/animelist" in seen["url"]
    assert seen["headers"] == {"Authorization": "Bearer tok"}  # private lists work too


# --------------------------------------------------------------------------- Shikimori


def test_shikimori_import_pages_maps_statuses_and_keeps_russian_titles(monkeypatch):
    from rinne import shikimori
    monkeypatch.setattr(shikimori, "PAGE", 2)
    pages = {
        1: [{"status": "watching", "episodes": 3, "score": 8,
             "anime": {"id": 52991, "name": "Sousou no Frieren", "russian": "Провожающая в последний путь Фрирен",
                       "kind": "tv", "episodes": 28, "status": "released", "aired_on": "2023-09-29"}},
            {"status": "planned", "episodes": 0, "score": 0,
             "anime": {"id": 21, "name": "One Piece", "russian": "Ван-Пис", "kind": "tv", "episodes": 0,
                       "status": "ongoing"}},
            {"status": "rewatching", "episodes": 1, "score": 9,  # the extra one: there's a next page
             "anime": {"id": 1, "name": "Cowboy Bebop", "russian": "Ковбой Бибоп", "kind": "tv", "episodes": 26,
                       "status": "released"}}],
        2: [{"status": "rewatching", "episodes": 1, "score": 9,
             "anime": {"id": 1, "name": "Cowboy Bebop", "russian": "Ковбой Бибоп", "kind": "tv", "episodes": 26,
                       "status": "released"}}],
    }
    monkeypatch.setattr(shikimori, "_get", lambda path, params, token="": pages[params["page"]])
    entries = {a.mal_id: a for a in shikimori.fetch_user_list("someone")}
    assert set(entries) == {52991, 21, 1}
    f = entries[52991]
    assert (f.status, f.episodes_watched, f.episodes_total, f.user_score, f.media_type) == (WATCHING, 3, 28, 8, "TV")
    assert f.title_ru == "Провожающая в последний путь Фрирен" and f.airing_status == FINISHED_AIRING
    assert entries[21].status == PLAN_TO_WATCH and entries[21].airing_status == CURRENTLY_AIRING
    assert entries[1].status == WATCHING  # rewatching counts as watching


def test_russian_titles_are_cached_and_used_when_chosen(tmp_path, monkeypatch):
    from rinne import models, shikimori
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    calls = []

    def fake_get(path, params):
        calls.append(params["ids"])
        return [{"id": 1, "russian": "Ковбой Бибоп"}]
    monkeypatch.setattr(shikimori, "_get", fake_get)
    assert shikimori.russian_titles([1, 2]) == {1: "Ковбой Бибоп", 2: ""}
    assert shikimori.russian_titles([1, 2]) == {1: "Ковбой Бибоп", 2: ""} and calls == ["1,2"]  # cached
    lib = {1: show(1, "Cowboy Bebop", title_romaji="Cowboy Bebop"), 2: show(2, "Other", title_romaji="Other")}
    assert shikimori.apply_russian(lib, {1: "Ковбой Бибоп", 2: ""}) == 1
    monkeypatch.setattr(models, "title_language", models.RUSSIAN)
    assert lib[1].name == "Ковбой Бибоп" and lib[2].name == "Other"  # no Russian title: romaji
    assert "Ковбой Бибоп" in lib[1].all_titles()  # search finds it in Russian too
    old = {1: show(1, "Cowboy Bebop")}
    mal.merge_import(old, [show(1, "Cowboy Bebop", title_ru="Ковбой Бибоп")])
    assert old[1].title_ru == "Ковбой Бибоп"


def test_after_pull_keeps_newer_local_changes_pending_and_never_pushes_other_shows():
    from rinne import sync
    lib = {1: show(1, status=WATCHING, episodes_watched=5),   # ahead of the account (watched offline)
           2: show(2, status=WATCHING, episodes_watched=7),   # same as the account
           3: show(3, status=PLAN_TO_WATCH)}                  # not on this account at all
    account = [show(1, status=WATCHING, episodes_watched=4), show(2, status=WATCHING, episodes_watched=7)]
    base = sync.after_pull(lib, account, previous={})
    assert [a.mal_id for a in sync.pending_changes(lib, base)] == [1]
    base = sync.after_pull(lib, account, previous={3: ["watching", 1, 0]})
    assert base[3] == ["watching", 1, 0]  # an earlier baseline for an off-account show is kept


def test_russian_plural_forms_and_dates():
    from rinne import i18n
    try:
        assert i18n.set_language("ru") == "ru"
        assert [i18n._n("{n} episode", "{n} episodes", k) for k in (1, 3, 5, 21)] == \
            ["1 серия", "3 серии", "5 серий", "21 серия"]
        assert i18n.strftime(date(2026, 10, 7), "%d %B") == "07 октября"  # a month with a day: genitive
        assert i18n.strftime(date(2026, 10, 7), "%a") == "Ср"
    finally:
        i18n.set_language("en")


def test_shikimori_signin_push_and_refresh(monkeypatch):
    """Sign-in through the local redirect with the client secret, then create-or-update entries."""
    import threading, time as _time, urllib.parse, urllib.request as ur
    from rinne import sync
    calls = []

    def fake_browser(url):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        assert q["scope"] == ["user_rates"] and q["redirect_uri"] == [sync.SHIKIMORI_REDIRECT]
        cb = f"{q['redirect_uri'][0]}?code=xyz&state={q['state'][0]}"
        threading.Timer(0.3, lambda: ur.urlopen(cb.replace("localhost", "127.0.0.1"), timeout=5).read()).start()
        return True

    entries = {}  # target_id -> rate id on the "server"

    def fake_shiki(path, data=None, method="GET", token="", form=False):
        calls.append((method, path.split("?")[0], data))
        if path == "/oauth/token":
            return {"access_token": "AT2" if data["grant_type"] == "refresh_token" else "AT",
                    "refresh_token": "RT", "expires_in": 86400}
        if path.startswith("/api/v2/user_rates?"):
            target = int(urllib.parse.parse_qs(path.split("?")[1])["target_id"][0])
            return [{"id": entries[target]}] if target in entries else []
        if path == "/api/v2/user_rates" and method == "POST":
            entries[data["user_rate"]["target_id"]] = 900
            return {"id": 900}
        return {}

    monkeypatch.setattr(sync, "_shiki", fake_shiki)
    tokens = sync.shikimori_authorize("cid", "secret", timeout=10, open_browser=fake_browser)
    assert tokens["access_token"] == "AT"
    exchange = next(c[2] for c in calls if c[1] == "/oauth/token")
    assert exchange["code"] == "xyz" and exchange["client_secret"] == "secret"

    a = show(52991, status=PLAN_TO_WATCH, episodes_watched=0)
    sync.shikimori_push(tokens, 7, a)  # not on the list yet: created
    a.status, a.episodes_watched, a.user_score = WATCHING, 3, 9
    sync.shikimori_push(tokens, 7, a)  # now updated in place
    writes = [(m, p, d) for m, p, d in calls if m in ("POST", "PATCH") and p != "/oauth/token"]
    assert writes[0][0] == "POST" and writes[0][2]["user_rate"]["status"] == "planned"
    assert writes[0][2]["user_rate"]["target_type"] == "Anime" and writes[0][2]["user_rate"]["user_id"] == 7
    assert writes[1] == ("PATCH", "/api/v2/user_rates/900",
                         {"user_rate": {"status": "watching", "episodes": 3, "score": 9}})

    # An expired day-long token is refreshed during a sync run, and the new one handed back.
    old = {"access_token": "AT", "refresh_token": "RT", "expires_at": _time.time() - 10}
    res = sync.push_all([a], "", None, None, {"client_id": "cid", "client_secret": "secret",
                                             "tokens": old, "user_id": 7})
    assert res["shikimori"] == [52991] and res["shikimori_tokens"]["access_token"] == "AT2"


def test_pull_applies_only_what_changed_on_that_account():
    """A stale Dropped on one account doesn't undo watching the show through another."""
    from rinne import sync
    lib = {1: show(1, status=WATCHING, episodes_watched=5)}
    mal_baseline = {1: ["dropped", 2, 0]}  # what Rinne last saw on MAL, years ago
    mal_now = [show(1, status=DROPPED, episodes_watched=2)]  # MAL still says that
    assert sync.changed_on_account(mal_now, mal_baseline) == []  # nothing changed there: not applied
    base = sync.after_pull(lib, mal_now, mal_baseline)
    assert [a.mal_id for a in sync.pending_changes(lib, base)] == [1]  # Rinne's Watching is sent to MAL
    mal_now[0].episodes_watched = 3  # but a real edit on MAL since then is applied
    assert sync.changed_on_account(mal_now, mal_baseline) == mal_now
    assert sync.changed_on_account([show(2)], mal_baseline)[0].mal_id == 2  # new on the account: applied


def test_in_app_update_picks_verifies_and_swaps(tmp_path, monkeypatch):
    import hashlib, io
    from rinne import updates
    rel = {"version": "9.0.0", "assets": [
        {"name": "Rinne-9.0.0-x86_64.AppImage", "url": "https://x/a", "size": 5, "digest": ""},
        {"name": "Rinne-9.0.0-x86_64.AppImage.zsync", "url": "https://x/z", "size": 1, "digest": ""},
        {"name": "Rinne-Setup-9.0.0.exe", "url": "https://x/s", "size": 1, "digest": ""},
        {"name": "Rinne-Portable-9.0.0.exe", "url": "https://x/p", "size": 1, "digest": ""}]}
    assert updates.pick_asset(rel, "appimage")["url"] == "https://x/a"
    assert updates.pick_asset(rel, "windows-installer")["url"] == "https://x/s"
    assert updates.pick_asset(rel, "windows-portable")["url"] == "https://x/p"
    assert updates.pick_asset(rel, "") is None  # source installs open the release page

    payload = b"NEWAI"

    class Resp(io.BytesIO):
        headers = {"Content-Length": str(len(payload))}
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(updates.urllib.request, "urlopen", lambda req, timeout=60: Resp(payload))
    good = dict(rel["assets"][0], digest="sha256:" + hashlib.sha256(payload).hexdigest())
    path = updates.download(good)
    assert path.read_bytes() == payload
    with pytest.raises(OSError):  # a tampered or broken download is refused
        updates.download(dict(good, digest="sha256:" + "0" * 64))

    current = tmp_path / "Rinne.AppImage"
    current.write_bytes(b"OLD")
    monkeypatch.setenv("APPIMAGE", str(current))
    monkeypatch.setattr(updates, "managed_by", lambda: "")
    assert updates.install_kind() == "appimage"
    assert updates.apply_update("appimage", path) == [str(current)]
    assert current.read_bytes() == payload  # same path, so app-menu entries keep working
    if sys.platform != "win32":
        assert current.stat().st_mode & 0o111  # and executable


def test_ticking_a_later_day_leaves_the_rest_of_the_plan_alone():
    """Ticking Friday's episode used to reshuffle Friday and Saturday (the shows on them changed)."""
    st = make_state(show(1, status=WATCHING, episodes_total=50), show(2, status=WATCHING, episodes_total=50),
                    show(3, status=WATCHING, episodes_total=50), daily_episodes=[3] * 7)
    wednesday = WEEK_START + timedelta(days=3)
    scheduler.replan(st, wednesday)
    before = [(i.day, i.mal_id, i.episode) for i in st.week.items]
    friday = next(i for i in st.week.items if i.day == 5)
    scheduler.toggle_item(st, friday, wednesday)
    assert [(i.day, i.mal_id, i.episode) for i in st.week.items] == before
    assert friday.done


# --------------------------------------------------------------------------- build my Watching list


def test_lineup_fills_watching_to_size_and_holds_the_rest():
    from rinne import lineup
    lib = {a.mal_id: a for a in [
        show(1, status=WATCHING, episodes_watched=10, mean_score=8.0),  # far in: stays
        show(2, status=WATCHING, mean_score=5.0),  # barely started, low score: held
        show(3, status=WATCHING, pinned=True, mean_score=4.0),  # pinned: always stays
        show(4, status=WATCHING, paused=True),  # paused: left alone
        show(5, status=PLAN_TO_WATCH, mean_score=9.0),
        show(6, status=ON_HOLD, episodes_watched=4, mean_score=8.5),
        show(7, status=PLAN_TO_WATCH, mean_score=6.0),
        show(8, status=PLAN_TO_WATCH, mean_score=9.5, excluded=True),
    ]}
    lu = lineup.build(lib, 4, today=date(2026, 7, 1))
    assert {s.anime.mal_id for s in lu.picks} == {1, 3, 5, 6}
    assert [a.mal_id for a in lu.hold] == [2]
    assert {a.mal_id for a in lu.start} == {5, 6}
    assert [a.mal_id for a in lu.untouched] == [4]
    lineup.apply(lu, date(2026, 7, 1))
    assert [a.mal_id for a in lib.values() if a.status == WATCHING] == [1, 3, 4, 5, 6]
    assert lib[2].status == ON_HOLD
    assert lib[5].origin["kind"] == "lineup" and lib[5].started_on == "2026-07-01"


def test_lineup_airing_split():
    from rinne import lineup
    lib = {i: show(i, status=PLAN_TO_WATCH, mean_score=9.0, airing_status=CURRENTLY_AIRING,
                   aired_from="2026-01-01") for i in range(1, 6)}
    lib.update({i: show(i, status=PLAN_TO_WATCH, mean_score=7.0) for i in range(10, 16)})
    today = date(2026, 7, 1)
    auto = lineup.build(lib, 5, today=today)  # ~40% airing even though airing shows score higher
    assert sum(lineup.is_airing(s.anime) for s in auto.picks) == 2
    manual = lineup.build(lib, 5, airing=4, today=today)
    assert sum(lineup.is_airing(s.anime) for s in manual.picks) == 4
    none = lineup.build(lib, 5, airing=0, today=today)
    assert not any(lineup.is_airing(s.anime) for s in none.picks)


def test_seasonal_picks_favour_horror_in_october():
    from rinne import lineup, seasonal
    lib = {1: show(1, status=PLAN_TO_WATCH, genres=["Horror", "Supernatural"], mean_score=7.0),
           2: show(2, status=PLAN_TO_WATCH, genres=["Sports"], mean_score=7.5)}
    assert seasonal.mood(date(2026, 10, 15)).name == "Halloween"
    assert [s.anime.mal_id for s in lineup.build(lib, 1, today=date(2026, 10, 15)).picks] == [1]
    assert [s.anime.mal_id for s in lineup.build(lib, 1, today=date(2026, 7, 15)).picks] == [2]
    assert [s.anime.mal_id for s in lineup.build(lib, 1, season=False, today=date(2026, 10, 15)).picks] == [2]


def test_replanning_never_puts_an_episode_before_one_ticked_early():
    """Monster: 36 ticked early on Friday, then a replan put 37 on Thursday, ahead of it."""
    st = make_state(show(1, status=WATCHING, episodes_total=74, episodes_watched=34),
                    show(2, status=WATCHING, episodes_total=50), daily_episodes=[2] * 7)
    sunday = WEEK_START
    scheduler.replan(st, sunday)
    thursday = sunday + timedelta(days=4)
    friday_ep = next(i for i in st.week.items if i.mal_id == 1 and i.day == 5)
    scheduler.toggle_item(st, friday_ep, thursday)  # watched ahead
    scheduler.replan(st, thursday, rebuild_today=True)  # any replan (a day's amount changed…)
    eps = sorted((i.day, i.episode) for i in st.week.items if i.mal_id == 1)
    assert [e for _d, e in eps] == sorted(e for _d, e in eps)  # day order follows episode order
    later = [d for d, e in eps if e > friday_ep.episode]
    assert all(d >= 5 for d in later)


def test_lineup_never_starts_a_sequel_early_or_fills_airing_slots_with_bad_picks():
    """Oct 15: four airing slots went to airing sequels whose earlier seasons were unfinished,
    and Ao no Hako (9 episodes in) was put On Hold to make room."""
    from rinne import lineup
    air = {"airing_status": CURRENTLY_AIRING, "aired_from": "2026-10-01"}
    lib = {a.mal_id: a for a in [
        show(1, "Ao no Hako", status=WATCHING, episodes_total=25, episodes_watched=9, mean_score=7.5),
        show(2, "Ao no Hako S2", status=PLAN_TO_WATCH, mean_score=8.5, relations={"prequel": [1]}, **air),
        show(3, "Kusuriya S2", status=WATCHING, episodes_total=24, episodes_watched=2),
        show(4, "Kusuriya S3", status=PLAN_TO_WATCH, mean_score=8.8, relations={"prequel": [3]}, **air),
        show(5, "Unrelated airing", status=PLAN_TO_WATCH, mean_score=8.0, **air),
        *[show(10 + i, status=PLAN_TO_WATCH, mean_score=8.0) for i in range(6)],
    ]}
    lu = lineup.build(lib, 5, today=date(2026, 10, 15))
    picked = {s.anime.mal_id for s in lu.picks}
    assert {1, 3} <= picked  # shows you're partway through stay
    assert not picked & {2, 4}  # season 2 never before season 1
    manual = {s.anime.mal_id for s in lineup.build(lib, 5, airing=1, today=date(2026, 10, 15)).picks}
    assert 5 in manual and not manual & {2, 4}  # an airing slot you asked for goes to a fine airing show


def test_halloween_theme_once_a_year_and_your_theme_back_after():
    from rinne.gui import theme
    s = Settings(theme="yotsuba")
    theme.seasonal_switch(s, date(2026, 10, 3))
    assert s.theme == "halloween"
    s.theme = "dark"  # switched away: not forced again this year
    theme.seasonal_switch(s, date(2026, 10, 20))
    assert s.theme == "dark"
    s.theme = "halloween"
    theme.seasonal_switch(s, date(2026, 11, 1))
    assert s.theme == "yotsuba"  # season over: the theme you had before
    theme.seasonal_switch(s, date(2027, 10, 1))
    assert s.theme == "halloween" and s.theme_before_season == "yotsuba"
    assert "halloween" not in theme.available_themes("midnight", date(2026, 11, 2))


# --------------------------------------------------------------------------- overtime


def _week_with_gaps():
    """Sunday done, Monday and Tuesday left unfinished, nothing after (a week about to end)."""
    st = make_state(show(1, status=WATCHING, episodes_total=50), show(2, status=WATCHING, episodes_total=50),
                    daily_episodes=[1] * 7)
    scheduler.replan(st, WEEK_START)
    for it in st.week.items:  # every day but Monday and Tuesday ticked off
        it.done = it.day not in (1, 2)
    scheduler.update_day_log(st)
    return st


def test_overtime_gives_twelve_hours_to_save_unfinished_days():
    from datetime import datetime
    st = _week_with_gaps()
    sunday = WEEK_START + timedelta(days=7)
    scheduler.replan(st, sunday, now=datetime.combine(sunday, datetime.min.time()))
    assert scheduler.overtime_days(st) == [1, 2]
    assert st.overtime_until == f"{(sunday + timedelta(days=1)).isoformat()}T00:00"  # all of Sunday
    # The whole week as it was at midnight: finished days too, still "done" (not "saved").
    assert {i.day for i in st.overtime.items} == set(range(7))
    assert sum(i.done for i in st.overtime.items) == 5 and st.day_log[WEEK_START.isoformat()] == "done"
    mon, tue = (WEEK_START + timedelta(days=d) for d in (1, 2))
    assert mon.isoformat() not in st.day_log  # not failed yet
    # Overtime's episodes are its own: the new week comes after them (no copy to tick twice).
    leftover = {(i.mal_id, i.episode) for i in st.overtime.items if not i.done}
    assert not leftover & {(i.mal_id, i.episode) for i in st.week.items}
    # Finish Monday in overtime: saved.
    scheduler.toggle_item(st, st.overtime.for_day(1)[0], sunday)
    assert st.day_log[mon.isoformat()] == "saved"
    tuesday = next((i.mal_id, i.episode) for i in st.overtime.items if i.day == 2)
    # Noon: Tuesday fails, overtime ends, and its episode goes back into the plan.
    scheduler.replan(st, sunday, now=datetime.combine(sunday, datetime.min.time()) + timedelta(hours=24))
    assert st.overtime is None and st.day_log[tue.isoformat()] == "failed"
    nxt = (tuesday[0], st.library[tuesday[0]].episodes_watched + 1)
    assert nxt in {(i.mal_id, i.episode) for i in st.week.items}  # carries on from where you are


def test_no_overtime_without_a_completed_day_or_once_sunday_is_over():
    from datetime import datetime
    st = make_state(show(1, status=WATCHING, episodes_total=50), daily_episodes=[1] * 7)
    scheduler.replan(st, WEEK_START)  # nothing ticked all week
    sunday = WEEK_START + timedelta(days=7)
    scheduler.replan(st, sunday, now=datetime.combine(sunday, datetime.min.time()))
    assert st.overtime is None and list(st.day_log.values()).count("failed") == 7
    late = _week_with_gaps()  # earned it, but the app wasn't opened until Monday
    monday = sunday + timedelta(days=1)
    scheduler.replan(late, monday, now=datetime.combine(monday, datetime.min.time()) + timedelta(hours=9))
    assert late.overtime is None and late.day_log[(WEEK_START + timedelta(days=1)).isoformat()] == "failed"


def test_overtime_survives_saving_and_loading(tmp_path, monkeypatch):
    from datetime import datetime
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    st = _week_with_gaps()
    sunday = WEEK_START + timedelta(days=7)
    scheduler.replan(st, sunday, now=datetime.combine(sunday, datetime.min.time()))
    save_state(st)
    back = load_state()
    assert scheduler.overtime_days(back) == [1, 2] and back.overtime_until == st.overtime_until


def test_a_show_anilist_doesnt_have_isnt_retried_as_a_sync_error():
    """A fan anime only on MAL failed every AniList sync ("has no AniList id yet") forever."""
    from rinne import sync
    fan = show(30547, "Touhou fan anime", status=COMPLETED, anilist_id=0, enriched=True)
    loading = show(2, "Details not loaded", status=WATCHING, anilist_id=0, enriched=False)
    res = sync.push_all({fan.mal_id: fan, loading.mal_id: loading}.values(), "", {}, "token")
    assert res["anilist"] == [30547]  # in sync: nothing to send it to
    assert len(res["errors"]) == 1 and "Details not loaded" in res["errors"][0]  # retried later


def test_overtime_from_the_twelve_hour_rule_gets_the_whole_day():
    from datetime import datetime
    st = _week_with_gaps()
    sunday = WEEK_START + timedelta(days=7)
    scheduler.replan(st, sunday, now=datetime.combine(sunday, datetime.min.time()))
    st.overtime_until = f"{sunday.isoformat()}T12:00"  # saved by Experimental Build v1.1.5.4
    scheduler.extend_overtime(st)
    assert st.overtime_until == f"{(sunday + timedelta(days=1)).isoformat()}T00:00"


def test_a_copy_of_an_overtime_episode_in_the_new_week_is_dropped():
    """Builds v1.1.5.3–5 planned overtime's episodes into the new week too, so ticking one in
    overtime ticked "next Monday" as well."""
    from datetime import datetime

    from rinne.models import ScheduleItem
    st = _week_with_gaps()
    sunday = WEEK_START + timedelta(days=7)
    scheduler.replan(st, sunday, now=datetime.combine(sunday, datetime.min.time()))
    ot_ep = st.overtime.for_day(1)[0]
    st.week.items.append(ScheduleItem(2, ot_ep.mal_id, ot_ep.episode))  # the stale copy
    st.week.items[-1].done = True
    scheduler.replan(st, sunday, now=datetime.combine(sunday, datetime.min.time()) + timedelta(hours=20))
    assert (ot_ep.mal_id, ot_ep.episode) not in {(i.mal_id, i.episode) for i in st.week.items}


def test_todays_plan_stays_put_when_something_else_replans():
    """A status change (or a sync) replanned the whole of today: Saturday's 7th Prince and
    2.5 Dimensional appeared in place of what had been planned."""
    st = make_state(*[show(i, status=WATCHING, episodes_total=50) for i in range(1, 5)], daily_episodes=[2] * 7)
    wednesday = WEEK_START + timedelta(days=3)
    scheduler.replan(st, wednesday)
    today = sorted((i.mal_id, i.episode) for i in st.week.for_day(3))
    other = next(m for m in range(1, 5) if m not in {t[0] for t in today})
    st.library[other].status = ON_HOLD  # not today's show
    scheduler.replan(st, wednesday)
    assert sorted((i.mal_id, i.episode) for i in st.week.for_day(3)) == today
    gone = today[0][0]
    st.library[gone].status = ON_HOLD  # one of today's shows leaves: its place is filled
    scheduler.replan(st, wednesday)
    now = {(i.mal_id, i.episode) for i in st.week.for_day(3)}
    assert today[1] in now and gone not in {m for m, _e in now} and len(now) == 2
    st.settings.daily_episodes = [1] * 7  # changing the plan itself rebuilds today
    scheduler.replan(st, wednesday, rebuild_today=True)
    assert len(st.week.for_day(3)) == 1


def test_stats_show_days_still_open_in_overtime():
    from datetime import datetime

    from rinne import stats
    st = _week_with_gaps()
    sunday = WEEK_START + timedelta(days=7)
    scheduler.replan(st, sunday, now=datetime.combine(sunday, datetime.min.time()))
    s = stats.compute(st, sunday)
    last_week = dict(s.goal_weeks)[WEEK_START]
    assert last_week[1] == last_week[2] == "open" and last_week[0] == "done"


def test_a_reply_that_stalls_is_a_network_error_not_a_crash(monkeypatch):
    """Windows test: "Something went wrong — TimeoutError: The read operation timed out", once per
    show being looked up. A stalled reply raises TimeoutError (not URLError)."""
    import urllib.request

    from rinne import sync
    def stalls(*a, **k):
        raise TimeoutError("The read operation timed out")
    monkeypatch.setattr(urllib.request, "urlopen", stalls)
    monkeypatch.setattr(mal.time, "sleep", lambda s: None)
    with pytest.raises(mal.ImportError_):
        mal._get_json("https://api.jikan.moe/v4/anime/1")
    with pytest.raises(sync.SyncError):
        sync._request("https://example.invalid/")


def test_https_trusts_bundled_certificates(monkeypatch):
    """Windows 11 VM: "certificate verify failed: unable to get local issuer certificate" for
    AniList, because a fresh Windows only has a few root certificates."""
    import ssl
    import urllib.request

    import certifi

    from rinne import net
    installed = {}
    monkeypatch.setattr(urllib.request, "install_opener", lambda o: installed.setdefault("opener", o))
    loaded = []
    real = ssl.SSLContext.load_verify_locations
    monkeypatch.setattr(ssl.SSLContext, "load_verify_locations",
                        lambda self, cafile=None, *a, **k: (loaded.append(cafile), real(self, cafile, *a, **k))[1])
    assert net.use_bundled_certificates()
    assert certifi.where() in loaded and "opener" in installed
    handler = next(h for h in installed["opener"].handlers if isinstance(h, urllib.request.HTTPSHandler))
    assert handler._context.verify_mode == ssl.CERT_REQUIRED  # still verifies, with more roots


def test_halloween_ends_in_november_even_when_picked_by_hand():
    from rinne.gui import theme
    s = Settings(theme="halloween")  # chosen in Settings, so no theme was recorded to go back to
    s.seasonal_theme_shown = "2026-halloween"
    assert not theme.seasonal_switch(s, date(2026, 10, 31))
    assert theme.seasonal_switch(s, date(2026, 11, 1)) and s.theme == "midnight"
    s = Settings(theme="yotsuba")
    theme.seasonal_switch(s, date(2026, 10, 5))
    assert theme.seasonal_switch(s, date(2026, 11, 1)) and s.theme == "yotsuba"
    assert not theme.seasonal_switch(s, date(2026, 11, 2))  # nothing more to do


def test_halloween_is_only_offered_in_october():
    from rinne.gui import theme
    for day in (date(2026, 10, 1), date(2026, 10, 31)):
        assert "halloween" in theme.available_themes(today=day)
    for day in (date(2026, 9, 30), date(2026, 11, 1), date(2027, 1, 15)):
        offered = theme.available_themes("halloween", today=day)  # hidden even if still selected
        assert "halloween" not in offered and "midnight" in offered


def test_shows_you_actually_watch_come_up_more_and_untouched_ones_less():
    """Planned in plain turns, a week mixed every show equally; the ones you watch should come up
    more, and ones you haven't touched in weeks less."""
    st = make_state(*[show(i, status=WATCHING, episodes_total=99, title=f"S{i}") for i in range(1, 6)],
                    daily_episodes=[2] * 7, max_eps_per_show_per_day=1)
    today = WEEK_START
    st.history = ([{"d": (today - timedelta(days=d)).isoformat(), "m": 1, "e": d, "min": 24} for d in range(1, 12)]
                  + [{"d": (today - timedelta(days=4)).isoformat(), "m": 2, "e": 1, "min": 24}])
    count = Counter(i.mal_id for i in scheduler.build_week(st, today).items)
    assert count[1] >= 4 and count[1] > count[2] > count[5]  # favourite most, untouched least
    assert count[5] >= 1  # but still in the mix
    days_1 = sorted(i.day for i in scheduler.build_week(st, today).items if i.mal_id == 1)
    assert len(set(days_1)) == len(days_1)  # the cap still holds: at most one a day
    assert not any(b - a == 1 for a, b in zip(days_1, days_1[1:]))  # and never two days running
    st.settings.follow_habits = False  # off: plain turns again
    plain = Counter(i.mal_id for i in scheduler.build_week(st, today).items)
    assert max(plain.values()) - min(plain.values()) <= 1


def test_episodes_skipped_after_overtime_are_planned_again():
    """2.5 Dimensional was at 14 with episodes 18 and 19 on Sunday and Monday: overtime had held
    15–17, and after it ended they were never planned."""
    from rinne.models import ScheduleItem, WeekPlan
    st = make_state(show(1, status=WATCHING, episodes_total=24, episodes_watched=14), daily_episodes=[1] * 7)
    st.week = WeekPlan(WEEK_START.isoformat(), [ScheduleItem(0, 1, 18), ScheduleItem(1, 1, 19)], calendar=True)
    scheduler.replan(st, WEEK_START + timedelta(days=3))
    eps = [(i.day, i.episode) for i in sorted(st.week.items, key=lambda i: i.day)]
    assert [e for _d, e in eps][:4] == [15, 16, 17, 18] and eps[0] == (0, 15)


def test_pausing_a_show_frees_its_place_on_unfinished_earlier_days():
    """A paused show's unwatched episode kept Monday unfinished for good; now another show fills it."""
    st = make_state(show(1, status=WATCHING, episodes_total=50, title="A"), show(2, status=WATCHING, episodes_total=50,
                    title="B"), show(3, status=WATCHING, episodes_total=50, title="C"),
                    daily_episodes=[2] * 7, max_eps_per_show_per_day=1)
    scheduler.replan(st, WEEK_START)
    monday = st.week.for_day(1)
    paused = monday[0].mal_id
    other = next(i for i in monday if i.mal_id != paused)
    wednesday = WEEK_START + timedelta(days=3)
    st.library[paused].paused = True
    scheduler.replan(st, wednesday, rebuild_today=True)
    new_monday = st.week.for_day(1)
    assert paused not in {i.mal_id for i in new_monday}
    assert len(new_monday) == 2 and other.mal_id in {i.mal_id for i in new_monday}  # refilled, not just shrunk
    for m in {i.mal_id for i in st.week.items}:  # every show's episodes still run in day order
        eps = [i.episode for i in sorted(st.week.items, key=lambda i: i.day) if i.mal_id == m]
        assert eps == sorted(eps) and len(set(eps)) == len(eps)
    st.day_log[(WEEK_START + timedelta(days=2)).isoformat()] = "done"  # settled days aren't touched
    tue = [(i.mal_id, i.episode) for i in st.week.for_day(2)]
    st.library[other.mal_id].paused = True
    scheduler.replan(st, wednesday, rebuild_today=True)
    assert [(i.mal_id, i.episode) for i in st.week.for_day(2)] == tue


# --------------------------------------------------------------------------- watchlist organizer


def _taste_library():
    """You watch B (Action/Fantasy) lately and left A (Romance/Drama) untouched for weeks."""
    today = WEEK_START + timedelta(days=30)
    old = (today - timedelta(days=40)).isoformat()
    shows = [show(1, "A", status=WATCHING, genres=["Romance", "Drama"], started_on=old, episodes_watched=1),
             show(2, "B", status=WATCHING, genres=["Action", "Fantasy"], started_on=old, episodes_watched=6)]
    ptw = [show(10 + i, f"Action {i}", status=PLAN_TO_WATCH, genres=["Action", "Fantasy"], mean_score=7.5)
           for i in range(4)]
    ptw += [show(20 + i, f"Romance {i}", status=PLAN_TO_WATCH, genres=["Romance", "Drama"], mean_score=7.5)
            for i in range(4)]
    ptw += [show(30, "Not out", status=PLAN_TO_WATCH, airing_status=NOT_YET_AIRED, genres=["Action"])]
    st = make_state(*shows, *ptw)
    st.history = [{"d": (today - timedelta(days=d)).isoformat(), "m": 2, "e": d, "min": 24} for d in range(1, 7)]
    return st, today


def test_taste_learns_from_what_you_watch_and_what_you_skip():
    from rinne import organizer
    st, today = _taste_library()
    t = organizer.taste(st, today)
    assert t.genres["Action"] > 0 > t.genres["Romance"]
    assert [a.mal_id for a, _s in t.liked] == [2] and [a.mal_id for a, _s in t.avoided] == [1]


def test_organizer_puts_shows_like_the_ones_you_watch_first_and_others_last():
    from rinne import organizer
    st, today = _taste_library()
    placed = organizer.organize(st, today)
    order = [p.anime.mal_id for p in placed]
    assert set(order[:4]) == {10, 11, 12, 13}  # like B, which you watch
    assert set(order[4:8]) == {20, 21, 22, 23}  # like A, which you skip
    assert placed[-1].anime.mal_id == 30 and placed[-1].level == "unaired"
    assert placed[0].level == "next"
    assert any("B" in t for _p, t in placed[0].suggestion.reasons)  # says why: like B
    bottom = [p for p in placed if p.level == "bottom"]
    assert bottom and all(p.anime.mal_id >= 20 and p.why_remove for p in bottom)
    assert any("A" in r for r in bottom[0].why_remove)  # like A, which you haven't been watching


def test_discover_recommends_new_shows_like_your_favourites():
    from rinne import organizer
    st, today = _taste_library()
    fan = show(100, "Fan favourite", status=PLAN_TO_WATCH, genres=["Action", "Fantasy"], mean_score=8.5)
    sequel = show(101, "Season 2 of something unseen", genres=["Action"], mean_score=9.0,
                  relations={"prequel": [999]})
    owned = show(10, "Already on your list", genres=["Action"])
    unaired = show(102, "Announced", genres=["Action"], airing_status=NOT_YET_AIRED)
    asked = []

    def fetch(ids):
        asked.extend(ids)
        return {2: [(150, fan), (300, sequel), (90, owned), (80, unaired)]}
    picks = organizer.discover(st, fetch, today)
    assert asked == [2]  # only the shows you like are asked about
    assert [s.anime.mal_id for s in picks] == [100]
    assert "B" in picks[0].reasons[0][1]  # recommended by fans of B
    assert organizer.discover(make_state(), fetch, today) == []  # nothing liked yet: nothing to ask


def test_pausing_on_friday_gives_monday_a_new_show_to_finish():
    """Monday had two shows; one episode was watched. On Friday the other show is paused: Monday
    gets a different show in its place, so the day can still be finished (not failed)."""
    st = make_state(show(1, status=WATCHING, episodes_total=50, title="Anime 1"),
                    show(2, status=WATCHING, episodes_total=50, title="Anime 2"),
                    show(3, status=WATCHING, episodes_total=50, title="Anime 3"),
                    daily_episodes=[2] * 7, max_eps_per_show_per_day=1)
    scheduler.replan(st, WEEK_START)
    monday = st.week.for_day(1)
    watched, unwatched = monday[0], monday[1]
    scheduler.toggle_item(st, watched, WEEK_START + timedelta(days=1))
    friday = WEEK_START + timedelta(days=5)
    st.library[unwatched.mal_id].paused = True
    scheduler.replan(st, friday, rebuild_today=True)
    now = st.week.for_day(1)
    assert len(now) == 2 and watched in now and watched.done  # what you watched stays
    other = next(i for i in now if i is not watched)
    assert other.mal_id not in (unwatched.mal_id, watched.mal_id) and not other.done  # a new show to finish
    assert (WEEK_START + timedelta(days=1)).isoformat() not in st.day_log  # not failed: still open
    scheduler.toggle_item(st, other, friday)
    assert st.day_log[(WEEK_START + timedelta(days=1)).isoformat()] == "done"  # and it can be completed


def test_a_paused_show_left_on_an_unfinished_day_is_noticed():
    st = make_state(show(1, status=WATCHING, episodes_total=50), show(2, status=WATCHING, episodes_total=50),
                    daily_episodes=[2] * 7)
    scheduler.replan(st, WEEK_START)
    friday = WEEK_START + timedelta(days=5)
    assert not scheduler.needs_refill(st, friday)
    st.library[1].paused = True  # paused without a replan (e.g. by an older version)
    assert scheduler.needs_refill(st, friday)
    scheduler.replan(st, friday)
    assert not scheduler.needs_refill(st, friday)


def test_anilist_tags_are_kept_with_their_spoiler_flags():
    from rinne import anilist
    a = Anime(mal_id=1, title="Ao no Hako")
    anilist.apply_media(a, {"id": 5, "genres": ["Romance", "Sports"], "tags": [
        {"name": "Badminton", "rank": 91, "category": "Theme-Game-Sport", "isMediaSpoiler": False},
        {"name": "Unrequited Love", "rank": 70, "category": "Theme-Romance", "isMediaSpoiler": False,
         "isGeneralSpoiler": True},
        {"name": "Love Triangle", "rank": 80, "category": "Theme-Romance", "isMediaSpoiler": True},
    ]})
    assert [t["name"] for t in a.tags] == ["Badminton", "Love Triangle", "Unrequited Love"]
    assert [t["spoiler"] for t in a.tags] == [False, True, True]
    assert a.tag_names() == ["Badminton"]
    assert a.tag_names(spoilers=True, min_rank=75) == ["Badminton", "Love Triangle"]
    assert a.genres == ["Romance", "Sports", "Badminton"]  # only safe, strong tags count as genres
    assert a.meta_version == models_meta_version()
    assert Anime(mal_id=2, title="x", anilist_id=5, enriched=True, title_native="x", meta_version=2).needs_enrichment


def models_meta_version():
    from rinne.models import META_VERSION
    return META_VERSION


def test_fcitx_without_its_qt_plugin_falls_back_to_one_that_works(tmp_path, monkeypatch):
    from rinne.gui import input_method_fix
    monkeypatch.setattr(sys, "platform", "linux")
    plugins = tmp_path / "pic"
    plugins.mkdir()
    (plugins / "libibusplatforminputcontextplugin.so").write_text("")
    env = {"QT_IM_MODULE": "fcitx", "WAYLAND_DISPLAY": "wayland-1", "QT_QPA_PLATFORM": "wayland;xcb"}
    assert input_method_fix(env, str(plugins)) == "wayland" and env["QT_IM_MODULE"] == "wayland"
    env = {"QT_IM_MODULE": "fcitx", "QT_QPA_PLATFORM": "xcb", "WAYLAND_DISPLAY": "wayland-1"}
    assert input_method_fix(env, str(plugins)) == "ibus"
    (plugins / "libfcitx5platforminputcontextplugin.so").write_text("")
    env = {"QT_IM_MODULE": "fcitx", "WAYLAND_DISPLAY": "wayland-1"}
    assert input_method_fix(env, str(plugins)) is None and env["QT_IM_MODULE"] == "fcitx"
    assert input_method_fix({"QT_IM_MODULE": "ibus"}, str(plugins)) is None
