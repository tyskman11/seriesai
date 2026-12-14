from pathlib import Path

from seriesai.services.scene_detection import SceneDetectionService


def test_scene_detection_returns_completed_result_for_precompleted_stage(tmp_path, monkeypatch):
    from seriesai.config import AppConfig
    from seriesai.db import Database

    config = AppConfig.model_validate({"paths": {"project_root": str(tmp_path), "series_root": str(tmp_path / "Series"), "comfyui": str(tmp_path / "ComfyUI")}, "hardware": {"gpu_vram_gb": 6, "system_ram_gb": 32}, "models": {}})
    database = Database(config.paths.series_root / "series.db")
    database.initialize()
    cache = tmp_path / "cache"
    cache.mkdir()
    metadata = cache / "ffprobe.json"
    metadata.write_text("{}")
    with database.connect() as connection:
        connection.execute("INSERT INTO series(series_id, title) VALUES ('demo', 'Demo')")
        connection.execute("INSERT INTO episodes(episode_id, series_id, source_path, source_metadata_json) VALUES ('demo_s01e01', 'demo', 'video.mp4', ?)", (str(metadata),))
        connection.execute("INSERT INTO scenes(scene_id, episode_id, sequence_number) VALUES ('scene_1', 'demo_s01e01', 1)")
        connection.execute("INSERT INTO analysis_runs(analysis_run_id, episode_id, stage_name, status) VALUES ('run', 'demo_s01e01', 'scene_detection', 'completed')")
    result = SceneDetectionService(config, database).analyze_episode("demo_s01e01")
    assert result.status == "already_analyzed"
    assert result.scene_count == 1


def test_last_single_frame_scene_uses_existing_frame(tmp_path, monkeypatch):
    from scenedetect import FrameTimecode
    from types import SimpleNamespace

    service = SceneDetectionService(SimpleNamespace(paths=SimpleNamespace(project_root=tmp_path)), None)
    monkeypatch.setattr(service, "_episode", lambda _: {"source_metadata_json": "cache/ffprobe.json", "source_path": "video.mp4", "source_deleted": False})
    monkeypatch.setattr(service, "_stage", lambda _: None)
    monkeypatch.setattr(service, "_stage_upsert", lambda *args: None)
    monkeypatch.setattr("seriesai.services.scene_detection.detect", lambda *args, **kwargs: [(FrameTimecode(32380, 25.0), FrameTimecode(32381, 25.0))])
    sampled = []
    def extract(source, timestamp, output):
        sampled.append(timestamp)
        # Stop before the database write: this regression concerns sampling.
        raise StopIteration
    monkeypatch.setattr(service, "_extract_frame", extract)
    import pytest
    with pytest.raises(StopIteration):
        service.analyze_episode("demo")
    assert sampled == [1295.2]
