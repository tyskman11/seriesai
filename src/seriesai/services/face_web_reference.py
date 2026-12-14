"""Name face clusters automatically from public cast photos.

For one series the official cast list is looked up (TMDB for live-action, needs a free
API key; Jikan/MyAnimeList for anime, no key), the profile/character images are embedded
with the same SFace recognizer, and each face cluster is compared with them. A cluster
is linked to an approved character only when the face similarity is clearly the best
*and* the cast member's character name matches exactly one approved character.
Everything weaker is stored as a visible suggestion and never applied.

Only the series title is sent to these services, never project data. IMDb is not used:
it has no free API and its terms forbid scraping.  Real-person photos work well; drawn
anime faces are often not detected at all, so those series mostly yield suggestions.

Configuration (config.yaml)::

    web_references:
      enabled: true
      tmdb_api_key: "<free key from themoviedb.org>"   # or env TMDB_API_KEY
      auto_assign: true
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

import numpy as np
import yaml

from ..config import AppConfig
from ..db import Database
from .face_identity import FaceIdentityService, _normalize

USER_AGENT = "SeriesAI/1.0 (local cast lookup)"
TMDB = "https://api.themoviedb.org/3"
TMDB_IMAGE = "https://image.tmdb.org/t/p/w342"
JIKAN = "https://api.jikan.moe/v4"

MAX_CAST = 25
TITLE_MATCH_MIN = 0.6
JIKAN_TITLE_MATCH_MIN = 0.8   # stricter: Jikan is tried for every series, most of them not anime
# Real photos vs. series frames: SFace's same-person threshold is ~0.36. Auto-linking needs a
# clearly better score than that and a margin over the runner-up; below SUGGEST_MIN nothing is shown.
AUTO_SIMILARITY_MIN = 0.50
MARGIN_MIN = 0.08
SUGGEST_SIMILARITY_MIN = 0.38
NAME_MATCH_MIN = 0.6


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


def _tokens(name: str) -> list[str]:
    if "," in name:                         # "Lastname, Firstname" (MyAnimeList)
        last, first = name.split(",", 1)
        name = f"{first} {last}"
    return [t for t in "".join(c if c.isalnum() else " " for c in _ascii(name)).split() if t]


def name_score(label: str, canonical: str) -> float:
    """0..1 similarity between a cast character name and an approved character name."""
    a, b = _tokens(label), _tokens(canonical)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    score = difflib.SequenceMatcher(None, " ".join(a), " ".join(b)).ratio()
    shared = set(a) & set(b)
    if shared and min(len(a), len(b)) == 1 or (shared and a[0] == b[0]):
        score = max(score, 0.9)             # a first name alone identifies the character in sitcom casts
    return score


class FaceWebReferenceService:
    def __init__(self, config: AppConfig, database: Database) -> None:
        self.config, self.database = config, database
        self.faces = FaceIdentityService(config, database)
        self.settings = self._load_settings()

    def _load_settings(self) -> dict:
        try:
            raw = yaml.safe_load((self.config.paths.project_root / "config.yaml").read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            raw = {}
        settings = {"enabled": True, "auto_assign": True, **(raw.get("web_references") or {})}
        settings["tmdb_api_key"] = settings.get("tmdb_api_key") or os.environ.get("TMDB_API_KEY") or ""
        return settings

    # -- network (isolated so tests can replace it) -------------------------
    def _get_json(self, url: str) -> dict:
        with urlopen(Request(url, headers={"User-Agent": USER_AGENT}), timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))

    def _download(self, url: str) -> bytes:
        with urlopen(Request(url, headers={"User-Agent": USER_AGENT}), timeout=30) as response:
            return response.read()

    # -- cast lookup --------------------------------------------------------
    @staticmethod
    def _title_score(query: str, *candidates: str | None) -> float:
        q = " ".join(_tokens(query))
        return max((difflib.SequenceMatcher(None, q, " ".join(_tokens(c))).ratio() for c in candidates if c), default=0.0)

    def _tmdb_cast(self, title: str) -> tuple[str, list[dict]] | None:
        key = self.settings["tmdb_api_key"]
        if not key:
            return None
        found = self._get_json(f"{TMDB}/search/tv?{urlencode({'api_key': key, 'query': title, 'language': 'de-DE'})}").get("results", [])
        best = max(found, key=lambda r: self._title_score(title, r.get("name"), r.get("original_name")), default=None)
        if not best or self._title_score(title, best.get("name"), best.get("original_name")) < TITLE_MATCH_MIN:
            return None
        credits = self._get_json(f"{TMDB}/tv/{best['id']}/aggregate_credits?{urlencode({'api_key': key, 'language': 'de-DE'})}")
        cast = []
        for person in credits.get("cast", [])[:MAX_CAST]:
            roles = person.get("roles") or []
            label = (roles[0].get("character") if roles else None) or ""
            if person.get("profile_path") and label:
                cast.append({"label": label.split("/")[0].strip(), "actor": person.get("name", ""), "image": TMDB_IMAGE + person["profile_path"]})
        return "tmdb", cast

    def _jikan_cast(self, title: str) -> tuple[str, list[dict]] | None:
        found = self._get_json(f"{JIKAN}/anime?{urlencode({'q': title, 'limit': 5})}").get("data", [])
        best = max(found, key=lambda r: self._title_score(title, r.get("title"), r.get("title_english"), r.get("title_japanese")), default=None)
        if not best or self._title_score(title, best.get("title"), best.get("title_english"), best.get("title_japanese")) < JIKAN_TITLE_MATCH_MIN:
            return None
        time.sleep(0.5)                      # Jikan allows about 3 requests per second
        characters = self._get_json(f"{JIKAN}/anime/{best['mal_id']}/characters").get("data", [])
        cast = []
        for entry in characters[:MAX_CAST]:
            character = entry.get("character") or {}
            image = ((character.get("images") or {}).get("jpg") or {}).get("image_url")
            if image and character.get("name"):
                cast.append({"label": character["name"], "actor": "", "image": image})
        return "jikan", cast

    def lookup_cast(self, title: str) -> tuple[str, list[dict]] | None:
        for provider in (self._tmdb_cast, self._jikan_cast):
            try:
                found = provider(title)
            except (OSError, ValueError, KeyError) as error:   # offline, rate limited, unexpected payload
                print(f"[ONLINE-ABGLEICH] {provider.__name__} nicht verfuegbar: {error}", flush=True)
                continue
            if found and found[1]:
                return found
        return None

    # -- reference embeddings ----------------------------------------------
    def _embed_reference(self, data: bytes):
        import cv2
        image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            return None
        found = self.faces._matcher._embed_best_face(image, self.faces._matcher._load_detector(), self.faces._matcher._load_recognizer())
        return None if found is None else np.asarray(found[0], dtype=np.float32).reshape(-1)

    def _references(self, series_id: str, cast: list[dict]) -> list[dict]:
        cache = self.config.paths.project_root / "runtime" / "web_references" / series_id
        cache.mkdir(parents=True, exist_ok=True)
        references = []
        for index, member in enumerate(cast):
            target = cache / f"{index:03d}_{hashlib.sha1(member['image'].encode()).hexdigest()[:12]}.jpg"
            try:
                data = target.read_bytes() if target.is_file() else self._download(member["image"])
                if not target.is_file():
                    target.write_bytes(data)
            except OSError:
                continue
            vector = self._embed_reference(data)
            if vector is not None:
                references.append({**member, "vector": _normalize(vector)})
        return references

    # -- matching -----------------------------------------------------------
    def link_series(self, series_id: str, auto_assign: bool | None = None, reenable_auto: bool = False) -> dict:
        if not self.settings["enabled"]:
            return {"status": "disabled"}
        self.faces._ensure_tables()
        auto = self.settings["auto_assign"] if auto_assign is None else auto_assign
        with self.database.connect() as connection:
            if reenable_auto:
                connection.execute("DELETE FROM face_online_optout WHERE series_id=?", (series_id,))
            if connection.execute("SELECT 1 FROM face_online_optout WHERE series_id=?", (series_id,)).fetchone():
                auto = False   # a person undid an automatic assignment here; only suggest from now on
            title = (connection.execute("SELECT title FROM series WHERE series_id=?", (series_id,)).fetchone() or [None])[0]
            clusters = connection.execute(
                "SELECT cluster_id,centroid,status FROM face_clusters WHERE series_id=? AND status='proposed' "
                "AND cluster_id NOT IN (SELECT cluster_id FROM face_cluster_blocks)", (series_id,)).fetchall()
            characters = connection.execute("SELECT character_id,canonical_name FROM characters WHERE series_id=? AND active=1", (series_id,)).fetchall()
        if not title:
            raise ValueError(f"Unknown series: {series_id}")
        if not clusters:
            return {"status": "no-clusters", "hint": "Run cluster-faces first."}
        looked_up = self.lookup_cast(title)
        if not looked_up:
            return {"status": "no-cast-found", "hint": "No match for this title; for live-action series set web_references.tmdb_api_key in config.yaml."}
        provider, cast = looked_up
        references = self._references(series_id, cast)
        if not references:
            return {"status": "no-usable-reference-faces", "provider": provider, "cast": len(cast)}
        matrix = np.stack([r["vector"] for r in references])

        applied, suggested = [], 0
        for cluster in clusters:
            centre = _normalize(np.frombuffer(cluster["centroid"], dtype=np.float32))
            per_label: dict[str, float] = {}
            for reference, score in zip(references, matrix @ centre):
                per_label[reference["label"]] = max(per_label.get(reference["label"], -1.0), float(score))
            ranked = sorted(per_label.items(), key=lambda item: item[1], reverse=True)
            label, similarity = ranked[0]
            margin = similarity - (ranked[1][1] if len(ranked) > 1 else 0.0)
            if similarity < SUGGEST_SIMILARITY_MIN:
                continue
            matches = sorted(((name_score(label, c["canonical_name"]), c["character_id"]) for c in characters), reverse=True)
            character_id = matches[0][1] if matches and matches[0][0] >= NAME_MATCH_MIN and (
                len(matches) == 1 or matches[0][0] > matches[1][0]) else None
            actor = next((r["actor"] for r in references if r["label"] == label), "")
            with self.database.connect() as connection:
                connection.execute(
                    "INSERT OR REPLACE INTO face_cluster_suggestions(cluster_id,label,actor,character_id,similarity,source) VALUES(?,?,?,?,?,?)",
                    (cluster["cluster_id"], label, actor, character_id, similarity, provider))
            if auto and character_id and similarity >= AUTO_SIMILARITY_MIN and margin >= MARGIN_MIN:
                self.faces.assign_cluster(cluster["cluster_id"], character_id, match_rest=False)
                applied.append({"cluster_id": cluster["cluster_id"], "character_id": character_id, "label": label, "similarity": round(similarity, 3)})
            else:
                suggested += 1
        if applied:
            self.faces.match_open_faces(series_id)
        return {"status": "done", "provider": provider, "references": len(references), "applied": applied, "suggested": suggested}
