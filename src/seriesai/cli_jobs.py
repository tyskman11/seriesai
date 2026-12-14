"""Generic runner that exposes every seriesai.cli subcommand to the WebUI.

Introspects the same argparse parser the terminal uses, so a new CLI command
becomes usable from the dashboard automatically without extra WebUI code.
Each invocation runs as a detached local subprocess (the project's .venv
python), with its output and a small status sidecar written to
runtime/cli_jobs/<job_id>.* so the job list survives a coordinator restart.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

from .cli import build_parser

JOBS_DIR = Path.cwd() / "runtime" / "cli_jobs"
POSITIONAL, STORE_TRUE, STORE_VALUE = "positional", "store_true", "store_value"


def _format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"


def _full_analysis_progress(item: dict) -> dict | None:
    """Derive progress for an already-running legacy full-analysis job.

    New jobs write ProgressReporter lines. This database fallback also makes
    jobs started before that change transparent without interrupting them.
    """
    if item.get("command") != "analyze-series" or item.get("status") != "running":
        return None
    argv = item.get("argv") or []
    try:
        series_id = argv[argv.index("--series-id") + 1]
    except (ValueError, IndexError):
        return None
    db_path = Path.cwd() / "Series" / "series.db"
    if not db_path.is_file():
        return None
    try:
        with sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=2) as connection:
            total = connection.execute("SELECT COUNT(*) FROM episodes WHERE series_id=?", (series_id,)).fetchone()[0]
            scenes = connection.execute(
                "SELECT COUNT(*) FROM episodes e JOIN analysis_runs r ON r.episode_id=e.episode_id "
                "WHERE e.series_id=? AND r.stage_name='scene_detection' AND r.status='completed'", (series_id,)
            ).fetchone()[0]
            transcripts = connection.execute(
                "SELECT COUNT(*) FROM episodes e JOIN transcripts t ON t.episode_id=e.episode_id "
                "WHERE e.series_id=? AND t.status='completed'", (series_id,)
            ).fetchone()[0]
            semantics = connection.execute(
                "SELECT COUNT(*) FROM episodes e JOIN analysis_runs r ON r.episode_id=e.episode_id "
                "WHERE e.series_id=? AND r.stage_name='semantic_analysis' AND r.status='completed'", (series_id,)
            ).fetchone()[0]
    except sqlite3.Error:
        return None
    stage, current = ("SCENES", scenes) if scenes < total else (("TRANSCRIBE", transcripts) if transcripts < total else ("SEMANTIK", semantics))
    eta = "wird nach erstem Abschluss berechnet"
    try:
        started = datetime.fromisoformat(str(item["started_at"]).replace("Z", "+00:00"))
        elapsed = (datetime.now(timezone.utc) - started).total_seconds()
        # Existing checkpoints predate this invocation and cannot measure its
        # processing rate. ProgressReporter supplies ETA after new completions.
        if current >= total:
            eta = "Abschlussprüfung"
    except (KeyError, TypeError, ValueError):
        pass
    return {"stage": stage, "current": current, "total": total, "eta": eta}


def normalize_nas_path(value: str) -> str:
    """Return a project-relative NAS path, rejecting every other filesystem."""
    root = Path.cwd().resolve()
    candidate = Path(value)
    resolved = (root / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError("Path must be selected from the local NAS project share.")
    return resolved.relative_to(root).as_posix() if resolved != root else "."


def _venv_python() -> Path:
    root = Path.cwd()
    candidate = root / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    return candidate if candidate.exists() else Path(sys.executable)


def describe_commands() -> list[dict]:
    parser = build_parser()
    subparsers_action = next(action for action in parser._actions if action.dest == "command")
    helps = {choice.dest: choice.help for choice in subparsers_action._choices_actions}
    commands = []
    for name, subparser in subparsers_action.choices.items():
        args = []
        for action in subparser._actions:
            if action.dest in ("help",):
                continue
            kind = STORE_TRUE if type(action).__name__ == "_StoreTrueAction" else (POSITIONAL if not action.option_strings else STORE_VALUE)
            default = action.default
            args.append({
                "dest": action.dest, "flag": action.option_strings[0] if action.option_strings else None,
                "kind": kind, "required": bool(action.required), "help": action.help or "",
                "default": None if default is None or isinstance(default, Path) else default,
                "type": "path" if action.type is Path else ("number" if action.type in (int, float) else "text"),
            })
        commands.append({"name": name, "help": helps.get(name, ""), "args": args})
    return sorted(commands, key=lambda item: item["name"])


def _check_character_prerequisites(command: str, series_id: str) -> None:
    minimum = {"propose-character-profiles": 1, "propose-relationships": 2}.get(command)
    if minimum is None:
        return
    with sqlite3.connect(Path.cwd() / "Series" / "series.db") as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM characters WHERE series_id=? AND active=1",
            (series_id,),
        ).fetchone()[0]
    if count < minimum:
        requirement = "mindestens eine Figur" if minimum == 1 else "mindestens zwei Figuren"
        raise ValueError(f"Bitte unter Figuren & Beziehungen zuerst {requirement} freigeben.")


def start(command: str, values: dict[str, str], *, job_id: str | None = None) -> dict:
    known = {item["name"]: item for item in describe_commands()}
    if command not in known:
        raise ValueError(f"Unknown command: {command}")
    spec = known[command]
    argv = [command]
    for arg in spec["args"]:
        value = values.get(arg["dest"])
        if arg["kind"] == STORE_TRUE:
            if value: argv.append(arg["flag"])
            continue
        if value in (None, ""):
            if arg["required"]: raise ValueError(f"Missing required argument: {arg['flag'] or arg['dest']}")
            continue
        if arg["type"] == "path":
            value = normalize_nas_path(str(value))
        if arg["kind"] == POSITIONAL:
            argv.append(str(value))
        else:
            argv += [arg["flag"], str(value)]

    _check_character_prerequisites(command, str(values.get("series_id", "")))
    job_id = job_id or str(uuid.uuid4())
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    meta_path = JOBS_DIR / f"{job_id}.json"
    if meta_path.exists():
        return {"job_id": job_id, "argv": argv}
    meta = {"job_id": job_id, "command": command, "argv": argv, "status": "pending", "queued_at": datetime.now(timezone.utc).isoformat(), "started_at": None, "finished_at": None, "returncode": None}

    temporary = meta_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    temporary.replace(meta_path)
    return {"job_id": job_id, "argv": argv}


def run_queued(meta: dict, lock=None) -> None:
    job_id = meta["job_id"]
    meta_path = JOBS_DIR / f"{job_id}.json"
    log_path = JOBS_DIR / f"{job_id}.log"
    with lock if lock is not None else nullcontext():
        if not meta_path.is_file():
            return
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta["status"] != "pending":
            return
        meta.update(status="running", started_at=datetime.now(timezone.utc).isoformat())
        temporary = meta_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        temporary.replace(meta_path)
    try:
        with log_path.open("ab") as handle:
            process = subprocess.Popen([str(_venv_python()), "-m", "seriesai.cli", *meta["argv"]], cwd=Path.cwd(), stdout=handle, stderr=subprocess.STDOUT)
            meta["pid"] = process.pid
            meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            meta["returncode"] = process.wait()
        meta["status"] = "completed" if meta["returncode"] == 0 else "failed"
    except Exception:
        meta["status"] = "failed"
        raise
    finally:
        meta["finished_at"] = datetime.now(timezone.utc).isoformat()
        meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")


def retry_failed(job_id: str) -> dict:
    # Reuse the original sidecar so repeated clicks cannot create duplicate work.
    meta_path = JOBS_DIR / f"{job_id}.json"
    if str(uuid.UUID(job_id)) != job_id or not meta_path.is_file():
        raise ValueError("CLI-Job nicht gefunden.")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if meta.get("status") != "failed":
        raise ValueError("Nur fehlgeschlagene CLI-Jobs können wiederholt werden.")
    argv = meta.get("argv", [])
    series_id = argv[argv.index("--series-id") + 1] if "--series-id" in argv else ""
    _check_character_prerequisites(meta.get("command", ""), series_id)
    meta.update(status="pending", queued_at=datetime.now(timezone.utc).isoformat(),
                started_at=None, finished_at=None, returncode=None)
    meta.pop("pid", None)
    temporary = meta_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    temporary.replace(meta_path)
    return {"job_id": job_id, "queued": True}


def queued_jobs() -> tuple[list[dict], bool]:
    pending = []
    running = False
    for path in JOBS_DIR.glob("*.json"):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if job.get("status") == "pending":
            pending.append(job)
        elif job.get("status") == "running":
            pid = job.get("pid")
            if pid and not Path("/proc").is_dir():
                running = True
                continue
            try:
                args = (Path("/proc") / str(pid) / "cmdline").read_bytes().decode(errors="replace").rstrip("\0").split("\0")
            except FileNotFoundError:
                args = []
            expected = ["-m", "seriesai.cli", *job.get("argv", [])]
            if args[1:] == expected:
                running = True
            else:
                command = job.get("command", "")
                resumable = command.startswith(("analyze-", "transcribe", "import", "extract-", "prepare-")) or command in {
                    "collect-detected-faces", "embed-voices", "build-voice-references", "cluster-faces", "link-faces-online",
                }
                if resumable:
                    job.update(status="pending", started_at=None, finished_at=None, returncode=None)
                    job.pop("pid", None)
                else:
                    job.update(status="failed", finished_at=datetime.now(timezone.utc).isoformat(),
                               error="Job wurde unterbrochen. Bitte bei Bedarf erneut starten.")
                temporary = path.with_suffix(".tmp")
                temporary.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
                temporary.replace(path)
                if resumable:
                    pending.append(job)
    return pending, running


def _log_tail(path: Path, byte_limit: int) -> str:
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - byte_limit))
            return handle.read(byte_limit).decode("utf-8", "replace")
    except FileNotFoundError:
        return ""


def status(job_id: str) -> dict:
    meta_path, log_path = JOBS_DIR / f"{job_id}.json", JOBS_DIR / f"{job_id}.log"
    if not meta_path.is_file():
        raise ValueError(f"Unknown job_id: {job_id}")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    log = _log_tail(log_path, 32000)
    meta["last_output_at"] = datetime.fromtimestamp(log_path.stat().st_mtime, timezone.utc).isoformat() if log_path.exists() else None
    meta["log_tail"] = log[-8000:]
    return meta


def recent(limit: int = 30) -> list[dict]:
    if not JOBS_DIR.is_dir(): return []
    files = sorted(JOBS_DIR.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    results = []
    history_seen = 0
    for path in files:
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
            if item.get("status") not in {"running", "pending"}:
                history_seen += 1
                if history_seen > limit:
                    continue   # older history is never shown, so do not read its log
            log_path = JOBS_DIR / f"{item.get('job_id')}.log"
            item["last_output_at"] = datetime.fromtimestamp(log_path.stat().st_mtime, timezone.utc).isoformat() if log_path.exists() else None
            log = _log_tail(log_path, 48000)[-12000:]
            # ProgressReporter writes a compact, parseable live ETA after each item.
            import re
            match = list(re.finditer(r"\[([^\]]+)\]\s+(\d+)/(\d+).*?\|\s+ETA\s+([^\r\n]+)", log))
            if match:
                last = match[-1]
                item["progress"] = {"stage": last.group(1), "current": int(last.group(2)), "total": int(last.group(3)), "eta": last.group(4)}
            if item.get("command") == "collect-detected-faces":
                matching = list(re.finditer(
                    r"\[GESICHTER\] (\d+)/(\d+) verglichen, (\d+) automatisch zugeordnet", log
                ))
                if matching:
                    current, total, assigned = map(int, matching[-1].groups())
                    item["progress"] = {"stage": f"Gesichtsabgleich · {assigned} zugeordnet",
                                        "current": current, "total": total}
                elif item.get("status") == "running":
                    scan = re.findall(r"\[GESICHTER-SUCHE\] (\d+)/(\d+) Folgen · (\d+) Gesichter gefunden", log)
                    legacy = re.findall(r"\[GESICHTER\] (\S+): (\d+) Funde insgesamt", log)
                    if scan:
                        current, total, found = map(int, scan[-1])
                        item["progress"] = {"stage": f"Gesichtssuche · {found} Funde", "current": current, "total": total}
                    elif legacy:
                        episode, found = legacy[-1]
                        item["progress"] = {"stage": f"Gesichtssuche · {found} Funde · zuletzt {episode}"}
            if item.get("status") == "pending":
                item.pop("progress", None)
            # Preserve a live indicator for an older job that predates the
            # ProgressReporter integration. A real log line wins once present.
            item.setdefault("progress", _full_analysis_progress(item))
            if item.get("progress") is None:
                item.pop("progress", None)
            if item.get("status") == "failed":
                prerequisites = {
                    "At least two approved canonical characters are required.": "Bitte zuerst mindestens zwei Figuren freigeben.",
                    "Approved canonical characters required.": "Bitte zuerst mindestens eine Figur freigeben.",
                }
                summary = next((message for cause, message in prerequisites.items() if cause in log), None)
                lines = [line.strip() for line in log.splitlines() if line.strip()]
                item["failure_summary"] = summary or item.get("error") or (lines[-1][:240] if lines else "Keine Fehlerdetails vorhanden.")
            item["log_tail"] = log[-3000:]
            results.append(item)
        except (OSError, json.JSONDecodeError): continue
    active = [item for item in results if item.get("status") in {"running", "pending"}]
    history = [item for item in results if item.get("status") not in {"running", "pending"}]
    return active + history[:max(0, limit - len(active))]


def delete_finished(job_id: str) -> bool:
    """Remove a waiting CLI job or a finished history entry."""
    if str(uuid.UUID(job_id)) != job_id:
        raise ValueError("Ungültige CLI-Job-ID.")
    meta_path, log_path = JOBS_DIR / f"{job_id}.json", JOBS_DIR / f"{job_id}.log"
    if not meta_path.is_file():
        return False
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if meta.get("status") == "running":
        raise ValueError("Der Job läuft bereits und kann nicht entfernt werden.")
    meta_path.unlink(missing_ok=True)
    log_path.unlink(missing_ok=True)
    return True
