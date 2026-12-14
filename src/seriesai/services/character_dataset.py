"""Build portable character-only LoRA dataset manifests from reviewed references."""
from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path

from ..config import AppConfig
from ..db import Database
from ..paths import project_path, project_relative


class CharacterDatasetService:
    def __init__(self, config: AppConfig, database: Database) -> None:
        self.config, self.database = config, database

    def build(self, character_id: str) -> dict:
        with self.database.connect() as connection:
            character = connection.execute("SELECT character_id,series_id,canonical_name FROM characters WHERE character_id=? AND active=1", (character_id,)).fetchone()
            if not character: raise ValueError("Approved canonical character not found.")
            refs = connection.execute("""
                SELECT file_path, reference_kind, source_episode_id FROM visual_references
                WHERE entity_type='character' AND entity_id=?
                  AND reference_kind IN ('training_crop','confirmed_face','approved_face')
                ORDER BY CASE reference_kind WHEN 'training_crop' THEN 0 ELSE 1 END, quality_score DESC
            """, (character_id,)).fetchall()
        root = self.config.paths.series_root / "datasets" / character_id
        images = root / "builds" / uuid.uuid4().hex / "images"
        images.mkdir(parents=True)
        entries=[]
        seen = set()
        for row in refs:
            source=project_path(self.config.paths.project_root,row[0])
            if source in seen or not source.is_file():
                continue
            seen.add(source)
            index = len(entries) + 1
            target=images/f"{index:04d}{source.suffix.lower() or '.jpg'}"; shutil.copy2(source,target)
            caption=f"{character[2]}, character reference, {row[1]}"
            target.with_suffix(".txt").write_text(caption,encoding="utf-8")
            entries.append({"image":project_relative(self.config.paths.project_root,target),"caption":caption,"source_episode_id":row[2],"reference_kind":row[1]})
        manifest={"dataset_type":"character","character_id":character[0],"canonical_name":character[2],"style_mixed":False,"location_mixed":False,"entries":entries}
        output = root / "dataset.json"
        temporary = images.parent / "dataset.json"
        temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(output)
        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO training_datasets(dataset_id,series_id,dataset_type,entity_type,entity_id,manifest_path,status) VALUES(?,?,?,?,?,?,'ready') "
                "ON CONFLICT(dataset_id) DO UPDATE SET manifest_path=excluded.manifest_path,status=excluded.status",
                (f"character_lora_images:{character_id}", character[1], "character_lora_images", "character", character_id, str(output)),
            )
        return {"character_id":character_id,"image_count":len(entries),"manifest_path":str(output),"images_root":str(images)}
