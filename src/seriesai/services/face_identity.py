"""Automatic face identity: stored embeddings, clusters, one-click naming, scene cast.

The detector (YuNet) and recognizer (SFace) already exist in
``character_face_dataset.py``; this module adds the missing unsupervised start.
Every open detected face is embedded exactly once and cached in the database,
the embeddings are grouped into per-series face clusters, and a human names a
whole cluster with a single command instead of reviewing crops one by one.
Naming a cluster creates the confirmed anchors that ``assign_detected_faces``
needs, so the remaining faces of the series are then matched automatically.

Nothing is assigned to a character without a reviewed cluster: an unreviewed
cluster never touches ``visual_references``.  All tables are created lazily and
additively (``CREATE TABLE IF NOT EXISTS``), so no schema migration is needed.
Detector and recognizer are trained on real faces; for drawn/anime material
the clusters are simply poor and are meant to be rejected during review.
"""
from __future__ import annotations

import html
import os
import re
import time
from pathlib import Path
from urllib.parse import quote

import numpy as np

from ..config import AppConfig
from ..db import Database
from ..paths import project_path
from .character_face_dataset import CharacterFaceDatasetService

EMBEDDING_DIM = 128

# Stage 1 (per episode): cosine distance at which local face groups are split.
LOCAL_DISTANCE_THRESHOLD = 0.55
LOCAL_MIN_MEMBERS = 3
LOCAL_MAX_FACES_PER_EPISODE = 2500
# Stage 2 (series-wide): cosine distance at which episode-local centroids are merged.
GLOBAL_DISTANCE_THRESHOLD = 0.50
# A face joins its nearest cluster only above this cosine similarity (SFace's own
# same-person threshold is ~0.363; higher trades recall for purity).
ASSIGNMENT_SIMILARITY_MIN = 0.42
GLOBAL_MIN_MEMBERS = 12
# Naming a cluster: the closest members become confirmed anchors, other close members
# are marked as automatic matches, everything else stays open for the normal matching.
ANCHOR_COUNT = 8
AUTO_MEMBER_SIMILARITY_MIN = 0.50
REVIEW_THUMBNAILS = 12

_TABLES = """
CREATE TABLE IF NOT EXISTS face_embeddings (
    reference_id TEXT PRIMARY KEY,
    series_id TEXT NOT NULL,
    embedding BLOB NOT NULL,
    cluster_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_face_embeddings_series ON face_embeddings(series_id);
CREATE TABLE IF NOT EXISTS face_clusters (
    cluster_id TEXT PRIMARY KEY,
    series_id TEXT NOT NULL,
    member_count INTEGER NOT NULL,
    episode_count INTEGER NOT NULL,
    centroid BLOB NOT NULL,
    character_id TEXT,
    status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN ('proposed','approved','rejected'))
);
CREATE INDEX IF NOT EXISTS idx_face_clusters_series ON face_clusters(series_id);
CREATE TABLE IF NOT EXISTS face_cluster_blocks (cluster_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS face_online_optout (series_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS face_cluster_suggestions (
    cluster_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    actor TEXT,
    character_id TEXT,
    similarity REAL NOT NULL,
    source TEXT NOT NULL
);
"""

_OPEN = "v.entity_type='detected_face' AND v.reference_kind='detected_face'"


def _normalize(vectors: np.ndarray) -> np.ndarray:
    return vectors / np.maximum(np.linalg.norm(vectors, axis=-1, keepdims=True), 1e-9)


class FaceIdentityService:
    def __init__(self, config: AppConfig, database: Database) -> None:
        self.config, self.database = config, database
        self._matcher = CharacterFaceDatasetService(config, database)

    def _ensure_tables(self) -> None:
        with self.database.connect() as connection:
            connection.executescript(_TABLES)

    # -- embeddings ---------------------------------------------------------
    def embed_series(self, series_id: str, progress=None) -> dict:
        """Embed every open detected face once; already embedded faces are skipped (resumable)."""
        import cv2

        self._ensure_tables()
        with self.database.connect() as connection:
            todo = connection.execute(f"""
                SELECT v.reference_id, v.file_path FROM visual_references v
                LEFT JOIN face_embeddings f ON f.reference_id=v.reference_id
                WHERE {_OPEN} AND v.entity_id=? AND f.reference_id IS NULL
                ORDER BY v.source_episode_id, v.reference_id
            """, (series_id,)).fetchall()
        if not todo:
            return {"series_id": series_id, "embedded": 0, "unusable": 0}
        detector, recognizer = self._matcher._load_detector(), self._matcher._load_recognizer()
        root = self.config.paths.project_root
        embedded = unusable = 0
        started, batch = time.monotonic(), []
        for index, row in enumerate(todo, 1):
            path = project_path(root, row["file_path"])
            image = cv2.imread(str(path)) if path.is_file() else None
            result = self._matcher._embed_best_face(image, detector, recognizer) if image is not None else None
            if result is None:
                unusable += 1
            else:
                vector = np.asarray(result[0], dtype=np.float32).reshape(-1)
                batch.append((row["reference_id"], series_id, vector.tobytes()))
                embedded += 1
            if len(batch) >= 100 or index == len(todo):
                if batch:
                    with self.database.connect() as connection:
                        connection.executemany(
                            "INSERT OR REPLACE INTO face_embeddings(reference_id,series_id,embedding) VALUES(?,?,?)", batch)
                    batch = []
                if progress:
                    elapsed = time.monotonic() - started
                    progress(index, len(todo), embedded, int(elapsed / index * (len(todo) - index)))
        return {"series_id": series_id, "embedded": embedded, "unusable": unusable}

    # -- clustering ---------------------------------------------------------
    def cluster_series(self, series_id: str, force: bool = False) -> dict:
        from sklearn.cluster import AgglomerativeClustering

        self._ensure_tables()
        with self.database.connect() as connection:
            if not force and connection.execute(
                    "SELECT 1 FROM face_clusters WHERE series_id=? AND status<>'proposed'", (series_id,)).fetchone():
                raise ValueError("Reviewed face clusters exist; re-clustering would discard that review. Use --force.")
            rows = connection.execute(f"""
                SELECT f.reference_id, f.embedding, v.source_episode_id FROM face_embeddings f
                JOIN visual_references v ON v.reference_id=f.reference_id
                WHERE f.series_id=? AND {_OPEN}
            """, (series_id,)).fetchall()
        if len(rows) < GLOBAL_MIN_MEMBERS:
            raise ValueError("Not enough usable faces for this series; run 'Gesichter suchen' (collect-detected-faces) first.")
        vectors = _normalize(np.stack([np.frombuffer(r["embedding"], dtype=np.float32) for r in rows]))
        episodes = np.array([r["source_episode_id"] or "" for r in rows])

        local_centroids = []
        for episode in np.unique(episodes):
            indices = np.where(episodes == episode)[0][:LOCAL_MAX_FACES_PER_EPISODE]
            if len(indices) < LOCAL_MIN_MEMBERS:
                continue
            labels = AgglomerativeClustering(n_clusters=None, metric="cosine", linkage="average",
                                             distance_threshold=LOCAL_DISTANCE_THRESHOLD).fit_predict(vectors[indices])
            for label in np.unique(labels):
                members = indices[labels == label]
                if len(members) >= LOCAL_MIN_MEMBERS:
                    local_centroids.append(_normalize(vectors[members].mean(axis=0)))
        if len(local_centroids) < 2:
            raise ValueError("Too few consistent faces to form clusters.")
        centroids = np.stack(local_centroids)
        merged = AgglomerativeClustering(n_clusters=None, metric="cosine", linkage="average",
                                         distance_threshold=GLOBAL_DISTANCE_THRESHOLD).fit_predict(centroids)
        global_centroids = np.stack([_normalize(centroids[merged == label].mean(axis=0)) for label in np.unique(merged)])
        similarity = vectors @ global_centroids.T
        assignment = np.where(similarity.max(axis=1) >= ASSIGNMENT_SIMILARITY_MIN, similarity.argmax(axis=1), -1)
        order = sorted((label for label in range(len(global_centroids)) if (assignment == label).sum() >= GLOBAL_MIN_MEMBERS),
                       key=lambda label: -int((assignment == label).sum()))

        summary = []
        with self.database.connect() as connection:
            connection.execute("UPDATE face_embeddings SET cluster_id=NULL WHERE series_id=?", (series_id,))
            connection.execute("DELETE FROM face_clusters WHERE series_id=?", (series_id,))
            connection.execute("DELETE FROM face_cluster_suggestions WHERE cluster_id LIKE ?", (f"fc_{series_id}_%",))
            connection.execute("DELETE FROM face_cluster_blocks WHERE cluster_id LIKE ?", (f"fc_{series_id}_%",))
            for rank, label in enumerate(order, start=1):
                cluster_id = f"fc_{series_id}_{rank:03d}"
                mask = assignment == label
                count, episode_count = int(mask.sum()), int(len(set(episodes[mask])))
                connection.execute(
                    "INSERT INTO face_clusters(cluster_id,series_id,member_count,episode_count,centroid) VALUES(?,?,?,?,?)",
                    (cluster_id, series_id, count, episode_count, global_centroids[label].astype(np.float32).tobytes()))
                connection.executemany("UPDATE face_embeddings SET cluster_id=? WHERE reference_id=?",
                                       [(cluster_id, rows[i]["reference_id"]) for i in np.where(mask)[0]])
                summary.append({"cluster_id": cluster_id, "faces": count, "episodes": episode_count})
        clustered = sum(item["faces"] for item in summary)
        return {"series_id": series_id, "clusters": summary, "clustered_faces": clustered, "unclustered_faces": len(rows) - clustered}

    # -- naming -------------------------------------------------------------
    def _members(self, connection, cluster_id: str) -> list[tuple[float, str, str]]:
        """Open members of a cluster as (similarity to centroid, reference_id, file_path), best first."""
        centroid = connection.execute("SELECT centroid FROM face_clusters WHERE cluster_id=?", (cluster_id,)).fetchone()
        if not centroid:
            raise ValueError(f"Unknown face cluster: {cluster_id}")
        centre = _normalize(np.frombuffer(centroid["centroid"], dtype=np.float32))
        rows = connection.execute(f"""
            SELECT f.reference_id, f.embedding, v.file_path FROM face_embeddings f
            JOIN visual_references v ON v.reference_id=f.reference_id
            WHERE f.cluster_id=? AND {_OPEN}
        """, (cluster_id,)).fetchall()
        scored = [(float(_normalize(np.frombuffer(r["embedding"], dtype=np.float32)) @ centre), r["reference_id"], r["file_path"])
                  for r in rows]
        return sorted(scored, reverse=True)

    def assign_cluster(self, cluster_id: str, character_id: str, match_rest: bool = True) -> dict:
        """Name a whole cluster: its closest faces become anchors, the rest of the series is matched to them."""
        self._ensure_tables()
        with self.database.connect() as connection:
            cluster = connection.execute("SELECT series_id FROM face_clusters WHERE cluster_id=?", (cluster_id,)).fetchone()
            if not cluster:
                raise ValueError(f"Unknown face cluster: {cluster_id}")
            if not connection.execute("SELECT 1 FROM characters WHERE character_id=? AND series_id=? AND active=1",
                                      (character_id, cluster["series_id"])).fetchone():
                raise ValueError(f"Unknown approved character of this series: {character_id}")
            members = self._members(connection, cluster_id)
            anchors = [m for m in members[:ANCHOR_COUNT]]
            automatic = [m for m in members[ANCHOR_COUNT:] if m[0] >= AUTO_MEMBER_SIMILARITY_MIN]
            for kind, group in (("confirmed_face", anchors), ("auto_face", automatic)):
                connection.executemany(
                    f"UPDATE visual_references SET entity_type='character',entity_id=?,reference_kind='{kind}' "
                    "WHERE reference_id=? AND entity_type='detected_face' AND reference_kind='detected_face'",
                    [(character_id, m[1]) for m in group])
            connection.execute("UPDATE face_clusters SET character_id=?,status='approved' WHERE cluster_id=?",
                               (character_id, cluster_id))
        result = {"cluster_id": cluster_id, "character_id": character_id, "anchors": len(anchors),
                  "automatic": len(automatic), "status": "approved"}
        if match_rest:
            result["matching"] = self.match_open_faces(cluster["series_id"])
        return result

    def match_open_faces(self, series_id: str) -> dict:
        """Match open faces to confirmed anchors using the cached embeddings (no image is re-read for them)."""
        import cv2

        self.embed_series(series_id)          # returns at once when nothing new is open
        with self.database.connect() as connection:
            anchors_rows = connection.execute("""
                SELECT v.entity_id, v.file_path, f.embedding FROM visual_references v
                JOIN characters c ON c.character_id=v.entity_id
                LEFT JOIN face_embeddings f ON f.reference_id=v.reference_id
                WHERE c.series_id=? AND c.active=1 AND v.entity_type='character' AND v.reference_kind='confirmed_face'
            """, (series_id,)).fetchall()
            open_rows = connection.execute(f"""
                SELECT f.reference_id, f.embedding FROM face_embeddings f
                JOIN visual_references v ON v.reference_id=f.reference_id
                WHERE f.series_id=? AND {_OPEN}
            """, (series_id,)).fetchall()
        anchors: dict[str, list[np.ndarray]] = {}
        detector = recognizer = None
        for row in anchors_rows:
            if row["embedding"] is not None:
                vector = np.frombuffer(row["embedding"], dtype=np.float32)
            else:   # anchor from the older per-face flow without a cached vector: embed it once
                if detector is None:
                    detector, recognizer = self._matcher._load_detector(), self._matcher._load_recognizer()
                path = project_path(self.config.paths.project_root, row["file_path"])
                image = cv2.imread(str(path)) if path.is_file() else None
                found = self._matcher._embed_best_face(image, detector, recognizer) if image is not None else None
                if found is None:
                    continue
                vector = np.asarray(found[0], dtype=np.float32).reshape(-1)
            anchors.setdefault(row["entity_id"], []).append(vector)
        if not anchors or not open_rows:
            return {"anchors": sum(map(len, anchors.values())), "checked": len(open_rows), "assigned": 0}
        names = list(anchors)
        anchor_sets = [_normalize(np.stack(anchors[name])) for name in names]
        vectors = _normalize(np.stack([np.frombuffer(r["embedding"], dtype=np.float32) for r in open_rows]))
        best = np.stack([(vectors @ matrix.T).max(axis=1) for matrix in anchor_sets], axis=1)
        updates = []
        for row, scores in zip(open_rows, best):
            character = CharacterFaceDatasetService._confident_match(dict(zip(names, map(float, scores))))
            if character:
                updates.append((character, row["reference_id"]))
        with self.database.connect() as connection:
            connection.executemany(
                "UPDATE visual_references SET entity_type='character',entity_id=?,reference_kind='auto_face' "
                "WHERE reference_id=? AND entity_type='detected_face' AND reference_kind='detected_face'", updates)
        return {"anchors": sum(map(len, anchors.values())), "checked": len(open_rows), "assigned": len(updates)}

    def unassign_cluster(self, cluster_id: str) -> dict:
        """Undo a naming (manual or online): the cluster's faces and the faces matched from its anchors become open again.

        Faces a human confirmed one by one, and faces of the character's *other* approved clusters, stay untouched.
        The cluster is blocked from being linked online again automatically.
        """
        self._ensure_tables()
        with self.database.connect() as connection:
            cluster = connection.execute("SELECT series_id,character_id,status FROM face_clusters WHERE cluster_id=?", (cluster_id,)).fetchone()
            if not cluster:
                raise ValueError(f"Unknown face cluster: {cluster_id}")
            if cluster["status"] != "approved" or not cluster["character_id"]:
                raise ValueError("Only an approved cluster can be unassigned.")
            character_id, series_id = cluster["character_id"], cluster["series_id"]
            others = connection.execute(
                "SELECT COUNT(*) FROM face_clusters WHERE character_id=? AND status='approved' AND cluster_id<>?",
                (character_id, cluster_id)).fetchone()[0]
            # Own members always; faces matched from the anchors (auto_face, not in an approved cluster) only when
            # this was the character's last approved cluster, since they cannot be attributed otherwise.
            reverted = connection.execute("""
                UPDATE visual_references SET entity_type='detected_face',entity_id=?,reference_kind='detected_face'
                WHERE entity_type='character' AND entity_id=? AND reference_kind IN ('confirmed_face','auto_face')
                  AND reference_id IN (
                      SELECT f.reference_id FROM face_embeddings f
                      LEFT JOIN face_clusters c ON c.cluster_id=f.cluster_id
                      WHERE f.series_id=? AND (f.cluster_id=?
                            OR (?=0 AND (f.cluster_id IS NULL OR c.status<>'approved'))))
                  AND (reference_kind='auto_face' OR reference_id IN (SELECT reference_id FROM face_embeddings WHERE cluster_id=?))
            """, (series_id, character_id, series_id, cluster_id, others, cluster_id)).rowcount
            connection.execute("UPDATE face_clusters SET status='proposed',character_id=NULL WHERE cluster_id=?", (cluster_id,))
            connection.execute("INSERT OR IGNORE INTO face_cluster_blocks(cluster_id) VALUES(?)", (cluster_id,))
            # Cluster ids change on every re-clustering, so the series itself stops being linked automatically.
            connection.execute("INSERT OR IGNORE INTO face_online_optout(series_id) VALUES(?)", (series_id,))
        return {"cluster_id": cluster_id, "character_id": character_id, "reopened_faces": reverted, "status": "proposed"}

    def reject_cluster(self, cluster_id: str) -> dict:
        """Mark a cluster (extras, crowds, drawn faces, mixed identities) as not usable."""
        self._ensure_tables()
        with self.database.connect() as connection:
            if not connection.execute("SELECT 1 FROM face_clusters WHERE cluster_id=?", (cluster_id,)).fetchone():
                raise ValueError(f"Unknown face cluster: {cluster_id}")
            changed = connection.execute(f"""
                UPDATE visual_references SET reference_kind='excluded_face'
                WHERE reference_id IN (SELECT reference_id FROM face_embeddings WHERE cluster_id=?)
                  AND entity_type='detected_face' AND reference_kind='detected_face'
            """, (cluster_id,)).rowcount
            connection.execute("UPDATE face_clusters SET status='rejected',character_id=NULL WHERE cluster_id=?", (cluster_id,))
        return {"cluster_id": cluster_id, "excluded_faces": changed, "status": "rejected"}

    def cluster_overview(self, series_id: str, thumbnails: int = 8) -> list[dict]:
        """Read-only cluster list for the dashboard: counts, state and the most typical faces per cluster."""
        import sqlite3

        try:
            with self.database.connect() as connection:
                clusters = connection.execute(
                    "SELECT cluster_id,member_count,episode_count,status,character_id FROM face_clusters WHERE series_id=? ORDER BY member_count DESC",
                    (series_id,)).fetchall()
                try:
                    hints = {r["cluster_id"]: {"label": r["label"], "actor": r["actor"], "character_id": r["character_id"],
                                               "similarity": round(r["similarity"], 2), "source": r["source"]}
                             for r in connection.execute("SELECT * FROM face_cluster_suggestions WHERE cluster_id LIKE ?", (f"fc_{series_id}_%",))}
                except sqlite3.OperationalError:
                    hints = {}
                return [{"cluster_id": c["cluster_id"], "faces": c["member_count"], "episodes": c["episode_count"],
                         "status": c["status"], "character_id": c["character_id"], "suggestion": hints.get(c["cluster_id"]),
                         "thumbnails": [m[1] for m in self._members(connection, c["cluster_id"])[:thumbnails]]}
                        for c in clusters]
        except sqlite3.OperationalError:   # tables do not exist before the first cluster-faces run
            return []

    # -- review page --------------------------------------------------------
    def review_clusters(self, series_id: str) -> dict:
        self._ensure_tables()
        root = self.config.paths.project_root
        target = self.config.paths.series_root / "face_review" / "index.html"
        with self.database.connect() as connection:
            clusters = connection.execute(
                "SELECT cluster_id,member_count,episode_count,status,character_id FROM face_clusters WHERE series_id=? ORDER BY member_count DESC",
                (series_id,)).fetchall()
            characters = [r["character_id"] for r in connection.execute(
                "SELECT character_id FROM characters WHERE series_id=? AND active=1 ORDER BY canonical_name", (series_id,))]
            blocks = []
            for cluster in clusters:
                images = "".join(
                    f'<img loading=lazy src="{quote(os.path.relpath(project_path(root, path), target.parent).replace(os.sep, "/"))}">'
                    for _, _, path in self._members(connection, cluster["cluster_id"])[:REVIEW_THUMBNAILS])
                state = cluster["status"] + (f" → {html.escape(cluster['character_id'])}" if cluster["character_id"] else "")
                blocks.append(
                    f'<section><b>{html.escape(cluster["cluster_id"])}</b> <small>{cluster["member_count"]} Gesichter · '
                    f'{cluster["episode_count"]} Folgen · {state}</small><div>{images}</div>'
                    f'<code>python -m seriesai.cli assign-face-cluster --cluster-id {html.escape(cluster["cluster_id"])} '
                    f'--character-id &lt;{html.escape(" | ".join(characters))}&gt;</code>'
                    f'<code>python -m seriesai.cli reject-face-cluster --cluster-id {html.escape(cluster["cluster_id"])}</code></section>')
        page = ("<!doctype html><meta charset=utf-8><title>Gesichter-Pruefung</title><style>body{font:15px system-ui;background:#10151f;"
                "color:#edf2f7;max-width:1000px;margin:2rem auto;padding:0 1rem}section{background:#182130;border:1px solid #2d3b52;"
                "border-radius:10px;padding:1rem;margin:1rem 0}small{color:#a7b5c9}code{display:block;margin-top:.5rem;color:#9ee493}"
                "img{height:96px;margin:2px;border-radius:6px}</style><h1>Gesichter-Pruefung</h1><p>Jeder Block ist eine erkannte Person. "
                "Mit <b>assign-face-cluster</b> einer Figur zuordnen; Statisten, Mischgruppen oder gezeichnete Gesichter mit "
                "<b>reject-face-cluster</b> ablehnen.</p>" + "".join(blocks))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(page, encoding="utf-8")
        return {"series_id": series_id, "clusters": len(clusters), "page": str(target)}

    # -- who is on screen ---------------------------------------------------
    def scene_cast(self, episode_id: str) -> dict[str, list[str]]:
        """Characters recognised per scene frame of one episode (frame stem ``scene_XXXX`` -> names)."""
        with self.database.connect() as connection:
            rows = connection.execute("""
                SELECT v.file_path, c.canonical_name FROM visual_references v
                JOIN characters c ON c.character_id=v.entity_id
                WHERE v.entity_type='character' AND v.source_episode_id=?
                  AND v.reference_kind IN ('confirmed_face','auto_face')
            """, (episode_id,)).fetchall()
        cast: dict[str, set[str]] = {}
        for row in rows:
            match = re.match(r"(.+?)_\d+$", Path(row["file_path"]).stem)
            if match:
                cast.setdefault(match.group(1), set()).add(row["canonical_name"])
        return {scene: sorted(names) for scene, names in sorted(cast.items())}
