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

