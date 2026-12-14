from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import secrets
import subprocess
import threading
import socket
import sqlite3
import sys
import time
import uuid
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import urlopen
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .db import Database
from .services.character_review import CharacterReviewService
from .services.relationship_review import RelationshipReviewService
from .services.profile_review import ProfileReviewService
from .config import load_config
from .logging_config import configure_logging, get_logger
from .services.render_readiness import render_readiness

LOCAL_ADDRESSES = {"127.0.0.1", "::1"}


class Coordinator:
    ROLES = {"coordinator-only", "coordinator-worker", "worker"}

    def __init__(self, host: str = "127.0.0.1", port: int = 8770) -> None:
        self.host = host
        self.port = port
        self.state_path = Path.cwd() / "runtime" / "coordinator_state.json"
        self.profiles = self._load_profiles()
        self.restart_generation = self._load_restart_generation()
        master = self.profiles.get("master", {})
        self.workers: dict[str, dict] = {"master": {"name": os.environ.get("COMPUTERNAME") or "master", "platform": os.sys.platform, "role": master.get("role", "master-worker"), "last_seen": datetime.now(timezone.utc).isoformat()}}
        self.lock = threading.Lock()
        self.admin_token = self._load_or_create_admin_token()
        # Dashboard tasks share the coordinator's single execution slot.
        self.background_jobs: dict[str, dict] = {}
        self.background_queue = {}
        self.queue_order_path = self.state_path.with_name("queue_order.json")
        try:
            self.queue_order = json.loads(self.queue_order_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.queue_order = []
        self.cancelled_background_jobs: set[str] = set()
        self.background_state_path = self.state_path.with_name("background_jobs.json")
        if self.background_state_path.exists():
            self.background_jobs = json.loads(self.background_state_path.read_text(encoding="utf-8"))
            for kind, item in self.background_jobs.items():
                if item["status"] in {"running", "pending"}:
                    item["status"] = "pending"
                    self.background_queue[kind] = (item["queued_at"], lambda kind=kind: self._execute_background(kind))

    def _load_or_create_admin_token(self) -> str:
        """One local-only admin token per project. Never sent over the network except as a header value."""
        token_path = Path.cwd() / "runtime" / "admin_token.txt"
        try:
            token = token_path.read_text(encoding="utf-8").strip()
            if token: return token
        except OSError:
            pass
        token = secrets.token_urlsafe(24)
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(token, encoding="utf-8")
        return token

    def is_admin(self, presented_token: str | None) -> bool:
        return bool(presented_token) and hmac.compare_digest(presented_token, self.admin_token)

    def set_job(self, kind: str, status: str, detail) -> None:
        with self.lock:
            previous = self.background_jobs.get(kind, {})
            if previous.get('status') == 'cancelled':
                return
            self.background_jobs[kind] = {
                **previous, "kind": kind, "status": status,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "detail": detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)[:2000],
            }
            if "queued_at" in previous:
                self._save_background_jobs()

    def _save_background_jobs(self) -> None:
        """Called under self.lock. Episode execution already persists in SQLite."""
        jobs = {kind: item for kind, item in self.background_jobs.items() if "queued_at" in item}
        temporary = self.background_state_path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(jobs, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(self.background_state_path)

    def _execute_background(self, kind: str) -> None:
        with self.lock:
            item = dict(self.background_jobs[kind])
        self.set_job(kind, "running", item.get("detail", ""))
        try:
            detail = self._perform_background(kind, item)
            self.set_job(kind, "completed", detail)
        except Exception as error:
            get_logger("background_jobs").exception("Dashboard-Aufgabe %s fehlgeschlagen", kind)
            self.set_job(kind, "failed", str(error)[:2000])

    def _perform_background(self, kind: str, item: dict):
        root = Path.cwd().resolve()
        database = Database(root / "Series" / "series.db")
        config = load_config(root / "config.yaml")
        series_id = item["series_id"]
        if kind.startswith("import_series:"):
            from . import cli_jobs
            from .services.importer import EpisodeImporter

            source = (root / item["source_path"]).resolve()
            if (root / "Series_Source").resolve() not in source.parents or not source.is_dir():
                raise ValueError("Der gewählte NAS-Serienordner ist nicht verfügbar.")
            title = item["series_title"]
            total = sum(1 for _ in source.rglob("*.mp4"))

            def progress(index: int, filename: str, state: str) -> None:
                if self.background_cancelled(kind):
                    raise RuntimeError("Import wurde nach der aktuellen Datei abgebrochen.")
                self.set_job(kind, "running", {"series_id": series_id, "title": title,
                                              "current": index, "total": total, "file": filename, "state": state})

            results = EpisodeImporter(config, database).import_folder(source, series_id, title, progress=progress)
            if self.background_cancelled(kind):
                return {}
            counts = {state: sum(result.status == state for result in results)
                      for state in ("imported", "already_imported", "resumed", "failed")}
            analysis = cli_jobs.start("analyze-series", {"series_id": series_id}, job_id=item["analysis_job_id"])
            return {"series_id": series_id, "title": title, "total": total, **counts, "analysis_job_id": analysis["job_id"]}

        from .services.voice_identity import VoiceIdentityService
        service = VoiceIdentityService(config, database)
        if kind == "embed_voices":
            return [{"episode_id": r.episode_id, "embedded": r.embedded, "status": r.status}
                    for r in service.embed_series(series_id)]
        if kind == "cluster_voices":
            return service.cluster_series(series_id, item.get("force", False))
        if kind == "build_voice_references":
            return service.build_references(series_id)
        raise ValueError(f"Unbekannter Dashboard-Auftrag: {kind}")

    def run_background(self, kind: str, *, series_id: str, series_title: str = "", **payload) -> bool:
        with self.lock:
            previous = self.background_jobs.get(kind)
            if previous and previous["status"] in {"running", "pending"}:
                return False
            queued_at = datetime.now(timezone.utc).isoformat()
            self.cancelled_background_jobs.discard(kind)
            self.background_jobs[kind] = {
                **payload, "kind": kind, "status": "pending", "detail": "", "series_id": series_id,
                "series_title": series_title, "queued_at": queued_at, "analysis_job_id": str(uuid.uuid4()),
            }
            try:
                self._save_background_jobs()
            except OSError:
                if previous is None:
                    self.background_jobs.pop(kind)
                else:
                    self.background_jobs[kind] = previous
                raise
            self.background_queue[kind] = (queued_at, lambda: self._execute_background(kind))
        return True

    def cancel_background(self, kind: str) -> bool:
        """Request cooperative cancellation; importers stop after their current file."""
        with self.lock:
            if self.background_jobs.get(kind, {}).get("status") != "running": return False
            self.cancelled_background_jobs.add(kind)
            self.background_jobs[kind] = {**self.background_jobs[kind], "status": "cancelled", "detail": "Abbruch angefordert; die aktuelle Datei wird sauber abgeschlossen."}
            self._save_background_jobs()
            return True

    def background_cancelled(self, kind: str) -> bool:
        with self.lock: return kind in self.cancelled_background_jobs

    def ensure_local_llm(self) -> dict:
        """Start the project's own llama.cpp server when the dashboard is used.

        Models remain NAS-local.  ``start.py`` still owns resumable downloads on a full
        project start; this path makes an already provisioned model available after a
        lightweight coordinator restart as well.
        """
        from .config import load_config
        config = load_config(Path.cwd() / "config.yaml")
        try:
            with urlopen(config.llm.base_url.rstrip("/") + "/health", timeout=2) as response:
                if response.status == 200: return {"ready": True, "started": False}
        except OSError:
            pass
        model_root = Path.cwd() / "models" / "llm"
        model = (model_root / config.llm.model_file) if config.llm.model_file else next(iter(sorted(model_root.glob("*.gguf"), key=lambda item: item.stat().st_mtime, reverse=True)), None)
        executable_name = "llama-server.exe" if os.name == "nt" else "llama-server"
        executable = next((Path.cwd() / "runtime" / "llamacpp").rglob(executable_name), None)
        if not model or not model.is_file():
            raise RuntimeError("Kein lokales LLM-Modell vorhanden. Der Web-Start lädt es automatisch über start.py nach models/llm herunter.")
        if not executable or not executable.is_file():
            raise RuntimeError("llama.cpp fehlt. Bitte SeriesAI einmal vollständig über die Webseite starten; start.py lädt den lokalen Server nach runtime/llamacpp.")
        from urllib.parse import urlsplit
        endpoint = urlsplit(config.llm.base_url); host, port = endpoint.hostname or "127.0.0.1", endpoint.port or 11435
        log_path = Path.cwd() / "runtime" / "logs" / "llm.log"; log_path.parent.mkdir(parents=True, exist_ok=True)
        handle = log_path.open("ab")
        subprocess.Popen([str(executable), "-m", str(model), "--host", host, "--port", str(port), "-c", str(config.llm.ctx_size), "-ngl", str(config.llm.gpu_layers), "--jinja"], cwd=Path.cwd(), stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
        return {"ready": False, "started": True, "model": model.name}

    def delete_background(self, kind: str) -> bool:
        """Remove a waiting dashboard job or a finished history entry."""
        with self.lock:
            job = self.background_jobs.get(kind)
            if not job or job.get("status") == "running":
                return False
            self.background_jobs.pop(kind, None)
            self.background_queue.pop(kind, None)
            self._save_background_jobs()
            self.cancelled_background_jobs.discard(kind)
            return True

    def _load_profiles(self) -> dict[str, dict]:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            # Migrate the early single-master setting without losing it.
            profiles = state.get("profiles", {})
            if not profiles and state.get("master_role"):
                profiles = {"master": {"role": state["master_role"]}}
            return {key: value for key, value in profiles.items() if value.get("role") in self.ROLES}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_profiles(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"profiles": self.profiles, "restart_generation": self.restart_generation}, indent=2, sort_keys=True), encoding="utf-8")
        temporary.replace(self.state_path)

    def _load_restart_generation(self) -> int:
        try:
            return int(json.loads(self.state_path.read_text(encoding="utf-8")).get("restart_generation", 0))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return 0

    def status(self) -> dict:
        with self.lock:
            nodes = [{"id": worker_id, **worker} for worker_id, worker in self.workers.items()]
            result = {"pid": os.getpid(), "workers": len(self.workers), "worker_nodes": nodes, "master": self.workers["master"]["name"], "restart_generation": self.restart_generation, "background_jobs": dict(self.background_jobs)}
        result["pipeline"] = self._pipeline_status()
        result["queue_order"] = self.queue_order
        return result

    @staticmethod
    def _pipeline_status() -> dict:
        database = Path.cwd() / "Series" / "series.db"
        if not database.exists(): return {"available": False}
        try:
            with sqlite3.connect(database, timeout=1) as connection:
                total = connection.execute("SELECT COUNT(*) FROM episodes").fetchone()[0]
                audio = connection.execute("SELECT COUNT(DISTINCT episode_id) FROM import_artifacts WHERE artifact_type='audio_16khz_mono' AND status='completed'").fetchone()[0]
                scenes = connection.execute("SELECT COUNT(DISTINCT episode_id) FROM analysis_runs WHERE stage_name='scene_detection' AND status='completed'").fetchone()[0]
                transcripts = connection.execute("SELECT COUNT(*) FROM transcripts WHERE status='completed'").fetchone()[0]
                active = [dict(episode_id=row[0], stage=row[1], started_at=row[2]) for row in connection.execute("SELECT episode_id, stage_name, started_at FROM analysis_runs WHERE status='running' ORDER BY started_at")]
                active += [dict(episode_id=row[0], stage=row[1], started_at=row[2], progress=row[3]) for row in connection.execute("SELECT job_id, job_type, updated_at, progress FROM generation_jobs WHERE status='running' ORDER BY updated_at")]
                semantic_completed = connection.execute("SELECT COUNT(*) FROM analysis_runs WHERE stage_name='semantic_analysis' AND status='completed'").fetchone()[0]
                semantic_failed = connection.execute("SELECT COUNT(*) FROM analysis_runs WHERE stage_name='semantic_analysis' AND status='failed'").fetchone()[0]
                semantic_failures = [dict(episode_id=row[0], error=row[1]) for row in connection.execute("SELECT episode_id, error_message FROM analysis_runs WHERE stage_name='semantic_analysis' AND status='failed' ORDER BY started_at")]
                candidate_count = connection.execute("SELECT COUNT(*) FROM character_candidates WHERE status='proposed'").fetchone()[0]
                approved_character_count = connection.execute("SELECT COUNT(*) FROM characters").fetchone()[0]
                profile_proposals = connection.execute("SELECT COUNT(*) FROM character_profile_proposals WHERE status='proposed'").fetchone()[0]
                profile_proposals_total = connection.execute("SELECT COUNT(*) FROM character_profile_proposals").fetchone()[0]
                relationship_proposals = connection.execute("SELECT COUNT(*) FROM relationship_proposals WHERE status='proposed'").fetchone()[0]
                relationship_proposals_total = connection.execute("SELECT COUNT(*) FROM relationship_proposals").fetchone()[0]
                try:
                    voice_clusters_total = connection.execute("SELECT COUNT(*) FROM voice_clusters").fetchone()[0]
                    voice_clusters_approved = connection.execute("SELECT COUNT(*) FROM voice_clusters WHERE status='approved'").fetchone()[0]
                except sqlite3.OperationalError:
                    voice_clusters_total = voice_clusters_approved = 0   # older DB not yet migrated
                # Scope the progress/ETA summary to jobs that still have unfinished work: an old, fully
                # cancelled test job's leftover 'completed' shots must not be counted into a different,
                # currently rendering job's totals (they used to inflate "X / Y" and the ETA together).
                active_job_ids = [row[0] for row in connection.execute("SELECT DISTINCT job_id FROM generation_job_items WHERE item_type='shot' AND status IN ('pending','retry','rendering')")]
                if active_job_ids:
                    placeholders = ",".join("?" * len(active_job_ids))
                    queue_counts = {row[0]: row[1] for row in connection.execute(f"SELECT status,COUNT(*) FROM generation_job_items WHERE job_id IN ({placeholders}) GROUP BY status", active_job_ids)}
                else:
                    queue_counts = {row[0]: row[1] for row in connection.execute("SELECT status,COUNT(*) FROM generation_job_items GROUP BY status")}
                rendering = connection.execute("SELECT job_id,sequence_number,worker_id,started_at,checkpoint_json FROM generation_job_items WHERE item_type='shot' AND status='rendering' ORDER BY started_at LIMIT 1").fetchone()
                # Only the most recent completions: older shots may have used a different backend/resolution and would skew the estimate.
                completed_durations = connection.execute("SELECT AVG(duration) FROM (SELECT (julianday(finished_at)-julianday(started_at))*86400 AS duration FROM generation_job_items WHERE item_type='shot' AND status='completed' AND finished_at IS NOT NULL AND started_at IS NOT NULL ORDER BY finished_at DESC LIMIT 20)").fetchone()[0]
                avg = connection.execute("SELECT AVG((julianday(finished_at)-julianday(started_at))*86400) FROM analysis_runs WHERE stage_name='transcription' AND status='completed' AND finished_at IS NOT NULL").fetchone()[0]
            readiness = render_readiness(load_config(Path.cwd() / "config.yaml"))
            # A cancelled shot will never render; counting it as still-remaining work wildly inflates the ETA
            # once old test/aborted jobs pile up in the same table.
            active_counts = {status: count for status, count in queue_counts.items() if status != "cancelled"}
            total_shots = sum(active_counts.values()); remaining = total_shots - active_counts.get("completed", 0)
            current_shot, render_state, render_block_reason = None, "idle", None
            if rendering:
                try:
                    render_age_seconds = max(0, int((datetime.now(timezone.utc) - datetime.fromisoformat(rendering[3])).total_seconds()))
                except (TypeError, ValueError):
                    render_age_seconds = None
                if not readiness.get("api_online"):
                    # This is an intentional wait state, never a failed render: the
                    # claim, prompt metadata and queue order stay untouched until the
                    # private renderer comes back on its own loopback endpoint.
                    render_state, render_block_reason = "blocked", "Wartet auf private SeriesAI-ComfyUI (127.0.0.1:8189); die Render-Warteschlange bleibt unverändert und wird danach fortgesetzt."
                elif render_age_seconds is not None and render_age_seconds > 3600:
                    render_state, render_block_reason = "stalled", "Der Render-Shot meldet seit über einer Stunde keinen Abschluss."
                else:
                    render_state = "rendering"
                current_shot = {"job_id": rendering[0], "sequence_number": rendering[1], "worker_id": rendering[2], "started_at": rendering[3], "status": render_state, "age_seconds": render_age_seconds, "specification": json.loads(rendering[4] or "{}")} 
            render_eta_seconds = int(completed_durations * remaining) if render_state == "rendering" and completed_durations and remaining else None
            return {"available": True, "episodes": total, "audio": audio, "scenes": scenes, "transcripts": transcripts, "active": active, "semantic_completed": semantic_completed, "semantic_failed": semantic_failed, "semantic_failures": semantic_failures, "character_candidates": candidate_count, "approved_characters": approved_character_count, "profile_proposals": profile_proposals, "profile_proposals_total": profile_proposals_total, "relationship_proposals": relationship_proposals, "relationship_proposals_total": relationship_proposals_total, "voice_clusters_total": voice_clusters_total, "voice_clusters_approved": voice_clusters_approved, "queue_counts": queue_counts, "current_shot": current_shot, "render_state": render_state, "render_block_reason": render_block_reason, "render_queue_preserved": render_state == "blocked", "render_total_shots": total_shots, "render_eta_seconds": render_eta_seconds, "render_seconds_per_shot": int(completed_durations) if completed_durations else None, "render_readiness": readiness, "transcription_eta_seconds": int(avg * (audio - transcripts)) if avg and audio > transcripts else None}
        except sqlite3.Error as error:
            return {"available": False, "error": str(error)}

    def register(self, payload: dict) -> dict:
        name = payload.get("name", "unknown")
        platform = payload.get("platform", "unknown")
        worker_id = payload.get("client_id") or f"{name.lower()}::{platform.lower()}"
        intensity = payload.get("work_intensity")
        with self.lock:
            saved = self.profiles.get(worker_id, {})
            self.workers[worker_id] = {"name": name, "platform": platform, "role": saved.get("role", "worker"), "last_seen": datetime.now(timezone.utc).isoformat()}
            if intensity: self.workers[worker_id]["work_intensity"] = intensity
            self.profiles[worker_id] = {"name": name, "platform": platform, "role": self.workers[worker_id]["role"]}
            self._save_profiles()
        return {"worker_id": worker_id}

    def touch_worker(self, worker_id: str) -> None:
        """Record that this worker is still alive, so the stale-worker recovery sweep leaves its shot alone."""
        with self.lock:
            if worker_id in self.workers:
                self.workers[worker_id]["last_seen"] = datetime.now(timezone.utc).isoformat()

    def stale_worker_ids(self, timeout_seconds: float) -> list[str]:
        cutoff = datetime.now(timezone.utc).timestamp() - timeout_seconds
        with self.lock:
            stale = []
            for worker_id, worker in self.workers.items():
                if worker_id == "master": continue
                last_seen = worker.get("last_seen")
                try:
                    seen_at = datetime.fromisoformat(last_seen).timestamp() if last_seen else 0
                except ValueError:
                    seen_at = 0
                if seen_at < cutoff: stale.append(worker_id)
            return stale

    def set_role(self, worker_id: str, role: str) -> dict:
        if role not in self.ROLES:
            raise ValueError(f"Unknown worker role: {role}")
        with self.lock:
            if worker_id not in self.workers:
                raise KeyError(worker_id)
            if worker_id == "master" and role == "worker":
                raise ValueError("The master must remain a coordinator.")
            self.workers[worker_id]["role"] = role
            self.profiles[worker_id] = {**self.profiles.get(worker_id, {}), **self.workers[worker_id]}
            self._save_profiles()
            return {"worker_id": worker_id, "role": role}

    def restart(self) -> None:
        """Reload the coordinator code after replying to the dashboard request."""
        threading.Timer(0.25, self._restart_process).start()

    def restart_all(self) -> None:
        with self.lock:
            self.restart_generation += 1
            self._save_profiles()
        self.restart()

    def _restart_process(self) -> None:
        os.execv(sys.executable, [sys.executable, "-m", "seriesai.coordinator", "--host", self.host, "--port", str(self.port)])


def handler_factory(coordinator: Coordinator):
    class Handler(BaseHTTPRequestHandler):
        # HTTP/1.1 (with Accept-Ranges below) lets Chrome's <audio>/<video> probe file length and
        # seek via Range requests; on plain HTTP/1.0 those probes stall (readyState never leaves 0).
        protocol_version = "HTTP/1.1"
        def _json(self, code: int, body: dict) -> None:
            encoded = json.dumps(body).encode()
            # Gate and browsers must never reuse an older API response after a
            # coordinator reload.  In particular this made newly added source
            # folders look as if they did not exist.
            self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Cache-Control", "no-store, max-age=0"); self.send_header("Pragma", "no-cache"); self.send_header("Content-Length", str(len(encoded))); self.end_headers(); self.wfile.write(encoded)
        def _admin(self) -> bool:
            # Gate proxies protected dashboard requests from the NAS loopback.
            # Browser-side buttons must not carry the secret token; direct remote
            # requests still require it.
            return self.client_address[0] in LOCAL_ADDRESSES or coordinator.is_admin(self.headers.get("X-SeriesAI-Admin"))
        def _require_admin(self) -> bool:
            if self._admin(): return True
            self._json(403, {"error": "Nur der Koordinator (Admin) darf das."}); return False
        def _file(self, path: Path, content_type: str) -> None:
            root = Path.cwd().resolve(); resolved = path.resolve()
            if root not in resolved.parents or not resolved.is_file():
                return self._json(404, {"error": "file not found"})
            size = resolved.stat().st_size
            range_header = self.headers.get("Range")
            start, end = 0, size - 1
            status = 200
            if range_header and range_header.startswith("bytes="):
                try:
                    range_start, _, range_end = range_header.removeprefix("bytes=").partition("-")
                    start = int(range_start) if range_start else 0
                    end = int(range_end) if range_end else size - 1
                    start, end = max(0, start), min(size - 1, end)
                    status = 206 if 0 <= start <= end < size else 200
                except ValueError:
                    start, end, status = 0, size - 1, 200
            with resolved.open("rb") as handle:
                handle.seek(start); data = handle.read(end - start + 1)
            self.send_response(status); self.send_header("Content-Type", content_type); self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(data)))
            if status == 206: self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(data)
        def do_GET(self) -> None:
            if self.path == "/status":
                return self._json(200, coordinator.status())
            if self.path == "/":
                return self._page()
            if self.path == "/admin/token":
                # Only a request originating on this machine (the coordinator itself) can read
                # the admin token; a browser on another PC always sees this as 403 and stays read-only.
                if self.client_address[0] not in LOCAL_ADDRESSES:
                    return self._json(403, {"error": "admin token is only available on the coordinator machine"})
                return self._json(200, {"token": coordinator.admin_token})
            if self.path == "/failures":
                from .services.failure_analysis import collect_failures
                try:
                    return self._json(200, collect_failures(Database(Path.cwd() / "Series" / "series.db"), Path.cwd()))
                except sqlite3.Error as error:
                    return self._json(500, {"error": str(error)})
            if self.path.startswith("/voice-clusters"):
                series_id = parse_qs(urlparse(self.path).query).get("series_id", [""])[0]
                if not series_id:
                    return self._json(400, {"error": "series_id is required"})
                database = Database(Path.cwd() / "Series" / "series.db")
                try:
                    from .services.voice_identity import VoiceIdentityService
                    return self._json(200, {"clusters": VoiceIdentityService(load_config(Path.cwd() / "config.yaml"), database).review_clusters(series_id)})
                except ModuleNotFoundError as error:
                    return self._json(503, {"error": f"Stimmen-Funktion ist noch nicht installiert: {error.name}. Bitte SeriesAI im Admin neu starten, damit die Abhaengigkeiten installiert werden."})
                except (ValueError, sqlite3.Error) as error:
                    return self._json(400, {"error": str(error)})
            if self.path.startswith("/voice-sample/"):
                return self._file(Path.cwd() / "Series" / "voice_review" / self.path.removeprefix("/voice-sample/"), "audio/wav")
            if self.path == "/cli/commands":
                from . import cli_jobs
                return self._json(200, {"commands": cli_jobs.describe_commands()})
            if self.path.startswith("/filesystem/browse"):
                query = parse_qs(urlparse(self.path).query)
                relative = query.get("path", [""])[0]
                kind = query.get("kind", ["file"])[0]
                if kind not in {"file", "folder"}:
                    return self._json(400, {"error": "kind must be file or folder"})
                root = Path.cwd().resolve()
                requested = Path(relative)
                target = (root / requested).resolve() if not requested.is_absolute() else requested.resolve()
                if target != root and root not in target.parents:
                    return self._json(400, {"error": "Only paths on the local NAS project share are allowed."})
                if not target.is_dir():
                    return self._json(400, {"error": "Selected NAS path is not a folder."})
                hidden = {".git", ".venv", "__pycache__"}
                try:
                    entries = [
                        {"name": child.name, "path": child.relative_to(root).as_posix(),
                         "kind": "folder" if child.is_dir() else "file",
                         "selectable": child.is_dir() if kind == "folder" else child.is_file()}
                        for child in sorted(target.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower()))
                        if child.name not in hidden
                    ]
                except OSError as error:
                    return self._json(500, {"error": f"NAS folder cannot be read: {error}"})
                return self._json(200, {"root": root.name,
                    "path": target.relative_to(root).as_posix() if target != root else ".",
                    "parent": target.parent.relative_to(root).as_posix() if target != root else None,
                    "kind": kind, "entries": entries})
            if self.path == "/cli/jobs":
                from . import cli_jobs
                return self._json(200, {"jobs": cli_jobs.recent()})
            if self.path.startswith("/cli/jobs/"):
                from . import cli_jobs
                try:
                    return self._json(200, cli_jobs.status(self.path.removeprefix("/cli/jobs/").strip("/")))
                except ValueError as error:
                    return self._json(404, {"error": str(error)})
            if self.path == "/episode-pipeline/queue":
                from .services.episode_pipeline import EpisodePipelineService
                database = Database(Path.cwd() / "Series" / "series.db")
                queue = EpisodePipelineService(load_config(Path.cwd() / "config.yaml"), database).queue_snapshot()
                # The episode pipeline is not the owner of already-created shot queues.
                # Expose unfinished render jobs here as well, so the common dashboard
                # job list cannot claim "0 läuft" while a renderer has an in-flight shot.
                with database.connect() as connection:
                    rows = connection.execute(
                        "SELECT j.job_id,j.series_id,j.status,"
                        "SUM(CASE WHEN i.status='completed' THEN 1 ELSE 0 END),"
                        "SUM(CASE WHEN i.status='pending' THEN 1 ELSE 0 END),"
                        "SUM(CASE WHEN i.status='retry' THEN 1 ELSE 0 END),"
                        "SUM(CASE WHEN i.status='rendering' THEN 1 ELSE 0 END) "
                        "FROM generation_jobs j JOIN generation_job_items i ON i.job_id=j.job_id "
                        "WHERE j.job_type='draft_shot_queue' AND i.item_type='shot' "
                        "GROUP BY j.job_id,j.series_id,j.status "
                        "HAVING SUM(CASE WHEN i.status IN ('pending','retry','rendering') THEN 1 ELSE 0 END)>0"
                    ).fetchall()
                for row in rows:
                    queue.append({
                        "job_id": row[0], "episode_code": row[0], "series_id": row[1],
                        "status": "blocked" if row[6] else "pending", "stage": "Render blockiert" if row[6] else "Render-Warteschlange",
                        "counts": {"completed": row[3], "pending": row[4], "retry": row[5], "rendering": row[6]},
                    })
                return self._json(200, {"queue": queue})
            if self.path == "/jobs/series-context":
                with sqlite3.connect(Path.cwd() / "Series" / "series.db") as connection:
                    return self._json(200, {
                        "titles": dict(connection.execute("SELECT series_id,title FROM series")),
                        "characters": dict(connection.execute("SELECT character_id,series_id FROM characters")),
                        "episodes": dict(connection.execute("SELECT episode_id,series_id FROM episodes")),
                        "jobs": dict(connection.execute("SELECT job_id,series_id FROM generation_jobs")),
                    })
            if self.path == "/series":
                with sqlite3.connect(Path.cwd() / "Series" / "series.db") as connection:
                    connection.row_factory = sqlite3.Row
                    rows = connection.execute(
                        "SELECT s.series_id,s.title,COUNT(DISTINCT e.episode_id) AS episodes, "
                        "COUNT(DISTINCT CASE WHEN scene.status='completed' THEN e.episode_id END) AS scenes_completed, "
                        "COUNT(DISTINCT CASE WHEN t.status='completed' THEN e.episode_id END) AS transcripts_completed, "
                        "COUNT(DISTINCT CASE WHEN semantic.status='completed' THEN e.episode_id END) AS semantic_completed, "
                        "COUNT(DISTINCT CASE WHEN active.status='running' THEN e.episode_id END) AS running_episodes "
                        "FROM series s LEFT JOIN episodes e ON e.series_id=s.series_id "
                        "LEFT JOIN analysis_runs scene ON scene.episode_id=e.episode_id AND scene.stage_name='scene_detection' "
                        "LEFT JOIN transcripts t ON t.episode_id=e.episode_id "
                        "LEFT JOIN analysis_runs semantic ON semantic.episode_id=e.episode_id AND semantic.stage_name='semantic_analysis' "
                        "LEFT JOIN analysis_runs active ON active.episode_id=e.episode_id "
                        "GROUP BY s.series_id,s.title ORDER BY s.title"
                    ).fetchall()
                # Database rows marked running can survive a coordinator or NAS
                # restart.  Only a live CLI job is shown as "läuft"; the other
                # rows are resumable work, not falsely presented as active.
                from . import cli_jobs
                live_analysis_ids = set()
                for job in cli_jobs.recent(limit=100):
                    argv = job.get("argv") or []
                    if job.get("command") == "analyze-series" and job.get("status") == "running" and "--series-id" in argv:
                        try: live_analysis_ids.add(argv[argv.index("--series-id") + 1])
                        except IndexError: pass
                series = []
                for row in rows:
                    item = dict(row)
                    item["analysis_running"] = item["series_id"] in live_analysis_ids
                    series.append(item)
                return self._json(200, {"series": series})
            if self.path == "/series/sources":
                root = Path.cwd().resolve(); source_root = root / "Series_Source"
                from .services.series_sources import known_source_folders
                known_folders = known_source_folders(root, Database(root / "Series" / "series.db"))
                entries = []
                if source_root.is_dir():
                    for folder in sorted((item for item in source_root.iterdir() if item.is_dir()), key=lambda item: item.name.lower()):
                        title = re.sub(r"^\d+\s*-\s*", "", folder.name).strip()
                        series_id = known_folders.get(folder.name) or re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")
                        entries.append({"path": folder.relative_to(root).as_posix(), "title": title, "series_id": series_id, "videos": sum(1 for _ in folder.rglob("*.mp4"))})
                return self._json(200, {"sources": entries})
            if self.path.startswith("/characters"):
                series_id = parse_qs(urlparse(self.path).query).get("series_id", [""])[0]
                if not series_id:
                    return self._json(400, {"error": "series_id is required"})
                with sqlite3.connect(Path.cwd() / "Series" / "series.db") as connection:
                    connection.row_factory = sqlite3.Row
                    rows = connection.execute("SELECT character_id,canonical_name FROM characters WHERE series_id=? AND active=1 ORDER BY canonical_name", (series_id,)).fetchall()
                return self._json(200, {"characters": [dict(row) for row in rows]})
            if self.path.startswith("/character-candidates"):
                series_id = parse_qs(urlparse(self.path).query).get("series_id", [""])[0]
                if not series_id:
                    return self._json(400, {"error": "series_id is required"})
                database = Database(Path.cwd() / "Series" / "series.db")
                status = parse_qs(urlparse(self.path).query).get("status", ["proposed"])[0]
                return self._json(200, {"candidates": CharacterReviewService(database).candidates(series_id, None if status == "all" else status)})
            if self.path.startswith("/character-profile-proposals"):
                series_id = parse_qs(urlparse(self.path).query).get("series_id", [""])[0]
                if not series_id:
                    return self._json(400, {"error": "series_id is required"})
                database = Path.cwd() / "Series" / "series.db"
                with sqlite3.connect(database) as connection:
                    rows = connection.execute(
                        "SELECT p.proposal_id,p.character_id,c.canonical_name,p.profile_json,p.evidence_json,p.confidence,p.status,p.created_at "
                        "FROM character_profile_proposals p JOIN characters c ON c.character_id=p.character_id "
                        "WHERE c.series_id=? ORDER BY c.canonical_name",
                        (series_id,),
                    ).fetchall()
                return self._json(200, {"proposals": [{"proposal_id": row[0], "character_id": row[1], "canonical_name": row[2], "profile": json.loads(row[3]), "evidence": json.loads(row[4]), "confidence": row[5], "status": row[6], "created_at": row[7]} for row in rows]})
            if self.path.startswith("/relationship-proposals"):
                series_id = parse_qs(urlparse(self.path).query).get("series_id", [""])[0]
                if not series_id:
                    return self._json(400, {"error": "series_id is required"})
                database = Path.cwd() / "Series" / "series.db"
                with sqlite3.connect(database) as connection:
                    rows = connection.execute(
                        "SELECT p.proposal_id,a.canonical_name,b.canonical_name,p.summary_de,p.evidence_json,p.co_mentioned_event_count,p.confidence,p.status "
                        "FROM relationship_proposals p JOIN characters a ON a.character_id=p.character_a_id "
                        "JOIN characters b ON b.character_id=p.character_b_id WHERE p.series_id=? "
                        "ORDER BY p.co_mentioned_event_count DESC,a.canonical_name,b.canonical_name",
                        (series_id,),
                    ).fetchall()
                return self._json(200, {"proposals": [{"proposal_id": row[0], "character_a": row[1], "character_b": row[2], "summary_de": row[3], "evidence": json.loads(row[4]), "event_count": row[5], "confidence": row[6], "status": row[7]} for row in rows]})
            if self.path.startswith("/episode-evidence"):
                episode_id = parse_qs(urlparse(self.path).query).get("episode_id", [""])[0]
                if not episode_id:
                    return self._json(400, {"error": "episode_id is required"})
                database = Path.cwd() / "Series" / "series.db"
                with sqlite3.connect(database) as connection:
                    episode = connection.execute("SELECT episode_id,season_number,episode_number,title FROM episodes WHERE episode_id=?", (episode_id,)).fetchone()
                    events = connection.execute("SELECT event_type,description FROM world_events WHERE source_episode_id=? ORDER BY occurred_at,world_event_id LIMIT 30", (episode_id,)).fetchall()
                if not episode:
                    return self._json(404, {"error": "episode not found"})
                return self._json(200, {"episode": {"episode_id": episode[0], "season_number": episode[1], "episode_number": episode[2], "title": episode[3]}, "events": [{"event_type": row[0], "description": row[1]} for row in events]})
            if self.path.startswith("/render-queue/worker/") and self.path.endswith("/inflight"):
                worker_id = self.path.removeprefix("/render-queue/worker/").removesuffix("/inflight").strip("/")
                coordinator.touch_worker(worker_id)
                database = Path.cwd() / "Series" / "series.db"
                with sqlite3.connect(database) as connection:
                    row = connection.execute("SELECT item_id,job_id,sequence_number,checkpoint_json FROM generation_job_items WHERE worker_id=? AND status='rendering' ORDER BY started_at LIMIT 1", (worker_id,)).fetchone()
                return self._json(200, {"item": None if not row else {"item_id": row[0], "job_id": row[1], "sequence_number": row[2], "specification": json.loads(row[3] or "{}")}})
            if self.path == "/render-queue":
                database = Path.cwd() / "Series" / "series.db"
                with sqlite3.connect(database) as connection:
                    # Show only the job(s) that still have unfinished shots; once nothing is
                    # active any more, fall back to the most recently created job so a just-
                    # finished episode's shots stay visible instead of dumping every job ever.
                    active_job_ids = [row[0] for row in connection.execute("SELECT DISTINCT job_id FROM generation_job_items WHERE item_type='shot' AND status IN ('pending','retry','rendering')")]
                    if not active_job_ids:
                        latest = connection.execute("SELECT job_id FROM generation_jobs WHERE job_type='draft_shot_queue' ORDER BY created_at DESC LIMIT 1").fetchone()
                        active_job_ids = [latest[0]] if latest else []
                    if active_job_ids:
                        placeholders = ",".join("?" * len(active_job_ids))
                        rows = connection.execute(f"SELECT i.item_id,i.job_id,i.sequence_number,i.status,i.worker_id,i.attempts,i.error_message,i.checkpoint_json FROM generation_job_items i WHERE i.item_type='shot' AND i.job_id IN ({placeholders}) ORDER BY i.job_id,i.sequence_number LIMIT 200", active_job_ids).fetchall()
                    else:
                        rows = []
                return self._json(200, {"items": [{"item_id": row[0], "job_id": row[1], "sequence_number": row[2], "status": row[3], "worker_id": row[4], "attempts": row[5], "error_message": row[6], "specification": json.loads(row[7] or "{}") } for row in rows]})
            if urlparse(self.path).path == "/face-clusters":
                from .services.face_identity import FaceIdentityService
                series_id = parse_qs(urlparse(self.path).query).get("series_id", [""])[0]
                return self._json(200, {"clusters": FaceIdentityService(None, Database(Path.cwd() / "Series" / "series.db")).cluster_overview(series_id)})
            if urlparse(self.path).path == "/character-images":
                series_id = parse_qs(urlparse(self.path).query).get("series_id", [""])[0]
                with sqlite3.connect(Path.cwd() / "Series" / "series.db") as connection:
                    connection.row_factory = sqlite3.Row
                    rows = connection.execute("""
                        SELECT v.reference_id, v.reference_kind, v.source_episode_id,
                               COALESCE(c.canonical_name, a.canonical_name, 'Unbekannte Person') AS name,
                               c.character_id
                        FROM visual_references v
                        LEFT JOIN characters c ON v.entity_type='character' AND c.character_id=v.entity_id
                        LEFT JOIN character_candidates a ON v.entity_type='character_candidate' AND a.candidate_id=v.entity_id
                        WHERE COALESCE(c.series_id, a.series_id, CASE WHEN v.entity_type='detected_face' THEN v.entity_id END)=?
                          AND v.reference_kind IN ('review_face','review_face_crop','approved_face','training_crop','confirmed_face','auto_face','detected_face','excluded_face')
                        ORDER BY name, v.source_episode_id, v.reference_id
                    """, (series_id,)).fetchall()
                return self._json(200, {"images": [dict(row) for row in rows]})
            if self.path.startswith("/reference-image"):
                candidate_id = parse_qs(urlparse(self.path).query).get("candidate_id", [""])[0]
                database = Path.cwd() / "Series" / "series.db"
                try:
                    with sqlite3.connect(database) as connection:
                        row = connection.execute("SELECT file_path FROM visual_references WHERE entity_type='character_candidate' AND entity_id=? AND reference_kind IN ('review_face_crop','review_face') ORDER BY CASE reference_kind WHEN 'review_face_crop' THEN 0 ELSE 1 END LIMIT 1", (candidate_id,)).fetchone()
                        reference_id = parse_qs(urlparse(self.path).query).get("reference_id", [""])[0]
                        if reference_id:
                            row = connection.execute(
                                "SELECT file_path FROM visual_references WHERE reference_id=? "
                                "AND entity_type IN ('character','character_candidate','detected_face') "
                                "AND reference_kind IN ('review_face','review_face_crop','approved_face','training_crop','confirmed_face','auto_face','detected_face','excluded_face')",
                                (reference_id,),
                            ).fetchone()
                    root = Path.cwd().resolve()
                    image = (root / row[0]).resolve() if row else None
                    if not image or root not in image.parents or not image.is_file():
                        return self._json(404, {"error": "reference image not found"})
                    data = image.read_bytes()
                    self.send_response(200); self.send_header("Content-Type", "image/jpeg"); self.send_header("Content-Length", str(len(data))); self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(data)
                    return
                except (OSError, sqlite3.Error):
                    return self._json(404, {"error": "reference image not found"})
            return self._json(404, {"error": "not found"})
        def do_POST(self) -> None:
            # Raw binary upload from a remote render worker. Handle it before
            # JSON parsing; files stream to a temporary sibling and become
            # visible only after the whole upload has arrived.
            if self.path.startswith("/render-queue/items/") and self.path.endswith("/upload"):
                item_id = self.path.removeprefix("/render-queue/items/").removesuffix("/upload").strip("/")
                worker_id = self.headers.get("X-SeriesAI-Worker", "").strip()
                coordinator.touch_worker(worker_id)
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not worker_id or length <= 0 or length > 8 * 1024 * 1024 * 1024:
                        raise ValueError("A worker ID and a file up to 8 GB are required.")
                    database = Database(Path.cwd() / "Series" / "series.db")
                    with database.connect() as connection:
                        row = connection.execute("SELECT checkpoint_json FROM generation_job_items WHERE item_id=? AND status='rendering' AND worker_id=?", (item_id, worker_id)).fetchone()
                    if not row: raise ValueError("Item is not claimed by this worker.")
                    specification = json.loads(row[0] or "{}")
                    root = Path.cwd().resolve(); output = (root / specification["output_path"]).resolve()
                    if root not in output.parents: raise ValueError("Unsafe output path.")
                    output.parent.mkdir(parents=True, exist_ok=True); temporary = output.with_suffix(output.suffix + ".uploading")
                    remaining = length
                    with temporary.open("wb") as handle:
                        while remaining:
                            block = self.rfile.read(min(1024 * 1024, remaining))
                            if not block: raise ValueError("Upload ended before Content-Length.")
                            handle.write(block); remaining -= len(block)
                    temporary.replace(output)
                    from .services.queue_worker import QueueWorkerService
                    result = QueueWorkerService(database).complete(item_id, worker_id, str(specification["output_path"]))
                    return self._json(200, result)
                except (KeyError, ValueError, OSError, sqlite3.Error) as error:
                    return self._json(400, {"error": str(error)})
            payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            if self.path == "/character-images/review":
                if not self._require_admin():
                    return
                with sqlite3.connect(Path.cwd() / "Series" / "series.db") as connection:
                    reference = connection.execute("""
                        SELECT v.reference_id, COALESCE(c.series_id,a.series_id,CASE WHEN v.entity_type='detected_face' THEN v.entity_id END)
                        FROM visual_references v
                        LEFT JOIN characters c ON v.entity_type='character' AND c.character_id=v.entity_id
                        LEFT JOIN character_candidates a ON v.entity_type='character_candidate' AND a.candidate_id=v.entity_id
                        WHERE v.reference_id=? AND v.reference_kind IN
                            ('review_face','review_face_crop','approved_face','training_crop','confirmed_face','auto_face','detected_face','excluded_face')
                    """, (payload.get("reference_id"),)).fetchone()
                    if not reference or not reference[1]:
                        return self._json(404, {"error": "Bild nicht gefunden."})
                    target = payload.get("character_id")
                    if target:
                        if not connection.execute(
                            "SELECT 1 FROM characters WHERE character_id=? AND series_id=?", (target, reference[1])
                        ).fetchone():
                            return self._json(400, {"error": "Bitte eine Figur derselben Serie auswählen."})
                        connection.execute(
                            "UPDATE visual_references SET entity_type='character',entity_id=?,reference_kind='confirmed_face' WHERE reference_id=?",
                            (target, reference[0]),
                        )
                    else:
                        connection.execute("UPDATE visual_references SET reference_kind='excluded_face' WHERE reference_id=?", (reference[0],))
                return self._json(200, {"saved": True})
            if self.path in ("/face-clusters/assign", "/face-clusters/reject", "/face-clusters/unassign"):
                if not self._require_admin(): return
                try:
                    cluster_id = str(payload.get("cluster_id") or "")
                    if self.path.endswith(("/reject", "/unassign")):
                        from .services.face_identity import FaceIdentityService
                        service = FaceIdentityService(None, Database(Path.cwd() / "Series" / "series.db"))
                        return self._json(200, service.reject_cluster(cluster_id) if self.path.endswith("/reject") else service.unassign_cluster(cluster_id))
                    # Naming also matches the rest of the series, so it runs as a visible job.
                    from . import cli_jobs
                    return self._json(202, cli_jobs.start("assign-face-cluster", {"cluster_id": cluster_id, "character_id": str(payload.get("character_id") or "")}))
                except (KeyError, ValueError) as error:
                    return self._json(400, {"error": str(error)})
            if self.path == "/cli/run":
                if not self._require_admin(): return
                try:
                    from . import cli_jobs
                    return self._json(202, cli_jobs.start(str(payload["command"]), payload.get("args") or {}))
                except ModuleNotFoundError as error:
                    return self._json(503, {"error": f"Dieser Job braucht noch die lokale Abhaengigkeit: {error.name}. Bitte SeriesAI im Admin neu starten, damit die Abhaengigkeiten installiert werden."})
                except (KeyError, ValueError) as error:
                    return self._json(400, {"error": str(error)})
            if self.path == "/render-queue/clear":
                if not self._require_admin(): return
                # Clear SeriesAI's render work and dashboard job history only.
                # Imported episodes, training material and already-generated files remain
                # untouched; they are not queue state and may be valuable source material.
                try:
                    database = Path.cwd() / "Series" / "series.db"
                    with sqlite3.connect(database) as connection:
                        connection.execute("PRAGMA foreign_keys=ON")
                        job_ids = [row[0] for row in connection.execute(
                            "SELECT DISTINCT job_id FROM generation_job_items WHERE item_type='shot'"
                        )]
                        item_count = connection.execute(
                            "SELECT COUNT(*) FROM generation_job_items WHERE item_type='shot'"
                        ).fetchone()[0]
                        if job_ids:
                            marks = ",".join("?" * len(job_ids))
                            connection.execute(f"DELETE FROM generation_job_items WHERE job_id IN ({marks})", job_ids)
                            connection.execute(f"DELETE FROM generation_jobs WHERE job_id IN ({marks})", job_ids)
                        pipeline_count = connection.execute(
                            "SELECT COUNT(*) FROM generation_jobs WHERE job_type='episode_pipeline'"
                        ).fetchone()[0]
                        connection.execute("DELETE FROM generation_jobs WHERE job_type='episode_pipeline'")
                    from . import cli_jobs
                    removed_cli = 0
                    if cli_jobs.JOBS_DIR.is_dir():
                        for path in cli_jobs.JOBS_DIR.iterdir():
                            if path.is_file() and path.suffix in {".json", ".log"}:
                                path.unlink(); removed_cli += 1
                    return self._json(200, {
                        "cleared": True, "render_jobs": len(job_ids), "render_items": item_count,
                        "pipeline_jobs": pipeline_count, "cli_history_files": removed_cli,
                        "preserved": "Series/Generated and all source/training material",
                    })
                except (OSError, sqlite3.Error) as error:
                    return self._json(500, {"error": str(error)})
            if self.path == "/episode-pipeline/start":
                if not self._require_admin(): return
                try:
                    # Do not create another doomed pipeline job when the local
                    # planner is absent.  The old behaviour accepted the job,
                    # then failed much later with only a generic timeout.
                    try:
                        with urlopen("http://127.0.0.1:11435/health", timeout=3) as health:
                            if health.status != 200: raise OSError(f"HTTP {health.status}")
                    except OSError as error:
                        return self._json(503, {"error": f"Das lokale Sprachmodell für die Episodenplanung ist nicht bereit ({error}). Es wurde kein Job angelegt; Details stehen in Fehlerdiagnose & Verlauf."})
                    from .services.episode_pipeline import EpisodePipelineService
                    series_id, idea, episode_code = str(payload["series_id"]), str(payload["idea"]), str(payload["episode_code"])
                    duration_minutes, notes = float(payload.get("duration_minutes", 22)), payload.get("notes")
                    character_ids = [str(value) for value in payload["character_ids"]] if payload.get("character_ids") else None
                    crossover_series_id = str(payload["crossover_series_id"]) if payload.get("crossover_series_id") else None
                    crossover_character_ids = [str(value) for value in payload["crossover_character_ids"]] if payload.get("crossover_character_ids") else None
                    database = Database(Path.cwd() / "Series" / "series.db")
                    service = EpisodePipelineService(load_config(Path.cwd() / "config.yaml"), database)
                    result = service.enqueue(series_id, idea, duration_minutes, episode_code, notes,
                                              character_ids=character_ids, crossover_series_id=crossover_series_id, crossover_character_ids=crossover_character_ids)
                    return self._json(202, {"started": True, **result})
                except (KeyError, ValueError) as error:
                    return self._json(400, {"error": str(error)})
            if self.path == "/llm/start":
                if not self._require_admin(): return
                try:
                    return self._json(202, coordinator.ensure_local_llm())
                except (OSError, RuntimeError, ValueError) as error:
                    return self._json(503, {"error": str(error)})
            if self.path == "/series/rescan-sources":
                if not self._require_admin():
                    return
                from .services.series_sources import reconnect_sources

                root = Path.cwd().resolve()
                try:
                    return self._json(200, reconnect_sources(root, Database(root / "Series" / "series.db")))
                except (OSError, sqlite3.Error) as error:
                    get_logger("series_sources").exception("Erneutes Einlesen der NAS-Quellen fehlgeschlagen")
                    return self._json(500, {"error": str(error)})
            if self.path == "/series/import-source":
                if not self._require_admin(): return
                try:
                    root = Path.cwd().resolve(); selected = Path(str(payload["path"]))
                    source = (root / selected).resolve() if not selected.is_absolute() else selected.resolve()
                    source_root = (root / "Series_Source").resolve()
                    if source_root not in source.parents or not source.is_dir():
                        raise ValueError("Bitte einen Serienordner aus Series_Source über die NAS-Auswahl wählen.")
                    series_id = re.sub(r"[^a-z0-9]+", "_", str(payload["series_id"]).lower()).strip("_")
                    title = str(payload["title"]).strip()
                    if not series_id or not title:
                        raise ValueError("Serienkennung und Titel fehlen.")
                    job_kind = f"import_series:{series_id}"
                    started = coordinator.run_background(job_kind, series_id=series_id, series_title=title,
                                                         source_path=source.relative_to(root).as_posix())
                    if not started:
                        return self._json(409, {"started": False, "error": f"Der Import für {title} läuft bereits. Fortschritt und mögliche Fehler stehen im Tab Jobs.", "series_id": series_id, "title": title})
                    return self._json(202, {"started": True, "series_id": series_id, "title": title})
                except (KeyError, ValueError, OSError) as error:
                    return self._json(400, {"error": str(error)})
            if self.path.startswith("/series/") and self.path.endswith("/rename"):
                if not self._require_admin(): return
                series_id = unquote(self.path.removeprefix("/series/").removesuffix("/rename").strip("/"))
                title = str(payload.get("title", "")).strip()
                if not title: return self._json(400, {"error": "Der Serienname darf nicht leer sein."})
                database = Database(Path.cwd() / "Series" / "series.db")
                with database.connect() as connection:
                    changed = connection.execute("UPDATE series SET title=? WHERE series_id=?", (title, series_id)).rowcount
                if not changed: return self._json(404, {"error": "Serie nicht gefunden."})
                return self._json(200, {"renamed": True, "series_id": series_id, "title": title})
            if self.path.startswith("/jobs/background/") and self.path.endswith("/cancel"):
                if not self._require_admin(): return
                kind = unquote(self.path.removeprefix("/jobs/background/").removesuffix("/cancel").strip("/"))
                if not kind.startswith("import_series:"):
                    return self._json(400, {"error": "Nur laufende Serienimporte können hier abgebrochen werden."})
                if not coordinator.cancel_background(kind):
                    return self._json(409, {"error": "Dieser Import läuft nicht mehr."})
                return self._json(202, {"cancelled": True, "job": kind})
            if self.path.startswith("/jobs/background/") and self.path.endswith("/delete"):
                if not self._require_admin(): return
                kind = unquote(self.path.removeprefix("/jobs/background/").removesuffix("/delete").strip("/"))
                if not coordinator.delete_background(kind):
                    return self._json(409, {"error": "Laufende oder wartende Jobs können nicht entfernt werden. Erst abbrechen oder abschließen lassen."})
                return self._json(200, {"deleted": True, "job": kind})
            if self.path.startswith("/jobs/cli/") and self.path.endswith("/retry"):
                if not self._require_admin(): return
                from . import cli_jobs
                job_id = unquote(self.path.removeprefix("/jobs/cli/").removesuffix("/retry").strip("/"))
                try:
                    with coordinator.lock:
                        result = cli_jobs.retry_failed(job_id)
                except ValueError as error:
                    return self._json(409, {"error": str(error)})
                return self._json(202, result)
            if self.path.startswith("/jobs/cli/") and self.path.endswith("/delete"):
                if not self._require_admin(): return
                from . import cli_jobs
                job_id = unquote(self.path.removeprefix("/jobs/cli/").removesuffix("/delete").strip("/"))
                try:
                    # The dashboard can display a history entry for one poll
                    # after another request has already removed its sidecar.
                    # Deletion is intentionally idempotent so that stale UI
                    # state disappears on refresh instead of showing an error.
                    with coordinator.lock:
                        if not cli_jobs.delete_finished(job_id): return self._json(200, {"deleted": False, "already_missing": True, "job_id": job_id})
                except ValueError as error:
                    return self._json(409, {"error": str(error)})
                return self._json(200, {"deleted": True, "job_id": job_id})
            if self.path == "/jobs/order":
                if not self._require_admin(): return
                order = payload.get("order")
                if not isinstance(order, list) or len(order) > 1000 or any(
                    not isinstance(key, str) or len(key) > 256 for key in order
                ):
                    return self._json(400, {"error": "Ungültige Job-Reihenfolge."})
                with coordinator.lock:
                    order = list(dict.fromkeys(order))
                    temporary = coordinator.queue_order_path.with_suffix(".tmp")
                    try:
                        temporary.write_text(json.dumps(order), encoding="utf-8")
                        temporary.replace(coordinator.queue_order_path)
                    except OSError:
                        get_logger("episode_queue").exception("Job-Reihenfolge konnte nicht gespeichert werden")
                        return self._json(500, {"error": "Reihenfolge konnte nicht gespeichert werden."})
                    coordinator.queue_order = order
                return self._json(200, {"order": coordinator.queue_order})
            if self.path.startswith("/jobs/pipeline/") and self.path.endswith("/move"):
                if not self._require_admin(): return
                job_id = unquote(self.path.removeprefix("/jobs/pipeline/").removesuffix("/move").strip("/"))
                direction = str(payload.get("direction", ""))
                if direction not in {"up", "down"}: return self._json(400, {"error": "Ungültige Richtung."})
                database = Database(Path.cwd() / "Series" / "series.db")
                with database.connect() as connection:
                    connection.execute("CREATE TABLE IF NOT EXISTS job_queue_priority (job_id TEXT PRIMARY KEY, priority INTEGER NOT NULL DEFAULT 0)")
                    rows = connection.execute("SELECT j.job_id FROM generation_jobs j LEFT JOIN job_queue_priority q ON q.job_id=j.job_id WHERE j.job_type='episode_pipeline' AND j.status='pending' ORDER BY COALESCE(q.priority,0) DESC,j.created_at").fetchall()
                    ids = [row[0] for row in rows]
                    if job_id not in ids: return self._json(409, {"error": "Nur wartende Episode-Jobs lassen sich umsortieren."})
                    index = ids.index(job_id); target = index - 1 if direction == "up" else index + 1
                    if 0 <= target < len(ids): ids[index], ids[target] = ids[target], ids[index]
                    for position, queued_id in enumerate(ids):
                        connection.execute("INSERT INTO job_queue_priority(job_id,priority) VALUES(?,?) ON CONFLICT(job_id) DO UPDATE SET priority=excluded.priority", (queued_id, (len(ids) - position) * 10))
                return self._json(200, {"order": ids})
            if self.path.startswith("/jobs/pipeline/") and self.path.endswith("/prioritize"):
                if not self._require_admin(): return
                job_id = unquote(self.path.removeprefix("/jobs/pipeline/").removesuffix("/prioritize").strip("/"))
                database = Database(Path.cwd() / "Series" / "series.db")
                with database.connect() as connection:
                    row = connection.execute("SELECT status FROM generation_jobs WHERE job_id=? AND job_type='episode_pipeline'", (job_id,)).fetchone()
                    if not row or row[0] != "pending": return self._json(409, {"error": "Nur wartende Episode-Jobs lassen sich vorziehen."})
                    connection.execute("CREATE TABLE IF NOT EXISTS job_queue_priority (job_id TEXT PRIMARY KEY, priority INTEGER NOT NULL DEFAULT 0)")
                    maximum = connection.execute("SELECT COALESCE(MAX(priority),0) FROM job_queue_priority").fetchone()[0]
                    connection.execute("INSERT INTO job_queue_priority(job_id,priority) VALUES(?,?) ON CONFLICT(job_id) DO UPDATE SET priority=excluded.priority", (job_id, maximum + 10))
                return self._json(200, {"prioritized": True, "job_id": job_id})
            if self.path.startswith("/jobs/pipeline/") and self.path.endswith("/retry"):
                if not self._require_admin(): return
                job_id = unquote(self.path.removeprefix("/jobs/pipeline/").removesuffix("/retry").strip("/"))
                database = Database(Path.cwd() / "Series" / "series.db")
                with database.connect() as connection:
                    changed = connection.execute("UPDATE generation_jobs SET status='pending',error_message=NULL,updated_at=? WHERE job_id=? AND job_type='episode_pipeline' AND status='failed'", (datetime.now(timezone.utc).isoformat(), job_id)).rowcount
                if not changed: return self._json(409, {"error": "Nur fehlgeschlagene Episode-Jobs können erneut eingeplant werden."})
                return self._json(202, {"retried": True, "job_id": job_id})
            if self.path.startswith("/jobs/pipeline/") and self.path.endswith("/delete"):
                if not self._require_admin(): return
                job_id = unquote(self.path.removeprefix("/jobs/pipeline/").removesuffix("/delete").strip("/"))
                database = Database(Path.cwd() / "Series" / "series.db")
                with database.connect() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    row = connection.execute("SELECT status FROM generation_jobs WHERE job_id=? AND job_type='episode_pipeline'", (job_id,)).fetchone()
                    if not row or row[0] not in {"pending", "failed", "completed", "cancelled"}:
                        return self._json(409, {"error": "Nur wartende oder beendete Episodenaufträge können entfernt werden."})
                    connection.execute("DELETE FROM generation_job_items WHERE job_id=?", (job_id,))
                    connection.execute("DELETE FROM generation_jobs WHERE job_id=?", (job_id,))
                return self._json(200, {"deleted": True, "job_id": job_id})
            if self.path.startswith("/voice-clusters/"):
                if not self._require_admin(): return
                try:
                    from .services.voice_identity import VoiceIdentityService
                    database = Database(Path.cwd() / "Series" / "series.db")
                    service = VoiceIdentityService(load_config(Path.cwd() / "config.yaml"), database)
                    if self.path.endswith("/assign"):
                        cluster_id = self.path.removeprefix("/voice-clusters/").removesuffix("/assign").strip("/")
                        return self._json(200, service.assign_cluster(cluster_id, str(payload["character_id"])))
                    if self.path.endswith("/reject"):
                        cluster_id = self.path.removeprefix("/voice-clusters/").removesuffix("/reject").strip("/")
                        return self._json(200, service.reject_cluster(cluster_id, is_extra=payload.get("is_extra") is True))
                    if self.path == "/voice-clusters/embed":
                        series_id = str(payload["series_id"])
                        started = coordinator.run_background("embed_voices", series_id=series_id)
                        return self._json(202 if started else 409, {"started": started})
                    if self.path == "/voice-clusters/cluster":
                        series_id = str(payload["series_id"])
                        started = coordinator.run_background("cluster_voices", series_id=series_id, force=bool(payload.get("force")))
                        return self._json(202 if started else 409, {"started": started})
                    if self.path == "/voice-clusters/build-references":
                        series_id = str(payload["series_id"])
                        started = coordinator.run_background("build_voice_references", series_id=series_id)
                        return self._json(202 if started else 409, {"started": started})
                except (KeyError, ValueError) as error:
                    return self._json(400, {"error": str(error)})
                return self._json(404, {"error": "not found"})
            if self.path == "/reference-image/crop":
                if not self._require_admin(): return
                try:
                    candidate_id = str(payload["candidate_id"])
                    x, y = float(payload["x"]), float(payload["y"])
                    if not (0 <= x <= 1 and 0 <= y <= 1):
                        raise ValueError("Coordinates must be normalized values between 0 and 1.")
                    database = Path.cwd() / "Series" / "series.db"
                    with sqlite3.connect(database) as connection:
                        row = connection.execute("SELECT file_path FROM visual_references WHERE entity_type='character_candidate' AND entity_id=? AND reference_kind='review_face'", (candidate_id,)).fetchone()
                    root = Path.cwd().resolve(); source = (root / row[0]).resolve() if row else None
                    if not source or root not in source.parents or not source.is_file():
                        raise ValueError("Original reference frame not found.")
                    import cv2
                    image = cv2.imread(str(source))
                    if image is None:
                        raise ValueError("Reference frame cannot be read.")
                    height, width = image.shape[:2]; crop_width, crop_height = max(96, int(width * .36)), max(96, int(height * .62))
                    left = min(max(0, int(x * width - crop_width / 2)), max(0, width - crop_width)); top = min(max(0, int(y * height - crop_height / 2)), max(0, height - crop_height))
                    target = root / "Series" / "reference_images" / "review" / "candidates" / f"{candidate_id}.jpg"; target.parent.mkdir(parents=True, exist_ok=True)
                    if not cv2.imwrite(str(target), image[top:top + crop_height, left:left + crop_width]):
                        raise ValueError("Cropped reference frame could not be saved.")
                    with sqlite3.connect(database) as connection:
                        updated = connection.execute(
                            "UPDATE visual_references SET file_path=?,quality_score=? WHERE entity_type='character_candidate' AND entity_id=? AND reference_kind='review_face_crop'",
                            (target.relative_to(root).as_posix(), 1.0, candidate_id),
                        ).rowcount
                        if not updated:
                            connection.execute("INSERT INTO visual_references(reference_id,entity_type,entity_id,reference_kind,file_path,quality_score) VALUES(?,?,?,?,?,?)", (str(uuid.uuid4()), "character_candidate", candidate_id, "review_face_crop", target.relative_to(root).as_posix(), 1.0))
                        connection.commit()
                    return self._json(200, {"candidate_id": candidate_id, "status": "cropped"})
                except (KeyError, ValueError, OSError, sqlite3.Error) as error:
                    return self._json(400, {"error": str(error)})
            if self.path == "/workers/register":
                return self._json(201, coordinator.register(payload))
            if self.path.startswith("/workers/") and self.path.endswith("/role"):
                if not self._require_admin(): return
                worker_id = self.path.removeprefix("/workers/").removesuffix("/role").strip("/")
                try:
                    return self._json(200, coordinator.set_role(worker_id, payload.get("role", "")))
                except KeyError:
                    return self._json(404, {"error": "worker not found"})
                except ValueError as error:
                    return self._json(400, {"error": str(error)})
            if self.path.startswith("/render-queue/") and self.path.endswith("/claim"):
                job_id = self.path.removeprefix("/render-queue/").removesuffix("/claim").strip("/")
                worker_id = str(payload.get("worker_id", "")).strip()
                if not worker_id:
                    return self._json(400, {"error": "worker_id is required"})
                coordinator.touch_worker(worker_id)
                try:
                    from .services.queue_worker import QueueWorkerService
                    database = Database(Path.cwd() / "Series" / "series.db")
                    claimed = QueueWorkerService(database).claim_next(job_id, worker_id)
                    return self._json(200, {"item": claimed})
                except ValueError as error:
                    return self._json(400, {"error": str(error)})
            if self.path == "/render-queue/claim-next":
                worker_id = str(payload.get("worker_id", "")).strip()
                if not worker_id:
                    return self._json(400, {"error": "worker_id is required"})
                coordinator.touch_worker(worker_id)
                from .services.queue_worker import QueueWorkerService
                database = Database(Path.cwd() / "Series" / "series.db")
                return self._json(200, {"item": QueueWorkerService(database).claim_next_any(worker_id)})
            if self.path.startswith("/workers/") and self.path.endswith("/heartbeat"):
                worker_id = self.path.removeprefix("/workers/").removesuffix("/heartbeat").strip("/")
                if not worker_id:
                    return self._json(400, {"error": "worker_id is required"})
                coordinator.touch_worker(worker_id)
                return self._json(200, {"worker_id": worker_id, "status": "alive"})
            if self.path.startswith("/render-queue/items/") and self.path.endswith("/submission"):
                item_id = self.path.removeprefix("/render-queue/items/").removesuffix("/submission").strip("/")
                try:
                    coordinator.touch_worker(str(payload.get("worker_id", "")))
                    from .services.queue_worker import QueueWorkerService
                    database = Database(Path.cwd() / "Series" / "series.db")
                    QueueWorkerService(database).record_backend_submission(item_id, str(payload["worker_id"]), str(payload.get("backend", "comfyui")), str(payload["prompt_id"]))
                    return self._json(200, {"item_id": item_id, "status": "submission_recorded"})
                except (KeyError, ValueError) as error:
                    return self._json(400, {"error": str(error)})
            if self.path.startswith("/render-queue/items/") and self.path.endswith("/complete"):
                item_id = self.path.removeprefix("/render-queue/items/").removesuffix("/complete").strip("/")
                try:
                    coordinator.touch_worker(str(payload.get("worker_id", "")))
                    from .services.queue_worker import QueueWorkerService
                    database = Database(Path.cwd() / "Series" / "series.db")
                    result = QueueWorkerService(database).complete(item_id, str(payload["worker_id"]), str(payload["output_path"]))
                    return self._json(200, result)
                except (KeyError, ValueError) as error:
                    return self._json(400, {"error": str(error)})
            if self.path.startswith("/render-queue/items/") and self.path.endswith("/fail"):
                item_id = self.path.removeprefix("/render-queue/items/").removesuffix("/fail").strip("/")
                try:
                    coordinator.touch_worker(str(payload.get("worker_id", "")))
                    from .services.queue_worker import QueueWorkerService
                    database = Database(Path.cwd() / "Series" / "series.db")
                    result = QueueWorkerService(database).fail(item_id, str(payload["worker_id"]), str(payload.get("error", "Unspecified local rendering error")), bool(payload.get("retry", True)))
                    return self._json(200, result)
                except (KeyError, ValueError) as error:
                    return self._json(400, {"error": str(error)})
            if self.path == "/control/restart":
                if not self._require_admin(): return
                coordinator.restart()
                return self._json(202, {"message": "Coordinator restart scheduled"})
            if self.path == "/control/restart-all":
                if not self._require_admin(): return
                coordinator.restart_all()
                return self._json(202, {"message": "All connected clients restart scheduled"})
            if self.path == "/characters/create":
                if not self._require_admin(): return
                try:
                    database = Database(Path.cwd() / "Series" / "series.db")
                    return self._json(201, CharacterReviewService(database).create_manual(str(payload["series_id"]), str(payload["character_id"]), str(payload["canonical_name"])))
                except (KeyError, ValueError) as error:
                    return self._json(400, {"error": str(error)})
            if self.path.startswith("/characters/") and self.path.endswith("/rename"):
                if not self._require_admin(): return
                character_id = self.path.removeprefix("/characters/").removesuffix("/rename").strip("/")
                try:
                    database = Database(Path.cwd() / "Series" / "series.db")
                    return self._json(200, CharacterReviewService(database).rename(character_id, str(payload["canonical_name"])))
                except (KeyError, ValueError) as error:
                    return self._json(400, {"error": str(error)})
            if self.path.startswith("/character-candidates/") and self.path.endswith("/approve"):
                if not self._require_admin(): return
                candidate_id = self.path.removeprefix("/character-candidates/").removesuffix("/approve").strip("/")
                try:
                    database = Database(Path.cwd() / "Series" / "series.db")
                    result = CharacterReviewService(database).approve(payload["series_id"], candidate_id, payload["character_id"], payload.get("canonical_name"))
                    return self._json(200, result)
                except (KeyError, ValueError) as error:
                    return self._json(400, {"error": str(error)})
            if self.path.startswith("/character-candidates/") and self.path.endswith("/reject"):
                if not self._require_admin(): return
                candidate_id = self.path.removeprefix("/character-candidates/").removesuffix("/reject").strip("/")
                try:
                    database = Database(Path.cwd() / "Series" / "series.db")
                    return self._json(200, CharacterReviewService(database).reject(payload["series_id"], candidate_id))
                except (KeyError, ValueError) as error:
                    return self._json(400, {"error": str(error)})
            if self.path.startswith("/relationship-proposals/") and self.path.endswith("/approve"):
                if not self._require_admin(): return
                proposal_id = self.path.removeprefix("/relationship-proposals/").removesuffix("/approve").strip("/")
                try:
                    database = Database(Path.cwd() / "Series" / "series.db")
                    return self._json(200, RelationshipReviewService(database).approve(payload["series_id"], proposal_id, payload.get("reviewer_note")))
                except (KeyError, ValueError) as error:
                    return self._json(400, {"error": str(error)})
            if self.path.startswith("/character-profile-proposals/") and self.path.endswith("/approve"):
                if not self._require_admin(): return
                proposal_id = self.path.removeprefix("/character-profile-proposals/").removesuffix("/approve").strip("/")
                try:
                    database = Database(Path.cwd() / "Series" / "series.db")
                    return self._json(200, ProfileReviewService(database).approve(proposal_id))
                except (KeyError, ValueError) as error:
                    return self._json(400, {"error": str(error)})
            if self.path.startswith("/relationship-proposals/") and self.path.endswith("/reject"):
                if not self._require_admin(): return
                proposal_id = self.path.removeprefix("/relationship-proposals/").removesuffix("/reject").strip("/")
                try:
                    database = Database(Path.cwd() / "Series" / "series.db")
                    return self._json(200, RelationshipReviewService(database).reject(payload["series_id"], proposal_id))
                except (KeyError, ValueError) as error:
                    return self._json(400, {"error": str(error)})
            return self._json(404, {"error": "not found"})
        def log_message(self, *_: object) -> None: pass

        def _page(self) -> None:
            page = """<!doctype html><html lang="de"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>SeriesAI Dashboard</title><style>:root{--bg:#0d1220;--panel:#151c2e;--panel2:#1c2540;--line:#2a3556;--text:#e6ebf7;--mute:#8e9ab8;--acc:#4cc2ff;--acc2:#f5c542;--ok:#58d68d;--warn:#f5b041;--err:#ec7063}*{box-sizing:border-box}body{font:14px/1.5 system-ui,Segoe UI,sans-serif;background:var(--bg);color:var(--text);margin:0;padding:0}main{max-width:1280px;margin:auto;padding:20px}h1{font-size:18px;margin:0 0 4px;color:var(--acc);letter-spacing:.5px}h2{font-size:16px;margin:18px 0 10px}h3{font-size:14px;margin:18px 0 8px;color:var(--mute);text-transform:uppercase;letter-spacing:.06em}.muted,small{color:var(--mute)}code{color:var(--acc2)}a{color:var(--acc)}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:14px;margin:16px 0}.card,li{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px}.value{font-size:26px;font-weight:600;color:var(--text)}ul{padding:0;display:grid;gap:10px;list-style:none}button,select,input,textarea{background:var(--panel2);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:7px 12px;font:inherit}button{cursor:pointer}button:hover{border-color:var(--acc)}button:disabled{opacity:.45;cursor:default}input:focus,select:focus,textarea:focus{outline:2px solid var(--acc);outline-offset:1px}.offline{color:var(--err)}.online{color:var(--ok)}body:not(.is-admin) .admin-only,body:not(.is-admin) select,body:not(.is-admin) button:not(.view-ok){display:none!important}.role-badge{float:right;font-size:12px;padding:3px 10px;border-radius:999px;border:1px solid var(--line);color:var(--mute)}.role-badge.admin{color:var(--ok);border-color:var(--ok)}.role-badge.worker{color:var(--mute)}audio{width:220px;vertical-align:middle}details.section{margin:16px 0;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 16px}details.section>summary{cursor:pointer;font-weight:600;font-size:16px;padding:2px 0;list-style:revert;color:var(--text)}details.section>summary{list-style:none;pointer-events:none}details.section>summary::-webkit-details-marker{display:none}details.section>summary::marker{content:""}details.section>summary h2,details.section>summary h3{display:inline;margin:0;font-size:16px;text-transform:none;letter-spacing:0;color:var(--text)}details.section>summary{margin-bottom:12px;padding-bottom:10px;border-bottom:1px solid var(--line)}details.section:not([open])>*:not(summary){display:none}header.top{display:flex;align-items:center;gap:20px;padding:10px 20px;background:var(--panel);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:6}header.top h1{font-size:18px;margin:0;color:var(--acc);letter-spacing:.5px;white-space:nowrap}header.top nav{display:flex;gap:4px;flex-wrap:wrap}header.top .tabbar{margin:0;padding:0;border:0;background:none;position:static;display:flex;gap:4px;flex-wrap:wrap}.notice{border-left:3px solid var(--warn);padding:10px 14px;background:#2a2417;border-radius:6px;font-size:13px;color:#e8d9b0;margin:0 0 16px}#jobpill{font-size:12px;color:var(--mute);margin-left:auto;max-width:36ch}#jobpill b{color:var(--acc2)}#connection{display:none;margin-left:0!important}#connection.offline{display:inline-block;color:var(--err)}header.top .role-badge,#roleBadge{display:none!important}header.top button{padding:5px 12px;font-size:13px;white-space:nowrap}header.top{flex-wrap:nowrap}header.top nav{flex:1 1 auto;min-width:0}header.top .role-badge{float:none;white-space:nowrap;margin-left:10px;vertical-align:middle;font-size:12px;font-weight:400;letter-spacing:0}#connection{margin-left:auto;white-space:nowrap;font-size:12px;padding:3px 10px;border-radius:999px;border:1px solid var(--line)}#connection.online{border-color:var(--ok)}#connection.offline{border-color:var(--err)}@media(max-width:760px){header.top{flex-wrap:wrap;gap:8px;padding:8px 12px}header.top nav{width:100%;order:3}}.tabbar{display:flex;flex-wrap:wrap;gap:4px;margin:16px -20px;padding:10px 20px;background:var(--panel);border-top:1px solid var(--line);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5}.tab-btn{background:none;border:0;color:var(--mute);border-radius:8px;padding:7px 12px}.tab-btn:hover{background:var(--panel2);color:var(--text)}.tab-btn.active{background:var(--panel2);color:var(--text);font-weight:600}@media(max-width:760px){main{padding:12px}.tabbar{margin:12px -12px;padding:8px 12px}.grid{grid-template-columns:repeat(auto-fill,minmax(140px,1fr))}}</style><header class="top"><h1>🎬 SeriesAI</h1><nav id="topnav"></nav><button id="jobpill" type="button" class="muted" title="Jobs anzeigen und verwalten"></button><span id="connection" class="muted">Verbinde ...</span></header><main><div class="notice"><b>So funktioniert SeriesAI:</b> Aus vorhandenen Folgen entsteht lokal ein Serien-Gehirn (Figuren, Beziehungen, Stimmen). Daraus werden neue Episoden geplant, gerendert und erst nach deiner Freigabe uebernommen. Alles laeuft lokal; der All-for-One-Hub verteilt nur Rechenarbeit.</div><p id="currentEpisode" class="muted" style="display:none"></p><p class="muted">Serie: <select id="seriesSelect"><option value="game_shakers">game_shakers</option></select></p><button id="restart">Server neu starten</button><section class="grid"><div class="card"><small>Prozess-ID</small><div class="value" id="pid">–</div></div><div class="card" hidden><small>Clients</small><div class="value" id="workers">–</div></div><div class="card"><small>Episoden</small><div class="value" id="episodes">–</div></div><div class="card"><small>Audio</small><div class="value" id="audio">–</div></div><div class="card"><small>Szenen</small><div class="value" id="scenes">–</div></div><div class="card"><small>Transkripte</small><div class="value" id="transcripts">–</div></div><div class="card"><small>ETA</small><div class="value" id="eta">–</div></div></section><h2>Aktuelle Aufgaben</h2><ul id="active"><li class="muted">Keine Daten geladen.</li></ul><ul id="nodes" hidden></ul></main><script>const $=id=>document.getElementById(id),roles=['coordinator-only','coordinator-worker','worker'];function dur(s){if(s==null)return '–';return Math.floor(s/3600)+'h '+Math.floor(s%3600/60)+'m'}function esc(v){return String(v).replace(/[&<>\"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',"'":'&#39;'}[c]))}async function role(id,value){let r=await fetch('/workers/'+encodeURIComponent(id)+'/role',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({role:value})});if(!r.ok)alert((await r.json()).error);refresh()}async function refresh(){try{let s=await fetch('/status',{cache:'no-store'}).then(r=>{if(!r.ok)throw Error();return r.json()}),p=s.pipeline||{};$('connection').className='online';$('connection').textContent='Online · PID '+s.pid;$('pid').textContent=s.pid;$('workers').textContent=s.workers;$('episodes').textContent=p.episodes??'–';$('audio').textContent=p.audio??'–';$('scenes').textContent=p.scenes??'–';$('transcripts').textContent=p.transcripts??'–';$('eta').textContent=dur(p.render_eta_seconds??p.transcription_eta_seconds);const job=s.background_job||{},ce=$('currentEpisode');if(job.kind==='generate_episode'&&job.status==='running'){let d={};try{d=JSON.parse(job.detail||'{}')}catch(e){}const counts=d.counts||{},done=(counts.completed||0),total=Object.values(counts).reduce((a,b)=>a+b,0);ce.style.display='';ce.innerHTML='🎬 Generiert: <b>'+esc(d.title||'Episode')+'</b> · '+done+' / '+(total||'?')+' Shots · ETA: '+dur(p.render_eta_seconds)}else{ce.style.display='none'}$('active').innerHTML=(p.active?.length?p.active.map(x=>'<li><b>'+esc(x.stage)+'</b> · '+esc(x.episode_id)+' · seit '+esc(x.started_at)+'</li>'):['<li class="muted">Keine aktive Aufgabe.</li>']).join('');$('nodes').innerHTML=s.worker_nodes.map(x=>{let options=roles.filter(r=>x.id!=='master'||r!=='worker').map(r=>'<option value="'+r+'" '+(r===x.role?'selected':'')+'>'+r+'</option>').join('');return '<li><b>'+esc(x.name)+'</b> · '+esc(x.platform)+' · <select data-role-id="'+esc(x.id)+'" onchange="role(this.dataset.roleId,this.value)">'+options+'</select></li>'}).join('')}catch(e){$('connection').className='offline';$('connection').textContent='Offline · Server gestoppt oder nicht erreichbar'}}$('restart').onclick=async()=>{let b=$('restart');b.disabled=true;$('connection').textContent='Koordinator wird neu gestartet ...';try{await fetch('/control/restart',{method:'POST'});setTimeout(refresh,1300)}finally{setTimeout(()=>b.disabled=false,1400)}};refresh();setInterval(refresh,3000)</script></html>"""
            page += """<style>body:not(.is-admin) #seriesSelect{display:inline-block!important}</style><script>(function(){
window.curSeries=()=>localStorage.getItem('seriesai_series')||'game_shakers';
async function loadSeriesList(){try{const data=await fetch('/series',{cache:'no-store'}).then(r=>r.json()),select=document.getElementById('seriesSelect'),current=curSeries();
window.refreshSeriesPicker=loadSeriesList;
const series=data.series||[];
select.replaceChildren(...series.map(item=>new Option(item.title,item.series_id)));
if(!series.length){select.add(new Option(current,current));return}
if(series.some(item=>item.series_id===current)){select.value=current;return}
localStorage.setItem('seriesai_series',series[0].series_id);
location.reload();
}catch(e){}}
document.getElementById('seriesSelect').addEventListener('change',e=>{localStorage.setItem('seriesai_series',e.target.value);location.reload()});
loadSeriesList();
})();</script>"""
            page += """<script>(function(){
const anchor=document.getElementById('nodes');
anchor.insertAdjacentHTML('beforebegin','<h2>Serien verwalten</h2><p class="muted" id="seriesLibraryStatus">Prüfe lokale NAS-Serienordner …</p><ul id="seriesLibrary"></ul>');
const seriesGrid=document.querySelector('.grid');if(seriesGrid&&!document.getElementById('seriesCount'))seriesGrid.insertAdjacentHTML('beforeend','<div class="card"><small>Importierte Serien</small><div class="value" id="seriesCount">–</div></div>');
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function loadSeriesLibrary(){try{const [known,sourceData]=await Promise.all([fetch('/series',{cache:'no-store'}).then(r=>r.json()),fetch('/series/sources',{cache:'no-store'}).then(r=>r.json())]);const byId=new Map((known.series||[]).map(item=>[item.series_id,item]));const rows=sourceData.sources||[];document.getElementById('seriesCount').textContent=(known.series||[]).length;document.getElementById('seriesLibraryStatus').textContent=(known.series||[]).length+' importierte Serie(n) · '+rows.length+' lokale Serienordner unter Series_Source.';document.getElementById('seriesLibrary').innerHTML=rows.map(source=>{const imported=byId.get(source.series_id),active=curSeries()===source.series_id;const action=imported?'Import erneut prüfen':'Serie importieren';return '<li><b>'+esc(source.title)+'</b> · '+Number(source.videos||0)+' Videodatei(en) · <code>'+esc(source.path)+'</code><br><small class="muted">'+(imported?('Importiert: '+Number(imported.episodes||0)+' Folge(n)'):('Noch nicht importiert · wird erst nach Auswahl übernommen.'))+'</small><br><span class="admin-only"><button data-import-source="'+esc(source.path)+'" data-series-id="'+esc(source.series_id)+'" data-series-title="'+esc(source.title)+'">'+action+'</button> <button data-select-series="'+esc(source.series_id)+'" '+(active?'disabled':'')+'>'+((active)?'Aktive Serie':'Als aktive Serie wählen')+'</button></span></li>'}).join('')||'<li class="muted">Keine Serienordner in Series_Source gefunden.</li>';document.querySelectorAll('[data-select-series]').forEach(button=>button.onclick=()=>{localStorage.setItem('seriesai_series',button.dataset.selectSeries);location.reload()});document.querySelectorAll('[data-import-source]').forEach(button=>button.onclick=async()=>{button.disabled=true;try{const response=await fetch('/series/import-source',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:button.dataset.importSource,series_id:button.dataset.seriesId,title:button.dataset.seriesTitle})}),data=await response.json();if(!response.ok)throw Error(data.error||'Import konnte nicht gestartet werden.');document.getElementById('seriesLibraryStatus').textContent='Import läuft für '+data.title+'; Fortschritt und Fehler stehen in Jobs.';setTimeout(loadSeriesLibrary,2500)}catch(error){button.disabled=false;document.getElementById('seriesLibraryStatus').textContent='Importfehler: '+error.message}})}catch(error){document.getElementById('seriesLibraryStatus').textContent='Lokale Serienordner konnten nicht geladen werden.'}}
loadSeriesLibrary();setInterval(loadSeriesLibrary,12000);
})();</script>"""
            page += """<script>(function(){
const list=document.getElementById('seriesLibrary');if(!list)return;
list.style.display='none';const oldStatus=document.getElementById('seriesLibraryStatus');if(oldStatus)oldStatus.style.display='none';
const manage=document.createElement('section');manage.id='importedSeriesManage';manage.innerHTML='<style>#importedSeriesManage{margin:16px 0}.series-summary{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:8px 0 12px}.series-table{display:grid;gap:8px}.series-row{display:grid;grid-template-columns:minmax(220px,1.35fr) minmax(260px,1.6fr) minmax(180px,1fr) auto;gap:12px;align-items:center;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px}.series-row h3{margin:0;color:var(--text);text-transform:none;letter-spacing:0;font-size:15px}.series-path{display:block;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.series-progress{font-size:12px;color:var(--mute)}.series-state{display:inline-block;padding:3px 8px;border:1px solid var(--line);border-radius:999px;font-size:12px;margin:4px 0}.series-state.running{color:var(--acc);border-color:var(--acc)}.series-state.done{color:var(--ok);border-color:var(--ok)}.series-state.todo{color:var(--warn);border-color:var(--warn)}.series-actions{display:flex;gap:6px;align-items:center;flex-wrap:wrap;justify-content:flex-end}.series-actions input{width:175px}@media(max-width:880px){.series-row{grid-template-columns:1fr}.series-actions{justify-content:flex-start}}</style><p class="muted">Eine Liste für NAS-Quelle, Import, Analyse und Anzeigename. Die interne Kennung und der NAS-Ordner bleiben unverändert.</p><div class="series-summary"><b id="seriesManageSummary">Lade Serien …</b><span class="admin-only"><button id="startLocalLlm">Lokales LLM starten</button></span><small id="localLlmState" class="muted"></small></div><p id="seriesManageMessage" class="muted"></p><div id="importedSeriesList" class="series-table"></div>';list.parentElement.insertBefore(manage,list);
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function analysisState(s){const total=Number(s.episodes||0),scenes=Number(s.scenes_completed||0),texts=Number(s.transcripts_completed||0),brain=Number(s.semantic_completed||0),interrupted=Number(s.running_episodes||0);if(!total)return {key:'todo',label:'Noch nicht importiert'};if(s.analysis_running)return {key:'running',label:'Analyse läuft'};if(brain>=total)return {key:'done',label:'Analyse fertig'};if(interrupted)return {key:'todo',label:'Analyse fortsetzen'};if(brain)return {key:'todo',label:'Series Brain offen'};if(texts)return {key:'todo',label:'Semantik offen'};if(scenes)return {key:'todo',label:'Transkription offen'};return {key:'todo',label:'Analyse nötig'}}
function progressText(s){const total=Number(s.episodes||0);return total?'Folgen '+total+' · Szenen '+Number(s.scenes_completed||0)+' von '+total+' · Text '+Number(s.transcripts_completed||0)+' von '+total+' · Brain '+Number(s.semantic_completed||0)+' von '+total:'Noch keine Folgen importiert'}
const rescanButton=document.createElement('button');
rescanButton.type='button';
rescanButton.className='admin-only';
rescanButton.textContent='Serien und Pfade neu laden';
document.getElementById('seriesManageSummary').after(rescanButton);
rescanButton.onclick=async()=>{
  const message=document.getElementById('seriesManageMessage');
  rescanButton.disabled=true;
  message.textContent='Suche Serienordner und verschobene Dateien …';
  try{
    const response=await fetch('/series/rescan-sources',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    const result=await response.json();
    if(!response.ok)throw Error(result.error||'Neuladen fehlgeschlagen.');
    await loadManaged();
    await window.refreshSeriesPicker();
    message.textContent=result.updated+' Folgenpfade aktualisiert'+(result.unresolved?' · '+result.unresolved+' fehlende Quellen konnten nicht eindeutig zugeordnet werden.':'.');
  }catch(error){message.textContent=error.message}
  finally{rescanButton.disabled=false}
};
async function loadManaged(){if(document.activeElement&&document.activeElement.matches('[data-series-title]'))return;try{const [data,sources]=await Promise.all([fetch('/series',{cache:'no-store'}).then(r=>r.json()),fetch('/series/sources',{cache:'no-store'}).then(r=>r.json())]),known=data.series||[],sourceById=new Map((sources.sources||[]).map(x=>[x.series_id,x])),all=[...known];(sources.sources||[]).filter(x=>!known.some(s=>s.series_id===x.series_id)).forEach(x=>all.push({...x,episodes:0}));const done=known.filter(s=>analysisState(s).key==='done').length,running=known.filter(s=>analysisState(s).key==='running').length,open=known.length-done-running;document.getElementById('seriesManageSummary').textContent=known.length+' Serien · '+done+' fertig · '+running+' läuft · '+open+' offen';document.getElementById('importedSeriesList').innerHTML=all.map(s=>{const source=sourceById.get(s.series_id),state=analysisState(s),path=source?source.path:'Keine zugeordnete NAS-Quelle',rename=s.episodes?'<input data-series-title="'+esc(s.series_id)+'" value="'+esc(s.title)+'" aria-label="Anzeigename '+esc(s.title)+'"><button data-rename-series="'+esc(s.series_id)+'">Speichern</button>':'',action=s.episodes?'<button data-analyze-series="'+esc(s.series_id)+'" '+(state.key==='running'?'disabled':'')+'>'+(state.key==='running'?'Analyse läuft':'Analyse starten')+'</button>':(source?'<button data-import-source="'+esc(source.path)+'" data-series-id="'+esc(source.series_id)+'" data-series-title="'+esc(source.title)+'">Importieren</button>':'');return '<article class="series-row"><div><h3>'+esc(s.title||source?.title||s.series_id)+'</h3><code>'+esc(s.series_id)+'</code></div><div><span class="series-state '+state.key+'">'+state.label+'</span><div class="series-progress">'+progressText(s)+'</div><small class="muted series-path" title="'+esc(path)+'">'+esc(path)+'</small></div><div class="series-actions admin-only">'+rename+action+'</div></article>'}).join('')||'<p class="muted">Noch keine Serien gefunden.</p>';document.querySelectorAll('[data-rename-series]').forEach(button=>button.onclick=async()=>{const input=button.parentElement.querySelector('[data-series-title]'),title=input.value.trim();if(!title)return;button.disabled=true;const response=await fetch(['series',encodeURIComponent(button.dataset.renameSeries),'rename'].join(String.fromCharCode(47)),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title})}),result=await response.json();if(!response.ok){button.disabled=false;document.getElementById('seriesManageMessage').textContent=result.error||'Umbenennen fehlgeschlagen.';return}document.getElementById('seriesManageMessage').textContent='Gespeichert: '+result.title;loadManaged();window.refreshSeriesPicker()});document.querySelectorAll('[data-analyze-series]').forEach(button=>button.onclick=async()=>{button.disabled=true;const r=await fetch('/cli/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({command:'analyze-series',args:{series_id:button.dataset.analyzeSeries}})}),d=await r.json();document.getElementById('seriesManageMessage').textContent=r.ok?'Analyse eingeplant: '+button.closest('.series-row').querySelector('h3').textContent:(d.error||'Analyse konnte nicht gestartet werden.');if(!r.ok)button.disabled=false;loadManaged()});document.querySelectorAll('[data-import-source]').forEach(button=>button.onclick=async()=>{button.disabled=true;const r=await fetch('/series/import-source',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:button.dataset.importSource,series_id:button.dataset.seriesId,title:button.dataset.seriesTitle})}),d=await r.json();document.getElementById('seriesManageMessage').textContent=r.ok?'Import gestartet: '+d.title:(d.error||'Import fehlgeschlagen.');if(!r.ok)button.disabled=false;loadManaged()})}catch(e){document.getElementById('importedSeriesList').innerHTML='<p class="muted">Serienverwaltung nicht erreichbar.</p>'}}const llm=document.getElementById('startLocalLlm');if(llm)llm.onclick=async()=>{llm.disabled=true;const state=document.getElementById('localLlmState');state.textContent='Lokales Modell wird geladen …';try{const r=await fetch('/llm/start',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}),d=await r.json();if(!r.ok)throw Error(d.error||'LLM-Start fehlgeschlagen');state.textContent=d.ready?'Lokales LLM ist bereit.':'Lokales LLM startet.'}catch(e){state.textContent=e.message;llm.disabled=false}};loadManaged();setInterval(loadManaged,15000)})();</script>"""
            page += """<script>
const byId=id=>document.getElementById(id);
const safe=v=>String(v).replace(/[&<>\"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',"'":'&#39;'}[c]));
function perShotText(p){return p.render_seconds_per_shot==null?'':' (ø '+(p.render_seconds_per_shot<60?p.render_seconds_per_shot+'s':Math.round(p.render_seconds_per_shot/60)+'m')+'/Shot)'}
function renderMessage(p){window.seriesRenderBlock='';return false}
async function refreshDashboard(){try{const s=await fetch('/status',{cache:'no-store'}).then(r=>{if(!r.ok)throw Error();return r.json()}),p=s.pipeline||{};byId('connection').className='online';byId('connection').textContent='Online · PID '+s.pid;const etaSeconds=p.render_eta_seconds??p.transcription_eta_seconds;for(const [id,value] of Object.entries({pid:s.pid,workers:s.workers,episodes:p.episodes??'-',audio:p.audio??'-',scenes:p.scenes??'-',transcripts:p.transcripts??'-',eta:(etaSeconds==null?'-':Math.floor(etaSeconds/3600)+'h '+Math.floor(etaSeconds%3600/60)+'m')+(p.render_eta_seconds!=null?perShotText(p):'')}))byId(id).textContent=value;const job=(s.background_jobs||{}).generate_episode||{},ce=byId('currentEpisode');if(renderMessage(p)){byId('eta').textContent='Blockiert'}else if(job.kind==='generate_episode'&&job.status==='running'){let d={};try{d=JSON.parse(job.detail||'{}')}catch(e){}const counts=d.counts||{},done=counts.completed||0,total=Object.values(counts).reduce((a,b)=>a+b,0);ce.style.display='';ce.innerHTML='🎬 Generiert: <b>'+safe(d.title||'Episode')+'</b> | '+done+' / '+(total||'?')+' Shots | ETA: '+(p.render_eta_seconds==null?'wird berechnet':Math.floor(p.render_eta_seconds/3600)+'h '+Math.floor(p.render_eta_seconds%3600/60)+'m'+perShotText(p))}else{ce.style.display='none'}const activeHtml=(p.active?.length?p.active.map(x=>'<li><b>'+safe(x.stage)+'</b> | '+safe(x.episode_id)+'</li>'):['<li class="muted">Keine aktive Aufgabe.</li>']).join(''),activeNode=byId('active');if(activeNode.dataset.rendered!==activeHtml){activeNode.innerHTML=activeHtml;activeNode.dataset.rendered=activeHtml}const nodesHtml=s.worker_nodes.map(x=>'<li><b>'+safe(x.name)+'</b> | '+safe(x.platform)+' | <select data-worker="'+safe(x.id)+'">'+['coordinator-only','coordinator-worker','worker'].filter(r=>x.id!=='master'||r!=='worker').map(r=>'<option '+(r===x.role?'selected':'')+' value="'+r+'">'+r+'</option>').join('')+'</select></li>').join(''),nodesNode=byId('nodes');if(nodesNode.dataset.rendered!==nodesHtml){nodesNode.innerHTML=nodesHtml;nodesNode.dataset.rendered=nodesHtml;document.querySelectorAll('[data-worker]').forEach(select=>select.onchange=async()=>{await fetch('/workers/'+encodeURIComponent(select.dataset.worker)+'/role',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({role:select.value})});refreshDashboard()})}}catch(e){byId('connection').className='offline';byId('connection').textContent='Offline · Server gestoppt oder nicht erreichbar'}}
byId('restart').onclick=async()=>{await fetch('/control/restart',{method:'POST'});setTimeout(refreshDashboard,1300)};refreshDashboard();setInterval(refreshDashboard,3000)
</script>"""
            page += """<script>(function(){
// The legacy overview refresher is still used for node counters.  It may hide
// #currentEpisode because it does not know about shot queues.  Keep the
// renderer notice authoritative without observing the whole document.
const episode=document.getElementById('currentEpisode'),eta=document.getElementById('eta');
function enforceRenderNotice(){const reason=window.seriesRenderBlock;if(!reason||!episode)return;const expected='⚠️ Render-Warteschlange blockiert: '+reason;if(episode.textContent.trim()!==expected){episode.style.display='';episode.innerHTML='⚠️ <b>Render-Warteschlange blockiert:</b> '+safe(reason)}if(eta)eta.textContent='Blockiert'}
if(episode)new MutationObserver(enforceRenderNotice).observe(episode,{attributes:true,childList:true,subtree:true});
})();</script>"""
            page += """<script>const restartButton=document.getElementById('restart');restartButton.insertAdjacentHTML('afterend',' <button id="restartAll">Alles neu starten (start.py im Terminal, alle Clients)</button>');document.getElementById('restartAll').onclick=async()=>{const b=document.getElementById('restartAll');b.disabled=true;await fetch('/control/restart-all',{method:'POST'});setTimeout(()=>b.disabled=false,2500)}</script>"""
            page += """<script>(function(){const individual=document.getElementById('restart');const all=document.getElementById('restartAll');if(individual)individual.remove();if(!all)return;all.textContent='Alles neu starten';all.title='Startet Koordinator, WebUI und alle verbundenen Clients im selben Durchlauf neu.';all.onclick=async()=>{all.disabled=true;try{await fetch('/control/restart-all',{method:'POST'});}finally{setTimeout(()=>all.disabled=false,3000)}}})();</script>"""
            page += """<script>(function(){const grid=document.querySelector('.grid');grid.insertAdjacentHTML('beforeend','<div class="card"><small>Profilvorschlaege offen</small><div class="value" id="profileProposals">–</div></div><div class="card"><small>Beziehungsbelege offen</small><div class="value" id="relationshipProposals">–</div></div>');async function proposals(){try{const p=(await fetch('/status',{cache:'no-store'}).then(r=>r.json())).pipeline||{};document.getElementById('profileProposals').textContent=(p.profile_proposals??0)+' / '+(p.profile_proposals_total??0);document.getElementById('relationshipProposals').textContent=(p.relationship_proposals??0)+' / '+(p.relationship_proposals_total??0)}catch(e){}}proposals();setInterval(proposals,3000)})();</script>"""
            page += """<script>(function(){const modal=document.createElement('dialog');modal.style.cssText='max-width:min(92vw,1200px);background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:12px;padding:1rem';modal.innerHTML='<button class="view-ok" style="float:right" aria-label="Schliessen">Schliessen</button><h2 id="referenceTitle">Referenzbild</h2><p class="muted">Bei mehreren Personen: Klicke direkt auf die gemeinte Person. SeriesAI speichert daraus einen lokalen Referenzausschnitt fuer diesen Kandidaten.</p><img id="referenceLarge" style="display:block;max-width:88vw;max-height:72vh;object-fit:contain">';document.body.append(modal);modal.querySelector('button').onclick=()=>modal.close();document.addEventListener('click',event=>{const image=event.target.closest('img[src^="/reference-image"]');if(!image)return;document.getElementById('referenceTitle').textContent=image.alt||'Referenzbild';document.getElementById('referenceLarge').src=image.src;modal.showModal()})})();</script>"""
            page += """<script>(function(){const modal=document.querySelector('dialog'),image=document.getElementById('referenceLarge');document.addEventListener('click',event=>{const thumbnail=event.target.closest('img[src^="/reference-image"]');if(thumbnail)modal.dataset.candidateId=new URL(thumbnail.src).searchParams.get('candidate_id')||''},true);image.title='Klicke die gemeinte Person, um einen lokalen Referenzausschnitt zu speichern.';image.style.cursor='crosshair';image.addEventListener('click',async event=>{const candidateId=modal.dataset.candidateId;if(!candidateId)return;const rect=image.getBoundingClientRect(),x=(event.clientX-rect.left)/rect.width,y=(event.clientY-rect.top)/rect.height;const response=await fetch('/reference-image/crop',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({candidate_id:candidateId,x,y})});if(!response.ok){alert((await response.json()).error);return}document.querySelectorAll('img[src^="/reference-image"]').forEach(node=>{if(new URL(node.src).searchParams.get('candidate_id')===candidateId)node.src='/reference-image?candidate_id='+encodeURIComponent(candidateId)+'&v='+Date.now()});modal.close()})})();</script>"""
            page += """<script>(function(){const grid=document.querySelector('.grid'),nodes=document.getElementById('nodes');grid.insertAdjacentHTML('beforeend','<div class="card"><small>Series Brain fertig</small><div class="value" id="semanticDone">–</div></div><div class="card"><small>Pruefung offen</small><div class="value" id="semanticFailed">–</div></div>');nodes.insertAdjacentHTML('beforebegin','<h2>Series-Brain-Analyse</h2><p class="muted" id="semanticStatus">Lade Abschlussstatus …</p><ul id="semanticFailures"></ul>');async function semanticStatus(){try{const p=(await fetch('/status',{cache:'no-store'}).then(r=>r.json())).pipeline||{};document.getElementById('semanticDone').textContent=(p.semantic_completed??0)+' / '+(p.transcripts??0);document.getElementById('semanticFailed').textContent=p.semantic_failed??0;document.getElementById('semanticStatus').textContent=(p.semantic_completed===p.transcripts&&!(p.semantic_failed))?'Alle Transkripte wurden in Series-Brain-Ereignisse uebernommen.':((p.semantic_completed??0)+' abgeschlossen, '+(p.semantic_failed??0)+' zur erneuten Pruefung offen.');document.getElementById('semanticFailures').innerHTML=(p.semantic_failures||[]).map(x=>'<li><b>'+x.episode_id+'</b> · lokale JSON-Ausgabe unvollstaendig; wird beim naechsten Analyseaufruf erneut versucht.</li>').join('')}catch(e){}}semanticStatus();setInterval(semanticStatus,3000)})();</script>"""
            page += """<script>(function(){const nodes=document.getElementById('nodes');nodes.insertAdjacentHTML('beforebegin','<h2>Figuren-Pruefung</h2><p class="muted" id="characterReviewStatus">Lade Figuren-Vorschlaege …</p><ul id="characterCandidates"></ul>');const esc=v=>String(v).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));const slug=v=>String(v).toLowerCase().normalize('NFD').replace(/[\\u0300-\\u036f]/g,'').replace(/[^a-z0-9]+/g,'_').replace(/^_|_$/g,'');async function loadCandidates(){try{const s=await fetch('/status',{cache:'no-store'}).then(r=>r.json()),p=s.pipeline||{},series=curSeries(),data=await fetch('/character-candidates?series_id='+series,{cache:'no-store'}).then(r=>r.json());document.getElementById('characterReviewStatus').textContent=(p.approved_characters||0)+' feste Figuren, '+(data.candidates||[]).length+' Vorschlaege. Das Bild stammt aus einer Beleg-Episode und muss visuell bestaetigt werden.';document.getElementById('characterCandidates').innerHTML=(data.candidates||[]).map(x=>'<li><img src="/reference-image?candidate_id='+encodeURIComponent(x.candidate_id)+'" alt="Referenzbild aus Beleg-Episode fuer '+esc(x.canonical_name)+'" style="width:128px;height:72px;object-fit:cover;float:right;border-radius:6px" onerror="this.hidden=true"> <b>'+esc(x.canonical_name)+'</b> · '+Math.round(x.confidence*100)+'% · '+esc((x.evidence||[])[0]||'')+'<br><small class="muted">Gesicht aus Beleg-Episode – noch nicht automatisch namenverifiziert.</small><br><input data-id="'+esc(x.candidate_id)+'" value="'+esc(slug(x.canonical_name))+'_001" aria-label="Interne ID '+esc(x.canonical_name)+'"> <button data-approve="'+esc(x.candidate_id)+'">Freigeben</button> <button data-reject="'+esc(x.candidate_id)+'">Ablehnen</button><div style="clear:both"></div></li>').join('')||'<li class="muted">Keine offenen Vorschlaege.</li>';document.querySelectorAll('[data-approve]').forEach(b=>b.onclick=async()=>{const id=b.dataset.approve,input=document.querySelector('[data-id="'+id+'"]'),r=await fetch('/character-candidates/'+encodeURIComponent(id)+'/approve',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({series_id:series,character_id:input.value})});if(!r.ok)alert((await r.json()).error);loadCandidates()});document.querySelectorAll('[data-reject]').forEach(b=>b.onclick=async()=>{const r=await fetch('/character-candidates/'+encodeURIComponent(b.dataset.reject)+'/reject',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({series_id:series})});if(!r.ok)alert((await r.json()).error);loadCandidates()})}catch(e){document.getElementById('characterReviewStatus').textContent='Figuren-Vorschlaege konnten nicht geladen werden.'}}loadCandidates();setInterval(loadCandidates,5000)})();</script>"""
            page += """<script>(function(){const open=document.getElementById('characterCandidates');open.insertAdjacentHTML('afterend','<h3>Freigegebene Figuren</h3><p class="admin-only muted">Neue, dem System noch unbekannte Figur manuell anlegen (z. B. ein Gast, den die KI nie vorgeschlagen hat):</p><p class="admin-only"><input id="newCharacterName" placeholder="Name, z. B. Migo"> <input id="newCharacterId" placeholder="interne ID, z. B. migo_001"> <button id="addCharacter">Figur hinzufuegen</button></p><ul id="approvedCharacters"></ul>');
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const slug=v=>String(v).toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g,'').replace(/[^a-z0-9]+/g,'_').replace(/^_|_$/g,'');
const seriesId=curSeries();
document.getElementById('newCharacterName').addEventListener('input',e=>{document.getElementById('newCharacterId').value=slug(e.target.value)+'_001'});
document.getElementById('addCharacter').onclick=async()=>{const name=document.getElementById('newCharacterName').value.trim(),id=document.getElementById('newCharacterId').value.trim();if(!name||!id){alert('Name und ID sind erforderlich.');return}const r=await fetch('/characters/create',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({series_id:seriesId,character_id:id,canonical_name:name})});if(!r.ok){alert((await r.json()).error);return}document.getElementById('newCharacterName').value='';document.getElementById('newCharacterId').value='';loadApproved()};
async function rename(characterId,input){const name=input.value.trim();if(!name)return;const r=await fetch('/characters/'+[encodeURIComponent(characterId),'rename'].join(String.fromCharCode(47)),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({canonical_name:name})});if(!r.ok){alert((await r.json()).error);return}loadApproved()}
async function loadApproved(){try{
const chars=await fetch('/characters?series_id='+seriesId,{cache:'no-store'}).then(r=>r.json());
if(!Array.isArray(chars.characters))return;
document.dispatchEvent(new CustomEvent('seriesai:characters-loaded',{detail:{seriesId,characters:chars.characters}}));
document.getElementById('approvedCharacters').innerHTML=(chars.characters||[]).map(x=>{
return '<li> <b>'+esc(x.canonical_name)+'</b> · <code>'+esc(x.character_id)+'</code><br><span class="admin-only"><input value="'+esc(x.canonical_name)+'" aria-label="Neuer Name fuer '+esc(x.canonical_name)+'" data-rename-input="'+esc(x.character_id)+'"> <button data-rename="'+esc(x.character_id)+'">Umbenennen</button></span><div style="clear:both"></div></li>'
}).join('')||'<li class="muted">Noch keine freigegebenen Figuren.</li>';
document.querySelectorAll('[data-rename]').forEach(b=>b.onclick=()=>rename(b.dataset.rename,document.querySelector('[data-rename-input="'+b.dataset.rename+'"]')))
}catch(e){}}loadApproved();setInterval(loadApproved,5000)})();</script>"""
            page += """<script>(function(){
const box=document.createElement('details');
box.innerHTML='<summary>Referenzbilder und erkannte Gesichter verwalten</summary><button class="admin-only" type="button">Gesichter suchen und zuordnen</button> <select class="view-ok" aria-label="Gesichter filtern"><option value="all">Alle Bilder</option><option value="open">Unzugeordnet</option><option value="assigned">Zugeordnet</option><option value="excluded">Aussortiert</option></select><p role="status"></p><div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px"></div>';
document.getElementById('approvedCharacters').after(box);
const status=box.querySelector('p'), grid=box.querySelector('div');
const reviewUrl='/character-images/review';
const filter=box.querySelector('select'), scan=box.querySelector('button');
const more=document.createElement('button');
more.textContent='Mehr Bilder anzeigen';more.className='view-ok';more.hidden=true;box.append(more);
let figures=null, figureSignature='';
function fillFigureOptions(select, selected){
  select.replaceChildren(new Option(figures?.length?'Figur wählen':'Keine freigegebenen Figuren',''));
  for(const person of figures||[])select.add(new Option(person.canonical_name,person.character_id));
  select.value=selected||'';
}
function updateFigures(characters){
  const signature=JSON.stringify(characters);
  if(signature===figureSignature)return;
  figures=characters;
  figureSignature=signature;
  for(const select of grid.querySelectorAll('select'))fillFigureOptions(select,select.value);
}
document.addEventListener('seriesai:characters-loaded',event=>{
  if(event.detail.seriesId===curSeries())updateFigures(event.detail.characters);
});
let limit=60;
filter.onchange=()=>{limit=60;load()};
more.onclick=()=>{limit+=60;load()};
scan.onclick=async()=>{
  scan.disabled=true;
  try{
    const r=await fetch('/cli/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({command:'collect-detected-faces',args:{series_id:curSeries()}})});
    const result=await r.json();if(!r.ok)throw Error(result.error||'Suche konnte nicht gestartet werden.');
    status.textContent='Suche und Abgleich mit bestätigten Figurenbildern eingeplant. Fortschritt unter Jobs.';
  }catch(e){status.textContent=e.message}
  finally{scan.disabled=false}
};

async function load(){
  const query='?series_id='+encodeURIComponent(curSeries());
  const get=async url=>{const r=await fetch(url,{cache:'no-store'});if(!r.ok)throw Error('Bilder konnten nicht geladen werden.');return r.json()};
  try{
    const [data,people]=await Promise.all([get('/character-images'+query),get('/characters'+query)]);
    if(figures===null)updateFigures(people.characters||[]);
    grid.replaceChildren();
    const rows=data.images.filter(row=>{
      const category=row.reference_kind==='excluded_face'?'excluded':row.character_id?'assigned':'open';
      return filter.value==='all'||filter.value===category;
    });
    status.textContent=Math.min(limit,rows.length)+' von '+rows.length+' Bildern';
    more.hidden=rows.length<=limit;
    for(const row of rows.slice(0,limit)){
      const card=document.createElement('article');
      const img=document.createElement('img');
      img.loading='lazy';img.alt='Referenzbild für '+row.name;img.style.cssText='width:100%;height:145px;object-fit:contain';
      img.src='/reference-image?reference_id='+encodeURIComponent(row.reference_id);
      const caption=document.createElement('p');
      caption.textContent=[row.name,row.source_episode_id,row.reference_kind==='excluded_face'?'Aussortiert':row.reference_kind==='auto_face'?'Automatisch zugeordnet':row.character_id?'Zugeordnet':'Erkannt · ungeprüft'].filter(Boolean).join(' · ');
      const select=document.createElement('select');
      select.setAttribute('aria-label','Figur für '+row.name+' wählen');
      fillFigureOptions(select,row.character_id);
      const assign=document.createElement('button'), reject=document.createElement('button');
      assign.textContent='Zuordnen';reject.textContent='Aussortieren';
      assign.className=reject.className=select.className='admin-only';
      reject.hidden=row.reference_kind==='excluded_face';
      async function save(target){
        assign.disabled=reject.disabled=true;
        try{
          const r=await fetch(reviewUrl,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({reference_id:row.reference_id,character_id:target})});
          const result=await r.json();if(!r.ok)throw Error(result.error||'Speichern fehlgeschlagen.');
          await load();
        }catch(e){status.textContent=e.message;assign.disabled=reject.disabled=false}
      }
      assign.onclick=()=>select.value?save(select.value):select.reportValidity();
      select.required=true;
      reject.onclick=()=>save(null);
      card.append(img,caption,select,assign,reject);grid.append(card);
    }
  }catch(e){status.textContent=e.message}
}
box.addEventListener('toggle',()=>{if(box.open)load()});
})();</script>"""
            page += """<script>(function(){
const box=document.createElement('details');
box.innerHTML='<summary>Gesichtsgruppen: Personen zuordnen</summary><button class="admin-only" type="button">Gesichter gruppieren</button><p role="status"></p><div style="display:grid;gap:12px"></div>';
document.getElementById('approvedCharacters').after(box);
const status=box.querySelector('p'), list=box.querySelector('div'), run=box.querySelector('button');
const post=async(url,body)=>{const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});const out=await r.json();if(!r.ok)throw Error(out.error||'Aktion fehlgeschlagen.');return out};
run.onclick=async()=>{
  run.disabled=true;
  try{await post('/cli/run',{command:'cluster-faces',args:{series_id:curSeries()}});status.textContent='Gruppierung eingeplant. Fortschritt unter Jobs; danach hier neu laden.'}
  catch(e){status.textContent=e.message}
  finally{run.disabled=false}
};
async function load(){
  const query='?series_id='+encodeURIComponent(curSeries());
  try{
    const [groups,people]=await Promise.all([fetch('/face-clusters'+query,{cache:'no-store'}).then(r=>r.json()),fetch('/characters'+query,{cache:'no-store'}).then(r=>r.json())]);
    const figures=people.characters||[];
    list.replaceChildren();
    status.textContent=groups.clusters.length?groups.clusters.length+' Gruppen. Jede Gruppe ist eine erkannte Person: Figur wählen und zuordnen, sonst ablehnen.':'Noch keine Gruppen. Erst „Gesichter suchen“, dann „Gesichter gruppieren“.';
    for(const group of groups.clusters){
      const card=document.createElement('article');
      const title=document.createElement('p');
      const state=group.status==='approved'?' · zugeordnet':group.status==='rejected'?' · abgelehnt':'';
      title.textContent=group.faces+' Gesichter in '+group.episodes+' Folgen'+state+(group.suggestion?' · Vorschlag: '+group.suggestion.label+(group.suggestion.actor?' ('+group.suggestion.actor+')':'')+', Ähnlichkeit '+group.suggestion.similarity+' ('+group.suggestion.source+')':'');
      const strip=document.createElement('div');strip.style.cssText='display:flex;flex-wrap:wrap;gap:4px';
      for(const id of group.thumbnails){const img=document.createElement('img');img.loading='lazy';img.alt='Gesicht der Gruppe';img.style.cssText='height:96px';img.src='/reference-image?reference_id='+encodeURIComponent(id);strip.append(img)}
      card.append(title,strip);
      if(group.status==='proposed'){
        const select=document.createElement('select');select.className='admin-only';select.required=true;
        select.add(new Option(figures.length?'Figur wählen':'Keine freigegebenen Figuren',''));
        for(const person of figures)select.add(new Option(person.canonical_name,person.character_id));
        if(group.suggestion&&group.suggestion.character_id)select.value=group.suggestion.character_id;
        const assign=document.createElement('button'), reject=document.createElement('button');
        assign.textContent='Zuordnen';reject.textContent='Ablehnen';assign.className=reject.className='admin-only';
        const act=async(url,body)=>{assign.disabled=reject.disabled=true;try{await post(url,body);status.textContent='Gespeichert. Der Abgleich läuft als Job unter Jobs.';await load()}catch(e){status.textContent=e.message;assign.disabled=reject.disabled=false}};
        assign.onclick=()=>select.value?act('/face-clusters/assign',{cluster_id:group.cluster_id,character_id:select.value}):select.reportValidity();
        reject.onclick=()=>act('/face-clusters/reject',{cluster_id:group.cluster_id});
        card.append(select,assign,reject);
      }
      if(group.status==='approved'){
        const undo=document.createElement('button');undo.className='admin-only';undo.textContent='Zuordnung zurücknehmen';
        undo.onclick=async()=>{undo.disabled=true;try{await post('/face-clusters/unassign',{cluster_id:group.cluster_id});status.textContent='Zuordnung zurückgenommen, die Gesichter sind wieder offen.';await load()}catch(e){status.textContent=e.message;undo.disabled=false}};
        card.append(undo);
      }
      list.append(card);
    }
  }catch(e){status.textContent='Gruppen konnten nicht geladen werden.'}
}
box.addEventListener('toggle',()=>{if(box.open)load()});
})();</script>"""
            page += """<script>(function(){const anchor=document.getElementById('nodes');anchor.insertAdjacentHTML('beforebegin','<h2>Beziehungsbelege</h2><p class="muted">Gemeinsame Nennungen aus gespeicherten Ereignissen. Erst dein Klick auf Freigeben schreibt eine kanonische Beziehungshistorie.</p><ul id="relationshipProposalsList"></ul>');const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));const modal=document.createElement('dialog');modal.style.cssText='max-width:min(92vw,900px);background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:12px;padding:1rem';modal.innerHTML='<button class="view-ok" style="float:right" aria-label="Belegdialog schliessen">Schliessen</button><h2 id="evidenceTitle">Episode</h2><ul id="episodeEvidenceList"></ul>';document.body.append(modal);modal.querySelector('button').onclick=()=>modal.close();async function showEpisode(id){const data=await fetch('/episode-evidence?episode_id='+encodeURIComponent(id),{cache:'no-store'}).then(r=>r.json());document.getElementById('evidenceTitle').textContent=data.episode.episode_id+(data.episode.title?' · '+data.episode.title:'');document.getElementById('episodeEvidenceList').innerHTML=(data.events||[]).map(e=>'<li><b>'+esc(e.event_type||'Ereignis')+'</b><br>'+esc(e.description)+'</li>').join('')||'<li class="muted">Keine gespeicherten Ereignisse.</li>';modal.showModal()}async function review(id,action){const r=await fetch('/relationship-proposals/'+encodeURIComponent(id)+'/'+action,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({series_id:curSeries()})});if(!r.ok)alert((await r.json()).error);loadRelationships()}async function loadRelationships(){try{const data=await fetch('/relationship-proposals?series_id='+curSeries(),{cache:'no-store'}).then(r=>r.json());document.getElementById('relationshipProposalsList').innerHTML=(data.proposals||[]).map(x=>{const episodes=[...new Set((x.evidence||[]).map(e=>e.episode_id).filter(Boolean))],chips=episodes.map(id=>'<button class="episodeEvidence view-ok" data-episode="'+esc(id)+'">'+esc(id)+'</button>').join(' '),controls=x.status==='proposed'?'<br><button data-relationship-approve="'+esc(x.proposal_id)+'">Freigeben</button> <button data-relationship-reject="'+esc(x.proposal_id)+'">Ablehnen</button>':'<br><small class="muted">'+esc(x.status)+'</small>';return '<li><b>'+esc(x.character_a)+' ↔ '+esc(x.character_b)+'</b> · '+Number(x.event_count)+' Ereignis(se) · '+Math.round(Number(x.confidence)*100)+'%<p>'+esc(x.summary_de)+'</p><small><b>Beleg-Episoden:</b> '+(chips||'–')+'</small>'+controls+'</li>'}).join('')||'<li class="muted">Noch keine Beziehungsbelege.</li>';document.querySelectorAll('.episodeEvidence').forEach(button=>button.onclick=()=>showEpisode(button.dataset.episode));document.querySelectorAll('[data-relationship-approve]').forEach(button=>button.onclick=()=>review(button.dataset.relationshipApprove,'approve'));document.querySelectorAll('[data-relationship-reject]').forEach(button=>button.onclick=()=>review(button.dataset.relationshipReject,'reject'))}catch(e){document.getElementById('relationshipProposalsList').innerHTML='<li class="muted">Beziehungsbelege konnten nicht geladen werden.</li>'}}loadRelationships();setInterval(loadRelationships,5000)})();</script>"""
            page += """<script>(function(){const anchor=document.getElementById('nodes');anchor.insertAdjacentHTML('beforebegin','<h2>Profil-Vorschlaege</h2><p class="muted">Lokale LLM-Auswertung aus Serienbelegen. Erst deine Freigabe schreibt nicht-leere Werte in den kanonischen Figurenstand.</p><p><button class="admin-only" id="regenerateProfiles" type="button">Profilvorschläge neu generieren</button></p><p id="profileGenerationStatus" role="status"></p><ul id="profileProposalsList"></ul>');const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));const traits=o=>Object.entries(o||{}).map(([k,v])=>esc(k)+' '+Math.round(Number(v)*100)+'%').join(' · ')||'–';const regenerate=document.getElementById('regenerateProfiles');
const message=document.getElementById('profileGenerationStatus');
regenerate.onclick=async()=>{
  regenerate.disabled=true;
  const series=curSeries();
  try{
    const jobs=await fetch('/cli/jobs',{cache:'no-store'}).then(r=>r.json());
    const queued=(jobs.jobs||[]).some(job=>job.command==='propose-character-profiles'
      && ['pending','running'].includes(job.status)
      && job.argv?.[job.argv.indexOf('--series-id')+1]===series);
    if(queued){message.textContent='Für diese Serie ist bereits eine Profilerstellung eingeplant.';return}
    const response=await fetch('/cli/run',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({command:'propose-character-profiles',args:{series_id:series}})});
    const result=await response.json();
    if(!response.ok)throw Error(result.error||'Profilerstellung konnte nicht gestartet werden.');
    message.textContent='Profilerstellung eingeplant. Den Fortschritt findest du unter Jobs. Neue Vorschläge müssen erneut freigegeben werden.';
  }catch(error){message.textContent=error.message}
  finally{regenerate.disabled=false}
};
async function approveProfile(id){const r=await fetch('/character-profile-proposals/'+[encodeURIComponent(id),'approve'].join(String.fromCharCode(47)),{method:'POST'});if(!r.ok)alert((await r.json()).error);loadProfiles()}async function loadProfiles(){try{const data=await fetch('/character-profile-proposals?series_id='+curSeries(),{cache:'no-store'}).then(r=>r.json());document.getElementById('profileProposalsList').innerHTML=(data.proposals||[]).map(x=>{const p=x.profile||{},control=x.status==='proposed'?'<br><button data-profile-approve="'+esc(x.proposal_id)+'">Profil freigeben</button>':' ';return '<li><b>'+esc(x.canonical_name)+'</b> · '+Math.round(Number(x.confidence)*100)+'% · <span class="muted">'+esc(x.status)+'</span><p>'+esc(p.summary_de)+'</p><small><b>Kern:</b> '+traits(p.core_traits)+'<br><b>Entwickelt:</b> '+traits(p.developed_traits)+'<br><b>Ziele:</b> '+esc((p.current_goals||[]).join(' · ')||'–')+'<br><b>Belege:</b> '+esc((x.evidence||p.evidence||[]).join(' · ')||'–')+'</small>'+control+'</li>'}).join('')||'<li class="muted">Noch keine Profil-Vorschlaege.</li>';document.querySelectorAll('[data-profile-approve]').forEach(b=>b.onclick=()=>approveProfile(b.dataset.profileApprove))}catch(e){document.getElementById('profileProposalsList').innerHTML='<li class="muted">Profil-Vorschlaege konnten nicht geladen werden.</li>'}}loadProfiles();setInterval(loadProfiles,5000)})();</script>"""
            page += """<script>(function(){const anchor=document.getElementById('nodes');anchor.insertAdjacentHTML('beforebegin','<h2>Render-Queue</h2><p class="muted" id="queueSummary">Lade lokale Shot-Queue …</p><ul id="renderQueue"></ul>');const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));const eta=s=>s==null?'wird nach dem ersten fertigen Shot berechnet':Math.floor(s/3600)+'h '+Math.floor(s%3600/60)+'m';const perShot=p=>p.render_seconds_per_shot==null?'':' (ø '+(p.render_seconds_per_shot<60?p.render_seconds_per_shot+'s':Math.round(p.render_seconds_per_shot/60)+'m')+'/Shot)';async function queue(){try{const [status,data]=await Promise.all([fetch('/status',{cache:'no-store'}).then(r=>r.json()),fetch('/render-queue',{cache:'no-store'}).then(r=>r.json())]),p=status.pipeline||{},counts=p.queue_counts||{},shot=p.current_shot;document.getElementById('queueSummary').textContent='Fortschritt: '+(counts.completed||0)+' / '+(p.render_total_shots||0)+' · Pending: '+(counts.pending||0)+' · Rendering: '+(counts.rendering||0)+' · Retry: '+(counts.retry||0)+' · ETA: '+eta(p.render_eta_seconds)+perShot(p)+(shot?' · Aktuell: Shot '+shot.sequence_number+' bei '+(shot.specification.location||'unbekannt')+' ('+(shot.worker_id||'–')+')':'');document.getElementById('renderQueue').innerHTML=(data.items||[]).map(x=>'<li><b>'+esc(x.job_id)+' #'+x.sequence_number+'</b> · '+esc(x.status)+' · Worker: '+esc(x.worker_id||'–')+' · Versuche: '+Number(x.attempts||0)+'<br><small>'+esc(x.specification.location||'–')+' · '+esc(x.specification.duration_seconds||'?')+'s · '+esc(x.error_message||'')+'</small></li>').join('')||'<li class="muted">Noch keine Shot-Queue angelegt.</li>'}catch(e){document.getElementById('queueSummary').textContent='Queue nicht erreichbar.'}}queue();setInterval(queue,3000)})();</script>"""
            page += """<script>(function(){
const nativeFetch=window.fetch.bind(window);let adminToken=null;
window.fetch=(url,options)=>{options=options||{};if(adminToken&&typeof url==='string'&&!url.startsWith('/admin/token')){options.headers={...(options.headers||{}),'X-SeriesAI-Admin':adminToken}}return nativeFetch(url,options)};
async function detectAdmin(){try{const r=await nativeFetch('/admin/token',{cache:'no-store'});if(!r.ok)throw Error();adminToken=(await r.json()).token;document.body.classList.add('is-admin')}catch(e){document.body.classList.remove('is-admin')}
const h1=document.querySelector('h1');if(h1&&!document.getElementById('roleBadge')){const badge=document.createElement('span');badge.id='roleBadge';badge.className='role-badge '+(adminToken?'admin':'worker');badge.textContent=adminToken?'Admin':'Ansicht (nur lesen)';h1.appendChild(badge)}else if(document.getElementById('roleBadge')){document.getElementById('roleBadge').className='role-badge '+(adminToken?'admin':'worker');document.getElementById('roleBadge').textContent=adminToken?'Admin':'Ansicht (nur lesen)'}}
detectAdmin();setInterval(detectAdmin,10000);
})();</script>"""
            page += """<script>(function(){
const summary=document.getElementById('queueSummary');
if(!summary||document.getElementById('clearRenderQueue'))return;
summary.insertAdjacentHTML('afterend','<p class="admin-only"><button id="clearRenderQueue">Render-Warteschlange und Jobs leeren</button> <small id="clearRenderQueueStatus"></small></p>');
document.getElementById('clearRenderQueue').onclick=async()=>{const button=document.getElementById('clearRenderQueue'),status=document.getElementById('clearRenderQueueStatus');button.disabled=true;status.textContent='Leere Warteschlange …';try{const response=await fetch('/render-queue/clear',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}),result=await response.json();if(!response.ok)throw Error(result.error||'Fehlgeschlagen');status.textContent='Geleert: '+result.render_items+' Shots, '+result.render_jobs+' Render-Jobs, '+result.pipeline_jobs+' Pipeline-Jobs.'}catch(error){status.textContent='Leeren fehlgeschlagen: '+error.message}finally{button.disabled=false}};
})();</script>"""
            page += """<script>(function(){const anchor=document.getElementById('nodes');anchor.insertAdjacentHTML('beforebegin','<h2>Stimmen-Pruefung</h2><p class="muted" id="voiceStatus">Lade Stimmen-Cluster ...</p><p class="admin-only muted">Schritt 1 und 2 laufen einmalig im Hintergrund (Fortschritt siehe Statuszeile oben). Danach unten pro Stimme anhoeren, Figur waehlen und <b>Speichern</b> klicken - das ist Schritt 3. Erst wenn alle wichtigen Stimmen zugeordnet sind, Schritt 4 ausfuehren.</p><p class="admin-only"><button data-voice-embed title="Berechnet fuer jedes transkribierte Sprachsegment eine Stimm-Signatur (einmalig, dauert bei 62 Folgen mehrere Minuten).">1. Sprecher erkennen (Embeddings)</button> <button data-voice-cluster title="Gruppiert die Signaturen zu vermutlich gleichen Stimmen (die Cluster unten).">2. Zu Stimmen gruppieren</button> <button data-voice-refs title="Schneidet aus den zugeordneten Stimmen saubere Referenzclips fuer die Sprachklonung (XTTS). Erst nach dem Zuordnen sinnvoll.">4. TTS-Referenzclips bauen</button></p><ul id="voiceClusters"></ul>');
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const seriesId=curSeries();let characters=[];
async function loadCharacters(){try{const data=await fetch('/characters?series_id='+seriesId,{cache:'no-store'}).then(r=>r.json());characters=data.characters||[]}catch(e){}}
async function trigger(kind,path){try{const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({series_id:seriesId})});if(r.status===409){alert('Dieser Schritt laeuft bereits im Hintergrund.');return}if(!r.ok){alert((await r.json()).error||'Fehlgeschlagen');return}alert(kind+' laeuft jetzt im Hintergrund; Fortschritt siehe Statuszeile oben.')}catch(e){alert('Anfrage fehlgeschlagen.')}}
const voiceNotice=document.createElement('p');
voiceNotice.setAttribute('role','status');
const voiceOverview=document.createElement('details');
voiceOverview.innerHTML='<summary>Zugeordnete Stimmen</summary><ul></ul><ul id="assignedVoiceClusters"></ul>';
voiceOverview.style.marginBottom='12px';
document.getElementById('voiceClusters').before(voiceNotice,voiceOverview);
const extraVoices=document.createElement('details');
extraVoices.innerHTML='<summary>Statistenstimmen</summary><ul id="extraVoiceClusters"></ul>';
voiceOverview.after(extraVoices);
let voiceSnapshot='', voiceSaving=false;
async function saveVoice(clusterId, action, characterId, button){
  if(action==='assign'&&!characterId){voiceNotice.textContent='Bitte zuerst eine Figur wählen.';return}
  if(voiceSaving)return;
  voiceSaving=true;button.disabled=true;
  try{
    const isExtra=action==='assign'&&characterId==='__extra__';
    const url='/voice-clusters/'+[encodeURIComponent(clusterId),isExtra?'reject':action].join(String.fromCharCode(47));
    const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({character_id:characterId,is_extra:isExtra})});
    if(!r.ok){
      const error=await r.json().catch(()=>({}));
      throw Error(error.error||'Speichern fehlgeschlagen (HTTP '+r.status+').');
    }
    voiceNotice.textContent=clusterId+(isExtra?' wurde als Statist markiert.':action==='assign'?' wurde zugeordnet.':' wurde abgelehnt.');
  }catch(error){voiceNotice.textContent=error.message}
  finally{voiceSaving=false;button.disabled=false}
  await loadVoices(true);
}
async function loadVoices(afterSave=false){try{await loadCharacters();const s=await fetch('/status',{cache:'no-store'}).then(r=>r.json()),p=s.pipeline||{},jobs=s.background_jobs||{};const runningVoiceJob=['embed_voices','cluster_voices','build_voice_references'].find(kind=>jobs[kind]&&jobs[kind].status==='running');document.getElementById('voiceStatus').textContent=(p.voice_clusters_approved||0)+' von '+(p.voice_clusters_total||0)+' Stimmen zugeordnet.'+(runningVoiceJob?' Hintergrundaufgabe laeuft: '+runningVoiceJob+' ...':'');if(voiceSaving||(!afterSave&&(document.activeElement?.closest('#voiceClusters,#assignedVoiceClusters,#extraVoiceClusters')||Array.from(document.querySelectorAll('#voiceClusters audio,#assignedVoiceClusters audio,#extraVoiceClusters audio')).some(a=>!a.paused))))return;
const data=await fetch('/voice-clusters?series_id='+seriesId,{cache:'no-store'}).then(r=>r.ok?r.json():{clusters:[]});
if(voiceSaving)return;
const snapshot=JSON.stringify([data.clusters,characters]);
if(snapshot===voiceSnapshot)return;
voiceSnapshot=snapshot;
const selections=new Map(Array.from(document.querySelectorAll('[data-voice-select]'),item=>[item.dataset.voiceSelect,item.value]));
const assignments=new Map();
for(const cluster of data.clusters||[]){
  if(cluster.status!=='approved'||!cluster.character_id)continue;
  if(!assignments.has(cluster.character_id))assignments.set(cluster.character_id,[]);
  assignments.get(cluster.character_id).push(cluster);
}
const assignedCounts=Object.fromEntries(Array.from(assignments,([id,clusters])=>[id,clusters.length]));
voiceOverview.querySelector('summary').textContent='Zugeordnete Stimmen ('+
  Array.from(assignments.values()).reduce((count,clusters)=>count+clusters.length,0)+')';
const list=voiceOverview.querySelector('ul');
list.replaceChildren();
for(const [id,clusters] of assignments){
  const item=document.createElement('li');
  const label=document.createElement('strong');
  const name=characters.find(person=>person.character_id===id)?.canonical_name||id;
  label.textContent=name+' · '+clusters.length+' Stimmcluster';
  item.append(label,document.createElement('br'));
  for(const cluster of clusters){
    const link=document.createElement('a');
    link.href='#voice-'+encodeURIComponent(cluster.cluster_id);
    link.textContent=cluster.cluster_id+' ('+cluster.segment_count+' Segmente)';
    link.style.marginRight='1em';
    item.append(link);
  }
  list.append(item);
}
if(!assignments.size)list.textContent='Noch keine Stimmcluster zugeordnet.';
const options='<option value="">Figur wählen …</option><option value="__extra__">Statist · ignorieren</option>'+characters.map(c=>{const n=assignedCounts[c.character_id]||0;return '<option value="'+esc(c.character_id)+'">'+esc(c.canonical_name)+(n?' ('+n+' Stimmcluster'+' zugeordnet)':'')+'</option>'}).join('');
const clusters=(data.clusters||[]).sort((a,b)=>b.total_seconds-a.total_seconds);
const renderCluster=c=>{
const players=(c.sample_files||[]).map((f,i)=>'<audio controls preload="none" src="/voice-sample/'+f.split('voice_review/')[1]+'"></audio> <small>'+esc((c.sample_texts||[])[i]||'')+'</small><br>').join('');
const characterName=(characters.find(ch=>ch.character_id===c.character_id)||{}).canonical_name||c.character_id;const controls=(c.status==='approved'?('<b>Zugeordnet:</b> '+esc(characterName)+(assignedCounts[c.character_id]>1?' <small class="muted">(insgesamt '+assignedCounts[c.character_id]+' Stimmcluster für diese Figur)</small>':'')+'<br>'):'')+('<select class="admin-only" data-voice-select="'+esc(c.cluster_id)+'">'+options+'</select> <button class="admin-only" data-voice-save="'+esc(c.cluster_id)+'">Speichern</button> <button class="admin-only" data-voice-reject="'+esc(c.cluster_id)+'">Ablehnen</button>'+(c.is_extra?' <small class="muted">Statist · für Referenzclips und Training ignoriert</small>':c.status==='rejected'?' <small class="muted">(abgelehnt – oben erneut zuordnen moeglich)</small>':''));
return '<li id="voice-'+esc(c.cluster_id)+'" style="scroll-margin-top:100px"><b>'+esc(c.cluster_id)+'</b> . '+Math.round(c.total_seconds/60)+' min . '+c.segment_count+' Segmente<br>'+players+controls+'</li>'
};
document.getElementById('assignedVoiceClusters').innerHTML=clusters.filter(c=>c.status==='approved').map(renderCluster).join('');
extraVoices.querySelector('summary').textContent='Statistenstimmen ('+clusters.filter(c=>c.is_extra).length+')';
document.getElementById('extraVoiceClusters').innerHTML=clusters.filter(c=>c.is_extra).map(renderCluster).join('')
  ||'<li class="muted">Keine Statistenstimmen markiert.</li>';
document.getElementById('voiceClusters').innerHTML=clusters.filter(c=>c.status!=='approved'&&!c.is_extra).map(renderCluster).join('')
  ||'<li class="muted">'+(clusters.length?'Keine offenen oder abgelehnten Stimmcluster.':'Noch keine Stimmen-Cluster. Erst Sprecher erkennen, dann gruppieren.')+'</li>';
for(const select of document.querySelectorAll('[data-voice-select]')){
  const row=data.clusters.find(c=>c.cluster_id===select.dataset.voiceSelect);
  select.value=(row?.is_extra?'__extra__':row?.character_id)||selections.get(select.dataset.voiceSelect)||'';
}
document.querySelectorAll('[data-voice-save]').forEach(button=>button.onclick=()=>{
  const select=Array.from(document.querySelectorAll('[data-voice-select]')).find(item=>item.dataset.voiceSelect===button.dataset.voiceSave);
  saveVoice(button.dataset.voiceSave,'assign',select?.value,button);
});
document.querySelectorAll('[data-voice-reject]').forEach(button=>button.onclick=()=>saveVoice(button.dataset.voiceReject,'reject',null,button));
}catch(e){document.getElementById('voiceStatus').textContent='Stimmen-Cluster konnten nicht geladen werden.'}}
document.addEventListener('click',e=>{if(e.target.matches('[data-voice-embed]'))trigger('Embeddings','/voice-clusters/embed');if(e.target.matches('[data-voice-cluster]'))trigger('Gruppierung','/voice-clusters/cluster');if(e.target.matches('[data-voice-refs]'))trigger('Referenzclips','/voice-clusters/build-references')});
loadVoices();setInterval(loadVoices,6000)})();</script>"""
            page += """<script>(function(){const anchor=document.getElementById('nodes');anchor.insertAdjacentHTML('beforebegin','<h2>Episode generieren</h2><p class="muted">Plant eine neue Episode, prueft Kontinuitaet, legt die Shot-Queue an, wartet auf das lokale Rendern, mischt zugeordnete Stimmen ein und setzt am Ende episode.mp4 zusammen - alles in einem Lauf. Dauert je nach Laenge Stunden; der Fortschritt steht unten.</p><div class="admin-only"><p><input id="episodeIdea" placeholder="Idee, z. B. Eine Figur baut einen Roboter" style="width:320px"> <input id="episodeDuration" type="number" value="22" min="1" max="120" style="width:70px" title="Ziel-Minuten"> min <input id="episodeCode" placeholder="Episodencode, z. B. S04E01" style="width:140px"></p><p class="muted">Figuren (leer = alle freigegebenen Figuren der Serie):</p><p id="episodeCharacters"></p><p><label><input type="checkbox" id="episodeCrossoverToggle"> Crossover mit einer anderen Serie</label></p><p id="episodeCrossoverBox" style="display:none">Gastserie: <select id="episodeCrossoverSeries"></select><br><span class="muted">Gastfiguren:</span> <span id="episodeCrossoverCharacters"></span></p><p><button id="episodeStart">Episode generieren</button></p></div><p class="muted" id="episodePipelineStatus">Keine Episode wird gerade generiert.</p><h3>Warteschlange</h3><ul id="episodeQueueList"></ul>');
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const episodeSeriesTitles=new Map();
function episodeCharacterLabel(character, seriesId, checkboxClass){
  const title=episodeSeriesTitles.get(seriesId)||seriesId;
  return '<label style="display:inline-block;margin:0 .8rem .35rem 0"><input type="checkbox" class="'+checkboxClass+
    '" value="'+esc(character.character_id)+'"> '+esc(character.canonical_name)+' <small class="muted">('+esc(title)+')</small></label>';
}
async function loadEpisodeCharacters(){
  const series=curSeries();
  const [chars,seriesList]=await Promise.all([fetch('/characters?series_id='+series,{cache:'no-store'}).then(r=>r.json()),fetch('/series',{cache:'no-store'}).then(r=>r.json())]);
  for(const entry of seriesList.series||[])episodeSeriesTitles.set(entry.series_id,entry.title);
  document.getElementById('episodeCharacters').innerHTML=(chars.characters||[]).map(c=>episodeCharacterLabel(c,series,'episode-char')).join('')||'<span class="muted">Keine freigegebenen Figuren.</span>';
  const crossSelect=document.getElementById('episodeCrossoverSeries');
  crossSelect.innerHTML=(seriesList.series||[]).filter(s=>s.series_id!==series).map(s=>'<option value="'+esc(s.series_id)+'">'+esc(s.title)+' ('+esc(s.series_id)+')</option>').join('')||'<option value="">Keine weitere Serie vorhanden</option>';
  crossSelect.onchange=loadCrossoverCharacters;
  await loadCrossoverCharacters();
}
async function loadCrossoverCharacters(){
  const seriesId=document.getElementById('episodeCrossoverSeries').value,box=document.getElementById('episodeCrossoverCharacters');
  if(!seriesId){box.innerHTML='';return}
  const data=await fetch('/characters?series_id='+seriesId,{cache:'no-store'}).then(r=>r.json());
  if(document.getElementById('episodeCrossoverSeries').value!==seriesId)return;
  box.innerHTML=(data.characters||[]).map(c=>episodeCharacterLabel(c,seriesId,'episode-crossover-char')).join('')||'<span class="muted">Keine freigegebenen Figuren in dieser Serie.</span>';
}
document.getElementById('episodeCrossoverToggle').onchange=e=>{document.getElementById('episodeCrossoverBox').style.display=e.target.checked?'':'none'};
document.getElementById('episodeStart').onclick=async()=>{
  const idea=document.getElementById('episodeIdea').value.trim(),code=document.getElementById('episodeCode').value.trim(),minutes=Number(document.getElementById('episodeDuration').value)||22;
  if(!idea||!code){alert('Idee und Episodencode sind erforderlich.');return}
  const character_ids=Array.from(document.querySelectorAll('.episode-char:checked')).map(i=>i.value);
  const payload={series_id:curSeries(),idea,duration_minutes:minutes,episode_code:code};
  if(character_ids.length)payload.character_ids=character_ids;
  if(document.getElementById('episodeCrossoverToggle').checked){
    const crossoverSeriesId=document.getElementById('episodeCrossoverSeries').value,crossoverIds=Array.from(document.querySelectorAll('.episode-crossover-char:checked')).map(i=>i.value);
    if(!crossoverSeriesId||!crossoverIds.length){alert('Bitte eine Gastserie und mindestens eine Gastfigur waehlen.');return}
    payload.crossover_series_id=crossoverSeriesId;payload.crossover_character_ids=crossoverIds;
  }
  const r=await fetch('/episode-pipeline/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  if(!r.ok){const failure=await r.json();const message=failure.error||'Fehlgeschlagen';document.getElementById('episodePipelineStatus').innerHTML='<span class="offline"><b>Episodengenerierung nicht gestartet:</b> '+esc(message)+'</span>';loadQueue();return}
  const data=await r.json();
  alert('Episode "'+code+'" zur Warteschlange hinzugefuegt (Position '+data.position+'). Sie startet automatisch, sobald sie an der Reihe ist.');
  document.getElementById('episodeIdea').value='';document.getElementById('episodeCode').value='';
  loadQueue();
};
const stageNames={queued:'Wartet in der Warteschlange',planning:'Plane Episode (LLM)',continuity_check:'Pruefe Kontinuitaet',creating_shot_queue:'Lege Shot-Queue an',rendering:'Rendert Shots',dubbing:'Mische Stimmen ein',assembling:'Setzt Episode zusammen',completed:'Fertig',failed:'Fehlgeschlagen'};
async function loadQueue(){try{
  const items=(await fetch('/episode-pipeline/queue',{cache:'no-store'}).then(r=>r.json())).queue||[];
  const running=items.filter(i=>i.status==='running'),queued=items.filter(i=>i.status==='pending'),recent=items.filter(i=>i.status!=='running'&&i.status!=='pending').slice(0,5);
  document.getElementById('episodePipelineStatus').textContent=running.length?('Episode wird generiert: '+(running[0].episode_code||running[0].job_id)+(queued.length?' · '+queued.length+' in der Warteschlange.':'')):('Keine Episode wird gerade generiert.'+(queued.length?' '+queued.length+' in der Warteschlange.':''));
  const row=(item,index)=>{const counts=item.counts?Object.entries(item.counts).map(([k,v])=>k+': '+v).join(', '):'';
    return '<li><b>'+esc(item.episode_code||item.job_id)+'</b> ('+esc(item.series_id)+') · '+esc(stageNames[item.stage]||item.status)+(counts?' · '+esc(counts):'')+(item.error?' · <span style="color:var(--err)">'+esc(item.error.slice(0,200))+'</span>':'')+(index!=null?' · Position '+(index+1):'')+'</li>'};
  document.getElementById('episodeQueueList').innerHTML=[...running.map(i=>row(i)),...queued.map((i,index)=>row(i,index)),...recent.map(i=>row(i))].join('')||'<li class="muted">Noch keine Episode angefragt.</li>';
}catch(e){}}
loadEpisodeCharacters();loadQueue();setInterval(loadQueue,4000)})();</script>"""
            page += """<script>(function(){const anchor=document.getElementById('nodes');anchor.insertAdjacentHTML('beforebegin','<h2>Terminal</h2><p class="muted">Alle Terminal-Befehle (seriesai.cli), direkt aus dem Dashboard. Ein Befehl laeuft als Hintergrundprozess; die Ausgabe erscheint unten live.</p><div class="admin-only"><p>Befehl: <select id="cliCommand" style="min-width:280px"></select></p><p id="cliArgs"></p><p><button id="cliRun">Ausfuehren</button></p></div><p class="muted" id="cliRunStatus"></p><pre id="cliLog" style="max-height:320px;overflow:auto;background:#0b0f16;padding:.8rem;border-radius:8px;font-size:.8rem;white-space:pre-wrap"></pre><h3>Letzte Befehle</h3><ul id="cliHistory"></ul>');
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let commands=[],pollTimer=null;
async function loadCommands(){
  commands=(await fetch('/cli/commands',{cache:'no-store'}).then(r=>r.json())).commands||[];
  const select=document.getElementById('cliCommand');
  select.innerHTML=commands.map(c=>'<option value="'+esc(c.name)+'">'+esc(c.name)+(c.help?' – '+esc(c.help):'')+'</option>').join('');
  renderArgs();
}
function renderArgs(){
  const command=commands.find(c=>c.name===document.getElementById('cliCommand').value);
  const box=document.getElementById('cliArgs');
  if(!command){box.innerHTML='';return}
  box.innerHTML=(command.args||[]).map(a=>{
    const label=(a.flag||a.dest)+(a.required?' *':'');
    if(a.kind==='store_true') return '<label style="margin-right:1rem"><input type="checkbox" class="cli-arg" data-dest="'+esc(a.dest)+'" data-kind="store_true"> '+esc(label)+'</label>';
    if(a.type==='path'){
      const pickKind=(a.dest==='folder'||a.dest==='source_root')?'folder':'file';
      return '<label style="display:block;margin:.3rem 0">'+esc(label)+(a.help?' <small class="muted">('+esc(a.help)+')</small>':'')+'<br><input class="cli-arg" data-dest="'+esc(a.dest)+'" data-kind="value" type="hidden" value="'+esc(a.default||'')+'"><button type="button" class="path-picker view-ok" data-dest="'+esc(a.dest)+'" data-kind="'+pickKind+'">Auf NAS auswählen …</button> <code data-path-display="'+esc(a.dest)+'">'+esc(a.default||'Nicht ausgewählt')+'</code></label>';
    }
    const type=a.type==='number'?'number':'text';
    return '<label style="display:block;margin:.3rem 0">'+esc(label)+(a.help?' <small class="muted">('+esc(a.help)+')</small>':'')+'<br><input class="cli-arg" data-dest="'+esc(a.dest)+'" data-kind="value" type="'+type+'" '+(a.default!=null?'placeholder="Standard: '+esc(a.default)+'"':'')+' style="width:360px"></label>';
  }).join('')||'<span class="muted">Keine Parameter.</span>';
  document.querySelectorAll('.path-picker').forEach(button=>button.onclick=()=>openNasPicker(button.dataset.dest,button.dataset.kind));
}
document.getElementById('cliCommand').addEventListener('change',renderArgs);
document.getElementById('cliRun').onclick=async()=>{
  const command=document.getElementById('cliCommand').value,args={};
  document.querySelectorAll('.cli-arg').forEach(input=>{args[input.dataset.dest]=input.dataset.kind==='store_true'?input.checked:input.value.trim()});
  const r=await fetch('/cli/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({command,args})});
  const data=await r.json();
  if(!r.ok){alert(data.error||'Fehlgeschlagen');return}
  document.getElementById('cliRunStatus').textContent='Laeuft: '+command+' ('+data.argv.join(' ')+')';
  watchJob(data.job_id);
  loadHistory();
};
function watchJob(jobId){
  if(pollTimer)clearInterval(pollTimer);
  async function tick(){
    const job=await fetch('/cli/jobs/'+encodeURIComponent(jobId),{cache:'no-store'}).then(r=>r.json());
    document.getElementById('cliLog').textContent=job.log_tail||'';
    document.getElementById('cliLog').scrollTop=1e9;
    document.getElementById('cliRunStatus').textContent=job.command+' ('+job.argv.join(' ')+') – '+job.status+(job.returncode!=null?' (Code '+job.returncode+')':'');
    if(job.status!=='running'){clearInterval(pollTimer);loadHistory()}
  }
  tick();pollTimer=setInterval(tick,2000);
}
async function loadHistory(){
  const jobs=(await fetch('/cli/jobs',{cache:'no-store'}).then(r=>r.json())).jobs||[];
  document.getElementById('cliHistory').innerHTML=jobs.map(j=>'<li><button class="cli-history-item view-ok" data-job="'+esc(j.job_id)+'" style="width:100%;text-align:left">'+esc(j.command)+' – '+esc(j.status)+' · '+esc((j.started_at||'').replace('T',' ').slice(0,19))+'</button></li>').join('')||'<li class="muted">Noch keine Befehle ausgefuehrt.</li>';
  document.querySelectorAll('.cli-history-item').forEach(btn=>btn.onclick=()=>watchJob(btn.dataset.job));
}
loadCommands();loadHistory();
})();</script>"""
            page += """<script>(function(){
const picker=document.createElement('dialog');
picker.style.cssText='max-width:min(92vw,760px);width:760px;background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:12px;padding:1rem';
picker.innerHTML='<button class="view-ok" style="float:right" aria-label="Schliessen">Schliessen</button><h2>NAS-Pfad auswählen</h2><p class="muted">Es werden ausschließlich Ordner und Dateien auf der lokalen NAS-Projektfreigabe angezeigt. Pfade können nicht eingetippt werden.</p><p id="nasPickerPath"><code>…</code></p><p><button id="nasPickerUp" class="view-ok">↑ Übergeordneter Ordner</button> <button id="nasPickerCurrent" class="view-ok">Diesen Ordner auswählen</button></p><ul id="nasPickerEntries"></ul>';
document.body.append(picker);picker.querySelector('button[aria-label="Schliessen"]').onclick=()=>picker.close();
let selectedDest='',selectedKind='file';
async function loadNasFolder(path){
  const response=await fetch('/filesystem/browse?kind='+encodeURIComponent(selectedKind)+'&path='+encodeURIComponent(path),{cache:'no-store'});
  const data=await response.json();if(!response.ok){alert(data.error||'NAS-Pfad konnte nicht gelesen werden.');return}
  document.getElementById('nasPickerPath').innerHTML='<code>NAS / '+esc(data.path)+'</code>';
  document.getElementById('nasPickerUp').disabled=!data.parent;
  document.getElementById('nasPickerUp').onclick=()=>loadNasFolder(data.parent||'.');
  const current=document.getElementById('nasPickerCurrent');current.style.display=selectedKind==='folder'?'inline-block':'none';current.onclick=()=>chooseNasPath(data.path);
  document.getElementById('nasPickerEntries').innerHTML=(data.entries||[]).map(entry=>'<li><button class="view-ok" data-nas-open="'+esc(entry.path)+'">'+(entry.kind==='folder'?'📁 ':'📄 ')+esc(entry.name)+'</button> '+(entry.selectable?'<button class="view-ok" data-nas-select="'+esc(entry.path)+'">Auswählen</button>':'')+'</li>').join('')||'<li class="muted">Dieser Ordner ist leer.</li>';
  document.querySelectorAll('[data-nas-open]').forEach(button=>button.onclick=()=>{const entry=(data.entries||[]).find(item=>item.path===button.dataset.nasOpen);if(entry&&entry.kind==='folder')loadNasFolder(entry.path)});
  document.querySelectorAll('[data-nas-select]').forEach(button=>button.onclick=()=>chooseNasPath(button.dataset.nasSelect));
}
function chooseNasPath(path){const field=document.querySelector('.cli-arg[data-dest="'+CSS.escape(selectedDest)+'"]'),display=document.querySelector('[data-path-display="'+CSS.escape(selectedDest)+'"]');if(!field)return;field.value=path;if(display)display.textContent=path;picker.close()}
window.openNasPicker=(dest,kind)=>{selectedDest=dest;selectedKind=kind;const field=document.querySelector('.cli-arg[data-dest="'+CSS.escape(dest)+'"]');const initial=field&&field.value?field.value:'.';picker.showModal();loadNasFolder(kind==='folder'?initial:(initial.includes('/')?initial.slice(0,initial.lastIndexOf('/'))||'.':'.'))};
})();</script>"""
            page += """<script>(function(){const anchor=document.getElementById('nodes');anchor.insertAdjacentHTML('beforebegin','<h2>Lokale Render-Bereitschaft</h2><p class="muted" id="renderReadiness">Pruefe ComfyUI und lokale Wan-Dateien …</p>');async function checkRender(){try{const p=(await fetch('/status',{cache:'no-store'}).then(r=>r.json())).pipeline||{},r=p.render_readiness||{};const models=[...(r.wan_models||[]),...(r.text_encoders||[]),...(r.vaes||[])];document.getElementById('renderReadiness').textContent=r.ready?'Bereit: lokaler ComfyUI-Renderer kann Queue-Shots ausfuehren.':('Status: '+(r.state||'unbekannt')+' · ComfyUI API: '+(r.api_online?'online':'offline')+' · Workflow: '+(r.workflow_configured?'konfiguriert':'nicht konfiguriert')+' · lokale Dateien: '+(models.join(', ')||'keine')+' · Naechster Schritt: '+(r.required_next_step||'–'));}catch(e){document.getElementById('renderReadiness').textContent='Render-Bereitschaft konnte nicht gelesen werden.'}}checkRender();setInterval(checkRender,5000)})();</script>"""
            page += """<script>(function(){
const anchor=document.getElementById('nodes');
anchor.insertAdjacentHTML('beforebegin',`<h2 id="jobsSection">Jobs</h2><p class="muted" id="jobsSummary">Lade Job-Warteschlange …</p><div class="job-toolbar" id="jobFilters"><button class="view-ok active" data-filter="all">Alle</button><button class="view-ok" data-filter="running">Läuft</button><button class="view-ok" data-filter="pending">Wartet</button><button class="view-ok" data-filter="completed">Fertig</button><button class="view-ok" data-filter="failed">Fehler</button></div><div id="jobList" class="job-list"></div><dialog id="jobDialog"><button class="view-ok" id="jobDialogClose">Schließen</button><h3 id="jobDialogTitle">Job-Log</h3><pre id="jobDialogLog"></pre></dialog>`);
const style=document.createElement('style');style.textContent=`.job-toolbar{display:flex;gap:7px;flex-wrap:wrap;margin:10px 0}.job-toolbar button.active{border-color:var(--acc);color:var(--text);background:var(--panel2)}.job-list{display:grid;gap:9px}.job-row{display:grid;grid-template-columns:64px minmax(0,1fr) auto;gap:10px;align-items:center;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px}.job-position{font-weight:700;color:var(--acc2);white-space:nowrap}.job-row .state{font-weight:600}.job-row .state.running{color:var(--acc2)}.job-row .state.pending{color:var(--mute)}.job-row .state.completed{color:var(--ok)}.job-row .state.failed{color:var(--err)}#jobDialog{max-width:min(92vw,900px);width:900px;background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:12px;padding:16px}#jobDialog pre{max-height:55vh;overflow:auto;white-space:pre-wrap;background:#0b0f16;padding:12px}`;document.head.append(style);
const escJob=value=>String(value??'').replace(/[&<>"']/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
const jobNames={draft_shot_queue:'Render-Warteschlange',generate_episode:'Episode erzeugen',episode_pipeline:'Episode-Pipeline'};
let jobFilter='all';
function jobActionUrl(source,id,action){
 return ['jobs',source,encodeURIComponent(id),action].join(String.fromCharCode(47));
}
const bulkToolbar=document.createElement('div');
bulkToolbar.className='job-toolbar';
document.getElementById('jobFilters').after(bulkToolbar);
const bulkStatus=document.createElement('small');
bulkStatus.setAttribute('role','status');
bulkToolbar.after(bulkStatus);
let bulkBusy=false;
const bulkConfirm=document.createElement('dialog');
bulkConfirm.innerHTML='<form method="dialog"><p></p><button class="view-ok" value="cancel" autofocus>Abbrechen</button> <button class="view-ok" value="apply">Bestätigen</button></form>';
document.body.append(bulkConfirm);
function confirmBulk(message){
 return Promise.resolve(true);   // buttons act directly, no confirmation dialog
}
const bulkActions=[
 ['Fertige entfernen','completed','delete'],
 ['Fehler entfernen','failed','delete'],
 ['Fehler wiederholen','failed','retry'],
].map(([label,status,action])=>{
 const button=document.createElement('button');
 button.type='button';
 button.className='view-ok';
 button.disabled=true;
 button.textContent=label;
 bulkToolbar.append(button);
 return {button,label,status,action};
});
function updateBulkActions(jobs){
 for(const {button,label,status,action} of bulkActions){
  const targets=jobs.filter(job=>job.id&&job.status===status&&(action!=='retry'||job.control==='pipeline'||job.control==='cli'));
  button.textContent=label+' ('+targets.length+')';
  button.disabled=bulkBusy||!targets.length;
  if(action==='retry')button.title='Wiederholbare fehlgeschlagene Episodenjobs';
  button.onclick=async()=>{
   if(bulkBusy||!targets.length)return;
   bulkBusy=true;
   updateBulkActions(jobs);
   let succeeded=0;
   try{
    if(!await confirmBulk(label+'? Betroffene Jobs: '+targets.length))return;
    for(const job of targets){
     try{
      const response=await fetch(jobActionUrl(job.control,job.id,action),{
       method:'POST',headers:{'Content-Type':'application/json'},body:'{}',
      });
      if(response.ok)succeeded++;
     }catch(error){console.warn('Jobaktion fehlgeschlagen',error);}
    }
    bulkStatus.textContent=succeeded+' von '+targets.length+' erfolgreich'+(succeeded<targets.length?' · '+(targets.length-succeeded)+' fehlgeschlagen':'');
   }finally{
    bulkBusy=false;
    await loadJobs();
   }
  };
 }
}
let seriesContext={};
function seriesLabel(id, title){
  return title||seriesContext.titles?.[id]||(id||'').replace(/_/g,' ').replace(/(^| )\S/g,letter=>letter.toUpperCase())||'Serie nicht angegeben';
}
function cliSeriesLabel(item,args,series){
  const flag=name=>{const index=args.indexOf(name);return index>=0?args[index+1]:''};
  const id=series||seriesContext.characters?.[flag('--character-id')]||
    seriesContext.episodes?.[flag('--episode-id')||args[1]]||
    seriesContext.jobs?.[flag('--job-id')||flag('--resume-job')];
  return item.command==='import-all-series'?'Alle Serien':seriesLabel(id,flag('--series-title'));
}
function normalisePipeline(item,index){const raw=String(item.status||'pending').toLowerCase(),status=raw==='blocked'?'blocked':(raw==='running'?'running':(raw==='pending'?'pending':(['failed','cancelled'].includes(raw)?raw:'completed')));const counts=item.counts&&typeof item.counts==='object'?Object.entries(item.counts).map(([key,value])=>key+': '+value).join(' · '):'';return {id:item.job_id||item.episode_code||String(index),source:'Pipeline',name:(jobNames[item.stage]||item.stage||'Episode-Pipeline')+' · '+seriesLabel(item.series_id),detail:(item.episode_code||item.series_id||'')+(counts?' · '+counts:'')+(item.error?' · '+item.error:''),status,priority:Number(item.priority||0),queuedAt:item.created_at||'',control:'pipeline',log:false};}
function normaliseCli(item){const status=String(item.status||'pending').toLowerCase(),args=Array.isArray(item.argv)?item.argv:[],index=args.indexOf('--series-id'),series=index>=0?args[index+1]:'';const title=cliSeriesLabel(item,args,series);const display=(({ 'analyze-series':'Analyse', 'collect-detected-faces':'Gesichtssuche' })[item.command]||item.command||'SeriesAI-Befehl')+': '+title,p=item.progress||{};const eta=(p.eta&&p.eta.indexOf('wird nach')!==0?p.eta:item.estimated_eta)||'wird berechnet',progress=p.total?`${p.stage||'Analyse'} ${p.current}/${p.total} · ETA ${eta}`:p.stage||(status==='running'?'Warte auf erste Fortschrittsmeldung …':'');return {id:item.job_id,source:'CLI',name:display,detail:status==='failed'?item.failure_summary:(series&&progress?series+' · ':'')+progress,lastOutput:item.last_output_at,status,progress:{...p,eta},queuedAt:item.queued_at||item.started_at||'',control:'cli',log:true};}
function normaliseBackground([kind,item]){const status=String(item.status||'pending').toLowerCase();let detail=item.detail||'',data={};try{data=JSON.parse(detail||'{}');detail=data.file?((data.current||0)+' / '+(data.total||'?')+' · '+data.file):(Object.keys(data).length?JSON.stringify(data):'Startet lokale Prüfung und Import …')}catch(e){}return {id:kind,source:'Dashboard',name:(kind.startsWith('import_series')?'Serienimport':kind)+': '+seriesLabel(item.series_id||data.series_id||(kind.startsWith('import_series:')?kind.slice(14):''),item.series_title||data.title),status,detail,queuedAt:item.queued_at||'',control:'background',log:false};}
async function showJobLog(id,name){const dialog=document.getElementById('jobDialog');document.getElementById('jobDialogTitle').textContent='Log: '+name;document.getElementById('jobDialogLog').textContent='Lade Log …';dialog.showModal();try{const job=await fetch('/cli/jobs/'+encodeURIComponent(id),{cache:'no-store'}).then(response=>response.json());document.getElementById('jobDialogLog').textContent=job.log_tail||'Noch keine Ausgabe.'}catch(error){document.getElementById('jobDialogLog').textContent='Log konnte nicht geladen werden.'}}
async function control(button,url,questionOrBody){button.disabled=true;try{const response=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(typeof questionOrBody==='object'&&questionOrBody?questionOrBody:{})}),data=await response.json();if(!response.ok)throw Error(data.error||'Aktion fehlgeschlagen');loadJobs()}catch(error){button.disabled=false;alert(error.message)}}
async function loadJobs(){try{const [pipelineResponse,cliResponse,statusResponse,context]=await Promise.all([fetch('/episode-pipeline/queue',{cache:'no-store'}).then(response=>response.json()),fetch('/cli/jobs',{cache:'no-store'}).then(response=>response.json()),fetch('/status',{cache:'no-store'}).then(response=>response.json()),fetch('/jobs/series-context',{cache:'no-store'}).then(response=>response.json()).catch(()=>({}))]);seriesContext=context;const seconds=statusResponse.pipeline?.transcription_eta_seconds,coarseEta=seconds==null?'':Math.floor(seconds/3600)+'h '+Math.floor(seconds%3600/60)+'m';(cliResponse.jobs||[]).forEach(job=>{if(job.command==='analyze-series'&&job.status==='running'&&coarseEta)job.estimated_eta=coarseEta});const jobs=[...(pipelineResponse.queue||[]).map(normalisePipeline),...(cliResponse.jobs||[]).map(normaliseCli),...Object.entries(statusResponse.background_jobs||{}).filter(([kind])=>kind!=='local_llm').map(normaliseBackground)],queue=jobs.filter(job=>job.control==='pipeline'&&job.status==='pending'),live=jobExecutionOrder(jobs,queue,statusResponse.queue_order||[]),ordered=[...live,...jobs.filter(job=>!live.includes(job))],visible=jobFilter==='all'?ordered:ordered.filter(job=>job.status===jobFilter),counts=jobs.reduce((all,job)=>{all[job.status]=(all[job.status]||0)+1;return all},{}),etas=live.map(job=>job.progress&&job.progress.eta).filter(eta=>eta&&eta!=='wird berechnet');document.getElementById('jobsSummary').textContent=(counts.running||0)+' läuft · '+(counts.pending||0)+' wartet · '+(counts.completed||0)+' fertig · '+(counts.failed||0)+' Fehler'+(etas.length?' · Gesamt-ETA: '+etas[0]:' · Gesamt-ETA: wird nach dem ersten Fortschritt berechnet');const waiting=live.filter(job=>job.status==='pending');const action=job=>{if(job.control==='background'&&job.status!=='pending'){if(job.status==='running')return '<br><button class="view-ok job-cancel" data-job-id="'+escJob(job.id)+'">Abbrechen</button>';if(['completed','failed','cancelled'].includes(job.status))return '<br><button class="view-ok job-background-delete" data-job-id="'+escJob(job.id)+'">Entfernen</button>';return '<br><small class="muted">Wartender Job – erst nach Abschluss entfernbar.</small>'}if(job.control==='cli'&&['completed','failed','cancelled'].includes(job.status)){return '<br><button class="view-ok job-cli-delete" data-job-id="'+escJob(job.id)+'">Entfernen</button>'}if(job.status==='pending'){const at=waiting.indexOf(job);const removeClass={cli:'job-cli-delete',background:'job-background-delete',pipeline:'job-delete'}[job.control];return '<br><button class="view-ok job-move" data-job-id="'+escJob(jobKey(job))+'" data-direction="up" '+(at<=0?'disabled':'')+'>↑</button> <button class="view-ok job-move" data-job-id="'+escJob(jobKey(job))+'" data-direction="down" '+(at<0||at>=waiting.length-1?'disabled':'')+'>↓</button> <button class="view-ok job-prioritize" data-job-id="'+escJob(jobKey(job))+'">Vorziehen</button>'+(removeClass?' <button class="view-ok '+removeClass+'" data-job-id="'+escJob(job.id)+'">Entfernen</button>':'')}if(job.control==='pipeline'&&['failed','completed','cancelled'].includes(job.status)){return (job.status==='failed'?'<br><button class="view-ok job-retry" data-job-id="'+escJob(job.id)+'">Erneut versuchen</button> ':'<br>')+'<button class="view-ok job-delete" data-job-id="'+escJob(job.id)+'">Entfernen</button>'}return ''};updateBulkActions(jobs);const measured=jobs.filter(job=>['completed','running','pending','blocked'].includes(job.status)).map(job=>job.status==='completed'?1:(job.status==='running'&&job.progress?.total?Math.min(.99,Math.max(0,job.progress.current/job.progress.total)):0));window.seriesJobTotals={...counts,all:jobs.length,percent:measured.length?Math.round(100*measured.reduce((sum,value)=>sum+value,0)/measured.length):null};const active=(counts.running||0)+(counts.pending||0)+(counts.blocked||0);
const pill=document.getElementById('jobpill');
pill.textContent=active===0?'0 Jobs':active+(active===1?' aktiver Job':' aktive Jobs');
pill.title='Jobs anzeigen und verwalten';
const list=document.getElementById('jobList'),markup=visible.map(job=>'<article class="job-row"><div class="job-position">'+(['running','pending'].includes(job.status)?'Nr. '+(live.indexOf(job)+1):'–')+'</div><div><b>'+escJob(job.name)+'</b> <span class="muted">· '+escJob(job.source)+'</span><br><small>'+escJob(job.detail||'Keine Zusatzdaten')+'</small></div><div><span class="state '+escJob(job.status)+'">'+({running:'Läuft',pending:'Wartet',completed:'Fertig',failed:'Fehler',cancelled:'Abgebrochen'}[job.status]||escJob(job.status))+'</span>'+action(job)+(['running','blocked'].includes(job.status)?' <button type="button" class="view-ok" disabled title="Nach Abschluss entfernbar">Entfernen</button>':'')+(job.log?'<br><button class="view-ok job-log" data-job-id="'+escJob(job.id)+'" data-job-name="'+escJob(job.name)+'">Log</button>':'')+'</div></article>').join('')||'<p class="muted">Keine Jobs in diesem Filter.</p>';if(list.dataset.markup===markup)return;list.dataset.markup=markup;list.innerHTML=markup;document.querySelectorAll('.job-log').forEach(button=>button.onclick=()=>showJobLog(button.dataset.jobId,button.dataset.jobName));document.querySelectorAll('.job-cancel').forEach(button=>button.onclick=()=>control(button,jobActionUrl('background',button.dataset.jobId,'cancel'),'Import abbrechen? Die aktuelle Datei wird noch sauber abgeschlossen.'));document.querySelectorAll('.job-background-delete').forEach(button=>button.onclick=()=>control(button,jobActionUrl('background',button.dataset.jobId,'delete'),'Diesen Auftrag aus der Liste entfernen?'));document.querySelectorAll('.job-cli-delete').forEach(button=>button.onclick=()=>control(button,jobActionUrl('cli',button.dataset.jobId,'delete'),'Diesen Auftrag samt Log aus der Liste entfernen?'));document.querySelectorAll('.job-retry').forEach(button=>button.onclick=()=>control(button,jobActionUrl('pipeline',button.dataset.jobId,'retry')));document.querySelectorAll('.job-delete').forEach(button=>button.onclick=()=>control(button,jobActionUrl('pipeline',button.dataset.jobId,'delete'),'Diesen Auftrag aus der Liste entfernen?'));document.querySelectorAll('.job-prioritize').forEach(button=>button.onclick=()=>moveWaiting(button,waiting,'first'));document.querySelectorAll('.job-move').forEach(button=>button.onclick=()=>moveWaiting(button,waiting,button.dataset.direction));}catch(error){document.getElementById('jobsSummary').textContent='Job-Warteschlange nicht erreichbar.'}}
document.querySelectorAll('#jobFilters button').forEach(button=>button.onclick=()=>{jobFilter=button.dataset.filter;document.querySelectorAll('#jobFilters button').forEach(item=>item.classList.toggle('active',item===button));loadJobs()});document.getElementById('jobDialogClose').onclick=()=>document.getElementById('jobDialog').close();loadJobs();setInterval(loadJobs,4000);
function jobKey(job){return job.control+':'+job.id;}
function moveWaiting(button,waiting,direction){
 const order=waiting.map(jobKey);
 const index=order.indexOf(button.dataset.jobId);
 if(index<0)return;
 const destination=direction==='first'?0:index+(direction==='up'?-1:1);
 if(destination<0||destination>=order.length||destination===index)return;
 order.splice(destination,0,order.splice(index,1)[0]);
 return control(button,['jobs','order'].join(String.fromCharCode(47)),{order});
}
function jobExecutionOrder(jobs,episodeQueue,order){
 const running=jobs.filter(job=>job.status==='running');
 const other=jobs.filter(job=>job.status==='pending'&&job.control!=='pipeline')
  .sort((a,b)=>a.queuedAt.localeCompare(b.queuedAt));
 const pending=[];
 let index=0;
 for(const episode of episodeQueue){
  while(index<other.length&&other[index].queuedAt<=episode.queuedAt)pending.push(other[index++]);
  pending.push(episode);
 }
 const ranks=new Map(order.map((key,position)=>[key,position]));
 const waiting=[...pending,...other.slice(index)];
 waiting.sort((a,b)=>(ranks.get(jobKey(a))??order.length)-(ranks.get(jobKey(b))??order.length));
 return [...running,...waiting];
}
})();</script>"""
            page += """<script>(function(){
const list=document.getElementById('jobList'),summary=document.getElementById('jobsSummary');
function labelBlockedJobs(){if(!list)return;const blocked=[...new Set([...list.querySelectorAll('.state.blocked'),...Array.from(list.querySelectorAll('.job-row')).filter(row=>row.textContent.includes('Render blockiert')).map(row=>row.querySelector('.state')).filter(Boolean)])];blocked.forEach(node=>{if(node.textContent!=='Blockiert')node.textContent='Blockiert';node.style.color='var(--warn)'});if(blocked.length&&summary&&!summary.textContent.includes(' blockiert'))summary.textContent=summary.textContent.replace(/\d+ läuft/, '0 läuft')+' · '+blocked.length+' blockiert'}
if(list)new MutationObserver(labelBlockedJobs).observe(list,{childList:true,subtree:true});labelBlockedJobs();
})();</script>"""
            page += """<script>(function(){
const queueList=document.getElementById('jobList'),queueSummary=document.getElementById('jobsSummary'),queueFilters=document.getElementById('jobFilters');
if(!queueList||!queueSummary)return;
const queueStyle=document.createElement('style');queueStyle.id='seriesQueueStyle';queueStyle.textContent=`
#seriesQueueOverview{margin:0 0 16px;padding:16px;border:1px solid var(--line);border-radius:12px;background:var(--panel)}
#seriesQueueOverview b{color:var(--text)}.series-queue-progress{height:8px;border-radius:999px;background:#202942;overflow:hidden;margin-top:8px}.series-queue-progress>span{display:block;height:100%;width:0;background:linear-gradient(90deg,#4cc2ff,#58d68d);transition:width .35s ease}.series-queue-meta{margin:0 0 12px;color:var(--mute)}
.job-list{gap:16px}.job-row.series-queue-card{grid-template-columns:auto minmax(0,1fr) auto;gap:12px 14px;align-items:start;padding:16px;border-radius:12px;background:var(--panel);box-shadow:none}.series-queue-card .job-position{padding-top:2px;min-width:48px;color:var(--text)}.series-queue-card .job-position:empty{display:none}.series-queue-card .job-position::first-letter{color:var(--acc2)}
.series-queue-card .state{display:inline-block;padding:2px 9px;border:1px solid var(--line);border-radius:999px;font-size:12px;margin-bottom:7px}.series-queue-card .state.running{color:#65e6f5;border-color:#276879}.series-queue-card .state.pending{color:var(--acc2);border-color:#665128}.series-queue-card .state.completed{color:var(--ok);border-color:#2f7154}.series-queue-card .state.failed{color:var(--err);border-color:#7b3434}.series-queue-card .state.cancelled{color:var(--mute)}
.series-queue-card>div:nth-child(2) b{font-size:15px}.series-queue-card>div:nth-child(3){display:flex;align-items:flex-start;gap:8px;flex-wrap:wrap;justify-content:flex-end;max-width:360px}.series-queue-card>div:nth-child(3) br{display:none}.series-queue-card>div:nth-child(3) button{white-space:nowrap}.series-queue-card .series-job-progress{grid-column:1/-1;margin-top:-2px}.series-queue-card .series-job-progress small{display:block;color:var(--mute);margin-top:5px}.series-queue-card .series-job-progress .series-queue-progress{margin-top:0;height:7px}@media(max-width:760px){.job-row.series-queue-card{grid-template-columns:1fr}.series-queue-card>div:nth-child(3){justify-content:flex-start;max-width:none}.series-queue-card .series-job-progress{grid-column:auto}}
`;if(!document.getElementById('seriesQueueStyle'))document.head.append(queueStyle);
queueStyle.textContent+=`
.series-queue-columns,.job-row.series-queue-card{display:grid;grid-template-columns:42px minmax(110px,1fr) 88px minmax(100px,1fr) max-content;gap:10px;align-items:center;padding:8px;border:0;border-bottom:1px solid var(--line);border-radius:0;background:transparent}
.series-queue-columns{color:var(--mute);font-size:12px}.job-list{gap:0}
.series-queue-card .job-position{min-width:0;font-size:12px}.series-queue-card>div:nth-child(2) b{font-size:inherit}
.series-queue-card>div:nth-child(3){grid-column:5;grid-row:1;justify-content:flex-end;flex-wrap:nowrap;gap:6px;max-width:none}.series-queue-card>div:nth-child(3) button{white-space:nowrap;padding:6px 10px}
.series-queue-card .series-job-progress{grid-column:4;grid-row:1;margin:0}.series-queue-card>.state{grid-column:3;grid-row:1;justify-self:start;margin:0}
@media(max-width:760px){.series-queue-card>div:nth-child(3){flex-wrap:wrap;justify-content:flex-start}.series-queue-columns{display:none}.job-row.series-queue-card{grid-template-columns:42px 1fr}.series-queue-card>.state,.series-queue-card>div:nth-child(3),.series-queue-card .series-job-progress{grid-column:2;grid-row:auto}}
`;
const plural=(n,one,many)=>(n??0)+' '+(n===1?one:many);
function decorateQueue(){
 const rows=[...queueList.querySelectorAll('.job-row')];const counts={all:rows.length,running:0,pending:0,completed:0,failed:0,cancelled:0};let completedWork=0,totalWork=0;
 rows.forEach((row,index)=>{const state=row.querySelector('.state'),detail=row.querySelector('small');if(!state)return;const key=({Läuft:'running',Wartet:'pending',Fertig:'completed',Fehler:'failed',Abgebrochen:'cancelled'})[state.textContent.trim()]||'pending';counts[key]++;row.classList.add('series-queue-card');const position=row.querySelector('.job-position');if(position&&position.textContent.trim()==='–')position.textContent='Verlauf';const text=detail?.textContent||'';const match=key==='failed'?null:text.match(/([0-9]+) *[/] *([0-9]+)/);if(detail){detail.previousElementSibling?.remove();detail.remove();}const current=match?Number(match[1]):(key==='completed'?1:0),total=match?Number(match[2]):(key==='completed'?1:0);if(total>0){completedWork+=Math.min(current,total);totalWork+=total}let progress=row.querySelector('.series-job-progress');if(!progress){progress=document.createElement('div');progress.className='series-job-progress';progress.innerHTML='<div class="series-queue-progress"><span></span></div><small></small>';row.append(progress)}const percent=total?Math.round(current/total*100):(key==='completed'?100:0);progress.querySelector('span').style.width=percent+'%';progress.querySelector('small').textContent=total?(percent+' %'+(text&&text!=='Keine Zusatzdaten'?' · '+(match?text.split(' · ').slice(1).join(' · ')||text:text):'')):(key==='pending'?'wartet':text||'Fortschritt wird ermittelt');});
 const overall=window.seriesJobTotals?.percent??0;let overview=document.getElementById('seriesQueueOverview');if(!overview){overview=document.createElement('div');overview.id='seriesQueueOverview';queueSummary.before(overview)}overview.innerHTML='<b>Gesamtfortschritt: '+(window.seriesJobTotals?.percent==null?'–':overall+' %')+' · '+plural((window.seriesJobTotals||counts).running,'läuft','laufen')+' · '+plural((window.seriesJobTotals||counts).pending,'wartet','warten')+' · '+plural((window.seriesJobTotals||counts).completed,'fertig','fertig')+((window.seriesJobTotals||counts).failed?' · '+plural((window.seriesJobTotals||counts).failed,'Fehler','Fehler'):'')+'</b><div class="series-queue-progress"><span style="width:'+overall+'%"></span></div>';queueSummary.className='series-queue-meta';
 for(const row of rows){const state=row.querySelector('.state');if(state)row.append(state);}
 const totals=window.seriesJobTotals||counts;
 const overviewJobs=document.getElementById('overviewJobs');
 if(overviewJobs)overviewJobs.textContent=overview.textContent;
 if(queueFilters)queueFilters.querySelectorAll('button[data-filter]').forEach(button=>{const type=button.dataset.filter;const label={all:'Alle',running:'Läuft',pending:'Wartet',completed:'Fertig',failed:'Fehler'}[type]||button.textContent;button.textContent=label+' ('+(type==='all'?totals.all:(totals[type]||0))+')'});
}
const columns=document.createElement('div');
columns.className='series-queue-columns';
columns.innerHTML='<span>Nr.</span><span>Titel</span><span>Status</span><span>Fortschritt</span><span>Aktionen</span>';
queueList.before(columns);
new MutationObserver(decorateQueue).observe(queueList,{childList:true});
})();</script>"""
            page += """<script>(function(){
function wrapSections(){
  const main=document.querySelector('main');
  if(!main||main.dataset.collapsibleDone)return;
  const nodesUl=document.getElementById('nodes');
  const headers=Array.from(main.children).filter(el=>el.tagName==='H2');
  const rolesHeader=headers.find(h=>h.textContent.trim()==='Client-Rollen');
  if(rolesHeader&&nodesUl&&nodesUl.parentElement===main){
    const after=rolesHeader.nextElementSibling;
    if(after&&after.tagName==='P') after.insertAdjacentElement('afterend',nodesUl);
    else rolesHeader.insertAdjacentElement('afterend',nodesUl);
  }
  const groups=[];let current=null;
  Array.from(main.children).forEach(el=>{
    if(el.tagName==='H2'){current={header:el,items:[]};groups.push(current)}
    else if(current){current.items.push(el)}
  });
  if(!groups.length)return;
  groups.forEach(g=>{
    const details=document.createElement('details');details.className='section';details.open=true;
    main.insertBefore(details,g.header);
    const summary=document.createElement('summary');summary.appendChild(g.header);
    details.appendChild(summary);
    g.items.forEach(item=>details.appendChild(item));
  });
  main.dataset.collapsibleDone='1';
}
setTimeout(wrapSections,800);setTimeout(wrapSections,2000);
})();</script>"""
            page += """<script>(function(){
const nodes=document.getElementById('nodes');
nodes.insertAdjacentHTML('beforebegin','<h2>Werkstatt</h2><p class="muted">Wähle die Serie oben. Aufträge laufen nacheinander. Fortschritt und Fehler findest du unter Jobs.</p><div id="workshopActions" class="admin-only"></div><p id="workshopStatus" role="status" aria-live="polite"></p>');
const actions=document.getElementById('workshopActions');
const status=document.getElementById('workshopStatus');
const groups=[
  ['Serienanalyse', [
    ['Analyse fortsetzen','analyze-series','Verarbeitet offene Folgen und setzt an gespeicherten Ergebnissen an.'],
    ['Figuren vorschlagen','propose-characters','Sucht Figuren in den Serienbelegen. Prüfe und bestätige sie danach unter Figuren & Beziehungen.'],
    ['Beziehungsvorschläge erstellen','propose-relationships','Leitet Vorschläge aus vorhandenen Serienbelegen ab.'],
    ['Figurenprofile vorschlagen','propose-character-profiles','Bereitet Profile zur Prüfung unter Figuren & Beziehungen vor.']
  ]],
  ['Gesichter und Stimmen', [
    ['Gesichter suchen','collect-detected-faces','Sucht Gesichter in vorhandenen Szenenbildern.'],
    ['Gesichter online abgleichen','link-faces-online','Benennt Gesichtsgruppen anhand öffentlicher Besetzungsfotos (TMDB für Serien mit Schlüssel in config.yaml, Jikan für Anime). Nur eindeutige Treffer werden zugeordnet, der Rest erscheint als Vorschlag.'],
    ['Gesichter gruppieren','cluster-faces','Berechnet Gesichts-Merkmale einmalig, gruppiert sie nach Person und erstellt die Prüfseite Series/face_review. Eine Gruppe wird dann mit assign-face-cluster einer Figur zugeordnet.'],
    ['Stimmproben extrahieren','extract-series-voice-candidates','Erstellt hörbare Proben aus bereits vorbereiteten Sprecherabschnitten.'],
    ['Stimmreferenzen erstellen','build-voice-references','Schneidet Referenzclips aus bereits freigegebenen Stimmen.']
  ]],
  ['Training vorbereiten', [
    ['Bilddatensatz neu erstellen','build-character-dataset','Erstellt das Datensatzmanifest für die gewählte Figur aus vorhandenen Referenzen.',true],
    ['Stimmtrainingsdaten vorbereiten','prepare-voice-training-data','Erstellt Trainingsclips aus den freigegebenen Stimmen der gewählten Figur.',true]
  ]]
];
for(const [title,entries] of groups){
  const section=document.createElement('details');
  const summary=document.createElement('summary');summary.textContent=title;
  section.className='card';section.style.marginBottom='10px';section.append(summary);
  const figure=document.createElement('select');
  figure.setAttribute('aria-label','Figur für Trainingsdaten');
  let loadedSeries='';
  async function loadFigures(){
    const series=curSeries();
    const response=await fetch('/characters?series_id='+encodeURIComponent(series),{cache:'no-store'});
    if(!response.ok)throw Error('Figuren konnten nicht geladen werden.');
    const data=await response.json();
    if(series!==curSeries())return;
    figure.replaceChildren(new Option('Figur auswählen',''));
    for(const item of data.characters||[])figure.add(new Option(item.canonical_name,item.character_id));
    loadedSeries=series;
  }
  if(entries.some(entry=>entry[3])){
    section.append(figure);
    section.addEventListener('toggle',()=>{if(section.open)loadFigures().catch(error=>{status.textContent=error.message})});
    document.getElementById('seriesSelect').addEventListener('change',()=>{
      loadedSeries='';figure.replaceChildren();
      if(section.open)loadFigures().catch(error=>{status.textContent=error.message});
    });
  }
  for(const [label,command,description,needsFigure] of entries){
    const row=document.createElement('p');
    const button=document.createElement('button');button.type='button';button.textContent=label;
    const hint=document.createElement('small');hint.className='muted';hint.textContent=description;
    button.onclick=async()=>{
      const series=curSeries();
      if(needsFigure&&(!figure.value||loadedSeries!==series)){status.textContent='Bitte zuerst eine Figur auswählen.';return}
      button.disabled=true;
      try{
        const args=needsFigure?{character_id:figure.value}:{series_id:series};
        const response=await fetch('/cli/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({command,args})});
        const result=await response.json();
        if(!response.ok)throw Error(result.error||'Auftrag konnte nicht gestartet werden.');
        status.textContent=label+' ist eingeplant. Den Auftrag findest du unter Jobs.';
      }catch(error){status.textContent=error.message}
      finally{button.disabled=false}
    };
    row.append(button,document.createElement('br'),hint);section.append(row);
  }
  actions.append(section);
}
})();</script>"""
            page += """<script>(function(){
const groups={'Übersicht':['Aktuelle Aufgaben','Client-Rollen','Series-Brain-Analyse'],'Serien verwalten':['Serien verwalten'],'Figuren & Beziehungen':['Figuren-Pruefung','Beziehungsbelege','Profil-Vorschlaege'],'Stimmen':['Stimmen-Pruefung'],'Episode generieren':['Episode generieren'],'Werkstatt':['Werkstatt'],'Jobs':['Jobs','Render-Queue','Lokale Render-Bereitschaft','Fehlgeschlagen','Fehlerdiagnose & Verlauf'],'Terminal':['Terminal']};
function buildTabs(){
  const main=document.querySelector('main');
  if(!main||main.dataset.tabsDone)return;
  const sections=Array.from(main.querySelectorAll(':scope > details.section'));
  if(sections.length<8)return; // wait until wrapSections() has produced all of them
  const bar=document.createElement('div');bar.className='tabbar';
  const panels={};
  const buttons={};
  const storedTab=sessionStorage.getItem('seriesai_tab');
  const initialTab=Object.hasOwn(groups,storedTab)?storedTab:'Übersicht';
  function activate(name){
    for(const [key,panel] of Object.entries(panels)){
      panel.hidden=key!==name;
      buttons[key].classList.toggle('active',key===name);
      buttons[key].setAttribute('aria-pressed',String(key===name));
    }
  }
  for(const name of Object.keys(groups)){
    const btn=document.createElement('button');
    btn.type='button';btn.className='tab-btn';btn.textContent=name;
    const panel=document.createElement('div');panel.className='tab-panel';
    bar.appendChild(btn);panels[name]=panel;buttons[name]=btn;
    btn.onclick=()=>{
      sessionStorage.setItem('seriesai_tab',name);
      activate(name);
      window.scrollTo(0,0);
    };
    main.appendChild(panel);
  }
  activate(initialTab);
  const grid=main.querySelector('.grid');
  main.insertBefore(bar,(grid&&grid.nextSibling)||main.firstChild);
  sections.forEach(details=>{
    const title=details.querySelector('summary').textContent.trim();
    const target=Object.entries(groups).find(([n,titles])=>titles.some(expected=>title===expected||title.startsWith(expected+' ')));
    (target?panels[target[0]]:panels['Übersicht']).appendChild(details);
  });
  const overview = panels['Übersicht'];
  const activeList = document.getElementById('active');
  if(activeList){
    activeList.hidden=true;
    activeList.style.display='none';
    const jobSummary=document.createElement('p');
    jobSummary.id='overviewJobs';
    jobSummary.textContent=document.getElementById('seriesQueueOverview')?.textContent||'Lade Jobstatus …';
    const openJobs=document.createElement('button');
    openJobs.type='button';
    openJobs.className='view-ok';
    openJobs.textContent='Jobliste öffnen';
    openJobs.onclick=()=>document.getElementById('jobpill')?.click();
    activeList.before(jobSummary,openJobs);
  }
  const seriesPicker = document.getElementById('seriesSelect')?.closest('p');
  if(seriesPicker){
    const select=seriesPicker.querySelector('select');
    const label=document.createElement('label');
    label.htmlFor=select.id;
    label.textContent='Aktive Serie: ';
    seriesPicker.replaceChildren(label,select);
    seriesPicker.style.cssText='display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:0 0 16px';
    select.style.maxWidth='100%';
    main.insertBefore(seriesPicker,panels['Übersicht']);
  }
  for(const element of [main.querySelector('.notice'), grid].reverse()){
    if(element)overview.prepend(element);
  }
  const jobsSection = document.getElementById('jobsSection')?.closest('details');
  if(jobsSection)panels.Jobs.prepend(jobsSection);
const jobPill=document.getElementById('jobpill');
  if(jobPill)jobPill.onclick=()=>{
    const jobs=Array.from(bar.querySelectorAll('.tab-btn')).find(button=>button.textContent==='Jobs');
    jobs?.click();
    window.scrollTo(0,0);
  };
  main.dataset.tabsDone='1';
}
setTimeout(buildTabs,2500);setTimeout(buildTabs,4500);
})();</script>"""
            page += """<script>(function(){const anchor=document.getElementById('nodes');
anchor.insertAdjacentHTML('beforebegin','<h2 id="failureSection">Fehlgeschlagen <span class="muted" id="failureCount"></span></h2><p class="muted">Nur fehlgeschlagene Analysen, Jobs, Render-Shots und Versuche - mit erkannter Ursache und Vorschlag.</p><p><button id="failureReload" class="view-ok">Analysieren</button></p><div id="failureList"></div>');
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const LABEL={analysen:'Analyse',jobs:'Job',shots:'Render-Shot',render_versuche:'Render-Versuch'};
async function loadFailures(){const box=document.getElementById('failureList');try{const d=await fetch('/failures',{cache:'no-store'}).then(r=>r.json());
document.getElementById('failureCount').textContent=d.total?'('+d.total+')':'(keine)';
if(!d.total){box.innerHTML='<p class="muted">Keine fehlgeschlagenen Aufgaben.</p>';return}
box.innerHTML=Object.keys(LABEL).filter(k=>(d[k]||[]).length).map(k=>'<h3>'+LABEL[k]+' ('+d[k].length+')</h3><ul>'+d[k].map(x=>'<li><b>'+esc(x.name||('Shot '+(x.sequence_number??'')) )+'</b> <span class="muted">'+esc(x.episode_id||x.job_id||x.series_id||'')+' · '+esc(x.at||'')+(x.attempts?' · '+x.attempts+' Versuche':'')+'</span><br><span class="offline">'+esc((x.error_message||'').slice(0,300))+'</span><br><b>Ursache:</b> '+esc(x.cause)+'<br><b>Vorschlag:</b> '+esc(x.action)+((x.log||[]).length?'<details><summary class="muted">Log</summary><pre style="white-space:pre-wrap;font-size:12px">'+esc(x.log.join(String.fromCharCode(10)))+'</pre></details>':'')+'</li>').join('')+'</ul>').join('')}catch(e){box.innerHTML='<p class="offline">Fehlerliste nicht ladbar.</p>'}}
document.getElementById('failureReload').onclick=loadFailures;loadFailures();setInterval(loadFailures,15000)})();</script>"""
            page += """<script>(function(){
const failureHeader=document.getElementById('failureSection'),failureList=document.getElementById('failureList');
if(failureHeader&&failureList){failureHeader.firstChild.textContent='Fehlerdiagnose & Verlauf ';const toggle=document.createElement('button');toggle.type='button';toggle.className='view-ok';toggle.textContent='Verlauf anzeigen';toggle.style.marginLeft='.75rem';failureHeader.insertAdjacentElement('afterend',toggle);failureList.style.display='none';toggle.onclick=()=>{const open=failureList.style.display==='none';failureList.style.display=open?'':'none';toggle.textContent=open?'Verlauf ausblenden':'Verlauf anzeigen'}}
})();</script>"""
            page += """<script>setInterval(()=>{const bar=document.querySelector('main .tabbar'),nav=document.getElementById('topnav');if(bar&&nav)nav.appendChild(bar);const hdr=document.querySelector('header.top'),conn=document.getElementById('connection');['restartAll','restart'].forEach(id=>{const b=document.getElementById(id);if(b&&hdr&&b.parentElement!==hdr)hdr.insertBefore(b,conn)})},800)</script>"""
            page += """<script>(function(){function tick(){if(document.querySelector('main').dataset.tabsDone){const fix=t=>t.replace('Uebersicht','Übersicht').replace('Pruefung','Prüfung').replace('Vorschlaege','Vorschläge').replace('Bereitschaft','Bereitschaft');document.querySelectorAll('.tab-btn,details.section>summary h2,details.section>summary h3').forEach(e=>{const t=fix(e.textContent);if(t!==e.textContent)e.textContent=t})}const b=document.getElementById('restartAll');if(b&&b.textContent.indexOf('Neustart')!==0){b.title=b.textContent;b.textContent='⟳ Neustart'}}setInterval(tick,3000);tick()})();</script>"""
            encoded = page.encode("utf-8")
            # The dashboard is assembled dynamically.  A cached older version
            # can retain stale inline JavaScript after a coordinator update and
            # appear to stay on "Verbinde …" although /status is healthy.
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Cache-Control", "no-store, max-age=0"); self.send_header("Pragma", "no-cache"); self.send_header("Content-Length", str(len(encoded))); self.end_headers(); self.wfile.write(encoded)
            return
            page = '''<!doctype html><html lang="de"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>SeriesAI Dashboard</title><style>body{font-family:system-ui;background:var(--bg);color:var(--text);margin:0;padding:2rem}main{max-width:980px;margin:auto}h1{margin-bottom:.2rem}.muted{color:var(--mute)}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:1rem;margin:1.5rem 0}.card,li{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:1rem}.value{font-size:1.8rem;color:var(--acc);font-weight:700}h2{margin-top:2rem;font-size:1rem}ul{padding:0;display:grid;gap:.6rem;list-style:none}select{background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:6px;padding:.35rem;margin-left:.5rem}code{color:var(--ok)}</style><main><h1>SeriesAI Dashboard</h1><p class="muted">Master &amp; Coordinator · automatische Aktualisierung alle 3 Sekunden</p><section class="grid"><div class="card"><small>Prozess-ID</small><div class="value" id="pid">–</div></div><div class="card"><small>Rechenknoten</small><div class="value" id="workers">–</div></div><div class="card"><small>Episoden</small><div class="value" id="episodes">–</div></div><div class="card"><small>Audio fertig</small><div class="value" id="audio">–</div></div><div class="card"><small>Szenen fertig</small><div class="value" id="scenes">–</div></div><div class="card"><small>Transkripte fertig</small><div class="value" id="transcripts">–</div></div><div class="card"><small>Transkript-ETA</small><div class="value" id="eta">–</div></div></section><h2>Aktuelle Schritte</h2><ul id="active"><li class="muted">Lade Status …</li></ul><h2>Client-Rollen</h2><p class="muted">Nur der Master kann Koordinator sein. Rollen steuern die spaetere lokale Aufgabenverteilung; sie starten oder stoppen keine bereits laufenden Jobs.</p><ul id="nodes"></ul><p class="muted">Alles lokal. API: <code>/status</code></p></main><script>const roles=['coordinator-only','coordinator-worker','worker'];function dur(s){if(s==null)return 'wird berechnet';let h=Math.floor(s/3600),m=Math.floor(s%3600/60);return h+'h '+m+'m'}async function setRole(id,role){let r=await fetch('/workers/'+id+'/role',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({role})});if(!r.ok)alert((await r.json()).error);refresh()}async function refresh(){let s=await fetch('/status').then(r=>r.json()),p=s.pipeline||{};pid.textContent=s.pid;workers.textContent=s.workers;episodes.textContent=p.episodes??'–';audio.textContent=p.audio??'–';scenes.textContent=p.scenes??'–';transcripts.textContent=p.transcripts??'–';eta.textContent=dur(p.transcription_eta_seconds);active.innerHTML=(p.active?.length?p.active.map(x=>'<li><b>'+x.stage+'</b> · '+x.episode_id+' · seit '+x.started_at+'</li>'):['<li class="muted">Keine offenen Datenbankschritte.</li>']).join('');nodes.innerHTML=s.worker_nodes.map(x=>'<li><b>'+x.name+'</b> · '+x.platform+'<label> Rolle <select onchange="setRole(\''+x.id+'\',this.value)">'+roles.filter(role=>x.id!=='master'||role!=='worker').map(role=>'<option '+(role===x.role?'selected':'')+' value="'+role+'">'+role+'</option>').join('')+'</select></label></li>').join('')}refresh();setInterval(refresh,3000)</script></html>'''.encode("utf-8")
            page = page.decode("utf-8").replace("</main>", '''<h2>Service-Steuerung</h2><section class="grid"><div class="card"><small>Code nach Aenderungen neu laden</small><p><button id="restart" onclick="restartCoordinator()">Koordinator neu starten</button></p><p class="muted" id="restartStatus">Startet nur den Koordinator neu. Laufende Jobs bleiben unveraendert.</p></div><div class="card"><small>Letzte Dashboard-Aktualisierung</small><div class="value" id="updated">–</div></div></section></main>''').replace("</script>", '''async function restartCoordinator(){let b=document.getElementById('restart'),m=document.getElementById('restartStatus');b.disabled=true;m.textContent='Neustart wird ausgefuehrt ...';try{let r=await fetch('/control/restart',{method:'POST'});if(!r.ok)throw Error();setTimeout(()=>{m.textContent='Koordinator neu geladen.';b.disabled=false;refresh()},1200)}catch(e){m.textContent='Koordinator nicht erreichbar.';b.disabled=false}}let originalRefresh=refresh;refresh=async function(){try{await originalRefresh();updated.textContent=new Date().toLocaleTimeString('de-DE')}catch(e){updated.textContent='OFFLINE';document.getElementById('restartStatus').textContent='Koordinator ist gestoppt oder nicht erreichbar.'}};</script>''').encode("utf-8")
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(page))); self.end_headers(); self.wfile.write(page)
    return Handler


def run_stale_worker_recovery(coordinator: "Coordinator", timeout_seconds: float = 90.0) -> None:
    """A worker can drop out at any time (closed terminal, crash, network loss). Every
    render-queue request touches the coordinator's last-seen timestamp for that worker,
    so once a worker goes quiet for too long its in-flight shot is returned to the queue
    automatically - no manual `recover-queue` CLI call needed."""
    while True:
        time.sleep(max(10.0, timeout_seconds / 3))
        try:
            stale = coordinator.stale_worker_ids(timeout_seconds)
            if not stale: continue
            database = Path.cwd() / "Series" / "series.db"
            if not database.exists(): continue
            from .services.queue_worker import QueueWorkerService
            result = QueueWorkerService(Database(database)).recover_for_workers(stale)
            if result["recovered_items"]:
                get_logger("coordinator").info(f"{result['recovered_items']} Shot(s) von inaktiven Workern {stale} automatisch zur Wiederholung freigegeben.")
        except Exception as error:
            get_logger("coordinator").error(f"Automatische Worker-Wiederherstellung fehlgeschlagen: {error}")


def run_episode_queue(coordinator: "Coordinator") -> None:
    """Dispatch one CLI, dashboard or episode job at a time."""
    from . import cli_jobs
    from .services.episode_pipeline import EpisodePipelineService

    while True:
        try:
            cli_queue, legacy_running = cli_jobs.queued_jobs()
            if legacy_running:
                time.sleep(3)
                continue
            candidates = [(job["queued_at"], "cli", job) for job in cli_queue]
            with coordinator.lock:
                candidates.extend((queued_at, "background", kind)
                                  for kind, (queued_at, _) in coordinator.background_queue.items())
            database = Path.cwd() / "Series" / "series.db"
            if database.exists():
                service = EpisodePipelineService(load_config(Path.cwd() / "config.yaml"), Database(database))
                item = service._next_runnable(coordinator.queue_order)
                if item:
                    with service.database.connect() as connection:
                        row = connection.execute("SELECT created_at,status FROM generation_jobs WHERE job_id=?", (item[0],)).fetchone()
                    if row:
                        candidates.append(("" if row["status"] == "running" else row["created_at"], "episode", item))
            if not candidates:
                time.sleep(3)
                continue
            ranks = {key: index for index, key in enumerate(coordinator.queue_order)}
            def dispatch_key(entry):
                queued_at, source, job = entry
                if source == "episode" and not queued_at:
                    return (-1, "")
                job_id = job["job_id"] if source == "cli" else job[0] if source == "episode" else job
                kind = "pipeline" if source == "episode" else source
                return (ranks.get(f"{kind}:{job_id}", len(ranks)), queued_at)
            _, source, job = min(candidates, key=dispatch_key)
            if source == "cli":
                cli_jobs.run_queued(job, coordinator.lock)
            elif source == "background":
                with coordinator.lock:
                    queued = coordinator.background_queue.pop(job, None)
                    if queued is None:
                        continue
                    coordinator.background_jobs[job]["status"] = "running"
                    coordinator._save_background_jobs()
                queued[1]()
            else:
                with service.database.connect() as connection:
                    claimed = connection.execute(
                        "UPDATE generation_jobs SET status='running' WHERE job_id=? AND status IN ('pending','running')",
                        (job[0],),
                    ).rowcount
                if not claimed:
                    continue

                def report(stage: str, detail: dict) -> None:
                    coordinator.set_job("generate_episode", "running", {"stage": stage, **detail})
                try:
                    service.run_queued(job, report)
                finally:
                    with coordinator.lock:
                        coordinator.background_jobs.pop("generate_episode", None)
        except Exception:
            get_logger("episode_queue").exception("Episoden-Warteschlange: Fehler, neuer Versuch in 5 s")
            time.sleep(5)  # keep the queue worker alive even if one iteration raises unexpectedly



class ReliableServer(ThreadingHTTPServer):
    """A browser/worker closing its connection mid-request is normal; do not dump a traceback for it."""
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)): return
        super().handle_error(request, client_address)

def main() -> None:
    parser = argparse.ArgumentParser(); parser.add_argument("--host", default="127.0.0.1"); parser.add_argument("--port", default=8770, type=int); args = parser.parse_args()
    configure_logging(Path.cwd() / "logs")
    get_logger("coordinator").info("Koordinator startet auf %s:%s", args.host, args.port)
    root = Path.cwd()
    if (root / "Series" / "series.db").is_file():
        Database(root / "Series" / "series.db").initialize(root / "backups" / "migrations")
    coordinator = Coordinator(args.host, args.port)
    # The web dashboard is a valid local SeriesAI start path.  Ensure the
    # self-hosted planner comes back after a lightweight coordinator restart;
    # downloads remain resumable and are handled by the normal project starter.
    try:
        coordinator.ensure_local_llm()
    except (OSError, RuntimeError, ValueError):
        get_logger("local_llm").exception("Lokales LLM konnte beim Start nicht bereitgestellt werden")
    threading.Thread(target=run_episode_queue, args=(coordinator,), daemon=True).start()
    try:
        worker_timeout = load_config(Path.cwd() / "config.yaml").hardware.worker_timeout_seconds
    except Exception:
        worker_timeout = 90.0
    threading.Thread(target=run_stale_worker_recovery, args=(coordinator, worker_timeout), daemon=True).start()
    ReliableServer((args.host, args.port), handler_factory(coordinator)).serve_forever()


if __name__ == "__main__": main()
