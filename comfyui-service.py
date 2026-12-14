"""Standalone, loopback-only ComfyUI service for the NAS pool agent.

It deliberately owns only ComfyUI.  SeriesAI and ASMRAI remain separate
dashboards and may reconnect after this service is restarted from the admin UI.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / "runtime" / "comfyui"
COMFY = RUNTIME / "ComfyUI"
PYTHON = RUNTIME / ".venv" / "bin" / "python"


def run(*args: str, cwd: Path | None = None) -> int:
    return subprocess.run(list(args), cwd=cwd or ROOT).returncode


def prepare() -> bool:
    if os.name == "nt":
        print("[ComfyUI] Der NAS-Dienst ist nur für Linux vorgesehen.", flush=True)
        return False
    RUNTIME.mkdir(parents=True, exist_ok=True)
    if not (COMFY / "main.py").exists():
        print(f"[ComfyUI] Linux-Installation fehlt; lade nach {RUNTIME} ...", flush=True)
        if run("git", "clone", "--depth", "1", "https://github.com/comfyanonymous/ComfyUI.git", str(COMFY)) != 0:
            print("[ComfyUI] Klonen fehlgeschlagen (Git/Netz prüfen).", flush=True)
            return False
    if not PYTHON.exists():
        print("[ComfyUI] Erstelle isolierte Python-Umgebung ...", flush=True)
        if run(sys.executable, "-m", "venv", str(RUNTIME / ".venv")) != 0:
            return False
    requirements = COMFY / "requirements.txt"
    if requirements.exists():
        print("[ComfyUI] Prüfe Abhängigkeiten ...", flush=True)
        if run(str(PYTHON), "-m", "pip", "install", "-r", str(requirements)) != 0:
            print("[ComfyUI] Abhängigkeiten konnten nicht installiert werden.", flush=True)
            return False
    return True


def main() -> int:
    if not prepare(): return 1
    # Loopback only: ComfyUI is consumed by the two NAS projects, never by
    # public pool participants.
    command = [str(PYTHON), "ComfyUI/main.py", "--disable-auto-launch", "--listen", "127.0.0.1", "--port", "8189", "--lowvram", "--reserve-vram", "0.5"]
    print("[ComfyUI] Starte eigenständigen NAS-Dienst auf 127.0.0.1:8189 ...", flush=True)
    return subprocess.run(command, cwd=RUNTIME).returncode


if __name__ == "__main__":
    raise SystemExit(main())
