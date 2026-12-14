"""
app.py - Modell-Downloader fuer das SeriesAI ComfyUI-Video-Backend (LTX-2.3 GGUF).

Laedt alle fuer das LTX-2.3-Template benoetigten Modelldateien direkt von
HuggingFace in die richtigen ComfyUI-Modellordner (Pfad aus paths.comfyui in config.yaml).

Eigenschaften:
- Resumable: bereits vollstaendig heruntergeladene Dateien werden uebersprungen
  (Groessenvergleich gegen die von HuggingFace gemeldete Content-Length).
- Fortsetzbare Teil-Downloads ueber HTTP Range-Requests (bricht der Download ab,
  wird beim naechsten Lauf an der Abbruchstelle weitergemacht).
- Keine Zerstoerung vorhandener Daten: schreibt ausschliesslich in
  ComfyUI/models/<kategorie>/, ruehrt Series/ oder die SQLite-DB nicht an.
- Nutzt nur die Standardbibliothek (kein huggingface_hub noetig), damit es auch
  in der frischen venv von start.py sofort laeuft.

Aufruf:
    python app.py                # alles herunterladen
    python app.py --only unet    # nur eine Kategorie
    python app.py --list         # nur anzeigen, was fehlt/vorhanden ist
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent


def _configured_comfyui() -> Path:
    """paths.comfyui aus config.yaml, relativ zum Projektroot (nie ein globaler Pfad)."""
    text = (PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8")
    value = re.search(r"^\s*comfyui:\s*[\"']?([^\"'#\r\n]+?)[\"']?\s*(?:#.*)?$", text, re.MULTILINE)
    return (PROJECT_ROOT / value.group(1)).resolve()


COMFYUI_MODELS = _configured_comfyui() / "models"

# (huggingface_repo, datei_im_repo, ziel_unterordner, ziel_dateiname)
# The default profile is deliberately the existing LTX stack.  High-quality Wan
# is opt-in: its two additional files are about 16.7 GB and must never start
# downloading merely because the NAS service was restarted.
MODEL_PROFILES = {
    "ltx23": [
    ("unsloth/LTX-2.3-GGUF", "ltx-2.3-22b-dev-Q4_K_M.gguf", "unet", "ltx-2.3-22b-dev-Q4_K_M.gguf"),
    ("unsloth/LTX-2.3-GGUF", "vae/ltx-2.3-22b-dev_video_vae.safetensors", "vae", "ltx-2.3-22b-dev_video_vae.safetensors"),
    ("unsloth/LTX-2.3-GGUF", "vae/ltx-2.3-22b-dev_audio_vae.safetensors", "vae", "ltx-2.3-22b-dev_audio_vae.safetensors"),
    ("unsloth/LTX-2.3-GGUF", "text_encoders/ltx-2.3-22b-dev_embeddings_connectors.safetensors", "text_encoders", "ltx-2.3-22b-dev_embeddings_connectors.safetensors"),
    ("unsloth/gemma-3-12b-it-qat-GGUF", "gemma-3-12b-it-qat-UD-Q4_K_XL.gguf", "text_encoders", "gemma-3-12b-it-qat-UD-Q4_K_XL.gguf"),
    ("unsloth/gemma-3-12b-it-qat-GGUF", "mmproj-BF16.gguf", "text_encoders", "mmproj-BF16.gguf"),
    ("Lightricks/LTX-2.3", "ltx-2.3-22b-distilled-lora-384.safetensors", "loras", "ltx-2.3-22b-distilled-lora-384.safetensors"),
    ("Lightricks/LTX-2.3", "ltx-2.3-spatial-upscaler-x2-1.1.safetensors", "latent_upscale_models", "ltx-2.3-spatial-upscaler-x2-1.1.safetensors"),
    ],
    "wan22-quality": [
        ("Comfy-Org/Wan_2.2_ComfyUI_Repackaged", "split_files/diffusion_models/wan2.2_ti2v_5B_fp16.safetensors", "diffusion_models", "wan2.2_ti2v_5B_fp16.safetensors"),
        ("Comfy-Org/Wan_2.1_ComfyUI_repackaged", "split_files/text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors", "text_encoders", "umt5_xxl_fp8_e4m3fn_scaled.safetensors"),
        ("Comfy-Org/Wan_2.2_ComfyUI_Repackaged", "split_files/vae/wan2.2_vae.safetensors", "vae", "wan2.2_vae.safetensors"),
    ],
}


def hf_url(repo: str, path: str) -> str:
    return f"https://huggingface.co/{repo}/resolve/main/{path}"


def remote_size(url: str) -> int | None:
    req = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            length = resp.headers.get("Content-Length")
            return int(length) if length else None
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
            return remote_size(e.headers["Location"])
        print(f"  ! HEAD-Request fehlgeschlagen ({e.code}): {url}")
        return None
    except Exception as e:
        print(f"  ! HEAD-Request fehlgeschlagen ({e}): {url}")
        return None


def fmt_duration(seconds: float) -> str:
    seconds = int(seconds); h, rest = divmod(seconds, 3600); m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def download(url: str, dest: Path, expected_size: int | None) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")

    existing = tmp.stat().st_size if tmp.exists() else 0
    if dest.exists() and expected_size and dest.stat().st_size == expected_size:
        print(f"  = bereits vollstaendig vorhanden: {dest.name}")
        return True

    headers = {}
    mode = "wb"
    if existing:
        headers["Range"] = f"bytes={existing}-"
        mode = "ab"
        print(f"  > setze fort bei {existing/1e9:.2f} GB: {dest.name}")
    else:
        print(f"  > starte Download: {dest.name}")

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            total = expected_size or (existing + int(resp.headers.get("Content-Length", 0)))
            written = existing
            last_print = started = time.time()
            with open(tmp, mode) as f:
                while True:
                    chunk = resp.read(1024 * 1024 * 8)
                    if not chunk:
                        break
                    f.write(chunk)
                    written += len(chunk)
                    if time.time() - last_print > 5:
                        pct = (written / total * 100) if total else 0
                        speed = (written - existing) / max(time.time() - started, 1e-6)      # Byte/s dieser Sitzung (ohne bereits vorhandenen Teil)
                        eta = f"{fmt_duration((total - written) / speed)}" if total and speed > 0 else "?"
                        print(f"    {dest.name}: {written/1e9:.2f} / {total/1e9:.2f} GB ({pct:.1f}%)  {speed/1e6:.1f} MB/s  ETA {eta}")
                        last_print = time.time()
    except Exception as e:
        print(f"  ! Download unterbrochen ({e}) - beim naechsten Lauf wird fortgesetzt: {dest.name}")
        return False

    tmp.rename(dest)
    print(f"  OK {dest.name} fertig ({dest.stat().st_size/1e9:.2f} GB)")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=sorted(MODEL_PROFILES), default="ltx23", help="Modellprofil: ltx23 (vorhanden) oder wan22-quality (bessere Bild-zu-Video-Qualitaet, ca. 16.7 GB Zusatzdownload).")
    parser.add_argument("--only", help="Nur Modelle in diesen Zielordner laden (z.B. unet, vae, text_encoders, loras, latent_upscale_models)")
    parser.add_argument("--list", action="store_true", help="Nur Status anzeigen, nichts herunterladen")
    args = parser.parse_args()

    if not COMFYUI_MODELS.exists():
        print(f"FEHLER: ComfyUI-Modellordner nicht gefunden unter {COMFYUI_MODELS}")
        print("Erwartet wird der Ordner aus paths.comfyui in config.yaml (relativ zum Projektroot).")
        return 1

    models = MODEL_PROFILES[args.profile]
    print(f"ComfyUI-Modellordner: {COMFYUI_MODELS}\nProfil: {args.profile}\n")

    # A partial file may be resumed, but two processes appending to the same
    # file would corrupt it.  SeriesAI and a manually started helper therefore
    # share one profile-specific lock.
    lock = COMFYUI_MODELS / f".{args.profile}.download.lock"
    lock_fd = None
    if not args.list:
        if lock.exists():
            try:
                owner = int(re.search(r"pid=(\d+)", lock.read_text(encoding="utf-8")).group(1))
                os.kill(owner, 0)
            except (AttributeError, OSError, ValueError):
                # A reboot or an interrupted old process must not permanently
                # prevent the resumable transfer from continuing.
                lock.unlink(missing_ok=True)
        try:
            lock_fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(lock_fd, f"pid={os.getpid()} started={time.time()}\n".encode())
            os.close(lock_fd); lock_fd = None
        except FileExistsError:
            print(f"Download fuer Profil {args.profile} laeuft bereits ({lock}).")
            return 3

    ok_all = True
    try:
        for repo, path_in_repo, subdir, filename in models:
            if args.only and args.only != subdir:
                continue
            url = hf_url(repo, path_in_repo) + "?download=true"
            dest = COMFYUI_MODELS / subdir / filename
            if args.list:
                status = "vorhanden" if dest.exists() else "fehlt"
                print(f"[{status:9}] {subdir}/{filename}")
                continue
            size = remote_size(hf_url(repo, path_in_repo))
            if not download(url, dest, size):
                ok_all = False
        if not args.list:
            print("\nAlle Modelle bearbeitet." if ok_all else "\nEinige Downloads sind unvollstaendig - naechster SeriesAI-Start setzt fort.")
        return 0 if ok_all else 2
    finally:
        if lock_fd is not None: os.close(lock_fd)
        if not args.list: lock.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
