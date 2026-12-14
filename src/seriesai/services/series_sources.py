"""Discover and reconnect portable NAS series sources."""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

from ..db import Database
from ..paths import project_path, project_relative


def reconnect_sources(root: Path, database: Database) -> dict:
    source_root = (root / "Series_Source").resolve()
    candidates = defaultdict(list)
    for video in source_root.rglob("*.mp4"):
        if source_root in video.resolve().parents and video.is_file():
            candidates[video.name.casefold()].append(video)

    with database.connect() as connection:
        episodes = connection.execute(
            "SELECT episode_id,source_path,source_metadata_json FROM episodes "
            "WHERE source_deleted=0 AND source_path IS NOT NULL"
        ).fetchall()

    relinked, unresolved = [], 0
    for episode in episodes:
        stored = episode["source_path"]
        old_path = project_path(root, stored)
        if old_path.is_file():
            continue
        name = Path(stored.replace(chr(92), "/")).name.casefold()
        matches = candidates.get(name, [])
        if not matches or not episode["source_metadata_json"]:
            unresolved += 1
            continue
        try:
            metadata = json.loads(project_path(root, episode["source_metadata_json"]).read_text(encoding="utf-8"))
            size = int(metadata["format"]["size"])
            matches = [path for path in matches if path.stat().st_size == size]
        except (OSError, ValueError, TypeError, KeyError):
            unresolved += 1
            continue
        if len(matches) == 1:
            relinked.append((project_relative(root, matches[0]), episode["episode_id"], stored))
        else:
            unresolved += 1
    with database.connect() as connection:
        changed = connection.executemany(
            "UPDATE episodes SET source_path=? WHERE episode_id=? AND source_path=? AND source_deleted=0",
            relinked,
        ).rowcount
    return {"updated": changed, "unresolved": unresolved}


def known_source_folders(root: Path, database: Database) -> dict[str, str]:
    from collections import Counter

    with database.connect() as connection:
        rows = connection.execute("SELECT series_id,source_path FROM episodes WHERE source_deleted=0 AND source_path IS NOT NULL").fetchall()
    folders = defaultdict(Counter)
    for series_id, stored in rows:
        try:
            parts = project_path(root, stored).relative_to(root).parts
        except ValueError:
            continue
        if len(parts) >= 3 and parts[0] == "Series_Source":
            folders[parts[1]][series_id] += 1
    return {folder: votes.most_common(1)[0][0] for folder, votes in folders.items() if len(votes) == 1}
