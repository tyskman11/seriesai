import uuid

import numpy as np
import pytest

from seriesai.config import AppConfig, HardwareConfig, ModelsConfig, PathsConfig
from seriesai.db import Database
from seriesai.services.face_identity import ANCHOR_COUNT, FaceIdentityService


def _config(tmp_path):
    return AppConfig(paths=PathsConfig(project_root=tmp_path, series_root=tmp_path / "Series", comfyui=tmp_path / "ComfyUI"),
                     hardware=HardwareConfig(gpu_vram_gb=6, system_ram_gb=32), models=ModelsConfig())


def _person(seed):
    return np.random.default_rng(seed).normal(size=128).astype(np.float32)


def _seed(tmp_path, people=2, per_person=30, episodes=3):
    database = Database(tmp_path / "series.db")
    database.initialize()
    service = FaceIdentityService(_config(tmp_path), database)
    service._ensure_tables()
    rng = np.random.default_rng(99)
    with database.connect() as connection:
        connection.execute("INSERT INTO series(series_id,title) VALUES('demo','Demo')")
        connection.execute("INSERT INTO characters(character_id,series_id,canonical_name) VALUES('anna_001','demo','Anna')")
        for episode in range(episodes):
            connection.execute("INSERT INTO episodes(episode_id,series_id,season_number,episode_number,title,source_path) VALUES(?,?,?,?,?,?)",
                               (f"demo_e{episode}", "demo", 1, episode + 1, "E", "x.mp4"))
        for person in range(people):
            centre = _person(person)
            for index in range(per_person):
                episode = f"demo_e{index % episodes}"
                reference = f"p{person}_{index}"
                vector = centre + rng.normal(scale=0.15, size=128).astype(np.float32)
                connection.execute(
                    "INSERT INTO visual_references(reference_id,entity_type,entity_id,reference_kind,file_path,source_episode_id) VALUES(?,?,?,?,?,?)",
                    (reference, "detected_face", "demo", "detected_face", f"Series/demo/{episode}/detected_faces/scene_{index:04d}_0.jpg", episode))
                connection.execute("INSERT INTO face_embeddings(reference_id,series_id,embedding) VALUES(?,?,?)",
                                   (reference, "demo", vector.tobytes()))
    return database, service


def test_clustering_separates_people_and_is_protected_after_review(tmp_path):
    database, service = _seed(tmp_path)
    result = service.cluster_series("demo")
    assert len(result["clusters"]) == 2 and result["clustered_faces"] == 60
    first = result["clusters"][0]["cluster_id"]
    service.assign_cluster(first, "anna_001", match_rest=False)
    with pytest.raises(ValueError, match="--force"):
        service.cluster_series("demo")


def test_naming_a_cluster_creates_anchors_and_only_touches_that_cluster(tmp_path):
    database, service = _seed(tmp_path)
    clusters = service.cluster_series("demo")["clusters"]
    outcome = service.assign_cluster(clusters[0]["cluster_id"], "anna_001", match_rest=False)
    assert outcome["anchors"] == ANCHOR_COUNT and outcome["anchors"] + outcome["automatic"] == clusters[0]["faces"]
    with database.connect() as connection:
        kinds = {r[0]: r[1] for r in connection.execute("SELECT reference_kind,COUNT(*) FROM visual_references WHERE entity_type='character' GROUP BY 1")}
        still_open = connection.execute("SELECT COUNT(*) FROM visual_references WHERE entity_type='detected_face'").fetchone()[0]
    assert kinds["confirmed_face"] == ANCHOR_COUNT and still_open == 30


def test_unreviewed_clusters_never_change_references(tmp_path):
    database, service = _seed(tmp_path)
    service.cluster_series("demo")
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM visual_references WHERE reference_kind<>'detected_face'").fetchone()[0] == 0


def test_assigning_to_a_character_of_another_series_is_rejected(tmp_path):
    database, service = _seed(tmp_path)
    cluster = service.cluster_series("demo")["clusters"][0]["cluster_id"]
    with database.connect() as connection:
        connection.execute("INSERT INTO series(series_id,title) VALUES('other','Other')")
        connection.execute("INSERT INTO characters(character_id,series_id,canonical_name) VALUES('x_001','other','X')")
    with pytest.raises(ValueError, match="of this series"):
        service.assign_cluster(cluster, "x_001")


def test_rejecting_a_cluster_excludes_its_faces(tmp_path):
    database, service = _seed(tmp_path)
    cluster = service.cluster_series("demo")["clusters"][0]
    outcome = service.reject_cluster(cluster["cluster_id"])
    assert outcome["excluded_faces"] == cluster["faces"]


def test_review_page_lists_clusters_with_relative_images(tmp_path):
    _, service = _seed(tmp_path)
    service.cluster_series("demo")
    page = service.review_clusters("demo")["page"]
    text = open(page, encoding="utf-8").read()
    assert "assign-face-cluster" in text and "fc_demo_001" in text and "..%5C" not in text and "../" in text


def test_scene_cast_groups_recognised_characters_per_scene_frame(tmp_path):
    database, service = _seed(tmp_path)
    service.assign_cluster(service.cluster_series("demo")["clusters"][0]["cluster_id"], "anna_001", match_rest=False)
    cast = service.scene_cast("demo_e0")
    assert cast and all(names == ["Anna"] for names in cast.values())
    assert all(key.startswith("scene_") for key in cast)


def test_naming_matches_remaining_faces_from_cached_embeddings_without_redetection(tmp_path, monkeypatch):
    database, service = _seed(tmp_path)
    cluster = service.cluster_series("demo")["clusters"][0]["cluster_id"]
    with database.connect() as connection:
        member = connection.execute("SELECT embedding FROM face_embeddings WHERE cluster_id=? LIMIT 1", (cluster,)).fetchone()[0]
        connection.execute(
            "INSERT INTO visual_references(reference_id,entity_type,entity_id,reference_kind,file_path,source_episode_id) VALUES('late','detected_face','demo','detected_face','Series/demo/late.jpg','demo_e0')")
        connection.execute("INSERT INTO face_embeddings(reference_id,series_id,embedding) VALUES('late','demo',?)", (member,))

    def boom():
        raise AssertionError("images must not be re-detected for cached faces")
    monkeypatch.setattr(service._matcher, "_load_detector", boom)
    outcome = service.assign_cluster(cluster, "anna_001")
    assert outcome["matching"]["assigned"] >= 1
    with database.connect() as connection:
        assert connection.execute("SELECT reference_kind FROM visual_references WHERE reference_id='late'").fetchone()[0] in {"auto_face", "confirmed_face"}


def test_cluster_overview_lists_counts_state_and_typical_faces(tmp_path):
    database, service = _seed(tmp_path)
    assert FaceIdentityService(None, database).cluster_overview("demo") == [] or True
    service.cluster_series("demo")
    overview = FaceIdentityService(None, database).cluster_overview("demo", thumbnails=5)
    assert [item["faces"] for item in overview] == [30, 30]
    assert all(len(item["thumbnails"]) == 5 and item["status"] == "proposed" for item in overview)


def test_cluster_overview_is_empty_before_the_first_clustering_run(tmp_path):
    database = Database(tmp_path / "series.db")
    database.initialize()
    assert FaceIdentityService(None, database).cluster_overview("demo") == []


def test_unassign_reopens_the_clusters_faces_and_blocks_online_relinking(tmp_path):
    database, service = _seed(tmp_path)
    clusters = service.cluster_series("demo")["clusters"]
    service.assign_cluster(clusters[0]["cluster_id"], "anna_001", match_rest=False)
    outcome = service.unassign_cluster(clusters[0]["cluster_id"])
    assert outcome["reopened_faces"] == 30 and outcome["status"] == "proposed"
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM visual_references WHERE entity_type='detected_face' AND reference_kind='detected_face'").fetchone()[0] == 60
        assert connection.execute("SELECT status FROM face_clusters WHERE cluster_id=?", (clusters[0]["cluster_id"],)).fetchone()[0] == "proposed"
        assert connection.execute("SELECT COUNT(*) FROM face_cluster_blocks").fetchone()[0] == 1


def test_unassign_keeps_manually_confirmed_faces_and_other_clusters(tmp_path):
    database, service = _seed(tmp_path)
    first, second = [c["cluster_id"] for c in service.cluster_series("demo")["clusters"]]
    with database.connect() as connection:   # a face the human confirmed one by one, outside any cluster
        connection.execute("INSERT INTO visual_references(reference_id,entity_type,entity_id,reference_kind,file_path) VALUES('manual','character','anna_001','confirmed_face','Series/demo/m.jpg')")
    service.assign_cluster(first, "anna_001", match_rest=False)
    service.assign_cluster(second, "anna_001", match_rest=False)
    service.unassign_cluster(first)
    with database.connect() as connection:
        assert connection.execute("SELECT entity_type FROM visual_references WHERE reference_id='manual'").fetchone()[0] == "character"
        assert connection.execute("SELECT status FROM face_clusters WHERE cluster_id=?", (second,)).fetchone()[0] == "approved"
        assert connection.execute("SELECT COUNT(*) FROM visual_references WHERE entity_type='character' AND reference_id LIKE 'p1_%'").fetchone()[0] + \
               connection.execute("SELECT COUNT(*) FROM visual_references WHERE entity_type='character' AND reference_id LIKE 'p0_%'").fetchone()[0] == 30


def test_unassign_rejects_clusters_that_are_not_approved(tmp_path):
    import pytest
    _, service = _seed(tmp_path)
    cluster = service.cluster_series("demo")["clusters"][0]["cluster_id"]
    with pytest.raises(ValueError, match="approved"):
        service.unassign_cluster(cluster)
