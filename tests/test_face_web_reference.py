import numpy as np

from seriesai.services.face_web_reference import FaceWebReferenceService, name_score
from test_face_identity import _config, _person, _seed


def _service(tmp_path, key="k", cast=None):
    database, _ = _seed(tmp_path)
    with database.connect() as connection:
        connection.execute("UPDATE series SET title='Demo Show' WHERE series_id='demo'")
        connection.execute("INSERT INTO characters(character_id,series_id,canonical_name) VALUES('ben_001','demo','Ben Bauer')")
    service = FaceWebReferenceService(_config(tmp_path), database)
    service.faces.cluster_series("demo")
    service.settings["tmdb_api_key"] = key
    cast = cast or [("Anna Becker", "Actor A", 0), ("Ben Bauer", "Actor B", 1)]
    service._get_json = lambda url: (
        {"results": [{"id": 1, "name": "Demo Show", "original_name": "Demo Show"}]} if "/search/tv" in url else
        {"cast": [{"name": actor, "profile_path": f"/{i}.jpg", "roles": [{"character": label}]} for label, actor, i in cast]})
    service._download = lambda url: b"img" + url.rsplit("/", 1)[-1].encode()
    service._embed_reference = lambda data: _person(int(data[3:4]))   # "img0.jpg" -> person 0
    return database, service


def test_name_score_matches_first_names_and_swapped_order():
    assert name_score("Anna Becker", "Anna") >= 0.9
    assert name_score("Becker, Anna", "Anna Becker") == 1.0
    assert name_score("Ben Bauer", "Anna") < 0.6


def test_clear_face_and_name_match_assigns_clusters_automatically(tmp_path):
    database, service = _service(tmp_path)
    with database.connect() as connection:
        connection.execute("UPDATE characters SET canonical_name='Anna' WHERE character_id='anna_001'")
    outcome = service.link_series("demo")
    assert outcome["status"] == "done" and {a["character_id"] for a in outcome["applied"]} == {"anna_001", "ben_001"}
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM face_clusters WHERE status='approved'").fetchone()[0] == 2


def test_face_match_without_unique_name_stays_a_suggestion(tmp_path):
    database, service = _service(tmp_path, cast=[("Zora Unbekannt", "Actor A", 0), ("Ben Bauer", "Actor B", 1)])
    outcome = service.link_series("demo")
    assert [a["character_id"] for a in outcome["applied"]] == ["ben_001"] and outcome["suggested"] == 1
    with database.connect() as connection:
        row = connection.execute("SELECT label,character_id FROM face_cluster_suggestions WHERE character_id IS NULL").fetchone()
    assert row["label"] == "Zora Unbekannt"


def test_no_api_key_and_no_anime_match_assigns_nothing(tmp_path):
    database, service = _service(tmp_path, key="")
    service._jikan_cast = lambda title: None
    assert service.link_series("demo")["status"] == "no-cast-found"
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM face_clusters WHERE status<>'proposed'").fetchone()[0] == 0


def test_network_failure_is_reported_not_raised(tmp_path):
    database, service = _service(tmp_path)
    def offline(url):
        raise OSError("offline")
    service._get_json = offline
    assert service.link_series("demo")["status"] == "no-cast-found"


def test_a_blocked_cluster_is_not_linked_online_again(tmp_path):
    database, service = _service(tmp_path)
    with database.connect() as connection:
        connection.execute("UPDATE characters SET canonical_name='Anna' WHERE character_id='anna_001'")
        connection.execute("INSERT INTO face_cluster_blocks(cluster_id) SELECT cluster_id FROM face_clusters")
    assert service.link_series("demo")["status"] == "no-clusters"


def test_unassigning_stops_automatic_online_assignment_for_the_series(tmp_path):
    database, service = _service(tmp_path)
    with database.connect() as connection:
        connection.execute("UPDATE characters SET canonical_name='Anna' WHERE character_id='anna_001'")
    first = service.link_series("demo")["applied"][0]["cluster_id"]
    service.faces.unassign_cluster(first)
    service.faces.cluster_series("demo", force=True)      # the next analysis run re-clusters
    outcome = service.link_series("demo")
    assert outcome["applied"] == [] and outcome["suggested"] >= 1
    assert service.link_series("demo", reenable_auto=True)["applied"]


def test_reference_cache_names_are_stable_between_runs(tmp_path):
    database, service = _service(tmp_path)
    service._embed_reference = lambda data: _person(0)
    cast = [{"label": "Anna", "actor": "A", "image": "https://x/0.jpg"}]
    service._references("demo", cast); service._references("demo", cast)
    assert len(list((tmp_path / "runtime" / "web_references" / "demo").iterdir())) == 1
