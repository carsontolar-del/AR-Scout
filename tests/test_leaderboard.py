import dataclasses

import pytest

from ar_scout import config, db, service


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "settings", dataclasses.replace(config.settings, db_path=tmp_path / "t.db"))


def _artist(name, deezer_id, **metrics):
    artist_id = db.upsert_artist({"name": name, "deezer_id": deezer_id})
    db.add_snapshot(artist_id, metrics)
    return artist_id


def test_audience_platform_filters_on_one_platform(tmp_db):
    _artist("Small YT big Last.fm", 1, **{"lastfm.listeners": 120_000, "youtube.subscribers": 6_000})
    _artist("Small everywhere", 2, **{"lastfm.listeners": 9_000, "youtube.subscribers": 4_000})
    _artist("No YouTube", 3, **{"lastfm.listeners": 9_000})

    names = lambda **kw: {r["name"] for r in service.leaderboard(limit=10, max_audience=20_000, **kw)}
    assert names() == {"Small everywhere", "No YouTube"}
    assert names(audience_platform="youtube") == {"Small YT big Last.fm", "Small everywhere"}
    with pytest.raises(ValueError):
        names(audience_platform="myspace")


def test_rows_carry_tags_link_state_and_coverage(tmp_db):
    artist_id = _artist("Band", 1, **{"lastfm.listeners": 9_000})
    db.watch(artist_id, tags=["uk indie"])
    row = service.leaderboard()[0]
    assert row["tags"] == ["uk indie"]
    assert row["linked"] is False and row["youtube_linked"] is False
    assert row["snapshot_days"] == 1 and row["last_snapshot"]
    assert service.data_health()["unlinked"] == 1


def test_artists_without_growth_history_rank_below_those_with_it(tmp_db):
    from datetime import datetime, timedelta, timezone
    trend = db.upsert_artist({"name": "Has a trend", "deezer_id": 10})
    t0 = datetime.now(timezone.utc) - timedelta(days=10)
    for i in range(11):
        db.add_snapshot(trend, {"deezer.fans": 1_000 + i, "lastfm.listeners": 5_000 + i},
                        taken_at=(t0 + timedelta(days=i)).isoformat())
    # Perfect on everything but momentum: self-released, just released, mid-size.
    new = db.upsert_artist({"name": "Brand new", "deezer_id": 11, "latest_label": "DistroKid",
                            "latest_release": datetime.now(timezone.utc).date().isoformat()})
    db.add_snapshot(new, {"deezer.fans": 1_000, "lastfm.listeners": 5_000, "lastfm.playcount": 200_000})

    rows = service.leaderboard(limit=10)
    by = {r["name"]: r for r in rows}
    assert by["Brand new"]["provisional"] and not by["Has a trend"]["provisional"]
    assert by["Brand new"]["score"] > by["Has a trend"]["score"]
    assert [r["name"] for r in rows] == ["Has a trend", "Brand new"]


def test_bulk_scoring_matches_scoring_one_artist_at_a_time(tmp_db):
    a = _artist("Grower", 1, **{"lastfm.listeners": 9_000, "deezer.fans": 400})
    _artist("Other", 2, **{"lastfm.listeners": 50_000, "youtube.subscribers": 3_000})
    for day, (lf, dz) in enumerate([(9_500, 430), (10_400, 470), (11_800, 520)], start=1):
        db.add_snapshot(a, {"lastfm.listeners": lf, "deezer.fans": dz}, taken_at=f"2026-11-{day + 1:02d}T09:00:00+00:00")
    db.add_snapshot(a, {"lastfm.listeners": 8_000}, taken_at="2026-10-01T09:00:00+00:00")  # older, added later

    histories = db.all_histories()
    for artist in db.all_artists():
        one = service.score_artist(artist)
        bulk = service.score_artist(artist, rows=histories.get(artist["id"], []))
        assert bulk["metrics"] == one["metrics"] and bulk["score"] == one["score"]


def test_simultaneous_requests_score_everyone_once(tmp_db, monkeypatch):
    import threading
    _artist("Band", 1, **{"lastfm.listeners": 9_000})
    runs, real = [], service._score_all
    def slow(*args):
        runs.append(1)
        threading.Event().wait(0.2)  # long enough for the other requests to arrive mid-run
        return real(*args)
    monkeypatch.setattr(service, "_score_all", slow)
    threads = [threading.Thread(target=service.leaderboard) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(runs) == 1
