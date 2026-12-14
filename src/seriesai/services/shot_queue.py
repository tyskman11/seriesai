"""Create resumable, backend-neutral shot items from a checked episode draft."""
from __future__ import annotations

import json
import random
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ..backends.comfyui import DEFAULT_NEGATIVE_PROMPT
from ..config import AppConfig
from ..db import Database
from ..paths import project_path, project_relative


class ShotQueueService:
    job_type = "draft_shot_queue"

    def __init__(self, config: AppConfig, database: Database) -> None:
        self.config, self.database = config, database

    def _reference_images(self, character_ids: list[str]) -> dict[str, str]:
        if not character_ids: return {}
        with self.database.connect() as connection:
            placeholders = ",".join("?" * len(character_ids))
            rows = connection.execute(f"SELECT entity_id,file_path FROM visual_references WHERE entity_type='character' AND reference_kind='approved_face' AND entity_id IN ({placeholders})", character_ids).fetchall()
        return {row["entity_id"]: row["file_path"] for row in rows}

    def _loras(self, character_ids: list[str]) -> dict[str, str]:
        """Prefer a trained video LoRA over an image LoRA for the same character - a shot renders video."""
        if not character_ids: return {}
        model_ids = [f"lora_video:{cid}" for cid in character_ids] + [f"lora_image:{cid}" for cid in character_ids]
        with self.database.connect() as connection:
            placeholders = ",".join("?" * len(model_ids))
            rows = connection.execute(f"SELECT model_id,local_path FROM model_registry WHERE active=1 AND model_id IN ({placeholders})", model_ids).fetchall()
        by_model_id = {row["model_id"]: row["local_path"] for row in rows}
        loras: dict[str, str] = {}
        for character_id in character_ids:
            path = by_model_id.get(f"lora_video:{character_id}") or by_model_id.get(f"lora_image:{character_id}")
            if path: loras[character_id] = path
        return loras

    def _episode_reference(self, series_id: str, target: Path) -> str:
        root = self.config.paths.project_root
        with self.database.connect() as connection:
            generated = connection.execute("""
                SELECT json_extract(checkpoint_json, '$.result.episode_path') AS path
                FROM generation_jobs WHERE series_id=? AND job_type='episode_pipeline'
                  AND status='completed' ORDER BY updated_at DESC, created_at DESC
            """, (series_id,)).fetchall()
            imported = connection.execute("""
                SELECT source_path AS path FROM episodes WHERE series_id=? AND source_deleted=0
                  AND source_path IS NOT NULL
                ORDER BY season_number DESC, episode_number DESC, created_at DESC, episode_id DESC
            """, (series_id,)).fetchall()

        for rows, is_generated in ((generated, True), (imported, False)):
            for row in rows:
                if not row["path"]:
                    continue
                source = project_path(root, row["path"])
                if not source.is_file():
                    continue
                if is_generated:
                    seek, frame_options = ["-sseof", "-2"], ["-update", "1"]
                else:
                    ffprobe = Path(self.config.paths.ffmpeg)
                    ffprobe = str(ffprobe.with_name(ffprobe.name.replace("ffmpeg", "ffprobe")))
                    try:
                        probe = subprocess.run(
                            [ffprobe, "-v", "error", "-select_streams", "v:0",
                             "-show_entries", "stream=duration:format=duration", "-of", "json", str(source)],
                            check=True, capture_output=True, timeout=60,
                        )
                        metadata = json.loads(probe.stdout)
                        streams = metadata.get("streams") or [{}]
                        stream_duration = streams[0].get("duration")
                        duration = float(stream_duration if stream_duration not in (None, "N/A") else metadata["format"]["duration"])
                    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
                        continue   # unreadable source: try the next candidate episode
                    seek = ["-ss", f"{max(0.0, duration - 120):.3f}"]
                    frame_options = ["-frames:v", "1"]
                temporary = target.with_name(f"{target.stem}.{uuid.uuid4().hex}.png")
                try:
                    subprocess.run(
                        [self.config.paths.ffmpeg, "-nostdin", "-v", "error", "-y", *seek,
                         "-i", str(source), "-map", "0:v:0", *frame_options, str(temporary)],
                        check=True, capture_output=True, timeout=120,
                    )
                    if not temporary.is_file():
                        raise RuntimeError(f"Kein Startbild aus {source.name} extrahiert.")
                    temporary.replace(target)
                finally:
                    temporary.unlink(missing_ok=True)
                return project_relative(root, target)
        raise ValueError("Kein Episodenstartbild möglich: Für diese Serie liegt keine fertige oder importierte Videodatei vor.")

    def create(self, outline_path: Path, job_id: str | None = None) -> dict:
        document = json.loads(outline_path.read_text(encoding="utf-8"))
        if document.get("status") not in {"continuity_checked", "draft_ready"}:
            raise ValueError("Run continuity check and resolve blocking issues before creating a shot queue.")
        if any(item.get("severity") == "error" for item in document.get("continuity_issues", [])):
            raise ValueError("Draft has blocking continuity errors.")
        series_id = document["series_id"]
        job_id = job_id or str(uuid.uuid4())
        output_root = self.config.paths.series_root / "Generated" / "drafts" / job_id
        shots_root = output_root / "shots"
        shots_root.mkdir(parents=True, exist_ok=True)
        all_character_ids = sorted({character_id for scene in document["outline"]["scenes"] for character_id in scene["character_ids"]})
        template = self.config.comfyui_api.workflow_template
        use_episode_frame = bool(template and json.loads(template.read_text(encoding="utf-8")).get("_exclusive_image_to_video"))
        episode_image = self._episode_reference(series_id, output_root / "episode_start.png") if use_episode_frame else None
        reference_images = {} if episode_image else self._reference_images(all_character_ids)
        loras = self._loras(all_character_ids)
        items: list[dict] = []
        sequence = 0
        for scene in sorted(document["outline"]["scenes"], key=lambda item: item["sequence_number"]):
            part_durations: list[float] = []
            remaining = float(scene["duration_seconds"])
            while remaining > 0:
                duration = min(5.0, remaining); remaining -= duration   # Wan2.2/LTX: 5 s clips (121 frames @ 24 fps)
                part_durations.append(duration)
            # Distribute the scene's dialogue lines round-robin over its shots, so a
            # long scene's lines spread across shots instead of piling on the first one.
            dialogue_per_part: list[list[dict]] = [[] for _ in part_durations]
            for index, line in enumerate(scene.get("dialogue", [])):
                dialogue_per_part[index % len(part_durations)].append(line)
            # The scene's first listed character anchors the shot's identity image, if one is reviewed.
            reference_image = episode_image or next((reference_images[character_id] for character_id in scene["character_ids"] if character_id in reference_images), None)
            lora_name = next((loras[character_id] for character_id in scene["character_ids"] if character_id in loras), None)
            for part, (duration, lines) in enumerate(zip(part_durations, dialogue_per_part), start=1):
                sequence += 1
                seed = random.SystemRandom().randint(0, 2_147_483_647)
                filename = f"shot_{sequence:04d}.mp4"
                spec = {
                    "shot_id": f"draft:{job_id}:{sequence:04d}", "sequence_number": sequence,
                    "scene_sequence": scene["sequence_number"], "scene_part": part,
                    "duration_seconds": duration, "location": scene["location"],
                    "character_ids": scene["character_ids"], "action": scene["purpose"],
                    "camera": "auto", "prompt": scene["purpose"] + " " + scene["conflict_or_turn"],
                    "negative_prompt": DEFAULT_NEGATIVE_PROMPT, "dialogue": lines,
                    "seed": seed, "backend": self.config.models.video_backend,
                    "fps": 24, "frame_count": max(9, round(duration * 24 / 8) * 8 + 1),
                    "output_prefix": f"seriesai/shot_{sequence:04d}_{seed}",
                    "output_path": project_relative(self.config.paths.project_root, shots_root / filename),
                    "status": "pending",
                }
                if reference_image: spec["reference_image"] = reference_image
                if lora_name: spec["lora_name"] = lora_name
                items.append(spec)
        with self.database.connect() as connection:
            connection.execute("INSERT INTO generation_jobs(job_id,series_id,job_type,status,payload_json,progress,attempts,checkpoint_json,updated_at) VALUES(?,?,?,'pending',?,0,0,?,?) ON CONFLICT(job_id) DO NOTHING", (job_id, series_id, self.job_type, json.dumps({"outline_path": str(outline_path)}, ensure_ascii=False), json.dumps({"item_count": len(items), "shots_root": project_relative(self.config.paths.project_root, shots_root)}), datetime.now(timezone.utc).isoformat()))
            for spec in items:
                connection.execute("INSERT OR IGNORE INTO generation_job_items(item_id,job_id,item_type,sequence_number,status,checkpoint_json) VALUES(?,?,?,?,?,?)", (str(uuid.uuid4()), job_id, "shot", spec["sequence_number"], "pending", json.dumps(spec, ensure_ascii=False)))
        manifest = output_root / "shotlist.json"
        manifest.write_text(json.dumps({"job_id": job_id, "series_id": series_id, "outline_path": str(outline_path), "shots": items}, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"job_id": job_id, "status": "pending", "shot_count": len(items), "manifest_path": str(manifest)}

    def status(self, job_id: str) -> dict:
        with self.database.connect() as connection:
            rows = connection.execute("SELECT status,COUNT(*) FROM generation_job_items WHERE job_id=? GROUP BY status", (job_id,)).fetchall()
        return {"job_id": job_id, "items": {row[0]: row[1] for row in rows}}
