# ComfyUI integration

SeriesAI does not edit portable ComfyUI code, launchers, models, or existing custom nodes. Its installation is an additive package under `ComfyUI\custom_nodes\SeriesAI`.

Nodes will validate inputs, call `seriesai` services, and return ComfyUI-friendly values. They will not duplicate SQLite rules, model logic, prompt construction, or queue handling. That separation allows the web UI and CLI to run the same workflow without ComfyUI.

Before an existing ComfyUI file is modified in any future phase, a timestamped copy will be made to `<PROJECT_ROOT>\backups\comfyui\`. New SeriesAI files do not need a backup because they have no previous user content.

## Implemented node contracts

- **Load Series**: opens database/configuration without rendering.
- **Import / Analyze Episode**: creates resumable import jobs.
- **Character / Relationship State**: retrieves date-bound canonical state.
- **Advance Time / Simulate Offscreen Life**: creates reviewable proposed events.
- **Generate Episode / Continuity Check**: produces structured plans and violations.
- **Generate Shot Queue / Queue Status / Render Episode**: creates backend-neutral per-shot work, exposes resumable status, and assembles completed shots.
- **Commit Episode**: the only node allowed to write a reviewed episode into canonical history.
## Default video workflow: LTX-2.3 two-stage (`workflows/video_ltx2_3_i2v_two_stage_api.json`)

The shot queue renders every shot from an episode frame with the LTX-2.3 22B model
in the two-stage layout of ComfyUI's official *Image to Video (LTX-2.3)* blueprint:

1. **Stage 1** renders at half size (512x288) in 8 steps with the distilled LoRA
   (`ltx-2.3-22b-distilled-lora-384`, strength 0.5) at cfg 1, which means one model
   pass per step instead of two.
2. The latent is upscaled x2 with `ltx-2.3-spatial-upscaler-x2-1.1`.
3. **Stage 2** refines it in 3 steps and decodes at a native **1024x576** (exact 16:9).
   The input frame is center-cropped, so there are no black bars, and passed through
   `LTXVPreprocess` so the model does not freeze the picture.

Compared with the earlier single-stage 576x384 / 20 step / cfg 4 workflow, this gives
more than three times the pixels at roughly 40 % less compute. On the CPU-only NAS a
10 s shot is still a matter of many hours. To change the resolution, set the `ImageScale`
size (final) and the `EmptyLTXVLatentVideo` size (exactly half); both must stay multiples of
64 / 32. The file keeps the `_exclusive_image_to_video` marker and the SeriesAI placeholders
(`prompt`, `negative_prompt`, `image_filename`, `frame_count`, `fps`, `seed`, `output_prefix`).
`tests/test_video_workflow_templates.py` guards that contract.

## High-quality Wan 2.2 profile

For shots with a real character or scene reference, SeriesAI automatically
switches to `workflows/wan22_quality_i2v_api.json` when the optional profile is
complete. The profile uses the native Wan 2.2 TI2V 5B FP16 model and the UMT5
FP8 text encoder instead of the more lossy GGUF route. It is intentionally an
explicit download (roughly 16.7 GB additional storage/network traffic):

```sh
sh ./download-wan22-quality.sh --list   # show what is missing
sh ./download-wan22-quality.sh          # resume or download only missing files
```

On Windows, run `download-wan22-quality.bat --list` or double-click the same
file to start the resumable download. Existing complete files are skipped and
`.part` downloads continue after an interruption.

